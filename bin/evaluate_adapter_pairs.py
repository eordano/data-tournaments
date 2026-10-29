"""Record paired local inference on held-out edits without promoting or scoring fixes."""
import argparse
import hashlib
import json
import time
import urllib.request
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--base-model', required=True)
    parser.add_argument('--adapter-model', required=True)
    parser.add_argument('--dataset', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--max-tokens', type=int, default=1536)
    parser.add_argument('--thinking', choices=('default', 'on', 'off'), default='default')
    args = parser.parse_args()
    if args.max_tokens < 1:
        raise ValueError('Positive output budget required')
    raw = args.dataset.read_bytes()
    rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
    if not rows or any(not isinstance(row.get('prompt'), str) or not row['prompt'] for row in rows):
        raise ValueError('Nonempty held-out prompts required')
    if args.base_model == args.adapter_model:
        raise ValueError('Distinct base and candidate model IDs required')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with args.output.open('x') as output:
        for index, row in enumerate(rows):
            models = [args.base_model, args.adapter_model]
            if index % 2:
                models.reverse()
            for model in models:
                request = {'model': model, 'messages': [{'role': 'user', 'content': row['prompt']}],
                           'temperature': 0, 'max_tokens': args.max_tokens, 'stream': False}
                if args.thinking != 'default':
                    request['chat_template_kwargs'] = {'enable_thinking': args.thinking == 'on'}
                record = {'row': index, 'dataset_sha256': hashlib.sha256(raw).hexdigest(),
                          'request': request, 'verified_work_order_success': None,
                          'promotion_allowed': False}
                started = time.monotonic()
                try:
                    req = urllib.request.Request(
                        f'http://127.0.0.1:{args.port}/v1/chat/completions',
                        data=json.dumps(request).encode(), headers={'Content-Type': 'application/json'})
                    with opener.open(req, timeout=600) as response:
                        record['response'] = json.load(response)
                    if record['response'].get('model') != model:
                        raise ValueError('Response model does not match requested model')
                    choices = record['response'].get('choices', [])
                    if not choices or not choices[0].get('message', {}).get('content'):
                        raise ValueError('No final answer content returned')
                    record['status'] = 'response_recorded'
                except Exception as error:
                    record.update(status='error', error=str(error))
                record['elapsed_seconds'] = time.monotonic() - started
                output.write(json.dumps(record) + '\n')
                output.flush()
                print(json.dumps({'row': index, 'model': model, 'status': record['status']}), flush=True)


if __name__ == '__main__':
    main()
