"""Exercise the approved command and confirm that failures cannot trigger a resend."""
from contextlib import contextmanager
import json
import os
from select import select
import subprocess
import sys
from threading import Event, Thread

import pytest

from packages.dynamic_workflow import bench_link as link, bench_serial as serial
from test_bench_link import peer, receipt, tls_listener
from test_bench_serial import BAUD, serial_run


COMMAND = serial.SerialCommand(name="read-status", line="READ STATUS")
EXCHANGE = serial.SerialExchange(command=COMMAND.name, command_sha256=link.digest(COMMAND.line.encode()))
pytestmark = pytest.mark.usefixtures("isolated_bench_state")


@contextmanager
def device(reply, timeout=45):
    if not hasattr(os, "openpty"):
        pytest.skip("requires a local POSIX pseudo-terminal")
    master, slave = os.openpty()
    requests = []
    stopped = Event()

    def respond():
        from time import monotonic

        deadline = monotonic() + timeout
        frame = bytearray()
        while not stopped.is_set() and monotonic() < deadline:
            if not select([master], [], [], .1)[0]:
                continue
            frame.extend(os.read(master, 4096))
            while b"\n" in frame:
                end = frame.index(b"\n") + 1
                line = bytes(frame[:end])
                del frame[:end]
                requests.append(line)
                if reply is not None:
                    os.write(master, reply(line))

    thread = Thread(target=respond, daemon=True)
    thread.start()
    try:
        yield os.ttyname(slave), requests
    finally:
        stopped.set()
        thread.join(timeout=5)
        os.close(slave)
        os.close(master)


def run_worker(tmp_path, origin, ca, port, command=COMMAND, engine=None):
    kernel = ["--kernel", engine, "--kernel-data-dir", str(tmp_path)] if engine else []
    return subprocess.run([
        sys.executable, "-m", "packages.dynamic_workflow.bench_link", "worker",
        "--url", origin, "--ca", str(ca), "--credential", str(tmp_path / "lower.json"),
        "--serial-probe", f"device={port},{BAUD},1",
        "--serial-command", f"device={command.name},{command.line}", "--once", *kernel,
    ], capture_output=True, timeout=90 if engine else 20, check=True)


@pytest.mark.parametrize("reply,state", [
    ("correlated", "passed"),
    ("stale", "unconfirmed"),
    ("correlated-fault", "failed"),
    ("silent", "unconfirmed"),
])
def test_tls_worker_matches_only_current_device_reply(tmp_path, reply, state):
    bench, run, _ = serial_run(tmp_path, serial_exchange=EXCHANGE.model_dump())

    def respond(request):
        dispatch = request.split()[-1]
        stale = b"a" * 32 + b" READY\n"
        if reply == "silent":
            return b""
        if reply == "stale":
            return stale
        return stale + dispatch + (b" FAULT\n" if reply == "correlated-fault" else b" READY\r\n")

    with device(respond) as (port, requests), tls_listener(bench, tmp_path) as (origin, ca):
        assert state.encode() in run_worker(tmp_path, origin, ca, port).stdout
        step = bench.report(run)["steps"][1]
        assert step["state"] == state
        assert requests == [f"{COMMAND.line} {step['dispatch']}\n".encode()]
        if state == "unconfirmed":
            assert step["reason"] == "serial_exchange_unconfirmed"
            assert step["receipt"]["serial_problem"] == "exchange_unconfirmed"
            assert b'"state": "finished"' in run_worker(tmp_path, origin, ca, port).stdout
            assert len(requests) == 1
        else:
            data = step["receipt"]
            expected = b"FAULT\n" if state == "failed" else b"READY\r\n"
            assert data["sha256"] == link.digest(step["dispatch"].encode() + b" " + expected)
            assert data["serial_observation"]["exchange"] == {**EXCHANGE.model_dump(), "dispatch": step["dispatch"]}


