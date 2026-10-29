import hashlib
import json

import pytest

from bin.prepare_laguna_training import prepare


def fixture(tmp_path):
    base = tmp_path / 'base'
    base.mkdir()
    for name in ('config.json', 'tokenizer.json'):
        (base / name).write_text('{}')
    (base / 'model.safetensors.index.json').write_text('{"weight_map":{"w":"model.safetensors"}}')
    (base / 'model.safetensors').write_bytes(b'fixture')
    data = tmp_path / 'data'
    data.mkdir()
    for split, origins in [('train', ['a', 'c']), ('validation', ['b'])]:
        (data / (split + '.jsonl')).write_text('{"prompt":"x","completion":"y"}\n' * len(origins))
        (data / (split + '-provenance.json')).write_text(json.dumps([{'origin_item_id': origin} for origin in origins]))
    manifest = {'promotion_allowed': False, 'base': str(base), 'train_rows': 2, 'validation_rows': 1,
                'files': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in data.iterdir()}}
    (data / 'manifest.json').write_text(json.dumps(manifest))
    return data, base


def test_prepares_isolated_configuration_without_submitting(tmp_path):
    data, base = fixture(tmp_path)
    out = tmp_path / 'out'
    assert prepare(data, base, out)['submitted'] is False
    env = json.loads((out / 'trainer-environment.json').read_text())
    assert env['NV_ALLOW_RUNTIME_LORA_UPDATING'] == '0'
    assert env['UVICORN_HOST'] == '127.0.0.1'
    with pytest.raises(FileExistsError):
        prepare(data, base, out)


def test_modified_input_rejected_before_creating_run(tmp_path):
    data, base = fixture(tmp_path)
    (data / 'train.jsonl').write_text('{}')
    with pytest.raises(ValueError, match='digest mismatch'):
        prepare(data, base, tmp_path / 'out')
    assert not (tmp_path / 'out').exists()


def test_missing_shard_rejected(tmp_path):
    data, base = fixture(tmp_path)
    (base / 'model.safetensors').unlink()
    with pytest.raises(ValueError, match='checkpoint shard'):
        prepare(data, base, tmp_path / 'out')


@pytest.mark.parametrize('tampered', [False, True])
def test_exporter_readiness_report_is_verified_and_preserved(tmp_path, tampered):
    data, base = fixture(tmp_path)
    report = data / 'readiness.json'
    report.write_text(json.dumps({'status': 'ready', 'promotion_allowed': False, 'independent_groups': 3, 'origin_item_ids': ['a', 'b', 'c'], 'eligible_rows': 3, 'minimum_independent_groups': 3}))
    manifest = json.loads((data / 'manifest.json').read_text())
    manifest['files']['readiness.json'] = hashlib.sha256(report.read_bytes()).hexdigest()
    (data / 'manifest.json').write_text(json.dumps(manifest))
    if tampered:
        report.write_text('{}')
        with pytest.raises(ValueError, match='digest mismatch: readiness.json'):
            prepare(data, base, tmp_path / 'out')
        assert not (tmp_path / 'out').exists()
    else:
        result = prepare(data, base, tmp_path / 'out')
        assert result['submitted'] is False
        assert (tmp_path / 'out' / 'readiness.json').read_bytes() == report.read_bytes()


def test_arbitrary_extra_manifest_paths_remain_forbidden(tmp_path):
    data, base = fixture(tmp_path)
    manifest = json.loads((data / 'manifest.json').read_text())
    manifest['files']['../outside.json'] = 'a' * 64
    (data / 'manifest.json').write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='Unexpected dataset file set'):
        prepare(data, base, tmp_path / 'out')


@pytest.mark.parametrize('status', ['insufficient_independent_work_orders', 'ready'])
def test_readiness_cannot_override_actual_group_count(tmp_path, status):
    data, base = fixture(tmp_path)
    (data / 'train-provenance.json').write_text(json.dumps([
        {'origin_item_id': 'a'}, {'origin_item_id': 'a'}]))
    (data / 'readiness.json').write_text(json.dumps({
        'status': status, 'promotion_allowed': False, 'independent_groups': 3,
        'origin_item_ids': ['a', 'b', 'c'], 'eligible_rows': 3, 'minimum_independent_groups': 3}))
    manifest = json.loads((data / 'manifest.json').read_text())
    manifest['files'] = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                         for p in data.iterdir() if p.name != 'manifest.json'}
    (data / 'manifest.json').write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='three independent'):
        prepare(data, base, tmp_path / 'out')
    assert not (tmp_path / 'out').exists()


def test_explicit_blocked_readiness_is_not_ignored(tmp_path):
    data, base = fixture(tmp_path)
    report = data / 'readiness.json'
    report.write_text(json.dumps({'status': 'insufficient_independent_work_orders'}))
    manifest = json.loads((data / 'manifest.json').read_text())
    manifest['files'][report.name] = hashlib.sha256(report.read_bytes()).hexdigest()
    (data / 'manifest.json').write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='readiness'):
        prepare(data, base, tmp_path / 'out')
    assert not (tmp_path / 'out').exists()

@pytest.mark.parametrize('length', [512, 2048, 24576, 32768])
def test_request_preserves_dataset_sequence_budget(tmp_path, length):
    data, base = fixture(tmp_path)
    manifest = json.loads((data / 'manifest.json').read_text())
    manifest['max_tokens'] = length
    (data / 'manifest.json').write_text(json.dumps(manifest))
    out = tmp_path / 'out'
    prepare(data, base, out)
    request = json.loads((out / 'request.json').read_text())
    assert request['hyperparameters']['max_sequence_length'] == length


@pytest.mark.parametrize('length', [True, None, '2048', 1, 32769, 2048.5])
def test_invalid_sequence_budget_rejected_before_output(tmp_path, length):
    data, base = fixture(tmp_path)
    manifest = json.loads((data / 'manifest.json').read_text())
    manifest['max_tokens'] = length
    (data / 'manifest.json').write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='sequence length'):
        prepare(data, base, tmp_path / 'out')
    assert not (tmp_path / 'out').exists()


def test_prepared_memory_settings_match_successful_capacity_probe(tmp_path):
    from pathlib import Path
    evidence = json.loads((Path(__file__).parents[1] / 'reports' / 'laguna-24576-capacity-pass-20260921.json').read_text())
    data, base = fixture(tmp_path)
    out = tmp_path / 'out'
    prepare(data, base, out)
    request = json.loads((out / 'request.json').read_text())
    env = json.loads((out / 'trainer-environment.json').read_text())
    assert request['hyperparameters']['rank'] == evidence['basis']['rank']
    assert request['hyperparameters']['alpha'] == evidence['basis']['alpha']
    for key in ('NV_LAGUNA_TRAIN_CHECKPOINT', 'NV_TRAIN_DX_QUANT_TWIN', 'NV_TRAIN_MOE_GROUPED'):
        assert env[key] == evidence['environment'][key]
    assert evidence['exit_code'] == 0 and evidence['basis']['all_gradients_present_and_finite'] is True
