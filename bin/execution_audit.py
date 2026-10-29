"""Read-only campaign coverage and repository-scope audit; never schedules work."""
from __future__ import annotations

import argparse
import json
import subprocess
from collections import Counter
from pathlib import PurePosixPath

from bin import dbutil
from bin.workorder import canonical_workorder_files, workorder_path_is_allowed


def scope_evidence(files, tracked_paths):
    """Return evidence and suggestions, never silently broaden a write contract.

    Missing paths are not proof a task is impossible: new files may be intended.
    They require grounding before authoring, especially for generated crash paths.
    """
    try:
        rules = canonical_workorder_files(files)
    except ValueError as exc:
        return {"state": "invalid", "error": str(exc), "rules": []}
    evidence = []
    for rule in rules:
        matches = [p for p in tracked_paths if workorder_path_is_allowed(p, [rule])]
        suggestions = []
        if not matches and not any(c in rule for c in '*?') and not rule.endswith('/'):
            basename = PurePosixPath(rule).name
            suggestions = [p for p in tracked_paths if PurePosixPath(p).name == basename]
        evidence.append({"rule": rule, "matches": matches, "suggestions": suggestions})
    return {
        "state": "grounded" if evidence and all(e["matches"] for e in evidence) else "needs-grounding",
        "rules": evidence,
    }


def regression_scope_evidence(files, tracked_paths):
    try:
        rules = canonical_workorder_files(files)
    except ValueError as exc:
        return {"state": "invalid", "error": str(exc)}
    candidates = set()
    for source in tracked_paths:
        path = PurePosixPath(source)
        if path.suffix != '.cs' or not workorder_path_is_allowed(source, rules) or 'Tests' in path.parts:
            continue
        names = {path.stem + suffix + '.cs' for suffix in ('Should', 'Test', 'Tests')}
        module = path.parent.parent
        candidates.update(test for test in tracked_paths
                          if PurePosixPath(test).name in names
                          and PurePosixPath(test).is_relative_to(module)
                          and 'Tests' in PurePosixPath(test).parts)
    outside = sorted(test for test in candidates if not workorder_path_is_allowed(test, rules))
    return {'state': 'matching-tests-outside-scope' if outside else 'no-matching-test-gap-observed',
            'matching_test_paths': sorted(candidates), 'outside_scope': outside,
            'meaning': 'Repository naming evidence only; does not prove coverage or authorize scope changes.'}


def audit(campaign_name, repo_path):
    with dbutil.connect(readonly=True) as conn:
        campaign = conn.execute(
            "SELECT c.*,l.domain_id FROM campaign c LEFT JOIN campaign_domain_link l "
            "ON l.campaign_id=c.id WHERE c.name=?", (campaign_name,)
        ).fetchone()
        if campaign is None:
            raise ValueError("Unknown campaign")
        sources = [json.loads(r[0]) for r in conn.execute(
            "SELECT content_json FROM campaign_source_snapshot WHERE campaign_id=?",
            (campaign["id"],))]
        cards = {r["item_id"]: json.loads(r["payload"]) for r in conn.execute(
            "SELECT item_id,payload FROM generated_work_order WHERE domain_id=?",
            (campaign["domain_id"],))}
        # Only immutable selections prove execution membership; generation can
        # leave unused duplicate candidates behind after recovery.
        selected = {r["item_id"]: dict(r) for r in conn.execute(
            "SELECT s.item_id,s.standing_rank,s.run_id FROM campaign_automation_selection s "
            "JOIN campaign_automation_run r ON r.id=s.run_id WHERE r.campaign_id=? "
            "ORDER BY s.run_id", (campaign["id"],))}
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        contract_sources = {}
        if 'campaign_automation_selection_snapshot' in tables:
            for row in conn.execute(
                    "SELECT s.item_id,s.payload_json FROM campaign_automation_selection_snapshot s "
                    "JOIN campaign_automation_run r ON r.id=s.run_id WHERE r.campaign_id=? ORDER BY s.run_id",
                    (campaign['id'],)):
                cards[row['item_id']] = json.loads(row['payload_json'])
                contract_sources[row['item_id']] = 'selected-snapshot'
        if 'campaign_lane_execution' in tables:
            for row in conn.execute(
                    "SELECT e.origin_item_id,w.work_order_json FROM campaign_lane_execution e "
                    "JOIN campaign_loop_work_order w ON w.id=e.work_order_id "
                    "JOIN campaign_automation_run r ON r.id=e.run_id WHERE r.campaign_id=? "
                    "ORDER BY e.id", (campaign['id'],)):
                wo = json.loads(row['work_order_json'])
                cards[row['origin_item_id']] = {'work_order': wo, 'source_ref': wo.get('source_ref')}
                contract_sources[row['origin_item_id']] = 'current-corrected-contract'
        dispatched = {r["item_id"]: dict(r) for r in conn.execute(
            "SELECT id,item_id,outcome,detail FROM work_dispatch WHERE domain_id=? ORDER BY id",
            (campaign["domain_id"],))}
    base = campaign["base_commit"] or "HEAD"
    sha = subprocess.check_output(
        ["git", "-C", repo_path, "rev-parse", "--verify", base + "^{commit}"], text=True
    ).strip()
    paths = subprocess.check_output(
        ["git", "-C", repo_path, "ls-tree", "-rz", "--name-only", sha]
    ).decode().split('\0')
    paths = [p for p in paths if p]
    reports = []
    for source in sources:
        if source.get("kind") != "issues":
            continue
        issue = json.loads(source["content"])
        ref = f"campaign:{campaign_name}/finding/github-{issue['number']}"
        orders = []
        for item_id, payload in cards.items():
            wo = payload.get("work_order", {})
            if (payload.get("source_ref") or wo.get("source_ref")) != ref:
                continue
            orders.append({
                "item_id": item_id, "work_type": wo.get("work_type"),
                "selection": selected.get(item_id), "dispatch": dispatched.get(item_id),
                "contract_source": contract_sources.get(item_id, "generated-card"),
                "scope": scope_evidence(wo.get("files", []), paths),
                "regression_scope": regression_scope_evidence(wo.get("files", []), paths),
            })
        reports.append({
            "number": issue["number"], "title": issue["title"],
            "github_url": issue["html_url"], "mirror_url": source.get("locator"),
            "snapshot_state": issue["state"], "collected_at": source.get("collected_at"),
            "orders": orders,
        })
    return {
        "campaign": campaign_name, "repository_commit": sha,
        "upstream_status_rechecked": False,
        "summary": {
            "reports": len(reports),
            "snapshot_states": dict(Counter(r["snapshot_state"] for r in reports)),
            "open_reports_without_generated_work": [r["number"] for r in reports
                if r["snapshot_state"] == "open" and not r["orders"]],
            "open_reports_without_selection": [r["number"] for r in reports
                if r["snapshot_state"] == "open" and not any(o["selection"] for o in r["orders"])],
            "selected_scope_states": dict(Counter(o["scope"]["state"] for r in reports
                for o in r["orders"] if o["selection"])),
        },
        "reports": reports,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", required=True)
    parser.add_argument("--repo", required=True)
    args = parser.parse_args()
    print(json.dumps(audit(args.campaign, args.repo), indent=2))


if __name__ == "__main__":
    main()
