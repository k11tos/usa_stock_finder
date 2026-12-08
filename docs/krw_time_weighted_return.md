# Cash-flow-aware KRW performance — explicit observation calendar

Verified returns between consecutive actual observations across weekends and
holidays require both a reviewed collection calendar and complete flow evidence. Stage 5's historical-FX comparisons and report status
contracts remain; see [validated KRW charts](validated_krw_charts.md).

## Operator-managed external flows (Step 1)

Strict verification is the default. The separate `operator_managed_v1` policy
permits an assumption about the completeness of an explicitly initialized
manual register. Under this policy, the operator treats unregistered external
capital movements as zero within the configured scope. The register and the
reviewed KST calendar remain separate inputs. Balance changes and broker API
responses do not supply completeness evidence.

| Evidence for the exact selected interval | Strict or before the effective observation | Covered by `operator_managed_v1` |
| --- | --- | --- |
| Verified complete attestation, all event evidence verified, boundary timing available | `verified_zero` with no events or `verified_nonzero` with events | Same verified result |
| Initialized valid register, no matching or overlapping evidence | Unavailable | `assumed_zero` |
| Valid boundary event rows, no completeness attestation | Unavailable | `registered_assumed_complete` |
| Any pending event or attestation, or an explicit incomplete attestation | Unavailable | Unavailable |
| Duplicate record IDs, conflicting or overlapping declarations, malformed, empty without headers, missing or unreadable ledger | Unavailable | Unavailable |
| Superseded evidence whose declared interval overlaps the selected interval | Unavailable | Unavailable |
| Intraday, date-only or unknown flow timing, rejected observations, missing scheduled observations, missing calendar coverage, or invalid equity | Unavailable | Unavailable |

The existing CSV format applies to both policies. A readable file containing
the exact ledger header and no records is an initialized register for the
opted-in calculation. Use `load_external_flow_ledger(path, allow_empty=True)`
for that calculation so the header-only register is accepted. A `verified`
**event** row means the operator checked the individual amount,
classification, source and timing against the selected observation pair.
Completeness is supported separately by a verified `complete` row. An operator
can register a checked event without such an attestation. Leave unconfirmed
evidence `pending`. `start` means after opening and `end` means before closing.
A timestamp that equals an endpoint still requires evidence of that order.
Timing ambiguity remains unavailable even when offsetting amounts cancel.
Validated amounts at the same boundary can be summed for `(E-F)/(B+S)-1`.
The presence of event rows determines provenance even when their net is zero.

### Report contract and compatibility

Pass `OperatorFlowPolicy(effective_from_run_id=..., effective_from_kst=...)`
to `calculate_twr` or via `KrwReportInputs.flow_policy` for an offline report.
The effective instant is normalized to KST and compared along with the run ID
against the selected observation. The first eligible interval opens at that
observation. If it is absent from the selection or superseded, assumptions
are disabled for the selection. Matching declarations take precedence and a
different overlapping declaration blocks the affected interval. Strictly
verified intervals can still be computed where their evidence continues to
match. A TWR index ends at the first unavailable interval, even if a later
interval is individually computable. Ambiguous snapshot ties block the
opted-in report.

- `performance_summary.json` includes `flow_policy` only for opted-in reports.
  It describes the version, effective run ID and KST instant, presence of the
  effective observation, register initialization, and exact first and last
  covered endpoints and count. Temporal coverage is separate from eligibility
  to compute a return. `interval_return_counts` counts individual returns by
  provenance, including `unavailable`, across the selected observations.
  `returns_computable` describes full-period TWR availability.
- `returns_validated` still requires a fully verified period. The legacy
  `external_cash_flow_completeness` field stays `unknown` if the period uses
  an assumption. `valid_interval_return_count` and `valid_daily_return_count`
  continue to count verified returns. Full-period TWR and drawdown in an
  opted-in report can use assumptions. Annualized volatility uses the same
  equal-elapsed-duration check on computable samples. CAGR remains N/A.
