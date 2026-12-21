"""Injectable read-only host configuration and credential-namespace boundary.

Replaces duplicated `.env` / `secrets.enc` readers across skills (including ``team_codes.py``):
  - Pure calculation, browser, projection, and public-data paths never touch this adapter.
  - Platform-specific secret decryption (Windows DPAPI, WSL interop, Linux keyfile) is injected
    by the caller via ``secret_decryptor`` so ``quark_core`` itself never imports ``ctypes`` or
    ``subprocess`` and never embeds or logs credentials.
  - Supports no-config, offline, and read-only installations cleanly.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Callable, Mapping, Protocol, Sequence

SecretDecryptor = Callable[[Path, str], str | None]


class HostConfig(Protocol):
    """Minimal read-only host configuration protocol."""

    def get(self, key: str, default: str | None = None) -> str | None:
        ...

    def namespace(
        self,
        *,
        prefixes: Sequence[str] = (),
        exact_keys: Sequence[str] = (),
    ) -> dict[str, str]:
        ...


def parse_env_text(text: str) -> dict[str, str]:
    """Parse ``KEY=VALUE`` lines ignoring comments and blank lines."""
    out: dict[str, str] = {}
    for raw in (text or "").splitlines():
        s = raw.strip()
        if s and not s.startswith(("#", ";")) and "=" in s:
            k, v = s.split("=", 1)
            out[k.strip()] = v.strip().strip("\"'")
    return out


class MappingHostConfig:
    """In-memory mapping-backed host config (for tests, offline, and no-config runs)."""

    def __init__(self, values: Mapping[str, str] | None = None) -> None:
        self._values = {str(k): str(v) for k, v in (values or {}).items()}

    def get(self, key: str, default: str | None = None) -> str | None:
        return self._values.get(key, default)

    def namespace(
        self,
        *,
        prefixes: Sequence[str] = (),
        exact_keys: Sequence[str] = (),
    ) -> dict[str, str]:
        exact = set(exact_keys)
        return {
            k: v
            for k, v in self._values.items()
            if k in exact or any(k.startswith(p) for p in prefixes)
        }


def resolve_env_dir(env_dir: Path | None = None) -> Path:
    """Resolve the host config directory (supporting WSL read-only lookup of Windows config dir
    ONLY when ``env_dir`` is omitted; an explicit ``env_dir`` stays strictly isolated)."""
    if env_dir is not None:
        return env_dir.expanduser()
    base = (Path.home() / ".pokemon-champions").expanduser()
    if any((base / n).is_file() for n in ("pc.env", "config.env", "secrets.env", "secrets.enc")):
        return base
    is_wsl = os.name == "posix" and (
        bool(os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"))
        or (
            Path("/proc/version").is_file()
            and "microsoft" in Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower()
        )
    )
    if is_wsl:
        users_root = Path("/mnt/c/Users")
        if users_root.is_dir():
            for entry in sorted(users_root.iterdir()):
                if entry.name in ("All Users", "Default", "Default User", "Public") or not entry.is_dir():
                    continue
                cand = entry / ".pokemon-champions"
                if any((cand / n).is_file() for n in ("config.env", "secrets.enc", "pc.env")):
                    return cand
    return base


class EnvFileHostConfig:
    """Read-only host config merging plaintext env files, optional injected secret decryptor, and os.environ."""

    def __init__(
        self,
        env_dir: Path | None = None,
        *,
        environ: Mapping[str, str] | None = None,
        secret_decryptor: SecretDecryptor | None = None,
    ) -> None:
        self._env_dir = env_dir
        self._environ = os.environ if environ is None else environ
        self._secret_decryptor = secret_decryptor

    def read_config_values(self) -> dict[str, str]:
        """Read merged key/value pairs from host config files without mutating process env."""
        target_dir = resolve_env_dir(self._env_dir)
        out: dict[str, str] = {}
        for name in ("pc.env", "config.env", "secrets.env"):
            p = target_dir / name
            if p.is_file():
                try:
                    out.update(parse_env_text(p.read_text(encoding="utf-8-sig", errors="ignore")))
                except OSError:
                    pass
        enc = target_dir / "secrets.enc"
        if enc.is_file() and self._secret_decryptor is not None:
            try:
                raw_enc = enc.read_text(encoding="utf-8-sig")
                plain = self._secret_decryptor(enc, raw_enc)
                if plain:
                    out.update(parse_env_text(plain))
            except Exception:  # noqa: BLE001 — unreadable secrets degrade cleanly to unconfigured
                pass
        return out

    def _read_files(self) -> dict[str, str]:
        return self.read_config_values()

    def get(self, key: str, default: str | None = None) -> str | None:
        if key in self._environ:
            return self._environ[key]
        return self._read_files().get(key, default)

    def namespace(
        self,
        *,
        prefixes: Sequence[str] = (),
        exact_keys: Sequence[str] = (),
    ) -> dict[str, str]:
        exact = set(exact_keys)
        merged = {
            k: v
            for k, v in self._read_files().items()
            if k in exact or any(k.startswith(p) for p in prefixes)
        }
        for k, v in self._environ.items():
            if k in exact or any(k.startswith(p) for p in prefixes):
                merged[k] = v
        return merged


__all__ = (
    "EnvFileHostConfig",
    "HostConfig",
    "MappingHostConfig",
    "SecretDecryptor",
    "parse_env_text",
    "resolve_env_dir",
)
