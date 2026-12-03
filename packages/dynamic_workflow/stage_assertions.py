"""Bind a host check and its receipt to an exact action in an approved test case."""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from datetime import datetime
from functools import cached_property
from itertools import combinations
from pathlib import PurePosixPath
from typing import NamedTuple
from unicodedata import normalize

from packages.dynamic_workflow.stage_numeric_limits import (
    numeric_intervals, numeric_limits, numeric_rule_key, observed_measurement, unclear_engineering_units, valid_numeric_reading,
)
from packages.dynamic_workflow.stage_runtime_json import distinct_rules, results_match, valid_digest, valid_rules
from packages.dynamic_workflow.stage_browser_observation import METHOD as BROWSER_METHOD, browser_action_valid, browser_receipt_matches
from packages.dynamic_workflow.stage_hmi import TOOL as HMI_TOOL, approved_simulation, simulation_observation
from packages.dynamic_workflow.stage_ui_audit import (
    APPROVAL_MESSAGE as UI_AUDIT_APPROVAL_MESSAGE, POINTER as UI_AUDIT_POINTER, TOOL as UI_AUDIT_TOOL,
    approved_ui_suite,
)
from packages.extensions.schema import safe_member

MANUAL_METHOD = "manual_observation"
MCP_MEASUREMENT_METHOD = "mcp_measurement"
CHECK_KINDS = {"check", "manual_check"}
FILE_CHECK_METHODS = {"python_syntax", "json_valid", "sha256_equals", "text_equals"}
MAX_EXPECTED_SUITE_OUTPUT = 32 * 1024
READBACK_ISSUES = {
    "missing_readback": "MCP 未返回设备编号、采样时间或读值",
    "wrong_device": "MCP 回读设备与已审设备不一致",
    "invalid_sample_time": "MCP 采样时间缺少可核对的时区或格式",
    "invalid_numeric_reading": "MCP 读数必须包含精确数值和单位",
    "connector_error": "MCP 报告本次测量失败",
    "outside_dispatch": "MCP 采样时间不在本次调用的请求与返回之间，请重新采样",
}
TRANSITION_ISSUES = {
    "before_mismatch":"初始状态不符合已审预期，未执行命令",
    "before_read_error":"初始状态读取失败，未执行命令",
    "after_mismatch":"操作后状态不符合已审预期",
    "after_read_error":"操作后状态读取失败",
    "wrong_applied_id":"操作后读回未确认本次命令的关联号",
    "phase_order":"读回和命令的时间顺序无法核对",
}
_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", re.ASCII)


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def action_digest(action):
    return hashlib.sha256(_canonical(action).encode()).hexdigest()


def pointer_tokens(pointer):
    if not isinstance(pointer,str) or not pointer.startswith("/") or len(pointer)>1024 or re.search(r"~(?![01])", pointer):
        raise ValueError("无效的 JSON Pointer")
    return tuple(s.replace("~1", "/").replace("~0", "~") for s in pointer[1:].split("/"))


MCP_READBACK_QUALIFIERS = {"point_id":"measurement_point","condition_id":"operating_condition"}


def readback_descriptor_ok(action):
    if action.get("tool") == HMI_TOOL:
        return False
    plan = action.get("hardware_readback")
    base = {"device_id","device_id_pointer","sample_time_pointer"}
    if not isinstance(plan,dict):
        return False
    qualifiers = [name for name in MCP_READBACK_QUALIFIERS if name in plan]
    optional = {member for name in qualifiers for member in (name,name+"_pointer")}
    if set(plan)!=base | optional or qualifiers and action.get("method")!=MCP_MEASUREMENT_METHOD:
        return False
    identities = [plan["device_id"]]
    pointers = [action["pointer"],plan["device_id_pointer"],plan["sample_time_pointer"]]
    for name in qualifiers:
        identities.append(plan[name])
        pointers.append(plan[name+"_pointer"])
    if not all(readback_identifier(value) for value in identities):
        return False
    try:
        paths = [pointer_tokens(pointer) for pointer in pointers]
    except ValueError:
        return False
    return all(a[:len(b)]!=b and b[:len(a)]!=a for a,b in combinations(paths,2))


def readback_identifier(value):
    return (isinstance(value,str) and 0<len(value)<=160 and bool(value.strip())
            and all(ord(char)>=32 and ord(char)!=127 for char in value))


def _measurement_rules(action, pointer):
    bounds = action.get("numeric_bounds")
    if not isinstance(bounds,list) or not 1<=len(bounds)<=2 or not all(
            isinstance(bound,dict) and set(bound)=={"comparison","bound","unit"} for bound in bounds):
        return []
    rules = [{"pointer":pointer,"kind":"numeric_bound",**bound} for bound in bounds]
    if not valid_rules(rules):
        return []
    if len(rules)==2:
        lower,upper = sorted((numeric_rule_key(rule) for rule in rules),reverse=True)
        if (lower[2]!=upper[2] or lower[1]>upper[1]
                or lower[1]==upper[1] and (lower[0],upper[0])!=(">=","<=")):
            return []
    return rules


def connector_measurement_rules(action):
    return _measurement_rules(action,action.get("pointer"))


def manual_measurement_limits(action):
    if "numeric_bounds" not in action:
        return numeric_limits(action["expected"])
    return {numeric_rule_key(rule):f"{rule['comparison']} {rule['bound']} {rule['unit']}"
            for rule in _measurement_rules(action,"")}


def connector_quantity(value):
    if not isinstance(value,dict) or set(value)!={"value","unit"}:
        return None
    number = value["value"]
    # MCP decodes JSON fractional numbers as floats. Decimal strings preserve threshold edges.
    if type(number) is int and number.bit_length()<=1024:
        number = str(number)
    reading = {"value":number,"unit":value["unit"]}
    return reading if valid_numeric_reading(reading) else None


def measurement_receipt_matches(action, record):
    receipt = record.get("hardware_readback")
    wire = record.get("measurement_wire")
    rules = connector_measurement_rules(action)
    reading = connector_quantity(wire)
    plan = action["hardware_readback"]
    return (reading is not None and rules and record.get("method")==MCP_MEASUREMENT_METHOD
            and record.get("exit_code")==0 and record.get("connector_dispatch_id")
            and record.get("server")==action["server"] and record.get("tool")==action["tool"]
            and record.get("pointer")==action["pointer"]
            and record.get("arguments_sha256")==action_digest(action["arguments"])
            and record.get("expected_sha256")==action_digest(rules)
            and record.get("observed_sha256")==action_digest(wire) and not record.get("readback_issue")
            and isinstance(receipt,dict) and receipt.get("source")=="connector_reported"
            and receipt.get("device_id")==plan["device_id"] and readback_in_window(receipt)
            and all(receipt.get(name)==receipt.get("expected_"+name)==plan[name]
                    for name in MCP_READBACK_QUALIFIERS if name in plan)
            and results_match(rules,receipt.get("numeric_checks"))
            and all(row["measurement"]==reading for row in receipt["numeric_checks"]))


