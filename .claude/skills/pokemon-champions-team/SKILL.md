---
name: pokemon-champions-team
description: Pokémon Champions single/double team building, legality validation, diagnostics, matchup analysis, SP tuning, and real-team evidence queries. Use for producing, completing, changing, reviewing, or evaluating a team (e.g. "帮我组一队", "配一套双打", "围绕X做一队", "这队怎么改", "这队怎么选"; "build me a team", "team around X", "rework/review my team"; "チームを組んで", "この構築を直して", "選出を見て"), as well as parsing/validating teams, resolving public team codes or team screenshots, scanning metagame speed lines (环境速度线 / speed ladder), OHKO/2HKO tables, type effectiveness, current rules, or observed counters (谁能应对X / who counters X).
---

# Pokémon Champions Team

Objective operator toolbox for building, validating, diagnosing, matchup-testing, and tuning Pokémon Champions single/double teams. Every script returns deterministic facts and legality verdicts — never invent a composite strength score or declare a single "best" team.

Sibling factual authorities:
- `$pokemon-champions-dex`: canonical names, forms, stats, types, abilities, items, learnsets.
- `$pokemon-champions-meta`: in-game usage rankings, common configurations, partners, and competitive Top Meta (`meta_query.py topmeta`; high-level queries use `--scope high`).
- `$ncp-damage-calculator`: exact single-pair damage, KO/survival, and speed-line math.

## 3-Step Workflow & Compact 2-Batch `session` Paradigm (3–4 Turns Total)

1. **Clarify format & core constraints**: Confirm `single` or `double` (never mix the two metagames), current regulation (`rules-facts`), locked/preferred anchors, owned-only restrictions, or avoided species/items. If core constraints are ambiguous on an open-ended request, briefly clarify with the user first.
2. **Batch 1 — Ground in one `team.py session`**: Pack `frame` + `repset` + `counters` (or baseline `review` + `repset` + `counters` when editing an existing team) into **one** `session --spec -` call so sets (item + ability + moves + SP) come from real co-occurring builds rather than stitched marginal guesses or training priors.
3. **Batch 2 — Verify or patch/tune in one `team.py session`, then explain trade-offs**: Construct 1–2 legal 6-member candidates (`team-json`, SP `0–32` per stat and `≤ 66` total) and verify in **one** `session --spec -` packing `validate` + `review` (or `slate-evaluate`), or `try` + `tune` when editing/tuning. Keep repair **strictly bounded** (fix any legality error immediately; otherwise run **at most 1** targeted `try` / `replace` / `tune` follow-up batch only if a hard constraint or named-threat floor fails — every legal team has residual C0/C1 trade-offs, so disclose them objectively instead of looping), then present the verified configuration(s), evidence basis, selection plans (6→3 single / 6→4 double), and matchup trade-offs.

## Operator Toolbox (`python scripts/team.py <command>`)

Run `python scripts/team.py schema` or `python scripts/team.py vocab --format json` for live CLI options and enumerated vocabularies.

### Standard 2-Batch Execution (`session --spec -`) & `< 8 KB` `view: "brief"` Rule

Always compress multi-operator work into **2 `python scripts/team.py session --spec -` batches** (keeping the whole task within **3–4 agent turns**) instead of chaining 7–8 separate CLI calls. Read-only inline-JSON `session` batches automatically reuse a running local `pcui serve` warm worker pool when available and fall back offline transparently.

