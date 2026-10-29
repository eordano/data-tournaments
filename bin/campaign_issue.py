"""Read Unity issue evidence through the supervisor's fixed Forge relay."""
import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

RELAY = "http://10.0.2.100:18446/api/v1/repos/decentraland/unity-explorer/issues/"
MAX_BYTES = 2 * 1024 * 1024


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("Forge relay redirects are forbidden")


def _is_issue_url(url, number):
    # The relay is the trusted Forge mirror; its host is the operator's, the path is fixed.
    if not isinstance(url, str):
        return False
    parts = urllib.parse.urlsplit(url)
    return (parts.scheme == "https" and bool(parts.hostname) and not parts.query and not parts.fragment
            and parts.username is None and parts.path == "/decentraland/unity-explorer/issues/" + number)


def fetch(number, *, comments=False):
    if not isinstance(number, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", number):
        raise ValueError("Issue number must be a positive integer")
    url = RELAY + number + ("/comments" if comments else "")
    request = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    # Never inherit proxy settings or follow redirects to another resource.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=30) as response:
        body = response.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError("Forge response exceeds 2 MiB")
    result = json.loads(body)
    if comments:
        if not isinstance(result, list) or not all(isinstance(item, dict) for item in result):
            raise ValueError("Invalid Forge comments response")
    elif (not isinstance(result, dict) or result.get("number") != int(number)
          or not _is_issue_url(result.get("html_url"), number)):
        raise ValueError("Forge issue identity does not match the request")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("number")
    parser.add_argument("--comments", action="store_true")
    args = parser.parse_args()
    try:
        print(json.dumps(fetch(args.number, comments=args.comments), ensure_ascii=False, indent=2))
    except (ValueError, OSError, urllib.error.URLError) as exc:
        print("Forge evidence unavailable: " + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
