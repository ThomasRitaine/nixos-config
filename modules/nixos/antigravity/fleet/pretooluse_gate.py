#!/usr/bin/env python3
"""Deterministic PreToolUse approval gate for fleet and ha-phoenix86 MCP tools.

CRITICAL: Antigravity user/workspace PreToolUse hooks fail OPEN on non-zero exit
codes, crashes, or invalid JSON. Always exit 0 and emit valid JSON on stdout.
On any error or unknown tool within fleet/ha-phoenix86, return `force_ask`.
Unrelated MCP servers (e.g. context7, firecrawl) pass through untouched (`{}`).
"""

from __future__ import annotations

import json
import sys
from typing import Any

FLEET_SERVERS_NORM = frozenset({"fleet", "fleet_ops_fleet"})
HA_SERVERS_NORM = frozenset({"ha_phoenix86", "fleet_ops_ha_phoenix86"})

FLEET_RO_TOOLS = frozenset(
    {
        "fleet_status",
        "fleet_unit_status",
        "fleet_logs",
        "fleet_docker_ps",
        "fleet_docker_logs",
        "fleet_docker_health",
        "fleet_hw_check",
    }
)
FLEET_DO_TOOLS = frozenset(
    {
        "fleet_unit_action",
        "fleet_docker_restart",
        "fleet_switch_controllers",
        "fleet_switch_update_metadata",
    }
)

# Verified strictly read_only_hints(...) tools from homeassistant-ai/ha-mcp tag v9.5.0.
# Intentionally omits ha_read_file, ha_list_files, and ha_config_get_yaml so filesystem reads require force_ask.
# ha_get_integration is handled separately below so include_flow/include_diagnostics require force_ask.
HA_RO_TOOLS = frozenset(
    {
        "ha_config_get_automation",
        "ha_config_get_calendar_events",
        "ha_config_get_category",
        "ha_config_get_dashboard",
        "ha_config_get_label",
        "ha_config_get_scene",
        "ha_config_get_script",
        "ha_config_list_dashboard_resources",
        "ha_config_list_groups",
        "ha_config_list_helpers",
        "ha_eval_template",
        "ha_get_app",
        "ha_get_automation_traces",
        "ha_get_camera_image",
        "ha_get_dashboard_screenshot",
        "ha_get_device",
        "ha_get_entity",
        "ha_get_hacs_info",
        "ha_get_history",
        "ha_get_logs",
        "ha_get_operation_status",
        "ha_get_overview",
        "ha_get_state",
        "ha_get_system_health",
        "ha_get_todo",
        "ha_get_zone",
        "ha_list_floors_areas",
        "ha_list_services",
        "ha_report_issue",
        "ha_search",
    }
)

HA_ASK_SERVICES = frozenset(
    {
        ("light", "turn_on"),
        ("light", "turn_off"),
        ("light", "toggle"),
        ("scene", "turn_on"),
        ("scene", "apply"),
    }
)
HA_SAFE_SERVICE_KEYS = frozenset(
    {
        "domain",
        "service",
        "entity_id",
        "data",
        "target",
        "return_response",
        "wait",
        "timeout",
        "verify_state",
        "BestPracticeKey",
    }
)

_EAGER_PREFIXES_NORM = tuple(
    sorted(
        [(f"mcp_{s}_", "fleet") for s in FLEET_SERVERS_NORM]
        + [(f"mcp_{s}_", "ha-phoenix86") for s in HA_SERVERS_NORM],
        key=lambda item: len(item[0]),
        reverse=True,
    )
)


def _norm_ident(value: str) -> str:
    return value.strip().lower().replace("-", "_")


