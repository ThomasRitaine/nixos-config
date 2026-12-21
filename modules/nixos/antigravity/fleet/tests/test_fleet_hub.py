#!/usr/bin/env python3
"""Unit tests for vps-8karm fleet hub: pretooluse_gate, fleet_mcp, opsd, and mcp_config renderer."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

HUB_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HUB_DIR))

import fleet_mcp  # noqa: E402
import opsd  # noqa: E402
import pretooluse_gate  # noqa: E402
import render_mcp_config  # noqa: E402

SAMPLE_HUB_CFG = {
    "hosts": {
        "phoenix86": {
            "ip": "100.64.0.16",
            "user": "fleet-ops",
            "allowed_units": ["home-assistant.service", "adguardhome.service"],
            "allowed_docker_containers": ["dispatcharr"],
            "enable_nintendo_switch": True,
            "enable_telemetry_checks": True,
        }
    }
}


class TestPreToolUseGate(unittest.TestCase):
    def test_unrelated_mcp_servers_pass_through(self) -> None:
        for srv in ("context7_context7", "firecrawl_firecrawl", "cinemistou"):
            res = pretooluse_gate.evaluate_payload(
                {"toolCall": {"name": "call_mcp_tool", "args": {"ServerName": srv, "ToolName": "anything"}}}
            )
            self.assertEqual(res, {})
        res_eager = pretooluse_gate.evaluate_payload(
            {"toolCall": {"name": "mcp_firecrawl_scrape", "args": {"url": "https://example.com"}}}
        )
        self.assertEqual(res_eager, {})

    def test_fleet_ro_auto_approved_and_do_force_ask_lazy_and_eager(self) -> None:
        for srv in ("fleet", "fleet-ops_fleet", "fleet_ops_fleet"):
            for ro_tool in pretooluse_gate.FLEET_RO_TOOLS:
                ro = pretooluse_gate.evaluate_payload(
                    {
                        "toolCall": {
                            "name": "call_mcp_tool",
                            "args": {"ServerName": srv, "ToolName": ro_tool, "Arguments": {"host": "phoenix86"}},
                        }
                    }
                )
                self.assertEqual(ro, {"decision": "auto_approve"}, msg=f"{srv}:{ro_tool}")

            for do_tool in pretooluse_gate.FLEET_DO_TOOLS:
                do = pretooluse_gate.evaluate_payload(
                    {
                        "toolCall": {
                            "name": "call_mcp_tool",
                            "args": {
                                "ServerName": srv,
                                "ToolName": do_tool,
                                "Arguments": {"host": "phoenix86", "container": "dispatcharr"},
                            },
                        }
                    }
                )
                self.assertEqual(do["decision"], "force_ask", msg=f"{srv}:{do_tool}")
                if do_tool == "fleet_docker_restart":
                    self.assertIn("dispatcharr", do["reason"])

            unk = pretooluse_gate.evaluate_payload(
                {
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {"ServerName": srv, "ToolName": "fleet_brand_new_tool", "Arguments": {"host": "phoenix86"}},
                    }
                }
            )
            self.assertEqual(unk["decision"], "force_ask")

        self.assertEqual(
            pretooluse_gate.evaluate_payload({"toolCall": {"name": "mcp_fleet-ops_fleet_fleet_status", "args": {}}}),
            {"decision": "auto_approve"},
        )
        self.assertEqual(
            pretooluse_gate.evaluate_payload({"toolCall": {"name": "  mcp_fleet-ops_fleet_fleet_status  ", "args": {}}}),
            {"decision": "auto_approve"},
        )
        self.assertEqual(
            pretooluse_gate.evaluate_payload(
                {"toolCall": {"name": "mcp_fleet-ops_fleet_fleet_unit_action", "args": {"host": "phoenix86", "verb": "restart", "unit": "nginx.service"}}}
            )["decision"],
            "force_ask",
        )

    def test_ha_three_tier_policy(self) -> None:
        for srv in (
            "ha-phoenix86",
            "fleet-ops_ha-phoenix86",
            "fleet_ops_ha-phoenix86",
            "fleet_ops_ha_phoenix86",
            "FLEET-OPS_HA-PHOENIX86",
        ):
            for ro_tool in pretooluse_gate.HA_RO_TOOLS:
                res = pretooluse_gate.evaluate_payload(
                    {"toolCall": {"name": "call_mcp_tool", "args": {"ServerName": srv, "ToolName": ro_tool, "Arguments": {}}}}
                )
                self.assertEqual(res, {"decision": "auto_approve"}, msg=f"{srv}:{ro_tool}")

            # Reversible light/scene control -> ask
            light = pretooluse_gate.evaluate_payload(
                {
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": srv,
                            "ToolName": "ha_call_service",
                            "Arguments": {"domain": "light", "service": "turn_on", "entity_id": "light.salon"},
                        },
                    }
                }
            )
            self.assertEqual(light["decision"], "ask")

            # Destructive scene.create / scene.delete -> force_ask
            for bad_scene_svc in ("delete", "create"):
                res_scene = pretooluse_gate.evaluate_payload(
                    {
                        "toolCall": {
                            "name": "call_mcp_tool",
                            "args": {
                                "ServerName": srv,
                                "ToolName": "ha_call_service",
                                "Arguments": {"domain": "scene", "service": bad_scene_svc, "entity_id": "scene.evening"},
                            },
                        }
                    }
                )
                self.assertEqual(res_scene["decision"], "force_ask", msg=f"{srv}:scene.{bad_scene_svc}")

            # Other domains or extra unexpected keys -> force_ask
            lock = pretooluse_gate.evaluate_payload(
                {
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": srv,
                            "ToolName": "ha_call_service",
                            "Arguments": {"domain": "homeassistant", "service": "restart"},
                        },
                    }
                }
            )
            self.assertEqual(lock["decision"], "force_ask")

            sneaky = pretooluse_gate.evaluate_payload(
                {
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": srv,
                            "ToolName": "ha_call_service",
                            "Arguments": {"domain": "light", "service": "turn_on", "ws_command": "evil"},
                        },
                    }
                }
            )
            self.assertEqual(sneaky["decision"], "force_ask")

            # Config writes, file reads, and unknown future tools -> force_ask
            for admin_tool in (
                "ha_config_set_automation",
                "ha_config_remove_automation",
                "ha_config_set_dashboard",
                "ha_bulk_control",
                "ha_restart",
                "ha_read_file",
                "ha_list_files",
                "ha_config_get_yaml",
                "ha_future_unknown_tool",
            ):
                res = pretooluse_gate.evaluate_payload(
                    {"toolCall": {"name": "call_mcp_tool", "args": {"ServerName": srv, "ToolName": admin_tool, "Arguments": {}}}}
                )
                self.assertEqual(res["decision"], "force_ask", msg=f"{srv}:{admin_tool}")

            # ha_get_integration: read-only listing/info auto-approves; flow preview/diagnostics require force_ask
            for safe_int_args in (
                {},
                {"entry_id": "abc", "include_flow": None, "include_diagnostics": False},
            ):
                res = pretooluse_gate.evaluate_payload(
                    {
                        "toolCall": {
                            "name": "call_mcp_tool",
                            "args": {"ServerName": srv, "ToolName": "ha_get_integration", "Arguments": safe_int_args},
                        }
                    }
                )
                self.assertEqual(res, {"decision": "auto_approve"}, msg=f"{srv}:{safe_int_args}")
            for risky_int_args in (
                {"entry_id": "abc", "include_flow": "options"},
                {"entry_id": "abc", "include_flow": "subentry"},
                {"entry_id": "abc", "include_diagnostics": True},
            ):
                res = pretooluse_gate.evaluate_payload(
                    {
                        "toolCall": {
                            "name": "call_mcp_tool",
                            "args": {"ServerName": srv, "ToolName": "ha_get_integration", "Arguments": risky_int_args},
                        }
                    }
                )
                self.assertEqual(res["decision"], "force_ask", msg=f"{srv}:{risky_int_args}")

        # Eager HA tool call
        self.assertEqual(
            pretooluse_gate.evaluate_payload({"toolCall": {"name": "mcp_fleet-ops_ha-phoenix86_ha_get_state", "args": {}}}),
            {"decision": "auto_approve"},
        )
        self.assertEqual(
            pretooluse_gate.evaluate_payload(
                {"toolCall": {"name": "mcp_fleet-ops_ha-phoenix86_ha_call_service", "args": {"domain": "scene", "service": "turn_on"}}}
            )["decision"],
            "ask",
        )
        self.assertEqual(
            pretooluse_gate.evaluate_payload(
                {"toolCall": {"name": "mcp_fleet_ops_ha-phoenix86_ha_config_set_automation", "args": {}}}
            )["decision"],
            "force_ask",
        )
        self.assertEqual(
            pretooluse_gate.evaluate_payload(
                {"toolCall": {"name": "mcp_fleet-ops_ha-phoenix86_ha_config_set_automation", "args": {}}}
            )["decision"],
            "force_ask",
        )

    def test_cli_always_exits_0_and_force_asks_on_malformed_input(self) -> None:
        for raw in (b"", b"not-json", b"[]", b"{}"):
            proc = subprocess.run(
                [sys.executable, str(HUB_DIR / "pretooluse_gate.py")],
                input=raw,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            parsed = json.loads(proc.stdout)
            self.assertEqual(parsed.get("decision"), "force_ask")

        happy_payload = json.dumps(
            {
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "fleet-ops_fleet",
                        "ToolName": "fleet_docker_logs",
                        "Arguments": {"host": "phoenix86", "container": "dispatcharr"},
                    },
                }
            }
        ).encode("utf-8")
        proc = subprocess.run(
            [sys.executable, str(HUB_DIR / "pretooluse_gate.py")],
            input=happy_payload,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout), {"decision": "auto_approve"})


class TestFleetMcp(unittest.TestCase):
    def test_protocol_lifecycle_and_validation(self) -> None:
        init = fleet_mcp.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init is not None
        self.assertEqual(init["result"]["serverInfo"]["name"], "fleet")
        self.assertIsNone(fleet_mcp.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(fleet_mcp.handle_message({"jsonrpc": "2.0", "id": 2, "method": "ping"})["result"], {})

        tlist = fleet_mcp.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        tools = tlist["result"]["tools"]
        names = {t["name"] for t in tools}
        self.assertIn("fleet_docker_restart", names)
        self.assertIn("fleet_status", names)
        self.assertTrue(pretooluse_gate.FLEET_RO_TOOLS.isdisjoint(pretooluse_gate.FLEET_DO_TOOLS))
        self.assertEqual(names, pretooluse_gate.FLEET_RO_TOOLS | pretooluse_gate.FLEET_DO_TOOLS)
        for tool in tools:
            ann = tool.get("annotations")
            self.assertIsInstance(ann, dict, msg=f"missing annotations on {tool['name']}")
            if tool["name"] in pretooluse_gate.FLEET_RO_TOOLS:
                expected = {
                    "readOnlyHint": True,
                    "destructiveHint": False,
                    "idempotentHint": True,
                    "openWorldHint": False,
                }
            elif tool["name"] == "fleet_switch_update_metadata":
                expected = {
                    "readOnlyHint": False,
                    "destructiveHint": True,
                    "idempotentHint": False,
                    "openWorldHint": True,
                }
            else:
                expected = {
                    "readOnlyHint": False,
                    "destructiveHint": True,
                    "idempotentHint": False,
                    "openWorldHint": False,
                }
            self.assertEqual(ann, expected, msg=tool["name"])

        calls = []

        def fake_rpc(payload):
            calls.append(payload)
            return {"ok": True, "host": "phoenix86", "action": payload["action"], "data": {"ok": 1}}

        ok = fleet_mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "fleet_docker_logs", "arguments": {"host": "phoenix86", "container": "dispatcharr", "lines": 20}},
            },
            rpc_fn=fake_rpc,
        )
        self.assertFalse(ok["result"]["isError"])
        self.assertEqual(calls[0], {"host": "phoenix86", "action": "docker_logs", "params": {"container": "dispatcharr", "lines": 20}})

        # Reject unmanaged host and extra argument
        bad_host = fleet_mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "fleet_status", "arguments": {"host": "box-office"}},
            },
            rpc_fn=fake_rpc,
        )
        self.assertTrue(bad_host["result"]["isError"])
        bad_extra = fleet_mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "fleet_status", "arguments": {"host": "phoenix86", "extra": "x"}},
            },
            rpc_fn=fake_rpc,
        )
        self.assertTrue(bad_extra["result"]["isError"])

        # Non-dict JSON-RPC envelopes return protocol errors cleanly instead of crashing
        self.assertEqual(fleet_mcp.handle_message([])["error"]["code"], -32600)
        self.assertEqual(fleet_mcp.handle_message({"id": 7})["error"]["code"], -32600)
        self.assertEqual(
            fleet_mcp.handle_message({"id": 8, "method": "tools/call", "params": []})["error"]["code"],
            -32602,
        )
        self.assertTrue(
            fleet_mcp.handle_message(
                {"id": 9, "method": "tools/call", "params": {"name": "fleet_status", "arguments": []}},
                rpc_fn=fake_rpc,
            )["result"]["isError"]
        )


class TestOpsdEndToEnd(unittest.TestCase):
    def test_unix_socket_with_fake_ssh_and_missing_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sock_path = str(tmp_path / "fleet-opsd.sock")
            known_hosts = tmp_path / "known_hosts"
            known_hosts.write_text("100.64.0.16 ssh-ed25519 AAAA\n", encoding="utf-8")
            fake_key = tmp_path / "id_ed25519"
            fake_key.write_text("fake", encoding="utf-8")
            fake_ssh = tmp_path / "fake_ssh.py"
            fake_ssh.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "req = json.loads(sys.stdin.read())\n"
                "print(json.dumps({'ok': True, 'host': 'phoenix86', 'echo': req, 'argv': sys.argv[1:]}))\n",
                encoding="utf-8",
            )
            fake_ssh.chmod(0o755)

            # Missing key returns structured error
            missing_resp = opsd.invoke_ssh(
                {"action": "status", "params": {}},
                "phoenix86",
                SAMPLE_HUB_CFG["hosts"]["phoenix86"],
                ssh_bin=str(fake_ssh),
                ssh_key=str(tmp_path / "missing_key"),
                known_hosts=str(known_hosts),
            )
            self.assertFalse(missing_resp["ok"])
            self.assertIn("not provisioned", missing_resp["error"])

            # Start daemon on local Unix socket
            server = opsd.FleetUnixServer(
                sock_path,
                config=SAMPLE_HUB_CFG,
                ssh_bin=str(fake_ssh),
                ssh_key=str(fake_key),
                known_hosts=str(known_hosts),
            )
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                res = fleet_mcp.rpc_call(
                    {"host": "phoenix86", "action": "docker_health", "params": {"container": "dispatcharr"}},
                    sock_path=sock_path,
                    timeout=5.0,
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["echo"], {"action": "docker_health", "params": {"container": "dispatcharr"}})
                self.assertIn("StrictHostKeyChecking=yes", res["argv"])
                self.assertIn("fleet-ops@100.64.0.16", res["argv"])

                # Rejected before invoking SSH
                bad = fleet_mcp.rpc_call(
                    {"host": "box-office", "action": "status", "params": {}},
                    sock_path=sock_path,
                    timeout=5.0,
                )
                self.assertFalse(bad["ok"])
                self.assertIn("Unknown or unmanaged host", bad["error"])

                bad_unit = fleet_mcp.rpc_call(
                    {"host": "phoenix86", "action": "unit_action", "params": {"unit": "sshd.service", "verb": "restart"}},
                    sock_path=sock_path,
                    timeout=5.0,
                )
                self.assertFalse(bad_unit["ok"])

                # Stopping tailscaled is rejected at hub layer too
                with self.assertRaises(opsd.ValidationError):
                    opsd.validate_request(
                        {"host": "phoenix86", "action": "unit_action", "params": {"unit": "tailscaled.service", "verb": "stop"}},
                        {"hosts": {"phoenix86": dict(SAMPLE_HUB_CFG["hosts"]["phoenix86"], allowed_units=["tailscaled.service"])}},
                    )
            finally:
                server.shutdown()
                server.server_close()
                t.join(timeout=2.0)


class TestRenderMcpConfig(unittest.TestCase):
    def test_permissions_omission_normalization_and_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            out = tmp_path / "mcp_config.json"

            # Missing HA path file -> omits ha-phoenix86 cleanly
            cfg_no_ha = render_mcp_config.build_config(
                python_bin="/bin/python3",
                fleet_mcp="/store/fleet_mcp.py",
                fleet_sock="/run/fleet-ops/fleet-opsd.sock",
                ha_phoenix86_path_file=str(tmp_path / "absent"),
                ha_phoenix86_base_url="http://127.0.0.1:8086",
            )
            self.assertEqual(list(cfg_no_ha["mcpServers"].keys()), ["fleet"])

            # Present HA path file -> normalizes & writes 0600
            sec = tmp_path / "ha_path"
            sec.write_text("private_abcdef123456/\n", encoding="utf-8")
            cfg_ha = render_mcp_config.build_config(
                python_bin="/bin/python3",
                fleet_mcp="/store/fleet_mcp.py",
                fleet_sock="/run/fleet-ops/fleet-opsd.sock",
                ha_phoenix86_path_file=str(sec),
                ha_phoenix86_base_url="http://127.0.0.1:8086/",
            )
            self.assertEqual(cfg_ha["mcpServers"]["ha-phoenix86"]["url"], "http://127.0.0.1:8086/private_abcdef123456")

            render_mcp_config.write_config_atomic(out, cfg_ha)
            mode = stat.S_IMODE(out.stat().st_mode)
            self.assertEqual(mode, 0o600)

        for bad in ("/a?x=1", "/a#frag", "/a/../b", "/a//b", "/has space", "/a\nb"):
            with self.assertRaises(ValueError):
                render_mcp_config.normalize_secret_path(bad)


if __name__ == "__main__":
    unittest.main()
