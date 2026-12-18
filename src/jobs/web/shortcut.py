"""A Windows desktop icon that starts the web UI, so it needs no terminal."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import urllib.request
from pathlib import Path

from jobs.config import REPO_ROOT

NAME = "Job Seeker.lnk"
ICON = Path(__file__).parent / "static" / "icon.ico"

# Values come in through the environment, so paths need no quoting here.
# Asking Windows for the Desktop also finds one that OneDrive has moved.
_SCRIPT = """
$ErrorActionPreference = 'Stop'
$shell = New-Object -ComObject WScript.Shell
$folder = $env:JOBS_FOLDER
if (-not $folder) { $folder = $shell.SpecialFolders.Item('Desktop') }
$path = Join-Path $folder $env:JOBS_NAME
$link = $shell.CreateShortcut($path)
$link.TargetPath = $env:ComSpec
$link.Arguments = $env:JOBS_ARGS
$link.WorkingDirectory = $env:JOBS_REPO
$link.IconLocation = $env:JOBS_ICON
$link.Description = 'Open Job Seeker'
$link.WindowStyle = 7
$link.Save()
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$path
"""


class ShortcutError(RuntimeError):
    pass


def create_shortcut(folder: Path | None = None) -> Path:
    """Puts the icon on the Desktop (or in `folder`), replacing an older one."""
    if os.name != "nt":
        raise ShortcutError("Desktop shortcuts are only supported on Windows.")
    uv = os.environ.get("UV") or shutil.which("uv")  # `uv run` sets UV to its own path
    if not uv:
        raise ShortcutError("Couldn't find uv. Run this as `uv run jobs shortcut`.")
    env = os.environ | {
        "JOBS_FOLDER": str(folder or ""),
        "JOBS_NAME": NAME,
        # `pause` keeps the window, and its error message, if the app can't start.
        "JOBS_ARGS": f'/c "title Job Seeker & "{uv}" run jobs web || pause"',
        "JOBS_REPO": str(REPO_ROOT),
        "JOBS_ICON": str(ICON),
    }
    done = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", _SCRIPT],
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )
    if done.returncode != 0:
        raise ShortcutError(f"Windows couldn't create the shortcut: {done.stderr.strip()}")
    return Path(done.stdout.strip())


def already_running(url: str) -> bool:
    """True if this app is already being served at `url`."""
    try:
        with urllib.request.urlopen(f"{url}task", timeout=2) as resp:
            return "running" in json.load(resp)
    except (OSError, ValueError, TypeError):
        return False
