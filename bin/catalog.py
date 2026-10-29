#!/usr/bin/env python3
"""Project-landscape catalog over the fabric SQLite DB (ADR 0001 steps 2-3).

All rows live in $DATA_TOURNAMENTS_HOME/judgements.db (schema bin/judgement_schema.sql,
applied by ``judgement.init_db`` or ``init()``). Mutable catalog: project, component,
source, capability, skill, environment, policy (+ joins); 'project' is distinct from
bin/domains.py 'domain'. Immutable digest-keyed artifacts: evidence_ref,
landscape_snapshot, snapshot_evidence, context_pack, workflow_spec (BEFORE UPDATE
triggers abort); digests come from bin.landscape canonical.py, never here.

ADR 0002 placement: canonical bodies <= 64 KiB inline, larger to
``$DATA_TOURNAMENTS_HOME/cas/sha256/<first-2-hex>/<hex>`` with a NULL column; the CAS
file is written before the row (orphan file harmless, row without file a hard error).

CLI: catalog.py init | create-project --name N [--description D] | get-project --name N
| list-projects [--status S] | archive-project --name N (same verbs per entity).
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bin import dbutil
from bin.cliutil import subcommands
from bin.landscape.canonical import canonical_json, content_digest

INLINE_MAX_BYTES = 64 * 1024

SCHEMA_PATH = Path(__file__).parent / "judgement_schema.sql"

def init() -> None:
    """Apply the schema file; idempotent. Unlike ``judgement.init_db()`` it skips the
    Langfuse rubric seeding."""
    dbutil.data_home().mkdir(parents=True, exist_ok=True)
    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    with dbutil.connect() as conn:
        conn.executescript(schema_sql)

def cas_path(digest: str) -> Path:
    """$DATA_TOURNAMENTS_HOME/cas/sha256/<first-2-hex>/<hex> for a hex digest."""
    hexd = digest.split(":", 1)[1] if digest.startswith("sha256:") else digest
    return dbutil.data_home() / "cas" / "sha256" / hexd[:2] / hexd

def cas_write(digest: str, body: str | bytes) -> Path:
    """temp file + atomic rename + chmod 0444; an existing digest is a no-op."""
    data = body.encode("utf-8") if isinstance(body, str) else body
    path = cas_path(digest)
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".cas-tmp-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.rename(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise
    os.chmod(path, 0o444)
    return path

def cas_read(digest: str) -> str:
    """Missing file is a hard error (ADR 0002: the store is corrupt)."""
    path = cas_path(digest)
    if not path.exists():
        raise FileNotFoundError(
            f"CAS body for digest {digest!r} missing at {path} "
            "(row exists but its payload file is gone)"
        )
    return path.read_text(encoding="utf-8")

def _insert(sql: str, params: tuple, duplicate: str) -> int:
    with dbutil.connect() as conn:
        try:
            cur = conn.execute(sql, params)
        except sqlite3.IntegrityError:
            raise ValueError(duplicate)
        conn.commit()
        return cur.lastrowid

def _one(sql: str, params: tuple, missing: str, json_fields: tuple[str, ...] = ()) -> dict:
    with dbutil.connect() as conn:
        row = conn.execute(sql, params).fetchone()
        if row is None:
            raise LookupError(missing)
        return dbutil.row_to_dict(row, json_fields)

def _all(sql: str, params: tuple, json_fields: tuple[str, ...] = ()) -> list[dict]:
    with dbutil.connect() as conn:
        return [dbutil.row_to_dict(r, json_fields) for r in conn.execute(sql, params).fetchall()]

def _exec(sql: str, params: tuple) -> None:
    with dbutil.connect() as conn:
        conn.execute(sql, params)
        conn.commit()

def create_project(*, name: str, description: str = "", metadata: dict | None = None) -> int:
    return _insert(
        "INSERT INTO project(name, description, metadata) VALUES (?, ?, ?)",
        (name, description, json.dumps(metadata or {})),
        f"project {name!r} already exists",
    )

def get_project(name: str) -> dict:
    return _one(
        "SELECT * FROM project WHERE name=?", (name,), f"no project named {name!r}", ("metadata",)
    )

def list_projects(status: str = "active") -> list[dict]:
    return _all("SELECT * FROM project WHERE status=? ORDER BY name", (status,), ("metadata",))

def archive_project(name: str) -> None:
    _exec(
        "UPDATE project SET status='archived', updated_at=datetime('now') WHERE name=?", (name,)
    )

def create_component(
    *, project: str, name: str, kind: str, metadata: dict | None = None
) -> int:
    return _insert(
        "INSERT INTO component(project_id, name, kind, metadata) VALUES (?, ?, ?, ?)",
        (get_project(project)["id"], name, kind, json.dumps(metadata or {})),
        f"component {name!r} already exists in project {project!r}",
    )

def get_component(project: str, name: str) -> dict:
    return _one(
        "SELECT * FROM component WHERE project_id=? AND name=?",
        (get_project(project)["id"], name),
        f"no component {name!r} in project {project!r}",
        ("metadata",),
    )

def list_components(project: str, status: str = "active") -> list[dict]:
    return _all(
        "SELECT * FROM component WHERE project_id=? AND status=? ORDER BY name",
        (get_project(project)["id"], status),
        ("metadata",),
    )

def archive_component(project: str, name: str) -> None:
    _exec(
        "UPDATE component SET status='archived', updated_at=datetime('now') "
        "WHERE project_id=? AND name=?",
        (get_project(project)["id"], name),
    )

def create_source(
    *,
    project: str,
    name: str,
    kind: str,
    locator: str,
    trust_tier: int = 3,
    config: dict | None = None,
) -> int:
    if trust_tier not in (1, 2, 3):
        raise ValueError(f"trust_tier must be 1..3, got {trust_tier!r}")
    return _insert(
        "INSERT INTO source(project_id, name, kind, locator, trust_tier, config) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (get_project(project)["id"], name, kind, locator, trust_tier, json.dumps(config or {})),
        f"source {name!r} already exists in project {project!r}",
    )

def get_source(project: str, name: str) -> dict:
    return _one(
        "SELECT * FROM source WHERE project_id=? AND name=?",
        (get_project(project)["id"], name),
        f"no source {name!r} in project {project!r}",
        ("config",),
    )

def list_sources(project: str, status: str = "active") -> list[dict]:
    return _all(
        "SELECT * FROM source WHERE project_id=? AND status=? ORDER BY name",
        (get_project(project)["id"], status),
        ("config",),
    )

def archive_source(project: str, name: str) -> None:
    _exec(
        "UPDATE source SET status='archived', updated_at=datetime('now') "
        "WHERE project_id=? AND name=?",
        (get_project(project)["id"], name),
    )

def create_capability(*, name: str, description: str = "") -> int:
    return _insert(
        "INSERT INTO capability(name, description) VALUES (?, ?)",
        (name, description),
        f"capability {name!r} already exists",
    )

def get_capability(name: str) -> dict:
    return _one("SELECT * FROM capability WHERE name=?", (name,), f"no capability named {name!r}")

def list_capabilities(status: str = "active") -> list[dict]:
    return _all("SELECT * FROM capability WHERE status=? ORDER BY name", (status,))

def archive_capability(name: str) -> None:
    _exec("UPDATE capability SET status='archived' WHERE name=?", (name,))

def create_skill(
    *,
    name: str,
    version: int,
    locator: str,
    digest: str | None = None,
    metadata: dict | None = None,
) -> int:
    return _insert(
        "INSERT INTO skill(name, version, locator, digest, metadata) VALUES (?, ?, ?, ?, ?)",
        (name, version, locator, digest, json.dumps(metadata or {})),
        f"skill {name!r} v{version} already exists",
    )

def get_skill(name: str, version: int | None = None) -> dict:
    """Fetch a skill by name (latest version when version is None)."""
    if version is None:
        sql, params = "SELECT * FROM skill WHERE name=? ORDER BY version DESC LIMIT 1", (name,)
    else:
        sql, params = "SELECT * FROM skill WHERE name=? AND version=?", (name, version)
    return _one(sql, params, f"no skill {name!r} v{version}", ("metadata",))

def list_skills(status: str = "active") -> list[dict]:
    return _all(
        "SELECT * FROM skill WHERE status=? ORDER BY name, version", (status,), ("metadata",)
    )

def archive_skill(name: str, version: int) -> None:
    _exec("UPDATE skill SET status='archived' WHERE name=? AND version=?", (name, version))

def create_environment(*, name: str, kind: str, config: dict | None = None) -> int:
    return _insert(
        "INSERT INTO environment(name, kind, config) VALUES (?, ?, ?)",
        (name, kind, json.dumps(config or {})),
        f"environment {name!r} already exists",
    )

def get_environment(name: str) -> dict:
    return _one(
        "SELECT * FROM environment WHERE name=?",
        (name,),
        f"no environment named {name!r}",
        ("config",),
    )

def list_environments(status: str = "active") -> list[dict]:
    return _all("SELECT * FROM environment WHERE status=? ORDER BY name", (status,), ("config",))

def archive_environment(name: str) -> None:
    _exec("UPDATE environment SET status='archived' WHERE name=?", (name,))

def create_policy(*, name: str, kind: str, rule: dict) -> int:
    return _insert(
        "INSERT INTO policy(name, kind, rule) VALUES (?, ?, ?)",
        (name, kind, json.dumps(rule)),
        f"policy {name!r} already exists",
    )

def get_policy(name: str) -> dict:
    return _one(
        "SELECT * FROM policy WHERE name=?", (name,), f"no policy named {name!r}", ("rule",)
    )

def list_policies(status: str = "active") -> list[dict]:
    return _all("SELECT * FROM policy WHERE status=? ORDER BY name", (status,), ("rule",))

def archive_policy(name: str) -> None:
    _exec("UPDATE policy SET status='archived' WHERE name=?", (name,))

_TRUST_TIER_TO_INT = {"tier1_system": 1, "tier2_internal": 2, "tier3_external": 3}

def _payload_and_digest(obj: Any) -> tuple[dict, str]:
    """(canonical_payload, digest) from a model instance or canonical dict."""
    if isinstance(obj, dict):
        return obj, content_digest(obj)
    return obj._content_payload(), obj.digest

def _place_body(digest: str, payload: dict) -> str | None:
    """ADR 0002: inline canonical body, or None once the CAS file is durably written."""
    body = canonical_json(payload)
    if len(body.encode("utf-8")) <= INLINE_MAX_BYTES:
        return body
    cas_write(digest, body)
    return None

def _placed(obj: Any) -> tuple[dict, str, str | None]:
    payload, digest = _payload_and_digest(obj)
    return payload, digest, _place_body(digest, payload)

def _resolved(row: sqlite3.Row, column: str) -> dict:
    d = dict(row)
    if d[column] is None:
        d[column] = cas_read(d["digest"])
    return d

def _get_artifact(table: str, column: str, digest: str) -> dict:
    with dbutil.connect() as conn:
        row = conn.execute(f"SELECT * FROM {table} WHERE digest=?", (digest,)).fetchone()
    if row is None:
        raise LookupError(f"no {table} with digest {digest!r}")
    return _resolved(row, column)

def insert_evidence_ref(ref: Any, *, source_id: int) -> str:
    """Returns digest; an existing digest is a no-op. ``source_id`` is captured at insert;
    ``trust_tier`` is copied from the payload (ADR 0002 §5)."""
    payload, digest = _payload_and_digest(ref)
    tier = _TRUST_TIER_TO_INT[payload["trust_tier"]]
    inline = _place_body(digest, payload)
    _exec(
        "INSERT OR IGNORE INTO evidence_ref"
        "(digest, source_id, kind, locator, trust_tier, summary, body) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            digest,
            source_id,
            payload["source_type"],
            payload["canonical_uri"],
            tier,
            payload.get("why_selected", ""),
            inline,
        ),
    )
    return digest

def get_evidence_ref(digest: str) -> dict:
    """Fetch an evidence_ref row; ``body`` is always resolved (inline or CAS)."""
    return _get_artifact("evidence_ref", "body", digest)

def list_evidence_refs_for_source(source_id: int) -> list[dict]:
    """Frozen evidence_ref rows for one source, bodies resolved; assembly's fallback when
    the source's live config is unusable."""
    with dbutil.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM evidence_ref WHERE source_id=? ORDER BY digest", (source_id,)
        ).fetchall()
    return [_resolved(row, "body") for row in rows]

