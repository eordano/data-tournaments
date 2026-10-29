import base64
import json
import re
from pathlib import Path
import pytest
from bin import dbutil, rig_client_executor as executor, rig_client_queue
from tests.test_rig_client_queue import authorized
from tests.test_rig_capabilities import active_lane
from tests.test_lane_execution import correction
from tests.test_campaign_automation import automation_home


WORKER={'id':'macos-1','platform':'macos','transport':'ssh_macos_worker','lock':'/fixed/lock'}
ARTIFACT={'binary':'/fixed/Decentraland','binary_sha256':'a'*64,'source_sha':'b'*40,'metaforge':{'binary':'/fixed/metaforge','account':'workflows-test'}}


def test_launch_uses_only_supervisor_paths_and_typed_arguments(authorized, monkeypatch):
    token,_=authorized
    session=rig_client_queue.request(token,{'host':'macos-1','action':'start','position':[12,34]})
    with dbutil.connect(readonly=True) as conn:
        job=dict(conn.execute('SELECT * FROM campaign_rig_client WHERE session_id=?',(session['session_id'],)).fetchone())
    calls=[]
    monkeypatch.setattr(executor.transport,'remote',lambda worker,rig,script:calls.append(script))
    executor.launch(WORKER,job,ARTIFACT,Path('/rig'))
    source=base64.b64decode(re.search(r"Base64.decode64\('([A-Za-z0-9+/=]+)'\)",calls[0])[1]).decode()
    payload=json.loads(base64.b64decode(re.search(r"strict_decode64\('([A-Za-z0-9+/=]+)'\)",source)[1]))
    assert payload['binary']=='/fixed/Decentraland'
    assert payload['args'][0:4]==['--realm','https://dcl.one','--base-domain','dcl.one']
    assert payload['job_dir'].endswith(session['session_id'])
    assert payload['expires_at']>0


def test_stop_during_launch_is_preserved_and_forwarded(authorized, monkeypatch):
    token,_=authorized
    session=rig_client_queue.request(token,{'host':'macos-1','action':'start'})
    def launching(*args):
        assert rig_client_queue.request(token,{'host':'macos-1','action':'stop'})['state']=='stopping'
    monkeypatch.setattr(executor,'launch',launching)
    monkeypatch.setattr(executor,'inspect',lambda *a,**k:{'exists':False})
    executor.tick({'workers':[WORKER]},{'macos-1':ARTIFACT},Path('/rig'))
    assert rig_client_queue.request(token,{'host':'macos-1','action':'status'})['state']=='stopping'
    stops=[]
    monkeypatch.setattr(executor,'inspect',lambda *a,**k:stops.append(k.get('stop')) or {'exists':True,'result':{'session_id':session['session_id'],'state':'complete'}})
    executor.tick({'workers':[WORKER]},{'macos-1':ARTIFACT},Path('/rig'))
    assert stops==[True]
    assert rig_client_queue.request(token,{'host':'macos-1','action':'status'})['state']=='complete'


def test_resuming_a_launch_does_not_spawn_a_duplicate_client(authorized, monkeypatch):
    token,_=authorized
    rig_client_queue.request(token,{'host':'macos-1','action':'start'})
    monkeypatch.setattr(executor,'inspect',lambda *a,**k:{'exists':True})
    monkeypatch.setattr(executor,'launch',lambda *a:pytest.fail('Must not launch again'))
    executor.tick({'workers':[WORKER]},{'macos-1':ARTIFACT},Path('/rig'))
    assert rig_client_queue.request(token,{'host':'macos-1','action':'status'})['state']=='running'


def test_start_requires_operator_auth_configuration(authorized, monkeypatch):
    token,_=authorized
    session=rig_client_queue.request(token,{'host':'macos-1','action':'start'})
    with dbutil.connect(readonly=True) as conn:
        job=dict(conn.execute('SELECT * FROM campaign_rig_client WHERE session_id=?',(session['session_id'],)).fetchone())
    monkeypatch.setattr(executor.transport,'remote',lambda *a:pytest.fail('Must reject before remote execution'))
    with pytest.raises(ValueError,match='MetaForge'):
        executor.launch(WORKER,job,{k:v for k,v in ARTIFACT.items() if k!='metaforge'},Path('/rig'))
    for name in ['test;whoami','../human','test account','']:
        artifact=dict(ARTIFACT,metaforge={'binary':'/fixed/metaforge','account':name})
        with pytest.raises(ValueError,match='MetaForge'):
            executor.launch(WORKER,job,artifact,Path('/rig'))


def test_missing_verified_artifact_finishes_with_actionable_failure(authorized):
    token,_=authorized
    rig_client_queue.request(token,{'host':'macos-1','action':'start'})
    executor.tick({'workers':[WORKER]}, {}, Path('/rig'))
    status=rig_client_queue.request(token,{'host':'macos-1','action':'status'})
    assert status['state']=='failed'
    assert 'No verified client artifact' in status['error']


def test_client_authentication_reservation_serializes_unknown_and_shared_identities():
    import sqlite3
    conn=sqlite3.connect(':memory:')
    conn.executescript('''CREATE TABLE campaign_rig_client(session_id TEXT,host TEXT,state TEXT,error TEXT,updated_at TEXT);
        INSERT INTO campaign_rig_client VALUES('one','windows-1','queued','','');
        INSERT INTO campaign_rig_client VALUES('two','macos-1','queued','','');''')
    one={'session_id':'one','host':'windows-1'};two={'session_id':'two','host':'macos-1'}
    with conn:
        assert executor.claim_client_start(conn,one,{})
    with conn:
        assert not executor.claim_client_start(conn,two,{})
    assert conn.execute("SELECT state FROM campaign_rig_client WHERE session_id='two'").fetchone()[0]=='queued'
    shared={host:{'authentication_identity_sha256':'a'*64} for host in ('windows-1','macos-1')}
    with conn:
        assert not executor.claim_client_start(conn,two,shared)
    with conn:
        conn.execute("UPDATE campaign_rig_client SET state='complete' WHERE session_id='one'")
    with conn:
        assert executor.claim_client_start(conn,two,shared)


def test_only_distinct_valid_identity_fingerprints_allow_concurrent_clients():
    import sqlite3
    for other in (None,'not-a-digest','a'*64,'b'*64):
        conn=sqlite3.connect(':memory:')
        conn.executescript('''CREATE TABLE campaign_rig_client(session_id TEXT,host TEXT,state TEXT,error TEXT,updated_at TEXT);
            INSERT INTO campaign_rig_client VALUES('one','windows-1','stopping','','');
            INSERT INTO campaign_rig_client VALUES('two','macos-1','queued','','');''')
        artifacts={'windows-1':{'authentication_identity_sha256':other},'macos-1':{'authentication_identity_sha256':'a'*64}}
        with conn:
            assert executor.claim_client_start(conn,{'session_id':'two','host':'macos-1'},artifacts)==(other=='b'*64)
