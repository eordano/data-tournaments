"""Shipping layer: PR creation, CI tracking, UCB build tracking, canary / rollback
contracts, release manifest. temporalio-FREE (activities.py wraps it).

All HTTP goes through an injectable ``transport(method, url, payload) -> parsed JSON``;
tests inject fakes from tests/fixtures/shipping/*.json; production uses urllib against
api.github.com / build-api.cloud.unity3d.com. When the credential env var is ABSENT,
construction raises RuntimeError naming the variable; API failures become typed
results/exceptions, never fake success. Config names the ENV VAR (``token_env`` /
``api_key_env``); the secret value never appears in configs, results, manifests, or logs.

Pushing branches is NOT implemented here (it lives with sandbox execution); this module
starts once a branch exists on the remote. push, PR-create and promote are SEPARATE
approvable actions consumed by the approvals layer:

    ACTION_SCOPES = {"push": "ship:push:*", "pr": "ship:pr:*", "promote": "ship:promote:*"}
"""
from __future__ import annotations

import hashlib
import json
import os
import urllib.request
from collections.abc import Callable
from typing import Any

from bin.dbutil import now_iso

GITHUB_API_ROOT = "https://api.github.com"
UCB_API_ROOT = "https://build-api.cloud.unity3d.com/api/v1"

ACTION_SCOPES = {
    "push": "ship:push:*",
    "pr": "ship:pr:*",
    "promote": "ship:promote:*",
}

MANIFEST_SCHEMA_VERSION = 1

Transport = Callable[..., Any]

class ShippingPayloadError(ValueError):
    """Remote API payload has an unexpected shape; never mapped to a fake success."""

def _urllib_transport(headers: dict) -> Transport:
    """Live urllib transport; ``headers`` carries auth and is never logged or returned."""

    def transport(method: str, url: str, payload: dict | None = None):
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={"Content-Type": "application/json", **headers},
        )
        with urllib.request.urlopen(req, timeout=30.0) as resp:
            body = resp.read().decode("utf-8")
        return json.loads(body) if body.strip() else {}

    return transport

def _env_transport(env_var: str, who: str, noun: str, headers: Callable[[str], dict]) -> Transport:
    secret = os.environ.get(env_var, "")
    if not secret:
        raise RuntimeError(
            f"{who} requires the {env_var} env var (the value is never stored in "
            f"configs or results); refusing to construct an unauthenticated {noun}"
        )
    return _urllib_transport(headers(secret))

class GitHubShipper:
    """PR upsert + CI status via GitHub REST v3. ``transport=None`` requires the env var named by ``token_env`` (default GITHUB_TOKEN), RuntimeError when absent. Pushing is not this class's job (scope ``ship:push:*``; PRs are ``ship:pr:*``)."""

    def __init__(
        self,
        transport: Transport | None = None,
        *,
        repo: str,
        token_env: str = "GITHUB_TOKEN",
    ):
        if not repo or "/" not in repo:
            raise ValueError("GitHubShipper requires repo='owner/name'")
        self.repo = repo
        self.token_env = token_env
        self._transport = transport or _env_transport(
            token_env,
            "GitHubShipper",
            "shipper",
            lambda token: {
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": "data-tournaments-shipping",
            },
        )

    def create_or_update_pr(
        self, branch: str, base: str, title: str, body: str
    ) -> dict:
        """Idempotent: search open PRs with head=<owner>:<branch>, PATCH the existing one (title/body/base) or POST. Returns ``{number, url, action: "created"|"updated"}``."""
        owner = self.repo.split("/", 1)[0]
        existing = self._transport(
            "GET",
            f"{GITHUB_API_ROOT}/repos/{self.repo}/pulls"
            f"?state=open&head={owner}:{branch}",
            None,
        )
        if not isinstance(existing, list):
            raise ShippingPayloadError(
                "PR search must return a list of pull-request dicts"
            )
        if existing:
            number = existing[0].get("number")
            if number is None:
                raise ShippingPayloadError("open PR payload missing 'number'")
            updated = self._transport(
                "PATCH",
                f"{GITHUB_API_ROOT}/repos/{self.repo}/pulls/{number}",
                {"title": title, "body": body, "base": base},
            )
            return {
                "number": number,
                "url": updated.get("html_url")
                or existing[0].get("html_url", ""),
                "action": "updated",
            }
        created = self._transport(
            "POST",
            f"{GITHUB_API_ROOT}/repos/{self.repo}/pulls",
            {"title": title, "head": branch, "base": base, "body": body},
        )
        if not isinstance(created, dict) or created.get("number") is None:
            raise ShippingPayloadError(
                "PR create response missing 'number' — not mapping to success"
            )
        return {
            "number": created["number"],
            "url": created.get("html_url", ""),
            "action": "created",
        }

    def get_ci_status(self, sha: str) -> dict:
        """``{state: success|failure|pending, checks: [{name, conclusion}]}``: any non-completed or zero runs -> pending; all in {success, neutral, skipped} -> success; else failure."""
        payload = self._transport(
            "GET",
            f"{GITHUB_API_ROOT}/repos/{self.repo}/commits/{sha}/check-runs",
            None,
        )
        if not isinstance(payload, dict) or "check_runs" not in payload:
            raise ShippingPayloadError(
                "check-runs response missing 'check_runs'"
            )
        runs = payload["check_runs"]
        checks = [
            {"name": r.get("name", ""), "conclusion": r.get("conclusion")}
            for r in runs
        ]
        if not runs or any(r.get("status") != "completed" for r in runs):
            state = "pending"
        elif all(
            r.get("conclusion") in ("success", "neutral", "skipped")
            for r in runs
        ):
            state = "success"
        else:
            state = "failure"
        return {"state": state, "checks": checks}

