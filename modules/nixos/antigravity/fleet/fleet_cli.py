#!/usr/bin/env python3
"""Direct CLI client for /run/fleet-ops/fleet-opsd.sock."""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
from typing import Any

MAX_RESPONSE_BYTES = 262144


def rpc_call(payload: dict[str, Any], *, sock_path: str | None = None, timeout: float = 270.0) -> dict[str, Any]:
    path = sock_path or os.environ.get("FLEET_SOCK_PATH", "/run/fleet-ops/fleet-opsd.sock")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(path)
        sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_RESPONSE_BYTES + 1:
                raise RuntimeError("Response exceeded max size")
            chunks.append(chunk)
            if b"\n" in chunk:
                break
    raw = b"".join(chunks).split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
    if not raw:
        return {"ok": False, "error": "Empty response from fleet-opsd"}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        return {"ok": False, "error": f"Invalid JSON from fleet-opsd: {exc}"}
    if not isinstance(parsed, dict):
        return {"ok": False, "error": "Non-object response from fleet-opsd"}
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fleet-ops", description="Scoped hub CLI for phoenix86")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status")
    p_status.add_argument("host")

    p_ustatus = sub.add_parser("unit-status")
    p_ustatus.add_argument("host")
    p_ustatus.add_argument("unit")

    p_logs = sub.add_parser("logs")
    p_logs.add_argument("host")
    p_logs.add_argument("unit")
    p_logs.add_argument("--lines", type=int, default=100)
    p_logs.add_argument("--since")

    p_uact = sub.add_parser("unit-action")
    p_uact.add_argument("host")
    p_uact.add_argument("unit")
    p_uact.add_argument("verb", choices=["start", "stop", "restart", "reload"])

    p_dps = sub.add_parser("docker-ps")
    p_dps.add_argument("host")

    p_dlogs = sub.add_parser("docker-logs")
    p_dlogs.add_argument("host")
    p_dlogs.add_argument("container")
    p_dlogs.add_argument("--lines", type=int, default=100)

    p_dhealth = sub.add_parser("docker-health")
    p_dhealth.add_argument("host")
    p_dhealth.add_argument("container")

    p_drestart = sub.add_parser("docker-restart")
    p_drestart.add_argument("host")
    p_drestart.add_argument("container")

    p_hw = sub.add_parser("hw-check")
    p_hw.add_argument("host")
    p_hw.add_argument("check", choices=["mounts", "telemetry", "usb", "pstore", "switch_controllers"])

    p_sc = sub.add_parser("switch-controllers")
    p_sc.add_argument("host")
    p_sc.add_argument("players", nargs="+", choices=["8bitdo", "moonlight"])

    p_sm = sub.add_parser("switch-update-metadata")
    p_sm.add_argument("host")

    args = parser.parse_args(argv)
    if args.cmd == "status":
        req = {"host": args.host, "action": "status", "params": {}}
    elif args.cmd == "unit-status":
        req = {"host": args.host, "action": "unit_status", "params": {"unit": args.unit}}
    elif args.cmd == "logs":
        params: dict[str, Any] = {"unit": args.unit, "lines": args.lines}
        if args.since:
            params["since"] = args.since
        req = {"host": args.host, "action": "logs", "params": params}
    elif args.cmd == "unit-action":
        req = {"host": args.host, "action": "unit_action", "params": {"unit": args.unit, "verb": args.verb}}
    elif args.cmd == "docker-ps":
        req = {"host": args.host, "action": "docker_ps", "params": {}}
    elif args.cmd == "docker-logs":
        req = {"host": args.host, "action": "docker_logs", "params": {"container": args.container, "lines": args.lines}}
    elif args.cmd == "docker-health":
        req = {"host": args.host, "action": "docker_health", "params": {"container": args.container}}
    elif args.cmd == "docker-restart":
        req = {"host": args.host, "action": "docker_restart", "params": {"container": args.container}}
    elif args.cmd == "hw-check":
        req = {"host": args.host, "action": "hw_check", "params": {"check": args.check}}
    elif args.cmd == "switch-controllers":
        req = {"host": args.host, "action": "switch_controllers", "params": {"players": args.players}}
    elif args.cmd == "switch-update-metadata":
        req = {"host": args.host, "action": "switch_update_metadata", "params": {}}
    else:
        return 2

    resp = rpc_call(req)
    sys.stdout.write(json.dumps(resp, indent=2, ensure_ascii=False) + "\n")
    return 0 if resp.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
