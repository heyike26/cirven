"""Exercise local desktop ownership against real bench HTTPS and the kernel runner."""
from threading import Event
import json
import ssl
from time import monotonic, sleep
from uuid import uuid4

import pytest

from packages.dynamic_workflow import bench_link as link, kernel_settings
from test_bench_kernel import analysis_plan
from test_bench_link import complete, paired, plan, tls_listener
from test_stage_kernel import local_gateway
from test_stage_workflow_runs import ok

pytestmark = pytest.mark.usefixtures("isolated_bench_state")


def connect(client, origin, cert, worker_credential):
    station = ok(client.post("/api/workflow-station", json={
        "origin": origin, "ca": cert.read_text(), "credential": worker_credential.model_dump(),
    }))
    return f"/api/workflow-station/{station['id']}"


def start_from(worker, file, *, kernel=None):
    return {"owner": worker["owner"], "operation_id": uuid4().hex,
            "expected_operation_id": worker["operation_id"], "kernel": kernel,
            "probes": [{"probe": "device", "file": str(file)}]}


def await_state(client, worker, state, seconds=18):
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        result = ok(client.get(worker))
        if result["state"] == state:
            return result
        if result["state"] == "failed":
            pytest.fail(f"station worker failed: {result['error']}")
        sleep(.08)
    pytest.fail(f"station expected {state}; last state was {result['state']}")


def pause(client, worker, body):
    identity = {key: body[key] for key in ("owner", "operation_id")}
    return ok(client.post(worker + "/pause", json=identity))


def request_stop(origin, ca, upper):
    with link.station_transport(origin, ssl.create_default_context(cafile=str(ca)), upper) as request:
        return request("stop", link.Stop(run=upper.run, role="upper", reason="Test operator requested stop"))


def station_task(client, operation_id, status, seconds=8):
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        snapshot = ok(client.get("/api/supervisor"))
        matches = [row for row in snapshot["tasks"] if row["key"]["kind"] == "station_worker"
                   and row["key"]["operation_id"] == operation_id]
        if len(matches) == 1 and matches[0]["source_status"] == status:
            return matches[0], snapshot
        sleep(.08)
    pytest.fail(f"station supervision did not observe {status} automatically")


def test_supervisor_observes_the_original_station_lifecycle(client, tmp_path, monkeypatch):
    bench, run, subjects = paired(tmp_path, plan())
    probe = tmp_path / "private-probe.txt"
    probe.write_text("READY")
    acquired, release = Event(), Event()
    read_probe = link.read_probe

    def held_probe(path):
        acquired.set()
        assert release.wait(12)
        return read_probe(path)

    monkeypatch.setattr(link, "read_probe", held_probe)
    with tls_listener(bench, tmp_path) as (origin, ca):
        address = connect(client, origin, ca, subjects["lower"]) + "/worker"
        initial = start_from(ok(client.get(address)), probe)
        operation = initial["operation_id"]
        ok(client.post(address + "/start", json=initial))
        pending, _ = station_task(client, operation, "STATION_WAITING_FOR_DISPATCH")
        assert pending["classification"] == "RUNNING" and pending["wait_reason"] is None
        pause(client, address, initial)
        paused = await_state(client, address, "paused")
        first, _ = station_task(client, operation, "STATION_PAUSED")
        assert first["key"] == pending["key"] and first["classification"] == "CANCELLED"

        new = start_from(paused, probe)
        next_operation = new["operation_id"]
        ok(client.post(address + "/start", json=new))
        station_task(client, next_operation, "STATION_WAITING_FOR_DISPATCH")
        try:
            assert complete(bench, subjects["upper"]) == "passed"
            assert acquired.wait(8)
            observed, snapshot = station_task(client, next_operation, "STATION_RUNNING")
            assert observed["key"]["object_id"] == first["key"]["object_id"]
            assert observed["key"]["generation"] != first["key"]["generation"]
            assert snapshot["model_calls"] == 0
            assert str(probe) not in json.dumps(snapshot) and subjects["lower"].token not in json.dumps(snapshot)
            assert origin not in json.dumps(snapshot)
            detail = ok(client.get("/api/supervisor/task-detail",
                                   params={key: value for key, value in observed["key"].items() if value is not None}))
            assert detail["key"] == observed["key"] and detail["execution_authorized"] is False
            assert detail["text_coverage"] == "LOCAL_STATION_LIFECYCLE_ONLY" and detail["answer_text"] == ""
        finally:
            release.set()
        await_state(client, address, "finished")
        finished, _ = station_task(client, next_operation, "STATION_FINISHED")
        assert finished["key"] == observed["key"] and finished["validation_status"] == "NOT_OBSERVED"
        assert bench.report(run)["verdict"] == "passed"


