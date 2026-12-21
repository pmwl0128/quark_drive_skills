"""Unified CLI flag resolution and new/legacy dispatch rules.

Supported flag conventions:
  - New six-group entries accept ``--format single|double`` (battle format) and ``--output json|md``
    (only declaring outputs actually supported by that entry).
  - Legacy team commands retain ``--game-format single|double`` and ``--format md|json``.
  - Shared top-level names (e.g. ``parse``) dispatch explicitly by value domain and fail closed
    (exit code 2) on mutually exclusive or ambiguous combinations.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from .errors import EXIT_USAGE, QuarkError

BATTLE_FORMATS: tuple[str, ...] = ("single", "double")
OUTPUT_FORMATS: tuple[str, ...] = ("json", "md")


class FlagError(QuarkError):
    """Invalid, unsupported, or mutually exclusive CLI flag combination (exit code 2)."""

    def __init__(self, code: str, message: str, *, details: dict | None = None) -> None:
        super().__init__(code, message, exit_code=EXIT_USAGE, details=details)


@dataclass(frozen=True)
class ResolvedFlags:
    battle_format: str | None
    output_format: str
    mode: str  # "new" | "legacy"


def resolve_new_entry_flags(
    *,
    raw_format: str | None = None,
    raw_output: str | None = None,
    raw_game_format: str | None = None,
    supported_outputs: Sequence[str] = ("json",),
    default_output: str = "json",
    require_battle_format: bool = False,
) -> ResolvedFlags:
    """Resolve flags for a new six-group entry (`--format single|double`, `--output json|md`)."""
    supported = tuple(supported_outputs)
    if raw_game_format is not None:
        raise FlagError(
            "mutually_exclusive_flags",
            "new operation-group entries use --format single|double, not legacy --game-format",
            details={"flag": "--game-format"},
        )
    battle_format: str | None = None
    if raw_format is not None:
        val = str(raw_format).strip().lower()
        if val in OUTPUT_FORMATS:
            raise FlagError(
                "invalid_battle_format",
                f"--format expects battle format single|double (received output format {raw_format!r}; use --output)",
                details={"value": raw_format},
            )
        if val not in BATTLE_FORMATS:
            raise FlagError(
                "invalid_battle_format",
                f"invalid --format {raw_format!r}: expected 'single' or 'double'",
                details={"value": raw_format},
            )
        battle_format = val
    elif require_battle_format:
        raise FlagError("missing_battle_format", "--format single|double is required for this command")

    out_fmt = default_output if raw_output is None else str(raw_output).strip().lower()
    if out_fmt not in OUTPUT_FORMATS:
        raise FlagError(
            "invalid_output_format",
            f"invalid --output {raw_output!r}: expected one of {supported}",
            details={"value": raw_output, "supported": list(supported)},
        )
    if out_fmt not in supported:
        raise FlagError(
            "unsupported_output_format",
            f"this command only supports --output {'|'.join(supported)} (got {out_fmt!r})",
            details={"value": out_fmt, "supported": list(supported)},
        )
    return ResolvedFlags(battle_format=battle_format, output_format=out_fmt, mode="new")


def dispatch_shared_entry_flags(
    *,
    raw_format: str | None = None,
    raw_output: str | None = None,
    raw_game_format: str | None = None,
    supported_outputs: Sequence[str] = ("json", "md"),
    legacy_default_output: str = "md",
    new_default_output: str = "json",
) -> ResolvedFlags:
    """Explicitly dispatch shared top-level names (e.g. ``parse``) between legacy and new flag forms.

    - ``--format single|double`` -> new syntax (cannot combine with ``--game-format``).
    - ``--format md|json`` -> legacy syntax (cannot combine with ``--output``).
    - ``--output json|md`` without ``--format`` -> new syntax (cannot combine with ``--game-format``).
    - ``--game-format single|double`` without ``--output`` -> legacy syntax.
    """
    supported = tuple(supported_outputs)
    fmt_val = str(raw_format).strip().lower() if raw_format is not None else None
    out_val = str(raw_output).strip().lower() if raw_output is not None else None
    gf_val = str(raw_game_format).strip().lower() if raw_game_format is not None else None

    if gf_val is not None and gf_val not in BATTLE_FORMATS:
        raise FlagError("invalid_battle_format", f"invalid --game-format {raw_game_format!r}: expected single|double")
    if out_val is not None and out_val not in OUTPUT_FORMATS:
        raise FlagError("invalid_output_format", f"invalid --output {raw_output!r}: expected {'|'.join(supported)}")
    if fmt_val is not None and fmt_val not in (*BATTLE_FORMATS, *OUTPUT_FORMATS):
        raise FlagError(
            "invalid_format_flag",
            f"invalid --format {raw_format!r}: expected single|double (battle) or json|md (legacy output)",
        )

    is_new_signal = (fmt_val in BATTLE_FORMATS) or (out_val is not None)
    is_legacy_signal = (fmt_val in OUTPUT_FORMATS) or (gf_val is not None)

    if is_new_signal and is_legacy_signal:
        raise FlagError(
            "mutually_exclusive_flags",
            "cannot mix new (--format single|double / --output) with legacy (--game-format / --format md|json)",
        )

    if is_new_signal:
        eff_out = out_val or new_default_output
        if eff_out not in supported:
            raise FlagError(
                "unsupported_output_format",
                f"this command only supports --output {'|'.join(supported)} (got {eff_out!r})",
            )
        return ResolvedFlags(
            battle_format=fmt_val if fmt_val in BATTLE_FORMATS else None,
            output_format=eff_out,
            mode="new",
        )

    eff_out = fmt_val or legacy_default_output
    if eff_out not in supported:
        raise FlagError(
            "unsupported_output_format",
            f"this command only supports output {'|'.join(supported)} (got {eff_out!r})",
        )
    return ResolvedFlags(battle_format=gf_val, output_format=eff_out, mode="legacy")


__all__ = (
    "BATTLE_FORMATS",
    "FlagError",
    "OUTPUT_FORMATS",
    "ResolvedFlags",
    "dispatch_shared_entry_flags",
    "resolve_new_entry_flags",
)
