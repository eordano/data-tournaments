import json
import pytest
from bin import project_flow, campaign_automation, dbutil, project_flow_pr


@pytest.fixture
def flow(tmp_data_home, monkeypatch):
    monkeypatch.setenv('DT_OPERATOR', 'alice')
    monkeypatch.setenv('DT_IDENTITY_SOURCE', 'oidc:["https://issuer","alice"]')
    project_flow.execute('project', {'name': 'sdk', 'description': 'Improve the SDK'})
    return tmp_data_home


def test_owner_sources_and_frozen_campaign_context(flow, monkeypatch):
    project_flow.execute('source', {'project': 'sdk', 'name': 'Callback bug', 'kind': 'bugs', 'locator': 'https://example.test/issue/1', 'content': 'Callback fires twice'})
    monkeypatch.setattr(campaign_automation, 'enqueue', lambda *a, **kw: {'id': 1})
    assert project_flow.execute('campaign', {'project': 'sdk', 'name': 'callbacks', 'objective': 'Fix callbacks'}) == {'campaign': 'callbacks'}
    with dbutil.connect() as conn:
        finding = conn.execute('SELECT root_cause FROM finding').fetchone()[0]
        assert 'Callback fires twice' in finding
        assert 'Fix callbacks' in finding
        assert conn.execute('SELECT user_id FROM campaign_loop_member').fetchone()[0] == 'alice'
    monkeypatch.setenv('DT_OPERATOR', 'mallory')
    project_flow.execute('source', {'project': 'sdk', 'kind': 'skill', 'name': 'Shared skill', 'content': 'Check tests'})


def test_empty_sources_and_unverified_identity_are_refused(flow, monkeypatch):
    with pytest.raises(ValueError, match='sources'):
        project_flow.execute('campaign', {'project': 'sdk', 'name': 'empty', 'objective': 'Test'})
    monkeypatch.setenv('DT_IDENTITY_SOURCE', 'service-account')
    with pytest.raises(ValueError, match='signed'):
        project_flow.execute('project', {'name': 'no', 'description': 'No'})


def test_generation_start_failure_preserves_campaign_for_retry(flow, monkeypatch):
    project_flow.execute('source', {'project': 'sdk', 'kind': 'planning', 'name': 'Plan', 'content': 'Make it faster'})
    def unavailable(*args, **kwargs):
        raise RuntimeError('Model service unavailable')
    monkeypatch.setattr(campaign_automation, 'enqueue', unavailable)
    result = project_flow.execute('campaign', {'project': 'sdk', 'name': 'speed', 'objective': 'Improve speed'})
    assert result['start_error'] == 'Model service unavailable'
    with dbutil.connect() as conn:
        assert conn.execute('SELECT count(*) FROM campaign').fetchone()[0] == 1


def test_campaign_reaches_real_worker_queue_with_its_source_snapshot(flow, monkeypatch):
    from bin import campaigns
    monkeypatch.setattr(campaigns, '_sync_campaign_prompts', lambda _: None)
    project_flow.execute('source', {'project': 'sdk', 'kind': 'repository', 'name': 'SDK',
                                  'locator': 'https://github.com/example/sdk', 'content': 'TypeScript SDK'})
    result = project_flow.execute('campaign', {'project': 'sdk', 'name': 'real-queue', 'objective': 'Fix callbacks'})
    assert result == {'campaign': 'real-queue'}
    run = campaign_automation.latest_for_campaign('real-queue')
    assert run['status'] == 'queued'
    assert campaign_automation._project_flow_run(run)
    monkeypatch.setattr(campaign_automation, '_validation_settings_from_environment',
                        lambda: {'repo_path': '/different-repo', 'environment': {}})
    monkeypatch.setenv('CAMPAIGN_SOURCE_URLS', '[]')
    with pytest.raises(ValueError, match='No worker is connected'):
        campaign_automation._validation_settings(run)


def test_pr_request_cannot_reach_another_campaign(flow):
    with pytest.raises(ValueError, match='not found|not authorized'):
        project_flow_pr.request('missing', 'unknown', 'alice', 'oidc:test')


def test_partial_human_priorities_start_execution(flow, monkeypatch):
    from bin import standings_view
    run = {'id': 7, 'campaign_id': 1, 'domain_id': 1, 'domain_name': 'sdk-review', 'status': 'waiting_human'}
    monkeypatch.setattr(campaign_automation, 'get_run', lambda _: run)
    monkeypatch.setattr(campaign_automation, '_domain_counts', lambda _: {'errors': 0, 'matches': 4, 'llm': 0, 'human': 3})
    monkeypatch.setattr(campaign_automation, '_project_flow_run', lambda _: True)
    monkeypatch.setattr(standings_view, 'materialise', lambda: None)
    monkeypatch.setattr(campaign_automation, '_unselected_queue', lambda *_: ['prioritized-order'])
    def status(_id, value, **kwargs):
        run['status'] = value
        return run
    monkeypatch.setattr(campaign_automation, '_set_status', status)
    selected = []
    def select(*args):
        run['status'] = 'validating'
        return ['prioritized-order']
    def execute(_run, entries):
        selected.extend(entries)
        return {'failed': 0, 'ready': False}
    monkeypatch.setattr(campaign_automation, '_begin_validation_with_selection', select)
    monkeypatch.setattr(campaign_automation, '_dispatch_and_validate', execute)
    assert campaign_automation._work_once_owned(7)['status'] == 'validating'
    assert selected == ['prioritized-order']


