import json
import pytest
from bin.pr_replay_corpus import agent_task, issue_references, screen


def test_template_examples_do_not_become_issue_links():
    assert issue_references('Fixes #9825 <!-- use #123 --> https://github.com/decentraland/unity-explorer/issues/9825') == [9825]


def test_blind_task_excludes_reference_metadata_and_network_links():
    report = {'title': 'Invalid seek', 'body': 'Reproduce on playback. https://github.com/example/fix',
              'number': 9825, 'reference_head': 'secret-oracle', 'diff': 'solution'}
    result = agent_task('case-1', [report])
    encoded = json.dumps(result)
    for withheld in ('secret-oracle', '9825', 'https://', '"diff"'):
        assert withheld not in encoded
    assert 'Invalid seek' in encoded
    with pytest.raises(ValueError):
        agent_task('case-1', [{**report, 'pull_request': {'url': 'solution'}}])


def test_screen_excludes_unmerged_and_evaluation_period(tmp_path):
    prs = [{'number': i, 'html_url': f'https://github.com/decentraland/unity-explorer/pull/{i}',
            'title': 'fix: defect', 'body': '', 'created_at': '2026-08-01T00:00:00Z',
            'merged_at': None} for i in range(1, 201)]
    prs[0]['merged_at'] = '2026-09-10T00:00:00Z'
    result = screen(prs, tmp_path, [])
    assert result[0]['disposition'] == 'reserved_to_avoid_campaign_evaluation_overlap'
    assert all(r['disposition'] == 'not_merged' for r in result[1:])
    assert all(r['training_eligible'] is False for r in result)
    with pytest.raises(ValueError):
        screen(prs[:-1], tmp_path, [])
