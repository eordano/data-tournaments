"""Sweeps layer: SweepSpec validation/digests, campaign spec freezing, round lifecycle (cap, batching, convergence), spec-driven repair policy, perf budgets, the foundry_stories adapter, old-DB migration. All slugs/specs are INVENTED; fixture stories mirror only the shape of catalyrst story.md files."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pydantic
import pytest

from bin import campaign_intake, enact_workflow, lenses, sweep_spec
from bin.landscape.adapters import get_adapter
from bin.landscape.adapters.foundry_stories import FoundryStoryError

FIXTURES = Path(__file__).parent / "fixtures"
STORIES_ROOT = FIXTURES / "stories"

@pytest.fixture
def campaigns(tmp_data_home):
    from bin import campaigns as mod

    mod.init()
    return mod

@pytest.fixture
def project(campaigns, catalog):
    catalog.create_project(name="widget-engine")
    return "widget-engine"

def _spec_dict(**over) -> dict:
    spec = {
        "kind": "bugsweep",
        "panel": {
            "lenses": [
                {"name": "root-cause", "prompt_ref": "lens:root-cause"},
                {"name": "lifecycle", "prompt_ref": "lens:lifecycle-regression"},
            ]
        },
        "rounds": {"max": 2},
    }
    spec.update(over)
    return spec

@pytest.fixture
def sweep(campaigns, project):
    campaigns.create_campaign(
        project=project,
        name="sweep-test",
        kind="bugsweep",
        base_commit="deadbeef",
        spec=_spec_dict(),
    )
    return "sweep-test"

@pytest.fixture
def finding(campaigns, sweep):
    campaigns.create_finding(campaign=sweep, slug="widget-crash")
    return "widget-crash"

def _round(campaigns, sweep, finding, root_cause="CONFIRM", lifecycle="REFUTE") -> dict:
    campaigns.open_round(sweep)
    campaigns.add_lens_verdict(sweep, finding, lens="root-cause", verdict=root_cause)
    campaigns.add_lens_verdict(sweep, finding, lens="lifecycle", verdict=lifecycle)
    return campaigns.close_round(sweep)

def _story_spec(root, prompt_ref="lens:x", **over) -> dict:
    return {
        "kind": "featuresweep",
        "corpus": [{"adapter": "foundry_stories", "config": {"root": str(root)}}],
        "panel": {"lenses": [{"name": "spec-honesty", "prompt_ref": prompt_ref}]},
        "validation": {"mode": "rubric_only"},
        **over,
    }

def _spec_with_runner() -> dict:
    spec = _spec_dict()
    spec["runner"] = {"driver": "opencode", "model": "anthropic/claude-sonnet-5", "parallel": 3}
    return spec

class TestSweepSpec:
    def test_digest_is_canonical(self):

        a = sweep_spec.validate_spec(_spec_dict())
        b = sweep_spec.validate_spec(dict(reversed(list(_spec_dict().items()))))
        assert a.digest() == b.digest()

    def test_perf_budgets_only_with_perf_mode(self):

        with pytest.raises(pydantic.ValidationError, match="only valid"):
            sweep_spec.validate_spec(
                _spec_dict(
                    validation={
                        "mode": "red_green",
                        "perf_budgets": [{"metric": "m", "budget": 1}],
                    }
                )
            )

    def test_repair_cycles_capped_at_one(self):

        with pytest.raises(pydantic.ValidationError, match="0 or 1"):
            sweep_spec.validate_spec(
                _spec_dict(rounds={"repair_max_cycles_per_finding": 2})
            )

    def test_slopsweep_rejects_red_green(self):

        with pytest.raises(pydantic.ValidationError, match="rubric_only"):
            sweep_spec.validate_spec(
                _spec_dict(kind="slopsweep", validation={"mode": "red_green"})
            )

class TestCampaignSpec:
    def test_kind_mismatch_rejected(self, campaigns, project):
        with pytest.raises(ValueError, match="does not match spec.kind"):
            campaigns.create_campaign(
                project=project,
                name="mismatch",
                kind="perfsweep",
                spec=_spec_dict(),
            )

    def test_new_kinds_accepted(self, campaigns, project):
        campaigns.create_campaign(project=project, name="ps", kind="perfsweep")
        assert campaigns.get_campaign("ps")["kind"] == "perfsweep"

    def test_speclless_campaign_has_no_spec(self, campaigns, project):
        campaigns.create_campaign(project=project, name="plain", kind="bugsweep")
        assert campaigns.get_sweep_spec("plain") is None

class TestRounds:
    def test_open_close_converged(self, campaigns, sweep, finding):
        rnd = campaigns.open_round(sweep)
        assert rnd["round_no"] == 1
        campaigns.add_lens_verdict(
            sweep, finding, lens="root-cause", verdict="REFUTE", rationale="r"
        )
        campaigns.add_lens_verdict(
            sweep, finding, lens="lifecycle", verdict="REFUTE", rationale="r"
        )
        out = campaigns.close_round(sweep)
        assert out["outcome"] == "converged"
        assert out["summary"]["per_lens"]["root-cause"]["REFUTE"] == 1

    def test_confirm_means_not_converged(self, campaigns, sweep, finding):
        assert _round(campaigns, sweep, finding)["outcome"] == "not_converged"

    def test_batching_required_blocks_partial_close(
        self, campaigns, sweep, finding
    ):
        campaigns.open_round(sweep)
        campaigns.add_lens_verdict(
            sweep, finding, lens="root-cause", verdict="CONFIRM"
        )
        with pytest.raises(ValueError, match="no verdict from lens.*lifecycle"):
            campaigns.close_round(sweep)

    def test_spec_campaign_refuses_verdicts_outside_round(
        self, campaigns, sweep, finding
    ):
        with pytest.raises(ValueError, match="no open round"):
            campaigns.add_lens_verdict(
                sweep, finding, lens="root-cause", verdict="CONFIRM"
            )

    def test_verdicts_attach_to_open_round(self, campaigns, sweep, finding):
        campaigns.open_round(sweep)
        campaigns.add_lens_verdict(
            sweep, finding, lens="root-cause", verdict="REFUTE"
        )
        f = campaigns.get_finding(sweep, finding)
        rid = campaigns.current_open_round(sweep)["id"]
        assert f["lens_verdicts"][0]["round_id"] == rid

    def test_all_findings_settled_criterion(self, campaigns, project):
        campaigns.create_campaign(
            project=project,
            name="settled",
            kind="bugsweep",
            spec=_spec_dict(
                rounds={"max": 3, "convergence": "all_findings_settled"},
                panel={"lenses": [{"name": "l1", "prompt_ref": "lens:x"}]},
            ),
        )
        campaigns.create_finding(campaign="settled", slug="a")
        campaigns.open_round("settled")
        campaigns.add_lens_verdict("settled", "a", lens="l1", verdict="REFUTE")
        assert campaigns.close_round("settled")["outcome"] == "not_converged"
        campaigns.set_finding_state(
            "settled", "a", "no_go", no_go_reason="by-design"
        )
        campaigns.open_round("settled")
        campaigns.add_lens_verdict("settled", "a", lens="l1", verdict="REFUTE")
        assert campaigns.close_round("settled")["outcome"] == "converged"

    def test_repairs_forbidden_when_spec_says_zero(self, campaigns, project):
        campaigns.create_campaign(
            project=project,
            name="norepair",
            kind="bugsweep",
            spec=_spec_dict(
                rounds={"max": 1, "repair_max_cycles_per_finding": 0},
                panel={"lenses": [{"name": "l1", "prompt_ref": "lens:x"}]},
            ),
        )
        campaigns.create_finding(campaign="norepair", slug="a")
        campaigns.open_round("norepair")
        vid = campaigns.add_lens_verdict(
            "norepair", "a", lens="l1", verdict="REFUTE"
        )
        with pytest.raises(ValueError, match="forbids repairs"):
            campaigns.add_lens_verdict(
                "norepair", "a", lens="l1", verdict="CONFIRM", repair_of=vid
            )

    def test_metrics_rollup(self, campaigns, sweep, finding):
        campaigns.open_round(sweep)
        vid = campaigns.add_lens_verdict(
            sweep, finding, lens="root-cause", verdict="REFUTE"
        )
        campaigns.add_lens_verdict(
            sweep, finding, lens="root-cause", verdict="CONFIRM", repair_of=vid
        )
        campaigns.add_lens_verdict(
            sweep, finding, lens="lifecycle", verdict="CONFIRM"
        )
        campaigns.close_round(sweep)
        m = campaigns.sweep_metrics(sweep)
        assert m["rounds_run"] == 1
        assert m["converged_at_round"] is None
        assert m["per_lens"]["root-cause"]["repair_rate"] == 1.0
        assert m["per_lens"]["lifecycle"]["refute_rate"] == 0.0

class TestPerfBudgets:
    def test_min_direction(self, campaigns):
        assert campaigns.perf_within_budget(
            {"metric": "fps", "measured": 60, "budget": 30, "direction": "min"}
        )
        assert not campaigns.perf_within_budget(
            {"metric": "fps", "measured": 20, "budget": 30, "direction": "min"}
        )

class TestFoundryStories:
    def test_surface_filter(self, tmp_data_home):

        refs = get_adapter("foundry_stories").collect(
            {"root": str(STORIES_ROOT), "surfaces": ["landings"]}, why="t"
        )
        assert [r.canonical_uri for r in refs] == [
            "story:landings/home#landings-home"
        ]

    def test_deterministic_digests(self, tmp_data_home):

        a = get_adapter("foundry_stories").collect({"root": str(STORIES_ROOT)}, why="t")
        b = get_adapter("foundry_stories").collect({"root": str(STORIES_ROOT)}, why="t")
        assert [r.digest for r in a] == [r.digest for r in b]

    def test_bad_frontmatter_raises(self, tmp_data_home, tmp_path):

        bad = tmp_path / "s" / "x" / "story.md"
        bad.parent.mkdir(parents=True)
        bad.write_text("no frontmatter here\n")
        with pytest.raises(FoundryStoryError, match="no YAML frontmatter"):
            get_adapter("foundry_stories").collect(
                {"root": str(tmp_path)}, why="t"
            )

class TestIngestFromSpec:
    def test_ingest_from_spec_foundry(self, campaigns, catalog, project):

        campaigns.create_campaign(
            project=project, name="story-sweep", kind="featuresweep",
            spec=_story_spec(STORIES_ROOT, "lens:spec-honesty", intake={"max_candidates": 1}),
        )
        out = campaign_intake.ingest_from_spec("story-sweep")
        assert len(out["created"]) == 1
        assert out["truncated"] is True
        assert out["evidence_count"] == 2

class TestLenses:
    def test_resolve_panel(self, tmp_data_home, monkeypatch):
        monkeypatch.setenv("PROMPT_BACKEND", "local")

        lenses.ensure_default_lenses()
        spec = sweep_spec.validate_spec(
            _spec_dict(
                panel={
                    "lenses": [
                        {"name": "slop", "prompt_ref": "lens:slop"},
                    ]
                }
            )
        )
        panel = lenses.resolve_panel(spec)
        assert set(panel) == {"slop"}

class TestMigration:
    def test_old_campaign_table_upgraded(self, tmp_data_home):
        db = tmp_data_home / "judgements.db"
        conn = sqlite3.connect(str(db))
        conn.executescript(
            """
            CREATE TABLE project (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              name TEXT NOT NULL UNIQUE,
              status TEXT NOT NULL DEFAULT 'active'
            );
            INSERT INTO project(name) VALUES ('widget-engine');
            CREATE TABLE campaign (
              id           INTEGER PRIMARY KEY AUTOINCREMENT,
              project_id   INTEGER NOT NULL REFERENCES project(id),
              name         TEXT NOT NULL UNIQUE,
              kind         TEXT NOT NULL CHECK (kind IN ('bugsweep','release')),
              objective    TEXT NOT NULL DEFAULT '',
              time_window  TEXT NOT NULL DEFAULT '',
              status       TEXT NOT NULL DEFAULT 'active'
                           CHECK (status IN ('active','closed')),
              base_commit  TEXT NOT NULL DEFAULT '',
              created_at   TEXT NOT NULL DEFAULT (datetime('now'))
            );
            INSERT INTO campaign(project_id, name, kind)
              VALUES (1, 'old-sweep', 'bugsweep');
            """
        )
        conn.commit()
        conn.close()

        from bin import campaigns

        campaigns.init()
        old = campaigns.get_campaign("old-sweep")
        assert old["kind"] == "bugsweep"
        assert old["spec_json"] == ""
        campaigns.create_campaign(
            project="widget-engine", name="new-perf", kind="perfsweep"
        )
        assert campaigns.get_campaign("new-perf")["kind"] == "perfsweep"

class TestDispositions:
    @pytest.fixture(autouse=True)
    def operator_identity(self, monkeypatch):
        monkeypatch.setenv("DT_OPERATOR", "sweep-operator")

    def test_close_blocked_until_disposed(self, campaigns, sweep, finding):
        for _ in range(2):
            _round(campaigns, sweep, finding)
        with pytest.raises(ValueError, match="human tie-break required"):
            campaigns.close_campaign(sweep)
        campaigns.dispose_finding(
            sweep, finding, decision="ship_anyway", rationale="known cosmetic"
        )
        campaigns.close_campaign(sweep)
        assert campaigns.get_campaign(sweep)["status"] == "closed"

    def test_converged_campaign_closes_without_dispositions(
        self, campaigns, sweep, finding
    ):
        _round(campaigns, sweep, finding, root_cause="REFUTE")
        campaigns.close_campaign(sweep)
        assert campaigns.get_campaign(sweep)["status"] == "closed"

    def test_no_go_disposition_moves_state(self, campaigns, sweep, finding):
        campaigns.dispose_finding(
            sweep,
            finding,
            decision="no_go",
            rationale="signal was stale",
            no_go_reason="stale-signal",
        )
        f = campaigns.get_finding(sweep, finding)
        assert f["state"] == "no_go"
        assert campaigns.campaign_dispositions(sweep)[finding]["decision"] == "no_go"

    def test_no_go_reason_only_with_no_go(self, campaigns, sweep, finding):
        with pytest.raises(ValueError, match="only valid"):
            campaigns.dispose_finding(
                sweep,
                finding,
                decision="ship_anyway",
                rationale="r",
                no_go_reason="by-design",
            )

    def test_latest_disposition_wins(self, campaigns, sweep, finding):
        campaigns.dispose_finding(
            sweep, finding, decision="needs_fix", rationale="first look"
        )
        campaigns.dispose_finding(
            sweep, finding, decision="ship_anyway", rationale="second look"
        )
        assert (
            campaigns.campaign_dispositions(sweep)[finding]["decision"]
            == "ship_anyway"
        )

class TestAdversarialFixes:
    """Regression pins from the double-adversarial verification."""

    def test_off_panel_lens_rejected(self, campaigns, sweep, finding):
        campaigns.open_round(sweep)
        with pytest.raises(ValueError, match="not in the sweep panel"):
            campaigns.add_lens_verdict(
                sweep, finding, lens="not-a-lens", verdict="CONFIRM"
            )

    def test_surfaces_string_rejected(self, tmp_data_home):

        with pytest.raises(FoundryStoryError, match="list of directory names"):
            get_adapter("foundry_stories").collect(
                {"root": str(STORIES_ROOT), "surfaces": "foundry"}, why="t"
            )

    def test_unknown_surface_rejected(self, tmp_data_home):

        with pytest.raises(FoundryStoryError, match="foundries.*match no story"):
            get_adapter("foundry_stories").collect(
                {"root": str(STORIES_ROOT), "surfaces": ["foundries"]}, why="t"
            )

    def test_nan_budget_rejected(self):

        with pytest.raises(pydantic.ValidationError):
            sweep_spec.validate_spec(
                _spec_dict(
                    kind="perfsweep",
                    validation={
                        "mode": "perf_budget",
                        "perf_budgets": [
                            {"metric": "m", "budget": float("nan")}
                        ],
                    },
                )
            )

class TestValidateSpecCli:
    def test_validate_spec_prints_digest(self, campaigns, tmp_path, capsys):
        path = tmp_path / "spec.json"
        path.write_text(json.dumps(_spec_dict()))
        assert campaigns.main(["validate-spec", "--spec-file", str(path)]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["kind"] == "bugsweep"
        assert len(out["digest"]) == 64

    def test_validate_spec_fails_loudly(self, campaigns, tmp_path):
        path = tmp_path / "bad.json"
        path.write_text(json.dumps({"kind": "bugsweep"}))
        with pytest.raises(Exception):
            campaigns.main(["validate-spec", "--spec-file", str(path)])

class TestEnactWorkflow:
    RUN_DIR = str(FIXTURES / "workflow-run")

    def test_enact_requires_verifiers(self, campaigns, project, tmp_path):

        (tmp_path / "journal.jsonl").write_text(
            json.dumps({"type": "result", "agentId": "x", "result": "just text"})
        )
        with pytest.raises(enact_workflow.EnactError, match="no verifier"):
            enact_workflow.enact(str(tmp_path), project=project, campaign="empty-run")

class TestRunnerSpecAndPack:
    def test_runner_optional_and_validated(self):

        assert sweep_spec.validate_spec(_spec_dict()).runner is None
        s = sweep_spec.validate_spec(_spec_with_runner())
        assert s.runner.driver == "opencode"
        assert s.runner.parallel == 3
        with pytest.raises(pydantic.ValidationError):
            sweep_spec.validate_spec(
                dict(_spec_dict(), runner={"driver": "opencode", "parallel": 0})
            )
        with pytest.raises(pydantic.ValidationError):
            sweep_spec.validate_spec(dict(_spec_dict(), runner={"driver": "cron"}))
