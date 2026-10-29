# Known issues / tracked follow-ups

## Truncation detection depends on provider finish_reason (2026-08-16)

Status: open, deferred by design from commit 50bf344.

`bin/generators/card_gen.py` classifies a generation as `truncation` when the adapter parse fails AND the winning call's `finish_reason` indicates length exhaustion, and rejects repaired-but-truncated JSON by checking that finish_reason. This closes the silent-repair hole for compliant providers.

Residual gap: a provider that returns an incomplete payload with `finish_reason="stop"`, or omits finish_reason, can still pass an incomplete-but-parseable payload as a success.

Proposed fix (separate change, needs compatibility tests): a required terminal sentinel field in the generation output schema (e.g. a final `"complete": true` key emitted last); fail items whose payload parses but lacks it. Completeness then depends on payload content alone, not provider metadata.

Why deferred: a schema-contract change touching every generator prompt and parser, beyond the failure-taxonomy scope of 50bf344. All specified failure classes (timeout / parse-error / truncation) are covered and tested for providers that report finish_reason correctly.
