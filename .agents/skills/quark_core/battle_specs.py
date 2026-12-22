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
        "Burned": ("burned", "burn", "brn", "灼伤", "灼傷", "烧伤", "燒傷", "灼伤状态", "烧伤状态", "やけど", "やけど状態", "火傷"),
        "Paralyzed": ("paralyzed", "paralyze", "paralysis", "par", "麻痹", "麻痺", "麻痹状态", "まひ", "まひ状態"),
        "Badly Poisoned": (
            "badlypoisoned", "toxic", "tox", "badpoison",
            "剧毒", "劇毒", "剧毒状态", "劇毒狀態", "猛毒", "もうどく", "もうどく状態",
        ),
        "Poisoned": (
            "poisoned", "poison", "psn",
            "中毒", "中毒状态", "中毒狀態", "毒状态", "毒狀態", "どく", "どく状態", "毒状態",
        ),
        "Asleep": ("asleep", "sleep", "slp", "睡眠", "睡眠状态", "睡着", "ねむり", "ねむり状態", "眠り"),
        "Frozen": ("frozen", "freeze", "frz", "冰冻", "冰凍", "冰冻状态", "冻住", "こおり状態", "氷状態"),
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
        (r"极限物攻|極限物攻|物攻极限|物攻極限|极限攻击|極限攻擊|极限攻|極限攻|物攻特化|攻击特化|[aＡ]特化|特化[aＡ]|\bmax\s*at(?:k|tack)\b|\b252\+\s*atk\b|\b32\+\s*atk\b", "max_atk"),
        (r"满物攻|滿物攻|满攻击|滿攻擊|满攻|滿攻|准物攻|準物攻|准攻|準攻|满[aＡ]|滿[aＡ]|[aＡ]\s*ぶっぱ|\bfull\s*at(?:k|tack)\b", "full_atk"),
        (r"极限物耐|極限物耐|物耐极限|物耐極限|物耐特化|hb特化|特化hb|\bmax\s*phys(?:ical)?\s*bulk\b", "max_phys_bulk"),
        (r"满物耐|滿物耐|\bfull\s*phys(?:ical)?\s*bulk\b", "full_phys_bulk"),
        (r"极限特耐|極限特耐|特耐极限|特耐極限|特耐特化|hd特化|特化hd|\bmax\s*spec(?:ial)?\s*bulk\b", "max_spec_bulk"),
        (r"满特耐|滿特耐|\bfull\s*spec(?:ial)?\s*bulk\b", "full_spec_bulk"),
        (r"极限物防|極限物防|极限防御|極限防禦|物防极限|物防特化|[bＢ]特化|特化[bＢ]|\b252\+\s*def\b|\b32\+\s*def\b", "max_def"),
        (r"满物防|滿物防|满防御|滿防禦|满防|滿防|\bfull\s*def(?:ense)?\b", "full_def"),
        (r"极限特防|極限特防|特防极限|特防特化|[dＤ]特化|特化[dＤ]|\b252\+\s*sp\.?\s*d(?:ef)?\b|\b32\+\s*sp\.?\s*d(?:ef)?\b", "max_spd"),
        (r"满特防|滿特防|\bfull\s*sp\.?\s*d(?:ef)?\b", "full_spd"),
        (r"满\s*hp|滿\s*hp|极限\s*hp|極限\s*hp|满血|滿血|满体力|滿體力|[hＨ]\s*ぶっぱ|\bmax\s*hp\b|\bfull\s*hp\b", "full_hp"),
        (r"最速|极限速度|極限速度|速度极限|速度極限|极限速|極限速|速度特化|[sＳ]特化|特化[sＳ]|\bfastest\b|\bmax\s*spe(?:ed)?\b|\b252\+\s*spe\b|\b32\+\s*spe\b", "fastest"),
        (r"准速|準速|满速|滿速|满速度|滿速度|\bfull\s*spe(?:ed)?\b", "full_spe"),
        (r"极限低速|極限低速|底速|最慢|最遅|\bmin\s*spe(?:ed)?\b|\b0-\s*spe\b", "min_spe"),
        (r"(?:0|０|零|无|無)\s*(?:点\s*)?(?:努力值|努力|sp\b|ev\b|evs\b)|无振|無振|無振り|白板|无投入|無投入|\buninvested\b|\bzero\s*(?:sp|evs?)\b", "uninvested"),
    )
)

