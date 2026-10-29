import json
import pytest
from bin.structured_repair import example
from bin.evaluate_structured_repairs import evaluate, contract_from_prompt


def test_feedback_retries_without_disclosing_reference_fix():
    prompt, answer=example('repair','file.cs','BUG();\n','BUG();\n','FIX();\n')
    requests=[]
    def call(request):
        requests.append(request)
        return {'model':'candidate','choices':[{'finish_reason':'stop','message':{
            'content':'not JSON' if len(requests)==1 else answer}}]}
    records=evaluate(prompt,'candidate',call)
    assert 'FIX();' not in json.dumps(requests)
    assert 'invalid_json' in requests[1]['messages'][-1]['content']
    assert records[-1]['verdict']['status']=='edit_valid'
    assert records[-1]['verdict']['verified_fix'] is False


def test_budget_truncation_and_model_identity_are_enforced():
    prompt, answer=example('repair','file.cs','BUG();\n','BUG();\n','FIX();\n')
    def call(request):return {'model':'candidate','choices':[{'finish_reason':'length','message':{'content':answer}}]}
    records=evaluate(prompt,'candidate',call)
    assert len(records)==2 and records[-1]['verdict']['reason']=='incomplete_response'
    with pytest.raises(ValueError,match='model mismatch'):evaluate(prompt,'base',call)
    with pytest.raises(ValueError):evaluate(prompt,'candidate',call,4)
    with pytest.raises(ValueError,match='digest mismatch'):contract_from_prompt(prompt+'changed')


def test_failed_candidate_is_verified_once_and_retry_gets_actual_feedback():
    import hashlib
    prompt,answer=example('repair','file.cs','BUG();\n','BUG();\n','WRONG();\n')
    calls=[];checks=[]
    def call(request):
        calls.append(request)
        return {'model':'candidate','choices':[{'finish_reason':'stop','message':{'content':answer}}]}
    def verify(candidate):
        checks.append(candidate)
        return {'status':'failed','candidate_sha256':hashlib.sha256(candidate.encode()).hexdigest(),
                'evidence_sha256':'a'*64,'feedback':'Expected ViewHidden; got ViewFocused'}
    records=evaluate(prompt,'candidate',call,verify=verify)
    assert len(checks)==1 and len(calls)==2
    assert 'Expected ViewHidden' in calls[1]['messages'][-1]['content']
    assert records[-1]['verdict']['reason']=='repeated_failed_candidate'
    assert not records[-1]['verdict']['verified_fix']


def test_blocked_verifier_stops_and_wrong_source_receipt_is_refused():
    import hashlib
    prompt,answer=example('repair','file.cs','BUG();\n','BUG();\n','FIX();\n')
    def call(request):return {'model':'candidate','choices':[{'finish_reason':'stop','message':{'content':answer}}]}
    def verify(candidate):
        return {'status':'blocked','candidate_sha256':hashlib.sha256(candidate.encode()).hexdigest(),
                'evidence_sha256':'a'*64,'feedback':'Unity worker unavailable'}
    records=evaluate(prompt,'candidate',call,verify=verify)
    assert len(records)==1 and records[0]['verdict']['status']=='checks_blocked'
    with pytest.raises(ValueError,match='source-bound'):
        evaluate(prompt,'candidate',call,verify=lambda _: {'status':'passed','candidate_sha256':'0'*64,'evidence_sha256':'a'*64})