- **Do not preemptively read `references/schema.md`, `references/examples.md`, or `--help`** unless a command rejects a field — the templates below cover standard build, rework, slate, fill, tune, select, and bring-sheet calls.
- **Prefer `"view": "brief"` in `session` batches** (`"view": "brief"` returns `< 4 KB` of decision-complete, facts-only JSON per step — keeping a full 4–5 step `session` under `8 KB` directly on stdout with **zero** custom Python/jq post-filter wrappers and zero shell stdout truncation! Use `"view": "summary"` or `--out full.json` only when a downstream UI or file consumer needs expanded tables).
- **Eliminate redundant steps**:
  - `repset` accepts a **multi-species list** `"species": ["Garchomp", "Incineroar", "Rillaboom"]` in `session` (returns all archetypes in 1 step; note `repset` archetypes emit SP under `sps`, while `team-json` members use `spread`, and `"view": "brief"` `frame` `core_candidates[].set` already normalizes `spread`).
  - `review` **already runs `validate` + `diagnose` + `matchup` + `select`** in one pass (`result.legality` has full errors), and `try` **already validates and reviews `after`** (`after_legality`, `after_grades`, `comparison`) — **never** prepend a duplicate `validate` before `review` or append a redundant `validate`/`review` turn after `try`.
  - Showdown pastes can be passed directly in `"file"` (multi-line string) or piped to `python scripts/team.py parse - --format double --output json`.
- **Flat step keys & format/context rules**: Session steps use **flat top-level keys** (no `args` wrapper, never `cmd`). `validate`, `review`, `try`, `replace`, `fill`, `tune`, `select`, `slate-evaluate`, and `bring-sheet` read battle format from `team.format` / `context.format` — **do not** pass `format` or `game_format` on them or on `rules-facts`. Valid `context` keys include `format`, `locked`, `prefer`, `avoid`, `avoid_soft`, `owned`, `owned_only`, `wants`, `keep_mega`, `mega_posture` (`environment|none|single|multi`), `exclude_tactics` (`hazards|pivot|screens|setup|stall|tailwind|trickroom|weather`), `meta_conformance` (`proven|off_meta`), `style_lean` (`offense|balance|defense`), `variance_tolerance` (`averse|tolerant`), `goals`, `benchmarks`, `need` (all `need` lists in `fill` are strict `AND` conjunctions — keep `need` focused to 1–2 hard requirements), and `replace`.

**Batch 1A (New Build — pack `rules-facts` + `frame` + multi-species `repset` + `counters` in 1 call, `< 8 KB` total):**
```json
[
  {"op": "rules-facts"},
  {"op": "frame", "format": "double", "context": {"format": "double", "locked": ["Garchomp"]}, "draw": 4, "view": "brief"},
  {"op": "repset", "species": ["Garchomp", "Incineroar", "Rillaboom", "Whimsicott"], "format": "double", "max_clusters": 2},
  {"op": "counters", "species": "Sneasler", "format": "double", "top_n": 15, "view": "brief", "summary_limit": 5}
]
```

**Batch 2A (New Build — verify 1 candidate via `review`, or compare 2 candidates side-by-side via `slate-evaluate`, + optional `bring-sheet` via `$ref`):**
```json
[
  {"op": "review", "file": {"format": "double", "pokemon": ["..."]}, "context": {"format": "double", "locked": ["Garchomp"]}, "top_k": 8, "view": "brief"},
  {"op": "bring-sheet", "file": {"$ref": "/0/result"}, "notes": "Lead plan & matchup reminders"}
]
```
*(For 2 distinct candidates, use `{"op": "slate-evaluate", "file": {"context": {"format": "double"}, "teams": [team_a, team_b]}, "top_k": 8, "view": "brief"}`.)*

**Batch 1B & 2B (Edit / Rework / SP Tune Existing Team — 2 calls total, `< 7 KB` each):**
```json
[
  {"op": "review", "file": {"format": "double", "pokemon": ["..."]}, "top_k": 8, "view": "brief"},
  {"op": "fill", "file": {"format": "double", "pokemon": ["..."]}, "slot": 5, "context": {"format": "double", "need": {"resist": ["Ice"], "role": ["fake_out"]}}},
  {"op": "repset", "species": ["Incineroar", "Rillaboom"], "format": "double", "max_clusters": 2}
]
```
```json
[
  {"op": "try", "file": {"format": "double", "pokemon": ["..."]}, "changes": [{"slot": 5, "set": {"species": "Incineroar", "item": "Sitrus Berry", "ability": "Intimidate", "nature": "Careful", "moves": ["Fake Out", "Flare Blitz", "Parting Shot", "Darkest Lariat"], "spread": {"hp": 32, "atk": 2, "def": 12, "spa": 0, "spd": 18, "spe": 2}}}], "top_k": 8, "view": "brief"},
  {"op": "tune", "file": {"team": {"format": "double", "pokemon": ["..."]}, "member": "Rillaboom", "top_k": 10, "conditions": {}}, "frontier": true, "view": "brief"}
]
```

