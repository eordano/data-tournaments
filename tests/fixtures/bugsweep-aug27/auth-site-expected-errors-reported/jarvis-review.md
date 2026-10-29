# PR review — `bugsweep/auth-site-expected-errors-reported` (decentraland/auth)

## Summary
Trimmed fixture copy.

---

REVIEW_RESULT: PASS ✅
COMPLEXITY: SIMPLE
COMPLEXITY_REASON: Touches only the Sentry reporting gate — one new pure `beforeSend` module extracted verbatim from `src/modules/analytics/sentry.ts` plus its spec — with no change to auth/signing, async/cancellation, DI, networking, or asset/memory paths.
QA_REQUIRED: YES
