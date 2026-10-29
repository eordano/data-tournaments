"""Publish exact tested work-order bundles to Forge using the existing SSH identity.

The agent worker exports a small Git bundle. This separate process owns publishing
access; it never executes agent code or exposes its SSH key to the worker.
"""
import grp
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from bin import approvals, dbutil, forge_config


def _git(repo, *args):
    return subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', '-C', str(repo), *args],
                          capture_output=True, text=True, check=True, timeout=120).stdout.strip()


def _bundle_path(request_id):
    return Path(os.environ['DATA_TOURNAMENTS_HOME'])/'pr-bundles'/f'{int(request_id)}.bundle'


def _validated(row):
    from bin.project_flow_pr import check_recorded_review
    with dbutil.connect() as conn:
        branch = conn.execute('SELECT * FROM fix_branch WHERE id=?', (row['fix_branch_id'],)).fetchone()
        validation = conn.execute('SELECT passed,tested_sha FROM fix_branch_validation WHERE fix_branch_id=? ORDER BY id DESC LIMIT 1', (row['fix_branch_id'],)).fetchone()
        check_recorded_review(conn, row['campaign_id'], row['fix_branch_id'], row['head_sha'])
        member = conn.execute("SELECT 1 FROM campaign_loop_member WHERE campaign_id=? AND user_id=? AND role IN ('owner','editor')", (row['campaign_id'], row['requested_by'])).fetchone()
    if not branch or not member or not validation or not validation['passed'] or validation['tested_sha'] != row['head_sha'] or branch['head_sha'] != row['head_sha']:
        raise ValueError('Current work-order authorization or exact-head validation no longer matches')
    return dict(branch)


def _publication_route(branch):
    """Choose only operator-configured destinations, never agent-provided URLs."""
    repo = Path(branch['repo_path']).resolve()
    routes = json.loads(os.environ.get('CAMPAIGN_FORGE_ROUTES', '{}'))
    for path, route in routes.items():
        if Path(path).resolve() == repo:
            return route
    if routes or repo != Path(os.environ['CAMPAIGN_WORKER_REPO']).resolve():
        raise ValueError('Work order belongs to a different repository worker')
    return {'repository': os.environ.get('CAMPAIGN_FORGE_REPOSITORY', ''),
            'source': os.environ.get('CAMPAIGN_FORGE_SOURCE', ''), 'base_branch': 'main'}


def prepare_once():
    with dbutil.connect() as conn:
        row = conn.execute("SELECT p.* FROM work_order_pr p LEFT JOIN work_order_pr_bundle b ON b.request_id=p.id WHERE p.state='queued' AND b.request_id IS NULL ORDER BY p.id LIMIT 1").fetchone()
    if not row:
        return
    row = dict(row)
    temporary = None
    try:
        branch = _validated(row)
        _publication_route(branch)
        if _git(branch['repo_path'], 'rev-parse', 'refs/heads/'+branch['branch_name']) != row['head_sha']:
            raise ValueError('Branch changed after publication was requested')
        target = _bundle_path(row['id'])
        target.parent.mkdir(mode=0o2750, exist_ok=True)
        group = grp.getgrnam('data-tournaments-db').gr_gid
        if target.parent.stat().st_uid == os.geteuid():
            os.chown(target.parent, -1, group)
            os.chmod(target.parent, 0o2750)
        fd, temporary = tempfile.mkstemp(dir=target.parent, prefix='.bundle-')
        os.close(fd)
        _git(branch['repo_path'], 'bundle', 'create', temporary, 'refs/heads/'+branch['branch_name'], '^'+branch['base_sha'])
        if Path(temporary).stat().st_size > 64 * 1024 * 1024:
            raise ValueError('Work-order publication bundle exceeds 64 MiB')
        digest = hashlib.sha256(Path(temporary).read_bytes()).hexdigest()
        os.chown(temporary, -1, group)
        os.chmod(temporary, 0o640)
        os.replace(temporary, target)
        with dbutil.connect() as conn:
            conn.execute('INSERT OR IGNORE INTO work_order_pr_bundle(request_id,head_sha,base_sha,digest) VALUES (?,?,?,?)', (row['id'], row['head_sha'], branch['base_sha'], digest))
            conn.commit()
    except Exception as exc:
        _blocked(row['id'], str(exc) if isinstance(exc, ValueError) else 'Could not prepare the tested commit for publication')
    finally:
        if temporary:
            Path(temporary).unlink(missing_ok=True)


def _blocked(request_id, error):
    with dbutil.connect() as conn:
        conn.execute("UPDATE work_order_pr SET state='blocked',error=? WHERE id=?", (error, request_id))
        conn.commit()


