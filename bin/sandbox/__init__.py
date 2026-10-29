"""Sandbox execution plane (docs/plans/unity-explorer-release-platform.md wave 5;
docs/research/sandbox-execution-options-2026.md): reproducible identity (flake_ref/lock
digest, repo commit), deny-by-default egress, secrets by NAME only
(``secret://scope/name``) resolved at the execution boundary, pluggable backends (fake,
E2B env-gated, microvm later)."""
from bin.sandbox.backend import (
    FakeSandboxBackend,
    SandboxBackend,
    SandboxRunRequest,
    SandboxRunResult,
    get_backend,
)
from bin.sandbox.profile import EgressPolicy, SandboxProfile, SecretRef
from bin.sandbox.report import preflight_evidence

__all__ = [
    "EgressPolicy",
    "FakeSandboxBackend",
    "SandboxBackend",
    "SandboxProfile",
    "SandboxRunRequest",
    "SandboxRunResult",
    "SecretRef",
    "get_backend",
    "preflight_evidence",
]
