"""Operational guards use synthetic inspect records; no Docker or account I/O."""

import json
from copy import deepcopy

import pytest

from tools.verify_rollout import covering_mount, main, review_container


def container():
    return {
        "Config": {"WorkingDir": "/py_app", "Env": ["ki_app_key=private", "TELEGRAM_BOT_TOKEN=private"]},
        "State": {"Status": "exited", "ExitCode": 0, "Running": False}, "Image": "sha256:test",
        "HostConfig": {"RestartPolicy": {"Name": "no"}},
        "Mounts": [{"Destination": path, "Type": "bind", "RW": True}
                   for path in ["/py_app/data", "/py_app/outputs", "/py_app/portfolio"]],
    }


def test_stopped_container_defaults_and_no_credentials():
    facts, errors = review_container(container())
    assert not errors
    assert facts["flags"]["PERFORMANCE_KRW_SNAPSHOT_ENABLED"] == "false"
    assert facts["flags"]["PERFORMANCE_REPORT_ENABLED"] == "false"
    assert facts["flags"]["PERFORMANCE_REPORT_DATA_SOURCE"] == "legacy_usd"
    assert "private" not in json.dumps(facts)


@pytest.mark.parametrize("mount", [None, {"Type": "tmpfs", "RW": True}, {"Type": "bind", "RW": False}])
def test_unpersisted_or_shadowed_snapshot_fails(mount):
    value = container()
    if mount is None:
        value["Mounts"] = []
    else:
        value["Mounts"].append({"Destination": "/py_app/data/live", **mount})
    assert review_container(value)[1]


@pytest.mark.parametrize("status,exit_code,running", [("running", 0, True), ("exited", 1, False),
                                                       ("restarting", 0, True)])
def test_active_or_failed_container_fails(status, exit_code, running):
    value = container()
    value["State"] = {"Status": status, "ExitCode": exit_code, "Running": running}
    assert review_container(value)[1]


def test_named_volume_and_created_container_supported():
    value = container()
    value["State"]["Status"] = "created"
    for mount in value["Mounts"]:
        mount["Type"] = "volume"
    assert not review_container(value)[1]


@pytest.mark.parametrize("env", ["PERFORMANCE_REPORT_OUTPUT_DIR=/other",
                                "PERFORMANCE_REPORT_OUTPUT_DIR=data/live",
                                "PERFORMANCE_REPORT_DATA_SOURCE=unknown",
                                "PERFORMANCE_REPORT_ENABLED=typo"])
def test_invalid_report_config_fails(env):
    value = container()
    value["Config"]["Env"].append(env)
    assert review_container(value)[1]


def test_image_code_shadow_and_restart_policy_fail():
    value = container()
    value["Mounts"].append({"Destination": "/py_app/tools", "Type": "bind", "RW": True})
    value["HostConfig"]["RestartPolicy"]["Name"] = "always"
    assert len(review_container(value)[1]) >= 2


def test_missing_candidate_mount_fails():
    value = container()
    value["Mounts"] = value["Mounts"][:2]
    assert review_container(value)[1]


@pytest.mark.parametrize("path", ["config.py", "stock_analysis.py", "sell_signals.py"])
@pytest.mark.parametrize("kind,writable", [("bind", True), ("bind", False),
                                          ("volume", True), ("volume", False), ("tmpfs", True)])
def test_unlisted_runtime_file_mount_rejected(path, kind, writable):
    value = container()
    value["Mounts"].append({"Destination": "/py_app/" + path, "Type": kind, "RW": writable})
    assert any("Runtime mount hides image code" in error for error in review_container(value)[1])


@pytest.mark.parametrize("destination", [
    "/", "/py_app", "/py_app/", "/py_app///", "//py_app//", "/py_app/outputs/..",
    "/py_app/tools", "/py_app/tools/", "/py_app/logging_config", "/py_app/__pycache__",
    "/py_app/new_runtime_package", "/py_app/data/../config.py", "/py_app/token.dat",
    "/py_app/data-old", "/py_app/outputs-old/report", "/py_app/portfolio.csv", "/py_app/logs-old",
])
def test_unapproved_mounts_rejected_even_with_valid_state_mounts(destination):
    value = container()
    value["Mounts"].append({"Destination": destination, "Type": "bind", "RW": True})
    assert any("Runtime mount hides image code" in error for error in review_container(value)[1])


@pytest.mark.parametrize("kind", ["bind", "volume"])
@pytest.mark.parametrize("suffix", ["", "/", "///"])
def test_reviewed_state_mounts_accepted(kind, suffix):
    value = container()
    value["Mounts"].append({"Destination": "/py_app/logs", "Type": kind, "RW": True})
    for mount in value["Mounts"]:
        mount.update(Type=kind, Destination=mount["Destination"] + suffix)
    assert not review_container(value)[1]


