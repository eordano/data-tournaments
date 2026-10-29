"""Execute the native supervisor against a failing local authentication fixture."""
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import pytest


@pytest.mark.parametrize('had_preferences', [True, False])
@pytest.mark.parametrize('failure', ['exit', 'expired'])
def test_auth_failure_restores_preferences_without_exposing_secrets(tmp_path, had_preferences, failure):
    ruby = os.environ.get('RUBY') or shutil.which('ruby')
    if not ruby:
        pytest.skip('Native supervisor verification requires Ruby')
    session = 'a' * 32
    root = tmp_path / 'workflows-clients' / session
    root.mkdir(parents=True)
    prefs_dir = tmp_path / 'Library/Application Support/Decentraland/Explorer'
    prefs_dir.mkdir(parents=True)
    prefs = prefs_dir / 'userdata_0.json'
    original = b'{"Strings":{"preserved":"original-account"}}'
    if had_preferences:
        prefs.write_bytes(original)
    fake = tmp_path / 'metaforge'
    data = {'Strings': {'Web3Authentication.Identity': json.dumps({'expiration': '2000-01-01T00:00:00Z', 'key': 'MUST-NOT-LEAK'})}, 'Bools': {}}
    fake.write_text('#!' + ruby + '\nFile.write(' + json.dumps(str(prefs)) + ',' + json.dumps(json.dumps(data)) + ')\nputs "MUST-NOT-LEAK"\nexit ' + ('1' if failure == 'exit' else '0') + '\n')
    fake.chmod(0o700)
    config = {'session_id': session, 'job_dir': str(root), 'binary': str(fake),
              'binary_sha256': hashlib.sha256(fake.read_bytes()).hexdigest(),
              'duration_seconds': 60, 'expires_at': 4102444800,
              'lock': str(tmp_path / 'pool.lock'),
              'args': ['--realm', 'https://dcl.one', '--base-domain', 'dcl.one'],
              'metaforge': {'binary': str(fake), 'account': 'worker-test'}}
    source = Path(__file__).parents[1].joinpath('bin/rig_native/client.rb').read_text()
    source = source.replace('Dir.home', json.dumps(str(tmp_path)))
    source = source.replace("other,status=Open3.capture2('/usr/bin/pgrep','-x','Explorer')", "other='';status=Struct.new(:exitstatus).new(1)")
    source = source.replace('CONFIG_BASE64', base64.b64encode(json.dumps(config).encode()).decode())
    result = subprocess.run([ruby, '-e', source], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    receipt = json.loads((root / 'result.json').read_text())
    assert receipt['state'] == 'failed'
    assert 'MetaForge' in receipt['error']
    assert 'MUST-NOT-LEAK' not in result.stdout + result.stderr + json.dumps(receipt)
    assert not (tmp_path / 'pool.lock').exists()
    assert not (root / 'prefs-before-login.json').exists()
    if had_preferences:
        assert prefs.read_bytes() == original
    else:
        assert not prefs.exists()
