"""bin/review_rules.py, the developer-opinion learning loop (docs/reviews/bugsweep-product-model.md section 4.3). All rules/quotes/authors are INVENTED, mirroring only the shape of the mined bar."""
from __future__ import annotations

import json
import sqlite3

import pytest

from bin.approvals import ApprovalDenied

@pytest.fixture
def rules(tmp_data_home):
    from bin import review_rules as mod

    mod.init()
    return mod

@pytest.fixture
def raw(tmp_data_home):
    """Raw connection for asserting stored values / firing triggers."""
    conn = sqlite3.connect(str(tmp_data_home / "judgements.db"))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    yield conn
    conn.close()

def _evidence(n: int = 2) -> list[dict]:
    return [
        {
            "quote": f"invented reviewer comment #{i}",
            "author": f"reviewer-{i}",
            "link": f"https://forge.example/pr/{100 + i}",
            "occurred_at": "2026-03-01",
            "enforcement": "blocking" if i % 2 == 0 else "nit",
            "verified_verbatim": True,
        }
        for i in range(n)
    ]

def _proposal(rules, **overrides) -> int:
    kwargs = dict(
        category="nullability",
        rule_text="Never use the null-forgiving operator on locals.",
        evidence=_evidence(),
        sub_forms=["nullable-local", "null-forgiving-bang"],
        approx_frequency=17,
        window="2026-02-16..2026-08-16",
        blocking_class="B",
        written_status="partial",
        doc_pointer="CLAUDE.md:133",
        top_enforcers=["reviewer-0", "reviewer-1"],
        mechanization={
            "kind": "regex",
            "pattern_or_sketch": r"!\\s*;",
            "fp_risk": "low",
            "ship_severity": "warn",
        },
        application_targets=["campaign-skill:review-stage"],
    )
    kwargs.update(overrides)
    return rules.create_proposal(**kwargs)

def _policy(catalog, approvers=("changeme",), scope="rule:*", name="rule-gate"):
    return catalog.create_policy(
        name=name, kind="approval", rule={"approvers": list(approvers), "scope": scope}
    )

def _evaluated(rules, **overrides) -> int:
    pid = _proposal(rules, **overrides)
    rules.record_evaluation(pid, evaluated_by="r", result="ok")
    return pid

class TestCreateProposal:
    def test_round_trip(self, rules):
        pid = _proposal(rules)
        p = rules.get_proposal(pid)
        assert p["status"] == "draft"
        assert p["category"] == "nullability"
        assert p["blocking_class"] == "B"
        assert p["approx_frequency"] == 17
        assert p["sub_forms"] == ["nullable-local", "null-forgiving-bang"]
        assert p["top_enforcers"] == ["reviewer-0", "reviewer-1"]
        assert len(p["evidence"]) == 2
        assert p["evidence"][0]["author"] == "reviewer-0"
        assert p["mechanization"]["kind"] == "regex"
        assert p["application_targets"] == ["campaign-skill:review-stage"]

    def test_list_filters_by_status_and_category(self, rules):
        a = _proposal(rules, category="nullability")
        b = _proposal(rules, category="perf-alloc")
        rules.record_evaluation(b, evaluated_by="retro-24", result="7 hits")
        assert [p["id"] for p in rules.list_proposals(status="draft")] == [a]
        assert [p["id"] for p in rules.list_proposals(category="perf-alloc")] == [b]
        assert len(rules.list_proposals()) == 2
        with pytest.raises(ValueError, match="unknown status"):
            rules.list_proposals(status="shipped")

class TestLifecycle:
    def test_record_evaluation_draft_to_evaluated(self, rules):
        pid = _proposal(rules)
        rules.record_evaluation(
            pid, evaluated_by="retro-24-diffs",
            result="retro-applied to 24 diffs: 7 BLOCK hits, 0 FPs",
        )
        p = rules.get_proposal(pid)
        assert p["status"] == "evaluated"
        assert p["evaluated_by"] == "retro-24-diffs"
        assert "7 BLOCK hits" in p["evaluation_result"]

    def test_promote_rejected_fails(self, rules, catalog):
        _policy(catalog)
        pid = _proposal(rules)
        rules.reject(pid, reason="not a real rule")
        with pytest.raises(ValueError, match="evaluated"):
            rules.promote(pid, principal="changeme", name="no-null-bang")

    def test_rejected_is_sticky(self, rules):
        pid = _proposal(rules)
        rules.reject(pid, reason="first reason")
        rules.reject(pid, reason="second reason")
        assert rules.get_proposal(pid)["evaluation_result"] == "first reason"

    def test_versioned_is_sticky_against_reject(self, rules, catalog):
        _policy(catalog)
        pid = _evaluated(rules)
        rules.promote(pid, principal="changeme", name="no-null-bang")
        rules.reject(pid, reason="too late")
        assert rules.get_proposal(pid)["status"] == "versioned"

    def test_promote_versioned_again_fails(self, rules, catalog):
        _policy(catalog)
        pid = _evaluated(rules)
        rules.promote(pid, principal="changeme", name="no-null-bang")
        with pytest.raises(ValueError, match="evaluated"):
            rules.promote(pid, principal="changeme", name="no-null-bang")

    def test_missing_proposal_raises_lookup(self, rules):
        with pytest.raises(LookupError):
            rules.get_proposal(999)
        with pytest.raises(LookupError):
            rules.record_evaluation(999, evaluated_by="r", result="x")
        with pytest.raises(LookupError):
            rules.reject(999, reason="gone")

