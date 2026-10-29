"""bin/sandbox/e2b_backend.py offline via a fake sandbox factory: mapping logic (egress, secrets, pinning, failure encoding), not the vendor API."""
from __future__ import annotations


from bin.sandbox.backend import SandboxRunRequest
from bin.sandbox.e2b_backend import E2BSandboxBackend
from bin.sandbox.profile import EgressPolicy, SandboxProfile, SecretRef

class _FakeProc:
    def __init__(self, exit_code=0, stdout="ok", stderr=""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr

class _FakeSandbox:
    """Records commands; scripted exit codes via 'FAIL' marker."""

    last_create_kwargs: dict = {}
    ran_commands: list = []

    def __init__(self):
        self.commands = self

    @classmethod
    def create(cls, timeout=None, **kwargs):
        cls.last_create_kwargs = {"timeout": timeout, **kwargs}
        cls.ran_commands = []
        return cls()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, cmd, cwd=None, timeout=None):
        type(self).ran_commands.append(cmd)
        return _FakeProc(exit_code=1 if "FAIL" in cmd else 0, stdout=f"ran {cmd}")

def _profile(**over):
    base = dict(
        name="preflight",
        backend="e2b",
        repo="github.com:decentraland/unity-explorer",
        base_commit="a" * 40,
        read_only=True,
        egress=EgressPolicy(deny_all=True),
    )
    base.update(over)
    return SandboxProfile(**base)

def _backend():
    return E2BSandboxBackend(sandbox_factory=_FakeSandbox)

def _run(*commands, factory=_FakeSandbox, **profile):
    be = E2BSandboxBackend(sandbox_factory=factory)
    return be.run(SandboxRunRequest(profile=_profile(**profile), commands=commands))

def test_pin_failure_aborts_before_user_commands():
    class _PinFailSandbox(_FakeSandbox):
        def run(self, cmd, cwd=None, timeout=None):
            type(self).ran_commands.append(cmd)
            code = 1 if cmd.startswith("git clone") else 0
            return _FakeProc(exit_code=code)

    result = _run("must not run", factory=_PinFailSandbox)
    assert result.ok is False
    assert "workspace pin failed" in result.error
    assert "must not run" not in _PinFailSandbox.ran_commands

def test_command_failure_is_encoded_not_raised():
    result = _run("FAIL: boom")
    assert result.ok is False
    assert result.error == ""
    assert result.commands[-1].exit_code == 1

def test_infra_exception_becomes_error_result():
    class _ExplodingSandbox(_FakeSandbox):
        @classmethod
        def create(cls, timeout=None, **kwargs):
            raise ConnectionError("e2b api unreachable")

    result = _run("x", factory=_ExplodingSandbox)
    assert result.ok is False
    assert "e2b api unreachable" in result.error

def test_no_secret_value_in_result(monkeypatch):
    monkeypatch.setenv("API_KEY", "super-secret-value")
    result = _run(
        "echo hi", secrets=(SecretRef(ref="secret://unity-cloud/api-key", exposure="env"),)
    )
    assert "super-secret-value" not in result.model_dump_json()
