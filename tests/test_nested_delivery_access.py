"""The delivered and tested executable must be reachable through every ZIP on its path."""
from copy import deepcopy
from io import BytesIO
import os
from pathlib import Path
import shutil
import subprocess
from zipfile import ZipFile, ZipInfo

import pytest

from packages.dynamic_workflow import stage_suite, stage_workspace as files
from test_engineering_stage_contracts import APPROVED, scenario
from test_engineering_stage_suite import IMAGE
from test_stage_workflow_runs import ROOT, action, ok, scope, start

PROGRAM = "dist/device"
SOURCE = b'#!/bin/sh\nread -r input\nif [ "$input" = OK ]; then echo ready; else echo retry; exit 2; fi\n'
BUNDLE = "handoff.zip"
INTERMEDIATE = "release/inner.zip"
DEEPER = "payload/install.zip"
PLAN = {"id":"direct","method":"container_suite","argv":["./"+PROGRAM],"subject_path":PROGRAM,
        "image_id":IMAGE,"timeout_seconds":15,"expected_output":"ready\n","expected_stderr":"",
        "input_pair":{"normal_stdin":"OK\n","control_stdin":"BAD\n","control_expected_stderr":"",
                      "control_expected_output":"retry\n","control_exit_code":2}}


def archive(*entries):
    out = BytesIO()
    with ZipFile(out, "w") as zip_file:
        for path, mode, contents in entries:
            entry = ZipInfo(path)
            entry.create_system = 3
            entry.external_attr = mode << 16
            zip_file.writestr(entry, contents)
    return out.getvalue()


def handoff(problem):
    executable = archive((PROGRAM, 0o100755, SOURCE))
    middle = archive((DEEPER, 0o100200 if problem=="unreadable-inner" else 0o100644, executable))
    reference = archive(("readme.md",0o100644,b"notes"))
    return archive((INTERMEDIATE,0o100644,middle),
                   ("release/",0o40644 if problem=="blocked-parent" else 0o40755,b""),
                   ("docs/optional.zip",0o100200,reference))


def prepare(client, monkeypatch, problem):
    owner = scope(client, "嵌套交付")
    run = start(client,owner,definition="default")
    attempts = []

    def capture(command, _, __, *, stdin, **options):
        marker = next(value for value in command if value.startswith("cirven-subject-"))
        normal = stdin.read()==b"OK\n"
        attempts.append(normal)
        return stage_suite._Captured(0 if normal else 2, marker.encode()+b"\n"+
                                     (b"ready\n" if normal else b"retry\n"), None, False, b"", False)

    monkeypatch.setattr(stage_suite,"_admin",lambda:("docker",IMAGE))
    monkeypatch.setattr(stage_suite,"_image",lambda *_:None)
    monkeypatch.setattr(stage_suite,"_capture_cli",capture)
    monkeypatch.setattr(stage_suite,"_owned_cleanup",lambda *_:True)

    def executor(ctx):
        kind = ctx["kind"]
        artifact = deepcopy(APPROVED[kind])
        row = artifact["items"][0]
        if kind=="requirements":
            row["surfaces"] = []
            row["acceptance"] = ["程序读取 OK 后输出 ready"]
            artifact["items"] = [row]
        elif kind=="alternatives":
            for choice in artifact["items"]:
                choice["requirement_ids"] = ["OR-1"]
            artifact["items"][-1]["criterion_refs"] = [
                {"requirement_id":"OR-1","criterion":1,"approach":"读取命令输入并在标准输出报告结果"}]
        elif kind=="cases":
            row.update(requirement_ids=["OR-1"],coverage=["runtime"],actions=[PLAN],
                       coverage_refs=[{"coverage":"runtime","action_id":"direct"}],
                       acceptance_refs=[{"requirement_id":"OR-1","criterion":1,"action_id":"direct"}])
        elif kind=="design":
            row.update(directory="dist",implementation_files=[PROGRAM],requirement_ids=["OR-1"],
                       behavior_scenarios=[scenario("S-1","OR-1","direct")])
        elif kind=="development":
            program = files.file_write_bytes(ctx,PROGRAM,SOURCE,"")
            completion = files.complete_design_item(ctx,"DS-1",[program["id"]])
            row["evidence_refs"] = [completion["id"]]
        elif kind=="testing":
            result = stage_suite.run_suite(ctx,"TC-1",PLAN["argv"],15)
            assert result["status"]=="passed"
            row.update(evidence_refs=[result["id"]],rework=[])
        elif kind=="delivery":
            mode = problem if ctx["operation_id"]=="bad-package" else None
            previous = next((row["sha256"] for row in files.file_list(ctx) if row["path"]==BUNDLE),"")
            written = files.file_write_bytes(ctx,BUNDLE,handoff(mode),previous)
            row.update(path=BUNDLE,sha256=written["sha256"])
        return {"artifact":artifact,"verified_evidence":files.operation_receipts(ctx)}

    client.app.state.stage_workflows.executor = executor
    for kind in ("init","requirements","alternatives","cases","design","development","testing"):
        payload = {"user_input":{"ur":"程序读取 OK 后输出 ready"}} if kind=="requirements" else {}
        run = ok(action(client,owner,run,"execute-"+kind,"execute",payload))
        run = ok(action(client,owner,run,"approve-"+kind,"approve"))
    return owner, run, attempts


