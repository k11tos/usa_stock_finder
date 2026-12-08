#!/usr/bin/env bash
# Offline synthetic rehearsal. Runs two container identities on the same bind sources.
set -euo pipefail
image=${1:?supply a local test image}
scratch=$(mktemp -d)
uid=23081
gid=23081
common=(--network none --read-only --tmpfs /tmp -e MPLCONFIGDIR=/tmp/mpl)
cleanup() {
  docker run --rm --network none --entrypoint sh \
    --mount "type=bind,src=$scratch,dst=/scratch" "$image" \
    -c 'rm -rf /scratch/data /scratch/backup /scratch/report' >/dev/null
  rmdir "$scratch"
}
trap cleanup EXIT
mkdir "$scratch/data" "$scratch/backup" "$scratch/report"
stock=(--mount "type=bind,src=$scratch/data,dst=/py_app/data"
  --mount "type=bind,src=$scratch/report,dst=/report"
  -e KRW_BROKER_SNAPSHOT_PATH=data/krw/observations/broker_equity_snapshots.csv
  -e KRW_OBSERVATION_CALENDAR_PATH=data/krw/calendar/krw_observation_calendar.csv
  -e KRW_EXTERNAL_FLOW_PATH=data/krw/ledger/krw_external_flows.csv)
identity=$(docker run --rm -i "${common[@]}" "${stock[@]}" \
  --mount "type=bind,src=$scratch/backup,dst=/backup" "$image" -B - <<'PY'
import csv
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from tools.broker_equity import AMOUNT_FIELDS, EXPECTED_SOURCE, HEADERS, KST
from tools.krw_evidence_paths import LEGACY
from tools.krw_twr import CALENDAR_HEADERS, FLOW_HEADERS

def write(path, headers, rows):
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=headers)
        w.writeheader()
        w.writerows(rows)
    path.chmod(0o600)

end = datetime.now(KST).replace(microsecond=0) - timedelta(seconds=2)
dates = [end - timedelta(days=i) for i in (2, 1, 0)]
Path("data/live").mkdir()
Path("/backup").chmod(0o700)
write(LEGACY["snapshots"], HEADERS, [
    dict.fromkeys(AMOUNT_FIELDS, "0") | dict(
        run_id=t.strftime("%Y%m%d_%H%M%S"), run_date=t.date().isoformat(), fetched_at_kst=t.isoformat(),
        total_asset_krw=str(100 + i * 10), source=json.dumps(EXPECTED_SOURCE), valuation_currency="KRW")
    for i, t in enumerate(dates)
])
write(LEGACY["calendar"], CALENDAR_HEADERS, [
    dict(date=t.date().isoformat(), collection="scheduled", verification_status="verified",
         source="test", description="test") for t in dates
])
write(LEGACY["ledger"], FLOW_HEADERS, [
    dict(record_id="verified", interval_start=dates[0].isoformat(), interval_end=dates[1].isoformat(),
         effective_at="", amount_krw="0", currency="KRW", classification="complete", timing="none",
         source="test", description="test", verification_status="verified")
])
for kind in ("calendar", "ledger"):
    LEGACY[kind].with_suffix(".csv.lock").touch(mode=0o600)
report = Path("/report")
report.chmod(0o750)
lock = report / "scheduled-report.lock"
lock.touch(mode=0o600)
os.chown(lock, 23081, 23081)
os.chown(report, 23081, 23081)
print(dates[1].strftime("%Y%m%d_%H%M%S"), dates[1].isoformat(), end.strftime("%Y%m%d_%H%M%S"),
      end.date().isoformat(), end.isoformat())
PY
)
read -r cutover instant latest report_day closing <<< "$identity"
migrate=(--data /py_app/data --backup /backup --service-uid "$uid" --service-gid "$gid"
  --cutover-run "$cutover" --cutover-kst "$instant")
migration() {
  docker run --rm "${common[@]}" "${stock[@]}" \
    --mount "type=bind,src=$scratch/backup,dst=/backup" \
    "$image" -B -m tools.migrate_krw_evidence "${migrate[@]}" "$@"
}
plan=$(migration | python3 -c 'import json,sys; print(json.load(sys.stdin)["plan_id"])')
migration --apply "$plan" --quiesced >/dev/null

