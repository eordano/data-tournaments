import fcntl

import pytest

from bin import dbutil
from bin.draft_checkpoint import capture
from tests.test_fix_branches import _make_repo, _git


@pytest.fixture
def draft(tmp_data_home, tmp_path):
    repo = _make_repo(tmp_path)
    head = _git(repo, 'rev-parse', 'HEAD')
    worktree = dbutil.data_home() / 'repair-worktrees' / ('a' * 64)
    worktree.parent.mkdir(parents=True)
    _git(repo, 'worktree', 'add', '--detach', str(worktree), head)
    (worktree / 'README.md').write_text('agent draft')
    (worktree / 'test.txt').write_text('agent test')
    return repo, worktree, head


def test_capture_preserves_worktree_index_and_candidate_refs(draft):
    repo, worktree, head = draft
    index = _git(worktree, 'write-tree')
    refs = _git(repo, 'show-ref', '--heads')
    result = capture(repo, worktree, head, ['README.md', 'test.txt'], 'b' * 64)
    assert result['agent_completed'] is False
    assert result['positive_training_signal'] is False
    assert result['promotion_allowed'] is False
    assert _git(worktree, 'write-tree') == index
    assert _git(repo, 'show-ref', '--heads') == refs
    assert _git(worktree, 'rev-parse', 'HEAD') == head
    assert _git(repo, 'show', result['snapshot_sha'] + ':test.txt') == 'agent test'
    assert (worktree / 'test.txt').read_text() == 'agent test'
    assert capture(repo, worktree, head, ['README.md', 'test.txt'], 'b' * 64) == result


def test_capture_refuses_scope_escape_and_stale_head(draft):
    repo, worktree, head = draft
    with pytest.raises(ValueError, match='write scope'):
        capture(repo, worktree, head, ['README.md'], 'b' * 64)
    with pytest.raises(ValueError, match='head differs'):
        capture(repo, worktree, '0' * 40, ['README.md', 'test.txt'], 'b' * 64)
    assert not (dbutil.data_home() / 'incomplete-drafts').exists()


def test_capture_does_not_race_running_repair(draft):
    repo, worktree, head = draft
    directory = dbutil.data_home() / 'author-transition-locks'
    directory.mkdir()
    with (directory / (worktree.name + '.lock')).open('a+') as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        with pytest.raises(ValueError, match='active agent'):
            capture(repo, worktree, head, ['README.md', 'test.txt'], 'b' * 64)


def test_capture_includes_deletions_and_preserves_staged_edits(draft):
    repo, worktree, head = draft
    _git(worktree, 'add', 'test.txt')
    index = _git(worktree, 'write-tree')
    (worktree / 'README.md').unlink()
    result = capture(repo, worktree, head, ['README.md', 'test.txt'], 'b' * 64)
    assert result['changed_paths'] == ['README.md', 'test.txt']
    assert 'README.md' not in _git(repo, 'ls-tree', '--name-only', result['snapshot_sha']).splitlines()
    assert _git(worktree, 'write-tree') == index
    assert not (worktree / 'README.md').exists()


def test_capture_rejects_empty_draft(draft):
    repo, worktree, head = draft
    _git(worktree, 'restore', 'README.md')
    (worktree / 'test.txt').unlink()
    with pytest.raises(ValueError, match='no source changes'):
        capture(repo, worktree, head, ['README.md', 'test.txt'], 'b' * 64)
    assert not (dbutil.data_home() / 'incomplete-drafts').exists()


