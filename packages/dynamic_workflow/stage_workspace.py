"""Node-scoped engineering files and host-observed check receipts."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone

from packages.domain.tasks import canonical, digest
from packages.dynamic_workflow.kernel_settings import home
from packages.dynamic_workflow.stage_assertions import FILE_CHECK_METHODS, action_digest, planned_design_files
from packages.extensions.schema import safe_member

MAX_FILE = 2 * 1024**2
MAX_BINARY = 32 * 1024**2
MAX_STAGE = 256 * 1024**2


def _hash(data):
    return hashlib.sha256(data).hexdigest()


@contextmanager
def ledger(data_dir):
    root=home(data_dir)
    root.mkdir(parents=True,exist_ok=True,mode=0o700)
    db=sqlite3.connect(root/"artifacts.sqlite3",timeout=12)
    db.row_factory=sqlite3.Row
    try:
        db.executescript("""
          CREATE TABLE IF NOT EXISTS blobs(sha TEXT PRIMARY KEY, content BLOB NOT NULL);
          CREATE TABLE IF NOT EXISTS receipts(id TEXT PRIMARY KEY, scope TEXT NOT NULL, op TEXT NOT NULL, record TEXT NOT NULL);
          CREATE INDEX IF NOT EXISTS receipt_operation ON receipts(scope,op);
          CREATE TABLE IF NOT EXISTS stage_files(scope TEXT NOT NULL, path TEXT NOT NULL COLLATE NOCASE, sha TEXT NOT NULL,PRIMARY KEY(scope,path));
          CREATE TABLE IF NOT EXISTS delegates(scope TEXT PRIMARY KEY, count INTEGER NOT NULL);
        """)
        with db:
            yield db
    finally:
        db.close()


def stage_scope(project_id, run_id, stage_session_id):
    return _hash(json.dumps([project_id, run_id, stage_session_id]).encode())


def _scope(ctx):
    return stage_scope(ctx["project_id"], ctx["run_id"], ctx["stage_session_id"])


def _record(db,ctx,kind,**fields):
    scope=_scope(ctx)
    op=ctx["operation_id"]
    # An observed event is distinct even when content repeats.
    from uuid import uuid4
    key=uuid4().hex
    record=dict(id=key,kind=kind,recorded_at=datetime.now(timezone.utc).isoformat(),**fields)
    db.execute("INSERT INTO receipts VALUES(?,?,?,?)",(key,scope,op,json.dumps(record,ensure_ascii=False)))
    return record


def _path(name):
    if not isinstance(name,str) or not safe_member(name) or any(part.startswith(".") for part in name.split("/")):
        raise ValueError("文件路径必须是本阶段内的普通相对路径")
    return name


def _verified(db,e):
    if not isinstance(e,dict) or not isinstance(e.get("id"),str):return None
    row=db.execute("SELECT record FROM receipts WHERE id=?",(e["id"],)).fetchone()
    if row:
        actual=json.loads(row[0])
        if actual==e:return actual
    return None


def _visible(db,ctx):
    files={}
    for e in ctx.get("approved_evidence",[]):
        if e.get("kind")=="file" and _verified(db,e):
            key=e["path"].casefold()
            if key in files and files[key][1]!=e["sha256"]:
                raise ValueError("同一路径有多个获批版本，请选择唯一的上游版本")
            files[key]=(e["path"],e["sha256"])
    for row in db.execute("SELECT path,sha FROM stage_files WHERE scope=?",(_scope(ctx),)):
        files[row[0].casefold()]=(row[0],row[1])
    return files


def file_list(ctx):
    with ledger(ctx["_data_dir"]) as db:
        db.execute("BEGIN")
        return [{"path":p,"sha256":s} for p,s in sorted(_visible(db,ctx).values())]


def _file(db,ctx,path,*,visible=None):
    path=_path(path)
    pair=(_visible(db,ctx) if visible is None else visible).get(path.casefold())
    if not pair:raise ValueError("当前节点没有此文件")
    data=db.execute("SELECT content FROM blobs WHERE sha=?",(pair[1],)).fetchone()
    if not data or _hash(data[0])!=pair[1]:raise ValueError("文件内容校验失败")
    return pair[0],pair[1],data[0]


def file_read(ctx,path):
    with ledger(ctx["_data_dir"]) as db:
        name,sha,data=_file(db,ctx,path)
        try:
            text=data.decode("utf-8") if len(data)<=MAX_FILE else None
        except UnicodeError:
            text=None
        return {"path":name,"sha256":sha,"size":len(data),"content":text,"encoding":"utf-8" if text is not None else "binary"}


def file_write(ctx,path,content,expected_sha256):
    data=content.encode("utf-8")
    if len(data)>MAX_FILE:raise ValueError("文件超过文本单文件上限")
    return file_write_bytes(ctx,path,data,expected_sha256)


def file_write_bytes(ctx,path,raw,expected_sha):
    return file_write_batch(ctx,[(path,raw,expected_sha)])[0]


def file_write_batch(ctx,entries,*,verify_inputs=None):
    items=list(entries)
    if not 1<=len(items)<=256:raise ValueError("输出文件数量无效")
    scope=_scope(ctx)
    written=[]
    with ledger(ctx["_data_dir"]) as db:
        db.execute("BEGIN IMMEDIATE")
        files=_visible(db,ctx)
        if verify_inputs is not None:
            verify_inputs(files)
        retained={r[0]:r[1] for r in db.execute(
            "SELECT sha,length(content) FROM blobs WHERE sha IN (SELECT DISTINCT json_extract(record,'$.sha256') "
            "FROM receipts WHERE scope=? AND json_extract(record,'$.kind')='file')",(scope,))}
        seen=set()
        for path,data,expected in items:
            key=_path(path).casefold()
            if key in seen or not isinstance(data,bytes) or len(data)>MAX_BINARY:
                raise ValueError("输出路径重复或文件大小超限")
            seen.add(key)
            prior=files.get(key)
            if prior and prior[0]!=path:raise ValueError("文件路径与已有路径仅大小写不同")
            if expected!=(prior[1] if prior else ""):raise ValueError("文件已改变，请先读取当前版本")
            sha=_hash(data)
            retained[sha]=len(data)
            files[key]=(path,sha)
            if len(files)>1024 or sum(retained.values())>MAX_STAGE:raise ValueError("本阶段文件数量或容量已达上限")
            db.execute("INSERT OR IGNORE INTO blobs VALUES(?,?)",(sha,data))
            db.execute("INSERT OR REPLACE INTO stage_files VALUES(?,?,?)",(scope,path,sha))
            written.append(_record(db,ctx,"file",path=path,sha256=sha,size=len(data),
                                   previous_sha256=prior[1] if prior else None))
    return written


def package_files(ctx,path,members,expected_sha256=""):
    from io import BytesIO
    from zipfile import ZipFile,ZipInfo,ZIP_DEFLATED

    from packages.dynamic_workflow.stage_delivery import tested_delivery_subjects

    executables = set(tested_delivery_subjects(ctx.get("delivery_test_checks",())))
    path=_path(path)
    if (not path.casefold().endswith(".zip") or not 1<=len(members)<=256 or
            len(set(members))!=len(members) or path.casefold() in {m.casefold() for m in members}):
        raise ValueError("请指定 ZIP 名称及唯一的交付文件清单")
    buffer=BytesIO()
    total=0
    with ledger(ctx["_data_dir"]) as db,ZipFile(buffer,"w") as archive:
        db.execute("BEGIN")
        visible=_visible(db,ctx)
        inserted=set()
        for member in sorted(members):
            name,checksum,data=_file(db,ctx,member,visible=visible)
            total+=len(data)
            if name.casefold() in inserted or total>MAX_BINARY:raise ValueError("交付内容过大或成员重复")
            inserted.add(name.casefold())
            info=ZipInfo(name,date_time=(1980,1,1,0,0,0))
            info.compress_type=ZIP_DEFLATED
            info.create_system=3
            info.external_attr=(0o100755 if (name,checksum) in executables else 0o100644) << 16
            archive.writestr(info,data)
    return file_write_bytes(ctx,path,buffer.getvalue(),expected_sha256)


class NonstandardJSONNumber(ValueError):
    pass


def _reject_json_constant(value):
    raise NonstandardJSONNumber(value)


def file_check_issue(data,name,sha,mode,expected):
    try:
        if mode=="python_syntax":
            try:
                compile(data,name,"exec",dont_inherit=True)
            except RecursionError:
                return "Python 源码嵌套深度超出编译上限"
        elif mode=="json_valid":
            try:
                json.loads(data,parse_constant=_reject_json_constant,parse_int=str,parse_float=str)
            except NonstandardJSONNumber as error:
                return f"JSON 包含不允许的数字字面量 {error}"
            except RecursionError:
                return "JSON 嵌套深度超出解析上限"
        elif mode=="sha256_equals":
            if not re.fullmatch(r"[0-9a-f]{64}",expected):
                raise ValueError("需要完整 SHA-256")
            if sha!=expected:
                return "摘要不匹配"
        elif mode=="text_equals":
            if data.decode("utf-8")!=expected:
                return "内容与预期不符"
        else:
            raise ValueError("未知的检查方式")
    except (SyntaxError,UnicodeError,json.JSONDecodeError) as error:
        return type(error).__name__
    return ""


def check(ctx,case_id,path,mode,expected):
    from packages.dynamic_workflow.stage_assertions import bind_case_action
    binding=bind_case_action(ctx,case_id,method=mode,path=path,expected=expected)
    with ledger(ctx["_data_dir"]) as db:
        name,sha,data=_file(db,ctx,path)
        message=file_check_issue(data,name,sha,mode,expected)
        return _record(db,ctx,"check",path=name,sha256=sha,case_id=case_id,method=mode,**binding,
                       exit_code=int(bool(message)),status="failed" if message else "passed",detail=message)


def _operation_records(db, ctx):
    records = [json.loads(row[0]) for row in db.execute(
        "SELECT record FROM receipts WHERE scope=? AND op=? ORDER BY rowid", (_scope(ctx), ctx["operation_id"]))]
    return _dispatch_order(records)


_DISPATCH_REFERENCES = ("connector_dispatch_id", "browser_dispatch_id", "suite_dispatch_id")


def _dispatch_id(record):
    return next((record[key] for key in _DISPATCH_REFERENCES if record.get(key)), None)


def _dispatch_order(records):
    # Keep the original dispatch order, even when concurrent replies finish out of order.
    replies = {key: r for r in records if (key := _dispatch_id(r))}
    return [replies.get(r["id"], r) for r in records if not _dispatch_id(r)]


def operation_receipts(ctx, *, read_only=False):
    if read_only:
        path=home(ctx["_data_dir"])/"artifacts.sqlite3"
        if not path.is_file():
            return []
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=12)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='receipts'").fetchone():
                return []
            return _operation_records(db,ctx)
    with ledger(ctx["_data_dir"]) as db:
        return _operation_records(db, ctx)


def _matching_local_dispatch(result, body, reference, fields):
    from packages.dynamic_workflow.stage_assertions import sample_time

    references = {*_DISPATCH_REFERENCES, "reconciles_dispatch_id", "reconciles_operation_id"}
    if (result.get("status") not in ("passed", "failed")
            or (references - {reference}) & result.keys()
            or not body):
        return False
    try:
        dispatch = json.loads(body)
    except ValueError:
        return False
    if (not isinstance(dispatch,dict) or dispatch.get("id") != result[reference]
            or dispatch.get("kind") != "check" or dispatch.get("status") != "unconfirmed"
            or dispatch.get("exit_code") is not None or references & dispatch.keys()):
        return False
    started, finished = sample_time(dispatch.get("recorded_at")), sample_time(result.get("recorded_at"))
    return (started is not None and finished is not None and started <= finished
            and all(dispatch.get(key) == result.get(key) for key in
                    ("method", "case_id", "action_id", "action_sha256", *fields)))


def _matching_check_dispatch(result, body):
    if "browser_dispatch_id" in result:
        from packages.dynamic_workflow.stage_browser_observation import METHOD

        return result.get("method") == METHOD and _matching_local_dispatch(
            result, body, "browser_dispatch_id", ("path", "sha256", "browser_subject"))
    if "suite_dispatch_id" in result:
        return result.get("method") == "container_suite" and _matching_local_dispatch(
            result, body, "suite_dispatch_id", ("argv", "argv_sha256", "image_id", "timeout_seconds"))
    original = result.get("reconciles_dispatch_id")
    normal = result.get("connector_dispatch_id")
    if not (normal or original):
        if {"connector_dispatch_id","reconciles_dispatch_id","reconciles_operation_id"} & result.keys():
            return False
        return result.get("method")!="mcp_measurement"
    if original and (normal or not result.get("reconciles_operation_id") or result.get("method")!="mcp_transition"):
        return False
    if not original and "reconciles_operation_id" in result:
        return False
    if body is None or result.get("method") not in ("mcp_response","mcp_transition","mcp_measurement"):
        return False
    try:
        dispatch = json.loads(body)
    except ValueError:
        return False
    if (not isinstance(dispatch, dict) or dispatch.get("id") != (original or normal)
            or dispatch.get("kind") != "check" or dispatch.get("status") != "unconfirmed"
            or "connector_dispatch_id" in dispatch):
        return False
    keys = ("case_id", "action_id", "action_sha256", "server", "tool", "arguments_sha256",
            "method", "pointer", "expected_sha256", "config_ref", "simulator_reference_frames")
    if any(dispatch.get(key) != result.get(key) for key in keys):
        return False
    from packages.dynamic_workflow.stage_assertions import sample_time

    stamped = dispatch.get("recorded_at")
    started, finished = sample_time(stamped), sample_time(result.get("recorded_at"))
    if started is None or finished is None or started > finished:
        return False
    if result["method"]=="mcp_transition":
        evidence = result.get("transition_evidence") or {}
        prepared = dispatch.get("transition_evidence") or {}
        if not isinstance(evidence,dict) or not isinstance(prepared,dict):
            return False
        command = evidence.get("command") or {}
        return (isinstance(command,dict) and command.get("dispatched_at")==stamped
                and command.get("request_id")==dispatch.get("transition_request_id")==result.get("transition_request_id")
                and evidence.get("before")==prepared.get("before")
                and all(dispatch.get(key)==result.get(key) for key in ("read_tool","read_arguments_sha256")))
    observation = result.get("hardware_readback")
    if observation is None:
        return result["method"]!="mcp_measurement"
    return isinstance(observation,dict) and observation.get("dispatched_at")==stamped


def _current_check_ids(db, scope, records, operations, verified):
    from packages.dynamic_workflow.stage_assertions import check_identity
    from packages.dynamic_workflow.stage_browser_observation import METHOD as BROWSER_METHOD

    selected = {check_identity(record): ident for ident, record in records.items()}
    by_operation = {operation: [] for operation in operations}
    rows = db.execute(
        "SELECT id,op,record FROM receipts WHERE scope=? AND op IN (SELECT value FROM json_each(?)) "
        "AND CASE WHEN json_valid(record) THEN json_extract(record,'$.kind')='check' ELSE 1 END "
        "ORDER BY rowid",
        (scope,json.dumps(operations)))
    for ident, operation, body in rows:
        try:
            record = json.loads(body)
        except ValueError:
            return set()
        if not isinstance(record,dict) or record.get("id")!=ident:
            return set()
        if check_identity(record) in selected:
            by_operation[operation].append(record)
    heads = {check_identity(record): record["id"]
             for history in by_operation.values() for record in _dispatch_order(history)}
    current = {key for key, ident in selected.items() if heads.get(key)==ident and ident in verified}
    result = set()
    for ident in verified:
        key = check_identity(records[ident])
        local_check = records[ident].get("method") in (BROWSER_METHOD, "container_suite")
        if (heads.get(key) == ident if local_check else key in current):
            result.add(ident)
    return result


def _verified_file_check(db, record, cache, actions):
    method = record.get("method")
    if record.get("status")!="passed":
        return True
    action = None
    if actions is not None:
        key = tuple(record.get(field) for field in ("case_id","action_id","action_sha256"))
        if not all(isinstance(value,str) for value in key):
            return method not in FILE_CHECK_METHODS
        action = actions.get(key)
    if method not in FILE_CHECK_METHODS:
        return action is None
    path, sha = record.get("path"), record.get("sha256")
    if not isinstance(path,str) or not isinstance(sha,str) or not re.fullmatch(r"[a-f0-9]{64}",sha):
        return False
    if actions is not None:
        if not action or action["method"]!=method or action["path"].casefold()!=path.casefold():
            return False
        expected = action["expected"]
    elif method in ("python_syntax","json_valid"):
        expected = ""
    else:
        return False
    key = sha,method,expected
    if key not in cache:
        blob = db.execute("SELECT content FROM blobs WHERE sha=?",(sha,)).fetchone()
        cache[key] = bool(blob and isinstance(blob[0],bytes) and _hash(blob[0])==sha
                          and not file_check_issue(blob[0],path,sha,method,expected))
    return cache[key]


def verified_check_receipts(data_dir, scope, records, operations, *, require_latest=False, cases=None):
    """Verify exact checks. For current results, operations must be in start order."""
    path = home(data_dir) / "artifacts.sqlite3"
    if not records or not operations or not path.is_file():
        return set()
    verified = set()
    actions = None if cases is None else {(case["id"],action["id"],action_digest(action)):action
        for case in cases for action in case.get("actions",[]) if action.get("method") in FILE_CHECK_METHODS}
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=12)) as db:
            db.execute("BEGIN")
            operations = tuple(operations)
            file_checks = {}
            rows = db.execute(
                "SELECT result.id,result.record,result.op,dispatch.record,dispatch.op FROM receipts AS result "
                "LEFT JOIN receipts AS dispatch ON dispatch.scope=result.scope "
                "AND dispatch.id=CASE WHEN json_valid(result.record) THEN "
                "coalesce(json_extract(result.record,'$.connector_dispatch_id'),"
                "json_extract(result.record,'$.reconciles_dispatch_id'),"
                "json_extract(result.record,'$.browser_dispatch_id'),"
                "json_extract(result.record,'$.suite_dispatch_id')) END "
                "WHERE result.scope=? AND result.op IN (SELECT value FROM json_each(?)) "
                "AND result.id IN (SELECT value FROM json_each(?))",
                (scope,json.dumps(operations),json.dumps(list(records))))
            for ident,body,operation,dispatch,source in rows:
                try:
                    actual = json.loads(body)
                except ValueError:
                    continue
                if not isinstance(actual,dict) or actual!=records[ident]:
                    continue
                if "reconciles_dispatch_id" in actual:
                    if source not in operations or source==operation or source!=actual.get("reconciles_operation_id"):
                        continue
                elif _dispatch_id(actual) and source!=operation:
                    continue
                if _matching_check_dispatch(actual,dispatch) and _verified_file_check(db,actual,file_checks,actions):
                    verified.add(ident)
            if require_latest and verified:
                return _current_check_ids(db,scope,records,operations,verified)
    except (OSError,sqlite3.Error):
        return set()
    return verified


def testing_progress_records(ctx, cases, receipts):
    records = [*ctx.get("prior_evidence",()),*(r for r in receipts if r.get("kind")!="manual_check")]
    checks = {record["id"]:record for record in records if record.get("kind")=="check"}
    operations = [*ctx.get("_prior_test_operations",()),ctx["operation_id"]]
    verified = verified_check_receipts(ctx["_data_dir"],_scope(ctx),checks,operations,
                                       require_latest=True,cases=cases)
    return [record for record in records if record.get("kind")!="check" or record["id"] in verified]


def receipt_origin(data_dir, evidence_id):
    """Resolve a receipt's original scope and operation without creating a ledger."""
    path = home(data_dir) / "artifacts.sqlite3"
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=12)) as db:
        row = db.execute("SELECT scope,op,record FROM receipts WHERE id=?", (evidence_id,)).fetchone()
    if row is None:
        return None
    source_scope, operation, body = row
    record = json.loads(body)
    if isinstance(record, dict) and record.get("id") == evidence_id:
        return record, source_scope, operation
    return None


