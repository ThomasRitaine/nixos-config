#!/usr/bin/env python3
"""Deterministic release classifier and ranker for Cinemistou request bot."""

from __future__ import annotations

import math
import re
from typing import Any

# Boundary matching that treats dots, underscores, hyphens, and brackets as separators.
_B_START = r"(?<![A-Za-z0-9])"
_B_END = r"(?![A-Za-z0-9])"


def _tok(pattern: str) -> re.Pattern[str]:
    return re.compile(f"{_B_START}(?:{pattern}){_B_END}", re.IGNORECASE)


_CTRL_RE = re.compile(r"[\x00-\x1f\x7f<>]+")
_WS_RE = re.compile(r"\s+")

_RE_CAM = _tok(r"CAM|HDCAM|TS|TELESYNC|TC|TELECINE|SCREENER|SCR|WORKPRINT|PDTV")
_RE_REMUX = _tok(r"BR-?DISK|BDMV|ISO|REMUX")
_RE_3D = _tok(r"3D|HSBS|SBS|HOU")
_RE_EXTRAS = _tok(r"EXTRAS?|SAMPLE")

_RE_DOVI = _tok(r"DV|DoVi|Dolby[\s._-]?Vision")
_RE_HDR_OR_SDR = _tok(r"HDR10\+?|HDR|SDR")

_RE_2160 = _tok(r"2160p|4K|UHD")
_RE_1440 = _tok(r"1440p|2K")
_RE_1080 = _tok(r"1080p")
_RE_720 = _tok(r"720p")

_RE_WEBDL = _tok(r"WEB-?DL")
_RE_WEBRIP = _tok(r"WEBRip")
_RE_HDTV = _tok(r"HDTV")
_RE_BLURAY = _tok(r"Blu-?Ray|BDRip|BRRip")

_RE_HEVC = _tok(r"x265|H[.\s-]?265|HEVC")
_RE_H264 = _tok(r"x264|H[.\s-]?264|AVC")
_RE_AV1 = _tok(r"AV1")
_RE_LEGACY_CODEC = _tok(r"VC-?1|MPEG-?2")

_RE_VFF = _tok(r"VFF|TRUEFRENCH")
_RE_VF2 = _tok(r"VF2|FR2")
_RE_VFI = _tok(r"VFI")
_RE_VOF = _tok(r"VOF")
_RE_VFB = _tok(r"VFB")
_RE_VFQ = _tok(r"VFQ")
_RE_VF_GENERIC = _tok(r"VF")
_RE_VQ = _tok(r"VQ|VOQ")
_RE_VOSTFR = _tok(r"VOSTFR|SUBFRENCH|VOST")
_RE_FRENCH_GENERIC = _tok(r"FRENCH|FRA|FRE")
_RE_MULTI = _tok(r"MULTI|DUAL(?:[\s._-]?AUDIO)?")
_RE_FULL_SEASON = _tok(r"S\d{1,2}(?:[\s._-]*(?:COMPLETE|INTEGRALE))?|COMPLETE|INTEGRALE")
_RE_EPISODE = _tok(r"S\d{1,2}[\s._-]?E\d{1,3}")
_RE_WRONG_SERIES_REJECTION = re.compile(
    r"unknown series|wrong series|invalid season or episode", re.IGNORECASE
)
_RE_MULTI_SEASON_RANGE = re.compile(
    r"(?<![A-Za-z0-9])S(\d{1,2})\s*[-\u2013]\s*(?:S(\d{1,2})(?![0-9])|(\d{1,2})(?![A-Za-z0-9]|\.\d(?!\d{2,3}p(?![A-Za-z0-9]))))",
    re.IGNORECASE,
)
_RE_SEASON_TOKEN = re.compile(
    r"(?<![A-Za-z0-9])S(\d{1,2})(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])S(\d{1,2})[._ -]?E\d{1,3}"
    r"|(?<![A-Za-z0-9])(?:Season|Saison)[\s._-]*(\d{1,2})(?![0-9])",
    re.IGNORECASE,
)
_RE_EP_RANGE = re.compile(
    r"(?<![A-Za-z0-9])S(\d{1,2})[._ -]?E(\d{1,3})\s*[-\u2013]\s*(?:E(\d{1,3})(?![0-9])|(\d{1,2})(?![A-Za-z0-9]|\.\d(?!\d{2,3}p(?![A-Za-z0-9]))))",
    re.IGNORECASE,
)

_GIB = 1024.0 ** 3
_MIB = 1024.0 ** 2

