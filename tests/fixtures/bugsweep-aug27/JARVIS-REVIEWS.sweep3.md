# JARVIS Protocol Reviews — bugsweep-aug27

4 lanes reviewed. 2 PASS, 2 FAIL. All 4 flagged QA_REQUIRED, all COMPLEX.

| slug | RESULT | COMPLEXITY | QA_REQUIRED | Summary |
|---|---|---|---|---|
| [launcher-status-send-aborts-launch](launcher-status-send-aborts-launch/jarvis-review.md) | FAIL | COMPLEX | YES | Contract change is the right root-cause fix and the owner search puts the flag in the right place, but the round-1 latch hoists a transport-specific and unverified "never recovers" premise into the shared trait; on Windows `FailedToSendMessage` also means a transiently full message queue, which the unthrottled per-chunk emitter itself causes, so the latch can drop the terminal error status and freeze the UI. Plus `start_label()?` left fallible and an STR that cannot reproduce. |

## Blockers

### launcher-status-send-aborts-launch


1. **`core/src/channel.rs:17`**
   Rule: STEP 2 root-cause / STEP 3 policy in the wrong owner; behaviour change beyond stated scope
   Finding: The round-1 latch stops all status delivery for the rest of the invoke after one failed `try_send`, justified by an unverified claim that a tauri channel never recovers. The transport [trimmed]
   Fix: latch the log (swap on the `AtomicBool`) and keep attempting delivery, and throttle the per-chunk emitter to percent transitions as the analytics call beside it already does.

2. **`core/src/flow.rs:64`**
   Rule: STEP 2 root cause not symptom; honest PR body
   Finding: The contract fix stops one line short: `let status = self.start_label()?;` still turns a status-construction failure into a step failure, and all five `start_label` impls [trimmed]
   Fix: `fn start_label(&self) -> Status;`, drop the `?`.

3. **`pr-draft.md:0`**
   Rule: honest PR body; QA is the only remaining gate (no Windows/macOS run)
   Finding: The QA section's suggested STR ("reload the webview with devtools while the progress bar is moving") cannot reproduce the bug: a page reload leaves the tao event loop alive, so [trimmed]
   Fix: state the real precondition (`EventLoopClosed` from a full/dead Windows message queue) and give QA an exercisable path.


