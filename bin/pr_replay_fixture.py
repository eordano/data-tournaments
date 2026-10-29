"""Construct auditable historical verification trees without changing production code."""
import hashlib
import json
import os
from pathlib import PurePosixPath
import re
import subprocess
import tempfile


def reference_controls(repo, base, reference, test_paths, package_locations=None):
    if not all(re.fullmatch('[a-f0-9]{40}', sha) for sha in (base, reference)):
        raise ValueError('Exact commit IDs required')
    if not test_paths or len(set(test_paths)) != len(test_paths):
        raise ValueError('Unique withheld test paths required')
    for name in test_paths:
        path = PurePosixPath(name)
        if path.is_absolute() or '..' in path.parts or '\\' in name or 'Tests' not in path.parts or not name.endswith(('.cs', '.cs.meta', '.asmdef', '.asmdef.meta', '.asmref', '.asmref.meta')):
            raise ValueError('Withheld fixture may change only test files')
    locations = package_locations or {}
    if any(not re.fullmatch('[a-z0-9_.-]+', name) or not uri.startswith('file:') for name, uri in locations.items()):
        raise ValueError('Dependency overlays must identify local package locations')
    def git(*args, data=None, env=None):
        return subprocess.check_output(['git', '-c', 'safe.directory='+str(repo), '-c', 'core.hooksPath=/dev/null', '-C', str(repo), *args],
                                       input=data, env=env, timeout=120)
    git('merge-base', '--is-ancestor', base, reference)
    patch = git('diff', '--binary', '--no-ext-diff', '--no-textconv', base, reference, '--', *test_paths)
    if not patch:
        raise ValueError('Reference must introduce regression tests')
    test_hashes = {name: hashlib.sha256(git('show', reference+':'+name)).hexdigest() for name in test_paths}
    trees = {}
    with tempfile.TemporaryDirectory() as temporary:
        env = {**os.environ, 'GIT_INDEX_FILE': temporary+'/index'}
        for role, source in (('baseline', base), ('reference', reference)):
            git('read-tree', source, env=env)
            if role == 'baseline':
                git('apply', '--cached', '-', data=patch, env=env)
            for path in ('Explorer/Packages/manifest.json', 'Explorer/Packages/packages-lock.json'):
                if not locations:
                    continue
                doc = json.loads(git('show', source+':'+path))
                for name, uri in locations.items():
                    if name not in doc['dependencies']:
                        raise ValueError('Overlay package is not in the historical dependency graph')
                    if path.endswith('/manifest.json'):
                        doc['dependencies'][name] = uri
                    else:
                        doc['dependencies'][name].update(source='local', version=uri)
                        doc['dependencies'][name].pop('hash', None)
                raw = (json.dumps(doc, indent=2)+'\n').encode()
                blob = git('hash-object', '-w', '--stdin', data=raw).decode().strip()
                git('update-index', '--add', '--cacheinfo', '100644', blob, path, env=env)
            tree = git('write-tree', env=env).decode().strip()
            allowed = set(test_paths) if role == 'baseline' else set()
            if locations:
                allowed.update(('Explorer/Packages/manifest.json', 'Explorer/Packages/packages-lock.json'))
            changed = set(git('diff', '--name-only', source, tree).decode().splitlines())
            if not changed <= allowed:
                raise ValueError('Verification fixture changed production code')
            for name, digest in test_hashes.items():
                if hashlib.sha256(git('show', tree+':'+name)).hexdigest() != digest:
                    raise ValueError('Withheld regression tests differ between controls')
            trees[role] = tree
    return {'base_sha': base, 'reference_sha': reference, 'trees': trees,
            'test_files_sha256': test_hashes, 'test_patch_sha256': hashlib.sha256(patch).hexdigest(),
            'local_package_locations': locations, 'training_eligible': False}