Grouped commands use `--format single|double` where a battle format is accepted and `--output json|md` where supported. Use JSON for JSON-only operations such as `inspect review` and `inspect rules-facts`.

| Group | Public subcommands |
|---|---|
| `import` | `code`, `code-status`, `image-ocr` |
| `ground` | `frame`, `repset`, `observed`, `landscape`, `counters`, `ko-scan`, `oppmatrix` |
| `inspect` | `validate`, `diagnose`, `review`, `try`, `slate-evaluate`, `fill`, `replace`, `type-matchup`, `rules-facts`, `bring-sheet` |
| `sim` | `matchup`, `select`, `scenario`, `threshold` |
| `tune` | `speed-ladder` |
| `library` | `search`, `show`, `topmeta`, `field-buckets` |

Run `parse <file>` and `tune <file>` directly. Legacy top-level commands still accept `--game-format single|double` for battle format and `--format json|md` for output where supported.

### Input, Legality & Whole-Team Review
- `parse <file> [--game-format single|double]`: Parse Showdown text or `team-json` into canonical `team-json`.
- `team-code <public-code> [--cache-only]` (alias `code`): Resolve a 10-character public rental code into a 6-member `team-json` (`references/team-codes.md`).
- `image-ocr <ability-img> <stats-img> [--game-format single|double]`: Recognize an official two-screenshot Champions team summary (Ability + Stats tabs) into canonical `team-json`.
- `validate <team.json> [--context ctx.json]`: Enforce Champions legality (roster, learnsets, Species/Item Clause, Mega stones, 0–32 / ≤66 SP caps, `owned_only`).
- `diagnose <team.json> [--aspect defense|offense|speed|roles|all] [--with-check [--top-k N]]`: Structural type coverage, speed tiers, speed control, and functional role checklist.
- `review <team.json> [--context ctx.json] [--focus targets.json] [--top-k 8] [--opponents roster.json --conditions field.json] [--view summary|full --out full.json]`: Single-command whole-team checkup combining `validate` + `diagnose` + `matchup` + `select`.
- `try <team.json> --changes changes.json [review options]`: Non-destructive copy trial (`[{slot, set}]`) returning before/after reviews, structural diffs, and opponent-floor changes.
- `slate-evaluate <slate.json> [--top-k N] [--frame-output frame.json] [--view full|summary]`: Batch-evaluate multiple candidate teams (`{context, teams:[...], frame_bindings?}`): cheap legality/constraint funnel first, matchup battery + side-by-side comparison for survivors.

### Matchup, Selection & SP Tuning
- `matchup <team.json> [--top-k N] [--opponents roster.json | --field-pool bucket] [--conditions field.json] [--as-checks] [--view full|summary]`: Live member × meta Top-K (or weighted `field-buckets` / `--field-pool`) speed/damage battery and C2/C1/C0 check-coverage holes.
- `select <team.json> [--context ctx.json] [--with-check [--top-k N | --opponents roster.json [--conditions field.json]]] [--require-no-c0] [--must-cover A B] [--require-member SLOT|NAME ...] [--active-mega FORM|none]`: Enumerate 6→3 (single) / 6→4 (double) lineups, active Mega routes, optional per-lineup CHECK coverage, inclusion-minimal static CHECK `slot_duty`, declarative constraint filters with exclusion witnesses, and 1–6 opponent bidirectional `preview_matrix` (zero extra NCP; neutral order, never ranked).
- `bring-sheet <artifact.json> [--team <team.json>] [--candidate N] [--notes TEXT|FILE] [--lang zh|en|ja] [--format md|json]`: Render a deterministic offline pre-match Bring Sheet from `review` / `try` / `diagnose` / `matchup` / `slate-evaluate` / `team-json` with 5-tuple reproducibility watermark, canonical `input_digest` (pass `--team` when the artifact omits full team sets), speed lines, OHKO/caveats, `slot_duty`, and separated user notes / AI prose.
- `tune <team.json> --context benchmarks.json` (or `<cell-spec.json> --from-cell`, or `<frontier-spec.json|team.json> --frontier [--top-k N] [--opponents roster.json] [--conditions field.json]`): Compute legal SP cliff cards for `survive` / `outspeed` (incl. Trick Room under-speed) / `ohko` / `2hko` benchmarks across nature/item lanes, or run a 66-SP speed-conditioned decomposable Pareto frontier scan with verifiable before/after flip ledgers.
- `threshold <threshold.json>`: Solve minimum legal SP (with optional secondary stat maximization and item comparison) against cached common builds.
- `scenario <scenario.json>`: Run one exact encounter against cached common builds with stated set/field overrides.

