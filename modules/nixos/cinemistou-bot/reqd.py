#!/usr/bin/env python3
"""Unix-socket JSON-RPC control-plane daemon for Cinemistou request bot (runs as app-manager)."""

from __future__ import annotations

import datetime
import hmac
import json
import os
import re
import secrets
import shutil
import signal
import socketserver
import sqlite3
import sys
import threading
import time
import traceback
import unicodedata
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from clients import (
    DockerResolver,
    JellyfinClient,
    JfaGoClient,
    NtfyClient,
    ProwlarrClient,
    QBittorrentClient,
    RadarrClient,
    SecretLoader,
    SmtpOtpSender,
    SonarrClient,
    TorrentAlreadyExistsError,
)
from db import StateDB, normalize_phone_id, sha256_hex
from scorer import (
    VALID_REQUESTED_LANGS,
    normalize_lang,
    sanitize_title,
    score_releases,
    to_public_candidate,
)

DEFAULT_SOCK_PATH = "/run/cinemistou-req/reqd.sock"
MIN_FREE_DISK_GB = 30.0
DOWNLOAD_CHECK_PATH = "/home/app-manager/applications/cinemistou/qbittorrent-downloads"
OTP_TTL_SEC = 15 * 60
OTP_MAX_ATTEMPTS = 5
OTP_MAX_RESENDS = 2
OTP_RESEND_COOLDOWN_SEC = 60

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_OTP_RE = re.compile(r"(?<!\d)(\d[\s-]?){5}\d(?!\d)")
_WS_NORM_RE = re.compile(r"\s+")
_ISO_FRAC_RE = re.compile(r"\.(\d+)(?=[Zz+-]|$)")
_FR_WEEKDAYS = ("lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim.")

_TV_QUERY_ALIASES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("ldc", "c1", "ucl", "champions league", "ligue des champions"), ("ligue des champions", "champions league", "uefa champions", "ldc")),
    (("c3", "europa league", "ligue europa"), ("ligue europa", "europa league")),
    (("l1", "ligue 1"), ("ligue 1",)),
    (("l2", "ligue 2"), ("ligue 2",)),
    (("cdf", "coupe de france"), ("coupe de france",)),
    (("cdm", "coupe du monde", "world cup"), ("coupe du monde", "world cup")),
    (("psg", "paris sg", "paris-sg", "paris saint-germain"), ("psg", "paris-sg", "paris sg", "paris saint-germain")),
    (("om", "olympique de marseille", "marseille"), ("olympique de marseille", "marseille")),
    (("ol", "olympique lyonnais", "lyon"), ("olympique lyonnais", "lyon")),
    (("f1", "formule 1"), ("formule 1", "f1", "grand prix")),
    (("motogp", "moto gp"), ("motogp", "moto gp")),
    (("top 14", "top14"), ("top 14", "top14")),
    (("nba",), ("nba",)),
    (("ufc", "mma"), ("ufc", "mma")),
    (("tennis", "roland garros", "roland-garros"), ("tennis", "roland garros", "roland-garros")),
    (("foot", "football"), ("football", "foot")),
)
_SPORTS_KEYWORDS = frozenset(
    {
        "ldc", "c1", "ucl", "champions league", "ligue des champions",
        "c3", "europa league", "ligue europa",
        "l1", "ligue 1", "l2", "ligue 2",
        "cdf", "coupe de france", "cdm", "coupe du monde", "world cup",
        "psg", "paris-sg", "paris sg", "paris saint-germain",
        "om", "marseille", "ol", "lyon",
        "f1", "formule 1", "motogp", "moto gp", "top 14", "top14",
        "nba", "ufc", "mma", "tennis", "roland garros", "roland-garros",
        "foot", "football", "match", "sport", "sports", "rugby", "basket",
    }
)
_CHANNEL_ALIASES: dict[str, tuple[str, ...]] = {
    "c+": ("canal+", "canal plus", "canal"),
    "canal": ("canal+", "canal"),
    "canal+": ("canal+", "canal"),
    "canal +": ("canal+", "canal"),
    "canal plus": ("canal+", "canal"),
    "fr2": ("france 2",),
    "f2": ("france 2",),
    "fr3": ("france 3",),
    "f3": ("france 3",),
    "fr4": ("france 4",),
    "f4": ("france 4",),
    "fr5": ("france 5",),
    "f5": ("france 5",),
    "lequipe": ("equipe", "l'equipe"),
    "l'equipe": ("equipe", "l'equipe"),
    "bein": ("bein",),
    "rmc": ("rmc",),
    "eurosport": ("eurosport",),
    "dazn": ("dazn",),
    "tf1": ("tf1",),
    "m6": ("m6",),
    "w9": ("w9",),
    "tmc": ("tmc",),
    "arte": ("arte",),
}
_SPORTS_CHANNEL_HINTS = ("canal", "bein", "rmc", "eurosport", "dazn", "equipe", "sport", "foot", "tf1", "m6", "france 2", "france 3")
_VALID_TV_WHEN = frozenset({"now", "tonight", "today", "tomorrow", "upcoming"})
_VALID_TV_CATEGORIES = frozenset({"all", "sports", "movie", "series", "news", "kids"})
_TV_STOPWORDS = frozenset({"le", "la", "les", "de", "du", "des", "un", "une", "et", "en", "au", "aux", "sur", "ce", "match"})


def _paris_tz() -> datetime.tzinfo:
    try:
        return ZoneInfo("Europe/Paris")
    except Exception:
        return datetime.timezone(datetime.timedelta(hours=1))


def _parse_iso_utc(raw: str | None) -> datetime.datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text[-1] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    text = _ISO_FRAC_RE.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), text)
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _fmt_iso_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_paris_dt(dt_utc: datetime.datetime | None) -> str:
    if dt_utc is None:
        return ""
    local = dt_utc.astimezone(_paris_tz())
    wd = _FR_WEEKDAYS[local.weekday()]
    return f"{wd} {local.strftime('%d/%m %H:%M')}"


def _fmt_paris_short(dt_utc: datetime.datetime | None) -> str:
    if dt_utc is None:
        return ""
    return dt_utc.astimezone(_paris_tz()).strftime("%H:%M")


def _word_match(term: str, haystack: str) -> bool:
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", haystack))


def _expand_tv_query_groups(query: str) -> list[list[str]]:
    """Expand a TV query into AND-joined synonym groups (preserving multi-term constraints like 'psg ldc')."""
    q = _norm_user_text(query)
    if not q:
        return []
    groups: list[list[str]] = []
    remaining = q

    # Longest triggers first so 'ligue des champions' consumes before shorter tokens.
    alias_pairs = sorted(
        ((tr, exps) for triggers, exps in _TV_QUERY_ALIASES for tr in triggers),
        key=lambda item: -len(item[0]),
    )
    matched_groups: set[tuple[str, ...]] = set()
    for trigger, exps in alias_pairs:
        pat = rf"(?<![a-z0-9]){re.escape(trigger)}(?![a-z0-9])"
        if re.search(pat, remaining):
            if exps not in matched_groups:
                matched_groups.add(exps)
                grp: list[str] = []
                for e in exps:
                    ne = _norm_user_text(e)
                    if ne and ne not in grp:
                        grp.append(ne)
                if grp:
                    groups.append(grp)
            remaining = _WS_NORM_RE.sub(" ", re.sub(pat, " ", remaining)).strip()

    for tok in remaining.split():
        if len(tok) >= 2 and tok not in _TV_STOPWORDS:
            groups.append([tok])

    if not groups:
        return [[q]]
    return groups


def _expand_tv_query(query: str) -> list[str]:
    terms: list[str] = []
    for grp in _expand_tv_query_groups(query):
        for t in grp:
            if t not in terms:
                terms.append(t)
    return terms


def _is_sports_query(query: str) -> bool:
    q = _norm_user_text(query)
    if not q:
        return False
    if q in _SPORTS_KEYWORDS:
        return True
    return any(_word_match(kw, q) for kw in _SPORTS_KEYWORDS)


def _channel_sort_key(ch: dict[str, Any]) -> tuple[int, int, str]:
    num_raw = str(ch.get("Number") or ch.get("ChannelNumber") or "").strip()
    if num_raw.isdigit():
        return (0, int(num_raw), _norm_user_text(str(ch.get("Name") or "")))
    return (1, 0, _norm_user_text(str(ch.get("Name") or "")))


def _match_tv_channels(query: str, channels: list[dict[str, Any]]) -> list[dict[str, Any]]:
    q = _norm_user_text(query)
    if not q:
        return list(channels)
    terms = [q]
    for alias, targets in _CHANNEL_ALIASES.items():
        if q == _norm_user_text(alias):
            for t in targets:
                nt = _norm_user_text(t)
                if nt and nt not in terms:
                    terms.append(nt)
    hits: list[dict[str, Any]] = []
    for ch in channels:
        name_norm = _norm_user_text(str(ch.get("Name") or ""))
        num_norm = _norm_user_text(str(ch.get("Number") or ch.get("ChannelNumber") or ""))
        if any(t == num_norm or t in name_norm for t in terms):
            hits.append(ch)
    return hits


def _program_matches_groups(prog: dict[str, Any], groups: list[list[str]]) -> bool:
    if not groups:
        return True
    parts = [
        str(prog.get("Name") or ""),
        str(prog.get("EpisodeTitle") or ""),
        str(prog.get("Overview") or ""),
        " ".join(str(g) for g in (prog.get("Genres") or [])),
        " ".join(str(t) for t in (prog.get("Tags") or [])),
    ]
    hay = _norm_user_text(" ".join(parts))
    return all(any(_word_match(term, hay) for term in grp) for grp in groups)


def _program_matches_terms(prog: dict[str, Any], terms: list[str], fallback_tokens: list[str]) -> bool:
    groups = [[t for t in terms]] if terms else []
    if groups:
        if _program_matches_groups(prog, groups):
            return True
    if fallback_tokens:
        return _program_matches_groups(prog, [[tok] for tok in fallback_tokens])
    return False


_PLACEHOLDER_OVERVIEWS = (
    "family argument avoider",
    "where insomniacs unite",
    "coffee not included",
)


def _is_placeholder_epg(prog: dict[str, Any], channel_name: str = "") -> bool:
    overview = _norm_user_text(str(prog.get("Overview") or ""))
    if any(marker in overview for marker in _PLACEHOLDER_OVERVIEWS):
        return True
    title = _norm_user_text(str(prog.get("Name") or ""))
    ch = _norm_user_text(channel_name or str(prog.get("ChannelName") or ""))
    if title and ch and title == ch and (not overview or "courtesy of" in overview):
        return True
    return False


def _program_matches_category(prog: dict[str, Any], category: str) -> bool:
    if category == "all":
        return True
    flag_map = {
        "sports": "IsSports",
        "movie": "IsMovie",
        "series": "IsSeries",
        "news": "IsNews",
        "kids": "IsKids",
    }
    flag = flag_map.get(category)
    if flag and bool(prog.get(flag)):
        return True
    if category == "sports":
        genres_tags = _norm_user_text(
            " ".join(str(x) for x in list(prog.get("Genres") or []) + list(prog.get("Tags") or []))
            + " "
            + str(prog.get("Name") or "")
        )
        return any(kw in genres_tags for kw in ("sport", "football", "rugby", "basket", "tennis", "formule 1"))
    return False


def extract_email(text: str) -> str | None:
    m = _EMAIL_RE.search(text or "")
    if not m:
        return None
    return m.group(0).strip(".").lower()


