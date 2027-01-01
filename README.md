<h1 align="center">Quark Drive Skills</h1>

<p align="center">
  <img alt="skills" src="https://img.shields.io/badge/skills-4-blue"/>
  <img alt="modes" src="https://img.shields.io/badge/single%20%26%20double-supported-success"/>
  <img alt="query" src="https://img.shields.io/badge/query-offline--first-success"/>
  <img alt="languages" src="https://img.shields.io/badge/names-zh%20%7C%20en%20%7C%20ja-orange"/>
  <img alt="agents" src="https://img.shields.io/badge/Claude%20Code%20%7C%20Codex-Agent%20Skills-blueviolet"/>
  <img alt="license" src="https://img.shields.io/badge/license-MIT-green"/>
</p>

<p align="center">
  <b>Metagame snapshot</b> · M-9 / M-D · updated <b>2027-01-01</b>
</p>

<p align="center">
  <b>English</b> | <a href="README_zh.md">中文</a> | <a href="README_ja.md">日本語</a>
</p>

<p align="center">
  <a href="https://champion.mpan.top">Try Quark Drive Web</a> · <a href="https://github.com/pmwl0128/quark_drive_skills/releases/tag/data-latest">Downloads</a>
</p>

---

Quark Drive Skills is a toolkit for Pokémon Champions team building and match preparation. Hand your team to an AI assistant to check legality, inspect item/ability/move combinations seen on real teams, compare swaps or 66-SP spreads, and prepare bring-three or bring-four plans. It covers Singles and Doubles separately and resolves names in English, Chinese, and Japanese.

