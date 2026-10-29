import pytest
from bin.unity_regression import compare, read_cases


def report(result='Passed', message='', label='', name='MVC.HideDuringShow'):
    return (f'<test-run result="{result}"><test-case fullname="{name}" result="{result}" label="{label}">'
            f'<failure><message>{message}</message></failure></test-case></test-run>').encode()


def test_expected_assertion_fails_then_passes():
    result = compare(report('Failed', 'Expected ViewHidden but was ViewFocused'), report(),
                     {'MVC.HideDuringShow': 'Expected ViewHidden'})
    assert result['assertion_transition_verified']
    assert result['independent_work_order_success'] is None


def test_unity_failed_child_aggregate_allows_real_assertion_failure():
    before=report('Failed','Expected ViewHidden').replace(b'<test-run result="Failed">',b'<test-run result="Failed(Child)">')
    assert compare(before,report(),{'MVC.HideDuringShow':'Expected ViewHidden'})['assertion_transition_verified']


@pytest.mark.parametrize('before,after', [
    (report(), report()),
    (report('Failed', 'Missing editor license', 'Error'), report()),
    (report('Failed', 'Different assertion'), report()),
    (report('Failed', 'Expected ViewHidden'), report('Skipped')),
    (report('Failed', 'Expected ViewHidden'), report(name='MVC.Other')),
])
def test_wrong_failure_skip_or_changed_identity_is_not_evidence(before, after):
    assert not compare(before, after, {'MVC.HideDuringShow': 'Expected ViewHidden'})['assertion_transition_verified']


def test_suite_failure_with_passing_case_is_not_success():
    after = report().replace(b'<test-run result="Passed">', b'<test-run result="Failed">')
    assert not compare(report('Failed', 'Expected ViewHidden'), after,
                       {'MVC.HideDuringShow': 'Expected ViewHidden'})['assertion_transition_verified']


def test_native_nunit_timeout_is_not_an_assertion_even_without_error_label():
    before=report('Failed', 'Timeout value of 180000 ms was exceeded. If this is intended, increase the timeout value using a TimeoutAttribute.')
    assert not compare(before,report(),{'MVC.HideDuringShow':'Timeout value'})['assertion_transition_verified']


@pytest.mark.parametrize('unrelated_result', ['Failed', 'Skipped', 'Inconclusive'])
def test_unexplained_baseline_result_blocks_positive_signal(unrelated_result):
    extra = f'<test-case fullname="MVC.ExistingTest" result="{unrelated_result}"/>'.encode()
    before = report('Failed', 'Expected ViewHidden').replace(b'</test-run>', extra + b'</test-run>')
    after = report().replace(b'</test-run>', b'<test-case fullname="MVC.ExistingTest" result="Passed"/></test-run>')
    result = compare(before, after, {'MVC.HideDuringShow': 'Expected ViewHidden'})
    assert result['baseline_assertions_observed'] == ['MVC.HideDuringShow']
    assert not result['assertion_transition_verified']
    assert result['findings'] == ['MVC.ExistingTest: baseline contains an unexplained non-passing case']


def test_unrelated_passing_baseline_case_allows_regression_proof():
    extra = b'<test-case fullname="MVC.ExistingTest" result="Passed"/></test-run>'
    before = report('Failed', 'Expected ViewHidden').replace(b'</test-run>', extra)
    after = report().replace(b'</test-run>', extra)
    assert compare(before, after, {'MVC.HideDuringShow': 'Expected ViewHidden'})['assertion_transition_verified']


@pytest.mark.parametrize('raw', [b'<test-run/>', b'<other/>',
    b'<!DOCTYPE test-run [<!ENTITY x "test">]><test-run/>',
    b'<test-run><test-case fullname="x"/><test-case fullname="x"/></test-run>'])
def test_invalid_evidence_rejected(raw):
    with pytest.raises(ValueError):
        read_cases(raw)
