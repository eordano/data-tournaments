"""bin/catalog.py, project-landscape catalog persistence (ADR 0001 steps 1-3, ADR 0002 CAS + immutability)."""
from __future__ import annotations

import json
import sqlite3

import pytest

from bin import dbutil
from bin.landscape import (
    EvidenceRef,
    LandscapeSnapshot,
    Role,
    SourceType,
    TrustTier,
    WorkflowSpec,
    WorkflowStep,
    build_pack,
    canonical_json,
    content_digest,
)

@pytest.fixture
def catalog(tmp_data_home):
    from bin import catalog as mod

    mod.init()
    return mod

@pytest.fixture
def raw(tmp_data_home):
    """Raw connection for asserting on stored (unresolved) column values."""
    conn = sqlite3.connect(str(tmp_data_home / "judgements.db"))
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()

@pytest.fixture
def source_id(catalog) -> int:
    """Project p1 with docs source s; returns the source id."""
    catalog.create_project(name="p1")
    catalog.create_source(project="p1", name="s", kind="docs", locator="doc://")
    return catalog.get_source("p1", "s")["id"]

def _count(catalog, table: str) -> int:
    with dbutil.connect() as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

def _busy_timeout(mod) -> int:
    conn = dbutil.connect()
    try:
        return conn.execute("PRAGMA busy_timeout").fetchone()[0]
    finally:
        conn.close()

def _assert_immutable(catalog, sql: str, params: tuple) -> None:
    with dbutil.connect() as conn, pytest.raises(sqlite3.DatabaseError, match="immutable"):
        conn.execute(sql, params)

def _evidence(uri="doc://guide", tier=TrustTier.TIER2_INTERNAL, **kw) -> EvidenceRef:
    return EvidenceRef(
        source_type=SourceType.DOC,
        canonical_uri=uri,
        trust_tier=tier,
        why_selected="relevant",
        **kw,
    )

class TestInit:
    def test_init_twice_is_idempotent(self, catalog):
        catalog.init()
        catalog.init()

class TestMutableCrud:
    def test_project_round_trip(self, catalog):
        pid = catalog.create_project(
            name="unity-explorer", description="the app", metadata={"x": 1}
        )
        proj = catalog.get_project("unity-explorer")
        assert proj["id"] == pid
        assert proj["description"] == "the app"
        assert proj["metadata"] == {"x": 1}
        assert proj["status"] == "active"
        assert [p["name"] for p in catalog.list_projects()] == ["unity-explorer"]
        catalog.archive_project("unity-explorer")
        assert catalog.list_projects() == []
        assert catalog.get_project("unity-explorer")["status"] == "archived"

    def test_component_round_trip_scoped_by_project(self, catalog):
        catalog.create_project(name="p1")
        cid = catalog.create_component(project="p1", name="editor", kind="app")
        comp = catalog.get_component("p1", "editor")
        assert comp["id"] == cid and comp["kind"] == "app"
        assert [c["name"] for c in catalog.list_components("p1")] == ["editor"]
        catalog.archive_component("p1", "editor")
        assert catalog.list_components("p1") == []

    def test_source_round_trip(self, catalog):
        catalog.create_project(name="p1")
        sid = catalog.create_source(
            project="p1", name="repo", kind="git",
            locator="git@github.com:acme/x.git", trust_tier=1,
            config={"branch": "main"},
        )
        src = catalog.get_source("p1", "repo")
        assert src["id"] == sid
        assert src["trust_tier"] == 1
        assert src["config"] == {"branch": "main"}
        catalog.archive_source("p1", "repo")
        assert catalog.list_sources("p1") == []

    def test_source_rejects_bad_trust_tier(self, catalog):
        catalog.create_project(name="p1")
        with pytest.raises(ValueError):
            catalog.create_source(
                project="p1", name="s", kind="git", locator="x", trust_tier=7
            )

    def test_capability_round_trip(self, catalog):
        catalog.create_capability(name="build", description="run builds")
        assert catalog.get_capability("build")["description"] == "run builds"
        assert [c["name"] for c in catalog.list_capabilities()] == ["build"]
        catalog.archive_capability("build")
        assert catalog.list_capabilities() == []

    def test_skill_round_trip_and_latest_version(self, catalog):
        catalog.create_skill(name="release", version=1, locator="/skills/release")
        catalog.create_skill(
            name="release", version=2, locator="/skills/release", digest="abc"
        )
        assert catalog.get_skill("release")["version"] == 2
        assert catalog.get_skill("release", 1)["version"] == 1
        assert len(catalog.list_skills()) == 2
        catalog.archive_skill("release", 1)
        assert [s["version"] for s in catalog.list_skills()] == [2]

    def test_environment_round_trip(self, catalog):
        catalog.create_environment(
            name="e2b-preflight", kind="sandbox", config={"image": "x"}
        )
        env = catalog.get_environment("e2b-preflight")
        assert env["kind"] == "sandbox" and env["config"] == {"image": "x"}
        catalog.archive_environment("e2b-preflight")
        assert catalog.list_environments() == []

    def test_policy_round_trip(self, catalog):
        catalog.create_policy(
            name="deploy-gate", kind="approval", rule={"requires": "human"}
        )
        pol = catalog.get_policy("deploy-gate")
        assert pol["rule"] == {"requires": "human"}
        catalog.archive_policy("deploy-gate")
        assert catalog.list_policies() == []

    def test_get_missing_raises_lookup_error(self, catalog):
        with pytest.raises(LookupError):
            catalog.get_project("nope")
        with pytest.raises(LookupError):
            catalog.get_capability("nope")

