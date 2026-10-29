#!/usr/bin/env python3
"""Pipeline spec v1 — declarative, versioned, IMMUTABLE pipelines (docs/design/judgement-wheel-v2.md §4).

Spec + registry, not an executor. Stages are an ordered list with unique ``key``;
judgement stages: subject in ('idea','execution'), judgement in ('pair','single'),
rubric naming an existing eval_template (direct SQL, decoupled from bin/judgement.py);
action stages: action in ACTIONS; optional ``foreach`` in
('branch','candidate','artifact'). FAIL-CLOSED RULE: every RELEASE_ACTIONS stage must
be preceded by a judgement stage with subject='execution' AND judgement='single'; a
pair-only or absent execution review is REFUSED.

Storage: ``pipeline`` rows hold canonical JSON + sha256, append-only (triggers);
re-registering a name inserts version max+1. ``domain_pipeline`` is UNIQUE(domain_id)
and append-only, so a binding is PERMANENT (rebind = new domain); binding lives here
rather than in bin/domains.py.

CLI: pipelines.py register --name N --definition-file spec.json | get --name N
[--version V] | list | bind --domain D --pipeline N [--version V] | show-binding
--domain D | seed-defaults
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bin import catalog, dbutil
from bin.cliutil import subcommands

SUBJECTS = ("idea", "execution")
JUDGEMENTS = ("pair", "single")
FOREACH = ("branch", "candidate", "artifact")

ACTIONS = [
    "branch_author",
    "branch_validation",
    "audited_release",
    "generate_workorders",
    "assemble_pack",
]

RELEASE_ACTIONS = ["audited_release"]

_STAGE_KEYS_JUDGEMENT = {"key", "subject", "judgement", "rubric", "foreach"}
_STAGE_KEYS_ACTION = {"key", "action", "foreach"}

init = catalog.init

def canonical_json(payload: Any) -> str:
    """Sorted keys, compact separators (landscape canonical.py convention)."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

def definition_digest(definition: dict) -> str:
    """sha256 hex over the canonical JSON form of ``definition``."""
    return hashlib.sha256(canonical_json(definition).encode("utf-8")).hexdigest()

def _rubric_exists(conn: sqlite3.Connection, rubric: str) -> bool:
    """Direct SQL by NAME, decoupled from bin/judgement.py."""
    return (
        conn.execute("SELECT 1 FROM eval_template WHERE name=? LIMIT 1", (rubric,)).fetchone()
        is not None
    )

def _rubric_shape(conn: sqlite3.Connection, rubric: str) -> dict | None:
    """{'judgement_kind', 'subjects'} for the latest rubric version (legacy default pair /
    ['execution']), or None."""
    row = conn.execute(
        "SELECT output_definition FROM eval_template WHERE name=? "
        "ORDER BY version DESC LIMIT 1",
        (rubric,),
    ).fetchone()
    if row is None:
        return None
    outdef = json.loads(row["output_definition"])
    return {
        "judgement_kind": outdef.get("judgement_kind", "pair"),
        "subjects": outdef.get("subjects", ["execution"]),
    }

