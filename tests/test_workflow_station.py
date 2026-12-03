"""A local desktop keeps the original operator answer scoped and recoverable."""
import pytest

from apps.api.workflow_station import controller_origin
from fastapi import HTTPException
from packages.dynamic_workflow import bench_link as link
from test_bench_link import claim, complete, paired, peer, plan, receipt, tls_listener


ROOT = "/api/workflow-station"


def waiting(tmp_path):
    bench, run, credentials = paired(tmp_path, plan())
    upper, lower = credentials.values()
    assert complete(bench, upper) == "passed"
    assert bench.submit(receipt(lower, claim(bench, lower), None), lower.token) == "waiting_for_operator"
    return bench, run, upper, lower


def answer_payload(question, operation, text="探针已经重新就绪"):
    return {"step": question["step"], "question_id": question["question_id"],
            "operation_id": operation, "text": text}


def test_peer_answer_identity_survives_same_step_question_reappearing(tmp_path):
    bench, run, upper, lower = waiting(tmp_path)
    first = bench.questions(peer(lower), lower.token)[0]
    request = answer_payload(first, "station-answer-1")
    answer = link.Reply(**peer(lower).model_dump(), **request)
    info = answer.model_dump(exclude={"text"})
    lookup = link.AnswerLookup(**info)
    assert bench.answer_status(lookup, lower.token) == {"status": "pending"}
    assert bench.answer(answer, lower.token)["question_id"] == first["question_id"]
    assert bench.answer_status(lookup, lower.token) == {"status": "recorded"}

    dispatch = claim(bench, lower)
    assert bench.submit(receipt(lower, dispatch, None), lower.token) == "waiting_for_operator"
    second = bench.questions(peer(lower), lower.token)[0]
    assert first["prompt"] == second["prompt"] and first["question_id"] != second["question_id"]
    assert bench.answer(answer, lower.token)["operation_id"] == request["operation_id"]
    assert bench.answer_status(lookup, lower.token) == {"status": "recorded"}
    assert bench.questions(peer(lower), lower.token) == [second]
    with pytest.raises(link.Rejected):
        bench.answer(answer.model_copy(update={"text": "altered"}), lower.token)
    with pytest.raises(link.Rejected):
        bench.answer(answer.model_copy(update={"operation_id": "incorrect-late-answer"}), lower.token)
    with pytest.raises(PermissionError):
        bench.answer_status(lookup, upper.token)
    assert len(bench.report(run)["steps"][1]["earlier_attempts"]) == 1


def test_desktop_import_role_activation_and_answer_over_real_tls(client, tmp_path):
    bench, run, upper, lower = waiting(tmp_path)
    with tls_listener(bench, tmp_path) as (origin, cert):
        config = {"origin":origin, "credential":lower.model_dump(), "ca":cert.read_text()}
        forbidden = client.post(ROOT, json=config, headers={"Origin": "https://example.org"})
        assert forbidden.status_code == 403

        upper_view = client.post(ROOT, json={**config,"credential":upper.model_dump()})
        assert upper_view.status_code == 200 and upper_view.json()["questions"] == []
        connected = client.post(ROOT, json=config)
        assert connected.status_code == 200, connected.text
        view = connected.json()
        assert view["role"] == "lower" and view["run"] == run and lower.token not in connected.text
        assert "credential" not in view and "ca" not in view
        [question] = view["questions"]
        path = ROOT+"/"+view["id"]
        payload = answer_payload(question, "station-ui-operation")
        status_key = {k:v for k,v in payload.items() if k!="text"}
        assert client.post(path+"/answer-status",json=status_key).json()=={"status":"pending"}
        assert client.post(path+"/answer",json=payload).json()=={**status_key,"answered":True}
        assert client.post(path+"/answer-status",json=status_key).json()=={"status":"recorded"}
        assert client.get(path).json()["questions"]==[]
        assert client.post(path+"/answer",json={**payload,"text":"Changed response"}).status_code==409
        assert client.delete(path).json()=={"disconnected":True}
        assert client.get(path).status_code==404
        # Reimporting recreates only the local handle; the original receipt still belongs to the controller.
        rejoined=client.post(ROOT,json=config).json()["id"]
        assert rejoined!=view["id"]
        assert client.post(ROOT+"/"+rejoined+"/answer-status",json=status_key).json()=={"status":"recorded"}


@pytest.mark.parametrize("origin", [
    "http://127.0.0.1:1000", "https://example.org:443", "https://8.8.8.8",
    "https://user@192.168.0.2", "https://127.0.0.1:8000/somepath",
    "https://127.0.0.1:8000?name=q", "https://[ff02::1]", "https://0.0.0.0",
])
def test_controller_endpoint_is_fixed_https_and_local(origin):
    with pytest.raises(HTTPException) as raised:
        controller_origin(origin)
    assert raised.value.status_code==422