def test_desktop_station_start_pause_restart_and_shutdown(client, tmp_path):
    bench, run, subjects = paired(tmp_path, plan())
    observed = tmp_path / "observation.txt"
    observed.write_text("READY")
    with tls_listener(bench, tmp_path) as (origin, ca):
        station = connect(client, origin, ca, subjects["lower"])
        worker = station + "/worker"
        idle = ok(client.get(worker))
        initial = start_from(idle, observed)
        denied = {**initial, "probes": [{"probe": "device", "file": "relative.txt"}]}
        assert client.post(worker + "/start", json=denied).status_code == 422
        assert client.post(worker + "/start", json={**initial, "owner": "0" * 32}).status_code == 409
        assert ok(client.post(worker + "/start", json=initial))["operation_id"] == initial["operation_id"]
        active = await_state(client, worker, "running")
        assert ok(client.post(worker + "/start", json=initial))["operation_id"] == active["operation_id"]
        assert client.post(worker + "/start", json={**initial, "kernel": "opencode"}).status_code == 409
        assert client.post(worker + "/start", json=start_from(active, observed)).status_code == 409
        assert client.delete(station).status_code == 409

        requested = pause(client, worker, initial)
        assert requested["state"] in {"pausing", "paused"}
        paused = await_state(client, worker, "paused")
        assert "stop" not in bench.report(run) and bench.report(run)["steps"][1]["state"] == "pending"
        resumed = start_from(paused, observed)
        assert ok(client.post(worker + "/start", json=resumed))["operation_id"] == resumed["operation_id"]
        await_state(client, worker, "running")
        assert client.post(worker + "/pause", json={"owner": initial["owner"],
            "operation_id": initial["operation_id"]}).status_code == 409
        assert complete(bench, subjects["upper"]) == "passed"
        final = await_state(client, worker, "finished")
        assert final["last_event"] == {"step": "b", "state": "passed"}
        assert bench.report(run)["verdict"] == "passed"
        assert "READY" not in str(final)

        other = tmp_path / "second-model"
        other.mkdir()
        other_bench, _, other_peers = paired(other, plan())
        with tls_listener(other_bench, other) as (other_origin, cert):
            other_station = connect(client, other_origin, cert, other_peers["lower"])
            other_worker = other_station + "/worker"
            other_body = start_from(ok(client.get(other_worker)), observed)
            assert client.post(other_worker + "/start", json=other_body).status_code == 200
            await_state(client, other_worker, "running")
            receipt = client.portal.call(client.app.state.owner_shutdown.close)
            item = next(row for row in receipt["outcomes"] if row["owner_kind"] == "WORKFLOW_STATIONS")
            assert item["status"] == "CLOSED" and item["pending_thread_count"] == 0
            assert item["captured_thread_count"] == 2
            assert await_state(client, other_worker, "paused")["operation_id"] == other_body["operation_id"]


