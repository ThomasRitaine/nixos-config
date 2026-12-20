#!/usr/bin/env python3
"""Render ~/.gemini/config/plugins/fleet-ops/mcp_config.json with mode 0600.

Reads HA's MCP_SECRET_PATH from an agenix secret file at activation time so the
secret path is never embedded in the world-readable /nix/store.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

SECRET_PATH_RE = re.compile(r"^/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")


def normalize_secret_path(raw: str) -> str | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    if "\n" in cleaned or "\r" in cleaned or "\x00" in cleaned:
        raise ValueError("Secret path contains control characters")
    if ".." in cleaned or "//" in cleaned:
        raise ValueError("Secret path contains invalid traversal or double slash")
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    cleaned = cleaned.rstrip("/")
    if not SECRET_PATH_RE.match(cleaned):
        raise ValueError("Secret path contains invalid characters")
    return cleaned


def build_config(
    *,
    python_bin: str,
    fleet_mcp: str,
    fleet_sock: str,
    ha_phoenix86_path_file: str | None,
    ha_phoenix86_base_url: str,
) -> dict[str, object]:
    servers: dict[str, object] = {
        "fleet": {
            "command": python_bin,
            "args": [fleet_mcp],
            "env": {
                "FLEET_SOCK_PATH": fleet_sock,
            },
        }
    }

    if ha_phoenix86_path_file:
        p = Path(ha_phoenix86_path_file)
        if p.is_file() and os.access(p, os.R_OK):
            secret_path = normalize_secret_path(p.read_text(encoding="utf-8"))
            if secret_path:
                servers["ha-phoenix86"] = {
                    "url": f"{ha_phoenix86_base_url.rstrip('/')}{secret_path}",
                }

    return {"mcpServers": servers}


def write_config_atomic(output_path: Path, data: dict[str, object]) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".mcp_config.", dir=str(output_path.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
        os.replace(tmp_name, output_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--python-bin", required=True)
    parser.add_argument("--fleet-mcp", required=True)
    parser.add_argument("--fleet-sock", required=True)
    parser.add_argument("--ha-phoenix86-path-file", default="")
    parser.add_argument("--ha-phoenix86-base-url", default="http://127.0.0.1:8086")
    args = parser.parse_args(argv)

    cfg = build_config(
        python_bin=args.python_bin,
        fleet_mcp=args.fleet_mcp,
        fleet_sock=args.fleet_sock,
        ha_phoenix86_path_file=args.ha_phoenix86_path_file or None,
        ha_phoenix86_base_url=args.ha_phoenix86_base_url,
    )
    write_config_atomic(Path(args.output), cfg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
