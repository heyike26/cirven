"""Check authorization, question ownership, replay and a live TLS connection."""
from contextlib import contextmanager
import json
import shutil
import socket
from pathlib import Path
import subprocess
import sys
from threading import Thread
from time import monotonic, sleep
from types import SimpleNamespace
import uuid

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from pydantic import ValidationError

from packages.dynamic_workflow import bench_link as link

pytestmark = pytest.mark.usefixtures("isolated_bench_state")


def plan(**lower):
    return link.Plan.model_validate({"steps": [
        {"id": "a", "role": "upper", "probe": "host", "expected": "READY"},
        {"id": "b", "role": "lower", "probe": "device", "expected": "READY", "after": ["a"], **lower},
    ]})


def paired(tmp, proposed):
    bench = link.Bench(tmp / "bench.sqlite3")
    run = bench.start(proposed)
    peers = {}
    for role in ("upper", "lower"):
        file = tmp / f"{role}.json"
        bench.pair(run, role, file)
        peers[role] = link.Credential.model_validate_json(file.read_bytes())
    return bench, run, peers


def peer(credential):
    return link.Peer(run=credential.run, role=credential.role)


def claim(bench, credential):
    return bench.claim(link.Claim(**peer(credential).model_dump(), request_id=uuid.uuid4().hex),
                       credential.token)


def receipt(credential, job, value="READY"):
    return link.Result(**peer(credential).model_dump(), step=job["id"], dispatch=job["dispatch"],
                       value=value, sha256=link.digest(value.encode()) if value is not None else None)


def complete(bench, credential):
    return bench.submit(receipt(credential, claim(bench, credential)), credential.token)


def test_read_only_steps_wait_for_dependencies_and_exact_evidence(tmp_path):
    bench, run, peers = paired(tmp_path, plan())
    upper, lower = peers.values()
    assert claim(bench, lower) is None
    assert complete(bench, upper) == "passed"
    job = claim(bench, lower)
    assert job["probe"] == "device" and "expected" not in job
    assert claim(bench, lower) is None
    bad = receipt(lower, job, "WRONG")
    assert bench.submit(bad, lower.token) == "failed"
    assert bench.submit(bad, lower.token) == "failed"
    with pytest.raises(link.Rejected):
        bench.submit(receipt(lower, job), lower.token)
    assert bench.report(run)["verdict"] == "failed"


def test_only_assumption_questions_can_advance_on_timeout(tmp_path, monkeypatch):
    with pytest.raises(ValidationError):
        plan(question={"operator": "lower", "prompt": "which board?", "fallback": "guess"})
    clock = [100]
    monkeypatch.setattr(link, "time", lambda: clock[0])
    bench, run, peers = paired(tmp_path, plan(question={
        "operator": "upper", "kind": "analysis", "prompt": "which log format?",
        "wait_seconds": 2, "fallback": "interpret as UTF-8",
    }))
    upper, lower = peers.values()
    clock[0] = 110
    assert bench.questions(peer(upper), upper.token) == []
    early = link.Reply(**peer(upper).model_dump(), step="b", text="before ready")
    with pytest.raises(link.Rejected):
        bench.answer(early, upper.token)
    assert complete(bench, upper) == "passed"
    assert claim(bench, lower) is None
    assert bench.questions(peer(upper), upper.token)[0]["deadline"] == 112
    clock[0] = 113
    job = claim(bench, lower)
    assert bench.submit(receipt(lower, job, None), lower.token) == "waiting_for_operator"
    answer = link.Reply(**peer(lower).model_dump(), step="b", text="local probe restored")
    assert bench.answer(answer, lower.token)["answered"]
    assert complete(bench, lower) == "passed"
    report = bench.report(run)
    assert report["verdict"] == "conditional"
    assert report["assumptions"][0]["text"] == "interpret as UTF-8"


