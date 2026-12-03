"""Expose registered UI audit presets to Cirven's approved local MCP connector."""

from argparse import ArgumentParser
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from urllib.parse import urlsplit

from packages.dynamic_workflow.stage_ui_audit import POINTER, TOOL
from .__main__ import audit, identifier, load, unique


def pinned(input_file):
    path = Path(input_file["path"])
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("Choose an ordinary absolute local audit configuration")
    raw = path.read_bytes()
    digest = sha256(raw).hexdigest()
    if digest != input_file["sha256"]:
        raise ValueError("An audit input changed. Review and register its new version.")
    return json.loads(raw, object_pairs_hook=unique), digest


def origin(value, *, cdp=False):
    if value is not None:
        parts = urlsplit(value)
        if (parts.scheme not in {"http", "https"} or parts.hostname not in {"127.0.0.1", "::1", "localhost"}
                or parts.username or parts.password or parts.path not in {"", "/"} or parts.query or parts.fragment):
            raise ValueError("Registered test endpoints must be local HTTP(S) origins")
    if cdp and value is not None and urlsplit(value).port is None:
        raise ValueError("Register the isolated browser's exact CDP port")
    return value


def run_preset(registry, scenario):
    if not identifier(scenario) or scenario not in registry:
        raise ValueError("Unknown registered UI audit preset")
    preset = registry[scenario]
    require_complete = preset.get("require_complete", False)
    if type(require_complete) is not bool:
        raise ValueError("require_complete must be a boolean")
    plan, digest = pinned(preset["manifest"])
    inventory_binding = preset.get("inventory")
    inventory = pinned(inventory_binding) if inventory_binding is not None else None
    registry_binding = preset.get("hmi_registry")
    hmi = pinned(registry_binding)[0] if registry_binding else None
    targets = preset.get("surfaces", [])
    profiles = preset.get("profiles", [])

    def execute(destination):
        report = audit(plan, destination, origin=origin(preset.get("origin")), cdp=origin(preset.get("cdp"), cdp=True),
                       registry=hmi, surfaces=targets, profiles=profiles, manifest_digest=digest,
                       web_workers=preset.get("web_workers", 1), inventory=inventory)
        pinned(preset["manifest"])
        if inventory is not None:
            pinned(inventory_binding)
        if registry_binding:
            pinned(registry_binding)
        return report

    if preset.get("evidence_root"):
        parent = Path(preset["evidence_root"])
        if not parent.is_absolute() or parent.resolve(strict=True) != parent or not parent.is_dir():
            raise ValueError("Register an existing absolute evidence directory")
        destination = parent / (scenario + "-" + uuid4().hex)
        report = execute(destination)
        report_path = str(destination / "audit.json")
        report_digest = sha256((destination / "audit.json").read_bytes()).hexdigest()
    else:
        with TemporaryDirectory(prefix="cirven-ui-audit-") as temp:
            destination = Path(temp) / "run"
            report = execute(destination)
            report_path = None
            report_digest = sha256((destination / "audit.json").read_bytes()).hexdigest()
    selected = [{"surface": row["surface"], "profile": row["profile"], "status": row["status"]}
                for row in report["results"] if row["selected"]]
    passed = bool(selected) and all(row["status"] == "PASS" for row in selected)
    passed = passed and (report["complete"] or not require_complete)
    suite = {"preset": scenario, "manifest_sha256": digest, "checks": selected}
    if inventory is not None:
        suite["inventory_sha256"] = inventory[1]
        passed = passed and report["inventory"]["ready"]
    suite["verdict"] = "pass" if passed else "incomplete"
    result = {
        "suite": suite,
        "inventory_complete": report["complete"], "report_sha256": report_digest, "report_path": report_path,
    }
    if inventory is not None:
        result["inventory"] = report["inventory"]
    return result


def main():
    from mcp.server import MCPServer
    from mcp.types import CallToolResult

    parser = ArgumentParser(description=__doc__)
    parser.add_argument("registry", type=Path)
    presets = load(parser.parse_args().registry)
    if not isinstance(presets, dict) or not presets or not all(map(identifier, presets)):
        parser.error("Register UI audit presets by name")
    server = MCPServer("cirven-ui-audit")

    @server.tool()
    def cirven_ui_audit(scenario: str) -> CallToolResult:
        """Run one registered UI audit preset and return independently observed checks."""
        try:
            return CallToolResult(content=[], structured_content=run_preset(presets, scenario))
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise ValueError(str(error)) from None

    server.run(transport="stdio")


if __name__ == "__main__":
    main()