@pytest.mark.parametrize("kind,writable", [("bind", True), ("volume", True),
                                          ("bind", False), ("volume", False), ("tmpfs", True)])
def test_nested_snapshot_mount_keeps_deepest_persistence_check(kind, writable):
    value = container()
    # A parent's trailing separators must not outrank a deeper destination.
    value["Mounts"][0]["Destination"] += "/" * 60
    value["Mounts"].append({"Destination": "/py_app/data/live/", "Type": kind, "RW": writable})
    facts, errors = review_container(value)
    persistent = kind in {"bind", "volume"} and writable
    assert facts["persistence"]["/py_app/data"]["persistent_writable"]
    for filename in ("broker_equity_snapshots.csv", "krw_external_flows.csv"):
        assert facts["persistence"]["/py_app/data/live/" + filename]["persistent_writable"] is persistent
    assert bool(errors) is not persistent


def test_nested_readonly_candidate_file_mount_accepted():
    value = container()
    value["Mounts"][-1] = {"Destination": "/py_app/portfolio/portfolio.csv", "Type": "bind", "RW": False}
    assert not review_container(value)[1]


@pytest.mark.parametrize("output,destination", [
    ("outputs/custom/performance", None),
    ("/py_app/outputs/custom/performance/", "/py_app/outputs/custom/"),
    ("/reports/performance", "/reports/"),
    ("../reports/performance", "/reports"),
    ("/py_app-backup/reports", "/py_app-backup"),
])
def test_safe_custom_output_supported(output, destination):
    value = container()
    value["Config"]["Env"].append("PERFORMANCE_REPORT_OUTPUT_DIR=" + output)
    if destination:
        value["Mounts"].append({"Destination": destination, "Type": "volume", "RW": True})
    assert not review_container(value)[1]


@pytest.mark.parametrize("output", [
    "/py_app/config.py", "/py_app/tools", "/py_app/reports", "/py_app/outputs-old",
    "/py_app/outputs/../stock_analysis.py", "/py_app", "/",
])
def test_custom_output_cannot_exempt_unapproved_mount(output):
    value = container()
    value["Config"]["Env"].append("PERFORMANCE_REPORT_OUTPUT_DIR=" + output)
    value["Mounts"].append({"Destination": output, "Type": "volume", "RW": True})
    assert any("Runtime mount hides image code" in error for error in review_container(value)[1])


@pytest.mark.parametrize("path,destination,covered", [
    ("/py_app/data/live/file.csv", "/py_app/data/", True),
    ("/py_app/data", "/py_app/data///", True),
    ("/py_app/data/live/file.csv", "//py_app//data/./live/", True),
    ("/py_app/config.py", "/", True),
    ("/py_app/data", "/py_app/dat", False),
    ("/py_app/data-old/file.csv", "/py_app/data", False),
    ("/py_app/outputs-old/report", "/py_app/outputs", False),
    ("/py_app/portfolio/portfolio.csv", "/py_app/portfolio/portfolio.csv-old", False),
    ("/py_app/data", "/py_app/data/live", False),
])
def test_covering_mount_path_boundaries(path, destination, covered):
    mount = {"Destination": destination}
    assert covering_mount(path, [mount]) == (mount if covered else None)


@pytest.mark.parametrize("path,index", [("data", 0), ("outputs", 1), ("portfolio", 2)])
def test_similarly_named_mount_cannot_supply_required_persistence(path, index):
    value = container()
    value["Mounts"][index]["Destination"] = "/py_app/" + path + "-old"
    errors = review_container(value)[1]
    assert any("Missing writable" in error or "Candidate input requires" in error for error in errors)


@pytest.mark.parametrize("destination", ["/py_app/config.py", "/py_app/", "/py_app/reports"])
def test_rejected_mount_cli_is_read_only_and_sanitized(destination, monkeypatch, capsys):
    import io

    value = container()
    value["Config"]["Env"] += ["ki_app_secret_key=private", "account_number=private",
                               "PERFORMANCE_REPORT_URL=https://private.invalid"]
    value["Mounts"].append({"Destination": destination, "Type": "bind", "RW": False})
    original = deepcopy(value)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps([value])))
    assert main([]) == 1
    assert value == original
    captured = capsys.readouterr()
    assert "private" not in captured.out + captured.err
    assert json.loads(captured.out)["errors"]


def test_cli_read_only_and_sanitized(monkeypatch, capsys):
    import io

    value = container()
    original = deepcopy(value)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps([value])))
    assert main([]) == 0
    assert value == original
    assert "private" not in capsys.readouterr().out
    monkeypatch.setattr("sys.stdin", io.StringIO('{"private": "bad input"}'))
    assert main([]) == 1
    assert "private" not in capsys.readouterr().err


