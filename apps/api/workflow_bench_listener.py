"""Own the narrow HTTPS listener for an approved engineering bench run."""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import ipaddress
import json
from pathlib import Path
import socket
import ssl
from tempfile import TemporaryDirectory
from secrets import token_hex
from threading import Lock, Thread
from time import monotonic
from typing import Callable

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
import uvicorn

from apps.api.workflow_station import LAB_NETWORKS
from packages.domain.paths import resolve_data_path
from packages.domain.store import Conflict, InvalidInput, NotFound
from packages.dynamic_workflow.bench_link import Bench, app_for, digest, write_local
from packages.runner.worker import WorkerLock


@dataclass(frozen=True)
class TrustMaterial:
    certificate: str
    private_key: str
    ca: str

    @staticmethod
    def create(bench_id, address, now):
        ca_key = ec.generate_private_key(ec.SECP256R1())
        host_key = ec.generate_private_key(ec.SECP256R1())
        ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Cirven Bench {bench_id[:16]} CA")])
        host_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, str(address))])

        def builder(subject, public_key):
            return (x509.CertificateBuilder().subject_name(subject).issuer_name(ca_name).public_key(public_key)
                    .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=10))
                    .not_valid_after(now + timedelta(days=365))
                    .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
                    .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False))

        ca = (builder(ca_name, ca_key.public_key())
              .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
              .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
              .sign(ca_key, hashes.SHA256()))
        certificate = (builder(host_name, host_key.public_key())
                       .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                       .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), critical=True)
                       .add_extension(x509.SubjectAlternativeName([x509.IPAddress(address)]), critical=False)
                       .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                       .sign(ca_key, hashes.SHA256()))
        pem = serialization.Encoding.PEM
        return TrustMaterial(
            certificate.public_bytes(pem).decode(),
            host_key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode(),
            ca.public_bytes(pem).decode(),
        )

    def context(self, directory, address, now):
        ca = x509.load_pem_x509_certificate(self.ca.encode())
        leaf = x509.load_pem_x509_certificate(self.certificate.encode())
        leaf.verify_directly_issued_by(ca)
        names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        if names.get_values_for_type(x509.IPAddress) != [address]:
            raise ValueError("certificate address changed")
        if not ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
            raise ValueError("incorrect trust certificate")
        if min(leaf.not_valid_after_utc, ca.not_valid_after_utc) <= now:
            return None
        if max(leaf.not_valid_before_utc, ca.not_valid_before_utc) > now:
            raise ValueError("certificate is not yet valid")
        with TemporaryDirectory(prefix="bench-tls-", dir=directory) as scratch:
            root = Path(scratch)
            certificate, key = root / "server.pem", root / "server-key.pem"
            certificate.write_text(self.certificate + self.ca, encoding="ascii")
            with key.open("x", encoding="ascii") as stream:
                key.chmod(0o600)
                stream.write(self.private_key)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(certificate, key, password="")
        return context


@dataclass
class Listener:
    request: object
    address: str
    port: int
    trust: TrustMaterial
    server: uvicorn.Server
    thread: Thread | None = None
    reason: str | None = None

    @property
    def origin(self):
        host = f"[{self.address}]" if ":" in self.address else self.address
        return f"https://{host}:{self.port}"

    def active(self):
        return self.thread is not None and self.thread.is_alive()


