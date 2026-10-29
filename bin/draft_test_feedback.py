"""Single native test-run diagnostics; never candidate or regression approval."""
import hashlib
import json
import os
import re
import tempfile
import xml.etree.ElementTree as ET

from bin import catalog, draft_regression, unity_regression


def verify(draft, receipt, raw, *, allow_suite_failure=False):
    cases = unity_regression.read_cases(raw)
    if (receipt.get('check_mode') != 'editmode'
            or receipt.get('checkout_clean') is not True
            or receipt.get('editor_version') != '6000.5.9f1'
            or receipt.get('base_sha') != draft['base_sha']
            or receipt.get('head_sha') != draft['head_sha']
            or receipt.get('tested_sha') != draft['head_sha']
            or receipt.get('test_xml_sha256') != hashlib.sha256(raw).hexdigest()
            or not isinstance(receipt.get('worker_id'), str) or not receipt['worker_id']
            or not isinstance(receipt.get('test_filter'), str) or not receipt['test_filter']):
        raise ValueError('Test receipt does not identify this exact clean draft and XML')
    code = receipt.get('exit_code')
    root = ET.fromstring(raw)
    result = root.get('result')
    suite_failures = [
        {'name': suite.get('fullname') or suite.get('name') or '<unnamed suite>',
         'site': suite.get('site', ''),
         'failure': suite.findtext('failure/message', default='')[:2000]}
        for suite in root.iter('test-suite')
        if suite.get('result') in ('Failed', 'Failed(Child)')
        and suite.get('site') in ('SetUp', 'TearDown')
        and suite.findtext('failure/message', default='').strip()
    ]
    suite_failure_evidence = bool(
        suite_failures and result in ('Failed', 'Failed(Child)')
    )
    diagnostic_only = allow_suite_failure and suite_failure_evidence
    if (type(code) is not int or code not in (0, 2)
            or (code == 0 and not diagnostic_only and (result != 'Passed' or any(c['result'] != 'Passed' for c in cases.values())))
            or (code == 2 and (result not in ('Failed', 'Failed(Child)') or not (diagnostic_only or any(c['result'] == 'Failed' for c in cases.values()))))):
        raise ValueError('Test process exit and XML results disagree')
    return {'suite_failures': suite_failures[:20],
            'suite_failure_count': len(suite_failures),
            'exit_code_consistent': not (code == 0 and result != 'Passed'),
            'total': len(cases), 'passed': sum(c['result'] == 'Passed' for c in cases.values()),
            'failed': sum(c['result'] == 'Failed' for c in cases.values()),
            'diagnostics': {name: {k: v[:2000] if isinstance(v, str) else v for k, v in case.items()}
                            for name, case in [(name, case) for name, case in cases.items()
                                               if case['result'] != 'Passed'][:20]},
            'positive_training_signal': False, 'candidate_approved': False,
            'meaning': 'One native test execution. No baseline comparison or complete acceptance established.'}


def record(branch_id, manifest_sha256, receipt, raw):
    directory, draft = draft_regression._context(branch_id, manifest_sha256)
    verify(draft, receipt, raw)
    catalog.cas_write(hashlib.sha256(raw).hexdigest(), raw)
    evidence = json.dumps({'kind': 'draft-test-run-v1', 'branch_id': branch_id,
                          'manifest_sha256': manifest_sha256, 'receipt': receipt}, sort_keys=True).encode()
    digest = hashlib.sha256(evidence).hexdigest()
    catalog.cas_write(digest, evidence)
    with tempfile.NamedTemporaryFile(mode='w', dir=directory, delete=False) as f:
        f.write(digest)
        temporary = f.name
    os.replace(temporary, directory / 'test-run-feedback.sha256')
    return digest


def record_candidate_failure(branch_id, receipt, raw):
    """Attach a verified failing test run to the current candidate, without a baseline claim."""
    from bin import fix_branches
    branch = fix_branches.get_branch(branch_id)
    result = verify(branch, receipt, raw, allow_suite_failure=True)
    if not result['failed'] and not result['suite_failure_count']:
        raise ValueError('A single passing run cannot establish candidate approval')
    evidence = json.dumps({'kind': 'candidate-test-failure-v1', 'branch_id': branch_id,
                           'receipt': receipt, 'verification': result}, sort_keys=True)
    digest = hashlib.sha256(evidence.encode()).hexdigest()
    catalog.cas_write(receipt['test_xml_sha256'], raw)
    catalog.cas_write(digest, evidence)
    environment = json.dumps({'kind': 'native-unity-candidate-test-v1',
                              'worker_id': receipt['worker_id'],
                              'editor_version': receipt['editor_version'],
                              'test_filter': receipt['test_filter']}, sort_keys=True)
    validation_id = fix_branches.record_validation(
        branch_id, receipt['tested_sha'], passed=False,
        green_cmd='native-unity-candidate-tests', green_total=result['total'],
        green_passed=result['passed'], log_digest=digest,
        environment_digest=hashlib.sha256(environment.encode()).hexdigest(),
        environment_json=environment)
    return {'validation_id': validation_id, 'log_digest': digest, **result}


def feedback(branch_id, manifest_sha256):
    directory, draft = draft_regression._context(branch_id, manifest_sha256)
    pointer = directory / 'test-run-feedback.sha256'
    if not pointer.exists():
        return None
    digest = pointer.read_text().strip()
    if not re.fullmatch('[a-f0-9]{64}', digest):
        raise ValueError('Invalid test feedback digest')
    raw = catalog.cas_path(digest).read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('Test feedback digest mismatch')
    evidence = json.loads(raw)
    if (evidence.get('kind') != 'draft-test-run-v1' or evidence.get('branch_id') != branch_id
            or evidence.get('manifest_sha256') != manifest_sha256):
        raise ValueError('Test feedback belongs to another draft')
    receipt = evidence['receipt']
    xml_digest = receipt.get('test_xml_sha256', '')
    if not re.fullmatch('[a-f0-9]{64}', xml_digest):
        raise ValueError('Invalid test XML digest')
    return dict(verify(draft, receipt, catalog.cas_path(xml_digest).read_bytes()),
                log_digest=digest, snapshot_sha=draft['head_sha'])
