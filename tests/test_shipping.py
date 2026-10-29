"""bin/release_workflow/shipping.py via injected fake transports fed from tests/fixtures/shipping/*.json. Live paths are credential-gated (RuntimeError naming the env var when unset), never a fake success."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from bin.release_workflow.shipping import (
    CanaryMonitor,
    GitHubShipper,
    ShippingPayloadError,
    UCBTracker,
    build_release_manifest,
)

FIXTURES = Path(__file__).parent / "fixtures" / "shipping"

SECRET_VALUE = "ghp_SUPERSECRET_do_not_leak_0123456789"

def load(name: str):
    return json.loads((FIXTURES / name).read_text())

class RecordingTransport:
    """Records (method, url, payload) and replays canned responses in order."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, payload=None):
        self.calls.append((method, url, payload))
        return self.responses.pop(0)

def deep_scan(obj, needle: str) -> bool:
    """True when the needle string appears anywhere in the structure."""
    return needle in json.dumps(obj, default=str)

REPO = "decentraland/unity-explorer"

def _shipper(*responses) -> GitHubShipper:
    return GitHubShipper(RecordingTransport(responses), repo=REPO)

def _tracker(*responses) -> UCBTracker:
    return UCBTracker(RecordingTransport(responses), org="dcl", project="unity-explorer")

def test_pr_search_bad_shape_raises():
    shipper = _shipper({"not": "a list"})
    with pytest.raises(ShippingPayloadError):
        shipper.create_or_update_pr("b", "dev", "t", "")

def test_pr_create_missing_number_never_maps_to_success():
    shipper = GitHubShipper(
        RecordingTransport([[], {"html_url": "https://x", "state": "open"}]),
        repo="decentraland/unity-explorer",
    )
    with pytest.raises(ShippingPayloadError):
        shipper.create_or_update_pr("b", "dev", "t", "")

def test_ci_status_all_good_conclusions_is_success():
    shipper = _shipper(load("check_runs_success.json"))
    out = shipper.get_ci_status("c08a72ce5187")
    assert out["state"] == "success"
    assert {c["name"] for c in out["checks"]} == {
        "unit-tests", "lint", "asset-validation",
    }

def test_ci_status_mixed_conclusions_is_failure():
    shipper = _shipper(load("check_runs_mixed.json"))
    out = shipper.get_ci_status("c08a72ce5187")
    assert out["state"] == "failure"
    assert {(c["name"], c["conclusion"]) for c in out["checks"]} == {
        ("unit-tests", "success"),
        ("playmode-tests", "failure"),
        ("lint", "skipped"),
    }

def test_ci_status_incomplete_run_is_pending():
    shipper = _shipper(load("check_runs_pending.json"))
    assert shipper.get_ci_status("c08a72ce5187")["state"] == "pending"

def test_ci_status_zero_runs_is_pending():
    shipper = GitHubShipper(
        RecordingTransport([{"total_count": 0, "check_runs": []}]),
        repo="decentraland/unity-explorer",
    )
    assert shipper.get_ci_status("deadbeef")["state"] == "pending"

def test_ci_status_missing_check_runs_key_raises():
    shipper = _shipper({"weird": True})
    with pytest.raises(ShippingPayloadError):
        shipper.get_ci_status("deadbeef")

def test_ucb_trigger_missing_build_number_raises():
    tracker = UCBTracker(
        RecordingTransport([[{"buildStatus": "queued"}]]),
        org="dcl",
        project="unity-explorer",
    )
    with pytest.raises(ShippingPayloadError):
        tracker.trigger_build("windows-dev", "abc")

def test_canary_probe_injection_unhealthy_status():
    monitor = CanaryMonitor(probe=lambda url: (503, "HTTP 503"))
    assert monitor.check("https://canary.example/unity")["healthy"] is False

def test_canary_probe_exception_is_unhealthy_not_raised():
    def broken(url):
        raise TimeoutError("canary timed out")

    out = CanaryMonitor(probe=broken).check("https://canary.example/unity")
    assert out["healthy"] is False
    assert "TimeoutError" in out["detail"]
    assert "canary timed out" in out["detail"]

def _manifest(**overrides):
    kwargs = dict(
        repo="decentraland/unity-explorer",
        commit="c08a72ce5187",
        snapshot_digest="sha256:abc123",
        work_order_ids=["wo-1", "wo-2"],
        approval_event_ids=["appr-9"],
        pr={"number": 4300, "url": "https://github.com/x/pull/4300",
            "action": "created"},
        builds=[{"build_number": 187, "status": "success"}],
        canary={"healthy": True, "detail": "HTTP 200"},
        outcome="promoted",
    )
    kwargs.update(overrides)
    return build_release_manifest(**kwargs)

def test_manifest_digest_deterministic_across_written_at():
    a = _manifest(written_at="2026-08-17T10:00:00Z")
    b = _manifest(written_at="2026-08-18T23:59:59Z")
    assert a["manifest_digest"] == b["manifest_digest"]
    assert len(a["manifest_digest"]) == 64
    assert a["written_at"] != b["written_at"]
    assert a["schema_version"] == 1

def test_manifest_digest_changes_with_content():
    a = _manifest()
    b = _manifest(outcome="rolled_back")
    assert a["manifest_digest"] != b["manifest_digest"]

def test_no_secret_value_in_any_result_or_manifest(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", SECRET_VALUE)
    monkeypatch.setenv("UNITY_CLOUD_BUILD_API_KEY", SECRET_VALUE)

    transport = RecordingTransport(
        [
            [], load("pr_created.json"),
            load("check_runs_mixed.json"),
            load("ucb_trigger.json"),
            load("ucb_poll_success.json"),
        ]
    )
    shipper = GitHubShipper(transport, repo=REPO)
    pr = shipper.create_or_update_pr("release/wave-8", "dev", "t", "b")
    ci = shipper.get_ci_status("c08a72ce5187")

    tracker = UCBTracker(transport, org="dcl", project="unity-explorer")
    trig = tracker.trigger_build("windows-dev", "c08a72ce5187")
    poll = tracker.poll_build("windows-dev", 187)

    monitor = CanaryMonitor(probe=lambda u: (200, "HTTP 200"))
    canary = monitor.check("https://canary.example/unity")
    plan = monitor.rollback_plan({"build_number": 187})

    manifest = build_release_manifest(
        repo="decentraland/unity-explorer",
        commit="c08a72ce5187",
        snapshot_digest="sha256:abc",
        work_order_ids=["wo-1"],
        approval_event_ids=["appr-1"],
        pr=pr,
        builds=[trig, poll],
        canary=canary,
        outcome="promoted",
    )
    for artifact in (pr, ci, trig, poll, canary, plan, manifest):
        assert not deep_scan(artifact, SECRET_VALUE)
    assert not deep_scan(
        [(m, u, p) for (m, u, p) in transport.calls], SECRET_VALUE
    )
