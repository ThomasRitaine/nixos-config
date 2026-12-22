#!/usr/bin/env python3
"""Service clients (Docker IP resolver, Prowlarr, Radarr, Sonarr, Jellyfin, qBittorrent, ntfy)."""

from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import os
import re
import smtplib
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.message import EmailMessage
from pathlib import Path
from typing import Any

APPS_BASE = Path("/home/app-manager/applications/cinemistou")
BOT_QBT_CATEGORY = "cinemistou-bot"
BOT_QBT_SAVEPATH = "/downloads/completed/cinemistou-bot"


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, sock_path: str, timeout: float = 5.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._sock_path = sock_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._sock_path)
        self.sock = sock


class DockerResolver:
    """Resolve Docker container IPs over /var/run/docker.sock without hardcoding IPs."""

    def __init__(self, sock_path: str = "/var/run/docker.sock", ttl_sec: int = 60) -> None:
        self.sock_path = sock_path
        self.ttl_sec = ttl_sec
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[str, float]] = {}

    def invalidate(self, container: str) -> None:
        with self._lock:
            self._cache.pop(container, None)

    def get_ip(
        self,
        container: str,
        preferred_networks: tuple[str, ...] = ("cinemistou_default", "traefik"),
    ) -> str:
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(container)
            if cached and cached[1] > now:
                return cached[0]

        conn = _UnixHTTPConnection(self.sock_path, timeout=5.0)
        try:
            conn.request("GET", f"/containers/{urllib.parse.quote(container)}/json")
            resp = conn.getresponse()
            body = resp.read()
            if resp.status != 200:
                raise RuntimeError(f"Docker inspect {container} returned HTTP {resp.status}")
            info = json.loads(body.decode("utf-8"))
        finally:
            conn.close()

        networks = (info.get("NetworkSettings") or {}).get("Networks") or {}
        ip = ""
        for net_name in preferred_networks:
            candidate = (networks.get(net_name) or {}).get("IPAddress") or ""
            if candidate:
                ip = candidate
                break
        if not ip:
            for net in networks.values():
                candidate = (net or {}).get("IPAddress") or ""
                if candidate:
                    ip = candidate
                    break
        if not ip:
            raise RuntimeError(f"No IPv4 address found for container '{container}'")

        with self._lock:
            self._cache[container] = (ip, now + self.ttl_sec)
        return ip


