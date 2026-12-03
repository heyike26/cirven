"""Exercise serial evidence and recovery through the bench worker and controller."""
from contextlib import contextmanager
import hashlib
import io
import os
from pathlib import Path
import subprocess
import sys
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from packages.dynamic_workflow import bench_link as link, bench_serial, stage_kernel
from test_bench_link import claim, complete, paired, peer, plan, receipt, tls_listener

pytestmark = pytest.mark.usefixtures("isolated_bench_state")
BAUD = 115200


def serial_run(tmp_path, **lower):
    bench, run, peers = paired(tmp_path, plan(serial_baud=BAUD, **lower))
    assert complete(bench, peers["upper"]) == "passed"
    return bench, run, peers["lower"]


def frame(receipt_base, ending="crlf", baud=BAUD):
    delimiter = b"\r\n" if ending == "crlf" else b"\n"
    return receipt_base.model_copy(update={
        "sha256": hashlib.sha256(receipt_base.value.encode() + delimiter).hexdigest(),
        "serial_observation": bench_serial.SerialObservation(baud=baud, ending=ending),
    })


@contextmanager
def serial_fixture(payload, arm_timeout=10):
    if not hasattr(os, "openpty"):
        pytest.skip("requires a local POSIX pseudo-terminal")
    import termios

    master, slave = os.openpty()
    stop = Event()
    sent = Event()

    def transmit():
        deadline = monotonic() + arm_timeout
        while monotonic() < deadline and not stop.is_set():
            if not termios.tcgetattr(slave)[3] & termios.ICANON:
                # Wait for PySerial's initial reset after it switches to raw mode.
                if not stop.wait(.15):
                    os.write(master, payload)
                    sent.set()
                return
            stop.wait(.015)

    writer = Thread(target=transmit, daemon=True)
    writer.start()
    try:
        yield os.ttyname(slave), sent
    finally:
        stop.set()
        writer.join()
        os.close(slave)
        os.close(master)


def tls_worker(tmp_path, origin, ca, port, baud=BAUD):
    return subprocess.run([
        sys.executable, "-m", "packages.dynamic_workflow.bench_link", "worker",
        "--url", origin, "--ca", str(ca), "--credential", str(tmp_path / "lower.json"),
        "--serial-probe", f"device={port},{baud},1", "--once",
    ], cwd=Path(link.__file__).resolve().parents[2], capture_output=True, timeout=15, check=True)


@pytest.mark.parametrize("payload,state,problem", [
    (b"tail\nREADY\r\n", "passed", None),
    (b"READY\nunfinished", "waiting_for_operator", "no_complete_frame"),
])
def test_native_pty_worker_over_tls_preserves_frame_boundaries(tmp_path, payload, state, problem):
    bench, run, _ = serial_run(tmp_path)
    with serial_fixture(payload) as (port, sent), tls_listener(bench, tmp_path) as (origin, ca):
        assert state.encode() in tls_worker(tmp_path, origin, ca, port).stdout
        assert sent.is_set()
    row = bench.report(run)["steps"][1]
    assert row["state"] == state
    data = row["receipt"]
    assert port not in str(row)
    if problem:
        assert data["serial_problem"] == problem and data["value"] is None
        assert row["question"]["operator"] == "lower"
    else:
        assert data == {"value": "READY", "sha256": hashlib.sha256(b"READY\r\n").hexdigest(),
                        "serial_observation": {"baud": BAUD, "ending": "crlf"}}


def test_native_pty_exclusive_port_refuses_second_reader():
    import serial

    with serial_fixture(b"ignored\nREADY\n") as (port, _):
        binding = bench_serial.SerialBinding(port=port, timeout_seconds=1)
        local = bench_serial.LocalSerial.prepare(binding)
        with serial.Serial(port, baudrate=BAUD, exclusive=True):
            assert local.capture(BAUD, lambda: False) == {"serial_problem": "port_unavailable"}


def test_completed_native_analysis_recovers_the_passive_serial_frame_without_reopening(tmp_path, monkeypatch):
    bench, run, lower = serial_run(tmp_path, execution="kernel_analysis")
    launches = []

    def finish_analysis(*args, **kwargs):
        launches.append(1)
        return "serial-session", "complete", "Original serial frame"

    def interrupt_before_queue(*args, **kwargs):
        raise KeyboardInterrupt()

    def forbidden_capture(*args, **kwargs):
        pytest.fail("Resuming a completed turn reopened the serial port")

    monkeypatch.setattr(stage_kernel, "_launch", finish_analysis)
    with serial_fixture(b"tail\nREADY\r\n") as (port, sent):
        args = SimpleNamespace(credential=tmp_path / "lower.json", probe=[], once=True, kernel="opencode",
                               kernel_data_dir=tmp_path,
                               serial_probe=[("device", bench_serial.SerialBinding(port=port, timeout_seconds=1))])
        def run_worker():
            return link.worker(args, lower, lambda method, body: getattr(bench, method)(body, lower.token))

        with monkeypatch.context() as crash:
            crash.setattr(link, "queue_receipt", interrupt_before_queue)
            with pytest.raises(KeyboardInterrupt):
                run_worker()
        assert sent.is_set()
        original = bench.report(run)["steps"][1]
        monkeypatch.setattr(bench_serial.LocalSerial, "capture", forbidden_capture)
        run_worker()
    final = bench.report(run)["steps"][1]
    assert launches == [1] and final["dispatch"] == original["dispatch"]
    assert final["state"] == "passed" and final["receipt"]["sha256"] == link.digest(b"READY\r\n")


