import hashlib
import json
from types import SimpleNamespace
import pytest
from bin.compile_signal_dataset import public_reference_rows, split_by_origin


class Tokenizer:
    def encode(self, text, **kwargs):
        return SimpleNamespace(ids=list(text))


def test_reference_integrity_and_independent_split(tmp_path):
    provenance = {'origin_item_id': 'public:decentraland/example:issue:1',
                  'agent_trajectory': False, 'signal': 'historical_reference_native_regression'}
    (tmp_path/'provenance.json').write_text(json.dumps(provenance))
    (tmp_path/'examples.jsonl').write_text(json.dumps({'prompt': 'bug', 'completion': 'fix'})+'\n')
    manifest = {'schema': 'verified-public-reference-sft-v1', 'training_eligible': True,
                'promotion_allowed': False, 'rows': 1,
                'files': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()}}
    (tmp_path/'manifest.json').write_text(json.dumps(manifest))
    rows = public_reference_rows(tmp_path, Tokenizer(), 10)
    assert rows[0]['agent_trajectory'] is False
    train, held = split_by_origin(rows + [{'origin_item_id': 'a'}, {'origin_item_id': 'b'}],
                                 {'train': {'a'}, 'validation': {'b'}})
    assert held == [{'origin_item_id': 'b'}]
    assert rows[0] in train
    with pytest.raises(ValueError, match='token budget'):
        public_reference_rows(tmp_path, Tokenizer(), 4)
    (tmp_path/'examples.jsonl').write_text('{}\n')
    with pytest.raises(ValueError, match='digest mismatch'):
        public_reference_rows(tmp_path, Tokenizer(), 10)


def test_ci_scope_rejects_changes_outside_executed_fragment():
    from bin.export_ci_reference import audit_scope
    before = 'header\n          echo old\nfooter\n'
    after = 'header\n          echo new\nfooter\n'
    assert audit_scope(before, after, 'echo old\n', 'echo new\n') == (
        '          echo old\n', '          echo new\n')
    with pytest.raises(ValueError, match='beyond'):
        audit_scope(before, after.replace('footer', 'other'), 'echo old\n', 'echo new\n')


def test_offline_reference_requires_intact_verification(tmp_path):
    provenance = {'origin_item_id': 'public:decentraland/example:pr:1',
                  'agent_trajectory': False, 'signal': 'historical_reference_offline_regression'}
    (tmp_path/'provenance.json').write_text(json.dumps(provenance))
    (tmp_path/'examples.jsonl').write_text(json.dumps({'prompt': 'bug', 'completion': 'fix'})+'\n')
    (tmp_path/'verification.json').write_text('original recorded checks')
    manifest = {'schema': 'verified-public-reference-sft-v1', 'training_eligible': True,
                'promotion_allowed': False, 'rows': 1,
                'files': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()}}
    (tmp_path/'manifest.json').write_text(json.dumps(manifest))
    assert public_reference_rows(tmp_path, Tokenizer(), 10)[0]['agent_trajectory'] is False
    (tmp_path/'verification.json').write_text('altered checks')
    with pytest.raises(ValueError, match='verification digest'):
        public_reference_rows(tmp_path, Tokenizer(), 10)
