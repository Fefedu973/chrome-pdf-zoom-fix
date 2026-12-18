"""Windows Task Scheduler entry points for the Chrome PDF zoom workaround."""
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time

if os.name == "nt":
    import winreg
else:
    winreg = None  # The policy and pack tests also run on Linux.

ROOT = Path(__file__).absolute().parent
KEY = r"Software\ChromePdfZoomFix"
STATUS = ROOT / "last-apply.json"
RETRY = {"frozen": 86400, "inconclusive": 3600}


@lru_cache
def _system_dll(name):
    return ctypes.WinDLL(name, winmode=0x800, use_last_error=True)  # SEARCH_SYSTEM32


def _known_folder(csidl):
    path = ctypes.create_unicode_buffer(260)
    if _system_dll("shell32").SHGetFolderPathW(None, csidl, None, 0, path) != 0:
        raise OSError("Windows could not locate the installation folder")
    return Path(path.value)


def _fixed_path(path):
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("Unexpected installation path")
    for part in (path, *path.parents):
        if getattr(part.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Unexpected reparse point")


def configured_chrome(applying, elevated):
    # Never infer the elevated destination from the registry report, PATH or
    # environment. Only standard, machine-wide stable Chrome may need elevation.
    config = ROOT / "config.json"
    _fixed_path(config)
    settings = json.loads(config.read_text(encoding="utf-8-sig"))
    machine = settings["machine"]
    if type(machine) is not bool or elevated != (machine and applying):
        raise ValueError("Unexpected task privilege")
    # CSIDL_PROGRAM_FILES, CSIDL_PROGRAM_FILESX86 or CSIDL_LOCAL_APPDATA.
    bases = [_known_folder(i) for i in ((0x26, 0x2a) if machine else (0x1c,))]
    chrome = Path(settings["chrome"])
    if not any(chrome == base / "Google/Chrome/Application/chrome.exe" for base in bases):
        raise ValueError("Unsupported Chrome installation")
    if machine and not any(base in ROOT.parents for base in bases):
        raise ValueError("Machine tasks must run from Program Files")
    _fixed_path(chrome)
    return chrome


def version_of(exe):
    # Read the fixed product version without launching chrome.exe.
    lib = _system_dll("version")
    size = lib.GetFileVersionInfoSizeW(str(exe), None)
    if not size:
        raise OSError("Chrome version not available")
    buf = ctypes.create_string_buffer(size)
    ptr = ctypes.POINTER(wintypes.DWORD)()
    length = wintypes.UINT()
    if (not lib.GetFileVersionInfoW(str(exe), 0, size, buf)
            or not lib.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(length))
            or length.value < 24 or ptr[0] != 0xFEEF04BD):
        raise OSError("Invalid Chrome version data")
    return ".".join(str(v) for n in (ptr[4], ptr[5]) for v in (n >> 16, n & 65535))


def active_pack(chrome):
    _fixed_path(chrome)
    version = version_of(chrome)
    pack = chrome.parent / version / "resources.pak"
    _fixed_path(pack)
    return version, pack


def chrome_running():
    # Avoid a console window or a child shell in the scheduled worker.
    class Process(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD),
                    ("pid", wintypes.DWORD), ("heap", ctypes.c_size_t),
                    ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                    ("parent", wintypes.DWORD), ("priority", wintypes.LONG),
                    ("flags", wintypes.DWORD), ("name", wintypes.WCHAR * 260)]

    kernel = _system_dll("kernel32")
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    handle = kernel.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    snapshot = wintypes.HANDLE(handle)
    item = Process()
    item.size = ctypes.sizeof(item)
    try:
        if not kernel.Process32FirstW(snapshot, ctypes.byref(item)):
            raise ctypes.WinError(ctypes.get_last_error())
        while True:
            if item.name.lower() == "chrome.exe":
                return True
            if not kernel.Process32NextW(snapshot, ctypes.byref(item)):
                if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                    raise ctypes.WinError(ctypes.get_last_error())
                return False
    finally:
        kernel.CloseHandle(snapshot)


def get_state():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY) as key:
            try:
                if winreg.QueryValueEx(key, "Paused") != (0, winreg.REG_DWORD):
                    return {"verdict": "paused"}
            except FileNotFoundError:
                pass
            data, kind = winreg.QueryValueEx(key, "Observation")
        if kind == winreg.REG_SZ and len(data) <= 8192:
            value = json.loads(data)
            if isinstance(value, dict):
                return value
    except (FileNotFoundError, ValueError, RecursionError):
        pass
    return {}


def save_observation(row):
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, KEY) as key:
        winreg.SetValueEx(key, "Observation", 0, winreg.REG_SZ, json.dumps(row))


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log_install(**row):
    descriptor, name = tempfile.mkstemp(dir=STATUS.parent)
    path = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({"time": timestamp(), **row}, stream, indent=2)
        path.replace(STATUS)
    finally:
        path.unlink(missing_ok=True)


def signature(chrome, pack):
    def stamp(path):
        info = path.stat()
        return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]

    return [stamp(chrome), stamp(pack)]


