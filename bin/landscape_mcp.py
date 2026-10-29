#!/usr/bin/env python3
"""Landscape MCP server v1 — Resources + Tools subset (stdio JSON-RPC).

docs/specs/landscape-mcp-v1.md: ``initialize``, ``resources/list``/``resources/read``
for landscape://, ``tools/list``/``tools/call`` for assemble_pack / inspect_run /
signal_approval. The ``mcp`` package is not importable here, so this is a stdlib
JSON-RPC 2.0 loop (bin/hermes_mcp_server.py convention): stdout carries ONLY frames,
diagnostics go to stderr.

R1 digest-addressed resources are immutable and served verbatim; mutable entities
carry ``updated_at``. R2 evidence payloads always carry ``trust_tier`` (row int +
payload enum). R3 packs are served only by digest, never enumerated. T1/T2 tools are
deny-by-default, scoped by ``--capabilities`` (comma-separated allowlist, default
empty); out-of-set calls get CAPABILITY_DENIED. T3 ``signal_approval`` always
hard-errors (human-only). T4 ``launch_sandbox`` is not in v1. S1 secret-looking keys
are redacted recursively; secrets are named, never valued. Catalog reads go through
bin.catalog (reader, never writer).

Usage: python3 bin/landscape_mcp.py [--capabilities assemble_pack,inspect_run]
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bin import catalog

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "landscape", "version": "1.0.0"}
SKILLS_DIR = _REPO_ROOT / "skills"
ASSEMBLE_PACK_SCRIPT = _REPO_ROOT / "bin" / "assemble_pack.py"

assemble_pack_hook: Callable[[str, str, str], dict] | None = None

METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
RESOURCE_NOT_FOUND = -32002
CAPABILITY_DENIED = -32010
HUMAN_ONLY = -32011
NOT_IMPLEMENTED = -32012

_SECRET_KEY_RE = re.compile(
    r"(?:^|_|-)(?:secret|token|password|passwd|api_?key|credential|"
    r"authorization|auth|bearer|private_?key|signing_?key)s?(?:$|_|-)",
    re.IGNORECASE,
)

def _scrub(obj: Any) -> Any:
    """S1: recursively replace values under secret-like keys with a name-only reference."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(k, str) and _SECRET_KEY_RE.search(k) and isinstance(
                v, (str, int, float)
            ):
                out[k] = f"secret://{k} (value redacted per S1)"
            else:
                out[k] = _scrub(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [_scrub(v) for v in obj]
    return obj

def send(msg: dict) -> None:
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()

def ok(rid: Any, result: dict) -> None:
    send({"jsonrpc": "2.0", "id": rid, "result": result})

def err(rid: Any, code: int, message: str, data: dict | None = None) -> None:
    e: dict = {"code": code, "message": message}
    if data is not None:
        e["data"] = data
    send({"jsonrpc": "2.0", "id": rid, "error": e})

def _json_contents(uri: str, payload: Any) -> dict:
    """resources/read result body: one JSON text content item, S1-scrubbed."""
    return {
        "contents": [
            {
                "uri": uri,
                "mimeType": "application/json",
                "text": json.dumps(_scrub(payload), default=str),
            }
        ]
    }

def _text_result(payload: Any, is_error: bool = False) -> dict:
    """tools/call result body (MCP content shape), S1-scrubbed."""
    text = payload if isinstance(payload, str) else json.dumps(_scrub(payload), default=str)
    r: dict = {"content": [{"type": "text", "text": text}]}
    if is_error:
        r["isError"] = True
    return r

class ResourceNotFound(LookupError):
    pass

def _lookup(getter: Callable[[str], dict], ref: str) -> dict:
    try:
        return getter(ref)
    except LookupError as e:
        raise ResourceNotFound(str(e))

def _all_projects() -> list[dict]:
    return catalog.list_projects("active") + catalog.list_projects("archived")

def _project_by_ref(ref: str) -> dict:
    """Resolve {id} as numeric row id or project name."""
    if ref.isdigit():
        for p in _all_projects():
            if p["id"] == int(ref):
                return p
        raise ResourceNotFound(f"no project with id {ref}")
    return _lookup(catalog.get_project, ref)

def read_projects_index(_rest: str) -> Any:
    return {
        "projects": [
            {
                "id": p["id"],
                "name": p["name"],
                "components": [c["name"] for c in catalog.list_components(p["name"])],
                "source_count": len(catalog.list_sources(p["name"])),
                "updated_at": p.get("updated_at"),
            }
            for p in catalog.list_projects("active")
        ]
    }

def read_project(ref: str) -> Any:
    p = _project_by_ref(ref)
    return {
        **p,
        "components": catalog.list_components(p["name"]),
        "sources": catalog.list_sources(p["name"]),
        "capabilities": catalog.list_capabilities(),
        "environments": catalog.list_environments(),
        "policies": catalog.list_policies(),
    }

def read_source(ref: str) -> Any:
    if not ref.isdigit():
        raise ResourceNotFound(f"source id must be numeric, got {ref!r}")
    sid = int(ref)
    for p in _all_projects():
        for s in catalog.list_sources(p["name"]) + catalog.list_sources(
            p["name"], "archived"
        ):
            if s["id"] == sid:
                return {**s, "project": p["name"]}
    raise ResourceNotFound(f"no source with id {sid}")

def read_snapshot(digest: str) -> Any:
    row = _lookup(catalog.get_landscape_snapshot, digest)
    return {
        "digest": row["digest"],
        "project_id": row["project_id"],
        "schema_version": row["schema_version"],
        "snapshot": json.loads(row["manifest"]),
        "evidence_digests": catalog.list_snapshot_evidence(digest),
    }

def read_pack(digest: str) -> Any:
    row = _lookup(catalog.get_context_pack, digest)
    return {
        "digest": row["digest"],
        "role": row["role"],
        "snapshot_digest": row["snapshot_digest"],
        "schema_version": row["schema_version"],
        "pack": json.loads(row["manifest"]),
    }

def read_evidence(ref: str) -> Any:
    row = _lookup(catalog.get_evidence_ref, ref)
    payload = json.loads(row["body"])
    assert "trust_tier" in payload, "R2 violation: evidence payload lost trust_tier"
    return {
        "digest": row["digest"],
        "source_id": row["source_id"],
        "kind": row["kind"],
        "locator": row["locator"],
        "trust_tier": row["trust_tier"],
        "summary": row["summary"],
        "evidence": payload,
    }

def _parse_frontmatter(text: str) -> dict:
    """Minimal YAML frontmatter reader: `key: value` lines between --- fences."""
    meta: dict = {}
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return meta
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" in line:
            k, _, v = line.partition(":")
            meta[k.strip()] = v.strip()
    return meta

def read_skills_index(_rest: str) -> Any:
    skills = []
    for skill_md in sorted(SKILLS_DIR.glob("*/SKILL.md")) if SKILLS_DIR.is_dir() else ():
        meta = _parse_frontmatter(skill_md.read_text(encoding="utf-8"))
        skills.append(
            {
                "name": meta.get("name", skill_md.parent.name),
                "version": meta.get("version", ""),
                "description": meta.get("description", ""),
            }
        )
    return {"skills": skills}

_READERS: dict[tuple[str, bool], Callable[[str], Any]] = {
    ("projects", False): read_projects_index,
    ("projects", True): read_project,
    ("sources", True): read_source,
    ("snapshots", True): read_snapshot,
    ("packs", True): read_pack,
    ("evidence", True): read_evidence,
    ("skills", False): read_skills_index,
}

def read_resource(uri: str) -> dict:
    """Dispatch a landscape:// URI to its reader. Raises ResourceNotFound."""
    if not uri.startswith("landscape://"):
        raise ResourceNotFound(f"unknown URI scheme: {uri!r}")
    entity, _, ref = uri[len("landscape://"):].partition("/")
    reader = _READERS.get((entity, bool(ref)))
    if reader is not None:
        return _json_contents(uri, reader(ref))
    if entity == "packs":
        raise ResourceNotFound(
            "packs are digest-addressed only (landscape://packs/{digest}); "
            "there is no pack index or unfiltered-pack resource (R3)"
        )
    raise ResourceNotFound(f"unknown resource URI: {uri!r}")

def list_resources() -> list[dict]:
    """Indexes + mutable catalog entities; digest-addressed artifacts are reachable only via
    digests, packs never enumerated (R3)."""
    rows = [
        ("projects", "Project index", "All active projects: id, name, components, source count"),
        ("skills", "Skill index", "Available Agent Skills (name, version, description)"),
    ]
    for p in catalog.list_projects("active"):
        rows.append((f"projects/{p['id']}", f"Project: {p['name']}", p.get("description") or ""))
        for s in catalog.list_sources(p["name"]):
            rows.append(
                (
                    f"sources/{s['id']}",
                    f"Source: {p['name']}/{s['name']}",
                    f"{s['kind']} source (trust tier {s['trust_tier']})",
                )
            )
    return [
        {
            "uri": f"landscape://{uri}",
            "name": name,
            "description": description,
            "mimeType": "application/json",
        }
        for uri, name, description in rows
    ]

TOOLS: dict[str, dict] = {
    "assemble_pack": {
        "name": "assemble_pack",
        "description": (
            "Build an immutable LandscapeSnapshot and role-shaped ContextPack "
            "for a project objective; returns their digests."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "role": {"type": "string", "enum": ["creator", "judge", "executor"]},
                "objective": {"type": "string"},
            },
            "required": ["project_id", "role", "objective"],
        },
    },
    "inspect_run": {
        "name": "inspect_run",
        "description": "Stage history + artifacts index for a workflow run.",
        "inputSchema": {
            "type": "object",
            "properties": {"workflow_id": {"type": "string"}},
            "required": ["workflow_id"],
        },
    },
    "signal_approval": {
        "name": "signal_approval",
        "description": (
            "Send an approval/rejection Signal to a workflow. HUMAN-ONLY (T3): "
            "requires an authenticated human Phoenix principal."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workflow_id": {"type": "string"},
                "decision": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["workflow_id", "decision"],
        },
    },
}

