#!/usr/bin/env bash
# Offline synthetic rehearsal. Runs two container identities on the same bind sources.
set -euo pipefail
image=${1:?supply a local stock test image}
manager=${2:-$image}
lock_holder=
web_service=
scratch=$(mktemp -d)
uid=23081
gid=23081
common=(--network none --read-only --tmpfs /tmp -e MPLCONFIGDIR=/tmp/mpl)
cleanup() {
  if [[ -n "$lock_holder" ]]; then docker rm -f "$lock_holder" >/dev/null 2>&1 || true; fi
  if [[ -n "$web_service" ]]; then docker rm -f "$web_service" >/dev/null 2>&1 || true; fi
  docker run --rm --network none --entrypoint sh \
    --mount "type=bind,src=$scratch,dst=/scratch" "$image" \
    -c 'rm -rf /scratch/data /scratch/backup /scratch/report /scratch/socket /scratch/credential' >/dev/null
  rmdir "$scratch"
}
trap cleanup EXIT
mkdir "$scratch/data" "$scratch/backup" "$scratch/report" "$scratch/socket" "$scratch/credential"
stock=(--mount "type=bind,src=$scratch/data,dst=/py_app/data"
  --mount "type=bind,src=$scratch/report,dst=/report"
  -e KRW_BROKER_SNAPSHOT_PATH=data/krw/observations/broker_equity_snapshots.csv
  -e KRW_OBSERVATION_CALENDAR_PATH=data/krw/calendar/krw_observation_calendar.csv
  -e KRW_EXTERNAL_FLOW_PATH=data/krw/ledger/krw_external_flows.csv)
identity=$(docker run --rm -i "${common[@]}" "${stock[@]}" \
  --mount "type=bind,src=$scratch/backup,dst=/backup" \
  --mount "type=bind,src=$scratch/socket,dst=/socket" \
  --mount "type=bind,src=$scratch/credential,dst=/credential" "$image" -B - <<'PY'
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

socket_dir = Path("/socket")
socket_dir.chmod(0o750)
os.chown(socket_dir, 23081, 23081)
credential = Path("/credential/password")
credential.write_text("synthetic-credential-for-offline-smoke", encoding="ascii")
credential.chmod(0o600)
os.chown(credential, 23081, 23081)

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
  docker run --rm "${common[@]}" "${management[@]}" --entrypoint stat "$manager" -c '%d:%i' \
    /observations/broker_equity_snapshots.csv /calendar/krw_observation_calendar.csv.lock \
    /ledger/krw_external_flows.csv.lock /report/scheduled-report.lock
}
test "$stock_stat" = "$(management_stat)"
docker run --rm "${common[@]}" "${stock[@]}" \
  -e PERFORMANCE_REPORT_KRW_FLOW_POLICY=operator_managed_v1 \
  -e "KRW_FLOW_CUTOVER_RUN=$cutover" -e "KRW_FLOW_CUTOVER_KST=$instant" \
  "$image" -B -m krw_report_runner --run-id "$latest" --observation-date "$report_day" \
  --output /report --publish-latest --history --benchmarks
