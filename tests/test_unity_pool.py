import json
from pathlib import Path
import pytest
from bin import unity_pool


def test_probe_uses_configured_rig_instead_of_service_home(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setenv('DCL_RIG_REPO', '/wrong/home/rig')
    def run(argv, **kwargs):
        assert kwargs['env']['DCL_RIG_REPO'] == '/configured/rig'
        assert argv[0] == '/configured/rig/bin/dcl-ssh'
        return SimpleNamespace(returncode=0, stdout='{}', stderr='')
    monkeypatch.setattr(unity_pool.subprocess, 'run', run)
    config=unity_pool.load(Path(unity_pool.ROOT)/'configs/unity-workers.json')
    assert unity_pool.probe(config['workers'][0],Path('/configured/rig')) == {}


def test_pool_registers_both_platforms():
    config = unity_pool.load(Path(unity_pool.ROOT)/'configs/unity-workers.json')
    assert {w['id'] for w in config['workers']} == {'windows-1', 'macos-1'}
    assert config['max_jobs_per_worker'] == 1
    assert config['agent_location'] == 'supervisor'
    assert config['checkout_policy'] == 'existing-clean-only'


def test_unreachable_worker_does_not_hide_other_worker():
    config = unity_pool.load(Path(unity_pool.ROOT)/'configs/unity-workers.json')
    def probe(worker, rig):
        if worker['id'] == 'windows-1':
            raise TimeoutError('private diagnostic')
        return {'head':'a'*40, 'version':'6000.5.9f1', 'editor_present':True,
                'project_present':True, 'dirty_files':2, 'locked':False}
    result = unity_pool.collect(config, '/unused', probe)
    assert result['workers'][0]['status'] == 'offline'
    assert 'private diagnostic' not in json.dumps(result)
    assert result['workers'][1]['status'] == 'blocked'
    assert 'Checkout has 2 local changes' in result['workers'][1]['blockers']


def test_busy_and_editor_mismatch_never_ready():
    blockers = unity_pool.classify({'version':'6000.5.9f1', 'editor_present':False,
                                    'project_present':True, 'dirty_files':0, 'locked':True})
    assert 'Matching Unity editor missing' in blockers
    assert 'Unity lane is busy' in blockers


def test_duplicate_hosts_rejected(tmp_path):
    config = unity_pool.load(Path(unity_pool.ROOT)/'configs/unity-workers.json')
    config['workers'].append(config['workers'][0])
    path = tmp_path/'workers.json'
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match='unique'):
        unity_pool.load(path)


@pytest.mark.parametrize('key,value', [('agent_location', 'windows-1'), ('checkout_policy', 'reset')])
def test_worker_policy_cannot_silently_move_agents_or_replace_checkouts(tmp_path, key, value):
    config = unity_pool.load(Path(unity_pool.ROOT)/'configs/unity-workers.json')
    config[key] = value
    path = tmp_path/'workers.json'
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError):
        unity_pool.load(path)


def test_lfs_must_be_verified_even_when_checkout_is_clean():
    report = {'version': '6000.5.9f1', 'editor_present': True,
              'project_present': True, 'dirty_files': 0}
    assert 'Git LFS readiness not verified' in unity_pool.classify(report)
    report['missing_lfs_files'] = 14
    assert 'Checkout has 14 unexpanded Git LFS assets' in unity_pool.classify(report)
    report['missing_lfs_files'] = 0
    assert unity_pool.classify(report) == ['Campaign Unity execution adapter not connected']


def test_matching_installed_editor_does_not_allow_wrong_project_version():
    report = {'version': '6000.4.0f1', 'editor_present': True,
              'project_present': True, 'dirty_files': 0, 'missing_lfs_files': 0}
    assert 'Project Unity version differs from pool requirement: 6000.5.9f1' in unity_pool.classify(report, '6000.5.9f1')


def test_workers_at_different_revisions_are_reported():
    config = unity_pool.load(Path(unity_pool.ROOT)/'configs/unity-workers.json')
    def probe(worker, rig):
        return {'head': ('a' if worker['id'] == 'windows-1' else 'b') * 40,
                'version': '6000.5.9f1', 'editor_present': True,
                'project_present': True, 'dirty_files': 0, 'missing_lfs_files': 0}
    result = unity_pool.collect(config, '/unused', probe)
    assert all('Worker checkouts are on different revisions' in w['blockers'] for w in result['workers'])
