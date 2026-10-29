"""Trusted Rig supervisor for fixed client artifacts and bounded session lifetimes."""
from __future__ import annotations
import argparse
import base64
import json
import re
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import time
from bin import dbutil, unity_executor as transport
from bin.rig_client_policy import ClientRequest, validate_session_id


def job_dir(worker, session):
    validate_session_id(session)
    if worker['platform'] == 'windows':
        return 'C:/bugtest/workflows-clients/' + session
    return transport.mac_state_dir(worker) + '/workflows-clients/' + session


def launch(worker, job, artifact, rig):
    session = validate_session_id(job['session_id'])
    intent = ClientRequest.parse(json.loads(job['request_json']))
    if intent.host != worker['id'] or intent.action != 'start':
        raise ValueError('Client launch does not match the leased host')
    for key in ('binary_sha256', 'source_sha'):
        length = 64 if key == 'binary_sha256' else 40
        value = artifact.get(key, '')
        if not isinstance(value, str) or len(value) != length or any(c not in '0123456789abcdef' for c in value):
            raise ValueError('Client artifact lacks a verified fingerprint')
    root = job_dir(worker, session)
    payload = dict(session_id=session, job_dir=root, binary=artifact['binary'],
                   binary_sha256=artifact['binary_sha256'], source_sha=artifact['source_sha'],
                   duration_seconds=intent.duration_seconds, expires_at=int(datetime.fromisoformat(job['created_at']).replace(tzinfo=timezone.utc).timestamp()) + intent.duration_seconds, lock=worker['lock'], args=intent.launch_arguments())
    if artifact.get('alttester') is True:
        payload['args'] += ['--alttester', '127.0.0.1:13000']
    auth = artifact.get('metaforge')
    if not isinstance(auth, dict) or set(auth) != {'binary', 'account'}:
        raise ValueError('Client requires an operator-configured MetaForge test account')
    import re
    if not isinstance(auth['binary'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', auth.get('account', '')):
        raise ValueError('Invalid operator MetaForge configuration')
    payload['metaforge'] = auth
    encoded = base64.b64encode(json.dumps(payload).encode()).decode()
    extension = 'ps1' if worker['platform'] == 'windows' else 'rb'
    source = Path(__file__).with_name('rig_native').joinpath('client.' + extension).read_text().replace('CONFIG_BASE64', encoded)
    if worker['platform'] == 'windows':
        transport.remote(worker, rig, '$ErrorActionPreference="Stop"\nNew-Item -ItemType Directory ' + transport.quote(root) + ' | Out-Null')
        with tempfile.NamedTemporaryFile(mode='w', suffix='.ps1') as runner:
            runner.write(source); runner.flush()
            transport.call([str(rig/'windows/win-job.sh'), 'run', worker['transport'], runner.name, 'workflows-client-' + session], timeout=90)
    else:
        body = base64.b64encode(source.encode()).decode()
        script = "require 'json'\nrequire 'base64'\nrequire 'fileutils'\nroot=" + json.dumps(root) + "\nFileUtils.mkdir_p(File.dirname(root))\nDir.mkdir(root)\nFile.write(root+'/runner.rb',Base64.decode64('" + body + "'))\n"
        script += "File.write(root+'/job.plist',JSON.generate({Label:'workflows-client-" + session + "',ProgramArguments:['/usr/bin/ruby',root+'/runner.rb'],StandardOutPath:root+'/runner.out',StandardErrorPath:root+'/runner.err',RunAtLoad:true,KeepAlive:false}))\n"
        script += "raise 'Invalid client plist' unless system('plutil','-convert','xml1',root+'/job.plist')\nraise 'Client launch failed' unless system('launchctl','bootstrap',\"gui/#{Process.uid}\",root+'/job.plist')\n"
        transport.remote(worker, rig, script)


def inspect(worker, session, rig, *, stop=False):
    root = job_dir(worker, session)
    if worker['platform'] == 'windows':
        script = "$ErrorActionPreference='Stop'\n[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)\n$root=" + transport.quote(root) + "\n"
        if stop:
            script += "if(Test-Path $root){[IO.File]::WriteAllText($root+'/stop','supervisor requested stop')}\n"
        script += r'''
$result=$null;$receipt=$null;$log=''
if(Test-Path ($root+'/result.json')){$result=Get-Content ($root+'/result.json') -Raw|ConvertFrom-Json}
if(Test-Path ($root+'/client.json')){$receipt=Get-Content ($root+'/client.json') -Raw|ConvertFrom-Json}
if(Test-Path ($root+'/client.log')){$stream=[IO.File]::Open($root+'/client.log','Open','Read','ReadWrite');try{$stream.Position=[Math]::Max(0,$stream.Length-16384);$reader=New-Object IO.StreamReader($stream);$log=$reader.ReadToEnd()}finally{$stream.Dispose()}}
@{result=$result;receipt=$receipt;log=$log;exists=(Test-Path $root)}|ConvertTo-Json -Compress -Depth 6
'''
    else:
        script = "require 'json'\nroot=" + json.dumps(root) + "\n"
        if stop:
            script += "File.write(root+'/stop','supervisor requested stop') if File.directory?(root)\n"
        script += "result=File.file?(root+'/result.json') ? JSON.parse(File.read(root+'/result.json')) : nil\nreceipt=File.file?(root+'/client.json') ? JSON.parse(File.read(root+'/client.json')) : nil\nlog='';if File.file?(root+'/client.log');File.open(root+'/client.log'){|f|f.seek([0,f.size-16384].max);log=f.read.force_encoding('UTF-8').scrub};end\nputs JSON.generate({result:result,receipt:receipt,log:log,exists:File.directory?(root)})\n"
    return transport.packet(transport.remote(worker, rig, script))


def claim_client_start(conn, job, artifacts):
    def identity(host):
        value = artifacts.get(host, {}).get('authentication_identity_sha256')
        return value if isinstance(value, str) and re.fullmatch('[a-f0-9]{64}', value) else None
    conn.execute('BEGIN IMMEDIATE')
    current = conn.execute('SELECT state FROM campaign_rig_client WHERE session_id=?',
                           (job['session_id'],)).fetchone()
    if current is None or current[0] not in ('queued', 'starting'):
        return False
    own_identity = identity(job['host'])
    for (host,) in conn.execute("SELECT host FROM campaign_rig_client WHERE session_id<>? "
                                "AND state IN ('starting','running','stopping')", (job['session_id'],)):
        other_identity = identity(host)
        if own_identity is None or other_identity is None or own_identity == other_identity:
            conn.execute("UPDATE campaign_rig_client SET error=?,updated_at=datetime('now') WHERE session_id=?",
                         ('Waiting for another client session: distinct authentication identities are not verified.',
                          job['session_id']))
            return False
    return bool(conn.execute("UPDATE campaign_rig_client SET state='starting',error='',updated_at=datetime('now') "
                             "WHERE session_id=? AND state IN ('queued','starting')", (job['session_id'],)).rowcount)


def tick(config, artifacts, rig):
    with dbutil.connect(readonly=True) as conn:
        jobs = [dict(r) for r in conn.execute("SELECT * FROM campaign_rig_client WHERE state IN ('queued','starting','running','stopping') ORDER BY rowid")]
    for job in jobs:
        worker = next((w for w in config['workers'] if w['id'] == job['host']), None)
        try:
            if worker is None:
                raise ValueError('Native client host is not configured')
            with dbutil.connect(readonly=True) as conn:
                active = conn.execute("SELECT 1 FROM campaign_lane_execution WHERE id=? AND state='authoring'", (job['execution_id'],)).fetchone() is not None
            if job['state'] in ('queued', 'starting'):
                if not active:
                    state = 'cancelled'
                else:
                    with dbutil.connect() as conn:
                        changed = claim_client_start(conn, job, artifacts)
                    if not changed:
                        continue
                    artifact = artifacts.get(job['host'])
                    if artifact is None:
                        raise ValueError('No verified client artifact for this host')
                    report = inspect(worker, job['session_id'], rig)
                    # The remote directory is a durable launch claim. Never create a
                    # second process just because the broker restarted during launch.
                    if not report['exists']:
                        launch(worker, job, artifact, rig)
                    state = 'running'
                with dbutil.connect() as conn:
                    conn.execute("UPDATE campaign_rig_client SET state=?,updated_at=datetime('now') WHERE session_id=? AND state IN ('queued','starting')", (state, job['session_id']))
                continue
            report = inspect(worker, job['session_id'], rig, stop=not active or job['state'] == 'stopping')
            result = report.get('result')
            state = job['state']
            if result:
                if result.get('session_id') != job['session_id'] or result.get('state') not in ('complete', 'failed'):
                    raise ValueError('Client result does not match its session')
                state = result['state']
            with dbutil.connect() as conn:
                conn.execute("UPDATE campaign_rig_client SET state=?,receipt_json=?,log_tail=?,error=?,updated_at=datetime('now') WHERE session_id=?",
                             (state, json.dumps(report.get('receipt') or {}), report.get('log', '')[-16384:], (result or {}).get('error', ''), job['session_id']))
        except ValueError as exc:
            with dbutil.connect() as conn:
                conn.execute("UPDATE campaign_rig_client SET state='failed',error=?,updated_at=datetime('now') WHERE session_id=?", (str(exc)[-2000:], job['session_id']))
        except (RuntimeError, OSError) as exc:
            with dbutil.connect() as conn:
                conn.execute("UPDATE campaign_rig_client SET error=?,updated_at=datetime('now') WHERE session_id=?", (str(exc)[-2000:], job['session_id']))


def main():
    from bin import rig_client_queue
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--artifacts', required=True)
    parser.add_argument('--rig', required=True)
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text())
    rig_client_queue.init()
    while True:
        artifacts = json.loads(Path(args.artifacts).read_text())
        tick(config, artifacts, Path(args.rig))
        time.sleep(2)


if __name__ == '__main__':
    main()