- `twr_curve.csv` adds `flow_policy_covered`, `return_computable` and
  `return_provenance` in opted-in reports. `return_valid` remains verified-only.
  `flow_status` describes flow evidence. `return_provenance` describes the
  calculation after applying calendar, snapshot, timing and equity checks.
  The opening observation is `baseline` and excluded from counts.
- `report_returns_available` exposes full-period calculation availability in both
  modes. `current_drawdown_pct` uses the full period. `continuous_prefix` gives
  the dates, TWR, drawdowns and assumption count for the chain from the opening
  observation to the last uninterrupted valid interval. It is null when the
  opening is missing or when there is no computable first interval.
- `tools/performance_report.py` labels assumption-based results
  `computed_under_assumptions`. Its Boolean return and `returns_validated` still
  require a verified full period. Scheduled comparisons may use computable
  TWR with aligned adjusted prices and historical FX. When available, their
  excess returns carry `benchmark_excess_evidence: operator_assumed`. The
  offline flow-register regeneration has no benchmark data.
- `computable_flow_ranges` records contiguous KST date ranges grouped by
  evidence in opted-in summaries. It lets scheduled diagnostics retire a
  fully covered missing-flow episode when assumptions replace missing
  evidence. A retired episode generates no verified recovery message.
- The Korean dashboard uses the same summary as the machine-readable bundle.
  It shows the selected KST timestamp, raw equity and the change since the
  previous selected observation, and keeps that change apart from TWR.
  Publication failures and pending regeneration show N/A and expose the report
  ID. The existing raw discontinuity warning stays in report details. It does
  not infer flow amounts, affect TWR eligibility, or generate a new alert.

### Rollout

By default, scheduled and direct reports use strict verification.
The [scheduled reporting guide](krw_post_collection_reporting.md) documents the
opt-in cutover and Telegram delivery rules. Before a separately approved rollout, identify the exact
selected closing observation at the end of the verified history from private
input, including its run ID and timezone-aware fetch instant. Compare the
strict verified prefix with the opt-in preview, confirm register and calendar
validity, and check a missing-evidence interval and recovery. The proposed
December 4 boundary requires this private verification. Keep the reviewed
history and existing ledger rows intact. Production activation depends on
the remaining management, reporting, and rollout stages of issue #201.

## Accounting boundary (defined before implementation)

Dependencies: merged Stage 1 #164 (`355f164`), Stage 2 #165 (`baf80b1`),
Stage 3 #166 (`14c83f2`). The accounting boundary originated in Stage 4.

The portfolio is **the assets represented by the validated KIS overseas total
asset response in KRW**, with Stage 1's US/all-market/KRW query scope.
`output3.tot_asst_amt` is authoritative. Do not reconstruct equity from cash,
holdings or unsettled components. KRW FX valuation changes belong to performance.

Capital entering this boundary is positive; capital leaving is negative.
Domestic-to-overseas transfers are contributions when they cross this boundary;
overseas-to-domestic transfers are withdrawals. Account labels or currency
conversion alone do not prove a boundary crossing: reconcile to broker evidence.
Ordinary stock purchases, sales and settlement within the boundary are internal.
Dividends, trading fees and investment taxes remain investment income/costs;
they are not automatically external contributions/withdrawals. A subsequent
owner withdrawal of dividend cash is a separate boundary-crossing event.

## Explicit ledger and verification

Read `data/live/krw_external_flows.csv` (override with `--krw-external-flows`).
This manually reconciled CSV is separate from legacy `cash_flows.csv`; no
automatic import, reclassification, currency conversion or inference occurs.
The legacy USD/Modified Dietz implementation and its original semantics remain.
Use the [offline review updater](krw_external_flow_maintenance.md) to plan and
append operator-attested evidence to an explicitly chosen ledger.