@pytest.mark.parametrize(("problem","message"),[
    ("blocked-parent","上级目录"),
    ("unreadable-inner","嵌套 ZIP 缺少读取权限"),
])
def test_nested_package_approval_rejects_unreachable_program(client, monkeypatch, problem, message):
    owner, ready, attempts = prepare(client,monkeypatch,problem)
    tested = [row["approval_sha256"] for row in ready["stages"][:-1]]
    draft = ok(action(client,owner,ready,"bad-package","execute"))
    response = action(client,owner,draft,"approve-bad-package","approve")
    assert response.status_code==409, response.text[:300]
    assert message in response.text
    assert client.get(ROOT+"/transition-receipts/approve-bad-package",params=owner).status_code==404
    current = ok(client.get(ROOT+"/runs/"+ready["id"],params=owner))
    assert current["revision"]==draft["revision"] and current["active_node_id"]=="delivery"
    good = ok(action(client,owner,current,"repair-package","execute"))
    issued = ok(action(client,owner,good,"approve-repaired-package","approve"))
    assert [row["approval_sha256"] for row in issued["stages"][:-1]]==tested
    assert issued["stages"][-1]["stage_session_id"]==ready["stages"][-1]["stage_session_id"]
    assert attempts==[True,False]
    delivery = issued["stages"][-1]
    query = {**owner,"conversation_id":delivery["stage_session_id"],"approval_sha256":delivery["approval_sha256"]}
    route = f"{ROOT}/runs/{issued['id']}/stages/delivery"
    exported = ok(client.get(route+"/delivery-receipt",params=query))
    assert exported["test_results"][0]["checks"][0]["delivery_members"]==[
        f"{BUNDLE}!/{INTERMEDIATE}!/{DEEPER}!/{PROGRAM}"]
    bundle = client.get(route+"/delivery-bundle",params=query)
    assert bundle.status_code==200
    with ZipFile(BytesIO(bundle.content)) as zip_file:
        assert zip_file.read("files/"+BUNDLE)==handoff(None)


@pytest.mark.skipif(os.name!="posix" or not shutil.which("bsdtar") or
                    (hasattr(os,"geteuid") and os.geteuid()==0), reason="requires unprivileged bsdtar")
@pytest.mark.parametrize("problem",["blocked-parent","unreadable-inner",None])
def test_actual_unzip_preserves_access_permissions(tmp_path,problem):
    def extract(source, target):
        target.mkdir()
        subprocess.run(["bsdtar","-xpf",str(source),"-C",str(target)],check=True)

    original = tmp_path/"outer.zip"
    original.write_bytes(handoff(problem))
    first = tmp_path/"outer"
    extract(original,first)
    inner = first/INTERMEDIATE
    try:
        if problem=="blocked-parent":
            with pytest.raises(PermissionError):
                inner.read_bytes()
            return
        second = tmp_path/"middle"
        extract(inner,second)
        if problem=="unreadable-inner":
            with pytest.raises(PermissionError):
                (second/DEEPER).read_bytes()
            return
        final = tmp_path/"final"
        extract(second/DEEPER,final)
        program = final/PROGRAM
        assert program.read_bytes()==SOURCE and os.access(program,os.X_OK)
        launch = subprocess.run(["./"+PROGRAM],input=b"OK\n",cwd=final,check=True,capture_output=True)
        assert launch.stdout==b"ready\n"
    finally:
        (first/"release").chmod(0o755)
