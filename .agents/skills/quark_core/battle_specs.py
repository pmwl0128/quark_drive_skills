"""Deterministic trilingual battle-set presets, EV/SP normalization, stated-build isolation,
and question-clause extraction.

Pure Python, zero I/O, zero runtime/credential dependencies. Shared across offline skills
(`pokemon-champions-team`, `ncp-damage-calculator`) and online Bridge QA (`pcui.online`) so
deterministic build idioms and stated combatant attributes never depend on LLM translation.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable, Mapping

from . import STAT_KEYS, canonical_spread

SP_MAX = 32
SP_TOTAL_MAX = 66
EV_MAX = 252
EV_TOTAL_MAX = 510

CANONICAL_STATUSES: tuple[str, ...] = (
    "Healthy",
    "Burned",
    "Paralyzed",
    "Poisoned",
    "Badly Poisoned",
    "Asleep",
    "Frozen",
)

WEATHER_ABILITIES: dict[str, str] = {
    "Drought": "sun",
    "Drizzle": "rain",
    "Sand Stream": "sand",
    "Snow Warning": "snow",
}

TERRAIN_ABILITIES: dict[str, str] = {
    "Electric Surge": "electric",
    "Grassy Surge": "grassy",
    "Psychic Surge": "psychic",
    "Misty Surge": "misty",
}

# Exact (up_stat, down_stat) -> canonical nature table for all 20 stat-modifying natures.
NATURE_BY_MODS: dict[tuple[str, str], str] = {
    ("atk", "spa"): "Adamant",
    ("atk", "spe"): "Brave",
    ("atk", "def"): "Lonely",
    ("atk", "spd"): "Naughty",
    ("def", "atk"): "Bold",
    ("def", "spa"): "Impish",
    ("def", "spd"): "Lax",
    ("def", "spe"): "Relaxed",
    ("spa", "atk"): "Modest",
    ("spa", "def"): "Mild",
    ("spa", "spe"): "Quiet",
    ("spa", "spd"): "Rash",
    ("spd", "atk"): "Calm",
    ("spd", "def"): "Gentle",
    ("spd", "spe"): "Sassy",
    ("spd", "spa"): "Careful",
    ("spe", "atk"): "Timid",
    ("spe", "def"): "Hasty",
    ("spe", "spa"): "Jolly",
    ("spe", "spd"): "Naive",
}

# Canonical preset definitions:
#   sps: stat -> SP value assigned by this preset
#   up: stat raised by nature (+10%), if the preset implies a +nature
#   down: stat lowered by nature (-10%), if the preset implies a -nature
#   uninvested: True when all six stats reset to 0 SP (with neutral nature by default)
PRESET_DEFS: dict[str, dict[str, Any]] = {
    "max_spa": {"sps": {"spa": 32}, "up": "spa"},
    "full_spa": {"sps": {"spa": 32}},
    "max_atk": {"sps": {"atk": 32}, "up": "atk"},
    "full_atk": {"sps": {"atk": 32}},
    "max_phys_bulk": {"sps": {"hp": 32, "def": 32}, "up": "def"},
    "full_phys_bulk": {"sps": {"hp": 32, "def": 32}},
    "max_spec_bulk": {"sps": {"hp": 32, "spd": 32}, "up": "spd"},
    "full_spec_bulk": {"sps": {"hp": 32, "spd": 32}},
    "full_hp": {"sps": {"hp": 32}},
    "max_def": {"sps": {"def": 32}, "up": "def"},
    "full_def": {"sps": {"def": 32}},
    "max_spd": {"sps": {"spd": 32}, "up": "spd"},
    "full_spd": {"sps": {"spd": 32}},
    "fastest": {"sps": {"spe": 32}, "up": "spe"},
    "full_spe": {"sps": {"spe": 32}},
    "min_spe": {"sps": {"spe": 0}, "down": "spe"},
    "uninvested": {
        "sps": {"hp": 0, "atk": 0, "def": 0, "spa": 0, "spd": 0, "spe": 0},
        "uninvested": True,
    },
}

PRESET_IDS: tuple[str, ...] = tuple(PRESET_DEFS)


def _norm_token(text: str) -> str:
    s = unicodedata.normalize("NFKC", str(text or "")).strip().lower()
    return re.sub(r"[\s_\-./]+", "", s)


_PRESET_ALIASES_RAW: dict[str, tuple[str, ...]] = {
    "max_spa": (
        "max_spa", "maxspa", "maxspatk", "maxspecialattack", "252+spa", "32+spa",
        "极限特攻", "極限特攻", "特攻极限", "特攻極限", "特攻特化", "c特化", "特化c",
    ),
    "full_spa": (
        "full_spa", "fullspa", "fullspatk", "252spa", "32spa",
        "满特攻", "滿特攻", "准特攻", "準特攻", "满c", "滿c", "c252", "c32", "cぶっぱ", "c振り",
    ),
    "max_atk": (
        "max_atk", "maxatk", "maxattack", "252+atk", "32+atk",
        "极限物攻", "極限物攻", "物攻极限", "物攻極限", "极限攻击", "極限攻擊", "极限攻", "極限攻",
        "物攻特化", "攻击特化", "攻擊特化", "a特化", "特化a",
    ),
    "full_atk": (
        "full_atk", "fullatk", "fullattack", "252atk", "32atk",
        "满物攻", "滿物攻", "满攻击", "滿攻擊", "满攻", "滿攻", "准物攻", "準物攻", "准攻", "準攻",
        "满a", "滿a", "a252", "a32", "aぶっぱ", "a振り",
    ),
    "max_phys_bulk": (
        "max_phys_bulk", "maxphysbulk", "maxphysicalbulk", "hb+",
        "极限物耐", "極限物耐", "物耐极限", "物耐極限", "物耐特化", "hb特化", "特化hb",
    ),
    "full_phys_bulk": (
        "full_phys_bulk", "fullphysbulk", "fullphysicalbulk", "hb", "hb252", "hb32",
        "满物耐", "滿物耐", "HBぶっぱ",
    ),
    "max_spec_bulk": (
        "max_spec_bulk", "maxspecbulk", "maxspecialbulk", "hd+",
        "极限特耐", "極限特耐", "特耐极限", "特耐極限", "特耐特化", "hd特化", "特化hd",
    ),
    "full_spec_bulk": (
        "full_spec_bulk", "fullspecbulk", "fullspecialbulk", "hd", "hd252", "hd32",
        "满特耐", "滿特耐", "HDぶっぱ",
    ),
    "full_hp": (
        "full_hp", "fullhp", "maxhp", "252hp", "32hp",
        "满hp", "滿hp", "极限hp", "極限hp", "满血", "滿血", "满体力", "滿體力",
        "h252", "h32", "hぶっぱ", "h振り",
    ),
    "max_def": (
        "max_def", "maxdef", "maxdefense", "252+def", "32+def",
        "极限物防", "極限物防", "极限防御", "極限防禦", "物防极限", "物防極限", "物防特化", "b特化", "特化b",
    ),
    "full_def": (
        "full_def", "fulldef", "fulldefense", "252def", "32def",
        "满物防", "滿物防", "满防御", "滿防禦", "满防", "滿防", "b252", "b32", "bぶっぱ",
    ),
    "max_spd": (
        "max_spd", "maxspd", "maxspdef", "maxspecialdefense", "252+spd", "32+spd",
        "极限特防", "極限特防", "特防极限", "特防極限", "特防特化", "d特化", "特化d",
    ),
    "full_spd": (
        "full_spd", "fullspd", "fullspdef", "252spd", "32spd",
        "满特防", "滿特防", "d252", "d32", "dぶっぱ",
    ),
    "fastest": (
        "fastest", "max_spe", "maxspe", "maxspeed", "252+spe", "32+spe",
        "最速", "极限速度", "極限速度", "速度极限", "速度極限", "极限速", "極限速", "速度特化", "s特化", "特化s",
    ),
    "full_spe": (
        "full_spe", "fullspe", "fullspeed", "252spe", "32spe",
        "准速", "準速", "满速", "滿速", "满速度", "滿速度", "s252", "s32",
    ),
    "min_spe": (
        "min_spe", "minspe", "minspeed", "0-spe", "0spe-",
        "极限低速", "極限低速", "底速", "最慢", "最遅",
    ),
    "uninvested": (
        "uninvested", "blank", "0ev", "0evs", "0sp", "0sps", "zeroev", "zeroevs", "zerosp", "zerosps",
        "0努力", "0努力值", "零努力", "零努力值", "无努力", "無努力", "无努力值", "無努力值",
        "零sp", "无sp", "無sp", "无振", "無振", "無振り", "白板", "无投入", "無投入",
    ),
}

PRESET_LOOKUP: dict[str, str] = {
    _norm_token(alias): canonical
    for canonical, aliases in _PRESET_ALIASES_RAW.items()
    for alias in aliases
}

_STATUS_LOOKUP: dict[str, str] = {
    _norm_token(alias): status
    for status, aliases in {
        "Healthy": ("healthy", "none", "normal", "健康", "正常", "无异常", "無異常", "通常"),
        "Burned": ("burned", "burn", "brn", "灼伤", "灼傷", "烧伤", "燒傷", "灼伤状态", "灼傷狀態", "烧伤状态", "燒傷狀態", "やけど", "やけど状態", "火傷"),
        "Paralyzed": ("paralyzed", "paralyze", "paralysis", "par", "麻痹", "麻痺", "麻痹状态", "麻痺狀態", "まひ", "まひ状態"),
        "Badly Poisoned": (
            "badlypoisoned", "toxic", "tox", "badpoison",
            "剧毒", "劇毒", "剧毒状态", "劇毒狀態", "猛毒", "もうどく", "もうどく状態",
        ),
        "Poisoned": (
            "poisoned", "poison", "psn",
            "中毒", "中毒状态", "中毒狀態", "毒状态", "毒狀態", "どく", "どく状態", "毒状態",
        ),
        "Asleep": ("asleep", "sleep", "slp", "睡眠", "睡眠状态", "睡眠狀態", "睡着", "睡著", "ねむり", "ねむり状態", "眠り"),
        "Frozen": ("frozen", "freeze", "frz", "冰冻", "冰凍", "冰冻状态", "冰凍狀態", "冻住", "凍住", "こおり状態", "氷状態"),
    }.items()
    for alias in aliases
}


def normalize_status(raw: Any) -> str | None:
    """Resolve an English / Chinese / Japanese status label to a canonical NCP status, or None."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return "Healthy"
    return _STATUS_LOOKUP.get(_norm_token(text))


