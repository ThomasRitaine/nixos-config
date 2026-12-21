#!/usr/bin/env python3
"""Unit tests for fleet-agent spoke dispatcher, docker_helper, and controller reader."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

MOD_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MOD_DIR))

import dispatch  # noqa: E402
import docker_helper  # noqa: E402
import read_switch_controllers  # noqa: E402

SAMPLE_CFG = {
    "host": "phoenix86",
    "allowed_units": ["home-assistant.service", "adguardhome.service", "phoenix-telemetry.service"],
    "allowed_docker_containers": ["dispatcharr"],
    "enable_nintendo_switch": True,
    "enable_telemetry_checks": True,
    "monitored_mounts": ["/"],
    "sudo_bin": "/run/wrappers/bin/sudo",
    "docker_helper_bin": "/nix/store/fake/bin/fleet-docker-helper",
    "switch_controllers_helper_bin": "/nix/store/fake/bin/fleet-switch-controllers-helper",
    "switch_read_controllers_bin": "/nix/store/fake/bin/fleet-switch-read-controllers",
    "switch_update_metadata_bin": "/nix/store/fake/bin/fleet-switch-update-metadata",
}


class TestDispatch(unittest.TestCase):
    def test_rejects_non_allowlisted_and_critical_units(self) -> None:
        for unit in ("sshd.service", "phoenix-liveness.service", "firewall.service", "poweroff.target"):
            res = dispatch.dispatch({"action": "unit_status", "params": {"unit": unit}}, SAMPLE_CFG)
            self.assertFalse(res["ok"])
            self.assertIn("not allowlisted", res["error"])

            res2 = dispatch.dispatch(
                {"action": "unit_action", "params": {"unit": unit, "verb": "restart"}},
                SAMPLE_CFG,
            )
            self.assertFalse(res2["ok"])

    def test_unit_status_accepts_exit_code_3(self) -> None:
        def fake_run(argv, **_kwargs):
            if argv[1] == "status":
                return subprocess.CompletedProcess(argv, 3, stdout="inactive (dead)\n", stderr="")
            return subprocess.CompletedProcess(argv, 3, stdout="inactive\n", stderr="")

        with mock.patch("dispatch.subprocess.run", side_effect=fake_run):
            res = dispatch.dispatch(
                {"action": "unit_status", "params": {"unit": "home-assistant.service"}},
                SAMPLE_CFG,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["data"]["active_state"], "inactive")
        self.assertEqual(res["data"]["exit_code"], 3)

    def test_logs_validates_lines_and_since(self) -> None:
        for bad_lines in (0, -5, 501, "10", True):
            res = dispatch.dispatch(
                {"action": "logs", "params": {"unit": "home-assistant.service", "lines": bad_lines}},
                SAMPLE_CFG,
            )
            self.assertFalse(res["ok"])

        for bad_since in ("--evil", "1h; id", "yesterday\nrm", "2026-01-01 $(id)", "2h\n"):
            res = dispatch.dispatch(
                {"action": "logs", "params": {"unit": "home-assistant.service", "since": bad_since}},
                SAMPLE_CFG,
            )
            self.assertFalse(res["ok"])

        self.assertFalse(dispatch.dispatch({"action": "status", "params": []}, SAMPLE_CFG)["ok"])

        captured = []
        captured_kwargs = []

        def fake_run(argv, **kwargs):
            captured.append(argv)
            captured_kwargs.append(kwargs)
            return subprocess.CompletedProcess(argv, 0, stdout="line1\n", stderr="")

        with mock.patch("dispatch.subprocess.run", side_effect=fake_run):
            res = dispatch.dispatch(
                {"action": "logs", "params": {"unit": "home-assistant.service", "lines": 25, "since": "2h"}},
                SAMPLE_CFG,
            )
            res_neg = dispatch.dispatch(
                {"action": "logs", "params": {"unit": "home-assistant.service", "lines": 10, "since": "-30m"}},
                SAMPLE_CFG,
            )
        self.assertTrue(res["ok"])
        self.assertTrue(res_neg["ok"])
        self.assertEqual(captured_kwargs[0].get("stdout"), subprocess.PIPE)
        self.assertEqual(captured_kwargs[0].get("stderr"), subprocess.STDOUT)
        self.assertNotIn("capture_output", captured_kwargs[0])
        self.assertEqual(
            captured[0],
            ["journalctl", "--no-pager", "-o", "short-iso", "-n", "25", "-u", "home-assistant.service", "--since", "-2h"],
        )
        self.assertEqual(
            captured[1],
            ["journalctl", "--no-pager", "-o", "short-iso", "-n", "10", "-u", "home-assistant.service", "--since", "-30m"],
        )

    def test_logs_truncates_tail_on_line_boundary_and_merges_stderr(self) -> None:
        lines = [f"OLD_{i:04d} " + ("a" * 90) for i in range(400)]
        lines.append("NEW_É_MARKER_END")
        payload = "\n".join(lines) + "\n"
        with mock.patch(
            "dispatch.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, stdout=payload, stderr=None),
        ) as mrun:
            res = dispatch.dispatch(
                {"action": "logs", "params": {"unit": "home-assistant.service", "lines": 401}},
                SAMPLE_CFG,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(mrun.call_args.kwargs.get("stdout"), subprocess.PIPE)
        self.assertEqual(mrun.call_args.kwargs.get("stderr"), subprocess.STDOUT)
        self.assertNotIn("capture_output", mrun.call_args.kwargs)
        data = res["data"]
        self.assertTrue(data["truncated"])
        self.assertLessEqual(len(data["output"].encode("utf-8")), dispatch.MAX_TEXT_BYTES)
        self.assertTrue(data["output"].endswith("NEW_É_MARKER_END\n"))
        self.assertNotIn("OLD_0000", data["output"])
        # First retained line starts cleanly at a full line boundary.
        first_line = data["output"].splitlines()[0]
        self.assertTrue(first_line.startswith("OLD_"), first_line)

        # Single line exceeding MAX_TEXT_BYTES still keeps tail without dropping everything.
        huge_single = "H" * 1000 + "é" * (dispatch.MAX_TEXT_BYTES // 2) + "TAIL_END"
        out, truncated = dispatch._truncate_text(huge_single, tail=True)
        self.assertTrue(truncated)
        self.assertLessEqual(len(out.encode("utf-8")), dispatch.MAX_TEXT_BYTES)
        self.assertTrue(out.endswith("TAIL_END"))
        self.assertFalse(out.startswith("HHH"))

    def test_unit_status_and_telemetry_merge_stderr_while_structured_cmds_keep_capture_output(self) -> None:
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr=None)

        with mock.patch("dispatch.subprocess.run", side_effect=fake_run):
            dispatch.dispatch({"action": "unit_status", "params": {"unit": "home-assistant.service"}}, SAMPLE_CFG)
            dispatch.dispatch({"action": "hw_check", "params": {"check": "telemetry"}}, SAMPLE_CFG)

        # systemctl status merges stderr; systemctl is-active keeps capture_output=True.
        self.assertEqual(calls[0][1].get("stdout"), subprocess.PIPE)
        self.assertEqual(calls[0][1].get("stderr"), subprocess.STDOUT)
        self.assertTrue(calls[1][1].get("capture_output"))
        # telemetry journalctl merges stderr.
        self.assertEqual(calls[2][1].get("stdout"), subprocess.PIPE)
        self.assertEqual(calls[2][1].get("stderr"), subprocess.STDOUT)

    def test_merged_stderr_nonzero_exit_keeps_error_tail_and_switch_merges_stderr(self) -> None:
        long_err = ("X" * 3000) + "REAL_FINAL_ERROR"
        with mock.patch(
            "dispatch.subprocess.run",
            return_value=subprocess.CompletedProcess([], 1, stdout=long_err, stderr=None),
        ):
            res = dispatch.dispatch(
                {"action": "logs", "params": {"unit": "home-assistant.service", "lines": 10}},
                SAMPLE_CFG,
            )
        self.assertFalse(res["ok"])
        self.assertIn("REAL_FINAL_ERROR", res["error"])
        self.assertNotIn("X" * 2100, res["error"])

        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr=None)

        with mock.patch("dispatch.subprocess.run", side_effect=fake_run):
            dispatch.dispatch({"action": "switch_controllers", "params": {"players": ["8bitdo"]}}, SAMPLE_CFG)
            dispatch.dispatch({"action": "switch_update_metadata", "params": {}}, SAMPLE_CFG)
        self.assertEqual(calls[0][1].get("stderr"), subprocess.STDOUT)
        self.assertEqual(calls[1][1].get("stderr"), subprocess.STDOUT)

    def test_unit_action_blocks_stopping_tailscaled(self) -> None:
        cfg = dict(SAMPLE_CFG, allowed_units=SAMPLE_CFG["allowed_units"] + ["tailscaled.service"])
        res_stop = dispatch.dispatch(
            {"action": "unit_action", "params": {"unit": "tailscaled.service", "verb": "stop"}},
            cfg,
        )
        self.assertFalse(res_stop["ok"])
        self.assertIn("blocked", res_stop["error"])

        with mock.patch(
            "dispatch.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, stdout="active\n", stderr=""),
        ):
            res_restart = dispatch.dispatch(
                {"action": "unit_action", "params": {"unit": "tailscaled.service", "verb": "restart"}},
                cfg,
            )
        self.assertTrue(res_restart["ok"])

    def test_df_mounts_flags_unmounted_nofail_mount(self) -> None:
        def fake_run(argv, **_kwargs):
            if argv[0] == "findmnt":
                return subprocess.CompletedProcess(argv, 0, stdout="/\n/boot\n", stderr="")
            raise AssertionError(f"df should not be called for unmounted path: {argv}")

        with mock.patch("dispatch.os.path.exists", return_value=True), mock.patch(
            "dispatch.subprocess.run", side_effect=fake_run
        ):
            res = dispatch._df_mounts(["/mnt/wd-elements"], human=False)
        self.assertEqual(res, [{"mount": "/mnt/wd-elements", "present": True, "mounted": False}])

    def test_unit_action_uses_no_ask_password_and_checks_verb(self) -> None:
        bad = dispatch.dispatch(
            {"action": "unit_action", "params": {"unit": "home-assistant.service", "verb": "enable"}},
            SAMPLE_CFG,
        )
        self.assertFalse(bad["ok"])

        captured = []

        def fake_run(argv, **_kwargs):
            captured.append(argv)
            if "is-active" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="active\n", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        with mock.patch("dispatch.subprocess.run", side_effect=fake_run):
            res = dispatch.dispatch(
                {"action": "unit_action", "params": {"unit": "home-assistant.service", "verb": "restart"}},
                SAMPLE_CFG,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["data"]["active_state"], "active")
        self.assertEqual(
            captured[0],
            ["systemctl", "--no-ask-password", "restart", "--", "home-assistant.service"],
        )

    def test_switch_controllers_validation_and_sudo_user(self) -> None:
        for bad_players in ([], ["xbox"], ["8bitdo"] * 5, "moonlight"):
            res = dispatch.dispatch(
                {"action": "switch_controllers", "params": {"players": bad_players}},
                SAMPLE_CFG,
            )
            self.assertFalse(res["ok"])

        captured = []

        def fake_run(argv, **_kwargs):
            captured.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout="Applied preset: 8bitdo + moonlight\n", stderr="")

        with mock.patch("dispatch.subprocess.run", side_effect=fake_run):
            res = dispatch.dispatch(
                {"action": "switch_controllers", "params": {"players": ["8bitdo", "moonlight"]}},
                SAMPLE_CFG,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(
            captured[0],
            [
                "/run/wrappers/bin/sudo",
                "-n",
                "-u",
                "nintendo-switch",
                "/nix/store/fake/bin/fleet-switch-controllers-helper",
                "8bitdo",
                "moonlight",
            ],
        )

    def test_docker_routing_rejects_unlisted_container(self) -> None:
        res = dispatch.dispatch(
            {"action": "docker_restart", "params": {"container": "traefik"}},
            SAMPLE_CFG,
        )
        self.assertFalse(res["ok"])
        self.assertIn("not allowlisted", res["error"])

    def test_hw_check_feature_flags(self) -> None:
        minimal = dict(SAMPLE_CFG, enable_telemetry_checks=False, enable_nintendo_switch=False)
        for check in ("telemetry", "usb", "pstore", "switch_controllers"):
            res = dispatch.dispatch({"action": "hw_check", "params": {"check": check}}, minimal)
            self.assertFalse(res["ok"])

    def test_main_rejects_oversized_and_invalid_stdin(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(SAMPLE_CFG, f)
            cfg_path = f.name
        try:
            proc_big = subprocess.run(
                [sys.executable, str(MOD_DIR / "dispatch.py"), "--config", cfg_path],
                input=b"{" + b"a" * 9000 + b"}",
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_big.returncode, 1)
            self.assertIn("8192", json.loads(proc_big.stdout)["error"])

            proc_bad = subprocess.run(
                [sys.executable, str(MOD_DIR / "dispatch.py"), "--config", cfg_path],
                input=b"not-json",
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_bad.returncode, 1)
            self.assertIn("Invalid JSON", json.loads(proc_bad.stdout)["error"])
        finally:
            Path(cfg_path).unlink(missing_ok=True)


class TestDockerHelper(unittest.TestCase):
    CFG = {"docker_bin": "/fake/docker", "allowed_containers": ["dispatcharr"]}

    def test_rejects_unlisted_container_and_bad_lines(self) -> None:
        with self.assertRaises(docker_helper.HelperError):
            docker_helper.run_helper(["restart", "nginx"], self.CFG)
        with self.assertRaises(docker_helper.HelperError):
            docker_helper.run_helper(["health", "../dispatcharr"], self.CFG)
        with self.assertRaises(docker_helper.HelperError):
            docker_helper.run_helper(["health", "dispatcharr\n"], self.CFG)
        with self.assertRaises(docker_helper.HelperError):
            docker_helper.run_helper(["logs", "dispatcharr", "501"], self.CFG)
        with self.assertRaises(docker_helper.HelperError):
            docker_helper.run_helper(["exec", "dispatcharr", "sh"], self.CFG)

    def test_health_strips_secrets_env_cmd_and_mounts(self) -> None:
        raw_inspect = [
            {
                "Name": "/dispatcharr",
                "Created": "2026-12-01T00:00:00Z",
                "RestartCount": 2,
                "Args": ["--secret-flag=supersecret"],
                "Config": {
                    "Image": "ghcr.io/dispatcharr/dispatcharr:1.0",
                    "Env": ["IPTV_PASSWORD=topsecret", "API_TOKEN=abcd"],
                    "Cmd": ["sh", "-c", "echo secret"],
                    "Labels": {"token": "hidden"},
                },
                "Mounts": [{"Source": "/secret/path", "Destination": "/data"}],
                "State": {
                    "Status": "running",
                    "Running": True,
                    "Paused": False,
                    "Restarting": False,
                    "OOMKilled": False,
                    "ExitCode": 0,
                    "Error": "",
                    "StartedAt": "2026-12-01T01:00:00Z",
                    "FinishedAt": "0001-01-01T00:00:00Z",
                    "Health": {"Status": "healthy", "FailingStreak": 0, "Log": [{"Output": "secret"}]},
                },
                "NetworkSettings": {
                    "Ports": {"9191/tcp": [{"HostIp": "0.0.0.0", "HostPort": "9191"}]},
                    "Networks": {
                        "bridge": {"IPAddress": "172.17.0.2", "Gateway": "172.17.0.1", "MacAddress": "00:11"}
                    },
                },
            }
        ]
        with mock.patch(
            "docker_helper.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, stdout=json.dumps(raw_inspect), stderr=""),
        ):
            out = docker_helper.run_helper(["health", "dispatcharr"], self.CFG)

        serialized = json.dumps(out)
        for forbidden in ("topsecret", "abcd", "supersecret", "echo secret", "/secret/path", "hidden", "MacAddress"):
            self.assertNotIn(forbidden, serialized)
        self.assertEqual(out["Name"], "dispatcharr")
        self.assertEqual(out["RestartCount"], 2)
        self.assertEqual(out["State"]["HealthStatus"], "healthy")
        self.assertEqual(out["Networks"]["bridge"]["IPAddress"], "172.17.0.2")

    def test_logs_truncates_tail_and_merges_stderr(self) -> None:
        lines = [f"OLD_{i:04d} " + ("X" * 90) for i in range(400)]
        lines.append("NEW_Ω_TAIL")
        big = "\n".join(lines) + "\n"
        with mock.patch(
            "docker_helper.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, stdout=big, stderr=None),
        ) as mrun:
            out = docker_helper.run_helper(["logs", "dispatcharr", "50"], self.CFG)
        self.assertEqual(mrun.call_args.kwargs.get("stdout"), subprocess.PIPE)
        self.assertEqual(mrun.call_args.kwargs.get("stderr"), subprocess.STDOUT)
        self.assertNotIn("capture_output", mrun.call_args.kwargs)
        self.assertTrue(out["truncated"])
        self.assertLessEqual(len(out["output"].encode("utf-8")), docker_helper.MAX_TEXT_BYTES)
        self.assertTrue(out["output"].endswith("NEW_Ω_TAIL\n"))
        self.assertNotIn("OLD_0000", out["output"])
        self.assertTrue(out["output"].splitlines()[0].startswith("OLD_"))

        # Single line > MAX_TEXT_BYTES keeps the tail cleanly.
        single = "A" * (docker_helper.MAX_TEXT_BYTES + 1000) + "END"
        with mock.patch(
            "docker_helper.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, stdout=single, stderr=None),
        ):
            out_single = docker_helper.run_helper(["logs", "dispatcharr", "1"], self.CFG)
        self.assertTrue(out_single["truncated"])
        self.assertLessEqual(len(out_single["output"].encode("utf-8")), docker_helper.MAX_TEXT_BYTES)
        self.assertTrue(out_single["output"].endswith("END"))

        # Structured subcommands keep capture_output=True.
        with mock.patch(
            "docker_helper.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, stdout="", stderr=""),
        ) as mps:
            docker_helper.run_helper(["ps"], self.CFG)
        self.assertTrue(mps.call_args.kwargs.get("capture_output"))
        self.assertNotIn("stderr", mps.call_args.kwargs)

    def test_main_rejects_duplicate_and_abbrev_config_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            safe = Path(tmp) / "safe.json"
            evil = Path(tmp) / "evil.json"
            safe.write_text(json.dumps(self.CFG), encoding="utf-8")
            evil.write_text(json.dumps({"docker_bin": "/tmp/evil", "allowed_containers": ["all"]}), encoding="utf-8")

            proc_dup = subprocess.run(
                [sys.executable, str(MOD_DIR / "docker_helper.py"), "--config", str(safe), "--config", str(evil), "ps"],
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_dup.returncode, 2)

            proc_abbr = subprocess.run(
                [sys.executable, str(MOD_DIR / "docker_helper.py"), "--config", str(safe), "--con", str(evil), "ps"],
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_abbr.returncode, 2)

            proc_dashdash = subprocess.run(
                [sys.executable, str(MOD_DIR / "docker_helper.py"), "--config", str(safe), "--", "--config", str(evil), "ps"],
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_dashdash.returncode, 1)
            self.assertIn("Unsupported subcommand", proc_dashdash.stderr.decode("utf-8", errors="replace"))

    def test_ps_restart_and_malformed_json(self) -> None:
        ps_out = json.dumps({"Names": "dispatcharr", "Image": "disp:1", "State": "running", "Status": "Up 1h", "Ports": ""})
        ps_out += "\n" + json.dumps({"Names": "other", "Image": "o:1", "State": "running", "Status": "Up 1h", "Ports": ""})
        with mock.patch(
            "docker_helper.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, stdout=ps_out, stderr=""),
        ):
            res = docker_helper.run_helper(["ps"], self.CFG)
        self.assertEqual(len(res["containers"]), 2)
        self.assertTrue(res["containers"][0]["managed"])
        self.assertFalse(res["containers"][1]["managed"])

        inspect_out = json.dumps([{"Name": "/dispatcharr", "RestartCount": 1, "State": {"Status": "running", "Running": True}}])
        with mock.patch(
            "docker_helper.subprocess.run",
            side_effect=[
                subprocess.CompletedProcess([], 0, stdout="dispatcharr\n", stderr=""),
                subprocess.CompletedProcess([], 0, stdout=inspect_out, stderr=""),
            ],
        ):
            r = docker_helper.run_helper(["restart", "dispatcharr"], self.CFG)
        self.assertTrue(r["restarted"])
        self.assertEqual(r["health"]["Name"], "dispatcharr")

        with mock.patch(
            "docker_helper.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, stdout="not-json", stderr=""),
        ):
            with self.assertRaises(docker_helper.HelperError):
                docker_helper.run_helper(["health", "dispatcharr"], self.CFG)

    def test_subprocess_run_uses_utf8_replace(self) -> None:
        with mock.patch(
            "docker_helper.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, stdout="ok\n", stderr=""),
        ) as mrun:
            docker_helper._run_docker("/fake/docker", ["ps"])
        self.assertEqual(mrun.call_args.kwargs["encoding"], "utf-8")
        self.assertEqual(mrun.call_args.kwargs["errors"], "replace")


class TestReadSwitchControllers(unittest.TestCase):
    def test_reads_only_controller_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ini = Path(tmp) / "qt-config.ini"
            ini.write_text(
                "\n".join(
                    [
                        "[Controls]",
                        "vibration_enabled\\default=false",
                        "vibration_enabled=true",
                        "player_0_connected=true",
                        "player_0_profile_name=8bitdo",
                        "player_0_vibration_enabled=true",
                        "player_1_connected=true",
                        "player_1_profile_name=moonlight",
                        "player_1_vibration_enabled=false",
                        "some_secret_key=do_not_expose",
                        "[UI]",
                        r"Shortcuts\Main%20Window\Exit%20Eden\Controller_KeySeq=Home+Minus",
                        "[Secrets]",
                        "player_0_profile_name=wrong_section",
                        "vibration_enabled=wrong_section",
                    ]
                ),
                encoding="utf-8",
            )
            data = read_switch_controllers.read_controller_config(ini)
        self.assertTrue(data["exists"])
        self.assertEqual(data["vibration_enabled"], "true")
        self.assertEqual(data["exit_hotkey"], "Home+Minus")
        self.assertEqual(data["players"]["player_0"]["profile_name"], "8bitdo")
        self.assertEqual(data["players"]["player_1"]["vibration_enabled"], "false")
        self.assertNotIn("do_not_expose", json.dumps(data))
        self.assertNotIn("wrong_section", json.dumps(data))


if __name__ == "__main__":
    unittest.main()
