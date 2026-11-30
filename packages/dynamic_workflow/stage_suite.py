"""Execute an approved test in a locally configured Linux OCI image.

The administrator chooses an installed Docker/Podman executable and immutable
image ID. Only the argv following our container entrypoint is model supplied.
No package installation, network, host shell, user project mount or daemon
socket is available to the command inside the container.
"""
from __future__ import annotations

import csv
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
from typing import NamedTuple
import uuid

from packages.dynamic_workflow.kernel_settings import home
from packages.dynamic_workflow.stage_assertions import (
    MAX_EXPECTED_SUITE_OUTPUT, action_digest, build_descriptor_ok, build_input_manifest, build_output_paths,
    resolve_case_action, suite_argv_valid, suite_control_argv, suite_input_pair_valid, suite_subject_path_valid,
    suite_file_expectations_valid, suite_file_observations_match, suite_text_valid,
)
from packages.dynamic_workflow.stage_contracts import (
    BOUND_SUITE_CONTRACT_VERSIONS, BUILD_INPUT_CONTRACT_VERSIONS, OUTPUT_CONTRACT_VERSIONS,
    JSON_OUTPUT_CONTRACT_VERSIONS, PAIRED_SUITE_CONTRACT_VERSIONS, RUNTIME_OUTPUT_CONTRACT_VERSIONS, STREAM_CONTRACT_VERSIONS,
    build_plan_issues,
    container_target_issue,
)
from packages.dynamic_workflow.stage_runtime_json import evaluate, valid_digest, valid_results
from packages.dynamic_workflow.stage_workspace import _path, _record, _scope, _visible, ledger, MAX_STAGE

MAX_CAPTURE = 64 * 1024
MAX_OUTPUT = 2 * 1024 * 1024
MAX_RETAINED_RUNTIME_OUTPUT = 1024 * 1024
_OWNER_LABEL = "io.cirven.workflow.suite"
# Independent of the host client: if its broker exits abruptly the container
# still has a deadline. $@ is an argv vector, never interpolated shell source.
_BOOT = ('set -eu; mkdir /work/project; cp -R /input/. /work/project/; cd /work/project; chmod -R u+w .; '
         'duration="$1"; shift; exec timeout -k 3 "$duration" "$@"')


_SUBJECT_BOOT = (
    'set -eu; duration="$1"; root="$2"; work="$3"; subject="$root/$4"; expected="$5"; marker="$6"; shift 6; '
    'sum=$(sha256sum < "$subject"); '
    'test "${sum%% *}" = "$expected" || { printf "%s\\n" "Approved program digest mismatch" >&2; exit 125; }; '
    'mkdir "$work"; cp -R "$root"/. "$work"/; cd "$work"; chmod -R u+w .; '
    'printf "%s\\n" "$marker"; exec timeout -k 3 "$duration" "$subject" "$@"')


def _admin():
    setting = os.environ.get("CIRVEN_WORKFLOW_CONTAINER_EXE", "")
    image = os.environ.get("CIRVEN_WORKFLOW_CONTAINER_IMAGE", "")
    exe = Path(setting)
    if (not setting or not exe.is_absolute() or not exe.is_file() or not os.access(exe, os.X_OK)
            or exe.name.lower() not in {"docker", "docker.exe", "podman", "podman.exe"}
            or not re.fullmatch("sha256:[0-9a-f]{64}", image)):
        raise ValueError("管理员需指定已安装的 Docker/Podman 路径和本机镜像完整 SHA-256 ID")
    return str(exe), image


def _populate_inputs(folder, entries, source, subject, *, directories=()):
    total, manifest = 0, []
    for name, sha in entries:
        target = folder / _path(name)
        content = source(name, sha)
        if content is None or hashlib.sha256(content).hexdigest() != sha:
            raise ValueError("获准测试源的版本校验失败")
        total += len(content)
        if total > MAX_STAGE:
            raise ValueError("测试输入文件总量超过节点限制")
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(content)
        target.chmod(0o555 if subject and name==subject["path"] else 0o444)
        manifest.append([name, sha])
    for path in directories:
        (folder / _path(path)).mkdir(parents=True, exist_ok=True)
    for directory, _, _ in os.walk(folder):
        os.chmod(directory, 0o755)
    return manifest


def _copy_inputs(ctx, folder, output_versions=None, *, subject=None, select=None):
    with ledger(ctx["_data_dir"]) as db:
        db.execute("BEGIN")
        visible = _visible(db, ctx)
        if subject and visible.get(subject["path"].casefold())!=(subject["path"], subject["sha256"]):
            raise ValueError("被测程序与已审核开发产物版本不符，请恢复原版本")
        if len(visible) > 1024:
            raise ValueError("测试输入文件数量超过节点限制")
        for path in output_versions or {}:
            if found := visible.get(path.casefold()):
                if found[0]!=path:
                    raise ValueError("输出路径大小写与原文件不同")
                output_versions[path] = found[1]
        excluded = {path.casefold() for path in output_versions or {}}
        entries = select(visible) if select else sorted(pair for key,pair in visible.items() if key not in excluded)
        def source(name, sha):
            row = db.execute("SELECT content FROM blobs WHERE sha=?", (sha,)).fetchone()
            return None if row is None else row[0]
        return _populate_inputs(folder, entries, source, subject)


