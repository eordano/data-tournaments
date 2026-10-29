# js-sdk-toolchain offline npm cache

The cache covers five package build flows and eleven test-fixture flows from
one pinned SDK source. `locks/` contains the five package locks;
`fixture-locks/` contains the ten build-ecs fixture locks and snapshot lock.
The deterministic alias project covers 384 distinct registry package versions.

Both package and fixture inventories pass source-manifest and exact local-link
checks. The fetched v2 cache passes its tarball/metadata audit, all sixteen
clean offline installs, and a final immutable-cache audit. Its NAR hash and
artifact byte identities are recorded in `artifact-manifest.json`. The expanded
checked Nix derivation built successfully, including all sixteen clean offline
installs; fresh microVM gates and deployment remain separate requirements.

Local links may traverse within the source tree to a pinned package manifest.
Escapes, unpinned targets, name/version drift, and extra links are rejected.
Dependency placement flags remain in each lock but do not create conflicting
tarball identities. Existing v2 source locks retain their omitted dist fields;
only pre-existing omissions are permitted in graph comparison, with concrete
tarball URLs and integrity verified separately by the cache auditor.

This directory binds cache inputs to commit
`ab46c8191eddd44d23a8e01bdf5fc7d7b7141986`. `source-contract.json` hashes the
root install inputs, five package-local flows, eleven fixture flows, and
the `build.spec.ts`, `common.ts`, and `helpers.ts` code that selects and runs
those flows. It also pins Node 24.21.0, npm 11.19.0, and the exact registry
origin used by the separately authorized lock acquisition. The pure
`lock_generation_invocation` helper describes that future boundary but never
executes it.

The cache is one `fetchNpmDeps` fixed-output derivation with
`fetcherVersion = 2`. Reviewed enriched v3 locks live under
`locks/` and `fixture-locks/`. `cache_contract.py build-alias` deterministically emits a private
master `package.json` and `package-lock.json`: every distinct real
`name@version` is represented by a hash-derived npm alias. This prevents two
versions of one package from collapsing while making the v2 fetcher include
the real package's tarball plus its corgi and full packuments.

The auditor opens all source, lock, cacache-index, and content descendants with
descriptor-relative no-follow traversal. It requires the exact v2 fetcher root
(`.fetcher-version`, the reviewed alias lock and `_cacache`), one canonical
index record per tarball, two per packument, and no unreferenced content. It
also enforces exact request/header metadata, aggregate byte and entry limits,
and stream-inspects each npm tgz for a single exact package identity under
canonical `package/` member paths. Offline verification reconstructs a private
writable cache, uses explicit empty
user/global npm configs, caps captured output, and compares every resulting
package-lock graph with its reviewed enriched lock.

No command in this directory contacts a registry. The acquired locks came from
a separate, narrow metadata fetch. Review and commit those bytes before
computing the fixed-output hash.

The release contract is incomplete until all of these are true:

1. all sixteen enriched locks are committed and match their pinned manifests;
2. the generated alias package and lock are committed byte-for-byte;
3. the v2 fixed-output hash is pinned;
4. the committed artifact manifest binds the reviewed enriched locks and alias
   package/lock byte identities;
5. the Nix build derives the generator from the pinned `nodejs_24` package and
   proves its Node and npm versions equal the source contract;
6. `cache_contract.py audit-cache` verifies every tarball's SRI, safe package
   identity, canonical cacache placement, and both exact normalized packuments;
7. clean copies of all sixteen package and fixture roots complete ordinary
   `npm install --offline --ignore-scripts` using only a private copy of that
   cache and produce the exact reviewed lock graphs;
8. deleting one required tarball or packument makes the check fail closed; and
9. the actual four validator gates pass in fresh, network-disabled microVMs.

Passing the cache checks does not establish deploy authorization or a passing
SDK workflow. Keep fixture installs, lint, build, and test results distinct
from the sixteen-flow cache contract. The older root-only npm cache remains
incomplete for package-local flows.
