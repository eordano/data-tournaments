"""Native Unity worker discovery. Probe hosts without changing their checkouts.

The manifest is administrator-owned, not supplied by issue text or agents. Hosts
join by adding a descriptor; availability requires an exact project editor and a
clean, unlocked checkout. A probe is readiness evidence, not a test result.
"""
from __future__ import annotations
import argparse
import fcntl
from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parent.parent


def load(path):
    config = json.loads(Path(path).read_text())
    if config.get('schema') != 1 or config.get('max_jobs_per_worker') != 1:
        raise ValueError('Unity pools require schema 1 and one job per worker')
    if config.get('agent_location') != 'supervisor':
        raise ValueError('Coding agents must run on the supervisor host')
    if config.get('checkout_policy') != 'existing-clean-only':
        raise ValueError('Unity workers require clean existing checkouts')
    if config.get('editor_version') and not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+[abfp][0-9]+', config['editor_version']):
        raise ValueError('Invalid Unity editor version')
    seen = set()
    for worker in config['workers']:
        if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', worker['id']) or worker['id'] in seen:
            raise ValueError('Worker IDs must be unique slugs')
        seen.add(worker['id'])
        if worker['platform'] not in ('windows', 'macos'):
            raise ValueError('Unsupported Unity worker platform')
        for key in ('checkout', 'project', 'editors', 'lock', 'transport'):
            if not isinstance(worker[key], str) or not worker[key] or any(c in worker[key] for c in '\0\r\n'):
                raise ValueError('Invalid worker '+key)
    return config


def windows_script(worker):
    quote = lambda value: "'" + value.replace("'", "''") + "'"
    return r'''
$ErrorActionPreference = 'Stop'
$repo = REPO
$project = Join-Path $repo PROJECT
$versionFile = Join-Path $project 'ProjectSettings\ProjectVersion.txt'
$version = if (Test-Path $versionFile) { ((Get-Content $versionFile | Where-Object { $_ -match '^m_EditorVersion: ' }) -replace '^m_EditorVersion: ', '').Trim() } else { '' }
$editor = Join-Path EDITORS ($version + '\Editor\Unity.exe')
$head = & git -C $repo rev-parse HEAD 2>$null
if ($LASTEXITCODE -ne 0) { throw 'Checkout is not a Git repository' }
$dirty = @(& git -C $repo status --porcelain)
if ($LASTEXITCODE -ne 0) { throw 'Cannot inspect checkout state' }
$lfs = @(& git -C $repo lfs ls-files)
if ($LASTEXITCODE -ne 0) { throw 'Cannot inspect Git LFS assets' }
$missingLfs = @($lfs | Where-Object { $_ -match '^[0-9a-f]+ - ' -and $_ -notmatch '/Libraries/Mac/' })
$running = @(Get-Process Unity -ErrorAction SilentlyContinue).Count
@{ missing_lfs_files=$missingLfs.Count; head=$head; version=$version; editor_present=(Test-Path $editor); dirty_files=$dirty.Count; locked=(Test-Path LOCK); running_editors=$running; project_present=(Test-Path $versionFile) } | ConvertTo-Json -Compress
'''.replace('REPO', quote(worker['checkout'])).replace('PROJECT', quote(worker['project'])).replace('EDITORS', quote(worker['editors'])).replace('LOCK', quote(worker['lock']))


def mac_script(worker):
    # Ruby is part of the existing macOS substrate; no interpreter install or
    # remote script file is needed for this read-only probe.
    script = r'''
require 'json'
require 'open3'
repo, project, editors, lock = ARGV
version_file = File.join(repo, project, 'ProjectSettings/ProjectVersion.txt')
version = File.file?(version_file) ? File.read(version_file)[/^m_EditorVersion: (.+)$/, 1].to_s.strip : ''
head, status = Open3.capture2('git', '-C', repo, 'rev-parse', 'HEAD')
raise 'Checkout is not a Git repository' unless status.success?
dirty, status = Open3.capture2('git', '-C', repo, 'status', '--porcelain')
raise 'Cannot inspect checkout state' unless status.success?
lfs, status = Open3.capture2('git', '-C', repo, 'lfs', 'ls-files')
raise 'Cannot inspect Git LFS assets' unless status.success?
missing_lfs = lfs.lines.select { |line| line.match(/^[0-9a-f]+ - /) && !line.include?('/Libraries/Windows/') }
pids, status = Open3.capture2('pgrep', '-x', 'Unity')
puts JSON.generate({missing_lfs_files: missing_lfs.length, head: head.strip, version: version, editor_present: File.file?(File.join(editors, version, 'Unity.app/Contents/MacOS/Unity')), dirty_files: dirty.lines.length, locked: File.exist?(lock), running_editors: pids.lines.length, project_present: File.file?(version_file)})
'''
    return shlex.join(['/usr/bin/ruby', '-e', script, worker['checkout'], worker['project'], worker['editors'], worker['lock']])


