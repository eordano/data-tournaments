"""Credential-owning, read-only Forge access with per-organization visibility policy."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import urllib.error
import urllib.parse
import urllib.request
import os

GITHUB = 'https://api.github.com'
ANY_OWNER = None


def forge_origin():
    # Read at call time; the guest imports this module without the supervisor's environment.
    return (os.environ.get('FORGE_ORIGIN', '').strip() or 'https://forge.example.com').rstrip('/')


def allowed_owners():
    return ('decentraland', os.environ.get('FORGE_PRIVATE_OWNER', '').strip() or 'agents')
MAX_BYTES = 8 * 1024 * 1024
RESOURCE = re.compile(r'(?:issues(?:/[1-9][0-9]*(?:/comments)?)?|pulls(?:/[1-9][0-9]*(?:/(?:files|commits))?)?|branches|commits(?:/[a-zA-Z0-9_-]+)?|git/(?:trees|blobs)/[a-fA-F0-9]{40}|contents(?:/[^?]*)?)')


class Denied(ValueError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise Denied('Upstream redirects are forbidden')


def parse_path(path, owners=()):
    """Validate a read path. ``owners`` defaults to the relay's allowlist; ANY_OWNER skips it
    (the guest's pre-check: the relay is the boundary that enforces owners)."""
    parsed = urllib.parse.urlsplit(path)
    if parsed.scheme or parsed.netloc or parsed.fragment or '%' in parsed.path or '\\' in parsed.path:
        raise Denied('Invalid repository path')
    match = re.fullmatch(r'/api/v1/repos/([A-Za-z0-9_][A-Za-z0-9_.-]*)/([A-Za-z0-9_][A-Za-z0-9_.-]*)(?:/(.*))?', parsed.path)
    if owners == ():
        owners = allowed_owners()
    if not match or (owners is not ANY_OWNER and match.group(1) not in owners):
        raise Denied('Repository is outside the allowed organizations')
    if any(p in ('.', '..', '') for p in parsed.path[1:].split('/')):
        raise Denied('Invalid repository path: empty or dot segments are forbidden')
    owner, repo, resource = match.groups()
    if resource and not RESOURCE.fullmatch(resource):
        raise Denied('Repository operation is not an allowed read')
    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
    if len(query) > 8 or len({k for k, _ in query}) != len(query):
        raise Denied('Invalid read query')
    for key, value in query:
        if key not in {'page', 'limit', 'state', 'sort', 'direction', 'ref', 'sha', 'recursive'} or len(value) > 200:
            raise Denied('Unsupported read query')
        if key in {'page', 'limit'} and (not value.isdecimal() or not 1 <= int(value) <= (100 if key == 'limit' else 10000)):
            raise Denied('Invalid pagination')
    return owner, repo, parsed.path + ('?' + urllib.parse.urlencode(query) if query else '')


class Relay:
    def __init__(self, token):
        self.token = token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def get(self, url, *, authenticated=False):
        headers = {'Accept': 'application/json', 'User-Agent': 'workflows-scoped-forge-reader'}
        if authenticated:
            if not url.startswith(forge_origin() + '/api/v1/repos/'):
                raise Denied('Credentials may only reach Forge repository reads')
            headers['Authorization'] = 'token ' + self.token
        with self.opener.open(urllib.request.Request(url, headers=headers, method='GET'), timeout=15) as response:
            body = response.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            raise Denied('Upstream response exceeds 8 MiB')
        return json.loads(body)

    def verify_public(self, name):
        try:
            upstream = self.get(GITHUB + '/repos/' + name)
        except urllib.error.HTTPError as error:
            # The anonymous REST quota is only 60/hour. A fresh, anonymous
            # Git advertisement also proves public read access, without using
            # credentials that could accidentally authorize private repos.
            if error.code not in (403, 429) or error.headers.get('X-RateLimit-Remaining') != '0':
                raise
            request = urllib.request.Request(
                'https://github.com/' + name + '.git/info/refs?service=git-upload-pack',
                headers={'User-Agent': 'workflows-scoped-forge-reader', 'Cache-Control': 'no-cache'})
            prefix = b'001e# service=git-upload-pack\n0000'
            with self.opener.open(request, timeout=15) as response:
                if (response.status != 200
                        or response.headers.get('Content-Type') != 'application/x-git-upload-pack-advertisement'
                        or response.read(len(prefix)) != prefix):
                    raise Denied('Anonymous Git read could not be verified')
            return
        if not isinstance(upstream, dict) or upstream.get('full_name') != name or upstream.get('private') is not False or upstream.get('visibility') != 'public':
            raise Denied('Public GitHub upstream could not be verified')

    def read(self, path):
        owner, repo, canonical = parse_path(path)
        name = owner + '/' + repo
        # Every request rechecks public GitHub visibility without credentials.
        # No positive cache can keep a newly private upstream readable.
        if owner == 'decentraland':
            self.verify_public(name)
            mirror = self.get(forge_origin() + '/api/v1/repos/' + name, authenticated=True)
            if (not isinstance(mirror, dict) or mirror.get('full_name') != name or mirror.get('mirror') is not True
                    or mirror.get('original_url') not in {'https://github.com/' + name, 'https://github.com/' + name + '.git'}):
                raise Denied('Forge repository is not the verified GitHub mirror')
        return self.get(forge_origin() + canonical, authenticated=True)


def handler_for(relay):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            try:
                body = json.dumps(relay.read(self.path), ensure_ascii=False).encode()
                status = 200
            except (Denied, ValueError):
                status, body = 403, b'{"error":"Repository read denied by organization or visibility policy"}'
            except urllib.error.HTTPError as error:
                status = 404 if error.code == 404 else 503
                body = (b'{"error":"Repository or resource not found"}' if status == 404 else
                        b'{"error":"Repository visibility or upstream availability could not be verified"}')
            except (OSError, urllib.error.URLError):
                status, body = 503, b'{"error":"Repository visibility or upstream availability could not be verified"}'
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_HEAD(self):
            self.send_error(405, 'Only GET repository reads are supported')

        do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD

        def log_message(self, *args):
            pass  # Do not retain credentials, query strings, or private evidence.
    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--token-file', required=True)
    parser.add_argument('--port', type=int, default=18448)
    args = parser.parse_args()
    token = Path(args.token_file).read_text().strip()
    if not re.fullmatch('[0-9a-f]{40}', token):
        raise ValueError('Invalid scoped Forge token')
    ThreadingHTTPServer(('127.0.0.1', args.port), handler_for(Relay(token))).serve_forever()


if __name__ == '__main__':
    main()
