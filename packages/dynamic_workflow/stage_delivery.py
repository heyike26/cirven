"""Portable index of the files and approval records in a delivery."""
from collections import Counter, defaultdict
from hashlib import sha256
from io import BytesIO
import json
import re
from pathlib import PurePosixPath
import stat
from unicodedata import normalize
from zipfile import BadZipFile, ZIP_BZIP2, ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo
from zlib import error as DeflateError

from packages.domain.store import Conflict
from packages.domain.tasks import digest
from packages.dynamic_workflow.stage_browser_observation import METHOD as BROWSER_METHOD
from packages.dynamic_workflow.stage_assertions import FILE_CHECK_METHODS, passing_check
from packages.dynamic_workflow.stage_workspace import MAX_STAGE, read_evidence_file, suite_input_files
from packages.extensions.schema import safe_member

MAX_ARCHIVE_ENTRIES = 8192
MAX_ARCHIVE_DEPTH = 8
FILE_CHECK_EVIDENCE_VERSION = 1


class TestedSubjectIssue(ValueError):
    def __init__(self, code, path, message):
        super().__init__(message)
        self.detail = {"code":code,"path":path}


class DeliveryApprovalIssue(Conflict):
    def __init__(self, node_id, cause):
        super().__init__(str(cause))
        self.node_id = node_id
        self.detail = cause.detail


def _path_key(path):
    return normalize('NFC',path.casefold())


def _validate_delivery_paths(rows):
    files, folders = {}, {}
    for row in rows:
        path = row['path']
        if not safe_member(path):
            raise ValueError(f'交付包内存在无法安全解压的文件路径：{path}')
        key = PurePosixPath(_path_key(path))
        conflict = (files.get(key) or folders.get(key) or
                    next((files[parent] for parent in key.parents if parent in files), None))
        if conflict:
            raise ValueError(f'交付包内的文件或目录路径重叠：{conflict} 与 {path}')
        files[key] = path
        for parent in key.parents:
            folders.setdefault(parent, path)