def sample_time(value):
    if isinstance(value,str) and len(value)<=32 and _TIMESTAMP.fullmatch(value):
        try:
            return datetime.fromisoformat(value.replace("Z","+00:00"))
        except ValueError:
            pass
    return None


def readback_in_window(receipt):
    try:
        start, sampled, end = (sample_time(receipt[key]) for key in ("dispatched_at","sampled_at","received_at"))
        return start is not None and sampled is not None and end is not None and start <= sampled <= end
    except (KeyError, TypeError, OverflowError):
        return False


def _json_value(text):
    def pairs(items):
        obj = dict(items)
        if len(obj) != len(items):
            raise ValueError("预期 JSON 包含重复字段")
        return obj
    return _canonical(json.loads(text, object_pairs_hook=pairs))


def transition_values(before, after):
    if any(not isinstance(value,str) or not value.strip() or len(value.encode())>65536 for value in (before,after)):
        raise ValueError("设备转换需要有界的前后 JSON 预期")
    first,last = (_json_value(value) for value in (before,after))
    if first==last or "null" in (first,last):
        raise ValueError("设备转换前后应为可区分的非空状态")
    return first,last


def transition_descriptor_ok(action):
    plan = action.get("transition")
    if not isinstance(plan,dict) or plan.keys()!={"before_expected_json","command_tool","command_arguments",
                                               "request_argument","applied_id_pointer"}:
        return False
    cmd, args, parameter = plan["command_tool"], plan["command_arguments"], plan["request_argument"]
    if (not isinstance(cmd,str) or not cmd.strip() or len(cmd)>256 or cmd in (action.get("tool"), HMI_TOOL, UI_AUDIT_TOOL)
            or action.get("tool") == UI_AUDIT_TOOL
            or not isinstance(args,dict) or not isinstance(parameter,str)
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}",parameter) or parameter in args
            or not readback_descriptor_ok(action)):
        return False
    try:
        transition_values(plan["before_expected_json"],action["expected_json"])
        _canonical(action["arguments"]).encode()
        if len(_canonical({**args,parameter:"f"*32}).encode())>65536:
            return False
        readback=action["hardware_readback"]
        paths = [pointer_tokens(pointer) for pointer in (action["pointer"],readback["device_id_pointer"],
                 readback["sample_time_pointer"],plan["applied_id_pointer"])]
    except (ValueError,TypeError,KeyError,RecursionError):
        return False
    return all(a[:len(b)]!=b and b[:len(a)]!=a for a,b in combinations(paths,2))


def device_command_tools(cases):
    return {(action["server"],action["transition"]["command_tool"])
            for case in cases for action in case.get("actions",[])
            if action["method"]=="mcp_transition"}


def transition_phase_order(before, command, after, *, reconciled=False):
    try:
        stamps = [before["received_at"],command["dispatched_at"]]
        if not reconciled:
            stamps.append(command["received_at"])
        stamps.append(after["dispatched_at"])
        times = [sample_time(stamp) for stamp in stamps]
        return all(value is not None for value in times) and times==sorted(times)
    except (ValueError,TypeError,KeyError,OverflowError):
        return False


def transition_receipt_matches(action, record):
    reconciled = bool(record.get("reconciles_dispatch_id") and record.get("reconciles_operation_id"))
    if record.get("method")!="mcp_transition" or record.get("transition_issue"):
        return False
    if reconciled==bool(record.get("connector_dispatch_id")):
        return False
    try:
        evidence = record["transition_evidence"]
        before, command, after = (evidence[key] for key in ("before","command","after"))
        plan = action["transition"]
        token = command["request_id"]
        if not isinstance(token,str) or not re.fullmatch("[a-f0-9]{32}",token):
            return False
        if reconciled:
            if command["accepted"] is not None or "received_at" in command or record.get("transition_request_id")!=token:
                return False
        elif command["accepted"] is not True:
            return False
        if (record["server"]!=action["server"] or record["read_tool"]!=action["tool"]
                or record["read_arguments_sha256"]!=action_digest(action["arguments"])
                or command["tool"]!=record["tool"] or command["tool"]!=plan["command_tool"]
                or command["arguments_sha256"]!=record["arguments_sha256"]
                or command["arguments_sha256"]!=action_digest({**plan["command_arguments"],plan["request_argument"]:token})
                or after["applied_id_sha256"]!=action_digest(token)
                or not transition_phase_order(before,command,after,reconciled=reconciled)):
            return False
        values = transition_values(plan["before_expected_json"],action["expected_json"])
        return all(
            row["source"]=="connector_reported" and row["device_id"]==action["hardware_readback"]["device_id"]
            and row["observed_sha256"]==row["expected_sha256"]==hashlib.sha256(value.encode()).hexdigest()
            and readback_in_window(row)
            for row,value in zip((before,after),values)
        )
    except (ValueError,KeyError,TypeError,OverflowError):
        return False


def action_meaning(action):
    value = {key:val for key,val in action.items() if key != "id"}
    if value["method"] in ("mcp_response","mcp_transition"):
        value["expected_json"] = _json_value(value["expected_json"])
    if value["method"] == "mcp_transition":
        transition = value["transition"]
        value["transition"] = {**transition,"before_expected_json":_json_value(transition["before_expected_json"])}
    return _canonical(value)


def action_observation(action):
    """Identify the subject and stimulus used for coverage, separately from receipt identity."""
    method = action["method"]
    if method == "container_suite":
        pair = action.get("input_pair")
        inputs = sorted((pair["normal_stdin"], pair["control_stdin"])) if pair else []
        observed = [action["image_id"], action["argv"], inputs]
        if pair and suite_control_argv(action)!=action["argv"]:
            uses = [(action["argv"],pair["normal_stdin"]), (suite_control_argv(action),pair["control_stdin"])]
            observed = [action["image_id"], sorted(uses)]
    elif method in ("mcp_response","mcp_transition",MCP_MEASUREMENT_METHOD):
        observed = [action["server"], action["tool"], action["arguments"], action["pointer"]]
        if method == "mcp_transition":
            plan = action["transition"]
            observed.extend((plan["command_tool"],plan["command_arguments"]))
        elif method == MCP_MEASUREMENT_METHOD:
            method = "mcp_response"
    elif method == MANUAL_METHOD:
        observed = [action["instruction"].strip()]
    elif method == BROWSER_METHOD:
        observed = [action["path"].casefold(), action["page"], action["expected"]]
        if "transition" in action:
            observed.append(action["transition"])
    else:
        observed = [action["path"].casefold()]
    return _canonical([method, observed])