def validate_definition(definition: dict, conn: sqlite3.Connection) -> None:
    """ValueError on any contract violation, including the fail-closed release gate."""
    if not isinstance(definition, dict):
        raise ValueError("pipeline definition must be a dict")
    stages = definition.get("stages")
    if not isinstance(stages, list) or not stages:
        raise ValueError("pipeline definition requires a non-empty 'stages' list")

    seen_keys: set[str] = set()
    judgement_stages: list[tuple[int, str, str]] = []

    for i, stage in enumerate(stages):
        if not isinstance(stage, dict):
            raise ValueError(f"stage[{i}] must be a dict")
        key = stage.get("key")
        if not key or not isinstance(key, str):
            raise ValueError(f"stage[{i}] requires a non-empty string 'key'")
        if key in seen_keys:
            raise ValueError(f"duplicate stage key {key!r}")
        seen_keys.add(key)

        foreach = stage.get("foreach")
        if foreach is not None and foreach not in FOREACH:
            raise ValueError(
                f"stage {key!r}: foreach={foreach!r} not in {list(FOREACH)}"
            )

        is_judgement = "judgement" in stage or "subject" in stage or "rubric" in stage
        is_action = "action" in stage
        if is_judgement and is_action:
            raise ValueError(
                f"stage {key!r} mixes judgement fields with 'action' — a stage "
                "is EITHER a judgement or a platform action"
            )
        if not is_judgement and not is_action:
            raise ValueError(
                f"stage {key!r} must declare either (subject, judgement, rubric) "
                "or an 'action'"
            )

        if is_action:
            extra = set(stage) - _STAGE_KEYS_ACTION
            if extra:
                raise ValueError(f"stage {key!r}: unknown fields {sorted(extra)}")
            action = stage["action"]
            if action not in ACTIONS:
                raise ValueError(
                    f"stage {key!r}: unknown action {action!r} — known actions: "
                    f"{ACTIONS}"
                )
            if action in RELEASE_ACTIONS and not any(
                s == "execution" and k == "single" for _, s, k in judgement_stages
            ):
                raise ValueError(
                    "pipeline refused: release requires a single execution "
                    f"judgement gate — stage {key!r} (action {action!r}) is "
                    "not preceded by any judgement stage with "
                    "subject='execution' AND judgement='single' (a pair "
                    "execution comparison does not count; per-branch single "
                    "execution review is non-negotiable)"
                )
        else:
            extra = set(stage) - _STAGE_KEYS_JUDGEMENT
            if extra:
                raise ValueError(f"stage {key!r}: unknown fields {sorted(extra)}")
            subject = stage.get("subject")
            judgement = stage.get("judgement")
            rubric = stage.get("rubric")
            if subject not in SUBJECTS:
                raise ValueError(
                    f"stage {key!r}: subject={subject!r} not in {list(SUBJECTS)}"
                )
            if judgement not in JUDGEMENTS:
                raise ValueError(
                    f"stage {key!r}: judgement={judgement!r} not in {list(JUDGEMENTS)}"
                )
            if not rubric or not isinstance(rubric, str):
                raise ValueError(f"stage {key!r}: requires a 'rubric' template name")
            shape = _rubric_shape(conn, rubric)
            if shape is None:
                raise ValueError(
                    f"stage {key!r}: rubric {rubric!r} names no existing "
                    "eval_template — register the rubric first"
                )
            if shape["judgement_kind"] != judgement:
                raise ValueError(
                    f"stage {key!r}: judgement={judgement!r} but rubric "
                    f"{rubric!r} declares judgement_kind="
                    f"{shape['judgement_kind']!r}"
                )
            if subject not in shape["subjects"]:
                raise ValueError(
                    f"stage {key!r}: subject={subject!r} not among rubric "
                    f"{rubric!r} subjects {shape['subjects']}"
                )
            judgement_stages.append((i, subject, judgement))

def register_pipeline(name: str, definition: dict) -> dict:
    """Validate then insert as the next version; returns {id, name, version, digest};
    nothing is written on ValueError."""
    if not name or not isinstance(name, str):
        raise ValueError("pipeline name must be a non-empty string")
    with dbutil.connect() as conn:
        validate_definition(definition, conn)
        row = conn.execute(
            "SELECT MAX(version) AS v FROM pipeline WHERE name=?", (name,)
        ).fetchone()
        version = (row["v"] or 0) + 1
        digest = definition_digest(definition)
        cur = conn.execute(
            "INSERT INTO pipeline(name, version, definition, definition_digest) "
            "VALUES (?, ?, ?, ?)",
            (name, version, canonical_json(definition), digest),
        )
        conn.commit()
        return {"id": cur.lastrowid, "name": name, "version": version, "digest": digest}

def get_pipeline(name: str, version: int | None = None) -> dict:
    """Fetch one pipeline (latest version when ``version`` is None)."""
    if version is None:
        sql, params = "SELECT * FROM pipeline WHERE name=? ORDER BY version DESC LIMIT 1", (name,)
    else:
        sql, params = "SELECT * FROM pipeline WHERE name=? AND version=?", (name, version)
    with dbutil.connect() as conn:
        row = conn.execute(sql, params).fetchone()
        if row is None:
            suffix = "" if version is None else f" version {version}"
            raise LookupError(f"no pipeline named {name!r}{suffix}")
        return _row_to_dict(row)

def list_pipelines() -> list[dict]:
    """All pipeline versions, ordered by (name, version)."""
    with dbutil.connect() as conn:
        rows = conn.execute("SELECT * FROM pipeline ORDER BY name, version")
        return [_row_to_dict(r) for r in rows]

def _row_to_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "version": row["version"],
        "definition": json.loads(row["definition"]),
        "digest": row["definition_digest"],
        "created_at": row["created_at"],
    }

def _resolve_domain_id(conn: sqlite3.Connection, domain: str | int) -> int:
    col = "id" if isinstance(domain, int) else "name"
    row = conn.execute(f"SELECT id FROM domain WHERE {col}=?", (domain,)).fetchone()
    if row is None:
        raise LookupError(f"no domain {domain!r}")
    return row["id"]

