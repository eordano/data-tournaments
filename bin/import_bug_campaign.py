#!/usr/bin/env python3
"""Import a completed bug campaign from its durable production artifacts as a
historical projection: direct observations keep file/session digests, reconstructed
work orders and scheduler state are marked derived. One profile per campaign; Sep-04
atomically replaces and archives the fixture at the legacy bookmarked URL, Aug-27
creates its own campaign.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

from bin import campaign_loop

TARGET = "unity-explorer-sep04-representative"
PROJECT = "unity-explorer"
PIN = "1bc78c0fac7bcd838a9a8a3a9c2658410a6848f4"
SESSION = "113105de-0ec7-47b5-a44b-882648acad77"
WINDOW_START = "2026-09-04T10:01:20Z"
WINDOW_END = "2026-09-04T22:01:20Z"
NON_UNITY = {
    "sdk-deploy-html-block-page-error",
    "launcher-version-data-log-level",
    "launcher-instances-storage-atomic-write",
}
SOCIAL = "social-ws-transport-fragment-reassembly"
AGENTS = {
    "audiosource-restart-on-volume-change": ("a77728696001220c5", "ae9f07be6d8abb94b"),
    "chat-bubble-emoji-missing-font": ("ae6228d7280ffc605", "a085c777b37bcf7ec"),
    "khr-unlit-material-generator-gap": ("a44007dbe158d69e7", "a130f6168dd1e941f"),
    "window-fullscreen-toggle-not-synced": ("a5daf4a9896e7a7a1", "a998f0b29548a03af"),
    "gltfnode-global-node-outlives-container": ("a0288a4683a97f8fb", "a87d74e1cf83267e2"),
    "render-ground-terrain-loaded-without-model": ("aabfea2dc80792f5f", "a674640605af33117"),
    "media-pool-double-release-destroyed-player": ("abba1f91ed09aef26", "a485886c55e5f45a9"),
    "smart-wearable-required-permissions-contract": ("a1c58f46b83175366", "af54d83fc09800efe"),
    "particle-release-leaves-component": ("ada2fdc47e34cd0d1", "aa8d60b6619482fcd"),
    "connective-room-start-while-stopping": ("ac632910ae89d2d03", "ae55000a463485e64"),
    "lightsource-pool-release-not-idempotent": ("a1daa16df458690d4", "a2d9186ce075161bc"),
    "blocklist-check-null-ban-data": ("a34d804301b1171a0", "a3c682edef81d8745"),
    "mappin-loader-null-texture-asset": ("ad23d8f6f13eed5b2", "a41566c829cd97c5c"),
    "lsd-mini-comms-ws-scheme-unrefined": ("a7f1a64ae3e157ef6", "acc4c7cef96b251ee"),
    "friend-request-view-state-hole": ("a9ac3c3e967815b14", "a0c45237deb735d78"),
    "events-calendar-scroll-occupancy-keynotfound": ("a7bd7e2e0c99010d2", "aa8f7261dbea1ea93"),
    "signed-fetch-null-response-headers": ("a297dcdf4c012feed", "a9a9680811c5917dc"),
    SOCIAL: ("a2f8cd527ba2eadfd", "a8553feb5abca2ba6"),
}
LANE_ARTIFACTS = ("report.md", "pr-draft.md", "test-only.patch", "fix-and-test.patch")
DEDUP_NOTES = "Imported from production artifacts; scheduler fields are a derived projection."


@dataclass(frozen=True)
class Lane:
    rank: int
    slug: str
    commits: str
    gates: str
    compile: str
    status: str


@dataclass(frozen=True)
class Profile:
    """``execute``/``inspect`` are the campaign readers; ``session_required`` False lets an
    empty session window degrade to artifact digests."""

    name: str
    target: str
    project: str
    project_description: str
    pin: str
    session: str
    window_start: str
    window_end: str
    source_root: str
    source_label: str
    board_columns: tuple[str, ...]
    verdict_source: str
    lane_scope: str
    execute: Callable[..., dict[str, Any]] = field(repr=False, default=None)
    inspect: Callable[..., dict[str, Any]] = field(repr=False, default=None)
    session_required: bool = True

    @property
    def session_log(self) -> str:
        return f"~/.claude/projects/-home-dcl-workspaces/{self.session}.jsonl"


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


PROJECTION = canonical({"historical_projection": True})


def sha(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def digest(value: Any) -> str:
    return sha(canonical(value).encode())


def read(path: Path) -> str:
    if not path.is_file():
        raise ValueError(f"required artifact is missing: {path}")
    return path.read_text(encoding="utf-8", errors="replace")


def cells(line: str) -> list[str]:
    return [part.strip() for part in line.strip().strip("|").split("|")]


def numbered(root: Path, glob: str, pattern: str) -> list[Path]:
    found = [(m, p) for p in root.glob(glob) if (m := re.fullmatch(pattern, p.name))]
    return [p for _, p in sorted(found, key=lambda item: int(item[0].group(1)))]


def checked(root: Path, paths: list[Path]) -> list[Path]:
    result = sorted(set(paths), key=lambda path: path.relative_to(root).as_posix())
    for path in result:
        read(path)
    return result


def log_window_digest(path: Path, window_start: str = WINDOW_START,
                      window_end: str = WINDOW_END,
                      required: bool = True) -> tuple[str, int]:
    """Digest only the window's JSONL rows; with ``required`` False an empty window yields
    no digest instead of an error."""
    start = datetime.fromisoformat(window_start.replace("Z", "+00:00"))
    end = datetime.fromisoformat(window_end.replace("Z", "+00:00"))
    rows = []
    for line in read(path).splitlines():
        try:
            timestamp = json.loads(line).get("timestamp", "")
            observed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
            continue
        if start <= observed <= end:
            rows.append(line)
    if not rows:
        if required:
            raise ValueError(
                f"session log has no events in {window_start}..{window_end}"
            )
        return "", 0
    return sha(("\n".join(rows) + "\n").encode()), len(rows)


def parse_lanes(root: Path) -> list[Lane]:
    rows = []
    for line in read(root / "LANES.md").splitlines():
        if not re.match(r"^\|\s*\d+\s*\|", line):
            continue
        cols = cells(line)
        if len(cols) != 7:
            raise ValueError(f"malformed LANES.md row: {line}")
        rank, slug, _agent, commits, gates, compile_state, status = cols
        if slug not in NON_UNITY:
            rows.append(Lane(int(rank), slug, commits, gates, compile_state, status))
    expected_ranks = {1, 2, 3, 5, *range(7, 20), 24}
    if len(rows) != 18 or {row.rank for row in rows} != expected_ranks:
        raise ValueError("expected the 18 recorded Unity lanes")
    return rows


def parse_verdicts(root: Path) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for number, line in enumerate(read(root / "VERDICTS.jsonl").splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("slug") in NON_UNITY:
            continue
        if row.get("result") not in {"PASS", "FAIL"}:
            raise ValueError(f"VERDICTS.jsonl:{number}: invalid result")
        if row["result"] == "FAIL" and not row.get("blockers"):
            raise ValueError(f"VERDICTS.jsonl:{number}: FAIL without blockers")
        row["_line"] = number
        out.setdefault(row["slug"], []).append(row)
    return out


def parse_validation(root: Path) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    result_re = re.compile(
        r"total=(\d+) passed=(\d+) failed=(\d+) inconclusive=(\d+) skipped=(\d+)"
    )
    names = ("total", "passed", "failed", "inconclusive", "skipped")
    for line in read(root / "EXECUTED-VALIDATION.md").splitlines():
        if not re.match(r"^\| [a-z]", line):
            continue
        cols = cells(line)
        if len(cols) != 3 or cols[0] in {"lane", "union"}:
            continue
        red, green = result_re.search(cols[1]), result_re.search(cols[2])
        if green:
            out[cols[0]] = {
                "red": dict(zip(names, map(int, red.groups()))) if red else {
                    **dict.fromkeys(names, 0), "mode": "compile_failure",
                },
                "green": dict(zip(names, map(int, green.groups()))),
            }
    out["chat-bubble-emoji-missing-font"] = {
        "red": {"total": 1, "passed": 0, "failed": 1, "inconclusive": 0, "skipped": 0},
        "green": {"total": 1, "passed": 1, "failed": 0, "inconclusive": 0, "skipped": 0},
        "basis": "derived_from_union_validation",
    }
    return out


def section_body(text: str, heading: str) -> str:
    match = re.search(
        rf"^## {re.escape(heading)}\s*$\n(.*?)(?=^## |\Z)",
        text, flags=re.MULTILINE | re.DOTALL,
    )
    return match.group(1) if match else ""


def section(text: str, heading: str) -> str:
    return re.sub(r"\s+", " ", section_body(text, heading)).strip()


def changed_files(patch: str) -> list[str]:
    return sorted(set(re.findall(r"^\+\+\+ b/(.+)$", patch, re.MULTILINE)))


def review_paths(root: Path, slug: str, count: int) -> list[Path]:
    lane_root = root / slug
    paths = (
        [lane_root / "jarvis-review.md"] if count == 1 else
        [lane_root / f"jarvis-review.r{i}.md" for i in range(1, count)]
        + [lane_root / "jarvis-review.md"]
    )
    for path in paths:
        read(path)
    return paths


def artifact_paths(root: Path, lanes: list[Lane],
                   verdicts: dict[str, list[dict[str, Any]]]) -> list[Path]:
    paths = [root / name for name in (
        "PIN.txt", "CONTEXT.md", "FIX-CONTRACT.md", "FILTER.md", "INDEX.md",
        "LANES.md", "VERDICTS.jsonl", "EXECUTED-VALIDATION.md",
    )]
    for lane in lanes:
        lane_root = root / lane.slug
        paths += [lane_root / name for name in LANE_ARTIFACTS]
        paths += review_paths(root, lane.slug, len(verdicts[lane.slug]))
        paths += [path for path in (
            root / "stamps" / f"{lane.slug}-green.stamp",
            lane_root / "v-saturn.txt", lane_root / "v-saturn-red.xml",
            lane_root / "v-saturn-green.xml", lane_root / "compile-errors.txt",
            lane_root / "compile-ok.txt",
        ) if path.exists()]
    paths += [path for path in (
        root / "union" / "union.patch", root / "union" / "v-saturn.txt",
        root / "union" / "v-saturn.xml", root / "stamps" / "union-green.stamp",
    ) if path.exists()]
    return checked(root, paths)


def file_digests(root: Path, paths: list[Path]) -> dict[str, str]:
    return {path.relative_to(root).as_posix(): sha(path.read_bytes()) for path in paths}


def build_manifest(root: Path, log: Path):
    if read(root / "PIN.txt").strip() != PIN:
        raise ValueError("PIN.txt is not the recorded Unity campaign pin")
    lanes, verdicts, validation = parse_lanes(root), parse_verdicts(root), parse_validation(root)
    roster = {lane.slug for lane in lanes}
    if set(verdicts) != roster:
        raise ValueError("verdict roster does not match the Unity lane roster")
    if set(validation) != roster:
        raise ValueError(f"validation roster mismatch: {sorted(roster - set(validation))}")
    files = file_digests(root, artifact_paths(root, lanes, verdicts))
    log_digest, log_event_count = log_window_digest(log)
    manifest = {
        "mapping_version": 1, "data_class": "observed_run_import",
        "source_root": str(root), "root_session_id": SESSION,
        "root_session_log": str(log),
        "root_session_log_digest": log_digest,
        "root_session_log_event_count": log_event_count,
        "window_start": WINDOW_START, "window_end": WINDOW_END,
        "campaign_command_outside_window": True,
        "lane_scope": "18 unity-explorer lanes; launcher lanes separate; js-sdk excluded",
        "base_commit": PIN, "files": files,
    }
    manifest["manifest_digest"] = digest(manifest)
    return manifest, lanes, verdicts, validation


def provenance(profile: Profile, manifest: dict[str, Any], keys: list[str],
               kind: str, actor: str, **extra: Any) -> str:
    value = {
        "actor": actor, "source": profile.source_label,
        "identity_source": "claude_session_log" if actor.startswith("a") else "artifact_import",
        "data_class": "observed_run_import", "observation_kind": kind,
        "manifest_digest": manifest["manifest_digest"],
        "root_session_id": profile.session,
        "source_observation_keys": keys, "imported_by": os.environ["DT_OPERATOR"],
        "timestamp_caveat": "created_at is import time; source time is in observations",
    }
    value.update(extra)
    return canonical(value)


def require_operator() -> str:
    operator = (os.environ.get("DT_OPERATOR") or "").strip()
    if not operator:
        raise ValueError("artifact import requires DT_OPERATOR")
    return operator


@contextmanager
def connection():
    campaign_loop.init()
    db = Path(os.environ.get("DATA_TOURNAMENTS_HOME", "/tmp/data-tournaments")) / "judgements.db"
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def insert(conn: sqlite3.Connection, table: str, ignore: bool = False, **row: Any) -> int:
    return conn.execute(
        f"INSERT {'OR IGNORE ' if ignore else ''}INTO {table}({','.join(row)})"
        f" VALUES ({','.join('?' * len(row))})", tuple(row.values()),
    ).lastrowid


def previous_import(conn: sqlite3.Connection, mdigest: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT c.name FROM campaign_artifact_import i JOIN campaign c ON c.id=i.campaign_id "
        "WHERE i.manifest_digest=?", (mdigest,),
    ).fetchone()


def unchanged(campaign: str, mdigest: str, lanes: int) -> dict[str, Any]:
    return {"status": "unchanged", "campaign": campaign, "manifest_digest": mdigest,
            "lanes": lanes}


def scaffold(conn: sqlite3.Connection, profile: Profile, root: Path, manifest: dict[str, Any],
             project_id: int, campaign: str, objective: str, time_window: str,
             operator: str) -> tuple[int, dict[str, str]]:
    """Campaign row, import record, read-only source, owner membership and one evidence
    ref + direct observation per manifest file; returns (campaign_id, {rel: digest})."""
    mdigest = manifest["manifest_digest"]
    campaign_id = insert(conn, "campaign", project_id=project_id, name=campaign,
                         kind="bugsweep", objective=objective, time_window=time_window,
                         base_commit=profile.pin)
    conn.execute(
        "INSERT INTO campaign_artifact_import VALUES (?,?,?,?,?,?,?,?,datetime('now'))",
        (mdigest, campaign_id, str(root), profile.window_start, profile.window_end,
         operator, 1, canonical(manifest)),
    )
    source_id = insert(conn, "source", project_id=project_id,
                       name=f"bugsweep-{profile.name}-artifacts",
                       kind="campaign-artifact-directory", locator=str(root), trust_tier=1,
                       config=canonical({"manifest_digest": mdigest, "read_only": True}))
    insert(conn, "campaign_loop_member", campaign_id=campaign_id, user_id=operator,
           role="owner", notifications=1)
    evidence: dict[str, str] = {}
    for rel, raw_digest in manifest["files"].items():
        path = root / rel
        payload = {
            "canonical_uri": f"artifact://bugsweep-{profile.name}/{rel}",
            "source_type": "campaign_artifact", "trust_tier": "tier1_system",
            "why_selected": "durable source for the observed campaign projection",
            "relative_path": rel, "raw_sha256": raw_digest, "content": read(path),
        }
        edigest = evidence[rel] = digest(payload)
        insert(conn, "evidence_ref", ignore=True, digest=edigest, source_id=source_id,
               kind="campaign_artifact", locator=payload["canonical_uri"], trust_tier=1,
               summary=payload["why_selected"], body=canonical(payload))
        observe(conn, mdigest, campaign_id, f"artifact:{rel}", "direct", "artifact_captured",
                str(path), raw_digest, {
                    "evidence_digest": edigest, "relative_path": rel,
                    "timestamp_caveat": "mtime is not treated as an event timestamp",
                })
    return campaign_id, evidence


def observe(conn: sqlite3.Connection, mdigest: str, campaign_id: int, key: str, kind: str,
            event_type: str, locator: str, source_digest: str, payload: dict[str, Any],
            **columns: Any) -> None:
    insert(conn, "campaign_observation", manifest_digest=mdigest, campaign_id=campaign_id,
           observation_key=key, **columns, observation_kind=kind, event_type=event_type,
           source_locator=locator, source_digest=source_digest, payload_json=canonical(payload))


def gate_specs(conn: sqlite3.Connection, campaign_id: int,
               specs: tuple[tuple[int, str, str], ...]) -> None:
    for ordinal, name, kind in specs:
        insert(conn, "campaign_loop_gate_spec", campaign_id=campaign_id, ordinal=ordinal,
               name=name, gate_kind=kind, required=1,
               command="verify imported artifact hashes" if ordinal == 1 else "",
               config_json=PROJECTION)


def insert_finding(conn: sqlite3.Connection, campaign_id: int, slug: str, title: str,
                   state: str, no_go: str | None, report: str) -> int:
    return insert(conn, "finding", campaign_id=campaign_id, slug=slug, title=title,
                  source_kind="observed_campaign_artifact", state=state, no_go_reason=no_go,
                  root_cause=section(report, "Root cause")[:4000],
                  tracking_links=canonical(sorted(set(re.findall(r"https://[^\s)>,]+", report)))),
                  dedup_notes=DEDUP_NOTES)


def finding_evidence(conn: sqlite3.Connection, finding_id: int, evidence: dict[str, str],
                     links: tuple[tuple[str, str], ...]) -> None:
    for rel, role in links:
        conn.execute("INSERT OR IGNORE INTO finding_evidence VALUES (?,?,?)",
                     (finding_id, evidence[rel], role))


def ledger(conn: sqlite3.Connection, finding_id: int, red_failed: int, green_total: int,
           green_passed: int, notes: dict[str, Any]) -> None:
    insert(conn, "validation_ledger", finding_id=finding_id, red_intended=red_failed,
           red_observed=red_failed, green_total=green_total, green_passed=green_passed,
           guards=0, harness_notes=canonical({"data_class": "observed_run_import", **notes}),
           perf_json="[]")


def insert_lane(conn: sqlite3.Connection, campaign_id: int, finding_id: int, slug: str,
                title: str, assignee: str, status: str, bound: int, rounds: int, rank: int,
                pin: str, content_digest: str) -> int:
    return insert(conn, "campaign_loop_lane", campaign_id=campaign_id, finding_id=finding_id,
                  lane_key=slug, title=title, assignee=assignee, status=status,
                  max_review_rounds=bound, current_round=rounds, standing_points=0,
                  standing_played=1, standing_rank=rank, source_pin=pin,
                  current_content_digest=content_digest)


def derived_digest(slug: str, revision: int, review_digest: str) -> str:
    return digest({"lane": slug, "review_revision": revision, "review_digest": review_digest,
                   "historical_content_unavailable": True})


def work_order(root: Path, evidence: dict[str, str], slug: str, title: str, report: str,
               patch: str, domain: str, models: list[str], repo_root: str, repo: str,
               pin: str, rank: int, rounds: int) -> dict[str, Any]:
    return {
        "schema_version": 1, "title": title,
        "goal": section(report, "Symptom")[:1200],
        "plan": "Apply the recorded test-first patch under the shared FIX-CONTRACT.",
        "work_type": "bug-fix", "priority": "P2",
        "priority_rationale": "Rank is the observed lane-board order; it was not rescored.",
        "evidence": f"report={evidence[f'{slug}/report.md']}",
        "files": changed_files(patch),
        "acceptance_criteria": ["Recorded RED demonstrates the defect",
                                "Recorded GREEN passes at the pin",
                                "Fresh Jarvis review passes"],
        "risks": [], "domain": domain, "created_at": "", "models": models,
        "repos": [{"root": repo_root, "remote": f"https://github.com/decentraland/{repo}",
                   "base_commit": pin, "dirty": False}],
        "source_ref": str(root / slug / "report.md"), "links": [],
        "requester": "", "reviewers": [],
        "standing": {"points": 0, "played": 1, "rank": rank, "rounds": rounds,
                     "pool_id": "observed-coordinator-order", "pair_keys": []},
    }


def insert_work_order(conn: sqlite3.Connection, lane_id: int, revision: int,
                      order: dict[str, Any], contract: str, content_digest: str,
                      author: str, prov: str) -> int:
    return insert(conn, "campaign_loop_work_order", lane_id=lane_id, revision=revision,
                  schema_version=1, work_order_json=canonical(order), lane_contract=contract,
                  contract_digest=digest(contract), content_digest=content_digest,
                  created_by=author, provenance_json=prov)


def gate_run(conn: sqlite3.Connection, lane_id: int, work_id: int, round_no: int,
             ordinal: int, name: str, kind: str, verdict: str, output: dict[str, Any],
             prov: str) -> None:
    insert(conn, "campaign_loop_gate_run", lane_id=lane_id, work_order_id=work_id,
           round_no=round_no, ordinal=ordinal, gate_name=name, gate_kind=kind,
           verdict=verdict, output_json=canonical(output), provenance_json=prov)


def evaluation(conn: sqlite3.Connection, lane_id: int, work_id: int, round_no: int,
               reviewer: str, verdict: str, blockers: list[str], rubric_digest: str,
               prov: str) -> None:
    insert(conn, "campaign_loop_evaluation", lane_id=lane_id, work_order_id=work_id,
           round_no=round_no, reviewer=reviewer, role="synthesis", verdict=verdict,
           blockers_json=canonical(blockers), rubric_name="jarvis-protocol-at-campaign-pin",
           rubric_digest=rubric_digest, provenance_json=prov)


def stamp(conn: sqlite3.Connection, lane_id: int, work_id: int, content_digest: str,
          operator: str, prov: str) -> None:
    insert(conn, "campaign_loop_validation_stamp", lane_id=lane_id, work_order_id=work_id,
           content_digest=content_digest, validated_by=operator, provenance_json=prov)


def finish(conn: sqlite3.Connection, campaign_id: int, operator: str,
           detail: dict[str, Any], prov: str) -> None:
    activity_id = insert(conn, "campaign_loop_activity", campaign_id=campaign_id,
                         lane_id=None, actor=operator, event_type="artifact_imported",
                         detail_json=canonical(detail), provenance_json=prov)
    insert(conn, "campaign_loop_notification", campaign_id=campaign_id, recipient=operator,
           activity_id=activity_id, kind="import_complete")


def execute(root: Path, log: Path, target: str = TARGET) -> dict[str, Any]:
    prov = partial(provenance, SEP04)
    operator = require_operator()
    manifest, lanes, verdicts, validation = build_manifest(root, log)
    mdigest = manifest["manifest_digest"]
    with connection() as conn:
        previous = previous_import(conn, mdigest)
        if previous:
            return unchanged(previous["name"], mdigest, 18)
        target_row = conn.execute("SELECT * FROM campaign WHERE name=?", (target,)).fetchone()
        if target_row:
            replay = conn.execute(
                "SELECT 1 FROM campaign_loop_work_order w "
                "JOIN campaign_loop_lane l ON l.id=w.lane_id WHERE l.campaign_id=? "
                "AND json_extract(w.provenance_json,'$.data_class')='representative_replay' LIMIT 1",
                (target_row["id"],),
            ).fetchone()
            imported = conn.execute(
                "SELECT manifest_digest,manifest_json FROM campaign_artifact_import "
                "WHERE campaign_id=?", (target_row["id"],)
            ).fetchone()
            if imported:
                stored = json.loads(imported["manifest_json"])
                stable_fields = (
                    "mapping_version", "source_root", "root_session_id",
                    "window_start", "window_end", "lane_scope", "base_commit", "files",
                )
                legacy_whole_log_manifest = (
                    stored.get("mapping_version") == 1
                    and "root_session_log_event_count" not in stored
                    and stored.get("manifest_digest") == imported["manifest_digest"]
                )
                if legacy_whole_log_manifest and all(
                    stored.get(key) == manifest.get(key) for key in stable_fields
                ):
                    return unchanged(target, imported["manifest_digest"], 18)
                raise ValueError(
                    f"refusing to replace observed campaign {target!r} with a different manifest"
                )
            if not replay:
                raise ValueError(f"refusing to replace non-representative campaign {target!r}")
        short = mdigest.split(":", 1)[1][:12]
        stage_campaign, stage_project = f"{target}-import-{short}", f"{PROJECT}-import-{short}"
        if conn.execute("SELECT 1 FROM campaign WHERE name=?", (stage_campaign,)).fetchone():
            raise ValueError(f"staging campaign {stage_campaign!r} already exists")
        if conn.execute("SELECT 1 FROM project WHERE name=?", (stage_project,)).fetchone():
            raise ValueError(f"staging project {stage_project!r} already exists")

        conn.execute("BEGIN IMMEDIATE")
        project_id = insert(
            conn, "project", name=stage_project, description=SEP04.project_description,
            metadata=canonical({"data_class": "observed_run_import", "manifest_digest": mdigest,
                                "source_root": str(root), "legacy_route_name": target}),
        )
        campaign_id, evidence = scaffold(
            conn, SEP04, root, manifest, project_id, stage_campaign,
            "Production /bug-campaign multi run reconstructed from immutable artifacts",
            "signals 2026-08-28..2026-09-03; execution observed Sep-04", operator,
        )
        observe(conn, mdigest, campaign_id, "session:root-window", "direct",
                "coordinator_window", str(log), manifest["root_session_log_digest"], {
                    "root_session_id": SESSION, "window_start": WINDOW_START,
                    "window_end": WINDOW_END, "agent_calls": 29,
                    "send_message_calls": 44, "workflow_calls": 0,
                    "architecture": "file-backed coordinator loop",
                }, observed_at=WINDOW_END, observed_actor="coordinator")
        gate_specs(conn, campaign_id, (
            (1, "artifact-integrity", "deterministic"),
            (2, "executed-red-green", "deterministic"),
            (3, "jarvis-protocol-review", "llm"),
        ))

        global_keys = ["artifact:PIN.txt", "artifact:FIX-CONTRACT.md", "artifact:LANES.md"]
        lane_ids, work_ids, final_digests = {}, {}, {}
        contract = read(root / "FIX-CONTRACT.md")
        for lane in lanes:
            slug = lane.slug
            title = slug.replace("-", " ").title()
            lane_root = root / slug
            report, patch = read(lane_root / "report.md"), read(lane_root / "fix-and-test.patch")
            entries = verdicts[slug]
            reviews = review_paths(root, slug, len(entries))
            author, final_reviewer = AGENTS[slug]
            finding_id = insert_finding(conn, campaign_id, slug, title, "confirmed_validated",
                                        None, report)
            finding_evidence(conn, finding_id, evidence, (
                (f"{slug}/report.md", "root-cause"),
                (f"{slug}/test-only.patch", "validation"),
                (f"{slug}/fix-and-test.patch", "validation"),
                (f"{slug}/jarvis-review.md", "signal"),
                ("EXECUTED-VALIDATION.md", "validation"),
            ))
            val = validation[slug]
            ledger(conn, finding_id, val["red"]["failed"], val["green"]["total"],
                   val["green"]["passed"], {
                       "basis": val.get("basis", "individual_executed_artifacts"),
                       "red": val["red"], "green": val["green"],
                       "source_observation_keys": ["artifact:EXECUTED-VALIDATION.md",
                                                   f"artifact:{slug}/fix-and-test.patch"],
                   })
            final_digest = final_digests[slug] = manifest["files"][f"{slug}/fix-and-test.patch"]
            lane_id = lane_ids[slug] = insert_lane(
                conn, campaign_id, finding_id, slug, title, author, "ready_for_union",
                max(3, len(entries)), len(entries), lane.rank, PIN, final_digest,
            )
            work_keys = global_keys + [f"artifact:{slug}/report.md",
                                       f"artifact:{slug}/fix-and-test.patch"]
            for index, (entry, review_path) in enumerate(zip(entries, reviews), 1):
                final = index == len(entries)
                review_rel = review_path.relative_to(root).as_posix()
                work_id = insert_work_order(
                    conn, lane_id, index,
                    work_order(root, evidence, slug, title, report, patch, PROJECT,
                               ["Fable 5.1"], "~/workspaces/unity-explorer", PROJECT,
                               PIN, lane.rank, 1),
                    contract,
                    final_digest if final else derived_digest(
                        slug, index, manifest["files"][review_rel]),
                    author,
                    prov(manifest, work_keys, "derived", author,
                         projection="derived_reconstruction", observed_model="Fable 5.1"),
                )
                if final:
                    work_ids[slug] = work_id
                reviewer = final_reviewer if final else "unattributed"
                review_prov = prov(
                    manifest, [f"artifact:{review_rel}", "artifact:VERDICTS.jsonl"],
                    "direct", reviewer, observed_model="Opus 5[1m]",
                    verdict_jsonl_line=entry["_line"],
                    actor_caveat=None if final else "review artifact has no reviewer identity",
                )
                for ordinal, gate_name in ((1, "artifact-integrity"), (2, "executed-red-green")):
                    gate_run(conn, lane_id, work_id, index, ordinal, gate_name, "deterministic",
                             "PASS", {
                                 "historical_projection": True,
                                 "source_observation_keys": work_keys,
                                 "validation": val if final else {
                                     "caveat": "prior exact gate output was not archived"},
                             }, review_prov)
                evaluation(conn, lane_id, work_id, index, reviewer, entry["result"], [
                    f"{b.get('file', '')}:{b.get('line', '')} — "
                    f"{b.get('finding', b.get('rule', ''))}".strip()
                    for b in entry.get("blockers", [])
                ], evidence[review_rel], review_prov)
                gate_run(conn, lane_id, work_id, index, 3, "jarvis-protocol-review", "llm",
                         entry["result"], {
                             "summary": entry.get("summary", ""),
                             "complexity": entry.get("complexity"),
                             "qa_required": entry.get("qa_required"),
                         }, review_prov)
            stamp_rel = f"stamps/{slug}-green.stamp"
            stamped = stamp_rel in evidence
            stamp_keys = [f"artifact:{slug}/fix-and-test.patch", "artifact:EXECUTED-VALIDATION.md"]
            if stamped:
                stamp_keys.append(f"artifact:{stamp_rel}")
            else:
                stamp_keys += [f"artifact:{rel}" for rel in (
                    "union/union.patch", "union/v-saturn.xml", "stamps/union-green.stamp"
                ) if rel in evidence]
            stamp(conn, lane_id, work_ids[slug], final_digest, operator,
                  prov(manifest, stamp_keys, "derived", operator,
                       validation_basis="individual_green_stamp" if stamped
                       else "derived_from_union_validation",
                       historical_stamp_existed=stamped))

        for ordinal, name in ((1, "artifact-parity"), (2, "executed-union-validation")):
            insert(conn, "campaign_loop_union_gate_spec", campaign_id=campaign_id,
                   ordinal=ordinal, name=name, required=1,
                   command="verify imported union evidence", config_json=PROJECTION)

        def member(slug: str) -> dict[str, Any]:
            return {"lane_id": lane_ids[slug], "lane_key": slug,
                    "work_order_id": work_ids[slug], "content_digest": final_digests[slug]}

        members = [member(lane.slug) for lane in lanes if lane.slug != SOCIAL]
        union_keys = [f"artifact:{rel}" for rel in (
            "union/union.patch", "union/v-saturn.txt", "union/v-saturn.xml",
            "stamps/union-green.stamp", "LANES.md",
        ) if rel in evidence]
        union_prov = prov(manifest, union_keys, "direct", "coordinator",
                          scope="17 pre-wave3 Unity lanes", green="139/139")
        union_id = insert(
            conn, "campaign_loop_union", campaign_id=campaign_id, revision=1, status="ready",
            content_digest=digest({"campaign": target, "revision": 1, "members": members}),
            members_json=canonical(members), created_by="coordinator", provenance_json=union_prov,
        )
        for ordinal, name, output in (
            (1, "artifact-parity", {"files": 112, "result": "PARITY-OK"}),
            (2, "executed-union-validation", {"passed": 139, "failed": 0, "run_count": 2}),
        ):
            insert(conn, "campaign_loop_union_gate_run", union_id=union_id, ordinal=ordinal,
                   gate_name=name, verdict="PASS", output_json=canonical(output),
                   provenance_json=union_prov)
        current_members = members + [member(SOCIAL)]
        insert(
            conn, "campaign_loop_union", campaign_id=campaign_id, revision=2, status="gating",
            content_digest=digest({"campaign": target, "revision": 2, "members": current_members}),
            members_json=canonical(current_members), created_by="artifact-import",
            provenance_json=prov(
                manifest, [f"artifact:{SOCIAL}/fix-and-test.patch",
                           "artifact:EXECUTED-VALIDATION.md"], "derived", operator,
                projection="current 18-lane candidate",
                blocker="no pure Sep-04 18-lane union execution exists",
                excluded_evidence="merged2 153/153 contains prior-window lanes"),
        )
        finish(conn, campaign_id, operator, {
            "manifest_digest": mdigest, "lanes": 18,
            "ready_union_revision": 1, "current_union_revision": 2,
            "current_union_status": "gating",
        }, prov(manifest, ["artifact:INDEX.md", "session:root-window"],
                "derived", operator, projection="import completed"))

        if target_row:
            conn.execute(
                "UPDATE campaign SET name=?,status='closed' WHERE id=?",
                (f"{target}-fixture-archive-{target_row['id']}", target_row["id"]),
            )
            old_project = conn.execute(
                "SELECT * FROM project WHERE id=?", (target_row["project_id"],)
            ).fetchone()
            if old_project and old_project["name"] == PROJECT:
                conn.execute(
                    "UPDATE project SET name=?,status='archived',updated_at=datetime('now') "
                    "WHERE id=?",
                    (f"{PROJECT}-fixture-archive-{old_project['id']}", old_project["id"]),
                )
        conn.execute("UPDATE project SET name=? WHERE id=?", (PROJECT, project_id))
        conn.execute("UPDATE campaign SET name=? WHERE id=?", (target, campaign_id))
        conn.commit()
        return {"status": "imported", "campaign": target, "manifest_digest": mdigest,
                "lanes": 18, "findings": 18,
                "evaluations": sum(map(len, verdicts.values())), "fresh_lanes": 18,
                "historical_union": "139/139",
                "current_union": "gating: no pure 18-lane execution"}


def inspect(root: Path, log: Path) -> dict[str, Any]:
    manifest, lanes, verdicts, validation = build_manifest(root, log)
    return {"manifest_digest": manifest["manifest_digest"], "lanes": len(lanes),
            "evaluations": sum(map(len, verdicts.values())),
            "per_lane_green_result_sum": sum(
                row["green"]["passed"] for row in validation.values()
            ),
            "green_sum_caveat": "per-lane results are not additive with union totals",
            "source_window": [WINDOW_START, WINDOW_END], "root_session_id": SESSION,
            "workflow_calls_in_campaign_segment": 0,
            "architecture": "file-backed coordinator loop"}


AUG27_ROOT_ARTIFACTS = (
    "PIN.txt", "CONTEXT.md", "FIX-CONTRACT.md", "FILTER.md", "INDEX.md",
    "LANES.md", "dossier.md", "JARVIS-REVIEWS.md",
)
AUG27_LANE_OPTIONAL = (
    "SOURCES.md", "github-issues.md", "issue.md", "compile-ok.txt",
    "compile-errors.txt", "editmode-filter.txt", "v-saturn.txt",
    "v-saturn-red.xml", "v-saturn-green.xml",
)
MARKERS = ("REVIEW_RESULT", "COMPLEXITY", "COMPLEXITY_REASON", "QA_REQUIRED")
NOT_PUBLISH_CANDIDATE = "NOT a publish candidate"
FINDING_STATE = {
    "ready_for_union": ("confirmed_validated", None),
    "exhausted": ("judged", None),
    "review": ("judged", None),
    "excluded": ("no_go", "wrong-repo"),
}


@dataclass(frozen=True)
class BoardRow:
    rank: int
    slug: str
    repo: str
    outcome: str
    commits: str
    gates: str
    compile: str
    review: str
    validation: str
    raw: str
    line_number: int


def parse_board(root: Path, columns: tuple[str, ...]):
    """Tolerant: an unmatched row is returned as a skipped row with its raw line, never
    raised."""
    rows: list[BoardRow] = []
    skipped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for number, line in enumerate(read(root / "LANES.md").splitlines(), 1):
        if not re.match(r"^\|\s*\d+\s*\|", line):
            continue
        cols = cells(line)
        reason = ""
        if len(cols) != len(columns):
            reason = f"expected {len(columns)} columns, found {len(cols)}"
        elif not re.fullmatch(r"[a-z0-9][a-z0-9-]*", cols[1]):
            reason = "column 2 is not a lane slug"
        elif cols[1] in seen:
            reason = "duplicate lane slug"
        if reason:
            skipped.append({"line_number": number, "raw": line, "reason": reason})
            continue
        seen.add(cols[1])
        rows.append(BoardRow(int(cols[0]), *cols[1:], raw=line, line_number=number))
    if not rows:
        raise ValueError("LANES.md has no parsable lane rows")
    return rows, skipped


def parse_marker_block(text: str) -> dict[str, str]:
    """Read the four protocol markers a jarvis-review.md ends with."""
    found: dict[str, str] = {}
    for line in text.splitlines()[-40:]:
        match = re.match(rf"^({'|'.join(MARKERS)}):\s*(.+?)\s*$", line)
        if match:
            found[match.group(1)] = match.group(2)
    verdict = found.get("REVIEW_RESULT", "").split(" ")[0]
    if verdict not in {"PASS", "FAIL"}:
        return {}
    return {
        "result": verdict,
        "marker_complexity": found.get("COMPLEXITY", "").split(" ")[0],
        "complexity_reason": found.get("COMPLEXITY_REASON", ""),
        "marker_qa_required": found.get("QA_REQUIRED", "").split(" ")[0],
    }


def review_documents(root: Path, slug: str) -> list[Path]:
    """Archived rounds r1..rN then the live review, which counts separately only when it
    differs."""
    lane_root = root / slug
    archived = numbered(lane_root, "jarvis-review.r*.md", r"jarvis-review\.r(\d+)\.md")
    current = lane_root / "jarvis-review.md"
    read(current)
    if archived and sha(archived[-1].read_bytes()) == sha(current.read_bytes()):
        return archived
    return archived + [current]


def labelled_blockers(body: str) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in body.splitlines():
        match = re.match(r"^- \*\*(File|Rule|Finding)\*\*:\s*(.*)$", line)
        if not match:
            continue
        key = match.group(1).lower()
        if key == "file" and current:
            items.append(current)
            current = {}
        value = match.group(2).strip()
        current[key] = value.strip("`") if key == "file" else value
    if current:
        items.append(current)
    return items


FILE_SHAPE = re.compile(r"[\w./\\@+-]+(?::\d+)?")


def bolded_blockers(body: str) -> list[dict[str, str]]:
    """Blockers headed by a bolded `file:line` (bulleted/numbered/bare, optional B-number
    before an em dash); rule/finding follow after a dash, on Rule/Finding/Fix lines, or as
    a blockquote."""
    items: list[dict[str, str]] = []
    current: dict[str, str] = {}
    key = "finding"
    for line in body.splitlines():
        head = re.match(r"^\s*(?:\d+\.|[-*])?\s*\*\*(.+?)\*\*\s*(?:[—–-]\s*(.*))?$", line)
        label, path = "", ""
        if head:
            label, _, tail = head.group(1).rpartition("—")
            path = (tail or label).strip().strip("`")
            if not FILE_SHAPE.fullmatch(path):
                head = None
        if head:
            if current:
                items.append(current)
            current = {"file": path, "label": label.strip(),
                       "rule": (head.group(2) or "").strip().strip("*"), "finding": ""}
            key = "finding"
            continue
        if not current:
            continue
        text = line.strip().lstrip("> ").strip()
        field = re.match(r"^(Rule|Finding|Fix)\s*:\s*(.*)$", text)
        if field:
            key = field.group(1).lower()
            text = field.group(2)
        if text:
            current[key] = f"{current.get(key, '')} {text}".strip()
    if current:
        items.append(current)
    return [item for item in items if item.get("file")]


def parse_blockers(text: str) -> dict[str, list[dict[str, str]]]:
    """Blocker lists per lane, across the three shapes the sweep boards used."""
    out: dict[str, list[dict[str, str]]] = {}
    chunks = re.split(r"^### ", section_body(text, "Blockers"), flags=re.MULTILINE)
    for chunk in chunks[1:]:
        slug, _, body = chunk.partition("\n")
        out[slug.strip()] = (
            labelled_blockers(body) if re.search(r"^- \*\*File\*\*:", body, re.MULTILINE)
            else bolded_blockers(body)
        )
    return out


def parse_review_boards(root: Path):
    """Per-sweep verdict boards, oldest first; one row per lane per round."""
    boards = numbered(root, "JARVIS-REVIEWS.sweep*.md", r"JARVIS-REVIEWS\.sweep(\d+)\.md")
    if not boards:
        raise ValueError("no JARVIS-REVIEWS.sweep*.md verdict boards found")
    rounds: dict[str, list[dict[str, Any]]] = {}
    for path in boards:
        text = read(path)
        blockers = parse_blockers(text)
        for line in text.splitlines():
            match = re.match(r"^\|\s*\[([a-z0-9-]+)\]\([^)]*\)\s*\|(.*)$", line)
            if not match:
                continue
            cols = [part.strip() for part in match.group(2).split("|")]
            if len(cols) < 4 or cols[0] not in {"PASS", "FAIL"}:
                continue
            rounds.setdefault(match.group(1), []).append({
                "board": path.name, "result": cols[0], "complexity": cols[1],
                "qa_required": cols[2],
                "summary": "|".join(cols[3:]).strip().strip("|").strip(),
                "blockers": blockers.get(match.group(1), []),
            })
    return boards, rounds


def parse_executed(text: str) -> dict[str, Any]:
    """RED/GREEN counts from the gate columns across the EditMode "RED passed/total",
    vitest "RED failed/total fail" and jest "RED failed fail/total" shapes; a lone
    all-passing n/n is green only."""
    red: dict[str, Any] = {}
    match = re.search(r"RED\s+(\d+)\s*fail\s*/\s*(\d+)", text)
    if match:
        red = {"failed": int(match.group(1)), "total": int(match.group(2)),
               "shape": "failed_fail_of_total"}
    elif match := re.search(r"RED\s+(\d+)/(\d+)\s+fail", text):
        red = {"failed": int(match.group(1)), "total": int(match.group(2)),
               "shape": "failed_over_total"}
    elif match := re.search(r"RED\s+(\d+)/(\d+)", text):
        passed, total = int(match.group(1)), int(match.group(2))
        red = {"passed": passed, "total": total, "failed": total - passed,
               "shape": "passed_over_total"}
    green: dict[str, Any] = {}
    if match := re.search(r"GREEN\s+(\d+)/(\d+)", text):
        green = {"passed": int(match.group(1)), "total": int(match.group(2)),
                 "shape": "green_passed_over_total"}
    elif (match := re.search(r"\b(\d+)/(\d+)\b", text)) and match.group(1) == match.group(2):
        green = {"passed": int(match.group(1)), "total": int(match.group(2)),
                 "shape": "all_passed"}
    signals = [token for token in ("GREEN", "CLEAN", "clean") if token in text]
    if green:
        signals.append(green["shape"])
    return {"red": red, "green": green, "green_signals": signals, "raw": text}


def lane_rounds(root: Path, row: BoardRow,
                board_rounds: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    documents = review_documents(root, row.slug)
    entries = board_rounds.get(row.slug, [])
    if len(entries) != len(documents):
        raise ValueError(
            f"{row.slug}: {len(entries)} board verdicts vs {len(documents)} review documents"
        )
    rounds = []
    for index, (path, entry) in enumerate(zip(documents, entries), 1):
        markers = parse_marker_block(read(path))
        if not markers:
            raise ValueError(f"{path} has no REVIEW_RESULT marker block")
        if markers["result"] != entry["result"]:
            raise ValueError(
                f"{row.slug} round {index}: review marker and board verdict disagree"
            )
        rounds.append({"round": index,
                       "review": path.relative_to(root).as_posix(), **markers, **entry})
    return rounds


def lane_status(row: BoardRow, final: dict[str, Any]) -> str:
    if row.outcome.startswith("NOT DONE"):
        return "exhausted"
    if row.outcome.startswith("OUT-OF-SCOPE"):
        return "excluded"
    return "ready_for_union" if final["result"] == "PASS" else "review"


def artifact_paths_aug27(root: Path, lanes: list[dict[str, Any]],
                         boards: list[Path]) -> list[Path]:
    paths = [root / name for name in AUG27_ROOT_ARTIFACTS] + list(boards)
    for entry in lanes:
        lane_root = root / entry["row"].slug
        paths += [lane_root / name for name in LANE_ARTIFACTS]
        paths += [root / round_["review"] for round_ in entry["rounds"]]
        paths += [path for path in (lane_root / name for name in AUG27_LANE_OPTIONAL)
                  if path.exists()]
    return checked(root, paths)


def build_manifest_aug27(root: Path, log: Path, profile: Profile):
    if read(root / "PIN.txt").strip() != profile.pin:
        raise ValueError("PIN.txt is not the recorded campaign pin")
    context = read(root / "CONTEXT.md")
    stated = re.search(r"@ `([0-9a-f]{40})`", context)
    if not stated or stated.group(1) != profile.pin:
        raise ValueError("CONTEXT.md does not state the recorded campaign pin")
    window = re.search(r"window (\d{4}-\d{2}-\d{2}) \.\. (\d{4}-\d{2}-\d{2})", context)
    signal_window = f"{window.group(1)}..{window.group(2)}" if window else "unrecorded"
    rows, skipped = parse_board(root, profile.board_columns)
    boards, board_rounds = parse_review_boards(root)
    stray = sorted(set(board_rounds) - {row.slug for row in rows})
    if stray:
        raise ValueError(f"verdict boards carry lanes absent from the board: {stray}")
    repo_pins = {
        repo: sha1 for repo, sha1 in re.findall(r"([a-z][a-z-]+) `([0-9a-f]{7,40})`", context)
        if repo in {row.repo for row in rows}
    }
    repo_pins["unity-explorer"] = profile.pin
    lanes = [{"row": row, "rounds": lane_rounds(root, row, board_rounds),
              "executed": parse_executed(f"{row.compile} · {row.validation}")}
             for row in rows]
    files = file_digests(root, artifact_paths_aug27(root, lanes, boards))
    log_digest, log_events = log_window_digest(
        log, profile.window_start, profile.window_end, required=profile.session_required
    )
    manifest = {
        "mapping_version": 1, "data_class": "observed_run_import",
        "campaign_profile": profile.name,
        "source_root": str(root), "root_session_id": profile.session,
        "root_session_log": str(log),
        "root_session_log_digest": log_digest,
        "root_session_log_event_count": log_events,
        "window_start": profile.window_start, "window_end": profile.window_end,
        "session_window_caveat":
            "the campaign continued past the driving session; the window is "
            "deliberately generous and an empty window degrades to artifacts only",
        "signal_window": signal_window,
        "verdict_source": profile.verdict_source,
        "lane_scope": profile.lane_scope,
        "board_rows_skipped": len(skipped),
        "review_rounds": sum(len(entry["rounds"]) for entry in lanes),
        "base_commit": profile.pin, "repo_pins": repo_pins, "files": files,
    }
    manifest["manifest_digest"] = digest(manifest)
    return manifest, lanes, skipped, repo_pins, signal_window


def execute_aug27(root: Path, log: Path, target: str = "") -> dict[str, Any]:
    profile = AUG27
    target = target or profile.target
    prov = partial(provenance, profile)
    operator = require_operator()
    manifest, lanes, skipped, repo_pins, signal_window = build_manifest_aug27(
        root, log, profile
    )
    mdigest = manifest["manifest_digest"]
    rounds_total = manifest["review_rounds"]
    lanes_md, lanes_digest = str(root / "LANES.md"), manifest["files"]["LANES.md"]
    with connection() as conn:
        previous = previous_import(conn, mdigest)
        if previous:
            return unchanged(previous["name"], mdigest, len(lanes))
        if conn.execute("SELECT 1 FROM campaign WHERE name=?", (target,)).fetchone():
            raise ValueError(
                f"refusing to replace existing campaign {target!r} with a different manifest"
            )

        conn.execute("BEGIN IMMEDIATE")
        existing_project = conn.execute(
            "SELECT id FROM project WHERE name=?", (profile.project,)
        ).fetchone()
        project_id = existing_project["id"] if existing_project else insert(
            conn, "project", name=profile.project, description=profile.project_description,
            metadata=canonical({"data_class": "observed_run_import", "manifest_digest": mdigest,
                                "source_root": str(root)}),
        )
        campaign_id, evidence = scaffold(
            conn, profile, root, manifest, project_id, target,
            "Multi-repo /bug-campaign run reconstructed from immutable artifacts",
            f"signals {signal_window}; execution observed 2026-09-04", operator,
        )
        if manifest["root_session_log_event_count"]:
            observe(conn, mdigest, campaign_id, "session:root-window", "direct",
                    "coordinator_window", str(log), manifest["root_session_log_digest"], {
                        "root_session_id": profile.session,
                        "window_start": profile.window_start,
                        "window_end": profile.window_end,
                        "event_count": manifest["root_session_log_event_count"],
                        "window_caveat": manifest["session_window_caveat"],
                        "architecture": "file-backed coordinator loop",
                    }, observed_at=profile.window_end, observed_actor="coordinator")
        for row in skipped:
            observe(conn, mdigest, campaign_id, f"board-row-skipped:{row['line_number']}",
                    "derived", "lane_row_skipped", lanes_md, lanes_digest, row)
        for entry in lanes:
            row = entry["row"]
            observe(conn, mdigest, campaign_id, f"lane:{row.slug}", "direct",
                    "lane_row_captured", lanes_md, lanes_digest, {
                        "rank": row.rank, "repo": row.repo, "outcome": row.outcome,
                        "gates": row.gates, "compile": row.compile,
                        "review": row.review, "validation": row.validation,
                        "raw": row.raw, "line_number": row.line_number,
                    }, lane_key=row.slug)

        gate_specs(conn, campaign_id, (
            (1, "deterministic-gates", "deterministic"),
            (2, "executed-validation", "deterministic"),
            (3, "jarvis-protocol-review", "llm"),
        ))

        global_keys = ["artifact:PIN.txt", "artifact:FIX-CONTRACT.md", "artifact:LANES.md"]
        contract = read(root / "FIX-CONTRACT.md")
        counts = {"evaluations": 0, "gate_runs": 0, "work_orders": 0}
        states: dict[str, str] = {}
        for entry in lanes:
            row, rounds = entry["row"], entry["rounds"]
            final, executed = rounds[-1], entry["executed"]
            slug = row.slug
            status = states[slug] = lane_status(row, final)
            state, no_go = FINDING_STATE[status]
            title = slug.replace("-", " ").title()
            if NOT_PUBLISH_CANDIDATE in row.review:
                title = f"{title} — {NOT_PUBLISH_CANDIDATE}"
            lane_root = root / slug
            report = read(lane_root / "report.md")
            patch = read(lane_root / "fix-and-test.patch")
            finding_id = insert_finding(conn, campaign_id, slug, title, state, no_go, report)
            finding_evidence(conn, finding_id, evidence, (
                (f"{slug}/report.md", "root-cause"),
                (f"{slug}/test-only.patch", "validation"),
                (f"{slug}/fix-and-test.patch", "validation"),
                (final["review"], "signal"),
                (final["board"], "signal"),
                ("LANES.md", "validation"),
            ))
            ledger(conn, finding_id, executed["red"].get("failed", 0),
                   executed["green"].get("total", 0), executed["green"].get("passed", 0), {
                       "basis": "lane board gate columns",
                       "red": executed["red"], "green": executed["green"],
                       "raw": executed["raw"],
                       "source_observation_keys": [f"lane:{slug}", "artifact:LANES.md"],
                   })
            final_digest = manifest["files"][f"{slug}/fix-and-test.patch"]
            pin = repo_pins.get(row.repo, "")
            lane_id = insert_lane(
                conn, campaign_id, finding_id, slug, title, "unattributed", status,
                len(rounds) if status == "exhausted" else max(3, len(rounds)), len(rounds),
                row.rank, pin, final_digest,
            )
            work_keys = global_keys + [f"lane:{slug}", f"artifact:{slug}/report.md",
                                       f"artifact:{slug}/fix-and-test.patch"]
            for round_ in rounds:
                index, is_final = round_["round"], round_ is final
                work_id = insert_work_order(
                    conn, lane_id, index,
                    work_order(root, evidence, slug, title, report, patch, row.repo, [],
                               f"~/github.com-decentraland/{row.repo}", row.repo, pin,
                               row.rank, len(rounds)),
                    contract,
                    final_digest if is_final else derived_digest(
                        slug, index, manifest["files"][round_["review"]]),
                    "unattributed",
                    prov(manifest, work_keys, "derived", "unattributed",
                         projection="derived_reconstruction", repo=row.repo,
                         repo_pin_caveat="" if pin else
                         "the board records this repo at mirror HEAD without a sha",
                         actor_caveat="the board records no fix-agent identity"),
                )
                counts["work_orders"] += 1
                review_keys = [f"artifact:{round_['review']}",
                               f"artifact:{round_['board']}", f"lane:{slug}"]
                review_prov = prov(
                    manifest, review_keys, "direct", "unattributed",
                    recorded_model="opus (version not recorded in the artifacts)",
                    review_round=index, review_board=round_["board"],
                    actor_caveat="review artifacts carry no reviewer identity",
                )
                gate_output = {
                    "historical_projection": True,
                    "source_observation_keys": review_keys,
                    "round_caveat": "" if is_final else
                    "the board column records the final gate state; per-round gate "
                    "output was not archived",
                }
                for ordinal, gate_name, kind, verdict, output in (
                    (1, "deterministic-gates", "deterministic",
                     "FAIL" if re.search(r"\bFAIL\b", row.gates) else "PASS",
                     {"column": row.gates}),
                    (2, "executed-validation", "deterministic",
                     "PASS" if executed["green_signals"] else "FAIL",
                     {"column": executed["raw"], "red": executed["red"],
                      "green": executed["green"],
                      "green_signals": executed["green_signals"]}),
                    (3, "jarvis-protocol-review", "llm", round_["result"],
                     {"summary": round_["summary"], "complexity": round_["complexity"],
                      "qa_required": round_["qa_required"],
                      "complexity_reason": round_["complexity_reason"]}),
                ):
                    gate_run(conn, lane_id, work_id, index, ordinal, gate_name, kind, verdict,
                             {**gate_output, **output}, review_prov)
                    counts["gate_runs"] += 1
                evaluation(conn, lane_id, work_id, index, "unattributed", round_["result"], [
                    f"{item.get('file', '')} — {item.get('finding', item.get('rule', ''))}".strip()
                    for item in round_["blockers"]
                ], evidence[round_["review"]], review_prov)
                counts["evaluations"] += 1
                if is_final:
                    stamp(conn, lane_id, work_id, final_digest, operator,
                          prov(manifest, [f"lane:{slug}", "artifact:LANES.md"],
                               "derived", operator,
                               validation_basis="board-recorded executed gates",
                               publish_candidate=NOT_PUBLISH_CANDIDATE not in row.review,
                               lane_status=status))

        observe(conn, mdigest, campaign_id, "union:history", "direct", "union_runs_recorded",
                lanes_md, lanes_digest, {
                    "prose": [line.strip() for line in read(root / "LANES.md").splitlines()
                              if line.startswith("Union r")],
                    "caveat": "union runs are recorded as prose only; no union "
                              "membership was reconstructed",
                })
        finish(conn, campaign_id, operator, {
            "manifest_digest": mdigest, "lanes": len(lanes),
            "review_rounds": rounds_total, "board_rows_skipped": len(skipped),
            "lane_states": states,
        }, prov(manifest, ["artifact:INDEX.md", "artifact:JARVIS-REVIEWS.md"],
                "derived", operator, projection="import completed"))
        conn.commit()
        return {"status": "imported", "campaign": target, "manifest_digest": mdigest,
                "lanes": len(lanes), "findings": len(lanes),
                "review_rounds": rounds_total,
                "evaluations": counts["evaluations"],
                "gate_runs": counts["gate_runs"],
                "work_orders": counts["work_orders"],
                "board_rows_skipped": len(skipped),
                "session_events": manifest["root_session_log_event_count"],
                "lane_states": states}


def inspect_aug27(root: Path, log: Path) -> dict[str, Any]:
    profile = AUG27
    manifest, lanes, skipped, repo_pins, signal_window = build_manifest_aug27(
        root, log, profile
    )
    return {
        "manifest_digest": manifest["manifest_digest"], "lanes": len(lanes),
        "review_rounds": manifest["review_rounds"],
        "board_rows_skipped": len(skipped),
        "repos": sorted({entry["row"].repo for entry in lanes}),
        "repo_pins": repo_pins, "signal_window": signal_window,
        "lane_states": {entry["row"].slug: lane_status(entry["row"], entry["rounds"][-1])
                        for entry in lanes},
        "rounds_per_lane": {entry["row"].slug: len(entry["rounds"]) for entry in lanes},
        "session_events": manifest["root_session_log_event_count"],
        "source_window": [profile.window_start, profile.window_end],
        "root_session_id": profile.session,
    }


SEP04 = Profile(
    name="sep04", target=TARGET, project=PROJECT,
    project_description="Unity Explorer Sep-04 production bug campaign artifacts",
    pin=PIN, session=SESSION,
    window_start=WINDOW_START, window_end=WINDOW_END,
    source_root="~/workspaces/bugsweep-sep04",
    source_label="Sep-04 durable artifacts and Claude session log",
    board_columns=("rank", "slug", "fix agent", "commits", "gates", "compile", "status"),
    verdict_source="VERDICTS.jsonl",
    lane_scope="18 unity-explorer lanes; launcher lanes separate; js-sdk excluded",
    execute=execute, inspect=inspect,
)
AUG27 = Profile(
    name="aug27", target="unity-explorer-aug27", project="unity-explorer-aug27",
    project_description="Aug-27 multi-repo production bug campaign artifacts",
    pin=PIN, session="5e73bedd-ff3f-4cd8-8e51-3b44992bb46e",
    window_start="2026-09-04T00:00:00Z", window_end="2026-09-05T23:59:00Z",
    source_root="~/workspaces/bugsweep-aug27",
    source_label="Aug-27 durable artifacts and Claude session log",
    board_columns=("rank", "slug", "repo", "fix agent", "commits", "gates",
                   "compile / tests", "review", "validation"),
    verdict_source="per-slug jarvis-review*.md markers cross-checked against "
                   "the JARVIS-REVIEWS sweep boards",
    lane_scope="10 lanes across unity-explorer, launcher-rust, creator-hub and auth",
    execute=execute_aug27, inspect=inspect_aug27, session_required=False,
)
PROFILES = {profile.name: profile for profile in (SEP04, AUG27)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("inspect", "import"))
    parser.add_argument("--profile", choices=tuple(PROFILES), default="sep04")
    parser.add_argument("--source-root")
    parser.add_argument("--session-log")
    parser.add_argument("--campaign")
    args = parser.parse_args()
    profile = PROFILES[args.profile]
    root = Path(args.source_root or profile.source_root).resolve()
    log = Path(args.session_log or profile.session_log).resolve()
    if args.action == "inspect":
        result = profile.inspect(root, log)
    else:
        result = profile.execute(root, log, args.campaign or profile.target)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
