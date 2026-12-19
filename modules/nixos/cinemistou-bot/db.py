#!/usr/bin/env python3
"""SQLite WAL state store for Cinemistou request bot."""

from __future__ import annotations

import hashlib
import json
import os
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


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class StateDB:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path or os.environ.get("CINEMISTOU_DB_PATH", DEFAULT_DB_PATH))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(
            str(self.path),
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
                PRAGMA journal_mode=WAL;
                PRAGMA foreign_keys=ON;
                PRAGMA busy_timeout=5000;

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

    def add_user(self, user_id: str, name: str, channel: str = "wa") -> dict[str, Any]:
        now = int(time.time())
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO users (user_id, channel, name, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET channel=excluded.channel, name=excluded.name
                """,
                (user_id, channel, name, now),
            )
            row = self.conn.execute(
                "SELECT user_id, channel, name, created_at FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        return dict(row)

    def remove_user(self, user_id: str) -> bool:
        with self._lock:
            cur = self.conn.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
            return cur.rowcount > 0

    def list_users(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT user_id, channel, name, created_at FROM users ORDER BY created_at, user_id"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT user_id, channel, name, created_at FROM users WHERE user_id = ?",
                (user_id,),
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
                            requester_id,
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
        if not allow_admin_override and row["requester_id"] != requester_id:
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
            f"ORDER BY id DESC LIMIT 1"
        )
        with self._lock:
            row = self.conn.execute(query, params).fetchone()
        if not row:
            return None
        return self._decode_request(row)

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
                    (req_id, requester_id),
                )
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
        return self.get_request(req_id)  # type: ignore[return-value]

    def subscribe_requester(self, request_id: int, requester_id: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT OR IGNORE INTO request_subscribers (request_id, requester_id) VALUES (?, ?)",
                (request_id, requester_id),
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
        vals.append(request_id)
        with self._lock:
            self.conn.execute(
                f"UPDATE requests SET {', '.join(fields)} WHERE id = ?",
                vals,
            )
        return self.get_request(request_id)

    def list_requests(
        self,
        *,
        requester_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if requester_id:
                rows = self.conn.execute(
                    """
                    SELECT r.* FROM requests r
                    JOIN request_subscribers s ON s.request_id = r.id
                    WHERE s.requester_id = ?
                    ORDER BY r.updated_at DESC, r.id DESC
                    LIMIT ?
                    """,
                    (requester_id, limit),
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

    @staticmethod
    def _decode_request(row: sqlite3.Row) -> dict[str, Any]:
        out = dict(row)
        out["candidate"] = json.loads(out.pop("candidate_json"))
        return out
