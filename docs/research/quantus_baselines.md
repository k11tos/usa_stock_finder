# Quantus Stage C baseline experiments

[Issue #186 Stage C](https://github.com/k11tos/usa_stock_finder/issues/186#issuecomment-7362613434) uses the [Stage A snapshot audit](quantus_snapshot_audit.md) and the [Stage B daily portfolio](quantus_daily_portfolio.md) from research integration commit `9aef9128f4c6d123c674c4c4a22733852cd06f58`. Baselines use the same evidenced US sessions, initial USD equity, raw fills and marks, explicit corporate actions, fee per fill, slippage in basis points, sale settlement lag, and zero cash interest. Dividend entitlements enter equity on the ex-date and settled cash on the payment session. Starting cash is an explicit scenario parameter. Annualized metrics and FX conversions are omitted.

| Arm | Policy |
| --- | --- |
| B0, B1, B2 | Fractional buy-and-hold for SPY, IWM and IWC from the first eligible modeled open. Dividends accumulate in cash. |
| Q0_fractional | Ideal equal-weight allocation to every verified constituent, using fractional shares and zero reserve. |
| B0_whole, B1_whole, B2_whole, Q0_whole | Integer purchases with the same configured reserve, transaction costs and settlement lag as Q1. Fractional shares created by a split stay in the ledger until disposed of. |
| Q1 | Stage B Core-only decisions on eligible historical snapshots. The strategy uses fixed $100 targets and no top-ups, and holds names through pool changes unless an exit triggers. This is a study of current rules on historical inputs. |
| B0_matched, B1_matched, B2_matched | Exposure diagnostics using each ETF's gross split- and dividend-adjusted return from the prior close. The weight is Q1's prior session close exposure, initially zero, with the rest in zero-interest cash. These index calculations have no rebalancing fees, trade counts or profit factor. |

Q0 rebalances at the first open with an eligible snapshot and at each verified effective rotation, including a documented off-cycle rotation. A change effective after the opening print takes effect at the following eligible open. Synthetic quarter boundaries, today's membership and union files supply no constituents. The equal-weight policy uses independent raw opening observations for opening valuation, share sizing and simulated execution. This models access to the opening price without guaranteeing an auction fill. Targets divide the reserve-adjusted opening NAV by the full membership count. Targets account for purchase fees and slippage. Sales trim overweight positions and exit removed names. New purchases wait for proceeds to settle. The model reduces remaining purchases proportionally if settled cash or a price gap prevents the original target and records the shortfall. A halted, unsupported or unevidenced target defers the rotation or purchase batch. Any resulting coverage gap suppresses the financial comparison.

## Run locally

Use the Stage A archive and Stage B USD market JSON in an operator-controlled directory outside all Git checkouts and production volumes. Include as-of benchmark ETF listing metadata and warmup sessions needed by Q1, along with calendar, prices, corporate actions and listings/delistings evidence. The runner reads frozen inputs. Data retrieval and license review belong to preparation of the private archive.

```bash
python -B -m tools.run_quantus_baselines \
  --snapshots "${QUANTUS_ARCHIVE:?set your private archive directory}/manifest.json" \
  --market "${QUANTUS_ARCHIVE}/market.json" \
  --output "${QUANTUS_ARCHIVE}/stage-c-preflight" --initial-cash 10000 \
  --reserve 0.10 --fee 0 --slippage-bps 0 --settlement-sessions 1
```

Omit the input options to emit a missing-input coverage report. With research inputs, preflight checks the exact requested window and produces a private `manifest.run_sha256` and coverage diagnostics. Review the sample and attach a private JSON document containing `schema_version` (integer 1), that `run_sha256`, and a `findings` object. Supply a nonempty evidence reference for each of `snapshot_provenance`, `exchange_calendar_and_prices`, `listing_and_delisting_coverage`, `corporate_actions_and_dividends`, `q1_parity_and_warmup`, and `data_license`. Rerun with `--review <private-review.json>` and a new output directory. The runner checks the binding to input and source digests, dependencies and effective configuration. The evidence review is an operator attestation and requires inspecting the referenced evidence. A matching review cannot override a missing observation or failed coverage check.

## Reports and gate

- `report.json` contains the versioned result, requested and comparable windows, coverage flags and counts, source and input digests, effective assumptions, per-arm summaries, daily ledgers and journals. `summary.csv` is the USD comparison, `daily.csv` contains daily USD equity and exposures, and `report.md` summarizes status and the comparable window. The destination is new, has mode `0700` and contains mode `0600` files. Keep all reports and inputs private.
- Return is ending total equity divided by initial equity minus one. MDD uses initial equity and all daily marks. Turnover sums daily gross fill notional divided by that day's close equity. Cash ratio includes unsettled proceeds and dividend receivables. Fill count counts executions. Profit factor uses realized disposal slices with fees and evidenced delisting recoveries, excluding dividends, and is null when there are no losses. Excess is the difference in cumulative returns. Q1 compares against the whole-share and lagged-exposure benchmarks.
- Complete synthetic inputs get `SYNTHETIC_VERIFICATION`. Reviewed real inputs with a complete common window get `STRATEGY_RESEARCH`. If any arm lacks coverage or the review is missing or stale, the result is `INCONCLUSIVE`, the comparable window is null and all comparison metrics are null. The runner keeps the supplied dates and missing constituents visible in private diagnostics. A narrower sensitivity run requires an explicit, separately evidenced window.
- The development workspace had no private snapshot and market inputs for this experiment. Real performance is `INCONCLUSIVE` and Stage D has no verified window. Review this change against `research/issue-186`. Automatic PR Check targets `main`, and [deployment isolation](quantus_deployment_isolation.md) remains an approval gate.