class UCBTracker:
    """Trigger + poll Unity Cloud Build (field names per bin/landscape/adapters/unity_cloud.py). ``transport=None`` requires the env var named by ``api_key_env`` (default UNITY_CLOUD_BUILD_API_KEY), RuntimeError when absent."""

    def __init__(
        self,
        transport: Transport | None = None,
        *,
        org: str,
        project: str,
        api_key_env: str = "UNITY_CLOUD_BUILD_API_KEY",
    ):
        if not org or not project:
            raise ValueError("UCBTracker requires org and project")
        self.org = org
        self.project = project
        self.api_key_env = api_key_env
        self._transport = transport or _env_transport(
            api_key_env,
            "UCBTracker",
            "tracker",
            lambda api_key: {"Authorization": f"Basic {api_key}"},
        )

    def _target_root(self, target: str) -> str:
        return (
            f"{UCB_API_ROOT}/orgs/{self.org}/projects/{self.project}"
            f"/buildtargets/{target}"
        )

    def trigger_build(self, target: str, commit: str) -> dict:
        """POST a build; returns {build_number, status} from the first created payload. Idempotency per (target, commit) is the caller's concern (UCB dedups queued builds for the same commit on a clean=false target)."""
        payload = self._transport(
            "POST",
            f"{self._target_root(target)}/builds",
            {"clean": False, "commit": commit},
        )
        build = payload[0] if isinstance(payload, list) and payload else payload
        if not isinstance(build, dict) or build.get("build") in (None, ""):
            raise ShippingPayloadError("UCB trigger response missing 'build' number")
        if build.get("buildStatus") in (None, ""):
            raise ShippingPayloadError("UCB trigger response missing 'buildStatus'")
        return {"build_number": build["build"], "status": build["buildStatus"]}

    def poll_build(self, target: str, number: int) -> dict:
        """{status, artifact_url?}; artifact_url only when links.download_primary.href is exposed."""
        payload = self._transport(
            "GET", f"{self._target_root(target)}/builds/{number}", None
        )
        if not isinstance(payload, dict) or payload.get("buildStatus") in (None, ""):
            raise ShippingPayloadError("UCB poll response missing 'buildStatus'")
        out: dict = {"status": payload["buildStatus"]}
        href = ((payload.get("links") or {}).get("download_primary") or {}).get("href")
        if href:
            out["artifact_url"] = href
        return out

def _urllib_probe(url: str, timeout: float = 10.0) -> tuple[int, str]:
    """Default canary probe: plain GET -> (status_code, detail)."""
    req = urllib.request.Request(
        url, headers={"User-Agent": "data-tournaments-shipping-canary"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, f"HTTP {resp.status}"

class CanaryMonitor:
    """Point-in-time canary health + typed rollback contract. ``probe``: callable(url) -> (status_code, detail); default urllib GET, 10s timeout. Probe exceptions become unhealthy results, never raised, never healthy."""

    def __init__(self, probe: Callable[[str], tuple] | None = None):
        self._probe = probe or _urllib_probe

    def check(self, url: str) -> dict:
        """``{healthy: bool, detail: str}``; 2xx/3xx = healthy."""
        try:
            status, detail = self._probe(url)
        except Exception as exc:
            return {
                "healthy": False,
                "detail": f"probe error: {type(exc).__name__}: {exc}",
            }
        return {"healthy": 200 <= int(status) < 400, "detail": str(detail)}

    def rollback_plan(self, build: dict) -> dict:
        """Typed NO-OP contract stating what a real executor must do; ``executed`` is always False."""
        return {
            "action": "rollback",
            "build": dict(build or {}),
            "executed": False,
            "scope": ACTION_SCOPES["promote"],
            "requires": [
                "destroy the canary deployment for this build",
                "revert the production pointer if partially applied",
                "mark associated WorkOrders aborted",
                "notify release owners (webhook / channel)",
            ],
            "note": (
                "no-op contract: real rollback requires canary/production "
                "deploy credentials — this module documents the steps and "
                "never pretends to have run them"
            ),
        }

def build_release_manifest(
    *,
    repo: str,
    commit: str,
    snapshot_digest: str,
    work_order_ids,
    approval_event_ids,
    pr,
    builds,
    canary,
    outcome: str,
    written_at: str = "",
) -> dict:
    """Canonical release manifest + sha256 over canonical JSON (sorted keys, compact) of every field EXCEPT ``written_at`` and the digest. repo/commit/outcome must be non-empty strings; id collections lists of strings; ids/digests/URLs only, never secret values."""
    for name, value in (("repo", repo), ("commit", commit), ("outcome", outcome)):
        if not value or not isinstance(value, str):
            raise ValueError(
                f"release manifest requires a non-empty string {name!r}"
            )
    for name, ids in (
        ("work_order_ids", work_order_ids),
        ("approval_event_ids", approval_event_ids),
    ):
        if not isinstance(ids, (list, tuple)) or not all(
            isinstance(i, str) for i in ids
        ):
            raise ValueError(f"{name} must be a list of strings")

    body = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "repo": repo,
        "commit": commit,
        "snapshot_digest": snapshot_digest or "",
        "work_order_ids": list(work_order_ids),
        "approval_event_ids": list(approval_event_ids),
        "pr": dict(pr) if pr else None,
        "builds": [dict(b) for b in (builds or [])],
        "canary": dict(canary) if canary else None,
        "outcome": outcome,
    }
    canonical = json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return {
        **body,
        "written_at": written_at or now_iso(),
        "manifest_digest": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
    }
