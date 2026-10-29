"""Shared corpus traversal helpers for domain drafting and card generation."""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

DEFAULT_IGNORED_DIRS = {
    ".claude",
    ".cursor",
    ".git",
    ".idea",
    ".next",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    ".vscode",
    "__pycache__",
    "build",
    "deps",
    "dist",
    "node_modules",
    "target",
    "vendor",
    "_build",
}


def split_globs(value: str) -> list[str]:
    """Accept comma- or newline-separated glob patterns."""
    return [
        part.strip()
        for line in (value or "*").splitlines()
        for part in line.split(",")
        if part.strip()
    ]


def iter_filesystem_paths(source: dict) -> Iterator[Path]:
    """Unique, size-bounded files for a filesystem source; generated/dependency dirs are
    excluded unless corpus_source JSON overrides ``ignored_dirs``/``max_file_bytes``."""
    root = Path(source["root"])
    ignored = set(source.get("ignored_dirs", DEFAULT_IGNORED_DIRS))
    max_bytes = int(source.get("max_file_bytes") or 512_000)
    seen: set[Path] = set()

    for pattern in split_globs(source.get("glob", "*")):
        for path in sorted(root.glob(pattern)):
            if path in seen or not path.is_file():
                continue
            try:
                relative_parts = path.relative_to(root).parts[:-1]
                if any(part in ignored for part in relative_parts):
                    continue
                if path.stat().st_size > max_bytes:
                    continue
            except (OSError, ValueError):
                continue
            seen.add(path)
            yield path
