# ADR 0001 — Persistence architecture for the project-landscape catalog

- Status: Proposed
- Date: 2026-08-17
- Deciders: 2-person team (data-tournaments)
- Relates to: `docs/plans/unity-explorer-release-platform.md` Phase 0a (lines 29–32),
  Phase 1 (lines 41–44); `docs/research/context-platform-survey-2026.md`;
  `docs/research/durable-workflow-orchestration-2026.md`
- Companion: ADR 0002 (content-addressed artifact storage)

## Context

The project-landscape catalog (`ProjectCatalog → LandscapeSnapshot →
ContextPack → WorkOrder/WorkflowSpec → Temporal WorkflowRun → sandbox
execution`, plan lines 19–24) needs Phase 1 persistence for Project,
Component, Source, Capability, Skill, Environment, Policy, EvidenceRef,
LandscapeSnapshot, ContextPack, WorkflowSpec, WorkflowRun. This ADR decides
where those rows live and who owns the schema. Every inventory claim was
verified against the cited file/line at commit `29ff4ef`.

## 1. Inventory — current storage topology (verified)

### 1.1 Schema ownership: Python

- Single fabric DB at `$DATA_TOURNAMENTS_HOME/judgements.db`
  (`bin/judgement.py:64–65`: `DATA_HOME = Path(os.environ.get("DATA_TOURNAMENTS_HOME",
  "/tmp/data-tournaments"))`, `DB_PATH = DATA_HOME / "judgements.db"`).
- DDL source of truth: `bin/judgement_schema.sql`, applied by
  `bin/judgement.py init_db()` (`bin/judgement.py:178–192`): `mkdir -p` the
  home, `conn.executescript(schema_sql)`, then `_migrate_pending_judgement(conn)`
  and `bin.optimizer_runs.init()`.
- Migration style is idempotent bootstrap: every table is `CREATE TABLE IF NOT
  EXISTS` (`bin/judgement_schema.sql:20,39,60,85,114`); post-v0 columns via
  `PRAGMA table_info` check + `ALTER TABLE` (`bin/judgement.py:289–296`,
  adding `pending_judgement.domain_id`). No migration ledger/version table.