### Metagame Reference & Real-Team Library
- `frame --game-format single|double [--context ctx.json] [--species A B] [--draw N --seed INT]`: Extract data-grounded structural skeletons and real `(item, ability)` core sets to build upon.
- `repset <species> --game-format single|double [--season M-x] [--max-clusters N]`: Real-team `(item, ability)` archetypes, co-occurring moves, and observed SP shapes.
- `landscape --game-format single|double [--context ctx.json] [--species A B] [--aspects offense defense] [--scope high]`: Structural distributions (speed control, Mega slot counts, role norms, co-occurring cores) across the real-team library.
- `observed --game-format single|double [--context ctx.json] [--species A B] [--order overlap|tier|recent|diversity] [--limit N]`: Retrieve observed real teams matching constraints as AI-facing evidence (decompose patterns; do not silently copy whole teams verbatim).
- `search --game-format single|double [--query JSON | --where JSON | --species ...] [--collapse]` & `show <team-id>`: Exact boolean/slot search and single-team inspection over the real-team library (`oppmatrix` and `topmeta` also available for cached build×build grids and Top Meta diffs).
- `fill <team.json> --context need.json [--slot N]` & `replace <team.json> --context replace.json [--with-check [--top-k N]]`: Candidate retrieval for typed/role/speed/counter gaps and objective single-slot swap diffs (opt-in `--with-check` adds before/after static CHECK `slot_duty` comparison sharing one damage cache).
- `speed-ladder <species> --game-format single|double [--set JSON] [--conditions JSON] [--opponent-ranges]`: Compare a Pokémon's speed against the full current-rule metagame distribution.
- `counters <species|variant-id> --game-format single|double [--top-n 30]`: Reverse C2/C1/C0 check lookup from the current opponent cache.
- `ko-scan <species|variant-id> --game-format single|double [--top-n 30] [--direction both|attacking|defending]`: Cached OHKO/2HKO scan with explicit mechanical qualifications (Sash, Disguise, multi-hit).
- `type-matchup` & `rules-facts`: Deterministic type-effectiveness lookup (with ability modifiers) and current reviewed registration rules.
- `session <spec.json>` (or `--spec '<JSON array>'`): Batch multiple operators in one warm process with inline JSON inputs and backward `{"$ref": "/0/result/..."}` pointers.

## Key Conventions

- **Canonical JSON, localized prose**: Keep structured JSON inputs/outputs in dex canonical English (`hp/atk/def/spa/spd/spe`, each 0–32, sum ≤66); render user-facing prose in the user's language (`--lang zh|ja|en` for Markdown CLI output).
- **Exact battle forms**: A base species holding its own Mega Stone projects to that Mega battle form (`Mega Charizard X` vs `Mega Charizard Y` vs ordinary `Charizard` remain distinct).
- **Save new builds**: Save newly recommended singles teams to `team_single/` and doubles teams to `team_double/` with short, readable filenames when requested or appropriate in workspace workflows.
- **References (consult on demand only when an operator rejects a field or exact contract detail is needed)**: `references/schema.md` (durable data & operator contracts), `references/examples.md` (minimal CLI & `session` JSON shapes), `references/team-codes.md` (public rental code lookup).
