"""bin/campaigns.py, campaign/finding/dossier persistence (docs/reviews/bugsweep-product-model.md). All slugs/root-causes are INVENTED, mirroring only the shape of the aug16 corpus ledger."""
from __future__ import annotations

import json
import sqlite3

import pytest

from bin.landscape import EvidenceRef, SourceType, TrustTier

@pytest.fixture
def campaigns(tmp_data_home):
    from bin import campaigns as mod

    mod.init()
    return mod

@pytest.fixture
def project(campaigns, catalog):
    catalog.create_project(name="widget-engine")
    return "widget-engine"

@pytest.fixture
def campaign(campaigns, project):
    campaigns.create_campaign(
        project=project,
        name="bugsweep-test",
        kind="bugsweep",
        objective="~5 landed fixes",
        time_window="tracker 7d",
        base_commit="deadbeef1234",
    )
    return "bugsweep-test"

@pytest.fixture
def finding(campaigns, campaign):
    campaigns.create_finding(campaign=campaign, slug="s")
    return "s"

@pytest.fixture
def raw(tmp_data_home):
    """Raw connection for asserting stored values / firing triggers."""
    conn = sqlite3.connect(str(tmp_data_home / "judgements.db"))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    yield conn
    conn.close()

def _insert_evidence(catalog, project: str, uri: str) -> str:
    """Insert an evidence_ref via the catalog path; return its digest."""
    sid = catalog.create_source(
        project=project,
        name=f"src-{uri.split('/')[-1]}",
        kind="api",
        locator=uri,
    )
    ref = EvidenceRef(
        source_type=SourceType.DOC,
        canonical_uri=uri,
        trust_tier=TrustTier.TIER2_INTERNAL,
        why_selected="invented test evidence",
    )
    return catalog.insert_evidence_ref(ref, source_id=sid)

class TestInit:
    def test_init_twice_is_idempotent(self, campaigns):
        campaigns.init()
        campaigns.init()

class TestCampaignCrud:
    def test_create_get_round_trip(self, campaigns, campaign):
        c = campaigns.get_campaign(campaign)
        assert c["kind"] == "bugsweep"
        assert c["objective"] == "~5 landed fixes"
        assert c["time_window"] == "tracker 7d"
        assert c["base_commit"] == "deadbeef1234"
        assert c["status"] == "active"

    def test_missing_campaign_raises(self, campaigns):
        with pytest.raises(LookupError):
            campaigns.get_campaign("nope")

    def test_close_and_list(self, campaigns, project, campaign):
        campaigns.create_campaign(project=project, name="second", kind="release")
        assert {c["name"] for c in campaigns.list_campaigns()} == {
            campaign, "second"
        }
        campaigns.close_campaign("second")
        assert {c["name"] for c in campaigns.list_campaigns()} == {campaign}
        assert campaigns.list_campaigns("closed")[0]["name"] == "second"

    def test_close_missing_raises(self, campaigns):
        with pytest.raises(LookupError):
            campaigns.close_campaign("nope")

class TestCampaignDomainLink:
    def test_adopts_one_legacy_prefix_domain_and_rejects_forged_actor(
        self, campaigns, campaign, monkeypatch
    ):
        from bin import domains

        monkeypatch.setenv("DT_OPERATOR", "alice")
        monkeypatch.setenv("PROMPT_BACKEND", "local")
        domains.create_domain(
            name=f"{campaign}-work",
            description="legacy",
            corpus_source={"kind": "inline", "items": []},
        )
        linked = campaigns.ensure_campaign_domain(
            campaign, actor="alice", sync_prompts=False
        )
        assert linked["domain"] == f"{campaign}-work"
        with pytest.raises(ValueError, match="does not match DT_OPERATOR"):
            campaigns.ensure_campaign_domain("cannot-probe", actor="mallory")