def test_mismatched_command_does_not_touch_the_device(tmp_path):
    bench, run, _ = serial_run(tmp_path, serial_exchange=EXCHANGE.model_dump())
    wrong = COMMAND.model_copy(update={"line": "SET STATUS"})
    with device(None) as (port, requests), tls_listener(bench, tmp_path) as (origin, ca):
        assert b"waiting_for_operator" in run_worker(tmp_path, origin, ca, port, wrong).stdout
    assert requests == []
    assert bench.report(run)["steps"][1]["receipt"]["serial_problem"] == "configuration"


def test_recovered_attempt_with_write_intent_never_replays(tmp_path, monkeypatch):
    local = serial.LocalSerial(serial.SerialBinding(port="/dev/any", command=COMMAND), "/dev/any", "test")
    job = {"dispatch": "9" * 32, "serial_baud": BAUD, "serial_exchange": EXCHANGE.model_dump()}
    calls = []

    def interrupted(self, baud, approval, dispatch, paused, permit, before_write):
        assert permit()
        before_write()
        calls.append(dispatch)
        raise KeyboardInterrupt

    monkeypatch.setattr(serial.LocalSerial, "exchange", interrupted)
    with pytest.raises(KeyboardInterrupt):
        link._serial_capture(tmp_path, job, local, lambda: False, permit=lambda: True)
    assert link._serial_capture(tmp_path, job, local, lambda: False, permit=lambda: True) == {
        "serial_problem": "exchange_unconfirmed"
    }
    assert calls == [job["dispatch"]]


def test_controller_rejects_wrong_or_missing_reply_correlation(tmp_path):
    bench, _, lower = serial_run(tmp_path, serial_exchange=EXCHANGE.model_dump())
    take = link.Claim(**peer(lower).model_dump(), request_id="take")
    current = bench.claim(take, lower.token)
    good = serial.ExchangeFrame(**EXCHANGE.model_dump(), dispatch=current["dispatch"])
    wrong = good.model_copy(update={"dispatch": "0" * 32})
    for proof in (None, wrong, good.model_copy(update={"command": "other"})):
        frame = serial.SerialObservation(baud=BAUD, ending="lf", exchange=proof)
        base = receipt(lower, current, "READY")
        other = base.model_copy(update={
            "serial_observation": frame,
            "sha256": link.digest((proof.prefix() if proof else b"") + b"READY\n"),
        })
        with pytest.raises(link.Rejected, match="planned request and dispatch"):
            bench.submit(other, lower.token)
    assert bench.claim(take, lower.token) == current


def test_operator_can_resume_analysis_twice_with_only_the_first_device_reply(tmp_path):
    from test_bench_link import claim

    bench, _, lower = serial_run(tmp_path, serial_exchange=EXCHANGE.model_dump(), execution="kernel_analysis")
    original = current = claim(bench, lower)
    proof = serial.ExchangeFrame(**EXCHANGE.model_dump(), dispatch=original["dispatch"])
    native = {"engine": "opencode", "session_sha256": "1" * 64}

    def result(job, state):
        analysis = link.Analysis(**native, state=state, text="Check the board revision")
        observation = serial.SerialObservation(baud=BAUD, ending="lf", exchange=proof)
        return receipt(lower, job).model_copy(update={
            "serial_observation": observation, "sha256": link.digest(proof.prefix() + b"READY\n"), "analysis": analysis,
        })

    for _ in range(2):
        assert bench.submit(result(current, "needs_input"), lower.token) == "waiting_for_operator"
        bench.answer(link.Reply(**peer(lower).model_dump(), step="b", text="Revision 3"), lower.token)
        previous, current = current, claim(bench, lower)
        assert current["dispatch"] != previous["dispatch"]
        assert current["continue_from"] == previous["dispatch"]
    assert bench.submit(result(current, "complete"), lower.token) == "passed"


def test_no_write_intent_without_current_lease_or_required_kernel(tmp_path):
    with device(None) as (port, requests):
        local = serial.LocalSerial.prepare(serial.SerialBinding(port=port, command=COMMAND))
        job = {"dispatch": "3" * 32, "serial_baud": BAUD, "serial_exchange": EXCHANGE.model_dump()}
        assert link._serial_capture(tmp_path, job, local, lambda: False, permit=lambda: False) == {
            "serial_problem": "no_complete_frame",
        }
        assert link._serial_capture(tmp_path, job, local, lambda: False, permit=lambda: True, engine_ready=False) == {
            "serial_problem": "configuration",
        }
        assert not list((tmp_path / "serial-captures").iterdir())
    assert requests == []


