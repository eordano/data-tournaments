import subprocess
import pytest
from bin.pr_replay_fixture import reference_controls


def test_controls_keep_original_production_and_identical_hidden_test(tmp_path):
    def git(*args):
        return subprocess.check_output(['git', '-C', str(tmp_path), *args]).decode().strip()
    git('init', '-q')
    git('config', 'user.name', 'test')
    git('config', 'user.email', 'test@localhost')
    (tmp_path/'code.cs').write_text('buggy')
    git('add', '.');git('commit', '-qm', 'baseline');base=git('rev-parse', 'HEAD')
    (tmp_path/'code.cs').write_text('fixed')
    (tmp_path/'Tests').mkdir();(tmp_path/'Tests/Regression.cs').write_text('historical test')
    git('add', '.');git('commit', '-qm', 'reference');reference=git('rev-parse', 'HEAD')
    result=reference_controls(tmp_path, base, reference, ['Tests/Regression.cs'])
    assert git('show', result['trees']['baseline']+':code.cs') == 'buggy'
    assert git('show', result['trees']['reference']+':code.cs') == 'fixed'
    for tree in result['trees'].values():
        assert git('show', tree+':Tests/Regression.cs') == 'historical test'
    assert not result['training_eligible']
    with pytest.raises(ValueError):
        reference_controls(tmp_path, base, reference, ['code.cs'])
