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
`PERFORMANCE_REPORT_URL`, and a matching latest bundle with full-period TWR
for the newly collected observation. The follow-up labels numeric results
that use the operator assumption. A report retry can report an already persisted
observation without repeating the metrics message. The normal daily notification
still runs once per daily execution.

## Operator-managed flow policy

Scheduled reporting defaults to `PERFORMANCE_REPORT_KRW_FLOW_POLICY=strict`.
For a synthetic preview or separately approved cutover, set that variable to
`operator_managed_v1` and set `KRW_FLOW_CUTOVER_RUN` and `KRW_FLOW_CUTOVER_KST`
to the same selected run ID and exact KST fetch timestamp configured for
[private flow management](krw_flow_management_web.md). Keep this policy off in
production until the separately approved rollout. An invalid configuration
produces a generation diagnostic. An absent or superseded anchor cannot
extend assumption coverage. Scheduled operator-policy bundles include ledger and evidence revisions in their identity. The management service compares these against current evidence across its separate mount namespace. The dashboard links to the management UI when
`KRW_FLOW_ORIGIN` contains its private HTTPS origin.

A fresh scheduled report can use operator-managed TWR for excess returns when
every observation aligns with eligible historical FX and dividend-adjusted
prices. The dashboard labels the excess returns with the portfolio assumption.
Offline flow revisions preserve N/A comparisons until a scheduled build with
valid comparison inputs is published.

## Report-only preview in the reviewed application image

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
| `validation` | `validated`, `computed_under_assumptions`, `diagnostic`, or `unavailable`. Missing calendar or flow evidence yields N/A for full-period TWR. Unavailable benchmarks retain N/A alongside a validated portfolio TWR when applicable. |
| `publication` | `published` means all requested destinations completed. `failed` means at least one step failed. `superseded` preserves a newer scheduled publication. `skipped` covers disabled or invalid invocations. `latest_published` confirms completion at the existing latest URL. |

The CLI exits 0 for a computable published report, 1 for diagnostics or failure,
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

## Stage E operational diagnostics

`PERFORMANCE_REPORT_KRW_DIAGNOSTICS_ENABLED` defaults to `false`. It applies
only to the scheduled post-collection KRW route and requires the Stage D
post-collection, report generation and snapshot collection flags. It works
independently of `PERFORMANCE_REPORT_TELEGRAM_ENABLED`, which controls the
optional metrics message. Keep the new flag off until Stage F.
The report-only command has no Telegram or diagnostic state path, even if
the feature flags are set.

An operational message uses the scheduled KST date, stable reason codes,
confirmed report status, and affected interval dates and counts where
available. It omits broker responses, account identifiers, holdings,
amounts, evidence references and exception payloads. When the latest
bundle matches the run, it can include the configured report URL if it is
a plain HTTP(S) link without user info, query, fragment, or encoded path.
Configure a link whose hostname and path can be shared with the
notification recipients. If publication fails or cannot be verified, the
message says an older latest may still be present. Root-only successful
publication is explicitly identified and does not link to latest.

| Code | Operator action |
| --- | --- |
| `flow_missing`, `flow_pending` | Use the [external-flow batch CLI](krw_external_flow_maintenance.md) on private copies. Review only the new missing or pending boundaries. If the ledger is unreadable or invalid, restore or reconcile the retained evidence first. Empty results cannot establish zero flow. |
| `flow_timing` | Review the exact boundary valuations and event timing privately. Leave TWR at N/A when timing remains ambiguous or intraday. |
| `calendar_gap`, `calendar_conflict` | Reconcile the reviewed KST policy, dates and exceptions using the [calendar CLI](krw_observation_calendar_maintenance.md). |
| `scheduled_observation_missing` | Check the scheduler and collector for the date in the report. A failed run does not make a scheduled date closed. |
| `snapshot_missing`, `snapshot_rejected`, `snapshot_ambiguous`, `snapshot_stale` | Compare the expected run and the persisted selected KST timestamp. Inspect rejected or tied records privately. |
| `collector_failed` | Check the collector's sanitized failure status, read-only broker availability and snapshot mount. A container exit alone does not establish successful collection. |
| `inputs_changed` | Wait for input maintenance to finish, then retry report-only using the same expected persisted run and date. |
| `generation_failed` | Check the report log, input access and writable Matplotlib cache. |
| `publication_failed`, `publication_mismatch` | Check output paths and permissions. Compare the scheduled report identity in the root and each requested latest or history destination before using the bundles. Each Stage D destination is published separately, so root, latest and history can differ after a failure. |
| `twr_unavailable` | Review the observation count and the report's interval and portfolio validation evidence. |
| `benchmark_unavailable` | Check benchmark and FX coverage. The portfolio TWR may still be validated. Mixed-duration volatility N/A is expected and does not produce an alert. |

