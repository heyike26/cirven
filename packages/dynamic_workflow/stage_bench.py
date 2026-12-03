"""Bind local bench runs to their original engineering workflow stage and reviews."""
from base64 import urlsafe_b64encode
from contextlib import contextmanager
from hmac import digest as hmac_digest
from time import time

from pydantic import ValidationError

from packages.domain.store import Conflict, InvalidInput, NotFound
from packages.domain.tasks import digest
from packages.dynamic_workflow.bench_link import Bench, Plan, Question, Rejected, Step, digest as credential_digest, render
from packages.dynamic_workflow.stage_runs import StageRuns

_STOP_RECEIPT_GRACE_SECONDS = 45


def _stage_context(owner, db, project_id, conversation_id, run_id, node_id, *, live):
    parent, child = owner._scope(db, project_id, conversation_id, write=live)
    if child != run_id:
        raise NotFound("请从原测试会话打开台架联调。")
    run = owner._run(db, project_id, parent, run_id)
    node = next((node for node in run["definition"]["nodes"] if node["id"] == node_id), None)
    if not node or node["kind"] != "testing":
        raise NotFound("只有测试阶段可以使用台架联调。")
    try:
        stage, historical = owner._trace_stage(db, run, conversation_id, node_id)
    except NotFound:
        raise NotFound("找不到此测试会话。") from None
    if live and (historical or run.get("active_node_id") != node_id
                 or stage["status"] not in {"ready", "review", "needs_input"}):
        raise Conflict("测试会话或工作流已变化，原联调暂停。")
    return run, node, stage


def binding_current(db, binding):
    """Run inside the same SQLite transaction as peer dispatch and submission."""
    owner = StageRuns(None, None, None, None)
    try:
        run, node, _ = _stage_context(
            owner, db, binding["project_id"], binding["stage_session_id"],
            binding["workflow_run_id"], binding["node_id"], live=True,
        )
        inputs = {key: None for key in node["inputs"]}
        if (owner._input_versions(run, inputs) != binding["input_reviews"] or
                any(stage["node_id"] in inputs and stage["status"] != "approved" for stage in run["stages"])):
            return False
        visible = owner._trace_visibility(db, run)
        return all(visible(item["stage_session_id"]) for item in binding["input_reviews"].values())
    except (Conflict, NotFound):
        return False


def _basis(owner, db, run, node, stage, case_id):
    owner._require_current_input_scope(db, run, stage, node)
    inputs, by_kind, _ = owner._approved(db, run, node)
    cases = [row for row in by_kind.get("cases", {}).get("items", []) if row["id"] == case_id]
    if len(cases) != 1:
        raise InvalidInput("台架联调必须关联唯一的已审测试用例。")
    return {
        "project_id": run["project_id"],
        "workflow_run_id": run["id"],
        "node_id": node["id"],
        "stage_session_id": stage["stage_session_id"],
        "case_id": case_id,
        "case_sha256": digest(cases[0]),
        "input_reviews": owner._input_versions(run, inputs),
    }


def launch(owner, project_id, conversation, run_id, node_id, operation_id, expected_revision, case_id, plan):
    with owner.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        run, node, stage = _stage_context(owner, db, project_id, conversation, run_id, node_id, live=True)
        if run["revision"] != expected_revision:
            raise Conflict("工作流已更新，请重新读取当前测试计划。")
        binding = _basis(owner, db, run, node, stage, case_id)
        bench_id = digest(["stage-bench", project_id, run_id, conversation, operation_id])[:32]
        plan_sha256 = digest(plan.model_dump())
        bench = Bench(owner.store.database)
        try:
            bench.start_in(db, plan, run=bench_id, binding=binding, plan_sha256=plan_sha256,
                           operation_id=operation_id)
        except Rejected as exc:
            raise Conflict(str(exc)) from exc
        return {"id": bench_id, "binding": binding, "plan_sha256": plan_sha256}


