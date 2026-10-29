# Minimal project workflow

The browser has four screens: `/projects`, `/projects/:project`,
`/campaigns/:name`, and `/campaigns/:name/work-orders/:order`.

1. Create a project with a goal.
2. Choose sources from the Lore/Umbrella catalog by type, connection and search,
   preview their content, and attach them. The catalog includes Forge repositories
   and open issues, unresolved Sentry bugs, active situations, recent forum posts,
   skill files, agent instructions and operating docs. New feedback can be written
   directly. A server-side lookup supplies the content and digest; browser-submitted
   content cannot replace a selected catalog entry.
3. Start a campaign. Its goal and source snapshot are immutable inputs to the
   existing work-order generator. Work orders appear as each is persisted.
4. Compare priorities on the campaign page. A decided queue can begin execution
   before the remaining comparisons finish.
5. Open an order to follow recorded agent output, its patch, and deterministic
   verification. Worker heartbeat expiry is respected; a waiting row does not
   imply an agent is running.
6. Once the current commit passes validation, request a pull request. The worker
   rechecks membership, shipping permissions and the exact tested commit, pushes
   an immutable branch, and records the resulting URL. It never merges or deploys.

The current executor retains its bounded, immutable selection (at most ten
orders per run). Later judgements do not replace work already selected. Sources
of kind agent/environment supply generation context; executable workers and
verification commands remain deployment configuration. A repository must match
that worker's pinned repository or its explicitly configured `sourceUrls`.

The orchestrator host publishes to a writable `js-sdk-toolchain` fork on a private Forgejo instance.
The `decentraland/js-sdk-toolchain` repository remains a read-only pull mirror.
The coding worker exports a bounded Git bundle of the tested commit; a separate
publisher imports it into a fresh bare repository, checks its digest and commit,
rechecks validation and membership, and uses Forge's SSH AGit interface to open
or update the PR. It targets the fork's `main` branch and never merges. The
publisher uses a host-managed deploy SSH identity with
SSH-agent forwarding disabled. The agent worker receives no publishing key.

`data-tournaments-forge-publisher` runs every five seconds. Publication requires
explicit `ship:push:<forge-host>/<owner>/js-sdk-toolchain` and corresponding `ship:pr`
authorization policies as well as the campaign owner/editor role. Missing access
produces a visible blocked request. Tests exercise real bundle creation/import,
while mocking the external PR push. No new PR is manufactured from the historical
SDK replay, whose full SDK verification remains incomplete.

Historical campaign records and their trajectory evidence remain in the database.
The SDK PR 1594 replay remains closed and never becomes a fresh execution merely
because its page is opened.

The `data-tournaments-sources` timer refreshes a bounded catalog every five minutes
as the existing Lore owner. Database credentials stay in Lore's configuration and
all catalog SQL uses read-only transactions with timeouts, pinned to the Lore and
Umbrella clusters. The UI receives only the exported catalog, not home-directory
or credential access. The picker displays collection time and collection errors;
a failed feed is not represented as an empty, healthy feed. Existing project
sources remain snapshots; a campaign freezes those selected materials again.

Catalog bounds: 2,000 active repositories, 500 latest open Forge issues, 200 latest
unresolved Sentry issues, 500 active situations (respecting human dismissals), and
150 latest visible forum posts. Excerpts are limited to 18,000 characters and
marked when truncated. These are selectable records, not continuous subscriptions.


### Shared workspace permissions

Every signed-in user may judge and perform the actions exposed by the project
workflow. The browser scope must still be valid. Browser requests to start or
retry campaigns and publish changes enroll that actor as a campaign owner in the
backend ledger; subsequent worker operations retain the requesting identity.
PR requests also grant that actor access to the configured active shipping
policies for pushing and opening PRs. Repository scopes, worker credentials and
exact-commit verification still apply. Anonymous requests remain rejected.