def fresh(row):
    verdict = row.get("verdict")
    start, end = row.get("checked"), row.get("next_check")
    return (isinstance(verdict, str) and verdict in RETRY
            and type(start) is int and type(end) is int
            and end == start + RETRY[verdict] and start <= time.time() < end)


def observe(chrome, previous, run_probe):
    version, pack = active_pack(chrome)
    stamp = signature(chrome, pack)
    if previous.get("version") == version and previous.get("file") == stamp:
        if previous.get("verdict") in ("patched", "smooth", "unrecognized", "restored"):
            return previous
        if fresh(previous):
            return previous

    raw = pack.read_bytes()
    row = {"time": timestamp(), "version": version, "file": stamp,
           "sha256": hashlib.sha256(raw).hexdigest()}
    backup = pack.with_name(pack.name + ".before-pdf-zoom-fix")
    receipt = backup.with_name(backup.name + ".manifest.json")
    if receipt.exists() or backup.exists():
        saved = json.loads(receipt.read_text(encoding="utf-8"))
        if hashlib.sha256(backup.read_bytes()).hexdigest() != saved["original_sha256"]:
            raise ValueError("Inconsistent backup")
        if row["sha256"] == saved["patched_sha256"]:
            return dict(row, verdict="patched")
        if row["sha256"] == saved["original_sha256"]:
            # Respect a manual restore, even if it predates the scheduled tasks.
            return dict(row, verdict="restored")
        raise ValueError("Pack does not match the saved backup")

    from patch_pdf_zoom import patch_bytes
    try:
        manifest = patch_bytes(raw)[1]
    except ValueError as error:
        return dict(row, verdict="unrecognized", reason=str(error)[:160])
    del raw
    result = run_probe(chrome, version)
    if active_pack(chrome) != (version, pack) or signature(chrome, pack) != stamp:
        return dict(row, verdict="changed")
    verdict = result.get("verdict")
    if verdict not in ("frozen", "smooth"):
        verdict = "inconclusive"
    row.update(verdict=verdict, test=result, patched=manifest["patched_sha256"])
    if verdict in RETRY:
        row["checked"] = int(time.time())
        row["next_check"] = row["checked"] + RETRY[verdict]
    return row


def confirmed(row):
    # This is an untrusted, user-writable signal. The worker independently
    # derives the file path, compatible code and replacement from disk.
    result = row.get("test")
    return (row.get("verdict") == "frozen" and fresh(row)
            and isinstance(result, dict) and result.get("verdict") == "frozen"
            and isinstance(result.get("zoom_in"), dict)
            and result["zoom_in"].get("motion") == "frozen"
            and isinstance(result.get("zoom_out"), dict)
            and result["zoom_out"].get("motion") == "smooth"
            and all(isinstance(row.get(k), str) and re.fullmatch("[0-9a-f]{64}", row[k])
                    for k in ("sha256", "patched")))


def install_if_needed(chrome, row, wait_seconds=0):
    if not confirmed(row):
        return "no-action"
    version, pack = active_pack(chrome)

    def still_current():
        return (fresh(row) and get_state() == row and row.get("version") == version
                and active_pack(chrome) == (version, pack)
                and row.get("file") == signature(chrome, pack))

    def guard():
        if not still_current() or chrome_running():
            raise ValueError("Chrome reopened, changed or the report expired")

    # Wait without holding the pack in memory or blocking Chrome's updater.
    deadline = time.monotonic() + wait_seconds
    logged = False
    while still_current():
        if not chrome_running():
            break
        if not logged:
            log_install(version=version, state="waiting-for-chrome-exit")
            logged = True
        if time.monotonic() >= deadline:
            return "waiting-for-chrome-exit"
        time.sleep(5)
    else:
        return "stale"

    from install_pdf_zoom import install
    result = install(pack, "apply", expected_hashes=(row["sha256"], row["patched"]), guard=guard)
    if result != "Applied" or hashlib.sha256(pack.read_bytes()).hexdigest() != row["patched"]:
        raise ValueError("Installation verification failed")
    log_install(state="applied", version=version, original=row["sha256"], patched=row["patched"])
    return "applied"


def main():
    if os.name != "nt" or sys.argv[1:] not in (["check"], ["apply"]):
        raise SystemExit("Expected check or apply on Windows")
    applying = sys.argv[1] == "apply"
    chrome = configured_chrome(applying, bool(_system_dll("shell32").IsUserAnAdmin()))
    last = get_state()
    if last.get("verdict") == "paused":
        return
    if applying:
        try:
            install_if_needed(chrome, last, wait_seconds=590)
        except Exception as error:
            log_install(state="error", reason=str(error)[:200])
            raise
    else:
        def run_probe(exe, version):
            from zoom_probe import probe
            return probe(exe, version)

        try:
            row = observe(chrome, last, run_probe)
            if last != row and get_state() == last:
                save_observation(row)
        except Exception as error:
            save_observation({"time": timestamp(), "verdict": "error",
                              "reason": str(error)[:200]})
            raise


if __name__ == "__main__":
    main()
