"""Read approved Forge repository evidence without exposing service credentials."""
import argparse
import base64
import json
import sys
import urllib.error
import urllib.request

# Support both direct script execution in the guest and package imports in tests.
try:
    from .forge_read_relay import ANY_OWNER, MAX_BYTES, NoRedirect, parse_path
except ImportError:
    from forge_read_relay import ANY_OWNER, MAX_BYTES, NoRedirect, parse_path

RELAY = 'http://10.0.2.100:18446'


def fetch(repository, resource=''):
    # The Forge root-content endpoint is `contents`, not `contents/`.
    # Normalize only this exact alias; traversal and other malformed paths
    # still go through the relay's strict validation.
    if resource == 'contents/' or resource.startswith('contents/?'):
        resource = 'contents' + resource[len('contents/'):]
    path = '/api/v1/repos/' + repository + ('/' + resource if resource else '')
    # The relay enforces the owner allowlist; the guest only checks the shape.
    _, _, canonical = parse_path(path, ANY_OWNER)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    request = urllib.request.Request(RELAY + canonical, headers={'Accept': 'application/json'}, method='GET')
    with opener.open(request, timeout=60) as response:
        body = response.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError('Forge response exceeds 8 MiB')
    return json.loads(body)


def source_text(value):
    """Decode a Forge file/blob response as data, never executable code."""
    if not isinstance(value, dict) or value.get('encoding') != 'base64' or not isinstance(value.get('content'), str):
        raise ValueError('--text requires a base64 file or blob response')
    encoded = value['content']
    if len(encoded) > MAX_BYTES:
        raise ValueError('Encoded source exceeds 8 MiB')
    raw = base64.b64decode(encoded.replace('\n', '').replace('\r', ''), validate=True)
    text = raw.decode('utf-8')
    if '\0' in text:
        raise ValueError('--text does not support binary files')
    return text


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repository', help='decentraland/REPO or PRIVATE-OWNER/REPO')
    parser.add_argument('resource', nargs='?', default='', help='e.g. issues/123, pulls/1, contents/src?ref=dev')
    parser.add_argument('--text', action='store_true', help='Decode a UTF-8 source file/blob instead of printing its JSON envelope')
    args = parser.parse_args()
    try:
        value = fetch(args.repository, args.resource)
        if args.text:
            sys.stdout.write(source_text(value))
        else:
            print(json.dumps(value, ensure_ascii=False, indent=2))
    except (ValueError, OSError, urllib.error.URLError) as exc:
        print('Forge evidence unavailable: ' + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