def insert_landscape_snapshot(
    snapshot: Any, *, project_id: int, schema_version: int = 1
) -> str:
    """Returns digest. Writes only the snapshot row; evidence rows and links are the
    caller's."""
    _, digest, inline = _placed(snapshot)
    _exec(
        "INSERT OR IGNORE INTO landscape_snapshot"
        "(digest, project_id, schema_version, manifest) VALUES (?, ?, ?, ?)",
        (digest, project_id, schema_version, inline),
    )
    return digest

def get_landscape_snapshot(digest: str) -> dict:
    """Fetch a landscape_snapshot row; ``manifest`` is always resolved."""
    return _get_artifact("landscape_snapshot", "manifest", digest)

def link_snapshot_evidence(snapshot_digest: str, evidence_digest: str) -> None:
    """Record that a snapshot includes an evidence ref (insert-only join)."""
    _exec(
        "INSERT OR IGNORE INTO snapshot_evidence(snapshot_digest, evidence_digest) "
        "VALUES (?, ?)",
        (snapshot_digest, evidence_digest),
    )

def list_snapshot_evidence(snapshot_digest: str) -> list[str]:
    with dbutil.connect() as conn:
        rows = conn.execute(
            "SELECT evidence_digest FROM snapshot_evidence "
            "WHERE snapshot_digest=? ORDER BY evidence_digest",
            (snapshot_digest,),
        ).fetchall()
        return [r["evidence_digest"] for r in rows]

