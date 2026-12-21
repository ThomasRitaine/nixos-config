#!/usr/bin/env python3
"""Strict JSON-over-stdin SSH ForceCommand dispatcher for fleet-ops spokes.

Ignores SSH_ORIGINAL_COMMAND completely, never uses shell=True, and re-validates
every argument against the host's Nix-baked allowlist config.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

MAX_REQUEST_BYTES = 8192
MAX_TEXT_BYTES = 32768
ALLOWED_UNIT_VERBS = frozenset({"start", "stop", "restart", "reload"})
NO_STOP_UNITS = frozenset({"tailscaled.service"})
ALLOWED_SWITCH_PRESETS = frozenset({"8bitdo", "moonlight"})
ALLOWED_HW_CHECKS = frozenset({"mounts", "telemetry", "usb", "pstore", "switch_controllers"})
REL_SINCE_RE = re.compile(r"^[0-9]{1,5}[mhd]\Z")
SINCE_RE = re.compile(
    r"^(?:-?[0-9]{1,5}[mhd]|[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[ T][0-9]{2}:[0-9]{2}(?::[0-9]{2})?)?)\Z"
)
CONTAINER_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\Z")


class DispatchError(Exception):
    """Expected validation or operational error returned as structured JSON."""


def _truncate_text(
    text: str,
    max_bytes: int = MAX_TEXT_BYTES,
    *,
    tail: bool = False,
) -> tuple[str, bool]:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return text, False
    if not tail:
        return encoded[:max_bytes].decode("utf-8", errors="ignore"), True
    start = len(encoded) - max_bytes
    tail_bytes = encoded[start:]
    # Drop partial leading line when cutting mid-line, unless it is the only line.
    if start > 0 and encoded[start - 1 : start] != b"\n":
        nl = tail_bytes.find(b"\n")
        if nl != -1 and nl + 1 < len(tail_bytes):
            tail_bytes = tail_bytes[nl + 1 :]
    return tail_bytes.decode("utf-8", errors="ignore"), True


def _run_cmd(
    argv: list[str],
    *,
    timeout: int = 15,
    accept_codes: tuple[int, ...] = (0,),
    merge_stderr: bool = False,
) -> subprocess.CompletedProcess[str]:
    stdio_kwargs: dict[str, Any] = (
        {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}
        if merge_stderr
        else {"capture_output": True}
    )
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **stdio_kwargs,
        )
    except subprocess.TimeoutExpired as exc:
        raise DispatchError(f"Command timed out after {timeout}s") from exc
    except OSError as exc:
        raise DispatchError(f"Command failed to execute: {exc}") from exc

    if proc.returncode not in accept_codes:
        detail = (proc.stderr or proc.stdout or "").strip()
        detail, _ = _truncate_text(detail, 2048, tail=True)
        raise DispatchError(f"Command exited {proc.returncode}: {detail or 'no output'}")
    return proc


def _require_str(params: dict[str, Any], key: str) -> str:
    val = params.get(key)
    if not isinstance(val, str) or not val or "\n" in val or "\r" in val or "\x00" in val:
        raise DispatchError(f"Invalid or missing string parameter '{key}'")
    return val


def _validate_unit(params: dict[str, Any], cfg: dict[str, Any]) -> str:
    unit = _require_str(params, "unit")
    allowed = cfg.get("allowed_units") or []
    if unit not in allowed:
        raise DispatchError(f"Unit not allowlisted on this host: {unit}")
    return unit


def _validate_container(params: dict[str, Any], cfg: dict[str, Any]) -> str:
    container = _require_str(params, "container")
    if not CONTAINER_RE.match(container):
        raise DispatchError(f"Invalid container name: {container}")
    allowed = cfg.get("allowed_docker_containers") or []
    if container not in allowed:
        raise DispatchError(f"Container not allowlisted on this host: {container}")
    return container


def _validate_lines(params: dict[str, Any], default: int = 100) -> int:
    raw = params.get("lines", default)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise DispatchError("Parameter 'lines' must be an integer between 1 and 500")
    if raw < 1 or raw > 500:
        raise DispatchError("Parameter 'lines' must be between 1 and 500")
    return raw


def _parse_meminfo() -> dict[str, int]:
    out: dict[str, int] = {}
    wanted = {
        "MemTotal": "mem_total_kb",
        "MemAvailable": "mem_available_kb",
        "SwapTotal": "swap_total_kb",
        "SwapFree": "swap_free_kb",
    }
    try:
        text = Path("/proc/meminfo").read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            key = parts[0].rstrip(":")
            if key in wanted and parts[1].isdigit():
                out[wanted[key]] = int(parts[1])
    return out


def _df_mounts(mounts: list[str], *, human: bool = False) -> list[dict[str, Any]]:
    active_targets: set[str] | None = None
    try:
        fm_proc = _run_cmd(["findmnt", "-rno", "TARGET"], timeout=5, accept_codes=(0,))
        active_targets = {line.strip() for line in fm_proc.stdout.splitlines() if line.strip()}
    except DispatchError:
        active_targets = None

    results: list[dict[str, Any]] = []
    for mount in mounts:
        if not os.path.exists(mount):
            results.append({"mount": mount, "present": False, "mounted": False})
            continue
        is_mounted = None if active_targets is None else (mount in active_targets)
        if is_mounted is False:
            results.append({"mount": mount, "present": True, "mounted": False})
            continue
        flag = "-h" if human else "-B1"
        proc = _run_cmd(
            ["df", "-P", flag, "--", mount],
            timeout=10,
            accept_codes=(0, 1),
        )
        lines = proc.stdout.strip().splitlines()
        if proc.returncode != 0 or len(lines) < 2:
            results.append(
                {
                    "mount": mount,
                    "present": True,
                    "mounted": is_mounted,
                    "error": proc.stderr.strip() or "df failed",
                }
            )
            continue
        cols = lines[-1].split()
        if len(cols) >= 6:
            results.append(
                {
                    "mount": mount,
                    "present": True,
                    "mounted": is_mounted,
                    "source": cols[0],
                    "size": cols[1],
                    "used": cols[2],
                    "available": cols[3],
                    "use_percent": cols[4],
                    "target": cols[5],
                }
            )
        else:
            results.append({"mount": mount, "present": True, "mounted": is_mounted, "raw": lines[-1]})
    return results


def _call_docker_helper(cfg: dict[str, Any], args: list[str], *, timeout: int = 30) -> Any:
    helper = cfg.get("docker_helper_bin")
    sudo_bin = cfg.get("sudo_bin") or "/run/wrappers/bin/sudo"
    if not helper:
        raise DispatchError("Docker helper is not enabled on this host")
    proc = _run_cmd([sudo_bin, "-n", helper, *args], timeout=timeout)
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise DispatchError(f"Invalid JSON from docker helper: {exc}") from exc


def _action_status(cfg: dict[str, Any]) -> dict[str, Any]:
    uptime_sec = None
    try:
        uptime_sec = float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, IndexError):
        pass

    loadavg = None
    try:
        loadavg = Path("/proc/loadavg").read_text(encoding="utf-8").strip().split()[:3]
    except OSError:
        pass

    failed_proc = _run_cmd(
        ["systemctl", "--failed", "--no-legend", "--plain", "--no-pager"],
        timeout=10,
        accept_codes=(0,),
    )
    failed_units = [line.split()[0] for line in failed_proc.stdout.splitlines() if line.strip()]

    return {
        "uptime_seconds": uptime_sec,
        "loadavg": loadavg,
        "memory": _parse_meminfo(),
        "disks": _df_mounts(list(cfg.get("monitored_mounts") or ["/"]), human=False),
        "failed_units": failed_units,
    }


def _action_unit_status(params: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    unit = _validate_unit(params, cfg)
    proc = _run_cmd(
        ["systemctl", "status", "--no-pager", "--lines=20", "--", unit],
        timeout=15,
        accept_codes=(0, 3, 4),
        merge_stderr=True,
    )
    output, truncated = _truncate_text(proc.stdout or "", tail=False)
    active_proc = _run_cmd(
        ["systemctl", "is-active", "--", unit],
        timeout=10,
        accept_codes=(0, 3, 4),
    )
    return {
        "unit": unit,
        "active_state": active_proc.stdout.strip(),
        "exit_code": proc.returncode,
        "output": output,
        "truncated": truncated,
    }


def _action_logs(params: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    unit = _validate_unit(params, cfg)
    lines = _validate_lines(params, default=100)
    cmd = ["journalctl", "--no-pager", "-o", "short-iso", "-n", str(lines), "-u", unit]
    since = params.get("since")
    if since is not None:
        if not isinstance(since, str) or not SINCE_RE.match(since):
            raise DispatchError(
                "Invalid 'since' value (expected e.g. '-30m', '-2h', '-1d', or 'YYYY-MM-DD HH:MM')"
            )
        journal_since = f"-{since}" if REL_SINCE_RE.match(since) else since
        cmd.extend(["--since", journal_since])
    proc = _run_cmd(cmd, timeout=20, accept_codes=(0,), merge_stderr=True)
    output, truncated = _truncate_text(proc.stdout or "", tail=True)
    return {
        "unit": unit,
        "lines_requested": lines,
        "since": since,
        "output": output,
        "truncated": truncated,
    }


def _action_unit_action(params: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    unit = _validate_unit(params, cfg)
    verb = _require_str(params, "verb")
    if verb not in ALLOWED_UNIT_VERBS:
        raise DispatchError(f"Invalid unit verb: {verb}")
    if unit in NO_STOP_UNITS and verb == "stop":
        raise DispatchError(f"Stopping {unit} remotely is blocked to preserve connectivity")
    _run_cmd(["systemctl", "--no-ask-password", verb, "--", unit], timeout=45, accept_codes=(0,))
    active_proc = _run_cmd(
        ["systemctl", "is-active", "--", unit],
        timeout=10,
        accept_codes=(0, 3, 4),
    )
    return {"unit": unit, "verb": verb, "active_state": active_proc.stdout.strip()}


def _action_hw_check(params: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    check = _require_str(params, "check")
    if check not in ALLOWED_HW_CHECKS:
        raise DispatchError(f"Invalid hw_check '{check}'")

    if check == "mounts":
        mounts = list(cfg.get("monitored_mounts") or ["/"])
        findmnt_proc = _run_cmd(
            ["findmnt", "-rno", "TARGET,SOURCE,FSTYPE,OPTIONS"],
            timeout=10,
            accept_codes=(0,),
        )
        mount_set = set(mounts)
        matched = [
            line for line in findmnt_proc.stdout.splitlines() if line and line.split()[0] in mount_set
        ]
        return {"disks": _df_mounts(mounts, human=True), "findmnt": matched}

    if check == "telemetry":
        if not cfg.get("enable_telemetry_checks"):
            raise DispatchError("Telemetry checks are not enabled on this host")
        proc = _run_cmd(
            ["journalctl", "--no-pager", "-o", "short-iso", "-n", "20", "-u", "phoenix-telemetry.service"],
            timeout=15,
            accept_codes=(0,),
            merge_stderr=True,
        )
        output, truncated = _truncate_text(proc.stdout or "", tail=True)
        return {"output": output, "truncated": truncated}

    if check == "usb":
        if not cfg.get("enable_telemetry_checks"):
            raise DispatchError("USB checks are not enabled on this host")
        usb_proc = _run_cmd(["lsusb"], timeout=10, accept_codes=(0, 1))
        input_by_id: list[str] = []
        by_id_dir = Path("/dev/input/by-id")
        if by_id_dir.is_dir():
            try:
                input_by_id = sorted(p.name for p in by_id_dir.iterdir())
            except OSError as exc:
                input_by_id = [f"error: {exc}"]
        output, truncated = _truncate_text(usb_proc.stdout)
        return {"lsusb": output, "truncated": truncated, "input_by_id": input_by_id}

    if check == "pstore":
        if not cfg.get("enable_telemetry_checks"):
            raise DispatchError("pstore checks are not enabled on this host")
        pstore_dir = Path("/var/lib/systemd/pstore")
        entries: list[dict[str, Any]] = []
        pstore_error = None
        if pstore_dir.exists():
            try:
                for p in sorted(pstore_dir.rglob("*")):
                    if p.is_file():
                        st = p.stat()
                        entries.append(
                            {
                                "path": str(p.relative_to(pstore_dir)),
                                "size_bytes": st.st_size,
                                "mtime_iso": datetime.datetime.fromtimestamp(
                                    st.st_mtime, tz=datetime.timezone.utc
                                ).isoformat(),
                            }
                        )
            except OSError as exc:
                pstore_error = str(exc)
        efivars = _df_mounts(["/sys/firmware/efi/efivars"], human=True)
        return {"pstore_files": entries, "pstore_error": pstore_error, "efivars": efivars}

    if check == "switch_controllers":
        if not cfg.get("enable_nintendo_switch"):
            raise DispatchError("Nintendo Switch actions are not enabled on this host")
        helper = cfg.get("switch_read_controllers_bin")
        sudo_bin = cfg.get("sudo_bin") or "/run/wrappers/bin/sudo"
        if not helper:
            raise DispatchError("Switch controller read helper not configured")
        proc = _run_cmd([sudo_bin, "-n", "-u", "nintendo-switch", helper], timeout=15)
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise DispatchError(f"Invalid JSON from switch read helper: {exc}") from exc

    raise DispatchError(f"Unhandled hw_check '{check}'")


def _action_switch_controllers(params: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    if not cfg.get("enable_nintendo_switch"):
        raise DispatchError("Nintendo Switch actions are not enabled on this host")
    players = params.get("players")
    if not isinstance(players, list) or not (1 <= len(players) <= 4):
        raise DispatchError("Parameter 'players' must be a list of 1 to 4 presets")
    cleaned: list[str] = []
    for p in players:
        if not isinstance(p, str) or p not in ALLOWED_SWITCH_PRESETS:
            raise DispatchError(f"Invalid controller preset: {p!r} (allowed: 8bitdo, moonlight)")
        cleaned.append(p)
    helper = cfg.get("switch_controllers_helper_bin")
    sudo_bin = cfg.get("sudo_bin") or "/run/wrappers/bin/sudo"
    if not helper:
        raise DispatchError("Switch controller helper not configured")
    proc = _run_cmd([sudo_bin, "-n", "-u", "nintendo-switch", helper, *cleaned], timeout=30, merge_stderr=True)
    output, truncated = _truncate_text(proc.stdout or "", tail=True)
    return {"players": cleaned, "output": output.strip(), "truncated": truncated}


def _action_switch_update_metadata(cfg: dict[str, Any]) -> dict[str, Any]:
    if not cfg.get("enable_nintendo_switch"):
        raise DispatchError("Nintendo Switch actions are not enabled on this host")
    helper = cfg.get("switch_update_metadata_bin")
    sudo_bin = cfg.get("sudo_bin") or "/run/wrappers/bin/sudo"
    if not helper:
        raise DispatchError("Switch metadata helper not configured")
    proc = _run_cmd([sudo_bin, "-n", helper], timeout=240, merge_stderr=True)
    output, truncated = _truncate_text(proc.stdout or "", tail=True)
    return {"output": output.strip(), "truncated": truncated}


def dispatch(request: Any, cfg: dict[str, Any]) -> dict[str, Any]:
    host = str(cfg.get("host") or "unknown")
    if not isinstance(request, dict):
        return {"ok": False, "host": host, "error": "Request must be a JSON object"}

    action = request.get("action")
    params = request.get("params")
    if params is None:
        params = {}
    if not isinstance(action, str) or not action:
        return {"ok": False, "host": host, "error": "Missing string field 'action'"}
    if not isinstance(params, dict):
        return {"ok": False, "host": host, "action": action, "error": "'params' must be an object"}

    try:
        if action == "status":
            data = _action_status(cfg)
        elif action == "unit_status":
            data = _action_unit_status(params, cfg)
        elif action == "logs":
            data = _action_logs(params, cfg)
        elif action == "unit_action":
            data = _action_unit_action(params, cfg)
        elif action == "docker_ps":
            data = _call_docker_helper(cfg, ["ps"], timeout=20)
        elif action == "docker_logs":
            container = _validate_container(params, cfg)
            lines = _validate_lines(params, default=100)
            data = _call_docker_helper(cfg, ["logs", container, str(lines)], timeout=25)
        elif action == "docker_health":
            container = _validate_container(params, cfg)
            data = _call_docker_helper(cfg, ["health", container], timeout=20)
        elif action == "docker_restart":
            container = _validate_container(params, cfg)
            data = _call_docker_helper(cfg, ["restart", container], timeout=60)
        elif action == "hw_check":
            data = _action_hw_check(params, cfg)
        elif action == "switch_controllers":
            data = _action_switch_controllers(params, cfg)
        elif action == "switch_update_metadata":
            data = _action_switch_update_metadata(cfg)
        else:
            raise DispatchError(f"Unsupported action: {action}")
        return {"ok": True, "host": host, "action": action, "data": data}
    except DispatchError as exc:
        return {"ok": False, "host": host, "action": action, "error": str(exc)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="fleet-ops ForceCommand dispatcher")
    parser.add_argument("--config", required=True, help="Path to JSON config file")
    args = parser.parse_args(argv)

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    host = str(cfg.get("host") or "unknown")

    raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
    if len(raw) > MAX_REQUEST_BYTES:
        sys.stdout.write(json.dumps({"ok": False, "host": host, "error": "Request exceeds 8192 bytes"}) + "\n")
        return 1
    if not raw.strip():
        sys.stdout.write(json.dumps({"ok": False, "host": host, "error": "Empty request"}) + "\n")
        return 1

    try:
        req = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        sys.stdout.write(json.dumps({"ok": False, "host": host, "error": f"Invalid JSON: {exc}"}) + "\n")
        return 1

    resp = dispatch(req, cfg)
    sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0 if resp.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