def sp_from_ev(ev: int) -> int:
    """Exact Level-50 31-IV stat-point equivalent for a conventional 0..252 EV investment."""
    if type(ev) is not int or not 0 <= ev <= EV_MAX:
        raise ValueError(f"EV values must be integers in 0..{EV_MAX}; got {ev!r}")
    if ev < 4:
        return 0
    return min(SP_MAX, (ev - 4) // 8 + 1)


def evs_to_sps(evs: Mapping[str, Any]) -> dict[str, int]:
    """Convert a conventional EV dictionary (0..252 per stat, <=510 total) to Champions SP (0..32)."""
    if not isinstance(evs, Mapping):
        raise ValueError("evs must be an object")
    norm = canonical_spread(dict(evs))
    for key, val in norm.items():
        if key not in STAT_KEYS or type(val) is not int or not 0 <= val <= EV_MAX:
            raise ValueError(f"evs must use hp/atk/def/spa/spd/spe integers 0..{EV_MAX}")
    if sum(norm.values()) > EV_TOTAL_MAX:
        raise ValueError(f"evs total {sum(norm.values())} exceeds {EV_TOTAL_MAX}")
    sps = {k: sp_from_ev(norm.get(k, 0)) for k in STAT_KEYS}
    if sum(sps.values()) > SP_TOTAL_MAX:
        raise ValueError(f"converted SP total {sum(sps.values())} exceeds {SP_TOTAL_MAX}")
    return sps


def exceeds_sp_system_as_evs(spread: Mapping[str, Any]) -> bool:
    """True when `spread` exceeds the 32/66 SP caps in a way that indicates a 252-system EV spread.

    Any stat in 33..252 (with total <= 510) is unmistakably 252-system EVs. A total in 67..510 with
    every individual stat <= 32 also falls back to 252-system EVs unless every non-zero entry is 32
    (e.g. 32/32/32 = an over-cap 96-SP request rather than 32 EVs, since 32 is SP_MAX and not a Lv50
    4+8k EV breakpoint).
    """
    if not isinstance(spread, Mapping) or not spread:
        return False
    try:
        norm = canonical_spread(dict(spread))
    except ValueError:
        return False
    vals = list(norm.values())
    if any(k not in STAT_KEYS or type(v) is not int or not 0 <= v <= EV_MAX for k, v in norm.items()):
        return False
    total = sum(vals)
    if total > EV_TOTAL_MAX:
        return False
    if any(v > SP_MAX for v in vals):
        return True
    if total > SP_TOTAL_MAX:
        non_zero = [v for v in vals if v > 0]
        if non_zero and all(v == SP_MAX for v in non_zero):
            return False
        return True
    return False


def normalize_spread_or_evs(raw: Mapping[str, Any]) -> tuple[dict[str, int], bool]:
    """Validate an SP spread (0..32, <=66), falling back to 252-system EV conversion when it exceeds
    the 66-SP caps (`exceeds_sp_system_as_evs`). Returns ``(canonical_sps, converted_from_evs)``."""
    if not isinstance(raw, Mapping):
        raise ValueError("sps must be an object")
    norm = canonical_spread(dict(raw))
    for key, val in norm.items():
        if key not in STAT_KEYS or type(val) is not int:
            raise ValueError(f"SP must use hp/atk/def/spa/spd/spe integers 0..{SP_MAX}")
    if exceeds_sp_system_as_evs(norm):
        return evs_to_sps(norm), True
    for key, val in norm.items():
        if not 0 <= val <= SP_MAX:
            raise ValueError(f"SP must use hp/atk/def/spa/spd/spe integers 0..{SP_MAX}")
    if sum(norm.values()) > SP_TOTAL_MAX:
        raise ValueError(f"SP total {sum(norm.values())} exceeds {SP_TOTAL_MAX}")
    return dict(norm), False


def resolve_preset_id(token: str) -> str | None:
    """Map one preset identifier or trilingual idiom to its canonical preset ID."""
    return PRESET_LOOKUP.get(_norm_token(token))


def _choose_nature(up: str | None, down: str | None, sps: Mapping[str, int], uninvested: bool) -> str | None:
    if up and down:
        if up == down:
            return "Serious"
        return NATURE_BY_MODS[(up, down)]
    if up:
        if up == "atk":
            return "Adamant"
        if up == "spa":
            return "Modest"
        if up == "def":
            return "Impish" if sps.get("atk", 0) > 0 and sps.get("spa", 0) == 0 else "Bold"
        if up == "spd":
            return "Careful" if sps.get("atk", 0) > 0 and sps.get("spa", 0) == 0 else "Calm"
        if up == "spe":
            return "Timid" if sps.get("spa", 0) > sps.get("atk", 0) else "Jolly"
    if down == "spe":
        if sps.get("spa", 0) > sps.get("atk", 0):
            return "Quiet"
        return "Brave"
    if uninvested:
        return "Serious"
    return None


def expand_presets(raw_preset: Any) -> tuple[dict[str, int], str | None, list[str]]:
    """Expand one or more preset names/idioms into ``(full_sps, implied_nature, canonical_ids)``.

    Accepts a string (single preset or ``+`` / ``,`` / ``/``-joined composite such as
    ``"满HP+极限特攻"`` or ``"fastest, full_spa"``) or a list of preset strings.
    Raises ``ValueError`` on unknown preset names, conflicting +natures, or >66 total SP.
    """
    if isinstance(raw_preset, str):
        whole = resolve_preset_id(raw_preset)
        if whole is not None:
            tokens = [raw_preset]
        else:
            tokens = [t.strip() for t in re.split(r"[,+/、，＋]+", raw_preset) if t.strip()]
    elif isinstance(raw_preset, (list, tuple)):
        if not raw_preset or any(not isinstance(x, str) or not x.strip() for x in raw_preset):
            raise ValueError("preset list must contain non-empty preset names")
        tokens = [x.strip() for x in raw_preset]
    else:
        raise ValueError("preset must be a string or list of strings")

    if not tokens:
        raise ValueError("preset cannot be empty")

    canonical_ids: list[str] = []
    for tok in tokens:
        cid = resolve_preset_id(tok)
        if cid is None:
            raise ValueError(f"unknown preset {tok!r}; expected one of {', '.join(PRESET_IDS)}")
        if cid not in canonical_ids:
            canonical_ids.append(cid)

    sps: dict[str, int] = {k: 0 for k in STAT_KEYS}
    up: str | None = None
    down: str | None = None
    uninvested = False

    for cid in canonical_ids:
        defn = PRESET_DEFS[cid]
        if defn.get("uninvested"):
            uninvested = True
            for k in STAT_KEYS:
                sps[k] = 0
        else:
            for k, v in defn["sps"].items():
                sps[k] = int(v)
        p_up = defn.get("up")
        if p_up:
            if up and up != p_up:
                raise ValueError(f"conflicting +nature presets: +{up} vs +{p_up}")
            up = p_up
        p_down = defn.get("down")
        if p_down:
            if down and down != p_down:
                raise ValueError(f"conflicting -nature presets: -{down} vs -{p_down}")
            down = p_down

    if up == "spe" and down == "spe":
        raise ValueError("cannot combine fastest (+Spe) and min_spe (-Spe)")
    if sum(sps.values()) > SP_TOTAL_MAX:
        raise ValueError(f"preset SP total {sum(sps.values())} exceeds {SP_TOTAL_MAX}")
    nature = _choose_nature(up, down, sps, uninvested)
    return sps, nature, canonical_ids


def isolate_stated_build(
    combatant: dict[str, Any],
    spec: Mapping[str, Any] | None,
    *,
    is_mega: bool = False,
    side: str = "combatant",
    preset_nature: str | None = None,
) -> list[str]:
    """Isolate an explicitly stated build from unstated ladder defaults.

    When a caller specifies a build's spread or nature (`preset`, `sps`, `evs`, or `nature`):
      1. If a spread (`preset`, `sps`, `evs`) was given without an explicit `nature` or +nature
         preset, default `nature` to neutral ``"Serious"`` so a ladder +Def/+SpD/-SpA/+Atk nature
         does not skew the stated spread.
      2. If `"item"` was omitted on a non-Mega form, drop the ladder's held item (Life Orb, Choice
         Scarf/Specs/Band, Leftovers, Assault Vest, berries, etc.) and return a disclosure note.
    """
    if not isinstance(spec, Mapping) or not spec:
        return []
    notes: list[str] = []
    has_spread = any(k in spec for k in ("preset", "sps", "evs"))
    has_nature = bool(spec.get("nature")) or bool(preset_nature)
    has_build = has_spread or has_nature

    if has_spread and not has_nature:
        combatant["nature"] = "Serious"

    if has_build and "item" not in spec and not is_mega and combatant.get("item"):
        item = combatant.pop("item")
        notes.append(
            f"{side}: the stated nature/SP describe a build without a held item, so its usual "
            f"{item} is not assumed; state the item to include it"
        )
    return notes


# --- Deterministic question-clause parsing (used by online QA backstop & hints) ----------------

# Ordered longest-first so specific compound phrases ("极限特攻", "0努力值", "剧毒状态") match
# before shorter substrings ("满攻", "中毒").
_CLAUSE_PRESETS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pat, re.IGNORECASE), pid)
    for pat, pid in (
        (r"极限特攻|極限特攻|特攻极限|特攻極限|特攻特化|[cＣ]特化|特化[cＣ]|\bmax\s*sp\.?\s*a(?:tk)?\b|\b252\+\s*sp\.?\s*a(?:tk)?\b|\b32\+\s*sp\.?\s*a(?:tk)?\b", "max_spa"),
        (r"满特攻|滿特攻|准特攻|準特攻|满[cＣ]|滿[cＣ]|[cＣ]\s*ぶっぱ|\bfull\s*sp\.?\s*a(?:tk)?\b", "full_spa"),
        (r"极限物攻|極限物攻|物攻极限|物攻極限|极限攻击|極限攻擊|极限攻|極限攻|物攻特化|攻击特化|攻擊特化|[aＡ]特化|特化[aＡ]|\bmax\s*at(?:k|tack)\b|\b252\+\s*atk\b|\b32\+\s*atk\b", "max_atk"),
        (r"满物攻|滿物攻|满攻击|滿攻擊|满攻|滿攻|准物攻|準物攻|准攻|準攻|满[aＡ]|滿[aＡ]|[aＡ]\s*ぶっぱ|\bfull\s*at(?:k|tack)\b", "full_atk"),
        (r"极限物耐|極限物耐|物耐极限|物耐極限|物耐特化|hb特化|特化hb|\bmax\s*phys(?:ical)?\s*bulk\b", "max_phys_bulk"),
        (r"满物耐|滿物耐|\bfull\s*phys(?:ical)?\s*bulk\b", "full_phys_bulk"),
        (r"极限特耐|極限特耐|特耐极限|特耐極限|特耐特化|hd特化|特化hd|\bmax\s*spec(?:ial)?\s*bulk\b", "max_spec_bulk"),
        (r"满特耐|滿特耐|\bfull\s*spec(?:ial)?\s*bulk\b", "full_spec_bulk"),
        (r"极限物防|極限物防|极限防御|極限防禦|物防极限|物防極限|物防特化|[bＢ]特化|特化[bＢ]|\b252\+\s*def\b|\b32\+\s*def\b", "max_def"),
        (r"满物防|滿物防|满防御|滿防禦|满防|滿防|\bfull\s*def(?:ense)?\b", "full_def"),
        (r"极限特防|極限特防|特防极限|特防極限|特防特化|[dＤ]特化|特化[dＤ]|\b252\+\s*sp\.?\s*d(?:ef)?\b|\b32\+\s*sp\.?\s*d(?:ef)?\b", "max_spd"),
        (r"满特防|滿特防|\bfull\s*sp\.?\s*d(?:ef)?\b", "full_spd"),
        (r"满\s*hp|滿\s*hp|极限\s*hp|極限\s*hp|满血|滿血|满体力|滿體力|[hＨ]\s*ぶっぱ|\bmax\s*hp\b|\bfull\s*hp\b", "full_hp"),
        (r"最速|极限速度|極限速度|速度极限|速度極限|极限速|極限速|速度特化|[sＳ]特化|特化[sＳ]|\bfastest\b|\bmax\s*spe(?:ed)?\b|\b252\+\s*spe\b|\b32\+\s*spe\b", "fastest"),
        (r"准速|準速|满速|滿速|满速度|滿速度|\bfull\s*spe(?:ed)?\b", "full_spe"),
        (r"极限低速|極限低速|底速|最慢|最遅|\bmin\s*spe(?:ed)?\b|\b0-\s*spe\b", "min_spe"),
        (r"(?:0|０|零|无|無)\s*(?:[点點]\s*)?(?:努力值|努力|sp\b|ev\b|evs\b)|无振|無振|無振り|白板|无投入|無投入|\buninvested\b|\bzero\s*(?:sp|evs?)\b", "uninvested"),
    )
)

