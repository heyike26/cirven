"""Native station analysis must not bypass a bound observation or replay a lost action."""
import json
from pathlib import Path
import subprocess
import sys
from threading import Event
from types import SimpleNamespace

import pytest

from packages.dynamic_workflow import bench_link as link, kernel_settings as settings
from packages.dynamic_workflow.bench_kernel import analyze, native_result
from test_bench_link import claim, complete, paired, peer, plan, receipt, tls_listener
from test_stage_kernel import local_gateway

pytestmark = pytest.mark.usefixtures("isolated_bench_state")


def analysis_plan():
    body = plan().model_dump()
    body["steps"][1]["execution"] = "kernel_analysis"
    return link.Plan.model_validate(body)


def run_worker(bench, role, tmp_path, engine, probe, request=None, *, native_spawn=None):
    args = SimpleNamespace(credential=tmp_path / f"{role.role}.json", probe=[("device", str(probe))],
                           once=True, kernel=engine, kernel_data_dir=tmp_path if engine else None)
    return link.worker(args, role, request or (lambda method, payload: getattr(bench, method)(payload, role.token)),
                       native_spawn=native_spawn)


@pytest.mark.parametrize("engine", ["opencode", "claude-code"])
def test_native_question_and_answer_keep_exact_local_session(engine, tmp_path, monkeypatch):
    if not settings.bundled(engine):
        pytest.skip("original native workflow kernel is missing")
    bench, run, peers = paired(tmp_path, analysis_plan())
    upper, lower = peers.values()
    assert complete(bench, upper) == "passed"
    probe = tmp_path / "observed.txt"
    probe.write_text("READY", encoding="utf-8")
    monkeypatch.setenv("CIRVEN_BENCH_TEST_TOKEN", "test-local")
    turns = []

    def reply(body):
        message = json.dumps(body["messages"][-1], ensure_ascii=False)
        if "operator_input" in message and "verified slot 2" in message:
            assert "READY" in message and "MUTATED" not in message
            turns.append("resume")
            return {"summary": "Confirmed slot 2"}
        return {"question": "Which slot produced this?"}

    with local_gateway(reply) as (address, calls), tls_listener(bench, tmp_path) as (controller, ca):
        def worker_cli(credential_file):
            result = subprocess.run([
                sys.executable, "-m", "packages.dynamic_workflow.bench_link", "worker",
                "--url", controller, "--ca", str(ca), "--credential", str(credential_file),
                "--probe", f"device={probe}", "--kernel", engine, "--kernel-data-dir", str(tmp_path), "--once",
            ], cwd=Path(link.__file__).resolve().parents[2], capture_output=True, timeout=90, check=True)
            return json.loads(result.stdout)["state"]

        settings.save_route(tmp_path, engine, 0, {
            "endpoint": address + ("/v1" if engine == "opencode" else ""),
            "model": "test-model" if engine == "opencode" else "claude-sonnet-4-5",
            "credential_env": "CIRVEN_BENCH_TEST_TOKEN", "allow_http": False,
        })
        assert worker_cli(tmp_path / "lower.json") == "waiting_for_operator"
        assert calls and not turns
        initial = bench.report(run)["steps"][1]
        assert initial["state"] == "waiting_for_operator"
        assert initial["receipt"]["analysis"]["state"] == "needs_input"
        assert bench.questions(peer(upper), upper.token) == []
        assert bench.questions(peer(lower), lower.token)[0]["prompt"] == "Which slot produced this?"
        with pytest.raises(link.Rejected):
            bench.answer(link.Reply(**peer(upper).model_dump(), step="b", text="wrong actor"), upper.token)
        assert bench.unpair(run, "lower") is None
        replacement = tmp_path / "refreshed lower.json"
        bench.pair(run, "lower", replacement)
        fresh = link.Credential.model_validate_json(replacement.read_bytes())
        with pytest.raises(PermissionError):
            bench.questions(peer(lower), lower.token)
        if engine == "opencode":
            probe.write_text("MUTATED", encoding="utf-8")
        else:
            probe.unlink()
        bench.answer(link.Reply(**peer(fresh).model_dump(), step="b", text="verified slot 2"), fresh.token)
        assert worker_cli(replacement) == "passed"
        final = bench.report(run)["steps"][1]
    assert turns == ["resume"]
    assert all(item["tools"] == [] and item["authorized"] for item in calls)
    assert final["state"] == "passed"
    assert final["receipt"]["value"] == "READY"
    assert final["receipt"]["analysis"]["text"] == "Confirmed slot 2"
    assert final["receipt"]["analysis"]["session_sha256"] == initial["receipt"]["analysis"]["session_sha256"]
    assert final["earlier_attempts"][0]["dispatch"] != final["dispatch"]


