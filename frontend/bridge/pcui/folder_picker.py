"""Desktop folder picker isolated from the bridge's event loop and SQLite threads."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading

if __package__:
    from .workspace import WorkspaceError, workspace_path

_lock = threading.Lock()
_TITLES = {"zh": "选择工作区文件夹", "en": "Choose workspace folder", "ja": "ワークスペースのフォルダを選択"}


def _picker_cmd() -> list[str]:
    """Use `--exec-script` in PyInstaller-frozen bundles (where `-m` is unsupported and tkinter is excluded)."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--exec-script", str(Path(__file__).resolve())]
    return [sys.executable, "-m", "pcui.folder_picker"]


def choose_folder(initial: Path, lang: str) -> str | None:
    if not _lock.acquire(blocking=False):
        raise WorkspaceError("folder_picker_busy")
    try:
        process = subprocess.run(
            _picker_cmd(),
            input=json.dumps({"initial": str(initial), "title": _TITLES[lang]}),
            text=True, encoding="utf-8", capture_output=True, timeout=600,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if process.returncode:
            raise WorkspaceError("folder_picker_unavailable", 422)
        result = json.loads(process.stdout)
        if result is None:
            return None
        path = workspace_path(result)
        if not path.is_dir():
            raise WorkspaceError("folder_picker_unavailable", 422)
        return str(path)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise WorkspaceError("folder_picker_unavailable", 422) from exc
    finally:
        _lock.release()


def _pick_folder_win32(initial: str, title: str) -> str | None:
    """Native Windows Vista+ IFileOpenDialog folder picker via ctypes (zero tkinter dependency)."""
    import ctypes
    from ctypes import byref, c_uint, c_void_p, c_wchar_p, POINTER, Structure, WINFUNCTYPE
    from ctypes import wintypes

    class GUID(Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    def _guid(d1: int, d2: int, d3: int, d4: tuple[int, ...]) -> GUID:
        return GUID(d1, d2, d3, (ctypes.c_ubyte * 8)(*d4))

    CLSID_FileOpenDialog = _guid(0xDC1C5A9C, 0xE88A, 0x4DDE, (0xA5, 0xA1, 0x60, 0xF8, 0x2A, 0x20, 0xAE, 0xF7))
    IID_IFileOpenDialog = _guid(0xD57C7288, 0xD4AD, 0x4768, (0xBE, 0x02, 0x9D, 0x96, 0x95, 0x32, 0xD9, 0x60))
    IID_IShellItem = _guid(0x43826D1E, 0xE718, 0x42EE, (0xBC, 0x55, 0xA1, 0xE2, 0x61, 0xC3, 0x7B, 0xFE))

    COINIT_APARTMENTTHREADED = 0x2
    COINIT_DISABLE_OLE1DDE = 0x4
    CLSCTX_INPROC_SERVER = 0x1
    FOS_PICKFOLDERS = 0x00000020
    FOS_FORCEFILESYSTEM = 0x00000040
    FOS_PATHMUSTEXIST = 0x00000800
    SIGDN_FILESYSPATH = 0x80058000
    HRESULT_CANCELLED = 0x800704C7

    ole32 = ctypes.windll.ole32
    shell32 = ctypes.windll.shell32

    ole32.CoInitializeEx.argtypes = [c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoCreateInstance.argtypes = [POINTER(GUID), c_void_p, wintypes.DWORD, POINTER(GUID), POINTER(c_void_p)]
    ole32.CoCreateInstance.restype = ctypes.c_long
    ole32.CoTaskMemFree.argtypes = [c_void_p]
    ole32.CoTaskMemFree.restype = None
    shell32.SHCreateItemFromParsingName.argtypes = [c_wchar_p, c_void_p, POINTER(GUID), POINTER(c_void_p)]
    shell32.SHCreateItemFromParsingName.restype = ctypes.c_long

    def _vtable_fn(obj_ptr: c_void_p, index: int, restype, *argtypes):
        vtable = ctypes.cast(obj_ptr, POINTER(POINTER(c_void_p))).contents
        return WINFUNCTYPE(restype, c_void_p, *argtypes)(vtable[index])

    def _release(obj_ptr: c_void_p) -> None:
        if obj_ptr and obj_ptr.value:
            _vtable_fn(obj_ptr, 2, wintypes.ULONG)(obj_ptr)

    hr_init = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE)
    com_inited = hr_init in (0, 1)  # S_OK / S_FALSE
    dialog = c_void_p()
    init_item = c_void_p()
    result_item = c_void_p()
    psz_name = c_void_p()
    try:
        hr = ole32.CoCreateInstance(
            byref(CLSID_FileOpenDialog), None, CLSCTX_INPROC_SERVER,
            byref(IID_IFileOpenDialog), byref(dialog),
        )
        if hr < 0 or not dialog.value:
            raise OSError(f"CoCreateInstance(FileOpenDialog) failed: 0x{hr & 0xFFFFFFFF:08X}")

        opts = wintypes.DWORD(0)
        _vtable_fn(dialog, 10, ctypes.c_long, POINTER(wintypes.DWORD))(dialog, byref(opts))
        new_opts = opts.value | FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST
        _vtable_fn(dialog, 9, ctypes.c_long, wintypes.DWORD)(dialog, new_opts)
        if title:
            _vtable_fn(dialog, 17, ctypes.c_long, c_wchar_p)(dialog, title)
        if initial and Path(initial).is_dir():
            hr_sh = shell32.SHCreateItemFromParsingName(
                str(Path(initial)), None, byref(IID_IShellItem), byref(init_item)
            )
            if hr_sh >= 0 and init_item.value:
                _vtable_fn(dialog, 12, ctypes.c_long, c_void_p)(dialog, init_item)

        hr_show = _vtable_fn(dialog, 3, ctypes.c_long, c_void_p)(dialog, None)
        if (hr_show & 0xFFFFFFFF) == HRESULT_CANCELLED:
            return None
        if hr_show < 0:
            raise OSError(f"IFileOpenDialog::Show failed: 0x{hr_show & 0xFFFFFFFF:08X}")

        hr_res = _vtable_fn(dialog, 20, ctypes.c_long, POINTER(c_void_p))(dialog, byref(result_item))
        if hr_res < 0 or not result_item.value:
            return None
        hr_name = _vtable_fn(result_item, 5, ctypes.c_long, c_uint, POINTER(c_void_p))(
            result_item, SIGDN_FILESYSPATH, byref(psz_name)
        )
        if hr_name < 0 or not psz_name.value:
            return None
        return ctypes.wstring_at(psz_name.value) or None
    finally:
        if psz_name.value:
            ole32.CoTaskMemFree(psz_name)
        _release(result_item)
        _release(init_item)
        _release(dialog)
        if com_inited:
            ole32.CoUninitialize()


def _pick_folder_macos(initial: str, title: str) -> str | None:
    esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')
    default_part = f' default location POSIX file "{esc(initial)}"' if (initial and Path(initial).is_dir()) else ""
    script = f'POSIX path of (choose folder with prompt "{esc(title)}"{default_part})'
    proc = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True)
    if proc.returncode != 0:
        if "(-128)" in (proc.stderr or ""):  # User canceled
            return None
        raise OSError(proc.stderr.strip() or "osascript failed")
    return proc.stdout.strip() or None


def _pick_folder_tk(initial: str, title: str) -> str | None:
    import tkinter as tk
    from tkinter import filedialog
    root = tk.Tk()
    root.withdraw()
    try:
        root.attributes("-topmost", True)
        folder = filedialog.askdirectory(parent=root, initialdir=initial, title=title, mustexist=True)
        return folder or None
    finally:
        root.destroy()


def main():
    request = json.load(sys.stdin)
    initial = str(request.get("initial") or "")
    title = str(request.get("title") or "")
    folder: str | None = None
    if sys.platform == "win32":
        try:
            folder = _pick_folder_win32(initial, title)
        except Exception:
            folder = _pick_folder_tk(initial, title)
    elif sys.platform == "darwin":
        try:
            folder = _pick_folder_macos(initial, title)
        except Exception:
            folder = _pick_folder_tk(initial, title)
    else:
        folder = _pick_folder_tk(initial, title)
    print(json.dumps(folder or None, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    main()