_CLAUSE_STATUSES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"剧毒状态|劇毒狀態|剧毒|劇毒|猛毒|もうどく状態|もうどく|\bbadly\s+poisoned\b", re.IGNORECASE), "Badly Poisoned"),
    (re.compile(r"中毒状态|中毒狀態|中毒|毒状态|毒狀態|どく状態|毒状態|\bpoisoned\b", re.IGNORECASE), "Poisoned"),
    (re.compile(r"灼伤状态|灼傷狀態|烧伤状态|燒傷狀態|灼伤|灼傷|烧伤|燒傷|やけど状態|やけど|火傷|\bburned\b", re.IGNORECASE), "Burned"),
    (re.compile(r"麻痹状态|麻痺狀態|麻痹|麻痺|まひ状態|まひ|\bparalyzed\b", re.IGNORECASE), "Paralyzed"),
    (re.compile(r"睡眠状态|睡眠狀態|睡眠|睡着|ねむり状態|ねむり|\basleep\b", re.IGNORECASE), "Asleep"),
    (re.compile(r"冰冻状态|冰凍狀態|冰冻|冰凍|冻住|こおり状態|氷状態|\bfrozen\b", re.IGNORECASE), "Frozen"),
)

_NO_ITEM_RE = re.compile(
    r"无道具|無道具|不带道具|不帶道具|没带道具|空道具|持ち物なし|道具なし|\bno\s+item\b|\bitemless\b",
    re.IGNORECASE,
)

_ZERO_IV_RE = re.compile(
    r"(?:0|０|零)\s*(?:速|攻|物攻|特攻)?\s*(?:个体值|個體值|个体|個體|iv\b|ivs\b)|[sＳaＡ]\s*0\s*(?:个体|個體)",
    re.IGNORECASE,
)

_INTIMIDATED_RE = re.compile(r"被威吓|吃威吓|受威吓|威吓后|威嚇後|\bintimidated\b", re.IGNORECASE)

_STAT_NAME_MAP: tuple[tuple[str, str], ...] = (
    ("特攻", "spa"), ("特殊攻击", "spa"), ("sp.atk", "spa"), ("spatk", "spa"), ("spa", "spa"),
    ("特防", "spd"), ("特殊防御", "spd"), ("sp.def", "spd"), ("spdef", "spd"), ("spd", "spd"),
    ("物攻", "atk"), ("攻击", "atk"), ("攻擊", "atk"), ("attack", "atk"), ("atk", "atk"),
    ("物防", "def"), ("防御", "def"), ("防禦", "def"), ("defense", "def"), ("def", "def"),
    ("速度", "spe"), ("すばやさ", "spe"), ("speed", "spe"), ("spe", "spe"),
    ("体力", "hp"), ("體力", "hp"), ("hp", "hp"),
)