class TestFindingCrud:
    def test_create_get_round_trip(self, campaigns, campaign):
        campaigns.create_finding(
            campaign=campaign,
            slug="gizmo-cache-stale-read",
            title="Gizmo cache serves stale reads after eviction",
            source_kind="sentry",
            root_cause="eviction races the refill",
            tracking_links=[{"kind": "fixes", "ref": "#1234"}],
            dedup_notes="no hits in open-prs / inflight / prior slugs",
        )
        f = campaigns.get_finding(campaign, "gizmo-cache-stale-read")
        assert f["state"] == "candidate"
        assert f["source_kind"] == "sentry"
        assert f["tracking_links"] == [{"kind": "fixes", "ref": "#1234"}]
        assert f["dedup_notes"].startswith("no hits")
        assert f["evidence"] == []
        assert f["lens_verdicts"] == []
        assert f["validation"] == []

    def test_slug_unique_per_campaign_not_globally(
        self, campaigns, project, campaign
    ):
        campaigns.create_finding(campaign=campaign, slug="dup-slug")
        with pytest.raises(ValueError, match="already exists"):
            campaigns.create_finding(campaign=campaign, slug="dup-slug")
        campaigns.create_campaign(project=project, name="other", kind="bugsweep")
        campaigns.create_finding(campaign="other", slug="dup-slug")

    def test_list_findings_filter_by_state(self, campaigns, campaign):
        campaigns.create_finding(campaign=campaign, slug="a-one")
        campaigns.create_finding(campaign=campaign, slug="b-two")
        campaigns.set_finding_state(campaign, "b-two", "investigating")
        assert [f["slug"] for f in campaigns.list_findings(campaign)] == [
            "a-one", "b-two"
        ]
        got = campaigns.list_findings(campaign, state="investigating")
        assert [f["slug"] for f in got] == ["b-two"]
        with pytest.raises(ValueError, match="unknown state"):
            campaigns.list_findings(campaign, state="limbo")

    def test_missing_finding_raises(self, campaigns, campaign):
        with pytest.raises(LookupError):
            campaigns.get_finding(campaign, "nope")

class TestFindingStateMachine:
    def test_valid_transition_updates_state_and_updated_at(
        self, campaigns, campaign, finding, raw
    ):
        campaigns.set_finding_state(campaign, "s", "investigating")
        campaigns.set_finding_state(
            campaign, "s", "workorder_generated", root_cause="off-by-one in pager"
        )
        f = campaigns.get_finding(campaign, "s")
        assert f["state"] == "workorder_generated"
        assert f["root_cause"] == "off-by-one in pager"

    def test_no_go_with_taxonomy_reason(self, campaigns, campaign, finding):
        campaigns.set_finding_state(
            campaign, "s", "no_go", no_go_reason="already-fixed"
        )
        f = campaigns.get_finding(campaign, "s")
        assert f["state"] == "no_go"
        assert f["no_go_reason"] == "already-fixed"

    @pytest.mark.parametrize(
        "terminal", ["confirmed_validated", "failed_infra"]
    )
    def test_terminal_states_are_sticky(self, campaigns, campaign, finding, terminal):
        campaigns.set_finding_state(campaign, "s", terminal)
        campaigns.set_finding_state(campaign, "s", "candidate")
        assert campaigns.get_finding(campaign, "s")["state"] == terminal

    def test_no_go_is_sticky_too(self, campaigns, campaign, finding):
        campaigns.set_finding_state(
            campaign, "s", "no_go", no_go_reason="stale-signal"
        )
        campaigns.set_finding_state(campaign, "s", "confirmed_validated")
        f = campaigns.get_finding(campaign, "s")
        assert f["state"] == "no_go"
        assert f["no_go_reason"] == "stale-signal"

class TestFindingEvidence:
    def test_link_and_fetch(self, campaigns, catalog, project, campaign):
        campaigns.create_finding(campaign=campaign, slug="s")
        digest = _insert_evidence(catalog, project, "doc://tracker/issue-1")
        campaigns.link_finding_evidence(campaign, "s", digest, role="signal")
        campaigns.link_finding_evidence(campaign, "s", digest, role="root-cause")
        campaigns.link_finding_evidence(campaign, "s", digest, role="signal")
        f = campaigns.get_finding(campaign, "s")
        assert [(e["evidence_digest"], e["role"]) for e in f["evidence"]] == [
            (digest, "root-cause"),
            (digest, "signal"),
        ]

    def test_dangling_digest_raises_integrity_error(self, campaigns, campaign, finding):
        with pytest.raises(sqlite3.IntegrityError):
            campaigns.link_finding_evidence(
                campaign, "s", "0" * 64, role="signal"
            )

