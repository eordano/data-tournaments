import json
import pytest
from bin import dbutil, source_review_gate
from tests.test_fix_branches import fb, repo, _registered, _validate_current


def test_review_gate_has_no_fabricated_test_counts_and_is_idempotent(fb, repo):
    bid = _registered(fb, repo)
    _validate_current(fb, bid)
    review = fb.record_review(bid, reviewer='changeme', decision='needs-changes', rationale='Unsafe collection access')
    vid = source_review_gate.record(bid)
    row = fb.current_validation(bid)
    assert row['id'] == vid and row['passed'] == 0
    assert row['green_cmd'] == 'source-review-gate'
    assert all(row[k] is None for k in ('red_intended', 'red_observed', 'green_total', 'green_passed', 'guard_total', 'guard_passed'))
    assert json.loads(row['environment_json'])['review_id'] == review['review_id']
    assert source_review_gate.record(bid) is None


def test_rejected_candidate_does_not_start_automatic_repair(fb, repo):
    bid = _registered(fb, repo)
    fb.record_review(bid, reviewer='changeme', decision='reject')
    assert source_review_gate.record(bid) is None


def test_changed_review_rolls_back_gate(fb, repo):
    bid = _registered(fb, repo)
    _validate_current(fb, bid)
    fb.record_review(bid, reviewer='changeme', decision='needs-changes')
    def change(conn):
        conn.execute("INSERT INTO fix_branch_review(fix_branch_id,tested_sha,reviewer,identity_source,decision,rationale) SELECT fix_branch_id,tested_sha,reviewer,identity_source,'reject','changed' FROM fix_branch_review WHERE fix_branch_id=?", (bid,))
    with pytest.raises(ValueError, match='Source review changed'):
        source_review_gate.record(bid, before_record_locked=change)
    assert fb.current_validation(bid)['passed'] == 1


def test_no_review_is_not_a_failure(fb, repo):
    bid = _registered(fb, repo)
    assert source_review_gate.record(bid) is None


def test_original_dispatch_review_recovery_respects_current_selection(monkeypatch):
    import sqlite3
    from contextlib import nullcontext
    from bin import campaign_automation, lane_execution
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript('''
    CREATE TABLE campaign_automation_run(id,campaign_id);
    CREATE TABLE campaign_automation_selection(run_id,item_id);
    CREATE TABLE campaign_automation_dispatch(id,run_id,item_id,dispatch_id);
    CREATE TABLE work_dispatch(id,item_id,outcome,fix_branch_id);
    CREATE TABLE fix_branch(id,status,head_sha);
    CREATE TABLE fix_branch_review(id,fix_branch_id,tested_sha,decision);
    CREATE TABLE fix_branch_validation(id,fix_branch_id,tested_sha,green_cmd);
    CREATE TABLE campaign_automation_repair_event(run_id,fix_branch_id,state,attempt_no,source_sha);
    INSERT INTO campaign_automation_run VALUES(4,3);
    INSERT INTO campaign_automation_selection VALUES(4,'original');
    INSERT INTO campaign_automation_dispatch VALUES(1,4,'original',36);
    INSERT INTO work_dispatch VALUES(36,'original','authored',5);
    INSERT INTO fix_branch VALUES(5,'validated','current');
    INSERT INTO fix_branch_review VALUES(2,5,'current','needs-changes');
    ''')
    monkeypatch.setattr(dbutil, 'connect', lambda **kw: nullcontext(conn))
    monkeypatch.setattr(campaign_automation, '_corrected_execution_states', lambda _: {})
    monkeypatch.setattr(lane_execution, 'dropped_reason', lambda *args: None)
    assert source_review_gate.pending_original_branches(4) == [5]
    assert source_review_gate.pending_branches(4) == [5]
    assert source_review_gate.pending_original_branches(1) == []
    conn.execute("UPDATE fix_branch SET status='failed'")
    assert source_review_gate.pending_original_branches(4) == []
    conn.execute("INSERT INTO fix_branch_validation VALUES(1,5,'current','source-review-gate')")
    assert source_review_gate.pending_original_branches(4) == [5]
    monkeypatch.setattr(campaign_automation, '_corrected_execution_states', lambda _: {'original':'authored'})
    assert source_review_gate.pending_original_branches(4) == []
    monkeypatch.setattr(campaign_automation, '_corrected_execution_states', lambda _: {})
    monkeypatch.setattr(lane_execution, 'dropped_reason', lambda *args: 'dropped')
    assert source_review_gate.pending_original_branches(4) == []
    monkeypatch.setattr(lane_execution, 'dropped_reason', lambda *args: None)
    conn.execute("INSERT INTO campaign_automation_dispatch VALUES(2,4,'original',99)")
    assert source_review_gate.pending_original_branches(4) == []
    conn.execute('DELETE FROM campaign_automation_dispatch WHERE id=2')
    conn.execute("INSERT INTO campaign_automation_repair_event VALUES(4,5,'queued',1,'current')")
    assert source_review_gate.pending_original_branches(4) == []
    conn.close()


def test_original_review_gate_queues_existing_bounded_repair(monkeypatch):
    from bin import campaign_automation
    monkeypatch.setattr(source_review_gate, 'pending_original_branches', lambda _: [5])
    records, queued = [], []
    monkeypatch.setattr(source_review_gate, 'record', lambda bid, **kw: records.append(bid))
    monkeypatch.setattr(source_review_gate.fix_branches, 'current_validation', lambda _: {
        'id': 9, 'green_cmd':'source-review-gate', 'tested_sha':'current'})
    monkeypatch.setattr(campaign_automation, '_queue_repair', lambda run, bid, validation: queued.append((run,bid,validation)) or True)
    assert source_review_gate.reconcile_lanes({'id':4}) is True
    assert records == [5]
    assert queued == [({'id':4},5,{'id':9,'validation_id':9,'green_cmd':'source-review-gate','tested_sha':'current'})]


def test_original_repair_context_is_bound_to_selected_dispatch(monkeypatch):
    import sqlite3
    from contextlib import nullcontext
    from bin import campaign_automation, fix_branches
    conn = sqlite3.connect(':memory:'); conn.row_factory = sqlite3.Row
    conn.executescript("CREATE TABLE domain(id,name); INSERT INTO domain VALUES(7,'campaign-work');")
    monkeypatch.setattr(dbutil, 'connect', lambda **kw: nullcontext(conn))
    rows = [{'id':36,'domain_id':7,'item_id':'original','fix_branch_id':5,'outcome':'authored'}]
    monkeypatch.setattr(campaign_automation, '_selected_dispatch_rows', lambda *args: rows)
    monkeypatch.setattr(fix_branches, 'get_branch', lambda _: {'workorder_ref':'original'})
    assert campaign_automation._original_repair_context({'id':4,'domain_id':7},5) == {
        'WORKORDER_DOMAIN':'campaign-work','WORKORDER_ITEM_ID':'original','WORKORDER_DISPATCH_ID':'36'}
    rows[0]['item_id'] = 'another'
    with pytest.raises(ValueError, match='identity'):
        campaign_automation._original_repair_context({'id':4,'domain_id':7},5)
    rows.clear()
    with pytest.raises(ValueError, match='one current'):
        campaign_automation._original_repair_context({'id':4,'domain_id':7},5)
    conn.close()
