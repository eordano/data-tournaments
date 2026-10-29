"""The single fail-closed identity resolver used by public mutation paths."""

import pytest

from bin import operator_identity


def test_actor_is_environment_authoritative_and_claim_is_confirmation(monkeypatch):
    monkeypatch.setenv("DT_OPERATOR", "alice")
    assert operator_identity.authoritative_actor(None, action="test mutation") == "alice"
    assert (
        operator_identity.authoritative_actor("alice", action="test mutation")
        == "alice"
    )
    with pytest.raises(ValueError, match="does not match DT_OPERATOR"):
        operator_identity.authoritative_actor("bob", action="test mutation")


def test_missing_operator_fails_closed(monkeypatch):
    monkeypatch.delenv("DT_OPERATOR", raising=False)
    with pytest.raises(ValueError, match="test mutation requires DT_OPERATOR"):
        operator_identity.authoritative_actor(None, action="test mutation")


@pytest.mark.parametrize("claimed", ["bad\x00actor", "x" * 257])
def test_claimed_actor_is_bounded_before_comparison(monkeypatch, claimed):
    monkeypatch.setenv("DT_OPERATOR", "alice")
    with pytest.raises(ValueError, match="bounded string without NUL"):
        operator_identity.authoritative_actor(claimed, action="test mutation")


def test_environment_actor_is_bounded(monkeypatch):
    monkeypatch.setenv("DT_OPERATOR", "x" * 257)
    with pytest.raises(ValueError, match="bounded string without NUL"):
        operator_identity.authoritative_actor(None, action="test mutation")


@pytest.mark.parametrize("source", ["", "bad\x00source", "x" * 257])
def test_identity_source_is_nonempty_and_bounded(source):
    with pytest.raises(ValueError):
        operator_identity.identity_source(source)

def test_identity_source_defaults_to_named_environment(monkeypatch):
    monkeypatch.setenv("DT_IDENTITY_SOURCE", "session:test")
    assert operator_identity.identity_source() == "session:test"