def test_missing_probe_question_routes_only_to_own_operator(tmp_path):
    bench, run, peers = paired(tmp_path, plan())
    upper, lower = peers.values()
    assert complete(bench, upper) == "passed"
    prior_request = link.Claim(**peer(lower).model_dump(), request_id="old-request")
    original = bench.claim(prior_request, lower.token)
    assert bench.submit(receipt(lower, original, None), lower.token) == "waiting_for_operator"
    assert bench.questions(peer(upper), upper.token) == []
    assert bench.questions(peer(lower), lower.token)[0]["step"] == "b"
    with pytest.raises(link.Rejected):
        bench.answer(link.Reply(**peer(upper).model_dump(), step="b", text="wrong operator"), upper.token)
    bench.answer(link.Reply(**peer(lower).model_dump(), step="b", text="ready"), lower.token)
    with pytest.raises(link.Rejected):
        bench.claim(prior_request, lower.token)
    rerun = claim(bench, lower)
    assert original["dispatch"] != rerun["dispatch"]
    with pytest.raises(link.Rejected):
        bench.submit(receipt(lower, original), lower.token)
    assert bench.submit(receipt(lower, rerun), lower.token) == "passed"
    assert bench.report(run)["steps"][1]["earlier_attempts"][0]["dispatch"] == original["dispatch"]


def test_archived_observations_keep_their_own_question_across_repeated_answers(tmp_path):
    bench, run, peers = paired(tmp_path, plan())
    upper, lower = peers.values()
    assert complete(bench, upper) == "passed"
    dispatches = []
    for index, text in enumerate(("checked source path", "verified a fresh sample")):
        job = claim(bench, lower)
        dispatches.append(job["dispatch"])
        assert bench.submit(receipt(lower, job, None), lower.token) == "waiting_for_operator"
        question, = bench.questions(peer(lower), lower.token)
        response = link.Reply(**peer(lower).model_dump(), step="b", text=text,
                              question_id=question["question_id"], operation_id=f"probe-answer-{index}")
        assert bench.answer(response, lower.token) == bench.answer(response, lower.token)

    assert complete(bench, lower) == "passed"
    _, step = bench.report(run)["steps"]
    history = step["earlier_attempts"]
    assert [attempt["dispatch"] for attempt in history] == dispatches
    assert [attempt["outcome"] for attempt in history] == ["waiting_for_operator"] * 2
    assert [attempt["question_index"] for attempt in history] == [0, 1]
    questions = [*step["question_history"], step["question"]]
    assert [questions[attempt["question_index"]]["decision"]["text"] for attempt in history] == [
        "checked source path", "verified a fresh sample",
    ]
    assert all(attempt["receipt"] == {"value": None, "sha256": None} for attempt in history)


def test_lease_expiry_and_operator_stop_do_not_replay_actions(tmp_path, monkeypatch):
    clock = [100]
    monkeypatch.setattr(link, "time", lambda: clock[0])
    bench, run, peers = paired(tmp_path, plan())
    upper, lower = peers.values()
    job = claim(bench, upper)
    clock[0] += link.CLAIM_SECONDS + 1
    with pytest.raises(link.Rejected):
        bench.submit(receipt(upper, job), upper.token)
    assert claim(bench, upper) == claim(bench, lower) == {"state": "finished"}
    assert bench.report(run)["steps"][0]["state"] == "unconfirmed"
    assert bench.stop(link.Stop(**peer(lower).model_dump(), reason="hands-on pause"), lower.token)["role"] == "lower"
    assert [step["state"] for step in bench.report(run)["steps"]] == ["unconfirmed", "blocked"]
    bench.unpair(run, "lower")
    with pytest.raises(PermissionError):
        claim(bench, lower)



