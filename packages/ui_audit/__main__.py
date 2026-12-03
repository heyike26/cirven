"""Run a project's UI audit manifest and emit a machine-readable coverage report."""

from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from hashlib import sha256
from itertools import groupby
import json
from pathlib import Path
import re
from subprocess import SubprocessError, TimeoutExpired
import sys
from time import perf_counter
from urllib.parse import urlsplit

from . import browser_dialogs, web, windows


IDENTIFIER = re.compile(r"[a-z][a-z0-9.-]{0,79}")
SCHEMA = "cirven.ui-audit.v1"
INVENTORY_SCHEMA = "cirven.ui-inventory.v1"
SCENARIO_SCHEMA = "cirven.ui-audit.scenario.v1"
STATUSES = ("PASS", "FAIL", "BLOCKED", "NOT_RUN")
WEB_OPS = {"click", "press", "fill", "select", "text", "value", "visible", "hidden", "focused", "layout", "mark", "stable", "reload", "stroke", "attach"}
WEB_ASSERTIONS = web.POSITIVE_CHECKS | {"hidden"}
NATIVE_OPS = {"text", "value", "visible", "hidden", "focused", "layout", "focus", "invoke", "fill"}
NATIVE_ASSERTIONS = NATIVE_OPS - {"focus", "invoke", "fill"}


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON property")
    return obj


