"""A discarded or interrupted browser rerun cannot revive an earlier pass."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import os

import pytest

from test_browser_observation import BROWSER_ACTION, browser_context


PROOF = {"source":"host_chromium_paint","browser_sha256":"d"*64,"result":{
    "page":"status","text":"READY","visible":True,"viewport":[1024,640],
    "frames":["1"*64,"2"*64,"1"*64],"changed_pixels":100,"distinct_pixels":70,"complete_runs":1}}


def current(ctx, case, receipts, operations):
    from packages.dynamic_workflow.stage_workspace import stage_scope, verified_check_receipts

    return verified_check_receipts(ctx["_data_dir"], stage_scope("p","r","tests"), {
        row["id"]:row for row in receipts}, operations, require_latest=True, cases=[case])


def no_frame(*_):
    raise ValueError("浏览器观察未确认")


def test_older_pass_cannot_cover_later_unconfirmed_observation(tmp_path, monkeypatch):
    from packages.dynamic_workflow import stage_browser_observation as observer, stage_workspace

    ctx, case = browser_context(tmp_path,'<main data-cirven-page="status"><p>READY</p></main>')
    monkeypatch.setattr(observer, "_read_browser", lambda *_: PROOF)
    first = observer.run_browser_display(ctx, "TC-1", BROWSER_ACTION["id"])
    assert current(ctx, case, [first], ["observe"]) == {first["id"]}
    rerun = {**ctx,"operation_id":"retry"}
    monkeypatch.setattr(observer, "_read_browser", no_frame)
    with pytest.raises(ValueError, match="未确认"):
        observer.run_browser_display(rerun, "TC-1", BROWSER_ACTION["id"])
    latest = current(ctx, case, [first], ["observe","retry"])
    if os.getenv("CIRVEN_EXPECT_STALE_BROWSER"):
        assert latest == {first["id"]}
        assert not stage_workspace.operation_receipts(rerun)
        return
    assert latest == set()
    [pending] = stage_workspace.operation_receipts(rerun)
    assert pending["status"] == "unconfirmed" and pending["exit_code"] is None
    assert current(ctx, case, [first,pending], ["observe","retry"]) == {pending["id"]}
    monkeypatch.setattr(observer, "_read_browser", lambda *_: PROOF)
    third = observer.run_browser_display({**ctx,"operation_id":"recover"}, "TC-1", BROWSER_ACTION["id"])
    assert current(ctx, case, [first,pending,third], ["observe","retry","recover"]) == {third["id"]}


def test_late_success_of_earlier_dispatch_cannot_lift_pending_rerun(tmp_path, monkeypatch):
    from packages.dynamic_workflow import stage_browser_observation as observer, stage_workspace

    ctx, case = browser_context(tmp_path,'<main data-cirven-page="status"><p>READY</p></main>')
    started, release = Event(), Event()

    def first_waits(*_):
        started.set()
        assert release.wait(8)
        return PROOF

    monkeypatch.setattr(observer, "_read_browser", first_waits)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(observer.run_browser_display, ctx, "TC-1", BROWSER_ACTION["id"])
        try:
            assert started.wait(8)
            monkeypatch.setattr(observer, "_read_browser", no_frame)
            with pytest.raises(ValueError, match="未确认"):
                observer.run_browser_display(ctx, "TC-1", BROWSER_ACTION["id"])
        finally:
            release.set()
        first = running.result(8)
    assert first["status"] == "passed"
    [older, pending] = stage_workspace.operation_receipts(ctx)
    assert older == first and pending["status"]=="unconfirmed"
    assert current(ctx, case, [first,pending], ["observe"]) == {pending["id"]}
    assert current(ctx, case, [first], ["observe"]) == set()


def test_worker_interruption_leaves_durable_pending_record(tmp_path, monkeypatch):
    from packages.dynamic_workflow import stage_browser_observation as observer, stage_workspace

    ctx, case = browser_context(tmp_path,'<main data-cirven-page="status"><p>READY</p></main>')

    def interrupted(*_):
        [pending] = stage_workspace.operation_receipts(ctx, read_only=True)
        assert pending["status"] == "unconfirmed"
        raise SystemExit()

    monkeypatch.setattr(observer, "_read_browser", interrupted)
    with pytest.raises(SystemExit):
        observer.run_browser_display(ctx, "TC-1", BROWSER_ACTION["id"])
    [pending] = stage_workspace.operation_receipts(ctx, read_only=True)
    assert current(ctx, case, [pending], ["observe"]) == {pending["id"]}
    assert pending["exit_code"] is None and "browser_observation" not in pending