def live_container():
    value = container()
    value.update(Id="original", RestartCount=0)
    value["Config"].update(Entrypoint=["python"], Cmd=["./main.py"], User="1000",
                           Labels={"com.docker.compose.project": "example",
                                   "com.docker.compose.service": "stock",
                                   "com.docker.compose.project.working_dir": "/example"})
    value["Config"]["Env"] += [
        "PERFORMANCE_KRW_SNAPSHOT_ENABLED=true", "PERFORMANCE_REPORT_ENABLED=true",
        "PERFORMANCE_REPORT_DATA_SOURCE=broker_krw",
    ]
    value["Mounts"].append({"Destination": "/py_app/logs", "Type": "bind", "RW": True})
    return value


def test_already_live_baseline_and_post_collection():
    value = live_container()
    facts, errors = review_container(value, already_live=True)
    assert not errors
    assert facts["flags"]["PERFORMANCE_REPORT_KRW_POST_COLLECTION"] == "false"
    assert facts["flags"]["PERFORMANCE_REPORT_KRW_DIAGNOSTICS_ENABLED"] == "false"

    value["Config"]["Env"] += ["PERFORMANCE_REPORT_KRW_POST_COLLECTION= YES ",
                               "PERFORMANCE_REPORT_KRW_DIAGNOSTICS_ENABLED=on",
                               "MPLCONFIGDIR=/tmp/matplotlib"]
    facts, errors = review_container(value, already_live=True)
    assert not errors
    assert facts["flags"]["MPLCONFIGDIR"] == "/tmp/matplotlib"
    assert facts["persistence"]["/py_app/data/live/krw_report_diagnostics.json.lock"]["persistent_writable"]


@pytest.mark.parametrize("env,error", [
    (["PERFORMANCE_REPORT_KRW_POST_COLLECTION=true"], "MPLCONFIGDIR"),
    (["PERFORMANCE_REPORT_KRW_POST_COLLECTION=typo"], "Unrecognized boolean"),
    (["PERFORMANCE_REPORT_KRW_DIAGNOSTICS_ENABLED=true"], "require post-collection"),
    (["MPLCONFIGDIR=/py_app/outputs/performance/mpl"], "separate from served report"),
    (["PERFORMANCE_REPORT_OUTPUT_DIR=/py_app/data"], "separate from private"),
])
def test_live_flag_and_private_path_checks(env, error):
    value = live_container()
    value["Config"]["Env"] += env
    assert any(error in message for message in review_container(value, already_live=True)[1])


@pytest.mark.parametrize("path,error", [
    ("/py_app/data/live/krw_observation_calendar.csv", "one durable directory"),
    ("/py_app/data/live/krw_external_flows.csv.lock", "one durable directory"),
    ("/py_app/data/live/krw_report_diagnostics.json", "one durable directory"),
    ("/py_app/outputs/performance/latest", "atomic report publication"),
    ("/py_app/logs/log.json", "rotating log"),
    ("/tmp/matplotlib", "read-only mount"),
])
def test_live_mount_shadowing(path, error):
    value = live_container()
    value["Config"]["Env"].append("MPLCONFIGDIR=/tmp/matplotlib")
    value["Mounts"].append({"Destination": path, "Type": "bind", "RW": path != "/tmp/matplotlib"})
    assert any(error in message for message in review_container(value, already_live=True)[1])


@pytest.mark.parametrize("change,error", [
    ("env", "Effective environment changed"),
    ("image", "expected local image ID"),
    ("cmd", "configuration changed: Cmd"),
    ("user", "configuration changed: User"),
    ("mount", "Mount configuration changed"),
    ("started", "never-started"),
    ("project", "Compose project label"),
])
def test_no_start_verification_compares_without_disclosing_values(change, error, tmp_path, monkeypatch, capsys):
    import io

    before = live_container()
    after = deepcopy(before)
    after.update(Id="recreated", Image="sha256:reviewed")
    after["State"].update(Status="created", StartedAt="0001-01-01T00:00:00Z")
    after["Config"]["Env"].append("MPLCONFIGDIR=/tmp/matplotlib")
    after["Mounts"].reverse()
    backup = tmp_path / "inspect.json"
    backup.write_text(json.dumps([before]), encoding="utf-8")
    arguments = ["--already-live", "--before", str(backup), "--image-id", "sha256:reviewed"]
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps([after])))
    assert main(arguments) == 0
    capsys.readouterr()

    if change == "env":
        after["Config"]["Env"].append("UNREVIEWED_SETTING=private-changed")
    elif change == "image":
        after["Image"] = "sha256:unexpected"
    elif change == "cmd":
        after["Config"]["Cmd"] = ["./elsewhere.py"]
    elif change == "user":
        after["Config"]["User"] = "1001"
    elif change == "mount":
        after["Mounts"][0]["Source"] = "/reviewed-other-location"
    elif change == "started":
        after["State"]["StartedAt"] = "2026-12-04T00:00:00Z"
    else:
        after["Config"]["Labels"]["com.docker.compose.project"] = "other"
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps([after])))
    assert main(arguments) == 1
    result = capsys.readouterr().out
    assert error in result
    assert "private" not in result


