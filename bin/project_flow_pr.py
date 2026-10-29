"""Explicit PR-only publication of an exactly validated branch. Never merges or deploys."""
import json
import os
import re
import subprocess
from bin import dbutil, approvals, forge_config
from bin.release_workflow.shipping import GitHubShipper


def check_recorded_review(conn, campaign_id, branch_id, head_sha):
    """Publish only a reviewed commit with a demonstrated behavioral regression check."""
    review = conn.execute("""SELECT id,detail_json FROM campaign_loop_activity
      WHERE campaign_id=? AND json_extract(detail_json,'$.fix_branch_id')=?
      AND json_extract(detail_json,'$.head_sha')=?
      AND json_extract(detail_json,'$.review_kind') IN ('ai_source_review','human_source_review')
      ORDER BY id DESC LIMIT 1""", (campaign_id, branch_id, head_sha)).fetchone()
    if review and json.loads(review['detail_json']).get('outcome') not in ('approved', 'accepted'):
        raise ValueError(f"Code review {review['id']} requires changes or further verification for this commit; resolve the review before publishing")
    if review is None:
        raise ValueError('A code review approving this exact commit is required before publishing')
    validation = conn.execute("""SELECT * FROM fix_branch_validation
      WHERE fix_branch_id=? ORDER BY id DESC LIMIT 1""", (branch_id,)).fetchone()
    if (validation is None or validation['tested_sha'] != head_sha or not validation['passed']
            or not validation['red_cmd'] or validation['red_intended'] <= 0
            or validation['red_observed'] != validation['red_intended']
            or not validation['green_cmd'] or validation['green_total'] <= 0
            or validation['green_passed'] != validation['green_total']):
        raise ValueError('Behavioral regression evidence is required: the intended check must fail on the baseline and pass on this commit. Compilation alone is insufficient')


def _publication_branch(conn, campaign, item, actor):
    # A recovered execution supersedes the original dispatch, including while it
    # is running or when it produced no candidate. Never publish an older fix.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='campaign_lane_execution'").fetchone():
        execution = conn.execute("""SELECT e.fix_branch_id,e.state,c.id AS campaign_id
          FROM campaign_lane_execution e
          JOIN campaign_automation_run r ON r.id=e.run_id
          JOIN campaign c ON c.id=r.campaign_id
          JOIN campaign_loop_member m ON m.campaign_id=c.id
            AND m.user_id=? AND m.role IN ('owner','editor')
          WHERE c.name=? AND e.origin_item_id=? ORDER BY e.id DESC LIMIT 1""",
          (actor, campaign, item)).fetchone()
        if execution is not None:
            if execution['state'] != 'authored' or execution['fix_branch_id'] is None:
                raise ValueError('Latest execution has no completed code candidate to publish')
            return conn.execute('SELECT b.*,? AS campaign_id FROM fix_branch b WHERE b.id=?',
                                (execution['campaign_id'], execution['fix_branch_id'])).fetchone()
    return conn.execute("""SELECT b.*,c.id AS campaign_id FROM campaign c
      JOIN campaign_domain_link l ON l.campaign_id=c.id
      JOIN work_dispatch d ON d.domain_id=l.domain_id
      JOIN fix_branch b ON b.id=d.fix_branch_id
      JOIN campaign_loop_member m ON m.campaign_id=c.id AND m.user_id=? AND m.role IN ('owner','editor')
      WHERE c.name=? AND d.item_id=? ORDER BY d.id DESC LIMIT 1""", (actor, campaign, item)).fetchone()


def request(campaign, item, actor, identity_source):
    from bin import dispatch
    dispatch.init()
    with dbutil.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        row = _publication_branch(conn, campaign, item, actor)
        if row is None:
            raise ValueError('Work order not found or publication is not authorized')
        valid = conn.execute('SELECT passed,tested_sha FROM fix_branch_validation WHERE fix_branch_id=? ORDER BY id DESC LIMIT 1', (row['id'],)).fetchone()
        if not valid or not valid['passed'] or valid['tested_sha'] != row['head_sha']:
            raise ValueError('Current code must pass verification before opening a pull request')
        check_recorded_review(conn, row['campaign_id'], row['id'], row['head_sha'])
        conn.execute('INSERT OR IGNORE INTO work_order_pr(campaign_id,fix_branch_id,head_sha,requested_by,identity_source) VALUES (?,?,?,?,?)',
                     (row['campaign_id'], row['id'], row['head_sha'], actor, identity_source))
        conn.execute("UPDATE work_order_pr SET state='queued',error='',requested_by=?,identity_source=? WHERE fix_branch_id=? AND head_sha=? AND state='blocked'", (actor, identity_source, row['id'], row['head_sha']))
        conn.commit()
        return {'requested': True}


