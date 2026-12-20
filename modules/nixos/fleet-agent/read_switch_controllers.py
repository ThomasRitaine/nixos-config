#!/usr/bin/env python3
"""Read-only inspector for Eden controller presets in qt-config.ini."""

from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

CFG_PATH = pathlib.Path("/home/nintendo-switch/.config/eden/qt-config.ini")
EXIT_KEY = r"Shortcuts\Main%20Window\Exit%20Eden\Controller_KeySeq"


def read_controller_config(path: pathlib.Path = CFG_PATH) -> dict[str, Any]:
    if not path.exists():
        return {"exists": False, "path": str(path)}

    player_fields = ("connected", "type", "profile_name", "vibration_enabled")
    wanted_players = {
        f"player_{idx}_{field}" for idx in range(4) for field in player_fields
    }

    globals_out: dict[str, str] = {}
    players_out: dict[str, dict[str, str]] = {f"player_{idx}": {} for idx in range(4)}
    current_section = ""

    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            current_section = stripped
            continue
        if "=" not in raw_line:
            continue
        key, val = raw_line.split("=", 1)
        if key.endswith(r"\default"):
            continue
        if current_section == "[Controls]" and key == "vibration_enabled":
            globals_out[key] = val
        elif current_section == "[UI]" and key == EXIT_KEY:
            globals_out[key] = val
        elif current_section == "[Controls]" and key in wanted_players:
            # player_<idx>_<field>
            parts = key.split("_", 2)
            players_out[f"{parts[0]}_{parts[1]}"][parts[2]] = val

    return {
        "exists": True,
        "vibration_enabled": globals_out.get("vibration_enabled"),
        "exit_hotkey": globals_out.get(EXIT_KEY),
        "players": players_out,
    }


def main() -> int:
    sys.stdout.write(json.dumps(read_controller_config(), ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
