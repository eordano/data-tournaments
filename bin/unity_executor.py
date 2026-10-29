"""Credential-owning native Unity queue consumer. No arbitrary task commands."""
from __future__ import annotations
import argparse
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from bin import catalog, dbutil, unity_pool, unity_validation as uv


def call(argv, *, data=None, timeout=60, env=None):
    lock = Path(os.environ.get('UNITY_EXECUTOR_STATE', '/var/lib/data-tournaments-unity-pool'))/'transport.lock'
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        result = subprocess.run(argv, input=data, text=not isinstance(data, bytes), capture_output=True, timeout=timeout,
                                env={**os.environ, **(env or {})})
    if isinstance(result.stdout, bytes):
        result.stdout=result.stdout.decode(errors='replace');result.stderr=result.stderr.decode(errors='replace')
    if result.returncode:
        raise RuntimeError('Native transport failed: '+(result.stdout+result.stderr)[-2000:])
    return result.stdout


def remote(worker, rig, script):
    if worker['platform'] == 'windows':
        return call([str(rig/'bin/dcl-ssh'), worker['transport'], '--ps', '45'], data=script,
                    env={'DCL_RIG_REPO': str(rig)})
    return call(['bash','-c','. "$1/config.sh"; . "$1/lib/remote.sh"; "$2" /usr/bin/ruby',
                 'unity-native', str(rig), worker['transport']], data=script)


def job_dir(worker, job):
    if worker['platform'] == 'windows':
        return 'C:/bugtest/jobs/workflows-unity-'+str(job['id'])
    return mac_state_dir(worker)+'/workflows-unity-'+str(job['id'])


def mac_state_dir(worker):
    # The worker's state directory is the one holding its lane lock (the manifest's "lock").
    lock = worker['lock']
    if not lock.startswith('/') or '..' in lock.split('/') or lock.count('/') < 2:
        raise ValueError('Worker lock must be an absolute path')
    return lock.rsplit('/', 1)[0]


def quote(value):
    return "'"+str(value).replace("'", "''")+"'"


def packet(output):
    for line in reversed(output.splitlines()):
        if line.strip().startswith('{'):
            return json.loads(line)
    raise RuntimeError('Native runner did not return a JSON receipt')


def inspect(worker, job, rig):
    path = job_dir(worker,job)
    if worker['platform'] == 'windows':
        script = r'''
$job=JOB
$offset=OFFSET
$r=$null;$log=''
if(Test-Path "$job/result.json"){$r=Get-Content "$job/result.json" -Raw | ConvertFrom-Json}
if(Test-Path "$job/unity.log"){$stream=[IO.File]::Open($job+'/unity.log','Open','Read','ReadWrite');try{$stream.Position=[Math]::Min($offset,$stream.Length);$reader=New-Object IO.StreamReader($stream);$log=$reader.ReadToEnd()}finally{$stream.Dispose()}}
@{result=$r;log=$log;exists=(Test-Path $job);offset=if(Test-Path "$job/unity.log"){(Get-Item "$job/unity.log").Length}else{0}} | ConvertTo-Json -Compress -Depth 5
'''.replace('JOB',quote(path)).replace('OFFSET',str(job.get('log_offset',0)))
    else:
        script = "require 'json'\njob="+json.dumps(path)+"\nr=File.file?(job+'/result.json') ? JSON.parse(File.read(job+'/result.json')) : nil\nlog=''\nif File.file?(job+'/unity.log');File.open(job+'/unity.log'){|f|f.seek([f.size,"+str(job.get('log_offset',0))+"].min);log=f.read.force_encoding('UTF-8').scrub};end\nputs JSON.generate({result:r,log:log,exists:File.directory?(job),offset:File.file?(job+'/unity.log') ? File.size(job+'/unity.log') : 0})\n"
    report=packet(remote(worker,rig,script))
    cache=Path(os.environ.get('UNITY_EXECUTOR_STATE','/var/lib/data-tournaments-unity-pool'))/('job-'+str(job['id'])+'.log')
    if report.get('log'):
        with cache.open('a') as output: output.write(report['log'])
    log=cache.read_text(errors='replace') if cache.exists() else ''
    if len(log)>16*1024*1024: log='[Earlier output retained on native host]\n'+log[-16*1024*1024:]
    with dbutil.connect() as conn:
        conn.execute('UPDATE unity_validation_job SET log_offset=?,log_tail=? WHERE id=?',(report['offset'],log[-16000:],job['id']))
    report['log']=log
    return report


