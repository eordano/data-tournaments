import json
import sqlite3

from bin import campaign_automation as automation


def test_readonly_failure_retains_location_and_sqlite_code_without_locals(tmp_path):
    database = tmp_path / 'data.db'
    with sqlite3.connect(database) as conn:
        conn.execute('CREATE TABLE sample (id INTEGER)')
    sensitive_local = 'must-not-appear-in-diagnostics'
    with sqlite3.connect(f'file:{database}?mode=ro', uri=True) as conn:
        try:
            conn.execute('INSERT INTO sample VALUES (1)')
        except sqlite3.OperationalError as exc:
            detail = automation._failure_diagnostics(exc)
    assert detail['sqlite_errorname'] == 'SQLITE_READONLY'
    assert detail['sqlite_errorcode'] == sqlite3.SQLITE_READONLY
    assert detail['frames'][-1]['function'] == 'test_readonly_failure_retains_location_and_sqlite_code_without_locals'
    assert detail['frames'][-1]['line'] > 0
    rendered = json.dumps(detail)
    assert sensitive_local not in rendered
    assert str(tmp_path) not in rendered
    assert 'INSERT INTO' not in rendered


def test_failure_frames_are_bounded():
    def recurse(depth):
        if depth:
            return recurse(depth - 1)
        raise RuntimeError('failure')
    try:
        recurse(30)
    except RuntimeError as exc:
        detail = automation._failure_diagnostics(exc)
    assert len(detail['frames']) == 16
    assert 'sqlite_errorcode' not in detail


def test_worker_records_failure_diagnostics_in_blocking_event(monkeypatch):
    from bin import lane_execution
    monkeypatch.setattr(automation, 'get_run', lambda run_id: {'id': run_id, 'status': 'validating'})
    def fail(run):
        raise sqlite3.OperationalError('attempt to write a readonly database')
    monkeypatch.setattr(lane_execution, 'work_once', fail)
    recorded = {}
    def capture(run_id, status, **kwargs):
        recorded.update(run_id=run_id, status=status, **kwargs)
        return recorded
    monkeypatch.setattr(automation, '_set_status', capture)
    result = automation._work_once_owned(4)
    assert result['status'] == 'blocked'
    assert result['detail']['error'] == result['error']
    assert result['detail']['frames'][-1]['function'] == 'fail'
