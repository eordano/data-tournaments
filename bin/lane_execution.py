"""Execute grounded revisions of ranked work through existing campaign lanes.

Priority snapshots and old dispatch attempts stay immutable. A corrected lane
has its own author contract and records its origin rather than erasing a refusal.
"""
from __future__ import annotations

import json
import hashlib
import os
import re
import subprocess
import tempfile
import urllib.request
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

from bin import dbutil, campaign_loop, branch_author, forge_config
from bin.execution_audit import scope_evidence
from bin.workorder import WorkOrder, RepoSnapshot

DDL = """
CREATE TABLE IF NOT EXISTS campaign_lane_execution (
 id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES campaign_automation_run(id),
 origin_item_id TEXT NOT NULL, lane_id INTEGER NOT NULL REFERENCES campaign_loop_lane(id),
 work_order_id INTEGER NOT NULL REFERENCES campaign_loop_work_order(id),
 state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN ('queued','authoring','authored','failed','excluded')),
 fix_branch_id INTEGER REFERENCES fix_branch(id), detail TEXT NOT NULL DEFAULT '',
 not_before TEXT NOT NULL DEFAULT '',
 created_at TEXT NOT NULL DEFAULT(datetime('now')), updated_at TEXT NOT NULL DEFAULT(datetime('now')),
 UNIQUE(work_order_id)
);
CREATE TRIGGER IF NOT EXISTS campaign_lane_execution_binding BEFORE INSERT ON campaign_lane_execution
WHEN NOT EXISTS (SELECT 1 FROM campaign_automation_selection s
 JOIN campaign_automation_run r ON r.id=s.run_id
 JOIN campaign_loop_lane l ON l.campaign_id=r.campaign_id
 JOIN campaign_loop_work_order w ON w.lane_id=l.id
 WHERE s.run_id=NEW.run_id AND s.item_id=NEW.origin_item_id
 AND l.id=NEW.lane_id AND w.id=NEW.work_order_id)
BEGIN SELECT RAISE(ABORT,'corrected execution must retain its selected origin'); END;
CREATE TRIGGER IF NOT EXISTS campaign_lane_execution_immutable_binding
BEFORE UPDATE OF run_id,origin_item_id,lane_id,work_order_id ON campaign_lane_execution
BEGIN SELECT RAISE(ABORT,'execution lineage is immutable'); END;
CREATE TRIGGER IF NOT EXISTS campaign_lane_execution_no_delete BEFORE DELETE ON campaign_lane_execution
BEGIN SELECT RAISE(ABORT,'execution history is append-only'); END;
"""


_PROVIDER_RETRY_DDL = """
CREATE TABLE IF NOT EXISTS campaign_lane_provider_retry (
 id INTEGER PRIMARY KEY,
 execution_id INTEGER NOT NULL REFERENCES campaign_lane_execution(id),
 attempt INTEGER NOT NULL CHECK(attempt BETWEEN 1 AND 3),
 diagnostic TEXT NOT NULL,
 not_before TEXT NOT NULL,
 created_at TEXT NOT NULL DEFAULT(datetime('now')),
 UNIQUE(execution_id,attempt)
);
CREATE TRIGGER IF NOT EXISTS campaign_lane_provider_retry_no_update
BEFORE UPDATE ON campaign_lane_provider_retry
BEGIN SELECT RAISE(ABORT,'provider retry evidence is append-only'); END;
CREATE TRIGGER IF NOT EXISTS campaign_lane_provider_retry_no_delete
BEFORE DELETE ON campaign_lane_provider_retry
BEGIN SELECT RAISE(ABORT,'provider retry evidence is append-only'); END;
"""


def init():
    with dbutil.connect() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='campaign_lane_execution'").fetchone():
            conn.executescript(DDL)
        conn.executescript(_PROVIDER_RETRY_DDL)


def dropped_reason(conn, campaign_id, item_id):
    row = conn.execute("""SELECT json_extract(detail_json,'$.reason') FROM campaign_loop_activity
      WHERE campaign_id=? AND event_type='work_order_dropped'
      AND json_extract(detail_json,'$.origin_item_id')=? ORDER BY id DESC LIMIT 1""",
      (campaign_id, item_id)).fetchone()
    return row[0] if row else None


