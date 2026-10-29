#!/usr/bin/env python3
"""Write a bounded work-order refutation without hand-serializing JSON.

Stdlib-only so the immutable helper can also run inside the authoring VM.
The host still verifies the report and that no source changes accompanied it.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

RESULT_FILENAME = ".data-tournaments-work-order-result-v1.json"
MAX_REASON_BYTES = 480


def normalise_reason(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("work-order refusal reason must be a string")
    reason = value.strip()
    if not reason:
        raise ValueError("work-order refusal reason must not be empty")
    if len(reason.encode("utf-8")) > MAX_REASON_BYTES:
        raise ValueError(f"work-order refusal reason exceeds {MAX_REASON_BYTES} UTF-8 bytes")
    if any(ord(char) < 32 or ord(char) == 127 for char in reason):
        raise ValueError("work-order refusal reason must contain printable text only")
    return reason


def write_refutation(reason: str) -> None:
    reason = normalise_reason(reason)
    # The destination and status are supervisor-owned, not caller parameters.
    # Exclusive creation also rejects existing symlinks and special files.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(RESULT_FILENAME, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"status": "refuted", "reason": reason}, stream, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        Path(RESULT_FILENAME).unlink(missing_ok=True)
        raise


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["refute"])
    parser.add_argument("--reason", required=True)
    args = parser.parse_args(argv)
    try:
        write_refutation(args.reason)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"Could not record refutation: {exc}\n")
    print("Refutation report recorded; host verification is still required.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