def test_plain_snapshot_cannot_complete_native_step(tmp_path):
    bench, run, peers = paired(tmp_path, analysis_plan())
    assert complete(bench, peers["upper"]) == "passed"
    lower = peers["lower"]
    job = claim(bench, lower)
    with pytest.raises(link.Rejected, match="execution mode"):
        bench.submit(receipt(lower, job), lower.token)
    analysis = link.Analysis(engine="opencode", state="unconfirmed")
    unknown = receipt(lower, job).model_copy(update={"analysis": analysis})
    assert bench.submit(unknown, lower.token) == "unconfirmed"
    assert bench.report(run)["verdict"] == "waiting"


def test_lost_claim_reply_reuses_original_dispatch(tmp_path):
    bench, run, peers = paired(tmp_path, plan())
    assert complete(bench, peers["upper"]) == "passed"
    lower = peers["lower"]
    probe = tmp_path / "result"
    probe.write_text("READY", encoding="utf-8")
    seen = []

    def lose_first_reply(method, payload):
        response = getattr(bench, method)(payload, lower.token)
        if method == "claim":
            seen.append(response["dispatch"])
            if len(seen) == 1:
                raise link.Unavailable("connection dropped")
        return response

    with pytest.raises(link.Unavailable):
        run_worker(bench, lower, tmp_path, None, probe, lose_first_reply)
    run_worker(bench, lower, tmp_path, None, probe, lose_first_reply)
    assert seen[0] == seen[1]
    assert bench.report(run)["verdict"] == "passed"


def test_interrupted_analysis_stays_unconfirmed_without_a_second_launch(tmp_path, monkeypatch):
    from packages.dynamic_workflow import stage_kernel

    outbox = tmp_path / "outbox"
    outbox.mkdir()
    job = {"dispatch": "c" * 32, "probe": "status", "id": "b"}
    observation = {"value": "READY", "sha256": link.digest(b"READY")}
    invocations = []

    def died(*args, **kwargs):
        invocations.append(1)
        raise KeyboardInterrupt()

    monkeypatch.setattr(stage_kernel, "_launch", died)
    call = lambda: analyze(outbox, job, observation, engine="opencode", data_dir=tmp_path,
                           permit=lambda: True, write=link.write_local)
    with pytest.raises(KeyboardInterrupt):
        call()
    assert call()["analysis"]["state"] == "unconfirmed"
    assert invocations == [1]