def drop_work_order(run_id, item_id, *, reason, actor):
    """Retain every report/attempt and prevent further execution of selected work."""
    from bin import campaign_automation as automation
    principal = campaign_loop._authoritative_actor(actor, action='drop work order')
    if not reason.strip():
        raise ValueError('A reason is required')
    run = automation.get_run(run_id)
    init()
    with dbutil.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        campaign_loop._require_role(conn, run['campaign_id'], principal, ('owner', 'editor'), 'Only campaign editors can drop work')
        if not conn.execute('SELECT 1 FROM campaign_automation_selection WHERE run_id=? AND item_id=?', (run_id,item_id)).fetchone():
            raise ValueError('Work order must belong to the selected batch')
        if conn.execute("SELECT 1 FROM campaign_lane_execution WHERE run_id=? AND origin_item_id=? AND state IN ('queued','authoring')", (run_id,item_id)).fetchone():
            raise ValueError('Wait for the active execution before dropping work')
        prior = dropped_reason(conn, run['campaign_id'], item_id)
        if prior:
            return {'dropped': True, 'reason': prior}
        campaign_loop._insert_activity(conn,run['campaign_id'],None,principal,'work_order_dropped',
            {'origin_item_id':item_id,'reason':reason,'upstream_closed':False},
            campaign_loop._provenance({'source':'operator:drop-work-order'},actor=principal))
    return {'dropped':True,'reason':reason}


def schedule_correction(run_id, item_id, *, files, evidence, actor, investigate_first=False, implementation=False):
    from bin import campaign_automation as automation
    lock = automation._try_run_lock(run_id)
    if lock is None:
        raise ValueError('Wait for the active execution before correcting this batch')
    try:
        return _schedule_correction(run_id, item_id, files=files, evidence=evidence, actor=actor, investigate_first=investigate_first, implementation=implementation)
    finally:
        lock.close()


def _schedule_correction(run_id, item_id, *, files, evidence, actor, investigate_first=False, implementation=False):
    from bin import campaign_automation as automation, dispatch
    principal = campaign_loop._authoritative_actor(actor, action='correct execution scope')
    if not evidence.strip():
        raise ValueError('Repository evidence is required for a corrected scope')
    run = automation.get_run(run_id)
    with dbutil.connect(readonly=True) as conn:
        campaign_loop._require_role(conn, run['campaign_id'], principal, ('owner', 'editor'), 'Only campaign editors can correct execution scope')
        if dropped_reason(conn, run['campaign_id'], item_id):
            raise ValueError('Work order was dropped from execution')
    entries = automation._selected_entries(run, dispatch)
    entry = next((e for e in entries if e.item_id == item_id), None)
    if entry is None:
        raise ValueError('Work order is not in this bounded execution batch')
    settings = automation._validation_settings(run)
    init()
    with dbutil.connect(readonly=True) as conn:
        if conn.execute("SELECT 1 FROM campaign_lane_execution WHERE run_id=? AND origin_item_id=? AND state IN ('queued','authoring')", (run_id,item_id)).fetchone():
            raise ValueError('This work order already has a pending corrected execution')
    with dbutil.connect(readonly=True) as conn:
        camp = conn.execute('SELECT * FROM campaign WHERE id=?', (run['campaign_id'],)).fetchone()
        count = conn.execute('SELECT COUNT(*) FROM campaign_loop_lane WHERE campaign_id=? AND lane_key LIKE ?',
                             (camp['id'], f'corrected-{item_id}-%')).fetchone()[0]
    base = settings['environment'].get('source_revision') or camp['base_commit']
    paths = subprocess.check_output(['git', '-C', settings['repo_path'], 'ls-tree', '-rz', '--name-only', base]).decode().split('\0')
    wo = WorkOrder(**entry.payload['work_order'])
    original_work_type = wo.work_type
    if implementation:
        if investigate_first:
            raise ValueError('Choose investigation or implementation, not both')
        if not files:
            raise ValueError('Implementation requires repository-grounded write scope')
        wo.work_type = 'bug-fix' if wo.work_type == 'investigation' else wo.work_type
        wo.plan += '\nImplementation continuation: use retained investigation evidence to resolve the original acceptance criteria. An investigation report alone is not completion. Reproduce, implement the minimal fix, and add/run relevant regression checks; explicitly report any unmet criterion.'
    if investigate_first:
        if files:
            raise ValueError('Investigation-first execution must have an empty write scope')
        wo.work_type = 'investigation'
        wo.plan += '\nFirst establish reproduction and the owning repository. Report evidence and proposed follow-up; do not implement or claim the original fix is complete.'
    grounding = scope_evidence(files, [p for p in paths if p])
    if wo.work_type == 'investigation':
        if files:
            raise ValueError('Investigations must have an empty write scope')
        grounding = {'state':'read-only', 'rules':[]}
    elif grounding['state'] != 'grounded':
        raise ValueError('Corrected write scope must match the pinned repository: '+json.dumps(grounding))
    wo.files = files
    wo.standing = entry.standing
    wo.repos = [RepoSnapshot(root=settings['repo_path'], base_commit=base)]
    wo.plan += '\n\nRepository-grounded execution clarification:\n'+evidence
    provenance = {'source': 'operator:execution-scope-recovery', 'origin_item_id': item_id,
                  'origin_run_id': run_id, 'origin_dispatch_key': entry.key,
                  'repository_commit': base, 'scope_evidence': grounding, 'reason': evidence,
                  'original_work_type': original_work_type, 'investigate_first': bool(investigate_first), 'implementation': bool(implementation)}
    lane = campaign_loop.schedule_work_order(run['campaign_name'], f'corrected-{item_id}-{count+1}', wo,
             actor=principal, assignee=principal, provenance=provenance,
             min_points=entry.standing.points, min_played=entry.standing.played)
    init()
    with dbutil.connect() as conn:
        conn.execute('INSERT INTO campaign_lane_execution(run_id,origin_item_id,lane_id,work_order_id) VALUES (?,?,?,?)',
                     (run_id, item_id, lane['id'], lane['work_order']['id']))
    return lane


