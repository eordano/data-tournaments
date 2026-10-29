"""Bounded agent-authored investigation artifacts; validity is not review approval."""
import json
import os
import stat
from pathlib import Path

FILENAME = '.data-tournaments-investigation-v1.json'
MAX_BYTES = 32768
FIELDS = {'summary', 'evidence', 'checks', 'unresolved', 'owner'}


def take(worktree):
    path = Path(worktree) / FILENAME
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ValueError('Investigation report missing or unreadable') from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
            raise ValueError('Investigation report must be a bounded regular file')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError('Investigation report exceeds byte limit')
        try:
            report = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise ValueError('Investigation report is not valid JSON') from exc
        if not isinstance(report, dict) or set(report) != FIELDS:
            raise ValueError('Investigation report requires summary, evidence, checks, unresolved and owner')
        def text(value):
            return isinstance(value, str) and bool(value.strip()) and len(value) <= 4000
        if not text(report['summary']) or not text(report['owner']):
            raise ValueError('Investigation summary and owner must be nonempty bounded text')
        for field in ('evidence', 'checks', 'unresolved'):
            values = report[field]
            if not isinstance(values, list) or not 1 <= len(values) <= 20 or not all(text(v) for v in values):
                raise ValueError('Investigation '+field+' must list evidence, results or explicit limitations')
            if len(set(v.strip() for v in values)) != len(values):
                raise ValueError('Investigation '+field+' contains duplicated entries')
        return report
    finally:
        os.close(fd)
        path.unlink(missing_ok=True)


def publish(report, digest):
    """Expose the structured finding to the UI, never its private VM transcript."""
    import hashlib
    import re
    from bin import campaign_vm_agent, dbutil
    if not isinstance(report, dict) or set(report) != FIELDS:
        raise ValueError('Only structured investigation reports can be published')
    raw = json.dumps(report, ensure_ascii=False, sort_keys=True).encode('utf-8')
    if len(raw) > MAX_BYTES or not re.fullmatch('[0-9a-f]{64}', digest) or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('Investigation report digest does not match')
    fd = campaign_vm_agent._open_directory_chain(dbutil.data_home(), ('investigation-reports',), create=True, mode=0o750)
    try:
        campaign_vm_agent._atomic_write_at(fd, digest+'.json', raw, immutable=True, mode=0o640)
    finally:
        os.close(fd)
