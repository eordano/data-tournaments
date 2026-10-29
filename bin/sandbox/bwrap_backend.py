"""bwrap backend: trusted-tier offline jail via scripts/lint/lint-jail.sh ``exec``
(read-only repo and /nix, no network namespace, loopback up, per-run workspace under
.lint-jail-cache/runs/). Weaker isolation than e2b/microvm (shared kernel, host /nix
and /etc visible), so UNTRUSTED code keeps using those. profile.flake_ref is
``nix build``-ed and passed as TOOLCHAIN (must expose bin/, e.g.
``path:scripts/lint#toolchain``; empty = jail default). Egress requests
(deny_all=False) are refused, not degraded. Only exposure='env' secrets resolve (worker
env); 'egress-proxy' raises. repo + base_commit are pinned by a host-side clone +
checkout (paths or URLs).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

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
_REPO_ROOT = Path(__file__).resolve().parents[2]

def _subprocess_runner(argv, env, timeout, cwd=None):
    proc = subprocess.run(
        argv,
        env=env,
        timeout=timeout,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    )
    return proc.returncode, proc.stdout or ""

class BwrapSandboxBackend(SandboxBackend):
    name = "bwrap"

    def __init__(self, runner=None, repo_root=None):
        """``runner(argv, env, timeout, cwd) -> (exit_code, output)`` is injectable for tests;
        production validates platform and jail script."""
        self._root = Path(repo_root) if repo_root else _REPO_ROOT
        self._jail = self._root / "scripts" / "lint" / "lint-jail.sh"
        if runner is not None:
            self._runner = runner
            return
        if not sys.platform.startswith("linux"):
            raise RuntimeError(
                "bwrap backend requires Linux user namespaces; use the "
                "e2b or microvm backend on this platform"
            )
        if not self._jail.is_file():
            raise RuntimeError(f"bwrap backend requires {self._jail}")
        self._runner = _subprocess_runner

    def _toolchain_env(self, flake_ref: str) -> dict:
        env = dict(os.environ)
        if flake_ref:
            code, out = self._runner(
                ["nix", "build", "--no-link", "--print-out-paths", flake_ref],
                env,
                600,
                None,
            )
            if code != 0 or not out.strip():
                raise RuntimeError(
                    f"bwrap backend: nix build of flake_ref {flake_ref!r} "
                    f"failed: {out[-_OUTPUT_TAIL:]}"
                )
            env["TOOLCHAIN"] = out.strip().splitlines()[-1]
        return env

    def run(self, request: SandboxRunRequest) -> SandboxRunResult:
        profile = request.profile
        if not profile.egress.deny_all:
            raise RuntimeError(
                "bwrap backend is offline-only (unshared netns); profile "
                f"{profile.name!r} requests egress — use the e2b or microvm "
                "backend instead of degrading the policy"
            )
        require_env_exposure(profile)
        env = self._toolchain_env(profile.flake_ref)
        env.update(env_secrets(profile))

        runs_dir = self._root / ".lint-jail-cache" / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        workspace = tempfile.mkdtemp(prefix="run.", dir=runs_dir)

        started = now_iso()
        results: list[CommandResult] = []
        error = ""
        try:
            setup = []
            if profile.repo and profile.base_commit:
                setup = [
                    ["git", "clone", "--quiet", clone_url(profile.repo), workspace],
                    ["git", "-C", workspace, "checkout", "--quiet",
                     profile.base_commit],
                ]
            for argv in setup:
                code, out = self._runner(
                    argv, env, profile.timeout_seconds, None
                )
                results.append(
                    CommandResult(
                        command=" ".join(argv),
                        exit_code=code,
                        output_tail=out[-_OUTPUT_TAIL:],
                    )
                )
                if code != 0:
                    error = f"workspace pin failed: {' '.join(argv)}"
                    break
            if not error:
                for cmd in request.commands:
                    code, out = self._runner(
                        [str(self._jail), "exec", workspace, "bash", "-c", cmd],
                        env,
                        profile.timeout_seconds,
                        str(self._root),
                    )
                    results.append(
                        CommandResult(
                            command=cmd,
                            exit_code=code,
                            output_tail=out[-_OUTPUT_TAIL:],
                        )
                    )
        except Exception as e:
            error = error or f"{type(e).__name__}: {e}"
        finally:
            shutil.rmtree(workspace, ignore_errors=True)
        return self._result(request, started, now_iso(), results, error)
