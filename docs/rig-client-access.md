# Native client access for campaign agents

Hermes reaches the local Rig broker on forwarded port 18447 using a capability
bound to one actively authoring lane/work order. The broker accepts typed client
requests, not SSH commands, executable paths, arbitrary URLs, or wallet commands.
The native supervisor launches verified artifacts against `https://dcl.one`, owns
the process, shares the Unity compiler lock, and limits each session to 15 minutes.
Native clients run under their existing Windows/macOS accounts; this is an agent
API boundary, not an operating-system sandbox for the client.

The operator artifact manifest at
`/var/lib/data-tournaments-unity-pool/client-artifacts.json` maps host names to
`binary`, `binary_sha256`, `source_sha`, and a `metaforge` object with `binary` and
`account`. Neither paths nor account selection come from the agent. A missing
verified artifact fails the request instead of leaving it queued indefinitely.

Each start invokes only:

```
metaforge --skip-update-check account login ACCOUNT --id 0 --non-interactive
```

This prepares a local cached identity, without `--auto-login`, registration,
profile publication, or update checks. MetaForge output is discarded. Prior
Explorer preferences are saved on the native host and restored when the
supervisor exits. Login is refused while another Explorer process is running.
A failed or expired login is reported without returning credentials. Expired
accounts require operator renewal; agents cannot export identities or seeds.

`start`, `status`, `logs`, `stop`, and MCP calls use the same work-order
capability. `mcp` with `method: tools/list` discovers the client's schemas.
AltTester requests fail explicitly until a verified transport is installed.
A development build and a successful login are not evidence that an issue is
fixed or that a scene has loaded.

## Qualification, 2026-09-17 UTC

The macOS worker: official MetaForge 2.15.0 macOS release installed after checking its
published SHA-256. MetaForge prepared the test identity and the supervised client
started. MCP discovery, state queries, and screenshot capture succeeded.
The client remained at initialization because `https://dcl.one/about` returned
503 with `comms.healthy=false`. In-world authentication and interactions are
therefore not yet verified. The test wallet seed stayed on the Windows worker; only its delegated
identity was provisioned on the macOS worker.

The Windows worker: MetaForge local identity login verified. The player build log records
`RESULT=Succeeded errors=0` at source
`868dd97faa52549d9124ee6c6211319887c473ae`, Unity 6000.5.9f1. The earlier compiler-only
completion detector reported this player build as blocked; do not confuse that
record with a failed player compilation. Native client control qualification is
separate from compilation.

## Recheck after realm recovery, 2026-09-18 UTC

`https://dcl.one/about` returned 200 with `healthy=true` and
`comms.healthy=true`. Fresh supervised clients used a dedicated test identity on the Windows worker and
a delegated test identity on the macOS worker. Both clients loaded
an authenticated player profile. Both successfully changed the camera mode
through MCP, reported the requested mode, returned a screenshot, and restored
the original camera mode.

World entry still did not complete. Both remained at `LandscapeLoading`, with
no ready scene at parcel (0,0). Native logs on both hosts record
`LoadLandscapeStartupOperation` failing with a null-reference exception in
`DCL.Landscape.Systems.RenderGroundSystem.GetTerrainBounds()`, and repeated
`Timeout: Multiplayer services are offline. Try again later` errors. A healthy
`/about` response does not establish a working multiplayer session. These are
remaining startup failures; the MetaForge identity and MCP-control checks pass.

Native session receipts:

- The Windows worker: `6e02599f3c181c12f99d32fd7b9952e4`
- The macOS worker: `45c07862d3057fb970626668c962cf61`

Both smoke-test sessions were stopped through their own supervisor stop markers.

Concurrent clients must use distinct authentication identities. The executor
reserves the identity before starting a login, including across worker hosts.
Unknown identities serialize conservatively. To allow concurrency, the trusted
artifact configuration supplies `authentication_identity_sha256`, the SHA-256
of the authenticated wallet address normalized to lowercase UTF-8. Operators
must verify that it matches the configured MetaForge account; account aliases
or host names do not prove different wallets. A session retains its reservation
through `starting`, `running`, and `stopping`; it releases only at a terminal
state. This reservation does not serialize compilation or native regression jobs.