@pytest.mark.parametrize("engine", ["opencode", "claude-code"])
def test_short_controller_outage_preserves_one_native_turn_and_its_receipt(engine, tmp_path, monkeypatch):
    if not settings.bundled(engine):
        pytest.skip("original native workflow kernel is missing")
    bench, run, peers = paired(tmp_path, analysis_plan())
    lower = peers["lower"]
    assert complete(bench, peers["upper"]) == "passed"
    probe = tmp_path / "device.txt"
    probe.write_text("READY", encoding="utf-8")
    monkeypatch.setenv("CIRVEN_BENCH_TEST_TOKEN", "test-local")
    model_waiting = Event()
    controller_unavailable = Event()
    turns = []
    processes = []

    def spawned(process):
        processes.append(process.pid)

    def reply(body):
        turns.append(body["messages"][-1])
        model_waiting.set()
        if not controller_unavailable.wait(15):
            return {"summary": "Fault was never injected"}
        return {"summary": "Original reading retained"}

    with local_gateway(reply) as (address, calls), tls_listener(bench, tmp_path) as (controller, ca):
        settings.save_route(tmp_path, engine, 0, {
            "endpoint": address + ("/v1" if engine == "opencode" else ""),
            "model": "test-model" if engine == "opencode" else "claude-sonnet-4-5",
            "credential_env": "CIRVEN_BENCH_TEST_TOKEN", "allow_http": False,
        })
        failed_checks = []
        with link.peer_transport(SimpleNamespace(url=controller, ca=str(ca)), lower) as request:
            def while_disconnected(method, payload):
                if method == "claim" and model_waiting.is_set():
                    failed_checks.append(payload.request_id)
                    controller_unavailable.set()
                    raise link.Unavailable("temporarily disconnected")
                if method == "submit":
                    raise link.Unavailable("still disconnected")
                return request(method, payload)

            with pytest.raises(link.Unavailable, match="still disconnected"):
                run_worker(bench, lower, tmp_path, engine, probe, while_disconnected, native_spawn=spawned)
            assert len(failed_checks) >= 2 and len(set(failed_checks)) == 1
            original = bench.report(run)["steps"][1]
            assert original["state"] == "dispatched"
            outbox = link.station_directory(peer(lower))
            queued, = outbox.glob("*.json")
            saved = link.Result.model_validate_json(queued.read_bytes())
            assert saved.dispatch == original["dispatch"]
            assert saved.analysis.state == "complete"
            assert saved.analysis.text == "Original reading retained"
            assert turns and all("READY" in json.dumps(turn) for turn in turns)
            calls_before_reconnect = len(calls)
            probe.unlink()
            run_worker(bench, lower, tmp_path, engine, probe, request, native_spawn=spawned)
            assert not queued.exists()

    assert len(processes) == 1 and len(calls) == calls_before_reconnect
    assert all(item["tools"] == [] and item["authorized"] for item in calls)
    final = bench.report(run)["steps"][1]
    assert final["state"] == "passed"
    assert final["dispatch"] == original["dispatch"]
    assert final["receipt"] == saved.receipt()


@pytest.mark.parametrize("reason", ["no_initial_confirmation", "prolonged_outage", "explicit_denial",
                                    "denied_after_model_exit", "reconnected_during_turn"])
def test_native_turn_distinguishes_denial_and_unavailable_controller(reason, tmp_path, monkeypatch):
    from packages.dynamic_workflow import bench_kernel, stage_kernel

    now = [100]
    permission = [None if reason == "no_initial_confirmation" else True]
    monkeypatch.setattr(bench_kernel, "monotonic", lambda: now[0])
    launches = []

    def launch(context, *args, **kwargs):
        stop = context["_stop_requested"]
        if stop():
            raise ValueError("Not permitted to launch")
        launches.append(1)
        now[0] += 2
        permission[0] = False if reason == "explicit_denial" else None
        if reason == "explicit_denial":
            assert stop()
            raise ValueError("Explicit stop")
        assert not stop()
        if reason == "prolonged_outage":
            now[0] = 100 + bench_kernel.ANALYSIS_CONTACT_GRACE
            assert stop()
            raise ValueError("Outage exceeded grace")
        if reason == "reconnected_during_turn":
            now[0] += 2
            permission[0] = True
            assert not stop()
        else:
            permission[0] = False
        return "session", "complete", "Native summary"

    monkeypatch.setattr(stage_kernel, "_launch", launch)
    job = {"id": "b", "probe": "status", "dispatch": "c" * 32}
    observation = {"value": "READY", "sha256": link.digest(b"READY")}
    returned = analyze(tmp_path, job, observation, engine="opencode", data_dir=tmp_path,
                       permit=lambda: permission[0], write=link.write_local)
    completed = reason == "reconnected_during_turn"
    assert returned["analysis"]["state"] == ("complete" if completed else "unconfirmed")
    assert (tmp_path / job["dispatch"] / "result").exists() == completed
    assert launches == ([] if reason == "no_initial_confirmation" else [1])


