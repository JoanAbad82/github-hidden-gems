# Prospective V1 pilot — fixed-window completion policy

**Owner decision:** 2026-12-27. Policy identifier: `V1_FIXED_WINDOW_COMPLETE_LIVE_DAYS`. First eligible start: 2026-12-28 UTC (first full UTC day after ratification). This is not authorization for a pilot, a lease, a release or a start date.

## Scope and compatibility

For the next owner-authorized pilot, evaluation uses the exact seven consecutive UTC calendar dates identified by the separately approved lease. Start is inclusive at 00:00 UTC; end is exclusive at 00:00 UTC seven days later. The start must be provided explicitly to the acceptance evaluator. The historical rolling API and archived reports retain their previous semantics; this policy does not retrospectively reinterpret any December or September evidence. Do not use the historical API to certify a prospective pilot. The command-line entry point requires an explicit pilot start when prospective history is present.

## Day credit and preserved evidence

Exactly one non-dry-run cycle with terminal result SUCCESS or SUCCESS_NO_FINDINGS is necessary to credit a complete UTC date. PARTIAL_SUCCESS and PARTIAL_SUCCESS_RATE_LIMIT are still valid terminal records and remain in history, including their Issues, all notified events, grades, usage and safety evidence, but do not earn day credit. Missing and dry-only days do not earn credit. Multiple live cycles on a date retain all their evidence and fail the uniqueness gate. A partial cycle cannot be replaced by a dry-run, a later success, or a sliding/restarted observation window. No backfill or extension is authorized.

All existing evidence consistency, integrity, budget, secret, duplicate, publication, exceptional-calibration and human grading criteria remain in force. Any hard failure still fails even on an incomplete or partial date. UDR retains the frozen GOOD+MAYBE numerator and complete notification denominator, including partial-cycle notifications. Where fewer than seven dates earn credit, UDR is descriptive/provisional only and the rate criterion stays pending. Seven dates without duplicate live rows and all grading/evidence gates passing are necessary for acceptance. At expiry an incomplete fixed pilot is not accepted; a later pilot requires a new authorization. The evaluator's PENDING state denotes unfulfilled evidence, not permission to extend.

## Read-only evaluation command

`hidden-gems validation-status --root <checkout> --db <isolated-snapshot.sqlite3> --gradings <ratified-gradings.yml> --pilot-start YYYY-MM-DD --markdown <report.md>`

Use the exact authorized start date, never an illustrative date or one chosen to improve results. Use an isolated, complete snapshot; the CLI scoped history adapter loads the full run inventory and reconciles per-run notification evidence. The report names the policy, expected start and exclusive expiry, complete dates, partial dates and longest consecutive complete-day streak. The date count for acceptance is not the number of stored rows. A failed or pending result must not be bypassed by evaluating another interval without authority.

## Deployment boundary

The producer, lease and scoring mechanisms are unchanged. This document and the code are a local candidate until reviewed and integrated under separate permission. No live execution, publication, new lease or economic commitment is granted. Historical labels and results are unchanged.