# Common unambiguous item nicknames players write flush in Chinese/Japanese/English clauses.
COMMON_ITEM_NICKNAMES: dict[str, str] = {
    "讲究围巾": "Choice Scarf", "围巾": "Choice Scarf", "スカーフ": "Choice Scarf", "scarf": "Choice Scarf",
    "讲究眼镜": "Choice Specs", "眼镜": "Choice Specs", "メガネ": "Choice Specs", "specs": "Choice Specs",
    "讲究头带": "Choice Band", "头带": "Choice Band", "钵卷": "Choice Band", "ハチマキ": "Choice Band", "choice band": "Choice Band",
    "生命宝珠": "Life Orb", "命玉": "Life Orb", "珠子": "Life Orb", "いのちのたま": "Life Orb", "life orb": "Life Orb",
    "突击背心": "Assault Vest", "背心": "Assault Vest", "チョッキ": "Assault Vest", "assault vest": "Assault Vest",
    "吃剩的东西": "Leftovers", "剩饭": "Leftovers", "たべのこし": "Leftovers", "leftovers": "Leftovers",
    "气势披带": "Focus Sash", "气腰": "Focus Sash", "タスキ": "Focus Sash", "focus sash": "Focus Sash",
    "文柚果": "Sitrus Berry", "オボンのみ": "Sitrus Berry", "sitrus berry": "Sitrus Berry",
    "进化奇石": "Eviolite", "辉石": "Eviolite", "しんかのきせき": "Eviolite", "eviolite": "Eviolite",
    "火焰宝珠": "Flame Orb", "火珠": "Flame Orb", "かえんだま": "Flame Orb", "flame orb": "Flame Orb",
    "剧毒宝珠": "Toxic Orb", "毒珠": "Toxic Orb", "どくどくだま": "Toxic Orb", "toxic orb": "Toxic Orb",
    "焦点镜": "Scope Lens", "ピントレンズ": "Scope Lens", "scope lens": "Scope Lens",
    "大葱": "Leek", "ながねぎ": "Leek",
    "达人带": "Expert Belt", "たつじんのおび": "Expert Belt", "expert belt": "Expert Belt",
    "凸凸头盔": "Rocky Helmet", "头盔": "Rocky Helmet", "ゴツゴツメット": "Rocky Helmet", "ゴツメ": "Rocky Helmet", "rocky helmet": "Rocky Helmet",
}

# Neutral Chinese nature names ("认真", "坦率", "害羞", "浮躁", "实干") are everyday adjectives,
# so in free prose they require "性格" nearby to avoid false matches.
AMBIGUOUS_PROSE_NATURES: frozenset[str] = frozenset({"认真", "坦率", "害羞", "浮躁", "实干"})

_RELATIONAL_SEP = re.compile(
    r"吃得下|扛得住|接得下|接下|顶得住|能扛|能接|被|"
    r"对上|对战|面對|面对|攻击|攻擊|打|对|對|秒|确一|确二|二确|"
    r"快过|快過|慢于|慢於|快还是|比|"
    r"\b(?:vs\.?|versus|into|against|hitting|do\s+to|does\s+to|takes?|survives?|outspeeds?|faster\s+than|slower\s+than)\b|"
    r"に対して|に対する|から",
    re.IGNORECASE,
)