Exact CSV header:

```csv
record_id,interval_start,interval_end,effective_at,amount_krw,currency,classification,timing,source,description,verification_status
```

- Unique `record_id` identifies an event/attestation. Repeated same-day events
  have distinct IDs and are all included. Duplicate IDs fail closed.
- `interval_start`/`interval_end` are timezone-aware ISO timestamps matching
  the two selected broker fetch timestamps exactly (instants, any UTC offset).
  Each event is assigned once to one interval; never repeat a boundary event
  in both adjacent intervals. Changing the selected snapshot requires review.
- `effective_at` preserves the known timezone-aware timestamp, ISO date only,
  or blank when unknown. Date-only/unknown times cannot validate a flow return.
- `amount_krw` is finite signed KRW; `currency` must be `KRW`.
- Flow `classification`: `deposit`, `withdrawal`, `domestic_to_overseas`,
  `overseas_to_domestic`. Inbound amounts must be positive, outbound negative.
  Internal trades, dividends, fees and taxes are deliberately not classifications.
- `timing`: `start`, `end`, `intraday`, or `unknown` for flows.
- `source` and `description` are mandatory evidence references/context (no
  credentials). `verification_status` is `verified` or `pending`.
- Strict verification also requires one attestation row per interval with classification
  `complete` or `incomplete`, amount `0`, empty `effective_at`, timing `none`.
  `complete` + `verified` asserts the entire list of external flows in that
  interval has been reconciled, including that there are no omitted events.
  A verified complete row with no events means **verified zero flows**.
  One or more verified events means **verified nonzero flows**, even if net zero.
  Missing/pending/incomplete attestation or pending events means **unknown**.

For example, verifying a synthetic end-boundary deposit of KRW 50 requires both rows below
(the matching broker opening/closing timestamps are at 16:00 KST). To verify
zero flows, retain only the complete attestation **after** reconciling evidence:

```csv
record_id,interval_start,interval_end,effective_at,amount_krw,currency,classification,timing,source,description,verification_status
review-2,2026-01-01T16:00:00+09:00,2026-01-02T16:00:00+09:00,,0,KRW,complete,none,synthetic statement,Full interval reconciled,verified
deposit-2,2026-01-01T16:00:00+09:00,2026-01-02T16:00:00+09:00,2026-01-02T16:00:00+09:00,50,KRW,deposit,end,synthetic statement,Deposit immediately before closing valuation,verified
```

Strict verification requires ledger records. An absent or unreadable ledger
leaves flow history unknown under either policy. Invalid rows, duplicate IDs,
conflicting attestations or overlapping declared intervals
invalidate the ledger as a whole, with sanitized diagnostics. Readers lock the
file; manual maintenance should use an atomic file replacement or exclusive lock.

## Timing convention and mathematics

Use boundary-valued subperiod TWR. A `start` flow occurs immediately **after**
the opening snapshot and has exactly its timestamp. An `end` flow occurs
immediately **before** the closing snapshot and has exactly its timestamp.
The timing label attests this ordering; timestamp equality alone is insufficient.
Opening equity excludes start flows; closing equity includes end flows.

For opening equity B, closing equity E, signed start flows S and end flows F:

`r = (E - F) / (B + S) - 1`.

Require positive finite broker equity, positive invested capital B+S and positive
pre-end-flow equity E-F. Aggregate every event at each boundary, without netting
away intraday/unknown events. Exact interval TWR is available only under this
verified ordering. No materiality shortcut: **any intraday or untimed flow**
produces N/A, even when its amount offsets another event. The ledger does not provide
pre/post-flow intraday valuations and does not substitute Modified Dietz or an
assumed end-of-day time for such events.

Returns use consecutive actual validated broker observations, preserving their
fetch timestamps and dates. Friday-to-Monday, holidays and longer gaps require
explicit verified calendar coverage under either policy. Strict verification
also requires complete flow evidence matching **both exact timestamps for the
entire interval**. Separate shorter ledger intervals cannot substitute for that
evidence. The calculation uses actual snapshots without daily interpolation.

