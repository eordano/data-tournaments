"""bin/sandbox/bwrap_backend.py offline via a recording runner (bwrap/nix never invoked): request->jail mapping (egress refusal, secrets, flake_ref -> TOOLCHAIN, workspace pinning, result encoding). The jail itself is verified manually per scripts/lint/README.md."""
import pytest

from bin.sandbox import EgressPolicy, SandboxProfile, SandboxRunRequest, SecretRef
from bin.sandbox.bwrap_backend import BwrapSandboxBackend

class _RecordingRunner:
    def __init__(self, fail_on=()):
        self.calls = []
        self.fail_on = tuple(fail_on)

    def __call__(self, argv, env, timeout, cwd=None):
        self.calls.append((list(argv), dict(env), timeout, cwd))
        joined = " ".join(argv)
        for frag in self.fail_on:
            if frag in joined:
                return 1, f"boom: {frag}"
        if argv[:2] == ["nix", "build"]:
            return 0, "/nix/store/fake-lint-jail-toolchain\n"
        return 0, f"ran: {joined}"

def _profile(**over):
    base = dict(
        name="bwrap-test",
        backend="bwrap",
        egress=EgressPolicy(deny_all=True),
        read_only=True,
    )
    base.update(over)
    return SandboxProfile(**base)

def _backend(tmp_path, runner=None):
    return BwrapSandboxBackend(runner=runner or _RecordingRunner(), repo_root=tmp_path)

def _req(*commands, **profile):
    return SandboxRunRequest(profile=_profile(**profile), commands=commands)

def test_env_secrets_resolved_from_worker_env(tmp_path, monkeypatch):
    monkeypatch.setenv("API_KEY", "resolved-value")
    runner = _RecordingRunner()
    be = _backend(tmp_path, runner)
    req = _req("echo hi", secrets=(SecretRef(ref="secret://scope/api-key", exposure="env"),))
    result = be.run(req)
    assert result.ok
    argv, env, _, _ = runner.calls[-1]
    assert env["API_KEY"] == "resolved-value"
    assert "resolved-value" not in result.model_dump_json()

def test_env_secret_missing_raises(tmp_path, monkeypatch):
    monkeypatch.delenv("API_KEY", raising=False)
    be = _backend(tmp_path)
    req = _req("true", secrets=(SecretRef(ref="secret://scope/api-key", exposure="env"),))
    with pytest.raises(RuntimeError, match="API_KEY not present"):
        be.run(req)

def test_pin_failure_aborts_before_user_commands(tmp_path):
    runner = _RecordingRunner(fail_on=("git clone",))
    be = _backend(tmp_path, runner)
    req = _req("echo never", repo="/some/local/repo", base_commit="b" * 40)
    result = be.run(req)
    assert not result.ok
    assert result.error.startswith("workspace pin failed")
    assert all("echo never" not in c.command for c in result.commands)

def test_command_failure_is_encoded_not_raised(tmp_path):
    runner = _RecordingRunner(fail_on=("false-cmd",))
    be = _backend(tmp_path, runner)
    req = _req("false-cmd", "echo after")
    result = be.run(req)
    assert not result.ok
    assert result.error == ""
    assert [c.exit_code for c in result.commands] == [1, 0]

def test_infra_exception_becomes_error_result(tmp_path):
    def exploding(argv, env, timeout, cwd=None):
        raise OSError("cannot spawn")

    be = _backend(tmp_path, exploding)
    result = be.run(_req("true"))
    assert not result.ok
    assert "cannot spawn" in result.error
