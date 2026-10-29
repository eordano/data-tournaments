"""Keep review gate failures distinct from executed compiler and test evidence."""
import hashlib
import json

from bin import catalog, dbutil, fix_branches


def record(branch_id, *, before_record_locked=None):
    branch = fix_branches.get_branch(branch_id)
    if branch['status'] != 'validated':
        return None
    with dbutil.connect(readonly=True) as conn:
        review = conn.execute(
            'SELECT * FROM fix_branch_review WHERE fix_branch_id=? AND tested_sha=? ORDER BY id DESC LIMIT 1',
            (branch_id, branch['head_sha'])).fetchone()
        if review is None or review['decision'] != 'needs-changes':
            return None
        review = dict(review)
        prior = conn.execute(
            "SELECT id FROM fix_branch_validation WHERE fix_branch_id=? AND tested_sha=? "
            "AND green_cmd='source-review-gate' AND json_extract(environment_json,'$.review_id')=?",
            (branch_id, branch['head_sha'], review['id'])).fetchone()
        if prior is not None:
            return None
    environment = json.dumps({'kind': 'source-review-gate-v1', 'review_id': review['id'],
                              'reviewer': review['reviewer'], 'identity_source': review['identity_source']},
                             sort_keys=True, separators=(',', ':'))
    evidence = json.dumps({'kind': 'source-review-gate-v1', 'review': review,
                           'compiler_executed': False, 'tests_executed': False,
                           'meaning': 'Recorded source review requests changes; this is not a failed test.'},
                          sort_keys=True)
    digest = hashlib.sha256(evidence.encode()).hexdigest()
    catalog.cas_write(digest, evidence)

    def guard(conn):
        if before_record_locked is not None:
            before_record_locked(conn)
        latest = conn.execute(
            'SELECT id FROM fix_branch_review WHERE fix_branch_id=? AND tested_sha=? ORDER BY id DESC LIMIT 1',
            (branch_id, branch['head_sha'])).fetchone()
        if latest is None or latest['id'] != review['id']:
            raise ValueError('Source review changed before recording its gate')
        if conn.execute(
                "SELECT 1 FROM fix_branch_validation WHERE fix_branch_id=? AND tested_sha=? "
                "AND green_cmd='source-review-gate' AND json_extract(environment_json,'$.review_id')=?",
                (branch_id, branch['head_sha'], review['id'])).fetchone():
            raise ValueError('Source review gate was already recorded')

    return fix_branches.record_validation(
        branch_id, branch['head_sha'], passed=False, green_cmd='source-review-gate',
        log_digest=digest, environment_json=environment,
        environment_digest=hashlib.sha256(environment.encode()).hexdigest(),
        before_insert_locked=guard)


def pending_original_branches(run_id):
    from bin import campaign_automation, lane_execution
    with dbutil.connect(readonly=True) as conn:
        required = {'campaign_automation_dispatch', 'campaign_automation_selection', 'work_dispatch', 'campaign_automation_repair_event'}
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not required.issubset(tables):
            return []
        rows = conn.execute(
            "SELECT b.id,s.item_id,run.campaign_id FROM campaign_automation_selection s "
            "JOIN campaign_automation_run run ON run.id=s.run_id "
            "JOIN campaign_automation_dispatch d ON d.id=(SELECT MAX(n.id) FROM campaign_automation_dispatch n WHERE n.run_id=s.run_id AND n.item_id=s.item_id) "
            "JOIN work_dispatch w ON w.id=d.dispatch_id AND w.item_id=s.item_id AND w.outcome='authored' "
            "JOIN fix_branch b ON b.id=w.fix_branch_id "
            "WHERE s.run_id=? AND (b.status='validated' OR (b.status='failed' AND (SELECT v.green_cmd FROM fix_branch_validation v WHERE v.fix_branch_id=b.id AND v.tested_sha=b.head_sha ORDER BY v.id DESC LIMIT 1)='source-review-gate')) "
            "AND (SELECT r.decision FROM fix_branch_review r WHERE r.fix_branch_id=b.id AND r.tested_sha=b.head_sha ORDER BY r.id DESC LIMIT 1)='needs-changes' "
            "AND NOT EXISTS(SELECT 1 FROM campaign_automation_repair_event r WHERE r.run_id=s.run_id AND r.fix_branch_id=b.id "
            "AND (r.state IN ('refuted','exhausted') OR r.attempt_no>=? OR r.source_sha=b.head_sha))",
            (run_id, campaign_automation.MAX_REPAIR_ATTEMPTS)).fetchall()
        corrected = campaign_automation._corrected_execution_states(run_id)
        return [row['id'] for row in rows if row['item_id'] not in corrected
                and not lane_execution.dropped_reason(conn, row['campaign_id'], row['item_id'])]


def pending_branches(run_id):
    from bin import campaign_automation, lane_execution
    with dbutil.connect(readonly=True) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='campaign_lane_execution'").fetchone():
            return pending_original_branches(run_id)
        rows = conn.execute(
            "SELECT e.fix_branch_id FROM campaign_lane_execution e JOIN fix_branch b ON b.id=e.fix_branch_id "
            "WHERE e.run_id=? AND e.state='authored' AND b.status='validated' "
            "AND e.id=(SELECT MAX(n.id) FROM campaign_lane_execution n WHERE n.run_id=e.run_id AND n.origin_item_id=e.origin_item_id) "
            "AND (SELECT r.decision FROM fix_branch_review r WHERE r.fix_branch_id=b.id AND r.tested_sha=b.head_sha ORDER BY r.id DESC LIMIT 1)='needs-changes' "
            "AND NOT EXISTS(SELECT 1 FROM campaign_automation_repair_event r WHERE r.run_id=e.run_id AND r.fix_branch_id=b.id "
            "AND (r.state IN ('refuted','exhausted') OR r.attempt_no>=? OR r.source_sha=b.head_sha)) "
            "AND NOT EXISTS(SELECT 1 FROM fix_branch_validation v WHERE v.fix_branch_id=b.id AND v.tested_sha=b.head_sha AND v.green_cmd='source-review-gate')",
            (run_id, campaign_automation.MAX_REPAIR_ATTEMPTS)).fetchall()
    result = pending_original_branches(run_id)
    for row in rows:
        try:
            binding = lane_execution.repair_binding(row['fix_branch_id'], run_id=run_id)
        except ValueError:
            continue
        if binding is not None:
            result.append(row['fix_branch_id'])
    return result


def reconcile_lanes(run):
    from bin import campaign_automation
    for branch_id in pending_original_branches(run['id']):
        record(branch_id, before_record_locked=lambda conn: campaign_automation._assert_run_lease(conn, run['id']))
        validation = fix_branches.current_validation(branch_id)
        if validation and validation['green_cmd'] == 'source-review-gate':
            if campaign_automation._queue_repair(run, branch_id, {**validation, 'validation_id': validation['id']}):
                return True
    for branch_id in pending_branches(run['id']):
        if record(branch_id, before_record_locked=lambda conn: campaign_automation._assert_run_lease(conn, run['id'])) is not None:
            return True
    return False