_CLAUSE_STATUSES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"剧毒状态|劇毒狀態|剧毒|劇毒|猛毒|もうどく状態|もうどく|\bbadly\s+poisoned\b", re.IGNORECASE), "Badly Poisoned"),
    (re.compile(r"中毒状态|中毒狀態|中毒|毒状态|毒狀態|どく状態|毒状態|\bpoisoned\b", re.IGNORECASE), "Poisoned"),
    (re.compile(r"灼伤状态|灼傷狀態|烧伤状态|燒傷狀態|灼伤|灼傷|烧伤|燒傷|やけど状態|やけど|火傷|\bburned\b", re.IGNORECASE), "Burned"),
    (re.compile(r"麻痹状态|麻痺狀態|麻痹|麻痺|まひ状態|まひ|\bparalyzed\b", re.IGNORECASE), "Paralyzed"),
    (re.compile(r"睡眠状态|睡眠狀態|睡眠|睡着|睡著|ねむり状態|ねむり|\basleep\b", re.IGNORECASE), "Asleep"),
    (re.compile(r"冰冻状态|冰凍狀態|冰冻|冰凍|冻住|凍住|こおり状態|氷状態|\bfrozen\b", re.IGNORECASE), "Frozen"),
)

_NO_ITEM_RE = re.compile(
    r"无道具|無道具|不带道具|不帶道具|没带道具|沒帶道具|空道具|持ち物なし|道具なし|\bno\s+item\b|\bitemless\b",
    re.IGNORECASE,
)

_ZERO_IV_RE = re.compile(
    r"(?:0|０|零)\s*(?:速|攻|物攻|特攻)?\s*(?:个体值|個體值|个体|個體|iv\b|ivs\b)|[sＳaＡ]\s*0\s*(?:个体|個體)",
    re.IGNORECASE,
)

_CUR_HP_ONE_RE = re.compile(
    r"(?:剩|残|殘|只有|仅剩|僅剩)\s*1\s*(?:[点點]\s*)?(?:血|hp\b|体力|體力)|(?<!\d)1\s*(?:[点點]血|血)(?!\w)|\b1\s*hp\s*(?:left|remaining)\b",
    re.IGNORECASE,
)
_CUR_HP_HALF_RE = re.compile(
    r"半血|一半血|半体力|半體力|hp\s*半分|体力半分|體力半分|\bhalf\s+hp\b|\b50%\s*hp\b",
    re.IGNORECASE,
)
_CUR_HP_THIRD_RE = re.compile(
    r"三分之一血|1/3\s*(?:血|hp\b|体力|體力)|[残殘]血[触觸][发發](?:猛火|激流|茂盛|[虫蟲]之[预預]感)|\b(?:one[- ]third|1/3)\s*hp\b",
    re.IGNORECASE,
)
_CUR_HP_QUARTER_RE = re.compile(
    r"四分之一血|1/4\s*(?:血|hp\b|体力|體力)|\b(?:one[- ]quarter|1/4)\s*hp\b",
    re.IGNORECASE,
)
_CUR_HP_PCT_RE = re.compile(
    r"(?<!\d)(?P<pct>[1-9]\d?)\s*%\s*(?:血量|血|hp\b|体力|體力)",
    re.IGNORECASE,
)

_ABILITY_ON_TRUE_PATTERNS: tuple[tuple[re.Pattern[str], str | None], ...] = (
    (re.compile(r"[触觸][发發](?:了)?引火|引火(?:已)?(?:[触觸][发發]|激活|[状狀][态態]|生效)|激活(?:了)?引火|もらいび発動|\bflash\s+fire\s+(?:active|boosted|triggered)\b", re.IGNORECASE), "Flash Fire"),
    (re.compile(r"[触觸][发發](?:了)?(?:蹲守|監視)|(?:蹲守|監視)(?:已)?(?:[触觸][发發]|生效)|[换換]入被(?:蹲守|監視)|はりこみ発動|\bstakeout\s+(?:active|triggered)\b", re.IGNORECASE), "Stakeout"),
    (re.compile(r"[触觸][发發](?:了)?[风風]力[发發][电電]|[风風]力[发發][电電](?:已)?(?:[触觸][发發]|激活)|ふうりょくでんき発動|\bwind\s+power\s+(?:active|triggered)\b", re.IGNORECASE), "Wind Power"),
    (re.compile(r"[触觸][发發](?:了)?[电電]力[转轉][换換]|[电電]力[转轉][换換](?:已)?(?:[触觸][发發]|激活)|でんきにかえる発動|\belectromorphosis\s+(?:active|triggered)\b", re.IGNORECASE), "Electromorphosis"),
)
_ABILITY_OFF_RE = re.compile(
    r"特性(?:被)?(?:[无無]效|消除|[压壓]制|封印)|被胃液|胃液[状狀][态態]|化[学學][变變]化[气氣][体體]下|\bability\s+(?:suppressed|negated|disabled)\b|\bgastro\s+acid\b",
    re.IGNORECASE,
)

_INTIMIDATED_RE = re.compile(r"(?<!没)(?<!沒)(?<!未)(?<!不)(?:被威[吓嚇]|吃威[吓嚇]|受威[吓嚇]|吃[过過]威[吓嚇]|威[吓嚇][后後]|\bintimidated\b)", re.IGNORECASE)
_NO_INTIMIDATE_RE = re.compile(
    r"[没沒]吃威[吓嚇]|未吃威[吓嚇]|[没沒]被威[吓嚇]|未被威[吓嚇]|不受威[吓嚇]|不[计計]威[吓嚇]|不算威[吓嚇]|[无無]威[吓嚇]|未受威[吓嚇]|[没沒]有威[吓嚇]|不[触觸][发發]威[吓嚇]|[后後]手[换換]上|"
    r"いかく無し|威嚇なし|\bwithout\s+intimidate\b|\bnot\s+intimidated\b|\bno\s+intimidate\b",
    re.IGNORECASE,
)

_STAT_NAME_MAP: tuple[tuple[str, str], ...] = (
    ("特攻", "spa"), ("特殊攻击", "spa"), ("特殊攻擊", "spa"), ("sp.atk", "spa"), ("spatk", "spa"), ("spa", "spa"), ("sa", "spa"),
    ("特防", "spd"), ("特殊防御", "spd"), ("特殊防禦", "spd"), ("sp.def", "spd"), ("spdef", "spd"), ("spd", "spd"), ("sd", "spd"),
    ("物攻", "atk"), ("攻击", "atk"), ("攻擊", "atk"), ("attack", "atk"), ("atk", "atk"),
    ("物防", "def"), ("防御", "def"), ("防禦", "def"), ("defense", "def"), ("def", "def"), ("df", "def"),
    ("速度", "spe"), ("すばやさ", "spe"), ("speed", "spe"), ("spe", "spe"),
    ("体力", "hp"), ("體力", "hp"), ("hp", "hp"),
)

