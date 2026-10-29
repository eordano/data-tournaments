import pytest
from bin import dbutil, rig_capabilities
from tests.test_lane_execution import correction
from tests.test_campaign_automation import automation_home
from bin import lane_execution


@pytest.fixture
def active_lane(correction):
    run, _ = correction
    lane = lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'], evidence='Source mapping', actor='alice')
    job = lane_execution.pending(run['id'])
    job['campaign_id'] = run['campaign_id']
    lane_execution._record(job, 'authoring', 'Test execution')
    return lane, job


def test_capability_is_not_stored_as_a_usable_secret(active_lane):
    lane, job = active_lane
    token = rig_capabilities.issue(lane['id'], lane['work_order']['id'])
    owner = rig_capabilities.resolve(token)
    assert owner['execution_id'] == job['id']
    with dbutil.connect(readonly=True) as conn:
        row = dict(conn.execute('SELECT * FROM campaign_rig_capability').fetchone())
    assert token not in row.values()
    with pytest.raises(ValueError):
        rig_capabilities.resolve('x' * 43)


def test_resumed_attempt_revokes_previous_vm(active_lane):
    lane, _ = active_lane
    old = rig_capabilities.issue(lane['id'], lane['work_order']['id'])
    current = rig_capabilities.issue(lane['id'], lane['work_order']['id'])
    assert rig_capabilities.resolve(current)
    with pytest.raises(ValueError, match='unknown'):
        rig_capabilities.resolve(old)


def test_completed_execution_loses_access_immediately(active_lane):
    lane, job = active_lane
    token = rig_capabilities.issue(lane['id'], lane['work_order']['id'])
    lane_execution._record(job, 'authored', 'Finished')
    with pytest.raises(ValueError, match='no longer'):
        rig_capabilities.resolve(token)
    with pytest.raises(ValueError, match='actively'):
        rig_capabilities.issue(lane['id'], lane['work_order']['id'])


def test_expired_and_revoked_capabilities_cannot_control_clients(active_lane, monkeypatch):
    lane, _ = active_lane
    token = rig_capabilities.issue(lane['id'], lane['work_order']['id'])
    now = rig_capabilities.time.time()
    monkeypatch.setattr(rig_capabilities.time, 'time', lambda: now + 3601)
    with pytest.raises(ValueError, match='Expired'):
        rig_capabilities.resolve(token)
    rig_capabilities.revoke(token)
    monkeypatch.setattr(rig_capabilities.time, 'time', lambda: now)
    with pytest.raises(ValueError, match='unknown'):
        rig_capabilities.resolve(token)


def test_long_attempt_keeps_client_access_only_while_authoring(active_lane, monkeypatch):
    lane, job = active_lane
    now = rig_capabilities.time.time()
    token = rig_capabilities.issue(lane['id'], lane['work_order']['id'], ttl_seconds=7800)
    monkeypatch.setattr(rig_capabilities.time, 'time', lambda: now + 7200)
    assert rig_capabilities.resolve(token)['execution_id'] == job['id']
    lane_execution._record(job, 'failed', 'Stopped')
    with pytest.raises(ValueError, match='no longer'):
        rig_capabilities.resolve(token)


from tests.test_lane_execution import lane_repair_candidate
from bin import campaign_automation


def _repair_identity(claim):
    return {'branch_id': claim['fix_branch_id'],
            'validation_id': claim['source_validation_id'], 'attempt': claim['attempt_no']}


def test_command_failure_revokes_rig_access_during_backoff(lane_repair_candidate, monkeypatch):
    from bin.branch_author import CommandExecutionError
    run, repo, lane, job, branch, claim = lane_repair_candidate
    token = rig_capabilities.issue(lane['id'], lane['work_order']['id'], repair=_repair_identity(claim))
    monkeypatch.setenv('CAMPAIGN_REPAIR_INFRA_BACKOFF_SECONDS', '60')
    campaign_automation._expire_repair_lease(run, claim, CommandExecutionError('agent stopped'))
    with pytest.raises(ValueError, match='no longer'):
        rig_capabilities.resolve(token)


