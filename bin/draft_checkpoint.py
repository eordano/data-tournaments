"""Capture incomplete agent edits for checks without advancing a candidate branch."""
from __future__ import annotations

import fcntl
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

from bin import branch_author, dbutil
from bin.workorder import canonical_workorder_files, workorder_scope_violations


def capture(repo, worktree, expected_head, files, transcript_sha256):
    """Snapshot an idle draft; the caller must bind scope and transcript to its run.

    This records a supplied transcript identity, not verification of its contents.
    It neither queues validation nor changes campaign or candidate state.
    """
    worktree = Path(worktree)
    parent = dbutil.data_home() / 'repair-worktrees'
    if (worktree.parent != parent or worktree.is_symlink()
            or not re.fullmatch('[a-f0-9]{64}', worktree.name)
            or not re.fullmatch('[a-f0-9]{40}', expected_head)
            or not re.fullmatch('[a-f0-9]{64}', transcript_sha256)):
        raise ValueError('Expected a retained repair worktree and exact evidence identities')
    rules = canonical_workorder_files(files)
    lock_dir = dbutil.data_home() / 'author-transition-locks'
    lock_dir.mkdir(parents=True, exist_ok=True)
    with (lock_dir / (worktree.name + '.lock')).open('a+') as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError('Repair draft is still owned by an active agent') from exc
        control = branch_author._capture_worktree_git(worktree, str(repo))
        with tempfile.TemporaryDirectory() as temporary:
            env = branch_author._git_env()
            env.update(GIT_INDEX_FILE=str(Path(temporary) / 'index'),
                       GIT_AUTHOR_NAME='Incomplete draft checkpoint',
                       GIT_COMMITTER_NAME='Incomplete draft checkpoint',
                       GIT_AUTHOR_DATE='2000-01-01T00:00:00Z', GIT_COMMITTER_DATE='2000-01-01T00:00:00Z')
            def git(*args, data=None):
                return subprocess.check_output(branch_author._worktree_git_argv(control, *args),
                                               input=data, env=env, cwd=worktree, timeout=60)
            if git('rev-parse', 'HEAD').decode().strip() != expected_head:
                raise ValueError('Repair draft head differs from the expected candidate')
            git('read-tree', expected_head)
            git('add', '-A', '--', '.')
            paths = [p.decode() for p in git('diff', '--cached', '--no-renames', '--name-only', '-z',
                                           expected_head, '--').split(b'\0') if p]
            outside, _ = workorder_scope_violations(paths, rules)
            if outside:
                raise ValueError('Incomplete draft exceeds its write scope: ' + repr(outside))
            if not paths:
                raise ValueError('Incomplete draft has no source changes to validate')
            patch = git('diff', '--cached', '--binary', '--no-ext-diff', '--no-textconv', expected_head, '--')
            tree = git('write-tree').decode().strip()
            head = git('commit-tree', tree, '-p', expected_head,
                       data=b'Incomplete agent draft for validation only; not agent completion\n').decode().strip()
            manifest = {'kind': 'incomplete-agent-draft-v1', 'parent_sha': expected_head,
                        'snapshot_sha': head, 'tree_sha': tree, 'changed_paths': paths,
                        'write_scope': rules, 'patch_sha256': hashlib.sha256(patch).hexdigest(),
                        'transcript_sha256': transcript_sha256, 'draft_identity': worktree.name,
                        'agent_completed': False, 'registered_candidate_advanced': False,
                        'positive_training_signal': False, 'promotion_allowed': False}
            encoded = json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode()
            digest = hashlib.sha256(encoded).hexdigest()
            ref = 'refs/workflows/incomplete-drafts/' + digest
            git('update-ref', ref, head)
            directory = dbutil.data_home() / 'incomplete-drafts' / digest
            directory.mkdir(parents=True, mode=0o700, exist_ok=True)
            (directory / 'manifest.json').write_bytes(encoded)
            (directory / 'draft.patch').write_bytes(patch)
            return dict(manifest, manifest_sha256=digest, ref=ref, directory=str(directory))


