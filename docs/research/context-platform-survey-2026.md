# Project Landscape / Multi-Source Context Platforms — Survey (Aug 2026)

Research for turning `data-tournaments` into a "project landscape": multiple
data sources (git repos, issues/PRs, Slack, docs, CI, DBs, APIs, MCP servers)
assembled into reusable context/workflows for agents doing judging, creation,
and sandbox runs. Existing assets: Phoenix LiveView control plane, Python DSPy
pipeline, domains (corpus + prompts), Langfuse prompt management, WorkOrder
schema with provenance (base commits, models), MCP server for the tournament DB.

## 1. Backstage Software Catalog (Spotify / CNCF)

- Docs: https://backstage.io/docs/features/software-catalog/system-model
- A developer portal whose core is a catalog of YAML-declared entities:
  Component (software tracked in source control), API (first-class boundary;
  machine-readable spec — OpenAPI, GraphQL, Avro; visibility
  public/restricted/private), Resource (runtime infra: DBs, buckets, topics),
  System (components + resources exposing public APIs, hiding internals),
  Domain (bounded context sharing terminology, models, docs), User/Group
  (ownership), Location (pointer to more catalog data), Template (scaffolder).
- Entities live in `catalog-info.yaml` files in repos, continuously ingested;
  relations (`ownedBy`, `partOf`, `dependsOn`, `providesApi`, `consumesApi`)
  form a graph.
- Self-host: open source (Node/React monolith + plugins) but heavy to adopt —
  a platform product needing a dedicated maintainer; the plugin ecosystem is
  both value and burden.
- Verdict: borrow the model, not the product. The ontology (Domain → System →
  Component/Resource/API + owned-by + depends-on + Location pointers) is the
  right shape for a landscape schema; existing "domains" map 1:1 to Backstage
  Domains. Running Backstage to serve agents is all cost, no fit (a human
  portal, not a context-assembly API).

## 2. Dify

- https://dify.ai · docs: https://docs.dify.ai/en/introduction ·
  self-host: https://docs.dify.ai/en/getting-started/install-self-hosted/readme
- Open-source (150K+ GitHub stars) platform for agents, agentic workflows,
  chatbots; visual canvas; publish as web app or REST API; `difyctl` CLI;
  plugin marketplace.
