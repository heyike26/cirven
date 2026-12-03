"""Bind the built-in UI audit's business verdict to an approved test action."""

import json
import re

from packages.dynamic_workflow.stage_runtime_json import valid_digest

TOOL = "cirven_ui_audit"
POINTER = "/suite"
APPROVAL_MESSAGE = "须核对完整 UI 验收套件，固定预设、清单摘要及非空的逐项通过结果"
_IDENTIFIER = re.compile(r"[a-z][a-z0-9.-]{0,79}")
_REQUIRED = {"preset", "manifest_sha256", "checks", "verdict"}


def _identifier(value):
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def _unique(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate UI suite field")
    return value


def approved_ui_suite(action):
    args = action.get("arguments")
    if (action.get("method") != "mcp_response" or action.get("tool") != TOOL or action.get("pointer") != POINTER
            or "hardware_readback" in action or not isinstance(args, dict) or args.keys() != {"scenario"}
            or not _identifier(args["scenario"])):
        return None
    raw = action.get("expected_json")
    if not isinstance(raw, str) or len(raw) > 65536:
        return None
    try:
        suite = json.loads(raw, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        return None
    if (not isinstance(suite, dict) or not _REQUIRED <= suite.keys()
            or suite.keys() - _REQUIRED - {"inventory_sha256"} or suite["preset"] != args["scenario"]
            or suite["verdict"] != "pass" or not valid_digest(suite["manifest_sha256"])
            or ("inventory_sha256" in suite and not valid_digest(suite["inventory_sha256"]))):
        return None
    checks = suite["checks"]
    if not isinstance(checks, list) or not checks:
        return None
    seen = set()
    for item in checks:
        if (not isinstance(item, dict) or item.keys() != {"surface", "profile", "status"}
                or not _identifier(item["surface"]) or not _identifier(item["profile"]) or item["status"] != "PASS"):
            return None
        pair = item["surface"], item["profile"]
        if pair in seen:
            return None
        seen.add(pair)
    return suite


def observed_ui_report(suite, result):
    if (not isinstance(result, dict) or result.get("suite") != suite
            or type(result.get("inventory_complete")) is not bool or not valid_digest(result.get("report_sha256"))):
        return None
    if "inventory_sha256" in suite:
        coverage = result.get("inventory")
        if (not isinstance(coverage, dict) or coverage.get("sha256") != suite["inventory_sha256"]
                or coverage.get("ready") is not True or coverage.get("issues") != []):
            return None
    return result["report_sha256"]