def _host_env(private, exe):
    # This env belongs to the trusted local CLI. The container receives only
    # the explicit --env flags, not the CLI environment or its socket.
    allowed = ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH", "PATHEXT", "XDG_RUNTIME_DIR", "LANG")
    tmp = str(private)
    env = {**{k:os.environ[k] for k in allowed if k in os.environ}, "HOME":tmp, "USERPROFILE":tmp,
            "DOCKER_CONFIG":tmp, "REGISTRY_AUTH_FILE":str(private / "empty-auth.json"),
            "TMP":tmp, "TEMP":tmp, "TMPDIR":tmp}
    if os.name == "posix" and Path(exe).name == "podman" and os.getuid() != 0:
        # A fresh HOME would otherwise select an empty rootless image store.
        # These engine paths are never mounted into the test container.
        import pwd
        account = Path(pwd.getpwuid(os.getuid()).pw_dir)
        env["XDG_DATA_HOME"] = str(account / ".local/share")
        env.setdefault("XDG_RUNTIME_DIR", "/run/user/"+str(os.getuid()))
        storage_config = account / ".config/containers/storage.conf"
        if storage_config.is_file():
            env["CONTAINERS_STORAGE_CONF"] = str(storage_config)
    return env


class _Captured(NamedTuple):
    exit_code: int
    stdout: bytes
    limit: str | None
    stdout_truncated: bool
    stderr: bytes
    stderr_truncated: bool


def _capture_cli(argv, env, deadline, *, capture=MAX_CAPTURE, wire_limit=MAX_OUTPUT, binary=False,
                 stdin=subprocess.DEVNULL, split_stderr=False, cancelled=None):
    if cancelled and cancelled():
        return _Captured(125,b"","cancelled",False,b"",False)
    stderr = subprocess.PIPE if split_stderr else (subprocess.DEVNULL if binary else subprocess.STDOUT)
    process = subprocess.Popen(argv, cwd=env["TMPDIR"], env=env, stdin=stdin,
                               stdout=subprocess.PIPE, stderr=stderr, shell=False)
    kept = [bytearray(), bytearray()]
    seen = [0, 0]
    stop, failed, lock = threading.Event(), threading.Event(), threading.Lock()

    def drain(pipe, channel):
        try:
            with pipe as stream:
                while chunk := stream.read1(16384):
                    with lock:
                        seen[channel] += len(chunk)
                        kept[channel].extend(chunk[:max(0, capture - len(kept[channel]))])
                        if sum(seen) > wire_limit:
                            stop.set()
        except (OSError, ValueError):
            failed.set()
            stop.set()

    readers = [threading.Thread(target=drain, args=(pipe, channel), daemon=True)
               for channel, pipe in enumerate((process.stdout, process.stderr)) if pipe is not None]
    for reader in readers:
        reader.start()
    reason = None
    check_after = time.monotonic()+0.25
    try:
        while process.poll() is None:
            if stop.wait(0.05):
                reason = "capture_incomplete" if failed.is_set() else "output_limit"
                break
            now = time.monotonic()
            if now > deadline:
                reason = "timeout"
                break
            if cancelled and now>=check_after:
                if cancelled():
                    reason = "cancelled"
                    break
                check_after = now+0.25
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)
        for reader in readers:
            reader.join(timeout=2)
    incomplete = failed.is_set() or any(reader.is_alive() for reader in readers)
    with lock:
        if not reason:
            reason = "capture_incomplete" if incomplete else ("output_limit" if stop.is_set() else None)
        return _Captured(process.returncode, bytes(kept[0]), reason, incomplete or seen[0] > len(kept[0]),
                         bytes(kept[1]), incomplete or seen[1] > len(kept[1]))


def _cli(argv, env, deadline, *, capture=MAX_CAPTURE, wire_limit=MAX_OUTPUT, binary=False, stdin=subprocess.DEVNULL):
    return _capture_cli(argv, env, deadline, capture=capture, wire_limit=wire_limit, binary=binary, stdin=stdin)[:4]


def _image(exe, image, env):
    status, data, limit, truncated = _cli([exe, "image", "inspect", image], env, time.monotonic()+15,
                                          capture=512*1024)
    if status or limit or truncated:
        raise ValueError("未找到可核查的本机固定镜像，请检查本地容器引擎和镜像 ID")
    try:
        info, = json.loads(data)
        identity = info.get("Id", info.get("ID", ""))
        if not identity.startswith("sha256:"):
            identity = "sha256:" + identity
        if (identity != image or (info.get("Os") or info.get("OS")) != "linux"
                or (info.get("Config") or {}).get("Volumes")):
            raise ValueError("镜像必须是所选固定版本的 Linux 镜像，且不能声明额外可写卷")
    except (TypeError, KeyError, json.JSONDecodeError, AttributeError) as exc:
        raise ValueError("无法核对容器镜像信息") from exc