def test_failed_prerequisite_blocks_only_its_descendants(tmp_path):
    input_plan = link.Plan.model_validate({"steps": [
        {"id": "z-host", "role": "upper", "probe": "host", "expected": "READY"},
        {"id": "m-child", "role": "lower", "probe": "device", "expected": "READY", "after": ["z-host"]},
        {"id": "a-final", "role": "lower", "probe": "final", "expected": "READY", "after": ["m-child"]},
        {"id": "b-independent", "role": "lower", "probe": "independent", "expected": "READY"},
    ]})
    bench, run, peers = paired(tmp_path, input_plan)
    upper, lower = peers.values()
    assert bench.submit(receipt(upper, claim(bench, upper), "WRONG"), upper.token) == "failed"
    job = claim(bench, lower)
    assert job["id"] == "b-independent"
    assert bench.submit(receipt(lower, job), lower.token) == "passed"
    assert claim(bench, lower) == {"state": "finished"}
    report = bench.report(run)
    by_id = {step["id"]: step for step in report["steps"]}
    assert by_id["a-final"]["blocked_by"] == ["m-child"]
    assert by_id["m-child"]["blocked_by"] == ["z-host"]
    assert "receipt" not in by_id["a-final"]
    assert report["verdict"] == "failed"


def test_http_cannot_cross_roles_or_inject_paths(tmp_path):
    bench, run, peers = paired(tmp_path, plan())
    upper, lower = peers.values()
    assert complete(bench, upper) == "passed"
    with TestClient(link.app_for(bench)) as client:
        headers = {"Authorization": f"Bearer {upper.token}"}
        body = link.Claim(**peer(lower).model_dump(), request_id="lower-request").model_dump()
        assert client.post("/bench/v1/claim", headers=headers, json=body).status_code == 401
        headers = {"Authorization": f"Bearer {lower.token}"}
        assert client.post("/bench/v1/claim", headers=headers,
                           json={**body, "path": "outside"}).status_code == 422
        assert client.post("/bench/v1/claim", headers=headers, content=b"X" * 32769).status_code == 413
        response = client.post("/bench/v1/claim", headers=headers, json=body)
        assert response.status_code == 200 and response.json()["id"] == "b"


def test_worker_keeps_unacknowledged_receipt_across_restart(tmp_path):
    bench, run, peers = paired(tmp_path, plan())
    upper = peers["upper"]
    signal = tmp_path / "host.txt"
    signal.write_bytes(b"READY")
    args = SimpleNamespace(credential=tmp_path / "upper.json", probe=[("host", str(signal))], once=True)

    def break_ack(method, payload):
        result = getattr(bench, method)(payload, upper.token)
        if method == "submit":
            raise link.Rejected("lost response")
        return result

    with pytest.raises(link.Rejected):
        link.worker(args, upper, break_ack)
    assert list(link.station_directory(upper).glob("*.json"))
    signal.write_bytes(b"CHANGED")
    args.credential = args.credential.rename(tmp_path / "renamed-upper.json")
    link.worker(args, upper, lambda method, payload: getattr(bench, method)(payload, upper.token))
    assert not list(link.station_directory(upper).glob("*.json"))
    assert bench.report(run)["steps"][0]["receipt"]["value"] == "READY"


