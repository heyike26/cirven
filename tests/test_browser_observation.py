import json
import os

import pytest

from test_display_behavior import cases, plan
from test_stage_workflow_runs import action, ok


SOURCE = 'The status page shall display "READY"'
FILE = "view/status.html"
BROWSER_ACTION = {"id":"observe-value","method":"browser_display","path":FILE,"page":"status",
                  "expected":"READY","expected_visible":True}


def test_program_stdout_cannot_approve_display_behavior(client):
    owner, run = plan(client, SOURCE, SOURCE)
    run = ok(action(client, owner, run, "approve-req", "approve"))
    approval = run["stages"][0]["approval_sha256"]
    service = client.app.state.stage_workflows
    result = json.dumps({"page":"status","visible_text":["READY"]})
    draft = cases({"method":"container_suite","argv":["./bin/report"],"subject_path":"bin/report",
                   "image_id":"sha256:"+"2"*64,"timeout_seconds":20,"expected_output":result})
    service.executor = lambda _: {"artifact":draft}
    run = ok(action(client, owner, run, "draft-own-stdout", "execute"))
    submitted = action(client, owner, run, "approve-own-stdout", "approve")
    if os.getenv("CIRVEN_EXPECT_QA481"):
        assert ok(submitted)["status"] == "completed"
        return
    assert submitted.status_code == 409 and "显示行为" in submitted.text
    draft = cases(BROWSER_ACTION)
    run = ok(action(client, owner, run, "draft-browser", "execute"))
    fixed = ok(action(client, owner, run, "approve-browser", "approve"))
    assert fixed["status"] == "completed" and fixed["stages"][0]["approval_sha256"] == approval


def browser_context(tmp_path, markup, *, expected_visible=True):
    from packages.dynamic_workflow.stage_workspace import file_write

    ctx = {"_data_dir":tmp_path,"project_id":"p","run_id":"r","stage_session_id":"dev",
           "operation_id":"produce","kind":"development","capabilities":{"tools":["workspace_write"]},
           "approved_evidence":[]}
    receipt = file_write(ctx, FILE, markup, "")
    target = {"path":FILE,"sha256":receipt["sha256"],"file_receipt_id":receipt["id"],"node_id":"development",
              "stage_session_id":"dev","approval_sha256":"1"*64}
    observation = {**BROWSER_ACTION,"expected_visible":expected_visible}
    case = {"id":"TC-1","actions":[observation]}
    return {**ctx,"kind":"testing","stage_session_id":"tests","operation_id":"observe",
        "capabilities":{"tools":["run_check"]},"approved_evidence":[receipt],
        "approved_subjects":{FILE:target},"approved_by_kind":{"cases":{"items":[case]}}}, case


@pytest.mark.parametrize("markup,wanted,verdict", [
    ('<main data-cirven-page="status"><p>READY</p></main>', True, "passed"),
    ('<main style="background:white" data-cirven-page="status"><p style="color:white">READY</p></main>', True, "failed"),
    ('<main style="background:white" data-cirven-page="status"><p style="color:white">READY</p></main>', False, "passed"),
    ('<main data-cirven-page="status"><p>READY</p></main><aside style="position:fixed;inset:0;background:white;pointer-events:none"></aside>',
     True, "failed"),
    ('<main data-cirven-page="status"><p hidden>READY</p><p>Busy</p></main>', True, "failed"),
    ('<main data-cirven-page="status"><p style="opacity:0">READY</p><p>Busy</p></main>', False, "passed"),
    ('<main data-cirven-page="settings"><p>READY</p></main>', True, "failed"),
    ('<main data-cirven-page="status"><p>ready</p></main>', True, "failed"),
    ('<main data-cirven-page="status"><p style="position:absolute;top:3000px">READY</p><p>Busy</p></main>',
     True, "failed"),
])
def test_actual_browser_reports_rendered_page_and_text(tmp_path, markup, wanted, verdict):
    from packages.dynamic_workflow.stage_assertions import TestEvidence, action_receipts
    from packages.dynamic_workflow.stage_browser_observation import run_browser_display
    from packages.dynamic_workflow.stage_workspace import file_list, operation_receipts, stage_scope, verified_check_receipts

    if not os.getenv("CIRVEN_WORKFLOW_BROWSER_EXE"):
        pytest.skip("No administrator-configured browser for this run")
    ctx, case = browser_context(tmp_path, markup, expected_visible=wanted)
    receipt = run_browser_display(ctx, case["id"], BROWSER_ACTION["id"])
    assert receipt["status"] == verdict
    assert receipt["browser_observation"]["source"] == "host_chromium_paint"
    result = receipt["browser_observation"]["result"]
    assert result["text"] == "READY"
    assert result["frames"][0] == result["frames"][2]
    assert (result["frames"][0] != result["frames"][1]) is result["visible"]
    assert receipt["sha256"] == ctx["approved_subjects"][FILE]["sha256"]
    assert operation_receipts(ctx) == [receipt]
    records = {receipt["id"]:receipt}
    assert verified_check_receipts(tmp_path, stage_scope("p","r","tests"),records,["observe"],cases=[case]) == {receipt["id"]}
    outcome = TestEvidence([receipt],ctx["approved_evidence"],lambda:file_list(ctx),ctx["approved_subjects"])
    assert bool(outcome.passing_record(case, case["actions"][0])) == (verdict == "passed")
    changed = {**receipt,"method":"container_suite","exit_code":0,"status":"passed"}
    assert not action_receipts(case,[changed])[BROWSER_ACTION["id"]]


