# JARVIS Protocol Reviews — bugsweep-aug27

5 lanes reviewed: 3 PASS, 2 FAIL.

## Verdicts

| [launcher-status-send-aborts-launch](launcher-status-send-aborts-launch/jarvis-review.md) | FAIL | COMPLEX | YES | Correct root-cause fix (EventChannel::send now absorbs the transport failure instead of aborting launch), but the absorbed error is logged at the default target and once per status rather than once per transition — on the PR's own multi-hundred-MB download scenario this floods sentry-log breadcrumbs (evicting the real `flow.attempt` context) and pads output.log. |
| [online-players-null-peer-position](online-players-null-peer-position/jarvis-review.md) | PASS | COMPLEX | YES | Root-cause fix, not a defensive null-check: archipelago-workers provably emits NaN heartbeat coordinates as JSON null, so the non-nullable float[] DTO was the lie. Converter is the sole owner holding both raw value and client need; test genuinely RED at pin. |
| [auth-site-expected-errors-reported](auth-site-expected-errors-reported/jarvis-review.md) | PASS | SIMPLE | YES | Cause, not symptom, on both counts: reporter gate now consults the app's own wallet-rejection predicates, and the GTM filter no longer keys on frame filenames (a script that fails to load leaves no frame). Independently reproduced RED at the seam and GREEN at HEAD. |

## Blockers

### launcher-status-send-aborts-launch


- **core/src/channel.rs:12** — *Step 5A.4 performance / 5A.6 problematic logic; repo convention: handled conditions log with target `LogDestination::File.as_target()` (core/src/flow.rs:183,212, from [trimmed]
  The absorbed transport failure is logged once per status with the default log target, so `CombinedLog` (core/src/logs.rs:87-101) forwards each record to sentry-log as a breadcrumb. The busiest send [trimmed]