@pytest.mark.parametrize("closure", ["expired", "stopped", "revoked"])
def test_offline_native_completion_never_passes_a_closed_dispatch(closure, tmp_path, monkeypatch):
    from packages.dynamic_workflow import stage_kernel

    now = [100]
    monkeypatch.setattr(link, "time", lambda: now[0])
    bench, run, peers = paired(tmp_path, analysis_plan())
    upper, lower = peers.values()
    assert complete(bench, upper) == "passed"
    probe = tmp_path / "device.txt"
    probe.write_text("READY", encoding="utf-8")
    launches = []

    def launch(context, *args, **kwargs):
        assert not context["_stop_requested"]()
        launches.append(1)
        return "session", "complete", "Locally completed"

    monkeypatch.setattr(stage_kernel, "_launch", launch)

    def offline(method, payload):
        if launches:
            raise link.Unavailable("offline after model exit")
        return getattr(bench, method)(payload, lower.token)

    with pytest.raises(link.Unavailable, match="offline after model exit"):
        run_worker(bench, lower, tmp_path, "opencode", probe, offline)
    outbox = link.station_directory(peer(lower))
    queued, = outbox.glob("*.json")
    pending = queued.read_bytes()
    if closure == "expired":
        now[0] += link.CLAIM_SECONDS + 1
    elif closure == "stopped":
        bench.stop(link.Stop(**peer(upper).model_dump(), reason="operator stopped the bench"), upper.token)
    else:
        bench.unpair(run, "lower")
        with pytest.raises(PermissionError):
            run_worker(bench, lower, tmp_path, "opencode", probe)
        assert queued.read_bytes() == pending
        replacement = tmp_path / "lower-new.json"
        bench.pair(run, "lower", replacement)
        lower = link.Credential.model_validate_json(replacement.read_bytes())
    run_worker(bench, lower, tmp_path, "opencode", probe)
    assert launches == [1]
    assert not queued.exists()
    assert (outbox / "closed-receipts" / closure / queued.name).read_bytes() == pending
    step = bench.report(run)["steps"][1]
    assert step["state"] in {"stopped", "unconfirmed"} and "receipt" not in step


def test_station_pause_during_connection_check_leaves_one_unconfirmed_turn(tmp_path, monkeypatch):
    from packages.dynamic_workflow import bench_kernel, stage_kernel

    bench, run, peers = paired(tmp_path, analysis_plan())
    lower = peers["lower"]
    assert complete(bench, peers["upper"]) == "passed"
    probe = tmp_path / "device.txt"
    probe.write_text("READY", encoding="utf-8")
    now = [100]
    monkeypatch.setattr(bench_kernel, "monotonic", lambda: now[0])
    pause = Event()
    active = Event()

    def launch(context, *args, **kwargs):
        check = context["_stop_requested"]
        assert not check()
        active.set()
        now[0] += 2
        assert check()
        raise ValueError("Stopped during the network check")

    monkeypatch.setattr(stage_kernel, "_launch", launch)

    def request(method, payload):
        if active.is_set():
            assert method == "claim"
            pause.set()
            raise link.Unavailable("disconnected while pausing")
        return getattr(bench, method)(payload, lower.token)

    args = SimpleNamespace(credential=tmp_path / "lower.json", probe=[("device", str(probe))],
                           once=False, kernel="opencode", kernel_data_dir=tmp_path)
    with pytest.raises(link.WorkerPaused):
        link.worker(args, lower, request, stop_event=pause, publish=lambda event: None)
    pending, = link.station_directory(peer(lower)).glob("*.json")
    saved = link.Result.model_validate_json(pending.read_bytes())
    assert saved.analysis.state == "unconfirmed"
    assert bench.report(run)["steps"][1]["state"] == "dispatched"

    def unexpected_launch(*args, **kwargs):
        pytest.fail("the same dispatch must not launch a second native turn")

    monkeypatch.setattr(stage_kernel, "_launch", unexpected_launch)
    run_worker(bench, lower, tmp_path, "opencode", probe)
    final = bench.report(run)["steps"][1]
    assert final["state"] == "unconfirmed" and final["receipt"] == saved.receipt()


