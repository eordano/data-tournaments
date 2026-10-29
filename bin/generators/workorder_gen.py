"""DSPy program: WorkOrderDraft extraction, subclassing CardGen for its failure taxonomy;
provenance is stamped later by ``bin.workorder.finalize_work_order`` (the draft schema
has no such fields)."""
from __future__ import annotations

import dspy

from bin.generators.card_gen import CardGen
from bin.workorder import WorkOrderDraft

WORK_ORDER_CONTRACT = (
    "Output contract: emit the machine-parseable `work_orders` payload "
    "immediately, before any prose, analysis, or explanation. Keep the "
    "payload bounded: at most 3 work orders per corpus item; only findings "
    "worth a real engineering work order. Each work order needs: title "
    "(\u2264120 chars, specific), goal (what outcome and why it matters), "
    "plan (numbered implementation steps), work_type (bug-fix | feature | "
    "change-request | refactor | investigation), priority (P0..P3) with "
    "priority_rationale, evidence (concrete code locations / behaviors from "
    "the corpus item), files (enforced repository-relative write scope), "
    "acceptance_criteria, and risks. If nothing warrants a work order, emit "
    "an empty list. Never invent links, requesters, reviewers, commits, or "
    "dates — those are supplied by the system. Any commentary must come "
    "after the payload, never before it. For a bug or requested behavior change, "
    "keep implementation and regression verification in the same work order. "
    "The files list is an enforced allowlist, not a navigation hint: include "
    "both production paths and the test paths needed for the planned regression. "
    "Use exact paths or narrowly bounded directory/glob rules supported by the "
    "repository evidence, including required test metadata. Do not invent paths "
    "or grant repository-wide access. If the corpus does not establish the test "
    "location, record that scope must be grounded before execution instead of "
    "promising a test the declared scope cannot permit; "
    "use investigation only when the requested deliverable is genuinely findings. "
    "Missing reproduction or uncertain ownership is a step/blocker within a fix, "
    "not permission to replace the requested fix with a report. Never claim "
    "compilation or source searches establish behavioral correctness."

)

class WorkOrderGenSig(dspy.Signature):
    """Extract zero or more engineering work orders from a corpus item.

    A work order is a self-contained, actionable unit of engineering work:
    a goal worth pursuing, evidence grounding it, and a concrete
    implementation plan. Return an empty list when the corpus item warrants
    no work.
    """

    corpus_text: str = dspy.InputField(desc="The corpus item to analyze.")
    work_orders: list[WorkOrderDraft] = dspy.OutputField(
        desc=(
            "Zero to three WorkOrderDraft objects. Prefer one well-grounded "
            "work order over several thin ones."
        )
    )

class WorkOrderGen(CardGen):
    """WorkOrder-producing generator with CardGen's hardened failure paths."""

    signature_cls = WorkOrderGenSig
    item_model = WorkOrderDraft
    output_field = "work_orders"
    contract = WORK_ORDER_CONTRACT