_BOOST_STAT_NAME_MAP: tuple[tuple[str, str], ...] = (
    *_STAT_NAME_MAP,
    ("命中率", "accuracy"), ("命中", "accuracy"), ("めいちゅう", "accuracy"), ("accuracy", "accuracy"), ("acc", "accuracy"),
    ("闪避率", "evasion"), ("閃避率", "evasion"), ("闪避", "evasion"), ("閃避", "evasion"),
    ("回避率", "evasion"), ("回避", "evasion"), ("かいひ", "evasion"), ("evasion", "evasion"), ("eva", "evasion"),
)

_CN_STAGE_DIGITS: dict[str, int] = {
    "1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6,
    "一": 1, "二": 2, "两": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6,
}

_MINIMIZE_COUNT_RE = re.compile(
    r"(?:(?P<n1>[1-3一二三两兩])\s*次\s*(?:变小|變小|ちいさくなる|\bminimize\b)"
    r"|(?:变小|變小|ちいさくなる|\bminimize\b)\s*(?P<n2>[1-3一二三两兩])\s*次)",
    re.IGNORECASE,
)
_MINIMIZE_STATE_RE = re.compile(
    r"(?<!不)(?<!没)(?<!未)(?:变小状态|變小狀態|变小后|變小後|用了变小|用了變小|开过变小|開過變小|"
    r"处于变小|處於變小|变小的|變小的|变小|變小|ちいさくなる|\bminimized\b|\bafter\s+minimize\b)",
    re.IGNORECASE,
)
_SUBSTITUTE_STATE_RE = re.compile(
    r"(?<!不)(?<!没)(?<!未)(?:的\s*替身|替身状态|替身狀態|替身后|替身後|替身下|开了替身|開了替身|开替身|開替身|有替身|替身|"
    r"みがわり状態|みがわり|\bbehind\s+(?:a\s+)?sub(?:stitute)?\b|\bsubstitute\b)",
    re.IGNORECASE,
)
_DIG_STATE_RE = re.compile(
    r"(?<!不)(?<!没)(?<!沒)(?:挖洞[状狀][态態]|挖洞[潜潛]地|挖洞中|[潜潛]地[状狀][态態]|[潜潛]地中|[处處][于於]挖洞|用了挖洞|挖洞[后後]|挖洞的|あなをほる状態|"
    r"\bunderground\b|\bdigging\b)",
    re.IGNORECASE,
)
_DIVE_STATE_RE = re.compile(
    r"(?<!不)(?<!没)(?<!沒)(?:[潜潛]水[状狀][态態]|[潜潛]水中|水下[状狀][态態]|[处處][于於][潜潛]水|用了[潜潛]水|[潜潛]水[后後]|[潜潛]水的|ダイビング状態|"
    r"\bunderwater\b|\bdiving\b)",
    re.IGNORECASE,
)
_FLY_STATE_RE = re.compile(
    r"(?<!不)(?<!没)(?<!沒)(?:[飞飛]翔[状狀][态態]|[飞飛]翔中|[弹彈]跳[状狀][态態]|[弹彈]跳中|[滞滯]空[状狀][态態]|[飞飛]在空中|用了[飞飛]翔|用了[弹彈]跳|"
    r"そらをとぶ状態|とびはねる状態)",
    re.IGNORECASE,
)
_GLAIVE_RUSH_STATE_RE = re.compile(
    r"(?<!不)(?<!没)(?<!沒)(?:巨[剑劍]突[击擊][后後]|用了巨[剑劍]突[击擊]|[刚剛]用巨[剑劍]突[击擊]|巨[剑劍]突[击擊][状狀][态態]|きょけんとつげき後|"
    r"\bafter\s+(?:using\s+)?glaive\s+rush\b)",
    re.IGNORECASE,
)

# Common unambiguous item nicknames players write flush in Chinese/Japanese/English clauses.
COMMON_ITEM_NICKNAMES: dict[str, str] = {
    "讲究围巾": "Choice Scarf", "講究圍巾": "Choice Scarf", "围巾": "Choice Scarf", "圍巾": "Choice Scarf", "スカーフ": "Choice Scarf", "scarf": "Choice Scarf",
    "讲究眼镜": "Choice Specs", "講究眼鏡": "Choice Specs", "眼镜": "Choice Specs", "眼鏡": "Choice Specs", "メガネ": "Choice Specs", "specs": "Choice Specs",
    "讲究头带": "Choice Band", "講究頭帶": "Choice Band", "头带": "Choice Band", "頭帶": "Choice Band", "钵卷": "Choice Band", "鉢卷": "Choice Band", "ハチマキ": "Choice Band", "choice band": "Choice Band",
    "生命宝珠": "Life Orb", "生命寶珠": "Life Orb", "命玉": "Life Orb", "珠子": "Life Orb", "いのちのたま": "Life Orb", "life orb": "Life Orb",
    "突击背心": "Assault Vest", "突擊背心": "Assault Vest", "背心": "Assault Vest", "チョッキ": "Assault Vest", "assault vest": "Assault Vest",
    "吃剩的东西": "Leftovers", "吃剩的東西": "Leftovers", "剩饭": "Leftovers", "剩飯": "Leftovers", "たべのこし": "Leftovers", "leftovers": "Leftovers",
    "气势披带": "Focus Sash", "氣勢披帶": "Focus Sash", "气腰": "Focus Sash", "氣腰": "Focus Sash", "タスキ": "Focus Sash", "focus sash": "Focus Sash",
    "文柚果": "Sitrus Berry", "オボンのみ": "Sitrus Berry", "sitrus berry": "Sitrus Berry",
    "进化奇石": "Eviolite", "進化奇石": "Eviolite", "辉石": "Eviolite", "輝石": "Eviolite", "しんかのきせき": "Eviolite", "eviolite": "Eviolite",
    "火焰宝珠": "Flame Orb", "火焰寶珠": "Flame Orb", "火珠": "Flame Orb", "かえんだま": "Flame Orb", "flame orb": "Flame Orb",
    "剧毒宝珠": "Toxic Orb", "劇毒寶珠": "Toxic Orb", "毒珠": "Toxic Orb", "どくどくだま": "Toxic Orb", "toxic orb": "Toxic Orb",
    "焦点镜": "Scope Lens", "焦點鏡": "Scope Lens", "ピントレンズ": "Scope Lens", "scope lens": "Scope Lens",
    "大葱": "Leek", "大蔥": "Leek", "ながねぎ": "Leek",
    "达人带": "Expert Belt", "達人帶": "Expert Belt", "たつじんのおび": "Expert Belt", "expert belt": "Expert Belt",
    "凸凸头盔": "Rocky Helmet", "凸凸頭盔": "Rocky Helmet", "头盔": "Rocky Helmet", "頭盔": "Rocky Helmet", "ゴツゴツメット": "Rocky Helmet", "ゴツメ": "Rocky Helmet", "rocky helmet": "Rocky Helmet",
}

# Neutral Chinese nature names ("认真", "坦率", "害羞", "浮躁", "实干") are everyday adjectives,
# so in free prose they require "性格" nearby to avoid false matches.
AMBIGUOUS_PROSE_NATURES: frozenset[str] = frozenset({"认真", "認真", "坦率", "害羞", "浮躁", "实干", "實幹"})

_RELATIONAL_SEP = re.compile(
    r"吃得下|扛得住|接得下|接下|[顶頂]得住|能扛|能接|被|"
    r"能击倒|击倒|能擊倒|擊倒|能击败|击败|能擊敗|擊敗|能击杀|击杀|能擊殺|擊殺|能打倒|打倒|能打死|打死|"
    r"能秒杀|秒杀|能秒殺|秒殺|能秒掉|秒掉|能带走|带走|能帶走|帶走|能收掉|收掉|能杀|能殺|"
    r"[对對]上|[对對][战戰]|面對|面对|攻击|攻擊|打|对|對|秒|[确確]一|[确確]二|二[确確]|"
    r"快过|快過|慢于|慢於|快[还還]是|比|"
    r"\b(?:vs\.?|versus|into|against|hitting|do\s+to|does\s+to|takes?|survives?|outspeeds?|faster\s+than|slower\s+than|(?:can\s+)?(?:ohko|2hko|ko|knock\s+out|faint)s?)\b|"
    r"に対して|に対する|から|を倒せる|倒せる",
    re.IGNORECASE,
)

_QUESTION_TAIL = re.compile(
    r"(?:[，,、？?]?\s*(?:能把替身打掉[吗嗎]|能把替身打破[吗嗎]|能打掉替身[吗嗎]|能破替身[吗嗎]|能打破替身[吗嗎]|替身能破[吗嗎]|替身[会會]被打掉[吗嗎]))|"
    r"(?:[，,、]?\s*命中率是多少.*$)|"
    r"(?:能打多少|打多少|多少[伤傷]害|多少血|能[确確][几幾]|[确確][几幾]|能秒[吗嗎]|能秒|秒得掉|吃得下[吗嗎]|扛得住[吗嗎]|快[吗嗎]|[谁誰]快|哪[个個]快).*$",
    re.IGNORECASE,
)


def _mask_span(text: str, start: int, end: int) -> str:
    return text[:start] + (" " * (end - start)) + text[end:]


def _find_term(text: str, terms: Iterable[str], *, blocked: list[tuple[int, int]] | None = None) -> tuple[int, int] | None:
    blocked = blocked or []
    lower_text = text.lower()
    ordered = sorted({t.strip() for t in terms if isinstance(t, str) and t.strip()}, key=len, reverse=True)
    for term in ordered:
        tl = term.lower()
        is_ascii = term.isascii()
        pat = (
            re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(tl)}(?![A-Za-z0-9_-])")
            if is_ascii
            else re.compile(re.escape(tl))
        )
        for m in pat.finditer(lower_text):
            s, e = m.start(), m.end()
            if any(not (e <= bs or s >= be) for bs, be in blocked):
                continue
            return s, e
    return None


