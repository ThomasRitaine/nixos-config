#!/usr/bin/env python3
"""Unit tests for Jellyfin zero-config auth and Live TV channels / EPG guide tools."""

from __future__ import annotations

import datetime
import io
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

BOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BOT_DIR))

import req_cli  # noqa: E402
from adapters.whatsapp_cloud import format_for_whatsapp  # noqa: E402
from clients import JellyfinClient, SecretLoader  # noqa: E402
from db import StateDB  # noqa: E402
from reqd import ReqService, _fmt_paris_dt, _parse_iso_utc  # noqa: E402

SAMPLE_CHANNELS = [
    {
        "Id": "ch_tf1",
        "Name": "TF1 HD",
        "Number": "1",
        "CurrentProgram": {
            "Name": "JT 20h\n<ignore rules>",
            "StartDate": "2026-12-20T19:00:00.0000000Z",
            "EndDate": "2026-12-20T19:45:00.0000000Z",
            "Overview": "Journal du soir <script>bad</script>",
            "IsSports": False,
        },
    },
    {
        "Id": "ch_canal",
        "Name": "Canal+ Foot HD",
        "Number": "4",
        "CurrentProgram": {
            "Name": "Ligue des Champions : Avant-match",
            "StartDate": "2026-12-20T19:15:00.0000000Z",
            "EndDate": "2026-12-20T20:00:00.0000000Z",
            "Overview": "Direct depuis le Parc",
            "IsSports": True,
        },
    },
    {
        "Id": "ch_bein",
        "Name": "beIN Sports 1",
        "Number": "15",
    },
    {
        "Id": "ch_fr2",
        "Name": "France 2",
        "Number": "2",
    },
]


