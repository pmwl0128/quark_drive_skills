"""Core data structures for the reusable official 16:9 battle video ingestion pipeline.

Strict boundary:
  - Input is ALWAYS a clean standard 16:9 official Pokémon Champions gameplay video plus a
    user-supplied `mineTeam` (standard `TeamMemberDoc[]`).
  - Output is a portable `quark_drive_replay_snapshot.v1` document (plus structured frame
    diagnostics) consumable directly by `/api/replay/v1` (`ReplaySession.from_snapshot`,
    `/sessions/import`, or turn-by-turn `/sessions` -> `/turn` -> `/end`).
  - Streamer overlays/cropping and one-off team-summary OCR live outside this package.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

FormatId = Literal["single", "double"]
SceneKind = Literal["unknown", "team_preview", "command_phase", "action_phase", "battle_overlay", "battle_end"]
HpBarColor = Literal["green", "yellow", "red"]


@dataclass(frozen=True)
class NormalizedRect:
    """Resolution-independent ROI box in `[0.0, 1.0]` coordinates over a 16:9 game frame."""

    x0: float
    y0: float
    x1: float
    y1: float

    def slice_frame(self, frame: Any) -> Any:
        h, w = frame.shape[:2]
        ix0 = max(0, min(w - 1, int(round(self.x0 * w))))
        iy0 = max(0, min(h - 1, int(round(self.y0 * h))))
        ix1 = max(ix0 + 1, min(w, int(round(self.x1 * w))))
        iy1 = max(iy0 + 1, min(h, int(round(self.y1 * h))))
        return frame[iy0:iy1, ix0:ix1]


@dataclass
class HudSlotReading:
    slot: str  # mine_a | mine_b | foe_a | foe_b
    side: Literal["mine", "foe"]
    present: bool
    raw_name: str = ""
    canonical_species: str | None = None
    # Visual form detected directly from HUD menu sprite (e.g. "Mega Gardevoir", "Aegislash-Blade")
    sprite_form: str | None = None
    sprite_score: float = 0.0
    # Exact HP (mine)
    hp_current: int | None = None
    hp_max: int | None = None
    # Percent HP + bar color (foe)
    hp_percent: int | None = None
    hp_color: HpBarColor | None = None
    status: str | None = None
    confidence: float = 0.0

    def to_hp_dict(self) -> dict[str, Any] | None:
        if not self.present:
            return None
        if self.side == "mine":
            if self.hp_current is not None and self.hp_max is not None and self.hp_max > 0:
                return {"kind": "exact", "current": self.hp_current, "max": self.hp_max}
            return None
        if self.hp_percent is not None or self.hp_color is not None:
            out: dict[str, Any] = {"kind": "percent", "percent": self.hp_percent}
            if self.hp_color is not None and self.hp_percent != 0:
                out["color"] = self.hp_color
            return out
        return None


@dataclass
class HudSnapshot:
    timestamp: float
    scene: SceneKind
    slots: dict[str, HudSlotReading] = field(default_factory=dict)
    top_banner: str = ""
    top_banner_turns: tuple[int, int] | None = None
    top_banners: list[tuple[str, tuple[int, int] | None]] = field(default_factory=list)
    mine_balls_alive: int | None = None
    foe_balls_alive: int | None = None
    move_pp_slot: str | None = None
    move_pp: list[tuple[int, int] | None] = field(default_factory=list)
    move_pp_by_slot: dict[str, list[tuple[int, int] | None]] = field(default_factory=dict)


@dataclass
class PreviewInfo:
    format: FormatId
    timestamp: float
    mine_nicknames: dict[str, str] = field(default_factory=dict)  # raw_label -> canonical species
    mine_slot_species: list[str] = field(default_factory=list)
    foe_preview: list[str] = field(default_factory=list)
    foe_preview_source: str = "unrecognized"
    mine_trainer_name: str = ""
    warnings: list[str] = field(default_factory=list)


@dataclass
class ObservedAtom:
    """Single timestamped battle observation extracted from OCR or HUD transitions."""

    timestamp: float
    kind: str  # message | popup | hud_hp | cmd_enter | battle_end
    text: str = ""
    side_hint: Literal["mine", "foe"] | None = None
    slot: str | None = None
    hp_before: dict[str, Any] | None = None
    hp_after: dict[str, Any] | None = None
    hud_snapshot: HudSnapshot | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class IngestDiagnostics:
    video_path: str
    duration_sec: float
    format: FormatId
    frames_decoded: int = 0
    ocr_calls: int = 0
    elapsed_sec: float = 0.0
    preview: dict[str, Any] = field(default_factory=dict)
    unparsed_messages: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    turn_timestamps: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "videoPath": self.video_path,
            "durationSec": round(self.duration_sec, 2),
            "format": self.format,
            "framesDecoded": self.frames_decoded,
            "ocrCalls": self.ocr_calls,
            "elapsedSec": round(self.elapsed_sec, 2),
            "preview": self.preview,
            "unparsedMessages": self.unparsed_messages,
            "warnings": self.warnings,
            "turnTimestamps": self.turn_timestamps,
        }


@dataclass
class IngestResult:
    snapshot: dict[str, Any]  # quark_drive_replay_snapshot.v1
    winner: Literal["mine", "foe", "tie", "unknown"]
    diagnostics: IngestDiagnostics