def _read_xml_apikey(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        root = ET.parse(path).getroot()
        el = root.find("ApiKey")
        return (el.text or "").strip() if el is not None else ""
    except (OSError, ET.ParseError):
        return ""


def _read_bazarr_apikey(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        in_auth = False
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if not line.startswith((" ", "\t")):
                in_auth = line.strip() == "auth:"
                continue
            if in_auth:
                m = re.match(r"^\s+apikey:\s*['\"]?([^'\"#\s]+)['\"]?", line)
                if m:
                    return m.group(1).strip()
    except OSError:
        return ""
    return ""


def _parse_jfa_ini(path: Path) -> dict[str, dict[str, str]]:
    """Parse go-ini config.ini safely without '%' interpolation; strip matching quotes/backticks."""
    sections: dict[str, dict[str, str]] = {}
    if not path.is_file():
        return sections
    current = ""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return sections
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip().lower()
            sections.setdefault(current, {})
            continue
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip().lower()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("`", '"', "'"):
            val = val[1:-1]
        sections.setdefault(current, {})[key] = val
    return sections


class SecretLoader:
    """Load local Arr/Prowlarr/Bazarr/Jellyfin/ntfy keys from env or config files."""

    def __init__(self, base_dir: Path = APPS_BASE) -> None:
        self.base_dir = base_dir

    def radarr_key(self) -> str:
        return os.environ.get("RADARR_API_KEY") or _read_xml_apikey(
            self.base_dir / "radarr" / "config.xml"
        )

    def sonarr_key(self) -> str:
        return os.environ.get("SONARR_API_KEY") or _read_xml_apikey(
            self.base_dir / "sonarr" / "config.xml"
        )

    def prowlarr_key(self) -> str:
        return os.environ.get("PROWLARR_API_KEY") or _read_xml_apikey(
            self.base_dir / "prowlarr" / "config.xml"
        )

    def bazarr_key(self) -> str:
        return os.environ.get("BAZARR_API_KEY") or _read_bazarr_apikey(
            self.base_dir / "bazarr" / "config" / "config" / "config.yaml"
        )

    def jellyfin_key(self) -> str:
        return os.environ.get("JELLYFIN_API_KEY", "").strip()

    def tmdb_key(self) -> str:
        return os.environ.get("TMDB_API_KEY", "").strip()

    def tmdb_token(self) -> str:
        return os.environ.get("TMDB_READ_ACCESS_TOKEN", "").strip()

    def ntfy_token(self) -> str:
        return os.environ.get("NTFY_TOKEN", "").strip()

    def ntfy_topic(self) -> str:
        return os.environ.get("NTFY_TOPIC", "cinemistou-support").strip() or "cinemistou-support"

    def bot_public_base_url(self) -> str:
        return os.environ.get("BOT_PUBLIC_BASE_URL", "https://bot.cinemistou.com").rstrip("/")

    def cinemistou_public_url(self) -> str:
        return os.environ.get("CINEMISTOU_PUBLIC_URL", "https://cinemistou.com").strip().rstrip("/") or "https://cinemistou.com"

    def jfa_go_config(self) -> dict[str, dict[str, str]]:
        override = os.environ.get("JFA_GO_CONFIG_PATH", "").strip()
        path = Path(override) if override else (self.base_dir / "jfa-go" / "config.ini")
        return _parse_jfa_ini(path)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        return None


_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _check_global_ip(ip_str: str, label: str) -> None:
    ip = ipaddress.ip_address(ip_str)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if not ip.is_global or (isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET):
        raise ValueError(f"Blocked non-global torrent URL IP: {label} ({ip})")


def _validate_torrent_url(url: str, *, allowed_internal_endpoint: tuple[str, int] | None = None) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Blocked torrent URL scheme: {parsed.scheme or 'none'}")
    host = (parsed.hostname or "").rstrip(".").lower()
    if not host:
        raise ValueError("Torrent URL is missing hostname")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if allowed_internal_endpoint is not None and (host, port) == (
        allowed_internal_endpoint[0].lower(),
        allowed_internal_endpoint[1],
    ):
        return
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError(f"Blocked internal torrent URL host: {host}")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ValueError(f"Cannot resolve torrent URL host: {host}") from exc
        if not infos:
            raise ValueError(f"Cannot resolve torrent URL host: {host}")
        for info in infos:
            addr = info[4][0].split("%", 1)[0]
            _check_global_ip(addr, host)
        return
    _check_global_ip(host, host)


def _build_http_no_redirect_opener() -> urllib.request.OpenerDirector:
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.UnknownHandler(),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        _NoRedirectHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: Any = None,
    timeout: float = 30.0,
) -> Any:
    data = None
    hdrs = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if not raw:
            return None
        return json.loads(raw.decode("utf-8"))


class ProwlarrClient:
    def __init__(
        self,
        resolver: DockerResolver,
        secrets: SecretLoader,
        *,
        container: str = "prowlarr",
        port: int = 9696,
        cache_ttl: int = 900,
    ) -> None:
        self.resolver = resolver
        self.secrets = secrets
        self.container = container
        self.port = port
        self.cache_ttl = cache_ttl
        self._lock = threading.Lock()
        self._indexers: dict[int, dict[str, Any]] = {}
        self._cache_expiry = 0.0

    def _base_url(self) -> str:
        return f"http://{self.resolver.get_ip(self.container)}:{self.port}"

    def _headers(self) -> dict[str, str]:
        key = self.secrets.prowlarr_key()
        if not key:
            raise RuntimeError("Missing Prowlarr API key")
        return {"X-Api-Key": key}

    def get_indexers(self, *, force_refresh: bool = False) -> dict[int, dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            if not force_refresh and self._indexers and now < self._cache_expiry:
                return dict(self._indexers)

        try:
            raw = _http_json(f"{self._base_url()}/api/v1/indexer", headers=self._headers(), timeout=15.0)
        except Exception:
            self.resolver.invalidate(self.container)
            raise

        mapping: dict[int, dict[str, Any]] = {}
        for item in raw or []:
            idx_id = int(item.get("id") or 0)
            lang = str(item.get("language") or "")
            privacy = str(item.get("privacy") or "public")
            mapping[idx_id] = {
                "id": idx_id,
                "name": str(item.get("name") or ""),
                "enable": bool(item.get("enable")),
                "protocol": str(item.get("protocol") or ""),
                "language": lang,
                "privacy": privacy,
                "definition_name": str(item.get("definitionName") or ""),
                "is_french": lang.lower() == "fr-fr",
                "is_private": privacy in ("private", "semiPrivate"),
            }

        with self._lock:
            self._indexers = mapping
            self._cache_expiry = now + self.cache_ttl
        return dict(mapping)

    def fetch_torrent_or_magnet(self, download_url: str, timeout: float = 30.0) -> tuple[bytes | None, str | None]:
        """Follow Prowlarr proxy download URL; returns (torrent_bytes, magnet_url)."""
        if download_url.startswith("magnet:"):
            return None, download_url

        parsed = urllib.parse.urlparse(download_url)
        target = download_url
        allowed_endpoint: tuple[str, int] | None = None
        if parsed.hostname in ("prowlarr", "127.0.0.1", "localhost"):
            ip = self.resolver.get_ip(self.container)
            target_port = parsed.port or self.port
            allowed_endpoint = (ip, target_port)
            netloc = f"{ip}:{target_port}"
            target = urllib.parse.urlunparse(parsed._replace(netloc=netloc))

        _validate_torrent_url(target, allowed_internal_endpoint=allowed_endpoint)
        opener = _build_http_no_redirect_opener()
        req = urllib.request.Request(target, headers={"User-Agent": "cinemistou-reqd/1.0"})
        for _ in range(5):
            try:
                with opener.open(req, timeout=timeout) as resp:
                    return resp.read(), None
            except urllib.error.HTTPError as exc:
                try:
                    if exc.code in (301, 302, 303, 307, 308):
                        loc = exc.headers.get("Location") or ""
                        if loc.startswith("magnet:"):
                            return None, loc
                        if not loc:
                            raise
                        target = urllib.parse.urljoin(target, loc)
                        _validate_torrent_url(target, allowed_internal_endpoint=allowed_endpoint)
                        req = urllib.request.Request(target, headers={"User-Agent": "cinemistou-reqd/1.0"})
                        continue
                    raise
                finally:
                    exc.close()
            except Exception:
                self.resolver.invalidate(self.container)
                raise
        raise RuntimeError("Too many redirects fetching torrent from Prowlarr")


class RadarrClient:
    def __init__(self, resolver: DockerResolver, secrets: SecretLoader, container: str = "radarr", port: int = 7878) -> None:
        self.resolver = resolver
        self.secrets = secrets
        self.container = container
        self.port = port

    def _base_url(self) -> str:
        return f"http://{self.resolver.get_ip(self.container)}:{self.port}"

    def _headers(self) -> dict[str, str]:
        key = self.secrets.radarr_key()
        if not key:
            raise RuntimeError("Missing Radarr API key")
        return {"X-Api-Key": key}

    def _request(
        self,
        path: str,
        *,
        method: str = "GET",
        payload: Any = None,
        timeout: float = 20.0,
    ) -> Any:
        try:
            return _http_json(
                f"{self._base_url()}{path}",
                method=method,
                headers=self._headers(),
                payload=payload,
                timeout=timeout,
            )
        except Exception:
            self.resolver.invalidate(self.container)
            raise

    def lookup(self, term: str) -> list[dict[str, Any]]:
        q = urllib.parse.urlencode({"term": term})
        return self._request(f"/api/v3/movie/lookup?{q}", timeout=20.0) or []

    def get_movie_by_tmdb(self, tmdb_id: int) -> dict[str, Any] | None:
        items = self._request(f"/api/v3/movie?tmdbId={tmdb_id}", timeout=15.0) or []
        return items[0] if items else None

    def get_movie(self, movie_id: int) -> dict[str, Any]:
        return self._request(f"/api/v3/movie/{movie_id}", timeout=15.0)

    def add_unmonitored(
        self,
        lookup_item: dict[str, Any],
        *,
        root_folder: str = "/media/movies",
        quality_profile_id: int = 4,
    ) -> dict[str, Any]:
        payload = dict(lookup_item)
        payload["monitored"] = False
        payload["rootFolderPath"] = root_folder
        payload["qualityProfileId"] = quality_profile_id
        payload["minimumAvailability"] = "released"
        payload["addOptions"] = {"searchForMovie": False}
        return self._request("/api/v3/movie", method="POST", payload=payload, timeout=20.0)

    def get_releases(self, movie_id: int) -> list[dict[str, Any]]:
        return self._request(f"/api/v3/release?movieId={movie_id}", timeout=90.0) or []

    def delete_movie(self, movie_id: int, *, delete_files: bool = False) -> None:
        q = urllib.parse.urlencode({"deleteFiles": str(delete_files).lower()})
        self._request(f"/api/v3/movie/{movie_id}?{q}", method="DELETE", timeout=15.0)

    def rescan_movie(self, movie_id: int) -> Any:
        return self._request(
            "/api/v3/command",
            method="POST",
            payload={"name": "RescanMovie", "movieId": movie_id},
            timeout=15.0,
        )

    def wait_command(self, cmd_id: int, timeout_sec: float = 60.0) -> bool:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            try:
                cmd = self._request(f"/api/v3/command/{int(cmd_id)}", timeout=10.0) or {}
                status = str(cmd.get("status") or "").lower()
                if status == "completed":
                    return True
                if status in ("failed", "aborted", "cancelled", "orphaned"):
                    return False
            except Exception:
                return False
            time.sleep(2.0)
        return False


class SonarrClient:
    def __init__(self, resolver: DockerResolver, secrets: SecretLoader, container: str = "sonarr", port: int = 8989) -> None:
        self.resolver = resolver
        self.secrets = secrets
        self.container = container
        self.port = port

    def _base_url(self) -> str:
        return f"http://{self.resolver.get_ip(self.container)}:{self.port}"

    def _headers(self) -> dict[str, str]:
        key = self.secrets.sonarr_key()
        if not key:
            raise RuntimeError("Missing Sonarr API key")
        return {"X-Api-Key": key}

    def _request(
        self,
        path: str,
        *,
        method: str = "GET",
        payload: Any = None,
        timeout: float = 20.0,
    ) -> Any:
        try:
            return _http_json(
                f"{self._base_url()}{path}",
                method=method,
                headers=self._headers(),
                payload=payload,
                timeout=timeout,
            )
        except Exception:
            self.resolver.invalidate(self.container)
            raise

    def lookup(self, term: str) -> list[dict[str, Any]]:
        q = urllib.parse.urlencode({"term": term})
        return self._request(f"/api/v3/series/lookup?{q}", timeout=20.0) or []

    def get_series_by_tvdb(self, tvdb_id: int) -> dict[str, Any] | None:
        items = self._request(f"/api/v3/series?tvdbId={tvdb_id}", timeout=15.0) or []
        return items[0] if items else None

    def get_series(self, series_id: int) -> dict[str, Any]:
        return self._request(f"/api/v3/series/{series_id}", timeout=15.0)

    def get_episode_files(self, series_id: int) -> list[dict[str, Any]]:
        return self._request(f"/api/v3/episodefile?seriesId={int(series_id)}", timeout=15.0) or []

    def get_episodes(
        self,
        series_id: int,
        *,
        season_number: int | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"seriesId": int(series_id)}
        if season_number is not None:
            params["seasonNumber"] = int(season_number)
        q = urllib.parse.urlencode(params)
        return self._request(f"/api/v3/episode?{q}", timeout=15.0) or []

    def get_naming_config(self) -> dict[str, Any]:
        return self._request("/api/v3/config/naming", timeout=10.0) or {}

    def add_unmonitored(
        self,
        lookup_item: dict[str, Any],
        *,
        root_folder: str = "/media/series",
        quality_profile_id: int = 8,
    ) -> dict[str, Any]:
        payload = dict(lookup_item)
        payload["monitored"] = False
        payload["rootFolderPath"] = root_folder
        payload["qualityProfileId"] = quality_profile_id
        payload["addOptions"] = {
            "monitor": "none",
            "searchForMissingEpisodes": False,
            "searchForCutoffUnmetEpisodes": False,
        }
        return self._request("/api/v3/series", method="POST", payload=payload, timeout=20.0)

    def get_releases(
        self,
        series_id: int,
        *,
        season_number: int | None = None,
        episode_id: int | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if episode_id is not None:
            params["episodeId"] = episode_id
        else:
            if season_number is None:
                raise ValueError(
                    "Sonarr /api/v3/release requires season_number when episode_id is omitted"
                )
            params["seriesId"] = series_id
            params["seasonNumber"] = season_number
        q = urllib.parse.urlencode(params)
        return self._request(f"/api/v3/release?{q}", timeout=150.0) or []

    def delete_series(self, series_id: int, *, delete_files: bool = False) -> None:
        q = urllib.parse.urlencode({"deleteFiles": str(delete_files).lower()})
        self._request(f"/api/v3/series/{series_id}?{q}", method="DELETE", timeout=15.0)

    def rescan_series(self, series_id: int) -> Any:
        return self._request(
            "/api/v3/command",
            method="POST",
            payload={"name": "RescanSeries", "seriesId": series_id},
            timeout=15.0,
        )

    def wait_command(self, cmd_id: int, timeout_sec: float = 60.0) -> bool:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            try:
                cmd = self._request(f"/api/v3/command/{int(cmd_id)}", timeout=10.0) or {}
                status = str(cmd.get("status") or "").lower()
                if status == "completed":
                    return True
                if status in ("failed", "aborted", "cancelled", "orphaned"):
                    return False
            except Exception:
                return False
            time.sleep(2.0)
        return False


class JellyfinClient:
    """Jellyfin API client supporting JELLYFIN_API_KEY or jfa-go admin credentials."""

    def __init__(
        self,
        resolver: DockerResolver,
        secrets: SecretLoader,
        *,
        container: str = "jellyfin",
        port: int = 8096,
        device_id: str = "cinemistou-reqd",
        cache_ttl: int = 60,
        channels_ttl: int = 120,
        guide_info_ttl: int = 600,
        server_id_ttl: int = 3600,
    ) -> None:
        self.resolver = resolver
        self.secrets = secrets
        self.container = container
        self.port = port
        self.device_id = str(device_id or "cinemistou-reqd").strip() or "cinemistou-reqd"
        self.cache_ttl = cache_ttl
        self.channels_ttl = channels_ttl
        self.guide_info_ttl = guide_info_ttl
        self.server_id_ttl = server_id_ttl
        self._lock = threading.Lock()
        self._auth_lock = threading.Lock()
        self._auth_token = ""
        self._items_cache: list[dict[str, Any]] = []
        self._cache_expiry = 0.0
        self._channels_cache: list[dict[str, Any]] = []
        self._channels_expiry = 0.0
        self._guide_info_cache: dict[str, Any] = {}
        self._guide_info_expiry = 0.0
        self._server_id = ""
        self._server_id_expiry = 0.0
        self._admin_user_id = ""

    def _client_auth_header(self) -> str:
        safe_dev_id = re.sub(r"[^A-Za-z0-9._-]+", "", self.device_id) or "cinemistou-reqd"
        return (
            'MediaBrowser Client="CinemistouBot", Device="vps-8karm", '
            f'DeviceId="{safe_dev_id}", Version="1.0.0"'
        )

    def _password_creds(self) -> tuple[str, str]:
        try:
            ini = self.secrets.jfa_go_config()
            jf = ini.get("jellyfin") or {}
            user = str(jf.get("username") or "").strip()
            pw = str(jf.get("password") or "")
            return user, pw
        except Exception:
            return "", ""

    def is_configured(self) -> bool:
        if self.secrets.jellyfin_key():
            return True
        user, pw = self._password_creds()
        return bool(user and pw)

    def _base_url(self) -> str:
        return f"http://{self.resolver.get_ip(self.container, ('traefik',))}:{self.port}"

    def _auth_headers(self, token: str) -> dict[str, str]:
        return {
            "Authorization": f'{self._client_auth_header()}, Token="{token}"',
        }

    def _login(self) -> str:
        user, pw = self._password_creds()
        if not user or not pw:
            raise RuntimeError("Jellyfin credentials are not configured")
        try:
            resp = _http_json(
                f"{self._base_url()}/Users/AuthenticateByName",
                method="POST",
                headers={"Authorization": self._client_auth_header()},
                payload={"Username": user, "Pw": pw},
                timeout=15.0,
            ) or {}
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
            self.resolver.invalidate(self.container)
            raise
        token = str(resp.get("AccessToken") or "").strip()
        if not token:
            raise RuntimeError("Jellyfin authentication response missing AccessToken")
        return token

    def _get_token(self, *, failed_token: str | None = None) -> tuple[str, bool]:
        api_key = self.secrets.jellyfin_key()
        if api_key:
            return api_key, False
        with self._auth_lock:
            if not self._auth_token or (failed_token is not None and self._auth_token == failed_token):
                self._auth_token = self._login()
            return self._auth_token, True

    def _request(
        self,
        path: str,
        *,
        method: str = "GET",
        payload: Any = None,
        timeout: float = 20.0,
    ) -> Any:
        token, using_pw = self._get_token()
        for attempt in range(2):
            try:
                return _http_json(
                    f"{self._base_url()}{path}",
                    method=method,
                    headers=self._auth_headers(token),
                    payload=payload,
                    timeout=timeout,
                )
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and using_pw and attempt == 0:
                    token, using_pw = self._get_token(failed_token=token)
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
                self.resolver.invalidate(self.container)
                raise
        raise RuntimeError("Jellyfin authentication retry exhausted")

    def get_server_id(self, *, force_refresh: bool = False) -> str:
        with self._lock:
            if not force_refresh and time.monotonic() < self._server_id_expiry:
                return self._server_id
            try:
                info = _http_json(f"{self._base_url()}/System/Info/Public", timeout=10.0) or {}
                sid = str(info.get("Id") or "").strip() if isinstance(info, dict) else ""
                if sid:
                    self._server_id = sid
                self._server_id_expiry = time.monotonic() + (self.server_id_ttl if sid else 60)
                return self._server_id
            except (urllib.error.HTTPError, RuntimeError, ValueError, UnicodeDecodeError):
                self._server_id_expiry = time.monotonic() + 60
                return self._server_id
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
                self.resolver.invalidate(self.container)
                self._server_id_expiry = time.monotonic() + 60
                return self._server_id

    def item_url(self, item_id: str | None) -> str:
        raw_id = str(item_id or "").strip()
        if not raw_id:
            return ""
        base = self.secrets.cinemistou_public_url()
        qid = urllib.parse.quote(raw_id, safe="")
        sid = self.get_server_id()
        if sid:
            return f"{base}/web/#/details?id={qid}&serverId={urllib.parse.quote(sid, safe='')}"
        return f"{base}/web/#/details?id={qid}"

    def live_tv_guide_url(self) -> str:
        base = self.secrets.cinemistou_public_url()
        sid = self.get_server_id()
        if sid:
            return f"{base}/web/#/livetv?tab=1&serverId={urllib.parse.quote(sid, safe='')}"
        return f"{base}/web/#/livetv?tab=1"

    def live_tv_channels_url(self) -> str:
        base = self.secrets.cinemistou_public_url()
        sid = self.get_server_id()
        if sid:
            return f"{base}/web/#/livetv?tab=2&serverId={urllib.parse.quote(sid, safe='')}"
        return f"{base}/web/#/livetv?tab=2"

    @staticmethod
    def _extract_item_paths(item: dict[str, Any]) -> list[str]:
        paths: set[str] = set()
        top_path = str(item.get("Path") or "").strip()
        if top_path:
            paths.add(top_path)
        for ms in item.get("MediaSources") or []:
            ms_path = str(ms.get("Path") or "").strip()
            if ms_path:
                paths.add(ms_path)
        return sorted(paths)

    @staticmethod
    def _matches_expected_paths(paths: list[str], expected_filenames: set[str] | None) -> bool:
        if not expected_filenames:
            return True
        return any(os.path.basename(p) in expected_filenames for p in paths if p)

    def find_by_provider_id(
        self,
        media_type: str,
        provider: str,
        ext_id: str,
        *,
        force_refresh: bool = False,
        include_episode_streams: bool = True,
    ) -> dict[str, Any] | None:
        if not self.is_configured():
            return None
        with self._lock:
            if force_refresh or not self._items_cache or time.monotonic() >= self._cache_expiry:
                raw = self._request(
                    "/Items?IncludeItemTypes=Movie,Series&Recursive=true&Fields=ProviderIds,MediaSources,Path",
                    timeout=30.0,
                ) or {}
                self._items_cache = list(raw.get("Items") or [])
                self._cache_expiry = time.monotonic() + self.cache_ttl
            items = list(self._items_cache)

        want_type = "Movie" if media_type == "movie" else "Series"
        want_id = str(ext_id)
        for item in items:
            if item.get("Type") != want_type:
                continue
            pids = item.get("ProviderIds") or {}
            if str(pids.get(provider) or "") == want_id:
                audio_langs: set[str] = set()
                sub_langs: set[str] = set()
                for ms in item.get("MediaSources") or []:
                    for st in ms.get("MediaStreams") or []:
                        lang = str(st.get("Language") or "").strip().lower()
                        if not lang:
                            continue
                        if st.get("Type") == "Audio":
                            audio_langs.add(lang)
                        elif st.get("Type") == "Subtitle":
                            sub_langs.add(lang)
                if include_episode_streams and media_type == "series" and not audio_langs and item.get("Id"):
                    try:
                        ep_raw = self._request(
                            f"/Items?ParentId={urllib.parse.quote(str(item['Id']))}&IncludeItemTypes=Episode&Recursive=true&Fields=MediaSources&Limit=5",
                            timeout=20.0,
                        ) or {}
                        for ep in ep_raw.get("Items") or []:
                            for ms in ep.get("MediaSources") or []:
                                for st in ms.get("MediaStreams") or []:
                                    lang = str(st.get("Language") or "").strip().lower()
                                    if not lang:
                                        continue
                                    if st.get("Type") == "Audio":
                                        audio_langs.add(lang)
                                    elif st.get("Type") == "Subtitle":
                                        sub_langs.add(lang)
                    except Exception:
                        pass
                return {
                    "id": item.get("Id"),
                    "name": item.get("Name"),
                    "cinemistou_url": self.item_url(item.get("Id")),
                    "audio_languages": sorted(audio_langs),
                    "subtitle_languages": sorted(sub_langs),
                    "paths": self._extract_item_paths(item),
                }
        return None

    def find_requested_item(
        self,
        media_type: str,
        external_id: int | str,
        *,
        season_number: int | None = None,
        episode_number: int | None = None,
        expected_filenames: set[str] | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any] | None:
        if not self.is_configured():
            return None
        kind = str(media_type or "").lower()
        provider = "Tmdb" if kind == "movie" else "Tvdb"
        hit = self.find_by_provider_id(
            kind,
            provider,
            str(external_id),
            force_refresh=force_refresh,
            include_episode_streams=False,
        )
        if not hit or not hit.get("id"):
            return None

        if kind == "movie":
            if not self._matches_expected_paths(hit.get("paths") or [], expected_filenames):
                return None
            return {**hit, "item_type": "Movie"}

        series_id = str(hit["id"])
        if season_number is not None and episode_number is not None:
            want_season = int(season_number)
            want_episode = int(episode_number)
            q = urllib.parse.urlencode(
                {
                    "ParentId": series_id,
                    "IncludeItemTypes": "Episode",
                    "Recursive": "true",
                    "ParentIndexNumber": want_season,
                    "IndexNumber": want_episode,
                    "ExcludeLocationTypes": "Virtual",
                    "IsMissing": "false",
                    "Fields": "Path,MediaSources",
                }
            )
            ep_raw = self._request(f"/Items?{q}", timeout=20.0) or {}
            for ep in ep_raw.get("Items") or []:
                if ep.get("LocationType") == "Virtual" or ep.get("IsMissing"):
                    continue
                if ep.get("ParentIndexNumber") != want_season or ep.get("IndexNumber") != want_episode:
                    continue
                if not self._matches_expected_paths(self._extract_item_paths(ep), expected_filenames):
                    continue
                ep_id = str(ep.get("Id") or "").strip()
                if not ep_id:
                    continue
                return {
                    "id": ep_id,
                    "name": ep.get("Name"),
                    "cinemistou_url": self.item_url(ep_id),
                    "item_type": "Episode",
                }
            return None

        if season_number is not None:
            want_season = int(season_number)
            q_eps = urllib.parse.urlencode(
                {
                    "ParentId": series_id,
                    "IncludeItemTypes": "Episode",
                    "Recursive": "true",
                    "ParentIndexNumber": want_season,
                    "ExcludeLocationTypes": "Virtual",
                    "IsMissing": "false",
                    "Fields": "Path,MediaSources",
                }
            )
            ep_raw = self._request(f"/Items?{q_eps}", timeout=20.0) or {}
            matched_ep = any(
                ep.get("LocationType") != "Virtual"
                and not ep.get("IsMissing")
                and ep.get("ParentIndexNumber") == want_season
                and self._matches_expected_paths(self._extract_item_paths(ep), expected_filenames)
                for ep in (ep_raw.get("Items") or [])
            )
            if not matched_ep:
                return None

            q_season = urllib.parse.urlencode(
                {
                    "ParentId": series_id,
                    "IncludeItemTypes": "Season",
                    "IndexNumber": want_season,
                    "ExcludeLocationTypes": "Virtual",
                }
            )
            s_raw = self._request(f"/Items?{q_season}", timeout=20.0) or {}
            for s_item in s_raw.get("Items") or []:
                if s_item.get("LocationType") == "Virtual":
                    continue
                if s_item.get("IndexNumber") != want_season:
                    continue
                season_id = str(s_item.get("Id") or "").strip()
                if season_id:
                    return {
                        "id": season_id,
                        "name": s_item.get("Name"),
                        "cinemistou_url": self.item_url(season_id),
                        "item_type": "Season",
                    }
            return {**hit, "item_type": "Series"}

        ep_params: dict[str, Any] = {
            "ParentId": series_id,
            "IncludeItemTypes": "Episode",
            "Recursive": "true",
            "ExcludeLocationTypes": "Virtual",
            "IsMissing": "false",
            "Fields": "Path,MediaSources",
        }
        if not expected_filenames:
            ep_params["Limit"] = 1
        ep_raw = self._request(f"/Items?{urllib.parse.urlencode(ep_params)}", timeout=20.0) or {}
        matched_any = any(
            ep.get("LocationType") != "Virtual"
            and not ep.get("IsMissing")
            and self._matches_expected_paths(self._extract_item_paths(ep), expected_filenames)
            for ep in (ep_raw.get("Items") or [])
        )
        if not matched_any:
            return None
        return {**hit, "item_type": "Series"}

    def get_live_tv_guide_info(self, *, force_refresh: bool = False) -> dict[str, Any]:
        if not self.is_configured():
            raise RuntimeError("Jellyfin is not configured")
        with self._lock:
            if force_refresh or time.monotonic() >= self._guide_info_expiry:
                data = self._request("/LiveTv/GuideInfo", timeout=15.0) or {}
                self._guide_info_cache = dict(data) if isinstance(data, dict) else {}
                self._guide_info_expiry = time.monotonic() + self.guide_info_ttl
            return dict(self._guide_info_cache)

    def get_live_tv_channels(self, *, force_refresh: bool = False) -> list[dict[str, Any]]:
        if not self.is_configured():
            raise RuntimeError("Jellyfin is not configured")
        with self._lock:
            if force_refresh or time.monotonic() >= self._channels_expiry:
                raw = self._request(
                    "/LiveTv/Channels?AddCurrentProgram=true&EnableImages=false&EnableUserData=false&Fields=ChannelInfo",
                    timeout=20.0,
                ) or {}
                self._channels_cache = list(raw.get("Items") or [])
                self._channels_expiry = time.monotonic() + self.channels_ttl
            return list(self._channels_cache)

    def get_live_tv_programs(
        self,
        *,
        channel_ids: list[str] | None = None,
        min_end_date: str | None = None,
        max_start_date: str | None = None,
        is_airing: bool | None = None,
        is_sports: bool | None = None,
        is_movie: bool | None = None,
        is_series: bool | None = None,
        is_news: bool | None = None,
        is_kids: bool | None = None,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        if not self.is_configured():
            raise RuntimeError("Jellyfin is not configured")
        dto: dict[str, Any] = {
            "EnableImages": False,
            "EnableUserData": False,
            "EnableTotalRecordCount": False,
            "Fields": ["Overview", "ChannelInfo", "Genres", "Tags"],
            "SortBy": ["StartDate"],
            "SortOrder": ["Ascending"],
            "Limit": max(1, min(int(limit), 3000)),
        }
        if channel_ids:
            dto["ChannelIds"] = list(channel_ids)
        if min_end_date is not None:
            dto["MinEndDate"] = min_end_date
        if max_start_date is not None:
            dto["MaxStartDate"] = max_start_date
        if is_airing is not None:
            dto["IsAiring"] = bool(is_airing)
        if is_sports is not None:
            dto["IsSports"] = bool(is_sports)
        if is_movie is not None:
            dto["IsMovie"] = bool(is_movie)
        if is_series is not None:
            dto["IsSeries"] = bool(is_series)
        if is_news is not None:
            dto["IsNews"] = bool(is_news)
        if is_kids is not None:
            dto["IsKids"] = bool(is_kids)
        raw = self._request("/LiveTv/Programs", method="POST", payload=dto, timeout=30.0) or {}
        return list(raw.get("Items") or [])

    def search_live_tv_programs_items(self, search_term: str, *, limit: int = 80) -> list[dict[str, Any]]:
        if not self.is_configured():
            raise RuntimeError("Jellyfin is not configured")
        q = urllib.parse.urlencode(
            {
                "IncludeItemTypes": "LiveTvProgram",
                "Recursive": "true",
                "SearchTerm": search_term,
                "Fields": "Overview,ChannelInfo,Genres,Tags",
                "SortBy": "StartDate",
                "SortOrder": "Ascending",
                "Limit": max(1, min(int(limit), 200)),
            }
        )
        raw = self._request(f"/Items?{q}", timeout=20.0) or {}
        return list(raw.get("Items") or [])

    def notify_media_updated(self, paths: list[str], *, update_type: str = "Created") -> None:
        if not self.is_configured():
            return
        seen: set[str] = set()
        updates: list[dict[str, str]] = []
        for raw in paths:
            p = str(raw or "").strip()
            if not p or p in seen:
                continue
            seen.add(p)
            updates.append({"Path": p, "UpdateType": update_type})
        if not updates:
            return
        self._request("/Library/Media/Updated", method="POST", payload={"Updates": updates}, timeout=15.0)

    def refresh_library(self) -> None:
        if not self.is_configured():
            return
        self._request("/Library/Refresh", method="POST", timeout=15.0)

    def get_admin_user_id(self) -> str:
        with self._lock:
            if self._admin_user_id:
                return self._admin_user_id
        users = self._request("/Users", timeout=15.0) or []
        for user in users:
            if (user.get("Policy") or {}).get("IsAdministrator"):
                uid = str(user.get("Id") or "").strip()
                if uid:
                    with self._lock:
                        self._admin_user_id = uid
                    return uid
        raise RuntimeError("No Jellyfin administrator user found")

    def get_item_full(self, admin_user_id: str, item_id: str) -> dict[str, Any]:
        return dict(
            self._request(
                f"/Users/{urllib.parse.quote(str(admin_user_id), safe='')}/Items/{urllib.parse.quote(str(item_id), safe='')}",
                timeout=20.0,
            )
            or {}
        )

    def update_item_rating(
        self,
        item_id: str,
        custom_rating: str,
        *,
        fix_official_rating: str | None = None,
        add_tags: list[str] | None = None,
    ) -> bool:
        if custom_rating not in ("0+", "6+", "10", "12", "16", "18"):
            raise ValueError(f"Invalid canonical custom rating: {custom_rating!r}")
        if not self.is_configured():
            return False
        full: dict[str, Any] = {}
        for attempt in range(2):
            admin_id = self.get_admin_user_id()
            try:
                full = self.get_item_full(admin_id, item_id)
                break
            except urllib.error.HTTPError as exc:
                code = exc.code
                if code in (403, 404) and attempt == 0:
                    exc.close()
                    with self._lock:
                        self._admin_user_id = ""
                    continue
                raise
        if not full:
            raise RuntimeError(f"Jellyfin item {item_id} returned empty DTO")
        dto = json.loads(json.dumps(full))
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
        if not changed:
            return False
        self._request(
            f"/Items/{urllib.parse.quote(str(item_id), safe='')}",
            method="POST",
            payload=dto,
            timeout=20.0,
        )
        return True


class TorrentAlreadyExistsError(RuntimeError):
    """Raised when qBittorrent reports a torrent infohash is already present (HTTP 409)."""


class QBittorrentClient:
    """Scoped qBittorrent WebAPI wrapper executing strictly against category='cinemistou-bot'."""

    _HASH_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")

    def __init__(self, container: str = "qbittorrent") -> None:
        self.container = container

    @staticmethod
    def _curl_timeout_args(timeout: float) -> list[str]:
        # Bound curl inside the container slightly below subprocess.run's timeout so
        # a stalled qBittorrent API cannot leak orphaned curl processes when host
        # `docker exec` is killed on timeout.
        max_time = max(1, int(timeout) - 2) if timeout >= 3.0 else max(1, int(timeout))
        connect_timeout = min(5, max_time)
        return ["--connect-timeout", str(connect_timeout), "--max-time", str(max_time)]

    def _docker_curl(self, args: list[str], *, stdin_bytes: bytes | None = None, timeout: float = 30.0) -> bytes:
        cmd = ["docker", "exec", "-i", self.container, "curl", "-fsS", *self._curl_timeout_args(timeout), *args]
        proc = subprocess.run(cmd, input=stdin_bytes, capture_output=True, timeout=timeout, check=False)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"qBittorrent API failed (exit {proc.returncode}): {err}")
        return proc.stdout

    def _docker_curl_status(
        self, args: list[str], *, stdin_bytes: bytes | None = None, timeout: float = 30.0
    ) -> tuple[int, bytes]:
        cmd = [
            "docker",
            "exec",
            "-i",
            self.container,
            "curl",
            "-sS",
            *self._curl_timeout_args(timeout),
            "-w",
            "\n%{http_code}",
            *args,
        ]
        proc = subprocess.run(cmd, input=stdin_bytes, capture_output=True, timeout=timeout, check=False)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"qBittorrent API failed (exit {proc.returncode}): {err}")
        raw = proc.stdout
        if b"\n" not in raw:
            raise RuntimeError("qBittorrent API returned malformed response without HTTP status")
        body, status_bytes = raw.rsplit(b"\n", 1)
        try:
            status = int(status_bytes.decode("ascii").strip())
        except ValueError as exc:
            raise RuntimeError(f"qBittorrent API returned invalid HTTP status: {status_bytes!r}") from exc
        return status, body

    def ensure_category(self, category: str = BOT_QBT_CATEGORY, savepath: str = BOT_QBT_SAVEPATH) -> None:
        raw = self._docker_curl(["http://127.0.0.1:8080/api/v2/torrents/categories"])
        cats = json.loads(raw.decode("utf-8") or "{}")
        if category in cats:
            cat_info = cats.get(category) or {}
            cur_path = str(cat_info.get("savePath") or cat_info.get("save_path") or "").rstrip("/")
            if cur_path != savepath.rstrip("/"):
                self._docker_curl(
                    [
                        "-X",
                        "POST",
                        "--data-urlencode",
                        f"category={category}",
                        "--data-urlencode",
                        f"savePath={savepath}",
                        "http://127.0.0.1:8080/api/v2/torrents/editCategory",
                    ]
                )
            return
        self._docker_curl(
            [
                "-X",
                "POST",
                "--data-urlencode",
                f"category={category}",
                "--data-urlencode",
                f"savePath={savepath}",
                "http://127.0.0.1:8080/api/v2/torrents/createCategory",
            ]
        )

    def add_torrent(
        self,
        *,
        torrent_bytes: bytes | None = None,
        magnet_url: str | None = None,
        tag: str,
        category: str = BOT_QBT_CATEGORY,
        savepath: str = BOT_QBT_SAVEPATH,
    ) -> None:
        if not torrent_bytes and not magnet_url:
            raise ValueError("Provide either torrent_bytes or magnet_url")
        self.ensure_category(category, savepath)
        args = [
            "-X",
            "POST",
            "--form-string",
            "autoTMM=false",
            "--form-string",
            f"category={category}",
            "--form-string",
            f"savepath={savepath}",
            "--form-string",
            f"tags={tag}",
        ]
        if torrent_bytes:
            args.extend(["-F", "torrents=@-;filename=request.torrent", "http://127.0.0.1:8080/api/v2/torrents/add"])
            status, out = self._docker_curl_status(args, stdin_bytes=torrent_bytes)
        else:
            args.extend(["--form-string", f"urls={magnet_url}", "http://127.0.0.1:8080/api/v2/torrents/add"])
            status, out = self._docker_curl_status(args)
        body = out.decode("utf-8", errors="replace").strip()
        if status == 409:
            raise TorrentAlreadyExistsError("Torrent already exists in qBittorrent (HTTP 409)")
        if status >= 400 or not (200 <= status < 300):
            raise RuntimeError(f"qBittorrent API HTTP {status}: {body}")
        if body == "Fails.":
            raise RuntimeError("qBittorrent rejected torrent (Fails. — invalid or already exists)")
        if body.startswith("{"):
            try:
                parsed = json.loads(body)
                if int(parsed.get("success_count") or 0) == 0 and int(parsed.get("pending_count") or 0) == 0:
                    raise RuntimeError(f"qBittorrent rejected torrent ({body})")
            except json.JSONDecodeError:
                pass

    def find_torrent_by_hash(self, info_hash: str) -> dict[str, Any] | None:
        want = str(info_hash or "").strip().lower()
        if not self._HASH_RE.match(want):
            return None
        q = urllib.parse.urlencode({"hashes": want})
        raw = self._docker_curl([f"http://127.0.0.1:8080/api/v2/torrents/info?{q}"])
        items = json.loads(raw.decode("utf-8").strip() or "[]")
        return items[0] if isinstance(items, list) and items else None

    def list_bot_torrents(self) -> list[dict[str, Any]]:
        q = urllib.parse.urlencode({"category": BOT_QBT_CATEGORY})
        raw = self._docker_curl([f"http://127.0.0.1:8080/api/v2/torrents/info?{q}"])
        return json.loads(raw.decode("utf-8") or "[]")

    def find_torrent_by_tag(self, tag: str) -> dict[str, Any] | None:
        want = tag.strip()
        if not want:
            return None
        for t in self.list_bot_torrents():
            tags = [part.strip() for part in str(t.get("tags") or "").split(",") if part.strip()]
            if want in tags:
                return t
        return None

    def delete_dead_zero_byte_torrent(self, torrent_hash: str) -> None:
        """Private-tracker H&R invariant: refuse deletion unless bot-owned AND 0 bytes downloaded."""
        torrents = self.list_bot_torrents()
        match = next((t for t in torrents if str(t.get("hash", "")).lower() == torrent_hash.lower()), None)
        if not match:
            raise RuntimeError(f"Refusing delete: torrent {torrent_hash} not in category {BOT_QBT_CATEGORY}")
        if float(match.get("progress") or 0.0) > 0.0 or int(match.get("downloaded") or 0) > 0:
            raise RuntimeError(
                f"H&R protection: refusing to delete torrent {torrent_hash} with downloaded data"
            )
        self._docker_curl(
            [
                "-X",
                "POST",
                "--data-urlencode",
                f"hashes={torrent_hash}",
                "--data-urlencode",
                "deleteFiles=true",
                "http://127.0.0.1:8080/api/v2/torrents/delete",
            ]
        )


class BazarrClient:
    """Best-effort Bazarr API client for post-ingest subtitle sync and search."""

    def __init__(
        self,
        resolver: DockerResolver,
        secrets: SecretLoader,
        *,
        container: str = "bazarr",
        port: int = 6767,
    ) -> None:
        self.resolver = resolver
        self.secrets = secrets
        self.container = container
        self.port = port

    def _base_url(self) -> str:
        return f"http://{self.resolver.get_ip(self.container)}:{self.port}"

    def _get_json(self, path: str, timeout: float = 20.0) -> Any:
        key = self.secrets.bazarr_key()
        if not key:
            raise RuntimeError("Missing Bazarr API key")
        return _http_json(
            f"{self._base_url()}{path}",
            method="GET",
            headers={"X-Api-Key": key},
            timeout=timeout,
        )

    def _form_request(self, path: str, method: str, fields: dict[str, Any], timeout: float = 60.0) -> None:
        key = self.secrets.bazarr_key()
        if not key:
            raise RuntimeError("Missing Bazarr API key")
        data = urllib.parse.urlencode({k: str(v) for k, v in fields.items()}).encode("utf-8")
        req = urllib.request.Request(
            f"{self._base_url()}{path}",
            data=data,
            headers={
                "X-Api-Key": key,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            method=method,
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()

    def sync_and_search_movie(self, radarr_id: int) -> bool:
        try:
            self._form_request("/api/movies", "PATCH", {"radarrid": radarr_id, "action": "sync"})
            self._form_request("/api/movies", "PATCH", {"radarrid": radarr_id, "action": "scan-disk"})
            skip_search = False
            try:
                resp = self._get_json(f"/api/movies?{urllib.parse.urlencode({'radarrid[]': int(radarr_id)})}")
                rows = resp.get("data") if isinstance(resp, dict) else None
                if (
                    isinstance(rows, list)
                    and len(rows) == 1
                    and isinstance(rows[0], dict)
                    and rows[0].get("radarrId") == int(radarr_id)
                ):
                    missing = rows[0].get("missing_subtitles")
                    if isinstance(missing, list) and len(missing) == 0:
                        skip_search = True
            except Exception as exc:
                print(f"[bazarr] missing_subtitles check({radarr_id}) failed: {exc}", file=sys.stderr)
                skip_search = False
            if not skip_search:
                self._form_request("/api/movies", "PATCH", {"radarrid": radarr_id, "action": "search-missing"})
            return True
        except Exception as exc:
            print(f"[bazarr] sync_and_search_movie({radarr_id}) failed: {exc}", file=sys.stderr)
            self.resolver.invalidate(self.container)
            return False

    def sync_and_search_series(self, sonarr_id: int) -> bool:
        try:
            self._form_request("/api/series", "PATCH", {"seriesid": sonarr_id, "action": "sync"})
            self._form_request("/api/series", "PATCH", {"seriesid": sonarr_id, "action": "scan-disk"})
            self._form_request("/api/series", "PATCH", {"seriesid": sonarr_id, "action": "search-missing"})
            return True
        except Exception as exc:
            print(f"[bazarr] sync_and_search_series({sonarr_id}) failed: {exc}", file=sys.stderr)
            self.resolver.invalidate(self.container)
            return False


class FoldingAtHomeController:
    """Pause/resume the foldingathome Docker container during heavy CPU transcodes."""

    def __init__(self, container: str = "foldingathome") -> None:
        self.container = container

    def is_running(self) -> bool:
        proc = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", self.container],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return proc.returncode == 0 and proc.stdout.strip().lower() == "true"

    def stop(self) -> bool:
        if not self.is_running():
            return False
        proc = subprocess.run(
            ["docker", "stop", "--time", "15", self.container],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        return proc.returncode == 0

    def start(self) -> bool:
        proc = subprocess.run(
            ["docker", "start", self.container],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        return proc.returncode == 0


class NtfyClient:
    def __init__(self, resolver: DockerResolver, secrets: SecretLoader, container: str = "ntfy-ntfy-1", port: int = 80) -> None:
        self.resolver = resolver
        self.secrets = secrets
        self.container = container
        self.port = port

    def _publish(self, payload: dict[str, Any]) -> bool:
        body = dict(payload)
        topic = str(body.setdefault("topic", self.secrets.ntfy_topic()))
        try:
            ip = self.resolver.get_ip(self.container, ("traefik",))
            headers = {"Content-Type": "application/json"}
            token = self.secrets.ntfy_token()
            if token:
                headers["Authorization"] = f"Bearer {token}"
            _http_json(f"http://{ip}:{self.port}", method="POST", headers=headers, payload=body, timeout=10.0)
            return True
        except Exception as exc:
            print(f"ntfy publish error (topic={topic}): {exc}", file=sys.stderr)
            self.resolver.invalidate(self.container)
            return False

    def notify_request(self, user_name: str, title: str, year: int | None, lang_label: str, size_gb: float, seeders: int) -> bool:
        yr = f" ({year})" if year else ""
        msg = f"Request: {user_name} -> {title}{yr} [{lang_label}] ({size_gb:.1f} GB, {seeders}s)"
        return self._publish({"title": "Cinemistou Request", "message": msg})

    def notify_ready(self, user_name: str, title: str, year: int | None, lang_label: str, elapsed: str) -> bool:
        yr = f" ({year})" if year else ""
        msg = f"Ready: {title}{yr} [{lang_label}] for {user_name} ({elapsed})"
        return self._publish({"title": "Cinemistou Ready", "message": msg})

    def notify_approval(self, title: str, user_name: str, summary: str, approve_url: str, deny_url: str) -> bool:
        return self._publish(
            {
                "title": f"Approval: {title}",
                "message": f"{user_name} requested {summary}",
                "priority": 4,
                "actions": [
                    {"action": "http", "label": "Approve", "url": approve_url, "method": "POST", "clear": True},
                    {"action": "http", "label": "Deny", "url": deny_url, "method": "POST", "clear": True},
                ],
            }
        )

    def notify_onboarding_approval(
        self, jf_name: str, user_id: str, email: str, approve_url: str, deny_url: str
    ) -> bool:
        return self._publish(
            {
                "title": f"Onboarding: {jf_name}",
                "message": (
                    f"Legacy email-less account '{jf_name}': {user_id} verified {email} via OTP "
                    f"and requests binding this email & linking WhatsApp."
                ),
                "priority": 4,
                "actions": [
                    {"action": "http", "label": "Approve", "url": approve_url, "method": "POST", "clear": True},
                    {"action": "http", "label": "Deny", "url": deny_url, "method": "POST", "clear": True},
                ],
            }
        )

    def notify_alert(self, title: str, message: str) -> bool:
        return self._publish({"title": title, "message": message, "priority": 4})


class JfaGoClient:
    """jfa-go REST API client for user lookup and email syncing (auto-relogin on 401)."""

    def __init__(
        self,
        resolver: DockerResolver,
        secrets: SecretLoader,
        *,
        container: str = "jfa-go",
    ) -> None:
        self.resolver = resolver
        self.secrets = secrets
        self.container = container
        self._lock = threading.Lock()
        self._token = ""

    def _cfg(self) -> tuple[str, str, str, str]:
        ini = self.secrets.jfa_go_config()
        ui = ini.get("ui") or {}
        jf = ini.get("jellyfin") or {}
        port = str(ui.get("port") or "8056").strip()
        url_base = "/" + str(ui.get("url_base") or "/accounts").strip("/")
        if url_base == "/":
            url_base = ""
        username = str(jf.get("username") or "").strip()
        password = str(jf.get("password") or "")
        return port, url_base, username, password

    def _base_url(self) -> str:
        port, url_base, _, _ = self._cfg()
        ip = self.resolver.get_ip(self.container, ("traefik",))
        return f"http://{ip}:{port}{url_base}"

    def _login(self) -> str:
        _, _, username, password = self._cfg()
        if not username or not password:
            raise RuntimeError("Missing jfa-go [jellyfin] credentials in config.ini")
        creds = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        try:
            data = _http_json(
                f"{self._base_url()}/token/login",
                headers={"Authorization": f"Basic {creds}"},
                timeout=15.0,
            ) or {}
        except Exception:
            self.resolver.invalidate(self.container)
            raise
        token = str(data.get("token") or "").strip()
        if not token:
            raise RuntimeError("jfa-go /token/login returned no token")
        with self._lock:
            self._token = token
        return token

    def _bearer_request(
        self,
        path: str,
        *,
        method: str = "GET",
        payload: Any = None,
        timeout: float = 20.0,
    ) -> Any:
        with self._lock:
            tok = self._token
        if not tok:
            tok = self._login()
        url = f"{self._base_url()}{path}"
        headers = {"Authorization": f"Bearer {tok}"}
        try:
            return _http_json(url, method=method, headers=headers, payload=payload, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code != 401:
                raise
            tok = self._login()
            headers = {"Authorization": f"Bearer {tok}"}
            return _http_json(url, method=method, headers=headers, payload=payload, timeout=timeout)
        except Exception:
            self.resolver.invalidate(self.container)
            raise

    def list_users(self) -> list[dict[str, Any]]:
        data = self._bearer_request("/users", method="GET", timeout=20.0) or {}
        raw_users = data.get("users") if isinstance(data, dict) else []
        users: list[dict[str, Any]] = []
        for item in raw_users or []:
            if not isinstance(item, dict):
                continue
            uid = str(item.get("id") or "").strip()
            if not uid:
                continue
            users.append(
                {
                    "id": uid,
                    "name": str(item.get("name") or "").strip(),
                    "email": str(item.get("email") or "").strip().lower(),
                    "admin": bool(item.get("admin")) or bool(item.get("accounts_admin")),
                    "disabled": bool(item.get("disabled")),
                    "label": str(item.get("label") or "").strip(),
                }
            )
        return users

    def set_user_email(self, user_id: str, email: str) -> bool:
        resp = self._bearer_request(
            "/users/emails",
            method="POST",
            payload={str(user_id): str(email).strip().lower()},
            timeout=20.0,
        )
        if isinstance(resp, dict) and resp.get("success") is False:
            return False
        return True


class SmtpOtpSender:
    """Send 6-digit verification emails using jfa-go's configured SMTP settings."""

    def __init__(self, secrets: SecretLoader) -> None:
        self.secrets = secrets

    def send_otp(self, to_email: str, code: str, username: str) -> None:
        ini = self.secrets.jfa_go_config()
        smtp_cfg = ini.get("smtp") or {}
        email_cfg = ini.get("email") or {}

        server = str(smtp_cfg.get("server") or "").strip()
        port = int(str(smtp_cfg.get("port") or "465").strip() or "465")
        encryption = str(smtp_cfg.get("encryption") or "ssl_tls").strip().lower()
        smtp_user = str(smtp_cfg.get("username") or "").strip()
        smtp_pass = str(smtp_cfg.get("password") or "")
        hello_host = str(smtp_cfg.get("hello_hostname") or "").strip() or None

        from_addr = str(email_cfg.get("address") or smtp_user).strip()
        from_name = str(email_cfg.get("from") or "Cinemistou").strip()
        if not server or not from_addr:
            raise RuntimeError("Missing SMTP server or sender address in jfa-go config.ini")

        msg = EmailMessage()
        msg["Subject"] = f"Code de vérification Cinemistou : {code}"
        msg["From"] = f"{from_name} <{from_addr}>" if from_name else from_addr
        msg["To"] = to_email
        msg.set_content(
            f"Bonjour {username},\n\n"
            f"Ton code de vérification pour lier ton numéro WhatsApp à Cinemistou est :\n\n"
            f"    {code}\n\n"
            f"Ce code est valable 15 minutes.\n"
            f"Si tu n'es pas à l'origine de cette demande, tu peux ignorer cet e-mail.\n"
        )

        ctx = ssl.create_default_context()
        if encryption in ("ssl_tls", "ssl", "tls") or port == 465:
            with smtplib.SMTP_SSL(
                server,
                port,
                local_hostname=hello_host,
                timeout=20,
                context=ctx,
            ) as client:
                if smtp_user and smtp_pass:
                    client.login(smtp_user, smtp_pass)
                client.send_message(msg)
        else:
            with smtplib.SMTP(
                server,
                port,
                local_hostname=hello_host,
                timeout=20,
            ) as client:
                if encryption in ("starttls", "start_tls") or port == 587:
                    client.starttls(context=ctx)
                if smtp_user and smtp_pass:
                    client.login(smtp_user, smtp_pass)
                client.send_message(msg)
