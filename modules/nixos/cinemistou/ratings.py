#!/usr/bin/env python3
"""Cinemistou multi-country parental-rating sync, audit, and account-tier helper (stdlib only)."""

from __future__ import annotations

import argparse
import base64
import collections
import http.client
import json
import os
import re
import secrets
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

APPS_BASE = Path("/home/app-manager/applications/cinemistou")
DEFAULT_JF_DB = APPS_BASE / "jellyfin" / "config" / "data" / "jellyfin.db"
DEFAULT_RADARR_DB = APPS_BASE / "radarr" / "radarr.db"
DEFAULT_SONARR_DB = APPS_BASE / "sonarr" / "sonarr.db"
DEFAULT_JFA_CONFIG = APPS_BASE / "jfa-go" / "config.ini"
DEFAULT_OVERRIDES_PATH = Path(__file__).resolve().parent / "ratings-overrides.json"

TARGET_COUNTRIES = ("FR", "US", "GB", "DE")
CANONICAL_RATINGS = ("0+", "6+", "10", "12", "16", "18")
RATING_TO_SCORE = {
    "0+": 0,
    "6+": 6,
    "10": 10,
    "12": 12,
    "16": 16,
    "18": 18,
}
GENRE_ANIMATION = 16
GENRE_FAMILY = 10751

BLOCK_UNRATED_ALL = [
    "Movie",
    "Trailer",
    "Series",
    "LiveTvChannel",
    "LiveTvProgram",
    "ChannelContent",
]
VALID_UNRATED_ITEMS = frozenset(
    {
        "Movie",
        "Trailer",
        "Series",
        "Music",
        "Book",
        "LiveTvChannel",
        "LiveTvProgram",
        "ChannelContent",
        "Other",
    }
)
REQUIRED_BLOCK_UNRATED = frozenset({"Movie", "Series", "LiveTvChannel", "LiveTvProgram"})

TIERS: dict[str, dict[str, Any]] = {
    "kids-6": {
        "max_parental_rating": 6,
        "block_unrated_items": list(BLOCK_UNRATED_ALL),
        "enable_live_tv_access": False,
        "enable_live_tv_management": False,
        "enable_all_folders": False,
        "folder_names": ("movies", "shows"),
    },
    "kids-10": {
        "max_parental_rating": 10,
        "block_unrated_items": list(BLOCK_UNRATED_ALL),
        "enable_live_tv_access": False,
        "enable_live_tv_management": False,
        "enable_all_folders": False,
        "folder_names": ("movies", "shows"),
    },
    "teens-12": {
        "max_parental_rating": 12,
        "block_unrated_items": list(BLOCK_UNRATED_ALL),
        "enable_live_tv_access": False,
        "enable_live_tv_management": False,
        "enable_all_folders": False,
        "folder_names": ("movies", "shows"),
    },
    "adult": {
        "max_parental_rating": None,
        "block_unrated_items": [],
        "enable_live_tv_access": True,
        "enable_live_tv_management": False,
        "enable_all_folders": True,
        "folder_names": (),
    },
}

TEMPLATE_PROFILES: tuple[tuple[str, str], ...] = (
    ("template-adult", "adult"),
    ("template-kids-6", "kids-6"),
    ("template-kids-10", "kids-10"),
    ("template-teens-12", "teens-12"),
)

JFA_DEFAULT_PROFILE = "Adult"

JFA_PROFILE_SPECS: tuple[tuple[str, str, str], ...] = (
    ("Adult", "template-adult", "adult"),
    ("Kids 6+", "template-kids-6", "kids-6"),
    ("Kids 10+", "template-kids-10", "kids-10"),
    ("Teens 12+", "template-teens-12", "teens-12"),
)

_UNRATED_TOKENS = frozenset(
    {
        "",
        "NR",
        "UR",
        "UNRATED",
        "NOT RATED",
        "N/A",
        "NA",
        "FR-NR",
        "NONE",
        "UNKNOWN",
    }
)
_LEADING_NEG_RE = re.compile(r"^-\d+$")

_JF_MOVIE_TYPE = "MediaBrowser.Controller.Entities.Movies.Movie"
_JF_SERIES_TYPE = "MediaBrowser.Controller.Entities.TV.Series"


def snap_to_fr_tier(score: int) -> str:
    """Snap a numeric parental score onto Jellyfin 12.0's canonical FR tier strings."""
    if score <= 0:
        return "0+"
    if score <= 6:
        return "6+"
    if score <= 10:
        return "10"
    if score <= 12:
        return "12"
    if score <= 16:
        return "16"
    return "18"


def normalize_malformed_official_rating(raw: str | None) -> str | None:
    """Fix legacy leading-dash official ratings like '-12' -> 'FR-12'."""
    text = str(raw or "").strip()
    if _LEADING_NEG_RE.match(text):
        return f"FR-{text.lstrip('-')}"
    return None


def _clean_cert(raw: str | None) -> str:
    return re.sub(r"\s+", " ", str(raw or "").strip()).upper()


def _is_family_friendly_pg(
    genres: set[int],
    fr_score: int | None,
    gb_max: int | None,
    de_max: int | None,
) -> bool:
    has_family_genre = (GENRE_ANIMATION in genres) or (GENRE_FAMILY in genres)
    return (
        has_family_genre
        and (fr_score is None or fr_score == 0)
        and (gb_max is None or gb_max < 12)
        and (de_max is None or de_max < 12)
    )


def parse_fr_cert(raw: str | None) -> int | None:
    cert = _clean_cert(raw)
    if cert in _UNRATED_TOKENS:
        return None
    if cert.startswith("FR-"):
        cert = cert[3:].strip()
    if cert in _UNRATED_TOKENS:
        return None
    if cert in {"TP", "U", "TOUS PUBLICS", "TOUT PUBLIC", "0+", "0"}:
        return 0
    if cert in {"6+", "6"}:
        return 6
    if cert in {"9+", "9"}:
        return 9
    if cert in {"10", "-10", "10+"}:
        return 10
    if cert in {"12", "-12", "12+"}:
        return 12
    if cert in {"14+", "14"}:
        return 14
    if cert in {"16", "-16", "16+"}:
        return 16
    if cert in {"18", "-18", "18+", "X"}:
        return 18
    return None


def parse_us_cert(raw: str | None, *, family_pg: bool = False) -> int | None:
    cert = _clean_cert(raw)
    if cert in _UNRATED_TOKENS or cert == "TOUT PUBLIC":
        return None
    if cert.startswith("US-"):
        cert = cert[3:].strip()
    if cert.startswith("RATED "):
        cert = cert[6:].strip()
    if cert in {"G", "TV-Y", "TV-G", "APPROVED", "PASSED"}:
        return 0
    if cert in {"TV-Y7", "TV-Y7-FV"}:
        return 6
    if cert == "PG" or cert == "TV-PG" or cert.startswith("TV-PG-"):
        return 6 if family_pg else 10
    if cert == "PG-13" or cert == "TV-14" or cert.startswith("TV-14-"):
        return 12
    if cert == "R" or cert == "TV-MA" or cert.startswith("TV-MA-"):
        return 16
    if cert in {"NC-17", "TV-X", "TV-AO", "X"}:
        return 18
    return None


def parse_gb_cert(raw: str | None, *, family_pg: bool = False) -> int | None:
    cert = _clean_cert(raw)
    if cert in _UNRATED_TOKENS or cert == "TOUT PUBLIC":
        return None
    if cert.startswith("GB-") or cert.startswith("UK-"):
        cert = cert[3:].strip()
    if cert in {"U", "UC"}:
        return 0
    if cert == "PG":
        return 6 if family_pg else 10
    if cert in {"12", "12A"}:
        return 12
    if cert == "15":
        return 16
    if cert in {"18", "R18"}:
        return 18
    return None


def parse_de_cert(raw: str | None) -> int | None:
    cert = _clean_cert(raw)
    if cert in _UNRATED_TOKENS or cert == "TOUT PUBLIC":
        return None
    if cert.startswith("DE-"):
        cert = cert[3:].strip()
    if cert.startswith("FSK ") or cert.startswith("FSK-"):
        cert = cert[4:].strip()
    if cert in {"0", "0+"}:
        return 0
    if cert in {"6", "6+"}:
        return 6
    if cert in {"12", "12+"}:
        return 12
    if cert in {"16", "16+"}:
        return 16
    if cert in {"18", "18+"}:
        return 18
    return None


