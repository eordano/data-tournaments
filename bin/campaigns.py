#!/usr/bin/env python3
"""Campaign / finding spine over the fabric SQLite DB
(docs/reviews/bugsweep-product-model.md). Schema: bin/judgement_schema.sql via ``init()``.

Mutable rows: campaign, finding (CRUD mirroring bin/catalog.py; evidence links are
digests into the immutable evidence_ref table via finding_evidence). Append-only:
review_lens_verdict, validation_ledger (BEFORE UPDATE/DELETE triggers RAISE(ABORT);
corrections are new rows). Terminal finding states are sticky: set_finding_state on a
terminal finding is a silent no-op. ``no_go`` REQUIRES a ``no_go_reason`` from the
5-class taxonomy.

CLI (debug aid): init, create-campaign, create-finding, ledger.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bin import dbutil
from bin.cliutil import subcommands
from bin.operator_identity import (
    authoritative_actor as _authoritative_actor,
    identity_source as _identity_source,
)

IN_FLIGHT_STATES = (
    "candidate",
    "investigating",
    "workorder_generated",
    "judged",
    "approved",
    "executing",
    "published",
)
TERMINAL_STATES = ("confirmed_validated", "failed_infra", "no_go")
STATES = IN_FLIGHT_STATES + TERMINAL_STATES

NO_GO_REASONS = (
    "already-fixed",
    "wrong-repo",
    "by-design",
    "stale-signal",
    "insufficient-evidence",
)

EVIDENCE_ROLES = ("signal", "root-cause", "dedup", "validation")
VERDICTS = ("CONFIRM", "REFUTE")
CAMPAIGN_KINDS = ("bugsweep", "perfsweep", "featuresweep", "slopsweep", "release")
DISPOSITIONS = ("ship_anyway", "needs_fix", "no_go")

CAMPAIGN_GENERATOR_PROMPT = """Turn one campaign finding into a concrete WorkOrder.
Preserve its source reference and observed evidence. State the problem, affected
area, bounded change, acceptance checks, and explicit non-goals. Never invent a
file, commit, tracking URL, reproduction, or validation result."""

CAMPAIGN_JUDGE_PROMPT = """Compare two campaign WorkOrders for execution priority.
Prefer demonstrated user or reliability impact, stronger provenance, a reproducible
failure, and a bounded change with decisive checks. Do not reward confident prose
without evidence. Choose the work that should consume the next isolated fix lane."""




def init() -> None:
    """Apply the shared schema file. Idempotent."""
    from bin import catalog

    catalog.init()
    with dbutil.connect() as conn:
        _migrate_campaign_tables(conn)
        conn.commit()

def _table_sql(conn: sqlite3.Connection, table: str) -> str:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row["sql"] if row else ""

def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(
        r["name"] == column
        for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
    )

def _migrate_campaign_tables(conn: sqlite3.Connection) -> None:
    """Idempotent upgrades for pre-sweeps DBs: ALTER-ADD columns; copy-rebuild of campaign when its kind CHECK predates the sweep kinds."""
    if not _has_column(conn, "review_lens_verdict", "round_id"):
        conn.execute(
            "ALTER TABLE review_lens_verdict "
            "ADD COLUMN round_id INTEGER REFERENCES sweep_round(id)"
        )
    if not _has_column(conn, "validation_ledger", "perf_json"):
        conn.execute(
            "ALTER TABLE validation_ledger "
            "ADD COLUMN perf_json TEXT NOT NULL DEFAULT '[]'"
        )
    needs_kind_rebuild = "perfsweep" not in _table_sql(conn, "campaign")
    if not needs_kind_rebuild and not _has_column(conn, "campaign", "spec_json"):
        conn.execute("ALTER TABLE campaign ADD COLUMN spec_json TEXT NOT NULL DEFAULT ''")
        conn.execute("ALTER TABLE campaign ADD COLUMN spec_digest TEXT NOT NULL DEFAULT ''")
    if needs_kind_rebuild:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("DROP TABLE IF EXISTS campaign_new")
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                CREATE TABLE campaign_new (
                  id           INTEGER PRIMARY KEY AUTOINCREMENT,
                  project_id   INTEGER NOT NULL REFERENCES project(id),
                  name         TEXT NOT NULL UNIQUE,
                  kind         TEXT NOT NULL CHECK (kind IN
                                 ('bugsweep','perfsweep','featuresweep','slopsweep','release')),
                  objective    TEXT NOT NULL DEFAULT '',
                  time_window  TEXT NOT NULL DEFAULT '',
                  status       TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','closed')),
                  base_commit  TEXT NOT NULL DEFAULT '',
                  spec_json    TEXT NOT NULL DEFAULT '',
                  spec_digest  TEXT NOT NULL DEFAULT '',
                  created_at   TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            cols = "id, project_id, name, kind, objective, time_window, status, base_commit, created_at"
            conn.execute(
                f"INSERT INTO campaign_new({cols}) SELECT {cols} FROM campaign"
            )
            conn.execute("DROP TABLE campaign")
            conn.execute("ALTER TABLE campaign_new RENAME TO campaign")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_campaign_project ON campaign(project_id)"
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

def _finding_row(conn: sqlite3.Connection, campaign: str, slug: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM finding WHERE campaign_id=? AND slug=?",
        (get_campaign(campaign)["id"], slug),
    ).fetchone()
    if row is None:
        raise LookupError(f"no finding {slug!r} in campaign {campaign!r}")
    return row

def _check_no_go(kind: str, value: str, no_go_reason: str | None) -> None:
    if value == "no_go":
        if no_go_reason is None:
            raise ValueError(
                f"{kind} 'no_go' requires a no_go_reason from {NO_GO_REASONS}"
            )
        if no_go_reason not in NO_GO_REASONS:
            raise ValueError(
                f"unknown no_go_reason {no_go_reason!r}; expected one of {NO_GO_REASONS}"
            )
    elif no_go_reason is not None:
        raise ValueError(f"no_go_reason is only valid with {kind} 'no_go'")

def _per_lens(rows: list[dict]) -> dict[str, dict[str, int]]:
    per_lens: dict[str, dict[str, int]] = {}
    for r in rows:
        d = per_lens.setdefault(r["lens"], {"CONFIRM": 0, "REFUTE": 0, "repairs": 0})
        if r["repair_of"] is not None:
            d["repairs"] += 1
        else:
            d[r["verdict"]] += 1
    return per_lens

def create_campaign(
    *,
    project: str,
    name: str,
    kind: str,
    objective: str = "",
    time_window: str = "",
    base_commit: str = "",
    spec: dict | None = None,
) -> int:
    """``spec`` is validated as a SweepSpec, must agree with ``kind``, and is frozen onto the row as canonical JSON + digest."""
    if kind not in CAMPAIGN_KINDS:
        raise ValueError(f"kind must be one of {CAMPAIGN_KINDS}, got {kind!r}")
    spec_json = ""
    spec_digest = ""
    if spec is not None:
        from bin import sweep_spec as sweep_spec_mod

        validated = sweep_spec_mod.validate_spec(spec)
        if validated.kind != kind:
            raise ValueError(
                f"campaign kind {kind!r} does not match spec.kind {validated.kind!r}"
            )
        spec_json = validated.canonical()
        spec_digest = validated.digest()
    from bin import catalog

    pid = catalog.get_project(project)["id"]
    with dbutil.connect() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO campaign(project_id, name, kind, objective, "
                "time_window, base_commit, spec_json, spec_digest) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (pid, name, kind, objective, time_window, base_commit,
                 spec_json, spec_digest),
            )
        except sqlite3.IntegrityError:
            raise ValueError(f"campaign {name!r} already exists")
        conn.commit()
        return cur.lastrowid


def _campaign_domain_name(name: str, *, digest: bool = False) -> str:
    stem = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "campaign"
    suffix = "-review"
    if digest:
        suffix = f"-{hashlib.sha256(name.encode('utf-8')).hexdigest()[:8]}{suffix}"
    return f"{stem[: 64 - len(suffix)].rstrip('-')}{suffix}"


def _campaign_corpus_source(campaign_id: int) -> dict:
    return {
        "kind": "sqlite",
        "path": str(dbutil.db_path()),
        "artifact": "work-order",
        "query": (
            "SELECT slug AS id, "
            "trim(CASE WHEN title<>'' THEN title ELSE slug END || char(10) || char(10) || "
            "CASE WHEN root_cause<>'' THEN 'Observed root cause: ' || root_cause ELSE '' END || "
            "char(10) || CASE WHEN dedup_notes<>'' THEN 'Deduplication: ' || dedup_notes ELSE '' END) "
            "AS text, "
            f"'campaign:' || (SELECT name FROM campaign WHERE id={campaign_id}) || "
            "'/finding/' || slug AS source_ref "
            f"FROM finding WHERE campaign_id={campaign_id} AND state<>'no_go' ORDER BY slug"
        ),
    }


def _linked_domain(conn: sqlite3.Connection, campaign_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT d.id,d.name,d.status FROM campaign_domain_link l "
        "JOIN domain d ON d.id=l.domain_id WHERE l.campaign_id=?",
        (campaign_id,),
    ).fetchone()


def _unlinked_prefix_domain(
    conn: sqlite3.Connection, campaign_name: str
) -> sqlite3.Row | None:
    rows = conn.execute(
        "SELECT d.id,d.name,d.status FROM domain d "
        "LEFT JOIN campaign_domain_link l ON l.domain_id=d.id "
        "WHERE d.status='active' AND l.domain_id IS NULL ORDER BY d.id",
    ).fetchall()
    matches = [row for row in rows if str(row["name"]).startswith(campaign_name)]
    return matches[0] if len(matches) == 1 else None


def _available_campaign_domain_name(
    conn: sqlite3.Connection, campaign_name: str
) -> str:
    preferred = _campaign_domain_name(campaign_name)
    if conn.execute("SELECT 1 FROM domain WHERE name=?", (preferred,)).fetchone() is None:
        return preferred
    fallback = _campaign_domain_name(campaign_name, digest=True)
    if conn.execute("SELECT 1 FROM domain WHERE name=?", (fallback,)).fetchone() is None:
        return fallback
    raise ValueError(
        f"cannot provision a review domain for {campaign_name!r}: "
        f"both {preferred!r} and {fallback!r} already exist"
    )


def _sync_campaign_prompts(domain_name: str) -> None:
    from bin import prompts

    for name, text in (("card-generator", CAMPAIGN_GENERATOR_PROMPT),
                       ("judge-instructions", CAMPAIGN_JUDGE_PROMPT)):
        prompts.push(f"{name}:{domain_name}", text, labels=["production"])


def ensure_campaign_domain(
    campaign: str,
    *,
    actor: str | None = None,
    identity_source: str | None = None,
    source: str = "campaign-domain-provisioner",
    sync_prompts: bool = True,
) -> dict:
    """The campaign's explicit review domain, created when absent: a legacy campaign with exactly one unclaimed active prefix domain adopts it, else a finding-backed domain is created; the first authoritative operator becomes owner of a memberless campaign."""
    from bin import domains

    principal = _authoritative_actor(actor, action="campaign domain provisioning")
    identity_source = _identity_source(identity_source)
    source = source.strip()
    if not source:
        raise ValueError("campaign domain provisioning source must be non-empty")
    init()
    with dbutil.connect(immediate=True) as conn:
        camp = conn.execute(
            "SELECT id,name,status FROM campaign WHERE name=?", (campaign,)
        ).fetchone()
        if camp is None:
            raise LookupError(f"no campaign named {campaign!r}")
        if camp["status"] != "active":
            raise ValueError(f"campaign {campaign!r} is not active")

        members = conn.execute(
            "SELECT user_id,role FROM campaign_loop_member WHERE campaign_id=?",
            (camp["id"],),
        ).fetchall()
        if not members:
            conn.execute(
                "INSERT INTO campaign_loop_member"
                "(campaign_id,user_id,role,notifications) VALUES (?,?,'owner',1)",
                (camp["id"], principal),
            )
        elif not any(
            row["user_id"] == principal and row["role"] in ("owner", "editor")
            for row in members
        ):
            raise ValueError("campaign domain provisioning requires an owner or editor")

        linked = _linked_domain(conn, int(camp["id"]))
        if linked is None:
            linked = _unlinked_prefix_domain(conn, str(camp["name"]))
            if linked is None:
                domain_name = _available_campaign_domain_name(conn, str(camp["name"]))
                cur = conn.execute(
                    "INSERT INTO domain"
                    "(name,description,generator_prompt,judge_prompt,rubric,corpus_source) "
                    "VALUES (?,?,?,?,?,?)",
                    (
                        domain_name,
                        f"Execution priority for findings in campaign {camp['name']}",
                        f"card-generator:{domain_name}",
                        f"judge-instructions:{domain_name}",
                        domains.default_rubric(),
                        json.dumps(_campaign_corpus_source(int(camp["id"]))),
                    ),
                )
                linked = conn.execute(
                    "SELECT id,name,status FROM domain WHERE id=?", (cur.lastrowid,)
                ).fetchone()
            conn.execute(
                "INSERT INTO campaign_domain_link"
                "(campaign_id,domain_id,created_by,identity_source,source) "
                "VALUES (?,?,?,?,?)",
                (camp["id"], linked["id"], principal, identity_source, source),
            )
        conn.commit()

    record = campaign_domain(campaign)
    if record is None:
        raise RuntimeError(f"campaign domain link for {campaign!r} disappeared")
    if sync_prompts:
        _sync_campaign_prompts(str(record["domain"]))
    return {"campaign": campaign, **record}


