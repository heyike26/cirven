"""Recheck an approved test with only the project files actually being delivered."""
from collections import defaultdict
from hashlib import sha256
from io import BytesIO
from pathlib import PurePosixPath
from zipfile import ZipFile

from packages.domain.tasks import digest
from packages.dynamic_workflow.stage_assertions import action_digest, passing_check
from packages.dynamic_workflow.stage_delivery import (
    TestedSubjectIssue, _delivery_entries, _path_key, approved_delivery_files, require_tested_delivery_subjects,
    review_delivery_members,
)
from packages.dynamic_workflow.stage_workspace import read_evidence_file, stage_scope, suite_input_files, verified_check_receipts


def bound_release_checks(records):
    return [record for record in records
            if record.get("kind")=="check" and record.get("method")=="container_suite"
            and record.get("source_manifest_retained") is True and record.get("subject") and passing_check(record)]


def approved_suite_actions(snapshots, latest_checks):
    """Resolve each passing bound suite in its own approved testing ancestry."""
    cases = {source["approval_sha256"]:approval["artifact"]["items"]
             for source,approval,kind,_,_ in snapshots if kind=="cases"}
    for _,approval,kind,parents,_ in snapshots:
        if kind!="testing":
            continue
        selected = [case for parent in parents for case in cases.get(parent["approval_sha256"],[])]
        for check in bound_release_checks(latest_checks(approval["verified_evidence"])):
            actions = [(case,action) for case in selected if case["id"]==check["case_id"]
                       for action in case["actions"]
                       if action["id"]==check["action_id"] and action_digest(action)==check["action_sha256"]]
            if len(actions)!=1:
                raise ValueError("交付复测无法唯一核对原审核用例动作")
            case, action = actions[0]
            yield check, case, action


def replay_case_bindings(snapshots, latest_checks):
    return {check["id"]:{**case,"actions":[action]}
            for check,case,action in approved_suite_actions(snapshots,latest_checks)}


def _observed_generations(checks):
    outputs = defaultdict(set)
    for check in checks:
        subject = check["subject"]
        for observation in (check, check.get("control") or {}):
            if observation.get("output_files_match") is True:
                outputs[(subject["path"], subject["sha256"])].update(
                    (item["path"],item["sha256"]) for item in observation.get("output_files",[])
                    if item["state"]=="present")
    return outputs


def release_replay_tasks(data_dir, artifact, archive_members, records, *, directories=()):
    """Rebuild each extraction root with only proven generated outputs excluded."""
    checks = bound_release_checks(records)
    if not checks:
        return []
    submitted = [{**item,"members":archive_members.get(item["id"],[])} for item in artifact["items"]]
    roots = defaultdict(dict)
    for file, location in _delivery_entries(submitted):
        roots[location[:-1]][file["path"]] = file["sha256"]
    explicit_folders = {tuple(item["root"]):item["paths"] for item in directories}
    generations = _observed_generations(checks)
    basis = digest(artifact)
    tasks = []
    for check in checks:
        original = dict(suite_input_files(data_dir,[check]))
        subject = check["subject"]
        if original.get(subject["path"])!=subject["sha256"]:
            raise ValueError("原测试输入清单与已审运行程序不一致")
        generated = generations.get((subject["path"], subject["sha256"]), set())
        watched = {_path_key(item["path"]) for observation in (check, check.get("control") or {})
                   for item in observation.get("output_files",[])}
        for root, files in sorted(roots.items()):
            if files.get(subject["path"])!=subject["sha256"]:
                continue
            inputs = {}
            for path, checksum in files.items():
                if _path_key(path) not in watched:
                    inputs[path] = checksum
                elif (path, checksum) not in generated:
                    location = " → ".join((*root, path))
                    raise ValueError(f"交付文件 {location} 缺少同一程序在原测试实际生成该路径和字节的证据，"
                                     "无法从交付包复测输入中移除。")
            implied_folders = {str(parent) for path in inputs for parent in PurePosixPath(path).parents}
            empty_folders = [path for path in explicit_folders.get(root,()) if path not in implied_folders]
            if inputs==original and not empty_folders:
                continue
            supplied = sorted([path,checksum] for path,checksum in inputs.items())
            proof = {"test_receipt_id":check["id"],"action_sha256":check["action_sha256"],
                     "artifact_sha256":basis,"root":list(root),
                     "source_manifest_sha256":action_digest(supplied)}
            if empty_folders:
                proof["empty_directories"] = empty_folders
            tasks.append({"proof":proof,"files":supplied,"subject":subject,"case_id":check["case_id"]})
    return tasks