@pytest.mark.parametrize("engine", ["opencode", "claude-code"])
def test_real_native_resume_keeps_original_serial_exchange(tmp_path, monkeypatch, engine):
    from packages.dynamic_workflow import kernel_settings as settings
    from test_stage_kernel import local_gateway

    if not settings.bundled(engine):
        pytest.skip("original native workflow kernel is missing")
    clock = [100.0]
    monkeypatch.setattr(link, "time", lambda: clock[0])
    bench, run, lower = serial_run(tmp_path, serial_exchange=EXCHANGE.model_dump(), execution="kernel_analysis",
                                   question={"kind": "analysis", "operator": "lower",
                                             "prompt": "Confirm fixture wiring", "wait_seconds": 2,
                                             "fallback": "Assume the fixture is connected"})
    monkeypatch.setenv("CIRVEN_BENCH_TEST_TOKEN", "test-local")

    def model(body):
        messages = json.dumps(body["messages"])
        if "Revision 3" in messages:
            return {"summary": "Board revision noted"}
        return {"question": "Confirm board revision"}

    def reply(request):
        return request.split()[-1] + b" READY\n"

    with local_gateway(model) as (address, calls), tls_listener(bench, tmp_path) as (origin, ca):
        settings.save_route(tmp_path, engine, 0, {
            "endpoint": address + ("/v1" if engine == "opencode" else ""),
            "model": "test-model" if engine == "opencode" else "claude-sonnet-4-5",
            "credential_env": "CIRVEN_BENCH_TEST_TOKEN", "allow_http": False,
        })
        with device(reply, timeout=120) as (port, requests):
            clock[0] += 5
            assert run_worker(tmp_path, origin, ca, port, engine=engine).stdout == b""
            assert not requests and not calls
            planned, = bench.questions(peer(lower), lower.token)
            assert planned["deadline"] is None
            bench.answer(link.Reply(**peer(lower).model_dump(), step="b", text="Bench wiring verified"), lower.token)
            first = run_worker(tmp_path, origin, ca, port, engine=engine)
            assert json.loads(first.stdout)["state"] == "waiting_for_operator"
            initial = bench.report(run)["steps"][1]
            bench.answer(link.Reply(**peer(lower).model_dump(), step="b", text="Revision 3"), lower.token)
            second = run_worker(tmp_path, origin, ca, port, engine=engine)
            assert json.loads(second.stdout)["state"] == "passed"
            final = bench.report(run)["steps"][1]
            assert requests == [f"{COMMAND.line} {initial['dispatch']}\n".encode()]
    assert all(item["tools"] == [] and item["authorized"] for item in calls)
    assert final["receipt"]["serial_observation"] == initial["receipt"]["serial_observation"]
    assert final["receipt"]["sha256"] == initial["receipt"]["sha256"]
    assert final["receipt"]["analysis"]["session_sha256"] == initial["receipt"]["analysis"]["session_sha256"]
    assert bench.report(run)["assumptions"] == []


def test_worker_refuses_assumed_device_command_even_if_an_older_controller_dispatches_it(tmp_path):
    job = {"serial_baud": BAUD, "serial_exchange": EXCHANGE.model_dump(),
           "dispatch": "a" * 32, "operator_input_kind": "assumption"}
    with device(None) as (port, requests):
        local = serial.LocalSerial.prepare(serial.SerialBinding(port=port, command=COMMAND))
        actual = link._serial_capture(tmp_path, job, local, lambda: False, permit=lambda: True)
        assert actual == {"serial_problem": "configuration"}
        assert not list((tmp_path / "serial-captures").iterdir())
    assert not requests