def file_receipt_origin(data_dir, evidence_id):
    origin = receipt_origin(data_dir, evidence_id)
    return origin if origin and origin[0].get("kind") == "file" else None


def development_receipt_origins(data_dir, records):
    """Return the original scope and operation of intact development receipts."""
    path = home(data_dir) / "artifacts.sqlite3"
    if not records or not path.is_file():
        return {}
    origins = {}
    contents = {}
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=12)) as db:
            db.execute("BEGIN")
            rows = db.execute("SELECT id,scope,op,record FROM receipts "
                              "WHERE id IN (SELECT value FROM json_each(?))",
                              (json.dumps(list(records)),))
            for ident, scope, operation, body in rows:
                record = records[ident]
                try:
                    actual = json.loads(body)
                except (ValueError,TypeError):
                    continue
                if canonical(actual) != canonical(record):
                    continue
                expected_blobs = {}
                if record["kind"] == "file":
                    sha, size = record.get("sha256"), record.get("size")
                    if not isinstance(sha,str) or type(size) is not int:
                        continue
                    expected_blobs[sha] = size
                elif record["kind"] == "build":
                    sources = record.get("source_files")
                    if not isinstance(sources,list) or any(not isinstance(pair,list) or len(pair)!=2
                            or not isinstance(pair[1],str) for pair in sources):
                        continue
                    expected_blobs = {sha:None for _, sha in sources}
                for sha in expected_blobs:
                    if sha not in contents:
                        blob = db.execute("SELECT content FROM blobs WHERE sha=?",(sha,)).fetchone()
                        contents[sha] = (len(blob[0]) if blob and isinstance(blob[0],bytes)
                                         and _hash(blob[0])==sha else None)
                if any(contents[sha] is None or (size is not None and contents[sha]!=size)
                       for sha, size in expected_blobs.items()):
                    continue
                origins[ident] = scope, operation
    except (OSError,sqlite3.Error):
        return {}
    return origins