def suite_text_valid(value):
    return isinstance(value, str) and len(value.encode("utf-8")) <= MAX_EXPECTED_SUITE_OUTPUT


def suite_control_argv(action):
    pair = action["input_pair"]
    return [action["argv"][0], *pair["control_args"]] if "control_args" in pair else action["argv"]


def suite_argv_valid(argv):
    return (isinstance(argv,list) and 1<=len(argv)<=128
            and all(isinstance(arg,str) and len(arg)<=4096 and "\x00" not in arg for arg in argv)
            and bool(argv[0].strip()) and not argv[0].startswith("-") and sum(map(len,argv))<=16384)


def suite_output_path(path):
    return (isinstance(path,str) and len(path)<=200 and safe_member(path)
            and not any(part.startswith(".") for part in PurePosixPath(path).parts))


def suite_file_expectations_valid(action, *, allow_json=False, allow_absent=False, allow_continuous=False,
                                  allow_control_continuity=False):
    rows = action.get("output_files")
    if not isinstance(rows,list) or not 1<=len(rows)<=16 or not action.get("subject_path") or not action.get("input_pair"):
        return False
    paths = set()
    for row in rows:
        if not isinstance(row,dict):
            return False
        if "control_absence" in row and (
                not allow_control_continuity or row["control_absence"] != "continuous"
                or row.get("control_sha256", row.get("control_json")) is not None):
            return False
        fields = row.keys()-{"control_absence"}
        if fields-{"normal_absence"}=={"path","normal_sha256","control_sha256"}:
            if "normal_absence" in row and (not allow_continuous or row["normal_absence"]!="continuous"
                                            or row["normal_sha256"] is not None):
                return False
            if not (valid_digest(row["normal_sha256"]) or allow_absent and row["normal_sha256"] is None) or (
                    row["control_sha256"] is not None and not valid_digest(row["control_sha256"])):
                return False
        elif allow_json and fields=={"path","normal_json","control_json"}:
            if not valid_rules(row["normal_json"]) or (
                    row["control_json"] is not None and not valid_rules(row["control_json"])):
                return False
        else:
            return False
        path = row["path"]
        if not suite_output_path(path) or path.casefold() in paths:
            return False
        paths.add(path.casefold())
    return True


def suite_file_observations_match(rows, observations, *, control=False):
    if not isinstance(observations,list) or len(rows)!=len(observations):
        return False
    side = "control" if control else "normal"
    for row, actual in zip(rows,observations):
        path = row["path"]
        if (rules := row.get(side+"_json")) is not None:
            if (not isinstance(actual,dict) or set(actual)!={"path","state","sha256","json_checks"}
                    or actual["path"]!=path or actual["state"]!="present" or not valid_digest(actual["sha256"])
                    or not results_match(rules,actual["json_checks"])):
                return False
        else:
            digest = row.get(side+"_sha256")
            expected = {"path":path,"state":"absent"} if digest is None else {
                "path":path,"state":"present","sha256":digest,
            }
            if row.get(side+"_absence")=="continuous":
                expected["continuity"] = "maintained"
            if actual!=expected:
                return False
    return True


def suite_files_distinguish(action):
    for row in action.get("output_files",[]):
        if "normal_json" in row:
            if distinct_rules(row["normal_json"],row["control_json"]):
                return True
        elif row["normal_sha256"]!=row["control_sha256"]:
            return True
    return False


def suite_input_pair_valid(action, *, require_streams=False, extended_contrast=False):
    pair = action.get("input_pair")
    fields = {"normal_stdin", "control_stdin", "control_expected_output", "control_exit_code"}
    optional = {"control_expected_stderr"} if require_streams else set()
    if extended_contrast:
        optional.add("control_args")
    if not isinstance(pair,dict) or fields != pair.keys()-optional:
        return False
    if "control_args" in pair and (not isinstance(pair["control_args"],list) or not suite_argv_valid(suite_control_argv(action))):
        return False
    normal, control, expected = (pair[key] for key in ("normal_stdin","control_stdin","control_expected_output"))
    code = pair["control_exit_code"]
    if (type(code) is not int or not 0<=code<=255 or code in (124,125,126,127)
            or not all(map(suite_text_valid,(normal,control,expected)))
            or (normal==control and suite_control_argv(action)==action["argv"])):
        return False
    if not require_streams:
        return bool(expected.strip()) and expected!=action.get("expected_output")
    diagnostic = pair.get("control_expected_stderr","")
    nominal = (action.get("expected_output"),action.get("expected_stderr",""),0)
    if extended_contrast:
        return suite_text_valid(diagnostic) and ((expected,diagnostic,code)!=nominal or suite_files_distinguish(action))
    return (suite_text_valid(diagnostic) and bool(expected.strip() or diagnostic.strip())
            and (expected,diagnostic)!=nominal[:2])


def suite_subject_path_valid(path, argv):
    return (isinstance(path,str) and safe_member(path) and
            not any(part.startswith(".") for part in path.split("/")) and
            bool(argv) and argv[0]=="./"+path)


