from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile, ZipInfo

import pytest

from packages.dynamic_workflow import stage_workspace
from packages.dynamic_workflow.stage_delivery import DeliveryArchiveReview


PROGRAM = "dist/ready"
SOURCE = b"#!/bin/sh\nprintf ready\n"
EXPECTED = {"kind":"check", "method":"container_suite", "status":"passed", "exit_code":0,
            "subject":{"path":PROGRAM, "sha256":sha256(SOURCE).hexdigest()}}


def packed(*entries):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for path, content, mode, system in entries:
            item = ZipInfo(path)
            item.create_system = system
            item.external_attr = mode << 16
            archive.writestr(item, content)
    return buffer.getvalue()


@pytest.mark.parametrize("mode,system", [(0o100644,3), (0o100744,0), (0o100744,10), (0o100044,3),
                                               (0o100144,3), (0o100650,3)])
def test_archived_program_requires_real_owner_read_and_execute(tmp_path, mode, system):
    review = DeliveryArchiveReview(tmp_path, [], [EXPECTED])
    with pytest.raises(ValueError, match="执行权限") as error:
        review.members(packed((PROGRAM,SOURCE,mode,system)), "handoff.zip")
    assert f"handoff.zip!/{PROGRAM}" in str(error.value)


def test_nested_program_parent_permissions_are_checked_after_all_entries(tmp_path):
    nested = packed((PROGRAM,SOURCE,0o100755,3), ("dist/",b"",0o40644,3))
    archive = packed(("secondary.zip",nested,0o100644,3), (PROGRAM,SOURCE,0o100755,3))
    with pytest.raises(ValueError, match="上级目录") as error:
        DeliveryArchiveReview(tmp_path, [], [EXPECTED]).members(archive, "handoff.zip")
    assert "handoff.zip!/secondary.zip!/dist/ready" in str(error.value)


def test_plain_and_unrelated_nested_files_do_not_require_execute(tmp_path):
    unrelated = b"not the executable"
    note = packed((PROGRAM, unrelated, 0o100644, 3), ("dist/",b"",0o40755,3))
    archive = packed((PROGRAM,SOURCE,0o100500,3), ("sample.zip",note,0o100644,3))
    result = DeliveryArchiveReview(tmp_path, [], [EXPECTED]).members(archive, "handoff.zip")
    assert result[0]["sha256"]==EXPECTED["subject"]["sha256"]
    assert result[1]["members"][0]["sha256"]==sha256(unrelated).hexdigest()


@pytest.mark.parametrize("updated", [False, True])
def test_package_tool_keeps_exec_only_for_the_tested_path_and_bytes(tmp_path, updated):
    context = {"_data_dir":tmp_path, "project_id":"P", "run_id":"R", "stage_session_id":"S",
               "operation_id":"pack", "approved_evidence":[], "delivery_test_checks":[EXPECTED]}
    replacement = SOURCE+b"\n" if updated else SOURCE
    stage_workspace.file_write_bytes(context,PROGRAM,replacement,"")
    stage_workspace.file_write_bytes(context,"dist/example",SOURCE,"")
    result = stage_workspace.package_files(context,"handoff.zip",[PROGRAM,"dist/example"])
    _, content = stage_workspace.read_evidence_file(tmp_path,result)
    with ZipFile(BytesIO(content)) as archive:
        assert archive.getinfo(PROGRAM).external_attr >> 16 == (0o100644 if updated else 0o100755)
        assert archive.getinfo("dist/example").external_attr >> 16 == 0o100644
        assert archive.read(PROGRAM)==replacement
