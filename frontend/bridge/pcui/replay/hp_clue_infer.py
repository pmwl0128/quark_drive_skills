"""Non-direct HP chip / heal / berry threshold inference over the 33 discrete Champions HP SP values.

In Champions, a foe's `maxHP` depends solely on `hp_sp in 0..32` (33 integers). Every fractional
HP step (1/16 Leftovers/Grassy/Burn/Sand, 1/10 Life Orb, 1/8 Rocky Helmet/Rough Skin/Poison/Leech
Seed, 1/4 Substitute, 1/2 Sitrus Berry threshold + 1/4 heal, 1/4 pinch berry + 1/3 heal, 1/2 Recover)
combined with official percentage + bar color readings yields an exact boolean mask over `0..32`.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .hp_reading import hp_interval, reading_matches
from .ncp_pool import NcpEnginePool, get_ncp_pool
from .state import HpClueObservation


@dataclass(frozen=True)
class HpClueResult:
    hp_sp_mask: tuple[bool, ...]  # length 33
    feasible_hp_sps: tuple[int, ...]
    feasible_max_hps: tuple[int, ...]
    accepted: tuple[str, ...]
    impossible: tuple[str, ...]
    state: str  # "none" | "ready" | "conflict"

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "feasibleHpSps": list(self.feasible_hp_sps),
            "hpSpRange": [self.feasible_hp_sps[0], self.feasible_hp_sps[-1]] if self.feasible_hp_sps else None,
            "feasibleMaxHps": list(self.feasible_max_hps),
            "accepted": list(self.accepted),
            "impossible": list(self.impossible),
        }


def _step_matches(clue: HpClueObservation, max_hp: int) -> bool:
    iv = hp_interval(clue.before, max_hp)
    if iv is None:
        return False
    lo, hi = iv
    kind = clue.clue_kind
    for cur in range(lo, hi + 1):
        if kind in ("leftovers_1_16", "grassy_1_16"):
            step = max(1, max_hp // 16)
            after_vals = (min(max_hp, cur + step),)
        elif kind in ("burn_1_16", "sand_1_16"):
            step = max(1, max_hp // 16)
            after_vals = (max(0, cur - step),)
        elif kind == "life_orb_1_10":
            step = max(1, max_hp // 10)
            after_vals = (max(0, cur - step),)
        elif kind == "eighth_1_8":
            step = max(1, max_hp // 8)
            after_vals = (max(0, cur - step),)
        elif kind == "substitute_1_4":
            step = max(1, max_hp // 4)
            if cur <= step:
                continue
            after_vals = (cur - step,)
        elif kind == "sitrus_berry":
            # Sitrus Berry only activates at <= 50% HP (floor(max_hp / 2)).
            if cur <= 0 or cur > max_hp // 2:
                continue
            step = max(1, max_hp // 4)
            after_vals = (min(max_hp, cur + step),)
        elif kind == "pinch_berry":
            if cur <= 0 or cur > max_hp // 4:
                continue
            step = max(1, max_hp // 3)
            after_vals = (min(max_hp, cur + step),)
        elif kind == "recover_1_2":
            # Allow both floor and half-up rounding to stay conservative across healing variants.
            s1 = max(1, max_hp // 2)
            s2 = max(1, (max_hp + 1) // 2)
            after_vals = (min(max_hp, cur + s1), min(max_hp, cur + s2))
        else:
            return True

        for after_cur in after_vals:
            if reading_matches(after_cur, max_hp, clue.after):
                return True
    return False


def evaluate_hp_clues(
    base_hp: int,
    clues: list[HpClueObservation],
    *,
    ncp: NcpEnginePool | None = None,
) -> HpClueResult:
    pool = ncp or get_ncp_pool()
    hp_table = pool.stat_hp_table(base_hp)
    if not clues:
        return HpClueResult(
            hp_sp_mask=tuple([True] * 33),
            feasible_hp_sps=tuple(range(33)),
            feasible_max_hps=tuple(hp_table),
            accepted=(),
            impossible=(),
            state="none",
        )

    joint = [True] * 33
    accepted: list[str] = []
    impossible: list[str] = []

    for clue in clues:
        single_mask = [_step_matches(clue, hp_table[sp]) for sp in range(33)]
        if not any(single_mask):
            impossible.append(clue.obs_id)
            continue
        accepted.append(clue.obs_id)
        for sp in range(33):
            joint[sp] = joint[sp] and single_mask[sp]

    feasible_sps = tuple(sp for sp in range(33) if joint[sp])
    feasible_hps = tuple(hp_table[sp] for sp in feasible_sps)
    if not accepted:
        state = "none"
    elif not feasible_sps:
        state = "conflict"
    else:
        state = "ready"
    return HpClueResult(
        hp_sp_mask=tuple(joint),
        feasible_hp_sps=feasible_sps,
        feasible_max_hps=feasible_hps,
        accepted=tuple(accepted),
        impossible=tuple(impossible),
        state=state,
    )
