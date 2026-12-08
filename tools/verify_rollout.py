"""Read Docker inspect JSON from stdin; never start containers or read secrets."""

import argparse
import json
import posixpath
import re
import sys
from datetime import datetime
from urllib.parse import urlsplit

if __package__:
    from .krw_evidence_paths import DEDICATED, ENV_VARS
else:
    from krw_evidence_paths import DEDICATED, ENV_VARS

DEFAULTS = {
    "PERFORMANCE_KRW_SNAPSHOT_ENABLED": "false",
    "PERFORMANCE_REPORT_ENABLED": "false",
    "PERFORMANCE_REPORT_DATA_SOURCE": "legacy_usd",
    "PERFORMANCE_REPORT_OUTPUT_DIR": "outputs/performance",
    "PERFORMANCE_REPORT_BENCHMARKS": "SPY,IWM",
    "PERFORMANCE_REPORT_PUBLISH_LATEST": "true",
    "PERFORMANCE_REPORT_HISTORY": "false",
    "PERFORMANCE_REPORT_KRW_POST_COLLECTION": "false",
    "PERFORMANCE_REPORT_KRW_DIAGNOSTICS_ENABLED": "false",
    "PERFORMANCE_REPORT_TELEGRAM_ENABLED": "false",
}
# State/input/output trees only; never extend this from report configuration.
# logs/log.json is the output of logging_config/logging_config.json.
STATE_DIRECTORIES = ("/py_app/data", "/py_app/outputs", "/py_app/portfolio", "/py_app/logs")


POST_COLLECTION = "PERFORMANCE_REPORT_KRW_POST_COLLECTION"
DIAGNOSTICS = "PERFORMANCE_REPORT_KRW_DIAGNOSTICS_ENABLED"
ROLLOUT_ENV = {POST_COLLECTION, DIAGNOSTICS, "MPLCONFIGDIR"}
FLOW_POLICY = "PERFORMANCE_REPORT_KRW_FLOW_POLICY"
OPERATOR_ENV = {FLOW_POLICY, "KRW_FLOW_CUTOVER_RUN", "KRW_FLOW_CUTOVER_KST", "KRW_FLOW_ORIGIN"}
TRUE = {"1", "true", "yes", "on"}
BOOLEAN_FLAGS = {name for name in DEFAULTS if name.endswith(("_ENABLED", "_HISTORY", "_PUBLISH_LATEST"))}
BOOLEAN_FLAGS.add(POST_COLLECTION)
LIVE = "/py_app/data/live"
PRIVATE_FILES = (
    "broker_equity_snapshots.csv",
    "krw_observation_calendar.csv",
    "krw_observation_calendar.csv.lock",
    "krw_external_flows.csv",
    "krw_external_flows.csv.lock",
    "krw_report_diagnostics.json",
    "krw_report_diagnostics.json.lock",
)


def normalize_path(path: str) -> str:
    """Normalize Linux container paths without consulting the host filesystem."""
    if not path.startswith("/"):
        raise ValueError("Expected absolute container path")
    return posixpath.normpath("/" + path.lstrip("/"))


def within_directory(path: str, directory: str) -> bool:
    """Compare exact paths or descendants, respecting directory boundaries."""
    path, directory = normalize_path(path), normalize_path(directory)
    return path == directory or path.startswith(directory.rstrip("/") + "/")


def covering_mount(path: str, mounts: list[dict]) -> dict | None:
    """Use the deepest mount, including mounts shadowing a persistent parent."""
    matches = [mount for mount in mounts if within_directory(path, mount["Destination"])]
    return max(matches, key=lambda item: len(normalize_path(item["Destination"])), default=None)


def effective_env(container: dict) -> dict:
    """Inspect Docker's effective configuration without emitting its values."""
    pairs = [item.split("=", 1) for item in container["Config"].get("Env", [])]
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate environment entries")
    return values