def recover_failed_candidate(run_id, branch_id, *, actor):
    from bin import campaign_automation as automation
    principal = campaign_loop._authoritative_actor(actor, action='recover failed candidate')
    lock = automation._try_run_lock(run_id)
    if lock is None:
        raise ValueError('Wait for the active execution before recovering a candidate')
    try:
        run = automation.get_run(run_id)
        if run['status'] in ('complete', 'cancelled'):
            raise ValueError('Terminal campaigns cannot resume candidate repair')
        with dbutil.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            campaign_loop._require_role(conn, run['campaign_id'], principal, ('owner', 'editor'),
                                        'Only campaign editors can recover candidates')
            row = conn.execute(
                'SELECT e.*,l.source_pin,w.work_order_json,f.base_sha,f.head_sha,f.workorder_ref,f.status AS branch_status '
                'FROM campaign_lane_execution e JOIN campaign_loop_lane l ON l.id=e.lane_id '
                'JOIN campaign_loop_work_order w ON w.id=e.work_order_id AND w.lane_id=l.id '
                'JOIN fix_branch f ON f.id=e.fix_branch_id '
                'JOIN campaign_automation_selection s ON s.run_id=e.run_id AND s.item_id=e.origin_item_id '
                'WHERE e.run_id=? AND e.fix_branch_id=? AND e.id=(SELECT MAX(n.id) '
                'FROM campaign_lane_execution n WHERE n.run_id=e.run_id AND n.origin_item_id=e.origin_item_id)',
                (run_id, branch_id)).fetchone()
            if (row is None or row['state'] != 'failed' or row['branch_status'] != 'failed'
                    or row['base_sha'] != row['source_pin']
                    or row['workorder_ref'] not in (f"lane-{row['lane_id']}-work-{row['work_order_id']}",
                                                    f"unresolved-ref:lane-{row['lane_id']}-work-{row['work_order_id']}")
                    or dropped_reason(conn, run['campaign_id'], row['origin_item_id'])):
                raise ValueError('No current failed candidate with an exact selected lane contract')
            if conn.execute('SELECT 1 FROM campaign_automation_repair_event WHERE fix_branch_id=?',
                            (branch_id,)).fetchone():
                raise ValueError('Existing bounded repair history must not be reset')
            validation = conn.execute('SELECT * FROM fix_branch_validation WHERE fix_branch_id=? '
                                      'AND tested_sha=? ORDER BY id DESC LIMIT 1',
                                      (branch_id, row['head_sha'])).fetchone()
            if validation is None or validation['passed'] or not validation['log_digest']:
                raise ValueError('Exact failed validation evidence is required')
            detail = {'execution_id': row['id'], 'fix_branch_id': branch_id,
                      'tested_sha': row['head_sha'], 'validation_id': validation['id'],
                      'prior_detail': row['detail'], 'origin_item_id': row['origin_item_id']}
            campaign_loop._insert_activity(conn, run['campaign_id'], row['lane_id'], principal,
                'candidate_recovery_requested', detail,
                json.dumps({'actor': principal, 'source': 'operator:legacy-candidate-recovery'}))
            conn.execute("UPDATE campaign_lane_execution SET state='authored',detail=?,updated_at=datetime('now') WHERE id=?",
                         ('Retained failed candidate restored to bounded validation/repair queue.', row['id']))
            return detail
    finally:
        lock.close()


