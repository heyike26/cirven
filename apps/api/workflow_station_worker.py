"""Own desktop station worker lifetimes alongside their authenticated connection."""
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from secrets import token_hex
from threading import Event, Lock, Thread
from time import monotonic
from types import SimpleNamespace
from typing import Literal

from fastapi import HTTPException
from pydantic import Field, model_validator

from packages.dynamic_workflow import bench_link, stage_kernel
from packages.domain.tasks import digest


class ProbeBinding(bench_link.Record):
    probe: bench_link.Identifier
    file: str | None = Field(default=None, min_length=1, max_length=4096)
    serial: bench_link.SerialBinding | None = None
    resource: bench_link.Identifier | None = None

    @model_validator(mode="after")
    def check_source(self):
        if (self.file is None) == (self.serial is None):
            raise ValueError("select exactly one local observation source")
        return self


class WorkerIdentity(bench_link.Record):
    owner: bench_link.DispatchId
    operation_id: bench_link.DispatchId


class WorkerStart(WorkerIdentity):
    expected_operation_id: bench_link.DispatchId | None
    kernel: Literal["opencode", "claude-code"] | None
    probes: list[ProbeBinding] = Field(max_length=24)
    analysis_only: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def check_execution_scope(self):
        if self.analysis_only and (self.probes or not self.kernel) or not self.analysis_only and not self.probes:
            raise ValueError("analysis-only mode needs a kernel; normal mode needs a local probe")
        return self

    def local_probes(self):
        entries = [(entry.probe, Path(entry.file)) for entry in self.probes if entry.file is not None]
        if len({entry.probe for entry in self.probes}) != len(self.probes):
            raise HTTPException(422, "探针名称不可重复。")
        if any(not path.is_absolute() or "\0" in str(path) or path.drive.startswith("\\\\") for _, path in entries):
            raise HTTPException(422, "请选择此电脑上的绝对文件路径。")
        for entry in self.probes:
            if entry.serial is not None:
                try:
                    bench_link.LocalSerial.prepare(entry.serial)
                except (ValueError, OSError, RuntimeError):
                    raise HTTPException(422, "请选择本机串口，例如 COM3。") from None
        return [(name, str(path)) for name, path in entries]


@dataclass
class LocalExecution:
    origin: str
    request: WorkerStart
    generation: int
    stop_event: Event = field(default_factory=Event)
    thread: Thread | None = None
    process: object = None
    state: str = "starting"
    last_event: dict | None = None
    error: str | None = None
    activity: str = "waiting"
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def active(self):
        return bool(self.thread and self.thread.is_alive())

    def unconfirmed(self):
        return self.error == "native_exit_unconfirmed" or bool(self.process and self.process.poll() is None)


