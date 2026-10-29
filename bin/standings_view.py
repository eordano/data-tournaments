#!/usr/bin/env python3
"""standings_view.py -- the points table, computed ONCE, in Python.

:mod:`bin.swiss` is the only Swiss scoring; this module alone turns score rows into a
points table and publishes it as a read model (table ``standings_view``, one JSON
document per scope) for a single SELECT. Identity is the pair: rows showing the same
two texts under the same rubric version fold to the latest one (``snapshot_pair`` +
:func:`bin.swiss.pair_key`, as ``bin/judgement.py`` keys the queue). Discards are per
side: the survivor shows zero matches played, like a bye, and the document says so.
Unscored verdicts (retired vocabulary, ``skip``) are counted in ``unscored_verdicts``,
never folded in as nil-point matches.

CLI: standings_view.py refresh | show [--domain D] [--rater-type T] | scopes
"""
from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Iterable
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bin import dbutil, swiss
from bin.cliutil import subcommands
from bin.judgement import snapshot_pair

VIEW_TABLE = "standings_view"

EVERY_RATER = ""
EVERY_DOMAIN = ""
HUMAN = "human"

RATER_SCOPES = (HUMAN, EVERY_RATER)

ONLY_A_PERSONS_VERDICT_ORDERS_THE_QUEUE_BY_DEFAULT = (
    "the human scope is what the standings page reads. A model verdict may be "
    "materialised too, under the EVERY_RATER scope, but it is a deliberate "
    "widening: defaulting to it would quietly make the ordering a model's "
    "opinion, which is the thing the tournament exists to prevent."
)

A_VERDICT_THE_ENGINE_DOES_NOT_SCORE_IS_COUNTED_AND_NAMED_NEVER_FOLDED_IN = (
    "feeding an unknown verdict to the engine with a default outcome would "
    "record a played match worth no points, so a fully judged pool would "
    "present as settled with everything on zero. Retired vocabulary and skip "
    "are excluded from the pool and reported in unscored_verdicts instead."
)

A_SURVIVOR_OF_A_DISCARD_HAS_PLAYED_NOTHING_AND_MUST_NOT_READ_AS_A_LOSS = (
    "a discarded pairing produces no result for the item that stayed, so it "
    "sits at zero points with zero matches played. That is not the same "
    "position as an item that played and lost, and awaiting_first_result vs "
    "lost_honestly is how the read model keeps them apart."
)

VIEW_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {VIEW_TABLE} (
  rater_type          TEXT    NOT NULL,
  domain              TEXT    NOT NULL,
  document            TEXT    NOT NULL,
  computed_at         TEXT    NOT NULL,
  source_verdict_rows INTEGER NOT NULL,
  PRIMARY KEY (rater_type, domain)
);
"""

PAIR_RUBRIC_SQL = """
SELECT name, MAX(version) AS version
FROM eval_template
WHERE is_draft = 0
  AND COALESCE(json_extract(output_definition, '$.judgement_kind'), 'pair') = 'pair'
GROUP BY name
ORDER BY name
"""

SOURCE_VERDICT_ROWS_SQL = (
    "SELECT COUNT(*) AS rows FROM score WHERE name='judgement.verdict'"
)

VERDICT_ROW_SQL = """
SELECT s.rating_id                              AS rating_id,
       s.value                                  AS verdict,
       t.name                                   AS rubric,
       s.rubric_version                         AS rubric_version,
       s.pending_id                             AS pending_id,
       s.tournament_db_path                     AS tournament_db_path,
       s.created_at                             AS created_at,
       s.id                                     AS score_id,
       p.trace_payload                          AS trace_payload,
       p.content_a                              AS content_a,
       p.content_b                              AS content_b,
       d.name                                   AS domain_name,
       json_extract(s.metadata, '$.rater.type') AS rater_type