def load(path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def identifier(value):
    return isinstance(value, str) and IDENTIFIER.fullmatch(value) is not None


def path_only(value):
    parts = urlsplit(value)
    return value.startswith("/") and not value.startswith("//") and "\\" not in value and not parts.netloc


def native_target(value):
    return isinstance(value, dict) and set(value) in ({"id"}, {"name"}) and all(
        isinstance(name, str) and name for name in value.values())


def check_attachment(step):
    files = step.get("value")
    if not isinstance(step.get("target"), dict) or not isinstance(files, list) or not 1 <= len(files) <= 8:
        raise ValueError("An attachment needs an opener and 1–8 inline files")
    for file in files:
        if (not isinstance(file, dict) or set(file) != {"name", "mime", "text"}
                or not all(isinstance(value, str) for value in file.values())
                or not re.fullmatch(r"[^\\/:\x00-\x1f]{1,180}", file["name"]) or file["name"] in {".", ".."}
                or not re.fullmatch(r"[\w.+-]+/[\w.+-]+", file["mime"])):
            raise ValueError("An inline attachment needs a simple file name, media type, and text")
    if sum(len(file["text"].encode("utf-8")) for file in files) > 2 * 1024 * 1024:
        raise ValueError("Inline attachments may contain at most 2 MiB per selection")


def check_frames(surface, runner, steps):
    frames = surface.get("frames", {})
    if "frames" in surface and (runner not in {"web", "cdp"} or not isinstance(frames, dict) or not steps):
        raise ValueError("Frame coverage requires an executable browser scenario")
    for alias, spec in frames.items():
        if (not identifier(alias) or not isinstance(spec, dict) or set(spec) - {"css", "path", "parent"}
                or not isinstance(spec.get("css"), str) or not spec["css"].strip()
                or not isinstance(spec.get("path"), str)
                or (spec["path"] != "about:srcdoc"
                    and (not path_only(spec["path"]) or urlsplit(spec["path"]).path != spec["path"]))):
            raise ValueError("Each frame requires an identifier, a CSS locator, and an exact URL path")
        lineage = {alias}
        parent = spec.get("parent")
        while parent is not None:
            if not identifier(parent) or parent not in frames or parent in lineage or not isinstance(frames[parent], dict):
                raise ValueError("Frame parents must form an acyclic hierarchy of registered frames")
            lineage.add(parent)
            parent = frames[parent].get("parent")
    for step in steps:
        if "frame" in step and (not identifier(step["frame"]) or step["frame"] not in frames
                                or step["op"] == "reload" or "target" not in step):
            raise ValueError("A frame step needs a registered frame and a control inside it")


def check(plan, *, strict_windows=False):
    if plan["schema"] != SCHEMA or not plan["app"] or not path_only(plan.get("path", "/")):
        raise ValueError("Invalid UI audit schema, application, or entry path")
    timeout = plan.get("timeout_ms", 5000)
    if type(timeout) is not int or not 100 <= timeout <= 30000:
        raise ValueError("Timeout must be between 100 and 30000 milliseconds")
    observation = plan.get("window_observation_ms", web.WINDOW_OBSERVATION_MS)
    if type(observation) is not int or not 50 <= observation <= 2000:
        raise ValueError("Window observation must be between 50 and 2000 milliseconds")
    profiles = plan["profiles"]
    if not profiles:
        raise ValueError("Define at least one test profile")
    for name, profile in profiles.items():
        size = profile["viewport"]
        fixed_size = isinstance(size, (list, tuple)) and len(size) == 2 and all(type(n) is int and 1 <= n <= 8192 for n in size)
        if not identifier(name) or (size != "attached" and not fixed_size):
            raise ValueError("Invalid profile identifier or viewport")
    ids = set()
    for surface in plan["surfaces"]:
        key, runner, selected = surface["id"], surface["driver"], surface["profiles"]
        if (not identifier(key) or key in ids or runner not in {"web", "cdp", "hmi", "native"}
                or not selected or len(set(selected)) != len(selected) or not set(selected) <= profiles.keys()
                or not path_only(surface.get("path", plan.get("path", "/")))):
            raise ValueError("Invalid or duplicate surface: " + str(key))
        ids.add(key)
        if runner != "cdp" and any(profiles[name]["viewport"] == "attached" for name in selected):
            raise ValueError("An attached viewport requires a CDP surface")
        steps = surface.get("steps", [])
        if "parallel_safe" in surface and (runner != "web" or type(surface["parallel_safe"]) is not bool):
            raise ValueError("parallel_safe must be a boolean on a standalone Web surface")
        if "verify_dialogs" in surface and (runner not in {"web", "cdp"} or type(surface["verify_dialogs"]) is not bool):
            raise ValueError("verify_dialogs must be a boolean on a browser surface")
        if "verify_browser_dialogs" in surface and (
                runner not in {"web", "cdp"} or type(surface["verify_browser_dialogs"]) is not bool or not steps):
            raise ValueError("verify_browser_dialogs requires an executable browser surface and a boolean")
        strict_browser = strict_windows and runner in {"web", "cdp"}
        verify_browser_dialogs = strict_browser or surface.get("verify_browser_dialogs")
        if any("browser_dialogs" in step for step in steps) and not verify_browser_dialogs:
            raise ValueError("Browser dialog steps require verify_browser_dialogs")
        if verify_browser_dialogs:
            browser_dialogs.validate(steps, web.ACTIONS)
        if "verify_documents" in surface and (
                runner not in {"web", "cdp"} or type(surface["verify_documents"]) is not bool or not steps):
            raise ValueError("verify_documents must be a boolean on an executable browser surface")
        if "floating_regions" in surface:
            regions = surface["floating_regions"]
            if (not (strict_browser or surface.get("verify_dialogs")) or not isinstance(regions, list) or not regions
                    or any(not isinstance(selector, str) or not selector.strip() for selector in regions)):
                raise ValueError("Floating regions require browser dialog verification and CSS selectors")
        check_frames(surface, runner, steps)
        if runner in {"web", "cdp"} and steps:
            if (any(step["op"] not in WEB_OPS for step in steps)
                    or not any(step["op"] in WEB_ASSERTIONS for step in steps)):
                raise ValueError("A browser scenario needs supported steps and an explicit assertion")
            pages = {"main"}
            for step in steps:
                if step.get("page", "main") not in pages:
                    raise ValueError("A browser step refers to a page before it is opened")
                if step["op"] == "attach":
                    check_attachment(step)
                if step["op"] == "stroke":
                    points = step.get("value")
                    if ("target" not in step or not isinstance(points, list) or not 2 <= len(points) <= 256
                            or any(not isinstance(point, list) or len(point) != 2
                                   or any(type(axis) not in (int, float) or not 0 < axis < 1 for axis in point)
                                   for point in points)):
                        raise ValueError("A stroke needs a target and 2–256 relative points inside it")
                if "popup" in step:
                    alias = step["popup"]
                    if step["op"] != "click" or not identifier(alias) or alias in pages:
                        raise ValueError("A popup requires a click and a new page identifier")
                    pages.add(alias)
            if runner == "cdp":
                window = surface.get("window", {})
                if not window or set(window) - {"title", "css", "path"} or any(
                        not isinstance(value, str) or not value for value in window.values()):
                    raise ValueError("An attached window needs an exact title, locator, or path")
        if runner == "hmi" and "scenario" in surface:
            if not isinstance(surface.get("expected"), dict) or surface["expected"].get("scenario") != surface["scenario"]:
                raise ValueError("An HMI scenario needs independent expected output")
        if runner == "native" and steps:
            if (not native_target(surface.get("window")) or not any(step["op"] in NATIVE_ASSERTIONS for step in steps)
                    or any(step["op"] not in NATIVE_OPS or (
                        step["op"] != "layout" and not native_target(step.get("target"))) for step in steps)
                    or any(not step.get("controls") or not all(map(native_target, step["controls"]))
                           for step in steps if step["op"] == "layout")):
                raise ValueError("A native scenario needs an exact window identity, targets and assertions")
            windows = surface.get("windows", {})
            if (not isinstance(windows, dict) or any(alias == "main" or not identifier(alias)
                    or not native_target(target) for alias, target in windows.items())
                    or any(step.get("window", "main") not in {"main", *windows} for step in steps)):
                raise ValueError("A native step must identify a registered window")
    if not ids:
        raise ValueError("The surface inventory is empty")


def ordered_rows(plan, surface_filter, profile_filter, retries=None):
    known = {surface["id"] for surface in plan["surfaces"]}
    if set(surface_filter) - known or set(profile_filter) - set(plan["profiles"]):
        raise ValueError("Unknown window, state, or profile")
    matched = False
    for surface in plan["surfaces"]:
        for name in surface["profiles"]:
            selected = (not surface_filter or surface["id"] in surface_filter) and (
                not profile_filter or name in profile_filter) and (
                retries is None or (surface["id"], name) in retries)
            matched = matched or selected
            yield surface, name, selected
    if not matched:
        raise ValueError("No configured surface and profile match the selection")


def has_scenario(surface):
    return bool(surface.get("scenario") if surface["driver"] == "hmi" else surface.get("steps"))


def scenario_fingerprints(plan):
    """Hash the decoded, ordered scenario and its effective manifest inputs."""
    suite = {key: value for key, value in plan.items() if key not in {"profiles", "surfaces", "declarations"}}
    fingerprints = {}
    for surface in plan["surfaces"]:
        if not has_scenario(surface):
            continue
        scenario = {key: value for key, value in surface.items() if key not in {"profiles", "purpose", "pending"}}
        for name in surface["profiles"]:
            envelope = {"schema": SCENARIO_SCHEMA, "suite": suite, "surface": scenario,
                        "profile": name, "profile_settings": plan["profiles"][name]}
            raw = json.dumps(envelope, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
            fingerprints[surface["id"], name] = sha256(raw.encode("ascii")).hexdigest()
    return fingerprints


def inventory_coverage(plan, inventory, *, fingerprints=None):
    contract, digest = inventory
    required = contract.get("required") if isinstance(contract, dict) else None
    required_fields = {"schema", "app", "required"}
    if (not isinstance(contract, dict) or not required_fields <= contract.keys()
            or contract.keys() - required_fields - {"strict_windows"}
            or contract["schema"] != INVENTORY_SCHEMA
            or contract["app"] != plan["app"] or not isinstance(required, dict) or not required):
        raise ValueError("An independent UI inventory must identify the same application and required surfaces")
    if "strict_windows" in contract and type(contract["strict_windows"]) is not bool:
        raise ValueError("strict_windows must be a boolean in the independent UI inventory")

    expected, pins = {}, {}
    for surface, spec in required.items():
        if (not identifier(surface) or not isinstance(spec, dict)
                or set(spec) - {"driver", "profiles", "scenario_sha256"} or not {"driver", "profiles"} <= spec.keys()
                or spec["driver"] not in ("web", "cdp", "native", "hmi")
                or not isinstance(spec["profiles"], list) or not spec["profiles"]
                or not all(map(identifier, spec["profiles"])) or len(set(spec["profiles"])) != len(spec["profiles"])):
            raise ValueError(f"Invalid required UI surface: {surface!r}")
        for profile in spec["profiles"]:
            expected[surface, profile] = spec["driver"]
        if "scenario_sha256" in spec:
            digests = spec["scenario_sha256"]
            if (not isinstance(digests, dict) or digests.keys() != set(spec["profiles"])
                    or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
                           for value in digests.values())):
                raise ValueError(f"Reviewed scenario hashes must cover every registered profile of {surface!r}")
            pins[surface] = digests

    if fingerprints is None:
        fingerprints = scenario_fingerprints(plan) if pins else {}

    def binding(case, expected_digest, actual_digest, verified):
        return {**case, "expected_sha256": expected_digest, "actual_sha256": actual_digest, "verified": verified}

    registered = {(row["id"], profile): row for row in plan["surfaces"] for profile in row["profiles"]}
    issues, bindings = [], []
    for (surface, profile), driver in sorted(expected.items()):
        row = registered.get((surface, profile))
        case = {"surface": surface, "profile": profile, "driver": driver}
        issue = None
        if row is None:
            issue = {"issue": "missing-case"}
        elif row["driver"] != driver:
            issue = {"issue": "wrong-driver", "registered_driver": row["driver"]}
        elif not has_scenario(row):
            issue = {"issue": "no-scenario"}
        if surface in pins:
            approved = pins[surface][profile]
            actual = fingerprints.get((surface, profile))
            if issue is None and actual != approved:
                issue = {"issue": "changed-scenario"}
            bindings.append(binding(case, approved, actual, issue is None))
        if issue is not None:
            issues.append({**case, **issue})
    for surface, profile in sorted(registered.keys() - expected.keys()):
        case = {"surface": surface, "profile": profile, "driver": registered[surface, profile]["driver"]}
        issues.append({**case, "issue": "unlisted-case"})
        if surface in pins:
            bindings.append(binding(case, None, fingerprints.get((surface, profile)), False))
    coverage = {"sha256": digest, "required": len(expected), "ready": not issues, "issues": issues}
    if "strict_windows" in contract:
        coverage["strict_windows"] = contract["strict_windows"]
    if bindings:
        coverage["scenario_bindings"] = bindings
    return coverage


def retry_pairs(plan, previous, manifest_digest, inventory_digest=None):
    if (not manifest_digest or previous.get("schema") != SCHEMA or previous.get("app") != plan["app"]
            or previous.get("manifest_sha256") != manifest_digest):
        raise ValueError("The previous UI report must match the exact manifest bytes")
    prior_inventory = previous.get("inventory", {})
    if not isinstance(prior_inventory, dict) or prior_inventory.get("sha256") != inventory_digest:
        raise ValueError("The previous UI report must match the exact independent inventory")
    if previous.get("inventory_only"):
        raise ValueError("A preflight has no executed cases to retry")
    expected = {(surface["id"], profile): surface["driver"]
                for surface in plan["surfaces"] for profile in surface["profiles"]}
    seen, retries = set(), set()
    for row in previous["results"]:
        pair = (row["surface"], row["profile"])
        status, selected = row["status"], row["selected"]
        if (pair in seen or expected.get(pair) != row["driver"] or status not in STATUSES
                or type(selected) is not bool or (not selected and status != "NOT_RUN")):
            raise ValueError("The previous UI report contains an invalid or duplicate result")
        seen.add(pair)
        if selected and status in ("FAIL", "BLOCKED"):
            retries.add(pair)
    if seen != expected.keys():
        raise ValueError("The previous UI report does not cover the current manifest inventory")
    if not retries:
        raise ValueError("The previous UI report has no failed or blocked cases to retry")
    return retries


def hmi_audit(registry, surface, profile, evidence):
    from packages.dynamic_workflow.stage_hmi import approved_simulation, run_simulation, simulation_observation

    expected = approved_simulation({
        "method": "mcp_response", "tool": "cirven_hmi_simulate", "pointer": "/observation",
        "arguments": {"scenario": surface["scenario"]}, "expected_json": json.dumps(surface["expected"]),
    })
    if expected is None or expected["viewport"] != profile["viewport"]:
        raise ValueError("Invalid approved HMI expectation or mismatched profile")
    observation = run_simulation(registry, surface["scenario"])
    evidence.update(observation)
    actual = simulation_observation(expected, observation)
    if actual != expected:
        raise AssertionError(f"HMI observation differs: {actual!r}")


def run_cases(jobs, plan, destination, *, origin, cdp, native_process, registry, snapshots, runtime_storage,
              runtime_session_storage, native_session):
    with ExitStack() as stack:
        playwright, browsers, startup_errors = None, {}, {}
        for kind, cases in groupby(jobs, key=lambda job: job[2]["driver"]):
            if kind == "native":
                batch = list(cases)
                if not native_process or sys.platform != "win32":
                    for _, _, row in batch:
                        row.update(status="BLOCKED", reason="Required runner or attachment is unavailable")
                else:
                    windows.run_batch(native_process, plan, batch, native_session)
                continue
            for surface, name, row in cases:
                profile = plan["profiles"][name]
                if (kind == "web" and not origin or kind == "cdp" and not cdp
                        or kind == "hmi" and registry is None):
                    row.update(status="BLOCKED", reason="Required runner or attachment is unavailable")
                    continue
                if kind in {"web", "cdp"} and kind not in browsers and kind not in startup_errors:
                    try:
                        if playwright is None:
                            from playwright.sync_api import sync_playwright
                            playwright = stack.enter_context(sync_playwright())
                        browser = (playwright.chromium.launch() if kind == "web"
                                   else playwright.chromium.connect_over_cdp(cdp, timeout=5000))
                        stack.callback(browser.close)
                        browsers[kind] = browser
                    except Exception as error:
                        startup_errors[kind] = str(error)
                if kind in startup_errors:
                    row.update(status="BLOCKED", reason=startup_errors[kind])
                    continue
                begin = perf_counter()
                try:
                    if kind in {"web", "cdp"}:
                        storage = runtime_storage
                        session_storage = runtime_session_storage
                        if kind == "web" and callable(storage):
                            storage = storage(surface["id"], name)
                        if kind == "web" and callable(session_storage):
                            session_storage = session_storage(surface["id"], name)
                        web.run(browsers[kind], origin, plan, surface, profile, destination, row, snapshots,
                                storage if kind == "web" else None, attached=kind == "cdp",
                                session_storage=session_storage if kind == "web" else None)
                    else:
                        hmi_audit(registry, surface, profile, row)
                    row["status"] = "PASS"
                except Exception as error:
                    row.update(status="FAIL", reason=str(error), error_type=type(error).__name__)
                row["elapsed_ms"] = round((perf_counter() - begin) * 1000)


def avoid_artifact_collisions(jobs, snapshots):
    owners = {}
    for surface, name, row in jobs:
        if row["driver"] not in {"web", "cdp"}:
            continue
        prefix = surface["id"] + "." + name
        filenames = [prefix]
        if snapshots:
            filenames.extend(f"{prefix}.step-{index}" for index, step in enumerate(surface["steps"], 1)
                             if step["op"] == "layout")
        for filename in filenames:
            owner = owners.setdefault(filename, row)
            if owner is not row:
                for affected in (owner, row):
                    affected["artifact_directory"] = f"screenshots/{affected['surface']}/{affected['profile']}"


def audit(plan, destination, *, origin=None, cdp=None, native_process=None, registry=None, surfaces=(), profiles=(),
          snapshots=False, build=None, runtime_storage=None, manifest_digest=None, rerun=None, web_workers=1,
          inventory=None, inventory_only=False, runtime_session_storage=None):
    """Run selected cases with shared or per-case storage values for fresh Web contexts."""
    contract = inventory[0] if inventory is not None else None
    strict_windows = isinstance(contract, dict) and contract.get("strict_windows") is True
    check(plan, strict_windows=strict_windows)
    if type(web_workers) is not int or not 1 <= web_workers <= 4:
        raise ValueError("web_workers must be an integer from 1 to 4")
    fingerprints = scenario_fingerprints(plan) if inventory is not None else {}
    coverage = inventory_coverage(plan, inventory, fingerprints=fingerprints) if inventory is not None else None
    if inventory_only and (coverage is None or surfaces or profiles or rerun):
        raise ValueError("Inventory preflight requires an independent inventory and no case filters")
    retries = retry_pairs(plan, rerun[0], manifest_digest, coverage["sha256"] if coverage else None) if rerun else None
    queue = list(ordered_rows(plan, surfaces, profiles, retries))
    destination.mkdir(parents=True, exist_ok=False)
    output = {"schema": SCHEMA, "app": plan["app"], "manifest_sha256": manifest_digest, "build": build, "results": []}
    if coverage is not None:
        output["inventory"] = coverage
    if inventory_only:
        output["inventory_only"] = True
    if rerun:
        output["rerun_from_sha256"] = rerun[1]
    started = perf_counter()
    jobs = []
    unapproved = {(row["surface"], row["profile"]) for row in (coverage or {}).get("scenario_bindings", ())
                  if not row["verified"]}
    for surface, name, selected in queue:
        selected = selected and not inventory_only
        row = {"surface": surface["id"], "profile": name, "driver": surface["driver"], "selected": selected,
               "viewport": plan["profiles"][name]["viewport"], "status": "NOT_RUN"}
        key = (surface["id"], name)
        if key in fingerprints:
            row["scenario_sha256"] = fingerprints[key]
        if surface.get("purpose"):
            row["purpose"] = surface["purpose"]
        output["results"].append(row)
        if inventory_only:
            row["reason"] = "inventory preflight"
        elif not selected:
            row["reason"] = "not selected for retry" if retries is not None else "filtered"
        elif key in unapproved:
            row.update(status="BLOCKED", reason="Scenario or profile differs from the independently reviewed inventory")
        elif not has_scenario(surface):
            row["reason"] = surface.get("pending", "No scenario registered")
        else:
            if strict_windows and surface["driver"] in {"web", "cdp"}:
                surface = {**surface, "verify_dialogs": True, "verify_browser_dialogs": True,
                           "verify_documents": True, "frames": surface.get("frames", {})}
            elif strict_windows and surface["driver"] == "native" and "windows" not in surface:
                surface = {**surface, "windows": {}}
            jobs.append((surface, name, row))
    avoid_artifact_collisions(jobs, snapshots)

    native_session = {}

    def execute(batch):
        run_cases(batch, plan, destination, origin=origin, cdp=cdp, native_process=native_process,
                  registry=registry, snapshots=snapshots, runtime_storage=runtime_storage,
                  runtime_session_storage=runtime_session_storage, native_session=native_session)

    peak = 0
    eligible = (web_workers > 1 and bool(origin)
                and not callable(runtime_storage) and not callable(runtime_session_storage))
    for parallel, batch in groupby(jobs, key=lambda job: eligible and job[0].get("parallel_safe", False)):
        batch = list(batch)
        count = min(len(batch), web_workers) if parallel else 1
        if origin and any(row["driver"] == "web" for _, _, row in batch):
            peak = max(peak, count)
        if count == 1:
            execute(batch)
        else:
            with ThreadPoolExecutor(max_workers=count) as pool:
                tasks = [pool.submit(execute, batch[index::count]) for index in range(count)]
                for task in tasks:
                    task.result()
    output["execution"] = {"web_workers_requested": web_workers, "web_workers_scheduled_max": peak}
    if native_session:
        output["execution"]["native_driver_launches"] = native_session.get("launches", 0)
    output["elapsed_ms"] = round((perf_counter() - started) * 1000)
    rows = output["results"]
    output["counts"] = {status: sum(row["status"] == status for row in rows)
                        for status in STATUSES}
    output["complete"] = ((coverage is None or coverage["ready"]) and all(row["status"] == "PASS" for row in rows))
    (destination / "audit.json").write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return output


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, nargs="?")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--origin")
    parser.add_argument("--cdp", help="Explicit CDP endpoint for an isolated Chromium or Electron instance")
    parser.add_argument("--native-process", type=int, help="PID of an isolated Windows UI Automation target")
    discovery = parser.add_mutually_exclusive_group()
    discovery.add_argument("--discover-native", action="store_true", help="List the selected test process's open windows")
    discovery.add_argument("--discover-browser", action="store_true",
                           help="Observe Web routes or the open windows of an isolated CDP instance")
    parser.add_argument("--entry", action="append", default=[], help="Entry path for standalone browser discovery")
    parser.add_argument("--ready-css", help="Wait for a visible marker on each standalone discovery entry")
    parser.add_argument("--control-limit", type=int, choices=range(257), metavar="0–256",
                        help="Maximum controls per discovered native window or browser document; 0 omits controls")
    parser.add_argument("--hmi-registry", type=Path)
    parser.add_argument("--build-file", type=Path)
    parser.add_argument("--surface", action="append", default=[])
    parser.add_argument("--profile", action="append", default=[])
    parser.add_argument("--snapshots", action="store_true")
    parser.add_argument("--web-workers", type=int, choices=range(1, 5), default=1,
                        help="Concurrent workers for standalone Web cases marked parallel_safe")
    parser.add_argument("--require-complete", action="store_true")
    parser.add_argument("--inventory", type=Path, help="Independently reviewed window and profile coverage JSON")
    parser.add_argument("--inventory-only", action="store_true", help="Check coverage registration without launching UI")
    parser.add_argument("--rerun-from", type=Path, help="Run exact failed/blocked pairs from a previous audit.json")
    options = parser.parse_args()
    if options.inventory_only and options.require_complete:
        parser.error("--require-complete requires executing UI cases")
    if options.native_process is not None and not 1 <= options.native_process <= 2147483647:
        parser.error("--native-process requires a positive Windows PID")
    if options.discover_native or options.discover_browser:
        if (options.manifest is not None or options.hmi_registry or options.build_file or options.surface
                or options.profile or options.snapshots or options.web_workers != 1 or options.require_complete
                or options.inventory or options.inventory_only or options.rerun_from):
            parser.error("Discovery cannot be combined with audit options")
    if options.discover_native:
        if (options.native_process is None or options.origin is not None
                or options.cdp is not None or options.entry or options.ready_css is not None):
            parser.error("--discover-native requires a PID and accepts no browser options")
        try:
            return write_native_discovery(options.output, options.native_process,
                                          128 if options.control_limit is None else options.control_limit)
        except OSError as error:
            parser.error(str(error))
    if options.origin:
        parsed = urlsplit(options.origin)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.path not in ("", "/")
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            parser.error("--origin must be an HTTP(S) origin")
    if options.discover_browser:
        from . import browser_discovery

        if not options.origin or options.native_process is not None:
            parser.error("--discover-browser requires --origin and accepts no native PID")
        if len(options.entry) > browser_discovery.PAGE_LIMIT or any(
                not path_only(path) or re.search(r"[\x00-\x20]", path) for path in options.entry):
            parser.error("Browser discovery accepts up to 16 origin-relative entry paths")
        if options.ready_css is not None and not options.ready_css.strip():
            parser.error("--ready-css needs a nonempty selector")
        if options.cdp:
            cdp_endpoint = urlsplit(options.cdp)
            try:
                cdp_port = cdp_endpoint.port
            except ValueError as error:
                parser.error(str(error))
            if (cdp_endpoint.scheme not in {"http", "https"} or
                    cdp_endpoint.hostname not in {"127.0.0.1", "::1", "localhost"} or
                    not cdp_port or
                    cdp_endpoint.username or cdp_endpoint.password or
                    cdp_endpoint.path not in ("", "/") or cdp_endpoint.query or cdp_endpoint.fragment):
                parser.error("Discovery requires the loopback HTTP(S) CDP endpoint of an isolated test instance")
            if options.entry or options.ready_css is not None:
                parser.error("Attached discovery reads existing windows and accepts no navigation options")
        try:
            return write_browser_discovery(options)
        except OSError as error:
            parser.error(str(error))
    if options.manifest is None or options.control_limit is not None or options.entry or options.ready_css is not None:
        parser.error("An audit requires a manifest; discovery options apply only to discovery")
    try:
        manifest_bytes = options.manifest.read_bytes()
        inventory = None
        if options.inventory:
            raw = options.inventory.read_bytes()
            inventory = (json.loads(raw, object_pairs_hook=unique), sha256(raw).hexdigest())
        rerun = None
        if options.rerun_from:
            raw = options.rerun_from.read_bytes()
            rerun = (json.loads(raw, object_pairs_hook=unique), sha256(raw).hexdigest())
        report = audit(
            json.loads(manifest_bytes, object_pairs_hook=unique), options.output, origin=options.origin, cdp=options.cdp,
            native_process=options.native_process,
            registry=load(options.hmi_registry) if options.hmi_registry else None,
            surfaces=options.surface, profiles=options.profile, snapshots=options.snapshots,
            build={"file": options.build_file.name, "sha256": sha256(options.build_file.read_bytes()).hexdigest()}
            if options.build_file else None, manifest_digest=sha256(manifest_bytes).hexdigest(), rerun=rerun,
            web_workers=options.web_workers, inventory=inventory, inventory_only=options.inventory_only,
        )
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))
    summary = {key: report[key] for key in ("counts", "complete", "elapsed_ms", "inventory") if key in report}
    print(json.dumps(summary))
    if "inventory" in report and not report["inventory"]["ready"]:
        return 1
    if options.require_complete and not report["complete"]:
        return 1
    if any(row["selected"] and row["status"] in {"BLOCKED", "FAIL"} for row in report["results"]):
        return 1
    return 0


