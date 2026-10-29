"""Retain exact model exchanges whose response IDs occur in a blind replay log."""
import argparse
import hashlib
import json
from pathlib import Path
import re


def capture(log, records):
    wanted = set(re.findall(
        r'(?m)^\d{2}:\d{2}:\d{2} - agent\.conversation_loop - INFO(?: \[[^\]\n]+\])?'
        r' - API call #[0-9]+: [^\n]*\bid=(chatcmpl-[a-f0-9]{1,64})\b', log))
    selected = {}
    for line in records:
        record = json.loads(line)
        identity = record.get('id')
        if identity not in wanted:
            continue
        if identity in selected and selected[identity] != record:
            raise ValueError('Conflicting server records for one response ID')
        selected[identity] = record
    return list(selected.values()), sorted(wanted - selected.keys())


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--run', required=True, type=Path)
    p.add_argument('--server-records', required=True, type=Path)
    a = p.parse_args()
    manifest = json.loads((a.run / 'manifest.json').read_text())
    if manifest['state'] in ('preparing', 'authoring'):
        raise ValueError('Capture a completed attempt, not a partial live log')
    log = (a.run / 'trajectory.log').read_bytes()
    if hashlib.sha256(log).hexdigest() != manifest['trajectory_sha256']:
        raise ValueError('Trajectory differs from completed-run manifest')
    with a.server_records.open() as source:
        records, missing = capture(log.decode(errors='replace'), source)
    observed = {r['id'] for r in records} | set(missing)
    if 'response_ids' in manifest and observed != set(manifest['response_ids']):
        raise ValueError('Retained log and launcher response index disagree')
    body = ''.join(json.dumps(r) + '\n' for r in records).encode()
    (a.run / 'model-exchanges.jsonl').write_bytes(body)
    result = {'schema': 'blind-pr-replay-exchanges-v1', 'trajectory_sha256': manifest['trajectory_sha256'],
              'exchanges_sha256': hashlib.sha256(body).hexdigest(), 'records': len(records),
              'missing_response_ids': missing, 'complete': bool(records) and not missing,
              'training_eligible': False}
    (a.run / 'exchanges-manifest.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
