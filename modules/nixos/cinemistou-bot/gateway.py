#!/usr/bin/env python3
"""HTTPS origin & siloed agy runner for bot.cinemistou.com (runs as cinemistou-bot).

Serves:
- GET/HEAD /, /privacy, /data-deletion, /healthz
- GET /webhook/whatsapp  (Meta verification challenge; never logs query strings)
- POST /webhook/whatsapp (raw-byte HMAC-SHA256, wamid dedup, <250ms 200 OK async dispatch)
- POST /admin/action/<token> (single-use 256-bit ntfy approval gate; GET/HEAD return 404; OPTIONS preflight when ADMIN_CORS_ORIGIN is set)
Plus a background poller delivering queued ready/denied/failed updates and hour-22 nudges
strictly inside the free 24h WhatsApp customer service window.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from adapters.base import BillingGuardrailError, InboundMessage, MetaApiError
from adapters.whatsapp_cloud import (
    WhatsAppCloudAdapter,
    parse_webhook_messages,
    verify_signature,
)
from req_cli import rpc_call

MAX_BODY_BYTES = 1024 * 1024
ADMIN_TOKEN_RE = re.compile(r"^/admin/action/([A-Za-z0-9_-]{20,128})$")
AUTH_QUOTA_RE = re.compile(r"please sign in|unauthenticated|quota|rate limit|\b429\b", re.IGNORECASE)
ALERT_THROTTLE_SEC = 3600

_BASE_STYLE = (
    "body{font-family:system-ui,-apple-system,sans-serif;max-width:680px;"
    "margin:2.5rem auto;padding:0 1.25rem;line-height:1.55;color:#111}"
    "h1{font-size:1.5rem;margin-bottom:.25rem}h2{font-size:1.05rem;margin-top:1.5rem}"
    "p,li{font-size:.95rem}small{color:#555}a{color:#0b57d0}"
)

HOME_HTML = f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Cinemistou Bot</title><style>{_BASE_STYLE}</style></head>
<body>
<h1>Cinemistou Bot</h1>
<p>Private, invite-only WhatsApp media request assistant for Cinemistou family and friends.</p>
<ul>
  <li><a href="/privacy">Privacy Policy</a></li>
  <li><a href="/data-deletion">Data Deletion Instructions</a></li>
</ul>
</body>
</html>
"""

PRIVACY_HTML = f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Privacy Policy — Cinemistou Bot</title><style>{_BASE_STYLE}</style></head>
<body>
<h1>Privacy Policy (TL;DR)</h1>
<p><small>Cinemistou Bot (bot.cinemistou.com) — Updated 2026-12-20</small></p>
<p>Cinemistou Bot is a private, invite-only WhatsApp assistant used by authorized family and friends to request movies and TV series on <strong>cinemistou.com</strong>.</p>
<h2>What data we collect</h2>
<ul>
  <li>Your WhatsApp phone number (to verify you are allowlisted and reply to you).</li>
  <li>Messages you send to the bot (to parse movie/series requests and send status updates).</li>
</ul>
<h2>How we use it</h2>
<ul>
  <li>Only to process your media requests and reply with confirmations or status updates.</li>
  <li>Never sold, never used for ads or marketing, and never shared with third parties beyond WhatsApp message delivery and automated request parsing.</li>
