# Stage F rollout for existing KRW reports

Use this runbook on the production host after reviewing Stage F‑1 and
authorizing the relevant phase. Keep the current `broker_krw` reporting path
and its evidence. [Issue #192](https://github.com/k11tos/usa_stock_finder/issues/192)

**PASS** means the listed gates were observed for the exact revision, image
and host. **FAIL** means stop at the gate and keep the schedule paused if
already paused. Use the rollback below if a recreated configuration fails.
**NOT TESTED** means there is no observation yet. Record that explicitly for
the Pi filesystem, actual schedule, broker collection and Telegram delivery
until each has been observed. CI covers synthetic inputs and Linux image
builds and cannot establish support on the Pi's actual mounts.

Run each block in the same Bash session. Replace the prompted values with
reviewed values. Keep the shell and all copies, captures, plans and diffs
private. Avoid shell tracing and unfiltered inspect, Compose config and logs.

## 1. Inventory the existing service

The historical Stage F inventory recorded `breadpig` (Debian, aarch64, Python 3.11 on host),
with project `usa_stock_finder`, service/container `stock`, Python 3.12 in the image,
and `~/Documents/home_service/usa_stock_finder`. The recorded file set was
`docker-compose.yaml`, `compose.issue189-20261203-234105.yaml` and
`compose.performance-krw.yaml`, in that order. Confirm the effective setup. For the runtime migration of both consumers, see the [CPython 3.14 rollout](python_314_rollout.md).

```bash
set -euo pipefail
umask 077
uname -m
docker compose version
ROOT=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' stock)
PROJECT=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' stock)
FILES=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.config_files"}}' stock)
test "$PROJECT" = usa_stock_finder
test "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.service"}}' stock)" = stock
cd "$ROOT"
IFS=, read -r -a compose_files <<<"$FILES"
base=(docker compose --project-directory "$ROOT" -p "$PROJECT")
for file in "${compose_files[@]}"; do
  test -f "$file"
  base+=(-f "$file")
done
"${base[@]}" config --services | grep -Fx stock
```

Confirm the labels account for every override. Recover original invocation
options such as a custom Compose `--env-file` from private operator records and
add them to `base` if used. Stop if the original effective configuration is
unclear. Set `CHECKER` to the verifier in a trusted checkout of the reviewed
Stage F revision, separate from the production Compose directory if needed.

```bash
read -r -p 'Absolute path to reviewed tools/verify_rollout.py: ' CHECKER
docker inspect -f 'state={{.State.Status}} started={{.State.StartedAt}} finished={{.State.FinishedAt}} user={{.Config.User}}' stock
docker inspect stock | python3 "$CHECKER" --already-live
docker system df
crontab -l
timedatectl show -p Timezone
```

Check the effective cron timezone, including any `CRON_TZ` assignments, and
confirm the scheduler account. The recorded line was
`0 20 * * 1-5 docker start stock` in KST. Use the actual reviewed line in
Phase 3. If the schedule is managed elsewhere, stop and document the equivalent
pause and restore before proceeding. Check the existing web server config and
mounts for the private URL `http://breadpig:8091/latest/`. Independently map
its document root to the effective output directory, including physical
paths and symlinks. Verify that no route serves private inputs, diagnostic
state, backups or preview directories. Confirm the current root and latest
identity and retain existing history. A route mapped directly to an individual
`latest` directory inode may continue serving its old contents after an exchange.
Verify that the server resolves `latest` via its parent on each request.

Use the verifier's mount destinations and source names plus Docker's
`Mounts[].Source` (privately) to resolve the host paths below. For named
volumes use the actual authorized mountpoints. Preserve all nested mounts.
Review free bytes and inodes on every affected filesystem before copying.

```bash
read -r -p 'Absolute host data directory: ' DATA
read -r -p 'Absolute host data/live directory: ' LIVE
read -r -p 'Absolute host report output directory: ' OUTPUT
read -r -p 'Absolute host candidate directory: ' PORTFOLIO
read -r -p 'Absolute host log directory: ' LOGS
for dir in "$DATA" "$LIVE" "$OUTPUT" "$PORTFOLIO" "$LOGS"; do
  test -d "$dir"
  df -h "$dir"
  df -i "$dir"
done
```

Select the successful **merged-main** GHCR run for the approved full revision
after F‑1 is merged. Copy its manifest digest from the build job and record the
run URL. The main workflow publishes amd64 and arm64 and may stage a pull on
the Pi. Staging does not recreate or run the service. Use the immutable digest
and the already staged image. If absent, get approval for pulling that digest
before preview. Use the registry account's normal private login if needed.

```bash
read -r -p 'Approved merged-main full revision: ' REV
read -r -p 'Approved manifest digest (sha256:...): ' DIGEST
[[ $REV =~ ^[0-9a-f]{40}$ && $DIGEST =~ ^sha256:[0-9a-f]{64}$ ]]
IMAGE="ghcr.io/k11tos/usa_stock_finder@$DIGEST"
docker buildx imagetools inspect "$IMAGE"
test "$(docker image inspect -f '{{.Os}}/{{.Architecture}}' "$IMAGE")" = linux/arm64
test "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$IMAGE")" = "$REV"
IMAGE_ID=$(docker image inspect -f '{{.Id}}' "$IMAGE")
docker run --rm --network none --entrypoint python "$IMAGE" -VV
```

Record the ARM64 manifest from the index and the local image ID. Resolve a
missing/mismatched digest, unexpected mount, active job, private-path exposure,
nonzero prior exit or storage shortfall before opening the change window.

## 2. Preview privately and probe the Pi filesystem

Choose a private parent **outside every served root** on the actual output
filesystem, in the same mount topology as the report directory. Confirm with
`findmnt -T` and `stat -c %d`; device numbers alone cannot detect every bind
mount boundary. If no unserved location is available on that filesystem,
mark the probe NOT TESTED and stop before changing publication mode.

Use the service's effective user/group for the tests. An empty `Config.User`
on this image means root. If the service adds supplementary groups, mirror
them with `--group-add`. Arrange ownership of private scratch files for that
identity. Account for user namespace translation and rootless Docker. Do
not widen access on live data to make the probe pass.

```bash
read -r -p 'Private parent on the output filesystem: ' PROBE_PARENT
test "$(stat -c %d "$PROBE_PARENT")" = "$(stat -c %d "$OUTPUT")"
PROBE=$(mktemp -d "$PROBE_PARENT/krw-probe.XXXXXX")
RUN_USER=$(docker inspect -f '{{.Config.User}}' stock)
runtime=(docker run --rm -i --network none --read-only --tmpfs /tmp
         --entrypoint python -e MPLCONFIGDIR=/tmp/matplotlib)
if [[ -n $RUN_USER ]]; then runtime+=(--user "$RUN_USER"); fi
```

```bash
"${runtime[@]}" --mount "type=bind,src=$PROBE,dst=/probe" "$IMAGE" -B - <<'PY'
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from tools.report_publication import _install_directory
from tools.reviewed_csv import writer_lock

import matplotlib
cache = Path(matplotlib.get_cachedir())
assert cache == Path("/tmp/matplotlib")
with TemporaryDirectory(dir=cache):
    pass
with TemporaryDirectory(dir="/probe") as scratch:
    work = Path(scratch)
    old, new = work / "latest", work / "new"
    old.mkdir()
    new.mkdir()
    (old / "old").touch()
    (new / "new").touch()
    _install_directory(new, old)
    assert (old / "new").is_file() and (new / "old").is_file()
    with writer_lock(work / "schedule", "probe", private=True):
        try:
            with writer_lock(work / "schedule", "probe", blocking=False, private=True):
                raise AssertionError("exclusive lock did not contend")
        except BlockingIOError:
            pass
    fd = os.open(work, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
print("PASS: cache, directory exchange, lock contention and directory fsync")
PY
rmdir "$PROBE"
```

Repeat the sidecar lock and directory fsync checks with a private scratch
directory on the actual live-data filesystem if different. Inspect real
ownership and access while the service is idle. Verify the service can read
the candidate CSV and read/write the snapshot and existing sidecars. The
data, report and log directories must support create/replace by the mapped
service identity. Confirm ownership of existing latest and history directories
so the publisher can preserve their access modes. Verify trusted directories
and regular, single-link private files. Diagnostic state and its sidecar,
if present, must be service-owned and mode `0600`. Ledger/calendar may be
`0640` for an authorized read-only group. Treat absent sidecars/state as
expected before first use only if the parent is writable and durable.

```bash
stat -c '%a %u:%g %h %n' "$LIVE" "$OUTPUT" "$OUTPUT/latest" "$LOGS" "$PORTFOLIO/portfolio.csv"
find "$LIVE" -maxdepth 1 \( -name 'broker_equity_snapshots.csv' -o -name 'krw_*' \) \
  -exec stat -c '%F %a %u:%g %h %n' {} +
```

With all writers idle and coordinated, copy the three evidence CSVs into a
new private directory. Create separate output directories for a validated
preview and a diagnostic preview. Use the exact latest selected run ID
and date. If inputs include a newer observation, use it with actual evidence
or expect N/A. An otherwise valid observation more than three KST calendar
days old fails scheduled freshness. Keep the real clock and run identity.

```bash
TRIAL=$(mktemp -d)
mkdir "$TRIAL/live" "$TRIAL/validated" "$TRIAL/diagnostic"
cp -p "$LIVE/"{broker_equity_snapshots,krw_observation_calendar,krw_external_flows}.csv "$TRIAL/live/"
read -r -p 'Persisted KST run ID: ' RUN_ID
read -r -p 'Persisted KST observation date: ' OBS_DATE
preview() {
  "${runtime[@]}" --mount "type=bind,src=$TRIAL/live,dst=/py_app/data/live" \
    --mount "type=bind,src=$TRIAL/$1,dst=/preview" "$IMAGE" -B -m krw_report_runner \
    --run-id "$RUN_ID" --observation-date "$OBS_DATE" \
    --output /preview --benchmarks --publish-latest --history
}
preview validated >"$TRIAL/validated-status.json"
```

For a qualifying, fully covered observation expect exit 0, `validated`,
`current_persisted` and `published`. Compare `report_id`, run ID, KST date and
full fetch timestamp across the status JSON, root/latest/history summaries
and HTML. For a fresh observation and verified calendar, prove missing
coverage fails closed on the trial copy:

```bash
mv "$TRIAL/live/krw_external_flows.csv" "$TRIAL/retained-trial-ledger.csv"
preview diagnostic >"$TRIAL/diagnostic-status.json" || test "$?" -eq 1
mv "$TRIAL/retained-trial-ledger.csv" "$TRIAL/live/krw_external_flows.csv"
python3 - "$TRIAL/diagnostic-status.json" <<'PY'
import json, sys
from pathlib import Path
p = Path(sys.argv[1])
s = json.loads(p.read_text())
assert s["freshness"] == "current_persisted"
assert s["validation"] == "diagnostic" and s["publication"] == "published"
b = json.loads((p.parent / "diagnostic/latest/performance_summary.json").read_text())
assert b["scheduled_report"]["report_id"] == s["report_id"]
assert b["cumulative_return_pct"] is None
PY
```

If no fresh reviewed observation exists, use the historical builder below
on copied inputs and mark the fresh validated preview NOT TESTED. It checks
period-specific evidence/returns and produces no scheduled report identity.
For the exact private inputs and period 2026-10-19 through 2026-12-04, the
reference is 35 observations, 34 verified intervals, TWR about −3.7761% and
MDD about −8.5494%. Mixed-duration volatility N/A is expected.

```bash
"${runtime[@]}" --mount "type=bind,src=$TRIAL/live,dst=/py_app/data/live,readonly" \
  --mount "type=bind,src=$TRIAL/validated,dst=/preview" "$IMAGE" -B -c '
from tools.performance_report import build_report, parse_args
args = parse_args()
args.benchmarks = []
raise SystemExit(build_report(args) is False)
' --data-source broker_krw --start-date 2026-10-19 --end-date 2026-12-04 --output /preview
```

The offline commands skip benchmark fetches. Verify benchmark availability
separately during the approved scheduled run. Report-only is silent even
when diagnostic flags are on.

## 3. Approved maintenance window

Obtain operator approval for the exact digest, configuration, window and
reviewed calendar policy. Pause only the one stock scheduler line. Wait
for any active job to finish. Coordinate with every manual ledger/calendar
and report writer through the end of the recreation gate. Never interrupt an
active strategy run. Do not run extra strategy executions to compensate for
a maintenance window. Pick a window that avoids skipping the normal run.

```bash
read -r -p 'Private backup parent (outside repo and web root): ' BACKUP_PARENT
BACKUP=$(mktemp -d "$BACKUP_PARENT/krw-stage-f.XXXXXX")
crontab -l >"$BACKUP/cron.original"
read -r -p 'Exact reviewed active stock cron line: ' STOCK_CRON
test -n "$STOCK_CRON"
test "$(grep -Fxc -- "$STOCK_CRON" "$BACKUP/cron.original")" -eq 1
STOCK_CRON="$STOCK_CRON" awk '$0 != ENVIRON["STOCK_CRON"]' \
  "$BACKUP/cron.original" >"$BACKUP/cron.paused"
diff -u "$BACKUP/cron.original" "$BACKUP/cron.paused" || test "$?" -eq 1
crontab -l | cmp - "$BACKUP/cron.original"
crontab - <"$BACKUP/cron.paused"
crontab -l | cmp - "$BACKUP/cron.paused"
```

```bash
while [[ $(docker inspect -f '{{.State.Running}}' stock) == true ]]; do sleep 10; done
docker inspect stock >"$BACKUP/stock.before.json"
python3 "$CHECKER" --already-live <"$BACKUP/stock.before.json"
OLD_ID=$(docker inspect -f '{{.Image}}' stock)
ROLLBACK_TAG="stock-rollback:$(date -u +%Y%m%dT%H%M%SZ)"
docker tag "$OLD_ID" "$ROLLBACK_TAG"
docker image save "$ROLLBACK_TAG" | gzip >"$BACKUP/image.tar.gz"
printf '%s\n' "$OLD_ID" >"$BACKUP/image-id"
printf '%s\n' "$ROLLBACK_TAG" >"$BACKUP/image-tag"
cp -p --parents -- "${compose_files[@]}" "$BACKUP/"
```

Privately back up all effective Compose inputs, including interpolation and
service env files, project and override paths, flags and the verified web
server mapping. Include any additional existing persisted state, candidate
and log mounts found in inventory. Keep these backups at restricted access.
If the scheduler, config or effective paths drift from inventory, stop.
Use authorized privileges for reading private files. The following
archives retain numeric ownership, mode and contents; each includes paths
relative to its own source directory.

```bash
for pair in "data:$DATA" "live:$LIVE" "output:$OUTPUT" "portfolio:$PORTFOLIO" "logs:$LOGS"; do
  tar -czf "$BACKUP/${pair%%:*}.tar.gz" -C "${pair#*:}" .
done
for archive in "$BACKUP/"*.tar.gz; do tar -tzf "$archive" >/dev/null; done
(cd "$BACKUP" && sha256sum -- *.tar.gz >archives.sha256 && sha256sum -c archives.sha256)
```

Review a new bounded KST policy (such as through the current month), effective
weekdays and dated exceptions with the owner. Exchange holidays follow the
reviewed collector schedule. A failed scheduled run stays missing. Use the
[calendar policy format](krw_observation_calendar_maintenance.md#policy-format).
Stage the reviewed policy at `$TRIAL/policy.json` and use the same dates and
arguments in both plans. Refresh the private copy from the paused service
before planning. If no update is needed, record the reviewed existing horizon.

```bash
read -r -p 'First calendar KST date: ' CAL_START
read -r -p 'Last calendar KST date: ' CAL_END
cp -p -- "$LIVE/krw_observation_calendar.csv" "$TRIAL/live/"
cal() {
  "${runtime[@]}" --mount "type=bind,src=$1,dst=/work" \
    --mount "type=bind,src=$TRIAL/policy.json,dst=/policy.json,readonly" \
    "$IMAGE" -B -m tools.update_krw_observation_calendar \
    --calendar /work/krw_observation_calendar.csv --policy /policy.json \
    --start "$CAL_START" --end "$CAL_END" "${@:2}"
}
cal "$TRIAL/live"
cal "$TRIAL/live" --apply
cal "$LIVE"
```

Compare planned live additions with the approved copied result and backup.
After explicit approval of the live calendar apply, run `cal "$LIVE" --apply`
and compare the result with the copied calendar. Keep sidecar inodes in place.
No new flow evidence is attested during rollout. A live apply requires the
same owner and lock coordination as private dry runs.

## 4. Approved recreation without starting

Record a fresh data manifest **after** any authorized calendar apply. Confirm
the Compose paths refer to the original project files. Resolve image-provided
environment deltas privately before proceeding. The verifier treats a change
to any effective variable outside the three approved settings as a gate
failure, including base-image environment metadata.

```bash
hash_data() {
  find "$DATA" "$LIVE" "$PORTFOLIO" -type f -print0 |
    sort -zu | xargs -0 -r sha256sum --
}
hash_data >"$BACKUP/data.before.sha256"
OVERRIDE=$(mktemp --suffix=.yaml "$ROOT/compose.stage-f.XXXXXX")
cat >"$OVERRIDE" <<EOF
services:
  stock:
    image: "$IMAGE"
    environment:
      PERFORMANCE_REPORT_KRW_POST_COLLECTION: "true"
      PERFORMANCE_REPORT_KRW_DIAGNOSTICS_ENABLED: "true"
      MPLCONFIGDIR: "/tmp/matplotlib"
EOF
cp -p -- "$OVERRIDE" "$BACKUP/"
```

Review the override privately. Enabling the two flags requires explicit
approval. The no-trade digest will arrive first without embedded metrics.
If already enabled, the existing metrics flag allows a separate validated
metrics message. The operational diagnostic is separate and deduplicated.
The override leaves the source, metrics flag, URL, history setting, benchmarks
and strategy parameters inherited from the current Compose files.

```bash
test "$(docker inspect -f '{{.State.Running}}' stock)" = false
crontab -l | cmp - "$BACKUP/cron.paused"
"${base[@]}" -f "$OVERRIDE" create --no-build --pull never --force-recreate stock
docker inspect stock | python3 "$CHECKER" --already-live \
  --before "$BACKUP/stock.before.json" --image-id "$IMAGE_ID" >"$BACKUP/rollout-check.json"
python3 - "$BACKUP/rollout-check.json" <<'PY'
import json, sys
flags = json.load(open(sys.argv[1], encoding="utf-8"))["flags"]
assert flags["PERFORMANCE_REPORT_KRW_POST_COLLECTION"] == "true"
assert flags["PERFORMANCE_REPORT_KRW_DIAGNOSTICS_ENABLED"] == "true"
assert flags["MPLCONFIGDIR"] == "/tmp/matplotlib"
PY
hash_data | cmp - "$BACKUP/data.before.sha256"
```

PASS requires a new never-started container, same user/command/mounts and
non-allowlisted environment, expected image ID and revision, `restart=no`,
expected permissions and unchanged data. Confirm the effective ordered
Compose file list includes the final override and the server still maps the
existing outputs. Keep the override and use it in subsequent recreations.
Recheck owner/mode and archived history visibility before restoring cron.

## 5. Restore cron and observe the next genuine scheduled run

```bash
crontab -l | cmp - "$BACKUP/cron.paused"
crontab - <"$BACKUP/cron.original"
crontab -l | cmp - "$BACKUP/cron.original"
```

If an unrelated cron edit arrived, reconcile it privately before restoring;
never overwrite it with a stale backup. Observe the next genuine scheduled
execution without manually starting the service. Keep container and scheduler
logs private. Compare `StartedAt`/exit with KST scheduling, verify collector
success and exact persisted run ID and fetch timestamp, and compare the
scheduled report outcome with root, actual HTML at
`http://breadpig:8091/latest/`, and the requested history artifact. Check the
existing daily Telegram destination for its actionable lines or no-trade
digest, and any eligible diagnostic/metrics follow-up. Optional metrics
require validated latest publication. A first missing-coverage diagnostic is
eligible to alert. An existing contiguous backlog can suppress repeats.

A newly collected interval without reviewed flow evidence should publish
dated N/A. A recovered portfolio period requires verified evidence through
the current observation. A failed latest exchange can leave root or history
advanced while latest remains older. Use exact report IDs to detect this.
Missed launches and early exits can bypass diagnostics, so inspect cron and
operational logs even if Telegram is quiet. Delivery can repeat after an
unknown timeout or a crash between send and state commit. An exit code
alone establishes neither publication nor receipt.

### Routine evidence review

Resume at the last reconciled observation. Production already has reviewed
history through 2026-12-04. List only the newly open interval range while its
writers are idle. Follow the [batch review and plan ID procedure](krw_external_flow_maintenance.md)
with the Phase 2 `runtime` array. First use a fresh private copy of the scoped
inputs. Obtain a separate plan from the live target itself before authorizing
apply. Use `--manifest` for reviewed events or incomplete
evidence. Confirm the full exact interval and all account movement coverage
before using `--zero --reviewed`. Apply only after the operator review.

```bash
read -r -p 'First already reconciled KST observation date: ' START
read -r -p 'Latest KST observation date for review: ' END
flows() {
  "${runtime[@]}" --mount "type=bind,src=$1,dst=/work" "$IMAGE" -B \
    -m tools.update_krw_external_flows --snapshots /work/broker_equity_snapshots.csv \
    --calendar /work/krw_observation_calendar.csv --ledger /work/krw_external_flows.csv \
    --start "$START" --end "$END" "${@:2}"
}
cp -p "$LIVE/"{broker_equity_snapshots,krw_observation_calendar,krw_external_flows}.csv "$TRIAL/live/"
flows "$TRIAL/live"
read -r -p 'Opaque reference for completed zero-event review: ' REVIEW
review_args=(--zero --reviewed --review-ref "$REVIEW")
flows "$TRIAL/live" "${review_args[@]}"
read -r -p 'Exact private-copy plan ID: ' PLAN
flows "$TRIAL/live" "${review_args[@]}" --apply --plan-id "$PLAN"
flows "$TRIAL/live" "${review_args[@]}"
```

For an approved live update, obtain and review a **fresh** plan with
`flows "$LIVE" "${review_args[@]}"` after backing up the current ledger.
Confirm the stale-plan protection and keep the lock order (snapshot inode,
calendar sidecar, ledger sidecar). Coordinate with tools that bypass these
locks. After authorized apply, use report-only on copies, or refresh the
actual route in a separately authorized maintenance window by running the
same report-only module with the reviewed live input/output mounts and the
original publish/history settings. Use the exact current run/date and existing
benchmark settings for live publication. For example, if the effective settings
are SPY/IWM, latest on and history on, use the following in the approved
window with other writers idle. Remove `--history` if history is off. Ensure
network access is limited to the approved market-data path. The Python module
uses no broker or Telegram credentials.

```bash
read -r -p 'Exact current persisted KST run ID: ' RUN_ID
read -r -p 'Exact current KST observation date: ' OBS_DATE
report_runtime=(docker run --rm --read-only --tmpfs /tmp --entrypoint python
                -e MPLCONFIGDIR=/tmp/matplotlib)
if [[ -n $RUN_USER ]]; then report_runtime+=(--user "$RUN_USER"); fi
"${report_runtime[@]}" \
  --mount "type=bind,src=$LIVE,dst=/py_app/data/live" \
  --mount "type=bind,src=$OUTPUT,dst=/report" "$IMAGE" -B -m krw_report_runner \
  --run-id "$RUN_ID" --observation-date "$OBS_DATE" --output /report \
  --benchmarks SPY IWM --publish-latest --history
```

A silent report-only recovery will not clear scheduled diagnostic state. The next run can add another unreviewed interval and keep
TWR N/A, making a scheduled recovery alert uncommon. Check the report just
after each completed evidence batch and monitor the genuine scheduled status.
If a change to that behavior is desired, track it separately.

### Rollback

On configuration, permission or publication integrity failure, pause the
stock entry using the Phase 3 compare-and-update commands if cron has already
been restored. Wait for the current run. Archive the newer data, reports and
state privately, including evidence written since the baseline. Keep those
files and sidecars in place. Verify the original Compose sources and flags
against the private backup, including `broker_krw`. Use the saved image ID
and local rollback tag. If needed, verify the saved archive hash before load.

```bash
test "$(docker inspect -f '{{.State.Running}}' stock)" = false
crontab -l | cmp - "$BACKUP/cron.paused"
if ! docker image inspect "$ROLLBACK_TAG" >/dev/null 2>&1; then
  (cd "$BACKUP" && sha256sum -c archives.sha256)
  gzip -dc "$BACKUP/image.tar.gz" | docker image load
fi
test "$(docker image inspect -f '{{.Id}}' "$ROLLBACK_TAG")" = "$OLD_ID"
rollback_file=$(mktemp --suffix=.yaml "$ROOT/compose.rollback.XXXXXX")
printf 'services:\n  stock:\n    image: "%s"\n' "$ROLLBACK_TAG" >"$rollback_file"
"${base[@]}" -f "$rollback_file" create --no-build --pull never --force-recreate stock
docker inspect stock | python3 "$CHECKER" --already-live \
  --before "$BACKUP/stock.before.json" --image-id "$OLD_ID"
```

Confirm that the three approved settings also match the original effective
values, that newer data/history is intact, and that the service remains
never started. Restore cron only after those gates pass. A verified N/A for
a new unreviewed interval is expected and needs evidence review, not an
image rollback. Leave #192 open until the real rollout and scheduled
validation are recorded.
