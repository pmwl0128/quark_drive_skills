#!/usr/bin/env python
"""Pure cliff math for the tune operator — no ncp/meta/dex calls here.

Everything in this module is deterministic and unit-testable in isolation:
  - Champions speed is a closed form (verified against ncp), so speed cliffs need no calculator.
  - Survival cliffs are solved by a monotonic min-SP search over a damage predicate the caller
    supplies (tune.py wires that to ncp); the search logic itself is pure.
  - Nature candidates are bounded by stat semantics and observed nature usage.
  - Diagnostic bulk headroom is a coarse stat-derived label used outside Tune.
"""
from __future__ import annotations

from typing import Callable

from rules import get_ruleset

# Single source of truth for the per-stat SP cap: the registration ruleset (rules.py). Previously
# this was a second hardcoded `32` that had to be hand-synced with rules.sp_per_stat_cap; a future
# ruleset change now updates both at once (audit 2026-06-21).
SP_CAP = get_ruleset().sp_per_stat_cap

# Natures that shift Speed by +/-10% (Champions uses the standard nature table).
_SPE_UP = {"Timid", "Hasty", "Jolly", "Naive"}
_SPE_DOWN = {"Brave", "Relaxed", "Quiet", "Sassy"}
SPE_DOWN_NATURES = _SPE_DOWN     # public alias: a -Speed modal makes a "fast variant" unrealistic
                                 # (Trick Room / slow build). Single source for matchup + oppcache.

# Full standard nature table: nature -> (boosted stat +10%, penalised stat -10%). Spread keys
# (atk/def/spa/spd/spe; HP never participates). Neutral natures shift nothing. Single source of truth
# for the nature-lane logic — kept here next to champ_speed (the other nature math).
NATURE_MOD: dict[str, tuple[str | None, str | None]] = {
    "Adamant": ("atk", "spa"), "Lonely": ("atk", "def"), "Brave": ("atk", "spe"), "Naughty": ("atk", "spd"),
    "Bold": ("def", "atk"), "Impish": ("def", "spa"), "Relaxed": ("def", "spe"), "Lax": ("def", "spd"),
    "Modest": ("spa", "atk"), "Mild": ("spa", "def"), "Quiet": ("spa", "spe"), "Rash": ("spa", "spd"),
    "Calm": ("spd", "atk"), "Gentle": ("spd", "def"), "Sassy": ("spd", "spe"), "Careful": ("spd", "spa"),
    "Timid": ("spe", "atk"), "Hasty": ("spe", "def"), "Jolly": ("spe", "spa"), "Naive": ("spe", "spd"),
    "Hardy": (None, None), "Docile": (None, None), "Serious": (None, None),
    "Bashful": (None, None), "Quirky": (None, None),
}
_LEAN_OFFENSE = {"physical": {"atk"}, "special": {"spa"}, "mixed": {"atk", "spa"}}
_UNUSED_OFFENSE = {"physical": "spa", "special": "atk"}   # the offensive stat safe to penalise


def nature_mod(nature: str | None, stat: str) -> int:
    """+1 if `nature` boosts `stat`, -1 if it penalises it, 0 otherwise (incl. neutral natures)."""
    plus, minus = NATURE_MOD.get(nature, (None, None))
    return 1 if plus == stat else -1 if minus == stat else 0


