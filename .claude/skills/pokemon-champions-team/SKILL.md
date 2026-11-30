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

## 3-Step Team-Building Workflow

1. **Clarify format & core constraints**: Confirm `single` or `double` (never mix the two metagames), current regulation (`rules-facts`), locked/preferred anchors, owned-only restrictions, or avoided species/items. If core constraints are ambiguous on an open-ended request, briefly clarify with the user first.
2. **Ground in real-team & metagame evidence**: Query `frame`, `repset`, `landscape`, `observed`, or `$pokemon-champions-meta` so sets (item + ability + moves + SP) come from real co-occurring builds rather than stitched marginal guesses or training priors.
3. **Assemble, verify, and explain trade-offs**: Construct 1–2 legal candidate teams (`team-json`, SP 0–32 per stat and ≤66 total) and verify with `review` / `slate-evaluate` (or `validate` + `diagnose` + `matchup` + `tune`). Fix any legality errors or glaring coverage holes (`try` / `fill` / `replace`), then objectively present the verified configuration(s), evidence basis, selection plans (6→3 single / 6→4 double), and matchup trade-offs.

## Operator Toolbox (`python scripts/team.py <command>`)

Run `python scripts/team.py schema` or `python scripts/team.py vocab --format json` for live CLI options and enumerated vocabularies.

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
- `matchup <team.json> [--top-k N] [--opponents roster.json --conditions field.json] [--as-checks] [--view full|summary]`: Live member × meta Top-K speed/damage battery and C2/C1/C0 check-coverage holes.
- `select <team.json> [--context ctx.json] [--with-check [--top-k N]]`: Enumerate 6→3 (single) / 6→4 (double) lineups, active Mega routes, and optional per-lineup check coverage.
- `tune <team.json> --context benchmarks.json` (or `<cell-spec.json> --from-cell`, or `<frontier-spec.json|team.json> --frontier [--top-k N] [--opponents roster.json] [--conditions field.json]`): Compute legal SP cliff cards for `survive` / `outspeed` (incl. Trick Room under-speed) / `ohko` / `2hko` benchmarks across nature/item lanes, or run a 66-SP speed-conditioned decomposable Pareto frontier scan with verifiable before/after flip ledgers.
- `threshold <threshold.json>`: Solve minimum legal SP (with optional secondary stat maximization and item comparison) against cached common builds.
- `scenario <scenario.json>`: Run one exact encounter against cached common builds with stated set/field overrides.

### Metagame Reference & Real-Team Library
- `frame --game-format single|double [--context ctx.json] [--species A B] [--draw N --seed INT]`: Extract data-grounded structural skeletons and real `(item, ability)` core sets to build upon.
- `repset <species> --game-format single|double [--season M-x] [--max-clusters N]`: Real-team `(item, ability)` archetypes, co-occurring moves, and observed SP shapes.
- `landscape --game-format single|double [--context ctx.json] [--species A B] [--aspects offense defense] [--scope high]`: Structural distributions (speed control, Mega slot counts, role norms, co-occurring cores) across the real-team library.
- `observed --game-format single|double [--context ctx.json] [--species A B] [--order overlap|tier|recent|diversity] [--limit N]`: Retrieve observed real teams matching constraints as AI-facing evidence (decompose patterns; do not silently copy whole teams verbatim).
- `search --game-format single|double [--query JSON | --where JSON | --species ...] [--collapse]` & `show <team-id>`: Exact boolean/slot search and single-team inspection over the real-team library (`oppmatrix` and `topmeta` also available for cached build×build grids and Top Meta diffs).
- `fill <team.json> --context need.json [--slot N]` & `replace <team.json> --context replace.json`: Candidate retrieval for typed/role/speed/counter gaps and objective single-slot swap diffs.
- `speed-ladder <species> --game-format single|double [--set JSON] [--conditions JSON] [--opponent-ranges]`: Compare a Pokémon's speed against the full current-rule metagame distribution.
- `counters <species|variant-id> --game-format single|double [--top-n 30]`: Reverse C2/C1/C0 check lookup from the current opponent cache.
- `ko-scan <species|variant-id> --game-format single|double [--top-n 30] [--direction both|attacking|defending]`: Cached OHKO/2HKO scan with explicit mechanical qualifications (Sash, Disguise, multi-hit).
- `type-matchup` & `rules-facts`: Deterministic type-effectiveness lookup (with ability modifiers) and current reviewed registration rules.
- `session <spec.json>` (or `--spec '<JSON array>'`): Batch multiple operators in one warm process with inline JSON inputs and backward `{"$ref": "/0/result/..."}` pointers.

## Key Conventions

- **Canonical JSON, localized prose**: Keep structured JSON inputs/outputs in dex canonical English (`hp/atk/def/spa/spd/spe`, each 0–32, sum ≤66); render user-facing prose in the user's language (`--lang zh|ja|en` for Markdown CLI output).
- **Exact battle forms**: A base species holding its own Mega Stone projects to that Mega battle form (`Mega Charizard X` vs `Mega Charizard Y` vs ordinary `Charizard` remain distinct).
- **Save new builds**: Save newly recommended singles teams to `team_single/` and doubles teams to `team_double/` with short, readable filenames when requested or appropriate in workspace workflows.
- **References**: `references/schema.md` (durable data & operator contracts), `references/examples.md` (minimal CLI & `session` JSON shapes), `references/team-codes.md` (public rental code lookup).