def parse_generic_cert(raw: str | None, *, genres: set[int] | None = None) -> int | None:
    """Fallback parser for Radarr/Sonarr certifications or Jellyfin OfficialRating."""
    cert = _clean_cert(raw)
    if cert in _UNRATED_TOKENS:
        return None
    # Try FR first when explicitly FR-prefixed or leading-dash/FR words.
    if cert.startswith("FR-") or cert in {"TP", "TOUS PUBLICS", "TOUT PUBLIC"}:
        return parse_fr_cert(cert)
    if _LEADING_NEG_RE.match(cert):
        val = int(cert.lstrip("-"))
        return max(0, min(val, 18))
    if cert.endswith("+") and cert[:-1].isdigit():
        return max(0, min(int(cert[:-1]), 18))
    if cert.isdigit():
        return max(0, min(int(cert), 18))
    family_pg = _is_family_friendly_pg(genres or set(), None, None, None)
    for fn in (
        lambda c: parse_us_cert(c, family_pg=family_pg),
        lambda c: parse_gb_cert(c, family_pg=family_pg),
        parse_de_cert,
        parse_fr_cert,
    ):
        score = fn(cert)
        if score is not None:
            return score
    return None


def load_overrides(path: str | Path | None = None) -> dict[str, dict[str, Any]]:
    env_override = os.environ.get("CINEMISTOU_RATINGS_OVERRIDES", "").strip()
    explicit = bool(path) or bool(env_override)
    raw_path = path or env_override or DEFAULT_OVERRIDES_PATH
    p = Path(raw_path)
    if not p.is_file():
        if explicit:
            raise FileNotFoundError(f"Overrides file not found: {p}")
        return {}
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Overrides file must be a JSON object: {p}")
    entries = data.get("overrides", data)
    if not isinstance(entries, dict):
        raise ValueError(f"Overrides 'overrides' key must be a JSON object: {p}")
    validated: dict[str, dict[str, Any]] = {}
    for key, val in entries.items():
        if str(key).startswith("_"):
            continue
        if isinstance(val, str):
            rating = val.strip()
            meta: dict[str, Any] = {"rating": rating}
        elif isinstance(val, dict):
            rating = str(val.get("rating") or "").strip()
            meta = dict(val)
        else:
            raise ValueError(f"Invalid override value for '{key}': {val!r}")
        if rating not in CANONICAL_RATINGS:
            raise ValueError(
                f"Override '{key}' has invalid rating '{rating}'; expected one of {CANONICAL_RATINGS}"
            )
        tags = meta.get("tags")
        if tags is not None:
            if not isinstance(tags, list) or not all(isinstance(t, str) and t.strip() for t in tags):
                raise ValueError(f"Override '{key}' has invalid tags list: {tags!r}")
            meta["tags"] = [t.strip() for t in tags]
        validated[str(key)] = meta
    return validated


def lookup_override(
    overrides: dict[str, dict[str, Any]],
    *,
    media_type: str,
    tmdb_id: str | None = None,
    tvdb_id: str | None = None,
    imdb_id: str | None = None,
    name: str | None = None,
) -> tuple[str, dict[str, Any]] | None:
    kind = "movie" if str(media_type).lower() == "movie" else "series"
    has_provider_id = bool(tmdb_id or tvdb_id or imdb_id)
    candidates: list[str] = []
    if tmdb_id:
        candidates.append(f"{kind}:tmdb:{tmdb_id}")
    if tvdb_id:
        candidates.append(f"{kind}:tvdb:{tvdb_id}")
    if imdb_id:
        candidates.append(f"{kind}:imdb:{imdb_id}")
    if not has_provider_id and name:
        candidates.append(f"{kind}:name:{name}")
    for key in candidates:
        if key in overrides:
            return key, overrides[key]
    return None


def _max_valid(scores: list[int | None]) -> int | None:
    valid = [s for s in scores if s is not None]
    return max(valid) if valid else None