def test_repair_capability_requires_exact_live_lease(lane_repair_candidate, monkeypatch):
    run, repo, lane, job, branch, claim = lane_repair_candidate
    args = (lane['id'], lane['work_order']['id'])
    repair = _repair_identity(claim)
    with pytest.raises(ValueError, match='actively'):
        rig_capabilities.issue(*args)
    for field in ('branch_id', 'validation_id', 'attempt'):
        with pytest.raises(ValueError, match='actively'):
            rig_capabilities.issue(*args, repair={**repair, field: repair[field] + 1})
    token = rig_capabilities.issue(*args, repair=repair)
    assert rig_capabilities.resolve(token)['execution_id'] == job['id']
    monkeypatch.setenv('CAMPAIGN_REPAIR_INFRA_BACKOFF_SECONDS', '0')
    campaign_automation._expire_repair_lease(run, claim, RuntimeError('test worker stopped'))
    with pytest.raises(ValueError, match='no longer'):
        rig_capabilities.resolve(token)
    replacement = campaign_automation._claim_repair(run)['claim']
    assert replacement['worker_lease_id'] != claim['worker_lease_id']
    # A live replacement must not revive its predecessor's capability.
    with pytest.raises(ValueError, match='no longer'):
        rig_capabilities.resolve(token)
    current = rig_capabilities.issue(*args, repair=_repair_identity(replacement))
    assert rig_capabilities.resolve(current)['execution_id'] == job['id']
    rig_capabilities.revoke(current)
    with pytest.raises(ValueError, match='unknown'):
        rig_capabilities.resolve(current)


@pytest.mark.parametrize('retired', ['dropped', 'superseded', 'expired', 'cancelled'])
def test_repair_capability_loses_access_when_contract_or_lease_ends(lane_repair_candidate, retired):
    run, repo, lane, job, branch, claim = lane_repair_candidate
    args = (lane['id'], lane['work_order']['id'])
    repair = _repair_identity(claim)
    token = rig_capabilities.issue(*args, repair=repair)
    if retired == 'dropped':
        lane_execution.drop_work_order(run['id'], 'item-1', reason='Withdrawn', actor='alice')
    elif retired == 'superseded':
        lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'],
            evidence='New contract', actor='alice')
    elif retired == 'cancelled':
        with dbutil.connect() as conn:
            conn.execute("UPDATE campaign_automation_run SET status='cancelled' WHERE id=?", (run['id'],))
    else:
        with dbutil.connect() as conn:
            campaign_automation._repair_event(conn, run, claim, state='heartbeat',
                worker_lease_id=claim['worker_lease_id'], lease_expires_at='2000-01-01 00:00:00')
    with pytest.raises(ValueError, match='no longer'):
        rig_capabilities.resolve(token)
    with pytest.raises(ValueError, match='actively'):
        rig_capabilities.issue(*args, repair=repair)


def test_rig_capability_migration_preserves_legacy_tokens(active_lane):
    lane, job = active_lane
    with dbutil.connect() as conn:
        conn.execute('CREATE TABLE campaign_rig_capability (digest TEXT PRIMARY KEY, lane_id INTEGER, work_order_id INTEGER, expires_at INTEGER)')
    token = rig_capabilities.secrets.token_urlsafe(32)
    with dbutil.connect() as conn:
        conn.execute('INSERT INTO campaign_rig_capability VALUES (?,?,?,?)',
            (rig_capabilities.hashlib.sha256(token.encode()).hexdigest(), lane['id'],
             lane['work_order']['id'], int(rig_capabilities.time.time()) + 3600))
    assert rig_capabilities.resolve(token)['execution_id'] == job['id']
    rig_capabilities.init()
    rig_capabilities.init()
    assert rig_capabilities.resolve(token)['execution_id'] == job['id']
    with dbutil.connect() as conn:
        assert conn.execute('SELECT repair_lease_id FROM campaign_rig_capability').fetchone()[0] is None