VALID_REQUESTED_LANGS = ("original", "french", "french-only", "vostfr")


def sanitize_title(raw: str, max_len: int = 140) -> str:
    """Strip control chars, angle brackets, and newlines from untrusted titles."""
    cleaned = _CTRL_RE.sub(" ", raw or "")
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def normalize_lang(lang: str | None) -> str:
    val = (lang or "").strip().lower()
    if val in ("fra", "fre", "fr", "french", "français", "francais"):
        return "fra"
    if val in ("eng", "en", "english", "anglais"):
        return "eng"
    if val in ("jpn", "ja", "japanese", "japonais"):
        return "jpn"
    if val in ("kor", "ko", "korean", "coréen", "coreen"):
        return "kor"
    if val in ("spa", "es", "spanish", "espagnol"):
        return "spa"
    if val in ("deu", "ger", "de", "german", "allemand"):
        return "deu"
    if val in ("ita", "it", "italian", "italien"):
        return "ita"
    return val[:3] if len(val) >= 2 else "und"


def is_french_original(original_lang: str | None) -> bool:
    return normalize_lang(original_lang) == "fra"


def _extract_resolution(title: str, release: dict[str, Any]) -> int:
    if _RE_2160.search(title):
        return 2160
    if _RE_1440.search(title):
        return 1440
    if _RE_1080.search(title):
        return 1080
    if _RE_720.search(title):
        return 720
    q = release.get("quality") or {}
    if isinstance(q, dict):
        inner = q.get("quality") or {}
        if isinstance(inner, dict):
            res = inner.get("resolution")
            if isinstance(res, int) and res > 0:
                return res
    return 0


def _extract_source(title: str) -> tuple[str, int]:
    if _RE_WEBDL.search(title):
        return ("WEB-DL", 30)
    if _RE_WEBRIP.search(title):
        return ("WEBRip", 20)
    if _RE_HDTV.search(title):
        return ("HDTV", 10)
    if _RE_BLURAY.search(title):
        return ("BluRay", 5)
    return ("Other", 0)


def _extract_codec(title: str) -> tuple[str, int]:
    if _RE_HEVC.search(title):
        return ("hevc", 15)
    if _RE_H264.search(title):
        return ("h264", 15)
    if _RE_AV1.search(title):
        return ("av1", -25)
    if _RE_LEGACY_CODEC.search(title):
        return ("legacy", -25)
    return ("unknown", 0)


def _arr_languages(release: dict[str, Any]) -> set[str]:
    langs: set[str] = set()
    for item in release.get("languages") or []:
        if isinstance(item, dict):
            name = item.get("name")
            if isinstance(name, str):
                langs.add(normalize_lang(name))
        elif isinstance(item, str):
            langs.add(normalize_lang(item))
    return langs