# Hold the same POSIX sidecar in the stock runtime while management tries to acquire it.
lock_holder=$(docker run -d "${common[@]}" "${stock[@]}" "$image" -B -c '
from pathlib import Path
from time import monotonic, sleep
from tools.reviewed_csv import writer_lock

output = Path("/report")
with writer_lock(Path("/py_app/data/krw/ledger/krw_external_flows.csv"), "Ledger", create=False):
    (output / ".parity-lock-ready").touch()
    deadline = monotonic() + 45
    while not (output / ".parity-lock-release").exists():
        if monotonic() > deadline:
            raise AssertionError("Management never tested the held lock")
        sleep(0.1)
')
docker run --rm -i "${common[@]}" "${management[@]}" "$manager" -B - <<'PY'
from pathlib import Path
from time import monotonic, sleep
from tools.reviewed_csv import writer_lock

output = Path("/report")
deadline = monotonic() + 20
while not (output / ".parity-lock-ready").exists():
    if monotonic() > deadline:
        raise AssertionError("Stock never acquired the ledger sidecar")
    sleep(0.1)
try:
    with writer_lock(Path("/ledger/krw_external_flows.csv"), "Ledger", blocking=False, create=False):
        raise AssertionError("Management acquired the stock runtime's held sidecar")
except BlockingIOError:
    pass
finally:
    (output / ".parity-lock-release").touch()
PY
test "$(docker wait "$lock_holder")" = 0
docker rm "$lock_holder" >/dev/null
lock_holder=

# Separate processes exercise CSV replacement, root -> non-root publication and restart.
docker run --rm -i "${common[@]}" "${management[@]}" \
  -e "CUTOVER=$cutover" -e "OPENING=$instant" -e "CLOSING=$closing" "$manager" -B - <<'PY'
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
docker run --rm "${common[@]}" "${management[@]}" --entrypoint sh "$manager" -ec '
  test -r /report/latest/index.html
  test -f /ledger/krw_external_flows.csv.operator-v1/revision-00000000000000000003.json
'
# Reopen the manager's journal from the stock image under the same mounted paths.
docker run --rm -i "${common[@]}" "${management[@]}" \
  -e "CUTOVER=$cutover" -e "OPENING=$instant" "$image" -B - <<'PY'
import os
from pathlib import Path
from tools.krw_flow_register import FlowRegister, RegisterPaths
from tools.krw_twr import OperatorFlowPolicy

register = FlowRegister(
    RegisterPaths(Path("/observations/broker_equity_snapshots.csv"),
                  Path("/calendar/krw_observation_calendar.csv"),
                  Path("/ledger/krw_external_flows.csv"), Path("/report")),
    OperatorFlowPolicy(os.environ["CUTOVER"], os.environ["OPENING"]),
    read_only_calendar=True,
)
state = register.list()
assert state["initialized"]
assert [record["record_id"] for record in state["records"]] == ["verified"]
assert state["report"]["report_id"]
PY

# Probe the isolated service using the Host and Origin forwarded by an HTTPS proxy.
web_service=$(docker run -d "${common[@]}" "${management[@]}" \
  --mount "type=bind,src=$scratch/socket,dst=/socket" \
  --mount "type=bind,src=$scratch/credential/password,dst=/run/krw-flow-password,readonly" \
  "$manager" -B -m tools.krw_flow_web --socket /socket/flows.sock --password-file /run/krw-flow-password \
  --snapshots /observations/broker_equity_snapshots.csv --calendar /calendar/krw_observation_calendar.csv \
  --ledger /ledger/krw_external_flows.csv --output /report --origin https://flows.test \
  --report-url https://reports.test/latest/ --effective-from-run-id "$cutover" --effective-from-kst "$instant")
docker run --rm -i "${common[@]}" \
  --mount "type=bind,src=$scratch/socket,dst=/socket,readonly" \
  --mount "type=bind,src=$scratch/credential/password,dst=/run/krw-flow-password,readonly" \
  "$image" -B - <<'PY'
import base64
import http.client
import socket
from pathlib import Path
from time import monotonic, sleep

class ProxyConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        self.sock.connect("/socket/flows.sock")

deadline = monotonic() + 20
while not Path("/socket/flows.sock").is_socket():
    if monotonic() > deadline:
        raise AssertionError("Management never published its socket")
    sleep(0.1)
password = Path("/run/krw-flow-password").read_bytes()
auth = "Basic " + base64.b64encode(b"operator:" + password).decode("ascii")
for method, path, headers, expected in (
    ("GET", "/", {}, 401),
    ("GET", "/", {"Authorization": auth}, 200),
    ("GET", "/style.css", {"Authorization": auth}, 200),
    ("POST", "/preview", {"Authorization": auth, "Origin": "https://other.test"}, 403),
):
    conn = ProxyConnection("flows.test")
    try:
        conn.request(method, path, headers=headers)
        response = conn.getresponse()
        assert response.status == expected, (method, path, response.status)
        body = response.read()
        if path == "/" and expected == 200:
            assert b"https://reports.test/latest/" in body
    finally:
        conn.close()
PY

if migration --apply "$plan" --quiesced >/dev/null 2>&1; then
  echo "Old migration plan accepted after canonical ledger updates" >&2
  exit 1
fi
echo "Dedicated directory mounts and audited publication rehearsal passed."
