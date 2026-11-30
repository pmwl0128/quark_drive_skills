"""Resolution-independent official 16:9 Pokémon Champions main-perspective UI coordinates.

All boxes are expressed in `[0.0, 1.0]` normalized coordinates relative to the full 16:9 game
viewport, verified against 1280x720 / 1920x1080 official gameplay recordings (both Singles and
Doubles). Because action-phase pop-out HP cards align pixel-for-pixel with command-phase HUD
cards, the same slot geometry serves both phases cleanly.
"""
from __future__ import annotations

from dataclasses import dataclass

from .types import FormatId, NormalizedRect


@dataclass(frozen=True)
class SlotCardLayout:
    card: NormalizedRect
    icon: NormalizedRect
    name: NormalizedRect
    hp_bar: NormalizedRect
    hp_text: NormalizedRect
    status_badge: NormalizedRect


# Bottom-left player HUD slots (`mine_a` is used in Singles and left slot of Doubles; `mine_b` is right slot of Doubles)
MINE_SLOTS: dict[str, SlotCardLayout] = {
    "mine_a": SlotCardLayout(
        card=NormalizedRect(0.015, 0.845, 0.232, 0.978),
        icon=NormalizedRect(0.0125, 0.8444, 0.0953, 0.9833),
        name=NormalizedRect(0.072, 0.860, 0.198, 0.912),
        hp_bar=NormalizedRect(0.082, 0.918, 0.205, 0.935),
        hp_text=NormalizedRect(0.088, 0.928, 0.214, 0.976),
        status_badge=NormalizedRect(0.056, 0.831, 0.092, 0.897),
    ),
    "mine_b": SlotCardLayout(
        card=NormalizedRect(0.226, 0.845, 0.443, 0.978),
        icon=NormalizedRect(0.2188, 0.8444, 0.3094, 0.9833),
        name=NormalizedRect(0.283, 0.860, 0.409, 0.912),
        hp_bar=NormalizedRect(0.292, 0.918, 0.415, 0.935),
        hp_text=NormalizedRect(0.298, 0.928, 0.424, 0.976),
        status_badge=NormalizedRect(0.267, 0.831, 0.303, 0.897),
    ),
}

# Top-right opponent HUD slots:
#   - Doubles: `foe_a` is the left card, `foe_b` is the right card.
#   - Singles: `foe_a` occupies the rightmost card (identical to Doubles `foe_b`).
_FOE_LEFT_CARD = SlotCardLayout(
    card=NormalizedRect(0.560, 0.030, 0.778, 0.160),
    icon=NormalizedRect(0.5578, 0.0250, 0.6406, 0.1639),
    name=NormalizedRect(0.622, 0.043, 0.744, 0.095),
    hp_bar=NormalizedRect(0.628, 0.104, 0.752, 0.125),
    hp_text=NormalizedRect(0.684, 0.118, 0.764, 0.160),
    status_badge=NormalizedRect(0.599, 0.011, 0.635, 0.077),
)
_FOE_RIGHT_CARD = SlotCardLayout(
    card=NormalizedRect(0.770, 0.030, 0.988, 0.160),
    icon=NormalizedRect(0.7656, 0.0250, 0.8484, 0.1639),
    name=NormalizedRect(0.832, 0.043, 0.954, 0.095),
    hp_bar=NormalizedRect(0.838, 0.104, 0.962, 0.125),
    hp_text=NormalizedRect(0.894, 0.118, 0.974, 0.160),
    status_badge=NormalizedRect(0.806, 0.014, 0.842, 0.080),
)


def foe_slots_for(fmt: FormatId) -> dict[str, SlotCardLayout]:
    if fmt == "single":
        return {"foe_a": _FOE_RIGHT_CARD}
    return {"foe_a": _FOE_LEFT_CARD, "foe_b": _FOE_RIGHT_CARD}


def mine_slots_for(fmt: FormatId) -> dict[str, SlotCardLayout]:
    if fmt == "single":
        return {"mine_a": MINE_SLOTS["mine_a"]}
    return {"mine_a": MINE_SLOTS["mine_a"], "mine_b": MINE_SLOTS["mine_b"]}


def all_slots_for(fmt: FormatId) -> dict[str, SlotCardLayout]:
    return {**mine_slots_for(fmt), **foe_slots_for(fmt)}


# Scene / text ROIs
PREVIEW_HEADER = NormalizedRect(0.38, 0.010, 0.62, 0.075)
PREVIEW_PROMPT = NormalizedRect(0.35, 0.200, 0.56, 0.310)
PREVIEW_MINE_TRAINER = NormalizedRect(0.095, 0.090, 0.260, 0.134)
PREVIEW_MINE_LIST = NormalizedRect(0.035, 0.135, 0.320, 0.855)
PREVIEW_FOE_LIST = NormalizedRect(0.805, 0.135, 0.975, 0.855)