def campaign_domain(campaign: str) -> dict | None:
    """The explicit campaign-domain link with provenance, if any."""
    init()
    with dbutil.connect() as conn:
        row = conn.execute(
            "SELECT d.id AS domain_id,d.name AS domain,d.status,"
            "l.created_by,l.identity_source,l.source,l.created_at "
            "FROM campaign_domain_link l "
            "JOIN campaign c ON c.id=l.campaign_id "
            "JOIN domain d ON d.id=l.domain_id WHERE c.name=?",
            (campaign,),
        ).fetchone()
        return dict(row) if row is not None else None


def get_sweep_spec(name: str):
    """Validated SweepSpec, or None for pre-spec campaigns."""
    camp = get_campaign(name)
    if not camp.get("spec_json"):
        return None
    from bin import sweep_spec as sweep_spec_mod

    return sweep_spec_mod.validate_spec(json.loads(camp["spec_json"]))

def get_campaign(name: str) -> dict:
    with dbutil.connect() as conn:
        row = conn.execute("SELECT * FROM campaign WHERE name=?", (name,)).fetchone()
        if row is None:
            raise LookupError(f"no campaign named {name!r}")
        return dbutil.row_to_dict(row)

def list_campaigns(status: str = "active") -> list[dict]:
    with dbutil.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM campaign WHERE status=? ORDER BY name", (status,)
        ).fetchall()
        return [dbutil.row_to_dict(r) for r in rows]

