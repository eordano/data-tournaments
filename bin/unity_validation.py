"""Native Unity compiler gates; deliberately distinct from microVM evidence."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from bin import branch_validator as bv, catalog, dbutil, fix_branches

KIND = 'unity-native-v1'
COMMANDS = ['unity-compile:windows', 'unity-compile:macos']
SCHEMA = '''
CREATE TABLE IF NOT EXISTS unity_validation_job (
 id INTEGER PRIMARY KEY, fix_branch_id INTEGER NOT NULL REFERENCES fix_branch(id),
 head_sha TEXT NOT NULL, base_sha TEXT NOT NULL, platform TEXT NOT NULL,
 environment_digest TEXT NOT NULL, bundle_digest TEXT,
 state TEXT NOT NULL DEFAULT 'queued', worker_id TEXT, log_digest TEXT,
 result_json TEXT, error TEXT NOT NULL DEFAULT '', log_offset INTEGER NOT NULL DEFAULT 0, log_tail TEXT NOT NULL DEFAULT '',
 created_at TEXT NOT NULL DEFAULT (datetime('now')), started_at TEXT, finished_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS unity_job_identity ON unity_validation_job(fix_branch_id,head_sha,platform,environment_digest) WHERE state!='blocked';
CREATE UNIQUE INDEX IF NOT EXISTS unity_host_lease ON unity_validation_job(worker_id)
 WHERE state='running';
'''


def init():
    with dbutil.connect() as conn:
        conn.executescript(SCHEMA)


def fingerprint(commands, environment):
    required = {'kind', 'source_repo', 'source_revision', 'editor_version', 'adapter_digest', 'check_timeout_s'}
    if set(environment) != required or environment['kind'] != KIND:
        raise ValueError('Invalid native Unity environment')
    if commands != COMMANDS:
        raise ValueError('Unity only accepts the fixed Windows and macOS compiler gates')
    for key, length in [('source_revision', 40), ('adapter_digest', 64)]:
        if not re.fullmatch('[0-9a-f]{'+str(length)+'}', str(environment[key])):
            raise ValueError('Invalid Unity '+key)
    if not str(environment['source_repo']).startswith('/nix/store/'):
        raise ValueError('Unity source must be immutable')
    if environment['editor_version'] != '6000.5.9f1' or environment['check_timeout_s'] != 900:
        raise ValueError('Unsupported Unity compiler contract')
    encoded = json.dumps({'schema_version': 1, 'commands': commands, 'environment': environment}, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(encoded.encode()).hexdigest(), encoded, dict(environment)


def adapter_digest():
    paths = [Path(__file__), Path(__file__).with_name('unity_executor.py')]
    paths += sorted(Path(__file__).with_name('unity_native').glob('*'))
    digest = hashlib.sha256()
    for path in paths:
        if path.is_file():
            digest.update(path.name.encode()+b'\0'+path.read_bytes()+b'\0')
    return digest.hexdigest()


def route(repositories):
    path = os.environ.get('CAMPAIGN_UNITY_ROUTE')
    if not path:
        return None
    config = json.loads(Path(path).read_text())
    normalize = lambda value: value.rstrip('/').removesuffix('.git')
    if not set(map(normalize, repositories)) & set(map(normalize, config['source_urls'])):
        return None
    environment = config['environment']
    if environment['adapter_digest'] != adapter_digest():
        raise ValueError('Unity adapter differs from its pinned contract')
    digest, encoded, normalized = fingerprint(COMMANDS, environment)
    return dict(repo_path=config['repo_path'], commands=COMMANDS, environment=normalized,
                environment_digest=digest, environment_json=encoded)


def _git(repo, *args):
    return subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', '-C', repo, *args],
                          check=True, capture_output=True, timeout=120).stdout.decode().strip()


def enqueue(branch, environment_digest):
    init()
    head, base = branch['head_sha'], branch['base_sha']
    bundle_digest = None
    if head != base:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'candidate.bundle'
            ref = 'refs/heads/'+branch['branch_name']
            if _git(branch['repo_path'], 'rev-parse', ref) != head:
                raise ValueError('Candidate branch moved before queueing')
            _git(branch['repo_path'], 'bundle', 'create', str(path), ref, '^'+base)
            if path.stat().st_size > 64 * 1024 * 1024:
                raise ValueError('Unity candidate bundle exceeds 64 MiB')
            body = path.read_bytes()
            bundle_digest = hashlib.sha256(body).hexdigest()
            catalog.cas_write(bundle_digest, body)
    with dbutil.connect() as conn:
        for platform in ('windows', 'macos'):
            conn.execute('INSERT OR IGNORE INTO unity_validation_job '
                         '(fix_branch_id,head_sha,base_sha,platform,environment_digest,bundle_digest) VALUES (?,?,?,?,?,?)',
                         (branch['id'], head, base, platform, environment_digest, bundle_digest))
        return [dict(row) for row in conn.execute('SELECT * FROM unity_validation_job WHERE id IN (SELECT MAX(id) FROM unity_validation_job WHERE fix_branch_id=? AND head_sha=? AND environment_digest=? GROUP BY platform) ORDER BY id',
                                                (branch['id'], head, environment_digest))]


def validate(fix_branch_id, *, commands, environment, standing=None, before_record_locked=None, **kwargs):
    digest, encoded, normalized = fingerprint(commands, environment)
    if environment['adapter_digest'] != adapter_digest():
        raise ValueError('Unity adapter contract changed')
    branch = fix_branches.get_branch(fix_branch_id)
    if branch['base_sha'] != environment['source_revision']:
        raise ValueError('Unity candidate base differs from the pinned pool revision')
    edge = bv._check_return_edge(branch, standing) if standing is not None else None
    if edge:
        bv._ensure_ranking_schema()
    jobs = enqueue(branch, digest)
    deadline = time.monotonic()+2100
    while any(job['state'] in ('queued', 'running') for job in jobs):
        if time.monotonic() > deadline:
            raise RuntimeError('Unity pool validation is still pending; jobs remain durable')
        time.sleep(2)
        with dbutil.connect() as conn:
            jobs = [dict(conn.execute('SELECT * FROM unity_validation_job WHERE id=?', (job['id'],)).fetchone()) for job in jobs]
    if any(job['state'] == 'blocked' for job in jobs):
        raise RuntimeError('Unity pool infrastructure blocked: '+ '; '.join(job['error'] for job in jobs if job['state'] == 'blocked'))
    passed = all(job['state'] == 'passed' for job in jobs)
    lines = ['VALIDATION-MODE: native-unity-compile (not microVM isolated; no behavioral-test claim)', encoded]
    for job in jobs:
        lines.append(json.dumps(job, sort_keys=True))
        if job['log_digest']:
            lines.append(catalog.cas_read(job['log_digest']))
    log_digest = bv._store_log('\n'.join(lines))
    evidence = []
    def record_edge(conn, validation_id):
        if edge:
            evidence.append(bv._record_ranking_evidence_in(conn, fix_branch_id, validation_id=validation_id,
                tested_sha=branch['head_sha'], outcome='passed' if passed else 'failed',
                standing=edge.standing, workorder_ref=edge.workorder_ref))
    count = sum(job['state'] == 'passed' for job in jobs)
    validation_id = fix_branches.record_validation(fix_branch_id, branch['head_sha'], passed=passed,
        green_cmd=json.dumps(commands,separators=(',',':')), green_total=2, green_passed=count,
        log_digest=log_digest, environment_digest=digest, environment_json=encoded,
        before_insert_locked=before_record_locked, after_insert_locked=record_edge)
    return bv._result(fix_branch_id, edge, validation_id, branch['head_sha'], 'passed' if passed else 'failed',
        protected=[], protected_source={},
        ranking_evidence_id=evidence[0] if evidence else None, log_digest=log_digest,
        environment_digest=digest, environment=normalized, mode='native-unity-compile',
        checks=jobs, green=(count,2), red=None, guard=None, reused=False,
        reused_validation_id=None, reuse_reason=None)
