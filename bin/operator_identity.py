"""Single audited source for mutation principal and identity provenance.

Public mutation entry points must resolve the trusted principal before looking up
the target row. A caller-supplied actor is confirmation only; it can never replace
``DT_OPERATOR``. Both fields are bounded before they can enter an append-only row
or a subprocess argument.
"""
from __future__ import annotations

import os

MAX_IDENTITY_LENGTH = 256


def _bounded(value: object, *, label: str, required: bool) -> str:
    text = str(value or "").strip()
    if required and not text:
        raise ValueError(f"{label} must be non-empty")
    if "\x00" in text or len(text) > MAX_IDENTITY_LENGTH:
        qualifier = "non-empty " if required else ""
        raise ValueError(
            f"{label} must be a {qualifier}bounded string without NUL"
        )
    return text


def authoritative_actor(claimed: str | None, *, action: str) -> str:
    """Return DT_OPERATOR after validating an optional confirmation claim."""
    operator = _bounded(
        os.environ.get("DT_OPERATOR", ""),
        label=f"{action} DT_OPERATOR",
        required=False,
    )
    if not operator:
        raise ValueError(f"{action} requires DT_OPERATOR")
    claimed_actor = _bounded(
        claimed,
        label=f"{action} claimed actor",
        required=False,
    )
    if claimed_actor and claimed_actor != operator:
        raise ValueError(
            f"{action} actor {claimed_actor!r} does not match "
            f"DT_OPERATOR {operator!r}"
        )
    return operator


def identity_source(explicit: str | None = None) -> str:
    """Return a bounded, non-empty provenance source for the trusted principal."""
    value = explicit if explicit is not None else os.environ.get(
        "DT_IDENTITY_SOURCE", "DT_OPERATOR"
    )
    return _bounded(value, label="DT_IDENTITY_SOURCE", required=True)