def enqueue_native(fix_branch_id, manifest_sha256, environment):
    """Queue compiler feedback under the existing pool leases, without validation credit."""
    from bin import catalog, fix_branches, unity_validation as uv

    if not re.fullmatch('[a-f0-9]{64}', manifest_sha256):
        raise ValueError('Invalid draft manifest identity')
    directory = dbutil.data_home() / 'incomplete-drafts' / manifest_sha256
    encoded = (directory / 'manifest.json').read_bytes()
    if hashlib.sha256(encoded).hexdigest() != manifest_sha256:
        raise ValueError('Draft manifest digest mismatch')
    manifest = json.loads(encoded)
    if manifest['kind'] != 'incomplete-agent-draft-v1' or any(
            manifest[key] is not False for key in (
                'agent_completed', 'registered_candidate_advanced',
                'positive_training_signal', 'promotion_allowed')):
        raise ValueError('Expected an explicitly incomplete draft')
    branch = fix_branches.get_branch(fix_branch_id)
    if branch['head_sha'] != manifest['parent_sha']:
        raise ValueError('Registered candidate moved after draft capture')
    if branch_author._original_workorder_scope(fix_branch_id) != manifest['write_scope']:
        raise ValueError('Draft scope differs from original authoring')
    digest, _, _ = uv.fingerprint(uv.COMMANDS, environment)
    if environment['adapter_digest'] != uv.adapter_digest():
        raise ValueError('Unity adapter differs from its pinned contract')
    if branch['base_sha'] != environment['source_revision']:
        raise ValueError('Draft base differs from native pool revision')
    transcript = manifest['transcript_sha256']
    if not re.fullmatch('[a-f0-9]{64}', transcript):
        raise ValueError('Invalid transcript identity')
    transcript_path = catalog.cas_path(transcript)
    if not transcript_path.exists():
        transcript_path = dbutil.data_home() / 'campaign-vm-logs' / transcript[:2] / transcript
    if hashlib.sha256(transcript_path.read_bytes()).hexdigest() != transcript:
        raise ValueError('Draft transcript digest mismatch')
    repo = branch['repo_path']
    ref = 'refs/workflows/incomplete-drafts/' + manifest_sha256
    head = manifest['snapshot_sha']
    if uv._git(repo, 'rev-parse', ref) != head:
        raise ValueError('Draft snapshot ref moved')
    if uv._git(repo, 'rev-list', '--parents', '-n', '1', head) != head + ' ' + branch['head_sha']:
        raise ValueError('Draft snapshot parent differs from candidate')
    paths = uv._git(repo, 'diff', '--no-renames', '--name-only', '-z', branch['head_sha'], head, '--').split('\0')
    paths = [p for p in paths if p]
    outside, _ = workorder_scope_violations(paths, manifest['write_scope'])
    if outside or paths != manifest['changed_paths']:
        raise ValueError('Draft snapshot exceeds recorded scope')
    with tempfile.TemporaryDirectory() as temporary:
        bundle = Path(temporary) / 'draft.bundle'
        uv._git(repo, 'bundle', 'create', str(bundle), ref, '^' + branch['base_sha'])
        if bundle.stat().st_size > 64 * 1024 * 1024:
            raise ValueError('Draft bundle exceeds 64 MiB')
        body = bundle.read_bytes()
        bundle_digest = hashlib.sha256(body).hexdigest()
        catalog.cas_write(bundle_digest, body)
    uv.init()
    with dbutil.connect() as conn:
        conn.execute('CREATE TABLE IF NOT EXISTS incomplete_draft_native_job ('
                     'job_id INTEGER PRIMARY KEY REFERENCES unity_validation_job(id), '
                     'manifest_sha256 TEXT NOT NULL)')
        conn.execute('BEGIN IMMEDIATE')
        current = conn.execute('SELECT head_sha FROM fix_branch WHERE id=?', (fix_branch_id,)).fetchone()
        if current is None or current['head_sha'] != branch['head_sha']:
            raise ValueError('Registered candidate moved before draft queueing')
        for platform in ('windows', 'macos'):
            conn.execute('INSERT OR IGNORE INTO unity_validation_job '
                         '(fix_branch_id,head_sha,base_sha,platform,environment_digest,bundle_digest) '
                         'VALUES (?,?,?,?,?,?)',
                         (fix_branch_id, head, branch['base_sha'], platform, digest, bundle_digest))
            row = conn.execute("SELECT id FROM unity_validation_job WHERE fix_branch_id=? AND head_sha=? "
                               "AND platform=? AND environment_digest=? AND state!='blocked'",
                               (fix_branch_id, head, platform, digest)).fetchone()
            conn.execute('INSERT OR IGNORE INTO incomplete_draft_native_job VALUES (?,?)',
                         (row['id'], manifest_sha256))
        return [dict(row) for row in conn.execute(
            'SELECT j.* FROM unity_validation_job j JOIN incomplete_draft_native_job d ON d.job_id=j.id '
            'WHERE d.manifest_sha256=? ORDER BY j.id', (manifest_sha256,))]


