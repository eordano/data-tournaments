import hashlib
import json
import urllib.error
import pytest

from bin import branch_author, campaign_automation, dbutil, lane_execution
from tests.test_campaign_automation import automation_home, _entry
from tests.test_fix_branches import _make_repo, _git


def _assert_real_lane(kwargs):
    # The bridge must resolve precisely this active immutable lane revision.
    ctx = kwargs['author_context']
    assert lane_execution.payload(int(ctx['WORKORDER_LANE_ID']), int(ctx['WORKORDER_LANE_WORK_ID']))['work_order']['files'] == ['Real.cs']


def _fixture_author(monkeypatch, content, check=None):
    real_author = branch_author.author_branch
    def author(path, **kwargs):
        if check:
            check(kwargs)
        kwargs.update(backend='fixture', backend_config={'files': {'Real.cs': content}})
        return real_author(path, **kwargs)
    monkeypatch.setattr(branch_author, 'author_branch', author)
    monkeypatch.setattr(campaign_automation, '_backend_config', lambda *a: {'argv': ['unused']})


def test_failure_summary_retains_provider_cause_and_log_reference_without_boot_output():
    exc = branch_author.AuthoringError('command backend exited 70: long argv\n'+('VM boot output\n'*1000)+
        'microVM agent reported failure despite exit 0: HTTP 503 authentication unavailable; log sha256:abc')
    summary = lane_execution._failure_summary(exc)
    assert 'HTTP 503 authentication unavailable' in summary
    assert 'log sha256:abc' in summary
    assert 'VM boot' not in summary


def test_failure_summary_reports_turn_limit_without_changing_it():
    exc = branch_author.AuthoringError('command backend exited 70: argv\nVM boot output\n'
        'microVM agent did not finish: Iteration budget reached (60/60); log sha256:abc')
    summary = lane_execution._failure_summary(exc)
    assert 'Iteration budget reached (60/60)' in summary
    assert 'log sha256:abc' in summary
    assert 'argv' not in summary


def test_original_issue_evidence_remains_untrusted_and_bounded(correction, monkeypatch):
    run, _ = correction
    from bin import dispatch
    original = campaign_automation._selected_entries(run, dispatch)[0]
    original.payload['work_order']['source_ref'] = 'campaign:js-sdk-improvements/finding/github-1'
    monkeypatch.setattr(campaign_automation, '_selected_entries', lambda *a: [original])
    lane = lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'], evidence='Source mapping', actor='alice')
    job = lane_execution.pending(run['id'])
    job['campaign_id'] = run['campaign_id']
    lane_execution._record(job, 'authoring', 'Test execution')
    monkeypatch.setattr(lane_execution, '_original_issue', lambda wo: {
        'html_url':'https://github.com/example/repo/issues/1', 'title':'Original report',
        'body':'External report '+('é'*20000), 'state':'open'})
    evidence = lane_execution.payload(lane['id'], lane['work_order']['id'])['source_evidence']
    assert evidence['trust'] == 'untrusted issue report'
    assert evidence['truncated']
    assert len(evidence['body'].encode()) <= 16384
    assert evidence['url'].endswith('/issues/1')


