#!/usr/bin/env python3
"""Single-concurrency post-download worker for Cinemistou request bot (runs as app-manager).

Private-tracker H&R invariant:
- NEVER modify, move, rename, or delete files under qbittorrent-downloads.
- NEVER delete a completed torrent (even on audio_mismatch).
- Only delete stalled torrents with progress == 0 AND downloaded == 0 bytes after 45 min.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from clients import (
    BOT_QBT_CATEGORY,
    BazarrClient,
    DockerResolver,
    FoldingAtHomeController,
    JellyfinClient,
    NtfyClient,
    ProwlarrClient,
    QBittorrentClient,
    RadarrClient,
    SecretLoader,
    SonarrClient,
    TorrentAlreadyExistsError,
)
from db import StateDB
from scorer import normalize_lang, sanitize_title, score_releases

try:
    import ratings
except ImportError:
    _sibling_cinemistou = Path(__file__).resolve().parent.parent / "cinemistou"
    if _sibling_cinemistou.is_dir() and str(_sibling_cinemistou) not in sys.path:
        sys.path.insert(0, str(_sibling_cinemistou))
    import ratings

HOST_DOWNLOADS_COMPLETED = Path(
    "/home/app-manager/applications/cinemistou/qbittorrent-downloads/completed"
)
HOST_DOWNLOADS_BOT = HOST_DOWNLOADS_COMPLETED / "cinemistou-bot"
HOST_MEDIA_S3 = Path("/home/app-manager/applications/cinemistou/media-s3")
CONTAINER_DOWNLOADS_COMPLETED = "/downloads/completed"
CONTAINER_DOWNLOADS_BOT = "/downloads/completed/cinemistou-bot"
FAH_MARKER = Path("/home/app-manager/applications/cinemistou/req-bot/.fah-paused")
DEFAULT_MEDIA_BIN = "/run/current-system/sw/bin/cinemistou-media"
STALLED_TIMEOUT_SEC = 45 * 60
MISSING_TORRENT_TIMEOUT_SEC = 15 * 60
JELLYFIN_POLL_MAX_ATTEMPTS = 24
JELLYFIN_POLL_INTERVAL_SEC = 10.0
JELLYFIN_RENOTIFY_ATTEMPT = 12
MAX_RETRIES = 2
MIN_VIDEO_BYTES = 15 * 1024 * 1024
VIDEO_EXTS = frozenset({".mkv", ".mp4", ".m4v", ".avi"})
HDR_TRANSFERS = frozenset({"smpte2084", "arib-std-b67"})
_UNSAFE_FS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

_TITLE_LANG_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?<![A-Za-z0-9])(?:VFF|TRUEFRENCH|VF2|FR2|VFI|VOF|VFB|VFQ|VF|VQ|FRENCH|FRAN[CÇç]AIS|FRA|FRE|FR)(?![A-Za-z0-9])",
            re.IGNORECASE,
        ),
        "fra",
    ),
    (
        re.compile(
            r"(?<![A-Za-z0-9])(?:ENGLISH|ENG|EN)(?![A-Za-z0-9])",
            re.IGNORECASE,
        ),
        "eng",
    ),
    (
        re.compile(r"(?<![A-Za-z0-9])(?:JAPANESE|JAP|JPN)(?![A-Za-z0-9])", re.IGNORECASE),
        "jpn",
    ),
    (
        re.compile(r"(?<![A-Za-z0-9])(?:KOREAN|KOR)(?![A-Za-z0-9])", re.IGNORECASE),
        "kor",
    ),
    (
        re.compile(r"(?<![A-Za-z0-9])(?:SPANISH|ESP|SPA)(?![A-Za-z0-9])", re.IGNORECASE),
        "spa",
    ),
    (
        re.compile(r"(?<![A-Za-z0-9])(?:GERMAN|GER|DEU)(?![A-Za-z0-9])", re.IGNORECASE),
        "deu",
    ),
    (
        re.compile(r"(?<![A-Za-z0-9])(?:ITALIAN|ITA)(?![A-Za-z0-9])", re.IGNORECASE),
        "ita",
    ),
)


def normalize_stream_lang(lang_tag: str | None, title_tag: str | None = None) -> str:
    """Resolve ISO-639-2 code from ffprobe tags.language and fallback tags.title."""
    norm = normalize_lang(lang_tag)
    if norm == "jap":
        return "jpn"
    if norm not in ("", "und"):
        return norm
    title = (title_tag or "").strip()
    if title:
        for pattern, iso3 in _TITLE_LANG_PATTERNS:
            if pattern.search(title):
                return iso3
    return "und"


def check_audio_tracks(
    audio_langs: set[str],
    *,
    original_lang: str,
    requested_lang: str,
    track_count: int,
) -> tuple[bool, str]:
    """Verify probed audio tracks satisfy the user's requested language constraint."""
    if track_count <= 0:
        return False, "no_audio_streams"
    orig = normalize_lang(original_lang)
    req = (requested_lang or "original").strip().lower()
    langs = {normalize_lang(l) for l in audio_langs if l}

    if req == "french":
        if orig == "fra":
            if "fra" in langs or (track_count == 1 and langs <= {"und"}):
                return True, "ok_french_original"
            return False, f"expected_french_got_{','.join(sorted(langs)) or 'none'}"
        has_fr = "fra" in langs
        has_orig = (orig in langs) if orig != "und" else (track_count >= 2)
        if has_fr and has_orig:
            return True, "ok_dual_audio"
        return False, f"expected_dual_{orig}_fra_got_{','.join(sorted(langs)) or 'none'}"

    if req == "french-only":
        if "fra" in langs:
            return True, "ok_french_only"
        return False, f"expected_french_got_{','.join(sorted(langs)) or 'none'}"

    # original or vostfr
    if orig != "fra" and langs == {"fra"}:
        return False, f"unexpected_dub_only_fra_for_{orig}"
    return True, "ok_original"


def build_ingest_langs(original_lang: str, requested_lang: str) -> str:
    """Return comma-separated ISO-639-2 codes for `cinemistou-media ingest --langs`."""
    orig = normalize_lang(original_lang)
    if orig == "und":
        orig = "eng"
    req = (requested_lang or "original").strip().lower()
    if req == "french":
        return "fra" if orig == "fra" else f"{orig},fra"
    if req == "french-only":
        return "fra"
    return orig


