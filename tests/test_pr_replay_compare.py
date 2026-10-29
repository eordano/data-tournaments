import hashlib
import pytest
from bin.pr_replay_compare import compare_replay


def evidence():
    def xml(result, failure=''):
        return (f'<test-run result="{result}"><test-case fullname="Audio.Seek" result="{result}">{failure}</test-case></test-run>').encode()
    reports = {'baseline': xml('Failed', '<failure><message>seek out of range</message></failure>'),
               'reference': xml('Passed'), 'candidate': xml('Passed')}
    expected = {'heads': {role: str(i) * 40 for i, role in enumerate(reports, 1)},
                'transport_base': '0' * 40, 'editor_version': '6000.4.0f1',
                'worker_id': 'windows-1', 'test_filter': 'Audio.Seek'}
    receipts = {role: {'tested_sha': expected['heads'][role], 'head_sha': expected['heads'][role],
                       'base_sha': expected['transport_base'], 'editor_version': expected['editor_version'],
                       'worker_id': 'windows-1', 'test_filter': 'Audio.Seek', 'check_mode': 'editmode',
                       'checkout_clean': True, 'test_xml_sha256': hashlib.sha256(raw).hexdigest(),
                       'exit_code': 2 if role == 'baseline' else 0} for role, raw in reports.items()}
    return expected, receipts, reports


def test_three_way_success_still_requires_trajectory_and_fixture_review():
    result = compare_replay(*evidence(), {'Audio.Seek': 'seek out of range'})
    assert result['behavior_verified']
    assert not result['training_eligible']


def test_infrastructure_failure_is_not_a_positive_signal():
    expected, receipts, reports = evidence()
    reports['baseline'] = reports['baseline'].replace(b'seek out of range', b'Missing dependency')
    receipts['baseline']['test_xml_sha256'] = hashlib.sha256(reports['baseline']).hexdigest()
    assert not compare_replay(expected, receipts, reports, {'Audio.Seek': 'seek out of range'})['behavior_verified']


def test_mismatched_source_or_report_is_rejected():
    expected, receipts, reports = evidence()
    receipts['candidate']['tested_sha'] = '9' * 40
    with pytest.raises(ValueError):
        compare_replay(expected, receipts, reports, {'Audio.Seek': 'seek out of range'})