class DeliveryArchiveReview:
    """Check artifact bytes against upstream file identities before approval."""

    def __init__(self, data_dir, upstream, checks=()):
        self.executables = set(tested_delivery_subjects(checks))
        self.versions = defaultdict(set)
        suites = []
        for record in upstream:
            if record.get("kind") == "file" and not record.get("runtime_output_check_id"):
                self._add_version(record["path"],record["sha256"])
            elif record.get("kind") == "check" and passing_check(record):
                if record.get("method") in FILE_CHECK_METHODS and record.get("path") and record.get("sha256"):
                    self._add_version(record["path"],record["sha256"])
                elif record.get("method") == "container_suite":
                    suites.append(record)
        for path, checksum in suite_input_files(data_dir,suites):
            self._add_version(path,checksum)
        self.remaining = MAX_STAGE
        self.entries = MAX_ARCHIVE_ENTRIES
        self.directories = defaultdict(list)

    def _add_version(self, path, checksum):
        self.versions[_path_key(path)].add(checksum)

    def check_version(self, path, checksum, location):
        versions = self.versions.get(_path_key(path))
        if versions and versions != {checksum}:
            raise ValueError(f"{location} 与已审或已测的文件版本不一致。请恢复原版本，或在开发阶段更新并复测。")

    def members(self, content, location):
        members, _ = self._members(content,location,(location,))
        return members

    def _members(self, content, location, root):
        if len(root) > MAX_ARCHIVE_DEPTH:
            raise ValueError(f"{location} 的 ZIP 嵌套层数超出核对范围。")
        files, folders, explicit, result = set(), set(), set(), []
        blocked_folders, executable_routes = {}, []
        try:
            with ZipFile(BytesIO(content)) as archive:
                entries = archive.infolist()
                self.entries -= len(entries)
                if self.entries < 0:
                    raise ValueError(f"{location} 的 ZIP 成员数量超出核对范围。")
                for info in entries:
                    directory = info.is_dir()
                    path = info.filename.removesuffix('/') if directory else info.filename
                    key = PurePosixPath(_path_key(path))
                    parents = set(key.parents)
                    if (info.filename != info.orig_filename or not safe_member(path) or key in explicit
                            or key in files or parents.intersection(files) or not directory and key in folders):
                        raise ValueError(f"{location} 内存在重复、重叠或无效的成员路径。")
                    explicit.add(key)
                    folders.update(parents)
                    unix_mode = info.external_attr >> 16 if info.create_system == 3 else 0
                    mode = stat.S_IFMT(unix_mode)
                    if mode not in (0,stat.S_IFDIR if directory else stat.S_IFREG):
                        raise ValueError(f"{location} 内存在链接或特殊文件。")
                    if directory:
                        folders.add(key)
                        self.directories[root].append(path)
                        if unix_mode and not unix_mode & stat.S_IXUSR:
                            blocked_folders[key] = location + "!/" + path
                        continue
                    if info.compress_type not in (ZIP_STORED,ZIP_DEFLATED,ZIP_BZIP2):
                        raise ValueError(f"{location} 使用了无法受限核对的 ZIP 压缩格式。")
                    files.add(key)
                    self.remaining -= info.file_size
                    if self.remaining < 0:
                        raise ValueError(f"{location} 的 ZIP 解压体积超出核对范围。")
                    raw = archive.read(info)
                    checksum = sha256(raw).hexdigest()
                    member_location = location + '!/' + path
                    self.check_version(path,checksum,member_location)
                    if (path,checksum) in self.executables:
                        required_mode = stat.S_IRUSR | stat.S_IXUSR
                        if unix_mode & required_mode != required_mode:
                            raise TestedSubjectIssue("program_permissions",member_location,
                                f"{member_location} 缺少已测程序的读取或执行权限，请用交付打包工具重新生成。")
                        executable_routes.append((key,member_location))
                    item = {"path":path,"sha256":checksum,"bytes":len(raw)}
                    if path.casefold().endswith(".zip"):
                        item["members"], contains_executable = self._members(raw,member_location,(*root,path))
                        if contains_executable:
                            if unix_mode and not unix_mode & stat.S_IRUSR:
                                raise ValueError(f"{member_location} 的嵌套 ZIP 缺少读取权限，"
                                                 "解包后无法打开其中的已测程序。")
                            executable_routes.append((key,member_location))
                    result.append(item)
                for key,member_location in executable_routes:
                    blocked = next((blocked_folders[parent] for parent in key.parents if parent in blocked_folders),None)
                    if blocked:
                        raise TestedSubjectIssue("directory_permissions",blocked,
                            f"{member_location} 的上级目录 {blocked} 缺少执行权限，解包后无法按原测试命令启动。")
        except (BadZipFile,RuntimeError,NotImplementedError,EOFError,DeflateError,OSError) as exc:
            raise ValueError(f"{location} 的 ZIP 内容无法核对。") from exc
        return result, bool(executable_routes)


def review_delivery_members(data_dir, artifact, records, upstream, *, checks=()):
    _validate_delivery_paths(artifact['items'])
    sources = approved_delivery_files({"verified_evidence":[*upstream,*records]})
    result = {}
    review = DeliveryArchiveReview(data_dir,upstream,checks)
    for row in artifact["items"]:
        path, checksum = row["path"], row["sha256"]
        review.check_version(path,checksum,path)
        try:
            _, content = read_evidence_file(data_dir,sources[(path,checksum)])
        except (KeyError,OSError,RuntimeError,ValueError) as exc:
            raise ValueError(f"{path} 的交付文件无法核对，请重新生成。") from exc
        if path.casefold().endswith(".zip"):
            result[row["id"]] = review.members(content,path)
    directories = [{"root":list(root),"paths":sorted(paths)} for root,paths in sorted(review.directories.items())]
    return result, directories


def _delivery_entries(files, parents=()):
    for file in files:
        location = (*parents,file["path"])
        yield file,location
        yield from _delivery_entries(file.get("members",[]),location)


def tested_delivery_subjects(records):
    return sorted({(record["subject"]["path"], record["subject"]["sha256"])
                   for record in records if record.get("kind") == "check"
                   and record.get("method") == "container_suite" and record.get("subject") and passing_check(record)})


def require_tested_delivery_subjects(artifact, archive_members, upstream) -> bool:
    """A successfully executed development artifact must be in the release."""
    subjects = tested_delivery_subjects(upstream)
    if not subjects:
        return False
    submitted = [{**row,"members":archive_members.get(row["id"],[])} for row in artifact["items"]]
    by_path = defaultdict(set)
    for file, _ in _delivery_entries(submitted):
        by_path[_path_key(file["path"])].add((file["path"], file["sha256"]))
    for path, checksum in subjects:
        if not isinstance(path,str) or not safe_member(path):
            raise ValueError("原测试程序的项目相对路径无法核对。")
        matches = by_path[_path_key(path)]
        if (path, checksum) not in matches:
            code = ("changed_program" if any(name==path for name,_ in matches) else
                    "conflicting_program" if matches else "missing_program")
            raise TestedSubjectIssue(code,path,f"交付缺少实际运行过的开发产物 {path}，请纳入已审测试通过的原文件。")
        if matches != {(path, checksum)}:
            raise TestedSubjectIssue("conflicting_program",path,
                f"实际运行过的开发产物 {path} 在交付中存在路径写法冲突或版本不一致。")
    return True


