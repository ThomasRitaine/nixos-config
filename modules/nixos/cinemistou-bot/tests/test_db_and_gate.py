#!/usr/bin/env python3
"""Unit tests for StateDB, fail-closed PreToolUse gate, and MCP out-of-band identity."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

BOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BOT_DIR))

from db import StateDB  # noqa: E402
from mcp_server import TOOL_DEFINITIONS, call_tool, handle_message  # noqa: E402
from pretooluse_gate import evaluate_payload  # noqa: E402


class TestStateDB(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = StateDB(Path(self._tmp.name) / "state.db")

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_candidate_ownership_and_expiry(self) -> None:
        cand = {"title_clean": "Dune", "size_gb": 3.5, "episode_count": 1, "requires_approval": False}
        tokens = self.db.mint_candidates(
            requester_id="+33600000001",
            media_type="movie",
            external_id=438631,
            arr_id=1,
            title="Dune",
            year=2021,
            original_lang="eng",
            requested_lang="french",
            season_number=None,
            seasons_count=1,
            candidates=[cand],
            ttl_sec=60,
        )
        tok = tokens[0]
        # Owner can read before expiry.
        self.assertIsNotNone(self.db.get_candidate(tok, "+33600000001"))
        # Another user cannot steal token.
        self.assertIsNone(self.db.get_candidate(tok, "+33600000002"))
        # Admin can override ownership if needed.
        self.assertIsNotNone(self.db.get_candidate(tok, "admin", allow_admin_override=True))
        # Expired token is rejected.
        self.assertIsNone(self.db.get_candidate(tok, "+33600000001", now=int(time.time()) + 120))

    def test_request_deduplication_and_subscribers(self) -> None:
        cand = {"title_clean": "Dune", "size_gb": 3.5, "audio_class": "multi_vff"}
        req = self.db.create_request(
            requester_id="alice",
            media_type="movie",
            external_id=438631,
            arr_id=1,
            title="Dune",
            year=2021,
            original_lang="eng",
            requested_lang="french",
            season_number=None,
            status="downloading",
            candidate=cand,
        )
        dup = self.db.find_active_duplicate("movie", 438631, None, "french")
        self.assertIsNotNone(dup)
        self.assertEqual(dup["id"], req["id"])
        self.db.subscribe_requester(int(req["id"]), "bob")
        refreshed = self.db.get_request(int(req["id"]))
        self.assertEqual(set(refreshed["subscribers"]), {"alice", "bob"})

    def test_approval_tokens_atomic_single_use_and_pair_invalidation(self) -> None:
        req = self.db.create_request(
            requester_id="bob",
            media_type="series",
            external_id=81189,
            arr_id=2,
            title="Breaking Bad",
            year=2008,
            original_lang="eng",
            requested_lang="french",
            season_number=None,
            status="awaiting_approval",
            candidate={"size_gb": 38.4, "episode_count": 62},
        )
        approve_tok, deny_tok = self.db.create_approval_pair(int(req["id"]), ttl_sec=3600)
        self.assertNotEqual(approve_tok, deny_tok)

        # Consuming approve succeeds once.
        first = self.db.consume_approval_token(approve_tok)
        self.assertEqual(first, {"request_id": req["id"], "action": "approve", "status": "approved"})
        # Replaying approve fails.
        self.assertIsNone(self.db.consume_approval_token(approve_tok))
        # Paired deny token is ALSO invalidated atomically!
        self.assertIsNone(self.db.consume_approval_token(deny_tok))

    def test_approval_token_expiry(self) -> None:
        req = self.db.create_request(
            requester_id="bob",
            media_type="series",
            external_id=81189,
            arr_id=2,
            title="Breaking Bad",
            year=2008,
            original_lang="eng",
            requested_lang="french",
            season_number=None,
            status="awaiting_approval",
            candidate={"size_gb": 38.4, "episode_count": 62},
        )
        approve_tok, _ = self.db.create_approval_pair(int(req["id"]), ttl_sec=10)
        self.assertIsNone(self.db.consume_approval_token(approve_tok, now=int(time.time()) + 60))

    def test_wamid_deduplication(self) -> None:
        self.assertTrue(self.db.mark_wamid_seen("wamid.ABC"))
        self.assertFalse(self.db.mark_wamid_seen("wamid.ABC"))
        self.assertTrue(self.db.mark_wamid_seen("wamid.DEF"))


class TestPreToolUseGate(unittest.TestCase):
    def test_allowed_eager_and_lazy_tools(self) -> None:
        for tool in (
            "search_catalog",
            "check_library",
            "search_releases",
            "submit_request",
            "get_request_status",
            "list_tv_channels",
            "search_tv_guide",
        ):
            self.assertTrue(evaluate_payload({"toolCall": {"name": f"mcp_cinemistou_{tool}"}}))
            self.assertTrue(
                evaluate_payload(
                    {"toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "cinemistou", "ToolName": tool}}}
                )
            )

    def test_denied_tools(self) -> None:
        self.assertFalse(evaluate_payload({"toolCall": {"name": "run_command", "args": {"CommandLine": "id"}}}))
        self.assertFalse(evaluate_payload({"toolCall": {"name": "read_file", "args": {"Path": "/etc/passwd"}}}))
        self.assertFalse(evaluate_payload({"toolCall": {"name": "mcp_firecrawl_firecrawl_search"}}))
        self.assertFalse(
            evaluate_payload(
                {"toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "firecrawl", "ToolName": "search_catalog"}}}
            )
        )
        self.assertFalse(
            evaluate_payload(
                {"toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "cinemistou", "ToolName": "delete_movie"}}}
            )
        )

    def test_hook_subprocess_always_exits_zero_and_fails_closed(self) -> None:
        gate = BOT_DIR / "pretooluse_gate.py"
        for bad_input in ("", "{not-json", '{"toolCall": {"name": "run_command"}}'):
            proc = subprocess.run(
                [sys.executable, str(gate)],
                input=bad_input,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"Hook must exit 0 on {bad_input!r}")
            out = json.loads(proc.stdout)
            self.assertEqual(out["decision"], "deny")

        ok = subprocess.run(
            [sys.executable, str(gate)],
            input=json.dumps({"toolCall": {"name": "mcp_cinemistou_search_catalog"}}),
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(ok.returncode, 0)
        self.assertEqual(json.loads(ok.stdout)["decision"], "allow")


class TestMcpServer(unittest.TestCase):
    def test_tools_list_has_exactly_seven_tools_without_requester_id(self) -> None:
        resp = handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = resp["result"]["tools"]
        names = [t["name"] for t in tools]
        self.assertEqual(
            names,
            [
                "search_catalog",
                "check_library",
                "search_releases",
                "submit_request",
                "get_request_status",
                "list_tv_channels",
                "search_tv_guide",
            ],
        )
        for t in TOOL_DEFINITIONS:
            self.assertNotIn("requester_id", t["inputSchema"]["properties"])

    def test_out_of_band_requester_id_enforced(self) -> None:
        calls: list[tuple[str, dict]] = []

        def fake_rpc(method: str, params: dict) -> dict:
            calls.append((method, params))
            return {"ok": True}

        with mock.patch.dict(os.environ, {"CINEMISTOU_REQUESTER_ID": "+33611112222"}, clear=False):
            call_tool("submit_request", {"candidate_token": "cand_abc123"}, rpc_fn=fake_rpc)
            self.assertEqual(calls[0], ("grab", {"requester_id": "+33611112222", "candidate_token": "cand_abc123"}))

            call_tool("list_tv_channels", {"query": "canal+", "limit": 10}, rpc_fn=fake_rpc)
            self.assertEqual(calls[1], ("live_tv_channels", {"query": "canal+", "limit": 10}))

            call_tool(
                "search_tv_guide",
                {"query": "LDC", "channel": "Canal+", "when": "upcoming", "days": 5, "limit": 10},
                rpc_fn=fake_rpc,
            )
            self.assertEqual(
                calls[2],
                (
                    "live_tv_guide",
                    {
                        "query": "LDC",
                        "channel": "Canal+",
                        "category": "all",
                        "limit": 10,
                        "when": "upcoming",
                        "days": 5,
                    },
                ),
            )

            with self.assertRaises(ValueError):
                call_tool("submit_request", {"candidate_token": "cand_abc123", "requester_id": "admin"}, rpc_fn=fake_rpc)


if __name__ == "__main__":
    unittest.main()
