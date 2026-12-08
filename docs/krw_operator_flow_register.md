# Offline KRW flow register

Step 2 of [issue #201](https://github.com/k11tos/usa_stock_finder/issues/201) provides local flow management and report-only regeneration on private copies. The scheduled runner defaults to strict verification. Use an isolated output directory when exercising the operator policy before rollout.

## Synthetic exercise

From the checkout, create synthetic observations and a reviewed calendar:

```bash
krw_trial=$(mktemp -d)
export krw_trial
python - <<'PY'
import os
from pathlib import Path
from tests.test_krw_twr import snapshot, write_csv, write_test_calendar
from tools.broker_equity import HEADERS

root = Path(os.environ["krw_trial"])
write_csv(root / "observations.csv", HEADERS, [snapshot(1, 100), snapshot(2, 160)])
write_test_calendar(root / "calendar.csv", {1, 2})
PY

krw_flow() {
  python -m tools.manage_krw_flows \
    --snapshots "$krw_trial/observations.csv" \
    --calendar "$krw_trial/calendar.csv" \
    --ledger "$krw_trial/flows.csv" --output "$krw_trial/report" \
    --effective-from-run-id run-1 --effective-from-kst '2026-01-01T16:00:00+09:00' "$@"
}

krw_plan=$(krw_flow preview initialize --request-id init-1)
krw_flow initialize --request-id init-1 \
  --plan-id "$(python -c 'import json,sys; print(json.load(sys.stdin)["plan_id"])' <<< "$krw_plan")"

krw_deposit=(
  --record-id deposit-1 --classification deposit --amount-krw 50
  --effective-at '2026-01-02T16:00:00+09:00'
  --interval-start '2026-01-01T16:00:00+09:00'
  --interval-end '2026-01-02T16:00:00+09:00'
  --timing end --boundary-order before_closing --verification-status verified
  --source synthetic-statement --memo 'Synthetic deposit before closing valuation'
)
krw_flow preview add --request-id add-1 "${krw_deposit[@]}"
```

Review the preview, then run `krw_flow add --request-id add-1 --plan-id PLAN_ID "${krw_deposit[@]}"` with its returned ID. The synthetic report starts with 60% assumption-based TWR and recomputes to 10% after the deposit. `krw_flow list` shows the current revision, publication status and registered evidence. Use `preview edit` with a fresh request ID, the same record ID, and the complete corrected event fields. Use `preview delete` with a fresh request ID and the target record ID. Apply each preview with the same arguments and its plan ID. For shell use with private data, restrict terminal access, shell history and process visibility. `list` includes private source and memo fields.

## Evidence and confirmation

- Keep the existing reviewed CSV as the canonical ledger. `initialize` creates a header-only CSV if the file is missing. To work with an existing ledger, preview an event change directly. A plan binds the snapshot bytes, reviewed calendar, ledger revision, policy, destination and command. If any change, preview again.
- Use one stable request ID per intended change and one stable record ID per cash event. Replaying an already committed request with identical evidence returns the current revision. A distinct request cannot reuse a deleted record ID. A plan is the operator's confirmation of exactly the proposed changes.
- Deposits and domestic-to-overseas cash transfers require a positive KRW amount. Withdrawals and overseas-to-domestic cash transfers require a negative amount. Internal trades, currency conversion, dividends, taxes and fees stay outside this register. In-kind transfers need a separate reviewed valuation method.
- Enter the effective timestamp with an explicit UTC offset or, when timing is unknown, the actual KST date. Enter declared endpoints as exact snapshot instants. For boundary-valued events, the observed time must match the boundary and the operator must independently confirm order with `after_opening` or `before_closing`. If the evidence only gives timestamp equality, enter `unknown`. Intraday and unknown timing stay unavailable for exact TWR. When endpoints are absent, superseded or outside reviewed calendar coverage, the event remains visible as awaiting an interval. An overlapping declaration blocks assumption-based calculations until reviewed.
- A row marked `verified` represents operator-reviewed evidence for that event. An interval with such events and no independent completeness attestation can calculate only under the operator-managed completeness assumption. A `pending` event blocks that interval. Changing prior reviewed evidence or rebinding a superseded event requires `--correction-reason` and a confirmed plan. Corrections invalidate old completeness. Deleting or moving a pending event retains an incompleteness marker for the original interval. Use the separate reconciliation command after reviewing the entire interval against private evidence.
- Offline regeneration records unavailable benchmark and excess returns because it has no offline benchmark/FX input. It uses the existing strict calendar, observation selection and boundary TWR. It neither executes the strategy nor sends notifications.

## Resolve an incomplete interval from the CLI

The [private management page](krw_flow_management_web.md#reconcile-an-interval) supports the same audited reconciliation for routine operation. Use the CLI procedure below for local recovery or review of an isolated copy.

1. Run `krw_flow list` after the confirmed correction. Find the `incomplete` attestation and record its ID and exact interval timestamps. The row's `selected_runs` gives the current opening and closing run IDs, in that order. Confirm both IDs and timestamps against the reviewed observations. If the pair is absent or the calendar is invalid, resolve the observation or calendar discrepancy before proceeding.
2. Review every external cash event in that interval against the private original evidence. Correct any pending or superseded event with a confirmed `edit` or `delete`. For a re-reviewed event with a superseded run, use the corrected evidence reference and a correction reason. Keep all signed events in the list for a nonzero-flow review, even when the amounts offset. Use `--zero` only after confirming the interval contains no external events.
3. Preview the reconciliation using a fresh request ID, an opaque reference to the complete review, a correction reason and explicit review confirmation. The example uses one event. Repeat `--event-id` for every event in the interval, or replace the event arguments with `--zero` after a verified zero-flow review.

```bash
krw_review=(
  --request-id reconcile-1
  --record-id OPERATOR_INCOMPLETE_ATTESTATION_ID
  --opening-run-id OPENING_RUN_ID --closing-run-id CLOSING_RUN_ID
  --review-ref private-statement-review-1
  --correction-reason 'Rechecked the complete interval after correcting the deposit'
  --reviewed --event-id deposit-1
)
krw_plan=$(krw_flow reconcile --preview "${krw_review[@]}")
printf '%s\n' "$krw_plan"
```

4. Review the preview's `selected_runs`, `reviewed_event_ids`, and `affected_records`. Apply with the identical arguments and its plan ID.

```bash
krw_flow reconcile "${krw_review[@]}" \
  --plan-id "$(python -c 'import json,sys; print(json.load(sys.stdin)["plan_id"])' <<< "$krw_plan")"
krw_flow list
```

A successful reconciliation replaces the incomplete attestation under its original ID and leaves the cash event rows intact. The private journal retains the exact before and after CSV, reviewed event IDs, snapshot identities, evidence reference and correction reason. Verified completeness can still produce N/A TWR if timing is intraday or unknown. If a plan becomes stale, review the current evidence and preview again. If the write or report is interrupted, run `krw_flow retry` with the same paths and policy. If recovery finds the write committed, rerunning the identical request returns the current revision without another change. If recovery finds the write uncommitted, preview and confirm the reconciliation again.

## Publication and recovery

The journal lives alongside the ledger in `flows.csv.operator-v1/` with owner-only access. Each version-1 entry stores the request, approval, selected run identities, and exact before and after CSV backups with hashes. Keep the ledger, journal and evidence inputs outside the served directory. Back up the journal with the ledger, including any pending intent. Full CSV backups make disk use grow with the number of changes. Keep the storage on a local Linux filesystem that supports `flock`, directory `fsync` and the existing atomic directory exchange.

Operator builds and scheduled reports take the same output publication lock. They acquire the snapshot inode, calendar sidecar and ledger sidecar in that order. The reviewed batch writer takes the same evidence locks and refuses to write while an operator intent is pending. Never delete or replace sidecar lock files. Lock acquisition times out after 15 seconds per lock. A report rechecks the captured inputs before publishing. A later scheduled report uses the configured scheduled policy. A reviewed batch update changes the evidence revision and requires a report refresh through the appropriate existing runner or the operator’s `retry`.

The operator command publishes an unavailable pending bundle at both the report root and `latest` before a canonical CSV replacement. It then fsyncs the intent, installs the durable CSV, and commits the journal entry. If interrupted, run `retry` with the same paths and policy. Recovery compares the ledger's exact digest to the pending entry. If it matches the before image, the uncommitted intent is discarded. If it matches the after image, the journal is finalized. If it matches neither, recovery leaves the files in place for inspection.

A failed render publishes an unavailable bundle and returns exit status 3. `retry` regenerates from current evidence without creating another ledger revision. Use `list` to compare the input revision and both currently published copies. It returns `retry_required` if they differ or if the scheduled runner subsequently replaced the operator report. The API and CLI treat an accurately published N/A report as a successful generation, distinct from a render or publication failure.

For a routine rollback, preview and confirm a compensating change using the private before image. Restore prior event fields with `edit`, remove an unwanted event with `delete`, or register a deleted event under a fresh ID and reference its prior ID in the memo. Keep any invalidated completeness for independent review. For interrupted writes with mismatched digests, pause all local readers and writers, save the current private files, and recover a consistent ledger and journal from the same backup point. For an outstanding intent, restore only an independently verified byte-for-byte matching before or after image, with the original restrictive permissions. Keep a copy of the divergent files and the recovery decision. Restart with `retry` to verify the digest and regenerate before serving the report again.
