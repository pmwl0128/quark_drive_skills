"""Official-game asymmetric HP reading math (exact mine HP vs floored percent + bar color).

Official Pokemon Champions HUD conventions:
  - Our side (`mine`): exact integer `current / max`.
  - Opponent side (`foe`): floored integer percentage (`0` = fainted, alive >= `1`) plus bar color:
      * `green`  : `current / max > 0.5`   (i.e. `2 * current > max`)
      * `yellow` : `0.2 < current / max <= 0.5` (i.e. `5 * current > max and 2 * current <= max`)
      * `red`    : `0 < current / max <= 0.2`   (i.e. `5 * current <= max`)

At boundary readings (notably `50%` green vs yellow, and `20%` yellow vs red), combining the
displayed integer percentage with bar color eliminates roughly half of candidate exact HP values
and directly narrows `maxHP` (HP SP 0..32) during damage and chip-clue inference.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

HpColor = Literal["green", "yellow", "red"]
VALID_COLORS = frozenset(("green", "yellow", "red"))


@dataclass(frozen=True)
class HpReading:
    kind: Literal["exact", "percent"]
    current: int | None = None
    max_hp: int | None = None
    percent: int | None = None
    color: HpColor | None = None
    tolerance: int = 0

    def to_dict(self) -> dict[str, Any]:
        if self.kind == "exact":
            return {"kind": "exact", "current": self.current, "max": self.max_hp}
        out: dict[str, Any] = {"kind": "percent"}
        if self.percent is not None:
            out["percent"] = self.percent
        else:
            out["percent"] = None
        if self.color is not None:
            out["color"] = self.color
        if self.tolerance:
            out["tolerance"] = self.tolerance
        return out

    @property
    def is_fainted(self) -> bool:
        if self.kind == "exact":
            return self.current == 0
        return self.percent == 0

    @property
    def is_full(self) -> bool:
        if self.kind == "exact":
            return self.current is not None and self.max_hp is not None and self.current == self.max_hp
        return self.percent == 100 and self.tolerance == 0


def parse_hp_reading(raw: Any) -> HpReading:
    if isinstance(raw, HpReading):
        return raw
    if not isinstance(raw, dict):
        raise ValueError("HP reading must be an object")
    kind = raw.get("kind")
    if kind == "exact":
        cur, mx = raw.get("current"), raw.get("max")
        if type(cur) is not int or type(mx) is not int or mx <= 0 or not 0 <= cur <= mx:
            raise ValueError(f"invalid exact HP reading: {raw!r}")
        return HpReading(kind="exact", current=cur, max_hp=mx)
    if kind == "percent":
        pct = raw.get("percent")
        if pct is not None and (type(pct) is not int or not 0 <= pct <= 100):
            raise ValueError(f"invalid percent HP reading: {raw!r}")
        color = raw.get("color")
        if color is not None and color not in VALID_COLORS:
            raise ValueError(f"invalid HP bar color: {color!r}")
        tol = raw.get("tolerance", 0)
        if type(tol) is not int or not 0 <= tol <= 10:
            raise ValueError(f"invalid HP tolerance: {tol!r}")
        if pct is None and color is None:
            raise ValueError("percent HP reading requires at least percent or color")
        return HpReading(kind="percent", percent=pct, color=color, tolerance=tol)
    raise ValueError(f"unsupported HP reading kind: {kind!r}")


def _ceil_div(a: int, b: int) -> int:
    return (a + b - 1) // b


def shown_percent(current: int, max_hp: int) -> int:
    if current <= 0:
        return 0
    return max(1, (100 * current) // max_hp)


def bar_color(current: int, max_hp: int) -> HpColor | None:
    if current <= 0 or max_hp <= 0:
        return None
    if 2 * current > max_hp:
        return "green"
    if 5 * current > max_hp:
        return "yellow"
    return "red"


def color_interval(color: HpColor, max_hp: int) -> tuple[int, int] | None:
    if max_hp <= 0:
        return None
    if color == "green":
        lo, hi = (max_hp // 2) + 1, max_hp
    elif color == "yellow":
        lo, hi = (max_hp // 5) + 1, max_hp // 2
    else:  # red
        lo, hi = 1, max_hp // 5
    return (lo, hi) if lo <= hi else None


def percent_interval(percent: int, max_hp: int, *, tolerance: int = 0) -> tuple[int, int] | None:
    if max_hp <= 0 or not 0 <= percent <= 100:
        return None
    if tolerance == 0:
        if percent == 0:
            return (0, 0)
        if percent == 100:
            return (max_hp, max_hp)
        lo = 1 if percent <= 1 else _ceil_div(percent * max_hp, 100)
        hi = min(max_hp - 1, _ceil_div((percent + 1) * max_hp, 100) - 1)
        return (lo, hi) if lo <= hi else None
    p_lo = max(0, percent - tolerance)
    p_hi = min(100, percent + tolerance)
    lo_vals: list[int] = []
    hi_vals: list[int] = []
    for p in range(p_lo, p_hi + 1):
        sub = percent_interval(p, max_hp, tolerance=0)
        if sub is not None:
            lo_vals.append(sub[0])
            hi_vals.append(sub[1])
    if not lo_vals:
        return None
    return (min(lo_vals), max(hi_vals))


def hp_interval(reading: HpReading, max_hp: int) -> tuple[int, int] | None:
    """Exact integer HP bounds `[lo, hi]` consistent with `reading` for a given `max_hp`."""
    if max_hp <= 0:
        return None
    if reading.kind == "exact":
        if reading.current is None or reading.current < 0 or reading.current > max_hp:
            return None
        return (reading.current, reading.current)
    lo, hi = 0, max_hp
    if reading.percent is not None:
        p_iv = percent_interval(reading.percent, max_hp, tolerance=reading.tolerance)
        if p_iv is None:
            return None
        lo, hi = max(lo, p_iv[0]), min(hi, p_iv[1])
    if reading.color is not None and not reading.is_fainted:
        c_iv = color_interval(reading.color, max_hp)
        if c_iv is None:
            return None
        lo, hi = max(lo, c_iv[0]), min(hi, c_iv[1])
    return (lo, hi) if lo <= hi else None


def reading_matches(current: int, max_hp: int, reading: HpReading) -> bool:
    """Return True iff integer HP `current` (clamped at 0..max_hp) produces `reading`."""
    cur = max(0, min(max_hp, current))
    if reading.kind == "exact":
        return cur == reading.current
    if reading.percent is not None:
        shown = shown_percent(cur, max_hp)
        if abs(shown - reading.percent) > reading.tolerance:
            return False
        if reading.percent == 0 and cur != 0:
            return False
        if reading.percent > 0 and cur == 0 and reading.tolerance == 0:
            return False
    if reading.color is not None:
        if cur <= 0:
            return False
        if bar_color(cur, max_hp) != reading.color:
            return False
    return True
