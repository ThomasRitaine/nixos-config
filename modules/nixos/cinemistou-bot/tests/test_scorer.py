#!/usr/bin/env python3
"""Unit tests for deterministic Cinemistou release scoring & French semantics."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scorer import sanitize_title, score_releases  # noqa: E402

INDEXERS = {
    26: {"name": "C411", "is_french": True, "is_private": True},
    27: {"name": "TR4KER", "is_french": True, "is_private": True},
    28: {"name": "SkTorrent.org", "is_french": False, "is_private": True},
    4: {"name": "DigitalCore (API)", "is_french": False, "is_private": True},
    14: {"name": "Nyaa.si", "is_french": False, "is_private": False},
    6: {"name": "YTS", "is_french": False, "is_private": False},
}

GIB = int(1024 ** 3)


def _rel(
    title: str,
    *,
    size_gb: float = 3.5,
    seeders: int = 30,
    indexer_id: int = 26,
    langs: list[dict[str, str]] | None = None,
    full_season: bool = False,
) -> dict:
    return {
        "guid": f"guid-{title}",
        "title": title,
        "indexerId": indexer_id,
        "indexer": INDEXERS[indexer_id]["name"],
        "protocol": "torrent",
        "size": int(size_gb * GIB),
        "seeders": seeders,
        "leechers": 2,
        "languages": langs or [],
        "fullSeason": full_season,
        "downloadUrl": "http://prowlarr:9696/dl/1",
    }


class TestScorer(unittest.TestCase):
    def test_sanitize_title_strips_injection_chars(self) -> None:
        raw = "Dune.2021\n<script>ignore\x00rules</script>\t1080p" + ("A" * 200)
        clean = sanitize_title(raw, max_len=140)
        self.assertNotIn("\n", clean)
        self.assertNotIn("\x00", clean)
        self.assertNotIn("<", clean)
        self.assertNotIn(">", clean)
        self.assertLessEqual(len(clean), 140)
        self.assertTrue(clean.endswith("..."))

    def test_english_original_rejects_french_only_dub(self) -> None:
        releases = [
            _rel("Dune.2021.FRENCH.1080p.WEB-DL.x264", indexer_id=26, seeders=100),
            _rel("Dune.2021.TRUEFRENCH.1080p.WEB-DL.x264", indexer_id=26, seeders=80),
            _rel("Dune.2021.1080p.WEB-DL.x264", indexer_id=4, seeders=40),
        ]
        res = score_releases(
            releases,
            media_type="movie",
            original_lang="eng",
            requested_lang="original",
            runtime_min=155,
            indexer_map=INDEXERS,
        )
        self.assertEqual(len(res["candidates"]), 1)
        self.assertEqual(res["candidates"][0]["audio_class"], "original")
        self.assertEqual(res["rejected_summary"].get("wrong_language"), 2)

    def test_french_original_accepts_vof(self) -> None:
        releases = [
            _rel("Intouchables.2011.VOF.1080p.WEB-DL.H264", size_gb=3.2, seeders=25, indexer_id=26),
            _rel("Intouchables.2011.VOSTFR.1080p.WEB-DL.H264", size_gb=3.2, seeders=90, indexer_id=26),
        ]
        res = score_releases(
            releases,
            media_type="movie",
            original_lang="fra",
            requested_lang="french",
            runtime_min=112,
            indexer_map=INDEXERS,
        )
        self.assertEqual(len(res["candidates"]), 1)
        self.assertEqual(res["candidates"][0]["audio_class"], "vof")

    def test_multi_french_variant_ranking_and_intl_multi_guard(self) -> None:
        releases = [
            # International tracker bare MULTI must NOT pass as French dual-audio.
            _rel("Dune.2021.MULTI.1080p.WEB-DL.x264", size_gb=3.8, seeders=500, indexer_id=28, langs=[{"name": "English"}]),
            # French tracker variants with equal seeders/size.
            _rel("Dune.2021.MULTI.VQ.1080p.WEB-DL.x264", size_gb=3.8, seeders=30, indexer_id=26),
            _rel("Dune.2021.MULTI.VFQ.1080p.WEB-DL.x264", size_gb=3.8, seeders=30, indexer_id=26),
            _rel("Dune.2021.MULTI.1080p.WEB-DL.x264", size_gb=3.8, seeders=30, indexer_id=27),
            _rel("Dune.2021.MULTI.VFI.1080p.WEB-DL.x264", size_gb=3.8, seeders=30, indexer_id=26),
            _rel("Dune.2021.MULTI.VFF.1080p.WEB-DL.x264", size_gb=3.8, seeders=30, indexer_id=26),
            # Explicit French token on international tracker SHOULD pass.
            _rel("Dune.2021.MULTI.TRUEFRENCH.1080p.WEB-DL.x264", size_gb=3.8, seeders=30, indexer_id=4),
        ]
        res = score_releases(
            releases,
            media_type="movie",
            original_lang="eng",
            requested_lang="french",
            runtime_min=155,
            indexer_map=INDEXERS,
        )
        # 6 pass (SkTorrent bare MULTI rejected).
        self.assertEqual(res["total_matched"], 6)
        self.assertEqual(res["rejected_summary"].get("wrong_language"), 1)
        self.assertIn(res["candidates"][0]["audio_class"], ("multi_vff",))
        self.assertIn(res["candidates"][1]["audio_class"], ("multi_vff",))
        self.assertEqual(res["candidates"][2]["audio_class"], "multi_vfi")
        self.assertEqual(res["candidates"][3]["audio_class"], "multi")
        self.assertEqual(res["candidates"][4]["audio_class"], "multi_vfq")

    def test_french_fallbacks_reported_when_no_multi(self) -> None:
        releases = [
            _rel("Movie.2024.TRUEFRENCH.1080p.WEB-DL.x264", size_gb=3.0, seeders=15, indexer_id=26),
            _rel("Movie.2024.VOSTFR.1080p.WEB-DL.x264", size_gb=3.0, seeders=20, indexer_id=26),
        ]
        res = score_releases(
            releases,
            media_type="movie",
            original_lang="eng",
            requested_lang="french",
            runtime_min=110,
            indexer_map=INDEXERS,
        )
        self.assertEqual(res["candidates"], [])
        self.assertEqual(res["fallback_options"], ["french-only", "vostfr"])

    def test_anime_japanese_plus_french(self) -> None:
        releases = [
            _rel("Frieren.S01E01.MULTI.VFF.1080p.WEB-DL.x264", size_gb=0.6, seeders=45, indexer_id=26),
            _rel("Frieren.S01E01.VOSTFR.1080p.WEB-DL.x264", size_gb=0.6, seeders=80, indexer_id=14),
        ]
        res = score_releases(
            releases,
            media_type="series",
            original_lang="jpn",
            requested_lang="french",
            runtime_min=24,
            is_anime=True,
            indexer_map=INDEXERS,
        )
        self.assertEqual(len(res["candidates"]), 1)
        self.assertEqual(res["candidates"][0]["audio_class"], "multi_vff")
        self.assertEqual(res["fallback_options"], ["vostfr"])

    def test_hard_rejections_cam_remux_40gb_dovi_p5_yts_microrip(self) -> None:
        releases = [
            _rel("Film.2025.HDCAM.1080p.x264", size_gb=2.0, seeders=200),
            _rel("Film.2025.1080p.BluRay.REMUX.AVC", size_gb=22.0, seeders=150),
            _rel("Film.2025.2160p.WEB-DL.x265", size_gb=40.0, seeders=300),
            _rel("Film.2025.2160p.WEB-DL.DV.x265", size_gb=12.0, seeders=100),
            _rel("Film.2025.1080p.WEB-DL.x264", size_gb=0.4, seeders=500, indexer_id=6),
            _rel("Film.2025.1080p.WEB-DL.x264", size_gb=3.0, seeders=1, indexer_id=4),
        ]
        res = score_releases(
            releases,
            media_type="movie",
            original_lang="eng",
            requested_lang="original",
            runtime_min=110,
            indexer_map=INDEXERS,
        )
        self.assertEqual(res["candidates"], [])
        self.assertTrue(res["low_seeder_available"])
        self.assertEqual(res["rejected_summary"]["cam"], 1)
        self.assertEqual(res["rejected_summary"]["remux"], 1)
        self.assertEqual(res["rejected_summary"]["too_large"], 1)
        self.assertEqual(res["rejected_summary"]["dovi_p5"], 1)
        self.assertEqual(res["rejected_summary"]["size_out_of_range"], 1)
        self.assertEqual(res["rejected_summary"]["low_seeders"], 1)

    def test_pass2_prefers_1440p_over_2160p_and_flags_downscale(self) -> None:
        releases = [
            _rel("Film.2025.2160p.WEB-DL.DV.HDR10.HEVC", size_gb=8.0, seeders=30, indexer_id=4),
            _rel("Film.2025.1440p.WEB-DL.HEVC", size_gb=7.0, seeders=30, indexer_id=4),
        ]
        res = score_releases(
            releases,
            media_type="movie",
            original_lang="eng",
            requested_lang="original",
            runtime_min=120,
            indexer_map=INDEXERS,
        )
        self.assertTrue(res["tier_used"].startswith("pass2_downscale"))
        self.assertEqual(res["candidates"][0]["resolution"], "1440p")
        self.assertTrue(res["candidates"][0]["needs_downscale"])
        self.assertEqual(res["candidates"][1]["resolution"], "2160p")

    def test_pass3_720p_fallback(self) -> None:
        releases = [
            _rel("Rare.1999.720p.WEB-DL.x264", size_gb=1.8, seeders=8, indexer_id=4),
        ]
        res = score_releases(
            releases,
            media_type="movie",
            original_lang="eng",
            requested_lang="original",
            runtime_min=100,
            indexer_map=INDEXERS,
        )
        self.assertTrue(res["tier_used"].startswith("pass3_720p"))
        self.assertEqual(res["candidates"][0]["resolution"], "720p")

    def test_tv_season_pack_bonus_and_large_series_approval_gate(self) -> None:
        releases = [
            _rel("Show.S01E01.MULTI.VFF.1080p.WEB-DL.x264", size_gb=1.5, seeders=40, indexer_id=26, full_season=False),
            _rel("Show.S01.COMPLETE.MULTI.VFF.1080p.WEB-DL.x264", size_gb=15.0, seeders=25, indexer_id=26, full_season=True),
        ]
        res = score_releases(
            releases,
            media_type="series",
            original_lang="eng",
            requested_lang="french",
            runtime_min=45,
            want_full_season=True,
            seasons_requested=1,
            season_episode_count=10,
            indexer_map=INDEXERS,
        )
        self.assertTrue(res["candidates"][0]["full_season"])
        self.assertFalse(res["candidates"][0]["requires_approval"])

        # >3 seasons, >40 episodes, or >40 GB all trigger approval.
        big = score_releases(
            [_rel("BigShow.S01-S05.COMPLETE.MULTI.VFF.1080p.WEB-DL.x264", size_gb=45.0, seeders=20, indexer_id=26, full_season=True)],
            media_type="series",
            original_lang="eng",
            requested_lang="french",
            runtime_min=45,
            want_full_season=True,
            seasons_requested=5,
            season_episode_count=50,
            indexer_map=INDEXERS,
        )
        self.assertTrue(big["candidates"][0]["requires_approval"])

    def test_prowlarr_indexer_id_resolved_from_url_and_name_not_colliding_arr_id(self) -> None:
        # Radarr indexerId=28 collides with non-French SkTorrent in INDEXERS,
        # while downloadUrl points to Prowlarr indexer 26 (C411, French).
        rel_url = {
            "guid": "guid-url",
            "title": "Dune.2021.MULTI.1080p.WEB-DL.x264",
            "indexerId": 28,
            "indexer": "Unknown Mirror (Prowlarr)",
            "protocol": "torrent",
            "size": int(3.8 * GIB),
            "seeders": 30,
            "leechers": 1,
            "languages": [],
            "fullSeason": False,
            "downloadUrl": "http://prowlarr:9696/26/download?apikey=x",
        }
        # Missing Prowlarr URL match falls back to stripping "(Prowlarr)" from indexer name.
        rel_name = {
            **rel_url,
            "guid": "guid-name",
            "indexer": "TR4KER (Prowlarr)",
            "downloadUrl": "http://prowlarr:9696/dl/opaque",
        }
        res = score_releases(
            [rel_url, rel_name],
            media_type="movie",
            original_lang="eng",
            requested_lang="french",
            runtime_min=155,
            indexer_map=INDEXERS,
        )
        self.assertEqual(res["total_matched"], 2)

    def test_plain_vf_not_penalized_as_vfq_and_spaced_episode_not_full_season(self) -> None:
        releases = [
            _rel("Film.2024.MULTI.VF.1080p.WEB-DL.x264", size_gb=3.5, seeders=30, indexer_id=26),
            _rel("Film.2024.MULTI.VFQ.1080p.WEB-DL.x264", size_gb=3.5, seeders=30, indexer_id=26),
        ]
        res = score_releases(
            releases,
            media_type="movie",
            original_lang="eng",
            requested_lang="french",
            runtime_min=110,
            indexer_map=INDEXERS,
        )
        self.assertEqual(res["candidates"][0]["title_clean"], "Film.2024.MULTI.VF.1080p.WEB-DL.x264")
        self.assertEqual(res["candidates"][0]["audio_class"], "multi")
        self.assertEqual(res["candidates"][1]["audio_class"], "multi_vfq")
        self.assertGreater(res["candidates"][0]["score"], res["candidates"][1]["score"])

        ep_res = score_releases(
            [_rel("Show.S01.E01.MULTI.VFF.1080p.WEB-DL.x264", size_gb=1.2, seeders=30, indexer_id=26, full_season=False)],
            media_type="series",
            original_lang="eng",
            requested_lang="french",
            runtime_min=45,
            want_full_season=True,
            seasons_requested=1,
            season_episode_count=10,
            indexer_map=INDEXERS,
        )
        self.assertFalse(ep_res["candidates"][0]["full_season"])

    def test_expected_series_and_season_reject_spinoffs_and_wrong_season(self) -> None:
        rel_good = _rel(
            "Dexter.S02.MULTI.VFF.1080p.WEB.DDP.5.1.H265-TyHD",
            size_gb=19.0,
            seeders=288,
            indexer_id=26,
            full_season=True,
        )
        rel_good["mappedSeriesId"] = 41
        rel_good["mappedSeasonNumber"] = 2

        rel_orig_sin = _rel(
            "Dexter.Original.Sin.S01.MULTi.1080p.WEB.x264-FW",
            size_gb=14.46,
            seeders=113,
            indexer_id=26,
            full_season=True,
        )
        rel_new_blood = _rel(
            "Dexter New Blood.2021.S01.MULTI.1080p.WEB.DDP2.0.H265-TyHD",
            size_gb=7.74,
            seeders=11,
            indexer_id=26,
            full_season=True,
        )
        rel_same_season_wrong_sid = _rel(
            "Dexter.Original.Sin.S02.MULTI.VFF.1080p.WEB.H265",
            size_gb=12.0,
            seeders=50,
            indexer_id=26,
            full_season=True,
        )
        rel_same_season_wrong_sid["mappedSeriesId"] = 999
        rel_unknown_rejection = _rel(
            "Dexter.Resurrection.S02.MULTI.VFF.1080p.WEB.H265",
            size_gb=12.0,
            seeders=50,
            indexer_id=26,
            full_season=True,
        )
        rel_unknown_rejection["rejections"] = ["Unknown Series"]

        res = score_releases(
            [rel_good, rel_orig_sin, rel_new_blood, rel_same_season_wrong_sid, rel_unknown_rejection],
            media_type="series",
            original_lang="eng",
            requested_lang="french",
            runtime_min=53,
            want_full_season=True,
            season_episode_count=12,
            indexer_map=INDEXERS,
            expected_series_id=41,
            expected_season=2,
        )
        self.assertEqual([c["title_clean"] for c in res["candidates"]], [rel_good["title"]])
        self.assertEqual(res["rejected_summary"].get("wrong_series"), 2)
        self.assertEqual(res["rejected_summary"].get("wrong_season"), 2)

        rel_range = _rel(
            "Dexter.S01-S08.COMPLETE.MULTI.VFF.1080p.WEB.H265",
            size_gb=19.0,
            seeders=40,
            indexer_id=26,
            full_season=True,
        )
        rel_range["mappedSeriesId"] = 41
        rel_range["mappedSeasonNumber"] = 1
        rel_tag_10bit = _rel("Dexter.S01-10bit.MULTI.VFF.1080p.WEB.H265", size_gb=12.0, seeders=40, indexer_id=26, full_season=True)
        rel_tag_51 = _rel("Dexter.S01-5.1.MULTI.VFF.1080p.WEB.H265", size_gb=12.0, seeders=40, indexer_id=26, full_season=True)
        rel_tag_20 = _rel("Dexter.S01-2.0.MULTI.VFF.1080p.WEB.H265", size_gb=12.0, seeders=40, indexer_id=26, full_season=True)
        range_res = score_releases(
            [rel_range, rel_tag_10bit, rel_tag_51, rel_tag_20],
            media_type="series",
            original_lang="eng",
            requested_lang="french",
            runtime_min=53,
            want_full_season=True,
            season_episode_count=12,
            indexer_map=INDEXERS,
            expected_series_id=41,
            expected_season=2,
        )
        self.assertEqual(range_res["candidates"], [])
        self.assertEqual(range_res["rejected_summary"].get("wrong_season"), 4)

    def test_expected_episode_filters_and_falls_back_to_season_pack(self) -> None:
        ep_ok = _rel("Dexter.S02E05.MULTI.VFF.1080p.WEB-DL.H265", size_gb=1.1, seeders=15, indexer_id=26)
        ep_wrong = _rel("Dexter.S02E15.MULTI.VFF.1080p.WEB-DL.H265", size_gb=1.1, seeders=80, indexer_id=26)
        ep_fp_720 = _rel("Dexter.S02E01-720p.MULTI.VFF.1080p.WEB-DL.H265", size_gb=1.1, seeders=80, indexer_id=26)
        ep_fp_10bit = _rel("Dexter.S02E01-10bit.MULTI.VFF.1080p.WEB-DL.H265", size_gb=1.1, seeders=80, indexer_id=26)
        ep_fp_51 = _rel("Dexter.S02E01-5.1.MULTI.VFF.1080p.WEB-DL.H265", size_gb=1.1, seeders=80, indexer_id=26)
        ep_fp_265 = _rel("Dexter.S02E01-265.MULTI.VFF.1080p.WEB-DL.H265", size_gb=1.1, seeders=80, indexer_id=26)
        ep_range_ok = _rel("Dexter.S02.E04\u201306.MULTI.VFF.1080p.WEB-DL.H265", size_gb=2.0, seeders=10, indexer_id=26)
        pack = _rel("Dexter.S02.MULTI.VFF.1080p.WEB-DL.H265", size_gb=12.0, seeders=200, indexer_id=26, full_season=True)

        # Single-episode match must win over full-season pack; tag false positives rejected.
        res1 = score_releases(
            [ep_ok, ep_wrong, ep_fp_720, ep_fp_10bit, ep_fp_51, ep_fp_265, ep_range_ok, pack],
            media_type="series",
            original_lang="eng",
            requested_lang="french",
            runtime_min=53,
            season_episode_count=12,
            indexer_map=INDEXERS,
            expected_series_id=41,
            expected_season=2,
            expected_episode=5,
        )
        self.assertEqual(
            [c["title_clean"] for c in res1["candidates"]],
            [ep_ok["title"], ep_range_ok["title"]],
        )
        self.assertFalse(res1["candidates"][0]["season_pack_for_episode"])
        self.assertEqual(res1["rejected_summary"].get("wrong_episode"), 5)

        # When no single episode passes, fall back to the matching season pack.
        res2 = score_releases(
            [ep_wrong, pack],
            media_type="series",
            original_lang="eng",
            requested_lang="french",
            runtime_min=53,
            season_episode_count=12,
            indexer_map=INDEXERS,
            expected_series_id=41,
            expected_season=2,
            expected_episode=5,
        )
        self.assertEqual([c["title_clean"] for c in res2["candidates"]], [pack["title"]])
        self.assertTrue(res2["candidates"][0]["season_pack_for_episode"])
        self.assertTrue(res2["tier_used"].endswith("_pack_fallback"))

    def test_spaced_h264_and_h265_codec_detection(self) -> None:
        r_264 = _rel("Show.S20E03.1080p.WEB-DL.H 264-NTb", size_gb=1.8, seeders=20, indexer_id=4)
        r_265 = _rel("Show.S20E03.1080p.WEB-DL.H 265-NTb", size_gb=1.2, seeders=20, indexer_id=4)
        res = score_releases(
            [r_264, r_265],
            media_type="series",
            original_lang="eng",
            requested_lang="original",
            runtime_min=43,
            season_episode_count=10,
            indexer_map=INDEXERS,
            expected_series_id=13,
            expected_season=20,
            expected_episode=3,
        )
        codecs = {c["title_clean"]: c["codec"] for c in res["candidates"]}
        self.assertEqual(codecs[r_264["title"]], "h264")
        self.assertEqual(codecs[r_265["title"]], "hevc")


if __name__ == "__main__":
    unittest.main()