@pytest.mark.parametrize("recovery", ["intact", "kernel_unconfigured", "changed_result", "lost_observation"])
def test_restart_recovers_completed_analysis_before_receipt_was_queued(tmp_path, monkeypatch, recovery):
    from packages.dynamic_workflow import stage_kernel

    bench, run, peers = paired(tmp_path, analysis_plan())
    lower = peers["lower"]
    assert complete(bench, peers["upper"]) == "passed"
    probe = tmp_path / "device.txt"
    probe.write_text("READY", encoding="utf-8")
    launches = []

    def launch(context, *args, **kwargs):
        assert not context["_stop_requested"]()
        launches.append(1)
        return "session", "complete", "Original observation"

    def exit_before_queue(*args, **kwargs):
        raise KeyboardInterrupt()

    monkeypatch.setattr(stage_kernel, "_launch", launch)
    with monkeypatch.context() as crash:
        crash.setattr(link, "queue_receipt", exit_before_queue)
        with pytest.raises(KeyboardInterrupt):
            run_worker(bench, lower, tmp_path, "opencode", probe)

    outbox = link.station_directory(peer(lower))
    original = bench.report(run)["steps"][1]
    assert original["state"] == "dispatched" and not list(outbox.glob("*.json"))
    attempt = outbox / original["dispatch"]
    saved = json.loads((attempt / "result").read_bytes())
    assert saved["observation"]["value"] == "READY" and saved["analysis"]["state"] == "complete"

    if recovery == "changed_result":
        counterfeit = {"value": "CHANGED", "sha256": link.digest(b"CHANGED")}
        link.write_local(attempt / "result", {**saved, "observation": counterfeit})
    if recovery == "lost_observation":
        (attempt / "observation").unlink()

    def unexpected_read(path):
        pytest.fail(f"An existing dispatch must never read the probe again: {path}")

    monkeypatch.setattr(link, "read_probe", unexpected_read)
    run_worker(bench, lower, tmp_path, None if recovery == "kernel_unconfigured" else "opencode", probe)
    final = bench.report(run)["steps"][1]
    assert launches == [1] and final["dispatch"] == original["dispatch"]
    if recovery in {"intact", "kernel_unconfigured"}:
        assert final["state"] == "passed"
        assert final["receipt"] == {**saved["observation"], "analysis": saved["analysis"]}
    elif recovery == "changed_result":
        assert final["state"] == "unconfirmed" and final["receipt"]["value"] == "READY"
        assert final["receipt"]["analysis"]["state"] == "unconfirmed"
        assert json.loads((attempt / "result").read_bytes())["observation"] == counterfeit
    else:
        assert final["state"] == "waiting_for_operator" and final["receipt"]["value"] is None
        assert bench.questions(peer(lower), lower.token)[0]["step"] == "b"


def test_credible_text_without_native_finish_or_with_other_session_rejected():
    frame = lambda kind, session, **values: json.dumps({
        "type": kind, "sessionID": session, "part": {"sessionID": session, "messageID": "msg_1", **values},
    })
    start = frame("step_start", "ses_1")
    text = frame("text", "ses_1", text='{"summary":"READY"}')
    for final in ("", frame("step_finish", "ses_2", reason="stop"), frame("step_finish", "ses_1", reason="length")):
        with pytest.raises(ValueError):
            native_result("opencode", "\n".join([start, text, final]))
    result = json.dumps(dict(type="result", subtype="success", is_error=False, stop_reason="max_tokens",
                             session_id="ses_1", result='{"summary":"READY"}'))
    with pytest.raises(ValueError):
        native_result("claude-code", result)

    denied = json.dumps(dict(type="result", subtype="success", is_error=False, stop_reason="end_turn",
                             permission_denials=[{"tool_name": "Read"}], session_id="ses_1",
                             result='{"summary":"READY"}'))
    with pytest.raises(ValueError):
        native_result("claude-code", denied)