### State, concurrency, and delivery

State lives at `/py_app/data/live/krw_report_diagnostics.json` in the existing
writable private `/py_app/data` mount. The actual deployment must resolve
that subdirectory to the same durable mount as the broker snapshots across
container recreation. The container user owns the state and its stable
`.json.lock` sidecar, both created with mode `0600`. Keep them outside all
served report paths. The JSON schema is versioned and the file is limited
to 128 KiB. Each update stages in the same directory, syncs the file,
atomically replaces the target, and syncs the parent. The sidecar inode
stays in place across these replacements.

The first observation of each reason is eligible for delivery. Contiguous
intervals with the same evidence issue extend the stored span without
another alert. A disjoint span or different reason can produce a new
alert. Disabled and superseded runs leave state alone. With the operator policy,
a usable assumed-zero interval produces no missing-flow alert. When a current
published report covers a stored missing-flow episode with computable intervals
and uses an assumption within that span, it silently retires the episode.
A verified-only recovery still requires a current, fully verified portfolio
result. A current report computed under assumptions can confirm operational
recovery, such as a successful report or restored benchmark inputs. Publication
recovery requires matching the original destinations, and benchmark recovery
requires available configured comparisons.
No periodic reminders are sent.

The diagnostic sidecar serializes observations and delivery attempts.
Report identity is checked under the scheduled-report lock, which is
released before Telegram I/O. Evidence locks are also released before
delivery. Contention defers processing to the next eligible scheduled
run. The private Bot API request allows up to eight seconds for one
attempt. An accepted response with a message ID is required to record
successful delivery. Missing credentials or a failed send leave pending
transitions retryable when still applicable. A timeout with unknown
delivery, or a crash after sending and before committing state, can
repeat a message. External delivery is at least once when retries
eventually succeed. Publication can advance after identity verification
while Telegram is in flight, so the notification identifies the
observed KST date.

Corrupt, oversized, linked, or overly permissive state stops diagnostic
delivery and records a sanitized warning. During an approved maintenance
window with scheduled writers stopped, retain a private backup of the
suspect JSON and restore a known valid state file with the container
user as owner and mode `0600`. Keep the sidecar inode in place. If there
is no valid backup, explicitly archive the unusable state before
starting with an absent file. The next eligible run may repeat notices
after this reset. A post-replacement sync failure calls for checking
the on-disk state before retrying.

### Stage F checks

Use the [Stage F KRW rollout runbook](krw_rollout_readiness.md) to verify the
pinned image, effective settings, mount sources, ownership and rollback
before changing any flags. Include `MPLCONFIGDIR` in the verification and
ensure the service user has a writable cache location such as
`/tmp/matplotlib`. Confirm that the private state and sidecar persist
across recreation and are absent from report output. Back up private
diagnostic state along with the existing data mount.

Verify the report-only path with private copied evidence and no Telegram
egress. Test first issue, repeated backlog, recovery and failed delivery
with synthetic inputs and a mocked transport. After explicit operator
approval, observe the next scheduled production run and compare its
collector and report status with the published identity. Existing early
exits, including failures before the daily message or collection, can
bypass diagnostics. Monitor those in the scheduler and existing
operational logs. Diagnostics do not provide a heartbeat for missed
launches or early exits.

For the operator-managed policy rollout, follow the [Step 6 runbook](krw_operator_rollout.md).