</ul>
<h2>Retention &amp; deletion</h2>
<p>Conversation context and request records are kept only as needed to operate the service and are deleted on request — see <a href="/data-deletion">Data Deletion Instructions</a>.</p>
<h2>Contact</h2>
<p>Email: <a href="mailto:thomas.ritaine@outlook.com">thomas.ritaine@outlook.com</a></p>
<hr>
<p><small><strong>FR :</strong> Assistant WhatsApp privé (sur invitation) pour demander des films et séries sur Cinemistou. Seuls votre numéro et vos messages sont utilisés pour traiter vos demandes et vous répondre. Aucune vente, pub ou partage à des tiers. Suppression sur demande : <a href="mailto:thomas.ritaine@outlook.com">thomas.ritaine@outlook.com</a>.</small></p>
</body>
</html>
"""

DELETION_HTML = f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Data Deletion — Cinemistou Bot</title><style>{_BASE_STYLE}</style></head>
<body>
<h1>Data Deletion Instructions (TL;DR)</h1>
<p><small>Cinemistou Bot (bot.cinemistou.com) — Updated 2026-12-20</small></p>
<h2>How to delete your data</h2>
<p>Send a message to Thomas directly or email <a href="mailto:thomas.ritaine@outlook.com">thomas.ritaine@outlook.com</a> with the WhatsApp phone number you used with the bot.</p>
<h2>What gets deleted</h2>
<ul>
  <li>Your allowlist entry (phone number and display name).</li>
  <li>Your bot conversation history/context.</li>
  <li>Your personal request history entries.</li>
</ul>
<p>All requested data is permanently deleted within <strong>7 days</strong>.</p>
<hr>
<p><small><strong>FR :</strong> Pour supprimer vos données, envoyez un message à Thomas ou un e-mail à <a href="mailto:thomas.ritaine@outlook.com">thomas.ritaine@outlook.com</a> avec votre numéro WhatsApp. Votre accès, historique de conversation et demandes sont supprimés sous 7 jours.</small></p>
</body>
</html>
"""

_STATIC_PAGES = {
    "/": (HOME_HTML, "text/html; charset=utf-8"),
    "/privacy": (PRIVACY_HTML, "text/html; charset=utf-8"),
    "/data-deletion": (DELETION_HTML, "text/html; charset=utf-8"),
    "/healthz": ("ok", "text/plain; charset=utf-8"),
}