def pending(run_id):
    with dbutil.connect(readonly=True) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='campaign_lane_execution'").fetchone():
            return None
        rows = conn.execute("SELECT e.*,b.status AS branch_status,l.lane_key,c.name AS campaign_name FROM campaign_lane_execution e "
                           "JOIN campaign_loop_lane l ON l.id=e.lane_id JOIN campaign c ON c.id=l.campaign_id "
                           "LEFT JOIN fix_branch b ON b.id=e.fix_branch_id "
                           "JOIN campaign_automation_selection s ON s.run_id=e.run_id AND s.item_id=e.origin_item_id "
                           "WHERE e.run_id=? AND e.id=(SELECT MAX(n.id) FROM campaign_lane_execution n "
                           "WHERE n.run_id=e.run_id AND n.origin_item_id=e.origin_item_id) "
                           "AND (e.state IN ('queued','authoring') OR (e.state='authored' AND (b.status='registered' OR (b.status='stale' AND EXISTS (SELECT 1 FROM campaign_automation_repair_event repaired WHERE repaired.run_id=e.run_id AND repaired.fix_branch_id=b.id AND repaired.state='authored' AND repaired.result_sha=b.head_sha)) OR (b.status='failed' "
                           "AND EXISTS (SELECT 1 FROM fix_branch_validation v WHERE v.fix_branch_id=b.id AND v.tested_sha=b.head_sha AND v.passed=0) "
                           "AND NOT EXISTS (SELECT 1 FROM campaign_automation_repair_event a WHERE a.run_id=e.run_id AND a.fix_branch_id=b.id "
                           "AND (a.source_sha=b.head_sha OR (a.result_sha=b.head_sha AND NOT EXISTS (SELECT 1 FROM fix_branch_validation gate WHERE gate.fix_branch_id=b.id AND gate.tested_sha=b.head_sha AND gate.green_cmd='source-review-gate' AND gate.id=(SELECT MAX(latest.id) FROM fix_branch_validation latest WHERE latest.fix_branch_id=b.id))))))))) "
                           "AND e.not_before <= datetime('now') ORDER BY CASE WHEN e.state='authored' THEN 0 ELSE 1 END,s.standing_rank,e.id", (run_id,)).fetchall()
        for row in rows:
            if (row['state'] != 'authored' or row['branch_status'] == 'failed'
                    or (row['branch_status'] == 'stale' and _checks_missing(conn, row['fix_branch_id']))
                    or _checks_ready(conn, row['fix_branch_id'])):
                return dict(row)
        return None


def _checks_missing(conn, branch_id):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='unity_validation_job'").fetchone():
        return True
    return conn.execute(
        "SELECT count(DISTINCT j.platform) FROM unity_validation_job j "
        "JOIN fix_branch b ON b.id=j.fix_branch_id WHERE b.id=? AND j.head_sha=b.head_sha",
        (branch_id,)).fetchone()[0] < 2


def _checks_ready(conn, branch_id):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='unity_validation_job'").fetchone():
        return False
    jobs = conn.execute("SELECT j.state FROM unity_validation_job j JOIN fix_branch b ON b.id=j.fix_branch_id "
                        "WHERE b.id=? AND j.head_sha=b.head_sha AND j.id IN "
                        "(SELECT MAX(id) FROM unity_validation_job WHERE fix_branch_id=b.id AND head_sha=b.head_sha GROUP BY platform)",
                        (branch_id,)).fetchall()
    return len(jobs) == 2 and all(job['state'] not in ('queued', 'running') for job in jobs)


def _native_check_blockers(conn, branch_id, environment_digest):
    """Read current infrastructure failures without silently enqueueing retries."""
    return [dict(row) for row in conn.execute(
        "SELECT j.platform,j.error FROM unity_validation_job j "
        "JOIN fix_branch b ON b.id=j.fix_branch_id "
        "WHERE b.id=? AND j.head_sha=b.head_sha AND j.environment_digest=? "
        "AND j.state='blocked' AND j.id IN "
        "(SELECT MAX(id) FROM unity_validation_job WHERE fix_branch_id=b.id "
        "AND head_sha=b.head_sha AND environment_digest=? GROUP BY platform)",
        (branch_id, environment_digest, environment_digest))]