def case_action_issues(case, *, require_streams=False, extended_contrast=False, json_outputs=False,
                       engineering=False, intervals=False, allow_absent=False, allow_continuous=False,
                       allow_control_continuity=False):
    actions = case.get("actions", [])
    if len({a["id"] for a in actions}) != len(actions):
        return [f"{case['id']} 的验收动作编号重复"]
    try:
        invocations = set()
        for action in actions:
            method = action["method"]
            if action.get("tool") == HMI_TOOL and approved_simulation(action) is None:
                return [f"{case['id']} / {action['id']} 须明确使用模拟器场景、屏幕尺寸、前后状态和画面变化预期"]
            if action.get("tool") == UI_AUDIT_TOOL and approved_ui_suite(action) is None:
                return [f"{case['id']} / {action['id']} {UI_AUDIT_APPROVAL_MESSAGE}"]
            if method in ("mcp_response","mcp_transition"):
                if method=="mcp_transition" and not transition_descriptor_ok(action):
                    return [f"{case['id']} / {action['id']} 须提供独立读回、不同的前后状态及宿主生成的命令关联号"]
                pointer_tokens(action["pointer"])
                if "hardware_readback" in action and not readback_descriptor_ok(action):
                    return [f"{case['id']} / {action['id']} 的设备编号、采样时间和读值需要各自独立的回读字段"]
                expected = _json_value(action["expected_json"])
                if "hardware_readback" in action and expected=="null":
                    return [f"{case['id']} / {action['id']} 的设备回读需要明确的非空预期读值"]
                if len(expected.encode()) > 65536 or len(_canonical(action["arguments"]).encode()) > 65536:
                    raise ValueError
            elif method == MANUAL_METHOD and engineering:
                expected = action["expected"]
                expected_limits = numeric_limits(expected,engineering=True)
                approved_limits = manual_measurement_limits(action)
                invalid = []
                if intervals:
                    ranges, invalid = numeric_intervals(expected)
                    expected_limits.update({bound:label for pair,label in ranges.items() for bound in pair})
                if (invalid or unclear_engineering_units(expected)
                        or approved_limits.keys()!=expected_limits.keys()
                        or ("numeric_bounds" in action and not approved_limits)):
                    return [f"{case['id']} / {action['id']} 的人工实测须冻结匹配预期的同量纲数值边界"]
            elif method == MCP_MEASUREMENT_METHOD:
                if (not readback_descriptor_ok(action) or not connector_measurement_rules(action)
                        or len(_canonical(action["arguments"]).encode())>65536):
                    return [f"{case['id']} / {action['id']} 须指定独立的设备、采样时间及读数，并提供有效的同量纲数值界限"]
            elif method == "container_suite":
                if not suite_argv_valid(action["argv"]):
                    raise ValueError
                if "output_files" in action and not suite_file_expectations_valid(
                    action,allow_json=json_outputs,allow_absent=allow_absent,allow_continuous=allow_continuous,
                    allow_control_continuity=allow_control_continuity,
                ):
                    return [f"{case['id']} / {action['id']} 的输出文件须使用唯一项目相对路径及有效的双组核对规则"]
                if "expected_output" in action:
                    expected = action["expected_output"]
                    if not suite_text_valid(expected) or (not expected.strip() and not action.get("output_files")):
                        return [f"{case['id']} / {action['id']} 需要不超过 32 KiB 的非空可观察输出"]
                    invocation = action_meaning({k:v for k,v in action.items()
                                                 if k not in ("expected_output","expected_stderr","input_pair","subject_path","output_files")})
                    if invocation in invocations:
                        return [f"{case['id']} / {action['id']} 与同用例的容器命令重复，请分配不同的可执行输入"]
                    invocations.add(invocation)
                if require_streams and not suite_text_valid(action.get("expected_stderr", "")):
                    return [f"{case['id']} / {action['id']} 的标准错误预期须不超过 32 KiB"]
                if "input_pair" in action and not suite_input_pair_valid(
                        action, require_streams=require_streams, extended_contrast=extended_contrast):
                    needed = ("不同的输入或参数及可区分的输出、诊断或退出码" if extended_contrast
                              else "不同的两组标准输入和不同的可观察输出")
                    return [f"{case['id']} / {action['id']} 需要{needed}"]
                if "subject_path" in action and not suite_subject_path_valid(action["subject_path"],action["argv"]):
                    return [f"{case['id']} / {action['id']} 的命令必须直接启动指定的项目产物"]
            elif method == BROWSER_METHOD:
                if not browser_action_valid(action):
                    return [f"{case['id']} / {action['id']} 须指定已审 UTF-8 HTML 路径、页面与可见文字预期"]
            elif method != MANUAL_METHOD:
                if not safe_member(action["path"]) or any(seg.startswith(".") for seg in action["path"].split("/")):
                    raise ValueError
                if method in ("json_valid","python_syntax") and action["expected"] != "":
                    raise ValueError
                if method == "sha256_equals" and not re.fullmatch(r"[a-f0-9]{64}", action["expected"]):
                    raise ValueError
        if len({action_meaning({key:value for key,value in action.items() if key!="hardware_readback"})
                for action in actions}) != len(actions):
            return [f"{case['id']} 的验收动作内容重复"]
    except (TypeError, ValueError, RecursionError):
        return [f"{case['id']} 的验收动作需要有效的目标、参数和明确预期"]
    return []


def resolve_case_action(ctx, case_id, *, approved_fields=(), **observed):
    if observed.get("method") == MANUAL_METHOD:
        raise ValueError("人工实测只能由当前阶段的用户登记")
    cases = ctx.get("approved_by_kind", {}).get("cases", {}).get("items", [])
    matches = [case for case in cases if case.get("id") == case_id]
    if len(matches) != 1:
        raise ValueError("用例编号不在本节点已审测试集内或存在歧义")
    try:
        wanted = action_meaning(observed)
        matched = [action for action in matches[0].get("actions", [])
                   if action_meaning({key:value for key,value in action.items() if key not in approved_fields})==wanted]
    except (KeyError, ValueError, TypeError, RecursionError) as exc:
        raise ValueError("无法识别已审用例的验收动作") from exc
    if len(matched) != 1:
        raise ValueError("测试目标、命令或预期与本用例已审动作不一致")
    return matched[0]


def bind_case_action(ctx, case_id, **observed):
    action = resolve_case_action(ctx, case_id, **observed)
    return {"action_id":action["id"],"action_sha256":action_digest(action)}