def require_rollout_mounts(paths, output, mounts, flags, cache, errors, *, dedicated=False):
    """Require directory mounts for paths that need stable locks and atomic replacement."""
    live_files = PRIVATE_FILES[-2:] if dedicated else PRIVATE_FILES
    paths.extend([LIVE, *(f"{LIVE}/{name}" for name in live_files),
                  "/py_app/logs", "/py_app/logs/log.json", output + "/scheduled-report.lock"])
    live_mount = covering_mount(LIVE, mounts)
    if any(covering_mount(f"{LIVE}/{name}", mounts) != live_mount for name in live_files):
        errors.append("KRW inputs, sidecars and diagnostic state must share one durable directory mount.")
    if any(within_directory(mount["Destination"], output)
           and normalize_path(mount["Destination"]) != output for mount in mounts):
        errors.append("Nested report mounts can prevent atomic report publication.")
    if covering_mount("/py_app/logs/log.json", mounts) != covering_mount("/py_app/logs", mounts):
        errors.append("The rotating log must share its writable directory mount.")
    if any(within_directory(output, directory) or within_directory(directory, output)
           for directory in ("/py_app/data", "/py_app/logs", "/py_app/portfolio")):
        errors.append("Served report output must be separate from private runtime trees.")

    if not cache:
        if enabled(flags, POST_COLLECTION):
            errors.append("Set and verify a writable MPLCONFIGDIR for post-collection reports.")
        return
    cache = normalize_path(posixpath.join("/py_app", cache))
    if within_directory(cache, "/tmp") and cache != "/tmp":
        mount = covering_mount(cache, mounts)
        if mount and not mount.get("RW"):
            errors.append("MPLCONFIGDIR is shadowed by a read-only mount.")
    elif within_directory(cache, "/py_app/data") and not within_directory(cache, LIVE) and cache != "/py_app/data":
        paths.append(cache)
    else:
        errors.append("MPLCONFIGDIR must be a dedicated directory under /tmp or private data.")
    if within_directory(cache, output) or within_directory(output, cache):
        errors.append("MPLCONFIGDIR must be separate from served report output.")


def enabled(flags, name):
    return flags[name].strip().lower() in TRUE


def review_live_flags(flags, errors):
    if not (flags["PERFORMANCE_REPORT_DATA_SOURCE"] == "broker_krw"
            and enabled(flags, "PERFORMANCE_KRW_SNAPSHOT_ENABLED")
            and enabled(flags, "PERFORMANCE_REPORT_ENABLED")
            and enabled(flags, "PERFORMANCE_REPORT_PUBLISH_LATEST")):
        errors.append("Already-live rollout requires KRW source, collection, generation and latest publication.")


def review_operator_policy(env, flags, errors):
    """Check the approved configuration form without disclosing private identity or origin."""
    if env.get(FLOW_POLICY) != "operator_managed_v1" or not all(
        enabled(flags, name) for name in (POST_COLLECTION, DIAGNOSTICS)
    ):
        errors.append("Operator rollout requires operator_managed_v1, post-collection reporting and diagnostics.")
    try:
        timestamp = env.get("KRW_FLOW_CUTOVER_KST", "")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?\+09:00", timestamp):
            raise ValueError
        observed = datetime.fromisoformat(timestamp)
        run = env.get("KRW_FLOW_CUTOVER_RUN", "")
        started = datetime.strptime(run, "%Y%m%d_%H%M%S").replace(tzinfo=observed.tzinfo)
        if started.strftime("%Y%m%d_%H%M%S") != run or started.date() != observed.date() or started > observed:
            raise ValueError
    except ValueError:
        errors.append("Set the selected cutover run ID and exact KST fetch timestamp.")
    try:
        value = env.get("KRW_FLOW_ORIGIN", "")
        origin = urlsplit(value)
        _ = origin.port  # Reject malformed ports.
        if (not origin.hostname or origin.username is not None or not origin.netloc.isascii()
                or any(char.isspace() for char in origin.netloc) or value != f"https://{origin.netloc}"):
            raise ValueError
    except ValueError:
        errors.append("Set the exact private HTTPS management origin.")


