"""Invoke exactly the MCP connector selected for this workflow node.

A connector is user-installed code or an explicitly registered HTTPS service.
The SDK never gets credentials, ambient configuration or roots from the model
session. Local process environment isolation is not an OS sandbox.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import tempfile
from uuid import uuid4

import httpx2
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import DEFAULT_INHERITED_ENV_VARS, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, PaginatedRequestParams

from packages.adapters.mcp_resources import MCPSourceTransport
from packages.domain.native_capabilities import NativeCapabilities
from packages.domain.store import Conflict, InvalidInput, NotFound
from packages.dynamic_workflow.kernel_settings import home
from packages.dynamic_workflow.stage_assertions import (
    action_digest, pointer_tokens, readback_descriptor_ok, readback_identifier, readback_in_window, resolve_case_action, sample_time,
    MCP_MEASUREMENT_METHOD, MCP_READBACK_QUALIFIERS, connector_measurement_rules, connector_quantity,
    device_command_tools, transition_descriptor_ok, transition_phase_order, transition_values,
)
from packages.dynamic_workflow.stage_contracts import DEVICE_TRANSITION_CONTRACT_VERSIONS
from packages.dynamic_workflow.stage_hmi import TOOL as HMI_TOOL, approved_simulation, simulation_observation, simulator_differences
from packages.dynamic_workflow.stage_runtime_json import numeric_result, results_match
from packages.dynamic_workflow.stage_ui_audit import APPROVAL_MESSAGE as UI_AUDIT_APPROVAL_MESSAGE, TOOL as UI_AUDIT_TOOL, approved_ui_suite, observed_ui_report
from packages.dynamic_workflow.stage_workspace import _matching_check_dispatch, _operation_records, _record, _scope, ledger

MAX_RESULT = 2 * 1024 * 1024  # accommodates modest image observations
MAX_DIRECTORY = 256 * 1024
MAX_ARGUMENTS = 64 * 1024
MAX_CALLS = 48


class _DeviceDispatchBlocked(ValueError):
    """A known device-policy denial before any tool request is sent."""


def _encoded(value, limit):
    try:
        data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    except (UnicodeError, ValueError, TypeError, RecursionError) as exc:
        raise ValueError("连接器字段必须是有效 JSON") from exc
    if len(data) > limit:
        raise ValueError("连接器输入或响应超过节点限制")
    return data


def _digest(value):
    return hashlib.sha256(_encoded(value, MAX_RESULT)).hexdigest()


def _current(ctx, server):
    refs = ctx.get("capability_refs", {}).get("mcp", {})
    if (not isinstance(server, str) or server not in ctx.get("capabilities", {}).get("mcp", [])
            or server not in refs or refs[server].get("id") != server):
        raise ValueError("当前节点没有选用此 MCP 连接器")
    try:
        state = NativeCapabilities(None, ctx["_data_dir"]).mcp_content(refs[server])
    except (Conflict, InvalidInput, NotFound, OSError) as exc:
        raise ValueError("所选 MCP 的当前版本或登记状态已变化") from exc
    if not state["configuration"]["enabled"] or state["integrity"] != "CURRENT":
        raise ValueError("所选 MCP 已停用或文件校验失败")
    return state["configuration"]


def _reserve(ctx):
    with ledger(ctx["_data_dir"]) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS connector_counts(scope TEXT,op TEXT,count INTEGER NOT NULL,PRIMARY KEY(scope,op))")
        key = (_scope(ctx), ctx["operation_id"])
        current = db.execute("SELECT count FROM connector_counts WHERE scope=? AND op=?", key).fetchone()
        if current and current[0] >= MAX_CALLS:
            raise ValueError("本次节点执行的 MCP 调用次数已达上限")
        db.execute("INSERT INTO connector_counts VALUES(?,?,1) ON CONFLICT(scope,op) DO UPDATE SET count=count+1", key)


@asynccontextmanager
async def _streams(ctx, config):
    if config["type"] == "local":
        with tempfile.TemporaryDirectory(prefix="mcp-", dir=home(ctx["_data_dir"])) as directory:
            env = dict.fromkeys(DEFAULT_INHERITED_ENV_VARS, "")
            for key in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE"):
                if os.environ.get(key):
                    env[key] = os.environ[key]
            for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "TMPDIR", "TEMP", "TMP"):
                env[key] = directory
            env.update(USER="cirven", LOGNAME="cirven", PYTHONDONTWRITEBYTECODE="1")
            argv = config["command"]
            params = StdioServerParameters(command=argv[0], args=argv[1:], env=env, cwd=directory)
            with open(os.devnull, "w") as err:
                async with stdio_client(params, errlog=err) as streams:
                    yield streams[0], streams[1]
        return
    endpoint = httpx2.URL(config["url"])

    async def exact_endpoint(request):
        if request.url != endpoint:
            raise ValueError("MCP 请求地址已变化")

    async def original_response(response):
        if 300 <= response.status_code < 400 or any(
                entry.strip().lower() != "identity" for entry in response.headers.get_list("content-encoding")):
            raise ValueError("MCP 连接器返回重定向或不支持的响应编码")

    transport = MCPSourceTransport(httpx2.AsyncHTTPTransport(trust_env=False, retries=0), MAX_RESULT)
    async with httpx2.AsyncClient(transport=transport, trust_env=False, follow_redirects=False,
            headers={"Accept-Encoding": "identity"}, timeout=config["timeout"] / 1000,
            event_hooks={"request": [exact_endpoint], "response": [original_response]}) as http:
        async with streamable_http_client(config["url"], http_client=http, max_sse_event_size=MAX_RESULT) as streams:
            yield streams[0], streams[1]


async def _directory(client):
    listed = await client.list_tools()
    result, names = [], set()
    size = 0
    for page in range(8):
        for tool in listed.tools:
            entry = {"name": tool.name, "description": tool.description or "", "inputSchema": tool.input_schema}
            if tool.output_schema is not None:
                entry["outputSchema"] = tool.output_schema
            size += len(_encoded(entry, MAX_DIRECTORY))
            if (not tool.name or tool.name in names or len(tool.name) > 256 or any(ord(c) < 32 for c in tool.name)
                    or len(names) >= 256 or size > MAX_DIRECTORY):
                raise ValueError("MCP 工具目录无效或超过限制")
            result.append(entry)
            names.add(tool.name)
        if not listed.next_cursor:
            return result
        if page < 7:
            listed = await client.list_tools(params=PaginatedRequestParams(cursor=listed.next_cursor))
    raise ValueError("MCP 工具目录分页超过限制")


def _comparison(ctx, case_id, pointer, expected):
    if not any((case_id, pointer, expected)):
        return None
    cases = ctx.get("approved_by_kind", {}).get("cases", {}).get("items", [])
    if (not case_id or not any(c.get("id") == case_id for c in cases)
            or not isinstance(expected, str) or not expected.strip() or len(expected) > MAX_ARGUMENTS):
        raise ValueError("断言需要已审核的用例编号、JSON Pointer 和明确的预期 JSON")
    tokens = pointer_tokens(pointer)

    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("预期 JSON 含重复键")
        return obj

    try:
        value = json.loads(expected, object_pairs_hook=unique)
        _encoded(value, MAX_ARGUMENTS)  # excludes NaN, Infinity and excessive nesting
    except (ValueError, RecursionError) as exc:
        raise ValueError("断言预期必须是有效且有界的 JSON") from exc
    return tokens, value


def _lookup(root, tokens):
    current = root
    for name in tokens:
        if isinstance(current, dict) and name in current:
            current = current[name]
        elif isinstance(current, list) and re.fullmatch(r"0|[1-9][0-9]{0,8}", name) and int(name) < len(current):
            current = current[int(name)]
        else:
            return False, None
    return True, current


def _hardware_observation(plan, fields, has_value, dispatched_at, received_at):
    found_device, device = _lookup(fields, pointer_tokens(plan["device_id_pointer"]))
    found_time, raw_time = _lookup(fields, pointer_tokens(plan["sample_time_pointer"]))
    sampled = sample_time(raw_time)
    device_id = (device if isinstance(device,str) and len(device)<=160
                 and all(ord(char)>=32 and ord(char)!=127 for char in device) else None)
    readback = {"source":"connector_reported", "device_id":device_id,
                "sampled_at":sampled.isoformat() if sampled else None,
                "dispatched_at":dispatched_at, "received_at":received_at}
    issue = None
    if not (found_device and found_time and has_value):
        issue = "missing_readback"
    elif device_id != plan["device_id"]:
        issue = "wrong_device"
    elif sampled is None:
        issue = "invalid_sample_time"
    elif not readback_in_window(readback):
        issue = "outside_dispatch"
    for name,noun in MCP_READBACK_QUALIFIERS.items():
        if name not in plan:
            continue
        found, observed = _lookup(fields, pointer_tokens(plan[name+"_pointer"]))
        identifier = observed if readback_identifier(observed) else None
        readback.update({name:identifier,"expected_"+name:plan[name]})
        if issue is None:
            if not found:
                issue = f"missing_{noun}"
            elif identifier is None:
                issue = f"invalid_{noun}"
            elif identifier != plan[name]:
                issue = f"wrong_{noun}"
    return readback, issue


async def _exchange(ctx, server, tool=None, args=None, *, before_dispatch=None):
    config = _current(ctx, server)
    if tool == HMI_TOOL and config["type"] != "local":
        raise ValueError("HMI 模拟器须使用已登记的本机连接器")
    _reserve(ctx)
    timeout = config["timeout"] / 1000
    dispatch_denied = None

    async def run():
        nonlocal dispatch_denied
        async with _streams(ctx, config) as streams:
            async with ClientSession(*streams, read_timeout_seconds=timeout) as client:
                await client.initialize()
                directory = await _directory(client)
                if tool is None:
                    return {"server": server, "tools": directory}
                if not any(row["name"] == tool for row in directory):
                    raise ValueError("当前 MCP 没有声明此工具")
                _current(ctx, server)  # directory pagination can outlive a user revocation
                if before_dispatch is not None:
                    try:
                        before_dispatch()
                    except _DeviceDispatchBlocked as exc:
                        dispatch_denied = exc
                        raise
                observed = await client.call_tool(tool, args, read_timeout_seconds=timeout)
                received_at = datetime.now(timezone.utc).isoformat()
                if not isinstance(observed, CallToolResult):
                    raise ValueError("连接器返回了需续接的结果，无法当作已完成")
                payload = observed.model_dump(mode="json", by_alias=True, exclude_none=True)
                result = {"server": server, "tool": tool, "is_error": bool(observed.is_error), "received_at": received_at,
                          "structured_content": payload.get("structuredContent"), "content": payload.get("content", [])}
                _encoded(result, MAX_RESULT)
                return result
    try:
        result = await asyncio.wait_for(run(), timeout=timeout)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if dispatch_denied is not None:
            raise dispatch_denied from None
        # SDK exception groups may carry output, credentials or transport details.
        # A failed/disconnected call may already have reached the original device.
        raise RuntimeError("连接器没有返回可确认的结果，请先检查原操作记录") from exc
    _current(ctx, server)
    return result


async def list_connector_tools(ctx, server: str) -> dict:
    return await _exchange(ctx, server)


async def run_connector_measurement(ctx, case_id: str, action_id: str) -> dict:
    cases = ctx.get("approved_by_kind",{}).get("cases",{}).get("items",[])
    actions = [action for case in cases if case["id"]==case_id for action in case.get("actions",[])
               if action["id"]==action_id and action["method"]==MCP_MEASUREMENT_METHOD]
    if ctx.get("kind")!="testing" or len(actions)!=1:
        raise ValueError("请选择当前测试节点中唯一的已审设备测量动作")
    action, = actions
    if not connector_measurement_rules(action) or not readback_descriptor_ok(action):
        raise ValueError("已审设备测量动作缺少有效读回定义或数值界限")
    return await call_connector(ctx,action["server"],action["tool"],action["arguments"],
                                case_id,action["pointer"],measurement_action=action)


async def call_connector(ctx, server: str, tool: str, arguments: dict, case_id: str = "",
                         check_pointer: str = "", expected_json: str = "", *, measurement_action=None) -> dict:
    if not isinstance(tool, str) or not tool or len(tool) > 256 or not isinstance(arguments, dict):
        raise ValueError("请选择明确的 MCP 工具并提供参数对象")
    cases = ctx.get("approved_by_kind",{}).get("cases",{}).get("items",[])
    if (server,tool) in device_command_tools(cases):
        raise ValueError("已审设备命令只允许由状态转换用例执行，不能单独下发")
    arguments_sha256 = hashlib.sha256(_encoded(arguments, MAX_ARGUMENTS)).hexdigest()
    comparison = None if measurement_action else _comparison(ctx, case_id, check_pointer, expected_json)
    if tool == HMI_TOOL and (ctx.get("kind") != "testing" or comparison is None):
        raise ValueError("仅测试节点的已审核用例可以运行 HMI 模拟器")
    if tool == UI_AUDIT_TOOL and (ctx.get("kind") != "testing" or comparison is None):
        raise ValueError(UI_AUDIT_APPROVAL_MESSAGE)
    rules = connector_measurement_rules(measurement_action) if measurement_action else []
    identity = {"server": server, "tool": tool, "arguments_sha256": arguments_sha256}
    details = dict(identity)
    kind = "connector_call"
    readback_plan = None
    simulation = None
    ui_suite = None
    if rules:
        tokens = pointer_tokens(check_pointer)
        readback_plan = measurement_action["hardware_readback"]
        kind = "check"
        details.update(action_id=measurement_action["id"], action_sha256=action_digest(measurement_action),
                       case_id=case_id, method=MCP_MEASUREMENT_METHOD, pointer=check_pointer,
                       expected_sha256=action_digest(rules))
    elif comparison is not None:
        tokens, expected = comparison
        action = resolve_case_action(ctx, case_id, method="mcp_response", server=server, tool=tool,
                                     arguments=arguments, pointer=check_pointer, expected_json=expected_json,
                                     approved_fields=("hardware_readback",))
        if tool == HMI_TOOL:
            simulation = approved_simulation(action)
            if simulation is None:
                raise ValueError("此已审动作缺少完整的模拟器验收条件")
            if "reference_frames" in simulation:
                details["simulator_reference_frames"] = simulation["reference_frames"]
        if tool == UI_AUDIT_TOOL:
            ui_suite = approved_ui_suite(action)
            if ui_suite is None:
                raise ValueError(UI_AUDIT_APPROVAL_MESSAGE)
        if "hardware_readback" in action:
            if not readback_descriptor_ok(action) or expected is None:
                raise ValueError("已审设备回读需要独立的设备编号、采样时间和非空读值")
            readback_plan = action["hardware_readback"]
        details.update(action_id=action["id"], action_sha256=action_digest(action))
        details.update(case_id=case_id, method="mcp_response", pointer=check_pointer, expected_sha256=_digest(expected))
        kind = "check"
    dispatch = None

    def record_dispatch():
        nonlocal dispatch
        from packages.dynamic_workflow.stage_tool_server import check_owner
        check_owner(ctx)
        with ledger(ctx["_data_dir"]) as db:
            db.execute("BEGIN IMMEDIATE")
            if ctx.get("kind")=="testing" and _pending_device_dispatch(db,ctx,details):
                raise _DeviceDispatchBlocked("此设备命令仍待核对，不能经通用工具下发")
            if any(record.get("status") == "unconfirmed" and all(record.get(k) == v for k, v in identity.items())
                   for record in _operation_records(db, ctx)):
                raise ValueError("本次执行已有同一项未确认的调用")
            dispatch = _record(db, ctx, kind, **details, status="unconfirmed",
                               config_ref=ctx["capability_refs"]["mcp"][server])

    result = await _exchange(ctx, server, tool, arguments, before_dispatch=record_dispatch)
    observed_fields = {"status": "connector_error" if result["is_error"] else "connector_replied"}
    if rules or comparison is not None:
        structured = result["structured_content"]
        frame_samples = None
        if simulation is None:
            found, observed = _lookup(structured, tokens)
        else:
            if isinstance(structured, dict) and "frame_samples" in structured:
                structured = dict(structured)
                frame_samples = structured.pop("frame_samples")
                result["structured_content"] = structured
            observed = simulation_observation(simulation, structured)
            found = observed is not None
        actual = _digest(observed) if found else None
        readback_fields, issue = {}, None
        if simulation is not None and found:
            readback_fields["simulator_observation"] = structured
            if not result["is_error"] and (differences := simulator_differences(simulation, structured, frame_samples)):
                readback_fields["simulator_frame_differences"] = differences
        if readback_plan is not None:
            readback, issue = _hardware_observation(readback_plan, result["structured_content"],
                found and observed is not None, dispatch["recorded_at"], result["received_at"])
            if type(observed) in (bool, int, float, str):
                preview = _encoded(observed, MAX_RESULT).decode()
                readback["observed_preview"] = preview if len(preview)<=240 else preview[:239]+"…"
            readback_fields["hardware_readback"] = readback
        matches = found and actual == details["expected_sha256"]
        if ui_suite is not None:
            report = observed_ui_report(ui_suite, structured)
            if report is None:
                matches = False
                readback_fields["ui_audit_issue"] = "incomplete_or_unbound"
            else:
                readback_fields["ui_audit_report_sha256"] = report
        if rules:
            reading = connector_quantity(observed)
            checks = [numeric_result(rule,reading,found=found) for rule in rules]
            readback["numeric_checks"] = checks
            if reading is not None:
                readback_fields["measurement_wire"] = observed
            matches = results_match(rules,checks)
            if issue is None and result["is_error"]:
                issue = "connector_error"
            if issue is None and reading is None:
                issue = "invalid_numeric_reading"
        if issue:
            readback_fields["readback_issue"] = issue
        passed = matches and not result["is_error"] and issue is None
        observed_fields = {"status": "passed" if passed else "failed", "observed_sha256": actual,
                           "exit_code": 0 if passed else 1, **readback_fields}
    with ledger(ctx["_data_dir"]) as db:
        result["receipt"] = _record(db, ctx, kind, **details, **observed_fields,
                                    config_ref=dispatch["config_ref"], connector_dispatch_id=dispatch["id"])
    return result


def _reserve_transition(ctx, key):
    from packages.dynamic_workflow.stage_tool_server import check_owner

    check_owner(ctx)
    with ledger(ctx["_data_dir"]) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS device_transition_attempts(scope TEXT,op TEXT,action TEXT,"
                   " PRIMARY KEY(scope,op,action))")
        result = db.execute("INSERT OR IGNORE INTO device_transition_attempts VALUES(?,?,?)",
                            (_scope(ctx),ctx["operation_id"],key))
        if not result.rowcount:
            raise ValueError("本次执行已有此设备转换记录，请核查原操作")


async def _transition_read(ctx, action, expected, phase):
    dispatched_at = None

    def mark_dispatch():
        nonlocal dispatched_at
        from packages.dynamic_workflow.stage_tool_server import check_owner
        check_owner(ctx)
        with ledger(ctx["_data_dir"]) as db:
            if _pending_device_dispatch(db,ctx,{"server":action["server"],"tool":action["tool"]}):
                raise _DeviceDispatchBlocked("待核对的设备命令入口不能作为状态读回")
        dispatched_at = datetime.now(timezone.utc).isoformat()

    result = await _exchange(ctx,action["server"],action["tool"],action["arguments"],before_dispatch=mark_dispatch)
    fields = result["structured_content"]
    found,value = _lookup(fields,pointer_tokens(action["pointer"]))
    reading,issue = _hardware_observation(action["hardware_readback"],fields,
        found and value is not None,dispatched_at,result["received_at"])
    reading.update(expected_sha256=hashlib.sha256(expected.encode()).hexdigest(),
                   observed_sha256=_digest(value) if found else None)
    if type(value) in (bool,int,float,str):
        preview = _encoded(value,MAX_RESULT).decode()
        reading["observed_preview"] = preview if len(preview)<=240 else preview[:239]+"…"
    if result["is_error"]:
        issue = phase+"_read_error"
    elif issue is None and reading["observed_sha256"]!=reading["expected_sha256"]:
        issue = phase+"_mismatch"
    return reading,issue,fields


def _pending_device_dispatch(db, ctx, detail):
    scopes = [_scope(ctx),*ctx.get("prior_device_scopes",[])]
    rows = db.execute(
        """SELECT dispatch.scope, dispatch.op, dispatch.record FROM receipts AS dispatch
        WHERE dispatch.scope IN (SELECT value FROM json_each(?))
          AND json_extract(dispatch.record,'$.method')='mcp_transition'
          AND json_extract(dispatch.record,'$.status')='unconfirmed'
          AND ((json_extract(dispatch.record,'$.case_id')=? AND json_extract(dispatch.record,'$.action_id')=?)
               OR (json_extract(dispatch.record,'$.server')=? AND json_extract(dispatch.record,'$.tool')=?))
          AND NOT EXISTS (
            SELECT 1 FROM receipts AS result WHERE result.scope=dispatch.scope
              AND json_extract(result.record,'$.status')='passed'
              AND ((result.op=dispatch.op AND json_extract(result.record,'$.connector_dispatch_id')=dispatch.id)
                OR (json_extract(result.record,'$.reconciles_operation_id')=dispatch.op
                    AND json_extract(result.record,'$.reconciles_dispatch_id')=dispatch.id))
          ) LIMIT 2""",
        (json.dumps(scopes),detail.get("case_id"),detail.get("action_id"),detail["server"],detail["tool"]))
    pending = rows.fetchall()
    if len(pending)>1:
        raise ValueError("同一设备入口有多笔未确认的命令，请核查原操作")
    return pending[0] if pending else None


async def _reconcile_device_dispatch(ctx, action, expected, detail, pending):
    origin_scope, original_op, body = pending
    if origin_scope!=_scope(ctx):
        raise ValueError("旧审核会话中的原设备命令仍待核对，本会话不能重新下发")
    original = json.loads(body)
    token = original.get("transition_request_id")
    if not isinstance(token,str) or not re.fullmatch("[a-f0-9]{32}",token):
        raise ValueError("待核对的原命令缺少有效关联号")
    plan = action["transition"]
    evidence = {"before":(original.get("transition_evidence") or {}).get("before"),
                "command":{"request_id":token,"tool":plan["command_tool"],"accepted":None,
                           "dispatched_at":original["recorded_at"]}}
    result = {**detail,"recorded_at":datetime.now(timezone.utc).isoformat(),
              "transition_request_id":token,
              "arguments_sha256":action_digest({**plan["command_arguments"],plan["request_argument"]:token}),
              "reconciles_dispatch_id":original["id"],"reconciles_operation_id":original_op,
              "transition_evidence":evidence}
    evidence["command"]["arguments_sha256"] = result["arguments_sha256"]
    if original_op==ctx["operation_id"] or not _matching_check_dispatch(result,body):
        raise ValueError("待核对的原命令与当前已审用例或连接器配置不一致")
    reading,issue,fields = await _transition_read(ctx,action,expected,"after")
    found,applied = _lookup(fields,pointer_tokens(plan["applied_id_pointer"]))
    reading["applied_id_sha256"] = action_digest(applied) if found else None
    evidence["after"] = reading
    if issue is None:
        if not found or applied!=token:
            issue = "wrong_applied_id"
        elif not transition_phase_order(evidence["before"],evidence["command"],reading,reconciled=True):
            issue = "phase_order"
    result.pop("recorded_at")
    result.update(status="failed" if issue else "passed",exit_code=int(bool(issue)))
    if issue:
        result["transition_issue"] = issue
    with ledger(ctx["_data_dir"]) as db:
        return {"receipt":_record(db,ctx,"check",**result)}


async def run_hardware_transition(ctx, case_id: str, action_id: str) -> dict:
    """Check an existing unconfirmed command, or run one approved transition."""
    if ctx.get("kind")!="testing" or ctx.get("contract_version") not in DEVICE_TRANSITION_CONTRACT_VERSIONS:
        raise ValueError("当前工作流测试阶段未启用设备状态转换")
    choices = [action for case in ctx.get("approved_by_kind",{}).get("cases",{}).get("items",[])
               if case.get("id")==case_id for action in case.get("actions",[])
               if action.get("id")==action_id and action.get("method")=="mcp_transition"]
    if len(choices)!=1 or not transition_descriptor_ok(choices[0]):
        raise ValueError("未找到唯一有效的已审设备状态转换")
    action, = choices
    cases = ctx.get("approved_by_kind",{}).get("cases",{}).get("items",[])
    if (action["server"],action["tool"]) in device_command_tools(cases):
        raise ValueError("同一连接器入口不能同时作为命令和状态读回")
    plan = action["transition"]
    before_wanted, after_wanted = transition_values(plan["before_expected_json"],action["expected_json"])
    server = action["server"]
    _current(ctx,server)
    reference = ctx["capability_refs"]["mcp"][server]
    binding = action_digest(action)
    _reserve_transition(ctx,action_digest([case_id,binding]))
    token = uuid4().hex
    arguments = {**plan["command_arguments"],plan["request_argument"]:token}
    detail = {"case_id":case_id,"action_id":action_id,"action_sha256":binding,"method":"mcp_transition",
              "server":server,"tool":plan["command_tool"],"arguments_sha256":action_digest(arguments),
              "read_tool":action["tool"],"read_arguments_sha256":action_digest(action["arguments"]),
              "pointer":action["pointer"],"expected_sha256":hashlib.sha256(after_wanted.encode()).hexdigest(),
              "config_ref":reference,"transition_request_id":token}
    with ledger(ctx["_data_dir"]) as db:
        pending = _pending_device_dispatch(db,ctx,detail)
    if pending:
        return await _reconcile_device_dispatch(ctx,action,after_wanted,detail,pending)
    dispatch = None
    before,issue,_ = await _transition_read(ctx,action,before_wanted,"before")
    evidence = {"before":before}

    def finish(issue):
        fields = {"transition_evidence":evidence,"status":"failed" if issue else "passed","exit_code":int(bool(issue))}
        if issue:
            fields["transition_issue"] = issue
        if dispatch:
            fields["connector_dispatch_id"] = dispatch["id"]
        with ledger(ctx["_data_dir"]) as db:
            receipt = _record(db,ctx,"check",**detail,**fields)
        return {"receipt":receipt}

    if issue:
        return finish(issue)

    def record_command():
        nonlocal dispatch
        from packages.dynamic_workflow.stage_tool_server import check_owner
        check_owner(ctx)
        with ledger(ctx["_data_dir"]) as db:
            db.execute("BEGIN IMMEDIATE")
            if _pending_device_dispatch(db,ctx,detail):
                raise _DeviceDispatchBlocked("已存在待核对的原命令。本次执行没有下发新命令")
            dispatch = _record(db,ctx,"check",**detail,status="unconfirmed",transition_evidence={"before":before})

    response = await _exchange(ctx,server,plan["command_tool"],arguments,before_dispatch=record_command)
    if response["is_error"]:
        raise RuntimeError("设备命令返回错误，实际效果待核对。本次执行不会再次下发")
    command = {"tool":plan["command_tool"],"request_id":token,"arguments_sha256":detail["arguments_sha256"],
               "accepted":True,"dispatched_at":dispatch["recorded_at"],"received_at":response["received_at"]}
    after,issue,fields = await _transition_read(ctx,action,after_wanted,"after")
    found,applied = _lookup(fields,pointer_tokens(plan["applied_id_pointer"]))
    after["applied_id_sha256"] = action_digest(applied) if found else None
    evidence.update(command=command,after=after)
    if issue is None:
        if not found or applied!=token:
            issue = "wrong_applied_id"
        elif not transition_phase_order(before,command,after):
            issue = "phase_order"
    return finish(issue)


def as_tool_result(result):
    """Keep images, resource links and embedded resources as actual MCP blocks.

    Also give text-only MCP consumers the receipt/structured observations;
    serialise those only, never turn screenshot bytes into a text block.
    """
    metadata = {key: val for key, val in result.items() if key != "content"}
    content = list(result["content"])
    content.append({"type": "text", "text": _encoded(metadata, MAX_RESULT + 4096).decode()})
    return CallToolResult.model_validate({"isError": result["is_error"], "content": content,
                                          "structuredContent": metadata})