_VERDICT_LABEL = re.compile(
    r"^(?:actualresult|testresult|actualobservation|observation|result|"
    r"实测观察|实测结果|实际观察|实际结果|测试结果|测试结论|观察|结果|结论)"
)
_VERDICT_ONLY = {
    "", "ok", "pass", "passed", "testpassed", "allpassed", "success", "successful",
    "working", "works", "worksasexpected", "asexpected", "matchesexpected",
    "normal", "verified", "done", "fail", "failed", "testfailed",
    "notrun", "nottested", "notexecuted", "notverified", "pending", "none", "na", "tbd",
    "通过", "已通过", "测试通过", "全部通过", "验收通过", "正常", "运行正常", "结果正常",
    "成功", "执行成功", "已验证", "合格", "符合预期", "符合要求", "与预期一致", "与预期相符", "无异常",
    "失败", "测试失败", "不通过", "未通过", "未测", "未测试", "未执行", "未执行测试", "未复测",
    "未验证", "未观察", "待测", "待验证", "受阻", "略", "无",
}
_OBSERVATION_LABEL = re.compile(
    r"^(?:(?P<actual>实测观察|实测结果|实际观察|实际结果|实测|实际|observed(?: result)?|"
    r"actual(?: result| observation)?|observation)|"
    r"(?P<context>预期(?:结果|输出)?|计划(?:操作)?|原因|环境|expected(?: result| output)?(?: only)?|"
    r"plan(?:ned steps?)?|reason|environment)|(?:结论|状态|结果|测试结果|status|(?:test )?result))\s*:\s*"
)
_NOT_PERFORMED = re.compile(
    r"^(?:(?:本次|此次|当前|此|该)?\s*(?:测试(?:用例)?|实测|验收|检查|用例|动作)?\s*"
    r"(?:(?:仍|暂)?(?:尚未|还未|未能|未|没有|无法)\s*"
    r"(?:(?:执行|运行|进行|做)(?:本次|该)?(?:测试|用例|检查|动作)?|实测|复测|测试|验证|观察)|"
    r"(?:已)?跳过(?:本次|该)?(?:测试|用例|检查|动作))"
    r"(?=$|[\s:(]|因|由于)|"
    r"(?:(?:(?:this |the |current )?test(?: case)? )?(?:(?:was |has been |has |did |could )?"
    r"(?:not|never) |(?:wasn|hasn|didn|couldn)['’]t )(?:yet )?(?:been )?|"
    r"no (?:test(?: case)?|check|measurement) (?:(?:was|has been) )?)"
    r"(?:run|executed?|perform(?:ed)?|test(?:ed)?|verif(?:y|ied)|observ(?:e|ed))\b)"
    r"|^(?:(?:this |the |current )?test(?: case)? (?:was |has been )?skipped\b|"
    r"skipped(?=$|\s*:| due to\b| because\b))"
)
_PAST_OBSERVATION = re.compile(r"^(?:上次|此前|之前|上一轮)\s*|^(?:last|previous) (?:time|run|test)\b\s*")
_OBSERVATION_CLAUSES = re.compile(r"[,。.!?;、\r\n]+")
_OBSERVATION_FORMAT = str.maketrans("", "", "\u200b\u200c\u200d\ufeff")


def _bare_manual_verdict(value):
    compact = "".join(character for character in value if character.isalnum())
    return compact in _VERDICT_ONLY or _VERDICT_LABEL.sub("", compact, count=1) in _VERDICT_ONLY


def manual_observation_issue(value):
    """A pass needs a current observation without an explicit non-execution claim."""
    if isinstance(value, str):
        normalized = normalize("NFKC", value).casefold().translate(_OBSERVATION_FORMAT)
        in_context = False
        observed = False
        for clause in _OBSERVATION_CLAUSES.split(normalized):
            clause = clause.strip().lstrip("-*•> ")
            if label := _OBSERVATION_LABEL.match(clause):
                if label["actual"] or label["context"]:
                    in_context = bool(label["context"])
                clause = clause[label.end():]
            if _NOT_PERFORMED.match(clause):
                return "记录写明本次没有执行测试。请如实登记受阻，完成后填写实际看到的结果。"
            if (past := _PAST_OBSERVATION.match(clause)) and _NOT_PERFORMED.match(clause[past.end():]):
                continue
            observed |= not in_context and not _bare_manual_verdict(clause)
        if observed and not _bare_manual_verdict(normalized):
            return None
    return "请记录实际看到的状态、读数或输出。单独填写通过、PASS 或符合预期不能作为实测依据。"


def passing_check(record):
    if record.get("kind") == "manual_check":
        return (record.get("status") == "passed" and record.get("source") == "local_user"
                and not manual_observation_issue(record.get("observation")) and bool(record.get("environment")))
    return record.get("status") == "passed" and type(record.get("exit_code")) is int and record["exit_code"] == 0


def check_identity(record):
    if record.get("action_sha256"):
        return record.get("case_id"), record["action_sha256"]
    return tuple(record.get(field) for field in (
        "case_id","path","method","server","tool","pointer","arguments_sha256",
        "expected_sha256","argv_sha256","image_id"))


def _latest_action_records(records):
    return {(r.get("case_id"), r.get("action_id"), r.get("action_sha256")): r
            for r in records if r.get("kind") in CHECK_KINDS}


def _stderr_receipt_matches(record, expected):
    stderr = record.get("stderr")
    checksum = hashlib.sha256(expected.encode("utf-8")).hexdigest()
    return (isinstance(stderr, dict) and stderr.get("matches") is True and stderr.get("truncated") is False
            and stderr.get("expected_sha256") == checksum and stderr.get("observed_sha256") == checksum)


