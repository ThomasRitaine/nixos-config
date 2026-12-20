{
  pkgs,
  ...
}:

let
  pluginJson = pkgs.writeText "pre-push-review-plugin.json" (
    builtins.toJSON {
      name = "pre-push-review";
      version = "1.0.0";
      author = "thomas";
      description = "Always-on rule requiring an independent read-only review before pushing or deploying non-trivial changes.";
    }
  );

  # Link the rule via a plugin and the subagent under ~/.gemini/config/agents/
  # (native Antigravity plugins load rules/skills/hooks/mcp, not agents/).
  initScript = pkgs.writeShellScript "antigravity-pre-push-review-init" ''
    set -euo pipefail
    HOME="/home/thomas"
    PLUGIN="$HOME/.gemini/config/plugins/pre-push-review"
    AGENT_DIR="$HOME/.gemini/config/agents/pre-push-reviewer"

    mkdir -p "$PLUGIN/rules" "$AGENT_DIR"
    ln -sfn ${pluginJson} "$PLUGIN/plugin.json"
    ln -sfn ${./AGENTS.md} "$PLUGIN/rules/AGENTS.md"
    ln -sfn ${./agent.md} "$AGENT_DIR/agent.md"
  '';
in
{
  systemd.user.services.antigravity-pre-push-review-init = {
    description = "Install declarative Antigravity pre-push-reviewer agent and rule";
    wantedBy = [ "default.target" ];
    unitConfig.ConditionUser = "thomas";
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = initScript;
    };
  };
}