# 6 individual mine cards and 6 foe cards on the team preview screen
PREVIEW_MINE_CARDS: tuple[NormalizedRect, ...] = tuple(
    NormalizedRect(0.042, 0.142 + i * 0.118, 0.315, 0.252 + i * 0.118)
    for i in range(6)
)
PREVIEW_FOE_CARDS: tuple[NormalizedRect, ...] = tuple(
    NormalizedRect(0.812, 0.142 + i * 0.118, 0.968, 0.252 + i * 0.118)
    for i in range(6)
)

# Command-phase move menu & top field banner
COMMAND_RIGHT_MENU = NormalizedRect(0.710, 0.495, 0.990, 0.970)
COMMAND_HEADER = NormalizedRect(0.810, 0.275, 0.975, 0.340)
TOP_FIELD_BANNER = NormalizedRect(0.150, 0.035, 0.460, 0.100)
# Tight left label & right `X/Y` turn-counter splits inside TOP_FIELD_BANNER (excludes middle blank/LEDs)
TOP_FIELD_LABEL = NormalizedRect(0.167, 0.055, 0.305, 0.094)
TOP_FIELD_COUNTER = NormalizedRect(0.392, 0.055, 0.435, 0.094)

# HUD alive/fainted Pokéball indicator slots (6 fixed positions per side; Singles uses first 3, Doubles first 4)
POKEBALL_MINE_SLOTS: tuple[NormalizedRect, ...] = tuple(
    NormalizedRect((63 + i * 19) / 1280.0, 585 / 720.0, (83 + i * 19) / 1280.0, 605 / 720.0)
    for i in range(6)
)
POKEBALL_FOE_SLOTS: tuple[NormalizedRect, ...] = tuple(
    NormalizedRect((1108 + i * 19) / 1280.0, 117 / 720.0, (1128 + i * 19) / 1280.0, 137 / 720.0)
    for i in range(6)
)

# Active mine-card top lime border strips (completely excludes HP bar for clean 100% active-slot detection)
MINE_ACTIVE_BORDER_TOP: dict[str, NormalizedRect] = {
    "mine_a": NormalizedRect(0.050, 0.842, 0.220, 0.861),
    "mine_b": NormalizedRect(0.262, 0.842, 0.432, 0.861),
}

# Command-phase 4-move submenu PP digit boxes `(cur_pp_rect, max_pp_rect)` in 16:9 normalized coords
MOVE_PP_ROWS: tuple[tuple[NormalizedRect, NormalizedRect], ...] = tuple(
    (
        NormalizedRect(1180 / 1280.0, (y0 - 2) / 720.0, 1252 / 1280.0, (y0 + 34) / 720.0),
        NormalizedRect(1200 / 1280.0, (y0 + 24) / 720.0, 1265 / 1280.0, (y0 + 54) / 720.0),
    )
    for y0 in (372, 458, 544, 629)
)

# Battle message text band (x0=0.157 trims the bottom-left ticking battle clock while keeping all text starting at 0.161)
BATTLE_MESSAGE_BOX = NormalizedRect(0.157, 0.715, 0.630, 0.862)

# Ability / item notification popups (left = mine side, right = foe side; excludes outer sprite icons)
# Official UI uses two stacked ribbon slots (upper slot often used for held items / berries, lower for abilities).
POPUP_LEFT_TOP = NormalizedRect(0.072, 0.350, 0.300, 0.468)
POPUP_LEFT_BOT = NormalizedRect(0.072, 0.480, 0.300, 0.605)
POPUP_RIGHT_TOP = NormalizedRect(0.700, 0.350, 0.924, 0.468)
POPUP_RIGHT_BOT = NormalizedRect(0.700, 0.480, 0.924, 0.605)
POPUP_LEFT_SLOTS: tuple[NormalizedRect, ...] = (POPUP_LEFT_TOP, POPUP_LEFT_BOT)
POPUP_RIGHT_SLOTS: tuple[NormalizedRect, ...] = (POPUP_RIGHT_TOP, POPUP_RIGHT_BOT)
POPUP_LEFT = POPUP_LEFT_BOT
POPUP_RIGHT = POPUP_RIGHT_BOT

# Outer sprite icon boxes beside each popup ribbon (Pokemon Menu Sprite for abilities / Bag Sprite for items)
POPUP_ICON_BOXES: dict[str, NormalizedRect] = {
    "mine_top": NormalizedRect(14 / 1280.0, 244 / 720.0, 114 / 1280.0, 344 / 720.0),
    "mine_bot": NormalizedRect(14 / 1280.0, 338 / 720.0, 118 / 1280.0, 444 / 720.0),
    "foe_top": NormalizedRect(1166 / 1280.0, 244 / 720.0, 1266 / 1280.0, 344 / 720.0),
    "foe_bot": NormalizedRect(1162 / 1280.0, 338 / 720.0, 1266 / 1280.0, 444 / 720.0),
}

# Victory / defeat result banner region
BATTLE_END_BANNER = NormalizedRect(0.280, 0.120, 0.720, 0.880)
