"""Append-only deployment receipts minted only after independent verification.

The release workflow writes its ordinary projection through workflow_runs. This
ledger is a separate completion prerequisite: a done projection alone is never
sufficient to mark a branch shipped.
"""

from __future__ import annotations

import sqlite3

from bin import dbutil
from bin.release_workflow.models import (
    PRODUCTION_MODE,
    DeploymentEvidence,
    DeploymentReceipt,
    ReceiptVerification,
    receipt_digest_for,
)

_SCHEMA_VERSION = 1
_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS release_deployment_receipt_schema_version (
      version INTEGER PRIMARY KEY CHECK(version > 0),
      applied_at TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS release_deployment_receipt (
      id                      INTEGER PRIMARY KEY AUTOINCREMENT,
      workflow_id             TEXT NOT NULL CHECK(length(trim(workflow_id)) BETWEEN 1 AND 1024),
      temporal_run_id         TEXT NOT NULL CHECK(length(trim(temporal_run_id)) BETWEEN 1 AND 1024),
      repo_key                TEXT NOT NULL CHECK(
                                length(trim(repo_key)) BETWEEN 3 AND 256 AND
                                repo_key GLOB '*/*'),
      commit_sha              TEXT NOT NULL CHECK(
                                length(commit_sha)=40 AND commit_sha=lower(commit_sha) AND
                                commit_sha NOT GLOB '*[^0-9a-f]*'),
      artifact_digest         TEXT NOT NULL CHECK(
                                length(artifact_digest)=64 AND artifact_digest=lower(artifact_digest) AND
                                artifact_digest NOT GLOB '*[^0-9a-f]*'),
      deployment_ref          TEXT NOT NULL CHECK(length(trim(deployment_ref)) BETWEEN 1 AND 1024),
      provider_receipt_digest TEXT NOT NULL CHECK(
                                length(provider_receipt_digest)=64 AND
                                provider_receipt_digest=lower(provider_receipt_digest) AND
                                provider_receipt_digest NOT GLOB '*[^0-9a-f]*'),
      verified_by             TEXT NOT NULL CHECK(length(trim(verified_by)) BETWEEN 1 AND 256),
      verification_source     TEXT NOT NULL CHECK(
                                length(trim(verification_source)) BETWEEN 1 AND 1024),
      receipt_digest          TEXT NOT NULL UNIQUE CHECK(
                                length(receipt_digest)=64 AND receipt_digest=lower(receipt_digest) AND
                                receipt_digest NOT GLOB '*[^0-9a-f]*'),
      created_at              TEXT NOT NULL DEFAULT (datetime('now')),
      UNIQUE(workflow_id, temporal_run_id)
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS release_deployment_receipt_exact_run
      BEFORE INSERT ON release_deployment_receipt
      WHEN NOT EXISTS (
        SELECT 1 FROM workflow_run run
        WHERE run.temporal_workflow_id=NEW.workflow_id
          AND run.temporal_run_id=NEW.temporal_run_id
          AND json_valid(run.detail)
          AND json_extract(run.detail,'$.repo_key')=NEW.repo_key
          AND json_extract(run.detail,'$.commit_sha')=NEW.commit_sha
          AND json_extract(run.detail,'$.release_mode')='production'
      )
      BEGIN SELECT RAISE(ABORT,
        'deployment receipt does not match an exact production run'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS release_deployment_receipt_bounded
      BEFORE INSERT ON release_deployment_receipt
      WHEN instr(NEW.workflow_id,char(0)) OR instr(NEW.temporal_run_id,char(0))
        OR instr(NEW.repo_key,char(0)) OR instr(NEW.deployment_ref,char(0))
        OR instr(NEW.verified_by,char(0)) OR instr(NEW.verification_source,char(0))
        OR length(NEW.workflow_id)>1024 OR length(NEW.temporal_run_id)>1024
        OR length(NEW.repo_key)>256 OR length(NEW.deployment_ref)>1024
        OR length(NEW.verified_by)>256 OR length(NEW.verification_source)>1024
      BEGIN SELECT RAISE(ABORT,
        'deployment receipt identity exceeds its bounds'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS release_deployment_receipt_immutable
      BEFORE UPDATE ON release_deployment_receipt
      BEGIN SELECT RAISE(ABORT, 'deployment receipts are immutable'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS release_deployment_receipt_no_delete
      BEFORE DELETE ON release_deployment_receipt
      BEGIN SELECT RAISE(ABORT, 'deployment receipts are append-only'); END
    """,
)


def _schema_version(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute(
            "SELECT version FROM release_deployment_receipt_schema_version"
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return 0
        raise
    return int(row["version"]) if row else 0


def _ensure_schema(conn: sqlite3.Connection, *, before_version_write=None) -> None:
    current = _schema_version(conn)
    if current == _SCHEMA_VERSION:
        return
    if current != 0:
        raise RuntimeError("deployment receipt schema is newer than this program")
    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        if _schema_version(conn) == _SCHEMA_VERSION:
            if owns_transaction:
                conn.commit()
            return
        for statement in _SCHEMA:
            conn.execute(statement)
        if before_version_write is not None:
            before_version_write(conn)
        conn.execute(
            "INSERT INTO release_deployment_receipt_schema_version(version) VALUES (?)",
            (_SCHEMA_VERSION,),
        )
    except BaseException:
        if owns_transaction:
            conn.rollback()
        raise
    else:
        if owns_transaction:
            conn.commit()


def init() -> None:
    from bin import workflow_runs

    workflow_runs.init()
    with dbutil.connect() as conn:
        _ensure_schema(conn)


def _bounded(value: str, label: str, maximum: int) -> str:
    value = str(value or "").strip()
    if not value or "\x00" in value or len(value) > maximum:
        raise ValueError(f"{label} must be a non-empty bounded string without NUL")
    return value


def record_verified_receipt(
    evidence: DeploymentEvidence,
    verification: ReceiptVerification,
    *,
    workflow_id: str,
    temporal_run_id: str,
) -> DeploymentReceipt:
    """Mint one receipt after a separately configured verifier accepts evidence."""
    if evidence.release_mode != PRODUCTION_MODE:
        raise ValueError("simulation evidence can never mint a deployment receipt")
    if not verification.verified:
        raise ValueError("deployment evidence was not independently verified")
    workflow_id = _bounded(workflow_id, "workflow_id", 1024)
    temporal_run_id = _bounded(temporal_run_id, "temporal_run_id", 1024)
    verified_by = _bounded(verification.verified_by, "verified_by", 256)
    verification_source = _bounded(
        verification.verification_source, "verification_source", 1024
    )
    digest = receipt_digest_for(
        workflow_id=workflow_id,
        temporal_run_id=temporal_run_id,
        repo_key=evidence.repo_key,
        commit_sha=evidence.commit_sha,
        artifact_digest=evidence.artifact_digest,
        deployment_ref=evidence.deployment_ref,
        provider_receipt_digest=evidence.provider_receipt_digest,
        verified_by=verified_by,
        verification_source=verification_source,
    )
    receipt = DeploymentReceipt(
        workflow_id=workflow_id,
        temporal_run_id=temporal_run_id,
        repo_key=evidence.repo_key,
        commit_sha=evidence.commit_sha,
        artifact_digest=evidence.artifact_digest,
        deployment_ref=evidence.deployment_ref,
        provider_receipt_digest=evidence.provider_receipt_digest,
        verified_by=verified_by,
        verification_source=verification_source,
        receipt_digest=digest,
    )
    init()
    values = receipt.projection()
    with dbutil.connect(immediate=True) as conn:
        existing = conn.execute(
            "SELECT * FROM release_deployment_receipt "
            "WHERE workflow_id=? AND temporal_run_id=?",
            (workflow_id, temporal_run_id),
        ).fetchone()
        if existing is not None:
            for key, value in values.items():
                if existing[key] != value:
                    raise ValueError(
                        "exact Temporal execution already has a different receipt"
                    )
            conn.commit()
            return receipt
        conn.execute(
            "INSERT INTO release_deployment_receipt("
            "workflow_id,temporal_run_id,repo_key,commit_sha,artifact_digest,"
            "deployment_ref,provider_receipt_digest,verified_by,"
            "verification_source,receipt_digest) VALUES (?,?,?,?,?,?,?,?,?,?)",
            tuple(
                values[key]
                for key in (
                    "workflow_id",
                    "temporal_run_id",
                    "repo_key",
                    "commit_sha",
                    "artifact_digest",
                    "deployment_ref",
                    "provider_receipt_digest",
                    "verified_by",
                    "verification_source",
                    "receipt_digest",
                )
            ),
        )
        conn.commit()
    return receipt
