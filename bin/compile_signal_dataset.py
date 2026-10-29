"""Export a quarantined code-edit pilot from audited, exact-head compile evidence."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import subprocess
from pathlib import Path


def eligible_branch(connection, branch):
    if branch.get('classification') != 'autonomous':
        return False
    current = connection.execute('SELECT head_sha,patch_digest FROM fix_branch WHERE id=?', (branch['id'],)).fetchone()
    if not current or tuple(current) != (branch['head_sha'], branch['patch_digest']):
        return False
    if connection.execute('''SELECT 1 FROM fix_branch_validation WHERE passed=0 AND id IN (
        SELECT MAX(id) FROM fix_branch_validation WHERE fix_branch_id=? AND tested_sha=? GROUP BY green_cmd
        )''', (branch['id'], branch['head_sha'])).fetchone():
        return False
    if connection.execute("SELECT 1 FROM fix_branch_review WHERE fix_branch_id=? AND tested_sha=? AND decision IN ('needs-changes','needs_changes','reject')", (branch['id'], branch['head_sha'])).fetchone():
        return False
    jobs = connection.execute('''SELECT platform,state,environment_digest,log_digest FROM unity_validation_job
        WHERE id IN (SELECT MAX(id) FROM unity_validation_job WHERE fix_branch_id=? AND head_sha=? GROUP BY platform)''',
        (branch['id'], branch['head_sha'])).fetchall()
    return (len(jobs) == 2 and {r[0] for r in jobs} == {'windows', 'macos'}
            and all(r[1] == 'passed' and r[2] and r[3] for r in jobs)
            and len({r[2] for r in jobs}) == 1)


def edit_hunks(patch):
    path, before, after = None, [], []
    active = False
    for line in patch.splitlines(keepends=True) + ['diff --git END\n']:
        if line.startswith(('diff --git ', '@@ ')):
            if active and before != after and path:
                yield path, ''.join(before), ''.join(after)
            before, after, active = [], [], line.startswith('@@ ')
            if line.startswith('diff --git '):
                path = None
        elif line.startswith('+++ b/'):
            path = line[6:].rstrip('\n')
        elif active and line[:1] in (' ', '-', '+'):
            if line[0] != '+':
                before.append(line[1:])
            if line[0] != '-':
                after.append(line[1:])


def contextual_edit(repo, base, path, title, before):
    if not re.fullmatch('[a-f0-9]{40}', base):
        raise ValueError('Pinned pre-fix commit required')
    source = subprocess.check_output(['git', '-c', 'safe.directory='+str(repo),
        '-C', str(repo), 'show', base+':'+path], timeout=120).decode()
    if not before or source.count(before) != 1:
        raise ValueError('Edit excerpt must occur exactly once in pre-fix source')
    prompt = (f'Task: {title}\nFile: {path}\n'
        'Use the pre-fix file to understand existing APIs and lifecycle. '
        'Replace only the excerpt below; return only its revised text.\n\n'
        f'Pre-fix file:\n{source}\n\nExcerpt to replace:\n{before}\nRevised excerpt:\n')
    return prompt, {'context_mode': 'pre_fix_file', 'context_base_sha': base,
                    'context_path': path, 'context_sha256': hashlib.sha256(source.encode()).hexdigest()}


def regression_signal(connection, branch, data_home):
    from bin.unity_regression import baseline_test_tree, compare

    row = connection.execute('''SELECT passed,log_digest,environment_digest,environment_json
        FROM fix_branch_validation WHERE fix_branch_id=? AND tested_sha=?
        AND green_cmd='native-unity-regression-candidate' ORDER BY id DESC LIMIT 1''',
        (branch['id'], branch['head_sha'])).fetchone()
    if not row or row[0] != 1:
        return None
    def artifact(digest):
        if not isinstance(digest, str) or not re.fullmatch('[a-f0-9]{64}', digest):
            raise ValueError('Invalid regression evidence digest')
        raw = (data_home / 'cas' / 'sha256' / digest[:2] / digest).read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError('Regression evidence digest mismatch')
        return raw
    if not isinstance(row[3], str) or hashlib.sha256(row[3].encode()).hexdigest() != row[2]:
        raise ValueError('Regression environment digest mismatch')
    environment = json.loads(row[3])
    evidence = json.loads(artifact(row[1]))
    if (environment.get('kind') != 'unity-regression-pair-v1'
            or evidence.get('mode') != 'native-unity-regression-pair'):
        raise ValueError('Unknown regression evidence format')
    repo, base = connection.execute('SELECT repo_path,base_sha FROM fix_branch WHERE id=?',
                                    (branch['id'],)).fetchone()
    fixture = baseline_test_tree(repo, base, branch['head_sha'],
                                list(environment['fixture']['test_files_sha256']))
    if fixture != environment['fixture'] or fixture != evidence['fixture']:
        raise ValueError('Regression fixture no longer matches source')
    before, after = evidence['before_receipt'], evidence['after_receipt']
    for receipt in (before, after):
        if (receipt.get('check_mode') != 'editmode' or receipt.get('checkout_clean') is not True
                or receipt.get('editor_version') != '6000.5.9f1'
                or receipt.get('base_sha') != base
                or receipt.get('tested_sha') != receipt.get('head_sha')
                or not re.fullmatch('[a-f0-9]{40}', str(receipt.get('tested_sha')))
                or receipt.get('editor_version') != environment.get('editor_version')
                or not environment.get('worker_id') or receipt.get('worker_id') != environment['worker_id']
                or not environment.get('test_filter') or receipt.get('test_filter') != environment['test_filter']):
            raise ValueError('Regression receipt does not match its environment')
    tree = subprocess.check_output(['git', '-c', 'safe.directory='+repo, '-C', repo,
        'rev-parse', before['tested_sha']+'^{tree}'], timeout=120).decode().strip()
    if (tree != fixture['baseline_tree'] or after['tested_sha'] != branch['head_sha']
            or type(before.get('exit_code')) is not int or before['exit_code'] != 2
            or type(after.get('exit_code')) is not int or after['exit_code'] != 0):
        raise ValueError('Regression pair is not bound to the tested source and process results')
    result = compare(artifact(before['test_xml_sha256']), artifact(after['test_xml_sha256']),
                     environment['expected_assertions'])
    if not result['assertion_transition_verified'] or result != evidence['comparison']:
        raise ValueError('Recorded regression pass does not replay')
    return {'validation_log_sha256': row[1], 'environment_sha256': row[2],
            'signal': 'paired_native_regression', 'independent_work_order_success': None}


def previous_split(dataset):
    raw = (dataset / 'manifest.json').read_bytes()
    manifest = json.loads(raw)
    groups = {}
    for split in ('train', 'validation'):
        name = split + '-provenance.json'
        content = (dataset / name).read_bytes()
        if hashlib.sha256(content).hexdigest() != manifest['files'][name]:
            raise ValueError('Previous split provenance digest mismatch')
        origins = {row['origin_item_id'] for row in json.loads(content)}
        if not origins or any(not isinstance(origin, str) or not origin for origin in origins):
            raise ValueError('Previous split has invalid origins')
        groups[split] = origins
    if groups['train'] & groups['validation']:
        raise ValueError('Previous split leaks work orders into validation')
    return groups, hashlib.sha256(raw).hexdigest()


def split_by_origin(rows, previous=None):
    groups = sorted({r['origin_item_id'] for r in rows}, key=lambda s: hashlib.sha256(s.encode()).hexdigest())
    if len(groups) < 3:
        raise ValueError('Need at least three independent original work orders for a train/holdout pilot')
    held = previous['validation'] if previous else {groups[0]}
    if previous and previous['train'] & held:
        raise ValueError('Previous split leaks work orders into validation')
    if not held <= set(groups):
        raise ValueError('Previously held-out work orders are missing from eligible evidence')
    return ([r for r in rows if r['origin_item_id'] not in held], [r for r in rows if r['origin_item_id'] in held])


def public_reference_rows(directory, tokenizer, max_tokens):
    manifest = json.loads((directory / 'manifest.json').read_text())
    if (manifest.get('schema') != 'verified-public-reference-sft-v1'
            or manifest.get('training_eligible') is not True
            or manifest.get('promotion_allowed') is not False):
        raise ValueError('Not an admitted quarantined public reference')
    contents = {}
    for name in ('examples.jsonl', 'provenance.json'):
        contents[name] = (directory / name).read_bytes()
        if hashlib.sha256(contents[name]).hexdigest() != manifest['files'][name]:
            raise ValueError('Public reference digest mismatch')
    provenance = json.loads(contents['provenance.json'])
    if (provenance.get('agent_trajectory') is not False
            or provenance.get('signal') not in ('historical_reference_native_regression', 'historical_reference_offline_regression')
            or not provenance['origin_item_id'].startswith('public:decentraland/')):
        raise ValueError('Invalid public reference provenance')
    if provenance['signal'] == 'historical_reference_offline_regression':
        verification = (directory / 'verification.json').read_bytes()
        if hashlib.sha256(verification).hexdigest() != manifest['files'].get('verification.json'):
            raise ValueError('Offline verification digest mismatch')
    examples = [json.loads(line) for line in contents['examples.jsonl'].splitlines()]
    if len(examples) != manifest['rows']:
        raise ValueError('Public reference row count mismatch')
    rows = []
    for index, example in enumerate(examples):
        counts = {key+'_tokens': len(tokenizer.encode(example[key], add_special_tokens=False).ids)
                  for key in ('prompt', 'completion')}
        if not counts['completion_tokens'] or sum(counts.values()) > max_tokens:
            raise ValueError('Public reference example exceeds intact token budget')
        rows.append({**provenance, **example, **counts, 'branch_id': None, 'hunk': index,
                     'verified_bug_fix': False})
    return rows


def dataset_readiness(rows, excluded):
    groups = sorted({row['origin_item_id'] for row in rows})
    return {'status': 'ready' if len(groups) >= 3 else 'insufficient_independent_work_orders',
            'eligible_rows': len(rows), 'independent_groups': len(groups),
            'minimum_independent_groups': 3, 'origin_item_ids': groups,
            'eligible_branches': sorted({row['branch_id'] for row in rows if row['branch_id'] is not None}),
            'excluded': excluded, 'promotion_allowed': False,
            'independent_work_order_success': None}


def export(args):
    from tokenizers import Tokenizer

    prior, prior_digest = previous_split(args.previous_dataset) if args.previous_dataset else (None, None)
    audit = json.loads(args.audit.read_text())
    tokenizer = Tokenizer.from_file(str(args.base / 'tokenizer.json'))
    output = args.out
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    rows, excluded = [], []
    with sqlite3.connect(f'file:{args.database}?mode=ro', uri=True) as connection:
        for branch in audit['branches']:
            if not eligible_branch(connection, branch):
                excluded.append({'branch_id': branch['id'], 'reason': 'not autonomous with current unrejected paired compile evidence'})
                continue
            regression = regression_signal(connection, branch, args.data_home) if args.require_regression else None
            if args.require_regression and regression is None:
                excluded.append({'branch_id': branch['id'], 'reason': 'no current native regression pass'})
                continue
            digest = branch['patch_digest']
            if not re.fullmatch('[a-f0-9]{64}', digest):
                raise ValueError('Invalid patch digest')
            patch = (args.data_home / 'branch-diffs' / (digest + '.patch')).read_bytes()
            if hashlib.sha256(patch).hexdigest() != digest:
                raise ValueError('Stored patch digest mismatch')
            repo, base = connection.execute('SELECT repo_path,base_sha FROM fix_branch WHERE id=?', (branch['id'],)).fetchone()
            actual = subprocess.check_output(['git', '-c', 'core.hooksPath=/dev/null', '-c', 'safe.directory=' + repo, '-C', repo,
                'diff', '--no-ext-diff', '--no-textconv', base + '..' + branch['head_sha']])
            if actual != patch:
                raise ValueError('Stored patch differs from actual Git changeset')
            titles = {r[0] for r in connection.execute('SELECT title FROM campaign_automation_selection_snapshot WHERE item_id=?', (branch['item_id'],))}
            if len(titles) != 1:
                raise ValueError('Need one immutable original work-order title')
            title = titles.pop()
            for index, (path, before, after) in enumerate(edit_hunks(patch.decode())):
                prompt = f'Task: {title}\nFile: {path}\nRevise this C# excerpt. Return only the revised excerpt.\n\n{before}\nRevised excerpt:\n'
                context = {}
                if getattr(args, 'full_file_context', False):
                    prompt, context = contextual_edit(repo, base, path, title, before)
                completion = after
                if getattr(args, 'structured_edits', False):
                    from bin.structured_repair import example
                    source = subprocess.check_output(['git', '-c', 'safe.directory='+repo,
                        '-C', repo, 'show', base+':'+path], timeout=120).decode()
                    prompt, completion = example(title, path, source, before, after)
                    context.update(context_mode='structured_edit', context_base_sha=base,
                        context_path=path, context_sha256=hashlib.sha256(source.encode()).hexdigest())
                prompt_tokens = len(tokenizer.encode(prompt, add_special_tokens=False).ids)
                completion_tokens = len(tokenizer.encode(completion, add_special_tokens=False).ids)
                if not completion_tokens or prompt_tokens + completion_tokens > args.max_tokens:
                    excluded.append({'branch_id': branch['id'], 'hunk': index, 'reason': 'complete example exceeds token budget or is empty'})
                    continue
                rows.append({'prompt': prompt, 'completion': completion, 'origin_item_id': branch['item_id'],
                    'branch_id': branch['id'], 'head_sha': branch['head_sha'], 'patch_digest': digest, 'hunk': index,
                    'signal': 'paired_native_regression' if regression else 'paired_native_compile_only',
                    'regression_evidence': regression, 'verified_bug_fix': False, **context,
                    'prompt_tokens': prompt_tokens, 'completion_tokens': completion_tokens})
    for directory in getattr(args, 'public_reference', []):
        rows.extend(public_reference_rows(directory, tokenizer, args.max_tokens))
    (output / "readiness.json").write_text(json.dumps(dataset_readiness(rows, excluded), indent=2) + "\n")
    train, held = split_by_origin(rows, prior)
    for name, examples in [('train', train), ('validation', held)]:
        (output / (name + '.jsonl')).write_text(''.join(json.dumps({k: r[k] for k in ('prompt', 'completion')}) + '\n' for r in examples))
        (output / (name + '-provenance.json')).write_text(json.dumps([{k:v for k,v in r.items() if k not in ('prompt','completion')} for r in examples], indent=2) + '\n')
    manifest = {'previous_split_manifest_sha256': prior_digest, 'base': str(args.base), 'quantization': 'NVFP4 frozen base, trainable LoRA adapters',
        'signal': 'paired_native_regression' if args.require_regression else 'paired_native_compile_only',
        'source_kinds': sorted({row['signal'] for row in rows}),
        'source_audit_sha256': hashlib.sha256(args.audit.read_bytes()).hexdigest(),
        'train_rows': len(train), 'validation_rows': len(held), 'independent_groups': len({r['origin_item_id'] for r in rows}),
        'max_tokens': args.max_tokens, 'excluded': excluded, 'promotion_allowed': False,
        'limitations': ['Native regression evidence does not establish complete work-order acceptance or review approval.'
            if args.require_regression else 'Compilation is a weak positive signal, not behavioral verification.',
            'Code-edit examples are deterministic derivatives of patches, not reconstructed agent trajectories.',
            'One held-out work order cannot establish generalization or meet the nine-window promotion gate.'],
        'files': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in output.iterdir()}}
    (output / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    print(json.dumps(manifest))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('audit', 'database', 'data-home', 'base', 'out'):
        parser.add_argument('--' + name, required=True, type=Path)
    parser.add_argument('--structured-edits', action='store_true',
                        help='Use a source-bound JSON edit contract and pinned pre-fix file context')
    parser.add_argument('--full-file-context', action='store_true',
                        help='Include pinned pre-fix file context; never truncate examples')
    parser.add_argument('--public-reference', type=Path, action='append', default=[],
                        help='Audited export_public_reference output, kept distinct from agent trajectories')
    parser.add_argument('--previous-dataset', type=Path,
                        help='Preserve the prior dataset holdout for continual training; missing eligible holdouts fail closed')
    parser.add_argument('--max-tokens', type=int, default=512,
                        help='Intact-example token limit; larger windows require a separately verified GPU capacity run')
    signal = parser.add_mutually_exclusive_group()
    signal.add_argument('--require-regression', dest='require_regression', action='store_true',
                        help='Require source-bound native regression evidence (default)')
    signal.add_argument('--allow-compile-only', dest='require_regression', action='store_false',
                        help='Explicit weak-signal experiment; does not establish a bug fix or permit promotion')
    parser.set_defaults(require_regression=True)
    args = parser.parse_args(argv)
    if not 2 <= args.max_tokens <= 32768:
        parser.error('Token budget must fit the supported Laguna sequence range (2..32768); capacity is not guaranteed')
    return args


def main():
    export(parse_args())


if __name__ == '__main__':
    main()
