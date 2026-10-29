import subprocess
from bin.unity_regression import baseline_test_tree, record_native_pair, verify_native_pair
import pytest


def test_baseline_preserves_production_and_exact_test_code(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(['git', '-C', str(tmp_path), *args]).decode().strip()
    git('init', '-q')
    git('config', 'user.name', 'fixture')
    git('config', 'user.email', 'fixture@localhost')
    git('config', 'commit.gpgsign', 'false')
    (tmp_path/'Tests').mkdir()
    (tmp_path/'Controller.cs').write_text('before')
    (tmp_path/'Tests/Regression.cs').write_text('old test')
    git('add', '.')
    git('commit', '-qm', 'base')
    base=git('rev-parse', 'HEAD')
    (tmp_path/'Controller.cs').write_text('fixed')
    (tmp_path/'Tests/Regression.cs').write_text('new test')
    git('commit', '-qam', 'candidate')
    head=git('rev-parse', 'HEAD')
    (tmp_path/'Controller.cs').write_text('unrelated local edit')
    index=git('write-tree')
    objects_before = {p.relative_to(tmp_path): p.read_bytes() for p in (tmp_path/'.git/objects').rglob('*') if p.is_file()}
    result=baseline_test_tree(tmp_path,base,head,['Tests/Regression.cs'])
    assert {p.relative_to(tmp_path): p.read_bytes() for p in (tmp_path/'.git/objects').rglob('*') if p.is_file()} == objects_before
    tree=result['baseline_tree']
    assert git('write-tree')==index
    assert (tmp_path/'Controller.cs').read_text()=='unrelated local edit'
    with pytest.raises(ValueError,match='Tests'):
        baseline_test_tree(tmp_path,base,head,['Controller.cs'])
    (tmp_path/'Controller.cs').write_text('before')
    git('add', 'Controller.cs')
    git('commit', '-qm', 'independently constructed test-only fixture')
    baseline=git('rev-parse', 'HEAD')
    assert git('rev-parse', 'HEAD^{tree}') == tree
    assert git('show',tree+':Controller.cs')=='before'
    assert git('show',tree+':Tests/Regression.cs')=='new test'
    git('reset', '--hard', head)
    from bin import fix_branches, catalog
    import hashlib
    monkeypatch.setattr(fix_branches,'get_branch',lambda _:dict(repo_path=str(tmp_path),base_sha=base,head_sha=head))
    saved=[]
    monkeypatch.setattr(fix_branches,'record_validation',lambda *args,**kwargs:saved.append(kwargs) or 44)
    def write_cas(digest, content):
        target=tmp_path/'cas'/'sha256'/digest[:2]/digest
        target.parent.mkdir(parents=True,exist_ok=True)
        target.write_bytes(content.encode() if isinstance(content,str) else content)
    monkeypatch.setattr(catalog,'cas_write',write_cas)
    old=b'<test-run result="Failed(Child)"><test-case fullname="MVC.Race" result="Failed"><failure><message>Expected hidden</message></failure></test-case></test-run>'
    new=b'<test-run result="Passed"><test-case fullname="MVC.Race" result="Passed"/></test-run>'
    def receipt(sha,raw,code):
        return dict(check_mode='editmode',checkout_clean=True,editor_version='6000.5.9f1',
                    base_sha=base,head_sha=sha,tested_sha=sha,test_xml_sha256=hashlib.sha256(raw).hexdigest(),
                    worker_id='macos-1',test_filter='MVC.Race',exit_code=code)
    before=receipt(baseline,old,2);after=receipt(head,new,0)
    verified, environment = verify_native_pair(
        dict(repo_path=str(tmp_path), base_sha=base, head_sha=head),
        before, old, after, new, ['Tests/Regression.cs'], {'MVC.Race': 'Expected hidden'})
    assert verified['comparison']['assertion_transition_verified']
    assert verified['fixture']['candidate_sha'] == head
    assert saved == [] and not (tmp_path/'cas').exists()
    assert 'validation_id' not in verified
    assert head in environment
    result=record_native_pair(6,before,old,after,new,['Tests/Regression.cs'],{'MVC.Race':'Expected hidden'})
    assert result['validation_id']==44 and saved[0]['passed']
    from bin import draft_regression, dbutil
    import json
    with monkeypatch.context() as scoped:
        scoped.setattr(dbutil, 'data_home', lambda: tmp_path)
        scoped.setattr(catalog, 'cas_path', lambda digest: tmp_path/'cas'/'sha256'/digest[:2]/digest)
        manifest = dict(kind='incomplete-agent-draft-v1', parent_sha=head, snapshot_sha=head,
                        agent_completed=False, registered_candidate_advanced=False,
                        positive_training_signal=False, promotion_allowed=False)
        encoded = json.dumps(manifest).encode()
        identity = hashlib.sha256(encoded).hexdigest()
        directory = tmp_path/'incomplete-drafts'/identity
        directory.mkdir(parents=True)
        (directory/'manifest.json').write_bytes(encoded)
        assert draft_regression.feedback(6, identity) is None
        count = len(saved)
        digest = draft_regression.record(6, identity, before, old, after, new,
                                         ['Tests/Regression.cs'], {'MVC.Race': 'Expected hidden'})
        feedback = draft_regression.feedback(6, identity)
        assert feedback['comparison']['assertion_transition_verified']
        assert feedback['snapshot_sha'] == head and feedback['log_digest'] == digest
        assert feedback['positive_training_signal'] is False
        assert feedback['candidate_approved'] is False and len(saved) == count
        failed_after = receipt(head, old, 2)
        draft_regression.record(6, identity, before, old, failed_after, old,
                                ['Tests/Regression.cs'], {'MVC.Race': 'Expected hidden'})
        failed_feedback = draft_regression.feedback(6, identity)
        assert failed_feedback['comparison']['assertion_transition_verified'] is False
        assert failed_feedback['diagnostics']['candidate']['MVC.Race']['result'] == 'Failed'
        assert len(saved) == count
        with pytest.raises(ValueError, match='exit code disagrees'):
            draft_regression.record(6, identity, before, old, receipt(head, new, 2), new,
                                    ['Tests/Regression.cs'], {'MVC.Race': 'Expected hidden'})
        with pytest.raises(ValueError, match='test-result exit code'):
            draft_regression.record(6, identity, before, old, receipt(head, old, 137), old,
                                    ['Tests/Regression.cs'], {'MVC.Race': 'Expected hidden'})
        digest = draft_regression.record(6, identity, before, old, after, new,
                                         ['Tests/Regression.cs'], {'MVC.Race': 'Expected hidden'})
        with pytest.raises(ValueError, match='another draft'):
            draft_regression.feedback(7, identity)
        catalog.cas_path(after['test_xml_sha256']).write_bytes(b'corrupt')
        with pytest.raises(ValueError, match='source and XML'):
            draft_regression.feedback(6, identity)
        catalog.cas_path(after['test_xml_sha256']).write_bytes(new)
        catalog.cas_path(digest).write_bytes(b'corrupt')
        with pytest.raises(ValueError, match='digest mismatch'):
            draft_regression.feedback(6, identity)
    assert saved[0]['red_observed']==1 and saved[0]['green_passed']==1
    with pytest.raises(ValueError,match='same worker'):
        record_native_pair(6,before,old,dict(after,worker_id='windows-1'),new,['Tests/Regression.cs'],{'MVC.Race':'Expected hidden'})
    with pytest.raises(ValueError,match='only the identical'):
        record_native_pair(6,receipt(head,old,2),old,after,new,['Tests/Regression.cs'],{'MVC.Race':'Expected hidden'})
    assert len(saved)==1
    import sqlite3,json
    from bin.compile_signal_dataset import regression_signal
    connection=sqlite3.connect(':memory:')
    connection.executescript('''CREATE TABLE fix_branch(id INTEGER,repo_path TEXT,base_sha TEXT);
        CREATE TABLE fix_branch_validation(id INTEGER,fix_branch_id INTEGER,tested_sha TEXT,
        passed INTEGER,log_digest TEXT,environment_digest TEXT,environment_json TEXT,green_cmd TEXT);''')
    connection.execute('INSERT INTO fix_branch VALUES(6,?,?)',(str(tmp_path),base))
    recorded=saved[0]
    connection.execute('INSERT INTO fix_branch_validation VALUES(1,6,?,?,?,?,?,?)',
        (head,1,recorded['log_digest'],recorded['environment_digest'],recorded['environment_json'],recorded['green_cmd']))
    branch={'id':6,'head_sha':head}
    signal=regression_signal(connection,branch,tmp_path)
    assert signal['signal']=='paired_native_regression'
    assert signal['independent_work_order_success'] is None
    assert regression_signal(connection,dict(branch,head_sha=base),tmp_path) is None
    connection.execute('UPDATE fix_branch_validation SET passed=0')
    assert regression_signal(connection,branch,tmp_path) is None
    connection.execute('UPDATE fix_branch_validation SET passed=1')
    xml_path=tmp_path/'cas'/'sha256'/after['test_xml_sha256'][:2]/after['test_xml_sha256']
    xml_path.write_bytes(b'corrupt')
    with pytest.raises(ValueError,match='digest mismatch'):
        regression_signal(connection,branch,tmp_path)
    xml_path.write_bytes(new)
    forged=dict(result)
    forged['after_receipt']=dict(after,head_sha=base,tested_sha=base)
    raw=json.dumps(forged).encode();digest=hashlib.sha256(raw).hexdigest()
    write_cas(digest,raw)
    connection.execute('UPDATE fix_branch_validation SET log_digest=?',(digest,))
    with pytest.raises(ValueError,match='tested source'):
        regression_signal(connection,branch,tmp_path)
    forged=dict(result)
    timeout=old.replace(b'Expected hidden',b'Timeout value of 180000 ms was exceeded.')
    timeout_digest=hashlib.sha256(timeout).hexdigest();write_cas(timeout_digest,timeout)
    forged['before_receipt']=dict(before,test_xml_sha256=timeout_digest)
    raw=json.dumps(forged).encode();digest=hashlib.sha256(raw).hexdigest();write_cas(digest,raw)
    connection.execute('UPDATE fix_branch_validation SET log_digest=?',(digest,))
    with pytest.raises(ValueError,match='does not replay'):
        regression_signal(connection,branch,tmp_path)


def test_baseline_includes_explicit_test_assembly_and_metadata(tmp_path):
    def git(*args):
        return subprocess.check_output(['git', '-C', str(tmp_path), *args]).decode().strip()
    git('init', '-q')
    git('config', 'user.name', 'fixture')
    git('config', 'user.email', 'fixture@localhost')
    git('config', 'commit.gpgsign', 'false')
    (tmp_path / 'Controller.cs').write_text('unfixed production')
    git('add', '.')
    git('commit', '-qm', 'base')
    base = git('rev-parse', 'HEAD')
    files = {'Tests/Regression.cs': 'new test', 'Tests/Regression.cs.meta': 'guid: test',
             'Tests/Tests.asmref': '{"reference":"TestAssembly"}',
             'Tests/Tests.asmref.meta': 'guid: assembly'}
    (tmp_path / 'Tests').mkdir()
    for path, content in files.items():
        (tmp_path / path).write_text(content)
    (tmp_path / 'Controller.cs').write_text('fixed production')
    git('add', '.')
    git('commit', '-qm', 'candidate')
    head = git('rev-parse', 'HEAD')
    objects_before = {p.relative_to(tmp_path): p.read_bytes() for p in (tmp_path/'.git/objects').rglob('*') if p.is_file()}
    result = baseline_test_tree(tmp_path, base, head, list(files))
    assert {p.relative_to(tmp_path): p.read_bytes() for p in (tmp_path/'.git/objects').rglob('*') if p.is_file()} == objects_before
    (tmp_path/'Controller.cs').write_text('unfixed production')
    git('add', 'Controller.cs')
    git('commit', '-qm', 'independent test-only fixture')
    assert git('rev-parse', 'HEAD^{tree}') == result['baseline_tree']
    assert git('show', result['baseline_tree'] + ':Controller.cs') == 'unfixed production'
    assert set(result['test_files_sha256']) == set(files)
    for path, content in files.items():
        assert git('show', result['baseline_tree'] + ':' + path) == content
    with pytest.raises(ValueError, match='changed regression test code'):
        baseline_test_tree(tmp_path, base, head, ['Tests/Tests.asmref'])
    for forbidden in ['Runtime/Tests.asmref', 'Tests/payload.dll', 'Tests/../Controller.cs']:
        with pytest.raises(ValueError, match='inside Tests'):
            baseline_test_tree(tmp_path, base, head, ['Tests/Regression.cs', forbidden])
