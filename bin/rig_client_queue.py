"""Durable, capability-scoped client intents consumed by a trusted supervisor."""
from __future__ import annotations

import json
import secrets
from bin import dbutil, rig_capabilities
from bin.rig_client_policy import ClientRequest

_DDL = '''
CREATE TABLE IF NOT EXISTS campaign_rig_client (
 session_id TEXT PRIMARY KEY CHECK(length(session_id)=32),
 execution_id INTEGER NOT NULL REFERENCES campaign_lane_execution(id),
 host TEXT NOT NULL CHECK(length(host) BETWEEN 1 AND 64),
 state TEXT NOT NULL CHECK(state IN ('queued','starting','running','stopping','complete','failed','cancelled')),
 request_json TEXT NOT NULL,
 receipt_json TEXT NOT NULL DEFAULT '{}',
 log_tail TEXT NOT NULL DEFAULT '',
 error TEXT NOT NULL DEFAULT '',
 created_at TEXT NOT NULL DEFAULT (datetime('now')),
 updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS campaign_rig_one_client_per_host
 ON campaign_rig_client(host) WHERE state IN ('queued','starting','running','stopping');
'''


def init():
    rig_capabilities.init()
    with dbutil.connect() as conn:
        conn.executescript(_DDL)


def _view(row, include_logs=False):
    if row is None:
        return {'state': 'idle'}
    result = {key: row[key] for key in ('session_id', 'host', 'state', 'error', 'created_at', 'updated_at')}
    if include_logs:
        result['log'] = row['log_tail'][-16384:]
    return result


def request(token, value):
    intent = ClientRequest.parse(value)
    if intent.action in ('mcp', 'alttester'):
        raise NotImplementedError('Client interaction transport is not enabled until the owned-session supervisor is verified')
    owner = rig_capabilities.resolve(token)
    with dbutil.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute('SELECT * FROM campaign_rig_client WHERE execution_id=? AND host=? ORDER BY rowid DESC LIMIT 1',
                           (owner['execution_id'], intent.host)).fetchone()
        if intent.action == 'start':
            active = conn.execute("SELECT * FROM campaign_rig_client WHERE host=? AND state IN ('queued','starting','running','stopping')", (intent.host,)).fetchone()
            if active is not None:
                if active['execution_id'] != owner['execution_id']:
                    raise ValueError('Native host is busy with another work order')
                return _view(active)
            session = secrets.token_hex(16)
            conn.execute("INSERT INTO campaign_rig_client(session_id,execution_id,host,state,request_json) VALUES (?,?,?,'queued',?)",
                         (session, owner['execution_id'], intent.host, json.dumps(value, sort_keys=True)))
            row = conn.execute('SELECT * FROM campaign_rig_client WHERE session_id=?', (session,)).fetchone()
        elif intent.action == 'stop' and row is not None:
            if row['state'] in ('queued', 'starting', 'running'):
                state = 'cancelled' if row['state'] == 'queued' else 'stopping'
                conn.execute("UPDATE campaign_rig_client SET state=?,updated_at=datetime('now') WHERE session_id=?", (state, row['session_id']))
                row = conn.execute('SELECT * FROM campaign_rig_client WHERE session_id=?', (row['session_id'],)).fetchone()
        return _view(row, intent.action == 'logs')
