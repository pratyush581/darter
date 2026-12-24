# Coding-agent skill

Darter ships an **agent skill**: instructions that make a coding agent
(Claude Code, Copilot, OpenCode, Hermes, Pi, OpenClaw, Cursor) an expert
in darter — building new apps and migrating FastAPI / Litestar / Flask /
Starlette apps without losing features, with a migration ledger and
end-to-end verification (tests, OpenAPI diff, contract tests, load
smoke, rollback).

The skill lives in the repo at
[`skills/darter/`](https://github.com/pratyush581/darter/tree/main/skills/darter)
(`SKILL.md` + `references/` for API surface, migration mapping tables,
and verification).

## One-shot install (all agents)

```bash
curl -fsSL https://raw.githubusercontent.com/pratyush581/darter/main/skills/darter/scripts/install-skill.sh | sh
# or, from a checkout:
sh skills/darter/scripts/install-skill.sh          # all agents, user-level
sh skills/darter/scripts/install-skill.sh claude   # just one
DARTER_SKILL_PROJECT=1 sh skills/darter/scripts/install-skill.sh  # project-local
```

Restart the agent / start a new session afterwards.

## Manual install per agent

Copy the `skills/darter` directory to your agent's skills folder:

| Agent | User-level | Project-level |
|---|---|---|
| Claude Code | `~/.claude/skills/darter` | `.claude/skills/darter` |
| Copilot (VS Code) | `~/.copilot/skills/darter` | `.github/skills/darter` |
| OpenCode | `~/.config/opencode/skills/darter` | `.opencode/skills/darter` |
| Hermes | `~/.hermes/skills/darter` | — |
| Pi | `~/.pi/agent/skills/darter` | `.pi/skills/darter` |
| OpenClaw | `~/.openclaw/skills/darter` | `skills/darter` (workspace) |
| Cursor | `~/.cursor/skills/darter` | `.cursor/skills/darter` |

```bash
git clone --depth 1 https://github.com/pratyush581/darter.git /tmp/darter
cp -R /tmp/darter/skills/darter ~/.claude/skills/darter   # adjust target
```

Skill folder conventions move fast; if your agent does not pick it up,
check its current docs for the skills directory — the skill itself is a
plain `SKILL.md` with references, no agent-specific syntax.

## Use it

Ask your agent, for example:

- “Build a darter API with OAuth2, websockets and uploads.”
- “Migrate this FastAPI app to darter without losing any feature.
  Keep a migration ledger and verify end to end.”

The skill forces ledger-first work: inventory every route/feature,
characterize the old app, strangler-migrate group by group, and prove
parity with tests + OpenAPI diff + contract tests before cutover.
