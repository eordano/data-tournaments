#!/usr/bin/env python3
"""judgement-fabric v0 Python side: schema bootstrap, pending-queue helpers,
score writer, LLM-judge worker.

DB: $DATA_TOURNAMENTS_HOME/judgements.db; schema in bin/judgement_schema.sql,
shared with Elixir. ONE pair rubric, DEFAULT_TEMPLATE_NAME (pair-wheel-v2),
carries the eight-verdict vocabulary; retired rubrics are covered by
VOCABULARY_RESET_NOTICE. The no-rematch reuse gate is scoped by rater type:
a machine verdict never satisfies a human queue, a human verdict satisfies a
machine one. Each judgement writes 2 Score rows sharing a rating_id UUID; the
LiveView writes the same SQLite file directly.

CLI (debug aid; the importable functions are the real entry points):
  judgement.py init
  judgement.py list-pending [--rater-type X]
  judgement.py run-llm
  judgement.py enqueue --tournament-db P --match-id M
  judgement.py export --rubric R [--rater-type X]
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bin import dbutil
from bin import llm_config as _llm_config
from bin.cliutil import subcommands
from bin.env_loader import load_dotenv as _load_dotenv
from bin.swiss import (
    A_DISCARD_EJECTS_THE_NAMED_SIDE_ONLY_NEVER_THE_ITEM_BESIDE_IT,
    DISCARD_VERDICTS,
    EVERY_ENQUEUABLE_RUBRIC_VERDICT_MUST_SCORE_OR_THE_ENGINE_SILENTLY_READS_IT_AS_SKIP,
    pair_key,
)
from bin.swiss import known_verdicts as _engine_scored_verdicts

_load_dotenv()

SCHEMA_PATH = Path(__file__).parent / "judgement_schema.sql"

DEFAULT_JUDGE_PROMPT_NAME = "judge-instructions"

SEED_DOMAIN_BUILDER_INSTRUCTIONS = (
    "You design new card-prioritization domains. Given a one-line "
    "description of what a user wants to extract from a corpus, plus "
    "metadata about the corpus (kind + a few sample items), draft three "
    "things:\n\n"
    "  1. domain_name — short, lowercase, hyphen-separated, ≤64 chars. "
    "Reflects the *content domain*, not the corpus mechanism. Good: "
    "'memory-extraction', 'code-review-findings', 'inbox-actionables'. "
    "Bad: 'sqlite-thing', 'my-domain-1'.\n\n"
    "  2. generator_prompt — the system prompt that turns one corpus item "
    "into 0–N cards. Cards are observation/finding-shaped: each has a "
    "concise title (≤80 chars) and a body (≤400 chars) explaining the "
    "specific thing. Be explicit about what counts as a card-worthy "
    "observation in this domain, and what doesn't (so the LLM doesn't "
    "extract noise). Reference the corpus_samples so the prompt fits the "
    "actual data shape.\n\n"
    "  3. judge_prompt — the system prompt that, given two cards, picks "
    "the one more worth surfacing. Be explicit about what 'more worth "
    "surfacing' means in this specific domain (e.g. memory-extraction "
    "favors durable + generally-applicable; inbox-actionables favors "
    "time-sensitive + blocks-others). Reference the same verdict enum the "
    "judge uses (discard-a, discard-b, a-wins-big, a-wins, tie, b-wins, "
    "b-wins-big, skip), and say what makes a card in this domain worth "
    "discarding outright rather than merely losing.\n\n"
    "Both prompts should be stand-alone — they will be saved as Langfuse "
    "Prompts and used directly. Don't reference other prompts or external "
    "context the runtime won't have."
)
SEED_DOMAIN_BUILDER_PROMPT_NAME = "domain-builder"

WHEEL_POSITIONS = ("n", "ne", "e", "se", "s", "sw", "w", "nw")
JUDGEMENT_KINDS = ("pair", "single")
JUDGEMENT_SUBJECTS = ("idea", "execution")

def normalize_output_definition(outdef: dict) -> dict:
    """v2 shape with defaults (pair / ['execution'] / no wheel); never mutates the input, so stored JSON stays byte-identical."""
    out = dict(outdef or {})
    out["judgement_kind"] = out.get("judgement_kind") or "pair"
    out["subjects"] = list(out.get("subjects") or ["execution"])
    out["wheel"] = dict(out.get("wheel") or {})
    return out

def validate_output_definition(outdef: dict) -> dict:
    """Normalized v2 shape; ValueError on any rubric-shape violation."""
    norm = normalize_output_definition(outdef)
    if norm["judgement_kind"] not in JUDGEMENT_KINDS:
        raise ValueError(
            f"judgement_kind {norm['judgement_kind']!r} not in {list(JUDGEMENT_KINDS)}"
        )
    if not norm["subjects"]:
        raise ValueError("subjects must be non-empty")
    unknown_subjects = [s for s in norm["subjects"] if s not in JUDGEMENT_SUBJECTS]
    if unknown_subjects:
        raise ValueError(
            f"unknown subjects {unknown_subjects}; allowed: {list(JUDGEMENT_SUBJECTS)}"
        )
    if len(set(norm["subjects"])) != len(norm["subjects"]):
        raise ValueError(f"duplicate subjects: {norm['subjects']}")
    verdict_enum = norm.get("verdict_enum") or []
    for position, verdict in norm["wheel"].items():
        if position not in WHEEL_POSITIONS:
            raise ValueError(
                f"unknown wheel position {position!r}; allowed: {list(WHEEL_POSITIONS)}"
            )
        if verdict not in verdict_enum:
            raise ValueError(
                f"wheel verdict {verdict!r} (position {position!r}) not in "
                f"verdict_enum {verdict_enum}"
            )
    return norm

def register_template(
    *,
    name: str,
    version: int,
    output_definition: dict,
    langfuse_prompt_name: str | None = None,
    is_draft: bool = False,
) -> int:
    """Validate, then insert an eval_template row as given (no normalization on disk); returns its id."""
    validate_output_definition(output_definition)
    with dbutil.connect() as conn:
        tpl_id = conn.execute(
            "INSERT INTO eval_template(name, version, output_definition, "
            "                          langfuse_prompt_name, is_draft) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                name,
                version,
                json.dumps(output_definition),
                langfuse_prompt_name,
                1 if is_draft else 0,
            ),
        ).lastrowid
        conn.commit()
    return tpl_id

PAIR_WHEEL_TEMPLATE_NAME = "pair-wheel-v2"
PAIR_WHEEL_TEMPLATE_VERSION = 1
PAIR_WHEEL_PROMPT_NAME = "judge-instructions:pair-wheel-v2"

A_VOCABULARY_CHANGE_RENAMES_THE_RUBRIC_IT_NEVER_BUMPS_THE_VERSION = (
    "pair-wheel-v2 is a NEW rubric at version 1, not pair-wheel-v1 at version "
    "2. The verdict vocabulary is entirely different, and a name that means "
    "two different things depending on the version is discoverable only by "
    "reading eval_template. The rubric name is hashed into pair_key, so the "
    "rename invalidates every stored key -- which is the point, and what "
    "VOCABULARY_RESET_NOTICE announces."
)
PAIR_WHEEL_TEMPLATE_DEFINITION = {
    "judgement_kind": "pair",
    "subjects": ["execution"],
    "verdict_enum": [
        "discard-a",
        "discard-b",
        "a-wins-big",
        "a-wins",
        "tie",
        "b-wins",
        "b-wins-big",
        "skip",
    ],
    "confidence_enum": ["low", "mid", "high"],
    "wheel": {
        "n": "tie",
        "ne": "b-wins",
        "e": "b-wins-big",
        "se": "discard-b",
        "sw": "discard-a",
        "w": "a-wins-big",
        "nw": "a-wins",
    },
    "rationale_required": False,
    "description": (
        "Semantic-wheel pair judgement: seven wheel verdicts plus an "
        "off-wheel skip. The horizontal axis names the side the verdict is "
        "about (left A, right B); the vertical axis says what happens to it "
        "(up: surface it ahead of the other, down: eject it from the pool). "
        "South is empty on purpose -- there is no 'both are bad' verdict. "
        "Skip is deliberately off the wheel: it establishes nothing and "
        "awards no rank."
    ),
}

SKIP_IS_ON_THE_RUBRIC_BUT_OFF_THE_WHEEL_BECAUSE_IT_ESTABLISHES_NOTHING = (
    "a rater who genuinely cannot call a pairing needs somewhere to say so, "
    "or the honest answer becomes a guessed 'tie' that scores points. skip is "
    "therefore judge-facing, but it sits with the operational verdicts rather "
    "than on the wheel, and bin/swiss.py routes it through no_result(): no "
    "result row, no played count, no rank."
)
assert "skip" in PAIR_WHEEL_TEMPLATE_DEFINITION["verdict_enum"], (
    SKIP_IS_ON_THE_RUBRIC_BUT_OFF_THE_WHEEL_BECAUSE_IT_ESTABLISHES_NOTHING
)
assert "skip" not in PAIR_WHEEL_TEMPLATE_DEFINITION["wheel"].values(), (
    SKIP_IS_ON_THE_RUBRIC_BUT_OFF_THE_WHEEL_BECAUSE_IT_ESTABLISHES_NOTHING
)

THERE_IS_DELIBERATELY_NO_BOTH_ARE_BAD_VERDICT_SO_SOUTH_STAYS_EMPTY = (
    "the south position used to hold neither-good, which ejected both cards "
    "at once. A judge facing two bad items now discards ONE, and the other "
    "returns to the pool to be judged on its own next time."
)
assert "s" not in PAIR_WHEEL_TEMPLATE_DEFINITION["wheel"], (
    THERE_IS_DELIBERATELY_NO_BOTH_ARE_BAD_VERDICT_SO_SOUTH_STAYS_EMPTY
)

_PAIR_WHEEL_UNSCORED_VERDICTS = sorted(
    set(PAIR_WHEEL_TEMPLATE_DEFINITION["verdict_enum"]) - _engine_scored_verdicts()
)
assert not _PAIR_WHEEL_UNSCORED_VERDICTS, (
    f"{PAIR_WHEEL_TEMPLATE_NAME} can emit {_PAIR_WHEEL_UNSCORED_VERDICTS}, "
    f"which bin/swiss.py does not score. "
    f"{EVERY_ENQUEUABLE_RUBRIC_VERDICT_MUST_SCORE_OR_THE_ENGINE_SILENTLY_READS_IT_AS_SKIP}"
)

_PAIR_WHEEL_MISSING_DISCARDS = sorted(
    DISCARD_VERDICTS - set(PAIR_WHEEL_TEMPLATE_DEFINITION["verdict_enum"])
)
assert not _PAIR_WHEEL_MISSING_DISCARDS, (
    "the rubric the judge is handed must offer every verdict the swiss "
    "engine treats as a discard, or discard stays unreachable on the page; "
    f"missing: {_PAIR_WHEEL_MISSING_DISCARDS}. "
    f"{A_DISCARD_EJECTS_THE_NAMED_SIDE_ONLY_NEVER_THE_ITEM_BESIDE_IT}"
)

PAIR_WHEEL_JUDGE_INSTRUCTIONS = (
    "You compare two artifacts (A left, B right) and say which is more "
    "worth surfacing to a human. The verdict is relational: you are never "
    "asked how good either one is on its own.\n\n"
    "Use these criteria, weighted in this order:\n"
    "  1. Specificity - concrete > vague. An item pointing at a real file "
    "and line beats a generic platitude.\n"
    "  2. Novelty - surprising > obvious.\n"
    "  3. Actionability - leads to a clear next step > leaves the reader "
    "shrugging.\n"
    "  4. Risk/impact - flags a real problem > nice-to-have.\n\n"
    "Comparison verdicts:\n"
    "  - a-wins-big - A is much more worth surfacing\n"
    "  - a-wins - A is more worth surfacing\n"
    "  - tie - the order between them does not matter for scheduling\n"
    "  - b-wins - B is more worth surfacing\n"
    "  - b-wins-big - B is much more worth surfacing\n\n"
    "Discard verdicts eject ONE side, permanently:\n"
    "  - discard-a - A should never have been generated; it leaves the pool\n"
    "  - discard-b - B should never have been generated; it leaves the pool\n\n"
    "A discard names ONE item and touches only that item. The other one "
    "stays in the pool with nothing recorded about it and is judged again "
    "next round on its own merits - so never discard a good item because "
    "the item beside it is malformed. If BOTH are bad, discard the worse "
    "one; the other comes back and you can discard it then. A discard is "
    "not a loss and not a score of zero: zero is a real position, held by "
    "items that lost honestly.\n\n"
    "One operational verdict, off the wheel:\n"
    "  - skip - you genuinely cannot judge this pairing\n\n"
    "A skip establishes NOTHING. It awards no rank, no points and no played "
    "match to either side; both come back in a later round. Use it only when "
    "the context is missing, never as a soft 'tie' - if you can read both "
    "items and the order between them does not matter, the honest answer is "
    "'tie'.\n\n"
    "Confidence: how sure you are. Default 'mid'."
)

PAIR_IDEA_WHEEL_TEMPLATE_NAME = "pair-idea-wheel-v2"
PAIR_IDEA_WHEEL_TEMPLATE_DEFINITION = {
    **PAIR_WHEEL_TEMPLATE_DEFINITION,
    "subjects": ["idea"],
    "description": (
        "Pair judgement over IDEAS (proposals/work orders): "
        "same geometry and same vocabulary as pair-wheel-v2, but the "
        "question is which idea is more worth pursuing, not which execution "
        "is better."
    ),
}

PAIR_IDEA_WHEEL_JUDGE_INSTRUCTIONS = (
    "You compare two PROPOSALS (A left, B right) - judge the IDEA (worth "
    "pursuing?), not any execution.\n\n"
    "Verdicts, exactly as pair-wheel-v2: a-wins-big, a-wins, tie, b-wins, "
    "b-wins-big for the comparison; discard-a and discard-b to eject ONE "
    "side permanently; skip when you genuinely cannot judge. A discard names "
    "one item and touches only that item - the other returns to the pool and "
    "is judged again on its own merits. A skip establishes nothing about "
    "either side and awards no rank.\n\n"
    "Confidence: how sure you are. Default 'mid'."
)

SINGLE_IDEA_TEMPLATE_NAME = "single-idea-v1"
SINGLE_IDEA_TEMPLATE_DEFINITION = {
    "judgement_kind": "single",
    "subjects": ["idea"],
    "verdict_enum": [
        "important",
        "promising",
        "needs-evidence",
        "not-worth-pursuing",
        "invalid",
        "skip",
    ],
    "confidence_enum": ["low", "mid", "high"],
    "wheel": {
        "n": "important",
        "ne": "promising",
        "se": "not-worth-pursuing",
        "s": "invalid",
    },
    "rationale_required": False,
    "description": (
        "Absolute judgement of ONE artifact's IDEA: is this proposal worth "
        "pursuing? Vertical-axis wheel (needs-evidence and skip off-wheel)."
    ),
}

SINGLE_IDEA_JUDGE_INSTRUCTIONS = (
    "You judge ONE artifact on its IDEA: is the underlying proposal worth "
    "pursuing, independent of how well this exact artifact executes it?\n\n"
    "Verdicts:\n"
    "  - important — pursuing this clearly matters\n"
    "  - promising — worth pursuing, not obviously critical\n"
    "  - needs-evidence — cannot call it without more supporting evidence\n"
    "  - not-worth-pursuing — a real idea, but not worth the effort\n"
    "  - invalid — the premise is wrong or incoherent\n"
    "  - skip — you genuinely cannot judge (insufficient context)\n\n"
    "Confidence: how sure you are. Default 'mid'."
)

SINGLE_EXECUTION_TEMPLATE_NAME = "single-execution-v1"
SINGLE_EXECUTION_TEMPLATE_DEFINITION = {
    "judgement_kind": "single",
    "subjects": ["execution"],
    "verdict_enum": [
        "approve",
        "approve-with-notes",
        "revise",
        "reject-invalid",
        "skip",
    ],
    "confidence_enum": ["low", "mid", "high"],
    "wheel": {
        "n": "approve",
        "ne": "approve-with-notes",
        "se": "revise",
        "s": "reject-invalid",
    },
    "rationale_required": False,
    "description": (
        "Absolute judgement of ONE artifact's EXECUTION: is this exact "
        "artifact good? Vertical-axis wheel (skip off-wheel)."
    ),
}

SINGLE_EXECUTION_JUDGE_INSTRUCTIONS = (
    "You judge ONE artifact on its EXECUTION: is this exact artifact good, "
    "taking the idea behind it as given?\n\n"
    "Verdicts:\n"
    "  - approve — ship it as-is\n"
    "  - approve-with-notes — acceptable; note the caveats in your rationale\n"
    "  - revise — the direction is right but this execution needs rework\n"
    "  - reject-invalid — this execution is wrong or broken\n"
    "  - skip — you genuinely cannot judge (insufficient context)\n\n"
    "Confidence: how sure you are. Default 'mid'."
)

WHEEL_SEED_TEMPLATES = tuple(
    (name, version, definition, f"{DEFAULT_JUDGE_PROMPT_NAME}:{name}", instructions)
    for name, version, definition, instructions in (
        (PAIR_WHEEL_TEMPLATE_NAME, PAIR_WHEEL_TEMPLATE_VERSION,
         PAIR_WHEEL_TEMPLATE_DEFINITION, PAIR_WHEEL_JUDGE_INSTRUCTIONS),
        (PAIR_IDEA_WHEEL_TEMPLATE_NAME, 1,
         PAIR_IDEA_WHEEL_TEMPLATE_DEFINITION, PAIR_IDEA_WHEEL_JUDGE_INSTRUCTIONS),
        (SINGLE_IDEA_TEMPLATE_NAME, 1,
         SINGLE_IDEA_TEMPLATE_DEFINITION, SINGLE_IDEA_JUDGE_INSTRUCTIONS),
        (SINGLE_EXECUTION_TEMPLATE_NAME, 1,
         SINGLE_EXECUTION_TEMPLATE_DEFINITION, SINGLE_EXECUTION_JUDGE_INSTRUCTIONS),
    )
)

DEFAULT_TEMPLATE_NAME = PAIR_WHEEL_TEMPLATE_NAME

VOCABULARY_RESET = "pair-wheel-v2-vocabulary-reset"

RETIRED_BY_THE_VOCABULARY_RESET = (
    ("card-prioritizer-v0", None),
    ("card-prioritizer-v1", None),
    ("pair-wheel-v1", None),
    ("pair-idea-wheel-v1", None),
)

VOCABULARY_RESET_NOTICE = (
    "{reset}: {ratings} judgement(s) in {db} were made under a rubric this "
    "reset retired ({rubrics}). card-prioritizer-v0, card-prioritizer-v1, "
    "pair-wheel-v1 and pair-idea-wheel-v1 are DELETED; the pair rubrics are "
    "now {pair_rubric} and {idea_rubric}, both at version {version}, and they "
    "carry a different verdict vocabulary. Every pair_key stored before the "
    "reset -- which hashes the rubric NAME and version -- no longer joins. "
    "Those pairs will be asked again from scratch, and NOTHING is "
    "backfilled. This is a deliberate abandonment of the old corpus, not "
    "data loss: the old rows are still on disk and still mean exactly what "
    "they meant under the vocabulary they were judged with."
)

THE_RESET_NOTICE_NAMES_THE_RUBRIC_THE_OPERATOR_WILL_ACTUALLY_FIND_ON_DISK = (
    "an abandonment notice that names a rubric nobody seeded sends the "
    "operator looking for rows that do not exist, so the notice interpolates "
    "the registered constants instead of spelling the new names out."
)
assert "{pair_rubric}" in VOCABULARY_RESET_NOTICE, (
    THE_RESET_NOTICE_NAMES_THE_RUBRIC_THE_OPERATOR_WILL_ACTUALLY_FIND_ON_DISK
)

FRONTIER_OPENROUTER_MODELS = _llm_config.FRONTIER_OPENROUTER_MODELS

ONE_MACHINE_OPINION_IS_ENOUGH_TO_DISAGREE_WITH_A_HUMAN = (
    "the machine panel exists to produce human-versus-machine disagreement, "
    "and one machine opinion produces it. Three fanned every enqueue out to "
    "1 human + 3 machine rows -- roughly 288 machine judgements for a "
    "33-item campaign -- buying a second and third opinion nothing reads. "
    "Widen it by taking a longer slice of FRONTIER_OPENROUTER_MODELS the day "
    "something consumes the spread; the sync below archives whatever falls "
    "outside the slice, so narrowing and widening are the same one-line edit."
)

def _default_judge_config(model: str | None = None) -> dict:
    return _llm_config.judge_config(model).as_dict()

DEFAULT_LLM_CONFIG = _default_judge_config()

def init_db() -> None:
    """Create the fabric DB and seed the rubrics; idempotent. The first run pushes the judge instructions to Langfuse Prompts (bin/prompts.push); a database holding judgements under a retired rubric records and prints VOCABULARY_RESET_NOTICE to stderr once. Nothing is migrated or backfilled."""
    dbutil.data_home().mkdir(parents=True, exist_ok=True)
    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    with dbutil.connect() as conn:
        conn.executescript(schema_sql)
        _migrate_pending_judgement(conn)
        from bin import optimizer_runs as _optimizer_runs
        _optimizer_runs.init()
        created = _seed_wheel_templates(conn)
        if PAIR_WHEEL_TEMPLATE_NAME in created:
            from bin import prompts as _prompts
            for name, text in (
                (DEFAULT_JUDGE_PROMPT_NAME, PAIR_WHEEL_JUDGE_INSTRUCTIONS),
                (SEED_DOMAIN_BUILDER_PROMPT_NAME, SEED_DOMAIN_BUILDER_INSTRUCTIONS),
            ):
                _prompts.push(name, text, labels=["production"])
        _sync_default_llm_configs(
            conn, _template_id(conn, PAIR_WHEEL_TEMPLATE_NAME,
                               PAIR_WHEEL_TEMPLATE_VERSION)
        )
        announce_vocabulary_reset(conn)

_TEMPLATE_ID_SQL = "SELECT id FROM eval_template WHERE name=? AND version=?"

def _existing_template(conn: sqlite3.Connection, name: str, version: int):
    return conn.execute(_TEMPLATE_ID_SQL, (name, version)).fetchone()

def _template_id(conn: sqlite3.Connection, name: str, version: int) -> int:
    row = conn.execute(_TEMPLATE_ID_SQL, (name, version)).fetchone()
    if row is None:
        raise LookupError(f"no template: {name} v{version}")
    return row["id"]

def retired_corpus(conn: sqlite3.Connection) -> dict[str, int]:
    """Ratings held under a retired rubric, keyed "name vN"; empty on a fresh install."""
    found: dict[str, int] = {}
    rows = conn.execute(
        "SELECT t.name AS name, t.version AS version, "
        "       COUNT(DISTINCT s.rating_id) AS ratings "
        "FROM score s JOIN eval_template t ON t.id = s.template_id "
        "GROUP BY t.name, t.version"
    ).fetchall()
    for row in rows:
        for name, version in RETIRED_BY_THE_VOCABULARY_RESET:
            if row["name"] == name and version in (None, row["version"]):
                found[f"{row['name']} v{row['version']}"] = row["ratings"]
    return found

def announce_vocabulary_reset(conn: sqlite3.Connection) -> str | None:
    """Record (immutable ledger row) and print the reset notice once per database."""
    if conn.execute(
        "SELECT 1 FROM operator_notice WHERE name=?", (VOCABULARY_RESET,)
    ).fetchone():
        return None
    found = retired_corpus(conn)
    if not found:
        return None
    notice = VOCABULARY_RESET_NOTICE.format(
        reset=VOCABULARY_RESET,
        ratings=sum(found.values()),
        db=dbutil.db_path(),
        rubrics=", ".join(sorted(found)),
        pair_rubric=PAIR_WHEEL_TEMPLATE_NAME,
        idea_rubric=PAIR_IDEA_WHEEL_TEMPLATE_NAME,
        version=PAIR_WHEEL_TEMPLATE_VERSION,
    )
    inserted = conn.execute(
        "INSERT OR IGNORE INTO operator_notice(name,detail) VALUES (?,?)",
        (VOCABULARY_RESET, notice),
    ).rowcount
    if not inserted:
        return None
    print(notice, file=sys.stderr)
    return notice

def _seed_wheel_templates(conn: sqlite3.Connection) -> set[str]:
    """Seed every registered rubric; returns the names created. Existence check and INSERT share ONE ``BEGIN IMMEDIATE`` (UNIQUE(name, version) would abort a concurrent init_db otherwise); the Langfuse push runs after the commit."""
    from bin import prompts as _prompts

    created: set[str] = set()
    pushes: list[tuple[str, str]] = []
    for name, version, definition, prompt_name, instructions in WHEEL_SEED_TEMPLATES:
        validate_output_definition(definition)
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = _existing_template(conn, name, version)
            if existing is None:
                tpl_id = conn.execute(
                    "INSERT INTO eval_template(name, version, output_definition, "
                    "                          langfuse_prompt_name) "
                    "VALUES (?, ?, ?, ?)",
                    (name, version, json.dumps(definition), prompt_name),
                ).lastrowid
                conn.execute(
                    "INSERT INTO job_configuration(template_id, rater_type, "
                    "rater_config) VALUES (?, 'human', '{}')",
                    (tpl_id,),
                )
                created.add(name)
                pushes.append((prompt_name, instructions))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    for prompt_name, instructions in pushes:
        _prompts.push(prompt_name, instructions, labels=["production"])
    return created

def _sync_default_llm_configs(conn: sqlite3.Connection, template_id: int) -> None:
    """Select one canonical full-config row without rewriting queued provenance."""
    desired = json.dumps(
        _default_judge_config(), sort_keys=True, separators=(",", ":")
    )
    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            "SELECT id, rater_config FROM job_configuration "
            "WHERE template_id=? AND rater_type='llm' AND status='active' "
            "ORDER BY id",
            (template_id,),
        ).fetchall()
        keep_id = None
        stale: list[sqlite3.Row] = []
        for row in rows:
            try:
                canonical = json.dumps(
                    json.loads(row["rater_config"]),
                    sort_keys=True,
                    separators=(",", ":"),
                )
            except (TypeError, json.JSONDecodeError):
                canonical = ""
            if canonical == desired and keep_id is None:
                keep_id = int(row["id"])
            else:
                stale.append(row)

        if keep_id is None:
            keep_id = int(
                conn.execute(
                    "INSERT INTO job_configuration"
                    "(template_id,rater_type,rater_config) VALUES (?,'llm',?)",
                    (template_id, desired),
                ).lastrowid
            )

        for row in stale:
            _requeue_pending_for_config(
                conn,
                old_config_id=int(row["id"]),
                new_config_id=keep_id,
            )
        if stale:
            placeholders = ",".join("?" for _ in stale)
            conn.execute(
                f"UPDATE job_configuration SET status='archived' "
                f"WHERE id IN ({placeholders})",
                [int(row["id"]) for row in stale],
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _requeue_pending_for_config(
    conn: sqlite3.Connection, *, old_config_id: int, new_config_id: int
) -> None:
    """Supersede pending work under a retired provider with append-only lineage."""
    reason = "provider configuration superseded; requeued without rebinding provenance"
    rows = conn.execute(
        "SELECT id,tournament_db_path,match_id,trace_id,trace_payload,pair_key,"
        "content_a,content_b,domain_id FROM pending_judgement "
        "WHERE config_id=? AND status='pending' ORDER BY id",
        (old_config_id,),
    ).fetchall()
    for row in rows:
        existing = conn.execute(
            "SELECT id FROM pending_judgement WHERE config_id=? "
            "AND status IN ('pending','done') "
            "AND pair_key IS ? AND tournament_db_path=? AND match_id=? "
            "AND trace_id IS ? AND trace_payload=? AND content_a IS ? "
            "AND content_b IS ? AND domain_id IS ? "
            "ORDER BY CASE status WHEN 'done' THEN 0 ELSE 1 END,id LIMIT 1",
            (
                new_config_id,
                row["pair_key"],
                row["tournament_db_path"],
                row["match_id"],
                row["trace_id"],
                row["trace_payload"],
                row["content_a"],
                row["content_b"],
                row["domain_id"],
            ),
        ).fetchone()
        if existing is None:
            new_pending_id = int(
                conn.execute(
                    "INSERT INTO pending_judgement("
                    "config_id,tournament_db_path,match_id,trace_id,trace_payload,"
                    "pair_key,content_a,content_b,domain_id) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        new_config_id,
                        row["tournament_db_path"],
                        row["match_id"],
                        row["trace_id"],
                        row["trace_payload"],
                        row["pair_key"],
                        row["content_a"],
                        row["content_b"],
                        row["domain_id"],
                    ),
                ).lastrowid
            )
        else:
            new_pending_id = int(existing["id"])
        conn.execute(
            "UPDATE pending_judgement SET status='superseded',error_message=?,"
            "completed_at=? WHERE id=? AND status='pending'",
            (reason, dbutil.now_sql(), int(row["id"])),
        )
        conn.execute(
            "INSERT INTO pending_judgement_requeue("
            "old_pending_id,new_pending_id,old_config_id,new_config_id,reason) "
            "VALUES (?,?,?,?,?)",
            (int(row["id"]), new_pending_id, old_config_id, new_config_id, reason),
        )

_PENDING_JOIN = (
    "FROM pending_judgement p "
    "JOIN job_configuration c ON c.id = p.config_id "
    "JOIN eval_template t ON t.id = c.template_id"
)

_POST_V0_COLUMNS = (
    ("pending_judgement", "domain_id", "INTEGER REFERENCES domain(id)"),
    ("pending_judgement", "pair_key", "TEXT"),
    ("pending_judgement", "content_a", "TEXT"),
    ("pending_judgement", "content_b", "TEXT"),
    ("score", "pair_key", "TEXT"),
)

_POST_V0_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_pending_pair_key "
    "ON pending_judgement(pair_key)",
    "CREATE INDEX IF NOT EXISTS idx_score_pair_key ON score(pair_key)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_pending_one_open_row_per_config_pair "
    "ON pending_judgement(config_id, pair_key) "
    "WHERE status='pending' AND pair_key IS NOT NULL",
)

_PENDING_REQUEUE_CONSISTENCY_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS pending_judgement_requeue_consistent
  BEFORE INSERT ON pending_judgement_requeue
  WHEN NOT EXISTS (
    SELECT 1
      FROM pending_judgement old_p
      JOIN pending_judgement new_p
        ON new_p.id = NEW.new_pending_id
     WHERE old_p.id = NEW.old_pending_id
       AND old_p.config_id = NEW.old_config_id
       AND new_p.config_id = NEW.new_config_id
       AND old_p.status = 'superseded'
       AND new_p.status IN ('pending', 'done')
       AND new_p.pair_key IS old_p.pair_key
       AND new_p.tournament_db_path = old_p.tournament_db_path
       AND new_p.match_id = old_p.match_id
       AND new_p.trace_id IS old_p.trace_id
       AND new_p.trace_payload = old_p.trace_payload
       AND new_p.content_a IS old_p.content_a
       AND new_p.content_b IS old_p.content_b
       AND new_p.domain_id IS old_p.domain_id
  )
  BEGIN
    SELECT RAISE(ABORT, 'pending judgement requeue lineage is inconsistent');
  END
"""

