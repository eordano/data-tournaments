# launcher-status-send-aborts-launch (trimmed fixture copy)

## Symptom
Sentry **LAUNCHER-RUST-HX2** "AttemptError: Error on attempt: 3, cause: Something went wrong. Please
close the launcher and open it again to try once more." — 35 users / 168 lifetime / 171 events in the
7d at scrape, newest sample `dcl-launcher-core@1.22.0` (2026-08-21); highest user count in the cohort.
The install/launch flow fails after its three silent attempts and the user is told to close and reopen

## Root cause
The `EventChannel` contract types a progress notification as part of a step's result. The only
production implementation (a tauri `Channel`) fails whenever the UI thread cannot take a posted message
— transiently when its 10 000-entry queue is full, which the per-chunk download emitter itself fills,
or permanently when the event loop is gone — a state the flow neither controls nor depends on: fetch,
