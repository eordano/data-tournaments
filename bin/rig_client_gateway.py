"""Loopback-only client intent API. It cannot execute shell commands or proxy URLs."""
from __future__ import annotations
import json
import argparse
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from bin import rig_client_queue, rig_client_control

MAX_BODY_BYTES = 65536


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, *args):
        # Capabilities and agent-supplied data must not enter HTTP access logs.
        pass

    def do_POST(self):
        if self.path != '/v1/client' or self.headers.get('Transfer-Encoding'):
            self.send_error(400, 'Unsupported request')
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= MAX_BODY_BYTES:
                raise ValueError('Invalid request size')
            authorization = self.headers.get('Authorization', '')
            if not authorization.startswith('Bearer '):
                raise ValueError('Rig capability required')
            body = json.loads(self.rfile.read(length))
            if isinstance(body, dict) and body.get('action') in ('mcp', 'alttester'):
                result = rig_client_control.call(authorization[7:], body,
                    config=self.server.worker_config, rig=self.server.rig_root)
            else:
                result = rig_client_queue.request(authorization[7:], body)
        except NotImplementedError:
            self.send_error(503, 'Owned client interaction transport is not available yet')
            return
        except (RuntimeError, OSError):
            self.send_error(503, 'Native client transport is unavailable')
            return
        except (ValueError, UnicodeDecodeError):
            self.send_error(403, 'Request is outside this work order capability')
            return
        data = json.dumps(result).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--rig', required=True)
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text())
    rig_client_queue.init()
    server = ThreadingHTTPServer(('127.0.0.1', 18447), Handler)
    server.worker_config = config
    server.rig_root = args.rig
    server.timeout = 10
    server.serve_forever()


if __name__ == '__main__':
    main()