def tool_assemble_pack(args: dict) -> dict:
    project_id = args.get("project_id")
    role = args.get("role")
    objective = args.get("objective")
    if not all(isinstance(v, str) and v for v in (project_id, role, objective)):
        return _text_result(
            "ERROR: assemble_pack requires non-empty string project_id, role, objective",
            is_error=True,
        )
    if ASSEMBLE_PACK_SCRIPT.exists():
        proc = subprocess.run(
            [
                sys.executable,
                str(ASSEMBLE_PACK_SCRIPT),
                "--project",
                project_id,
                "--roles",
                role,
                "--objective",
                objective,
            ],
            capture_output=True,
            text=True,
            cwd=str(_REPO_ROOT),
        )
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
            return _text_result(
                f"ERROR: assemble_pack exited {proc.returncode}: " + " | ".join(tail),
                is_error=True,
            )
        for out_line in reversed(proc.stdout.strip().splitlines()):
            if out_line.startswith("PACK_JSON: "):
                return _text_result(json.loads(out_line[len("PACK_JSON: "):]))
        return _text_result(proc.stdout.strip())
    if assemble_pack_hook is not None:
        return _text_result(assemble_pack_hook(project_id, role, objective))
    return _text_result(
        "ERROR: assemble_pack backend unavailable: bin/assemble_pack.py not "
        "present and no in-process hook registered",
        is_error=True,
    )

