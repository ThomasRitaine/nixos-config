#!/usr/bin/env python3
"""Stdio JSON-RPC 2.0 MCP server ('fleet') talking to fleet-opsd over Unix socket."""

from __future__ import annotations

import json
import os
import socket
import sys
from typing import Any, Callable

SERVER_NAME = "fleet"
SERVER_VERSION = "1.0.0"
MAX_RESPONSE_BYTES = 262144
MANAGED_HOSTS = ["phoenix86"]

_RO_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_MUTATING_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": False,
    "openWorldHint": False,
}
_MUTATING_OPEN_WORLD_ANNOTATIONS: dict[str, bool] = {
    **_MUTATING_ANNOTATIONS,
    "openWorldHint": True,
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "fleet_status",
        "description": "Read host uptime, load average, RAM/swap, monitored disk usage, and failed systemd units.",
        "annotations": _RO_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "host": {"type": "string", "enum": MANAGED_HOSTS},
            },
            "required": ["host"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fleet_unit_status",
        "description": "Read systemd status for an allowlisted unit on a managed host.",
        "annotations": _RO_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "host": {"type": "string", "enum": MANAGED_HOSTS},
                "unit": {"type": "string", "description": "Allowlisted systemd unit name (e.g. 'home-assistant.service')."},
            },
            "required": ["host", "unit"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fleet_logs",
        "description": "Read journalctl logs for an allowlisted systemd unit (1-500 lines).",
        "annotations": _RO_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "host": {"type": "string", "enum": MANAGED_HOSTS},
                "unit": {"type": "string"},
                "lines": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
                "since": {"type": "string", "description": "Optional window like '-30m', '-2h', '-1d', or 'YYYY-MM-DD HH:MM'."},
            },
            "required": ["host", "unit"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fleet_docker_ps",
        "description": "List Docker containers and safe status metadata on a managed Docker host.",
        "annotations": _RO_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "host": {"type": "string", "enum": MANAGED_HOSTS},
            },
            "required": ["host"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fleet_docker_logs",
        "description": "Read logs for an allowlisted Docker container (e.g. 'dispatcharr' on phoenix86).",
        "annotations": _RO_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "host": {"type": "string", "enum": MANAGED_HOSTS},
                "container": {"type": "string"},
                "lines": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
            },
            "required": ["host", "container"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fleet_docker_health",
        "description": "Read sanitized health, restart count, ports, and networks (never env/secrets) for an allowlisted container.",
        "annotations": _RO_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "host": {"type": "string", "enum": MANAGED_HOSTS},
                "container": {"type": "string"},
            },
            "required": ["host", "container"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fleet_hw_check",
        "description": "Run a read-only hardware/host check (mounts, telemetry, usb, pstore, switch_controllers).",
        "annotations": _RO_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "host": {"type": "string", "enum": MANAGED_HOSTS},
                "check": {
                    "type": "string",
                    "enum": ["mounts", "telemetry", "usb", "pstore", "switch_controllers"],
                },
            },
            "required": ["host", "check"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fleet_unit_action",
        "description": "MUTATING: start, stop, restart, or reload an allowlisted systemd unit (requires user approval).",
        "annotations": _MUTATING_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "host": {"type": "string", "enum": MANAGED_HOSTS},
                "unit": {"type": "string"},
                "verb": {"type": "string", "enum": ["start", "stop", "restart", "reload"]},
            },
            "required": ["host", "unit", "verb"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fleet_docker_restart",
        "description": "MUTATING: restart an allowlisted Docker container such as 'dispatcharr' (requires user approval).",
        "annotations": _MUTATING_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "host": {"type": "string", "enum": MANAGED_HOSTS},
                "container": {"type": "string"},
            },
            "required": ["host", "container"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fleet_switch_controllers",
        "description": "MUTATING: apply Eden Switch controller preset (kills running Eden and rewrites qt-config.ini; requires user approval).",
        "annotations": _MUTATING_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "host": {"type": "string", "enum": MANAGED_HOSTS},
                "players": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 4,
                    "items": {"type": "string", "enum": ["8bitdo", "moonlight"]},
                },
            },
            "required": ["host", "players"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fleet_switch_update_metadata",
        "description": "MUTATING: regenerate Pegasus Frontend metadata and fix ROM ownership on phoenix86 (requires user approval).",
        "annotations": _MUTATING_OPEN_WORLD_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "host": {"type": "string", "enum": MANAGED_HOSTS},
            },
            "required": ["host"],
            "additionalProperties": False,
        },
    },
]

_TOOL_SCHEMAS = {t["name"]: t["inputSchema"] for t in TOOL_DEFINITIONS}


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
                raise RuntimeError("fleet-opsd response exceeded max size")
            chunks.append(chunk)
            if b"\n" in chunk:
                break
    raw = b"".join(chunks).split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
    if not raw:
        raise RuntimeError("Empty response from fleet-opsd")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise RuntimeError("Non-object response from fleet-opsd")
    return parsed


def _check_args(name: str, args: dict[str, Any]) -> None:
    schema = _TOOL_SCHEMAS[name]
    allowed_keys = set(schema["properties"].keys())
    extra = set(args.keys()) - allowed_keys
    if extra:
        raise ValueError(f"Unexpected argument(s): {', '.join(sorted(extra))}")
    for req in schema.get("required", []):
        if req not in args or args[req] is None:
            raise ValueError(f"Missing required argument: {req}")
    host = args.get("host")
    if host not in MANAGED_HOSTS:
        raise ValueError(f"Unsupported host: {host!r} (managed: {', '.join(MANAGED_HOSTS)})")


def call_tool(
    name: str,
    args: dict[str, Any],
    *,
    rpc_fn: Callable[[dict[str, Any]], dict[str, Any]] = rpc_call,
) -> dict[str, Any]:
    if name not in _TOOL_SCHEMAS:
        raise ValueError(f"Unknown fleet tool: {name}")
    if not isinstance(args, dict):
        raise ValueError("Tool arguments must be an object")
    _check_args(name, args)

    host = str(args["host"])
    action = name.removeprefix("fleet_")
    params = {k: v for k, v in args.items() if k != "host"}
    return rpc_fn({"host": host, "action": action, "params": params})


def _write_jsonrpc(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle_message(
    msg: Any,
    *,
    rpc_fn: Callable[[dict[str, Any]], dict[str, Any]] = rpc_call,
) -> dict[str, Any] | None:
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    msg_id = msg.get("id")
    method = msg.get("method")
    if not isinstance(method, str):
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32600, "message": "Invalid Request"}}
    params = msg.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": "Invalid params"}}

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        proto = str(params.get("protocolVersion") or "2024-11-05")
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOL_DEFINITIONS}}
    if method == "tools/call":
        tname = str(params.get("name") or "")
        targs = params.get("arguments")
        if targs is None:
            targs = {}
        try:
            res = call_tool(tname, targs, rpc_fn=rpc_fn)
            is_error = not bool(res.get("ok", False))
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                    "isError": is_error,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)}],
                    "isError": True,
                },
            }

    if msg_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            _write_jsonrpc({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        resp = handle_message(msg)
        if resp is not None:
            _write_jsonrpc(resp)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