def candidate_natures(target_stat: str, current_nature: str | None, *,
                      invested_stats: set[str], offense_lean: str | None,
                      meta_natures: set[str]) -> list[dict]:
    """Bounded nature lanes that improve `target_stat` vs `current_nature` — PURE, no SP
    solving here. **REALITY GATE FIRST**: a candidate is considered only if it appears in `meta_natures`
    (the natures real players actually run on this species, ~2%+ usage). Natures nobody runs — most of
    the abstract table, e.g. a -Def or off-role nature on a sweeper — are NEVER proposed; this replaces
    the old synthetic 'defense-reducing is rare' heuristic with real usage. Among the meta-real, targeted
    candidates (the +target natures + the de-penalty lane that keeps the current boost) it classifies
    each `propose` | `summarize` | `locked` (penalty hits a stat THIS build uses / -Speed lockdown).
    Returns [] when meta lists no improving alternative (incl. a meta miss — lanes can't be grounded)."""
    if not meta_natures:
        return []                                        # no real usage data -> no grounded lanes
    offense_stats = _LEAN_OFFENSE.get(offense_lean or "", set())
    cur_plus, cur_minus = NATURE_MOD.get(current_nature, (None, None))
    cur_is_spe_down = cur_minus == "spe"
    safe = _UNUSED_OFFENSE.get(offense_lean or "")

    names: list[str] = [n for n, (p, _m) in NATURE_MOD.items() if p == target_stat]
    if cur_minus == target_stat and cur_plus and safe:   # de-penalty lane: keep cur boost, penalty -> safe
        names += [n for n, (p, m) in NATURE_MOD.items() if p == cur_plus and m == safe]

    lanes: list[dict] = []
    seen: set[str] = set()
    for n in names:
        if n == current_nature or n in seen or n not in meta_natures:   # REALITY GATE: real players only
            continue
        seen.add(n)
        plus, minus = NATURE_MOD[n]
        if nature_mod(n, target_stat) <= nature_mod(current_nature, target_stat):
            continue                                     # must STRICTLY improve the target
        if cur_is_spe_down:
            # -Speed (Trick Room / weather) build: the slow is load-bearing. A nature that KEEPS it slow
            # (-Spe) fits and is proposed; one that would change Speed is locked (don't auto-un-slow it).
            if minus == "spe":
                status, reason = "propose", "keeps the build slow (-Speed); fits a Trick Room/weather build"
            else:
                status, reason = "locked", "member is -Speed (suspected Trick Room/weather build); speed-nature lanes not auto-proposed"
        elif not minus:
            status, reason = "propose", "neutral nature"
        elif minus == safe:                              # the ONE genuinely-free penalty: the offensive
            #                                              stat this build doesn't attack with (e.g. -SpA on a pure physical attacker)
            status, reason = "propose", f"meta-run nature; penalty -{minus} lands on the offensive stat this build doesn't use"
        elif minus in invested_stats:
            status, reason = "summarize", f"meta-run nature, but its penalty -{minus} hits an invested stat"
        elif minus in offense_stats:
            status, reason = "summarize", f"meta-run nature, but its penalty -{minus} hits your offensive stat"
        else:
            # def/spd = defensive bulk, spe = Speed (on a non-slow build): USED even when uninvested (an
            # uninvested defensive stat still takes hits), so this is a cost to weigh, never 'free' — the
            # mislabel ('a stat this build doesn't use') was the audit 2026-06-24 finding.
            cost = "defensive bulk" if minus in ("def", "spd") else "Speed" if minus == "spe" else f"-{minus}"
            status, reason = "summarize", f"meta-run nature; penalty -{minus} costs {cost} (used even when uninvested)"
        # Carry the real meta usage % of this nature on the species (when meta_natures is the dict from
        # nature_distribution) so a 2%-run lane isn't read as equal to a 60%-run one (audit 2026-06-24).
        meta_pct = meta_natures.get(n) if isinstance(meta_natures, dict) else None
        lanes.append({"nature": n, "plus_stat": plus, "penalty_stat": minus, "status": status,
                      "reason": reason, "meta_pct": meta_pct})
    return lanes


