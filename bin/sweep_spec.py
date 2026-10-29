"""SweepSpec: the declared, versioned configuration of a review sweep
(docs/design/sweeps.md).

Frozen and content-addressed; bin/campaigns.py stores ``spec_json``/``spec_digest`` on
the campaign row at creation. Round discipline: ``rounds.max`` caps rounds,
``rounds.batching`` requires every lens to report before a round closes,
``rounds.convergence`` names the criterion; bin/campaigns.py enforces all three.
"""
from __future__ import annotations

from typing import Literal

import pydantic

from bin.landscape.canonical import canonical_json, content_digest

SWEEP_KINDS = ("bugsweep", "perfsweep", "featuresweep", "slopsweep")

CONVERGENCE_CRITERIA = ("no_new_confirmed_findings", "all_findings_settled")

class _Frozen(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(frozen=True, extra="forbid")

def _stripped(*fields: str, message: str):
    def check(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError(message)
        return v
    return pydantic.field_validator(*fields)(check)

def _at_least_one(field: str, message: str):
    def check(cls, v: int) -> int:
        if v < 1:
            raise ValueError(message)
        return v
    return pydantic.field_validator(field)(check)

class LensSpec(_Frozen):
    """``prompt_ref`` is a bin/prompts.py reference (``name`` or ``name@label``), never
    inline text."""

    name: str
    prompt_ref: str
    burden: Literal["refute", "confirm"] = "refute"
    _nonempty = _stripped("name", "prompt_ref", message="must be non-empty")

class HumanPanelSpec(_Frozen):
    """Which EvalTemplate rubric feeds the wheel and whether a human verdict is required
    for quorum."""

    rubric: str = ""
    judgement_kind: Literal["pair", "single"] = "single"
    required: bool = True

class PanelSpec(_Frozen):
    lenses: tuple[LensSpec, ...]
    human: HumanPanelSpec | None = None
    quorum: Literal["all_lenses", "all_lenses_and_human"] = "all_lenses"

    @pydantic.field_validator("lenses")
    @classmethod
    def _at_least_one(cls, v: tuple) -> tuple:
        if not v:
            raise ValueError("panel.lenses must name at least one lens")
        names = [lens.name for lens in v]
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate lens names: {names}")
        return v

    @pydantic.model_validator(mode="after")
    def _quorum_needs_human(self) -> PanelSpec:
        if self.quorum == "all_lenses_and_human" and self.human is None:
            raise ValueError("quorum 'all_lenses_and_human' requires panel.human")
        return self

class RoundsSpec(_Frozen):
    """``repair_max_cycles_per_finding`` is PER-REFUTE depth (1 = one repair per REFUTE,
    unique-index backstopped; 0 = no repairs); total repairs are bounded by ``max`` x panel
    size."""

    max: int = 3
    batching: Literal["required", "none"] = "required"
    convergence: Literal["no_new_confirmed_findings", "all_findings_settled"] = (
        "no_new_confirmed_findings"
    )
    repair_max_cycles_per_finding: int = 1
    _positive = _at_least_one("max", "rounds.max must be >= 1")

    @pydantic.field_validator("repair_max_cycles_per_finding")
    @classmethod
    def _zero_or_one(cls, v: int) -> int:
        if v not in (0, 1):
            raise ValueError(
                "repair_max_cycles_per_finding must be 0 or 1 "
                "(the one-repair-cycle rule is a ceiling)"
            )
        return v

class PerfBudget(_Frozen):
    """``measured`` vs ``budget``; 'max' passes when measured <= budget, 'min' when >=."""

    metric: str
    budget: float = pydantic.Field(allow_inf_nan=False)
    direction: Literal["max", "min"] = "max"
    _nonempty = _stripped("metric", message="metric must be non-empty")

class ValidationSpec(_Frozen):
    mode: Literal["red_green", "perf_budget", "rubric_only"] = "red_green"
    perf_budgets: tuple[PerfBudget, ...] = ()

    @pydantic.model_validator(mode="after")
    def _budgets_iff_perf(self) -> ValidationSpec:
        if self.mode == "perf_budget" and not self.perf_budgets:
            raise ValueError("validation.mode 'perf_budget' requires perf_budgets")
        if self.mode != "perf_budget" and self.perf_budgets:
            raise ValueError("perf_budgets are only valid with mode 'perf_budget'")
        return self

class CorpusSourceSpec(_Frozen):
    """Intake adapter kind + config; the name is validated at ingest
    (bin/campaign_intake.py), not here."""

    adapter: str
    config: dict = pydantic.Field(default_factory=dict)
    _nonempty = _stripped("adapter", message="adapter must be non-empty")

class IntakeSpec(_Frozen):
    max_candidates: int = 30
    rationale_required: bool = True
    _positive = _at_least_one("max_candidates", "intake.max_candidates must be >= 1")

class PublishSpec(_Frozen):
    gate: Literal["human", "none"] = "human"
    granularity: Literal["branch-per-finding", "pr-per-finding", "report-only"] = (
        "branch-per-finding"
    )


class RunnerSpec(_Frozen):
    """Absent = manual. ``driver`` names the runtime, ``parallel`` caps lens workers per
    round, ``model`` pins the model; the runner never owns convergence."""

    driver: Literal["opencode", "claude-workflow"]
    model: str = ""
    parallel: int = 4
    _positive = _at_least_one("parallel", "runner.parallel must be >= 1")

class SweepSpec(_Frozen):
    kind: Literal["bugsweep", "perfsweep", "featuresweep", "slopsweep"]
    corpus: tuple[CorpusSourceSpec, ...] = ()
    intake: IntakeSpec = IntakeSpec()
    panel: PanelSpec
    rounds: RoundsSpec = RoundsSpec()
    validation: ValidationSpec = ValidationSpec()
    publish: PublishSpec = PublishSpec()
    runner: RunnerSpec | None = None

    @pydantic.model_validator(mode="after")
    def _kind_validation_fit(self) -> SweepSpec:
        if self.kind == "perfsweep" and self.validation.mode != "perf_budget":
            raise ValueError("perfsweep requires validation.mode 'perf_budget'")
        if self.kind == "slopsweep" and self.validation.mode == "red_green":
            raise ValueError(
                "slopsweep judges artifacts, not patches — validation.mode "
                "must be 'rubric_only' (or 'perf_budget')"
            )
        return self

    def canonical(self) -> str:
        return canonical_json(self.model_dump(mode="json"))

    def digest(self) -> str:
        return content_digest(self.model_dump(mode="json"))

def validate_spec(payload: dict) -> SweepSpec:
    """pydantic.ValidationError with field paths; a malformed spec fails at creation."""
    return SweepSpec.model_validate(payload)
