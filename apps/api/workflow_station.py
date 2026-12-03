"""Local desktop access to a specific authenticated bench operator role."""
from dataclasses import dataclass
import ipaddress
import secrets
import ssl
from threading import Lock
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException
from apps.api.workflow_station_worker import StationWorkers, WorkerIdentity, WorkerStart
import httpx
from pydantic import Field, TypeAdapter, ValidationError

from packages.dynamic_workflow.bench_link import AnswerLookup, Credential, Identifier, Peer, Questions, Record, Reply, SHA, Text


LAB_NETWORKS = tuple(ipaddress.ip_network(network) for network in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7",
))
RESPONSE_LIMIT = 512 * 1024


class Connect(Record):
    origin: str = Field(min_length=1, max_length=128)
    credential: Credential
    ca: str = Field(min_length=1, max_length=16384)


class AnswerKey(Record):
    step: Identifier
    question_id: SHA
    operation_id: Identifier
    supplement: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)


class StationAnswer(AnswerKey):
    text: Text


class StationQuestion(Record):
    step: Identifier
    question_id: SHA
    prompt: Text
    deadline: float | None
    supplement: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)


class Acknowledgment(AnswerKey):
    answered: Literal[True]


class AnswerStatus(Record):
    status: Literal["recorded", "pending", "closed"]


QUESTION_LIST = TypeAdapter(Annotated[list[StationQuestion], Field(max_length=128)])
ACK = TypeAdapter(Acknowledgment)
STATUS = TypeAdapter(AnswerStatus)


def controller_origin(value):
    try:
        url = urlsplit(value)
        address = ipaddress.ip_address(url.hostname or "")
        port = url.port
    except ValueError:
        raise HTTPException(422, "请输入 HTTPS 主控地址和明确的实验室 IP。") from None
    if (url.scheme != "https" or url.path not in {"", "/"} or url.username is not None or
            url.query or url.fragment or "%" in str(address) or port == 0 or
            not (address.is_loopback or any(address in network for network in LAB_NETWORKS))):
        raise HTTPException(422, "只允许 HTTPS 本机地址或实验室私网地址。")
    host = f"[{address}]" if address.version == 6 else str(address)
    suffix = f":{port}" if port and port != 443 else ""
    return f"https://{host}{suffix}"


@dataclass(frozen=True)
class Connection:
    origin: str
    credential: Credential
    tls: ssl.SSLContext

    def request(self, name, payload, response_schema):
        try:
            with httpx.Client(verify=self.tls, timeout=6, follow_redirects=False, trust_env=False,
                              headers={"Authorization": f"Bearer {self.credential.token}"}) as client:
                with client.stream("POST", f"{self.origin}/bench/v1/{name}", json=payload.model_dump()) as response:
                    if response.status_code in (401, 403):
                        raise HTTPException(403, "工位凭据已失效或与此联调不符。")
                    if response.status_code == 409:
                        raise HTTPException(409, "原联调或问题已变更，请核对当前状态。")
                    if response.status_code in (404, 422):
                        raise HTTPException(422, "主控未接纳此工位请求，请核对地址与版本。")
                    response.raise_for_status()
                    data = bytearray()
                    for chunk in response.iter_bytes(chunk_size=16384):
                        data.extend(chunk)
                        if len(data) > RESPONSE_LIMIT:
                            raise HTTPException(502, "主控回复超过限定大小。")
            return response_schema.validate_json(data)
        except httpx.RequestError:
            raise HTTPException(503, "暂未连到主控，请核对地址、证书和网络。") from None
        except (httpx.HTTPStatusError, ValidationError):
            raise HTTPException(502, "未取得可核对的主控回执。") from None

    def peer(self):
        return self.credential.model_dump(exclude={"token"})


def register_workflow_station(app: FastAPI):
    root = "/api/workflow-station"
    connections = {}
    lock = Lock()
    workers = app.state.workflow_station_workers = StationWorkers(
        app.state.settings.data_dir, on_change=lambda: app.state.global_supervisor.wake("STATION_WORKER_CHANGED"))

    def get(ident):
        with lock:
            active = connections.get(ident)
        if active is None:
            raise HTTPException(404, "本机工位连接已结束，请重新导入凭据。")
        return active

    def view(active):
        peer = active.peer()
        try:
            questions = active.request("questions", Questions(**peer, include_supplements=True), QUESTION_LIST)
        except HTTPException as exc:
            if exc.status_code != 422:
                raise
            # A pre-supplement controller may reject the optional list selector.
            questions = active.request("questions", Peer(**peer), QUESTION_LIST)
        return {"origin": active.origin, **peer, "questions": questions}

    @app.post(root)
    def connect(body: Connect):
        origin = controller_origin(body.origin)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        try:
            tls.load_verify_locations(cadata=body.ca)
        except (ValueError, ssl.SSLError):
            raise HTTPException(422, "请输入签发主控证书的 PEM CA 文件。") from None
        active = Connection(origin, body.credential, tls)
        snapshot = view(active)
        ident = secrets.token_hex(16)
        with lock:
            for old, previous in tuple(connections.items()):
                if previous.origin == origin and previous.peer() == active.peer():
                    del connections[old]
            if len(connections) >= 16:
                raise HTTPException(409, "工位连接已满，请先断开不用的连接。")
            connections[ident] = active
        return {"id": ident, **snapshot}

    @app.get(root + "/{ident}")
    def read(ident: str):
        return {"id": ident, **view(get(ident))}

    @app.post(root + "/{ident}/answer")
    def answer(ident: str, body: StationAnswer):
        active = get(ident)
        result = active.request("answer", Reply(**active.peer(), **body.model_dump()), ACK)
        if (result.step, result.question_id, result.operation_id, result.supplement) != (
            body.step, body.question_id, body.operation_id, body.supplement
        ):
            raise HTTPException(502, "主控答复回执与原问题不符。")
        return result

    @app.post(root + "/{ident}/answer-status")
    def status(ident: str, body: AnswerKey):
        active = get(ident)
        return active.request("answer-status", AnswerLookup(**active.peer(), **body.model_dump()), STATUS)

    @app.get(root + "/{ident}/worker")
    def worker_state(ident: str):
        return workers.read(get(ident))

    @app.post(root + "/{ident}/worker/start")
    def worker_start(ident: str, body: WorkerStart):
        with lock:
            active = connections.get(ident)
            if active is None:
                raise HTTPException(404, "本机工位连接已结束，请重新导入凭据。")
            return workers.start(active, body)

    @app.post(root + "/{ident}/worker/pause")
    def worker_pause(ident: str, body: WorkerIdentity):
        return workers.stop(get(ident), body)

    @app.delete(root + "/{ident}")
    def disconnect(ident: str):
        with lock:
            if (active := connections.get(ident)) is not None:
                workers.assert_disconnected_allowed(active)
                del connections[ident]
        return {"disconnected": True}