@contextmanager
def _bound_state(owner, scope, bench_id, *, live, write=False):
    bench = Bench(owner.store.database)
    manager = bench._operation if write else bench.read_scope
    try:
        with manager(bench_id) as (db, state):
            run, node, stage = _stage_context(owner, db, *scope, live=live)
            project_id, conversation_id, run_id, node_id = scope
            binding = state.get("binding")
            if not binding or any(binding[field] != value for field, value in (
                ("project_id", project_id), ("workflow_run_id", run_id),
                ("node_id", node_id), ("stage_session_id", conversation_id),
            )):
                raise NotFound("此测试会话没有这份台架联调记录。")
            if live and (_basis(owner, db, run, node, stage, binding["case_id"]) != binding
                         or not binding_current(db, binding)):
                raise Conflict("原联调所依据的审核版本已变化。")
            yield db, state, run, node, stage, binding
    except Rejected as exc:
        raise NotFound("此测试会话没有这份台架联调记录。") from exc


def listener_scope(owner, scope, bench_id, *, live):
    with _bound_state(owner, scope, bench_id, live=live) as (_, state, *_):
        if live and "stop" in state:
            raise Conflict("联调已终止。")


def listener_current(database, bench_id):
    with Bench(database).read_scope(bench_id) as (db, state):
        if not state.get("binding") or not binding_current(db, state["binding"]):
            raise Conflict("原联调或审核依据已变化。")
        stopped = state.get("stop")
        # Existing stations can recover the terminal state across a request timeout and retry.
        if stopped and time() >= stopped["at"] + _STOP_RECEIPT_GRACE_SECONDS:
            return "run_stopped"
        return None


def _token(secret, bench_id, role, operation_id):
    data = render(["cirven-bench-token-v1", bench_id, role, operation_id]).encode()
    return urlsafe_b64encode(hmac_digest(secret, data, "sha256")).decode().rstrip("=")


def credential_operation(owner, scope, bench_id, operation_id, role, action, expected_version, secret):
    with _bound_state(owner, scope, bench_id, live=True, write=True) as (_, state, *_):
        operations = state.setdefault("credential_operations", {})
        intent = {"role": role, "action": action, "expected_version": expected_version}
        if prior := operations.get(operation_id):
            if any(prior[key] != value for key, value in intent.items()):
                raise Conflict("原操作标识已用于另一项工位操作。")
            return prior
        current = Bench.credential_version(state, role)
        if current != expected_version:
            raise Conflict("工位凭据已更新，请刷新后重试。")
        if action == "issue":
            if role not in Bench.participants(state):
                raise Conflict("该工位不在本次联调计划中。")
            if current is not None:
                raise Conflict("已有有效凭据，请先撤销。")
            if "stop" in state:
                raise Conflict("联调已终止。")
            Bench._refresh(state, time())
            if any(step["role"] == role and step["state"] == "dispatched" for step in state["steps"].values()):
                raise Conflict("该工位还有正在执行的派发。")
            token = _token(secret, bench_id, role, operation_id)
            state["credentials"][role] = credential_digest(token.encode())
        elif action == "revoke" and current is not None:
            Bench.unpair_in(state, role)
        else:
            raise Conflict("该工位没有可撤销的凭据。")
        receipt = {"operation_id": operation_id, **intent, "version": Bench.credential_version(state, role)}
        operations[operation_id] = receipt
        return receipt


def credential_receipt(owner, scope, bench_id, operation_id):
    with _bound_state(owner, scope, bench_id, live=False) as (_, state, *_):
        if receipt := state.get("credential_operations", {}).get(operation_id):
            return receipt
    raise NotFound("尚未记录此工位操作。")


def credential_download(owner, scope, bench_id, operation_id, secret):
    with _bound_state(owner, scope, bench_id, live=True) as (_, state, *_):
        receipt = state.get("credential_operations", {}).get(operation_id)
        if not receipt or receipt["action"] != "issue":
            raise NotFound("没有这份工位凭据。")
        role = receipt["role"]
        token = _token(secret, bench_id, role, operation_id)
        if state["credentials"].get(role) != credential_digest(token.encode()):
            raise Conflict("工位凭据已撤销、替换或无法由当前安装核验。")
        return {"run": bench_id, "role": role, "token": token}