def review_layout(env, mounts, output, dedicated, errors):
    """Require the reviewed paths to share the writable stock data bind."""
    configured = set(env) & set(ENV_VARS.values())
    if not dedicated:
        if configured:
            errors.append("KRW path overrides require --dedicated-layout review.")
        return []
    data_mount = covering_mount("/py_app/data", mounts)
    if not data_mount or data_mount.get("Destination") != "/py_app/data" or data_mount.get("Type") != "bind":
        errors.append("Dedicated layout requires the existing stock parent data bind.")
    paths = []
    for kind, relative in DEDICATED.items():
        expected = "/py_app/" + relative.as_posix()
        if env.get(ENV_VARS[kind]) not in {expected, relative.as_posix()}:
            errors.append(f"Invalid or missing dedicated layout setting: {ENV_VARS[kind]}.")
        directory = posixpath.dirname(expected)
        resources = [directory, expected]
        if kind != "snapshots":
            resources.append(expected + ".lock")
        if kind == "ledger":
            resources.append(expected + ".operator-v1")
        if any(within_directory(mount["Destination"], directory) for mount in mounts) or any(
                covering_mount(resource, mounts) != data_mount for resource in resources):
            errors.append(f"Dedicated {kind} directory must not be shadowed by a narrower mount.")
        paths.extend(resources)
    if within_directory(output, "/py_app/data") or within_directory("/py_app/data", output):
        errors.append("Dedicated evidence must be outside the served report output.")
    return paths


def _physical_path(path, mounts):
    mount = covering_mount(path, mounts)
    if not mount or mount.get("Type") != "bind":
        raise ValueError("Expected a bind mount")
    suffix = posixpath.relpath(path, normalize_path(mount["Destination"]))
    return normalize_path(posixpath.join(mount["Source"], suffix))


def review_management(stock, management, output, errors):
    """Review effective mount topology. Device/inode and access tests remain host gates."""
    stock_mounts = stock["Mounts"]
    image_env = {"PATH", "LANG", "GPG_KEY", "PYTHON_VERSION", "PYTHON_SHA256", "MPLCONFIGDIR"}
    if effective_env(management).keys() - image_env:
        errors.append("Management has environment entries outside the reviewed image and cache settings.")
    host = management["HostConfig"]
    user = management["Config"].get("User", "")
    if not re.fullmatch(r"[1-9][0-9]*:[1-9][0-9]*", user):
        errors.append("Management requires numeric non-root UID and GID.")
    if (host.get("NetworkMode") != "none" or not host.get("ReadonlyRootfs") or host.get("Privileged")
            or host.get("CapAdd") or "ALL" not in (host.get("CapDrop") or [])
            or not {"no-new-privileges:true", "no-new-privileges"}.intersection(host.get("SecurityOpt") or [])):
        errors.append("Management requires isolated non-root runtime settings.")
    expected = {"/socket": True, "/run/krw-flow-password": False, "/report": True,
                "/observations": False, "/calendar": False, "/ledger": True}
    binds = {item["Destination"]: item for item in management["Mounts"]}
    # Docker can represent the Compose tmpfs separately or in Mounts.
    tmp = binds.pop("/tmp", None)
    if (tmp and tmp.get("Type") != "tmpfs") or set(host.get("Tmpfs") or {}) - {"/tmp"}:
        errors.append("Management /tmp must be tmpfs.")
    if set(binds) != set(expected) or any(
            entry.get("Type") != "bind" or entry.get("RW") is not expected.get(path)
            for path, entry in binds.items()):
        errors.append("Unexpected management mount targets or access modes.")
        return
    expected_sources = {
        "/" + relative.parent.name: _physical_path("/py_app/" + relative.parent.as_posix(), stock_mounts)
        for relative in DEDICATED.values()
    }
    expected_sources["/report"] = _physical_path(output, stock_mounts)
    source_paths = {path: normalize_path(item["Source"]) for path, item in binds.items()}
    if any(source_paths[path] != source for path, source in expected_sources.items()):
        errors.append("Management and stock must bind the same physical evidence and report directories.")
    if any(within_directory(left, right) for a, left in source_paths.items()
           for b, right in source_paths.items() if a != b):
        errors.append("Management mount sources must be disjoint.")
    stock_data = _physical_path("/py_app/data", stock_mounts)
    if any(within_directory(source_paths[path], stock_data) or within_directory(stock_data, source_paths[path])
           for path in ("/socket", "/run/krw-flow-password", "/report")):
        errors.append("Management must not mount unrelated stock data via socket, password or report binds.")