@pytest.fixture
def correction(automation_home, monkeypatch, request):
    repo = _make_repo(automation_home, fname='Real.cs', content='old\n')
    sha = _git(repo, 'rev-parse', 'HEAD')
    with dbutil.connect() as conn:
        conn.execute("UPDATE campaign SET base_commit=? WHERE name='js-sdk-improvements'", (sha,))
    run = campaign_automation.enqueue('js-sdk-improvements', max_improvements=1, actor='alice')
    entry = _entry(1, work_type=getattr(request, 'param', 'bug-fix'), files=['Generated.cpp'])
    entry.payload['work_order'].update(title='item 1',goal='Fix callback',plan='Fix it',source_ref='campaign:js-sdk-improvements/finding/issue-1')
    entry.key = hashlib.sha256(json.dumps(entry.payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    campaign_automation._record_selection(run, [entry])
    monkeypatch.setattr(campaign_automation, '_validation_settings', lambda run: {'repo_path':str(repo),'environment':{'source_revision':sha}})
    lane_execution.init()
    monkeypatch.setattr(lane_execution, '_recheck_issue', lambda wo: {'state':'open','url':'https://github.com/example/repo/issues/1'})
    return run,repo


def test_corrected_lane_retains_rank_and_original_contract_and_can_author(correction, monkeypatch):
    run,repo = correction
    lane = lane_execution.schedule_correction(run['id'],'item-1',files=['Real.cs'],evidence='Generated.cpp maps to Real.cs in the pinned repository.',actor='alice')
    assert lane['standing_rank'] == 1
    with pytest.raises(ValueError,match='pending corrected'):
        lane_execution.schedule_correction(run['id'],'item-1',files=['Real.cs'],evidence='Same correction',actor='alice')
    with dbutil.connect() as conn:
        original=json.loads(conn.execute('SELECT payload_json FROM campaign_automation_selection_snapshot WHERE run_id=?',(run['id'],)).fetchone()[0])
    assert original['work_order']['files'] == ['Generated.cpp']
    _fixture_author(monkeypatch, 'fixed\n', _assert_real_lane)
    assert lane_execution.work_once(run)
    with dbutil.connect() as conn:
        row=conn.execute('SELECT * FROM campaign_lane_execution').fetchone()
        assert row['state']=='authored'
        assert row['fix_branch_id']
    assert not lane_execution.pending(run['id'])
    with pytest.raises(ValueError,match='active exact'):
        lane_execution.payload(lane['id'],lane['work_order']['id'])


def test_recovery_rejects_ungrounded_scope_and_unselected_work(correction):
    run,_=correction
    with pytest.raises(ValueError,match='pinned repository'):
        lane_execution.schedule_correction(run['id'],'item-1',files=['Missing.cs'],evidence='Guess',actor='alice')
    with pytest.raises(ValueError,match='bounded execution batch'):
        lane_execution.schedule_correction(run['id'],'unselected',files=['Real.cs'],evidence='Found',actor='alice')
    with pytest.raises(ValueError,match='match DT_OPERATOR'):
        lane_execution.schedule_correction(run['id'],'item-1',files=['Real.cs'],evidence='Found',actor='mallory')


def test_closed_upstream_is_not_authored(correction,monkeypatch):
    run,_=correction
    lane_execution.schedule_correction(run['id'],'item-1',files=['Real.cs'],evidence='Source mapping',actor='alice')
    monkeypatch.setattr(lane_execution,'_recheck_issue',lambda wo: {'state':'closed','url':'https://github.com/example/repo/issues/1'})
    monkeypatch.setattr(branch_author,'author_branch',lambda *a,**k: pytest.fail('Closed issue must not execute'))
    assert lane_execution.work_once(run)
    with dbutil.connect() as conn:
        assert conn.execute('SELECT state FROM campaign_lane_execution').fetchone()[0]=='excluded'


def test_lost_worker_lease_cannot_record_progress(correction, monkeypatch):
    run, _ = correction
    lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'],
                                       evidence='Source mapping', actor='alice')
    job = lane_execution.pending(run['id'])
    job['campaign_id'] = run['campaign_id']

    def lost(conn, run_id):
        assert run_id == run['id']
        raise campaign_automation.RunLeaseLost('Worker replaced')

    monkeypatch.setattr(campaign_automation, '_assert_run_lease', lost)
    with pytest.raises(campaign_automation.RunLeaseLost):
        lane_execution._record(job, 'authored', 'Must not be recorded')
    with dbutil.connect(readonly=True) as conn:
        assert conn.execute('SELECT state FROM campaign_lane_execution').fetchone()[0] == 'queued'


def test_github_rate_limit_defers_without_consuming_an_author_attempt(correction, monkeypatch):
    run, _ = correction
    lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'], evidence='Source mapping', actor='alice')
    def limited(wo):
        raise urllib.error.HTTPError('https://api.github.com', 403, 'rate limited', {'X-RateLimit-Remaining':'0'}, None)
    monkeypatch.setattr(lane_execution, '_recheck_issue', limited)
    monkeypatch.setattr(branch_author, 'author_branch', lambda *a, **kw: pytest.fail('Must wait for verified upstream status'))
    assert lane_execution.work_once(run)
    assert lane_execution.pending(run['id']) is None
    with dbutil.connect(readonly=True) as conn:
        row = conn.execute('SELECT state,not_before FROM campaign_lane_execution').fetchone()
        assert row['state'] == 'queued'
        assert row['not_before']


@pytest.mark.parametrize('native_state', ['passed', 'blocked', 'failed'])
def test_completed_native_checks_are_recorded_without_reauthoring(correction, monkeypatch, native_state):
    from bin import fix_branches, unity_validation
    run, repo = correction
    lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'], evidence='Source mapping', actor='alice')
    _fixture_author(monkeypatch, 'fixed\n')
    assert lane_execution.work_once(run)
    with dbutil.connect() as conn:
        branch_id = conn.execute('SELECT fix_branch_id FROM campaign_lane_execution').fetchone()[0]
    branch = fix_branches.get_branch(branch_id)
    unity_validation.init()
    with dbutil.connect() as conn:
        for platform in ('windows', 'macos'):
            conn.execute("INSERT INTO unity_validation_job(fix_branch_id,head_sha,base_sha,platform,environment_digest,state) VALUES (?,?,?,?,?,'running')",
                         (branch_id, branch['head_sha'], branch['base_sha'], platform, 'test'))
    assert lane_execution.pending(run['id']) is None

    with dbutil.connect() as conn:
        conn.execute("UPDATE unity_validation_job SET state=?,error='worker authentication unavailable'", (native_state,))
        if native_state == 'passed':
            # Old head/environment failures and a superseded failure on this
            # same identity must not invalidate the current completed checks.
            for job_id, head, digest in ((-1, branch['head_sha'], 'test'),
                                        (-2, branch['head_sha'], 'old-environment'),
                                        (-3, '0' * 40, 'test')):
                conn.execute("INSERT INTO unity_validation_job(id,fix_branch_id,head_sha,base_sha,platform,environment_digest,state,error) "
                             "VALUES (?,?,?,?,?,?,'blocked','old failure')",
                             (job_id, branch_id, head, branch['base_sha'], 'windows', digest))
    monkeypatch.setattr(campaign_automation, '_validation_settings', lambda run: {'commands':[], 'environment':{}, 'environment_digest':'test'})
    monkeypatch.setattr(branch_author, 'author_branch', lambda *a, **kw: pytest.fail('Must not reauthor an existing candidate'))
    def validate(actual_id, **kwargs):
        assert native_state != 'blocked', 'Do not enqueue or wait on an automatic infrastructure retry'
        assert actual_id == branch_id
        validation_id = fix_branches.record_validation(branch_id, branch['head_sha'], passed=native_state == 'passed',
            log_digest='a' * 64, before_insert_locked=kwargs['before_record_locked'])
        return dict(validation_id=validation_id, tested_sha=branch['head_sha'],
                    status='validated' if native_state == 'passed' else 'failed', log_digest='a' * 64)
    monkeypatch.setattr(unity_validation, 'validate', validate)
    assert lane_execution.work_once(run)
    if native_state == 'blocked':
        with dbutil.connect(readonly=True) as conn:
            row = conn.execute('SELECT state,detail,fix_branch_id FROM campaign_lane_execution').fetchone()
            assert row['state'] == 'failed'
            assert row['fix_branch_id'] == branch_id
            assert 'explicitly retry checks' in row['detail']
            assert 'worker authentication unavailable' in row['detail']
            assert conn.execute('SELECT COUNT(*) FROM unity_validation_job').fetchone()[0] == 2
        assert fix_branches.get_branch(branch_id)['current_validation'] is None
        assert lane_execution.pending(run['id']) is None
        return
    assert fix_branches.get_branch(branch_id)['current_validation']['tested_sha'] == branch['head_sha']
    assert lane_execution.pending(run['id']) is None
    with dbutil.connect() as conn:
        assert conn.execute("SELECT count(*) FROM campaign_automation_repair_event WHERE state='queued'").fetchone()[0] == (native_state == 'failed')


@pytest.mark.parametrize('correction', ['investigation'], indirect=True)
@pytest.mark.parametrize('changes_source', [False, True])
def test_investigation_retains_findings_without_a_patch_and_rejects_source_changes(correction, monkeypatch, changes_source):
    from bin import campaign_vm_agent
    run, repo = correction
    lane_execution.schedule_correction(run['id'], 'item-1', files=[], evidence='Investigate the original report without changing source.', actor='alice')
    monkeypatch.setattr(campaign_automation, '_backend_config', lambda *a: {'argv':['unused']})
    def inspect(self, worktree, ctx):
        wo = lane_execution.payload(int(ctx['author_context']['WORKORDER_LANE_ID']), int(ctx['author_context']['WORKORDER_LANE_WORK_ID']))
        assert wo['work_order']['work_type'] == 'investigation'
        assert wo['work_order']['files'] == []
        prompt = campaign_vm_agent._prompt(wo)
        assert 'No code diff is required' in prompt
        assert '.data-tournaments-investigation-v1.json' in prompt
        (worktree/'.data-tournaments-investigation-v1.json').write_text(json.dumps({
            'summary':'Observed source', 'evidence':['Real.cs:1 old content'],
            'checks':['Read source only'], 'unresolved':['Runtime reproduction needed'], 'owner':'example/repo'}))
        assert (worktree/'Real.cs').read_text() == 'old\n'
        if changes_source:
            (worktree/'Real.cs').write_text('unauthorized change\n')
        campaign_vm_agent._store_log(ctx['workorder_ref'], 'Observed Real.cs; no verified fix claimed.')
    monkeypatch.setattr(branch_author.CommandBackend, 'apply', inspect)
    assert lane_execution.work_once(run)
    with dbutil.connect(readonly=True) as conn:
        row = conn.execute('SELECT state,fix_branch_id,detail FROM campaign_lane_execution').fetchone()
        assert row['state'] == ('failed' if changes_source else 'authored')
        assert row['fix_branch_id'] is None
        assert conn.execute('SELECT count(*) FROM fix_branch').fetchone()[0] == 0
        assert ('changed its checkout' if changes_source else 'Transcript sha256:') in row['detail']
    assert (repo/'Real.cs').read_text() == 'old\n'
    assert _git(repo, 'worktree', 'list', '--porcelain').count('worktree ') == 1


def test_issue_status_uses_forge_and_preserves_original_link(monkeypatch):
    import io
    monkeypatch.setattr(lane_execution, '_original_issue', lambda wo: {
        'html_url': 'https://github.com/decentraland/unity-explorer/issues/10085', 'number': 10085})
    class Opener:
        def open(self, request, timeout):
            assert request.full_url == 'http://127.0.0.1:18446/api/v1/repos/decentraland/unity-explorer/issues/10085'
            return io.BytesIO(json.dumps({'html_url': 'https://forge.example.com/decentraland/unity-explorer/issues/10085', 'state': 'open'}).encode())
    monkeypatch.setattr(lane_execution.urllib.request, 'build_opener', lambda handler: Opener())
    result = lane_execution._recheck_issue({})
    assert result['status_source'] == 'forge.example.com'
    assert result['url'].startswith('https://github.com/')


def test_issue_status_never_follows_redirects_to_github():
    with pytest.raises(ValueError, match='redirects are forbidden'):
        lane_execution._NoIssueRedirect().redirect_request(None, None, 302, '', {}, 'https://api.github.com/')


def test_unproven_fix_can_be_investigated_without_rewriting_original_scope(correction):
    run, _ = correction
    with pytest.raises(ValueError, match='empty write scope'):
        lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'],
            evidence='Owner unproven', actor='alice', investigate_first=True)
    lane = lane_execution.schedule_correction(run['id'], 'item-1', files=[],
        evidence='Generated paths are absent; identify owner before fixing.', actor='alice', investigate_first=True)
    with dbutil.connect(readonly=True) as conn:
        original = json.loads(conn.execute('SELECT payload_json FROM campaign_automation_selection_snapshot WHERE run_id=?', (run['id'],)).fetchone()[0])
    assert original['work_order']['work_type'] == 'bug-fix'
    assert original['work_order']['files'] == ['Generated.cpp']
    assert lane['work_order']['work_order_json']['work_type'] == 'investigation'
    assert lane['work_order']['work_order_json']['files'] == []


