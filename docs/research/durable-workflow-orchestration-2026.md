# Durable Workflow + Agent Orchestration Options (researched Aug 2026)

Context: data-tournaments — Phoenix LiveView UI + Python (DSPy, pydantic)
pipeline generating/judging WorkOrders, growing toward fully managed Unity
game deployments with human approval gates. Team: 1–2 people, Nix,
self-hosted, pydantic-typed artifacts everywhere. All claims verified against
live official docs in August 2026 (Temporal docs support a `.md` suffix for raw
markdown: https://docs.temporal.io/llms.txt; ai.pydantic.dev and adk.dev
likewise).

## 1. Temporal

Provides:
- Durable execution via event-history replay: deterministic workflows +
  I/O-bearing activities; workflows survive crashes/restarts and resume where
  they left off (https://docs.temporal.io/evaluate/understanding-temporal,
  https://docs.temporal.io/encyclopedia/architecture/how-temporal-works.md).
- Signals, Queries, Updates for message passing into running workflows — the
  canonical human-approval mechanism
  (https://docs.temporal.io/encyclopedia/workflow-message-passing.md,
  https://docs.temporal.io/handling-messages.md,
  https://docs.temporal.io/sending-messages.md).
- Durable timers / start delays surviving process death — approval timeouts
  that wait days at zero compute
  (https://docs.temporal.io/workflow-execution/timers-delays.md).
- AI Cookbook (https://docs.temporal.io/ai-cookbook) with a Human-in-the-loop
  AI agent recipe using Signals for approval with durable timeout + audit
  trail (https://docs.temporal.io/ai-cookbook/human-in-the-loop-python.md);
  also durable agentic loops (Claude/OpenAI tool calling), durable MCP
  servers, OpenAI Agents SDK integration, claim-check for large payloads,
  guardrails.
- Mature Python SDK (https://python.temporal.io/);
  `temporalio/contrib/openai_agents`
  (https://github.com/temporalio/sdk-python/tree/main/temporalio/contrib/openai_agents).

Self-hosting: Temporal Server (Go) + Postgres/MySQL/SQLite + optional
Elasticsearch for advanced visibility; official guide covers Docker/K8s/manual
deployment, security, monitoring, upgrades
(https://docs.temporal.io/self-hosted-guide,
https://docs.temporal.io/self-hosted-guide/deployment.md,
https://docs.temporal.io/self-hosted-guide/production-checklist.md). Dev mode
is one binary: `temporal server start-dev`
(https://docs.temporal.io/self-hosted-guide.md). Both `temporal` (server) and
`temporal-cli` are in nixpkgs (pkgs/by-name/te/temporal/package.nix and
te/temporal-cli/package.nix on master), so a NixOS module/systemd unit around
server + Postgres is small work. Postgres-only visibility is fine at this
scale (https://docs.temporal.io/self-hosted-guide/visibility.md).

Python + Elixir interop: no Elixir SDK (official: Go, Java, Python, TS, .NET,
PHP, Ruby, Rust — https://docs.temporal.io/references/api-reference.md). The
server speaks gRPC
(https://docs.temporal.io/self-hosted-guide/server-frontend-api-reference.md).
Phoenix options: (a) call the gRPC frontend with grpc-elixir + generated
protos to start workflows / send signals / query state (workers stay in
Python); (b) a small FastAPI/Python sidecar Phoenix calls over HTTP, or
Phoenix reads workflow state that Python workers project into Postgres/PubSub.
Only the Python side needs the heavy SDK machinery (workers, replay).

Fit: best-in-class. LLM proposes action → risky actions pause on Signal →
approve/reject/timeout → execute is a documented recipe; deployment pipelines
with retries, compensation, long waits, and full audit history are Temporal's
home turf.

## 2. LangGraph

Provides (docs at docs.langchain.com):
- Persistence: checkpointers persist per-thread graph state snapshots
  (continuity, HITL, time travel, fault tolerance); stores persist
  cross-thread data. Production: `PostgresSaver`/`AsyncPostgresSaver`,
  `SqliteSaver` (https://docs.langchain.com/oss/python/langgraph/persistence,
  https://docs.langchain.com/oss/python/langgraph/checkpointers).
- Interrupts: `interrupt()` pauses a node, saves state, waits indefinitely;
  resume with `Command(resume=...)` on the same `thread_id`. Documented
  approval, review-and-edit, and tool-call-interception patterns
  (https://docs.langchain.com/oss/python/langgraph/interrupts).
- Documented caveat: on resume the node restarts from its beginning, so code
  before `interrupt()` re-runs and needs idempotence. Durability is
  snapshot-based, not replay-of-history; a crash mid-node loses work back to
  the last checkpoint boundary.

Self-hosting: library + your Postgres; the hosted Agent Server/LangSmith is
optional/commercial. Interop: in-process Python only — Phoenix must call a
Python service you write (HTTP/WebSocket); you own the API, queueing, worker
lifecycle, and crash recovery. Fit: good for the agent/LLM-graph layer, weak
as a pipeline engine — no durable timers, signals, built-in retries,
schedules, or workers; ties you to the LangChain ecosystem alongside DSPy +
pydantic.

## 3. PydanticAI durable execution (verified at ai.pydantic.dev)

Three native integrations (https://ai.pydantic.dev/durable_execution/overview/):

- Temporal (https://ai.pydantic.dev/durable_execution/temporal/): `pip install
  pydantic-ai[temporal]`; attach `TemporalDurability()` as an agent
  capability; inside a Temporal workflow, model requests, tool calls, and MCP
  communication route through activities automatically; outside, the agent
  behaves normally. `PydanticAIPlugin` makes Temporal use pydantic for
  (de)serialization and registers agent activities; non-retryable error
  classification built in. Deepest of the three.
- DBOS (https://ai.pydantic.dev/durable_execution/dbos/): `pip install
  pydantic-ai[dbos]` + `DBOSDurability()`. Library, no server — checkpoints
  workflow/step state into Postgres (SQLite for dev); on restart, workflows
  resume from the last completed step. Durable queues replace Celery.
  Lightest footprint here.
- Prefect (https://ai.pydantic.dev/durable_execution/prefect/): `pip install
  pydantic-ai[prefect]` + `PrefectDurability()`; model/tool/MCP calls become
  Prefect tasks with transactional/idempotent semantics (Prefect 3.0).
  Client-side orchestration; optional server for scheduling/UI. A
  data-pipeline tool; HITL gates are not its strength.

The pydantic-everywhere investment carries through: with Temporal the wire
payloads are pydantic models and agent code is unchanged inside vs outside a
workflow.

## 4. Brief: OpenAI Agents SDK, Microsoft Agent Framework, Google ADK

- OpenAI Agents SDK (Python): human-in-the-loop guide (tool `needs_approval`,
  run interruptions, approve/reject, serialize state and resume after process
  restart — https://openai.github.io/openai-agents-python/human_in_the_loop/).
  For durability it points at external engines: Temporal
  (https://openai.github.io/openai-agents-python/running_agents/; contrib
  module above) and Restate
  (https://www.restate.dev/blog/durable-orchestration-for-ai-agents-with-restate-and-openai-sdk).
  Sessions (e.g. `SQLiteSession`) persist conversation history, not workflow
  durability (https://openai.github.io/openai-agents-python/sessions/). Not a
  workflow engine.
- Microsoft Agent Framework: superstep-boundary checkpoints via
  `CheckpointManager`, resume from any saved index; docs warn checkpoint
  storage is a trust boundary
  (https://learn.microsoft.com/en-us/agent-framework/workflows/checkpoints);
  HITL workflow capability
  (https://learn.microsoft.com/en-us/agent-framework/workflows/human-in-the-loop).
  .NET-first with Python; Azure-leaning; no Elixir story; heavier than 2
  people need.
- Google ADK: `ResumabilityConfig(is_resumable=True)` resumes after
  interruption (Python ≥1.16, https://adk.dev/runtime/resume/index.md); graph
  workflows support HITL `RequestInput` nodes
  (https://adk.dev/graphs/human-input/index.md); true durable execution is
  delegated to the Restate plugin (journaled LLM/tool calls, pause/resume for
  days/weeks — https://adk.dev/integrations/restate/index.md). Session
  persistence via pluggable services (Firestore:
  https://adk.dev/integrations/firestore-session-service/index.md). Gravity is
  Google Cloud (https://adk.dev/deploy/index.md).

## Comparison table

| | Temporal (+PydanticAI) | DBOS (+PydanticAI) | LangGraph | OpenAI SDK / MSAF / ADK |
|---|---|---|---|---|
| Durability model | Event-history replay; strongest guarantees | DB checkpoint per step; resume from last step | State snapshot per superstep; node re-runs from start | Varies; real durability delegated (Temporal/Restate) or checkpoint-lite |
| Approval gates | Signals + durable timers, documented HITL recipe | `DBOS.recv`/events + queues (build it yourself) | `interrupt()`/`Command(resume=)`, well documented | Supported but tied to each SDK's runtime |
| Self-host cost | Server + Postgres (+optional ES); in nixpkgs | None — library + Postgres | None (library) but you build the service layer | MSAF/ADK pull toward Azure/GCP |
| Elixir interop | gRPC frontend API callable from Elixir; workers in Python | None — Phoenix→Python HTTP sidecar | None — Phoenix→Python HTTP sidecar | None meaningful |
| Pydantic fit | Native (`pydantic-ai[temporal]`, pydantic serialization) | Native (`pydantic-ai[dbos]`) | LangChain-flavored | OpenAI SDK is pydantic-based; others mixed |
| Ops observability | First-class Web UI, full event history audit | Postgres tables + DBOS console | LangSmith (commercial) or DIY | Varies |

## Ranked recommendation

1. Temporal, self-hosted, with PydanticAI `TemporalDurability`. The only
   option covering every requirement natively: replay durability, approval
   gates as a documented first-class pattern (Signals + durable timers +
   audit history), sandboxed agent execution as activities with retry
   policies, pydantic end-to-end, nixpkgs packaging. Unity-explorer
   deployment (build → test → judge gate → human approval → release →
   rollback/compensation) maps 1:1 onto workflow/activity/signal primitives.
   Phoenix talks gRPC from Elixir or via a thin Python service; LiveView
   approval buttons become `SignalWorkflow` calls. Cost: one more service
   (server + Postgres) and workflow-determinism discipline.
2. DBOS via `pydantic-ai[dbos]` — if you refuse to run any new server.
   Library-only durability checkpointed into Postgres you already run; great
   Nix story (pure Python dep). You give up Temporal's signal/timer
   ergonomics, Web UI, and the HITL recipe — gates are DIY (DBOS
   events/queues + LiveView plumbing). Same PydanticAI capability API, so
   migrating DBOS→Temporal is nearly one line per agent (`DBOSDurability()` →
   `TemporalDurability()` plus workflow scaffolding).
3. LangGraph — best-documented `interrupt()` HITL UX and only needs Postgres,
   but an agent-graph library, not a pipeline engine (no durable
   timers/signals/schedulers, node re-execution on resume, drags in
   LangChain). Only if the agent-graph model itself is the product.
4. OpenAI Agents SDK — fine as an agent layer on top of Temporal, not as the
   substrate. 5. Google ADK / 6. Microsoft Agent Framework — checkpoint/resume
   exists but both pull toward their clouds, add a second agent framework, and
   have no Elixir or Nix story; ADK's answer for real durability is "add
   Restate", which concedes the point.

Concrete path: keep DSPy/pydantic generation+judging as-is → add
`pydantic-ai[temporal]` workers for WorkOrder execution → one workflow per
WorkOrder execution (`workflow_id = work_order_id` gives idempotence +
provenance) → approval gates = LiveView button → Elixir gRPC (or Python
sidecar) → Signal → later add the unity-explorer release pipeline as a parent
workflow with child workflows per stage.
