import json
import pytest
from bin import campaign_automation, dbutil, project_flow


def seed_review():
    campaign_automation.init()
    with dbutil.connect() as c:
        pid=c.execute("INSERT INTO project(name) VALUES ('review-project')").lastrowid
        cid=c.execute("INSERT INTO campaign(project_id,name,kind) VALUES (?,'review-campaign','featuresweep')",(pid,)).lastrowid
        did=c.execute("INSERT INTO domain(name,generator_prompt,judge_prompt,corpus_source) VALUES ('review-domain','generate','judge','{}')").lastrowid
        c.execute("INSERT INTO campaign_domain_link(campaign_id,domain_id,created_by,identity_source,source) VALUES (?,?,'alice','test','test')",(cid,did))
        sid=c.execute("INSERT INTO source(project_id,name,kind,locator,config) VALUES (?,'Repository','repository','https://github.com/example/repo','{}')",(pid,)).lastrowid
        c.execute('INSERT INTO campaign_source_snapshot VALUES (?,?,?)',(cid,sid,json.dumps(dict(id=sid,kind='repository',locator='https://github.com/example/repo'))))
        run=c.execute("INSERT INTO campaign_automation_run(campaign_id,domain_id,max_improvements,requested_by,identity_source,trace_id) VALUES (?,?,10,'alice','test',?)",(cid,did,'a'*32)).lastrowid
        c.execute("INSERT INTO campaign_automation_worker_lease_event(run_id,lease_id,state,lease_expires_at,actor,source) VALUES (?,?,'claimed',datetime('now','+1 hour'),'test-worker','test')",(run,'e'*32))
        payload=json.dumps(dict(title='Investigate callbacks',body='Report https://github.com/example/repo/issues/42'))
        c.execute("INSERT INTO campaign_automation_selection(run_id,item_id,standing_rank,pool_id) VALUES (?,'review-item',1,'pool')",(run,))
        c.execute("INSERT INTO campaign_automation_selection_snapshot(run_id,item_id,dispatch_key,points,played,rounds,work_type,destination,title,workorder_files_json,pair_keys_json,payload_json,snapshot_sha256) VALUES (?,'review-item',?,1,1,1,'investigation','human-queue','Investigate callbacks','[]','[]',?,?)",(run,'b'*64,payload,'c'*64))
        cfg=c.execute("SELECT id FROM job_configuration WHERE rater_type='human' LIMIT 1").fetchone()[0]
        c.execute("INSERT INTO pending_judgement(config_id,tournament_db_path,match_id,trace_payload,domain_id,status) VALUES (?,'test',0,?,?,'done')",(cfg,json.dumps({'item_a':'review-item','card_a':json.loads(payload),'item_b':'active-item','card_b':{'title':'Fix callback','body':'Current code work'}}),did))
        dispatch=c.execute("INSERT INTO work_dispatch(domain_id,dispatch_key,item_id,workorder_ref,destination,outcome,detail) VALUES (?,?,'review-item','review-item','human-queue','routed-to-human','Investigation needs reproduction')",(did,'b'*64)).lastrowid
        c.execute("INSERT INTO work_dispatch(domain_id,dispatch_key,item_id,workorder_ref,destination,outcome,branch_name) VALUES (?,?,'active-item','active-item','branch-author','claimed','campaign/active')",(did,'d'*64))
    from bin.branch_author import _AgentOutputLedger
    _AgentOutputLedger('campaign/active','active-item').write('Reading callback code and reproducing the issue\n')
    return dict(campaign='review-campaign',item_id='review-item',dispatch_id=dispatch,expected_review_id=0)


@pytest.fixture
def review(tmp_data_home,monkeypatch):
    monkeypatch.setenv('DT_OPERATOR','alice')
    monkeypatch.setenv('DT_IDENTITY_SOURCE','oidc:["issuer","alice"]')
    return seed_review()


def test_notes_remain_open_and_stale_submissions_fail(review):
    result=project_flow.execute('human_review',dict(review,decision='note',notes='Need a minimal reproduction'))
    with pytest.raises(ValueError,match='changed'):
        project_flow.execute('human_review',dict(review,decision='close',notes='Done',evidence='Regression test passed'))
    result=project_flow.execute('human_review',dict(review,expected_review_id=result['review_id'],decision='close',notes='No defect reproduced',evidence='Test command and output recorded'))
    with dbutil.connect() as c:
        assert c.execute('SELECT COUNT(*) FROM work_human_review').fetchone()[0]==2
        assert c.execute('SELECT outcome FROM work_dispatch WHERE id=?',(review['dispatch_id'],)).fetchone()[0]=='routed-to-human'


def test_evidence_scope_identity_and_route_validation(review,monkeypatch):
    for changes,match in [({'decision':'close'},'Evidence'),({'decision':'route','evidence':'Wrong repo','owner_url':'javascript:alert(1)'},'HTTPS'),({'decision':'note','campaign':'other'},'not awaiting')]:
        with pytest.raises(ValueError,match=match):
            project_flow.execute('human_review',dict(review,notes='Review findings',**changes))
    monkeypatch.setenv('DT_IDENTITY_SOURCE','service')
    with pytest.raises(ValueError,match='signed'):
        project_flow.execute('human_review',dict(review,decision='note',notes='Not authenticated'))


def test_followup_preserves_original_links_and_needs_explicit_start(review):
    result=project_flow.execute('human_review',dict(review,decision='followup',notes='Reproduce callback nesting then fix the duplicate call',evidence='Reproduction attached'))
    with dbutil.connect() as c:
        followup=c.execute('SELECT * FROM campaign WHERE name=?',(result['followup_campaign'],)).fetchone()
        assert followup
        assert c.execute('SELECT COUNT(*) FROM campaign_source_snapshot WHERE campaign_id=?',(followup['id'],)).fetchone()[0]==1
        finding=c.execute('SELECT root_cause FROM finding WHERE campaign_id=?',(followup['id'],)).fetchone()[0]
        assert 'https://github.com/example/repo/issues/42' in finding
        assert c.execute('SELECT COUNT(*) FROM campaign_automation_run WHERE campaign_id=?',(followup['id'],)).fetchone()[0]==0
    with pytest.raises(ValueError,match='changed'):
        project_flow.execute('human_review',dict(review,expected_review_id=result['review_id'],decision='note',notes='Too late'))


def test_failed_attempt_can_be_reviewed_without_retrying_it(review):
    with dbutil.connect() as c:
        failed=c.execute("INSERT INTO work_dispatch(domain_id,dispatch_key,item_id,workorder_ref,destination,outcome,detail) SELECT domain_id,?,'review-item','review-item','branch-author','failed','Stopped at 60 turns' FROM work_dispatch WHERE id=?", ('f'*64,review['dispatch_id'])).lastrowid
    result=project_flow.execute('human_review',dict(review,dispatch_id=failed,decision='note',notes='A smaller reproduction is needed'))
    with dbutil.connect() as c:
        assert c.execute('SELECT outcome FROM work_dispatch WHERE id=?',(failed,)).fetchone()[0]=='failed'
        assert c.execute('SELECT decision FROM work_human_review WHERE id=?',(result['review_id'],)).fetchone()[0]=='note'