def test_captured_reply_with_missing_kernel_cannot_pass_or_be_reissued(tmp_path):
    from types import SimpleNamespace

    bench, run, lower = serial_run(tmp_path, serial_exchange=EXCHANGE.model_dump(), execution="kernel_analysis")
    request = lambda method, body: getattr(bench, method)(body, lower.token)
    args = SimpleNamespace(credential=tmp_path / "lower.json", probe=[], once=True)
    interrupted = link._serial_capture

    def saved_reply(outbox, job, local, paused, *, permit, engine_ready, claim=None):
        assert not engine_ready
        proof = serial.ExchangeFrame(**EXCHANGE.model_dump(), dispatch=job["dispatch"])
        captured = {
            "value": "READY", "sha256": link.digest(proof.prefix() + b"READY\n"),
            "serial_observation": serial.SerialObservation(baud=BAUD, ending="lf", exchange=proof).model_dump(),
        }
        directory = outbox / "serial-captures"
        directory.mkdir()
        link.write_local(directory / job["dispatch"], captured)
        return interrupted(outbox, job, local, paused, permit=permit, engine_ready=engine_ready, claim=claim)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(link, "_serial_capture", saved_reply)
        link.worker(args, lower, request)
    step = bench.report(run)["steps"][1]
    assert step["reason"] == "kernel_missing_after_exchange"
    assert step["state"] == "unconfirmed" and step["receipt"]["value"] == "READY"
    assert bench.questions(peer(lower), lower.token) == []
    events = []
    link.worker(args, lower, request, publish=events.append)
    assert events == [{"state": "finished"}]


def test_short_write_is_uncertain_and_same_dispatch_never_opens_port_again(tmp_path, monkeypatch):
    import serial as pyserial

    opened = []
    native = pyserial.Serial

    def port_with_short_write(*args, **kwargs):
        port = native(*args, **kwargs)
        opened.append(port)
        port.write = lambda value: 1
        return port

    monkeypatch.setattr(pyserial, "Serial", port_with_short_write)
    with device(None) as (port, requests):
        local = serial.LocalSerial.prepare(serial.SerialBinding(port=port, command=COMMAND))
        job = {"dispatch": "8" * 32, "serial_baud": BAUD, "serial_exchange": EXCHANGE.model_dump()}
        for _ in range(2):
            assert link._serial_capture(tmp_path, job, local, lambda: False, permit=lambda: True) == {
                "serial_problem": "exchange_unconfirmed",
            }
    assert len(opened) == 1 and requests == []


def test_unrelated_oversized_line_cannot_hide_the_matching_reply():
    from io import BytesIO

    proof = serial.ExchangeFrame(**EXCHANGE.model_dump(), dispatch="1" * 32)
    frame = proof.prefix() + b"READY\n"
    port = BytesIO(b"other log " + b"x" * 5000 + b"\n" + frame)
    assert serial.read_frame(port, BAUD, 1, lambda: False, exchange=proof) == {
        "value": "READY", "sha256": link.digest(frame),
        "serial_observation": {"baud": BAUD, "ending": "lf", "exchange": proof.model_dump()},
    }


@pytest.mark.parametrize("accepted", [False, True])
def test_result_connection_loss_replays_only_the_original_receipt(tmp_path, accepted):
    from types import SimpleNamespace

    bench, run, lower = serial_run(tmp_path, serial_exchange=EXCHANGE.model_dump())
    submissions = []

    def transport(method, payload):
        if method == "submit":
            submissions.append(payload.model_dump())
            if len(submissions) == 1:
                if accepted:
                    bench.submit(payload, lower.token)
                raise link.Unavailable("test connection lost")
        return getattr(bench, method)(payload, lower.token)

    with device(lambda request: request.split()[-1] + b" READY\n") as (port, requests):
        args = SimpleNamespace(credential=tmp_path / "lower.json", probe=[], once=True,
                               serial_probe=[("device", serial.SerialBinding(port=port, command=COMMAND))])
        with pytest.raises(link.Unavailable):
            link.worker(args, lower, transport)
        assert bench.report(run)["steps"][1]["state"] == ("passed" if accepted else "dispatched")
        link.worker(args, lower, transport)
        final = bench.report(run)["steps"][1]
        assert final["state"] == "passed"
        assert requests == [f"{COMMAND.line} {final['dispatch']}\n".encode()]
    assert len(submissions) == 2 and submissions[0] == submissions[1]