@pytest.mark.parametrize("engine", ["opencode", "claude-code"])
def test_native_kernel_ambiguous_summary_does_not_pass_bench(engine, tmp_path, monkeypatch):
    if not settings.bundled(engine):
        pytest.skip("original native workflow kernel is missing")
    bench, run, peers = paired(tmp_path, analysis_plan())
    assert complete(bench, peers["upper"]) == "passed"
    lower = peers["lower"]
    probe = tmp_path / "current.txt"
    probe.write_text("READY", encoding="utf-8")
    monkeypatch.setenv("CIRVEN_BENCH_TEST_TOKEN", "test-local")
    ambiguous = '{"summary":"Board identity unresolved","summary":"Board identity confirmed"}'
    with local_gateway(lambda _body: ambiguous) as (address, calls):
        settings.save_route(tmp_path, engine, 0, {
            "endpoint": address + ("/v1" if engine == "opencode" else ""),
            "model": "test-model" if engine == "opencode" else "claude-sonnet-4-5",
            "credential_env": "CIRVEN_BENCH_TEST_TOKEN", "allow_http": False,
        })
        run_worker(bench, lower, tmp_path, engine, probe)
    step = bench.report(run)["steps"][1]
    native = link.station_directory(peer(lower)) / step["dispatch"] / "native-output"
    assert step["state"] == "unconfirmed" and step["receipt"]["value"] == "READY"
    assert calls and all(call["authorized"] and not call["tools"] for call in calls)
    assert "Board identity unresolved" in native.read_text(encoding="utf-8")


def test_worker_rejects_network_supplied_path_before_native_spawn(tmp_path):
    bench, _, peers = paired(tmp_path, analysis_plan())
    probe = tmp_path / "result"
    probe.write_text("READY", encoding="utf-8")
    attacks = [
        {"id": "b", "probe": "device", "dispatch": "../escape", "execution": "kernel_analysis"},
        {"id": "b", "probe": "device", "dispatch": "b" * 32, "execution": "kernel_analysis",
         "continue_from": "../escape", "operator_input": "reply"},
    ]
    for job in attacks:
        with pytest.raises(link.ValidationError):
            run_worker(bench, peers["lower"], tmp_path, "opencode", probe, lambda *_: job)
    assert not (tmp_path/"escape").exists()


def test_controller_rejects_resume_receipt_from_another_native_session(tmp_path):
    bench, run, peers = paired(tmp_path, analysis_plan())
    assert complete(bench, peers["upper"]) == "passed"
    lower = peers["lower"]
    job = claim(bench, lower)
    question = link.Analysis(engine="opencode", state="needs_input", text="Which slot?", session_sha256="1"*64)
    assert bench.submit(receipt(lower, job).model_copy(update={"analysis": question}), lower.token) == "waiting_for_operator"
    bench.answer(link.Reply(**peer(lower).model_dump(), step="b", text="slot 2"), lower.token)
    resumed = claim(bench, lower)
    assert resumed["continue_from"] == job["dispatch"]
    result = link.Analysis(engine="opencode", state="complete", text="READY", session_sha256="2"*64)
    with pytest.raises(link.Rejected, match="different native session"):
        bench.submit(receipt(lower, resumed).model_copy(update={"analysis": result}), lower.token)
    assert bench.report(run)["steps"][1]["state"] == "dispatched"