def close_campaign(name: str) -> None:
    """Fail-closed: an OPEN round blocks the close; a sweep that exhausted ``rounds.max`` without converging needs a disposition (``dispose_finding``) on every non-terminal finding."""
    camp = get_campaign(name)
    rounds = list_rounds(name)
    if any(r["status"] == "open" for r in rounds):
        raise ValueError(f"campaign {name!r} has an open round; close it first")
    spec = get_sweep_spec(name)
    at_cap_unconverged = (
        spec is not None
        and len(rounds) >= spec.rounds.max
        and bool(rounds)
        and rounds[-1]["outcome"] == "not_converged"
    )
    if at_cap_unconverged:
        disposed = set(campaign_dispositions(name))
        undisposed = [
            f["slug"]
            for f in list_findings(name)
            if f["state"] not in TERMINAL_STATES and f["slug"] not in disposed
        ]
        if undisposed:
            raise ValueError(
                f"campaign {name!r} hit rounds.max without converging; "
                "human tie-break required — dispose_finding() each of: "
                + ", ".join(undisposed)
            )
    with dbutil.connect() as conn:
        conn.execute("UPDATE campaign SET status='closed' WHERE id=?", (camp["id"],))
        conn.commit()


def dispose_finding(
    campaign: str,
    slug: str,
    *,
    decision: str,
    rationale: str,
    no_go_reason: str | None = None,
) -> int:
    """Human tie-break, append-only, latest row wins; ``rationale`` REQUIRED. ``no_go`` also moves the finding to terminal (reason mandatory); ``ship_anyway``/``needs_fix`` leave the state alone. Ledger row and state change commit in ONE transaction."""
    operator = _authoritative_actor(None, action="finding disposition")
    if decision not in DISPOSITIONS:
        raise ValueError(f"decision must be one of {DISPOSITIONS}, got {decision!r}")
    if not rationale.strip():
        raise ValueError("a disposition requires a non-empty rationale")
    _check_no_go("decision", decision, no_go_reason)
    cid = get_campaign(campaign)["id"]
    with dbutil.connect(immediate=True) as conn:
        frow = conn.execute(
            "SELECT id, state FROM finding WHERE campaign_id=? AND slug=?",
            (cid, slug),
        ).fetchone()
        if frow is None:
            raise LookupError(f"no finding {slug!r} in campaign {campaign!r}")
        cur = conn.execute(
            "INSERT INTO finding_disposition"
            "(finding_id, decision, rationale, decided_by) VALUES (?, ?, ?, ?)",
            (frow["id"], decision, rationale, operator),
        )
        if decision == "no_go" and frow["state"] not in TERMINAL_STATES:
            conn.execute(
                "UPDATE finding SET state='no_go', no_go_reason=?, "
                "updated_at=datetime('now') WHERE id=?",
                (no_go_reason, frow["id"]),
            )
        conn.commit()
        return cur.lastrowid