_QUESTION_TAIL = re.compile(
    r"(?:能打多少|打多少|多少伤害|多少血|能确几|确几|能秒吗|能秒|秒得掉|吃得下吗|扛得住吗|快吗|谁快|哪个快).*$",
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
    """Extract explicit numeric SP or EV allocations from prose, e.g. ``'252特攻 4HP'`` or ``'32特攻'``."""
    stat_alts = "|".join(re.escape(k) for k, _ in _STAT_NAME_MAP)
    stat_lookup = {k.lower(): v for k, v in _STAT_NAME_MAP}
    # Avoid matching "+2特攻" or "特攻+2" (stat stages have explicit +/- signs without effort suffix).
    pat_num_first = re.compile(
        rf"(?<![+\-＋－\d])(\d{{1,3}})\s*(?:点\s*)?(?P<st>{stat_alts})(?:\s*(?:努力值|努力|sp\b|evs?\b))?",
        re.IGNORECASE,
    )
    pat_stat_first = re.compile(
        rf"(?P<st>{stat_alts})\s*(?:努力值|努力|sp\b|evs?\b)?\s*(?<![+\-＋－])(\d{{1,3}})(?!\s*(?:阶|階|段|级|級|%))",
        re.IGNORECASE,
    )
    found: dict[str, int] = {}
    for pat, num_group in ((pat_num_first, 1), (pat_stat_first, 2)):
        for m in pat.finditer(clause):
            # Reject "+2特攻" or "特攻+2" boost patterns
            prefix_char = clause[m.start() - 1:m.start()] if m.start() > 0 else ""
            between_slice = clause[m.start():m.end()]
            if prefix_char in "+-＋－" or "+" in between_slice or "-" in between_slice or "＋" in between_slice or "－" in between_slice:
                continue
            val = int(m.group(num_group))
            st = stat_lookup[m.group("st").lower()]
            if 0 <= val <= EV_MAX:
                found[st] = val
    if not found:
        return None, None
    is_ev = any(v > SP_MAX for v in found.values()) or bool(re.search(r"努力|\bevs?\b", clause, re.IGNORECASE))
    if is_ev:
        if sum(found.values()) > EV_TOTAL_MAX:
            return None, None
        return found, "evs"
    if sum(found.values()) > SP_TOTAL_MAX:
        return None, None
    return found, "sps"


def _extract_boosts(clause: str) -> dict[str, int]:
    """Extract explicit stat stages such as ``'+2特攻'``, ``'特攻+2'``, ``'-1 Atk'``, ``'被威吓'``."""
    boosts: dict[str, int] = {}
    if _INTIMIDATED_RE.search(clause):
        boosts["atk"] = -1
    stat_alts = "|".join(re.escape(k) for k, v in _STAT_NAME_MAP if v != "hp")
    stat_lookup = {k.lower(): v for k, v in _STAT_NAME_MAP if v != "hp"}
    p1 = re.compile(rf"([+\-＋－][1-6])\s*(?:阶|階|段|级|級)?\s*(?P<st>{stat_alts})(?!\w)", re.IGNORECASE)
    p2 = re.compile(rf"(?P<st>{stat_alts})\s*([+\-＋－][1-6])(?:\s*(?:阶|階|段|级|級))?", re.IGNORECASE)
    for pat, sign_group in ((p1, 1), (p2, 2)):
        for m in pat.finditer(clause):
            raw_num = m.group(sign_group).replace("＋", "+").replace("－", "-")
            st = stat_lookup[m.group("st").lower()]
            boosts[st] = int(raw_num)
    return {k: v for k, v in boosts.items() if v != 0}


def parse_clause_overrides(
    clause: str,
    *,
    ability_aliases: Mapping[str, Iterable[str]] | None = None,
    item_aliases: Mapping[str, Iterable[str]] | None = None,
    nature_aliases: Mapping[str, str] | None = None,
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

    # 7. Stat stage boosts.
    boosts = _extract_boosts(work)
    if boosts:
        out["boosts"] = boosts

    return out, notes


_EXPLICIT_CRIT_RE = re.compile(
    r"(?<!不)(?<!非)(?<!未)(?<!没)(?:暴击|击中要害|擊中要害|要害|急所)|\b(?:on\s+a\s+)?crit(?:ical\s+hit)?\b",
    re.IGNORECASE,
)
_NEGATED_CRIT_RE = re.compile(
    r"(?:不|非|未|没|无|無)\s*(?:暴击|击中要害|擊中要害|要害)|急所に当たらない|\b(?:non[-\s]?crit|no\s+crit|without\s+crit)\b",
    re.IGNORECASE,
)


def question_requests_crit(question: str) -> bool:
    """True when `question` explicitly asks for a critical hit (and does not negate it)."""
    text = str(question or "")
    if _NEGATED_CRIT_RE.search(text):
        return False
    return bool(_EXPLICIT_CRIT_RE.search(text))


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
    "evs_to_sps",
    "expand_presets",
    "extract_combatant_clauses",
    "isolate_stated_build",
    "normalize_status",
    "parse_clause_overrides",
    "question_requests_crit",
    "resolve_preset_id",
    "sp_from_ev",
)