def _release_bytes(data_dir, artifact, evidence, task):
    sources = approved_delivery_files({"verified_evidence":evidence})
    files = {item["path"]:item["sha256"] for item in artifact["items"]}
    root = task["proof"]["root"]
    if root:
        _, raw = read_evidence_file(data_dir,sources[(root[0],files[root[0]])])
        for nested in root[1:]:
            with ZipFile(BytesIO(raw)) as archive:
                raw = archive.read(nested)
        with ZipFile(BytesIO(raw)) as archive:
            result = {path:archive.read(path) for path,_ in task["files"]}
    else:
        result = {path:read_evidence_file(data_dir,sources[(path,checksum)])[1]
                  for path,checksum in task["files"]}
    if any(sha256(result[path]).hexdigest()!=checksum for path,checksum in task["files"]):
        raise ValueError("交付复测输入版本与已审文件不一致")
    return result


def execute_release_replays(ctx, artifact, evidence):
    """Run only from verified packaging bytes, using the already reviewed OCI action."""
    from packages.dynamic_workflow.stage_suite import run_suite
    from packages.dynamic_workflow.stage_tool_server import check_owner

    sources = [*ctx["approved_evidence"],*evidence]
    try:
        checks = ctx["delivery_test_checks"]
        members,directories = review_delivery_members(ctx["_data_dir"],artifact,evidence,ctx["approved_evidence"],checks=checks)
        require_tested_delivery_subjects(artifact,members,checks)
        tasks = release_replay_tasks(ctx["_data_dir"],artifact,members,checks,directories=directories)
    except ValueError:
        # The existing structural approval gate reports invalid files without running any code.
        return []
    plans = ctx["delivery_replay_cases"]
    replayed = []
    progress = ctx.get("_progress")
    if tasks and progress:
        progress(0,len(tasks),"核对交付包运行环境")
    for task in tasks:
        proof = task["proof"]
        if proof["test_receipt_id"] not in plans:
            raise ValueError("找不到交付复测引用的原审核用例")
        check_owner(ctx)
        content = _release_bytes(ctx["_data_dir"],artifact,sources,task)
        case = plans[proof["test_receipt_id"]]
        action, = case["actions"]
        subject = task["subject"]
        scope = {**ctx,"approved_by_kind":{"cases":{"items":[case]}},
                 "approved_subjects":{subject["path"]:subject}}
        replayed.append(run_suite(scope,task["case_id"],action["argv"],action["timeout_seconds"],
                                  release_files=content,release_replay=proof))
        if progress:
            progress(len(replayed),len(tasks),"已记录交付包复测")
    return replayed


def verify_release_replays(data_dir, run, stage, tasks, records):
    if not tasks:
        return []
    witnessed = defaultdict(list)
    for record in records:
        proof = record.get("release_replay")
        if (isinstance(proof,dict) and record.get("method")=="container_suite"
                and passing_check(record) and record.get("action_sha256")==proof.get("action_sha256")
                and record.get("source_manifest_sha256")==proof.get("source_manifest_sha256")):
            witnessed[digest(proof)].append(record)
    candidates, result = {}, []
    for task in tasks:
        proof = task["proof"]
        matching = [record for record in witnessed[digest(proof)]
                    if record["release_replay"]==proof and record.get("case_id")==task["case_id"]
                    and record.get("subject")==task["subject"]]
        if not matching:
            where = " → ".join(proof["root"]) or "松散文件"
            if directories := proof.get("empty_directories"):
                path = "!/".join((*proof["root"],directories[0]))
                raise TestedSubjectIssue("directory_replay_required",path,
                    f"「{where}」的归档目录 {directories[0]} 与原测试不同，尚缺通过的交付包复测。请核对运行依赖和本次记录。")
            raise ValueError(f"「{where}」的实际文件范围与原测试不同，尚缺通过的交付包复测。请核对运行依赖和本次记录。")
        record = matching[-1]
        if list(suite_input_files(data_dir,[record]))!=task["files"]:
            raise ValueError("交付复测的实际输入清单无法核对。")
        candidates[record["id"]] = record
        result.append({**proof,"receipt_id":record["id"],"image_id":record["image_id"],
                       "input_file_count":record["input_file_count"],"exit_code":record["exit_code"],
                       "observed_output_sha256":record.get("observed_output_sha256"),
                       "control_exit_code":record.get("control",{}).get("exit_code")})
    scope = stage_scope(run["project_id"],run["id"],stage["stage_session_id"])
    if verified_check_receipts(data_dir,scope,candidates,{stage["operation_id"]})!=candidates.keys():
        raise ValueError("交付复测回执无法核对为当前交付执行，请重新执行此步。")
    return result
