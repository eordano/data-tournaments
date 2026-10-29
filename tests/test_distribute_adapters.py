import hashlib
import json
import sys

import pytest
from bin.distribute_adapters import REMOTE, candidate_name


def test_candidate_identity_includes_config_and_weights():
    a={'adapter_model.safetensors':'a'*64,'adapter_config.json':'b'*64}
    assert candidate_name(a)!=candidate_name({**a,'adapter_config.json':'c'*64})
    with pytest.raises(ValueError):candidate_name({**a,'extra':'d'*64})


def test_receiver_stages_offline_and_refuses_corrupt_installed_artifact(tmp_path,monkeypatch,capsys):
    stage=tmp_path/'stage';stage.mkdir()
    (stage/'adapter_model.safetensors').write_bytes(b'test weights')
    (stage/'adapter_config.json').write_text(json.dumps({'base_model_name_or_path':'/exact/base'}))
    files={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in stage.iterdir()}
    payload={'action':'install','root':str(tmp_path/'dest'),'stage':str(stage),'candidate':candidate_name(files),'files':files,'base':'/exact/base'}
    monkeypatch.setattr(sys,'argv',['remote',json.dumps(payload)])
    monkeypatch.setattr('subprocess.check_output',lambda *a,**k:'0\n')
    with pytest.raises(SystemExit):exec(REMOTE,{})
    assert json.loads(capsys.readouterr().out)['status']=='staged'
    (tmp_path/'dest'/payload['candidate']/'adapter_model.safetensors').write_bytes(b'corrupt')
    with pytest.raises(ValueError,match='installed digest mismatch'):exec(REMOTE,{})


def test_source_requires_successful_laguna_job(tmp_path,monkeypatch,capsys):
    folder=tmp_path/'adapter';folder.mkdir()
    (folder/'adapter_model.safetensors').write_bytes(b'weights')
    (folder/'adapter_config.json').write_text('{"base_model_name_or_path":"/base"}')
    job={'id':'job-1','status':'failed','model':'/base','metrics':{'trainer':'laguna_full_graph','all_grads_finite':True}}
    (folder/'job.json').write_text(json.dumps(job))
    monkeypatch.setattr(sys,'argv',['remote',json.dumps({'action':'discover','root':str(tmp_path),'base':'/base'})])
    exec(REMOTE,{})
    assert json.loads(capsys.readouterr().out)==[]
    job['status']='succeeded';(folder/'job.json').write_text(json.dumps(job))
    exec(REMOTE,{})
    assert len(json.loads(capsys.readouterr().out))==1
