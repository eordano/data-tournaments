"""Extract pre-stop diagnostic observations from hash-verified private transcripts."""
import argparse
import hashlib
import json
from pathlib import Path

from bin.agent_loop_guard import _ANSI, _UNCHANGED, _WARNING, _CYCLE


def observations(raw, digest, work_order_id):
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('Transcript digest mismatch')
    seen = set()
    for line_number, raw_line in enumerate(raw.decode().splitlines(), 1):
        if len(raw_line) > 8192:
            continue
        line = _ANSI.sub('', raw_line).strip()
        kind, match = next(((kind, match) for kind, pattern in
            [('unchanged', _UNCHANGED), ('failure', _WARNING), ('cycle', _CYCLE)]
            if (match := pattern.fullmatch(line))), (None, None))
        if match is None or line in seen:
            continue
        if kind == 'failure' and match[1] != match[3]:
            continue
        seen.add(line)
        count = int(match[1])
        if count != 3:
            continue
        if kind == 'cycle':
            state = f'The same cycle of {match[2]} tool calls has returned identical results for {count} rounds. The last tool was {match[3]}.'
        elif kind == 'failure':
            state = f'Tool {match[2]} has failed {count} times with identical arguments.'
        else:
            state = f'Tool {match[2]} has returned the same result for {count} consecutive calls with identical arguments.'
        yield {'id': digest + ':' + str(line_number), 'work_order_id': work_order_id,
               'trace_id': digest, 'evidence_sha256': digest,
               'observation': state,
               'diagnostic_kind': kind, 'line_number': line_number,
               'expected': None, 'limitation': 'Diagnostic replay, not a complete tool-state reconstruction or verified action label.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--transcript', type=Path, required=True)
    parser.add_argument('--sha256', required=True)
    parser.add_argument('--work-order-id', required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    if args.transcript.stat().st_size > 16 * 1024 * 1024:
        parser.error('Transcript exceeds 16 MiB')
    rows = list(observations(args.transcript.read_bytes(), args.sha256, args.work_order_id))
    with args.out.open('x') as stream:
        for row in rows:
            stream.write(json.dumps(row) + '\n')
    print(json.dumps({'observations': len(rows), 'evidence_sha256': args.sha256}))


if __name__ == '__main__':
    main()