def candidate_underspeed_natures(current_nature: str | None, *,
                                 invested_stats: set[str], offense_lean: str | None,
                                 meta_natures: set[str] | dict[str, float]) -> list[dict]:
    """Bounded nature lanes that LOWER Speed vs `current_nature` (for Trick Room under-speeding).

    Mirrors `candidate_natures`: meta-observed reality gate first, explicit opportunity-cost
    classification (`propose` vs `summarize`). Only natures with strictly lower Speed modifier
    than `current_nature` are considered (+Spe -> neutral/-Spe, or neutral -> -Spe).
    """
    if not meta_natures:
        return []
    cur_spe_mod = nature_mod(current_nature, "spe")
    if cur_spe_mod <= -1:
        return []
    offense_stats = _LEAN_OFFENSE.get(offense_lean or "", set())
    names: list[str] = [n for n, (_p, m) in NATURE_MOD.items() if m == "spe"]
    if cur_spe_mod > 0:
        # Dropping from +Spe to neutral also lowers Speed without taking a defensive/offensive penalty.
        names += [n for n, (p, m) in NATURE_MOD.items() if p is None and m is None]

    lanes: list[dict] = []
    seen: set[str] = set()
    for n in names:
        if n == current_nature or n in seen or n not in meta_natures:
            continue
        seen.add(n)
        if nature_mod(n, "spe") >= cur_spe_mod:
            continue
        plus, minus = NATURE_MOD[n]
        if plus is None and minus is None:
            status, reason = "propose", "meta-run neutral nature; removes +10% Speed boost"
        elif plus in offense_stats or plus in invested_stats or plus in ("def", "spd"):
            status, reason = "propose", f"meta-run -Speed nature (+{plus}/-spe) for Trick Room"
        else:
            status, reason = "summarize", f"meta-run -Speed nature (+{plus}/-spe); boosts an uninvested stat"
        meta_pct = meta_natures.get(n) if isinstance(meta_natures, dict) else None
        lanes.append({"nature": n, "plus_stat": plus, "penalty_stat": minus, "status": status,
                      "reason": reason, "meta_pct": meta_pct})
    return lanes


def champ_speed(base: int, sp: int, nature: str | None = None) -> int:
    """Champions raw Speed: floor((floor((base*2+31)/2) + 5 + sp) * natureMod). Integer-exact."""
    val = ((base * 2 + 31) * 50) // 100 + 5 + sp
    if nature in _SPE_UP:
        return val * 11 // 10
    if nature in _SPE_DOWN:
        return val * 9 // 10
    return val


# Single source of truth for speed modifiers, shared by every operator that compares Speed
# (matchup's "who is faster", diagnose's speed landscape). Keeping these here — next to champ_speed —
# stops the bug where matchup computed bare Speed while diagnose applied Choice Scarf, so the same
# Pokemon was reported at two different speeds (audit retro 2026-06-22).
SPEED_ITEM_MULT = {"Choice Scarf": 1.5}                 # always-on item Speed multipliers
WEATHER_SPEED_ABILITIES = {                              # ability -> (weather tokens, mult)
    "Swift Swim": ({"rain"}, 2.0), "Chlorophyll": ({"sun"}, 2.0),
    "Sand Rush": ({"sand", "sandstorm"}, 2.0), "Slush Rush": ({"snow", "hail"}, 2.0),
}
TERRAIN_SPEED_ABILITIES = {                              # ability -> (terrain tokens, mult)
    "Surge Surfer": ({"electric"}, 2.0),
}


def weather_speed_mult(ability: str | None, weather: str | None, terrain: str | None = None) -> int:
    """The Speed multiplier a field-speed ability grants when its trigger is up, else 1.

    Weather and terrain are checked in separate lanes: `rain` must not match the word `terrain`, while
    terrain abilities (Surge Surfer) still accept both `electric` and `electric terrain`. Shared by
    effective_speed and tune's outspeed solver so they agree.
    """
    def tokens(value: str | None) -> set[str]:
        raw = str(value or "").lower().replace("_", " ").replace("-", " ").replace("/", " ")
        return {part for part in raw.split() if part}

    w = tokens(weather)
    t = tokens(terrain)
    trig = WEATHER_SPEED_ABILITIES.get(ability)
    if trig and w.intersection(trig[0]):
        return int(trig[1])
    trig = TERRAIN_SPEED_ABILITIES.get(ability)
    if trig and t.intersection(trig[0]):
        return int(trig[1])
    return 1