@pytest.mark.parametrize('log_store', ['cas', 'campaign-vm-logs'])
def test_native_draft_uses_pool_queue_without_advancing_candidate(draft, monkeypatch, log_store):
    import hashlib
    import json
    from bin import branch_author, catalog, fix_branches
    from bin.draft_checkpoint import enqueue_native
    from tests.test_unity_validation import environment

    repo, worktree, head = draft
    transcript = b'agent retained edits after failed session'
    transcript_sha = hashlib.sha256(transcript).hexdigest()
    if log_store == 'cas':
        catalog.cas_write(transcript_sha, transcript)
    else:
        log_path = dbutil.data_home() / log_store / transcript_sha[:2] / transcript_sha
        log_path.parent.mkdir(parents=True)
        log_path.write_bytes(transcript)
    result = capture(repo, worktree, head, ['README.md', 'test.txt'], transcript_sha)
    branch = dict(id=1, repo_path=str(repo), head_sha=head, base_sha=head)
    monkeypatch.setattr(fix_branches, 'get_branch', lambda _: dict(branch))
    monkeypatch.setattr(branch_author, '_original_workorder_scope', lambda _: ['README.md', 'test.txt'])
    with dbutil.connect() as conn:
        conn.execute('CREATE TABLE fix_branch(id INTEGER PRIMARY KEY, head_sha TEXT, repo_path TEXT)')
        conn.execute('INSERT INTO fix_branch VALUES (1,?,?)', (head, str(repo)))
    env = dict(environment(), source_revision=head)
    jobs = enqueue_native(1, result['manifest_sha256'], env)
    assert len(jobs) == 2
    assert {j['platform'] for j in jobs} == {'windows', 'macos'}
    assert all(j['state'] == 'queued' and j['head_sha'] == result['snapshot_sha'] for j in jobs)
    assert enqueue_native(1, result['manifest_sha256'], env) == jobs
    from bin.draft_checkpoint import queue_failure_feedback
    error = RuntimeError('author failed; log sha256:' + transcript_sha)
    error.retained_repair_worktree = str(worktree)
    queued_feedback = queue_failure_feedback(1, error, env)
    assert queued_feedback['state'] == 'queued'
    assert queued_feedback['job_ids'] == [job['id'] for job in jobs]
    assert queued_feedback['positive_training_signal'] is False
    with dbutil.connect() as conn:
        assert conn.execute('SELECT head_sha FROM fix_branch').fetchone()[0] == head
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert 'branch_validation' not in tables
        assert conn.execute('SELECT COUNT(*) FROM incomplete_draft_native_job').fetchone()[0] == 2
    bundle = catalog.cas_path(jobs[0]['bundle_digest'])
    assert _git(repo, 'bundle', 'list-heads', str(bundle)).split()[0] == result['snapshot_sha']
    from bin.draft_checkpoint import feedback_for_worktree
    assert feedback_for_worktree(1, worktree) is None
    log = b'Assets/Light.cs(191,55): error CS1061: missing Width'
    log_sha = hashlib.sha256(log).hexdigest()
    catalog.cas_write(log_sha, log)
    with dbutil.connect() as conn:
        conn.execute("UPDATE unity_validation_job SET state='failed',log_digest=? WHERE id=?",
                     (log_sha, jobs[0]['id']))
    feedback = feedback_for_worktree(1, worktree)
    assert feedback['snapshot_sha'] == result['snapshot_sha']
    assert feedback['manifest_sha256'] == result['manifest_sha256']
    assert feedback['checks'][0]['log'] == log.decode()
    assert feedback['checks'][0]['job_id'] == jobs[0]['id']
    from bin.draft_checkpoint import restore_checked_draft
    resumed = worktree.parent / ('c' * 64)
    _git(repo, 'worktree', 'add', '--detach', str(resumed), head)
    restored = restore_checked_draft(1, resumed)
    assert restored['manifest_sha256'] == result['manifest_sha256']
    assert (resumed / 'test.txt').read_text() == 'agent test'
    assert _git(resumed, 'rev-parse', 'HEAD') == head
    (resumed / 'test.txt').write_text('newer agent work')
    assert restore_checked_draft(1, resumed) is None
    assert (resumed / 'test.txt').read_text() == 'newer agent work'
    (worktree / 'test.txt').write_text('new edits not yet checked')
    assert feedback_for_worktree(1, worktree) is None
    (worktree / 'test.txt').write_text('agent test')
    branch['head_sha'] = 'c' * 40
    with pytest.raises(ValueError, match='candidate moved'):
        enqueue_native(1, result['manifest_sha256'], env)
    branch['head_sha'] = head
    path = dbutil.data_home() / 'incomplete-drafts' / result['manifest_sha256'] / 'manifest.json'
    altered = json.loads(path.read_bytes())
    altered['promotion_allowed'] = True
    path.write_text(json.dumps(altered))
    with pytest.raises(ValueError, match='manifest digest'):
        enqueue_native(1, result['manifest_sha256'], env)


def test_failure_feedback_preserves_original_error_when_capture_fails(monkeypatch):
    from bin import draft_checkpoint, fix_branches
    error = RuntimeError('backend failed; log sha256:' + 'b' * 64)
    error.retained_repair_worktree = '/missing/draft'
    monkeypatch.setattr(fix_branches, 'get_branch', lambda _: {'repo_path': '/repo', 'head_sha': 'a' * 40})
    monkeypatch.setattr(draft_checkpoint.branch_author, '_original_workorder_scope', lambda _: ['src/'])
    result = draft_checkpoint.queue_failure_feedback(1, error, {})
    assert result['state'] == 'unavailable'
    assert result['error_type'] == 'ValueError'
    assert str(error).startswith('backend failed')