def _credential_status(state):
    versions = {role: Bench.credential_version(state, role) for role in state["credentials"]}
    issues = {event["role"]: event["operation_id"] for event in state.get("credential_operations", {}).values()
              if event["action"] == "issue" and event["version"] == versions.get(event["role"])}
    return {"credential_versions": versions, "credential_issues": issues}


def _supplements(state):
    return [item for step in state["steps"].values() for question in Bench._questions(step)
            if (item := question.get("supplement"))]


def _late_reviews(state):
    return [review for step in state["steps"].values() if (review := step.get("late_review"))]


def review_supplement(owner, scope, bench_id, question_id, supplement_operation, operation_id, disposition, note):
    note = note.strip()
    if not note:
        raise InvalidInput("请填写复核理由。")
    with _bound_state(owner, scope, bench_id, live=True, write=True) as (_, state, *_):
        if any(item["operation_id"] == operation_id for item in _late_reviews(state)):
            raise Conflict("原复核操作已绑定另一份证据。")
        supplements = _supplements(state)
        intent = {"operation_id": operation_id, "question_id": question_id, "supplement_operation": supplement_operation,
                  "disposition": disposition, "note": note}
        for item in supplements:
            review = item.get("review", {})
            if review.get("operation_id") == operation_id:
                if any(review.get(key) != value for key, value in intent.items()):
                    raise Conflict("原复核操作已绑定另一份答复或结论。")
                return review
        target = next((item for item in supplements if
                       (item["question_id"], item["operation_id"]) == (question_id, supplement_operation)), None)
        if target is None:
            raise NotFound("没有找到原补充答复。")
        if "review" in target:
            raise Conflict("该补充答复已有复核结论，请刷新查看。")
        target["review"] = {**intent, "at": time()}
        return target["review"]


def _verify_late_observation(step, dispatch, frame_sha256):
    observation = step.get("late_observation")
    if (not observation or observation["dispatch"] != dispatch or step.get("dispatch") != dispatch
            or step["state"] != "unconfirmed" or step.get("reason") != "dispatch_expired"):
        raise Conflict("无法核对该步骤的原迟到回帧。")
    try:
        frame = Bench._recorded_frame(observation["frame"])
    except ValidationError as exc:
        raise Conflict("原回帧内容或摘要无法核对。") from exc
    serial = frame.serial_observation
    if (frame.sha256 != frame_sha256 or serial.baud != step.get("serial_baud")
            or serial.exchange.model_dump() != {**(step.get("serial_exchange") or {}), "dispatch": dispatch}):
        raise Conflict("原回帧与串口派发计划不一致。")


def review_late_reply(owner, scope, bench_id, step_id, dispatch, frame_sha256, operation_id, disposition, note):
    note = note.strip()
    if not note:
        raise InvalidInput("请填写复核理由。")
    intent = {"step": step_id, "dispatch": dispatch, "frame_sha256": frame_sha256, "operation_id": operation_id,
              "disposition": disposition, "note": note}
    with _bound_state(owner, scope, bench_id, live=False, write=True) as (db, state, _, _, _, binding):
        for review in _late_reviews(state):
            if review["operation_id"] == operation_id:
                if any(review[key] != value for key, value in intent.items()):
                    raise Conflict("原复核操作已绑定另一份证据或结论。")
                return review
        if any(item.get("review", {}).get("operation_id") == operation_id for item in _supplements(state)):
            raise Conflict("原复核操作已绑定另一份证据。")
        step = state["steps"].get(step_id)
        if step is None:
            raise NotFound("没有找到原迟到回帧。")
        run, node, stage = _stage_context(owner, db, *scope, live=True)
        if not binding_current(db, binding) or _basis(owner, db, run, node, stage, binding["case_id"]) != binding:
            raise Conflict("原联调的审核依据已变化。")
        plan = _verified_original_plan(state)
        _verify_late_observation(step, dispatch, frame_sha256)
        if "late_review" in step:
            raise Conflict("这份回帧已有复核结论，请刷新查看。")
        review = {**intent, "at": time()}
        if disposition == "retest":
            review["retest_steps"] = [item.id for item in _affected_plan(plan, step_id).steps]
        step["late_review"] = review
        return review