def listen_address(value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        raise InvalidInput("请输入本机回环或实验室网卡 IP。") from None
    if "%" in value or not (address.is_loopback or any(address in network for network in LAB_NETWORKS)):
        raise InvalidInput("监听仅接受明确的回环或实验室私网 IP。")
    return address


class BenchListeners:
    def __init__(self, data_dir, database):
        self.data_dir = data_dir
        self.database = database
        self.owner = token_hex(16)
        self.lock = Lock()
        self.closing = False
        self.listeners = {}

    def _trust(self, bench_id, address):
        path = resolve_data_path("bench-listeners/" + digest(f"{bench_id}/{address}".encode()) + ".json", self.data_dir)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)
        lock = WorkerLock(path.with_suffix(".lock"))
        try:
            if not lock.acquire():
                raise Conflict("本机正在准备相同联调的信任证书，请稍后核对。")
            if path.is_file():
                if path.stat().st_size > 16384:
                    raise ValueError("oversized certificate record")
                material = TrustMaterial(**json.loads(path.read_bytes()))
                if context := material.context(path.parent, address, now):
                    return context, material
            material = TrustMaterial.create(bench_id, address, now)
            context = material.context(path.parent, address, now)
            write_local(path, vars(material))
            return context, material
        except (OSError, ValueError, TypeError, AttributeError, InvalidSignature, x509.ExtensionNotFound):
            raise InvalidInput("本机联调信任证书无法验证，请检查证书记录。") from None
        finally:
            lock.release()

    def _snapshot(self, job):
        if job is None:
            return {"owner": self.owner, "operation_id": None, "state": "idle",
                    "origin": None, "reason": None}
        if job.active():
            state = "closing" if job.server.should_exit else "listening" if job.server.started else "starting"
        elif job.reason in {"start_failed", "listener_failed", "scope_unavailable"}:
            state = "failed"
        else:
            state = "closed"
        return {"owner": self.owner, "operation_id": job.request.operation_id, "state": state,
                "origin": job.origin, "reason": job.reason}

    def read(self, bench_id):
        with self.lock:
            return self._snapshot(self.listeners.get(bench_id))

    def start(self, bench_id, request, current: Callable[[], str | None]):
        address = listen_address(request.address)
        with self.lock:
            if request.owner != self.owner or self.closing:
                raise Conflict("本机服务实例已变化，请刷新后操作。")
            prior = self.listeners.get(bench_id)
            if prior is not None and prior.request.operation_id == request.operation_id:
                if prior.request != request:
                    raise Conflict("原监听操作已使用不同的输入。")
                return self._snapshot(prior)
            if request.expected_operation_id != (prior.request.operation_id if prior else None):
                raise Conflict("监听状态已变化，请核对原操作。")
            if prior is not None and prior.active():
                raise Conflict("请先关闭当前监听。")
            listener = socket.socket(socket.AF_INET6 if address.version == 6 else socket.AF_INET)
            try:
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                else:
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind((str(address), request.port))
            except OSError:
                listener.close()
                raise Conflict("无法绑定此地址和端口，请检查网卡地址或端口占用。") from None
            try:
                context, material = self._trust(bench_id, address)
                server = uvicorn.Server(uvicorn.Config(
                    app_for(Bench(self.database), only_run=bench_id),
                    ssl_context_factory=lambda _config, _default: context,
                    ws="none", proxy_headers=False, access_log=False, server_header=False,
                    log_config=None, limit_concurrency=32, timeout_graceful_shutdown=3, lifespan="off",
                ))
                job = Listener(request, str(address), listener.getsockname()[1], material, server)
                job.thread = Thread(target=self._run, args=(job, listener, current),
                                    name="cirven-bench-listener", daemon=True)
                job.thread.start()
            except (Exception, SystemExit):
                listener.close()
                raise
            self.listeners[bench_id] = job
            return self._snapshot(job)

    @staticmethod
    def _run(job, listener, current):
        async def serve():
            async def guard():
                while not job.server.should_exit:
                    await asyncio.sleep(1)
                    if job.server.should_exit:
                        return
                    try:
                        close_reason = await asyncio.to_thread(current)
                    except (Conflict, NotFound, InvalidInput):
                        job.reason, job.server.should_exit = "workflow_changed", True
                    except Exception:
                        job.reason, job.server.should_exit = "scope_unavailable", True
                    else:
                        if close_reason and not job.server.should_exit:
                            job.reason, job.server.should_exit = close_reason, True

            watcher = asyncio.create_task(guard())
            try:
                await job.server.serve(sockets=[listener])
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)

        try:
            asyncio.run(serve())
        except (Exception, SystemExit):
            job.reason = "listener_failed"
        finally:
            if not job.server.started and job.reason is None and not job.server.should_exit:
                job.reason = "start_failed"
            listener.close()

    def stop(self, bench_id, owner, operation_id):
        with self.lock:
            job = self.listeners.get(bench_id)
            if owner != self.owner or job is None or job.request.operation_id != operation_id:
                raise Conflict("原监听已更换，请刷新后核对。")
            if job.active():
                job.server.should_exit = True
            return self._snapshot(job)

    def certificate(self, bench_id, operation_id):
        with self.lock:
            job = self.listeners.get(bench_id)
            if job is None or operation_id != job.request.operation_id or self._snapshot(job)["state"] != "listening":
                raise Conflict("原监听已经关闭或更换。")
            return job.trust.ca

    @property
    def owned_threads(self):
        with self.lock:
            return [job.thread for job in self.listeners.values() if job.thread is not None]

    def close(self):
        with self.lock:
            self.closing = True
            jobs = list(self.listeners.values())
            for job in jobs:
                job.server.should_exit = True
        deadline = monotonic() + 8
        for job in jobs:
            if job.active():
                job.thread.join(max(0, deadline - monotonic()))
        return {"status": "CLOSE_UNKNOWN" if any(job.active() for job in jobs) else "CLOSED"}
