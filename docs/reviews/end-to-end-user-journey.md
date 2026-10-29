# End-to-End User Journey Review (Wave-8 A3)

Date: 2026-08-17 · Commit: 031798b · Scores superseded by
[wave-8-final-synthesis.md](wave-8-final-synthesis.md); the findings and
evidence below stand as the record of the 031798b walk.

Method: live Phoenix app on `http://localhost:4020` (PROMPT_BACKEND=local,
fresh DATA_TOURNAMENTS_HOME=/tmp/dt-journey2), blank-state pass first,
then a seeded pass (catalog project + source, awaiting-approval workflow
run, campaign + finding in DB), then resilience spot-checks. Severity tags:
BLOCKER (journey step impossible), MAJOR (CLI-only or serious friction),
MINOR (works but confusing), POLISH (cosmetic). Journey definition:
[../plans/wave-8-shipping-tool.md](../plans/wave-8-shipping-tool.md)
§"The target user journey".

Verdict at 031798b: 0/11 charter steps fully work in the browser (4
partial · 3 CLI-only · 4 missing); no crashes anywhere; the campaign layer
(steps 3–5) has live schema + data and zero UI; landscape creation (step 1)
is CLI-only by its own empty state; approval identity is a server env var.
15 findings (3 BLOCKER, 6 MAJOR).

## 1. Blank-state pass (new user, empty home dir)

All 13 registered routes return HTTP 200 on a fresh home dir. Route list:
[waves-1-7-acceptance-matrix.md](waves-1-7-acceptance-matrix.md) §1 ui/.
There is no campaign route — `/campaigns` → 404.

| Route | What a new user sees | Empty state quality |
|---|---|---|
| `/`, `/start` | "Start with one question" onboarding: 5-step explainer (Source → Generate → Review → Compare → Improve), 5 starter categories + custom, link to direct brackets | ✅ Best page in the app; real funnel with CTAs |
| `/domains` | "No domains yet" + explainer + "Choose your first evaluation category →" CTA + "+ New domain" | ✅ CTA-driven |
| `/domains/new?starter=correctness` | 2-step wizard, lens pre-filled from starter, name/goal/corpus (inline · filesystem · sqlite), "Draft prompts →" | ✅ In-UI creation path |
| `/catalog` | "No projects in the catalog yet. Projects are registered from the command line: `python3 bin/catalog.py create-project`" | ⚠️ Dead wall — tells you to leave the browser |
| `/judge` (and `?domain=x`) | "Inbox zero" + banner "fabric DB missing — run `bin/judgement.py init`" | ⚠️ Graceful, remedy is CLI |
| `/results` | "Judgement database has not been initialized yet", 0 ratings/0 matches, CTAs to Domains & Review queue | ✅ CTA-driven |
| `/runs` | "No workflow runs recorded yet. Runs appear when a release workflow starts: `python3 -m bin.release_workflow.client start`" | ⚠️ Dead wall — CLI is the only ignition |
| `/prompts` | Prompt studio, backend = Local store, empty-store hint "Create a domain or initialize the judgement fabric" | ⚠️ F-6: model dropdowns polluted |
| `/brackets` | "No direct brackets yet. Click + new" | ✅ CTA |
| `/new` | Direct-bracket builder: server file browser, drag-drop upload, DB-query source, JS-transform source, match-prompt presets | ✅ Most capable creation UI |
| `/inspect` | Read-only counts (domains 0 / pending 0 / scores 0), JSON/CSV export, pointer to Results | ✅ Honest advanced view |
| `/campaigns` | 404 — no such route | ❌ Campaign layer absent from UI |

Findings:

