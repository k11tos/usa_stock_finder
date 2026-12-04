# KIS external-flow evidence for KRW TWR

**Stage A decision for #192 (2026-12-04). No-go for automated complete
attestations.** The KIS stock APIs reviewed provide trade history, realized
profit and balance observations. None establishes a complete, time-ordered
record of capital entering and leaving the portfolio valued by
`CTRP6504R`. Continue the reviewed manual evidence workflow. Full-period
TWR and MDD stay N/A when an interval lacks eligible evidence.

## Portfolio and observation boundary

The [KRW TWR contract](../krw_time_weighted_return.md) defines the portfolio by
KIS `output3.tot_asst_amt` in KRW for the configured account and product. In
[the broker client](../../stock_operations.py), the request uses
`WCRC_FRCR_DVSN_CD=01`, `NATN_CD=840`, `TR_MKET_CD=00`, and
`INQR_DVSN_CD=00` (US, all markets in that scope, all inquiry types). The
official sample lists OTC market codes and mini-stock as part of the available
filters. An exchange-specific trade query has no demonstrated equivalence
to this aggregate. The treatment of shared KRW cash, linked pockets and
automatic FX in the aggregate must be confirmed with KIS before mapping
account movements to this boundary.

The [collector](../../broker_equity_snapshot_runner.py) reads fresh equity and
persists one snapshot per run ID. The client stamps `fetched_at_kst` with
`Asia/Seoul` after parsing the successful response. This is a local receipt-side
observation, with no demonstrated broker valuation timestamp or sequencing
guarantee. The [snapshot reader](../../tools/broker_equity.py) selects the latest
valid fetch per KST date. A retry that changes the selected timestamp changes the
interval to be reconciled. The [TWR reader](../../tools/krw_twr.py) requires exact
timezone-aware instants at both ends and a separate verified `complete` row.

Capital that crosses the boundary is positive inbound and negative outbound.
Classify transfers using their actual inclusion in the aggregate, including
same-account movements where applicable. Preserve trade execution, settlement,
dividends, fees, taxes and valuation FX as internal performance components.
Currency conversion alone does not establish a crossing. In-kind movements
require evidence of scope and a defensible KRW valuation if they can cross this
boundary. An unsupported classification or valuation leaves coverage incomplete.

## Sources and capability matrix