def _verified_original_plan(state):
    """Recover the plan from old and current rows, excluding runtime question fields."""
    steps = []
    for stored in state["steps"].values():
        item = {key: stored[key] for key in Step.model_fields if key in stored and key != "question"}
        planned = next((entry for entry in Bench._questions(stored) if "wait_seconds" in entry), None)
        if planned is not None:
            item["question"] = {name: planned[name] for name in Question.model_fields if name in planned}
        steps.append(item)
    try:
        scoped = Bench.scoped_retest(state.get("retest_origin"))
        plan = Plan.model_validate({"steps": steps}).checked(require_both_roles=not scoped)
    except (ValidationError, Rejected):
        raise Conflict("无法验证原联调计划，请按当前测试依据新建联调。") from None
    if digest(plan.model_dump()) != state["plan_sha256"]:
        raise Conflict("原联调计划摘要不符，请按当前测试依据新建联调。")
    return plan


def _affected_plan(plan, target):
    """Include the affected branch and the dependencies needed to verify it afresh."""
    selected = {target}
    for step in plan.steps:
        if selected.intersection(step.after):
            selected.add(step.id)
    for step in reversed(plan.steps):
        if step.id in selected:
            selected.update(step.after)
    return Plan(steps=[step for step in plan.steps if step.id in selected]).checked(require_both_roles=False)


def _start_reviewed_retest(db, state, binding, plan, origin, reviewed_answer=None):
    review = origin["review_operation_id"]
    if not Bench.scoped_retest(origin) and Bench.scoped_retest(state.get("retest_origin")):
        origin = {**origin, "scope": "affected"}
    child = digest(["stage-bench-retest", state["run"], review])[:32]
    try:
        Bench.start_in(db, plan, run=child, binding=binding, plan_sha256=digest(plan.model_dump()), operation_id=child,
                       retest_origin=origin, reviewed_answer=reviewed_answer)
    except Rejected as exc:
        raise Conflict(str(exc)) from exc
    state.setdefault("retests", {})[review] = child
    return {"id": child}


def launch_retest(owner, scope, bench_id, review_operation_id, expected_revision):
    with _bound_state(owner, scope, bench_id, live=False, write=True) as (db, state, run, _, _, binding):
        # A read of the original receipt remains possible after the workflow advances.
        if previous := state.get("retests", {}).get(review_operation_id):
            return {"id": previous}
        if run["revision"] != expected_revision:
            raise Conflict("工作流已更新，请刷新后核对原复核。")
        run, node, stage = _stage_context(owner, db, *scope, live=True)
        if not binding_current(db, binding) or _basis(owner, db, run, node, stage, binding["case_id"]) != binding:
            raise Conflict("原联调的审核依据已变化，请按当前用例安排复测。")
        plan = _verified_original_plan(state)
        late = next((item for item in _late_reviews(state) if item["operation_id"] == review_operation_id), None)
        if late is not None:
            if late["disposition"] != "retest":
                raise Conflict("该回帧复核没有要求复测。")
            step = state["steps"][late["step"]]
            _verify_late_observation(step, late["dispatch"], late["frame_sha256"])
            origin = {"kind": "late_reply", "run": bench_id, "review_operation_id": review_operation_id,
                      "step": late["step"], "dispatch": late["dispatch"], "frame_sha256": late["frame_sha256"],
                      "source_plan_sha256": state["plan_sha256"]}
            affected = _affected_plan(plan, late["step"])
            if [item.id for item in affected.steps] != late.get("retest_steps"):
                raise Conflict("复测步骤与已复核范围不一致。")
            return _start_reviewed_retest(db, state, binding, affected, origin)
        for step in plan.steps:
            for question in Bench._questions(state["steps"][step.id]):
                answer = question.get("supplement", {})
                review = answer.get("review", {})
                if review.get("operation_id") != review_operation_id:
                    continue
                if review["disposition"] != "retest" or step.question is None or step.question.kind != "analysis":
                    raise Conflict("此复核没有可沿用的复测依据。")
                if (step.question.prompt, step.question.operator) != (question["prompt"], answer["operator"]):
                    raise Conflict("原问题归属无法核对。")
                origin = {"run": bench_id, "review_operation_id": review_operation_id, "step": step.id,
                          "question_id": answer["question_id"], "dispatch": answer["dispatch"],
                          "answer_sha256": credential_digest(answer["text"].encode())}
                return _start_reviewed_retest(db, state, binding, plan, origin, answer["text"])
    raise NotFound("找不到此联调的复测复核。")


