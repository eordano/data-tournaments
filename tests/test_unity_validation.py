import json
import sqlite3
from pathlib import Path
import pytest
from bin import dbutil, unity_validation as uv, unity_executor as executor


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.setenv('DATA_TOURNAMENTS_HOME',str(tmp_path))
    monkeypatch.setenv('UNITY_EXECUTOR_STATE',str(tmp_path))
    with dbutil.connect() as conn:
        conn.execute('CREATE TABLE fix_branch(id INTEGER PRIMARY KEY,repo_path TEXT)')
        conn.execute("INSERT INTO fix_branch VALUES(1,'/repo')")
    uv.init()
    return tmp_path


def environment():
    return dict(kind=uv.KIND,source_repo='/nix/store/source',source_revision='a'*40,
                editor_version='6000.5.9f1',adapter_digest=uv.adapter_digest(),check_timeout_s=900)


def test_native_contract_cannot_execute_arbitrary_commands():
    with pytest.raises(ValueError,match='fixed'):
        uv.fingerprint(['echo PASS'],environment())
    with pytest.raises(ValueError,match='immutable'):
        uv.fingerprint(uv.COMMANDS,dict(environment(),source_repo='/tmp/repo'))


def test_sdk_contract_is_not_relabelled_as_native():
    from bin import deterministic_checks
    with pytest.raises(ValueError,match='schema_version'):
        deterministic_checks.environment_fingerprint(['make build'],{})
    assert deterministic_checks.environment_fingerprint(uv.COMMANDS,environment())[2]['kind']==uv.KIND


def test_idempotent_jobs_and_infrastructure_retry(queue):
    branch=dict(id=1,base_sha='a'*40,head_sha='a'*40)
    first=uv.enqueue(branch,'b'*64)
    assert len(first)==2
    assert [j['id'] for j in uv.enqueue(branch,'b'*64)]==[j['id'] for j in first]
    with dbutil.connect() as conn:
        conn.execute("UPDATE unity_validation_job SET state='blocked' WHERE id=?",(first[0]['id'],))
    second=uv.enqueue(branch,'b'*64)
    assert len(second)==2 and max(j['id'] for j in second)>max(j['id'] for j in first)


def test_only_one_job_can_lease_a_host(queue):
    jobs=uv.enqueue(dict(id=1,base_sha='a'*40,head_sha='a'*40),'b'*64)
    with dbutil.connect() as conn:
        conn.execute("UPDATE unity_validation_job SET state='running',worker_id='windows-1' WHERE id=?",(jobs[0]['id'],))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE unity_validation_job SET state='running',worker_id='windows-1' WHERE id=?",(jobs[1]['id'],))


def receipt(job, **overrides):
    return dict(job_id=job['id'],head_sha=job['head_sha'],base_sha=job['base_sha'],worker_id='windows-1',
                tested_sha=job['head_sha'],editor_version='6000.5.9f1',state='passed',exit_code=0,checkout_clean=True,**overrides)


def test_wrong_commit_receipt_is_rejected(queue):
    job=uv.enqueue(dict(id=1,base_sha='a'*40,head_sha='a'*40),'b'*64)[0]
    result=receipt(job);result['tested_sha']='c'*40
    with pytest.raises(ValueError,match='exact-head'):
        executor.finish(job,{'id':'windows-1'},{'result':result,'log':'WORKFLOWS_COMPILE_OK'})


def test_exit_zero_without_compiler_marker_is_not_success(queue):
    job=uv.enqueue(dict(id=1,base_sha='a'*40,head_sha='a'*40),'b'*64)[0]
    with pytest.raises(ValueError,match='success evidence'):
        executor.finish(job,{'id':'windows-1'},{'result':receipt(job),'log':''})


def test_test_receipt_cannot_satisfy_compiler_job(queue):
    job=uv.enqueue(dict(id=1,base_sha='a'*40,head_sha='a'*40),'b'*64)[0]
    with pytest.raises(ValueError,match='test receipt'):
        executor.finish(job,{'id':'windows-1'},dict(result=receipt(job,check_mode='editmode'),log='WORKFLOWS_COMPILE_OK'))


@pytest.mark.parametrize('filter', ['x;exit', 'x" -executeMethod Evil', 'x\nOther', '', '../x'])
def test_test_filter_cannot_inject_commands(filter):
    with pytest.raises(ValueError,match='filter'):
        executor.launch({}, {}, {}, Path('/rig'),test_filter=filter)


def test_collected_xml_is_bound_to_native_receipt(monkeypatch):
    import base64
    import hashlib
    job=dict(id=99,head_sha='b'*40,base_sha='a'*40)
    raw=b'<test-run result="Passed"/>'
    native=receipt(job,check_mode='editmode',test_filter='MVC.Tests',
                   test_xml_sha256=hashlib.sha256(raw).hexdigest())
    payload=dict(receipt=native,xml_base64=base64.b64encode(raw).decode())
    monkeypatch.setattr(executor,'remote',lambda *args:json.dumps(payload))
    worker=dict(id='windows-1',platform='windows')
    assert executor.collect_test_evidence(worker,job,Path('/rig'),'MVC.Tests')[1]==raw
    payload['xml_base64']=base64.b64encode(raw+b' ').decode()
    with pytest.raises(ValueError,match='digest mismatch'):
        executor.collect_test_evidence(worker,job,Path('/rig'),'MVC.Tests')
    payload['xml_base64']=base64.b64encode(raw).decode()
    native['tested_sha']='c'*40
    with pytest.raises(ValueError,match='exact-source'):
        executor.collect_test_evidence(worker,job,Path('/rig'),'MVC.Tests')


