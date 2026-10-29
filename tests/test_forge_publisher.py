import hashlib
import json
from types import SimpleNamespace
import pytest
from bin import forge_publisher, dbutil, campaigns, fix_branches, dispatch
from tests.test_project_flow import flow
from tests.test_fix_branches import _make_repo, _make_fix_branch, _validate_current


@pytest.fixture
def prepared(flow, monkeypatch):
    repo = _make_repo(flow)
    head = _make_fix_branch(repo)
    bid = fix_branches.register_branch(str(repo), 'fix/widget')
    _validate_current(fix_branches, bid)
    dispatch.init()
    cid = campaigns.create_campaign(project='sdk', name='publish-forge', kind='bugsweep')
    with dbutil.connect() as conn:
        conn.execute("INSERT INTO campaign_loop_member(campaign_id,user_id,role) VALUES (?,'alice','owner')", (cid,))
        rid = conn.execute("INSERT INTO work_order_pr(campaign_id,fix_branch_id,head_sha,requested_by,identity_source) VALUES (?,?,?,'alice','oidc:test')", (cid,bid,head)).lastrowid
        conn.commit()
    monkeypatch.setenv('CAMPAIGN_WORKER_REPO', str(repo))
    monkeypatch.setattr(forge_publisher.os, 'chown', lambda *a: None)
    monkeypatch.setattr(forge_publisher.grp, 'getgrnam', lambda _: SimpleNamespace(gr_gid=1))
    from bin import campaign_loop
    with dbutil.connect() as conn:
        campaign_loop._insert_activity(conn, cid, None, 'reviewer', 'execution_review',
            {'fix_branch_id':bid,'head_sha':head,'review_kind':'ai_source_review','outcome':'approved'}, '{"source":"test"}')
    forge_publisher.prepare_once()
    with dbutil.connect() as conn:
        row = dict(conn.execute('SELECT * FROM work_order_pr WHERE id=?', (rid,)).fetchone())
        bundle = conn.execute('SELECT * FROM work_order_pr_bundle WHERE request_id=?', (rid,)).fetchone()
    assert row['state'] == 'queued', row['error']
    assert bundle['head_sha'] == head
    assert bundle['digest'] == hashlib.sha256(forge_publisher._bundle_path(rid).read_bytes()).hexdigest()
    row['campaign_name'] = 'publish-forge'
    monkeypatch.setenv('CAMPAIGN_FORGE_REPOSITORY', 'example-org/js-sdk-toolchain')
    monkeypatch.setenv('CAMPAIGN_FORGE_SOURCE', '/nix/store/test-sdk/repo')
    original = forge_publisher._git
    def git(path, *args):
        return original(path, *(str(repo) if a == '/nix/store/test-sdk/repo' else a for a in args))
    monkeypatch.setattr(forge_publisher, '_git', git)
    monkeypatch.setattr(forge_publisher.approvals, 'authorize', lambda *a: 1)
    monkeypatch.setattr(forge_publisher.approvals, 'record_event', lambda **kw: 1)
    return row


def test_broker_imports_exact_tested_commit_without_worker_credentials(prepared, monkeypatch):
    pushes = []
    def push(repo, target, head, request_id, title, body, base_branch="main"):
        assert forge_publisher._git(repo, 'rev-parse', 'FETCH_HEAD') == prepared['head_sha'] == head
        assert target == 'example-org/js-sdk-toolchain'
        assert 'publish-forge' in body
        pushes.append(head)
        return 'https://forge.example.com/example-org/js-sdk-toolchain/pulls/1'
    monkeypatch.setattr(forge_publisher, '_push', push)
    forge_publisher.work_once()
    with dbutil.connect() as conn:
        row = conn.execute('SELECT state,url FROM work_order_pr WHERE id=?', (prepared['id'],)).fetchone()
    assert row['state'] == 'complete'
    assert row['url'].endswith('/pulls/1')
    assert pushes == [prepared['head_sha']]


def test_tampered_bundle_never_reaches_forge(prepared, monkeypatch):
    forge_publisher._bundle_path(prepared['id']).write_bytes(b'tampered')
    monkeypatch.setattr(forge_publisher, '_push', lambda *args: pytest.fail('must not publish'))
    with pytest.raises(ValueError, match='bundle changed'):
        forge_publisher.publish(prepared)


def test_revoked_membership_never_reaches_forge(prepared, monkeypatch):
    with dbutil.connect() as conn:
        conn.execute("UPDATE campaign_loop_member SET role='viewer' WHERE campaign_id=?", (prepared['campaign_id'],))
        conn.commit()
    monkeypatch.setattr(forge_publisher, '_push', lambda *args: pytest.fail('must not publish'))
    with pytest.raises(ValueError, match='authorization'):
        forge_publisher.publish(prepared)


def test_agit_uses_fixed_host_and_requires_matching_confirmation(monkeypatch, tmp_path):
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout='', stderr='remote: https://forge.example.com/example-org/js-sdk-toolchain/pulls/5')
    monkeypatch.setattr(forge_publisher.subprocess, 'run', run)
    assert forge_publisher._push(tmp_path, 'example-org/js-sdk-toolchain', 'a'*40, 1, 'Fix callback', 'Verified').endswith('/pulls/5')
    assert 'a'*40+':refs/for/main' in calls[0]
    assert not any('force' in arg for arg in calls[0])
    with pytest.raises(ValueError, match='Invalid Forge'):
        forge_publisher._push(tmp_path, 'evil.example/repo/extra', 'a'*40, 1, 'x', 'x')