def campaign_dispositions(campaign: str) -> dict[str, dict]:
    """{slug: latest disposition row}."""
    cid = get_campaign(campaign)["id"]
    with dbutil.connect() as conn:
        rows = conn.execute(
            "SELECT f.slug, d.* FROM finding_disposition d "
            "JOIN finding f ON f.id = d.finding_id "
            "WHERE f.campaign_id=? ORDER BY d.id",
            (cid,),
        ).fetchall()
    latest: dict[str, dict] = {}
    for r in rows:
        d = dict(r)
        latest[d.pop("slug")] = d
    return latest


def export_corpus(campaign: str, out_dir: str) -> list[str]:
    """Write each finding's signal evidence as ``<out_dir>/<slug>.md`` (deterministic overwrite) so a sweep's frozen corpus can feed a /brackets pair tournament."""
    from bin import catalog

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    for f in list_findings(campaign):
        if not re.fullmatch(r"[A-Za-z0-9._-]+", f["slug"]) or f["slug"].startswith("."):
            raise ValueError(
                f"refusing to export finding slug {f['slug']!r}: not a safe "
                "filename (path separators / dotfiles are excluded)"
            )
        dossier = get_finding(campaign, f["slug"])
        excerpts = []
        for ev in dossier["evidence"]:
            if ev["role"] != "signal":
                continue
            payload = json.loads(catalog.get_evidence_ref(ev["evidence_digest"])["body"])
            excerpts.append(
                f"<!-- {payload.get('canonical_uri', '')} -->\n"
                + payload.get("excerpt", "")
            )
        if not excerpts:
            continue
        path = out / f"{f['slug']}.md"
        path.write_text(
            f"# {f['title'] or f['slug']}\n\n" + "\n\n---\n\n".join(excerpts),
            encoding="utf-8",
        )
        written.append(str(path))
    return written

def create_finding(
    *,
    campaign: str,
    slug: str,
    title: str = "",
    source_kind: str = "",
    root_cause: str = "",
    tracking_links: list | None = None,
    dedup_notes: str = "",
) -> int:
    cid = get_campaign(campaign)["id"]
    with dbutil.connect() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO finding(campaign_id, slug, title, source_kind, "
                "root_cause, tracking_links, dedup_notes) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    cid,
                    slug,
                    title,
                    source_kind,
                    root_cause,
                    json.dumps(tracking_links or []),
                    dedup_notes,
                ),
            )
        except sqlite3.IntegrityError:
            raise ValueError(f"finding {slug!r} already exists in campaign {campaign!r}")
        conn.commit()
        return cur.lastrowid

def get_finding(campaign: str, slug: str) -> dict:
    """Finding with evidence links, lens verdicts and validation rows attached."""
    with dbutil.connect() as conn:
        d = dbutil.row_to_dict(_finding_row(conn, campaign, slug), ("tracking_links",))
        d["evidence"] = [
            dict(r)
            for r in conn.execute(
                "SELECT evidence_digest, role FROM finding_evidence "
                "WHERE finding_id=? ORDER BY role, evidence_digest",
                (d["id"],),
            )
        ]
        d["lens_verdicts"] = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM review_lens_verdict WHERE finding_id=? ORDER BY id",
                (d["id"],),
            )
        ]
        d["validation"] = [
            dbutil.row_to_dict(r, ("harness_notes", "perf_json"))
            for r in conn.execute(
                "SELECT * FROM validation_ledger WHERE finding_id=? ORDER BY id",
                (d["id"],),
            )
        ]
        return d

def list_findings(campaign: str, *, state: str | None = None) -> list[dict]:
    cid = get_campaign(campaign)["id"]
    q = "SELECT * FROM finding WHERE campaign_id=?"
    args: tuple = (cid,)
    if state is not None:
        if state not in STATES:
            raise ValueError(f"unknown state {state!r}; expected one of {STATES}")
        q += " AND state=?"
        args += (state,)
    q += " ORDER BY slug"
    with dbutil.connect() as conn:
        rows = conn.execute(q, args).fetchall()
        return [dbutil.row_to_dict(r, ("tracking_links",)) for r in rows]