The [KIS Developers API catalog](https://apiportal.koreainvestment.com/apiservice-apiservice)
lists the overseas equity entries under 주문/계좌. The public catalog rendered
their names, while its interactive endpoint detail panel rendered without
populated fields in the available text view. Endpoint and field evidence below
comes from the official KIS samples at
[`f098dc7`](https://github.com/koreainvestment/open-trading-api/commit/f098dc73cd418042d74f3c09c8dc6b80ee50f6a0).
KIS's sample code shows request and response behavior but supplies no
contractual guarantee of history coverage. KIS brokerage help documents operator
screens separately. This review used public documentation and source only.

| Source | Verified use | Cash deposit / withdrawal | Domestic → overseas / overseas → domestic | Exact interval proof |
| --- | --- | --- | --- | --- |
| `CTRP6504R` present balance | KRW aggregate observation | Neither direction identifiable as an event | Neither direction identifiable as an event | Receipt-side fetch timestamp only |
| `CTOS4001R` daily overseas transactions | Overseas stock trades and settlement amounts | Neither direction established | Neither direction established | Trade and settlement dates, no effective transfer timestamp or timezone in reviewed fields |
| `TTTS3035R` overseas order executions | Orders and fills with venue and order-time fields | Outside documented order scope | Outside documented order scope | Order time cannot establish effective posting |
| `CTRP6010R` settlement-basis balance | Dated holdings, cash and aggregate valuation | Neither direction identifiable as an event | Neither direction identifiable as an event | Basis date, no boundary-crossing time |
| `TTTS3039R` period profit | Realized trading P&L | Neither direction established | Neither direction established | Trading and basis dates |
| KIS account history, HTS and statements | Manual evidence candidate across cash, securities and FX | Cash and FX activity described in the UI help. Both directions require review for the selected account. | Reconcile each direction and both legs with source records. Exact aggregate inclusion is still subject to review. | Possible only with evidence of effective time, timezone, ordering and completeness |

### Present balance (v1_해외주식-008)

- GET `/uapi/overseas-stock/v1/trading/inquire-present-balance`. Live
  `CTRP6504R`, sample demo `VTRP6504R`. Request fields are `CANO`,
  `ACNT_PRDT_CD` and the four scope selectors above. Currency code `01`
  selects KRW and `02` selects foreign currency.
- KIS returns holdings (`output1`), currency/cash details (`output2`) and
  aggregate values (`output3`). Relevant aggregate fields include
  `tot_asst_amt`, `tot_dncl_amt`, `frcr_evlu_tota` and unsettled totals.
  Neither balance differences nor these components identify external transfers.
  There is no history date input or documented effective flow time.
- The sample follows response `tr_cont=M/F` using request `N` without
  cursor parameters and may return accumulated data at its depth cap or on
  failure. The local client consumes the KRW aggregate from a successful
  response. Its separate USD holdings path rejects missing or nonterminal
  continuation headers. The local balance GET uses bounded attempts and a
  bounded cache refresh for confirmed token rejection. Those controls do not
  establish completeness of any history feed.
  [KIS request and field examples][present]

### Daily overseas stock transactions (해외주식-063)

- GET `/uapi/overseas-stock/v1/trading/inquire-period-trans`, `CTOS4001R`.
  The reviewed sample uses a single TR ID and the KIS legacy catalog does
  not mark demo support. Requests use `CANO`, `ACNT_PRDT_CD`,
  `ERLM_STRT_DT` and `ERLM_END_DT` (registration date selectors,
  `YYYYMMDD`), `OVRS_EXCG_CD`, `PDNO`, `SLL_BUY_DVSN_CD`,
  `LOAN_DVSN_CD`, and `CTX_AREA_FK100` / `CTX_AREA_NK100`.
  The trade selector maps `00` to all buy/sell records, `01` to sells
  and `02` to buys. The current samples differ between `NAS` in the
  function example and `NASD` in the check script. The legacy sample
  describes `NASD` as US and blank as all. Confirm the accepted codes
  and exact scope with KIS before relying on any filter.
- `output1` lists trades. Fields include `trad_dt`, `sttl_dt`,
  `sll_buy_dvsn_cd`, product identifiers, `ccld_qty`, `crcy_cd`,
  `tr_frcr_amt2`, `frcr_excc_amt_1`, `wcrc_excc_amt`, fees and
  `erlm_exrt`. `output2` summarizes buy/sell amounts and fees. The legacy
  sample identifies this as HTS 0828 and says estimated KRW amounts can change
  when the FX rate is finalized after domestic settlement. The reviewed fields
  supply no transfer taxonomy, paired debit/credit identity, effective posting
  instant, or authoritative KRW movement amount. Registration, trade and
  settlement dates cannot substitute for those.
- Start with blank cursor fields. On response `tr_cont=M/F`, the sample
  waits, copies body `ctx_area_fk100` / `ctx_area_nk100`, and requests
  the next page with `tr_cont=N`. It returns partial results at depth 10
  or on a later error, and empty frames on an early error. Ten is a sample
  limit. The server's terminal markers, historical retention, maximum query
  span, date inclusivity/timezone, stable sorting and late correction semantics
  are unverified. A sample one-month request does not establish history limits.
  [KIS request and field examples][daily] · [KIS legacy sample][legacy] ·
  [HTS 0828 help][hts0828] · [KIS legacy API catalog][legacycatalog]

### Other overseas stock queries reviewed

- **Order execution (v1_해외주식-007)**. GET
  `/uapi/overseas-stock/v1/trading/inquire-ccnl`, live `TTTS3035R`,
  demo `VTTS3035R`. Requests use `CANO`, `ACNT_PRDT_CD`, `PDNO`,
  local-market date bounds `ORD_STRT_DT` / `ORD_END_DT`,
  `SLL_BUY_DVSN`, `CCLD_NCCS_DVSN`, `OVRS_EXCG_CD`, `SORT_SQN`,
  `ORD_DT`, `ORD_GNO_BRNO`, `ODNO`, and `CTX_AREA_FK200` /
  `CTX_AREA_NK200`. The sample notes that live `NASD` covers Nasdaq,
  NYSE and AMEX, and demo requires all-scope filters. `output` includes
  order identifiers, buy/sell, fill quantity and amount, status,
  `tr_crcy_cd`, `ord_dt`, `ord_tmd`, `dmst_ord_dt` and
  `thco_ord_tmd`. These are order timestamps and trade attributes.
  The sample uses `M/F → N` with the response 200-series cursor,
  returns accumulated rows at its depth cap and returns an empty frame on
  API failure. The legacy sample describes up to 20 live and 15 demo
  rows per page. Production retention/span and transfer time are unverified.
  [KIS request and field examples][orders] · [KIS legacy sample][legacy]
- **Settlement-basis balance (해외주식-064)**. GET
  `/uapi/overseas-stock/v1/trading/inquire-paymt-stdr-balance`,
  `CTRP6010R`. Request fields are `CANO`, `ACNT_PRDT_CD`,
  `BASS_DT` (basis date), `WCRC_FRCR_DVSN_CD` (`01` KRW,
  `02` foreign), and `INQR_DVSN_CD` (all, general or mini-stock).
  The sample has no nation/venue selector. `output1`–`output3` carry
  holdings, currency cash and aggregates, including `tot_asst_amt2`.
  The sample lists `oprt_dtl_dtime` among its fields, with no evidence
  that it sequences capital crossings against `CTRP6504R`. Pagination
  uses `M/F → N` without cursor parameters in the sample. Its depth
  cap and failures can produce partial or empty frames. Earliest available
  basis date, clock and aggregate equivalence are unverified.
  [KIS request and field examples][settled]
- **Period profit (v1_해외주식-032)**. GET
  `/uapi/overseas-stock/v1/trading/inquire-period-profit`,
  `TTTS3039R`. Requests use `CANO`, `ACNT_PRDT_CD`,
  `OVRS_EXCG_CD`, `NATN_CD`, `CRCY_CD`, `PDNO`,
  `INQR_STRT_DT`, `INQR_END_DT` and `CTX_AREA_FK200` /
  `CTX_AREA_NK200`. The sample documents `WCRC_FRCR_DVSN_CD` as
  `01` foreign and `02` KRW for this endpoint. `output1` /
  `output2` expose trade-day and basis-date fields, realized gains,
  trade amounts, costs, FX and totals. Pagination uses `M/F → N`
  with the returned cursor and shares the cap/failure ambiguity.
  Date inclusivity, market/account equivalence, timezone and retention/span
  are unverified. Realized P&L does not enumerate capital crossings.
  [KIS request and field examples][profit]

The [common KIS sample transport][auth] checks HTTP status and `rt_cd == "0"`
and exposes `msg_cd` and `msg1`. Its continuation sleep is pacing. None of
these samples provides a retry/backoff or explicit complete-history contract.
The [KIS error catalog](https://apiportal.koreainvestment.com/faq-error-code)
could not be read in the available text view, so specific no-data and
throttling codes are unverified.
Any future integration needs authoritative terminal and no-data semantics,
bounded retries for documented transient failures, rate-limit handling, and
restart from a consistent range if a cursor or read session becomes invalid.
HTTP success, successful pagination for trades, empty output, errors and net
balance changes each provide insufficient evidence for zero external flows.

## Manual evidence and exact timing

1. Identify consecutive selected observations by run ID and exact fetch instant.
   Obtain operator-approved KIS account cash and all-transaction histories,
   including relevant linked accounts, securities movements, and FX or transfer
   confirmations. [HTS 7451][hts7451] describes cash, securities and foreign
   currency activity and a ten-year lookup. [Online account history help][webhelp]
   describes a five-year cash-history query and exports for eligible accounts.
   These are operator UI limits. [KIS transfer guidance][transfer] describes
   bank and same-name foreign currency transfers and possible processing
   delays. Verify the applicable accounts, currencies, filters, pages, posting
   status and coverage for the actual portfolio. Obtain broker statements or
   clarification where the UI is insufficient.
2. Review both boundary dates and the intervening calendar span. Extend the
   review for open, late or corrected postings as needed. Match transfer legs
   using durable evidence, count each crossing once, and retain distinct
   equal-amount transactions. Establish which side of the aggregate owns the
   assets before and after the movement. Preserve original currency and
   broker-supported KRW evidence privately. Record only opaque references and
   sanitized descriptions in the local ledger.
3. Check posting time, timezone and sequence relative to the two valuations.
   The formula is `(closing equity - end flows) / (opening equity + start flows) - 1`.
   A start flow must follow the opening valuation and an end flow must precede
   the closing valuation, each at its exact timestamp. Equal timestamps
   alone do not establish ordering. A confirmed intraday event, even one
   offset by another, leaves exact TWR N/A without intraday valuations.
   Record confirmed date-only events with unknown timing when the interval
   assignment is known. If an event could fall on either side of a valuation,
   leave the affected intervals incomplete until the ambiguity is resolved.
4. Have the operator/reviewer approve completeness for the exact selected pair.
   Write one verified `complete` row with all verified events, or leave
   coverage absent/pending/incomplete. Write a no-event attestation only after
   reviewing affirmative evidence that the complete scoped interval has no
   crossings. Preserve reviewed history and backups. Reopen affected evidence
   for later corrections or a changed selected observation. Keep raw statements,
   credentials and ledger contents private.

Before reconsidering the no-go, obtain KIS confirmation of the portfolio
composition and a read-only feed or documented combination covering both
directions of every applicable cash/FX and securities movement. Confirm stable
event and transfer IDs, types, amount/sign/currency, reversals and corrections,
effective instants and timezone, valuation inclusion and ordering, delayed
posting/finality, account/product/market eligibility, retention/window limits,
consistent pagination and explicit failure versus no-data behavior. Validate
against operator-approved independent records before enabling an automated
attestation. The present-balance fetch timestamp and day-level trade history
cannot reconcile exact snapshot boundaries on current evidence.

## Stage B–F implementation and verification plan

| Stage | Proposed work | Offline acceptance cases |
| --- | --- | --- |
| B · Observation calendar | Use either a versioned operator-reviewed KST cron policy with dated exceptions, or a reviewed explicit date manifest for deployments whose schedule cannot be expressed in one rule. Generate only a reviewed coverage horizon and preserve prior rows. Record policy revision, effective dates and exception provenance. Treat observed run health as separate evidence. The issue records weekday 20:00 KST scheduling. Verify the effective schedule before using it as input. | Deterministic reruns, weekday market closure with collector scheduled, weekend or reviewed exception, missing scheduled run, snapshot on closed date, KST midnight, expired horizon, conflicts with historical rows and source validation. |
| C · Ledger maintenance | Start with a reviewed manual import/validation path. Gate automation on the evidence above. Key by the exact selected pair and stable event IDs. Hold a stable writer lock across read/validate/merge/write, recheck the selected observations, preserve verified manual rows, and treat conflicts as review work. Stage events and attestation in one validated file, fsync and atomically replace it on the same filesystem, with parent-directory fsync and a common lock contract for all read-modify-write paths. | Complete empty evidence, missing/changing pages, unknown continuation, timeouts/rate limits, duplicate identity versus identical amounts, reversal, overlapping intervals, selected snapshot changed, manual conflict, concurrent retry, crash before/after replacement, scoped weekend coverage, date-only/intraday N/A and each boundary ordering. |
| D · Report-only execution | Prefer a standalone, failure-isolated command using persisted snapshots, ledger and calendar. Run after collection/reconciliation with explicit expected run/date metadata, or use a scheduler-managed report job keyed to a persisted snapshot and reconcile again when evidence arrives. Reuse the current report builder and existing served URL. Publish a dated diagnostic on missing/stale coverage and expose independent generation, validation and publication status. Optionally retain a dated last-validated bundle outside the current URL. Review optional performance notification behavior before any wiring change. | Current vs prior snapshot, missing schedule or stale evidence, mocked benchmark failures and publish failures, correct status/period and repeat publication, baseline artifact labeled historical, existing trade and no-trade message ordering/delivery under report failure, and report-only entry with trading and Telegram mocks asserting no calls. |
| E · Diagnostics | Use sanitized reason codes, scoped to run/interval and status transition, with persistent deduplication and recovery status. Cover ledger coverage/timestamps, calendar, collector/KIS failure, report generation, validation and publication. Use a writable `MPLCONFIGDIR` and keep payloads/credentials out of logs. | Identical retry deduplication, new issue and recovery, truncated history, false success prevention, redaction, writable cache under a read-only app tree, and no duplicate trade alerts. |
| F · CI and rollout | Run focused fixtures and full pytest, compile/syntax, lint and existing multi-platform PR CI. Extend the [rollout runbook](../production_rollout.md) for pinned image digest/revision, private backups, rollback, no-start recreation with the same Compose project and overrides (including the local KRW override), and allowlisted environment/mount/command equivalence. Require operator approval for verification on the real next scheduled run. | Synthetic Compose / inspect manifests for expected equivalence and unsafe mounts, missing override and rollback checks, network-blocked report preview, and no production staging, account calls or notifications from implementation PRs. |

### Current orchestration relevant to Stage D

In [`main.py`](../../main.py), an actionable daily message is sent before
optional report generation and any metrics follow-up. With no trade lines,
the optional report runs before the single daily digest, which can include
its metrics. Both report calls precede the final fresh collector at the
normal completion point. A holdings failure sends a failure alert and returns.
A state-save failure attempts the existing trade alert before raising.
Other early exits can also bypass the completion point. Preserve these
paths and the actionable notification sequence when introducing report-only
execution. A scheduled attempt or an exited container alone cannot prove
that collection completed.

The [report wrapper](../../performance_report_runner.py) returns false for
disabled, failed or diagnostic-only outcomes. The
[builder](../../tools/performance_report.py) can publish a diagnostic
bundle for invalid KRW coverage despite that false return. The optional
Telegram performance section requires a successful build, its flag and a
report URL. Stage D should expose these outcomes individually and use the
selected post-collection observation rather than treating a pre-collection
report or prior artifact as current.

[present]: https://github.com/koreainvestment/open-trading-api/tree/f098dc73cd418042d74f3c09c8dc6b80ee50f6a0/examples_llm/overseas_stock/inquire_present_balance
[daily]: https://github.com/koreainvestment/open-trading-api/tree/f098dc73cd418042d74f3c09c8dc6b80ee50f6a0/examples_llm/overseas_stock/inquire_period_trans
[orders]: https://github.com/koreainvestment/open-trading-api/tree/f098dc73cd418042d74f3c09c8dc6b80ee50f6a0/examples_llm/overseas_stock/inquire_ccnl
[settled]: https://github.com/koreainvestment/open-trading-api/tree/f098dc73cd418042d74f3c09c8dc6b80ee50f6a0/examples_llm/overseas_stock/inquire_paymt_stdr_balance
[profit]: https://github.com/koreainvestment/open-trading-api/tree/f098dc73cd418042d74f3c09c8dc6b80ee50f6a0/examples_llm/overseas_stock/inquire_period_profit
[legacy]: https://github.com/koreainvestment/open-trading-api/blob/f098dc73cd418042d74f3c09c8dc6b80ee50f6a0/legacy/Sample01/kis_ovrseastk.py
[legacycatalog]: https://github.com/koreainvestment/open-trading-api/blob/f098dc73cd418042d74f3c09c8dc6b80ee50f6a0/legacy/README.md
[auth]: https://github.com/koreainvestment/open-trading-api/blob/f098dc73cd418042d74f3c09c8dc6b80ee50f6a0/examples_llm/kis_auth.py
[hts0828]: https://securities.koreainvestment.com/force_help/0828.html
[hts7451]: https://securities.koreainvestment.com/pro_help/7451.html
[webhelp]: https://securities.koreainvestment.com/main/help/popup_mypage04.jsp?d1=1&d2=4
[transfer]: https://securities.koreainvestment.com/main/bond/foreign/_static/TF03dd010001.jsp