def launch(worker, job, config, rig, *, test_filter=None):
    if test_filter is not None and not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.]{0,255}', test_filter):
        raise ValueError('Native tests require one exact namespace, class or method filter')
    path = job_dir(worker,job)
    bundle = None
    if job['bundle_digest']:
        body = catalog.cas_path(job['bundle_digest']).read_bytes()
        if len(body)>64*1024*1024 or hashlib.sha256(body).hexdigest()!=job['bundle_digest']:
            raise ValueError('Candidate bundle digest mismatch')
        bundle = path+'/candidate.bundle'
    payload = dict(worker,job_id=job['id'],worker_id=worker['id'],job_dir=path,
        base_sha=job['base_sha'],head_sha=job['head_sha'],bundle=bundle,
        timeout_s=900,editor_version=config['editor_version'],
        harness=base64.b64encode((Path(__file__).with_name('unity_native')/'compile.cs').read_bytes()).decode())
    if test_filter is not None:
        payload.update(check_mode='editmode', test_filter=test_filter)
    encoded=base64.b64encode(json.dumps(payload).encode()).decode()
    extension = 'ps1' if worker['platform']=='windows' else 'rb'
    source=(Path(__file__).with_name('unity_native')/('runner.'+extension)).read_text().replace('CONFIG_BASE64',encoded)
    if worker['platform']=='windows':
        remote(worker,rig,'$ErrorActionPreference="Stop"\nNew-Item -ItemType Directory '+quote(path)+' | Out-Null')
        if bundle:
            call([str(rig/'bin/dcl-ssh'),worker['transport'],'--push',str(catalog.cas_path(job['bundle_digest'])),bundle], timeout=120,
                 env={'DCL_RIG_REPO': str(rig)})
        with tempfile.NamedTemporaryFile(mode='w',suffix='.ps1') as runner:
            runner.write(source);runner.flush()
            call([str(rig/'windows/win-job.sh'),'run',worker['transport'],runner.name,'workflows-unity-'+str(job['id'])],timeout=90,
                 env={'DCL_RIG_REPO': str(rig)})
    else:
        remote(worker,rig,"require 'fileutils'\nDir.mkdir("+json.dumps(path)+")\n")
        if bundle:
            # The existing rig's SSH transport streams the bundle directly; no full checkout transfer.
            cmd=shlex.join(['/usr/bin/ruby','-e','File.binwrite(ARGV[0],STDIN.read)',bundle])
            argv=['bash','-c','. "$1/config.sh"; . "$1/lib/remote.sh"; "$2" "$3"','unity-bundle',str(rig),worker['transport'],cmd]
            call(argv,data=body,timeout=120)
        script="require 'base64'\njob="+json.dumps(path)+"\nFile.write(job+'/runner.rb',Base64.decode64('"+base64.b64encode(source.encode()).decode()+"'))\nrequire 'json'\nFile.write(job+'/job.plist',JSON.generate({Label:'workflows-unity-"+str(job['id'])+"',ProgramArguments:['/usr/bin/ruby',job+'/runner.rb'],StandardOutPath:job+'/runner.out',StandardErrorPath:job+'/runner.err',RunAtLoad:true,KeepAlive:false}))\nraise 'Invalid launchd plist' unless system('plutil','-convert','xml1',job+'/job.plist')\nraise 'launchctl failed' unless system('launchctl','bootstrap',\"gui/#{Process.uid}\",job+'/job.plist')\n"
        remote(worker,rig,script)


def finish(job, worker, report):
    result = report['result']
    if not isinstance(result,dict):
        return False
    if any(result.get(key)!=value for key,value in {'job_id':job['id'],'head_sha':job['head_sha'],
            'base_sha':job['base_sha'],'worker_id':worker['id']}.items()):
        raise ValueError('Native receipt does not match the leased job')
    state=result.get('state')
    if state not in ('passed','failed','blocked'):
        raise ValueError('Invalid native receipt state')
    if result.get('check_mode', 'compile') != 'compile':
        raise ValueError('A test receipt cannot satisfy a compiler queue job')
    if state in ('passed','failed') and (result.get('tested_sha')!=job['head_sha'] or result.get('editor_version')!='6000.5.9f1' or not result.get('checkout_clean')):
        raise ValueError('Native receipt lacks exact-head/cleanup evidence')
    if state=='passed' and (type(result.get('exit_code')) is not int or result.get('exit_code')!=0 or 'WORKFLOWS_COMPILE_OK' not in report['log']):
        raise ValueError('Native receipt lacks compiler success evidence')
    log='NATIVE UNITY COMPILER CHECK\n'+json.dumps(result,sort_keys=True)+'\n'+report['log']
    digest=hashlib.sha256(log.encode()).hexdigest();catalog.cas_write(digest,log)
    with dbutil.connect() as conn:
        conn.execute('UPDATE unity_validation_job SET state=?,result_json=?,log_digest=?,error=?,finished_at=datetime(\'now\') WHERE id=? AND state=\'running\'',
            (state,json.dumps(result,sort_keys=True),digest,result.get('error',''),job['id']))
    return True