@pytest.mark.parametrize("content,failure", [
    (b"prefix\n" + b"x" * 4096 + b"\n", "frame_too_large"),
    (b"prefix\n\xff\n", "invalid_utf8"),
])
def test_bad_frame_has_no_observation(content, failure):
    assert bench_serial.read_frame(io.BytesIO(content), BAUD, 1, lambda: False) == {"serial_problem": failure}


def test_controller_rejects_plain_file_wrong_baud_and_noncanonical_receipts(tmp_path):
    bench, run, lower = serial_run(tmp_path)
    job = claim(bench, lower)
    base = receipt(lower, job)
    with pytest.raises(link.Rejected, match="requires a serial frame"):
        bench.submit(base, lower.token)
    with pytest.raises(link.Rejected, match="plan baud"):
        bench.submit(frame(base, baud=9600), lower.token)
    with pytest.raises(link.Rejected, match="complete line"):
        bench.submit(frame(receipt(lower, job, "READY\r"), ending="lf"), lower.token)
    with pytest.raises(link.Rejected, match="digest"):
        bench.submit(frame(base).model_copy(update={"sha256": "0" * 64}), lower.token)
    assert bench.report(run)["steps"][1]["state"] == "dispatched"
    assert bench.submit(frame(base), lower.token) == "passed"
    assert bench.submit(frame(base), lower.token) == "passed"


def test_controller_rejects_another_frame_on_same_native_session(tmp_path):
    bench, run, lower = serial_run(tmp_path, execution="kernel_analysis")
    initial = claim(bench, lower)
    native = dict(engine="opencode", session_sha256="1" * 64)
    asking = link.Analysis(**native, state="needs_input", text="Which slot?")
    assert bench.submit(frame(receipt(lower, initial).model_copy(update={"analysis": asking})),
                        lower.token) == "waiting_for_operator"
    bench.answer(link.Reply(**peer(lower).model_dump(), step="b", text="slot 2"), lower.token)
    resumed = claim(bench, lower)
    confirmed = link.Analysis(**native, state="complete", text="Slot 2 observed")
    response = receipt(lower, resumed).model_copy(update={"analysis": confirmed})
    with pytest.raises(link.Rejected, match="requires the original serial frame"):
        bench.submit(frame(response, ending="lf"), lower.token)
    assert bench.report(run)["steps"][1]["state"] == "dispatched"
    assert bench.submit(frame(response), lower.token) == "passed"


def test_serial_continuation_and_retry_reuse_the_original_local_capture(tmp_path):
    original = {"value": "READY", "sha256": hashlib.sha256(b"READY\r\n").hexdigest(),
                "serial_observation": {"baud": BAUD, "ending": "crlf"}}
    calls = []

    def capture(baud, paused):
        calls.append(baud)
        return original

    local = SimpleNamespace(binding=SimpleNamespace(baud=BAUD), capture=capture)
    job = {"dispatch": "1" * 32, "serial_baud": BAUD}
    assert link._serial_capture(tmp_path, job, local, lambda: False) == original
    assert link._serial_capture(tmp_path, job, local, lambda: False) == original
    assert link._serial_capture(tmp_path, {**job, "dispatch": "2" * 32, "continue_from": job["dispatch"]},
                                None, lambda: False) == original
    assert link._serial_capture(tmp_path, {**job, "dispatch": "3" * 32, "continue_from": "4" * 32},
                                local, lambda: False) == {"serial_problem": "prior_frame_unavailable"}
    assert calls == [BAUD]


def test_closed_claim_does_not_open_the_pending_serial_port(tmp_path, monkeypatch):
    bench, run, lower = serial_run(tmp_path)
    requests = []

    def transport(method, body):
        if method == "claim":
            requests.append(body.request_id)
            if len(requests) == 2:
                bench.stop(link.Stop(**peer(lower).model_dump(), reason="operator stopped"), lower.token)
        return getattr(bench, method)(body, lower.token)

    def unexpected(*args):
        pytest.fail("the worker attempted to read a serial port after stop")

    monkeypatch.setattr(bench_serial.LocalSerial, "capture", unexpected)
    args = SimpleNamespace(credential=tmp_path / "lower.json", once=True, probe=[],
                           serial_probe=[("device", bench_serial.SerialBinding(port="COM3" if os.name == "nt" else "/dev/null"))])
    link.worker(args, lower, transport)
    assert len(requests) == 2 and requests[0] == requests[1]
    assert bench.report(run)["steps"][1]["state"] == "unconfirmed"
