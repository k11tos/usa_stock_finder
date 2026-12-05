# Maintain the reviewed KRW observation calendar

The offline CLI extends the [collector calendar](krw_time_weighted_return.md#explicit-observation-calendar)
over an inclusive range of KST dates. Review the effective collector schedule,
its timezone, dates of applicability, and dated overrides before marking a
policy reviewed. Record its revision and opaque references to the review
evidence. Keep the underlying schedule evidence with the operator. Use a new
revision for schedule changes or extensions and specify a new effective range.

Issue #192 records the example `0 20 * * 1-5 docker start stock` in KST.
Confirm the actual recurring schedule and its applicable dates before each new
policy review. The CLI accepts only KST calendar dates. Collection times belong
in the review evidence, and actual snapshot timestamps remain the valuation
boundaries. An exchange holiday stays scheduled whenever the collector is
scheduled. Review both extra runs and planned closures as dated exceptions.
Treat a scheduled run that failed or did not produce a snapshot as missing.

## Policy format

This synthetic policy illustrates schema version 1. Replace the dates and
opaque references with the operator-reviewed values before using it.

```json
{
  "schema_version": 1,
  "revision": "example-v1",
  "timezone": "Asia/Seoul",
  "effective_start": "2026-01-16",
  "effective_end": "2026-01-21",
  "weekdays": ["mon", "tue", "wed", "thu", "fri"],
  "reviewed": true,
  "review_ref": "review-example",
  "exceptions": [
    {
      "date": "2026-01-20",
      "collection": "closed",
      "reviewed": true,
      "review_ref": "pause-example"
    }
  ]
}
```

Use exact `YYYY-MM-DD` dates. `weekdays` uses `mon` through `sun` and can be
empty for a reviewed period with no recurring runs. Each exception replaces the
weekday result for its date. The review flags are operator assertions. The CLI
validates their presence and the exact schema. References must start with an
ASCII letter and contain at most 64 ASCII letters, digits, periods, hyphens or
underscores. Use references approved for inclusion in the CSV and plan output.
Keep account identifiers, credentials and underlying evidence private.

## Review a copy

Run from the checkout on a POSIX filesystem. Set `CALENDAR` to the actual host
CSV path after checking the report's mounted path. Set `POLICY`, `START` and
`END` to the reviewed policy path and inclusive KST dates. Work first in a
private temporary directory.

```sh
umask 077
trial=$(mktemp -d)
cp -p -- "$CALENDAR" "$trial/original.csv"
cp -p -- "$trial/original.csv" "$trial/calendar.csv"
python -m tools.update_krw_observation_calendar \
  --policy "$POLICY" --calendar "$trial/calendar.csv" --start "$START" --end "$END"
```

Review every proposed addition and its `scheduled` or `closed` state against
the schedule evidence. A matching historical state counts as a no-op and
keeps its original provenance. Rows outside the requested range are
preserved after validation. A contradictory state stops the batch. Reconcile
the existing row and the policy with the reviewer before trying again.

Apply on the copy after the plan passes review and inspect the resulting diff.

```sh
python -m tools.update_krw_observation_calendar \
  --policy "$POLICY" --calendar "$trial/calendar.csv" --start "$START" --end "$END" --apply
diff -u -- "$trial/original.csv" "$trial/calendar.csv"
```

The calendar's existing bytes stay in place and new rows are appended in
ascending date order. A missing target can be initialized in an existing
directory. An existing empty or invalid calendar must be reconciled first.
The CLI exits with 0 on success, 1 on invalid input or a file operation
failure, 2 on command-line usage errors, and 3 on state conflicts.

## Apply and roll back with operator approval

Coordinate a maintenance window with anyone editing or applying policies to
the live calendar. Keep the policy file and the calendar directory under
operator control. Preserve the sidecar `$CALENDAR.lock` across updates. All
writers must coordinate on that lock, including manual replacements. Verify
that the calendar is a regular file on a filesystem supporting POSIX locks,
atomic rename, and file and directory fsync.

With other writers paused, take a private backup preserving ownership and
mode, then run the plan and review it against the approved copy before applying.
Run the plan again after apply to confirm zero additions and zero conflicts.

```sh
umask 077
backup_dir=$(mktemp -d)
cp -p -- "$CALENDAR" "$backup_dir/calendar.csv"
python -m tools.update_krw_observation_calendar \
  --policy "$POLICY" --calendar "$CALENDAR" --start "$START" --end "$END"
# After reviewing the live plan and verifying the backup:
python -m tools.update_krw_observation_calendar \
  --policy "$POLICY" --calendar "$CALENDAR" --start "$START" --end "$END" --apply
```

If the CLI reports a directory-sync failure after replacement, inspect the
target before retrying. To roll back an existing calendar, first confirm the
backup and check for any intervening updates that would be lost. With writers
paused, use the same sidecar and restore through a file in the target directory.
The following rollback commands use GNU coreutils and `flock`.

```sh
flock -x "$CALENDAR.lock" sh -eu -c '
  backup=$1
  calendar=$2
  parent=$(dirname -- "$calendar")
  staged=$(mktemp "$parent/.calendar-rollback.XXXXXX")
  trap '\''rm -f -- "$staged"'\'' EXIT
  cp --preserve=mode,ownership -- "$backup" "$staged"
  sync -- "$staged"
  mv -fT -- "$staged" "$calendar"
  sync -- "$parent"
' sh "$backup_dir/calendar.csv" "$CALENDAR"
```

If the initial apply created a previously absent calendar, coordinate with
other writers, confirm that no later state needs preserving, and remove the
new calendar under the sidecar lock. Keep the sidecar and sync the parent
directory. Record which backup or absent state was restored.