def classify(report, expected_editor=None, execution_ready=False):
    reasons = []
    if not report.get('project_present'):
        reasons.append('Unity project missing')
    if not report.get('version') or not report.get('editor_present'):
        reasons.append('Matching Unity editor missing')
    if expected_editor and report.get('version') != expected_editor:
        reasons.append('Project Unity version differs from pool requirement: '+expected_editor)
    if 'missing_lfs_files' not in report:
        reasons.append('Git LFS readiness not verified')
    elif report['missing_lfs_files']:
        reasons.append(f"Checkout has {report['missing_lfs_files']} unexpanded Git LFS assets")
    if report.get('dirty_files', 0):
        reasons.append(f"Checkout has {report['dirty_files']} local changes")
    if report.get('locked') or report.get('running_editors', 0):
        reasons.append('Unity lane is busy')
    # Clean/editor-ready is insufficient to authorize unattended execution:
    # license, packages, and the execution adapter need a smoke check first.
    if not execution_ready:
        reasons.append('Campaign Unity execution adapter not connected')
    return reasons


def probe(worker, rig):
    if worker.get('probe_argv'):
        argv = worker['probe_argv']
        if not isinstance(argv, list) or not all(isinstance(part, str) and part for part in argv):
            raise ValueError('probe_argv must be a non-empty command argument list')
        stdin = None
    elif worker['platform'] == 'windows':
        argv = [str(rig/'bin/dcl-ssh'), worker['transport'], '--ps', '45']
        stdin = windows_script(worker)
    else:
        if not re.fullmatch(r'ssh_[a-z0-9_]+', worker['transport']):
            raise ValueError('Invalid rig transport function')
        argv = ['bash', '-c', '. "$1/config.sh"; . "$1/lib/remote.sh"; "$2" "$3"', 'unity-pool', str(rig), worker['transport'], mac_script(worker)]
        stdin = None
    lock_path = os.environ.get('UNITY_TRANSPORT_LOCK')
    with (open(lock_path, 'a') if lock_path else nullcontext()) as lock:
        if lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
        result = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=55,
                                env={**os.environ, 'DCL_RIG_REPO': str(rig)})
    if result.returncode:
        raise RuntimeError('Remote capability probe failed')
    report = next((json.loads(line) for line in reversed(result.stdout.splitlines()) if line.strip().startswith('{')), None)
    if not isinstance(report, dict):
        raise ValueError('Worker did not return a capability report')
    return report


def collect(config, rig, probe_fn=probe, executor=None):
    result = {'schema': 1, 'name': config['name'], 'repository': config['repository'],
              'agent_location': config['agent_location'], 'checkout_policy': config['checkout_policy'], 'collected_at': datetime.now(timezone.utc).isoformat(), 'workers': []}
    for worker in config['workers']:
        row = {**worker, 'slots': 1}
        try:
            report = probe_fn(worker, Path(rig))
            row.update(report)
            row['blockers'] = classify(report, config.get('editor_version'), bool(executor))
            row['status'] = 'blocked' if row['blockers'] else 'available'
        except Exception as exc:
            row.update(status='offline', blockers=['Capability probe unavailable ('+type(exc).__name__+')'])
        active = next((job for job in (executor or {}).get('jobs', []) if job['worker_id'] == worker['id']), None)
        if active:
            row['status'] = 'busy'
            row['active_job_id'] = active['id']
            row['blockers'] = ['Running Unity compiler job '+str(active['id'])+' at '+active['head_sha'][:12]]
        result['workers'].append(row)
    heads = {w.get('head') for w in result['workers'] if w.get('head') and not w.get('locked')}
    if len(heads) > 1:
        for worker in result['workers']:
            if worker.get('head'):
                worker['blockers'].append('Worker checkouts are on different revisions')
                worker['status'] = 'blocked'
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default=str(ROOT/'configs/unity-workers.json'))
    parser.add_argument('--rig', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    executor = None
    try:
        heartbeat = json.loads((Path(args.output).parent/'executor.json').read_text())
        age = (datetime.now(timezone.utc)-datetime.fromisoformat(heartbeat['collected_at'])).total_seconds()
        if 0 <= age <= 60 and re.fullmatch('[0-9a-f]{64}',heartbeat['adapter_digest']):
            executor = heartbeat
    except (OSError, ValueError, KeyError, TypeError):
        pass
    result = collect(load(args.config), args.rig, executor=executor)
    target = Path(args.output)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=target.parent, delete=False) as out:
        json.dump(result, out, indent=2)
        temporary = out.name
    os.chmod(temporary, 0o640)
    os.replace(temporary, target)
    print(json.dumps({'workers': [{'id': w['id'], 'status': w['status'], 'blockers': w['blockers']} for w in result['workers']]}))


if __name__ == '__main__':
    main()