def extract_otp_code(text: str) -> str | None:
    m = _OTP_RE.search(text or "")
    if not m:
        return None
    digits = re.sub(r"\D", "", m.group(0))
    return digits if len(digits) == 6 else None


def mask_email(email: str) -> str:
    addr = (email or "").strip().lower()
    if "@" not in addr:
        return "***"
    local, domain = addr.split("@", 1)
    if not local:
        return f"***@{domain}"
    return f"{local[0]}***@{domain}"


def _norm_user_text(raw: str) -> str:
    cleaned = (raw or "").replace("\u2019", "'").replace("\u2018", "'")
    decomposed = unicodedata.normalize("NFKD", cleaned)
    ascii_ish = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return _WS_NORM_RE.sub(" ", ascii_ish.lower()).strip()


def _is_template_jfa_user(user: dict[str, Any]) -> bool:
    return str(user.get("name") or "").strip().lower().startswith("template-")


def match_jfa_users(query: str, users: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Match an enabled jfa-go user by accent-insensitive exact name/label, then tokens/prefix (>=3 chars)."""
    q = _norm_user_text(query)
    if len(q) < 2:
        return []
    enabled = [u for u in users if not u.get("disabled") and not _is_template_jfa_user(u)]
    exact = [
        u
        for u in enabled
        if _norm_user_text(str(u.get("name") or "")) == q
        or (u.get("label") and _norm_user_text(str(u.get("label") or "")) == q)
    ]
    if exact:
        return exact
    if len(q) < 3:
        return []
    q_tokens = set(q.split())
    partial: list[dict[str, Any]] = []
    for u in enabled:
        hay_name = _norm_user_text(str(u.get("name") or ""))
        hay_label = _norm_user_text(str(u.get("label") or ""))
        hay_tokens = set(hay_name.split()) | set(hay_label.split())
        if q_tokens.issubset(hay_tokens) or hay_name.startswith(q) or (hay_label and hay_label.startswith(q)):
            partial.append(u)
    return partial


def _free_disk_gb(path: str = DOWNLOAD_CHECK_PATH) -> float:
    target = path if os.path.exists(path) else "/"
    usage = shutil.disk_usage(target)
    return round(usage.free / (1024.0 ** 3), 2)


def _normalize_lookup_movie(item: dict[str, Any]) -> dict[str, Any]:
    imdb_id = str(item.get("imdbId") or "")
    orig_obj = item.get("originalLanguage") or {}
    orig_name = orig_obj.get("name") if isinstance(orig_obj, dict) else str(orig_obj)
    overview = sanitize_title(str(item.get("overview") or ""), max_len=240)
    return {
        "media_type": "movie",
        "external_id": int(item.get("tmdbId") or 0),
        "tmdb_id": int(item.get("tmdbId") or 0),
        "imdb_id": imdb_id,
        "imdb_url": f"https://www.imdb.com/title/{imdb_id}/" if imdb_id else "",
        "title": sanitize_title(str(item.get("title") or ""), 140),
        "year": item.get("year"),
        "original_language": normalize_lang(orig_name),
        "runtime_min": int(item.get("runtime") or 110),
        "seasons": 0,
        "status": str(item.get("status") or ""),
        "overview": overview,
        "in_arr": bool(item.get("id")),
        "has_file": bool(item.get("hasFile")),
    }


def _normalize_lookup_series(item: dict[str, Any]) -> dict[str, Any]:
    imdb_id = str(item.get("imdbId") or "")
    orig_obj = item.get("originalLanguage") or {}
    orig_name = orig_obj.get("name") if isinstance(orig_obj, dict) else str(orig_obj)
    seasons_raw = [
        s for s in (item.get("seasons") or []) if int(s.get("seasonNumber") or 0) > 0
    ]
    overview = sanitize_title(str(item.get("overview") or ""), max_len=240)
    series_type = str(item.get("seriesType") or "standard").lower()
    return {
        "media_type": "series",
        "external_id": int(item.get("tvdbId") or 0),
        "tvdb_id": int(item.get("tvdbId") or 0),
        "imdb_id": imdb_id,
        "imdb_url": f"https://www.imdb.com/title/{imdb_id}/" if imdb_id else "",
        "title": sanitize_title(str(item.get("title") or ""), 140),
        "year": item.get("year"),
        "original_language": normalize_lang(orig_name),
        "runtime_min": int(item.get("runtime") or (24 if series_type == "anime" else 45)),
        "series_type": series_type,
        "seasons": len(seasons_raw),
        "season_details": [
            {
                "season_number": int(s.get("seasonNumber") or 0),
                "episode_count": int(((s.get("statistics") or {}).get("totalEpisodeCount")) or 0),
            }
            for s in seasons_raw
        ],
        "status": str(item.get("status") or ""),
        "overview": overview,
        "in_arr": bool(item.get("id")),
        "has_file": bool(((item.get("statistics") or {}).get("episodeFileCount") or 0) > 0),
    }


def _format_req_scope(
    media_type: str,
    season_number: int | None,
    target_ep: int | None = None,
) -> str:
    if media_type != "series" or season_number is None:
        return ""
    if target_ep is not None:
        return f"S{int(season_number):02d}E{int(target_ep):02d}"
    return f"S{int(season_number):02d}"


def _format_req_title(req: dict[str, Any], target_ep: int | None = None) -> str:
    title = str(req.get("title") or "")
    scope = _format_req_scope(str(req.get("media_type") or ""), req.get("season_number"), target_ep)
    return f"{title} {scope}" if scope else title


class ReqService:
    def __init__(
        self,
        db: StateDB | None = None,
        *,
        jfa: JfaGoClient | None = None,
        mailer: SmtpOtpSender | None = None,
        ntfy: NtfyClient | None = None,
        now_fn: Callable[[], int] = lambda: int(time.time()),
    ) -> None:
        self.db = db or StateDB()
        self.secrets = SecretLoader()
        self.resolver = DockerResolver()
        self.prowlarr = ProwlarrClient(self.resolver, self.secrets)
        self.radarr = RadarrClient(self.resolver, self.secrets)
        self.sonarr = SonarrClient(self.resolver, self.secrets)
        self.jellyfin = JellyfinClient(self.resolver, self.secrets)
        self.qbt = QBittorrentClient()
        self.ntfy = ntfy or NtfyClient(self.resolver, self.secrets)
        self.jfa = jfa or JfaGoClient(self.resolver, self.secrets)
        self.mailer = mailer or SmtpOtpSender(self.secrets)
        self.now_fn = now_fn
        self._jf_locks_guard = threading.Lock()
        self._jf_locks: dict[str, threading.Lock] = {}
        self.db.recover_stale_processing_approvals(now=self.now_fn(), stale_after_sec=0)

    def _get_jf_lock(self, jf_id: str) -> threading.Lock:
        key = str(jf_id or "").strip()
        with self._jf_locks_guard:
            lock = self._jf_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._jf_locks[key] = lock
            return lock

    def handle(self, method: str, params: dict[str, Any]) -> Any:
        dispatch = {
            "ping": self._ping,
            "indexers": self._indexers,
            "lookup": self._lookup,
            "check_library": self._check_library,
            "search_releases": self._search_releases,
            "grab": self._grab,
            "approval_action": self._approval_action,
            "status": self._status,
            "users_list": self._users_list,
            "users_add": self._users_add,
            "users_remove": self._users_remove,
            "live_tv_channels": self._live_tv_channels,
            "live_tv_guide": self._live_tv_guide,
            "inbound_message": self._inbound_message,
            "onboarding_step": self._onboarding_step,
            "session_get": self._session_get,
            "session_update": self._session_update,
            "session_reset": self._session_reset,
            "quota_reserve_outbound": self._quota_reserve_outbound,
            "notifications_pending": self._notifications_pending,
            "notification_done": self._notification_done,
            "nudges_due": self._nudges_due,
            "nudge_sent": self._nudge_sent,
            "alert_admin": self._alert_admin,
            "retry_request": self._retry_request,
        }
        fn = dispatch.get(method)
        if not fn:
            raise ValueError(f"Unknown RPC method: {method}")
        return fn(params or {})

    def _ping(self, _: dict[str, Any]) -> dict[str, Any]:
        idx_map = self.prowlarr.get_indexers()
        enabled = [v for v in idx_map.values() if v.get("enable")]
        quota = self.db.get_outbound_quota()
        return {
            "ok": True,
            "free_disk_gb": _free_disk_gb(),
            "indexers_total": len(enabled),
            "indexers_french": sum(1 for v in enabled if v.get("is_french")),
            "indexers_private": sum(1 for v in enabled if v.get("is_private")),
            "jellyfin_configured": self.jellyfin.is_configured(),
            "ntfy_topic": self.secrets.ntfy_topic(),
            "ntfy_token_configured": bool(self.secrets.ntfy_token()),
            "wa_outbound_month": quota["year_month"],
            "wa_outbound_count": quota["count"],
            "wa_outbound_cap": 900,
        }

    def _indexers(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        idx_map = self.prowlarr.get_indexers(force_refresh=bool(params.get("refresh")))
        return sorted(idx_map.values(), key=lambda x: (not x["is_french"], x["name"].lower()))

    def _lookup(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        media_type = str(params.get("media_type") or "any").lower()
        query = str(params.get("query") or "").strip()
        year = params.get("year")
        if not query:
            raise ValueError("query is required")
        if media_type not in ("movie", "series", "any"):
            raise ValueError("media_type must be movie, series, or any")

        results: list[dict[str, Any]] = []
        if media_type in ("movie", "any"):
            for item in self.radarr.lookup(query)[:6]:
                results.append(_normalize_lookup_movie(item))
        if media_type in ("series", "any"):
            for item in self.sonarr.lookup(query)[:6]:
                results.append(_normalize_lookup_series(item))

        if year is not None:
            y = int(year)
            exact = [r for r in results if r.get("year") == y]
            if exact:
                results = exact
        results = results[:8]
        jf_available = self.jellyfin.is_configured()
        arr_enrich_budget = 2
        for r in results:
            jf_hit = None
            if jf_available and r.get("external_id"):
                provider = "Tmdb" if r["media_type"] == "movie" else "Tvdb"
                try:
                    jf_hit = self.jellyfin.find_by_provider_id(
                        r["media_type"],
                        provider,
                        str(r["external_id"]),
                        include_episode_streams=False,
                    )
                except Exception:
                    jf_available = False
                    jf_hit = None
            r["on_cinemistou"] = bool(jf_hit)
            r["cinemistou_url"] = str((jf_hit or {}).get("cinemistou_url") or "")
            if jf_hit:
                r["has_file"] = True
            if arr_enrich_budget > 0 and r["media_type"] == "series" and r.get("in_arr") and r.get("external_id"):
                details = r.get("season_details") or []
                if details and all(int(d.get("episode_count") or 0) == 0 for d in details):
                    arr_enrich_budget -= 1
                    try:
                        full = self.sonarr.get_series_by_tvdb(int(r["external_id"]))
                        counts = {
                            int(s.get("seasonNumber") or 0): int(
                                ((s.get("statistics") or {}).get("totalEpisodeCount")) or 0
                            )
                            for s in ((full or {}).get("seasons") or [])
                            if int(s.get("seasonNumber") or 0) > 0
                        }
                        if counts:
                            for d in details:
                                sn = int(d.get("season_number") or 0)
                                if sn in counts:
                                    d["episode_count"] = counts[sn]
                    except Exception:
                        pass
        return results

    def _check_library(self, params: dict[str, Any]) -> dict[str, Any]:
        media_type = str(params.get("media_type") or "").lower()
        ext_id = int(params.get("external_id") or 0)
        if media_type not in ("movie", "series") or ext_id <= 0:
            raise ValueError("media_type ('movie'|'series') and positive external_id required")

        audio_langs: set[str] = set()
        sub_langs: set[str] = set()
        exists = False
        has_file = False
        title = ""
        year = None
        orig_lang = "und"
        arr_id = None

        if media_type == "movie":
            item = self.radarr.get_movie_by_tmdb(ext_id)
            if item:
                exists = True
                arr_id = int(item["id"])
                title = sanitize_title(str(item.get("title") or ""))
                year = item.get("year")
                has_file = bool(item.get("hasFile"))
                orig_obj = item.get("originalLanguage") or {}
                orig_lang = normalize_lang(orig_obj.get("name") if isinstance(orig_obj, dict) else str(orig_obj))
                mf = item.get("movieFile") or {}
                mi = mf.get("mediaInfo") or {}
                for raw in str(mi.get("audioLanguages") or "").split("/"):
                    if raw.strip():
                        audio_langs.add(normalize_lang(raw))
                for raw in str(mi.get("subtitles") or "").split("/"):
                    if raw.strip():
                        sub_langs.add(normalize_lang(raw))
            try:
                jf = self.jellyfin.find_by_provider_id("movie", "Tmdb", str(ext_id))
            except Exception:
                jf = None
        else:
            item = self.sonarr.get_series_by_tvdb(ext_id)
            if item:
                exists = True
                arr_id = int(item["id"])
                title = sanitize_title(str(item.get("title") or ""))
                year = item.get("year")
                stats = item.get("statistics") or {}
                has_file = int(stats.get("episodeFileCount") or 0) > 0
                orig_obj = item.get("originalLanguage") or {}
                orig_lang = normalize_lang(orig_obj.get("name") if isinstance(orig_obj, dict) else str(orig_obj))
                if has_file:
                    try:
                        for ef in self.sonarr.get_episode_files(arr_id)[:10]:
                            mi = ef.get("mediaInfo") or {}
                            for raw in str(mi.get("audioLanguages") or "").split("/"):
                                if raw.strip():
                                    audio_langs.add(normalize_lang(raw))
                            for raw in str(mi.get("subtitles") or "").split("/"):
                                if raw.strip():
                                    sub_langs.add(normalize_lang(raw))
                    except Exception:
                        pass
            try:
                jf = self.jellyfin.find_by_provider_id("series", "Tvdb", str(ext_id))
            except Exception:
                jf = None

        if jf:
            exists = True
            has_file = True
            title = title or sanitize_title(str(jf.get("name") or ""))
            for lang in jf.get("audio_languages") or []:
                audio_langs.add(normalize_lang(lang))
            for lang in jf.get("subtitle_languages") or []:
                sub_langs.add(normalize_lang(lang))

        has_fr = "fra" in audio_langs
        return {
            "media_type": media_type,
            "external_id": ext_id,
            "arr_id": arr_id,
            "title": title,
            "year": year,
            "original_language": orig_lang,
            "exists": exists,
            "has_file": has_file,
            "jellyfin_id": str((jf or {}).get("id") or ""),
            "cinemistou_url": str((jf or {}).get("cinemistou_url") or ""),
            "audio_languages": sorted(audio_langs),
            "subtitle_languages": sorted(sub_langs),
            "needs_multi_upgrade": bool(has_file and orig_lang != "fra" and not has_fr),
        }

    def _search_releases(self, params: dict[str, Any]) -> dict[str, Any]:
        requester_id = str(params.get("requester_id") or "admin").strip()
        media_type = str(params.get("media_type") or "").lower()
        ext_id = int(params.get("external_id") or 0)
        requested_lang = str(params.get("requested_lang") or "original").lower()
        season_number = params.get("season_number")
        if season_number is not None:
            season_number = int(season_number)
        episode_number = params.get("episode_number")
        if episode_number is not None:
            if isinstance(episode_number, bool):
                raise ValueError("episode_number must be a positive integer")
            episode_number = int(episode_number)
            if episode_number <= 0:
                raise ValueError("episode_number must be a positive integer")
            if media_type != "series":
                raise ValueError("episode_number is only valid for series")
        replace_existing = bool(params.get("replace_existing"))
        if replace_existing and media_type != "series":
            raise ValueError("replace_existing is only valid for series")
        seasons_count = max(1, int(params.get("seasons_count") or 1))
        allow_low_seeders = bool(params.get("allow_low_seeders"))
        dry_run = bool(params.get("dry_run"))

        if media_type not in ("movie", "series") or ext_id <= 0:
            raise ValueError("media_type ('movie'|'series') and positive external_id required")
        if requested_lang not in VALID_REQUESTED_LANGS:
            raise ValueError(f"requested_lang must be one of {VALID_REQUESTED_LANGS}")

        idx_map = self.prowlarr.get_indexers()
        if media_type == "movie":
            item = self.radarr.get_movie_by_tmdb(ext_id)
            if not item:
                hits = self.radarr.lookup(f"tmdb:{ext_id}")
                if not hits:
                    raise ValueError(f"Movie tmdb:{ext_id} not found")
                if dry_run:
                    raise ValueError(f"Movie tmdb:{ext_id} not yet added to Radarr (disable --dry-run to add unmonitored stub)")
                item = self.radarr.add_unmonitored(hits[0])
            arr_id = int(item["id"])
            title = sanitize_title(str(item.get("title") or ""))
            year = item.get("year")
            orig_obj = item.get("originalLanguage") or {}
            orig_lang = normalize_lang(orig_obj.get("name") if isinstance(orig_obj, dict) else str(orig_obj))
            runtime_min = int(item.get("runtime") or 110)
            is_anime = False
            season_ep_count = 1
            raw_releases = self.radarr.get_releases(arr_id)
        else:
            item = self.sonarr.get_series_by_tvdb(ext_id)
            if not item:
                hits = self.sonarr.lookup(f"tvdb:{ext_id}")
                if not hits:
                    raise ValueError(f"Series tvdb:{ext_id} not found")
                if dry_run:
                    raise ValueError(f"Series tvdb:{ext_id} not yet added to Sonarr (disable --dry-run to add unmonitored stub)")
                item = self.sonarr.add_unmonitored(hits[0])
            arr_id = int(item["id"])
            title = sanitize_title(str(item.get("title") or ""))
            year = item.get("year")
            orig_obj = item.get("originalLanguage") or {}
            orig_lang = normalize_lang(orig_obj.get("name") if isinstance(orig_obj, dict) else str(orig_obj))
            is_anime = str(item.get("seriesType") or "").lower() == "anime"
            runtime_min = int(item.get("runtime") or (24 if is_anime else 45))
            season_ep_count = 10
            if season_number is None:
                non_special = [
                    s for s in (item.get("seasons") or []) if int(s.get("seasonNumber") or 0) > 0
                ]
                if len(non_special) == 1:
                    season_number = int(non_special[0]["seasonNumber"])
                else:
                    raise ValueError("season_number is required for multi-season series")
            for s in item.get("seasons") or []:
                if int(s.get("seasonNumber") or 0) == season_number:
                    cnt = int(((s.get("statistics") or {}).get("totalEpisodeCount")) or 0)
                    if cnt > 0:
                        season_ep_count = cnt
                    break
            if episode_number is not None:
                eps = self.sonarr.get_episodes(arr_id, season_number=season_number)
                ep_row = next(
                    (e for e in eps if int(e.get("episodeNumber") or -1) == episode_number),
                    None,
                )
                if not ep_row:
                    raise ValueError(
                        f"Episode S{season_number:02d}E{episode_number:02d} not found for {title}"
                    )
                raw_releases = self.sonarr.get_releases(arr_id, episode_id=int(ep_row["id"]))
            else:
                raw_releases = self.sonarr.get_releases(arr_id, season_number=season_number)

        scored = score_releases(
            raw_releases,
            media_type=media_type,
            original_lang=orig_lang,
            requested_lang=requested_lang,
            runtime_min=runtime_min,
            indexer_map=idx_map,
            is_anime=is_anime,
            want_full_season=(media_type == "series" and season_number is not None and episode_number is None),
            seasons_requested=seasons_count,
            season_episode_count=season_ep_count,
            min_seeders=1 if allow_low_seeders else 2,
            limit=5,
            expected_series_id=arr_id if media_type == "series" else None,
            expected_season=season_number if media_type == "series" else None,
            expected_episode=episode_number if media_type == "series" else None,
        )

        # Single-episode fallback: if no single-episode torrent passed, search the season pack list.
        if media_type == "series" and episode_number is not None and not scored["candidates"]:
            season_raw = self.sonarr.get_releases(arr_id, season_number=season_number)
            seen_keys = {
                str(r.get("guid") or r.get("infoHash") or f"{r.get('title')}|{r.get('size')}")
                for r in raw_releases
            }
            merged = list(raw_releases) + [
                r
                for r in season_raw
                if str(r.get("guid") or r.get("infoHash") or f"{r.get('title')}|{r.get('size')}") not in seen_keys
            ]
            scored = score_releases(
                merged,
                media_type=media_type,
                original_lang=orig_lang,
                requested_lang=requested_lang,
                runtime_min=runtime_min,
                indexer_map=idx_map,
                is_anime=is_anime,
                want_full_season=False,
                seasons_requested=seasons_count,
                season_episode_count=season_ep_count,
                min_seeders=1 if allow_low_seeders else 2,
                limit=5,
                expected_series_id=arr_id,
                expected_season=season_number,
                expected_episode=episode_number,
            )

        if episode_number is not None or replace_existing:
            target_meta: dict[str, Any] = {"replace_existing": replace_existing}
            if episode_number is not None:
                target_meta["episode_number"] = episode_number
            for cand in scored["candidates"]:
                cand["_target"] = dict(target_meta)

        ttl_sec = 1800
        tokens = self.db.mint_candidates(
            requester_id=requester_id,
            media_type=media_type,
            external_id=ext_id,
            arr_id=arr_id,
            title=title,
            year=year,
            original_lang=orig_lang,
            requested_lang=requested_lang,
            season_number=season_number,
            seasons_count=seasons_count,
            candidates=scored["candidates"],
            ttl_sec=ttl_sec,
        )
        public = [
            to_public_candidate(cand, tok, ttl_sec)
            for cand, tok in zip(scored["candidates"], tokens)
        ]

        return {
            "request_context": {
                "type": media_type,
                "external_id": ext_id,
                "title": title,
                "year": year,
                "original_language": orig_lang,
                "runtime_min": runtime_min,
                "requested_lang": requested_lang,
                "season_number": season_number,
                "episode_number": episode_number,
                "replace_existing": replace_existing,
                "seasons_count": seasons_count,
            },
            "tier_used": scored["tier_used"],
            "total_matched": scored["total_matched"],
            "candidates": public,
            "fallback_options": scored["fallback_options"],
            "low_seeder_available": scored["low_seeder_available"],
            "rejected_summary": scored["rejected_summary"],
        }

    def _enqueue_candidate(self, req_id: int, cand: dict[str, Any]) -> None:
        grab = cand["_grab"]
        torrent_bytes: bytes | None = None
        magnet_url: str | None = grab.get("magnet_url") or None
        dl_url = grab.get("download_url") or ""
        if dl_url:
            torrent_bytes, redirected_magnet = self.prowlarr.fetch_torrent_or_magnet(dl_url)
            if redirected_magnet:
                magnet_url = redirected_magnet
        try:
            self.qbt.add_torrent(
                torrent_bytes=torrent_bytes,
                magnet_url=magnet_url,
                tag=f"req-{req_id}",
            )
        except TorrentAlreadyExistsError:
            info_hash = str(grab.get("info_hash") or "").strip().lower()
            if not info_hash and magnet_url:
                m_btih = re.search(r"xt=urn:btih:([0-9a-fA-F]{40})(?![0-9a-fA-F])", magnet_url)
                if m_btih:
                    info_hash = m_btih.group(1).lower()
                else:
                    m_btmh = re.search(r"xt=urn:btmh:1220([0-9a-fA-F]{64})(?![0-9a-fA-F])", magnet_url)
                    if m_btmh:
                        info_hash = m_btmh.group(1).lower()
            existing = self.qbt.find_torrent_by_hash(info_hash) if info_hash else None
            if not existing:
                raise TorrentAlreadyExistsError(
                    f"Torrent already exists in qBittorrent (HTTP 409), could not locate hash={info_hash or 'unknown'}"
                )
            resolved_hash = str(existing.get("hash") or info_hash).lower()
            self.db.update_request(req_id, torrent_hash=resolved_hash)
            self.db.audit(
                "reqd",
                "reused_existing_torrent",
                {
                    "request_id": req_id,
                    "hash": resolved_hash,
                    "category": str(existing.get("category") or ""),
                },
            )

    def _grab(self, params: dict[str, Any]) -> dict[str, Any]:
        requester_id = str(params.get("requester_id") or "").strip()
        token = str(params.get("candidate_token") or "").strip()
        if not requester_id or not token:
            raise ValueError("requester_id and candidate_token are required")

        row = self.db.get_candidate(
            token,
            requester_id,
            allow_admin_override=(requester_id == "admin"),
        )
        if not row:
            raise ValueError("Candidate token is invalid, expired, or belongs to another user")

        cand = row["candidate"]
        target_ep = (cand.get("_target") or {}).get("episode_number")
        size_gb = float(cand["size_gb"])
        free_gb = _free_disk_gb()
        if free_gb < MIN_FREE_DISK_GB or free_gb < size_gb * 2.2:
            self.ntfy.notify_alert("Cinemistou Disk Low", f"Free: {free_gb:.1f} GB, needed for {row['title']} ({size_gb:.1f} GB)")
            raise RuntimeError(f"Insufficient local disk space ({free_gb:.1f} GB free)")

        dup = self.db.find_active_duplicate(
            row["media_type"],
            int(row["external_id"]),
            row["season_number"],
            row["requested_lang"],
            episode_number=target_ep,
        )
        if dup:
            self.db.subscribe_requester(int(dup["id"]), requester_id)
            return {
                "request_id": dup["id"],
                "status": "already_in_progress",
                "current_status": dup["status"],
                "title": dup["title"],
                "year": dup["year"],
            }

        user = self.db.get_user(requester_id)
        user_label = user["name"] if user else requester_id

        requires_approval = bool(row["requires_approval"])
        if not requires_approval and row["media_type"] == "series" and row["season_number"] is not None:
            recent_seasons = self.db.count_recent_user_seasons(
                requester_id,
                row["media_type"],
                int(row["external_id"]),
            )
            if len(recent_seasons | {int(row["season_number"])}) > 3:
                requires_approval = True

        if requires_approval:
            req = self.db.create_request(
                requester_id=requester_id,
                media_type=row["media_type"],
                external_id=int(row["external_id"]),
                arr_id=row["arr_id"],
                title=row["title"],
                year=row["year"],
                original_lang=row["original_lang"],
                requested_lang=row["requested_lang"],
                season_number=row["season_number"],
                status="awaiting_approval",
                candidate=cand,
            )
            approve_tok, deny_tok = self.db.create_approval_pair(int(req["id"]))
            base = self.secrets.bot_public_base_url()
            scope = _format_req_scope(str(req["media_type"]), req.get("season_number"), target_ep)
            req_title = _format_req_title(req, target_ep)
            if req["media_type"] == "movie":
                summary = f"movie ({size_gb:.1f} GB, {cand['audio_class']}, {cand['seeders']}s)"
            else:
                ep_cnt = int(cand["episode_count"])
                ep_unit = "ep" if ep_cnt == 1 else "eps"
                prefix = f"{scope} — " if scope else ""
                summary = f"{prefix}{ep_cnt} {ep_unit} ({size_gb:.1f} GB, {cand['audio_class']}, {cand['seeders']}s)"
            self.ntfy.notify_approval(
                req_title,
                user_label,
                summary,
                f"{base}/admin/action/{approve_tok}",
                f"{base}/admin/action/{deny_tok}",
            )
            self.db.audit(requester_id, "grab_awaiting_approval", {"request_id": req["id"], "title": req["title"]})
            return {
                "request_id": req["id"],
                "status": "awaiting_approval",
                "title": req["title"],
                "year": req["year"],
                "size_gb": size_gb,
                "needs_downscale": bool(cand["needs_downscale"]),
            }

        req = self.db.create_request(
            requester_id=requester_id,
            media_type=row["media_type"],
            external_id=int(row["external_id"]),
            arr_id=row["arr_id"],
            title=row["title"],
            year=row["year"],
            original_lang=row["original_lang"],
            requested_lang=row["requested_lang"],
            season_number=row["season_number"],
            status="downloading",
            candidate=cand,
        )
        try:
            self._enqueue_candidate(int(req["id"]), cand)
        except Exception as exc:
            self.db.update_request(int(req["id"]), status="failed", error=str(exc))
            self.ntfy.notify_alert("Cinemistou Enqueue Failed", f"{req['title']}: {exc}")
            raise

        req_title = _format_req_title(req, target_ep)
        self.ntfy.notify_request(
            user_label,
            req_title,
            req["year"],
            cand["audio_class"],
            size_gb,
            int(cand["seeders"]),
        )
        self.db.audit(requester_id, "grab_enqueued", {"request_id": req["id"], "title": req["title"], "size_gb": size_gb})
        return {
            "request_id": req["id"],
            "status": "downloading",
            "title": req["title"],
            "year": req["year"],
            "size_gb": size_gb,
            "audio_class": cand["audio_class"],
            "needs_downscale": bool(cand["needs_downscale"]),
        }

    def _handle_onboarding_approval(self, onb: dict[str, Any]) -> dict[str, Any]:
        approval_id = int(onb["approval_id"])
        action = str(onb["action"])
        uid = str(onb["user_id"])
        jf_id = str(onb["jf_id"])
        jf_name = str(onb["jf_name"])
        pending_email = str(onb["pending_email"]).strip().lower()
        now = self.now_fn()

        if action == "deny":
            if self.db.get_user(uid):
                self.db.delete_onboarding_session(uid)
                self.db.audit(
                    "admin",
                    "onboarding_deny_already_verified",
                    {"approval_id": approval_id, "user_id": uid, "jf_id": jf_id},
                )
                return {
                    "ok": True,
                    "approval_id": approval_id,
                    "action": "deny",
                    "user_id": uid,
                    "jf_name": jf_name,
                    "already_verified": True,
                }
            self.db.reset_onboarding_state_preserving_limits(uid, state="awaiting_email", now=now)
            self.db.enqueue_notification(
                uid,
                "Désolé, la liaison de ton compte Cinemistou n'a pas été approuvée par Thomas. N'hésite pas à voir directement avec lui.",
                kind="onboarding_denied",
            )
            self.db.audit(
                "admin",
                "onboarding_denied",
                {
                    "approval_id": approval_id,
                    "user_id": uid,
                    "jf_id": jf_id,
                    "jf_name": jf_name,
                    "email": pending_email,
                },
            )
            return {
                "ok": True,
                "approval_id": approval_id,
                "action": "deny",
                "user_id": uid,
                "jf_name": jf_name,
            }

        with self._get_jf_lock(jf_id):
            if self.db.get_user(uid):
                self.db.update_onboarding_approval_status(approval_id, "approved", now=now)
                self.db.delete_onboarding_session(uid)
                self.db.audit(
                    "admin",
                    "onboarding_approve_already_verified",
                    {"approval_id": approval_id, "user_id": uid, "jf_id": jf_id},
                )
                return {
                    "ok": True,
                    "approval_id": approval_id,
                    "action": "approve",
                    "user_id": uid,
                    "jf_name": jf_name,
                    "already_verified": True,
                }

            # Guard 1: ensure Jellyfin account was not linked in the meantime.
            if self.db.get_user_by_jellyfin_id(jf_id):
                self.db.update_onboarding_approval_status(approval_id, "failed", now=now)
                self.db.reset_onboarding_state_preserving_limits(uid, state="awaiting_email", now=now)
                self.db.enqueue_notification(
                    uid,
                    "Désolé, ce compte Cinemistou vient déjà d'être lié à un autre numéro WhatsApp. Vois avec Thomas si besoin.",
                    kind="onboarding_failed",
                )
                self.ntfy.notify_alert(
                    "Cinemistou Onboarding Approval Failed",
                    f"{jf_name} ({pending_email}, {uid}): account already linked to another WhatsApp number.",
                )
                self.db.audit(
                    "admin",
                    "onboarding_approve_failed",
                    {
                        "approval_id": approval_id,
                        "user_id": uid,
                        "jf_id": jf_id,
                        "reason": "already_linked",
                    },
                )
                return {"ok": False, "error": "already_linked", "approval_id": approval_id}

            # Guard 2: re-fetch jfa-go users to prevent TOCTOU (admin/disabled/email change).
            try:
                users = self.jfa.list_users()
            except Exception as exc:
                print(f"onboarding approval jfa list_users error: {exc}", file=sys.stderr)
                self.db.release_onboarding_approval_for_retry(approval_id, now=now)
                self.ntfy.notify_alert(
                    "Cinemistou Onboarding Approval Retry Needed",
                    f"{jf_name} ({pending_email}, {uid}): jfa-go lookup failed ({exc}); tap Approve again once recovered.",
                )
                self.db.audit(
                    "admin",
                    "onboarding_approve_transient_error",
                    {
                        "approval_id": approval_id,
                        "user_id": uid,
                        "jf_id": jf_id,
                        "reason": f"jfa_lookup_failed: {exc}",
                    },
                )
                return {"ok": False, "error": "jfa_unavailable", "approval_id": approval_id}

            live_match = next((u for u in users if str(u.get("id") or "") == jf_id), None)
            existing_email = str((live_match or {}).get("email") or "").strip().lower()
            if (
                not live_match
                or live_match.get("disabled")
                or live_match.get("admin")
                or existing_email not in ("", pending_email)
            ):
                reason = (
                    "account_missing"
                    if not live_match
                    else "account_disabled"
                    if live_match.get("disabled")
                    else "account_is_admin"
                    if live_match.get("admin")
                    else "email_changed"
                )
                self.db.update_onboarding_approval_status(approval_id, "failed", now=now)
                self.db.reset_onboarding_state_preserving_limits(uid, state="awaiting_email", now=now)
                self.db.enqueue_notification(
                    uid,
                    "Désolé, ce compte Cinemistou ne peut plus être lié automatiquement. Vois directement avec Thomas.",
                    kind="onboarding_failed",
                )
                self.ntfy.notify_alert(
                    "Cinemistou Onboarding Approval Failed",
                    f"{jf_name} ({pending_email}, {uid}): ineligible on approve ({reason}).",
                )
                self.db.audit(
                    "admin",
                    "onboarding_approve_failed",
                    {
                        "approval_id": approval_id,
                        "user_id": uid,
                        "jf_id": jf_id,
                        "reason": reason,
                    },
                )
                return {"ok": False, "error": reason, "approval_id": approval_id}

            synced = False
            if existing_email != pending_email:
                try:
                    synced = bool(self.jfa.set_user_email(jf_id, pending_email))
                except Exception as exc:
                    print(f"onboarding approval jfa set_user_email error: {exc}", file=sys.stderr)
                    synced = False
                if not synced:
                    self.ntfy.notify_alert(
                        "Cinemistou jfa-go Email Sync Failed",
                        f"{jf_name} ({pending_email}): email sync failed after admin approval.",
                    )

            try:
                self.db.add_user(uid, jf_name, channel="wa", jellyfin_user_id=jf_id, email=pending_email)
            except sqlite3.IntegrityError:
                self.db.update_onboarding_approval_status(approval_id, "failed", now=now)
                self.db.reset_onboarding_state_preserving_limits(uid, state="awaiting_email", now=now)
                self.db.enqueue_notification(
                    uid,
                    "Désolé, ce compte Cinemistou vient déjà d'être lié à un autre numéro WhatsApp. Vois avec Thomas si besoin.",
                    kind="onboarding_failed",
                )
                self.ntfy.notify_alert(
                    "Cinemistou Onboarding Approval Failed",
                    f"{jf_name} ({pending_email}, {uid}): account already linked (unique constraint).",
                )
                self.db.audit(
                    "admin",
                    "onboarding_approve_failed",
                    {
                        "approval_id": approval_id,
                        "user_id": uid,
                        "jf_id": jf_id,
                        "reason": "already_linked",
                    },
                )
                return {"ok": False, "error": "already_linked", "approval_id": approval_id}

            self.db.update_onboarding_approval_status(approval_id, "approved", now=now)
            self.db.delete_onboarding_session(uid)
            self.db.enqueue_notification(
                uid,
                (
                    f"Bonne nouvelle *{jf_name}* ! Thomas a validé ton compte. "
                    "Ton numéro WhatsApp est maintenant lié à Cinemistou ! "
                    "Tu peux me demander n'importe quel film ou série dès maintenant (ex : « Ajoute Dune en français »)."
                ),
                kind="onboarding_approved",
            )
            self.db.audit(
                "admin",
                "onboarding_approved",
                {
                    "approval_id": approval_id,
                    "user_id": uid,
                    "jf_id": jf_id,
                    "jf_name": jf_name,
                    "email": pending_email,
                    "jfa_synced": synced,
                },
            )
            suffix = " [jfa-go synced]" if synced else ""
            self.ntfy._publish(
                {
                    "title": "Cinemistou New User",
                    "message": f"Linked (admin-approved): {jf_name} ({pending_email}, {uid}){suffix}",
                }
            )
            return {
                "ok": True,
                "approval_id": approval_id,
                "action": "approve",
                "user_id": uid,
                "jf_name": jf_name,
                "jfa_synced": synced,
            }

    def _approval_action(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_token = str(params.get("token") or "").strip()
        consumed = self.db.consume_approval_token(raw_token)
        if not consumed:
            onb = self.db.consume_onboarding_approval_token(raw_token, now=self.now_fn())
            if onb:
                return self._handle_onboarding_approval(onb)
            return {"ok": False, "error": "invalid_or_expired"}
        req_id = int(consumed["request_id"])
        req = self.db.get_request(req_id)
        if not req:
            return {"ok": False, "error": "request_missing"}
        target_ep_raw = ((req.get("candidate") or {}).get("_target") or {}).get("episode_number")
        target_ep = int(target_ep_raw) if target_ep_raw is not None else None
        req_title = _format_req_title(req, target_ep)
        if consumed["action"] == "approve":
            try:
                self._enqueue_candidate(req_id, req["candidate"])
                self.db.update_request(req_id, status="downloading")
                self.ntfy.notify_request(
                    "approved",
                    req_title,
                    req["year"],
                    req["candidate"]["audio_class"],
                    float(req["candidate"]["size_gb"]),
                    int(req["candidate"]["seeders"]),
                )
                yr = f" ({req['year']})" if req.get("year") else ""
                for sub in req.get("subscribers") or []:
                    self.db.enqueue_notification(
                        sub,
                        f"Bonne nouvelle ! Ta demande pour {req_title}{yr} a été approuvée par Thomas et est en cours de téléchargement. Je te préviens dès qu'elle est prête sur Cinemistou.",
                        request_id=req_id,
                        kind="approved",
                    )
            except Exception as exc:
                self.db.update_request(req_id, status="failed", error=str(exc))
                self.ntfy.notify_alert("Cinemistou Approved Grab Failed", f"{req_title}: {exc}")
                yr = f" ({req['year']})" if req.get("year") else ""
                for sub in req.get("subscribers") or []:
                    self.db.enqueue_notification(
                        sub,
                        f"Désolé, impossible de lancer le téléchargement de {req_title}{yr} après approbation. Thomas a été prévenu.",
                        request_id=req_id,
                        kind="failed",
                    )
                return {"ok": False, "error": str(exc), "request_id": req_id}
        else:
            yr = f" ({req['year']})" if req.get("year") else ""
            for sub in req.get("subscribers") or []:
                self.db.enqueue_notification(
                    sub,
                    f"Désolé, ta demande pour {req_title}{yr} n'a pas été approuvée pour le moment. N'hésite pas à voir directement avec Thomas.",
                    request_id=req_id,
                    kind="denied",
                )
        self.db.audit("admin", f"approval_{consumed['action']}", {"request_id": req_id})
        return {"ok": True, "request_id": req_id, "action": consumed["action"], "title": req["title"]}

    def _status(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        req_id = params.get("request_id")
        raw_req = params.get("requester_id")
        requester_id = normalize_phone_id(str(raw_req)) if raw_req and raw_req != "admin" else raw_req
        if req_id is not None:
            item = self.db.get_request(int(req_id))
            if not item:
                return []
            if requester_id and requester_id != "admin" and requester_id not in item.get("subscribers", []):
                return []
            items = [item]
        else:
            items = self.db.list_requests(
                requester_id=None if requester_id in (None, "admin") else str(requester_id),
                limit=int(params.get("limit") or 20),
            )
        jf_available = self.jellyfin.is_configured()
        out: list[dict[str, Any]] = []
        for r in items:
            watch_url = ""
            if r["status"] == "ready" and r.get("external_id") and jf_available:
                target = (r.get("candidate") or {}).get("_target") or {}
                target_ep = target.get("episode_number")
                try:
                    jf_hit = self.jellyfin.find_requested_item(
                        str(r["media_type"]),
                        str(r["external_id"]),
                        season_number=int(r["season_number"]) if r.get("season_number") is not None else None,
                        episode_number=int(target_ep) if target_ep is not None else None,
                    )
                    watch_url = str((jf_hit or {}).get("cinemistou_url") or "")
                except Exception:
                    jf_available = False
                    watch_url = ""
            out.append(
                {
                    "id": r["id"],
                    "media_type": r["media_type"],
                    "title": r["title"],
                    "year": r["year"],
                    "season_number": r["season_number"],
                    "requested_lang": r["requested_lang"],
                    "status": r["status"],
                    "cinemistou_url": watch_url,
                    "size_gb": r["candidate"].get("size_gb"),
                    "audio_class": r["candidate"].get("audio_class"),
                    "needs_downscale": bool(r["candidate"].get("needs_downscale")),
                    "error": r["error"],
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
            )
        return out

    def _retry_request(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_id = params.get("request_id")
        if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
            raise ValueError("request_id must be a positive integer")
        return self.db.retry_request(raw_id)

    def _users_list(self, _: dict[str, Any]) -> list[dict[str, Any]]:
        return self.db.list_users()

    def _users_add(self, params: dict[str, Any]) -> dict[str, Any]:
        user_id = str(params.get("user_id") or "").strip()
        name = str(params.get("name") or "").strip()
        channel = str(params.get("channel") or "wa").strip()
        if not user_id or not name:
            raise ValueError("user_id and name are required")
        return self.db.add_user(user_id=user_id, name=name, channel=channel)

    def _users_remove(self, params: dict[str, Any]) -> dict[str, Any]:
        user_id = str(params.get("user_id") or "").strip()
        if not user_id:
            raise ValueError("user_id is required")
        return {"removed": self.db.remove_user(user_id)}

    def _format_channel_entry(self, ch: dict[str, Any]) -> dict[str, Any]:
        ch_name = str(ch.get("Name") or "")
        entry: dict[str, Any] = {
            "channel_number": sanitize_title(str(ch.get("Number") or ch.get("ChannelNumber") or ""), 16),
            "channel_name": sanitize_title(ch_name, 80),
            "cinemistou_url": self.jellyfin.item_url(ch.get("Id")) if ch.get("Id") else "",
        }
        cur = ch.get("CurrentProgram")
        if isinstance(cur, dict) and cur.get("Name") and not _is_placeholder_epg(cur, ch_name):
            st = _parse_iso_utc(cur.get("StartDate"))
            en = _parse_iso_utc(cur.get("EndDate"))
            entry["current_program"] = {
                "title": sanitize_title(str(cur.get("Name") or ""), 120),
                "start_paris": _fmt_paris_short(st),
                "end_paris": _fmt_paris_short(en),
                "overview": sanitize_title(str(cur.get("Overview") or ""), 140),
                "is_sports": bool(cur.get("IsSports")),
            }
        return entry

    def _live_tv_channels(self, params: dict[str, Any]) -> dict[str, Any]:
        if not self.jellyfin.is_configured():
            return {"ok": False, "error": "jellyfin_not_configured", "channels": []}
        query = str(params.get("query") or "").strip()
        limit = max(1, min(int(params.get("limit") or 30), 60))
        now_utc = datetime.datetime.fromtimestamp(self.now_fn(), tz=datetime.timezone.utc)
        try:
            all_channels = sorted(self.jellyfin.get_live_tv_channels(), key=_channel_sort_key)
        except Exception as exc:
            print(f"live_tv_channels error: {exc}", file=sys.stderr)
            return {"ok": False, "error": "jellyfin_unavailable", "channels": []}
        matched = _match_tv_channels(query, all_channels) if query else all_channels
        return {
            "ok": True,
            "current_time_paris": _fmt_paris_dt(now_utc),
            "channels_url": self.jellyfin.live_tv_channels_url(),
            "total_channels": len(all_channels),
            "matched_channels": len(matched),
            "channels": [self._format_channel_entry(ch) for ch in matched[:limit]],
        }

    def _live_tv_guide(self, params: dict[str, Any]) -> dict[str, Any]:
        if not self.jellyfin.is_configured():
            return {"ok": False, "error": "jellyfin_not_configured", "programs": []}

        query = str(params.get("query") or "").strip()
        channel_query = str(params.get("channel") or "").strip()
        when_raw = str(params.get("when") or "").strip().lower()
        when = when_raw if when_raw in _VALID_TV_WHEN else ("upcoming" if query else "tonight")
        cat_raw = str(params.get("category") or "all").strip().lower()
        category = cat_raw if cat_raw in _VALID_TV_CATEGORIES else "all"
        default_days = 7 if (when == "upcoming" and query) else 2
        days = max(1, min(int(params.get("days") or default_days), 7))
        limit = max(1, min(int(params.get("limit") or 15), 30))

        now_utc = datetime.datetime.fromtimestamp(self.now_fn(), tz=datetime.timezone.utc)
        paris = _paris_tz()
        now_local = now_utc.astimezone(paris)
        today_00 = now_local.replace(hour=0, minute=0, second=0, microsecond=0)

        is_airing: bool | None = None
        if when == "now":
            win_start_local = now_local
            win_end_local = now_local + datetime.timedelta(minutes=5)
            is_airing = True
        elif when == "tonight":
            evening = today_00 + datetime.timedelta(hours=(19 if (query or channel_query) else 20))
            win_start_local = max(now_local, evening)
            win_end_local = today_00 + datetime.timedelta(days=1, hours=1)
        elif when == "today":
            win_start_local = now_local
            win_end_local = today_00 + datetime.timedelta(days=1, hours=2)
        elif when == "tomorrow":
            win_start_local = today_00 + datetime.timedelta(days=1)
            win_end_local = today_00 + datetime.timedelta(days=2, hours=2)
        else:
            win_start_local = now_local
            win_end_local = now_local + datetime.timedelta(days=days)

        win_start_utc = win_start_local.astimezone(datetime.timezone.utc)
        win_end_utc = win_end_local.astimezone(datetime.timezone.utc)
        win_start_iso = _fmt_iso_utc(win_start_utc)
        win_end_iso = _fmt_iso_utc(win_end_utc)

        guide_end_utc: datetime.datetime | None = None
        try:
            ginfo = self.jellyfin.get_live_tv_guide_info() or {}
            guide_end_utc = _parse_iso_utc(ginfo.get("EndDate"))
        except Exception:
            guide_end_utc = None

        try:
            all_channels = sorted(self.jellyfin.get_live_tv_channels(), key=_channel_sort_key)
        except Exception as exc:
            print(f"live_tv_guide channels error: {exc}", file=sys.stderr)
            return {"ok": False, "error": "jellyfin_unavailable", "programs": []}
        ch_by_id = {str(ch.get("Id") or ""): ch for ch in all_channels if ch.get("Id")}

        channel_ids: list[str] | None = None
        if channel_query:
            matched_chs = _match_tv_channels(channel_query, all_channels)
            if not matched_chs:
                return {
                    "ok": True,
                    "current_time_paris": _fmt_paris_dt(now_utc),
                    "guide_end_paris": _fmt_paris_dt(guide_end_utc),
                    "when": when,
                    "category": category,
                    "query": sanitize_title(query, 80),
                    "channel": sanitize_title(channel_query, 64),
                    "note": "channel_not_found",
                    "guide_url": self.jellyfin.live_tv_guide_url(),
                    "programs": [],
                    "available_channels": [
                        {
                            "channel_number": sanitize_title(str(c.get("Number") or c.get("ChannelNumber") or ""), 16),
                            "channel_name": sanitize_title(str(c.get("Name") or ""), 80),
                        }
                        for c in all_channels[:30]
                    ],
                }
            channel_ids = [str(c["Id"]) for c in matched_chs if c.get("Id")]

        allowed_ch_set = set(channel_ids) if channel_ids is not None else None
        raw_items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        partial_error = False

        def _append_unique(items: list[dict[str, Any]]) -> None:
            for it in items:
                it_id = str(it.get("Id") or "")
                if it_id:
                    if it_id in seen_ids:
                        continue
                    seen_ids.add(it_id)
                raw_items.append(it)

        def _in_window_and_filters(prog: dict[str, Any]) -> bool:
            cid = str(prog.get("ChannelId") or "")
            if allowed_ch_set is not None and cid not in allowed_ch_set:
                return False
            ch_name = str((ch_by_id.get(cid) or {}).get("Name") or prog.get("ChannelName") or "")
            if _is_placeholder_epg(prog, ch_name):
                return False
            st = _parse_iso_utc(prog.get("StartDate"))
            en = _parse_iso_utc(prog.get("EndDate"))
            if st is None or en is None:
                return False
            if en <= win_start_utc or st >= win_end_utc:
                return False
            if is_airing and not (st <= now_utc < en):
                return False
            if not _program_matches_category(prog, category):
                return False
            return True

        sports_query = _is_sports_query(query) if query else False
        cat_kwargs: dict[str, bool | None] = {
            "is_sports": True if category == "sports" else None,
            "is_movie": True if category == "movie" else None,
            "is_series": True if category == "series" else None,
            "is_news": True if category == "news" else None,
            "is_kids": True if category == "kids" else None,
        }

        def _fetch_epg_chunks(kwargs: dict[str, bool | None]) -> list[dict[str, Any]]:
            # Walk day-sized slices so 7-day ascending queries never truncate after day 1.
            chunk_items: list[dict[str, Any]] = []
            cursor = win_start_utc
            while cursor < win_end_utc:
                chunk_end = min(cursor + datetime.timedelta(hours=24), win_end_utc)
                chunk_items.extend(
                    self.jellyfin.get_live_tv_programs(
                        channel_ids=channel_ids,
                        min_end_date=_fmt_iso_utc(cursor),
                        max_start_date=_fmt_iso_utc(chunk_end),
                        is_airing=is_airing,
                        limit=2500,
                        **kwargs,
                    )
                )
                cursor = chunk_end
            return chunk_items

        if query:
            groups = _expand_tv_query_groups(query)
            # Pick representative search terms from every matched group (max 6 calls).
            search_terms: list[str] = []
            for grp in groups:
                for t in grp[:2]:
                    if t not in search_terms:
                        search_terms.append(t)
                    if len(search_terms) >= 6:
                        break
                if len(search_terms) >= 6:
                    break

            items_truncated = False
            for term in search_terms:
                try:
                    found = self.jellyfin.search_live_tv_programs_items(term, limit=200)
                except Exception as exc:
                    print(f"live_tv_guide items search error: {exc}", file=sys.stderr)
                    continue
                if len(found) >= 200:
                    items_truncated = True
                _append_unique(
                    [
                        p
                        for p in found
                        if _in_window_and_filters(p) and _program_matches_groups(p, groups)
                    ]
                )

            if len(raw_items) < 5 or items_truncated:
                local_kwargs = dict(cat_kwargs)
                if local_kwargs["is_sports"] is None and sports_query:
                    local_kwargs["is_sports"] = True
                try:
                    epg_pool = _fetch_epg_chunks(local_kwargs)
                    _append_unique(
                        [
                            p
                            for p in epg_pool
                            if _in_window_and_filters(p) and _program_matches_groups(p, groups)
                        ]
                    )
                    if sports_query and category == "all" and not raw_items:
                        local_kwargs["is_sports"] = None
                        epg_pool = _fetch_epg_chunks(local_kwargs)
                        _append_unique(
                            [
                                p
                                for p in epg_pool
                                if _in_window_and_filters(p) and _program_matches_groups(p, groups)
                            ]
                        )
                except Exception as exc:
                    print(f"live_tv_guide programs fallback error: {exc}", file=sys.stderr)
                    if not raw_items:
                        return {"ok": False, "error": "jellyfin_unavailable", "programs": []}
                    partial_error = True
        else:
            try:
                epg_pool = _fetch_epg_chunks(cat_kwargs)
                _append_unique([p for p in epg_pool if _in_window_and_filters(p)])
            except Exception as exc:
                print(f"live_tv_guide browse error: {exc}", file=sys.stderr)
                return {"ok": False, "error": "jellyfin_unavailable", "programs": []}

        # Deduplicate by (channel_id, start_iso, normalized title).
        deduped: list[tuple[datetime.datetime, tuple[int, int, str], bool, dict[str, Any]]] = []
        seen_keys: set[tuple[str, str, str]] = set()
        prime_target = (today_00 + datetime.timedelta(hours=21)).astimezone(datetime.timezone.utc)
        prime_floor = (today_00 + datetime.timedelta(hours=19, minutes=30)).astimezone(datetime.timezone.utc)
        prime_ceil = (today_00 + datetime.timedelta(hours=22, minutes=15)).astimezone(datetime.timezone.utc)

        for prog in raw_items:
            cid = str(prog.get("ChannelId") or "")
            ch_meta = ch_by_id.get(cid) or {}
            st = _parse_iso_utc(prog.get("StartDate"))
            en = _parse_iso_utc(prog.get("EndDate"))
            if st is None or en is None:
                continue
            title_raw = str(prog.get("Name") or "").strip()
            key = (cid, _fmt_iso_utc(st), _norm_user_text(title_raw))
            if key in seen_keys:
                continue
            seen_keys.add(key)

            ch_num = str(
                ch_meta.get("Number") or ch_meta.get("ChannelNumber") or prog.get("ChannelNumber") or ""
            ).strip()
            ch_name = str(ch_meta.get("Name") or prog.get("ChannelName") or "").strip()
            if _is_placeholder_epg(prog, ch_name):
                continue
            sort_ch = (0, int(ch_num), _norm_user_text(ch_name)) if ch_num.isdigit() else (1, 0, _norm_user_text(ch_name))
            is_prime = bool((prime_floor <= st < prime_ceil) or (st <= prime_target < en))
            deduped.append(
                (
                    st,
                    sort_ch,
                    is_prime,
                    {
                        "title": sanitize_title(title_raw, 120),
                        "episode_title": sanitize_title(str(prog.get("EpisodeTitle") or ""), 100),
                        "channel_number": sanitize_title(ch_num, 16),
                        "channel_name": sanitize_title(ch_name, 80),
                        "cinemistou_url": self.jellyfin.item_url(cid) if cid else "",
                        "start_paris": _fmt_paris_dt(st),
                        "end_paris": _fmt_paris_short(en),
                        "is_airing": bool(st <= now_utc < en),
                        "is_sports": bool(prog.get("IsSports")),
                        "overview": sanitize_title(str(prog.get("Overview") or ""), 160),
                    },
                )
            )

        if when == "tonight" and not query and not channel_query:
            deduped.sort(key=lambda item: (not item[2], item[0], item[1]))
        else:
            deduped.sort(key=lambda item: (item[0], item[1]))

        programs = [item[3] for item in deduped[:limit]]
        result: dict[str, Any] = {
            "ok": True,
            "current_time_paris": _fmt_paris_dt(now_utc),
            "window_start_paris": _fmt_paris_dt(win_start_utc),
            "window_end_paris": _fmt_paris_dt(win_end_utc),
            "guide_end_paris": _fmt_paris_dt(guide_end_utc),
            "guide_url": self.jellyfin.live_tv_guide_url(),
            "when": when,
            "category": category,
            "query": sanitize_title(query, 80),
            "total_matched": len(deduped),
            "programs": programs,
        }
        if partial_error:
            result["partial"] = True
        if not programs and (sports_query or category == "sports"):
            relevant = [
                {
                    "channel_number": sanitize_title(str(c.get("Number") or c.get("ChannelNumber") or ""), 16),
                    "channel_name": sanitize_title(str(c.get("Name") or ""), 80),
                }
                for c in all_channels
                if any(h in _norm_user_text(str(c.get("Name") or "")) for h in _SPORTS_CHANNEL_HINTS)
            ]
            result["relevant_channels"] = relevant[:25]
        return result

    def _inbound_message(self, params: dict[str, Any]) -> dict[str, Any]:
        wamid = str(params.get("wamid") or "").strip()
        user_id = str(params.get("user_id") or "").strip()
        if not wamid or not user_id:
            raise ValueError("wamid and user_id are required")
        return self.db.record_inbound_message(wamid, user_id)

    def _session_get(self, params: dict[str, Any]) -> dict[str, Any] | None:
        user_id = str(params.get("user_id") or "").strip()
        if not user_id:
            raise ValueError("user_id is required")
        return self.db.get_session(user_id)

    def _session_update(self, params: dict[str, Any]) -> dict[str, Any]:
        user_id = str(params.get("user_id") or "").strip()
        if not user_id:
            raise ValueError("user_id is required")
        conv_id = params.get("conversation_id")
        return self.db.update_session(
            user_id,
            conversation_id=str(conv_id) if conv_id else None,
            increment_turn=bool(params.get("increment_turn", True)),
        )

    def _session_reset(self, params: dict[str, Any]) -> dict[str, Any]:
        user_id = str(params.get("user_id") or "").strip()
        if not user_id:
            raise ValueError("user_id is required")
        self.db.reset_session(user_id)
        return {"ok": True}

    def _quota_reserve_outbound(self, _: dict[str, Any]) -> dict[str, Any]:
        res = self.db.reserve_outbound_quota(warn_at=800, hard_cap=900)
        if res.get("notify_warn"):
            self.ntfy.notify_alert(
                "Cinemistou WA Quota Warning",
                f"WhatsApp outbound replies reached {res['count']}/{res['hard_cap']} for {res['year_month']}.",
            )
        if res.get("notify_cap"):
            self.ntfy.notify_alert(
                "Cinemistou WA Quota CAPPED",
                f"Hard cap reached ({res['count']}/{res['hard_cap']}) for {res['year_month']}. Outbound replies blocked until next month (€0.00 guardrail).",
            )
        return res

    def _notifications_pending(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        return self.db.list_pending_notifications(limit=int(params.get("limit") or 20))

    def _notification_done(self, params: dict[str, Any]) -> dict[str, Any]:
        notif_id = int(params.get("id") or 0)
        if notif_id <= 0:
            raise ValueError("positive id is required")
        err = params.get("error")
        self.db.mark_notification_done(notif_id, error=str(err) if err else None)
        return {"ok": True}

    def _nudges_due(self, _: dict[str, Any]) -> list[dict[str, Any]]:
        return self.db.list_due_hour22_nudges()

    def _nudge_sent(self, params: dict[str, Any]) -> dict[str, Any]:
        user_id = str(params.get("user_id") or "").strip()
        window_ts = int(params.get("window_ts") or 0)
        if not user_id or window_ts <= 0:
            raise ValueError("user_id and positive window_ts are required")
        self.db.mark_nudge_sent(user_id, window_ts)
        return {"ok": True}

    def _alert_admin(self, params: dict[str, Any]) -> dict[str, Any]:
        title = str(params.get("title") or "Cinemistou Alert")[:120]
        message = str(params.get("message") or "")[:1000]
        return {"sent": self.ntfy.notify_alert(title, message)}

    def _onboarding_step(self, params: dict[str, Any]) -> dict[str, Any]:
        uid = normalize_phone_id(str(params.get("user_id") or ""))
        text = str(params.get("text") or "").strip()
        if not uid:
            raise ValueError("user_id is required")
        now = self.now_fn()

        if self.db.get_user(uid):
            return {"reply": None, "verified": True}

        rl = self.db.check_and_bump_onboarding_rate_limit(uid, now=now)
        if rl.get("notify_flood"):
            self.ntfy.notify_alert(
                "Cinemistou Onboarding Flood",
                "Daily new unverified WhatsApp sender cap reached (25/day). Further new senders dropped.",
            )
        if not rl.get("allowed"):
            return {"reply": None, "verified": False}

        sess = self.db.get_onboarding_session(uid)
        low = text.lower()
        if low in ("recommencer", "reset", "annuler"):
            matched_jf = str((sess or {}).get("matched_jf_id") or "").strip()
            if matched_jf:
                with self._get_jf_lock(matched_jf):
                    cancelled = self.db.cancel_pending_onboarding_approvals(uid, now=now)
            else:
                cancelled = self.db.cancel_pending_onboarding_approvals(uid, now=now)
            if not cancelled:
                return {
                    "verified": False,
                    "reply": "Ta demande est en cours de validation par Thomas, patiente quelques secondes !",
                }
            self.db.reset_onboarding_state_preserving_limits(uid, state="awaiting_email", now=now)
            return {
                "verified": False,
                "reply": "D'accord, on recommence ! Quelle est ton adresse e-mail Cinemistou ?",
            }

        state = str((sess or {}).get("state") or "new")
        if state == "awaiting_admin_approval":
            latest = self.db.get_latest_onboarding_approval(uid)
            if (
                latest is None
                or latest["status"] not in ("pending", "processing")
                or (latest["status"] == "pending" and int(latest.get("expires_at") or 0) <= now)
            ):
                self.db.cancel_pending_onboarding_approvals(uid, now=now)
                self.db.reset_onboarding_state_preserving_limits(uid, state="awaiting_email", now=now)
                return {
                    "verified": False,
                    "reply": "Ta demande de validation auprès de Thomas a expiré. Quelle est ton adresse e-mail Cinemistou pour recommencer ?",
                }
            pending_email = str((sess or {}).get("pending_email") or "").strip().lower()
            jf_name = str((sess or {}).get("matched_jf_name") or "").strip()
            return {
                "verified": False,
                "reply": (
                    f"Ta demande de liaison pour *{jf_name}* ({pending_email}) est en attente de validation par Thomas. "
                    "Je te préviens dès qu'il a confirmé (ou envoie « annuler » pour recommencer)."
                ),
            }
        if sess is None or state == "new":
            self.db.upsert_onboarding_session(uid, now=now, state="awaiting_email")
            return {
                "verified": False,
                "reply": (
                    "Salut ! Pour utiliser le bot Cinemistou, je dois d'abord vérifier ton compte.\n"
                    "Quelle est ton adresse e-mail ?"
                ),
            }

        if state == "awaiting_email":
            email = extract_email(text)
            if not email:
                return {
                    "verified": False,
                    "reply": "Je n'ai pas reconnu d'adresse e-mail valide. Envoie-moi simplement ton adresse e-mail (ex : prenom@exemple.com).",
                }
            try:
                users = self.jfa.list_users()
            except Exception as exc:
                print(f"onboarding jfa list_users error: {exc}", file=sys.stderr)
                return {
                    "verified": False,
                    "reply": "Désolé, je n'arrive pas à contacter Cinemistou pour le moment. Réessaie dans quelques minutes.",
                }
            match = next(
                (
                    u
                    for u in users
                    if not u.get("disabled")
                    and not _is_template_jfa_user(u)
                    and str(u.get("email") or "").lower() == email
                ),
                None,
            )
            if match:
                if match.get("admin"):
                    return {
                        "verified": False,
                        "reply": "Pour un compte administrateur, demande à Thomas de lier ton numéro directement.",
                    }
                if self.db.get_user_by_jellyfin_id(str(match["id"])):
                    return {
                        "verified": False,
                        "reply": "Ce compte Cinemistou est déjà lié à un autre numéro WhatsApp. Vois directement avec Thomas si tu as changé de numéro.",
                    }
                resends = int(sess.get("resend_count") or 0)
                last_sent = sess.get("last_otp_sent_at")
                if last_sent is not None:
                    if resends >= OTP_MAX_RESENDS:
                        return {
                            "verified": False,
                            "reply": "Tu as atteint la limite d'envois de code pour aujourd'hui. Réessaie demain ou vois avec Thomas.",
                        }
                    if (now - int(last_sent)) < OTP_RESEND_COOLDOWN_SEC:
                        wait_sec = OTP_RESEND_COOLDOWN_SEC - (now - int(last_sent))
                        return {
                            "verified": False,
                            "reply": f"Patiente encore {wait_sec}s avant de demander un nouveau code.",
                        }
                next_resends = (resends + 1) if last_sent is not None else resends
                code = f"{secrets.randbelow(1_000_000):06d}"
                try:
                    self.mailer.send_otp(email, code, str(match["name"]))
                except Exception as exc:
                    print(f"onboarding smtp error: {exc}", file=sys.stderr)
                    self.ntfy.notify_alert("Cinemistou SMTP OTP Failed", f"{match['name']} ({email}): {exc}")
                    return {
                        "verified": False,
                        "reply": "Désolé, je n'arrive pas à envoyer l'e-mail de vérification pour le moment. Thomas a été prévenu.",
                    }
                self.db.upsert_onboarding_session(
                    uid,
                    now=now,
                    state="awaiting_otp",
                    pending_email=email,
                    matched_jf_id=str(match["id"]),
                    matched_jf_name=str(match["name"]),
                    needs_jfa_update=0,
                    otp_hash=sha256_hex(code),
                    otp_expires_at=now + OTP_TTL_SEC,
                    otp_attempts=0,
                    resend_count=next_resends,
                    last_otp_sent_at=now,
                )
                return {
                    "verified": False,
                    "reply": (
                        f"J'ai trouvé ton compte Cinemistou (*{match['name']}*). "
                        f"Je viens d'envoyer un code à 6 chiffres à {email}. "
                        "Envoie-moi ce code ici pour confirmer !"
                    ),
                }

            self.db.upsert_onboarding_session(
                uid,
                now=now,
                state="awaiting_username",
                pending_email=email,
                matched_jf_id=None,
                matched_jf_name=None,
                needs_jfa_update=0,
            )
            return {
                "verified": False,
                "reply": (
                    "Je n'ai pas trouvé cette adresse e-mail sur Cinemistou (les anciens comptes n'avaient pas d'e-mail).\n"
                    "Quel est ton identifiant (ou prénom/nom) sur Cinemistou ?"
                ),
            }

        if state == "awaiting_username":
            pending_email = str(sess.get("pending_email") or "").strip().lower()
            if not pending_email:
                self.db.upsert_onboarding_session(uid, now=now, state="awaiting_email")
                return {
                    "verified": False,
                    "reply": "Quelle est ton adresse e-mail ?",
                }
            try:
                users = self.jfa.list_users()
            except Exception as exc:
                print(f"onboarding jfa list_users error: {exc}", file=sys.stderr)
                return {
                    "verified": False,
                    "reply": "Désolé, je n'arrive pas à contacter Cinemistou pour le moment. Réessaie dans quelques minutes.",
                }
            matches = match_jfa_users(text, users)
            if len(matches) == 0:
                return {
                    "verified": False,
                    "reply": (
                        "Je n'ai pas trouvé ce compte sur Cinemistou. "
                        "Vérifie ton identifiant exact (ou envoie « recommencer » pour essayer une autre adresse e-mail)."
                    ),
                }
            if len(matches) > 1:
                return {
                    "verified": False,
                    "reply": "Plusieurs comptes correspondent. Peux-tu indiquer ton identifiant Cinemistou exact ?",
                }

            match = matches[0]
            if match.get("admin"):
                return {
                    "verified": False,
                    "reply": "Pour un compte administrateur, demande à Thomas de lier ton numéro directement.",
                }
            if self.db.get_user_by_jellyfin_id(str(match["id"])):
                return {
                    "verified": False,
                    "reply": "Ce compte Cinemistou est déjà lié à un autre numéro WhatsApp. Vois directement avec Thomas si tu as changé de numéro.",
                }
            existing_email = str(match.get("email") or "").strip().lower()
            if existing_email and existing_email != pending_email:
                self.db.upsert_onboarding_session(
                    uid,
                    now=now,
                    state="awaiting_email",
                    pending_email=None,
                    matched_jf_id=None,
                    matched_jf_name=None,
                    needs_jfa_update=0,
                )
                return {
                    "verified": False,
                    "reply": (
                        f"Ce compte a déjà une adresse e-mail enregistrée ({mask_email(existing_email)}). "
                        "Réponds avec cette adresse e-mail, ou vois avec Thomas si tu souhaites la changer."
                    ),
                }

            resends = int(sess.get("resend_count") or 0)
            last_sent = sess.get("last_otp_sent_at")
            if last_sent is not None:
                if resends >= OTP_MAX_RESENDS:
                    return {
                        "verified": False,
                        "reply": "Tu as atteint la limite d'envois de code pour aujourd'hui. Réessaie demain ou vois avec Thomas.",
                    }
                if (now - int(last_sent)) < OTP_RESEND_COOLDOWN_SEC:
                    wait_sec = OTP_RESEND_COOLDOWN_SEC - (now - int(last_sent))
                    return {
                        "verified": False,
                        "reply": f"Patiente encore {wait_sec}s avant de demander un nouveau code.",
                    }
            next_resends = (resends + 1) if last_sent is not None else resends
            needs_upd = 0 if existing_email == pending_email else 1
            code = f"{secrets.randbelow(1_000_000):06d}"
            try:
                self.mailer.send_otp(pending_email, code, str(match["name"]))
            except Exception as exc:
                print(f"onboarding smtp error: {exc}", file=sys.stderr)
                self.ntfy.notify_alert("Cinemistou SMTP OTP Failed", f"{match['name']} ({pending_email}): {exc}")
                return {
                    "verified": False,
                    "reply": "Désolé, je n'arrive pas à envoyer l'e-mail de vérification pour le moment. Thomas a été prévenu.",
                }
            self.db.upsert_onboarding_session(
                uid,
                now=now,
                state="awaiting_otp",
                matched_jf_id=str(match["id"]),
                matched_jf_name=str(match["name"]),
                needs_jfa_update=needs_upd,
                otp_hash=sha256_hex(code),
                otp_expires_at=now + OTP_TTL_SEC,
                otp_attempts=0,
                resend_count=next_resends,
                last_otp_sent_at=now,
            )
            return {
                "verified": False,
                "reply": (
                    f"J'ai trouvé ton compte Cinemistou (*{match['name']}*). "
                    f"Je viens d'envoyer un code à 6 chiffres à {pending_email}. "
                    "Envoie-moi ce code ici pour confirmer et associer ton e-mail !"
                ),
            }

        if state == "awaiting_otp":
            pending_email = str(sess.get("pending_email") or "").strip().lower()
            jf_id = str(sess.get("matched_jf_id") or "").strip()
            jf_name = str(sess.get("matched_jf_name") or "").strip()
            needs_upd = bool(sess.get("needs_jfa_update"))

            if low in ("renvoyer", "resend"):
                resends = int(sess.get("resend_count") or 0)
                last_sent = int(sess.get("last_otp_sent_at") or 0)
                if resends >= OTP_MAX_RESENDS:
                    return {
                        "verified": False,
                        "reply": "Tu as atteint la limite de renvois de code. Envoie « recommencer » pour repartir de zéro.",
                    }
                if (now - last_sent) < OTP_RESEND_COOLDOWN_SEC:
                    wait_sec = OTP_RESEND_COOLDOWN_SEC - (now - last_sent)
                    return {
                        "verified": False,
                        "reply": f"Patiente encore {wait_sec}s avant de demander un nouveau code.",
                    }
                code = f"{secrets.randbelow(1_000_000):06d}"
                try:
                    self.mailer.send_otp(pending_email, code, jf_name)
                except Exception as exc:
                    print(f"onboarding smtp resend error: {exc}", file=sys.stderr)
                    self.ntfy.notify_alert("Cinemistou SMTP OTP Failed", f"{jf_name} ({pending_email}): {exc}")
                    return {
                        "verified": False,
                        "reply": "Désolé, impossible de renvoyer l'e-mail pour le moment. Thomas a été prévenu.",
                    }
                self.db.upsert_onboarding_session(
                    uid,
                    now=now,
                    otp_hash=sha256_hex(code),
                    otp_expires_at=now + OTP_TTL_SEC,
                    otp_attempts=0,
                    resend_count=resends + 1,
                    last_otp_sent_at=now,
                )
                return {
                    "verified": False,
                    "reply": f"Nouveau code envoyé à {pending_email} ! Envoie-le ici (valable 15 min).",
                }

            code = extract_otp_code(text)
            if not code:
                return {
                    "verified": False,
                    "reply": "Envoie-moi le code à 6 chiffres reçu par e-mail (ou « renvoyer » / « recommencer »).",
                }
            if now > int(sess.get("otp_expires_at") or 0):
                return {
                    "verified": False,
                    "reply": "Ce code a expiré. Envoie « renvoyer » pour en recevoir un nouveau.",
                }
            expected_hash = str(sess.get("otp_hash") or "")
            if not expected_hash or not hmac.compare_digest(sha256_hex(code), expected_hash):
                attempts = int(sess.get("otp_attempts") or 0) + 1
                if attempts >= OTP_MAX_ATTEMPTS:
                    self.db.reset_onboarding_state_preserving_limits(uid, state="awaiting_email", now=now)
                    return {
                        "verified": False,
                        "reply": "Trop d'essais incorrects. Renvoie un message pour recommencer.",
                    }
                self.db.upsert_onboarding_session(uid, now=now, otp_attempts=attempts)
                rem = OTP_MAX_ATTEMPTS - attempts
                return {
                    "verified": False,
                    "reply": f"Code incorrect. Il te reste {rem} essai{'s' if rem > 1 else ''}.",
                }

            # Guard against concurrent link of the same Jellyfin account.
            if self.db.get_user_by_jellyfin_id(jf_id):
                self.db.reset_onboarding_state_preserving_limits(uid, state="awaiting_email", now=now)
                return {
                    "verified": False,
                    "reply": "Ce compte Cinemistou vient déjà d'être lié à un autre numéro WhatsApp. Vois avec Thomas si besoin.",
                }

            if needs_upd:
                try:
                    users = self.jfa.list_users()
                except Exception as exc:
                    print(f"onboarding otp jfa list_users error: {exc}", file=sys.stderr)
                    return {
                        "verified": False,
                        "reply": "Désolé, je n'arrive pas à contacter Cinemistou pour le moment. Réessaie dans quelques minutes.",
                    }
                live_match = next((u for u in users if str(u.get("id") or "") == jf_id), None)
                live_email = str((live_match or {}).get("email") or "").strip().lower()
                if not live_match or live_match.get("disabled"):
                    self.db.reset_onboarding_state_preserving_limits(uid, state="awaiting_email", now=now)
                    return {
                        "verified": False,
                        "reply": "Ce compte Cinemistou n'est plus disponible. Vois directement avec Thomas si besoin.",
                    }
                if live_match.get("admin"):
                    self.db.reset_onboarding_state_preserving_limits(uid, state="awaiting_email", now=now)
                    return {
                        "verified": False,
                        "reply": "Pour un compte administrateur, demande à Thomas de lier ton numéro directement.",
                    }
                if live_email:
                    self.db.reset_onboarding_state_preserving_limits(uid, state="awaiting_email", now=now)
                    return {
                        "verified": False,
                        "reply": (
                            f"Ce compte a déjà une adresse e-mail enregistrée ({mask_email(live_email)}). "
                            "Envoie « recommencer » pour utiliser cette adresse e-mail, ou vois avec Thomas."
                        ),
                    }
                base = self.secrets.bot_public_base_url()
                approval_id, approve_tok, deny_tok = self.db.create_onboarding_approval(
                    user_id=uid,
                    jf_id=jf_id,
                    jf_name=jf_name,
                    pending_email=pending_email,
                    now=now,
                )
                sent = self.ntfy.notify_onboarding_approval(
                    jf_name,
                    uid,
                    pending_email,
                    f"{base}/admin/action/{approve_tok}",
                    f"{base}/admin/action/{deny_tok}",
                )
                if not sent:
                    self.db.cancel_pending_onboarding_approvals(uid, now=now)
                    return {
                        "verified": False,
                        "reply": "Désolé, je n'arrive pas à prévenir Thomas pour le moment. Réessaie dans quelques minutes.",
                    }
                self.db.upsert_onboarding_session(
                    uid,
                    now=now,
                    state="awaiting_admin_approval",
                    otp_hash=None,
                    otp_expires_at=None,
                    otp_attempts=0,
                )
                self.db.audit(
                    "onboarding",
                    "legacy_awaiting_admin_approval",
                    {
                        "approval_id": approval_id,
                        "user_id": uid,
                        "jf_id": jf_id,
                        "jf_name": jf_name,
                        "email": pending_email,
                    },
                )
                return {
                    "verified": False,
                    "reply": (
                        f"Merci ! Ton adresse {pending_email} est vérifiée. "
                        f"Comme ton ancien compte Cinemistou (*{jf_name}*) n'avait pas encore d'e-mail, "
                        "j'ai envoyé une demande de validation à Thomas. Je te préviens dès qu'il a confirmé !"
                    ),
                }

            with self._get_jf_lock(jf_id):
                if self.db.get_user_by_jellyfin_id(jf_id):
                    self.db.reset_onboarding_state_preserving_limits(uid, state="awaiting_email", now=now)
                    return {
                        "verified": False,
                        "reply": "Ce compte Cinemistou vient déjà d'être lié à un autre numéro WhatsApp. Vois avec Thomas si besoin.",
                    }
                try:
                    self.db.add_user(uid, jf_name, channel="wa", jellyfin_user_id=jf_id, email=pending_email)
                except sqlite3.IntegrityError:
                    self.db.reset_onboarding_state_preserving_limits(uid, state="awaiting_email", now=now)
                    return {
                        "verified": False,
                        "reply": "Ce compte Cinemistou vient déjà d'être lié à un autre numéro WhatsApp. Vois avec Thomas si besoin.",
                    }
                self.db.delete_onboarding_session(uid)
            self.db.audit(
                "onboarding",
                "user_verified",
                {
                    "user_id": uid,
                    "jf_id": jf_id,
                    "jf_name": jf_name,
                    "email": pending_email,
                    "jfa_synced": False,
                },
            )
            self.ntfy._publish(
                {
                    "title": "Cinemistou New User",
                    "message": f"Linked: {jf_name} ({pending_email}, {uid})",
                }
            )
            return {
                "verified": True,
                "reply": (
                    f"C'est bon *{jf_name}*, ton numéro WhatsApp est maintenant lié à ton compte Cinemistou ! "
                    "Tu peux me demander n'importe quel film ou série dès maintenant (ex : « Ajoute Dune en français »)."
                ),
            }

        self.db.upsert_onboarding_session(uid, now=now, state="awaiting_email")
        return {
            "verified": False,
            "reply": "Quelle est ton adresse e-mail Cinemistou ?",
        }


class _ThreadingUnixRPCServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


def _make_handler(service: ReqService) -> type[socketserver.StreamRequestHandler]:
    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            raw = self.rfile.readline(1024 * 1024)
            if not raw:
                return
            try:
                req = json.loads(raw.decode("utf-8"))
                method = str(req.get("method") or "")
                params = req.get("params") or {}
                result = service.handle(method, params)
                resp = {"ok": True, "result": result}
            except Exception as exc:
                traceback.print_exc(file=sys.stderr)
                resp = {"ok": False, "error": str(exc)}
            self.wfile.write((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
            self.wfile.flush()

    return Handler


def main() -> int:
    sock_path = Path(os.environ.get("CINEMISTOU_SOCK_PATH", DEFAULT_SOCK_PATH))
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    if sock_path.exists():
        sock_path.unlink()

    service = ReqService()
    server = _ThreadingUnixRPCServer(str(sock_path), _make_handler(service))
    os.chmod(sock_path, 0o660)

    def _shutdown(signum: int, _frame: Any) -> None:
        print(f"cinemistou-reqd stopping (signal {signum})", file=sys.stderr)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    print(f"cinemistou-reqd listening on {sock_path}", file=sys.stderr)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        service.db.close()
        if sock_path.exists():
            sock_path.unlink()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
