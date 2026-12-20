#!/usr/bin/env python3
"""Unix-socket hub daemon forwarding validated fleet-ops JSON RPCs over pinned SSH."""

from __future__ import annotations

import json
import os
import re
import signal
import socketserver
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

MAX_REQUEST_BYTES = 8192
MAX_RESPONSE_BYTES = 262144
ALLOWED_ACTIONS = frozenset(
    {
        "status",
        "unit_status",
        "logs",
        "unit_action",
        "docker_ps",
        "docker_logs",
        "docker_health",
        "docker_restart",
        "hw_check",
        "switch_controllers",
        "switch_update_metadata",
    }
)
ALLOWED_UNIT_VERBS = frozenset({"start", "stop", "restart", "reload"})
NO_STOP_UNITS = frozenset({"tailscaled.service"})
ALLOWED_HW_CHECKS = frozenset({"mounts", "telemetry", "usb", "pstore", "switch_controllers"})
ALLOWED_SWITCH_PRESETS = frozenset({"8bitdo", "moonlight"})
SINCE_RE = re.compile(
    r"^(?:-?[0-9]{1,5}[mhd]|[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[ T][0-9]{2}:[0-9]{2}(?::[0-9]{2})?)?)\Z"
)
CONTAINER_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\Z")

ACTION_TIMEOUTS: dict[str, int] = {
    "status": 55,
    "unit_status": 30,
    "logs": 30,
    "unit_action": 60,
    "docker_ps": 25,
    "docker_logs": 35,
    "docker_health": 25,
    "docker_restart": 75,
    "hw_check": 55,
    "switch_controllers": 45,
    "switch_update_metadata": 260,
}


class ValidationError(Exception):
    """Invalid RPC request rejected before touching SSH."""


def _require_clean_str(params: dict[str, Any], key: str) -> str:
    val = params.get(key)
    if not isinstance(val, str) or not val or "\n" in val or "\r" in val or "\x00" in val:
        raise ValidationError(f"Invalid or missing string parameter '{key}'")
    return val


def _validate_lines(params: dict[str, Any], default: int = 100) -> int:
    raw = params.get("lines", default)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValidationError("Parameter 'lines' must be an integer between 1 and 500")
    if raw < 1 or raw > 500:
        raise ValidationError("Parameter 'lines' must be between 1 and 500")
    return raw


