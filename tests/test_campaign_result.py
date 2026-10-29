"""Exercise the actual guest CLI against the host's report consumer."""

import subprocess
import sys
from pathlib import Path

import pytest

from bin import campaign_result, campaign_vm_agent


def run_helper(worktree, *args):
    return subprocess.run(
        [sys.executable, "-I", str(Path(campaign_result.__file__).resolve()), *args],
        cwd=worktree, capture_output=True, text=True,
    )


def test_guest_cli_roundtrips_quoted_unicode_evidence_through_host(tmp_path):
    reason = 'SceneFacade.cs:81 already guards fps <= 0; "zero" and é are covered.'
    result = run_helper(tmp_path, "refute", "--reason", reason)
    assert result.returncode == 0, result.stderr
    assert reason not in result.stdout
    report = tmp_path / campaign_result.RESULT_FILENAME
    assert campaign_vm_agent._take_refusal_result(report) == reason
    assert not report.exists()


@pytest.mark.parametrize("reason", ["", "  ", "a\nb", "a\x7fb", "é" * 241])
def test_invalid_evidence_creates_no_report(tmp_path, reason):
    result = run_helper(tmp_path, "refute", "--reason", reason)
    assert result.returncode == 2
    assert not (tmp_path / campaign_result.RESULT_FILENAME).exists()


def test_reason_limit_counts_utf8_bytes(tmp_path):
    result = run_helper(tmp_path, "refute", "--reason", "é" * 240)
    assert result.returncode == 0
    assert campaign_vm_agent._take_refusal_result(tmp_path / campaign_result.RESULT_FILENAME) == "é" * 240


@pytest.mark.parametrize("existing", ["file", "symlink", "directory"])
def test_helper_does_not_overwrite_existing_paths(tmp_path, existing):
    report = tmp_path / campaign_result.RESULT_FILENAME
    victim = tmp_path / "source.cs"
    victim.write_text("unchanged")
    if existing == "file":
        report.write_text("prior evidence")
    elif existing == "symlink":
        report.symlink_to(victim)
    else:
        report.mkdir()
    result = run_helper(tmp_path, "refute", "--reason", "new evidence")
    assert result.returncode == 2
    assert victim.read_text() == "unchanged"
    if existing == "file":
        assert report.read_text() == "prior evidence"


def test_caller_cannot_supply_a_success_status_or_destination(tmp_path):
    assert run_helper(tmp_path, "completed", "--reason", "evidence").returncode == 2
    assert run_helper(tmp_path, "refute", "--reason", "evidence", "--path", "source.cs").returncode == 2
    assert list(tmp_path.iterdir()) == []
