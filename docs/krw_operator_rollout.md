# Operator-managed KRW rollout

[Issue #201, Step 6](https://github.com/k11tos/usa_stock_finder/issues/201#issuecomment-7499366443)

Record PASS, FAIL or NOT TESTED for each gate, with the reviewed revision, image
digest and observation identity where applicable. Keep evidence, configuration,
logs and browser captures private. F1 uses synthetic data. F2 is read-only.
Schedule a separate approved maintenance window for live changes in F3–F5.
F6 requires the next normal scheduled execution.

## F1 — Offline readiness

From the reviewed checkout, use Python 3.12 with development dependencies and
synthetic credentials. With Chromium and Node Playwright installed, confirm the
browser tests are collected and executed. The dashboard test covers 390 px and
1440 px, period switching and A4 PDF output. The web test checks the 390 px
management pages. Run the full suite and check CI on the exact PR commit.

```bash
export ki_app_key=synthetic ki_app_secret_key=synthetic account_number=synthetic
export TELEGRAM_BOT_TOKEN=synthetic TELEGRAM_CHAT_ID=synthetic
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
python -m pytest -q tests/test_krw_rollout_integration.py tests/test_verify_rollout.py \
  tests/test_krw_flow_web.py tests/test_krw_flow_register.py \
  tests/test_krw_report_runner.py tests/test_krw_report_diagnostics.py \
  tests/test_daily_telegram_report.py tests/test_krw_performance_charts.py
python -m pytest -q
python -m pylint $(git ls-files '*.py')
python -m compileall -q .
git diff --check
docker buildx build --platform linux/amd64,linux/arm64 .
```

The native CI runtime runs readiness tests with `--network none`. See
[PR Check](../.github/workflows/pr-check.yml). The scheduled tests use synthetic
benchmark and FX quotes. Operator regeneration leaves benchmark and excess
returns unavailable. Annualized volatility methodology for mixed-duration
intervals remains a separate research item.

## F2 — Read-only Pi preflight

Use [Stage F inventory](krw_rollout_readiness.md#1-inventory-the-existing-service)
for the commands that populate `ROOT`, `base`, `CHECKER`, `DATA`, `LIVE`,
`OUTPUT`, `PORTFOLIO`, `LOGS`, `IMAGE` and `IMAGE_ID` in one Bash session.
Point `CHECKER` at the trusted Step 6 checkout. Discover every Compose
override and the original environment-file arguments. Confirm aarch64,
`linux/arm64` image architecture, immutable manifest digest and full
merged-main OCI revision. An image staged by GitHub Actions is only a local pull.

```bash
docker inspect stock | python3 "$CHECKER" --already-live
docker inspect -f '{{.Config.Image}} {{.Image}} {{.Config.User}} {{.State.Status}}' stock
docker inspect -f '{{range .Mounts}}{{println .Destination .Source .RW}}{{end}}' stock
timedatectl show -p Timezone
crontab -l
sudo ss -ltnp '( sport = :8091 )'
```

Expect the existing one-shot `python ./main.py`, `restart=no`, broker KRW
snapshot/report, post-collection and diagnostics enabled, and the operator's
weekday 20:00 KST cron. Verify the scheduler account and any `CRON_TZ`, and
trace the actual port-8091 server and its private document root to `OUTPUT`.
Confirm it resolves `latest/` through the parent after an atomic directory
exchange. Stop for an active job, unresolved override, unexpected flag or
mount, unverified server mapping, exposure of private paths, or insufficient
disk space. Use the [existing filesystem probe](krw_rollout_readiness.md#2-preview-privately-and-probe-the-pi-filesystem)
for the actual report filesystem during the approved window, using private
scratch and the service identities.

## F3 — Quiesce, back up and approve the cutover

Use [Stage F maintenance and backup](krw_rollout_readiness.md#3-approved-maintenance-window)
to pause only the reviewed stock cron entry, wait for stock and any manual
writer to finish, and take the private, checksummed backup. Keep the prior
image, Compose files and private inspect JSON, original and paused cron, live
data and CSV sidecars, diagnostics, and published reports/history. If the
register already has a journal, retain it with its canonical ledger. Verify
the archive with `sha256sum -c` and rehearse extracting a copy outside the
served root. Keep writers quiesced when taking or restoring a recovery set.

Resolve the proposed December 4 closing observation on a **private copy**
of the full snapshot file. `INPUT_COPY` contains the three evidence CSVs
and remains outside served roots. Use the reviewed image and exact selection
logic. The printed identity is private.

```bash
docker run --rm -i --network none --read-only --tmpfs /tmp \
  --mount "type=bind,src=$INPUT_COPY,dst=/evidence,readonly" \
  "$IMAGE" -B - <<'PY'
from pathlib import Path
from tools.broker_equity import parse_broker_equity
loaded = parse_broker_equity(Path("/evidence/broker_equity_snapshots.csv").read_bytes())
assert not loaded.runs.malformed_input and not loaded.ambiguous_selection
rows = loaded.daily
selected = rows[rows["run_date"].dt.strftime("%Y-%m-%d") == "2026-12-04"]
assert len(selected) == 1
print(*selected.iloc[0][["run_id", "fetched_at_kst"]])
PY
read -r -p 'Approved selected run ID: ' KRW_FLOW_CUTOVER_RUN
read -r -p 'Exact selected KST timestamp: ' KRW_FLOW_CUTOVER_KST
export KRW_FLOW_CUTOVER_RUN KRW_FLOW_CUTOVER_KST
```

Confirm the reviewed strict prefix on copied inputs through that identity.
Use the [historical preview](krw_rollout_readiness.md#2-preview-privately-and-probe-the-pi-filesystem)
if the selected run is outside the scheduled freshness window. Confirm the
reviewed calendar covers the next collected interval and the ledger is
initialized, readable and valid. Preserve verified rows byte-for-byte.
Stop if the anchor is missing, ambiguous or superseded, or if ledger or
calendar evidence is invalid. Resolve missing files or evidence through the
reviewed CLI before approval. Assumptions do not fill historical gaps.

Plan the private HTTPS origin, a trusted certificate, authorized private
interfaces/client ACLs and the separate `operator` credential. Follow the
[management hosting guide](krw_flow_management_web.md#hosting-and-access)
and [Compose example](examples/krw-flow-management.compose.yaml). Generate the
password to its mode-0600 file and share only the dedicated Unix socket with
the proxy. Use `vi` to edit private configuration files. The service gets no
broker/Telegram credentials, network, Docker socket or stock environment.

Check the physical layout before approval. The snapshot and calendar inputs
need narrow read-only directory binds. The canonical ledger and its journal
need a dedicated writable directory, and the publishers need the same report
directory. The snapshot, calendar/ledger sidecars and scheduled-report lock
must be shared physical inodes. Verify with `stat -Lc '%d:%i %a %u:%g %n'` and
the actual effective mounts. Preserve compatible numeric ownership and the
journal's bound operator paths and policy. If the existing stock directory
co-locates these files and the narrow layout cannot be provided with the
existing mounts, **stop before enabling the management service**. Review a
separate mount-layout change with the operator before retrying. Writable
mounts over unrelated stock state or file-level binds of CSVs that are
atomically replaced fail the gate.

## F4 — Private preview and approved no-start recreation

Use the Step F isolated filesystem probe first. For the assumption preview,
use the exact expected latest observation in `INPUT_COPY` and a fresh
directory under the private backup:

```bash
read -r -p 'Expected latest copied run ID: ' EXPECTED_RUN_ID
read -r -p 'Expected latest copied KST date: ' EXPECTED_KST_DATE
PREVIEW=$(mktemp -d "$BACKUP/report-preview.XXXXXX")
docker run --rm --network none --read-only --tmpfs /tmp \
  -e MPLCONFIGDIR=/tmp/matplotlib -e PERFORMANCE_REPORT_KRW_FLOW_POLICY=operator_managed_v1 \
  -e KRW_FLOW_CUTOVER_RUN -e KRW_FLOW_CUTOVER_KST \
  --mount "type=bind,src=$INPUT_COPY,dst=/py_app/data/live" \
  --mount "type=bind,src=$PREVIEW,dst=/preview" \
  "$IMAGE" -B -m krw_report_runner --run-id "$EXPECTED_RUN_ID" \
  --observation-date "$EXPECTED_KST_DATE" --output /preview --benchmarks --publish-latest --history
```

Use the exact latest persisted run and date on the copy. Confirm its
freshness, policy, coverage and report ID in JSON and served HTML. If the
copy exceeds the freshness window, use the historical report builder for
math and record the current-run gate as NOT TESTED. An expected
missing-evidence preview has N/A. Benchmark results are N/A offline.
Compare hashes of all three inputs before and after previews. Use only
private scratch for the preview's publication and locks.

After the operator explicitly approves enabling the reviewed policy and
private origin, set `OVERRIDE` to a new absolute filename in the project
and create it with `vi "$OVERRIDE"`. Extend
the discovered ordered Compose invocation with this single file. Set
the image to `$IMAGE`'s literal digest reference and set only these environment
values to their approved literals:

```yaml
services:
  stock:
    image: "ghcr.io/k11tos/usa_stock_finder@sha256:<approved-manifest-digest>"
    environment:
      PERFORMANCE_REPORT_KRW_FLOW_POLICY: "operator_managed_v1"
      KRW_FLOW_CUTOVER_RUN: "<approved run ID>"
      KRW_FLOW_CUTOVER_KST: "<exact approved fetch instant>"
      KRW_FLOW_ORIGIN: "<approved private HTTPS origin>"
```

```bash
crontab -l | cmp - "$BACKUP/cron.paused"
test "$(docker inspect -f '{{.State.Running}}' stock)" = false
"${base[@]}" -f "$OVERRIDE" create --no-build --pull never --force-recreate stock
docker inspect stock | python3 "$CHECKER" --already-live --operator-managed \
  --before "$BACKUP/stock.before.json" --image-id "$IMAGE_ID" >"$BACKUP/operator-check.json"
```

Expect the verifier to accept only a new never-started container, the pinned
local image ID, the four reviewed environment changes, and equal command,
user and mounts. Separately confirm the exact cutover values and origin
privately against the approved plan. Confirm the data hashes and current
report route still match the backup before proceeding. Keep cron paused
until the following gate passes. The command above only recreates stock.

## F5 — Verify management on copies before enabling access

Set `MANAGEMENT_COMPOSE` to the path of the reviewed example or its approved
private copy. Set `PREVIEW_FLOW_ORIGIN` to the test proxy origin. Prepare the
management Compose variables from the example with the reviewed
digest, service UID/GID, a private copied evidence tree and copied output.
Use a separate Compose project, credential, socket directory and private
test HTTPS origin. Point the proxy at this test socket and the report link
at a private test report served from the copied output. Place the canonical
ledger, sidecars and journal at their expected paths inside the management
container. Recover an interrupted change only with the bound policy and
paths. Keep private copied data off shared screens and logs.

```bash
test -f "$MANAGEMENT_COMPOSE"
docker compose -p krw-flow-preview -f "$MANAGEMENT_COMPOSE" --profile management \
  up -d --no-build --pull never krw-flow-management
docker compose -p krw-flow-preview -f "$MANAGEMENT_COMPOSE" --profile management \
  ps krw-flow-management
curl -sS -o /dev/null -w '%{http_code}\n' "$PREVIEW_FLOW_ORIGIN/"
```

Expect 401 without credentials. Confirm that authenticated list, add, edit
and confirmed delete update only the copied ledger, audit and report. Compare
report IDs and ledger revisions across root/latest and management status.
Confirm a bad Origin or stale form fails, an unknown/intraday record leaves
TWR N/A, repeat submission changes no revision, and the published report
names the selected observation. Restart the test service and verify durable
state. Remove the test proxy route and stop the preview service after checks.
Stop before enabling if mounts, filesystem probe, authentication, evidence
identity or restart checks fail. After separate operator approval, repeat
the example's service start with the reviewed live binds and existing
report URL in a separate management project. Limit live checks to read access,
mount/lock verification and routing. Use copies for financial mutations.

## F6 — Observe the next normal scheduled execution

```bash
crontab -l | cmp - "$BACKUP/cron.paused"
crontab - <"$BACKUP/cron.original"
crontab -l | cmp - "$BACKUP/cron.original"
```

Reconcile any unrelated cron edit before restoring. At the next genuine run,
confirm one daily notification, one fresh selected broker observation and a
scheduled report log with the same date, run ID, exact KST fetch and report
ID. With no event and complete eligible evidence after the cutover, expect
`computed_under_assumptions`, a usable `assumed_zero` interval, no new
missing-flow alert for it, and a separately labeled metrics message only
when enabled and eligible. A pending flow or calendar gap can still make
the full return unavailable. Verify diagnostic state privately and compare
the web management status. Keep schedule, strategy and daily delivery
under observation through this run.

```bash
read -r -p 'Report ID from the scheduled status log: ' REPORT_ID
read -r -p 'Existing private report URL: ' KRW_REPORT_URL
curl -fsS "$KRW_REPORT_URL" -o "$BACKUP/served-latest.html"
grep -Fq -- "$REPORT_ID" "$BACKUP/served-latest.html"
python3 - "$OUTPUT" "$REPORT_ID" <<'PY'
import json, sys
from pathlib import Path
root, report_id = Path(sys.argv[1]), sys.argv[2]
paths = [root, root / "latest"]
history = root / "history" / report_id
if history.is_dir():
    paths.append(history)
summaries = [json.loads((path / "performance_summary.json").read_bytes()) for path in paths]
assert all(item == summaries[0] for item in summaries)
identity = summaries[0]["scheduled_report"]
assert identity["report_id"] == report_id and identity["freshness"] == "current_new"
assert identity.get("ledger_revision") and identity.get("evidence_revision")
print("Report identity matched", len(paths), "bundle(s)")
PY
```

Require the history bundle if configured. Check the preserved verified
baseline, exact observation identity and expected provenance separately.
CI, container exit 0 and HTTP 200 alone leave the scheduled gate NOT TESTED.
Keep #201 open until the operator confirms the rollout and every gate passes.

## F7 — Roll back while retaining new data

Pause the same cron entry and quiesce the report and ledger writers. Stop the
management service and remove its private proxy route. Take a **new**
checksummed backup of the current ledger and journal together, all raw
snapshots, calendar, diagnostics and reports. Preserve that backup and the
original rollback archive. Keep the live ledger and audit at their latest
reconciled revision and preserve stable lock inodes while writers may hold
them. A rollback cannot discard new rows or replay an old ledger blindly.

Prefer returning scheduled reporting to strict policy with the current
image and the original discovered Compose files. If rolling back the image,
first verify the retained image on copies of the current ledger and journal,
including events with observation bindings, and confirm strict diagnostic
behavior. Stop if the older image cannot interpret the current evidence
safely. Use the reviewed rollback image ID, never an unpinned tag.

```bash
crontab -l | cmp - "$BACKUP/cron.paused"
test "$(docker inspect -f '{{.State.Running}}' stock)" = false
vi "$ROLLBACK_OVERRIDE"
"${base[@]}" -f "$ROLLBACK_OVERRIDE" create --no-build --pull never --force-recreate stock
docker inspect stock | python3 "$CHECKER" --already-live \
  --before "$BACKUP/stock.before.json" --image-id "$ROLLBACK_IMAGE_ID"
```

Set `ROLLBACK_OVERRIDE` to a new absolute path and `ROLLBACK_IMAGE_ID` to
the verified local ID for the approved immutable image before running the
block. The rollback override sets only that image and inherits the original
strict settings. Compare current data hashes with the new backup, verify
the existing private URL and archive any stale served result with visible
status before relying on it. Restore the original cron byte-for-byte after
verification. A failed post-rollback verification leaves cron paused pending
operator review. Refer to the [register recovery guide](krw_operator_flow_register.md#publication-and-recovery)
for interrupted mutations.
