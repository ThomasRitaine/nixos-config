#!/usr/bin/env python3
"""SQLite WAL state store for Cinemistou request bot."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = "/home/app-manager/applications/cinemistou/req-bot/state.db"
ACTIVE_STATUSES = (
    "awaiting_approval",
    "approved",
    "queued",
    "downloading",
    "processing",
    "uploading",
)
SESSION_IDLE_RESET_SEC = 48 * 3600
SESSION_MAX_TURNS = 30
_PHONE_CHARS_RE = re.compile(r"^[\d+\s().-]+$")
_PHONE_STRIP_RE = re.compile(r"[\s().-]+")


def normalize_phone_id(raw: str) -> str:
    """Normalize phone-like IDs to E.164 ('+33612345678') while preserving labels ('admin', 'alice')."""
    text = (raw or "").strip()
    if not text or not _PHONE_CHARS_RE.match(text):
        return text
    digits = re.sub(r"\D", "", text)
    if len(digits) < 7:
        return text
    compact = _PHONE_STRIP_RE.sub("", text)
    if compact.startswith("00"):
        return "+" + compact[2:]
    if compact.startswith("+"):
        return compact
    return "+" + compact


def _utc_year_month(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y-%m")


def _utc_day(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y-%m-%d")


_ONBOARDING_COLUMNS = frozenset(
    {
        "state",
        "pending_email",
        "matched_jf_id",
        "matched_jf_name",
        "needs_jfa_update",
        "otp_hash",
        "otp_expires_at",
        "otp_attempts",
        "resend_count",
        "last_otp_sent_at",
        "reply_count_24h",
        "window_start_ts",
    }
)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class StateDB:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path or os.environ.get("CINEMISTOU_DB_PATH", DEFAULT_DB_PATH))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(
            str(self.path),
            timeout=15.0,
            check_same_thread=False,
            isolation_level=None,
        )
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self.conn.executescript(
                """
                PRAGMA busy_timeout=15000;
                PRAGMA journal_mode=WAL;
                PRAGMA foreign_keys=ON;

                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    channel TEXT NOT NULL,
                    name TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS candidates (
                    token TEXT PRIMARY KEY,
                    requester_id TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    external_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    year INTEGER,
                    original_lang TEXT,
                    requested_lang TEXT NOT NULL,
                    season_number INTEGER,
                    seasons_count INTEGER NOT NULL DEFAULT 1,
                    episode_count INTEGER NOT NULL DEFAULT 1,
                    requires_approval INTEGER NOT NULL DEFAULT 0,
                    arr_id INTEGER,
                    candidate_json TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    media_type TEXT NOT NULL,
                    external_id INTEGER NOT NULL,
                    arr_id INTEGER,
                    title TEXT NOT NULL,
                    year INTEGER,
                    original_lang TEXT,
                    requested_lang TEXT NOT NULL,
                    season_number INTEGER,
                    status TEXT NOT NULL,
                    torrent_hash TEXT,
                    candidate_json TEXT NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS request_subscribers (
                    request_id INTEGER NOT NULL REFERENCES requests(id) ON DELETE CASCADE,
                    requester_id TEXT NOT NULL,
                    notified_at INTEGER,
                    PRIMARY KEY (request_id, requester_id)
                );

                CREATE TABLE IF NOT EXISTS approval_tokens (
                    token_hash TEXT PRIMARY KEY,
                    request_id INTEGER NOT NULL REFERENCES requests(id) ON DELETE CASCADE,
                    action TEXT NOT NULL CHECK (action IN ('approve', 'deny')),
                    expires_at INTEGER NOT NULL,
                    consumed_at INTEGER
                );

                CREATE TABLE IF NOT EXISTS processed_wamids (
                    wamid TEXT PRIMARY KEY,
                    received_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS chat_sessions (
                    user_id TEXT PRIMARY KEY,
                    conversation_id TEXT,
                    last_user_msg_ts INTEGER NOT NULL,
                    last_active_ts INTEGER NOT NULL,
                    turn_count INTEGER NOT NULL DEFAULT 0,
                    nudge_sent_for_window_ts INTEGER
                );

                CREATE TABLE IF NOT EXISTS outbound_monthly_quota (
                    year_month TEXT PRIMARY KEY,
                    sent_count INTEGER NOT NULL DEFAULT 0,
                    warn_800_sent INTEGER NOT NULL DEFAULT 0,
                    cap_900_sent INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS outbound_notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    requester_id TEXT NOT NULL,
                    request_id INTEGER,
                    kind TEXT NOT NULL,
                    message_text TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    sent_at INTEGER,
                    error TEXT
                );

                CREATE TABLE IF NOT EXISTS onboarding_sessions (
                    user_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    pending_email TEXT,
                    matched_jf_id TEXT,
                    matched_jf_name TEXT,
                    needs_jfa_update INTEGER NOT NULL DEFAULT 0,
                    otp_hash TEXT,
                    otp_expires_at INTEGER,
                    otp_attempts INTEGER NOT NULL DEFAULT 0,
                    resend_count INTEGER NOT NULL DEFAULT 0,
                    last_otp_sent_at INTEGER,
                    reply_count_24h INTEGER NOT NULL DEFAULT 0,
                    window_start_ts INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS onboarding_daily_stats (
                    day_utc TEXT PRIMARY KEY,
                    new_senders_count INTEGER NOT NULL DEFAULT 0,
                    flood_alert_sent INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS onboarding_approvals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    jf_id TEXT NOT NULL,
                    jf_name TEXT NOT NULL,
                    pending_email TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS onboarding_approval_tokens (
                    token_hash TEXT PRIMARY KEY,
                    approval_id INTEGER NOT NULL REFERENCES onboarding_approvals(id) ON DELETE CASCADE,
                    action TEXT NOT NULL CHECK (action IN ('approve', 'deny')),
                    expires_at INTEGER NOT NULL,
                    consumed_at INTEGER
                );

                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts INTEGER NOT NULL,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL,
                    details_json TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_candidates_expires ON candidates(expires_at);
                CREATE INDEX IF NOT EXISTS idx_requests_status ON requests(status);
                CREATE INDEX IF NOT EXISTS idx_approval_req ON approval_tokens(request_id);
                CREATE INDEX IF NOT EXISTS idx_onboarding_approval_user ON onboarding_approvals(user_id, status);
                CREATE INDEX IF NOT EXISTS idx_onboarding_approval_tok ON onboarding_approval_tokens(approval_id);
                CREATE INDEX IF NOT EXISTS idx_outbox_pending ON outbound_notifications(sent_at, id);
                """
            )
            # In-place migration for existing DBs created before onboarding columns existed.
            cols = {
                str(r["name"])
                for r in self.conn.execute("PRAGMA table_info(users)").fetchall()
            }
            if "jellyfin_user_id" not in cols:
                self.conn.execute("ALTER TABLE users ADD COLUMN jellyfin_user_id TEXT")
            if "email" not in cols:
                self.conn.execute("ALTER TABLE users ADD COLUMN email TEXT")
            self.conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_users_jellyfin_user_id_unique
                    ON users(jellyfin_user_id)
                    WHERE jellyfin_user_id IS NOT NULL AND jellyfin_user_id != ''
                """
            )

    def audit(self, actor: str, action: str, details: dict[str, Any] | None = None) -> None:
        now = int(time.time())
        with self._lock:
            self.conn.execute(
                "INSERT INTO audit_log (ts, actor, action, details_json) VALUES (?, ?, ?, ?)",
                (now, actor, action, json.dumps(details or {}, ensure_ascii=False)),
            )

    # --- Users ---

    def add_user(
        self,
        user_id: str,
        name: str,
        channel: str = "wa",
        *,
        jellyfin_user_id: str | None = None,
        email: str | None = None,
    ) -> dict[str, Any]:
        uid = normalize_phone_id(user_id)
        now = int(time.time())
        clean_email = email.strip().lower() if email else None
        clean_jf_id = jellyfin_user_id.strip() if jellyfin_user_id else None
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO users (user_id, channel, name, created_at, jellyfin_user_id, email)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    channel = excluded.channel,
                    name = excluded.name,
                    jellyfin_user_id = COALESCE(excluded.jellyfin_user_id, users.jellyfin_user_id),
                    email = COALESCE(excluded.email, users.email)
                """,
                (uid, channel, name, now, clean_jf_id, clean_email),
            )
            row = self.conn.execute(
                "SELECT user_id, channel, name, created_at, jellyfin_user_id, email FROM users WHERE user_id = ?",
                (uid,),
            ).fetchone()
        return dict(row)

    def remove_user(self, user_id: str) -> bool:
        uid = normalize_phone_id(user_id)
        with self._lock:
            cur = self.conn.execute("DELETE FROM users WHERE user_id = ?", (uid,))
            return cur.rowcount > 0

    def list_users(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT user_id, channel, name, created_at, jellyfin_user_id, email FROM users ORDER BY created_at, user_id"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        uid = normalize_phone_id(user_id)
        with self._lock:
            row = self.conn.execute(
                "SELECT user_id, channel, name, created_at, jellyfin_user_id, email FROM users WHERE user_id = ?",
                (uid,),
            ).fetchone()
        return dict(row) if row else None

    def get_user_by_jellyfin_id(self, jellyfin_user_id: str) -> dict[str, Any] | None:
        jf_id = (jellyfin_user_id or "").strip()
        if not jf_id:
            return None
        with self._lock:
            row = self.conn.execute(
                "SELECT user_id, channel, name, created_at, jellyfin_user_id, email FROM users WHERE jellyfin_user_id = ? LIMIT 1",
                (jf_id,),
            ).fetchone()
        return dict(row) if row else None

    # --- Candidates ---

    def mint_candidates(
        self,
        *,
        requester_id: str,
        media_type: str,
        external_id: int,
        arr_id: int | None,
        title: str,
        year: int | None,
        original_lang: str,
        requested_lang: str,
        season_number: int | None,
        seasons_count: int,
        candidates: list[dict[str, Any]],
        ttl_sec: int = 1800,
    ) -> list[str]:
        uid = normalize_phone_id(requester_id)
        now = int(time.time())
        expires_at = now + ttl_sec
        tokens: list[str] = []
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                self.conn.execute("DELETE FROM candidates WHERE expires_at <= ?", (now,))
                for cand in candidates:
                    token = f"cand_{secrets.token_hex(6)}"
                    self.conn.execute(
                        """
                        INSERT INTO candidates (
                            token, requester_id, media_type, external_id, title, year,
                            original_lang, requested_lang, season_number, seasons_count,
                            episode_count, requires_approval, arr_id, candidate_json,
                            created_at, expires_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            token,
                            uid,
                            media_type,
                            external_id,
                            title,
                            year,
                            original_lang,
                            requested_lang,
                            season_number,
                            seasons_count,
                            int(cand.get("episode_count") or 1),
                            1 if cand.get("requires_approval") else 0,
                            arr_id,
                            json.dumps(cand, ensure_ascii=False),
                            now,
                            expires_at,
                        ),
                    )
                    tokens.append(token)
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
        return tokens

    def get_candidate(
        self,
        token: str,
        requester_id: str,
        *,
        allow_admin_override: bool = False,
        now: int | None = None,
    ) -> dict[str, Any] | None:
        uid = normalize_phone_id(requester_id)
        ts = int(time.time()) if now is None else now
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM candidates WHERE token = ?",
                (token,),
            ).fetchone()
        if not row:
            return None
        if int(row["expires_at"]) <= ts:
            return None
        if not allow_admin_override and row["requester_id"] != uid:
            return None
        data = dict(row)
        data["candidate"] = json.loads(data.pop("candidate_json"))
        data["requires_approval"] = bool(data["requires_approval"])
        return data

    # --- Requests & Deduplication ---

    def find_active_duplicate(
        self,
        media_type: str,
        external_id: int,
        season_number: int | None,
        requested_lang: str,
        episode_number: int | None = None,
    ) -> dict[str, Any] | None:
        placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
        params: list[Any] = [media_type, external_id, requested_lang, *ACTIVE_STATUSES]
        if season_number is None:
            season_clause = "season_number IS NULL"
        else:
            season_clause = "season_number = ?"
            params.insert(2, season_number)
        query = (
            f"SELECT * FROM requests "
            f"WHERE media_type = ? AND external_id = ? AND {season_clause} "
            f"AND requested_lang = ? AND status IN ({placeholders}) "
            f"ORDER BY id DESC"
        )
        with self._lock:
            rows = self.conn.execute(query, params).fetchall()
        for row in rows:
            decoded = self._decode_request(row)
            target = (decoded.get("candidate") or {}).get("_target") or {}
            existing_ep = target.get("episode_number")
            if existing_ep is None or existing_ep == episode_number:
                return decoded
        return None

    def create_request(
        self,
        *,
        requester_id: str,
        media_type: str,
        external_id: int,
        arr_id: int | None,
        title: str,
        year: int | None,
        original_lang: str,
        requested_lang: str,
        season_number: int | None,
        status: str,
        candidate: dict[str, Any],
        torrent_hash: str | None = None,
    ) -> dict[str, Any]:
        uid = normalize_phone_id(requester_id)
        now = int(time.time())
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.execute(
                    """
                    INSERT INTO requests (
                        media_type, external_id, arr_id, title, year, original_lang,
                        requested_lang, season_number, status, torrent_hash,
                        candidate_json, retry_count, error, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, ?)
                    """,
                    (
                        media_type,
                        external_id,
                        arr_id,
                        title,
                        year,
                        original_lang,
                        requested_lang,
                        season_number,
                        status,
                        torrent_hash,
                        json.dumps(candidate, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                req_id = int(cur.lastrowid)
                self.conn.execute(
                    "INSERT OR IGNORE INTO request_subscribers (request_id, requester_id) VALUES (?, ?)",
                    (req_id, uid),
                )
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
        return self.get_request(req_id)  # type: ignore[return-value]

    def subscribe_requester(self, request_id: int, requester_id: str) -> None:
        uid = normalize_phone_id(requester_id)
        with self._lock:
            self.conn.execute(
                "INSERT OR IGNORE INTO request_subscribers (request_id, requester_id) VALUES (?, ?)",
                (request_id, uid),
            )

    def get_request(self, request_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
            if not row:
                return None
            subs = self.conn.execute(
                "SELECT requester_id FROM request_subscribers WHERE request_id = ?",
                (request_id,),
            ).fetchall()
        out = self._decode_request(row)
        out["subscribers"] = [s["requester_id"] for s in subs]
        return out

    def update_request(
        self,
        request_id: int,
        *,
        status: str | None = None,
        torrent_hash: str | None = None,
        error: str | None = None,
        candidate: dict[str, Any] | None = None,
        increment_retry: bool = False,
    ) -> dict[str, Any] | None:
        now = int(time.time())
        fields: list[str] = ["updated_at = ?"]
        vals: list[Any] = [now]
        if status is not None:
            fields.append("status = ?")
            vals.append(status)
        if torrent_hash is not None:
            fields.append("torrent_hash = ?")
            vals.append(torrent_hash)
        if error is not None:
            fields.append("error = ?")
            vals.append(error)
        if candidate is not None:
            fields.append("candidate_json = ?")
            vals.append(json.dumps(candidate, ensure_ascii=False))
        if increment_retry:
            fields.append("retry_count = retry_count + 1")
        vals.append(request_id)
        with self._lock:
            self.conn.execute(
                f"UPDATE requests SET {', '.join(fields)} WHERE id = ?",
                vals,
            )
        return self.get_request(request_id)

    def retry_request(self, request_id: int) -> dict[str, Any]:
        """Atomically reset a failed or stuck-processing request back to downloading."""
        now = int(time.time())
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                row = self.conn.execute(
                    "SELECT id, status FROM requests WHERE id = ?",
                    (request_id,),
                ).fetchone()
                if not row:
                    self.conn.execute("ROLLBACK")
                    raise ValueError(f"Request {request_id} not found")
                prev_status = str(row["status"] or "")
                if prev_status not in ("failed", "processing"):
                    self.conn.execute("ROLLBACK")
                    raise ValueError(
                        f"Request {request_id} cannot be retried from status '{prev_status}' "
                        "(expected 'failed' or 'processing')"
                    )
                cur = self.conn.execute(
                    """
                    UPDATE requests
                    SET status = 'downloading', error = '', updated_at = ?
                    WHERE id = ? AND status IN ('failed', 'processing')
                    """,
                    (now, request_id),
                )
                if cur.rowcount != 1:
                    self.conn.execute("ROLLBACK")
                    raise ValueError(f"Request {request_id} changed state concurrently; retry aborted")
                self.conn.execute(
                    "INSERT INTO audit_log (ts, actor, action, details_json) VALUES (?, ?, ?, ?)",
                    (
                        now,
                        "admin",
                        "request_retried",
                        json.dumps({"request_id": request_id, "previous_status": prev_status}, ensure_ascii=False),
                    ),
                )
                self.conn.execute("COMMIT")
                return {
                    "ok": True,
                    "request_id": request_id,
                    "previous_status": prev_status,
                    "status": "downloading",
                }
            except Exception:
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
                raise

    def list_requests_by_status(self, statuses: tuple[str, ...]) -> list[dict[str, Any]]:
        if not statuses:
            return []
        placeholders = ",".join("?" for _ in statuses)
        with self._lock:
            rows = self.conn.execute(
                f"SELECT * FROM requests WHERE status IN ({placeholders}) ORDER BY id ASC",
                list(statuses),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                subs = self.conn.execute(
                    "SELECT requester_id FROM request_subscribers WHERE request_id = ?",
                    (row["id"],),
                ).fetchall()
                item = self._decode_request(row)
                item["subscribers"] = [s["requester_id"] for s in subs]
                result.append(item)
        return result

    def list_requests(
        self,
        *,
        requester_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        uid = normalize_phone_id(requester_id) if requester_id else None
        with self._lock:
            if uid:
                rows = self.conn.execute(
                    """
                    SELECT r.* FROM requests r
                    JOIN request_subscribers s ON s.request_id = r.id
                    WHERE s.requester_id = ?
                    ORDER BY r.updated_at DESC, r.id DESC
                    LIMIT ?
                    """,
                    (uid, limit),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM requests ORDER BY updated_at DESC, id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                subs = self.conn.execute(
                    "SELECT requester_id FROM request_subscribers WHERE request_id = ?",
                    (row["id"],),
                ).fetchall()
                item = self._decode_request(row)
                item["subscribers"] = [s["requester_id"] for s in subs]
                result.append(item)
        return result

    # --- Approval Tokens (256-bit CSPRNG, SHA-256 hashed, single-use pair) ---

    def create_approval_pair(self, request_id: int, ttl_sec: int = 86400) -> tuple[str, str]:
        now = int(time.time())
        expires_at = now + ttl_sec
        approve_raw = secrets.token_urlsafe(32)
        deny_raw = secrets.token_urlsafe(32)
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                self.conn.execute(
                    """
                    INSERT INTO approval_tokens (token_hash, request_id, action, expires_at, consumed_at)
                    VALUES (?, ?, 'approve', ?, NULL)
                    """,
                    (sha256_hex(approve_raw), request_id, expires_at),
                )
                self.conn.execute(
                    """
                    INSERT INTO approval_tokens (token_hash, request_id, action, expires_at, consumed_at)
                    VALUES (?, ?, 'deny', ?, NULL)
                    """,
                    (sha256_hex(deny_raw), request_id, expires_at),
                )
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
        return approve_raw, deny_raw

    def consume_approval_token(
        self,
        raw_token: str,
        *,
        now: int | None = None,
    ) -> dict[str, Any] | None:
        """Atomically consume token and invalidate both Approve and Deny tokens for the request."""
        if not raw_token:
            return None
        ts = int(time.time()) if now is None else now
        token_hash = sha256_hex(raw_token)
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                row = self.conn.execute(
                    """
                    SELECT request_id, action, expires_at, consumed_at
                    FROM approval_tokens
                    WHERE token_hash = ?
                    """,
                    (token_hash,),
                ).fetchone()
                if not row or row["consumed_at"] is not None or int(row["expires_at"]) <= ts:
                    self.conn.execute("ROLLBACK")
                    return None
                req_id = int(row["request_id"])
                action = str(row["action"])
                # Invalidate BOTH approve and deny tokens for this request atomically.
                cur = self.conn.execute(
                    """
                    UPDATE approval_tokens
                    SET consumed_at = ?
                    WHERE request_id = ? AND consumed_at IS NULL
                    """,
                    (ts, req_id),
                )
                if cur.rowcount < 1:
                    self.conn.execute("ROLLBACK")
                    return None
                new_status = "approved" if action == "approve" else "denied"
                self.conn.execute(
                    "UPDATE requests SET status = ?, updated_at = ? WHERE id = ?",
                    (new_status, ts, req_id),
                )
                self.conn.execute("COMMIT")
                return {"request_id": req_id, "action": action, "status": new_status}
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    # --- WhatsApp wamid deduplication ---

    def mark_wamid_seen(self, wamid: str, ttl_sec: int = 7 * 86400) -> bool:
        """Return True if newly inserted, False if already processed."""
        now = int(time.time())
        cutoff = now - ttl_sec
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                self.conn.execute("DELETE FROM processed_wamids WHERE received_at < ?", (cutoff,))
                cur = self.conn.execute(
                    "INSERT OR IGNORE INTO processed_wamids (wamid, received_at) VALUES (?, ?)",
                    (wamid, now),
                )
                self.conn.execute("COMMIT")
                return cur.rowcount == 1
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    # --- Sessions, Outbound Quota & Notifications ---

    def record_inbound_message(
        self,
        wamid: str,
        user_id: str,
        *,
        now: int | None = None,
    ) -> dict[str, Any]:
        uid = normalize_phone_id(user_id)
        ts = int(time.time()) if now is None else now
        if not self.mark_wamid_seen(wamid):
            return {"duplicate": True, "allowed": False}
        user = self.get_user(uid)
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                row = self.conn.execute(
                    "SELECT * FROM chat_sessions WHERE user_id = ?",
                    (uid,),
                ).fetchone()
                if row is None:
                    self.conn.execute(
                        """
                        INSERT INTO chat_sessions (
                            user_id, conversation_id, last_user_msg_ts, last_active_ts,
                            turn_count, nudge_sent_for_window_ts
                        ) VALUES (?, NULL, ?, ?, 0, NULL)
                        """,
                        (uid, ts, ts),
                    )
                else:
                    conv_id = row["conversation_id"]
                    turns = int(row["turn_count"] or 0)
                    last_active = int(row["last_active_ts"] or 0)
                    if (ts - last_active) > SESSION_IDLE_RESET_SEC or turns >= SESSION_MAX_TURNS:
                        conv_id = None
                        turns = 0
                    self.conn.execute(
                        """
                        UPDATE chat_sessions
                        SET conversation_id = ?,
                            last_user_msg_ts = ?,
                            last_active_ts = ?,
                            turn_count = ?
                        WHERE user_id = ?
                        """,
                        (conv_id, ts, ts, turns, uid),
                    )
                saved = self.conn.execute(
                    "SELECT * FROM chat_sessions WHERE user_id = ?",
                    (uid,),
                ).fetchone()
                self.conn.execute("COMMIT")
                if not user:
                    return {
                        "duplicate": False,
                        "allowed": False,
                        "user": None,
                        "session": dict(saved),
                    }
                return {
                    "duplicate": False,
                    "allowed": True,
                    "user": user,
                    "session": dict(saved),
                }
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def get_session(self, user_id: str) -> dict[str, Any] | None:
        uid = normalize_phone_id(user_id)
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM chat_sessions WHERE user_id = ?",
                (uid,),
            ).fetchone()
        return dict(row) if row else None

    def update_session(
        self,
        user_id: str,
        *,
        conversation_id: str | None,
        increment_turn: bool = True,
        now: int | None = None,
    ) -> dict[str, Any]:
        uid = normalize_phone_id(user_id)
        ts = int(time.time()) if now is None else now
        inc = 1 if increment_turn else 0
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                row = self.conn.execute(
                    "SELECT * FROM chat_sessions WHERE user_id = ?",
                    (uid,),
                ).fetchone()
                if row is None:
                    self.conn.execute(
                        """
                        INSERT INTO chat_sessions (
                            user_id, conversation_id, last_user_msg_ts, last_active_ts,
                            turn_count, nudge_sent_for_window_ts
                        ) VALUES (?, ?, 0, ?, ?, NULL)
                        """,
                        (uid, conversation_id, ts, inc),
                    )
                else:
                    self.conn.execute(
                        """
                        UPDATE chat_sessions
                        SET conversation_id = ?,
                            last_active_ts = ?,
                            turn_count = turn_count + ?
                        WHERE user_id = ?
                        """,
                        (conversation_id, ts, inc, uid),
                    )
                saved = self.conn.execute(
                    "SELECT * FROM chat_sessions WHERE user_id = ?",
                    (uid,),
                ).fetchone()
                self.conn.execute("COMMIT")
                return dict(saved)
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def reset_session(self, user_id: str) -> None:
        uid = normalize_phone_id(user_id)
        with self._lock:
            self.conn.execute(
                "UPDATE chat_sessions SET conversation_id = NULL, turn_count = 0 WHERE user_id = ?",
                (uid,),
            )

    def reserve_outbound_quota(
        self,
        *,
        warn_at: int = 800,
        hard_cap: int = 900,
        now: int | None = None,
    ) -> dict[str, Any]:
        ts = int(time.time()) if now is None else now
        ym = _utc_year_month(ts)
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                row = self.conn.execute(
                    "SELECT sent_count, warn_800_sent, cap_900_sent FROM outbound_monthly_quota WHERE year_month = ?",
                    (ym,),
                ).fetchone()
                if row is None:
                    sent_count = 0
                    prev_warn = 0
                    prev_cap = 0
                    self.conn.execute(
                        """
                        INSERT INTO outbound_monthly_quota (year_month, sent_count, warn_800_sent, cap_900_sent, updated_at)
                        VALUES (?, 0, 0, 0, ?)
                        """,
                        (ym, ts),
                    )
                else:
                    sent_count = int(row["sent_count"])
                    prev_warn = int(row["warn_800_sent"])
                    prev_cap = int(row["cap_900_sent"])

                if sent_count >= hard_cap:
                    self.conn.execute(
                        "UPDATE outbound_monthly_quota SET cap_900_sent = 1, updated_at = ? WHERE year_month = ?",
                        (ts, ym),
                    )
                    self.conn.execute("COMMIT")
                    return {
                        "allowed": False,
                        "year_month": ym,
                        "count": sent_count,
                        "hard_cap": hard_cap,
                        "notify_warn": False,
                        "notify_cap": (prev_cap == 0),
                    }

                new_count = sent_count + 1
                notify_warn = (prev_warn == 0 and new_count >= warn_at)
                new_warn = 1 if (prev_warn or notify_warn) else 0
                self.conn.execute(
                    """
                    UPDATE outbound_monthly_quota
                    SET sent_count = ?, warn_800_sent = ?, updated_at = ?
                    WHERE year_month = ?
                    """,
                    (new_count, new_warn, ts, ym),
                )
                self.conn.execute("COMMIT")
                return {
                    "allowed": True,
                    "year_month": ym,
                    "count": new_count,
                    "hard_cap": hard_cap,
                    "notify_warn": notify_warn,
                    "notify_cap": False,
                }
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def get_outbound_quota(self, *, now: int | None = None) -> dict[str, Any]:
        ts = int(time.time()) if now is None else now
        ym = _utc_year_month(ts)
        with self._lock:
            row = self.conn.execute(
                "SELECT year_month, sent_count, warn_800_sent, cap_900_sent, updated_at FROM outbound_monthly_quota WHERE year_month = ?",
                (ym,),
            ).fetchone()
        if not row:
            return {"year_month": ym, "count": 0, "warn_800_sent": False, "cap_900_sent": False}
        return {
            "year_month": str(row["year_month"]),
            "count": int(row["sent_count"]),
            "warn_800_sent": bool(row["warn_800_sent"]),
            "cap_900_sent": bool(row["cap_900_sent"]),
        }

    def enqueue_notification(
        self,
        requester_id: str,
        message_text: str,
        *,
        request_id: int | None = None,
        kind: str = "ready",
    ) -> int:
        uid = normalize_phone_id(requester_id)
        now = int(time.time())
        with self._lock:
            cur = self.conn.execute(
                """
                INSERT INTO outbound_notifications (requester_id, request_id, kind, message_text, created_at, sent_at, error)
                VALUES (?, ?, ?, ?, ?, NULL, NULL)
                """,
                (uid, request_id, kind, message_text, now),
            )
            return int(cur.lastrowid)

    def list_pending_notifications(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT n.id, n.requester_id, n.request_id, n.kind, n.message_text, n.created_at,
                       s.last_user_msg_ts
                FROM outbound_notifications n
                LEFT JOIN chat_sessions s ON s.user_id = n.requester_id
                WHERE n.sent_at IS NULL
                ORDER BY n.id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_notification_done(
        self,
        notif_id: int,
        *,
        error: str | None = None,
        now: int | None = None,
    ) -> None:
        ts = int(time.time()) if now is None else now
        with self._lock:
            self.conn.execute(
                "UPDATE outbound_notifications SET sent_at = ?, error = ? WHERE id = ?",
                (ts, error, notif_id),
            )

    def list_due_hour22_nudges(
        self,
        *,
        now: int | None = None,
        min_age_sec: int = 22 * 3600,
        max_age_sec: int = 23 * 3600 + 45 * 60,
    ) -> list[dict[str, Any]]:
        ts = int(time.time()) if now is None else now
        placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
        with self._lock:
            rows = self.conn.execute(
                f"""
                SELECT s.user_id, s.last_user_msg_ts, r.title
                FROM chat_sessions s
                JOIN request_subscribers sub ON sub.requester_id = s.user_id
                JOIN requests r ON r.id = sub.request_id
                WHERE r.status IN ({placeholders})
                  AND (? - s.last_user_msg_ts) >= ?
                  AND (? - s.last_user_msg_ts) <= ?
                  AND (s.nudge_sent_for_window_ts IS NULL OR s.nudge_sent_for_window_ts < s.last_user_msg_ts)
                ORDER BY s.user_id, r.id
                """,
                [*ACTIVE_STATUSES, ts, min_age_sec, ts, max_age_sec],
            ).fetchall()
        grouped: dict[str, dict[str, Any]] = {}
        for row in rows:
            uid = str(row["user_id"])
            entry = grouped.get(uid)
            if entry is None:
                entry = {
                    "user_id": uid,
                    "last_user_msg_ts": int(row["last_user_msg_ts"]),
                    "titles": [],
                }
                grouped[uid] = entry
            title = str(row["title"])
            if title not in entry["titles"]:
                entry["titles"].append(title)
        return list(grouped.values())

    def mark_nudge_sent(self, user_id: str, window_ts: int) -> None:
        uid = normalize_phone_id(user_id)
        with self._lock:
            self.conn.execute(
                "UPDATE chat_sessions SET nudge_sent_for_window_ts = ? WHERE user_id = ?",
                (int(window_ts), uid),
            )

    # --- Self-service Onboarding ---

    def get_onboarding_session(self, user_id: str) -> dict[str, Any] | None:
        uid = normalize_phone_id(user_id)
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM onboarding_sessions WHERE user_id = ?",
                (uid,),
            ).fetchone()
        return dict(row) if row else None

    def upsert_onboarding_session(
        self,
        user_id: str,
        *,
        now: int | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        uid = normalize_phone_id(user_id)
        ts = int(time.time()) if now is None else now
        unknown = set(fields.keys()) - _ONBOARDING_COLUMNS
        if unknown:
            raise ValueError(f"Unknown onboarding_sessions column(s): {sorted(unknown)}")
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self.conn.execute(
                    "SELECT user_id FROM onboarding_sessions WHERE user_id = ?",
                    (uid,),
                ).fetchone()
                if existing is None:
                    data: dict[str, Any] = {
                        "user_id": uid,
                        "state": "awaiting_email",
                        "window_start_ts": ts,
                        "updated_at": ts,
                    }
                    data.update(fields)
                    cols = list(data.keys())
                    placeholders = ",".join("?" for _ in cols)
                    self.conn.execute(
                        f"INSERT INTO onboarding_sessions ({', '.join(cols)}) VALUES ({placeholders})",
                        [data[c] for c in cols],
                    )
                else:
                    updates = dict(fields)
                    updates["updated_at"] = ts
                    assigns = ", ".join(f"{c} = ?" for c in updates.keys())
                    self.conn.execute(
                        f"UPDATE onboarding_sessions SET {assigns} WHERE user_id = ?",
                        [*updates.values(), uid],
                    )
                saved = self.conn.execute(
                    "SELECT * FROM onboarding_sessions WHERE user_id = ?",
                    (uid,),
                ).fetchone()
                self.conn.execute("COMMIT")
                return dict(saved)
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def count_recent_user_seasons(
        self,
        requester_id: str,
        media_type: str,
        external_id: int,
        *,
        window_sec: int = 86400,
        now: int | None = None,
    ) -> set[int]:
        """Return distinct season numbers requested by user (active or within window_sec, non-denied/failed)."""
        uid = normalize_phone_id(requester_id)
        ts = int(time.time()) if now is None else now
        cutoff = ts - window_sec
        placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
        with self._lock:
            rows = self.conn.execute(
                f"""
                SELECT DISTINCT r.season_number
                FROM requests r
                JOIN request_subscribers s ON s.request_id = r.id
                WHERE s.requester_id = ?
                  AND r.media_type = ?
                  AND r.external_id = ?
                  AND r.season_number IS NOT NULL
                  AND r.status NOT IN ('denied', 'failed')
                  AND (r.status IN ({placeholders}) OR r.created_at >= ?)
                """,
                [uid, media_type, int(external_id), *ACTIVE_STATUSES, cutoff],
            ).fetchall()
        return {int(r["season_number"]) for r in rows}

    def delete_onboarding_session(self, user_id: str) -> None:
        uid = normalize_phone_id(user_id)
        with self._lock:
            self.conn.execute("DELETE FROM onboarding_sessions WHERE user_id = ?", (uid,))

    def create_onboarding_approval(
        self,
        *,
        user_id: str,
        jf_id: str,
        jf_name: str,
        pending_email: str,
        ttl_sec: int = 23 * 3600 + 30 * 60,
        now: int | None = None,
    ) -> tuple[int, str, str]:
        """Cancel prior pending approvals for user_id, insert new pending row, and mint single-use tokens."""
        uid = normalize_phone_id(user_id)
        ts = int(time.time()) if now is None else now
        expires_at = ts + ttl_sec
        approve_raw = secrets.token_urlsafe(32)
        deny_raw = secrets.token_urlsafe(32)
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                self.conn.execute(
                    """
                    UPDATE onboarding_approval_tokens
                    SET consumed_at = ?
                    WHERE consumed_at IS NULL
                      AND approval_id IN (
                          SELECT id FROM onboarding_approvals WHERE user_id = ? AND status = 'pending'
                      )
                    """,
                    (ts, uid),
                )
                self.conn.execute(
                    """
                    UPDATE onboarding_approvals
                    SET status = 'cancelled', updated_at = ?
                    WHERE user_id = ? AND status = 'pending'
                    """,
                    (ts, uid),
                )
                cur = self.conn.execute(
                    """
                    INSERT INTO onboarding_approvals (
                        user_id, jf_id, jf_name, pending_email, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'pending', ?, ?)
                    """,
                    (uid, jf_id.strip(), jf_name, pending_email.strip().lower(), ts, ts),
                )
                approval_id = int(cur.lastrowid)
                self.conn.execute(
                    """
                    INSERT INTO onboarding_approval_tokens (token_hash, approval_id, action, expires_at, consumed_at)
                    VALUES (?, ?, 'approve', ?, NULL)
                    """,
                    (sha256_hex(approve_raw), approval_id, expires_at),
                )
                self.conn.execute(
                    """
                    INSERT INTO onboarding_approval_tokens (token_hash, approval_id, action, expires_at, consumed_at)
                    VALUES (?, ?, 'deny', ?, NULL)
                    """,
                    (sha256_hex(deny_raw), approval_id, expires_at),
                )
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
        return approval_id, approve_raw, deny_raw

    def cancel_pending_onboarding_approvals(self, user_id: str, *, now: int | None = None) -> bool:
        """Cancel pending approvals for user_id; returns False if one is currently processing."""
        uid = normalize_phone_id(user_id)
        ts = int(time.time()) if now is None else now
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                in_flight = self.conn.execute(
                    "SELECT 1 FROM onboarding_approvals WHERE user_id = ? AND status = 'processing' LIMIT 1",
                    (uid,),
                ).fetchone()
                if in_flight:
                    self.conn.execute("COMMIT")
                    return False
                self.conn.execute(
                    """
                    UPDATE onboarding_approval_tokens
                    SET consumed_at = ?
                    WHERE consumed_at IS NULL
                      AND approval_id IN (
                          SELECT id FROM onboarding_approvals WHERE user_id = ? AND status = 'pending'
                      )
                    """,
                    (ts, uid),
                )
                self.conn.execute(
                    """
                    UPDATE onboarding_approvals
                    SET status = 'cancelled', updated_at = ?
                    WHERE user_id = ? AND status = 'pending'
                    """,
                    (ts, uid),
                )
                self.conn.execute("COMMIT")
                return True
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def get_latest_onboarding_approval(self, user_id: str) -> dict[str, Any] | None:
        uid = normalize_phone_id(user_id)
        with self._lock:
            row = self.conn.execute(
                """
                SELECT a.id, a.user_id, a.jf_id, a.jf_name, a.pending_email, a.status,
                       a.created_at, a.updated_at, MAX(t.expires_at) AS expires_at
                FROM onboarding_approvals a
                LEFT JOIN onboarding_approval_tokens t ON t.approval_id = a.id
                WHERE a.user_id = ?
                GROUP BY a.id
                ORDER BY a.id DESC
                LIMIT 1
                """,
                (uid,),
            ).fetchone()
        return dict(row) if row else None

    def release_onboarding_approval_for_retry(
        self,
        approval_id: int,
        *,
        now: int | None = None,
    ) -> None:
        """Revert a processing approval back to pending and unconsume its tokens on transient failure."""
        ts = int(time.time()) if now is None else now
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.execute(
                    """
                    UPDATE onboarding_approvals
                    SET status = 'pending', updated_at = ?
                    WHERE id = ? AND status = 'processing'
                    """,
                    (ts, int(approval_id)),
                )
                if cur.rowcount == 1:
                    self.conn.execute(
                        "UPDATE onboarding_approval_tokens SET consumed_at = NULL WHERE approval_id = ?",
                        (int(approval_id),),
                    )
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def recover_stale_processing_approvals(
        self,
        *,
        now: int | None = None,
        stale_after_sec: int = 0,
    ) -> int:
        """Recover approvals left in 'processing' after crash/restart."""
        ts = int(time.time()) if now is None else now
        cutoff = ts - stale_after_sec
        recovered = 0
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self.conn.execute(
                    """
                    SELECT a.id, MAX(t.expires_at) AS max_exp
                    FROM onboarding_approvals a
                    LEFT JOIN onboarding_approval_tokens t ON t.approval_id = a.id
                    WHERE a.status = 'processing' AND a.updated_at <= ?
                    GROUP BY a.id
                    """,
                    (cutoff,),
                ).fetchall()
                for row in rows:
                    aid = int(row["id"])
                    max_exp = int(row["max_exp"] or 0)
                    if max_exp > ts:
                        self.conn.execute(
                            "UPDATE onboarding_approvals SET status = 'pending', updated_at = ? WHERE id = ?",
                            (ts, aid),
                        )
                        self.conn.execute(
                            "UPDATE onboarding_approval_tokens SET consumed_at = NULL WHERE approval_id = ?",
                            (aid,),
                        )
                    else:
                        self.conn.execute(
                            "UPDATE onboarding_approvals SET status = 'failed', updated_at = ? WHERE id = ?",
                            (ts, aid),
                        )
                    recovered += 1
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
        return recovered

    def consume_onboarding_approval_token(
        self,
        raw_token: str,
        *,
        now: int | None = None,
    ) -> dict[str, Any] | None:
        """Atomically consume onboarding approval token and invalidate both Approve and Deny tokens."""
        if not raw_token:
            return None
        ts = int(time.time()) if now is None else now
        token_hash = sha256_hex(raw_token)
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                row = self.conn.execute(
                    """
                    SELECT t.approval_id, t.action, t.expires_at, t.consumed_at,
                           a.user_id, a.jf_id, a.jf_name, a.pending_email, a.status
                    FROM onboarding_approval_tokens t
                    JOIN onboarding_approvals a ON a.id = t.approval_id
                    WHERE t.token_hash = ?
                    """,
                    (token_hash,),
                ).fetchone()
                if (
                    not row
                    or row["consumed_at"] is not None
                    or int(row["expires_at"]) <= ts
                    or str(row["status"]) != "pending"
                ):
                    self.conn.execute("ROLLBACK")
                    return None
                approval_id = int(row["approval_id"])
                action = str(row["action"])
                cur = self.conn.execute(
                    """
                    UPDATE onboarding_approval_tokens
                    SET consumed_at = ?
                    WHERE approval_id = ? AND consumed_at IS NULL
                    """,
                    (ts, approval_id),
                )
                if cur.rowcount < 1:
                    self.conn.execute("ROLLBACK")
                    return None
                new_status = "processing" if action == "approve" else "denied"
                self.conn.execute(
                    "UPDATE onboarding_approvals SET status = ?, updated_at = ? WHERE id = ?",
                    (new_status, ts, approval_id),
                )
                self.conn.execute("COMMIT")
                return {
                    "approval_id": approval_id,
                    "action": action,
                    "status": new_status,
                    "user_id": str(row["user_id"]),
                    "jf_id": str(row["jf_id"]),
                    "jf_name": str(row["jf_name"]),
                    "pending_email": str(row["pending_email"]),
                }
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def update_onboarding_approval_status(
        self,
        approval_id: int,
        status: str,
        *,
        now: int | None = None,
    ) -> None:
        ts = int(time.time()) if now is None else now
        with self._lock:
            self.conn.execute(
                "UPDATE onboarding_approvals SET status = ?, updated_at = ? WHERE id = ?",
                (status, ts, int(approval_id)),
            )

    def reset_onboarding_state_preserving_limits(
        self,
        user_id: str,
        *,
        state: str = "awaiting_email",
        now: int | None = None,
    ) -> None:
        """Clear pending match/OTP fields while preserving 24h reply and OTP resend limits."""
        uid = normalize_phone_id(user_id)
        ts = int(time.time()) if now is None else now
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                row = self.conn.execute(
                    "SELECT window_start_ts, resend_count FROM onboarding_sessions WHERE user_id = ?",
                    (uid,),
                ).fetchone()
                if row is not None:
                    win_start = int(row["window_start_ts"] or 0)
                    resend_cnt = 0 if (ts - win_start) >= 86400 else int(row["resend_count"] or 0)
                    self.conn.execute(
                        """
                        UPDATE onboarding_sessions
                        SET state = ?,
                            pending_email = NULL,
                            matched_jf_id = NULL,
                            matched_jf_name = NULL,
                            needs_jfa_update = 0,
                            otp_hash = NULL,
                            otp_expires_at = NULL,
                            otp_attempts = 0,
                            resend_count = ?,
                            updated_at = ?
                        WHERE user_id = ?
                        """,
                        (state, resend_cnt, ts, uid),
                    )
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def check_and_bump_onboarding_rate_limit(
        self,
        user_id: str,
        *,
        max_replies_24h: int = 8,
        max_new_senders_day: int = 25,
        now: int | None = None,
    ) -> dict[str, Any]:
        uid = normalize_phone_id(user_id)
        ts = int(time.time()) if now is None else now
        day = _utc_day(ts)
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                row = self.conn.execute(
                    "SELECT reply_count_24h, window_start_ts FROM onboarding_sessions WHERE user_id = ?",
                    (uid,),
                ).fetchone()
                if row is None:
                    stats = self.conn.execute(
                        "SELECT new_senders_count, flood_alert_sent FROM onboarding_daily_stats WHERE day_utc = ?",
                        (day,),
                    ).fetchone()
                    if stats is None:
                        cur_new = 0
                        prev_alert = 0
                        self.conn.execute(
                            "INSERT INTO onboarding_daily_stats (day_utc, new_senders_count, flood_alert_sent) VALUES (?, 0, 0)",
                            (day,),
                        )
                    else:
                        cur_new = int(stats["new_senders_count"])
                        prev_alert = int(stats["flood_alert_sent"])

                    if cur_new >= max_new_senders_day:
                        self.conn.execute(
                            "UPDATE onboarding_daily_stats SET flood_alert_sent = 1 WHERE day_utc = ?",
                            (day,),
                        )
                        self.conn.execute("COMMIT")
                        return {
                            "allowed": False,
                            "reason": "daily_new_sender_cap",
                            "notify_flood": (prev_alert == 0),
                        }

                    self.conn.execute(
                        "UPDATE onboarding_daily_stats SET new_senders_count = ? WHERE day_utc = ?",
                        (cur_new + 1, day),
                    )
                    self.conn.execute(
                        """
                        INSERT INTO onboarding_sessions (
                            user_id, state, reply_count_24h, window_start_ts, updated_at
                        ) VALUES (?, 'new', 1, ?, ?)
                        """,
                        (uid, ts, ts),
                    )
                    self.conn.execute("COMMIT")
                    return {"allowed": True, "reason": "ok", "notify_flood": False}

                win_start = int(row["window_start_ts"] or 0)
                cnt = int(row["reply_count_24h"] or 0)
                if (ts - win_start) >= 86400:
                    win_start = ts
                    cnt = 0
                    self.conn.execute(
                        "UPDATE onboarding_sessions SET resend_count = 0 WHERE user_id = ?",
                        (uid,),
                    )
                if cnt >= max_replies_24h:
                    self.conn.execute("COMMIT")
                    return {"allowed": False, "reason": "sender_24h_cap", "notify_flood": False}
                self.conn.execute(
                    """
                    UPDATE onboarding_sessions
                    SET reply_count_24h = ?, window_start_ts = ?, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (cnt + 1, win_start, ts, uid),
                )
                self.conn.execute("COMMIT")
                return {"allowed": True, "reason": "ok", "notify_flood": False}
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _decode_request(row: sqlite3.Row) -> dict[str, Any]:
        out = dict(row)
        out["candidate"] = json.loads(out.pop("candidate_json"))
        return out
