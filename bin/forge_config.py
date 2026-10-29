"""Operator-specific Forge and public-site identity, read from the environment at call time.

``FORGE_ORIGIN``         HTTPS origin of the Forgejo instance that mirrors public upstreams
                         (default ``https://forge.example.com``).
``FORGE_SSH_USER``       SSH user the publisher pushes as (default ``git``).
``FORGE_PRIVATE_OWNER``  Forge organization holding the private working forks
                         (default ``agents``).
``DT_PUBLIC_URL``        Public base URL of this workflows UI, linked from pull requests
                         (default ``https://$PHX_HOST``, else ``https://workflows.example.com``).
"""
import os
from urllib.parse import urlsplit


def origin() -> str:
    return (os.environ.get('FORGE_ORIGIN', '').strip() or 'https://forge.example.com').rstrip('/')


def host() -> str:
    return urlsplit(origin()).hostname or ''


def ssh_user() -> str:
    return os.environ.get('FORGE_SSH_USER', '').strip() or 'git'


def private_owner() -> str:
    return os.environ.get('FORGE_PRIVATE_OWNER', '').strip() or 'agents'


def public_url() -> str:
    explicit = os.environ.get('DT_PUBLIC_URL', '').strip()
    if explicit:
        return explicit.rstrip('/')
    host = os.environ.get('PHX_HOST', '').strip()
    return 'https://' + host if host else 'https://workflows.example.com'
