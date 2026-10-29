"""sentry_csv, slack_csv, github_autoclosed, dedup_lists adapters over tests/fixtures/signals/ (INVENTED data in the real campaign file shapes); no network."""
from __future__ import annotations

from pathlib import Path

import pytest

from bin.landscape.adapters import (
    dedup_lists,
    github_autoclosed,
    sentry_csv,
    slack_csv,
)

FIXTURES = Path(__file__).parent / "fixtures" / "signals"

LEAKED = (
    "xoxb-000000-FAKEFAKEFAKE",
    "xoxb-111111111-FAKETOKENFAKE",
    "ghp_FAKEFAKEFAKEFAKEFAKE1234",
    "ghp_AUTOFAKEFAKEFAKEFAKE99",
    "<@U0FAKE123>",
    "<@U9FAKE987>",
)

def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")

def _assert_no_leaks(refs):
    for ref in refs:
        for secret in LEAKED:
            assert secret not in ref.excerpt, (ref.canonical_uri, secret)

def test_redact_text_covers_mentions_and_token_shapes():
    dirty = (
        "ping <@U0FAKE123> and <@W2FAKE456>; keys: xoxb-1-FAKE sk-FAKEKEY12345 "
        "ghp_FAKETOKEN99 " + "a1b2c3d4" * 4 + " " + "A" * 44
    )
    clean = slack_csv.redact_text(dirty)
    assert "<@user>" in clean
    assert "[REDACTED]" in clean
    for bad in ("<@U0FAKE123>", "<@W2FAKE456>", "xoxb-", "sk-FAKE", "ghp_", "a1b2c3d4a1b2"):
        assert bad not in clean
    assert "A" * 44 not in clean

def test_sentry_html_unescaped_and_redacted():
    refs = sentry_csv.parse_issues(_fixture("sentry-week.csv"), why="w")
    assert "&amp;" not in refs[1].excerpt
    assert "retry loop stuck" in refs[1].excerpt
    _assert_no_leaks(refs)

def test_sentry_malformed_rows_raise():
    header = (
        "short_id,week_events,user_count,level,substatus,lifetime_events,"
        "first_seen,last_seen,title,culprit,permalink\n"
    )
    for row, missing in (
        (",1,1,error,ongoing,1,a,b,T,c,https://x.sentry.io/1/", "short_id"),
        ("S-1,1,1,error,ongoing,1,a,b,,c,https://x.sentry.io/1/", "title"),
        ("S-1,1,1,error,ongoing,1,a,b,T,c,", "permalink"),
    ):
        with pytest.raises(sentry_csv.SentryPayloadError, match=missing):
            sentry_csv.parse_issues(header + row, why="w")

def test_sentry_empty_input_and_missing_config():
    assert sentry_csv.parse_issues("", why="w") == []
    assert sentry_csv.parse_issues("   \n", why="w") == []
    assert sentry_csv.collect({"csv_text": ""}, why="w") == []
    with pytest.raises(sentry_csv.SentryPayloadError, match="csv_text"):
        sentry_csv.collect({}, why="w")

def test_sentry_limits_and_digest_determinism():
    text = _fixture("sentry-week.csv")
    refs = sentry_csv.collect(
        {"csv_text": text}, why="w", limits={"max_items": 2, "max_chars": 120}
    )
    assert len(refs) == 2
    assert all(len(r.excerpt) <= 120 for r in refs)
    again = sentry_csv.collect(
        {"csv_text": text}, why="w", limits={"max_items": 2, "max_chars": 120}
    )
    assert [r.digest for r in refs] == [r.digest for r in again]
    assert [r.id for r in refs] == [r.id for r in again]

def test_slack_redaction_of_mentions_and_tokens():
    refs = slack_csv.parse_reports(_fixture("slack-bugs.csv"), why="w")
    _assert_no_leaks(refs)
    assert "<@user>" in refs[0].excerpt
    assert "[REDACTED]" in refs[0].excerpt
    assert "[REDACTED]" in refs[1].excerpt

def test_slack_empty_limits_digest_and_config():
    assert slack_csv.parse_reports("", why="w") == []
    with pytest.raises(slack_csv.SlackPayloadError, match="csv_text"):
        slack_csv.collect({}, why="w")
    text = _fixture("slack-bugs.csv")
    refs = slack_csv.collect(
        {"csv_text": text}, why="w", limits={"max_items": 1, "max_chars": 150}
    )
    assert len(refs) == 1
    assert len(refs[0].excerpt) <= 150
    again = slack_csv.collect(
        {"csv_text": text}, why="w", limits={"max_items": 1, "max_chars": 150}
    )
    assert refs[0].digest == again[0].digest

def test_autoclosed_body_redacted():
    refs = github_autoclosed.parse_rows(
        "example-org/example-repo", _fixture("autoclosed.csv"), why="w"
    )
    _assert_no_leaks(refs)
    assert "[REDACTED]" in refs[0].excerpt

def _dedup_config():
    return {
        "open_prs_tsv": _fixture("open-prs.tsv"),
        "inflight_tsv": _fixture("inflight.tsv"),
        "prior_slugs_text": _fixture("prior-campaign-slugs.txt"),
    }

def test_dedup_uri_stability_and_content_sensitivity():
    a = dedup_lists.collect(_dedup_config(), why="w")
    b = dedup_lists.collect(_dedup_config(), why="w")
    assert [r.canonical_uri for r in a] == [r.canonical_uri for r in b]
    assert [r.digest for r in a] == [r.digest for r in b]
    changed = dedup_lists.collect(
        {**_dedup_config(), "open_prs_tsv": "9999\tnew\tNew PR\n"}, why="w"
    )
    changed_open = next(r for r in changed if ":open_prs@" in r.canonical_uri)
    orig_open = next(r for r in a if ":open_prs@" in r.canonical_uri)
    assert changed_open.canonical_uri != orig_open.canonical_uri
