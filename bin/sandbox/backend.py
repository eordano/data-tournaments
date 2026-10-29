"""Pluggable sandbox backends behind one interface; real backends pin (flake_ref,
base_commit), the fake one is deterministic and network-free on the same code path."""
from __future__ import annotations

import abc
import os

import pydantic

from bin.dbutil import now_iso
from bin.sandbox.profile import SandboxProfile


class SandboxRunRequest(pydantic.BaseModel):
    """One bounded execution inside a sandbox."""

    model_config = pydantic.ConfigDict(frozen=True)

    profile: SandboxProfile
    workorder_id: str = ""
    pack_digest: str = ""
    commands: tuple[str, ...] = ()
    acceptance_criteria: tuple[str, ...] = ()

class CommandResult(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(frozen=True)

    command: str
    exit_code: int
    output_tail: str = ""

class SandboxRunResult(pydantic.BaseModel):
    """Typed outcome. Failure is a VALID outcome — never massaged."""

    model_config = pydantic.ConfigDict(frozen=True)

    backend: str
    profile_digest: str
    workorder_id: str = ""
    pack_digest: str = ""
    started_at: str = ""
    finished_at: str = ""
    commands: tuple[CommandResult, ...] = ()
    artifacts: dict[str, str] = {}
    ok: bool = False
    error: str = ""

def env_secrets(profile: SandboxProfile) -> dict[str, str]:
    """exposure='env' secrets resolved from the worker environment by upper-snake name;
    a missing variable raises."""
    envs = {}
    for secret in profile.secrets:
        env_name = secret.ref.rsplit("/", 1)[-1].upper().replace("-", "_")
        value = os.environ.get(env_name)
        if value is None:
            raise RuntimeError(
                f"secret {secret.ref}: {env_name} not present in the "
                "worker environment at run time"
            )
        envs[env_name] = value
    return envs

def require_env_exposure(profile: SandboxProfile) -> None:
    for secret in profile.secrets:
        if secret.exposure != "env":
            raise RuntimeError(
                f"secret {secret.ref} requires exposure="
                f"{secret.exposure!r}, which needs the self-hosted "
                "egress proxy (microvm backend); refusing to degrade"
            )

def clone_url(repo: str) -> str:
    if repo.startswith("github.com:"):
        return "https://github.com/" + repo.split(":", 1)[1]
    return repo

class SandboxBackend(abc.ABC):
    """Interface every execution substrate implements."""

    name: str = "abstract"

    @abc.abstractmethod
    def run(self, request: SandboxRunRequest) -> SandboxRunResult:
        """Never raises for command failures (encoded in the result), only for
        infrastructure errors."""

    def _result(
        self,
        request: SandboxRunRequest,
        started: str,
        finished: str,
        results: list[CommandResult],
        error: str = "",
    ) -> SandboxRunResult:
        return SandboxRunResult(
            backend=self.name,
            profile_digest=request.profile.digest,
            workorder_id=request.workorder_id,
            pack_digest=request.pack_digest,
            started_at=started,
            finished_at=finished,
            commands=tuple(results),
            artifacts={},
            ok=(not error) and all(r.exit_code == 0 for r in results),
            error=error,
        )

class FakeSandboxBackend(SandboxBackend):
    """Deterministic backend: commands containing ``FAIL`` exit 1, output derives from
    command text + profile digest (timestamps pinnable via ``clock``)."""

    name = "fake"

    def __init__(self, clock=None):
        self._clock = clock or now_iso

    def run(self, request: SandboxRunRequest) -> SandboxRunResult:
        started = self._clock()
        results = []
        for cmd in request.commands:
            code = 1 if "FAIL" in cmd else 0
            results.append(
                CommandResult(
                    command=cmd,
                    exit_code=code,
                    output_tail=f"[fake:{request.profile.digest[:12]}] {cmd} -> {code}",
                )
            )
        return self._result(request, started, self._clock(), results)

_BACKENDS: dict[str, type[SandboxBackend]] = {"fake": FakeSandboxBackend}

def register_backend(name: str, cls: type[SandboxBackend]) -> None:
    _BACKENDS[name] = cls

def get_backend(name: str) -> SandboxBackend:
    """'e2b'/'microvm' register lazily when importable and configured; unknown or
    unconfigured names raise, never fall back."""
    if name == "e2b" and name not in _BACKENDS:
        try:  # pragma: no cover - exercised only with e2b installed
            from bin.sandbox.e2b_backend import E2BSandboxBackend

            register_backend("e2b", E2BSandboxBackend)
        except ImportError as e:
            raise RuntimeError(
                "e2b backend requested but not available: install the 'e2b' "
                "extra and set E2B_API_KEY"
            ) from e
    if name == "bwrap" and name not in _BACKENDS:
        from bin.sandbox.bwrap_backend import BwrapSandboxBackend

        register_backend("bwrap", BwrapSandboxBackend)
    if name not in _BACKENDS:
        raise RuntimeError(
            f"unknown sandbox backend {name!r}; available: {sorted(_BACKENDS)}"
        )
    return _BACKENDS[name]()
