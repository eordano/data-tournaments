import hashlib

import pytest

from bin.export_loop_observations import observations


NOTE = ('[hermes note: this is the 3rd consecutive identical call to terminal with identical arguments returning the same result. '
        'Do not repeat it — change arguments, use a different tool, or proceed with what you have.]')


def test_extracts_only_complete_unquoted_early_diagnostics_once():
    raw = ('Tool output: ' + NOTE + '\n' + NOTE[:100] + '\n\x1b[33m' + NOTE + '\x1b[0m\n' + NOTE + '\n').encode()
    digest = hashlib.sha256(raw).hexdigest()
    rows = list(observations(raw, digest, 'work-1'))
    assert len(rows) == 1
    assert rows[0]['line_number'] == 3
    assert rows[0]['expected'] is None
    assert rows[0]['evidence_sha256'] == digest
    assert rows[0]['observation'] == 'Tool terminal has returned the same result for 3 consecutive calls with identical arguments.'
    assert 'change' not in rows[0]['observation']


def test_rejects_mismatched_transcript():
    with pytest.raises(ValueError, match='digest mismatch'):
        list(observations(NOTE.encode(), '0' * 64, 'work-1'))
