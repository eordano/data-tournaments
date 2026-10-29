"""Bounded, read-only Lore/Umbrella source export. No credentials in the catalog."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import tomllib
from datetime import datetime, timezone
from urllib.parse import urlsplit, unquote

MAX_CONTENT = 18000


def catalog_path():
    return Path(os.environ.get('DATA_TOURNAMENTS_SOURCE_CATALOG', '/var/lib/data-tournaments-sources/catalog.json'))


def load():
    try:
        result = json.loads(catalog_path().read_text())
        if result.get('schema') != 1:
            raise ValueError('Unsupported source catalog')
        return result
    except FileNotFoundError:
        return {'schema': 1, 'entries': [], 'errors': ['Source catalog has not been collected yet'], 'collected_at': None}


def selected(identifier):
    snapshot = load()
    entry = next((e for e in snapshot['entries'] if e['id'] == identifier), None)
    if not entry:
        raise ValueError('That source is no longer available; refresh the source picker')
    return {**entry, 'collected_at': snapshot['collected_at']}


def entry(provider, kind, key, name, locator, content, **metadata):
    content = str(content)
    truncated = len(content) > MAX_CONTENT
    content = content[:MAX_CONTENT]
    return dict(id=hashlib.sha256(f'{provider}:{kind}:{key}'.encode()).hexdigest()[:24],
                provider=provider, kind=kind, name=name[:180], locator=locator, content=content,
                digest=hashlib.sha256(content.encode()).hexdigest(), truncated=truncated, **metadata)


def _origin(name, default):
    return (os.environ.get(name, '').strip() or default).rstrip('/')


def query(url, sql, psql, socket_dirs=()):
    parts = urlsplit(url)
    # Only the two local clusters owned by these stacks may be queried.
    host = unquote(parts.hostname or '')
    if host not in ('127.0.0.1', 'localhost', *socket_dirs) or parts.port not in (5433, 5434):
        raise ValueError('Source database is outside the Lore/Umbrella clusters')
    env = {**os.environ, 'PGHOST': host, 'PGPORT': str(parts.port),
           'PGUSER': unquote(parts.username or ''), 'PGPASSWORD': unquote(parts.password or ''),
           'PGDATABASE': unquote(parts.path.lstrip('/')), 'PGCONNECT_TIMEOUT': '3',
           'PGOPTIONS': '-c default_transaction_read_only=on -c statement_timeout=5000'}
    result = subprocess.run([psql, '-X', '-qAt', '-v', 'ON_ERROR_STOP=1', '-c',
                             'SELECT row_to_json(source_row) FROM ('+sql+') source_row'],
                            env=env, capture_output=True, text=True, timeout=10)
    if result.returncode:
        raise ValueError('Source database query failed')
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def build(lore, umbrella, skills, psql):
    result = {'schema': 1, 'collected_at': datetime.now(timezone.utc).isoformat(), 'entries': [], 'errors': []}
    entries = result['entries']
    def collect(label, operation):
        try:
            entries.extend(operation())
        except Exception as exc:
            # Database/process errors can contain DSNs; expose only a safe summary.
            result['errors'].append(f'{label} unavailable ({type(exc).__name__})')
    forge = _origin('FORGE_ORIGIN', 'https://forge.example.com')
    lore_site = _origin('LORE_ORIGIN', 'https://lore.example.com')
    config = tomllib.loads((lore/'lorebook/lorebook.toml').read_text())
    def rows(section, sql):
        return query(config[section]['url'], sql, psql, (str(lore/'data/run'), str(umbrella/'data/run')))
    collect('Forge repositories', lambda: [entry('Lore · Forge', 'repository', r['id'], r['repo'],
        forge+'/'+r['repo']+'.git',
        f"Repository: {r['repo']}\nDefault branch: {r['default_branch']}\n{r['description'] or ''}\nMirrored repository: {r['is_mirror']}")
        for r in rows('forgejo', "SELECT id, owner_name || '/' || name AS repo, description, default_branch, is_mirror FROM repository WHERE NOT is_archived ORDER BY owner_name,name LIMIT 2000")])
    collect('Forge issues', lambda: [entry('Lore · Forge', 'issues', r['id'], f"{r['repo']} #{r['number']} · {r['title']}",
        f"{forge}/{r['repo']}/issues/{r['number']}", r['content'] or r['title'])
        for r in rows('forgejo', 'SELECT i.id,i.index AS number,i.name AS title,i.content,r.owner_name || \'/\' || r.name AS repo FROM issue i JOIN repository r ON r.id=i.repo_id WHERE NOT i.is_closed AND NOT i.is_pull ORDER BY i.updated_unix DESC LIMIT 500')])
    collect('Sentry bugs', lambda: [entry('Lore · Sentry', 'bugs', r['id'], f"{r['project']} · {r['title']}",
        f"{lore_site}/sentry/issue/{r['id']}", json.dumps(r, ensure_ascii=False, default=str))
        for r in rows('sentry', "SELECT i.id,i.title,i.culprit,i.level,i.status,i.event_count,i.user_count,i.last_seen,p.slug AS project FROM sentry.issues i LEFT JOIN sentry.projects p ON p.id=i.project_id WHERE i.status='unresolved' ORDER BY i.last_seen DESC LIMIT 200")])
    collect('Situations', lambda: [entry('Lore · Situations', 'planning', r['id'], r['title'],
        f"{lore_site}/situations/{r['category']}/{r['id']}",
        f"Current status: {r['effective_status']}\n\n{r['index_md'] or ''}")
        for r in rows('situations', "SELECT s.id,s.title,s.category,s.index_md,e.effective_status FROM situations s LEFT JOIN situation_effective_status e ON e.situation_id=s.id WHERE NOT s.archived AND NOT COALESCE(e.dismissed,false) ORDER BY s.updated_at DESC LIMIT 500")])
    collect('Community feedback', lambda: [entry('Umbrella · Forum', 'feedback', r['id'], r['title'] or 'Forum feedback',
        f"https://forum.decentraland.org/t/{r['topic_id']}/{r['post_number']}", r['raw'] or '')
        for r in rows('discourse', 'SELECT p.id,p.topic_id,p.post_number,p.raw,t.title FROM posts p JOIN topics t ON t.id=p.topic_id WHERE NOT p.hidden AND p.deleted_at IS NULL ORDER BY p.created_at DESC LIMIT 150')])
    def documents(root, provider):
        paths = [root/'README.md'] + sorted((root/'docs').rglob('*.md'))
        for path in paths:
            if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()) or not path.is_file() or path.stat().st_size > 150000:
                continue
            content = path.read_text()
            name = next((line.lstrip('# ').strip() for line in content.splitlines() if line.startswith('# ')), path.stem)
            yield entry(provider, 'environment', str(path.relative_to(root)), name, str(path), content)
    collect('Lore documentation', lambda: list(documents(lore, 'Lore · Environment')))
    collect('Umbrella documentation', lambda: list(documents(umbrella, 'Umbrella · Environment')))
    def skill_entries():
        roots = (skills.resolve(), (umbrella.parent/'rig/skills').resolve())
        for path in sorted(skills.glob('*/SKILL.md')):
            if not any(path.resolve().is_relative_to(root) for root in roots) or path.stat().st_size > 150000:
                continue
            yield entry('Lore/Umbrella · Skills', 'skill', path.parent.name, path.parent.name, str(path), path.read_text())
    collect('Skills', lambda: list(skill_entries()))
    for root, provider in ((lore, 'Lore'), (umbrella, 'Umbrella')):
        readme = root/'README.md'
        if readme.is_file():
            entries.append(entry(provider+' · Workspace', 'repository', str(root), provider+' workspace', str(root), readme.read_text()))
        path = root/'CLAUDE.md'
        if path.is_file():
            entries.append(entry(provider+' · Agent instructions', 'agent', str(path), provider+' agent instructions', str(path), path.read_text()))
    entries.sort(key=lambda e: (e['provider'], e['name']))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--lore', type=Path, required=True)
    parser.add_argument('--umbrella', type=Path, required=True)
    parser.add_argument('--skills', type=Path, required=True)
    parser.add_argument('--psql', default='psql')
    parser.add_argument('--output', type=Path, default=catalog_path())
    args = parser.parse_args()
    snapshot = build(args.lore, args.umbrella, args.skills, args.psql)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=args.output.parent, prefix='.catalog-')
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(snapshot, stream, ensure_ascii=False)
        os.chmod(temporary, 0o640)
        os.replace(temporary, args.output)
    finally:
        Path(temporary).unlink(missing_ok=True)
    print(json.dumps({'entries': len(snapshot['entries']), 'errors': snapshot['errors']}))


if __name__ == '__main__':
    main()