def _owned_cleanup(exe, name, env):
    # Never delete a foreign container, including one that claimed the name.
    probe = [exe, "container", "ls", "--all", "--quiet", "--no-trunc", "--filter",
             "label="+_OWNER_LABEL+"="+name, "--filter", "name="+name]
    code, output, reason, truncated = _cli(probe, env, time.monotonic()+10)
    if code or reason or truncated:
        return False
    ids = output.decode("ascii", "replace").splitlines()
    if not ids:
        return True
    if len(ids) != 1 or not re.fullmatch("[0-9a-f]{64}", ids[0]):
        return False
    code, _, reason, _ = _cli([exe, "container", "rm", "--force", "--volumes", ids[0]], env,
                              time.monotonic()+12)
    if code or reason:
        # --rm may have finished between list and rm.
        code, output, reason, cut = _cli(probe, env, time.monotonic()+8)
        return not code and not output.strip() and not reason and not cut
    return True


def _mount(source, target="/input"):
    # Docker and Podman parse --mount as a CSV record; quote the whole option
    # when the path includes a comma.
    value = StringIO()
    csv.writer(value, lineterminator="\n").writerow(["type=bind", "source="+str(source), "target="+target, "readonly"])
    return value.getvalue().rstrip("\n")


def _reserve(ctx, count=1, *, dispatch=None):
    with ledger(ctx["_data_dir"]) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS suite_counts(scope TEXT,op TEXT,count INTEGER NOT NULL,PRIMARY KEY(scope,op))")
        key = (_scope(ctx), ctx["operation_id"])
        row = db.execute("SELECT count FROM suite_counts WHERE scope=? AND op=?", key).fetchone()
        if (row[0] if row else 0) + count > 32:
            raise ValueError("本次执行的容器测试已达次数上限")
        db.execute("INSERT INTO suite_counts VALUES(?,?,?) ON CONFLICT(scope,op) DO UPDATE SET count=count+excluded.count",
                   (*key,count))
        if dispatch is not None:
            return _record(db, ctx, "check", **dispatch)


def _container(exe, name, inputs):
    command = [exe, "run", "--rm", "--name", name, "--label", _OWNER_LABEL+"="+name,
                   "--pull=never", "--network=none", "--read-only", "--user=65534:65534",
                   "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=128",
                   "--cpus=2", "--memory=512m", "--memory-swap=512m", "--ipc=private",
                   "--no-healthcheck", "--log-driver=none",
                   "--mount", _mount(inputs),
                   "--tmpfs", "/work:rw,nosuid,nodev,exec,size=192m,mode=1777",
                   "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=32m,mode=1777",
                   "--env", "HOME=/tmp", "--workdir=/work", 
    ]
    if Path(exe).name.lower() in {"podman","podman.exe"}:
        command.insert(2,"--http-proxy=false")
    return command