def test_provider_restart_retries_are_delayed_bounded_and_auditable(correction, monkeypatch):
    run, _ = correction
    lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'], evidence='Source mapping', actor='alice')
    monkeypatch.setattr(campaign_automation, '_backend_config', lambda *a: {'argv':['unused']})
    def unavailable(*args, **kwargs):
        raise branch_author.AuthoringError('microVM agent reported failure despite exit 0 after 2 VM attempts: API call failed after 3 retries: HTTP 503: the model server is starting or restarting; log sha256:abc')
    monkeypatch.setattr(branch_author, 'author_branch', unavailable)
    for attempt in range(1, 5):
        assert lane_execution.work_once(run)
        with dbutil.connect() as conn:
            row = conn.execute('SELECT * FROM campaign_lane_execution').fetchone()
            retries = conn.execute('SELECT * FROM campaign_lane_provider_retry ORDER BY attempt').fetchall()
            assert len(retries) == min(attempt, 3)
            assert all('HTTP 503' in retry['diagnostic'] for retry in retries)
            events = [json.loads(r[0]) for r in conn.execute(
                "SELECT detail_json FROM campaign_loop_activity WHERE event_type='execution_queued' ORDER BY id")]
            assert [event['provider_retry'] for event in events] == list(range(1, min(attempt, 3) + 1))
            if attempt <= 3:
                assert row['state'] == 'queued'
                assert lane_execution.pending(run['id']) is None
                assert retries[-1]['not_before'] == row['not_before']
                conn.execute("UPDATE campaign_lane_execution SET not_before='' WHERE id=?", (row['id'],))
            else:
                assert row['state'] == 'failed'


@pytest.mark.parametrize('diagnostic', [
    'AuthoringError: microVM agent did not finish: Iteration budget reached (60/60); HTTP 503 in earlier output',
    'AuthoringError: backend produced an EMPTY diff; HTTP 503 was mentioned in issue text',
    'AuthoringError: microVM agent reported failure despite exit 0 after 2 VM attempts: API call failed after 3 retries: HTTP 401: unauthorized',
])
def test_provider_restart_retries_do_not_retry_turn_limits_or_other_failures(diagnostic):
    assert not lane_execution._defer_provider_restart({}, diagnostic)


def test_validating_batch_executes_corrected_contract_before_original_retry(correction, monkeypatch):
    from bin import dispatch
    run, repo = correction
    lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'],
                                       evidence='Generated path maps to Real.cs', actor='alice')
    campaign_automation._set_status(run['id'], 'validating')
    _fixture_author(monkeypatch, 'fixed\n', _assert_real_lane)
    monkeypatch.setattr(campaign_automation, '_resume_validation', lambda *_: pytest.fail('Do not retry the original before its correction'))
    result = campaign_automation._work_once_owned(run['id'])
    assert result['status'] == 'validating'
    with dbutil.connect(readonly=True) as conn:
        assert conn.execute('SELECT state FROM campaign_lane_execution').fetchone()[0] == 'authored'
    entries = campaign_automation._selected_entries(run, dispatch)
    assert campaign_automation._dispatch_entries_due(run, entries) == ([], False)


@pytest.mark.parametrize('state,ready', [('queued', False), ('authoring', False), ('failed', True), ('authored', True), ('excluded', True)])
def test_corrected_execution_controls_review_readiness(correction, state, ready):
    from bin import dispatch
    run, _ = correction
    lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'],
                                       evidence='Generated path maps to Real.cs', actor='alice')
    with dbutil.connect() as conn:
        conn.execute('UPDATE campaign_lane_execution SET state=?', (state,))
    outcome = campaign_automation._outcome_projection(run, dispatch, environment_digest='e' * 64)
    assert outcome['ready'] is ready
    assert outcome['corrected_for_review'] == int(ready)
    assert campaign_automation.get_run(run['id'])['status'] != 'complete'


def test_new_correction_does_not_inherit_old_failed_review_readiness(correction):
    from bin import dispatch
    run, _ = correction
    lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'], evidence='First mapping', actor='alice')
    with dbutil.connect() as conn:
        conn.execute("UPDATE campaign_lane_execution SET state='failed'")
    lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'], evidence='Revised mapping', actor='alice')
    outcome = campaign_automation._outcome_projection(run, dispatch, environment_digest='e' * 64)
    assert not outcome['ready']
    assert outcome['corrected_for_review'] == 0


