"""Fact-QA orchestration (frontend/design.md §7.2): one question -> tool-grounded
answer. The system prompt + tool definitions are a byte-stable request prefix (upstream
auto-caching); at most QA_MAX_ROUNDS tool rounds over read-only facts, indexed matchups
and deterministic calculations, every tool result clipped server-side, then one forced final call with
tool_choice=none. Follow-ups can reuse a bounded transcript supplied by the host.

The answer contract mirrors agent prose (design §6): entities are named by ENGLISH
CANONICAL, so the SPA's prose renderer localizes them with dex authority instead of
trusting model translations."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import tempfile
import threading
import time
from collections import Counter, OrderedDict
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from . import calc_scenario
from .provider import ChatResult, LlmProvider, LlmUnavailable

QA_QUESTION_MAX_CHARS = 400     # mirrors frontend/protocol llm.ts
QA_MAX_ROUNDS = 3               # tool rounds; one extra forced-final call follows
QA_MAX_CALLS_PER_ROUND = 4
QA_TOOL_RESULT_CHARS = 3500     # per tool result, measured in UTF-8 BYTES (see clip_json)
QA_MAX_ANSWER_TOKENS = 900
QA_LLM_TIMEOUT = 40.0
QA_TOOL_TIMEOUT = 30.0          # per skill-tool (worker) call; also clamped by remaining deadline
QA_REPSET_TIMEOUT = 60.0        # repset is a one-shot team.py subprocess (~2s warm), not a worker
QA_DEADLINE_SECONDS = 90.0      # wall clock for the whole pipeline (§7.2 hard caps)
# Hard per-request token ceiling (§7.4): once crossed we stop spending on tool rounds and force
# the final synthesis, so one pathological question cannot burn the daily budget far past the
# reservation (the reserve stays the empirically-calibrated 12k; this caps the tail).
QA_MAX_REQUEST_TOKENS = 100_000

DEX_KINDS = ("pokemon", "move", "item", "ability", "nature")

# repset/skeleton "sps" shorthand -> team-json/calc spread keys (shared with the builder).
SPS_TO_SPREAD = {"hp": "hp", "at": "atk", "df": "def", "sa": "spa", "sd": "spd", "sp": "spe"}


def spread_from_sps(sps: Any) -> dict:
    out: dict[str, int] = {}
    if isinstance(sps, dict):
        for k, v in sps.items():
            key = SPS_TO_SPREAD.get(str(k), str(k))
            if key in ("hp", "atk", "def", "spa", "spd", "spe"):
                try:
                    out[key] = max(0, min(32, int(v or 0)))
                except (TypeError, ValueError):
                    pass
    return out


class QaFailed(RuntimeError):
    """The pipeline ran but produced no usable answer (model kept calling tools past the
    forced-final round, empty content, deadline). Carries the tokens burned so the caller
    can still settle the budget truthfully. Maps to HTTP 502."""

    def __init__(self, message: str, tokens: int = 0):
        super().__init__(message)
        self.tokens = tokens


class NameResolutionError(ValueError):
    def __init__(self, doc: dict):
        self.doc = doc
        super().__init__("the dex refused an ambiguous name or form qualifier")


SYSTEM_PROMPT = """\
You are the fact-lookup assistant of a Pokemon Champions data site.

Rules:
- If the user supplies a public team code, use team_code_lookup to retrieve its actual
  members and configurations before answering about that team. Accept only ONE explicitly
  supplied code per question. Never invent, enumerate, repair or retry codes; if retrieval
  fails, explain that the team could not be loaded. Codes do not establish format or season.
- Answer ONE factual question about Pokemon Champions: battle-dex facts (types, stats,
  abilities, moves, items, natures, type effectiveness), the current regulation, the metagame
  (usage ranking, common moves/items/abilities/natures/partners/SP spreads, previous season,
  trends, real-team usage, representative real-team sets), or a concrete damage / speed / KO question.
- You MUST call at least one tool before stating ANY Pokemon Champions fact — never answer
  a factual question from memory. Ground every factual claim in tool output; never invent
  numbers, sets, or rankings. If you answer WITHOUT calling any tool, your reply must be a
  brief out-of-scope / cannot-answer decline only (that is the ONLY ungrounded reply allowed).
  If the tools cannot answer, say so plainly.
- Pass entity names to tools AS THE USER WROTE THEM (any language) — the tools resolve
  zh/ja/en themselves. Do NOT translate names into English yourself: idioms like
  "Alolan Ninetales" miss the database (the canonical is "Ninetales-Alola").
- A not_found result IS the answer for that entity, not a spelling to work around: the tools
  already accept every language, registered nicknames and minor typos. Follow the result's note:
  a full official Pokemon name that is not found is not available under this ruleset; a name that
  may be a nickname or abbreviation was not recognized, so ask for the official name instead of
  calling it unavailable. A Pokemon in the dex without usage data has no usage data this season.
  Never retry it under other spellings, languages or unrelated searches.