def _resolve_mcp_target(tool_call: dict[str, Any]) -> tuple[str | None, str | None, dict[str, Any]]:
    name = str(tool_call.get("name") or "")
    args = tool_call.get("args")
    args_dict = args if isinstance(args, dict) else {}

    if name == "call_mcp_tool":
        server = args_dict.get("ServerName")
        tool_name = args_dict.get("ToolName")
        inner_args = args_dict.get("Arguments")
        if not isinstance(server, str) or not isinstance(tool_name, str):
            return None, None, {}
        server_norm = _norm_ident(server)
        inner_dict = inner_args if isinstance(inner_args, dict) else {}
        if server_norm in FLEET_SERVERS_NORM:
            return "fleet", tool_name, inner_dict
        if server_norm in HA_SERVERS_NORM:
            return "ha-phoenix86", tool_name, inner_dict
        return None, None, {}

    name_stripped = name.strip()
    name_norm = _norm_ident(name_stripped)
    for prefix, family in _EAGER_PREFIXES_NORM:
        if name_norm.startswith(prefix):
            return family, name_stripped[len(prefix) :], args_dict

    return None, None, {}


def _summarize_fleet(tool_name: str, args: dict[str, Any]) -> str:
    host = str(args.get("host") or "?")
    if tool_name == "fleet_unit_action":
        return f"Mutating fleet action on {host}: {args.get('verb', '?')} {args.get('unit', '?')}"
    if tool_name == "fleet_docker_restart":
        return f"Mutating fleet action on {host}: restart container {args.get('container', '?')}"
    if tool_name == "fleet_switch_controllers":
        return f"Mutating fleet action on {host}: set Switch controllers {args.get('players', '?')}"
    if tool_name == "fleet_switch_update_metadata":
        return f"Mutating fleet action on {host}: update Pegasus metadata"
    return f"Unrecognized fleet action on {host}: {tool_name}"


def evaluate_payload(payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {"decision": "force_ask", "reason": "Malformed PreToolUse payload"}
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return {"decision": "force_ask", "reason": "Missing toolCall in PreToolUse payload"}

    family, tool_name, args = _resolve_mcp_target(tool_call)
    if family is None or tool_name is None:
        return {}

    # Use "auto_approve" (not "allow") for verified read-only tools: "allow" only
    # defers to default permission checks (which prompt "Ask" for unconfigured MCP
    # tools), while "auto_approve" bypasses default prompts and still honors explicit
    # user deny/ask rules.
    if family == "fleet":
        if tool_name in FLEET_RO_TOOLS:
            return {"decision": "auto_approve"}
        return {"decision": "force_ask", "reason": _summarize_fleet(tool_name, args)}

    if family == "ha-phoenix86":
        if tool_name in HA_RO_TOOLS:
            return {"decision": "auto_approve"}
        if tool_name == "ha_get_integration":
            if args.get("include_flow") or args.get("include_diagnostics"):
                return {
                    "decision": "force_ask",
                    "reason": "Home Assistant integration flow preview or diagnostics dump on phoenix86",
                }
            return {"decision": "auto_approve"}
        if tool_name == "ha_call_service":
            domain_raw = args.get("domain")
            service_raw = args.get("service")
            unexpected = set(args.keys()) - HA_SAFE_SERVICE_KEYS
            if (
                isinstance(domain_raw, str)
                and isinstance(service_raw, str)
                and (domain_raw.strip().lower(), service_raw.strip().lower()) in HA_ASK_SERVICES
                and not unexpected
            ):
                domain = domain_raw.strip().lower()
                service = service_raw.strip().lower()
                return {
                    "decision": "ask",
                    "reason": f"Home Assistant control on phoenix86: {domain}.{service}",
                }
            return {
                "decision": "force_ask",
                "reason": f"Home Assistant privileged service call on phoenix86: {domain_raw}.{service_raw}",
            }
        return {
            "decision": "force_ask",
            "reason": f"Home Assistant mutating/admin action on phoenix86: {tool_name}",
        }

    return {"decision": "force_ask", "reason": f"Unhandled MCP tool family: {family}"}


def main() -> int:
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            result: dict[str, Any] = {"decision": "force_ask", "reason": "Empty PreToolUse payload"}
        else:
            payload = json.loads(raw)
            result = evaluate_payload(payload)
    except Exception:
        result = {"decision": "force_ask", "reason": "Internal fleet-ops PreToolUse gate error"}

    sys.stdout.write(json.dumps(result) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
