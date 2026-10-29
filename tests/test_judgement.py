"""Typed judgements, the semantic wheel, subject-aware ratings (docs/design/judgement-wheel-v2.md): output_definition v2 normalization (one path for legacy templates), wheel validation at template registration, the pair-wheel-v2 / single-idea-v1 / single-execution-v1 seeds, subject-aware write_judgement (per-subject score rows under ONE rating_id; the pending row resolves exactly once), legacy single-subject call shape unchanged."""
from __future__ import annotations

import json
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from tests.conftest import U1 as _U1
from tests.conftest import assert_append_only, connect, execute, one, query

_AB = {"label": "R1-1", "card_a": {"title": "A", "body": "a"},
       "card_b": {"title": "B", "body": "b"}}
_AB_BODIES = {"label": "R1-1", "card_a": {"title": "A", "body": "a body"},
              "card_b": {"title": "B", "body": "b body"}}
_SEEDS = ("pair-wheel-v2", "pair-idea-wheel-v2", "single-idea-v1",
          "single-execution-v1")
_OPEN_ROW_SQL = (
    "INSERT INTO pending_judgement(config_id, tournament_db_path, "
    "match_id, trace_payload, pair_key) VALUES (?, ?, ?, ?, ?)"
)

@pytest.fixture
def judgement_mod(judgement_fabric):
    return judgement_fabric

def _pending_for_template(tmp_data_home, template_name: str, *,
                          payload: dict | None = None) -> int:
    """Insert one pending row against the template's human config."""
    cfg_id = one(
        tmp_data_home,
        "SELECT c.id FROM job_configuration c "
        "JOIN eval_template t ON t.id = c.template_id "
        "WHERE t.name=? AND c.rater_type='human' AND c.status='active'",
        (template_name,),
    )[0]
    return execute(
        tmp_data_home,
        "INSERT INTO pending_judgement(config_id, tournament_db_path, match_id, "
        "trace_payload) VALUES (?, ?, ?, ?)",
        (cfg_id, "/tmp/wheel.db", 1,
         json.dumps(payload or {"label": "S1-1", "card": {"title": "T", "body": "b"}})),
    )

def _human_config(tmp_data_home, tpl_id) -> None:
    execute(
        tmp_data_home,
        "INSERT INTO job_configuration(template_id, rater_type, rater_config) "
        "VALUES (?, 'human', '{}')", (tpl_id,))

def _judge(judgement_mod, pending_id, verdict="a-wins-big", confidence="mid",
           rationale=None, *, rater=_U1) -> str:
    return judgement_mod.write_judgement(
        pending_id=pending_id, verdict=verdict, confidence=confidence,
        rationale=rationale, rater=rater,
    )

def _prow(tmp_data_home, pending_id):
    return one(tmp_data_home,
               "SELECT status, rating_id FROM pending_judgement WHERE id=?",
               (pending_id,))

def _verdicts(tmp_data_home, rating_id) -> dict[str, str]:
    return {r["name"]: r["value"] for r in query(
        tmp_data_home, "SELECT name, value FROM score WHERE rating_id=?", (rating_id,))}


def _active_llm_config(tmp_data_home):
    return one(
        tmp_data_home,
        "SELECT c.id,c.rater_config FROM job_configuration c "
        "JOIN eval_template t ON t.id=c.template_id "
        "WHERE t.name='pair-wheel-v2' AND c.rater_type='llm' "
        "AND c.status='active' ORDER BY c.id",
    )


def test_ui_worker_ui_init_keeps_referenced_provider_config_bytes(
    judgement_mod, tmp_data_home, monkeypatch
):
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example.com/v1")
    monkeypatch.setenv("LLM_MODEL", "llm-default")
    judgement_mod.init_db()
    initial = _active_llm_config(tmp_data_home)
    pending_id = execute(
        tmp_data_home,
        "INSERT INTO pending_judgement("
        "config_id,tournament_db_path,match_id,trace_payload) VALUES (?,?,?,?)",
        (initial["id"], "/tmp/provider.db", 1, json.dumps(_AB)),
    )

    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:18444/v1")
    monkeypatch.setenv("LLM_KEYLESS_BASE_URLS", "http://127.0.0.1:18444/v1")
    monkeypatch.setenv("LLM_PROVIDER_BASE_URL", "https://llm.example.com/v1")
    monkeypatch.setenv("LLM_PROVIDER_MODEL", "llm-default")
    judgement_mod.init_db()

    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example.com/v1")
    monkeypatch.delenv("LLM_PROVIDER_BASE_URL")
    monkeypatch.delenv("LLM_PROVIDER_MODEL")
    judgement_mod.init_db()

    final = _active_llm_config(tmp_data_home)
    assert final["id"] == initial["id"]
    assert final["rater_config"] == initial["rater_config"]
    pending = one(
        tmp_data_home,
        "SELECT config_id,status FROM pending_judgement WHERE id=?",
        (pending_id,),
    )
    assert pending["config_id"] == initial["id"]
    assert pending["status"] == "pending"
    assert one(tmp_data_home, "SELECT COUNT(*) FROM pending_judgement_requeue")[0] == 0