def test_browser_requires_approved_bytes_and_rejects_dynamic_artifacts(tmp_path):
    from packages.dynamic_workflow.stage_browser_observation import run_browser_display
    from packages.dynamic_workflow.stage_workspace import operation_receipts

    head = '<main data-cirven-page="status"><p>Busy</p></main>'
    ctx,_ = browser_context(tmp_path, head+'<script>document.write("READY")</script>')
    with pytest.raises(ValueError, match="静态 HTML"):
        run_browser_display(ctx,"TC-1",BROWSER_ACTION["id"])
    ctx["approved_subjects"][FILE]["sha256"] = "0"*64
    with pytest.raises(ValueError, match="唯一已审 HTML"):
        run_browser_display(ctx,"TC-1",BROWSER_ACTION["id"])
    assert not operation_receipts(ctx)


def test_release_must_include_exact_observed_html():
    from packages.dynamic_workflow.stage_delivery import require_tested_browser_documents

    article = {"items":[{"id":"bundle","path":"release.zip","sha256":"a"*64}]}
    check = {"method":"browser_display","status":"passed","exit_code":0,"path":FILE,"sha256":"b"*64}
    with pytest.raises(ValueError, match="原 HTML"):
        require_tested_browser_documents(article,{"bundle":[{"path":FILE,"sha256":"c"*64}]},[check])
    require_tested_browser_documents(article,{"bundle":[{"path":FILE,"sha256":"b"*64}]},[check])


@pytest.mark.parametrize("markup", [
    '<main data-cirven-page="status"><p>RE<em>AD</em>Y</p></main>',
    '<main data-cirven-page="status"><p style="color:#fafafa;background:white">READY</p></main>',
    '<main data-cirven-page="status"><p style="width:20px;overflow:hidden">READY</p></main>',
    '<main data-cirven-page="status"><style>p::before{content:"READY"}</style><p>Busy</p></main>',
])
def test_uncertain_rendering_keeps_both_verdicts_pending(tmp_path, markup):
    from packages.dynamic_workflow.stage_browser_observation import run_browser_display
    from packages.dynamic_workflow.stage_workspace import operation_receipts

    if not os.getenv("CIRVEN_WORKFLOW_BROWSER_EXE"):
        pytest.skip("No administrator-configured browser for this run")
    ctx, case = browser_context(tmp_path, markup)
    for expected in (True, False):
        case["actions"][0]["expected_visible"] = expected
        with pytest.raises(ValueError, match="观察|绘制"):
            run_browser_display(ctx, "TC-1", BROWSER_ACTION["id"])
        assert not operation_receipts(ctx)


def test_dom_evidence_and_inconsistent_paint_cannot_pass():
    from packages.dynamic_workflow.stage_browser_observation import browser_receipt_matches

    expected = BROWSER_ACTION["expected"]
    common = {"method":"browser_display", "path":FILE, "sha256":"a"*64,
              "browser_subject":{"path":FILE,"sha256":"a"*64}}
    domevidence = {**common, "browser_observation":{"source":"host_chromium_dom", "browser_sha256":"d"*64,
                                                    "result":{"page":"status","visible_text":[expected]}}}
    assert not browser_receipt_matches(BROWSER_ACTION,domevidence)
    observation = {"page":"status", "text":expected, "visible":True, "viewport":[1024,640],
                   "frames":["1"*64,"2"*64,"1"*64], "changed_pixels":100, "distinct_pixels":70,
                   "complete_runs":1}
    base = {"source":"host_chromium_paint", "browser_sha256":"d"*64}
    assert browser_receipt_matches(BROWSER_ACTION,{**common,"browser_observation":{**base,"result":observation}})
    for changes in ({"distinct_pixels":2}, {"changed_pixels":0}, {"frames":["1"*64]*3}, {"complete_runs":0},
                    {"frames":["1"*64,"2"*64,"3"*64]}, {"text":"BUSY"}):
        proof = {**base,"result":{**observation,**changes}}
        assert not browser_receipt_matches(BROWSER_ACTION,{**common,"browser_observation":proof})