class TestUniqueConstraints:
    def test_duplicate_project_name(self, catalog):
        catalog.create_project(name="p1")
        with pytest.raises(ValueError):
            catalog.create_project(name="p1")

    def test_duplicate_component_within_project_but_ok_across(self, catalog):
        catalog.create_project(name="p1")
        catalog.create_project(name="p2")
        catalog.create_component(project="p1", name="c", kind="app")
        with pytest.raises(ValueError):
            catalog.create_component(project="p1", name="c", kind="app")
        catalog.create_component(project="p2", name="c", kind="app")

    def test_duplicate_source_within_project(self, catalog):
        catalog.create_project(name="p1")
        catalog.create_source(project="p1", name="s", kind="git", locator="x")
        with pytest.raises(ValueError):
            catalog.create_source(project="p1", name="s", kind="docs", locator="y")

    def test_duplicate_capability_environment_policy(self, catalog):
        catalog.create_capability(name="x")
        with pytest.raises(ValueError):
            catalog.create_capability(name="x")
        catalog.create_environment(name="e", kind="ci")
        with pytest.raises(ValueError):
            catalog.create_environment(name="e", kind="ci")
        catalog.create_policy(name="p", kind="egress", rule={})
        with pytest.raises(ValueError):
            catalog.create_policy(name="p", kind="egress", rule={})

    def test_duplicate_skill_name_version(self, catalog):
        catalog.create_skill(name="s", version=1, locator="/s")
        with pytest.raises(ValueError):
            catalog.create_skill(name="s", version=1, locator="/other")

class TestCas:
    def test_cas_write_rewrite_is_noop(self, catalog):
        digest = content_digest({"a": 1})
        p1 = catalog.cas_write(digest, canonical_json({"a": 1}))
        p2 = catalog.cas_write(digest, canonical_json({"a": 1}))
        assert p1 == p2
        assert catalog.cas_read(digest) == canonical_json({"a": 1})

    def test_cas_read_missing_is_hard_error(self, catalog):
        with pytest.raises(FileNotFoundError):
            catalog.cas_read("f" * 64)

class TestLandscapeIntegration:
    def test_snapshot_pack_spec_persist_and_read_back_digest_identical(
        self, catalog, raw
    ):
        pid = catalog.create_project(name="unity-explorer")
        catalog.create_source(
            project="unity-explorer", name="docs", kind="docs",
            locator="doc://", trust_tier=2,
        )
        src = catalog.get_source("unity-explorer", "docs")

        refs = (
            _evidence("doc://a"),
            _evidence("doc://b", tier=TrustTier.TIER3_EXTERNAL),
        )
        snapshot = LandscapeSnapshot(
            project="unity-explorer",
            created_at="2026-08-17T12:00:00Z",
            evidence=refs,
        )
        for ref in snapshot.evidence:
            catalog.insert_evidence_ref(ref, source_id=src["id"])
        snap_digest = catalog.insert_landscape_snapshot(snapshot, project_id=pid)
        assert snap_digest == snapshot.digest
        for ref in snapshot.evidence:
            catalog.link_snapshot_evidence(snap_digest, ref.digest)

        row = catalog.get_landscape_snapshot(snap_digest)
        manifest = json.loads(row["manifest"])
        assert content_digest(manifest) == snapshot.digest
        assert manifest == snapshot._content_payload()
        assert catalog.list_snapshot_evidence(snap_digest) == sorted(
            ref.digest for ref in snapshot.evidence
        )
        for ref in snapshot.evidence:
            body = json.loads(catalog.get_evidence_ref(ref.digest)["body"])
            assert content_digest(body) == ref.digest

        pack = build_pack(snapshot, Role.JUDGE)
        pack_digest = catalog.insert_context_pack(pack)
        assert pack_digest == pack.digest
        pack_row = catalog.get_context_pack(pack_digest)
        assert pack_row["role"] == "judge"
        assert pack_row["snapshot_digest"] == snap_digest
        assert content_digest(json.loads(pack_row["manifest"])) == pack.digest

        spec = WorkflowSpec(
            name="release",
            steps=(
                WorkflowStep(id="gather", kind="gather"),
                WorkflowStep(id="deploy", kind="deploy", depends_on=("gather",)),
            ),
        )
        spec_digest = catalog.insert_workflow_spec(
            spec, project_id=pid, pack_digest=pack_digest
        )
        assert spec_digest == spec.digest
        spec_row = catalog.get_workflow_spec(spec_digest)
        assert content_digest(json.loads(spec_row["spec"])) == spec.digest
        assert spec_row["pack_digest"] == pack_digest
        persisted = json.loads(spec_row["spec"])
        deploy = [s for s in persisted["steps"] if s["id"] == "deploy"][0]
        assert deploy["needs_approval"] is True
