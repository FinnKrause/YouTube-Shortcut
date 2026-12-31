"""Keeps yt-dlp (and the Deno runtime it needs) current without rebuilding the image.

Each update goes into a fresh virtual environment. Only when it starts correctly does the
"current" link move to it, so a broken release never replaces a working one.
"""

import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

log = logging.getLogger("ytdl")

BUILT_IN = Path("/opt/tools")
TOOLS = Path(os.environ.get("DATA_DIR", "/data")) / "tools"
CURRENT = TOOLS / "current"
PACKAGE = "yt-dlp[default,deno]"


def tools_dir() -> Path:
    # Resolved, so a running download keeps using the version it started with.
    return CURRENT.resolve() if (CURRENT / "bin/yt-dlp").exists() else BUILT_IN


def tool(name: str) -> str:
    return str(tools_dir() / "bin" / name)


def tool_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "API_TOKEN"}
    env["PATH"] = f"{tools_dir() / 'bin'}:{env.get('PATH', '')}"
    return env


def _run(*cmd: str) -> str:
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=900, env=tool_env())
    if result.returncode:
        raise RuntimeError(f"{cmd[0]} failed: {result.stderr[-1000:]}")
    return result.stdout.strip()


def update() -> None:
    TOOLS.mkdir(parents=True, exist_ok=True)
    before = _run(tool("yt-dlp"), "--version")
    previous = tools_dir()
    fresh = TOOLS / f"v{int(time.time())}"
    try:
        _run(sys.executable, "-m", "venv", str(fresh))
        pip = [str(fresh / "bin/pip"), "install", "--quiet", "--no-cache-dir", "--upgrade"]
        if os.environ.get("YTDLP_CHANNEL", "stable") == "nightly":
            pip.append("--pre")
        _run(*pip, PACKAGE)
        after = _run(str(fresh / "bin/yt-dlp"), "--version")
        _run(str(fresh / "bin/deno"), "--version")
        link = TOOLS / "next"
        link.unlink(missing_ok=True)
        link.symlink_to(fresh)
        link.replace(CURRENT)
    except BaseException:
        shutil.rmtree(fresh, ignore_errors=True)
        raise
    # Keep the previous version until the next update in case a download still uses it.
    for old in TOOLS.glob("v*"):
        if old not in (fresh, previous):
            shutil.rmtree(old, ignore_errors=True)
    log.info("yt-dlp is up to date: %s (was %s)", after, before)
