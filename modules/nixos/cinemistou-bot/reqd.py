#!/usr/bin/env python3
"""Unix-socket JSON-RPC control-plane daemon for Cinemistou request bot (runs as app-manager)."""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import shutil
import signal
import socketserver
import sys
import threading
import time
import traceback
import unicodedata
from pathlib import Path
from typing import Any, Callable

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
    decomposed = unicodedata.normalize("NFKD", raw or "")
    ascii_ish = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return _WS_NORM_RE.sub(" ", ascii_ish.lower()).strip()


def match_jfa_users(query: str, users: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Match an enabled jfa-go user by accent-insensitive exact name/label, then tokens/prefix (>=3 chars)."""
    q = _norm_user_text(query)
    if len(q) < 2:
        return []
    enabled = [u for u in users if not u.get("disabled")]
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
        return results[:8]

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
            raw_releases = self.sonarr.get_releases(arr_id, season_number=season_number)

        scored = score_releases(
            raw_releases,
            media_type=media_type,
            original_lang=orig_lang,
            requested_lang=requested_lang,
            runtime_min=runtime_min,
            indexer_map=idx_map,
            is_anime=is_anime,
            want_full_season=(media_type == "series" and season_number is not None),
            seasons_requested=seasons_count,
            season_episode_count=season_ep_count,
            min_seeders=1 if allow_low_seeders else 2,
            limit=5,
        )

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
        self.qbt.add_torrent(
            torrent_bytes=torrent_bytes,
            magnet_url=magnet_url,
            tag=f"req-{req_id}",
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
            summary = f"{cand['episode_count']} eps ({size_gb:.1f} GB, {cand['audio_class']}, {cand['seeders']}s)"
            self.ntfy.notify_approval(
                req["title"],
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

        self.ntfy.notify_request(
            user_label,
            req["title"],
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

    def _approval_action(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_token = str(params.get("token") or "").strip()
        consumed = self.db.consume_approval_token(raw_token)
        if not consumed:
            return {"ok": False, "error": "invalid_or_expired"}
        req_id = int(consumed["request_id"])
        req = self.db.get_request(req_id)
        if not req:
            return {"ok": False, "error": "request_missing"}
        if consumed["action"] == "approve":
            try:
                self._enqueue_candidate(req_id, req["candidate"])
                self.db.update_request(req_id, status="downloading")
                self.ntfy.notify_request(
                    "approved",
                    req["title"],
                    req["year"],
                    req["candidate"]["audio_class"],
                    float(req["candidate"]["size_gb"]),
                    int(req["candidate"]["seeders"]),
                )
                yr = f" ({req['year']})" if req.get("year") else ""
                for sub in req.get("subscribers") or []:
                    self.db.enqueue_notification(
                        sub,
                        f"Bonne nouvelle ! Ta demande pour {req['title']}{yr} a été approuvée par Thomas et est en cours de téléchargement. Je te préviens dès qu'elle est prête sur Cinemistou.",
                        request_id=req_id,
                        kind="approved",
                    )
            except Exception as exc:
                self.db.update_request(req_id, status="failed", error=str(exc))
                self.ntfy.notify_alert("Cinemistou Approved Grab Failed", f"{req['title']}: {exc}")
                yr = f" ({req['year']})" if req.get("year") else ""
                for sub in req.get("subscribers") or []:
                    self.db.enqueue_notification(
                        sub,
                        f"Désolé, impossible de lancer le téléchargement de {req['title']}{yr} après approbation. Thomas a été prévenu.",
                        request_id=req_id,
                        kind="failed",
                    )
                return {"ok": False, "error": str(exc), "request_id": req_id}
        else:
            yr = f" ({req['year']})" if req.get("year") else ""
            for sub in req.get("subscribers") or []:
                self.db.enqueue_notification(
                    sub,
                    f"Désolé, ta demande pour {req['title']}{yr} n'a pas été approuvée pour le moment. N'hésite pas à voir directement avec Thomas.",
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
        return [
            {
                "id": r["id"],
                "media_type": r["media_type"],
                "title": r["title"],
                "year": r["year"],
                "season_number": r["season_number"],
                "requested_lang": r["requested_lang"],
                "status": r["status"],
                "size_gb": r["candidate"].get("size_gb"),
                "audio_class": r["candidate"].get("audio_class"),
                "needs_downscale": bool(r["candidate"].get("needs_downscale")),
                "error": r["error"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in items
        ]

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
            self.db.reset_onboarding_state_preserving_limits(uid, state="awaiting_email", now=now)
            return {
                "verified": False,
                "reply": "D'accord, on recommence ! Quelle est ton adresse e-mail Cinemistou ?",
            }

        state = str((sess or {}).get("state") or "new")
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
                (u for u in users if not u.get("disabled") and str(u.get("email") or "").lower() == email),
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

            synced = False
            if needs_upd:
                try:
                    synced = bool(self.jfa.set_user_email(jf_id, pending_email))
                except Exception as exc:
                    print(f"onboarding jfa set_user_email error: {exc}", file=sys.stderr)
                    synced = False
                if not synced:
                    self.ntfy.notify_alert(
                        "Cinemistou jfa-go Email Sync Failed",
                        f"{jf_name} ({pending_email}): email sync failed after OTP verification.",
                    )

            self.db.add_user(uid, jf_name, channel="wa", jellyfin_user_id=jf_id, email=pending_email)
            self.db.delete_onboarding_session(uid)
            self.db.audit(
                "onboarding",
                "user_verified",
                {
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
                    "message": f"Linked: {jf_name} ({pending_email}, {uid}){suffix}",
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