@contextmanager
def tls_listener(bench, tmp_path):
    if not shutil.which("openssl"):
        pytest.skip("needs OpenSSL for a temporary TLS certificate")
    cert, key = [tmp_path / name for name in ("server.crt", "server.key")]
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", str(key), "-out", str(cert), "-days", "1", "-subj", "/CN=127.0.0.1",
                    "-addext", "subjectAltName=IP:127.0.0.1"], check=True, capture_output=True)
    with socket.socket() as listening:
        listening.bind(("127.0.0.1", 0))
        port = listening.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(link.app_for(bench), ssl_certfile=cert, ssl_keyfile=key,
                                               log_level="error", ws="none"))
        thread = Thread(target=server.run, kwargs={"sockets": [listening]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 8
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(0.05)
            assert server.started
            yield f"https://127.0.0.1:{port}", cert
        finally:
            server.should_exit = True
            thread.join(8)
            assert not thread.is_alive()


def https_worker(endpoint, cert, work, role, probe, signal):
    executed = subprocess.run([
        sys.executable, "-m", "packages.dynamic_workflow.bench_link",
        "worker", "--url", endpoint, "--ca", str(cert), "--credential",
        str(work / f"{role}.json"), "--probe", f"{probe}={signal}", "--once",
    ], cwd=Path(link.__file__).resolve().parents[2], check=True, capture_output=True, timeout=15)
    return json.loads(executed.stdout)


def test_two_process_paths_share_only_typed_results_over_tls(tmp_path):
    bench, run, peers = paired(tmp_path, plan())
    signal = tmp_path / "device.txt"
    signal.write_bytes(b"READY")
    assert complete(bench, peers["upper"]) == "passed"
    with tls_listener(bench, tmp_path) as (endpoint, cert):
        with httpx.Client(trust_env=False, timeout=3) as client, pytest.raises(httpx.ConnectError):
            client.get(endpoint)
        assert https_worker(endpoint, cert, tmp_path, "lower", "device", signal)["state"] == "passed"
        assert bench.report(run)["verdict"] == "passed"


def test_lost_claim_response_replays_same_dispatch_not_a_second_action(tmp_path):
    bench, run, peers = paired(tmp_path, plan())
    upper, lower = peers.values()
    request = link.Claim(**peer(upper).model_dump(), request_id="first-request")
    dispatch = bench.claim(request, upper.token)
    new_request = link.Claim(**peer(upper).model_dump(), request_id="other-request")
    assert bench.claim(new_request, upper.token) is None
    assert bench.claim(request, upper.token) == dispatch
    assert bench.submit(receipt(upper, dispatch), upper.token) == "passed"
    with pytest.raises(link.Rejected):
        bench.claim(request, upper.token)
    assert complete(bench, lower) == "passed"
    assert [row["state"] for row in bench.report(run)["steps"]] == ["passed", "passed"]


def test_unanswered_hands_on_question_blocks_its_branch_only(tmp_path, monkeypatch):
    clock = [100]
    monkeypatch.setattr(link, "time", lambda: clock[0])
    original = plan(question={"operator": "lower", "kind": "hands_on", "prompt": "confirm connection",
                              "wait_seconds": 1})
    original.steps.append(link.Step(id="other", role="upper", probe="host", expected="READY", after=["a"]))
    bench, run, peers = paired(tmp_path, original)
    upper, lower = peers.values()
    assert complete(bench, upper) == "passed"
    assert claim(bench, lower) is None
    clock[0] += 120
    assert complete(bench, upper) == "passed"
    assert claim(bench, lower) is None
    assert bench.report(run)["verdict"] == "waiting"
    assert bench.report(run)["assumptions"] == []
    bench.stop(link.Stop(**peer(upper).model_dump(), reason="stop"), upper.token)
    assert bench.questions(peer(lower), lower.token) == []


def test_continuous_worker_reconnects_after_lost_claim_and_receipt_ack(tmp_path, monkeypatch):
    bench, run, peers = paired(tmp_path, plan())
    upper = peers["upper"]
    path = tmp_path / "ready.txt"
    path.write_bytes(b"READY")
    args = SimpleNamespace(credential=tmp_path / "upper.json", probe=[("host", str(path))], once=False)
    monkeypatch.setattr(link, "sleep", lambda _: None)
    lost = {"claim", "submit"}
    calls = {"claim": [], "submit": []}

    def interrupted(method, payload):
        calls[method].append(payload)
        actual = getattr(bench, method)(payload, upper.token)
        if method in lost:
            lost.remove(method)
            raise link.Unavailable("dropped reply")
        return actual

    link.worker(args, upper, interrupted)
    assert calls["claim"][0].request_id == calls["claim"][1].request_id
    assert len(calls["submit"]) == 2 and calls["submit"][0] == calls["submit"][1]
    assert not list(link.station_directory(upper).glob("*.json"))
    assert bench.report(run)["steps"][0]["state"] == "passed"