def _decode_file_suite(captured, paths, json_rules, retain_paths=(), retained=None, *, continuous_paths=()):
    magic = b"CIRVEN-SUITE-OUTPUT-1\n"
    if captured.limit or captured.stdout_truncated or captured.exit_code or not captured.stdout.startswith(magic):
        return captured._replace(stdout=b"",stderr=b"",limit=captured.limit or "invalid_output_observation"), []
    try:
        body = json.loads(captured.stdout[len(magic):])
        if not isinstance(body,dict):
            raise ValueError
        if body in ({"issue":"unconfirmed_subject"},{"issue":"preexisting_output"}):
            return _Captured(125,b"",body["issue"],False,b"",False), []
        payloads = body.pop("retained") if retain_paths else {}
        if set(body)!={"exit_code","limit","stdout","stdout_truncated","stderr","stderr_truncated","output_files"}:
            raise ValueError
        if (type(body["exit_code"]) is not int or not -255<=body["exit_code"]<=255
                or body["limit"] not in (None,"timeout")
                or not all(type(body[key]) is bool for key in ("stdout_truncated","stderr_truncated"))):
            raise ValueError
        observations = body["output_files"]
        if not isinstance(observations,list) or len(observations)!=len(paths):
            raise ValueError
        for path, record in zip(paths,observations):
            if not isinstance(record,dict) or record.get("path")!=path:
                raise ValueError
            fields = {"path","state"}
            if path in continuous_paths:
                if record.get("continuity") not in ("maintained","activity","unverified"):
                    raise ValueError
                fields.add("continuity")
            state = record.get("state")
            if state=="present":
                fields.add("sha256")
                if path in json_rules:
                    fields.add("json_checks")
                    if (not valid_results(record.get("json_checks")) or
                            ("json_issue" in record and (record["json_issue"]!="invalid_json" or record["json_checks"]))):
                        raise ValueError
                    if "json_issue" in record:
                        fields.add("json_issue")
                if set(record)!=fields or not valid_digest(record["sha256"]):
                    raise ValueError
            elif state not in ("absent","invalid") or set(record)!=fields:
                raise ValueError
            if path in continuous_paths and state!="absent" and record["continuity"]=="maintained":
                raise ValueError
        stdout, stderr = bytes.fromhex(body["stdout"]),bytes.fromhex(body["stderr"])
        if max(len(stdout),len(stderr))>MAX_CAPTURE:
            raise ValueError
        if not isinstance(payloads,dict) or not payloads.keys()<=set(retain_paths):
            raise ValueError
        by_path = {row["path"]:row for row in observations}
        payload_bytes = {path:bytes.fromhex(value) for path,value in payloads.items()}
        if (sum(map(len,payload_bytes.values()))>MAX_RETAINED_RUNTIME_OUTPUT or any(
                hashlib.sha256(raw).hexdigest()!=by_path[path].get("sha256")
                for path,raw in payload_bytes.items())):
            raise ValueError
        for path,rules in json_rules.items():
            numeric = [rule for rule in rules if rule["kind"]=="numeric_bound"]
            record = by_path[path]
            if numeric and record["state"]=="present":
                # Re-read the same collected bytes on the host. Time-window rules
                # still use the collector's execution window.
                checked = evaluate(payload_bytes[path],numeric,None,None)
                reported = {"json_checks":[row for row in record["json_checks"] if row["kind"]=="numeric_bound"]}
                if "json_issue" in record:
                    reported["json_issue"] = record["json_issue"]
                if checked!=reported:
                    raise ValueError
    except (KeyError,TypeError,ValueError,RecursionError):
        return _Captured(125,b"","invalid_output_observation",False,b"",False), []
    if retained is not None:
        retained.update(payload_bytes)
    return _Captured(body["exit_code"],stdout,body["limit"],body["stdout_truncated"],
                     stderr,body["stderr_truncated"]), observations


def _file_suite_command(command, image, request, subject, argv, timeout_seconds, paths, json_rules, retain_paths,
                        *, continuous_paths=()):
    request.write_text(json.dumps({"subject_path":subject["path"],"subject_sha256":subject["sha256"],
                                  "args":argv[1:],"timeout_seconds":timeout_seconds,"paths":paths,
                                  "json_rules":json_rules,"retain_paths":retain_paths,"continuous_paths":continuous_paths,
                                  "retain_budget":MAX_RETAINED_RUNTIME_OUTPUT}),encoding="utf-8")
    request.chmod(0o444)
    folder = Path(__file__).parent
    return command+["--mount",_mount((folder/"stage_build_output.py").resolve(),"/cirven/collector.py"),
                    "--mount",_mount((folder/"stage_suite_output.py").resolve(),"/cirven/suite.py"),
                    "--mount",_mount((folder/"stage_runtime_json.py").resolve(),"/cirven/runtime_json.py"),
                    "--mount",_mount((folder/"stage_numeric_limits.py").resolve(),"/cirven/stage_numeric_limits.py"),
                    "--mount",_mount(request,"/cirven/request.json"),"--entrypoint=python3",image,
                    "-I","-B","/cirven/suite.py","/cirven/request.json"]


