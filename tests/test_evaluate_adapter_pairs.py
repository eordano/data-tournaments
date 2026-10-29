import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


def test_pairs_exclude_answers_and_detect_wrong_model(tmp_path):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append(request)
            model = request['model'] if request['model'] == 'base' else 'wrong-model'
            payload = json.dumps({'model': model, 'choices': [{'message': {'content': 'code'}}]}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    dataset = tmp_path / 'validation.jsonl'
    dataset.write_text('\n'.join(json.dumps({'prompt': f'edit {i}', 'completion': 'SECRET ANSWER'}) for i in range(2)))
    output = tmp_path / 'results.jsonl'
    server = HTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        script = Path(__file__).resolve().parents[1] / 'bin/evaluate_adapter_pairs.py'
        subprocess.run([sys.executable, str(script), '--port', str(server.server_port),
                        '--base-model', 'base', '--adapter-model', 'adapter',
                        '--dataset', str(dataset), '--output', str(output)], check=True)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert [r['model'] for r in requests] == ['base', 'adapter', 'adapter', 'base']
    assert 'SECRET ANSWER' not in json.dumps(requests)
    records = [json.loads(line) for line in output.read_text().splitlines()]
    assert [r['status'] for r in records] == ['response_recorded', 'error', 'error', 'response_recorded']
    assert all(r['verified_work_order_success'] is None and not r['promotion_allowed'] for r in records)
