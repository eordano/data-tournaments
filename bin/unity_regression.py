"""Compare native NUnit evidence without equating compilation with defect repair."""
from __future__ import annotations

import hashlib
import json
import xml.etree.ElementTree as ET
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile


def baseline_test_tree(repo, base, candidate, test_paths):
    if not all(re.fullmatch('[a-f0-9]{40}', sha) for sha in (base, candidate)):
        raise ValueError('Exact base and candidate commit IDs required')
    if not test_paths or len(set(test_paths)) != len(test_paths):
        raise ValueError('Unique regression test paths required')
    for path in test_paths:
        parts = PurePosixPath(path).parts
        if (not parts or PurePosixPath(path).is_absolute() or '..' in parts or
                not path.endswith(('.cs', '.cs.meta', '.asmref', '.asmref.meta', '.asmdef', '.asmdef.meta'))
                or 'Tests' not in parts or '\\' in path):
            raise ValueError('Only C# tests and their Unity assembly/metadata files inside Tests are allowed')
    def git(*args, data=None, env=None):
        return subprocess.check_output(['git', '-c', 'core.hooksPath=/dev/null', '-c', 'safe.directory='+str(repo), '-C', str(repo), *args],
                                       input=data, env=env, timeout=120)
    git('merge-base', '--is-ancestor', base, candidate)
    with tempfile.TemporaryDirectory() as directory:
        objects = git('rev-parse', '--path-format=absolute', '--git-path', 'objects').decode().strip()
        scratch_objects = Path(directory) / 'objects'
        scratch_objects.mkdir()
        env = {**os.environ, 'GIT_INDEX_FILE': directory + '/index',
               'GIT_OBJECT_DIRECTORY': str(scratch_objects),
               'GIT_ALTERNATE_OBJECT_DIRECTORIES': objects}
        git('read-tree', base, env=env)
        code_paths = [path for path in test_paths if path.endswith('.cs')]
        if not code_paths or not git('diff', '--no-ext-diff', '--no-textconv', base, candidate, '--', *code_paths):
            raise ValueError('Candidate contains no changed regression test code')
        patch = git('diff', '--binary', '--no-ext-diff', '--no-textconv', base, candidate, '--', *test_paths)
        if not patch:
            raise ValueError('Candidate contains no changed regression test code')
        git('apply', '--cached', '-', data=patch, env=env)
        tree = git('write-tree', env=env).decode().strip()
        changed = set(git('diff', '--name-only', '-z', base, tree, env=env).decode().strip('\0').split('\0'))
        if not changed.issubset(test_paths):
            raise ValueError('Baseline fixture changed non-test paths')
        digests = {}
        for path in test_paths:
            raw = git('show', candidate + ':' + path)
            if raw != git('show', tree + ':' + path, env=env):
                raise ValueError('Baseline and candidate regression tests differ')
            digests[path] = hashlib.sha256(raw).hexdigest()
    return {'base_sha': base, 'candidate_sha': candidate, 'baseline_tree': tree,
            'test_files_sha256': digests, 'test_patch_sha256': hashlib.sha256(patch).hexdigest()}


def verify_native_pair(branch, before_receipt, before_xml, after_receipt, after_xml,
                       test_paths, expected_assertions):
    for receipt, raw in ((before_receipt, before_xml), (after_receipt, after_xml)):
        if (receipt.get('check_mode') != 'editmode' or receipt.get('checkout_clean') is not True
                or receipt.get('editor_version') != '6000.5.9f1'
                or receipt.get('base_sha') != branch['base_sha']
                or receipt.get('tested_sha') != receipt.get('head_sha')
                or not re.fullmatch('[a-f0-9]{40}', str(receipt.get('tested_sha')))
                or receipt.get('test_xml_sha256') != hashlib.sha256(raw).hexdigest()):
            raise ValueError('Native receipt is not bound to the source and XML')
    if (before_receipt.get('worker_id') != after_receipt.get('worker_id')
            or not before_receipt.get('worker_id')
            or before_receipt.get('test_filter') != after_receipt.get('test_filter')
            or not before_receipt.get('test_filter')
            or after_receipt['tested_sha'] != branch['head_sha']):
        raise ValueError('Pair must test the current candidate on the same worker and filter')
    fixture = baseline_test_tree(branch['repo_path'], branch['base_sha'], branch['head_sha'], test_paths)
    actual_tree = subprocess.check_output(['git', '-c', 'safe.directory='+branch['repo_path'],
        '-C', branch['repo_path'], 'rev-parse', before_receipt['tested_sha']+'^{tree}'],
        timeout=120).decode().strip()
    if actual_tree != fixture['baseline_tree']:
        raise ValueError('Baseline must contain only the identical candidate regression tests')
    result = compare(before_xml, after_xml, expected_assertions)
    if (type(before_receipt.get('exit_code')) is not int or type(after_receipt.get('exit_code')) is not int
            or before_receipt['exit_code'] not in (0, 2) or after_receipt['exit_code'] not in (0, 2)):
        raise ValueError('Native process did not finish with a test-result exit code')
    for receipt, raw in ((before_receipt, before_xml), (after_receipt, after_xml)):
        xml_result = ET.fromstring(raw).get('result')
        if ((receipt['exit_code'] == 0 and xml_result != 'Passed')
                or (receipt['exit_code'] == 2 and xml_result not in ('Failed', 'Failed(Child)'))):
            raise ValueError('Native process exit code disagrees with test XML')
    environment = {'kind': 'unity-regression-pair-v1', 'worker_id': after_receipt['worker_id'],
                   'editor_version': after_receipt['editor_version'], 'test_filter': after_receipt['test_filter'],
                   'fixture': fixture, 'expected_assertions': expected_assertions}
    encoded = json.dumps(environment, sort_keys=True, separators=(',', ':'))
    evidence = {'mode': 'native-unity-regression-pair', 'fixture': fixture,
                'before_receipt': before_receipt, 'after_receipt': after_receipt, 'comparison': result}
    evidence['regression_diagnostics'] = {
        phase: {name: {key: value[:4096] if isinstance(value, str) else value for key, value in cases[name].items()}
                for name in expected_assertions if name in cases}
        for phase, cases in (('baseline', read_cases(before_xml)), ('candidate', read_cases(after_xml)))
    }
    return evidence, encoded


