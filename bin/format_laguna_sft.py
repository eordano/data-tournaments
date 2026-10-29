"""Render verified code-edit examples with their pinned serving chat template."""
import argparse
import hashlib
import json
import re
from pathlib import Path


def render_pair(template, prompt, completion):
    messages = [{'role': 'user', 'content': prompt}]
    prefix = template.render(messages=messages, tools=None, enable_thinking=False,
                             add_generation_prompt=True)
    full = template.render(messages=messages + [{'role': 'assistant', 'content': completion}],
                           tools=None, enable_thinking=False, add_generation_prompt=False)
    if not full.startswith(prefix) or not full[len(prefix):]:
        raise ValueError('Template does not preserve the completion boundary')
    return {'prompt': prefix, 'completion': full[len(prefix):]}


def format_dataset(source, output):
    from jinja2.sandbox import ImmutableSandboxedEnvironment
    from tokenizers import Tokenizer

    manifest = json.loads((source / 'manifest.json').read_text())
    if manifest.get('promotion_allowed') is not False or manifest.get('chat_template'):
        raise ValueError('Expected an unformatted, quarantined pilot')
    expected = {'train.jsonl', 'validation.jsonl', 'train-provenance.json', 'validation-provenance.json'}
    if set(manifest['files']) not in (expected, expected | {'readiness.json'}):
        raise ValueError('Unexpected dataset files')
    for name, digest in manifest['files'].items():
        if hashlib.sha256((source / name).read_bytes()).hexdigest() != digest:
            raise ValueError('Source digest mismatch: ' + name)
    base = Path(manifest['base'])
    raw_template = (base / 'chat_template.jinja').read_bytes()
    template = ImmutableSandboxedEnvironment().from_string(re.sub(
        r'{%-?\s*(?:generation|endgeneration)\s*-?%}', '', raw_template.decode()))
    tokenizer = Tokenizer.from_file(str(base / 'tokenizer.json'))
    files, excluded, groups, formatted_evidence = {}, [], [], []
    for split in ('train', 'validation'):
        rows = [json.loads(line) for line in (source / (split + '.jsonl')).read_text().splitlines()]
        provenance = json.loads((source / (split + '-provenance.json')).read_text())
        if len(rows) != len(provenance) or len(rows) != manifest[split + '_rows']:
            raise ValueError('Source row count mismatch')
        kept, evidence = [], []
        for row, origin in zip(rows, provenance):
            formatted = render_pair(template, row['prompt'], row['completion'])
            counts = {k + '_tokens': len(tokenizer.encode(v, add_special_tokens=False).ids)
                      for k, v in formatted.items()}
            if sum(counts.values()) > manifest['max_tokens']:
                excluded.append(dict(origin, reason='Chat-formatted example exceeds native sequence budget'))
                continue
            kept.append(formatted)
            evidence.append(dict(origin, **counts))
        if not kept:
            raise ValueError('Chat formatting leaves an empty ' + split + ' split')
        groups.append({row['origin_item_id'] for row in evidence})
        formatted_evidence.extend(evidence)
        files[split + '.jsonl'] = ''.join(json.dumps(row) + '\n' for row in kept)
        files[split + '-provenance.json'] = json.dumps(evidence, indent=2) + '\n'
        manifest[split + '_rows'] = len(kept)
    if groups[0] & groups[1] or len(groups[0] | groups[1]) < 3:
        raise ValueError('Need disjoint splits and three original work orders')
    manifest.update(chat_template={'sha256': hashlib.sha256(raw_template).hexdigest(),
                    'kwargs': {'enable_thinking': False}, 'completion_includes_turn_end': True},
                    source_manifest_sha256=hashlib.sha256((source / 'manifest.json').read_bytes()).hexdigest(),
                    independent_groups=len(groups[0] | groups[1]))
    manifest['excluded'].extend(excluded)
    if 'readiness.json' in manifest['files']:
        from bin.compile_signal_dataset import dataset_readiness
        files['readiness.json'] = json.dumps(
            dataset_readiness(formatted_evidence, manifest['excluded']), indent=2) + '\n'
    manifest['files'] = {name: hashlib.sha256(value.encode()).hexdigest() for name, value in files.items()}
    output.mkdir(parents=True, mode=0o700, exist_ok=False)
    for name, value in files.items():
        (output / name).write_text(value)
    (output / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    return manifest


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(format_dataset(args.source, args.output)))