def set_finding_state(
    campaign: str,
    slug: str,
    state: str,
    *,
    no_go_reason: str | None = None,
    root_cause: str | None = None,
) -> None:
    """``state`` must be in the taxonomy; ``no_go`` REQUIRES a ``no_go_reason`` (rejected on any other state); terminal states are STICKY (silent no-op)."""
    if state not in STATES:
        raise ValueError(f"unknown state {state!r}; expected one of {STATES}")
    _check_no_go("state", state, no_go_reason)
    with dbutil.connect() as conn:
        row = _finding_row(conn, campaign, slug)
        if row["state"] in TERMINAL_STATES:
            return
        sets = ["state=?", "no_go_reason=?", "updated_at=datetime('now')"]
        args: list[Any] = [state, no_go_reason]
        if root_cause is not None:
            sets.append("root_cause=?")
            args.append(root_cause)
        args.append(row["id"])
        conn.execute(f"UPDATE finding SET {', '.join(sets)} WHERE id=?", args)
        conn.commit()

def link_finding_evidence(
    campaign: str, slug: str, evidence_digest: str, *, role: str = "signal"
) -> None:
    """Digest must exist in evidence_ref (FK: sqlite3.IntegrityError on a dangling digest). Re-linking the same (digest, role) is a no-op."""
    if role not in EVIDENCE_ROLES:
        raise ValueError(f"role must be one of {EVIDENCE_ROLES}, got {role!r}")
    fid = _finding_id(campaign, slug)
    with dbutil.connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO finding_evidence"
            "(finding_id, evidence_digest, role) VALUES (?, ?, ?)",
            (fid, evidence_digest, role),
        )
        conn.commit()

def _finding_id(campaign: str, slug: str) -> int:
    with dbutil.connect() as conn:
        return int(_finding_row(conn, campaign, slug)["id"])

def add_lens_verdict(
    campaign: str,
    slug: str,
    *,
    lens: str,
    verdict: str,
    rationale: str = "",
    repair_of: int | None = None,
) -> int:
    """``repair_of``: a REFUTE may be answered by AT MOST ONE later verdict (checked here,
backstopped by a unique partial index). Round attachment, repair checks and insert run
in ONE ``BEGIN IMMEDIATE``; a schema trigger refuses inserts into a non-open round.
With a SweepSpec, REFUSES verdicts outside an open round, lens names outside the panel,
and repairs when ``repair_max_cycles_per_finding: 0``. Empty lens names always refused.
    """
    if verdict not in VERDICTS:
        raise ValueError(f"verdict must be one of {VERDICTS}, got {verdict!r}")
    lens = lens.strip()
    if not lens:
        raise ValueError("lens must be non-empty")
    spec = get_sweep_spec(campaign)
    if spec is not None:
        panel = {l.name for l in spec.panel.lenses}
        if lens not in panel:
            raise ValueError(
                f"lens {lens!r} is not in the sweep panel "
                f"({', '.join(sorted(panel))})"
            )
        if repair_of is not None and spec.rounds.repair_max_cycles_per_finding == 0:
            raise ValueError(
                "sweep spec forbids repairs (rounds.repair_max_cycles_per_finding: 0)"
            )
    cid = get_campaign(campaign)["id"]
    with dbutil.connect(immediate=True) as conn:
        frow = conn.execute(
            "SELECT id FROM finding WHERE campaign_id=? AND slug=?", (cid, slug)
        ).fetchone()
        if frow is None:
            raise LookupError(f"no finding {slug!r} in campaign {campaign!r}")
        fid = int(frow["id"])
        rrow = conn.execute(
            "SELECT id FROM sweep_round WHERE campaign_id=? AND status='open'",
            (cid,),
        ).fetchone()
        round_id = rrow["id"] if rrow else None
        if round_id is None and spec is not None:
            raise ValueError(
                f"campaign {campaign!r} has a sweep spec but no open round; "
                "call open_round() first — spec'd sweeps batch verdicts per round"
            )
        if repair_of is not None:
            target = conn.execute(
                "SELECT id, finding_id, verdict, repair_of "
                "FROM review_lens_verdict WHERE id=?",
                (repair_of,),
            ).fetchone()
            if target is None:
                raise LookupError(f"no review_lens_verdict with id {repair_of}")
            if target["finding_id"] != fid:
                raise ValueError(
                    f"repair_of {repair_of} belongs to a different finding"
                )
            if target["verdict"] != "REFUTE":
                raise ValueError("repair_of must reference a REFUTE verdict")
            if target["repair_of"] is not None:
                raise ValueError(
                    "one-repair-cycle rule: cannot repair a repair "
                    f"(verdict {repair_of} is itself a repair)"
                )
            existing = conn.execute(
                "SELECT id FROM review_lens_verdict WHERE repair_of=?",
                (repair_of,),
            ).fetchone()
            if existing is not None:
                raise ValueError(
                    "one-repair-cycle rule: REFUTE "
                    f"{repair_of} already repaired by verdict {existing['id']}"
                )
        cur = conn.execute(
            "INSERT INTO review_lens_verdict"
            "(finding_id, lens, verdict, rationale, repair_of, round_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (fid, lens, verdict, rationale, repair_of, round_id),
        )
        conn.commit()
        return cur.lastrowid

def current_open_round(campaign: str) -> dict | None:
    cid = get_campaign(campaign)["id"]
    with dbutil.connect() as conn:
        row = conn.execute(
            "SELECT * FROM sweep_round WHERE campaign_id=? AND status='open'",
            (cid,),
        ).fetchone()
        return dbutil.row_to_dict(row, ("summary",)) if row else None

def list_rounds(campaign: str) -> list[dict]:
    cid = get_campaign(campaign)["id"]
    with dbutil.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM sweep_round WHERE campaign_id=? ORDER BY round_no",
            (cid,),
        ).fetchall()
        return [dbutil.row_to_dict(r, ("summary",)) for r in rows]