def _read_evidence_file(db, record):
    if not _verified(db,record) or record.get("kind")!="file":raise ValueError("没有可下载的已验证文件")
    row=db.execute("SELECT content FROM blobs WHERE sha=?",(record["sha256"],)).fetchone()
    if not row or _hash(row[0])!=record["sha256"]:raise ValueError("交付文件校验失败")
    return Path(record["path"]).name,row[0]


def read_evidence_file(data_dir,record):
    with ledger(data_dir) as db:
        return _read_evidence_file(db, record)


def development_file_checks(approved_inputs, handoff):
    """Bind each file check to a required output of its own design node."""
    outputs = {(node_id,row["id"]):set(planned_design_files(row))
               for node_id,artifact in approved_inputs.items()
               for row in artifact["items"] if row.get("behavior_scenarios")}
    checks = {}
    for entry in handoff["actions"]:
        action = entry["action"]
        if action["method"] not in FILE_CHECK_METHODS:
            continue
        for scenario in entry["scenarios"]:
            node_id, design_id = scenario["design_node_id"], scenario["design_id"]
            if action["path"] in outputs.get((node_id,design_id),()):
                checks.setdefault(design_id,[]).append((scenario,entry["case_id"],action))
    return checks


def development_file_checks_for_operation(ctx):
    """Project a controller-pinned approval handoff into checks for the node tools."""
    from packages.dynamic_workflow.stage_contracts import SCENARIO_FILE_CONTRACT_VERSIONS

    designs = ctx.get("approved_by_kind",{}).get("design",{}).get("items",[])
    if (ctx.get("contract_version") not in SCENARIO_FILE_CONTRACT_VERSIONS or
            not any(row.get("behavior_scenarios") for row in designs)):
        return {}
    handoff = ctx.get("approved_case_handoff")
    if not handoff or digest(handoff)!=ctx.get("_terminal",{}).get("approved_case_handoff_sha256"):
        raise ValueError("开发阶段的已审动作与执行固定版本不一致，请重新执行本步。")
    return development_file_checks(ctx["inputs"],handoff)