def recover_analysis(owner, scope, bench_id, step_id, source_dispatch, expected_revision):
    with _bound_state(owner, scope, bench_id, live=False, write=True) as (db, state, run, _, _, binding):
        step = state["steps"].get(step_id)
        if step is None:
            raise NotFound("找不到原联调步骤。")
        for receipt in step.get("analysis_recoveries", ()):
            if receipt["source_dispatch"] == source_dispatch:
                return receipt
        if run["revision"] != expected_revision:
            raise Conflict("工作流已更新，请刷新原报告。")
        run, node, stage = _stage_context(owner, db, *scope, live=True)
        if not binding_current(db, binding) or _basis(owner, db, run, node, stage, binding["case_id"]) != binding:
            raise Conflict("原联调的审核依据已变化。")
        _verified_original_plan(state)
        try:
            return Bench.recover_analysis(state, step_id, source_dispatch, time())
        except (Rejected, ValidationError) as exc:
            raise Conflict("原回帧或派发无法核对，请刷新原报告。") from exc


def result(owner, project_id, conversation, run_id, node_id, bench_id):
    scope = project_id, conversation, run_id, node_id
    with _bound_state(owner, scope, bench_id, live=False) as (db, state, run, node, stage, binding):
        current = binding_current(db, binding)
        if current:
            try:
                current = _basis(owner, db, run, node, stage, binding["case_id"]) == binding
            except (Conflict, InvalidInput, NotFound):
                current = False
        if not current:
            # Preserve recorded evidence and avoid inventing later timeout decisions for this history.
            for step in state["steps"].values():
                if step["state"] == "dispatched":
                    step.update(state="unconfirmed", reason="workflow_scope_unavailable")
        observed = Bench.summarize(state, refresh=current)
        snapshot = {
            "binding": binding,
            "plan_sha256": state["plan_sha256"],
            "workflow_state": "current" if current else "stale",
            "evidence_kind": "supplementary_file_snapshot",
            **{key: state[key] for key in ("retests", "retest_origin") if key in state},
            **observed,
        }
        contacts = Bench.station_contacts(db, state, observed["steps"]) if current else {}
        late = {"awaiting_late_frame": True} if current and Bench.awaiting_late_frame(state) else {}
        return {**snapshot, "snapshot_sha256": digest(snapshot),
                "station_contacts": contacts, **late, **_credential_status(state)}


def linked_runs(owner, project_id, conversation, run_id, node_id):
    with owner.store.connect() as db:
        db.execute("BEGIN")
        _stage_context(owner, db, project_id, conversation, run_id, node_id, live=False)
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bench_runs'").fetchone():
            return []
        return [dict(row) for row in db.execute(
            "SELECT id,json_extract(body, '$.binding.case_id') AS case_id,"
            "json_extract(body, '$.operation_id') AS operation_id,"
            "json_extract(body, '$.started_at') AS started_at,"
            "json_extract(body, '$.retest_origin.run') AS retest_of FROM bench_runs "
            "WHERE json_extract(body, '$.binding.stage_session_id')=? "
            "AND json_extract(body, '$.binding.workflow_run_id')=? "
            "AND json_extract(body, '$.binding.project_id')=? "
            "AND json_extract(body, '$.binding.node_id')=? ORDER BY rowid DESC LIMIT 30",
            (conversation, run_id, project_id, node_id),
        )]