management=(--user "$uid:$gid" --cap-drop ALL --security-opt no-new-privileges
  --mount "type=bind,src=$scratch/data/krw/observations,dst=/observations,readonly"
  --mount "type=bind,src=$scratch/data/krw/calendar,dst=/calendar,readonly"
  --mount "type=bind,src=$scratch/data/krw/ledger,dst=/ledger"
  --mount "type=bind,src=$scratch/report,dst=/report")
stock_stat=$(docker run --rm "${common[@]}" "${stock[@]}" --entrypoint stat "$image" -c '%d:%i' \
  /py_app/data/krw/observations/broker_equity_snapshots.csv \
  /py_app/data/krw/calendar/krw_observation_calendar.csv.lock \
  /py_app/data/krw/ledger/krw_external_flows.csv.lock /report/scheduled-report.lock)
management_stat() {
  docker run --rm "${common[@]}" "${management[@]}" --entrypoint stat "$image" -c '%d:%i' \
    /observations/broker_equity_snapshots.csv /calendar/krw_observation_calendar.csv.lock \
    /ledger/krw_external_flows.csv.lock /report/scheduled-report.lock
}
test "$stock_stat" = "$(management_stat)"
docker run --rm "${common[@]}" "${stock[@]}" \
  -e PERFORMANCE_REPORT_KRW_FLOW_POLICY=operator_managed_v1 \
  -e "KRW_FLOW_CUTOVER_RUN=$cutover" -e "KRW_FLOW_CUTOVER_KST=$instant" \
  "$image" -B -m krw_report_runner --run-id "$latest" --observation-date "$report_day" \
  --output /report --publish-latest --history --benchmarks
# Separate processes exercise CSV replacement, root -> non-root publication and restart.
docker run --rm -i "${common[@]}" "${management[@]}" \
  -e "CUTOVER=$cutover" -e "OPENING=$instant" -e "CLOSING=$closing" "$image" -B - <<'PY'
import os
from pathlib import Path
from tools.krw_flow_evidence import FlowChange
from tools.krw_flow_register import FlowRegister, RegisterPaths
from tools.krw_twr import OperatorFlowPolicy

paths = RegisterPaths(Path("/observations/broker_equity_snapshots.csv"),
                      Path("/calendar/krw_observation_calendar.csv"),
                      Path("/ledger/krw_external_flows.csv"), Path("/report"))
register = FlowRegister(paths, OperatorFlowPolicy(os.environ["CUTOVER"], os.environ["OPENING"]),
                        read_only_calendar=True)
assert not os.access(paths.snapshots, os.W_OK) and not os.access(paths.calendar, os.W_OK)
assert not Path("/py_app/data/live").exists()
before = paths.ledger.stat().st_ino
for action, change in (
    ("add", {"classification": "deposit", "amount_krw": "5", "effective_at": os.environ["CLOSING"],
             "interval_start": os.environ["OPENING"], "interval_end": os.environ["CLOSING"],
             "timing": "end", "boundary_order": "before_closing", "source": "synthetic",
             "description": "synthetic", "verification_status": "verified"}),
    ("edit", {"classification": "deposit", "amount_krw": "6", "effective_at": os.environ["CLOSING"],
              "interval_start": os.environ["OPENING"], "interval_end": os.environ["CLOSING"],
              "timing": "end", "boundary_order": "before_closing", "source": "synthetic",
              "description": "synthetic", "verification_status": "verified"}),
    ("delete", {}),
):
    request = FlowChange(action=action, request_id=action, record_id="trial",
                         correction_reason="synthetic rehearsal",
                         boundary_order=change.pop("boundary_order", None), event=change or None)
    result = register.apply(request, register.preview(request)["plan_id"])
    assert result["report"]["generation_status"] == "published", result
assert paths.ledger.stat().st_ino != before
assert not paths.ledger.stat().st_mode & 0o077
PY
test "$stock_stat" = "$(management_stat)"
docker run --rm "${common[@]}" "${management[@]}" --entrypoint sh "$image" -ec '
  test -r /report/latest/index.html
  test -f /ledger/krw_external_flows.csv.operator-v1/revision-00000000000000000003.json
'
if migration --apply "$plan" --quiesced >/dev/null 2>&1; then
  echo "Old migration plan accepted after canonical ledger updates" >&2
  exit 1
fi
echo "Dedicated directory mounts and audited publication rehearsal passed."