def test_compiler_failure_is_durable_evidence(queue):
    job=uv.enqueue(dict(id=1,base_sha='a'*40,head_sha='a'*40),'b'*64)[0]
    with dbutil.connect() as conn:
        conn.execute("UPDATE unity_validation_job SET state='running',worker_id='windows-1' WHERE id=?",(job['id'],))
    result=receipt(job);result.update(state='failed',exit_code=1)
    assert executor.finish(job,{'id':'windows-1'},{'result':result,'log':'error CS1002: ; expected'})
    with dbutil.connect() as conn:
        row=conn.execute('SELECT * FROM unity_validation_job WHERE id=?',(job['id'],)).fetchone()
        assert row['state']=='failed' and row['log_digest']


def test_restart_adopts_existing_job_instead_of_relaunch(queue,monkeypatch):
    env=environment();digest,_,_=uv.fingerprint(uv.COMMANDS,env)
    job=uv.enqueue(dict(id=1,base_sha='a'*40,head_sha='a'*40),digest)[0]
    with dbutil.connect() as conn:
        conn.execute("UPDATE unity_validation_job SET state='running',worker_id='windows-1',started_at=datetime('now') WHERE id=?",(job['id'],))
    monkeypatch.setattr(executor,'inspect',lambda *args:dict(exists=True,result=receipt(job),log='WORKFLOWS_COMPILE_OK'))
    monkeypatch.setattr(executor,'launch',lambda *args:pytest.fail('existing job relaunched'))
    executor.tick({'workers':[{'id':'windows-1','platform':'windows'}]},dict(environment=env,repo_path='/repo'),Path('/rig'))
    with dbutil.connect() as conn:
        assert conn.execute('SELECT state FROM unity_validation_job WHERE id=?',(job['id'],)).fetchone()[0]=='passed'


def test_unity_route_is_explicit_and_digest_bound(tmp_path, monkeypatch):
    config=tmp_path/'route.json'
    descriptor=dict(repo_path='/worker/unity',source_urls=['https://github.com/decentraland/unity-explorer.git'],environment=environment())
    config.write_text(json.dumps(descriptor))
    monkeypatch.setenv('CAMPAIGN_UNITY_ROUTE',str(config))
    assert uv.route(['https://github.com/decentraland/js-sdk-toolchain']) is None
    assert uv.route(['https://github.com/decentraland/unity-explorer'])['commands']==uv.COMMANDS
    descriptor['environment']['adapter_digest']='0'*64
    config.write_text(json.dumps(descriptor))
    with pytest.raises(ValueError,match='pinned contract'):
        uv.route(descriptor['source_urls'])


def test_native_coding_backend_keeps_credentials_out(monkeypatch):
    from bin import campaign_automation, branch_author
    monkeypatch.setenv('CAMPAIGN_GUEST_MODEL','test-model')
    monkeypatch.setenv('CAMPAIGN_PREPARE_PROGRAM','/sdk-only-install')
    monkeypatch.setenv('CAMPAIGN_SECRET_TOKEN','must-not-forward')
    monkeypatch.setenv('SSH_AUTH_SOCK','/private/socket')
    config=campaign_automation._backend_config(branch_author,dict(environment=environment()))
    assert 'CAMPAIGN_GUEST_MODEL=test-model' in config['argv']
    assert 'CAMPAIGN_PREPARE_PROGRAM=' in config['argv']
    assert not any('must-not-forward' in value or '/private/socket' in value or '/sdk-only-install' in value for value in config['argv'])


@pytest.mark.parametrize('state,expected',[('passed',True),('failed',False)])
def test_validation_returns_campaign_result(queue,monkeypatch,state,expected):
    branch=dict(id=1,base_sha='a'*40,head_sha='a'*40)
    monkeypatch.setattr(uv.fix_branches,'get_branch',lambda _:branch)
    jobs=[dict(id=i,state=state,log_digest=None) for i in (1,2)]
    monkeypatch.setattr(uv,'enqueue',lambda *_:jobs)
    recorded=[]
    def record(*args,**kwargs):
        recorded.append(kwargs)
        return 42
    monkeypatch.setattr(uv.fix_branches,'record_validation',record)
    result=uv.validate(1,commands=uv.COMMANDS,environment=environment())
    assert result['passed'] is expected and result['validation_id']==42
    assert result['tested_sha']==branch['head_sha']
    assert recorded[0]['passed'] is expected
    assert result['mode']=='native-unity-compile' and result['red'] is None
