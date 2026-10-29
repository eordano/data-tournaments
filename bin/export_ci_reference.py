"""Reverify pinned CI artifact selection before admitting one historical edit."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from bin.structured_repair import example

BASE = '6549cdd2adcf22d6387b68d393944b6bfcb28501'
HEAD = '8c0afbdf5957bafef54fa8fd5af7b230890fd54a'
SOURCE = '.github/workflows/pr-comment-artifact-url.yml'


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def audit_scope(before, after, old_fragment, new_fragment):
    old = ''.join('          '+line if line.strip() else line
                  for line in old_fragment.splitlines(keepends=True))
    new = ''.join('          '+line if line.strip() else line
                  for line in new_fragment.splitlines(keepends=True))
    if before.count(old) != 1 or before.replace(old, new, 1) != after:
        raise ValueError('Reference changes extend beyond the executed shell fragment')
    return old, new


def export(repo, output):
    def git(*args):
        return subprocess.check_output(['git', '-c', 'safe.directory='+str(repo),
            '-C', str(repo), *args], timeout=60)
    git('merge-base', '--is-ancestor', BASE, HEAD)
    sources = {role: git('show', sha+':'+SOURCE).decode()
               for role, sha in [('baseline', BASE), ('reference', HEAD)]}
    controls = {'base_sha': BASE, 'reference_sha': HEAD, 'path': SOURCE,
        'files': {role: {'source': source, 'sha256': digest(source.encode())}
                  for role, source in sources.items()}}
    verifier = Path(__file__).with_name('verify_ci_artifact_reference.py')
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root/'controls.json').write_text(json.dumps(controls))
        subprocess.run([sys.executable, str(verifier), '--controls', str(root/'controls.json'),
                        '--out', str(root/'checks')], check=True, timeout=60,
                       stdout=subprocess.DEVNULL)
        report = json.loads((root/'checks/report.json').read_text())
        rows = report['cases']
        expected = {'normal': True, 'repository_page_omits_fast_platform': False,
                    'reruns_and_expired': False, 'mac_only': True}
        if len(rows) != 8 or any(row['exit_code'] != 0 or row['passed'] is not
                (True if row['role'] == 'reference' else expected[row['case']]) for row in rows):
            raise ValueError('Historical failing-to-passing controls did not reproduce')
        old, new = audit_scope(sources['baseline'], sources['reference'],
            (root/'checks/baseline.sh').read_text(), (root/'checks/reference.sh').read_text())
        report.pop('artifact_directory', None)
    task = ('Keep build artifact links available when a fast platform finishes before a slow one. '
            'Resolve artifacts for the requested run, ignore expired artifacts, and select the newest '
            'artifact per platform across repeated attempts. Preserve absent-platform behavior.')
    prompt, completion = example(task, SOURCE, sources['baseline'], old, new)
    provenance = {'origin_item_id': 'public:decentraland/unity-explorer:pr:9957',
        'source_url': 'https://github.com/decentraland/unity-explorer/pull/9957', 'issue_urls': [],
        'base_sha': BASE, 'head_sha': HEAD, 'signal': 'historical_reference_offline_regression',
        'agent_trajectory': False, 'independent_work_order_success': None,
        'edit_format': 'source_bound_json', 'context_mode': 'pre_fix_file',
        'tested_production_paths': [SOURCE], 'executed_fragment_sha256': {
            row['role']: row['fragment_sha256'] for row in rows},
        'verifier_sha256': digest(verifier.read_bytes()),
        'source_sha256': {role: digest(text.encode()) for role, text in sources.items()}}
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    (output/'examples.jsonl').write_text(json.dumps({'prompt': prompt, 'completion': completion})+'\n')
    (output/'provenance.json').write_text(json.dumps(provenance, indent=2)+'\n')
    (output/'verification.json').write_text(json.dumps(report, indent=2)+'\n')
    manifest = {'schema': 'verified-public-reference-sft-v1', 'rows': 1,
        'independent_groups': 1, 'training_eligible': True, 'promotion_allowed': False,
        'limitations': ['Historical reference edit, not an autonomous agent trajectory.',
                       'Offline artifact selection only; not live GitHub workflow validation.'],
        'files': {p.name: digest(p.read_bytes()) for p in output.iterdir()}}
    (output/'manifest.json').write_text(json.dumps(manifest, indent=2)+'\n')
    return manifest


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(export(args.repo, args.out)))
