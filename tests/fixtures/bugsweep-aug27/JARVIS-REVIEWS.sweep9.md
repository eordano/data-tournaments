# JARVIS Protocol Reviews

| Slug | Result | Complexity | QA Required | Summary |
|---|---|---|---|---|

| [launcher-status-send-aborts-launch](launcher-status-send-aborts-launch/jarvis-review.md) | FAIL | COMPLEX | YES | Root cause fixed at the right level: EventChannel::send becomes infallible, so a webview delivery failure can no longer be propagated into E0000_GENERIC_ERROR and retried into HX2 — a contract change, not three `let _ =`. Owner search, teardown trace and log-destination routing all check out; the per-invoke Sentry latch belongs on StatusChannel. Blocked on three small local defects, not on the design. |

## Blockers

### launcher-status-send-aborts-launch


- **File**: `core/src/installs/downloads.rs:117`
- **Rule**: Step 5 issue 10 — nullability-contract violation (a declaration that admits a state the code can never be in)
- **Finding**: `let mut sent_progress: Option<u8> = Some(0);` can never be `None` — the only write is `Some(progress)` — so the Option lies about the domain. Worse, the `Some(0)` seed is load-bearing [trimmed]

- **File**: `core/src/installs/downloads.rs:276`
- **Rule**: Task bar — a test that passes either way is a blocker; Step 5 issue 8 (infrastructure that cannot catch what it claims to)
- **Finding**: `download_progress_is_sent_at_most_once_per_percent` asserts `sends <= PERCENT_VALUES` (101), but with the `Some(0)` seed the implementation can emit at most 100 statuses (percents [trimmed]

- **File**: `src-tauri/src/lib.rs:33`
- **Rule**: CLAUDE.md §Conventions → Error codes ("Every distinct IO failure point should have its own Sentry error code … Specific codes let Sentry pivot on each failure independently")
- **Finding**: `const STATUS_DELIVERY_FAILED: &str = "STATUS_DELIVERY_FAILED"` is used as the `error_code` tag and fingerprint at :47-48. Every other `error_code` value in the codebase comes from [trimmed]