class StationWorkers:
    def __init__(self, data_dir, *, on_change=None):
        self.data_dir = data_dir
        self.owner = token_hex(16)
        self.lock = Lock()
        self.closing = False
        self.executions = {}
        self.generation = 0
        self.retired = deque(maxlen=64)
        self.on_change = on_change

    @staticmethod
    def key(active):
        return active.credential.run, active.credential.role

    def _current(self, active):
        job = self.executions.get(self.key(active))
        if job is not None and job.origin != active.origin:
            raise HTTPException(409, "此联调和角色已关联另一主控地址。")
        return job

    def _snapshot(self, job):
        return {"owner": self.owner, "operation_id": job.request.operation_id if job else None,
                "state": job.state if job else "idle", "last_event": job.last_event if job else None,
                "error": job.error if job else None}

    def read(self, active):
        with self.lock:
            return self._snapshot(self._current(active))

    def _observed_change(self):
        if self.on_change is not None:
            try:
                self.on_change()
            except Exception:
                # Supervision is advisory. It cannot change the worker outcome.
                pass

    def _observation(self, key, job):
        run, role = key
        state = job.state
        if state == "running" and job.activity == "waiting":
            state = "waiting_for_dispatch"
        if job.error == "native_exit_unconfirmed":
            state = "exit_unconfirmed"
        letter = "A" if role == "upper" else "B"
        return {"object_id": digest([self.owner, run, role]), "operation_id": job.request.operation_id,
                "generation": job.generation,
                "label": f"联调工位 {letter} · {run[:8]}", "status": "STATION_" + state.upper(),
                "error": job.error, "started_at": job.started_at}

    def supervisor_observations(self, limit):
        with self.lock:
            tracked = [self._observation(key, job) for key, job in self.executions.items()]
            recent = [*tracked, *self.retired]
        live = {"STATION_STARTING", "STATION_RUNNING", "STATION_WAITING_FOR_DISPATCH", "STATION_RECONNECTING",
                "STATION_PAUSING", "STATION_EXIT_UNCONFIRMED"}
        recent.sort(key=lambda item: (item["status"] in live, item["started_at"]), reverse=True)
        return recent[:limit], len(recent) > limit

    def start(self, active, body):
        probes = body.local_probes()
        with self.lock:
            if self.closing or body.owner != self.owner:
                raise HTTPException(409, "本机服务实例已变化，请刷新后再启动。")
            prior = self._current(active)
            if prior is not None and prior.request.operation_id == body.operation_id:
                if prior.request != body:
                    raise HTTPException(409, "原启动操作已使用不同的配置。")
                return self._snapshot(prior)
            if (prior.request.operation_id if prior else None) != body.expected_operation_id:
                raise HTTPException(409, "本机代理已变化，请刷新。")
            if prior is not None and (prior.active() or prior.unconfirmed()):
                raise HTTPException(409, "本机已有代理或原内核退出尚待核对。")
            key = self.key(active)
            self.generation += 1
            job = LocalExecution(active.origin, body, self.generation)
            job.thread = Thread(target=self._run, args=(job, active, probes), name="cirven-bench-station", daemon=True)
            if prior is not None:
                self.retired.append(self._observation(key, prior))
            self.executions[key] = job
            try:
                job.thread.start()
            except RuntimeError:
                job.state, job.error = "failed", "local_start_failed"
            snapshot = self._snapshot(job)
        self._observed_change()
        return snapshot

    def stop(self, active, body):
        with self.lock:
            job = self._current(active)
            if body.owner != self.owner or job is None or job.request.operation_id != body.operation_id:
                raise HTTPException(409, "原代理已更换，请刷新后核对。")
            changed = job.active() and job.state in {"starting", "running", "reconnecting"}
            if changed:
                job.state = "pausing"
                job.stop_event.set()
            snapshot = self._snapshot(job)
        if changed:
            self._observed_change()
        return snapshot

    def assert_disconnected_allowed(self, active):
        with self.lock:
            job = self._current(active)
            if job is not None and (job.active() or job.unconfirmed()):
                raise HTTPException(409, "请先暂停本机代理并确认其已退出。")

    def _run(self, job, active, probes):
        state, error = "failed", "local_worker_failed"

        def publish(event):
            with self.lock:
                previous = job.state
                if "step" in event:
                    job.last_event = event
                if job.state != "pausing" and event["state"] in {"running", "reconnecting"}:
                    job.state = event["state"]
                changed = job.state != previous
            if changed:
                self._observed_change()

        def observe_activity(activity):
            with self.lock:
                changed = job.activity != activity and job.state == "running"
                job.activity = activity
            if changed:
                self._observed_change()

        def spawned(process):
            with self.lock:
                job.process = process

        try:
            kernel = job.request.kernel
            options = SimpleNamespace(credential=None, probe=probes, once=False, kernel=kernel,
                                      analysis_only=job.request.analysis_only,
                                      kernel_data_dir=self.data_dir if kernel else None,
                                      resource_probe=[(row.probe, row.resource) for row in job.request.probes if row.resource],
                                      serial_probe=[(row.probe, row.serial) for row in job.request.probes if row.serial])
            with bench_link.station_transport(active.origin, active.tls, active.credential) as request:
                outcome = bench_link.worker(options, active.credential, request, stop_event=job.stop_event,
                                            publish=publish, native_spawn=spawned, observe_activity=observe_activity)
            if outcome in ("finished", "stopped"):
                state, error = outcome, None
        except bench_link.WorkerPaused:
            state, error = "paused", None
        except bench_link.WorkerOwned:
            error = "already_running"
        except bench_link.ResourceBindingsChanged:
            error = "device_binding_changed"
        except bench_link.CredentialRejected:
            error = "credential_rejected"
        except bench_link.StationUpdateRequired:
            error = "station_update_required"
        except stage_kernel.TerminationUnconfirmed:
            error = "native_exit_unconfirmed"
        except Exception:
            # Keep controller errors and local paths out of the status receipt.
            pass
        finally:
            with self.lock:
                job.state, job.error = state, error
            self._observed_change()

    @property
    def owned_threads(self):
        with self.lock:
            return [job.thread for job in self.executions.values() if job.thread is not None]

    @property
    def owned_processes(self):
        with self.lock:
            return [job.process for job in self.executions.values() if job.process is not None]

    def close(self):
        with self.lock:
            self.closing = True
            jobs = list(self.executions.values())
            for job in jobs:
                job.stop_event.set()
        deadline = monotonic() + 15
        for job in jobs:
            if job.active():
                job.thread.join(max(0, deadline - monotonic()))
        return {"status": "CLOSE_UNKNOWN" if any(job.active() or job.unconfirmed() for job in jobs) else "CLOSED"}