def require_tested_browser_documents(artifact, archive_members, checks):
    subjects = {(check["path"],check["sha256"]) for check in checks
                if check.get("method")==BROWSER_METHOD and passing_check(check)}
    if not subjects:
        return
    rows = [{**row,"members":archive_members.get(row["id"],[])} for row in artifact["items"]]
    delivered = defaultdict(set)
    for file, _ in _delivery_entries(rows):
        delivered[_path_key(file["path"])].add((file["path"],file["sha256"]))
    for path, checksum in sorted(subjects):
        if delivered[_path_key(path)] != {(path,checksum)}:
            raise ValueError(f"交付须包含浏览器观察通过的原 HTML 文件 {path}，路径及内容不得替换。")


def delivery_requirements(snapshots):
    return [row for _,approval,kind,_,_ in snapshots if kind=="requirements"
            for row in approval["artifact"]["items"]]


def delivery_test_checks(snapshots, latest_checks):
    return [check for _,approval,kind,_,_ in snapshots if kind=="testing"
            for check in latest_checks(approval["verified_evidence"])]


def receipt_source(source, number):
    return {**{key:source[key] for key in ("node_id","stage_session_id","approval_sha256")},
            "number":number}


class DeliveryTestCoverageIssue(Conflict):
    def __init__(self, problems, scope):
        message = problems[0][0]
        if len(problems)>1:
            message += f" 另有 {len(problems)-1} 项测试覆盖缺项。"
        super().__init__(message)
        self.scope = scope
        self.gaps = [detail for _,detail in problems]


def collect_delivery_test_coverage(run, snapshots):
    """Index results and their exact requirement approvals after receipt verification."""
    from packages.dynamic_workflow.stage_contracts import CASE_BINDING_CONTRACT_VERSIONS, case_acceptance_refs

    approvals = {source["approval_sha256"]:(approval,kind) for source,approval,kind,_,_ in snapshots}
    results = {}
    for source, approval, kind, parents, _ in snapshots:
        if kind!="testing":
            continue
        rows = {row["case_id"]:row for row in approval["artifact"]["items"]}
        for parent in parents:
            sha = parent["approval_sha256"]
            if approvals[sha][1]=="cases":
                results[sha] = {case["id"]:receipt_source(source,rows[case["id"]]["id"])
                                for case in approvals[sha][0]["artifact"]["items"] if case["id"] in rows}
    exact = run.get("contract_version") in CASE_BINDING_CONTRACT_VERSIONS
    covered = {}
    for source,approval,kind,parents,_ in snapshots:
        case_results = results.get(source["approval_sha256"])
        if kind!="cases" or not case_results:
            continue
        requirements = {}
        for parent in parents:
            sha = parent["approval_sha256"]
            parent_approval, parent_kind = approvals[sha]
            if parent_kind=="requirements":
                requirements.update({row["id"]:(sha,len(row["acceptance"]))
                                     for row in parent_approval["artifact"]["items"]})
        limits = {ident:count for ident,(_,count) in requirements.items()}
        for case in approval["artifact"]["items"]:
            result = case_results.get(case["id"])
            if result is None:
                continue
            actions = {action["id"] for action in case.get("actions",[])}
            bound = set(case["requirement_ids"]) & requirements.keys()
            for ref in case_acceptance_refs(case,limits,exact_bindings=exact):
                ident, criterion = ref["requirement_id"],ref["criterion"]
                if ident in bound and 1<=criterion<=limits[ident] and ref["action_id"] in actions:
                    covered[(requirements[ident][0],ident,criterion)] = result
            if not exact and actions:
                for ident in bound:
                    if limits[ident]==1:
                        covered[(requirements[ident][0],ident,1)] = result
    return results, covered