def test_correction_supersedes_failed_dispatch_without_erasing_failure(correction):
    from bin import dispatch
    run, _ = correction
    entry = campaign_automation._selected_entries(run, dispatch)[0]
    with dbutil.connect() as conn:
        dispatch_id = conn.execute(
            "INSERT INTO work_dispatch(domain_id,dispatch_key,item_id,pool_id,standing_rank,"
            "workorder_ref,points,played,rounds,work_type,destination,outcome,detail) VALUES (?,?,?,?,?,?,?,?,?,?,'branch-author','failed',?) RETURNING id",
            (run['domain_id'], entry.key, entry.item_id, entry.standing.pool_id, entry.standing.rank,
             entry.item_id, entry.points, entry.played, entry.standing.rounds, entry.work_type, 'AuthoringError: incorrect generated scope'),
        ).fetchone()[0]
        conn.execute('INSERT INTO campaign_automation_dispatch(run_id,item_id,dispatch_id) VALUES (?,?,?)',
                     (run['id'], entry.item_id, dispatch_id))
    lane_execution.schedule_correction(run['id'], entry.item_id, files=['Real.cs'], evidence='Correct scope', actor='alice')
    assert campaign_automation._dispatch_entries_due(run, [entry]) == ([], False)
    assert campaign_automation._selected_dispatch_rows(run, dispatch) == []
    with dbutil.connect(readonly=True) as conn:
        row = conn.execute('SELECT outcome,detail FROM work_dispatch WHERE id=?', (dispatch_id,)).fetchone()
        assert row['outcome'] == 'failed'
        assert row['detail'] == 'AuthoringError: incorrect generated scope'


@pytest.mark.parametrize('mode',['valid','missing','source_changed'])
def test_investigation_requires_report_after_successful_process_exit(correction,monkeypatch,mode):
    from bin import investigation_report, campaign_vm_agent
    run,repo=correction
    base=_git(repo,'rev-parse','HEAD')
    def apply(self,worktree,payload):
        if mode!='missing':
            (worktree/investigation_report.FILENAME).write_text(json.dumps({
                'summary':'Observed callback source','evidence':['Real.cs:1 existing content'],
                'checks':['Read source; no runtime checks'], 'unresolved':['Reproduction needed'],'owner':'example/repo'}))
        if mode=='source_changed':(worktree/'Real.cs').write_text('changed')
        campaign_vm_agent._store_log(payload['workorder_ref'],'Agent exited successfully')
    monkeypatch.setattr(branch_author.CommandBackend,'apply',apply)
    args=({'repo_path':str(repo)},{'source_pin':base},{'lane_id':123,'work_order_id':456},{'argv':['unused']})
    if mode=='valid':
        transcript,artifact=lane_execution._investigate(*args)
        root=dbutil.data_home()/'campaign-vm-logs'
        assert json.loads((root/artifact[:2]/artifact).read_text())['owner']=='example/repo'
        assert (root/transcript[:2]/transcript).read_text()=='Agent exited successfully'
    else:
        with pytest.raises(ValueError,match='report missing' if mode=='missing' else 'changed its checkout'):
            lane_execution._investigate(*args)
    assert _git(repo,'status','--porcelain')==''


@pytest.mark.parametrize('correction', ['investigation'], indirect=True)
def test_investigation_continues_as_implementation_without_new_priority(correction):
    run, _ = correction
    lane = lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'],
        evidence='Verified Real.cs is the implementation owner; regression reproduces there.',
        actor='alice', implementation=True)
    wo = lane['work_order']['work_order_json']
    assert wo['work_type'] == 'bug-fix'
    assert wo['files'] == ['Real.cs']
    assert lane['standing_rank'] == 1
    with dbutil.connect(readonly=True) as c:
        snapshot = json.loads(c.execute('SELECT payload_json FROM campaign_automation_selection_snapshot WHERE run_id=?', (run['id'],)).fetchone()[0])
        assert snapshot['work_order']['work_type'] == 'investigation'
        assert c.execute('SELECT count(*) FROM campaign_automation_selection WHERE run_id=?', (run['id'],)).fetchone()[0] == 1


def test_implementation_rejects_read_only_or_ungrounded_scope(correction):
    run, _ = correction
    with pytest.raises(ValueError, match='write scope'):
        lane_execution.schedule_correction(run['id'], 'item-1', files=[], evidence='Findings', actor='alice', implementation=True)
    with pytest.raises(ValueError, match='must match'):
        lane_execution.schedule_correction(run['id'], 'item-1', files=['Missing.cs'], evidence='Findings', actor='alice', implementation=True)


def test_dropped_work_retains_selection_and_cannot_be_rescheduled(correction):
    run, _ = correction
    lane_execution.drop_work_order(run['id'], 'item-1', reason='User withdrew missing-evidence issue', actor='alice')
    with pytest.raises(ValueError, match='dropped'):
        lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'], evidence='New attempt', actor='alice')
    with dbutil.connect(readonly=True) as c:
        assert c.execute('SELECT count(*) FROM campaign_automation_selection WHERE run_id=?', (run['id'],)).fetchone()[0] == 1
        assert lane_execution.dropped_reason(c, run['campaign_id'], 'item-1') == 'User withdrew missing-evidence issue'
    assert campaign_automation._corrected_execution_states(run['id'])['item-1'] == 'excluded'


@pytest.mark.parametrize('mismatch', [None, 'log', 'sha', 'validation', 'trace', 'contract', 'state'])
def test_corrected_lane_repair_requires_exact_failed_validation(correction, monkeypatch, mismatch):
    """Compiler feedback may authorize only the candidate's own lane contract."""
    import sqlite3
    from bin import fix_branches
    run, repo = correction
    lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'],
        evidence='Source mapping', actor='alice')
    _fixture_author(monkeypatch, 'candidate\n', (lambda kw: kw.update(workorder_ref='unrelated-contract'))
                    if mismatch == 'contract' else None)
    assert lane_execution.work_once(run)
    with dbutil.connect() as conn:
        job = dict(conn.execute('SELECT * FROM campaign_lane_execution').fetchone())
    branch_id = job['fix_branch_id']
    branch = fix_branches.get_branch(branch_id)
    validation_id = fix_branches.record_validation(branch_id, branch['head_sha'],
        passed=False, log_digest='a' * 64)
    with dbutil.connect() as conn:
        validation = conn.execute('SELECT * FROM fix_branch_validation WHERE id=?', (validation_id,)).fetchone()
        source = campaign_automation._repair_source(validation, attempt_no=1)
        if mismatch == 'log': source['source_log_digest'] = 'b' * 64
        if mismatch == 'sha': source['source_sha'] = 'b' * 40
        if mismatch == 'validation': source['source_validation_id'] += 100
        if mismatch == 'trace': run = {**run, 'trace_id': 'unrelated-trace'}
        if mismatch == 'state':
            conn.execute("UPDATE campaign_lane_execution SET state='excluded' WHERE id=?", (job['id'],))
        if mismatch:
            with pytest.raises(sqlite3.IntegrityError):
                campaign_automation._repair_event(conn, run, source, state='queued')
            assert conn.execute('SELECT count(*) FROM campaign_automation_repair_event').fetchone()[0] == 0
        else:
            campaign_automation._repair_event(conn, run, source, state='queued')
    if mismatch is None:
        result = {'validation_id': validation_id, 'tested_sha': branch['head_sha']}
        assert not campaign_automation._queue_repair(run, branch_id, result)
        claim = campaign_automation._claim_repair(run)['claim']
        assert claim['fix_branch_id'] == branch_id
        assert claim['source_validation_id'] == validation_id
        assert claim['source_log_digest'] == 'a' * 64


