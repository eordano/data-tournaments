import hashlib
import pytest
from bin.pr_replay_feedback import feedback_from_native


def test_feedback_preserves_observed_failure_without_reference_patch():
    xml=b'<test-run result="Failed"><test-case fullname="Audio.Seek" result="Failed"><failure><message>invalid seek position</message></failure></test-case></test-run>'
    receipt={'head_sha':'2'*40,'tested_sha':'2'*40,'check_mode':'editmode','checkout_clean':True,'exit_code':2,'test_xml_sha256':hashlib.sha256(xml).hexdigest()}
    result=feedback_from_native('1'*40,'2'*40,receipt,xml)
    assert result['agent_feedback']['failed_checks']==[{'test':'Audio.Seek','failure':'invalid seek position'}]
    assert 'reference' not in result['agent_feedback']
    with pytest.raises(ValueError):
        feedback_from_native('1'*40,'3'*40,receipt,xml)
    with pytest.raises(ValueError):
        feedback_from_native('1'*40,'2'*40,receipt,xml+b'changed')


def test_candidate_feedback_can_include_test_errors_without_admitting_training():
    xml=b'<test-run result="Failed"><test-case fullname="MVC.Calls" result="Failed" label="Error"><failure><message>Expected 1 call, received 2</message></failure></test-case></test-run>'
    receipt={'head_sha':'2'*40,'tested_sha':'2'*40,'check_mode':'editmode','checkout_clean':True,'exit_code':2,'test_xml_sha256':hashlib.sha256(xml).hexdigest()}
    with pytest.raises(ValueError):
        feedback_from_native('1'*40,'2'*40,receipt,xml)
    report=feedback_from_native('1'*40,'2'*40,receipt,xml,include_test_errors=True)
    assert report['agent_feedback']['failed_checks'][0]['failure']=='Expected 1 call, received 2'
    assert 'training_eligible' not in report
