# auth-site-expected-errors-reported (trimmed fixture copy)

## Symptom
Two expected conditions are reported to Sentry as application errors on `/auth/login`:

- `AUTH-SITE-13Q` "n: The user rejected the request." — 10 users / 28 lifetime, newest sample auth@5.0.1 on 2026-08-23.
  A user dismissed the MetaMask prompt while connecting.

## Root cause
`beforeSend` is the single owner of "what counts as an application error", and two expected outcomes reach Sentry because the
knowledge that classifies them never gets there:

1. The app decides a wallet rejection is expected per call site (`isUserRejectedTransaction` at three UI sites) instead of at the