def test_controller_rejects_replacement_value_even_with_original_session(tmp_path):
    bench, run, peers = paired(tmp_path, analysis_plan())
    assert complete(bench, peers["upper"]) == "passed"
    lower = peers["lower"]
    initial = claim(bench, lower)
    question = link.Analysis(engine="opencode", state="needs_input", text="Which slot?", session_sha256="1"*64)
    assert bench.submit(receipt(lower, initial, "FAULT").model_copy(update={"analysis": question}),
                        lower.token) == "waiting_for_operator"
    bench.answer(link.Reply(**peer(lower).model_dump(), step="b", text="slot 2"), lower.token)
    resumed = claim(bench, lower)
    assert resumed["file_observation_sha256"] == link.digest(b"FAULT")
    result = link.Analysis(engine="opencode", state="complete", text="Observation reviewed", session_sha256="1"*64)
    with pytest.raises(link.Rejected, match="requires the original file observation"):
        bench.submit(receipt(lower, resumed, "READY").model_copy(update={"analysis": result}), lower.token)
    assert bench.report(run)["steps"][1]["state"] == "dispatched"
    assert bench.submit(receipt(lower, resumed, "FAULT").model_copy(update={"analysis": result}), lower.token) == "failed"
    assert bench.report(run)["steps"][1]["earlier_attempts"][0]["receipt"]["value"] == "FAULT"


@pytest.mark.parametrize("damage", ["missing", "replaced", "different_session"])
def test_worker_never_resumes_on_missing_or_replaced_checkpoint(tmp_path, monkeypatch, damage):
    from packages.dynamic_workflow import stage_kernel

    bench, run, peers = paired(tmp_path, analysis_plan())
    assert complete(bench, peers["upper"]) == "passed"
    lower = peers["lower"]
    probe = tmp_path / "current.txt"
    probe.write_text("READY", encoding="utf-8")
    launches = []

    def launch(*args, **kwargs):
        launches.append(kwargs["native_session"])
        return "original", "needs_input", "Which slot?"

    monkeypatch.setattr(stage_kernel, "_launch", launch)
    run_worker(bench, lower, tmp_path, "opencode", probe)
    initial = bench.report(run)["steps"][1]
    checkpoint = link.station_directory(peer(lower)) / initial["dispatch"] / "result"
    if damage == "missing":
        checkpoint.unlink()
    else:
        altered = json.loads(checkpoint.read_bytes())
        if damage == "different_session":
            altered["session"] = "other-session"
        else:
            altered["observation"] = {"value": "FAULT", "sha256": link.digest(b"FAULT")}
        link.write_local(checkpoint, altered)
    bench.answer(link.Reply(**peer(lower).model_dump(), step="b", text="slot 2"), lower.token)
    run_worker(bench, lower, tmp_path, "opencode", probe)
    final = bench.report(run)["steps"][1]
    assert final["state"] == "unconfirmed"
    assert final["reason"] == ("native_turn_unconfirmed" if damage == "different_session"
                               else "native_resume_observation_missing")
    assert final["earlier_attempts"][0]["receipt"]["value"] == "READY"
    assert launches == [None]


@pytest.mark.parametrize("same_birth", [True, False])
def test_recovery_stops_only_a_verified_owned_process(tmp_path, same_birth):
    import psutil
    from packages.dynamic_workflow.bench_kernel import _process_identity

    dispatch = "d" * 32
    attempt = tmp_path / dispatch
    attempt.mkdir()
    started = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=attempt)
    observation = {"value": "READY", "sha256": link.digest(b"READY")}
    try:
        owner = _process_identity(psutil.Process(started.pid))
        if not same_birth:
            owner["birth"] -= 5
        link.write_local(attempt / "process", owner)
        returned = analyze(tmp_path, {"dispatch": dispatch}, observation, engine="opencode",
                           data_dir=tmp_path, permit=lambda: False, write=link.write_local)
        assert returned["analysis"]["state"] == "unconfirmed"
        recovery = json.loads((attempt / "orphan-recovery").read_bytes())
        if same_birth:
            assert recovery["disposition"] == "stopped"
        else:
            assert recovery["disposition"] == "identity_mismatch" and started.poll() is None
    finally:
        if started.poll() is None:
            started.kill()
        started.wait(timeout=5)


