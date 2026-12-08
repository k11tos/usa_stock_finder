# Dedicated KRW evidence on the Pi

[Issue #201, Step 6A](https://github.com/k11tos/usa_stock_finder/issues/201#issuecomment-7510353242)

Stock retains its writable `/py_app/data` parent bind. Relative paths are
resolved from the process working directory. The rollout checker accepts the
listed dedicated paths relative to `/py_app` or as absolute paths under it.

| Input | Environment variable | Legacy default | Dedicated path |
| --- | --- | --- | --- |
| Broker KRW observations | `KRW_BROKER_SNAPSHOT_PATH` | `data/live/broker_equity_snapshots.csv` | `data/krw/observations/broker_equity_snapshots.csv` |
| Reviewed calendar | `KRW_OBSERVATION_CALENDAR_PATH` | `data/live/krw_observation_calendar.csv` | `data/krw/calendar/krw_observation_calendar.csv` |
| External-flow ledger | `KRW_EXTERNAL_FLOW_PATH` | `data/live/krw_external_flows.csv` | `data/krw/ledger/krw_external_flows.csv` |

Explicit CLI inputs take precedence. The direct performance report accepts
`--krw-snapshots`, `--krw-observation-calendar` and `--krw-external-flows`.
Its existing `--snapshots` is the legacy USD input. The flow and calendar
maintenance tools, operator CLI and web service accept their existing explicit
arguments or the corresponding setting. Stock and the scheduled runner use
the environment. Use explicit paths for trials. A configured file error
leaves evidence unavailable. The collector requires the configured snapshot
to exist before collection and appends to its inode. Symlinks, traversal and
evidence under served report roots are rejected. Keep one canonical path per
input. Account snapshots, trade signals, legacy USD and diagnostics retain
their existing locations.

## F2 inventory, privacy and rehearsal

Start with the [Stage F inventory](krw_rollout_readiness.md#1-inventory-the-existing-service).
Use that inventory to populate `DATA`, `LIVE`, `OUTPUT`, `IMAGE`, `IMAGE_ID`,
`CHECKER` and the ordered `base` Bash array. The checker must run from the
reviewed checkout with its sibling path resolver available. Check the full
OCI revision and ARM64 architecture against the approved digest. Record the
effective stock UID, command, restart policy, clock, scheduler and mounts.
Use a mode-0700 private `BACKUP` for records.

```bash
docker inspect stock | python3 "$CHECKER" --already-live
docker inspect -f '{{range .Mounts}}{{println .Source .Destination .RW}}{{end}}' stock
sudo stat -c '%d:%i %a %u:%g %n' "$LIVE" \
  "$LIVE"/{broker_equity_snapshots.csv,krw_observation_calendar.csv{,.lock},krw_external_flows.csv{,.lock}}
sudo find "$LIVE" -maxdepth 2 -name 'krw_external_flows.csv.operator-v1' -ls
sudo stat -c '%d:%i %a %u:%g %n' "$OUTPUT" "$OUTPUT/scheduled-report.lock"
df -h "$DATA" "$OUTPUT"
```

Trace port 8091 to the running nginx configuration with `nginx -T` on the
host or in the actual nginx container. Check the `root` or `alias`, document
root bind and nginx effective numeric identity against `OUTPUT`. Confirm the
nginx read-only mount is the parent directory, so a request for `latest/`
follows a directory exchange. Test this on a disposable copy via the same
route and verify the newly served synthetic report ID. Confirm the served
tree contains only intended report files and excludes private evidence,
audit, credentials and backups.

```bash
sudo ss -4ltnp '( sport = :8091 )'
sudo ss -6ltnp '( sport = :8091 )'
docker port "$NGINX_CONTAINER"
tailscale status
sudo nft list ruleset >"$BACKUP/nft.private.txt"
sudo iptables-save >"$BACKUP/iptables.private.txt"
sudo ip6tables-save >"$BACKUP/ip6tables.private.txt"
```

Inspect Docker filtering and forwarding for both address families, including
NAT and `DOCKER-USER` where applicable. A wildcard listener or a missing
UFW rule establishes neither access nor privacy. Test the existing URL
from approved Tailscale and LAN clients and the known IPv4/IPv6 endpoint
from an operator-controlled client outside those ACLs. Record response
status or connection outcome privately. If changes are needed, prefer
binding nginx to its existing private address. Where preserving the URL
requires multiple addresses, review explicit private bindings and ACLs.
Changes in `home_service` or the host firewall are separate operator
prerequisites. The management route requires private HTTPS, authentication
and existing Origin/CSRF protection.

Run the [offline mount smoke](../tests/krw_evidence_mount_smoke.sh) as
`bash tests/krw_evidence_mount_smoke.sh "$IMAGE"` in a disposable Docker
context. On the Pi, repeat on scratch with the exact ARM64 image and a
representative private copy. No network, collector, strategy, notifications
or live mutation. Measure an idle sample, one scheduled **report-only** run,
then a report-only run concurrent with private management reads and one
confirmed mutation on the copy. Use `--benchmarks` with no symbols for the
scheduled runner. Use a separate reviewed HTTPS test route for management
latency, then check access after service restart.

Measure elapsed generation time, peak RSS with `/usr/bin/time -v` if
available, and cgroup v2 `memory.peak` / `memory.events` before the
scratch containers exit. Record periodic `docker stats --no-stream` as
samples where peak accounting is unavailable. Capture host `MemAvailable`
and swap-in/out with `vmstat 1 180`, `/proc/meminfo`, scratch container
`State.OOMKilled` and `du -sh "$TRIAL_OUTPUT"/{index.html,latest,history}`.
Use an approved time budget, for example 180 seconds per phase, and stop
the scratch containers on timeout, loss of responsive service, sustained
swap-out, OOM, lock failure or report identity mismatch. Confirm host
recovery. Record PASS/FAIL/NOT TESTED separately for topology, runtime
identity/access, reachability and Pi resources. The earlier idle sample
leaves the peak-memory gate untested. Keep F3–F6 on hold until F2 is
resolved and the operator approves the applicable changes.

## F3 approved migration and recovery

Resolve the exact selected cutover using the
[offline observation check](krw_operator_rollout.md#f3--quiesce-back-up-and-approve-the-cutover).
Use the reviewed run ID and exact KST fetch instant. Pause the reviewed
cron entry using `crontab -e` with vi. Wait for stock, any administration
service, all manual writers and both report publishers. Keep them quiesced
until approved recreation. The `--quiesced` flag records this host
attestation. Take the [private rollback backup](krw_rollout_readiness.md#3-approved-maintenance-window)
with data, sidecars, report output, image, original and paused cron,
effective inspect and all Compose/env inputs. Keep it outside the data and
served roots. Use identical mounts for migration preview and apply.

```bash
umask 077
test "$(docker inspect -f '{{.State.Running}}' stock)" = false
crontab -l | cmp - "$BACKUP/cron.paused"
mkdir -m 0700 "$BACKUP/evidence-layout"
sudo chown 0:0 "$BACKUP/evidence-layout"
# Example IDs. Confirm the host's approved dedicated service identity.
KRW_FLOW_UID=23081
KRW_FLOW_GID=23081
getent passwd "$KRW_FLOW_UID"
getent group "$KRW_FLOW_GID"
migration() {
  docker run --rm --network none --read-only --user 0:0 --tmpfs /tmp \
    --mount "type=bind,src=$DATA,dst=/py_app/data" \
    --mount "type=bind,src=$BACKUP/evidence-layout,dst=/backup" \
    "$IMAGE" -B -m tools.migrate_krw_evidence --data /py_app/data --backup /backup \
    --service-uid "$KRW_FLOW_UID" --service-gid "$KRW_FLOW_GID" \
    --cutover-run "$KRW_FLOW_CUTOVER_RUN" --cutover-kst "$KRW_FLOW_CUTOVER_KST" "$@"
}
migration >"$BACKUP/layout.preview.json"
plan=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["plan_id"])' <"$BACKUP/layout.preview.json")
# After approval, recheck quiescence before applying.
crontab -l | cmp - "$BACKUP/cron.paused"
test "$(docker inspect -f '{{.State.Running}}' stock)" = false
migration --quiesced --apply "$plan" >"$BACKUP/layout.applied.json"
```

The dry run hashes the three inputs and their two existing stable sidecars,
checks filesystem topology, modes and space, and validates the strict
historical prefix through the approved anchor. Apply durably saves the
original bytes and plan, stages a private tree, rechecks source identity,
and installs the complete tree with an atomic no-replace directory rename.
Rerun the identical plan after interruption only under quiescence and
after checking source and backup hashes. If destination data differ or the
backup is inconsistent, retain all copies and re-inventory. Abandoned
private `.krw-layout-*` or `.krw-backup-*` staging can be archived after
verifying it is unused. After activation, the legacy copies are archives.
Any existing journal blocks migration. Retain its bytes with the original
ledger, recover a pending intent using the original policy and exact paths,
and obtain a reviewed audited path-binding migration for settled history.

```bash
sudo sha256sum "$LIVE/broker_equity_snapshots.csv" "$DATA/krw/observations/broker_equity_snapshots.csv"
sudo sha256sum "$LIVE/krw_observation_calendar.csv" "$DATA/krw/calendar/krw_observation_calendar.csv"
sudo sha256sum "$LIVE/krw_external_flows.csv" "$DATA/krw/ledger/krw_external_flows.csv"
sudo find "$DATA/krw" -maxdepth 2 -exec stat -c '%d:%i %a %u:%g %n' {} +
```

Compare strict and operator report curves and summaries before/after on
copies, using the same selection, exact cutover and report as-of inputs.
Ignore generated IDs and compare observation identity, TWR, provenance and
evidence revision. Use the offline historical report on copies outside
the scheduled runner's freshness window.

| Resource | Numeric owner and group | Mode |
| --- | --- | --- |
| `krw`, observation and calendar directories | `0:<service GID>` | 0750 |
| Snapshot, calendar and calendar lock | `0:<service GID>` | 0640 |
| Ledger and audit directories | `<service UID>:<service GID>` | 0700 |
| Ledger, ledger lock, audit files and publication lock | `<service UID>:<service GID>` | 0600 |

Provision the existing shared report directory while both publishers are
quiesced. Back up existing ownership and files, confirm mounts and
symlink checks, and confirm the static reader's mapped UID/GID can
traverse the report root via the reviewed private group. Preserve the
existing report URL. Follow the [management guide](krw_flow_management_web.md#hosting-and-access)
for the distinct socket and credential.

```bash
sudo find "$OUTPUT" -xdev -type l -print
sudo chown "$KRW_FLOW_UID:$KRW_FLOW_GID" "$OUTPUT"
sudo chmod 0750 "$OUTPUT"
if sudo test -e "$OUTPUT/scheduled-report.lock"; then
  sudo chown "$KRW_FLOW_UID:$KRW_FLOW_GID" "$OUTPUT/scheduled-report.lock"
  sudo chmod 0600 "$OUTPUT/scheduled-report.lock"
else
  sudo install -o "$KRW_FLOW_UID" -g "$KRW_FLOW_GID" -m 0600 /dev/null "$OUTPUT/scheduled-report.lock"
fi
for child in charts latest history; do
  if sudo test -d "$OUTPUT/$child"; then
    sudo chown -R --no-dereference "$KRW_FLOW_UID:$KRW_FLOW_GID" "$OUTPUT/$child"
  fi
done
```

The root scheduled publisher gives new report bundles to the report
directory owner so the non-root publisher can reclaim replaced bundles.
Stock and management use the same lock order (report, snapshot, calendar,
ledger) and stable locks. Use the non-root service UID and the management
mount targets for manual register commands and recovery, with
`--read-only-calendar`. Restore reviewed sidecars under quiescence if
they go missing. Dedicated stock writers require provisioned sidecars
and existing evidence before replacing calendar or ledger. On actual binds compare `stat -c '%d:%i %a %u:%g'`
for the snapshot, calendar and ledger sidecars and report lock in both
namespaces. Check the existing report lock inode across ownership setup.
Check access with the actual runtime UIDs after calendar and ledger CSV
replacement, report publication and service restart. Any root-owned
replacement that the non-root publisher cannot access blocks the gate.
The management mounts are dedicated observation and calendar directories
read-only, ledger and report directories writable, and isolated socket
and credential. Confirm read-only rootfs, network none, cap-drop ALL and
no-new-privileges with the effective configuration.

## F4 approved no-start recreation

Create a layout-only override with `vi "$LAYOUT_OVERRIDE"`. Inherit the
original Compose file order and environment-file arguments. Keep strict
policy and pin the separately approved digest.

```yaml
services:
  stock:
    image: "ghcr.io/k11tos/usa_stock_finder@sha256:<approved-manifest-digest>"
    environment:
      KRW_BROKER_SNAPSHOT_PATH: "data/krw/observations/broker_equity_snapshots.csv"
      KRW_OBSERVATION_CALENDAR_PATH: "data/krw/calendar/krw_observation_calendar.csv"
      KRW_EXTERNAL_FLOW_PATH: "data/krw/ledger/krw_external_flows.csv"
```

```bash
crontab -l | cmp - "$BACKUP/cron.paused"
test "$(docker inspect -f '{{.State.Running}}' stock)" = false
"${base[@]}" -f "$LAYOUT_OVERRIDE" create --no-build --pull never --force-recreate stock
docker inspect stock >"$BACKUP/stock.layout.json"
python3 "$CHECKER" --already-live --dedicated-layout \
  --before "$BACKUP/stock.before.json" --image-id "$IMAGE_ID" <"$BACKUP/stock.layout.json"
```

Policy and management each require separate approval. F4 policy activation
compares against the strict-layout inspect with `--dedicated-layout
--operator-managed` and keeps the layout override. F5 supplies a matching
management inspect via `--management` and uses the directories
`$DATA/krw/observations`, `$DATA/krw/calendar`, `$DATA/krw/ledger` and
`$OUTPUT` with the existing management mount targets. Repeat effective bind,
device/inode, access and publication checks on copies before enabling access.

## Roll back with current evidence

Quiesce the writers and remove management access. Take a **new** private
checksummed backup of the current dedicated trees, ledger with the full
journal, diagnostics and reports, Compose, image details and cron. Prefer
strict policy on the current image and layout. Recreate from the same
layout override with the approved strict settings, confirm no start,
verify strict calculations on copies and verify the report URL before
resuming cron. Preserve the original rollback archive separately.

An older image with hardcoded paths cannot read current dedicated evidence
from the legacy archive. Reverse migration requires separate approval and
offline proof that it preserves every newer snapshot, calendar edit,
ledger revision and journal binding. If an older image cannot read that
state safely, retain the compatible image and strict policy. Never restore
an old CSV or journal over newer canonical evidence.