def test_provider_change_archives_and_requeues_without_rebinding(
    judgement_mod, tmp_data_home, monkeypatch
):
    old = _active_llm_config(tmp_data_home)
    old_bytes = old["rater_config"]
    old_pending_id = execute(
        tmp_data_home,
        "INSERT INTO pending_judgement("
        "config_id,tournament_db_path,match_id,trace_payload) VALUES (?,?,?,?)",
        (old["id"], "/tmp/provider-change.db", 7, json.dumps(_AB)),
    )

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    monkeypatch.setenv("LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("LLM_PROVIDER_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("LLM_PROVIDER_MODEL", "test-openrouter-model")
    judgement_mod.init_db()

    new = _active_llm_config(tmp_data_home)
    assert new["id"] != old["id"]
    archived = one(
        tmp_data_home,
        "SELECT rater_config,status FROM job_configuration WHERE id=?",
        (old["id"],),
    )
    assert archived["rater_config"] == old_bytes
    assert archived["status"] == "archived"
    old_pending = one(
        tmp_data_home,
        "SELECT status,error_message FROM pending_judgement WHERE id=?",
        (old_pending_id,),
    )
    assert old_pending["status"] == "superseded"
    assert "without rebinding provenance" in old_pending["error_message"]
    lineage = one(
        tmp_data_home,
        "SELECT new_pending_id,old_config_id,new_config_id,reason "
        "FROM pending_judgement_requeue WHERE old_pending_id=?",
        (old_pending_id,),
    )
    assert lineage["old_config_id"] == old["id"]
    assert lineage["new_config_id"] == new["id"]
    assert "without rebinding provenance" in lineage["reason"]
    replacement = one(
        tmp_data_home,
        "SELECT config_id,status FROM pending_judgement WHERE id=?",
        (lineage["new_pending_id"],),
    )
    assert replacement["config_id"] == new["id"]
    assert replacement["status"] == "pending"

    assert_append_only(tmp_data_home, "job_configuration", "rater_config='{}'")
    assert_append_only(
        tmp_data_home,
        "pending_judgement_requeue",
        "reason='rewritten'",
    )


@pytest.mark.parametrize("bad_status", ("error", "superseded"))
def test_requeue_does_not_reuse_non_executable_target(
    judgement_mod, tmp_data_home, bad_status
):
    old = _active_llm_config(tmp_data_home)
    template_id = one(
        tmp_data_home, "SELECT template_id FROM job_configuration WHERE id=?", (old["id"],)
    )[0]
    new_config_id = execute(
        tmp_data_home,
        "INSERT INTO job_configuration(template_id,rater_type,rater_config) "
        "VALUES (?,'llm',?)",
        (template_id, json.dumps({"model": "new-provider"})),
    )
    identity = (
        "/tmp/requeue.db",
        9,
        "trace-9",
        json.dumps(_AB, sort_keys=True),
        "pair-9",
        "a",
        "b",
    )
    old_pending_id = execute(
        tmp_data_home,
        "INSERT INTO pending_judgement("
        "config_id,tournament_db_path,match_id,trace_id,trace_payload,pair_key,"
        "content_a,content_b,status) VALUES (?,?,?,?,?,?,?,?, 'pending')",
        (old["id"], *identity),
    )
    unusable_id = execute(
        tmp_data_home,
        "INSERT INTO pending_judgement("
        "config_id,tournament_db_path,match_id,trace_id,trace_payload,pair_key,"
        "content_a,content_b,status) VALUES (?,?,?,?,?,?,?,?,?)",
        (new_config_id, *identity, bad_status),
    )
    with connect(tmp_data_home) as conn:
        judgement_mod._requeue_pending_for_config(
            conn, old_config_id=old["id"], new_config_id=new_config_id
        )
        conn.commit()

    lineage = one(
        tmp_data_home,
        "SELECT new_pending_id FROM pending_judgement_requeue WHERE old_pending_id=?",
        (old_pending_id,),
    )
    assert lineage["new_pending_id"] != unusable_id
    assert one(
        tmp_data_home,
        "SELECT status FROM pending_judgement WHERE id=?",
        (lineage["new_pending_id"],),
    )["status"] == "pending"


def test_requeue_matches_full_trace_identity_not_only_match_id(
    judgement_mod, tmp_data_home
):
    old = _active_llm_config(tmp_data_home)
    template_id = one(
        tmp_data_home, "SELECT template_id FROM job_configuration WHERE id=?", (old["id"],)
    )[0]
    new_config_id = execute(
        tmp_data_home,
        "INSERT INTO job_configuration(template_id,rater_type,rater_config) "
        "VALUES (?,'llm',?)",
        (template_id, json.dumps({"model": "new-provider"})),
    )
    old_pending_id = execute(
        tmp_data_home,
        "INSERT INTO pending_judgement("
        "config_id,tournament_db_path,match_id,trace_id,trace_payload,pair_key) "
        "VALUES (?,?,?,?,?,NULL)",
        (old["id"], "/tmp/full-trace.db", 11, "trace-a", json.dumps(_AB)),
    )
    different_payload_id = execute(
        tmp_data_home,
        "INSERT INTO pending_judgement("
        "config_id,tournament_db_path,match_id,trace_id,trace_payload,pair_key) "
        "VALUES (?,?,?,?,?,NULL)",
        (new_config_id, "/tmp/full-trace.db", 11, "trace-b", json.dumps(_AB_BODIES)),
    )
    with connect(tmp_data_home) as conn:
        judgement_mod._requeue_pending_for_config(
            conn, old_config_id=old["id"], new_config_id=new_config_id
        )
        conn.commit()

    lineage = one(
        tmp_data_home,
        "SELECT new_pending_id FROM pending_judgement_requeue WHERE old_pending_id=?",
        (old_pending_id,),
    )
    assert lineage["new_pending_id"] != different_payload_id

    forged_old_id = execute(
        tmp_data_home,
        "INSERT INTO pending_judgement("
        "config_id,tournament_db_path,match_id,trace_payload,status) "
        "VALUES (?,?,?,?,'superseded')",
        (old["id"], "/tmp/forged.db", 12, json.dumps(_AB)),
    )
    forged_new_id = execute(
        tmp_data_home,
        "INSERT INTO pending_judgement("
        "config_id,tournament_db_path,match_id,trace_payload,status) "
        "VALUES (?,?,?,?,'pending')",
        (new_config_id, "/tmp/forged.db", 12, json.dumps(_AB_BODIES)),
    )
    with pytest.raises(sqlite3.IntegrityError, match="lineage is inconsistent"):
        execute(
            tmp_data_home,
            "INSERT INTO pending_judgement_requeue("
            "old_pending_id,new_pending_id,old_config_id,new_config_id,reason) "
            "VALUES (?,?,?,?,?)",
            (forged_old_id, forged_new_id, old["id"], new_config_id, "forged"),
        )


def test_campaign_transport_attests_provider_and_stable_digest(
    judgement_mod, monkeypatch
):
    config = {
        "model": "llm-default",
        "base_url": "https://llm.example.com/v1",
        "api_key_env": "LLM_HJKL_API_KEY",
    }
    monkeypatch.setenv("LLM_TRANSPORT_BASE_URL", "http://127.0.0.1:18444/v1")
    monkeypatch.setenv(
        "LLM_TRANSPORT_PROVIDER_BASE_URL", "https://LLM.EXAMPLE.COM:443/v1/"
    )
    monkeypatch.setenv("LLM_TRANSPORT_ID", "campaign-llm-relay-v1")

    first = judgement_mod._llm_transport(config)
    second = judgement_mod._llm_transport(config)
    assert first == second
    assert first["base_url"] == "http://127.0.0.1:18444/v1"
    assert first["api_key_env"] is None
    assert first["transport_id"] == "campaign-llm-relay-v1"
    assert len(first["contract_sha256"]) == 64
    monkeypatch.setenv("LLM_TRANSPORT_BASE_URL", "http://127.0.0.1:18445/v1")
    different_port = judgement_mod._llm_transport(config)
    assert different_port["provider_base_url"] == first["provider_base_url"]
    assert different_port["contract_sha256"] != first["contract_sha256"]

    monkeypatch.setenv(
        "LLM_TRANSPORT_PROVIDER_BASE_URL", "https://openrouter.ai/api/v1"
    )
    with pytest.raises(RuntimeError, match="does not match queued provider"):
        judgement_mod._llm_transport(config)


def test_campaign_transport_refuses_provider_other_than_fixed_upstream(
    judgement_mod, monkeypatch
):
    monkeypatch.setenv("LLM_TRANSPORT_BASE_URL", "http://127.0.0.1:18444/v1")
    monkeypatch.setenv(
        "LLM_TRANSPORT_PROVIDER_BASE_URL", "https://openrouter.ai/api/v1"
    )
    monkeypatch.setenv("LLM_TRANSPORT_ID", "campaign-llm-relay-v1")
    with pytest.raises(RuntimeError, match="fixed upstream"):
        judgement_mod._llm_transport(
            {
                "base_url": "https://openrouter.ai/api/v1",
                "api_key_env": "OPENROUTER_API_KEY",
            }
        )


def test_direct_transport_refuses_credential_origin_mismatch(judgement_mod):
    with pytest.raises(RuntimeError, match="credential origin"):
        judgement_mod._llm_transport(
            {
                "model": "unknown",
                "base_url": "https://unknown.example/v1",
                "api_key_env": "OPENROUTER_API_KEY",
            }
        )


def test_direct_unknown_provider_requires_explicit_keyless_allowlist(
    judgement_mod, monkeypatch
):
    config = {
        "model": "unknown",
        "base_url": "https://unknown.example/v1",
        "api_key_env": "",
    }
    with pytest.raises(RuntimeError, match="not allowlisted"):
        judgement_mod._llm_transport(config)
    monkeypatch.setenv("LLM_KEYLESS_BASE_URLS", "https://unknown.example/v1")
    resolved = judgement_mod._llm_transport(config)
    assert resolved["base_url"] == "https://unknown.example/v1"
    assert resolved["api_key_env"] is None


def test_campaign_transport_rejects_non_loopback_url(judgement_mod, monkeypatch):
    monkeypatch.setenv("LLM_TRANSPORT_BASE_URL", "http://localhost:18444/v1")
    monkeypatch.setenv("LLM_TRANSPORT_PROVIDER_BASE_URL", "https://llm.example.com/v1")
    monkeypatch.setenv("LLM_TRANSPORT_ID", "campaign-llm-relay-v1")
    with pytest.raises(RuntimeError, match="exact loopback"):
        judgement_mod._llm_transport({"base_url": "https://llm.example.com/v1"})


def test_llm_runner_resolves_once_and_ignores_ambient_lm(
    judgement_mod, monkeypatch
):
    config = {
        "model": "llm-default",
        "base_url": "https://llm.example.com/v1",
        "api_key_env": "LLM_HJKL_API_KEY",
        "temperature": 0.0,
        "timeout_seconds": 180,
        "num_retries": 1,
    }
    pending = {
        "id": 41,
        "rater_config": config,
        "trace_payload": _AB,
        "judge_prompt_name": "judge-instructions",
    }
    transport = {
        "base_url": "http://127.0.0.1:18444/v1",
        "api_key_env": None,
        "transport_id": "campaign-llm-relay-v1",
        "contract_sha256": "a" * 64,
        "provider_base_url": "https://llm.example.com/v1",
    }
    calls = {"resolve": 0}
    built_lm = object()
    ambient_lm = object()
    observed = {}

    def resolve_once(candidate):
        assert candidate is config
        calls["resolve"] += 1
        if calls["resolve"] > 1:
            raise AssertionError("transport resolved more than once")
        return transport

    class Context:
        def __init__(self, *, lm):
            observed["context_lm"] = lm

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def build_lm(**kwargs):
        observed["lm_kwargs"] = kwargs
        return built_lm

    fake_dspy = SimpleNamespace(
        settings=SimpleNamespace(lm=ambient_lm), LM=build_lm, context=Context
    )
    # The match module must be cached before dspy is replaced with the focused fake.
    from bin.judges import match_judge as match_judge_mod

    class Judge:
        def __init__(self, *, prompt_name):
            observed["prompt_name"] = prompt_name

        def __call__(self, **_kwargs):
            return SimpleNamespace(
                verdict="tie", confidence="mid", rationale="measured"
            )

    monkeypatch.setattr(match_judge_mod, "MatchJudge", Judge)
    monkeypatch.setitem(sys.modules, "dspy", fake_dspy)
    monkeypatch.setattr(judgement_mod, "list_pending", lambda **_kwargs: [pending])
    monkeypatch.setattr(judgement_mod, "_llm_transport", resolve_once)
    def write(**kwargs):
        observed["write"] = kwargs
        return "rating-1"

    monkeypatch.setattr(judgement_mod, "write_judgement", write)

    assert judgement_mod.run_llm_judge_for_pending(41) == "rating-1"
    assert calls["resolve"] == 1
    assert observed["context_lm"] is built_lm
    assert observed["context_lm"] is not ambient_lm
    assert observed["write"]["rater"]["transport_base_url"] == transport["base_url"]

def test_register_template_rejects_wheel_verdict_not_in_enum(judgement_mod):
    with pytest.raises(ValueError, match="not in"):
        judgement_mod.register_template(
            name="bad-wheel", version=1,
            output_definition={
                "verdict_enum": ["good", "bad"],
                "wheel": {"n": "great"},
            },
        )

def test_register_template_rejects_unknown_wheel_position(judgement_mod):
    with pytest.raises(ValueError, match="position"):
        judgement_mod.register_template(
            name="bad-position", version=1,
            output_definition={
                "verdict_enum": ["good"],
                "wheel": {"nne": "good"},
            },
        )

def test_register_template_accepts_valid_wheel(judgement_mod):
    tpl_id = judgement_mod.register_template(
        name="ok-wheel", version=1,
        output_definition={
            "verdict_enum": ["up", "down", "skip"],
            "judgement_kind": "single",
            "subjects": ["execution"],
            "wheel": {"n": "up", "s": "down"},
        },
    )
    assert tpl_id > 0
    tpl = judgement_mod.get_template("ok-wheel")
    assert tpl["output_definition"]["wheel"] == {"n": "up", "s": "down"}

@pytest.fixture
def multi_subject_pending(judgement_mod, tmp_data_home):
    """A pending row against a registered idea+execution rubric."""
    tpl_id = judgement_mod.register_template(
        name="idea-and-execution-v1", version=1,
        output_definition={
            "verdict_enum": ["good", "bad", "skip"],
            "confidence_enum": ["low", "mid", "high"],
            "judgement_kind": "single",
            "subjects": ["idea", "execution"],
        },
    )
    _human_config(tmp_data_home, tpl_id)
    return _pending_for_template(tmp_data_home, "idea-and-execution-v1")

def test_multi_subject_requires_all_subjects(judgement_mod, multi_subject_pending, tmp_data_home):
    with pytest.raises(ValueError, match=r"missing required subjects.*execution"):
        judgement_mod.write_judgement(
            pending_id=multi_subject_pending,
            subject_verdicts={"idea": {"verdict": "good", "confidence": "mid"}},
            rater=_U1,
        )
    assert _prow(tmp_data_home, multi_subject_pending)["status"] == "pending"

def test_multi_subject_legacy_shape_is_refused(judgement_mod, multi_subject_pending):
    with pytest.raises(ValueError, match="subject_verdicts"):
        judgement_mod.write_judgement(
            pending_id=multi_subject_pending,
            verdict="good", confidence="mid",
            rater=_U1,
        )

def test_multi_subject_rejects_undeclared_subject(judgement_mod, multi_subject_pending):
    with pytest.raises(ValueError, match="undeclared"):
        judgement_mod.write_judgement(
            pending_id=multi_subject_pending,
            subject_verdicts={
                "idea": {"verdict": "good", "confidence": "mid"},
                "execution": {"verdict": "good", "confidence": "mid"},
                "vibes": {"verdict": "good", "confidence": "mid"},
            },
            rater=_U1,
        )

def test_multi_subject_validates_each_verdict_against_enum(
    judgement_mod, multi_subject_pending
):
    with pytest.raises(ValueError, match=r"subject 'execution'.*not in rubric enum"):
        judgement_mod.write_judgement(
            pending_id=multi_subject_pending,
            subject_verdicts={
                "idea": {"verdict": "good", "confidence": "mid"},
                "execution": {"verdict": "meh", "confidence": "mid"},
            },
            rater=_U1,
        )

def test_multi_subject_pending_resolves_exactly_once(
    judgement_mod, multi_subject_pending
):
    sv = {
        "idea": {"verdict": "good", "confidence": "mid"},
        "execution": {"verdict": "good", "confidence": "mid"},
    }
    judgement_mod.write_judgement(
        pending_id=multi_subject_pending, subject_verdicts=sv,
        rater=_U1,
    )
    with pytest.raises(RuntimeError, match="already resolved"):
        judgement_mod.write_judgement(
            pending_id=multi_subject_pending, subject_verdicts=sv,
            rater={"type": "human", "userId": "u2"},
        )

def test_pair_wheel_v2_accepts_wheel_verdicts(judgement_mod, tmp_data_home):
    pid = _pending_for_template(tmp_data_home, "pair-wheel-v2", payload=_AB)
    assert _judge(judgement_mod, pid, "tie", "high",
                  "the order between them does not matter")
    for retired in ("tie-both-important", "tie-both-strong", "neither-good",
                    "incoherent", "a-strongly-better", "a-lean-both-invalid"):
        pid2 = _pending_for_template(tmp_data_home, "pair-wheel-v2")
        with pytest.raises(ValueError, match="not in rubric enum"):
            _judge(judgement_mod, pid2, retired)

def _judged_pending(judgement_mod, tmp_data_home, *, template="pair-wheel-v2",
                    verdict="a-wins-big") -> tuple[int, str]:
    """One done pending on the (single-subject) template; returns (pending_id, original rating_id)."""
    pid = _pending_for_template(tmp_data_home, template, payload=_AB)
    return pid, _judge(judgement_mod, pid, verdict, rationale="first take")

def _score_rows(tmp_data_home, rating_id):
    return [tuple(r) for r in query(
        tmp_data_home, "SELECT * FROM score WHERE rating_id=? ORDER BY id", (rating_id,))]

def test_revise_happy_path(judgement_mod, tmp_data_home):
    pid, rid = _judged_pending(judgement_mod, tmp_data_home)
    original_rows = _score_rows(tmp_data_home, rid)
    assert len(original_rows) == 2

    new_rid = judgement_mod.revise_judgement(
        pid,
        previous_rating_id=rid,
        revised_by="reviewer-2",
        reason="misread card B on the first pass",
        rater={"type": "human", "userId": "reviewer-2"},
        verdict="b-wins-big",
        confidence="high",
        rationale="B is the correctness bug",
    )
    assert new_rid and new_rid != rid

    assert _score_rows(tmp_data_home, rid) == original_rows

    assert len(_score_rows(tmp_data_home, new_rid)) == 2
    assert _verdicts(tmp_data_home, new_rid) == {
        "judgement.verdict": "b-wins-big", "judgement.confidence": "high",
    }
    prow = _prow(tmp_data_home, pid)
    assert prow["status"] == "done"
    assert prow["rating_id"] == rid

    chain = judgement_mod.get_revision_chain(pid)
    assert [c["rating_id"] for c in chain] == [rid, new_rid]
    assert chain[0]["revised_by"] is None
    assert chain[1]["revised_by"] == "reviewer-2"
    assert chain[1]["reason"] == "misread card B on the first pass"
    assert chain[1]["created_at"]
    assert judgement_mod.effective_rating_id(pid) == new_rid

def test_double_revise_chains_and_stale_previous_refused(
    judgement_mod, tmp_data_home
):
    pid, rid = _judged_pending(judgement_mod, tmp_data_home)
    rid2 = judgement_mod.revise_judgement(
        pid, previous_rating_id=rid, revised_by="u2", reason="first fix",
        rater={"type": "human", "userId": "u2"},
        verdict="b-wins", confidence="mid",
    )
    rid3 = judgement_mod.revise_judgement(
        pid, previous_rating_id=rid2, revised_by="u3", reason="second fix",
        rater={"type": "human", "userId": "u3"},
        verdict="b-wins-big", confidence="high",
    )
    assert judgement_mod.effective_rating_id(pid) == rid3
    chain = judgement_mod.get_revision_chain(pid)
    assert [c["rating_id"] for c in chain] == [rid, rid2, rid3]

    with pytest.raises(ValueError, match="stale revision"):
        judgement_mod.revise_judgement(
            pid, previous_rating_id=rid, revised_by="u4", reason="too late",
            rater={"type": "human", "userId": "u4"},
            verdict="a-wins-big", confidence="low",
        )
    n = one(tmp_data_home, "SELECT COUNT(*) FROM score WHERE pending_id=?", (pid,))[0]
    assert n == 6

def test_revise_refusals(judgement_mod, tmp_data_home):
    pid = _pending_for_template(tmp_data_home, "pair-wheel-v2")
    done_pid, rid = _judged_pending(judgement_mod, tmp_data_home)
    for match, target, previous, revised_by, reason, verdict in (
        ("not 'done'", pid, "whatever", "u1", "r", "a-wins-big"),
        ("reason", done_pid, rid, "u1", "  ", "a-wins-big"),
        ("revised_by", done_pid, rid, "", "real", "a-wins-big"),
        ("stale revision", done_pid, "not-the-tip", "u1", "real", "a-wins-big"),
        ("not in rubric enum", done_pid, rid, "u1", "real", "not-a-verdict"),
    ):
        with pytest.raises(ValueError, match=match):
            judgement_mod.revise_judgement(
                target, previous_rating_id=previous, revised_by=revised_by,
                reason=reason, rater=_U1, verdict=verdict, confidence="mid",
            )
    n = one(tmp_data_home, "SELECT COUNT(*) FROM judgement_revision")[0]
    assert n == 0

def test_judgement_revision_rows_are_immutable(judgement_mod, tmp_data_home):
    pid, rid = _judged_pending(judgement_mod, tmp_data_home)
    judgement_mod.revise_judgement(
        pid, previous_rating_id=rid, revised_by="u2", reason="fix",
        rater={"type": "human", "userId": "u2"},
        verdict="b-wins-big", confidence="mid",
    )
    assert_append_only(tmp_data_home, "judgement_revision", "reason='rewritten'")

def test_write_judgement_still_refuses_resolved_after_refactor(
    judgement_mod, tmp_data_home
):
    """A done pending refuses a second plain write; revision is the only way."""
    pid, _rid = _judged_pending(judgement_mod, tmp_data_home)
    with pytest.raises(RuntimeError, match="already resolved"):
        _judge(judgement_mod, pid, "b-wins-big")

_REUSE_CARD_A = {"title": "Leaky handle", "body": "closes on GC only"}
_REUSE_CARD_B = {"title": "Slow startup", "body": "1.2s of blocking IO"}
_MACHINE_CARD_A = {"title": "Unchecked cast", "body": "throws on a null row"}
_MACHINE_CARD_B = {"title": "Stale comment", "body": "mentions a removed flag"}

def _reuse_enqueue(judgement_mod, *, match_id, card_a=_REUSE_CARD_A,
                   card_b=_REUSE_CARD_B, template=None, path="domain:1"):
    """Enqueue one pair; ``template`` None binds the default rubric."""
    return judgement_mod.enqueue_for_match(
        tournament_db_path=path,
        match_id=match_id,
        template_name=template or judgement_mod.DEFAULT_TEMPLATE_NAME,
        payload={"label": f"R1-{match_id}", "card_a": card_a, "card_b": card_b},
    )

def _pending_count(tmp_data_home) -> int:
    return one(tmp_data_home, "SELECT COUNT(*) FROM pending_judgement")[0]

def _fanout(judgement_mod, template="pair-wheel-v2") -> int:
    """How many rows ONE enqueue writes: one per active config."""
    return len(judgement_mod.list_active_configs(template))

def test_reuse_skips_a_pair_that_already_has_a_judgement(
    judgement_mod, tmp_data_home
):
    first = _reuse_enqueue(judgement_mod, match_id=1)
    rating_id = _judge(judgement_mod, first[0])

    redraw = _reuse_enqueue(judgement_mod, match_id=42)

    assert redraw == []
    assert redraw.existing_rating_id == rating_id
    assert redraw.pair_key == first.pair_key
    assert _pending_count(tmp_data_home) == _fanout(judgement_mod)

def test_reuse_is_order_independent_across_a_redraw(judgement_mod, tmp_data_home):
    first = _reuse_enqueue(judgement_mod, match_id=1)
    rating_id = _judge(judgement_mod, first[0])

    swapped = _reuse_enqueue(judgement_mod, match_id=43,
                             card_a=_REUSE_CARD_B, card_b=_REUSE_CARD_A)

    assert swapped == []
    assert swapped.existing_rating_id == rating_id
    assert _pending_count(tmp_data_home) == _fanout(judgement_mod)

def test_reuse_does_not_skip_a_pair_only_queued_under_another_match(
    judgement_mod, tmp_data_home
):
    """An unjudged duplicate is not reuse, but it is a repeat of a pair already waiting, so it must not double the queue."""
    first = _reuse_enqueue(judgement_mod, match_id=1)
    again = _reuse_enqueue(judgement_mod, match_id=2)
    assert first != []
    assert again == []
    assert _pending_count(tmp_data_home) == _fanout(judgement_mod)

def test_reuse_asks_again_after_a_rubric_version_bump(judgement_mod, tmp_data_home):
    """A rubric revision invalidates exactly the matches judged under the old rubric."""
    first = _reuse_enqueue(judgement_mod, match_id=1)
    _judge(judgement_mod, first[0])

    fanout = _fanout(judgement_mod)
    tpl_id = judgement_mod.register_template(
        name="pair-wheel-v2", version=judgement_mod.PAIR_WHEEL_TEMPLATE_VERSION + 1,
        output_definition=judgement_mod.PAIR_WHEEL_TEMPLATE_DEFINITION,
    )
    _human_config(tmp_data_home, tpl_id)

    bumped = _reuse_enqueue(judgement_mod, match_id=44)

    assert len(bumped) == 1
    assert bumped.pair_key != first.pair_key
    assert bumped.existing_rating_id is None
    assert _pending_count(tmp_data_home) == fanout + 1

def test_reuse_leaves_legacy_match_idempotency_unchanged(
    judgement_mod, tmp_data_home
):
    """Rows whose content cannot be snapshotted get no pair_key and stay under the (config_id, db_path, match_id) rule."""
    payload = {"label": "R1-1", "synthesis": "a conclusion with no inputs"}
    kwargs = dict(tournament_db_path="/tmp/legacy.db",
                  template_name="pair-wheel-v2", payload=payload)

    first = judgement_mod.enqueue_for_match(match_id=1, **kwargs)
    repeat = judgement_mod.enqueue_for_match(match_id=1, **kwargs)
    other_match = judgement_mod.enqueue_for_match(match_id=2, **kwargs)

    fanout = _fanout(judgement_mod)
    assert len(first) == fanout
    assert first.pair_key is None
    assert repeat == []
    assert len(other_match) == fanout
    assert _pending_count(tmp_data_home) == 2 * fanout

def _template_row(tmp_data_home, name: str):
    return query(
        tmp_data_home,
        "SELECT id, version, output_definition, langfuse_prompt_name "
        "FROM eval_template WHERE name=? ORDER BY version ASC", (name,))

def test_enqueue_binds_new_work_to_the_one_rubric(judgement_mod, tmp_data_home):
    """With no explicit template the enqueue binds the default pair rubric."""
    outcome = judgement_mod.enqueue_for_match(
        tournament_db_path="domain:7", match_id=1, payload=_AB_BODIES,
    )
    assert outcome != []
    rows = [p for p in judgement_mod.list_pending(limit=500) if p["id"] in outcome]
    assert rows
    for row in rows:
        assert row["template_name"] == "pair-wheel-v2"
        assert row["template_version"] == judgement_mod.PAIR_WHEEL_TEMPLATE_VERSION
        assert set(row["output_definition"]["verdict_enum"]) >= {
            "discard-a", "discard-b"}

def test_both_per_side_discards_are_writable_under_the_default_rubric(
    judgement_mod, tmp_data_home
):
    for verdict in ("discard-a", "discard-b"):
        pid = _pending_for_template(
            tmp_data_home, judgement_mod.DEFAULT_TEMPLATE_NAME,
            payload={"label": f"R1-{verdict}",
                     "card_a": {"title": "A", "body": f"a body {verdict}"},
                     "card_b": {"title": "B", "body": f"b body {verdict}"}})
        assert _judge(judgement_mod, pid, verdict, "high", "not a real finding")

def _enqueue_default_rubric(judgement_mod, *, match_id: int):
    return _reuse_enqueue(judgement_mod, match_id=match_id, path="domain:11",
                          card_a=_MACHINE_CARD_A, card_b=_MACHINE_CARD_B)

def _rater_types_of(tmp_data_home, pending_ids) -> dict[int, str]:
    if not pending_ids:
        return {}
    marks = ",".join("?" for _ in pending_ids)
    rows = query(
        tmp_data_home,
        f"SELECT p.id, c.rater_type FROM pending_judgement p "
        f"JOIN job_configuration c ON c.id = p.config_id "
        f"WHERE p.id IN ({marks})", tuple(pending_ids))
    return {r["id"]: r["rater_type"] for r in rows}

def _ids_by_rater(tmp_data_home, pending_ids) -> tuple[list[int], list[int]]:
    """(human ids, llm ids) among ``pending_ids``."""
    by_rater = _rater_types_of(tmp_data_home, list(pending_ids))
    return ([pid for pid, kind in by_rater.items() if kind == "human"],
            [pid for pid, kind in by_rater.items() if kind == "llm"])

def _cancel(tmp_data_home, pending_ids) -> None:
    for pid in pending_ids:
        execute(tmp_data_home,
                "UPDATE pending_judgement SET status='cancelled' WHERE id=?", (pid,))

def test_a_machine_verdict_never_forecloses_the_human_comparison(
    judgement_mod, tmp_data_home
):
    """The person who never saw the pair must still be asked; human judgements are the product."""
    first = _enqueue_default_rubric(judgement_mod, match_id=1)
    human_ids, llm_ids = _ids_by_rater(tmp_data_home, first)
    assert llm_ids and human_ids, "the default rubric must fan out to both"

    machine_rating = _judge(judgement_mod, llm_ids[0],
                            rater={"type": "llm", "model": "kimi-k3"})
    _cancel(tmp_data_home, human_ids + llm_ids[1:])

    redraw = _enqueue_default_rubric(judgement_mod, match_id=2)

    assert redraw.existing_rating_id == machine_rating
    assert sorted(_rater_types_of(tmp_data_home, list(redraw)).values()) == ["human"], (
        "a machine verdict satisfied the machine queue only; the human queue "
        "must be re-asked"
    )

def test_a_human_verdict_satisfies_the_machine_queue(
    judgement_mod, tmp_data_home
):
    """One way only: a person answered, so no model is paid to answer again."""
    first = _enqueue_default_rubric(judgement_mod, match_id=1)
    human_ids, llm_ids = _ids_by_rater(tmp_data_home, first)

    human_rating = _judge(judgement_mod, human_ids[0], "b-wins-big", "high")
    _cancel(tmp_data_home, llm_ids)

    redraw = _enqueue_default_rubric(judgement_mod, match_id=2)

    assert redraw == []
    assert redraw.existing_rating_id == human_rating

def test_a_pair_still_queued_for_a_rater_is_not_queued_twice(
    judgement_mod, tmp_data_home
):
    """Rater scoping widens the gate; it must not reopen the double-queue hole the pair key closed."""
    first = _enqueue_default_rubric(judgement_mod, match_id=1)
    again = _enqueue_default_rubric(judgement_mod, match_id=2)
    assert first != []
    assert again == []

def _write_lock_is_held(db_path) -> bool:
    """A second connection with a zero busy timeout either takes RESERVED or is told the database is locked, so this is a deterministic read of 'is a write transaction open'."""
    probe = sqlite3.connect(str(db_path), timeout=0)
    try:
        probe.execute("BEGIN IMMEDIATE")
        probe.rollback()
        return False
    except sqlite3.OperationalError as exc:
        assert "locked" in str(exc) or "busy" in str(exc), exc
        return True
    finally:
        probe.close()

def _probe_lock(judgement_mod, tmp_data_home, monkeypatch, name) -> list[bool]:
    """Wrap ``judgement_mod.<name>`` to record, per call, whether the write lock is held."""
    seen = []
    original = getattr(judgement_mod, name)

    def probing(*args, **kwargs):
        seen.append(_write_lock_is_held(tmp_data_home / "judgements.db"))
        return original(*args, **kwargs)

    monkeypatch.setattr(judgement_mod, name, probing)
    return seen

def _enqueued_row(judgement_mod, tmp_data_home, path):
    """Enqueue _AB_BODIES under ``path``; returns (outcome, the first row's config_id/trace_payload/pair_key)."""
    outcome = judgement_mod.enqueue_for_match(
        tournament_db_path=path, match_id=1, payload=_AB_BODIES,
    )
    row = one(tmp_data_home,
              "SELECT config_id, trace_payload, pair_key FROM pending_judgement "
              "WHERE id=?", (outcome[0],))
    return outcome, row

def test_an_unresolved_row_never_answers_the_lookup(judgement_mod, tmp_data_home):
    """The lookup used to fall back to a scan of score.pair_key, bypassing the revision chain and handing back a superseded rating; the pending row's resolved state is now the only gate."""
    outcome = judgement_mod.enqueue_for_match(
        tournament_db_path="domain:unresolved", match_id=1, payload=_AB_BODIES,
    )
    key = outcome.pair_key
    rating_id = _judge(judgement_mod, outcome[0])
    assert judgement_mod.find_judgement_by_pair(key) == rating_id

    _cancel(tmp_data_home, [outcome[0]])
    scores = one(
        tmp_data_home,
        "SELECT COUNT(*) FROM score WHERE pair_key=? AND rating_id=?",
        (key, rating_id),
    )[0]
    assert scores == 2, "the score rows still carry the pair key"
    assert judgement_mod.find_judgement_by_pair(key) is None, (
        "the answer came from the score table, behind the pending row's back"
    )
