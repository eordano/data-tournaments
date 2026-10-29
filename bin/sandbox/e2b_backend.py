"""E2B backend: managed Firecracker microVMs
(docs/research/sandbox-execution-options-2026.md pilot). Needs the
``e2b_code_interpreter`` (or ``e2b``) package AND E2B_API_KEY, else get_backend('e2b')
raises RuntimeError (never a weaker substrate). egress.deny_all -> internet off,
allow_domains -> allowed-domains list; only exposure='env' secrets resolve (worker env,
per-step), 'egress-proxy' raises.
"""
from __future__ import annotations

import os
import shlex

from bin.dbutil import now_iso
from bin.sandbox.backend import (
    CommandResult,
    SandboxBackend,
    SandboxRunRequest,
    SandboxRunResult,
    clone_url,
    env_secrets,
    require_env_exposure,
)

_OUTPUT_TAIL = 4000

class E2BSandboxBackend(SandboxBackend):
    name = "e2b"

    def __init__(self, sandbox_factory=None):
        """``sandbox_factory`` is injectable for tests; production resolves the SDK lazily and
        validates credentials."""
        if sandbox_factory is not None:
            self._factory = sandbox_factory
            return
        if not os.environ.get("E2B_API_KEY"):
            raise RuntimeError(
                "e2b backend requires E2B_API_KEY in the environment "
                "(never store it in profiles or work orders)"
            )
        try:
            from e2b_code_interpreter import Sandbox  # type: ignore
        except ImportError:
            try:
                from e2b import Sandbox  # type: ignore
            except ImportError as e:
                raise RuntimeError(
                    "e2b backend requires the 'e2b-code-interpreter' (or "
                    "'e2b') package; install it in the worker environment"
                ) from e
        self._factory = Sandbox

    def run(self, request: SandboxRunRequest) -> SandboxRunResult:
        profile = request.profile
        require_env_exposure(profile)
        envs = env_secrets(profile)
        kwargs: dict = {"envs": envs} if envs else {}
        if profile.egress.deny_all:
            kwargs["allow_internet_access"] = False
        elif profile.egress.allow_domains:
            kwargs["allowed_domains"] = list(profile.egress.allow_domains)

        started = now_iso()
        results: list[CommandResult] = []
        error = ""
        try:
            with self._factory.create(
                timeout=profile.timeout_seconds, **kwargs
            ) as sandbox:
                workdir = "/workspace"
                setup = []
                if profile.repo and profile.base_commit:
                    setup = [
                        f"git clone --quiet {shlex.quote(clone_url(profile.repo))} {workdir}",
                        f"git -C {workdir} checkout --quiet "
                        f"{shlex.quote(profile.base_commit)}",
                    ]
                for cmd in (*setup, *request.commands):
                    proc = sandbox.commands.run(
                        cmd, cwd=workdir, timeout=profile.timeout_seconds
                    )
                    out = (proc.stdout or "") + (proc.stderr or "")
                    results.append(
                        CommandResult(
                            command=cmd,
                            exit_code=proc.exit_code,
                            output_tail=out[-_OUTPUT_TAIL:],
                        )
                    )
                    if proc.exit_code != 0 and cmd in setup:
                        error = f"workspace pin failed: {cmd}"
                        break
        except Exception as e:
            error = error or f"{type(e).__name__}: {e}"
        return self._result(request, started, now_iso(), results, error)
