# Quantus snapshot provenance and coverage

[Issue #186, Stage A](https://github.com/k11tos/usa_stock_finder/issues/186#issuecomment-7362612139) covers archived membership and its time boundaries. It also documents the review required for [deployment isolation](quantus_deployment_isolation.md).

## Coverage decision

| Evidence | Decision |
| --- | --- |
| Archived Quantus bytes and availability | `BLOCKED_INPUT`. No operator-controlled archive or manifest was supplied to this workspace. |
| 94, 40, 50, 8, 8 and current 100 | Operator-reported file counts. Membership, provenance and historical activation remain unverified here. Preserve each actual count. |
| Two reported 8-row files | Treat as one byte snapshot if the originals yield the same SHA-256. A second activation period requires separate evidence. |
| Reported 59-row derived file | Set equality and exact component list are unverified. Compare explicitly named inputs and retain it as derived evidence. Historical replay would also require independent evidence that the combined list actually applied, plus its original operational artifact and dates. Use the current raw capture solely for its evidenced window. |
| Historical exchange sessions, prices, listing status and delistings, corporate actions | Unassessed. No historical price or security-master material was submitted. |
| Stage B engineering | Synthetic chronological engine and parity work is feasible after Stage A review. |
| Real comparisons and a 2026 Historical Replay | Blocked on evidenced membership intervals, point-in-time market data and Stage B parity. Current rules applied to evidenced past intervals qualify as Strategy Research. Actual-rule replay additionally requires contemporaneous config, inputs, actions and fills. Returns are unavailable. |

The date in a filename and the file's mtime are observation hints. A narrow study can use only the verified common intervals. A missing quarter remains a coverage gap.

## Private input and one local command

Place a manifest and archival CSV copies under a dedicated directory outside the checkout and live volumes. The [synthetic example](quantus_snapshot_example/manifest.json) provides a complete layout. Its `.csv.example` files contain CSV bytes and placeholder inputs. For a synthetic smoke run, copy the whole example directory to a new external folder and point the same command at its manifest. Calling the CLI without `--manifest` emits the no-input status.

From the reviewed checkout, use the following after setting `QUANTUS_ARCHIVE` to the external directory. The shell creates a private report in that directory. The Python process reads inputs, sends JSON to stdout and has no output-path option. The subshell's noclobber setting protects an existing report.

```bash
(umask 077 && set -C && python -B -m tools.audit_quantus_snapshots --manifest "${QUANTUS_ARCHIVE:?set the private archive directory}/manifest.json" > "${QUANTUS_ARCHIVE}/snapshot-audit.json")
```

Keep originals, logs and the full report on operator-controlled storage. Share only a reviewed coverage summary over an approved private channel. Hashes, counts and timestamps can identify particular captures and belong in the private report. Keep actual CSVs, symbol lists, evidence identifiers, broker data and licensed market data out of GitHub, CI and public artifacts.

### Manifest version 1

| Field | Contract |
| --- | --- |
| `schema_version` | Integer `1`. |
| `coverage_from`, `as_of` | Requested historical window `[coverage_from, as_of)`. Both are explicit ISO 8601 timestamps with seconds and a known offset. |
| `snapshots` | Ordered list. Reports address entries by one-based position. |
| `path` | Relative path under the manifest directory to an archived file. Parent traversal, absolute paths, symlinks outside the directory and inputs under the auditor's checkout are rejected. |
| `source_kind` | `raw`, `derived` or `unknown`. Use `raw` when the bytes are an original capture. |
| `selection_date` | `YYYY-MM-DD` for the documented Quantus selection date, or `null`. Record the source timezone with private evidence. |
| `available_at` | Earliest evidenced time the specific bytes were available to the strategy, or `null`. |
| `effective_from`, `effective_to` | Evidenced half-open active interval for those bytes, or `null` for an unknown boundary. Review against the strategy evaluation time and the actual US exchange schedule. |
| `verification_status` | `verified`, `unverified` or `rejected`. The first is an operator attestation based on reviewed evidence. |
| `provenance_evidence` | List of private references, such as an archived export receipt, a checksum record, backup or a replacement log showing the old and new digest. The CLI records the count and checks the entered timestamps and digest for consistency. The operator reviews the underlying evidence. |
| `expected_sha256` | Lowercase 64-character digest from the evidence binding the file to its timestamps. Required for interval eligibility. May be `null` for unverified inventory. |
| `component_entries` | Optional on a derived-file entry. A nonempty list of distinct one-based raw entry positions to check by set equality. Omit while component lineage is unknown. |

CSV accepts UTF-8 with or without BOM and one `Code` header after whitespace trimming. Quoted fields and quoted line breaks follow CSV rules. Counts refer to logical data rows after the header. Entries are trimmed, uppercased, stripped of one terminal `-US`, and class separators `/` and `.` canonicalize to `-`. The auditor accepts ASCII tickers with a leading letter, an alphanumeric base and an optional alphanumeric class. This is syntax validation; historical instrument eligibility needs separate evidence. Empty Code values and fully blank rows count as blank. Ragged nonblank rows and malformed symbols count as invalid. Duplicate rows are occurrences after the first normalized ticker. The normalized hash is over sorted distinct canonical symbols, each followed by one LF, encoded as ASCII. The byte hash covers the entire original file. Pairwise counts and explicit union comparisons use valid, nonempty parsed sets. Capture mtimes appear in UTC as hints and can differ after copies. Review a stable archive and preserve its original metadata separately.

Eligibility requires a verified raw capture, evidence, a matching attested checksum, usable membership and `available_at <= effective_from < effective_to` with the start before the cutoff. Manifest claims and condition codes remain visible for excluded entries. Identical bytes with identical verified boundaries contribute one interval. Equal membership alone does not establish a shared capture. Distinct eligible intervals with a strict overlap are both excluded. Touching boundaries are valid. Coverage and gaps are timestamp ranges clipped to the requested window. A session-calendar join is a separate downstream check. `BLOCKED_INPUT`, `INCONCLUSIVE` and `SNAPSHOT_COVERAGE_ATTESTED` describe input evidence and return exit 0. An unreadable or invalid manifest or CLI invocation returns `INVALID_INPUT` and exit 2. Reported paths, CSV contents, tickers and evidence references are kept out of stdout and error text.

## Preserve each quarterly capture from 2027 Q1

1. Archive the unmodified vendor export before activation. Retain its original filename, export parameters, selection date and export receipt. Record retrieval time separately as a conservative availability bound when earlier availability lacks evidence.
2. Hash the archived bytes and retain a versioned manifest, private evidence and secure backup. On replacement, record the file digest of the old and new captures and the observed switch timestamp. Corroborate the first and last evaluations that used each snapshot. Keep an uncertain boundary as `null` until reviewed.
3. Attach the relevant exchange schedule and record the affected first US session, including holidays, early closes and daylight-saving offsets, plus the corresponding UTC and KST instants. For example, a 09:30 New York session open on 2027-01-04 is 14:30 UTC or 23:30 KST on January 4. A 09:30 New York open on 2027-04-05 is 13:30 UTC or 22:30 KST on April 5. Confirm whether a switch took effect before signal evaluation, intraday or after close. Keep date-only records as hints.
4. Run the local audit on the frozen manifest. Review checksum changes, invalid records, overlaps and gaps. Retain the code revision, manifest digest and report privately. Review point-in-time price history, exchange eligibility, delistings, identifiers and corporate actions before any returns comparison.

## Engine reuse for Stage B review

| Existing source | Implementation and reuse |
| --- | --- |
| `run_backtest.py`, `backtests/{data_loader,universe,engine,entry_filters,exit_rules}.py` | Legacy backtest consumes normalized candidate/as-of and price files, chooses the first monthly snapshot, ranks top-N, divides cash into fractional positions and selects a single exit mode. Reuse pure validation or calculations where the input and rule semantics match. Preserve all CLI modes and their outputs. |
| `backtests/{models,metrics,report}.py` | Trade records and some scalar metric helpers are reusable after checking assumptions. Existing equity and CAGR are trade-sequence based. New daily cash/holdings marks and gap-aware equity denominators need research-specific accounting. |
| `backtests/watch_pool_inputs.py`, `backtests/watch_pool_replay.py` | Adapt frozen Expansion evidence and evaluate offline daily cohorts with existing buy-funnel logic. Reuse fixture patterns, strict data checks and pure signal evaluators after parity review. Each daily capacity observation starts from supplied state and can fund a partial target. A chronological ledger must carry holdings and confirmed cash across sessions. Avoid importing replay's `main` dependencies in the standalone auditor. |
| `docs/fixed_100_sizing.md`, [#178](https://github.com/k11tos/usa_stock_finder/issues/178), [#148](https://github.com/k11tos/usa_stock_finder/issues/148) | Current source and #175 documentation specify $100 per new symbol, integer floor, input order, default 10% reserve on buyable cash, no top-up and no credit for expected proceeds. If the full computed order cost cannot be funded, skip it. #178's sizing hypotheses and #148's Expansion remain separate research. #148's historical comparison reported zero comparable quarters/days. Deployed behavior and fills require additional evidence. |

Stage B can add a research entry point and adapters for session/as-of selection, isolated signal evaluation, ordered fills, settlement, daily valuation and ledger reporting. Compare with pure live helpers under synthetic fixtures, including safety filters, exit order and B-plan behavior for holdings dropped from later candidate pools. Track approximations for next-session execution, fees, corporate actions and missing bars. Historical prices, delistings and other gaps must bound the comparable period before any financial claims.