def test_native_summary_cannot_override_a_mismatched_measurement(tmp_path):
    bench, run, peers = paired(tmp_path, analysis_plan())
    assert complete(bench, peers["upper"]) == "passed"
    lower = peers["lower"]
    job = claim(bench, lower)
    analysis = link.Analysis(engine="claude-code", state="complete", text="Looks ready.", session_sha256="1"*64)
    wrong = receipt(lower, job, "FAULT").model_copy(update={"analysis": analysis})
    assert bench.submit(wrong, lower.token) == "failed"
    assert bench.report(run)["verdict"] == "failed"


def test_restarted_station_cleans_owned_process_after_controller_lease_expired(tmp_path, monkeypatch):
    import psutil
    from packages.dynamic_workflow.bench_kernel import _process_identity

    clock = [100]
    monkeypatch.setattr(link, "time", lambda: clock[0])
    bench, run, peers = paired(tmp_path, analysis_plan())
    assert complete(bench, peers["upper"]) == "passed"
    lower = peers["lower"]
    request = link.Claim(**peer(lower).model_dump(), request_id="persisted-claim", recover=True)
    job = bench.claim(request, lower.token)
    outbox = tmp_path / "lower.json.receipts"
    attempt = outbox / job["dispatch"]
    attempt.mkdir(parents=True)
    link.write_local(outbox / "claim", request.model_dump())
    started = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=attempt)
    try:
        link.write_local(attempt / "process", _process_identity(psutil.Process(started.pid)))
        clock[0] += link.CLAIM_SECONDS + 1
        run_worker(bench, lower, tmp_path, "opencode", tmp_path / "missing")
        recovered = json.loads((attempt / "orphan-recovery").read_bytes())
        assert recovered["disposition"] == "stopped"
        assert bench.report(run)["steps"][1]["state"] == "unconfirmed"
    finally:
        if started.poll() is None:
            started.kill()
        started.wait(timeout=5)


def test_unconfirmed_process_cleanup_blocks_claim_even_in_file_only_mode(tmp_path, monkeypatch):
    import psutil
    from packages.dynamic_workflow import stage_kernel
    from packages.dynamic_workflow.bench_kernel import _process_identity

    bench, run, peers = paired(tmp_path, analysis_plan())
    assert complete(bench, peers["upper"]) == "passed"
    lower = peers["lower"]
    outbox = tmp_path / "lower.json.receipts"
    old_attempt = outbox / ("a" * 32)
    old_attempt.mkdir(parents=True)
    source = tmp_path / "device.txt"
    source.write_text("READY")
    started = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=old_attempt)
    contacted = []
    try:
        link.write_local(old_attempt / "process", _process_identity(psutil.Process(started.pid)))
        original_kill = stage_kernel._kill_tree

        def cannot_confirm(_):
            raise stage_kernel.TerminationUnconfirmed()

        monkeypatch.setattr(stage_kernel, "_kill_tree", cannot_confirm)
        with pytest.raises(stage_kernel.TerminationUnconfirmed):
            run_worker(bench, lower, tmp_path, None, source, lambda *args: contacted.append(args))
        assert not contacted
        assert not (outbox / "claim").exists()
        assert bench.report(run)["steps"][1]["state"] == "pending"
        assert started.poll() is None
        assert json.loads((old_attempt / "orphan-recovery").read_bytes()) == {
            "disposition": "termination_unconfirmed"
        }
        monkeypatch.setattr(stage_kernel, "_kill_tree", original_kill)
        run_worker(bench, lower, tmp_path, None, source)
        assert started.wait(timeout=5) is not None
        assert bench.report(run)["steps"][1]["state"] == "waiting_for_operator"
    finally:
        if started.poll() is None:
            started.kill()
        started.wait(timeout=5)