def bind_domain(
    domain: str | int, pipeline_name: str, version: int | None = None
) -> dict:
    """PERMANENT binding of ``domain`` (name or id) to the exact pipeline id (version=None
    pins the latest now); a second bind raises ValueError."""
    with dbutil.connect() as conn:
        domain_id = _resolve_domain_id(conn, domain)
        pipe = get_pipeline(pipeline_name, version)
        existing = conn.execute(
            "SELECT dp.id, p.name, p.version FROM domain_pipeline dp "
            "JOIN pipeline p ON p.id = dp.pipeline_id WHERE dp.domain_id=?",
            (domain_id,),
        ).fetchone()
        if existing is not None:
            raise ValueError(
                f"domain {domain!r} is already bound to pipeline "
                f"{existing['name']!r} v{existing['version']} — bindings are "
                "permanent; create a new domain to use a different pipeline"
            )
        cur = conn.execute(
            "INSERT INTO domain_pipeline(domain_id, pipeline_id) VALUES (?, ?)",
            (domain_id, pipe["id"]),
        )
        conn.commit()
        return {
            "id": cur.lastrowid,
            "domain_id": domain_id,
            "pipeline": pipe["name"],
            "version": pipe["version"],
        }

def get_domain_binding(domain: str | int) -> dict | None:
    """Return {pipeline, version, definition} for ``domain``, or None."""
    with dbutil.connect() as conn:
        domain_id = _resolve_domain_id(conn, domain)
        row = conn.execute(
            "SELECT p.name, p.version, p.definition FROM domain_pipeline dp "
            "JOIN pipeline p ON p.id = dp.pipeline_id WHERE dp.domain_id=?",
            (domain_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "pipeline": row["name"],
            "version": row["version"],
            "definition": json.loads(row["definition"]),
        }

BRANCH_FIX_REVIEW = {
    "name": "branch-fix-review",
    "stages": [
        {"key": "idea-compare", "subject": "idea", "judgement": "pair",
         "rubric": "pair-idea-wheel-v2"},
        {"key": "author", "action": "branch_author"},
        {"key": "validate-each", "action": "branch_validation"},
        {"key": "execution-each", "subject": "execution", "judgement": "single",
         "rubric": "single-execution-v1", "foreach": "branch"},
        {"key": "release", "action": "audited_release"},
    ],
}

def seed_defaults() -> dict:
    """Register branch-fix-review idempotently (same digest returns the existing version);
    needs the pair-idea-wheel-v2 / single-execution-v1 rubrics."""
    with dbutil.connect() as conn:
        missing = [
            r for r in ("pair-idea-wheel-v2", "single-execution-v1")
            if not _rubric_exists(conn, r)
        ]
    if missing:
        raise ValueError(
            f"cannot seed branch-fix-review: rubric templates {missing} do not "
            "exist yet — seed the judgement templates first "
            "(bin/judgement.py seed-templates), then re-run seed-defaults"
        )
    try:
        latest = get_pipeline("branch-fix-review")
    except LookupError:
        latest = None
    if latest is not None and latest["digest"] == definition_digest(BRANCH_FIX_REVIEW):
        return {k: latest[k] for k in ("id", "name", "version", "digest")}
    return register_pipeline("branch-fix-review", BRANCH_FIX_REVIEW)

def main(argv: list[str] | None = None) -> int:
    p = subcommands(__doc__.splitlines()[0], [
        ("init", (), "apply the shared schema (idempotent)"),
        ("register", ["--name", ("--definition-file", {"required": True,
                                                       "help": "path to a JSON pipeline definition"})]),
        ("get", ["--name", ("--version", {"type": int})]),
        ("list", ()),
        ("bind", ["--domain", "--pipeline", ("--version", {"type": int})]),
        ("show-binding", ["--domain"]),
        ("seed-defaults", (), "register the contract's branch-fix-review pipeline"),
    ], prog="pipelines.py")
    args = p.parse_args(argv)
    cmd = args.cmd

    if cmd == "init":
        init()
        print(f"schema applied at {dbutil.db_path()}")
    elif cmd == "register":
        definition = json.loads(Path(args.definition_file).read_text(encoding="utf-8"))
        dbutil.print_json(register_pipeline(args.name, definition))
    elif cmd == "get":
        dbutil.print_json(get_pipeline(args.name, args.version))
    elif cmd == "list":
        dbutil.print_json(list_pipelines())
    elif cmd == "bind":
        dbutil.print_json(bind_domain(args.domain, args.pipeline, args.version))
    elif cmd == "show-binding":
        dbutil.print_json(get_domain_binding(args.domain))
    elif cmd == "seed-defaults":
        dbutil.print_json(seed_defaults())
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