def repair_binding(branch_id, *, run_id=None):
    """Resolve only the latest, still-authorized lane owning this candidate."""
    with dbutil.connect(readonly=True) as conn:
        row = conn.execute(
            "SELECT e.*,l.campaign_id,l.source_pin,w.work_order_json,f.base_sha,f.workorder_ref "
            "FROM campaign_lane_execution e "
            "JOIN campaign_loop_lane l ON l.id=e.lane_id "
            "JOIN campaign_loop_work_order w ON w.id=e.work_order_id AND w.lane_id=l.id "
            "JOIN fix_branch f ON f.id=e.fix_branch_id WHERE e.fix_branch_id=? "
            "ORDER BY e.id DESC LIMIT 1", (branch_id,)).fetchone()
        if row is None:
            return None
        row = dict(row)
        latest = conn.execute(
            "SELECT MAX(id) FROM campaign_lane_execution WHERE run_id=? AND origin_item_id=?",
            (row['run_id'], row['origin_item_id'])).fetchone()[0]
        ref = f"lane-{row['lane_id']}-work-{row['work_order_id']}"
        if (row['state'] != 'authored' or row['id'] != latest
                or (run_id is not None and row['run_id'] != run_id)
                or row['base_sha'] != row['source_pin']
                or row['workorder_ref'] not in (ref, 'unresolved-ref:'+ref)
                or dropped_reason(conn, row['campaign_id'], row['origin_item_id'])):
            raise ValueError('Repair candidate no longer belongs to an active exact lane contract')
        return row


def payload(lane_id, work_order_id, *, repair=None):
    with dbutil.connect(readonly=True) as conn:
        row = conn.execute("SELECT w.work_order_json,e.state FROM campaign_loop_work_order w "
                           "JOIN campaign_lane_execution e ON e.work_order_id=w.id "
                           "WHERE w.id=? AND w.lane_id=?", (work_order_id,lane_id)).fetchone()
    if repair is not None:
        binding = repair_binding(repair['branch_id'])
        if (binding is None or binding['lane_id'] != lane_id
                or binding['work_order_id'] != work_order_id):
            raise ValueError('Repair does not belong to this exact lane contract')
    elif row is None or row['state'] != 'authoring':
        raise ValueError('No active exact lane execution contract')
    wo = json.loads(row['work_order_json'])
    result = {'kind':'work-order', 'title':wo['title'], 'work_order':wo, 'source_ref':wo['source_ref']}
    if re.fullmatch(r"campaign:(.+)/finding/github-([0-9]+)", wo['source_ref']):
        issue = _original_issue(wo)
        body = (issue.get('body') or '').encode('utf-8')
        result['source_evidence'] = {'trust':'untrusted issue report', 'url':issue['html_url'],
            'title':issue['title'], 'body':body[:16384].decode('utf-8', errors='ignore'),
            'truncated':len(body)>16384, 'snapshot_state':issue['state']}
    return result