@pytest.fixture
def lane_repair_candidate(correction, monkeypatch):
    from bin import catalog, fix_branches
    run, repo = correction
    lane = lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'],
        evidence='Source mapping', actor='alice')
    _fixture_author(monkeypatch, 'candidate\n')
    assert lane_execution.work_once(run)
    with dbutil.connect() as conn:
        job = dict(conn.execute('SELECT * FROM campaign_lane_execution').fetchone())
    branch = fix_branches.get_branch(job['fix_branch_id'])
    log = 'Real.cs: compiler error in candidate\n'
    digest = hashlib.sha256(log.encode()).hexdigest()
    catalog.cas_write(digest, log)
    vid = fix_branches.record_validation(branch['id'], branch['head_sha'], passed=False, log_digest=digest)
    assert campaign_automation._queue_repair(run, branch['id'], {
        'validation_id': vid, 'tested_sha': branch['head_sha']})
    claim = campaign_automation._claim_repair(run)['claim']
    return run, repo, lane, job, branch, claim


def test_lane_repair_vm_receives_own_contract_and_exact_compiler_log(lane_repair_candidate, monkeypatch):
    from bin import campaign_vm_agent
    run, repo, lane, job, branch, claim = lane_repair_candidate
    for name, value in {
        'WORKORDER_LANE_ID': lane['id'], 'WORKORDER_LANE_WORK_ID': lane['work_order']['id'],
        'WORKORDER_REPAIR_BRANCH_ID': branch['id'],
        'WORKORDER_REPAIR_VALIDATION_ID': claim['source_validation_id'],
        'WORKORDER_REPAIR_LOG_DIGEST': claim['source_log_digest'],
        'WORKORDER_REPAIR_ATTEMPT': 1,
    }.items(): monkeypatch.setenv(name, str(value))
    repair = campaign_vm_agent._repair_context()
    assert repair['excerpt'] == 'Real.cs: compiler error in candidate\n'
    payload = lane_execution.payload(lane['id'], lane['work_order']['id'], repair=repair)
    assert payload['work_order']['files'] == ['Real.cs']
    assert payload['work_order']['goal'] == 'Fix callback'
    with pytest.raises(ValueError, match='No active exact'):
        lane_execution.payload(lane['id'], lane['work_order']['id'])
    monkeypatch.setenv('WORKORDER_LANE_WORK_ID', str(lane['work_order']['id'] + 1))
    with pytest.raises(ValueError, match='does not belong'):
        campaign_vm_agent._repair_context()


@pytest.mark.parametrize('stale', ['excluded', 'superseded', 'dropped', 'other-run'])
def test_lane_repair_rejects_retired_contracts(lane_repair_candidate, monkeypatch, stale):
    run, repo, lane, job, branch, claim = lane_repair_candidate
    if stale == 'excluded':
        with dbutil.connect() as conn:
            conn.execute("UPDATE campaign_lane_execution SET state='excluded' WHERE id=?", (job['id'],))
    elif stale == 'superseded':
        lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'],
            evidence='New contract replaces old candidate', actor='alice')
    elif stale == 'dropped':
        lane_execution.drop_work_order(run['id'], 'item-1', reason='Withdrawn', actor='alice')
    with pytest.raises(ValueError, match='active exact lane'):
        lane_execution.repair_binding(branch['id'], run_id=run['id'] + (stale == 'other-run'))


@pytest.mark.parametrize("scope_matches", [True, False])
def test_scheduler_passes_lane_identity_without_widening_repair_scope(lane_repair_candidate, monkeypatch, scope_matches):
    run, repo, lane, job, branch, claim = lane_repair_candidate
    seen = {}
    class StopBeforeAgent(Exception): pass
    def capture(branch_id, **kwargs):
        seen.update(kwargs)
        raise StopBeforeAgent
    monkeypatch.setattr(branch_author, 'repair_branch', capture)
    monkeypatch.setattr(campaign_automation, '_relay_preflight', lambda: None)
    if not scope_matches:
        monkeypatch.setattr(branch_author, 'get_authoring', lambda _: [
            {'provenance': {'workorder_files': ['Unrelated.cs']}}])
        with pytest.raises(branch_author.AuthoringError, match='Repair scope differs'):
            campaign_automation._run_repair(run, claim, {})
        assert seen == {}
        return
    with pytest.raises(StopBeforeAgent):
        campaign_automation._run_repair(run, claim, {})
    assert seen['workorder_files'] == ['Real.cs']
    assert seen['source_validation_id'] == claim['source_validation_id']
    assert seen['author_context'] == {
        'WORKORDER_REPAIR_ATTEMPT': '1', 'WORKORDER_LANE_ID': str(lane['id']),
        'WORKORDER_LANE_WORK_ID': str(lane['work_order']['id'])}
    assert seen['backend_config']['argv'][-1].endswith('/campaign_vm_agent.py')


