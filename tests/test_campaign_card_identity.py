import sqlite3
from bin.generate_cards import retain_campaign_work_order


def test_campaign_regeneration_preserves_judged_payload_and_identity():
    c = sqlite3.connect(':memory:')
    c.execute('CREATE TABLE generated_work_order(domain_id INTEGER,item_id TEXT,payload TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(domain_id,item_id))')
    original = {'title': 'Original plan', 'source_ref': 'campaign:one/finding/github-42', 'body': 'Pinned evidence'}
    assert retain_campaign_work_order(c, 1, original) == original
    c.commit()
    assert retain_campaign_work_order(c, 1, dict(original, title='Regenerated plan')) == original
    c.commit()
    assert c.execute('SELECT count(*) FROM generated_work_order').fetchone()[0] == 1
    assert retain_campaign_work_order(c, 2, dict(original, title='Other campaign'))['title'] == 'Other campaign'
    c.commit()


def test_non_campaign_sources_can_have_multiple_plans():
    c = sqlite3.connect(':memory:')
    c.execute('CREATE TABLE generated_work_order(domain_id INTEGER,item_id TEXT,payload TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(domain_id,item_id))')
    for title in ['Fix A','Fix B']:
        retain_campaign_work_order(c, 1, {'title': title, 'body': title, 'source_ref': 'file:README'})
        c.commit()
    assert c.execute('SELECT count(*) FROM generated_work_order').fetchone()[0] == 2
