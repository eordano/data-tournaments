import json
import pytest
from bin import source_catalog, project_flow
from tests.test_project_flow import flow


def test_catalog_selection_uses_collected_content_not_browser_payload(flow, monkeypatch):
    chosen = source_catalog.entry('Lore · Forge', 'issues', '123', 'Fix callback',
                                  'https://forge.example.com/example/sdk/issues/123', 'Recorded bug report')
    catalog = flow/'sources.json'
    catalog.write_text(json.dumps({'schema': 1, 'collected_at': '2026-09-16T00:00:00Z', 'entries': [chosen], 'errors': []}))
    monkeypatch.setenv('DATA_TOURNAMENTS_SOURCE_CATALOG', str(catalog))
    project_flow.execute('source', {'project': 'sdk', 'catalog_id': chosen['id'],
                                    'kind': 'repository', 'content': 'forged browser content', 'name': 'forged'})
    from bin import dbutil
    with dbutil.connect() as conn:
        row = conn.execute('SELECT kind,name,config FROM source').fetchone()
    assert row['kind'] == 'issues'
    assert row['name'] == 'Fix callback'
    config = json.loads(row['config'])
    assert config['content'] == 'Recorded bug report'
    assert config['digest'] == chosen['digest']
    with pytest.raises(ValueError, match='no longer available'):
        project_flow.execute('source', {'project': 'sdk', 'catalog_id': '../../secrets'})


def test_catalog_bounds_excerpts_and_identifies_provider():
    a = source_catalog.entry('Lore', 'skill', 'one', 'Name', '/allowed/SKILL.md', 'a'*25000)
    b = source_catalog.entry('Umbrella', 'skill', 'one', 'Name', '/allowed/SKILL.md', 'a'*25000)
    assert a['truncated'] and len(a['content']) == source_catalog.MAX_CONTENT
    assert a['id'] != b['id']


def test_database_reads_refuse_other_hosts_and_ports():
    for url in ['postgres://user:secret@evil.example:5433/test', 'postgres://user:secret@127.0.0.1:5432/test']:
        with pytest.raises(ValueError, match='outside'):
            source_catalog.query(url, 'SELECT 1', 'never-executed')


def test_curated_rig_skill_links_are_allowed_but_other_targets_are_not(tmp_path):
    lore = tmp_path/'lore'
    (lore/'lorebook').mkdir(parents=True)
    (lore/'lorebook/lorebook.toml').write_text('')
    umbrella = tmp_path/'one/umbrella'
    umbrella.mkdir(parents=True)
    skill = tmp_path/'one/rig/skills/bug-campaign'
    skill.mkdir(parents=True)
    (skill/'SKILL.md').write_text('Investigate recorded bugs')
    outside = tmp_path/'secrets'
    outside.mkdir()
    (outside/'SKILL.md').write_text('must not be exported')
    links = tmp_path/'skills'
    links.mkdir()
    (links/'bug-campaign').symlink_to(skill, target_is_directory=True)
    (links/'bad').symlink_to(outside, target_is_directory=True)
    result = source_catalog.build(lore, umbrella, links, 'unused')
    entries = [entry for entry in result['entries'] if entry['kind'] == 'skill']
    assert [entry['name'] for entry in entries] == ['bug-campaign']
    assert 'must not be exported' not in json.dumps(result)
