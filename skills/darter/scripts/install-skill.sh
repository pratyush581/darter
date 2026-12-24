#!/bin/sh
# Install the darter agent skill into every coding agent found on this
# machine. Usage:
#   sh install-skill.sh [claude|copilot|opencode|hermes|pi|openclaw|cursor|all]
# From a darter checkout it copies ./skills/darter; otherwise it clones
# the repo shallowly. Project-local install: DARTER_SKILL_PROJECT=1
set -eu
TARGET="${1:-all}"
SRC=""
if [ -f "skills/darter/SKILL.md" ]; then SRC="skills/darter";
elif [ -f "$(dirname "$0")/../SKILL.md" ]; then SRC="$(dirname "$0")/..";
else
  TMP="$(mktemp -d)"; git clone -q --depth 1 https://github.com/pratyush581/darter.git "$TMP/darter"
  SRC="$TMP/darter/skills/darter"
fi
install_to() { # name dir
  mkdir -p "$2"; rm -rf "$2/darter"; cp -R "$SRC" "$2/darter"
  echo "installed darter skill for $1 -> $2/darter"
}
want() { [ "$TARGET" = "all" ] || [ "$TARGET" = "$1" ]; }
if [ "${DARTER_SKILL_PROJECT:-0}" = "1" ]; then
  want claude   && install_to "Claude Code (project)" ".claude/skills"
  want copilot  && install_to "Copilot (project)" ".github/skills"
  want opencode && install_to "OpenCode (project)" ".opencode/skills"
  want cursor   && install_to "Cursor (project)" ".cursor/skills"
  want openclaw && install_to "OpenClaw (workspace)" "skills"
else
  want claude   && install_to "Claude Code" "$HOME/.claude/skills"
  want copilot  && install_to "Copilot" "$HOME/.copilot/skills"
  want opencode && install_to "OpenCode" "$HOME/.config/opencode/skills"
  want hermes   && install_to "Hermes" "$HOME/.hermes/skills"
  want pi       && install_to "Pi" "$HOME/.pi/agent/skills"
  want openclaw && install_to "OpenClaw" "$HOME/.openclaw/skills"
  want cursor   && install_to "Cursor" "$HOME/.cursor/skills"
fi
echo "Done. Restart the agent / start a new session so it picks up the skill."
