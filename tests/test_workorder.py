import json
import subprocess

import pytest

from bin.workorder import (
    RepoSnapshot,
    WorkOrder,
    WorkOrderDraft,
    canonical_workorder_files,
    capture_repo_snapshot,
    finalize_work_order,
    to_markdown,
    workorder_path_is_allowed,
)
from tests.conftest import hermetic_git_env

def _draft(**overrides):
    base = dict(
        title="divide() crashes on b == 0",
        goal="Guard the division so callers get a defined error.",
        plan="1. Add a zero check\n2. Raise ValueError with context\n3. Add tests",
        work_type="bug-fix",
        priority="P1",
        priority_rationale="crashes any caller on a common input",
        evidence="`return a / b` at math_utils.py:12 has no guard.",
        files=["src/math_utils.py", "tests/test_math_utils.py"],
        acceptance_criteria=["divide(1, 0) raises ValueError", "tests pass"],
        risks=["callers relying on ZeroDivisionError"],
    )
    base.update(overrides)
    return WorkOrderDraft(**base)

def _finalized(draft=None, **overrides):
    """finalize_work_order with throwaway provenance."""
    kwargs = dict(domain="d", created_at="2026-08-27", models=[], repos=[])
    kwargs.update(overrides)
    return finalize_work_order(draft or _draft(), **kwargs)

def test_model_cannot_override_system_provenance():
    draft = WorkOrderDraft(
        title="t", goal="g", plan="p", domain="model-injected-domain", created_at="1999-01-01", models=["model-injected"], requester="model-injected-human", links=["https://model-invented.example"]
    )
    wo = finalize_work_order(
        draft,
        domain="real-domain",
        created_at="2026-08-17T00:00:00Z",
        models=["real/model"],
        repos=[],
        source_ref="a.py",
    )
    assert wo.domain == "real-domain"
    assert wo.created_at == "2026-08-17T00:00:00Z"
    assert wo.models == ["real/model"]
    assert wo.links == []
    assert wo.requester == ""
    assert wo.reviewers == []

def test_unknown_work_type_and_priority_normalize():
    draft = _draft(work_type="epic saga", priority="urgent!!")
    assert draft.work_type == "change-request"
    assert draft.priority == "P2"
    assert _draft(work_type="Feature").work_type == "feature"
    assert _draft(priority="p0").priority == "P0"

def test_workorder_files_are_canonical_write_rules():
    assert canonical_workorder_files([
        "src/main.py", "src/main.py", "test/", "docs/**/*.md"
    ]) == ["src/main.py", "test/", "docs/**/*.md"]
    draft = _draft(files=["src/main.py", "test/"])
    assert draft.files == ["src/main.py", "test/"]

def test_workorder_file_matching_is_slash_aware_and_boundary_safe():
    rules = canonical_workorder_files([
        "src/main.py", "test/", "docs/**/*.md", "config-?.json"
    ])
    assert workorder_path_is_allowed("src/main.py", rules)
    assert not workorder_path_is_allowed("src/main.py.bak", rules)
    assert workorder_path_is_allowed("test/unit/math.spec.py", rules)
    assert not workorder_path_is_allowed("test-escape/math.spec.py", rules)
    assert workorder_path_is_allowed("docs/api.md", rules)
    assert workorder_path_is_allowed("docs/generated/api/report.md", rules)
    assert workorder_path_is_allowed("config-a.json", rules)
    assert not workorder_path_is_allowed("nested/config-a.json", rules)

@pytest.mark.parametrize("rule", [
    "./src/main.py", "../secret", "src/../secret", "/etc/passwd", r"src\\file.py",
    "src/[ab].py", "src/**suffix.py", "src/*/", "src//file.py",
])
def test_workorder_files_refuse_escaping_or_ambiguous_rules(rule):
    with pytest.raises(ValueError):
        canonical_workorder_files([rule])

