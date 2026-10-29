"""Prepare a portable, quarantined Laguna pilot; never contact a serving API."""
import argparse
import hashlib
import json
from pathlib import Path

REQUIRED = {'train.jsonl', 'validation.jsonl', 'train-provenance.json', 'validation-provenance.json'}


def prepare(dataset, base, output):
    manifest = json.loads((dataset / 'manifest.json').read_text())
    sequence_length = manifest.get('max_tokens', 512)
    if type(sequence_length) is not int or not 2 <= sequence_length <= 32768:
        raise ValueError('Invalid dataset sequence length')
    if manifest.get('promotion_allowed') is not False:
        raise ValueError('Pilot must explicitly prohibit promotion')
    if set(manifest['files']) not in (REQUIRED, REQUIRED | {'readiness.json'}):
        raise ValueError('Unexpected dataset file set')
    contents = {}
    for name, digest in manifest['files'].items():
        contents[name] = (dataset / name).read_bytes()
        if hashlib.sha256(contents[name]).hexdigest() != digest:
            raise ValueError('Dataset digest mismatch: ' + name)
    groups = []
    for split in ('train', 'validation'):
        rows = [json.loads(line) for line in contents[split + '.jsonl'].splitlines() if line.strip()]
        provenance = json.loads(contents[split + '-provenance.json'])
        if not rows or len(rows) != len(provenance) or len(rows) != manifest[split + '_rows']:
            raise ValueError('Dataset row count mismatch')
        groups.append({row['origin_item_id'] for row in provenance})
    if groups[0] & groups[1]:
        raise ValueError('Original work order leaked into validation')
    independent_groups = groups[0] | groups[1]
    if len(independent_groups) < 3:
        raise ValueError('Need at least three independent original work orders')
    if 'readiness.json' in contents:
        readiness = json.loads(contents['readiness.json'])
        if (readiness.get('status') != 'ready'
                or readiness.get('promotion_allowed') is not False
                or readiness.get('independent_groups') != len(independent_groups)
                or readiness.get('origin_item_ids') != sorted(independent_groups)
                or readiness.get('eligible_rows') != manifest['train_rows'] + manifest['validation_rows']
                or readiness.get('minimum_independent_groups') != 3):
            raise ValueError('Dataset readiness does not match the actual training splits')
    base = base.resolve(strict=True)
    original = Path(manifest['base'])
    for name in ('config.json', 'tokenizer.json', 'model.safetensors.index.json'):
        if not (base / name).is_file():
            raise ValueError('Missing checkpoint file: ' + name)
        if not (original / name).is_file():
            raise ValueError('Original checkpoint metadata required to verify relocated base')
        if (base / name).read_bytes() != (original / name).read_bytes():
            raise ValueError('Relocated checkpoint metadata mismatch: ' + name)
    index = json.loads((base / 'model.safetensors.index.json').read_text())
    for shard in set(index['weight_map'].values()):
        if Path(shard).name != shard or not (base / shard).is_file():
            raise ValueError('Missing or unsafe checkpoint shard')
    output = output.absolute()
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name, raw in contents.items():
        (output / name).write_bytes(raw)
    request = {'model': str(base), 'training_file': str(output / 'train.jsonl'),
        'validation_file': str(output / 'validation.jsonl'), 'output_dir': str(output / 'adapter'),
        'suffix': 'hermes-compile-pilot',
        'hyperparameters': {'max_sequence_length': sequence_length, 'rank': 4, 'alpha': 4.0, 'steps': 12,
                           'learning_rate': 0.0001, 'target': ['q', 'k', 'v', 'o', 'g'], 'seed': 7}}
    (output / 'request.json').write_text(json.dumps(request, indent=2) + '\n')
    (output / 'source-manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    environment = {'NV_TRAIN_DEVICE': 'cuda', 'NV_TRAIN_MOE_GROUPED': '0',
        'NV_LAGUNA_TRAIN_CHECKPOINT': '1', 'NV_TRAIN_DX_QUANT_TWIN': '0',
        'NV_ALLOW_RUNTIME_LORA_UPDATING': '0', 'UVICORN_HOST': '127.0.0.1',
        'UVICORN_PORT': '18449', 'NV_DETERMINISTIC': '1',
        'SPEACHES_PLUS_MODELS': str(output / 'no-speech-models')}
    (output / 'trainer-environment.json').write_text(json.dumps(environment, indent=2) + '\n')
    return {'output': str(output), 'submitted': False, 'promotion_allowed': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset', 'base', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(prepare(args.dataset, args.base, args.output)))


if __name__ == '__main__':
    main()