def classify_audio(
    title: str,
    release: dict[str, Any],
    *,
    is_french_indexer: bool,
    original_lang: str,
) -> dict[str, Any]:
    """Classify French/Original audio tokens with strict international MULTI guard."""
    has_vff = bool(_RE_VFF.search(title))
    has_vf2 = bool(_RE_VF2.search(title))
    has_vfi = bool(_RE_VFI.search(title))
    has_vof = bool(_RE_VOF.search(title))
    has_vfb = bool(_RE_VFB.search(title))
    has_vfq = bool(_RE_VFQ.search(title))
    has_vf_generic = bool(_RE_VF_GENERIC.search(title))
    has_vq = bool(_RE_VQ.search(title))
    has_vostfr = bool(_RE_VOSTFR.search(title))
    has_fr_generic = bool(_RE_FRENCH_GENERIC.search(title))
    has_multi = bool(_RE_MULTI.search(title))

    explicit_fr = any(
        (has_vff, has_vf2, has_vfi, has_vof, has_vfb, has_vfq, has_vf_generic, has_vq, has_fr_generic)
    )
    arr_langs = _arr_languages(release)
    orig_norm = normalize_lang(original_lang)
    arr_has_fr = "fra" in arr_langs
    arr_has_orig = orig_norm != "und" and orig_norm in arr_langs
    fr_orig = orig_norm == "fra"

    # TRaSH Guides guard: trust bare MULTI as Original+French ONLY on fr-FR indexers
    # (or when Radarr/Sonarr explicitly reports French).
    if has_multi and not has_vostfr:
        if is_french_indexer or explicit_fr or arr_has_fr:
            has_french = True
            has_original = True
        else:
            has_french = False
            has_original = arr_has_orig or not explicit_fr
    elif has_vostfr and not explicit_fr and not arr_has_fr:
        has_french = False
        has_original = True
    elif explicit_fr or arr_has_fr:
        has_french = True
        has_original = True if fr_orig else (has_multi or arr_has_orig)
    else:
        has_french = False
        has_original = True if not arr_langs else (arr_has_orig or "und" in arr_langs)

    # Audio variant scoring & human label.
    if has_vff or has_vf2 or has_vof:
        audio_pts = 20
        variant = "vof" if has_vof and not (has_vff or has_vf2) else ("vf2" if has_vf2 else "vff")
    elif has_vfi:
        audio_pts = 10
        variant = "vfi"
    elif has_vq:
        audio_pts = -40
        variant = "vq"
    elif has_vfq:
        audio_pts = -10
        variant = "vfq"
    elif has_vfb:
        audio_pts = 0
        variant = "vfb"
    elif has_multi:
        audio_pts = 0
        variant = "multi"
    elif has_vostfr:
        audio_pts = 0
        variant = "vostfr"
    elif explicit_fr or arr_has_fr:
        audio_pts = 0
        variant = "french"
    else:
        audio_pts = 0
        variant = "original"

    if has_french and has_original and not fr_orig:
        audio_class = f"multi_{variant}" if variant not in ("multi", "original") else "multi"
    elif has_french and fr_orig:
        audio_class = "vof" if variant == "vof" else f"french_{variant}" if variant != "french" else "french"
    elif has_french:
        audio_class = f"french_only_{variant}" if variant != "french" else "french_only"
    elif has_vostfr:
        audio_class = "vostfr"
    else:
        audio_class = "original"

    return {
        "has_french": has_french,
        "has_original": has_original,
        "has_vostfr": has_vostfr,
        "has_multi": has_multi,
        "explicit_fr": explicit_fr,
        "audio_pts": audio_pts,
        "audio_class": audio_class,
        "variant": variant,
    }


def _matches_language(
    audio: dict[str, Any],
    requested_lang: str,
    original_lang: str,
) -> bool:
    fr_orig = is_french_original(original_lang)
    has_fr = audio["has_french"]
    has_orig = audio["has_original"]
    has_vostfr = audio["has_vostfr"]

    if requested_lang == "original":
        if fr_orig:
            return has_fr and not (has_vostfr and not has_fr)
        # Reject dubbed-only French on non-French titles unless VOSTFR or multi.
        if has_fr and not has_orig:
            return False
        return has_orig

    if requested_lang == "french":
        if fr_orig:
            return has_fr
        # Primary pass requires dual audio (Original + French).
        return has_fr and has_orig

    if requested_lang == "french-only":
        return has_fr

    if requested_lang == "vostfr":
        return has_vostfr or (has_orig and not fr_orig) or (fr_orig and has_fr)

    return False


def _size_bonus(mb_per_min: float, target: float, half_width: float, peak: float) -> float:
    dist = abs(mb_per_min - target)
    if dist >= half_width:
        return 0.0
    return round(peak * (1.0 - dist / half_width), 2)


def _is_full_season(title: str, release: dict[str, Any]) -> bool:
    if release.get("fullSeason") is True:
        return True
    if _RE_EPISODE.search(title):
        return False
    return bool(_RE_FULL_SEASON.search(title))


def _is_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _season_matches_expected(title: str, release: dict[str, Any], expected_season: int) -> bool:
    # Reject multi-season packs (e.g. S01-S08) when a single season is requested
    # so approval gates, size envelopes, and season-folder ingest cannot be bypassed.
    for m in _RE_MULTI_SEASON_RANGE.finditer(title):
        s1 = int(m.group(1))
        s2 = int(m.group(2) or m.group(3))
        if s2 > s1:
            return False

    mapped_season = release.get("mappedSeasonNumber")
    if not _is_int(mapped_season):
        mapped_season = release.get("seasonNumber")
    if _is_int(mapped_season) and mapped_season != expected_season:
        return False

    found_seasons: set[int] = set()
    for m in _RE_SEASON_TOKEN.finditer(title):
        tok = m.group(1) or m.group(2) or m.group(3)
        if tok is not None:
            found_seasons.add(int(tok))
    if found_seasons and expected_season not in found_seasons:
        return False
    return True


