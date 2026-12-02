"""Per-user split env loader (`config.env` non-secret defaults + `secrets.enc` / `secrets.env`)."""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import hashlib
import hmac
import os
from pathlib import Path
import re
import shutil
import subprocess

from .paths import data_dir


CONFIG_ENV_NAME = "config.env"
LEGACY_ENV_NAME = "pc.env"
SECRETS_ENV_NAME = "secrets.env"
SECRETS_ENC_NAME = "secrets.enc"
_SPLIT_NAMES = frozenset({CONFIG_ENV_NAME, LEGACY_ENV_NAME, SECRETS_ENV_NAME, SECRETS_ENC_NAME})
_DPAPI_PREFIX = "QD_SECRETS_DPAPI_V1:"
_KEYFILE_PREFIX = "QD_SECRETS_KEYFILE_V1:"
_DPAPI_ENTROPY = b"QuarkDrive.pc_env.v1"
_CRYPTPROTECT_UI_FORBIDDEN = 0x1
_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


class EnvFileError(ValueError):
    def __init__(self, path: Path, line: int):
        super().__init__(f"invalid env file entry: {path}:{line}")
        self.path = path
        self.line = line


@dataclass(frozen=True)
class RuntimeConfig:
    local_port: int = 1025
    online_port: int = 1026
    online_use_api_key: bool = True
    local_online_unlimited: bool = False
    llm_provider: str = "opencode"
    workspace_dir: str | None = None


def _is_wsl() -> bool:
    if os.name != "posix":
        return False
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    try:
        return "microsoft" in Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower()
    except OSError:
        return False


def _wsl_windows_env_dir() -> Path | None:
    if not _is_wsl():
        return None
    users_root = Path("/mnt/c/Users")
    if not users_root.is_dir():
        return None
    skip = {"All Users", "Default", "Default User", "Public", "desktop.ini"}
    cands: list[Path] = []
    linux_user = os.environ.get("USER", "").strip()
    if linux_user:
        cands.append(users_root / linux_user / ".pokemon-champions")
    for entry in sorted(users_root.iterdir()):
        if entry.name not in skip and entry.is_dir():
            p = entry / ".pokemon-champions"
            if p not in cands:
                cands.append(p)
    for cand in cands:
        if any((cand / n).is_file() for n in (CONFIG_ENV_NAME, SECRETS_ENC_NAME, SECRETS_ENV_NAME, LEGACY_ENV_NAME)):
            return cand
    return None


def default_config_path(root: Path | None = None) -> Path:
    base = root or data_dir()
    if root is None and not os.environ.get("PCUI_DATA_DIR") and _is_wsl():
        if not any((base / n).is_file() for n in (CONFIG_ENV_NAME, SECRETS_ENC_NAME, SECRETS_ENV_NAME, LEGACY_ENV_NAME)):
            win_dir = _wsl_windows_env_dir()
            if win_dir is not None:
                base = win_dir
    cfg = base / CONFIG_ENV_NAME
    legacy = base / LEGACY_ENV_NAME
    return cfg if cfg.is_file() or not legacy.is_file() else legacy


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_unprotect(ciphertext: bytes) -> bytes:
    if os.name != "nt":
        if not _is_wsl():
            return b""
        ps = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
        if not Path(ps).is_file():
            ps = shutil.which("powershell.exe") or ""
        if not ps:
            return b""
        script = (
            "Add-Type -AssemblyName System.Security; "
            "$raw=[Convert]::FromBase64String(([Console]::In.ReadToEnd()).Trim()); "
            "$ent=[Text.Encoding]::UTF8.GetBytes('QuarkDrive.pc_env.v1'); "
            "$out=[Security.Cryptography.ProtectedData]::Unprotect($raw,$ent,[Security.Cryptography.DataProtectionScope]::LocalMachine); "
            "[Console]::Out.Write([Convert]::ToBase64String($out))"
        )
        proc = subprocess.run(
            [ps, "-NoProfile", "-NonInteractive", "-Command", script],
            input=base64.b64encode(ciphertext).decode("ascii"),
            capture_output=True, text=True, timeout=30,
        )
        if proc.returncode != 0:
            raise OSError(f"WSL DPAPI unprotect failed: {proc.stderr.strip()[:200]}")
        return base64.b64decode(proc.stdout.strip())
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
    ent_buf = ctypes.create_string_buffer(_DPAPI_ENTROPY, len(_DPAPI_ENTROPY))
    in_blob = _DATA_BLOB(len(ciphertext), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    ent_blob = _DATA_BLOB(len(_DPAPI_ENTROPY), ctypes.cast(ent_buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DATA_BLOB()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob), None, ctypes.byref(ent_blob), None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out_blob)
    )
    if not ok:
        raise OSError(f"CryptUnprotectData failed (winerr={ctypes.GetLastError()})")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _decode_keyfile_payload(raw: bytes) -> str:
    if len(raw) < 48:
        raise ValueError("Truncated keyfile secrets payload")
    override = os.environ.get("QD_SECRETS_KEYFILE", "").strip()
    key_path = Path(override).expanduser() if override else (Path.home() / ".config" / "quark-drive" / ".secrets.key")
    key = base64.b64decode(key_path.read_text(encoding="ascii").strip())
    nonce, mac, ct = raw[:16], raw[16:48], raw[48:]
    if not hmac.compare_digest(mac, hmac.new(key, b"mac|" + nonce + ct, hashlib.sha256).digest()):
        raise ValueError("Invalid MAC for encrypted secrets")
    enc_key = hmac.new(key, b"enc|" + nonce, hashlib.sha256).digest()
    out = bytearray(len(ct))
    offset = counter = 0
    while offset < len(ct):
        block = hashlib.sha256(enc_key + counter.to_bytes(8, "big")).digest()
        chunk = ct[offset:offset + len(block)]
        for i, b in enumerate(chunk):
            out[offset + i] = b ^ block[i]
        offset += len(chunk)
        counter += 1
    return bytes(out).decode("utf-8-sig")