def write_native_discovery(destination, pid, control_limit):
    destination.mkdir(parents=True, exist_ok=False)
    start = perf_counter()
    try:
        if sys.platform != "win32":
            raise ValueError("Windows discovery requires Python in the interactive Windows session")
        observed = windows.discover(pid, control_limit)
    except TimeoutExpired:
        observed = {"status": "BLOCKED", "issues": ["Windows discovery exceeded its 25-second deadline"], "windows": []}
    except (OSError, ValueError, KeyError, SubprocessError) as error:
        observed = {"status": "BLOCKED", "issues": [str(error)], "windows": []}
    report = {**observed, "schema": "cirven.ui-discovery.v1", "complete": False,
              "requested_pid": pid, "control_limit": control_limit,
              "elapsed_ms": round((perf_counter() - start) * 1000)}
    path = destination / "discovery.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": report["status"], "windows": len(report["windows"]), "complete": False,
                      "elapsed_ms": report["elapsed_ms"], "report": str(path)}))
    return 0 if report["status"] == "OBSERVED" else 1


def write_browser_discovery(options):
    from . import browser_discovery

    options.output.mkdir(parents=True, exist_ok=False)
    start = perf_counter()
    limit = 128 if options.control_limit is None else options.control_limit
    try:
        observed = browser_discovery.discover(options.origin, entries=options.entry, cdp=options.cdp,
                                              control_limit=limit, ready_css=options.ready_css)
    except Exception as error:
        observed = {"status": "BLOCKED", "issues": [f"Browser discovery could not start ({type(error).__name__})"],
                    "windows": [], "skipped_windows": 0}
    report = {**observed, "schema": "cirven.ui-browser-discovery.v1", "complete": False,
              "driver": "cdp" if options.cdp else "web", "control_limit": limit,
              "elapsed_ms": round((perf_counter() - start) * 1000)}
    path = options.output / "discovery.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": report["status"], "windows": len(report["windows"]), "complete": False,
                      "elapsed_ms": report["elapsed_ms"], "report": str(path)}))
    return 0 if report["status"] == "OBSERVED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
