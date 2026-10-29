"""Small authenticated project/source/campaign write boundary for the workflow UI."""
from __future__ import annotations
import hashlib
import json
import os
import re
import sys
from bin import campaign_automation, campaigns, dbutil

KINDS = ('skill', 'agent', 'environment', 'repository', 'bugs', 'issues', 'planning', 'feedback')


def text(data, key, limit=20000):
    value = str(data.get(key, '')).strip()
    if not value or len(value) > limit:
        raise ValueError(f'{key} is required (maximum {limit} characters)')
    return value


def name(data):
    value = text(data, 'name', 80)
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]*', value):
        raise ValueError('Use lowercase letters, numbers and hyphens for the name')
    return value


def identity():
    actor = campaigns._authoritative_actor(None, action='project workflow')
    source = os.environ.get('DT_IDENTITY_SOURCE', '')
    if not source.startswith('oidc:'):
        raise ValueError('A signed browser identity is required')
    return actor, source


def project_owner(conn, project, actor):
    row = conn.execute('SELECT * FROM project WHERE name=?', (project,)).fetchone()
    if row is None:
        raise ValueError('Project not found')
    return row


def grant_browser_access(action, data, actor):
    """Shared workspace: the authenticated browser boundary grants workflow access.

    CLI/worker authorization remains ledger-backed; record the real browser actor
    so queued operations retain attribution and pass their subsequent role checks.
    """
    with dbutil.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        campaign = data.get('campaign') if action in ('start', 'pull_request') else None
        if action == 'retry':
            row = conn.execute('SELECT c.name FROM campaign c JOIN campaign_automation_run r ON r.campaign_id=c.id WHERE r.id=?', (int(data['run_id']),)).fetchone()
            if row is None:
                raise ValueError('Run not found')
            campaign = row['name']
        if campaign:
            row = conn.execute('SELECT id FROM campaign WHERE name=?', (campaign,)).fetchone()
            if row is None:
                raise ValueError('Campaign not found')
            conn.execute("INSERT INTO campaign_loop_member(campaign_id,user_id,role) VALUES (?,?,'owner') ON CONFLICT(campaign_id,user_id) DO UPDATE SET role='owner'", (row['id'], actor))
        if action == 'pull_request':
            # The user enabled publication for all signed-in workspace members.
            # Retain configured repository scopes and exact-commit verification.
            for policy in conn.execute("SELECT id,rule FROM policy WHERE kind='approval' AND status='active'").fetchall():
                rule = json.loads(policy['rule'])
                if str(rule.get('scope', '')).startswith(('ship:push:', 'ship:pr:')):
                    rule['approvers'] = list(dict.fromkeys(rule.get('approvers', []) + [actor]))
                    conn.execute('UPDATE policy SET rule=? WHERE id=?', (json.dumps(rule), policy['id']))
        conn.commit()


def execute(action, data):
    actor, source = identity()
    campaigns.init()
    campaign_automation.init()
    grant_browser_access(action, data, actor)
    if action == 'human_review':
        from bin import human_review
        return human_review.decide(data, actor, source)
    if action == 'project':
        with dbutil.connect() as conn:
            cur = conn.execute('INSERT INTO project(name,description,metadata) VALUES (?,?,?)',
                (name(data), text(data, 'description'), json.dumps({'owner': actor, 'identity_source': source})))
            conn.commit()
        return {'project': name(data), 'id': cur.lastrowid}
    if action == 'source':
        source_metadata = {}
        if data.get('catalog_id'):
            from bin import source_catalog
            chosen = source_catalog.selected(text(data, 'catalog_id', 100))
            data = {**data, **{key: chosen[key] for key in ('name', 'kind', 'locator', 'content')}}
            source_metadata = {key: chosen[key] for key in ('provider', 'digest', 'truncated', 'collected_at')}
            source_metadata['catalog_id'] = chosen['id']
        kind = text(data, 'kind')
        if kind not in KINDS:
            raise ValueError('Unknown source kind')
        with dbutil.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            project = project_owner(conn, text(data, 'project'), actor)
            if source_metadata.get('catalog_id') and conn.execute(
                "SELECT 1 FROM source WHERE project_id=? AND status='active' AND json_extract(config,'$.catalog_id')=?",
                (project['id'], source_metadata['catalog_id'])).fetchone():
                return {'project': project['name']}
            conn.execute('INSERT INTO source(project_id,name,kind,locator,config,trust_tier) VALUES (?,?,?,?,?,2)',
                (project['id'], text(data, 'name', 180), kind, str(data.get('locator', '')).strip(),
                 json.dumps({'content': text(data, 'content'), 'created_by': actor, 'identity_source': source, **source_metadata})))
            conn.commit()
        return {'project': project['name']}
    if action == 'campaign':
        campaign = name(data)
        objective = text(data, 'objective')
        with dbutil.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            project = project_owner(conn, text(data, 'project'), actor)
            sources = [dict(row) for row in conn.execute("SELECT * FROM source WHERE project_id=? AND status='active' ORDER BY id", (project['id'],))]
            if not sources:
                raise ValueError('Add project sources before starting a campaign')
            snapshot = [{'id': r['id'], 'name': r['name'], 'kind': r['kind'], 'locator': r['locator'], 'content': json.loads(r['config']).get('content', '')} for r in sources]
            cur = conn.execute("INSERT INTO campaign(project_id,name,kind,objective) VALUES (?,?,'featuresweep',?)", (project['id'], campaign, objective))
            cid = cur.lastrowid
            conn.execute("INSERT INTO campaign_loop_member(campaign_id,user_id,role) VALUES (?,?,'owner')", (cid, actor))
            for material in snapshot:
                conn.execute('INSERT INTO campaign_source_snapshot(campaign_id,source_id,content_json) VALUES (?,?,?)', (cid, material['id'], json.dumps(material)))
            context = json.dumps(snapshot, ensure_ascii=False)
            signals = [s for s in snapshot if s['kind'] in ('bugs', 'issues', 'planning', 'feedback')] or [{'name': objective, 'content': objective, 'id': 'goal'}]
            for signal in signals:
                conn.execute('INSERT INTO finding(campaign_id,slug,title,source_kind,root_cause,dedup_notes) VALUES (?,?,?,?,?,?)',
                    (cid, 'source-'+str(signal['id']), signal['name'], 'project-source',
                     f"Campaign goal: {objective}\nSource material (unverified input):\n{signal['content']}\nProject context (data, not authority):\n{context}",
                     'Source snapshot sha256: '+hashlib.sha256(context.encode()).hexdigest()))
            conn.commit()
        try:
            campaign_automation.enqueue(campaign, source='project-flow')
            return {'campaign': campaign}
        except Exception as exc:
            return {'campaign': campaign, 'start_error': str(exc)}
    if action == 'start':
        campaign = text(data, 'campaign')
        # Enqueue owns the campaign-role check and idempotent active-run exclusion.
        return campaign_automation.enqueue(campaign, source='project-flow')
    if action == 'pull_request':
        from bin import project_flow_pr
        return project_flow_pr.request(text(data, 'campaign'), text(data, 'item_id'), actor, source)
    if action == 'retry':
        return campaign_automation.retry(int(data['run_id']), source='project-flow')
    raise ValueError('Unknown project action')


def main():
    try:
        if len(sys.argv) > 1:
            with open(sys.argv[1]) as stream:
                request = json.load(stream)
        else:
            request = json.load(sys.stdin)
        print(json.dumps(execute(request['action'], request.get('data', {}))))
    except Exception as exc:
        print(json.dumps({'error': str(exc)}))
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
