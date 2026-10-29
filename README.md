# data-tournaments

Single-elimination tournaments where each match is a sandboxed LLM agent that compares two inputs, picks a winner, and submits a synthesis. The chosen artifact (winner content or synthesis) feeds the next round until one guideline remains. Tracing, dataset versioning, and LLM-as-judge scoring run through [Langfuse](https://langfuse.com): every match is a trace, every round a dataset run, and three evaluators score each conclusion.

## Layout

- `bin/` shell + Python harnesses (no build step): `_env.sh` sourced prelude (DATA_HOME, BIN_DIR); `hermes-harness.sh` Hermes-backed harness (read_file + pick_winner MCP tools); `hermes_mcp_server.py` stdio MCP server (read_file + pick_winner, traces to Langfuse); `run-tournament.py` orchestrator (config.json → rounds → matches → Langfuse experiments); `setup-hermes-slots.sh` one-time registration of N Hermes MCP slots; `with_lock.py` fcntl.flock helper (re-execs under a lock)
- `configs/` example tournament config JSONs; `configs/sweeps/` example SweepSpec JSONs (bugsweep, perfsweep, featuresweep, slopsweep)
- `flake.nix` pins langfuse + httpx via python3.withPackages
- `ui/` Phoenix LiveView workflow (domains, review, results, prompt tuning)
- `docs/` design notes, runbooks and showcases. Operator run reports, recorded agent sessions and deployment-specific configuration (host manifests, adapter distribution) stay in the operator's private tree and are not part of this repository; docs that cite them say so.

## Sweeps

A sweep is a campaign whose review process is declared as data: a versioned [SweepSpec](docs/design/sweeps.md) (kind, corpus adapters, lens panel, round structure, validation mode, publish gate) frozen onto the campaign row at creation. Kinds: `bugsweep` (RED/GREEN validation), `perfsweep` (quantitative perf budgets), `featuresweep` (foundry `story.md` corpus, spec-honesty lenses), `slopsweep` (hot-or-slop judging over generated artifacts). Review rounds are enforced: one open round at a time, a hard `rounds.max` cap, required per-lens batching before a round closes, and a computed convergence outcome. The `configs/sweeps/` examples use placeholder corpus paths (`/tmp/data-tournaments/uploads/...`, `/path/to/your/checkout/...`); point each `config.path` / `config.root` at your own checkout or upload before running. CLI: `bin/campaigns.py` (`open-round` / `close-round` / `dispose-finding` / `metrics` / `export-corpus` / `validate-spec` / `get-spec`). `/designer` is a node-graph editor (corpus → intake → lens/human panel → rounds → validation → publish) whose graph compiles to the SweepSpec, validates through the real pydantic model, and creates the campaign in one click.

Ranked work continues into the durable campaign scheduler, `python -m bin.campaign_loop`. It stores pinned lane contracts, ordered gate runs, fresh review cohorts, validation stamps, union gates, ship approval, assignments, comments, presence, and notifications in the fabric database; the control room is `/campaigns/:name`. The browser presents one primary next action across the loop: start a lane, record ordered gate evidence, submit independent and synthesis evaluations, validate a fresh lane, assemble and gate the union, approve, ship. Gate commands in a lane contract are instructions: the operator runs them in the pinned worktree and pastes explicit evidence; the UI never claims prose commands ran. An evaluation can carry a Langfuse trace ID, which review history links to the configured Langfuse instance.

To inspect the loop without production logs, click Load representative replay on `/campaigns`, or:

```bash
python -m bin.campaign_loop replay
DT_OPERATOR=operator python -m bin.campaign_loop notifications --status unread
```

The seed is labeled representative; unavailable lane names, commit pins, and per-lane timings stay unknown. Bootstrap an owner by running the UI with an explicit `DT_OPERATOR` (e.g. `DT_OPERATOR=operator mix phx.server` from `ui/`). The owner creates expiring access codes in the control room; redeeming one creates a signed campaign-scoped browser session, and the ledger stores only the token digest. Query parameters cannot select a principal. CLI mutations and human finding dispositions fail closed without an authoritative identity; they never write as an anonymous operator.

## Environment

| Var | Default | Purpose |
|-----|---------|---------|
| `DATA_TOURNAMENTS_HOME` | `/tmp/data-tournaments` | Runtime state: logs, locks, slot files, uploads |
| `DATA_TOURNAMENTS_BIN`  | `$(realpath bin)`        | Where the scripts live |
| `DATA_TOURNAMENTS_CONFIGS` | `$(repo)/configs`     | Where tournament JSON configs live |
| `TOURNAMENT_BROWSE_ROOTS` | `$HOME/projects:/tmp` | Server-side file-browser sandbox |
| `LANGFUSE_PUBLIC_KEY` | _(required for tracing)_ | Langfuse API public key |
| `LANGFUSE_SECRET_KEY` | _(required for tracing)_ | Langfuse API secret key |
| `LANGFUSE_HOST` | `https://cloud.langfuse.com` | Self-hosted: set to your instance URL |
| `PROMPT_BACKEND` | `auto` | `local` uses `${DATA_TOURNAMENTS_HOME}/prompts.json`; `langfuse` uses the API; `auto` selects Langfuse only when credentials exist |
| `OPENROUTER_API_KEY` | _(required for frontier panel)_ | Runs Kimi K3, GLM 5.2, and Claude Opus 5 generation/judging roles |
| `LLM_TIMEOUT_SECONDS` | `90` | Per-request timeout for DSPy judging and optimization roles (generation has its own default, below) |
| `LLM_NUM_RETRIES` | `2` | Retries after an LLM request failure (judging/optimization roles) |
| `GENERATOR_MAX_TOKENS` | `16384` | Output-token ceiling for card generation; sized for reasoning-heavy models whose hidden analysis precedes the parseable payload |
| `GENERATOR_TIMEOUT_SECONDS` | `LLM_TIMEOUT_SECONDS` or `180` | Per-request timeout for card generation (sized so a full 16K generation completes) |
| `GENERATOR_NUM_RETRIES` | `0` | Card generation fails fast; the corpus loop records the failure class and continues |
| `GENERATOR_MAX_ITEMS` | `50` | Per-run corpus item budget when no explicit `--limit` is passed; prevents one-LLM-call-per-file fan-out on large repositories |
| `OPTIMIZER_MIN_VALIDATION` / `OPTIMIZER_MIN_HOLDOUT` | `2` / `2` | Minimum eval-split sizes; below them the optimizer retains the production seed without spending LM budget |
| `TOURNAMENT_HERMES_CMD` | `nix run ~/projects/sandboxed-agents#hermes --` | argv prefix used to launch the Hermes agent. Override if your hermes install lives elsewhere (e.g. `TOURNAMENT_HERMES_CMD="hermes"`). |

The full variable reference (model-role selection, provider precedence, context budget) is the `bin/llm_config.py` module docstring, which all runtime code reads through. Without the Langfuse vars the orchestrator and MCP server still run end-to-end, only without traces, dataset runs, or judge scores. The LLM-judge evaluator also needs the API key named in `judge.api_key_env` (see Tournament config).

## One-time setup

```bash
nix develop                              # drops into a python+langfuse shell
./bin/setup-hermes-slots.sh 4            # builds the flake's MCP-server binary
                                         # and registers 4 Hermes slots that
                                         # invoke its absolute /nix/store path
cd ui && mix deps.get                    # only if you want the UI
```

Re-run `./bin/setup-hermes-slots.sh N` whenever `flake.nix` changes the pinned langfuse version: the slot's `command:` field must point at the new store path.

## Run a tournament from the CLI

```bash
nix develop -c ./bin/run-tournament.py configs/actions-hermes.json            # resume
nix develop -c ./bin/run-tournament.py configs/actions-hermes.json --fresh    # from scratch
# or via the flake:
nix run . -- configs/actions-hermes.json
```

Progress streams to stdout; the final winning markdown prints last. Each round prints its Langfuse dataset/run name for jumping to per-match scores in the trace UI.

## Run the UI

```bash
cd ui && nix shell nixpkgs#elixir nixpkgs#erlang -c mix phx.server
# → http://localhost:4000
```

The primary workflow starts at `/`:

1. Start: choose one evaluation lens.
2. Domains: configure the source, generate candidate pairs, see lifecycle progress.
3. Review: submit human verdicts, optionally scoped to one domain.
4. Results: compare candidates, source references, human verdicts, and the model panel by match.
5. Prompts: inspect versions and improve the rubric from reviewed examples.

Start separates two cases: Generate from a corpus (choose one lens: correctness, security, maintainability, tests/observability, conventions, or custom; generate focused candidates; judge every pair with that domain's brief) and Compare prepared artifacts (send existing files/documents directly into a bracket with one match prompt).

Keep unlike evaluation categories in separate domains so pairwise verdicts stay meaningful and both human and LLM raters use the matching domain-specific judge prompt. Code-domain globs may be comma-separated and recursive; dependency, cache, vendor, and build directories are skipped by default. After seven human verdicts in a domain, Improve rubric creates a prompt candidate trained only on that category's decisions.

`/inspect` is a raw, read-only diagnostic surface; use Results for reviewer-facing outcome analysis.

## Reverse proxy: one origin for app + Langfuse REST

### Local-only (Caddy, no public exposure)

`infra/Caddyfile` puts Caddy in front of Phoenix and proxies the Langfuse REST API; a single tunnel can expose both, but local dev needs no tunnel:

```bash
# terminal 1 — Phoenix
nix develop --command bash -c 'set -a && . .env && set +a && cd ui && PORT=4777 mix phx.server'

# terminal 2 — Caddy
nix develop --command caddy run --config infra/Caddyfile --adapter caddyfile
# → http://localhost:8080            — Phoenix
# → http://localhost:8080/lf/api/*   — Langfuse REST (path-stripped)
```

| var | default | what |
|---|---|---|
| `PROXY_LISTEN` | `:8080` | Caddy bind address |
| `PHOENIX_UPSTREAM` | `localhost:4777` | where `mix phx.server` is bound |
| `LANGFUSE_UPSTREAM` | `langfuse.example.com` | Langfuse FQDN (HTTPS) |

### Public URL via colmena fleet (preferred when you have one)

To reach the dev server from outside this Mac at e.g. `https://tournaments.example.com`, add an nginx vhost on the colmena host that already terminates TLS for `*.example.com` (in this fleet: `your-colmena-host`), with proxyPass pointed at the Mac's tailnet IP. `infra/colmena/tournaments.nix` is a staging copy of the colmena module (or inline the vhost block into `services/default.nix` for a smaller diff). Tailnet ACLs gate access.

On the Mac, run Phoenix with `PHX_LISTEN_ALL=1` so it binds `0.0.0.0:4000` instead of loopback:

```bash
nix develop --command bash -c '
  set -a && . .env && set +a
  cd ui && PORT=4000 PHX_LISTEN_ALL=1 mix phx.server
'
```

## Tournament config

The `configs/*.json` shape (defaults shown):

```jsonc
{
  "name":              "tournament",                 // also used as Langfuse dataset suffix
  "inputs":            ["path1", "path2"],           // round-1 files
  "parallelism":       0,                            // 0=auto (1, since Hermes is serial per-slot)
  "seed":              20260101,
  "db_path":           "/tmp/<name>.db",
  "workdir":           "/tmp/<name>",
  "match_prompt":      "<template>",                 // {LABEL},{INPUTS},{N_INPUTS}
  "required_sections": ["## ..."],
  "max_words":         500,
  "advance":           "synthesis",                  // "synthesis" | "winner"
  "judge": {
    "model":           "moonshotai/kimi-k3",
    "base_url":        "https://openrouter.ai/api/v1", // any OpenAI-compatible endpoint
    "api_key_env":     "OPENROUTER_API_KEY",
    "temperature":     0.0
  },
  "langfuse": {
    "host":            "https://cloud.langfuse.com",
    "tags":            ["tournament", "actions-style"]
  }
}
```

`advance` selects the next-round payload: `"synthesis"` (default) advances the agent's synthesis markdown (closest to the pre-Langfuse behavior; the synthesis already references the winner); `"winner"` advances the chosen input's raw content verbatim (stricter elimination: low-quality syntheses cannot survive past their round). Both modes record the full synthesis + `winner_id` + reasoning into the trace and the SQLite cache.

## Match prompt

`match_prompt` is a template with three placeholders: `{LABEL}`, `{INPUTS}` (numbered list `1. /path/a.ts\n2. /path/b.ts`), `{N_INPUTS}`. The agent must call `pick_winner(winner_id, reasoning, markdown)` exactly once and then stop.

## Evaluators

Every match's trace gets three scores:

| Evaluator | Type | What it checks |
|-----------|------|----------------|
| `required_sections_present` | BOOLEAN | All `required_sections` headings appear in the synthesis |
| `word_count_within_limit` | BOOLEAN | Synthesis ≤ `max_words` |
| `synthesis_quality_judge` | NUMERIC 0–1 | LLM-as-judge: coherence, specificity, defensibility of the chosen winner |

Plus a CATEGORICAL `winner_id` score (`input_1` or `input_2`) on every trace, for filtering the dataset run by which side won. The judge calls the OpenAI-compatible endpoint configured under `judge.*`; default `moonshotai/kimi-k3`. The judgement fabric uses a frontier panel of structured-output-capable models: Kimi K3, GLM 5.2, and Claude Opus 5.

## Context optimizer

The Prompt studio and each domain's Improve rubric action run a conservative DSPy + GEPA context-evolution pipeline: at least seven human judgements, duplicate card pairs removed, remaining examples deterministically partitioned into train, validation, and untouched holdout. Roles: Kimi K3 runs the judge and produces decision trajectories; GLM 5.2 reflects on per-example feedback while GEPA 0.1.4 searches a Pareto frontier under an explicit metric-call budget; Claude Opus 5 curates GEPA's discoveries into structured, incremental playbook entries without replacing the production seed prompt.

Seed and curated candidate are evaluated on the same untouched holdout. A candidate label is created only when the candidate improves the verdict metric, does not reduce exact accuracy, and does not increase invalid outputs; otherwise the run records `plateau` or `regression` and retains production. Every run saves its configuration, prompt lineage, GEPA checkpoints, paired outcomes, and decision under `$DATA_TOURNAMENTS_HOME/optimizer/`.

```sh
python bin/optimize.py --domain my-domain \
  --prompt-name judge-instructions:my-domain \
  --max-metric-calls 40 --seed 0
```

## Input sources (new tournament form)

Four combinable ways to specify inputs:

1. Server-side file browser: navigate folders, tick files, or `⊕` to select recursively. Sandbox is `TOURNAMENT_BROWSE_ROOTS`.
2. Upload: drag-and-drop from the browser.
3. Database query: sqlite:/// or postgres:// URL + a `SELECT name, content FROM …` query. Preview shows the first 5 rows; "Add to inputs" writes up to 1000 rows into `$uploads/<name>/` and selects them.
4. JS transform: upload one source file and write a JS function `process(input) -> [{name, content}, ...]`; each returned item becomes one input. Requires `node` on PATH.

DB and JS sources must yield `{name, content}`; the UI writes each entry as `$uploads/<tournament-name>/<name>` and adds the path to the selected-inputs set.

For a scheduler-only rollout during an existing execution batch,
`CAMPAIGN_AUTHOR_RUNTIME` can pin the author command to its original immutable
Nix runtime directory. It must contain `bin/campaign_vm_agent.py` directly under
a Nix store entry. Keep this pin until the batch's author transitions are
terminal: changing the command changes their recorded provenance. Without the
pin, new author commands use the scheduler's runtime.