def validate_request(req: Any, config: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
    if not isinstance(req, dict):
        raise ValidationError("Request must be a JSON object")

    host = req.get("host")
    action = req.get("action")
    params = req.get("params")
    if params is None:
        params = {}

    if not isinstance(host, str) or not host:
        raise ValidationError("Missing string field 'host'")
    hosts = config.get("hosts") or {}
    if host not in hosts:
        raise ValidationError(f"Unknown or unmanaged host: {host}")
    host_cfg = hosts[host]

    if not isinstance(action, str) or action not in ALLOWED_ACTIONS:
        raise ValidationError(f"Unsupported action: {action!r}")
    if not isinstance(params, dict):
        raise ValidationError("'params' must be an object")

    clean_params: dict[str, Any] = {}
    allowed_units = set(host_cfg.get("allowed_units") or [])
    allowed_containers = set(host_cfg.get("allowed_docker_containers") or [])

    if action == "status":
        pass
    elif action == "unit_status":
        unit = _require_clean_str(params, "unit")
        if unit not in allowed_units:
            raise ValidationError(f"Unit not allowlisted on {host}: {unit}")
        clean_params["unit"] = unit
    elif action == "logs":
        unit = _require_clean_str(params, "unit")
        if unit not in allowed_units:
            raise ValidationError(f"Unit not allowlisted on {host}: {unit}")
        clean_params["unit"] = unit
        clean_params["lines"] = _validate_lines(params, default=100)
        since = params.get("since")
        if since is not None:
            if not isinstance(since, str) or not SINCE_RE.match(since):
                raise ValidationError("Invalid 'since' format (e.g. '-30m', '-2h', '-1d', 'YYYY-MM-DD HH:MM')")
            clean_params["since"] = since
    elif action == "unit_action":
        unit = _require_clean_str(params, "unit")
        if unit not in allowed_units:
            raise ValidationError(f"Unit not allowlisted on {host}: {unit}")
        verb = _require_clean_str(params, "verb")
        if verb not in ALLOWED_UNIT_VERBS:
            raise ValidationError(f"Invalid unit verb: {verb}")
        if unit in NO_STOP_UNITS and verb == "stop":
            raise ValidationError(f"Stopping {unit} remotely is blocked to preserve connectivity")
        clean_params["unit"] = unit
        clean_params["verb"] = verb
    elif action == "docker_ps":
        if not allowed_containers:
            raise ValidationError(f"Docker operations are not enabled on {host}")
    elif action in {"docker_logs", "docker_health", "docker_restart"}:
        container = _require_clean_str(params, "container")
        if not CONTAINER_RE.match(container) or container not in allowed_containers:
            raise ValidationError(f"Container not allowlisted on {host}: {container}")
        clean_params["container"] = container
        if action == "docker_logs":
            clean_params["lines"] = _validate_lines(params, default=100)
    elif action == "hw_check":
        check = _require_clean_str(params, "check")
        if check not in ALLOWED_HW_CHECKS:
            raise ValidationError(f"Invalid hw_check: {check}")
        if check in {"telemetry", "usb", "pstore"} and not host_cfg.get("enable_telemetry_checks"):
            raise ValidationError(f"Telemetry/hardware check '{check}' not enabled on {host}")
        if check == "switch_controllers" and not host_cfg.get("enable_nintendo_switch"):
            raise ValidationError(f"Switch checks not enabled on {host}")
        clean_params["check"] = check
    elif action == "switch_controllers":
        if not host_cfg.get("enable_nintendo_switch"):
            raise ValidationError(f"Nintendo Switch actions not enabled on {host}")
        players = params.get("players")
        if not isinstance(players, list) or not (1 <= len(players) <= 4):
            raise ValidationError("Parameter 'players' must be a list of 1 to 4 presets")
        for p in players:
            if not isinstance(p, str) or p not in ALLOWED_SWITCH_PRESETS:
                raise ValidationError(f"Invalid controller preset: {p!r}")
        clean_params["players"] = list(players)
    elif action == "switch_update_metadata":
        if not host_cfg.get("enable_nintendo_switch"):
            raise ValidationError(f"Nintendo Switch actions not enabled on {host}")

    return host, {"action": action, "params": clean_params}, host_cfg


def invoke_ssh(
    payload: dict[str, Any],
    host_name: str,
    host_cfg: dict[str, Any],
    *,
    ssh_bin: str,
    ssh_key: str,
    known_hosts: str,
) -> dict[str, Any]:
    if not os.path.isfile(ssh_key):
        return {
            "ok": False,
            "host": host_name,
            "action": payload.get("action"),
            "error": f"SSH key not provisioned at {ssh_key}",
        }

    ip = str(host_cfg.get("ip") or "")
    user = str(host_cfg.get("user") or "fleet-ops")
    action = str(payload.get("action") or "")
    timeout = ACTION_TIMEOUTS.get(action, 30)

    cmd = [
        ssh_bin,
        "-i",
        ssh_key,
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        f"UserKnownHostsFile={known_hosts}",
        "-o",
        "GlobalKnownHostsFile=/dev/null",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "AddressFamily=inet",
        "-o",
        "ConnectTimeout=5",
        "-o",
        "ServerAliveInterval=10",
        "-o",
        "ServerAliveCountMax=2",
        "-T",
        "--",
        f"{user}@{ip}",
    ]

    body = json.dumps(payload, ensure_ascii=False) + "\n"
    try:
        proc = subprocess.run(
            cmd,
            input=body,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "host": host_name,
            "action": action,
            "error": f"SSH request to {host_name} timed out after {timeout}s",
        }
    except OSError as exc:
        return {
            "ok": False,
            "host": host_name,
            "action": action,
            "error": f"Failed to execute ssh: {exc}",
        }

    stdout = proc.stdout or ""
    if len(stdout.encode("utf-8", errors="replace")) > MAX_RESPONSE_BYTES:
        return {
            "ok": False,
            "host": host_name,
            "action": action,
            "error": f"Response from {host_name} exceeded {MAX_RESPONSE_BYTES} bytes",
        }

    stdout_stripped = stdout.strip()
    if stdout_stripped:
        try:
            parsed = json.loads(stdout_stripped)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    stderr_detail = (proc.stderr or stdout_stripped or "").strip()[:1024]
    return {
        "ok": False,
        "host": host_name,
        "action": action,
        "error": f"SSH failed (exit {proc.returncode}): {stderr_detail or 'empty response'}",
    }


class FleetUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        sock_path: str,
        *,
        config: dict[str, Any],
        ssh_bin: str,
        ssh_key: str,
        known_hosts: str,
    ) -> None:
        self.config = config
        self.ssh_bin = ssh_bin
        self.ssh_key = ssh_key
        self.known_hosts = known_hosts
        super().__init__(sock_path, FleetRequestHandler)


class FleetRequestHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        self.connection.settimeout(10.0)
        try:
            raw = self.rfile.readline(MAX_REQUEST_BYTES + 1)
            if len(raw) > MAX_REQUEST_BYTES:
                self._send({"ok": False, "error": f"Request exceeds {MAX_REQUEST_BYTES} bytes"})
                return
            if not raw.strip():
                self._send({"ok": False, "error": "Empty request"})
                return
            try:
                req = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send({"ok": False, "error": f"Invalid JSON: {exc}"})
                return

            srv: FleetUnixServer = self.server  # type: ignore[assignment]
            try:
                host_name, payload, host_cfg = validate_request(req, srv.config)
            except ValidationError as exc:
                self._send({"ok": False, "error": str(exc)})
                return

            resp = invoke_ssh(
                payload,
                host_name,
                host_cfg,
                ssh_bin=srv.ssh_bin,
                ssh_key=srv.ssh_key,
                known_hosts=srv.known_hosts,
            )
            self._send(resp)
        except Exception as exc:
            print(f"fleet-opsd handler error: {exc}", file=sys.stderr, flush=True)
            try:
                self._send({"ok": False, "error": f"Internal daemon error: {exc}"})
            except OSError:
                pass

    def _send(self, obj: dict[str, Any]) -> None:
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        self.wfile.write(data)
        self.wfile.flush()


def serve_forever(
    sock_path: str,
    config: dict[str, Any],
    *,
    ssh_bin: str,
    ssh_key: str,
    known_hosts: str,
) -> int:
    sock = Path(sock_path)
    sock.parent.mkdir(parents=True, exist_ok=True)
    if sock.exists():
        sock.unlink()

    server = FleetUnixServer(
        sock_path,
        config=config,
        ssh_bin=ssh_bin,
        ssh_key=ssh_key,
        known_hosts=known_hosts,
    )
    os.chmod(sock_path, 0o660)

    server.timeout = 0.25
    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    try:
        while not stop_event.is_set():
            server.handle_request()
    finally:
        server.server_close()
        try:
            sock.unlink()
        except FileNotFoundError:
            pass
    return 0


def main() -> int:
    config_path = os.environ.get("FLEET_CONFIG", "")
    sock_path = os.environ.get("FLEET_SOCK_PATH", "/run/fleet-ops/fleet-opsd.sock")
    ssh_bin = os.environ.get("FLEET_SSH_BIN", "ssh")
    ssh_key = os.environ.get("FLEET_SSH_KEY", "/run/agenix/fleet-ops-ssh-key")
    known_hosts = os.environ.get("FLEET_KNOWN_HOSTS", "")

    if not config_path or not os.path.isfile(config_path):
        print(f"FLEET_CONFIG missing or unreadable: {config_path}", file=sys.stderr)
        return 2
    if not known_hosts or not os.path.isfile(known_hosts):
        print(f"FLEET_KNOWN_HOSTS missing or unreadable: {known_hosts}", file=sys.stderr)
        return 2

    config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    return serve_forever(
        sock_path,
        config,
        ssh_bin=ssh_bin,
        ssh_key=ssh_key,
        known_hosts=known_hosts,
    )


if __name__ == "__main__":
    raise SystemExit(main())