_SAFE_ENV_PASSTHROUGH = ("PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "NIX_SSL_CERT_FILE")


def _extract_json_object(stdout: str) -> dict[str, Any] | None:
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    # Tolerate any leading banner lines emitted by wrappers before JSON envelope.
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(text[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


_UNTRUSTED_TAG_RE = re.compile(r"<\s*/?\s*untrusted_user_message\b[^>]*>", re.IGNORECASE)
_CTRL_OR_ANGLE_RE = re.compile(r"[\x00-\x1f\x7f<>]+")


def _sanitize_user_name(raw: str | None) -> str:
    cleaned = _CTRL_OR_ANGLE_RE.sub(" ", raw or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:64]


def _wrap_untrusted(text: str) -> str:
    cleaned = text or ""
    while True:
        updated = _UNTRUSTED_TAG_RE.sub("", cleaned)
        if updated == cleaned:
            break
        cleaned = updated
    return f"<untrusted_user_message>\n{cleaned.strip()}\n</untrusted_user_message>"


def _default_subprocess_run(
    cmd: list[str],
    *,
    env: dict[str, str],
    cwd: str,
    timeout: int,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


class AgyRunner:
    """Invoke local headless `agy` CLI in strict per-user isolation (--no-server)."""

    def __init__(
        self,
        *,
        agy_bin: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        agent: str = "cinemistou-concierge",
        workspace: str | None = None,
        settings_path: str | None = None,
        home_dir: str | None = None,
        sock_path: str | None = None,
        timeout_sec: int = 90,
        rpc_fn: Callable[[str, dict[str, Any]], Any] = rpc_call,
        run_fn: Callable[..., subprocess.CompletedProcess[str]] = _default_subprocess_run,
        now_fn: Callable[[], int] = lambda: int(time.time()),
    ) -> None:
        self.agy_bin = agy_bin or os.environ.get("AGY_BIN", "agy")
        self.model = model or os.environ.get("AGY_MODEL", "gemini-4-hydrogen")
        self.effort = effort or os.environ.get("AGY_EFFORT", "medium")
        self.agent = agent
        self.workspace = workspace or os.environ.get("AGY_WORKSPACE", "/var/lib/cinemistou-bot/workspace")
        self.settings_path = settings_path or os.environ.get("AGY_SETTINGS", "/var/lib/cinemistou-bot/agy-settings.json")
        self.home_dir = home_dir or os.environ.get("HOME", "/var/lib/cinemistou-bot/home")
        self.sock_path = sock_path or os.environ.get("CINEMISTOU_SOCK_PATH", "/run/cinemistou-req/reqd.sock")
        self.timeout_sec = timeout_sec
        self.rpc_fn = rpc_fn
        self.run_fn = run_fn
        self.now_fn = now_fn
        self._alert_lock = threading.Lock()
        self._last_alert_ts = 0

    def _build_child_env(self, sender_id: str) -> dict[str, str]:
        # Allowlist-style child env: NEVER pass WHATSAPP_* secrets to agy/LLM.
        env: dict[str, str] = {}
        for key in _SAFE_ENV_PASSTHROUGH:
            val = os.environ.get(key)
            if val:
                env[key] = val
        env["HOME"] = self.home_dir
        env["CINEMISTOU_REQUESTER_ID"] = sender_id
        env["CINEMISTOU_SOCK_PATH"] = self.sock_path
        env["PERSONAL_MEMORY_DISABLE_HOOK"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def _build_cmd(self, prompt: str, conv_id: str | None) -> list[str]:
        cmd = [
            self.agy_bin,
            "--print",
            prompt,
            "--model",
            self.model,
            "--effort",
            self.effort,
            "--agent",
            self.agent,
            "--output-format",
            "json",
            "--settings",
            self.settings_path,
            "--disable-slash-commands",
            "--print-timeout",
            f"{self.timeout_sec}s",
            "--no-server",
        ]
        if conv_id:
            cmd.extend(["--conversation", conv_id])
        return cmd

    def _maybe_alert_admin(self, title: str, message: str) -> None:
        now = self.now_fn()
        with self._alert_lock:
            if (now - self._last_alert_ts) < ALERT_THROTTLE_SEC:
                return
            self._last_alert_ts = now
        try:
            self.rpc_fn("alert_admin", {"title": title, "message": message[:500]})
        except Exception:
            pass

    def run_turn(
        self,
        sender_id: str,
        user_text: str,
        conv_id: str | None = None,
        sender_name: str | None = None,
    ) -> tuple[str, str | None]:
        clean_name = _sanitize_user_name(sender_name)
        wrapped = _wrap_untrusted(user_text)
        prompt = f"Verified Cinemistou user: {clean_name}\n{wrapped}" if clean_name else wrapped
        env = self._build_child_env(sender_id)
        try:
            proc = self.run_fn(
                self._build_cmd(prompt, conv_id),
                env=env,
                cwd=self.workspace,
                timeout=self.timeout_sec + 15,
            )
        except subprocess.TimeoutExpired:
            return (
                "Désolé, la recherche a pris trop de temps. Peux-tu réessayer dans un instant ?",
                conv_id,
            )

        combined_err = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
        if proc.returncode != 0 and conv_id and not AUTH_QUOTA_RE.search(combined_err):
            # Stale/broken conversation ID: reset once and retry fresh.
            try:
                self.rpc_fn("session_reset", {"user_id": sender_id})
            except Exception:
                pass
            try:
                proc = self.run_fn(
                    self._build_cmd(prompt, None),
                    env=env,
                    cwd=self.workspace,
                    timeout=self.timeout_sec + 15,
                )
                combined_err = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
                conv_id = None
            except subprocess.TimeoutExpired:
                return (
                    "Désolé, la recherche a pris trop de temps. Peux-tu réessayer dans un instant ?",
                    None,
                )

        if proc.returncode != 0:
            if AUTH_QUOTA_RE.search(combined_err):
                self._maybe_alert_admin(
                    "Cinemistou Bot agy Auth/Quota",
                    combined_err[:300] or f"exit {proc.returncode}",
                )
            else:
                sys.stderr.write(f"[gateway] agy exit={proc.returncode}: {combined_err[:300]}\n")
            return (
                "Désolé, l'assistant est temporairement indisponible. Thomas a été prévenu.",
                conv_id,
            )

        envelope = _extract_json_object(proc.stdout or "")
        if envelope:
            new_conv = str(envelope.get("conversation_id") or conv_id or "").strip() or None
            reply = str(
                envelope.get("response")
                or envelope.get("text")
                or envelope.get("result")
                or ""
            ).strip()
        else:
            new_conv = conv_id
            reply = (proc.stdout or "").strip()

        if not reply:
            reply = "Je n'ai pas compris ta demande. Quel film ou série veux-tu ajouter sur Cinemistou ?"
        return reply, new_conv


class GatewayState:
    def __init__(
        self,
        *,
        verify_token: str,
        app_secret: str,
        adapter: WhatsAppCloudAdapter,
        runner: AgyRunner,
        rpc_fn: Callable[[str, dict[str, Any]], Any] = rpc_call,
        executor_workers: int = 4,
        admin_cors_origin: str = "",
    ) -> None:
        self.verify_token = verify_token
        self.app_secret = app_secret
        self.adapter = adapter
        self.runner = runner
        self.rpc_fn = rpc_fn
        self.admin_cors_origin = admin_cors_origin.strip().rstrip("/")
        self.executor = ThreadPoolExecutor(max_workers=executor_workers)
        self._user_locks_guard = threading.Lock()
        self._user_locks: dict[str, threading.Lock] = {}

    def _get_user_lock(self, user_id: str) -> threading.Lock:
        with self._user_locks_guard:
            lock = self._user_locks.get(user_id)
            if lock is None:
                lock = threading.Lock()
                self._user_locks[user_id] = lock
            return lock

    def handle_inbound_async(
        self,
        msg: InboundMessage,
        session: dict[str, Any],
        user_name: str | None = None,
    ) -> None:
        self.executor.submit(self._process_message, msg, session, user_name)

    def handle_onboarding_async(self, msg: InboundMessage) -> None:
        self.executor.submit(self._process_onboarding, msg)

    def _process_onboarding(self, msg: InboundMessage) -> None:
        lock = self._get_user_lock(msg.sender_id)
        with lock:
            try:
                res = self.rpc_fn(
                    "onboarding_step",
                    {"user_id": msg.sender_id, "text": msg.text},
                ) or {}
            except Exception as exc:
                sys.stderr.write(f"[gateway] onboarding_step RPC error for {msg.sender_id}: {exc}\n")
                return
            reply = str(res.get("reply") or "").strip()
            if not reply:
                return
            try:
                self.adapter.send_text(msg.sender_id, reply)
            except (BillingGuardrailError, MetaApiError) as exc:
                sys.stderr.write(f"[gateway] onboarding outbound blocked/failed for {msg.sender_id}: {exc}\n")
            except Exception as exc:
                sys.stderr.write(f"[gateway] onboarding outbound error for {msg.sender_id}: {exc}\n")

    def _process_message(
        self,
        msg: InboundMessage,
        session: dict[str, Any],
        user_name: str | None = None,
    ) -> None:
        lock = self._get_user_lock(msg.sender_id)
        with lock:
            try:
                latest_session = self.rpc_fn("session_get", {"user_id": msg.sender_id}) or session
            except Exception:
                latest_session = session
            conv_id = str(latest_session.get("conversation_id") or "").strip() or None
            reply, new_conv = self.runner.run_turn(
                msg.sender_id,
                msg.text,
                conv_id=conv_id,
                sender_name=user_name,
            )
            try:
                self.rpc_fn(
                    "session_update",
                    {
                        "user_id": msg.sender_id,
                        "conversation_id": new_conv,
                        "increment_turn": True,
                    },
                )
            except Exception as exc:
                sys.stderr.write(f"[gateway] session_update error: {exc}\n")
            try:
                self.adapter.send_text(msg.sender_id, reply)
            except (BillingGuardrailError, MetaApiError) as exc:
                sys.stderr.write(f"[gateway] outbound blocked/failed for {msg.sender_id}: {exc}\n")
            except Exception as exc:
                sys.stderr.write(f"[gateway] outbound error for {msg.sender_id}: {exc}\n")

    def poll_outbox_and_nudges(self) -> None:
        # 1. Deliver queued notifications (ready / approved / denied / failed).
        try:
            pending = self.rpc_fn("notifications_pending", {"limit": 20}) or []
        except Exception as exc:
            sys.stderr.write(f"[gateway] notifications_pending error: {exc}\n")
            pending = []

        for item in pending:
            notif_id = int(item.get("id") or 0)
            recipient = str(item.get("requester_id") or "")
            text = str(item.get("message_text") or "")
            err_str: str | None = None
            try:
                self.adapter.send_text(recipient, text)
            except (BillingGuardrailError, MetaApiError) as exc:
                err_str = str(exc)
            except Exception as exc:
                err_str = str(exc)
            try:
                self.rpc_fn("notification_done", {"id": notif_id, "error": err_str})
            except Exception as exc:
                sys.stderr.write(f"[gateway] notification_done error: {exc}\n")

        # 2. Send free hour-22 check-in nudge to keep 24h window open on long jobs.
        try:
            nudges = self.rpc_fn("nudges_due", {}) or []
        except Exception as exc:
            sys.stderr.write(f"[gateway] nudges_due error: {exc}\n")
            nudges = []

        for nudge in nudges:
            uid = str(nudge.get("user_id") or "")
            window_ts = int(nudge.get("last_user_msg_ts") or 0)
            titles = [str(t) for t in (nudge.get("titles") or []) if t]
            label = ", ".join(titles[:2]) or "ta demande"
            if len(titles) > 2:
                label += f" (+{len(titles) - 2})"
            text = (
                f"Petit point sur {label} : c'est toujours en cours de préparation. "
                "Réponds simplement « ok » si tu veux que je continue à te prévenir dès que c'est prêt."
            )
            try:
                self.adapter.send_text(uid, text)
            except (BillingGuardrailError, MetaApiError) as exc:
                sys.stderr.write(f"[gateway] hour-22 nudge blocked/failed for {uid}: {exc}\n")
            except Exception as exc:
                sys.stderr.write(f"[gateway] hour-22 nudge error for {uid}: {exc}\n")
            finally:
                try:
                    self.rpc_fn("nudge_sent", {"user_id": uid, "window_ts": window_ts})
                except Exception as exc:
                    sys.stderr.write(f"[gateway] nudge_sent error: {exc}\n")

    def shutdown(self) -> None:
        self.executor.shutdown(wait=False)


def _make_handler(state: GatewayState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "cinemistou-bot-gateway"
        timeout = 15

        def log_message(self, format: str, *args: object) -> None:
            # Never log query strings (hub.verify_token) or raw admin tokens.
            path = urllib.parse.urlsplit(self.path).path
            if path.startswith("/admin/action/"):
                path = "/admin/action/<redacted>"
            sys.stderr.write(f"[gateway] {self.command} {path}\n")

        def _admin_cors_headers(self, path: str) -> list[tuple[str, str]]:
            allowed = state.admin_cors_origin
            if not allowed or not path.startswith("/admin/action/"):
                return []
            headers = [("Vary", "Origin")]
            req_origin = (self.headers.get("Origin") or "").strip()
            if req_origin == allowed:
                headers.append(("Access-Control-Allow-Origin", allowed))
            return headers

        def _send(
            self,
            code: int,
            body: bytes,
            content_type: str,
            *,
            head_only: bool = False,
            extra_headers: tuple[tuple[str, str], ...] = (),
        ) -> None:
            path = urllib.parse.urlsplit(self.path).path
            self.send_response(code)
            if code != 204:
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
            no_store = "/webhook/" in path or "/admin/" in path
            self.send_header("Cache-Control", "no-store" if no_store else "public, max-age=300")
            for k, v in self._admin_cors_headers(path):
                self.send_header(k, v)
            for k, v in extra_headers:
                self.send_header(k, v)
            self.end_headers()
            if not head_only and code != 204:
                self.wfile.write(body)

        def _handle_get_or_head(self, *, head_only: bool) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"

            if path in _STATIC_PAGES:
                text, ctype = _STATIC_PAGES[path]
                self._send(200, text.encode("utf-8"), ctype, head_only=head_only)
                return

            if path == "/webhook/whatsapp" and not head_only:
                if not state.verify_token:
                    self._send(503, b"webhook not configured", "text/plain; charset=utf-8")
                    return
                qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                mode = (qs.get("hub.mode") or [""])[0]
                token = (qs.get("hub.verify_token") or [""])[0]
                challenge = (qs.get("hub.challenge") or [""])[0]
                if mode == "subscribe" and challenge and hmac.compare_digest(token, state.verify_token):
                    sys.stderr.write("[gateway] GET /webhook/whatsapp verified\n")
                    self._send(200, challenge.encode("utf-8"), "text/plain; charset=utf-8")
                    return
                sys.stderr.write("[gateway] GET /webhook/whatsapp rejected\n")
                self._send(403, b"forbidden", "text/plain; charset=utf-8")
                return

            # Strict POST-only for /admin/action/<token> (GET/HEAD always returns 404).
            self._send(404, b"not found", "text/plain; charset=utf-8", head_only=head_only)

        def do_GET(self) -> None:
            self._handle_get_or_head(head_only=False)

        def do_HEAD(self) -> None:
            self._handle_get_or_head(head_only=True)

        def do_OPTIONS(self) -> None:
            path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
            if not ADMIN_TOKEN_RE.match(path):
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            allowed = state.admin_cors_origin
            req_origin = (self.headers.get("Origin") or "").strip()
            if not allowed or req_origin != allowed:
                self._send(403, b"forbidden", "text/plain; charset=utf-8")
                return
            self._send(
                204,
                b"",
                "text/plain; charset=utf-8",
                extra_headers=(
                    ("Access-Control-Allow-Methods", "POST, OPTIONS"),
                    ("Access-Control-Allow-Headers", "Content-Type"),
                    ("Access-Control-Max-Age", "86400"),
                ),
            )

        def _read_request_body(self) -> tuple[int | None, bytes]:
            te_headers = self.headers.get_all("Transfer-Encoding") or []
            cl_headers = self.headers.get_all("Content-Length") or []
            if te_headers:
                if cl_headers:
                    return 400, b""
                encodings = [
                    part.strip().lower()
                    for hdr in te_headers
                    for part in hdr.split(",")
                    if part.strip()
                ]
                if encodings != ["chunked"]:
                    return 400, b""
                buf = bytearray()
                while True:
                    size_line = self.rfile.readline(128)
                    if not size_line or not size_line.endswith(b"\n"):
                        return 400, b""
                    size_token = size_line.split(b";", 1)[0].strip()
                    if not re.fullmatch(rb"[0-9A-Fa-f]+", size_token):
                        return 400, b""
                    chunk_len = int(size_token, 16)
                    if chunk_len == 0:
                        # Consume bounded trailing headers up to empty line.
                        trailer_lines = 0
                        trailer_bytes = 0
                        while True:
                            trailer = self.rfile.readline(4096)
                            if not trailer:
                                return 400, b""
                            if not trailer.endswith(b"\n"):
                                return 400, b""
                            if trailer in (b"\r\n", b"\n"):
                                break
                            trailer_lines += 1
                            trailer_bytes += len(trailer)
                            if trailer_lines > 64 or trailer_bytes > 8192:
                                return 400, b""
                        return None, bytes(buf)
                    if len(buf) + chunk_len > MAX_BODY_BYTES:
                        return 413, b""
                    chunk = self.rfile.read(chunk_len)
                    if len(chunk) != chunk_len:
                        return 400, b""
                    buf.extend(chunk)
                    crlf = self.rfile.readline(4)
                    if crlf not in (b"\r\n", b"\n"):
                        return 400, b""

            if not cl_headers:
                return None, b""
            if len(cl_headers) != 1:
                return 400, b""
            cl_raw = cl_headers[0].strip()
            if not re.fullmatch(r"[0-9]+", cl_raw):
                return 400, b""
            length = int(cl_raw)
            if length > MAX_BODY_BYTES:
                return 413, b""
            raw = self.rfile.read(length) if length > 0 else b""
            if len(raw) != length:
                return 400, b""
            return None, raw

        def do_POST(self) -> None:
            path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"

            # 1. Single-use ntfy admin approval action endpoint.
            m = ADMIN_TOKEN_RE.match(path)
            if m:
                token = m.group(1)
                try:
                    res = state.rpc_fn("approval_action", {"token": token}) or {}
                except Exception as exc:
                    sys.stderr.write(f"[gateway] approval_action error: {exc}\n")
                    self._send(500, b'{"ok":false}', "application/json; charset=utf-8")
                    return
                if not res.get("ok"):
                    if res.get("request_id"):
                        body = json.dumps(
                            {"ok": False, "request_id": res["request_id"]},
                            ensure_ascii=False,
                        ).encode("utf-8")
                        self._send(500, body, "application/json; charset=utf-8")
                    elif res.get("approval_id"):
                        body = json.dumps(
                            {"ok": False, "approval_id": res["approval_id"]},
                            ensure_ascii=False,
                        ).encode("utf-8")
                        self._send(500, body, "application/json; charset=utf-8")
                    else:
                        self._send(404, b"not found", "text/plain; charset=utf-8")
                    return
                body = json.dumps(res, ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
                return

            if path != "/webhook/whatsapp":
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return

            if not state.app_secret:
                self._send(503, b"hmac not configured", "text/plain; charset=utf-8")
                return
            err_code, raw = self._read_request_body()
            if err_code == 413:
                self._send(413, b"payload too large", "text/plain; charset=utf-8")
                return
            if err_code is not None:
                self._send(err_code, b"bad request body", "text/plain; charset=utf-8")
                return
            sig = self.headers.get("X-Hub-Signature-256") or ""
            if not verify_signature(raw, sig, state.app_secret):
                sys.stderr.write("[gateway] POST /webhook/whatsapp bad signature\n")
                self._send(403, b"invalid signature", "text/plain; charset=utf-8")
                return

            try:
                payload = json.loads(raw.decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send(400, b"invalid json", "text/plain; charset=utf-8")
                return

            msgs = parse_webhook_messages(payload)
            for msg in msgs:
                try:
                    gate = state.rpc_fn(
                        "inbound_message",
                        {"wamid": msg.wamid, "user_id": msg.sender_id},
                    ) or {}
                except Exception as exc:
                    sys.stderr.write(f"[gateway] inbound_message RPC error: {exc}\n")
                    continue
                if gate.get("duplicate"):
                    continue
                if not gate.get("allowed"):
                    state.handle_onboarding_async(msg)
                    continue
                state.handle_inbound_async(
                    msg,
                    gate.get("session") or {},
                    user_name=(gate.get("user") or {}).get("name"),
                )

            # Return 200 OK immediately (<250ms) while agy runs asynchronously.
            self._send(200, b'{"status":"ok"}', "application/json; charset=utf-8")

    return Handler


class _DaemonThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True


def create_server(host: str, port: int, state: GatewayState) -> ThreadingHTTPServer:
    return _DaemonThreadingHTTPServer((host, port), _make_handler(state))


def _build_default_state() -> GatewayState:
    verify_token = os.environ.get("WHATSAPP_VERIFY_TOKEN", "").strip()
    app_secret = os.environ.get("WHATSAPP_APP_SECRET", "").strip()
    access_token = os.environ.get("WHATSAPP_ACCESS_TOKEN", "").strip()
    phone_number_id = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "").strip()

    def _get_last_user_msg_ts(uid: str) -> int | None:
        sess = rpc_call("session_get", {"user_id": uid})
        if not sess:
            return None
        ts = sess.get("last_user_msg_ts")
        return int(ts) if ts is not None else None

    def _alert_admin(title: str, message: str) -> None:
        rpc_call("alert_admin", {"title": title, "message": message})

    adapter = WhatsAppCloudAdapter(
        access_token=access_token,
        phone_number_id=phone_number_id,
        quota_reserve_fn=lambda: rpc_call("quota_reserve_outbound", {}),
        get_last_user_msg_ts_fn=_get_last_user_msg_ts,
        alert_admin_fn=_alert_admin,
    )
    runner = AgyRunner()
    admin_cors_origin = os.environ.get("ADMIN_CORS_ORIGIN", "").strip().rstrip("/")
    return GatewayState(
        verify_token=verify_token,
        app_secret=app_secret,
        adapter=adapter,
        runner=runner,
        rpc_fn=rpc_call,
        admin_cors_origin=admin_cors_origin,
    )


def main() -> int:
    host = os.environ.get("GATEWAY_HOST", "127.0.0.1")
    port = int(os.environ.get("GATEWAY_PORT", "8788"))
    poll_sec = max(5, int(os.environ.get("GATEWAY_OUTBOX_POLL_SEC", "20")))

    state = _build_default_state()
    server = create_server(host, port, state)
    stop_event = threading.Event()

    def _poller() -> None:
        while not stop_event.is_set():
            try:
                state.poll_outbox_and_nudges()
            except Exception as exc:
                sys.stderr.write(f"[gateway] poller error: {exc}\n")
            stop_event.wait(poll_sec)

    poller_thread = threading.Thread(target=_poller, daemon=True, name="outbox-poller")
    poller_thread.start()

    def _shutdown(signum: int, _frame: Any) -> None:
        sys.stderr.write(f"[gateway] stopping (signal {signum})\n")
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    configured = bool(state.verify_token and state.app_secret and state.adapter.access_token and state.adapter.phone_number_id)
    sys.stderr.write(
        f"[gateway] listening on {host}:{port} (whatsapp_configured={configured})\n"
    )
    try:
        server.serve_forever()
    finally:
        stop_event.set()
        state.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