def development_file_issues(data_dir, evidence, design_id, checks, *, db=None):
    if not checks:
        return []
    closure = evidence.closures.get(design_id,{})
    issues = []
    for scenario, case_id, action in checks:
        path = action["path"]
        matches = [evidence.files[ref] for ref in closure.get("file_refs",[])
                   if ref in evidence.files and evidence.files[ref]["path"]==path]
        try:
            record, = matches
            if (evidence.read_visible is not None and
                    evidence.current_sources.get(path.casefold())!=(path,record["sha256"])):
                issue = "当前文件版本已变化，请重新核对"
            else:
                _, content = (_read_evidence_file(db,record) if db is not None else
                              read_evidence_file(data_dir,record))
                issue = file_check_issue(content,path,record["sha256"],action["method"],action.get("expected",""))
        except (OSError,sqlite3.Error,ValueError):
            issue = "无法核对完成回执固定的文件"
        if issue:
            issues.append(f'{design_id} / {scenario["scenario_id"]} · {case_id} / {action["id"]} '
                          f'的开发输出「{path}」未通过已审文件检查（{issue}）。')
    return issues


def suite_input_files(data_dir, records):
    """Read retained input manifests from verified suite receipts."""
    if not records:
        return
    with ledger(data_dir) as db:
        db.execute("BEGIN")
        for record in records:
            sha=record.get("source_manifest_sha256")
            if not sha or not _verified(db,record):
                raise ValueError("容器测试的原输入回执无法核对")
            row=db.execute("SELECT content FROM blobs WHERE sha=?",(sha,)).fetchone()
            if row is None:
                if record.get("source_manifest_retained"):
                    raise ValueError("容器测试的原输入清单无法读取")
                continue
            if _hash(row[0])!=sha:
                raise ValueError("容器测试的原输入清单校验失败")
            manifest=json.loads(row[0])
            if (not isinstance(manifest,list) or len(manifest)!=record.get("input_file_count")
                    or any(not isinstance(pair,list) or len(pair)!=2 or not isinstance(pair[0],str)
                           or not isinstance(pair[1],str) for pair in manifest)):
                raise ValueError("容器测试的原输入清单格式无效")
            yield from manifest


