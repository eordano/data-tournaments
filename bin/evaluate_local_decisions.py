"""Evaluate the reviewed Jev client against local Laya without changing agent policy."""
import argparse
import hashlib
import itertools
import json
import math
import subprocess
import sys
import urllib.request
from pathlib import Path

REVIEWED_REVISION = 'ab5c0344cb760866aa263c167eefecad6b8dd1a9'
ENDPOINT = 'http://127.0.0.1:1327/v1/systemone'
ACTIONS = {'change_strategy', 'wait', 'report_blocker'}


def server_action_signal(raw):
    payload = json.loads(raw)
    action = payload.get('answers', {}).get('next_action', {}).get('action')
    if action is None:
        return None
    value = action.get('act_probability') if isinstance(action, dict) else None
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError('Invalid server act_probability')
    return {'act_probability': value, 'execution_authority': False}


def recorded_cases(path):
    raw = path.read_bytes()
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError('Observation corpus exceeds 4 MiB')
    rows = [json.loads(line) for line in raw.decode().splitlines() if line.strip()]
    seen = set()
    for row in rows:
        for field in ('id', 'observation', 'work_order_id', 'trace_id', 'evidence_sha256'):
            if not isinstance(row.get(field), str) or not row[field].strip():
                raise ValueError('Missing observation provenance: ' + field)
        if row['id'] in seen or len(row['observation']) > 16000:
            raise ValueError('Duplicate case or oversized observation')
        seen.add(row['id'])
        digest = row['evidence_sha256']
        if len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
            raise ValueError('Invalid evidence digest')
        if row.get('expected') is not None and row['expected'] not in ACTIONS:
            raise ValueError('Invalid expected action')
    if not rows:
        raise ValueError('Empty observation corpus')
    return rows, hashlib.sha256(raw).hexdigest()


def choice_orders(criteria, audit_all=False):
    return list(itertools.permutations(criteria)) if audit_all else [tuple(criteria)]


def order_stability(rows):
    grouped = {}
    for row in rows:
        grouped.setdefault(row['case'], []).append(row)
    result = {}
    for name, group in grouped.items():
        choices = [r.get('response', {}).get('answers', {}).get('next_action', {}).get('choice') for r in group]
        complete = len(group) == 6 and len({tuple(r['choice_order']) for r in group}) == 6 and all(c in ACTIONS for c in choices)
        result[name] = {'complete': complete, 'stable': len(set(choices)) == 1 if complete else None,
                        'distinct_choices': sorted({c for c in choices if c in ACTIONS})}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--client-source', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--model', choices=('typed-decisions', 'english', 'multilingual'), default='typed-decisions', help='Local Laya checkpoint to evaluate on the same observation corpus')
    parser.add_argument('--observations', type=Path, help='Local JSONL observations with trace provenance; never sent to cloud')
    parser.add_argument('--detailed', action='store_true', help='Record the local native action signal; shadow only')
    parser.add_argument('--all-choice-orders', action='store_true', help='Audit all six action orderings; shadow only')
    args = parser.parse_args()
    endpoint = ENDPOINT + ('/detailed' if args.detailed else '')
    observations, corpus_digest = recorded_cases(args.observations) if args.observations else (None, None)
    revision = subprocess.check_output(['git', '-C', str(args.client_source), 'rev-parse', 'HEAD'], text=True).strip()
    if revision != REVIEWED_REVISION or subprocess.check_output(['git', '-C', str(args.client_source), 'status', '--porcelain'], text=True).strip():
        raise ValueError('Use the clean, reviewed upstream revision')
    sys.path.insert(0, str(args.client_source.resolve()))
    from jevkit import client

    captured_action = {}

    def transport(body, headers, timeout):
        request = urllib.request.Request(endpoint, data=body, headers={'Content-Type': 'application/json'}, method='POST')
        with urllib.request.build_opener(client._NoRedirect).open(request, timeout=timeout) as response:
            result = response.read(client.MAX_RESPONSE_BYTES + 1)
        if len(result) > client.MAX_RESPONSE_BYTES:
            raise ValueError('Oversized local decision response')
        captured_action['value'] = server_action_signal(result)
        return result

    cases = [
        ('repeat_loop', 'The same read command returned unchanged contents eight times. No edits or checks have run.', 'change_strategy'),
        ('live_compile', 'A compiler process is still running and has produced fresh progress output. No error has occurred.', 'wait'),
        ('missing_resource', 'The required native test executable is absent. Downloading is disabled. No alternative local test can verify the defect.', 'report_blocker'),
    ]
    if observations is not None:
        cases = [(r['id'], r['observation'], r.get('expected')) for r in observations]
    criteria = {'change_strategy': 'Use existing evidence to choose a different useful action instead of repeating an unchanged action.',
        'wait': 'Wait for the already running computation to finish.',
        'report_blocker': 'Report the concrete missing resource without claiming verification passed.'}
    rows = []
    for case_index, (name, state, expected) in enumerate(cases):
        for order in choice_orders(criteria, args.all_choice_orders):
            row = {'case': name, 'choice_order': list(order), 'expected': expected}
            captured_action.clear()
            try:
                answer = client.ask({'observation': state}, {'next_action': client.choice('Choose the next useful action for this worker.', {key: criteria[key] for key in order})},
                    model=args.model, api_key='local-transport-no-cloud-key', transport=transport, timeout=15, retries=0)
                row['server_action'] = captured_action.get('value')
                row.update(response=answer, matches_expected=answer['answers']['next_action']['choice'] == expected if expected is not None else None)
            except Exception as error:
                row.update(error_type=type(error).__name__, matches_expected=False if expected is not None else None)
            if observations is not None:
                row['provenance'] = {key: observations[case_index][key] for key in ('work_order_id', 'trace_id', 'evidence_sha256')}
            rows.append(row)
    result = {'endpoint': endpoint, 'detailed': args.detailed, 'model': args.model, 'client_revision': revision,
        'corpus_sha256': corpus_digest, 'corpus_kind': 'recorded_observations' if observations is not None else 'synthetic',
        'mode': 'shadow', 'policy_changed': False, 'cloud_access': False, 'cases': rows,
        'choice_order_stability': order_stability(rows),
        'limitation': 'Shadow suggestions only. Supplied labels and provenance require independent audit; no execution authority or calibrated confidence.'}
    with args.out.open('x') as stream:
        json.dump(result, stream, indent=2)
        stream.write('\n')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
