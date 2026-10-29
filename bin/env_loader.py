"""Repo .env loader: walks up from this file for `.env`, sets KEY=value into os.environ
without overriding existing values (no shell expansion, `export ` tolerated), maps
LANGFUSE_BASE_URL to LANGFUSE_HOST. Phoenix shell-outs inherit only the server env, so
every CLI calls load_dotenv() at entry or LM calls fail with opaque
AuthenticationErrors."""
from __future__ import annotations

import os
from pathlib import Path


def find_dotenv(start: Path | None = None) -> Path | None:
    here = (start or Path(__file__).resolve().parent)
    for d in (here, *here.parents):
        candidate = d / ".env"
        if candidate.is_file():
            return candidate
        if (d / ".git").exists():
            return None
    return None

def load_dotenv(start: Path | None = None) -> None:
    path = find_dotenv(start)
    if path is None:
        return
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            line = line.removeprefix("export ")
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if not key or key in os.environ:
                continue
            os.environ[key] = value
        if "LANGFUSE_HOST" not in os.environ and "LANGFUSE_BASE_URL" in os.environ:
            os.environ["LANGFUSE_HOST"] = os.environ["LANGFUSE_BASE_URL"]
    except Exception:
        pass
