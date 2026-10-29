"""Export a verified historical repair as code-edit SFT, never as an agent trajectory."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess

from bin.compile_signal_dataset import edit_hunks, contextual_edit
from bin.pr_replay_fixture import reference_controls
from bin.unity_regression import compare


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def export(spec, evidence, repo, output, full_file_context=False, structured_edits=False):
    def git(*args):
        return subprocess.check_output(['git', '-c', 'safe.directory='+str(repo),
            '-C', str(repo), *args], timeout=120)

    audit_raw = (evidence / 'fixture-audit.json').read_bytes()
    audit = json.loads(audit_raw)
    fixture = reference_controls(repo, spec['base_sha'], spec['reference_sha'],
        list(audit['test_files_sha256']), audit['local_package_locations'])
    if fixture != audit:
        raise ValueError('Historical fixture no longer matches pinned source')
    reports, receipts = {}, {}
    for role, code in [('baseline', 2), ('reference', 0)]:
        reports[role] = (evidence / (role+'.xml')).read_bytes()
        raw = (evidence / (role+'-receipt.json')).read_bytes()
        receipt = json.loads(raw)['result']
        expected = {**spec['environment'], 'exit_code': code, 'check_mode': 'editmode',
            'checkout_clean': True, 'head_sha': spec['heads'][role],
            'tested_sha': spec['heads'][role], 'test_xml_sha256': digest(reports[role])}
        if any(receipt.get(k) != v for k, v in expected.items()):
            raise ValueError('Receipt differs from source or environment')
        tree = git('rev-parse', receipt['tested_sha']+'^{tree}').decode().strip()
        if tree != fixture['trees'][role]:
            raise ValueError('Executed source differs from verified fixture')
        receipts[role] = digest(raw)
    result = compare(reports['baseline'], reports['reference'], spec['expected_assertions'])
    if not result['assertion_transition_verified']:
        raise ValueError('Historical fix has no verified failing-to-passing regression')
    paths = spec['tested_production_paths']
    if not paths or any('Tests' in Path(p).parts for p in paths):
        raise ValueError('Explicit tested production scope required')
    patch = git('diff', '--no-ext-diff', '--no-textconv', spec['base_sha'], spec['reference_sha'], '--', *paths)
    rows = []
    for path, before, after in edit_hunks(patch.decode()):
        rows.append({'prompt': f"Task: {spec['task']}\nFile: {path}\nRevise this excerpt. Return only the revised excerpt.\n\n{before}\nRevised excerpt:\n", 'completion': after})
    if not rows:
        raise ValueError('No tested production edits')
    if full_file_context:
        for row, (path, before, after) in zip(rows, edit_hunks(patch.decode())):
            row['prompt'], _ = contextual_edit(repo, spec['base_sha'], path, spec['task'], before)
    if structured_edits:
        from bin.structured_repair import example
        for row, (path, before, after) in zip(rows, edit_hunks(patch.decode())):
            row['prompt'], row['completion'] = example(spec['task'], path,
                git('show', spec['base_sha']+':'+path).decode(), before, after)
    provenance = {'edit_format': 'source_bound_json' if structured_edits else 'text', 'context_mode': 'pre_fix_file' if (full_file_context or structured_edits) else 'excerpt', 'origin_item_id': spec['origin_item_id'], 'source_url': spec['source_url'],
        'issue_urls': spec['issue_urls'], 'base_sha': spec['base_sha'], 'head_sha': spec['reference_sha'],
        'signal': 'historical_reference_native_regression', 'agent_trajectory': False,
        'independent_work_order_success': None, 'patch_sha256': digest(patch),
        'fixture_audit_sha256': digest(audit_raw), 'receipt_sha256': receipts,
        'comparison': result, 'tested_production_paths': paths}
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    (output/'examples.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in rows))
    (output/'provenance.json').write_text(json.dumps(provenance, indent=2)+'\n')
    manifest = {'schema': 'verified-public-reference-sft-v1', 'rows': len(rows),
        'independent_groups': 1, 'training_eligible': True, 'promotion_allowed': False,
        'limitations': ['Historical reference edits, not generated agent trajectories.',
            'Only listed production paths have regression evidence; full PR acceptance is not established.',
            'Must be grouped with related issues before train/validation splitting.'],
        'files': {p.name: digest(p.read_bytes()) for p in output.iterdir()}}
    (output/'manifest.json').write_text(json.dumps(manifest, indent=2)+'\n')
    return manifest


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('spec', 'evidence', 'repo', 'out'):
        parser.add_argument('--'+name, type=Path, required=True)
    parser.add_argument('--structured-edits', action='store_true')
    parser.add_argument('--full-file-context', action='store_true')
    args = parser.parse_args()
    print(json.dumps(export(json.loads(args.spec.read_text()), args.evidence, args.repo, args.out, args.full_file_context, args.structured_edits)))