### Explicit observation calendar

`--krw-observation-calendar` defaults to `data/live/krw_observation_calendar.csv`.
This is a **collector schedule in KST**, not a US exchange session calendar.
The read-only CSV has the exact header:

```csv
date,collection,verification_status,source,description
2026-01-09,scheduled,verified,synthetic cron schedule,Friday collection
2026-01-10,closed,verified,synthetic cron schedule,Saturday no collection
2026-01-11,closed,verified,synthetic cron schedule,Sunday no collection
2026-01-12,scheduled,verified,synthetic cron schedule,Monday collection
```

Every date from opening through closing observation, including weekends, must
have exactly one `scheduled` or `closed` row with `verified` status and nonempty
source/description. Maintain this schedule from independently reviewed Cron,
timezone and holiday exception evidence, **never from observed snapshot absence**.
No built-in weekend or holiday inference and no network calendar lookup occurs.
A US closure or Korean holiday justifies `closed` only when the collector's
reviewed operating policy actually skips that KST date. If Cron still runs,
the date remains `scheduled`, regardless of market closure. Unknown future
holiday decisions must not be pre-approved as closed.

Use the [offline calendar updater and operator runbook](krw_observation_calendar_maintenance.md)
to plan and apply a bounded range from a reviewed KST policy.

Missing/unreadable/empty/malformed calendars, duplicate dates or pending rows
fail closed. Missing date coverage, a skipped scheduled date, or a snapshot on
a declared closed date invalidates the affected interval. A scheduled missing
snapshot invalidates full-period TWR/MDD even when the entire flow interval is
verified zero. Reconcile the calendar or recover the real snapshot; never
fabricate valuations or relabel a failed execution as closed. Invalid calendar
rows conservatively reject the whole calendar even outside the selected period.
This policy models one selected daily observation, not intraday retry counts or
exact execution times. Existing broker selection retains identical duplicates
once and selects the latest valid daily run; the flow ledger must match that
selected timestamp. Conflicting duplicate run IDs remain rejected.

Weekday gaps and gaps exceeding four calendar days still produce diagnostics;
calendar validation, rather than these warnings, determines eligibility.
Requested endpoints must have actual valuations, including explicitly requested
weekend dates. No collection schedule or production Cron is changed.

`interval_return` is the full boundary-adjusted return. `interval_days` is actual
elapsed time in 24-hour days; `calendar_days` is the difference in KST dates.
The retained `daily_return` compatibility column is populated only for valid
intervals with `calendar_days == 1`. A multi-day return is never labeled daily.

`I[0] = 100`; `I[t] = I[t-1] * (1+r[t])`.
`cumulative TWR = (I[last]/100 - 1)*100%`.
`drawdown[t] = (I[t]/max(I[0:t]) - 1)*100%`.
In strict mode, annualized volatility uses sample standard deviation of verified
**interval** returns, `std(r, ddof=1)*sqrt(365.25 / d)*100%`, only if all observed intervals
have exactly the same positive elapsed duration `d` (in 24-hour days) and at
least two returns are valid. This is the conventional equal-period arithmetic
return estimator, assuming independent, stationary increments. `d=1` preserves
the previous daily result; equal two-day intervals use `sqrt(365.25/2)`.
Mixed durations, including ordinary weekday/weekend mixtures or differing fetch
times, produce **N/A with an explicit reason**. No root-of-return daily estimates,
daily-only subset, duration rounding or 252-session assumption is introduced.
Invalid intervals' durations are included in this eligibility check so excluding
their returns cannot conceal mixed sampling. Unknown/nonpositive durations and
insufficient/nonfinite samples also produce N/A. Chart and summary share this
rule; the entire volatility chart is N/A when duration eligibility fails.
Otherwise expanding volatility is shown only on valid intervals, with its sample
count and incomplete-period scope. Valid-sample volatility can remain available
when TWR is incomplete; it is not a full-period metric in that case.