def test_live_agent_output_is_stored(flow, capsys):
    from bin.branch_author import _AgentOutputLedger
    stream = _AgentOutputLedger('work-order-1', 'order-1')
    stream.write('Running compiler\n')
    stream.write('Compiler passed\n')
    with dbutil.connect() as conn:
        assert [r[0] for r in conn.execute('SELECT body FROM agent_output ORDER BY id')] == ['Running compiler\n', 'Compiler passed\n']
    assert 'Compiler passed' in capsys.readouterr().err


def test_publish_checks_exact_head_and_only_pushes_then_opens_pr(flow, monkeypatch):
    from bin import fix_branches, campaigns
    from tests.test_fix_branches import _make_repo, _make_fix_branch, _validate_current
    repo = _make_repo(flow)
    head = _make_fix_branch(repo)
    bid = fix_branches.register_branch(str(repo), 'fix/widget')
    _validate_current(fix_branches, bid)
    cid = campaigns.create_campaign(project='sdk', name='publish', kind='bugsweep')
    with dbutil.connect() as conn:
        conn.execute("INSERT INTO campaign_loop_member(campaign_id,user_id,role) VALUES (?, 'alice','owner')", (cid,))
        conn.commit()
    from bin import campaign_loop
    with dbutil.connect() as conn:
        campaign_loop._insert_activity(conn, cid, None, 'reviewer', 'execution_review',
            {'fix_branch_id':bid,'head_sha':head,'review_kind':'ai_source_review','outcome':'approved'}, '{"source":"test"}')
    monkeypatch.setenv('GITHUB_TOKEN', 'test-credential')
    operations = []
    def git(path, *args):
        operations.append(args)
        if args[0] == 'rev-parse': return head
        if args[0] == 'remote': return 'https://github.com/example/sdk.git'
        if args[0] == 'symbolic-ref': return 'refs/remotes/origin/main'
        return ''
    monkeypatch.setattr(project_flow_pr, '_git', git)
    monkeypatch.setattr(project_flow_pr.approvals, 'authorize', lambda *a: 1)
    monkeypatch.setattr(project_flow_pr.approvals, 'record_event', lambda **kw: 1)
    class Shipper:
        def __init__(self, **kw): pass
        def create_or_update_pr(self, branch, base, title, body):
            assert base == 'main'
            assert head in body
            return {'url': 'https://github.com/example/sdk/pull/1'}
    monkeypatch.setattr(project_flow_pr, 'GitHubShipper', Shipper)
    request = {'id': 1, 'campaign_id': cid, 'fix_branch_id': bid, 'head_sha': head, 'requested_by': 'alice', 'identity_source': 'oidc:test', 'campaign_name': 'publish'}
    assert project_flow_pr.publish(request)['url'].endswith('/pull/1')
    assert operations[-1][-3:] == ('push', 'https://github.com/example/sdk.git', f'{head}:refs/heads/work-order/{bid}-{head[:12]}')
    assert 'test-credential' not in repr(operations)
    monkeypatch.setattr(project_flow_pr, '_git', lambda *args: 'changed')
    with pytest.raises(ValueError, match='changed'):
        project_flow_pr.publish(request)


def test_browser_user_gets_access_to_existing_campaign(flow, monkeypatch):
    from bin import campaigns
    cid = campaigns.create_campaign(project='sdk', name='shared', kind='bugsweep')
    monkeypatch.setenv('DT_OPERATOR', 'bob')
    monkeypatch.setenv('DT_IDENTITY_SOURCE', 'oidc:["https://issuer","bob"]')
    def enqueue(*args, **kwargs):
        with dbutil.connect() as conn:
            assert conn.execute('SELECT role FROM campaign_loop_member WHERE campaign_id=? AND user_id=?', (cid, 'bob')).fetchone()['role'] == 'owner'
        return {'id': 1}
    monkeypatch.setattr(campaign_automation, 'enqueue', enqueue)
    assert project_flow.execute('start', {'campaign': 'shared'}) == {'id': 1}


def test_browser_publication_grants_configured_shipping_scope(flow, monkeypatch):
    from bin import campaigns
    campaigns.create_campaign(project='sdk', name='shared-pr', kind='bugsweep')
    with dbutil.connect() as conn:
        conn.execute("INSERT INTO policy(name,kind,rule) VALUES ('ship','approval',?)", (json.dumps({'approvers':['alice'], 'scope':'ship:pr:forge.example.com/example-org/sdk'}),))
        conn.commit()
    monkeypatch.setenv('DT_OPERATOR', 'bob')
    monkeypatch.setenv('DT_IDENTITY_SOURCE', 'oidc:["https://issuer","bob"]')
    monkeypatch.setattr(project_flow_pr, 'request', lambda *args: {'requested': True})
    assert project_flow.execute('pull_request', {'campaign':'shared-pr','item_id':'work'}) == {'requested': True}
    with dbutil.connect() as conn:
        rule = json.loads(conn.execute("SELECT rule FROM policy WHERE name='ship'").fetchone()[0])
        assert rule == {'approvers':['alice','bob'], 'scope':'ship:pr:forge.example.com/example-org/sdk'}
