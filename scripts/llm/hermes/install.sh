#!/usr/bin/env bash
# Install or update Hermes Agent with this repo's config, on any Linux machine
# on the LAN (GPU-VM.md → Consumers). Re-run after editing config.yaml or
# SOUL.md; pass --config-only to skip the installer.
#
#   scripts/llm/hermes/install.sh [--config-only]
#
# Two profiles, both from config.yaml and SOUL.md:
#   default  ($HERMES_HOME, `hermes`)  plus rea.yaml (REA's MCP server, for
#            reverse engineering with Ghidra) only where the rea CLI and
#            Ghidra exist, and mk.yaml (MK's MCP server, which runs Luau in
#            a Roblox client) only where ~/.local/bin/mk-0 exists; otherwise
#            no MCP servers
#   roblox   (`roblox`, `hermes -p roblox`)  plus roblox.yaml (Roblox Studio's
#            MCP server with 16 of its tools, SearXNG web search) and the
#            roblox-studio skill; only where ~/.local/bin/roblox-studio-mcp
#            exists
#   supervisor  (`hermes -p supervisor`)  supervisor/SOUL.md and
#            supervisor/supervisor.yaml: the reviewer's instructions, which
#            the goal-supervisor plugin sends with each /goal turn's review
#            (the profile itself runs only as the plugin's fallback). The
#            default profile gets the plugin (plugins/goal-supervisor) and
#            goal-supervisor.yaml, which enables it
# Each keeps its own memory, sessions and skills.
#
# patches/*.patch are local fixes to the pinned release's source, applied to
# $HERMES_HOME/hermes-agent on every run (--config-only too, since a reinstall
# replaces the source). One already applied is skipped; one that fails to
# apply stops the script, so re-check them when VERSION changes.
#
# REA's paths, each overridable from the environment: the rea script
# (`command -v rea`, else ~/.npm-global/bin/rea), GHIDRA_INSTALL_DIR
# (/opt/ghidra), REA_JAVA_HOME (/usr/lib/jvm/java-25-openjdk: Ghidra 12.2
# needs Java 25), and the JADX jar for APKs, used only if it exists.
#
# Needs ~/.config/llama/api-key (mode 600) holding an API key for VM 105's
# router; copying it there is the owner's step. This script copies it into
# each profile's .env as LLAMA_API_KEY (config.yaml's key_env) without
# printing it, so re-run it after changing the key.
set -euo pipefail

VERSION=v2026.9.24
HERE=$(cd "$(dirname "$0")" && pwd)
HERMES_HOME=${HERMES_HOME:-$HOME/.hermes}
HERMES=$HOME/.local/bin/hermes
KEY=$HOME/.config/llama/api-key
# Runs Roblox Studio's bundled StudioMCP.exe --stdio in Vinegar's Wine prefix
# (the same wrapper Claude Code uses). Per machine, not in git.
STUDIO_MCP=$HOME/.local/bin/roblox-studio-mcp
# MK's MCP server: the wrapper the MK installer writes. Per machine, not in git.
MK_BIN=${MK_BIN:-$HOME/.local/bin/mk-0}
REA_BIN=${REA_BIN:-$(command -v rea || echo "$HOME/.npm-global/bin/rea")}
GHIDRA_DIR=${GHIDRA_INSTALL_DIR:-/opt/ghidra}
REA_JAVA_HOME=${REA_JAVA_HOME:-/usr/lib/jvm/java-25-openjdk}
JADX_JAR=${REA_JADX_MCP_JAR:-$HERMES_HOME/cache/jadx-headless-mcp-0.8.0-all.jar}

if [[ ${1:-} != --config-only ]]; then
  # The tag's own installer, not the site's: that one serves main.
  url=https://raw.githubusercontent.com/NousResearch/hermes-agent/$VERSION/scripts/install.sh
  tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' EXIT
  curl -fsSL "$url" -o "$tmp/install.sh"
  # It asks for sudo for ripgrep and build headers even when present; with no
  # answer it carries on.
  bash "$tmp/install.sh" --branch "$VERSION" --skip-setup --skip-browser \
    --skip-computer-use --non-interactive </dev/null