def effective_speed(base: int | None, sp: int, nature: str | None = None, *,
                    item: str | None = None, ability: str | None = None,
                    weather: str | None = None, terrain: str | None = None,
                    tailwind: bool = False) -> int | None:
    """champ_speed plus the modifiers that actually decide who moves first: an always-on Speed item
    (Choice Scarf), a weather/terrain-speed ability when its trigger is up (Surge Surfer keys off a
    TERRAIN, so `terrain` rides alongside `weather`), and Tailwind. `weather`/`terrain`/`tailwind`
    default off, so a field-agnostic caller (matchup) still gets the Choice Scarf correction right.
    Returns None when base Speed is unknown."""
    if base is None:
        return None
    spd = champ_speed(base, sp, nature)
    mult = SPEED_ITEM_MULT.get(item)
    if mult:
        spd = int(spd * mult)
    wmult = weather_speed_mult(ability, weather, terrain)
    if wmult != 1:
        spd = int(spd * wmult)
    if tailwind:
        spd *= 2
    return spd


def fast_variant_speed(base: int | None, modal_speed: int | None, nature: str | None,
                       *, item: str | None = None, speed_fn: Callable = effective_speed) -> int | None:
    """The worst-case FAST variant of an opponent (§16.5): max-Spe SP + a Speed nature, x1.5 if the modal
    set already runs a Speed item (Choice Scarf). Returns `modal_speed` unchanged for a -Speed modal
    nature (a fast variant is unrealistic) or unknown base/modal; never below the modal speed. Single
    source shared by matchup.pair_speed and oppcache.build_matrix so the two can't drift. `speed_fn` is
    injectable (oppcache passes its own) and the item is generalised over SPEED_ITEM_MULT, not hardcoded."""
    if base is None or modal_speed is None or nature in SPE_DOWN_NATURES:
        return modal_speed
    scarf = item if item in SPEED_ITEM_MULT else None
    return max(modal_speed, speed_fn(base, SP_CAP, "Jolly", item=scarf))


def solve_outspeed(base: int, nature: str | None, target_speed: int,
                   *, cap: int = SP_CAP, self_mult: int = 1, item: str | None = None) -> dict | None:
    """Minimum Speed SP for `base`/`nature` to strictly exceed `target_speed`.

    `self_mult` scales the solver's own final speed (e.g. 2 when MY side has Tailwind up); `item`
    applies an always-on Speed item (Choice Scarf) — without it a scarfed Pokemon's outspeed cliff
    was solved off its bare Speed, over-stating the SP it needs (audit retro 2026-06-22). Item is
    applied first (integer round), then `self_mult`, matching effective_speed().
    Returns {sp, achieved, result} where result is 'outspeed' (strictly faster) or, if even the
    bare minimum already ties, flags the tie. None if uncapped (can't reach even at the cap).
    """
    item_mult = SPEED_ITEM_MULT.get(item)

    def spd(sp: int) -> int:
        s = champ_speed(base, sp, nature)
        if item_mult:
            s = int(s * item_mult)
        return s * self_mult

    if spd(cap) <= target_speed:
        # Can't outspeed even maxed; report whether the cap at least ties.
        if spd(cap) == target_speed:
            return {"sp": cap, "achieved": spd(cap), "result": "tie-only"}
        return None
    lo, hi = 0, cap
    while lo < hi:
        mid = (lo + hi) // 2
        if spd(mid) > target_speed:
            hi = mid
        else:
            lo = mid + 1
    return {"sp": lo, "achieved": spd(lo), "result": "outspeed"}


def solve_underspeed(base: int, nature: str | None, target_speed: int,
                     *, cap: int = SP_CAP, self_mult: int = 1, item: str | None = None) -> dict | None:
    """Maximum Speed SP in [0, cap] for `base`/`nature` to stay STRICTLY slower than `target_speed`
    (moving first at equal move priority under Trick Room).

    Speed values are never negated or rewritten: the comparison is strictly `spd(sp) < target_speed`.
    Returns {sp, achieved, result} with result='underspeed' for the highest legal SP still strictly
    below `target_speed`, or result='tie-only' (sp=0) when 0 SP exactly ties `target_speed`, or None
    when even 0 SP is strictly faster than `target_speed`.
    """
    item_mult = SPEED_ITEM_MULT.get(item)

    def spd(sp: int) -> int:
        s = champ_speed(base, sp, nature)
        if item_mult:
            s = int(s * item_mult)
        return s * self_mult

    s0 = spd(0)
    if s0 >= target_speed:
        if s0 == target_speed:
            return {"sp": 0, "achieved": s0, "result": "tie-only"}
        return None
    lo, hi = 0, cap
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if spd(mid) < target_speed:
            lo = mid
        else:
            hi = mid - 1
    return {"sp": lo, "achieved": spd(lo), "result": "underspeed"}


