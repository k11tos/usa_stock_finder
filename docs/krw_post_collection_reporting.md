# KRW reporting after snapshot collection

Stage D of [issue #192](https://github.com/k11tos/usa_stock_finder/issues/192)
adds an opt-in daily path and an independent report-only command. Keep
`PERFORMANCE_REPORT_KRW_POST_COLLECTION=false` until the operator approves
the Stage F rollout and the notification behavior below. The flag applies
only when `PERFORMANCE_REPORT_DATA_SOURCE=broker_krw`.

With the flag enabled, the daily trade alert or no-trade digest is sent
before optional reporting. The existing collector runs once at the daily
completion point. The report then requires the collected run's exact KST
run ID, observation date and selected broker fetch timestamp. A prior run,
a same-day superseded observation or a snapshot timestamp before that run
started cannot stand in for it. The usual three-calendar-day staleness
limit also applies.

Enable generation with `PERFORMANCE_REPORT_ENABLED=true` and collection
with `PERFORMANCE_KRW_SNAPSHOT_ENABLED=true`. The opt-in no-trade digest
always arrives without embedded performance metrics. An optional
metrics-only follow-up requires `PERFORMANCE_REPORT_TELEGRAM_ENABLED=true`,
`PERFORMANCE_REPORT_PUBLISH_LATEST=true`, a configured
`PERFORMANCE_REPORT_URL`, and a validated latest bundle for the newly
collected observation. A report retry can validate an already persisted
observation and will leave Telegram alone. The normal daily notification
still runs once per daily execution.

## Report-only preview in the Python 3.12 image

Use a pinned image containing Stage D. Set `INPUT_COPY` to an absolute
private directory containing copies of `broker_equity_snapshots.csv`,
`krw_observation_calendar.csv`, and `krw_external_flows.csv` from the reviewed
inputs. Set the run ID and KST date to the exact expected persisted run,
for example `20261204_200000` and `2026-12-04` for a synthetic preview run.
Use a fresh private output directory and keep the preview on a POSIX
filesystem supporting advisory locks and atomic directory exchange.

```bash
PREVIEW="$(mktemp -d "${TMPDIR:-/tmp}/krw-report-preview.XXXXXX")"
docker run --rm --network none --read-only --tmpfs /tmp \
  --entrypoint python -e MPLCONFIGDIR=/tmp/matplotlib \
  --mount "type=bind,src=$INPUT_COPY,dst=/py_app/data/live" \
  --mount "type=bind,src=$PREVIEW,dst=/preview" \
  "$IMAGE_REF" -B -m krw_report_runner \
  --run-id "$EXPECTED_RUN_ID" --observation-date "$EXPECTED_KST_DATE" \
  --output /preview --benchmarks --publish-latest --history
```

The empty `--benchmarks` list makes this an offline portfolio preview.
To test benchmark comparisons, use `--benchmarks SPY IWM` and allow Yahoo
Finance egress. No broker credentials, environment file or Telegram
credentials are required. The copy directory must allow creation and
locking of calendar and ledger sidecars. The command reads the evidence
CSVs and leaves their contents intact. If reviewed coverage is missing,
follow the [calendar runbook](krw_observation_calendar_maintenance.md)
or [external-flow runbook](krw_external_flow_maintenance.md) before retrying
the same expected run and date. The preview contains private portfolio data.

## Status and publication

The CLI prints a JSON result. The scheduled path records the same fields
in its log. The report ID links the result to the dated HTML and
`scheduled_report` in `performance_summary.json`. The latter includes the
exact persisted timestamp when an observation qualifies.

| Field | Meaning |
| --- | --- |
| `generation` | `generated`, `failed`, or `skipped`. A failed build can still publish a dated diagnostic. |
| `freshness` | `current_new` or `current_persisted` identifies the verified observation. Other values include `missing`, `rejected`, `ambiguous`, `superseded`, `stale`, `collector_disabled`, `inputs_changed`, and `unchecked`. |
| `validation` | `validated`, `diagnostic`, or `unavailable`. Missing calendar or flow evidence yields N/A for full-period TWR. Unavailable benchmarks retain N/A alongside a validated portfolio TWR when applicable. |
| `publication` | `published` means all requested destinations completed. `failed` means at least one step failed. `superseded` preserves a newer scheduled publication. `skipped` covers disabled or invalid invocations. `latest_published` confirms completion at the existing latest URL. |

The CLI exits 0 for validated and published, 1 for diagnostics or failure,
and 2 for invalid arguments or mismatched run metadata. When publication
fails, check the reported ID against the bundle before using it. History
archives each published generation and retains its run/date identity.

Scheduled and report-only writers to the same output directory share the
`scheduled-report.lock` sidecar. Both capture the snapshot inode, calendar
sidecar and ledger sidecar in that order. They build from that private
input capture, then recheck the same evidence under those locks before
publishing. If the contents changed, the attempt publishes an N/A
diagnostic. Writers that bypass these locks require separate coordination.
If the snapshot file has never been created, there is no snapshot inode
to lock. A first collection racing that case can require a retry of the
missing-observation diagnostic.

The report builds in a staging directory on the output filesystem. The
existing `latest/` URL switches to a complete staged directory using Linux
`renameat2(RENAME_EXCHANGE)` for replacements. The root compatibility
index shows a publication-in-progress page during its per-file update,
and the history and latest directories are each published independently.
Use the report ID to correlate artifacts read across a later replacement.
Run legacy direct report writers in a separate output directory while
using the scheduled publisher. The directory switches do not provide a
transaction spanning root, latest and history or power-loss durability.

At Stage F, preview a copied run, verify the expected identity and N/A
behavior, and obtain operator approval for the daily digest and optional
follow-up before enabling the flag.