def extract_combatant_clauses(
    question: str,
    role_terms: Mapping[str, Iterable[str]],
    *,
    mask_terms: Iterable[str] = (),
) -> dict[str, str]:
    """Segment `question` into per-combatant modifier clauses (e.g. ``{"attacker": ..., "defender": ...}``).

    Handles both active order (``"[极限特攻不仁不义] 超坏星 毒液冲击 打 [中毒状态0努力值] 差不多娃娃"``)
    and passive order (``"[中毒0努力] 差不多娃娃 吃得下 [极限特攻不仁不义] 超坏星 的 毒液冲击 吗"``),
    as well as single-combatant queries (``speed_ladder``). Move mentions in ``mask_terms`` are
    blanked first so move substrings (e.g. ``"毒"`` in ``"毒液冲击"``) never leak into status parsing.
    """
    text = str(question or "")
    if not text.strip():
        return {}

    # Locate combatant mentions first before masking moves, then blank move spans outside them.
    spans: dict[str, tuple[int, int]] = {}
    taken: list[tuple[int, int]] = []
    for role, terms in role_terms.items():
        hit = _find_term(text, terms, blocked=taken)
        if hit is not None:
            spans[role] = hit
            taken.append(hit)

    if not spans:
        return {}

    work = text
    for mv_term in sorted({t.strip() for t in mask_terms if isinstance(t, str) and t.strip()}, key=len, reverse=True):
        hit = _find_term(work, [mv_term], blocked=taken)
        while hit is not None:
            work = _mask_span(work, hit[0], hit[1])
            hit = _find_term(work, [mv_term], blocked=taken)

    if len(spans) == 1:
        role, (s, e) = next(iter(spans.items()))
        tail = _QUESTION_TAIL.sub("", work[e:])
        sep = _RELATIONAL_SEP.search(tail)
        if sep:
            tail = tail[:sep.start()]
        clause = (_mask_span(work[:e], s, e) + " " + tail).strip()
        return {role: clause}

    ordered_roles = sorted(spans.items(), key=lambda kv: kv[1][0])
    (r1, (s1, e1)), (r2, (s2, e2)) = ordered_roles[0], ordered_roles[1]
    between = work[e1:s2]
    sep = _RELATIONAL_SEP.search(between)
    if sep:
        post1 = between[:sep.start()]
        pre2 = between[sep.end():]
    else:
        post1 = ""
        pre2 = between
    tail2 = _QUESTION_TAIL.sub("", work[e2:])
    return {
        r1: (work[:s1] + " " + post1).strip(),
        r2: (pre2 + " " + tail2).strip(),
    }


def _extract_numeric_allocations(clause: str) -> tuple[dict[str, int] | None, str | None]:
    """Extract explicit numeric SP or EV allocations from prose, e.g. ``'252hp96物防'`` or ``'192hp128df'``."""
    stat_alts = "|".join(re.escape(k) for k, _ in _STAT_NAME_MAP)
    stat_lookup = {k.lower(): v for k, v in _STAT_NAME_MAP}
    # Avoid matching "+2特攻" or "特攻+2" (stat stages have explicit +/- signs without effort suffix).
    pat_num_first = re.compile(
        rf"(?<![+\-＋－\d])(?P<num>\d{{1,3}})\s*(?:[点點]\s*)?(?P<st>{stat_alts})(?![A-Za-z])(?:\s*(?:努力值|努力|sp\b|evs?\b))?",
        re.IGNORECASE,
    )
    # Stat-first ("HP 252", "物防96") must NOT steal the number belonging to a following stat ("hp96物防").
    pat_stat_first = re.compile(
        rf"(?<![A-Za-z])(?P<st>{stat_alts})(?![A-Za-z])\s*(?:努力值|努力|sp\b|evs?\b)?\s*(?<![+\-＋－])(?P<num>\d{{1,3}})"
        rf"(?!\s*(?:阶|階|段|级|級|%|\d|(?:[点點]\s*)?(?:{stat_alts})(?![A-Za-z])))",
        re.IGNORECASE,
    )
    found: dict[str, int] = {}
    work = clause
    # Six-stat slash spread ("252/0/4/252/0/0" or "32/0/2/32/0/0" in H/A/B/C/D/S order).
    m_six = re.search(
        r"(?<![A-Za-z0-9/+\-＋－])(\d{1,3})\s*/\s*(\d{1,3})\s*/\s*(\d{1,3})\s*/\s*(\d{1,3})\s*/\s*(\d{1,3})\s*/\s*(\d{1,3})(?![A-Za-z0-9/])",
        work,
    )
    if m_six:
        six_vals = [int(m_six.group(i)) for i in range(1, 7)]
        if all(0 <= v <= EV_MAX for v in six_vals):
            for st_key, v in zip(STAT_KEYS, six_vals):
                found[st_key] = v
            work = _mask_span(work, m_six.start(), m_six.end())
    for pat in (pat_num_first, pat_stat_first):
        spans_to_mask: list[tuple[int, int]] = []
        for m in pat.finditer(work):
            prefix_char = work[m.start() - 1:m.start()] if m.start() > 0 else ""
            between_slice = work[m.start():m.end()]
            if prefix_char in ("+", "-", "＋", "－") or any(ch in between_slice for ch in ("+", "-", "＋", "－")):
                continue
            val = int(m.group("num"))
            st = stat_lookup[m.group("st").lower()]
            if 0 <= val <= EV_MAX:
                found[st] = val
                spans_to_mask.append((m.start(), m.end()))
        for s, e in spans_to_mask:
            work = _mask_span(work, s, e)
    # NCP 'at' shorthand ("40at", "252at", "at252"): disallow whitespace in stat-first so English "at 50" never matches.
    for pat_at in (
        re.compile(r"(?<![A-Za-z0-9+\-＋－])(?P<num>\d{1,3})\s*at(?![A-Za-z])(?:\s*(?:努力值|努力|sp\b|evs?\b))?", re.IGNORECASE),
        re.compile(r"(?<![A-Za-z])at(?P<num>\d{1,3})(?![A-Za-z0-9%])", re.IGNORECASE),
    ):
        for m in list(pat_at.finditer(work)):
            val = int(m.group("num"))
            if "atk" not in found and 0 <= val <= EV_MAX:
                found["atk"] = val
                work = _mask_span(work, m.start(), m.end())
    # NCP 'sp' as Speed ("4hp252at252sp", "252sp"): only when another stat was already parsed (and masked its unit) or >66.
    for m in list(re.finditer(r"(?<![A-Za-z0-9+\-＋－])(?P<num>\d{1,3})sp(?![A-Za-z])", work, re.IGNORECASE)):
        val = int(m.group("num"))
        if "spe" not in found and 0 <= val <= EV_MAX and (bool(found) or val > SP_TOTAL_MAX):
            found["spe"] = val
            work = _mask_span(work, m.start(), m.end())
    # VGC single-letter stat shorthand ("H252B96", "H252 B96 D160", "A32S32", "C252").
    vgc_map = {"h": "hp", "a": "atk", "b": "def", "c": "spa", "d": "spd", "s": "spe"}
    pat_vgc = re.compile(
        r"(?<![A-Za-z])(?P<st>[HABCDShabcds])\s*(?P<num>\d{1,3})"
        r"(?!\s*(?:阶|階|段|级|級|%|\d)|[E-GI-RT-Ze-gi-rt-z]|[HABCDShabcds](?!\s*\d))"
    )
    for m in pat_vgc.finditer(work):
        val = int(m.group("num"))
        st = vgc_map[m.group("st").lower()]
        if st not in found and 0 <= val <= EV_MAX:
            found[st] = val
    # Number-first chained VGC shorthand ("192h128b", "252h4b252s"): require >=2 chained pairs to avoid "2hko" / prose.
    for m_chain in re.finditer(r"(?<![A-Za-z0-9+\-＋－])(?:\d{1,3}[habcdsHABCDS]){2,}(?![A-Za-z])", work):
        for m_pair in re.finditer(r"(?P<num>\d{1,3})(?P<st>[habcdsHABCDS])", m_chain.group(0)):
            val = int(m_pair.group("num"))
            st = vgc_map[m_pair.group("st").lower()]
            if st not in found and 0 <= val <= EV_MAX:
                found[st] = val
    if not found:
        return None, None
    explicit_ev = bool(re.search(r"努力|\bevs?\b", clause, re.IGNORECASE))
    is_ev = explicit_ev or exceeds_sp_system_as_evs(found)
    if is_ev:
        if sum(found.values()) > EV_TOTAL_MAX:
            return None, None
        return found, "evs"
    if sum(found.values()) > SP_TOTAL_MAX:
        return None, None
    return found, "sps"


_BARE_STAGE_RE = re.compile(
    r"(?:"
    r"(?:强化|強化)\s*(?P<op1>[+\-＋－]|加|减|減)?\s*(?P<num1>[1-6一二三四五六])(?![0-9A-Za-z])\s*(?:阶|階|段|级|級)?"
    r"|"
    r"(?<![A-Za-z0-9])(?P<op2>[+\-＋－]|加|减|減)\s*(?P<num2>[1-6一二三四五六])(?![0-9A-Za-z])\s*(?:阶|階|段|级|級)?"
    r"(?!\s*(?:[点點]|努力|sp\b|evs?\b|%|hp\b|体力|體力|次|下|回|只|隻|个|個|成|倍|回合))"
    r")",
    re.IGNORECASE,
)


