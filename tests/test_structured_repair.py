import json
import pytest
from bin.structured_repair import example, validate_edit, feedback, EditRejected


def fixture():
    source='class C {\nBUG();\nExistingAPI();\n}\n'
    contract={'path':'code.cs','source':source,'old_text':'BUG();\n'}
    prompt, answer=example('Repair defect','code.cs',source,'BUG();\n','FIX();\n')
    return contract,prompt,answer


def test_exact_edit_keeps_other_source_and_excludes_fix_from_prompt():
    contract,prompt,answer=fixture()
    assert 'FIX();' not in prompt
    assert validate_edit(answer,**contract)==contract['source'].replace('BUG();','FIX();')
    assert feedback(answer,**contract)['verified_fix'] is False


@pytest.mark.parametrize('field,value',[
    ('path','../code.cs'),('source_sha256','0'*64),('old_text','ExistingAPI();\n'),
    ('new_text','BUG();\n'),('new_text',None)])
def test_invalid_edit_returns_actionable_feedback(field,value):
    contract,_,answer=fixture();edit=json.loads(answer);edit[field]=value
    result=feedback(json.dumps(edit),**contract)
    assert result['status']=='edit_rejected' and not result['verified_fix']


def test_prose_duplicate_keys_and_ambiguous_source_are_rejected():
    contract,_,answer=fixture()
    for raw in ['```json\n'+answer+'\n```',answer[:-1]+',"new_text":"different"}']:
        with pytest.raises(EditRejected):validate_edit(raw,**contract)
    contract['source']+='BUG();\n'
    edit=json.loads(answer)
    import hashlib
    edit['source_sha256']=hashlib.sha256(contract['source'].encode()).hexdigest()
    with pytest.raises(EditRejected,match='wrong_boundary'):
        validate_edit(json.dumps(edit),**contract)


def test_repeated_verified_failure_is_not_redispatched():
    contract,_,answer=fixture()
    first=feedback(answer,**contract)
    repeated=feedback(answer,failed_candidate_sha256={first['candidate_sha256']},**contract)
    assert repeated['status']=='edit_rejected'
    assert repeated['reason']=='repeated_failed_candidate'
    assert repeated['candidate_sha256']==first['candidate_sha256']
