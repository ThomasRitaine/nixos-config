#!/usr/bin/env python3
"""Narrow 7-tool stdio MCP server ('cinemistou') talking to cinemistou-reqd over Unix socket.

Security invariant: requester_id is bound STRICTLY out-of-band via CINEMISTOU_REQUESTER_ID
environment variable and is NEVER accepted from LLM tool arguments.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

from req_cli import rpc_call

SERVER_NAME = "cinemistou"
SERVER_VERSION = "1.0.0"

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "search_catalog",
        "description": "Search movies and/or TV series via Radarr and Sonarr. Returns canonical TMDB/TVDB IDs, years, IMDb URLs, runtime, seasons, and short synopsis.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Title, franchise, or search query."},
                "media_type": {
                    "type": "string",
                    "enum": ["movie", "series", "any"],
                    "default": "any",
                    "description": "Restrict to movie, series, or search both.",
                },
                "year": {"type": "integer", "description": "Optional release year filter."},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "check_library",
        "description": "Check whether a confirmed movie (TMDB ID) or TV series (TVDB ID) already exists on Cinemistou and inspect its audio/subtitle languages.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "media_type": {"type": "string", "enum": ["movie", "series"]},
                "external_id": {"type": "integer", "description": "tmdb_id for movies, tvdb_id for series."},
            },
            "required": ["media_type", "external_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_releases",
        "description": "Search and deterministically rank torrent releases for a confirmed title. Returns opaque candidate_token values plus fallback_options when dual-audio French is unavailable.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "media_type": {"type": "string", "enum": ["movie", "series"]},
                "external_id": {"type": "integer", "description": "tmdb_id for movies, tvdb_id for series."},
                "requested_lang": {
                    "type": "string",
                    "enum": ["original", "french", "french-only", "vostfr"],
                    "description": "Use 'original' if unspecified, 'french' for French requests (dual-audio if non-French original), 'french-only' or 'vostfr' only after user chooses a fallback.",
                },
                "season_number": {"type": "integer", "description": "Specific season number for TV series."},
                "seasons_count": {
                    "type": "integer",
                    "minimum": 1,
                    "default": 1,
                    "description": "Total number of seasons being requested in this batch.",
                },
                "allow_low_seeders": {
                    "type": "boolean",
                    "default": False,
                    "description": "Set true only after warning the user about a 1-seeder release.",
                },
            },
            "required": ["media_type", "external_id", "requested_lang"],
            "additionalProperties": False,
        },
    },
    {
        "name": "submit_request",
        "description": "Submit a confirmed media request using an opaque candidate_token previously returned by search_releases.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "candidate_token": {
                    "type": "string",
                    "description": "Opaque token (e.g. cand_...) returned by search_releases.",
                },
            },
            "required": ["candidate_token"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_request_status",
        "description": "Check the status of the current user's active or recent Cinemistou requests.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "integer", "description": "Optional specific request ID."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 10},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "list_tv_channels",
        "description": "List available Live TV channels on Cinemistou with their channel number and currently airing program.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional channel name/number filter (e.g. 'canal+', 'bein', 'tf1', 'rmc')."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 60, "default": 30},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "search_tv_guide",
        "description": "Search the Live TV program guide (EPG) on Cinemistou in Europe/Paris time. Handles French sports aliases (LDC, PSG, F1, Ligue 1, etc.) and live/tonight/tomorrow/upcoming schedules.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional program/match/competition query (e.g. 'LDC', 'PSG', 'Formule 1')."},
                "channel": {"type": "string", "description": "Optional channel filter (e.g. 'Canal+', 'beIN', 'TF1', 'FR2')."},
                "when": {
                    "type": "string",
                    "enum": ["now", "tonight", "today", "tomorrow", "upcoming"],
                    "description": "Time window in Paris time (defaults to 'upcoming' with query, 'tonight' without).",
                },
                "category": {
                    "type": "string",
                    "enum": ["all", "sports", "movie", "series", "news", "kids"],
                    "default": "all",
                },
                "days": {"type": "integer", "minimum": 1, "maximum": 7, "description": "Days ahead for 'upcoming' window (default 7 with query, else 2)."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 15},
            },
            "additionalProperties": False,
        },
    },
]

_TOOL_NAMES = frozenset(t["name"] for t in TOOL_DEFINITIONS)


def _get_requester_id() -> str:
    rid = os.environ.get("CINEMISTOU_REQUESTER_ID", "").strip()
    if not rid:
        raise RuntimeError("Missing out-of-band CINEMISTOU_REQUESTER_ID")
    return rid


def call_tool(name: str, args: dict[str, Any], *, rpc_fn: Any = rpc_call) -> Any:
    if name not in _TOOL_NAMES:
        raise ValueError(f"Tool not permitted: {name}")
    if not isinstance(args, dict):
        raise ValueError("Tool arguments must be an object")

    # Never trust requester_id supplied inside LLM tool arguments.
    if "requester_id" in args:
        raise ValueError("requester_id cannot be specified by the model")

    requester_id = _get_requester_id()

    if name == "search_catalog":
        return rpc_fn(
            "lookup",
            {
                "query": str(args.get("query") or ""),
                "media_type": str(args.get("media_type") or "any"),
                "year": args.get("year"),
            },
        )
    if name == "check_library":
        return rpc_fn(
            "check_library",
            {
                "media_type": str(args.get("media_type") or ""),
                "external_id": int(args.get("external_id") or 0),
            },
        )
    if name == "search_releases":
        return rpc_fn(
            "search_releases",
            {
                "requester_id": requester_id,
                "media_type": str(args.get("media_type") or ""),
                "external_id": int(args.get("external_id") or 0),
                "requested_lang": str(args.get("requested_lang") or "original"),
                "season_number": args.get("season_number"),
                "seasons_count": int(args.get("seasons_count") or 1),
                "allow_low_seeders": bool(args.get("allow_low_seeders")),
            },
        )
    if name == "submit_request":
        return rpc_fn(
            "grab",
            {
                "requester_id": requester_id,
                "candidate_token": str(args.get("candidate_token") or ""),
            },
        )
    if name == "get_request_status":
        return rpc_fn(
            "status",
            {
                "requester_id": requester_id,
                "request_id": args.get("request_id"),
                "limit": int(args.get("limit") or 10),
            },
        )
    if name == "list_tv_channels":
        return rpc_fn(
            "live_tv_channels",
            {
                "query": str(args.get("query") or ""),
                "limit": int(args.get("limit") or 30),
            },
        )
    if name == "search_tv_guide":
        params: dict[str, Any] = {
            "query": str(args.get("query") or ""),
            "channel": str(args.get("channel") or ""),
            "category": str(args.get("category") or "all"),
            "limit": int(args.get("limit") or 15),
        }
        if args.get("when") is not None:
            params["when"] = str(args["when"])
        if args.get("days") is not None:
            params["days"] = int(args["days"])
        return rpc_fn("live_tv_guide", params)
    raise ValueError(f"Unhandled tool: {name}")


def _write_jsonrpc(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    msg_id = msg.get("id")
    method = str(msg.get("method") or "")
    params = msg.get("params") or {}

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
        targs = params.get("arguments") or {}
        try:
            res = call_tool(tname, targs)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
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
