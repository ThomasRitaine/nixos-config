#!/usr/bin/env python3
"""Fail-closed PreToolUse hook for cinemistou-bot.

CRITICAL: Antigravity user/workspace PreToolUse hooks fail OPEN on non-zero exit
codes, crashes, or invalid JSON. Always exit 0 and print a JSON decision.
"""

from __future__ import annotations

import json
import sys

ALLOWED_TOOLS = frozenset(
    {
        "search_catalog",
        "check_library",
        "search_releases",
        "submit_request",
        "get_request_status",
        "list_tv_channels",
        "search_tv_guide",
    }
)
ALLOWED_EAGER_NAMES = frozenset(f"mcp_cinemistou_{t}" for t in ALLOWED_TOOLS)


def _deny(reason: str) -> None:
    sys.stdout.write(json.dumps({"decision": "deny", "reason": reason}) + "\n")
    sys.stdout.flush()


def _allow() -> None:
    sys.stdout.write(json.dumps({"decision": "allow"}) + "\n")
    sys.stdout.flush()


def evaluate_payload(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return False
    name = str(tool_call.get("name") or "")
    if name in ALLOWED_EAGER_NAMES:
        return True
    if name == "call_mcp_tool":
        args = tool_call.get("args")
        if not isinstance(args, dict):
            return False
        server = str(args.get("ServerName") or "")
        tool_name = str(args.get("ToolName") or "")
        return server == "cinemistou" and tool_name in ALLOWED_TOOLS
    return False


def main() -> int:
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            _deny("Empty PreToolUse payload")
            return 0
        payload = json.loads(raw)
        if evaluate_payload(payload):
            _allow()
        else:
            tc = payload.get("toolCall") if isinstance(payload, dict) else None
            name = tc.get("name") if isinstance(tc, dict) else "unknown"
            _deny(f"Tool '{name}' blocked by cinemistou-bot silo policy")
    except Exception:
        _deny("Internal PreToolUse gate error (fail-closed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
