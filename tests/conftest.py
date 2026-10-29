from __future__ import annotations

import importlib
import json
import os
import random
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "bin"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

from tests.fixtures.fake_langfuse import FakeLangfuse


@pytest.fixture(autouse=True)
def _rig_client_hosts(monkeypatch):
    """The worker ids of configs/unity-workers.json, as the supervisor's services export them."""
    monkeypatch.setenv('RIG_CLIENT_HOSTS', 'windows-1,macos-1')


def git_bin_dir() -> str:
    """The real git's directory: there is no /usr/bin/git on NixOS, so a hardcoded FHS PATH would fail like a code defect."""
    found = shutil.which("git")
    if found is None:
        pytest.skip("git is not on PATH")
    return str(Path(found).resolve().parent)

def hermetic_git_env(home: Path) -> dict:
    """Real git, no user config."""
    return {
        "PATH": git_bin_dir(),
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
    }

_FORBIDDEN_ENV_VARS = ("DATA_TOURNAMENTS_HOME", "PROMPT_BACKEND")
_LEAKED_ENV_VARS = [v for v in _FORBIDDEN_ENV_VARS if v in os.environ]

@pytest.fixture(autouse=True, scope="session")
def _refuse_leaked_environment():
    """Hard-fail when DATA_TOURNAMENTS_HOME or PROMPT_BACKEND is exported: they leak into every spawned subprocess and point the suite at real data homes / prompt backends. Opt in with DT_TESTS_ALLOW_ENV=1."""
    if _LEAKED_ENV_VARS and os.environ.get("DT_TESTS_ALLOW_ENV") != "1":
        pytest.exit(
            "REFUSING TO RUN: the following environment variables are "
            f"exported and break test isolation: {', '.join(_LEAKED_ENV_VARS)}. "
            "Unset them before running the suite (e.g. "
            f"`unset {' '.join(_LEAKED_ENV_VARS)}`), or set "
            "DT_TESTS_ALLOW_ENV=1 to explicitly opt in.",
            returncode=3,
        )
    yield

@pytest.fixture
def fake_langfuse(monkeypatch):
    fake = FakeLangfuse()
    monkeypatch.setenv("LANGFUSE_HOST", "http://fake-langfuse.test")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-fake")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-fake")
    return fake