def _suite_observation(exe, image, inputs, env, argv, timeout_seconds, expected, stdin=None, *,
                       subject=None, expected_stderr=None, output_paths=(), json_rules=None,
                       retain_paths=(), retained=None, cancelled=None, continuous_paths=()):
    if json_rules is None:
        json_rules = {}
    numeric_paths = [path for path,rules in json_rules.items() if any(rule["kind"]=="numeric_bound" for rule in rules)]
    wire_paths = list(dict.fromkeys([*retain_paths,*numeric_paths]))
    name = "cirven-suite-"+uuid.uuid4().hex
    command = _container(exe,name,inputs)
    if stdin is not None:
        command.append("--interactive")
    marker = None
    if output_paths:
        command = _file_suite_command(command,image,inputs.parent/(name+".json"),subject,argv,
                                      timeout_seconds,output_paths,json_rules,wire_paths,continuous_paths=continuous_paths)
    else:
        marker = f"cirven-subject-{uuid.uuid4().hex}" if subject else None
        command += ["--entrypoint=/bin/sh",image,"-c",_SUBJECT_BOOT if subject else _BOOT,"cirven-suite",str(timeout_seconds)]
        if subject:
            command += ["/input","/work/project",subject["path"],subject["sha256"],marker,*argv[1:]]
        else:
            command += argv

    def observe(input_stream):
        stop_option = {"cancelled":cancelled} if cancelled else {}
        if output_paths:
            budget = 4*MAX_CAPTURE+(512*1024 if json_rules else 16384)
            if wire_paths:
                budget += 2*MAX_RETAINED_RUNTIME_OUTPUT+16384
            return _capture_cli(command,env,deadline,stdin=input_stream,capture=budget,wire_limit=budget,binary=True,
                                **stop_option)
        if expected_stderr is not None:
            return _capture_cli(command, env, deadline, stdin=input_stream, split_stderr=True, **stop_option)
        if cancelled:
            return _capture_cli(command,env,deadline,stdin=input_stream,**stop_option)
        return _Captured(*_cli(command, env, deadline, stdin=input_stream), b"", False)

    try:
        deadline = time.monotonic()+timeout_seconds+10
        if stdin is None:
            captured = observe(subprocess.DEVNULL)
        else:
            with tempfile.TemporaryFile(dir=env["TMPDIR"]) as stream:
                stream.write(stdin)
                stream.seek(0)
                captured = observe(stream)
    finally:
        cleaned = _owned_cleanup(exe,name,env)
    if not cleaned:
        raise RuntimeError("容器终态未确认，请核查该节点原操作："+name)
    files = []
    if output_paths:
        measured_bytes = {}
        captured, files = _decode_file_suite(captured,output_paths,json_rules,wire_paths,measured_bytes,
                                             continuous_paths=continuous_paths)
        if retained is not None:
            retained.update({path:measured_bytes[path] for path in retain_paths if path in measured_bytes})
    code, data, limit, truncated, stderr, stderr_truncated = captured
    if limit is None and code == 124:
        limit = "command_timeout_or_exit_124"
    verified = bool(output_paths and files)
    if marker:
        prefix = marker.encode("ascii")+b"\n"
        verified = data.startswith(prefix)
        if verified:
            data = data[len(prefix):]
        else:
            limit = limit or "unconfirmed_subject"
    result = {"container":name,"exit_code":code,"limit":limit,"output_truncated":truncated,
              "detail":data.decode("utf-8","replace")}
    if verified:
        result["subject"] = subject
    if output_paths:
        result["output_files"] = files
    if stdin is not None:
        result["input_sha256"] = hashlib.sha256(stdin).hexdigest()
    if expected is not None:
        result.update(expected_output_sha256=hashlib.sha256(expected).hexdigest(),
                      output_matches=not truncated and data==expected)
        if not truncated:
            result["observed_output_sha256"] = hashlib.sha256(data).hexdigest()
    if expected_stderr is not None:
        result["stderr"] = {"expected_sha256":hashlib.sha256(expected_stderr).hexdigest(),
                            "matches":not stderr_truncated and stderr==expected_stderr,
                            "truncated":stderr_truncated}
        if not stderr_truncated:
            result["stderr"]["observed_sha256"] = hashlib.sha256(stderr).hexdigest()
        if stderr:
            diagnostic = stderr.decode("utf-8","replace")
            result["stderr"]["preview"] = diagnostic[:1000]
            result["stderr"]["preview_partial"] = len(diagnostic)>1000 or stderr_truncated
            result["detail"] += "\n标准错误（stderr）\n" + diagnostic[:1000]
    return result