def _push(repo, target, head, request_id, title, body, base_branch="main"):
    # Fixed host + validated owner/repository. No user-provided SSH command or URL.
    if not re.fullmatch(r'[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+', target):
        raise ValueError('Invalid Forge publication repository')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*', base_branch):
        raise ValueError('Invalid Forge base branch')
    title = ' '.join(title.split())[:180]
    result = subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', '-C', str(repo), 'push',
        f'{forge_config.ssh_user()}@{forge_config.host()}:{target}.git', f'{head}:refs/for/{base_branch}',
        '-o', f'topic=work-order-{request_id}-{head[:12]}', '-o', f'title={title}',
        '-o', 'description='+' '.join(body.split())],
        capture_output=True, text=True, timeout=120)
    output = result.stdout+'\n'+result.stderr
    url = re.search(re.escape(forge_config.origin()+'/'+target)+r'/pulls/[0-9]+', output)
    if result.returncode or not url:
        raise ValueError('Forge did not confirm a pull request URL; retry or check publisher logs')
    return url[0]


def publish(row):
    branch = _validated(row)
    route = _publication_route(branch)
    target = route['repository']
    for action in ('push', 'pr'):
        scope = f'ship:{action}:{forge_config.host()}/{target}'
        policy = approvals.authorize(row['requested_by'], scope)
        approvals.record_event(workflow_id=scope, decision='approved', approver=row['requested_by'], reason=f"Work order {row['id']} at {row['head_sha']}", policy_id=policy, identity_source=row['identity_source'])
    with dbutil.connect() as conn:
        bundle = dict(conn.execute('SELECT * FROM work_order_pr_bundle WHERE request_id=?', (row['id'],)).fetchone())
        title_row = conn.execute("SELECT json_extract(g.payload,'$.title') AS title FROM work_dispatch d JOIN generated_work_order g ON g.domain_id=d.domain_id AND g.item_id=d.item_id WHERE d.fix_branch_id=? ORDER BY d.id DESC LIMIT 1", (branch['id'],)).fetchone()
    if bundle['head_sha'] != row['head_sha'] or bundle['base_sha'] != branch['base_sha']:
        raise ValueError('Prepared commit does not match the validated work order')
    for sha in (bundle['head_sha'], bundle['base_sha']):
        if not re.fullmatch('[0-9a-f]{40}', sha):
            raise ValueError('Invalid commit identity')
    source = Path(route['source'])
    if not str(source).startswith('/nix/store/'):
        raise ValueError('Publisher base must come from the configured immutable source')
    with tempfile.TemporaryDirectory(prefix='forge-pr-') as temporary:
        root = Path(temporary)
        bundle_file = root/'request.bundle'
        if _bundle_path(row['id']).stat().st_size > 64 * 1024 * 1024:
            raise ValueError('Work-order publication bundle exceeds 64 MiB')
        shutil.copyfile(_bundle_path(row['id']), bundle_file)
        if hashlib.sha256(bundle_file.read_bytes()).hexdigest() != bundle['digest']:
            raise ValueError('Prepared commit bundle changed')
        repo = root/'repo.git'
        _git(root, 'init', '--bare', str(repo))
        _git(repo, '-c', 'safe.directory='+str(source), 'fetch', '--no-tags', str(source), bundle['base_sha'])
        _git(repo, 'bundle', 'verify', str(bundle_file))
        _git(repo, 'fetch', '--no-tags', str(bundle_file), 'refs/heads/'+branch['branch_name'])
        if _git(repo, 'rev-parse', 'FETCH_HEAD') != row['head_sha']:
            raise ValueError('Imported commit differs from the tested commit')
        _validated(row)
        return _push(repo, target, row['head_sha'], row['id'],
                     title_row['title'] if title_row else branch['branch_name'],
                     f"Tested commit {row['head_sha']}. Work order: {forge_config.public_url()}/campaigns/{row['campaign_name']}",
                     base_branch=route['base_branch'])


def work_once():
    with dbutil.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute("SELECT p.*,c.name AS campaign_name FROM work_order_pr p JOIN campaign c ON c.id=p.campaign_id JOIN work_order_pr_bundle b ON b.request_id=p.id WHERE p.state='queued' ORDER BY p.id LIMIT 1").fetchone()
        if not row:
            return
        row = dict(row)
        conn.execute("UPDATE work_order_pr SET state='running',error='' WHERE id=?", (row['id'],))
        conn.commit()
    try:
        url = publish(row)
        with dbutil.connect() as conn:
            conn.execute("UPDATE work_order_pr SET state='complete',url=? WHERE id=?", (url, row['id']))
            conn.commit()
    except approvals.ApprovalDenied:
        _blocked(row['id'], 'This signed-in account needs Forge publishing permission for this repository')
    except Exception as exc:
        _blocked(row['id'], str(exc) if isinstance(exc, ValueError) else f'{type(exc).__name__}: Forge publication failed')


if __name__ == '__main__':
    from bin import project_flow_pr
    project_flow_pr.recover_interrupted()
    work_once()