- Intent stated in both runtimes: `bin/judgement.py:19–20` ("The schema lives
  at bin/judgement_schema.sql so Python and Elixir can both reference it as the
  single source of truth"); `ui/lib/tournament_ui/judgement.ex:14–18` ("The
  Python side is the source of truth for schema bootstrap; if the fabric DB
  doesn't exist when the UI starts, we don't try to create it here — surfaces
  a banner instead").
- `bin/optimizer_runs.py:32–48` defines `optimizer_run` (`CREATE TABLE IF NOT
  EXISTS`) in the same DB (`_db_path()`, `bin/optimizer_runs.py:51–53`;
  idempotent `init()`, `:62–65`). `bin/domains.py:15–24` opens the same DB
  (`_db_path()`, `_connect()` with `PRAGMA foreign_keys = ON`) for domain CRUD.

### 1.2 Tables today (`bin/judgement_schema.sql` + `bin/optimizer_runs.py`)

| Table | Where defined | Notes |
|---|---|---|
| `eval_template` | `judgement_schema.sql:20–34` | versioned rubrics; JSON `output_definition`; `UNIQUE(name, version)` |
| `job_configuration` | `judgement_schema.sql:39–53` | rubric×rater binding; JSON `rater_config` |
| `pending_judgement` | `judgement_schema.sql:60–80` | queue rows; JSON `trace_payload`; `domain_id` added by runtime migration (`judgement.py:289–296`) |
| `score` | `judgement_schema.sql:85–109` | immutable output, two rows per judgement paired by `rating_id`; JSON `metadata` |
| `domain` | `judgement_schema.sql:114–125` | named tournaments; JSON `corpus_source` |
| `optimizer_run` | `optimizer_runs.py:32–48` | run status + appended `log` text + JSON `result` |

Global pragmas: `PRAGMA foreign_keys = ON; PRAGMA journal_mode = WAL;`
(`judgement_schema.sql:16–17`).

Each tournament run also produces its own SQLite file which the UI reads
read-only (`ui/lib/tournament_ui/tournament.ex:1–8`, scanning `/tmp/*.db`) —
out of scope, but the precedent of many small SQLite run artifacts beside one
shared fabric DB.

### 1.3 How ui/ accesses SQLite: exqlite directly, no Ecto

- `ui/mix.exs:62` — `{:exqlite, "~> 0.23"}`; deps (`ui/mix.exs:41–65`) contain
  no `ecto`, `ecto_sql`, or `ecto_sqlite3`.
- Modules under `ui/lib/tournament_ui/` calling `Exqlite.Sqlite3`:
  - `judgement.ex` — read/write adapter. Reads open `mode: :readonly`
    (`judgement.ex:568`); writes use a hand-rolled `write_transaction/1`
    (`BEGIN`/`COMMIT`/`ROLLBACK`, `judgement.ex:600–622`). `submit_human/4`
    (`judgement.ex:140+`) INSERTs the two `score` rows and completes the
    pending row — Elixir already writes to the fabric DB.
  - `optimizer_runs.ex` — mostly read; `start/1` INSERTs an `optimizer_run`
    row (`optimizer_runs.ex:24–40`), then Python updates it (moduledoc,
    `optimizer_runs.ex:2–9`).
  - `domains.ex` — read-only; "Writes (create/archive) go through Python
    (`bin/domains.py`) so the Langfuse Prompts side and the SQLite side stay
    atomic" (`domains.ex:2–7`).
  - `inspect.ex` — read-only adapter for /inspect (`inspect.ex:1–18`).
  - `tournament.ex` — read-only over per-run tournament DBs.
  - `input_sources.ex` — materialises corpus rows from user-supplied DBs
    (sqlite/postgres URLs) into files (`input_sources.ex:1–25`).
- Pre-existing risk: no Elixir writer sets `busy_timeout` (grep over `ui/lib`
  and `bin` returns nothing), so a concurrent Python write transaction can
  surface as `SQLITE_BUSY` in the UI; WAL mitigates but does not eliminate it.

### 1.4 How DATA_TOURNAMENTS_HOME flows

- Python, per-module with an identical default: `bin/judgement.py:64`,
  `bin/domains.py:16`, `bin/optimizer_runs.py:52`, `bin/feedback.py:111`,
  `bin/generate_cards.py:39`, `bin/optimize.py:58`, `bin/prompts.py:43`; tests
  point it at a tmpdir (`tests/conftest.py:34`).
- Elixir: `TournamentUi.Paths.home/0` (`ui/lib/tournament_ui/paths.ex:11`)
  plus the inline pattern in `judgement.ex:26`, `domains.ex:116`,
  `optimizer_runs.ex:14`, `inspect.ex:16`, `langfuse_prompts.ex:178`.
- Shell: `bin/_env.sh:4` (`DATA_HOME="${DATA_TOURNAMENTS_HOME:-/tmp/data-tournaments}"`).
- Elixir tests set `DATA_TOURNAMENTS_HOME` and shell out to Python to init the
  DB (`ui/test/tournament_ui/judgement_test.exs:9,20,42`).

Summary: one shared SQLite file, WAL mode, Python owns DDL and idempotent
bootstrap, both runtimes read, both perform narrow writes,
`DATA_TOURNAMENTS_HOME` is the only coordination mechanism. Every fabric
feature so far (domains, judgements, optimizer runs) follows it.

## 2. Decision

Option (a): the catalog lives in the same `judgements.db`; Python remains the
sole schema owner. New tables go in `bin/judgement_schema.sql` (mutable
catalog), applied by the existing idempotent `init_db()`. Elixir gets a
read-mostly adapter `TournamentUi.Catalog` (same shape as `domains.ex`).
Immutable content-addressed artifacts (snapshots, packs) get insert-only
tables keyed by digest; large payloads live in a filesystem CAS under
`$DATA_TOURNAMENTS_HOME/cas/` (ADR 0002).

Write ownership, extending today's discipline:

| Entity group | Schema owner | Writers | Elixir role |
|---|---|---|---|
| Project, Component, Source, Capability, Skill, Environment, Policy | Python (`judgement_schema.sql`) | Python CLI/modules (`bin/catalog.py`, future) | read + narrow UI edits routed through Python, like `domains.ex` |
| EvidenceRef, LandscapeSnapshot, ContextPack, WorkflowSpec | Python | Python only (insert-only; snapshot/pack builders from Phase 0b contracts) | read-only |
| WorkflowRun | Python | Python Temporal Activities only (workflows never touch the DB — plan invariant, `unity-explorer-release-platform.md:71`) | read-only projection for the audit UI |

### Why (a)

1. Matches every existing pattern: three features already share this DB with
   this ownership split, self-documented in both runtimes
   (`judgement.py:19–20`, `judgement.ex:14–18`). A fourth is near-zero risk.
2. Both runtimes already have access: Phoenix via exqlite adapters, Python
   (generators, judges, Temporal workers) via `sqlite3`. No new driver,
   dependency or service.
3. Temporal fits without ceremony: workers are Python (no Elixir SDK,
   `docs/research/durable-workflow-orchestration-2026.md:24`), and that doc
   anticipates "Phoenix reads workflow state that Python workers project
   into" a store (`:25`). A `workflow_run` projection written by Activities in
   the fabric DB is the smallest implementation, next to the `work_order` /
   judgement rows it must join (WorkOrders are judged through the existing
   tournament machinery — plan lines 20, 50).
4. Cross-entity joins stay trivial: judging a WorkflowSpec reuses
   `pending_judgement`/`score`; ContextPack → EvidenceRef → Source → Project
   are plain FK joins, as `pending_judgement.domain_id → domain.id` is today.
5. Right-sized for 2 people: no new infra, ORM, or dual-migration story. The
   SQLITE_BUSY failure mode already exists and is addressed by hygiene.

### Concurrency hygiene shipped with this decision

- Every writer in both runtimes sets `PRAGMA busy_timeout = 5000` (or exqlite
  equivalent) on connection open — closes the §1.3 gap.
- Elixir never executes DDL.
- Writes stay short-lived and per-connection, as `write_transaction/1`
  already does (`judgement.ex:600–622`).
- Insert-only digest-keyed tables are enforced by convention plus a
  `CREATE TRIGGER ... BEFORE UPDATE ... RAISE(ABORT)` guard (§3).

### Explicitly considered and rejected

(b) Separate `catalog.sqlite`. Buys write isolation we don't need (catalog
writes are tiny and human-paced) at the cost of FK joins between catalog and
judgement fabric, which Phase 2 needs ("WorkOrders cite EvidenceRef IDs; judge
view shows cited refs", plan line 50) and which would otherwise require
`ATTACH DATABASE` in every reader in both runtimes or application-level
joins. Doubles the bootstrap story (two init paths, two "DB missing" banners).
If pack/snapshot bulk threatens the fabric DB's size, the escape valve is ADR
0002's filesystem CAS, not a second relational DB.

(c) Ecto + SQLite in Elixir. Rejected for now. The research doc's "~5 Ecto
schemas" (`context-platform-survey-2026.md:154–156, 180–182`) predates
auditing the repo; ui/ uses exqlite directly (`ui/mix.exs:62`). Adopting Ecto
means either (i) Ecto migrations own the schema — flipping ownership to the
runtime that doesn't run generators, judges, optimizer or Temporal workers,
and breaking the "pure-UI installs call `python3 bin/judgement.py init` once"
bootstrap (`judgement.ex:16–18`); or (ii) Ecto schemas as a read-mapping layer
over Python-owned DDL, adding `ecto`, `ecto_sql`, `ecto_sqlite3` and a Repo
pool to save hand-written row decoding already written six times. Changesets
and query composition are real benefits, but Phase 1's catalog UI is lists +
detail views + a few Python-routed edits. Revisit trigger: the Elixir side
becoming a first-class writer of complex catalog mutations (nested forms,
validations) — reopen as its own ADR.

(d) Postgres. Rejected for Phase 1. Solves concurrency and `jsonb` we don't
yet need; costs a running service, credentials plumbing through
`DATA_TOURNAMENTS_HOME`-style config, a Python driver, an Elixir driver
(realistically Ecto), and a dev/test bootstrap rewrite (today tests point an
env var at a tmpdir — `tests/conftest.py:34`, `judgement_test.exs:9`).
Temporal self-hosting brings its own Postgres
(`durable-workflow-orchestration-2026.md:19`), but that is Temporal's
implementation detail; piggybacking our schema on it couples the catalog to
workflow-engine ops. Revisit triggers: multi-host writers (UI and workers on
different machines), row volumes where SQLite write serialization measurably
hurts, or concurrent long transactions.

## 3. Schema sketch (DDL sketch, not final)

Conventions follow the existing schema: `INTEGER PRIMARY KEY AUTOINCREMENT`
for mutable entities, `TEXT` ISO-8601 timestamps via `datetime('now')`, JSON in
`TEXT` columns. Digest-keyed tables use `TEXT PRIMARY KEY` (`sha256:<hex>`).

JSON-column policy (cf. the promotion of `ratingId` out of JSON into a real
column, `judgement_schema.sql:12–14`): acceptable for payloads read whole and
never filtered on (display blobs, provenance detail, adapter-specific config
like `rater_config`, `corpus_source`); harmful — promote to columns — for
anything queried, joined or indexed (ids, digests, statuses, timestamps, FKs,
names/versions).

```sql
-- ── Mutable catalog ────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS project (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  name         TEXT NOT NULL UNIQUE,          -- e.g. 'unity-explorer'
  description  TEXT NOT NULL DEFAULT '',
  status       TEXT NOT NULL DEFAULT 'active',-- 'active'|'archived'
  metadata     TEXT NOT NULL DEFAULT '{}',    -- JSON: display-only extras
  created_at   TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS component (        -- deployable/buildable unit
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id   INTEGER NOT NULL REFERENCES project(id),
  name         TEXT NOT NULL,
  kind         TEXT NOT NULL,                 -- 'app'|'plugin'|'service'|'library'|...
  metadata     TEXT NOT NULL DEFAULT '{}',
  created_at   TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at   TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE(project_id, name)
);

CREATE TABLE IF NOT EXISTS source (           -- where evidence comes from
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id   INTEGER NOT NULL REFERENCES project(id),
  name         TEXT NOT NULL,
  kind         TEXT NOT NULL,                 -- 'git'|'github-issues'|'github-releases'
                                              -- |'unity-cloud-build'|'docs'|'api'|'mcp'
  locator      TEXT NOT NULL,                 -- URL / path / repo (queried: real column)
  trust_tier   INTEGER NOT NULL DEFAULT 3,    -- 1=first-party..3=external (plan line 73)
  config       TEXT NOT NULL DEFAULT '{}',    -- JSON: adapter-specific (like rater_config)
  status       TEXT NOT NULL DEFAULT 'active',
  created_at   TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at   TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE(project_id, name)
);

CREATE TABLE IF NOT EXISTS capability (       -- what an agent may do, e.g. 'judge','build'
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  name         TEXT NOT NULL UNIQUE,
  description  TEXT NOT NULL DEFAULT '',
  created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS skill (            -- versioned procedure (SKILL.md folder)
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  name         TEXT NOT NULL,
  version      INTEGER NOT NULL,              -- mirrors eval_template(name,version)
  locator      TEXT NOT NULL,                 -- path/URL of the SKILL.md folder
  digest       TEXT,                          -- content digest of the skill folder, if pinned
  metadata     TEXT NOT NULL DEFAULT '{}',
  created_at   TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE(name, version)
);

CREATE TABLE IF NOT EXISTS environment (      -- where work may run
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  name         TEXT NOT NULL UNIQUE,          -- 'e2b-preflight'|'microvm-linux'|...
  kind         TEXT NOT NULL,                 -- 'sandbox'|'ci'|'control-plane'
  config       TEXT NOT NULL DEFAULT '{}',    -- JSON: image, flake ref, egress policy ref
  status       TEXT NOT NULL DEFAULT 'active',
  created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS policy (           -- approval / gating rules
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  name         TEXT NOT NULL UNIQUE,
  kind         TEXT NOT NULL,                 -- 'approval'|'egress'|'secret-scope'
  rule         TEXT NOT NULL,                 -- JSON body; evaluated in code, never SQL
  status       TEXT NOT NULL DEFAULT 'active',
  created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Relations (plain join tables; add columns only when a relation needs data)
CREATE TABLE IF NOT EXISTS component_capability (
  component_id  INTEGER NOT NULL REFERENCES component(id),
  capability_id INTEGER NOT NULL REFERENCES capability(id),
  PRIMARY KEY (component_id, capability_id)
);
CREATE TABLE IF NOT EXISTS project_skill (
  project_id INTEGER NOT NULL REFERENCES project(id),
  skill_id   INTEGER NOT NULL REFERENCES skill(id),
  PRIMARY KEY (project_id, skill_id)
);

-- ── Immutable, content-addressed (insert-only; see ADR 0002) ──────────
CREATE TABLE IF NOT EXISTS evidence_ref (
  digest       TEXT PRIMARY KEY,              -- 'sha256:<hex>' of canonical serialization
  source_id    INTEGER NOT NULL REFERENCES source(id),
  kind         TEXT NOT NULL,                 -- 'commit'|'issue'|'release'|'build'|'file'|...
  locator      TEXT NOT NULL,                 -- stable pointer (URL, path@commit)
  trust_tier   INTEGER NOT NULL,              -- copied at capture time (tiers can't drift)
  summary      TEXT NOT NULL DEFAULT '',
  body         TEXT,                          -- inline if small; NULL → CAS file (ADR 0002)
  captured_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS landscape_snapshot (
  digest       TEXT PRIMARY KEY,
  project_id   INTEGER NOT NULL REFERENCES project(id),
  schema_version INTEGER NOT NULL,
  manifest     TEXT NOT NULL,                 -- JSON: canonical serialized snapshot
  created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS snapshot_evidence (   -- which refs a snapshot includes
  snapshot_digest TEXT NOT NULL REFERENCES landscape_snapshot(digest),
  evidence_digest TEXT NOT NULL REFERENCES evidence_ref(digest),
  PRIMARY KEY (snapshot_digest, evidence_digest)
);

CREATE TABLE IF NOT EXISTS context_pack (
  digest          TEXT PRIMARY KEY,
  snapshot_digest TEXT NOT NULL REFERENCES landscape_snapshot(digest),
  role            TEXT NOT NULL,              -- 'creator'|'judge'|'executor' (plan line 34)
  schema_version  INTEGER NOT NULL,
  manifest        TEXT NOT NULL,              -- JSON canonical body (or CAS pointer)
  created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS workflow_spec (    -- typed, judgeable (plan line 20)
  digest          TEXT PRIMARY KEY,
  project_id      INTEGER NOT NULL REFERENCES project(id),
  name            TEXT NOT NULL,
  schema_version  INTEGER NOT NULL,
  spec            TEXT NOT NULL,              -- JSON canonical body
  pack_digest     TEXT REFERENCES context_pack(digest),
  created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Immutability guard, one per digest-keyed table:
CREATE TRIGGER IF NOT EXISTS evidence_ref_immutable
  BEFORE UPDATE ON evidence_ref
  BEGIN SELECT RAISE(ABORT, 'evidence_ref rows are immutable'); END;
-- (same trigger pattern for landscape_snapshot / context_pack / workflow_spec)

-- ── Mutable projection of Temporal state (written by Activities only) ──
CREATE TABLE IF NOT EXISTS workflow_run (
  id                 INTEGER PRIMARY KEY AUTOINCREMENT,
  spec_digest        TEXT NOT NULL REFERENCES workflow_spec(digest),
  temporal_workflow_id TEXT NOT NULL,         -- keyed by work_order_id (plan line 54)
  temporal_run_id    TEXT NOT NULL,
  status             TEXT NOT NULL DEFAULT 'running',
                     -- 'running'|'awaiting-approval'|'done'|'failed'|'canceled'
  environment_id     INTEGER REFERENCES environment(id),
  detail             TEXT NOT NULL DEFAULT '{}',  -- JSON: last activity, error, timings
  started_at         TEXT NOT NULL DEFAULT (datetime('now')),
  finished_at        TEXT,
  UNIQUE(temporal_workflow_id, temporal_run_id)
);
CREATE INDEX IF NOT EXISTS idx_workflow_run_status ON workflow_run(status);
```

Notes:
- Temporal remains the source of truth for execution state; `workflow_run` is
  a queryable projection for the LiveView audit UI (plan line 56), matching
  the `optimizer_run` precedent (`optimizer_runs.ex:2–9`).
- Provenance fields on mutable rows are system-stamped, never model-supplied,
  per the `bin/workorder.py` docstring rule ("The SYSTEM supplies provenance …
  stamps these").
- Immutable rows reference mutable rows only by integer FK captured at insert
  time, plus copied attributes that must not drift (e.g.
  `evidence_ref.trust_tier`).

## 4. Migration plan (each step independently shippable)

Baseline: `init_db()` runs `executescript` on the schema file plus targeted
`ALTER TABLE`s (`judgement.py:178–192, 289–296`); all steps ride that
mechanism and `CREATE TABLE IF NOT EXISTS` keeps each idempotent.

1. Concurrency hygiene (no schema change): `busy_timeout` in `_connect()` in
   `bin/judgement.py` / `bin/domains.py` / `bin/optimizer_runs.py` and at the
   exqlite `open` sites in `judgement.ex` / `optimizer_runs.ex`. Rollback:
   revert.
2. Mutable catalog tables: append `project`, `component`, `source`,
   `capability`, `skill`, `environment`, `policy` + join tables to
   `bin/judgement_schema.sql`; existing DBs pick them up on next `init`.
   Rollback: remove the DDL; stray empty tables are inert.
3. `bin/catalog.py` CRUD mirroring `bin/domains.py`, pytest against a tmp
   `DATA_TOURNAMENTS_HOME` (`tests/conftest.py:34`). Rollback: delete the
   module.
4. Elixir read adapter + catalog UI: `TournamentUi.Catalog` copying the
   `domains.ex` shape (edits shell out to `bin/catalog.py`, atomicity argument
   `domains.ex:2–7`). MCP Resources (plan line 44) read through the same
   Python module. Rollback: remove module/LiveView.
5. Immutable artifact tables + CAS: `evidence_ref`, `landscape_snapshot`,
   `snapshot_evidence`, `context_pack`, `workflow_spec` DDL + immutability
   triggers + the `$DATA_TOURNAMENTS_HOME/cas/` layout (ADR 0002). Writers are
   the Phase-0b/Phase-2 Python builders; digests come from the Phase-0b
   canonical serialization. Rollback: stop writing; rows can be dropped
   wholesale (nothing mutable depends on them until Phase 2 wires
   `work_order` citations).
6. `workflow_run` projection when the Temporal spike lands (Phase 3), written
   only from Python Activities. Rollback: drop the table; Temporal retains
   history, so a backfill script can rebuild it.

Steps 2–4 are Phase 1; 5 is Phase 0b/2; 6 is Phase 3. Any step ships without
the ones after it.

## 5. Consequences

Easier: Phase 1 starts immediately (no new deps or infra); one bootstrap
(`judgement.py init`), one env var, one "DB missing" banner; FK joins across
catalog ↔ judgement fabric ↔ optimizer ↔ workflow runs (the judge view's
"shows cited refs", plan line 50, is a two-join query); tests keep the
tmpdir-env-var pattern in both runtimes.

Accepted costs: SQLite single-writer — fine at this volume, but step-1
busy_timeout is mandatory and bulk snapshot inserts should batch in one short
transaction; no migration ledger — additive `IF NOT EXISTS` + `PRAGMA
table_info` ALTERs scale poorly past ~a dozen migrations, at which point add a
tiny Python-owned `schema_migration(version)` table; Elixir stays a
second-class writer by design (complex catalog editing routes through Python
subprocesses; if that bottlenecks, reopen option (c)); the fabric DB gains
tables from multiple concerns, mitigated by ADR 0002 keeping bulk out and
already true today.
