"""Simplified-Chinese official Pokémon Champions battle caption & banner grammar parser.

Table-driven and modular so Japanese/English parsers (`grammar_ja.py`, `grammar_en.py`) can drop
in beside it later with identical parsed action structures. Every entity name is closed-set
resolved through `VideoDex` + match roster + player nickname map.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

from .dex_lookup import VideoDex


@dataclass
class ParsedCaption:
    kind: str
    raw: str
    side: Literal["mine", "foe"] | None = None
    actor: str | None = None          # canonical species
    actors: list[str] = field(default_factory=list)
    target: str | None = None         # canonical species
    targets: list[str] = field(default_factory=list)
    target_side: Literal["mine", "foe"] | None = None
    move: str | None = None
    item: str | None = None
    ability: str | None = None
    mega_form: str | None = None
    stone: str | None = None
    weather: str | None = None
    terrain: str | None = None
    side_condition: str | None = None
    field_condition: str | None = None
    action: str | None = None         # start | end | set | inflict | cure | ...
    status: str | None = None
    boosts: dict[str, int] = field(default_factory=dict)
    winner: Literal["mine", "foe", "tie"] | None = None
    extra: dict[str, Any] = field(default_factory=dict)


_NOISE_PATTERNS = (
    re.compile(r"^\d{1,2}\s*[:：]\s*\d{2}$"),
    re.compile(r"^\d{2}\s*[:：][\s0-9.=,，'’＇）)！!■]+$"),
    re.compile(r"^\D{0,3}\d{1,3}\s*[:：月日]\s*\d{2}\D{0,3}$"),
    re.compile(r"^\d{2,3}\s+\d{2}/\S$"),
    re.compile(r"^\d+\s*/\s*\d+$"),
    re.compile(r"^\d+\s*%$"),
    re.compile(r"^[0-9A-Za-z\s:：.,()（）/%#@Φ&一\-+*?!！。'\"”’`~～—–…·＇<>|]+$"),
    re.compile(r"\.{4,}"),
    re.compile(r"^\d[\u4e00-\u9fff]$"),
    re.compile(r"(?:\d+连胜|\d+胜中|\d+连中|连胜中|^连中[！!。]?$|胜\d+胜中)"),
    re.compile(r"(?:会受到此效果|×\s*\d\.\d)"),
    re.compile(r"(?:特性|持有物).*(?:特性|持有物)"),
    re.compile(r"持有物"),
    re.compile(r"^(?:特性|持有物|替换|退出|查看状态|招式说明|级别|正在等待)"),
    re.compile(r"^替换\s*特性"),
    re.compile(r"^\d+只$"),
    re.compile(r"^[、，,。·：:.\s■口h0-9]+$"),
)

_STAT_TOKENS = (
    ("特攻", "spa"),
    ("特防", "spd"),
    ("攻击", "atk"),
    ("防御", "def"),
    ("速度", "spe"),
    ("命中率", "accuracy"),
    ("闪避率", "evasion"),
)

_WEATHER_START = (
    ("开始下雪", "Snow"),
    ("下起了冰雹", "Snow"),
    ("日照变强", "Sun"),
    ("白照变强", "Sun"),
    ("开始下雨", "Rain"),
    ("刮起了沙暴", "Sand"),
    ("开始刮沙暴", "Sand"),
)
_WEATHER_END = (
    ("雪停了", "Snow"),
    ("冰雹停了", "Snow"),
    ("日照恢复了正常", "Sun"),
    ("日照复原了", "Sun"),
    ("日照恢复", "Sun"),
    ("雨停了", "Rain"),
    ("沙暴平息了", "Sand"),
    ("沙暴停止了", "Sand"),
)
_TERRAIN_START = (
    ("脚下布满了电流", "Electric"),
    ("脚下电光飞闪", "Electric"),
    ("脚下长出了青草", "Grassy"),
    ("脚下青草如茵", "Grassy"),
    ("脚下变得很神奇", "Psychic"),
    ("脚下变得很奇妙", "Psychic"),
    ("脚下变得不可思议", "Psychic"),
    ("脚下传来了奇妙的感觉", "Psychic"),
    ("脚下笼罩着迷雾", "Misty"),
    ("脚下雾气缭绕", "Misty"),
    ("脚下迷雾缭绕", "Misty"),
)
_TERRAIN_END = (
    ("脚下的电流消失", "Electric"),
    ("脚下的电光消失", "Electric"),
    ("脚下的青草消失", "Grassy"),
    ("脚下的神奇感觉消失", "Psychic"),
    ("脚下的奇妙感觉消失", "Psychic"),
    ("脚下的迷雾消失", "Misty"),
)

_STATUS_INFLICT = (
    ("灼伤了", "Burned"),
    ("灼，伤了", "Burned"),
    ("麻痹了", "Paralyzed"),
    ("中了剧毒", "Badly Poisoned"),
    ("中剧毒了", "Badly Poisoned"),
    ("中毒了", "Poisoned"),
    ("睡着了", "Asleep"),
    ("冻住了", "Frozen"),
)

_TOP_BANNER_CONDITIONS = (
    ("极光幕", ("side_condition", "aurora_veil")),
    ("反射壁", ("side_condition", "reflect")),
    ("光墙", ("side_condition", "light_screen")),
    ("顺风", ("side_condition", "tailwind")),
    ("戏法空间", ("field_condition", "trick_room")),
    ("大晴天", ("weather", "Sun")),
    ("下雨", ("weather", "Rain")),
    ("沙暴", ("weather", "Sand")),
    ("下雪", ("weather", "Snow")),
    ("电气场地", ("terrain", "Electric")),
    ("青草场地", ("terrain", "Grassy")),
    ("精神场地", ("terrain", "Psychic")),
    ("薄雾场地", ("terrain", "Misty")),
)


def _strip_ocr_edge_noise(text: str) -> str:
    s = (text or "").strip()
    # Strip any leading non-CJK / non-alphanumeric OCR artifacts (e.g. "”，", "■", "}", "）", "—")
    s = re.sub(r"^[^0-9A-Za-z\u4e00-\u9fff]+", "", s)
    # Strip stray leading "一" strokes right before standard caption openers
    s = re.sub(r"^一+(?=(?:上吧|对手|对千|对子|对予))", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _dedup_move_prefix(s_clean: str) -> str:
    """Collapse duplicated move prefixes like '对手的长耳兔使出了 对子的长耳兔使出了 音速拳'."""
    if s_clean.count("使出了") < 2:
        return s_clean
    # Split right after each '使出了' and keep the last segment that actually carries a move name,
    # prepending its immediately preceding actor clause.
    parts = s_clean.split("使出了")
    # Example: ["对手的长耳兔", " 对子的长耳兔", " 音速拳"]
    for i in range(len(parts) - 1, 0, -1):
        mv_tail = parts[i].strip()
        if mv_tail:
            actor_part = parts[i - 1].strip()
            return f"{actor_part}使出了 {mv_tail}"
    return f"{parts[-2].strip()}使出了"


def _strip_side_prefix(raw: str) -> tuple[Literal["mine", "foe"], str]:
    s = _strip_ocr_edge_noise(raw)
    # Match "对手的X" (and minor OCR variants like "对千的X", "对子的X", "对予的X", "对于的X", "对宁的X"),
    # including empty tail when non-CJK (e.g. Katakana) nickname was dropped ("对手的").
    m = re.match(r"^(?:对手|对千|对子|对予|对于|对宁)(?:的)?(.*)$", s)
    if m:
        return "foe", m.group(1).strip()
    return "mine", s


def _resolve_actor(
    raw_name: str,
    side: Literal["mine", "foe"],
    *,
    dex: VideoDex,
    mine_roster: list[str],
    foe_roster: list[str],
    nicknames: dict[str, str],
    foe_nicknames: dict[str, str] | None = None,
    foe_strict: bool = False,
) -> str | None:
    if not (raw_name or "").strip():
        return None
    if side == "mine":
        return dex.resolve_pokemon(raw_name, roster=mine_roster, nicknames=nicknames, min_fuzzy=0.62)
    return dex.resolve_pokemon(
        raw_name,
        roster=foe_roster or None,
        nicknames=foe_nicknames or None,
        min_fuzzy=0.62,
        strict_roster=foe_strict,
    )


_ACTION_GUARD_WORDS = (
    "使出", "倒下", "派出", "回来", "换下", "收回", "降低", "提高", "提升", "下降",
    "发动", "效果", "要害", "进化", "天气", "场地", "脚下", "封住", "压迫感",
    "回复", "恢复", "削减", "拍落", "击中", "守护", "畏缩", "变成了", "身边",
)


def is_noise_caption(text: str, *, ignore_names: set[str] | None = None) -> bool:
    s = _strip_ocr_edge_noise(text)
    if len(s) < 2:
        return True
    # Reject garbled dot-spam with at most 1 stray Hanzi (e.g. "4oo.点. n .dth..7", "·..中.. 888")
    cjk_cnt = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
    if cjk_cnt <= 1 and s.count(".") >= 3:
        return True
    if ignore_names:
        s_bare = re.sub(r"^[0-9%％■）)】\]\s]+", "", s).rstrip("!！。.,， ")
        if s_bare in ignore_names:
            return True
        from difflib import SequenceMatcher
        has_action = any(w in s_bare for w in _ACTION_GUARD_WORDS)
        for ig in ignore_names:
            if len(ig) >= 3 and abs(len(s_bare) - len(ig)) <= 2 and SequenceMatcher(None, s_bare, ig).ratio() >= 0.65:
                return True
            if not has_action and len(ig) >= 4 and len(s_bare) <= len(ig) + 3:
                overlap = sum(1 for ch in set(s_bare) if ch in ig)
                if overlap >= 3:
                    return True
    for pat in _NOISE_PATTERNS:
        if pat.search(s):
            return True
    return False


def parse_top_field_banner(text: str) -> dict[str, Any] | None:
    """Parse top command-phase status strip like `极光幕状态 4/8` or `大晴天状态 3/5`."""
    s = _strip_ocr_edge_noise(text)
    if not s:
        return None
    for kw, (kind, val) in _TOP_BANNER_CONDITIONS:
        if kw in s:
            m = re.search(r"(\d)\s*[/7]\s*(\d)", s)
            rem = int(m.group(1)) if m else None
            tot = int(m.group(2)) if m else None
            return {"kind": kind, "value": val, "remaining": rem, "total": tot, "raw": s}
    return None


def parse_popup_zh(
    raw_text: str,
    *,
    side_hint: Literal["mine", "foe"],
    dex: VideoDex,
    mine_roster: list[str],
    foe_roster: list[str],
    nicknames: dict[str, str],
    foe_nicknames: dict[str, str] | None = None,
    foe_strict: bool = False,
) -> ParsedCaption | None:
    """Parse a 2-line left/right ability or item popup ('<Pokemon>的\\n<Ability/Item>')."""
    lines = [_strip_ocr_edge_noise(ln) for ln in (raw_text or "").splitlines() if ln.strip()]
    if len(lines) < 2:
        return None
    subj_line = lines[0].rstrip("!！。.,， ")
    val_line = lines[1].rstrip("!！。.,， ")
    if not subj_line.endswith("的") or len(subj_line) < 2 or not val_line:
        return None
    raw_name = subj_line[:-1].strip()
    # Strip optional '对手的' if ever present in popup text
    _, raw_name = _strip_side_prefix(raw_name)
    actor = _resolve_actor(
        raw_name,
        side_hint,
        dex=dex,
        mine_roster=mine_roster,
        foe_roster=foe_roster,
        nicknames=nicknames,
        foe_nicknames=foe_nicknames,
        foe_strict=foe_strict,
    )
    if not actor and side_hint != "foe":
        return None

    # 1. Try matching abilities (preferring this species's own legal abilities, including Mega forms)
    pf = dex.pokemon.get(actor) if actor else None
    cand_abs: list[str] = []
    if pf:
        cand_abs.extend(pf.abilities)
        for mf in dex.mega_by_base.get(pf.base_species, ()):
            cand_abs.extend(mf.abilities)
    ab_hit = dex.resolve_ability(val_line, min_fuzzy=0.76)
    if ab_hit:
        # Also allow copied abilities like Trace -> Armor Tail!
        return ParsedCaption(
            kind="ability_popup",
            raw=raw_text,
            side=side_hint,
            actor=actor,
            ability=ab_hit,
            extra={"rawActor": raw_name},
        )
    # Looser fuzzy match strictly against this species's known legal abilities
    if cand_abs:
        from difflib import SequenceMatcher
        q = re.sub(r"\s+", "", val_line)
        best_ab = max(
            ((SequenceMatcher(None, q, dex.abilities.get(ab, "")).ratio(), ab) for ab in cand_abs),
            key=lambda x: x[0],
            default=(0.0, None),
        )
        if best_ab[0] >= 0.62 and best_ab[1]:
            return ParsedCaption(
                kind="ability_popup",
                raw=raw_text,
                side=side_hint,
                actor=actor,
                ability=best_ab[1],
                extra={"rawActor": raw_name},
            )

    # 2. Try matching held item popups (e.g., Focus Sash, Booster Energy, Air Balloon, Berry)
    it_hit = dex.resolve_item(val_line, min_fuzzy=0.78)
    if it_hit:
        return ParsedCaption(
            kind="item_popup",
            raw=raw_text,
            side=side_hint,
            actor=actor,
            item=it_hit,
            extra={"rawActor": raw_name},
        )
    return None


def parse_caption_zh(
    raw_text: str,
    *,
    dex: VideoDex,
    mine_roster: list[str],
    foe_roster: list[str],
    nicknames: dict[str, str],
    foe_nicknames: dict[str, str] | None = None,
    ignore_names: set[str] | None = None,
    foe_strict: bool = False,
) -> ParsedCaption | None:
    """Parse one Simplified-Chinese official Pokémon Champions battle caption."""
    s = _strip_ocr_edge_noise(raw_text)
    if is_noise_caption(s, ignore_names=ignore_names):
        return None
    # Strip trailing exclamation / quote / punctuation noise for easier regex matching
    s_clean = s.rstrip("!！。.,，:： ”\"'’“")

    def _res(raw_n: str, sd: Literal["mine", "foe"]) -> str | None:
        return _resolve_actor(
            raw_n,
            sd,
            dex=dex,
            mine_roster=mine_roster,
            foe_roster=foe_roster,
            nicknames=nicknames,
            foe_nicknames=foe_nicknames,
            foe_strict=foe_strict,
        )

    # 1. Victory / defeat / forfeit / tie
    if "选择了投降" in s_clean:
        return ParsedCaption(kind="forfeit", raw=s)
    if "限制时间到了" in s_clean or "打成了平局" in s_clean:
        return ParsedCaption(kind="battle_result", raw=s, winner="tie")
    if "战胜了" in s_clean or "赢得了胜利" in s_clean:
        return ParsedCaption(kind="battle_result", raw=s, winner="mine")
    if re.search(r"被.+打败了", s_clean) or "输掉了" in s_clean or "眼前一黑" in s_clean:
        return ParsedCaption(kind="battle_result", raw=s, winner="foe")

    # 2. Switch-in / Lead send-out
    # Our side: "上吧！戟脊龙！" or doubles "上吧！奇麒麟！ 炽焰咆哮虎！"
    # Also tolerate duplicated OCR line ("上吧！载春龙！ 上吧！戟脊龙！") and rare 1-char opener glitch ("帆！闪王牌！")
    m = re.search(r"(?:上吧|[帆止土]吧?)[！!\s]+(.+)$", s_clean)
    if m:
        body = m.group(1)
        if "上吧" in body:
            body = re.split(r"上吧[！!\s]+", body)[-1]
        parts = [p.strip() for p in re.split(r"[！!、,，\s和]+", body) if p.strip()]
        resolved = []
        for p in parts:
            sp = _res(p, "mine")
            if sp and sp not in resolved:
                resolved.append(sp)
        if resolved:
            return ParsedCaption(kind="send_out", raw=s, side="mine", actor=resolved[0], actors=resolved)

    # Pivot move switch-out ("对手的早2 要回到日的身边了！" / "炽焰咆哮虎 要回到超级健忘吧的身边了！" / dropped trainer name "要回到的身边了")
    m_piv = re.match(r"^(.+?)\s*要回到.*?的身边了$", s_clean)
    if m_piv:
        side_p, raw_p = _strip_side_prefix(m_piv.group(1))
        sp_p = _res(raw_p, side_p)
        if sp_p or side_p == "foe":
            return ParsedCaption(kind="pivot_withdraw", raw=s, side=side_p, actor=sp_p, extra={"rawActor": raw_p})

    # Eject Button switch-out ("对手的炽焰咆哮虎 要用逃脱按键回去了！")
    m_eb = re.match(r"^(.+?)\s*要用逃脱按键回去了$", s_clean)
    if m_eb:
        eb_side, eb_raw = _strip_side_prefix(m_eb.group(1))
        eb_sp = _res(eb_raw, eb_side)
        if eb_sp or eb_side == "foe":
            return ParsedCaption(
                kind="item_trigger",
                raw=s,
                side=eb_side,
                actor=eb_sp,
                item="Eject Button",
                action="consume",
                extra={"rawActor": eb_raw, "withdraw": True},
            )

    # Phazing drag-in (Red Card / Roar / Whirlwind / Dragon Tail: "洛托姆 被拖进了战斗！")
    m_drag = re.match(r"^(.+?)\s*被拖进了战斗$", s_clean)
    if m_drag:
        side_d, raw_d = _strip_side_prefix(m_drag.group(1))
        sp_d = _res(raw_d, side_d)
        if sp_d or side_d == "foe":
            return ParsedCaption(kind="drag_in", raw=s, side=side_d, actor=sp_d, actors=[sp_d] if sp_d else [], extra={"rawActor": raw_d})

    # Harmless switch-attempt message ("大剑鬼已经在战斗了。")
    if re.search(r"已经在战斗了$", s_clean):
        return ParsedCaption(kind="already_in_battle", raw=s)

    # Our side recall: "戟脊龙，回来！" / "炽焰咆哮虎，回来"
    m = re.match(r"^(.+?)[,，\s]+回来$", s_clean)
    if m:
        sp = _res(m.group(1), "mine")
        if sp:
            return ParsedCaption(kind="recall", raw=s, side="mine", actor=sp)

    # Opponent send-out: "<trainer>派出了一家鼠 和沙奈朵！" / "fefetlord 派出了charming man!" / "carmm 派出”烈咬陆鲨！“"
    m = re.search(r"派出[了”\"'’]?\s*(.*)$", s_clean)
    if m:
        body = m.group(1).strip().strip("”\"'’！! ")
        raw_parts = [p.strip() for p in re.split(r"\s*和\s*", body)]
        # Keep non-empty raw names; handle doubles "派出了 和！" when Katakana nicknames dropped
        non_empty = [p for p in raw_parts if p]
        resolved = []
        for p in non_empty:
            sp = _res(p, "foe")
            if sp and sp not in resolved:
                resolved.append(sp)
        return ParsedCaption(
            kind="send_out",
            raw=s,
            side="foe",
            actor=resolved[0] if resolved else None,
            actors=resolved,
            extra={"rawActors": non_empty, "isDoubleSend": "和" in body},
        )

    # Opponent recall: "<trainer>收回了X！" / "<trainer>换下了 X！" (tolerates dropped `了` & empty Katakana nicknames!)
    m = re.search(r"(?:收回了|换下了|换下)\s*(.*)$", s_clean)
    if m:
        raw_n = m.group(1).strip()
        sp = _res(raw_n, "foe") if raw_n else None
        return ParsedCaption(kind="recall", raw=s, side="foe", actor=sp, extra={"rawActor": raw_n})

    # 3. Mega Evolution reaction & transformation (preserves trailing X/Y/Z suffix + rawActor nickname!)
    # "对手的charmingman的烈咬陆鲨进化石Z和 fefetlord的全一环起了反应！"
    # "对手的雷丘的雷丘进化石Y和 ...起了反应！"
    if "进化石" in s_clean:
        side_m, body_m = _strip_side_prefix(s_clean)
        m = re.match(r"^(.+?)的(.+?进化石\s*[XYZxyzＸＹＺ乙]?)(?:和|与|起|$)", body_m)
        if not m:
            m2 = re.search(
                r"((?:(?:对手|对千|对子|对予)的)?[^，,。！!]{1,24}?)的([^，,。！!\s]{1,12}?进化石\s*[XYZxyzＸＹＺ乙]?)(?:和|与|起|$)",
                s_clean,
            )
            if m2:
                side_m, raw_name = _strip_side_prefix(m2.group(1))
                stone_raw = m2.group(2)
            else:
                raw_name, stone_raw = "", ""
        else:
            raw_name, stone_raw = m.group(1).strip(), m.group(2).strip()
        if raw_name or stone_raw:
            actor = _res(raw_name, side_m) if raw_name else None
            mega_form, stone = dex.resolve_mega_form("", base_species=actor, stone_raw=stone_raw)
            if actor or mega_form:
                return ParsedCaption(
                    kind="mega_react",
                    raw=s,
                    side=side_m,
                    actor=actor,
                    mega_form=mega_form,
                    stone=stone,
                    extra={"rawActor": raw_name, "rawStone": stone_raw},
                )
        if "反应" in s_clean:
            return ParsedCaption(kind="mega_react_fragment", raw=s)
    if "起了反应" in s_clean and len(s_clean) <= 18:
        return ParsedCaption(kind="mega_react_fragment", raw=s)

    # "对手的长耳兔超级进化成了 超级长耳兔！" / "对手的charmingman超级进化成了 超级烈咬陆鲨！"
    if "超级进化成了" in s_clean:
        side_m, body_m = _strip_side_prefix(s_clean)
        m = re.search(r"(.+?)超级进化成了\s*(.+)$", body_m)
        if m:
            raw_name = m.group(1).strip()
            raw_mega = m.group(2).strip()
            actor = _res(raw_name, side_m)
            mega_form, stone = dex.resolve_mega_form(raw_mega, base_species=actor)
            if actor or mega_form:
                return ParsedCaption(
                    kind="mega",
                    raw=s,
                    side=side_m,
                    actor=actor,
                    mega_form=mega_form,
                    stone=stone,
                    extra={"rawActor": raw_name, "rawMega": raw_mega},
                )

    # 2nd-line Mega transformation fragment when line 1 scrolled off (e.g. "超级具甲武者！")
    if s_clean.startswith("超级") and len(s_clean) <= 10:
        mf_only, _ = dex.resolve_mega_form(s_clean)
        if mf_only:
            return ParsedCaption(kind="mega_react_fragment", raw=s, mega_form=mf_only)

    # 4. Pre-move guards: Taunt / Choice / Encore / generic move-blocked captions that contain "使出"
    m_tnt_blk = re.match(r"^(.+?)\s*受到了挑[衅畔]?[，,\s]*无法使出(.+)$", s_clean)
    if m_tnt_blk:
        tb_side, tb_raw = _strip_side_prefix(m_tnt_blk.group(1))
        tb_sp = _res(tb_raw, tb_side)
        tb_mv = dex.resolve_move(m_tnt_blk.group(2).strip(), actor=tb_sp)
        if tb_sp or tb_side == "foe":
            return ParsedCaption(kind="move_blocked", raw=s, side=tb_side, actor=tb_sp, move=tb_mv, extra={"rawActor": tb_raw, "reason": "taunt"})
    m_lock_blk = re.match(r"^(.+?)\s*只能使出(.+)$", s_clean)
    if m_lock_blk:
        lb_side, lb_raw = _strip_side_prefix(m_lock_blk.group(1))
        lb_sp = _res(lb_raw, lb_side)
        if lb_sp or lb_side == "foe":
            return ParsedCaption(kind="move_blocked", raw=s, side=lb_side, actor=lb_sp, extra={"rawActor": lb_raw, "reason": "locked"})
    m_gen_blk = re.match(r"^(.*?)无法使出这个招式$", s_clean)
    if m_gen_blk:
        gb_subj = m_gen_blk.group(1).strip()
        if gb_subj:
            gb_side, gb_raw = _strip_side_prefix(gb_subj)
            gb_sp = _res(gb_raw, gb_side)
            if gb_sp or gb_side == "foe":
                return ParsedCaption(kind="move_blocked", raw=s, side=gb_side, actor=gb_sp, extra={"rawActor": gb_raw})
        else:
            return ParsedCaption(kind="move_blocked", raw=s)

    # Move declaration: "<actor>使出了 <move>！" (tolerates dropped `了`, `便出了`, `使出？`, `使7`, `使出”`, minor `使比/护上/，出了` OCR glitches)
    s_mv = _dedup_move_prefix(s_clean)
    m = re.match(r"^(.+?)(?:[使便]出了|使出[？?”\"'’]+\s*|使出\s+|使7\s*|使比\s+|护上\s+|[，,]\s*出了\s+)(.*)$", s_mv)
    if m:
        side, raw_name = _strip_side_prefix(m.group(1))
        actor = _res(raw_name, side)
        mv_raw = m.group(2).strip().strip("■ ")
        has_verb = ("使出了" in s_mv or "便出了" in s_mv)
        if (actor or side == "foe") and not mv_raw and has_verb:
            return ParsedCaption(kind="partial_move", raw=s, side=side, actor=actor, extra={"rawActor": raw_name})
        mv_clean = re.sub(r"[Il|1]+$", "", mv_raw).strip() if mv_raw else ""
        move = dex.resolve_move(mv_clean, actor=actor) if mv_clean else None
        if not move and mv_raw:
            move = dex.resolve_move(mv_raw, actor=actor)
        if not move and " " in mv_clean:
            for tok in mv_clean.split():
                move = dex.resolve_move(tok, actor=actor)
                if move:
                    break
        if (has_verb and (actor or (side == "foe" and move))) or (move and (actor or side == "foe")):
            return ParsedCaption(
                kind="move",
                raw=s,
                side=side,
                actor=actor,
                move=move,
                extra={"rawMove": mv_raw, "rawActor": raw_name},
            )

    # 5. Faint: "九尾倒下了" / "对手的倒下了！" / "对手的肯泰罗倒下？！"
    m = re.match(r"^(.+?)倒下[了？?]?$", s_clean)
    if m:
        side, raw_name = _strip_side_prefix(m.group(1))
        actor = _res(raw_name, side)
        if actor or side == "foe":
            return ParsedCaption(kind="faint", raw=s, side=side, actor=actor, extra={"rawActor": raw_name})

    # 6. Protect / guard stance, Helping Hand, & blocking attacks
    m_hh = re.match(r"^(.+?)摆出了\s*帮助(.+?)的架[势垫热]?$", s_clean)
    if m_hh:
        a_side, a_raw = _strip_side_prefix(m_hh.group(1))
        t_side, t_raw = _strip_side_prefix(m_hh.group(2))
        a_sp = _res(a_raw, a_side)
        t_sp = _res(t_raw, t_side)
        if a_sp or a_side == "foe":
            return ParsedCaption(kind="helping_hand", raw=s, side=a_side, actor=a_sp, target=t_sp, target_side=t_side, extra={"rawActor": a_raw, "rawTarget": t_raw})
    m = re.match(r"^(.+?)\s*摆出了防守的架[势垫热]?$", s_clean)
    if m:
        side, raw_name = _strip_side_prefix(m.group(1))
        actor = _res(raw_name, side)
        if actor or side == "foe":
            return ParsedCaption(kind="protect_stance", raw=s, side=side, actor=actor, extra={"rawActor": raw_name})

    m = re.match(r"^(.+?)\s*在攻[击表丰]中守护住了自己$", s_clean)
    if m:
        side, raw_name = _strip_side_prefix(m.group(1))
        actor = _res(raw_name, side)
        if actor or side == "foe":
            return ParsedCaption(kind="protected", raw=s, side=side, target=actor, target_side=side, extra={"rawActor": raw_name})

    # Quick Guard / Wide Guard / Crafty Shield side-protection & block
    if re.search(r"周围正受到\s*(?:快速防守|广域防守|戏法防守)的保护$", s_clean):
        side = "foe" if "对手" in s_clean else "mine"
        return ParsedCaption(kind="protect_stance", raw=s, side=side)
    m_qg = re.match(r"^(.+?)\s*受到了(?:快速防守|广域防守|戏法防守)的保护$", s_clean)
    if m_qg:
        side, raw_name = _strip_side_prefix(m_qg.group(1))
        actor = _res(raw_name, side)
        if actor or side == "foe":
            return ParsedCaption(kind="protected", raw=s, side=side, target=actor, target_side=side, extra={"rawActor": raw_name})

    # 7. Critical hit (Singles: "击中了要害！" / Doubles: "击中了奇麒麟的要害！"; tolerates OCR typos & scrolled line-1)
    if (
        "要害" in s_clean
        or re.search(r"[击注主玉]?中[了”\"'’]?\s*.*[要姜][害善喜售书書]", s_clean)
        or re.search(r"[击注主玉]中了.+的要", s_clean)
        or re.search(r"的要[害善喜售书書]?$", s_clean)
    ):
        m_t = re.search(r"[击注主玉]中了(.+?)的[要姜]", s_clean) or re.match(r"^(.+?)的[要姜][害善喜售书書]?$", s_clean)
        if m_t:
            tside, tname = _strip_side_prefix(m_t.group(1))
            tgt = _res(tname, tside)
            if tgt or tside == "foe":
                return ParsedCaption(kind="crit", raw=s, target=tgt, target_side=tside, extra={"rawTarget": tname})
        return ParsedCaption(kind="crit", raw=s)

    # Multi-hit summary ("击中了3次！")
    m_mh = re.match(r"^击中了\s*(\d)\s*次$", s_clean)
    if m_mh:
        return ParsedCaption(kind="multihit_count", raw=s, extra={"hits": int(m_mh.group(1))})

    # 8. Move failed / missed / sealed / immune / effectiveness / flinch / encore / type change / stat-drop blocked
    if re.search(r"没有起[到至][，,\s]*效果", s_clean) or "招式失败了" in s_clean or "体力是全满的" in s_clean:
        return ParsedCaption(kind="failed", raw=s)
    if "没有命中" in s_clean or "没有击中" in s_clean or "避开了攻击" in s_clean:
        m_ms = re.search(r"没有击中(.+)$", s_clean)
        if m_ms:
            tside, tname = _strip_side_prefix(m_ms.group(1))
            tgt = _res(tname, tside)
            return ParsedCaption(kind="missed", raw=s, target=tgt, target_side=tside, extra={"rawTarget": tname})
        return ParsedCaption(kind="missed", raw=s)
    m_seal = re.match(r"^封住了(.+)的\s*([^的]+)$", s_clean)
    if m_seal:
        tside, tname = _strip_side_prefix(m_seal.group(1))
        tgt = _res(tname, tside)
        mv_s = dex.resolve_move(m_seal.group(2).strip(), actor=tgt)
        return ParsedCaption(
            kind="move_sealed",
            raw=s,
            target=tgt,
            target_side=tside,
            move=mv_s,
            extra={"rawTarget": tname, "rawMove": m_seal.group(2).strip()},
        )
    m_tc = re.match(r"^(.+?)\s*变成了(.+?)属性$", s_clean)
    if m_tc:
        side, raw_name = _strip_side_prefix(m_tc.group(1))
        actor = _res(raw_name, side)
        if actor or side == "foe":
            return ParsedCaption(
                kind="type_change",
                raw=s,
                side=side,
                actor=actor,
                extra={"rawType": m_tc.group(2).strip(), "rawActor": raw_name},
            )
    m_nb = re.match(r"^(.+?)的\s*(?:攻击|防御|特攻|特防|速度|命中率|闪避率|能力)不会降低$", s_clean)
    if m_nb:
        side, raw_name = _strip_side_prefix(m_nb.group(1))
        actor = _res(raw_name, side)
        if actor or side == "foe":
            return ParsedCaption(kind="stat_drop_blocked", raw=s, side=side, actor=actor, extra={"rawActor": raw_name})
    if "畏缩了" in s_clean:
        m_fl = re.match(r"^(.+?)\s*畏缩了", s_clean)
        if m_fl:
            side, raw_name = _strip_side_prefix(m_fl.group(1))
            actor = _res(raw_name, side)
            if actor or side == "foe":
                return ParsedCaption(kind="flinch", raw=s, side=side, actor=actor, extra={"rawActor": raw_name})
        return ParsedCaption(kind="flinch", raw=s)
    m_enc = re.match(r"^(.+?)\s*接受了再来一次$", s_clean)
    if m_enc:
        side, raw_name = _strip_side_prefix(m_enc.group(1))
        actor = _res(raw_name, side)
        if actor or side == "foe":
            return ParsedCaption(
                kind="volatile",
                raw=s,
                side=side,
                target=actor,
                target_side=side,
                action="start",
                extra={"volatile": "encore", "rawTarget": raw_name},
            )
    if "好像没有效果" in s_clean:
        m_t = re.match(r"^对(.+?)\s*好像没有效果", s_clean)
        if m_t:
            tside, tname = _strip_side_prefix(m_t.group(1))
            tgt = _res(tname, tside)
            return ParsedCaption(kind="immune", raw=s, target=tgt, target_side=tside, extra={"rawTarget": tname})
        return ParsedCaption(kind="immune", raw=s)
    # Move blocked by Armor Tail / Queenly Majesty / Psychic Terrain / Taunt / Disable ("炽焰咆哮虎 无法使用击掌奇袭！")
    m_blk = re.match(r"^(.+?)\s*无法使用(.+)$", s_clean)
    if m_blk:
        side, raw_name = _strip_side_prefix(m_blk.group(1))
        actor = _res(raw_name, side)
        mv_b = dex.resolve_move(m_blk.group(2).strip(), actor=actor)
        if actor or side == "foe":
            return ParsedCaption(kind="move_blocked", raw=s, side=side, actor=actor, move=mv_b, extra={"rawActor": raw_name, "rawMove": m_blk.group(2).strip()})

    # Encore ended ("对手的超能艳驼的 再来一次状态解除了！")
    m_enc_end = re.match(r"^(.+?)的\s*再来一次状态解除了$", s_clean)
    if m_enc_end:
        side, raw_name = _strip_side_prefix(m_enc_end.group(1))
        actor = _res(raw_name, side)
        if actor or side == "foe":
            return ParsedCaption(kind="volatile", raw=s, side=side, target=actor, target_side=side, action="end", extra={"volatile": "encore", "rawTarget": raw_name})

    # Frisk item reveal ("对手的火暴兽察觉到了 九尾的光之黏土！")
    m_frisk = re.match(r"^(.+?)察觉到了\s*(.+)的([^的]+)$", s_clean)
    if m_frisk:
        a_side, a_raw = _strip_side_prefix(m_frisk.group(1))
        t_side, t_raw = _strip_side_prefix(m_frisk.group(2))
        a_sp = _res(a_raw, a_side)
        t_sp = _res(t_raw, t_side)
        it_f = dex.resolve_item(m_frisk.group(3).strip())
        if a_sp or a_side == "foe":
            return ParsedCaption(
                kind="frisk",
                raw=s,
                side=a_side,
                actor=a_sp,
                target=t_sp,
                target_side=t_side,
                ability="Frisk",
                item=it_f,
                extra={"rawActor": a_raw, "rawTarget": t_raw},
            )

    # Drain heal ("从武灵潇那里 吸取了体力!" / noisy "从对可另- 吸取了为")
    m_drn = re.match(r"^从(.+?)(?:那里)?\s*吸取了[体为力]", s_clean)
    if m_drn:
        t_side, t_raw = _strip_side_prefix(m_drn.group(1))
        t_sp = _res(t_raw, t_side)
        return ParsedCaption(kind="drain_heal", raw=s, target=t_sp, target_side=t_side, extra={"rawTarget": t_raw})

    # Hospitality heal ("美纳斯喝光了 来悲粗茶泡的茶！" / "老翁龙喝光了 对手的来悲粗茶泡的茶")
    m_hosp = re.match(r"^(.+?)喝光了\s*(.+?)泡的茶$", s_clean)
    if m_hosp:
        h_side: Literal["mine", "foe"] = "foe" if ("对手" in m_hosp.group(1) or "对手" in m_hosp.group(2)) else "mine"
        _, ally_raw = _strip_side_prefix(m_hosp.group(1))
        _, host_raw = _strip_side_prefix(m_hosp.group(2))
        ally_sp = _res(ally_raw, h_side)
        host_sp = _res(host_raw, h_side)
        if ally_sp or host_sp or h_side == "foe":
            return ParsedCaption(
                kind="hospitality_heal",
                raw=s,
                side=h_side,
                actor=host_sp,
                target=ally_sp,
                target_side=h_side,
                ability="Hospitality",
                extra={"rawActor": host_raw, "rawTarget": ally_raw},
            )

    # Substitute start / hit / end
    m_sub_on = re.match(r"^(.+?)的\s*替身出现了$", s_clean)
    if m_sub_on:
        sb_side, sb_raw = _strip_side_prefix(m_sub_on.group(1))
        sb_sp = _res(sb_raw, sb_side)
        if sb_sp or sb_side == "foe":
            return ParsedCaption(
                kind="volatile",
                raw=s,
                side=sb_side,
                target=sb_sp,
                target_side=sb_side,
                action="start",
                extra={"volatile": "substitute", "rawTarget": sb_raw},
            )
    m_sub_hit = re.match(r"^替身代替(.+?)\s*承受了攻击$", s_clean)
    if m_sub_hit:
        sb_side, sb_raw = _strip_side_prefix(m_sub_hit.group(1))
        sb_sp = _res(sb_raw, sb_side)
        if sb_sp or sb_side == "foe":
            return ParsedCaption(
                kind="substitute_hit",
                raw=s,
                side=sb_side,
                target=sb_sp,
                target_side=sb_side,
                extra={"rawTarget": sb_raw},
            )
    m_sub_off = re.match(r"^(.+?)的\s*替身消失了", s_clean)
    if m_sub_off:
        sb_side, sb_raw = _strip_side_prefix(m_sub_off.group(1))
        sb_sp = _res(sb_raw, sb_side)
        if sb_sp or sb_side == "foe":
            return ParsedCaption(
                kind="volatile",
                raw=s,
                side=sb_side,
                target=sb_sp,
                target_side=sb_side,
                action="end",
                extra={"volatile": "substitute", "rawTarget": sb_raw},
            )

    # Sandstorm residual damage ("沙暴袭击了 艾路雷朵！" / "沙暴袭击"? X")
    m_sand = re.match(r"^沙暴袭击[了\"”'’？?]+\s*(.+)$", s_clean)
    if m_sand:
        r_side, r_raw = _strip_side_prefix(m_sand.group(1))
        r_sp = _res(r_raw, r_side)
        if r_sp or r_side == "foe":
            return ParsedCaption(
                kind="residual_damage",
                raw=s,
                side=r_side,
                target=r_sp,
                target_side=r_side,
                extra={"source": "Sand", "rawTarget": r_raw},
            )

    # Leech Seed plant & residual drain ("将种子种植在了 X身上！" / "寄生植物夺取了 X的体力！")
    m_ls_on = re.match(r"^将种子种植在了\s*(.+?)身上$", s_clean)
    if m_ls_on:
        ls_side, ls_raw = _strip_side_prefix(m_ls_on.group(1))
        ls_sp = _res(ls_raw, ls_side)
        if ls_sp or ls_side == "foe":
            return ParsedCaption(
                kind="volatile",
                raw=s,
                side=ls_side,
                target=ls_sp,
                target_side=ls_side,
                action="start",
                extra={"volatile": "leech_seed", "rawTarget": ls_raw},
            )
    m_ls_tick = re.match(r"^寄生植物夺取了\s*(.+?)的体力$", s_clean)
    if m_ls_tick:
        ls_side, ls_raw = _strip_side_prefix(m_ls_tick.group(1))
        ls_sp = _res(ls_raw, ls_side)
        if ls_sp or ls_side == "foe":
            return ParsedCaption(
                kind="residual_damage",
                raw=s,
                side=ls_side,
                target=ls_sp,
                target_side=ls_side,
                extra={"source": "Leech Seed", "rawTarget": ls_raw},
            )

    # Salt Cure & Curse start / residual damage
    m_sc_on = re.match(r"^(.+?)\s*陷入了盐腌状态$", s_clean)
    if m_sc_on:
        sc_side, sc_raw = _strip_side_prefix(m_sc_on.group(1))
        sc_sp = _res(sc_raw, sc_side)
        if sc_sp or sc_side == "foe":
            return ParsedCaption(
                kind="volatile",
                raw=s,
                side=sc_side,
                target=sc_sp,
                target_side=sc_side,
                action="start",
                extra={"volatile": "salt_cure", "rawTarget": sc_raw},
            )
    m_curse_on = re.match(r"^(.+?)削减了自己的体力[，,\s]*对(.+?)施加了诅咒$", s_clean)
    if m_curse_on:
        cu_side, cu_raw = _strip_side_prefix(m_curse_on.group(2))
        cu_sp = _res(cu_raw, cu_side)
        if cu_sp or cu_side == "foe":
            return ParsedCaption(
                kind="volatile",
                raw=s,
                side=cu_side,
                target=cu_sp,
                target_side=cu_side,
                action="start",
                extra={"volatile": "curse", "rawTarget": cu_raw},
            )

    # Residual status/weather/binding/Salt Cure/Curse damage
    m_resd = re.match(r"^(.+?)\s*受到了(灼伤|毒|猛毒|沙暴|盐腌|诅咒|捆绑|束缚|漩涡|火焰旋涡|流沙地狱|寄生种子)的(?:伤害|袭击)$", s_clean)
    if m_resd:
        r_side, r_raw = _strip_side_prefix(m_resd.group(1))
        r_sp = _res(r_raw, r_side)
        src_map = {
            "灼伤": "Burned", "毒": "Poisoned", "猛毒": "Badly Poisoned",
            "沙暴": "Sand", "盐腌": "Salt Cure", "诅咒": "Curse", "寄生种子": "Leech Seed",
        }
        if r_sp or r_side == "foe":
            return ParsedCaption(
                kind="residual_damage",
                raw=s,
                side=r_side,
                target=r_sp,
                target_side=r_side,
                extra={"source": src_map.get(m_resd.group(2), m_resd.group(2)), "rawTarget": r_raw},
            )

    # Perish Song start & countdown ("听过终焉之歌的宝可梦将在3回合后陷入濒死！" / "X的灭亡计时变成2了！")
    if "听过终焉之歌" in s_clean:
        return ParsedCaption(kind="perish_song_start", raw=s)
    m_ps = re.match(r"^(.+?)的\s*灭亡计时变成\s*(\d)\s*了[1lI|]?$", s_clean)
    if m_ps:
        ps_side, ps_raw = _strip_side_prefix(m_ps.group(1))
        ps_sp = _res(ps_raw, ps_side)
        if ps_sp or ps_side == "foe":
            return ParsedCaption(
                kind="volatile",
                raw=s,
                side=ps_side,
                target=ps_sp,
                target_side=ps_side,
                action="start",
                extra={"volatile": "perish_song", "value": int(m_ps.group(2)), "rawTarget": ps_raw},
            )

    # Destiny Bond / Taunt / Confusion / Endure / Focus Energy / Trapped / Heal Block / Illusion / Belly Drum / OHKO / Ally Switch
    m_db_on = re.match(r"^(.+?)\s*想和对手同归于尽$", s_clean)
    if m_db_on:
        db_side, db_raw = _strip_side_prefix(m_db_on.group(1))
        db_sp = _res(db_raw, db_side)
        if db_sp or db_side == "foe":
            return ParsedCaption(kind="volatile", raw=s, side=db_side, target=db_sp, target_side=db_side, action="start", extra={"volatile": "destiny_bond", "rawTarget": db_raw})
    m_db_ko = re.match(r"^(.+?)\s*和对手同归于尽了$", s_clean)
    if m_db_ko:
        db_side, db_raw = _strip_side_prefix(m_db_ko.group(1))
        db_sp = _res(db_raw, db_side)
        if db_sp or db_side == "foe":
            return ParsedCaption(kind="destiny_bond_ko", raw=s, side=db_side, actor=db_sp, extra={"rawActor": db_raw})
    m_tnt_on = re.match(r"^(.+?)\s*中了挑[衅畔]?$", s_clean)
    if m_tnt_on:
        tn_side, tn_raw = _strip_side_prefix(m_tnt_on.group(1))
        tn_sp = _res(tn_raw, tn_side)
        if tn_sp or tn_side == "foe":
            return ParsedCaption(kind="volatile", raw=s, side=tn_side, target=tn_sp, target_side=tn_side, action="start", extra={"volatile": "taunt", "rawTarget": tn_raw})
    m_tnt_off = re.match(r"^(.+?)的\s*挑[衅畔]?效果解除了$", s_clean)
    if m_tnt_off:
        tn_side, tn_raw = _strip_side_prefix(m_tnt_off.group(1))
        tn_sp = _res(tn_raw, tn_side)
        if tn_sp or tn_side == "foe":
            return ParsedCaption(kind="volatile", raw=s, side=tn_side, target=tn_sp, target_side=tn_side, action="end", extra={"volatile": "taunt", "rawTarget": tn_raw})
    m_conf_on = re.match(r"^(.+?)\s*(?:因精疲力尽而)?混乱了$", s_clean)
    if m_conf_on:
        cf_side, cf_raw = _strip_side_prefix(m_conf_on.group(1))
        cf_sp = _res(cf_raw, cf_side)
        if cf_sp or cf_side == "foe":
            return ParsedCaption(kind="volatile", raw=s, side=cf_side, target=cf_sp, target_side=cf_side, action="start", extra={"volatile": "confusion", "rawTarget": cf_raw})
    m_conf_off = re.match(r"^(.+?)的\s*混乱解除了$", s_clean)
    if m_conf_off:
        cf_side, cf_raw = _strip_side_prefix(m_conf_off.group(1))
        cf_sp = _res(cf_raw, cf_side)
        if cf_sp or cf_side == "foe":
            return ParsedCaption(kind="volatile", raw=s, side=cf_side, target=cf_sp, target_side=cf_side, action="end", extra={"volatile": "confusion", "rawTarget": cf_raw})
    if re.search(r"正在混乱中$", s_clean):
        return ParsedCaption(kind="confusion_tick", raw=s)
    if re.search(r"莫名其妙地攻击了自己$", s_clean):
        return ParsedCaption(kind="confusion_self_hit", raw=s)
    m_end_on = re.match(r"^(.+?)\s*摆出了挺住攻击的架[势垫热]?$", s_clean)
    if m_end_on:
        en_side, en_raw = _strip_side_prefix(m_end_on.group(1))
        en_sp = _res(en_raw, en_side)
        if en_sp or en_side == "foe":
            return ParsedCaption(kind="volatile", raw=s, side=en_side, target=en_sp, target_side=en_side, action="start", extra={"volatile": "endure", "rawTarget": en_raw})
    m_end_hit = re.match(r"^(.+?)\s*挺住了攻击$", s_clean)
    if m_end_hit:
        en_side, en_raw = _strip_side_prefix(m_end_hit.group(1))
        en_sp = _res(en_raw, en_side)
        if en_sp or en_side == "foe":
            return ParsedCaption(kind="endured", raw=s, side=en_side, target=en_sp, target_side=en_side, extra={"rawTarget": en_raw})
    m_fe = re.match(r"^(.+?)\s*现在干劲十足$", s_clean)
    if m_fe:
        fe_side, fe_raw = _strip_side_prefix(m_fe.group(1))
        fe_sp = _res(fe_raw, fe_side)
        if fe_sp or fe_side == "foe":
            return ParsedCaption(kind="volatile", raw=s, side=fe_side, target=fe_sp, target_side=fe_side, action="start", extra={"volatile": "focus_energy", "rawTarget": fe_raw})
    m_trp = re.match(r"^(.+?)\s*已经无法逃走了$", s_clean)
    if m_trp:
        tr_side, tr_raw = _strip_side_prefix(m_trp.group(1))
        tr_sp = _res(tr_raw, tr_side)
        if tr_sp or tr_side == "foe":
            return ParsedCaption(kind="volatile", raw=s, side=tr_side, target=tr_sp, target_side=tr_side, action="start", extra={"volatile": "trapped", "rawTarget": tr_raw})
    m_hb_on = re.match(r"^(.+?)的\s*回复行为被封住了$", s_clean)
    if m_hb_on:
        hb_side, hb_raw = _strip_side_prefix(m_hb_on.group(1))
        hb_sp = _res(hb_raw, hb_side)
        if hb_sp or hb_side == "foe":
            return ParsedCaption(kind="volatile", raw=s, side=hb_side, target=hb_sp, target_side=hb_side, action="start", extra={"volatile": "heal_block", "rawTarget": hb_raw})
    m_hb_off = re.match(r"^(.+?)的\s*回复封锁的效果消失了$", s_clean)
    if m_hb_off:
        hb_side, hb_raw = _strip_side_prefix(m_hb_off.group(1))
        hb_sp = _res(hb_raw, hb_side)
        if hb_sp or hb_side == "foe":
            return ParsedCaption(kind="volatile", raw=s, side=hb_side, target=hb_sp, target_side=hb_side, action="end", extra={"volatile": "heal_block", "rawTarget": hb_raw})
    m_ill = re.match(r"^(.+?)的\s*幻觉解除了$", s_clean)
    if m_ill:
        il_side, il_raw = _strip_side_prefix(m_ill.group(1))
        il_sp = _res(il_raw, il_side)
        if il_sp or il_side == "foe":
            return ParsedCaption(kind="illusion_broke", raw=s, side=il_side, actor=il_sp, extra={"rawActor": il_raw})
    m_bd = re.match(r"^(.+?)削减了体力并释放了全部力量$", s_clean)
    if m_bd:
        bd_side, bd_raw = _strip_side_prefix(m_bd.group(1))
        bd_sp = _res(bd_raw, bd_side)
        if bd_sp or bd_side == "foe":
            return ParsedCaption(kind="belly_drum", raw=s, side=bd_side, actor=bd_sp, extra={"rawActor": bd_raw})
    if re.search(r"的\s*替身已经出现了$", s_clean):
        return ParsedCaption(kind="failed", raw=s)
    if s_clean == "一击必杀":
        return ParsedCaption(kind="ohko", raw=s)
    m_asw = re.match(r"^(.+?)和\s*(.+?)互换了场地$", s_clean)
    if m_asw:
        s1, r1 = _strip_side_prefix(m_asw.group(1))
        s2, r2 = _strip_side_prefix(m_asw.group(2))
        sp1, sp2 = _res(r1, s1), _res(r2, s2)
        sw_side = "foe" if ("对手" in m_asw.group(1) or "对手" in m_asw.group(2)) else "mine"
        return ParsedCaption(kind="slot_swap", raw=s, side=sw_side, actor=sp1, target=sp2, extra={"rawA": r1, "rawB": r2})

    if re.search(r"(?:效果|效男).{0,2}绝佳", s_clean) or re.search(r"效果(?:相当)?不好", s_clean):
        eff = "super" if "绝佳" in s_clean else "resist"
        m_t = re.match(r"^对(.+?)\s*(?:效果|效男)", s_clean)
        targets: list[str] = []
        tside: Literal["mine", "foe"] | None = None
        if m_t:
            for part in re.split(r"\s*和\s*", m_t.group(1).strip()):
                ps, pn = _strip_side_prefix(part)
                sp = _res(pn, ps)
                if sp:
                    tside = ps
                    targets.append(sp)
        return ParsedCaption(
            kind="effectiveness",
            raw=s,
            target=targets[0] if targets else None,
            targets=targets,
            target_side=tside,
            extra={"effectiveness": eff},
        )

    # 9. Item triggers, Knock Off, hazards, recoil & residual heals
    # Focus Sash: "对手的一家鼠 用气势披带撑住了！" / "对手的 用气势披带撑住了！"
    m = re.match(r"^(.+?)\s*用气势披带撑[住位]了$", s_clean)
    if m:
        side, raw_name = _strip_side_prefix(m.group(1))
        actor = _res(raw_name, side)
        if actor or side == "foe":
            return ParsedCaption(
                kind="item_trigger",
                raw=s,
                side=side,
                actor=actor,
                item="Focus Sash",
                action="consume",
                extra={"rawActor": raw_name},
            )

    # Magic Bounce reflection ("将彩粉蝶的 催眠粉反射了回去！")
    m_mb = re.match(r"^将(.+)的\s*([^的]+?)反射了回去$", s_clean)
    if m_mb:
        as_side, as_name = _strip_side_prefix(m_mb.group(1))
        a_sp = _res(as_name, as_side)
        mv_ref = dex.resolve_move(m_mb.group(2).strip(), actor=a_sp)
        return ParsedCaption(
            kind="magic_bounce",
            raw=s,
            side="foe" if as_side == "mine" else "mine",
            target=a_sp,
            target_side=as_side,
            move=mv_ref,
            extra={"rawTarget": as_name, "rawMove": m_mb.group(2).strip()},
        )

    # Mimikyu Disguise bust ("对手的谜拟丘的 画皮脱落了！")
    m_disg = re.match(r"^(.+?)的\s*画皮脱落了$", s_clean)
    if m_disg:
        d_side, d_name = _strip_side_prefix(m_disg.group(1))
        d_sp = _res(d_name, d_side)
        if d_sp or d_side == "foe":
            return ParsedCaption(kind="disguise_bust", raw=s, side=d_side, target=d_sp, target_side=d_side, ability="Disguise", extra={"rawTarget": d_name})

    # Unnerve banner ("我方因太紧张 而无法食用树果！" / "对手因太紧张 而无法食用树果！")
    m_unn = re.match(r"^(我方|对手)因太紧张\s*而无法食用树果$", s_clean)
    if m_unn:
        # Banner names the affected side; Unnerve belongs to the opposing side!
        owner_side: Literal["mine", "foe"] = "foe" if m_unn.group(1) == "我方" else "mine"
        return ParsedCaption(kind="unnerve_banner", raw=s, side=owner_side, ability="Unnerve")

    # Charge / stance moves (Electro Shot, Solar Beam/Blade, Fly, Dig, Dive, Meteor Beam, Skull Bash, Beak Blast, Charge)
    m_chg = re.match(r"^(.+?)\s*(?:吸收了电力|吸收了光|蓄积了日光|飞上了高空|钻入了地下|潜入了水中|缩入了壳中|发出了强烈的光芒|卷起了剧烈的风|开始给鸟嘴加热了|开始充电了)$", s_clean)
    if m_chg:
        c_side, c_name = _strip_side_prefix(m_chg.group(1))
        c_sp = _res(c_name, c_side)
        if c_sp or c_side == "foe":
            return ParsedCaption(kind="charge_move", raw=s, side=c_side, actor=c_sp, extra={"rawActor": c_name})

    # Follow Me / Rage Powder redirection ("彩粉蝶 变得万众瞩目了！")
    m_red = re.match(r"^(.+?)\s*变得万众瞩目了$", s_clean)
    if m_red:
        r_side, r_name = _strip_side_prefix(m_red.group(1))
        r_sp = _res(r_name, r_side)
        if r_sp or r_side == "foe":
            return ParsedCaption(kind="volatile", raw=s, side=r_side, actor=r_sp, action="start", extra={"volatile": "redirect", "rawActor": r_name})

    # Rest full-heal sleep ("对手的波士可多拉睡着了， 并且变得精力充沛！")
    m_rest = re.match(r"^(.+?)睡着了[，,\s]+并且变得精力充沛$", s_clean)
    if m_rest:
        rs_side, rs_name = _strip_side_prefix(m_rest.group(1))
        rs_sp = _res(rs_name, rs_side)
        if rs_sp or rs_side == "foe":
            return ParsedCaption(kind="rest_sleep", raw=s, side=rs_side, target=rs_sp, target_side=rs_side, status="Asleep", extra={"rawTarget": rs_name})

    # Full paralysis & Frozen block ("巨钳螳螂麻痹了， 很难使出招式！" / "因冻住了而无法行动！")
    m_par = re.match(r"^(.+?)麻痹了[，,\s]+很难使出招式$", s_clean) or re.match(r"^(.+?)\s*因身体麻痹而无法行动$", s_clean)
    if m_par:
        pr_side, pr_name = _strip_side_prefix(m_par.group(1))
        pr_sp = _res(pr_name, pr_side)
        if pr_sp or pr_side == "foe":
            return ParsedCaption(kind="status_block", raw=s, side=pr_side, actor=pr_sp, status="Paralyzed", extra={"rawActor": pr_name})
    m_frz = re.match(r"^(.+?)\s*因冻住了而无法行动$", s_clean)
    if m_frz:
        fr_side, fr_name = _strip_side_prefix(m_frz.group(1))
        fr_sp = _res(fr_name, fr_side)
        if fr_sp or fr_side == "foe":
            return ParsedCaption(kind="status_block", raw=s, side=fr_side, actor=fr_sp, status="Frozen", extra={"rawActor": fr_name})

    # Thaw ("对手的爱管侍的 冰冻融化了！")
    m_thaw = re.match(r"^(.+?)的\s*冰冻融化了$", s_clean)
    if m_thaw:
        th_side, th_name = _strip_side_prefix(m_thaw.group(1))
        th_sp = _res(th_name, th_side)
        if th_sp or th_side == "foe":
            return ParsedCaption(kind="status", raw=s, side=th_side, target=th_sp, target_side=th_side, status="Frozen", action="cure", extra={"rawTarget": th_name})

    # Red Card ("对手的波士可多拉猛地向 巨沼怪出示了红牌！")
    m_rc = re.match(r"^(.+?)猛地向\s*(.+?)出示了红牌$", s_clean)
    if m_rc:
        rc_side, rc_name = _strip_side_prefix(m_rc.group(1))
        rc_sp = _res(rc_name, rc_side)
        if rc_sp or rc_side == "foe":
            return ParsedCaption(kind="item_trigger", raw=s, side=rc_side, actor=rc_sp, item="Red Card", action="consume", extra={"rawActor": rc_name})

    # Type-resist Berry damage reduction ("草蚕果减轻了 对对手的化石翼龙造成的伤害！")
    m_rb = re.match(r"^(.+?果)减轻了\s*对(.+?)造成的伤害$", s_clean)
    if m_rb:
        berry_rb = dex.resolve_item(m_rb.group(1).strip())
        rb_side, rb_name = _strip_side_prefix(m_rb.group(2))
        rb_sp = _res(rb_name, rb_side)
        if berry_rb and (rb_sp or rb_side == "foe"):
            return ParsedCaption(kind="item_trigger", raw=s, side=rb_side, actor=rb_sp, item=berry_rb, action="consume", extra={"rawActor": rb_name})

    # Sleep / Wake / Yawn captions
    m_slp = re.match(r"^(.+?)\s*正在呼呼大睡$", s_clean)
    if m_slp:
        sl_side, sl_name = _strip_side_prefix(m_slp.group(1))
        sl_sp = _res(sl_name, sl_side)
        if sl_sp or sl_side == "foe":
            return ParsedCaption(kind="status_block", raw=s, side=sl_side, actor=sl_sp, status="Asleep", extra={"rawActor": sl_name})

    m_wake = re.match(r"^(.+?)\s*醒过来了$", s_clean)
    if m_wake:
        wk_side, wk_name = _strip_side_prefix(m_wake.group(1))
        wk_sp = _res(wk_name, wk_side)
        if wk_sp or wk_side == "foe":
            return ParsedCaption(kind="status", raw=s, side=wk_side, target=wk_sp, target_side=wk_side, status="Asleep", action="cure", extra={"rawTarget": wk_name})

    m_yawn = re.match(r"^让(.+?)\s*产生睡意了$", s_clean) or re.match(r"^(.+?)\s*已经犯困了$", s_clean)
    if m_yawn:
        yw_side, yw_name = _strip_side_prefix(m_yawn.group(1))
        yw_sp = _res(yw_name, yw_side)
        if yw_sp or yw_side == "foe":
            return ParsedCaption(kind="volatile", raw=s, side=yw_side, target=yw_sp, target_side=yw_side, action="start", extra={"volatile": "yawn", "rawTarget": yw_name})

    # White Herb ("对手的烈咬陆鲨用白色香草 复原了能力！")
    m_wh = re.match(r"^(.+?)用白色香草\s*复原了能力$", s_clean)
    if m_wh:
        wh_side, wh_name = _strip_side_prefix(m_wh.group(1))
        wh_sp = _res(wh_name, wh_side)
        if wh_sp or wh_side == "foe":
            return ParsedCaption(kind="item_trigger", raw=s, side=wh_side, actor=wh_sp, item="White Herb", action="consume", extra={"rawActor": wh_name, "clearNegativeBoosts": True})

    # Quick Claw ("X用了先制之爪后，行动变快了！")
    m_qc = re.match(r"^(.+?)用了先制之爪后[，,\s]*行动变快了$", s_clean)
    if m_qc:
        qc_side, qc_name = _strip_side_prefix(m_qc.group(1))
        qc_sp = _res(qc_name, qc_side)
        if qc_sp or qc_side == "foe":
            return ParsedCaption(kind="item_trigger", raw=s, side=qc_side, actor=qc_sp, item="Quick Claw", action="reveal", extra={"rawActor": qc_name, "firstItem": True})

    # Fling ("X 被 <item>袭击了！")
    m_flng = re.match(r"^(.+?)\s*被\s*(.+?)袭击了$", s_clean)
    if m_flng:
        fl_it = dex.resolve_item(m_flng.group(2).strip())
        if fl_it:
            fl_side, fl_name = _strip_side_prefix(m_flng.group(1))
            fl_sp = _res(fl_name, fl_side)
            if fl_sp or fl_side == "foe":
                return ParsedCaption(kind="fling_hit", raw=s, side=fl_side, target=fl_sp, target_side=fl_side, item=fl_it, extra={"rawTarget": fl_name})

    # Contact recoil / Spiky Shield / Rough Skin / Rocky Helmet hurt ("对手的魔幻假面喵受伤了！" / "X 受到了伤害！")
    m_hurt = re.match(r"^(.+?)(?:受伤了|\s*受到了伤害)$", s_clean)
    if m_hurt:
        h_side, h_name = _strip_side_prefix(m_hurt.group(1))
        h_sp = _res(h_name, h_side)
        if h_sp or h_side == "foe":
            return ParsedCaption(kind="contact_damage", raw=s, side=h_side, target=h_sp, target_side=h_side, extra={"rawTarget": h_name})

    # Knock Off: handles items containing `的` (e.g. "吃剩的东西") by stripping `对手的` first, then splitting on first `的`!
    m = re.match(r"^(.+?)拍落了\s*(.+)$", s_clean)
    if m:
        a_side, a_raw = _strip_side_prefix(m.group(1))
        t_side, t_tail = _strip_side_prefix(m.group(2))
        if "的" in t_tail:
            t_raw, item_raw = t_tail.split("的", 1)
            a_sp = _res(a_raw, a_side)
            t_sp = _res(t_raw.strip(), t_side)
            it_ko = dex.resolve_item(item_raw.strip())
            if it_ko and (t_sp or t_side == "foe"):
                return ParsedCaption(
                    kind="knock_off",
                    raw=s,
                    side=a_side,
                    actor=a_sp,
                    target=t_sp,
                    target_side=t_side,
                    item=it_ko,
                    action="knock_off",
                    extra={"rawActor": a_raw, "rawTarget": t_raw.strip()},
                )

    # Entry hazard damage: "尖锐的岩石扎进了 烈箭鹰的体内！" (tolerates OCR "若石")
    m = re.match(r"^尖锐的[岩若]石扎进了\s*(.+?)的体内$", s_clean)
    if m:
        t_side, t_raw = _strip_side_prefix(m.group(1))
        t_sp = _res(t_raw, t_side)
        if t_sp or t_side == "foe":
            return ParsedCaption(
                kind="hazard_damage",
                raw=s,
                side=t_side,
                target=t_sp,
                target_side=t_side,
                extra={"hazard": "Stealth Rock", "rawTarget": t_raw},
            )
    m_web_hit = re.match(r"^(.+?)\s*被黏黏网粘住了$", s_clean)
    if m_web_hit:
        w_side, w_raw = _strip_side_prefix(m_web_hit.group(1))
        w_sp = _res(w_raw, w_side)
        if w_sp or w_side == "foe":
            return ParsedCaption(kind="hazard_trigger", raw=s, side=w_side, target=w_sp, target_side=w_side, extra={"hazard": "Sticky Web", "rawTarget": w_raw})

    # Move recoil & crash recoil ("对手的轰擂金刚猩 受到了反作用力造成的伤害！", "因势头过猛 而撞到了地面", or scrolled 2nd-line recoil)
    m = re.match(r"^(.+?)\s*受到了反作用力造成的伤害$", s_clean) or re.match(r"^(.+?)因势头过猛\s*而撞到了地面$", s_clean)
    if m:
        side, raw_name = _strip_side_prefix(m.group(1))
        actor = _res(raw_name, side)
        if actor or side == "foe":
            return ParsedCaption(kind="recoil_damage", raw=s, side=side, actor=actor, extra={"rawActor": raw_name})
    if s_clean == "受到了反作用力造成的伤害":
        return ParsedCaption(kind="recoil_damage", raw=s)

    # Life Orb recoil: "炽焰咆哮虎的生命 被少量削减了！"
    m = re.match(r"^(.+?)的生命\s*被少量削减了$", s_clean)
    if m:
        side, raw_name = _strip_side_prefix(m.group(1))
        actor = _res(raw_name, side)
        if actor or side == "foe":
            return ParsedCaption(kind="life_orb_recoil", raw=s, side=side, actor=actor, item="Life Orb", extra={"rawActor": raw_name})

    # Leftovers: "X用吃剩的东西恢复了一点体力"
    m = re.match(r"^(.+?)\s*(?:用|通过)吃剩的东西恢复了", s_clean)
    if m:
        side, raw_name = _strip_side_prefix(m.group(1))
        actor = _res(raw_name, side)
        if actor or side == "foe":
            return ParsedCaption(kind="residual_heal", raw=s, side=side, actor=actor, item="Leftovers", extra={"rawActor": raw_name})

    # Wish heal: "对手的的 祈愿实现了！"
    m = re.match(r"^(.+?)的\s*祈愿实现了$", s_clean)
    if m:
        side, raw_name = _strip_side_prefix(m.group(1))
        actor = _res(raw_name, side)
        if actor or side == "foe":
            return ParsedCaption(kind="residual_heal", raw=s, side=side, actor=actor, extra={"rawActor": raw_name, "sourceKind": "move", "sourceName": "Wish"})

    # Generic residual / Grassy Terrain heal: "暴鲤龙的 体力回复了！" / "对手的轰擂金刚猩的 体力回复了！"
    m = re.match(r"^(.+?)的\s*体力回复了$", s_clean)
    if m:
        side, raw_name = _strip_side_prefix(m.group(1))
        actor = _res(raw_name, side)
        if actor or side == "foe":
            return ParsedCaption(kind="residual_heal", raw=s, side=side, actor=actor, extra={"rawActor": raw_name})

    # Sitrus / Pinch / Chesto / Lum Berry consumption (including "暴鲤龙用零余果 让自己醒过来了！")
    m = re.match(r"^(.+?)(?:的|吃下了|用)(.+?果)\s*(?:恢复了|治愈了|发挥了|让自己醒过来了|治好了)", s_clean)
    if m:
        side, raw_name = _strip_side_prefix(m.group(1))
        actor = _res(raw_name, side)
        berry = dex.resolve_item(m.group(2))
        if berry and (actor or side == "foe"):
            cures_sleep = "醒过来了" in s_clean
            return ParsedCaption(
                kind="item_trigger",
                raw=s,
                side=side,
                actor=actor,
                item=berry,
                action="consume",
                status="Asleep" if cures_sleep else None,
                extra={"rawActor": raw_name},
            )

    # 10. Trace & Entry Ability flavor banners
    # Trace: "复制了奇麒麟的 尾甲！" / "复制了对手的烈咬陆鲨的 粗糙皮肤！"
    m = re.search(r"复制了(.+)的\s*([^的]+)$", s_clean)
    if m:
        tside, tname = _strip_side_prefix(m.group(1))
        tgt = _res(tname, tside)
        copied_ab = dex.resolve_ability(m.group(2))
        tracer_side: Literal["mine", "foe"] = "foe" if tside == "mine" else "mine"
        return ParsedCaption(
            kind="ability_trace",
            raw=s,
            side=tracer_side,
            target=tgt,
            target_side=tside,
            ability="Trace",
            extra={"copiedAbility": copied_ab, "rawCopied": m.group(2)},
        )
    # Mold Breaker / Supreme Overlord / Pressure / Fairy Aura / Zero to Hero / Cloud Nine flavor banners
    for suffix_pat, ab_name in (
        (r"^(.+?)\s*打破了常规$", "Mold Breaker"),
        (r"^(.+?)从\s*被打倒的同伴身上得到力量了$", "Supreme Overlord"),
        (r"^(.+?)\s*施加了压力$", "Pressure"),
        (r"^从(.+?)的身上\s*感到了一种压迫感$", "Pressure"),
        (r"^(.+?)\s*正在释放妖精气场$", "Fairy Aura"),
        (r"^(.+?)\s*变身后归来了$", "Zero to Hero"),
    ):
        m_ab = re.match(suffix_pat, s_clean)
        if m_ab:
            side, raw_name = _strip_side_prefix(m_ab.group(1))
            actor = _res(raw_name, side)
            if actor or side == "foe":
                return ParsedCaption(
                    kind="ability_caption",
                    raw=s,
                    side=side,
                    actor=actor,
                    ability=ab_name,
                    extra={"rawActor": raw_name},
                )
    if re.search(r"正受到花幕的保护$", s_clean):
        return ParsedCaption(kind="ability_protect", raw=s, ability="Flower Veil")
    if re.search(r"正受到精神场地的保护$", s_clean):
        return ParsedCaption(kind="protected", raw=s)
    if "互换了各自的特性" in s_clean:
        return ParsedCaption(kind="skill_swap", raw=s)
    if "天气的影响消失了" in s_clean:
        return ParsedCaption(kind="weather_suppress", raw=s)

    # 11. Weather & Terrain
    for kw, wname in _WEATHER_START:
        if kw in s_clean:
            return ParsedCaption(kind="weather", raw=s, weather=wname, action="set")
    for kw, wname in _WEATHER_END:
        if kw in s_clean:
            return ParsedCaption(kind="weather", raw=s, weather=wname, action="end")
    for kw, tname in _TERRAIN_START:
        if kw in s_clean:
            return ParsedCaption(kind="terrain", raw=s, terrain=tname, action="set")
    for kw, tname in _TERRAIN_END:
        if kw in s_clean:
            return ParsedCaption(kind="terrain", raw=s, terrain=tname, action="end")

    # 12. Side / Field conditions (Aurora Veil, Reflect, Light Screen, Tailwind, Trick Room, Hazards)
    if "大扫除完毕" in s_clean:
        return ParsedCaption(kind="tidy_up", raw=s)
    if re.search(r"尖锐?的?[岩若]石", s_clean):
        side = "foe" if "对手" in s_clean else "mine"
        if "消失" in s_clean:
            return ParsedCaption(kind="side_condition", raw=s, side=side, side_condition="stealth_rock", action="end")
        if any(w in s_clean for w in ("浮现", "漂浮", "散布", "子现")):
            return ParsedCaption(kind="side_condition", raw=s, side=side, side_condition="stealth_rock", action="start")
    if "撒菱" in s_clean:
        side = "foe" if "对手" in s_clean else "mine"
        if "消失" in s_clean:
            return ParsedCaption(kind="side_condition", raw=s, side=side, side_condition="spikes", action="end")
        if any(w in s_clean for w in ("撒", "散布", "散落")):
            return ParsedCaption(kind="side_condition", raw=s, side=side, side_condition="spikes", action="start")
    if "毒菱" in s_clean:
        side = "foe" if "对手" in s_clean else "mine"
        if "消失" in s_clean:
            return ParsedCaption(kind="side_condition", raw=s, side=side, side_condition="toxic_spikes", action="end")
        if any(w in s_clean for w in ("撒", "散布", "散落")):
            return ParsedCaption(kind="side_condition", raw=s, side=side, side_condition="toxic_spikes", action="start")
    if "黏黏网" in s_clean:
        side = "foe" if "对手" in s_clean else "mine"
        if "消失" in s_clean:
            return ParsedCaption(kind="side_condition", raw=s, side=side, side_condition="sticky_web", action="end")
        if any(w in s_clean for w in ("撒", "铺", "散布", "延伸")):
            return ParsedCaption(kind="side_condition", raw=s, side=side, side_condition="sticky_web", action="start")
    if "极光幕" in s_clean:
        if "消失" in s_clean or "结束" in s_clean:
            side = "foe" if "对手" in s_clean else "mine"
            return ParsedCaption(kind="side_condition", raw=s, side=side, side_condition="aurora_veil", action="end")
        if "抗性提高" in s_clean or "物理和特殊" in s_clean:
            side = "foe" if "对手" in s_clean else "mine"
            return ParsedCaption(kind="side_condition", raw=s, side=side, side_condition="aurora_veil", action="start")
    if "反射壁" in s_clean:
        side = "foe" if "对手" in s_clean else "mine"
        act = "end" if ("消失" in s_clean or "结束" in s_clean) else "start"
        return ParsedCaption(kind="side_condition", raw=s, side=side, side_condition="reflect", action=act)
    if "光墙" in s_clean:
        side = "foe" if "对手" in s_clean else "mine"
        act = "end" if ("消失" in s_clean or "结束" in s_clean) else "start"
        return ParsedCaption(kind="side_condition", raw=s, side=side, side_condition="light_screen", action=act)
    if "顺风" in s_clean:
        side = "foe" if "对手" in s_clean else "mine"
        act = "end" if ("停了" in s_clean or "消失" in s_clean) else "start"
        return ParsedCaption(kind="side_condition", raw=s, side=side, side_condition="tailwind", action=act)
    if "神秘之幕" in s_clean:
        side = "foe" if "对手" in s_clean else "mine"
        act = "end" if ("消失" in s_clean or "结束" in s_clean) else "start"
        return ParsedCaption(kind="side_condition", raw=s, side=side, side_condition="safeguard", action=act)
    if "扭曲了时空" in s_clean:
        return ParsedCaption(kind="field_condition", raw=s, field_condition="trick_room", action="start")
    if "扭曲的时空恢复" in s_clean or "扭曲的时空复原" in s_clean:
        return ParsedCaption(kind="field_condition", raw=s, field_condition="trick_room", action="end")

    # 13. Stat stage changes (handles multi-stat, multi-target, OCR `？` for `了`, 2-line split, AND nicknamed foes!)
    if re.search(r"(?:提高|降低|提升|下降)[了？?]", s_clean):
        sign = 1 if re.search(r"(?:提高|提升)[了？?]", s_clean) else -1
        mag = 3 if ("极大幅" in s_clean or "巨幅" in s_clean) else (2 if ("大幅" in s_clean or "猛烈" in s_clean) else 1)
        boosts: dict[str, int] = {}
        for zh_stat, key in _STAT_TOKENS:
            if zh_stat in s_clean:
                boosts[key] = sign * mag
        if boosts:
            first_stat_pos = min(s_clean.index(zh_stat) for zh_stat, _ in _STAT_TOKENS if zh_stat in s_clean)
            subj = s_clean[:first_stat_pos].rstrip("的 ")
            if not subj:
                # 2nd line of a split multi-stat boost (e.g. "攻击、特攻、速度 大幅提高了")
                return ParsedCaption(kind="partial_boost_body", raw=s, boosts=boosts)
            targets: list[str] = []
            raw_targets: list[str] = []
            tside: Literal["mine", "foe"] | None = None
            for part in re.split(r"\s*和\s*", subj):
                part = part.rstrip("的 ").strip()
                if not part:
                    continue
                ps, pn = _strip_side_prefix(part)
                sp = _res(pn, ps)
                if sp:
                    tside = ps
                    if sp not in targets:
                        targets.append(sp)
                elif ps == "foe":
                    tside = "foe"
                    raw_targets.append(pn)
            if targets or (tside == "foe" and raw_targets):
                return ParsedCaption(
                    kind="boost",
                    raw=s,
                    side=tside,
                    target=targets[0] if targets else None,
                    targets=targets,
                    target_side=tside,
                    boosts=boosts,
                    extra={"rawTargets": raw_targets},
                )

    # 14. Status inflictions
    for kw, st_name in _STATUS_INFLICT:
        if s_clean.endswith(kw):
            subj = s_clean[: -len(kw)].strip()
            ps, pn = _strip_side_prefix(subj)
            sp = _res(pn, ps)
            if sp or ps == "foe":
                return ParsedCaption(
                    kind="status",
                    raw=s,
                    side=ps,
                    target=sp,
                    target_side=ps,
                    status=st_name,
                    action="inflict",
                    extra={"rawTarget": pn},
                )

    # 15. Truncated mark-prefixed opponent send-out fragment (e.g. "子饿扁了的风速狗！" when "派出了" scrolled off)
    if "的" in s_clean and len(s_clean) <= 14 and not s_clean.endswith("的"):
        tail_sp = _res(s_clean.rsplit("的", 1)[-1].strip(), "foe")
        if tail_sp:
            return ParsedCaption(kind="mark_sendout_fragment", raw=s, side="foe", actor=tail_sp)

    # 16. Partial 2-line / 3-line scrolling subject header
    # E.g. "对手的一家鼠和 对手的沙奈朵的" OR "水箭龟的 攻击、特攻、速度" before "攻击、特攻、速度 大幅提高了"
    if s_clean.endswith("的") and len(s_clean) >= 3:
        subj = s_clean.rstrip("的 ").strip()
        targets_p: list[str] = []
        tside_p: Literal["mine", "foe"] | None = None
        for part in re.split(r"\s*和\s*", subj):
            part = part.rstrip("的 ").strip()
            if not part:
                continue
            ps, pn = _strip_side_prefix(part)
            sp = _res(pn, ps)
            if sp:
                tside_p = ps
                if sp not in targets_p:
                    targets_p.append(sp)
        if targets_p:
            return ParsedCaption(
                kind="partial_boost_subject",
                raw=s,
                side=tside_p,
                target=targets_p[0],
                targets=targets_p,
                target_side=tside_p,
            )
    if any(zh_stat in s_clean for zh_stat, _ in _STAT_TOKENS):
        first_stat_pos = min(s_clean.index(zh_stat) for zh_stat, _ in _STAT_TOKENS if zh_stat in s_clean)
        subj_ms = s_clean[:first_stat_pos].rstrip("的 ")
        tail_ms = s_clean[first_stat_pos:].strip()
        # Check tail consists strictly of stat words & separators ("攻击、特攻、速度")
        rem_tail = tail_ms
        for zh_stat, _ in _STAT_TOKENS:
            rem_tail = rem_tail.replace(zh_stat, "")
        if subj_ms and not re.sub(r"[、，,\s和与]+", "", rem_tail):
            ps, pn = _strip_side_prefix(subj_ms)
            sp = _res(pn, ps)
            if sp or ps == "foe":
                return ParsedCaption(
                    kind="partial_boost_subject",
                    raw=s,
                    side=ps,
                    target=sp,
                    targets=[sp] if sp else [],
                    target_side=ps,
                    extra={"rawTargets": [pn]} if not sp and pn else {},
                )

    return None
