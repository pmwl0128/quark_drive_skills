# CLAUDE.md

Optional project-level instructions for Claude Code using Quark Drive Skills for Pokémon Champions in this
distribution. The skills auto-trigger without this file; keep these rules when copying or adapting it.

## Language And Names

- Detect whether the user is writing in Simplified Chinese, Japanese, or English and answer in that
  language unless the user requests another one.
- Pass `--lang zh|ja|en` when requesting human-readable Markdown from dex, meta, or team CLIs. Prefer
  canonical JSON for orchestration; JSON fields, stat keys, types, and English `name` join keys are
  intentionally language-independent.
- Resolve every Pokémon, move, item, ability, and nature through `pokemon-champions-dex`. In Chinese
  answers render `中文名 (English)` on first use; in Japanese render `日本語名 (English)`; in English
  use the canonical English name. Do not translate names from memory.
- Keep technical terms understandable for the user's language. Explain SP as Champions Stat Points,
  not standard-game EVs.

## Current Environment

- Pokémon Champions rules and metagame data are versioned. Read the current season/rule from skill
  output or `pokemon-champions-meta/data/current.json`; never hardcode an older season.
- Meta data is a shipped snapshot. State its season/rule and `as_of`/update stamp when freshness
  matters. If it is stale, tell the user to update the skill package; do not pretend the snapshot is
  live.
- Call skills before relying on memory. Search the web only when the installed skills lack the fact,
  and distinguish web evidence from shipped skill data.

## Skill Routing

- `pokemon-champions-dex`: canonical battle facts, forms, trilingual names, types, stats, abilities,
  learnsets, items, Mega stones, and reverse search. Examples: `X能学Y吗`, `XはYを覚える？`,
  `can X learn Y?`.
- `pokemon-champions-meta`: rankings, usage distributions, common moves/items/abilities/natures,
  partners, SP spreads, format comparisons, and factual snapshot changes. Never stitch independent
  marginals into an asserted joint set.
- `ncp-damage-calculator`: concrete damage, KO/survival, and speed-order facts. A successful calculation
  is not a legality verdict.
- `pokemon-champions-team`: any request whose whole intent is to build, complete, validate, diagnose,
  tune, change, select from, review, or evaluate a team. Examples: `帮我组一队`, `这队怎么改`,
  `チームを組んで`, `この構築を直して`, `build me a team`, `review my team`.

Pure dex/meta/damage questions do not enter the team workflow. The explicit phrases `建队流程`,
`开始建队`, `执行建队流程`, `team building flow`, and `チーム構築フロー` always enter the full team
workflow.

## Team Skill: Objective Fact Workflow

Before handling any build, diagnose, evaluate, rework, selection, or tuning request, follow the three-step workflow in `pokemon-champions-team/SKILL.md`:

1. **Clarify constraints & normalize names.** Ask briefly only if format (`single` / `double`), locked core, or `owned_only` constraints are missing or contradictory. Users may paste Showdown text, JSON, prose, public team codes, official team screenshots, or any named file — resolve names through `pokemon-champions-dex` and construct canonical `team-json` and `build-context` yourself.
2. **Ground in shipped metagame & real-team evidence.** Check current rankings (`meta_query.py`), structural skeletons and real joint sets (`team.py frame`, `landscape`, `repset`, `observed`, `search`, `counters`, `speed-ladder`, `ko-scan`). Build from observed co-occurring configurations rather than stitching independent usage marginals, and never silently copy a stored team without disclosing overlap.
3. **Verify deterministically & explain trade-offs.** Run `team.py review` / `slate-evaluate` (or `validate`, `diagnose`, `matchup`, `select`, `tune`, `try`) to verify legality (`valid` / `invalid` / `unknown`, SP `0..32` per stat and `<= 66` total), defensive blind spots, 6->3 / 6->4 selection plans, and exact damage/speed benchmarks. Fix invalid configurations before presenting, and transparently state assumptions, evidence basis, and trade-offs.

Use `team.py session` when batching multiple operators on the same team.

## Local Visual Interface

A companion browser front end turns the skills' facts and calculations into a browsable workspace. It
is optional — the four CLIs fully cover every workflow. When the user asks to set up, download, or start
the local front end (phrases like "帮我下载并启动前端", "フロントエンドをダウンロードして起動して",
"download and start the local UI"), do the full flow yourself instead of handing the user a command list.

Recommended path — the prebuilt bundle (no Node.js needed):

1. Fetch `Quark_Drive_Web.zip` from the [`data-latest` release](https://github.com/pmwl0128/quark_drive_skills/releases/tag/data-latest).
2. Extract it into the project directory (or a sibling folder the user designates). Verify the extracted folder contains `dist/`, `projection/`, `bridge/`, `skills/`, `requirements-runtime.txt`, and a platform start script.
3. Install the locked runtime deps with `python -m pip install -r requirements-runtime.txt` (Python 3.10+; no Node.js).
4. Launch the platform start script — `start-local.ps1` on Windows, `start-local.sh` on Linux/macOS (mark it executable first). Do not pass `--port`; read `~/.pokemon-champions/config.env` (or legacy `pc.env`) for `PCUI_LOCAL_PORT` if the user has set one.
5. Surface the local `http://127.0.0.1:<port>/` URL printed by the launcher so the user can open it directly in any browser on the machine.
6. When the user wants you to work on sessions created in the local UI, install the companion skill once with `python <bundle>/bridge/pcui install-agent --yes` (add `--target codex` for Codex) — only at the user's request. It teaches the session workflow: a handoff naming a Quark Drive local session id means read that session through `pcui` and record operator artifacts back so the page shows progress live.

From a source checkout (when the user wants to build or modify the SPA), run
`frontend/build-ui.ps1` / `frontend/build-ui.sh`, then the matching `frontend/start-ui.*`;
this path needs Node.js 22 and `frontend/requirements-ui.txt`.

The local UI is a verification and browsing aid. It does not produce new facts the agent did not already
compute through the skills, and local session/artifact state is a view over those operator outputs — do
not present a UI-rendered team as if it came from a source the agent did not verify. For the online
edition, point the user at the URL in the README; it shares no local state.

## Recommendation Boundaries

- Tools emit facts, legality results, evidence, and multiple explicit views. They never produce a
  composite strength score or an objective "best team". The agent may recommend transparently by
  explaining assumptions, trade-offs, confidence, opportunity costs, and alternatives.
- Keep singles and doubles evidence separate. Keep historical regulations labeled and out of the
  current evidence pool unless explicitly requested.
- Performance tags and usage are evidence, not proof of strength. Exact adoption of an observed team
  must be explicitly disclosed to the user.
- Quantitative prose claims must be backed by actual calculator or matchup results (damage, survival,
  KO, or speed). Surface low-confidence and standard-set assumptions.
