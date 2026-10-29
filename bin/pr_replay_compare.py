"""Compare withheld regression results for baseline, historical fix and agent fix."""
import hashlib
import re
import xml.etree.ElementTree as ET
from bin.unity_regression import compare


def compare_replay(expected, receipts, reports, expected_assertions):
    roles = ('baseline', 'reference', 'candidate')
    if set(receipts) != set(roles) or set(reports) != set(roles):
        raise ValueError('All three independent verification runs are required')
    for role in roles:
        receipt = receipts[role]
        sha = expected['heads'][role]
        if not re.fullmatch('[a-f0-9]{40}', sha):
            raise ValueError('Exact source commit required')
        fields = {'tested_sha': sha, 'head_sha': sha, 'base_sha': expected['transport_base'],
                  'editor_version': expected['editor_version'], 'worker_id': expected['worker_id'],
                  'test_filter': expected['test_filter'], 'check_mode': 'editmode', 'checkout_clean': True,
                  'test_xml_sha256': hashlib.sha256(reports[role]).hexdigest()}
        if any(receipt.get(key) != value for key, value in fields.items()):
            raise ValueError('Receipt does not match the pinned source, environment and test report')
        if receipt.get('exit_code') not in (0, 2) or type(receipt.get('exit_code')) is not int:
            raise ValueError('Unity did not finish with a test-result exit code')
    reference = compare(reports['baseline'], reports['reference'], expected_assertions)
    candidate = compare(reports['baseline'], reports['candidate'], expected_assertions)
    for role in roles:
        result = ET.fromstring(reports[role]).get('result')
        if (receipts[role]['exit_code'] == 0) != (result == 'Passed'):
            raise ValueError('Process status disagrees with test report')
    return {'schema': 'blind-pr-replay-comparison-v1', 'reference': reference, 'candidate': candidate,
            'behavior_verified': reference['assertion_transition_verified'] and candidate['assertion_transition_verified'],
            'training_eligible': False,
            'remaining_review': 'Verify fixture tree and unchanged withheld tests, candidate scope, and bind actual agent exchanges before dataset admission.'}
