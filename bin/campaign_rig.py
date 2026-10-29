"""Call the campaign's scoped Rig client API without shell-level credentials."""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

try:
    from .rig_client_policy import ClientRequest
except ImportError:
    from rig_client_policy import ClientRequest

ENDPOINT = 'http://10.0.2.100:18447/v1/client'
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('Rig redirects are forbidden')


def request(value):
    ClientRequest.parse(value)
    token = os.environ.get('RIG_CLIENT_TOKEN', '')
    if os.environ.get('RIG_CLIENT_URL') != ENDPOINT or not token:
        raise ValueError('Scoped Rig client access is unavailable')
    body = json.dumps(value, allow_nan=False).encode('utf-8')
    if len(body) > 65536:
        raise ValueError('Rig request exceeds 64 KiB')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    req = urllib.request.Request(ENDPOINT, data=body, method='POST', headers={
        'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token,
    })
    try:
        with opener.open(req, timeout=120) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise ValueError(f'Rig request failed (HTTP {exc.code})') from None
    except (OSError, urllib.error.URLError):
        raise ValueError('Rig transport unavailable') from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError('Rig response exceeds 8 MiB')
    # Never let an upstream echo expose the session credential in agent output.
    return json.loads(raw.decode('utf-8').replace(token, '[redacted]'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('request_json', help='JSON object with host, action and action-specific fields')
    args = parser.parse_args()
    try:
        print(json.dumps(request(json.loads(args.request_json)), ensure_ascii=False))
    except (ValueError, OSError):
        # Response bodies and exception strings are untrusted and may echo headers.
        print('Rig request failed: check the request schema, scoped access, and supervisor availability.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
