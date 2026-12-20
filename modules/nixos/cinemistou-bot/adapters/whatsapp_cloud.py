#!/usr/bin/env python3
"""Official Meta WhatsApp Cloud API adapter with hard €0.00 billing guardrails.

Guardrails enforced in code:
1. Hard-forbid `type: "template"` (and any `template` payload key) so paid template
   conversations can NEVER be initiated.
2. Enforce Meta's 24h free customer service window (<23h55m since last user message).
3. Enforce a monthly outbound hard cap (900/month via SQLite atomic counter + ntfy alerts).
4. Execute strictly 1 HTTP POST per send with zero retries on Meta Error 131042 or any 4xx.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from adapters.base import (
    BillingGuardrailError,
    InboundMessage,
    ListRow,
    MetaApiError,
    QuotaExceededError,
    ReplyButton,
    WindowExpiredError,
)
from db import normalize_phone_id

GRAPH_API_VERSION = "v22.0"
WINDOW_LIMIT_SEC = 23 * 3600 + 55 * 60
ALLOWED_OUTBOUND_TYPES = frozenset({"text", "interactive"})
META_ERROR_BILLING_ELIGIBILITY = 131042
NON_RETRYABLE_META_ERRORS = frozenset(
    {131042, 131047, 131026, 131031, 131051, 131056, 130429, 190}
)
ALERT_THROTTLE_SEC = 3600

_MD_LINK_RE = re.compile(r"\[([^\[\]\n]+)\]\((https?://[^\s()]+)\)")
_URL_RE = re.compile(r"https?://\S+")
_MD_HEADING_RE = re.compile(r"^[ \t]*#{1,6}[ \t]+(.+?)[ \t]*#*$", re.MULTILINE)
_MD_BOLD_RE = re.compile(r"\*\*([^*\n]+?)\*\*")
_MD_UNDER_BOLD_RE = re.compile(r"__([^_\n]+?)__")
_MULTI_NL_RE = re.compile(r"\n{3,}")


def format_for_whatsapp(text: str) -> str:
    """Convert standard Markdown bold/links/headings to WhatsApp formatting safely."""
    out = (text or "").replace("\r\n", "\n")

    # 1. Convert Markdown links to plain URL or 'label (url)'.
    def _replace_link(match: re.Match[str]) -> str:
        label = match.group(1).strip()
        url = match.group(2).strip()
        if label == url:
            return url
        return f"{label} ({url})"

    out = _MD_LINK_RE.sub(_replace_link, out)

    # 2. Protect bare URLs so inline emphasis rules never touch '__' or '*' in URLs.
    urls: list[str] = []

    def _stash_url(match: re.Match[str]) -> str:
        token = f"\x00WAURL{len(urls)}\x00"
        urls.append(match.group(0))
        return token

    out = _URL_RE.sub(_stash_url, out)

    # 3. Convert headings to *bold* lines, stripping inner Markdown bold markers.
    def _replace_heading(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        inner = _MD_BOLD_RE.sub(r"\1", inner)
        inner = _MD_UNDER_BOLD_RE.sub(r"\1", inner)
        return f"*{inner}*"

    out = _MD_HEADING_RE.sub(_replace_heading, out)

    # 4. Convert **bold** and __bold__ to WhatsApp single *bold*.
    out = _MD_BOLD_RE.sub(r"*\1*", out)
    out = _MD_UNDER_BOLD_RE.sub(r"*\1*", out)

    # 5. Restore protected URLs and collapse excessive blank lines.
    for idx, url in enumerate(urls):
        out = out.replace(f"\x00WAURL{idx}\x00", url)
    out = _MULTI_NL_RE.sub("\n\n", out)
    return out


def verify_signature(raw_body: bytes, header_sig: str, app_secret: str) -> bool:
    """Verify Meta X-Hub-Signature-256 HMAC over raw request bytes (fail-closed)."""
    if not app_secret or not header_sig or not header_sig.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(
        app_secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(header_sig, expected)


def parse_webhook_messages(payload: dict[str, Any]) -> list[InboundMessage]:
    """Extract supported user messages from a Meta WhatsApp webhook payload."""
    messages: list[InboundMessage] = []
    if not isinstance(payload, dict):
        return messages
    for entry in payload.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        for change in entry.get("changes") or []:
            if not isinstance(change, dict):
                continue
            value = change.get("value") or {}
            if not isinstance(value, dict):
                continue
            # Status callbacks (sent/delivered/read) carry no `messages`.
            for msg in value.get("messages") or []:
                if not isinstance(msg, dict):
                    continue
                wamid = str(msg.get("id") or "").strip()
                raw_from = str(msg.get("from") or "").strip()
                if not wamid or not raw_from:
                    continue
                sender_id = normalize_phone_id(raw_from)
                try:
                    ts = int(msg.get("timestamp") or time.time())
                except (ValueError, TypeError):
                    ts = int(time.time())
                mtype = str(msg.get("type") or "")
                text = ""
                interactive_id: str | None = None
                if mtype == "text":
                    text_obj = msg.get("text") or {}
                    text = str(text_obj.get("body") or "").strip()
                elif mtype == "interactive":
                    inter = msg.get("interactive") or {}
                    itype = str(inter.get("type") or "")
                    if itype == "button_reply":
                        br = inter.get("button_reply") or {}
                        interactive_id = str(br.get("id") or "").strip() or None
                        text = str(br.get("title") or interactive_id or "").strip()
                    elif itype == "list_reply":
                        lr = inter.get("list_reply") or {}
                        interactive_id = str(lr.get("id") or "").strip() or None
                        text = str(lr.get("title") or interactive_id or "").strip()
                else:
                    # Skip unsupported media/reaction/location events cleanly.
                    continue

                if not text:
                    continue
                messages.append(
                    InboundMessage(
                        wamid=wamid,
                        sender_id=sender_id,
                        text=text,
                        timestamp=ts,
                        interactive_id=interactive_id,
                    )
                )
    return messages


def _default_http_post(
    url: str,
    headers: dict[str, str],
    body_bytes: bytes,
    timeout: float,
) -> tuple[int, str]:
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        return int(exc.code), err_body


def _parse_meta_error(body_text: str) -> tuple[int | None, str]:
    try:
        parsed = json.loads(body_text or "{}")
    except json.JSONDecodeError:
        return None, (body_text or "invalid_error_json")[:300]
    err = parsed.get("error") if isinstance(parsed, dict) else None
    if isinstance(err, dict):
        raw_code = err.get("code")
        code = int(raw_code) if isinstance(raw_code, int) or (isinstance(raw_code, str) and raw_code.isdigit()) else None
        msg = str(err.get("message") or err.get("error_user_msg") or "unknown_meta_error")[:300]
        return code, msg
    return None, (body_text or "unknown_meta_error")[:300]


class WhatsAppCloudAdapter:
    def __init__(
        self,
        *,
        access_token: str,
        phone_number_id: str,
        quota_reserve_fn: Callable[[], dict[str, Any]],
        get_last_user_msg_ts_fn: Callable[[str], int | None],
        alert_admin_fn: Callable[[str, str], None] | None = None,
        http_post_fn: Callable[[str, dict[str, str], bytes, float], tuple[int, str]] = _default_http_post,
        now_fn: Callable[[], int] = lambda: int(time.time()),
        timeout: float = 20.0,
    ) -> None:
        self.access_token = access_token
        self.phone_number_id = phone_number_id
        self.quota_reserve_fn = quota_reserve_fn
        self.get_last_user_msg_ts_fn = get_last_user_msg_ts_fn
        self.alert_admin_fn = alert_admin_fn
        self.http_post_fn = http_post_fn
        self.now_fn = now_fn
        self.timeout = timeout
        self._alert_lock = threading.Lock()
        self._last_billing_alert_ts = 0

    def _alert_131042_once(self, message: str) -> None:
        if not self.alert_admin_fn:
            return
        now = self.now_fn()
        with self._alert_lock:
            if (now - self._last_billing_alert_ts) < ALERT_THROTTLE_SEC:
                return
            self._last_billing_alert_ts = now
        try:
            self.alert_admin_fn(
                "Cinemistou WA Billing Error 131042",
                f"Meta returned 131042 (no retry performed): {message}",
            )
        except Exception:
            pass

    def _enforce_guardrails(self, recipient_id: str, payload: dict[str, Any]) -> None:
        # 1. Hard-forbid templates anywhere in the payload.
        msg_type = str(payload.get("type") or "").strip().lower()
        if msg_type == "template" or any(str(k).strip().lower() == "template" for k in payload.keys()):
            raise BillingGuardrailError("Template messages are hard-forbidden (€0.00 billing guardrail)")

        # 2. Strict outbound type allowlist.
        if msg_type not in ALLOWED_OUTBOUND_TYPES:
            raise BillingGuardrailError(f"Disallowed outbound WhatsApp message type: {msg_type!r}")

        # 3. Strict 24h free customer service window (<23h55m margin).
        now = self.now_fn()
        last_ts = self.get_last_user_msg_ts_fn(recipient_id)
        if last_ts is None:
            raise WindowExpiredError(f"No inbound message window recorded for {recipient_id}")
        age = now - int(last_ts)
        if age < -30 or age >= WINDOW_LIMIT_SEC:
            raise WindowExpiredError(
                f"Free 24h service window expired for {recipient_id} (age={age}s)"
            )

        # 4. Hard monthly outbound cap (900/month via atomic SQLite counter).
        quota = self.quota_reserve_fn() or {}
        if not quota.get("allowed"):
            raise QuotaExceededError(
                f"Monthly WhatsApp outbound cap reached ({quota.get('count')}/{quota.get('hard_cap')})"
            )

    def _send_raw(self, recipient_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.access_token or not self.phone_number_id:
            raise RuntimeError("WhatsApp Cloud API credentials are not configured")

        uid = normalize_phone_id(recipient_id)
        self._enforce_guardrails(uid, payload)

        wire_body = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": uid.lstrip("+"),
            **payload,
        }
        url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{self.phone_number_id}/messages"
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }
        body_bytes = json.dumps(wire_body, ensure_ascii=False).encode("utf-8")

        # Strictly 1 HTTP POST — ZERO retries.
        status, resp_text = self.http_post_fn(url, headers, body_bytes, self.timeout)
        if 200 <= status < 300:
            try:
                return json.loads(resp_text or "{}")
            except json.JSONDecodeError:
                return {"raw": resp_text}

        err_code, err_msg = _parse_meta_error(resp_text)
        sys.stderr.write(
            f"[whatsapp_cloud] outbound failed HTTP {status} code={err_code} (no retry): {err_msg}\n"
        )
        if err_code == META_ERROR_BILLING_ELIGIBILITY:
            self._alert_131042_once(err_msg)
        if err_code in NON_RETRYABLE_META_ERRORS or (400 <= status < 500):
            raise MetaApiError(status, err_code, err_msg)
        raise MetaApiError(status, err_code, err_msg)

    def send_text(self, recipient_id: str, text: str) -> dict[str, Any]:
        clean = format_for_whatsapp(text).strip()
        if not clean:
            raise ValueError("Refusing to send empty WhatsApp text")
        if len(clean) > 3800:
            clean = clean[:3797].rstrip() + "..."
        payload = {
            "type": "text",
            "text": {
                "preview_url": "https://www.imdb.com/" in clean,
                "body": clean,
            },
        }
        return self._send_raw(recipient_id, payload)

    def send_buttons(
        self,
        recipient_id: str,
        body: str,
        buttons: list[ReplyButton],
    ) -> dict[str, Any]:
        if not (1 <= len(buttons) <= 3):
            raise ValueError("WhatsApp reply buttons require 1..3 buttons")
        payload = {
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": format_for_whatsapp(body)[:1024]},
                "action": {
                    "buttons": [
                        {
                            "type": "reply",
                            "reply": {
                                "id": str(b.id)[:256],
                                "title": str(b.title)[:20],
                            },
                        }
                        for b in buttons
                    ]
                },
            },
        }
        return self._send_raw(recipient_id, payload)

    def send_list(
        self,
        recipient_id: str,
        body: str,
        button_label: str,
        rows: list[ListRow],
    ) -> dict[str, Any]:
        if not (1 <= len(rows) <= 10):
            raise ValueError("WhatsApp interactive list requires 1..10 rows")
        payload = {
            "type": "interactive",
            "interactive": {
                "type": "list",
                "body": {"text": format_for_whatsapp(body)[:1024]},
                "action": {
                    "button": (button_label or "Choisir")[:20],
                    "sections": [
                        {
                            "title": "Options",
                            "rows": [
                                {
                                    "id": str(r.id)[:256],
                                    "title": str(r.title)[:24],
                                    **({"description": str(r.description)[:72]} if r.description else {}),
                                }
                                for r in rows
                            ],
                        }
                    ],
                },
            },
        }
        return self._send_raw(recipient_id, payload)
