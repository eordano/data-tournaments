"""Short-lived, work-order-scoped capabilities for the local Rig broker."""
from __future__ import annotations

import hashlib
import secrets
import time
from bin import dbutil

_DDL = '''CREATE TABLE IF NOT EXISTS campaign_rig_capability (
 digest TEXT PRIMARY KEY,
 lane_id INTEGER NOT NULL,
 work_order_id INTEGER NOT NULL,
 expires_at INTEGER NOT NULL,
 repair_lease_id TEXT,
 created_at TEXT NOT NULL DEFAULT (datetime('now'))
)'''


def init():
    with dbutil.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute(_DDL)
        if 'repair_lease_id' not in {row[1] for row in conn.execute('PRAGMA table_info(campaign_rig_capability)')}:
            conn.execute('ALTER TABLE campaign_rig_capability ADD COLUMN repair_lease_id TEXT')


def _active(conn, lane_id, work_order_id):
    return conn.execute(
        "SELECT e.id,e.campaign_id FROM (SELECT e.*,r.campaign_id FROM campaign_lane_execution e "
        "JOIN campaign_automation_run r ON r.id=e.run_id) e "
        "WHERE e.lane_id=? AND e.work_order_id=? AND e.state='authoring'",
        (lane_id, work_order_id),
    ).fetchone()


def _active_repair(conn, lane_id, work_order_id, *, repair=None, lease_id=None):
    row = conn.execute(
        "SELECT e.id,r.campaign_id,q.worker_lease_id,q.fix_branch_id,q.source_validation_id,q.attempt_no "
        "FROM campaign_lane_execution e JOIN campaign_automation_run r ON r.id=e.run_id "
        "JOIN fix_branch f ON f.id=e.fix_branch_id "
        "JOIN campaign_automation_repair_event q ON q.run_id=e.run_id AND q.fix_branch_id=e.fix_branch_id "
        "WHERE e.lane_id=? AND e.work_order_id=? AND e.state='authored' "
        "AND r.status NOT IN ('complete','cancelled','blocked') "
        "AND e.id=(SELECT MAX(n.id) FROM campaign_lane_execution n "
        "WHERE n.run_id=e.run_id AND n.origin_item_id=e.origin_item_id) "
        "AND q.id=(SELECT MAX(n.id) FROM campaign_automation_repair_event n "
        "WHERE n.run_id=q.run_id AND n.fix_branch_id=q.fix_branch_id) "
        "AND q.state IN ('started','heartbeat') AND q.lease_expires_at>datetime('now') "
        "AND COALESCE(json_extract(q.detail_json,'$.classification'),'') NOT IN ('infrastructure-error','command-error') "
        "AND f.head_sha=q.source_sha AND NOT EXISTS (SELECT 1 FROM campaign_loop_activity a "
        "WHERE a.campaign_id=r.campaign_id AND a.event_type='work_order_dropped' "
        "AND json_extract(a.detail_json,'$.origin_item_id')=e.origin_item_id)",
        (lane_id, work_order_id)).fetchone()
    if row is None or (lease_id is not None and row['worker_lease_id'] != lease_id):
        return None
    if repair is not None and (row['fix_branch_id'] != repair['branch_id']
            or row['source_validation_id'] != repair['validation_id']
            or row['attempt_no'] != repair['attempt']):
        return None
    return row


def issue(lane_id: int, work_order_id: int, *, ttl_seconds: int = 3600, repair=None) -> str:
    if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 86400:
        raise ValueError("Rig capability lifetime must be between 1 second and 24 hours")
    if type(lane_id) is not int or type(work_order_id) is not int or min(lane_id, work_order_id) < 1:
        raise ValueError('Rig capabilities require an exact lane and work order')
    init()
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode()).hexdigest()
    with dbutil.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        active = (_active_repair(conn, lane_id, work_order_id, repair=repair)
                  if repair is not None else _active(conn, lane_id, work_order_id))
        if active is None:
            raise ValueError('Rig access requires an actively authoring work order or its live repair lease')
        lease_id = active['worker_lease_id'] if repair is not None else None
        # A resumed attempt must not leave the previous VM authorized.
        conn.execute('DELETE FROM campaign_rig_capability WHERE lane_id=? AND work_order_id=?', (lane_id, work_order_id))
        conn.execute('INSERT INTO campaign_rig_capability(digest,lane_id,work_order_id,expires_at,repair_lease_id) VALUES (?,?,?,?,?)',
                     (digest, lane_id, work_order_id, int(time.time()) + ttl_seconds, lease_id))
    return token


def resolve(token: str) -> dict:
    if not isinstance(token, str) or len(token) != 43:
        raise ValueError('Invalid Rig capability')
    digest = hashlib.sha256(token.encode()).hexdigest()
    with dbutil.connect(readonly=True) as conn:
        row = conn.execute('SELECT * FROM campaign_rig_capability WHERE digest=?', (digest,)).fetchone()
        if row is None or row['expires_at'] <= int(time.time()):
            raise ValueError('Expired or unknown Rig capability')
        lease_id = row['repair_lease_id'] if 'repair_lease_id' in row.keys() else None
        execution = (_active_repair(conn, row['lane_id'], row['work_order_id'], lease_id=lease_id)
                     if lease_id else _active(conn, row['lane_id'], row['work_order_id']))
        if execution is None:
            raise ValueError('Work order is no longer authoring')
        return {'lane_id': row['lane_id'], 'work_order_id': row['work_order_id'],
                'execution_id': execution['id'], 'campaign_id': execution['campaign_id']}


def revoke(token: str):
    with dbutil.connect() as conn:
        conn.execute('DELETE FROM campaign_rig_capability WHERE digest=?', (hashlib.sha256(token.encode()).hexdigest(),))