def feedback_for_worktree(fix_branch_id, worktree):
    """Read exact-tree feedback while the repair caller owns its worktree lock."""
    from bin import catalog, fix_branches

    worktree = Path(worktree)
    if worktree.parent != dbutil.data_home() / 'repair-worktrees':
        return None
    with dbutil.connect(readonly=True) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='incomplete_draft_native_job'").fetchone() is None:
            return None
        rows = [dict(row) for row in conn.execute(
            "SELECT j.*,d.manifest_sha256 FROM unity_validation_job j "
            "JOIN incomplete_draft_native_job d ON d.job_id=j.id "
            "WHERE j.fix_branch_id=? AND j.state IN ('passed','failed') ORDER BY j.id DESC",
            (fix_branch_id,))]
    if not rows:
        return None
    branch = fix_branches.get_branch(fix_branch_id)
    control = branch_author._capture_worktree_git(worktree, branch['repo_path'])
    with tempfile.TemporaryDirectory() as temporary:
        env = branch_author._git_env()
        env['GIT_INDEX_FILE'] = str(Path(temporary) / 'index')
        def git(*args):
            return subprocess.check_output(branch_author._worktree_git_argv(control, *args),
                                           env=env, cwd=worktree, timeout=60).decode().strip()
        if git('rev-parse', 'HEAD') != branch['head_sha']:
            return None
        git('read-tree', branch['head_sha'])
        git('add', '-A', '--', '.')
        tree = git('write-tree')
    selected = None
    selected_snapshot = None
    feedback = []
    for row in rows:
        digest = row['manifest_sha256']
        if not re.fullmatch('[a-f0-9]{64}', digest):
            raise ValueError('Invalid draft feedback manifest identity')
        raw = (dbutil.data_home() / 'incomplete-drafts' / digest / 'manifest.json').read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError('Draft feedback manifest digest mismatch')
        manifest = json.loads(raw)
        if (manifest['tree_sha'] != tree or manifest['parent_sha'] != branch['head_sha']
                or manifest['snapshot_sha'] != row['head_sha']):
            continue
        if selected is not None and selected != digest:
            continue
        selected = digest
        selected_snapshot = manifest['snapshot_sha']
        log_digest = row['log_digest']
        if not re.fullmatch('[a-f0-9]{64}', log_digest or ''):
            raise ValueError('Draft feedback lacks immutable compiler log')
        body = catalog.cas_path(log_digest).read_bytes()
        if hashlib.sha256(body).hexdigest() != log_digest:
            raise ValueError('Draft compiler log digest mismatch')
        feedback.append(dict(job_id=row['id'], platform=row['platform'], state=row['state'],
                             log_digest=log_digest, log=body.decode('utf-8', errors='replace')))
    if not feedback:
        return None
    from bin import draft_regression, draft_test_feedback
    behavioral = draft_regression.feedback(fix_branch_id, selected)
    return dict(manifest_sha256=selected, snapshot_sha=selected_snapshot, tree_sha=tree,
                checks=feedback, behavioral=behavioral,
                test_run=draft_test_feedback.feedback(fix_branch_id, selected))