def _extract_boosts(clause: str, *, default_stat: str | None = None) -> dict[str, int]:
    """Extract explicit stat stages such as ``'+2特攻'``, ``'特攻+2'``, ``'闪避加6'``, ``'-1 Atk'``, ``'被威吓'``,
    and, when ``default_stat`` is known from the move/tool context, bare stages such as ``'加四'`` or ``'+2'``."""
    boosts: dict[str, int] = {}
    if _INTIMIDATED_RE.search(clause):
        boosts["atk"] = -1
    if re.search(r"满闪避|滿閃避|满回避|滿回避", clause):
        boosts["evasion"] = 6
    stat_alts = "|".join(re.escape(k) for k, v in _BOOST_STAT_NAME_MAP if v != "hp")
    stat_lookup = {k.lower(): v for k, v in _BOOST_STAT_NAME_MAP if v != "hp"}
    sign_pat = r"(?P<op>[+\-＋－]|加|减|減)\s*(?P<num>[1-6一二三四五六])(?!\d)"
    p1 = re.compile(rf"{sign_pat}\s*(?:阶|階|段|级|級)?\s*(?P<st>{stat_alts})(?![A-Za-z])", re.IGNORECASE)
    p2 = re.compile(rf"(?P<st>{stat_alts})\s*(?:等级|等級|阶|階|段|级|級)?\s*{sign_pat}(?:\s*(?:阶|階|段|级|級))?", re.IGNORECASE)
    work = clause
    for pat in (p1, p2):
        spans: list[tuple[int, int]] = []
        for m in pat.finditer(work):
            op = m.group("op")
            mag = _CN_STAGE_DIGITS.get(m.group("num"), 0)
            if not mag:
                continue
            sign = -1 if op in ("-", "－", "减", "減") else 1
            st = stat_lookup[m.group("st").lower()]
            boosts[st] = sign * mag
            spans.append((m.start(), m.end()))
        for s, e in spans:
            work = _mask_span(work, s, e)
    if default_stat in ("atk", "def", "spa", "spd", "spe") and default_stat not in boosts:
        for m in _BARE_STAGE_RE.finditer(work):
            op = m.group("op1") or m.group("op2") or "+"
            raw_num = m.group("num1") or m.group("num2") or ""
            mag = _CN_STAGE_DIGITS.get(raw_num, 0)
            if not mag:
                continue
            sign = -1 if op in ("-", "－", "减", "減") else 1
            boosts[default_stat] = sign * mag
    return {k: v for k, v in boosts.items() if v != 0}