def test_capture_repo_snapshot_real_git(tmp_path):
    def git(*args):
        subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            check=True,
            capture_output=True,
            env=hermetic_git_env(tmp_path),
        )

    git("init")
    (tmp_path / "f.txt").write_text("hello")
    git("add", "f.txt")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "init")

    snap = capture_repo_snapshot(str(tmp_path))
    assert snap is not None
    assert len(snap.base_commit) == 40
    assert snap.dirty is False

    (tmp_path / "f.txt").write_text("changed")
    snap2 = capture_repo_snapshot(str(tmp_path))
    assert snap2.dirty is True

def test_capture_repo_snapshot_non_repo(tmp_path):
    assert capture_repo_snapshot(str(tmp_path)) is None

def test_workorder_roundtrips_through_json():
    wo = _finalized(
        created_at="2026-08-17", models=["m"],
        repos=[RepoSnapshot(root="/r", base_commit="c" * 40)], source_ref="s.py",
    )
    restored = WorkOrder(**wo.model_dump())
    assert restored == wo
    assert restored.schema_version == 1

def test_derive_links_source_outside_repo_gets_no_permalink(tmp_path):
    from bin.workorder import derive_links

    snap = RepoSnapshot(
        root=str(tmp_path / "repo"),
        remote="git@github.com:org/repo.git",
        base_commit="a" * 40,
    )
    links = derive_links([snap], source_ref="/etc/passwd")
    assert {l.kind for l in links} == {"repository", "commit"}

def test_workorder_link_rejects_non_https():
    from bin.workorder import WorkOrderLink

    with pytest.raises(Exception):
        WorkOrderLink(label="bad", url="javascript:alert(1)")
    with pytest.raises(Exception):
        WorkOrderLink(label="bad", url="http://insecure.example")

def _standing(**overrides):
    from bin.workorder import TournamentStanding

    base = dict(
        points=10,
        played=4,
        rank=2,
        rounds=6,
        pool_id="wave-13",
        pair_keys=["a" * 64, "b" * 64, "c" * 64, "d" * 64],
    )
    base.update(overrides)
    return TournamentStanding(**base)

def test_standing_is_stamped_by_the_system_only():
    wo = _finalized(standing=_standing())
    assert wo.standing is not None
    assert (wo.standing.points, wo.standing.played, wo.standing.rank) == (10, 4, 2)
    assert wo.standing.pool_id == "wave-13"
    assert len(wo.standing.pair_keys) == 4

def test_standing_on_a_draft_cannot_influence_the_work_order():
    draft = WorkOrderDraft(
        title="t", goal="g", plan="p", standing={"points": 99, "played": 33, "rank": 1}
    )
    assert not hasattr(draft, "standing")
    assert _finalized(draft).standing is None
    stamped = _finalized(
        draft, standing=_standing(points=3, played=1, rank=7, pair_keys=["e" * 64]),
    )
    assert stamped.standing.points == 3
    assert stamped.standing.rank == 7

def wo_fields_still_carry_priority(draft) -> bool:
    """The operator views read the object, so the field must stay populated."""
    return draft.priority in ("P0", "P1", "P2", "P3")

def test_standing_never_reaches_the_markdown_a_judge_is_shown():
    """to_markdown is the judge card body; a judge who can see points is comparing standings, not items."""
    ranked = to_markdown(_finalized(domain="code-correctness", standing=_standing()))
    unranked = to_markdown(_finalized(domain="code-correctness"))
    assert ranked == unranked
    assert "Standing" not in ranked
    assert "10 pts" not in ranked
    assert "Priority" not in ranked and "P1" not in ranked, (
        "priority is a self-assessed absolute score and this markdown is the "
        "judge card body; scrubbing the payload key cannot reach a score "
        "written into prose, so it must not be composed here in the first place"
    )
    assert wo_fields_still_carry_priority(_draft())

def test_standing_absent_renders_and_validates_unchanged():
    wo = _finalized()
    md = to_markdown(wo)
    assert "Standing" not in md
    assert "Priority" not in md
    assert wo.priority == "P1", "the field survives; only the rendering drops it"
    assert WorkOrder(**wo.model_dump()) == wo

def test_standing_survives_a_json_roundtrip():
    wo = _finalized(standing=_standing())
    restored = WorkOrder(**json.loads(json.dumps(wo.model_dump())))
    assert restored == wo
    assert restored.standing.pair_keys == wo.standing.pair_keys