def _requeue_failed_authoring(conn, run, request):
    """Apply an explicit batch retry without creating new work orders or judgments."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='campaign_lane_execution'").fetchone():
        return []
    rows = conn.execute(
        "SELECT e.* FROM campaign_lane_execution e WHERE e.run_id=? "
        "AND e.state='failed' AND e.fix_branch_id IS NULL AND e.id=("
        "SELECT MAX(latest.id) FROM campaign_lane_execution latest "
        "WHERE latest.run_id=e.run_id AND latest.origin_item_id=e.origin_item_id)",
        (run['id'],)).fetchall()
    retried = []
    for row in rows:
        if dropped_reason(conn, run['campaign_id'], row['origin_item_id']):
            continue
        ref = f"lane-{row['lane_id']}-work-{row['work_order_id']}"
        candidate = conn.execute("SELECT id FROM fix_branch WHERE workorder_ref IN (?,?) ORDER BY id DESC LIMIT 1",
                                 (ref, 'unresolved-ref:'+ref)).fetchone()
        if candidate:
            message = f"Registered candidate #{candidate['id']} requires execution reconciliation before authoring retry."
            campaign_loop._insert_activity(conn, run['campaign_id'], row['lane_id'],
                request['requested_by'], 'execution_retry_requires_reconciliation',
                {'execution_id': row['id'], 'retry_request_id': request['id'],
                 'fix_branch_id': candidate['id'], 'message': message},
                json.dumps({'actor': request['requested_by'], 'source': request['source']}))
            conn.execute("UPDATE campaign_lane_execution SET detail=?,updated_at=datetime('now') WHERE id=?",
                         (message, row['id']))
            continue
        detail = {'execution_id': row['id'], 'retry_request_id': request['id'],
                  'previous_failure_sha256': hashlib.sha256(row['detail'].encode()).hexdigest(),
                  'message': 'Explicit campaign retry queued the same work order; previous failure evidence is retained.'}
        campaign_loop._insert_activity(conn, run['campaign_id'], row['lane_id'],
            request['requested_by'], 'execution_retry_requested', detail,
            json.dumps({'actor': request['requested_by'], 'source': request['source'],
                        'origin_item_id': row['origin_item_id']}))
        conn.execute("UPDATE campaign_lane_execution SET state='queued',detail=?,not_before='',"
                     "updated_at=datetime('now') WHERE id=?", (detail['message'], row['id']))
        retried.append(row['id'])
    return retried


def _author_attempt_branch(conn, run, job, revision):
    name = f"campaign/{run['campaign_name']}/lane-{job['lane_id']}-r{revision}"
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='campaign_automation_retry_event'").fetchone():
        return name
    retry = conn.execute(
        "SELECT r.id FROM campaign_automation_retry_request r "
        "JOIN campaign_automation_retry_event e ON e.request_id=r.id "
        "WHERE r.run_id=? AND e.state='applied' AND EXISTS "
        "(SELECT 1 FROM json_each(e.detail_json,'$.requeued_execution_ids') ids WHERE ids.value=?) "
        "ORDER BY r.id DESC LIMIT 1", (run['id'], job['id'])).fetchone()
    return name + (f"-retry-{retry['id']}" if retry else '')


def _record(job, state, detail, branch_id=None, *, not_before=''):
    from bin import campaign_automation as automation
    with dbutil.connect() as conn:
        automation._assert_run_lease(conn, int(job['run_id']))
        campaign_loop._insert_activity(conn, job['campaign_id'], job['lane_id'], 'saturn-campaign-worker',
                'execution_'+state, {'message':detail, 'execution_id':job['id'], 'fix_branch_id':branch_id},
                json.dumps({'actor':'saturn-campaign-worker','source':'systemd:campaign-worker',
                            'origin_item_id':job['origin_item_id']}))
        conn.execute("UPDATE campaign_lane_execution SET state=?,detail=?,fix_branch_id=COALESCE(?,fix_branch_id),not_before=?,updated_at=datetime('now') WHERE id=?",
                     (state,detail,branch_id,not_before,job['id']))


def _original_issue(wo):
    match = re.fullmatch(r"campaign:(.+)/finding/github-([0-9]+)", wo['source_ref'])
    if not match:
        raise ValueError('Corrected execution requires a traceable GitHub report')
    campaign, number = match.groups()
    with dbutil.connect(readonly=True) as conn:
        snapshots = conn.execute("SELECT s.content_json FROM campaign_source_snapshot s JOIN campaign c ON c.id=s.campaign_id WHERE c.name=?", (campaign,)).fetchall()
    for row in snapshots:
        source = json.loads(row[0])
        if source.get('kind') == 'issues':
            issue = json.loads(source['content'])
            if str(issue.get('number')) == number:
                return issue
    raise ValueError('Original issue report is missing')


class _NoIssueRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("Forge issue redirects are forbidden; GitHub fallback is disabled")


def _recheck_issue(wo):
    issue = _original_issue(wo)
    url = issue['html_url']
    number = str(issue['number'])
    link = re.fullmatch(r'https://github.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/issues/([0-9]+)', url or '')
    if not link or link.group(3) != number:
        raise ValueError('Original issue URL is missing or invalid')
    mirror_url = forge_config.origin()+'/'+link.group(1)+'/'+link.group(2)+'/issues/'+number
    request = urllib.request.Request('http://127.0.0.1:18446/api/v1/repos/'+link.group(1)+'/'+link.group(2)+'/issues/'+number,
            headers={'Accept':'application/json','User-Agent':'workflows-execution-recovery'})
    with urllib.request.build_opener(_NoIssueRedirect()).open(request, timeout=30) as response:
        current = json.load(response)
    if current.get('html_url') != mirror_url or current.get('state') not in ('open','closed'):
        raise ValueError('Upstream issue identity/status could not be verified')
    return {'url':url,'mirror_url':mirror_url,'status_source':forge_config.host(),'state':current['state'],'checked_at':dbutil.now_iso()}


def _failure_summary(exc):
    text = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', str(exc))
    diagnostics = [line.strip() for line in text.splitlines()
                   if line.startswith(('microVM ', 'campaign run budget exhausted', 'invalid campaign refusal result:'))]
    if diagnostics:
        return type(exc).__name__+': '+diagnostics[-1][:1200]
    return type(exc).__name__+': '+(text.splitlines() or ['No diagnostic supplied'])[0][:1200]


def _defer_provider_restart(job, diagnostic):
    """Bounded durable retries for a confirmed model-service outage, never turns."""
    if not re.match(
        r'^AuthoringError: microVM agent reported failure despite exit 0(?: after [1-9][0-9]* VM attempts)?: '
        r'API call failed after [1-9][0-9]* (?:retries|attempts): HTTP 503:',
        diagnostic,
    ):
        return False
    from bin import campaign_automation as automation
    init()
    with dbutil.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        automation._assert_run_lease(conn, job['run_id'])
        attempt = conn.execute('SELECT COUNT(*) FROM campaign_lane_provider_retry WHERE execution_id=?', (job['id'],)).fetchone()[0] + 1
        if attempt > 3:
            return False
        delay = 60 * (2 ** (attempt - 1))
        deadline = datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() + delay, timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        conn.execute('INSERT INTO campaign_lane_provider_retry(execution_id,attempt,diagnostic,not_before) VALUES (?,?,?,?)',
                     (job['id'], attempt, diagnostic, deadline))
        message = f'Model provider unavailable; delayed retry {attempt}/3 after {deadline} UTC. '+diagnostic
        campaign_loop._insert_activity(conn, job['campaign_id'], job['lane_id'], 'saturn-campaign-worker',
                'execution_queued', {'message': message, 'execution_id': job['id'], 'provider_retry': attempt},
                json.dumps({'actor': 'saturn-campaign-worker', 'source': 'systemd:campaign-worker',
                            'origin_item_id': job['origin_item_id']}))
        conn.execute("UPDATE campaign_lane_execution SET state='queued',detail=?,not_before=?,updated_at=datetime('now') WHERE id=?",
                     (message, deadline, job['id']))
    return True


def _investigate(settings, lane, job, config):
    """Run the existing agent bridge without requiring or publishing a patch."""
    from bin import investigation_report, campaign_vm_agent
    ref = f"lane-{job['lane_id']}-work-{job['work_order_id']}"
    repo = settings['repo_path']
    base = branch_author._git(repo, 'rev-parse', lane['source_pin']+'^{commit}')
    root = dbutil.data_home() / 'investigation-worktrees'
    root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        worktree = Path(temporary) / 'worktree'
        branch_author._git(repo, 'worktree', 'add', '--detach', str(worktree), base)
        try:
            if (worktree / investigation_report.FILENAME).exists() or (worktree / investigation_report.FILENAME).is_symlink():
                raise ValueError("Reserved investigation report path already exists")
            control = branch_author._capture_worktree_git(worktree, repo)
            branch_author.CommandBackend(config).apply(worktree, {
                'workorder_ref':ref, 'base_sha':base,
                'branch_name':f"investigation/{ref}",
                'author_context':{'WORKORDER_LANE_ID':str(job['lane_id']),
                                  'WORKORDER_LANE_WORK_ID':str(job['work_order_id'])}})
            report = investigation_report.take(worktree)
            if branch_author._worktree_git(control, 'rev-parse', 'HEAD') != base or branch_author._worktree_git(
                    control, 'status', '--porcelain=v1', '--untracked-files=all'):
                raise ValueError('Investigation changed its checkout; no finding accepted')
            logs = dbutil.data_home() / 'campaign-vm-logs'
            index = json.loads((logs/'latest'/hashlib.sha256(ref.encode()).hexdigest()).read_text())
            digest = index.get('digest', '')
            if index.get('item_id') != ref or not re.fullmatch('[0-9a-f]{64}', digest):
                raise ValueError('Investigation transcript identity is invalid')
            if hashlib.sha256((logs/digest[:2]/digest).read_bytes()).hexdigest() != digest:
                raise ValueError('Investigation transcript digest does not match')
            report_digest = campaign_vm_agent._store_log(ref+"-report", json.dumps(report, ensure_ascii=False, sort_keys=True))
            investigation_report.publish(report, report_digest)
            return digest, report_digest
        finally:
            branch_author._cleanup_author_worktree(repo, worktree)


def work_once(run):
    from bin import campaign_automation as automation
    job = pending(run['id'])
    if job is None:
        from bin import source_review_gate
        if not source_review_gate.reconcile_lanes(run):
            return False
        job = pending(run['id'])
        if job is None:
            return True
    job['campaign_id'] = run['campaign_id']
    with dbutil.connect(readonly=True) as conn:
        reason = dropped_reason(conn, run['campaign_id'], job['origin_item_id'])
    if reason:
        _record(job, 'excluded', 'Dropped from execution: '+reason)
        return True
    settings = automation._validation_settings(run)
    lane = campaign_loop.get_lane(job['campaign_name'], job['lane_key'])
    if job['state'] == 'authored':
        from bin import unity_validation, fix_branches
        try:
            with dbutil.connect(readonly=True) as conn:
                missing = job['branch_status'] == 'stale' and _checks_missing(conn, job['fix_branch_id'])
            if missing:
                unity_validation.enqueue(fix_branches.get_branch(job['fix_branch_id']), settings['environment_digest'])
                _record(job, 'authored', 'Repaired candidate queued for native checks after worker restart.', job['fix_branch_id'])
                return True
            with dbutil.connect(readonly=True) as conn:
                blockers = _native_check_blockers(conn, job['fix_branch_id'], settings['environment_digest'])
            if blockers:
                raise RuntimeError('Unity pool infrastructure blocked; restore the worker and explicitly retry checks: '
                                   + '; '.join(f"{b['platform']}: {b['error']}" for b in blockers))
            if job['branch_status'] == 'failed':
                current = fix_branches.current_validation(job['fix_branch_id'])
                if current is None or current['passed']:
                    raise RuntimeError('Failed candidate has no exact failed validation')
                result = {**current, 'validation_id': current['id'], 'status': 'failed'}
            else:
                result = unity_validation.validate(job['fix_branch_id'], commands=settings['commands'],
                    environment=settings['environment'],
                    before_record_locked=lambda conn: automation._assert_run_lease(conn, int(run['id'])))
            repair_state = automation._finish_authored_repair(run, job['fix_branch_id'], result)
            if result['status'] == 'failed' and repair_state is None:
                automation._queue_repair(run, job['fix_branch_id'], result)
            summary = {key: result[key] for key in ('validation_id', 'tested_sha', 'status', 'log_digest')}
            label = ('Source review gate recorded (no compiler or test execution): '
                     if result.get('green_cmd') == 'source-review-gate'
                     else 'Native Unity compiler checks recorded (no behavioral-test claim): ')
            _record(job, 'authored', label+json.dumps(summary), job['fix_branch_id'])
        except automation.RunLeaseLost:
            raise
        except (RuntimeError, ValueError, OSError) as exc:
            _record(job, 'failed', 'Validation infrastructure: '+str(exc), job['fix_branch_id'])
        return True
    _record(job, 'authoring', 'Executing corrected scope; original priority and failed attempts are preserved.')
    try:
        wo = payload(job['lane_id'],job['work_order_id'])['work_order']
        upstream = _recheck_issue(wo)
        _record(job, 'authoring', 'Upstream status rechecked: '+json.dumps(upstream))
        if upstream['state'] == 'closed':
            _record(job, 'excluded', 'Upstream issue is already closed: '+upstream['url'])
            return True
        if lane['status'] == 'queued':
            campaign_loop.start_lane(job['campaign_name'],job['lane_key'],actor=os.environ['DT_OPERATOR'],
                                     provenance={'source':'systemd:campaign-worker'})
        config = automation._backend_config(branch_author, settings)
        # A new lane is a new author contract; old in-flight program pins must
        # not send a lane task to a bridge that cannot read lane contracts.
        config['argv'][-1] = str(Path(__file__).with_name('campaign_vm_agent.py'))
        if wo['work_type'] == 'investigation':
            digest, report_digest = _investigate(settings, lane, job, config)
            _record(job, 'authored', 'Investigation recorded; implementation remains pending. No code change or verified fix is claimed. Report sha256:'+report_digest+'; Transcript sha256:'+digest)
            return True
        with dbutil.connect(readonly=True) as conn:
            attempt_branch = _author_attempt_branch(conn, run, job, lane['work_order']['revision'])
        result = branch_author.author_branch(settings['repo_path'], base_ref=lane['source_pin'],
            branch_name=attempt_branch,
            backend='command', backend_config=config, workorder_files=wo['files'],
            workorder_ref=f"lane-{job['lane_id']}-work-{job['work_order_id']}", work_type=wo['work_type'],
            allow_unresolved=True, author_context={'WORKORDER_LANE_ID':str(job['lane_id']),
                                                 'WORKORDER_LANE_WORK_ID':str(job['work_order_id'])})
        _record(job,'authored','Candidate authored; checks and review are still required.',result['fix_branch_id'])
        if settings['environment'].get('kind') == 'unity-native-v1':
            from bin import unity_validation, fix_branches
            unity_validation.enqueue(fix_branches.get_branch(result['fix_branch_id']), settings['environment_digest'])
    except urllib.error.HTTPError as exc:
        if exc.code == 429 or (exc.code == 403 and exc.headers.get('X-RateLimit-Remaining') == '0'):
            now = datetime.now(timezone.utc).timestamp()
            try:
                retry_at = max(now + 60, float(exc.headers.get('X-RateLimit-Reset', now + 300)) + 5)
            except (TypeError, ValueError):
                retry_at = now + 300
            deadline = datetime.fromtimestamp(retry_at, timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
            _record(job, 'queued', 'GitHub rate limit; status verification will retry after '+deadline+' UTC. No agent was started.', not_before=deadline)
        else:
            _record(job, 'failed', f'Upstream status check failed: HTTP {exc.code}')
    except automation.RunLeaseLost:
        raise
    except (RuntimeError, ValueError, OSError) as exc:
        diagnostic = _failure_summary(exc)
        if not _defer_provider_restart(job, diagnostic):
            _record(job,'failed',diagnostic)
    return True