def extract_bot_relpath(torrent: dict[str, Any]) -> str:
    """Extract a validated relative path strictly inside /downloads/completed/cinemistou-bot."""
    content_path = str(torrent.get("content_path") or "").replace("\\", "/").strip()
    name = str(torrent.get("name") or "").replace("\\", "/").strip()
    prefix = CONTAINER_DOWNLOADS_BOT.rstrip("/") + "/"
    rel = ""
    if content_path.startswith(prefix):
        rel = content_path[len(prefix) :].strip("/")
    elif content_path == CONTAINER_DOWNLOADS_BOT.rstrip("/") and name:
        rel = name.strip("/")
    elif not content_path and name:
        rel = name.strip("/")
    else:
        raise ValueError(f"Torrent content_path escapes bot root: {content_path!r}")

    if not rel or rel.startswith(("/", "-")) or ".." in Path(rel).parts:
        raise ValueError(f"Unsafe torrent relative path: {rel!r}")
    return rel


def extract_completed_relpath(torrent: dict[str, Any]) -> tuple[str, str]:
    """Return ('bot'|'completed', relpath) strictly inside /downloads/completed."""
    content_path = str(torrent.get("content_path") or "").replace("\\", "/").strip()
    name = str(torrent.get("name") or "").replace("\\", "/").strip()
    bot_root = CONTAINER_DOWNLOADS_BOT.rstrip("/")
    comp_root = CONTAINER_DOWNLOADS_COMPLETED.rstrip("/")
    if content_path.startswith(bot_root + "/"):
        root_kind, rel = "bot", content_path[len(bot_root) + 1 :].strip("/")
    elif content_path == bot_root:
        if not name:
            raise ValueError(f"Torrent content_path points at bot root without name: {content_path!r}")
        root_kind, rel = "bot", name.strip("/")
    elif not content_path and name:
        root_kind, rel = "bot", name.strip("/")
    elif content_path.startswith(comp_root + "/"):
        root_kind, rel = "completed", content_path[len(comp_root) + 1 :].strip("/")
    elif content_path == comp_root:
        if not name:
            raise ValueError(f"Torrent content_path points at completed root without name: {content_path!r}")
        root_kind, rel = "completed", name.strip("/")
    else:
        raise ValueError(f"Torrent content_path escapes completed root: {content_path!r}")

    parts = Path(rel).parts
    if (
        not rel
        or not parts
        or rel == "."
        or rel.startswith(("/", "-"))
        or ".." in parts
        or any(ch in rel for ch in ("\x00", "\n", "\r"))
    ):
        raise ValueError(f"Unsafe torrent relative path: {rel!r}")
    return root_kind, rel


def format_elapsed(seconds: int) -> str:
    secs = max(0, int(seconds))
    mins = secs // 60
    if mins < 1:
        return "<1m"
    if mins < 60:
        return f"{mins}m"
    hours = mins // 60
    rem = mins % 60
    return f"{hours}h {rem:02d}m" if rem else f"{hours}h"


def _safe_folder_name(title: str, year: int | None) -> str:
    clean = _UNSAFE_FS_RE.sub("", sanitize_title(title, 120)).strip(" .")
    if not clean:
        clean = "Request"
    return f"{clean} ({year})" if year else clean


def _discover_video_files(src_path: Path) -> list[Path]:
    if src_path.is_file():
        return [src_path] if src_path.stat().st_size >= MIN_VIDEO_BYTES else []
    hits: list[Path] = []
    for root, dirs, files in os.walk(src_path):
        dirs[:] = [d for d in sorted(dirs) if "sample" not in d.lower()]
        for fname in sorted(files):
            if "sample" in fname.lower():
                continue
            p = Path(root) / fname
            if p.suffix.lower() not in VIDEO_EXTS:
                continue
            try:
                if p.stat().st_size >= MIN_VIDEO_BYTES:
                    hits.append(p)
            except OSError:
                continue
    return hits


def _find_rar_archive(src_path: Path) -> Path | None:
    if not src_path.is_dir():
        return None
    rars = sorted(p for p in src_path.rglob("*") if p.is_file() and p.suffix.lower() == ".rar")
    if not rars:
        return None
    for p in rars:
        low = p.name.lower()
        if low.endswith(".part01.rar") or low.endswith(".part1.rar"):
            return p
    return rars[0]


def _probe_file(path: Path) -> dict[str, Any]:
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            "--",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {path.name}: {proc.stderr.strip()}")
    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    audio_langs: set[str] = set()
    track_count = 0
    needs_transcode = False

    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video:
        v_codec = str(video.get("codec_name") or "").lower()
        height = int(video.get("height") or 0)
        width = int(video.get("width") or 0)
        transfer = str(video.get("color_transfer") or "").lower()
        raw_br = video.get("bit_rate") or fmt.get("bit_rate") or 0
        try:
            bitrate = int(float(raw_br))
        except (ValueError, TypeError):
            bitrate = 0
        if height > 1080 or width > 1920 or transfer in HDR_TRANSFERS or bitrate > 10_000_000 or v_codec not in ("h264", "hevc"):
            needs_transcode = True

    for s in streams:
        if s.get("codec_type") != "audio":
            continue
        track_count += 1
        tags = s.get("tags") or {}
        audio_langs.add(normalize_stream_lang(tags.get("language"), tags.get("title")))

    return {
        "audio_langs": audio_langs,
        "track_count": track_count,
        "needs_transcode": needs_transcode,
    }


def _signal_process_group(pid: int, sig: signal.Signals) -> None:
    try:
        os.killpg(pid, sig)
    except OSError:
        pass