def run_suite(ctx, case_id, argv: list[str], timeout_seconds=120, *, release_files=None, release_replay=None) -> dict:
    # The delivery host can repeat an approved action with verified release bytes.
    # The model-facing tool supplies neither of these keyword arguments.
    host_replay = release_replay is not None and release_files is not None and ctx.get("kind")=="delivery"
    if not host_replay and "run_check" not in ctx.get("capabilities", {}).get("tools", []):
        raise ValueError("本节点未启用测试工具")
    cases = ctx.get("approved_by_kind", {}).get("cases", {}).get("items", [])
    if not case_id or not any(row.get("id")==case_id for row in cases):
        raise ValueError("请选择当前节点获准的测试用例")
    if not suite_argv_valid(argv):
        raise ValueError("容器测试需要命令及有界参数列表")
    if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 300:
        raise ValueError("容器测试超时范围为 1 到 300 秒")
    exe, image = _admin()
    action = resolve_case_action(ctx,case_id,approved_fields=("expected_output","expected_stderr","input_pair","subject_path","output_files"),method="container_suite",
                                 argv=argv,image_id=image,timeout_seconds=timeout_seconds)
    extended_contrast = ctx.get("contract_version") in PAIRED_SUITE_CONTRACT_VERSIONS
    if ctx.get("require_runtime_target"):
        case = next(row for row in ctx["approved_by_kind"]["cases"]["items"] if row["id"]==case_id)
        bound_checks = ctx.get("contract_version") in BOUND_SUITE_CONTRACT_VERSIONS
        if issue := container_target_issue(case,action,require_bound_checks=bound_checks,
                                           require_contrast=extended_contrast):
            raise ValueError(issue)
    binding = {"action_id":action["id"],"action_sha256":action_digest(action)}
    require_streams = ctx.get("contract_version") in STREAM_CONTRACT_VERSIONS
    output_files = action.get("output_files",[])
    version = ctx.get("contract_version")
    # The signed case may already use the newer output clause in a continued run.
    if "output_files" in action and (version not in RUNTIME_OUTPUT_CONTRACT_VERSIONS
            or not suite_file_expectations_valid(action,allow_json=version in JSON_OUTPUT_CONTRACT_VERSIONS,
                                                 allow_absent=True,allow_continuous=True,allow_control_continuity=True)):
        raise ValueError("此工作流或已审动作无法安全核查运行生成文件")
    output_paths = [row["path"] for row in output_files]
    continuous_paths = [row["path"] for row in output_files if row.get("normal_absence")=="continuous"]
    control_continuous_paths = [row["path"] for row in output_files if row.get("control_absence")=="continuous"]
    retain_paths = [path for path in output_paths if path in ctx.get("retained_runtime_paths",[])]
    expected = action.get("expected_output")
    expected_bytes = expected.encode("utf-8") if isinstance(expected,str) else None
    if "expected_output" in action or ctx.get("contract_version") in OUTPUT_CONTRACT_VERSIONS:
        if (expected_bytes is None or len(expected_bytes)>MAX_EXPECTED_SUITE_OUTPUT
                or (not expected.strip() and not output_files)):
            raise ValueError("已审容器验收动作缺少有界、非空的可观察输出")
    pair = action.get("input_pair")
    if "input_pair" in action and not suite_input_pair_valid(
            action, require_streams=require_streams, extended_contrast=extended_contrast):
        if extended_contrast:
            raise ValueError("已审对照动作需要区分输入或参数，以及可观察结果")
        raise ValueError("已审对照动作需要不同的两组标准输入和不同的可观察输出")
    diagnostic = action.get("expected_stderr", "") if require_streams else None
    if require_streams and not suite_text_valid(diagnostic):
        raise ValueError("已审容器的标准错误预期须不超过 32 KiB")
    subject = None
    if "subject_path" in action:
        path = action["subject_path"]
        if not suite_subject_path_valid(path,argv):
            raise ValueError("容器验收命令须直接启动已审程序")
        subject = ctx.get("approved_subjects",{}).get(path)
        if not subject or subject.get("path")!=path:
            raise ValueError("未找到此程序对应的唯一已审核开发产物")
    identity = dict(case_id=case_id, method="container_suite", **binding, argv=argv,
                    argv_sha256=action_digest(argv), image_id=image, timeout_seconds=timeout_seconds)
    dispatch = _reserve(ctx,2 if pair else 1,dispatch=None if host_replay else
                        dict(**identity, status="unconfirmed", exit_code=None,
                             detail="容器验收已开始，尚未取得完整结果"))
    root = home(ctx["_data_dir"])
    with tempfile.TemporaryDirectory(dir=root, prefix="suite-") as scratch:
        folder = Path(scratch)
        env = _host_env(folder, exe)
        (folder / "empty-auth.json").write_text('{"auths":{}}',encoding="utf-8")
        inputs = folder / "input"
        inputs.mkdir()
        if release_files is None:
            manifest = _copy_inputs(ctx, inputs, subject=subject)
        else:
            if subject is None or len(release_files)>1024 or subject["path"] not in release_files:
                raise ValueError("交付复测缺少被测程序或超出文件数量上限")
            entries = [[path,hashlib.sha256(raw).hexdigest()] for path,raw in sorted(release_files.items())]
            if ([subject["path"],subject["sha256"]] not in entries or release_replay is None or
                    action_digest(entries)!=release_replay["source_manifest_sha256"]):
                raise ValueError("交付复测输入与本次交付文件范围不一致")
            manifest = _populate_inputs(inputs,entries,lambda name,sha:release_files[name],subject,
                                        directories=release_replay.get("empty_directories",()))
        _image(exe, image, env)
        stdin = pair["normal_stdin"].encode("utf-8") if pair else None
        retained = {}
        stop_option = {"cancelled":ctx.get("_stop_requested")} if host_replay else {}
        result = _suite_observation(exe,image,inputs,env,argv,timeout_seconds,expected_bytes,stdin,subject=subject,
                                   expected_stderr=diagnostic.encode("utf-8") if require_streams else None,
                                   output_paths=output_paths,retain_paths=retain_paths,retained=retained,
                                   json_rules={row["path"]:row["normal_json"] for row in output_files if "normal_json" in row},
                                   **({"continuous_paths":continuous_paths} if continuous_paths else {}),**stop_option)
        if output_files:
            result["output_files_match"] = suite_file_observations_match(output_files,result["output_files"])
        passed = (result["exit_code"]==0 and result["limit"] is None and result.get("output_matches",True)
                  and (not require_streams or result["stderr"]["matches"])
                  and result.get("output_files_match",True))
        if pair and result["limit"]!="cancelled":
            control_argv = suite_control_argv(action)
            control = _suite_observation(exe,image,inputs,env,control_argv,timeout_seconds,
                         pair["control_expected_output"].encode("utf-8"),pair["control_stdin"].encode("utf-8"),subject=subject,
                         expected_stderr=pair.get("control_expected_stderr", "").encode("utf-8") if require_streams else None,
                         output_paths=output_paths,
                         json_rules={row["path"]:row["control_json"] for row in output_files if row.get("control_json") is not None},
                         **({"continuous_paths":control_continuous_paths} if control_continuous_paths else {}),
                         **stop_option)
            if output_files:
                control["output_files_match"] = suite_file_observations_match(output_files,control["output_files"],control=True)
            control["expected_exit_code"] = pair["control_exit_code"]
            if extended_contrast:
                control["argv_sha256"] = action_digest(control_argv)
            result["control"] = control
            passed = (passed and control["exit_code"]==control["expected_exit_code"]
                      and control["output_matches"] and control["limit"] is None
                      and (not require_streams or control["stderr"]["matches"])
                      and control.get("output_files_match",True))
        source_hash = action_digest(manifest)
        if release_replay is not None:
            result["release_replay"] = release_replay
        if dispatch is not None:
            result["suite_dispatch_id"] = dispatch["id"]
        with ledger(ctx["_data_dir"]) as db:
            if passed:
                source_bytes = json.dumps(manifest,ensure_ascii=False,separators=(",",":")).encode()
                db.execute("INSERT OR IGNORE INTO blobs VALUES(?,?)",(source_hash,source_bytes))
            receipt = _record(db, ctx, "check", **identity, source_manifest_sha256=source_hash,
                input_file_count=len(manifest), source_manifest_retained=passed,
                status="passed" if passed else "failed", **result)
            if passed and retained:
                _retain_suite_outputs(db,ctx,receipt,retained)
            return receipt


