#!/usr/bin/env python3
"""Check, apply or restore the PDF zoom workaround for a local Windows Chrome."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from patch_pdf_zoom import patch_bytes, sha256


def _powershell(command, **variables):
    if os.name != "nt":
        raise ValueError("Windows is required for discovery and installation")
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    return subprocess.check_output(
        [str(shell), "-NoProfile", "-NonInteractive", "-Command",
         "$ErrorActionPreference = 'Stop'; " + command],
        env={**os.environ, **variables}, text=True,
    ).strip()


def find_pack(chrome=None):
    if chrome is None:
        candidates = {
            Path(os.environ[root]) / "Google/Chrome/Application/chrome.exe"
            for root in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
            if os.environ.get(root)
        }
        installed = [exe for exe in candidates if exe.is_file()]
        if len(installed) != 1:
            raise ValueError("Cannot identify one Chrome installation. Use --chrome or --pak.")
        chrome = installed[0]
    # A pending update can leave two version directories. Follow the active exe.
    version = _powershell(
        "[Diagnostics.FileVersionInfo]::GetVersionInfo($env:PDF_ZOOM_EXE).ProductVersion",
        PDF_ZOOM_EXE=str(chrome.resolve(strict=True)),
    )
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", version):
        raise ValueError("Cannot determine the Chrome version. Use --pak.")
    return chrome.parent / version / "resources.pak"


def _require_closed():
    if _powershell("[Diagnostics.Process]::GetProcessesByName('chrome').Length") != "0":
        raise ValueError("Quit Chrome completely, including background processes, first.")


def _replace(target, before, after, guard=None):
    # Stage beside the target so Windows inherits the version folder's ACL.
    descriptor, name = tempfile.mkstemp(dir=target.parent)
    staged = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(after)
        if staged.read_bytes() != after or target.read_bytes() != before:
            raise ValueError("Staged or installed pack changed. Aborting replacement.")
        if guard is not None:
            guard()
        staged.replace(target)
    finally:
        staged.unlink(missing_ok=True)


def install(target, action, *, expected_hashes=None, guard=None):
    """For scheduled installs, recheck the observation and Chrome at commit time."""
    current = target.read_bytes()
    if expected_hashes is not None and sha256(current) != expected_hashes[0]:
        raise ValueError("Installed pack changed since the zoom test.")
    backup = target.with_name(target.name + ".before-pdf-zoom-fix")
    receipt = backup.with_name(backup.name + ".manifest.json")
    saved = None
    if backup.exists() or receipt.exists():
        original = backup.read_bytes()
        saved = json.loads(receipt.read_text(encoding="utf-8"))
        if not isinstance(saved, dict) or sha256(original) != saved.get("original_sha256"):
            raise ValueError("Backup does not match the saved manifest.")
        if sha256(current) == saved.get("patched_sha256"):
            if action != "restore":
                return "Already patched"
            _require_closed()
            _replace(target, current, original)
            return "Restored"
        if current != original:
            raise ValueError("Installed pack does not match this backup or its patch.")
    if action == "restore":
        if saved is None:
            raise ValueError("No backup for this Chrome version.")
        return "Already restored"

    patched, manifest = patch_bytes(current)
    if expected_hashes is not None and manifest["patched_sha256"] != expected_hashes[1]:
        raise ValueError("Generated patch differs from the zoom test.")
    if saved is not None and saved.get("patched_sha256") != manifest["patched_sha256"]:
        raise ValueError("New patch differs from saved patch. Archive the old backup and manifest first.")
    if action == "check":
        return "Compatible"
    if action != "apply":
        raise ValueError("Unknown action")
    (guard or _require_closed)()
    if saved is None:
        if target.read_bytes() != current:
            raise ValueError("Installed pack changed before backup.")
        with backup.open("xb") as stream:
            stream.write(current)
        manifest_text = json.dumps(manifest, indent=2)
        with receipt.open("x", encoding="utf-8") as stream:
            stream.write(manifest_text)
        if backup.read_bytes() != current or receipt.read_text(encoding="utf-8") != manifest_text:
            raise ValueError("Backup verification failed.")
    _replace(target, current, patched, guard)
    return "Applied"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "apply", "restore"))
    location = parser.add_mutually_exclusive_group()
    location.add_argument("--chrome", type=Path, help="Path to chrome.exe")
    location.add_argument("--pak", type=Path, help="Explicit path to resources.pak")
    args = parser.parse_args()
    try:
        target = args.pak or find_pack(args.chrome)
        print(f"{install(target, args.action)}: {target}")
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Error: {error}\n")


if __name__ == "__main__":
    main()