@pytest.mark.parametrize("engine", ["opencode", "claude-code"])
@pytest.mark.parametrize("source", ["local_pause", "controller_stop"])
def test_stopping_owned_native_turn_preserves_original_dispatch(client, tmp_path, monkeypatch, engine, source):
    if not kernel_settings.bundled(engine):
        pytest.skip(f"bundled {engine} is unavailable")
    bench, run, subjects = paired(tmp_path, analysis_plan())
    assert complete(bench, subjects["upper"]) == "passed"
    observed = tmp_path / "observation.txt"
    observed.write_text("READY")
    monkeypatch.setenv("CIRVEN_WORKFLOW_KERNEL_TEST_TOKEN", "test-local")
    seen, release = Event(), Event()
    calls = []

    def reply(body):
        if "observation" in str(body.get("messages", [])):
            calls.append(body)
            seen.set()
            release.wait(16)
        return {"summary": "Controlled result"}

    with local_gateway(reply) as (model, _), tls_listener(bench, tmp_path) as (origin, ca):
        kernel_settings.save_route(tmp_path, engine, 0, {
            "endpoint": model + ("/v1" if engine == "opencode" else ""),
            "model": "test-model" if engine == "opencode" else "claude-sonnet-4-5",
            "credential_env": "CIRVEN_WORKFLOW_KERNEL_TEST_TOKEN", "allow_http": False,
        })
        station = connect(client, origin, ca, subjects["lower"])
        worker = station + "/worker"
        initial = start_from(ok(client.get(worker)), observed, kernel=engine)
        try:
            ok(client.post(worker + "/start", json=initial))
            # Allow a cold native process to reach the gateway before testing its pause.
            assert seen.wait(35), "native worker did not reach the controlled model"
            received = bench.report(run)["steps"][1]
            assert received["state"] == "dispatched"
            if source == "controller_stop":
                assert request_stop(origin, ca, subjects["upper"])["role"] == "upper"
                stopped = await_state(client, worker, "stopped")
            else:
                pause(client, worker, initial)
                stopped = await_state(client, worker, "paused")
            processes = client.app.state.workflow_station_workers.owned_processes
            assert len(processes) == 1 and all(process.poll() is not None for process in processes)
            if source == "controller_stop":
                row, _ = station_task(client, initial["operation_id"], "STATION_STOPPED")
                assert row["classification"] == "CANCELLED"
                report = bench.report(run)
                assert report["verdict"] == "stopped"
                step = report["steps"][1]
                assert step["dispatch"] == received["dispatch"] and step["state"] == "unconfirmed"
                assert "receipt" not in step and len(calls) == 1
                assert stopped["last_event"]["state"] == "receipt_archived"
                assert ok(client.post(worker + "/start", json=initial)) == stopped
                return
            assert bench.report(run)["steps"][1] == received
            assert list(link.station_directory(subjects["lower"]).glob("*.json"))
        finally:
            release.set()
        resumed = start_from(stopped, observed, kernel=engine)
        ok(client.post(worker + "/start", json=resumed))
        await_state(client, worker, "finished")
        result = bench.report(run)["steps"][1]
        assert result["dispatch"] == received["dispatch"] and result["state"] == "unconfirmed"
        assert result["receipt"]["analysis"]["state"] == "unconfirmed"


def test_pause_remains_available_when_controller_disappears(client, tmp_path):
    bench, run, subjects = paired(tmp_path, plan())
    probe = tmp_path / "observation.txt"
    probe.write_text("READY")
    with tls_listener(bench, tmp_path) as (origin, ca):
        station = connect(client, origin, ca, subjects["lower"])
        address = station + "/worker"
        start = start_from(ok(client.get(address)), probe)
        ok(client.post(address + "/start", json=start))
        await_state(client, address, "running")
        initial, _ = station_task(client, start["operation_id"], "STATION_WAITING_FOR_DISPATCH")
    assert client.get(station).status_code == 503
    await_state(client, address, "reconnecting")
    reconnecting, _ = station_task(client, start["operation_id"], "STATION_RECONNECTING")
    assert reconnecting["key"] == initial["key"]
    pause(client, address, start)
    await_state(client, address, "paused")
    stopped, final = station_task(client, start["operation_id"], "STATION_PAUSED")
    assert stopped["key"] == initial["key"] and final["model_calls"] == 0
    assert "stop" not in bench.report(run)
    assert client.delete(station).status_code == 200