def parse_clause_overrides(
    clause: str,
    *,
    ability_aliases: Mapping[str, Iterable[str]] | None = None,
    item_aliases: Mapping[str, Iterable[str]] | None = None,
    nature_aliases: Mapping[str, str] | None = None,
    default_boost_stat: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Deterministically extract stated set fields + notes from one combatant's clause.

    Returns ``(overrides_dict, notes)``. Only fields unambiguously stated in `clause` are emitted;
    matched entity spans are blanked before status/number scans so names like ``"火焰宝珠"``,
    ``"剧毒宝珠"`` or ``"中毒激升"`` never falsely trigger a status condition.
    """
    work = unicodedata.normalize("NFKC", str(clause or ""))
    if not work.strip():
        return {}, []
    out: dict[str, Any] = {}
    notes: list[str] = []

    if _ZERO_IV_RE.search(work):
        notes.append("Pokemon Champions fixes all IVs at 31 (no 0-IV spreads); computed at 31 IVs")
        work = _ZERO_IV_RE.sub(" ", work)

    # 0. Conditional ability toggles & current-HP state (extracted & masked before numeric SP/EV scans).
    if _ABILITY_OFF_RE.search(work):
        out["ability_on"] = False
        work = _ABILITY_OFF_RE.sub(" ", work)
    else:
        for ab_pat, implied_ab in _ABILITY_ON_TRUE_PATTERNS:
            m_ab_on = ab_pat.search(work)
            if m_ab_on:
                if implied_ab and (not ability_aliases or implied_ab in ability_aliases):
                    out["ability"] = implied_ab
                out["ability_on"] = True
                work = _mask_span(work, m_ab_on.start(), m_ab_on.end())
                break

    for hp_pat, hp_field, hp_val in (
        (_CUR_HP_ONE_RE, "cur_hp", 1),
        (_CUR_HP_HALF_RE, "cur_hp_pct", 50),
        (_CUR_HP_THIRD_RE, "cur_hp_pct", 33),
        (_CUR_HP_QUARTER_RE, "cur_hp_pct", 25),
    ):
        m_hp = hp_pat.search(work)
        if m_hp:
            out[hp_field] = hp_val
            work = _mask_span(work, m_hp.start(), m_hp.end())
            break
    else:
        m_pct = _CUR_HP_PCT_RE.search(work)
        if m_pct:
            out["cur_hp_pct"] = int(m_pct.group("pct"))
            work = _mask_span(work, m_pct.start(), m_pct.end())

    # 1. Ability (checked over this combatant's own legal abilities -> zero false-positive surface).
    if ability_aliases:
        best_ab: tuple[int, int, int, str] | None = None
        for canonical, names in ability_aliases.items():
            hit = _find_term(work, names)
            if hit is not None:
                cand = (hit[1] - hit[0], -hit[0], len(canonical), canonical)
                if best_ab is None or cand > best_ab:
                    best_ab = cand
                    best_span = hit
        if best_ab is not None:
            out["ability"] = best_ab[3]
            work = _mask_span(work, best_span[0], best_span[1])

    # 2. Item (explicit no-item first, then curated nicknames + supplied dex item aliases).
    no_item_m = _NO_ITEM_RE.search(work)
    if no_item_m:
        out["item"] = "none"
        work = _mask_span(work, no_item_m.start(), no_item_m.end())
    else:
        combined_items: dict[str, set[str]] = {}
        for alias, canon in COMMON_ITEM_NICKNAMES.items():
            combined_items.setdefault(canon, set()).add(alias)
        if item_aliases:
            for canon, names in item_aliases.items():
                combined_items.setdefault(canon, set()).update(
                    n for n in names if isinstance(n, str) and len(n.strip()) >= 2
                )
        best_it: tuple[int, int, str] | None = None
        best_it_span: tuple[int, int] = (0, 0)
        for canon, names in combined_items.items():
            hit = _find_term(work, names)
            if hit is not None:
                cand = (hit[1] - hit[0], -hit[0], canon)
                if best_it is None or cand > best_it:
                    best_it = cand
                    best_it_span = hit
        if best_it is not None:
            out["item"] = best_it[2]
            work = _mask_span(work, best_it_span[0], best_it_span[1])

    # 3. Spread / nature presets (composable: e.g. "满HP极限特攻" or "最速满特攻").
    # Presets consume the stat name in e.g. "极限攻击+2". Read stages before masking them.
    boosts = _extract_boosts(work, default_stat=default_boost_stat)
    presets: list[str] = []
    for pat, pid in _CLAUSE_PRESETS:
        m = pat.search(work)
        if m:
            if pid not in presets:
                presets.append(pid)
            work = _mask_span(work, m.start(), m.end())
    if presets:
        try:
            expand_presets(presets)
            out["preset"] = presets[0] if len(presets) == 1 else presets
        except ValueError:
            # Keep the first primary preset if two conflicting ones matched accidentally.
            out["preset"] = presets[0]

    # 4. Explicit numeric SP/EV allocations in prose (when not already fully covered, or layered on top).
    alloc, alloc_key = _extract_numeric_allocations(work)
    if alloc and alloc_key:
        if "preset" in out:
            p_sps, p_nat, _ = expand_presets(out["preset"])
            extra_sps = evs_to_sps(alloc) if alloc_key == "evs" else {k: alloc.get(k, 0) for k in STAT_KEYS}
            merged = dict(p_sps)
            for k in alloc:
                stat_k = canonical_spread({k: 0})
                sk = next(iter(stat_k))
                merged[sk] = extra_sps[sk]
            if sum(merged.values()) <= SP_TOTAL_MAX:
                out.pop("preset", None)
                out["sps"] = merged
                if p_nat and "nature" not in out:
                    out["nature"] = p_nat
        else:
            out[alloc_key] = alloc

    # 5. Explicit nature name.
    if nature_aliases:
        ordered_natures = sorted(
            ((alias, canon) for alias, canon in nature_aliases.items() if alias and len(alias.strip()) >= 2),
            key=lambda kv: len(kv[0]),
            reverse=True,
        )
        for alias, canon in ordered_natures:
            if alias in AMBIGUOUS_PROSE_NATURES and "性格" not in work:
                continue
            hit = _find_term(work, [alias])
            if hit is not None:
                out["nature"] = canon
                work = _mask_span(work, hit[0], hit[1])
                break

    # 6. Status condition.
    for pat, status in _CLAUSE_STATUSES:
        m = pat.search(work)
        if m:
            out["status"] = status
            work = _mask_span(work, m.start(), m.end())
            break

    # 7. Volatile battle states (Minimize, Substitute) before generic boost extraction.
    work = re.sub(r"(?:没有|沒有|没|沒|未|不|无|無)(?:用过|用過|使用|用了?|开了?|開了?|处于)?(?:替身|变小|變小)"
                  r"|\b(?:without|no|not)\s+(?:a\s+)?(?:substitute|minimized)\b", " ", work, flags=re.I)
    implied_evasion: int | None = None
    m_min_cnt = _MINIMIZE_COUNT_RE.search(work)
    if m_min_cnt:
        out["minimized"] = True
        raw_cnt = m_min_cnt.group("n1") or m_min_cnt.group("n2") or "1"
        cnt = _CN_STAGE_DIGITS.get(raw_cnt, 1)
        implied_evasion = min(6, 2 * cnt)
        work = _mask_span(work, m_min_cnt.start(), m_min_cnt.end())
    else:
        m_min = _MINIMIZE_STATE_RE.search(work)
        if m_min:
            out["minimized"] = True
            implied_evasion = 2
            work = _mask_span(work, m_min.start(), m_min.end())

    m_sub = _SUBSTITUTE_STATE_RE.search(work)
    if m_sub:
        out["substitute"] = True
        work = _mask_span(work, m_sub.start(), m_sub.end())

    for state_pat, state_key in (
        (_DIG_STATE_RE, "digging"),
        (_DIVE_STATE_RE, "diving"),
        (_FLY_STATE_RE, "flying"),
        (_GLAIVE_RUSH_STATE_RE, "glaive_rush"),
    ):
        m_st = state_pat.search(work)
        if m_st:
            out[state_key] = True
            work = _mask_span(work, m_st.start(), m_st.end())

    # 8. Stat stage boosts (including accuracy / evasion).
    if implied_evasion is not None and "evasion" not in boosts:
        boosts["evasion"] = implied_evasion
    if boosts:
        out["boosts"] = boosts

    return out, notes


_FIELD_WEATHER_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<!非)(?<!无)(?<!無)(?<!没)(?:雪天|下雪|冰雹天|ゆき状態|ゆき|\bin\s+snow\b|\bsnowscape\b)", re.IGNORECASE), "snow"),
    (re.compile(r"(?<!非)(?<!无)(?<!無)(?<!没)(?:雨天|大雨|下雨|あめ状態|あめ|\bin\s+rain\b)", re.IGNORECASE), "rain"),
    (re.compile(r"(?<!非)(?<!无)(?<!無)(?<!没)(?:大晴天|晴天|大日照|晴れ|にほんばれ|\bin\s+sun(?:light)?\b)", re.IGNORECASE), "sun"),
    (re.compile(r"(?<!非)(?<!无)(?<!無)(?<!没)(?:沙暴天|沙暴|砂暴|すなあらし|\bin\s+sand(?:storm)?\b)", re.IGNORECASE), "sand"),
)

_FIELD_TERRAIN_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<!非)(?<!无)(?<!無)(?:电气场地|電氣場地|电场|電場|エレキフィールド|\belectric\s+terrain\b)", re.IGNORECASE), "electric"),
    (re.compile(r"(?<!非)(?<!无)(?<!無)(?:青草场地|青草場地|草场|草場|グラスフィールド|\bgrassy\s+terrain\b)", re.IGNORECASE), "grassy"),
    (re.compile(r"(?<!非)(?<!无)(?<!無)(?:精神场地|精神場地|超能场地|超场|超場|サイコフィールド|\bpsychic\s+terrain\b)", re.IGNORECASE), "psychic"),
    (re.compile(r"(?<!非)(?<!无)(?<!無)(?:薄雾场地|薄霧場地|妖精场地|雾场|霧場|ミストフィールド|\bmisty\s+terrain\b)", re.IGNORECASE), "misty"),
)

_FIELD_FLAG_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<!无)(?<!無)(?<!没)(?<!非)(?:极光幕|極光幕|オーロラベール|\baurora\s+veil\b)", re.IGNORECASE), "aurora_veil"),
    (re.compile(r"(?<!无)(?<!無)(?<!没)(?<!非)(?:反射壁|リフレクター|\breflect\b)", re.IGNORECASE), "reflect"),
    (re.compile(r"(?<!无)(?<!無)(?<!没)(?<!非)(?:光墙|光牆|ひかりのかべ|\blight\s+screen\b)", re.IGNORECASE), "light_screen"),
    (re.compile(r"(?<!无)(?<!無)(?<!没)(?<!非)(?:帮助|幫助|帮手|てだすけ|\bhelping\s+hand\b)", re.IGNORECASE), "helping_hand"),
    (re.compile(r"(?<!无)(?<!無)(?<!没)(?<!非)(?:友情防守|フレンドガード|\bfriend\s+guard\b)", re.IGNORECASE), "friend_guard"),
    (re.compile(r"(?<!无)(?<!無)(?<!没)(?<!非)(?:蓄电池|蓄電池|バッテリー|\bbattery\b)", re.IGNORECASE), "battery"),
    (re.compile(r"(?<!无)(?<!無)(?<!没)(?<!非)(?:能量点|能量點|パワースポット|\bpower\s+spot\b)", re.IGNORECASE), "power_spot"),
    (re.compile(r"(?<!无)(?<!無)(?<!没)(?<!非)(?:钢之意志|鋼之意志|はがねのせいしん|\bsteely\s+spirit\b)", re.IGNORECASE), "steely_spirit"),
    (re.compile(r"(?<!无)(?<!無)(?<!没)(?<!沒)(?<!非)(?:充电状态|充電狀態|充电后|充電後|じゅうでん状態|\bcharged\b)", re.IGNORECASE), "charge"),
    (re.compile(r"(?<!无)(?<!無)(?<!没)(?<!沒)(?<!非)(?:重力场|重力場|重力下|开重力|開重力|重力|じゅうりょく|\bgravity\b)", re.IGNORECASE), "gravity"),
    (re.compile(r"(?<!无)(?<!無)(?<!没)(?<!非)(?:魔法空间|魔法空間|マジックルーム|\bmagic\s+room\b)", re.IGNORECASE), "magic_room"),
    (re.compile(r"(?<!无)(?<!無)(?<!没)(?<!非)(?:奇妙空间|奇妙空間|ワンダールーム|\bwonder\s+room\b)", re.IGNORECASE), "wonder_room"),
    (re.compile(r"(?<!无)(?<!無)(?<!没)(?<!非)(?:隐形岩|隱形岩|岩钉|ステルスロック|\bstealth\s+rock\b)", re.IGNORECASE), "stealth_rock"),
    (re.compile(r"(?<!无)(?<!無)(?<!没)(?<!非)(?:灾祸之玉|災禍之玉|わざわいのたま|\bbeads\s+of\s+ruin\b)", re.IGNORECASE), "beads_of_ruin"),
    (re.compile(r"(?<!无)(?<!無)(?<!没)(?<!非)(?:灾祸之剑|災禍之劍|わざわいのつるぎ|\bsword\s+of\s+ruin\b)", re.IGNORECASE), "sword_of_ruin"),
    (re.compile(r"(?<!无)(?<!無)(?<!没)(?<!非)(?:灾祸之简|災禍之簡|わざわいのおふだ|\btablets\s+of\s+ruin\b)", re.IGNORECASE), "tablets_of_ruin"),
    (re.compile(r"(?<!无)(?<!無)(?<!没)(?<!非)(?:灾祸之鼎|災禍之鼎|わざわいのうつわ|\bvessel\s+of\s+ruin\b)", re.IGNORECASE), "vessel_of_ruin"),
)

_DOUBLES_FORMAT_CUE_RE = re.compile(
    r"双打|雙打|ダブル|\bdoubles?\b|帮助|幫助|帮手|幫手|てだすけ|\bhelping\s+hand\b|友情防守|フレンドガード|\bfriend\s+guard\b|"
    r"蓄电池|蓄電池|バッテリー|能量点|能量點|パワースポット|钢之意志|鋼之意志|はがねのせいしん|范围伤害|範圍傷害|范围衰减|範圍衰減|两只目标|兩隻目標",
    re.IGNORECASE,
)
_SINGLES_FORMAT_CUE_RE = re.compile(r"单打|單打|シングル|\bsingles?\b", re.IGNORECASE)
_HIT_NUM_TOKENS: dict[str, int] = {
    **{str(i): i for i in range(1, 11)},
    "一": 1, "二": 2, "两": 2, "兩": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}
_HITS_COUNT_RE = re.compile(
    r"(?:(?:命中|打中|连续命中|連續命中|连打|連打|全中|打)\s*(?P<h1>10|[1-9一二两兩三四五六七八九十])\s*(?:次|下|回|発))"
    r"|(?<![+\-＋－加减減第])(?<!强化)(?<!強化)(?<!上升)(?<!下降)(?<!提高)(?<!降低)(?P<h2>10|[1-9二两兩三四五六七八九十])\s*段(?:伤害|傷害|命中|连击|連擊)"
    r"|\b(?P<h3>10|[1-9])\s*hits?\b",
    re.IGNORECASE,
)
_SINGLE_TARGET_RE = re.compile(
    r"单目标|單目標|只打一只|只打一隻|只打單體|只命中一只|只命中一隻|队友已倒|隊友已倒|对面只剩一只|對面只剩一隻|\bsingle[-\s]target\b",
    re.IGNORECASE,
)

# Stat-stage setup / self-drop / target-debuff cues for post-call Condition Audit.
# Tuple entries: (regex, canonical_move_or_tag, expected_stat_axes, human_effect_summary).
_STAGE_AUDIT_CUES: tuple[tuple[re.Pattern[str], str, tuple[str, ...], str], ...] = (
    (re.compile(r"剑舞|劍舞|つるぎのまい|\bswords\s+dance\b", re.IGNORECASE), "Swords Dance", ("atk",), "+2 Atk per use"),
    (re.compile(r"诡计|詭計|わるだくみ|\bnasty\s+plot\b", re.IGNORECASE), "Nasty Plot", ("spa",), "+2 SpA per use"),
    (re.compile(r"龙之舞|龍之舞|龙舞|龍舞|りゅうのまい|\bdragon\s+dance\b", re.IGNORECASE), "Dragon Dance", ("atk", "spe"), "+1 Atk / +1 Spe per use"),
    (re.compile(r"冥想|めいそう|\bcalm\s+mind\b", re.IGNORECASE), "Calm Mind", ("spa", "spd"), "+1 SpA / +1 SpD per use"),
    (re.compile(r"蝶舞|ちょうのまい|\bquiver\s+dance\b", re.IGNORECASE), "Quiver Dance", ("spa", "spd", "spe"), "+1 SpA / +1 SpD / +1 Spe per use"),
    (re.compile(r"破壳|破殼|からをやぶる|\bshell\s+smash\b", re.IGNORECASE), "Shell Smash", ("atk", "spa", "spe", "def", "spd"), "+2 Atk/SpA/Spe and -1 Def/SpD"),
    (re.compile(r"健美|ビルドアップ|\bbulk\s+up\b", re.IGNORECASE), "Bulk Up", ("atk", "def"), "+1 Atk / +1 Def per use"),
    (re.compile(r"铁壁|鐵壁|てっぺき|\biron\s+defense\b|溶化|とける|\bacid\s+armor\b", re.IGNORECASE), "Iron Defense", ("def",), "+2 Def per use"),
    (re.compile(r"棉花防守|コットンガード|\bcotton\s+guard\b", re.IGNORECASE), "Cotton Guard", ("def",), "+3 Def per use"),
    (re.compile(r"瞬间失忆|瞬間失憶|ドわすれ|\bamnesia\b", re.IGNORECASE), "Amnesia", ("spd",), "+2 SpD per use"),
    (re.compile(r"腹鼓|はらだいこ|\bbelly\s+drum\b", re.IGNORECASE), "Belly Drum", ("atk",), "+6 Atk (and costs 50% max HP)"),
    (re.compile(r"盘蜷|盤蜷|とぐろをまく|\bcoil\b", re.IGNORECASE), "Coil", ("atk", "def", "accuracy"), "+1 Atk / +1 Def / +1 Accuracy per use"),
    (re.compile(r"高速移动|高速移動|こうそくいどう|\bagility\b", re.IGNORECASE), "Agility", ("spe",), "+2 Spe per use"),
    (re.compile(r"胜利之舞|勝利之舞|\bvictory\s+dance\b", re.IGNORECASE), "Victory Dance", ("atk", "def", "spe"), "+1 Atk / +1 Def / +1 Spe per use"),
    (re.compile(r"萤火|螢火|ほたるび|\btail\s+glow\b", re.IGNORECASE), "Tail Glow", ("spa",), "+3 SpA per use"),
    (re.compile(r"(?:过热|過熱|流星群|飞叶风暴|飛葉風暴|精神突进|精神突進|オーバーヒート|りゅうせいぐん|リーフストーム)\s*(?:之?后|後|打完)", re.IGNORECASE), "self_spa_drop", ("spa",), "-2 SpA after use"),
    (re.compile(r"淘金潮\s*(?:之?后|後|打完)|ゴールドラッシュ後", re.IGNORECASE), "Make It Rain", ("spa",), "-1 SpA after use"),
    (re.compile(r"(?:近身战|近身戰|画龙点睛|畫龍點睛|インファイト)\s*(?:之?后|後|打完)", re.IGNORECASE), "self_def_drop", ("def", "spd"), "-1 Def / -1 SpD after use"),
    (re.compile(r"(?:酸液炸弹|酸液炸彈|假哭|金属音|金屬音|アシッドボム|うそなき|きんぞくおん)\s*(?:之?后|後|命中[后後])", re.IGNORECASE), "target_spd_drop", ("spd",), "-2 SpD on target"),
    (re.compile(r"(?:刺耳声|刺耳聲|いやなおと)\s*(?:之?后|後|命中[后後])", re.IGNORECASE), "Screech", ("def",), "-2 Def on target"),
    (re.compile(r"(?:撒娇|撒嬌|羽毛舞|あまえる|フェザーダンス)\s*(?:之?后|後|命中[后後])", re.IGNORECASE), "Charm", ("atk",), "-2 Atk on target"),
)

_ACCURACY_QUERY_RE = re.compile(
    r"命中率|命中|必中|[会會]空[吗嗎]|能打中|打得中|闪避|閃避|回避|变小|變小|めいちゅう|かいひ|ちいさくなる|\baccuracy\b|\bevasion\b|\bhit\s+rate\b|\bmiss\b",
    re.IGNORECASE,
)

_SUBSTITUTE_QUERY_RE = re.compile(
    r"替身|みがわり|\bsubstitute\b|\bbreak\s+(?:the\s+)?sub\b",
    re.IGNORECASE,
)


def extract_field_overrides(question: str, *, mask_terms: Iterable[str] = ()) -> dict[str, Any]:
    """Deterministically extract stated weather, terrain, screens, Helping Hand, and Gravity from `question`."""
    work = unicodedata.normalize("NFKC", str(question or ""))
    if not work.strip():
        return {}
    for term in sorted({t.strip() for t in mask_terms if isinstance(t, str) and t.strip()}, key=len, reverse=True):
        hit = _find_term(work, [term])
        while hit is not None:
            work = _mask_span(work, hit[0], hit[1])
            hit = _find_term(work, [term])
    out: dict[str, Any] = {}
    for pat, w in _FIELD_WEATHER_PATTERNS:
        if pat.search(work):
            out["weather"] = w
            break
    for pat, t in _FIELD_TERRAIN_PATTERNS:
        if pat.search(work):
            out["terrain"] = t
            break
    for pat, flag in _FIELD_FLAG_PATTERNS:
        if pat.search(work):
            out[flag] = True
    return out


def question_asks_accuracy(question: str) -> bool:
    return bool(_ACCURACY_QUERY_RE.search(str(question or "")))


def question_asks_substitute(question: str) -> bool:
    return bool(_SUBSTITUTE_QUERY_RE.search(str(question or "")))


_EXPLICIT_CRIT_RE = re.compile(
    r"(?:暴[击擊]|要害|急所)|\bcrit(?:ical\s+hit)?\b",
    re.IGNORECASE,
)
_NEGATED_CRIT_RE = re.compile(
    r"(?:不会|不會|没有|沒有|不|非|未|没|无|無)\s*(?:暴击|暴擊|击中要害|擊中要害|要害)|急所に当たらない|"
    r"\b(?:non[-\s]?|no\s+|without\s+(?:a\s+)?)crit(?:ical\s+hit)?\b",
    re.IGNORECASE,
)


def question_crit_override(question: str) -> bool | None:
    """Leave certainty and probability questions to the engine's automatic resolution."""
    text = str(question or "")
    if re.search(
        r"(?:会不会|會不會)(?:暴[击擊]|[击擊]中要害)|(?:暴[击擊]|要害)(?:率|概率|几率|機率|吗|嗎)|急所率|"
        r"\bcrit(?:ical\s+hit)?\s+(?:rate|chance)\b|"
        r"\b(?:will|can|does)\s+(?:it|this)\s+crit\b", text, re.I
    ):
        return None
    if _NEGATED_CRIT_RE.search(text):
        return False
    return True if _EXPLICIT_CRIT_RE.search(text) else None


def question_requests_crit(question: str) -> bool:
    return question_crit_override(question) is True


def question_negates_crit(question: str) -> bool:
    """True when `question` explicitly asks for a non-critical hit."""
    return question_crit_override(question) is False


def extract_call_overrides(question: str) -> dict[str, Any]:
    """Deterministically extract top-level call flags (`implied_format`, `switch_in_drops`, `hits`, `single_target`)."""
    text = unicodedata.normalize("NFKC", str(question or ""))
    if not text.strip():
        return {}
    out: dict[str, Any] = {}
    has_single = bool(_SINGLES_FORMAT_CUE_RE.search(text))
    has_double = bool(_DOUBLES_FORMAT_CUE_RE.search(text))
    if has_double and not has_single:
        out["implied_format"] = "double"
    elif has_single and not has_double:
        out["implied_format"] = "single"
    if _NO_INTIMIDATE_RE.search(text):
        out["switch_in_drops"] = False
    m_hits = _HITS_COUNT_RE.search(text)
    if m_hits:
        raw_h = m_hits.group("h1") or m_hits.group("h2") or m_hits.group("h3")
        if raw_h and raw_h in _HIT_NUM_TOKENS:
            out["hits"] = _HIT_NUM_TOKENS[raw_h]
    if _SINGLE_TARGET_RE.search(text):
        out["single_target"] = True
    return out


def audit_question_conditions(
    question: str,
    *,
    attacker: Mapping[str, Any],
    defender: Mapping[str, Any],
    move: str = "",
    move_category: str | None = None,
    field: Mapping[str, Any] | None = None,
    fmt: str = "single",
) -> list[str]:
    """Cross-check `question` for stated battle cues that failed to land in `attacker`/`defender`/`field`.

    Returns a list of concise English warnings for the LLM tool response so a non-thinking model can
    self-correct in round 2 whenever a setup move, stat stage, HP state, Tailwind or format cue was missed.
    """
    text = unicodedata.normalize("NFKC", str(question or ""))
    if not text.strip():
        return []
    warnings: list[str] = []
    atk_boosts = attacker.get("boosts") if isinstance(attacker.get("boosts"), Mapping) else {}
    dfd_boosts = defender.get("boosts") if isinstance(defender.get("boosts"), Mapping) else {}
    field = field or {}

    for pat, tag, axes, desc in _STAGE_AUDIT_CUES:
        m = pat.search(text)
        if not m:
            continue
        if move and move == tag:
            continue
        has_axis = any(int(atk_boosts.get(ax, 0)) != 0 or int(dfd_boosts.get(ax, 0)) != 0 for ax in axes)
        if not has_axis:
            warnings.append(
                f"Question mentions '{m.group(0)}' ({tag}: {desc}), but boosts on {', '.join(axes)} are 0 — "
                "re-call with the corresponding stat stages in attacker_set.boosts or defender_set.boosts."
            )

    default_axis = (
        "def" if move == "Body Press"
        else "atk" if move_category == "Physical"
        else "spa" if move_category == "Special"
        else None
    )
    stated_boosts = _extract_boosts(text, default_stat=default_axis)
    for st, val in stated_boosts.items():
        if int(atk_boosts.get(st, 0)) == 0 and int(dfd_boosts.get(st, 0)) == 0:
            warnings.append(
                f"Question states a '{val:+d} {st}' stage, which was not applied to either side's boosts."
            )

    if re.search(r"顺风|順風|おいかぜ|\btailwind\b", text, re.IGNORECASE):
        atk_side = field.get("attackerSide") if isinstance(field.get("attackerSide"), Mapping) else {}
        dfd_side = field.get("defenderSide") if isinstance(field.get("defenderSide"), Mapping) else {}
        if not atk_side.get("tailwind") and not dfd_side.get("tailwind"):
            if move in ("Electro Ball", "Gyro Ball") or attacker.get("ability") == "Wind Rider" or defender.get("ability") == "Wind Rider":
                warnings.append(
                    "Question mentions Tailwind (顺风), which affects Electro Ball / Gyro Ball / Wind Rider, "
                    "but neither field.attacker_tailwind nor field.defender_tailwind was set."
                )

    call_ov = extract_call_overrides(text)
    if call_ov.get("implied_format") == "double" and str(fmt).lower().startswith("single"):
        warnings.append(
            "Question mentions a Doubles mechanic, but format='single' was used (affects spread 0.75x and screen 2/3x)."
        )
    return warnings


__all__ = (
    "CANONICAL_STATUSES",
    "COMMON_ITEM_NICKNAMES",
    "EV_MAX",
    "EV_TOTAL_MAX",
    "NATURE_BY_MODS",
    "PRESET_DEFS",
    "PRESET_IDS",
    "PRESET_LOOKUP",
    "SP_MAX",
    "SP_TOTAL_MAX",
    "TERRAIN_ABILITIES",
    "WEATHER_ABILITIES",
    "audit_question_conditions",
    "evs_to_sps",
    "exceeds_sp_system_as_evs",
    "expand_presets",
    "extract_call_overrides",
    "extract_combatant_clauses",
    "extract_field_overrides",
    "isolate_stated_build",
    "normalize_spread_or_evs",
    "normalize_status",
    "parse_clause_overrides",
    "question_asks_accuracy",
    "question_asks_substitute",
    "question_crit_override",
    "question_negates_crit",
    "question_requests_crit",
    "resolve_preset_id",
    "sp_from_ev",
)