def require_delivery_test_coverage(run, snapshots, nodes):
    scope = {source["node_id"] for source,_,_,_,_ in snapshots}
    results, covered = collect_delivery_test_coverage(run,snapshots)
    problems = []
    for source,approval,kind,_,_ in snapshots:
        if kind!="cases":
            continue
        for case in approval["artifact"]["items"]:
            if case["id"] not in results.get(source["approval_sha256"],{}):
                name = nodes[source["node_id"]]["name"]
                problems.append((
                    f"交付范围内的「{name}」({source['node_id']}) / {case['id']} 未纳入已审且通过的测试。",
                    {"kind":"untested_case","source":receipt_source(source,case["id"])},
                ))
    for source,approval,kind,_,_ in snapshots:
        if kind!="requirements":
            continue
        for row in approval["artifact"]["items"]:
            for index, expected in enumerate(row["acceptance"],1):
                if (source["approval_sha256"],row["id"],index) not in covered:
                    name = nodes[source["node_id"]]["name"]
                    problems.append((
                        f"交付范围内的「{name}」({source['node_id']}) / {row['id']} 第 {index} 条通过标准缺少已审测试结果。",
                        {"kind":"uncovered_criterion","source":receipt_source(source,row["id"]),
                         "criterion":index,"expected":expected},
                    ))
    if not problems and not any(kind=="testing" for _,_,kind,_,_ in snapshots):
        problems.append(("交付需要已审且全部通过的测试记录",{"kind":"missing_tests"}))
    if problems:
        raise DeliveryTestCoverageIssue(problems,scope)


def delivery_attachment_digest(run_id, plan):
    return digest(["delivery-test-attachment.v1",run_id,plan])


def delivery_attachment_offer(run, stage, scope, gaps):
    """Offer only reviewed test chains that add evidence within the existing scope."""
    if (stage["status"]!="ready" or stage.get("operation_id") or stage.get("artifact") or
            any(event["event"]=="started" for event in stage["log"])):
        return None
    nodes = {node["id"]:node for node in run["definition"]["nodes"]}
    destination = nodes[stage["node_id"]]
    by_test = defaultdict(list)
    for gap in gaps:
        if result := gap.get("related_test"):
            by_test[result["node_id"]].append(gap)
    tests = []
    for ident in nodes:
        if ident not in by_test:
            continue
        reachable, pending = set(), [ident]
        while pending:
            parent = pending.pop()
            if parent in reachable or parent in scope:
                continue
            reachable.add(parent)
            pending.extend(nodes[parent]["inputs"])
        if any(nodes[parent]["kind"] not in ("cases","testing") for parent in reachable):
            continue
        related = by_test[ident]
        result = related[0]["related_test"]
        tests.append({
            **{key:result[key] for key in ("node_id","stage_session_id","approval_sha256")},
            "gaps":[{"kind":gap["kind"],"source":gap["source"],"criterion":gap.get("criterion"),
                     "result_id":gap["related_test"]["number"]} for gap in related],
        })
    if not tests:
        return None
    plan = {"node_id":stage["node_id"],"stage_session_id":stage["stage_session_id"],
            "run_revision":run["revision"],"before_inputs":list(destination["inputs"]),"tests":tests,
            "total_gaps":len(gaps)}
    return {**plan,"basis_sha256":delivery_attachment_digest(run["id"],plan)}


def verify_delivery_execution(data_dir, run, stage, artifact, members, requirements, checks, records,
                              *, snapshots, latest_checks, directories=()):
    from packages.dynamic_workflow.stage_release_replay import release_replay_tasks, verify_release_replays

    tested = require_tested_delivery_subjects(artifact,members,checks)
    require_tested_browser_documents(artifact,members,checks)
    required = resolve_required_deliverables(requirements,artifact,members)
    origins = runtime_output_origins(requirements,snapshots,latest_checks,run.get("contract_version"))
    runtime = resolve_runtime_deliverables(requirements,required,checks,origins=origins)
    tasks = release_replay_tasks(data_dir,artifact,members,checks,directories=directories)
    replays = verify_release_replays(data_dir,run,stage,tasks,records)
    return required, runtime, replays, tested