def _migrate_pending_judgement(conn) -> None:
    """Add post-v0 columns before installing triggers that reference them."""
    for table, column, decl in _POST_V0_COLUMNS:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    for ddl in _POST_V0_INDEXES:
        conn.execute(ddl)
    conn.execute(_PENDING_REQUEUE_CONSISTENCY_TRIGGER)
    conn.commit()
    backfill_pair_keys(conn)

def backfill_pair_keys(conn=None) -> int:
    """Snapshot + pair key for every pair-shaped row with NULL pair_key; non-pair rows (single-subject, byes) stay NULL. Returns rows keyed."""
    if conn is None:
        with dbutil.connect() as own:
            return backfill_pair_keys(own)
    rows = conn.execute(
        "SELECT p.id, p.trace_payload, p.content_a, p.content_b, "
        "       t.name AS rubric, t.version AS rubric_version "
        f"{_PENDING_JOIN} WHERE p.pair_key IS NULL"
    ).fetchall()
    keyed = 0
    for row in rows:
        try:
            payload = json.loads(row["trace_payload"] or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        content_a = row["content_a"]
        content_b = row["content_b"]
        if content_a is None or content_b is None:
            content_a, content_b = snapshot_pair(payload)
        if content_a is None or content_b is None:
            continue
        key = pair_key(content_a, content_b, row["rubric"], row["rubric_version"])
        conn.execute(
            "UPDATE pending_judgement SET pair_key=?, content_a=?, content_b=? "
            "WHERE id=?",
            (key, content_a, content_b, row["id"]),
        )
        keyed += 1
    conn.execute(
        "UPDATE score SET pair_key = ("
        "  SELECT p.pair_key FROM pending_judgement p WHERE p.id = score.pending_id"
        ") WHERE pair_key IS NULL AND pending_id IS NOT NULL"
    )
    conn.commit()
    return keyed

def get_template(name: str, version: int | None = None) -> dict:
    """Fetch a template by name (latest non-draft version if version is None)."""
    where, params = (
        ("is_draft=0", (name,)) if version is None else ("version=?", (name, version))
    )
    with dbutil.connect(readonly=True) as conn:
        row = conn.execute(
            "SELECT id, name, version, output_definition FROM eval_template "
            f"WHERE name=? AND {where} ORDER BY version DESC LIMIT 1",
            params,
        ).fetchone()
        if row is None:
            raise LookupError(f"no template: {name} v{version}")
        return {
            "id": row["id"],
            "name": row["name"],
            "version": row["version"],
            "output_definition": normalize_output_definition(
                json.loads(row["output_definition"])
            ),
        }

def list_active_configs(template_name: str) -> list[dict]:
    """Active job configurations for a given rubric, by name."""
    tpl = get_template(template_name)
    with dbutil.connect(readonly=True) as conn:
        rows = conn.execute(
            "SELECT id, template_id, rater_type, rater_config, sampling, status "
            "FROM job_configuration WHERE template_id=? AND status='active'",
            (tpl["id"],),
        ).fetchall()
        return [{**dict(r), "rater_config": json.loads(r["rater_config"])} for r in rows]

SNAPSHOT_MAX_CHARS = 200_000

def _side_snapshot(card: Any, ref: Any) -> str | None:
    """The judged text of one side, or None; an unreadable ref yields None, not the ref string (a pair keyed by filename would collide with every other unreadable ref of that name)."""
    if isinstance(card, dict):
        text = card.get("body") or card.get("text") or card.get("title")
        if text:
            return str(text)[:SNAPSHOT_MAX_CHARS]
    if isinstance(ref, str) and ref.strip():
        try:
            path = Path(ref)
            if path.is_file():
                return path.read_text(encoding="utf-8", errors="replace")[:SNAPSHOT_MAX_CHARS]
        except (OSError, ValueError):
            pass
    return None

def _sides(payload: dict, stored=(None, None)) -> tuple:
    """Per side, the stored content or else a fresh snapshot of the payload's card/input."""
    return tuple(
        s if s is not None
        else _side_snapshot(payload.get(f"card_{k}"), payload.get(f"input_{k}"))
        for k, s in zip("ab", stored)
    )

def snapshot_pair(payload: dict) -> tuple[str | None, str | None]:
    """The two texts judged, read ONCE at enqueue time (card rows carry content; match rows carry a file ref). (None, None) for non-pair payloads."""
    if not isinstance(payload, dict):
        return None, None
    a, b = _sides(payload)
    if a is None or b is None:
        return None, None
    return a, b

REUSE_SATISFIED_BY: dict[str, tuple[str, ...]] = {
    "human": ("human",),
    "llm": ("human", "llm"),
}

def satisfying_rater_types(rater_type: str) -> tuple[str, ...]:
    """Rater types whose verdicts satisfy ``rater_type``'s queue: a human verdict stands in for a machine one, never the reverse (docs/design/priority-tournament.md); any other type only by itself."""
    return REUSE_SATISFIED_BY.get(rater_type, (rater_type,))

def _rating_rater_types(conn, rating_id: str) -> set[str]:
    """The rater types recorded on one rating's score rows."""
    types: set[str] = set()
    for row in conn.execute(
        "SELECT metadata FROM score WHERE rating_id=?", (rating_id,)
    ):
        try:
            meta = json.loads(row["metadata"] or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        rater_type = (meta.get("rater") or {}).get("type")
        if rater_type:
            types.add(rater_type)
    return types

def _find_judgement_by_pair(conn, key: str,
                            rater_types: Sequence[str] | None = None
                            ) -> str | None:
    """Rating in effect for this pair, read from RESOLVED pending rows only: answering from score would bypass the revision chain."""
    wanted = set(rater_types) if rater_types is not None else None
    for row in conn.execute(
        "SELECT id, rating_id FROM pending_judgement "
        "WHERE pair_key=? AND status='done' AND rating_id IS NOT NULL "
        "ORDER BY completed_at ASC, id ASC",
        (key,),
    ).fetchall():
        rating_id = _effective_rating_id(conn, row["id"]) or row["rating_id"]
        if wanted is None or _rating_rater_types(conn, rating_id) & wanted:
            return rating_id
    return None

def find_judgement_by_pair(key: str, *,
                           for_rater_type: str | None = None
                           ) -> str | None:
    """rating_id in effect for this content pair (follows the revision chain), or None. Key via ``pair_key(content_a, content_b, rubric_id, rubric_version)``; ``for_rater_type`` None asks "has anybody judged this", 'human' asks "has a PERSON", the no-rematch rule's question."""
    rater_types = (
        None if for_rater_type is None else satisfying_rater_types(for_rater_type)
    )
    with dbutil.connect(readonly=True) as conn:
        return _find_judgement_by_pair(conn, key, rater_types)

class EnqueueOutcome(list):
    """Inserted pending ids plus ``pair_key``/``existing_rating_id``; the reuse gate is per rater type, so a non-empty list and a non-null ``existing_rating_id`` can coexist."""

    def __init__(self, pending_ids=(), *, pair_key: str | None = None,
                 existing_rating_id: str | None = None):
        super().__init__(pending_ids)
        self.pair_key = pair_key
        self.existing_rating_id = existing_rating_id

def enqueue_for_match(
    *,
    tournament_db_path: str,
    match_id: int,
    template_name: str = DEFAULT_TEMPLATE_NAME,
    trace_id: str | None = None,
    payload: dict | None = None,
    domain_id: int | None = None,
) -> EnqueueOutcome:
    """One pending row per active config on this rubric. A row is withheld when the pair already has a completed judgement THAT RATER TYPE accepts (:func:`satisfying_rater_types`; existing_rating_id is that rating), is already queued unresolved for the config, or (config_id, tournament_db_path, match_id) exists (the rule still governing rows whose content could not be snapshotted). SELECTs and INSERT share ONE ``BEGIN IMMEDIATE`` (backed by ``idx_pending_one_open_row_per_config_pair``): read unlocked, two concurrent enqueues both insert and the same person is asked twice. ``payload`` overrides the tournament-DB read."""
    if payload is None:
        payload = _trace_payload(tournament_db_path, match_id)
    if payload is None:
        return EnqueueOutcome()
    template = get_template(template_name)
    content_a, content_b = snapshot_pair(payload)
    key = (
        pair_key(content_a, content_b, template["name"], template["version"])
        if content_a is not None and content_b is not None
        else None
    )
    configs = list_active_configs(template_name)
    inserted: list[int] = []
    prior_by_rater: dict[str, str | None] = {}
    reused: str | None = None
    with dbutil.connect() as conn:
        def queued(where: str, *params) -> bool:
            return conn.execute(
                f"SELECT id FROM pending_judgement WHERE config_id=? AND {where}", params
            ).fetchone() is not None

        conn.execute("BEGIN IMMEDIATE")
        try:
            for cfg in configs:
                rater_type = cfg["rater_type"]
                if key is not None and rater_type not in prior_by_rater:
                    prior_by_rater[rater_type] = _find_judgement_by_pair(
                        conn, key, satisfying_rater_types(rater_type)
                    )
                prior = prior_by_rater.get(rater_type)
                if prior is not None:
                    reused = reused or prior
                    continue
                if queued("tournament_db_path=? AND match_id=?",
                          cfg["id"], tournament_db_path, match_id):
                    continue
                if key is not None and queued("pair_key=? AND status='pending'",
                                              cfg["id"], key):
                    continue
                pid = conn.execute(
                    "INSERT INTO pending_judgement(config_id, tournament_db_path, "
                    "match_id, trace_id, trace_payload, pair_key, content_a, "
                    "content_b, domain_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        cfg["id"],
                        tournament_db_path,
                        match_id,
                        trace_id,
                        json.dumps(payload),
                        key,
                        content_a,
                        content_b,
                        domain_id,
                    ),
                ).lastrowid
                inserted.append(pid)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return EnqueueOutcome(inserted, pair_key=key, existing_rating_id=reused)

def _trace_payload(tournament_db_path: str, match_id: int) -> dict | None:
    """Read the match row from the tournament DB and shape it for raters."""
    if not Path(tournament_db_path).exists():
        return None
    conn = sqlite3.connect(f"file:{tournament_db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    core = "SELECT id, round, slot, input_a, input_b, is_bye, conclusion"
    try:
        row = conn.execute(
            f"{core}, synthesis, winner_id, winner_reasoning, trace_id "
            "FROM matches WHERE id=?",
            (match_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        row = conn.execute(f"{core} FROM matches WHERE id=?", (match_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    payload = {
        "match_id": row["id"],
        "label": f"R{row['round']}-{row['slot'] + 1}",
        "round": row["round"],
        "slot": row["slot"],
        "input_a": row["input_a"],
        "input_b": row["input_b"],
        "is_bye": bool(row["is_bye"]),
        "conclusion": row["conclusion"],
    }
    for field in ("synthesis", "winner_id", "winner_reasoning", "trace_id"):
        try:
            payload[field] = row[field]
        except (IndexError, KeyError):
            payload[field] = None
    return payload

def list_pending(rater_type: str | None = None, limit: int = 50) -> list[dict]:
    """Return pending rows, optionally filtered to one rater type."""
    sql = (
        "SELECT p.id, p.config_id, p.tournament_db_path, p.match_id, "
        "       p.trace_id, p.trace_payload, p.pair_key, "
        "       c.rater_type, c.rater_config, "
        "       t.name AS template_name, t.version AS template_version, "
        "       t.output_definition, d.name AS domain_name, "
        "       d.description AS domain_description, "
        "       d.judge_prompt AS judge_prompt_name, p.created_at "
        f"{_PENDING_JOIN} "
        "LEFT JOIN domain d ON d.id = p.domain_id "
        "WHERE p.status='pending' "
    )
    params: list[Any] = []
    if rater_type is not None:
        sql += "AND c.rater_type=? "
        params.append(rater_type)
    sql += "ORDER BY p.created_at ASC LIMIT ?"
    params.append(limit)
    with dbutil.connect(readonly=True) as conn:
        return [
            {
                **dict(r),
                "trace_payload": json.loads(r["trace_payload"]),
                "rater_config": json.loads(r["rater_config"]),
                "output_definition": normalize_output_definition(
                    json.loads(r["output_definition"])
                ),
            }
            for r in conn.execute(sql, tuple(params)).fetchall()
        ]

_PENDING_ROW_SQL = (
    "SELECT p.id, p.config_id, p.tournament_db_path, p.match_id, "
    "       p.trace_id, p.pair_key, p.status, c.template_id, "
    f"       t.version AS template_version, t.output_definition {_PENDING_JOIN} "
    "WHERE p.id=?"
)

def _pending_row(conn, pending_id: int) -> sqlite3.Row:
    prow = conn.execute(_PENDING_ROW_SQL, (pending_id,)).fetchone()
    if prow is None:
        raise LookupError(f"pending {pending_id} not found")
    return prow

def _write_rating(
    conn,
    prow,
    rating_id: str,
    rater: dict,
    verdict: str | None,
    confidence: str | None,
    rationale: str | None,
    subject_verdicts: dict | None,
) -> None:
    """THE single validation + score-writing path for write_judgement and revise_judgement: normalize the output_definition, resolve legacy single-subject vs subject_verdicts, validate every entry (ValueError on any rubric violation), then insert per-subject verdict + confidence rows under one rating_id; old rows are never touched."""
    outdef = normalize_output_definition(json.loads(prow["output_definition"]))
    subjects = outdef["subjects"]
    verdict_enum = outdef.get("verdict_enum") or []
    confidence_enum = outdef.get("confidence_enum") or ["low", "mid", "high"]
    rationale_required = outdef.get("rationale_required", False)

    if subject_verdicts is None:
        if len(subjects) > 1:
            raise ValueError(
                f"template declares subjects {subjects}; pass "
                "subject_verdicts covering all of them"
            )
        if verdict is None or confidence is None:
            raise ValueError("verdict and confidence are required")
        entries = [(None, verdict, confidence, rationale)]
    else:
        if verdict is not None or confidence is not None:
            raise ValueError(
                "pass either verdict/confidence or subject_verdicts, not both"
            )
        missing = [s for s in subjects if s not in subject_verdicts]
        if missing:
            raise ValueError(
                f"subject_verdicts missing required subjects: {missing} "
                f"(template declares {subjects})"
            )
        extra = [s for s in subject_verdicts if s not in subjects]
        if extra:
            raise ValueError(
                f"subject_verdicts has undeclared subjects: {extra} "
                f"(template declares {subjects})"
            )
        entries = [
            (s, *(subject_verdicts[s].get(k)
                  for k in ("verdict", "confidence", "rationale")))
            for s in subjects
        ]

    for subj, v, c, r in entries:
        label = f"subject {subj!r}: " if subj is not None else ""
        if v not in verdict_enum:
            raise ValueError(
                f"{label}verdict {v!r} not in rubric enum {verdict_enum}"
            )
        if c not in confidence_enum:
            raise ValueError(
                f"{label}confidence {c!r} not in {confidence_enum}"
            )
        if rationale_required and not (r or "").strip():
            raise ValueError(f"{label}rubric requires rationale; got empty")

    common = (
        rating_id,
        prow["id"],
        prow["template_id"],
        prow["template_version"],
    )
    trace = (prow["tournament_db_path"], prow["match_id"], prow["trace_id"],
             prow["pair_key"])
    for subj, v, c, r in entries:
        prefix = f"judgement.{subj}." if subj is not None else "judgement."
        verdict_meta = {"rater": rater}
        if r:
            verdict_meta["rationale"] = r
        for name, value, meta in (("verdict", v, verdict_meta),
                                  ("confidence", c, {"rater": rater})):
            conn.execute(
                "INSERT INTO score(rating_id, pending_id, template_id, "
                "  rubric_version, name, data_type, value, metadata, "
                "  tournament_db_path, match_id, trace_id, pair_key) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (*common, f"{prefix}{name}", "CATEGORICAL",
                 value, json.dumps(meta), *trace),
            )

def write_judgement(
    *,
    pending_id: int,
    verdict: str | None = None,
    confidence: str | None = None,
    rationale: str | None = None,
    rater: dict,
    subject_verdicts: dict | None = None,
) -> str:
    """Write Score rows for one judgement and mark the pending row done; returns the rating_id. ``rater`` is ``{type, ...identity}``. Legacy shape (single-subject templates): verdict/confidence[/rationale] -> 'judgement.verdict' / 'judgement.confidence'. Subject-aware shape: ``subject_verdicts`` {subject: {verdict, confidence, rationale}} -> 'judgement.<subject>.verdict' / '.confidence' under the SAME rating_id; REQUIRED, with every declared subject present, when the template declares several."""
    rating_id = str(uuid.uuid4())
    with dbutil.connect() as conn:
        prow = _pending_row(conn, pending_id)
        if prow["status"] != "pending":
            raise RuntimeError(f"pending {pending_id} already resolved")
        _write_rating(conn, prow, rating_id, rater,
                      verdict, confidence, rationale, subject_verdicts)
        cur = conn.execute(
            "UPDATE pending_judgement SET status='done', rating_id=?, "
            "completed_at=? WHERE id=? AND status='pending'",
            (rating_id, dbutil.now_sql(), pending_id),
        )
        if cur.rowcount != 1:
            raise RuntimeError(f"pending {pending_id} already resolved")
        conn.commit()
    return rating_id

def _revision_chain_rows(conn, pending_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, pending_id, previous_rating_id, new_rating_id, "
        "       revised_by, reason, created_at "
        "FROM judgement_revision WHERE pending_id=? ORDER BY id ASC",
        (pending_id,),
    ).fetchall()

def _effective_rating_id(conn, pending_id: int) -> str | None:
    """Tip of the revision chain: pending.rating_id without revisions, else the LAST revision's new_rating_id."""
    prow = conn.execute(
        "SELECT rating_id FROM pending_judgement WHERE id=?", (pending_id,)
    ).fetchone()
    if prow is None:
        return None
    revisions = _revision_chain_rows(conn, pending_id)
    return revisions[-1]["new_rating_id"] if revisions else prow["rating_id"]

def effective_rating_id(pending_id: int) -> str | None:
    """rating_id in effect for a pending (tip of the revision chain); None for unresolved rows."""
    with dbutil.connect(readonly=True) as conn:
        return _effective_rating_id(conn, pending_id)

def get_revision_chain(pending_id: int) -> list[dict]:
    """[{rating_id, revised_by, reason, created_at}, ...], original first (revised_by/reason None, created_at = completed_at), tip last; [] when unrated."""
    with dbutil.connect(readonly=True) as conn:
        prow = conn.execute(
            "SELECT rating_id, completed_at FROM pending_judgement WHERE id=?",
            (pending_id,),
        ).fetchone()
        if prow is None or prow["rating_id"] is None:
            return []
        return [{"rating_id": prow["rating_id"], "revised_by": None,
                 "reason": None, "created_at": prow["completed_at"]}] + [
            {"rating_id": rev["new_rating_id"], "revised_by": rev["revised_by"],
             "reason": rev["reason"], "created_at": rev["created_at"]}
            for rev in _revision_chain_rows(conn, pending_id)
        ]

def revise_judgement(
    pending_id: int,
    *,
    previous_rating_id: str,
    revised_by: str,
    reason: str,
    rater: dict,
    verdict: str | None = None,
    confidence: str | None = None,
    rationale: str | None = None,
    subject_verdicts: dict | None = None,
) -> str:
    """Append-only revision of a 'done' judgement; returns the new rating_id. Writes a NEW rating (same validation/score path as write_judgement) against the SAME pending row, which stays 'done', plus one judgement_revision row previous_rating_id -> new; old score rows and downstream outcomes are never rewritten. ValueError when the row is not status='done', when previous_rating_id is not the LATEST effective rating (stale: re-read and retry), or when reason/revised_by is empty."""
    if not (revised_by or "").strip():
        raise ValueError("revised_by must be non-empty")
    if not (reason or "").strip():
        raise ValueError("revision reason must be non-empty")
    rating_id = str(uuid.uuid4())
    with dbutil.connect() as conn:
        prow = _pending_row(conn, pending_id)
        status = prow["status"]
        if status != "done":
            raise ValueError(
                f"pending {pending_id} is '{status}', not 'done' — only "
                "completed judgements can be revised"
            )
        effective = _effective_rating_id(conn, pending_id)
        if previous_rating_id != effective:
            raise ValueError(
                f"stale revision: previous_rating_id {previous_rating_id!r} "
                f"is not the effective rating {effective!r} for pending "
                f"{pending_id} — someone revised first; reload and retry"
            )
        _write_rating(conn, prow, rating_id, rater,
                      verdict, confidence, rationale, subject_verdicts)
        cur = conn.execute(
            "INSERT INTO judgement_revision(pending_id, previous_rating_id, "
            "  new_rating_id, revised_by, reason) "
            "SELECT ?, ?, ?, ?, ? "
            "WHERE (SELECT COALESCE("
            "  (SELECT new_rating_id FROM judgement_revision "
            "     WHERE pending_id=? ORDER BY id DESC LIMIT 1), "
            "  (SELECT rating_id FROM pending_judgement WHERE id=?))) = ?",
            (pending_id, previous_rating_id, rating_id, revised_by.strip(),
             reason.strip(), pending_id, pending_id, previous_rating_id),
        )
        if cur.rowcount != 1:
            raise ValueError(
                f"stale revision: pending {pending_id} was revised "
                "concurrently — reload and retry"
            )
        conn.commit()
    return rating_id

def _payload_as_card_pair(payload: dict) -> dict:
    """(card_a, card_b) from a trace_payload of either the card-shaped or the legacy match-shaped contract."""
    a = payload.get("card_a") or {}
    b = payload.get("card_b") or {}
    if not a or not b:
        synth = payload.get("synthesis") or payload.get("conclusion") or ""
        a = a or {"title": "Input 1", "body": payload.get("input_a") or "(none)"}
        b = b or {"title": "Input 2", "body": payload.get("input_b") or "(none)"}
        if synth and not a.get("body_extra"):
            a["body_extra"] = synth[:4000]
    return {"a": a, "b": b}

def _cfg(cfg: dict, key: str):
    return cfg.get(key) or DEFAULT_LLM_CONFIG[key]

def _llm_transport(cfg: dict) -> dict[str, str | None]:
    """Resolve execution transport without changing queued provider provenance."""
    provider = _llm_config.canonical_base_url(str(_cfg(cfg, "base_url")))
    transport = os.environ.get("LLM_TRANSPORT_BASE_URL", "").strip()
    if transport:
        asserted_provider = os.environ.get(
            "LLM_TRANSPORT_PROVIDER_BASE_URL", ""
        ).strip()
        asserted_provider = _llm_config.canonical_base_url(asserted_provider)
        if asserted_provider != provider:
            raise RuntimeError(
                "LLM transport provider assertion does not match queued provider"
            )
        transport_id = os.environ.get("LLM_TRANSPORT_ID", "").strip()
        if transport_id != "campaign-llm-relay-v1":
            raise RuntimeError("LLM transport identity is not allowlisted")
        if asserted_provider != _llm_config.hjkl_base_url():
            raise RuntimeError(
                "campaign LLM relay provider does not match its fixed upstream"
            )
        parsed = urlsplit(transport)
        try:
            port = parsed.port
        except ValueError as exc:
            raise RuntimeError("LLM relay transport URL is malformed") from exc
        if (
            parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or parsed.username is not None
            or parsed.password is not None
            or port is None
            or not 1 <= port <= 65535
            or parsed.path != "/v1"
            or parsed.query
            or parsed.fragment
        ):
            raise RuntimeError(
                "campaign LLM relay transport must be exact loopback http://127.0.0.1:PORT/v1"
            )
        api_key_env = None
    else:
        transport = provider
        transport_id = "direct-v1"
        api_key_env = _llm_config.api_key_env_for_base(provider)
        persisted_key_env = str(cfg.get("api_key_env") or "")
        if persisted_key_env and persisted_key_env != (api_key_env or ""):
            raise RuntimeError("queued LLM credential origin does not match provider")
        try:
            _llm_config.allowed_base_url(provider)
        except ValueError as exc:
            raise RuntimeError("queued LLM provider is not allowlisted") from exc
    contract = {
        "schema_version": 1,
        "transport_id": transport_id,
        "transport_base_url": transport,
        "provider_base_url": provider,
    }
    digest = hashlib.sha256(
        json.dumps(contract, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {
        "base_url": transport,
        "api_key_env": api_key_env,
        "transport_id": transport_id,
        "contract_sha256": digest,
        "provider_base_url": provider,
    }

def _build_dspy_lm(cfg: dict, transport: dict[str, str | None]):
    """Build a DSPy LM client from a rater_config row."""
    import dspy as _dspy

    api_key_env = transport["api_key_env"]
    return _dspy.LM(
        model=f"openai/{_cfg(cfg, 'model')}",
        api_base=transport["base_url"],
        api_key=(os.environ.get(api_key_env, "") if api_key_env else "") or "none",
        temperature=float(cfg.get("temperature", DEFAULT_LLM_CONFIG["temperature"])),
        timeout=float(cfg.get("timeout_seconds", DEFAULT_LLM_CONFIG["timeout_seconds"])),
        num_retries=int(cfg.get("num_retries", DEFAULT_LLM_CONFIG["num_retries"])),
    )

def run_llm_judge_for_pending(pending_id: int) -> str | None:
    """Drain one pending LLM-judge row via the DSPy MatchJudge module."""
    import dspy as _dspy

    from bin.judges.match_judge import MatchJudge

    p = next((p for p in list_pending(rater_type="llm", limit=1000)
              if p["id"] == pending_id), None)
    if p is None:
        return None
    cfg = p["rater_config"]
    cards = _payload_as_card_pair(p["trace_payload"])
    transport = _llm_transport(cfg)
    # The queued config is authoritative. Resolve once, build exactly that LM,
    # and never substitute ambient DSPy state with unrelated provenance.
    row_lm = _build_dspy_lm(cfg, transport)

    try:
        with _dspy.context(lm=row_lm):
            judge = MatchJudge(prompt_name=p["judge_prompt_name"] or DEFAULT_JUDGE_PROMPT_NAME)
            result = judge(**{
                f"card_{side}_{field}": cards[side].get(field, default)
                for side in ("a", "b")
                for field, default in (("title", "(no title)"), ("body", "(empty)"),
                                       ("source_ref", ""))
            })
        rating_id = write_judgement(
            pending_id=pending_id,
            verdict=result.verdict,
            confidence=result.confidence,
            rationale=result.rationale,
            rater={"type": "llm", "model": _cfg(cfg, "model"),
                   "base_url": _cfg(cfg, "base_url"),
                   "transport_id": transport["transport_id"],
                   "transport_base_url": transport["base_url"],
                   "transport_contract_sha256": transport["contract_sha256"]},
        )
        return rating_id
    except Exception as e:
        with dbutil.connect() as conn:
            conn.execute(
                "UPDATE pending_judgement SET status='error', "
                "error_message=?, completed_at=? WHERE id=? AND status='pending'",
                (f"{type(e).__name__}: {e}"[:500], dbutil.now_sql(), pending_id),
            )
            conn.commit()
        raise

def drain_llm_queue(limit: int = 50) -> dict:
    """Process all pending LLM-judge rows up to `limit`."""
    pending = list_pending(rater_type="llm", limit=limit)
    results = {"ok": 0, "error": 0, "skipped": 0, "errors": []}
    for p in pending:
        try:
            rid = run_llm_judge_for_pending(p["id"])
            if rid:
                results["ok"] += 1
            else:
                results["skipped"] += 1
        except Exception as e:
            results["error"] += 1
            results["errors"].append({"pending_id": p["id"], "error": str(e)[:200]})
    return results

def _export_trace(row) -> tuple[dict, Any, Any]:
    """Display payload and the two judged contents for one export line. The enqueue-time snapshot is authoritative (a work-order pair's ``tournament_db_path`` is a ``domain:<id>`` handle no re-read resolves); falls back to the stored payload, then the tournament DB."""
    try:
        payload = json.loads(row["trace_payload"] or "{}")
    except (TypeError, json.JSONDecodeError, IndexError, KeyError):
        payload = {}
    if not payload:
        payload = _trace_payload(row["tournament_db_path"], row["match_id"]) or {}
    return payload, *_sides(payload, (row["content_a"], row["content_b"]))

def export_jsonl(rubric: str, rater_type: str | None = None) -> list[dict]:
    """One JSONL record per rating_id (verdict + confidence rows collapsed), with rubric instructions and trace payload so each line is self-contained training data."""
    sql_filter = "WHERE t.name=?"
    params: list[Any] = [rubric]
    if rater_type is not None:
        sql_filter += (
            " AND json_extract(s_v.metadata, '$.rater.type') = ?"
        )
        params.append(rater_type)
    sql = f"""
    SELECT s_v.rating_id, s_v.value AS verdict,
           s_v.metadata AS verdict_meta,
           s_c.value AS confidence, s_c.metadata AS confidence_meta,
           s_v.tournament_db_path, s_v.match_id, s_v.trace_id,
           COALESCE(s_v.pair_key, p.pair_key) AS pair_key,
           p.trace_payload, p.content_a, p.content_b,
           t.name AS rubric, t.version AS rubric_version,
           t.output_definition,
           s_v.created_at
    FROM score s_v
    JOIN score s_c ON s_c.rating_id = s_v.rating_id
                 AND s_c.name = 'judgement.confidence'
    JOIN eval_template t ON t.id = s_v.template_id
    LEFT JOIN pending_judgement p ON p.id = s_v.pending_id
    {sql_filter}
      AND s_v.name = 'judgement.verdict'
    ORDER BY s_v.created_at ASC
    """
    out: list[dict] = []
    with dbutil.connect(readonly=True) as conn:
        rows = conn.execute(sql, tuple(params)).fetchall()
    for r in rows:
        verdict_meta = json.loads(r["verdict_meta"])
        outdef = json.loads(r["output_definition"])
        trace, side_a, side_b = _export_trace(r)
        out.append({
            "ratingId": r["rating_id"],
            "rubric": r["rubric"],
            "rubricVersion": r["rubric_version"],
            "pairKey": r["pair_key"],
            "instructions": outdef.get("instructions", ""),
            "trace": {
                "tournamentDbPath": r["tournament_db_path"],
                "matchId": r["match_id"],
                "label": trace.get("label"),
                "input_a": side_a,
                "input_b": side_b,
                "synthesis": trace.get("synthesis") or trace.get("conclusion"),
                "winner_id": trace.get("winner_id"),
                "winner_reasoning": trace.get("winner_reasoning"),
                "langfuseTraceId": r["trace_id"],
            },
            "judgement": {
                "verdict": r["verdict"],
                "confidence": r["confidence"],
                "rationale": verdict_meta.get("rationale"),
            },
            "rater": verdict_meta.get("rater", {}),
            "createdAt": r["created_at"],
        })
    return out

def _cmd_init(args):
    init_db()
    print(f"initialized {dbutil.db_path()}")

def _cmd_list_pending(args):
    rows = list_pending(rater_type=args.rater_type, limit=args.limit)
    for r in rows:
        print(
            f"#{r['id']:5} [{r['rater_type']:5}] "
            f"{r['template_name']} v{r['template_version']} "
            f"trace={Path(r['tournament_db_path']).stem}#m{r['match_id']} "
            f"({r['created_at']})"
        )
    print(f"{len(rows)} pending")

def _cmd_run_llm(args):
    print(json.dumps(drain_llm_queue(limit=args.limit), indent=2))

def _cmd_enqueue(args):
    pids = enqueue_for_match(
        tournament_db_path=args.tournament_db,
        match_id=args.match_id,
        template_name=args.template,
    )
    print(json.dumps({"enqueued": pids}))

def _cmd_export(args):
    for rec in export_jsonl(rubric=args.rubric, rater_type=args.rater_type):
        print(json.dumps(rec))

def _cmd_revise(args):
    new_rating_id = revise_judgement(
        args.pending_id,
        previous_rating_id=args.previous_rating_id,
        revised_by=args.revised_by,
        reason=args.reason,
        rater={"type": "human", "userId": args.revised_by},
        verdict=args.verdict,
        confidence=args.confidence,
        rationale=args.rationale,
        subject_verdicts=(json.loads(args.subject_verdicts)
                          if args.subject_verdicts else None),
    )
    print(json.dumps({
        "pending_id": args.pending_id,
        "previous_rating_id": args.previous_rating_id,
        "new_rating_id": new_rating_id,
    }))

def _cmd_seed_demo(args):
    """Enqueue every concluded match of every tournament DB in DATA_HOME."""
    init_db()
    home = Path(args.root or "/tmp")
    total = 0
    for db_path in home.glob("*.db"):
        if db_path.name == "judgements.db":
            continue
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            ids = conn.execute(
                "SELECT id FROM matches WHERE conclusion IS NOT NULL "
                "AND is_bye = 0"
            ).fetchall()
            conn.close()
        except Exception:
            continue
        for (mid,) in ids:
            total += len(enqueue_for_match(tournament_db_path=str(db_path), match_id=mid))
    print(f"enqueued {total} pending row(s) across tournament DBs in {home}")

_CLI = (
    ("init", _cmd_init, ()),
    ("list-pending", _cmd_list_pending, (
        ("--rater-type", {"choices": ["llm", "human", "agent", "programmatic"]}),
        ("--limit", {"type": int, "default": 50}),
    )),
    ("run-llm", _cmd_run_llm, (("--limit", {"type": int, "default": 50}),)),
    ("enqueue", _cmd_enqueue, (
        ("--tournament-db", {"required": True}),
        ("--match-id", {"type": int, "required": True}),
        ("--template", {"default": DEFAULT_TEMPLATE_NAME}),
    )),
    ("export", _cmd_export, (
        ("--rubric", {"default": DEFAULT_TEMPLATE_NAME}),
        ("--rater-type", {}),
    )),
    ("revise", _cmd_revise, (
        ("--pending-id", {"type": int, "required": True}),
        ("--previous-rating-id", {"required": True}),
        ("--revised-by", {"required": True}),
        ("--reason", {"required": True}),
        ("--verdict", {}),
        ("--confidence", {}),
        ("--rationale", {}),
        ("--subject-verdicts",
         {"help": "JSON {subject: {verdict, confidence[, rationale]}}"}),
    ), "append-only revision of a done judgement (new rating + chain row)"),
    ("seed-demo", _cmd_seed_demo, (("--root", {"default": "/tmp"}),),
     "enqueue all concluded matches from /tmp/*.db"),
)

def main():
    args = subcommands(__doc__, [(name, *rest) for name, _func, *rest in _CLI]).parse_args()
    {name: func for name, func, *_ in _CLI}[args.cmd](args)

if __name__ == "__main__":
    main()