def _action_record(latest, case, action, *, require_streams=False):
    record = latest.get((case["id"], action["id"], action_digest(action)))
    if record is None:
        return None
    if action["method"] == MANUAL_METHOD:
        if record.get("kind") != "manual_check" or record.get("case_sha256") != action_digest(case):
            return None
        if record.get("status") == "passed":
            from packages.dynamic_workflow.stage_display_behavior import manual_display_observation_matches
            if not manual_display_observation_matches(action, record.get("observation")):
                return None
        if record.get("status") != "blocked" and (bounds := manual_measurement_limits(action)):
            try:
                measurement, verdict = observed_measurement(bounds,record.get("observation"))
            except ValueError:
                return None
            if record.get("numeric_measurement") != measurement or record.get("status") != verdict:
                return None
        return record
    if record.get("kind") != "check":
        return None
    if action.get("tool") == UI_AUDIT_TOOL and record.get("status") == "passed":
        suite = approved_ui_suite(action)
        if suite is None:
            return None
        expected = action_digest(suite)
        if (record.get("method") != "mcp_response" or record.get("tool") != UI_AUDIT_TOOL
                or record.get("pointer") != UI_AUDIT_POINTER or not record.get("connector_dispatch_id")
                or record.get("expected_sha256") != expected or record.get("observed_sha256") != expected
                or ("ui_audit_report_sha256" in record and not valid_digest(record["ui_audit_report_sha256"]))):
            return None
    if action.get("tool") == HMI_TOOL and record.get("status") == "passed":
        simulation = approved_simulation(action)
        if simulation is None:
            return None
        observed = simulation_observation(simulation, record.get("simulator_observation"))
        expected = hashlib.sha256(_json_value(action["expected_json"]).encode()).hexdigest()
        if (record.get("method") != "mcp_response" or not record.get("connector_dispatch_id")
                or record.get("hardware_readback") is not None
                or record.get("simulator_reference_frames") != simulation.get("reference_frames")
                or record.get("observed_sha256") != expected or record.get("expected_sha256") != expected
                or observed is None or _canonical(observed) != _canonical(simulation)):
            return None
    if action["method"]=="mcp_transition":
        if record.get("status")=="passed" and not transition_receipt_matches(action,record):
            return None
    elif action["method"]==MCP_MEASUREMENT_METHOD:
        if record.get("status")=="passed" and not measurement_receipt_matches(action,record):
            return None
    elif "hardware_readback" in action and record.get("status")=="passed":
        receipt = record.get("hardware_readback")
        expected = hashlib.sha256(_json_value(action["expected_json"]).encode()).hexdigest()
        if (record.get("method")!="mcp_response" or not record.get("connector_dispatch_id")
                or record.get("readback_issue") or not isinstance(receipt,dict)
                or receipt.get("source")!="connector_reported"
                or receipt.get("device_id")!=action["hardware_readback"]["device_id"]
                or not readback_in_window(receipt) or record.get("observed_sha256")!=expected
                or record.get("expected_sha256")!=expected):
            return None
    if action["method"] == BROWSER_METHOD and record.get("status") == "passed":
        if not browser_receipt_matches(action, record):
            return None
    if "expected_output" in action and record.get("status")=="passed":
        expected = hashlib.sha256(action["expected_output"].encode("utf-8")).hexdigest()
        if (record.get("method")!="container_suite" or record.get("output_matches") is not True
                or record.get("output_truncated") is not False
                or record.get("expected_output_sha256")!=expected or record.get("observed_output_sha256")!=expected):
            return None
        if require_streams and (record.get("limit") is not None
                                or not _stderr_receipt_matches(record, action.get("expected_stderr", ""))):
            return None
        pair, contrast = action.get("input_pair"), record.get("control")
        if pair and not isinstance(contrast,dict):
            return None
        if subject_path := action.get("subject_path"):
            subject = record.get("subject")
            if not isinstance(subject,dict) or subject.get("path")!=subject_path:
                return None
            if pair and contrast.get("subject")!=subject:
                return None
        if pair:
            if output_files := action.get("output_files"):
                if not (suite_file_observations_match(output_files,record.get("output_files"))
                        and suite_file_observations_match(output_files,contrast.get("output_files"),control=True)):
                    return None
            if ("control_args" in pair or "argv_sha256" in contrast) and (
                    record.get("argv_sha256")!=action_digest(action["argv"])
                    or contrast.get("argv_sha256")!=action_digest(suite_control_argv(action))):
                return None
            control_expected = hashlib.sha256(pair["control_expected_output"].encode("utf-8")).hexdigest()
            if (record.get("input_sha256")!=hashlib.sha256(pair["normal_stdin"].encode("utf-8")).hexdigest()
                    or contrast.get("input_sha256")!=hashlib.sha256(pair["control_stdin"].encode("utf-8")).hexdigest()
                    or contrast.get("output_matches") is not True or contrast.get("output_truncated") is not False
                    or contrast.get("expected_output_sha256")!=control_expected
                    or contrast.get("observed_output_sha256")!=control_expected
                    or type(contrast.get("exit_code")) is not int or contrast["exit_code"]!=pair["control_exit_code"]
                    or contrast.get("expected_exit_code")!=pair["control_exit_code"]
                    or contrast.get("limit") is not None
                    or (require_streams and not _stderr_receipt_matches(contrast, pair.get("control_expected_stderr", "")))):
                return None
    return record


def action_receipts(case, records, *, require_streams=False):
    """Select the same latest action receipts used by the approval gate."""
    latest = _latest_action_records(records)
    return {action["id"]: _action_record(latest, case, action, require_streams=require_streams)
            for action in case.get("actions", [])}


class TestEvidence:
    """Correlate passing actions with the current visible and approved inputs."""

    def __init__(self, records, upstream, visible, subjects=None, *, require_streams=False):
        self.latest = _latest_action_records(records)
        self.approved = {row["path"].casefold():(row["path"], row["sha256"])
                         for row in upstream if row.get("kind") == "file"}
        self.read_visible = visible
        self.subjects = subjects or {}
        self.require_streams = require_streams

    @cached_property
    def visible(self):
        try:
            return {row["path"].casefold():(row["path"], row["sha256"]) for row in self.read_visible()}
        except ValueError:
            return None

    @cached_property
    def visible_manifest(self):
        return (len(self.visible), action_digest(sorted(self.visible.values())))

    def action_issue(self, action, record):
        method = action["method"]
        if method not in FILE_CHECK_METHODS and method not in ("container_suite", BROWSER_METHOD):
            return None
        if self.visible is None:
            return "当前测试输入无法核对，请检查后复测"
        if method == "container_suite":
            if path := action.get("subject_path"):
                expected = self.subjects.get(path)
                if not expected or expected!=record.get("subject"):
                    return "实际执行产物的来源与当前开发审批不一致，请按当前版本复测"
            if any(self.visible.get(key) != value for key, value in self.approved.items()):
                return "测试环境覆盖了已审文件，请恢复已审版本后复测"
            count, checksum = self.visible_manifest
            if (record.get("input_file_count"), record.get("source_manifest_sha256")) != (count, checksum):
                return "容器测试的输入清单已变化或缺少摘要，请复测"
            return None
        if method == BROWSER_METHOD and (
                not self.subjects.get(action["path"]) or self.subjects[action["path"]] != record.get("browser_subject")):
            return "浏览器实测的 HTML 与当前开发审批不一致，请按当前版本复测"
        key = action["path"].casefold()
        current = self.visible.get(key)
        if key in self.approved and current != self.approved[key]:
            return "被测文件覆盖了已审版本，请恢复已审版本后复测"
        if current != (record.get("path"), record.get("sha256")):
            return "被测文件已变化或缺少摘要，请复测"
        return None

    def passing_record(self, case, action):
        record = _action_record(self.latest, case, action, require_streams=self.require_streams)
        return record if record and passing_check(record) else None

    def stale_cases(self, cases):
        issues = {}
        for case in cases:
            for action in case.get("actions", []):
                record = self.passing_record(case, action)
                if record and (issue := self.action_issue(action, record)):
                    issues.setdefault(case["id"], []).append(f"{case['id']} / {action['id']} {issue}")
        return issues


class TestingProgress(NamedTuple):
    completed_cases: int
    passed_actions: int
    total_actions: int
    pending: tuple[str, ...]


def testing_progress(cases, records, upstream, visible, subjects=None, *, require_streams=False):
    """Count planned actions and complete cases against the current inputs."""
    evidence = TestEvidence(records, upstream, visible, subjects, require_streams=require_streams)
    case_ids = Counter(case["id"] for case in cases)
    completed = passed = total = 0
    pending = []
    for case in cases:
        actions = case.get("actions", [])
        total += len(actions)
        before = passed
        for action in actions:
            record = evidence.passing_record(case, action) if case_ids[case["id"]]==1 else None
            if record and not evidence.action_issue(action, record):
                passed += 1
            else:
                pending.append(f'{case["id"]} / {action["id"]}')
        if actions and passed-before==len(actions):
            completed += 1
    return TestingProgress(completed,passed,total,tuple(pending))


def count_passing_cases(cases, records, upstream, visible, subjects=None, *, require_streams=False):
    return testing_progress(cases,records,upstream,visible,subjects,require_streams=require_streams).completed_cases