def require_approved_deliverables(data_dir, run, stage, approval, upstream, latest_checks, *, require_paths):
    try:
        checks = delivery_test_checks(upstream,latest_checks)
        requirements = delivery_requirements(upstream) if require_paths else ()
        directories = []
        if tested_delivery_subjects(checks):
            archives = [item for item in approval["artifact"]["items"] if item["path"].casefold().endswith(".zip")]
            if archives:
                # Review the stored bytes even if an older approval only recorded member paths and hashes.
                _,directories = review_delivery_members(data_dir,{"items":archives},
                                                         approval["verified_evidence"],(),checks=checks)
        if "archive_directories" in approval and directories!=approval["archive_directories"]:
            raise ValueError("原交付包的目录清单无法核对，请重新审核。")
        required, runtime, replays, tested = verify_delivery_execution(
            data_dir,run,stage,approval["artifact"],approval.get("archive_members",{}),requirements,
            checks,approval["verified_evidence"],snapshots=upstream,latest_checks=latest_checks,directories=directories)
    except TestedSubjectIssue as exc:
        raise DeliveryApprovalIssue(stage["node_id"],exc) from exc
    except ValueError as exc:
        raise Conflict(str(exc)) from exc
    if required != approval.get("required_deliverables",[]):
        raise Conflict("原交付凭证未核对完整的必交文件范围，请重新审核交付。")
    if (tested != approval.get("tested_subjects_verified",False) or
            runtime != approval.get("runtime_output_bindings",[]) or
            Counter(map(digest,replays)) != Counter(map(digest,approval.get("release_replays",[])))):
        raise Conflict("原交付未核对完整的测试产物或复测依据，请重新审核交付。")


def resolve_required_deliverables(requirements, artifact, archive_members):
    required = defaultdict(set)
    for row in requirements:
        for path in row.get("delivery_paths",[]):
            required[path].add(row["id"])
    if not required:
        return []
    tracked = {ident for ids in required.values() for ident in ids}
    duplicates = sorted(ident for ident,count in Counter(row["id"] for row in requirements).items()
                        if ident in tracked and count>1)
    if duplicates:
        raise ValueError("交付要求无法唯一定位重复的需求编号："+"、".join(duplicates[:8]))
    portable_paths = {_path_key(path):path for path in required}
    if len(portable_paths)!=len(required):
        raise ValueError("交付要求引用了大小写或字符写法不同的同一路径")
    submitted = [{**row,"members":archive_members.get(row["id"],[])} for row in artifact["items"]]
    matches = defaultdict(list)
    aliases = defaultdict(set)
    for file,location in _delivery_entries(submitted):
        path = file["path"]
        required_path = portable_paths.get(_path_key(path))
        if path == required_path:
            matches[path].append((file["sha256"],location))
        elif required_path is not None:
            aliases[required_path].add(path)
    result, issues = [], []
    for path, requirement_ids in sorted(required.items()):
        candidates = matches[path]
        ids = sorted(requirement_ids)
        description = "、".join(ids[:6])+(f" 等 {len(ids)} 条需求" if len(ids)>6 else "")
        if not candidates:
            issues.append(f"{description} 缺少必交文件 {path}")
            continue
        if path in aliases:
            alias = min(aliases[path])
            issues.append(f"{description} 的必交文件 {path} 与交付中的路径 {alias} 在可移植格式下冲突")
            continue
        versions = {key for key,_ in candidates}
        if len(versions)!=1:
            issues.append(f"{description} 的必交文件 {path} 存在多个不同版本")
            continue
        result.append({"path":path,"sha256":candidates[0][0],"requirement_ids":ids,
                       "locations":[list(location) for _,location in sorted(candidates)]})
    if issues:
        remaining = f"；另有 {len(issues)-8} 项交付要求未满足" if len(issues)>8 else ""
        raise ValueError("；".join(issues[:8])+remaining)
    return result