FROM score s
JOIN eval_template t ON t.id = s.template_id
LEFT JOIN pending_judgement p ON p.id = s.pending_id
LEFT JOIN domain d ON d.id = p.domain_id
WHERE s.name = 'judgement.verdict'
ORDER BY s.created_at ASC, s.id ASC
"""




def ensure_view_table(conn: sqlite3.Connection) -> None:
    conn.executescript(VIEW_SCHEMA)


def pair_rubrics(conn: sqlite3.Connection) -> list[tuple[str, int]]:
    """Every pair rubric at its newest non-draft version, read from the fabric; a template
    without ``judgement_kind`` defaults to pair like
    :func:`bin.judgement.normalize_output_definition`."""
    return [(row["name"], row["version"]) for row in conn.execute(PAIR_RUBRIC_SQL)]


def source_verdict_rows(conn: sqlite3.Connection) -> int:
    """Current verdict row count, stored with each document so a reader can tell old from
    behind (score rows are append-only)."""
    row = conn.execute(SOURCE_VERDICT_ROWS_SQL).fetchone()
    return int(row["rows"] or 0)


def _superseded_rating_ids(conn: sqlite3.Connection) -> set[str]:
    try:
        rows = conn.execute(
            "SELECT previous_rating_id FROM judgement_revision"
        ).fetchall()
    except sqlite3.OperationalError:
        return set()
    return {row["previous_rating_id"] for row in rows}


def _parse_json(text) -> dict:
    try:
        value = json.loads(text or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _payload_round(payload: dict) -> int | None:
    value = payload.get("round")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    label = payload.get("label")
    if isinstance(label, str) and label.startswith("R"):
        head = label[1:].split("-", 1)[0]
        if head.isdigit():
            return int(head)
    return None


def _card(payload: dict, card_key: str, ref_key: str) -> dict:
    card = payload.get(card_key)
    if isinstance(card, dict):
        return {
            "title": card.get("title"),
            "source_ref": card.get("source_ref") or card.get("ref"),
        }
    ref = payload.get(ref_key)
    ref = ref if isinstance(ref, str) else None
    return {"title": ref, "source_ref": ref}


def item_key(content: str) -> str:
    """The digest ``bin/judgement.py`` hashes into a pair key, so table and queue identity
    cannot drift."""
    return swiss.content_digest(content)[:16]


def _scoreable_rows(conn: sqlite3.Connection, *, rater_type: str,
                    domain: str) -> tuple[list[dict], dict[str, int], int]:
    """(rows, unscored_verdicts, unpairable): scoreable rows oldest first, counts per
    unscoreable verdict, and rows with no pair snapshot (single-artifact, byes)."""
    superseded = _superseded_rating_ids(conn)
    scored = swiss.known_verdicts()
    rows: list[dict] = []
    unscored: dict[str, int] = {}
    unpairable = 0
    for raw in conn.execute(VERDICT_ROW_SQL):
        if raw["rating_id"] in superseded:
            continue
        row_rater = raw["rater_type"] or ""
        if rater_type != EVERY_RATER and row_rater != rater_type:
            continue
        pool_name = raw["domain_name"] or Path(raw["tournament_db_path"] or "").stem
        if domain != EVERY_DOMAIN and (raw["domain_name"] or "") != domain:
            continue
        payload = _parse_json(raw["trace_payload"])
        content_a, content_b = raw["content_a"], raw["content_b"]
        if content_a is None or content_b is None:
            content_a, content_b = snapshot_pair(payload)
        if content_a is None or content_b is None:
            unpairable += 1
            continue
        if raw["verdict"] not in scored:
            unscored[raw["verdict"]] = unscored.get(raw["verdict"], 0) + 1
            continue
        rows.append({
            "rating_id": raw["rating_id"],
            "verdict": raw["verdict"],
            "rubric": raw["rubric"],
            "rubric_version": raw["rubric_version"],
            "created_at": raw["created_at"],
            "round": _payload_round(payload),
            "content_a": content_a,
            "content_b": content_b,
            "card_a": _card(payload, "card_a", "input_a"),
            "card_b": _card(payload, "card_b", "input_b"),
            "pool": pool_name,
        })
    return rows, unscored, unpairable


def _fold_to_pairs(rows: Iterable[dict], rubric: str) -> list[dict]:
    """One row per pair key, latest verdict wins; counting both would score an item twice."""
    latest: dict[str, dict] = {}
    for row in rows:
        key = swiss.pair_key(row["content_a"], row["content_b"], rubric,
                             row["rubric_version"])
        latest[key] = dict(row, pair_key=key)
    return sorted(latest.values(), key=lambda r: (r["created_at"], r["rating_id"]))


def _table_for(rubric: str, current_version: int, rows: list[dict]) -> dict:
    folded = _fold_to_pairs(rows, rubric)
    pool = swiss.Pool(rubric_id=rubric, rubric_version=current_version)
    display: dict[str, dict] = {}
    sides: list[tuple[dict, str, str]] = []
    for row in folded:
        pair_ids = []
        for side in ("a", "b"):
            content = row[f"content_{side}"]
            item = swiss.Item(id=item_key(content), content=content)
            swiss.add_item(pool, item)
            display[item.id] = dict(row[f"card_{side}"], pool=row["pool"])
            pair_ids.append(item.id)
        sides.append((row, pair_ids[0], pair_ids[1]))

    for row, item_a, item_b in sides:
        swiss.record(
            pool,
            round=row["round"] or 0,
            item_a=item_a,
            item_b=item_b,
            verdict=row["verdict"],
            rubric_id=rubric,
            rubric_version=row["rubric_version"],
        )
    highest_round = max(
        (row["round"] for row, _a, _b in sides if row["round"] is not None),
        default=None,
    )

    live = swiss.live_results(pool)
    entries = [_entry(standing, display) for standing in swiss.standings(pool)]
    leader = max((e["points"] for e in entries if e["played"]), default=0)
    for entry in entries:
        entry["top_group"] = leader > 0 and entry["points"] == leader and entry["played"] > 0
    return {
        "rubric": rubric,
        "rubric_version": current_version,
        "round": highest_round,
        "matches": len(live),
        "stale_matches": len(pool.results) - len(live),
        "top_group_points": leader if leader > 0 else None,
        "standings": entries,
        "discards": [_discard(entry, display) for entry in swiss.discards(pool)],
    }


def _entry(standing: swiss.Standing, display: dict[str, dict]) -> dict:
    card = display.get(standing.item_id, {})
    return {
        "item_key": standing.item_id,
        "title": card.get("title") or standing.item_id,
        "source_ref": card.get("source_ref"),
        "pool": card.get("pool"),
        **{k: v for k, v in vars(standing).items() if k != "item_id"},
        "lost_honestly": standing.points == 0 and standing.played > 0,
        "awaiting_first_result": standing.played == 0,
        "top_group": False,
    }


def _discard(entry: swiss.Discard, display: dict[str, dict]) -> dict:
    card = display.get(entry.item_id, {})
    survivor = display.get(entry.opponent or "", {})
    return {
        "item_key": entry.item_id,
        "title": card.get("title") or entry.item_id,
        "source_ref": card.get("source_ref"),
        "pool": card.get("pool"),
        "verdict": entry.verdict,
        "side": entry.side,
        "round": entry.round,
        "survivor_key": entry.opponent,
        "survivor_title": survivor.get("title"),
    }


def build_document(conn: sqlite3.Connection, *, rater_type: str,
                   domain: str) -> dict:
    """The whole read model for one scope, ready to render as-is."""
    rows, unscored, unpairable = _scoreable_rows(
        conn, rater_type=rater_type, domain=domain)
    tables = []
    for rubric, version in pair_rubrics(conn):
        scoped = [row for row in rows if row["rubric"] == rubric]
        if not scoped:
            continue
        tables.append(_table_for(rubric, version, scoped))
    return {
        "scope": {
            "rater_type": rater_type,
            "domain": domain,
        },
        "tables": tables,
        "totals": {
            "rubrics": len(tables),
            "items": sum(len(t["standings"]) for t in tables),
            "matches": sum(t["matches"] for t in tables),
            "discarded": sum(len(t["discards"]) for t in tables),
        },
        "unscored_verdicts": [
            {"verdict": verdict, "count": count}
            for verdict, count in sorted(unscored.items())
        ],
        "unpairable_rows": unpairable,
    }


def materialise(conn: sqlite3.Connection | None = None) -> list[dict]:
    """Recompute and store every scope, dropping scopes whose domain no longer exists;
    returns one summary per scope."""
    if conn is None:
        with dbutil.connect() as own:
            return materialise(own)
    ensure_view_table(conn)
    domains = [EVERY_DOMAIN] + [
        row["name"] for row in conn.execute("SELECT name FROM domain ORDER BY name")
    ]
    rows_now = source_verdict_rows(conn)
    computed_at = dbutil.now_sql()
    written: list[dict] = []
    for rater_type in RATER_SCOPES:
        for domain in domains:
            document = build_document(conn, rater_type=rater_type, domain=domain)
            document["computed_at"] = computed_at
            document["source_verdict_rows"] = rows_now
            conn.execute(
                f"INSERT INTO {VIEW_TABLE}"
                "(rater_type, domain, document, computed_at, source_verdict_rows) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(rater_type, domain) DO UPDATE SET "
                "  document=excluded.document, "
                "  computed_at=excluded.computed_at, "
                "  source_verdict_rows=excluded.source_verdict_rows",
                (rater_type, domain, json.dumps(document, ensure_ascii=False),
                 computed_at, rows_now),
            )
            written.append({
                "rater_type": rater_type,
                "domain": domain,
                "items": document["totals"]["items"],
                "matches": document["totals"]["matches"],
                "discarded": document["totals"]["discarded"],
            })
    placeholders = ",".join("?" for _ in domains)
    conn.execute(
        f"DELETE FROM {VIEW_TABLE} WHERE domain NOT IN ({placeholders})", domains
    )
    conn.commit()
    return written


def read_document(conn: sqlite3.Connection, *, rater_type: str = HUMAN,
                  domain: str = EVERY_DOMAIN) -> dict | None:
    try:
        row = conn.execute(
            f"SELECT document FROM {VIEW_TABLE} WHERE rater_type=? AND domain=?",
            (rater_type, domain),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return json.loads(row["document"]) if row else None


def _cmd_refresh(args) -> int:
    with dbutil.connect() as conn:
        written = materialise(conn)
    if args.json:
        print(json.dumps(written, indent=2))
    else:
        for scope in written:
            rater = scope["rater_type"] or "every rater"
            domain = scope["domain"] or "every domain"
            print(f"{rater:>12} / {domain:<24} "
                  f"{scope['items']:>4} items  {scope['matches']:>4} matches  "
                  f"{scope['discarded']:>3} discarded")
    return 0


def _cmd_show(args) -> int:
    with dbutil.connect() as conn:
        document = read_document(conn, rater_type=args.rater_type,
                                 domain=args.domain)
    if document is None:
        print(
            f"no materialised standings for rater_type={args.rater_type!r} "
            f"domain={args.domain!r}; run: standings_view.py refresh",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(document, indent=2, ensure_ascii=False))
    return 0


def _cmd_scopes(args) -> int:
    with dbutil.connect() as conn:
        try:
            rows = conn.execute(
                f"SELECT rater_type, domain, computed_at, source_verdict_rows "
                f"FROM {VIEW_TABLE} ORDER BY rater_type, domain"
            ).fetchall()
        except sqlite3.OperationalError:
            print("standings_view has never been materialised", file=sys.stderr)
            return 1
        behind = source_verdict_rows(conn)
    for row in rows:
        state = "current" if row["source_verdict_rows"] == behind else (
            f"behind by {behind - row['source_verdict_rows']} verdict row(s)")
        print(f"{row['rater_type'] or '*':>12} / {row['domain'] or '*':<24} "
              f"{row['computed_at']}  {state}")
    return 0


def main() -> int:
    args = subcommands(__doc__.splitlines()[0], [
        ("refresh", [("--json", {"action": "store_true"})], "recompute and store every scope"),
        ("show", [("--domain", {"default": EVERY_DOMAIN}),
                  ("--rater-type", {"dest": "rater_type", "default": HUMAN})],
         "print one materialised document"),
        ("scopes", (), "what is materialised, and how stale"),
    ]).parse_args()
    return {"refresh": _cmd_refresh, "show": _cmd_show, "scopes": _cmd_scopes}[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
