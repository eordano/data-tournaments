import hashlib

import pytest

from bin import draft_test_feedback as feedback


@pytest.fixture
def evidence():
    raw = b'<test-run result="Failed"><test-case fullname="Pointer.Case" result="Failed"><failure><message>expected Y-down</message></failure></test-case></test-run>'
    draft = {'head_sha': 'a'*40, 'base_sha': 'b'*40}
    receipt = dict(head_sha=draft['head_sha'], tested_sha=draft['head_sha'], base_sha=draft['base_sha'],
                   check_mode='editmode', checkout_clean=True, editor_version='6000.5.9f1',
                   worker_id='macos-1', test_filter='Pointer', exit_code=2,
                   test_xml_sha256=hashlib.sha256(raw).hexdigest())
    return draft, receipt, raw


def test_single_failure_is_diagnostic_not_positive_evidence(evidence):
    result = feedback.verify(*evidence)
    assert result['failed'] == 1
    assert result['diagnostics']['Pointer.Case']['failure'] == 'expected Y-down'
    assert result['positive_training_signal'] is False
    assert result['candidate_approved'] is False


@pytest.mark.parametrize('key,value', [
    ('head_sha', 'c'*40), ('tested_sha', 'c'*40), ('base_sha', 'c'*40),
    ('checkout_clean', False), ('editor_version', 'other'), ('test_xml_sha256', '0'*64),
    ('worker_id', ''), ('test_filter', ''), ('exit_code', 0), ('exit_code', True),
])
def test_mismatched_receipt_is_rejected(evidence, key, value):
    draft, receipt, raw = evidence
    receipt[key] = value
    with pytest.raises(ValueError):
        feedback.verify(draft, receipt, raw)


def test_zero_tests_are_not_feedback(evidence):
    draft, receipt, _ = evidence
    raw = b'<test-run result="Passed"/>'
    receipt.update(exit_code=0, test_xml_sha256=hashlib.sha256(raw).hexdigest())
    with pytest.raises(ValueError, match='No executed test'):
        feedback.verify(draft, receipt, raw)


def test_stored_feedback_revalidates_xml_and_draft(evidence, tmp_path, monkeypatch):
    draft, receipt, raw = evidence
    directory = tmp_path / 'draft'
    directory.mkdir()
    manifest = 'd'*64
    monkeypatch.setattr(feedback.draft_regression, '_context', lambda *_: (directory, draft))
    monkeypatch.setattr(feedback.catalog, 'cas_path', lambda digest: tmp_path / digest)
    monkeypatch.setattr(feedback.catalog, 'cas_write', lambda digest, body: (tmp_path / digest).write_bytes(body))
    assert feedback.feedback(11, manifest) is None
    digest = feedback.record(11, manifest, receipt, raw)
    result = feedback.feedback(11, manifest)
    assert result['log_digest'] == digest
    assert result['failed'] == 1
    with pytest.raises(ValueError, match='another draft'):
        feedback.feedback(12, manifest)
    (tmp_path / receipt['test_xml_sha256']).write_bytes(raw.replace(b'expected Y-down', b'wrong content'))
    with pytest.raises(ValueError, match='receipt'):
        feedback.feedback(11, manifest)


def test_failures_after_many_passing_cases_remain_visible(evidence):
    draft, receipt, _ = evidence
    raw = ('<test-run result="Failed">'
           + ''.join(f'<test-case fullname="Passing{i}" result="Passed"/>' for i in range(25))
           + '<test-case fullname="ActualFailure" result="Failed"><failure><message>regression</message></failure></test-case>'
           + '</test-run>').encode()
    receipt['test_xml_sha256'] = hashlib.sha256(raw).hexdigest()
    result = feedback.verify(draft, receipt, raw)
    assert result['passed'] == 25
    assert result['failed'] == 1
    assert result['diagnostics']['ActualFailure']['failure'] == 'regression'


def test_candidate_failure_records_exact_head_without_baseline_claim(evidence, tmp_path, monkeypatch):
    from bin import fix_branches
    draft, receipt, raw = evidence
    monkeypatch.setattr(fix_branches, 'get_branch', lambda _: draft)
    monkeypatch.setattr(feedback.catalog, 'cas_write', lambda digest, body: (tmp_path / digest).write_bytes(body.encode() if isinstance(body, str) else body))
    calls = []
    monkeypatch.setattr(fix_branches, 'record_validation', lambda *args, **kwargs: calls.append((args, kwargs)) or 17)
    result = feedback.record_candidate_failure(11, receipt, raw)
    assert result['validation_id'] == 17
    assert calls[0][0] == (11, draft['head_sha'])
    verdict = calls[0][1]
    assert verdict['passed'] is False
    assert verdict['green_total'] == 1 and verdict['green_passed'] == 0
    assert 'red_cmd' not in verdict
    assert result['positive_training_signal'] is False
    receipt['tested_sha'] = 'c' * 40
    with pytest.raises(ValueError):
        feedback.record_candidate_failure(11, receipt, raw)
    assert len(calls) == 1


def test_candidate_single_pass_cannot_be_promoted(evidence, monkeypatch):
    from bin import fix_branches
    draft, receipt, _ = evidence
    raw = b'<test-run result="Passed"><test-case fullname="Pointer.Case" result="Passed"/></test-run>'
    receipt.update(exit_code=0, test_xml_sha256=hashlib.sha256(raw).hexdigest())
    monkeypatch.setattr(fix_branches, 'get_branch', lambda _: draft)
    with pytest.raises(ValueError, match='cannot establish'):
        feedback.record_candidate_failure(11, receipt, raw)


@pytest.mark.parametrize('code', [0, 2])
def test_suite_teardown_failure_is_negative_evidence_only(evidence, tmp_path, monkeypatch, code):
    from bin import fix_branches
    draft, receipt, _ = evidence
    raw = b'<test-run result="Failed(Child)"><test-suite fullname="Tests" result="Failed" site="TearDown"><failure><message>Destroy in edit mode</message></failure><test-case fullname="Pointer.Case" result="Passed"/></test-suite></test-run>'
    receipt.update(exit_code=code, test_xml_sha256=hashlib.sha256(raw).hexdigest())
    with pytest.raises(ValueError, match='exit and XML'):
        feedback.verify(draft, receipt, raw)
    monkeypatch.setattr(fix_branches, 'get_branch', lambda _: draft)
    monkeypatch.setattr(feedback.catalog, 'cas_write', lambda *_: None)
    calls = []
    monkeypatch.setattr(fix_branches, 'record_validation', lambda *a, **k: calls.append(k) or 18)
    result = feedback.record_candidate_failure(11, receipt, raw)
    assert calls[0]['passed'] is False
    assert calls[0]['green_total'] == calls[0]['green_passed'] == 1
    assert result['suite_failures'][0]['failure'] == 'Destroy in edit mode'
    assert result['failed'] == 0 and result['suite_failure_count'] == 1
    assert result['exit_code_consistent'] is (code == 2)
    assert result['positive_training_signal'] is False
    assert result['candidate_approved'] is False
    receipt['tested_sha'] = 'c' * 40
    with pytest.raises(ValueError, match='exact clean draft'):
        feedback.record_candidate_failure(11, receipt, raw)
    assert len(calls) == 1