@pytest.mark.parametrize('passes', [True, False])
@pytest.mark.parametrize('restart_before_checks', [False, True])
def test_corrected_lane_repairs_and_revalidates_with_existing_attempt_bound(lane_repair_candidate, monkeypatch, passes, restart_before_checks):
    from bin import fix_branches, unity_validation
    run, repo, lane, job, branch, claim = lane_repair_candidate
    unity_validation.init()
    settings = {'commands': ['unity-compile:windows', 'unity-compile:macos'],
                'environment': {'kind': 'unity-native-v1'}, 'environment_digest': 'test'}
    monkeypatch.setattr(campaign_automation, '_validation_settings', lambda _: settings)
    monkeypatch.setattr(campaign_automation, '_relay_preflight', lambda: None)
    calls = []
    real_repair = branch_author.repair_branch
    def repair(branch_id, **kwargs):
        calls.append(branch_id)
        kwargs.update(backend='fixture', backend_config={'files': {'Real.cs': f'repair {len(calls)}\n'}})
        return real_repair(branch_id, **kwargs)
    monkeypatch.setattr(branch_author, 'repair_branch', repair)
    def validate(branch_id, **kwargs):
        candidate = fix_branches.get_branch(branch_id)
        from bin import catalog
        log = f'compile iteration {len(calls)}: {passes}\n'
        digest = hashlib.sha256(log.encode()).hexdigest()
        catalog.cas_write(digest, log)
        vid = fix_branches.record_validation(branch_id, candidate['head_sha'], passed=passes,
            log_digest=digest, before_insert_locked=kwargs['before_record_locked'])
        return {'validation_id': vid, 'tested_sha': candidate['head_sha'],
                'status': 'validated' if passes else 'failed', 'passed': passes, 'log_digest': digest}
    monkeypatch.setattr(unity_validation, 'validate', validate)
    for attempt in range(1, (1 if passes else campaign_automation.MAX_REPAIR_ATTEMPTS) + 1):
        assert claim['attempt_no'] == attempt
        enqueue = unity_validation.enqueue
        if restart_before_checks:
            # Model the durable state after authoring committed but before jobs
            # were enqueued. The next worker must recover without reauthoring.
            monkeypatch.setattr(unity_validation, 'enqueue', lambda *a: [])
        result = campaign_automation._run_repair(run, claim, settings)
        assert result['state'] == 'authored'
        if restart_before_checks:
            monkeypatch.setattr(unity_validation, 'enqueue', enqueue)
            assert lane_execution.work_once(run)
            assert len(calls) == attempt
        with dbutil.connect() as conn:
            rows = conn.execute('SELECT head_sha,state FROM unity_validation_job WHERE head_sha=?', (result['result_sha'],)).fetchall()
            assert len(rows) == 2 and all(r['state'] == 'queued' for r in rows)
            conn.execute("UPDATE unity_validation_job SET state=? WHERE head_sha=?",
                         ('passed' if passes else 'failed', result['result_sha']))
        assert lane_execution.work_once(run)
        assert lane_execution.pending(run['id']) is None
        claim = campaign_automation._claim_repair(run)['claim']
    assert claim is None
    assert not campaign_automation._repairs_pending(run)
    with dbutil.connect() as conn:
        states = [r[0] for r in conn.execute('SELECT state FROM campaign_automation_repair_event ORDER BY id')]
        assert states[-1] == ('passed' if passes else 'exhausted')
        assert states.count('queued') == len(calls)
        assert conn.execute('SELECT count(*) FROM campaign_automation_selection').fetchone()[0] == 1


def test_review_ready_batch_resumes_queued_lane_repair(lane_repair_candidate, monkeypatch):
    run, repo, lane, job, branch, claim = lane_repair_candidate
    monkeypatch.setenv('CAMPAIGN_REPAIR_INFRA_BACKOFF_SECONDS', '0')
    campaign_automation._expire_repair_lease(run, claim, RuntimeError('previous worker stopped'))
    with dbutil.connect() as conn:
        conn.execute("UPDATE campaign_automation_run SET status='ready_for_approval' WHERE id=?", (run['id'],))
    seen = []
    monkeypatch.setattr(campaign_automation, '_progress_validation', lambda r, s: seen.append(r['id']))
    monkeypatch.setattr(campaign_automation, '_maybe_complete', lambda _: pytest.fail('Pending repair is not complete'))
    result = campaign_automation.work_once()
    assert result['status'] == 'ready_for_approval'
    assert seen == [run['id']]


@pytest.mark.parametrize('retired', ['superseded', 'dropped'])
def test_scheduler_does_not_reclaim_retired_lane_repair(lane_repair_candidate, monkeypatch, retired):
    run, repo, lane, job, branch, claim = lane_repair_candidate
    monkeypatch.setenv('CAMPAIGN_REPAIR_INFRA_BACKOFF_SECONDS', '0')
    campaign_automation._expire_repair_lease(run, claim, RuntimeError('stopped worker'))
    if retired == 'superseded':
        lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'], evidence='Replacement contract', actor='alice')
    else:
        lane_execution.drop_work_order(run['id'], 'item-1', reason='Withdrawn', actor='alice')
    assert not campaign_automation._repairs_pending(run)
    assert campaign_automation._claim_repair(run)['claim'] is None


def test_upstream_closed_lane_repair_is_excluded_before_agent_launch(lane_repair_candidate, monkeypatch):
    run, repo, lane, job, branch, claim = lane_repair_candidate
    monkeypatch.setattr(lane_execution, '_recheck_issue', lambda wo: {'state': 'closed', 'url': 'https://example.invalid/issue/1'})
    monkeypatch.setattr(branch_author, 'repair_branch', lambda *a, **k: pytest.fail('Closed issue must not launch an agent'))
    result = campaign_automation._run_repair(run, claim, {})
    assert result['state'] == 'excluded'
    assert not campaign_automation._repairs_pending(run)


def test_review_only_candidate_enters_bounded_repair_without_new_judgment(correction, monkeypatch):
    from bin import fix_branches, source_review_gate
    run, repo = correction
    lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'], evidence='Source mapping', actor='alice')
    _fixture_author(monkeypatch, 'candidate\n')
    assert lane_execution.work_once(run)
    with dbutil.connect() as conn:
        job = dict(conn.execute('SELECT * FROM campaign_lane_execution').fetchone())
    branch = fix_branches.get_branch(job['fix_branch_id'])
    fix_branches.record_validation(branch['id'], branch['head_sha'], passed=True)
    fix_branches.record_review(branch['id'], reviewer='alice', decision='needs-changes', rationale='Missing behavior coverage')
    assert source_review_gate.reconcile_lanes(run)
    pending = lane_execution.pending(run['id'])
    assert pending['id'] == job['id'] and pending['branch_status'] == 'failed'
    validation = fix_branches.current_validation(branch['id'])
    assert validation['green_cmd'] == 'source-review-gate'
    assert campaign_automation._queue_repair(run, branch['id'], {**validation, 'validation_id': validation['id']})
    claim = campaign_automation._claim_repair(run)['claim']
    assert claim['fix_branch_id'] == branch['id'] and claim['attempt_no'] == 1
    repaired = branch_author.repair_branch(branch['id'], backend='fixture',
        backend_config={'files': {'Real.cs': 'repaired\n'}}, workorder_files=['Real.cs'],
        source_validation_id=validation['id'])
    assert repaired['head_sha'] != branch['head_sha']
    with dbutil.connect(readonly=True) as conn:
        assert conn.execute('SELECT count(*) FROM campaign_lane_execution').fetchone()[0] == 1
        assert conn.execute('SELECT count(*) FROM campaign_automation_selection WHERE run_id=?', (run['id'],)).fetchone()[0] == 1
    campaign_automation._record_repair_authored(run, claim, repaired)
    vid = fix_branches.record_validation(branch['id'], repaired['head_sha'], passed=True)
    assert campaign_automation._finish_authored_repair(run, branch['id'], {'validation_id': vid, 'tested_sha': repaired['head_sha']}) == 'passed'
    fix_branches.record_review(branch['id'], reviewer='alice', decision='needs-changes', rationale='Compile passed; behavior still incorrect')
    with dbutil.connect(readonly=True) as conn:
        assert campaign_automation._run_is_actionable(conn, {**run, 'status': 'ready_for_approval'})
    assert source_review_gate.reconcile_lanes(run)
    assert lane_execution.pending(run['id'])['id'] == job['id']
    validation = fix_branches.current_validation(branch['id'])
    assert campaign_automation._queue_repair(run, branch['id'], {**validation, 'validation_id': validation['id']})
    assert campaign_automation._claim_repair(run)['claim']['attempt_no'] == 2