A return invalidated by calendar coverage, timestamps, equity or flow evidence permanently breaks
the index for the selected period. Later independently valid interval returns may
be displayed and used in eligible valid-sample volatility, but are never joined
across an invalid interval. Full-period
TWR and maximum drawdown are N/A unless every interval and requested endpoint
is covered. Rejected broker records conservatively prevent all return validation,
including when they fall outside the requested period, so a rejected boundary
row cannot silently shorten the apparent history. Reconcile the input before
reporting; original rejected observations remain in the diagnostic artifact.
Empty/single-observation periods are N/A with a reason. MDD is measured only at
actual observations; unobserved intrainterval drawdowns cannot be recovered.
CAGR, production rollout and daily workflow reordering remain out of scope.

Synthetic reconciliation examples (Friday opening to Monday closing):

| Opening B | Closing E | Start S | End F | Interval return |
| ---: | ---: | ---: | ---: | ---: |
| 100 | 105 | 0 | 0 | 5% |
| 100 | 150 | 0 | 50 | 0% |
| 100 | 60 | 0 | -40 | 0% |
| 100 | 165 | 50 | 0 | 10% |

In strict mode, every example requires explicit complete verification. Chaining
+10%, -10%, +10% gives indices 100, 110, 99, 108.9, cumulative
TWR +8.9% and observed MDD -10%, even when one interval spans a weekend.

## Operation and outputs

The existing CLI generates a strict-mode preview.

```bash
python tools/performance_report.py --data-source broker_krw \
  --krw-external-flows data/live/krw_external_flows.csv \
  --krw-observation-calendar /reviewed/krw_observation_calendar.csv \
  --output /separate/krw_preview
```

The optional runner uses the default ledger path. Existing source/collection
defaults remain unchanged. Raw observation artifacts remain; `twr_curve.csv`
adds per-interval verification, signed boundary sums, return/rejection reason,
index and drawdown. Summary JSON and HTML/Markdown distinguish flow completeness
from return validity. Return charts show the validated unbroken index prefix;
benchmarks retain Stage 5's actual-timestamp alignment and missing-data policy.
`valid_interval_return_count` counts valid intervals; `expected_interval_return_count`
is `max(selected actual snapshot count - 1, 0)`, never elapsed calendar days.
The retained `valid_daily_return_count` / `expected_daily_return_count` count only
valid / actual adjacent intervals spanning one KST calendar day. They are not
estimates of scheduled executions or ledger completeness. `num_days` remains the
legacy-compatible selected snapshot count; reports label it as snapshots.
`observation_gap_warnings` is separate from `twr_unavailable_reasons`.
Volatility exposes `volatility_interval_days`, `volatility_convention`,
`volatility_unavailable_reason`, sample count and scope. Legacy reports remove
stale TWR artifacts; legacy USD calculations are unchanged.
Candidate selection, buy/sell decisions, sizing and notification ordering are
unchanged. Tests use synthetic data only; no broker queries or notifications.

### Dashboard periods and printing

`ALL` opens by default and uses the full report's selected observations and requested CLI endpoints, if supplied.
`1W` starts seven calendar days before the latest selected KST observation. `1M` and `3M` subtract one or
three calendar months, using the last day of the target month when needed. `YTD` starts on January 1 KST.
These windows include both requested dates and end on the latest selected observation. Report generation and
snapshot selection determine the available dates. The dashboard shows the requested dates, actual observation
dates and exact opening and closing timestamps. The top card always shows the latest selected broker valuation
and its change versus the previous actual broker observation, even if that previous observation falls outside
the active window.

