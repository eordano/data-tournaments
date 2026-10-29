"""Publication follows recovery lineage without falling back to superseded code."""
import sqlite3

import pytest
from bin.project_flow_pr import _publication_branch


@pytest.fixture
def lineage():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript('''
      CREATE TABLE campaign(id INTEGER, name TEXT);
      CREATE TABLE campaign_loop_member(campaign_id INTEGER,user_id TEXT,role TEXT);
      CREATE TABLE campaign_domain_link(campaign_id INTEGER,domain_id INTEGER);
      CREATE TABLE campaign_automation_run(id INTEGER,campaign_id INTEGER);
      CREATE TABLE campaign_lane_execution(id INTEGER,run_id INTEGER,origin_item_id TEXT,
        fix_branch_id INTEGER,state TEXT);
      CREATE TABLE work_dispatch(id INTEGER,domain_id INTEGER,item_id TEXT,fix_branch_id INTEGER);
      CREATE TABLE fix_branch(id INTEGER,head_sha TEXT);
      INSERT INTO campaign VALUES(1,'one'),(2,'two');
      INSERT INTO campaign_loop_member VALUES(1,'alice','owner'),(2,'bob','owner');
      INSERT INTO campaign_domain_link VALUES(1,10),(2,20);
      INSERT INTO campaign_automation_run VALUES(1,1),(2,2);
      INSERT INTO fix_branch VALUES(4,'original'),(6,'recovered'),(7,'other-campaign');
      INSERT INTO work_dispatch VALUES(1,10,'item',4);
      INSERT INTO campaign_lane_execution VALUES(88,1,'item',6,'authored'),
        (89,2,'item',7,'authored');
    ''')
    yield conn
    conn.close()


def test_recovery_candidate_selected_without_dispatch_link(lineage):
    row = _publication_branch(lineage, 'one', 'item', 'alice')
    assert (row['id'], row['campaign_id'], row['head_sha']) == (6, 1, 'recovered')


@pytest.mark.parametrize('state,branch', [('authoring', None), ('failed', None),
                                           ('authored', None), ('excluded', None)])
def test_latest_attempt_prevents_publishing_superseded_candidate(lineage, state, branch):
    lineage.execute('INSERT INTO campaign_lane_execution VALUES(90,1,?,?,?)', ('item', branch, state))
    with pytest.raises(ValueError, match='Latest execution'):
        _publication_branch(lineage, 'one', 'item', 'alice')


def test_membership_and_campaign_scope_are_preserved(lineage):
    assert _publication_branch(lineage, 'two', 'item', 'alice') is None
    lineage.execute("UPDATE campaign_loop_member SET role='viewer' WHERE user_id='alice'")
    assert _publication_branch(lineage, 'one', 'item', 'alice') is None


@pytest.mark.parametrize('legacy_schema', [False, True])
def test_original_dispatch_still_supported(lineage, legacy_schema):
    lineage.execute('DELETE FROM campaign_lane_execution')
    if legacy_schema:
        lineage.execute('DROP TABLE campaign_lane_execution')
    assert _publication_branch(lineage, 'one', 'item', 'alice')['id'] == 4