def open_round(campaign: str) -> dict:
    """Refuses when a round is already open, the campaign is closed, or the spec's ``rounds.max`` is exhausted (loud error)."""
    camp = get_campaign(campaign)
    if camp["status"] != "active":
        raise ValueError(f"campaign {campaign!r} is {camp['status']}")
    spec = get_sweep_spec(campaign)
    with dbutil.connect(immediate=True) as conn:
        rows = conn.execute(
            "SELECT status FROM sweep_round WHERE campaign_id=?", (camp["id"],)
        ).fetchall()
        if any(r["status"] == "open" for r in rows):
            raise ValueError(f"campaign {campaign!r} already has an open round")
        round_no = len(rows) + 1
        if spec is not None and round_no > spec.rounds.max:
            raise ValueError(
                f"rounds.max ({spec.rounds.max}) reached for campaign "
                f"{campaign!r}; close out with a terminal decision instead of "
                "opening another round"
            )
        cur = conn.execute(
            "INSERT INTO sweep_round(campaign_id, round_no) VALUES (?, ?)",
            (camp["id"], round_no),
        )
        conn.commit()
        rid = cur.lastrowid
    return {"id": rid, "round_no": round_no}

def _round_batch_stats(conn: sqlite3.Connection, round_id: int) -> dict:
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT lens, verdict, repair_of FROM review_lens_verdict "
            "WHERE round_id=?",
            (round_id,),
        )
    ]
    new_confirms = sum(
        1 for r in rows if r["repair_of"] is None and r["verdict"] == "CONFIRM"
    )
    return {"per_lens": _per_lens(rows), "new_confirms": new_confirms, "verdicts": len(rows)}

def close_round(campaign: str, *, dataset_run_id: str = "") -> dict:
    """Close the open round and compute convergence. ``rounds.batching: required``: every
panel lens must have reported this round, else refuse. Criteria:
``no_new_confirmed_findings`` (no non-repair CONFIRM this round) or
``all_findings_settled`` (every finding terminal).
    """
    camp = get_campaign(campaign)
    spec = get_sweep_spec(campaign)
    with dbutil.connect(immediate=True) as conn:
        rrow = conn.execute(
            "SELECT id, round_no FROM sweep_round WHERE campaign_id=? "
            "AND status='open'",
            (camp["id"],),
        ).fetchone()
        if rrow is None:
            raise ValueError(f"campaign {campaign!r} has no open round")
        rnd = {"id": rrow["id"], "round_no": rrow["round_no"]}
        stats = _round_batch_stats(conn, rnd["id"])
        if spec is not None and spec.rounds.batching == "required":
            missing = [
                lens.name
                for lens in spec.panel.lenses
                if lens.name not in stats["per_lens"]
            ]
            if missing:
                raise ValueError(
                    f"round {rnd['round_no']} incomplete: no verdict from "
                    f"lens(es) {', '.join(missing)} — batching is required"
                )
        criterion = (
            spec.rounds.convergence if spec is not None else "no_new_confirmed_findings"
        )
        if criterion == "no_new_confirmed_findings":
            converged = stats["new_confirms"] == 0
        else:
            open_findings = conn.execute(
                "SELECT COUNT(*) AS n FROM finding WHERE campaign_id=? "
                f"AND state NOT IN ({','.join('?' * len(TERMINAL_STATES))})",
                (camp["id"], *TERMINAL_STATES),
            ).fetchone()["n"]
            converged = open_findings == 0
        outcome = "converged" if converged else "not_converged"
        summary = dict(stats, criterion=criterion)
        conn.execute(
            "UPDATE sweep_round SET status='closed', outcome=?, summary=?, "
            "dataset_run_id=?, closed_at=datetime('now') WHERE id=?",
            (outcome, json.dumps(summary), dataset_run_id, rnd["id"]),
        )
        conn.commit()
    return {"round_no": rnd["round_no"], "outcome": outcome, "summary": summary}

def sweep_metrics(campaign: str) -> dict:
    """Read-only rollup: rounds run / converged-at, per-lens REFUTE and repair rates, NO_GO breakdown, terminal-state counts."""
    camp = get_campaign(campaign)
    rounds = list_rounds(campaign)
    converged_at = next(
        (r["round_no"] for r in rounds if r["outcome"] == "converged"), None
    )
    with dbutil.connect() as conn:
        per_lens = _per_lens([
            dict(r)
            for r in conn.execute(
                "SELECT v.lens, v.verdict, v.repair_of FROM review_lens_verdict v "
                "JOIN finding f ON f.id = v.finding_id WHERE f.campaign_id=?",
                (camp["id"],),
            )
        ])
        no_go = {
            r["no_go_reason"]: r["n"]
            for r in conn.execute(
                "SELECT no_go_reason, COUNT(*) AS n FROM finding "
                "WHERE campaign_id=? AND state='no_go' GROUP BY no_go_reason",
                (camp["id"],),
            )
        }
        states = dict(conn.execute(
            "SELECT state, COUNT(*) AS n FROM finding WHERE campaign_id=? GROUP BY state",
            (camp["id"],),
        ).fetchall())
    for d in per_lens.values():
        top = d["CONFIRM"] + d["REFUTE"]
        d["refute_rate"] = round(d["REFUTE"] / top, 3) if top else 0.0
        d["repair_rate"] = round(d["repairs"] / d["REFUTE"], 3) if d["REFUTE"] else 0.0
    return {
        "campaign": camp["name"],
        "kind": camp["kind"],
        "rounds_run": len(rounds),
        "converged_at_round": converged_at,
        "per_lens": per_lens,
        "no_go_breakdown": no_go,
        "state_counts": states,
    }