@pytest.mark.parametrize("when", ["waiting_claim", "waiting_ready", "during_probe"])
def test_controller_stop_retains_the_worker_outcome(client, tmp_path, monkeypatch, when):
    planned = plan().model_dump()
    planned["steps"].append({"id": "c", "role": "lower", "probe": "device", "expected": "READY", "after": ["b"]})
    bench, run, subjects = paired(tmp_path, link.Plan.model_validate(planned))
    probe = tmp_path / "observation.txt"
    probe.write_text("READY")
    acquired, release = Event(), Event()
    reads = []
    read_probe = link.read_probe

    def held_probe(path):
        reads.append(path)
        acquired.set()
        assert release.wait(12)
        return read_probe(path)

    monkeypatch.setattr(link, "read_probe", held_probe)
    if when == "during_probe":
        assert complete(bench, subjects["upper"]) == "passed"
    with tls_listener(bench, tmp_path) as (origin, ca):
        station = connect(client, origin, ca, subjects["lower"])
        address = station + "/worker"
        start = start_from(ok(client.get(address)), probe)
        if when == "waiting_ready":
            start["probes"][0]["resource"] = "station-device"
        ok(client.post(address + "/start", json=start))
        try:
            expected = "STATION_RUNNING" if when == "during_probe" else "STATION_WAITING_FOR_DISPATCH"
            if when == "during_probe":
                assert acquired.wait(8)
            initial, _ = station_task(client, start["operation_id"], expected)
            before = bench.report(run)["steps"][1]
            assert request_stop(origin, ca, subjects["upper"])["role"] == "upper"
        finally:
            release.set()
        observed = await_state(client, address, "stopped", seconds=5)
        terminal, final = station_task(client, start["operation_id"], "STATION_STOPPED")
        assert terminal["key"] == initial["key"] and terminal["classification"] == "CANCELLED"
        assert terminal["validation_status"] == "NOT_OBSERVED" and final["model_calls"] == 0
        assert observed["operation_id"] == start["operation_id"] and observed["error"] is None
        assert ok(client.post(address + "/start", json=start)) == observed
        result = bench.report(run)
        assert result["verdict"] == "stopped" and "dispatch" not in result["steps"][2]
        if when == "during_probe":
            assert len(reads) == 1
            assert result["steps"][1]["dispatch"] == before["dispatch"]
            assert result["steps"][1]["state"] == "unconfirmed" and "receipt" not in result["steps"][1]
            assert observed["last_event"] == {"step": "b", "dispatch": before["dispatch"],
                                              "state": "receipt_archived", "reason": "stopped"}
        else:
            assert reads == [] and "dispatch" not in result["steps"][1]


def test_controller_stop_between_serial_claim_and_confirmation(client, tmp_path, monkeypatch):
    from test_bench_serial_exchange import BAUD, COMMAND, EXCHANGE, device

    bench, run, subjects = paired(tmp_path, plan(serial_baud=BAUD, serial_exchange=EXCHANGE.model_dump()))
    assert complete(bench, subjects["upper"]) == "passed"
    claimed, reply = Event(), Event()
    first = []
    claim = bench.claim

    def delayed_claim(payload, token, **options):
        result = claim(payload, token, **options)
        if payload.role == "lower" and isinstance(result, dict) and "dispatch" in result:
            first.append(result)
            claimed.set()
            assert reply.wait(8)
        return result

    def unexpected_port(*args, **kwargs):
        raise AssertionError("station tried to open a port after controller stop")

    monkeypatch.setattr(bench, "claim", delayed_claim)
    monkeypatch.setattr(link, "_serial_capture", unexpected_port)
    with device(None) as (port, writes), tls_listener(bench, tmp_path) as (origin, ca):
        address = connect(client, origin, ca, subjects["lower"]) + "/worker"
        start = start_from(ok(client.get(address)), tmp_path / "unused.txt")
        start["probes"] = [{"probe": "device", "serial": {"port": port, "baud": BAUD, "timeout_seconds": 1,
                                                          "command": COMMAND.model_dump()}}]
        ok(client.post(address + "/start", json=start))
        try:
            assert claimed.wait(5)
            assert request_stop(origin, ca, subjects["upper"])["role"] == "upper"
        finally:
            reply.set()
        observed = await_state(client, address, "stopped")
        row, _ = station_task(client, start["operation_id"], "STATION_STOPPED")
        assert row["classification"] == "CANCELLED"
        assert observed["last_event"] is None and writes == [] and len(first) == 1
        step = bench.report(run)["steps"][1]
        assert step["dispatch"] == first[0]["dispatch"] and step["state"] == "unconfirmed"
        assert "receipt" not in step
