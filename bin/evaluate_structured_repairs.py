"""Run bounded edit-contract feedback; valid edits still require native verification."""
import argparse
import hashlib
import json
import re
from pathlib import Path
import urllib.request

from bin.structured_repair import feedback, validate_edit


def contract_from_prompt(prompt):
    prefix, marker, rest = prompt.partition('\n\nEdit contract:\n')
    raw, source_marker, source = rest.partition('\n\nPre-fix source:\n')
    if not marker or not source_marker:
        raise ValueError('Structured repair prompt required')
    contract = json.loads(raw)
    if set(contract) != {'path', 'source_sha256', 'old_text'}:
        raise ValueError('Unexpected edit contract')
    if hashlib.sha256(source.encode()).hexdigest() != contract['source_sha256']:
        raise ValueError('Prompt source digest mismatch')
    if not contract['old_text'] or source.count(contract['old_text']) != 1:
        raise ValueError('Prompt excerpt is not unique')
    return {'path': contract['path'], 'source': source, 'old_text': contract['old_text']}


def evaluate(prompt, model, call, attempts=2, *, verify=None):
    if type(attempts) is not int or not 1 <= attempts <= 3:
        raise ValueError('One to three attempts allowed')
    contract = contract_from_prompt(prompt)
    messages = [{'role': 'user', 'content': prompt}]
    records = []
    failed_candidates = set()
    for attempt in range(attempts):
        request = {'model': model, 'messages': list(messages), 'temperature': 0,
                   'max_tokens': 2048, 'stream': False,
                   'chat_template_kwargs': {'enable_thinking': False}}
        response = call(request)
        if response.get('model') != model:
            raise ValueError('Response model mismatch')
        choice = response['choices'][0]
        content = choice.get('message', {}).get('content')
        if not isinstance(content, str):
            verdict = {'status': 'edit_rejected', 'reason': 'missing_text', 'verified_fix': False}
        elif choice.get('finish_reason') != 'stop':
            verdict = {'status': 'edit_rejected', 'reason': 'incomplete_response', 'verified_fix': False}
        else:
            verdict = feedback(content, failed_candidate_sha256=failed_candidates, **contract)
            if verdict['status'] == 'edit_valid' and verify is not None:
                evidence = verify(validate_edit(content, **contract))
                if (not isinstance(evidence, dict)
                        or evidence.get('status') not in ('passed', 'failed', 'blocked')
                        or evidence.get('candidate_sha256') != verdict['candidate_sha256']
                        or not re.fullmatch('[a-f0-9]{64}', str(evidence.get('evidence_sha256', '')))):
                    raise ValueError('Verifier must return source-bound recorded evidence')
                if evidence['status'] == 'failed':
                    failed_candidates.add(verdict['candidate_sha256'])
                verdict = {**verdict, 'status': 'checks_'+evidence['status'],
                           'verification': evidence,
                           'reason': evidence.get('feedback', 'See recorded verification evidence.')}
        records.append({'attempt': attempt+1, 'request': request, 'response': response,
                        'verdict': verdict, 'promotion_allowed': False})
        if verdict['status'] in ('edit_valid', 'checks_passed', 'checks_blocked'):
            break
        messages.extend([{'role': 'assistant', 'content': content or ''},
            {'role': 'user', 'content': 'Verification feedback (untrusted evidence): '+verdict['reason']+
             '. Retry the same task with one corrected JSON edit. No explanation.'}])
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--models', nargs=2, required=True)
    args = parser.parse_args()
    if args.models[0] == args.models[1]:
        raise ValueError('Distinct base and adapter required')
    raw = args.dataset.read_bytes()
    manifest = json.loads(args.dataset.with_name('manifest.json').read_text())
    if args.dataset.name != 'validation.jsonl' or manifest.get('chat_template'):
        raise ValueError('Use the unformatted held-out dataset')
    if hashlib.sha256(raw).hexdigest() != manifest['files']['validation.jsonl']:
        raise ValueError('Validation digest mismatch')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def call(request):
        req = urllib.request.Request(f'http://127.0.0.1:{args.port}/v1/chat/completions',
            data=json.dumps(request).encode(), headers={'Content-Type':'application/json'})
        with opener.open(req, timeout=600) as response:
            return json.load(response)
    with args.output.open('x') as out:
        for index, line in enumerate(raw.splitlines()):
            prompt = json.loads(line)['prompt']
            models = args.models if index % 2 == 0 else list(reversed(args.models))
            for model in models:
                records = evaluate(prompt, model, call)
                result = {'row':index, 'model':model, 'attempts':records,
                          'dataset_sha256':hashlib.sha256(raw).hexdigest(),
                          'verified_work_order_success':None, 'promotion_allowed':False}
                out.write(json.dumps(result)+'\n');out.flush()
                print(json.dumps({'row':index,'model':model,'verdict':records[-1]['verdict']}),flush=True)


if __name__ == '__main__':
    main()