def _git(repo, *args):
    return subprocess.run(['git', '-C', repo, *args], check=True, capture_output=True, text=True, timeout=120).stdout.strip()


def publish(row):
    with dbutil.connect() as conn:
        branch = dict(conn.execute('SELECT * FROM fix_branch WHERE id=?', (row['fix_branch_id'],)).fetchone())
        valid = conn.execute('SELECT passed,tested_sha FROM fix_branch_validation WHERE fix_branch_id=? ORDER BY id DESC LIMIT 1', (branch['id'],)).fetchone()
        check_recorded_review(conn, row['campaign_id'], branch['id'], row['head_sha'])
        member = conn.execute("SELECT 1 FROM campaign_loop_member WHERE campaign_id=? AND user_id=? AND role IN ('owner','editor')", (row['campaign_id'], row['requested_by'])).fetchone()
    if not member or not valid or not valid['passed'] or valid['tested_sha'] != row['head_sha']:
        raise ValueError('Publication authorization or exact-head validation is no longer current')
    repo = branch['repo_path']
    head = _git(repo, 'rev-parse', 'refs/heads/'+branch['branch_name'])
    if head != row['head_sha']:
        raise ValueError('Branch changed after publication was requested')
    remote = _git(repo, 'remote', 'get-url', 'origin')
    # Store-backed workers explicitly declare the canonical repository they serve.
    if remote.startswith('/nix/store/'):
        urls = json.loads(os.environ.get('CAMPAIGN_SOURCE_URLS', '[]'))
        remote = next((url for url in urls if url.startswith('https://github.com/')), remote)
    match = re.fullmatch(r'(?:https://github.com/|git@github.com:)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?', remote)
    if not match:
        raise ValueError('PR publishing needs a GitHub origin; this remote is not configured for publication')
    repo_name = match[1]
    # Existing shipping permissions apply separately to pushing and opening the PR.
    for action in ('push', 'pr'):
        policy = approvals.authorize(row['requested_by'], f'ship:{action}:{repo_name}')
        approvals.record_event(workflow_id=f'ship:{action}:{repo_name}', decision='approved', approver=row['requested_by'], reason=f"Work order PR request {row['id']} at {head}", policy_id=policy, identity_source=row['identity_source'])
    if not os.environ.get('GITHUB_TOKEN'):
        raise ValueError('Pull request publishing is not configured: the worker needs a GitHub credential and publishing access')
    shipper = GitHubShipper(repo=repo_name)
    base_ref = _git(repo, 'symbolic-ref', 'refs/remotes/origin/HEAD')
    base = base_ref.removeprefix('refs/remotes/origin/')
    # Publish an immutable request-specific branch; never force-push an existing branch.
    remote_branch = f"work-order/{branch['id']}-{head[:12]}"
    # The helper reads the credential from the environment, never argv or disk.
    helper = '!f() { test "$1" != get || printf "%s\\n" "username=x-access-token" "password=$GITHUB_TOKEN"; }; f'
    _git(repo, '-c', 'credential.helper=', '-c', 'credential.helper='+helper,
         'push', 'https://github.com/'+repo_name+'.git', f'{head}:refs/heads/{remote_branch}')
    return shipper.create_or_update_pr(remote_branch, base, branch['workorder_ref'] or branch['branch_name'],
        f"Work order implementation at `{head}`.\n\nDeterministic verification passed for this exact commit.\n\n{forge_config.public_url()}/campaigns/{row['campaign_name']}")


def recover_interrupted():
    with dbutil.connect() as conn:
        conn.execute("UPDATE work_order_pr SET state='blocked',error='Worker restarted during publication; retry to reconcile the remote pull request' WHERE state='running'")
        conn.commit()


def work_once():
    with dbutil.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute("SELECT p.*,c.name AS campaign_name FROM work_order_pr p JOIN campaign c ON c.id=p.campaign_id WHERE p.state='queued' ORDER BY p.id LIMIT 1").fetchone()
        if row is None:
            return
        row = dict(row)
        conn.execute("UPDATE work_order_pr SET state='running' WHERE id=?", (row['id'],))
        conn.commit()
    try:
        result = publish(row)
        with dbutil.connect() as conn:
            conn.execute("UPDATE work_order_pr SET state='complete',url=? WHERE id=?", (result['url'], row['id']))
            conn.commit()
    except Exception as exc:
        # Avoid persisting subprocess environment, credentials or HTTP headers.
        error = str(exc) if isinstance(exc, ValueError) else f'{type(exc).__name__}: publication failed; check worker configuration and permissions'
        with dbutil.connect() as conn:
            conn.execute("UPDATE work_order_pr SET state='blocked',error=? WHERE id=?", (error, row['id']))
            conn.commit()