def _episode_matches_expected(
    title: str,
    release: dict[str, Any],
    expected_season: int | None,
    expected_episode: int,
) -> bool:
    ep_nums = release.get("mappedEpisodeNumbers")
    if not isinstance(ep_nums, list) or not ep_nums:
        ep_nums = release.get("episodeNumbers")
    if isinstance(ep_nums, list) and ep_nums:
        parsed = [int(x) for x in ep_nums if _is_int(x)]
        if parsed:
            return expected_episode in parsed

    if expected_season is not None:
        if re.search(
            rf"(?<![A-Za-z0-9])S0*{expected_season}(?:[._ -]?E\d{{1,3}})*[._ -]?E0*{expected_episode}(?!\d)",
            title,
            re.IGNORECASE,
        ):
            return True
        for m in _RE_EP_RANGE.finditer(title):
            s_num = int(m.group(1))
            e1 = int(m.group(2))
            e2 = int(m.group(3) or m.group(4))
            if s_num == expected_season and e2 >= e1 and (e2 - e1) <= 10 and e1 <= expected_episode <= e2:
                return True
        return False

    return bool(
        re.search(
            rf"(?<![A-Za-z0-9])S\d{{1,2}}(?:[._ -]?E\d{{1,3}})*[._ -]?E0*{expected_episode}(?!\d)",
            title,
            re.IGNORECASE,
        )
    )