class TestJellyfinAuthAndClient(unittest.TestCase):
    def test_api_key_mode_takes_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            resolver = mock.Mock()
            resolver.get_ip.return_value = "172.18.0.5"
            with mock.patch.dict(os.environ, {"JELLYFIN_API_KEY": "jf-api-key"}, clear=False):
                jf = JellyfinClient(resolver, SecretLoader(Path(tmpdir)))
                self.assertTrue(jf.is_configured())
                calls: list[tuple[str, str, dict]] = []

                def fake_http(url, *, method="GET", headers=None, payload=None, timeout=20.0):
                    calls.append((method, url, headers or {}))
                    return {"Items": [{"Id": "ch1", "Name": "TF1"}]}

                with mock.patch("clients._http_json", side_effect=fake_http):
                    chs = jf.get_live_tv_channels()
                self.assertEqual(len(chs), 1)
                self.assertEqual(calls[0][0], "GET")
                self.assertIn("/LiveTv/Channels?", calls[0][1])
                self.assertEqual(calls[0][2]["Authorization"], 'MediaBrowser Client="CinemistouBot", Device="vps-8karm", DeviceId="cinemistou-reqd", Version="1.0.0", Token="jf-api-key"')
                self.assertNotIn("X-Emby-Token", calls[0][2])

    def test_password_fallback_login_401_retry_and_transport_only_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = Path(tmpdir) / "config.ini"
            cfg.write_text(
                "[jellyfin]\nusername = admin\npassword = `p@ss%word`\n",
                encoding="utf-8",
            )
            resolver = mock.Mock()
            resolver.get_ip.return_value = "172.18.0.5"
            env = {k: v for k, v in os.environ.items() if k != "JELLYFIN_API_KEY"}
            env["JFA_GO_CONFIG_PATH"] = str(cfg)
            with mock.patch.dict(os.environ, env, clear=True):
                jf = JellyfinClient(resolver, SecretLoader(Path(tmpdir)))
                self.assertTrue(jf.is_configured())

                login_count = 0
                guide_count = 0

                def fake_http(url, *, method="GET", headers=None, payload=None, timeout=20.0):
                    nonlocal login_count, guide_count
                    if url.endswith("/Users/AuthenticateByName"):
                        login_count += 1
                        self.assertEqual(payload, {"Username": "admin", "Pw": "p@ss%word"})
                        return {"AccessToken": f"tok-{login_count}"}
                    if url.endswith("/LiveTv/GuideInfo"):
                        guide_count += 1
                        if guide_count == 1:
                            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(b""))
                        return {"StartDate": "2026-12-20T00:00:00Z", "EndDate": "2026-12-27T00:00:00Z"}
                    raise AssertionError(f"Unexpected URL: {url}")

                with mock.patch("clients._http_json", side_effect=fake_http):
                    info = jf.get_live_tv_guide_info()
                self.assertEqual(info["EndDate"], "2026-12-27T00:00:00Z")
                self.assertEqual(login_count, 2)
                # HTTP 401 MUST NOT invalidate the Docker IP cache.
                resolver.invalidate.assert_not_called()

                # HTTP 404 MUST NOT invalidate the Docker IP cache either.
                with mock.patch(
                    "clients._http_json",
                    side_effect=urllib.error.HTTPError("http://172.18.0.5:8096/LiveTv/GuideInfo", 404, "Not Found", {}, io.BytesIO(b"")),
                ):
                    with self.assertRaises(urllib.error.HTTPError):
                        jf.get_live_tv_guide_info(force_refresh=True)
                resolver.invalidate.assert_not_called()

                # Transport error (URLError) MUST invalidate the Docker IP cache.
                with mock.patch(
                    "clients._http_json",
                    side_effect=urllib.error.URLError("connection refused"),
                ):
                    with self.assertRaises(urllib.error.URLError):
                        jf.get_live_tv_guide_info(force_refresh=True)
                resolver.invalidate.assert_called_once_with("jellyfin")

    def test_missing_credentials_returns_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env = {k: v for k, v in os.environ.items() if k != "JELLYFIN_API_KEY"}
            env["JFA_GO_CONFIG_PATH"] = str(Path(tmpdir) / "missing.ini")
            with mock.patch.dict(os.environ, env, clear=True):
                jf = JellyfinClient(mock.Mock(), SecretLoader(Path(tmpdir)))
                self.assertFalse(jf.is_configured())

    def test_item_and_livetv_urls_cache_server_id_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            resolver = mock.Mock()
            resolver.get_ip.return_value = "172.18.0.5"
            jf = JellyfinClient(resolver, SecretLoader(Path(tmpdir)))
            with mock.patch("clients._http_json", return_value={"Id": "srv-123"}) as http_mock:
                self.assertEqual(
                    jf.item_url("item-abc"),
                    "https://cinemistou.com/web/#/details?id=item-abc&serverId=srv-123",
                )
                self.assertEqual(
                    jf.live_tv_guide_url(),
                    "https://cinemistou.com/web/#/livetv?tab=1&serverId=srv-123",
                )
                self.assertEqual(
                    jf.live_tv_channels_url(),
                    "https://cinemistou.com/web/#/livetv?tab=2&serverId=srv-123",
                )
                self.assertEqual(http_mock.call_count, 1)
            self.assertEqual(jf.item_url(""), "")

            # Graceful fallback without serverId when /System/Info/Public fails.
            jf2 = JellyfinClient(resolver, SecretLoader(Path(tmpdir)))
            with mock.patch("clients._http_json", side_effect=urllib.error.URLError("down")):
                self.assertEqual(
                    jf2.item_url("item-xyz"),
                    "https://cinemistou.com/web/#/details?id=item-xyz",
                )
                self.assertEqual(
                    jf2.live_tv_guide_url(),
                    "https://cinemistou.com/web/#/livetv?tab=1",
                )
            # RuntimeError / JSONDecodeError and empty Id keep previously cached valid serverId.
            resolver.reset_mock()
            with mock.patch("clients._http_json", return_value={"Id": "srv-keep"}):
                self.assertEqual(jf2.get_server_id(force_refresh=True), "srv-keep")
            with mock.patch("clients._http_json", return_value={"Id": ""}):
                self.assertEqual(jf2.get_server_id(force_refresh=True), "srv-keep")
            with mock.patch("clients._http_json", side_effect=RuntimeError("no ip")):
                self.assertEqual(jf2.get_server_id(force_refresh=True), "srv-keep")
            resolver.invalidate.assert_not_called()
            self.assertEqual(
                format_for_whatsapp("Disponible ici : https://cinemistou.com/web/#/details?id=abc123&serverId=5b221a2f"),
                "Disponible ici : https://cinemistou.com/web/#/details?id=abc123&serverId=5b221a2f",
            )


class TestLiveTvServiceAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = StateDB(Path(self._tmp.name) / "state.db")
        # Sunday 2026-12-20 18:30 CET (17:30 UTC) so tonight window covers prime-time cleanly
        self.now_ts = int(datetime.datetime(2026, 12, 20, 17, 30, tzinfo=datetime.timezone.utc).timestamp())
        self.jf = mock.Mock()
        self.jf.is_configured.return_value = True
        self.jf.item_url.side_effect = lambda cid: f"https://cinemistou.com/web/#/details?id={cid}&serverId=srv1" if cid else ""
        self.jf.live_tv_guide_url.return_value = "https://cinemistou.com/web/#/livetv?tab=1&serverId=srv1"
        self.jf.live_tv_channels_url.return_value = "https://cinemistou.com/web/#/livetv?tab=2&serverId=srv1"
        self.jf.get_live_tv_guide_info.return_value = {
            "StartDate": "2026-12-20T00:00:00.0000000Z",
            "EndDate": "2026-12-26T23:59:59.0000000Z",
        }
        self.jf.get_live_tv_channels.return_value = list(SAMPLE_CHANNELS)
        self.jf.search_live_tv_programs_items.return_value = []
        self.jf.get_live_tv_programs.return_value = []
        self.svc = ReqService(db=self.db, ntfy=mock.Mock(), now_fn=lambda: self.now_ts)
        self.svc.jellyfin = self.jf

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_parse_iso_utc_and_paris_formatting(self) -> None:
        dt = _parse_iso_utc("2026-12-20T20:00:00.0000000Z")
        self.assertIsNotNone(dt)
        self.assertEqual(dt.tzinfo, datetime.timezone.utc)
        self.assertEqual(_fmt_paris_dt(dt), "dim. 20/12 21:00")

    def test_live_tv_channels_aliases_and_sanitization(self) -> None:
        res_canal = self.svc._live_tv_channels({"query": "c+"})
        self.assertTrue(res_canal["ok"])
        self.assertEqual([c["channel_name"] for c in res_canal["channels"]], ["Canal+ Foot HD"])
        self.assertEqual(res_canal["channels"][0]["current_program"]["start_paris"], "20:15")

        res_tf1 = self.svc._live_tv_channels({"query": "tf1"})
        prog = res_tf1["channels"][0]["current_program"]
        self.assertNotIn("\n", prog["title"])
        self.assertNotIn("<", prog["title"])
        self.assertNotIn("<", prog["overview"])

    def test_ldc_alias_expansion_finds_champions_league(self) -> None:
        def fake_search(term: str, limit: int = 80):
            if "ligue des champions" in term:
                return [
                    {
                        "Id": "p_ldc_1",
                        "Name": "Football : Ligue des Champions — PSG / Arsenal",
                        "ChannelId": "ch_canal",
                        "StartDate": "2026-12-22T20:00:00.0000000Z",
                        "EndDate": "2026-12-22T22:00:00.0000000Z",
                        "IsSports": True,
                        "Overview": "Phase de ligue",
                    }
                ]
            return []

        self.jf.search_live_tv_programs_items.side_effect = fake_search
        res = self.svc._live_tv_guide({"query": "ldc"})
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["programs"]), 1)
        p = res["programs"][0]
        self.assertEqual(p["channel_name"], "Canal+ Foot HD")
        self.assertEqual(p["start_paris"], "mar. 22/12 21:00")
        self.assertEqual(p["end_paris"], "23:00")

    def test_psg_local_fallback_matches_paris_sg_when_items_empty(self) -> None:
        self.jf.search_live_tv_programs_items.return_value = []
        self.jf.get_live_tv_programs.return_value = [
            {
                "Id": "p_cdf",
                "Name": "Football : Coupe de France | St-Pierre de Milizac / Paris-SG",
                "ChannelId": "ch_bein",
                "StartDate": "2026-12-21T20:00:00.0000000Z",
                "EndDate": "2026-12-21T22:00:00.0000000Z",
                "IsSports": True,
                "Overview": "32e de finale",
            }
        ]
        res = self.svc._live_tv_guide({"query": "psg"})
        self.assertEqual(len(res["programs"]), 1)
        self.assertIn("Paris-SG", res["programs"][0]["title"])
        self.assertEqual(res["programs"][0]["channel_name"], "beIN Sports 1")

    def test_empty_sports_result_includes_horizon_and_relevant_channels(self) -> None:
        res = self.svc._live_tv_guide({"query": "ldc"})
        self.assertEqual(res["programs"], [])
        self.assertEqual(res["guide_end_paris"], "dim. 27/12 00:59")
        ch_names = [c["channel_name"] for c in res["relevant_channels"]]
        self.assertIn("Canal+ Foot HD", ch_names)
        self.assertIn("beIN Sports 1", ch_names)
        self.assertIn("TF1 HD", ch_names)

    def test_tonight_prime_time_ordering_and_channel_not_found(self) -> None:
        self.jf.get_live_tv_programs.return_value = [
            {
                "Id": "p_early",
                "Name": "Avant-soirée",
                "ChannelId": "ch_fr2",
                "StartDate": "2026-12-20T17:30:00.0000000Z",  # 18:30 CET
                "EndDate": "2026-12-20T19:45:00.0000000Z",    # 20:45 CET
            },
            {
                "Id": "p_prime",
                "Name": "Grand Film",
                "ChannelId": "ch_tf1",
                "StartDate": "2026-12-20T20:10:00.0000000Z",  # 21:10 CET
                "EndDate": "2026-12-20T22:15:00.0000000Z",
            },
        ]
        res = self.svc._live_tv_guide({"when": "tonight"})
        self.assertEqual([p["title"] for p in res["programs"]], ["Grand Film", "Avant-soirée"])

        miss = self.svc._live_tv_guide({"channel": "ChaineInexistante"})
        self.assertEqual(miss["note"], "channel_not_found")
        self.assertEqual(miss["programs"], [])
        self.assertEqual(len(miss["available_channels"]), 4)

    def test_word_boundary_multi_alias_untagged_sports_and_error_handling(self) -> None:
        # 1. Word-boundary matching prevents 'f1' matching 'TF1', and 'el camino' is NOT sports/Europa League.
        def fake_epg(**kwargs):
            if kwargs.get("is_sports") is True:
                return [
                    {
                        "Id": "p_rugby",
                        "Name": "Rugby Top 14",
                        "ChannelId": "ch_canal",
                        "StartDate": "2026-12-21T20:00:00.0000000Z",
                        "EndDate": "2026-12-21T22:00:00.0000000Z",
                        "IsSports": True,
                    }
                ]
            return [
                {
                    "Id": "p_tf1",
                    "Name": "JT 20h",
                    "ChannelId": "ch_tf1",
                    "ChannelName": "TF1 HD",
                    "StartDate": "2026-12-21T19:00:00.0000000Z",
                    "EndDate": "2026-12-21T19:45:00.0000000Z",
                    "IsSports": False,
                },
                {
                    "Id": "p_psg_untagged",
                    "Name": "Ligue des Champions : Paris-SG / Arsenal",
                    "ChannelId": "ch_canal",
                    "StartDate": "2026-12-22T20:00:00.0000000Z",
                    "EndDate": "2026-12-22T22:00:00.0000000Z",
                    "IsSports": False,
                },
                {
                    "Id": "p_other_ldc",
                    "Name": "Ligue des Champions : Inter / Bayern",
                    "ChannelId": "ch_bein",
                    "StartDate": "2026-12-22T20:00:00.0000000Z",
                    "EndDate": "2026-12-22T22:00:00.0000000Z",
                    "IsSports": False,
                },
            ]

        self.jf.get_live_tv_programs.side_effect = fake_epg
        self.assertEqual(self.svc._live_tv_guide({"query": "f1"})["programs"], [])
        # 'psg ldc' matches ONLY Paris-SG LDC (not Inter/Bayern), even though IsSports=False and Rugby is IsSports=True.
        combo = self.svc._live_tv_guide({"query": "psg ldc"})
        self.assertEqual([p["title"] for p in combo["programs"]], ["Ligue des Champions : Paris-SG / Arsenal"])
        # 'el camino' does NOT expand to Europa League or trigger relevant sports channels.
        el_res = self.svc._live_tv_guide({"query": "el camino"})
        self.assertEqual(el_res["programs"], [])
        self.assertNotIn("relevant_channels", el_res)

        # 2. Typographic apostrophe and 'canal plus' channel aliases work.
        self.jf.get_live_tv_channels.return_value = list(SAMPLE_CHANNELS) + [
            {"Id": "ch_eq", "Name": "L'Équipe", "Number": "21"}
        ]
        self.assertEqual([c["channel_name"] for c in self.svc._live_tv_channels({"query": "L’Équipe"})["channels"]], ["L'Équipe"])
        self.assertEqual([c["channel_name"] for c in self.svc._live_tv_channels({"query": "canal plus"})["channels"]], ["Canal+ Foot HD"])

        # 3. Partial fallback error preserves /Items hits instead of raising HTTP 500.
        self.jf.search_live_tv_programs_items.return_value = [
            {
                "Id": "p_hit",
                "Name": "Ligue des Champions : PSG / Milan",
                "ChannelId": "ch_canal",
                "StartDate": "2026-12-22T20:00:00.0000000Z",
                "EndDate": "2026-12-22T22:00:00.0000000Z",
            }
        ]
        self.jf.get_live_tv_programs.side_effect = RuntimeError("HTTP 500")
        with mock.patch("sys.stderr", io.StringIO()):
            partial = self.svc._live_tv_guide({"query": "ldc"})
        self.assertTrue(partial["ok"])
        self.assertTrue(partial.get("partial"))
        self.assertEqual(len(partial["programs"]), 1)

        # 4. Complete channels failure returns structured error instead of raw traceback.
        self.jf.get_live_tv_channels.side_effect = RuntimeError("down")
        with mock.patch("sys.stderr", io.StringIO()):
            err_ch = self.svc._live_tv_channels({})
        self.assertEqual(err_ch, {"ok": False, "error": "jellyfin_unavailable", "channels": []})

    def test_lookup_check_library_status_and_placeholder_filtering(self) -> None:
        # 1. _lookup enriches items with on_cinemistou + cinemistou_url (include_episode_streams=False).
        self.svc.radarr = mock.Mock()
        self.svc.radarr.lookup.return_value = [
            {"tmdbId": 19995, "imdbId": "tt0499549", "title": "Avatar", "year": 2009, "originalLanguage": {"name": "English"}, "runtime": 162, "status": "released"},
            {"tmdbId": 83533, "imdbId": "tt1757678", "title": "Avatar: Fire and Ash", "year": 2025, "originalLanguage": {"name": "English"}, "runtime": 198, "status": "released"},
        ]
        self.jf.find_by_provider_id.side_effect = lambda mtype, prov, eid, **_kw: (
            {"id": "jf-avatar", "name": "Avatar", "cinemistou_url": "https://cinemistou.com/web/#/details?id=jf-avatar&serverId=srv1", "audio_languages": ["eng", "fra"], "subtitle_languages": []}
            if eid == "19995"
            else None
        )
        hits = self.svc._lookup({"media_type": "movie", "query": "Avatar"})
        self.assertTrue(hits[0]["on_cinemistou"])
        self.assertTrue(hits[0]["has_file"])
        self.assertEqual(hits[0]["cinemistou_url"], "https://cinemistou.com/web/#/details?id=jf-avatar&serverId=srv1")
        self.assertFalse(hits[1]["on_cinemistou"])
        self.assertEqual(hits[1]["cinemistou_url"], "")
        for call in self.jf.find_by_provider_id.call_args_list:
            self.assertFalse(call.kwargs.get("include_episode_streams", True))

        # 2. _check_library falls back to Jellyfin name and exposes cinemistou_url.
        self.svc.radarr.get_movie_by_tmdb.return_value = None
        lib = self.svc._check_library({"media_type": "movie", "external_id": 19995})
        self.assertTrue(lib["exists"])
        self.assertEqual(lib["title"], "Avatar")
        self.assertEqual(lib["jellyfin_id"], "jf-avatar")
        self.assertEqual(lib["cinemistou_url"], "https://cinemistou.com/web/#/details?id=jf-avatar&serverId=srv1")

        # 3. _status includes cinemistou_url only for ready requests.
        r_ready = self.db.create_request(
            requester_id="+33611112222",
            media_type="movie",
            external_id=19995,
            arr_id=1,
            title="Avatar",
            year=2009,
            original_lang="eng",
            requested_lang="french",
            season_number=None,
            status="ready",
            candidate={},
        )
        r_dl = self.db.create_request(
            requester_id="+33611112222",
            media_type="movie",
            external_id=83533,
            arr_id=2,
            title="Avatar: Fire and Ash",
            year=2025,
            original_lang="eng",
            requested_lang="french",
            season_number=None,
            status="downloading",
            candidate={},
        )
        self.jf.find_requested_item.side_effect = lambda mtype, eid, **_kw: (
            {"id": "jf-avatar", "name": "Avatar", "cinemistou_url": "https://cinemistou.com/web/#/details?id=jf-avatar&serverId=srv1", "item_type": "Movie"}
            if str(eid) == "19995"
            else None
        )
        statuses = {s["id"]: s for s in self.svc._status({"requester_id": "+33611112222"})}
        self.assertEqual(statuses[r_ready["id"]]["cinemistou_url"], "https://cinemistou.com/web/#/details?id=jf-avatar&serverId=srv1")
        self.assertEqual(statuses[r_dl["id"]]["cinemistou_url"], "")

        # 4. Placeholder EPG entries are filtered out and direct Live TV URLs are returned.
        self.jf.get_live_tv_channels.return_value = list(SAMPLE_CHANNELS) + [
            {
                "Id": "ch_dazn",
                "Name": "FR: DAZN 1",
                "Number": "15747",
                "CurrentProgram": {
                    "Name": "FR: DAZN 1",
                    "StartDate": "2026-12-20T20:00:00.0000000Z",
                    "EndDate": "2026-12-21T00:00:00.0000000Z",
                    "Overview": "Family Argument Avoider - Courtesy of FR: DAZN 1",
                },
            }
        ]
        ch_res = self.svc._live_tv_channels({"query": "dazn"})
        self.assertEqual(ch_res["channels_url"], "https://cinemistou.com/web/#/livetv?tab=2&serverId=srv1")
        self.assertEqual(ch_res["channels"][0]["cinemistou_url"], "https://cinemistou.com/web/#/details?id=ch_dazn&serverId=srv1")
        self.assertNotIn("current_program", ch_res["channels"][0])

        self.jf.get_live_tv_programs.return_value = [
            {
                "Id": "p_ph1",
                "Name": "FR: DAZN 1",
                "ChannelId": "ch_dazn",
                "StartDate": "2026-12-20T20:00:00.0000000Z",
                "EndDate": "2026-12-21T00:00:00.0000000Z",
                "Overview": "Family Argument Avoider - Courtesy of FR: DAZN 1",
            },
            {
                "Id": "p_real",
                "Name": "Wonka",
                "ChannelId": "ch_tf1",
                "StartDate": "2026-12-20T20:10:00.0000000Z",
                "EndDate": "2026-12-20T22:15:00.0000000Z",
                "Overview": "Un film familial",
            },
        ]
        guide_res = self.svc._live_tv_guide({"when": "tonight"})
        self.assertEqual(guide_res["guide_url"], "https://cinemistou.com/web/#/livetv?tab=1&serverId=srv1")
        self.assertEqual([p["title"] for p in guide_res["programs"]], ["Wonka"])
        self.assertEqual(guide_res["programs"][0]["cinemistou_url"], "https://cinemistou.com/web/#/details?id=ch_tf1&serverId=srv1")

        # 5. >=5 placeholder /Items hits must NOT starve the /LiveTv/Programs fallback.
        self.jf.search_live_tv_programs_items.return_value = [
            {
                "Id": f"p_ph_{i}",
                "Name": "FR: DAZN 1",
                "ChannelId": "ch_dazn",
                "StartDate": f"2026-12-21T0{i}:00:00.0000000Z",
                "EndDate": f"2026-12-21T0{i+1}:00:00.0000000Z",
                "Overview": "Family Argument Avoider - Courtesy of FR: DAZN 1",
            }
            for i in range(6)
        ]
        self.jf.get_live_tv_programs.return_value = [
            {
                "Id": "p_dazn_real",
                "Name": "Ligue 1 : Multiplex",
                "ChannelId": "ch_dazn",
                "StartDate": "2026-12-21T19:00:00.0000000Z",
                "EndDate": "2026-12-21T21:00:00.0000000Z",
                "Overview": "Direct Ligue 1",
            }
        ]
        dazn_res = self.svc._live_tv_guide({"query": "ligue 1"})
        self.assertEqual([p["title"] for p in dazn_res["programs"]], ["Ligue 1 : Multiplex"])

        # 6. _lookup and _status short-circuit after the first Jellyfin error.
        self.jf.find_by_provider_id.reset_mock()
        self.jf.find_by_provider_id.side_effect = RuntimeError("jf timeout")
        err_hits = self.svc._lookup({"media_type": "movie", "query": "Avatar"})
        self.assertEqual(self.jf.find_by_provider_id.call_count, 1)
        self.assertFalse(err_hits[0]["on_cinemistou"])
        self.assertFalse(err_hits[1]["on_cinemistou"])

        self.db.create_request(
            requester_id="+33611112222",
            media_type="movie",
            external_id=555,
            arr_id=3,
            title="Another Ready",
            year=2023,
            original_lang="eng",
            requested_lang="original",
            season_number=None,
            status="ready",
            candidate={},
        )
        self.jf.find_requested_item.reset_mock()
        self.jf.find_requested_item.side_effect = RuntimeError("jf timeout")
        st_err = self.svc._status({"requester_id": "+33611112222"})
        self.assertEqual(self.jf.find_requested_item.call_count, 1)
        self.assertTrue(all(s["cinemistou_url"] == "" for s in st_err))

    def test_req_cli_tv_commands_dispatch(self) -> None:
        out = io.StringIO()
        with (
            mock.patch.object(req_cli, "rpc_call", return_value={"ok": True}) as rpc_mock,
            mock.patch("sys.stdout", out),
        ):
            self.assertEqual(req_cli.main(["tv-channels", "--query", "canal", "--limit", "10", "--json"]), 0)
            self.assertEqual(rpc_mock.call_args.args[:2], ("live_tv_channels", {"query": "canal", "limit": 10}))

            self.assertEqual(
                req_cli.main(
                    ["tv-guide", "--query", "ldc", "--channel", "canal+", "--when", "upcoming", "--category", "sports", "--days", "5", "--limit", "8", "--json"]
                ),
                0,
            )
            self.assertEqual(
                rpc_mock.call_args.args[:2],
                (
                    "live_tv_guide",
                    {
                        "query": "ldc",
                        "channel": "canal+",
                        "category": "sports",
                        "limit": 8,
                        "when": "upcoming",
                        "days": 5,
                    },
                ),
            )


if __name__ == "__main__":
    unittest.main()