@pytest.fixture
def tmp_data_home(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "data-tournaments"
    home.mkdir()
    monkeypatch.setenv("DATA_TOURNAMENTS_HOME", str(home))
    return home

@pytest.fixture(autouse=True)
def silence_dspy_cache(monkeypatch, tmp_path):
    """Point DSPy's on-disk cache at a per-test tmp dir so nothing touches the developer's real cache."""
    monkeypatch.setenv("DSPY_CACHEDIR", str(tmp_path / "dspy_cache"))

def _scripted_lm(*responses):
    """Wrap canned outputs in a DSPy DummyLM (plain helper, not a fixture)."""
    import dspy

    return dspy.utils.DummyLM(list(responses))

def make_evaluation_summary(examples, score):
    """Stub ``bin.optimize.EvaluationSummary``: exact match iff score == 1.0."""
    from bin.optimize import EvaluationSummary, ExampleOutcome

    exact = score == 1.0
    outcomes = [
        ExampleOutcome(
            example_id=example.example_id,
            gold=example.verdict,
            predicted=example.verdict if exact else "skip",
            score=score,
        )
        for example in examples
    ]
    return EvaluationSummary(
        score=score,
        exact_accuracy=1.0 if exact else 0.0,
        side_accuracy=1.0 if exact else 0.0,
        invalid_rate=0.0,
        examples=len(examples),
        outcomes=outcomes,
    )

U1 = {"type": "human", "userId": "u1"}
TESTER = {"type": "human", "userId": "tester"}
WORK_ORDER_DOMAIN = "work orders for the priority tournament"

@pytest.fixture
def judgement_fabric(fake_langfuse, monkeypatch, tmp_data_home):
    """A fresh judgements.db with the seed rubrics; returns the reloaded ``judgement`` module (DATA_HOME binds at import time)."""
    monkeypatch.setattr("bin.prompts._client_factory", lambda: fake_langfuse.as_client())
    for hook in ("create_prompt", "list_prompts", "set_label"):
        fake_langfuse.enable(hook)
    import judgement

    importlib.reload(judgement)
    judgement.init_db()
    return judgement

@pytest.fixture
def catalog(tmp_data_home):
    from bin import catalog as mod

    return mod

@pytest.fixture
def raw(tmp_data_home):
    conn = sqlite3.connect(str(tmp_data_home / "judgements.db"))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    yield conn
    conn.close()

@pytest.fixture
def fabric(judgement_fabric, tmp_data_home):
    return tmp_data_home / "judgements.db"

@pytest.fixture
def judgement_mod(tmp_data_home, fake_langfuse, monkeypatch):
    monkeypatch.setattr("bin.prompts._client_factory", lambda: fake_langfuse.as_client())
    fake_langfuse.enable("create_prompt")
    fake_langfuse.enable("list_prompts")
    import judgement
    importlib.reload(judgement)
    judgement.init_db()
    return judgement

def connect(db_path) -> sqlite3.Connection:
    """``db_path`` may be the DATA_TOURNAMENTS_HOME directory or the judgements.db file itself."""
    db_path = Path(db_path)
    if db_path.is_dir():
        db_path /= "judgements.db"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn

def query(db_path, sql, params=()) -> list[sqlite3.Row]:
    db = connect(db_path)
    try:
        return db.execute(sql, params).fetchall()
    finally:
        db.close()

def one(db_path, sql, params=()):
    rows = query(db_path, sql, params)
    return rows[0] if rows else None

def execute(db_path, sql, params=()):
    """One committed statement; returns its lastrowid."""
    db = connect(db_path)
    try:
        rowid = db.execute(sql, params).lastrowid
        db.commit()
        return rowid
    finally:
        db.close()

def pending_rows(db_path, status=None) -> list[sqlite3.Row]:
    sql = "SELECT id, match_id, trace_payload, status FROM pending_judgement"
    if status is not None:
        sql += f" WHERE status='{status}'"
    return query(db_path, sql + " ORDER BY match_id")

def resolve_pending(rows, verdict="a-wins", rater=TESTER):
    """Judge every row; ``verdict`` is a name or a callable over the trace payload."""
    import judgement

    for row in rows:
        v = verdict(json.loads(row["trace_payload"])) if callable(verdict) else verdict
        judgement.write_judgement(
            pending_id=row["id"], verdict=v, confidence="mid", rater=rater,
        )

def make_domain(name, corpus_source, description="", rubric=None):
    """A domain plus the two production prompts it binds."""
    from bin import domains, prompts

    prompts.push(f"card-generator:{name}", "Generate cards.", labels=["production"])
    prompts.push(f"judge-instructions:{name}", "Judge cards.", labels=["production"])
    return domains.create_domain(name=name, description=description,
                                 corpus_source=corpus_source, rubric=rubric)

def wheel_domain(name):
    """A work-order domain bound to pair-wheel-v2."""
    return make_domain(name, {"kind": "inline", "items": [{"text": "x"}]},
                       WORK_ORDER_DOMAIN, "pair-wheel-v2")

def enqueue_round(domain_id, payloads, **kw):
    from bin import generate_cards

    return generate_cards._enqueue_pairs(domain_id, payloads, random.Random(3), **kw)

def assert_append_only(db_path, table, set_clause):
    """The table's UPDATE and DELETE triggers refuse by name."""
    db = connect(db_path)
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        db.execute(f"UPDATE {table} SET {set_clause}")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute(f"DELETE FROM {table}")
    db.close()