def score_releases(
    releases: list[dict[str, Any]],
    *,
    media_type: str,
    original_lang: str,
    requested_lang: str,
    runtime_min: int | None = None,
    indexer_map: dict[int, dict[str, Any]] | None = None,
    is_anime: bool = False,
    want_full_season: bool = False,
    seasons_requested: int = 1,
    season_episode_count: int = 1,
    min_seeders: int = 2,
    allow_oversized: bool = False,
    limit: int = 5,
    expected_series_id: int | None = None,
    expected_season: int | None = None,
    expected_episode: int | None = None,
) -> dict[str, Any]:
    """Filter and rank Radarr/Sonarr /api/v3/release entries deterministically."""
    if requested_lang not in VALID_REQUESTED_LANGS:
        raise ValueError(f"Unsupported requested_lang: {requested_lang}")

    indexer_map = indexer_map or {}
    indexer_by_name = {
        re.sub(r"\s*\(prowlarr\)\s*$", "", str(v.get("name") or ""), flags=re.IGNORECASE).strip().lower(): v
        for v in indexer_map.values()
        if v.get("name")
    }
    orig_norm = normalize_lang(original_lang)
    fr_orig = orig_norm == "fra"

    default_rt = 110 if media_type == "movie" else (24 if is_anime else 45)
    base_rt = runtime_min if (runtime_min and runtime_min > 0) else default_rt

    rejected: dict[str, int] = {}

    def bump(reason: str) -> None:
        rejected[reason] = rejected.get(reason, 0) + 1

    if expected_episode is not None:
        want_full_season = False

    pass1: list[dict[str, Any]] = []
    pass2: list[dict[str, Any]] = []
    pass3: list[dict[str, Any]] = []
    pack_pass1: list[dict[str, Any]] = []
    pack_pass2: list[dict[str, Any]] = []
    pack_pass3: list[dict[str, Any]] = []
    fallback_found: set[str] = set()
    low_seeder_hits = 0

    for rel in releases:
        raw_title = str(rel.get("title") or "")
        if not raw_title:
            bump("missing_title")
            continue

        # Only torrent releases are supported by qBittorrent workflow.
        protocol = str(rel.get("protocol") or "torrent").lower()
        if protocol != "torrent":
            bump("non_torrent")
            continue

        if media_type == "series":
            if expected_series_id is not None:
                mapped_sid = rel.get("mappedSeriesId")
                if not _is_int(mapped_sid) or mapped_sid <= 0:
                    mapped_sid = rel.get("seriesId")
                if _is_int(mapped_sid) and mapped_sid > 0 and mapped_sid != expected_series_id:
                    bump("wrong_series")
                    continue
                rejections = rel.get("rejections") or []
                if isinstance(rejections, list) and any(
                    _RE_WRONG_SERIES_REJECTION.search(str(r)) for r in rejections
                ):
                    bump("wrong_series")
                    continue
            if expected_season is not None and not _season_matches_expected(
                raw_title, rel, expected_season
            ):
                bump("wrong_season")
                continue

        if _RE_CAM.search(raw_title):
            bump("cam")
            continue
        if _RE_REMUX.search(raw_title):
            bump("remux")
            continue
        if _RE_3D.search(raw_title):
            bump("3d")
            continue
        if _RE_EXTRAS.search(raw_title):
            bump("extras")
            continue
        if _RE_DOVI.search(raw_title) and not _RE_HDR_OR_SDR.search(raw_title):
            bump("dovi_p5")
            continue

        seeders = int(rel.get("seeders") or 0)
        size_bytes = int(rel.get("size") or 0)
        if size_bytes <= 0:
            bump("zero_size")
            continue

        size_gb = size_bytes / _GIB
        full_season = media_type == "series" and _is_full_season(raw_title, rel)
        is_pack_for_episode = False
        if media_type == "series" and expected_episode is not None:
            if full_season:
                is_pack_for_episode = True
            elif not _episode_matches_expected(raw_title, rel, expected_season, expected_episode):
                bump("wrong_episode")
                continue
        ep_count = (
            1
            if media_type == "movie"
            else (max(1, season_episode_count) if full_season else 1)
        )
        effective_rt = base_rt * ep_count
        mb_per_min = (size_bytes / _MIB) / max(1, effective_rt)

        # Absolute disk safety ceiling.
        if not allow_oversized:
            if media_type == "movie" and size_gb > 25.0:
                bump("too_large")
                continue
            if media_type == "series" and not full_season and size_gb > 5.0:
                bump("too_large")
                continue
            if media_type == "series" and full_season and size_gb > 60.0:
                bump("too_large")
                continue

        res = _extract_resolution(raw_title, rel)
        if res not in (720, 1080, 1440, 2160):
            bump("unsupported_resolution")
            continue

        # Size envelope check per resolution tier.
        tier: int | None = None
        if res == 1080:
            max_tier_gb = 10.0 if media_type == "movie" else 2.5 * ep_count
            if 7.0 <= mb_per_min <= 65.0 and (allow_oversized or size_gb <= max_tier_gb):
                tier = 1
            else:
                bump("size_out_of_range")
                continue
        elif res in (1440, 2160):
            if mb_per_min <= 125.0:
                tier = 2
            else:
                bump("size_out_of_range")
                continue
        elif res == 720:
            if 5.0 <= mb_per_min <= 40.0:
                tier = 3
            else:
                bump("size_out_of_range")
                continue

        # Resolve Prowlarr indexer metadata reliably across Radarr/Sonarr's independent indexerId space.
        idx_meta: dict[str, Any] = {}
        dl_url = str(rel.get("downloadUrl") or "")
        m_prow = re.search(r"/(\d+)/download\b", dl_url)
        if m_prow:
            idx_meta = indexer_map.get(int(m_prow.group(1))) or {}
        if not idx_meta:
            rel_idx_name = re.sub(
                r"\s*\(prowlarr\)\s*$",
                "",
                str(rel.get("indexer") or ""),
                flags=re.IGNORECASE,
            ).strip().lower()
            if rel_idx_name:
                idx_meta = indexer_by_name.get(rel_idx_name) or {}
        idx_id = int(m_prow.group(1)) if m_prow else int(rel.get("indexerId") or 0)
        if not idx_meta and not m_prow and not rel.get("indexer"):
            idx_meta = indexer_map.get(idx_id) or {}
        is_fr_idx = bool(idx_meta.get("is_french", False))

        audio = classify_audio(
            raw_title,
            rel,
            is_french_indexer=is_fr_idx,
            original_lang=orig_norm,
        )

        lang_ok = _matches_language(audio, requested_lang, orig_norm)
        if not lang_ok:
            # Record viable fallback options when user requested dual-audio French.
            if requested_lang == "french" and not fr_orig and seeders >= min_seeders:
                if _matches_language(audio, "french-only", orig_norm):
                    fallback_found.add("french-only")
                if _matches_language(audio, "vostfr", orig_norm):
                    fallback_found.add("vostfr")
            bump("wrong_language")
            continue

        if seeders < min_seeders:
            if seeders == 1:
                low_seeder_hits += 1
            bump("low_seeders")
            continue

        source_name, source_pts = _extract_source(raw_title)
        codec_name, codec_pts = _extract_codec(raw_title)
        seeder_pts = 22.0 * math.log2(seeders + 1)

        if tier == 1:
            size_pts = _size_bonus(mb_per_min, target=25.0, half_width=35.0, peak=25.0)
            res_pts = 0
        elif tier == 2:
            size_pts = _size_bonus(mb_per_min, target=55.0, half_width=70.0, peak=15.0)
            res_pts = 10 if res == 1440 else 0
        else:
            size_pts = _size_bonus(mb_per_min, target=18.0, half_width=22.0, peak=15.0)
            res_pts = 0

        pack_pts = 35 if (want_full_season and full_season) else 0
        total_score = round(
            seeder_pts
            + source_pts
            + codec_pts
            + size_pts
            + audio["audio_pts"]
            + pack_pts
            + res_pts,
            2,
        )

        requires_approval = (
            seasons_requested > 3 or ep_count > 40 or size_gb > 40.0
        )

        entry = {
            "title_clean": sanitize_title(raw_title),
            "resolution": f"{res}p",
            "resolution_num": res,
            "source": source_name,
            "codec": codec_name,
            "audio_class": audio["audio_class"],
            "audio_variant": audio["variant"],
            "has_french": audio["has_french"],
            "has_original": audio["has_original"],
            "size_gb": round(size_gb, 2),
            "mb_per_min": round(mb_per_min, 1),
            "seeders": seeders,
            "leechers": int(rel.get("leechers") or 0),
            "full_season": full_season,
            "season_pack_for_episode": is_pack_for_episode,
            "episode_count": ep_count,
            "seasons_requested": seasons_requested,
            "needs_downscale": res > 1080 or codec_name in ("av1", "legacy"),
            "requires_approval": requires_approval,
            "indexer": sanitize_title(str(rel.get("indexer") or idx_meta.get("name") or ""), 64),
            "is_french_indexer": is_fr_idx,
            "is_private_tracker": bool(idx_meta.get("is_private", False)),
            "score": total_score,
            # Internal grab metadata (stripped from public/LLM responses).
            "_grab": {
                "guid": str(rel.get("guid") or ""),
                "indexer_id": idx_id,
                "protocol": protocol,
                "download_url": str(rel.get("downloadUrl") or ""),
                "magnet_url": str(rel.get("magnetUrl") or ""),
                "info_hash": str(rel.get("infoHash") or ""),
                "raw_title": raw_title,
                "size_bytes": size_bytes,
            },
        }

        if is_pack_for_episode:
            if tier == 1:
                pack_pass1.append(entry)
            elif tier == 2:
                pack_pass2.append(entry)
            else:
                pack_pass3.append(entry)
        elif tier == 1:
            pass1.append(entry)
        elif tier == 2:
            pass2.append(entry)
        else:
            pass3.append(entry)

    if pass1:
        chosen = pass1
        tier_used = f"pass1_1080p_{requested_lang}"
    elif pass2:
        chosen = pass2
        tier_used = f"pass2_downscale_{requested_lang}"
    elif pass3:
        chosen = pass3
        tier_used = f"pass3_720p_{requested_lang}"
    elif pack_pass1:
        chosen = pack_pass1
        tier_used = f"pass1_1080p_{requested_lang}_pack_fallback"
    elif pack_pass2:
        chosen = pack_pass2
        tier_used = f"pass2_downscale_{requested_lang}_pack_fallback"
    elif pack_pass3:
        chosen = pack_pass3
        tier_used = f"pass3_720p_{requested_lang}_pack_fallback"
    else:
        chosen = []
        tier_used = "none"

    chosen.sort(key=lambda c: (-c["score"], -c["seeders"], c["size_gb"]))
    top = chosen[: max(1, limit)]

    return {
        "tier_used": tier_used,
        "candidates": top,
        "total_matched": len(chosen),
        "fallback_options": sorted(fallback_found),
        "low_seeder_available": (not chosen and low_seeder_hits > 0),
        "rejected_summary": rejected,
    }


def to_public_candidate(cand: dict[str, Any], token: str, ttl_sec: int) -> dict[str, Any]:
    """Strip internal grab URLs/hashes before returning candidate info to LLM/CLI."""
    return {
        "candidate_token": token,
        "title_clean": cand["title_clean"],
        "resolution": cand["resolution"],
        "source": cand["source"],
        "codec": cand["codec"],
        "audio_class": cand["audio_class"],
        "size_gb": cand["size_gb"],
        "mb_per_min": cand["mb_per_min"],
        "seeders": cand["seeders"],
        "full_season": cand["full_season"],
        "season_pack_for_episode": bool(cand.get("season_pack_for_episode", False)),
        "episode_count": cand["episode_count"],
        "needs_downscale": cand["needs_downscale"],
        "requires_approval": cand["requires_approval"],
        "indexer": cand["indexer"],
        "is_french_indexer": cand["is_french_indexer"],
        "score": cand["score"],
        "expires_in_sec": ttl_sec,
    }
