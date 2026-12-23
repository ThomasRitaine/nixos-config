#!/usr/bin/env python3
"""CLI frontend talking to cinemistou-reqd over Unix socket."""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
from typing import Any

DEFAULT_SOCK_PATH = "/run/cinemistou-req/reqd.sock"


def rpc_call(method: str, params: dict[str, Any] | None = None, sock_path: str | None = None) -> Any:
    path = sock_path or os.environ.get("CINEMISTOU_SOCK_PATH", DEFAULT_SOCK_PATH)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(320.0)
        sock.connect(path)
        payload = (json.dumps({"method": method, "params": params or {}}) + "\n").encode("utf-8")
        sock.sendall(payload)
        chunks: list[bytes] = []
        while True:
            buf = sock.recv(65536)
            if not buf:
                break
            chunks.append(buf)
            if b"\n" in buf:
                break
    raw = b"".join(chunks).decode("utf-8").strip()
    if not raw:
        raise RuntimeError("Empty response from cinemistou-reqd")
    resp = json.loads(raw)
    if not resp.get("ok"):
        raise RuntimeError(resp.get("error") or "Unknown daemon error")
    return resp.get("result")


def _print_result(data: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return
    print(json.dumps(data, indent=2, ensure_ascii=False))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cinemistou-req", description="Cinemistou media request control CLI")
    p.add_argument("--socket", dest="sock_path", default=None, help="Override Unix socket path")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("ping", help="Check daemon health, disk space, and Prowlarr counts")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("notify-test", help="Send a test ntfy notification via cinemistou-reqd")
    sp.add_argument("--title", default="Cinemistou Bot Test")
    sp.add_argument("--message", default="Test notification from cinemistou-reqd")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("indexers", help="Show live Prowlarr indexer classification")
    sp.add_argument("--refresh", action="store_true")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("lookup", help="Search Radarr and/or Sonarr catalog")
    sp.add_argument("media_type", choices=("movie", "series", "any"))
    sp.add_argument("query")
    sp.add_argument("--year", type=int, default=None)
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("check", help="Audit Radarr/Sonarr and Jellyfin for existing files & audio")
    sp.add_argument("media_type", choices=("movie", "series"))
    sp.add_argument("external_id", type=int)
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("releases", help="Search & deterministically score releases")
    sp.add_argument("media_type", choices=("movie", "series"))
    sp.add_argument("external_id", type=int)
    sp.add_argument("--lang", required=True, choices=("original", "french", "french-only", "vostfr"))
    sp.add_argument("--season", type=int, default=None)
    sp.add_argument("--episode", type=int, default=None)
    sp.add_argument("--replace-existing", action="store_true")
    sp.add_argument("--seasons-count", type=int, default=1)
    sp.add_argument("--allow-low-seeders", action="store_true")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--requester", default="admin")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("grab", help="Enqueue a scorer-approved candidate token")
    sp.add_argument("candidate_token")
    sp.add_argument("--requester", required=True)
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("status", help="Inspect active or recent requests")
    sp.add_argument("--requester", default=None)
    sp.add_argument("--request-id", type=int, default=None)
    sp.add_argument("--limit", type=int, default=20)
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("retry", help="Reset a failed or stuck-processing request back to downloading")
    sp.add_argument("request_id", type=int)
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("tv-channels", help="List Jellyfin Live TV channels and current program")
    sp.add_argument("--query", default="")
    sp.add_argument("--limit", type=int, default=30)
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("tv-guide", help="Search Jellyfin Live TV EPG program guide (Europe/Paris)")
    sp.add_argument("--query", default="")
    sp.add_argument("--channel", default="")
    sp.add_argument("--when", choices=("now", "tonight", "today", "tomorrow", "upcoming"), default=None)
    sp.add_argument("--category", choices=("all", "sports", "movie", "series", "news", "kids"), default="all")
    sp.add_argument("--days", type=int, default=None)
    sp.add_argument("--limit", type=int, default=15)
    sp.add_argument("--json", action="store_true")

    sp_users = sub.add_parser("users", help="Manage allowlisted WhatsApp senders")
    usub = sp_users.add_subparsers(dest="users_cmd", required=True)
    u_ls = usub.add_parser("list")
    u_ls.add_argument("--json", action="store_true")
    u_add = usub.add_parser("add")
    u_add.add_argument("user_id")
    u_add.add_argument("--name", required=True)
    u_add.add_argument("--channel", default="wa")
    u_add.add_argument("--json", action="store_true")
    u_rm = usub.add_parser("remove")
    u_rm.add_argument("user_id")
    u_rm.add_argument("--json", action="store_true")

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    sock = args.sock_path
    try:
        if args.cmd == "ping":
            res = rpc_call("ping", {}, sock)
        elif args.cmd == "notify-test":
            res = rpc_call("alert_admin", {"title": args.title, "message": args.message}, sock)
            _print_result(res, bool(getattr(args, "json", False)))
            return 0 if (isinstance(res, dict) and res.get("sent")) else 1
        elif args.cmd == "indexers":
            res = rpc_call("indexers", {"refresh": args.refresh}, sock)
        elif args.cmd == "lookup":
            res = rpc_call("lookup", {"media_type": args.media_type, "query": args.query, "year": args.year}, sock)
        elif args.cmd == "check":
            res = rpc_call("check_library", {"media_type": args.media_type, "external_id": args.external_id}, sock)
        elif args.cmd == "releases":
            res = rpc_call(
                "search_releases",
                {
                    "requester_id": args.requester,
                    "media_type": args.media_type,
                    "external_id": args.external_id,
                    "requested_lang": args.lang,
                    "season_number": args.season,
                    "episode_number": args.episode,
                    "replace_existing": args.replace_existing,
                    "seasons_count": args.seasons_count,
                    "allow_low_seeders": args.allow_low_seeders,
                    "dry_run": args.dry_run,
                },
                sock,
            )
        elif args.cmd == "grab":
            res = rpc_call(
                "grab",
                {"candidate_token": args.candidate_token, "requester_id": args.requester},
                sock,
            )
        elif args.cmd == "status":
            res = rpc_call(
                "status",
                {"requester_id": args.requester, "request_id": args.request_id, "limit": args.limit},
                sock,
            )
        elif args.cmd == "retry":
            res = rpc_call("retry_request", {"request_id": args.request_id}, sock)
        elif args.cmd == "tv-channels":
            res = rpc_call("live_tv_channels", {"query": args.query, "limit": args.limit}, sock)
        elif args.cmd == "tv-guide":
            payload: dict[str, Any] = {
                "query": args.query,
                "channel": args.channel,
                "category": args.category,
                "limit": args.limit,
            }
            if args.when is not None:
                payload["when"] = args.when
            if args.days is not None:
                payload["days"] = args.days
            res = rpc_call("live_tv_guide", payload, sock)
        elif args.cmd == "users":
            if args.users_cmd == "list":
                res = rpc_call("users_list", {}, sock)
            elif args.users_cmd == "add":
                res = rpc_call("users_add", {"user_id": args.user_id, "name": args.name, "channel": args.channel}, sock)
            else:
                res = rpc_call("users_remove", {"user_id": args.user_id}, sock)
        else:
            raise ValueError(f"Unknown command: {args.cmd}")
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    _print_result(res, bool(getattr(args, "json", False)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
