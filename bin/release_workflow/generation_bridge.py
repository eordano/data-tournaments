"""Temporal-free bridge to the generation/judging pipeline (lazy-imports the generation stack): activities run in a worker venv that may lack dspy, the root suite lacks temporalio. Failures are encoded in the returned dict, never raised, so the judging gate decides the outcome."""
from __future__ import annotations

from typing import Any


def _empty(**fields: Any) -> dict[str, Any]:
    return {
        "work_order_ids": [],
        "generated": 0,
        "enqueued": 0,
        "errors": 0,
        "failures": {},
        "aborted_reason": "",
        "unavailable": "",
        **fields,
    }

def run_generation(domain: str, *, limit: int | None = None) -> dict[str, Any]:
    """JSON-safe dict: work_order_ids (synthetic stable ids; pairs land in pending_judgement), generated/enqueued/errors/failures/aborted_reason from GenerateResult, summary, and ``unavailable`` (non-empty when the stack cannot run here)."""
    try:
        from bin import generate_cards
    except Exception as exc:
        return _empty(
            unavailable=f"generation stack unavailable: {type(exc).__name__}: {exc}",
            summary="generation unavailable in this worker environment",
        )
    try:
        result = generate_cards.run(domain, limit=limit, artifact="work-order")
    except Exception as exc:
        return _empty(
            errors=1,
            failures={"error": 1},
            aborted_reason=f"{type(exc).__name__}: {exc}",
            summary=f"generation failed: {type(exc).__name__}: {exc}",
        )
    ids = [f"wo-{domain}-{i + 1}" for i in range(result.cards_generated)]
    breakdown = (
        " [" + ", ".join(f"{k}={v}" for k, v in sorted(result.failures.items())) + "]"
        if result.failures
        else ""
    )
    summary = (
        f"generated {result.cards_generated} work orders, "
        f"enqueued {result.pairs_enqueued} pairs, "
        f"{result.errors} failures{breakdown}"
    )
    if result.aborted_reason:
        summary += f"; ABORTED: {result.aborted_reason}"
    return {
        "work_order_ids": ids,
        "generated": result.cards_generated,
        "enqueued": result.pairs_enqueued,
        "errors": result.errors,
        "failures": dict(result.failures),
        "aborted_reason": result.aborted_reason,
        "unavailable": "",
        "summary": summary,
    }

def gate_verdict(
    *,
    work_order_ids: list[str],
    aborted_reason: str = "",
    unavailable: str = "",
    errors: int = 0,
    generated: int = 0,
) -> tuple[bool, float, str]:
    """(passed, score, rationale): systemic abort, stack unavailable, or zero work orders -> FAIL; otherwise pass with score = success ratio (pair judging happens in the judge UI / drain_llm_queue)."""
    if aborted_reason:
        return False, 0.0, f"generation aborted systemically: {aborted_reason}"
    if unavailable:
        return False, 0.0, unavailable
    if not work_order_ids:
        return False, 0.0, "no work orders generated — nothing to release"
    total = generated + errors
    score = round(generated / total, 3) if total else 1.0
    rationale = (
        f"{generated} work orders generated ({errors} item failures); "
        "pairs enqueued for tournament judging in the judge UI"
    )
    return True, score, rationale