def runtime_output_origins(requirements, snapshots, latest_checks, version):
    """Collect qualifying output digests for each explicit delivered-file criterion."""
    from packages.dynamic_workflow.stage_contracts import CASE_BINDING_CONTRACT_VERSIONS, case_acceptance_refs
    from packages.dynamic_workflow.stage_release_replay import approved_suite_actions
    from packages.dynamic_workflow.stage_runtime_json import rule_identity

    paths = {_path_key(path):path for row in requirements for path in row.get("delivery_paths",[])}
    required_rules = defaultdict(dict)
    for row in requirements:
        for output in row.get("runtime_outputs",[]):
            if path := paths.get(_path_key(output["path"])):
                claim = (row["id"],output["criterion"])
                required_rules[path][claim] = (output["path"],{rule_identity(rule) for rule in output.get("json_checks",[])})
    if not required_rules:
        return {}
    obligations = {path:{claim:defaultdict(set) for claim in claims} for path,claims in required_rules.items()}
    limits = {row["id"]:len(row["acceptance"]) for row in requirements}
    for check, case, action in approved_suite_actions(snapshots,latest_checks):
        if check.get("output_files_match") is not True:
            continue
        normal_rules = {row["path"]:{rule_identity(rule) for rule in row.get("normal_json",[])}
                        for row in action.get("output_files",[])}
        refs = case_acceptance_refs(case,limits,exact_bindings=version in CASE_BINDING_CONTRACT_VERSIONS)
        claims = {(ref["requirement_id"],ref["criterion"]) for ref in refs if ref["action_id"]==action["id"]}
        for output in check.get("output_files",[]):
            path = output["path"]
            if output.get("state")!="present" or path not in normal_rules:
                continue
            requirements_for_path = required_rules.get(path,{})
            for claim in claims & requirements_for_path.keys():
                expected_path, rules = requirements_for_path[claim]
                if expected_path==path and rules<=normal_rules[path]:
                    obligations[path][claim][output["sha256"]].add(check["id"])
    return obligations


def scope_runtime_delivery_evidence(records, origins):
    """Expose only qualifying versions of explicitly required runtime files."""
    selected = []
    for record in records:
        origin = record.get("runtime_output_check_id")
        claims = origins.get(record.get("path"))
        if not origin or not claims:
            selected.append(record)
            continue
        matches = [receipts.get(record["sha256"]) for receipts in claims.values()]
        if all(matches) and any(origin in ids for ids in matches):
            selected.append(record)
    return selected


def resolve_runtime_deliverables(requirements, required, records, *, origins):
    """Bind delivered bytes to every applicable approved runtime criterion."""
    if not required:
        return []
    declared = {_path_key(output["path"]) for requirement in requirements
                for output in requirement.get("runtime_outputs",[])}
    observations = defaultdict(set)
    for check in records:
        if check.get("kind")!="check" or check.get("method")!="container_suite" or not passing_check(check):
            continue
        for output in check.get("output_files",[]):
            declared.add(_path_key(output["path"]))
            if output.get("state")=="present" and check.get("output_files_match") is True:
                observations[(output["path"],output["sha256"])].add(check["id"])
    bindings = []
    for item in required:
        path, checksum = item["path"],item["sha256"]
        if _path_key(path) not in declared:
            continue
        for (ident,criterion), receipts in sorted(origins.get(path,{}).items()):
            if checksum not in receipts:
                raise ValueError(f"必交文件 {path} 缺少来自 {ident} 第 {criterion} 条通过标准的通过回执。"
                                 "请交付该验收动作实际生成的原文件。")
        matched = observations.get((path,checksum))
        if not matched:
            raise ValueError(f"必交文件 {path} 与已审测试正式运行生成的原文件不一致。请交付当时通过核验的原字节。")
        bindings.append({"path":path,"sha256":checksum,"locations":item["locations"],
                         "test_receipt_ids":sorted(matched)})
    return bindings


def approved_delivery_files(approval):
    return {(item["path"], item["sha256"]): item
            for item in approval["verified_evidence"] if item["kind"] == "file"}


def receipt_bytes(receipt):
    return (json.dumps(receipt,ensure_ascii=False,sort_keys=True,indent=2)+'\n').encode('utf-8')


def _write_archive_member(archive, name, content, archive_system, *, executable=False):
    info = ZipInfo(name)
    # Fix the ZIP host byte so identical approvals export the same bytes on any OS.
    info.create_system = archive_system
    if executable:
        info.create_system = 3
        info.external_attr = 0o100755 << 16
    archive.writestr(info, content)


def _files(data_dir, approval, archive, archive_system, executables):
    sources = approved_delivery_files(approval)
    rows = approval['artifact']['items']
    if archive is not None:
        try:
            _validate_delivery_paths(rows)
        except ValueError as exc:
            raise Conflict(str(exc)) from None
    for row in rows:
        identity = row["path"], row["sha256"]
        try:
            record = sources[identity]
            _, content = read_evidence_file(data_dir, record)
        except (KeyError, OSError, ValueError, RuntimeError) as exc:
            raise Conflict(f'{row["id"]} 的获批文件无法校验，请核对原交付记录。') from exc
        if archive is not None:
            _write_archive_member(archive, 'files/'+row['path'], content, archive_system,
                                  executable=identity in executables)
        metadata = {"item_id": row["id"], "path": row["path"], "sha256": row["sha256"],
                    "bytes": len(content)}
        if row["id"] in approval.get("archive_members",{}):
            metadata["members"] = approval["archive_members"][row["id"]]
        yield metadata