def add_validation_row(
    campaign: str,
    slug: str,
    *,
    red_intended: int = 0,
    red_observed: int = 0,
    green_total: int = 0,
    green_passed: int = 0,
    guards: int = 0,
    harness_notes: dict | None = None,
    perf: list | None = None,
) -> int:
    """Append one RED/GREEN run as-is (never a boolean). ``perf`` entries are ``{metric, measured, budget, direction}`` ('max': measured <= budget passes; 'min' the reverse); shape validated here, pass/fail derived at read time."""
    fid = _finding_id(campaign, slug)
    perf_rows = []
    for entry in perf or []:
        missing = {"metric", "measured", "budget"} - set(entry)
        if missing:
            raise ValueError(f"perf entry missing keys {sorted(missing)}: {entry!r}")
        direction = entry.get("direction", "max")
        if direction not in ("max", "min"):
            raise ValueError(f"perf direction must be 'max' or 'min', got {direction!r}")
        perf_rows.append(
            {
                "metric": str(entry["metric"]),
                "measured": float(entry["measured"]),
                "budget": float(entry["budget"]),
                "direction": direction,
            }
        )
    with dbutil.connect() as conn:
        cur = conn.execute(
            "INSERT INTO validation_ledger(finding_id, red_intended, "
            "red_observed, green_total, green_passed, guards, harness_notes, "
            "perf_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                fid,
                int(red_intended),
                int(red_observed),
                int(green_total),
                int(green_passed),
                int(guards),
                json.dumps(harness_notes or {}),
                json.dumps(perf_rows),
            ),
        )
        conn.commit()
        return cur.lastrowid

def perf_within_budget(entry: dict) -> bool:
    if entry["direction"] == "min":
        return entry["measured"] >= entry["budget"]
    return entry["measured"] <= entry["budget"]

def _lens_summary(verdicts: list[dict]) -> str:
    """'CONFIRM ×2', 'CONFIRM ×2 + REFUTE→repaired', 'REFUTE ×2 open', '—'."""
    top = [v for v in verdicts if v["repair_of"] is None]
    repaired_ids = {v["repair_of"] for v in verdicts if v["repair_of"] is not None}
    confirms = sum(1 for v in top if v["verdict"] == "CONFIRM")
    refutes = [v for v in top if v["verdict"] == "REFUTE"]
    repaired = sum(1 for v in refutes if v["id"] in repaired_ids)
    open_ = len(refutes) - repaired
    parts = []
    if confirms:
        parts.append(f"CONFIRM ×{confirms}")
    if repaired:
        parts.append("REFUTE→repaired" if repaired == 1 else f"REFUTE ×{repaired}→repaired")
    if open_:
        parts.append(f"REFUTE ×{open_} open")
    return " + ".join(parts) if parts else "—"

def _validation_summary(rows: list[dict]) -> str:
    """'RED 2/2 GREEN 5/5' (+ ' + 2 guards') (+ ' PERF 1/2') from the LATEST run; '—' if none."""
    if not rows:
        return "—"
    v = rows[-1]
    s = (
        f"RED {v['red_observed']}/{v['red_intended']} "
        f"GREEN {v['green_passed']}/{v['green_total']}"
    )
    if v["guards"]:
        s += f" + {v['guards']} guards"
    perf = json.loads(v.get("perf_json") or "[]") if isinstance(v.get("perf_json"), str) else (v.get("perf_json") or [])
    if perf:
        ok = sum(1 for e in perf if perf_within_budget(e))
        s += f" PERF {ok}/{len(perf)}"
    return s

def campaign_ledger(campaign: str) -> dict:
    """INDEX.md-shaped rollup: one row per finding (slug, source, state, root cause, lens + validation summary) plus campaign-wide counts."""
    camp = get_campaign(campaign)
    rows = []
    with dbutil.connect() as conn:
        findings = conn.execute(
            "SELECT * FROM finding WHERE campaign_id=? ORDER BY slug",
            (camp["id"],),
        ).fetchall()
        for f in findings:
            verdicts = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM review_lens_verdict WHERE finding_id=? ORDER BY id",
                    (f["id"],),
                )
            ]
            validation = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM validation_ledger WHERE finding_id=? ORDER BY id",
                    (f["id"],),
                )
            ]
            state = f["state"]
            if state == "no_go" and f["no_go_reason"]:
                state = f"no_go ({f['no_go_reason']})"
            rows.append(
                {
                    "slug": f["slug"],
                    "source": f["source_kind"],
                    "state": state,
                    "root_cause": f["root_cause"],
                    "review": _lens_summary(verdicts),
                    "validation": _validation_summary(validation),
                }
            )
        by_state = dict(conn.execute(
            "SELECT state, COUNT(*) AS n FROM finding WHERE campaign_id=? GROUP BY state",
            (camp["id"],),
        ).fetchall())
    return {
        "campaign": camp["name"],
        "kind": camp["kind"],
        "status": camp["status"],
        "base_commit": camp["base_commit"],
        "findings": rows,
        "counts": by_state,
    }