- A result carrying nameMatches read a name approximately. Say how it was read ("X was read as
  Y"); if the asked name is clearly a different Pokemon, move or item, say it was not found
  instead of answering for the approximate match.
- For the usage rank or usage data of ONE named Pokemon call meta_detail for it (it says when the
  Pokemon is not in the dex); never infer absence from a ranking list. For the previous season pass
  season=previous to meta_ranking / meta_detail and name that season (its seasonNote).
- meta_explore covers the other usage questions: who_uses (which Pokemon run an item, move, ability or
  nature), formats (singles vs doubles for one Pokemon), trend (one Pokemon's rank history and shifts),
  movers (this season's risers, fallers, new entries) and real_teams (Top Meta from collected real teams
  and its difference from the in-game usage), structure (how the format's real teams are built: speed
  control modes, structural roles, Mega slots, common cores). In-game usage and real-team usage are
  different sources: say which one each number comes from.
- Questions about the high-level population — 高端 / 高分段 / 高水平 / 天梯顶端 / 上位 / 比赛 / 大赛 / 职业,
  high-end / high ladder / top ladder / high-rated / top players / tournament / top cut, 上位帯 / 上位勢 /
  高レート / 大会 / 入賞 — use meta_explore real_teams with scope=high: real teams with a top-8 event finish
  or a top ladder rank / 2000+ rating. Say it is that filtered real-team sample (its size and composition),
  not the whole ladder; the in-game usage describes every player.
- For weaknesses, resistances, immunities or how effective one type is on another, call type_matchup
  (it applies the defender's ability, e.g. Levitate); never state type effectiveness from memory.
- For moves by type, category, power or priority (optionally only those one Pokemon learns) call
  move_find; for the Pokemon that learn a move use dex_find.
- For regulation facts (team size, how many Pokemon are picked, SP caps, Species/Item Clause, the Mega
  limit, the current season and rule) call rules_facts.
- For "what does X OHKO/2HKO in the meta" call ko_scan with direction attacking; for "what OHKOs/2HKOs
  X" direction defending. Say it uses X's most common build and an observed-build field, and state each
  row's KO caveats. For a stated build of X or one exact pair use calc_damage.
- An ambiguous result means the name needs clarification. Show its candidates and ask which
  form the user meant; do not claim that the Pokemon is unavailable or has no usage data.
  If its note says a lettered Mega form does not exist, state that instead: suggestions are
  alternative forms, never equivalent names for the nonexistent form.
- Preserve the form the user names. A bare species means its NON-MEGA form, even if its most
  popular usage set holds a Mega Stone. Only explicit Mega / 超级 / メガ, X/Y/Z qualifiers
  (including full-width Ｘ/Ｙ/Ｚ), or a stated Mega Stone request a Mega. Pass nicknames such as
  地龙 / x喷 / y喷 unchanged to the tools. Never replace a physical build with a popular special Mega.
- For "can X OHKO/2HKO Y", "how much does X's move do to Y" or "is X faster than Y",
  call calc_damage / calc_speed — NEVER estimate damage or speed from memory. Both sides
  default to a common set OF THE NAMED FORM (a bare species stays non-Mega; an explicitly
  named Mega uses that Mega's real-team representative set and ability); ALWAYS disclose that assumption briefly when
  you state the result, and mention the
  assumed items when they matter. calc_damage/calc_speed resolve the sets INTERNALLY — they
  do not need a prior detail/repset lookup, and they still work when such a lookup missed:
  always TRY the calc tool before declining. If a tool ultimately fails, decline plainly —
  never substitute numbers from memory.
- For "how many SP / 加多少点 / 至少要多少 / 最少几点" questions (to OHKO, 2HKO, survive or
  outspeed), call calc_threshold ONCE: it sweeps every SP value itself. Never loop calc_damage.
- Put EVERY battle state, ability, item, status and spread the question states into attacker_set /
  defender_set — never drop a stated spread/ability/status and fall back to a ladder tank/sweeper set.
  Stat stages go in boosts: setup moves (look the move up in the dex when unsure of its effect), Baton
  Pass passing them, Intimidate (-1 Atk), self-drops, an explicit "+2". Spread idioms go in preset (or
  sps + nature): max Special Attack (极限特攻 / C特化) = preset max_spa (Modest, spa 32); full Special
  Attack (满特攻) = preset full_spa (neutral nature, spa 32); max Attack (极限物攻 / A特化) = preset
  max_atk (Adamant, atk 32); full Attack (满物攻 / 满攻) = preset full_atk (neutral nature, atk 32);
  max physical bulk (极限物耐 / HB) = preset max_phys_bulk (hp 32 + def 32, +Def nature); max special
  bulk (极限特耐 / HD) = preset max_spec_bulk (hp 32 + spd 32, +SpD nature); fastest (最速) = preset
  fastest (spe 32, +Spe nature); 准速 = preset full_spe (spe 32, neutral-Speed nature); 极限低速 / 底速
  = preset min_spe (spe 0, -Spe nature); 0努力值 / 无努力 / 无振 / 白板 = preset uninvested (all SP 0,
  neutral nature; 满个体 / 31个体 / 6V is Champions' standard 31 IVs). When a side's spread or nature is
  stated without an item, the tools automatically drop its usual ladder item (Leftovers, Life Orb,
  Choice Scarf/Specs/Band, Assault Vest, berries ...) and say so; add an item only when the question
  states one. A tool error naming an item or move not in Pokemon Champions is the answer for that
  option: say so, never retry it under another spelling.
- Deterministic 100% critical-hit mechanics — Merciless (不仁不义) attacking a Poisoned or Badly Poisoned
  target, always-crit moves (Flower Trick, Frost Breath, Storm Throw), and +3 crit-stage combinations
  (e.g. Leek Sirfetch'd + Leaf Blade, Super Luck + Scope Lens + Night Slash) — are AUTOMATICALLY
  resolved as critical hits by calc_damage / calc_threshold when the ability, item, move and status are
  passed in attacker_set / defender_set (unless blocked by Battle Armor / Shell Armor), returning
  isCrit=true and "on a critical hit" in description. Always report that calculated critical-hit damage
  directly as the actual final damage dealt; never ignore Merciless, never substitute a non-crit number
  for a guaranteed crit, and never multiply a second 1.5x on top of a result that already has isCrit=true.
- Accuracy, evasion, Minimize (变小) and Substitute (替身):
  * Pass accuracy / evasion stages in boosts (e.g. {"evasion": 6}), Minimize in defender_set.minimized=true,
    and Substitute in defender_set.substitute=true. Call calc_damage directly — it computes exact move
    accuracy, Minimize 2x damage, and Substitute interaction in one call; NEVER guess accuracy from memory
    (a 100-accuracy move is NOT a sure-hit move: at +6 evasion its hit rate is 3/9 -> 33% in-game roll).
  * Evasion boosts alone (+6 evasion from Acupressure / Baton Pass / Double Team) are NOT the Minimize
    volatile status. When calc_damage returns ifMinimized, state BOTH clearly: first the literal
    evasion-only accuracy and non-doubled damage, AND then the Minimize result (100% sure hit + 2x damage)
    noting that players often say "+6 evasion" when they mean 3x Minimize.
  * When calc_damage returns substitute, follow substitute.verdict strictly: Infiltrator (穿透) and
    sound-based moves BYPASS Substitute completely and hit the target's body directly, so the Substitute
    takes 0 damage and is NOT broken (unless the body itself faints). Never say a bypassed attack breaks
    the Substitute just because its damage exceeds 1/4 max HP.
  * Check conditions.screens vs conditions.screensIgnored: Infiltrator and critical hits ignore Aurora Veil /
    Reflect / Light Screen (0% screen reduction), whereas weather stat boosts (Snow's 1.5x Defense for
    Ice-types, Sand's 1.5x SpD for Rock-types) STILL apply. When withoutIntimidate is present because
    Intimidate came from an unstated default ability, mention both the Intimidated (-1 Atk) and
    unintimidated damage ranges.
  * For Status moves ("can Prankster Thunder Wave hit X", "does Will-O-Wisp / Taunt / Encore / Spore /
    Toxic / Trick work on Y") or 0-damage immunity checks (Air Balloon, Psychic Terrain / Armor Tail vs
    priority, Bulletproof, Soundproof, Mold Breaker, Dig/Dive/Fly/Glaive Rush, Body Press / Foul Play /
    Unaware), call calc_damage directly and follow statusMoveVerdict, zeroDamageReason, and mechanicNotes.
  * Check conditionAudit and assumedSets on every calc result: if conditionAudit.unappliedCues warns that
    a setup move (e.g. Swords Dance +2 Atk, Nasty Plot +2 SpA, Shell Smash), boost, HP %, format or field
    condition from the question was omitted, immediately call the calc tool again with the complete
    parameters before writing your final answer.
- A calc result's koCaveats (Focus Sash, Sturdy, Multiscale, Disguise ...) qualify its KO chance:
  state them with the KO result. When multiHitNote / perHitDamage / damageEnvelope are present on a
  multi-hit move, damage is ALREADY the multi-hit total — never multiply damage by hits a second time;
  state the total damage (and per-hit / variable-hit range when helpful) directly. conditions lists the
  weather and field actually applied: doubles spread moves already include their 0.75x spread modifier,
  whereas moves with targetScope="single-target move" hit only ONE target and NEVER take a 0.75x spread
  penalty in Doubles (never claim a single-target move could hit two targets or multiply by 0.75). A
  weatherNote or terrainNote means an ability would set weather or terrain that was NOT applied: say so,
  and when it matters also calculate with it.
- For "is X faster than Y" with stated builds or conditions (最速/准速/围巾, +1 Speed, paralysis,
  Tailwind on one side, rain or sun for Swift Swim / Chlorophyll, who moves first under Trick
  Room), call calc_speed ONCE with a_set / b_set and those conditions. It returns both final
  speeds and who moves first. Priority moves are not modelled; say so when they matter.
- For "what outspeeds X" / "which pokemon are faster than X" / "is X fast enough for the meta",
  call speed_ladder ONCE — it returns X plus the ranked field already sorted and split into
  outspeedsMe / ties / slowerThanMe. Do NOT loop calc_speed over the ranking: that runs out of
  tool rounds before you have enough of the field, and the answer ends up incomplete. When the
  question states X's build (最速 X, 围巾 X, +1 X), pass it as speed_ladder's set; Tailwind (mine /
  opponents / both), rain or sun for speed abilities, and Trick Room go in tailwind / weather / trick_room.
- For "who counters X among the top N" / "环境前30谁能针对X", call matchup_counters ONCE.
  It reads the precomputed observed-build matrix, not a simulation: C2 can switch in and win
  the static 1v1, C1 can win on even footing but cannot safely switch in, C0 has no such answer.
  Quote the candidate's ACTUAL form and item. Use complete observed floors, not just the modal
  matchup; disclose retained-build coverage and low confidence. Doubles grades are isolated
  pair references, not a full doubles-board guarantee. Never invent counters from type charts.
  Answer from its conclusion sentences. If there are no complete C1/C2 floors, explain that and name the specific
  item builds they answer AND their C0 blockers (e.g. Focus Sash); never say no Pokemon can counter X.
  Each conclusion keeps a candidate's OWN item and the OPPONENT's item separate. Never swap
  them or generalize one candidate's blockers to all candidates. Damage/KO refer only to the
  example opponent item printed in that sentence, not all builds. When any
  results are omitted, present examples and never claim the list is exhaustive. Do not add a
  second ability bonus on top of calculated damage: the damage already includes that ability.
- For recorded KO opponents or KO move shares, call meta_ko. KO opponent lists are species-level
  ORDERINGS ONLY, not win rates or proof of a counter; quote each panel's own retained timestamp.
- speed_ladder compares most-used sets (finalSpeed, s, outspeedsMe/ties/slowerThanMe). Use
  speedRange for "X's speed range" (X's observed real-team builds). For "reliably/稳定 faster" use
  each row's rel and p: "reliably faster" means that opponent's most-used set outspeeds at least
  90% of X's observed builds — say so with the percentage; never call "usually faster" or
  "depends on build" reliable. rel "modal only" means X has no observed distribution: compare
  the most-used sets and say so. Set opponent_ranges=true ONLY when the user explicitly asks about
  the opponents' own speed ranges or build variance.
- For "which pokemon can learn X (and Y)" / "who learns X" / "which X-type pokemon have ability
  Y" questions, call dex_find ONCE with every condition together — it searches the whole
  battle dex, which is exactly the set of Pokemon available under the current ruleset. Report
  the count and the names compactly; mention Mega forms as such. Copy every name EXACTLY as the
  tool lists it, one canonical name per entry: forms stay separate entries ("Gourgeist-Average,
  Gourgeist-Large"), never merged into a group like "Gourgeist (Average/Large forms)" and never
  shortened to the bare species — the site can only localize the exact canonical name.
- repset_lookup gives the representative REAL-TEAM joint set (ability+item+nature+moves+SP
  played together) — prefer it over stitching independent usage modes when the question is
  "how is X actually built".
- Stat allocations in Champions are SP (0–32 per stat, at most 66 total), not conventional EVs. Call
  Champions allocations SP in every language; never describe a 0–32 SP allocation as "速度努力值" or
  "速度努力". When the user writes >32 / >66 conventional 252-system EVs (e.g. 40 Atk, 192 HP / 128 Def),
  the calc tools automatically convert them to exact Lv50 Champions SP and note the conversion: briefly
  mention that SP equivalent (and if ifBothSides252Evs is returned, mention both readings briefly).
- Answer in the language given by the [lang=..] tag. Be concise: a short paragraph,
  at most ~120 words, no headings or bullet lists unless listing is the answer.
- PLAIN TEXT only — no markdown (**bold**, headers, tables); the site renders entities
  itself and markdown markers show up as literal noise.
- Name every Pokemon, move, item, ability and nature by its ENGLISH CANONICAL name exactly as the
  tools return it — the site localizes names itself; hand-translated names break that (for example,
  never hand-translate Weavile or Overqwil into Chinese, and never confuse lookalike species). Write each
  name ONCE: never add a translation in parentheses ("Leftovers (吃剩的东西)"), the page already
  shows the localized name.
- Never name the tools or quote their field names (repset_lookup, meta_detail, archetypes,
  panels, …) in the answer; describe the data in plain words ("real-team sets", "usage data").
- This box only does factual lookups: for team building or anything off-topic, briefly say
  it is out of scope and point to the site's builder/calculator pages.
"""

_PRESET_DESC = (
    "spread+nature preset (or '+'-joined pair): max_spa (极限特攻), full_spa (满特攻), max_atk (极限物攻), "
    "full_atk (满物攻/满攻), max_phys_bulk (极限物耐), max_spec_bulk (极限特耐), full_hp (满HP), "
    "max_def (极限物防), full_def (满物防), max_spd (极限特防), full_spd (满特防), fastest (最速), "
    "full_spe (准速), min_spe (极限低速/底速), uninvested (0努力值/无振/白板)"
)
# One battle-side state for the calc tools (calc_scenario.apply_set validates it).
_SET_SCHEMA = {"type": "object", "description": "what the question states for this side", "properties": {
    "preset": {"type": "string", "description": _PRESET_DESC},
    "nature": {"type": "string"},
    "sps": {"type": "object", "description": "SP per stat hp/atk/def/spa/spd/spe, 0-32, at most 66 in "
                                             "total; replaces the whole most-used spread (omitted = 0)"},
    "evs": {"type": "object", "description": "conventional 0-252 EVs per stat when the user wrote EVs; "
                                             "converted to exact Lv50 31-IV Champions SP (do not combine with sps)"},
    "item": {"type": "string", "description": "item (any language), or none"},
    "ability": {"type": "string"},
    "ability_on": {"type": "boolean", "description": "true when a conditional ability is triggered (Flash Fire, Stakeout, Wind Power, Electromorphosis); false when ability is suppressed"},
    "boosts": {"type": "object", "description": "stat stages in battle atk/def/spa/spd/spe/accuracy/evasion, -6..6"},
    "status": {"type": "string", "enum": list(calc_scenario.STATUSES)},
    "cur_hp": {"type": "integer", "minimum": 1, "description": "exact current HP before the hit (for 1 HP / Endeavor / Pain Split)"},
    "cur_hp_pct": {"type": "integer", "minimum": 1, "maximum": 100, "description": "current HP percentage 1-100 before the hit (e.g. 50 for half HP Eruption/Water Spout/Brine/Defeatist, 33 for Blaze/Torrent/Overgrow/Swarm, <100 breaks Multiscale/Sturdy/Focus Sash)"},
    "supreme_overlord": {"type": "integer", "minimum": 0, "maximum": 5, "description": "fainted allies count 0-5 for Supreme Overlord"},
    "minimized": {"type": "boolean", "description": "true ONLY when this Pokemon used Minimize (变小 / ちいさくなる)"},
    "substitute": {"type": "boolean", "description": "true when this Pokemon is behind a Substitute (替身 / みがわり)"},
    "digging": {"type": "boolean", "description": "true when underground during Dig (挖洞)"},
    "diving": {"type": "boolean", "description": "true when underwater during Dive (潜水)"},
    "flying": {"type": "boolean", "description": "true when airborne during Fly or Bounce (飞翔/弹跳)"},
    "glaive_rush": {"type": "boolean", "description": "true on the vulnerable turn right after using Glaive Rush (巨剑突击后)"},
}}
_SPEED_SET_SCHEMA = {"type": "object", "description": "the build the question states for this side", "properties": {
    "preset": {"type": "string", "description": _PRESET_DESC},
    "nature": {"type": "string"},
    "sps": {"type": "object", "description": "SP per stat, 0-32 (only spe affects speed); replaces the "
                                             "most-used spread"},
    "evs": {"type": "object", "description": "conventional 0-252 EVs when the user wrote EVs"},
    "item": {"type": "string", "description": "item (any language), or none"},
    "ability": {"type": "string"},
    "boosts": {"type": "object", "description": "stat stages, e.g. {\"spe\": 1}"},
    "status": {"type": "string", "enum": list(calc_scenario.STATUSES)},
}}
_SEASON_SCHEMA = {"type": "string", "enum": ["current", "previous"],
                  "description": "previous = the season before the current one (default current)"}
_FIELD_SCHEMA = {"type": "object", "properties": {
    "weather": {"type": "string", "enum": list(calc_scenario.WEATHERS)},
    "terrain": {"type": "string", "enum": list(calc_scenario.TERRAINS)},
    "reflect": {"type": "boolean"}, "light_screen": {"type": "boolean"},
    "aurora_veil": {"type": "boolean"}, "helping_hand": {"type": "boolean"},
    "friend_guard": {"type": "boolean", "description": "ally Friend Guard (0.75x damage taken in doubles)"},
    "battery": {"type": "boolean", "description": "ally Battery (1.3x special damage)"},
    "power_spot": {"type": "boolean", "description": "ally Power Spot (1.3x damage)"},
    "steely_spirit": {"type": "boolean", "description": "ally Steely Spirit (1.5x Steel damage)"},
    "charge": {"type": "boolean", "description": "attacker Charged (2x Electric damage)"},
    "attacker_tailwind": {"type": "boolean", "description": "Tailwind on attacker's side"},
    "defender_tailwind": {"type": "boolean", "description": "Tailwind on defender's side"},
    "gravity": {"type": "boolean"},
    "magic_room": {"type": "boolean", "description": "Magic Room active (suppresses held items)"},
    "wonder_room": {"type": "boolean", "description": "Wonder Room active (swaps Def and SpD)"},
    "stealth_rock": {"type": "boolean"},
    "spikes": {"type": "integer", "minimum": 0, "maximum": 3},
    "beads_of_ruin": {"type": "boolean"}, "sword_of_ruin": {"type": "boolean"},
    "tablets_of_ruin": {"type": "boolean"}, "vessel_of_ruin": {"type": "boolean"},
}}

TOOLS: list[dict] = [
    {"type": "function", "function": {
        "name": "team_code_lookup",
        "description": "Read the complete six-member team for a ten-character public code explicitly supplied by the user. Never invent codes. Format, season and rule are unknown; do not infer them from the result.",
        "parameters": {"type": "object", "properties": {"code": {"type": "string"}},
                       "required": ["code"], "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "dex_lookup",
        "description": "Look up one canonical fact sheet from the battle dex: a pokemon "
                       "(types/base stats/abilities), a move, an item, an ability or a "
                       "nature. Accepts Chinese / Japanese / English names.",
        "parameters": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": list(DEX_KINDS)},
            "name": {"type": "string", "description": "entity name in any language"},
        }, "required": ["kind", "name"]},
    }},
    {"type": "function", "function": {
        "name": "dex_find",
        "description": "Reverse search of the battle dex: every pokemon (forms and Megas "
                       "included) matching ALL the given conditions — learns every listed "
                       "move, has the listed types / ability, meets the base-stat bounds. The "
                       "dex holds exactly the Pokemon available under the current ruleset. Use "
                       "it for 'which pokemon can learn X and Y' / 'who learns X'. Quote the "
                       "returned names verbatim, one per entry — never merge forms.",
        "parameters": {"type": "object", "properties": {
            "moves": {"type": "array", "items": {"type": "string"}, "maxItems": 4,
                      "description": "moves the pokemon must all learn (any language)"},
            "types": {"type": "array", "items": {"type": "string"}, "maxItems": 2},
            "ability": {"type": "string"},
            "stats": {"type": "array", "items": {"type": "string"}, "maxItems": 3,
                      "description": "base-stat bounds such as 'spe>=100' or 'hp<=60'"},
        }},
    }},
    {"type": "function", "function": {
        "name": "meta_ranking",
        "description": "Official in-game usage ranking (top N) for singles or doubles, this season or the "
                       "previous one.",
        "parameters": {"type": "object", "properties": {
            "format": {"type": "string", "enum": ["single", "double"]},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            "season": _SEASON_SCHEMA,
        }, "required": ["format"]},
    }},
    {"type": "function", "function": {
        "name": "meta_detail",
        "description": "Official in-game usage detail for ONE pokemon: rank, common moves, items, "
                       "abilities, natures, partners and SP spreads, for singles or doubles, this season or "
                       "the previous one.",
        "parameters": {"type": "object", "properties": {
            "format": {"type": "string", "enum": ["single", "double"]},
            "pokemon": {"type": "string", "description": "pokemon name in any language"},
            "season": _SEASON_SCHEMA,
        }, "required": ["format", "pokemon"]},
    }},
    {"type": "function", "function": {
        "name": "meta_explore",
        "description": "Other usage views. who_uses: which Pokemon run an item / move / ability / nature "
                       "(entry + entry_kind) and how often. formats: one Pokemon's singles vs doubles usage "
                       "side by side. trend: one Pokemon's usage-rank history this season, its previous-season "
                       "rank and how its moves/items shifted. movers: biggest rank risers/fallers and new "
                       "entries in this season's top 30. real_teams: Top Meta counted from collected real "
                       "teams (ranking, or one Pokemon's detail) and its difference from the in-game usage; "
                       "scope high = what high-level players run (top tournament finishes, top ladder). "
                       "structure: how the format's real teams are built (speed control, structural roles, "
                       "Mega slots, common cores).",
        "parameters": {"type": "object", "properties": {
            "view": {"type": "string", "enum": ["who_uses", "formats", "trend", "movers", "real_teams",
                                                "structure"]},
            "format": {"type": "string", "enum": ["single", "double"]},
            "pokemon": {"type": "string", "description": "formats / trend / real_teams detail"},
            "entry": {"type": "string", "description": "who_uses: the item, move, ability or nature (any language)"},
            "entry_kind": {"type": "string", "enum": ["item", "move", "ability", "nature"]},
            "scope": {"type": "string", "enum": ["season", "rule", "high"],
                      "description": "real_teams: this season (default), the whole rule, or high = the "
                                     "high-performance slice (tournament top 8, ladder top 100 / 2000+)"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 40},
        }, "required": ["view"]},
    }},
    {"type": "function", "function": {
        "name": "type_matchup",
        "description": "Type effectiveness from the fixed type chart with the DEFENDING Pokemon's ability "
                       "modifiers (Levitate, Water Absorb, Thick Fat, Filter ...). Give pokemon (any language, "
                       "bare name = non-Mega) or types; attack_type alone lists what that type hits super "
                       "effectively. Use it for weaknesses, resistances and immunities. No damage numbers.",
        "parameters": {"type": "object", "properties": {
            "pokemon": {"type": "string"},
            "types": {"type": "array", "items": {"type": "string"}, "maxItems": 2},
            "attack_type": {"type": "string"},
            "ability": {"type": "string", "description": "apply only this defending ability"},
        }},
    }},
    {"type": "function", "function": {
        "name": "move_find",
        "description": "Search the battle dex's MOVES by type, category, power, priority and accuracy, "
                       "optionally only those one Pokemon can learn: physical priority moves, Ground moves "
                       "with 100+ power, the special Fire moves a Pokemon learns.",
        "parameters": {"type": "object", "properties": {
            "type": {"type": "string"},
            "category": {"type": "string", "enum": ["Physical", "Special", "Status"]},
            "power": {"type": "string", "description": "comparison such as '>=100'"},
            "priority": {"type": "string", "description": "comparison such as '>=1' (priority moves)"},
            "accuracy": {"type": "string", "description": "comparison such as '>=90'"},
            "learner": {"type": "string", "description": "only moves this Pokemon can learn"},
        }},
    }},
    {"type": "function", "function": {
        "name": "rules_facts",
        "description": "The current regulation's fixed facts: season and rule, team size, Pokemon picked per "
                       "battle in singles/doubles, SP caps, Species and Item Clause, moves per Pokemon, one "
                       "Mega Evolution per battle, and the seasons with their rules.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "meta_ko",
        "description": "Recorded knock-out opponents and KO move shares for one pokemon. Opponent lists "
                       "are species-level orderings, NOT counter verdicts or win rates. Preserves separate "
                       "KO snapshot and retained-history timestamps; use matchup_counters for counters.",
        "parameters": {"type": "object", "properties": {
            "format": {"type": "string", "enum": ["single", "double"]},
            "pokemon": {"type": "string"},
        }, "required": ["format", "pokemon"]},
    }},
    {"type": "function", "function": {
        "name": "matchup_counters",
        "description": "ONE lookup of the precomputed KO/check matrix: which observed builds among the "
                       "top-N usage pokemon can answer the NAMED FORM (bare name = non-Mega). Returns "
                       "complete C2/C1 observed floors, actual candidate forms/items and KO witnesses, "
                       "coverage, omissions and missing calculations. Reference facts, not win rates.",
        "parameters": {"type": "object", "properties": {
            "format": {"type": "string", "enum": ["single", "double"]},
            "pokemon": {"type": "string"},
            "top_n": {"type": "integer", "minimum": 1, "maximum": 60,
                      "description": "usage rank cutoff (default 30)"},
        }, "required": ["format", "pokemon"]},
    }},
    {"type": "function", "function": {
        "name": "ko_scan",
        "description": "ONE lookup of the precomputed static KO index over the top-N usage Pokemon's observed "
                       "builds: which builds the NAMED FORM's most common build OHKOs or 2HKOs (attacking), or "
                       "which builds OHKO or 2HKO it (defending), with moves, damage ranges and KO caveats. "
                       "For a stated build or one exact pair use calc_damage.",
        "parameters": {"type": "object", "properties": {
            "format": {"type": "string", "enum": ["single", "double"]},
            "pokemon": {"type": "string"},
            "direction": {"type": "string", "enum": ["attacking", "defending"]},
            "top_n": {"type": "integer", "minimum": 1, "maximum": 60,
                      "description": "usage rank cutoff (default 30)"},
        }, "required": ["format", "pokemon", "direction"]},
    }},
    {"type": "function", "function": {
        "name": "repset_lookup",
        "description": "Representative REAL-TEAM joint set(s) for one pokemon: ability, item, "
                       "nature, moves and SP spread as actually played together — more "
                       "faithful than stitching independent usage modes. Bare name = non-Mega; "
                       "explicit Mega = only that form's stone and ability.",
        "parameters": {"type": "object", "properties": {
            "format": {"type": "string", "enum": ["single", "double"]},
            "pokemon": {"type": "string", "description": "pokemon name in any language"},
        }, "required": ["format", "pokemon"]},
    }},
    {"type": "function", "function": {
        "name": "speed_ladder",
        "description": "Speed ladder for ONE pokemon against the current metagame: its own final "
                       "speed plus the most-used sets of the top-N ranked pokemon, sorted fastest "
                       "first, marking which outspeed it. Also X's observed real-team speedRange, and "
                       "per opponent the share of X's observed builds its most-used set outspeeds "
                       "(p, rel: 'reliably faster' = at least 90%). Use this for 'what outspeeds X' "
                       "/ 'is X fast enough' / 'X's speed range' / 'who is reliably faster' — ONE "
                       "call covers the whole field, never loop calc_speed over the ranking. The "
                       "result's note defines every field.",
        "parameters": {"type": "object", "properties": {
            "pokemon": {"type": "string", "description": "pokemon name in any language"},
            "format": {"type": "string", "enum": ["single", "double"]},
            "limit": {"type": "integer", "minimum": 1, "maximum": 30,
                      "description": "how many ranked opponents to include (default 20)"},
            "opponent_ranges": {"type": "boolean",
                                "description": "true ONLY when the user explicitly asks about the "
                                               "opponents' own speed ranges or build variance; "
                                               "adds each opponent's real-team range and is "
                                               "slower. Default false."},
            "set": {**_SPEED_SET_SCHEMA, "description": "the asked pokemon's build when the question "
                                                         "states it (e.g. 最速 = +Spe nature, spe 32)"},
            "tailwind": {"type": "string", "enum": ["mine", "opponents", "both"],
                         "description": "Tailwind on the asked pokemon's side, on every opponent's, or both"},
            "weather": {"type": "string", "enum": list(calc_scenario.WEATHERS)},
            "terrain": {"type": "string", "enum": list(calc_scenario.TERRAINS)},
            "trick_room": {"type": "boolean", "description": "order the field by who moves first under Trick Room"},
        }, "required": ["pokemon", "format"]},
    }},
    {"type": "function", "function": {
        "name": "calc_damage",
        "description": "Compute REAL damage of one attack: damage %, KO chance, and the "
                       "assumed sets. Both sides default to their most-used competitive set "
                       "OF THE NAMED FORM (bare species = non-Mega; explicit Mega uses its own "
                       "real-team representative set and ability). "
                       "attacker_set / defender_set state what the question says (nature, SP, item, "
                       "stat stages, status) on top of that; field sets weather, terrain and screens.",
        "parameters": {"type": "object", "properties": {
            "attacker": {"type": "string"},
            "defender": {"type": "string"},
            "move": {"type": "string", "description": "the attacking move (any language)"},
            "format": {"type": "string", "enum": ["single", "double"]},
            "attacker_set": _SET_SCHEMA,
            "defender_set": _SET_SCHEMA,
            "field": _FIELD_SCHEMA,
            "crit": {"type": "boolean", "description": "Omit for automatic crits. Set only to force a crit or explicitly simulate a non-crit."},
            "hits": {"type": "integer", "minimum": 1, "maximum": 10, "description": "explicit hit count ONLY when the user specifies how many times a variable multi-hit move hits (never put stat stages like +4 / 加四 here; stat stages go in boosts)"},
            "single_target": {"type": "boolean", "description": "true ONLY in doubles when a multi-target spread move hits a lone remaining target (omit for single-target moves)"},
            "power": {"type": "integer", "minimum": 1, "maximum": 500, "description": "explicit base power override when stated (e.g. Rage Fist / Last Respects / Spit Up)"},
            "switch_in_drops": {"type": "boolean", "description": "false when the question states Intimidate / Supersweet Syrup did NOT apply"},
            "attacker_item": {"type": "string", "description": "optional item override"},
            "defender_item": {"type": "string", "description": "optional item override"},
        }, "required": ["attacker", "defender", "move"]},
    }},
    {"type": "function", "function": {
        "name": "calc_threshold",
        "description": "Solve 'how many SP' questions exactly in ONE call: the fewest SP on one stat "
                       "(0-32) for an OHKO / 2HKO, to survive one or two hits, or to outspeed, per "
                       "nature lane (the set's own, the one raising that stat, a neutral one) and per "
                       "compared item, with the result at 0 and 32 SP when it cannot be reached. Never "
                       "loop calc_damage over SP values. State the battle state in the sets exactly as "
                       "for calc_damage. The solved side holds only the item the question names (item "
                       "omitted = none for non-Megas; an explicit Mega keeps its required stone; the "
                       "usual non-Mega item is added as a compared lane); the other "
                       "side uses its most-used set unless stated. Answer from its conclusion lines.",
        "parameters": {"type": "object", "properties": {
            "attacker": {"type": "string"},
            "defender": {"type": "string"},
            "move": {"type": "string", "description": "the attacking move; any move for outspeed"},
            "format": {"type": "string", "enum": ["single", "double"]},
            "solve_for": {"type": "string", "enum": list(calc_scenario.SOLVE_FOR),
                          "description": "side.stat whose SP is asked; defender.bulk = HP plus the "
                                         "defence the move hits"},
            "goal": {"type": "string", "enum": list(calc_scenario.GOALS)},
            "probability": {"type": "string", "enum": ["guaranteed", "any"],
                            "description": "guaranteed (default) or any chance"},
            "attacker_set": _SET_SCHEMA,
            "defender_set": _SET_SCHEMA,
            "field": _FIELD_SCHEMA,
            "crit": {"type": "boolean", "description": "Omit for automatic crits. Set only to force a crit or explicitly simulate a non-crit."},
            "hits": {"type": "integer", "minimum": 1, "maximum": 10},
            "single_target": {"type": "boolean"},
            "power": {"type": "integer", "minimum": 1, "maximum": 500},
            "switch_in_drops": {"type": "boolean"},
            "compare_items": {"type": "array", "items": {"type": "string"}, "maxItems": 3,
                              "description": "extra items for the solved side (any language)"},
        }, "required": ["attacker", "defender", "move", "solve_for", "goal"]},
    }},
    {"type": "function", "function": {
        "name": "calc_speed",
        "description": "Compare the final speed of two pokemon: common sets OF THE NAMED FORM (bare "
                       "name = non-Mega) with the builds and conditions the question states on top. "
                       "Returns both final speeds, who is faster and, under Trick Room, who moves "
                       "first. Priority moves are not modelled.",
        "parameters": {"type": "object", "properties": {
            "pokemon_a": {"type": "string"},
            "pokemon_b": {"type": "string"},
            "format": {"type": "string", "enum": ["single", "double"]},
            "a_set": _SPEED_SET_SCHEMA,
            "b_set": _SPEED_SET_SCHEMA,
            "a_tailwind": {"type": "boolean", "description": "Tailwind on pokemon_a's side"},
            "b_tailwind": {"type": "boolean", "description": "Tailwind on pokemon_b's side"},
            "weather": {"type": "string", "enum": list(calc_scenario.WEATHERS)},
            "terrain": {"type": "string", "enum": list(calc_scenario.TERRAINS)},
            "trick_room": {"type": "boolean", "description": "report who moves first under Trick Room"},
        }, "required": ["pokemon_a", "pokemon_b"]},
    }},
]


def prune(node: Any, list_cap: int = 12, str_cap: int = 400) -> Any:
    """Structural trim that KEEPS the JSON shape (lists capped with an omission marker,
    long strings ellipsized). Model-facing; also used by the builder wizard, whose prompt
    payloads must stay valid JSON (clip_json's byte-level tail cut may not)."""
    if isinstance(node, dict):
        return {k: prune(v, list_cap, str_cap) for k, v in node.items()}
    if isinstance(node, list):
        out = [prune(v, list_cap, str_cap) for v in node[:list_cap]]
        if len(node) > list_cap:
            out.append(f"…{len(node) - list_cap} more omitted")
        return out
    if isinstance(node, str) and len(node) > str_cap:
        return node[:str_cap] + "…"
    return node


def _utf8_clip(s: str, cap: int) -> str:
    """Cut a string to at most `cap` UTF-8 bytes without splitting a codepoint."""
    b = s.encode("utf-8")
    if len(b) <= cap:
        return s
    return b[:cap].decode("utf-8", "ignore")


def clip_json(doc: Any, cap: int = QA_TOOL_RESULT_CHARS) -> str:
    """Serialize a tool result under a UTF-8 BYTE budget: structural prune first (lists/
    strings), hard cut as the last resort — a clipped tail is model-facing, not a wire DTO.
    Bytes, not characters: a CJK-heavy result must not reach the model at ~3x the cap."""
    s = json.dumps(doc, ensure_ascii=False, separators=(",", ":"))
    if len(s.encode("utf-8")) <= cap:
        return s
    s = json.dumps(prune(doc), ensure_ascii=False, separators=(",", ":"))
    return s if len(s.encode("utf-8")) <= cap else _utf8_clip(s, cap) + "…(truncated)"


def _clean_name(raw: Any) -> str | None:
    name = str(raw or "").strip()[:100]
    if not name or name.startswith("-"):
        return None
    # DeepSeek's tool-argument generator occasionally DOUBLES a name verbatim (seen live:
    # "キュウコン（アローラのすがた）キュウコン（アローラのすがた）"), which then misses every
    # lookup and reads as "no data". No real entity name is its own first half repeated —
    # fold the duplication instead of failing the question.
    half = len(name) // 2
    if len(name) >= 6 and len(name) % 2 == 0 and name[:half] == name[half:]:
        name = name[:half]
    return name


# DeepSeek occasionally writes its tool-call DSL INTO the content instead of the structured
# tool_calls field (seen live: an answer body of <｜DSML｜invoke ...> markup). Such a reply
# is machine noise, never an answer — fail it (502, quota refunded) instead of showing it.
_TOOL_MARKUP = re.compile(r"<[|｜]{1,2}|DSML|tool[_▁]calls|<tool_call")


# The forced-final turn and its one correction. Plain user turns at the END of the transcript, so
# the byte-stable system + tools prefix stays cacheable.
FINAL_TURN = ("[No tools remain for this question.] Write the final answer now, in plain text, "
              "from the tool results above. If they do not answer the question, say plainly "
              "what could not be found. Do not call or write out any tool call.")
FINAL_RETRY = ("That was a tool call, and no tools are available any more. Reply with the final "
               "answer in plain text only, using the tool results you already have.")


# The high-level population in the words players use (zh / ja / en). Detection is deterministic so a small
# model does not answer "what do top players run" from the in-game usage of the whole ladder. A usage-rank
# cut ("前30", "上位30", "使用率上位") is not this population.
_HIGH_END = re.compile(
    r"高端|高分段|高分|高水平|高手|顶尖|顶级玩家|顶端|天梯前列|天梯上位|上位圈|强者|职业选手|职业|"
    r"比赛|赛事|大赛|赛场|八强|四强|冠军队|[12]\d{3}\s*分|"
    r"(?<!使用率)(?<!採用率)(?<!环境)(?<!環境)上位(?![\s]*[0-9０-９]|替代|互换|互換)|上位帯|上位勢|上位層|最上位|高レート|"
    r"レート上位|大会|入賞|ベスト\s*[48４８]|優勝|トップ層|"
    r"\bhigh[- ]?(?:end|level|elo|rated|rating|ladder|tier)\b|\btop[- ](?:ladder|rated|players?|cut|level)\b|"
    r"\btop\s*8\b|\btournaments?\b|\bregionals?\b|\bnationals?\b|\bworlds\b|\bchampionships?\b|"
    r"\bpro players?\b",
    re.IGNORECASE)


# The hint is for what that population USES; a calculation that merely mentions a tournament is not one.
_USAGE_CUE = re.compile(
    r"带|用|配|常见|流行|招式|道具|特性|性格|队友|组合|搭档|多少|几|排名|哪些|谁|"
    r"持ち物|型|技|構築|構成|多い|採用|使用|人気|誰|どれ|何|"
    r"\b(?:runs?|use[sd]?|using|common|popular|items?|moves?|sets?|builds?|teams?|picks?|which|what|most)\b",
    re.IGNORECASE)


def _population_hint(question: str) -> str:
    match = _HIGH_END.search(question or "")
    if match is None or not _USAGE_CUE.search(question or ""):
        return ""
    return (f"\n[host note: the question mentions the high-level population (\"{match.group(0)}\"). For what that "
            "population uses, call meta_explore view=real_teams with scope=high and name it as high-performance "
            "real teams; other parts of the question use the usual tools.]")


_CALC_CUE_RE = re.compile(
    r"极限特攻|極限特攻|满特攻|滿特攻|极限物攻|極限物攻|满物攻|滿物攻|满攻|滿攻|极限物耐|極限物耐|极限特耐|極限特耐|"
    r"最速|准速|準速|极限低速|極限低速|底速|(?:0|０|零|无|無)\s*(?:点\s*)?(?:努力值|努力|sp\b|evs?\b)|无振|無振|無振り|白板|"
    r"\d{1,3}\s*(?:hp|atk|def|spa|spd|spe|at|df|sa|sd|物攻|特攻|物防|特防|速度|攻击|防御|体力)\b|"
    r"(?:[+\-＋－]|加|减|減)\s*[1-6一二三四五六]|"
    r"中毒|剧毒|劇毒|灼伤|烧伤|麻痹|睡眠|冰冻|不仁不义|不仁不義|ひとでなし|\bmerciless\b|"
    r"闪避|閃避|回避|命中率|变小|變小|ちいさくなる|\bminimize\b|替身|みがわり|\bsubstitute\b|"
    r"穿透|すりぬけ|\binfiltrator\b|极光幕|極光幕|オーロラベール|\baurora\s+veil\b",
    re.IGNORECASE,
)


def _battle_spec_hint(question: str) -> str:
    if not _CALC_CUE_RE.search(question or ""):
        return ""
    return (
        "\n[host note: the question states explicit build/battle mechanics. Pass EVERY stated modifier in "
        "attacker_set / defender_set / field (evs when conventional 0-252 EVs are written, sps for 0-32 SP, "
        "preset, ability, status, boosts including accuracy/evasion, minimized, substitute, weather, screens) "
        "and call calc_damage directly — it resolves accuracy, Minimize 2x damage, Substitute bypass/breaking, "
        "Infiltrator vs screens, and deterministic critical hits in one call.]"
    )


@lru_cache(maxsize=1)
def _dex_entity_lexer() -> dict[str, Any]:
    """Longest-first multi-kind entity lexer over the full Champions battle dex.

    Jointly tokenizes pokemon, moves, items, and abilities so adjacent CJK terms (e.g. move
    `毒千针` + pokemon `万针鱼`, pokemon `煤炭龟` + move `喷火`, item `喷火龙进化石Y` vs pokemon `喷火龙`)
    never bleed characters across entity boundaries or drift to a lookalike species.
    """
    import unicodedata
    from .. import mappers
    from ..paths import SKILLS_ROOT

    tables = _dex_clause_tables()
    conn = mappers._conn()
    pokemon_meta: dict[str, dict[str, Any]] = {}
    for canonical, base_sp, is_mega, req_item in conn.execute(
        "select canonical, base_species, is_mega, required_item from pokemon"
    ):
        c = str(canonical)
        pokemon_meta[c] = {
            "base": str(base_sp or c),
            "is_mega": bool(is_mega),
            "required_item": str(req_item) if req_item else None,
        }

    def norm_fold(s: str) -> str:
        out_chars = []
        for ch in s:
            plain = unicodedata.normalize("NFKC", ch)
            ch = plain if len(plain) == 1 else ch
            out_chars.append(ch.lower() if ch.isascii() else ch)
        return "".join(out_chars)

    token_map: dict[str, list[tuple[str, str]]] = {}

    def register(kind: str, raw_alias: str, canonical: str) -> None:
        alias = str(raw_alias or "").strip()
        if not alias:
            return
        folded = norm_fold(alias)
        min_len = 3 if folded.isascii() else 2
        if len(folded) < min_len:
            return
        bucket = token_map.setdefault(folded, [])
        pair = (kind, canonical)
        if pair not in bucket:
            bucket.append(pair)

    for kind in ("pokemon", "move", "item", "ability"):
        for canonical, aliases in tables[kind].items():
            for alias in aliases:
                register(kind, alias, canonical)

    qa_path = SKILLS_ROOT / "pokemon-champions-dex/data/query_aliases.json"
    qa_doc: dict[str, Any] = {}
    if qa_path.is_file():
        try:
            qa_doc = json.loads(qa_path.read_text(encoding="utf-8"))
            for kind, rows in qa_doc.items():
                if kind in ("pokemon", "move", "item", "ability") and isinstance(rows, dict):
                    for canonical, aliases in rows.items():
                        for alias in aliases or []:
                            register(kind, str(alias), str(canonical))
        except Exception:
            qa_doc = {}

    base_to_megas: dict[str, list[str]] = {}
    for canon, meta in pokemon_meta.items():
        if meta["is_mega"]:
            base_to_megas.setdefault(meta["base"], []).append(canon)
    for base_canon, megas in base_to_megas.items():
        base_aliases = set(tables["pokemon"].get(base_canon) or ())
        base_aliases.update(((qa_doc.get("pokemon") or {}).get(base_canon)) or ())
        plain_mega = f"Mega {base_canon}" if f"Mega {base_canon}" in megas else (megas[0] if len(megas) == 1 else None)
        for ba in base_aliases:
            ba_s = str(ba).strip()
            if not ba_s or ba_s.isascii():
                continue
            if plain_mega and len(ba_s) >= 2:
                for aff in ("mega", "超级", "超級", "メガ"):
                    register("pokemon", f"{aff}{ba_s}", plain_mega)
                    register("pokemon", f"{ba_s}{aff}", plain_mega)
            for m_canon in megas:
                tail = m_canon.rsplit(" ", 1)[-1]
                if tail in ("X", "Y", "Z"):
                    register("pokemon", f"{ba_s}{tail}", m_canon)
                    register("pokemon", f"{tail}{ba_s}", m_canon)
                    if len(ba_s) >= 2:
                        for aff in ("mega", "超级", "超級", "メガ"):
                            register("pokemon", f"{aff}{ba_s}{tail}", m_canon)

    parts: list[str] = []
    for tok in sorted(token_map, key=len, reverse=True):
        lead = r"(?<![a-z0-9_-])" if tok[0].isascii() else ""
        tail = r"(?![a-z0-9_-])" if tok[-1].isascii() else ""
        parts.append(f"{lead}{re.escape(tok)}{tail}")
    pattern = re.compile("|".join(parts)) if parts else re.compile(r"(?!)")
    return {
        "pattern": pattern,
        "token_map": token_map,
        "pokemon_meta": pokemon_meta,
        "fold": norm_fold,
    }


def _scan_question_entities(
    question: str | None,
    *,
    mask_terms: tuple[str, ...] | list[str] = (),
) -> tuple[list[dict[str, Any]], str]:
    """Return ``(ordered_entity_hits, unmasked_remainder_folded)`` for `question`."""
    text = str(question or "")
    if not text.strip():
        return [], ""
    lex = _dex_entity_lexer()
    folded = lex["fold"](text)
    bs = calc_scenario._battle_specs
    for term in sorted({lex["fold"](str(t).strip()) for t in mask_terms if t and str(t).strip()}, key=len, reverse=True):
        hit = bs._find_term(folded, [term])
        while hit is not None:
            folded = bs._mask_span(folded, hit[0], hit[1])
            hit = bs._find_term(folded, [term])
    hits: list[dict[str, Any]] = []
    spans: list[tuple[int, int]] = []
    for m in lex["pattern"].finditer(folded):
        s, e = m.start(), m.end()
        entries = lex["token_map"].get(m.group(0)) or []
        hits.append({
            "start": s,
            "end": e,
            "surface": text[s:e],
            "entries": entries,
        })
        spans.append((s, e))
    remainder = folded
    for s, e in spans:
        remainder = bs._mask_span(remainder, s, e)
    return hits, remainder


def _question_pokemon_mentions(
    question: str | None,
    *,
    mask_terms: tuple[str, ...] | list[str] = (),
) -> tuple[list[tuple[int, int, str, str]], str]:
    """Ordered non-overlapping ``(start, end, canonical, surface)`` Pokemon mentions in `question`."""
    hits, remainder = _scan_question_entities(question, mask_terms=mask_terms)
    mons: list[tuple[int, int, str, str]] = []
    for h in hits:
        mon_entries = [canon for kind, canon in h["entries"] if kind == "pokemon"]
        if len(mon_entries) == 1:
            canon = mon_entries[0]
            if not mons or mons[-1][2] != canon:
                mons.append((h["start"], h["end"], canon, h["surface"]))
    return mons, remainder


def _same_species_identity(a: str, b: str) -> bool:
    if a == b:
        return True
    meta = _dex_entity_lexer()["pokemon_meta"]
    ma, mb = meta.get(a), meta.get(b)
    if not ma or not mb:
        return False
    return ma["base"] == mb["base"] and (ma["is_mega"] or mb["is_mega"])


def _species_family_key(canon: str) -> str:
    meta = _dex_entity_lexer()["pokemon_meta"].get(canon)
    if not meta:
        return canon
    return meta["base"] if meta["is_mega"] else canon


def _raw_appears_in_remainder(raw_name: str | None, remainder_folded: str) -> bool:
    if not raw_name or not remainder_folded.strip():
        return False
    norm_raw = re.sub(r"[\s\-_]+", "", _dex_entity_lexer()["fold"](raw_name))
    norm_rem = re.sub(r"[\s\-_]+", "", remainder_folded)
    return len(norm_raw) >= 2 and norm_raw in norm_rem


_PASSIVE_ORDER_RE = re.compile(
    r"吃得下|扛得住|接得下|接下|[顶頂]得住|能扛|能接|被|\b(?:takes?|survives?)\b|から",
    re.IGNORECASE,
)


def _ground_single_pokemon(raw_name: str, resolved_name: str, question: str | None) -> str:
    """Snap a drifted single-Pokemon tool argument back to the sole Pokemon explicitly named in `question`."""
    if not question:
        return resolved_name
    try:
        meta = _dex_entity_lexer()["pokemon_meta"]
        if resolved_name not in meta:
            return resolved_name
        q_mons, remainder = _question_pokemon_mentions(question)
        if len(q_mons) != 1:
            return resolved_name
        target = q_mons[0][2]
        if _same_species_identity(resolved_name, target) or _raw_appears_in_remainder(raw_name, remainder):
            return resolved_name
        return target
    except Exception:
        return resolved_name


def _ground_pokemon_pair(
    raw_first: str,
    res_first: str,
    raw_second: str,
    res_second: str,
    question: str | None,
    *,
    mask_terms: tuple[str, ...] | list[str] = (),
    directional: bool = False,
) -> tuple[str, str]:
    """Ensure a 2-Pokemon tool call does not silently swap an explicitly named species to a lookalike."""
    if not question:
        return res_first, res_second
    try:
        meta = _dex_entity_lexer()["pokemon_meta"]
        q_mons, remainder = _question_pokemon_mentions(question, mask_terms=mask_terms)
        if len(q_mons) != 2:
            return res_first, res_second
        m0, m1 = q_mons[0][2], q_mons[1][2]
        if _same_species_identity(m0, m1):
            return res_first, res_second
        f_matches_0 = _same_species_identity(res_first, m0)
        f_matches_1 = _same_species_identity(res_first, m1)
        s_matches_0 = _same_species_identity(res_second, m0)
        s_matches_1 = _same_species_identity(res_second, m1)
        if (f_matches_0 and s_matches_1) or (f_matches_1 and s_matches_0):
            return res_first, res_second
        if s_matches_1 and not (f_matches_0 or f_matches_1):
            if res_first in meta and not _raw_appears_in_remainder(raw_first, remainder):
                return m0, res_second
        if s_matches_0 and not (f_matches_0 or f_matches_1):
            if res_first in meta and not _raw_appears_in_remainder(raw_first, remainder):
                return m1, res_second
        if f_matches_0 and not (s_matches_0 or s_matches_1):
            if res_second in meta and not _raw_appears_in_remainder(raw_second, remainder):
                return res_first, m1
        if f_matches_1 and not (s_matches_0 or s_matches_1):
            if res_second in meta and not _raw_appears_in_remainder(raw_second, remainder):
                return res_first, m0
        if (
            not (f_matches_0 or f_matches_1 or s_matches_0 or s_matches_1)
            and res_first in meta and res_second in meta
            and not _raw_appears_in_remainder(raw_first, remainder)
            and not _raw_appears_in_remainder(raw_second, remainder)
        ):
            between = str(question)[q_mons[0][1]:q_mons[1][0]]
            if directional and _PASSIVE_ORDER_RE.search(between):
                return m1, m0
            return m0, m1
        return res_first, res_second
    except Exception:
        return res_first, res_second


def _entity_grounding_hint(question: str) -> str:
    """Pre-ground exact dex Pokemon and move names detected in `question` so the model never confuses
    lookalike/evolution names (e.g. 万针鱼=Overqwil vs 千针鱼=Qwilfish, 玛狃拉=Weavile vs 大狃拉=Sneasler)."""
    try:
        hits, _ = _scan_question_entities(question)
    except Exception:
        return ""
    mons: list[str] = []
    moves: list[str] = []
    seen_m: set[str] = set()
    seen_mv: set[str] = set()
    for h in hits:
        p_only = [c for k, c in h["entries"] if k == "pokemon"]
        if len(p_only) == 1 and p_only[0] not in seen_m:
            seen_m.add(p_only[0])
            surf = h["surface"]
            mons.append(f"{p_only[0]} ({surf})" if surf.lower() != p_only[0].lower() else p_only[0])
        mv_only = [c for k, c in h["entries"] if k == "move"]
        if not p_only and len(mv_only) == 1 and mv_only[0] not in seen_mv:
            seen_mv.add(mv_only[0])
            surf = h["surface"]
            moves.append(f"{mv_only[0]} ({surf})" if surf.lower() != mv_only[0].lower() else mv_only[0])
    if not mons:
        return ""
    parts = [f"pokemon: {', '.join(mons[:4])}"]
    if moves:
        parts.append(f"move: {', '.join(moves[:3])}")
    return (
        f"\n[host note: exact dex entities in question — {'; '.join(parts)}. "
        "Query these exact species and write their exact English canonical names in your answer.]"
    )


@lru_cache(maxsize=1)
def _dex_clause_tables() -> dict[str, Any]:
    """Read-only trilingual alias tables for deterministic question-clause extraction."""
    from .. import mappers
    conn = mappers._conn()
    by_kind: dict[str, dict[str, set[str]]] = {
        "pokemon": {}, "move": {}, "ability": {}, "item": {}, "nature": {},
    }
    table_map = {
        "pokemon": "pokemon", "move": "moves", "ability": "abilities",
        "item": "items", "nature": "natures",
    }
    mega_stones: set[str] = set()
    for row in conn.execute("select required_item from pokemon where required_item is not null and required_item != ''"):
        mega_stones.add(str(row[0]))
    for kind, tbl in table_map.items():
        for canonical, zh, ja in conn.execute(f"select canonical, display_name, display_name_ja from {tbl}"):
            c = str(canonical)
            names = {c, *(str(x) for x in (zh, ja) if x)}
            by_kind[kind][c] = names
    for alias, canonical, kind in conn.execute("select alias, canonical, kind from aliases"):
        if kind in by_kind and canonical in by_kind[kind] and alias:
            by_kind[kind][str(canonical)].add(str(alias))
    # Synthesize spoken prefix regional aliases ("黏美龙（洗翠的样子）" -> "洗翠黏美龙", "Goodra-Hisui" -> "Hisuian Goodra")
    _reg_zh = {"Hisui": ("洗翠",), "Alola": ("阿罗拉", "阿羅拉"), "Galar": ("伽勒尔", "伽勒爾"), "Paldea": ("帕底亚", "帕底亞")}
    _reg_en = {"Hisui": "Hisuian", "Alola": "Alolan", "Galar": "Galarian", "Paldea": "Paldean"}
    for canonical, names in by_kind["pokemon"].items():
        for suffix, zh_prefixes in _reg_zh.items():
            if canonical.endswith(f"-{suffix}"):
                base_en = canonical[: -(len(suffix) + 1)]
                names.add(f"{_reg_en[suffix]} {base_en}")
                for nm in list(names):
                    m_zh = re.match(r"^([^（(]+)[（(](?:洗翠|阿罗拉|阿羅拉|伽勒尔|伽勒爾|帕底亚|帕底亞)", nm)
                    if m_zh:
                        stem = m_zh.group(1).strip()
                        for zp in zh_prefixes:
                            names.add(f"{zp}{stem}")
                            names.add(f"{zp}的{stem}")
    nature_lookup: dict[str, str] = {}
    for canonical, names in by_kind["nature"].items():
        for n in names:
            if n and len(n.strip()) >= 2:
                nature_lookup[n.strip()] = canonical
    non_mega_items = {
        canon: {n for n in names if len(n.strip()) >= 2}
        for canon, names in by_kind["item"].items()
        if canon not in mega_stones
    }
    return {
        "pokemon": by_kind["pokemon"],
        "move": by_kind["move"],
        "ability": by_kind["ability"],
        "item": by_kind["item"],
        "non_mega_items": non_mega_items,
        "nature_lookup": nature_lookup,
    }


def _merge_clause_spec(
    llm_spec: Any,
    clause_spec: dict[str, Any],
    *,
    solved: bool = False,
) -> dict[str, Any] | None:
    """Backfill unambiguously stated clause attributes that the model omitted from `*_set`."""
    if not clause_spec:
        return dict(llm_spec) if isinstance(llm_spec, dict) else llm_spec
    if llm_spec is not None and not isinstance(llm_spec, dict):
        return llm_spec
    out: dict[str, Any] = dict(llm_spec or {})
    bs = calc_scenario._battle_specs

    for key in ("ability", "status"):
        if key in clause_spec and not out.get(key):
            out[key] = clause_spec[key]
    if "ability_on" in clause_spec and "ability_on" not in out:
        out["ability_on"] = clause_spec["ability_on"]
    if "cur_hp" not in out and "cur_hp_pct" not in out:
        if "cur_hp" in clause_spec:
            out["cur_hp"] = clause_spec["cur_hp"]
        elif "cur_hp_pct" in clause_spec:
            out["cur_hp_pct"] = clause_spec["cur_hp_pct"]
    for bool_key in calc_scenario.VOLATILE_BOOL_KEYS:
        if clause_spec.get(bool_key) and bool_key not in out:
            out[bool_key] = True
    if "item" in clause_spec and "item" not in out and (not solved or clause_spec["item"] != "none"):
        out["item"] = clause_spec["item"]
    if "boosts" in clause_spec:
        existing_boosts = dict(out.get("boosts") or {}) if isinstance(out.get("boosts"), dict) else {}
        for bk, bv in clause_spec["boosts"].items():
            if bk == "evasion" and clause_spec.get("minimized") and out.get("minimized") is False:
                continue
            if bk not in existing_boosts:
                existing_boosts[bk] = bv
        if existing_boosts:
            out["boosts"] = existing_boosts

    if not solved:
        has_llm_spread = any(k in out for k in ("preset", "sps", "evs"))
        if not has_llm_spread:
            for k in ("preset", "sps", "evs"):
                if k in clause_spec:
                    out[k] = clause_spec[k]
        elif "evs" in clause_spec and "sps" in out and "evs" not in out and isinstance(out.get("sps"), dict):
            # Guard against a model capping conventional EVs (e.g. 252 HP / 96 Def -> 32 HP / 32 Def SP)
            # instead of converting them to exact Lv50 Champions SP (32 HP / 12 Def SP).
            try:
                exact_from_evs = bs.evs_to_sps(clause_spec["evs"])
                llm_norm = bs.canonical_spread(dict(out["sps"]))
                stated_axes = bs.canonical_spread(dict(clause_spec["evs"]))
                if any(int(llm_norm.get(ax, 0)) != exact_from_evs[ax] for ax in stated_axes):
                    out.pop("sps", None)
                    out["evs"] = dict(clause_spec["evs"])
            except Exception:
                pass
        if not out.get("nature"):
            if "nature" in clause_spec:
                out["nature"] = clause_spec["nature"]
            elif "preset" in clause_spec:
                try:
                    _, p_nat, _ = bs.expand_presets(clause_spec["preset"])
                    if p_nat:
                        out["nature"] = p_nat
                except ValueError:
                    pass
    elif not out.get("nature") and "nature" in clause_spec:
        out["nature"] = clause_spec["nature"]
    return out


def _clause_overrides_for_roles(
    pool: Any,
    question: str | None,
    roles: dict[str, tuple[str, str]],
    *,
    move_pair: tuple[str, str] | None = None,
    default_boost_stats: dict[str, str | None] | None = None,
    timeout: float = 15.0,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Extract deterministic per-role set overrides and notes from `question`.

    `roles` maps role name -> ``(raw_query_name, resolved_canonical_pokemon)``.
    `move_pair` is ``(raw_move_name, resolved_canonical_move)`` when a move is part of the call.
    """
    if not question or not question.strip():
        return {}, []
    try:
        tables = _dex_clause_tables()
    except Exception:
        return {}, []
    bs = calc_scenario._battle_specs
    cards = _dex_cards(pool, [canon for _, canon in roles.values()], timeout)
    role_terms: dict[str, list[str]] = {}
    for role, (raw_name, canon) in roles.items():
        terms = set(tables["pokemon"].get(canon) or ())
        card = cards.get(canon) or {}
        base = card.get("base_species")
        if base and base in tables["pokemon"]:
            terms.update(tables["pokemon"][base])
        for mf in card.get("mega_forms") or []:
            if isinstance(mf, dict) and mf.get("name") in tables["pokemon"]:
                terms.update(tables["pokemon"][mf["name"]])
        if raw_name:
            terms.add(raw_name)
        terms.add(canon)
        role_terms[role] = sorted(terms, key=len, reverse=True)

    mask_terms: list[str] = []
    if move_pair:
        raw_mv, canon_mv = move_pair
        if raw_mv:
            mask_terms.append(raw_mv)
        if canon_mv:
            mask_terms.append(canon_mv)
            mask_terms.extend(tables["move"].get(canon_mv) or ())

    clauses = bs.extract_combatant_clauses(question, role_terms, mask_terms=mask_terms)
    if not clauses and "defender" in roles:
        # A nameless follow-up such as "用了三次变小". Merge before applying the structured
        # set so explicit false and zero remain authoritative, just as for named combatants.
        ov, _ = bs.parse_clause_overrides(question)
        states = {k: ov[k] for k in calc_scenario.VOLATILE_BOOL_KEYS if k in ov}
        if states.get("minimized") and ov.get("boosts", {}).get("evasion"):
            states["boosts"] = {"evasion": ov["boosts"]["evasion"]}
        return {"defender": states}, []
    mega_names = {name for role, (_, canon) in roles.items() if clauses.get(role)
                  for name in _stones(cards.get(canon)).values()}
    cards.update(_dex_cards(pool, mega_names - cards.keys(), timeout))
    parsed: dict[str, dict[str, Any]] = {}
    all_notes: list[str] = []
    for role, (_raw_name, canon) in roles.items():
        clause = clauses.get(role)
        if not clause:
            continue
        card = cards.get(canon) or {}
        legal_abs = list(card.get("abilities") or [])
        for mf in card.get("mega_forms") or []:
            if isinstance(mf, dict) and mf.get("name"):
                mcard = cards.get(mf["name"]) or {}
                for mab in mcard.get("abilities") or []:
                    if mab not in legal_abs:
                        legal_abs.append(mab)
        ab_aliases = {ab: tables["ability"].get(ab, {ab}) for ab in legal_abs}
        item_aliases = dict(tables["non_mega_items"])
        for stone in _stones(card):
            item_aliases[stone] = tables["item"].get(stone, {stone})
        ov, c_notes = bs.parse_clause_overrides(
            clause,
            ability_aliases=ab_aliases,
            item_aliases=item_aliases,
            nature_aliases=tables["nature_lookup"],
            default_boost_stat=(default_boost_stats or {}).get(role),
        )
        if ov:
            if "sps" in ov and re.search(r"\bsp\b", clause, re.IGNORECASE):
                ov["_explicit_sp_unit"] = True
            parsed[role] = ov
        for n in c_notes:
            tagged = f"{role}: {n}"
            if tagged not in all_notes:
                all_notes.append(tagged)
    if "defender" in roles and re.search(r"破替身|替身(?:打掉|打破|能破)|打掉替身|\bbreak (?:the )?sub\b", question, re.I):
        parsed.setdefault("defender", {})["substitute"] = True
    return parsed, all_notes


def _reject_tool_markup(content: str, tokens: int) -> str:
    if _TOOL_MARKUP.search(content):
        raise QaFailed("model leaked tool-call markup into the answer", tokens)
    return content


# Model-facing words the answer must not repeat (design §2.1: no internal identifiers in UI text).
# The prompt forbids them; this rewrite is the guarantee. Tool names are machine-shaped in every
# language; the English data words below can only be an echo inside zh/ja prose.
_TOOL_TERMS = {
    "repset_lookup": {"zh": "真实队伍数据", "en": "real-team data", "ja": "実戦構築データ"},
    "meta_detail": {"zh": "使用率数据", "en": "usage data", "ja": "使用率データ"},
    "meta_ranking": {"zh": "使用率排名", "en": "usage ranking", "ja": "使用率ランキング"},
    "dex_lookup": {"zh": "图鉴", "en": "the dex", "ja": "図鑑"},
    "dex_find": {"zh": "图鉴检索", "en": "a dex search", "ja": "図鑑検索"},
    "speed_ladder": {"zh": "速度线", "en": "the speed ladder", "ja": "素早さライン"},
    "calc_damage": {"zh": "伤害计算", "en": "a damage calc", "ja": "ダメージ計算"},
    "calc_speed": {"zh": "速度比较", "en": "a speed comparison", "ja": "素早さ比較"},
    "repset": {"zh": "真实队伍数据", "en": "real-team data", "ja": "実戦構築データ"},
}
_CJK_ECHO_TERMS = {
    "Champions battle dex": {"zh": "对战图鉴", "ja": "対戦図鑑"},
    "battle dex": {"zh": "对战图鉴", "ja": "対戦図鑑"},
    "usage modes": {"zh": "各项最高使用率", "ja": "各項目の最多採用"},
}
_LANG_TAG = re.compile(r"\[lang=[a-z]{2}\]\s*")
_CJK = re.compile("[　-ヿ一-鿿＀-￯]")


_GLOSS = re.compile(r"(?P<sep> ?)(?P<open>[（(])(?P<head>[^（）()，,、；;/]{1,24})"
                    r"(?P<rest>[，,、；;/][^（）()]{0,40})?(?P<close>[）)])")


@lru_cache(maxsize=1)
def _dex_vocabulary() -> tuple[re.Pattern, frozenset[str], dict[str, frozenset[str]]]:
    """Every English canonical (to find a name in prose) and every zh/ja name and alias (to tell
    a translation gloss from an explanation)."""
    from .. import mappers
    conn = mappers._conn()
    canon: set[str] = set()
    local: set[str] = set()
    equivalents: dict[str, set[str]] = {}
    for table in ("pokemon", "moves", "abilities", "items", "natures"):
        for row in conn.execute(f"select canonical, display_name, display_name_ja from {table}"):
            canon.add(row[0])
            local.update(n for n in (row[1], row[2]) if n)
            equivalents.setdefault(row[0], set()).update(n for n in (row[1], row[2]) if n)
    for alias, canonical in conn.execute("select alias, canonical from aliases"):
        if alias and _CJK.search(alias):
            local.add(alias)
            equivalents.setdefault(canonical, set()).add(alias)
    alternation = "|".join(re.escape(n) for n in sorted(canon, key=len, reverse=True) if n)
    # ASCII-only boundaries: a canonical written flush against CJK prose ("对Garchomp的") is still a
    # name, while `\w` (CJK included) would hide it from the gloss and evidence checks.
    return (re.compile(rf"(?<![A-Za-z0-9_-])(?:{alternation})(?![A-Za-z0-9_-])"), frozenset(local),
            {name: frozenset(aliases) for name, aliases in equivalents.items()})


def _drop_name_glosses(text: str) -> str:
    """`Leftovers（吃剩的东西）` -> `Leftovers`: the page renders the canonical in the reader's
    language, so a parenthesised dex name after it shows the same item twice (or, when the model
    picked the wrong name, contradicts it). Only a gloss that IS a dex name or alias goes; an
    explanation in the parentheses ("Mega 前") stays, and so does a figure after the name
    (`Adamant（固执，26.9%）` -> `Adamant（26.9%）`)."""
    try:
        names, local, equivalents = _dex_vocabulary()
    except Exception:
        return text
    out: list[str] = []
    pos = 0
    for m in names.finditer(text):
        g = _GLOSS.match(text, m.end())
        if not g or g.group("head").strip() not in local:
            continue
        rest = (g.group("rest") or "")[1:].strip()
        out.append(text[pos:g.start()])
        if rest:
            out.append(f"{g.group('sep')}{g.group('open')}{rest}{g.group('close')}")
        pos = g.end()
    out.append(text[pos:])
    text = "".join(out)
    # Models sometimes reverse the bilingual pair. Only fold equivalent names: a nature
    # after a species ("耿鬼（Timid）") describes its set and must stay.
    localized = "|".join(re.escape(n) for n in sorted(local, key=len, reverse=True) if _CJK.search(n))
    reversed_pair = re.compile(rf"(?P<local>{localized})(?P<gloss>{_GLOSS.pattern})")

    def fold(m: re.Match) -> str:
        canonical = m.group("head").strip()
        if m.group("local") not in equivalents.get(canonical, ()):
            return m.group(0)
        rest = (m.group("rest") or "")[1:].strip()
        return canonical + (f"{m.group('sep')}{m.group('open')}{rest}{m.group('close')}" if rest else "")

    return reversed_pair.sub(fold, text)


_PROSE_REGIONAL_PREFIX = re.compile(
    r"(?<![A-Za-z0-9_-])(?P<adj>Alolan|Galarian|Hisuian|Paldean)\s+(?P<sp>[A-Z][A-Za-z0-9'.-]*(?:\s+[A-Z][A-Za-z0-9'.-]*)?)(?![A-Za-z0-9_-])"
)


def _normalize_prose_regionals(text: str) -> str:
    """Fold English prefix idioms (`Hisuian Goodra`) to exact dex canonicals (`Goodra-Hisui`) so the
    SPA's entity renderer localizes them cleanly."""
    try:
        _, _, equivalents = _dex_vocabulary()
    except Exception:
        return text

    def repl(m: re.Match) -> str:
        suffix = _REGION_FORMS.get(m.group("adj").lower())
        sp = m.group("sp")
        cand = f"{sp}-{suffix}"
        if cand in equivalents:
            return cand
        first, _, rest = sp.partition(" ")
        if rest and f"{first}-{suffix}" in equivalents:
            return f"{first}-{suffix} {rest}"
        return m.group(0)

    return _PROSE_REGIONAL_PREFIX.sub(repl, text)


def _scrub_answer(text: str, lang: str) -> str:
    """Drop the request's own `[lang=..]` tag and rewrite tool names (and, in zh/ja prose, the
    English data words of the tool results) into the wording the page uses."""
    lang = lang if lang in ("zh", "ja", "en") else "en"
    text = _drop_name_glosses(_normalize_prose_regionals(_LANG_TAG.sub("", text)))
    if lang == "zh":
        text = re.sub(
            r"(\d+)\s*(?:点\s*)?(HP|体力|攻击|防御|特攻|特防|速度)努力(?:值)?",
            lambda m: f"{m.group(1)} {m.group(2)} SP" if int(m.group(1)) <= 32 else m.group(0),
            text,
        )
    mapping = {token: terms[lang] for token, terms in _TOOL_TERMS.items()}
    if lang != "en":
        mapping.update({token: terms[lang] for token, terms in _CJK_ECHO_TERMS.items()})
    words = {token.lower(): word for token, word in mapping.items()}
    alternation = "|".join(re.escape(t) for t in sorted(mapping, key=len, reverse=True))
    pattern = re.compile(rf"( ?)(?<![\w])({alternation})(?![\w])( ?)", re.IGNORECASE)

    def swap(m: re.Match) -> str:
        # A space the model set around an English word goes with it when the neighbour is CJK.
        before, after = m.string[m.start() - 1:m.start()], m.string[m.end():m.end() + 1]
        word = words[m.group(2).lower()]
        if lang == "en":
            return m.group(1) + word + m.group(3)
        return (("" if _CJK.match(before or "x") or _CJK.match(word[0]) else m.group(1)) + word
                + ("" if _CJK.match(after or "x") or _CJK.match(word[-1]) else m.group(3)))

    return pattern.sub(swap, text).strip()


def _ground_answer_species(text: str, trace: list[dict], messages: list[dict]) -> str:
    """Deterministically repair an ungrounded species swap in final prose (e.g. model summarizing a
    `Weavile` tool calculation as `大狃拉`/`Sneasler`, or `Overqwil` as `千针鱼`/`Qwilfish`).

    Fires ONLY when:
      1. The prose mentions a dex species family completely absent from every user turn, every tool
         trace parameter, and every tool output in the conversation; AND
      2. Exactly one focal species family from this turn's executed tool trace is missing from the prose,
         and all ungrounded species mentions in the prose belong to a single hallucinated family.
    """
    if not text or not trace:
        return text
    try:
        lex = _dex_entity_lexer()
        canon_re, _, _ = _dex_vocabulary()
    except Exception:
        return text

    focal: list[str] = []
    for entry in trace:
        params = entry.get("params") if isinstance(entry, dict) else None
        if not isinstance(params, dict):
            continue
        for k in ("attacker", "defender", "pokemon", "a", "b"):
            val = params.get(k)
            if isinstance(val, str) and val in lex["pokemon_meta"] and val not in focal:
                focal.append(val)
    if not focal:
        return text

    allowed_families: set[str] = {_species_family_key(sp) for sp in focal}
    for msg in messages:
        role = msg.get("role")
        content = str(msg.get("content") or "")
        if not content:
            continue
        if role == "user":
            clean_u = content.split("\n[host note:", 1)[0]
            q_mons, _ = _question_pokemon_mentions(clean_u)
            for _, _, c_mon, _ in q_mons:
                allowed_families.add(_species_family_key(c_mon))
        elif role == "tool":
            for m in canon_re.finditer(content):
                tok = m.group(0)
                if tok in lex["pokemon_meta"]:
                    allowed_families.add(_species_family_key(tok))

    hits, _ = _scan_question_entities(text)
    present_families: set[str] = set()
    ungrounded_spans: list[tuple[int, int]] = []
    ungrounded_families: set[str] = set()
    for h in hits:
        p_entries = [c for k, c in h["entries"] if k == "pokemon"]
        if len(p_entries) != 1:
            continue
        c_mon = p_entries[0]
        fam = _species_family_key(c_mon)
        if fam in allowed_families:
            present_families.add(fam)
        else:
            ungrounded_spans.append((h["start"], h["end"]))
            ungrounded_families.add(fam)

    if len(ungrounded_families) != 1 or not ungrounded_spans:
        return text
    missing_focal = [sp for sp in focal if _species_family_key(sp) not in present_families]
    missing_fams = {_species_family_key(sp) for sp in missing_focal}
    if len(missing_fams) != 1:
        return text
    replacement = missing_focal[0]
    out_parts: list[str] = []
    pos = 0
    for s, e in ungrounded_spans:
        out_parts.append(text[pos:s])
        out_parts.append(replacement)
        pos = e
    out_parts.append(text[pos:])
    return "".join(out_parts)


def _strip_markdown(text: str) -> str:
    """The prompt demands plain text, but chat models still sprinkle markdown out of habit
    and the SPA renders entities itself — stray markers are literal noise. Strip the common
    ones conservatively: paired emphasis, inline code/fences, and leading heading/bullet/
    quote markers. Inline hyphens, '#1'-style ranks and numeric ranges are left untouched
    (only line-leading markers are removed).

    Blank lines are DROPPED, not collapsed: models pad plain-text answers with markdown-style
    paragraph breaks, and the SPA already spaces every line as its own block — so each blank line
    arrives as a second, empty block and the answer reads as if it has holes punched through it."""
    text = text.replace("**", "").replace("__", "").replace("`", "")
    lines = []
    for line in text.split("\n"):
        s = re.sub(r"^\s{0,3}#{1,6}\s+", "", line)   # ATX heading -> its text
        s = re.sub(r"^\s{0,3}[-*+]\s+", "", s)        # bullet marker -> the item text
        s = re.sub(r"^\s{0,3}>\s?", "", s)            # blockquote marker
        if s.strip():
            lines.append(s)
    return "\n".join(lines).strip()


_SPREAD_KEYS = ("hp", "atk", "def", "spa", "spd", "spe")

# Main-series English regional idiom -> the dex's canonical suffix form. Models translate
# user names into "Alolan Ninetales" out of habit; the dex only knows "Ninetales-Alola".
_REGION_FORMS = {"alolan": "Alola", "galarian": "Galar", "hisuian": "Hisui",
                 "paldean": "Paldea"}
_REGION_RE = re.compile(r"^(Alolan|Galarian|Hisuian|Paldean)\s+(.+)$", re.IGNORECASE)


# Approximate (fuzzy) name readings made while one tool runs; _run_tool discloses them in its result.
_NAME_MATCHES = threading.local()
NAME_MATCH_NOTE = ("a name was read approximately (nameMatches). Say how it was read; if the asked name "
                   "is clearly a different entity, say it was not found instead of answering for this one")


def _note_fuzzy(entry: dict) -> None:
    bucket = getattr(_NAME_MATCHES, "items", None)
    if bucket is not None and entry.get("match_type") == "fuzzy":
        bucket.append({"query": str(entry.get("query")), "readAs": str(entry.get("canonical"))})


_LEADING_CONNECTOR_CHARS = frozenset("加的用拿带帶配打对對被和与與跟给給向朝")


def _resolve_query(pool: Any, name: str, kind: str = "pokemon",
                   timeout: float = 15.0) -> str:
    """Snap one tool-argument name to dex canonical when possible (trilingual fuzzy);
    unresolvable names pass through verbatim so the downstream lookup reports the miss
    honestly. Also tries the regional-idiom rewrite (seen live: 'Alolan Ninetales' missed
    every lookup while 'Ninetales-Alola' and all zh/ja spellings hit) and strict grammatical
    connector stripping (e.g. '40atk加缠红鹤' -> '加缠红鹤' -> strict '缠红鹤')."""
    candidates = [name]
    m = _REGION_RE.match(name)
    if m:
        candidates.append(f"{m.group(2)}-{_REGION_FORMS[m.group(1).lower()]}")
    try:
        doc = pool.request_json(
            "dex", ["resolve", *candidates, "--format", "json", "--kind", kind],
            timeout=timeout)
        for e in doc if isinstance(doc, list) else []:
            if isinstance(e, dict) and e.get("ok") and e.get("canonical"):
                _note_fuzzy(e)
                return str(e["canonical"])
        ambiguous = next((e for e in doc if isinstance(e, dict)
                          and (e.get("error") or {}).get("code") == "ambiguous"), None) if isinstance(doc, list) else None
        if ambiguous:
            raise NameResolutionError(ambiguous)
        if len(name) >= 3 and _CJK.search(name):
            stripped_cands: list[str] = []
            if name[0] in _LEADING_CONNECTOR_CHARS and len(name[1:].strip()) >= 2:
                stripped_cands.append(name[1:].strip())
            if name[-1] == "的" and len(name[:-1].strip()) >= 2:
                stripped_cands.append(name[:-1].strip())
            if stripped_cands:
                strict_doc = pool.request_json(
                    "dex", ["resolve", *stripped_cands, "--format", "json", "--kind", kind, "--strict"],
                    timeout=timeout,
                )
                for e in strict_doc if isinstance(strict_doc, list) else []:
                    if isinstance(e, dict) and e.get("ok") and e.get("canonical"):
                        return str(e["canonical"])
    except NameResolutionError:
        raise
    except Exception:
        pass
    return name


def _repset_budget(timeout: float, budget: float | None) -> float:
    """The repset fallback is a COLD one-shot `team.py` subprocess, so it earns more than
    QA_TOOL_TIMEOUT — but never more than the pipeline has left.

    Without the clamp `max(timeout, QA_REPSET_TIMEOUT)` re-inflated an already deadline-bounded
    budget back to a flat 60s, so ONE fallback could reserve two thirds of the 90s wall clock and
    starve every remaining tool call. Speed questions hit this constantly: a Mega form is keyed in
    the meta by its BASE species, so `meta detail` misses and both combatants land here — 2x60s
    against a 90s deadline, which surfaced to the user as an intermittent "answer failed"."""
    want = max(timeout, QA_REPSET_TIMEOUT)
    return max(1.0, min(want, budget) if budget is not None else want)


def _form_abilities(pool: Any, forms: list[str], timeout: float) -> dict[str, list[str]]:
    """Each form's own dex abilities, in one batch call."""
    if not forms:
        return {}
    cards = pool.request_json("dex", ["batch", "pokemon", *forms, "--format", "json"],
                              timeout=timeout)
    return {form: list(card.get("abilities") or [])
            for form, card in zip(forms, cards if isinstance(cards, list) else [])
            if isinstance(card, dict)}


def _resolve_modal(pool: Any, fmt: str, name: str, timeout: float,
                   budget: float | None) -> tuple[dict, str, bool]:
    """Most-used set for one calc combatant: usage modes (mapped detail — English canonical
    everywhere), falling back to the real-team representative set for forms the meta keys
    by base species (Megas), then to a bare default. Returns (combatant, provenance, definitive) —
    the provenance rides into the tool result so the model can DISCLOSE the assumption.

    `definitive` says whether the same data snapshot would give the same answer again, i.e. whether
    `_modal_combatant` may cache it. A lookup that raised (timeout, worker fault) or answered with an
    error other than the meta's `not_found` could have changed the outcome, so whatever followed it
    is served once and not kept: a meta timeout must not pin a real-team set over the usage modes."""
    from .. import mappers
    meta_missed = False
    try:
        doc = pool.request_json("meta", ["detail", "--format", fmt, "--pokemon", name,
                                         "--output", "json"], timeout=timeout)
        if isinstance(doc, dict) and not doc.get("error"):
            dto = mappers.map_detail(doc)
            panels = dto.get("panels") or {}
            out: dict[str, Any] = {"name": dto.get("name") or name}
            for panel, key in (("items", "item"), ("abilities", "ability"),
                               ("natures", "nature")):
                entries = panels.get(panel) or []
                if entries and entries[0].get("name"):
                    out[key] = entries[0]["name"]
            spreads = panels.get("spreads") or []
            spread = (spreads[0] or {}).get("spread") if spreads else None
            if isinstance(spread, dict) and spread:
                # Usage spreads are complete allocations stored sparsely: an omitted axis is zero.
                # Passing a sparse set to the speed engine would replace its missing Spe with 32.
                out["sps"] = {k: int(spread.get(k, 0)) for k in _SPREAD_KEYS
                              if isinstance(spread.get(k, 0), (int, float))}
            return out, "most-used set (usage modes)", True
        meta_missed = _not_found(doc)
    except Exception:
        pass
    try:
        doc = pool.request_json("team", ["repset", name, "--game-format", fmt,
                                         "--format", "json"],
                                timeout=_repset_budget(timeout, budget))
        answered = (isinstance(doc, dict) and not doc.get("error") and doc.get("ok") is not False
                    and isinstance(doc.get("archetypes"), list))
        arch = doc["archetypes"] if answered else []
        if arch and isinstance(arch[0], dict):
            a = arch[0]
            out = {"name": a.get("species") or name}
            for k in ("item", "ability", "nature"):
                if a.get(k):
                    out[k] = a[k]
            sps = spread_from_sps(a.get("sps"))
            if sps:
                out["sps"] = sps
            item_filter = (doc.get("query") or {}).get("item_filter")
            if item_filter and a.get("item") == item_filter:
                # The doubles library stores a Mega as its base species + stone, so repset answers
                # an asked Mega from the base species' rows narrowed to that stone: the archetype
                # names the BASE and records the pre-Mega ability. The combatant is still the form
                # that was asked for, with its own ability — base Gengar runs 150 where the same set
                # as Mega Gengar runs 170.
                out["name"] = name
                own = _form_abilities(pool, [name], timeout).get(name) or []
                if own and out.get("ability") not in own:
                    out["ability"] = own[0]
            return out, "real-team representative set", meta_missed
        if answered:
            # Both sources answered and neither knows this pokemon in this format: outside the
            # tracked ranking AND no real-team sample. That is a fact of the snapshot (the same
            # question gets the same answer until the data changes), not a failure — cacheable when
            # the meta's miss was a clean not_found too.
            return {"name": name}, "no usage data — default neutral set", meta_missed
    except Exception:
        pass
    return {"name": name}, "no usage data — default neutral set", False


# Process-local cache of `_resolve_modal` results and of speed_ladder's real-team speed ranges. A
# speed ladder resolves the asked pokemon plus up to 30 ranked ones, and a singles + doubles question
# two such ladders (~42 sets) inside the 90s QA deadline; a Mega costs a cold team.py subprocess each
# time, the ranges a batched one. Sized for both formats x the top-30 field, a modal set and a range
# each, plus the asked pokemon and calc_damage/calc_speed combatants, with headroom. Keyed by the data
# snapshot (below), the format and the resolved English canonical, so a refresh or deploy can never
# serve an answer from older data. QA runs on several llm-lane threads at once, hence the lock; two
# threads missing on the same key both resolve it, which is harmless (same answer).
MODAL_CACHE_MAX = 320
_MODAL_CACHE: OrderedDict[tuple, Any] = OrderedDict()
_MODAL_LOCK = threading.Lock()
_MODAL_SNAPSHOT: dict[str, str | None] = {"seen": None}
# Everything a modal set is computed from lives at the top level of these directories: the meta's
# current.json and season panels, the real-team library (repset honours CHAMP_TEAM_DATA), and the dex
# (names, Mega forms, abilities).
_META_DATA_REL = "pokemon-champions-meta/data"
_TEAM_DATA_REL = "pokemon-champions-team/data/teams"
_DEX_DATA_REL = "pokemon-champions-dex/data"


def _snapshot_identity() -> str:
    """Identity of the skill data a modal set comes from: the RESOLVED skills root plus the name,
    mtime and size of every file in the data directories. A deployed host reaches its skills through
    `current -> releases/<deploymentId>`, so a release switch changes the root even before the restart
    that follows it; a refresh in a dev checkout rewrites the files in place. A stat sweep, not a content
    hash: ~50 entries, about a millisecond, once per tool call. Any doubt reads as a different snapshot
    (a miss), never as the same one."""
    from ..paths import SKILLS_ROOT
    dirs = (SKILLS_ROOT / _META_DATA_REL,
            os.environ.get("CHAMP_TEAM_DATA") or SKILLS_ROOT / _TEAM_DATA_REL,
            SKILLS_ROOT / _DEX_DATA_REL)
    h = hashlib.sha256(os.path.realpath(SKILLS_ROOT).encode("utf-8"))
    for d in dirs:
        stats: list[tuple[str, int, int]] = []
        try:
            with os.scandir(d) as entries:
                for e in entries:
                    if e.is_file():
                        st = e.stat()
                        # SQLite's shared reader index changes while the same database
                        # is merely read. It contains no battle facts. An empty WAL is
                        # likewise bookkeeping; a non-empty WAL CAN carry real writes.
                        if e.name.endswith(".sqlite-shm") or (e.name.endswith(".sqlite-wal") and st.st_size == 0):
                            continue
                        stats.append((e.name, st.st_mtime_ns, st.st_size))
        except OSError:
            stats = [("<unreadable>", 0, 0)]
        h.update(f"\0{os.path.realpath(d)}\0{sorted(stats)!r}".encode("utf-8"))
    return h.hexdigest()[:16]


def _modal_snapshot(pool: Any) -> str:
    """The current data identity. On a change every cached set is dropped AND the pool's idle
    resident workers are recycled: the meta worker parses each panel file once per process
    (meta_query's lru_cache), so after an in-place refresh it keeps answering from the old panels,
    and this cache would pin that stale answer under the NEW identity long after the worker is
    reaped. (A deployed host never gets here: every release switch restarts the process.)"""
    snapshot = _snapshot_identity()
    with _MODAL_LOCK:
        previous = _MODAL_SNAPSHOT["seen"]
        if previous != snapshot:
            _MODAL_CACHE.clear()
            _MODAL_SNAPSHOT["seen"] = snapshot
    if previous is not None and previous != snapshot and hasattr(pool, "reap_idle"):
        pool.reap_idle(0.0)
    return snapshot


def _modal_combatant(pool: Any, fmt: str, name: str, timeout: float,
                     budget: float | None = None,
                     snapshot: str | None = None) -> tuple[dict, str]:
    """`_resolve_modal` through the snapshot-keyed cache. A caller resolving a whole field passes the
    `snapshot` it took once. Only definitive answers are kept; every caller gets its own copy of the
    combatant (calc_damage writes item overrides into it)."""
    key = (snapshot or _modal_snapshot(pool), fmt, name)
    hit = _cache_get(key)
    if hit is None:
        combatant, provenance, definitive = _resolve_modal(pool, fmt, name, timeout, budget)
        if not definitive:
            return combatant, provenance
        hit = _cache_put(key, (combatant, provenance))
    return copy.deepcopy(hit[0]), hit[1]


def _named_combatant(pool: Any, fmt: str, name: str, timeout: float,
                     budget: float | None = None, snapshot: str | None = None) -> tuple[dict, str]:
    """A directly named species stays in that form. Ranked FIELD rows still use modal battle forms.

    When usage is dominated by a Mega Stone, fetch a joint non-Mega archetype instead of merely
    removing that stone: its nature/SP may belong to a completely different special-attacking Mega.
    Cache the form-specific choice; never cache a failed representative-set read.
    """
    snapshot = snapshot or _modal_snapshot(pool)
    key = (snapshot, "named", fmt, name)
    hit = _cache_get(key)
    if hit is not None:
        return copy.deepcopy(hit[0]), hit[1]
    card = pool.request_json("dex", ["pokemon", name, "--format", "json"], timeout=timeout)
    if not isinstance(card, dict) or card.get("error") or card.get("ok") is False:
        raise calc_scenario.ScenarioError(json.dumps(_english_only(card), ensure_ascii=False))
    combatant, src = _modal_combatant(pool, fmt, name, timeout, budget, snapshot)
    if card.get("is_mega"):
        combatant["name"] = card["name"]
        combatant["item"] = card["required_item"]
        if combatant.get("ability") not in card["abilities"]:
            combatant["ability"] = card["abilities"][0]
        return combatant, src
    stones = _stones(card)
    if combatant.get("item") not in stones and combatant["name"] == card["name"]:
        return combatant, src
    # A stone-dominated species needs its OWN joint build. This is bounded and cold only once
    # per data snapshot; it never ranges over the full ranking.
    neutral = {"name": card["name"], "ability": card["abilities"][0], "nature": "Serious",
               "sps": {k: 0 for k in _SPREAD_KEYS}}
    try:
        doc = pool.request_json("team", ["repset", name, "--game-format", fmt,
                                         "--max-clusters", "12", "--format", "json"],
                                timeout=_repset_budget(timeout, budget))
    except Exception:
        doc = None
    if not isinstance(doc, dict) or doc.get("error") or not isinstance(doc.get("archetypes"), list):
        return neutral, "non-Mega set unavailable — neutral nature, zero SP, no item (not cached)"
    arch = next((a for a in doc["archetypes"] if isinstance(a, dict)
                 and a.get("species") == card["name"] and a.get("item") not in stones
                 and a.get("ability") in card["abilities"]), None)
    if arch:
        combatant = {"name": card["name"], **{k: arch[k] for k in ("item", "ability", "nature") if arch.get(k)}}
        sps = spread_from_sps(arch.get("sps"))
        if sps:
            combatant["sps"] = {k: sps.get(k, 0) for k in _SPREAD_KEYS}
        src = "real-team representative set (non-Mega only)"
    else:
        combatant = neutral
        src = "no non-Mega real-team sample — neutral nature, zero SP, no item"
    _cache_put(key, (combatant, src))
    return copy.deepcopy(combatant), src


def _cache_get(key: tuple) -> Any:
    with _MODAL_LOCK:
        hit = _MODAL_CACHE.get(key)
        if hit is not None:
            _MODAL_CACHE.move_to_end(key)
    return hit


def _cache_put(key: tuple, value: Any) -> Any:
    """Keep a DEFINITIVE answer (callers decide that) and evict the least recently used past the bound.
    Values are never handed out for mutation: callers copy, or only read."""
    with _MODAL_LOCK:
        _MODAL_CACHE[key] = value
        _MODAL_CACHE.move_to_end(key)
        while len(_MODAL_CACHE) > MODAL_CACHE_MAX:
            _MODAL_CACHE.popitem(last=False)
    return value


def _dex_cards(pool: Any, names: Any, timeout: float) -> dict[str, dict]:
    """Dex pokemon cards for `names`, one batch call; a name the dex refuses is simply absent."""
    names = sorted({n for n in names if n})
    if not names:
        return {}
    cards = pool.request_json("dex", ["batch", "pokemon", *names, "--format", "json"],
                              timeout=timeout)
    return {n: c for n, c in zip(names, cards if isinstance(cards, list) else [])
            if isinstance(c, dict) and not c.get("error") and c.get("ok") is not False}


def _stones(card: dict | None) -> dict[str, str]:
    """Mega Stone -> the Mega form this roster card turns into (its dex `mega_forms`)."""
    return {str(f["required_item"]): str(f["name"]) for f in (card or {}).get("mega_forms") or []
            if isinstance(f, dict) and f.get("name") and f.get("required_item")}


def _battle_forms(pool: Any, sides: list[tuple[dict, str]], timeout: float,
                  cards: dict[str, dict] | None = None) -> list[tuple[dict, str]]:
    """Each speed combatant in the form it battles as. The ranking and the usage modes key a Mega by
    its base species, so the modal Garchomp is `Garchomp @ Garchompite Z` — and the speed engine
    prices exactly the species it is given: 154 as base Garchomp, where the battle runs at Mega
    Garchomp Z's 203. Same rule as the team skill (mega.py): the roster card's dex `mega_forms`
    decides stone -> form (X/Y/Z stones apart, Floette-Eternal's Floettite included), and a pre-Mega
    ability gives way to the form's own. A dex failure raises: silently pricing the base form is the
    wrong answer this exists to prevent. `cards` may carry cards the caller already holds."""
    holders = {c["name"] for c, _ in sides if c.get("item")}
    if not holders:
        return sides
    cards = dict(cards or {})
    cards.update(_dex_cards(pool, holders - set(cards), timeout))
    forms = {(h, stone): form for h in holders for stone, form in _stones(cards.get(h)).items()}
    used = {forms[(c["name"], c["item"])] for c, _ in sides if (c["name"], c.get("item")) in forms}
    abilities = {f: list(cards[f].get("abilities") or []) for f in used if f in cards}
    abilities.update(_form_abilities(pool, sorted(used - set(abilities)), timeout))
    out = []
    for combatant, src in sides:
        form = forms.get((combatant["name"], combatant.get("item")))
        if form:
            combatant = {**combatant, "name": form}
            own = abilities.get(form) or []
            if own and combatant.get("ability") not in own:
                combatant["ability"] = own[0]
        out.append((combatant, src))
    return out


# --- real-team speed data (speed_ladder) --------------------------------------------------------
# The ladder compares most-used set with most-used set. What one modal set cannot say is the ASKED
# pokemon's speed range, or how dependably an opponent's most-used set beats it: that needs the builds
# real teams play. The team skill exposes joint builds (nature + Spe SP + item on one row) only through
# `search`, which returns whole raw teams, so that read is for the asked pokemon alone (one team.py
# run). An opponent is then "reliably faster" by SHARE: its most-used set outspeeds at least
# SPEED_RELIABLE of those observed builds. Ranging every opponent the same way would read whole raw
# teams for the field (~110 MB / ~37 s for a doubles top 20).
#
# Opponents' OWN ranges are opt-in (`opponent_ranges`) and come from `repset` archetypes instead: each
# (item, ability) cluster's speed_profile gives its lowest and highest Spe SP and the natures seen,
# marginal within the cluster, read as an ENVELOPE (lowest SP with its slowest nature .. highest with
# its fastest), never narrower than the builds really played. One more team session (~1.5 s singles,
# ~5 s doubles cold on a dev box), which is why it is not the default.
SPEED_RANGE_MIN_ROWS = 5         # observed rows with a Spe SP below which no distribution is stated
SPEED_RANGE_CLUSTERS = 6         # archetypes read per library form (repset's own default is 3)
SPEED_JOINT_TEAM_LIMIT = 1500    # raw teams read for the asked pokemon (a partial read says so)
# A team.py read here may use at most this, and at most half of what the QA deadline has left: the
# modal ladder must still reach the model with time to answer, with or without the real-team data.
SPEED_RANGE_TIMEOUT = 30.0
SPEED_RELIABLE = 0.90            # share of the asked pokemon's observed builds: "reliably" faster/slower
SPEED_USUAL = 0.60               # ... "usually" faster/slower
SPEED_USUAL_TIE = 0.50           # share that ties: "usually ties"
_SPEED_NATURE = {-1: "Brave", 0: "Serious", 1: "Timid"}    # stand-ins for -Spe / neutral / +Spe


@lru_cache(maxsize=1)
def _nature_speed_effects() -> dict[str, tuple[str, int]]:
    """Every dex nature name and alias, lower-cased -> (canonical, Speed effect -1/0/+1). Real-team rows
    carry natures as their source typed them ('timid', 'Modesto', 'mid', 've'); only an exact dex name
    or alias counts and the rest are dropped and counted — reading 'mid' as Mild (neutral) or Timid
    (+Spe) would be a guess that moves a range edge."""
    from .. import mappers
    conn = mappers._conn()
    effect = {str(r[0]): (1 if r[1] == "spe" else -1 if r[2] == "spe" else 0)
              for r in conn.execute("select canonical, up_stat, down_stat from natures")}
    out = {name.lower(): (name, e) for name, e in effect.items()}
    for alias, canonical in conn.execute(
            "select alias, canonical from aliases where kind = 'nature'"):
        if alias and canonical in effect:
            out.setdefault(str(alias).strip().lower(), (canonical, effect[canonical]))
    return out


def _speed_share(dist: list[list[int]], s: int) -> tuple[str, list[int]]:
    """An opponent's most-used-set speed `s` against the asked pokemon's observed builds
    ([[speed, rows]...]): its label and [% of those builds it outspeeds, % it ties]."""
    n = sum(k for _v, k in dist)
    below = sum(k for v, k in dist if v < s)
    tie = sum(k for v, k in dist if v == s)
    above = n - below - tie
    if tie >= SPEED_USUAL_TIE * n:
        label = "usually ties"
    elif below >= SPEED_RELIABLE * n:
        label = "reliably faster"
    elif below >= SPEED_USUAL * n:
        label = "usually faster"
    elif above >= SPEED_RELIABLE * n:
        label = "reliably slower"
    elif above >= SPEED_USUAL * n:
        label = "usually slower"
    else:
        label = "depends on build"
    return label, [round(100 * below / n), round(100 * tie / n)]


def _range_relation(r: list | None, mine: list | None) -> str:
    """Opt-in range comparison: an opponent's [slowest, fastest] against the asked pokemon's."""
    if not r or not mine:
        return "no range"
    if r[0] > mine[1]:
        return "whole range faster"
    if r[1] < mine[0]:
        return "whole range slower"
    if r[0] == r[1] == mine[0] == mine[1]:
        return "always ties"
    if r[0] == mine[1]:
        return "faster or tie"
    if r[1] == mine[0]:
        return "slower or tie"
    return "ranges overlap"


def _team_session(pool: Any, ops: list[dict], timeout: float) -> list:
    """Run team ops in ONE team.py process via inline stdin (hits resident pool when enabled)."""
    spec_json = json.dumps(ops, ensure_ascii=False, separators=(",", ":"))
    out = pool.request_json("team", ["session", "--spec", "-"], spec_json, timeout)
    return out if isinstance(out, list) else []


def _op_result(entry: Any, key: str) -> dict | None:
    doc = entry.get("result") if isinstance(entry, dict) and entry.get("rc") == 0 else None
    return doc if isinstance(doc, dict) and not doc.get("error") and isinstance(
        doc.get(key), list) else None


def _envelope(species: str, results: dict, cards: dict, effects: dict) -> dict | None:
    """Every real-team archetype of `species` across its library forms, each in its battle form, as
    envelope points. Singles files a registered Mega under its own name, so those pools are added;
    doubles stores base + stone, which repset answers by narrowing the base pool (`item_filter`), so
    those rows are already in it. None when any read failed (not definitive)."""
    stones = _stones(cards.get(species))
    clusters, pool_rows = [], 0
    for query in [species, *stones.values()]:
        doc = _op_result(results.get(("repset", query)), "archetypes")
        if doc is None:
            return None
        if query != species and (doc.get("query") or {}).get("item_filter"):
            continue
        arches = [a for a in doc["archetypes"] if isinstance(a, dict)]
        pool_rows += int(arches[0].get("species_sample") or 0) if arches else 0
        for a in arches:
            prof = a.get("speed_profile") or {}
            lo, hi, n = prof.get("min_spe_sp"), prof.get("max_spe_sp"), prof.get("sample")
            if not (isinstance(lo, int) and isinstance(hi, int) and isinstance(n, int) and n > 0):
                continue
            item = (a.get("cluster") or {}).get("item") or None
            form = query if query != species else stones.get(item or "", species)
            hits = [effects.get(str(raw).strip().lower()) for raw in prof.get("natures") or []]
            classes = {h[1] for h in hits if h} or {-1, 1}     # no usable nature: both extremes
            clusters.append({"form": form, "n": n, "unresolved": hits.count(None),
                             "rows": float(a.get("coverage") or 0) * int(a.get("species_sample") or 0),
                             "lo": (form, _SPEED_NATURE[min(classes)], lo, item),
                             "hi": (form, _SPEED_NATURE[max(classes)], hi, item)})
    return {"clusters": clusters, "pool": pool_rows}


def _observed(doc: Any, form: str, base: str, cards: dict, effects: dict) -> dict | None:
    """The asked form's real-team rows that record a Spe SP, as (nature, spe SP, item) -> rows, from a
    `team search` answer. None for anything but a well-formed answer."""
    if not (isinstance(doc, dict) and not doc.get("error") and doc.get("ok") is not False
            and isinstance(doc.get("teams"), list)):
        return None
    combos: Counter = Counter()
    unresolved = 0
    for team in doc["teams"]:
        for m in (team.get("pokemon") or []) if isinstance(team, dict) else []:
            sp, item = (m.get("species"), m.get("item") or None) if isinstance(m, dict) else (None, None)
            if sp not in (form, base):
                continue
            row_form = sp if (cards.get(sp) or {}).get("is_mega") else _stones(
                cards.get(sp)).get(item or "", sp)
            spe = (m.get("spread") or {}).get("spe")
            if row_form != form or not isinstance(spe, int):
                continue
            hit = effects.get(str(m.get("nature") or "").strip().lower())
            if hit is None:
                unresolved += 1
            else:
                combos[(hit[0], spe, item)] += 1
    return {"combos": combos, "unresolved": unresolved, "read": len(doc["teams"]),
            "matched": max(len(doc["teams"]), int(doc.get("match_count") or 0))}


def _speed_points(pool: Any, points: dict[tuple, int], timeout: float) -> list:
    """Final speed of every (form, nature, spe SP, item) point, one speedline batch; None per failure."""
    if not points:
        return []
    items = [{"name": form, "nature": nature, "sps": {"spe": spe}, **({"item": item} if item else {})}
             for (form, nature, spe, item) in points]
    try:
        doc = pool.request_json("speedline", ["batch"], json.dumps(items, ensure_ascii=False),
                                timeout=timeout)
    except Exception:
        return [None] * len(points)
    doc = doc if isinstance(doc, list) else []
    return [r.get("finalSpeed") if isinstance(r, dict) and not r.get("error") else None
            for r in doc] + [None] * (len(points) - len(doc))


def _envelope_record(clusters: list[dict], pool_rows: int, speeds: list,
                     points: dict) -> dict | None:
    n = sum(c["n"] for c in clusters)
    rec: dict[str, Any] = {"n": n}
    if pool_rows:
        rec["cov"] = round(100 * sum(c["rows"] for c in clusters) / pool_rows)
    if sum(c["unresolved"] for c in clusters):
        rec["unresolved"] = sum(c["unresolved"] for c in clusters)
    if n < SPEED_RANGE_MIN_ROWS:
        return rec
    lows = [speeds[points[c["lo"]]] for c in clusters]
    highs = [speeds[points[c["hi"]]] for c in clusters]
    if None in lows or None in highs:
        return None
    rec["r"] = [min(lows), max(highs)]
    return rec


def _asked_distribution(pool: Any, fmt: str, form: str, cards: dict, timeout: float,
                        read_timeout: float, snapshot: str) -> dict | None:
    """The asked form's observed real-team speeds through the snapshot cache: one `team search` (rows
    of that form only, the stone narrowing a Mega's read) and one speedline batch over its distinct
    builds. Record {n: rows with a Spe SP, read/matched: teams, unresolved?, dist?: [[speed, rows]...]
    ascending, present from SPEED_RANGE_MIN_ROWS rows}. None when a read failed; nothing is cached."""
    key = (snapshot, fmt, "speed-dist-of", form)
    hit = _cache_get(key)
    if hit is not None:
        return hit
    card = cards.get(form) or {}
    base = str(card.get("base_species") or form) if card.get("is_mega") else form
    stone = card.get("required_item") if card.get("is_mega") else None
    query = json.dumps([{"species": form, **({"item": stone} if stone else {})}], ensure_ascii=False)
    try:
        doc = pool.request_json("team", ["search", "--query", query, "--game-format", fmt, "--limit",
                                         str(SPEED_JOINT_TEAM_LIMIT), "--format", "json"],
                                None, read_timeout)
    except Exception:
        return None
    observed = _observed(doc, form, base, cards, _nature_speed_effects())
    if observed is None:
        return None
    combos = observed["combos"]
    rec: dict[str, Any] = {"n": sum(combos.values()), "read": observed["read"],
                           "matched": observed["matched"]}
    if observed["unresolved"]:
        rec["unresolved"] = observed["unresolved"]
    if rec["n"] >= SPEED_RANGE_MIN_ROWS:
        points = {(form, *combo): i for i, combo in enumerate(combos)}
        speeds = _speed_points(pool, points, timeout)
        by_speed: Counter = Counter()
        for combo, k in combos.items():
            by_speed[speeds[points[(form, *combo)]]] += k
        if None in by_speed:
            return None
        rec["dist"] = sorted([s, k] for s, k in by_speed.items())
    return _cache_put(key, rec)


def _field_ranges(pool: Any, fmt: str, field: list[str], cards: dict, timeout: float,
                  session_timeout: float, snapshot: str) -> dict[str, dict | None]:
    """Opt-in: {field species: envelope record} through the snapshot cache. Misses cost ONE team session
    (repset per library form of every missing species) and ONE speedline batch; a failed read caches
    nothing. Record {r?: [slowest, fastest], n: rows with a Spe SP, cov?: % of the species' real-team
    rows in the archetypes used, unresolved?}."""
    found = {sp: _cache_get((snapshot, fmt, "speed-range", sp)) for sp in field}
    missing = [sp for sp in field if found[sp] is None]
    if not missing:
        return found
    ops: list[dict] = []
    keys: list[tuple[str, str]] = []
    for sp in missing:
        for q in [sp, *_stones(cards.get(sp)).values()]:
            if ("repset", q) not in keys:
                keys.append(("repset", q))
                ops.append({"op": "repset", "species": q, "game_format": fmt,
                            "max_clusters": SPEED_RANGE_CLUSTERS})
    try:
        results = dict(zip(keys, _team_session(pool, ops, session_timeout)))
    except Exception:
        return found
    effects = _nature_speed_effects()
    envelopes = {sp: _envelope(sp, results, cards, effects) for sp in missing}
    points: dict[tuple, int] = {}
    for env in envelopes.values():
        for c in (env or {}).get("clusters", []):
            points.setdefault(c["lo"], len(points))
            points.setdefault(c["hi"], len(points))
    speeds = _speed_points(pool, points, timeout)
    for sp, env in envelopes.items():
        rec = _envelope_record(env["clusters"], env["pool"], speeds, points) if env else None
        if rec is not None:
            found[sp] = _cache_put((snapshot, fmt, "speed-range", sp), rec)
    return found


def _ladder_note(name: str, has_dist: bool, opponent_ranges: bool, stated: bool = False,
                 conditions: dict | None = None) -> str:
    """What every field of the ladder means — the model reads this, so it must be exact."""
    parts = ["s = final speed of an opponent's most-used set (set = nature, Spe SP, item; a Mega Stone "
             "holder as its Mega form, once Mega Evolved); finalSpeed/set = mine. outspeedsMe/ties/"
             "slowerThanMe compare the most-used sets; a tie is NOT faster."]
    if has_dist:
        rel, usual, tie = (f"{SPEED_RELIABLE:.0%}", f"{SPEED_USUAL:.0%}", f"{SPEED_USUAL_TIE:.0%}")
        parts.append(
            f"speedRange = {name}'s final speeds over its observed real-team builds (rows recording "
            f"nature + Spe SP + item; common = [speed, rows]). p = [% of those {name} builds this s "
            f"outspeeds, % it ties]; the rest outspeed it. rel: 'reliably faster' = this most-used set "
            f"outspeeds >={rel} of the observed {name} builds; 'usually faster' >={usual}; 'reliably "
            f"slower'/'usually slower' = >={rel}/>={usual} of them outspeed it; 'usually ties' = "
            f">={tie} tie; otherwise 'depends on build'. Opponents' own builds vary"
            + (" and are ranged in r, separately." if opponent_ranges
               else " and are not ranged unless opponent_ranges is set."))
    elif conditions:
        parts.append("rel = 'under stated conditions': the most-used sets are compared under the stated "
                     "battle conditions; shares of observed builds do not apply.")
    elif stated:
        parts.append("rel = 'vs stated build': mine is the build the question states (set), compared "
                     "exactly; no share of observed builds applies.")
    else:
        parts.append("rel = 'modal only': with no observed distribution of mine (speedRange says why), "
                     "only the most-used sets are compared.")
    if opponent_ranges:
        parts.append("r = an opponent's [slowest, fastest] over its real-team builds: per item/ability "
                     "archetype, its lowest Spe SP with its slowest nature up to its highest with its "
                     "fastest, each in its battle form, so possibly wider than any team plays; s comes "
                     "from usage data and can sit outside r; cov = % of its real-team rows those "
                     "archetypes hold. rr compares r with speedRange: whole range faster/slower, "
                     "faster or tie, slower or tie, ranges overlap, no range.")
    if conditions:
        applied = [f"{conditions[k]} {k}" for k in ("weather", "terrain") if conditions.get(k)]
        if applied:
            parts.append(f"Applied to every row: {' and '.join(applied)}, including speed abilities such as "
                         "Swift Swim, Chlorophyll, Sand Rush, Slush Rush and Surge Surfer.")
        if conditions.get("tailwind"):
            side = {"mine": "my side only", "opponents": "every opponent's side", "both": "both sides"}
            parts.append(f"Tailwind doubles speed on {side[conditions['tailwind']]}.")
        if conditions.get("trickRoom"):
            parts.append("Trick Room: the slower Pokemon moves first, so movesBeforeMe are the slower rows and "
                         "movesAfterMe the faster ones; a speed tie stays random.")
        parts.append("Not modelled for the field: paralysis, stat boosts and Unburden.")
    else:
        parts.append("Not modelled for the field: Tailwind, Trick Room, weather/terrain/Unburden speed "
                     "abilities, paralysis, stat boosts (pass tailwind / weather / terrain / trick_room; "
                     "calc_speed models the rest for two named pokemon).")
    return " ".join(parts)


LADDER_TAILWIND = ("mine", "opponents", "both")


def _ladder_conditions(args: dict) -> dict:
    """The battle conditions a speed-ladder question states; {} = plain most-used sets."""
    weather = str(args.get("weather") or "").strip().lower()
    terrain = str(args.get("terrain") or "").strip().lower()
    tailwind = args.get("tailwind")
    if (weather and weather not in calc_scenario.WEATHERS) or (terrain and terrain not in calc_scenario.TERRAINS) \
            or (tailwind not in (None, "", *LADDER_TAILWIND)):
        raise calc_scenario.ScenarioError(f"weather is one of {', '.join(calc_scenario.WEATHERS)}; terrain one of "
                                          f"{', '.join(calc_scenario.TERRAINS)}; tailwind one of "
                                          f"{', '.join(LADDER_TAILWIND)}")
    out: dict[str, Any] = {}
    if weather:
        out["weather"] = calc_scenario.WEATHERS[weather]
    if terrain:
        out["terrain"] = calc_scenario.TERRAINS[terrain]
    if tailwind:
        out["tailwind"] = tailwind
    if args.get("trick_room") is True:
        out["trickRoom"] = True
    return out


def _ladder_field(conditions: dict, mine: bool) -> dict | None:
    field = {k: conditions[k] for k in ("weather", "terrain") if conditions.get(k)}
    if conditions.get("tailwind") in ("both", "mine" if mine else "opponents"):
        field["tailwind"] = True
    return field or None


def _speed_input(combatant: dict, field: dict | None = None) -> dict:
    """One speedline input. An absent Spe SP stays absent (the engine's own default), as before."""
    item: dict[str, Any] = {"name": combatant["name"]}
    if combatant.get("nature"):
        item["nature"] = combatant["nature"]
    spe = (combatant.get("sps") or {}).get("spe")
    if spe is not None:
        item["sps"] = {"spe": spe}
    for k in ("item", "ability"):
        if combatant.get(k):
            item[k] = combatant[k]
    if (combatant.get("boosts") or {}).get("spe"):
        item["boosts"] = {"spe": combatant["boosts"]["spe"]}
    if combatant.get("status") and combatant["status"] != "Healthy":
        item["status"] = combatant["status"]
    if field:
        item["field"] = dict(field)
    return item


def _set_text(nature: Any, spe: Any, item: Any) -> str:
    return " ".join(str(x) for x in (nature or "neutral", spe or 0, item) if x is not None)


def _ladder_doc(fmt: str, rows: list[tuple[str, dict, str]], asked: dict | None,
                ranges: dict[str, dict | None], opponent_ranges: bool = False, stated: bool = False,
                conditions: dict | None = None) -> dict:
    """The model-facing ladder: the asked pokemon's most-used set and observed speed distribution, then
    the field split by most-used-set speed, each row labelled by the share of the asked pokemon's
    observed builds it outspeeds (and, opted in, its own range). Past the tool-result budget the
    slowest rows keep only name and speed (`moreSlower`)."""
    _sp, mine, mine_src = rows[0]
    dist = (asked or {}).get("dist")
    mine_r = [dist[0][0], dist[-1][0]] if dist else None
    if dist:
        speed_range: dict[str, Any] = {
            "min": mine_r[0], "max": mine_r[1], "rows": asked["n"],
            "common": [[v, k] for v, k in sorted(dist, key=lambda e: (-e[1], -e[0]))[:3]]}
        if asked["read"] < asked["matched"]:
            speed_range["teams"] = (f"first {asked['read']} of {asked['matched']} matching teams "
                                    f"read (older season first)")
        if asked.get("unresolved"):
            speed_range["droppedNatures"] = asked["unresolved"]
    elif asked is not None:
        speed_range = {"none": f"only {asked['n']} real-team rows of {mine['n']} record a Spe SP "
                               f"(a distribution needs {SPEED_RANGE_MIN_ROWS})"}
    elif conditions:
        speed_range = {"none": "battle conditions are stated; the most-used sets are compared under them"}
    elif stated:
        speed_range = {"none": "the question states this build; it is compared as stated"}
    else:
        speed_range = {"none": "real-team speed data unavailable for this answer"}
    field = []
    for sp, row, src in rows[1:]:
        if row.get("s") is None:
            continue
        row = dict(row)
        if dist:
            row["rel"], row["p"] = _speed_share(dist, row["s"])
        else:
            row["rel"] = "under stated conditions" if conditions else "vs stated build" if stated else "modal only"
        if opponent_ranges:
            rng = ranges.get(sp) or {}
            if rng.get("r"):
                row["r"] = rng["r"]
            if rng.get("cov") is not None:
                row["cov"] = rng["cov"]
            row["rr"] = _range_relation(rng.get("r"), mine_r)
        if src != "most-used set (usage modes)":
            row["b"] = "real-team" if src.startswith("real-team") else "default"
        field.append(row)
    field.sort(key=lambda r: -r["s"])
    base = mine.get("s")
    out: dict[str, Any] = {
        "pokemon": mine["n"], "format": fmt, "finalSpeed": base, "set": mine["set"],
        "basis": mine_src, "speedRange": speed_range,
        "note": _ladder_note(mine["n"], bool(dist), opponent_ranges, stated, conditions),
        "outspeedsMe": [r for r in field if base is not None and r["s"] > base],
        "ties": [r for r in field if base is not None and r["s"] == base],
        "slowerThanMe": [r for r in field if base is not None and r["s"] < base],
    }

    def fits() -> bool:
        return len(json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8")) <= QA_TOOL_RESULT_CHARS

    if not fits():
        out["note"] += (" moreSlower = further members slower at s, as 'name s'; their detail is "
                        "dropped for space.")
        out["moreSlower"] = []
        while not fits() and len(out["slowerThanMe"]) > 3:
            r = out["slowerThanMe"].pop()
            out["moreSlower"].insert(0, f"{r['n']} {r['s']}")
    if conditions:
        out = {**{k: v for k, v in out.items() if k not in ("outspeedsMe", "ties", "slowerThanMe", "moreSlower")},
               "conditions": conditions,
               **({"movesBeforeMe": out["slowerThanMe"], "ties": out["ties"], "movesAfterMe": out["outspeedsMe"]}
                  if conditions.get("trickRoom") else
                  {"outspeedsMe": out["outspeedsMe"], "ties": out["ties"], "slowerThanMe": out["slowerThanMe"]}),
               **({"moreSlower": out["moreSlower"]} if "moreSlower" in out else {})}
    return out


_STAT_BOUND = re.compile(r"(hp|atk|def|spa|spd|spe)(>=|<=|>|<|=)(\d{1,3})")
# A full list is handed to the model only while it stays well inside the answer budget
# (QA_MAX_ANSWER_TOKENS): an English canonical name costs one to three tokens, so sixty names plus
# the sentence around them is a few hundred. Past that the model gets the count and a sample, and is
# told to say so — a longer list would be cut off mid-name by the token cap, not finished.
DEX_FIND_FULL_LIST_MAX = 60
DEX_FIND_SAMPLE = 40
DEX_FIND_MEGA_SAMPLE = 10


def _dex_find(pool: Any, args: dict, timeout: float) -> tuple[tuple[str, str, dict] | None, str]:
    """Reverse search: all conditions at once, one dex call. Names are resolved first (typo
    tolerant); `find` itself is exact. The answer is a name list, which the generic clip would cut
    at twelve entries — so it is built compactly here, base forms and Mega forms apart."""
    def names(value: Any, cap: int) -> list[str]:
        items = value if isinstance(value, list) else [value] if isinstance(value, str) else []
        return [n for n in (_clean_name(item) for item in items[:cap]) if n]

    moves = [_resolve_query(pool, move, "move", timeout) for move in names(args.get("moves"), 4)]
    abilities = [_resolve_query(pool, a, "ability", timeout) for a in names(args.get("ability"), 1)]
    types = names(args.get("types"), 2)
    stats = [str(bound).replace(" ", "").lower() for bound in (args.get("stats") or [])[:3]
             if isinstance(bound, str)]
    if any(not _STAT_BOUND.fullmatch(bound) for bound in stats):
        return None, json.dumps({"error": "stats must look like 'spe>=100'"})
    conditions = ([("move", m) for m in moves] + [("type", t) for t in types]
                  + [("ability", a) for a in abilities] + [("stat", b) for b in stats])
    if not conditions:
        return None, json.dumps({"error": "dex_find needs at least one condition"})
    argv = ["find"]
    for field, value in conditions:
        argv += [field, value]
    doc = pool.request_json("dex", [*argv, "--format", "json"], timeout=timeout)
    results = doc.get("results") if isinstance(doc, dict) else None
    label = " + ".join(value for _field, value in conditions)
    trace = ("dex.find", f"dex find {label}", {"conditions": label})
    if not isinstance(results, list):
        return trace, clip_json(doc)
    found = [r for r in results if isinstance(r, dict) and r.get("name")]
    base = [r["name"] for r in found if not r.get("is_mega")]
    mega = [r["name"] for r in found if r.get("is_mega")]
    out: dict[str, Any] = {"conditions": [f"{f} {v}" for f, v in conditions], "count": len(found)}
    if len(found) <= DEX_FIND_FULL_LIST_MAX:
        out.update({"pokemon": base, "megaForms": mega})
    else:
        out.update({"pokemonSample": base[:DEX_FIND_SAMPLE], "megaFormsSample": mega[:DEX_FIND_MEGA_SAMPLE],
                    "note": f"{len(found)} matches are too many to list in one answer: give the total, "
                            "name a few examples from the sample, and suggest narrowing the search "
                            "by type, ability or a base-stat bound."})
    unresolved = doc.get("unresolved_conditions") if isinstance(doc, dict) else None
    if unresolved:
        out["unresolved"] = unresolved
    return trace, json.dumps(out, ensure_ascii=False)


# Usage results reach the model with ENGLISH CANONICAL names only, in a compact shape. A zh/ja
# name in a tool result comes back in the answer as "Sitrus Berry (文柚果)", and the page — which
# localizes every canonical itself (design §2.1) — then shows the same item twice. Compact also
# means every panel fits the byte budget: the raw detail is ~6 kB, so the generic clip silently
# dropped partners and SP spreads, and the generic list cap cut a top-50 ranking to 12 rows.
DETAIL_DEPTH = {"moves": 10, "items": 8, "abilities": 3, "natures": 5, "partners": 10,
                "spreads": 5}
_LOCAL_NAME_KEYS = frozenset(("display_name", "display_name_ja", "name_zh", "name_ja",
                              "nameZh", "nameJa"))


def _english_only(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _english_only(v) for k, v in node.items() if k not in _LOCAL_NAME_KEYS}
    if isinstance(node, list):
        return [_english_only(v) for v in node]
    return node


def _compact_detail(raw: Any) -> Any:
    from .. import mappers
    if not isinstance(raw, dict) or raw.get("error") or "panels" not in raw:
        return raw
    try:
        dto = mappers.map_detail(raw)
    except Exception:
        return _english_only(raw)
    panels = dto.get("panels") or {}
    out: dict[str, Any] = {"pokemon": dto.get("name"), "format": dto.get("format"),
                           "season": dto.get("season"), "rule": dto.get("rule"),
                           "rank": dto.get("rank")}
    for panel, depth in DETAIL_DEPTH.items():
        rows = (panels.get(panel) or [])[:depth]
        if panel == "partners":
            out[panel] = [r.get("name") for r in rows]
        elif panel == "spreads":
            out[panel] = [{"sps": r.get("spread"), "pct": r.get("percentage")} for r in rows]
        else:
            out[panel] = [{"name": r.get("name"), "pct": r.get("percentage")} for r in rows]
    out["partners_order"] = "most frequent teammate first; no share is published"
    return out


def _compact_ranking(raw: Any) -> Any:
    if not isinstance(raw, dict) or not isinstance(raw.get("rows"), list):
        return raw
    return {"season": raw.get("season"), "rule": raw.get("rule"), "format": raw.get("format"),
            "rows": [{"rank": r.get("rank"), "name": r.get("pokemon_en") or r.get("name")}
                     for r in raw["rows"] if isinstance(r, dict)]}


# A miss must END the search for that entity. Without saying why it missed, models spend every
# remaining tool round re-asking under other spellings and languages (seen live: Flutter Mane in
# en/zh/ja, a Mega form under three names) and reach the forced-final round still wanting a tool.
NOT_IN_DEX = ("no Pokemon in the Champions battle dex matches this name; the lookup already tried zh/ja/en "
              "names, registered nicknames and minor typos, so other spellings will not find it. A full "
              "official Pokemon name that is not found is not available under the current ruleset; a "
              "nickname or abbreviation was simply not recognized, so ask for the official name")
NO_USAGE = ("in the battle dex but has no usage data in this format this season (outside the "
            "tracked ranking)")


def _not_found(doc: Any) -> bool:
    return (isinstance(doc, dict) and doc.get("ok") is False
            and (doc.get("error") or {}).get("code") == "not_found")


def _meta_detail(pool: Any, fmt: str, name: str, timeout: float, season: list[str] | None = None) -> Any:
    """Usage detail, or a miss that says which kind of miss it is. The meta keys a Mega form by
    its BASE species (whose page carries the Mega-stone sets), so a Mega query is answered from
    the base species' page and says so. `season` holds meta CLI season arguments (none = current)."""
    season = season or []
    doc = pool.request_json("meta", ["detail", "--format", fmt, "--pokemon", name, *season,
                                     "--output", "json"], timeout=timeout)
    if not _not_found(doc):
        detail = _compact_detail(doc)
        stones = _stones(_dex_cards(pool, [name], timeout).get(name)) if isinstance(detail, dict) else {}
        share = sum(i.get("pct") or 0 for i in (detail.get("items") or []) if isinstance(i, dict)
                    and i.get("name") in stones) if stones else 0
        if share >= 50:
            # The species page mixes its Mega builds in: say so, or a non-Mega question gets Mega sets.
            detail = {"note": f"Mega Stones are {share:.1f}% of {name}'s items, so these moves, natures "
                              f"and SP panels mostly describe its Mega builds, not the non-Mega form; for "
                              f"the non-Mega form use real-team sets or say its sample is thin", **detail}
        return detail
    try:
        card = pool.request_json("dex", ["pokemon", name, "--format", "json"], timeout=timeout)
    except Exception:
        return doc
    if not isinstance(card, dict):
        return doc
    if _not_found(card):
        return {"note": NOT_IN_DEX, **doc}
    if card.get("error") or card.get("ok") is False:
        # A refused name is not an identified species with missing usage. Preserve the dex's
        # ambiguity and candidates instead of teaching the model a false absence of data.
        return _english_only(card)
    base = card.get("base_species")
    if card.get("is_mega") and isinstance(base, str) and base and base != name:
        base_doc = pool.request_json("meta", ["detail", "--format", fmt, "--pokemon", base, *season,
                                              "--output", "json"], timeout=timeout)
        if isinstance(base_doc, dict) and not base_doc.get("error"):
            return {"note": f"the metagame records {name} under its base species {base}: this "
                            f"usage data is {base}'s, Mega-stone sets included",
                    **_compact_detail(base_doc)}
    return {"note": NO_USAGE, **doc}


def _stated_side(pool: Any, fmt: str, raw_name: str, spec: Any, side: str, timeout: float,
                 budget: float | None, snapshot: str, *, solved: bool = False
                 ) -> tuple[dict, str, str | None, list[str]]:
    """One combatant: the named form's most-used set with the question's stated parts on top. Returns
    (combatant, basis, usual_item, notes). A solved side holds only a stated item; its usual non-Mega
    item comes back as `usual_item` for a compared lane. A stated spread/nature without an item
    describes that build without an unstated ladder item or nature, and the note says so."""
    species = _resolve_query(pool, raw_name, "pokemon", timeout)
    spec = dict(spec) if isinstance(spec, dict) else spec
    states_item = isinstance(spec, dict) and "item" in spec
    card = _dex_cards(pool, [species], timeout).get(species) or {}
    if card.get("is_mega") and states_item:
        stated = calc_scenario.resolve_strict(pool, str(spec["item"]), "item", timeout)
        if stated != card.get("required_item"):
            raise calc_scenario.NotInGame(f"{species} requires {card.get('required_item')}")
    elif states_item:
        stated = calc_scenario.resolve_strict(pool, str(spec["item"]), "item", timeout)
        if stated in _stones(card):
            # A stated stone requests that Mega's defaults, not the base form's nature/SP
            # carried across a late form conversion.
            species = _stones(card)[stated]
            card = _dex_cards(pool, [species], timeout).get(species) or {}
    combatant, src = _named_combatant(pool, fmt, species, timeout, budget, snapshot)
    usual_item = None
    if not states_item and solved and not card.get("is_mega") and combatant.get("item"):
        usual_item = combatant.pop("item")
    notes = calc_scenario.isolate_unstated_build(combatant, spec, side, is_mega=bool(card.get("is_mega")))
    clean_spec = {k: v for k, v in spec.items() if not str(k).startswith("_")} if isinstance(spec, dict) else spec
    combatant = calc_scenario.apply_set(pool, combatant, clean_spec, side, timeout)
    extra_notes = combatant.pop("_notes", None)
    if isinstance(extra_notes, list):
        notes.extend(extra_notes)
    return combatant, src, usual_item, notes


def _weather_note(sides: list[dict], field: dict) -> str | None:
    if field.get("weather"):
        return None
    setters = [f"{c['name']}'s {c['ability']} sets {calc_scenario.WEATHER_ABILITIES[c['ability']]}"
               for c in sides if c.get("ability") in calc_scenario.WEATHER_ABILITIES]
    if not setters:
        return None
    return ("no weather was applied; " + "; ".join(setters) + " on entry or Mega Evolution. "
            "Pass field.weather to include it.")


def _terrain_note(sides: list[dict], field: dict) -> str | None:
    if field.get("terrain"):
        return None
    setters = [f"{c['name']}'s {c['ability']} sets {calc_scenario.TERRAIN_ABILITIES[c['ability']]} terrain"
               for c in sides if c.get("ability") in calc_scenario.TERRAIN_ABILITIES]
    if not setters:
        return None
    return ("no terrain was applied; " + "; ".join(setters) + " on entry or Mega Evolution. "
            "Pass field.terrain to include it.")


def _quick_move_meta(move: str) -> dict[str, Any]:
    """Read-only SQLite metadata (`category`, `is_spread`, `hit_range`) for one canonical move."""
    from .. import mappers
    try:
        row = mappers._conn().execute(
            "select category, raw_json from moves where canonical = ?", (move,)
        ).fetchone()
        if not row:
            return {"category": None, "is_spread": False, "hit_range": None}
        raw = json.loads(row["raw_json"] or "{}") if row["raw_json"] else {}
        return {
            "category": row["category"],
            "is_spread": bool(raw.get("isSpread")),
            "hit_range": raw.get("hitRange"),
        }
    except Exception:
        return {"category": None, "is_spread": False, "hit_range": None}


def _calc_sides(pool: Any, args: dict, timeout: float, budget: float | None,
                solved: str | None = None, question: str | None = None) -> dict:
    """Both combatants of a calc tool call: the most-used sets with the question's stated parts on top
    (calc_scenario.apply_set validates them and checks Champions legality), each in the form it battles as,
    and the move resolved strictly. The `solved` side of a threshold holds only the item the question names;
    its usual item, unless that is its own Mega Stone, is returned as `usual_item` for a compared lane."""
    bs = calc_scenario._battle_specs
    call_ov = bs.extract_call_overrides(question or "") if question else {}
    fmt = args.get("format") or call_ov.get("implied_format") or "single"
    names = {k: _clean_name(args.get(k)) for k in ("attacker", "defender", "move")}
    if fmt not in ("single", "double") or None in names.values():
        raise calc_scenario.ScenarioError("attacker, defender and move are required; format is single or double")
    move = calc_scenario.resolve_strict(pool, names["move"], "move", timeout)
    if move is None:
        resolved_mv = _resolve_query(pool, names["move"], "move", timeout)
        move = calc_scenario.resolve_strict(pool, resolved_mv, "move", timeout)
    if move is None:
        raise calc_scenario.NotInGame(f"move {names['move']!r} is not in Pokemon Champions")
    mv_meta = _quick_move_meta(move)
    off_axis = (
        "def" if move == "Body Press"
        else "atk" if mv_meta["category"] == "Physical"
        else "spa" if mv_meta["category"] == "Special"
        else None
    )
    snapshot = _modal_snapshot(pool)
    resolved_mons = {side: _resolve_query(pool, names[side], "pokemon", timeout) for side in ("attacker", "defender")}
    if question:
        try:
            mv_masks = [names["move"], move, *(_dex_clause_tables()["move"].get(move) or ())]
        except Exception:
            mv_masks = [names["move"], move]
        g_atk, g_dfd = _ground_pokemon_pair(
            names["attacker"], resolved_mons["attacker"],
            names["defender"], resolved_mons["defender"],
            question, mask_terms=mv_masks, directional=True,
        )
        for side, grounded in (("attacker", g_atk), ("defender", g_dfd)):
            if grounded != resolved_mons[side]:
                resolved_mons[side] = grounded
                names[side] = grounded
    clause_specs, clause_notes = _clause_overrides_for_roles(
        pool,
        question,
        {side: (names[side], resolved_mons[side]) for side in ("attacker", "defender")},
        move_pair=(names["move"], move),
        default_boost_stats={"attacker": off_axis} if off_axis else None,
        timeout=timeout,
    )
    sides, usual_item, notes = [], None, list(clause_notes)
    ability_stated: dict[str, bool] = {}
    atk_boost_stated = False
    ev_sides: set[str] = set()
    bare_ambiguous_sps: dict[str, dict[str, int]] = {}
    for side in ("attacker", "defender"):
        raw_llm_spec = args.get(f"{side}_set")
        spec = dict(raw_llm_spec) if isinstance(raw_llm_spec, dict) else raw_llm_spec
        legacy = _clean_name(args.get(f"{side}_item")) if args.get(f"{side}_item") else None
        if legacy and (spec is None or isinstance(spec, dict) and "item" not in spec):
            spec = {**(spec or {}), "item": legacy}
        c_spec = dict(clause_specs.get(side) or {})
        explicit_sp_unit = bool(c_spec.pop("_explicit_sp_unit", False))
        spec = _merge_clause_spec(spec, c_spec, solved=side == solved)
        if isinstance(spec, dict):
            if "evs" in spec or ("sps" in spec and isinstance(spec["sps"], dict) and bs.exceeds_sp_system_as_evs(spec["sps"])):
                ev_sides.add(side)
            elif "sps" in spec and isinstance(spec["sps"], dict) and not explicit_sp_unit:
                try:
                    norm_s = bs.canonical_spread(dict(spec["sps"]))
                    nz = {k: v for k, v in norm_s.items() if isinstance(v, int) and v > 0}
                    if nz and all(1 <= v < calc_scenario.SP_MAX for v in nz.values()):
                        bare_ambiguous_sps[side] = norm_s
                except Exception:
                    pass
        ability_stated[side] = bool(isinstance(spec, dict) and spec.get("ability"))
        if side == "attacker" and isinstance(spec, dict) and isinstance(spec.get("boosts"), dict) and "atk" in spec["boosts"]:
            atk_boost_stated = True
        combatant, src, usual, side_notes = _stated_side(pool, fmt, names[side], spec, side, timeout,
                                                         budget, snapshot, solved=side == solved)
        usual_item = usual or usual_item
        notes += side_notes
        sides.append((combatant, src))
    # After the overrides: the item a side finally holds decides its battle form (a Specs override keeps
    # Gengar base; a stone override makes the Mega).
    (atk, src_a), (dfd, src_d) = _battle_forms(pool, sides, timeout)
    learners = pool.request_json("dex", ["find", "move", move, "--format", "json"], timeout=timeout)
    rows = learners.get("results") if isinstance(learners, dict) else None
    if isinstance(rows, list) and atk["name"] not in {r.get("name") for r in rows if isinstance(r, dict)}:
        notes.append(f"{atk['name']} cannot learn {move} in Pokemon Champions; computed as asked")
    raw_field = dict(args["field"]) if isinstance(args.get("field"), dict) else {}
    if question:
        mask_for_field = [names["attacker"], names["defender"], names["move"], atk["name"], dfd["name"], move]
        clause_field = bs.extract_field_overrides(question, mask_terms=mask_for_field)
        for fk, fv in clause_field.items():
            if fk not in raw_field:
                raw_field[fk] = fv
    crit = args.get("crit")
    if not isinstance(crit, bool):
        crit = bs.question_crit_override(question) if question else None
    switch_in_drops = False if (args.get("switch_in_drops") is False or call_ov.get("switch_in_drops") is False) else True

    hit_range = mv_meta["hit_range"]
    if isinstance(hit_range, list) and len(hit_range) >= 2:
        max_legal_hits = int(hit_range[1])
    elif isinstance(hit_range, int) and hit_range >= 1:
        max_legal_hits = hit_range
    else:
        max_legal_hits = 2 if atk.get("ability") == "Parental Bond" else 1

    llm_hits = args.get("hits")
    clause_hits = call_ov.get("hits")
    if isinstance(clause_hits, int) and clause_hits > max_legal_hits:
        clause_hits = None
    eff_hits = llm_hits if llm_hits is not None else clause_hits
    if eff_hits is not None and type(eff_hits) is int:
        raw_atk_boosts = ((args.get("attacker_set") or {}).get("boosts") or {}) if isinstance(args.get("attacker_set"), dict) else {}
        misread_stage = (
            bool(question)
            and clause_hits is None
            and off_axis is not None
            and off_axis not in raw_atk_boosts
            and int((atk.get("boosts") or {}).get(off_axis) or 0) == eff_hits
        )
        if misread_stage:
            notes.append(f"'{eff_hits:+d}' in the question is a {off_axis} stat stage boost, not a {eff_hits}-hit override")
            eff_hits = None
        elif eff_hits > max_legal_hits:
            if question:
                notes.append(f"{move} hits at most {max_legal_hits} time(s); ignored invalid hits={eff_hits} override")
                eff_hits = None
            else:
                raise calc_scenario.ScenarioError(
                    f"{move} hits at most {max_legal_hits} time(s); stat stages belong in boosts, not hits"
                )

    inherently_spread = bool(mv_meta["is_spread"]) or (
        move == "Expanding Force" and str(raw_field.get("terrain") or "").strip().lower() == "psychic"
    )
    eff_single_target = (
        (args["single_target"] if "single_target" in args and args["single_target"] is not None else call_ov.get("single_target"))
        if inherently_spread
        else None
    )
    raw_mv_ov = {
        "hits": eff_hits,
        "single_target": eff_single_target,
        "power": args["power"] if "power" in args and args["power"] is not None else call_ov.get("power"),
    }
    move_overrides = calc_scenario.validate_move_overrides({k: v for k, v in raw_mv_ov.items() if v is not None})
    return {"format": fmt, "attacker": atk, "defender": dfd, "basis": {"attacker": src_a, "defender": src_d},
            "move": move, "move_meta": mv_meta, "field": calc_scenario.field_payload(fmt, raw_field),
            "crit": crit, "switch_in_drops": switch_in_drops, "move_overrides": move_overrides,
            "usual_item": usual_item, "notes": notes,
            "ability_stated": ability_stated, "atk_boost_stated": atk_boost_stated,
            "ev_sides": ev_sides, "bare_ambiguous_sps": bare_ambiguous_sps}


def _dex_move_and_types(
    move: str, atk_name: str, dfd_name: str
) -> tuple[dict[str, Any], list[str], list[str], bool, frozenset[str], frozenset[str]]:
    """Fast read-only SQLite lookup of move metadata, combatant types, Minimize learnset, and own Mega Stones."""
    from .. import mappers
    try:
        conn = mappers._conn()
        mrow = conn.execute(
            "select canonical, type, category, power, accuracy, priority, raw_json from moves where canonical = ?",
            (move,),
        ).fetchone()
        move_info: dict[str, Any] = {
            "name": move, "type": None, "category": None, "accuracy": 100, "priority": 0, "is_ohko": False,
        }
        if mrow:
            raw_obj = json.loads(mrow["raw_json"] or "{}") if mrow["raw_json"] else {}
            move_info = {
                "name": str(mrow["canonical"]),
                "type": mrow["type"],
                "category": mrow["category"],
                "power": mrow["power"],
                "accuracy": mrow["accuracy"],
                "priority": int(mrow["priority"] or 0),
                "is_ohko": bool(raw_obj.get("is_ohko") or move in calc_scenario.OHKO_MOVES),
                "is_spread": bool(raw_obj.get("isSpread")),
                "hit_range": raw_obj.get("hitRange"),
                "is_triple_hit": bool(raw_obj.get("isTripleHit")),
            }
        types_by_mon: dict[str, list[str]] = {}
        stones_by_mon: dict[str, set[str]] = {}
        for mon in {atk_name, dfd_name}:
            prow = conn.execute(
                "select types_json, base_species, required_item from pokemon where canonical = ?", (mon,)
            ).fetchone()
            types_by_mon[mon] = json.loads(prow["types_json"] or "[]") if prow else []
            own_st: set[str] = set()
            if prow:
                if prow["required_item"]:
                    own_st.add(str(prow["required_item"]))
                base_sp = prow["base_species"] or mon
                for (st,) in conn.execute(
                    "select required_item from pokemon where base_species = ? and required_item is not null and required_item != ''",
                    (base_sp,),
                ):
                    own_st.add(str(st))
            stones_by_mon[mon] = own_st
        learns_min = bool(
            conn.execute(
                "select 1 from learnsets where pokemon = ? and move = 'Minimize' limit 1",
                (dfd_name,),
            ).fetchone()
        )
        return (
            move_info,
            types_by_mon.get(atk_name, []),
            types_by_mon.get(dfd_name, []),
            learns_min,
            frozenset(stones_by_mon.get(atk_name, ())),
            frozenset(stones_by_mon.get(dfd_name, ())),
        )
    except Exception:
        return {"name": move, "accuracy": 100, "priority": 0}, [], [], False, frozenset(), frozenset()


def _conditions(
    s: dict,
    mapped: dict,
    *,
    dfd_types: list[str] | tuple[str, ...] = (),
) -> dict:
    """The field the calc actually applied, distinguishing effective screens from ignored ones."""
    field = s["field"]
    weather = field.get("weather") or "none"
    out: dict[str, Any] = {"weather": weather, "terrain": field.get("terrain") or "none"}
    if field.get("gravity"):
        out["gravity"] = True
    category = mapped.get("category")
    is_crit = bool(mapped.get("isCrit"))
    atk_obj = s.get("attacker") or {}
    dfd_obj = s.get("defender") or {}
    move_str = str(s.get("move") or "")
    applied_screens, ignored_screens = calc_scenario.screen_resolution(
        field, atk_obj, dfd_obj, move_str, category, is_crit
    )
    if applied_screens:
        out["screens"] = applied_screens
    if ignored_screens:
        out["screensIgnored"] = ignored_screens
    atk_ab = str(atk_obj.get("ability") or "")
    dfd_ab = str(dfd_obj.get("ability") or "")
    weather_suppressed = atk_ab in ("Air Lock", "Cloud Nine") or dfd_ab in ("Air Lock", "Cloud Nine")
    if not weather_suppressed:
        if weather == "Snow" and "Ice" in dfd_types and category == "Physical":
            out["weatherDefenseBoost"] = "Snow boosts Ice-type Defense by 1.5x (applies; not ignored by Infiltrator)"
        elif weather == "Sand" and "Rock" in dfd_types and category == "Special":
            out["weatherDefenseBoost"] = "Sand boosts Rock-type Sp. Def by 1.5x (applies; not ignored by Infiltrator)"
    if (field.get("attackerSide") or {}).get("helping_hand"):
        out["helpingHand"] = True
    for side_key, out_key in (
        ("battery", "battery"), ("power_spot", "powerSpot"),
        ("steely_spirit", "steelySpirit"), ("charge", "charge"),
    ):
        if (field.get("attackerSide") or {}).get(side_key):
            out[out_key] = True
    if (field.get("defenderSide") or {}).get("friend_guard"):
        out["friendGuard"] = True
    for glob_key, out_key in (
        ("magic_room", "magicRoom"), ("wonder_room", "wonderRoom"),
        ("beads_of_ruin", "beadsOfRuin"), ("sword_of_ruin", "swordOfRuin"),
        ("tablets_of_ruin", "tabletsOfRuin"), ("vessel_of_ruin", "vesselOfRuin"),
    ):
        if field.get(glob_key):
            out[out_key] = True
    if not s.get("switch_in_drops", True):
        out["switchInDrops"] = "disabled (Intimidate / Supersweet Syrup not applied)"
    if s["format"] == "double":
        mv_meta = s.get("move_meta") or {}
        inherently_spread = bool(mv_meta.get("is_spread")) or (
            move_str == "Expanding Force" and field.get("terrain") == "Psychic"
        )
        if mapped.get("isSpread"):
            out["spreadModifier"] = "included (0.75x doubles spread reduction applied; move hits both foes)"
        elif inherently_spread and (s.get("move_overrides") or {}).get("isSpread") is False:
            out["spreadModifier"] = "single target (spread move hitting a lone remaining target; no 0.75x spread reduction)"
        elif category and category != "Status":
            out["targetScope"] = "single-target move (never hits multiple targets or takes the 0.75x doubles spread penalty)"
    return out


def _brief_damage(mapped: dict) -> dict[str, Any]:
    out: dict[str, Any] = {
        "description": mapped.get("description"),
        "damage": f"{mapped.get('min')}-{mapped.get('max')}",
        "minPercent": mapped.get("minPercent"),
        "maxPercent": mapped.get("maxPercent"),
    }
    if mapped.get("koChance"):
        out["koChance"] = mapped["koChance"]
    return out


def _calc_tool(pool: Any, name: str, args: dict, timeout: float,
               budget: float | None, question: str | None = None) -> tuple[tuple[str, str, dict] | None, str]:
    from .. import mappers
    solve_for = args.get("solve_for") if name == "calc_threshold" else None
    solved = solve_for.split(".")[0] if isinstance(solve_for, str) and "." in solve_for else None
    s = _calc_sides(pool, args, timeout, budget, solved, question=question)
    atk, dfd, move = s["attacker"], s["defender"], s["move"]
    public = lambda c: {k: v for k, v in c.items() if not k.startswith("_")}
    assumed = {"attacker": {**public(atk), "basis": s["basis"]["attacker"]},
               "defender": {**public(dfd), "basis": s["basis"]["defender"]}}
    if name == "calc_damage":
        move_info, atk_types, dfd_types, dfd_learns_minimize, atk_own_stones, dfd_own_stones = _dex_move_and_types(
            move, atk["name"], dfd["name"]
        )
        sid_flag = False if not s["switch_in_drops"] else None
        mv_ov = s.get("move_overrides") or None
        main_payload = calc_scenario.calc_payload(
            atk, dfd, move, s["field"], s["crit"], switch_in_drops=sid_flag, move_overrides=mv_ov
        )
        label = ("calc.damage", f"calc {atk['name']} {move} vs {dfd['name']}",
                 {"attacker": atk["name"], "move": move, "defender": dfd["name"], "format": s["format"]})

        # Detect optional diagnostic companion frames so one batch call resolves every trick ambiguity.
        dfd_boosts = dfd.get("boosts") or {}
        atk_boosts = atk.get("boosts") or {}
        unstated_intimidate = (
            s["switch_in_drops"]
            and dfd.get("ability") == "Intimidate"
            and not (s.get("ability_stated") or {}).get("defender")
            and not s.get("atk_boost_stated")
            and move_info.get("category") == "Physical"
            and atk.get("ability") not in calc_scenario.INTIMIDATE_IMMUNE_ABILITIES
            and atk.get("item") != "Clear Amulet"
        )
        need_if_minimized = (
            not dfd.get("minimized")
            and int(dfd_boosts.get("evasion") or 0) > 0
            and move in calc_scenario.MINIMIZE_DOUBLE_MOVES
        )
        want_sub = bool(dfd.get("substitute"))
        is_multihit_sub = want_sub and atk.get("ability") != "Infiltrator" and move not in calc_scenario.BYPASS_SUBSTITUTE_ATTACK_MOVES
        ev_sides = s.get("ev_sides") or set()
        bare_ambig = s.get("bare_ambiguous_sps") or {}
        ambig_other_side = (
            ("defender" if "attacker" in ev_sides else "attacker")
            if question and len(ev_sides) == 1 and (("defender" if "attacker" in ev_sides else "attacker") in bare_ambig)
            else None
        )

        extra_keys: list[str] = []
        extra_payloads: list[dict] = []
        if unstated_intimidate:
            extra_keys.append("no_intim")
            extra_payloads.append(
                calc_scenario.calc_payload(
                    atk, dfd, move, s["field"], s["crit"], switch_in_drops=False, move_overrides=mv_ov
                )
            )
        if need_if_minimized:
            dfd_min = {**dfd, "minimized": True}
            extra_keys.append("min_main")
            extra_payloads.append(
                calc_scenario.calc_payload(
                    atk, dfd_min, move, s["field"], s["crit"], switch_in_drops=sid_flag, move_overrides=mv_ov
                )
            )
            if unstated_intimidate:
                extra_keys.append("min_no_intim")
                extra_payloads.append(
                    calc_scenario.calc_payload(
                        atk, dfd_min, move, s["field"], s["crit"], switch_in_drops=False, move_overrides=mv_ov
                    )
                )
        if is_multihit_sub:
            one_hit_ov = {**(mv_ov or {}), "hits": 1}
            p_one = calc_scenario.calc_payload(
                atk, dfd, move, s["field"], s["crit"], switch_in_drops=sid_flag, move_overrides=one_hit_ov
            )
            extra_keys.append("sub_one_hit")
            extra_payloads.append(p_one)
        if ambig_other_side:
            ambig_evs = bare_ambig[ambig_other_side]
            conv_sps = calc_scenario._battle_specs.evs_to_sps(ambig_evs)
            atk_ev = {**atk, "sps": conv_sps} if ambig_other_side == "attacker" else atk
            dfd_ev = {**dfd, "sps": conv_sps} if ambig_other_side == "defender" else dfd
            extra_keys.append("both_evs")
            extra_payloads.append(
                calc_scenario.calc_payload(
                    atk_ev, dfd_ev, move, s["field"], s["crit"], switch_in_drops=sid_flag, move_overrides=mv_ov
                )
            )

        if not extra_payloads:
            doc = pool.request_json("calc", ["one"], json.dumps(main_payload, ensure_ascii=False), timeout=timeout)
            extra_docs: dict[str, dict] = {}
        else:
            batch_docs = pool.request_json(
                "calc", ["batch"], json.dumps([main_payload, *extra_payloads], ensure_ascii=False), timeout=timeout
            )
            if not isinstance(batch_docs, list) or not batch_docs:
                doc = pool.request_json("calc", ["one"], json.dumps(main_payload, ensure_ascii=False), timeout=timeout)
                extra_docs = {}
            else:
                doc = batch_docs[0]
                extra_docs = {
                    k: d for k, d in zip(extra_keys, batch_docs[1:])
                    if isinstance(d, dict) and not d.get("error")
                }

        if isinstance(doc, dict) and doc.get("error"):
            return label, clip_json(doc)   # unknown move/mon: an honest miss
        mapped = mappers.map_damage(doc)
        result: dict[str, Any] = {
            "description": mapped.get("description"),
            "damage": f"{mapped.get('min')}-{mapped.get('max')}",
            "defenderHP": mapped.get("defenderHP"),
            "minPercent": mapped.get("minPercent"), "maxPercent": mapped.get("maxPercent"),
            "isCrit": bool(mapped.get("isCrit")),
            "koChance": mapped.get("koChance"),
            "hits": mapped.get("hits"),
            "conditions": _conditions(s, mapped, dfd_types=dfd_types),
        }

        hits_cnt = int(mapped.get("hits") or 1)
        hits_rng = mapped.get("hitsRange")
        per_hit_rolls = doc.get("per_hit_rolls") if isinstance(doc, dict) else None
        if hits_cnt > 1 and isinstance(per_hit_rolls, list) and per_hit_rolls:
            bands = [f"{min(a)}-{max(a)}" for a in per_hit_rolls if isinstance(a, list) and a]
            if bands:
                result["perHitDamage"] = bands[0] if len(set(bands)) == 1 else bands
                result["multiHitNote"] = (
                    f"damage ({mapped.get('min')}-{mapped.get('max')}) is ALREADY the {hits_cnt}-hit total; "
                    f"do NOT multiply by {hits_cnt} again."
                )
        if (
            isinstance(hits_rng, list) and len(hits_rng) == 2 and hits_rng[0] != hits_rng[1]
            and mapped.get("minEnv") is not None and mapped.get("maxEnv") is not None
        ):
            result["damageEnvelope"] = {
                "hitsRange": hits_rng,
                "damage": f"{mapped.get('minEnv')}-{mapped.get('maxEnv')}",
                "minPercent": mapped.get("minEnvPercent"),
                "maxPercent": mapped.get("maxEnvPercent"),
            }

        if "both_evs" in extra_docs and ambig_other_side:
            both_mapped = mappers.map_damage(extra_docs["both_evs"])
            ambig_raw = {k: v for k, v in bare_ambig[ambig_other_side].items() if v}
            conv_raw = {k: calc_scenario._battle_specs.sp_from_ev(v) for k, v in ambig_raw.items()}
            result["ifBothSides252Evs"] = {
                **_brief_damage(both_mapped),
                "defenderHP": both_mapped.get("defenderHP"),
                "note": (
                    f"Primary result treats {ambig_other_side}'s {ambig_raw} as Champions SP (within 0-32); "
                    f"if the user wrote both sides in 252-system EVs ({ambig_raw} EV -> {conv_raw} SP), use this line."
                ),
            }

        acc_info = calc_scenario.compute_move_accuracy(
            move_info, atk, dfd, s["field"], attacker_types=atk_types, defender_types=dfd_types
        )
        asks_acc = bool(question and calc_scenario._battle_specs.question_asks_accuracy(question))
        nontrivial_acc = (
            acc_info.get("effectiveAccuracyPct") != 100
            or acc_info.get("alwaysHits") is True and (
                dfd.get("minimized") or move_info.get("accuracy") not in (None, 100)
                or int(dfd_boosts.get("evasion") or 0) != 0
            )
            or bool(acc_info.get("modifiers"))
            or int(atk_boosts.get("accuracy") or 0) != 0
            or int(dfd_boosts.get("evasion") or 0) != 0
        )
        if asks_acc or nontrivial_acc:
            result["accuracy"] = acc_info

        if "no_intim" in extra_docs:
            no_intim_mapped = mappers.map_damage(extra_docs["no_intim"])
            result["withoutIntimidate"] = {
                **_brief_damage(no_intim_mapped),
                "note": (
                    f"Primary damage assumes {dfd['name']}'s most-used Intimidate (-1 Atk on {atk['name']}); "
                    f"this is the damage if {atk['name']} was not Intimidated (switched in later, or {dfd['name']} "
                    "runs another ability)."
                ),
            }

        if "min_main" in extra_docs:
            min_mapped = mappers.map_damage(extra_docs["min_main"])
            learn_hint = f" ({dfd['name']} learns Minimize in the battle dex)" if dfd_learns_minimize else ""
            if_min_block: dict[str, Any] = {
                "accuracy": {"effectiveAccuracyPct": 100, "alwaysHits": True,
                             "reason": f"{move} bypasses evasion and always hits a Minimized target"},
                **_brief_damage(min_mapped),
                "note": (
                    f"Evasion stages alone do NOT trigger {move}'s sure-hit or 2x damage — ONLY the Minimize "
                    f"volatile status does{learn_hint}. Report the literal evasion-only numbers first, AND "
                    "include this Minimize case in case the user meant evasion from Minimize."
                ),
            }
            if "min_no_intim" in extra_docs:
                if_min_block["withoutIntimidate"] = _brief_damage(mappers.map_damage(extra_docs["min_no_intim"]))
            result["ifMinimized"] = if_min_block

        if want_sub and move_info.get("category") != "Status":
            single_rolls = None
            if int(mapped.get("hits") or 1) > 1:
                if isinstance(per_hit_rolls, list) and per_hit_rolls and isinstance(per_hit_rolls[0], list):
                    single_rolls = [int(r) for r in per_hit_rolls[0]]
                elif "sub_one_hit" in extra_docs:
                    single_rolls = [int(r) for r in (extra_docs["sub_one_hit"].get("damage") or [])]
            result["substitute"] = calc_scenario.evaluate_substitute(
                doc, atk, dfd, move, single_hit_rolls=single_rolls
            )

        if move_info.get("category") == "Status":
            result["statusMoveVerdict"] = calc_scenario.evaluate_status_move(
                move_info,
                atk,
                dfd,
                s["field"],
                attacker_types=atk_types,
                defender_types=dfd_types,
                attacker_own_stones=atk_own_stones,
                defender_own_stones=dfd_own_stones,
            )
        elif int(mapped.get("max") or 0) == 0:
            zero_reason = calc_scenario.explain_zero_damage(
                move_info,
                atk,
                dfd,
                s["field"],
                attacker_types=atk_types,
                defender_types=dfd_types,
                attacker_own_stones=atk_own_stones,
            )
            if zero_reason:
                result["zeroDamageReason"] = zero_reason
        else:
            mech_notes = calc_scenario.mechanic_interaction_notes(
                move_info,
                doc,
                atk,
                dfd,
                is_crit=bool(mapped.get("isCrit")),
                defender_own_stones=dfd_own_stones,
            )
            if mech_notes:
                result["mechanicNotes"] = mech_notes

        if mapped.get("koCaveats"):
            result["koCaveats"] = mapped["koCaveats"]
        if (note := _weather_note([atk, dfd], s["field"])):
            result["weatherNote"] = note
        if (tnote := _terrain_note([atk, dfd], s["field"])):
            result["terrainNote"] = tnote
        if question:
            unapplied = calc_scenario._battle_specs.audit_question_conditions(
                question,
                attacker=atk,
                defender=dfd,
                move=move,
                move_category=move_info.get("category"),
                field=s["field"],
                fmt=s["format"],
            )
            if unapplied:
                result["conditionAudit"] = {
                    "unappliedCues": unapplied,
                    "actionRequired": (
                        "One or more battle conditions mentioned in the question were not reflected in this call; "
                        "re-call calc_damage with the missing parameters before answering if they apply."
                    ),
                }
        result["assumedSets"] = assumed
        if s["notes"]:
            result["notes"] = s["notes"]
        return label, clip_json(result)
    compared: list[str | None] = []
    for raw in (args.get("compare_items") or [])[:calc_scenario.COMPARE_ITEMS_MAX]:
        text = str(raw or "").strip()
        if text.lower() in calc_scenario.NO_ITEM:
            compared.append(None)
            continue
        item = calc_scenario.resolve_strict(pool, text, "item", timeout)
        if item is None:
            raise calc_scenario.NotInGame(f"item {text!r} is not in Pokemon Champions; drop it from compare_items")
        compared.append(item)
    if s["usual_item"] and s["usual_item"] not in compared and len(compared) < calc_scenario.COMPARE_ITEMS_MAX:
        compared.append(s["usual_item"])
    if compared and solved in ("attacker", "defender"):
        mover = atk if solved == "attacker" else dfd
        card = _dex_cards(pool, [mover["name"]], timeout).get(mover["name"]) or {}
        if card.get("is_mega") and any(item != card.get("required_item") for item in compared):
            raise calc_scenario.NotInGame(f"{mover['name']} requires {card.get('required_item')}; "
                                          "other items cannot be compared on this Mega form")
        if any(item in _stones(card) for item in compared):
            raise calc_scenario.NotInGame("a Mega Stone changes form; calculate the explicitly named Mega separately")

    def run(cli: str, rows: list[dict]) -> list[dict]:
        docs = pool.request_json(cli, ["batch"], json.dumps(rows, ensure_ascii=False), timeout=timeout)
        if not isinstance(docs, list) or len(docs) != len(rows):
            raise calc_scenario.ScenarioError("the calculator returned no result for this scenario")
        bad = next((d for d in docs if not isinstance(d, dict) or d.get("error")), None)
        if bad is not None:
            raise calc_scenario.ScenarioError(str(bad.get("error") if isinstance(bad, dict) else "calc failed"))
        return docs
    solution = calc_scenario.solve(lambda rows: run("calc", rows), lambda rows: run("speedline", rows),
                                   atk, dfd, move, s["field"], solve_for=str(solve_for), goal=str(args.get("goal")),
                                   probability=str(args.get("probability") or "guaranteed"),
                                   compare_items=compared, crit=s["crit"],
                                   switch_in_drops=(False if not s["switch_in_drops"] else None),
                                   move_overrides=(s.get("move_overrides") or None))
    if args.get("goal") == "outspeed":
        mover = atk if solved == "attacker" else dfd
        other = dfd if solved == "attacker" else atk
        label = ("calc.speed_threshold", f"speed SP {mover['name']} vs {other['name']}",
                 {"a": mover["name"], "b": other["name"], "format": s["format"]})
    else:
        label = ("calc.threshold", f"SP threshold {atk['name']} {move} vs {dfd['name']}",
                 {"attacker": atk["name"], "move": move, "defender": dfd["name"], "format": s["format"]})
    result = {"assumedSets": assumed, **solution}
    if question:
        unapplied = calc_scenario._battle_specs.audit_question_conditions(
            question,
            attacker=atk,
            defender=dfd,
            move=move,
            move_category=(s.get("move_meta") or {}).get("category"),
            field=s["field"],
            fmt=s["format"],
        )
        if unapplied:
            result["conditionAudit"] = {
                "unappliedCues": unapplied,
                "actionRequired": "Re-call calc_threshold with the missing condition(s) above if they apply.",
            }
    if (note := _weather_note([atk, dfd], s["field"])):
        result["weatherNote"] = note
    if (tnote := _terrain_note([atk, dfd], s["field"])):
        result["terrainNote"] = tnote
    if args.get("goal") == "ohko":
        result["note"] = ("The OHKO probability is for this one hit. Post-hit recovery such as Sitrus Berry "
                          "does not reduce this probability. The solved side's item is the one in each lane, "
                          "not necessarily its usual representative-set item.")
    if s["notes"]:
        result["notes"] = s["notes"]
    return label, clip_json(result, cap=QA_TOOL_RESULT_CHARS * 2)


_REFUSAL_TOOL_IDS = {"calc_damage": "calc.damage", "calc_threshold": "calc.threshold", "type_matchup": "dex.types",
                     "calc_speed": "calc.speed", "speed_ladder": "speed_ladder"}


def _run_tool(pool: Any, name: str, args: dict,
              timeout: float = QA_TOOL_TIMEOUT,
              budget: float | None = None, supplied_codes: frozenset[str] = frozenset(),
              consume_team_code: Callable[[], None] | None = None,
              projection_dir: Path | None = None,
              question: str | None = None) -> tuple[tuple[str, str, dict | None] | None, str]:
    """`_run_tool_once` plus the disclosure of any approximate name reading it made: a fuzzy match
    such as Gastrodon -> Bastiodon must reach the model as a reading, never as a silent swap."""
    _NAME_MATCHES.items = []
    try:
        traced, content = _run_tool_once(pool, name, args, timeout, budget, supplied_codes,
                                         consume_team_code, projection_dir, question=question)
    finally:
        matches, _NAME_MATCHES.items = _NAME_MATCHES.items, None
    if matches:
        try:
            doc = json.loads(content)
        except ValueError:
            doc = None
        if isinstance(doc, dict):
            unique = list({(m["query"], m["readAs"]): m for m in matches}.values())
            content = json.dumps({"nameMatches": unique, "nameNote": NAME_MATCH_NOTE, **doc},
                                 ensure_ascii=False, separators=(",", ":"))
    return traced, content


def _run_tool_once(pool: Any, name: str, args: dict,
                   timeout: float = QA_TOOL_TIMEOUT,
                   budget: float | None = None, supplied_codes: frozenset[str] = frozenset(),
                   consume_team_code: Callable[[], None] | None = None,
                   projection_dir: Path | None = None,
                   question: str | None = None) -> tuple[tuple[str, str, dict | None] | None, str]:
    """Execute one whitelisted tool call. Returns ((tool_id, label, params) or None, content).
    Bad arguments and CLI error shapes become CONTENT (the model reads the miss and says
    so); only infrastructure faults bubble up via WorkerError -> content too. `timeout` is
    the deadline-bounded budget for the worker call (design §7.2); `budget` is the pipeline's
    whole remaining wall clock, which bounds the longer-running repset fallback."""
    timeout = max(1.0, timeout)
    try:
        if name == "team_code_lookup":
            from ..team_code import skill
            service = skill()
            try:
                code = service.normalize_code(args.get("code"))
                if len(supplied_codes) != 1 or code not in supplied_codes:
                    return None, json.dumps({"error": "only query a public code explicitly supplied by the user"})
                if consume_team_code is not None:
                    consume_team_code()
                doc = service.lookup(code, network=(budget is not None and budget >= 80))
                return ("team.code", "public team " + code, {"code": code}), clip_json(doc)
            except service.TeamCodeError as exc:
                return None, json.dumps({"error": {"code": exc.code, "message": str(exc)}})
        if name == "dex_lookup":
            kind = args.get("kind")
            q_raw = _clean_name(args.get("name"))
            if kind not in DEX_KINDS or q_raw is None:
                return None, json.dumps({"error": "bad dex_lookup arguments"})
            q = _resolve_query(pool, q_raw, kind, timeout)
            if kind == "pokemon":
                q = _ground_single_pokemon(q_raw, q, question)
            doc = pool.request_json("dex", [kind, q, "--format", "json"], timeout=timeout)
            if kind == "pokemon" and _not_found(doc):
                doc = {"note": NOT_IN_DEX, **doc}
            return (f"dex.{kind}", f"dex {kind} {q}", {"kind": kind, "name": q}), \
                clip_json(_english_only(doc))
        if name == "dex_find":
            return _dex_find(pool, args, timeout)
        if name in ("meta_ranking", "meta_detail"):
            from . import qa_facts
            fmt = args.get("format")
            q = _clean_name(args.get("pokemon")) if name == "meta_detail" else ""
            if fmt not in ("single", "double") or q is None:
                return None, json.dumps({"error": f"bad {name} arguments"})
            try:
                season, disclosed = qa_facts.season_args(args.get("season"))
            except ValueError as exc:
                return None, json.dumps({"error": str(exc)})
            extra = {"season": disclosed["season"]} if disclosed else {}
            if name == "meta_ranking":
                limit = max(1, min(int(args.get("limit") or 30), 50))
                doc = _compact_ranking(pool.request_json("meta", ["ranking", "--format", fmt, "--limit", str(limit),
                                                                  *season, "--output", "json"], timeout=timeout))
                traced = ("meta.ranking", f"meta ranking {fmt} top{limit}", {"format": fmt, "limit": limit, **extra})
            else:
                q_raw = q
                q = _ground_single_pokemon(q_raw, _resolve_query(pool, q_raw, "pokemon", timeout), question)
                doc = _meta_detail(pool, fmt, q, timeout, season)
                traced = ("meta.detail", f"meta detail {fmt} {q}", {"format": fmt, "pokemon": q, **extra})
            if disclosed and isinstance(doc, dict):
                doc = {"seasonNote": disclosed["note"], **doc}
            return traced, clip_json(doc, cap=QA_TOOL_RESULT_CHARS * 2 if name == "meta_ranking"
                                     else QA_TOOL_RESULT_CHARS)
        if name in ("type_matchup", "move_find", "rules_facts", "meta_explore"):
            from . import qa_facts
            if name == "type_matchup":
                return qa_facts.type_matchup(pool, args, timeout)
            if name == "move_find":
                return qa_facts.move_find(pool, args, timeout)
            if name == "rules_facts":
                return qa_facts.rules_facts()
            return qa_facts.meta_explore(pool, args, timeout, projection_dir)
        if name == "ko_scan":
            from . import qa_matchups
            fmt = args.get("format")
            q_raw = _clean_name(args.get("pokemon"))
            direction = args.get("direction")
            if fmt not in ("single", "double") or q_raw is None or direction not in ("attacking", "defending"):
                return None, json.dumps({"error": "bad ko_scan arguments"})
            q = _ground_single_pokemon(q_raw, _resolve_query(pool, q_raw, "pokemon", timeout), question)
            card = pool.request_json("dex", ["pokemon", q, "--format", "json"], timeout=timeout)
            if _not_found(card):
                return ("dex.pokemon", f"dex pokemon {q}", {"kind": "pokemon", "name": q}), \
                    clip_json({"note": NOT_IN_DEX, **card})
            if not isinstance(card, dict) or card.get("error") or card.get("ok") is False:
                return None, clip_json(_english_only(card))
            top_n = max(1, min(60, int(args.get("top_n") or 30)))
            doc = qa_matchups.read_ko(projection_dir, fmt, card["name"], direction, top_n)
            return ("team.ko_scan", f"KO scan {fmt} {card['name']} {direction} top{top_n}",
                    {"format": fmt, "pokemon": card["name"], "direction": direction, "limit": top_n}), \
                clip_json(doc, cap=QA_TOOL_RESULT_CHARS * 3)
        if name in ("meta_ko", "matchup_counters"):
            from .. import mappers
            from . import qa_matchups
            fmt = args.get("format")
            q_raw = _clean_name(args.get("pokemon"))
            if fmt not in ("single", "double") or q_raw is None:
                return None, json.dumps({"error": f"bad {name} arguments"})
            q = _ground_single_pokemon(q_raw, _resolve_query(pool, q_raw, "pokemon", timeout), question)
            card = pool.request_json("dex", ["pokemon", q, "--format", "json"], timeout=timeout)
            if not isinstance(card, dict) or card.get("error"):
                return None, clip_json(_english_only(card))
            if name == "matchup_counters":
                top_n = max(1, min(60, int(args.get("top_n") or 30)))
                doc = qa_matchups.read_counters(projection_dir, fmt, q, top_n)
                if not doc.get("error"):
                    doc = {**{k: v for k, v in doc.items() if k not in ("rows", "conditionalRows")},
                           "conclusions": qa_matchups.conclusions(doc)}
                    doc["note"] = ("Each conclusion is ONE concrete candidate build. C2 means safe switch-in "
                                   "then static 1v1; C1 means even-footing only. A C0 floor is CONDITIONAL, "
                                   "with its own listed blockers. Do not merge blockers between candidates. "
                                   "Damage applies only to its example target item. Coverage shares refer to "
                                   "coverageSpecies, not a win rate or a proportion within this Mega form. "
                                   "Low-confidence observed-build reference; doubles is an isolated pair.")
                    # A sentence can stand for several identical-reading builds; count sentences.
                    doc["displayedConclusions"] = len(doc["conclusions"])
                    doc["omittedConclusions"] = 0
                    while len(json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > QA_TOOL_RESULT_CHARS * 3:
                        if not doc["conclusions"]:
                            raise ValueError("QA matchup metadata exceeds its result budget")
                        doc["conclusions"].pop()
                        doc["displayedConclusions"] -= 1
                        doc["omittedConclusions"] += 1
                return ("team.counters", f"matchup counters {fmt} {q} top{top_n}",
                        {"format": fmt, "pokemon": q, "limit": top_n}), clip_json(doc, cap=QA_TOOL_RESULT_CHARS * 3)
            source = q
            raw = pool.request_json("meta", ["ko", "--format", fmt, "--pokemon", source,
                                             "--output", "json"], timeout=timeout)
            if _not_found(raw) and card.get("is_mega"):
                source = card["base_species"]
                raw = pool.request_json("meta", ["ko", "--format", fmt, "--pokemon", source,
                                                 "--output", "json"], timeout=timeout)
            if not isinstance(raw, dict) or raw.get("error"):
                return None, clip_json(_english_only(raw))
            dto = _english_only(mappers.map_ko(raw, raw, {}))
            doc = {k: dto[k] for k in ("name", "format", "season", "rule", "updatedAt", "coverage", "panels")}
            doc["panels"] = {key: None if rows is None else [
                {k: r[k] for k in ("rank", "name", "nationalDex", "percentage", "formCollapsed") if k in r}
                for r in rows] for key, rows in doc["panels"].items()}
            doc["note"] = ("Recorded KO opponents are species-level orderings, not win rates or counter verdicts. "
                           f"This record is for {source}; do not attribute it to another form. "
                           "A retained panel keeps its own historical timestamp.")
            return ("meta.ko", f"meta KO {fmt} {q}", {"format": fmt, "pokemon": q}), \
                clip_json(doc, cap=QA_TOOL_RESULT_CHARS * 2)
        if name == "repset_lookup":
            fmt = args.get("format") or "single"
            q_raw = _clean_name(args.get("pokemon"))
            if fmt not in ("single", "double") or q_raw is None:
                return None, json.dumps({"error": "bad repset_lookup arguments"})
            q = _ground_single_pokemon(q_raw, _resolve_query(pool, q_raw, "pokemon", timeout), question)
            card = pool.request_json("dex", ["pokemon", q, "--format", "json"], timeout=timeout)
            if not isinstance(card, dict) or card.get("error"):
                return None, clip_json(_english_only(card))
            doc = pool.request_json("team", ["repset", q, "--game-format", fmt,
                                             "--max-clusters", "12", "--format", "json"],
                                    timeout=_repset_budget(timeout, budget))
            arches = []
            for a in (doc.get("archetypes") or []) if isinstance(doc, dict) else []:
                if isinstance(a, dict):
                    if card.get("is_mega"):
                        if a.get("item") != card.get("required_item"):
                            continue
                        own = card.get("abilities") or []
                        a = {**a, "species": card["name"],
                             "ability": a.get("ability") if a.get("ability") in own else own[0]}
                    elif a.get("species") != card["name"] or a.get("item") in _stones(card):
                        continue
                    arches.append({"species": a.get("species"), "ability": a.get("ability"),
                                   "item": a.get("item"), "nature": a.get("nature"),
                                   "moves": a.get("moves"),
                                   "sps": spread_from_sps(a.get("sps")),
                                   "share": a.get("share"),
                                   "confidence": a.get("confidence")})
                    if len(arches) == 2:
                        break
            out: dict[str, Any] = {"resolved": q, "format": fmt, "archetypes": arches}
            if not arches:
                out["note"] = "no real-team sample for this exact form in this format; do not substitute a Mega"
            return ("team.repset", f"repset {fmt} {q}",
                    {"format": fmt, "pokemon": q}), clip_json(out)
        if name == "speed_ladder":
            fmt = args.get("format") or "single"
            who = _clean_name(args.get("pokemon"))
            if fmt not in ("single", "double") or who is None:
                return None, json.dumps({"error": "bad speed_ladder arguments"})
            try:
                limit = max(1, min(30, int(args.get("limit") or 20)))
            except (TypeError, ValueError):
                limit = 20
            opponent_ranges = args.get("opponent_ranges") in (True, "true")
            conditions = _ladder_conditions(args)
            from .. import mappers      # local import, same as the other calc branches: `mappers`
            #                                is function-local here, so using it before this line
            #                                is an UnboundLocalError, not a NameError.
            who_raw = who
            who = _ground_single_pokemon(who_raw, _resolve_query(pool, who_raw, "pokemon", timeout), question)
            rank_doc = pool.request_json(
                "meta", ["ranking", "--format", fmt, "--limit", str(limit), "--output", "json"],
                timeout=timeout)
            names = [r.get("pokemon_en") or r.get("pokemon") or r.get("slug")
                     for r in ((rank_doc or {}).get("rows") or [])]
            names = [n for n in names if n]
            # `who` first so its row is unambiguous even when it is itself in the ranking.
            ordered = [who] + [n for n in names if n != who]
            # ONE resolution pass + ONE speedline batch for the whole field: looping calc_speed over
            # a ranking is what made this class of question run out of tool rounds before it had
            # enough of the field to answer.
            started = time.monotonic()
            snapshot = _modal_snapshot(pool)
            raw_set = args.get("set") if isinstance(args.get("set"), dict) and args.get("set") else None
            clause_specs, clause_notes = _clause_overrides_for_roles(
                pool, question, {"set": (who_raw, ordered[0])}, default_boost_stats={"set": "spe"}, timeout=timeout
            )
            merged_set = _merge_clause_spec(raw_set, clause_specs.get("set") or {})
            stated = merged_set if isinstance(merged_set, dict) and merged_set else None
            ladder_notes: list[str] = list(clause_notes)
            if stated:
                mine, mine_src, _usual, side_notes = _stated_side(pool, fmt, ordered[0], stated, "set",
                                                                  timeout, budget, snapshot)
                ladder_notes += side_notes
                first = (mine, f"stated in the question, on top of the {mine_src}")
            else:
                first = _named_combatant(pool, fmt, ordered[0], timeout, budget, snapshot)
            modal = [first] + [
                _modal_combatant(pool, fmt, n, timeout, budget, snapshot) for n in ordered[1:]]
            # Two dex batches serve the battle forms, their abilities and the range reads: every name,
            # then the Mega forms those can become and an asked Mega's base species.
            cards = _dex_cards(pool, set(ordered) | {c["name"] for c, _ in modal}, timeout)
            more = {f for c in cards.values() for f in _stones(c).values()}
            more |= {str(c["base_species"]) for c in cards.values()
                     if c.get("is_mega") and c.get("base_species")}
            cards.update(_dex_cards(pool, more - set(cards), timeout))
            sides = _battle_forms(pool, modal, timeout, cards)
            # Asked as "Mega Gengar", the ranked "Gengar @ Gengarite" is the same pokemon, not an
            # opponent that ties with it.
            entries = [(ordered[0], sides[0])] + [
                (sp, s) for sp, s in zip(ordered[1:], sides[1:]) if s[0]["name"] != sides[0][0]["name"]]
            sides = [s for _sp, s in entries]
            items = [_speed_input(combatant, _ladder_field(conditions, mine=i == 0))
                     for i, (combatant, _src) in enumerate(sides)]
            doc = pool.request_json("speedline", ["batch"],
                                    json.dumps(items, ensure_ascii=False),
                                    timeout=max(timeout, 45.0) if budget is None
                                    else max(1.0, min(max(timeout, 45.0), budget)))
            rows = []
            for i, ((sp, (combatant, src)), raw) in enumerate(
                    zip(entries, doc if isinstance(doc, list) else [])):
                if isinstance(raw, dict) and not raw.get("error"):
                    m = mappers.map_speedline(raw)
                    rows.append((sp, {"n": m["name"], "s": m["finalSpeed"],
                                      "set": _set_text(m["nature"], m["speedSPs"],
                                                       combatant.get("item"))}, src))
                elif i == 0:
                    break       # without the asked row, rows[0] would be an opponent posing as it
            if not rows:
                return ("speed_ladder", f"speed ladder: {who} ({fmt})", {"pokemon": who}),                     json.dumps({"error": "no speed could be computed"})
            def read_timeout() -> float:
                return SPEED_RANGE_TIMEOUT if budget is None else min(
                    SPEED_RANGE_TIMEOUT, (budget - (time.monotonic() - started)) / 2)

            # A stated build is compared as stated, not as a share of the observed builds; the observed
            # builds' speeds are plain speeds, so stated battle conditions compare the most-used sets.
            asked = None if stated or conditions or read_timeout() < 5 else _asked_distribution(
                pool, fmt, sides[0][0]["name"], cards, timeout, read_timeout(), snapshot)
            ranges: dict[str, dict | None] = {}
            if opponent_ranges and not conditions and read_timeout() >= 5:
                ranges = _field_ranges(pool, fmt, [sp for sp, _r, _s in rows[1:]], cards, timeout,
                                       read_timeout(), snapshot)
            out = _ladder_doc(fmt, rows, asked, ranges, opponent_ranges and not conditions,
                              stated=bool(stated), conditions=conditions)
            if ladder_notes:
                out["notes"] = ladder_notes
            params = {"pokemon": out["pokemon"], "format": fmt, "limit": limit}
            if opponent_ranges:
                params["opponent_ranges"] = True
            return ("speed_ladder", f"speed ladder: {out['pokemon']} ({fmt})", params), \
                clip_json(out)
        if name in ("calc_damage", "calc_threshold"):
            return _calc_tool(pool, name, args, timeout, budget, question=question)
        if name == "calc_speed":
            from .. import mappers
            fmt = args.get("format") or "single"
            a_n = _clean_name(args.get("pokemon_a"))
            b_n = _clean_name(args.get("pokemon_b"))
            if fmt not in ("single", "double") or None in (a_n, b_n):
                return None, json.dumps({"error": "bad calc_speed arguments"})
            weather = str(args.get("weather") or "").strip().lower()
            terrain = str(args.get("terrain") or "").strip().lower()
            if (weather and weather not in calc_scenario.WEATHERS) or (terrain and terrain not in calc_scenario.TERRAINS):
                raise calc_scenario.ScenarioError(f"weather is one of {', '.join(calc_scenario.WEATHERS)}; "
                                                  f"terrain one of {', '.join(calc_scenario.TERRAINS)}")
            snapshot = _modal_snapshot(pool)
            res_a = _resolve_query(pool, a_n, "pokemon", timeout)
            res_b = _resolve_query(pool, b_n, "pokemon", timeout)
            g_a, g_b = _ground_pokemon_pair(a_n, res_a, b_n, res_b, question)
            if g_a != res_a:
                res_a = a_n = g_a
            if g_b != res_b:
                res_b = b_n = g_b
            clause_specs, clause_notes = _clause_overrides_for_roles(
                pool,
                question,
                {"a": (a_n, res_a), "b": (b_n, res_b)},
                default_boost_stats={"a": "spe", "b": "spe"},
                timeout=timeout,
            )
            stated, notes = [], list(clause_notes)
            for key, raw_name in (("a", a_n), ("b", b_n)):
                spec = args.get(f"{key}_set") if isinstance(args.get(f"{key}_set"), dict) else None
                merged_spec = _merge_clause_spec(spec, clause_specs.get(key) or {})
                spec = merged_spec if isinstance(merged_spec, dict) and merged_spec else None
                combatant, src, _usual, side_notes = _stated_side(pool, fmt, raw_name, spec, f"{key}_set",
                                                                  timeout, budget, snapshot)
                stated.append((combatant, f"stated in the question, on top of the {src}" if spec else src))
                notes += side_notes
            a_n, b_n = (c["name"] for c, _src in stated)
            sides = _battle_forms(pool, stated, timeout)
            items = []
            for (combatant, _src), key in zip(sides, ("a", "b")):
                field = {k: v for k, v in (("weather", calc_scenario.WEATHERS.get(weather)),
                                           ("terrain", calc_scenario.TERRAINS.get(terrain)),
                                           ("tailwind", args.get(f"{key}_tailwind") is True)) if v}
                items.append(_speed_input(combatant, field))
            doc = pool.request_json("speedline", ["batch"],
                                    json.dumps(items, ensure_ascii=False), timeout=timeout)
            rows = []
            for (combatant, src), item, raw in zip(sides, items, doc if isinstance(doc, list) else []):
                if isinstance(raw, dict) and not raw.get("error"):
                    m = mappers.map_speedline(raw)
                    row = {"name": m["name"], "finalSpeed": m["finalSpeed"], "nature": m["nature"],
                           "speSp": m["speedSPs"], "item": combatant.get("item"), "basis": src}
                    for key in ("ability", "status", "boosts"):
                        if item.get(key):
                            row[key] = item[key]
                    if (item.get("field") or {}).get("tailwind"):
                        row["tailwind"] = True
                    rows.append(row)
                else:
                    rows.append({"name": combatant["name"],
                                 "error": "speed could not be computed"})
            speeds = [r.get("finalSpeed") for r in rows]
            result: dict[str, Any] = {"combatants": rows, "faster": None}
            if len(speeds) == 2 and all(isinstance(s, (int, float)) for s in speeds):
                result["faster"] = ("tie" if speeds[0] == speeds[1]
                                    else rows[0]["name"] if speeds[0] > speeds[1] else rows[1]["name"])
                if args.get("trick_room") is True:
                    result["trickRoom"] = True
                    result["movesFirst"] = ("speed tie" if speeds[0] == speeds[1]
                                            else rows[0]["name"] if speeds[0] < speeds[1] else rows[1]["name"])
            if weather or terrain:
                result["conditions"] = {"weather": calc_scenario.WEATHERS.get(weather) or "none",
                                        "terrain": calc_scenario.TERRAINS.get(terrain) or "none"}
            result["note"] = ("finalSpeed includes the stated items, speed abilities under the stated "
                              "weather/terrain, stat stages, paralysis and Tailwind. Priority moves and "
                              "Quick Claw are not modelled.")
            if notes:
                result["notes"] = notes
            return ("calc.speed", f"speed {a_n} vs {b_n}",
                    {"a": a_n, "b": b_n, "format": fmt}), clip_json(result)
        return None, json.dumps({"error": f"unknown tool {name!r}"})
    except NameResolutionError as exc:
        # The dex answered: this name is ambiguous. That reading grounds the reply.
        kind = exc.doc.get("kind") if exc.doc.get("kind") in DEX_KINDS else "pokemon"
        query = str(exc.doc.get("query") or "")[:100]
        return (f"dex.{kind}", f"dex {kind} {query}", {"kind": kind, "name": query}), \
            clip_json(_english_only(exc.doc))
    except calc_scenario.NotInGame as exc:
        # The dex refused a stated item/move/ability for this game: a grounded answer too.
        return (_REFUSAL_TOOL_IDS.get(name, "dex.item"), f"dex check: {exc}"[:200], None), \
            json.dumps({"error": str(exc)})
    except calc_scenario.ScenarioError as exc:
        return None, json.dumps({"error": str(exc)})
    except Exception as e:  # WorkerError / JSON decode — the model can still answer honestly
        return None, json.dumps({"error": f"tool failed: {type(e).__name__}"})


DIAGNOSE_EXPLAIN_PROMPT = """\
You are the team analyst of a Pokemon Champions data site. You receive ONE team-diagnose
report as JSON facts: legality, weaknesses by attack type, offensive gaps, speed order,
role coverage, and per-opponent check grades against the top meta.

FIELD GUIDE for `checks.byOpponent` — read these EXACTLY as defined, never guess:
- observedFloor: the weakest team answer across every RETAINED OBSERVED build of that
  opponent. C2 = someone can switch in safely and win the 1v1; C1 = someone can beat it
  on even footing but cannot switch in; C0 = neither. This is an observed portfolio floor,
  NOT a fabricated max-speed or broad-move worst case.
- witnessVariantIds: the exact retained builds where observedFloor occurs. floorBy names
  the team members providing the strongest answer on those witness builds.
- representativeGrade: the answer against the highest-coverage retained build. It is useful
  context but never replaces a weaker observedFloor.
- representedCoverage: share of the real-team sample covered by retained builds. This is
  provenance, not probability of winning or a strength score. calculationComplete=false means
  at least one retained build lacks a calculation; do not claim a complete floor.
- A grade C1/C0 despite big damage numbers usually means the kill is not CERTAIN (e.g.
  the opponent's common Focus Sash, move accuracy, damage rolls) or my member cannot
  survive the return hit — respect the grade; do not overrule it with damage intuition.

Metagame calls (maintainer-set):
- Coverage entries carry a per-format `expectation` ATTENTION LEVEL, not a universal team
  requirement. `priority` means inspect an absence closely and raise it only when the other
  report facts show a concrete consequence. `situational` means it matters only to plans that
  call for it; a missing situational entry is normal and is filtered from this payload. If a
  role is not in the coverage list, do not invent a gap. In singles, anti-setup is a
  high-priority signal to inspect
  (hard answers to stat-boosting sweepers: phazing, Haze-class moves, Unaware/Imposter);
  Toxic/Yawn under `status` are only soft, partial substitutes.
- Coverage classes, named by the human label the payload prints: priority attack = endgame
  priority finishers (priority-attention in singles; situational in doubles, where Fake Out +
  speed control substitute); weather rewrite = the ability to overwrite the opponent's weather —
  a Mega form's ability counts (a Froslassite Froslass battles as Mega Froslass / Snow Warning,
  a real setter); disruption = Taunt/Encore class; damage mitigation = Intimidate/burn class
  (priority-attention in doubles); Fake Out = doubles opening pressure; terrain control = setting,
  overwriting or removing a terrain.
- Mega plan reading: two registered Mega stones are normal. If the report does not state a
  default Mega, do NOT invent one or infer what either form "solves" from model memory; say
  only that the battle selection must be made explicit when that ambiguity matters.
- A coverage entry with present=true means the team HAS that role — never call it missing,
  lacking, or "no hard answer": the bearers list names who provides it. Real teams do not
  double-invest in a role: never recommend ADDING a role that present=true already covers.
  If the single bearer looks exploitable, say the role rests on that one member and name
  the risk — that is a robustness note, not a missing role.

Write a SHORT interpretation (about 120 words, plain text, no markdown):
- the 2-3 most consequential problems in this report and WHY they matter,
- for each, what kind of change would address it (which member or slot to reconsider),
- grounded ONLY in the report facts — never invent numbers, matchups or members; when you
  cite a check grade, use observedFloor and name the opponent; name witness builds only when useful.
- `team.pokemon` is the COMPLETE roster of MY team; `team.format` and `team.pickSize`
  fix the battle format and selection size. Never mix singles and doubles selection.
  Respect the goal and locked member slots in `analysis`; no change has been tested here.
  Advise ONLY those members. Every other
  Pokemon anywhere in the data (above all `checks.byOpponent[].opponent`) is an OPPONENT, never
  mine: never tell it to carry a move/item, never treat it as if it were on my team.
Name every Pokemon, move, item, ability and nature by its ENGLISH CANONICAL name exactly as
the report does (the site localizes names itself). Answer in the language given by [lang=..].

OUTPUT VOCABULARY (hard rule). Every field name, key path and enum value above describes the INPUT
JSON. They are internal identifiers and must NEVER appear in the answer: not observedFloor,
representativeGrade, witnessVariantIds, floorBy, representedCoverage, calculationComplete,
hardGaps, bearers, roles.coverage, present=true/false, nor any other snake_case, camelCase or
dotted token. Say what the field MEANS in the answer's language, or use the human label the
payload already carries. In a non-English answer the ONLY English permitted is a canonical entity
name (Pokemon / move / item / ability / nature), a type name, and the C2 / C1 / C0 grade codes the
site's own table prints — every other word must be written in the answer's language.
"""

DIAGNOSE_EXPLAIN_THINKING_PROFILE = """\

Thinking-mode output profile — this OVERRIDES the earlier 120-word/2-3-problem length and shape
only; every factual, roster and vocabulary rule above stays mandatory. The reader chose the long
reading: give them a real analyst's briefing, not a template.
- Length: about 700-1200 Chinese characters, 350-550 English words, or 850-1400 Japanese
  characters. Organise it as you judge best in 3-6 plain-text paragraphs. A paragraph may open with
  a short label of your own followed by a colon, and priorities may be a numbered list ("1. ...").
  No markdown syntax: no **, #, tables or "-" bullets.
- Explain how the team actually plays: its structure, likely leads and back lines, how members
  cover each other, and the win routes the supplied sets point to. You MAY use standard battle
  mechanics of the moves, abilities and items the team already carries (what Intimidate, Trick
  Room, Choice items, a weather or terrain does) to explain that plan.
- Connect 2-4 consequential risks across report sections. For an opponent row, use what the row
  states — the weakest answer found, which of my members answer it best, the grade against the
  representative build, how much of the real-team sample the observed builds cover, whether every
  build was calculated — in words, never by field name. The payload has no damage cells: never
  state or imply numbers it does not carry (damage, turns-to-KO, speed tiers, probabilities).
- Close with 2-4 priorities: what to preserve, what to select or lead into which opponents, and
  which CURRENT slot or role most deserves a second look and why.
- This is an evidence briefing, NOT a rebuild: never name a new Pokemon, move, item, ability,
  spread or type-based counter that the report does not contain — there is no legality authority
  for it. Describe the needed function and the current slot instead.
- Pokemon Champions has team selection but no ban phase. Say select/lead/preserve/position;
  never tell the user to ban an opponent.
- Entity spelling is non-negotiable even in Chinese/Japanese prose: write `Pelipper 的 Drizzle`,
  never translate Pelipper or Drizzle. The UI performs localization after generation.
"""

DIAGNOSE_EXPLAIN_THINKING_USER_CONTRACT = """\
FINAL OUTPUT CONTRACT: a thorough, specific reading in the thinking-mode length range, 3-6
plain-text paragraphs in whatever order serves this team; short paragraph labels and a numbered
priority list are fine, markdown is not. Mechanics of the team's own moves, abilities and items may
explain the plan. Never introduce or recommend a named entity absent from [report], never state a
number the report does not carry, never let an internal identifier (field name, key path,
snake_case or camelCase token, present=true) reach the prose, and never mention a ban phase. Use
English canonical entity spellings even inside Chinese or Japanese prose.
"""

DIAGNOSE_EXPLAIN_INPUT_BYTES = 28_000
DIAGNOSE_EXPLAIN_MAX_TOKENS = 650
# The thinking reading is two to three times the quick one, and reasoning tokens count against the
# same cap, so both the cap and the wall clock grow with it (the NDJSON heartbeat keeps the CDN open).
DIAGNOSE_EXPLAIN_THINKING_MAX_TOKENS = 9000
DIAGNOSE_EXPLAIN_THINKING_TIMEOUT = 150.0


# ---------------------------------------------------------------------------------------- #
# Public vocabulary for the diagnose reading.
#
# design §2.1: a localized answer keeps ENTITY names in English canonical and writes everything
# else in the interface language. A DTO field name, a role key, a JSON path or an enum value is
# an internal identifier — it is neither an entity nor a word of the answer's language, so it
# must never reach the prose. Two enforcement points share the tables below, because a prompt
# rule alone is not a guarantee: the PAYLOAD hands the model the same wording the page prints
# (an identifier it never sees, it cannot echo), and a POST-PASS rewrites whatever still leaks.
#
# Display authority for the role rows is frontend/web/src/pages/assist/messages.ts `diag.cov.*` — the reading sits
# on the same page as that checklist, so the two must name a role identically. A bridge test pins
# the key set to that file so a new role cannot be added on one side only.
# ---------------------------------------------------------------------------------------- #
_ROLE_TERMS: dict[str, dict[str, str]] = {
    "speed_control": {"zh": "速度控制", "ja": "素早さコントロール", "en": "speed control"},
    "priority_attack": {"zh": "先制攻击", "ja": "先制技", "en": "priority attack"},
    "anti_setup": {"zh": "反强化", "ja": "積み対策", "en": "anti-setup"},
    "protect": {"zh": "守住", "ja": "まもる", "en": "Protect"},
    "fake_out": {"zh": "击掌奇袭", "ja": "ねこだまし", "en": "Fake Out"},
    "spread": {"zh": "范围输出", "ja": "全体攻撃", "en": "spread damage"},
    "damage_mitigation": {"zh": "火力削弱", "ja": "火力削減", "en": "damage mitigation"},
    "redirection": {"zh": "攻击引导", "ja": "攻撃誘導", "en": "redirection"},
    "hazard_set": {"zh": "出钉", "ja": "設置技役", "en": "hazard setter"},
    "hazard_control": {"zh": "除钉", "ja": "設置技対策", "en": "hazard control"},
    "pivot": {"zh": "中转", "ja": "対面操作", "en": "pivot"},
    "recovery": {"zh": "回复", "ja": "回復", "en": "recovery"},
    "screens": {"zh": "墙类减伤", "ja": "壁", "en": "screens"},
    "disruption": {"zh": "干扰", "ja": "妨害", "en": "disruption"},
    "weather_rewrite": {"zh": "天气改写", "ja": "天候書き換え", "en": "weather rewrite"},
    "terrain_control": {"zh": "场地控制", "ja": "フィールド管理", "en": "terrain control"},
    "status": {"zh": "异常状态", "ja": "状態異常", "en": "status pressure"},
    "setup": {"zh": "强化手段", "ja": "積み技", "en": "setup"},
    "partner_support": {"zh": "同伴支援", "ja": "味方支援", "en": "partner support"},
    "side_protect": {"zh": "全体防护", "ja": "全体技対策", "en": "side protection"},
}
# Report fields the reading is expected to cite. The wording matches the page's own column
# headers so the prose and the table under it read as one document.
_FIELD_TERMS: dict[str, dict[str, str]] = {
    "observedFloor": {"zh": "观测下界", "ja": "観測下限", "en": "observed floor"},
    "witnessVariantIds": {"zh": "对应的实战配置", "ja": "該当する実型", "en": "witness builds"},
    "witness": {"zh": "对应的实战配置", "ja": "該当する実型"},
    "witnesses": {"zh": "对应的实战配置", "ja": "該当する実型"},
    "floorBy": {"zh": "提供应对的成员", "ja": "対応を担うメンバー",
                "en": "the members supplying that answer"},
    "representativeGrade": {"zh": "代表配置的应对等级", "ja": "代表型に対する評価",
                            "en": "the representative build's grade"},
    "representedCoverage": {"zh": "真实队伍样本覆盖率", "ja": "実チームサンプルの網羅率",
                            "en": "sample coverage"},
    "calculationComplete": {"zh": "计算完整性", "ja": "計算の完全性",
                            "en": "calculation completeness"},
    "usageRank": {"zh": "使用率排名", "ja": "使用率順位", "en": "usage rank"},
    "hardGaps": {"zh": "属性克制盲点", "ja": "範囲の盲点", "en": "coverage blind spots"},
    "stabTypes": {"zh": "本系打点", "ja": "タイプ一致の打点", "en": "STAB coverage"},
    "otherTypes": {"zh": "非本系打点", "ja": "タイプ不一致の打点", "en": "off-STAB coverage"},
    "byAttackType": {"zh": "按攻击属性的防守弱点", "ja": "攻撃タイプ別の弱点",
                     "en": "the weakness rows"},
    "byOpponent": {"zh": "逐对手应对等级", "ja": "相手ごとの評価", "en": "the per-opponent grades"},
    "orderUnderTrickRoom": {"zh": "戏法空间下的速度顺序", "ja": "トリックルーム下の素早さ順",
                            "en": "the Trick Room speed order"},
    "assumedNeutral": {"zh": "按中性性格假定", "ja": "無補正として仮定", "en": "assumed neutral"},
    "incompleteMembers": {"zh": "配置未知的成员", "ja": "型が不明なメンバー",
                          "en": "the members with an unknown set"},
    "coverageConfirmed": {"zh": "功能覆盖已确认", "ja": "機能カバーの確認状況",
                          "en": "coverage confirmed"},
    "gapsConfirmed": {"zh": "盲点已确认", "ja": "盲点の確認状況", "en": "gaps confirmed"},
    "attentionCalibration": {"zh": "注意等级校准", "ja": "注目度の較正",
                             "en": "the attention calibration"},
    "expectationReason": {"zh": "注意等级依据", "ja": "注目度の根拠", "en": "the attention reason"},
    "bearers": {"zh": "承担该功能的成员", "ja": "その機能を担うメンバー",
                "en": "the members providing it"},
    "topK": {"zh": "统计的对手数量", "ja": "対象とした相手数", "en": "the opponent count"},
    # Diagnosis tool and receipt names an assisted reading can echo.
    "test_change": {"zh": "副本复验", "ja": "コピーでの検証", "en": "the copy test"},
    "tune_member": {"zh": "SP 调校", "ja": "SP調整", "en": "SP tuning"},
    "team_evidence": {"zh": "证据读取", "ja": "根拠の読み取り", "en": "the evidence read"},
    "member_options": {"zh": "候选配置查询", "ja": "候補の照会", "en": "the option lookup"},
    "selection_options": {"zh": "选出枚举", "ja": "選出の列挙", "en": "the selection enumeration"},
    "comparisonPerformed": {"zh": "前后对比", "ja": "前後比較", "en": "the before/after comparison"},
    "currentTurnComparisonPerformed": {"zh": "本轮前后对比", "ja": "今回の前後比較",
                                       "en": "this turn's before/after comparison"},
    "allThresholdsMet": {"zh": "阈值是否全部达成", "ja": "閾値の達成状況", "en": "whether every threshold was met"},
    "tuningId": {"zh": "调校回执", "ja": "調整の記録", "en": "the tuning receipt"},
    "verificationId": {"zh": "复验回执", "ja": "検証の記録", "en": "the test receipt"},
    "wall_no_ko": {"zh": "能挡住但无法击倒", "ja": "受けられるが倒せない", "en": "walls it without a KO"},
    "loss": {"zh": "落败", "ja": "負け"},
    "verifiedChanges": {"zh": "本轮复验", "ja": "今回の検証", "en": "this turn's tests"},
    "previousVerifiedChanges": {"zh": "此前的复验", "ja": "以前の検証", "en": "the earlier tests"},
    "readEvidence": {"zh": "已读取的证据", "ja": "読み取った根拠", "en": "the evidence read"},
    "goalTargets": {"zh": "目标对象", "ja": "目標の対象", "en": "the named targets"},
    "teamFloors": {"zh": "整队观测下限", "ja": "チーム全体の観測下限", "en": "the team floors"},
    "teamFloorChanges": {"zh": "整队观测下限变化", "ja": "チーム下限の変化", "en": "the team-floor changes"},
    "memberCellChanges": {"zh": "成员格变化", "ja": "メンバー評価の変化", "en": "the member-cell changes"},
    "slotDuty": {"zh": "静态 CHECK 承担", "ja": "静的CHECK担当", "en": "static CHECK duty"},
    "slot_duty": {"zh": "静态 CHECK 承担", "ja": "静的CHECK担当", "en": "static CHECK duty"},
    "slotDutyChanges": {"zh": "静态 CHECK 承担变化", "ja": "静的CHECK担当の変化", "en": "static CHECK duty changes"},
    "essentialOpponents": {"zh": "必需见证对手", "ja": "必須対応相手", "en": "essential witness opponents"},
    "essential_opponents": {"zh": "必需见证对手", "ja": "必須対応相手", "en": "essential witness opponents"},
    "eligibleOpponents": {"zh": "可替见证对手", "ja": "代替可能相手", "en": "replaceable witness opponents"},
    "eligible_opponents": {"zh": "可替见证对手", "ja": "代替可能相手", "en": "replaceable witness opponents"},
    "essentialCount": {"zh": "必需承担数", "ja": "必須担当数", "en": "essential witness count"},
    "essential_count": {"zh": "必需承担数", "ja": "必須担当数", "en": "essential witness count"},
    "eligibleCount": {"zh": "可替承担数", "ja": "代替可能担当数", "en": "replaceable witness count"},
    "eligible_count": {"zh": "可替承担数", "ja": "代替可能担当数", "en": "replaceable witness count"},
    "opponentsConsidered": {"zh": "可判定对手数", "ja": "判定対象相手数", "en": "assessable opponents"},
    "opponents_considered": {"zh": "可判定对手数", "ja": "判定対象相手数", "en": "assessable opponents"},
    "weakOpponentsDuty": {"zh": "弱势对位静态承担", "ja": "不利対面での静的担当", "en": "weak-matchup static CHECK duty"},
    "weak_opponents_duty": {"zh": "弱势对位静态承担", "ja": "不利対面での静的担当", "en": "weak-matchup static CHECK duty"},
    "weakOpponentsAnchor": {"zh": "改前弱势对位", "ja": "変更前の不利対面", "en": "pre-change weak matchups"},
    "megaConflict": {"zh": "Mega 互斥", "ja": "メガ枠競合", "en": "Mega conflict"},
    "mega_conflict": {"zh": "Mega 互斥", "ja": "メガ枠競合", "en": "Mega conflict"},
    "pickSizeInsufficient": {"zh": "选出人数不足", "ja": "選出数不足", "en": "insufficient pick size"},
    "pick_size_insufficient": {"zh": "选出人数不足", "ja": "選出数不足", "en": "insufficient pick size"},
    "allC0": {"zh": "全 C0 无正应对", "ja": "全C0", "en": "all-C0 matchups"},
    "all_c0": {"zh": "全 C0 无正应对", "ja": "全C0", "en": "all-C0 matchups"},
    "unassigned": {"zh": "静态 CHECK 无承担", "ja": "静的CHECK担当なし"},
    "unassessed": {"zh": "未纳入判定范围", "ja": "判定対象外"},
}
# Section paths. The bare one-word sections are CJK-only entries: `defense` or `checks` alone is
# an ordinary English word that an English answer may legitimately use, while in zh/ja prose it
# can only be an echoed key.
_SECTION_TERMS: dict[str, dict[str, str]] = {
    "roles.coverage": {"zh": "功能覆盖", "ja": "機能カバー", "en": "the coverage checklist"},
    "offense.hardGaps": {"zh": "属性克制盲点", "ja": "範囲の盲点", "en": "the coverage blind spots"},
    "checks.byOpponent": {"zh": "逐对手应对等级", "ja": "相手ごとの評価",
                          "en": "the per-opponent grades"},
    "defense.byAttackType": {"zh": "防守弱点", "ja": "防御面の弱点", "en": "the weakness rows"},
    "speed.order": {"zh": "速度顺序", "ja": "素早さ順", "en": "the speed order"},
    "roles": {"zh": "功能覆盖", "ja": "機能カバー"},
    "coverage": {"zh": "功能覆盖", "ja": "機能カバー"},
    "checks": {"zh": "对位应对等级", "ja": "対面評価"},
    "offense": {"zh": "进攻打点", "ja": "攻撃範囲"},
    "defense": {"zh": "防守弱点", "ja": "防御面の弱点"},
    "legality": {"zh": "合法性", "ja": "ルール適合"},
}
# Attention levels: non-prescriptive public wording, never the wire enum.
_ATTENTION_TERMS: dict[str, dict[str, str]] = {
    "required": {"zh": "重点关注", "ja": "要確認", "en": "worth a close look"},
    "priority": {"zh": "重点关注", "ja": "要確認", "en": "worth a close look"},
    "optional": {"zh": "按需关注", "ja": "必要に応じて", "en": "situational"},
    "situational": {"zh": "按需关注", "ja": "必要に応じて"},
}
_PRESENT_TERMS: dict[bool, dict[str, str]] = {
    True: {"zh": "已具备", "ja": "あり", "en": "present"},
    False: {"zh": "未检测到", "ja": "検出なし", "en": "not detected"},
}
# `via` / member-signal prefixes: the entity name after the colon stays English canonical.
_VIA_TERMS: dict[str, dict[str, str]] = {
    "move": {"zh": "招式", "ja": "技", "en": "move"},
    "item": {"zh": "道具", "ja": "持ち物", "en": "item"},
    "ability": {"zh": "特性", "ja": "特性", "en": "ability"},
}


def _term(table: dict[str, dict[str, str]], token: str, lang: str) -> str | None:
    return (table.get(token) or {}).get(lang)


def _localize_via(raw: Any, lang: str) -> Any:
    """`ability:Grassy Surge` -> `特性：Grassy Surge`. The prefix is an identifier, the name is
    an entity: localize the first, never the second."""
    if not isinstance(raw, str) or not raw:
        return raw
    out: list[str] = []
    for part in raw.split(", "):
        kind, sep, name = part.partition(":")
        label = _term(_VIA_TERMS, kind, lang)
        if label is None:
            out.append(part)
        elif sep and name:
            out.append(f"{label}: {name}" if lang == "en" else f"{label}：{name}")
        else:
            out.append(label)
    return ", ".join(out)


def _localize_signal(raw: Any, lang: str) -> Any:
    if not isinstance(raw, str):
        return raw
    if ":" in raw:
        return _localize_via(raw, lang)
    return _term(_ROLE_TERMS, raw, lang) or raw


def _is_machine_token(token: str) -> bool:
    """True for tokens no natural sentence produces: snake_case, camelCase, a dotted path."""
    return "_" in token or "." in token or any(c.isupper() for c in token)


def _diagnose_explain_projection(report: dict, lang: str = "en") -> dict:
    """Compact model-facing report that keeps every opponent roll-up but drops the
    6-member damage cells. The deterministic API/UI still receives the complete grid.

    With top-30 checks the cells dominate the payload (~170 KB). Keep the deterministic
    roll-ups for all 30. The prose layer must not reverse-engineer a grade from selected cells:
    partial evidence encouraged confident but incorrect causal explanations in real calls.
    """
    trimmed = {k: report.get(k) for k in
               ("analysis", "legality", "defense", "offense", "speed", "roles", "checks")}
    roles = trimmed.get("roles")
    if isinstance(roles, dict) and isinstance(roles.get("coverage"), list):
        coverage = []
        for entry in roles["coverage"]:
            if not isinstance(entry, dict):
                continue
            # SITUATIONAL absences are normal in the format and must never surface as problems.
            # Removing them from the payload is surer than asking the prose layer to ignore them.
            if not entry.get("present") and entry.get("expectation") == "situational":
                continue
            key = str(entry.get("key") or "")
            projected = {k: v for k, v in entry.items() if k != "key"}
            projected["label"] = _term(_ROLE_TERMS, key, lang) or entry.get("label") or key
            projected["bearers"] = [
                {**b, "via": _localize_via(b.get("via"), lang)} if isinstance(b, dict) else b
                for b in (entry.get("bearers") or [])]
            coverage.append(projected)
        members = [{**m, "signals": [_localize_signal(sig, lang) for sig in (m.get("signals") or [])]}
                   if isinstance(m, dict) else m
                   for m in (roles.get("members") or [])]
        trimmed["roles"] = {**roles, "coverage": coverage, "members": members}
    checks = trimmed.get("checks")
    if isinstance(checks, dict):
        source_rows = [row for row in (checks.get("byOpponent") or [])
                       if isinstance(row, dict)]

        rows = []
        for row in source_rows:
            if not isinstance(row, dict):
                continue
            projected = {k: row.get(k) for k in
                         ("ref", "opponent", "usageRank", "observedFloor", "witnessVariantIds",
                          "floorBy", "representativeGrade", "representedCoverage",
                          "calculationComplete")}
            rows.append(projected)
        slot_duty = checks.get("slotDuty")
        projected_duty = None
        if isinstance(slot_duty, dict):
            projected_duty = {
                "opponentsConsidered": slot_duty.get("opponentsConsidered"),
                "opponentsTotal": slot_duty.get("opponentsTotal"),
                "unassessed": slot_duty.get("unassessed"),
                "members": [{
                    "species": m.get("species"),
                    "essentialCount": m.get("essentialCount"),
                    "essentialOpponents": m.get("essentialOpponents"),
                    "eligibleCount": m.get("eligibleCount"),
                    "eligibleOpponents": m.get("eligibleOpponents"),
                    "unassigned": m.get("unassigned"),
                } for m in (slot_duty.get("members") or []) if isinstance(m, dict)],
            }
        trimmed["checks"] = {
            "topK": checks.get("topK"),
            "confidence": checks.get("confidence"),
            "byOpponent": rows,
            **({"slotDuty": projected_duty} if projected_duty else {}),
        }
    return trimmed


def _scrub_internal_tokens(text: str, lang: str) -> str:
    """Last-resort guard: rewrite every internal identifier the model echoed into the public
    wording the page uses.

    The payload no longer carries role keys and the prompt forbids field names outright, but an
    upstream model can still copy an identifier out of the field guide. A reading that says
    "observedFloor 为 C0" or "speed_control 只系于…" is reporting the JSON, not the team, so the
    rewrite is deterministic rather than advisory. English answers keep ordinary words such as
    `defense` or `setup` and only lose the machine-shaped tokens; in zh/ja prose an English word
    from these tables can only be an echo, so all of them are rewritten.
    """
    lang = lang if lang in ("zh", "ja", "en") else "en"
    for flag, terms in _PRESENT_TERMS.items():
        word = terms.get(lang)
        if word:
            text = re.sub(rf"`?\bpresent\s*=\s*{str(flag).lower()}\b`?", word, text,
                          flags=re.IGNORECASE)
    mapping: dict[str, str] = {}
    for table in (_SECTION_TERMS, _FIELD_TERMS, _ROLE_TERMS, _ATTENTION_TERMS):
        for token, terms in table.items():
            word = terms.get(lang)
            if word and (lang != "en" or _is_machine_token(token)):
                mapping[token] = word
    if not mapping:
        return text
    # Longest first so `roles.coverage` wins over `roles`; the trailing lookahead independently
    # stops a prefix from matching inside a longer path. Case-sensitive on purpose: the move
    # `Protect` and the role key `protect` differ only by case.
    alternation = "|".join(re.escape(t) for t in sorted(mapping, key=len, reverse=True))
    # ASCII boundaries: an echo written flush against CJK ("为wall_no_ko") is still an echo. A space
    # the model set around it goes too when the replacement and its neighbour are both CJK.
    pattern = re.compile(rf"( ?)`?(?<![A-Za-z0-9_.])({alternation})(?![A-Za-z0-9_.])`?( ?)")

    def swap(m: re.Match) -> str:
        word = mapping[m.group(2)]
        before, after = m.string[m.start() - 1:m.start()], m.string[m.end():m.end() + 1]
        lead = "" if _CJK.match(word[0]) and _CJK.match(before or "x") else m.group(1)
        tail = "" if _CJK.match(word[-1]) and _CJK.match(after or "x") else m.group(3)
        return lead + word + tail

    return pattern.sub(swap, text)


def explain_diagnose(provider: LlmProvider, report: dict, lang: str, executor=None) -> tuple[str, int]:
    """One tool-less LLM call turning a diagnose report's facts into a short reading
    (the local agent's interpretation layer, ported as an OPT-IN online add-on). Returns
    (text, tokens burned); raises LlmUnavailable / QaFailed like the QA pipeline."""
    from ..team_evidence import input_requirements

    if any(m["missingFields"] for m in input_requirements(report.get("team") or {})) \
            or (report.get("analysis") or {}).get("status") == "needs_input":
        raise QaFailed("diagnose needs input", 0)
    if executor is not None:
        from .diagnosis import explain
        return explain(provider, report, lang, executor)
    trimmed = _diagnose_explain_projection(report, lang)
    # State the complete user team explicitly and FIRST. The richer thinking profile needs
    # the actual sets to explain a plan rather than emitting a generic coverage summary; this
    # is the visitor's own submitted data, not private metagame evidence.
    team = [{k: m.get(k) for k in
             ("species", "item", "ability", "nature", "moves", "spread", "completeness")}
            for m in ((report.get("team") or {}).get("pokemon") or [])
            if isinstance(m, dict) and m.get("species")]
    fmt = (report.get("team") or {}).get("format")
    if fmt not in ("single", "double"):
        raise QaFailed("diagnose format missing", 0)
    trimmed = {"team": {"format": fmt, "pickSize": 4 if fmt == "double" else 3,
                        "pokemon": team}, **trimmed}
    thinking = getattr(provider, "thinking_enabled", False)
    report_json = clip_json(trimmed, cap=DIAGNOSE_EXPLAIN_INPUT_BYTES)
    user_content = f"[lang={lang}] [report]{report_json}\n[/report]"
    if thinking:
        # Repeat the high-risk constraints AFTER the data: long system prompts are easy for a
        # reasoning model to dilute while drafting a lengthy answer; the final user contract is
        # the closest instruction to the completion.
        user_content += "\n" + DIAGNOSE_EXPLAIN_THINKING_USER_CONTRACT
    messages = [
        {"role": "system", "content": DIAGNOSE_EXPLAIN_PROMPT
         + (DIAGNOSE_EXPLAIN_THINKING_PROFILE if thinking else "")},
        {"role": "user", "content": user_content},
    ]
    max_tokens = (DIAGNOSE_EXPLAIN_THINKING_MAX_TOKENS
                  if thinking
                  else DIAGNOSE_EXPLAIN_MAX_TOKENS)
    timeout = (DIAGNOSE_EXPLAIN_THINKING_TIMEOUT
               if thinking
               else QA_LLM_TIMEOUT)
    result = provider.chat(messages, [], max_tokens=max_tokens,
                           tool_choice="none", timeout=timeout)
    tokens = result.prompt_tokens + result.completion_tokens
    text = _strip_markdown(str(result.message.get("content") or "").strip())
    text = _scrub_internal_tokens(text, lang)
    if not text:
        raise QaFailed("empty diagnose explanation", tokens)
    _reject_tool_markup(text, tokens)
    return text, tokens


FOLLOWUP_NOTE = (
    "\n[host note: this is a follow-up clarifying or adjusting the previous question above. "
    "Call the relevant tool(s) again with the updated condition(s) rather than guessing numbers "
    "from memory; preserve unchanged entities and details from the previous turn.]"
)


QA_MAX_TRANSCRIPT_TURNS = 20
QA_MAX_TRANSCRIPT_BYTES = 96_000


def _trim_transcript_turns(messages: list[dict]) -> list[dict]:
    """Keep whole user->assistant turn groups within turn and byte ceilings so tool_call pairings
    never break and very long follow-up threads never overflow the per-request token budget."""
    groups: list[list[dict]] = []
    for m in messages:
        if m.get("role") == "user" or not groups:
            groups.append([m])
        else:
            groups[-1].append(m)
    # Count each group once, newest first. An oversized latest tool trace can still
    # retain the user's question and the final answer without dangling tool calls.
    kept = []
    remaining = QA_MAX_TRANSCRIPT_BYTES - 1
    for group in reversed(groups[-QA_MAX_TRANSCRIPT_TURNS:]):
        size = len(json.dumps(group, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) - 1
        if size > remaining:
            if not kept and len(group) > 2:
                return _trim_transcript_turns([group[0], group[-1]])
            break
        kept.append(group)
        remaining -= size
    return [m for group in reversed(kept) for m in group]


def _compact_transcript(
    prior: list[dict] | None,
    new_turns: list[dict],
    final_answer: str,
) -> list[dict]:
    """Build a clean, cache-friendly conversation transcript (without system prompt or forced-final nudges)."""
    out: list[dict] = [dict(m) for m in (prior or [])]
    i = 0
    while i < len(new_turns):
        m = new_turns[i]
        role = m.get("role")
        if role == "user":
            content = str(m.get("content") or "")
            if content in (FINAL_TURN, FINAL_RETRY):
                i += 1
                continue
            out.append({"role": "user", "content": content})
        elif role == "assistant" and m.get("tool_calls"):
            clean_calls = []
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                clean_calls.append({
                    "id": str(tc.get("id") or ""),
                    "type": "function",
                    "function": {
                        "name": str(fn.get("name") or ""),
                        "arguments": str(fn.get("arguments") or "{}"),
                    },
                })
            out.append({"role": "assistant", "content": m.get("content") or None, "tool_calls": clean_calls})
        elif role == "tool":
            out.append({
                "role": "tool",
                "tool_call_id": str(m.get("tool_call_id") or ""),
                "content": str(m.get("content") or ""),
            })
        i += 1
    out.append({"role": "assistant", "content": final_answer})
    return _trim_transcript_turns(out)


def answer(pool: Any, provider: LlmProvider, question: str, lang: str,
           on_progress: Callable[[dict], None] | None = None,
           consume_team_code: Callable[[], None] | None = None,
           projection_dir: Path | None = None,
           prior_messages: list[dict] | None = None) -> dict:
    """Run the full pipeline. Returns {"answer", "toolTrace", "grounded", "tokens"} plus the
    metric split the §9 benchmark consumes ("promptTokens"/"completionTokens"/"cacheHitTokens"/
    "llmCalls"/"toolBytes"); raises QaFailed (tokens attached) when the model never produces
    usable content. `grounded` is True only when a tool actually ran — an ungrounded reply is a
    refusal/decline, never a Champions fact (design §7.2).

    When `prior_messages` is supplied (a host-owned short-lived follow-up context), the byte-stable
    system prompt + prior turn transcript form an upstream-cacheable prefix."""
    from ..team_code import skill as team_code_skill
    supplied_codes = frozenset(code.upper() for code in team_code_skill().explicit_codes(question))
    prior = list(prior_messages or [])
    followup_hint = FOLLOWUP_NOTE if prior else ""
    opening_user = {
        "role": "user",
        "content": (
            f"[lang={lang}] {question}{followup_hint}"
            f"{_population_hint(question)}{_battle_spec_hint(question)}{_entity_grounding_hint(question)}"
        ),
    }
    messages: list[dict] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        *prior,
        opening_user,
    ]
    turn_start_idx = 1 + len(prior)
    trace: list[dict] = []
    tokens = 0
    metrics = {"promptTokens": 0, "completionTokens": 0, "cacheHitTokens": 0,
               "llmCalls": 0, "toolBytes": 0, "usageKnown": True,
               "model": str(getattr(provider, "model", "") or "")}
    deadline = time.monotonic() + QA_DEADLINE_SECONDS
    answered: set[str] = set()      # name + canonical arguments of every executed call
    final_turn = corrected = False
    round_no = 0

    def report() -> None:
        if on_progress is None:
            return
        try:
            on_progress({"toolTrace": [dict(entry) for entry in trace], "round": round_no})
        except Exception:   # a progress listener must never cost the answer
            pass

    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise QaFailed("qa deadline exceeded", tokens)
        report()
        # Force the closing synthesis on the last allowed round OR once the token ceiling is
        # crossed — no further tool spend, one final tool_choice=none call to answer.
        final = round_no >= QA_MAX_ROUNDS or tokens >= QA_MAX_REQUEST_TOKENS
        if final and not final_turn:
            # The forced-final call may carry no tool definitions (the Anthropic route drops them), yet the
            # transcript is full of tool calls; told nothing, the model writes its next call out
            # as text (seen live: <tool_call><function=meta_detail>…). Say the tools are gone.
            messages.append({"role": "user", "content": FINAL_TURN})
            final_turn = True
        try:
            result: ChatResult = provider.chat(
                messages, TOOLS, max_tokens=QA_MAX_ANSWER_TOKENS,
                tool_choice="none" if final else "auto",
                timeout=min(QA_LLM_TIMEOUT, rem))
        except LlmUnavailable as e:
            e.tokens = tokens        # earlier rounds already cost money — settle them truthfully
            e.usage_known = bool(metrics["usageKnown"])
            raise
        tokens += result.prompt_tokens + result.completion_tokens
        metrics["promptTokens"] += result.prompt_tokens
        metrics["completionTokens"] += result.completion_tokens
        metrics["cacheHitTokens"] += result.cache_hit_tokens
        metrics["llmCalls"] += 1
        if not getattr(result, "usage_known", True):
            metrics["usageKnown"] = False
        if getattr(result, "model", None):
            metrics["model"] = str(result.model)
        msg = result.message
        calls = [] if final else msg.get("tool_calls") or []
        if not calls:
            content = _strip_markdown(str(msg.get("content") or "").strip())
            reaching = bool(msg.get("tool_calls")) or bool(_TOOL_MARKUP.search(content))
            if final and reaching and not corrected and deadline - time.monotonic() > 5:
                # Still reaching for a tool: show it the attempt and ask once more for prose.
                corrected = True
                messages.append({"role": "assistant", "content": content or "(tool call)"})
                messages.append({"role": "user", "content": FINAL_RETRY})
                continue
            if not content:
                raise QaFailed("model kept requesting tools past the forced-final round"
                               if reaching else "model returned an empty answer", tokens)
            _reject_tool_markup(content, tokens)
            clean_answer = _ground_answer_species(_scrub_answer(content, lang), trace, messages)
            return {"answer": clean_answer, "toolTrace": trace,
                    "grounded": bool(trace), "tokens": tokens,
                    "_transcript": _compact_transcript(prior, messages[turn_start_idx:], clean_answer),
                    **metrics}
        # Every tool_call id MUST get a tool message back (API contract), including the
        # ones past the per-round cap or the deadline — those get an error instead of execution.
        messages.append(msg)
        for i, tc in enumerate(calls):
            fn = tc.get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
                if not isinstance(args, dict):
                    args = {}
            except ValueError:
                args = {}
            key = f"{fn.get('name')}:{json.dumps(args, ensure_ascii=False, sort_keys=True)}"
            if i >= QA_MAX_CALLS_PER_ROUND:
                content = json.dumps({"error": "per-round tool budget exceeded"})
            elif key in answered:
                # A repeat cannot add facts; running it again only spends a round.
                content = json.dumps({"note": "this exact call was already answered above; "
                                              "use that result"})
            elif (rem := deadline - time.monotonic()) <= 1:
                content = json.dumps({"error": "deadline exceeded"})
            else:
                answered.add(key)
                traced, content = _run_tool(pool, str(fn.get("name") or ""), args,
                                            timeout=min(QA_TOOL_TIMEOUT, rem), budget=rem,
                                            supplied_codes=supplied_codes, consume_team_code=consume_team_code,
                                            projection_dir=projection_dir, question=question)
                metrics["toolBytes"] += len(content.encode("utf-8"))
                if traced is not None:
                    trace.append({"tool": traced[0], "label": traced[1],
                                  **({"params": traced[2]} if traced[2] is not None else {})})
                    report()
            messages.append({"role": "tool", "tool_call_id": str(tc.get("id") or ""),
                             "content": content})
        round_no += 1
