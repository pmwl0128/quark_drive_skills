"""Local-bridge security.

- Loopback bind (`127.0.0.1` / `localhost` / `::1`): strict `Host` and `Origin` allowlist
  blocks DNS rebinding and cross-site browser requests (CSRF) without expiring one-time
  `#bootstrap=` tokens or dropping local tabs on refresh.
- Non-loopback consented bind: guarded by `X-PCUI-Secret` (written to `daemon.json`) or
  the `pcui_session` cookie.
"""
from __future__ import annotations

import hmac
import json
import os
import secrets
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from .paths import data_dir

COOKIE_NAME = "pcui_session"
_ALLOWED_HOSTNAMES = {"127.0.0.1", "localhost", "::1"}


def _authority(raw: str | None) -> tuple[str, int | None]:
    try:
        parsed = urlsplit(f"//{(raw or '').strip()}")
        return (parsed.hostname or "").lower(), parsed.port
    except ValueError:
        return "", -1


def _host_only(host: str | None) -> str:
    return _authority(host)[0]


def _same(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


class Security:
    def __init__(self) -> None:
        self.cli_secret = secrets.token_urlsafe(24)
        self._cookie_value = secrets.token_urlsafe(24)

    def is_cli(self, secret_header: str | None) -> bool:
        return secret_header is not None and _same(secret_header, self.cli_secret)

    def is_authenticated(self, cookie: str | None, secret_header: str | None) -> bool:
        if cookie is not None and _same(cookie, self._cookie_value):
            return True
        return self.is_cli(secret_header)

    @staticmethod
    def host_allowed(host: str | None) -> bool:
        return _host_only(host) in _ALLOWED_HOSTNAMES

    @staticmethod
    def origin_allowed(origin: str | None, host: str | None = None) -> bool:
        if not origin:
            return True
        if origin.strip().lower() == "null":
            return False
        scheme, sep, hostpart = origin.strip().partition("://")
        if not sep or scheme.lower() not in ("http", "https") or "/" in hostpart:
            return False
        if not Security.host_allowed(hostpart):
            return False
        if host:
            _, origin_port = _authority(hostpart)
            _, req_port = _authority(host)
            if req_port is not None and origin_port != req_port:
                return False
        return True

    @staticmethod
    def fetch_site_allowed(sec_fetch_site: str | None) -> bool:
        if not sec_fetch_site:
            return True
        return sec_fetch_site.strip().lower() in ("same-origin", "none")


def claim_daemon_file(port: int, secret: str) -> bool:
    """Atomically claim daemon.json for THIS process (port + pid + CLI secret)."""
    path = data_dir() / "daemon.json"
    payload = json.dumps({"port": port, "pid": os.getpid(), "secret": secret})
    for _ in range(2):
        fd, tmp = tempfile.mkstemp(dir=str(data_dir()), prefix=".daemon-", suffix=".tmp")
        try:
            os.write(fd, payload.encode("utf-8"))
            os.close(fd)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            try:
                os.link(tmp, path)
                return True
            except FileExistsError:
                info = read_daemon_file()
                if info is not None and pid_alive(int(info.get("pid", -1))):
                    return False
                path.unlink(missing_ok=True)
            except OSError:
                os.replace(tmp, path)
                return True
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return False


def read_daemon_file() -> dict | None:
    path = data_dir() / "daemon.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def remove_daemon_file_if_owned() -> bool:
    info = read_daemon_file()
    if info is None or int(info.get("pid", -1)) != os.getpid():
        return False
    (data_dir() / "daemon.json").unlink(missing_ok=True)
    return True


def pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if handle:
            exit_code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            kernel32.CloseHandle(handle)
            return bool(ok) and exit_code.value == 259
        return kernel32.GetLastError() == 5
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