@pytest.mark.parametrize("override, error", [
    (None, ""),
    ("KRW_FLOW_CUTOVER_RUN=20261204_200002", "exact KST"),
    ("KRW_FLOW_CUTOVER_KST=2026-12-04T20:00:01", "exact KST"),
    ("KRW_FLOW_ORIGIN=https://user:private@example.test/", "private HTTPS"),
    ("PERFORMANCE_REPORT_KRW_DIAGNOSTICS_ENABLED=false", "and diagnostics"),
    ("PERFORMANCE_REPORT_BENCHMARKS=IWM", "Effective environment changed"),
])
def test_operator_rollout_verifier_only_allows_policy_settings(override, error, tmp_path, monkeypatch, capsys):
    import io

    before = live_container()
    before["Config"]["Env"] += [
        "PERFORMANCE_REPORT_KRW_POST_COLLECTION=true", "PERFORMANCE_REPORT_KRW_DIAGNOSTICS_ENABLED=true",
        "MPLCONFIGDIR=/tmp/matplotlib",
    ]
    after = deepcopy(before)
    after.update(Id="recreated", Image="sha256:reviewed")
    after["State"].update(Status="created", StartedAt="0001-01-01T00:00:00Z")
    env = dict(item.split("=", 1) for item in before["Config"]["Env"])
    env.update(PERFORMANCE_REPORT_KRW_FLOW_POLICY="operator_managed_v1",
               KRW_FLOW_CUTOVER_RUN="20261204_200000", KRW_FLOW_CUTOVER_KST="2026-12-04T20:00:01.123456789+09:00",
               KRW_FLOW_ORIGIN="https://private.example.test")
    if override:
        key, value = override.split("=", 1)
        env[key] = value
    after["Config"]["Env"] = [f"{key}={value}" for key, value in env.items()]
    backup = tmp_path / "before.json"
    backup.write_text(json.dumps([before]), encoding="utf-8")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps([after])))
    assert main(["--already-live", "--operator-managed", "--before", str(backup),
                 "--image-id", "sha256:reviewed"]) == bool(error)
    result = capsys.readouterr().out
    assert error in result
    assert "20261204_200000" not in result and "example.test" not in result


def test_dedicated_paths_require_shared_stock_bind_and_narrow_management_mounts():
    from tools.krw_evidence_paths import DEDICATED, ENV_VARS  # pylint: disable=import-outside-toplevel
    from tools.verify_rollout import review_management  # pylint: disable=import-outside-toplevel

    container = live_container()
    for kind, relative in DEDICATED.items():
        container["Config"]["Env"].append(f"{ENV_VARS[kind]}={relative}")
    facts, errors = review_container(container, already_live=True, dedicated=True)
    assert not errors
    assert len([path for path in facts["persistence"] if "/data/krw/" in path]) == 9
    _, errors = review_container(container, already_live=True)
    assert any("--dedicated-layout" in error for error in errors)

    for mount in container["Mounts"]:
        mount["Source"] = "/persist" + mount["Destination"]
    data = next(item["Source"] for item in container["Mounts"] if item["Destination"] == "/py_app/data")
    output = "/py_app/outputs/performance"
    report = next(item["Source"] for item in container["Mounts"] if item["Destination"] == "/py_app/outputs")
    management = {
        "Config": {"User": "23081:23081"},
        "HostConfig": {"NetworkMode": "none", "ReadonlyRootfs": True,
                       "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges:true"]},
        "Mounts": [
            {"Destination": target, "Source": source, "Type": "bind", "RW": writable}
            for target, source, writable in (
                ("/observations", f"{data}/krw/observations", False),
                ("/calendar", f"{data}/krw/calendar", False),
                ("/ledger", f"{data}/krw/ledger", True),
                ("/report", f"{report}/performance", True),
                ("/run/krw-flow-password", "/private/auth/password", False),
                ("/socket", "/private/socket", True),
            )
        ],
    }
    errors = []
    review_management(container, management, output, errors)
    assert not errors
    management["Mounts"][2]["Source"] = data
    review_management(container, management, output, errors)
    assert any("same physical" in error for error in errors)
    container["Mounts"].append(
        {"Destination": "/py_app/data/krw/calendar/krw_observation_calendar.csv", "Type": "bind", "RW": True,
         "Source": "/unapproved/calendar.csv"}
    )
    _, errors = review_container(container, already_live=True, dedicated=True)
    assert any("shadowed" in error for error in errors)
