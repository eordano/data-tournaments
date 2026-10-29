"""Domain CRUD over the fabric SQLite DB: (corpus_source, generator_prompt,
judge_prompt, rubric) named as a runnable tournament."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from bin import dbutil


@dataclass
class DomainSpec:
    id: int
    name: str
    description: str
    generator_prompt: str
    judge_prompt: str
    rubric: str
    corpus_source: dict
    status: str
    created_at: str

_VALID_KINDS = {"sqlite", "filesystem", "inline"}

def _validate_corpus_source(src: dict) -> None:
    if not isinstance(src, dict) or "kind" not in src:
        raise ValueError("corpus_source must be a dict with a 'kind' field")
    kind = src["kind"]
    if kind not in _VALID_KINDS:
        raise ValueError(
            f"corpus_source kind={kind!r} not in {sorted(_VALID_KINDS)}"
        )
    if kind == "sqlite":
        if not src.get("path") or not src.get("query"):
            raise ValueError("sqlite corpus_source requires both 'path' and 'query'")
    elif kind == "filesystem":
        if not src.get("root") or not src.get("glob"):
            raise ValueError("filesystem corpus_source requires both 'root' and 'glob'")
    elif kind == "inline":
        if "items" not in src:
            raise ValueError("inline corpus_source requires 'items'")

THE_SCHEMA_OWNS_THE_DEFAULT_RUBRIC_SO_AN_OMITTED_ONE_IS_OMITTED_FROM_THE_INSERT = (
    "domain.rubric carries a DEFAULT in bin/judgement_schema.sql. Restating "
    "that default as a Python argument makes the column always explicit, so "
    "the schema default goes inert and the two drift silently -- which is how "
    "every new domain ended up naming a template nobody seeds. An unspecified "
    "rubric is left OUT of the INSERT and the schema answers for it."
)

def create_domain(
    *,
    name: str,
    description: str,
    corpus_source: dict,
    rubric: str | None = None,
    generator_prompt: str | None = None,
    judge_prompt: str | None = None,
) -> int:
    _validate_corpus_source(corpus_source)
    gen = generator_prompt or f"card-generator:{name}"
    jud = judge_prompt or f"judge-instructions:{name}"
    columns = ["name", "description", "generator_prompt", "judge_prompt",
               "corpus_source"]
    values = [name, description, gen, jud, json.dumps(corpus_source)]
    if rubric is not None:
        columns.append("rubric")
        values.append(rubric)
    with dbutil.connect() as conn:
        existing = conn.execute("SELECT id FROM domain WHERE name=?", (name,)).fetchone()
        if existing is not None:
            raise ValueError(f"domain {name!r} already exists")
        cur = conn.execute(
            f"INSERT INTO domain({', '.join(columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)})",
            values,
        )
        conn.commit()
        return cur.lastrowid

THE_RUBRIC_REGISTRY_OWNS_THE_DEFAULT_BECAUSE_A_SCHEMA_DEFAULT_CANNOT_BE_MIGRATED = (
    "domain.rubric carries a DEFAULT, but the table is created with CREATE TABLE IF "
    "NOT EXISTS and SQLite cannot ALTER a column default -- so on any database that "
    "predates a rubric rename the schema default still names the retired rubric, which "
    "is exactly the population the vocabulary reset notice is written for. The name a "
    "domain gets is therefore read from the rubric registry, which is the same source "
    "that seeds the template. The schema default mirrors it for hand-written SQL and is "
    "asserted equal on a fresh database, never consulted at runtime."
)

def default_rubric() -> str:
    """The rubric a domain created without one gets.

    See THE_RUBRIC_REGISTRY_OWNS_THE_DEFAULT_BECAUSE_A_SCHEMA_DEFAULT_CANNOT_BE_MIGRATED.
    """
    from bin import judgement

    return judgement.DEFAULT_TEMPLATE_NAME

def get_domain(name: str) -> DomainSpec:
    with dbutil.connect() as conn:
        row = conn.execute("SELECT * FROM domain WHERE name=?", (name,)).fetchone()
        if row is None:
            raise LookupError(f"no domain named {name!r}")
        return _row_to_spec(row)

def list_domains(status: str = "active") -> list[DomainSpec]:
    with dbutil.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM domain WHERE status=? ORDER BY created_at DESC",
            (status,),
        ).fetchall()
        return [_row_to_spec(r) for r in rows]

def archive_domain(name: str) -> None:
    with dbutil.connect() as conn:
        conn.execute("UPDATE domain SET status='archived' WHERE name=?", (name,))
        conn.commit()

def update_domain(
    name: str,
    *,
    description: str | None = None,
    corpus_source: dict | None = None,
) -> None:
    """Name is immutable (Langfuse prompt key; rename = archive + create); prompts go
    through bin.prompts.push, not here."""
    if description is None and corpus_source is None:
        return
    if corpus_source is not None:
        _validate_corpus_source(corpus_source)
    with dbutil.connect() as conn:
        existing = conn.execute("SELECT id FROM domain WHERE name=?", (name,)).fetchone()
        if existing is None:
            raise LookupError(f"no domain named {name!r}")
        sets, params = [], []
        if description is not None:
            sets.append("description=?")
            params.append(description)
        if corpus_source is not None:
            sets.append("corpus_source=?")
            params.append(json.dumps(corpus_source))
        params.append(name)
        conn.execute(f"UPDATE domain SET {', '.join(sets)} WHERE name=?", params)
        conn.commit()

def _row_to_spec(row: sqlite3.Row) -> DomainSpec:
    return DomainSpec(
        id=row["id"],
        name=row["name"],
        description=row["description"],
        generator_prompt=row["generator_prompt"],
        judge_prompt=row["judge_prompt"],
        rubric=row["rubric"],
        corpus_source=json.loads(row["corpus_source"]),
        status=row["status"],
        created_at=row["created_at"],
    )