# --------------------------------------------------------------------------- #
# Survival cliffs
# --------------------------------------------------------------------------- #

def survival_prob_hits(damage_rolls: list[int], hp: int, hits: int = 1) -> float:
    """Exact independent-roll survival probability for one or two unchanged hits.

    A tie with the available HP faints, so the accumulated damage must stay strictly below ``hp``.
    This is exact for the damage-roll distribution itself; callers remain responsible for effects
    that change state between hits (healing, stat changes, Multiscale, and similar mechanics).
    """
    if not damage_rolls:
        return 1.0
    if hits <= 1:
        return sum(1 for damage in damage_rolls if damage < hp) / len(damage_rolls)
    totals = [first + second for first in damage_rolls for second in damage_rolls]
    return sum(1 for damage in totals if damage < hp) / len(totals)


def survival_prob(damage_rolls: list[int], hp: int) -> float:
    """Backward-compatible one-hit survival probability."""
    return survival_prob_hits(damage_rolls, hp, 1)

# Discrete probability cliffs: "guaranteed" = survive every roll.
PROB_TARGETS = {
    "guaranteed": 1.0,
    "near_guaranteed": 15 / 16,
    "likely": 13 / 16,
    "three_quarters": 12 / 16,
    "half": 8 / 16,
    "any": 1 / 16,
}


def meets_target(prob: float, target: str) -> bool:
    return prob >= PROB_TARGETS.get(target, 1.0) - 1e-9


def ko_roll(damage_rolls: list[int], target: str) -> int:
    """Representative single-hit damage for a KO target (kill cliffs): the worst roll
    for 'guaranteed', the best for 'any', the ~13/16 roll for 'likely'. The kill predicate is then
    `ko_roll * hits >= effective_hp` — a per-hit-independent NHKO model (exact for a guaranteed OHKO:
    min roll >= HP; the standard N x roll >= HP approximation for multi-hit; ignores between-hit
    recovery). Monotonic in the attacker's offensive SP, so solve_min_sp binary-searches it."""
    if not damage_rolls:
        return 0
    s = sorted(damage_rolls)
    if target == "any":
        return s[-1]
    if target == "likely":
        return s[min(len(s) - 1, max(0, len(s) - round(len(s) * 13 / 16)))]
    return s[0]   # 'guaranteed' (default): the worst roll must still KO


def solve_min_sp(predicate: Callable[[int], bool], *, cap: int = SP_CAP) -> int | None:
    """Smallest SP in [0, cap] for which `predicate` holds, assuming it is monotonic in SP
    (more defensive SP -> never less survivable). None if it never holds within the cap."""
    if predicate(0):
        return 0
    if not predicate(cap):
        return None
    lo, hi = 0, cap
    while lo < hi:
        mid = (lo + hi) // 2
        if predicate(mid):
            hi = mid
        else:
            lo = mid + 1
    return lo


# --------------------------------------------------------------------------- #
# Per-mon diagnostic headroom (stat-derived, not a Tune priority or score)
# --------------------------------------------------------------------------- #

def defensive_headroom(stats: dict[str, int]) -> str:
    """Coarse bulk label used by diagnose; Tune does not rank or filter cards with it."""
    hp = stats.get("hp", 0)
    df = stats.get("df", stats.get("def", 0))
    sd = stats.get("sd", stats.get("spd", 0))
    bulk = hp + max(df, sd) * 0.7 + min(df, sd) * 0.3
    if bulk < 150:
        return "low"
    if bulk < 230:
        return "medium"
    return "high"