def _decode_secrets_blob(text: str) -> str:
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(_DPAPI_PREFIX):
            if os.name != "nt" and not _is_wsl():
                return ""
            return _dpapi_unprotect(base64.b64decode(line[len(_DPAPI_PREFIX):].strip())).decode("utf-8-sig")
        if line.startswith(_KEYFILE_PREFIX):
            return _decode_keyfile_payload(base64.b64decode(line[len(_KEYFILE_PREFIX):].strip()))
        raise ValueError("Unsupported encrypted secrets format")
    return ""


def _parse_text(text: str, path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line_no, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if "=" not in line:
            raise EnvFileError(path, line_no)
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not _ENV_KEY.fullmatch(key):
            raise EnvFileError(path, line_no)
        if value[:1] in {"'", '"'}:
            quote = value[0]
            if len(value) < 2 or value[-1] != quote:
                raise EnvFileError(path, line_no)
            value = value[1:-1]
        values[key] = value
    return values


def env_file_values(path: Path, *, include_secrets: bool = True) -> dict[str, str]:
    """Parse systemd-EnvironmentFile-style ``KEY=value`` without executing or exporting it."""
    if path.is_dir():
        base = path
        ordered = [(base / LEGACY_ENV_NAME, False), (base / CONFIG_ENV_NAME, False)]
        if include_secrets:
            ordered.extend([(base / SECRETS_ENV_NAME, False), (base / SECRETS_ENC_NAME, True)])
    elif path.name in _SPLIT_NAMES:
        base = path.parent
        if path.name == SECRETS_ENC_NAME:
            ordered = [(path, True)] if include_secrets else []
        elif path.name == SECRETS_ENV_NAME:
            ordered = [(path, False)] if include_secrets else []
        else:
            ordered = [(base / LEGACY_ENV_NAME, False), (base / CONFIG_ENV_NAME, False)]
            if include_secrets:
                ordered.extend([(base / SECRETS_ENV_NAME, False), (base / SECRETS_ENC_NAME, True)])
    else:
        ordered = [(path, False)]

    values: dict[str, str] = {}
    for file_path, is_encrypted in ordered:
        if not file_path.is_file():
            continue
        if is_encrypted:
            plain = _decode_secrets_blob(file_path.read_text(encoding="utf-8-sig"))
            if plain:
                values.update(_parse_text(plain, file_path))
        else:
            values.update(_parse_text(file_path.read_text(encoding="utf-8-sig"), file_path))
    return values


def _port(values: dict[str, str], key: str, default: int) -> int:
    raw = values.get(key, str(default))
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{key} must be an integer from 1 to 65535") from exc
    if not 1 <= value <= 65535:
        raise ValueError(f"{key} must be an integer from 1 to 65535")
    return value


def _bool(values: dict[str, str], key: str, default: bool) -> bool:
    raw = values.get(key, "true" if default else "false").lower()
    if raw not in {"true", "false"}:
        raise ValueError(f"{key} must be true or false")
    return raw == "true"


def load_runtime_config(path: Path | None = None) -> RuntimeConfig:
    """Read non-secret startup defaults without exporting any values into the process."""
    source = path or default_config_path()
    values = env_file_values(source, include_secrets=False)
    provider = values.get("PCUI_LLM_PROVIDER", "opencode").strip().lower()
    if provider not in {"opencode", "deepseek", "openai-compatible", "echo", "none"}:
        raise ValueError(
            "PCUI_LLM_PROVIDER must be opencode, deepseek, openai-compatible, echo, or none")
    return RuntimeConfig(
        local_port=_port(values, "PCUI_LOCAL_PORT", 1025),
        online_port=_port(values, "PCUI_ONLINE_PORT", 1026),
        online_use_api_key=_bool(values, "PCUI_ONLINE_USE_API_KEY", True),
        local_online_unlimited=_bool(values, "PCUI_LOCAL_ONLINE_UNLIMITED", False),
        llm_provider=provider,
        workspace_dir=values.get("PCUI_WORKSPACE_DIR") or None,
    )