def compute_effective_rating(
    *,
    media_type: str,
    tmdb_id: str | None = None,
    tvdb_id: str | None = None,
    imdb_id: str | None = None,
    name: str | None = None,
    tmdb_certs: dict[str, list[str]] | None = None,
    genres: set[int] | None = None,
    fallback_cert: str | None = None,
    official_rating: str | None = None,
    overrides: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute canonical FR CustomRating using override > max(FR, US, GB, DE) > fallbacks."""
    genre_set = set(genres or ())
    certs = {k.upper(): list(v) for k, v in (tmdb_certs or {}).items() if v}

    if overrides:
        hit = lookup_override(
            overrides,
            media_type=media_type,
            tmdb_id=tmdb_id,
            tvdb_id=tvdb_id,
            imdb_id=imdb_id,
            name=name,
        )
        if hit is not None:
            okey, meta = hit
            rating = str(meta["rating"])
            return {
                "rating": rating,
                "score": RATING_TO_SCORE[rating],
                "source": f"override:{okey}",
                "country_certs": certs,
                "country_scores": {},
                "needs_review": False,
                "override_reason": str(meta.get("reason") or ""),
                "tags": list(meta.get("tags") or []),
            }

    # Pre-compute FR, DE, and non-PG GB scores so family-friendly PG check stays conservative.
    fr_score = _max_valid([parse_fr_cert(c) for c in certs.get("FR", [])])
    de_score = _max_valid([parse_de_cert(c) for c in certs.get("DE", [])])
    gb_raw_max = _max_valid([parse_gb_cert(c, family_pg=False) for c in certs.get("GB", [])])
    family_pg = _is_family_friendly_pg(genre_set, fr_score, gb_raw_max, de_score)
    us_score = _max_valid([parse_us_cert(c, family_pg=family_pg) for c in certs.get("US", [])])
    gb_score = _max_valid([parse_gb_cert(c, family_pg=family_pg) for c in certs.get("GB", [])])

    country_scores: dict[str, int] = {}
    for code, sc in (("FR", fr_score), ("US", us_score), ("GB", gb_score), ("DE", de_score)):
        if sc is not None:
            country_scores[code] = sc

    if country_scores:
        best_score = max(country_scores.values())
        rating = snap_to_fr_tier(best_score)
        only_fr_zero = list(country_scores.keys()) == ["FR"] and country_scores["FR"] == 0
        return {
            "rating": rating,
            "score": RATING_TO_SCORE[rating],
            "source": "tmdb",
            "country_certs": certs,
            "country_scores": country_scores,
            "needs_review": only_fr_zero,
            "override_reason": "",
            "tags": [],
        }

    fb_score = parse_generic_cert(fallback_cert, genres=genre_set)
    if fb_score is not None:
        rating = snap_to_fr_tier(fb_score)
        return {
            "rating": rating,
            "score": RATING_TO_SCORE[rating],
            "source": "arr_fallback",
            "country_certs": certs,
            "country_scores": {},
            "needs_review": fb_score == 0,
            "override_reason": "",
            "tags": [],
        }

    jf_score = parse_generic_cert(official_rating, genres=genre_set)
    if jf_score is not None:
        rating = snap_to_fr_tier(jf_score)
        return {
            "rating": rating,
            "score": RATING_TO_SCORE[rating],
            "source": "jellyfin_official",
            "country_certs": certs,
            "country_scores": {},
            "needs_review": jf_score == 0,
            "override_reason": "",
            "tags": [],
        }

    return {
        "rating": None,
        "score": None,
        "source": "unrated",
        "country_certs": certs,
        "country_scores": {},
        "needs_review": True,
        "override_reason": "",
        "tags": [],
    }


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: Any = None,
    timeout: float = 15.0,
) -> Any:
    hdrs = {"Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if not raw:
            return None
        return json.loads(raw.decode("utf-8"))


class TmdbClient:
    """Minimal TMDB v3 client fetching genres and FR/US/GB/DE certifications."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        read_access_token: str | None = None,
        base_url: str = "https://api.themoviedb.org/3",
        timeout: float = 15.0,
        max_retries: int = 3,
        cache_ttl: float = 86400.0,
        max_cache_entries: int = 512,
    ) -> None:
        self.api_key = (
            os.environ.get("TMDB_API_KEY", "").strip() if api_key is None else api_key.strip()
        )
        self.read_access_token = (
            os.environ.get("TMDB_READ_ACCESS_TOKEN", "").strip()
            if read_access_token is None
            else read_access_token.strip()
        )
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.cache_ttl = cache_ttl
        self.max_cache_entries = max_cache_entries
        self._cache: dict[tuple[str, str], tuple[float, tuple[set[int], dict[str, list[str]]]]] = {}

    def _cache_get(self, key: tuple[str, str]) -> tuple[set[int], dict[str, list[str]]] | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        expiry, value = entry
        if time.monotonic() >= expiry:
            self._cache.pop(key, None)
            return None
        return value

    def _cache_set(self, key: tuple[str, str], value: tuple[set[int], dict[str, list[str]]]) -> None:
        if not value[1] or self.cache_ttl <= 0 or self.max_cache_entries <= 0:
            return
        now = time.monotonic()
        if len(self._cache) >= self.max_cache_entries and key not in self._cache:
            expired = [k for k, (exp, _) in self._cache.items() if now >= exp]
            for k in expired:
                self._cache.pop(k, None)
            if len(self._cache) >= self.max_cache_entries:
                oldest_key = min(self._cache, key=lambda k: self._cache[k][0])
                self._cache.pop(oldest_key, None)
        self._cache[key] = (now + self.cache_ttl, value)

    def is_configured(self) -> bool:
        return bool(self.read_access_token or self.api_key)

    def _get(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        if not self.is_configured():
            raise RuntimeError("TMDB credentials are not configured")
        q: dict[str, str] = dict(params or {})
        headers: dict[str, str] = {}
        if self.read_access_token:
            headers["Authorization"] = f"Bearer {self.read_access_token}"
        else:
            q["api_key"] = self.api_key
        url = f"{self.base_url}{path}"
        if q:
            url = f"{url}?{urllib.parse.urlencode(q)}"
        for attempt in range(self.max_retries):
            try:
                return _http_json(url, headers=headers, timeout=self.timeout) or {}
            except urllib.error.HTTPError as exc:
                code = exc.code
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    if code == 404:
                        return {}
                    if code in (429, 502, 503, 504) and attempt + 1 < self.max_retries:
                        try:
                            delay = min(max(float(retry_after or "0.5"), 0.2), 5.0)
                        except ValueError:
                            delay = 0.5
                        time.sleep(delay)
                        continue
                    raise
                finally:
                    if code == 404 or (code in (429, 502, 503, 504) and attempt + 1 < self.max_retries):
                        exc.close()
        raise RuntimeError("TMDB request retry exhausted")

    def resolve_tv_by_tvdb(self, tvdb_id: str) -> str | None:
        raw = self._get(
            f"/find/{urllib.parse.quote(str(tvdb_id), safe='')}",
            {"external_source": "tvdb_id"},
        )
        hits = raw.get("tv_results") or []
        if hits and hits[0].get("id"):
            return str(hits[0]["id"])
        return None

    def fetch_movie_ratings(self, tmdb_id: str) -> tuple[set[int], dict[str, list[str]]]:
        key = ("movie", str(tmdb_id))
        cached = self._cache_get(key)
        if cached is not None:
            return cached
        raw = self._get(
            f"/movie/{urllib.parse.quote(str(tmdb_id), safe='')}",
            {"append_to_response": "release_dates"},
        )
        genres = {
            int(g["id"]) for g in (raw.get("genres") or []) if isinstance(g, dict) and g.get("id")
        }
        certs: dict[str, list[str]] = {}
        for entry in (raw.get("release_dates") or {}).get("results") or []:
            cc = str(entry.get("iso_3166_1") or "").upper()
            if cc not in TARGET_COUNTRIES:
                continue
            vals: list[str] = []
            for rd in entry.get("release_dates") or []:
                c = str(rd.get("certification") or "").strip()
                if c and c not in vals:
                    vals.append(c)
            if vals:
                certs[cc] = vals
        res = (genres, certs)
        self._cache_set(key, res)
        return res

    def fetch_series_ratings(
        self,
        *,
        tmdb_id: str | None = None,
        tvdb_id: str | None = None,
    ) -> tuple[set[int], dict[str, list[str]]]:
        tid = str(tmdb_id).strip() if tmdb_id else ""
        if not tid and tvdb_id:
            tid = self.resolve_tv_by_tvdb(str(tvdb_id)) or ""
        if not tid:
            return set(), {}
        key = ("series", tid)
        cached = self._cache_get(key)
        if cached is not None:
            return cached
        raw = self._get(
            f"/tv/{urllib.parse.quote(tid, safe='')}",
            {"append_to_response": "content_ratings"},
        )
        genres = {
            int(g["id"]) for g in (raw.get("genres") or []) if isinstance(g, dict) and g.get("id")
        }
        certs: dict[str, list[str]] = {}
        for entry in (raw.get("content_ratings") or {}).get("results") or []:
            cc = str(entry.get("iso_3166_1") or "").upper()
            if cc not in TARGET_COUNTRIES:
                continue
            c = str(entry.get("rating") or "").strip()
            if c:
                certs.setdefault(cc, [])
                if c not in certs[cc]:
                    certs[cc].append(c)
        res = (genres, certs)
        self._cache_set(key, res)
        return res


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, sock_path: str, timeout: float = 5.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._sock_path = sock_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._sock_path)
        self.sock = sock


def resolve_container_ip(
    container: str = "jellyfin",
    preferred_networks: tuple[str, ...] = ("traefik", "cinemistou_default"),
    sock_path: str = "/var/run/docker.sock",
) -> str:
    conn = _UnixHTTPConnection(sock_path, timeout=5.0)
    try:
        conn.request("GET", f"/containers/{urllib.parse.quote(container, safe='')}/json")
        resp = conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            raise RuntimeError(f"Docker inspect {container} returned HTTP {resp.status}")
        info = json.loads(body.decode("utf-8"))
    finally:
        conn.close()
    networks = (info.get("NetworkSettings") or {}).get("Networks") or {}
    for net_name in preferred_networks:
        ip = (networks.get(net_name) or {}).get("IPAddress") or ""
        if ip:
            return ip
    for net in networks.values():
        ip = (net or {}).get("IPAddress") or ""
        if ip:
            return ip
    raise RuntimeError(f"No IPv4 address found for container '{container}'")