def record_native_pair(branch_id, before_receipt, before_xml, after_receipt, after_xml,
                       test_paths, expected_assertions):
    from bin import catalog, fix_branches
    branch = fix_branches.get_branch(branch_id)
    evidence, encoded = verify_native_pair(branch, before_receipt, before_xml,
                                          after_receipt, after_xml, test_paths, expected_assertions)
    result = evidence['comparison']
    for raw in (before_xml, after_xml):
        catalog.cas_write(hashlib.sha256(raw).hexdigest(), raw)
    log = json.dumps(evidence, indent=2)
    digest = hashlib.sha256(log.encode()).hexdigest()
    catalog.cas_write(digest, log)
    validation_id = fix_branches.record_validation(branch_id, branch['head_sha'],
        passed=result['assertion_transition_verified'],
        red_cmd='native-unity-regression-baseline', red_intended=len(expected_assertions),
        red_observed=len(result['baseline_assertions_observed']),
        green_cmd='native-unity-regression-candidate', green_total=result['after_cases'],
        green_passed=sum(c['result']=='Passed' for c in read_cases(after_xml).values()),
        log_digest=digest, environment_digest=hashlib.sha256(encoded.encode()).hexdigest(),
        environment_json=encoded)
    return dict(evidence, validation_id=validation_id, log_digest=digest)


def read_cases(raw: bytes):
    if len(raw) > 16 * 1024 * 1024 or b'<!DOCTYPE' in raw.upper() or b'<!ENTITY' in raw.upper():
        raise ValueError('Unsafe or oversized NUnit report')
    root = ET.fromstring(raw)
    if root.tag != 'test-run':
        raise ValueError('Expected an NUnit test-run')
    cases = {}
    for case in root.iter('test-case'):
        name = case.get('fullname')
        if not name or name in cases:
            raise ValueError('Missing or duplicate full test identity')
        cases[name] = {
            'result': case.get('result'),
            'label': case.get('label', ''),
            'failure': case.findtext('failure/message', default=''),
        }
    if not cases:
        raise ValueError('No executed test cases; a zero-test run is not a pass')
    return cases


def compare(before: bytes, after: bytes, expected_assertions: dict[str, str]):
    if not expected_assertions or any(not name or not text.strip() for name, text in expected_assertions.items()):
        raise ValueError('Named regression cases and expected baseline assertion text required')
    old, new = read_cases(before), read_cases(after)
    findings = []
    baseline_assertions = []
    if ET.fromstring(before).get('result') not in ('Failed', 'Failed(Child)'):
        findings.append('Baseline run did not finish with a failed result')
    if ET.fromstring(after).get('result') != 'Passed':
        findings.append('Candidate run did not finish with a passed result')
    for name, assertion in expected_assertions.items():
        initial, final = old.get(name), new.get(name)
        if initial is None or final is None:
            findings.append(name + ': absent from one of the runs')
            continue
        if (initial['result'] != 'Failed' or initial['label'] not in ('', 'Failure')
                or re.match(r'Timeout value of [0-9]+ ms was exceeded\.', initial['failure'])):
            findings.append(name + ': baseline did not record an assertion failure')
        elif assertion not in initial['failure']:
            findings.append(name + ': baseline failed for a different reason')
        else:
            baseline_assertions.append(name)
        if final['result'] != 'Passed':
            findings.append(name + ': candidate did not pass')
    for name, initial in old.items():
        if name not in expected_assertions and initial['result'] != 'Passed':
            findings.append(name + ': baseline contains an unexplained non-passing case')
    for name, final in new.items():
        if final['result'] != 'Passed':
            findings.append(name + ': candidate suite contains a non-passing case')
    if set(old) != set(new):
        findings.append('Baseline and candidate test identities differ')
    return {
        'before_sha256': hashlib.sha256(before).hexdigest(),
        'after_sha256': hashlib.sha256(after).hexdigest(),
        'expected_regressions': sorted(expected_assertions),
        'before_cases': len(old), 'after_cases': len(new),
        'baseline_assertions_observed': baseline_assertions,
        'assertion_transition_verified': not findings,
        'findings': findings,
        'independent_work_order_success': None,
        'limitation': 'XML comparison alone does not bind source commits, identical test code, worker provenance or review approval.',
    }