def portable_file_check(record):
    if (record.get("kind") != "check" or record.get("method") not in FILE_CHECK_METHODS
            or not passing_check(record)):
        return None
    path, checksum = record.get("path"), record.get("sha256")
    if not isinstance(path, str) or not safe_member(path) or not isinstance(checksum, str) or not re.fullmatch("[a-f0-9]{64}", checksum):
        return None
    return {"path": path, "sha256": checksum, "method": record["method"]}


def _check_entry(record, *, file_checks):
    check = dict(receipt_id=record["id"], action_id=record.get("action_id"),
                 source=("manual_observation" if record["kind"] == "manual_check" else
                         "hmi_simulator" if record.get("simulator_observation") or record.get("simulator_reference_frames") else
                         "connector_response" if record.get("method") in ("mcp_response","mcp_transition","mcp_measurement") else
                         "automated_check"),
                 **{key:record[key] for key in ("subject","hardware_readback","transition_evidence",
                    "reconciles_dispatch_id","reconciles_operation_id","simulator_observation",
                    "simulator_reference_frames") if record.get(key)})
    if record.get("method") == BROWSER_METHOD and record.get("browser_observation"):
        proof = record["browser_observation"]
        observed = proof["result"]
        details = {key:observed[key] for key in
                   ("text", "visible", "viewport", "frames", "changed_pixels", "distinct_pixels",
                    "complete_runs", "network") if key in observed}
        check["browser_observation"] = {"path":record["path"], "sha256":record["sha256"], "page":observed["page"],
                                        "browser_sha256":proof["browser_sha256"], **details}
        if details:
            check["browser_observation"]["source"] = proof["source"]
    control = record.get("control")
    if record.get("method")=="container_suite" and isinstance(control,dict) and control.get("argv_sha256"):
        fields = ("argv_sha256","input_sha256","expected_output_sha256","observed_output_sha256","exit_code")
        check.update({key:record[key] for key in fields})
        check["control"] = {key:control[key] for key in (*fields,"expected_exit_code")}
        for target, observation in ((check,record),(check["control"],control)):
            if "output_files" in observation:
                target["output_files"] = observation["output_files"]
            if stderr := observation.get("stderr"):
                target["stderr"] = {key:stderr[key] for key in ("expected_sha256","observed_sha256","matches","truncated")}
    if file_checks and (evidence := portable_file_check(record)):
        check["file_check"] = evidence
    return check


def _testing(approval, latest_checks, *, file_checks=False):
    by_case = {}
    for record in latest_checks(approval["verified_evidence"]):
        by_case.setdefault(record["case_id"], []).append(record)
    for row in approval["artifact"]["items"]:
        records = by_case.get(row["case_id"], [])
        references = set(row["evidence_refs"])
        if (not records or row["status"] != "passed" or
                any(r["id"] not in references or not passing_check(r) for r in records)):
            raise Conflict("已审核的测试依据无法核对，无法生成交付凭证。")
        yield {"case_id": row["case_id"], "result_id": row["id"], "status": "passed",
               "checks": [_check_entry(record,file_checks=file_checks) for record in records]}


def _subject_delivery_paths(files, checks, *, exact_paths=False):
    def identity(file):
        return (file["path"] if exact_paths else None, file["sha256"])

    subjects = {identity(check["subject"]) for check in checks if "subject" in check}
    matches = {}
    if subjects:
        for file,location in _delivery_entries(files):
            key = identity(file)
            if key in subjects:
                matches.setdefault(key,["!/".join(location)])
        for check in checks:
            if "subject" in check:
                check["delivery_members"] = matches.get(identity(check["subject"]),[])


def _file_check_locations(files, checks):
    evidence = [entry["file_check"] for entry in checks if "file_check" in entry]
    if not evidence:
        return
    locations = {(row["path"], row["sha256"]): [] for row in evidence}
    for file, location in _delivery_entries(files):
        if (key := (file["path"], file["sha256"])) in locations:
            locations[key].append(list(location))
    for row in evidence:
        row["locations"] = sorted(locations[(row["path"], row["sha256"])])