def collect_test_evidence(worker, job, rig, test_filter):
    path = job_dir(worker, job)
    if worker['platform'] == 'windows':
        script = '''
$job=JOB
if(-not (Test-Path "$job/result.json")){throw 'Test runner has not finished'}
if((Get-Item "$job/tests.xml").Length -gt 16777216){throw 'Test XML exceeds evidence limit'}
@{receipt=(Get-Content "$job/result.json" -Raw | ConvertFrom-Json);xml_base64=[Convert]::ToBase64String([IO.File]::ReadAllBytes("$job/tests.xml"))} | ConvertTo-Json -Compress -Depth 5
'''.replace('JOB', quote(path))
    else:
        script = "require 'json'\nrequire 'base64'\njob="+json.dumps(path)+"\nraise 'Test runner has not finished' unless File.file?(job+'/result.json')\nraise 'Test XML exceeds evidence limit' if File.size(job+'/tests.xml')>16777216\nputs JSON.generate({receipt:JSON.parse(File.read(job+'/result.json')),xml_base64:Base64.strict_encode64(File.binread(job+'/tests.xml'))})\n"
    evidence = packet(remote(worker, rig, script))
    receipt = evidence['receipt']
    expected = dict(job_id=job['id'], worker_id=worker['id'], base_sha=job['base_sha'],
                    head_sha=job['head_sha'], tested_sha=job['head_sha'],
                    editor_version='6000.5.9f1', check_mode='editmode',
                    test_filter=test_filter, checkout_clean=True)
    if any(receipt.get(key) != value for key, value in expected.items()):
        raise ValueError('Test receipt lacks exact-source or cleanup evidence')
    raw = base64.b64decode(evidence['xml_base64'], validate=True)
    if len(raw)>16*1024*1024 or hashlib.sha256(raw).hexdigest()!=receipt.get('test_xml_sha256'):
        raise ValueError('Native test XML digest mismatch')
    return receipt, raw


def tick(config, route_config, rig):
    uv.init()
    digest,_,_=uv.fingerprint(uv.COMMANDS,route_config['environment'])
    if uv.adapter_digest()!=route_config['environment']['adapter_digest']:
        raise ValueError('Executor source does not match pinned adapter')
    for worker in config['workers']:
        with dbutil.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row=conn.execute("SELECT * FROM unity_validation_job WHERE worker_id=? AND state='running'",(worker['id'],)).fetchone()
            fresh=False
            if row is None:
                row=conn.execute("SELECT j.* FROM unity_validation_job j JOIN fix_branch f ON f.id=j.fix_branch_id WHERE j.state='queued' AND j.platform=? AND j.environment_digest=? AND j.base_sha=? AND f.repo_path=? ORDER BY j.id LIMIT 1",
                    (worker['platform'],digest,route_config['environment']['source_revision'],route_config['repo_path'])).fetchone()
                if row:
                    conn.execute("UPDATE unity_validation_job SET state='running',worker_id=?,started_at=datetime('now') WHERE id=?",(worker['id'],row['id']))
                    fresh=True
            job=dict(row) if row else None
        if job is None:
            continue
        try:
            if job.get('started_at'):
                age=(datetime.now(timezone.utc)-datetime.fromisoformat(job['started_at']).replace(tzinfo=timezone.utc)).total_seconds()
                if age>1100:
                    with dbutil.connect() as conn:
                        conn.execute("UPDATE unity_validation_job SET state='blocked',error='Native result deadline exceeded; inspect the host lane before retrying',finished_at=datetime('now') WHERE id=?",(job['id'],))
                    continue
            report=inspect(worker,job,rig)
            if fresh and not report['exists']:
                launch(worker,job,config,rig)
            elif finish(job,worker,report):
                print(json.dumps({'job_id':job['id'],'worker':worker['id'],'state':report['result']['state']}),flush=True)
            elif not report['exists']:
                # A crash before remote launch is safe to recover; launch itself refuses existing job directories.
                launch(worker,job,config,rig)
        except Exception as exc:
            with dbutil.connect() as conn:
                conn.execute('UPDATE unity_validation_job SET error=? WHERE id=?',(str(exc)[:2000],job['id']))
            print(json.dumps({'job_id':job['id'],'worker':worker['id'],'error':str(exc)[:2000]}),flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',required=True)
    parser.add_argument('--route',required=True)
    parser.add_argument('--rig',required=True)
    parser.add_argument('--once',action='store_true')
    args=parser.parse_args()
    config=unity_pool.load(args.config);route_config=json.loads(Path(args.route).read_text())
    while True:
        tick(config,route_config,Path(args.rig))
        with dbutil.connect() as conn:
            jobs=[dict(row) for row in conn.execute("SELECT id,worker_id,head_sha,state FROM unity_validation_job WHERE state='running'")]
        state=Path(os.environ.get('UNITY_EXECUTOR_STATE','/var/lib/data-tournaments-unity-pool'))
        temporary=state/'executor.json.tmp'
        temporary.write_text(json.dumps({'adapter_digest':uv.adapter_digest(),'collected_at':datetime.now(timezone.utc).isoformat(),'jobs':jobs}))
        os.chmod(temporary,0o640);os.replace(temporary,state/'executor.json')
        if args.once:return
        time.sleep(5)

if __name__=='__main__':main()