def review_container(container: dict, *, already_live: bool = False, dedicated=False) -> tuple[dict, list[str]]:
    """Return only non-secret rollout facts and fail-closed persistence checks."""
    errors = []
    config = container["Config"]
    env = effective_env(container)
    flags = {name: env.get(name, default) for name, default in DEFAULTS.items()}
    mounts = container.get("Mounts", [])
    working_dir = config.get("WorkingDir", "")
    if working_dir != "/py_app":
        errors.append("Expected WorkingDir=/py_app; relative data/report paths need review.")
    state = container["State"]
    if state["Status"] not in {"created", "exited"} or state.get("Running", False):
        errors.append("Wait for the scheduled one-shot run to finish before recreation.")
    if state["Status"] == "exited" and state["ExitCode"] != 0:
        errors.append("Previous one-shot exit was nonzero; inspect private logs before rollout.")
    if container.get("HostConfig", {}).get("RestartPolicy", {}).get("Name", "no") not in {"", "no"}:
        errors.append("Expected restart policy no for the scheduled one-shot container.")
    if flags["PERFORMANCE_REPORT_DATA_SOURCE"] not in {"legacy_usd", "broker_krw"}:
        errors.append("Unsupported performance data source.")
    for name in sorted(BOOLEAN_FLAGS):
        accepted = {"true", "false"} if name == "PERFORMANCE_REPORT_TELEGRAM_ENABLED" else (
            TRUE | {"0", "false", "no", "off"}
        )
        if flags[name].strip().lower() not in accepted:
            errors.append(f"Unrecognized boolean configuration: {name}")
    if enabled(flags, POST_COLLECTION) and (
        flags["PERFORMANCE_REPORT_DATA_SOURCE"] != "broker_krw"
        or not all(enabled(flags, key) for key in ("PERFORMANCE_KRW_SNAPSHOT_ENABLED", "PERFORMANCE_REPORT_ENABLED"))
    ):
        errors.append("Post-collection reporting requires KRW source, collection and report generation.")
    if enabled(flags, DIAGNOSTICS) and not enabled(flags, POST_COLLECTION):
        errors.append("KRW diagnostics require post-collection reporting.")
    output = normalize_path(posixpath.join("/py_app", flags["PERFORMANCE_REPORT_OUTPUT_DIR"]))
    if within_directory(output, "/py_app/data"):
        errors.append("Report output must be separate from live input data.")
    paths = ["/py_app/data", output]
    paths.extend(review_layout(env, mounts, output, dedicated, errors))
    if not dedicated:
        paths.extend([f"{LIVE}/broker_equity_snapshots.csv", f"{LIVE}/krw_external_flows.csv"])
    cache = env.get("MPLCONFIGDIR")
    if already_live:
        review_live_flags(flags, errors)
        if config.get("Entrypoint") != ["python"] or config.get("Cmd") != ["./main.py"]:
            errors.append("Expected image entrypoint python and one-shot command ./main.py.")
        if cache and covering_mount(normalize_path(posixpath.join("/py_app", cache)), mounts) is None:
            if container.get("HostConfig", {}).get("ReadonlyRootfs"):
                errors.append("MPLCONFIGDIR needs writable storage with a read-only root filesystem.")
    if already_live or enabled(flags, POST_COLLECTION):
        require_rollout_mounts(paths, output, mounts, flags, cache, errors, dedicated=dedicated)
    persistence = {}
    for path in paths:
        mount = covering_mount(path, mounts)
        persistent = bool(mount and mount.get("Type") in {"bind", "volume"} and mount.get("RW"))
        persistence[path] = {"persistent_writable": persistent,
                             "destination": mount["Destination"] if mount else None,
                             "source": (mount.get("Name") or mount.get("Source")) if mount else None}
        if not persistent:
            errors.append(f"Missing writable bind/named-volume persistence: {path}")
    for mount in mounts:
        destination = mount["Destination"]
        if (within_directory(destination, "/py_app") or within_directory("/py_app", destination)) and not any(
                within_directory(destination, directory) for directory in STATE_DIRECTORIES):
            errors.append("Runtime mount hides image code: destination is outside reviewed state directories.")
    portfolio = covering_mount("/py_app/portfolio/portfolio.csv", mounts)
    if not portfolio or portfolio.get("Type") not in {"bind", "volume"}:
        errors.append("Candidate input requires the existing portfolio mount; it is excluded from the image.")
    return {
        "state": state["Status"], "exit_code": state["ExitCode"],
        "image_id": container["Image"], "flags": {**flags, "MPLCONFIGDIR": cache},
        "persistence": persistence,
    }, errors


