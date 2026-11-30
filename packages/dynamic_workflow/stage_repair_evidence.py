"""Carry reproducible test failures into development review with their exact evidence."""
import json

from packages.dynamic_workflow.stage_assertions import FILE_CHECK_METHODS, action_digest, planned_design_files
from packages.dynamic_workflow.stage_workspace import file_check_issue, ledger, read_evidence_file, stage_scope


def _file_heads(records):
    return {record["path"]:record for record in records if record.get("kind")=="file"}


def repair_targets(cases, failures, previous, designs, approval_sha256):
    """Bind failed automatic actions that actually observed this approved development."""
    actions = {(case["id"],action["id"],action_digest(action)):action
               for case in cases for action in case.get("actions",[])}
    files = _file_heads(previous["verified_evidence"])
    targets = []
    for record in failures:
        if record.get("status")!="failed" or record.get("kind")!="check":
            continue
        case_id, action_id, action_sha = (record.get(key) for key in ("case_id","action_id","action_sha256"))
        action = actions.get((case_id,action_id,action_sha))
        if not action or action["method"]!=record.get("method"):
            continue
        method = action["method"]
        target = {"case_id":case_id,"action_id":action_id,"method":method,
                  "failure_receipt_id":record["id"],"failure_receipt_sha256":action_digest(record)}
        if method in FILE_CHECK_METHODS:
            path = action["path"]
            original = files.get(path)
            if not original or record.get("path")!=path or record.get("sha256")!=original["sha256"]:
                continue
            target.update(path=path,expected=action.get("expected",""),original_sha256=original["sha256"])
        elif method=="container_suite" and record.get("limit") is None:
            subject = record.get("subject") or {}
            path = action.get("subject_path")
            original = files.get(path)
            if (not original or subject.get("path")!=path or subject.get("file_receipt_id")!=original["id"]
                    or subject.get("sha256")!=original["sha256"]
                    or subject.get("stage_session_id")!=previous["stage_session_id"]
                    or subject.get("approval_sha256")!=approval_sha256):
                continue
            related = [design for design in designs if any(
                (row["case_id"],row["action_id"])==(case_id,action_id) for row in design.get("behavior_scenarios",[]))]
            declared = {path for design in related for path in planned_design_files(design)}
            target["related_files"] = {name:files[name]["sha256"] for name in sorted(declared|{path}) if name in files}
        else:
            continue
        targets.append(target)
    return targets


def verify_repair(data_dir, project, run, request, records):
    targets = request.get("repair_targets",[])
    if not targets:
        return [],[]
    scope = stage_scope(project,run,request["from_session_id"])
    files = _file_heads(records)
    cached, proofs, issues = {}, [], []
    with ledger(data_dir) as db:
        for target in targets:
            label = f"{target['case_id']} / {target['action_id']}"
            identity = target["failure_receipt_id"]
            row = db.execute("SELECT record FROM receipts WHERE scope=? AND id=?",(scope,identity)).fetchone()
            if not row or action_digest(json.loads(row[0]))!=target["failure_receipt_sha256"]:
                issues.append(f"{label} 的原失败回执无法核对，请恢复原测试记录")
                continue
            proof = {key:target[key] for key in ("case_id","action_id","method","failure_receipt_id")}
            if "path" in target:
                path = target["path"]
                file = files.get(path)
                if not file:
                    issues.append(f"{label} 缺少修复后文件 {path} 的当前开发回执")
                    continue
                try:
                    if file["id"] not in cached:
                        cached[file["id"]] = read_evidence_file(data_dir,file)[1]
                    failed = file_check_issue(cached[file["id"]],path,file["sha256"],target["method"],target["expected"])
                except (ValueError,OSError,RuntimeError):
                    issues.append(f"{label} 的修复文件 {path} 无法核对")
                    continue
                if failed:
                    issues.append(f"{label} 的原失败检查仍未通过：{path}")
                    continue
                proof.update(result="original_file_check_passed",files=[
                    _changed_file(file,target["original_sha256"]),
                ])
            else:
                changed = [_changed_file(files[path],original) for path,original in target["related_files"].items()
                           if path in files and files[path]["sha256"]!=original]
                if not changed:
                    issues.append(f"{label} 的相关实现仍是原失败版本。请修复后重新登记对应设计项。")
                    continue
                proof.update(result="related_implementation_changed",files=changed)
            proofs.append(proof)
    return proofs,issues


def _changed_file(record, original):
    return {"path":record["path"],"file_receipt_id":record["id"],
            "before_sha256":original,"after_sha256":record["sha256"]}