def _run_stoppable_subprocess(
    cmd: list[str],
    *,
    stop_event: threading.Event,
    timeout: float | None = None,
) -> tuple[int, str, str]:
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=True,
    )
    out_chunks: list[str] = []
    err_chunks: list[str] = []

    def _drain(stream: Any, bucket: list[str]) -> None:
        if stream is None:
            return
        try:
            bucket.append(stream.read())
        finally:
            stream.close()

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    deadline = (time.monotonic() + timeout) if timeout is not None else None
    while proc.poll() is None:
        if deadline is not None and time.monotonic() >= deadline:
            _signal_process_group(proc.pid, signal.SIGKILL)
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass
            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)
            raise subprocess.TimeoutExpired(cmd, timeout)
        if stop_event.is_set():
            _signal_process_group(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                _signal_process_group(proc.pid, signal.SIGKILL)
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    pass
            break
        stop_event.wait(0.25)

    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    rc = proc.returncode if proc.returncode is not None else -signal.SIGTERM
    return rc, "".join(out_chunks), "".join(err_chunks)


def _default_ingest_runner(
    cmd: list[str],
    *,
    stop_event: threading.Event | None = None,
) -> tuple[int, str]:
    if stop_event is None:
        proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace", check=False)
        output = (proc.stdout + "\n" + proc.stderr).strip()
        return proc.returncode, output

    rc, stdout, stderr = _run_stoppable_subprocess(cmd, stop_event=stop_event)
    output = (stdout + "\n" + stderr).strip()
    return rc, output


def _attempt_tag(req_id: int, retry_count: int) -> str:
    return f"req-{req_id}" if retry_count <= 0 else f"req-{req_id}-r{retry_count}"


class MediaWorker:
    def __init__(
        self,
        *,
        db: StateDB | None = None,
        secrets: SecretLoader | None = None,
        resolver: DockerResolver | None = None,
        prowlarr: ProwlarrClient | None = None,
        radarr: RadarrClient | None = None,
        sonarr: SonarrClient | None = None,
        bazarr: BazarrClient | None = None,
        jellyfin: JellyfinClient | None = None,
        qbt: QBittorrentClient | None = None,
        ntfy: NtfyClient | None = None,
        fah: FoldingAtHomeController | None = None,
        tmdb: Any | None = None,
        downloads_bot: Path = HOST_DOWNLOADS_BOT,
        downloads_completed: Path | None = None,
        media_s3: Path = HOST_MEDIA_S3,
        fah_marker: Path = FAH_MARKER,
        media_bin: str | None = None,
        probe_fn: Callable[[Path], dict[str, Any]] = _probe_file,
        ingest_runner: Callable[[list[str]], tuple[int, str]] | None = None,
        now_fn: Callable[[], int] = lambda: int(time.time()),
        jellyfin_poll_sleep_fn: Callable[[float], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        self.db = db or StateDB()
        self.secrets = secrets or SecretLoader()
        self.resolver = resolver or DockerResolver()
        self.prowlarr = prowlarr or ProwlarrClient(self.resolver, self.secrets)
        self.radarr = radarr or RadarrClient(self.resolver, self.secrets)
        self.sonarr = sonarr or SonarrClient(self.resolver, self.secrets)
        self.bazarr = bazarr or BazarrClient(self.resolver, self.secrets)
        self.jellyfin = jellyfin or JellyfinClient(
            self.resolver, self.secrets, device_id="cinemistou-worker"
        )
        self.qbt = qbt or QBittorrentClient()
        self.ntfy = ntfy or NtfyClient(self.resolver, self.secrets)
        self.fah = fah or FoldingAtHomeController()
        self.tmdb = tmdb or ratings.TmdbClient(
            api_key=self.secrets.tmdb_key(),
            read_access_token=self.secrets.tmdb_token(),
        )
        self.downloads_bot = downloads_bot
        self.downloads_completed = (
            downloads_completed
            if downloads_completed is not None
            else (
                HOST_DOWNLOADS_COMPLETED
                if downloads_bot == HOST_DOWNLOADS_BOT
                else downloads_bot.parent
            )
        )
        self.media_s3 = media_s3
        self.fah_marker = fah_marker
        self.media_bin = media_bin or os.environ.get("CINEMISTOU_MEDIA_BIN", DEFAULT_MEDIA_BIN)
        self.probe_fn = probe_fn
        self.stop_event = stop_event or threading.Event()
        self.ingest_runner = (
            ingest_runner
            if ingest_runner is not None
            else (lambda cmd: _default_ingest_runner(cmd, stop_event=self.stop_event))
        )
        self.now_fn = now_fn
        self.jellyfin_poll_sleep_fn = (
            jellyfin_poll_sleep_fn
            if jellyfin_poll_sleep_fn is not None
            else (lambda secs: self.stop_event.wait(secs))
        )

    def _is_interrupted(self) -> bool:
        return self.stop_event.is_set()

    def recover_fah_if_needed(self) -> None:
        if self.fah_marker.exists():
            print("Found stale foldingathome pause marker; restarting container", file=sys.stderr)
            self.fah.start()
            try:
                self.fah_marker.unlink()
            except OSError:
                pass

    def recover_stuck_processing(self) -> int:
        """Reset any requests orphaned in 'processing' across a restart back to 'downloading'."""
        recovered = 0
        for req in self.db.list_requests_by_status(("processing",)):
            req_id = int(req["id"])
            self.db.update_request(req_id, status="downloading", error="recovered_after_restart")
            self.db.audit("worker", "recovered_processing", {"request_id": req_id})
            recovered += 1
        return recovered

    def _find_torrent_for_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        req_id = int(req["id"])
        retry_count = int(req.get("retry_count") or 0)
        tried = {str(h).lower() for h in ((req.get("candidate") or {}).get("_tried_hashes") or [])}
        tried.discard("")
        t = self.qbt.find_torrent_by_tag(_attempt_tag(req_id, retry_count))
        if t and str(t.get("hash") or "").lower() not in tried:
            return t
        saved_hash = str(req.get("torrent_hash") or "").strip().lower()
        if saved_hash and saved_hash not in tried:
            for item in self.qbt.list_bot_torrents():
                if str(item.get("hash") or "").lower() == saved_hash:
                    return item
            existing = self.qbt.find_torrent_by_hash(saved_hash)
            if existing and str(existing.get("hash") or "").lower() not in tried:
                return existing
        return None

    def _fail_request(self, req: dict[str, Any], *, reason: str, alert_title: str) -> None:
        req_id = int(req["id"])
        self.db.update_request(req_id, status="failed", error=reason)
        yr = f" ({req['year']})" if req.get("year") else ""
        for sub in req.get("subscribers") or []:
            self.db.enqueue_notification(
                sub,
                f"Désolé, impossible de finaliser {req['title']}{yr} pour le moment. Thomas a été prévenu.",
                request_id=req_id,
                kind="failed",
            )
        self.ntfy.notify_alert(alert_title, f"{req['title']}{yr}: {reason[:260]}")
        self.db.audit("worker", "request_failed", {"request_id": req_id, "reason": reason})

    def _resolve_season_folder(self, series_rel: str, season: int) -> str:
        series_dir = self.media_s3 / "series" / series_rel
        unpadded = f"Season {int(season)}"
        padded = f"Season {int(season):02d}"
        try:
            if (series_dir / unpadded).is_dir():
                return unpadded
            if (series_dir / padded).is_dir():
                return padded
        except OSError:
            pass
        try:
            naming = self.sonarr.get_naming_config() or {}
            fmt = str(naming.get("seasonFolderFormat") or "")
            if fmt and "{season" in fmt:
                return (
                    fmt.replace("{season:00}", f"{int(season):02d}")
                    .replace("{season:0}", f"{int(season)}")
                    .replace("{season}", f"{int(season)}")
                )
        except Exception:
            pass
        return padded

    def _compute_dest_rel(self, req: dict[str, Any]) -> str:
        media_type = str(req["media_type"])
        arr_id = req.get("arr_id")
        fallback = _safe_folder_name(str(req["title"]), req.get("year"))
        try:
            if media_type == "movie" and arr_id:
                item = self.radarr.get_movie(int(arr_id))
                path = str(item.get("path") or "").rstrip("/")
                if path.startswith("/media/movies/"):
                    rel = path[len("/media/movies/") :].strip("/")
                    if rel and ".." not in Path(rel).parts:
                        return rel
            elif media_type == "series" and arr_id:
                item = self.sonarr.get_series(int(arr_id))
                path = str(item.get("path") or "").rstrip("/")
                if path.startswith("/media/series/"):
                    rel = path[len("/media/series/") :].strip("/")
                    if rel and ".." not in Path(rel).parts:
                        season = req.get("season_number")
                        return (
                            f"{rel}/{self._resolve_season_folder(rel, int(season))}"
                            if season is not None
                            else rel
                        )
        except Exception:
            pass
        if media_type == "series" and req.get("season_number") is not None:
            return f"{fallback}/{self._resolve_season_folder(fallback, int(req['season_number']))}"
        return fallback

    def _probe_source(self, src_path: Path) -> tuple[dict[str, Any] | None, str]:
        videos = _discover_video_files(src_path)
        if videos:
            info = self.probe_fn(videos[0])
            return info, "direct"
        rar = _find_rar_archive(src_path)
        if not rar:
            return None, "no_video_files"
        with tempfile.TemporaryDirectory(prefix="cinemistou-probe-") as tmpdir:
            rc, _out, err = _run_stoppable_subprocess(
                ["unar", "-f", "-q", "-o", tmpdir, str(rar)],
                stop_event=self.stop_event,
                timeout=300,
            )
            if rc != 0:
                return None, f"rar_extract_failed: {err.strip()}"
            extracted = _discover_video_files(Path(tmpdir))
            if not extracted:
                return None, "rar_no_video_files"
            info = self.probe_fn(extracted[0])
            return info, "rar"

    def _retry_or_fail(self, req: dict[str, Any], *, reason: str) -> None:
        req_id = int(req["id"])
        retries = int(req.get("retry_count") or 0)
        cand = req.get("candidate") or {}
        grab = cand.get("_grab") or {}
        tried_hashes = {str(req.get("torrent_hash") or "").lower()} | {
            str(h).lower() for h in (cand.get("_tried_hashes") or [])
        }
        tried_guids = {str(grab.get("guid") or "")} | {
            str(g) for g in (cand.get("_tried_guids") or [])
        }
        tried_hashes.discard("")
        tried_guids.discard("")

        if retries < MAX_RETRIES and req.get("arr_id"):
            try:
                idx_map = self.prowlarr.get_indexers()
                media_type = str(req["media_type"])
                arr_id = int(req["arr_id"])
                season = req.get("season_number")
                target = dict(cand.get("_target") or {})
                target_ep = target.get("episode_number")
                if target_ep is not None:
                    target_ep = int(target_ep)
                if media_type == "movie":
                    raw = self.radarr.get_releases(arr_id)
                    item = self.radarr.get_movie(arr_id)
                    runtime = int(item.get("runtime") or 110)
                    is_anime = False
                    ep_cnt = 1
                else:
                    item = self.sonarr.get_series(arr_id)
                    if season is None:
                        non_special = [
                            s for s in (item.get("seasons") or []) if int(s.get("seasonNumber") or 0) > 0
                        ]
                        if len(non_special) != 1:
                            raise ValueError("season_number is required to retry multi-season series")
                        season = int(non_special[0]["seasonNumber"])
                    if target_ep is not None:
                        eps = self.sonarr.get_episodes(arr_id, season_number=int(season))
                        ep_row = next(
                            (e for e in eps if int(e.get("episodeNumber") or -1) == target_ep),
                            None,
                        )
                        if not ep_row:
                            raise ValueError(
                                f"Episode S{int(season):02d}E{target_ep:02d} not found for retry"
                            )
                        raw = self.sonarr.get_releases(arr_id, episode_id=int(ep_row["id"]))
                    else:
                        raw = self.sonarr.get_releases(arr_id, season_number=season)
                    is_anime = str(item.get("seriesType") or "").lower() == "anime"
                    runtime = int(item.get("runtime") or (24 if is_anime else 45))
                    ep_cnt = 10
                    for s in item.get("seasons") or []:
                        if int(s.get("seasonNumber") or 0) == int(season):
                            cnt = int(((s.get("statistics") or {}).get("totalEpisodeCount")) or 0)
                            if cnt > 0:
                                ep_cnt = cnt
                            break

                scored = score_releases(
                    raw,
                    media_type=media_type,
                    original_lang=str(req.get("original_lang") or "und"),
                    requested_lang=str(req.get("requested_lang") or "original"),
                    runtime_min=runtime,
                    indexer_map=idx_map,
                    is_anime=is_anime,
                    want_full_season=(media_type == "series" and season is not None and target_ep is None),
                    seasons_requested=int(cand.get("seasons_requested") or 1),
                    season_episode_count=ep_cnt,
                    limit=10,
                    expected_series_id=arr_id if media_type == "series" else None,
                    expected_season=int(season) if (media_type == "series" and season is not None) else None,
                    expected_episode=target_ep if media_type == "series" else None,
                )
                if media_type == "series" and target_ep is not None and not scored["candidates"]:
                    season_raw = self.sonarr.get_releases(arr_id, season_number=int(season))
                    seen_keys = {
                        str(r.get("guid") or r.get("infoHash") or f"{r.get('title')}|{r.get('size')}")
                        for r in raw
                    }
                    merged = list(raw) + [
                        r
                        for r in season_raw
                        if str(r.get("guid") or r.get("infoHash") or f"{r.get('title')}|{r.get('size')}") not in seen_keys
                    ]
                    scored = score_releases(
                        merged,
                        media_type=media_type,
                        original_lang=str(req.get("original_lang") or "und"),
                        requested_lang=str(req.get("requested_lang") or "original"),
                        runtime_min=runtime,
                        indexer_map=idx_map,
                        is_anime=is_anime,
                        want_full_season=False,
                        seasons_requested=int(cand.get("seasons_requested") or 1),
                        season_episode_count=ep_cnt,
                        limit=10,
                        expected_series_id=arr_id,
                        expected_season=int(season),
                        expected_episode=target_ep,
                    )
                for next_cand in scored["candidates"]:
                    ng = next_cand.get("_grab") or {}
                    nh = str(ng.get("info_hash") or "").lower()
                    nguid = str(ng.get("guid") or "")
                    if (nh and nh in tried_hashes) or (nguid and nguid in tried_guids):
                        continue
                    tbytes: bytes | None = None
                    magnet: str | None = ng.get("magnet_url") or None
                    dl_url = ng.get("download_url") or ""
                    if dl_url:
                        tbytes, redir_magnet = self.prowlarr.fetch_torrent_or_magnet(dl_url)
                        if redir_magnet:
                            magnet = redir_magnet
                    next_tag = _attempt_tag(req_id, retries + 1)
                    try:
                        self.qbt.add_torrent(
                            torrent_bytes=tbytes,
                            magnet_url=magnet,
                            tag=next_tag,
                        )
                    except TorrentAlreadyExistsError:
                        lookup_hash = nh
                        if not lookup_hash and magnet:
                            m_btih = re.search(r"xt=urn:btih:([0-9a-fA-F]{40})(?![0-9a-fA-F])", magnet)
                            if m_btih:
                                lookup_hash = m_btih.group(1).lower()
                            else:
                                m_btmh = re.search(r"xt=urn:btmh:1220([0-9a-fA-F]{64})(?![0-9a-fA-F])", magnet)
                                if m_btmh:
                                    lookup_hash = m_btmh.group(1).lower()
                        existing = self.qbt.find_torrent_by_hash(lookup_hash) if lookup_hash else None
                        if not existing:
                            continue
                        nh = str(existing.get("hash") or lookup_hash).lower()
                        if nh in tried_hashes:
                            continue
                    # Record only previously failed attempts; the active retry hash/guid
                    # are stored on req["torrent_hash"] and next_cand["_grab"]["guid"].
                    next_cand["_tried_hashes"] = sorted(tried_hashes)
                    next_cand["_tried_guids"] = sorted(tried_guids)
                    if target:
                        next_cand["_target"] = dict(target)
                    self.db.update_request(
                        req_id,
                        status="downloading",
                        torrent_hash=nh or "",
                        error=reason,
                        candidate=next_cand,
                        increment_retry=True,
                    )
                    self.db.audit("worker", "retry_enqueued", {"request_id": req_id, "reason": reason, "attempt": retries + 1, "tag": next_tag})
                    return
            except Exception as exc:
                reason = f"{reason}; retry_error={exc}"

        self._fail_request(req, reason=reason, alert_title="Cinemistou Request Failed")

    def _process_completed(self, req: dict[str, Any], torrent: dict[str, Any]) -> None:
        req_id = int(req["id"])
        t_hash = str(torrent.get("hash") or "").lower()
        if t_hash:
            req["torrent_hash"] = t_hash
        self.db.update_request(req_id, status="processing", torrent_hash=t_hash or None)

        try:
            src_root_kind, relpath = extract_completed_relpath(torrent)
        except ValueError as exc:
            self._fail_request(req, reason=str(exc), alert_title="Cinemistou Unsafe Path")
            return

        base_dir = self.downloads_bot if src_root_kind == "bot" else self.downloads_completed
        src_path = (base_dir / relpath).resolve()
        root_resolved = base_dir.resolve()
        if root_resolved not in src_path.parents:
            self._fail_request(req, reason="Source path escaped downloads directory", alert_title="Cinemistou Unsafe Path")
            return
        if not src_path.exists():
            self._fail_request(req, reason=f"Source path missing: {relpath}", alert_title="Cinemistou Missing File")
            return

        if self._is_interrupted():
            print(
                f"worker interrupted before probe for req-{req_id}; leaving in processing for restart recovery",
                file=sys.stderr,
            )
            self.db.audit("worker", "processing_interrupted", {"request_id": req_id, "stage": "probe"})
            return

        try:
            probe_info, _mode_tag = self._probe_source(src_path)
        except Exception as exc:
            if self._is_interrupted():
                print(
                    f"worker interrupted during probe for req-{req_id}; leaving in processing for restart recovery",
                    file=sys.stderr,
                )
                self.db.audit("worker", "processing_interrupted", {"request_id": req_id, "stage": "probe"})
                return
            self._fail_request(req, reason=f"probe_failed: {exc}", alert_title="Cinemistou Probe Failed")
            return

        if self._is_interrupted():
            print(
                f"worker interrupted during probe for req-{req_id}; leaving in processing for restart recovery",
                file=sys.stderr,
            )
            self.db.audit("worker", "processing_interrupted", {"request_id": req_id, "stage": "probe"})
            return

        if probe_info is None:
            # H&R invariant: NEVER delete completed torrent.
            self.ntfy.notify_alert("Cinemistou Audio/File Gate", f"{req['title']}: {_mode_tag} (left seeding)")
            self._retry_or_fail(req, reason=_mode_tag)
            return

        ok_audio, audio_reason = check_audio_tracks(
            probe_info["audio_langs"],
            original_lang=str(req.get("original_lang") or "und"),
            requested_lang=str(req.get("requested_lang") or "original"),
            track_count=int(probe_info["track_count"]),
        )
        if not ok_audio:
            # Private-tracker H&R invariant: NEVER delete completed torrent!
            self.db.audit(
                "worker",
                "audio_mismatch",
                {
                    "request_id": req_id,
                    "reason": audio_reason,
                    "probed_langs": sorted(probe_info["audio_langs"]),
                    "torrent_hash": t_hash,
                },
            )
            self.ntfy.notify_alert(
                "Cinemistou Audio Mismatch",
                f"{req['title']}: {audio_reason} (torrent kept seeding)",
            )
            self._retry_or_fail(req, reason=f"audio_mismatch: {audio_reason}")
            return

        category = "movies" if req["media_type"] == "movie" else "series"
        dest_rel = self._compute_dest_rel(req)
        langs_csv = build_ingest_langs(
            str(req.get("original_lang") or "und"),
            str(req.get("requested_lang") or "original"),
        )
        cand = req.get("candidate") or {}
        needs_slow = bool(cand.get("needs_downscale")) or bool(probe_info.get("needs_transcode"))

        cmd = [
            self.media_bin,
            "ingest",
            category,
        ]
        if src_root_kind != "bot":
            cmd.extend(["--src-root", src_root_kind])
        cmd.extend([
            "--src",
            relpath,
            "--dest",
            dest_rel,
            "--langs",
            langs_csv,
            "--max-height",
            "1080",
            "--tonemap",
            "sdr",
            "--mode",
            "auto",
            "--audio-channels",
            "2",
            "--cpus",
            "8",
            "--preset",
            "medium",
            "--crf",
            "22",
        ])
        target = cand.get("_target") or {}
        if target.get("episode_number") is not None:
            if req.get("season_number") is not None:
                cmd.extend(["--season", str(int(req["season_number"]))])
            cmd.extend(["--episodes", str(int(target["episode_number"]))])
        if target.get("replace_existing"):
            cmd.append("--replace-episode-matches")

        if self._is_interrupted():
            print(
                f"worker interrupted before ingest for req-{req_id}; leaving in processing for restart recovery",
                file=sys.stderr,
            )
            self.db.audit("worker", "processing_interrupted", {"request_id": req_id, "stage": "ingest"})
            return

        stopped_fah = False
        wrote_marker = False
        ingest_started_at = time.time()
        try:
            if needs_slow:
                try:
                    if self.fah.is_running():
                        self.fah_marker.parent.mkdir(parents=True, exist_ok=True)
                        self.fah_marker.write_text(f"req-{req_id}\n", encoding="utf-8")
                        wrote_marker = True
                except OSError:
                    pass
                if wrote_marker:
                    stopped_fah = bool(self.fah.stop())
                    if not stopped_fah:
                        try:
                            self.fah_marker.unlink()
                        except OSError:
                            pass
                        wrote_marker = False
            if self._is_interrupted():
                print(
                    f"worker interrupted before ingest launch for req-{req_id}; leaving in processing for restart recovery",
                    file=sys.stderr,
                )
                self.db.audit("worker", "processing_interrupted", {"request_id": req_id, "stage": "ingest"})
                return
            rc, out = self.ingest_runner(cmd)
        finally:
            if stopped_fah:
                restarted = bool(self.fah.start())
                if restarted and wrote_marker:
                    try:
                        self.fah_marker.unlink()
                    except OSError:
                        pass

        if rc != 0:
            if self._is_interrupted():
                print(
                    f"worker interrupted during ingest for req-{req_id} (rc={rc}); leaving in processing for restart recovery",
                    file=sys.stderr,
                )
                self.db.audit("worker", "ingest_interrupted", {"request_id": req_id, "rc": rc})
                return
            err_tail = out[-500:] if out else f"exit {rc}"
            self._fail_request(req, reason=f"ingest_failed: {err_tail}", alert_title="Cinemistou Ingest Failed")
            return

        if self._is_interrupted():
            print(
                f"worker interrupted after ingest for req-{req_id}; leaving in processing for restart recovery",
                file=sys.stderr,
            )
            self.db.audit("worker", "processing_interrupted", {"request_id": req_id, "stage": "post_ingest"})
            return

        # Post-import rescan (wait for completion), subtitles, and Jellyfin refresh.
        arr_id = req.get("arr_id")
        if arr_id:
            try:
                if req["media_type"] == "movie":
                    cmd_resp = self.radarr.rescan_movie(int(arr_id)) or {}
                    if isinstance(cmd_resp, dict) and cmd_resp.get("id"):
                        self.radarr.wait_command(int(cmd_resp["id"]), timeout_sec=60.0)
                    self.bazarr.sync_and_search_movie(int(arr_id))
                else:
                    cmd_resp = self.sonarr.rescan_series(int(arr_id)) or {}
                    if isinstance(cmd_resp, dict) and cmd_resp.get("id"):
                        self.sonarr.wait_command(int(cmd_resp["id"]), timeout_sec=60.0)
                    self.bazarr.sync_and_search_series(int(arr_id))
            except Exception as exc:
                print(f"worker post-import sync error req-{req_id}: {exc}", file=sys.stderr)
        watch_url = ""
        target_ep_raw = target.get("episode_number")
        target_ep = int(target_ep_raw) if target_ep_raw is not None else None
        req_season_raw = req.get("season_number")
        req_season = int(req_season_raw) if req_season_raw is not None else None

        expected_filenames: set[str] = set()
        dest_s3_dir = self.media_s3 / category / dest_rel
        if dest_s3_dir.is_dir():
            try:
                for root_dir, _, fnames in os.walk(dest_s3_dir):
                    for fname in fnames:
                        p = Path(root_dir) / fname
                        if p.suffix.lower() not in (".mp4", ".mkv"):
                            continue
                        try:
                            if p.stat().st_mtime >= ingest_started_at - 5.0:
                                expected_filenames.add(fname)
                        except OSError:
                            continue
            except OSError:
                pass

        jf_configured = False
        try:
            jf_configured = bool(self.jellyfin.is_configured() and req.get("external_id"))
        except Exception as exc:
            print(f"worker jellyfin config check error req-{req_id}: {exc}", file=sys.stderr)

        polls_done = 0
        last_exc: Exception | None = None
        jf_hit: dict[str, Any] | None = None
        if jf_configured:
            if req["media_type"] == "movie":
                update_paths = [f"/media/movies/{dest_rel}"]
            else:
                existing_series = None
                try:
                    existing_series = self.jellyfin.find_by_provider_id(
                        "series",
                        "Tvdb",
                        str(req["external_id"]),
                        force_refresh=False,
                        include_episode_streams=False,
                    )
                except Exception:
                    existing_series = None
                if existing_series and "/" in dest_rel:
                    update_paths = [f"/media/series/{dest_rel}"]
                else:
                    update_paths = [f"/media/series/{dest_rel.split('/', 1)[0]}"]

            initial_update_type = "Modified" if target.get("replace_existing") else "Created"
            try:
                self.jellyfin.notify_media_updated(update_paths, update_type=initial_update_type)
            except Exception as exc:
                last_exc = exc
                print(f"worker jellyfin notify error req-{req_id}: {exc}", file=sys.stderr)

            for attempt in range(JELLYFIN_POLL_MAX_ATTEMPTS):
                if self.stop_event.is_set():
                    print(
                        f"worker interrupted during jellyfin poll for req-{req_id}; leaving in processing",
                        file=sys.stderr,
                    )
                    self.db.audit("worker", "jellyfin_poll_interrupted", {"request_id": req_id, "attempt": attempt})
                    return
                if attempt > 0:
                    self.jellyfin_poll_sleep_fn(JELLYFIN_POLL_INTERVAL_SEC)
                    if self.stop_event.is_set():
                        print(
                            f"worker interrupted during jellyfin poll for req-{req_id}; leaving in processing",
                            file=sys.stderr,
                        )
                        self.db.audit("worker", "jellyfin_poll_interrupted", {"request_id": req_id, "attempt": attempt})
                        return
                if attempt == JELLYFIN_RENOTIFY_ATTEMPT:
                    try:
                        self.jellyfin.notify_media_updated(update_paths, update_type="Modified")
                    except Exception as exc:
                        last_exc = exc
                        print(f"worker jellyfin renotify error req-{req_id}: {exc}", file=sys.stderr)
                polls_done = attempt + 1
                try:
                    jf_hit = self.jellyfin.find_requested_item(
                        str(req["media_type"]),
                        str(req["external_id"]),
                        season_number=req_season,
                        episode_number=target_ep,
                        expected_filenames=expected_filenames or None,
                        force_refresh=True,
                    )
                except Exception as exc:
                    last_exc = exc
                    print(f"worker jellyfin poll error req-{req_id} attempt={polls_done}: {exc}", file=sys.stderr)
                    continue
                if jf_hit and jf_hit.get("cinemistou_url"):
                    watch_url = str(jf_hit["cinemistou_url"])
                    break
        if self._is_interrupted() and not watch_url:
            print(
                f"worker interrupted during jellyfin poll for req-{req_id}; leaving in processing",
                file=sys.stderr,
            )
            self.db.audit("worker", "jellyfin_poll_interrupted", {"request_id": req_id, "attempt": polls_done})
            return
        yr = f" ({req['year']})" if req.get("year") else ""
        if jf_configured:
            self._sync_item_rating(req, jf_hit)
        if not watch_url:
            if jf_configured:
                err_suffix = f", last_err={last_exc}" if last_exc is not None else ""
                self.ntfy.notify_alert(
                    "Cinemistou Jellyfin Index Timeout",
                    f"{req['title']}{yr} (req-{req_id}): not indexed after {polls_done} polls (dest={dest_rel}{err_suffix})",
                )
            watch_url = self.secrets.cinemistou_public_url()

        elapsed = format_elapsed(self.now_fn() - int(req.get("created_at") or self.now_fn()))
        self.db.update_request(req_id, status="ready", error="")
        lang_label = str(cand.get("audio_class") or req.get("requested_lang") or "original")
        if req["media_type"] == "series" and req_season is not None and target_ep is not None:
            ready_label = f"{req['title']}{yr} S{req_season:02d}E{target_ep:02d}"
        elif req["media_type"] == "series" and req_season is not None:
            ready_label = f"{req['title']}{yr} — Saison {req_season}"
        else:
            ready_label = f"{req['title']}{yr}"
        subs = req.get("subscribers") or []
        names: list[str] = []
        for sub in subs:
            u = self.db.get_user(sub)
            names.append(u["name"] if u else sub)
            self.db.enqueue_notification(
                sub,
                f"{ready_label} est disponible sur Cinemistou ! [{lang_label}]\n{watch_url}",
                request_id=req_id,
                kind="ready",
            )
        user_summary = ", ".join(names) if names else "user"
        self.ntfy.notify_ready(user_summary, str(req["title"]), req.get("year"), lang_label, elapsed)
        self.db.audit("worker", "request_ready", {"request_id": req_id, "elapsed": elapsed, "dest": dest_rel})

    def _sync_item_rating(self, req: dict[str, Any], jf_hit: dict[str, Any] | None) -> None:
        req_id = int(req["id"])
        media_type = str(req.get("media_type") or "").lower()
        ext_id = str(req.get("external_id") or "").strip()
        if media_type not in ("movie", "series") or not ext_id:
            return
        yr = f" ({req['year']})" if req.get("year") else ""
        try:
            target_item_id = ""
            if media_type == "movie":
                if isinstance(jf_hit, dict) and jf_hit.get("id"):
                    target_item_id = str(jf_hit["id"]).strip()
            else:
                parent_hit = self.jellyfin.find_by_provider_id(
                    "series",
                    "Tvdb",
                    ext_id,
                    force_refresh=False,
                    include_episode_streams=False,
                )
                if isinstance(parent_hit, dict) and parent_hit.get("id"):
                    target_item_id = str(parent_hit["id"]).strip()
            if not target_item_id:
                return

            tmdb_id: str | None = ext_id if media_type == "movie" else None
            tvdb_id: str | None = ext_id if media_type == "series" else None
            imdb_id: str | None = None
            official_rating: str | None = None
            try:
                admin_id = self.jellyfin.get_admin_user_id()
                if isinstance(admin_id, str) and admin_id:
                    full_dto = self.jellyfin.get_item_full(admin_id, target_item_id)
                    if isinstance(full_dto, dict):
                        pids = full_dto.get("ProviderIds") or {}
                        if isinstance(pids, dict):
                            if pids.get("Tmdb"):
                                tmdb_id = str(pids["Tmdb"])
                            if pids.get("Tvdb"):
                                tvdb_id = str(pids["Tvdb"])
                            if pids.get("Imdb"):
                                imdb_id = str(pids["Imdb"])
                        if full_dto.get("OfficialRating"):
                            official_rating = str(full_dto["OfficialRating"])
            except Exception as exc:
                print(f"worker rating dto lookup error req-{req_id}: {exc}", file=sys.stderr)

            fallback_cert: str | None = None
            try:
                if media_type == "movie":
                    arr_item = self.radarr.get_movie_by_tmdb(int(ext_id))
                else:
                    arr_item = self.sonarr.get_series_by_tvdb(int(ext_id))
                if isinstance(arr_item, dict) and arr_item.get("certification"):
                    fallback_cert = str(arr_item["certification"])
            except Exception as exc:
                print(f"worker rating arr fallback error req-{req_id}: {exc}", file=sys.stderr)

            res = ratings.sync_single_item(
                self.jellyfin,
                self.tmdb,
                item_id=target_item_id,
                media_type=media_type,
                tmdb_id=tmdb_id,
                tvdb_id=tvdb_id,
                imdb_id=imdb_id,
                name=str(req.get("title") or ""),
                fallback_cert=fallback_cert,
                official_rating=official_rating,
                apply=True,
            )
            if res.get("error"):
                print(f"worker tmdb rating error req-{req_id}: {res['error']}", file=sys.stderr)
                self.ntfy.notify_alert(
                    "Cinemistou Rating Sync Error",
                    f"{req['title']}{yr}: {res['error']} (kept hidden from kids until synced/overridden)",
                )
            elif res.get("custom_rating") is None:
                self.ntfy.notify_alert(
                    "Cinemistou Unrated Media",
                    f"{req['title']}{yr}: no FR/US/GB/DE age rating found; hidden from kid accounts until rated.",
                )
            else:
                self.db.audit(
                    "worker",
                    "rating_synced",
                    {
                        "request_id": req_id,
                        "item_id": target_item_id,
                        "rating": res["custom_rating"],
                        "source": res["source"],
                        "applied": bool(res["applied"]),
                    },
                )
                if res.get("needs_review") and res.get("custom_rating") == "0+":
                    self.ntfy.notify_alert(
                        "Cinemistou Rating Review",
                        f"{req['title']}{yr}: assigned 0+ solely from {res['source']}; "
                        "verify it is kid-safe or add an override.",
                    )
        except Exception as exc:
            print(f"worker rating sync error req-{req_id}: {exc}", file=sys.stderr)

    def process_once(self) -> int:
        handled = 0
        now = self.now_fn()
        for req in self.db.list_requests_by_status(("downloading",)):
            if self.stop_event.is_set():
                break
            req_id = int(req["id"])
            try:
                torrent = self._find_torrent_for_request(req)
            except Exception as exc:
                print(f"worker qBt lookup error for req-{req_id}: {exc}", file=sys.stderr)
                continue
            if not torrent:
                if (now - int(req.get("updated_at") or now)) >= MISSING_TORRENT_TIMEOUT_SEC:
                    self._fail_request(
                        req,
                        reason="torrent_missing_from_qbittorrent",
                        alert_title="Cinemistou Missing Torrent",
                    )
                    handled += 1
                continue

            t_hash = str(torrent.get("hash") or "").lower()
            if t_hash and not req.get("torrent_hash"):
                req["torrent_hash"] = t_hash
                self.db.update_request(req_id, torrent_hash=t_hash)

            progress = float(torrent.get("progress") or 0.0)
            downloaded = int(torrent.get("downloaded") or 0)
            amount_left = int(torrent.get("amount_left") or 0)
            num_seeds = int(torrent.get("num_seeds") or 0)
            num_complete = int(torrent.get("num_complete") or 0)

            if (
                progress == 0.0
                and downloaded == 0
                and num_seeds == 0
                and num_complete <= 0
                and (now - int(req.get("updated_at") or now)) >= STALLED_TIMEOUT_SEC
            ):
                if str(torrent.get("category") or "") != BOT_QBT_CATEGORY:
                    self.db.audit(
                        "worker",
                        "stalled_external_torrent",
                        {"request_id": req_id, "hash": t_hash, "category": str(torrent.get("category") or "")},
                    )
                    self._retry_or_fail(req, reason="stalled_zero_seeders_external")
                    handled += 1
                    continue
                try:
                    self.qbt.delete_dead_zero_byte_torrent(t_hash)
                    self.db.audit("worker", "deleted_stalled_zero_byte", {"request_id": req_id, "hash": t_hash})
                    self._retry_or_fail(req, reason="stalled_zero_seeders")
                    handled += 1
                except Exception as exc:
                    print(f"worker stalled delete error req-{req_id}: {exc}", file=sys.stderr)
                continue

            if progress >= 0.9999 and amount_left == 0:
                self._process_completed(req, torrent)
                handled += 1
        return handled


def main() -> int:
    poll_sec = max(5, int(os.environ.get("CINEMISTOU_WORKER_POLL_SEC", "30")))
    stop_event = threading.Event()

    def _handle_stop(signum: int, _frame: Any) -> None:
        print(f"cinemistou-worker stopping (signal {signum})", file=sys.stderr)
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    worker = MediaWorker(stop_event=stop_event)
    worker.recover_fah_if_needed()
    recovered = worker.recover_stuck_processing()
    if recovered:
        print(f"cinemistou-worker recovered {recovered} stuck processing request(s)", file=sys.stderr)
    print(f"cinemistou-worker started (poll={poll_sec}s)", file=sys.stderr)
    try:
        while not stop_event.is_set():
            try:
                worker.process_once()
            except Exception as exc:
                print(f"cinemistou-worker loop error: {exc}", file=sys.stderr)
            stop_event.wait(poll_sec)
    finally:
        worker.db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
