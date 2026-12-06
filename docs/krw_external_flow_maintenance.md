# Record reviewed KRW external-flow evidence

The offline updater records an operator's evidence in the [KRW TWR ledger](krw_time_weighted_return.md#explicit-ledger-and-verification).
Review the exact selected snapshot instants against complete private broker
history for the portfolio valued by KIS `CTRP6504R`. Check all relevant
account movements, directions, pages, and boundary ordering. The
[Stage A research](research/krw_flow_api_feasibility.md) documents the gaps in
automated KIS evidence. A zero batch asserts that the review found no external
events in each new interval. An empty export, a balanced net amount, or an
account balance change cannot establish this. Resume at the last reconciled
closing observation. The operator already reconciled production through
2026-12-04.

## List, plan, apply to a private copy

From the repository root, set the three input paths to private, stable CSVs
and set `START` and `END` to the opening and closing KST observation dates.
Copy inputs while their writers are idle. Use the reviewed collector calendar
including intervening weekends and exceptions.

```bash
repo=$PWD
umask 077
trial=$(mktemp -d)
cp -- "$SNAPSHOTS" "$trial/snapshots.csv"
cp -- "$CALENDAR" "$trial/calendar.csv"
if [ -f "$LEDGER" ]; then
  cp -- "$LEDGER" "$trial/original.csv"
  cp -- "$trial/original.csv" "$trial/ledger.csv"
fi

args=(--snapshots "$trial/snapshots.csv" --calendar "$trial/calendar.csv"
      --ledger "$trial/ledger.csv" --start "$START" --end "$END")
python -m tools.update_krw_external_flows "${args[@]}"
```

Review every printed adjacent pair that needs new evidence, including both
exact timestamps. Resolve rejected observations, missing endpoints, schedule
gaps and conflicts before proceeding. If you reviewed the scoped broker
history and confirmed zero events in the new intervals, plan with one opaque
reference. Keep the statements and evidence notes in private storage. The
planner preserves existing verified zero rows without asking for another
attestation. A verified interval with events conflicts with a zero request.

```bash
review=(--zero --reviewed --review-ref review-example)
python -m tools.update_krw_external_flows "${args[@]}" "${review[@]}"
```

Use your own reference in place of the synthetic example. Inspect the plan
and copy its exact ID into `PLAN_ID`. The ID binds the ledger path, range,
review reference, mode, input file bytes and proposed ledger. Changes anywhere
in those input files require a fresh plan. This includes a new snapshot outside
the selected dates. Verify the new plan against the evidence you already have.
If a selected instant changed, review the changed boundary before approving it.

```bash
python -m tools.update_krw_external_flows "${args[@]}" "${review[@]}" \
  --apply --plan-id "$PLAN_ID"
python -m tools.update_krw_external_flows "${args[@]}" "${review[@]}"
```

Expect zero proposed rows and one no-op for each already recorded interval.
Keep the output and private CSV diff for your review. A missing ledger can be
created at mode `0600`. A ledger with the exact header and no rows can receive
additions. Exit codes are 0 for a successful plan or apply, 1 for invalid
inputs or I/O, 2 for CLI syntax, and 3 for a blocked plan. A blocked plan
leaves the ledger intact.

## Import nonzero or incomplete evidence

For an event or incomplete review, use a private CSV with the exact header
below. Replace `--zero` with `--manifest "$MANIFEST"` in the plan and apply
commands. Keep the same `--reviewed` and `--review-ref` flags. A completed
review can document an incomplete result. Each new row receives the batch
reference. The fields below follow the production ledger contract.

```csv
record_id,interval_start,interval_end,effective_at,amount_krw,currency,classification,timing,verification_status
example-event,2026-01-09T16:00:00+09:00,2026-01-12T16:00:00+09:00,2026-01-12T16:00:00+09:00,50,KRW,deposit,end,verified
example-coverage,2026-01-09T16:00:00+09:00,2026-01-12T16:00:00+09:00,,0,KRW,complete,none,verified
```

Use distinct opaque IDs and preserve the actual signed KRW amount, known
timestamp, or date if the evidence has only a date. A date-only event uses
`unknown`. A known intraday event uses `intraday`. Both leave TWR N/A. Label
a flow `start` or `end` only when review establishes its exact instant and
its ordering relative to the valuation. A manifest that asserts completeness
must enumerate all verified events, including unchanged existing events with
their original IDs and effective-time fields. A partial import can leave
coverage missing or explicitly record `incomplete`. Existing attestations,
including pending or incomplete ones, require separate manual reconciliation
to correct. Preserve the prior evidence and document any correction with the
operator. A verified zero assertion cannot supersede events that net to zero.

## Locking, backup and rollback

Use files on a POSIX filesystem with working `flock`, same-directory atomic
rename, and file and directory `fsync`. Keep inputs, targets and sidecars in
trusted directories. Keep the ledger accessible only to the owner and any
authorized read-only group. Replacements preserve its owner, group and
restrictive mode. Existing row bytes remain intact, with a newline appended
when needed.

An apply acquires the snapshot file's shared lock first, then the calendar
sidecar, then the ledger sidecar. The collector appends under an exclusive
snapshot inode lock. The calendar updater uses its own stable sidecar. All
ledger writers, including manual corrections and restores, must acquire the
same `ledger.csv.lock` sidecar via `flock` and leave it in place across
renames. A writer that also changes a calendar must respect the same lock order.
The ledger replacement is atomic. Files copied or replaced by external tools
that ignore these locks are outside the transaction. Coordinate with the
operator to pause those tools and prevent a file-level snapshot replacement
during an apply. Apply and preview from the same private, stable set of inputs.

Before any separately authorized live-file maintenance, take a private backup
under the stable sidecar and verify the current bytes against the ledger used
in the plan. To restore a prior file, hold the sidecar, confirm the current
ledger is the exact revision you intend to roll back, stage the original bytes
and permissions in the same directory, sync the staged file, atomically
rename it over the target, then sync the directory. If the apply created the
first ledger, a rollback removes that new file under the sidecar and syncs the
directory. Keep the lock file for future writers. If directory sync fails
after replacement, inspect the current ledger before retrying or restoring.

## Optional private report-only preview

The report uses `data/live/broker_equity_snapshots.csv` relative to its working
directory. Stage the snapshot copy there inside the trial and build a separate
portfolio-only preview. This command leaves the benchmark list empty to keep
the preview offline. The trial includes raw observation artifacts. Keep the
entire directory private.

```bash
mkdir -p "$trial/data/live" "$trial/mpl"
cp -- "$trial/snapshots.csv" "$trial/data/live/broker_equity_snapshots.csv"
(
  cd "$trial" || exit
  PYTHONPATH="$repo" MPLCONFIGDIR="$trial/mpl" python -c '
from tools.performance_report import build_report, parse_args
args = parse_args()
args.benchmarks = []
raise SystemExit(1 if build_report(args) is False else 0)
' --data-source broker_krw --start-date "$START" --end-date "$END" \
    --krw-external-flows "$trial/ledger.csv" --krw-observation-calendar "$trial/calendar.csv" \
    --output "$trial/preview"
)
```