def _parse_jfa_ini(path: Path) -> dict[str, dict[str, str]]:
    if not path.is_file():
        return {}
    section = ""
    out: dict[str, dict[str, str]] = {}
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            out.setdefault(section, {})
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            k = k.strip().lower()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"', "`"):
                v = v[1:-1]
            out.setdefault(section, {})[k] = v
    return out


def _parse_jfa_jellyfin_creds(path: Path) -> tuple[str, str]:
    jf = _parse_jfa_ini(path).get("jellyfin") or {}
    return jf.get("username", ""), jf.get("password", "")


def build_updated_item_dto(
    full_dto: dict[str, Any],
    *,
    custom_rating: str,
    fix_official_rating: str | None = None,
    add_tags: list[str] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Return (updated_dto, changed) modifying only CustomRating, malformed OfficialRating, and additive tags."""
    if custom_rating not in CANONICAL_RATINGS:
        raise ValueError(f"Invalid canonical rating: {custom_rating!r}")
    dto = json.loads(json.dumps(full_dto))
    changed = False
    if dto.get("CustomRating") != custom_rating:
        dto["CustomRating"] = custom_rating
        changed = True
    if fix_official_rating and dto.get("OfficialRating") != fix_official_rating:
        dto["OfficialRating"] = fix_official_rating
        changed = True
    if add_tags:
        existing = list(dto.get("Tags") or [])
        lower_seen = {str(t).strip().lower() for t in existing}
        for tag in add_tags:
            clean = str(tag).strip()
            if clean and clean.lower() not in lower_seen:
                existing.append(clean)
                lower_seen.add(clean.lower())
                changed = True
        dto["Tags"] = existing
    return dto, changed


def build_tier_policy(
    current_policy: dict[str, Any],
    tier_name: str,
    folder_ids: dict[str, str],
) -> dict[str, Any]:
    """Build updated Jellyfin UserPolicy JSON dict for a named age tier."""
    if tier_name not in TIERS:
        raise ValueError(f"Unknown tier '{tier_name}'; expected one of {tuple(TIERS)}")
    spec = TIERS[tier_name]
    pol = json.loads(json.dumps(current_policy))
    pol["MaxParentalRating"] = spec["max_parental_rating"]
    pol["MaxParentalSubRating"] = None
    pol["BlockUnratedItems"] = list(spec["block_unrated_items"])
    pol["EnableLiveTvAccess"] = bool(spec["enable_live_tv_access"])
    if spec["enable_live_tv_management"] is not None:
        pol["EnableLiveTvManagement"] = bool(spec["enable_live_tv_management"])
    if spec["enable_all_folders"]:
        pol["EnableAllFolders"] = True
        pol["EnabledFolders"] = []
    else:
        missing = [fname for fname in spec["folder_names"] if fname not in folder_ids]
        if missing:
            raise RuntimeError(
                f"Missing required Jellyfin library folders for tier '{tier_name}': {missing} "
                f"(found: {sorted(folder_ids)})"
            )
        wanted = [folder_ids[fname] for fname in spec["folder_names"]]
        pol["EnableAllFolders"] = False
        pol["EnabledFolders"] = wanted
    return pol


class JellyfinAdminClient:
    """Minimal Jellyfin admin API client for reading items/users and updating ratings/policies."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        jfa_config_path: Path = DEFAULT_JFA_CONFIG,
        device_id: str = "cinemistou-ratings",
        timeout: float = 20.0,
    ) -> None:
        self._explicit_base_url = base_url.rstrip("/") if base_url else ""
        self._api_key = (
            os.environ.get("JELLYFIN_API_KEY", "").strip() if api_key is None else api_key.strip()
        )
        self._jfa_config_path = jfa_config_path
        self._device_id = device_id
        self._timeout = timeout
        self._token = ""
        self._admin_user_id = ""

    def _base_url(self) -> str:
        if self._explicit_base_url:
            return self._explicit_base_url
        env_url = os.environ.get("JELLYFIN_URL", "").strip().rstrip("/")
        if env_url:
            return env_url
        ip = resolve_container_ip("jellyfin", ("traefik", "cinemistou_default"))
        return f"http://{ip}:8096"

    def _auth_header_prefix(self) -> str:
        return (
            'MediaBrowser Client="CinemistouRatings", Device="vps-8karm", '
            f'DeviceId="{self._device_id}", Version="1.0.0"'
        )

    def _get_token(self) -> str:
        if self._api_key:
            return self._api_key
        if self._token:
            return self._token
        user, pw = _parse_jfa_jellyfin_creds(self._jfa_config_path)
        if not user or not pw:
            raise RuntimeError("Neither JELLYFIN_API_KEY nor jfa-go Jellyfin credentials available")
        resp = _http_json(
            f"{self._base_url()}/Users/AuthenticateByName",
            method="POST",
            headers={"Authorization": self._auth_header_prefix()},
            payload={"Username": user, "Pw": pw},
            timeout=self._timeout,
        ) or {}
        tok = str(resp.get("AccessToken") or "").strip()
        if not tok:
            raise RuntimeError("Jellyfin login returned no AccessToken")
        self._token = tok
        return tok

    def _request(self, path: str, *, method: str = "GET", payload: Any = None) -> Any:
        tok = self._get_token()
        return _http_json(
            f"{self._base_url()}{path}",
            method=method,
            headers={"Authorization": f'{self._auth_header_prefix()}, Token="{tok}"'},
            payload=payload,
            timeout=self._timeout,
        )

    def list_users(self) -> list[dict[str, Any]]:
        return list(self._request("/Users") or [])

    def get_admin_user_id(self) -> str:
        if self._admin_user_id:
            return self._admin_user_id
        for u in self.list_users():
            if (u.get("Policy") or {}).get("IsAdministrator"):
                uid = str(u.get("Id") or "").strip()
                if uid:
                    self._admin_user_id = uid
                    return uid
        raise RuntimeError("No Jellyfin administrator user found")

    def get_item_full(self, admin_user_id: str, item_id: str) -> dict[str, Any]:
        return dict(
            self._request(
                f"/Users/{urllib.parse.quote(admin_user_id, safe='')}/Items/{urllib.parse.quote(item_id, safe='')}"
            )
            or {}
        )

    def list_library_items(self) -> list[dict[str, Any]]:
        raw = self._request(
            "/Items?IncludeItemTypes=Movie,Series&Recursive=true"
            "&Fields=ProviderIds,OfficialRating,CustomRating,Path,ProductionYear"
        ) or {}
        items: list[dict[str, Any]] = []
        for it in raw.get("Items") or []:
            path = str(it.get("Path") or "")
            if path.startswith("/media/movies/") or path.startswith("/media/series/"):
                pids = {str(k): str(v) for k, v in (it.get("ProviderIds") or {}).items() if v}
                items.append(
                    {
                        "id": str(it["Id"]),
                        "media_type": "movie" if it.get("Type") == "Movie" else "series",
                        "name": str(it.get("Name") or ""),
                        "year": it.get("ProductionYear"),
                        "official_rating": it.get("OfficialRating"),
                        "custom_rating": it.get("CustomRating"),
                        "score": None,
                        "path": path,
                        "provider_ids": pids,
                    }
                )
        items.sort(key=lambda x: (x["media_type"], x["name"].lower(), x["id"]))
        return items

    def update_item_rating(
        self,
        item_id: str,
        custom_rating: str,
        *,
        fix_official_rating: str | None = None,
        add_tags: list[str] | None = None,
    ) -> bool:
        admin_id = self.get_admin_user_id()
        full = self.get_item_full(admin_id, item_id)
        if not full:
            raise RuntimeError(f"Jellyfin item {item_id} returned empty DTO")
        updated, changed = build_updated_item_dto(
            full,
            custom_rating=custom_rating,
            fix_official_rating=fix_official_rating,
            add_tags=add_tags,
        )
        if not changed:
            return False
        self._request(
            f"/Items/{urllib.parse.quote(item_id, safe='')}",
            method="POST",
            payload=updated,
        )
        return True

    def get_library_folder_ids(self) -> dict[str, str]:
        folders = self._request("/Library/VirtualFolders") or []
        out: dict[str, str] = {}
        for f in folders:
            name = str(f.get("Name") or "").strip().lower()
            item_id = str(f.get("ItemId") or "").strip()
            if name and item_id and name != "recordings":
                out[name] = item_id
        return out

    def create_user(self, username: str) -> dict[str, Any]:
        return dict(
            self._request(
                "/Users/New",
                method="POST",
                payload={"Name": username, "Password": secrets.token_urlsafe(32)},
            )
            or {}
        )

    def update_user_policy(self, user_id: str, policy: dict[str, Any]) -> None:
        self._request(
            f"/Users/{urllib.parse.quote(user_id, safe='')}/Policy",
            method="POST",
            payload=policy,
        )


class JfaGoAdminClient:
    """Minimal jfa-go admin API client for managing invite/account age-tier profiles."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        jfa_config_path: Path = DEFAULT_JFA_CONFIG,
        timeout: float = 20.0,
    ) -> None:
        self._explicit_base_url = base_url.rstrip("/") if base_url else ""
        self._jfa_config_path = jfa_config_path
        self._timeout = timeout
        self._token = ""
        self._cached_base_url = ""

    def _cfg(self) -> tuple[str, str, str, str]:
        ini = _parse_jfa_ini(self._jfa_config_path)
        ui = ini.get("ui") or {}
        jf = ini.get("jellyfin") or {}
        port = str(ui.get("port") or "8056").strip()
        url_base = "/" + str(ui.get("url_base", "/accounts")).strip("/")
        if url_base == "/":
            url_base = ""
        username = str(jf.get("username") or "").strip()
        password = str(jf.get("password") or "")
        return port, url_base, username, password

    def _base_url(self) -> str:
        if self._cached_base_url:
            return self._cached_base_url
        if self._explicit_base_url:
            self._cached_base_url = self._explicit_base_url
            return self._cached_base_url
        env_url = os.environ.get("JFA_GO_URL", "").strip().rstrip("/")
        if env_url:
            self._cached_base_url = env_url
            return self._cached_base_url
        port, url_base, _, _ = self._cfg()
        ip = resolve_container_ip("jfa-go", ("traefik", "cinemistou_default"))
        self._cached_base_url = f"http://{ip}:{port}{url_base}"
        return self._cached_base_url

    def _login(self) -> str:
        _, _, username, password = self._cfg()
        if not username or not password:
            raise RuntimeError("Missing jfa-go [jellyfin] credentials in config.ini")
        creds = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        data = (
            _http_json(
                f"{self._base_url()}/token/login",
                headers={"Authorization": f"Basic {creds}"},
                timeout=self._timeout,
            )
            or {}
        )
        tok = str(data.get("token") or "").strip()
        if not tok:
            raise RuntimeError("jfa-go /token/login returned no token")
        self._token = tok
        return tok

    def _request(self, path: str, *, method: str = "GET", payload: Any = None) -> Any:
        tok = self._token or self._login()
        url = f"{self._base_url()}{path}"
        headers = {"Authorization": f"Bearer {tok}"}
        try:
            return _http_json(url, method=method, headers=headers, payload=payload, timeout=self._timeout)
        except urllib.error.HTTPError as exc:
            if exc.code != 401:
                exc.close()
                raise
            exc.close()
            tok = self._login()
            headers = {"Authorization": f"Bearer {tok}"}
            try:
                return _http_json(url, method=method, headers=headers, payload=payload, timeout=self._timeout)
            except urllib.error.HTTPError as exc2:
                exc2.close()
                raise

    def list_profiles(self) -> dict[str, Any]:
        return dict(self._request("/profiles", method="GET") or {})

    def get_raw_profile(self, name: str) -> dict[str, Any] | None:
        encoded = urllib.parse.quote(name, safe="")
        try:
            return dict(self._request(f"/profiles/raw/{encoded}", method="GET") or {})
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise

    def create_profile(
        self,
        name: str,
        user_id: str,
        *,
        homescreen: bool = False,
        jellyseerr: bool = False,
    ) -> None:
        payload: dict[str, Any] = {
            "name": name,
            "id": user_id,
            "homescreen": bool(homescreen),
        }
        if jellyseerr:
            payload["jellyseerr"] = True
        resp = self._request("/profiles", method="POST", payload=payload)
        if isinstance(resp, dict) and resp.get("success") is False:
            raise RuntimeError(f"jfa-go refused to create profile '{name}'")

    def set_default_profile(self, name: str) -> None:
        resp = self._request("/profiles/default", method="POST", payload={"name": name})
        if isinstance(resp, dict) and resp.get("success") is False:
            raise RuntimeError(f"jfa-go refused to set default profile '{name}'")


def _sqlite_ro(path: Path) -> sqlite3.Connection:
    encoded = urllib.parse.quote(str(path), safe="/")
    conn = sqlite3.connect(f"file:{encoded}?mode=ro", timeout=5.0, uri=True)
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def load_items_sqlite(jf_db: Path) -> list[dict[str, Any]]:
    conn = _sqlite_ro(jf_db)
    try:
        cur = conn.cursor()
        rows = cur.execute(
            """
            SELECT Id, Type, Name, ProductionYear, OfficialRating, CustomRating,
                   InheritedParentalRatingValue, Path
            FROM BaseItems
            WHERE Type IN (?, ?) AND (Path LIKE '/media/movies/%' OR Path LIKE '/media/series/%')
            ORDER BY Type, Name
            """,
            (_JF_MOVIE_TYPE, _JF_SERIES_TYPE),
        ).fetchall()
        items: list[dict[str, Any]] = []
        for iid, typ, name, yr, off_r, cust_r, score, path in rows:
            pids = dict(
                cur.execute(
                    "SELECT ProviderId, ProviderValue FROM BaseItemProviders WHERE ItemId = ?",
                    (iid,),
                ).fetchall()
            )
            items.append(
                {
                    "id": str(iid),
                    "media_type": "movie" if typ == _JF_MOVIE_TYPE else "series",
                    "name": str(name or ""),
                    "year": yr,
                    "official_rating": off_r,
                    "custom_rating": cust_r,
                    "score": score,
                    "path": str(path or ""),
                    "provider_ids": {str(k): str(v) for k, v in pids.items() if v},
                }
            )
        return items
    finally:
        conn.close()


def load_arr_cert_maps(
    radarr_db: Path | None,
    sonarr_db: Path | None,
) -> tuple[dict[str, str], dict[str, str]]:
    rad_map: dict[str, str] = {}
    son_map: dict[str, str] = {}
    if radarr_db and radarr_db.is_file():
        conn = _sqlite_ro(radarr_db)
        try:
            for tmdb_id, cert in conn.execute(
                "SELECT m.TmdbId, m.Certification FROM Movies mv "
                "JOIN MovieMetadata m ON mv.MovieMetadataId = m.Id"
            ):
                if tmdb_id and cert:
                    rad_map[str(tmdb_id)] = str(cert)
        finally:
            conn.close()
    if sonarr_db and sonarr_db.is_file():
        conn = _sqlite_ro(sonarr_db)
        try:
            for tvdb_id, cert in conn.execute("SELECT TvdbId, Certification FROM Series"):
                if tvdb_id and cert:
                    son_map[str(tvdb_id)] = str(cert)
        finally:
            conn.close()
    return rad_map, son_map


def sync_single_item(
    jellyfin_client: JellyfinAdminClient | Any,
    tmdb_client: TmdbClient | None,
    *,
    item_id: str,
    media_type: str,
    tmdb_id: str | None = None,
    tvdb_id: str | None = None,
    imdb_id: str | None = None,
    name: str | None = None,
    fallback_cert: str | None = None,
    official_rating: str | None = None,
    overrides: dict[str, dict[str, Any]] | None = None,
    apply: bool = True,
    allow_fallback_on_error: bool = False,
) -> dict[str, Any]:
    """Resolve and optionally apply CustomRating for a single Movie or Series item."""
    ov = overrides if overrides is not None else load_overrides()
    genres: set[int] = set()
    tmdb_certs: dict[str, list[str]] = {}
    tmdb_error = ""
    tmdb_unconfigured = False

    has_override = lookup_override(
        ov,
        media_type=media_type,
        tmdb_id=tmdb_id,
        tvdb_id=tvdb_id,
        imdb_id=imdb_id,
        name=name,
    ) is not None

    if not has_override:
        if tmdb_client is not None and tmdb_client.is_configured():
            try:
                if media_type == "movie" and tmdb_id:
                    genres, tmdb_certs = tmdb_client.fetch_movie_ratings(str(tmdb_id))
                elif media_type == "series" and (tmdb_id or tvdb_id):
                    genres, tmdb_certs = tmdb_client.fetch_series_ratings(
                        tmdb_id=tmdb_id, tvdb_id=tvdb_id
                    )
            except Exception as exc:
                tmdb_error = str(exc)
        else:
            tmdb_unconfigured = True

    fix_official = normalize_malformed_official_rating(official_rating)

    # Fail closed on TMDB outage/unconfigured so lenient single-country fallbacks (e.g. FR-U)
    # are never persisted silently over adult titles.
    if not has_override and not allow_fallback_on_error and (tmdb_error or tmdb_unconfigured):
        source = "tmdb_error" if tmdb_error else "tmdb_unconfigured"
        err_msg = tmdb_error or "TMDB credentials are not configured"
        return {
            "item_id": item_id,
            "media_type": media_type,
            "name": name or "",
            "custom_rating": None,
            "score": None,
            "source": source,
            "country_certs": {},
            "country_scores": {},
            "needs_review": True,
            "override_reason": "",
            "tags": [],
            "fix_official_rating": fix_official,
            "applied": False,
            "error": err_msg,
        }

    res = compute_effective_rating(
        media_type=media_type,
        tmdb_id=tmdb_id,
        tvdb_id=tvdb_id,
        imdb_id=imdb_id,
        name=name,
        tmdb_certs=tmdb_certs,
        genres=genres,
        fallback_cert=fallback_cert,
        official_rating=official_rating,
        overrides=ov,
    )
    applied = False
    if apply and res["rating"] is not None:
        applied = bool(
            jellyfin_client.update_item_rating(
                item_id,
                res["rating"],
                fix_official_rating=fix_official,
                add_tags=res["tags"] or None,
            )
        )
    return {
        "item_id": item_id,
        "media_type": media_type,
        "name": name or "",
        "custom_rating": res["rating"],
        "score": res["score"],
        "source": res["source"],
        "country_certs": res["country_certs"],
        "country_scores": res["country_scores"],
        "needs_review": res["needs_review"],
        "override_reason": res["override_reason"],
        "tags": res["tags"],
        "fix_official_rating": fix_official,
        "applied": applied,
        "error": tmdb_error,
    }


def cmd_audit(args: argparse.Namespace) -> int:
    if args.source == "sqlite":
        conn = _sqlite_ro(Path(args.jf_db))
        try:
            cur = conn.cursor()
            for label, typ in (("Movies", _JF_MOVIE_TYPE), ("Series", _JF_SERIES_TYPE)):
                rows = cur.execute(
                    "SELECT Name, ProductionYear, OfficialRating, CustomRating, InheritedParentalRatingValue, Path "
                    "FROM BaseItems WHERE Type = ? AND (Path LIKE '/media/movies/%' OR Path LIKE '/media/series/%') "
                    "ORDER BY Name",
                    (typ,),
                ).fetchall()
                dist = collections.Counter(r[4] for r in rows)
                unrated = [f"{r[0]} ({r[1]}) [off={r[2]!r} cust={r[3]!r}]" for r in rows if r[4] is None]
                negative = [f"{r[0]} ({r[1]}) [off={r[2]!r} score={r[4]}]" for r in rows if r[4] is not None and r[4] < 0]
                print(f"=== {label} (total={len(rows)}) ===")
                print("  Scores:", dict(sorted(dist.items(), key=lambda kv: (kv[0] is None, kv[0] if kv[0] is not None else 0))))
                print(f"  Unrated ({len(unrated)}):", unrated)
                print(f"  Negative ({len(negative)}):", negative)
            print("=== Users ===")
            for uname, score, sub in cur.execute(
                "SELECT Username, MaxParentalRatingScore, MaxParentalRatingSubScore FROM Users ORDER BY Username"
            ):
                print(f"  {uname:<20} maxScore={score} sub={sub}")
        finally:
            conn.close()
        return 0

    jf = JellyfinAdminClient()
    items = jf.list_library_items()
    for label, kind in (("Movies", "movie"), ("Series", "series")):
        sub = [x for x in items if x["media_type"] == kind]
        unrated = [
            x["name"]
            for x in sub
            if not x["custom_rating"] and _clean_cert(x["official_rating"]) in _UNRATED_TOKENS
        ]
        malformed = [
            f"{x['name']} ({x['official_rating']!r})"
            for x in sub
            if normalize_malformed_official_rating(x["official_rating"])
        ]
        dist = collections.Counter(x["custom_rating"] or f"off:{x['official_rating'] or 'NULL'}" for x in sub)
        print(f"=== {label} (total={len(sub)}) ===")
        print("  Distribution:", dict(sorted(dist.items())))
        print(f"  Missing both ratings ({len(unrated)}):", unrated)
        print(f"  Malformed official ({len(malformed)}):", malformed)
    print("=== Users ===")
    for u in sorted(jf.list_users(), key=lambda x: str(x.get("Name") or "").lower()):
        pol = u.get("Policy") or {}
        print(
            f"  {str(u.get('Name')):<20} max={pol.get('MaxParentalRating')} "
            f"blockUnrated={pol.get('BlockUnratedItems')} liveTv={pol.get('EnableLiveTvAccess')}"
        )
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    if args.apply and args.source == "sqlite":
        print("ERROR: Refusing --apply with --source sqlite; use --source api.", file=sys.stderr)
        return 2

    overrides = load_overrides(args.overrides)
    rad_map, son_map = load_arr_cert_maps(
        Path(args.radarr_db) if args.radarr_db else None,
        Path(args.sonarr_db) if args.sonarr_db else None,
    )
    tmdb = TmdbClient()
    if not tmdb.is_configured():
        if args.allow_fallback_on_error:
            print("WARNING: TMDB credentials not configured; falling back to overrides/Radarr/Sonarr/Jellyfin.", file=sys.stderr)
        else:
            print("WARNING: TMDB credentials not configured; un-overridden items will fail closed.", file=sys.stderr)

    jf = JellyfinAdminClient() if args.source == "api" or args.apply else None
    if args.source == "sqlite":
        items = load_items_sqlite(Path(args.jf_db))
    else:
        assert jf is not None
        items = jf.list_library_items()

    if args.item_id:
        items = [it for it in items if it["id"] == args.item_id]
        if not items:
            print(f"ERROR: Item ID '{args.item_id}' not found in Movies/Series.", file=sys.stderr)
            return 1

    results: list[dict[str, Any]] = []
    errors = 0
    applied_count = 0
    skipped_count = 0
    for it in items:
        pids = it["provider_ids"]
        tmdb_id = pids.get("Tmdb")
        tvdb_id = pids.get("Tvdb")
        imdb_id = pids.get("Imdb")
        if args.only_missing and not args.force:
            has_canonical = it["custom_rating"] in CANONICAL_RATINGS
            clean_official = normalize_malformed_official_rating(it["official_rating"]) is None
            ov_hit = lookup_override(
                overrides,
                media_type=it["media_type"],
                tmdb_id=tmdb_id,
                tvdb_id=tvdb_id,
                imdb_id=imdb_id,
                name=it["name"],
            )
            override_matches = ov_hit is None or str(ov_hit[1]["rating"]) == it["custom_rating"]
            if has_canonical and clean_official and override_matches:
                skipped_count += 1
                continue
        fallback_cert = (
            rad_map.get(tmdb_id or "") if it["media_type"] == "movie" else son_map.get(tvdb_id or "")
        )
        res = sync_single_item(
            jf,
            tmdb,
            item_id=it["id"],
            media_type=it["media_type"],
            tmdb_id=tmdb_id,
            tvdb_id=tvdb_id,
            imdb_id=imdb_id,
            name=it["name"],
            fallback_cert=fallback_cert,
            official_rating=it["official_rating"],
            overrides=overrides,
            apply=False,
            allow_fallback_on_error=bool(args.allow_fallback_on_error),
        )
        res["year"] = it["year"]
        res["old_official"] = it["official_rating"]
        res["old_custom"] = it["custom_rating"]
        res["old_score"] = it["score"]
        res["tmdb_id"] = tmdb_id or ""
        res["tvdb_id"] = tvdb_id or ""
        res["imdb_id"] = imdb_id or ""
        if res["error"]:
            errors += 1

        would_change = (
            res["custom_rating"] is not None
            and (
                args.force
                or it["custom_rating"] != res["custom_rating"]
                or bool(res["fix_official_rating"])
                or bool(res["tags"])
            )
        )
        if args.apply and res["custom_rating"] is not None and would_change:
            assert jf is not None
            try:
                did = jf.update_item_rating(
                    it["id"],
                    res["custom_rating"],
                    fix_official_rating=res["fix_official_rating"],
                    add_tags=res["tags"] or None,
                )
                res["applied"] = did
                if did:
                    applied_count += 1
            except Exception as exc:
                res["error"] = f"jellyfin_update: {exc}"
                errors += 1
        results.append(res)

    if args.json:
        print(
            json.dumps(
                {
                    "apply": bool(args.apply),
                    "applied_count": applied_count,
                    "skipped_count": skipped_count,
                    "items": results,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 1 if errors else 0

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"=== Cinemistou Age Rating Sync ({mode}, items={len(results)}) ===")
    grouped: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for r in results:
        grouped[r["custom_rating"] or "UNRATED"].append(r)

    for tier in (*CANONICAL_RATINGS, "UNRATED"):
        bucket = grouped.get(tier, [])
        print(f"\n--- {tier} ({len(bucket)}) ---")
        for r in bucket:
            certs_str = " ".join(f"{k}={','.join(v)}" for k, v in sorted(r["country_certs"].items())) or "-"
            flag = " [REVIEW]" if r["needs_review"] else ""
            fix_str = f" [FIX:{r['old_official']}->{r['fix_official_rating']}]" if r["fix_official_rating"] else ""
            err_str = f" [ERR:{r['error']}]" if r["error"] else ""
            id_hint = f"tmdb={r['tmdb_id']}" if r["tmdb_id"] else (f"tvdb={r['tvdb_id']}" if r["tvdb_id"] else "NO_ID")
            yr = r["year"] if r["year"] is not None else "?"
            print(
                f"  [{r['media_type'][0].upper()}] {r['name']} ({yr}) | {id_hint} | "
                f"old={r['old_official'] or '-'}(cust={r['old_custom'] or '-'}) | "
                f"src={r['source']} | certs=[{certs_str}]{fix_str}{flag}{err_str}"
            )

    review = [r for r in results if r["needs_review"]]
    unrated = [r for r in results if r["custom_rating"] is None]
    neg = [r for r in results if r["old_score"] is not None and r["old_score"] < 0]
    print(
        f"\nSummary: total={len(results)}, skipped={skipped_count}, unrated={len(unrated)}, "
        f"needs_review={len(review)}, legacy_negative={len(neg)}, "
        f"applied={applied_count}, errors={errors}"
    )
    return 1 if errors else 0


def _ensure_tier_on_user(
    jf: JellyfinAdminClient,
    user: dict[str, Any],
    folder_ids: dict[str, str],
    tier_name: str,
    *,
    is_template: bool = False,
    apply: bool = False,
) -> None:
    pol = build_tier_policy(user.get("Policy") or {}, tier_name, folder_ids)
    if is_template:
        pol["IsHidden"] = True
        pol["IsDisabled"] = False
        pol["IsAdministrator"] = False
    mode = "APPLY" if apply else "DRY-RUN"
    print(
        f"[{mode}] user={user.get('Name')} tier={tier_name} "
        f"max={pol['MaxParentalRating']} blockUnrated={len(pol['BlockUnratedItems'])} "
        f"liveTv={pol['EnableLiveTvAccess']} allFolders={pol['EnableAllFolders']} "
        f"enabledFolders={pol['EnabledFolders']} hidden={pol.get('IsHidden')} disabled={pol.get('IsDisabled')}"
    )
    if apply:
        jf.update_user_policy(str(user["Id"]), pol)


def cmd_profiles(args: argparse.Namespace) -> int:
    jf = JellyfinAdminClient()
    users = {str(u.get("Name") or "").lower(): u for u in jf.list_users()}
    folder_ids = jf.get_library_folder_ids()
    for uname, tier_name in TEMPLATE_PROFILES:
        u = users.get(uname.lower())
        created_new = False
        if u is None:
            if args.apply:
                u = jf.create_user(uname)
                created_new = True
                print(f"[APPLY] Created template user {uname} (id={u.get('Id')})")
            else:
                pol = build_tier_policy({}, tier_name, folder_ids)
                print(
                    f"[DRY-RUN] Would create hidden template user {uname} "
                    f"(tier={tier_name}, max={pol['MaxParentalRating']}, "
                    f"blockUnrated={len(pol['BlockUnratedItems'])}, "
                    f"liveTv={pol['EnableLiveTvAccess']}, folders={pol['EnabledFolders']})"
                )
                continue
        try:
            _ensure_tier_on_user(jf, u, folder_ids, tier_name, is_template=True, apply=args.apply)
        except Exception as exc:
            if created_new:
                print(
                    f"ERROR: Created template user '{uname}' (id={u.get('Id')}) but failed to apply "
                    f"policy ({exc}). Disable or delete it in Jellyfin Dashboard immediately.",
                    file=sys.stderr,
                )
            raise
    return 0


def _validate_tier_policy_dict(
    pol: dict[str, Any],
    *,
    tier_name: str,
    expected_folders: list[str],
) -> list[str]:
    spec = TIERS[tier_name]
    expected_max = spec["max_parental_rating"]
    issues: list[str] = []
    if pol.get("MaxParentalRating") != expected_max:
        issues.append(f"MaxParentalRating={pol.get('MaxParentalRating')!r} (expected {expected_max!r})")
    if bool(pol.get("IsDisabled", False)):
        issues.append("IsDisabled=True (jfa-go copies it verbatim and would disable accounts)")
    if bool(pol.get("IsAdministrator", False)):
        issues.append("IsAdministrator=True")
    if bool(pol.get("EnableLiveTvAccess", False)) != bool(spec["enable_live_tv_access"]):
        issues.append(
            f"EnableLiveTvAccess={bool(pol.get('EnableLiveTvAccess', False))} "
            f"(expected {bool(spec['enable_live_tv_access'])})"
        )
    if bool(pol.get("EnableLiveTvManagement", False)):
        issues.append("EnableLiveTvManagement=True")
    if bool(pol.get("EnableAllFolders", False)) != bool(spec["enable_all_folders"]):
        issues.append(
            f"EnableAllFolders={bool(pol.get('EnableAllFolders', False))} "
            f"(expected {bool(spec['enable_all_folders'])})"
        )
    block_items = list(pol.get("BlockUnratedItems") or [])
    if spec["enable_all_folders"]:
        if block_items:
            issues.append(f"BlockUnratedItems={block_items!r} (expected [])")
    else:
        actual_folders = {str(x).strip().lower() for x in (pol.get("EnabledFolders") or []) if str(x).strip()}
        want_folders = {f.strip().lower() for f in expected_folders if f.strip()}
        if not actual_folders or actual_folders != want_folders:
            issues.append(f"EnabledFolders={sorted(actual_folders)!r} (expected {sorted(want_folders)!r})")
        if not block_items:
            issues.append("BlockUnratedItems is empty")
        else:
            invalid_unrated = sorted(set(block_items) - VALID_UNRATED_ITEMS)
            if invalid_unrated:
                issues.append(f"invalid BlockUnratedItems={invalid_unrated}")
            missing_req = sorted(REQUIRED_BLOCK_UNRATED - set(block_items))
            if missing_req:
                issues.append(f"missing required BlockUnratedItems={missing_req}")
    return issues


def cmd_jfa_profiles(args: argparse.Namespace) -> int:
    jf = JellyfinAdminClient()
    jfa = JfaGoAdminClient()
    users = {str(u.get("Name") or "").lower(): u for u in jf.list_users()}
    folder_ids = jf.get_library_folder_ids()

    validated: list[tuple[str, str, str, str, int | None, list[str]]] = []
    for profile_name, template_user, tier_name in JFA_PROFILE_SPECS:
        spec = TIERS[tier_name]
        if spec["folder_names"]:
            missing = [fname for fname in spec["folder_names"] if fname not in folder_ids]
            if missing:
                raise RuntimeError(
                    f"Missing required Jellyfin library folders for tier '{tier_name}': {missing} "
                    f"(found: {sorted(folder_ids)})"
                )
            expected_folders = [folder_ids[fname] for fname in spec["folder_names"]]
        else:
            expected_folders = []
        u = users.get(template_user.lower())
        if u is None:
            print(
                f"ERROR: Template user '{template_user}' not found in Jellyfin. "
                "Run 'cinemistou-ratings profiles --apply' first.",
                file=sys.stderr,
            )
            return 1
        uid = str(u.get("Id") or "").strip()
        if not uid:
            print(
                f"ERROR: Template user '{template_user}' has no Id in Jellyfin.",
                file=sys.stderr,
            )
            return 1
        pol = u.get("Policy") or {}
        expected_max = spec["max_parental_rating"]
        issues = _validate_tier_policy_dict(
            pol,
            tier_name=tier_name,
            expected_folders=expected_folders,
        )
        if issues:
            print(
                f"ERROR: Template user '{template_user}' is misconfigured ({'; '.join(issues)}). "
                "Run 'cinemistou-ratings profiles --apply' first.",
                file=sys.stderr,
            )
            return 1
        validated.append((profile_name, template_user, tier_name, uid, expected_max, expected_folders))

    listing = jfa.list_profiles() or {}
    existing_profiles = listing.get("profiles") or {}
    default_profile = str(listing.get("default_profile") or "")
    mode = "APPLY" if args.apply else "DRY-RUN"
    print(
        f"[{mode}] Existing jfa-go profiles={sorted(existing_profiles)} "
        f"default={default_profile or '<none>'}"
    )

    managed_names = {p for p, _, _ in JFA_PROFILE_SPECS}
    if default_profile and default_profile not in managed_names and not args.allow_default:
        print(
            f"ERROR: Refusing to replace custom default profile '{default_profile}' "
            f"with '{JFA_DEFAULT_PROFILE}' without --allow-default.",
            file=sys.stderr,
        )
        return 2

    if not args.apply:
        for profile_name, template_user, tier_name, uid, expected_max, _ in validated:
            action = "replace" if profile_name in existing_profiles else "create"
            print(
                f"[{mode}] Would {action} jfa-go profile '{profile_name}' from {template_user} "
                f"(tier={tier_name}, id={uid}, max={expected_max}, homescreen=True)"
            )
        if default_profile == JFA_DEFAULT_PROFILE:
            print(f"[{mode}] Default jfa-go profile is already '{JFA_DEFAULT_PROFILE}'")
        else:
            print(f"[{mode}] Would set default jfa-go profile to '{JFA_DEFAULT_PROFILE}'")
        return 0

    for profile_name, template_user, tier_name, uid, expected_max, expected_folders in validated:
        action = "replace" if profile_name in existing_profiles else "create"
        print(
            f"[{mode}] Syncing jfa-go profile '{profile_name}' ({action}) from {template_user} "
            f"(tier={tier_name}, id={uid}, max={expected_max}, homescreen=True)"
        )
        jfa.create_profile(profile_name, uid, homescreen=True, jellyseerr=False)
        if profile_name == JFA_DEFAULT_PROFILE:
            jfa.set_default_profile(JFA_DEFAULT_PROFILE)

        after_profiles = (jfa.list_profiles() or {}).get("profiles") or {}
        entry = after_profiles.get(profile_name)
        expected_libs = "All" if TIERS[tier_name]["enable_all_folders"] else str(len(expected_folders))
        summary_issues: list[str] = []
        if not isinstance(entry, dict):
            summary_issues.append("missing from GET /profiles")
        else:
            if entry.get("fromUser") != template_user:
                summary_issues.append(f"fromUser={entry.get('fromUser')!r} (expected {template_user!r})")
            if bool(entry.get("admin", False)):
                summary_issues.append("admin=True")
            if str(entry.get("libraries") or "") != expected_libs:
                summary_issues.append(f"libraries={entry.get('libraries')!r} (expected {expected_libs!r})")
        if summary_issues:
            print(
                f"ERROR: Post-create summary verification failed for jfa-go profile '{profile_name}': "
                f"{'; '.join(summary_issues)}",
                file=sys.stderr,
            )
            return 1

        raw = jfa.get_raw_profile(profile_name)
        if raw is not None:
            saved_pol = raw.get("policy") or {}
            verify_issues = _validate_tier_policy_dict(
                saved_pol,
                tier_name=tier_name,
                expected_folders=expected_folders,
            )
            if verify_issues:
                print(
                    f"ERROR: Post-create verification failed for jfa-go profile '{profile_name}': "
                    f"{'; '.join(verify_issues)}",
                    file=sys.stderr,
                )
                return 1
            print(
                f"[APPLY] Verified jfa-go profile '{profile_name}' (raw policy): "
                f"max={saved_pol.get('MaxParentalRating')} disabled=False "
                f"liveTv={bool(saved_pol.get('EnableLiveTvAccess', False))} "
                f"allFolders={bool(saved_pol.get('EnableAllFolders', False))} "
                f"folders={sorted(expected_folders)} blockUnrated={len(saved_pol.get('BlockUnratedItems') or [])}"
            )
        else:
            print(
                f"[APPLY] Verified jfa-go profile '{profile_name}' "
                f"(summary: fromUser={template_user}, admin=False, libraries={entry.get('libraries')}; "
                "/profiles/raw unavailable on this jfa-go version)"
            )

    final_listing = jfa.list_profiles() or {}
    final_default = str(final_listing.get("default_profile") or "")
    final_profiles = final_listing.get("profiles") or {}
    missing_profiles = sorted(managed_names - set(final_profiles))
    if final_default != JFA_DEFAULT_PROFILE or missing_profiles:
        print(
            f"ERROR: Final jfa-go profile check failed: default={final_default!r} "
            f"(expected {JFA_DEFAULT_PROFILE!r}), missing={missing_profiles}",
            file=sys.stderr,
        )
        return 1
    print(
        f"[APPLY] Verified jfa-go default profile='{final_default}' "
        f"and profiles={sorted(managed_names)}"
    )
    return 0


def cmd_set_user(args: argparse.Namespace) -> int:
    jf = JellyfinAdminClient()
    users = {str(u.get("Name") or "").lower(): u for u in jf.list_users()}
    u = users.get(args.username.lower())
    if u is None:
        print(f"ERROR: Jellyfin user '{args.username}' not found.", file=sys.stderr)
        return 1
    if (u.get("Policy") or {}).get("IsAdministrator") and not args.allow_admin:
        print(
            f"ERROR: Refusing to modify administrator user '{args.username}' without --allow-admin.",
            file=sys.stderr,
        )
        return 2
    folder_ids = jf.get_library_folder_ids()
    _ensure_tier_on_user(jf, u, folder_ids, args.tier, is_template=False, apply=args.apply)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cinemistou-ratings")
    sub = p.add_subparsers(dest="cmd", required=True)

    pa = sub.add_parser("audit", help="Read-only audit of ratings and user parental policies.")
    pa.add_argument("--source", choices=("api", "sqlite"), default="api")
    pa.add_argument("--jf-db", default=str(DEFAULT_JF_DB))
    pa.set_defaults(func=cmd_audit)

    ps = sub.add_parser("sync", help="Compute and optionally apply CustomRating across Movies/Series.")
    ps.add_argument("--source", choices=("api", "sqlite"), default="api")
    ps.add_argument("--jf-db", default=str(DEFAULT_JF_DB))
    ps.add_argument("--radarr-db", default=str(DEFAULT_RADARR_DB))
    ps.add_argument("--sonarr-db", default=str(DEFAULT_SONARR_DB))
    ps.add_argument("--overrides", default=None)
    ps.add_argument("--item-id", default=None)
    ps.add_argument("--force", action="store_true")
    ps.add_argument("--only-missing", action="store_true", help="Skip items that already have a canonical CustomRating, clean OfficialRating, and matching override.")
    ps.add_argument("--allow-fallback-on-error", action="store_true")
    ps.add_argument("--apply", action="store_true")
    ps.add_argument("--json", action="store_true")
    ps.set_defaults(func=cmd_sync)

    pp = sub.add_parser("profiles", help="Create/update hidden template users for jfa-go import.")
    pp.add_argument("--apply", action="store_true")
    pp.set_defaults(func=cmd_profiles)

    pj = sub.add_parser("jfa-profiles", help="Create/update jfa-go profiles from Jellyfin template users.")
    pj.add_argument("--apply", action="store_true")
    pj.add_argument("--allow-default", action="store_true")
    pj.set_defaults(func=cmd_jfa_profiles)

    pu = sub.add_parser("set-user", help="Apply an age tier preset to an existing Jellyfin user.")
    pu.add_argument("username")
    pu.add_argument("tier", choices=tuple(TIERS))
    pu.add_argument("--allow-admin", action="store_true")
    pu.add_argument("--apply", action="store_true")
    pu.set_defaults(func=cmd_set_user)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