def delivery_test_results(snapshots, latest_checks, *, file_checks=False):
    results = []
    for source, approval, kind, _, _ in snapshots:
        if kind == "testing":
            results.extend(dict(result, approval_sha256=source['approval_sha256'])
                           for result in _testing(approval, latest_checks,file_checks=file_checks))
    if not results:
        raise Conflict("此交付版本缺少可核对的测试依据，无法生成交付凭证。")
    return results


def delivery_receipt(data_dir, run, stage, snapshots, latest_checks, *, archive=None, archive_system=3):
    definition = run["definition"]
    delivery = snapshots[-1][1]
    format_version = delivery.get("file_check_evidence_version")
    if ("file_check_evidence_version" in delivery and
            (type(format_version) is not int or format_version != FILE_CHECK_EVIDENCE_VERSION)):
        raise Conflict("此交付版本的文件检查凭证格式无法核对。")
    test_results = delivery_test_results(snapshots, latest_checks,file_checks=format_version is not None)
    versions = [{"node_id": source["node_id"], "kind": kind,
                 "approval_sha256": source["approval_sha256"], "stage_session_id": source["stage_session_id"],
                 "artifact_sha256": digest(approval["artifact"]), "approved_at": approval["at"],
                 "input_approvals": [item["approval_sha256"] for item in inputs],
                 "input_binding": binding} for source, approval, kind, inputs, binding in snapshots]
    # Snapshots are ordered from upstream to downstream, ending at the requested delivery.
    executables = set()
    if archive is not None:
        executables.update(tested_delivery_subjects(delivery_test_checks(snapshots,latest_checks)))
    files = list(_files(data_dir, delivery, archive, archive_system, executables))
    checks = [check for result in test_results for check in result["checks"]]
    _subject_delivery_paths(files,checks,exact_paths=delivery.get("tested_subjects_verified") is True)
    _file_check_locations(files, checks)
    receipt = {"schema": "cirven.workflow.delivery-receipt.v1", "run_id": run["id"],
            "definition": {"id": definition["id"], "revision": definition["revision"]},
            "delivery_approval_sha256": stage["approval_sha256"], "files": files,
            "approvals": versions, "test_results": test_results}
    delivery_nodes = {source["node_id"] for source,_,kind,_,_ in snapshots if kind=="delivery"}
    attachments = [record for record in run.get("delivery_test_attachments",[])
                   if record["plan"]["node_id"] in delivery_nodes]
    if attachments:
        receipt["delivery_test_attachments"] = attachments
    repairs = [{**item,"development_approval_sha256":reference["approval_sha256"]}
               for reference,approval,kind,_,_ in snapshots if kind=="development"
               for item in approval.get("repair_evidence",[])]
    if repairs:
        receipt["repair_evidence"] = repairs
    if required := snapshots[-1][1].get("required_deliverables"):
        receipt["required_deliverables"] = required
    if "runtime_output_bindings" in delivery:
        requirements = delivery_requirements(snapshots)
        records = delivery_test_checks(snapshots,latest_checks)
        try:
            origins = runtime_output_origins(requirements,snapshots,latest_checks,run.get("contract_version"))
            bindings = resolve_runtime_deliverables(requirements,delivery["required_deliverables"],records,origins=origins)
        except (KeyError,ValueError) as exc:
            raise Conflict("原交付所用的运行生成文件凭证无法核对。") from exc
        if bindings!=delivery["runtime_output_bindings"]:
            raise Conflict("原交付所用的运行生成文件凭证已变化。")
        receipt["runtime_output_bindings"] = bindings
    if "release_replays" in delivery:
        from packages.dynamic_workflow.stage_release_replay import release_replay_tasks, verify_release_replays

        originals = delivery_test_checks(snapshots,latest_checks)
        try:
            tasks = release_replay_tasks(data_dir,delivery["artifact"],delivery.get("archive_members",{}),originals,
                                         directories=delivery.get("archive_directories",()))
            proofs = verify_release_replays(data_dir,run,stage,tasks,delivery["verified_evidence"])
        except (KeyError,ValueError) as exc:
            raise Conflict("交付包的原复测回执无法核对。") from exc
        if Counter(map(digest,proofs))!=Counter(map(digest,delivery["release_replays"])):
            raise Conflict("交付包的原复测回执已变化。")
        receipt["release_replays"] = proofs
    if sources := snapshots[-1][1].get("planning_sources"):
        receipt["planning_sources"] = sources
    if archive is not None:
        _write_archive_member(archive, 'receipt.json', receipt_bytes(receipt), archive_system)
    return receipt