class TestPromotionGate:
    def test_out_of_scope_policy_denied(self, rules, catalog):
        _policy(catalog, scope="release:*")
        pid = _evaluated(rules)
        with pytest.raises(ApprovalDenied):
            rules.promote(pid, principal="changeme", name="no-null-bang")

    def test_dissent_and_conflicts_survive_promotion_verbatim(
        self, rules, catalog, raw
    ):
        _policy(catalog)
        dissent = [
            {
                "author": "reviewer-9",
                "position": "demanded evidence for the invented ban",
                "link": None,
                "resolution": "open",
            }
        ]
        conflicts = ["guide-says-interpolate vs bar-blocks-in-hot-paths"]
        pid = _evaluated(rules, dissent=dissent, conflicts_with=conflicts)
        rules.promote(pid, principal="changeme", name="no-null-bang")
        assert rules.get_rule("no-null-bang", 1)["dissent"] == dissent
        p = rules.get_proposal(pid)
        assert p["dissent"] == dissent
        assert p["conflicts_with"] == conflicts
        stored = raw.execute(
            "SELECT dissent FROM review_rule WHERE name='no-null-bang'"
        ).fetchone()[0]
        assert json.loads(stored) == dissent

class TestVersioning:
    def test_auto_increment_and_supersedes_chain(self, rules, catalog):
        _policy(catalog)
        p1 = _evaluated(rules)
        out1 = rules.promote(p1, principal="changeme", name="no-null-bang")
        assert out1["version"] == 1

        p2 = _proposal(rules, rule_text="Never use ! on locals; scoped to src/.")
        rules.record_evaluation(p2, evaluated_by="r2", result="ok")
        out2 = rules.promote(
            p2, principal="changeme", name="no-null-bang",
            supersedes="no-null-bang:v1",
        )
        assert out2["version"] == 2

        hist = rules.rule_history("no-null-bang")
        assert [h["version"] for h in hist] == [1, 2]
        assert hist[0]["supersedes"] is None
        assert hist[1]["supersedes"] == "no-null-bang:v1"
        assert rules.get_rule("no-null-bang", 1)["rule_text"].startswith("Never use the")

    def test_explicit_duplicate_version_raises(self, rules, catalog):
        _policy(catalog)
        p1 = _evaluated(rules)
        rules.promote(p1, principal="changeme", name="no-null-bang", version=1)
        p2 = _evaluated(rules)
        with pytest.raises(ValueError, match="already exists"):
            rules.promote(p2, principal="changeme", name="no-null-bang", version=1)

    def test_active_rules_picks_latest_per_name(self, rules, catalog):
        _policy(catalog)
        for name, versions in (("rule-a", 2), ("rule-b", 1)):
            for _ in range(versions):
                rules.promote(_evaluated(rules), principal="changeme", name=name)
        active = rules.active_rules()
        assert [(r["name"], r["version"]) for r in active] == [
            ("rule-a", 2), ("rule-b", 1),
        ]

    def test_rule_history_unknown_name_raises(self, rules):
        with pytest.raises(LookupError):
            rules.rule_history("never-promoted")

class TestCli:
    def test_cli_round_trip(self, rules, catalog, tmp_path, capsys):
        _policy(catalog)
        assert rules.main(["init"]) == 0
        f = tmp_path / "proposal.json"
        f.write_text(json.dumps({
            "category": "perf-alloc",
            "rule_text": "No LINQ in hot paths.",
            "evidence": _evidence(),
        }))
        assert rules.main(["create-proposal", "--from-json", str(f)]) == 0
        out = capsys.readouterr().out
        pid = json.loads(out[out.rindex("{"):])["id"]
        rules.record_evaluation(pid, evaluated_by="r", result="ok")
        assert rules.main(["list", "--status", "evaluated"]) == 0
        assert rules.main([
            "promote", "--id", str(pid), "--principal", "changeme",
            "--name", "no-linq-hot",
        ]) == 0
        capsys.readouterr()
        assert rules.main(["history", "--name", "no-linq-hot"]) == 0
        out = capsys.readouterr().out
        hist = json.loads(out)
        assert hist[0]["name"] == "no-linq-hot"
        assert hist[0]["version"] == 1