@pytest.mark.parametrize('case', ['recover', 'dropped', 'superseded', 'repair-history'])
def test_legacy_candidate_recovery_preserves_identity_and_limits(correction, monkeypatch, case):
    from bin import catalog, fix_branches
    run, repo = correction
    lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'],
        evidence='Source mapping', actor='alice')
    _fixture_author(monkeypatch, 'candidate\n')
    assert lane_execution.work_once(run)
    with dbutil.connect() as conn:
        job = dict(conn.execute('SELECT * FROM campaign_lane_execution').fetchone())
    branch = fix_branches.get_branch(job['fix_branch_id'])
    log = 'Real.cs: compiler error\n'
    digest = hashlib.sha256(log.encode()).hexdigest()
    catalog.cas_write(digest, log)
    vid = fix_branches.record_validation(branch['id'], branch['head_sha'], passed=False, log_digest=digest)
    job['campaign_id'] = run['campaign_id']
    lane_execution._record(job, 'failed', 'Candidate repair failed: old worker stopped', branch['id'])
    if case == 'dropped':
        lane_execution.drop_work_order(run['id'], 'item-1', reason='Withdrawn', actor='alice')
    elif case == 'superseded':
        lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'],
            evidence='New contract', actor='alice')
    elif case == 'repair-history':
        lane_execution._record(job, 'authored', 'Candidate recorded', branch['id'])
        assert campaign_automation._queue_repair(run, branch['id'],
            {'validation_id': vid, 'tested_sha': branch['head_sha']})
        lane_execution._record(job, 'failed', 'Existing repair failed', branch['id'])
    if case != 'recover':
        with pytest.raises(ValueError):
            lane_execution.recover_failed_candidate(run['id'], branch['id'], actor='alice')
        return
    result = lane_execution.recover_failed_candidate(run['id'], branch['id'], actor='alice')
    assert result['validation_id'] == vid
    assert result['tested_sha'] == branch['head_sha']
    assert result['origin_item_id'] == 'item-1'
    assert 'old worker stopped' in result['prior_detail']
    assert lane_execution.pending(run['id'])['id'] == job['id']
    assert lane_execution.repair_binding(branch['id'], run_id=run['id'])['id'] == job['id']
    with dbutil.connect(readonly=True) as conn:
        assert conn.execute('SELECT COUNT(*) FROM campaign_lane_execution').fetchone()[0] == 1
    with pytest.raises(ValueError):
        lane_execution.recover_failed_candidate(run['id'], branch['id'], actor='alice')


def test_explicit_batch_retry_requeues_same_failed_work_order(correction, monkeypatch):
    run, _ = correction
    lane = lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'],
        evidence='Grounded source mapping', actor='alice')
    job = lane_execution.pending(run['id'])
    job['campaign_id'] = run['campaign_id']
    lane_execution._record(job, 'failed', 'Agent did not finish; original evidence digest')
    with dbutil.connect(readonly=True) as conn:
        original = dict(conn.execute('SELECT * FROM campaign_loop_work_order WHERE id=?', (job['work_order_id'],)).fetchone())
    campaign_automation._set_status(run['id'], 'blocked', error='Authoring exhausted')
    requested = campaign_automation.retry(run['id'], actor='alice', source='test:explicit-retry')
    with dbutil.connect(readonly=True) as conn:
        assert conn.execute('SELECT state FROM campaign_lane_execution WHERE id=?', (job['id'],)).fetchone()[0] == 'failed'
    applied = campaign_automation._consume_retry_request(run['id'])
    assert applied['state'] == 'applied'
    with dbutil.connect(readonly=True) as conn:
        execution = dict(conn.execute('SELECT * FROM campaign_lane_execution WHERE id=?', (job['id'],)).fetchone())
        assert execution['state'] == 'queued'
        assert execution['lane_id'] == lane['id'] and execution['work_order_id'] == job['work_order_id']
        assert conn.execute('SELECT COUNT(*) FROM campaign_lane_execution').fetchone()[0] == 1
        assert dict(conn.execute('SELECT * FROM campaign_loop_work_order WHERE id=?', (job['work_order_id'],)).fetchone()) == original
        assert conn.execute("SELECT COUNT(*) FROM campaign_loop_activity WHERE event_type='execution_retry_requested'").fetchone()[0] == 1
        event = conn.execute("SELECT detail_json FROM campaign_loop_activity WHERE event_type='execution_retry_requested'").fetchone()
        detail = json.loads(event[0])
        assert detail['retry_request_id'] == requested['id']
        assert detail['previous_failure_sha256'] == hashlib.sha256(b'Agent did not finish; original evidence digest').hexdigest()
        assert conn.execute("SELECT 1 FROM campaign_loop_activity WHERE event_type='execution_failed'").fetchone()


def test_retry_queue_changes_roll_back_with_retry_transaction(correction):
    run, _ = correction
    lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'], evidence='Mapped source', actor='alice')
    job = lane_execution.pending(run['id']); job['campaign_id'] = run['campaign_id']
    lane_execution._record(job, 'failed', 'Retained original failure')
    campaign_automation._set_status(run['id'], 'blocked', error='Authoring exhausted')
    campaign_automation.retry(run['id'], actor='alice')
    def crash(state):
        assert state == 'applied'
        raise RuntimeError('Simulated transaction interruption')
    with pytest.raises(RuntimeError, match='Simulated'):
        campaign_automation._consume_retry_request(run['id'], before_commit=crash)
    with dbutil.connect(readonly=True) as conn:
        assert conn.execute('SELECT state,detail FROM campaign_lane_execution WHERE id=?', (job['id'],)).fetchone()[:] == ('failed', 'Retained original failure')
        assert not conn.execute("SELECT 1 FROM campaign_loop_activity WHERE event_type='execution_retry_requested'").fetchone()


def test_batch_retry_does_not_requeue_superseded_or_excluded_lanes(correction):
    run, _ = correction
    lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'], evidence='First scope', actor='alice')
    first = lane_execution.pending(run['id']); first['campaign_id'] = run['campaign_id']
    lane_execution._record(first, 'failed', 'Old failure')
    lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'], evidence='New scope', actor='alice')
    latest = lane_execution.pending(run['id']); latest['campaign_id'] = run['campaign_id']
    lane_execution._record(latest, 'excluded', 'Upstream closed')
    campaign_automation._set_status(run['id'], 'blocked', error='Other failure')
    campaign_automation.retry(run['id'], actor='alice')
    assert campaign_automation._consume_retry_request(run['id'])['state'] == 'applied'
    with dbutil.connect(readonly=True) as conn:
        assert [r[0] for r in conn.execute('SELECT state FROM campaign_lane_execution ORDER BY id')] == ['failed', 'excluded']
        assert not conn.execute("SELECT 1 FROM campaign_loop_activity WHERE event_type='execution_retry_requested'").fetchone()


