#!/usr/bin/env python3
"""Scoped root helper for Docker inspection and restarts on fleet-ops spokes.

Security invariants:
- Re-validates container names against its own Nix-baked allowlist.
- `health` returns strictly whitelisted state/network fields and NEVER exposes
  Config.Env, Config.Cmd, Args, Labels, or Mounts.
- Never accepts arbitrary docker subcommands or flags.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

MAX_TEXT_BYTES = 32768
CONTAINER_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\Z")


class HelperError(Exception):
    """Validation or docker execution error."""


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


def _run_docker(
    docker_bin: str,
    args: list[str],
    *,
    timeout: int = 20,
    merge_stderr: bool = False,
) -> subprocess.CompletedProcess[str]:
    stdio_kwargs: dict[str, Any] = (
        {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}
        if merge_stderr
        else {"capture_output": True}
    )
    try:
        proc = subprocess.run(
            [docker_bin, *args],
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **stdio_kwargs,
        )
    except subprocess.TimeoutExpired as exc:
        raise HelperError(f"docker command timed out after {timeout}s") from exc
    except OSError as exc:
        raise HelperError(f"docker execution failed: {exc}") from exc
    if proc.returncode != 0:
        detail, _ = _truncate_text((proc.stderr or proc.stdout or "").strip(), 2048, tail=True)
        raise HelperError(f"docker exited {proc.returncode}: {detail or 'no output'}")
    return proc


def _validate_container(container: str, allowed: set[str]) -> str:
    if not CONTAINER_RE.match(container):
        raise HelperError(f"Invalid container name: {container}")
    if container not in allowed:
        raise HelperError(f"Container not allowlisted: {container}")
    return container


def sanitize_inspect(raw: dict[str, Any]) -> dict[str, Any]:
    """Extract only safe non-secret health and port/network metadata."""
    state = raw.get("State") if isinstance(raw.get("State"), dict) else {}
    health_raw = state.get("Health") if isinstance(state.get("Health"), dict) else None
    config = raw.get("Config") if isinstance(raw.get("Config"), dict) else {}
    net_settings = raw.get("NetworkSettings") if isinstance(raw.get("NetworkSettings"), dict) else {}
    networks_raw = net_settings.get("Networks") if isinstance(net_settings.get("Networks"), dict) else {}

    networks: dict[str, dict[str, Any]] = {}
    for net_name, net_info in networks_raw.items():
        if isinstance(net_info, dict):
            networks[str(net_name)] = {
                "IPAddress": net_info.get("IPAddress"),
                "Gateway": net_info.get("Gateway"),
            }

    state_out: dict[str, Any] = {
        "Status": state.get("Status"),
        "Running": state.get("Running"),
        "Paused": state.get("Paused"),
        "Restarting": state.get("Restarting"),
        "OOMKilled": state.get("OOMKilled"),
        "ExitCode": state.get("ExitCode"),
        "Error": state.get("Error"),
        "StartedAt": state.get("StartedAt"),
        "FinishedAt": state.get("FinishedAt"),
    }
    if health_raw is not None:
        state_out["HealthStatus"] = health_raw.get("Status")
        state_out["FailingStreak"] = health_raw.get("FailingStreak")

    return {
        "Name": str(raw.get("Name") or "").lstrip("/"),
        "Image": config.get("Image"),
        "Created": raw.get("Created"),
        "RestartCount": raw.get("RestartCount"),
        "State": state_out,
        "Ports": net_settings.get("Ports"),
        "Networks": networks,
    }


def run_helper(args: list[str], cfg: dict[str, Any]) -> dict[str, Any]:
    docker_bin = str(cfg.get("docker_bin") or "docker")
    allowed = set(cfg.get("allowed_containers") or [])
    if not args:
        raise HelperError("Missing subcommand (ps|logs|health|restart)")

    subcmd = args[0]
    if subcmd == "ps":
        if len(args) != 1:
            raise HelperError("ps takes no arguments")
        proc = _run_docker(docker_bin, ["ps", "-a", "--format", "{{json .}}"], timeout=15)
        containers: list[dict[str, Any]] = []
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as exc:
                raise HelperError(f"Invalid JSON from docker ps: {exc}") from exc
            if not isinstance(item, dict):
                raise HelperError("Unexpected non-object entry from docker ps")
            name = str(item.get("Names") or "")
            containers.append(
                {
                    "Names": name,
                    "Image": item.get("Image"),
                    "State": item.get("State"),
                    "Status": item.get("Status"),
                    "Ports": item.get("Ports"),
                    "managed": name in allowed,
                }
            )
        return {"containers": containers}

    if subcmd == "logs":
        if len(args) != 3:
            raise HelperError("Usage: logs <container> <lines>")
        container = _validate_container(args[1], allowed)
        try:
            lines = int(args[2])
        except ValueError as exc:
            raise HelperError("lines must be an integer between 1 and 500") from exc
        if lines < 1 or lines > 500:
            raise HelperError("lines must be between 1 and 500")
        proc = _run_docker(
            docker_bin,
            ["logs", "--tail", str(lines), "--timestamps", "--", container],
            timeout=20,
            merge_stderr=True,
        )
        output, truncated = _truncate_text(proc.stdout or "", tail=True)
        return {"container": container, "lines_requested": lines, "output": output, "truncated": truncated}

    if subcmd == "health":
        if len(args) != 2:
            raise HelperError("Usage: health <container>")
        container = _validate_container(args[1], allowed)
        proc = _run_docker(docker_bin, ["inspect", "--", container], timeout=15)
        try:
            items = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise HelperError(f"Invalid JSON from docker inspect: {exc}") from exc
        if not isinstance(items, list) or not items or not isinstance(items[0], dict):
            raise HelperError(f"Container not found: {container}")
        return sanitize_inspect(items[0])

    if subcmd == "restart":
        if len(args) != 2:
            raise HelperError("Usage: restart <container>")
        container = _validate_container(args[1], allowed)
        _run_docker(docker_bin, ["restart", "--", container], timeout=40)
        proc = _run_docker(docker_bin, ["inspect", "--", container], timeout=15)
        try:
            items = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise HelperError(f"Invalid JSON from docker inspect after restart: {exc}") from exc
        health = sanitize_inspect(items[0]) if isinstance(items, list) and items and isinstance(items[0], dict) else {}
        return {"restarted": True, "container": container, "health": health}

    raise HelperError(f"Unsupported subcommand: {subcmd}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scoped fleet-ops Docker helper", allow_abbrev=False)
    parser.add_argument("--config", action="append", required=True, help="Path to JSON config file")
    parser.add_argument("cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)

    if len(args.config) != 1:
        sys.stderr.write("ERROR: --config must be specified exactly once\n")
        return 2

    cfg = json.loads(Path(args.config[0]).read_text(encoding="utf-8"))
    cmd_args = args.cmd[1:] if args.cmd and args.cmd[0] == "--" else args.cmd
    try:
        data = run_helper(cmd_args, cfg)
        sys.stdout.write(json.dumps(data, ensure_ascii=False) + "\n")
        return 0
    except HelperError as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
