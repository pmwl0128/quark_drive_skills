---
name: pokemon-champions-ui-session
description: Work on a Quark Drive Console (local Pokémon Champions UI) session — read its request, format, attached team and artifacts through the pcui CLI or MCP tools, run deterministic team operators (`frame`, `slate-evaluate`, `review`, `try`, `diagnose`, `tune`, etc.) with session artifacts recorded live, and wait for reader decisions in the panel. Trigger when the user asks to handle a Quark Drive local session (including an exact session id), continue one after deciding in the panel, or wants their work shown in the local Console. Chinese examples include "处理 Quark Drive 本地会话 <id>", "继续处理会话 <id>", "处理当前 Pokémon UI 会话". English examples include "work on Quark Drive local session <id>", "continue session <id>", "work on the current Pokémon UI session". Japanese examples include "Quark Driveのローカルセッション <id> を処理して", "セッション <id> を続けて".
---

# Quark Drive Console Session

Collaborate with the local Console (`pcui serve`) through one shared session store: read session metadata and artifacts, run deterministic `pokemon-champions-team` operators with `--session <S>` so progress appears live in the UI, and hand the user a direct loopback link (`http://127.0.0.1:<port>/sessions/<S>`).

## CLI & MCP

The `pcui` command for this machine: `{{PCUI_CMD}}` (bridge directory: `{{BRIDGE_DIR}}`)

```
{{PCUI_CMD}} session show <S>                           # meta (intent, format, team) + heads + ledger
{{PCUI_CMD}} run <op> --session <S> [--file f.json] [--context ctx.json] [--args '<json>'] [--out out.json]
{{PCUI_CMD}} session wait <S> [--for decision|intake-answer] [--timeout 1800]
{{PCUI_CMD}} session deliver <S> --revision <R> [--target draft|review|trial|diagnose|tune-result|slate] [--summary "..."]
{{PCUI_CMD}} artifact get --session <S> --kind <kind>
{{PCUI_CMD}} artifact put --session <S> --kind <kind> --revision <R> --file out.json
{{PCUI_CMD}} session create --intent "<request>" [--format double] [--kind build] [--team team.json]
{{PCUI_CMD}} open --no-browser [--session <S>]          # direct loopback URL to the Console
```

When `quark-drive` MCP tools (`{{PCUI_CMD}} mcp`) are registered, use `session_list`, `session_show`, `session_create`, `session_deliver`, `artifact_get`, `artifact_put`, `run_operator`, `session_wait`, `open_link`, plus typed deterministic tools (`team_review`, `team_try`, `team_fill`, `team_tune_cell`, `team_tune_frontier`, `team_counters`, `team_ko_scan`, `team_speed_ladder`, `team_scenario`, `team_threshold`, and `inference_*`).

Always pass the exact session id explicitly on every command (`session use` is human-only). Pass `--out` (or `output_path`) for large outputs (`frame`, `slate-evaluate`, `diagnose`, `review`, `try`) so the full JSON is saved locally while a compact summary returns on stdout.

## Session Artifacts Recorded by `run --session`

| op | submitted kinds |
|---|---|
| `frame` | `frame` |
| `slate-evaluate` | `slate` (summary view in Console; full output saved via `--out`) |
| `diagnose` (with `--file team.json`) | `team`, `diagnose` |
| `review` | `review` (display summary) |
| `try` | `trial` (display summary; original team unchanged) |
| `tune` | `tune-result` (frontier outputs projected to summary in Console) |

## Workflow

1. **Read the session**: `session show <S>` gives `meta.intent`, `meta.format`, `meta.requestKind`, `meta.team`, `heads`, `revision`, and `ledger`. Read existing artifacts (`decision`, `team`, `review`, `slate`) via `artifact get` before acting.
2. **Ground & evaluate**: follow `pokemon-champions-team` (`frame`, `repset`, `landscape`, `review`, `try`, `slate-evaluate`, `tune`) via `run <op> --session <S>`.
3. **Present & deliver**: use `artifact put --revision <R>` for custom session artifacts (`context`, `draft`), keeping species/moves/items/abilities in English canonical form where the UI localizes them. A `draft`, `review`, `trial`, or `diagnose` artifact alone does NOT mark the session done — when your final result is verified and ready for the reader, explicitly run `session deliver <S> --revision <R> [--target <kind>]` (or MCP `session_deliver`) to bind the final artifact hash and transition the session to `done`. Any later work artifact or reader turn automatically supersedes completion so you can continue cleanly. On 409 conflict, re-read `session show <S>` before writing.