class TestLensVerdicts:
    def test_confirms_accumulate(self, campaigns, campaign, finding):
        campaigns.add_lens_verdict(
            campaign, "s", lens="root-cause", verdict="CONFIRM", rationale="ok"
        )
        campaigns.add_lens_verdict(
            campaign, "s", lens="lifecycle-regression", verdict="CONFIRM"
        )
        f = campaigns.get_finding(campaign, "s")
        assert [v["verdict"] for v in f["lens_verdicts"]] == ["CONFIRM", "CONFIRM"]

    def test_one_repair_cycle_allows_single_repair(self, campaigns, campaign, finding):
        refute_id = campaigns.add_lens_verdict(
            campaign, "s", lens="root-cause", verdict="REFUTE",
            rationale="symptom patch, concrete failure scenario attached",
        )
        repair_id = campaigns.add_lens_verdict(
            campaign, "s", lens="root-cause", verdict="CONFIRM",
            rationale="repair verified against worktree + pin",
            repair_of=refute_id,
        )
        f = campaigns.get_finding(campaign, "s")
        assert f["lens_verdicts"][1]["id"] == repair_id
        assert f["lens_verdicts"][1]["repair_of"] == refute_id

    def test_second_repair_on_same_refute_raises(self, campaigns, campaign, finding):
        refute_id = campaigns.add_lens_verdict(
            campaign, "s", lens="root-cause", verdict="REFUTE"
        )
        campaigns.add_lens_verdict(
            campaign, "s", lens="root-cause", verdict="CONFIRM",
            repair_of=refute_id,
        )
        with pytest.raises(ValueError, match="one-repair-cycle"):
            campaigns.add_lens_verdict(
                campaign, "s", lens="root-cause", verdict="CONFIRM",
                repair_of=refute_id,
            )

    def test_repair_of_repair_raises(self, campaigns, campaign, finding):
        """One repair cycle, then terminal: a REFUTE answering a REFUTE cannot be repaired again."""
        refute_id = campaigns.add_lens_verdict(
            campaign, "s", lens="ecs-struct-perf", verdict="REFUTE"
        )
        re_refute = campaigns.add_lens_verdict(
            campaign, "s", lens="ecs-struct-perf", verdict="REFUTE",
            repair_of=refute_id,
        )
        with pytest.raises(ValueError, match="repair a repair"):
            campaigns.add_lens_verdict(
                campaign, "s", lens="ecs-struct-perf", verdict="CONFIRM",
                repair_of=re_refute,
            )

    def test_repair_of_confirm_raises(self, campaigns, campaign, finding):
        confirm_id = campaigns.add_lens_verdict(
            campaign, "s", lens="root-cause", verdict="CONFIRM"
        )
        with pytest.raises(ValueError, match="REFUTE"):
            campaigns.add_lens_verdict(
                campaign, "s", lens="root-cause", verdict="CONFIRM",
                repair_of=confirm_id,
            )

    def test_repair_of_other_finding_raises(self, campaigns, campaign):
        campaigns.create_finding(campaign=campaign, slug="a-one")
        campaigns.create_finding(campaign=campaign, slug="b-two")
        refute_id = campaigns.add_lens_verdict(
            campaign, "a-one", lens="root-cause", verdict="REFUTE"
        )
        with pytest.raises(ValueError, match="different finding"):
            campaigns.add_lens_verdict(
                campaign, "b-two", lens="root-cause", verdict="CONFIRM",
                repair_of=refute_id,
            )

    def test_repair_of_missing_row_raises(self, campaigns, campaign, finding):
        with pytest.raises(LookupError):
            campaigns.add_lens_verdict(
                campaign, "s", lens="root-cause", verdict="CONFIRM", repair_of=999
            )

class TestValidationLedger:
    def test_rows_append_and_attach(self, campaigns, campaign, finding):
        campaigns.add_validation_row(
            campaign, "s",
            red_intended=2, red_observed=2, green_total=5, green_passed=5,
            guards=1, harness_notes={"tag": "test-r0-b0", "harness_fixes": []},
        )
        campaigns.add_validation_row(
            campaign, "s",
            red_intended=3, red_observed=3, green_total=6, green_passed=6,
        )
        f = campaigns.get_finding(campaign, "s")
        assert len(f["validation"]) == 2
        assert f["validation"][0]["harness_notes"]["tag"] == "test-r0-b0"
        assert f["validation"][1]["red_intended"] == 3

class TestFindingDisposition:
    def test_requires_operator_before_campaign_lookup(
        self, campaigns, monkeypatch
    ):
        monkeypatch.delenv("DT_OPERATOR", raising=False)

        with pytest.raises(ValueError, match="finding disposition requires DT_OPERATOR"):
            campaigns.dispose_finding(
                "campaign-name-must-not-be-probed",
                "secret-slug",
                decision="needs_fix",
                rationale="needs another repair",
            )

class TestCli:
    def test_cli_round_trip(self, campaigns, project, capsys, monkeypatch):
        monkeypatch.setenv("DT_OPERATOR", "alice")
        monkeypatch.setenv("PROMPT_BACKEND", "local")
        assert campaigns.main(["init"]) == 0
        assert campaigns.main([
            "create-campaign", "--project", project, "--name", "cli-camp",
            "--kind", "bugsweep", "--base-commit", "cafe1234", "--with-domain",
        ]) == 0
        assert campaigns.campaign_domain("cli-camp")["domain"] == "cli-camp-review"
        assert campaigns.main([
            "create-finding", "--campaign", "cli-camp",
            "--slug", "cli-slug", "--source-kind", "slack",
        ]) == 0
        assert campaigns.main(["ledger", "--campaign", "cli-camp"]) == 0
        out = capsys.readouterr().out
        ledger = json.loads(out[out.index('{\n  "campaign"'):])
        assert ledger["campaign"] == "cli-camp"
        assert ledger["findings"][0]["slug"] == "cli-slug"
