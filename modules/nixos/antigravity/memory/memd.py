#!/usr/bin/env python3
"""Lightweight Personal Memory Daemon: SQLite FTS5 + RulesSyncer + PreInvocation HTTP."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import re
import secrets
import signal
import socketserver
import sqlite3
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

import yaml

MEMORY_ROOT = Path(
    os.environ.get("PERSONAL_MEMORY_ROOT", Path.home() / "memory")
).expanduser()
PLUGIN_ROOT = Path(
    os.environ.get(
        "PERSONAL_MEMORY_PLUGIN", Path.home() / ".gemini/config/plugins/personal-memory"
    )
).expanduser()
RULES_DIR = PLUGIN_ROOT / "rules"
CACHE_DIR = Path.home() / ".cache/personal-memory"
DB_PATH = CACHE_DIR / "index.db"
RUN_DIR = Path(os.environ.get("XDG_RUNTIME_DIR", str(CACHE_DIR))) / "personal-memory"

MAX_QUERY_CHARS = 4000
MAX_USER_TURNS = 2
TRANSCRIPT_TAIL_LINES = 250
TRANSCRIPT_TAIL_BYTES = 512 * 1024
MAX_POST_BYTES = 1024 * 1024
MAX_TRACKED_CONVS = 256
TOP_K = 8
MAX_RULE_BYTES = 24000
IGNORE_TOOLS = {"run_command", "view_file", "read_file", "write_to_file", "code_action"}
FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_memory_file(raw: str) -> tuple[dict[str, Any], str]:
    m = FRONTMATTER_RE.match(raw)
    if not m:
        return {}, raw
    try:
        meta = yaml.safe_load(m.group(1)) or {}
        if not isinstance(meta, dict):
            meta = {}
    except yaml.YAMLError:
        meta = {}
    return meta, raw[m.end() :].lstrip("\r\n")


class MemoryStore:
    def __init__(self) -> None:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(DB_PATH, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        self.epoch_seen: dict[str, set[str]] = {}
        self.epoch_checkpoint: dict[str, int] = {}
        self._init_schema()

    def _init_schema(self) -> None:
        with self.lock, self.db:
            self.db.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;
                CREATE TABLE IF NOT EXISTS files (
                    file_id INTEGER PRIMARY KEY,
                    group_name TEXT NOT NULL,
                    rel_path TEXT NOT NULL,
                    description TEXT NOT NULL,
                    visibility TEXT NOT NULL,
                    conversations_json TEXT NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    content_hash TEXT NOT NULL,
                    UNIQUE(group_name, rel_path)
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5(
                    rel_path,
                    description,
                    cues,
                    body,
                    tokenize = 'porter unicode61'
                );
                """
            )

    def reindex_all(self) -> dict[str, int]:
        if not MEMORY_ROOT.exists():
            return {"indexed": 0, "deleted": 0}
        live_keys: set[tuple[str, str]] = set()
        indexed = 0

        for group_dir in sorted(MEMORY_ROOT.iterdir()):
            if not group_dir.is_dir() or group_dir.name.startswith("."):
                continue
            group = group_dir.name
            for md_path in group_dir.rglob("*.md"):
                if any(
                    part.startswith(".")
                    for part in md_path.relative_to(group_dir).parts
                ):
                    continue
                rel_path = md_path.relative_to(group_dir).as_posix()
                live_keys.add((group, rel_path))
                stat = md_path.stat()
                if stat.st_size > 2 * 1024 * 1024:
                    continue

                with self.lock:
                    existing = self.db.execute(
                        "SELECT file_id, mtime_ns, content_hash FROM files WHERE group_name=? AND rel_path=?",
                        (group, rel_path),
                    ).fetchone()
                    if existing and existing["mtime_ns"] == stat.st_mtime_ns:
                        continue

                raw = md_path.read_text(encoding="utf-8", errors="replace")
                chash = sha256_hex(raw)
                if existing and existing["content_hash"] == chash:
                    with self.lock, self.db:
                        self.db.execute(
                            "UPDATE files SET mtime_ns=? WHERE file_id=?",
                            (stat.st_mtime_ns, existing["file_id"]),
                        )
                    continue

                meta, body = parse_memory_file(raw)
                desc = str(meta.get("description", "") or "").strip()
                vis = str(meta.get("visibility", "DEFAULT") or "DEFAULT").upper()
                cues = meta.get("cues") or []
                cues_str = (
                    " ".join(str(c) for c in cues)
                    if isinstance(cues, list)
                    else str(cues)
                )
                convs = meta.get("conversation") or []
                if not isinstance(convs, list):
                    convs = [str(convs)]

                with self.lock, self.db:
                    if existing:
                        self.db.execute(
                            "DELETE FROM files_fts WHERE rowid=?",
                            (existing["file_id"],),
                        )
                        self.db.execute(
                            "DELETE FROM files WHERE file_id=?", (existing["file_id"],)
                        )
                    cur = self.db.execute(
                        """
                        INSERT INTO files
                            (group_name, rel_path, description, visibility, conversations_json, mtime_ns, content_hash)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            group,
                            rel_path,
                            desc,
                            vis,
                            json.dumps([str(c) for c in convs]),
                            stat.st_mtime_ns,
                            chash,
                        ),
                    )
                    if vis != "HIDDEN":
                        self.db.execute(
                            "INSERT INTO files_fts (rowid, rel_path, description, cues, body) VALUES (?, ?, ?, ?, ?)",
                            (cur.lastrowid, rel_path, desc, cues_str, body[:64000]),
                        )
                indexed += 1

        deleted = 0
        with self.lock, self.db:
            for r in self.db.execute(
                "SELECT file_id, group_name, rel_path FROM files"
            ).fetchall():
                if (r["group_name"], r["rel_path"]) not in live_keys:
                    self.db.execute(
                        "DELETE FROM files_fts WHERE rowid=?", (r["file_id"],)
                    )
                    self.db.execute(
                        "DELETE FROM files WHERE file_id=?", (r["file_id"],)
                    )
                    deleted += 1

        self.sync_rules()
        return {"indexed": indexed, "deleted": deleted}

    def sync_rules(self) -> None:
        RULES_DIR.mkdir(parents=True, exist_ok=True)
        with self.lock:
            rows = self.db.execute(
                "SELECT group_name, rel_path, description, visibility FROM files "
                "WHERE visibility IN ('PINNED', 'INDEXED') ORDER BY group_name, rel_path"
            ).fetchall()

        active: set[str] = set()
        indexed_entries: list[str] = []

        for row in rows:
            group, rel_path, desc, vis = (
                row["group_name"],
                row["rel_path"],
                row["description"],
                row["visibility"],
            )
            src = MEMORY_ROOT / group / rel_path
            if not src.is_file():
                continue
            if vis == "PINNED":
                fname = f"user-{group}-{sha256_hex(rel_path)[:16]}.md"
                active.add(fname)
                _, body = parse_memory_file(
                    src.read_text(encoding="utf-8", errors="replace")
                )
                header = (
                    f"---\ntrigger: always_on\ndescription: {json.dumps(desc)}\n---\n"
                    f"<!-- Source memory: {group}/{rel_path} -->\n\n"
                )
                content = (
                    (header + body)
                    .encode("utf-8")[:MAX_RULE_BYTES]
                    .decode("utf-8", errors="ignore")
                )
                dst = RULES_DIR / fname
                if not dst.exists() or dst.read_text(encoding="utf-8") != content:
                    dst.write_text(content, encoding="utf-8")
            elif vis == "INDEXED":
                indexed_entries.append(f"- `{src}`: {desc}")

        if indexed_entries:
            cat = "user-indexed-catalog.md"
            active.add(cat)
            content = (
                "---\ntrigger: always_on\ndescription: Always-listed indexed memory files\n---\n"
                "High-priority memory files (read with `read_file` when relevant):\n\n"
                + "\n".join(indexed_entries)
                + "\n"
            )
            dst = RULES_DIR / cat
            if not dst.exists() or dst.read_text(encoding="utf-8") != content:
                dst.write_text(content, encoding="utf-8")

        for existing in RULES_DIR.glob("user-*.md"):
            if existing.name not in active:
                existing.unlink(missing_ok=True)

    def search(
        self, query_text: str, limit: int = TOP_K, include_pinned: bool = False
    ) -> list[dict[str, Any]]:
        tokens = [re.sub(r"[^\w]", "", tok) for tok in query_text.split()]
        tokens = [t for t in tokens if len(t) >= 2][:24]
        if not tokens:
            return []
        fts_q = " OR ".join(f'"{t}"' for t in tokens)
        vis_filter = (
            "('HIDDEN')"
            if include_pinned
            else "('HIDDEN', 'PINNED', 'CONVERSATION_PINNED')"
        )
        with self.lock:
            try:
                rows = self.db.execute(
                    f"""
                    SELECT f.group_name, f.rel_path, f.description, f.mtime_ns,
                           bm25(files_fts, 2.0, 4.0, 3.0, 1.0) AS rank
                    FROM files_fts
                    JOIN files f ON f.file_id = files_fts.rowid
                    WHERE files_fts MATCH ? AND f.visibility NOT IN {vis_filter}
                    ORDER BY rank ASC
                    LIMIT ?
                    """,
                    (fts_q, limit),
                ).fetchall()
            except sqlite3.OperationalError:
                return []
        return [
            {
                "group": r["group_name"],
                "rel_path": r["rel_path"],
                "path": str(MEMORY_ROOT / r["group_name"] / r["rel_path"]),
                "description": r["description"],
                "mtime_ns": r["mtime_ns"],
                "score": round(-float(r["rank"]), 3),
            }
            for r in rows
        ]

    def get_conversation_pinned(self, conv_id: str) -> list[dict[str, str]]:
        if not conv_id:
            return []
        with self.lock:
            rows = self.db.execute(
                "SELECT group_name, rel_path, conversations_json FROM files WHERE visibility='CONVERSATION_PINNED'"
            ).fetchall()
        out = []
        for r in rows:
            try:
                cids = json.loads(r["conversations_json"])
            except json.JSONDecodeError:
                continue
            if conv_id in cids:
                p = MEMORY_ROOT / r["group_name"] / r["rel_path"]
                if p.is_file():
                    _, body = parse_memory_file(
                        p.read_text(encoding="utf-8", errors="replace")
                    )
                    out.append({"path": str(p), "content": body[:32000]})
        return out


def build_query_from_transcript(
    transcript_path: str, last_user_input: str
) -> tuple[str, int]:
    if not transcript_path or not os.path.isfile(transcript_path):
        return (
            f"User: {last_user_input}"[:MAX_QUERY_CHARS] if last_user_input else ""
        ), 0
    with open(transcript_path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        start = max(0, size - TRANSCRIPT_TAIL_BYTES)
        f.seek(start)
        if start > 0:
            f.seek(start - 1)
            if f.read(1) != b"\n":
                f.readline()  # discard partial first line
        raw_tail = deque(f, maxlen=TRANSCRIPT_TAIL_LINES)
    lines = [b.decode("utf-8", errors="replace") for b in raw_tail]

    steps, last_ckpt = [], -1
    for idx, line in enumerate(lines):
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        steps.append(obj)
        if obj.get("type") == "CORTEX_STEP_TYPE_CHECKPOINT":
            last_ckpt = idx

    recent = steps[last_ckpt + 1 :] if last_ckpt >= 0 else steps
    rendered, user_turns = [], 0
    for st in reversed(recent):
        stype = st.get("type", "")
        if stype == "CORTEX_STEP_TYPE_USER_INPUT":
            txt = (st.get("userInput") or {}).get("userResponse", "").strip()
            if txt:
                rendered.append(f"User: {txt}")
                user_turns += 1
                if user_turns >= MAX_USER_TURNS:
                    break
        elif stype == "CORTEX_STEP_TYPE_PLANNER_RESPONSE":
            pr = st.get("plannerResponse") or {}
            resp = (pr.get("response") or "").strip()
            if resp:
                rendered.append(f"Model: {resp[:800]}")
            for tc in pr.get("toolCalls") or []:
                name = tc.get("name", "")
                if name and name not in IGNORE_TOOLS:
                    rendered.append(f"Tool call: {name}")
        elif stype == "CORTEX_STEP_TYPE_ERROR_MESSAGE":
            err = (st.get("errorMessage") or {}).get("userMessage", "").strip()
            if err:
                rendered.append(f"Error: {err[:400]}")

    rendered.reverse()
    query = "\n".join(rendered) or (
        f"User: {last_user_input}" if last_user_input else ""
    )
    return query[-MAX_QUERY_CHARS:], last_ckpt


def make_handler(
    store: MemoryStore, auth_token: str
) -> type[http.server.BaseHTTPRequestHandler]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send(self, code: int, data: Any) -> None:
            body = json.dumps(data).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _auth(self) -> bool:
            return secrets.compare_digest(
                self.headers.get("X-Sidecar-Token", ""), auth_token
            )

        def do_GET(self) -> None:
            if self.path == "/healthz":
                return self._send(200, {"ok": True})
            if not self._auth():
                return self._send(401, {"error": "unauthorized"})
            if self.path == "/status":
                with store.lock:
                    cnt = store.db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
                return self._send(
                    200, {"memory_root": str(MEMORY_ROOT), "indexed_files": cnt}
                )
            self._send(404, {"error": "not found"})

        def do_POST(self) -> None:
            if not self._auth():
                return self._send(401, {"error": "unauthorized"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return self._send(400, {"error": "invalid content-length"})
            if length < 0:
                return self._send(400, {"error": "invalid content-length"})
            if length > MAX_POST_BYTES:
                return self._send(413, {"error": "payload too large"})
            try:
                raw_body = self.rfile.read(length) if length > 0 else b""
                payload = json.loads(raw_body or b"{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                return self._send(400, {"error": "invalid json"})
            if not isinstance(payload, dict):
                return self._send(400, {"error": "expected json object"})

            if self.path == "/reindex":
                return self._send(200, store.reindex_all())
            if self.path == "/search":
                hits = store.search(
                    payload.get("query", ""),
                    limit=int(payload.get("limit", TOP_K)),
                    include_pinned=bool(payload.get("include_pinned", False)),
                )
                return self._send(200, {"results": hits})
            if self.path != "/preinvocation":
                return self._send(404, {"error": "not found"})

            conv_id = payload.get("conversationId", "")
            query_text, ckpt = build_query_from_transcript(
                payload.get("transcriptPath", ""),
                payload.get("lastUserInput", ""),
            )
            if not query_text:
                return self._send(200, {})

            with store.lock:
                if store.epoch_checkpoint.get(conv_id) != ckpt:
                    store.epoch_checkpoint.pop(conv_id, None)
                    store.epoch_checkpoint[conv_id] = ckpt
                    store.epoch_seen.pop(conv_id, None)
                    store.epoch_seen[conv_id] = set()
                    while len(store.epoch_checkpoint) > MAX_TRACKED_CONVS:
                        oldest = next(iter(store.epoch_checkpoint))
                        store.epoch_checkpoint.pop(oldest, None)
                        store.epoch_seen.pop(oldest, None)
                seen_snapshot = set(store.epoch_seen.setdefault(conv_id, set()))

            inject_steps: list[dict[str, Any]] = []
            newly_seen: list[str] = []

            for pinned in store.get_conversation_pinned(conv_id):
                key = f"pinned:{pinned['path']}"
                if key not in seen_snapshot:
                    seen_snapshot.add(key)
                    newly_seen.append(key)
                    inject_steps.append(
                        {
                            "systemMessage": {
                                "systemMessage": (
                                    f"<memory_pinned>\n<!-- Source: {pinned['path']} -->\n"
                                    f"{pinned['content']}\n</memory_pinned>"
                                ),
                                "metadata": {"source": "personal_memory_pinned"},
                            }
                        }
                    )

            hits = [
                h
                for h in store.search(query_text, limit=TOP_K)
                if h["path"] not in seen_snapshot
            ]
            if hits:
                lines = ["=== MEMORIES ==="]
                for h in hits:
                    seen_snapshot.add(h["path"])
                    newly_seen.append(h["path"])
                    ts = time.strftime(
                        "%Y-%m-%d %H:%M UTC", time.gmtime(h["mtime_ns"] / 1e9)
                    )
                    lines.append(
                        f'path: "{h["path"]}" updated: "{ts}" score: "{h["score"]}"\n{h["description"]}\n---'
                    )
                inject_steps.append(
                    {
                        "systemMessage": {
                            "systemMessage": "<memory>\n"
                            + "\n".join(lines)
                            + "\n</memory>",
                            "metadata": {"source": "personal_memory_ambient"},
                        }
                    }
                )

            if newly_seen:
                with store.lock:
                    if store.epoch_checkpoint.get(conv_id) == ckpt:
                        store.epoch_seen.setdefault(conv_id, set()).update(newly_seen)

            self._send(200, {"injectSteps": inject_steps} if inject_steps else {})

    return Handler


def main() -> None:
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(24)
    store = MemoryStore()
    store.reindex_all()

    stop_ev = threading.Event()

    def watcher() -> None:
        while not stop_ev.wait(15.0):
            try:
                store.reindex_all()
            except Exception as exc:
                print(f"reindex error: {exc}", file=sys.stderr)

    threading.Thread(target=watcher, daemon=True).start()

    class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    srv = Server(("127.0.0.1", 0), make_handler(store, token))
    token_file, port_file = RUN_DIR / "hook_token", RUN_DIR / "hook_port"
    fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as tf:
        tf.write(token)
    port_file.write_text(str(srv.server_address[1]), encoding="utf-8")

    def shutdown(_s: int, _f: Any) -> None:
        stop_ev.set()
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
        with store.lock:
            store.db.close()


if __name__ == "__main__":
    main()