TOOL_HANDLERS = {"assemble_pack": tool_assemble_pack}

def handle_tools_call(rid: Any, params: dict, capabilities: frozenset) -> None:
    name = params.get("name")
    args = params.get("arguments") or {}
    if name not in TOOLS:
        err(rid, METHOD_NOT_FOUND, f"unknown tool: {name!r}")
        return
    if name == "signal_approval":
        err(
            rid,
            HUMAN_ONLY,
            "signal_approval is human-only (T3): approvals must authenticate "
            "a human Phoenix principal via a Phoenix session token in _meta, "
            "which this v1 server cannot do. Agent sessions can never "
            "approve; untrusted text never approves anything.",
        )
        return
    if name not in capabilities:
        err(
            rid,
            CAPABILITY_DENIED,
            f"tool {name!r} is not in this session's capability set "
            "(T1 capability scoping; T2 deny-by-default)",
        )
        return
    if name == "inspect_run":
        err(
            rid,
            NOT_IMPLEMENTED,
            "inspect_run is not implemented in landscape/v1: workflow runs "
            "land with the Temporal integration (wave 4).",
        )
        return
    handler = TOOL_HANDLERS[name]
    ok(rid, handler(args))

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="landscape_mcp.py", description=__doc__.splitlines()[0])
    p.add_argument(
        "--capabilities",
        default="",
        help="Comma-separated tool allowlist for this session (T1). "
        "Default: empty = deny all (T2).",
    )
    args = p.parse_args(argv)
    capabilities = frozenset(
        c.strip() for c in args.capabilities.split(",") if c.strip()
    )

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            print(f"landscape_mcp: bad json frame: {line[:200]!r}", file=sys.stderr)
            continue
        method = req.get("method")
        rid = req.get("id")
        params = req.get("params") or {}
        try:
            if method == "initialize":
                ok(
                    rid,
                    {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {"resources": {}, "tools": {}},
                        "serverInfo": SERVER_INFO,
                    },
                )
            elif method == "notifications/initialized":
                pass
            elif method == "resources/list":
                ok(rid, {"resources": list_resources()})
            elif method == "resources/read":
                uri = params.get("uri")
                if not isinstance(uri, str) or not uri:
                    err(rid, INVALID_PARAMS, "resources/read requires a 'uri' string")
                else:
                    try:
                        ok(rid, read_resource(uri))
                    except ResourceNotFound as e:
                        err(rid, RESOURCE_NOT_FOUND, str(e))
            elif method == "tools/list":
                ok(rid, {"tools": [TOOLS[n] for n in sorted(TOOLS) if n in capabilities]})
            elif method == "tools/call":
                handle_tools_call(rid, params, capabilities)
            elif method in ("ping", "shutdown"):
                ok(rid, {})
                if method == "shutdown":
                    return 0
            elif rid is not None:
                err(rid, METHOD_NOT_FOUND, f"method not found: {method!r}")
        except Exception as e:  # noqa: BLE001 — no stack traces on stdout, ever
            print(f"landscape_mcp: {method} raised: {e!r}", file=sys.stderr)
            if rid is not None:
                err(rid, INTERNAL_ERROR, f"{type(e).__name__}: {e}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
