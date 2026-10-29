import importlib.util
from pathlib import Path

import pytest
from jinja2.sandbox import ImmutableSandboxedEnvironment


spec = importlib.util.spec_from_file_location('format_laguna_sft', Path(__file__).resolve().parents[1] / 'bin/format_laguna_sft.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_completion_boundary_and_turn_end():
    template = ImmutableSandboxedEnvironment().from_string(
        "BOS{% for m in messages %}<{{ m.role }}>{{ '</think>' if m.role == 'assistant' else '' }}"
        "{{ m.content }}</{{ m.role }}>\n{% endfor %}"
        "{% if add_generation_prompt %}<assistant>{{ '<think>' if enable_thinking else '</think>' }}{% endif %}")
    row = module.render_pair(template, 'fix <x>', 'return;')
    assert row == {'prompt': 'BOS<user>fix <x></user>\n<assistant></think>',
                   'completion': 'return;</assistant>\n'}


def test_non_prefix_template_rejected():
    template = ImmutableSandboxedEnvironment().from_string('{{ messages|length }}')
    with pytest.raises(ValueError, match='completion boundary'):
        module.render_pair(template, 'fix', 'answer')


def pilot_source(tmp_path, *, readiness=True):
    import json
    import hashlib
    from tokenizers import Tokenizer, models, pre_tokenizers
    base = tmp_path / 'base'
    base.mkdir()
    tokenizer = Tokenizer(models.WordLevel({'[UNK]': 0}, unk_token='[UNK]'))
    tokenizer.pre_tokenizer = pre_tokenizers.Whitespace()
    tokenizer.save(str(base / 'tokenizer.json'))
    (base / 'chat_template.jinja').write_text(
        '{% for m in messages %}{{ m.role }}: {{ m.content }}\n{% endfor %}'
        '{% if add_generation_prompt %}assistant: {% endif %}')
    (base / 'config.json').write_text('{}')
    (base / 'model.safetensors.index.json').write_text(json.dumps({'weight_map': {'x': 'model.safetensors'}}))
    (base / 'model.safetensors').write_bytes(b'fixture')
    source = tmp_path / 'source'
    source.mkdir()
    files = {}
    for split, origins in [('train', ['a', 'b', 'a']), ('validation', ['c'])]:
        rows = [{'prompt': 'fix' if i < 2 else 'too long ' * 100, 'completion': 'repaired'}
                for i, origin in enumerate(origins)]
        files[split + '.jsonl'] = ''.join(json.dumps(row) + '\n' for row in rows)
        files[split + '-provenance.json'] = json.dumps([
            {'origin_item_id': origin, 'branch_id': ord(origin)} for origin in origins])
    if readiness:
        files['readiness.json'] = json.dumps({'eligible_rows': 4, 'independent_groups': 3})
    manifest = {'promotion_allowed': False, 'base': str(base), 'train_rows': 3,
                'validation_rows': 1, 'max_tokens': 30, 'excluded': [],
                'files': {name: hashlib.sha256(raw.encode()).hexdigest() for name, raw in files.items()}}
    for name, raw in files.items():
        (source / name).write_text(raw)
    (source / 'manifest.json').write_text(json.dumps(manifest))
    return source, base


@pytest.mark.parametrize('readiness', [False, True])
def test_formatted_pilot_reaches_portable_preparation_without_stale_counts(tmp_path, readiness):
    import json
    from bin.prepare_laguna_training import prepare
    source, base = pilot_source(tmp_path, readiness=readiness)
    formatted = tmp_path / 'formatted'
    result = module.format_dataset(source, formatted)
    assert result['train_rows'] == 2
    assert result['validation_rows'] == 1
    assert len(result['excluded']) == 1
    prepared = tmp_path / 'prepared'
    assert prepare(formatted, base, prepared)['submitted'] is False
    assert (prepared / 'readiness.json').exists() is readiness
    if readiness:
        report = json.loads((prepared / 'readiness.json').read_text())
        assert report['eligible_rows'] == 3
        assert report['independent_groups'] == 3
        assert report['promotion_allowed'] is False
        assert report['excluded'] == result['excluded']


def test_tampered_readiness_is_rejected_before_formatting(tmp_path):
    source, _ = pilot_source(tmp_path)
    (source / 'readiness.json').write_text('{}')
    with pytest.raises(ValueError, match='Source digest mismatch: readiness.json'):
        module.format_dataset(source, tmp_path / 'formatted')