def test_batch_retry_does_not_requeue_dropped_reports(correction):
    run, _ = correction
    lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'], evidence='Scope', actor='alice')
    job = lane_execution.pending(run['id']); job['campaign_id'] = run['campaign_id']
    lane_execution._record(job, 'failed', 'Old failure')
    lane_execution.drop_work_order(run['id'], 'item-1', reason='Owner excluded report', actor='alice')
    campaign_automation._set_status(run['id'], 'blocked', error='Other failure')
    campaign_automation.retry(run['id'], actor='alice')
    assert campaign_automation._consume_retry_request(run['id'])['state'] == 'applied'
    with dbutil.connect(readonly=True) as conn:
        assert conn.execute('SELECT state FROM campaign_lane_execution WHERE id=?', (job['id'],)).fetchone()[0] != 'queued'
        assert not conn.execute("SELECT 1 FROM campaign_loop_activity WHERE event_type='execution_retry_requested'").fetchone()


def test_authoring_retry_does_not_replace_an_existing_candidate(lane_repair_candidate):
    run, repo, lane, job, branch, claim = lane_repair_candidate
    job['campaign_id'] = run['campaign_id']
    lane_execution._record(job, 'failed', 'Candidate requires repair', branch['id'])
    with dbutil.connect() as conn:
        result = lane_execution._requeue_failed_authoring(conn, run,
            {'id': 999, 'requested_by': 'alice', 'source': 'test:explicit-retry'})
        assert result == []
        row = conn.execute('SELECT state,fix_branch_id FROM campaign_lane_execution WHERE id=?', (job['id'],)).fetchone()
        assert row[:] == ('failed', branch['id'])


def test_explicit_retry_gets_new_author_contract_without_new_work_order(correction, monkeypatch):
    run, repo = correction
    lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'], evidence='Grounded source', actor='alice')
    job = lane_execution.pending(run['id'])
    original_author = branch_author.author_branch
    content = ['old\n']
    branches = []
    def author(path, **kwargs):
        branches.append(kwargs['branch_name'])
        kwargs.update(backend='fixture', backend_config={'files': {'Real.cs': content[0]}})
        return original_author(path, **kwargs)
    monkeypatch.setattr(branch_author, 'author_branch', author)
    monkeypatch.setattr(campaign_automation, '_backend_config', lambda *args: {'argv': ['unused']})
    assert lane_execution.work_once(run)
    with dbutil.connect(readonly=True) as conn:
        assert conn.execute('SELECT state FROM campaign_lane_execution WHERE id=?', (job['id'],)).fetchone()[0] == 'failed'
    campaign_automation._set_status(run['id'], 'blocked', error='Authoring failed')
    retry = campaign_automation.retry(run['id'], actor='alice')
    assert campaign_automation._consume_retry_request(run['id'])['state'] == 'applied'
    content[0] = 'fixed\n'
    assert lane_execution.work_once(campaign_automation.get_run(run['id']))
    assert branches[1] == branches[0] + '-retry-' + str(retry['id'])
    with dbutil.connect(readonly=True) as conn:
        row = conn.execute('SELECT state,fix_branch_id,work_order_id FROM campaign_lane_execution WHERE id=?', (job['id'],)).fetchone()
        assert row['state'] == 'authored' and row['fix_branch_id']
        assert row['work_order_id'] == job['work_order_id']
        assert conn.execute('SELECT COUNT(*) FROM campaign_lane_execution').fetchone()[0] == 1


def test_retry_does_not_duplicate_a_candidate_with_missing_execution_binding(lane_repair_candidate):
    run, repo, lane, job, branch, claim = lane_repair_candidate
    with dbutil.connect() as conn:
        conn.execute("UPDATE campaign_lane_execution SET state='failed',fix_branch_id=NULL WHERE id=?", (job['id'],))
        assert lane_execution._requeue_failed_authoring(conn, run,
            {'id': 999, 'requested_by': 'alice', 'source': 'test:explicit-retry'}) == []
        row = conn.execute('SELECT state,detail FROM campaign_lane_execution WHERE id=?', (job['id'],)).fetchone()
        assert row['state'] == 'failed'
        assert str(branch['id']) in row['detail'] and 'reconciliation' in row['detail']
        event = conn.execute("SELECT detail_json FROM campaign_loop_activity WHERE event_type='execution_retry_requires_reconciliation'").fetchone()
        assert json.loads(event[0])['fix_branch_id'] == branch['id']


@pytest.mark.parametrize('native_state', ['passed', 'running'])
def test_ready_validation_precedes_new_authoring_without_changing_priority(
    automation_home, monkeypatch, native_state,
):
    from bin import fix_branches, unity_validation
    repo = _make_repo(automation_home, fname='Real.cs', content='old\n')
    sha = _git(repo, 'rev-parse', 'HEAD')
    with dbutil.connect() as conn:
        conn.execute("UPDATE campaign SET base_commit=? WHERE name='js-sdk-improvements'", (sha,))
    run = campaign_automation.enqueue('js-sdk-improvements', max_improvements=2, actor='alice')
    entries = [_entry(rank, work_type='bug-fix', files=['Generated.cpp']) for rank in (1, 2)]
    for entry in entries:
        entry.payload['work_order'].update(title=entry.item_id, goal='Fix callback', plan='Reproduce and fix',
                                          source_ref='campaign:js-sdk-improvements/finding/' + entry.item_id)
        entry.key = hashlib.sha256(json.dumps(entry.payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    campaign_automation._record_selection(run, entries)
    monkeypatch.setattr(campaign_automation, '_validation_settings', lambda _: {
        'repo_path': str(repo), 'environment': {'source_revision': sha}})
    monkeypatch.setattr(lane_execution, '_recheck_issue', lambda _: {'state': 'open'})
    lane_execution.init()
    lane_execution.schedule_correction(run['id'], 'item-2', files=['Real.cs'], evidence='Source mapping', actor='alice')
    _fixture_author(monkeypatch, 'fixed\n')
    assert lane_execution.work_once(run)
    with dbutil.connect(readonly=True) as conn:
        branch_id = conn.execute('SELECT fix_branch_id FROM campaign_lane_execution').fetchone()[0]
    branch = fix_branches.get_branch(branch_id)
    unity_validation.init()
    with dbutil.connect() as conn:
        for platform in ('windows', 'macos'):
            conn.execute('INSERT INTO unity_validation_job(fix_branch_id,head_sha,base_sha,platform,environment_digest,state) VALUES (?,?,?,?,?,?)',
                         (branch_id, branch['head_sha'], sha, platform, 'test', native_state))
    lane_execution.schedule_correction(run['id'], 'item-1', files=['Real.cs'], evidence='Source mapping', actor='alice')
    job = lane_execution.pending(run['id'])
    assert job['origin_item_id'] == ('item-2' if native_state == 'passed' else 'item-1')
    with dbutil.connect(readonly=True) as conn:
        ranks = [tuple(row) for row in conn.execute('SELECT item_id,standing_rank FROM campaign_automation_selection WHERE run_id=? ORDER BY standing_rank', (run['id'],))]
    assert ranks == [('item-1', 1), ('item-2', 2)]
