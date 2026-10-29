#!/usr/bin/env python3
"""Durable one-click campaign coordinator over the existing product spine.

Advances the domain queue, pauses for the human Judge UI, materialises standings,
dispatches at most ten settled work orders, runs deterministic branch checks, stops at
the Branch Fixes approval UI. State is SQLite: a web request enqueues, a supervisor service
performs. Every transition appends a provenance event mirrored into the campaign
activity/notification stream; a Langfuse trace id is allocated at enqueue and reused
host-side; credentials never enter agent VMs.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bin import dbutil
from bin.campaign_loop import (
    _canonical,
    _identity_source,
    _require_role,
)
from bin.cliutil import subcommands

STATUSES = (
    "queued",
    "generating",
    "judging_models",
    "waiting_human",
    "advancing",
    "dispatching",
    "validating",
    "ready_for_approval",
    "blocked",
    "complete",
    "cancelled",
)
TERMINAL_STATUSES = ("complete", "cancelled")
WORKER_STATUSES = (
    "queued",
    "generating",
    "judging_models",
    "waiting_human",
    "advancing",
    "dispatching",
    "validating",
)
ACTIONABLE_STATUSES = (
    "queued", "generating", "judging_models", "advancing", "dispatching", "validating",
)
PAUSED_STATUSES = ("waiting_human", "ready_for_approval")
MAX_IMPROVEMENTS = 10
VM_LAUNCH_CONCURRENCY = 1
MAX_DISPATCH_ATTEMPTS = 3
MAX_REPAIR_ATTEMPTS = 3
REPAIR_LEASE_SECONDS = 120
REPAIR_HEARTBEAT_SECONDS = 30
MAX_REPAIR_INFRA_FAILURES = 3
REPAIR_INFRA_BACKOFF_SECONDS = 30
RUN_LEASE_SECONDS = 120
RUN_HEARTBEAT_SECONDS = 30
WORKER_ACTOR = "saturn-campaign-worker"
WORKER_IDENTITY_SOURCE = "systemd:data-tournaments-campaign-worker"

_DDL = """
CREATE TABLE IF NOT EXISTS campaign_automation_run (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  campaign_id      INTEGER NOT NULL REFERENCES campaign(id),
  domain_id        INTEGER NOT NULL REFERENCES domain(id),
  status           TEXT NOT NULL DEFAULT 'queued' CHECK (status IN (
                     'queued','generating','judging_models','waiting_human',
                     'advancing','dispatching','validating',
                     'ready_for_approval','blocked','complete','cancelled')),
  max_improvements INTEGER NOT NULL CHECK (max_improvements BETWEEN 1 AND 10),
  requested_by     TEXT NOT NULL CHECK (length(trim(requested_by)) > 0),
  identity_source  TEXT NOT NULL CHECK (length(trim(identity_source)) > 0),
  trace_id         TEXT NOT NULL UNIQUE CHECK (length(trace_id) = 32),
  last_error       TEXT NOT NULL DEFAULT '',
  created_at       TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at       TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_campaign_automation_one_active
  ON campaign_automation_run(campaign_id)
  WHERE status NOT IN ('complete','cancelled');
CREATE INDEX IF NOT EXISTS idx_campaign_automation_worker
  ON campaign_automation_run(status, id);

CREATE TABLE IF NOT EXISTS campaign_automation_event (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id          INTEGER NOT NULL REFERENCES campaign_automation_run(id),
  status          TEXT NOT NULL,
  actor           TEXT NOT NULL CHECK (length(trim(actor)) > 0),
  identity_source TEXT NOT NULL CHECK (length(trim(identity_source)) > 0),
  source          TEXT NOT NULL CHECK (length(trim(source)) > 0),
  detail_json     TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(detail_json)),
  trace_id        TEXT NOT NULL CHECK (length(trace_id) = 32),
  created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_campaign_automation_event_run
  ON campaign_automation_event(run_id, id);
CREATE TRIGGER IF NOT EXISTS campaign_automation_event_immutable
  BEFORE UPDATE ON campaign_automation_event
  BEGIN SELECT RAISE(ABORT, 'campaign automation events are immutable'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_event_no_delete
  BEFORE DELETE ON campaign_automation_event
  BEGIN SELECT RAISE(ABORT, 'campaign automation events are append-only'); END;

CREATE TABLE IF NOT EXISTS campaign_automation_selection (
  run_id        INTEGER NOT NULL REFERENCES campaign_automation_run(id),
  item_id       TEXT NOT NULL CHECK (length(trim(item_id)) > 0),
  standing_rank INTEGER NOT NULL CHECK (standing_rank > 0),
  pool_id       TEXT NOT NULL CHECK (length(trim(pool_id)) > 0),
  selected_at   TEXT NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (run_id, item_id),
  UNIQUE (run_id, standing_rank)
);
CREATE TRIGGER IF NOT EXISTS campaign_automation_selection_bounded
  BEFORE INSERT ON campaign_automation_selection
  WHEN (SELECT COUNT(*) FROM campaign_automation_selection WHERE run_id=NEW.run_id)
       >= (SELECT max_improvements FROM campaign_automation_run WHERE id=NEW.run_id)
  BEGIN SELECT RAISE(ABORT, 'campaign automation selection exceeds run limit'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_selection_immutable
  BEFORE UPDATE ON campaign_automation_selection
  BEGIN SELECT RAISE(ABORT, 'campaign automation selections are immutable'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_selection_no_delete
  BEFORE DELETE ON campaign_automation_selection
  BEGIN SELECT RAISE(ABORT, 'campaign automation selections are append-only'); END;

CREATE TABLE IF NOT EXISTS campaign_automation_dispatch (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id      INTEGER NOT NULL REFERENCES campaign_automation_run(id),
  item_id     TEXT NOT NULL CHECK (length(trim(item_id)) > 0),
  dispatch_id INTEGER NOT NULL REFERENCES work_dispatch(id),
  bound_at    TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE (run_id, dispatch_id)
);
CREATE INDEX IF NOT EXISTS idx_campaign_automation_dispatch_run_item
  ON campaign_automation_dispatch(run_id,item_id,id);
CREATE TRIGGER IF NOT EXISTS campaign_automation_dispatch_integrity
  BEFORE INSERT ON campaign_automation_dispatch
  WHEN NOT EXISTS (
    SELECT 1
    FROM campaign_automation_selection s
    JOIN campaign_automation_run r ON r.id=s.run_id
    JOIN work_dispatch w ON w.id=NEW.dispatch_id
    WHERE s.run_id=NEW.run_id
      AND s.item_id=NEW.item_id
      AND w.domain_id=r.domain_id
      AND w.item_id=s.item_id
      AND w.workorder_ref=s.item_id
      AND w.standing_rank=s.standing_rank
      AND w.pool_id=s.pool_id
  )
  BEGIN SELECT RAISE(ABORT, 'automation dispatch must match its immutable selection'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_dispatch_immutable
  BEFORE UPDATE ON campaign_automation_dispatch
  BEGIN SELECT RAISE(ABORT, 'campaign automation dispatch bindings are immutable'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_dispatch_no_delete
  BEFORE DELETE ON campaign_automation_dispatch
  BEGIN SELECT RAISE(ABORT, 'campaign automation dispatch bindings are append-only'); END;

CREATE TABLE IF NOT EXISTS campaign_automation_validation_contract (
  run_id             INTEGER PRIMARY KEY REFERENCES campaign_automation_run(id),
  repo_path          TEXT NOT NULL CHECK (length(trim(repo_path)) > 0),
  commands_json      TEXT NOT NULL CHECK (
                       json_valid(commands_json) AND
                       json_type(commands_json)='array' AND
                       json_array_length(commands_json) BETWEEN 1 AND 16),
  environment_digest TEXT NOT NULL CHECK (
                       length(environment_digest)=64 AND
                       environment_digest=lower(environment_digest) AND
                       environment_digest NOT GLOB '*[^0-9a-f]*'),
  environment_json   TEXT NOT NULL CHECK (
                       json_valid(environment_json) AND
                       json_type(environment_json)='object'),
  bound_at           TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TRIGGER IF NOT EXISTS campaign_automation_validation_contract_immutable
  BEFORE UPDATE ON campaign_automation_validation_contract
  BEGIN SELECT RAISE(ABORT, 'campaign automation validation contracts are immutable'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_validation_contract_no_delete
  BEFORE DELETE ON campaign_automation_validation_contract
  BEGIN SELECT RAISE(ABORT, 'campaign automation validation contracts are append-only'); END;

CREATE TABLE IF NOT EXISTS campaign_automation_repair_event (
  id                   INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id               INTEGER NOT NULL REFERENCES campaign_automation_run(id),
  fix_branch_id        INTEGER NOT NULL REFERENCES fix_branch(id),
  source_validation_id INTEGER NOT NULL REFERENCES fix_branch_validation(id),
  attempt_no           INTEGER NOT NULL CHECK (attempt_no BETWEEN 1 AND 3),
  max_attempts         INTEGER NOT NULL CHECK (max_attempts = 3),
  state                TEXT NOT NULL CHECK (state IN (
                         'queued','started','heartbeat','authored','passed',
                         'failed','refuted','exhausted')),
  source_sha           TEXT NOT NULL CHECK (
                         length(source_sha) = 40 AND
                         source_sha = lower(source_sha) AND
                         source_sha NOT GLOB '*[^0-9a-f]*'),
  source_log_digest    TEXT NOT NULL CHECK (
                         length(source_log_digest) = 64 AND
                         source_log_digest = lower(source_log_digest) AND
                         source_log_digest NOT GLOB '*[^0-9a-f]*'),
  result_validation_id INTEGER REFERENCES fix_branch_validation(id),
  result_sha           TEXT CHECK (
                         result_sha IS NULL OR
                         (length(result_sha) = 40 AND
                          result_sha = lower(result_sha) AND
                          result_sha NOT GLOB '*[^0-9a-f]*')),
  detail_json          TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(detail_json)),
  actor                TEXT NOT NULL CHECK (length(trim(actor)) > 0),
  identity_source      TEXT NOT NULL CHECK (length(trim(identity_source)) > 0),
  source               TEXT NOT NULL CHECK (length(trim(source)) > 0),
  trace_id             TEXT NOT NULL CHECK (
                         length(trace_id) = 32 AND
                         trace_id = lower(trace_id) AND
                         trace_id NOT GLOB '*[^0-9a-f]*'),
  worker_lease_id      TEXT CHECK (
                         worker_lease_id IS NULL OR
                         (length(worker_lease_id) = 32 AND
                          worker_lease_id = lower(worker_lease_id) AND
                          worker_lease_id NOT GLOB '*[^0-9a-f]*')),
  lease_expires_at     TEXT,
  created_at           TEXT NOT NULL DEFAULT (datetime('now')),
  CHECK ((worker_lease_id IS NULL) = (lease_expires_at IS NULL)),
  CHECK ((state IN ('started','heartbeat')) = (worker_lease_id IS NOT NULL)),
  CHECK (state <> 'authored' OR result_sha IS NOT NULL),
  CHECK ((state IN ('passed','failed','exhausted')) =
         (result_validation_id IS NOT NULL)),
  CHECK (result_validation_id IS NULL OR result_sha IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS idx_campaign_automation_repair_run
  ON campaign_automation_repair_event(run_id, fix_branch_id, attempt_no, id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_campaign_automation_repair_queued_once
  ON campaign_automation_repair_event(run_id, fix_branch_id, attempt_no)
  WHERE state='queued';
CREATE UNIQUE INDEX IF NOT EXISTS idx_campaign_automation_repair_queued_head_once
  ON campaign_automation_repair_event(run_id, fix_branch_id, source_sha)
  WHERE state='queued';
CREATE UNIQUE INDEX IF NOT EXISTS idx_campaign_automation_repair_authored_once
  ON campaign_automation_repair_event(run_id, fix_branch_id, attempt_no)
  WHERE state='authored';
CREATE UNIQUE INDEX IF NOT EXISTS idx_campaign_automation_repair_failed_result_once
  ON campaign_automation_repair_event(run_id, fix_branch_id, result_validation_id)
  WHERE state='failed';
CREATE UNIQUE INDEX IF NOT EXISTS idx_campaign_automation_repair_terminal_once
  ON campaign_automation_repair_event(run_id, fix_branch_id, attempt_no)
  WHERE state IN ('passed','refuted','exhausted');
DROP TRIGGER IF EXISTS campaign_automation_repair_source_integrity;
CREATE TRIGGER IF NOT EXISTS campaign_automation_repair_source_integrity
  BEFORE INSERT ON campaign_automation_repair_event
  WHEN NOT EXISTS (
    SELECT 1
    FROM fix_branch_validation v
    JOIN campaign_automation_run r
      ON r.id=NEW.run_id
    JOIN campaign_automation_selection s
      ON s.run_id=r.id
    JOIN campaign_automation_dispatch b
      ON b.run_id=r.id AND b.item_id=s.item_id
    JOIN work_dispatch w
      ON w.id=b.dispatch_id AND w.fix_branch_id=v.fix_branch_id
      AND w.outcome='authored' AND w.domain_id=r.domain_id
    WHERE v.id=NEW.source_validation_id
      AND v.fix_branch_id=NEW.fix_branch_id
      AND v.passed=0
      AND v.tested_sha=NEW.source_sha
      AND v.log_digest=NEW.source_log_digest
      AND r.trace_id=NEW.trace_id
  )
  BEGIN SELECT RAISE(ABORT, 'repair source must be the exact failed validation'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_repair_result_integrity
  BEFORE INSERT ON campaign_automation_repair_event
  WHEN NEW.result_validation_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM fix_branch_validation v
    WHERE v.id=NEW.result_validation_id
      AND v.fix_branch_id=NEW.fix_branch_id
      AND v.tested_sha=NEW.result_sha
      AND (NEW.state <> 'passed' OR v.passed=1)
      AND (NEW.state NOT IN ('failed','exhausted') OR v.passed=0)
  )
  BEGIN SELECT RAISE(ABORT, 'repair result must be the exact branch validation'); END;
DROP TRIGGER IF EXISTS campaign_automation_repair_head_integrity;
CREATE TRIGGER IF NOT EXISTS campaign_automation_repair_head_integrity
  BEFORE INSERT ON campaign_automation_repair_event
  WHEN (
    NEW.state IN ('queued','refuted') AND NOT EXISTS (
      SELECT 1 FROM fix_branch b
      WHERE b.id=NEW.fix_branch_id AND b.head_sha=NEW.source_sha)
  ) OR (
    NEW.state='started' AND NOT (
      EXISTS (
        SELECT 1 FROM fix_branch b
        WHERE b.id=NEW.fix_branch_id AND b.head_sha=NEW.source_sha)
      OR EXISTS (
        -- Recovery after the repair transaction committed but its worker died
        -- before appending the authored event.  Only the exact immutable
        -- source-to-current-head provenance can relax the source-head rule.
        SELECT 1
        FROM fix_branch b
        JOIN branch_authoring a
          ON a.fix_branch_id=b.id
         AND a.base_sha=b.base_sha
         AND a.head_sha=b.head_sha
         AND a.patch_digest=b.patch_digest
        WHERE b.id=NEW.fix_branch_id
          AND CAST(json_extract(
                a.provenance,'$.repair.source_validation_id') AS INTEGER)
              =NEW.source_validation_id
          AND json_extract(a.provenance,'$.repair.source_log_digest')
              =NEW.source_log_digest
          AND json_extract(a.provenance,'$.repair.old_head_sha')=NEW.source_sha
          AND json_extract(a.provenance,'$.repair.attempt')
              =CAST(NEW.attempt_no AS TEXT)
      )
    )
  ) OR (
    NEW.state IN ('authored','passed','failed','exhausted') AND NOT EXISTS (
      SELECT 1 FROM fix_branch b
      WHERE b.id=NEW.fix_branch_id AND b.head_sha=NEW.result_sha)
  )
  BEGIN SELECT RAISE(ABORT, 'repair event does not describe the current branch head'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_repair_authored_integrity
  BEFORE INSERT ON campaign_automation_repair_event
  WHEN NEW.state='authored' AND NOT EXISTS (
    SELECT 1 FROM branch_authoring a
    WHERE a.id=CAST(json_extract(NEW.detail_json,'$.authoring_id') AS INTEGER)
      AND a.fix_branch_id=NEW.fix_branch_id
      AND a.head_sha=NEW.result_sha
      AND a.patch_digest=json_extract(NEW.detail_json,'$.patch_digest')
      AND CAST(json_extract(a.provenance,'$.repair.source_validation_id') AS INTEGER)
          =NEW.source_validation_id
      AND json_extract(a.provenance,'$.repair.source_log_digest')
          =NEW.source_log_digest
      AND json_extract(a.provenance,'$.repair.old_head_sha')=NEW.source_sha
  )
  BEGIN SELECT RAISE(ABORT, 'authored repair lacks exact branch authoring provenance'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_repair_claim_fence
  BEFORE INSERT ON campaign_automation_repair_event
  WHEN NEW.state IN ('authored','refuted') AND (
    json_extract(NEW.detail_json,'$.claim_lease_id') IS NULL OR
    json_extract(NEW.detail_json,'$.claim_lease_id') IS NOT (
      SELECT worker_lease_id FROM campaign_automation_repair_event lease
      WHERE lease.run_id=NEW.run_id
        AND lease.fix_branch_id=NEW.fix_branch_id
        AND lease.attempt_no=NEW.attempt_no
        AND lease.state IN ('started','heartbeat')
      ORDER BY lease.id DESC LIMIT 1))
  BEGIN SELECT RAISE(ABORT, 'repair terminal event lost its worker lease'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_repair_event_immutable
  BEFORE UPDATE ON campaign_automation_repair_event
  BEGIN SELECT RAISE(ABORT, 'campaign automation repair events are immutable'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_repair_event_no_delete
  BEFORE DELETE ON campaign_automation_repair_event
  BEGIN SELECT RAISE(ABORT, 'campaign automation repair events are append-only'); END;
"""

_SCHEDULER_DDL = """
CREATE TABLE IF NOT EXISTS campaign_automation_dispatch_intent (
  run_id       INTEGER NOT NULL REFERENCES campaign_automation_run(id),
  item_id      TEXT NOT NULL CHECK (length(trim(item_id)) > 0),
  dispatch_key TEXT NOT NULL CHECK (
                 length(dispatch_key)=64 AND dispatch_key=lower(dispatch_key)
                 AND dispatch_key NOT GLOB '*[^0-9a-f]*'),
  branch_name  TEXT NOT NULL DEFAULT '',
  created_at   TEXT NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (run_id,item_id),
  UNIQUE (run_id,dispatch_key)
);
CREATE TRIGGER IF NOT EXISTS campaign_automation_dispatch_intent_selection
  BEFORE INSERT ON campaign_automation_dispatch_intent
  WHEN NOT EXISTS (
    SELECT 1 FROM campaign_automation_selection s
    WHERE s.run_id=NEW.run_id AND s.item_id=NEW.item_id)
  BEGIN SELECT RAISE(ABORT, 'dispatch intent must name an immutable selection'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_dispatch_intent_owner
  BEFORE INSERT ON campaign_automation_dispatch_intent
  WHEN EXISTS (
    SELECT 1
    FROM campaign_automation_dispatch_intent prior
    JOIN campaign_automation_run owner ON owner.id=prior.run_id
    JOIN campaign_automation_run candidate ON candidate.id=NEW.run_id
    WHERE prior.dispatch_key=NEW.dispatch_key
      AND owner.domain_id=candidate.domain_id
      AND prior.run_id<>NEW.run_id
      AND owner.status NOT IN ('complete','cancelled'))
  BEGIN SELECT RAISE(ABORT, 'selected dispatch is owned by another active run'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_dispatch_intent_immutable
  BEFORE UPDATE ON campaign_automation_dispatch_intent
  BEGIN SELECT RAISE(ABORT, 'campaign dispatch intents are immutable'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_dispatch_intent_no_delete
  BEFORE DELETE ON campaign_automation_dispatch_intent
  BEGIN SELECT RAISE(ABORT, 'campaign dispatch intents are append-only'); END;

CREATE TABLE IF NOT EXISTS campaign_automation_dispatch_attempt_event (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id           INTEGER NOT NULL REFERENCES campaign_automation_run(id),
  item_id          TEXT NOT NULL CHECK (length(trim(item_id)) > 0),
  dispatch_id      INTEGER NOT NULL REFERENCES work_dispatch(id),
  attempt_no       INTEGER NOT NULL CHECK (attempt_no BETWEEN 1 AND 3),
  max_attempts     INTEGER NOT NULL CHECK (max_attempts=3),
  state            TEXT NOT NULL CHECK (state IN ('failed','exhausted')),
  retry_after      TEXT NOT NULL,
  detail           TEXT NOT NULL DEFAULT '',
  created_at       TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE (run_id,dispatch_id,state)
);
CREATE TRIGGER IF NOT EXISTS campaign_automation_dispatch_attempt_integrity
  BEFORE INSERT ON campaign_automation_dispatch_attempt_event
  WHEN NOT EXISTS (
    SELECT 1 FROM campaign_automation_dispatch b
    JOIN work_dispatch w ON w.id=b.dispatch_id
    WHERE b.run_id=NEW.run_id AND b.item_id=NEW.item_id
      AND b.dispatch_id=NEW.dispatch_id AND w.outcome='failed')
    OR NEW.attempt_no<>(
      SELECT COUNT(*) FROM campaign_automation_dispatch prior
      JOIN work_dispatch failed ON failed.id=prior.dispatch_id
      WHERE prior.run_id=NEW.run_id AND prior.item_id=NEW.item_id
        AND failed.outcome='failed' AND prior.id<=(
          SELECT id FROM campaign_automation_dispatch current
          WHERE current.run_id=NEW.run_id AND current.dispatch_id=NEW.dispatch_id))
    OR (NEW.state='exhausted')<>(NEW.attempt_no=NEW.max_attempts)
  BEGIN SELECT RAISE(ABORT, 'dispatch attempt must match exact bounded failed history'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_dispatch_attempt_immutable
  BEFORE UPDATE ON campaign_automation_dispatch_attempt_event
  BEGIN SELECT RAISE(ABORT, 'campaign dispatch attempt events are immutable'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_dispatch_attempt_no_delete
  BEFORE DELETE ON campaign_automation_dispatch_attempt_event
  BEGIN SELECT RAISE(ABORT, 'campaign dispatch attempt events are append-only'); END;

CREATE TABLE IF NOT EXISTS campaign_automation_validation_contract_revision (
  id                       INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id                   INTEGER NOT NULL REFERENCES campaign_automation_run(id),
  revision_no              INTEGER NOT NULL CHECK (revision_no >= 2),
  repo_path                TEXT NOT NULL CHECK (length(trim(repo_path)) > 0),
  commands_json            TEXT NOT NULL CHECK (
                               json_valid(commands_json) AND
                               json_type(commands_json)='array' AND
                               json_array_length(commands_json) BETWEEN 1 AND 16),
  environment_digest       TEXT NOT NULL CHECK (
                               length(environment_digest)=64 AND
                               environment_digest=lower(environment_digest) AND
                               environment_digest NOT GLOB '*[^0-9a-f]*'),
  environment_json         TEXT NOT NULL CHECK (
                               json_valid(environment_json) AND
                               json_type(environment_json)='object'),
  prior_environment_digest TEXT NOT NULL CHECK (
                               length(prior_environment_digest)=64 AND
                               prior_environment_digest=lower(prior_environment_digest) AND
                               prior_environment_digest NOT GLOB '*[^0-9a-f]*'),
  reason                   TEXT NOT NULL CHECK (reason='runtime-source-drift'),
  actor                    TEXT NOT NULL CHECK (length(trim(actor)) > 0),
  identity_source          TEXT NOT NULL CHECK (length(trim(identity_source)) > 0),
  source                   TEXT NOT NULL CHECK (length(trim(source)) > 0),
  trace_id                 TEXT NOT NULL CHECK (
                               length(trace_id)=32 AND trace_id=lower(trace_id)
                               AND trace_id NOT GLOB '*[^0-9a-f]*'),
  created_at               TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE (run_id,revision_no),
  UNIQUE (run_id,environment_digest)
);
CREATE TRIGGER IF NOT EXISTS campaign_automation_validation_revision_chain
  BEFORE INSERT ON campaign_automation_validation_contract_revision
  WHEN NEW.revision_no<>(
         SELECT COALESCE(MAX(prior.revision_no),1)+1
         FROM campaign_automation_validation_contract_revision prior
         WHERE prior.run_id=NEW.run_id)
    OR NEW.prior_environment_digest<>COALESCE(
         (SELECT prior.environment_digest
          FROM campaign_automation_validation_contract_revision prior
          WHERE prior.run_id=NEW.run_id ORDER BY prior.revision_no DESC LIMIT 1),
         (SELECT base.environment_digest
          FROM campaign_automation_validation_contract base
          WHERE base.run_id=NEW.run_id))
    OR NEW.trace_id<>(SELECT trace_id FROM campaign_automation_run WHERE id=NEW.run_id)
  BEGIN SELECT RAISE(ABORT, 'validation contract revision lacks exact prior lineage'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_validation_revision_immutable
  BEFORE UPDATE ON campaign_automation_validation_contract_revision
  BEGIN SELECT RAISE(ABORT, 'validation contract revisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_validation_revision_no_delete
  BEFORE DELETE ON campaign_automation_validation_contract_revision
  BEGIN SELECT RAISE(ABORT, 'validation contract revisions are append-only'); END;

CREATE TABLE IF NOT EXISTS campaign_automation_worker_lease_event (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id           INTEGER NOT NULL REFERENCES campaign_automation_run(id),
  lease_id         TEXT NOT NULL CHECK (
                     length(lease_id)=32 AND lease_id=lower(lease_id)
                     AND lease_id NOT GLOB '*[^0-9a-f]*'),
  state            TEXT NOT NULL CHECK (state IN ('claimed','heartbeat','released')),
  lease_expires_at TEXT NOT NULL,
  recovered_from   TEXT CHECK (
                     recovered_from IS NULL OR
                     (length(recovered_from)=32 AND recovered_from=lower(recovered_from)
                      AND recovered_from NOT GLOB '*[^0-9a-f]*')),
  actor            TEXT NOT NULL CHECK (length(trim(actor)) > 0),
  source           TEXT NOT NULL CHECK (length(trim(source)) > 0),
  created_at       TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_campaign_automation_worker_lease
  ON campaign_automation_worker_lease_event(run_id,id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_campaign_automation_worker_lease_claim
  ON campaign_automation_worker_lease_event(run_id,lease_id)
  WHERE state='claimed';
CREATE UNIQUE INDEX IF NOT EXISTS idx_campaign_automation_worker_lease_release
  ON campaign_automation_worker_lease_event(run_id,lease_id)
  WHERE state='released';
CREATE TRIGGER IF NOT EXISTS campaign_automation_worker_lease_lineage
  BEFORE INSERT ON campaign_automation_worker_lease_event
  WHEN (NEW.state IN ('heartbeat','released') AND NOT EXISTS (
          SELECT 1 FROM campaign_automation_worker_lease_event claim
          WHERE claim.run_id=NEW.run_id AND claim.lease_id=NEW.lease_id
            AND claim.state='claimed'))
    OR (NEW.state='claimed' AND NEW.recovered_from IS NOT NULL AND NOT EXISTS (
          SELECT 1 FROM campaign_automation_worker_lease_event prior
          WHERE prior.run_id=NEW.run_id AND prior.lease_id=NEW.recovered_from))
  BEGIN SELECT RAISE(ABORT, 'worker lease event lacks exact lineage'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_worker_lease_immutable
  BEFORE UPDATE ON campaign_automation_worker_lease_event
  BEGIN SELECT RAISE(ABORT, 'campaign worker lease events are immutable'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_worker_lease_no_delete
  BEFORE DELETE ON campaign_automation_worker_lease_event
  BEGIN SELECT RAISE(ABORT, 'campaign worker lease events are append-only'); END;
"""

_SELECTION_SNAPSHOT_DDL = """
CREATE TABLE IF NOT EXISTS campaign_automation_selection_snapshot (
  run_id               INTEGER NOT NULL,
  item_id              TEXT NOT NULL,
  dispatch_key         TEXT NOT NULL CHECK (
                         length(dispatch_key)=64 AND
                         dispatch_key=lower(dispatch_key) AND
                         dispatch_key NOT GLOB '*[^0-9a-f]*'),
  points               INTEGER NOT NULL CHECK (points >= 0),
  played               INTEGER NOT NULL CHECK (played >= 0),
  rounds               INTEGER NOT NULL CHECK (rounds >= 0),
  work_type            TEXT NOT NULL,
  destination          TEXT NOT NULL CHECK (
                         destination IN ('branch-author','human-queue')),
  title                TEXT NOT NULL,
  workorder_files_json TEXT NOT NULL CHECK (
                         json_valid(workorder_files_json) AND
                         json_type(workorder_files_json)='array'),
  pair_keys_json       TEXT NOT NULL CHECK (
                         json_valid(pair_keys_json) AND
                         json_type(pair_keys_json)='array'),
  payload_json         TEXT NOT NULL CHECK (
                         json_valid(payload_json) AND
                         json_type(payload_json)='object'),
  snapshot_sha256      TEXT NOT NULL CHECK (
                         length(snapshot_sha256)=64 AND
                         snapshot_sha256=lower(snapshot_sha256) AND
                         snapshot_sha256 NOT GLOB '*[^0-9a-f]*'),
  snapshotted_at       TEXT NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (run_id,item_id),
  FOREIGN KEY (run_id,item_id)
    REFERENCES campaign_automation_selection(run_id,item_id)
);
CREATE TRIGGER IF NOT EXISTS campaign_automation_selection_snapshot_exact
  BEFORE INSERT ON campaign_automation_selection_snapshot
  WHEN NOT EXISTS (
    SELECT 1 FROM campaign_automation_selection selected
    WHERE selected.run_id=NEW.run_id AND selected.item_id=NEW.item_id)
    OR EXISTS (
      SELECT 1 FROM json_each(NEW.workorder_files_json)
      WHERE type<>'text' OR length(trim(value))=0)
    OR EXISTS (
      SELECT 1 FROM json_each(NEW.pair_keys_json)
      WHERE type<>'text' OR length(value)<>64 OR value<>lower(value)
        OR value GLOB '*[^0-9a-f]*')
    OR (SELECT COUNT(*) FROM json_each(NEW.pair_keys_json))<>(
      SELECT COUNT(DISTINCT value) FROM json_each(NEW.pair_keys_json))
    OR EXISTS (
      SELECT 1 FROM json_each(NEW.pair_keys_json) current
      JOIN json_each(NEW.pair_keys_json) following
        ON CAST(following.key AS INTEGER)=CAST(current.key AS INTEGER)+1
      WHERE current.value>following.value)
  BEGIN SELECT RAISE(ABORT,
    'selection snapshot must exactly describe one immutable selection'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_selection_snapshot_immutable
  BEFORE UPDATE ON campaign_automation_selection_snapshot
  BEGIN SELECT RAISE(ABORT, 'campaign selection snapshots are immutable'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_selection_snapshot_no_delete
  BEFORE DELETE ON campaign_automation_selection_snapshot
  BEGIN SELECT RAISE(ABORT, 'campaign selection snapshots are append-only'); END;

DROP TRIGGER IF EXISTS campaign_automation_dispatch_intent_selection;
CREATE TRIGGER campaign_automation_dispatch_intent_selection
  BEFORE INSERT ON campaign_automation_dispatch_intent
  WHEN NOT EXISTS (
    SELECT 1 FROM campaign_automation_selection selected
    JOIN campaign_automation_selection_snapshot snapshot
      ON snapshot.run_id=selected.run_id AND snapshot.item_id=selected.item_id
    WHERE selected.run_id=NEW.run_id AND selected.item_id=NEW.item_id
      AND snapshot.dispatch_key=NEW.dispatch_key)
  BEGIN SELECT RAISE(ABORT,
    'dispatch intent must match an immutable selection snapshot'); END;

DROP TRIGGER IF EXISTS campaign_automation_dispatch_integrity;
CREATE TRIGGER campaign_automation_dispatch_integrity
  BEFORE INSERT ON campaign_automation_dispatch
  WHEN NOT EXISTS (
    SELECT 1
    FROM campaign_automation_selection selected
    JOIN campaign_automation_selection_snapshot snapshot
      ON snapshot.run_id=selected.run_id AND snapshot.item_id=selected.item_id
    JOIN campaign_automation_run run ON run.id=selected.run_id
    JOIN work_dispatch dispatched ON dispatched.id=NEW.dispatch_id
    WHERE selected.run_id=NEW.run_id
      AND selected.item_id=NEW.item_id
      AND snapshot.dispatch_key=dispatched.dispatch_key
      AND dispatched.domain_id=run.domain_id
      AND dispatched.item_id=selected.item_id
      AND dispatched.workorder_ref=selected.item_id
      AND dispatched.standing_rank=selected.standing_rank
      AND dispatched.pool_id=selected.pool_id
      AND dispatched.points=snapshot.points
      AND dispatched.played=snapshot.played
      AND (SELECT COUNT(*) FROM work_dispatch_pair pair
           WHERE pair.dispatch_id=dispatched.id)=json_array_length(snapshot.pair_keys_json)
      AND NOT EXISTS (
        SELECT 1 FROM json_each(snapshot.pair_keys_json) evidence
        WHERE NOT EXISTS (SELECT 1 FROM work_dispatch_pair pair
          WHERE pair.dispatch_id=dispatched.id AND pair.pair_key=evidence.value))
      AND dispatched.rounds=snapshot.rounds
      AND dispatched.work_type=snapshot.work_type
      AND dispatched.destination=snapshot.destination)
  BEGIN SELECT RAISE(ABORT,
    'automation dispatch must match its immutable selection snapshot'); END;
"""

_SELECTION_RESOLUTION_DDL = """
CREATE TABLE IF NOT EXISTS campaign_automation_selection_resolution (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id          INTEGER NOT NULL REFERENCES campaign_automation_run(id),
  item_id         TEXT NOT NULL CHECK (length(trim(item_id)) > 0),
  dispatch_key    TEXT NOT NULL CHECK (
                    length(dispatch_key)=64 AND
                    dispatch_key=lower(dispatch_key) AND
                    dispatch_key NOT GLOB '*[^0-9a-f]*'),
  kind            TEXT NOT NULL CHECK (kind='discarded-by-judge'),
  pending_id      INTEGER NOT NULL REFERENCES pending_judgement(id),
  score_id        INTEGER NOT NULL REFERENCES score(id),
  rating_id       TEXT NOT NULL CHECK (
                    length(trim(rating_id)) BETWEEN 1 AND 128),
  pair_key        TEXT NOT NULL CHECK (
                    length(pair_key)=64 AND pair_key=lower(pair_key) AND
                    pair_key NOT GLOB '*[^0-9a-f]*'),
  verdict         TEXT NOT NULL CHECK (verdict IN ('discard-a','discard-b')),
  judgement_round INTEGER NOT NULL CHECK (judgement_round > 0),
  detail          TEXT NOT NULL CHECK (length(detail) BETWEEN 1 AND 2048),
  event_id        INTEGER NOT NULL UNIQUE REFERENCES campaign_automation_event(id),
  resolved_at     TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE (run_id,item_id),
  FOREIGN KEY (run_id,item_id)
    REFERENCES campaign_automation_selection(run_id,item_id)
);
CREATE TRIGGER IF NOT EXISTS campaign_automation_selection_resolution_integrity
  BEFORE INSERT ON campaign_automation_selection_resolution
  WHEN NOT EXISTS (
    SELECT 1
    FROM campaign_automation_selection selected
    JOIN campaign_automation_selection_snapshot snapshot
      ON snapshot.run_id=selected.run_id AND snapshot.item_id=selected.item_id
    JOIN campaign_automation_run run ON run.id=selected.run_id
    JOIN pending_judgement pending ON pending.id=NEW.pending_id
    JOIN job_configuration config ON config.id=pending.config_id
    JOIN score evidence ON evidence.id=NEW.score_id
    JOIN campaign_automation_event event ON event.id=NEW.event_id
    WHERE selected.run_id=NEW.run_id
      AND selected.item_id=NEW.item_id
      AND snapshot.dispatch_key=NEW.dispatch_key
      AND pending.domain_id=run.domain_id
      AND pending.status='done'
      AND json_valid(pending.trace_payload)
      AND evidence.pending_id=pending.id
      AND evidence.rating_id=NEW.rating_id
      AND evidence.rating_id=COALESCE((
        SELECT revision.new_rating_id FROM judgement_revision revision
        WHERE revision.pending_id=pending.id ORDER BY revision.id DESC LIMIT 1
      ), pending.rating_id)
      AND evidence.template_id=config.template_id
      AND evidence.name='judgement.verdict'
      AND evidence.value=NEW.verdict
      AND evidence.pair_key=NEW.pair_key
      AND pending.pair_key=NEW.pair_key
      AND CAST(json_extract(pending.trace_payload,'$.round') AS INTEGER)=
          NEW.judgement_round
      AND ((NEW.verdict='discard-a'
            AND json_extract(pending.trace_payload,'$.item_a')=NEW.item_id)
        OR (NEW.verdict='discard-b'
            AND json_extract(pending.trace_payload,'$.item_b')=NEW.item_id))
      AND NOT EXISTS (
        SELECT fullkey,type,atom FROM json_tree(snapshot.payload_json)
        EXCEPT
        SELECT fullkey,type,atom FROM json_tree(json_extract(
          pending.trace_payload,
          CASE NEW.verdict WHEN 'discard-a' THEN '$.card_a' ELSE '$.card_b' END
        ))
      )
      AND NOT EXISTS (
        SELECT fullkey,type,atom FROM json_tree(json_extract(
          pending.trace_payload,
          CASE NEW.verdict WHEN 'discard-a' THEN '$.card_a' ELSE '$.card_b' END
        ))
        EXCEPT
        SELECT fullkey,type,atom FROM json_tree(snapshot.payload_json)
      )
      AND (SELECT COUNT(*) FROM json_tree(snapshot.payload_json))=(
        SELECT COUNT(*) FROM json_tree(json_extract(
          pending.trace_payload,
          CASE NEW.verdict WHEN 'discard-a' THEN '$.card_a' ELSE '$.card_b' END
        ))
      )
      AND event.run_id=NEW.run_id
      AND event.status='validating'
      AND event.actor='saturn-campaign-worker'
      AND event.identity_source='systemd:data-tournaments-campaign-worker'
      AND event.source='worker:campaign-automation:' || NEW.run_id || ':discard'
      AND event.trace_id=run.trace_id
      AND json_extract(event.detail_json,'$.event')='selection_discarded'
      AND json_extract(event.detail_json,'$.item_id')=NEW.item_id
      AND json_extract(event.detail_json,'$.dispatch_key')=NEW.dispatch_key
      AND json_extract(event.detail_json,'$.pending_id')=NEW.pending_id
      AND json_extract(event.detail_json,'$.score_id')=NEW.score_id
      AND json_extract(event.detail_json,'$.rating_id')=NEW.rating_id
      AND json_extract(event.detail_json,'$.pair_key')=NEW.pair_key
      AND json_extract(event.detail_json,'$.verdict')=NEW.verdict
      AND json_extract(event.detail_json,'$.round')=NEW.judgement_round
      AND json_extract(event.detail_json,'$.detail')=NEW.detail
      AND NOT EXISTS (SELECT 1 FROM campaign_automation_dispatch binding
        WHERE binding.run_id=NEW.run_id AND binding.item_id=NEW.item_id))
  BEGIN SELECT RAISE(ABORT,
    'selection resolution lacks exact judge discard evidence'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_selection_resolution_immutable
  BEFORE UPDATE ON campaign_automation_selection_resolution
  BEGIN SELECT RAISE(ABORT, 'campaign selection resolutions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_selection_resolution_no_delete
  BEFORE DELETE ON campaign_automation_selection_resolution
  BEGIN SELECT RAISE(ABORT, 'campaign selection resolutions are append-only'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_dispatch_unresolved_selection
  BEFORE INSERT ON campaign_automation_dispatch
  WHEN EXISTS (SELECT 1 FROM campaign_automation_selection_resolution terminal
    WHERE terminal.run_id=NEW.run_id AND terminal.item_id=NEW.item_id)
  BEGIN SELECT RAISE(ABORT,
    'resolved campaign selection cannot acquire a dispatch'); END;
"""

_RETRY_REQUEST_DDL = """
CREATE TABLE IF NOT EXISTS campaign_automation_retry_request (
  id                            INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id                        INTEGER NOT NULL REFERENCES campaign_automation_run(id),
  campaign_id                   INTEGER NOT NULL REFERENCES campaign(id),
  blocked_event_id              INTEGER NOT NULL REFERENCES campaign_automation_event(id),
  validation_revision_no        INTEGER NOT NULL CHECK (validation_revision_no >= 0),
  validation_environment_digest TEXT NOT NULL CHECK (
    (validation_revision_no=0 AND validation_environment_digest='') OR
    (validation_revision_no>=1 AND length(validation_environment_digest)=64 AND
     validation_environment_digest=lower(validation_environment_digest) AND
     validation_environment_digest NOT GLOB '*[^0-9a-f]*')),
  requested_by                  TEXT NOT NULL CHECK (
                                  length(trim(requested_by)) BETWEEN 1 AND 128 AND
                                  instr(requested_by,char(0))=0),
  identity_source               TEXT NOT NULL CHECK (
                                  length(trim(identity_source)) BETWEEN 1 AND 128 AND
                                  instr(identity_source,char(0))=0),
  source                        TEXT NOT NULL CHECK (
                                  length(trim(source)) BETWEEN 1 AND 512 AND
                                  instr(source,char(0))=0),
  trace_id                      TEXT NOT NULL CHECK (
                                  length(trace_id)=32 AND trace_id=lower(trace_id) AND
                                  trace_id NOT GLOB '*[^0-9a-f]*'),
  requested_at                  TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE (run_id,blocked_event_id)
);
CREATE TRIGGER IF NOT EXISTS campaign_automation_retry_request_integrity
  BEFORE INSERT ON campaign_automation_retry_request
  WHEN NOT EXISTS (
    SELECT 1 FROM campaign_automation_run run
    JOIN campaign_automation_event blocker ON blocker.id=NEW.blocked_event_id
    WHERE run.id=NEW.run_id AND run.campaign_id=NEW.campaign_id
      AND run.status='blocked' AND run.trace_id=NEW.trace_id
      AND blocker.run_id=run.id AND blocker.status='blocked'
      AND blocker.id=(SELECT MAX(latest.id) FROM campaign_automation_event latest
                      WHERE latest.run_id=run.id)
      AND EXISTS (
        SELECT 1 FROM campaign_loop_member member
        WHERE member.campaign_id=run.campaign_id
          AND member.user_id=NEW.requested_by
          AND member.role IN ('owner','editor'))
      AND (
        (NEW.validation_revision_no=0
         AND NEW.validation_environment_digest=''
         AND NOT EXISTS (SELECT 1 FROM campaign_automation_validation_contract base
                         WHERE base.run_id=run.id))
        OR
        (NEW.validation_revision_no=COALESCE((
           SELECT MAX(revision.revision_no)
           FROM campaign_automation_validation_contract_revision revision
           WHERE revision.run_id=run.id),1)
         AND NEW.validation_environment_digest=COALESCE((
           SELECT revision.environment_digest
           FROM campaign_automation_validation_contract_revision revision
           WHERE revision.run_id=run.id ORDER BY revision.revision_no DESC LIMIT 1),(
           SELECT base.environment_digest
           FROM campaign_automation_validation_contract base
           WHERE base.run_id=run.id)))
      ))
  BEGIN SELECT RAISE(ABORT,
    'campaign retry request does not bind current authorized blocker'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_retry_request_immutable
  BEFORE UPDATE ON campaign_automation_retry_request
  BEGIN SELECT RAISE(ABORT, 'campaign retry requests are immutable'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_retry_request_no_delete
  BEFORE DELETE ON campaign_automation_retry_request
  BEGIN SELECT RAISE(ABORT, 'campaign retry requests are append-only'); END;

CREATE TABLE IF NOT EXISTS campaign_automation_retry_event (
  id                 INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id         INTEGER NOT NULL REFERENCES campaign_automation_retry_request(id),
  state              TEXT NOT NULL CHECK (state IN ('claimed','applied','refused')),
  from_revision_no   INTEGER NOT NULL CHECK (from_revision_no >= 0),
  from_environment_digest TEXT NOT NULL CHECK (
                       (from_revision_no=0 AND from_environment_digest='') OR
                       (from_revision_no>=1 AND length(from_environment_digest)=64 AND
                        from_environment_digest=lower(from_environment_digest) AND
                        from_environment_digest NOT GLOB '*[^0-9a-f]*')),
  to_revision_no     INTEGER CHECK (to_revision_no IS NULL OR to_revision_no >= 0),
  to_environment_digest TEXT,
  worker_actor       TEXT NOT NULL CHECK (
                       length(trim(worker_actor)) BETWEEN 1 AND 128),
  worker_source      TEXT NOT NULL CHECK (
                       length(trim(worker_source)) BETWEEN 1 AND 512),
  detail_json        TEXT NOT NULL DEFAULT '{}' CHECK (
                       json_valid(detail_json) AND json_type(detail_json)='object' AND
                       length(detail_json) <= 4096),
  campaign_event_id  INTEGER UNIQUE REFERENCES campaign_automation_event(id),
  created_at         TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE (request_id,state),
  CHECK ((to_revision_no IS NULL AND to_environment_digest IS NULL) OR
         (to_revision_no IS NOT NULL AND to_environment_digest IS NOT NULL AND (
           (to_revision_no=0 AND to_environment_digest='') OR
           (to_revision_no>=1 AND length(to_environment_digest)=64 AND
            to_environment_digest=lower(to_environment_digest) AND
            to_environment_digest NOT GLOB '*[^0-9a-f]*'))))
);
CREATE TRIGGER IF NOT EXISTS campaign_automation_retry_event_integrity
  BEFORE INSERT ON campaign_automation_retry_event
  WHEN (NEW.worker_actor<>'saturn-campaign-worker')
    OR (NEW.worker_source<>'worker:campaign-automation:' || (
          SELECT request.run_id FROM campaign_automation_retry_request request
          WHERE request.id=NEW.request_id) || ':retry')
    OR NEW.from_revision_no<>(SELECT request.validation_revision_no
          FROM campaign_automation_retry_request request
          WHERE request.id=NEW.request_id)
    OR NEW.from_environment_digest<>(SELECT request.validation_environment_digest
          FROM campaign_automation_retry_request request
          WHERE request.id=NEW.request_id)
    OR (NEW.state='claimed' AND (
          NEW.campaign_event_id IS NOT NULL
          OR NEW.to_revision_no IS NOT NULL
          OR NEW.to_environment_digest IS NOT NULL
          OR EXISTS (
            SELECT 1 FROM campaign_automation_retry_event prior
            WHERE prior.request_id=NEW.request_id)))
    OR (NEW.state IN ('applied','refused') AND (
          NEW.campaign_event_id IS NULL
          OR NEW.to_revision_no IS NULL
          OR NEW.to_environment_digest IS NULL
          OR NEW.to_revision_no<>COALESCE((
            SELECT MAX(revision.revision_no)
            FROM campaign_automation_validation_contract_revision revision
            JOIN campaign_automation_retry_request request
              ON request.run_id=revision.run_id WHERE request.id=NEW.request_id),
            CASE WHEN EXISTS (
              SELECT 1 FROM campaign_automation_validation_contract base
              JOIN campaign_automation_retry_request request
                ON request.run_id=base.run_id WHERE request.id=NEW.request_id
            ) THEN 1 ELSE 0 END)
          OR NEW.to_environment_digest<>COALESCE((
            SELECT revision.environment_digest
            FROM campaign_automation_validation_contract_revision revision
            JOIN campaign_automation_retry_request request
              ON request.run_id=revision.run_id WHERE request.id=NEW.request_id
            ORDER BY revision.revision_no DESC LIMIT 1),(
            SELECT base.environment_digest
            FROM campaign_automation_validation_contract base
            JOIN campaign_automation_retry_request request
              ON request.run_id=base.run_id WHERE request.id=NEW.request_id),'')
          OR NOT EXISTS (
            SELECT 1 FROM campaign_automation_retry_event claim
            WHERE claim.request_id=NEW.request_id AND claim.state='claimed')
          OR EXISTS (
            SELECT 1 FROM campaign_automation_retry_event terminal
            WHERE terminal.request_id=NEW.request_id
              AND terminal.state IN ('applied','refused'))
          OR NOT EXISTS (
            SELECT 1 FROM campaign_automation_retry_request request
            JOIN campaign_automation_run run ON run.id=request.run_id
            JOIN campaign_automation_event event ON event.id=NEW.campaign_event_id
            WHERE request.id=NEW.request_id AND event.run_id=run.id
              AND event.actor='saturn-campaign-worker'
              AND event.identity_source='systemd:data-tournaments-campaign-worker'
              AND event.source=NEW.worker_source AND event.trace_id=request.trace_id
              AND json_extract(event.detail_json,'$.event')='retry_' || NEW.state
              AND json_extract(event.detail_json,'$.retry_request_id')=NEW.request_id
              AND event.detail_json=NEW.detail_json
              AND event.status=run.status
              AND ((NEW.state='applied' AND run.status IN ('queued','validating'))
                OR (NEW.state='refused')))))
  BEGIN SELECT RAISE(ABORT,
    'campaign retry event lacks exact request lineage'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_retry_event_immutable
  BEFORE UPDATE ON campaign_automation_retry_event
  BEGIN SELECT RAISE(ABORT, 'campaign retry events are immutable'); END;
CREATE TRIGGER IF NOT EXISTS campaign_automation_retry_event_no_delete
  BEFORE DELETE ON campaign_automation_retry_event
  BEGIN SELECT RAISE(ABORT, 'campaign retry events are append-only'); END;
"""


_RETRY_TARGET_COLUMNS_DDL = """
ALTER TABLE campaign_automation_retry_request
  ADD COLUMN target_kind TEXT NOT NULL DEFAULT 'none'
    CHECK (target_kind IN ('none','runtime-contract-revision'));
ALTER TABLE campaign_automation_retry_request
  ADD COLUMN target_repo_path TEXT NOT NULL DEFAULT ''
    CHECK (length(target_repo_path)<=4096 AND instr(target_repo_path,char(0))=0);
ALTER TABLE campaign_automation_retry_request
  ADD COLUMN target_commands_json TEXT NOT NULL DEFAULT '[]'
    CHECK (json_valid(target_commands_json) AND
           json_type(target_commands_json)='array' AND
           length(target_commands_json)<=65536);
ALTER TABLE campaign_automation_retry_request
  ADD COLUMN target_environment_digest TEXT NOT NULL DEFAULT ''
    CHECK (target_environment_digest='' OR
           (length(target_environment_digest)=64 AND
            target_environment_digest=lower(target_environment_digest) AND
            target_environment_digest NOT GLOB '*[^0-9a-f]*'));
ALTER TABLE campaign_automation_retry_request
  ADD COLUMN target_environment_json TEXT NOT NULL DEFAULT '{}'
    CHECK (json_valid(target_environment_json) AND
           json_type(target_environment_json)='object' AND
           length(target_environment_json)<=1048576);
ALTER TABLE campaign_automation_retry_request
  ADD COLUMN target_config_sha256 TEXT NOT NULL DEFAULT ''
    CHECK (target_config_sha256='' OR
           (length(target_config_sha256)=64 AND
            target_config_sha256=lower(target_config_sha256) AND
            target_config_sha256 NOT GLOB '*[^0-9a-f]*'));
"""

_RETRY_TARGET_TRIGGER_DDL = """
CREATE TRIGGER IF NOT EXISTS campaign_automation_retry_target_integrity
  BEFORE INSERT ON campaign_automation_retry_request
  WHEN NOT (
    (NEW.target_kind='none'
      AND NEW.target_repo_path=''
      AND NEW.target_commands_json='[]'
      AND NEW.target_environment_digest=''
      AND NEW.target_environment_json='{}'
      AND NEW.target_config_sha256='')
    OR
    (NEW.target_kind='runtime-contract-revision'
      AND length(NEW.target_repo_path) BETWEEN 1 AND 4096
      AND json_array_length(NEW.target_commands_json) BETWEEN 1 AND 16
      AND NEW.target_environment_digest<>''
      AND NEW.target_environment_json<>'{}'
      AND NEW.target_config_sha256<>''
      AND EXISTS (
        SELECT 1 FROM campaign_automation_run run
        WHERE run.id=NEW.run_id
          AND instr(run.last_error,'validation runtime source mismatch:')>0
      ))
  )
  BEGIN SELECT RAISE(ABORT,
    'campaign retry request lacks an exact target validation contract'); END;
"""

_RETRY_TARGET_DDL = _RETRY_TARGET_COLUMNS_DDL + _RETRY_TARGET_TRIGGER_DDL

_SCHEMA_COMPONENT = "campaign_automation"
_NEXT_BATCH_DDL = """
DROP INDEX IF EXISTS idx_campaign_automation_one_active;
CREATE UNIQUE INDEX idx_campaign_automation_one_active
  ON campaign_automation_run(campaign_id)
  WHERE status NOT IN ('complete','cancelled','ready_for_approval');
"""
from bin.lane_execution import DDL as _LANE_EXECUTION_DDL

_LANE_REPAIR_SOURCE_DDL = _LANE_EXECUTION_DDL + """
DROP TRIGGER IF EXISTS campaign_automation_repair_source_integrity;
CREATE TRIGGER IF NOT EXISTS campaign_automation_repair_source_integrity
  BEFORE INSERT ON campaign_automation_repair_event
  WHEN NOT EXISTS (
    SELECT 1
    FROM fix_branch_validation v
    JOIN campaign_automation_run r
      ON r.id=NEW.run_id
    JOIN campaign_automation_selection s
      ON s.run_id=r.id
    JOIN campaign_automation_dispatch b
      ON b.run_id=r.id AND b.item_id=s.item_id
    JOIN work_dispatch w
      ON w.id=b.dispatch_id AND w.fix_branch_id=v.fix_branch_id
      AND w.outcome='authored' AND w.domain_id=r.domain_id
    WHERE v.id=NEW.source_validation_id
      AND v.fix_branch_id=NEW.fix_branch_id
      AND v.passed=0
      AND v.tested_sha=NEW.source_sha
      AND v.log_digest=NEW.source_log_digest
      AND r.trace_id=NEW.trace_id
  )
  AND NOT EXISTS (
    SELECT 1 FROM campaign_lane_execution e
    JOIN campaign_automation_run r ON r.id=e.run_id
    JOIN campaign_automation_selection s
      ON s.run_id=e.run_id AND s.item_id=e.origin_item_id
    JOIN fix_branch_validation v ON v.fix_branch_id=e.fix_branch_id
    JOIN fix_branch f ON f.id=e.fix_branch_id
    JOIN campaign_loop_lane l ON l.id=e.lane_id AND l.campaign_id=r.campaign_id
    WHERE e.run_id=NEW.run_id AND e.fix_branch_id=NEW.fix_branch_id
      AND e.state='authored'
      AND f.base_sha=l.source_pin
      AND f.workorder_ref IN ('lane-' || e.lane_id || '-work-' || e.work_order_id,
                             'unresolved-ref:lane-' || e.lane_id || '-work-' || e.work_order_id)
      AND v.id=NEW.source_validation_id AND v.passed=0
      AND v.tested_sha=NEW.source_sha AND v.log_digest=NEW.source_log_digest
      AND r.trace_id=NEW.trace_id
  )
  BEGIN SELECT RAISE(ABORT, 'repair source must be the exact failed validation'); END;
"""

_UNITY_RETRY_TARGET_DDL = (
    'DROP TRIGGER IF EXISTS campaign_automation_retry_target_integrity;\n'
    + _RETRY_TARGET_TRIGGER_DDL.replace(
        "instr(run.last_error,'validation runtime source mismatch:')>0",
        "(instr(run.last_error,'validation runtime source mismatch:')>0 "
        "OR instr(run.last_error,'Unity adapter contract changed')>0 "
        "OR instr(run.last_error,'Unity adapter differs from its pinned contract')>0)",
    )
)

_BLOCKED_BATCH_DDL = """
DROP INDEX IF EXISTS idx_campaign_automation_one_active;
CREATE UNIQUE INDEX idx_campaign_automation_one_active
  ON campaign_automation_run(campaign_id)
  WHERE status NOT IN ('complete','cancelled','ready_for_approval','blocked');
"""

_SCHEMA_VERSION = 10
_SCHEMA_MIGRATIONS = (
    (1, _DDL),
    (2, _SCHEDULER_DDL),
    (3, _SELECTION_SNAPSHOT_DDL),
    (4, _SELECTION_RESOLUTION_DDL),
    (5, _RETRY_REQUEST_DDL),
    (6, _RETRY_TARGET_DDL),
    (7, _NEXT_BATCH_DDL),
    (8, _LANE_REPAIR_SOURCE_DDL),
    (9, _UNITY_RETRY_TARGET_DDL),
    (10, _BLOCKED_BATCH_DDL),
)
_SCHEMA_VERSION_DDL = """
CREATE TABLE IF NOT EXISTS campaign_automation_schema_version (
  component  TEXT PRIMARY KEY CHECK (component='campaign_automation'),
  version    INTEGER NOT NULL CHECK (version >= 1),
  applied_at TEXT NOT NULL DEFAULT (datetime('now'))
)
"""


def _schema_version(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute(
            "SELECT version FROM campaign_automation_schema_version "
            "WHERE component=?",
            (_SCHEMA_COMPONENT,),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table: campaign_automation_schema_version" in str(exc):
            return 0
        raise
    return int(row["version"]) if row is not None else 0


def _execute_schema_script(conn: sqlite3.Connection, script: str) -> None:
    """Execute a multi-statement script without sqlite3's implicit COMMIT.

    ``Connection.executescript`` commits an open transaction before executing
    its script.  Parsing with SQLite's own completeness predicate preserves the
    caller's ``BEGIN IMMEDIATE`` across every table/index/trigger statement,
    including trigger bodies which contain internal semicolons.
    """
    pending = []
    for line in script.splitlines(keepends=True):
        pending.append(line)
        statement = "".join(pending)
        if not sqlite3.complete_statement(statement):
            continue
        if statement.strip():
            conn.execute(statement)
        pending.clear()
    if "".join(pending).strip():
        raise RuntimeError("incomplete campaign automation schema statement")


def init() -> None:
    from bin import fix_branches, judgement

    judgement.init_db()
    # Service startup must migrate legacy validation rows before retry/reuse.
    fix_branches.init()
    # Selection/recovery can query dispatch before the first authoring attempt.
    # Bootstrap its ledger even when this campaign schema is already current.
    # Avoid dispatch.init() on ordinary reads: it reinstalls dispatch triggers.
    with dbutil.connect() as conn:
        dispatch_tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
            "('work_dispatch','work_dispatch_pair','work_dispatch_recovery')"
        )}
    if len(dispatch_tables) != 3:
        from bin import dispatch
        dispatch.init()
    from bin import human_review
    human_review.init()
    with dbutil.connect() as conn:
        # Current-schema calls (including get_run's defensive initialization)
        # are read-only and never replace triggers.  The unlocked read is only
        # an optimization: an outdated observer rechecks after acquiring the
        # write lock, so concurrent initializers cannot replay a migration.
        if _schema_version(conn) == _SCHEMA_VERSION:
            return
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(_SCHEMA_VERSION_DDL)
        current = _schema_version(conn)
        if current > _SCHEMA_VERSION:
            raise RuntimeError(
                f"campaign automation schema version {current} is newer than "
                f"this worker supports ({_SCHEMA_VERSION})"
            )
        for version, script in _SCHEMA_MIGRATIONS:
            if version <= current:
                continue
            if version == 6:
                columns = {
                    str(row["name"])
                    for row in conn.execute(
                        "PRAGMA table_info(campaign_automation_retry_request)"
                    ).fetchall()
                }
                target_columns = {
                    "target_kind",
                    "target_repo_path",
                    "target_commands_json",
                    "target_environment_digest",
                    "target_environment_json",
                    "target_config_sha256",
                }
                present = columns & target_columns
                if present and present != target_columns:
                    raise RuntimeError(
                        "campaign retry target migration is partially applied"
                    )
                _execute_schema_script(
                    conn,
                    _RETRY_TARGET_TRIGGER_DDL
                    if present == target_columns
                    else script,
                )
            else:
                _execute_schema_script(conn, script)
            conn.execute(
                "INSERT INTO campaign_automation_schema_version"
                "(component,version,applied_at) VALUES (?,?,datetime('now')) "
                "ON CONFLICT(component) DO UPDATE SET "
                "version=excluded.version,applied_at=excluded.applied_at",
                (_SCHEMA_COMPONENT, version),
            )
        conn.commit()

def _run_row(conn: sqlite3.Connection, run_id: int) -> sqlite3.Row:
    run = conn.execute(
        "SELECT * FROM campaign_automation_run WHERE id=?", (run_id,)
    ).fetchone()
    if run is None:
        raise LookupError(f"no campaign automation run {run_id}")
    return run

def _pool_payload_json(payload: Any) -> str:
    if not isinstance(payload, dict):
        # A non-object is invalid persisted campaign content, not a bad Python
        # call signature; callers deliberately surface one validation class.
        raise ValueError("campaign selection payload must be a JSON object")  # noqa: TRY004
    return json.dumps(payload, sort_keys=True, ensure_ascii=False)


def _snapshot_digest(run_id: int, selection: dict, snapshot: dict) -> str:
    material = {
        "item_id": selection["item_id"],
        "run_id": int(run_id),
        "standing_rank": int(selection["standing_rank"]),
        "pool_id": selection["pool_id"],
        "dispatch_key": snapshot["dispatch_key"],
        "points": int(snapshot["points"]),
        "played": int(snapshot["played"]),
        "rounds": int(snapshot["rounds"]),
        "work_type": snapshot["work_type"],
        "destination": snapshot["destination"],
        "title": snapshot["title"],
        "workorder_files": json.loads(snapshot["workorder_files_json"]),
        "pair_keys": json.loads(snapshot["pair_keys_json"]),
        "payload": json.loads(snapshot["payload_json"]),
    }
    return hashlib.sha256(_canonical(material).encode("utf-8")).hexdigest()


def _selection_snapshot(run_id: int, entry: Any) -> tuple[dict, dict]:
    from bin import dispatch

    item_id = str(entry.item_id).strip()
    rank = int(entry.rank)
    pool_id = str(entry.standing.pool_id).strip()
    dispatch_key = str(entry.key).strip()
    payload_json = _pool_payload_json(entry.payload)
    if hashlib.sha256(payload_json.encode("utf-8")).hexdigest() != dispatch_key:
        raise ValueError(
            f"campaign selection {item_id!r} dispatch key does not hash its payload"
        )
    workorder_files = list(entry.workorder_files)
    derived_work_type = dispatch.work_type_of(entry.payload)
    derived = (
        dispatch._title_of(entry.payload),
        dispatch.workorder_files_of(entry.payload),
        derived_work_type,
        dispatch.destination_for(derived_work_type),
    )
    supplied = (
        str(entry.title), workorder_files, str(entry.work_type),
        str(entry.destination),
    )
    if supplied != derived:
        raise ValueError("campaign selection disagrees with its payload semantics")
    pair_keys = sorted(set(entry.standing.pair_keys))
    if any(not isinstance(value, str) or not value.strip() for value in workorder_files):
        raise ValueError("campaign selection work-order files must be non-empty strings")
    if any(not re.fullmatch(r"[0-9a-f]{64}", str(value)) for value in pair_keys):
        raise ValueError("campaign selection pair keys must be lowercase SHA-256 values")
    selected = {
        "item_id": item_id,
        "standing_rank": rank,
        "pool_id": pool_id,
    }
    snapshot = {
        "item_id": item_id,
        "dispatch_key": dispatch_key,
        "points": int(entry.points),
        "played": int(entry.played),
        "rounds": int(entry.standing.rounds),
        "work_type": str(entry.work_type),
        "destination": str(entry.destination),
        "title": str(entry.title),
        "workorder_files_json": _canonical(workorder_files),
        "pair_keys_json": _canonical(pair_keys),
        "payload_json": payload_json,
    }
    snapshot["snapshot_sha256"] = _snapshot_digest(run_id, selected, snapshot)
    return selected, snapshot


def _insert_selection_snapshot(
    conn: sqlite3.Connection, run_id: int, snapshot: dict
) -> None:
    conn.execute(
        "INSERT INTO campaign_automation_selection_snapshot("
        "run_id,item_id,dispatch_key,points,played,rounds,work_type,destination,"
        "title,workorder_files_json,pair_keys_json,payload_json,snapshot_sha256) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            run_id, snapshot["item_id"], snapshot["dispatch_key"],
            snapshot["points"], snapshot["played"], snapshot["rounds"],
            snapshot["work_type"], snapshot["destination"], snapshot["title"],
            snapshot["workorder_files_json"], snapshot["pair_keys_json"],
            snapshot["payload_json"],
            snapshot["snapshot_sha256"],
        ),
    )


def _selection_signature(rows: list[Any]) -> list[tuple[str, int, str]]:
    return [
        (str(row["item_id"]), int(row["standing_rank"]), str(row["pool_id"]))
        for row in rows
    ]


def _start_validating_locked(conn: sqlite3.Connection, run: dict) -> None:
    """Publish ``validating`` only in the transaction that binds selection."""
    _assert_run_lease(conn, int(run["id"]))
    current = _run_row(conn, int(run["id"]))
    if current["status"] == "validating":
        return
    if current["status"] != "dispatching":
        raise RuntimeError(
            f"campaign run {run['id']} cannot start validation from "
            f"{current['status']!r}"
        )
    conn.execute(
        "UPDATE campaign_automation_run SET status='validating',last_error='',"
        "updated_at=datetime('now') WHERE id=?",
        (run["id"],),
    )
    _event(
        conn,
        current,
        status="validating",
        actor=WORKER_ACTOR,
        identity_source=WORKER_IDENTITY_SOURCE,
        source=f"worker:campaign-automation:{run['id']}",
        detail={
            "message": "launching fresh microVMs serially for ranked work orders",
            "vm_launch_concurrency": VM_LAUNCH_CONCURRENCY,
            "selection_bound": True,
        },
    )


def _record_selection(
    run: dict, entries: list[Any], *, before_commit=None,
    start_validating: bool = False,
) -> list[dict]:
    """Atomically bind the bounded standing identities and full queue inputs."""
    prepared = [
        _selection_snapshot(int(run["id"]), entry) for entry in entries
    ]
    prepared.sort(key=lambda item: item[0]["standing_rank"])
    selected = [item[0] for item in prepared]
    snapshots = [item[1] for item in prepared]
    if len(selected) > int(run["max_improvements"]):
        raise ValueError("campaign selection exceeds max_improvements")
    if any(not row["item_id"] or not row["pool_id"] for row in selected):
        raise ValueError("campaign selection requires item and pool identities")
    if len({row["item_id"] for row in selected}) != len(selected):
        raise ValueError("campaign selection contains duplicate item identities")
    if len({row["standing_rank"] for row in selected}) != len(selected):
        raise ValueError("campaign selection contains duplicate standings ranks")
    with dbutil.connect(immediate=True) as conn:
        persisted = conn.execute(
            "SELECT item_id,standing_rank,pool_id FROM campaign_automation_selection "
            "WHERE run_id=? ORDER BY standing_rank",
            (run["id"],),
        ).fetchall()
        existing_snapshots = conn.execute(
            "SELECT * FROM campaign_automation_selection_snapshot "
            "WHERE run_id=? ORDER BY item_id", (run["id"],)
        ).fetchall()
        if persisted:
            if _selection_signature(persisted) != _selection_signature(selected):
                raise RuntimeError(
                    "campaign standings selection changed after it was recorded; "
                    "refusing to redefine the run"
                )
            if existing_snapshots and len(existing_snapshots) != len(persisted):
                raise RuntimeError("campaign selection has a partial immutable snapshot")
            if existing_snapshots:
                existing_identity = {
                    str(row["item_id"]): str(row["snapshot_sha256"])
                    for row in existing_snapshots
                }
                prepared_identity = {
                    row["item_id"]: row["snapshot_sha256"] for row in snapshots
                }
                if existing_identity != prepared_identity:
                    raise RuntimeError(
                        "campaign selection snapshot changed after recording")
            if not existing_snapshots:
                for snapshot in snapshots:
                    _insert_selection_snapshot(conn, int(run["id"]), snapshot)
            if start_validating:
                _start_validating_locked(conn, run)
            if before_commit is not None:
                before_commit(conn)
            conn.commit()
            return [dict(row) for row in persisted]

        conn.executemany(
            "INSERT INTO campaign_automation_selection"
            "(run_id,item_id,standing_rank,pool_id) VALUES (?,?,?,?)",
            [(run["id"], *row) for row in _selection_signature(selected)],
        )
        for snapshot in snapshots:
            _insert_selection_snapshot(conn, int(run["id"]), snapshot)
        if start_validating:
            _start_validating_locked(conn, run)
        if before_commit is not None:
            before_commit(conn)
        conn.commit()
    return selected

def _event(
    conn: sqlite3.Connection,
    run: sqlite3.Row | dict,
    *,
    status: str,
    actor: str,
    identity_source: str,
    source: str,
    detail: dict,
) -> int:
    cur = conn.execute(
        "INSERT INTO campaign_automation_event"
        "(run_id,status,actor,identity_source,source,detail_json,trace_id) "
        "VALUES (?,?,?,?,?,?,?)",
        (run["id"], status, actor, identity_source, source, _canonical(detail),
         run["trace_id"]),
    )
    event_id = int(cur.lastrowid)

    activity_event_type = (
        f"automation:{detail['event']}"
        if str(detail.get("event", "")).startswith("repair_")
        else "automation:refutation_archived"
        if detail.get("event") == "legacy_refutation_archived"
        else f"automation:{status}"
    )

    try:
        activity = conn.execute(
            "INSERT INTO campaign_loop_activity"
            "(campaign_id,lane_id,actor,event_type,detail_json,provenance_json) "
            "VALUES (?,NULL,?,?,?,?)",
            (
                run["campaign_id"], actor, activity_event_type,
                _canonical({"run_id": run["id"], **detail}),
                _canonical({
                    "actor": actor, "identity_source": identity_source,
                    "source": source, "langfuse_trace_id": run["trace_id"],
                }),
            ),
        )
        conn.executemany(
            "INSERT INTO campaign_loop_notification"
            "(campaign_id,recipient,activity_id,kind) VALUES (?,?,?,'automation')",
            [
                (run["campaign_id"], recipient["user_id"], activity.lastrowid)
                for recipient in conn.execute(
                    "SELECT user_id FROM campaign_loop_member "
                    "WHERE campaign_id=? AND notifications=1 AND user_id<>?",
                    (run["campaign_id"], actor),
                ).fetchall()
            ],
        )
    except sqlite3.OperationalError:
        pass
    return event_id


def _utc_timestamp(offset_seconds: int = 0) -> str:
    return (
        datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    ).strftime("%Y-%m-%d %H:%M:%S")


class RunLeaseLost(RuntimeError):
    """The worker no longer owns the durable run beat it started."""


_ACTIVE_RUN_LEASE = threading.local()


def _latest_run_lease(conn: sqlite3.Connection, run_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM campaign_automation_worker_lease_event "
        "WHERE run_id=? ORDER BY id DESC LIMIT 1", (run_id,)
    ).fetchone()


def _assert_run_lease(conn: sqlite3.Connection, run_id: int) -> None:
    """Fence every mutation made by a work_once owner after external work."""
    claim = getattr(_ACTIVE_RUN_LEASE, "claim", None)
    if claim is None or int(claim["run_id"]) != int(run_id):
        return
    latest = _latest_run_lease(conn, run_id)
    if (
        latest is None
        or latest["lease_id"] != claim["lease_id"]
        or latest["state"] == "released"
        or str(latest["lease_expires_at"]) <= _utc_timestamp()
    ):
        raise RunLeaseLost(
            f"campaign automation run {run_id} lost worker lease "
            f"{claim['lease_id']}"
        )


def _try_run_lock(run_id: int):
    lock_dir = dbutil.data_home() / "campaign-automation-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_file = (lock_dir / f"run-{run_id}.lock").open("a+")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.close()
        return None
    return lock_file


def _run_is_actionable(conn: sqlite3.Connection, run: sqlite3.Row) -> bool:
    if run["status"] in ACTIONABLE_STATUSES:
        return True
    if run["status"] == "ready_for_approval":
        from bin import lane_execution, source_review_gate
        if (lane_execution.pending(int(run["id"])) or _repairs_pending(dict(run))
                or source_review_gate.pending_branches(int(run["id"]))):
            return True
        if _project_flow_run(run):
            # Project-flow completion requires reviewed PRs. Legacy human
            # routing alone must not keep an idle batch monopolizing polls.
            return _maybe_complete(run)
        rows = conn.execute(
            "SELECT w.outcome,f.status FROM campaign_automation_selection s "
            "LEFT JOIN campaign_automation_selection_resolution terminal ON "
            "terminal.run_id=s.run_id AND terminal.item_id=s.item_id "
            "JOIN campaign_automation_dispatch b ON b.id=("
            " SELECT MAX(latest.id) FROM campaign_automation_dispatch latest "
            " WHERE latest.run_id=s.run_id AND latest.item_id=s.item_id) "
            "JOIN work_dispatch w ON w.id=b.dispatch_id "
            "LEFT JOIN fix_branch f ON f.id=w.fix_branch_id "
            "WHERE s.run_id=? AND terminal.id IS NULL",
            (run["id"],),
        ).fetchall()
        selected = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM campaign_automation_selection WHERE run_id=?",
                (run["id"],),
            ).fetchone()["n"]
        )
        resolved = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM campaign_automation_selection_resolution "
                "WHERE run_id=?", (run["id"],)
            ).fetchone()["n"]
        )
        return selected > 0 and len(rows) + resolved == selected and all(
            row["outcome"] == "routed-to-human"
            or row["status"] in ("shipped", "rejected")
            for row in rows
        )
    if run["status"] != "waiting_human":
        return False
    pending = conn.execute(
        "SELECT COUNT(*) AS n FROM pending_judgement p "
        "JOIN job_configuration c ON c.id=p.config_id "
        "WHERE p.domain_id=? AND p.status='pending' AND c.rater_type='human'",
        (run["domain_id"],),
    ).fetchone()
    if int(pending["n"]) == 0:
        return True
    if _project_flow_run(run):
        # A new Swiss round must not strand work whose existing human results
        # already establish a position. Apply the same eligibility rule as the
        # execution path before taking the worker lease.
        from bin import dispatch
        domain = conn.execute(
            "SELECT name FROM domain WHERE id=?", (run["domain_id"],)
        ).fetchone()
        queued_run = dict(run, domain_name=domain["name"])
        return bool(_unselected_queue(queued_run, dispatch))
    return False


def _claim_run_lease(run_id: int) -> dict | None:
    """Claim one run under the same-host kernel lock; recover dead owners."""
    lock_file = _try_run_lock(run_id)
    if lock_file is None:
        return None
    try:
        with dbutil.connect(immediate=True) as conn:
            run = _run_row(conn, run_id)
            if not _run_is_actionable(conn, run):
                conn.commit()
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                lock_file.close()
                return None
            prior = _latest_run_lease(conn, run_id)
            recovered_from = (
                prior["lease_id"]
                if prior is not None and prior["state"] != "released"
                else None
            )
            lease_id = uuid.uuid4().hex
            expires = _utc_timestamp(RUN_LEASE_SECONDS)
            conn.execute(
                "INSERT INTO campaign_automation_worker_lease_event"
                "(run_id,lease_id,state,lease_expires_at,recovered_from,actor,source) "
                "VALUES (?,?,'claimed',?,?,?,?)",
                (
                    run_id, lease_id, expires, recovered_from, WORKER_ACTOR,
                    f"worker:campaign-automation:{run_id}",
                ),
            )
            conn.commit()
        return {
            "run_id": run_id,
            "lease_id": lease_id,
            "lease_expires_at": expires,
            "recovered_from": recovered_from,
            "lock_file": lock_file,
        }
    except BaseException:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        lock_file.close()
        raise


def _heartbeat_run_lease(claim: dict) -> bool:
    with dbutil.connect(immediate=True) as conn:
        latest = _latest_run_lease(conn, int(claim["run_id"]))
        if (
            latest is None
            or latest["lease_id"] != claim["lease_id"]
            or latest["state"] == "released"
            or str(latest["lease_expires_at"]) <= _utc_timestamp()
        ):
            conn.commit()
            return False
        conn.execute(
            "INSERT INTO campaign_automation_worker_lease_event"
            "(run_id,lease_id,state,lease_expires_at,actor,source) "
            "VALUES (?,?,'heartbeat',?,?,?)",
            (
                claim["run_id"], claim["lease_id"],
                _utc_timestamp(RUN_LEASE_SECONDS), WORKER_ACTOR,
                f"worker:campaign-automation:{claim['run_id']}",
            ),
        )
        conn.commit()
    return True


def _release_run_lease(claim: dict) -> None:
    try:
        with dbutil.connect(immediate=True) as conn:
            latest = _latest_run_lease(conn, int(claim["run_id"]))
            if (
                latest is not None
                and latest["lease_id"] == claim["lease_id"]
                and latest["state"] != "released"
            ):
                conn.execute(
                    "INSERT INTO campaign_automation_worker_lease_event"
                    "(run_id,lease_id,state,lease_expires_at,actor,source) "
                    "VALUES (?,?,'released',?,?,?)",
                    (
                        claim["run_id"], claim["lease_id"], _utc_timestamp(),
                        WORKER_ACTOR,
                        f"worker:campaign-automation:{claim['run_id']}",
                    ),
                )
            conn.commit()
    finally:
        lock_file = claim["lock_file"]
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        lock_file.close()


@contextmanager
def _run_lease_heartbeats(claim: dict):
    seconds = int(os.environ.get(
        "CAMPAIGN_RUN_HEARTBEAT_SECONDS", str(RUN_HEARTBEAT_SECONDS)
    ))
    if not 1 <= seconds < RUN_LEASE_SECONDS:
        raise ValueError(
            "CAMPAIGN_RUN_HEARTBEAT_SECONDS must be positive and lower than the run lease"
        )
    stop = threading.Event()
    failures: list[BaseException] = []

    def beat() -> None:
        while not stop.wait(seconds):
            try:
                if not _heartbeat_run_lease(claim):
                    failures.append(RunLeaseLost("run lease heartbeat lost ownership"))
                    return
            except BaseException as exc:  # noqa: BLE001
                failures.append(exc)
                return

    thread = threading.Thread(
        target=beat, name=f"campaign-run-heartbeat-{claim['run_id']}", daemon=True
    )
    thread.start()
    _ACTIVE_RUN_LEASE.claim = claim
    try:
        yield
        if failures:
            raise RunLeaseLost(f"run lease heartbeat failed: {failures[0]}")
    finally:
        stop.set()
        thread.join(timeout=max(1, seconds + 1))
        _ACTIVE_RUN_LEASE.claim = None
        _release_run_lease(claim)


def _repair_reset_boundary(conn: sqlite3.Connection, run_id: int, fix_branch_id: int | None = None) -> int:
    """Return the repair-event boundary authorized by the latest explicit retry."""
    row = conn.execute(
        "SELECT json_extract(detail_json,'$.repair_reset_after_event_id') AS boundary "
        "FROM campaign_automation_event WHERE run_id=? "
        "AND json_type(detail_json,'$.repair_reset_after_event_id')='integer' "
        "AND (json_type(detail_json,'$.repair_reset_branch_id') IS NULL "
        "OR json_extract(detail_json,'$.repair_reset_branch_id')=?) "
        "ORDER BY id DESC LIMIT 1",
        (run_id, fix_branch_id),
    ).fetchone()
    if row is None:
        return 0
    boundary = int(row["boundary"])
    if boundary < 0:
        raise RuntimeError("repair retry boundary cannot be negative")
    return boundary


def _repair_event(
    conn: sqlite3.Connection,
    run: sqlite3.Row | dict,
    source: sqlite3.Row | dict,
    *,
    state: str,
    detail: dict | None = None,
    result_validation_id: int | None = None,
    result_sha: str | None = None,
    worker_lease_id: str | None = None,
    lease_expires_at: str | None = None,
) -> int:
    """Append one fully attributed repair fact. Repair history is never rewritten."""
    cur = conn.execute(
        "INSERT INTO campaign_automation_repair_event"
        "(run_id,fix_branch_id,source_validation_id,attempt_no,max_attempts,"
        "state,source_sha,source_log_digest,result_validation_id,result_sha,"
        "detail_json,actor,identity_source,source,trace_id,worker_lease_id,"
        "lease_expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            run["id"],
            source["fix_branch_id"],
            source["source_validation_id"],
            source["attempt_no"],
            source["max_attempts"],
            state,
            source["source_sha"],
            source["source_log_digest"],
            result_validation_id,
            result_sha,
            _canonical(detail or {}),
            WORKER_ACTOR,
            WORKER_IDENTITY_SOURCE,
            f"worker:campaign-automation:{run['id']}:repair",
            run["trace_id"],
            worker_lease_id,
            lease_expires_at,
        ),
    )
    repair_event_id = int(cur.lastrowid)
    if state in ("queued", "passed", "refuted", "exhausted"):
        disposition = {
            key: (detail or {}).get(key)
            for key in ("refusal_id", "disposition", "reason")
            if (detail or {}).get(key) is not None
        }
        _event(
            conn,
            run,
            status="blocked" if _run_row(conn, int(run['id']))['status'] == 'blocked' else "validating",
            actor=WORKER_ACTOR,
            identity_source=WORKER_IDENTITY_SOURCE,
            source=f"worker:campaign-automation:{run['id']}:repair",
            detail={
                "event": f"repair_{state}",
                "repair_event_id": repair_event_id,
                "fix_branch_id": int(source["fix_branch_id"]),
                "attempt_no": int(source["attempt_no"]),
                "source_validation_id": int(source["source_validation_id"]),
                "result_validation_id": result_validation_id,
                "source_sha": source["source_sha"],
                "result_sha": result_sha,
                "source_log_digest": source["source_log_digest"],
                **disposition,
            },
        )
    return repair_event_id



def _validation_row(
    conn: sqlite3.Connection, fix_branch_id: int, validation_id: int
) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM fix_branch_validation WHERE id=? AND fix_branch_id=?",
        (validation_id, fix_branch_id),
    ).fetchone()
    if row is None:
        raise RuntimeError(
            f"validation {validation_id} does not belong to fix_branch "
            f"{fix_branch_id}"
        )
    return row


def _repair_source(
    validation: sqlite3.Row | dict, *, attempt_no: int
) -> dict:
    if bool(validation["passed"]):
        raise RuntimeError(
            f"refusing to repair passed validation {validation['id']}"
        )
    digest = str(validation["log_digest"] or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise RuntimeError(
            f"failed validation {validation['id']} has no exact log digest; "
            "refusing an ungrounded repair"
        )
    return {
        "fix_branch_id": int(validation["fix_branch_id"]),
        "source_validation_id": int(validation["id"]),
        "attempt_no": attempt_no,
        "max_attempts": MAX_REPAIR_ATTEMPTS,
        "source_sha": str(validation["tested_sha"]),
        "source_log_digest": digest,
    }


def _repair_detail(validation_result: dict) -> dict:
    return {
        key: validation_result.get(key)
        for key in (
            "environment_digest",
            "reused",
            "reused_validation_id",
            "reuse_reason",
        )
    }


def _aggregate_validation_result(fix_branch_id: int, result: dict, *, conn=None) -> dict:
    """Keep check provenance while routing by the current aggregate verdict."""
    from bin import fix_branches

    if conn is None:
        current = fix_branches.current_validation(fix_branch_id)
    else:
        branch = fix_branches._get_row(conn, fix_branch_id)
        current = fix_branches._effective_validation(conn, fix_branch_id, branch["head_sha"])
    if current is None or current["tested_sha"] != result["tested_sha"]:
        raise RuntimeError("validation result no longer describes the current head")
    if current["id"] == result.get("validation_id"):
        return result
    return {
        **result,
        "check_result": result,
        "validation_id": current["id"],
        "passed": bool(current["passed"]),
        "log_digest": current["log_digest"],
        "environment_digest": current["environment_digest"],
        "reused": False,
        "reused_validation_id": None,
        "reuse_reason": None,
    }


def _queue_repair(run: dict, fix_branch_id: int, validation_result: dict) -> bool:
    """Queue one repair for an exact failed validation, at most once."""
    requested_validation_id = int(validation_result["validation_id"])
    with dbutil.connect(immediate=True) as conn:
        _assert_run_lease(conn, int(run["id"]))
        validation = _validation_row(conn, fix_branch_id, requested_validation_id)
        branch = conn.execute(
            "SELECT head_sha FROM fix_branch WHERE id=?", (fix_branch_id,)
        ).fetchone()
        from bin import fix_branches
        latest = (
            fix_branches._effective_validation(conn, fix_branch_id, branch["head_sha"])
            if branch is not None else None
        )
        # A validator result can lose a race to another exact-head validation or
        # a newly authored head before it reaches this transaction. Ground the
        # queue in the newest exact failed row; otherwise leave the new state for
        # the next validation beat instead of scheduling stale repair work.
        if (
            branch is None
            or latest is None
            or str(branch["head_sha"]) != str(validation_result["tested_sha"])
            or str(latest["tested_sha"]) != str(branch["head_sha"])
            or bool(latest["passed"])
        ):
            conn.commit()
            return False
        validation = latest
        validation_id = int(validation["id"])
        if bool(validation["passed"]):
            raise RuntimeError(
                f"validator result disagrees with passed validation {validation_id}"
            )
        if str(validation["tested_sha"]) != str(validation_result["tested_sha"]):
            raise RuntimeError(
                f"validator result SHA disagrees with validation {validation_id}"
            )
        review_gate = validation["green_cmd"] == "source-review-gate"
        existing = conn.execute(
            "SELECT id FROM campaign_automation_repair_event "
            "WHERE run_id=? AND fix_branch_id=? AND "
            "(source_validation_id=? OR result_validation_id=? "
            "OR source_sha=? OR (?=0 AND result_sha=?)) LIMIT 1",
            (run["id"], fix_branch_id, validation_id, validation_id,
             validation["tested_sha"], int(review_gate), validation["tested_sha"]),
        ).fetchone()
        disposition = conn.execute(
            "SELECT id FROM campaign_automation_repair_event "
            "WHERE run_id=? AND fix_branch_id=? "
            "AND (state IN ('refuted','exhausted') OR (?=0 AND state='passed')) LIMIT 1",
            (run["id"], fix_branch_id, int(review_gate)),
        ).fetchone()
        if existing is not None or disposition is not None:
            conn.commit()
            return False
        prior = int(
            conn.execute(
                "SELECT COALESCE(MAX(attempt_no),0) AS n "
                "FROM campaign_automation_repair_event "
                "WHERE run_id=? AND fix_branch_id=?",
                (run["id"], fix_branch_id),
            ).fetchone()["n"]
        )
        attempt_no = prior + 1
        if attempt_no > MAX_REPAIR_ATTEMPTS:
            raise RuntimeError(
                f"repair attempt history for fix_branch {fix_branch_id} exceeds "
                f"the {MAX_REPAIR_ATTEMPTS}-attempt bound without a disposition"
            )
        source = _repair_source(validation, attempt_no=attempt_no)
        detail = _repair_detail(validation_result)
        detail["environment_digest"] = validation["environment_digest"]
        if validation_id != requested_validation_id:
            detail["superseded_validation_id"] = requested_validation_id
        _repair_event(
            conn,
            run,
            source,
            state="queued",
            detail=detail,
        )
        conn.commit()
    return True


def _claim_repair(run: dict) -> dict:
    """Try later repairs before declaring the entire queue delayed or exhausted."""
    skipped = set()
    deferred = []
    while True:
        result = _claim_repair_candidate(run, skipped)
        branch_id = result.pop('_deferred_branch_id', None)
        if result['claim'] is not None or result['worker_active']:
            return result
        if branch_id is None:
            return next((item for item in deferred if item['backoff_active']),
                        deferred[0] if deferred else result)
        if branch_id in skipped:
            raise RuntimeError('Repair queue did not advance past a deferred branch')
        skipped.add(branch_id)
        deferred.append(result)


def _claim_repair_candidate(run: dict, skipped: set[int]) -> dict:
    """Atomically claim one repair, distinguish live work from timed backoff."""
    superseded = sorted(set(_superseded_branch_ids(int(run["id"]))) | skipped)
    marks = ",".join("?" for _ in superseded) or "NULL"
    exclusion = f"AND q.fix_branch_id NOT IN ({marks}) " if superseded else ""
    with dbutil.connect(immediate=True) as conn:
        queued = conn.execute(
            "SELECT q.* FROM campaign_automation_repair_event q "
            "WHERE q.run_id=? " + exclusion + "AND q.state='queued' AND NOT EXISTS ("
            " SELECT 1 FROM campaign_automation_repair_event done"
            " WHERE done.run_id=q.run_id AND done.fix_branch_id=q.fix_branch_id"
            " AND done.attempt_no=q.attempt_no"
            " AND done.state IN ('authored','failed','passed','refuted','exhausted')"
            ") ORDER BY q.id LIMIT 1",
            (run["id"], *superseded),
        ).fetchone()
        if queued is None:
            conn.commit()
            return {
                "claim": None, "worker_active": False,
                "backoff_active": False, "infra_exhausted": False,
            }
        lease = conn.execute(
            "SELECT * FROM campaign_automation_repair_event "
            "WHERE run_id=? AND fix_branch_id=? AND attempt_no=? "
            "AND state IN ('started','heartbeat') ORDER BY id DESC LIMIT 1",
            (run["id"], queued["fix_branch_id"], queued["attempt_no"]),
        ).fetchone()
        now = _utc_timestamp()
        lease_detail = json.loads(lease["detail_json"]) if lease is not None else {}
        feedback = lease_detail.get('draft_feedback') or {}
        if feedback.get('state') == 'queued':
            pending = conn.execute(
                "SELECT 1 FROM unity_validation_job j JOIN incomplete_draft_native_job d ON d.job_id=j.id "
                "WHERE j.fix_branch_id=? AND d.manifest_sha256=? AND j.state IN ('queued','running') LIMIT 1",
                (queued['fix_branch_id'], feedback['manifest_sha256']),
            ).fetchone()
            if pending:
                conn.commit()
                return {'claim': None, 'worker_active': False, 'backoff_active': True,
                        'infra_exhausted': False, 'awaiting_draft_checks': True,
                        '_deferred_branch_id': int(queued['fix_branch_id'])}
        backoff = lease_detail.get("classification") in ("infrastructure-error", "command-error")
        if lease is not None and str(lease["lease_expires_at"]) > now:
            conn.commit()
            return {
                "claim": None,
                "worker_active": not backoff,
                "backoff_active": backoff,
                "infra_exhausted": False,
                "_deferred_branch_id": int(queued["fix_branch_id"]) if backoff else None,
                "lease_id": lease["worker_lease_id"],
                "lease_expires_at": lease["lease_expires_at"],
            }
        if lease is not None:
            reset_boundary = _repair_reset_boundary(conn, int(run["id"]), int(queued["fix_branch_id"]))
            starts = int(
                conn.execute(
                    "SELECT COUNT(*) AS n FROM campaign_automation_repair_event "
                    "WHERE run_id=? AND fix_branch_id=? AND attempt_no=? "
                    "AND state='started' AND id>?",
                    (
                        run["id"], queued["fix_branch_id"], queued["attempt_no"],
                        reset_boundary,
                    ),
                ).fetchone()["n"]
            )
            if starts >= MAX_REPAIR_INFRA_FAILURES:
                if lease_detail.get("retrying") is not False:
                    _repair_event(
                        conn, run, queued, state="heartbeat",
                        detail={
                            "classification": "infrastructure-error",
                            "error": "repair worker lease expired repeatedly",
                            "failure_no": starts,
                            "max_failures": MAX_REPAIR_INFRA_FAILURES,
                            "retrying": False,
                        },
                        worker_lease_id=lease["worker_lease_id"],
                        lease_expires_at=now,
                    )
                conn.commit()
                return {
                    "claim": None, "worker_active": False,
                    "backoff_active": False, "infra_exhausted": True,
                    "_deferred_branch_id": int(queued["fix_branch_id"]),
                }
        lease_id = uuid.uuid4().hex
        expires = _utc_timestamp(REPAIR_LEASE_SECONDS)
        detail = {}
        if lease is not None:
            detail = {
                "recovered_expired_lease_id": lease["worker_lease_id"],
                "recovered_expired_at": lease["lease_expires_at"],
            }
        event_id = _repair_event(
            conn, run, queued, state="started", detail=detail,
            worker_lease_id=lease_id, lease_expires_at=expires,
        )
        conn.commit()
        claim = dict(queued)
        claim.update(
            worker_lease_id=lease_id,
            lease_expires_at=expires,
            started_event_id=event_id,
            recovered=lease is not None,
        )
        return {
            "claim": claim, "worker_active": False,
            "backoff_active": False, "infra_exhausted": False,
        }


def _heartbeat_repair(run: dict, claim: dict) -> bool:
    """Extend only the currently-owned repair lease; a recovered owner wins."""
    with dbutil.connect(immediate=True) as conn:
        latest = conn.execute(
            "SELECT * FROM campaign_automation_repair_event "
            "WHERE run_id=? AND fix_branch_id=? AND attempt_no=? "
            "AND state IN ('started','heartbeat') ORDER BY id DESC LIMIT 1",
            (run["id"], claim["fix_branch_id"], claim["attempt_no"]),
        ).fetchone()
        finished = conn.execute(
            "SELECT 1 FROM campaign_automation_repair_event "
            "WHERE run_id=? AND fix_branch_id=? AND attempt_no=? "
            "AND state IN ('authored','failed','passed','refuted','exhausted')",
            (run["id"], claim["fix_branch_id"], claim["attempt_no"]),
        ).fetchone()
        if (
            latest is None
            or latest["worker_lease_id"] != claim["worker_lease_id"]
            or finished is not None
        ):
            conn.commit()
            return False
        expires = _utc_timestamp(REPAIR_LEASE_SECONDS)
        _repair_event(
            conn,
            run,
            claim,
            state="heartbeat",
            detail={"started_event_id": claim["started_event_id"]},
            worker_lease_id=claim["worker_lease_id"],
            lease_expires_at=expires,
        )
        conn.commit()
    return True


def _expire_repair_lease(run: dict, claim: dict, exc: BaseException) -> str:
    """Record an owned infrastructure failure: retry, exhausted, or superseded."""
    from bin.branch_author import CommandExecutionError

    classification = "command-error" if isinstance(exc, CommandExecutionError) else "infrastructure-error"
    with dbutil.connect(immediate=True) as conn:
        _assert_run_lease(conn, int(run["id"]))
        latest = conn.execute(
            "SELECT * FROM campaign_automation_repair_event "
            "WHERE run_id=? AND fix_branch_id=? AND attempt_no=? "
            "AND state IN ('started','heartbeat') ORDER BY id DESC LIMIT 1",
            (run["id"], claim["fix_branch_id"], claim["attempt_no"]),
        ).fetchone()
        finished = conn.execute(
            "SELECT 1 FROM campaign_automation_repair_event "
            "WHERE run_id=? AND fix_branch_id=? AND attempt_no=? "
            "AND state IN ('authored','failed','passed','refuted','exhausted')",
            (run["id"], claim["fix_branch_id"], claim["attempt_no"]),
        ).fetchone()
        if (
            latest is None
            or latest["worker_lease_id"] != claim["worker_lease_id"]
            or finished is not None
        ):
            conn.commit()
            return "superseded"
        reset_boundary = _repair_reset_boundary(conn, int(run["id"]), int(claim["fix_branch_id"]))
        failures = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM campaign_automation_repair_event "
                "WHERE run_id=? AND fix_branch_id=? AND attempt_no=? "
                "AND state='started' AND id>?",
                (
                    run["id"], claim["fix_branch_id"], claim["attempt_no"],
                    reset_boundary,
                ),
            ).fetchone()["n"]
        )
        retrying = failures < MAX_REPAIR_INFRA_FAILURES
        try:
            backoff = int(
                os.environ.get(
                    "CAMPAIGN_REPAIR_INFRA_BACKOFF_SECONDS",
                    str(REPAIR_INFRA_BACKOFF_SECONDS),
                )
            )
        except ValueError as error:
            raise ValueError(
                "CAMPAIGN_REPAIR_INFRA_BACKOFF_SECONDS must be an integer"
            ) from error
        if not 0 <= backoff <= 300:
            raise ValueError(
                "CAMPAIGN_REPAIR_INFRA_BACKOFF_SECONDS must be between 0 and 300"
            )
        _repair_event(
            conn,
            run,
            claim,
            state="heartbeat",
            detail={
                "classification": classification,
                "error": f"{type(exc).__name__}: {exc}",
                "failure_no": failures,
                "max_failures": MAX_REPAIR_INFRA_FAILURES,
                "retrying": retrying,
                **({'draft_feedback': exc.draft_feedback} if getattr(exc, 'draft_feedback', None) else {}),
            },
            worker_lease_id=claim["worker_lease_id"],
            lease_expires_at=_utc_timestamp(backoff if retrying else 0),
        )
        conn.commit()
    return "retry" if retrying else "exhausted"


@contextmanager
def _repair_heartbeats(run: dict, claim: dict):
    """Keep a VM repair visibly worker-active while its blocking call runs."""
    stop = threading.Event()
    failures: list[BaseException] = []
    seconds = int(
        os.environ.get(
            "CAMPAIGN_REPAIR_HEARTBEAT_SECONDS", str(REPAIR_HEARTBEAT_SECONDS)
        )
    )
    if not 1 <= seconds < REPAIR_LEASE_SECONDS:
        raise ValueError(
            "CAMPAIGN_REPAIR_HEARTBEAT_SECONDS must be positive and lower "
            "than the repair lease"
        )

    def beat() -> None:
        while not stop.wait(seconds):
            try:
                if not _heartbeat_repair(run, claim):
                    return
            except BaseException as exc:  # noqa: BLE001  # propagate after backend call
                failures.append(exc)
                return

    thread = threading.Thread(
        target=beat,
        name=f"campaign-repair-heartbeat-{run['id']}-{claim['attempt_no']}",
        daemon=True,
    )
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=max(1, seconds + 1))
    if failures:
        raise RuntimeError(f"repair heartbeat failed: {failures[0]}") from failures[0]


def _record_repair_authored(run: dict, claim: dict, result: dict) -> None:
    if int(result["fix_branch_id"]) != int(claim["fix_branch_id"]):
        raise RuntimeError("repair backend returned a different fix_branch_id")
    if int(result["source_validation_id"]) != int(claim["source_validation_id"]):
        raise RuntimeError("repair backend returned a different source validation")
    if str(result["source_log_digest"]) != str(claim["source_log_digest"]):
        raise RuntimeError("repair backend returned a different source log digest")
    if str(result["old_head_sha"]) != str(claim["source_sha"]):
        raise RuntimeError("repair backend did not repair the failed exact head")
    new_sha = str(result["head_sha"])
    if not new_sha or new_sha == claim["source_sha"]:
        raise RuntimeError("repair backend did not produce a new head")
    with dbutil.connect(immediate=True) as conn:
        _assert_run_lease(conn, int(run["id"]))
        branch = conn.execute(
            "SELECT * FROM fix_branch WHERE id=?", (claim["fix_branch_id"],)
        ).fetchone()
        authoring = conn.execute(
            "SELECT * FROM branch_authoring WHERE id=? AND fix_branch_id=?",
            (result.get("authoring_id"), claim["fix_branch_id"]),
        ).fetchone()
        if branch is None or str(branch["head_sha"]) != new_sha:
            raise RuntimeError("repair result is not the registered branch head")
        if authoring is None:
            raise RuntimeError("repair result has no matching authoring provenance")
        try:
            provenance = json.loads(authoring["provenance"] or "{}")
        except json.JSONDecodeError as exc:
            raise RuntimeError("repair authoring provenance is invalid JSON") from exc
        repair = provenance.get("repair") if isinstance(provenance, dict) else None
        if (
            authoring["head_sha"] != new_sha
            or authoring["patch_digest"] != result.get("patch_digest")
            or authoring["base_sha"] != result.get("base_sha")
            or authoring["backend"] != result.get("backend")
            or provenance.get("workorder_files") != result.get("workorder_files")
            or not isinstance(repair, dict)
            or int(repair.get("source_validation_id", 0))
            != int(claim["source_validation_id"])
            or repair.get("source_log_digest") != claim["source_log_digest"]
            or repair.get("old_head_sha") != claim["source_sha"]
        ):
            raise RuntimeError(
                "repair result disagrees with immutable authoring provenance"
            )
        existing = conn.execute(
            "SELECT id FROM campaign_automation_repair_event "
            "WHERE run_id=? AND fix_branch_id=? AND attempt_no=? AND state='authored'",
            (run["id"], claim["fix_branch_id"], claim["attempt_no"]),
        ).fetchone()
        if existing is None:
            _repair_event(
                conn,
                run,
                claim,
                state="authored",
                result_sha=new_sha,
                detail={
                    "claim_lease_id": claim["worker_lease_id"],
                    "authoring_id": result.get("authoring_id"),
                    "patch_digest": result.get("patch_digest"),
                    "recovered": bool(result.get("recovered")),
                    "source_log_digest": claim["source_log_digest"],
                },
            )
        conn.commit()


def _record_repair_refuted(run: dict, claim: dict, reason: str) -> None:
    with dbutil.connect(immediate=True) as conn:
        _assert_run_lease(conn, int(run["id"]))
        existing = conn.execute(
            "SELECT id FROM campaign_automation_repair_event "
            "WHERE run_id=? AND fix_branch_id=? AND attempt_no=? "
            "AND state IN ('passed','refuted','exhausted')",
            (run["id"], claim["fix_branch_id"], claim["attempt_no"]),
        ).fetchone()
        if existing is not None:
            conn.commit()
            return
        dispatch_row = conn.execute(
            "SELECT w.workorder_ref,w.work_type,w.branch_name,f.repo_path "
            "FROM campaign_automation_dispatch binding "
            "JOIN work_dispatch w ON w.id=binding.dispatch_id "
            "JOIN fix_branch f ON f.id=w.fix_branch_id "
            "WHERE binding.run_id=? AND w.fix_branch_id=? "
            "ORDER BY binding.id DESC LIMIT 1",
            (run["id"], claim["fix_branch_id"]),
        ).fetchone()
        if dispatch_row is None or not dispatch_row["workorder_ref"]:
            raise RuntimeError("refuted repair has no exact selected work-order provenance")
        refusal_detail = (
            f"campaign repair refuted work-order contract; run {run['id']}; "
            f"attempt {claim['attempt_no']}; validation {claim['source_validation_id']}; "
            f"head {claim['source_sha']}; log sha256 {claim['source_log_digest']}; "
            f"trace {run['trace_id']}; reason: {reason}"
        )
        prior = conn.execute(
            "SELECT id FROM work_type_refusal WHERE workorder_ref=? AND work_type=? "
            "AND repo_path=? AND branch_name=? AND detail=? ORDER BY id LIMIT 1",
            (
                dispatch_row["workorder_ref"], dispatch_row["work_type"],
                dispatch_row["repo_path"], dispatch_row["branch_name"], refusal_detail,
            ),
        ).fetchone()
        if prior is None:
            prior = conn.execute(
                "INSERT INTO work_type_refusal(workorder_ref,work_type,repo_path,"
                "branch_name,disposition,detail) VALUES (?,?,?,?,'route-to-human',?) "
                "RETURNING id",
                (
                    dispatch_row["workorder_ref"], dispatch_row["work_type"],
                    dispatch_row["repo_path"], dispatch_row["branch_name"], refusal_detail,
                ),
            ).fetchone()
        refusal_id = int(prior["id"])
        _repair_event(
            conn, run, claim, state="refuted", result_sha=claim["source_sha"],
            detail={
                "claim_lease_id": claim["worker_lease_id"],
                "disposition": "human-decision",
                "refusal_id": refusal_id,
                "reason": reason,
                "source_log_digest": claim["source_log_digest"],
            },
        )
        conn.commit()


def _finish_authored_repair(
    run: dict, fix_branch_id: int, validation_result: dict
) -> str | None:
    """Close the authored attempt matching this newly validated exact head."""
    with dbutil.connect(immediate=True) as conn:
        _assert_run_lease(conn, int(run["id"]))
        authored = conn.execute(
            "SELECT a.* FROM campaign_automation_repair_event a "
            "WHERE a.run_id=? AND a.fix_branch_id=? AND a.state='authored' "
            "AND a.result_sha=? AND NOT EXISTS ("
            " SELECT 1 FROM campaign_automation_repair_event done"
            " WHERE done.run_id=a.run_id AND done.fix_branch_id=a.fix_branch_id"
            " AND done.attempt_no=a.attempt_no"
            " AND done.state IN ('passed','failed','refuted','exhausted')"
            ") ORDER BY a.id DESC LIMIT 1",
            (run["id"], fix_branch_id, validation_result["tested_sha"]),
        ).fetchone()
        if authored is None:
            conn.commit()
            return None
        validation = _validation_row(
            conn, fix_branch_id, int(validation_result["validation_id"])
        )
        if str(validation["tested_sha"]) != str(authored["result_sha"]):
            raise RuntimeError("repair result validation does not match authored head")
        validation_result = _aggregate_validation_result(
            fix_branch_id, validation_result, conn=conn
        )
        validation = _validation_row(conn, fix_branch_id, validation_result["validation_id"])
        passed = bool(validation["passed"])
        state = "passed" if passed else "failed"
        _repair_event(
            conn,
            run,
            authored,
            state=state,
            result_validation_id=int(validation["id"]),
            result_sha=str(validation["tested_sha"]),
            detail=_repair_detail(validation_result),
        )
        if not passed:
            if int(authored["attempt_no"]) >= MAX_REPAIR_ATTEMPTS:
                _repair_event(
                    conn,
                    run,
                    authored,
                    state="exhausted",
                    result_validation_id=int(validation["id"]),
                    result_sha=str(validation["tested_sha"]),
                    detail={
                        "disposition": "human-decision",
                        "reason": "maximum automatic repair attempts exhausted",
                        **_repair_detail(validation_result),
                    },
                )
                state = "exhausted"
            else:
                next_source = _repair_source(
                    validation, attempt_no=int(authored["attempt_no"]) + 1
                )
                _repair_event(
                    conn,
                    run,
                    next_source,
                    state="queued",
                    detail={
                        "previous_attempt": int(authored["attempt_no"]),
                        **_repair_detail(validation_result),
                    },
                )
        conn.commit()
    return state

def _repair_worker_active(events: list[dict]) -> bool:
    now = _utc_timestamp()
    latest_lease: dict[tuple[int, int], dict] = {}
    finished: set[tuple[int, int]] = set()
    for event in events:
        key = (int(event["fix_branch_id"]), int(event["attempt_no"]))
        if event["state"] in ("started", "heartbeat"):
            latest_lease[key] = event
        elif event["state"] in ("authored", "failed", "passed", "refuted", "exhausted"):
            finished.add(key)
    return any(
        key not in finished
        and event.get("detail", {}).get("classification") not in ("infrastructure-error", "command-error")
        and str(event.get("lease_expires_at") or "") > now
        for key, event in latest_lease.items()
    )


def _repair_backoff_active(events: list[dict]) -> bool:
    now = _utc_timestamp()
    latest: dict[tuple[int, int], dict] = {}
    for event in events:
        key = (int(event["fix_branch_id"]), int(event["attempt_no"]))
        if event["state"] in ("started", "heartbeat"):
            latest[key] = event
    return any(
        event.get("detail", {}).get("classification") in ("infrastructure-error", "command-error")
        and bool(event.get("detail", {}).get("retrying"))
        and str(event.get("lease_expires_at") or "") > now
        for event in latest.values()
    )

def enqueue(
    campaign: str,
    domain: str | None = None,
    *,
    max_improvements: int = MAX_IMPROVEMENTS,
    actor: str | None = None,
    identity_source: str | None = None,
    source: str = "campaign-automation-cli",
) -> dict:
    """Provision the campaign review domain and enqueue one authorized run."""
    from bin import campaigns

    if not 1 <= max_improvements <= MAX_IMPROVEMENTS:
        raise ValueError(f"max_improvements must be between 1 and {MAX_IMPROVEMENTS}")
    principal = campaigns._authoritative_actor(actor, action="campaign automation")
    identity_source = _identity_source(identity_source)
    linked = campaigns.ensure_campaign_domain(
        campaign,
        actor=principal,
        identity_source=identity_source,
        source=f"{source}:domain",
    )
    linked_domain = str(linked["domain"])
    if domain is not None and domain != linked_domain:
        raise ValueError(
            f"domain {domain!r} is not the explicit review domain for "
            f"campaign {campaign!r}; expected {linked_domain!r}"
        )
    domain = linked_domain
    init()
    trace_id = uuid.uuid4().hex
    with dbutil.connect(immediate=True) as conn:
        camp = conn.execute(
            "SELECT id,status FROM campaign WHERE name=?", (campaign,)
        ).fetchone()
        if camp is None:
            raise LookupError(f"no campaign named {campaign!r}")
        if camp["status"] != "active":
            raise ValueError(f"campaign {campaign!r} is not active")
        _require_role(conn, camp["id"], principal, ("owner", "editor"),
                      "campaign automation requires an owner or editor")
        dom = conn.execute(
            "SELECT id,name FROM domain WHERE name=? AND status='active'", (domain,)
        ).fetchone()
        if dom is None:
            raise LookupError(f"no active domain named {domain!r}")
        explicit = conn.execute(
            "SELECT 1 FROM campaign_domain_link WHERE campaign_id=? AND domain_id=?",
            (camp["id"], dom["id"]),
        ).fetchone()
        if explicit is None:
            raise ValueError(
                f"domain {domain!r} is not explicitly linked to campaign {campaign!r}"
            )
        try:
            cur = conn.execute(
                "INSERT INTO campaign_automation_run"
                "(campaign_id,domain_id,max_improvements,requested_by,identity_source,trace_id) "
                "VALUES (?,?,?,?,?,?)",
                (camp["id"], dom["id"], max_improvements, principal, identity_source,
                 trace_id),
            )
        except sqlite3.IntegrityError as exc:
            active = conn.execute(
                "SELECT id,status FROM campaign_automation_run "
                "WHERE campaign_id=? AND status NOT IN ('complete','cancelled','ready_for_approval')",
                (camp["id"],),
            ).fetchone()
            if active:
                raise ValueError(
                    f"campaign already has active automation run {active['id']} "
                    f"in {active['status']}"
                ) from exc
            raise
        run = _run_row(conn, int(cur.lastrowid))
        _event(
            conn, run, status="queued", actor=principal, identity_source=identity_source,
            source=source, detail={"domain": domain, "max_improvements": max_improvements},
        )
        conn.commit()
    return get_run(int(run["id"]))

def get_run(run_id: int) -> dict:
    init()
    with dbutil.connect() as conn:
        row = conn.execute(
            "SELECT r.*, c.name AS campaign_name, d.name AS domain_name "
            "FROM campaign_automation_run r "
            "JOIN campaign c ON c.id=r.campaign_id "
            "JOIN domain d ON d.id=r.domain_id WHERE r.id=?",
            (run_id,),
        ).fetchone()
        if row is None:
            raise LookupError(f"no campaign automation run {run_id}")
        result = dict(row)
        result["events"] = [
            {**event, "detail": json.loads(event["detail_json"])}
            for event in conn.execute(
                "SELECT * FROM campaign_automation_event WHERE run_id=? ORDER BY id",
                (run_id,),
            ).fetchall()
        ]
        result["repair_events"] = [
            {**event, "detail": json.loads(event["detail_json"])}
            for event in conn.execute(
                "SELECT * FROM campaign_automation_repair_event "
                "WHERE run_id=? ORDER BY id",
                (run_id,),
            ).fetchall()
        ]
        result["repair_worker_active"] = _repair_worker_active(
            result["repair_events"]
        )
        result["repair_backoff_active"] = _repair_backoff_active(
            result["repair_events"]
        )
        result["repair_dispositions"] = sum(
            event["state"] in ("refuted", "exhausted")
            for event in result["repair_events"]
        )
        return result

def latest_for_campaign(campaign: str) -> dict | None:
    init()
    with dbutil.connect() as conn:
        row = conn.execute(
            "SELECT r.id FROM campaign_automation_run r "
            "JOIN campaign c ON c.id=r.campaign_id WHERE c.name=? "
            "ORDER BY r.id DESC LIMIT 1",
            (campaign,),
        ).fetchone()
    return get_run(int(row["id"])) if row else None

def _set_status(
    run_id: int,
    status: str,
    *,
    detail: dict | None = None,
    error: str = "",
    event_actor: str = WORKER_ACTOR,
    event_identity_source: str = WORKER_IDENTITY_SOURCE,
    event_source: str | None = None,
) -> dict:
    if status not in STATUSES:
        raise ValueError(f"unknown campaign automation status {status!r}")
    with dbutil.connect(immediate=True) as conn:
        _assert_run_lease(conn, run_id)
        run = _run_row(conn, run_id)
        if run["status"] in TERMINAL_STATUSES and run["status"] != status:
            raise ValueError(
                f"terminal automation run {run_id} cannot leave {run['status']}"
            )
        if run["status"] == status and run["last_error"] == error:
            conn.commit()
            return get_run(run_id)
        conn.execute(
            "UPDATE campaign_automation_run SET status=?,last_error=?,"
            "updated_at=datetime('now') WHERE id=?",
            (status, error, run_id),
        )
        _event(
            conn, run, status=status, actor=event_actor,
            identity_source=event_identity_source,
            source=event_source or f"worker:campaign-automation:{run_id}",
            detail=detail or ({"error": error} if error else {}),
        )
        conn.commit()
    return get_run(run_id)


def _domain_counts(domain_id: int) -> dict:
    with dbutil.connect() as conn:
        row = conn.execute(
            "SELECT COUNT(DISTINCT p.match_id) AS matches, "
            "SUM(CASE WHEN p.status='pending' AND c.rater_type='human' THEN 1 ELSE 0 END) AS human, "
            "SUM(CASE WHEN p.status='pending' AND c.rater_type='llm' THEN 1 ELSE 0 END) AS llm, "
            "SUM(CASE WHEN p.status='error' THEN 1 ELSE 0 END) AS errors "
            "FROM pending_judgement p JOIN job_configuration c ON c.id=p.config_id "
            "WHERE p.domain_id=?",
            (domain_id,),
        ).fetchone()
    return {key: int(row[key] or 0) for key in ("matches", "human", "llm", "errors")}

def _run_process(argv: list[str], *, timeout: int) -> dict:
    proc = subprocess.run(
        argv,
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    output = proc.stdout + (("\n" + proc.stderr) if proc.stderr else "")
    if proc.returncode != 0:
        raise RuntimeError(
            f"{' '.join(argv[:3])} exited {proc.returncode}: "
            + "\n".join(output.splitlines()[-20:])
        )
    return {"exit_code": proc.returncode, "output_tail": output.splitlines()[-20:]}

def _generate(run: dict) -> dict:
    from bin import domains
    rounds = 0
    with dbutil.connect() as conn:
        row = conn.execute(
            "SELECT spec_json FROM campaign WHERE id=?", (run["campaign_id"],)
        ).fetchone()
        finding_count = int(conn.execute(
            "SELECT COUNT(*) FROM finding WHERE campaign_id=?", (run["campaign_id"],)
        ).fetchone()[0])
    if row and row["spec_json"]:
        try:
            rounds = int(json.loads(row["spec_json"])["rounds"]["max"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            rounds = 0
    argv = [
        sys.executable,
        str(_REPO_ROOT / "bin" / "generate_cards.py"),
        "--domain",
        run["domain_name"],
        "--artifact",
        "work-order",
        "--limit",
        # Execution batches are bounded; source coverage must not be.
        str(max(finding_count, min(30, run["max_improvements"] * 3))),
    ]
    if rounds:
        argv.extend(["--rounds", str(rounds)])
    if domains.get_domain(run['domain_name']).corpus_source.get('kind') in ('inline', 'sqlite'):
        argv.append('--missing-only')
    return _run_process(argv, timeout=1800)

def _collect_signals(run: dict) -> dict:
    """Idempotently populate campaign findings before card generation."""
    from bin import campaign_intake, campaigns

    with dbutil.connect() as conn:
        count = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM finding WHERE campaign_id=?",
                (run["campaign_id"],),
            ).fetchone()["n"]
        )
    if count:
        return {"mode": "existing_findings", "finding_count": count}
    if campaigns.get_sweep_spec(run["campaign_name"]) is None:
        raise ValueError(
            "campaign has no findings or sweep spec; add a spec or ingest evidence "
            "before running automation"
        )
    result = campaign_intake.ingest_from_spec(run["campaign_name"])
    return {
        "mode": "sweep_spec",
        "created": len(result["created"]),
        "deduped": len(result["deduped"]),
        "skipped_existing": len(result["skipped_existing"]),
        "truncated": bool(result["truncated"]),
    }

def _drain_domain_llm(domain_id: int) -> dict:
    from bin import judgement

    with dbutil.connect() as conn:
        ids = [
            int(row["id"])
            for row in conn.execute(
                "SELECT p.id FROM pending_judgement p "
                "JOIN job_configuration c ON c.id=p.config_id "
                "WHERE p.domain_id=? AND p.status='pending' AND c.rater_type='llm' "
                "ORDER BY p.id LIMIT 100",
                (domain_id,),
            ).fetchall()
        ]
    completed = 0
    for pending_id in ids:
        if judgement.run_llm_judge_for_pending(pending_id):
            completed += 1
    return {"requested": len(ids), "completed": completed}

def _relay_preflight(
    *, wait_seconds: float | None = None, retry_seconds: float | None = None
) -> dict:
    """Prove the host relay and upstream within one bounded warm-up window."""
    import httpx

    url = os.environ.get(
        "CAMPAIGN_LLM_RELAY_HEALTH_URL", "http://127.0.0.1:18444/v1/models"
    ).strip()
    if not url:
        raise ValueError("CAMPAIGN_LLM_RELAY_HEALTH_URL is required")
    if wait_seconds is None:
        wait_seconds = float(os.environ.get("CAMPAIGN_LLM_PREFLIGHT_WAIT_SECONDS", "300"))
    if retry_seconds is None:
        retry_seconds = float(os.environ.get("CAMPAIGN_LLM_PREFLIGHT_RETRY_SECONDS", "5"))
    if not 0 <= wait_seconds <= 900:
        raise ValueError("CAMPAIGN_LLM_PREFLIGHT_WAIT_SECONDS must be between 0 and 900")
    if not 0 <= retry_seconds <= 60:
        raise ValueError("CAMPAIGN_LLM_PREFLIGHT_RETRY_SECONDS must be between 0 and 60")

    deadline = time.monotonic() + wait_seconds
    attempts = 0
    last_error = None
    while True:
        attempts += 1
        remaining = max(0.0, deadline - time.monotonic())
        try:
            with httpx.Client(
                trust_env=False, timeout=max(0.1, min(15.0, remaining or 0.1))
            ) as client:
                response = client.get(url, headers={"Accept": "application/json"})
                response.raise_for_status()
            return {"url": url, "status_code": response.status_code, "attempts": attempts}
        except httpx.HTTPError as exc:
            last_error = exc
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(retry_seconds, remaining))

    raise RuntimeError(
        "campaign LLM relay preflight failed before dispatch after "
        f"{attempts} attempt(s) in {wait_seconds:g}s: "
        f"{type(last_error).__name__}: {last_error}"
    ) from None

def _validation_settings_from_environment() -> dict:
    from bin import deterministic_checks

    repo_path = os.environ.get("CAMPAIGN_WORKER_REPO", "").strip()
    if not repo_path:
        raise ValueError("CAMPAIGN_WORKER_REPO is required for dispatch")
    commands = json.loads(os.environ.get("CAMPAIGN_VALIDATION_COMMANDS", "[]"))
    if not isinstance(commands, list) or not commands:
        raise ValueError("CAMPAIGN_VALIDATION_COMMANDS must be a non-empty JSON list")
    commands = [str(command).strip() for command in commands]
    if any(not command for command in commands):
        raise ValueError("CAMPAIGN_VALIDATION_COMMANDS entries must be non-empty")
    environment_raw = os.environ.get(
        "CAMPAIGN_VALIDATION_ENVIRONMENT", ""
    ).strip()
    if not environment_raw:
        raise ValueError("CAMPAIGN_VALIDATION_ENVIRONMENT is required for dispatch")
    try:
        validation_environment = json.loads(environment_raw)
    except json.JSONDecodeError as exc:
        raise ValueError(
            "CAMPAIGN_VALIDATION_ENVIRONMENT must be valid JSON"
        ) from exc
    environment_digest, environment_json, validation_environment = (
        deterministic_checks.environment_fingerprint(commands, validation_environment)
    )
    return {
        "repo_path": repo_path,
        "commands": commands,
        "environment": validation_environment,
        "environment_digest": environment_digest,
        "environment_json": environment_json,
    }


def _decode_validation_contract(row: sqlite3.Row | dict) -> dict:
    from bin import deterministic_checks

    try:
        commands = json.loads(row["commands_json"])
        payload = json.loads(row["environment_json"])
        environment = payload["environment"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise RuntimeError("persisted validation contract is malformed") from exc
    if (
        not isinstance(commands, list)
        or not 1 <= len(commands) <= 16
        or any(
            not isinstance(command, str)
            or not command.strip()
            or command != command.strip()
            for command in commands
        )
        or row["commands_json"] != _canonical(commands)
    ):
        raise RuntimeError("persisted validation contract commands are not canonical")
    if payload.get("commands") != commands:
        raise RuntimeError("persisted validation contract command copies disagree")
    digest, encoded, normalized = deterministic_checks.environment_fingerprint(
        commands, environment
    )
    if digest != row["environment_digest"] or encoded != row["environment_json"]:
        raise RuntimeError("persisted validation contract digest disagrees with JSON")
    return {
        "repo_path": str(row["repo_path"]),
        "commands": commands,
        "environment": normalized,
        "environment_digest": digest,
        "environment_json": encoded,
    }



def _latest_validation_contract_row(
    conn: sqlite3.Connection, run_id: int
) -> sqlite3.Row | None:
    revision = conn.execute(
        "SELECT repo_path,commands_json,environment_digest,environment_json "
        "FROM campaign_automation_validation_contract_revision "
        "WHERE run_id=? ORDER BY revision_no DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    if revision is not None:
        return revision
    return conn.execute(
        "SELECT repo_path,commands_json,environment_digest,environment_json "
        "FROM campaign_automation_validation_contract WHERE run_id=?",
        (run_id,),
    ).fetchone()


def _append_runtime_contract_revision(
    conn: sqlite3.Connection,
    run: dict,
    *,
    actor: str,
    identity_source: str,
    source: str,
    candidate: dict | None = None,
) -> dict | None:
    """Supersede a drifted runtime only with the request's immutable target."""
    if not _runtime_contract_drift(run):
        return None
    prior_row = _latest_validation_contract_row(conn, int(run["id"]))
    if prior_row is None:
        raise RuntimeError("runtime drift retry has no validation contract to revise")
    prior = _decode_validation_contract(prior_row)
    if candidate is None:
        raise RuntimeError("runtime drift retry has no bound target contract")
    if candidate["environment_digest"] == prior["environment_digest"]:
        raise RuntimeError(
            "runtime drift retry still resolves to the blocked validation contract"
        )
    reused = conn.execute(
        "SELECT 1 FROM campaign_automation_validation_contract "
        "WHERE run_id=? AND environment_digest=? "
        "UNION ALL SELECT 1 FROM "
        "campaign_automation_validation_contract_revision "
        "WHERE run_id=? AND environment_digest=? LIMIT 1",
        (run["id"], candidate["environment_digest"],
         run["id"], candidate["environment_digest"]),
    ).fetchone()
    if reused is not None:
        raise RuntimeError(
            "runtime drift retry cannot roll back to a prior validation contract"
        )
    revision_no = int(
        conn.execute(
            "SELECT COALESCE(MAX(revision_no),1)+1 AS revision_no "
            "FROM campaign_automation_validation_contract_revision WHERE run_id=?",
            (run["id"],),
        ).fetchone()["revision_no"]
    )
    conn.execute(
        "INSERT INTO campaign_automation_validation_contract_revision"
        "(run_id,revision_no,repo_path,commands_json,environment_digest,"
        "environment_json,prior_environment_digest,reason,actor,identity_source,"
        "source,trace_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            run["id"], revision_no, candidate["repo_path"],
            _canonical(candidate["commands"]), candidate["environment_digest"],
            candidate["environment_json"], prior["environment_digest"],
            "runtime-source-drift", actor, identity_source, source, run["trace_id"],
        ),
    )
    detail = {
        "event": "validation_contract_revised",
        "revision_no": revision_no,
        "reason": "runtime-source-drift",
        "prior_environment_digest": prior["environment_digest"],
        "environment_digest": candidate["environment_digest"],
        "prior_runtime_source": prior["environment"].get("runtime_source"),
        "runtime_source": candidate["environment"].get("runtime_source"),
    }
    _event(
        conn,
        run,
        status="blocked",
        actor=actor,
        identity_source=identity_source,
        source=source,
        detail=detail,
    )
    return detail

def _validation_settings(run: dict) -> dict:
    """Bind once, then load the latest explicitly-authorized revision."""
    with dbutil.connect() as conn:
        persisted = _latest_validation_contract_row(conn, int(run["id"]))
    if persisted is not None:
        return _decode_validation_contract(persisted)

    candidate = None
    if _project_flow_run(run):
        with dbutil.connect() as conn:
            sources = [json.loads(row["content_json"]) for row in conn.execute(
                "SELECT content_json FROM campaign_source_snapshot WHERE campaign_id=?",
                (run["campaign_id"],))]
        repositories = [item.get("locator", "") for item in sources if item.get("kind") == "repository"]
        from bin import unity_validation
        candidate = unity_validation.route(repositories)
        if candidate is None:
            candidate = _validation_settings_from_environment()
        configured = {candidate["repo_path"], candidate["environment"].get("source_repo", "")}
        configured.update(json.loads(os.environ.get("CAMPAIGN_SOURCE_URLS", "[]")))
        if candidate["environment"].get("kind") == "unity-native-v1":
            configured.update(repositories)
        normalize = lambda value: value.rstrip("/").removesuffix(".git")
        configured = {normalize(value) for value in configured if value}
        if not any(repo and normalize(repo) in configured for repo in repositories):
            raise ValueError("No worker is connected to this project's repository. Connect its execution environment before authoring code.")
    if candidate is None:
        candidate = _validation_settings_from_environment()
    with dbutil.connect(immediate=True) as conn:
        persisted = _latest_validation_contract_row(conn, int(run["id"]))
        if persisted is None:
            conn.execute(
                "INSERT INTO campaign_automation_validation_contract"
                "(run_id,repo_path,commands_json,environment_digest,environment_json) "
                "VALUES (?,?,?,?,?)",
                (
                    run["id"],
                    candidate["repo_path"],
                    _canonical(candidate["commands"]),
                    candidate["environment_digest"],
                    candidate["environment_json"],
                ),
            )
            persisted = _latest_validation_contract_row(conn, int(run["id"]))
        conn.commit()
    return _decode_validation_contract(persisted)


def _backend_config(branch_author, settings=None) -> dict:
    # Scheduler fixes can ship while an in-flight author's immutable command
    # remains bound to its original runtime and provenance.
    author_runtime = os.environ.get("CAMPAIGN_AUTHOR_RUNTIME", "").strip()
    root = Path(author_runtime).resolve() if author_runtime else _REPO_ROOT
    if author_runtime and (
        root.parent != Path("/nix/store")
        or not (root / "bin" / "campaign_vm_agent.py").is_file()
    ):
        raise ValueError("CAMPAIGN_AUTHOR_RUNTIME must be an existing immutable Nix runtime")
    program = str(root / "bin" / "campaign_vm_agent.py")
    if settings and settings['environment'].get('kind') == 'unity-native-v1':
        import shutil
        allowed = {'DATA_TOURNAMENTS_HOME', 'DATA_TOURNAMENTS_REPO', 'CAMPAIGN_HERMES_BIN',
                   'CAMPAIGN_GUEST_PROXY', 'CAMPAIGN_GUEST_LLM_BASE_URL', 'CAMPAIGN_GUEST_NPM_REGISTRY',
                   'CAMPAIGN_HERMES_SANDBOX_CONFIG', 'CAMPAIGN_GUEST_MODEL', 'CAMPAIGN_VM_TIMEOUT_SECONDS',
                   'CAMPAIGN_HERMES_MAX_TURNS', 'CAMPAIGN_HERMES_RUN_BUDGET_SECONDS', 'CAMPAIGN_CHECK_TIMEOUT_SECONDS',
                   'FORGE_PRIVATE_OWNER', 'RIG_CLIENT_HOSTS'}
        keys = [key for key in os.environ if key in allowed]
        values = [key+'='+os.environ[key] for key in sorted(keys) if key != 'CAMPAIGN_PREPARE_PROGRAM']
        values.append('CAMPAIGN_PREPARE_PROGRAM=')
        return {'argv': [shutil.which('env'), *values, sys.executable, program],
                'timeout_s': int(os.environ.get('CAMPAIGN_VM_TIMEOUT_SECONDS','7800'))+60,
                'refusal_exit_code': branch_author.COMMAND_REFUSAL_EXIT_CODE}
    return {
        "argv": [sys.executable, program],
        "timeout_s": int(os.environ.get("CAMPAIGN_VM_TIMEOUT_SECONDS", "7800"))
        + 60,
        "refusal_exit_code": branch_author.COMMAND_REFUSAL_EXIT_CODE,
    }


def _record_field(record: Any, name: str, default=None):
    return (
        record.get(name, default)
        if isinstance(record, dict)
        else getattr(record, name, default)
    )


def _discard_evidence_locked(
    conn: sqlite3.Connection, run: dict, item_id: str, dispatch_key: str, dispatch
) -> dict:
    """Resolve the effective immutable judgement that ejected one selection."""
    snapshot = conn.execute(
        "SELECT payload_json,dispatch_key FROM "
        "campaign_automation_selection_snapshot WHERE run_id=? AND item_id=?",
        (run["id"], item_id),
    ).fetchone()
    if snapshot is None or snapshot["dispatch_key"] != dispatch_key:
        raise RuntimeError("discarded result does not match an immutable selection")
    evidence = conn.execute(
        "SELECT pending.id AS pending_id,pending.match_id,pending.trace_payload,"
        "pending.pair_key,evidence.id AS score_id,evidence.rating_id,"
        "evidence.value AS verdict "
        "FROM pending_judgement pending JOIN job_configuration config "
        "ON config.id=pending.config_id JOIN score evidence "
        "ON evidence.pending_id=pending.id "
        "WHERE pending.domain_id=? AND pending.status='done' "
        "AND json_valid(pending.trace_payload) "
        "AND evidence.rating_id=COALESCE(("
        " SELECT revision.new_rating_id FROM judgement_revision revision "
        " WHERE revision.pending_id=pending.id "
        " ORDER BY revision.id DESC LIMIT 1), pending.rating_id) "
        "AND evidence.template_id=config.template_id "
        "AND evidence.name='judgement.verdict' "
        "AND evidence.pair_key=pending.pair_key "
        "AND NOT EXISTS ("
        " SELECT fullkey,type,atom FROM json_tree(?) EXCEPT "
        " SELECT fullkey,type,atom FROM json_tree(json_extract("
        " pending.trace_payload,CASE evidence.value "
        " WHEN 'discard-a' THEN '$.card_a' ELSE '$.card_b' END))) "
        "AND NOT EXISTS ("
        " SELECT fullkey,type,atom FROM json_tree(json_extract("
        " pending.trace_payload,CASE evidence.value "
        " WHEN 'discard-a' THEN '$.card_a' ELSE '$.card_b' END)) EXCEPT "
        " SELECT fullkey,type,atom FROM json_tree(?)) "
        "AND (SELECT COUNT(*) FROM json_tree(?))=("
        " SELECT COUNT(*) FROM json_tree(json_extract("
        " pending.trace_payload,CASE evidence.value "
        " WHEN 'discard-a' THEN '$.card_a' ELSE '$.card_b' END))) "
        "AND ((evidence.value='discard-a' "
        " AND json_extract(pending.trace_payload,'$.item_a')=?) "
        "OR (evidence.value='discard-b' "
        " AND json_extract(pending.trace_payload,'$.item_b')=?)) "
        "ORDER BY pending.match_id,pending.id,evidence.id LIMIT 1",
        (
            run["domain_id"],
            snapshot["payload_json"],
            snapshot["payload_json"],
            snapshot["payload_json"],
            item_id,
            item_id,
        ),
    ).fetchone()
    if evidence is None:
        raise RuntimeError(
            f"discarded selection {item_id!r} has no effective judge evidence"
        )
    try:
        trace = json.loads(evidence["trace_payload"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError("discard judge evidence has invalid trace payload") from exc
    side = "a" if evidence["verdict"] == "discard-a" else "b"
    if trace.get(f"item_{side}") != item_id:
        raise RuntimeError("discard judge evidence names a different item")
    card = trace.get(f"card_{side}")
    if (
        not isinstance(card, dict)
        or _pool_payload_json(card) != snapshot["payload_json"]
        or dispatch.dispatch_key(snapshot["payload_json"]) != dispatch_key
    ):
        raise RuntimeError("discard judge evidence payload differs from the selection")
    pair_key = str(evidence["pair_key"] or "")
    rating_id = str(evidence["rating_id"] or "")
    round_no = trace.get("round")
    if (
        not re.fullmatch(r"[0-9a-f]{64}", pair_key)
        or not 1 <= len(rating_id.strip()) <= 128
        or not isinstance(round_no, int)
        or round_no < 1
    ):
        raise RuntimeError("discard judge evidence has invalid provenance fields")
    return {
        "pending_id": int(evidence["pending_id"]),
        "score_id": int(evidence["score_id"]),
        "rating_id": rating_id,
        "pair_key": pair_key,
        "verdict": str(evidence["verdict"]),
        "round": round_no,
    }


def _record_discard_resolutions(run: dict, records: list[Any], dispatch) -> int:
    """Append exact terminal facts for report-only judge discards."""
    discarded = [
        record
        for record in records
        if _record_field(record, "outcome")
        == dispatch.OUTCOME_DISCARDED_SINCE_QUEUED
    ]
    if not discarded:
        return 0
    with dbutil.connect(immediate=True) as conn:
        _assert_run_lease(conn, int(run["id"]))
        inserted = 0
        for record in discarded:
            item_id = str(_record_field(record, "item_id", "")).strip()
            if not item_id or _record_field(record, "dispatch_id") is not None:
                raise RuntimeError(
                    "discarded selection must be report-only and name one item"
                )
            snapshot = conn.execute(
                "SELECT dispatch_key FROM campaign_automation_selection_snapshot "
                "WHERE run_id=? AND item_id=?",
                (run["id"], item_id),
            ).fetchone()
            if snapshot is None:
                raise RuntimeError("discarded result is outside the immutable selection")
            prior = conn.execute(
                "SELECT id FROM campaign_automation_selection_resolution "
                "WHERE run_id=? AND item_id=?",
                (run["id"], item_id),
            ).fetchone()
            if prior is not None:
                continue
            evidence = _discard_evidence_locked(
                conn, run, item_id, str(snapshot["dispatch_key"]), dispatch
            )
            detail = str(_record_field(record, "detail", "judge discarded item"))
            detail = detail.strip()[:2048] or "judge discarded item"
            event_detail = {
                "event": "selection_discarded",
                "item_id": item_id,
                "dispatch_key": str(snapshot["dispatch_key"]),
                **evidence,
                "detail": detail,
            }
            event_id = _event(
                conn,
                run,
                status="validating",
                actor=WORKER_ACTOR,
                identity_source=WORKER_IDENTITY_SOURCE,
                source=f"worker:campaign-automation:{run['id']}:discard",
                detail=event_detail,
            )
            conn.execute(
                "INSERT INTO campaign_automation_selection_resolution"
                "(run_id,item_id,dispatch_key,kind,pending_id,score_id,rating_id,"
                "pair_key,verdict,judgement_round,detail,event_id) "
                "VALUES (?,?,?,'discarded-by-judge',?,?,?,?,?,?,?,?)",
                (
                    run["id"], item_id, snapshot["dispatch_key"],
                    evidence["pending_id"], evidence["score_id"],
                    evidence["rating_id"], evidence["pair_key"],
                    evidence["verdict"], evidence["round"], detail, event_id,
                ),
            )
            inserted += 1
        conn.commit()
    return inserted


def _record_dispatch_bindings(run: dict, records: list[Any]) -> None:
    """Append exact dispatch rows, including safe partial progress."""
    resolved: list[tuple[str, int]] = []
    for record in records:
        item_id = str(
            record.get("item_id", "") if isinstance(record, dict)
            else getattr(record, "item_id", "")
        ).strip()
        dispatch_id = (
            record.get("dispatch_id") if isinstance(record, dict)
            else getattr(record, "dispatch_id", None)
        )
        if not item_id or dispatch_id is None:
            raise RuntimeError(
                "campaign dispatch did not return exact claim ownership; refusing recency inference"
            )
        resolved.append((item_id, int(dispatch_id)))

    if len({item_id for item_id, _dispatch_id in resolved}) != len(resolved):
        raise RuntimeError("campaign dispatch returned duplicate selected items")
    with dbutil.connect(immediate=True) as conn:
        _assert_run_lease(conn, int(run["id"]))
        selected = {
            str(row["item_id"])
            for row in conn.execute(
                "SELECT item_id FROM campaign_automation_selection WHERE run_id=?",
                (run["id"],),
            ).fetchall()
        }
        if not {item_id for item_id, _dispatch_id in resolved} <= selected:
            raise RuntimeError(
                "campaign dispatch result is outside the immutable selection"
            )
        for item_id, dispatch_id in resolved:
            prior = conn.execute(
                "SELECT item_id FROM campaign_automation_dispatch "
                "WHERE run_id=? AND dispatch_id=?",
                (run["id"], dispatch_id),
            ).fetchone()
            if prior is not None:
                if prior["item_id"] != item_id:
                    raise RuntimeError(
                        f"dispatch row {dispatch_id} is already bound to a different "
                        f"item in campaign run {run['id']}"
                    )
            else:
                conn.execute(
                    "INSERT INTO campaign_automation_dispatch"
                    "(run_id,item_id,dispatch_id) VALUES (?,?,?)",
                    (run["id"], item_id, dispatch_id),
                )
        conn.commit()


def _backfill_legacy_dispatch_bindings(run: dict, dispatch) -> None:
    """Bind only legacy rows whose recovery source names this exact run.

    Timestamp/rank/item similarity is not provenance: two runs may select the
    same standing. Ambiguous historical rows remain visibly unbound.
    """
    _existing_selection_entries(run, dispatch)
    with dbutil.connect(immediate=True) as conn:
        _assert_run_lease(conn, int(run["id"]))
        missing = conn.execute(
            "SELECT s.* FROM campaign_automation_selection s "
            "WHERE s.run_id=? AND NOT EXISTS ("
            " SELECT 1 FROM campaign_automation_dispatch b"
            " WHERE b.run_id=s.run_id AND b.item_id=s.item_id) "
            "ORDER BY s.standing_rank",
            (run["id"],),
        ).fetchall()
        for selection in missing:
            candidates = conn.execute(
                "SELECT DISTINCT w.id FROM work_dispatch w "
                "JOIN work_dispatch_recovery recovery ON recovery.dispatch_id=w.id "
                "WHERE w.domain_id=? AND w.item_id=? AND w.workorder_ref=? "
                "AND w.standing_rank=? AND w.pool_id=? AND w.created_at>=? "
                "AND recovery.source=? "
                "ORDER BY w.id",
                (
                    run["domain_id"], selection["item_id"], selection["item_id"],
                    selection["standing_rank"], selection["pool_id"],
                    run["created_at"], f"campaign-automation-run:{run['id']}",
                ),
            ).fetchall()
            conn.executemany(
                "INSERT INTO campaign_automation_dispatch"
                "(run_id,item_id,dispatch_id) VALUES (?,?,?)",
                [(run["id"], selection["item_id"], row["id"]) for row in candidates],
            )
        conn.commit()


def _corrected_execution_states(run_id: int) -> dict[str, str]:
    """Latest corrected contract supersedes automatic retries of its origin."""
    with dbutil.connect(readonly=True) as conn:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='campaign_lane_execution'"
        ).fetchone():
            return {}
        states = {
            str(row["origin_item_id"]): row["state"]
            for row in conn.execute(
                "SELECT e.origin_item_id,e.state FROM campaign_lane_execution e "
                "WHERE e.run_id=? AND e.id=(SELECT MAX(latest.id) "
                "FROM campaign_lane_execution latest WHERE latest.run_id=e.run_id "
                "AND latest.origin_item_id=e.origin_item_id)", (run_id,),
            )
        }

        states.update({str(row[0]): 'excluded' for row in conn.execute(
            "SELECT json_extract(a.detail_json,'$.origin_item_id') FROM campaign_loop_activity a "
            "JOIN campaign_automation_run r ON r.campaign_id=a.campaign_id "
            "JOIN campaign_automation_selection selected ON selected.run_id=r.id "
            "AND selected.item_id=json_extract(a.detail_json,'$.origin_item_id') "
            "WHERE r.id=? AND a.event_type='work_order_dropped'", (run_id,))})
        return states


def _superseded_branch_ids(run_id: int) -> list[int]:
    corrected = _corrected_execution_states(run_id)
    if not corrected:
        return []
    marks = ",".join("?" for _ in corrected)
    with dbutil.connect(readonly=True) as conn:
        retired = [int(row[0]) for row in conn.execute(
            "SELECT DISTINCT w.fix_branch_id FROM campaign_automation_dispatch b "
            "JOIN work_dispatch w ON w.id=b.dispatch_id WHERE b.run_id=? "
            f"AND b.item_id IN ({marks}) AND w.fix_branch_id IS NOT NULL",
            (run_id, *corrected),
        )]

        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='campaign_lane_execution'").fetchone():
            retired.extend(int(row[0]) for row in conn.execute(
                "SELECT e.fix_branch_id FROM campaign_lane_execution e WHERE e.run_id=? "
                "AND e.fix_branch_id IS NOT NULL AND (e.state<>'authored' OR "
                "e.id<>(SELECT MAX(n.id) FROM campaign_lane_execution n "
                "WHERE n.run_id=e.run_id AND n.origin_item_id=e.origin_item_id) OR "
                "EXISTS (SELECT 1 FROM campaign_loop_activity a JOIN campaign_automation_run r ON r.campaign_id=a.campaign_id "
                "WHERE r.id=e.run_id AND a.event_type='work_order_dropped' "
                "AND json_extract(a.detail_json,'$.origin_item_id')=e.origin_item_id))", (run_id,)))
        return sorted(set(retired))


def _selected_dispatch_rows(run: dict, dispatch) -> list[dict]:
    _backfill_legacy_dispatch_bindings(run, dispatch)
    corrected = _corrected_execution_states(int(run["id"]))
    with dbutil.connect() as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT w.* FROM campaign_automation_selection s "
                "JOIN campaign_automation_dispatch b ON b.id=("
                " SELECT MAX(newest.id) FROM campaign_automation_dispatch newest"
                " WHERE newest.run_id=s.run_id AND newest.item_id=s.item_id) "
                "JOIN work_dispatch w ON w.id=b.dispatch_id "
                "WHERE s.run_id=? ORDER BY s.standing_rank",
                (run["id"],),
            ).fetchall()
            if str(row["item_id"]) not in corrected
        ]


def _repair_disposition_branches(run: dict) -> set[int]:
    with dbutil.connect() as conn:
        return {
            int(row["fix_branch_id"])
            for row in conn.execute(
                "SELECT DISTINCT fix_branch_id "
                "FROM campaign_automation_repair_event "
                "WHERE run_id=? AND state IN ('refuted','exhausted')",
                (run["id"],),
            ).fetchall()
        }


def _repairs_pending(run: dict) -> bool:
    superseded = _superseded_branch_ids(int(run["id"]))
    marks = ",".join("?" for _ in superseded) or "NULL"
    exclusion = f"AND e.fix_branch_id NOT IN ({marks}) " if superseded else ""
    with dbutil.connect() as conn:
        return conn.execute(
            "SELECT 1 FROM campaign_automation_repair_event e "
            "WHERE e.run_id=? " + exclusion + "AND e.state IN ('queued','started','heartbeat','authored') "
            "AND NOT EXISTS ("
            " SELECT 1 FROM campaign_automation_repair_event done"
            " WHERE done.run_id=e.run_id AND done.fix_branch_id=e.fix_branch_id"
            " AND done.attempt_no=e.attempt_no"
            " AND done.state IN ('passed','failed','refuted','exhausted')"
            ") LIMIT 1",
            (run["id"], *superseded),
        ).fetchone() is not None


def _outcome_projection(
    run: dict,
    dispatch,
    *,
    validations: list[dict] | None = None,
    records: list[Any] | None = None,
    backoff_active: bool = False,
    repair_action: dict | None = None,
    worker_active: bool = False,
    environment_digest: str,
) -> dict:
    from bin import fix_branches

    validations = validations or []
    selected_rows = _selected_dispatch_rows(run, dispatch)
    dispositions = _repair_disposition_branches(run)
    human_items = {
        str(row["workorder_ref"])
        for row in selected_rows
        if row["outcome"] == dispatch.OUTCOME_ROUTED_TO_HUMAN
    }
    with dbutil.connect() as conn:
        discarded_items = {
            str(row["item_id"])
            for row in conn.execute(
                "SELECT item_id FROM campaign_automation_selection_resolution "
                "WHERE run_id=?", (run["id"],)
            ).fetchall()
        }
    corrected = _corrected_execution_states(int(run["id"]))
    corrected_terminal = {
        item for item, state in corrected.items()
        if state in ("authored", "failed", "excluded")
    }
    terminal_items = set(human_items) | discarded_items | corrected_terminal
    authored_rows = [
        row
        for row in selected_rows
        if row["outcome"] == dispatch.OUTCOME_AUTHORED
        and row["fix_branch_id"] is not None
    ]
    for row in authored_rows:
        branch_id = int(row["fix_branch_id"])
        if branch_id in dispositions:
            terminal_items.add(str(row["workorder_ref"]))
            continue
        current = fix_branches.current_validation(branch_id)
        passed = bool(current and current["passed"])
        if passed:
            terminal_items.add(str(row["workorder_ref"]))
    with dbutil.connect() as conn:
        selected_items = {
            str(row["item_id"]) for row in conn.execute(
                "SELECT item_id FROM campaign_automation_selection WHERE run_id=?",
                (run["id"],),
            )
        }
    pending = _repairs_pending(run)
    dispatch_failures = sum(
        row["outcome"] == dispatch.OUTCOME_FAILED for row in selected_rows
    )
    return {
        "dispatched": len(selected_rows),
        "authored": len(authored_rows),
        # A failed dispatch is durable retry state, not a terminal run failure.
        "failed": 0,
        "dispatch_failures": dispatch_failures,
        "human_queue": len(human_items) + len(dispositions),
        "discarded": len(discarded_items),
        "corrected_for_review": len(corrected_terminal),
        "validations": validations,
        "validation_environment_digest": environment_digest,
        "repair_pending": pending,
        "repair_worker_active": worker_active,
        "repair_action": repair_action,
        "repair_backoff_active": backoff_active,
        "repair_dispositions": len(dispositions),
        "ready": (
            bool(selected_items) and selected_items.issubset(terminal_items)
            and not pending and not worker_active and not backoff_active
        ),
    }


def _original_repair_context(run, branch_id):
    from bin import dispatch, fix_branches
    matches = [row for row in _selected_dispatch_rows(run, dispatch)
               if row['outcome'] == dispatch.OUTCOME_AUTHORED and row['fix_branch_id'] == branch_id]
    if len(matches) != 1:
        raise ValueError('Repair requires one current selected original dispatch')
    row = matches[0]
    branch = fix_branches.get_branch(branch_id)
    if row['domain_id'] != run['domain_id'] or branch['workorder_ref'] != row['item_id']:
        raise ValueError('Repair original dispatch identity does not match the branch')
    with dbutil.connect(readonly=True) as conn:
        domain = conn.execute('SELECT name FROM domain WHERE id=?', (run['domain_id'],)).fetchone()
    if domain is None:
        raise ValueError('Repair original domain no longer exists')
    return {'WORKORDER_DOMAIN': domain['name'], 'WORKORDER_ITEM_ID': row['item_id'],
            'WORKORDER_DISPATCH_ID': str(row['id'])}


def _run_repair(run: dict, claim: dict, settings: dict) -> dict:
    from bin import branch_author

    authored = branch_author.get_authoring(int(claim["fix_branch_id"]))
    if not authored:
        raise branch_author.AuthoringError(
            f"fix_branch {claim['fix_branch_id']} has no original authoring provenance"
        )
    provenance = authored[0].get("provenance")
    workorder_files = (
        provenance.get("workorder_files") if isinstance(provenance, dict) else None
    )
    if not isinstance(workorder_files, list) or not workorder_files:
        raise branch_author.AuthoringError(
            f"fix_branch {claim['fix_branch_id']} has no canonical original write scope"
        )
    from bin import lane_execution
    binding = lane_execution.repair_binding(int(claim["fix_branch_id"]), run_id=int(run['id']))
    context = {"WORKORDER_REPAIR_ATTEMPT": str(claim["attempt_no"])}
    config = (_backend_config(branch_author, settings)
              if settings.get("environment", {}).get("kind") == "unity-native-v1"
              else _backend_config(branch_author))
    if binding is not None:
        wo = json.loads(binding['work_order_json'])
        if wo['files'] != workorder_files:
            raise branch_author.AuthoringError('Repair scope differs from the immutable lane contract')
        upstream = lane_execution._recheck_issue(wo)
        if upstream['state'] == 'closed':
            lane_execution._record(binding, 'excluded', 'Upstream issue is already closed: '+upstream['url'])
            return {'state': 'excluded', 'fix_branch_id': int(claim['fix_branch_id'])}
        context.update(WORKORDER_LANE_ID=str(binding['lane_id']),
                       WORKORDER_LANE_WORK_ID=str(binding['work_order_id']))
        config['argv'][-1] = str(Path(__file__).with_name('campaign_vm_agent.py'))
    else:
        context.update(_original_repair_context(run, int(claim['fix_branch_id'])))
    _relay_preflight()
    try:
        with _repair_heartbeats(run, claim):
            result = branch_author.repair_branch(
                int(claim["fix_branch_id"]),
                backend="command",
                backend_config=config,
                workorder_files=workorder_files,
                source_validation_id=int(claim["source_validation_id"]),
                author_context=context,
            )
    except branch_author.WorkOrderRefused as exc:
        reason = branch_author.normalise_work_order_refusal_reason(str(exc))
        _record_repair_refuted(run, claim, reason)
        return {
            "state": "refuted",
            "fix_branch_id": int(claim["fix_branch_id"]),
            "attempt_no": int(claim["attempt_no"]),
            "source_validation_id": int(claim["source_validation_id"]),
            "source_sha": claim["source_sha"],
            "source_log_digest": claim["source_log_digest"],
            "reason": reason,
        }
    except Exception as exc:
        if settings.get('environment', {}).get('kind') == 'unity-native-v1':
            from bin.draft_checkpoint import queue_failure_feedback
            exc.draft_feedback = queue_failure_feedback(int(claim['fix_branch_id']), exc, settings['environment'])
        raise
    _record_repair_authored(run, claim, result)
    if binding is not None and settings.get('environment', {}).get('kind') == 'unity-native-v1':
        from bin import unity_validation, fix_branches
        unity_validation.enqueue(fix_branches.get_branch(int(claim['fix_branch_id'])), settings['environment_digest'])
    return {
        "state": "authored",
        "fix_branch_id": int(claim["fix_branch_id"]),
        "attempt_no": int(claim["attempt_no"]),
        "source_validation_id": int(claim["source_validation_id"]),
        "source_sha": claim["source_sha"],
        "source_log_digest": claim["source_log_digest"],
        "result_sha": result["head_sha"],
        "recovered": bool(result.get("recovered")),
    }


def _collect_completed_native_checks(run: dict, settings: dict) -> None:
    from bin import deterministic_checks, dispatch, lane_execution, unity_validation

    unity_validation.init()

    selected = {int(row['fix_branch_id']) for row in _selected_dispatch_rows(run, dispatch)
                if row['outcome'] == dispatch.OUTCOME_AUTHORED and row['fix_branch_id'] is not None}
    dispositions = _repair_disposition_branches(run)
    with dbutil.connect(readonly=True) as conn:
        has_lanes = conn.execute("SELECT 1 FROM sqlite_master WHERE name='campaign_lane_execution'").fetchone() is not None
        ready = conn.execute(
            "SELECT b.id FROM fix_branch b WHERE NOT EXISTS ("
            " SELECT 1 FROM fix_branch_validation v WHERE v.fix_branch_id=b.id"
            " AND v.tested_sha=b.head_sha AND v.environment_digest=?)"
            " AND 2=(SELECT COUNT(DISTINCT j.platform) FROM unity_validation_job j"
            " WHERE j.fix_branch_id=b.id AND j.head_sha=b.head_sha AND j.environment_digest=?"
            " AND j.platform IN ('windows','macos') AND j.state IN ('passed','failed')"
            " AND j.id=(SELECT MAX(newer.id) FROM unity_validation_job newer"
            " WHERE newer.fix_branch_id=j.fix_branch_id AND newer.head_sha=j.head_sha"
            " AND newer.environment_digest=j.environment_digest AND newer.platform=j.platform))"
            " ORDER BY b.id", (settings['environment_digest'], settings['environment_digest'])
        ).fetchall()
    for row in ready:
        branch_id = int(row['id'])
        if branch_id in dispositions:
            continue
        if branch_id not in selected:
            if not has_lanes:
                continue
            try:
                binding = lane_execution.repair_binding(branch_id, run_id=int(run['id']))
            except ValueError:
                continue
            if binding is None:
                continue
        result = deterministic_checks.validate(
            branch_id, commands=settings['commands'], environment=settings['environment'],
            standing=dispatch.standing_for_branch(branch_id) if branch_id in selected else None,
            before_record_locked=lambda conn: _assert_run_lease(conn, int(run['id'])),
        )
        result = _aggregate_validation_result(branch_id, result)
        repair_state = _finish_authored_repair(run, branch_id, result)
        if not result['passed'] and repair_state is None:
            _queue_repair(run, branch_id, result)


def _progress_validation(
    run: dict, settings: dict, *, records: list[Any] | None = None
) -> dict:
    """Perform at most one repair VM action, otherwise validate current heads."""
    from bin import deterministic_checks, dispatch

    if settings.get('environment', {}).get('kind') == 'unity-native-v1':
        from bin import unity_validation
        if settings['environment']['adapter_digest'] != unity_validation.adapter_digest():
            raise ValueError('Unity adapter contract changed')
        _collect_completed_native_checks(run, settings)
    claim_result = _claim_repair(run)
    if claim_result["infra_exhausted"]:
        raise RuntimeError(
            "automatic repair execution retries exhausted after "
            f"{MAX_REPAIR_INFRA_FAILURES} worker claims"
        )
    if claim_result["worker_active"]:
        return _outcome_projection(
            run, dispatch, records=records, worker_active=True,
            environment_digest=settings["environment_digest"],
        )
    if claim_result["backoff_active"]:
        return _outcome_projection(
            run,
            dispatch,
            records=records,
            backoff_active=True,
            repair_action={"state": "execution-backoff"},
            environment_digest=settings["environment_digest"],
        )
    claim = claim_result["claim"]
    if claim is not None:
        try:
            action = _run_repair(run, claim, settings)
        except Exception as exc:
            disposition = _expire_repair_lease(run, claim, exc)
            if disposition != "exhausted":
                return _outcome_projection(
                    run,
                    dispatch,
                    records=records,
                    repair_action={
                        "state": f"execution-{disposition}",
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                    worker_active=False,
                    backoff_active=disposition == "retry",
                    environment_digest=settings["environment_digest"],
                )
            if settings.get('environment', {}).get('kind') == 'unity-native-v1':
                _collect_completed_native_checks(run, settings)
            return _outcome_projection(
                run, dispatch, records=records, backoff_active=True,
                repair_action={"state": "execution-exhausted",
                               "error": f"{type(exc).__name__}: {exc}"},
                environment_digest=settings["environment_digest"],
            )
        return _outcome_projection(
            run, dispatch, records=records, repair_action=action,
            environment_digest=settings["environment_digest"],
        )

    validations = []
    dispositions = _repair_disposition_branches(run)
    branch_ids = list(
        dict.fromkeys(
            int(row["fix_branch_id"])
            for row in _selected_dispatch_rows(run, dispatch)
            if row["outcome"] == dispatch.OUTCOME_AUTHORED
            and row["fix_branch_id"] is not None
            and int(row["fix_branch_id"]) not in dispositions
        )
    )
    for branch_id in branch_ids:
        result = deterministic_checks.validate(
            branch_id,
            commands=settings["commands"],
            environment=settings["environment"],
            timeout_s=int(os.environ.get("CAMPAIGN_CHECK_TIMEOUT_SECONDS", "1800")),
            standing=dispatch.standing_for_branch(branch_id),
            before_record_locked=lambda conn: _assert_run_lease(
                conn, int(run["id"])
            ),
        )
        result = _aggregate_validation_result(branch_id, result)
        item = {
            **result,
            "fix_branch_id": branch_id,
            "tested_sha": result["tested_sha"],
            "passed": result["passed"],
            "validation_id": result["validation_id"],
            "log_digest": result["log_digest"],
            "environment_digest": result["environment_digest"],
            "reused": result["reused"],
            "reused_validation_id": result["reused_validation_id"],
            "reuse_reason": result["reuse_reason"],
        }
        validations.append(item)
        repair_state = _finish_authored_repair(run, branch_id, item)
        if not result["passed"] and repair_state is None:
            _queue_repair(run, branch_id, item)

    return _outcome_projection(
        run, dispatch, validations=validations, records=records,
        environment_digest=settings["environment_digest"],
    )


def _snapshot_rows(run_id: int) -> list[dict]:
    with dbutil.connect() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT selected.run_id,selected.item_id,selected.standing_rank,selected.pool_id,"
            "snapshot.dispatch_key,snapshot.points,snapshot.played,snapshot.rounds,"
            "snapshot.work_type,snapshot.destination,snapshot.title,"
            "snapshot.workorder_files_json,snapshot.pair_keys_json,"
            "snapshot.payload_json,snapshot.snapshot_sha256 "
            "FROM campaign_automation_selection selected "
            "JOIN campaign_automation_selection_snapshot snapshot "
            "ON snapshot.run_id=selected.run_id AND snapshot.item_id=selected.item_id "
            "WHERE selected.run_id=? ORDER BY selected.standing_rank",
            (run_id,),
        ).fetchall()]


def _entry_from_snapshot(row: dict, dispatch) -> Any:
    payload = json.loads(row["payload_json"])
    payload_json = _pool_payload_json(payload)
    selection = {
        "item_id": row["item_id"],
        "standing_rank": int(row["standing_rank"]),
        "pool_id": row["pool_id"],
    }
    if (
        payload_json != row["payload_json"]
        or hashlib.sha256(
            payload_json.encode("utf-8")
        ).hexdigest() != row["dispatch_key"]
        or _snapshot_digest(
            int(row["run_id"]), selection, row
        ) != row["snapshot_sha256"]
    ):
        raise RuntimeError(
            f"selection snapshot {row['item_id']!r} has inconsistent semantic identity"
        )
    workorder_files = json.loads(row["workorder_files_json"])
    pair_keys = json.loads(row["pair_keys_json"])
    derived_work_type = dispatch.work_type_of(payload)
    derived = (
        dispatch._title_of(payload),
        dispatch.workorder_files_of(payload),
        derived_work_type,
        dispatch.destination_for(derived_work_type),
    )
    persisted = (row["title"], workorder_files, row["work_type"], row["destination"])
    if derived != persisted or pair_keys != sorted(set(pair_keys)):
        raise RuntimeError(
            f"selection snapshot {row['item_id']!r} disagrees with its payload semantics"
        )
    return dispatch.QueueEntry(
        key=row["dispatch_key"],
        item_id=row["item_id"],
        rank=int(row["standing_rank"]),
        work_type=row["work_type"],
        destination=row["destination"],
        title=row["title"],
        workorder_files=workorder_files,
        standing=dispatch.TournamentStanding(
            points=int(row["points"]),
            played=int(row["played"]),
            rank=int(row["standing_rank"]),
            rounds=int(row["rounds"]),
            pool_id=row["pool_id"],
            pair_keys=pair_keys,
        ),
        payload=payload,
    )


def _bound_legacy_entry(run: dict, selection: Any, dispatch, pool: Any) -> Any | None:
    with dbutil.connect() as conn:
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_dispatch'"
        ).fetchone() is None:
            return None
        bound = conn.execute(
            "SELECT dispatched.* FROM campaign_automation_dispatch binding "
            "JOIN work_dispatch dispatched ON dispatched.id=binding.dispatch_id "
            "WHERE binding.run_id=? AND binding.item_id=? "
            "ORDER BY binding.id DESC LIMIT 1",
            (run["id"], selection["item_id"]),
        ).fetchone()
        if bound is None:
            candidates = conn.execute(
                "SELECT DISTINCT dispatched.* FROM work_dispatch dispatched "
                "JOIN work_dispatch_recovery recovery "
                "ON recovery.dispatch_id=dispatched.id "
                "WHERE dispatched.domain_id=? AND dispatched.item_id=? "
                "AND dispatched.workorder_ref=? AND dispatched.standing_rank=? "
                "AND dispatched.pool_id=? AND dispatched.created_at>=? "
                "AND recovery.source=? ORDER BY dispatched.id DESC",
                (
                    run["domain_id"], selection["item_id"], selection["item_id"],
                    selection["standing_rank"], selection["pool_id"], run["created_at"],
                    f"campaign-automation-run:{run['id']}",
                ),
            ).fetchall()
            if not candidates:
                return None
            bound = candidates[0]
        pair_keys = [
            row["pair_key"] for row in conn.execute(
                "SELECT pair_key FROM work_dispatch_pair WHERE dispatch_id=? "
                "ORDER BY pair_key", (bound["id"],)
            ).fetchall()
        ]
    if (
        bound["standing_rank"] != selection["standing_rank"]
        or bound["pool_id"] != selection["pool_id"]
    ):
        raise RuntimeError(
            f"legacy dispatch {bound['id']} disagrees with its selected standing"
        )
    item = pool.items.get(selection["item_id"])
    if item is None or dispatch.dispatch_key(item.content) != bound["dispatch_key"]:
        raise RuntimeError(
            f"legacy selected item {selection['item_id']!r} no longer has the "
            "dispatch payload recorded by its immutable work_dispatch row"
        )
    try:
        payload = json.loads(item.content)
    except (TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError("legacy selected payload is not valid JSON") from exc
    if not isinstance(payload, dict) or _pool_payload_json(payload) != item.content:
        raise RuntimeError("legacy selected payload is not canonical JSON")
    return dispatch.QueueEntry(
        key=bound["dispatch_key"],
        item_id=bound["item_id"],
        rank=int(bound["standing_rank"]),
        work_type=bound["work_type"],
        destination=bound["destination"],
        title=dispatch._title_of(payload),
        workorder_files=dispatch.workorder_files_of(payload),
        standing=dispatch.TournamentStanding(
            points=int(bound["points"]), played=int(bound["played"]),
            rank=int(bound["standing_rank"]), rounds=int(bound["rounds"]),
            pool_id=bound["pool_id"], pair_keys=pair_keys,
        ),
        payload=payload,
    )


def _recover_legacy_selection(run: dict, selected: list[Any], dispatch) -> list[Any]:
    domain_id, _domain_name, pool = dispatch._load(run["domain_name"], None)
    if int(domain_id) != int(run["domain_id"]):
        raise RuntimeError("legacy selection resolved through a different domain")
    current = None
    resolved = []
    for selection in selected:
        entry = _bound_legacy_entry(run, selection, dispatch, pool)
        if entry is None:
            if current is None:
                current = {
                    str(candidate.item_id): candidate
                    for candidate in dispatch.queue(run["domain_name"])
                }
            entry = current.get(str(selection["item_id"]))
            if (
                entry is None
                or int(entry.rank) != int(selection["standing_rank"])
                or str(entry.standing.pool_id) != str(selection["pool_id"])
            ):
                raise RuntimeError(
                    f"legacy selected item {selection['item_id']!r} has no immutable "
                    "dispatch evidence and its live standing changed; refusing to "
                    "invent selection provenance"
                )
        resolved.append(entry)

    snapshots = [
        _selection_snapshot(int(run["id"]), entry)[1] for entry in resolved
    ]
    with dbutil.connect(immediate=True) as conn:
        existing = conn.execute(
            "SELECT COUNT(*) AS n FROM campaign_automation_selection_snapshot "
            "WHERE run_id=?", (run["id"],)
        ).fetchone()["n"]
        if existing not in (0, len(selected)):
            raise RuntimeError("campaign selection has a partial immutable snapshot")
        if existing == 0:
            for snapshot in snapshots:
                _insert_selection_snapshot(conn, int(run["id"]), snapshot)
        conn.commit()
    return [_entry_from_snapshot(row, dispatch) for row in _snapshot_rows(run["id"])]


def _existing_selection_entries(run: dict, dispatch) -> list[Any] | None:
    """Recover only a selection that already exists; never choose live work."""
    with dbutil.connect() as conn:
        selected = conn.execute(
            "SELECT item_id,standing_rank,pool_id FROM campaign_automation_selection "
            "WHERE run_id=? ORDER BY standing_rank", (run["id"],)
        ).fetchall()
        snapshot_count = int(conn.execute(
            "SELECT COUNT(*) AS n FROM campaign_automation_selection_snapshot "
            "WHERE run_id=?", (run["id"],)
        ).fetchone()["n"])
    if not selected:
        if snapshot_count:
            raise RuntimeError("campaign snapshot exists without a selection")
        return None
    if snapshot_count == len(selected):
        return [
            _entry_from_snapshot(row, dispatch)
            for row in _snapshot_rows(int(run["id"]))
        ]
    if snapshot_count:
        raise RuntimeError("campaign selection has a partial immutable snapshot")
    try:
        return _recover_legacy_selection(run, selected, dispatch)
    except RuntimeError as exc:
        if "legacy selected" in str(exc):
            raise RuntimeError(
                f"campaign run {run['id']} cannot recover its v2 selection: {exc}"
            ) from exc
        raise


def _unselected_queue(run: dict, dispatch) -> list[Any]:
    """A new batch consumes new work; retries retain their original selection."""
    with dbutil.connect(readonly=True) as conn:
        selected = {row["item_id"] for row in conn.execute(
            "SELECT s.item_id FROM campaign_automation_selection s "
            "JOIN campaign_automation_run owner ON owner.id=s.run_id "
            "WHERE owner.campaign_id=? AND owner.domain_id=? AND owner.id<>?",
            (run["campaign_id"], run["domain_id"], run["id"]),
        )}
    return [entry for entry in dispatch.queue(run["domain_name"])
            if entry.item_id not in selected][:int(run["max_improvements"])]


def _selected_entries(run: dict, dispatch) -> list[Any]:
    """Load exact queue inputs; live rank changes never redefine a selected run."""
    existing = _existing_selection_entries(run, dispatch)
    if existing is not None:
        return existing
    chosen = _unselected_queue(run, dispatch)
    _record_selection(run, chosen)
    return [
        _entry_from_snapshot(row, dispatch)
        for row in _snapshot_rows(int(run["id"]))
    ]


def _begin_validation_with_selection(run: dict, dispatch) -> list[Any]:
    """Bind exact queue inputs before exposing the first validating state."""
    entries = _existing_selection_entries(run, dispatch)
    if entries is None:
        entries = _unselected_queue(run, dispatch)
    if not entries:
        raise RuntimeError("settled standings produced no bounded work-order selection")
    _record_selection(run, entries, start_validating=True)
    persisted = _existing_selection_entries(run, dispatch)
    if persisted is None:
        raise RuntimeError("validating transition committed without a selection")
    return persisted


def _record_dispatch_intents(run: dict, entries: list[Any], dispatch, prefix: str) -> None:
    with dbutil.connect(immediate=True) as conn:
        _assert_run_lease(conn, int(run["id"]))
        for entry in entries:
            branch_name = (
                dispatch.branch_name_for(
                    entry, domain_id=int(run["domain_id"]), prefix=prefix
                )
                if entry.destination == dispatch.DEST_BRANCH_AUTHOR
                else ""
            )
            prior = conn.execute(
                "SELECT dispatch_key,branch_name FROM campaign_automation_dispatch_intent "
                "WHERE run_id=? AND item_id=?", (run["id"], entry.item_id)
            ).fetchone()
            if prior is not None:
                if (prior["dispatch_key"], prior["branch_name"]) != (
                    entry.key, branch_name
                ):
                    raise RuntimeError(
                        f"dispatch intent for {entry.item_id!r} changed after persistence"
                    )
                continue
            conn.execute(
                "INSERT INTO campaign_automation_dispatch_intent"
                "(run_id,item_id,dispatch_key,branch_name) VALUES (?,?,?,?)",
                (run["id"], entry.item_id, entry.key, branch_name),
            )
        conn.commit()


def _dispatch_retry_delay(attempt_no: int) -> int:
    try:
        base = int(os.environ.get("CAMPAIGN_DISPATCH_RETRY_BACKOFF_SECONDS", "30"))
    except ValueError as exc:
        raise ValueError("CAMPAIGN_DISPATCH_RETRY_BACKOFF_SECONDS must be an integer") from exc
    if not 0 <= base <= 300:
        raise ValueError(
            "CAMPAIGN_DISPATCH_RETRY_BACKOFF_SECONDS must be between 0 and 300"
        )
    return min(300, base * (2 ** max(0, attempt_no - 1)))


def _record_dispatch_failures(run: dict, records: list[Any], dispatch) -> None:
    """Append one bounded retry fact for each newly failed exact claim."""
    for record in records:
        outcome = record.get("outcome") if isinstance(record, dict) else record.outcome
        dispatch_id = record.get("dispatch_id") if isinstance(record, dict) else record.dispatch_id
        item_id = record.get("item_id") if isinstance(record, dict) else record.item_id
        detail = record.get("detail", "") if isinstance(record, dict) else record.detail
        if outcome != dispatch.OUTCOME_FAILED or dispatch_id is None:
            continue
        with dbutil.connect(immediate=True) as conn:
            _assert_run_lease(conn, int(run["id"]))
            existing = conn.execute(
                "SELECT 1 FROM campaign_automation_dispatch_attempt_event "
                "WHERE run_id=? AND dispatch_id=?",
                (run["id"], dispatch_id),
            ).fetchone()
            if existing is not None:
                conn.commit()
                continue
            binding = conn.execute(
                "SELECT id FROM campaign_automation_dispatch WHERE run_id=? AND dispatch_id=?",
                (run["id"], dispatch_id),
            ).fetchone()
            if binding is None:
                raise RuntimeError("failed dispatch is not bound to this campaign run")
            attempt_no = int(conn.execute(
                "SELECT COUNT(*) AS n FROM campaign_automation_dispatch b "
                "JOIN work_dispatch w ON w.id=b.dispatch_id "
                "WHERE b.run_id=? AND b.item_id=? AND w.outcome='failed' AND b.id<=?",
                (run["id"], item_id, binding["id"]),
            ).fetchone()["n"])
            if not 1 <= attempt_no <= MAX_DISPATCH_ATTEMPTS:
                raise RuntimeError(
                    f"dispatch failures for {item_id!r} exceeded the "
                    f"{MAX_DISPATCH_ATTEMPTS}-attempt bound"
                )
            exhausted = attempt_no == MAX_DISPATCH_ATTEMPTS
            conn.execute(
                "INSERT INTO campaign_automation_dispatch_attempt_event"
                "(run_id,item_id,dispatch_id,attempt_no,max_attempts,state,retry_after,detail) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    run["id"], item_id, dispatch_id, attempt_no,
                    MAX_DISPATCH_ATTEMPTS, "exhausted" if exhausted else "failed",
                    _utc_timestamp(0 if exhausted else _dispatch_retry_delay(attempt_no)),
                    str(detail or "")[:2048],
                ),
            )
            conn.commit()


def _route_exhausted_dispatches(
    run: dict, entries: list[Any], *, repo_path: str
) -> None:
    """Route exhausted items in this dispatch subset after the bounded VM budget.

    Resumption passes only due entries, not the entire immutable selection.
    Previously routed items must not block unrelated work still due.
    """
    by_item = {str(entry.item_id): entry for entry in entries}
    if not by_item:
        return
    placeholders = ",".join("?" for _ in by_item)
    with dbutil.connect() as conn:
        exhausted = conn.execute(
            "SELECT attempt.item_id,attempt.dispatch_id,intent.branch_name,w.work_type,w.detail "
            "FROM campaign_automation_dispatch_attempt_event attempt "
            "JOIN campaign_automation_dispatch_intent intent "
            "ON intent.run_id=attempt.run_id AND intent.item_id=attempt.item_id "
            "JOIN work_dispatch w ON w.id=attempt.dispatch_id "
            "WHERE attempt.run_id=? AND attempt.state='exhausted' "
            f"AND attempt.item_id IN ({placeholders})",
            (run["id"], *by_item),
        ).fetchall()
    for row in exhausted:
        entry = by_item.get(str(row["item_id"]))
        if entry is None:
            raise RuntimeError("exhausted dispatch no longer has its selected entry")
        detail = (
            f"campaign automation run {run['id']} exhausted "
            f"{MAX_DISPATCH_ATTEMPTS} authoring attempts; failed dispatch "
            f"{row['dispatch_id']}; trace {run['trace_id']}; last error: {row['detail']}"
        )
        work_type = row["work_type"] or "(undeclared)"
        with dbutil.connect(immediate=True) as conn:
            _assert_run_lease(conn, int(run["id"]))
            prior = conn.execute(
                "SELECT id FROM work_type_refusal WHERE workorder_ref=? "
                "AND work_type=? AND repo_path=? AND branch_name=? AND detail=? "
                "ORDER BY id LIMIT 1",
                (entry.item_id, work_type, repo_path, row["branch_name"], detail),
            ).fetchone()
            if prior is None:
                prior = conn.execute(
                    "INSERT INTO work_type_refusal(workorder_ref,work_type,repo_path,"
                    "branch_name,disposition,detail) VALUES (?,?,?,?,'route-to-human',?) "
                    "RETURNING id",
                    (
                        entry.item_id, work_type, repo_path,
                        row["branch_name"], detail,
                    ),
                ).fetchone()
            refusal_id = int(prior["id"])
            existing = conn.execute(
                "SELECT id FROM campaign_automation_event WHERE run_id=? "
                "AND json_extract(detail_json,'$.event')='dispatch_exhausted_refusal' "
                "AND CAST(json_extract(detail_json,'$.refusal_id') AS INTEGER)=?",
                (run["id"], refusal_id),
            ).fetchone()
            if existing is None:
                _event(
                    conn, run, status="validating", actor=WORKER_ACTOR,
                    identity_source=WORKER_IDENTITY_SOURCE,
                    source=f"worker:campaign-automation:{run['id']}:dispatch",
                    detail={
                        "event": "dispatch_exhausted_refusal",
                        "item_id": entry.item_id,
                        "dispatch_id": int(row["dispatch_id"]),
                        "refusal_id": refusal_id,
                        "attempts": MAX_DISPATCH_ATTEMPTS,
                        "repo_path": repo_path,
                    },
                )
            conn.commit()


def _reconcile_dispatch_failures(run: dict, dispatch) -> None:
    """Close a crash between terminal work_dispatch and attempt journaling."""
    with dbutil.connect() as conn:
        rows = [dict(row) for row in conn.execute(
            "SELECT b.item_id,b.dispatch_id,w.outcome,w.detail "
            "FROM campaign_automation_dispatch b JOIN work_dispatch w ON w.id=b.dispatch_id "
            "LEFT JOIN campaign_automation_dispatch_attempt_event event "
            "ON event.run_id=b.run_id AND event.dispatch_id=b.dispatch_id "
            "WHERE b.run_id=? AND w.outcome='failed' AND event.id IS NULL ORDER BY b.id",
            (run["id"],),
        ).fetchall()]
    _record_dispatch_failures(run, rows, dispatch)


def _dispatch_entries_due(run: dict, entries: list[Any]) -> tuple[list[Any], bool]:
    """Return selected items needing a claim now and whether any wait on backoff."""
    from bin import dispatch

    _reconcile_dispatch_failures(run, dispatch)
    corrected = _corrected_execution_states(int(run["id"]))
    due = []
    backoff = False
    now = _utc_timestamp()
    with dbutil.connect() as conn:
        for entry in entries:
            if entry.item_id in corrected:
                continue
            if conn.execute(
                "SELECT 1 FROM campaign_automation_selection_resolution "
                "WHERE run_id=? AND item_id=?",
                (run["id"], entry.item_id),
            ).fetchone() is not None:
                continue
            row = conn.execute(
                "SELECT w.outcome,attempt.state,attempt.retry_after "
                "FROM campaign_automation_dispatch b JOIN work_dispatch w ON w.id=b.dispatch_id "
                "LEFT JOIN campaign_automation_dispatch_attempt_event attempt "
                "ON attempt.run_id=b.run_id AND attempt.dispatch_id=b.dispatch_id "
                "WHERE b.run_id=? AND b.item_id=? ORDER BY b.id DESC LIMIT 1",
                (run["id"], entry.item_id),
            ).fetchone()
            if row is None or row["outcome"] == "claimed":
                due.append(entry)
            elif row["outcome"] == "failed":
                if row["state"] == "failed" and str(row["retry_after"]) > now:
                    backoff = True
                else:
                    due.append(entry)
    return due, backoff


def _dispatch_exact(run: dict, settings: dict, entries: list[Any]) -> list[Any]:
    from bin import branch_author, dispatch

    with dbutil.connect() as conn:
        campaign = conn.execute(
            "SELECT name,base_commit FROM campaign WHERE id=?", (run["campaign_id"],)
        ).fetchone()
    prefix = f"campaign/{campaign['name']}"
    _record_dispatch_intents(run, entries, dispatch, prefix)
    _route_exhausted_dispatches(
        run, entries, repo_path=settings["repo_path"]
    )
    # Human work and previously-refused/exhausted work never invoke an author
    # backend.  A dead model relay must not block recording that disposition.
    if any(
        entry.destination == dispatch.DEST_BRANCH_AUTHOR
        and not branch_author.refusals(entry.item_id)
        for entry in entries
    ):
        _relay_preflight()

    def bind(entry, dispatch_id, _status):
        _record_dispatch_bindings(run, [{
            "item_id": entry.item_id, "dispatch_id": dispatch_id,
        }])

    records = dispatch.dispatch_selected(
        run["domain_name"], entries,
        repo_path=settings["repo_path"],
        base_ref=campaign["base_commit"] or "HEAD",
        backend="command",
        backend_config=_backend_config(branch_author, settings) if settings.get("environment", {}).get("kind") == "unity-native-v1" else _backend_config(branch_author),
        branch_prefix=prefix,
        allow_unresolved=True,
        recover_unresolved=True,
        recovery_source=f"campaign-automation-run:{run['id']}",
        on_dispatch=bind,
    )
    _record_discard_resolutions(run, records, dispatch)
    _record_dispatch_bindings(run, [
        record for record in records
        if _record_field(record, "outcome")
        != dispatch.OUTCOME_DISCARDED_SINCE_QUEUED
    ])
    _record_dispatch_failures(run, records, dispatch)
    return records


def _dispatch_and_validate(
    run: dict, selected_entries: list[Any] | None = None
) -> dict:
    from bin import dispatch

    settings = _validation_settings(run)
    if selected_entries is None:
        selected_entries = _selected_entries(run, dispatch)
    if not selected_entries:
        raise RuntimeError("settled standings produced no bounded work-order selection")
    records = _dispatch_exact(run, settings, selected_entries)
    return _progress_validation(run, settings, records=records)


def _resume_validation(run: dict) -> dict:
    from bin import dispatch

    settings = _validation_settings(run)
    if settings.get('environment', {}).get('kind') == 'unity-native-v1':
        _collect_completed_native_checks(run, settings)
    entries = _selected_entries(run, dispatch)
    due, backoff = _dispatch_entries_due(run, entries)
    records = None
    if due:
        records = _dispatch_exact(run, settings, due)
    outcome = _progress_validation(run, settings, records=records)
    outcome["dispatch_backoff_active"] = backoff and not due
    return outcome


def _maybe_complete(run: dict) -> bool:
    from bin import dispatch

    if _project_flow_run(run):
        with dbutil.connect() as conn:
            selected = conn.execute("SELECT COUNT(*) FROM campaign_automation_selection WHERE run_id=?", (run["id"],)).fetchone()[0]
            completed = conn.execute(
                "SELECT COUNT(DISTINCT s.item_id) FROM campaign_automation_selection s "
                "JOIN campaign_automation_dispatch d ON d.run_id=s.run_id AND d.item_id=s.item_id "
                "JOIN work_dispatch w ON w.id=d.dispatch_id "
                "JOIN fix_branch b ON b.id=w.fix_branch_id JOIN work_order_pr p ON p.fix_branch_id=b.id AND p.head_sha=b.head_sha AND p.state='complete' "
                "WHERE s.run_id=?", (run["id"],)).fetchone()[0]
        return selected > 0 and completed == selected

    _backfill_legacy_dispatch_bindings(run, dispatch)
    with dbutil.connect() as conn:
        rows = conn.execute(
            "SELECT w.outcome,f.status FROM campaign_automation_selection s "
            "LEFT JOIN campaign_automation_selection_resolution terminal ON "
            "terminal.run_id=s.run_id AND terminal.item_id=s.item_id "
            "JOIN campaign_automation_dispatch b ON b.id=("
            " SELECT MAX(newest.id) FROM campaign_automation_dispatch newest"
            " WHERE newest.run_id=s.run_id AND newest.item_id=s.item_id) "
            "JOIN work_dispatch w ON w.id=b.dispatch_id "
            "LEFT JOIN fix_branch f ON f.id=w.fix_branch_id "
            "WHERE s.run_id=? AND terminal.id IS NULL",
            (run["id"],),
        ).fetchall()
        selected = int(conn.execute(
            "SELECT COUNT(*) AS n FROM campaign_automation_selection WHERE run_id=?",
            (run["id"],),
        ).fetchone()["n"])
        resolved = int(conn.execute(
            "SELECT COUNT(*) AS n FROM campaign_automation_selection_resolution "
            "WHERE run_id=?", (run["id"],)
        ).fetchone()["n"])
    return selected > 0 and len(rows) + resolved == selected and all(
        row["outcome"] == "routed-to-human"
        or row["status"] in ("shipped", "rejected")
        for row in rows
    )

def _run_waiting_on_backoff(run_id: int) -> bool:
    """Return true only when this run has no work due before a future retry.

    This is deliberately a read-only scheduling hint.  Attempt and repair
    events remain the authoritative clocks; a later poll re-evaluates them.
    """
    projection = get_run(run_id)
    if projection["status"] != "validating":
        return False
    if projection["repair_worker_active"]:
        return False
    if projection["repair_backoff_active"]:
        return True
    now = _utc_timestamp()
    with dbutil.connect() as conn:
        rows = conn.execute(
            "SELECT w.outcome,a.state,a.retry_after,terminal.id AS resolution_id "
            "FROM campaign_automation_selection s "
            "LEFT JOIN campaign_automation_selection_resolution terminal ON "
            "terminal.run_id=s.run_id AND terminal.item_id=s.item_id "
            "LEFT JOIN campaign_automation_dispatch b ON b.id=("
            " SELECT MAX(latest.id) FROM campaign_automation_dispatch latest "
            " WHERE latest.run_id=s.run_id AND latest.item_id=s.item_id) "
            "LEFT JOIN work_dispatch w ON w.id=b.dispatch_id "
            "LEFT JOIN campaign_automation_dispatch_attempt_event a "
            "ON a.run_id=s.run_id AND a.dispatch_id=b.dispatch_id "
            "WHERE s.run_id=? ORDER BY s.standing_rank",
            (run_id,),
        ).fetchall()
    if not rows:
        return False
    waiting = 0
    for row in rows:
        if row["resolution_id"] is not None:
            continue
        if row["outcome"] in ("authored", "routed-to-human"):
            continue
        if (
            row["outcome"] == "failed"
            and row["state"] == "failed"
            and str(row["retry_after"]) > now
        ):
            waiting += 1
            continue
        return False
    return waiting > 0

def _project_flow_run(run: dict) -> bool:
    with dbutil.connect() as conn:
        return conn.execute(
            "SELECT 1 FROM campaign_automation_event WHERE run_id=? AND source='project-flow' AND status='queued' LIMIT 1",
            (run["id"],),
        ).fetchone() is not None


def _failure_diagnostics(exc: Exception) -> dict:
    frames = []
    tb = exc.__traceback__
    while tb is not None:
        code = tb.tb_frame.f_code
        frames.append({"file": Path(code.co_filename).name,
                       "function": code.co_name, "line": tb.tb_lineno})
        tb = tb.tb_next
    detail = {"error": f"{type(exc).__name__}: {exc}", "frames": frames[-16:]}
    if isinstance(exc, sqlite3.Error):
        detail["sqlite_errorcode"] = getattr(exc, "sqlite_errorcode", None)
        detail["sqlite_errorname"] = getattr(exc, "sqlite_errorname", None)
    return detail


def _work_once_owned(run_id: int) -> dict:
    """Advance a run while the caller holds its kernel and durable leases."""
    run = get_run(run_id)
    try:
        if run["status"] == "validating":
            from bin import lane_execution
            if lane_execution.work_once(run):
                return get_run(run_id)
            outcome = _resume_validation(run)
            if outcome["failed"]:
                return _set_status(
                    run_id,
                    "blocked",
                    detail=outcome,
                    error=f"{outcome['failed']} authoring failure(s)",
                )
            if outcome["ready"]:
                return _set_status(
                    run_id, "ready_for_approval", detail=outcome
                )
            # Repair queue/lease/authorship has its own append-only events. Keep
            # the run worker-eligible without manufacturing duplicate status rows.
            return get_run(run_id)

        if run["status"] == "ready_for_approval":
            from bin import lane_execution
            if lane_execution.work_once(run):
                return get_run(run_id)
            if _repairs_pending(run):
                _progress_validation(run, _validation_settings(run))
                return get_run(run_id)
            if _maybe_complete(run):
                return _set_status(
                    run_id,
                    "complete",
                    detail={
                        "message": "selected work reached its completion condition"
                    },
                )
            return run

        counts = _domain_counts(run["domain_id"])
        if counts["errors"]:
            return _set_status(
                run_id,
                "blocked",
                error=f"domain has {counts['errors']} failed judgement row(s)",
            )
        if counts["matches"] == 0:
            intake = _collect_signals(run)
            _set_status(
                run_id,
                "generating",
                detail={"domain": run["domain_name"], "signal_intake": intake},
            )
            detail = _generate(run)
            generated = _domain_counts(run["domain_id"])
            if generated["matches"] == 0:
                raise RuntimeError(
                    "generation completed without creating a Judge queue; "
                    "the model returned no work orders or the provider is unavailable"
                )
            return _set_status(run_id, "waiting_human", detail=detail)
        if counts["llm"]:
            _set_status(run_id, "judging_models", detail={"pending": counts["llm"]})
            detail = _drain_domain_llm(run["domain_id"])
            return _set_status(run_id, "waiting_human", detail=detail)
        if counts["human"] and _project_flow_run(run):
            from bin import dispatch, standings_view
            standings_view.materialise()
            if _unselected_queue(run, dispatch):
                _set_status(run_id, "dispatching", detail={
                    "pending_human_comparisons": counts["human"],
                    "message": "execute settled priorities while other comparisons wait",
                })
                selected = _begin_validation_with_selection(run, dispatch)
                outcome = _dispatch_and_validate(run, selected)
                if outcome["failed"]:
                    return _set_status(run_id, "blocked", detail=outcome,
                                       error=f"{outcome['failed']} authoring failure(s)")
                if outcome["ready"]:
                    return _set_status(run_id, "ready_for_approval", detail=outcome)
                return get_run(run_id)
        if counts["human"]:
            return _set_status(
                run_id,
                "waiting_human",
                detail={"pending": counts["human"], "domain": run["domain_name"]},
            )

        from bin import dispatch, generate_cards, standings_view

        _set_status(run_id, "advancing", detail={"domain": run["domain_name"]})
        advanced = generate_cards.advance_round(run["domain_id"])
        if advanced["status"] == generate_cards.ROUND_DRAWN:
            return _set_status(run_id, "waiting_human", detail=advanced)
        if advanced["status"] == generate_cards.ROUND_STUCK:
            return _set_status(run_id, "blocked", error=advanced["reason"])

        standings_view.materialise()
        _set_status(run_id, "dispatching", detail=advanced)
        selected_entries = _begin_validation_with_selection(run, dispatch)
        outcome = _dispatch_and_validate(run, selected_entries)
        if outcome["failed"]:
            return _set_status(
                run_id,
                "blocked",
                detail=outcome,
                error=f"{outcome['failed']} authoring failure(s)",
            )
        if outcome["ready"]:
            return _set_status(run_id, "ready_for_approval", detail=outcome)
        return get_run(run_id)
    except RunLeaseLost:
        raise
    except Exception as exc:  # noqa: BLE001
        return _set_status(run_id, "blocked", error=f"{type(exc).__name__}: {exc}",
                           detail=_failure_diagnostics(exc))


def work_once(
    run_id: int | None = None, *, initialize: bool = True
) -> dict | None:
    """Advance one actionable run by one exclusively-owned durable beat.

    Automatic polling skips human-paused runs so an early campaign cannot
    starve later work.  An explicit id remains an inspection API and returns
    paused/terminal state without claiming or mutating it.
    """
    if initialize:
        init()
    _consume_retry_request(run_id=run_id)
    explicit = run_id is not None
    if explicit:
        projection = get_run(int(run_id))
        if projection["status"] in PAUSED_STATUSES or projection["status"] not in ACTIONABLE_STATUSES:
            return projection
        candidates = [int(run_id)]
    else:
        candidate_statuses = ACTIONABLE_STATUSES + PAUSED_STATUSES
        placeholders = ",".join("?" for _ in candidate_statuses)
        with dbutil.connect() as conn:
            candidates = [
                int(row["id"])
                for row in conn.execute(
                    f"SELECT id FROM campaign_automation_run WHERE status IN "
                    f"({placeholders}) ORDER BY id", candidate_statuses
                ).fetchall()
            ]
    for candidate in candidates:
        claim = _claim_run_lease(candidate)
        if claim is None:
            continue
        try:
            with _run_lease_heartbeats(claim):
                result = _work_once_owned(candidate)
        except RunLeaseLost:
            # The replacement owner, never this stale process, decides the
            # next durable status.  Return its current projection read-only.
            result = get_run(candidate)
        if explicit:
            return result
        # A durable retry timer must not let the oldest run monopolize every
        # poll.  Releasing its lease before trying the next run preserves the
        # one-beat-at-a-time ownership boundary.
        if _run_waiting_on_backoff(candidate):
            continue
        return result
    return get_run(int(run_id)) if explicit else None


def _nonterminal_selected_work_remains(
    conn: sqlite3.Connection, run_id: int
) -> bool:
    """Whether Retry can advance any selected item outside terminal human work."""
    return conn.execute(
        "SELECT 1 FROM campaign_automation_selection selected "
        "LEFT JOIN campaign_automation_dispatch binding ON binding.id=("
        " SELECT MAX(latest.id) FROM campaign_automation_dispatch latest "
        " WHERE latest.run_id=selected.run_id AND latest.item_id=selected.item_id) "
        "LEFT JOIN work_dispatch dispatched ON dispatched.id=binding.dispatch_id "
        "WHERE selected.run_id=? AND NOT EXISTS ("
        " SELECT 1 FROM campaign_automation_selection_resolution terminal "
        " WHERE terminal.run_id=selected.run_id AND terminal.item_id=selected.item_id"
        ") AND (dispatched.id IS NULL "
        "OR dispatched.outcome NOT IN ('authored','routed-to-human') "
        "OR (dispatched.outcome='authored' AND NOT EXISTS ("
        " SELECT 1 FROM campaign_automation_repair_event terminal "
        " WHERE terminal.run_id=selected.run_id "
        " AND terminal.fix_branch_id=dispatched.fix_branch_id "
        " AND terminal.state IN ('refuted','exhausted')"
        "))) LIMIT 1",
        (run_id,),
    ).fetchone() is not None


def _validation_contract_binding(
    conn: sqlite3.Connection, run_id: int
) -> tuple[int, str]:
    revision = conn.execute(
        "SELECT revision_no,environment_digest FROM "
        "campaign_automation_validation_contract_revision WHERE run_id=? "
        "ORDER BY revision_no DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    if revision is not None:
        return int(revision["revision_no"]), str(revision["environment_digest"])
    base = conn.execute(
        "SELECT environment_digest FROM campaign_automation_validation_contract "
        "WHERE run_id=?",
        (run_id,),
    ).fetchone()
    return (1, str(base["environment_digest"])) if base is not None else (0, "")



def _retry_target_material(values: dict) -> str:
    return _canonical(
        {
            "repo_path": values["target_repo_path"],
            "commands_json": values["target_commands_json"],
            "environment_digest": values["target_environment_digest"],
            "environment_json": values["target_environment_json"],
        }
    )


def _runtime_contract_drift(run: dict) -> bool:
    error = str(run.get("last_error") or "")
    return any(message in error for message in (
        "validation runtime source mismatch:", "Unity adapter contract changed",
        "Unity adapter differs from its pinned contract",
    ))


def _retry_validation_target(run: dict) -> dict:
    prior = _validation_settings(run)
    if prior.get('environment', {}).get('kind') != 'unity-native-v1':
        return _validation_settings_from_environment()
    from bin import unity_validation
    path = os.environ.get('CAMPAIGN_UNITY_ROUTE')
    if not path:
        raise ValueError('Unity retry requires the configured native route')
    config = json.loads(Path(path).read_text())
    candidate = unity_validation.route(config['source_urls'])
    if (candidate is None or candidate['repo_path'] != prior['repo_path']
            or candidate['environment']['source_revision'] != prior['environment']['source_revision']):
        raise ValueError('Unity adapter retry must preserve repository and source revision')
    return candidate


def _retry_target_values(run: dict) -> dict:
    """Capture the complete proposed runtime only for a runtime-drift retry."""
    if not _runtime_contract_drift(run):
        return {
            "target_kind": "none",
            "target_repo_path": "",
            "target_commands_json": "[]",
            "target_environment_digest": "",
            "target_environment_json": "{}",
            "target_config_sha256": "",
        }
    candidate = _retry_validation_target(run)
    values = {
        "target_kind": "runtime-contract-revision",
        "target_repo_path": candidate["repo_path"],
        "target_commands_json": _canonical(candidate["commands"]),
        "target_environment_digest": candidate["environment_digest"],
        "target_environment_json": candidate["environment_json"],
    }
    material = _retry_target_material(values).encode("utf-8")
    values["target_config_sha256"] = hashlib.sha256(material).hexdigest()
    return values


def _decode_retry_target(request: dict) -> dict | None:
    kind = str(request.get("target_kind") or "none")
    if kind == "none":
        expected = {
            "target_repo_path": "",
            "target_commands_json": "[]",
            "target_environment_digest": "",
            "target_environment_json": "{}",
            "target_config_sha256": "",
        }
        if any(str(request.get(key) or "") != value for key, value in expected.items()):
            raise RuntimeError("empty retry target has non-empty contract fields")
        return None
    if kind != "runtime-contract-revision":
        raise RuntimeError("retry target kind is unsupported")
    expected_sha = hashlib.sha256(_retry_target_material(request).encode("utf-8")).hexdigest()
    if request.get("target_config_sha256") != expected_sha:
        raise RuntimeError("retry target contract digest disagrees with its fields")
    return _decode_validation_contract(
        {
            "repo_path": request["target_repo_path"],
            "commands_json": request["target_commands_json"],
            "environment_digest": request["target_environment_digest"],
            "environment_json": request["target_environment_json"],
        }
    )


def _same_validation_target(left: dict, right: dict) -> bool:
    return all(
        left[key] == right[key]
        for key in (
            "repo_path",
            "commands",
            "environment_digest",
            "environment_json",
        )
    )


def _retry_request_projection(
    conn: sqlite3.Connection, request_id: int
) -> dict:
    row = conn.execute(
        "SELECT request.*,COALESCE((SELECT event.state FROM "
        "campaign_automation_retry_event event WHERE event.request_id=request.id "
        "ORDER BY event.id DESC LIMIT 1),'queued') AS state,"
        "(SELECT event.detail_json FROM campaign_automation_retry_event event "
        "WHERE event.request_id=request.id ORDER BY event.id DESC LIMIT 1) AS detail_json "
        "FROM campaign_automation_retry_request request WHERE request.id=?",
        (request_id,),
    ).fetchone()
    if row is None:
        raise LookupError(f"no campaign retry request {request_id}")
    result = dict(row)
    result["detail"] = json.loads(result.pop("detail_json") or "{}")
    return result


def _retry_terminal_event_locked(
    conn: sqlite3.Connection,
    request: dict,
    run: dict,
    *,
    state: str,
    detail: dict,
) -> int:
    worker_source = f"worker:campaign-automation:{run['id']}:retry"
    event_detail = {
        "event": f"retry_{state}",
        "retry_request_id": int(request["id"]),
        "requested_by": request["requested_by"],
        "request_identity_source": request["identity_source"],
        **detail,
    }
    from_binding = (
        int(request["validation_revision_no"]),
        str(request["validation_environment_digest"]),
    )
    to_binding = _validation_contract_binding(conn, int(run["id"]))
    event_id = _event(
        conn,
        run,
        status=run["status"],
        actor=WORKER_ACTOR,
        identity_source=WORKER_IDENTITY_SOURCE,
        source=worker_source,
        detail=event_detail,
    )
    conn.execute(
        "INSERT INTO campaign_automation_retry_event"
        "(request_id,state,from_revision_no,from_environment_digest,"
        "to_revision_no,to_environment_digest,worker_actor,worker_source,"
        "detail_json,campaign_event_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            request["id"],
            state,
            *from_binding,
            *to_binding,
            WORKER_ACTOR,
            worker_source,
            _canonical(event_detail),
            event_id,
        ),
    )
    return event_id


def retry_repair(run_id: int, fix_branch_id: int, *, actor: str | None = None, reason: str) -> dict:
    """Resume one exhausted execution lease without reopening other repairs."""
    from bin import campaign_loop, fix_branches

    principal = campaign_loop._authoritative_actor(actor, action="campaign repair retry")
    reason = str(reason).strip()
    if not reason or len(reason) > 1000:
        raise ValueError("repair retry requires a reason of 1..1000 characters")
    lock = _try_run_lock(run_id)
    if lock is None:
        raise RuntimeError("campaign worker is active")
    with lock, dbutil.connect(immediate=True) as conn:
        run = dict(_run_row(conn, run_id))
        _require_role(conn, run["campaign_id"], principal, ("owner", "editor"),
                      "campaign repair retry requires an owner or editor")
        if run["status"] != "blocked":
            raise ValueError("targeted repair retry requires a blocked run")
        if _campaign_has_other_active_run(conn, run):
            raise ValueError("another campaign run is active")
        if _runtime_contract_drift(run):
            raise ValueError("runtime drift requires a validation-contract retry")
        queued = conn.execute(
            "SELECT q.* FROM campaign_automation_repair_event q "
            "WHERE q.run_id=? AND q.fix_branch_id=? AND q.state='queued' "
            "AND NOT EXISTS (SELECT 1 FROM campaign_automation_repair_event e "
            "WHERE e.run_id=q.run_id AND e.fix_branch_id=q.fix_branch_id "
            "AND e.attempt_no=q.attempt_no AND e.state IN "
            "('authored','failed','passed','refuted','exhausted')) ORDER BY q.id DESC LIMIT 1",
            (run_id, fix_branch_id),
        ).fetchone()
        if queued is None:
            raise ValueError("no unresolved queued repair for this branch")
        if fix_branch_id in _superseded_branch_ids(run_id):
            raise ValueError("repair branch has been superseded")
        branch = fix_branches._get_row(conn, fix_branch_id)
        fix_branches._assert_current_failed_source_locked(
            conn, branch, source_validation_id=queued['source_validation_id'],
            expected_old_sha=queued['source_sha'],
        )
        lease = conn.execute(
            "SELECT * FROM campaign_automation_repair_event WHERE run_id=? "
            "AND fix_branch_id=? AND attempt_no=? AND state IN ('started','heartbeat') "
            "ORDER BY id DESC LIMIT 1", (run_id, fix_branch_id, queued['attempt_no']),
        ).fetchone()
        if lease is None or lease['lease_expires_at'] > _utc_timestamp():
            raise ValueError("repair execution lease has not expired")
        detail = json.loads(lease['detail_json'])
        if detail.get('retrying') is not False:
            raise ValueError("repair execution retries are not exhausted")
        boundary = int(lease['id'])
        conn.execute(
            "UPDATE campaign_automation_run SET status='validating',last_error='',"
            "updated_at=datetime('now') WHERE id=?", (run_id,),
        )
        event_id = _event(
            conn, run, status='validating', actor=principal,
            identity_source=_identity_source(), source='campaign-repair-retry',
            detail={'event': 'repair_execution_retry', 'reason': reason,
                    'repair_reset_branch_id': fix_branch_id,
                    'repair_reset_after_event_id': boundary,
                    'source_validation_id': queued['source_validation_id'],
                    'attempt_no': queued['attempt_no']},
        )
        conn.commit()
        return {'event_id': event_id, 'run_id': run_id, 'fix_branch_id': fix_branch_id,
                'repair_reset_after_event_id': boundary, 'status': 'validating'}


def retry(
    run_id: int,
    *,
    actor: str | None = None,
    source: str = "campaign-automation-cli",
) -> dict:
    from bin import campaign_loop

    principal = campaign_loop._authoritative_actor(
        actor, action="campaign automation retry"
    )
    identity_source = _identity_source()
    with dbutil.connect(immediate=True) as conn:
        run = dict(_run_row(conn, run_id))
        if run["status"] != "blocked":
            raise ValueError(f"only a blocked run can retry, not {run['status']}")
        _require_role(conn, run["campaign_id"], principal, ("owner", "editor"),
                      "campaign automation retry requires an owner or editor")
        terminal_repair = conn.execute(
            "SELECT state FROM campaign_automation_repair_event WHERE run_id=? "
            "AND state IN ('refuted','exhausted') ORDER BY id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        if terminal_repair is not None and not _nonterminal_selected_work_remains(conn, run_id):
            raise ValueError(
                "terminal repair disposition cannot be retried; start a new campaign run"
            )
        blocker = conn.execute(
            "SELECT * FROM campaign_automation_event WHERE run_id=? "
            "ORDER BY id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        if blocker is None or blocker["status"] != "blocked":
            raise RuntimeError("blocked run has no exact blocking event")
        revision_no, environment_digest = _validation_contract_binding(conn, run_id)
        target_values = _retry_target_values(run)
        values = {
            "run_id": run_id,
            "campaign_id": int(run["campaign_id"]),
            "blocked_event_id": int(blocker["id"]),
            "validation_revision_no": revision_no,
            "validation_environment_digest": environment_digest,
            "requested_by": principal,
            "identity_source": identity_source,
            "source": str(source).strip(),
            "trace_id": str(run["trace_id"]),
            **target_values,
        }
        prior = conn.execute(
            "SELECT * FROM campaign_automation_retry_request "
            "WHERE run_id=? AND blocked_event_id=?",
            (run_id, blocker["id"]),
        ).fetchone()
        if prior is not None:
            if any(prior[key] != value for key, value in values.items()):
                raise ValueError("conflicting retry request already binds this blocker")
            conn.commit()
            return _retry_request_projection(conn, int(prior["id"]))
        request_id = int(
            conn.execute(
                "INSERT INTO campaign_automation_retry_request"
                "(run_id,campaign_id,blocked_event_id,validation_revision_no,"
                "validation_environment_digest,requested_by,identity_source,source,"
                "trace_id,target_kind,target_repo_path,target_commands_json,"
                "target_environment_digest,target_environment_json,target_config_sha256) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                tuple(values.values()),
            ).lastrowid
        )
        conn.commit()
        return _retry_request_projection(conn, request_id)


def _campaign_has_other_active_run(conn, run):
    return conn.execute(
        "SELECT 1 FROM campaign_automation_run WHERE campaign_id=? AND id<>? "
        "AND status NOT IN ('complete','cancelled','ready_for_approval','blocked') LIMIT 1",
        (run['campaign_id'], run['id'])).fetchone() is not None


def _retry_repair_boundary(conn, run_id):
    fresh = conn.execute(
        "SELECT 1 FROM campaign_automation_repair_event q WHERE q.run_id=? "
        "AND q.state='queued' AND NOT EXISTS (SELECT 1 FROM campaign_automation_repair_event e "
        "WHERE e.run_id=q.run_id AND e.fix_branch_id=q.fix_branch_id "
        "AND (e.state IN ('refuted','exhausted','passed') OR "
        "(e.attempt_no=q.attempt_no AND e.state IN ('started','authored','failed')))) LIMIT 1",
        (run_id,),
    ).fetchone()
    if fresh:
        return _repair_reset_boundary(conn, run_id)
    return int(conn.execute(
        "SELECT COALESCE(MAX(id),0) AS id FROM campaign_automation_repair_event WHERE run_id=?",
        (run_id,),
    ).fetchone()['id'])


def _claim_retry_request(run_id: int | None = None) -> dict | None:
    with dbutil.connect(immediate=True) as conn:
        where = "AND request.run_id=?" if run_id is not None else ""
        params = (int(run_id),) if run_id is not None else ()
        request = conn.execute(
            "SELECT request.* FROM campaign_automation_retry_request request "
            "WHERE NOT EXISTS (SELECT 1 FROM campaign_automation_retry_event terminal "
            "WHERE terminal.request_id=request.id "
            "AND terminal.state IN ('applied','refused')) "
            "AND NOT EXISTS (SELECT 1 FROM campaign_automation_run other "
            "WHERE other.campaign_id=request.campaign_id AND other.id<>request.run_id "
            "AND other.status NOT IN ('complete','cancelled','ready_for_approval','blocked')) "
            + where
            + " ORDER BY request.id LIMIT 1",
            params,
        ).fetchone()
        if request is None:
            conn.commit()
            return None
        claimed = conn.execute(
            "SELECT 1 FROM campaign_automation_retry_event "
            "WHERE request_id=? AND state='claimed'",
            (request["id"],),
        ).fetchone()
        if claimed is None:
            conn.execute(
                "INSERT INTO campaign_automation_retry_event"
                "(request_id,state,from_revision_no,from_environment_digest,"
                "worker_actor,worker_source) VALUES (?,'claimed',?,?,?,?)",
                (
                    request["id"],
                    request["validation_revision_no"],
                    request["validation_environment_digest"],
                    WORKER_ACTOR,
                    f"worker:campaign-automation:{request['run_id']}:retry",
                ),
            )
        conn.commit()
        return _retry_request_projection(conn, int(request["id"]))


def _consume_retry_request(
    run_id: int | None = None,
    *,
    after_claim=None,
    before_commit=None,
) -> dict | None:
    """Have the trusted worker re-adopt and atomically apply one UI request."""
    request = _claim_retry_request(run_id)
    if request is None:
        return None
    if after_claim is not None:
        after_claim(request)
    with dbutil.connect(immediate=True) as conn:
        try:
            current = _retry_request_projection(conn, int(request["id"]))
            if current["state"] in ("applied", "refused"):
                conn.commit()
                return current
            run = dict(_run_row(conn, int(request["run_id"])))
            latest_event = conn.execute(
                "SELECT id FROM campaign_automation_event WHERE run_id=? "
                "ORDER BY id DESC LIMIT 1",
                (run["id"],),
            ).fetchone()
            current_binding = _validation_contract_binding(conn, int(run["id"]))
            expected_binding = (
                int(request["validation_revision_no"]),
                str(request["validation_environment_digest"]),
            )
            stale_reason = None
            target_contract = None
            try:
                target_contract = _decode_retry_target(request)
            except (ValueError, RuntimeError, KeyError, TypeError):
                stale_reason = "retry target validation contract is invalid"
            runtime_drift = _runtime_contract_drift(run)
            if stale_reason is None and runtime_drift and target_contract is None:
                stale_reason = "runtime drift retry predates target contract binding"
            elif stale_reason is None and not runtime_drift and target_contract is not None:
                stale_reason = "retry target no longer matches the blocking failure"
            elif stale_reason is None and target_contract is not None:
                try:
                    live_target = _retry_validation_target(run)
                except (ValueError, RuntimeError):
                    stale_reason = "target validation runtime is unavailable at consumption"
                else:
                    if not _same_validation_target(target_contract, live_target):
                        stale_reason = (
                            "target validation runtime changed before retry consumption"
                        )
            if run["status"] != "blocked":
                stale_reason = f"run advanced to {run['status']} before retry consumption"
            elif stale_reason is None and (latest_event is None or int(latest_event["id"]) != int(
                request["blocked_event_id"]
            )):
                stale_reason = "blocking event changed before retry consumption"
            elif stale_reason is None and current_binding != expected_binding:
                stale_reason = "validation contract changed before retry consumption"
            if stale_reason is not None:
                _retry_terminal_event_locked(
                    conn,
                    request,
                    run,
                    state="refused",
                    detail={"reason": stale_reason},
                )
                if before_commit is not None:
                    before_commit("refused")
                conn.commit()
                return _retry_request_projection(conn, int(request["id"]))

            if _campaign_has_other_active_run(conn, run):
                conn.commit()
                return _retry_request_projection(conn, int(request['id']))

            conn.execute("SAVEPOINT retry_contract_revision")
            try:
                contract_revision = _append_runtime_contract_revision(
                    conn,
                    run,
                    actor=str(request["requested_by"]),
                    identity_source=str(request["identity_source"]),
                    source=str(request["source"]),
                    candidate=target_contract,
                )
            except (ValueError, RuntimeError, sqlite3.IntegrityError) as exc:
                conn.execute("ROLLBACK TO SAVEPOINT retry_contract_revision")
                conn.execute("RELEASE SAVEPOINT retry_contract_revision")
                failure = f"{type(exc).__name__}: {exc}".encode(
                    "utf-8", errors="replace"
                )
                _retry_terminal_event_locked(
                    conn,
                    request,
                    run,
                    state="refused",
                    detail={
                        "reason_code": "runtime-contract-revision-refused",
                        "error_sha256": hashlib.sha256(failure).hexdigest(),
                    },
                )
                if before_commit is not None:
                    before_commit("refused")
                conn.commit()
                return _retry_request_projection(conn, int(request["id"]))
            else:
                conn.execute("RELEASE SAVEPOINT retry_contract_revision")

            selected = conn.execute(
                "SELECT 1 FROM campaign_automation_selection WHERE run_id=? LIMIT 1",
                (run["id"],),
            ).fetchone()
            repair_boundary = _retry_repair_boundary(conn, int(run['id']))
            from bin import lane_execution
            retried_executions = lane_execution._requeue_failed_authoring(conn, run, request)
            resume_status = "validating" if selected is not None else "queued"
            conn.execute(
                "UPDATE campaign_automation_run SET status=?,last_error='',"
                "updated_at=datetime('now') WHERE id=?",
                (resume_status, run["id"]),
            )
            run["status"] = resume_status
            _retry_terminal_event_locked(
                conn,
                request,
                run,
                state="applied",
                detail={
                    "resume_status": resume_status,
                    "repair_reset_after_event_id": repair_boundary,
                    "requeued_execution_ids": retried_executions,
                    "validation_contract_revision": contract_revision,
                },
            )
            if before_commit is not None:
                before_commit("applied")
            conn.commit()
            return _retry_request_projection(conn, int(request["id"]))
        except BaseException:
            conn.rollback()
            raise


def archive_refutation(
    run_id: int,
    *,
    dispatch_id: int,
    reason: str,
    evidence_log_sha256: str,
    actor: str | None = None,
    source: str = "campaign-automation-cli",
) -> dict:
    """Append a refusal ledger row + event for a failed false premise (work_dispatch rows are
    immutable); :mod:`bin.dispatch` then routes the retry to the human queue."""
    from bin import branch_author, campaign_loop

    principal = campaign_loop._authoritative_actor(
        actor, action="campaign refutation archive"
    )
    normalized_reason = branch_author.normalise_work_order_refusal_reason(reason)
    digest = str(evidence_log_sha256).strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("evidence_log_sha256 must be exactly 64 lowercase hex characters")
    log_path = dbutil.data_home() / "campaign-vm-logs" / digest[:2] / digest
    if not log_path.is_file() or hashlib.sha256(log_path.read_bytes()).hexdigest() != digest:
        raise ValueError("evidence_log_sha256 does not name an intact campaign VM log")

    init()
    branch_author.init()
    with dbutil.connect(immediate=True) as conn:
        run = _run_row(conn, run_id)
        _require_role(conn, run["campaign_id"], principal, ("owner", "editor"),
                      "campaign refutation archive requires an owner or editor")
        dispatch_row = conn.execute(
            "SELECT * FROM work_dispatch WHERE id=? AND domain_id=?",
            (dispatch_id, run["domain_id"]),
        ).fetchone()
        if dispatch_row is None:
            raise LookupError(
                f"no work_dispatch row {dispatch_id} belongs to campaign run {run_id}"
            )
        if dispatch_row["outcome"] != "failed":
            raise ValueError(
                f"only a failed legacy work_dispatch can be archived, not "
                f"{dispatch_row['outcome']}"
            )
        if not dispatch_row["workorder_ref"]:
            raise ValueError("legacy work_dispatch has no workorder reference")
        prior = conn.execute(
            "SELECT id FROM work_type_refusal WHERE workorder_ref=? "
            "AND detail LIKE ?",
            (
                dispatch_row["workorder_ref"],
                f"legacy failed work_dispatch {dispatch_id} archived as a refuted contract;%",
            ),
        ).fetchone()
        if prior is not None:
            raise ValueError(
                f"legacy work_dispatch {dispatch_id} already has refusal {prior['id']}"
            )
        detail = (
            f"legacy failed work_dispatch {dispatch_id} archived as a refuted contract; "
            f"evidence_log_sha256:{digest}; reason: {normalized_reason}"
        )
        cur = conn.execute(
            "INSERT INTO work_type_refusal(workorder_ref,work_type,repo_path,"
            "branch_name,disposition,detail) VALUES (?,?,?,?, 'route-to-human', ?)",
            (
                dispatch_row["workorder_ref"],
                dispatch_row["work_type"] or "(undeclared)",
                os.environ.get("CAMPAIGN_WORKER_REPO", "").strip(),
                dispatch_row["branch_name"],
                detail,
            ),
        )
        refusal_id = int(cur.lastrowid)
        event_id = _event(
            conn, run, status=run["status"], actor=principal,
            identity_source=_identity_source(), source=source,
            detail={
                "event": "legacy_refutation_archived", "dispatch_id": dispatch_id,
                "refusal_id": refusal_id, "evidence_log_sha256": digest,
                "reason": normalized_reason,
            },
        )
        conn.commit()
    return {
        "run_id": run_id,
        "dispatch_id": dispatch_id,
        "refusal_id": refusal_id,
        "event_id": event_id,
        "evidence_log_sha256": digest,
    }

def worker(poll_seconds: int = 5) -> None:
    if poll_seconds < 1 or poll_seconds > 60:
        raise ValueError("poll_seconds must be between 1 and 60")
    init()
    from bin import project_flow_pr
    if os.environ.get("CAMPAIGN_PR_PUBLISHER") != "forge":
        project_flow_pr.recover_interrupted()
    last_projection = None
    while True:
        if os.environ.get("CAMPAIGN_PR_PUBLISHER") == "forge":
            from bin import forge_publisher
            forge_publisher.prepare_once()
        else:
            project_flow_pr.work_once()
        run = work_once(initialize=False)
        if run is not None:
            projection = _canonical({
                "run_id": run["id"], "campaign": run["campaign_name"], "status": run["status"],
            })
            if projection != last_projection:
                print(projection, flush=True)
            last_projection = projection
        else:
            last_projection = None
        time.sleep(poll_seconds)

def main(argv: list[str] | None = None) -> int:
    source = ("--source", {"default": "campaign-automation-cli"})
    run_id = ("--run-id", {"type": int, "required": True})
    args = subcommands(__doc__.splitlines()[0], [
        ("init", ()),
        ("enqueue", ["--campaign",
                     ("--domain", {"help": "optional assertion; the explicit campaign link is authoritative"}),
                     ("--max-improvements", {"type": int, "default": MAX_IMPROVEMENTS}), source]),
        ("status", [("--run-id", {"type": int}), ("--campaign", {})]),
        ("work-once", [("--run-id", {"type": int})]),
        ("worker", [("--poll-seconds", {"type": int, "default": 5})]),
        ("retry", [run_id, source]),
        ("retry-repair", [run_id, ("--fix-branch-id", {"type": int, "required": True}),
                          ("--reason", {"required": True})]),
        ("archive-refutation", [run_id, ("--dispatch-id", {"type": int, "required": True}),
                                "--reason", "--evidence-log-sha256", source],
         "append evidence for a proven legacy false-premise dispatch"),
    ], dest="command").parse_args(argv)
    try:
        if args.command == "init":
            init()
            result = {"initialized": str(dbutil.data_home() / "judgements.db")}
        elif args.command == "enqueue":
            result = enqueue(
                args.campaign,
                domain=args.domain,
                max_improvements=args.max_improvements,
                source=args.source,
            )
        elif args.command == "status":
            if args.run_id:
                result = get_run(args.run_id)
            elif args.campaign:
                result = latest_for_campaign(args.campaign)
            else:
                raise ValueError("status requires --run-id or --campaign")
        elif args.command == "work-once":
            result = work_once(args.run_id)
        elif args.command == "retry":
            result = retry(args.run_id, source=args.source)
        elif args.command == "retry-repair":
            result = retry_repair(args.run_id, args.fix_branch_id, reason=args.reason)
        elif args.command == "archive-refutation":
            result = archive_refutation(
                args.run_id,
                dispatch_id=args.dispatch_id,
                reason=args.reason,
                evidence_log_sha256=args.evidence_log_sha256,
                source=args.source,
            )
        else:
            worker(args.poll_seconds)
            return 0
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except (ValueError, LookupError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