def test_missing_publication_permission_is_visible(prepared, monkeypatch):
    def denied(*args):
        raise forge_publisher.approvals.ApprovalDenied('not allowlisted')
    monkeypatch.setattr(forge_publisher.approvals, 'authorize', denied)
    forge_publisher.work_once()
    with dbutil.connect() as conn:
        row = conn.execute('SELECT state,error FROM work_order_pr WHERE id=?', (prepared['id'],)).fetchone()
    assert row['state'] == 'blocked'
    assert 'signed-in account needs Forge publishing permission' in row['error']


def test_unity_route_uses_own_source_and_dev_branch(prepared, monkeypatch):
    with dbutil.connect() as conn:
        branch = dict(conn.execute('SELECT * FROM fix_branch WHERE id=?', (prepared['fix_branch_id'],)).fetchone())
    monkeypatch.setenv('CAMPAIGN_WORKER_REPO', '/different/sdk-worker')
    monkeypatch.setenv('CAMPAIGN_FORGE_ROUTES', json.dumps({branch['repo_path']: {
        'repository': 'agents/unity-explorer',
        'source': '/nix/store/test-sdk/repo', 'base_branch': 'dev'}}))
    with dbutil.connect() as conn:
        conn.execute('DELETE FROM work_order_pr_bundle WHERE request_id=?', (prepared['id'],))
        conn.commit()
    forge_publisher.prepare_once()
    with dbutil.connect() as conn:
        assert conn.execute('SELECT state FROM work_order_pr WHERE id=?', (prepared['id'],)).fetchone()['state'] == 'queued'
        assert conn.execute('SELECT 1 FROM work_order_pr_bundle WHERE request_id=?', (prepared['id'],)).fetchone()
    calls = []
    def push(repo, target, head, request_id, title, body, base_branch='main'):
        assert forge_publisher._git(repo, 'rev-parse', 'FETCH_HEAD') == prepared['head_sha']
        calls.append((target, base_branch))
        return 'https://forge.example.com/agents/unity-explorer/pulls/2'
    monkeypatch.setattr(forge_publisher, '_push', push)
    forge_publisher.publish(prepared)
    assert calls == [('agents/unity-explorer', 'dev')]
    monkeypatch.setenv('CAMPAIGN_FORGE_ROUTES', json.dumps({'/unrelated': {}}))
    with pytest.raises(ValueError, match='different repository worker'):
        forge_publisher.publish(prepared)


def test_dev_push_and_invalid_branch(monkeypatch, tmp_path):
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout='', stderr='https://forge.example.com/agents/unity-explorer/pulls/2')
    monkeypatch.setattr(forge_publisher.subprocess, 'run', run)
    forge_publisher._push(tmp_path, 'agents/unity-explorer', 'a'*40, 2, 'Fix', 'Checks', 'dev')
    assert 'a'*40+':refs/for/dev' in calls[0]
    with pytest.raises(ValueError, match='Invalid Forge base branch'):
        forge_publisher._push(tmp_path, 'agents/unity-explorer', 'a'*40, 2, 'Fix', 'Checks', 'dev:main')
    assert len(calls) == 1


def test_recorded_negative_review_blocks_publication(prepared, monkeypatch):
    from bin import campaign_loop
    with dbutil.connect() as conn:
        campaign_loop._insert_activity(conn, prepared['campaign_id'], None, 'reviewer',
            'execution_review', {'fix_branch_id': prepared['fix_branch_id'],
             'head_sha': prepared['head_sha'], 'review_kind': 'ai_source_review',
             'outcome': 'needs_changes'}, '{"source":"test"}')
        conn.commit()
    monkeypatch.setattr(forge_publisher, '_push', lambda *args: pytest.fail('must not publish'))
    with pytest.raises(ValueError, match='Code review .* requires changes'):
        forge_publisher.publish(prepared)


def test_review_of_other_commit_does_not_block(prepared):
    from bin import campaign_loop
    with dbutil.connect() as conn:
        campaign_loop._insert_activity(conn, prepared['campaign_id'], None, 'reviewer',
            'execution_review', {'fix_branch_id': prepared['fix_branch_id'],
             'head_sha': '0'*40, 'review_kind': 'ai_source_review',
             'outcome': 'needs_changes'}, '{"source":"test"}')
        conn.commit()
    assert forge_publisher._validated(prepared)['head_sha'] == prepared['head_sha']


def test_approval_cannot_be_reused_for_a_different_commit(prepared):
    from bin.project_flow_pr import check_recorded_review
    with dbutil.connect() as conn, pytest.raises(ValueError, match='approving this exact commit'):
        check_recorded_review(conn, prepared['campaign_id'], prepared['fix_branch_id'], '0'*40)


def test_compiler_success_is_insufficient_even_after_code_review(prepared, monkeypatch):
    _validate_current(fix_branches, prepared['fix_branch_id'], red_cmd='', red_intended=0, red_observed=0)
    monkeypatch.setattr(forge_publisher, '_push', lambda *args: pytest.fail('must not publish'))
    with pytest.raises(ValueError, match='Behavioral regression evidence'):
        forge_publisher.publish(prepared)
