# ADR 0002 — Content-addressed artifact storage (snapshots, packs, evidence bodies)

- Status: Proposed
- Date: 2026-08-17
- Depends on: ADR 0001 (catalog lives in `judgements.db`, Python owns schema)
- Relates to: `docs/plans/unity-explorer-release-platform.md` lines 33–36
  (Phase 0b: content-addressed digests, immutable serialization) and line 72
  (invariant: "ContextPacks immutable + content-addressed").

## Context

ADR 0001 puts digest-keyed rows (`evidence_ref`, `landscape_snapshot`,
`context_pack`, `workflow_spec`) in the fabric SQLite DB. Open: where large
payloads live, and what exactly gets hashed. Observed constraints:

- The fabric DB already has one unbounded-growth text column,
  `optimizer_run.log`, appended line-by-line (`bin/optimizer_runs.py:41,81–87`)
  — tolerable for logs, but SQLite rows read whole; a LiveView listing
  snapshots must not drag megabytes of manifest per row.
- Evidence bodies can be arbitrarily large (diffs, build logs, release notes);
  Phase 4 sandbox reports become EvidenceRefs too (plan lines 60–61).
- The filesystem under `$DATA_TOURNAMENTS_HOME` is already first-class
  storage: prompts (`bin/prompts.py:5,43`), optimizer artifacts
  (`README.md:258`, `$DATA_TOURNAMENTS_HOME/optimizer/`),
  uploads/runs/sessions (`ui/lib/tournament_ui/paths.ex:23–25`).

## Decision

Hybrid: metadata + small bodies in SQLite; large payloads in a filesystem CAS
under `$DATA_TOURNAMENTS_HOME/cas/`.

1. Digest (Phase 0b owns this): `digest = "sha256:" + hex` over the canonical
   serialization from the Phase 0b Python contracts (sorted keys, no
   insignificant whitespace, `schema_version` included). Only the Python
   builders compute digests; Elixir treats them as opaque keys.
2. Inline threshold: canonical body ≤ 64 KiB is stored inline
   (`evidence_ref.body`, `*.manifest`); larger bodies go to the CAS and the
   column is `NULL`; readers resolve `cas_path(digest)`. One threshold,
   enforced by the Python writer (`body IS NULL` ⇒ look in CAS).
3. CAS layout: `$DATA_TOURNAMENTS_HOME/cas/sha256/<first-2-hex>/<hex>`
   (fan-out dir). Files are written to a temp name and `rename(2)`d into
   place — atomic on one filesystem; re-writing an existing digest is a no-op.
4. Immutability: DB `BEFORE UPDATE … RAISE(ABORT)` triggers per digest-keyed
   table (ADR 0001 §3); DELETE only via explicit GC tooling. CAS files chmod
   `0444` after rename.
5. Coexistence with mutable rows: immutable rows may hold integer FKs to
   mutable catalog rows (e.g. `evidence_ref.source_id`) plus copies of any
   at-capture attribute (e.g. `trust_tier`) — the FK says which source this is
   now, the copy what we believed at capture. Mutable rows reference immutable
   rows only by digest.
6. GC deferred: none in Phase 1–2. When needed, a Python CLI deleting CAS
   files (and rows) unreachable from any snapshot/pack/workflow_spec within a
   retention window. Not before disk pressure is real.

## Rejected alternatives

- Everything inline in SQLite: conflates catalog-list reads with multi-MB
  payload reads, bloats `judgements.db` (backed up / copied as one file), and
  makes the DB the bottleneck for write-once static content.
- Everything in CAS, DB stores only digests: forces a file read + JSON parse
  to display a one-line evidence summary; the queryable columns (`kind`,
  `trust_tier`, `role`, `snapshot_digest`) would be duplicated into the DB
  anyway — which is the hybrid.
- Git as the CAS: good audit story, but a second writer discipline (index
  locking), git on every reader path, and git object ids would leak git
  canonicalization into the Phase 0b digest contract.
- Object store (S3/minio): a service to run; nothing is multi-host yet (ADR
  0001 §2 revisit triggers).

## Consequences

Easier: fabric DB stays small and fast; snapshots/packs are rsync-able;
digest verification is `sha256sum` away; immutability is enforced at both
layers. Harder: two storage locations to keep consistent — mitigated by write
ordering (CAS file first, then DB row; a CAS file without a row is harmless
garbage, a row without its CAS file is a hard error surfaced by readers) —
and backup must include both `judgements.db` and `cas/` (same
`$DATA_TOURNAMENTS_HOME` root).
