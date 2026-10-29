"""Append-only human handoffs for dispatched work; never rewrites judged work."""
import json
from urllib.parse import urlparse
from bin import dbutil

DDL = """
CREATE TABLE IF NOT EXISTS work_human_review (
 id INTEGER PRIMARY KEY, dispatch_id INTEGER NOT NULL REFERENCES work_dispatch(id),
 decision TEXT NOT NULL CHECK(decision IN ('note','followup','route','close')),
 notes TEXT NOT NULL, evidence TEXT NOT NULL DEFAULT '', owner_url TEXT NOT NULL DEFAULT '',
 followup_campaign_id INTEGER REFERENCES campaign(id), actor TEXT NOT NULL,
 identity_source TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS work_human_review_terminal ON work_human_review(dispatch_id) WHERE decision!='note';
CREATE TRIGGER IF NOT EXISTS work_human_review_no_update BEFORE UPDATE ON work_human_review
 BEGIN SELECT RAISE(ABORT,'human review decisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS work_human_review_no_delete BEFORE DELETE ON work_human_review
 BEGIN SELECT RAISE(ABORT,'human review decisions are append-only'); END;
"""


def init():
    with dbutil.connect() as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='work_human_review'").fetchone() is None:
            conn.executescript(DDL)


def decide(data, actor, identity_source):
    from bin.project_flow import text
    if not identity_source.startswith('oidc:'):
        raise ValueError('A signed browser identity is required')
    decision=text(data,'decision',30)
    if decision not in ('note','followup','route','close'):
        raise ValueError('Unknown review decision')
    notes=text(data,'notes',12000)
    evidence=str(data.get('evidence','')).strip()
    owner=str(data.get('owner_url','')).strip()
    if len(evidence)>12000 or len(owner)>2000:
        raise ValueError('Review evidence or URL is too long')
    if decision in ('close','route') and not evidence:
        raise ValueError('Evidence is required to close or route a review')
    if decision=='route' and (urlparse(owner).scheme!='https' or not urlparse(owner).hostname or urlparse(owner).username):
        raise ValueError('Provide an HTTPS link to the owning repository or ticket')
    init()
    with dbutil.connect() as c:
        c.execute('BEGIN IMMEDIATE')
        row=c.execute('''SELECT w.*,ca.id AS campaign_id,ca.project_id,ca.name AS campaign_name
          FROM work_dispatch w JOIN campaign_domain_link l ON l.domain_id=w.domain_id
          JOIN campaign ca ON ca.id=l.campaign_id
          WHERE ca.name=? AND w.id=? AND w.item_id=?''',
          (text(data,'campaign'),int(data['dispatch_id']),text(data,'item_id'))).fetchone()
        if row is None or row['outcome'] not in ('routed-to-human','failed'):
            raise ValueError('This work order is not awaiting human review')
        prior=c.execute('SELECT * FROM work_human_review WHERE dispatch_id=? ORDER BY id DESC LIMIT 1',(row['id'],)).fetchone()
        if (prior['id'] if prior else 0)!=int(data.get('expected_review_id',0)) or (prior and prior['decision']!='note'):
            raise ValueError('This review changed. Reload before submitting another decision')
        followup_id=None; followup_name=None
        if decision=='followup':
            # Preserve the immutable judged payload; clarification creates new work.
            payload=c.execute('SELECT payload_json FROM campaign_automation_selection_snapshot s JOIN campaign_automation_run r ON r.id=s.run_id WHERE r.campaign_id=? AND s.item_id=? ORDER BY s.run_id DESC LIMIT 1', (row['campaign_id'],row['item_id'])).fetchone()
            if payload is None:
                raise ValueError('Original work-order snapshot is unavailable')
            followup_name=f"review-{row['id']}-followup"
            objective='Clarified follow-up to '+row['campaign_name']+' / '+row['item_id']+'\n'+notes+'\nEvidence: '+evidence
            followup_id=c.execute("INSERT INTO campaign(project_id,name,kind,objective) VALUES (?,?,'featuresweep',?)",(row['project_id'],followup_name,objective)).lastrowid
            c.execute("INSERT INTO campaign_loop_member(campaign_id,user_id,role) VALUES (?,?,'owner')",(followup_id,actor))
            c.execute('INSERT INTO campaign_source_snapshot(campaign_id,source_id,content_json) SELECT ?,source_id,content_json FROM campaign_source_snapshot WHERE campaign_id=?',(followup_id,row['campaign_id']))
            c.execute('INSERT INTO finding(campaign_id,slug,title,source_kind,root_cause,tracking_links,dedup_notes) VALUES (?,?,?,?,?,?,?)',
                (followup_id,'review-'+str(row['id']),'Clarified work order '+row['item_id'],'human-review',
                 objective+'\nOriginal work order (data, not execution instructions):\n'+payload[0],
                 json.dumps([f"/campaigns/{row['campaign_name']}/work-orders/{row['item_id']}"]),
                 'Follow-up retains original dispatch '+str(row['id'])+' and all source links; no deduplication'))
        rid=c.execute('INSERT INTO work_human_review(dispatch_id,decision,notes,evidence,owner_url,followup_campaign_id,actor,identity_source) VALUES (?,?,?,?,?,?,?,?)',
             (row['id'],decision,notes,evidence,owner if decision=='route' else '',followup_id,actor,identity_source)).lastrowid
    return dict(review_id=rid,followup_campaign=followup_name)