def restore_checked_draft(fix_branch_id, worktree):
    """Restore a checked snapshot into a clean repair checkout after a runtime change."""
    from bin import fix_branches

    worktree = Path(worktree)
    branch = fix_branches.get_branch(fix_branch_id)
    control = branch_author._capture_worktree_git(worktree, branch['repo_path'])
    if branch_author._worktree_git(control, 'status', '--porcelain'):
        return None
    with dbutil.connect(readonly=True) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='incomplete_draft_native_job'").fetchone() is None:
            return None
        rows = list(conn.execute(
            "SELECT d.manifest_sha256 FROM incomplete_draft_native_job d "
            "JOIN unity_validation_job j ON j.id=d.job_id WHERE j.fix_branch_id=? "
            "AND j.state IN ('passed','failed') ORDER BY j.id DESC", (fix_branch_id,)))
    for row in rows:
        digest = row['manifest_sha256']
        if not re.fullmatch('[a-f0-9]{64}', digest):
            raise ValueError('Invalid restore manifest identity')
        directory = dbutil.data_home() / 'incomplete-drafts' / digest
        raw = (directory / 'manifest.json').read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError('Restore manifest digest mismatch')
        manifest = json.loads(raw)
        if manifest['parent_sha'] != branch['head_sha']:
            continue
        if manifest['write_scope'] != branch_author._original_workorder_scope(fix_branch_id):
            raise ValueError('Restore scope differs from original authoring')
        if branch_author._worktree_git(control, 'rev-parse', 'HEAD') != branch['head_sha']:
            raise ValueError('Restore checkout differs from registered candidate')
        head = manifest['snapshot_sha']
        if not re.fullmatch('[a-f0-9]{40}', head):
            raise ValueError('Invalid restore snapshot identity')
        paths = branch_author._worktree_git(control, 'diff', '--no-renames', '--name-only',
                                            branch['head_sha'], head, '--').splitlines()
        outside, _ = workorder_scope_violations(paths, manifest['write_scope'])
        if outside:
            raise ValueError('Restore snapshot exceeds original scope')
        patch = (directory / 'draft.patch').read_bytes()
        if hashlib.sha256(patch).hexdigest() != manifest['patch_sha256']:
            raise ValueError('Restore patch digest mismatch')
        actual_patch = subprocess.check_output(branch_author._worktree_git_argv(
            control, 'diff', '--binary', '--no-ext-diff', '--no-textconv', branch['head_sha'], head, '--'),
            env=branch_author._git_env(), cwd=worktree, timeout=60)
        if patch != actual_patch:
            raise ValueError('Restore patch differs from snapshot')
        subprocess.run(branch_author._worktree_git_argv(control, 'apply', '--binary', '--'),
                       input=patch, env=branch_author._git_env(), cwd=worktree, check=True, timeout=60)
        feedback = feedback_for_worktree(fix_branch_id, worktree)
        if feedback is None or feedback['manifest_sha256'] != digest:
            raise ValueError('Restored draft lacks exact-tree compiler feedback')
        return feedback
    return None


def queue_failure_feedback(fix_branch_id, error, environment):
    """Best-effort compiler feedback, retaining the original authoring failure."""
    from bin import fix_branches

    worktree = getattr(error, 'retained_repair_worktree', None)
    transcripts = re.findall(r'log sha256:([a-f0-9]{64})', str(error))
    if not worktree or not transcripts:
        return {'state': 'unavailable', 'reason': 'No bound retained draft and transcript'}
    try:
        branch = fix_branches.get_branch(fix_branch_id)
        snapshot = capture(branch['repo_path'], worktree, branch['head_sha'],
                           branch_author._original_workorder_scope(fix_branch_id), transcripts[-1])
        jobs = enqueue_native(fix_branch_id, snapshot['manifest_sha256'], environment)
        return {'state': 'queued', 'manifest_sha256': snapshot['manifest_sha256'],
                'job_ids': [job['id'] for job in jobs], 'positive_training_signal': False}
    except Exception as exc:
        return {'state': 'unavailable', 'reason': str(exc)[:1000], 'error_type': type(exc).__name__}