- Knowledge Pipeline (https://dify.ai/rag): visual, traceable pipelines
  turning files/drives/online docs/web into knowledge bases with structure,
  metadata, citations. RAG v2 shipped through 2025–26; MCP both directions.
- Self-host: Docker Compose, ~16 containers (api, workers, plugin daemon,
  agent backend, weaviate, postgres, redis, nginx, dual sandboxes…).
- Verdict: could host the context-assembly layer, but it is an app-builder,
  not a project catalog — no provenance-carrying WorkOrders, corpora at pinned
  commits, or tournament semantics; you would embed your domain in someone
  else's abstraction. Worth copying: the visual, debuggable, reusable
  source→context pipeline.

## 3. Dust.tt

- https://dust.tt · docs: https://docs.dust.tt (connections:
  https://docs.dust.tt/docs/connections)
- SaaS "multiplayer AI" agent platform. Connections = managed, auto-synced
  integrations (Slack, Notion, GitHub, Google Drive, Confluence, Intercom,
  Snowflake, BigQuery, Zendesk, Gong, Salesforce, Microsoft). Ingest via
  connection, then expose as Company Data or scoped Spaces (permission
  boundaries); agents get retrieval over selected spaces; MCP for external
  tools.
- Self-host: repo public (https://github.com/dust-tt/dust) but not a
  supported self-host product. Per-seat pricing (~$29+/seat).
- Verdict: inspiration only. Spaces (curated, permissioned bundles of synced
  sources handed to agents) is the cleanest articulation of "context as a
  managed asset", but it is closed SaaS for company knowledge work, not a
  layer under a Phoenix control plane pointed at pinned code corpora.

## 4. n8n

- https://n8n.io · AI docs: https://docs.n8n.io/advanced-ai/ ·
  hosting: https://docs.n8n.io/hosting/
- Workflow automation, 400+ connectors, LangChain-based AI nodes (agents,
  tools, memory, multi-model workflows, evaluations). Native MCP client and
  server trigger nodes.
- Self-host: one-line installer, Docker Compose, k8s; fair-code license (free
  Community; Business/Enterprise via license key). n8n 3.0 deprecates the npm
  install path.
- Verdict: plumbing, not a catalog. Good for event-driven sync ("on GitHub PR
  merge → refresh corpus → notify Phoenix"), no data model for
  projects/context, AI story is workflow-shaped. A pragmatic sidecar for
  connector breadth (Slack/Jira ingestion); overlaps with Oban + a few API
  clients in Elixir.

## 5. "Context engineering platform" space (2025–2026)

~4 layers (taxonomy: DataHub, https://datahub.com/blog/context-management-tools/
and Atlan, https://atlan.com/know/context-engineering-platforms-comparison/):
frameworks (LangChain/LangGraph), memory layers (Mem0, Zep, Letta), retrieval
infrastructure, and enterprise context/metadata platforms (Atlan, DataHub —
data-catalog vendors rebranding as "context for agents", MCP servers over
governed metadata).

- Airweave (YC 2025) — https://github.com/airweave-ai/airweave ·
  https://docs.airweave.ai/welcome — "open-source context retrieval layer for
  agents": connects 50+ apps/DBs/doc sources, continuously syncs,
  entity-processes, indexes, exposes one unified search via
  REST/SDKs/CLI/MCP. MIT. Self-host: `git clone && ./start.sh` (Docker
  Compose; FastAPI + Postgres + Vespa + Temporal + Redis; k8s for prod). The
  closest drop-in "many sources → one agent-queryable context layer", MCP-
  native. Caveats: young (2025 company, 7 people), retrieval-only (no
  catalog/ontology, workflow, or provenance), non-trivial infra (Vespa +
  Temporal).
- Memory layers (Mem0, Zep, Letta) solve conversation/agent memory —
  orthogonal.
- Anthropic's context-engineering guidance (curation, progressive disclosure,
  just-in-time retrieval):
  https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents

## 6. Standards — current state (Aug 2026)

- MCP — spec version 2026-07-28
  (https://modelcontextprotocol.io/specification/latest). JSON-RPC; servers
  expose Resources (context/data), Prompts (templated workflows), Tools
  (functions); clients can offer Elicitation. Since 2025-06-18: structured
  tool output, OAuth resource-server classification + RFC 8707, resource links
  in tool results. New in 2026: official Extensions framework
  (https://modelcontextprotocol.io/extensions) — Tasks (async long-running ops
  with durable handles; relevant to sandbox runs), Skills over MCP, MCP Apps
  (inline interactive UI). Registry + SEP process formalized.
- Agent Skills — open standard (https://agentskills.io, plus
  https://docs.claude.com/en/docs/agents-and-tools/agent-skills/overview). A
  skill = folder with `SKILL.md` (YAML frontmatter + instructions) + optional
  scripts/references/assets; progressive disclosure (metadata → instructions →
  files); adopted across many agent products. The natural packaging for
  "multiple skills": version-controlled folders agents load on demand.
- A2A — https://a2a-protocol.org/latest/ — Linux Foundation project (donated
  by Google; TSC incl. AWS, Microsoft, IBM, Salesforce, SAP). Agent↔agent
  interop: Agent Cards, task delegation, opaque agents; SDKs in
  Python/JS/Java/C#/Go/Rust. Complementary to MCP (MCP = agent→tool, A2A =
  agent→agent). Relevant only if judge / creator / runner become separately
  hosted agents.

## Build-vs-buy recommendation (2-person team, existing Phoenix control plane)

Build the catalog; standardize the interface; buy/adopt only plumbing. No
surveyed product understands WorkOrders with provenance, pinned base commits,
Langfuse-managed prompts, the tournament DB, or the judging/creation/sandbox
lifecycle. Dify/Dust re-home the domain model in an app-builder; Backstage has
the right ontology and wrong runtime; n8n and Airweave are plumbing.

1. Build a small catalog in Phoenix/Ecto borrowing Backstage's ontology:
   `Domain` (exists) → `System/Project` → `Source` (git repo @ commit, GitHub
   issues/PRs, docs, CI, DB, API, MCP server — Backstage's
   Component/Resource/API collapsed into a typed Source with a
   `Location`-style pointer) with relations (`part_of`, `depends_on`,
   `provides`, ownership) and the provenance fields WorkOrders already track.
   Days, not months, and it is the product. (Storage decision: ADR 0001 keeps
   this in SQLite via exqlite, not Ecto.)
2. Make MCP the assembly interface: extend the tournament MCP server (or add a
   sibling) so assembled context is exposed as Resources (corpus slices, docs,
   WorkOrders), Prompts (judge/create templates backed by Langfuse), and Tools
   (queries, sandbox launch). Track the Tasks extension for long sandbox
   runs. Any MCP-speaking agent (Claude Code, DSPy runners) consumes it. Spec:
   `docs/specs/landscape-mcp-v1.md`.
3. Package procedures as Agent Skills (`SKILL.md` folders), one per workflow:
   judging rubric application, WorkOrder creation, sandbox execution;
   versioned in the repo, optionally served via Skills-over-MCP.
4. Adopt narrowly for ingestion if needed: Airweave (MIT, self-hosted,
   MCP-native) for unified semantic search across Slack/Notion/GitHub, or n8n
   for event-driven connector plumbing. Both slot under the catalog as
   sources. Skip Dify/Dust/Backstage as runtimes.
5. Defer A2A until judge/creator/runner are independently deployed agents.

Why not buy: the differentiated 20% (provenance-carrying WorkOrders,
tournament semantics, corpus pinning, DSPy optimization loop) is what no
platform sells; the undifferentiated 80% (connectors, retrieval) is adoptable
open pieces (Airweave, registry MCP servers) without ceding the data model.
Operating Dify's 16 containers or Backstage's plugin treadmill costs two
people more than writing ~5 Ecto schemas and extending an MCP server you own.