def claim_delegate(ctx):
    limit=ctx["max_subagents"]
    with ledger(ctx["_data_dir"]) as db:
        db.execute("BEGIN IMMEDIATE")
        scope=_scope(ctx)
        row=db.execute("SELECT count FROM delegates WHERE scope=?",(scope,)).fetchone()
        count=row[0] if row else 0
        if not 0<=count<limit:raise ValueError("本节点的子 Agent 名额已用完")
        db.execute("INSERT OR REPLACE INTO delegates VALUES(?,?)",(scope,count+1))


def complete_design_item(ctx,design_id,file_receipts):
    from packages.dynamic_workflow.stage_assertions import DevelopmentEvidence, build_output_paths, design_output_issue
    from packages.dynamic_workflow.stage_contracts import (
        BUILD_INPUT_CONTRACT_VERSIONS, DESIGN_FILES_CONTRACT_VERSIONS, TRACE_CONTRACT_VERSIONS,
    )
    designs=ctx.get("approved_by_kind",{}).get("design",{}).get("items",[])
    design=next((row for row in designs if row["id"]==design_id),None)
    if design is None or not file_receipts or len(file_receipts)>256 or len(set(file_receipts))!=len(file_receipts):
        raise ValueError("请引用已审设计编号及对应的文件回执")
    checks = ctx.get("_development_file_checks")
    if checks is None:
        checks = development_file_checks_for_operation(ctx)
    checks = checks.get(design_id, ())
    with ledger(ctx["_data_dir"]) as db:
        db.execute("BEGIN IMMEDIATE")
        visible=_visible(db,ctx)
        paths, file_records = [], []
        version=ctx.get("contract_version")
        # A rework session can reuse the exact previously approved files it inherited.
        inherited=set(ctx.get("prior_file_ids", []))
        inherited.update(r["id"] for r in ctx.get("prior_evidence", []) if r.get("kind")=="file")
        for ident in file_receipts:
            row=db.execute("SELECT record FROM receipts WHERE id=? AND scope=?", (ident,_scope(ctx))).fetchone()
            if row is None and version in DESIGN_FILES_CONTRACT_VERSIONS and ident not in inherited:
                raise ValueError("开发项须使用本阶段或本次返工承接的已审文件回执")
            r=json.loads(row[0]) if row else next((record for e in ctx.get("approved_evidence",[])
                        if e.get("id")==ident and (record:=_verified(db,e))),{})
            if r.get("kind")!="file" or visible.get(r["path"].casefold())!=(r["path"],r["sha256"]):
                raise ValueError("开发项引用的文件回执已过期或不属于此节点")
            paths.append(r["path"])
            file_records.append(r)
        if version in TRACE_CONTRACT_VERSIONS and (issue:=design_output_issue(design,paths)):
            raise ValueError(issue)
        candidate = {"kind":"design_item","design_id":design_id,"file_refs":file_receipts}
        if checks:
            evidence = DevelopmentEvidence([*file_records,candidate])
            if issues := development_file_issues(ctx["_data_dir"],evidence,design_id,checks,db=db):
                raise ValueError(issues[0])
        if version in BUILD_INPUT_CONTRACT_VERSIONS and design.get("build"):
            build_ids = [*ctx.get("prior_build_ids",[]),*(row["id"] for row in ctx.get("prior_evidence",[])
                                                        if row.get("kind")=="build")]
            previous = [json.loads(row[0]) for row in db.execute(
                "SELECT record FROM receipts WHERE scope=? AND id IN (SELECT value FROM json_each(?)) ORDER BY rowid",
                (_scope(ctx),json.dumps(build_ids)))]
            evidence = DevelopmentEvidence([*previous,*_operation_records(db,ctx),*file_records,candidate],
                visible=lambda:[{"path":path,"sha256":sha} for path,sha in visible.values()])
            if issue := evidence.build_issue(design_id,design["build"],generated=build_output_paths(designs)):
                raise ValueError(issue)
        return _record(db,ctx,"design_item",design_id=design_id,file_refs=file_receipts)