class DevelopmentEvidence:
    """Read the latest completion, source and build receipts for one stage."""

    def __init__(self, records, upstream=(), *, visible=None, unverified=()):
        self.files = {row["id"]:row for row in records if row.get("kind")=="file"}
        self.file_heads = {row["path"].casefold():row["id"] for row in self.files.values()}
        self.closures = {row["design_id"]:row for row in records if row.get("kind")=="design_item"}
        self.builds = {row["design_id"]:row for row in records if row.get("kind")=="build"}
        self.sources = {row["path"].casefold():(row["path"],row["sha256"])
                        for row in [*upstream,*self.files.values()] if row.get("kind")=="file"}
        self.read_visible = visible
        self.unverified = frozenset(unverified)

    @cached_property
    def current_sources(self):
        if self.read_visible is None:
            return self.sources
        return {row["path"].casefold():(row["path"],row["sha256"]) for row in self.read_visible()}

    def completion_issue(self, ident, refs=None, *, design=None):
        close = self.closures.get(ident, {})
        if (not close.get("file_refs") or close.get("status")=="failed" or close.get("id") in self.unverified or
                (refs is not None and close["id"] not in refs)):
            return f"{ident} 缺少设计项完成回执及文件版本"
        for ref in close["file_refs"]:
            record = self.files.get(ref)
            if not record or ref in self.unverified or self.file_heads[record["path"].casefold()]!=ref:
                return f"{ident} 对应的文件已变化，请核对并重新完成此项"
        if design is not None:
            return design_output_issue(design, (self.files[ref]["path"] for ref in close["file_refs"]))
        return None

    def build_issue(self, ident, recipe, *, generated=None, verify_source_heads=True):
        record = self.builds.get(ident, {})
        close = self.closures.get(ident, {})
        if (record.get("status")!="passed" or record.get("id") in self.unverified
                or type(record.get("exit_code")) is not int or record["exit_code"]!=0
                or record.get("descriptor_sha256")!=action_digest(recipe) or record.get("image_id")!=recipe["image_id"]
                or record.get("argv_sha256")!=action_digest(recipe["argv"])):
            return f"{ident} 缺少与已审构建命令、镜像和输出合同一致的成功回执"
        manifest = record.get("source_files")
        if (not isinstance(manifest,list) or record.get("source_manifest_sha256")!=action_digest(manifest)
                or any(not isinstance(pair,(list,tuple)) or len(pair)!=2 or not isinstance(pair[0],str)
                       or (verify_source_heads and generated is None and self.sources.get(pair[0].casefold())!=tuple(pair))
                       for pair in manifest)):
            return f"{ident} 构建时使用的输入文件版本已变化，请根据最终源码重新构建"
        if generated is not None:
            try:
                current = build_input_manifest(self.current_sources,recipe,generated)
            except ValueError:
                return f"{ident} 无法核对完整的构建输入，请检查已审清单后重新构建"
            if current!=manifest:
                previous = dict(manifest)
                latest = dict(current)
                changed = sorted(key for key in previous.keys() | latest.keys() if previous.get(key)!=latest.get(key))
                return f"{ident} 构建输入清单已变化，请重新构建："+"、".join(changed[:8])
        outputs = record.get("outputs",[])
        ids = {output.get("id") for output in outputs}
        paths = {output.get("path") for output in outputs}
        if (len(outputs)!=len(recipe["outputs"]) or paths!=set(recipe["outputs"])
                or ids != set(record.get("file_refs",[])) or not ids <= set(close.get("file_refs",[]))):
            return f"{ident} 的已审构建输出尚未全部关联到开发完成回执"
        for output in outputs:
            row = self.files.get(output.get("id"),{})
            if (output.get("id") in self.unverified or row.get("path")!=output.get("path")
                    or row.get("sha256")!=output.get("sha256")):
                return f"{ident} 的构建文件版本与回执不匹配"
            if generated is not None and self.current_sources.get(row["path"].casefold())!=(row["path"],row["sha256"]):
                return f"{ident} 的构建输出 {row['path']} 已变化，请重新构建"
        return None


def file_matches_design(path, design):
    root = PurePosixPath(design["directory"].replace("\\","/")).as_posix().casefold()
    key = path.casefold()
    return key == root or key.startswith(root+"/") or key in {
        output.casefold() for output in design.get("build",{}).get("outputs",[])
    }


def planned_design_files(design):
    return list(dict.fromkeys([*design.get("implementation_files", []), *design.get("build", {}).get("outputs", [])]))


def design_output_issue(design, paths):
    ident = design["id"]
    if "implementation_files" in design:
        evidence = set(paths)
        missing = [path for path in planned_design_files(design) if path not in evidence]
        if missing:
            suffix = f"（另有 {len(missing)-8} 个）" if len(missing) > 8 else ""
            return f"{ident} 缺少必交文件的当前回执：" + "、".join(missing[:8]) + suffix
    elif not any(file_matches_design(path, design) for path in paths):
        return f"{ident} 缺少设计落点 {design['directory']} 的实际输出文件"
    return None


def count_complete_design_items(designs, records, upstream=(), *, require_design_output=False,
                                exact_build_inputs=False, visible=None, outputs_valid=None):
    """Count current development evidence before the model returns its report."""
    evidence = DevelopmentEvidence(records,upstream,visible=visible)
    generated = build_output_paths(designs) if exact_build_inputs else None
    design_ids = Counter(row["id"] for row in designs)
    return sum(design_ids[row["id"]]==1 and not evidence.completion_issue(
                   row["id"],design=row if require_design_output else None)
               and (not row.get("build") or not evidence.build_issue(row["id"],row["build"],generated=generated))
               and (outputs_valid is None or outputs_valid(evidence,row["id"]))
               for row in designs)


def apply_manual_checks(artifact, approved_by_kind, records, *, stage_records, require_streams=False):
    """Project the same latest human observations into each affected result."""
    cases = {c["id"]: c for c in approved_by_kind.get("cases", {}).get("items", [])}
    latest = _latest_action_records(records)
    manual_refs = {r["id"] for r in stage_records if r.get("kind") == "manual_check"}
    for row in artifact["items"]:
        case = cases.get(row["case_id"], {})
        actions = case.get("actions", [])
        if not any(action["method"] == MANUAL_METHOD for action in actions):
            continue
        refs = [ref for ref in row["evidence_refs"] if ref not in manual_refs]
        checks = [_action_record(latest, case, action, require_streams=require_streams) for action in actions]
        refs.extend(r["id"] for r in checks if r and r.get("kind") == "manual_check")
        row["evidence_refs"] = refs
        statuses = {r["status"] for r in checks if r}
        if "failed" in statuses:
            row["status"] = "failed"
        elif "blocked" in statuses:
            row["status"] = "blocked"
        elif all(r and r["id"] in refs and passing_check(r) for r in checks):
            row["status"] = "passed"
        else:
            row["status"] = "not_run"