def insert_context_pack(pack: Any, *, schema_version: int = 1) -> str:
    """Persist a ContextPack (model or canonical dict). Returns the digest."""
    payload, digest, inline = _placed(pack)
    _exec(
        "INSERT OR IGNORE INTO context_pack"
        "(digest, snapshot_digest, role, schema_version, manifest) "
        "VALUES (?, ?, ?, ?, ?)",
        (digest, payload["snapshot_digest"], payload["role"], schema_version, inline),
    )
    return digest

def get_context_pack(digest: str) -> dict:
    return _get_artifact("context_pack", "manifest", digest)

def insert_workflow_spec(
    spec: Any,
    *,
    project_id: int,
    pack_digest: str | None = None,
    schema_version: int = 1,
) -> str:
    """Persist a WorkflowSpec (model or canonical dict). Returns the digest."""
    payload, digest, inline = _placed(spec)
    _exec(
        "INSERT OR IGNORE INTO workflow_spec"
        "(digest, project_id, name, schema_version, spec, pack_digest) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (digest, project_id, payload["name"], schema_version, inline, pack_digest),
    )
    return digest

def get_workflow_spec(digest: str) -> dict:
    return _get_artifact("workflow_spec", "spec", digest)

_ARGS = {
    "name": {"required": True},
    "project": {"required": True},
    "kind": {"required": True},
    "locator": {"required": True},
    "description": {"default": ""},
    "status": {"default": "active"},
    "trust-tier": {"type": int, "default": 3},
    "version": {"type": int, "required": True},
    "version?": {"type": int},
    "digest": {},
    "config": {"default": "{}"},
    "rule": {"required": True, "help": "JSON rule body"},
}

