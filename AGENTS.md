# Quark Drive Skills for Pokémon Champions

Project-level instructions for AI assistants working with the four Quark Drive skills. Keep the
shared runtime package `quark_core/` in the same parent directory as the four skill folders, and
update all five directories together. If an import fails, check that directory layout before editing
any script. Read the relevant skill's `SKILL.md` when you need full command schemas or examples.
Skill script paths below are relative to the parent skills directory; local workspace commands run
from the extracted `Quark_Drive_Web` bundle folder (or `frontend/` in a source checkout).

## Language, names, and current rules

Reply in the user's language unless asked otherwise. Pass `--lang zh|ja|en` only when requesting
human-readable Markdown; keep canonical English names, stat keys (`hp/atk/def/spa/spd/spe`), and
JSON fields for tool calls. Resolve every Pokémon, form, move, item, ability, and nature through
`pokemon-champions-dex` instead of translating names from memory. On first mention, write
`中文名 (English)` in Chinese or `日本語名 (English)` in Japanese. Explain SP as Pokémon Champions
Stat Points (0–32 per stat, up to 66 total per Pokémon), not main-series EVs.

Read the active environment from tool output or `current` in
`pokemon-champions-meta/data/current.json`, and state the format, season, regulation, and snapshot
date whenever freshness matters. Keep Singles and Doubles separate, and label historical regulations
clearly rather than mixing them into current evidence. Usage data and KO records can carry different
snapshot dates, and a KO rank never establishes a win rate or a single-hit KO probability. Search
external sources only when bundled skills lack a fact or show a clear discrepancy, and label outside
sources separately.

## Choose the right skill

| User's request | Start with | Check before answering |
|---|---|---|
| Forms, stats, types, abilities, items, learnsets, or names | `pokemon-champions-dex` | Verify the exact battle form (such as Mega X/Y/Z) and Champions learnset, which can differ from main-series games. |
| Usage rankings, common sets, partners, trends, KO lists, or Top Meta | `pokemon-champions-meta` | Keep Singles and Doubles separate. Use `topmeta --scope high` for high-ladder or tournament questions, and `ko-insights` for bidirectional KO exposure. |
| Damage rolls, KO odds, survival lines, Speed order, or set inference | `ncp-damage-calculator` | Supply actual sets, stat stages, and field states (`ncp-infer-case.py` handles multi-hit opponent set inference). Verify Champions legality separately. |
| Build, complete, review, revise, tune SP, or pick a lineup | `pokemon-champions-team` | Follow the three-step team workflow below and delegate individual dex, usage, or single-pair math checks to the sibling skills. |

Answer standalone lookups and single calculations directly from the matching skill. Enter the full
team workflow for team building, revision, diagnosis, or explicit requests such as “建队流程”,
“team building flow”, or “チーム構築フロー”.

## Build or review a team

1. **Confirm constraints and normalize inputs.** Check the battle format (`single` or `double`),
   locked core, exclusions, and goals, asking only about missing details that change the answer.
   Convert Showdown text, JSON, prose, local files, or official two-screenshot team summaries
   (`team.py import image-ocr <ability-img> <stats-img> --format single|double`) into canonical
   `team-json`, and record user constraints in `build-context` (set `owned_only: true` when limited
   to the user's roster).
2. **Ground sets in observed teams.** Check current usage or `topmeta`, then query `frame`,
   `repset`, `landscape`, or `observed` so items, abilities, moves, and SP spreads come from real
   co-occurring builds rather than stitched marginal usage rates. Label inferred details clearly and
   disclose whenever a recommendation reuses a stored team directly.
3. **Verify deterministically and explain trade-offs.** Evaluate one or two build candidates with
   `review` or `slate-evaluate`, or test edits against the original team with `try` or `replace`.
   Fix any `invalid` legality issue immediately, keep `unknown` visible when evidence is missing,
   and cap optional revisions at one targeted pass.

Present verified sets, supporting evidence, and key trade-offs without inventing a composite team
score or win rate. For bring-three (Singles) or bring-four (Doubles) plans, run `select --with-check`
with any required members or must-cover targets, explain each slot's coverage duty (`slot_duty`) and
remaining gaps, and state which opponents and field conditions were tested. Static KO and CHECK
results do not model full multi-turn play. For a printable pre-match handout, run
`inspect bring-sheet` (pass `--team <team.json>` if the input artifact omits full sets) and keep
player notes and assistant commentary separate from calculated facts.

## CLI flags and batching

Keep each CLI's flag convention distinct:

- `pokemon-champions-dex/scripts/champdex.py`: `--format json|md` (`--lang zh|ja|en` for `md`).
- `pokemon-champions-meta/scripts/meta_query.py`: `--format single|double` and `--output json|md`.
- `pokemon-champions-team/scripts/team.py`: grouped commands (`parse`, `import`, `ground`,
  `inspect`, `sim`, `tune`, `library`) take `--format single|double` where a format is needed and
  `--output json|md` where supported (`inspect review` and `inspect rules-facts` emit JSON only).
  Operations that read a team file (`validate`, `review`, `try`, `replace`, `tune`, `select`,
  `bring-sheet`) take the battle format from `team.format`. Legacy top-level commands still accept
  `--game-format single|double` and `--format json|md`.

```bash
python pokemon-champions-team/scripts/team.py inspect rules-facts --output json
python pokemon-champions-team/scripts/team.py library field-buckets --format double --limit 3 --output json
```

- Batch related `team.py` steps in one warm process via `team.py session --spec -` with a flat JSON
  array (`[{"op": "rules-facts"}, ...]`). Pass `"view": "summary"` on `review` or `try` and extract
  only the needed decision fields instead of dumping multi-megabyte JSON to stdout.
- Test against weighted real-team pools with `sim matchup --field-pool` (`library field-buckets`) or
  explicit opponent rosters. For SP tuning, solve targeted benchmarks or run `tune <file> --frontier`
  to compare 66-SP speed, survival, and KO threshold flips. Always separate assumed opponent sets
  from the user's actual builds.

## Quark Drive Console

When asked to set up the local browser workspace, download
[Quark_Drive_Web.zip](https://github.com/pmwl0128/quark_drive_skills/releases/download/data-latest/Quark_Drive_Web.zip)
and extract it into a dedicated folder. With Python 3.10+ in that folder, run
`python -m pip install -r requirements-runtime.txt`, then launch `.\start-local.ps1` on Windows or
`chmod +x start-local.sh && ./start-local.sh` on Linux/macOS (using `python3` where needed) and
share the printed `http://127.0.0.1:<port>/` URL. Follow the README if the user requests a source
build instead.

Install the Console companion skill only when the user asks to connect an assistant, running
`python bridge/pcui install-agent --yes` from the extracted bundle folder (add `--target codex` for
Codex), or run `python bridge/pcui mcp --print-config` to print MCP client registrations. When
handling a Console session handoff, open the named session through `pcui`, respect its checkpoints,
and write verified operator artifacts back so the user can review them in the browser. Quark Drive
Web shares no local workspace or session state.