def _retain_suite_outputs(db, ctx, receipt, retained):
    already = {row[0]:row[1] for row in db.execute(
        "SELECT sha,length(content) FROM blobs WHERE sha IN (SELECT DISTINCT json_extract(record,'$.sha256') "
        "FROM receipts WHERE scope=? AND json_extract(record,'$.kind')='file')",(_scope(ctx),))}
    remaining = MAX_STAGE-sum(already.values())
    for path, raw in retained.items():
        checksum = hashlib.sha256(raw).hexdigest()
        if checksum not in already:
            if len(raw)>remaining or len(already)>=1024:
                continue
            remaining -= len(raw)
            already[checksum] = len(raw)
        db.execute("INSERT OR IGNORE INTO blobs VALUES(?,?)",(checksum,raw))
        _record(db,ctx,"file",path=path,sha256=checksum,size=len(raw),runtime_output_check_id=receipt["id"])


def _unpack_build(wire, code, limit, outputs):
    from packages.dynamic_workflow.stage_build_output import MAGIC, MAX_FILE, MAX_TOTAL
    if limit or not wire.startswith(MAGIC) or len(wire) < len(MAGIC)+4:
        raise ValueError("构建未返回完整的二进制成果记录，请检查固定镜像的 Python 3 运行环境")
    pos = len(MAGIC)
    length = int.from_bytes(wire[pos:pos+4], "big")
    pos += 4
    if length > 512*1024 or len(wire)-pos < length:
        raise ValueError("构建结果头部长度无效")
    metadata = json.loads(wire[pos:pos+length])
    pos += length
    if (not isinstance(metadata,dict) or set(metadata)!={"exit_code","limit","detail","output_truncated","files"}
            or metadata["limit"] not in (None,"timeout","output_limit","collection_error")
            or (metadata["exit_code"] is not None and type(metadata["exit_code"]) is not int)
            or not isinstance(metadata.get("files"),list) or
            not isinstance(metadata.get("detail"),str) or len(metadata["detail"])>MAX_CAPTURE or
            type(metadata.get("output_truncated")) is not bool):
        raise ValueError("构建执行结果格式无效")
    if code or metadata.get("limit") or type(metadata.get("exit_code")) is not int or metadata["exit_code"]!=0:
        if metadata["files"] or len(wire)!=pos:
            raise ValueError("失败的构建不能提供成果文件")
        return metadata, {}
    if [meta.get("path") if isinstance(meta,dict) else None for meta in metadata["files"]]!=outputs:
        raise ValueError("构建返回的文件与审核清单不一致")
    blobs, total = {}, 0
    for meta in metadata["files"]:
        count = meta.get("size")
        if type(count) is not int or not 0<=count<=MAX_FILE or count>len(wire)-pos or total+count>MAX_TOTAL:
            raise ValueError("构建文件大小无效或超过限制")
        raw = wire[pos:pos+count]
        if hashlib.sha256(raw).hexdigest()!=meta.get("sha256"):
            raise ValueError("构建成果物摘要不匹配")
        blobs[meta["path"]] = raw
        pos += count
        total += count
    if pos != len(wire):
        raise ValueError("构建返回了额外的未声明内容")
    return metadata, blobs