_CLI = (
    ("create-project", "name description",
     lambda a: {"id": create_project(name=a.name, description=a.description)}),
    ("get-project", "name", lambda a: get_project(a.name)),
    ("list-projects", "status", lambda a: list_projects(a.status)),
    ("archive-project", "name", lambda a: archive_project(a.name)),
    ("create-component", "project name kind",
     lambda a: {"id": create_component(project=a.project, name=a.name, kind=a.kind)}),
    ("get-component", "project name", lambda a: get_component(a.project, a.name)),
    ("list-components", "project status", lambda a: list_components(a.project, a.status)),
    ("archive-component", "project name", lambda a: archive_component(a.project, a.name)),
    ("create-source", "project name kind locator trust-tier",
     lambda a: {"id": create_source(
         project=a.project, name=a.name, kind=a.kind, locator=a.locator,
         trust_tier=a.trust_tier,
     )}),
    ("get-source", "project name", lambda a: get_source(a.project, a.name)),
    ("list-sources", "project status", lambda a: list_sources(a.project, a.status)),
    ("archive-source", "project name", lambda a: archive_source(a.project, a.name)),
    ("create-capability", "name description",
     lambda a: {"id": create_capability(name=a.name, description=a.description)}),
    ("get-capability", "name", lambda a: get_capability(a.name)),
    ("list-capabilities", "status", lambda a: list_capabilities(a.status)),
    ("archive-capability", "name", lambda a: archive_capability(a.name)),
    ("create-skill", "name version locator digest",
     lambda a: {"id": create_skill(
         name=a.name, version=a.version, locator=a.locator, digest=a.digest
     )}),
    ("get-skill", "name version?", lambda a: get_skill(a.name, a.version)),
    ("list-skills", "status", lambda a: list_skills(a.status)),
    ("archive-skill", "name version", lambda a: archive_skill(a.name, a.version)),
    ("create-environment", "name kind config",
     lambda a: {"id": create_environment(
         name=a.name, kind=a.kind, config=json.loads(a.config)
     )}),
    ("get-environment", "name", lambda a: get_environment(a.name)),
    ("list-environments", "status", lambda a: list_environments(a.status)),
    ("archive-environment", "name", lambda a: archive_environment(a.name)),
    ("create-policy", "name kind rule",
     lambda a: {"id": create_policy(name=a.name, kind=a.kind, rule=json.loads(a.rule))}),
    ("get-policy", "name", lambda a: get_policy(a.name)),
    ("list-policies", "status", lambda a: list_policies(a.status)),
    ("archive-policy", "name", lambda a: archive_policy(a.name)),
)

def main(argv: list[str] | None = None) -> int:
    p = subcommands(__doc__.splitlines()[0], [
        ("init", (), "apply the shared schema (idempotent)"),
        *((cmd, [("--" + f.rstrip("?"), _ARGS[f]) for f in flags.split()])
          for cmd, flags, _handler in _CLI),
    ], prog="catalog.py")
    args = p.parse_args(argv)
    if args.cmd == "init":
        init()
        print(f"schema applied at {dbutil.db_path()}")
        return 0
    out = {cmd: handler for cmd, _flags, handler in _CLI}[args.cmd](args)
    if out is not None:
        dbutil.print_json(out)
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
