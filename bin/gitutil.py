"""Hermetic git subprocess helpers shared by every module that shells out to git."""
from __future__ import annotations

import os
import subprocess


def git_env(**identity: str) -> dict:
    """No user/system config; ``identity`` adds e.g. GIT_AUTHOR_NAME overrides."""
    return {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null", **identity}

def git(root: str, *args: str, env: dict | None = None,
        timeout: float | None = None, strip: bool = True) -> str:
    """stdout (stripped unless ``strip=False``); ValueError carrying git's stderr on a
    non-zero exit, a missing binary, or a timeout."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True, text=True, env=env or git_env(),
            timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"git {' '.join(args)} failed in {root}: {exc}") from exc
    if proc.returncode != 0:
        raise ValueError(
            f"git {' '.join(args)} failed in {root}: "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc.stdout.strip() if strip else proc.stdout