The opening valuation is the first actual observation on or after the requested start. Leading dates verified
as closed in the collector calendar move the opening to the first collection. Other uncovered leading dates
are labeled as short history. Returns for that window cover the displayed actual dates and require at least
two observations. Within the actual interval, a missing scheduled observation or unavailable flow interval
breaks the chain. Full-window returns and comparisons are then unavailable, and only the uninterrupted prefix
from that window's opening can be displayed. An independently selected later window can open after an earlier
gap. Its index starts at 100 and its first trading interval uses the two actual selected observation boundaries.
The existing assumption policy uses its original selected cutover identity even when a shorter window starts
later. MDD and closing drawdown use the rebased index and its running peak. CAGR and mixed-duration volatility
retain their existing availability rules.

Each window uses aligned adjusted ETF closes and historical USD/KRW values at its own endpoints and checks the
existing quote-age limit throughout the window. Excess is portfolio TWR minus benchmark return in percentage
points. Report generation fetches and aligns each needed historical series once. Offline regeneration keeps
benchmark and excess returns unavailable. The full-report CSVs, summary JSON, Markdown, and chart filenames
remain available from the existing private report. The static HTML precomputes the shorter windows and embeds
the charts for distinct observation ranges. Windows with identical results share chart markup. This adds some
generation time and HTML bytes while keeping shorter-period views within the same published report revision.
Selection uses native radio controls and CSS, with no browser script or extra request. Printing uses A4 and the
active window, with a compact chart layout. The chart section includes only plots with data.

## Safe operational verification

Keep `legacy_usd` as the default and keep existing operational outputs. Do not
switch the runner automatically. Use a separate Preview output directory; avoid
`--publish-latest` against an operational directory. Calendar/ledger maintenance
is an independent manual review; this implementation never writes either input.
A user's statement that no flows occurred does not generate complete/verified
rows. Reconcile every exact selected timestamp interval before approving rows.
The 2026-10-20–11-10 absence of flows therefore remains unknown in reports until
separate verified evidence is supplied; no live data was read or modified here.

For offline verification, create **synthetic** snapshots, calendar and ledger
under a temporary working directory with `data/live/` (the broker input path is
fixed relative to cwd). Mock `tools.krw_benchmarks.fetch_series` for SPY, IWM and
KRW=X; never call the broker or external price service. Run the report with
`data_source=broker_krw` into a separate directory and check:

1. Normal weekday/weekend and reviewed US/Korean closure intervals validate,
   with exact fetch timestamps in `twr_curve.csv` and matching ledger boundaries.
2. A scheduled missing observation invalidates full-period TWR/MDD. Later valid
   rows never restart the index or bridge the failure.
3. Missing/pending flow evidence invalidates TWR even when the calendar is valid;
   intrainterval flows remain N/A without pre/post-flow valuations.
4. Check `returns_validated`, `twr_unavailable_reasons`, interval counts and
   `observation_calendar_policy` in `performance_summary.json`. Flow completeness
   is independent from schedule validity. Mixed-duration volatility remains N/A.
5. Compare SPY/IWM only when both adjusted USD prices and historical USD/KRW
   cover every observation within the unchanged four-calendar-day freshness
   bound, with no lookahead. `benchmark_unavailable_reasons` identifies the
   observation date and missing/stale/invalid/provider cause; `benchmark_curve.csv`
   retains source dates and per-series reasons. No partial-period rebasing.
6. Compare snapshot/flow input bytes before and after. Preserve originals and
   legacy outputs. Review Preview before considering any separate rollout.

Synthetic regressions: `pytest tests/test_krw_twr.py
 tests/test_krw_observation_calendar.py tests/test_krw_performance_charts.py
 tests/test_performance_report.py tests/test_broker_equity_report.py
 tests/test_broker_equity_snapshots.py tests/test_live_performance_logger.py`.
No intrainterval MDD can be inferred; calendar evidence can be wrong or expire,
and differing fetch times/weekends usually preclude annualized volatility.