| What you want to do | Where to start |
|---|---|
| Browse rankings and the dex, run damage/Speed calcs, or narrow down an opponent's set | Open [Quark Drive Web](https://champion.mpan.top). Lookups and in-browser calculations need no account. |
| Work on local team files and iterate on revisions with your AI assistant | Install the four skills and `quark_core/` in Claude Code, Codex, or another assistant that runs local Python. |
| Keep a local team library, review calculations, and collaborate with an assistant in a browser | Download [Quark Drive Console](https://github.com/pmwl0128/quark_drive_skills/releases/tag/data-latest). The prebuilt bundle includes the skills and works standalone for browsing and calculations. |

## Install the skills

Requires **Python 3.10+**. If your assistant has terminal access, paste this prompt to let it handle setup:

> Install the four skills and their sibling package `quark_core/` from `.agents/skills/` in https://github.com/pmwl0128/quark_drive_skills into your skills directory. Install `quickjs-ng>=0.15` in the Python environment used by the skills, then verify the calculator schema, current regulation, and Doubles top five.

**Keep all four skills and `quark_core/` at the same version in the same parent directory** whenever installing or upgrading. `quark_core/` is a shared runtime library rather than a fifth skill and intentionally has no `SKILL.md`, so your assistant should discover four skills.

- **Claude Code**: Run the plugin commands below (which include `quark_core/` automatically), or copy all five folders from `.agents/skills/` into `~/.claude/skills/`. The repository's `.claude/skills/` directory mirrors the same tree. If you installed the legacy `pokemon-champions@pmwl` plugin earlier, remove it first with `/plugin uninstall pokemon-champions@pmwl`; update later with `/plugin marketplace update`.
- **Codex**: Copy all five folders from `.agents/skills/` into `~/.agents/skills/`.
- **WorkBuddy and other compatible agents**: Follow the [WorkBuddy upload guide](https://www.codebuddy.cn/docs/workbuddy/From-Beginner-to-Expert-Guide/Function-Description/Skills-Market), or install via the [Skills CLI](https://github.com/vercel-labs/skills) with `npx skills add pmwl0128/quark_drive_skills` (add `-g` for global install). Because single-skill uploaders and `npx skills` copy only folders containing `SKILL.md`, copy `quark_core/` from the same revision into the parent skills directory afterward.

**Claude Code plugin commands**

```text
/plugin marketplace add pmwl0128/quark_drive_skills
/plugin install quark-drive-skills@quark-drive
```

**Install the calculator runtime and verify setup**

`quickjs-ng` runs the bundled NCP calculator in-process and is required for opponent set inference; if it is absent, basic damage and Speed calculations fall back to Node.js. Run these commands from the parent directory containing all five folders to install the runtime and verify the current rules and Doubles rankings:

```bash
python -m pip install "quickjs-ng>=0.15"
python ncp-damage-calculator/scripts/ncp-calc-api.py schema
python pokemon-champions-team/scripts/team.py inspect rules-facts --output json
python pokemon-champions-meta/scripts/meta_query.py ranking --format double --limit 5 --output json
```

## Start with your team

Start a fresh assistant session and paste a Showdown export or JSON, attach the two official in-game team summary screenshots (Ability/Moves and Stats tabs), or point to a local file. For example, save a team to `team.txt` and work through it step by step:

> 1. Check whether my Doubles team in `team.txt` is legal under the current rules, compare its sets against current usage and Top Meta builds, and flag the two hardest matchups.
> 2. Keep all six members and scan or compare two SP spreads. Which Speed tiers do I cross, and which attacks do I stop surviving?
> 3. Build a six-pick-four bring sheet against the opposing roster I sent. Group the viable lineups, show who handles each threat, and note any remaining blind spots.

When building from scratch, state the battle format, locked core members, and any exclusions; if you want to restrict candidates to Pokémon you already own, attach your roster file and say so. For ongoing projects, drop [AGENTS.md](AGENTS.md) into your workspace folder (and [CLAUDE.md](CLAUDE.md) beside it for Claude Code). If an assistant ever improvises without running checks, ask it to follow the full workflow in `pokemon-champions-team/SKILL.md`.

| Skill | Questions it answers directly |
|---|---|
| [pokemon-champions-dex](.agents/skills/pokemon-champions-dex/SKILL.md) | Base stats, types, abilities, items, Mega Stones, Champions learnsets, trilingual name lookup, and multi-condition reverse search. |
| [pokemon-champions-meta](.agents/skills/pokemon-champions-meta/SKILL.md) | Singles and Doubles usage rankings, common sets and partners, snapshot trends, bidirectional KO exposure, and high-ladder / tournament Top Meta (`topmeta --scope high`). |
| [ncp-damage-calculator](.agents/skills/ncp-damage-calculator/SKILL.md) | Exact damage rolls, OHKO/2HKO chances, survival lines, Speed order (including Tailwind and Trick Room), and opponent set inference from observed damage. |
| [pokemon-champions-team](.agents/skills/pokemon-champions-team/SKILL.md) | Team building and swaps, legality and structural checks, weighted field-pool matchups, slot coverage duties, 66-SP frontier tuning, lineup filtering, and printable bring sheets. |

### How to read the results

- **Champions legality**: `valid` passes the available checks, `invalid` pinpoints a rule or learnset violation, and `unknown` flags missing information. Champions Stat Points allow 0–32 per stat and up to 66 total per Pokémon, and learnsets or mechanics can differ from main-series titles.
- **Matchups and duties**: Test against top usage, frequency-weighted real-team pools (`field-buckets`), or explicit opponent sets. Review both sides' builds, field states, and move order: KO and static CHECK tiers (plus minimal `slot_duty` witnesses) summarize single-interaction coverage rather than multi-turn setup, recovery, or switching sequences.
- **SP tuning, selection, and bring sheets**: Compare concrete Speed, survival, and KO threshold flips across 66-SP spreads, filter 6→3 (Singles) or 6→4 (Doubles) lineups by required members or threats to cover, and export a watermarked bring sheet for battle testing.

## Web and local workspace

| Capability | Quark Drive Web | Quark Drive Console |
|---|---|---|
| Rankings, Top Meta, dex, damage/Speed, set inference, matchups, and printable bring sheets | Available online | Available locally |
| Two-screenshot in-game team import | Available online | Available locally |
| Teams, Pokémon Box, and saved calculation records | Stored in current browser | Stored in local workspace folder |
| 66-SP frontier scan and exact benchmark tuning | Subject to enabled features and quotas | Computed locally without quotas |
| AI Q&A, guided builder, and team diagnosis | Hosted service and quotas | Driven by your own local assistant |
| Multi-turn session handoffs, clarifying questions, and revision approvals | Not available | Built into the Sessions workspace |

### Run the local bundle

Download [Quark_Drive_Web.zip](https://github.com/pmwl0128/quark_drive_skills/releases/download/data-latest/Quark_Drive_Web.zip), extract it, and open a terminal inside the extracted folder. The prebuilt bundle requires Python 3.10+ and needs no Node.js.

Windows PowerShell:

```powershell
python -m pip install -r requirements-runtime.txt
.\start-local.ps1
```

Linux / macOS:

```bash
python3 -m pip install -r requirements-runtime.txt
chmod +x start-local.sh
./start-local.sh
```

Open the `http://127.0.0.1:<port>/` URL printed by the launcher. To change the port, set `PCUI_LOCAL_PORT` in `~/.pokemon-champions/config.env` (legacy `pc.env` is also read).

To connect an assistant to local sessions, follow the setup card on the Console home page and run `python bridge/pcui install-agent` (add `--target codex` for Codex). Paste a session's handoff prompt into your assistant, then answer follow-up questions, approve candidate changes, and inspect verified results on that session page. For MCP clients, `python bridge/pcui mcp --print-config` prints ready-to-use registrations for Claude Code and Codex.

<details>
<summary>Build from source</summary>

Requires Python 3.10+ and Node.js 22 (matching release verification):

```powershell
git clone https://github.com/pmwl0128/quark_drive_skills.git
Set-Location .\quark_drive_skills
python -m pip install -r frontend/requirements-ui.txt
.\frontend\build-ui.ps1
.\frontend\start-ui.ps1
```

On Linux or macOS, mark `frontend/build-ui.sh` and `frontend/start-ui.sh` executable and run them. The build script installs npm dependencies, generates the static data projection, and builds the UI. Keep the bridge, skills, projection, and UI on the same revision.

</details>

### Storage, privacy, and updates

The local server binds to `127.0.0.1` by default and needs no model API key for browsing or calculations. Your workspace lives in `~/.pokemon-champions/workspace` for the prebuilt bundle or `storage/` under the launch directory for a source checkout, and can be relocated from the Storage page. Stop the local server and copy the workspace folder to back it up.

Hosted AI features on Quark Drive Web send the submitted prompt and team context to the online service. When running tools locally, your assistant's own network traffic still follows your chosen model provider and client settings.

To update the prebuilt bundle, extract the new archive into a fresh directory (move your workspace out first if you previously placed it inside the old bundle folder). For a source checkout, pull the latest commit and rerun the build and start scripts rather than copying individual generated folders across versions.

## Data and downloads

The badge bar at the top shows the shipped metagame season, regulation, and snapshot date. Routine queries run offline against bundled data with Singles and Doubles kept separate: shipped usage rankings and opponent caches cover the active season/regulation (earlier metagame snapshots remain archived in past GitHub Releases), while the real-team library retains regulation partitions with strict rule isolation. Usage and KO tables can carry different capture timestamps—including retained same-season Singles KO snapshots—and numbers in KO lists represent ranks rather than win rates or KO percentages.

The rolling [data-latest release](https://github.com/pmwl0128/quark_drive_skills/releases/tag/data-latest) updates `Quark_Drive_Web.zip` on every full release. Data-only refreshes update repository skill files without rebuilding the zip bundle, so check the data timestamp shown in the UI settings panel.

### Sources and acknowledgments

| Category | Sources |
|---|---|
| Metagame | [Silph Scope](https://silph-scope.com/) for usage, common sets and KO records in Singles and Doubles. Fallbacks include [ChampionsBattleData](https://championsbattledata.com/), [PokeChamp DB](https://pokechamdb.com/), [GameWith](https://gamewith.jp/) and [MetaRoll](https://metaroll.app/ladder) for Doubles KO records. |
| Dex and names | [Serebii](https://www.serebii.net/), [52Poke](https://wiki.52poke.com/), [PokéAPI](https://pokeapi.co/) |
| Calculation engine | Bundled [NCP VGC Damage Calculator](https://github.com/nerd-of-now/NCP-VGC-Damage-Calculator) core, cross-checked against [smogon/damage-calc](https://github.com/smogon/damage-calc) |
| Singles teams | [Yakkun](https://yakkun.com/), [OP.GG](https://op.gg/), [GameWith](https://gamewith.jp/), [Game8](https://game8.jp/), [POCH](https://poch.ms/en) |
| Doubles teams | [Limitless](https://play.limitlesstcg.com/), [Nimbasa City Post](https://www.nimbasacitypost.com/), [VGCPastes / Pokepaste](https://pokepast.es/) |
| Singles & Doubles articles | [PokeSol](https://pokesol.app/) |

Thanks to the authors, tournament organizers, and community contributors who maintain these resources. Releases ship sanitized query tables and derived caches only, never raw scrape archives.

## License

Released under the [MIT License](LICENSE). See the [upstream NCP license](.agents/skills/ncp-damage-calculator/references/upstream-LICENSE) and [NOTICE](NOTICE) for third-party attributions.

Pokémon and character names are trademarks of Nintendo / Creatures Inc. / GAME FREAK inc. This is an unofficial fan project and is not affiliated with or endorsed by those companies.
