"""Canonical structured error payloads and exit-code taxonomy for Quark Drive skills."""
from __future__ import annotations

from typing import Any

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2


class QuarkError(Exception):
    """Structured domain/input error carrying a canonical code and CLI exit status."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        exit_code: int = EXIT_ERROR,
        details: dict[str, Any] | None = None,
        query: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.exit_code = int(exit_code)
        self.details = dict(details) if details is not None else None
        self.query = query

    def to_payload(self) -> dict[str, Any]:
        return error_payload(self.code, self.message, details=self.details, query=self.query)


def error_payload(
    code: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
    query: str | None = None,
) -> dict[str, Any]:
    """Build the canonical ``{ok: false, error: {code, message, details?}}`` JSON envelope."""
    err: dict[str, Any] = {"code": str(code), "message": str(message)}
    if details:
        err["details"] = dict(details)
    out: dict[str, Any] = {"ok": False, "error": err}
    if query is not None:
        out["query"] = query
    return out


__all__ = (
    "EXIT_ERROR",
    "EXIT_OK",
    "EXIT_USAGE",
    "QuarkError",
    "error_payload",
)