- F-1 · BLOCKER (step 1). Landscape/catalog creation is CLI-only and the
  `/catalog` empty state says so on screen ("registered from the command
  line: python3 bin/catalog.py create-project"); step 1 requires "from the
  UI, no CLI seeding".
- F-2 · BLOCKER (step 3). No campaign UI: no route, nav entry, or mention
  of campaigns in any rendered page. `/campaigns` 404s.
- F-3 · MAJOR. `/runs` cannot start a run; empty state hands the user a
  `python3 -m bin.release_workflow.client start` incantation. Steps 9–10
  can only be observed in the browser, never initiated.
- F-4 · MAJOR. `/judge` blank-state remedy is "run `python3
  bin/judgement.py init` from the project root"; the fabric DB should be
  auto-initialized (or one-click) — a new user hits a CLI wall on the
  "Review" nav tab within 30 seconds.
- F-5 · MINOR. Two parallel product spines in the nav (domain tournaments
  vs. landscape/runs/catalog) with no explanation of how they relate;
  `/start` onboards only the tournament spine and never mentions
  Catalog/Runs.
- F-6 · MAJOR. `/prompts` model dropdowns (Judge / Reflection / Curator)
  list whisper STT variants, kokoro/qwen3 TTS voices, embedding models —
  25+ entries of which maybe 2 are chat models. The backend model list is
  passed through unfiltered; `whisper-large-v3` is selectable as Judge.
- F-7 · MINOR. `/new` server-side file browser defaults to a hardcoded
  macOS home path that does not exist on this machine, so the picker
  starts on a dead directory.
- F-8 · POLISH. Nav says "Review" but the page is "Review queue" (route
  `/judge`); "Results" is served by `JudgementsLive` and `/judgements` is
  an unlisted alias.

## 2. Seeded pass

Seed (repo root, python3): `bin.catalog` init +
`create_project("unity-explorer")` + 2× `create_source(...)` (github
tier1, sentry tier2); `bin.workflow_runs` start + record_stage (build,
canary done; approval pending) + set_status `awaiting-approval`;
`bin.campaigns` create_campaign("bugsweep-aug", bugsweep) +
create_finding("npe-scene-loader").

### /catalog project detail

`/catalog` shows a project card (name, status pill, description, updated
date, "0 components · 2 sources · 0 snapshots"); `/catalog/unity-explorer`
renders Components / Sources / Snapshots. Sources show name, kind, trust
badge (`TIER1 · system`, `TIER2 · internal`) and locator.

- F-9 · MAJOR (step 2). Source rows show only kind, trust tier, locator:
  no health, last-sync timestamp, credential status, or verify/sync
  action — step 2 is ¼ implemented (trust tier only) and display-only.
- F-10 · MINOR. Catalog detail is entirely read-only: no add
  component/source, edit, or snapshot capture (consistent with F-1).

### /runs list + detail (awaiting-approval, DT_OPERATOR unset)

`/runs` lists the seeded run: status pill `awaiting-approval`, workflow
id, "3 stages · started …". `/runs/release-unity-explorer-0001` shows run
id, temporal run id, a stage timeline (build ✓ done, canary ✓ done,
approval pending, each timestamped) and an Approval panel. With
`DT_OPERATOR` unset the Approve/Reject buttons render `disabled` with the
hint "No operator identity — set `DT_OPERATOR` to enable approval."
(verified in the HTML: `<button … value="approve" … disabled
id="approve-button">`) — correct fail-closed behavior.

- F-11 · MAJOR (step 8). The "authenticated principal" is a server-side
  env var (`System.get_env("DT_OPERATOR")`, `runs_live.ex:73`), not a
  browser identity: anyone reaching the UI approves as whoever booted the
  server. Step 8 needs per-user auth (login/session, or at minimum an
  operator prompt with an audit note).
- F-12 · MINOR. Run detail shows nothing about what is being approved: no
  spec digest (seed had none), no patch/test evidence panel, no diff —
  step 9's "inspect patch + test evidence" surface does not exist.
- F-13 · POLISH. Temporal run id truncated in display ("run-aaaa-bbb" for
  `run-aaaa-bbbb`) with no copy affordance.

### /judge (seeded)

Once the judgement DB exists, `/judge` shows "Review queue · 0 pending ·
0 ratings recorded" and "Inbox zero" with next-step hints ("Generate pairs
from a domain, or check the results page"); the "fabric DB missing" banner
is gone. Nothing beyond F-4.

### Campaigns: in the DB but no UI

The seed's `campaign(bugsweep-aug, kind=bugsweep, objective, time window,
base_commit)` and `finding(npe-scene-loader, sentry, root cause, dedup
notes)` are present in the same `/tmp/dt-journey2/judgements.db` the UI
reads (tables `campaign`, `finding`, `finding_evidence`, plus
`lens_verdict` / `validation_ledger` indexes).

- F-14 · BLOCKER (steps 3–5). `grep -ric campaign ui/lib/` → zero matches.
  The schema for campaigns, findings, finding evidence, lens verdicts and
  the validation ledger exists and accepts writes, but no LiveView, route,
  nav entry or read-only table renders any of it. A user who ran
  `bin/campaigns.py` would never see the results.

## 3. Resilience spot-checks

| Probe | Actual | Severity |
|---|---|---|
| Unknown route `/nope` | HTTP 404 (no crash, no 500) | ✅ OK |
| Bad run id `/runs/not-a-run` | HTTP 200, "No run recorded for not-a-run" + "Back to runs" link | ✅ graceful (see F-15) |
| Bad project `/catalog/unity-explorer` pre-seed | HTTP 200, "No project named unity-explorer in the catalog" + back link | ✅ graceful |
| Bad domain param `/judge?domain=x` | HTTP 200, "Filtered to x · clear" chip + Inbox zero (pre-init it additionally showed the fabric-DB banner instead of erroring) | ✅ graceful |

- F-15 · POLISH. Entity-not-found pages (`/runs/:id`, `/catalog/:project`)
  return HTTP 200 with an inline "not found" body — fine for humans, wrong
  for tooling/monitoring (a dead link never registers as an error).

## 4. Scored journey table at 031798b (superseded — see synthesis "Was" column)

Score: ✅ works-in-UI · 🟡 partial-in-UI · ⌨️ CLI-only · ❌ missing

| # | Charter step | Score | Evidence |
|---|---|---|---|
| 1 | Create Landscape from UI | ⌨️ | `/catalog` empty state instructs `python3 bin/catalog.py create-project` (F-1); UI is a read-only mirror |
| 2 | Verify sources | 🟡 | kind + trust tier + locator only; no health/last-sync/credential status, no verify action (F-9) |
| 3 | Start Campaign | ⌨️ / ❌ UI | `bin/campaigns.py create_campaign` persists; `/campaigns` 404, 0 grep hits in `ui/lib` (F-2, F-14) |
| 4 | Collect signals | ❌ | no signal-collection surface; findings in DB invisible (F-14) |
| 5 | Triage findings | ❌ | `finding` + `finding_evidence` render nowhere (F-14) |
| 6 | Generate cited WorkOrders | ⌨️/🟡 | `/domains/new` generates tournament candidates; no WorkOrder/cited_evidence surface reachable; generation never stamps cited_evidence at this commit |
| 7 | Judge | 🟡 | `/judge` queue UI polished but blank until `bin/judgement.py init` or a full domain generation run feeds it (F-4) |
| 8 | Approve | 🟡 | fail-closed disabled buttons + hint verified; identity = `DT_OPERATOR` env var (F-11) |
| 9 | Execute | ⌨️ | runs observable in `/runs` but startable only via `python3 -m bin.release_workflow.client`; no patch/test evidence panel (F-3, F-12) |
| 10 | Ship | ❌ | build/canary stage names display; no PR link, CI state, promote/rollback controls; stages are stubs at this commit |
| 11 | Learn | ❌ | no rules/proposals/promotion surface or nav entry |

Summary: 4 partial (2, 7, 8, charitably 6), 3 CLI-only (1, 3, 9), 4 missing
(4, 5, 10, 11).

## 5. Ranking and quick wins (as recommended at 031798b)

Ranked gaps: F-2/F-14 (BLOCKER), F-1 (BLOCKER), F-3, F-11, F-9, F-4, F-6
(MAJOR), F-5, F-12 (MINOR), F-7 + F-15 (POLISH).

Quick wins proposed, all since landed as B7 (see synthesis):
1. Read-only `CampaignsLive` listing `campaign` + `finding` rows from the
   DB the UI already opens, linked from `/catalog/:project`, mirroring how
   `/runs` mirrors `workflow_run`.
2. Auto-init the judgement DB on first LiveView mount (or a one-click
   "Initialize" button in the `/judge` banner) with the same init the CLI
   runs (F-4).
3. Filter the prompt-studio model dropdowns to chat-capable models, or
   sort LLMs first with a "show all" toggle (F-6).

## Appendix: environment notes

- Server: `PORT=4020 PROMPT_BACKEND=local DATA_TOURNAMENTS_HOME=/tmp/dt-journey2 mix phx.server`;
  killed at end of review; seeded state remains in /tmp/dt-journey2.
- One planned probe (`/judge?domain=<script>` XSS-shaped param) was not
  executed (command denied in the review environment); no XSS claim is
  made either way.