class BuildInputsChanged(ValueError):
    pass


def build_artifacts(ctx, design_id):
    from packages.dynamic_workflow.stage_build_output import MAX_TOTAL
    from packages.dynamic_workflow.stage_workspace import file_write_batch
    if "build_artifacts" not in ctx.get("capabilities",{}).get("tools",[]):
        raise ValueError("本节点未启用二进制构建工具")
    designs = ctx.get("approved_by_kind",{}).get("design",{}).get("items",[])
    matches = [row for row in designs if row.get("id")==design_id]
    if len(matches)!=1 or not build_descriptor_ok(matches[0].get("build")):
        raise ValueError("此设计项没有已审构建命令和输出清单")
    build = matches[0]["build"]
    exact_inputs = ctx.get("contract_version") in BUILD_INPUT_CONTRACT_VERSIONS
    if "inputs" in build and not exact_inputs:
        raise ValueError("此工作流合同不支持指定构建输入")
    if exact_inputs and (issues := build_plan_issues(designs)):
        raise ValueError(issues[0])
    generated = build_output_paths(designs) if exact_inputs else None

    def select_inputs(visible):
        return build_input_manifest(visible,build,generated)

    def verify_inputs(visible):
        try:
            if select_inputs(visible)==manifest:
                return
        except ValueError:
            pass
        raise BuildInputsChanged("构建执行期间输入清单已变化，未采用本次输出")

    exe, image = _admin()
    if image!=build["image_id"]:
        raise ValueError("管理员当前容器镜像与已审设计不符")
    _reserve(ctx)
    root = home(ctx["_data_dir"])
    with tempfile.TemporaryDirectory(dir=root,prefix="build-") as scratch:
        folder = Path(scratch)
        env = _host_env(folder,exe)
        (folder/"empty-auth.json").write_text('{"auths":{}}',encoding="utf-8")
        _image(exe,image,env)
        inputs = folder/"input"
        inputs.mkdir()
        old = dict.fromkeys(build["outputs"], "")
        manifest = _copy_inputs(ctx,inputs,old,select=select_inputs if exact_inputs else None)
        request = folder/"request.json"
        request.write_text(json.dumps(build,ensure_ascii=False),encoding="utf-8")
        request.chmod(0o444)
        helper = Path(__file__).with_name("stage_build_output.py").resolve()
        name = "cirven-build-"+uuid.uuid4().hex
        command = _container(exe,name,inputs) + ["--mount",_mount(helper,"/cirven/collector.py"),
                   "--mount",_mount(request,"/cirven/request.json"),"--entrypoint=python3",image,
                   "-I","-B","/cirven/collector.py","/cirven/request.json"]
        budget = MAX_TOTAL+512*1024+64
        try:
            code, wire, limit, cut = _cli(command,env,time.monotonic()+build["timeout_seconds"]+15,
                                          capture=budget,wire_limit=budget,binary=True)
        finally:
            cleaned = _owned_cleanup(exe,name,env)
        if not cleaned:
            raise RuntimeError("构建容器终态未确认，请核查原操作："+name)
        try:
            meta, blobs = _unpack_build(wire,code,limit or ("output_limit" if cut else None),build["outputs"])
        except (ValueError,UnicodeError,TypeError,KeyError):
            meta, blobs = {"exit_code":code,"detail":"未得到可校验的完整成果物，请检查构建镜像、命令及输出。",
                           "limit":limit or "invalid_build_output","output_truncated":cut}, {}
        from packages.domain.store import Conflict
        try:
            files = file_write_batch(ctx,[(path,raw,old[path]) for path,raw in blobs.items()],
                                     verify_inputs=verify_inputs if exact_inputs else None) if blobs else []
        except BuildInputsChanged as exc:
            files = []
            meta.update(limit="input_conflict",detail=str(exc))
        except (ValueError,Conflict):
            files = []
            meta.update(limit="output_conflict",detail="成果物的保存版本或容量已变化，未采用本次输出")

        with ledger(ctx["_data_dir"]) as db:
            receipt = _record(db,ctx,"build",design_id=design_id,descriptor_sha256=action_digest(build),
                      source_manifest_sha256=action_digest(manifest),source_files=manifest,image_id=image,argv_sha256=action_digest(build["argv"]),
                      input_file_count=len(manifest),
                      status="passed" if files else "failed",exit_code=meta["exit_code"],limit=meta["limit"],
                      detail=meta["detail"],output_truncated=meta["output_truncated"],container=name,
                      file_refs=[r["id"] for r in files],outputs=[{k:r[k] for k in ("id","path","sha256")} for r in files])
        return {"build":receipt,"files":files}