def main(argv: list[str] | None = None) -> int:
    default = {"default": ""}
    p = subcommands(__doc__.splitlines()[0], [
        ("init", (), "apply the shared schema (idempotent)"),
        ("create-campaign", [
            "--project", "--name", ("--kind", {"required": True, "choices": CAMPAIGN_KINDS}),
            ("--objective", default), ("--time-window", default), ("--base-commit", default),
            ("--spec-file", {"help": "JSON SweepSpec file"}),
            ("--with-domain", {"action": "store_true",
                               "help": "create and provenance-link the campaign's review domain"}),
        ]),
        ("ensure-domain", ["--campaign", ("--source", {"default": "campaign-domain-cli"})]),
        ("get-campaign", ["--name"]),
        ("list-campaigns", [("--status", {"default": "active"})]),
        ("close-campaign", ["--name"]),
        ("create-finding", ["--campaign", "--slug", ("--title", default), ("--source-kind", default),
                            ("--root-cause", default), ("--dedup-notes", default)]),
        ("get-finding", ["--campaign", "--slug"]),
        ("list-findings", ["--campaign", ("--state", {})]),
        ("set-finding-state", ["--campaign", "--slug", "--state", ("--no-go-reason", {})]),
        ("ledger", ["--campaign"]),
        ("open-round", ["--campaign"]),
        ("close-round", ["--campaign", ("--dataset-run-id", default)]),
        *((name, ["--campaign"]) for name in ("rounds", "metrics", "get-spec", "ingest-from-spec")),
        ("dispose-finding", ["--campaign", "--slug",
                             ("--decision", {"required": True, "choices": DISPOSITIONS}),
                             "--rationale", ("--no-go-reason", {})]),
        ("dispositions", ["--campaign"]),
        ("export-corpus", ["--campaign", "--out-dir"]),
        ("validate-spec", ["--spec-file"]),
        ("runner-pack", ["--spec-file", "--name", ("--out-dir", {"default": ".opencode"}),
                         ("--campaign", {})]),
        ("add-lens-verdict", ["--campaign", "--slug", "--lens",
                              ("--verdict", {"required": True, "choices": VERDICTS}),
                              ("--rationale", default), ("--repair-of", {"type": int})]),
    ], prog="campaigns.py")
    args = p.parse_args(argv)
    cmd = args.cmd

    if cmd == "init":
        init()
        print(f"schema applied at {dbutil.db_path()}")
    elif cmd == "create-campaign":
        spec = None
        if args.spec_file:
            spec = json.loads(Path(args.spec_file).read_text(encoding="utf-8"))
        actor = (
            _authoritative_actor(None, action="campaign creation")
            if args.with_domain
            else None
        )
        result = {
            "id": create_campaign(
                project=args.project,
                name=args.name,
                kind=args.kind,
                objective=args.objective,
                time_window=args.time_window,
                base_commit=args.base_commit,
                spec=spec,
            )
        }
        if args.with_domain:
            result["review_domain"] = ensure_campaign_domain(
                args.name,
                actor=actor,
                source="campaign-create-cli",
                sync_prompts=False,
            )
        dbutil.print_json(result)
    elif cmd == "ensure-domain":
        dbutil.print_json(ensure_campaign_domain(args.campaign, source=args.source))
    elif cmd == "get-campaign":
        dbutil.print_json(get_campaign(args.name))
    elif cmd == "list-campaigns":
        dbutil.print_json(list_campaigns(args.status))
    elif cmd == "close-campaign":
        close_campaign(args.name)
    elif cmd == "create-finding":
        dbutil.print_json(
            {
                "id": create_finding(
                    campaign=args.campaign,
                    slug=args.slug,
                    title=args.title,
                    source_kind=args.source_kind,
                    root_cause=args.root_cause,
                    dedup_notes=args.dedup_notes,
                )
            }
        )
    elif cmd == "get-finding":
        dbutil.print_json(get_finding(args.campaign, args.slug))
    elif cmd == "list-findings":
        dbutil.print_json(list_findings(args.campaign, state=args.state))
    elif cmd == "set-finding-state":
        set_finding_state(
            args.campaign, args.slug, args.state, no_go_reason=args.no_go_reason
        )
    elif cmd == "ledger":
        dbutil.print_json(campaign_ledger(args.campaign))
    elif cmd == "open-round":
        dbutil.print_json(open_round(args.campaign))
    elif cmd == "close-round":
        dbutil.print_json(close_round(args.campaign, dataset_run_id=args.dataset_run_id))
    elif cmd == "rounds":
        dbutil.print_json(list_rounds(args.campaign))
    elif cmd == "metrics":
        dbutil.print_json(sweep_metrics(args.campaign))
    elif cmd == "get-spec":
        spec = get_sweep_spec(args.campaign)
        dbutil.print_json(spec.model_dump(mode="json") if spec else None)
    elif cmd == "ingest-from-spec":
        from bin import campaign_intake

        dbutil.print_json(campaign_intake.ingest_from_spec(args.campaign))
    elif cmd == "dispose-finding":
        dbutil.print_json(
            {
                "id": dispose_finding(
                    args.campaign,
                    args.slug,
                    decision=args.decision,
                    rationale=args.rationale,
                    no_go_reason=args.no_go_reason,
                )
            }
        )
    elif cmd == "dispositions":
        dbutil.print_json(campaign_dispositions(args.campaign))
    elif cmd == "export-corpus":
        dbutil.print_json(export_corpus(args.campaign, args.out_dir))
    elif cmd == "validate-spec":
        from bin import sweep_spec as sweep_spec_mod

        validated = sweep_spec_mod.validate_spec(
            json.loads(Path(args.spec_file).read_text(encoding="utf-8"))
        )
        dbutil.print_json({"kind": validated.kind, "digest": validated.digest()})
    elif cmd == "runner-pack":
        from bin import runner_pack

        dbutil.print_json(
            {
                "written": runner_pack.generate(
                    json.loads(Path(args.spec_file).read_text(encoding="utf-8")),
                    name=args.name,
                    out_dir=args.out_dir,
                    campaign=args.campaign,
                )
            }
        )
    elif cmd == "add-lens-verdict":
        dbutil.print_json(
            {
                "id": add_lens_verdict(
                    args.campaign,
                    args.slug,
                    lens=args.lens,
                    verdict=args.verdict,
                    rationale=args.rationale,
                    repair_of=args.repair_of,
                )
            }
        )
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