SUITE_RESULT_UNCONFIRMED = "本次容器检查结果未确认，请复测"


class CaseReceiptFinding(NamedTuple):
    case_id: str
    action_id: str | None
    action_sha256: str | None
    detail: str
    unconfirmed_suite: bool = False

    @property
    def message(self):
        target = f"{self.case_id} / {self.action_id}" if self.action_id else self.case_id
        return f"{target} {self.detail}"


def case_receipt_findings(artifact, approved_by_kind, records, *, require_streams=False):
    """Identify the exact approved action with missing or insufficient evidence."""
    cases = {c["id"]: c for c in approved_by_kind.get("cases", {}).get("items", [])}
    latest = _latest_action_records(records)
    problems = []
    for result in artifact["items"]:
        case = cases.get(result["case_id"], {})
        actions = case.get("actions", [])
        refs = set(result.get("evidence_refs", []))
        if not actions:
            problems.append(CaseReceiptFinding(result["case_id"], None, None, "尚无已审验收动作，不能签为测试通过"))
        for action in actions:
            record = _action_record(latest, case, action, require_streams=require_streams)
            if not record or record["id"] not in refs or not passing_check(record):
                detail = "尚缺最新的对应通过回执"
                unconfirmed_suite = (action["method"]=="container_suite" and record is not None
                                     and record.get("status")=="unconfirmed")
                if action["method"]==MANUAL_METHOD and manual_measurement_limits(action):
                    detail = "实测值未通过已审数值判据" if record and record.get("status")=="failed" else "尚缺对应已审数值判据的通过实测"
                elif (action["method"]==MANUAL_METHOD and record and record.get("status")=="passed"
                      and (issue := manual_observation_issue(record.get("observation")))):
                    detail = issue
                elif action["method"]=="mcp_transition":
                    issue = (record or {}).get("transition_issue")
                    detail = TRANSITION_ISSUES.get(issue,READBACK_ISSUES.get(issue,"尚缺本次设备转换的完整通过回执"))
                elif action["method"]==MCP_MEASUREMENT_METHOD:
                    detail = READBACK_ISSUES.get((record or {}).get("readback_issue"),
                             "设备读数未通过已审核数值判据" if record and record.get("status")=="failed"
                             else "尚缺本次设备调用的数值通过回执")
                elif "hardware_readback" in action:
                    detail = READBACK_ISSUES.get((record or {}).get("readback_issue"),
                                                "尚缺与已审设备及本次调用匹配的回读通过回执")
                elif unconfirmed_suite:
                    detail = SUITE_RESULT_UNCONFIRMED
                elif record and record.get("limit")=="preexisting_output":
                    detail = "测试开始前输出位置已有文件或无法安全核查"
                elif record and record.get("output_files_match") is False:
                    detail = "正常运行实际生成的文件与已审预期不符"
                elif record and isinstance(record.get("control"),dict) and record["control"].get("output_files_match") is False:
                    detail = "对照运行实际生成的文件与已审预期不符"
                elif record and record.get("limit")=="unconfirmed_subject":
                    detail = "启动器未确认实际执行的已审程序"
                elif record and record.get("output_matches") is False:
                    detail = "实际容器输出缺失、不同或被截断"
                elif record and isinstance(record.get("stderr"),dict) and record["stderr"].get("matches") is False:
                    detail = "实际容器标准错误与已审预期不同或被截断"
                elif record and (control := record.get("control")) and isinstance(control.get("stderr"),dict) and (
                        control["stderr"].get("matches") is False):
                    detail = "对照输入的实际标准错误与已审预期不同或被截断"
                elif record and (control := record.get("control")) and (
                        not control.get("output_matches") or control.get("exit_code")!=control.get("expected_exit_code")
                        or control.get("limit") is not None):
                    detail = "对照输入的实际输出或退出状态与预期不符"
                problems.append(CaseReceiptFinding(result["case_id"], action["id"], action_digest(action),
                                                   detail, unconfirmed_suite))
    return problems


def case_receipt_issues(artifact, approved_by_kind, records, *, require_streams=False):
    """Each approved action needs the latest passing evidence of its own kind."""
    return [finding.message for finding in case_receipt_findings(
        artifact, approved_by_kind, records, require_streams=require_streams)]


def build_output_paths(designs):
    return {path.casefold() for row in designs for path in row.get("build",{}).get("outputs",[])}


def build_input_manifest(visible, recipe, generated):
    """Select exactly the workspace files the build is allowed to read."""
    if "inputs" not in recipe:
        return [list(pair) for key,pair in sorted(visible.items(),key=lambda item:item[1]) if key not in generated]
    selected = []
    for path in recipe["inputs"]:
        pair = visible.get(path.casefold())
        if pair is None or pair[0]!=path:
            raise ValueError(f"缺少已审构建输入 {path}，请准备此文件后重新构建")
        selected.append(list(pair))
    return sorted(selected)


def _build_path(path):
    return (isinstance(path,str) and safe_member(path) and
            not any(part.startswith(".") for part in path.split("/")))


def build_descriptor_ok(build):
    required = {"argv","image_id","timeout_seconds","outputs"}
    if not isinstance(build,dict) or set(build)-{"inputs"}!=required:
        return False
    args, outputs = build["argv"],build["outputs"]
    if (not isinstance(build["image_id"], str) or not re.fullmatch(r"sha256:[a-f0-9]{64}",build["image_id"])
            or type(build["timeout_seconds"]) is not int or not 1<=build["timeout_seconds"]<=300
            or not isinstance(args,list) or not 1<=len(args)<=128
            or any(not isinstance(a,str) or len(a)>4096 or "\x00" in a for a in args)
            or not args[0].strip() or args[0].startswith("-") or sum(map(len,args))>16384
            or not isinstance(outputs,list) or not 1<=len(outputs)<=32
            or any(not _build_path(path) for path in outputs)):
        return False
    folded = set(s.casefold() for s in outputs)
    if "inputs" in build:
        inputs = build["inputs"]
        if not isinstance(inputs,list) or len(inputs)>1024 or any(not _build_path(path) for path in inputs):
            return False
        keys = {path.casefold() for path in inputs}
        if len(keys)!=len(inputs) or keys & folded:
            return False
    return len(folded)==len(outputs) and not any(any(p.startswith(s+"/") for p in folded) for s in folded)