fi

for patch in "$HERE"/patches/*.patch; do
  [[ -e $patch ]] || continue
  if git -C "$HERMES_HOME/hermes-agent" apply -R --check "$patch" 2>/dev/null; then
    echo "$(basename "$patch") already applied"
  else
    git -C "$HERMES_HOME/hermes-agent" apply "$patch"
    echo "$(basename "$patch") applied to $HERMES_HOME/hermes-agent"
  fi
done

# config.yaml, SOUL.md (or the one given) and the humanizer skill into one
# profile's home.
install_profile() {
  local home=$1 soul=${2:-$HERE/SOUL.md}
  install -d -m 700 "$home"
  install -m 600 "$HERE/config.yaml" "$home/config.yaml"
  install -m 644 "$soul" "$home/SOUL.md"
  # Replaces Hermes' bundled humanizer, which has the session's own model do
  # the rewriting. Hermes' skill sync leaves a changed skill alone.
  install -D -m 644 "$HERE/skills/humanizer/SKILL.md" \
    "$home/skills/creative/humanizer/SKILL.md"
  echo "config.yaml, SOUL.md and the humanizer skill installed in $home"
}

# An overlay merged into a profile's config.yaml: dicts merge, lists gain the
# items they lack. Each further PATH=VALUE then sets one dotted path (a
# number indexes a list). Hermes' own venv has ruamel.yaml, which keeps
# config.yaml's comments.
merge_overlay() {
  local config=$1 overlay=$2
  shift 2
  "$HERMES_HOME/hermes-agent/venv/bin/python" -I - "$config" "$overlay" "$@" <<'PY'
import sys
from ruamel.yaml import YAML

config, overlay, *sets = sys.argv[1:]
yaml = YAML()
yaml.width = 4096
# Keep "off" quoted: Hermes reads config.yaml with PyYAML (YAML 1.1), where a
# bare off is the boolean false. And keep config.yaml's list indentation.
yaml.preserve_quotes = True
yaml.indent(mapping=2, sequence=4, offset=2)
with open(config) as f:
    base = yaml.load(f)
with open(overlay) as f:
    extra = yaml.load(f)

def merge(dst, src):
    for key, value in src.items():
        if isinstance(value, dict) and isinstance(dst.get(key), dict):
            merge(dst[key], value)
        elif isinstance(value, list) and isinstance(dst.get(key), list):
            dst[key].extend(v for v in value if v not in dst[key])
        else:
            dst[key] = value

def key(node, k):
    return int(k) if isinstance(node, list) else k

merge(base, extra)
for item in sets:
    path, value = item.split("=", 1)
    *parents, leaf = path.split(".")
    node = base
    for k in parents:
        node = node[key(node, k)]
    node[key(node, leaf)] = value
with open(config, "w") as f:
    yaml.dump(base, f)
PY
}

homes=("$HERMES_HOME")
install_profile "$HERMES_HOME"

if [[ -x $REA_BIN && -d $GHIDRA_DIR ]] && node=$(command -v node); then
  rea_sets=(
    "mcp_servers.rea.command=$node"
    "mcp_servers.rea.args.0=$REA_BIN"
    "mcp_servers.rea.env.GHIDRA_INSTALL_DIR=$GHIDRA_DIR"
  )
  if [[ -d $REA_JAVA_HOME ]]; then
    rea_sets+=("mcp_servers.rea.env.JAVA_HOME=$REA_JAVA_HOME")
  else
    echo "warning: $REA_JAVA_HOME missing; REA's Ghidra runs on the default java" >&2
  fi
  [[ -f $JADX_JAR ]] && rea_sets+=("mcp_servers.rea.env.REA_JADX_MCP_JAR=$JADX_JAR")
  merge_overlay "$HERMES_HOME/config.yaml" "$HERE/rea.yaml" "${rea_sets[@]}"
  echo "rea.yaml merged into $HERMES_HOME (rea: $REA_BIN, Ghidra: $GHIDRA_DIR)"
fi

if [[ -x $MK_BIN ]]; then
  merge_overlay "$HERMES_HOME/config.yaml" "$HERE/mk.yaml" "mcp_servers.mk.command=$MK_BIN"
  echo "mk.yaml merged into $HERMES_HOME (mk: $MK_BIN)"
fi

# goal-supervisor: the plugin in the default profile, which enables it, and
# the supervisor profile it runs to review each /goal turn.
install -d "$HERMES_HOME/plugins/goal-supervisor"
install -m 644 "$HERE/plugins/goal-supervisor/__init__.py" \
  "$HERE/plugins/goal-supervisor/plugin.yaml" "$HERMES_HOME/plugins/goal-supervisor/"
merge_overlay "$HERMES_HOME/config.yaml" "$HERE/goal-supervisor.yaml"
SUPERVISOR_HOME=$HERMES_HOME/profiles/supervisor
if [[ ! -f $SUPERVISOR_HOME/config.yaml ]]; then
  "$HERMES" profile create supervisor --no-alias --no-skills \
    --description "Reviews each /goal turn of the work agent and returns continue/steer/escalate JSON. No file or terminal tools; never grants user-reserved approvals."
fi
install_profile "$SUPERVISOR_HOME" "$HERE/supervisor/SOUL.md"
merge_overlay "$SUPERVISOR_HOME/config.yaml" "$HERE/supervisor/supervisor.yaml"
homes+=("$SUPERVISOR_HOME")
echo "goal-supervisor plugin and the supervisor profile installed"

if [[ -x $STUDIO_MCP ]]; then
  ROBLOX_HOME=$HERMES_HOME/profiles/roblox
  # create makes the `roblox` command and seeds the bundled skills; once.
  if [[ ! -f $ROBLOX_HOME/config.yaml ]]; then
    "$HERMES" profile create roblox \
      --description "Roblox Studio work through Studio's MCP server."
  fi
  install_profile "$ROBLOX_HOME"
  # roblox.yaml on top: web search, the MCP server and its tool list.
  merge_overlay "$ROBLOX_HOME/config.yaml" "$HERE/roblox.yaml" \
    "mcp_servers.roblox-studio.command=$STUDIO_MCP"
  install -D -m 644 "$HERE/skills/roblox-studio/SKILL.md" \
    "$ROBLOX_HOME/skills/software-development/roblox-studio/SKILL.md"
  echo "roblox.yaml merged and the roblox-studio skill installed in $ROBLOX_HOME"
  homes+=("$ROBLOX_HOME")
fi

install -D -m 755 "$HERE/../humanize" "$HOME/.local/bin/humanize"
echo "humanize command installed"

if [[ ! -s $KEY ]]; then
  echo "missing $KEY: copy the agents key there (mode 600) before using hermes" >&2
  exit 1
fi
[[ $(stat -c %a "$KEY") == 600 ]] || echo "warning: $KEY is not mode 600" >&2

# Replace any LLAMA_API_KEY line in each .env, keeping the rest. printf is a
# bash builtin, so the key never reaches a process's argv.
for home in "${homes[@]}"; do
  env_file=$home/.env
  tmp_env=$(mktemp "$home/.env.XXXXXX")
  {
    if [[ -f $env_file ]]; then
      grep -v -e '^LLAMA_API_KEY=' -e '^SEARXNG_URL=' "$env_file" || true
    fi
    printf 'LLAMA_API_KEY=%s\n' "$(tr -d '[:space:]' <"$KEY")"
    # roblox.yaml's web search: the cluster's SearXNG (any node IP answers).
    if [[ $home == "${ROBLOX_HOME:-}" ]]; then
      echo "SEARXNG_URL=http://192.168.50.104:8080"
    fi
  } >"$tmp_env"
  chmod 600 "$tmp_env"
  mv "$tmp_env" "$env_file"
  echo "LLAMA_API_KEY set in $env_file"
done

# doctor exits 1 for warnings it can't fix (the npm advisories), so its status
# isn't a verdict; read the lines instead. Healthy: no ✗, routing resolves.
"$HERMES" doctor 2>&1 | grep -E '✗|auxiliary task routing|Config version' || true