def compare_recreation(before: dict, after: dict, image_id: str, *,
                       operator_managed=False, layout_only=False) -> list[str]:
    """Check immutable image, runtime equivalence and zero execution."""
    errors = []
    state = after["State"]
    if (state["Status"] != "created" or state.get("Running") or state["ExitCode"] != 0
            or state.get("StartedAt") != "0001-01-01T00:00:00Z"
            or after.get("RestartCount") != 0 or after["Id"] == before["Id"]):
        errors.append("Expected a new, never-started container.")
    if after["Image"] != image_id:
        errors.append("Recreated container does not use the expected local image ID.")
    old_env, new_env = (effective_env(item) for item in (before, after))
    allowed = OPERATOR_ENV if operator_managed else ROLLOUT_ENV
    if layout_only:
        allowed = set(ENV_VARS.values())
    if any(old_env.get(key) != new_env.get(key) for key in (old_env.keys() | new_env.keys()) - allowed):
        errors.append("Effective environment changed outside the reviewed rollout settings.")
    for field in ("Entrypoint", "Cmd", "WorkingDir", "User", "Healthcheck"):
        if before["Config"].get(field) != after["Config"].get(field):
            errors.append(f"Container configuration changed: {field}.")
    for field in ("ReadonlyRootfs", "GroupAdd", "NetworkMode", "UsernsMode"):
        if before["HostConfig"].get(field) != after["HostConfig"].get(field):
            errors.append(f"Container runtime setting changed: {field}.")
    if sorted(before["Mounts"], key=lambda m: m["Destination"]) != sorted(
        after["Mounts"], key=lambda m: m["Destination"]
    ):
        errors.append("Mount configuration changed.")
    for label in ("project", "service", "working_dir"):
        key = "com.docker.compose." + ("project." if label == "working_dir" else "") + label
        if (not before["Config"].get("Labels", {}).get(key)
                or before["Config"]["Labels"][key] != after["Config"].get("Labels", {}).get(key)):
            errors.append(f"Missing or changed Compose {label} label.")
    return errors


def single_container(containers):
    if not isinstance(containers, list) or len(containers) != 1 or not isinstance(containers[0], dict):
        raise ValueError("Expected one container")
    return containers[0]


def main(argv=None) -> int:
    """Consume Docker inspect JSON without exposing its credential fields."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--already-live", action="store_true", help="Apply Stage F KRW readiness checks")
    parser.add_argument("--operator-managed", action="store_true", help="Verify the Step 6 operator policy")
    parser.add_argument("--dedicated-layout", action="store_true",
                        help="Review the Step 6A evidence layout")
    parser.add_argument("--management", help="Private inspect JSON from the isolated management rehearsal")
    parser.add_argument("--before", help="Private Docker inspect JSON from before recreation")
    parser.add_argument("--image-id", help="Expected full local image ID after recreation")
    args = parser.parse_args(argv)
    if bool(args.before) != bool(args.image_id) or (args.before and not args.already_live):
        parser.error("--before and --image-id require each other and --already-live")
    if args.operator_managed and not args.already_live:
        parser.error("--operator-managed requires --already-live")
    if args.dedicated_layout and not args.already_live:
        parser.error("--dedicated-layout requires --already-live")
    if args.management and not args.dedicated_layout:
        parser.error("--management requires --dedicated-layout")
    try:
        current = single_container(json.load(sys.stdin))
        facts, errors = review_container(current, already_live=args.already_live, dedicated=args.dedicated_layout)
        policy = effective_env(current).get(FLOW_POLICY, "strict")
        if args.dedicated_layout and not args.operator_managed and policy != "strict":
            errors.append("Step 6A layout-only recreation requires strict policy.")
        if args.management:
            with open(args.management, encoding="utf-8") as handle:
                management = single_container(json.load(handle))
            output = normalize_path(posixpath.join("/py_app", facts["flags"]["PERFORMANCE_REPORT_OUTPUT_DIR"]))
            review_management(current, management, output, errors)
        if args.operator_managed:
            review_operator_policy(effective_env(current), facts["flags"], errors)
        if args.before:
            with open(args.before, encoding="utf-8") as handle:
                previous = single_container(json.load(handle))
            errors.extend(compare_recreation(
                previous, current, args.image_id, operator_managed=args.operator_managed,
                layout_only=args.dedicated_layout and not args.operator_managed))
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        print("Invalid or unreadable Docker inspect input", file=sys.stderr)
        return 1
    print(json.dumps({**facts, "errors": errors}, indent=2))
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
