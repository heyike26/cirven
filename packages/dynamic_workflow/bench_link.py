"""Cirven embedded bench transport for locally registered observations and isolated analysis."""
from argparse import ArgumentParser
from contextlib import ExitStack, closing, contextmanager
from functools import cache
from hashlib import sha256
from pathlib import Path
from time import sleep, time
from typing import Literal
import ipaddress
import json
import os
import re
import stat
import secrets
import sqlite3
import ssl
import tempfile
import uuid
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator
from typing_extensions import Annotated
from packages.dynamic_workflow.bench_serial import (
    Baud, LocalSerial, SerialBinding, SerialCommand, SerialExchange, SerialObservation, SerialProblem,
)


Role = Literal["upper", "lower"]
ClosureReason = Literal["expired", "revoked", "stopped"]
Identifier = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
Text = Annotated[str, StringConstraints(min_length=1, max_length=512)]
Value = Annotated[str, StringConstraints(max_length=4096)]
SHA = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
DispatchId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
CLAIM_SECONDS = 120
CONTACT_SAMPLE_SECONDS = 8
CONTACT_QUIET_SECONDS = 45
TERMINAL_STEPS = frozenset({"passed", "failed", "unconfirmed", "stopped", "blocked"})
REANALYSIS_HEADER = "X-Cirven-Bench-Reanalysis-Context"


class Rejected(ValueError):
    """The requested transition cannot be applied."""


class Unavailable(Rejected):
    """The peer can retry the same request after reconnecting."""


class WorkerOwned(Rejected):
    """A different local process already holds the station lock."""


class ResourceBindingsChanged(Rejected):
    """Unresolved work still belongs to a different local device binding."""


class WorkerPaused(Exception):
    """The owning desktop requested a local pause."""


class CredentialRejected(Rejected):
    """The controller denied the station credential."""


class StationUpdateRequired(Rejected):
    """The original claim is still open but requires recorded-answer support."""

    def __init__(self, claim):
        super().__init__("the original claim requires a station that supports recorded analysis answers")
        self.claim = claim


class DispatchClosed(Rejected):
    """An authenticated result reached a dispatch that has definitively closed."""

    def __init__(self, reason: ClosureReason):
        super().__init__("dispatch is no longer accepting results")
        self.reason = reason


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Question(Record):
    prompt: Text
    operator: Role
    kind: Literal["analysis", "resource", "hands_on"] = "resource"
    wait_seconds: int = Field(default=900, ge=1, le=86400)
    fallback: Text | None = None

    @model_validator(mode="after")
    def check_fallback(self):
        if not self.prompt.strip() or self.fallback is not None and not self.fallback.strip():
            raise ValueError("operator question and fallback must contain text")
        if self.fallback is not None and self.kind != "analysis":
            raise ValueError("resource and hands-on questions require an operator answer")
        return self


class Step(Record):
    id: Identifier
    role: Role
    probe: Identifier
    expected: Value
    serial_baud: Baud | None = Field(default=None, exclude_if=lambda value: value is None)
    serial_exchange: SerialExchange | None = Field(default=None, exclude_if=lambda value: value is None)
    after: list[Identifier] = Field(default_factory=list, max_length=32)
    execution: Literal["kernel_analysis"] | None = Field(default=None, exclude_if=lambda value: value is None)
    question: Question | None = None

    @model_validator(mode="after")
    def check_serial_expectation(self):
        if self.serial_exchange is not None and self.serial_baud is None:
            raise ValueError("serial exchange needs a planned baud rate")
        if self.serial_baud is not None and (
            not self.expected or "\n" in self.expected or "\r" in self.expected
            or len(self.expected.encode()) > (4061 if self.serial_exchange else 4094)
        ):
            raise ValueError("serial expectation must be one nonempty line without its ending")
        return self


class Plan(Record):
    steps: list[Step] = Field(min_length=1, max_length=128)

    def checked(self, *, require_both_roles=True):
        previous = set()
        for step in self.steps:
            if step.id in previous or len(set(step.after)) != len(step.after) or set(step.after) - previous:
                raise Rejected("step IDs must be unique and prerequisites must be earlier, distinct steps")
            previous.add(step.id)
        if require_both_roles and {step.role for step in self.steps} != {"upper", "lower"}:
            raise Rejected("the plan must include both upper and lower roles")
        return self


class Peer(Record):
    run: Identifier
    role: Role


class ResourceOffer(Record):
    id: Identifier
    probe: Identifier
    analysis_only: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)


class ResourceOffers(Record):
    state: Literal["ready", "waiting", "finished", "stopped"]
    steps: list[ResourceOffer] = Field(max_length=128)


class Claim(Peer):
    request_id: Identifier
    recover: bool = False
    choice: ResourceOffer | None = Field(default=None, exclude_if=lambda value: value is None)
    waiting_on: list[Identifier] | None = Field(default=None, max_length=128, exclude_if=lambda value: value is None)
    analysis_only: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)


class RecordedFrame(Record):
    value: Value
    sha256: SHA
    serial_observation: SerialObservation

    @model_validator(mode="after")
    def verify_frame(self):
        frame = self.serial_observation
        payload = self.value.encode()
        if (frame.exchange is None or b"\n" in payload or frame.ending == "lf" and payload.endswith(b"\r")):
            raise ValueError("a recorded exchange needs one complete reply")
        ending = b"\r\n" if frame.ending == "crlf" else b"\n"
        wire = frame.exchange.prefix() + payload + ending
        if len(wire) > 4096 or digest(wire) != self.sha256:
            raise ValueError("recorded reply does not match its digest")
        return self


class ExchangeClaim(Peer):
    request_id: Identifier
    step: Identifier
    dispatch: DispatchId


class CapturedReply(ExchangeClaim):
    frame: RecordedFrame


class CaptureStatus(ExchangeClaim):
    sha256: SHA
    status: Literal["live", "reported", "retained", "closed"]
    reason: ClosureReason | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def verify_status(self):
        if self.status == "retained" and self.reason != "expired":
            raise ValueError("retained capture requires an expired dispatch")
        if (self.reason is not None) != (self.status in {"retained", "closed"}):
            raise ValueError("only a closed dispatch has a closure reason")
        return self


class AnalysisInput(Record):
    question: Text
    input: Text
    kind: Literal["answer", "assumption"]


class Job(Record):
    id: Identifier
    probe: Identifier
    dispatch: DispatchId
    serial_baud: Baud | None = None
    serial_exchange: SerialExchange | None = None
    execution: Literal["kernel_analysis"] | None = None
    operator_input: Text | None = None
    operator_question: Text | None = None
    operator_input_kind: Literal["answer", "assumption"] | None = None
    continue_from: DispatchId | None = None
    file_observation_sha256: SHA | None = None
    recorded_frame: RecordedFrame | None = None
    reanalysis_context: list[AnalysisInput] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def check_continuation(self):
        if self.serial_exchange is not None and self.serial_baud is None:
            raise ValueError("serial exchange needs a planned baud rate")
        if (self.operator_question is None) != (self.operator_input_kind is None) or (
            self.operator_question is not None and (not self.execution or not self.operator_input)
        ):
            raise ValueError("planned analysis input requires its source and question")
        if self.recorded_frame is not None:
            frame = self.recorded_frame.serial_observation
            if (self.execution != "kernel_analysis" or self.serial_exchange is None or frame.baud != self.serial_baud
                    or frame.exchange.model_dump(exclude={"dispatch"}) != self.serial_exchange.model_dump()
                    or frame.exchange.dispatch == self.dispatch):
                raise ValueError("recorded reply is not for the original exchange and analysis")
        if self.continue_from and (not self.execution or not self.operator_input):
            raise ValueError("native continuation requires operator input")
        if self.file_observation_sha256 is not None and (not self.continue_from or self.serial_baud is not None):
            raise ValueError("file observation digest requires a file analysis continuation")
        if self.reanalysis_context is not None and (self.recorded_frame is None or self.continue_from):
            raise ValueError("previous answers can only start a fresh analysis of a recorded reply")
        return self


class ReceiptClosure(Peer):
    step: Identifier
    dispatch: DispatchId
    reason: ClosureReason


class Questions(Peer):
    include_supplements: bool = False


class AnswerLookup(Peer):
    step: Identifier
    question_id: SHA
    operation_id: Identifier
    supplement: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)


class Reply(Peer):
    step: Identifier
    text: Text
    question_id: SHA | None = None
    operation_id: Identifier | None = None
    supplement: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def check_identity(self):
        if ((self.question_id is None) != (self.operation_id is None)
                or self.supplement and self.operation_id is None):
            raise ValueError("question and operation identity are required together")
        if self.supplement and not self.text.strip():
            raise ValueError("supplement must contain text")
        return self


class Stop(Peer):
    reason: Text


class Analysis(Record):
    engine: Literal["opencode", "claude-code"]
    state: Literal["complete", "needs_input", "unconfirmed"]
    session_sha256: SHA | None = None
    text: Text | None = None

    @model_validator(mode="after")
    def check_transcript(self):
        if self.state != "unconfirmed" and (not self.session_sha256 or not self.text or not self.text.strip()):
            raise ValueError("native analysis must reference its session and output")
        if self.state == "unconfirmed" and (self.session_sha256 is not None or self.text is not None):
            raise ValueError("unconfirmed native output cannot report a result")
        return self


class Result(Peer):
    step: Identifier
    dispatch: Identifier
    value: Value | None = None
    sha256: SHA | None = None
    analysis: Analysis | None = None
    analysis_problem: Literal["kernel_missing_after_exchange"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    serial_observation: SerialObservation | None = Field(default=None, exclude_if=lambda value: value is None)
    serial_problem: SerialProblem | None = Field(default=None, exclude_if=lambda value: value is None)

    def receipt(self):
        if (self.value is None) != (self.sha256 is None):
            raise Rejected("the observation and its digest must be provided together")
        data = {"value": self.value, "sha256": self.sha256}
        wire = self.value.encode() if self.value is not None else None
        if self.serial_observation is not None:
            if (wire is None or b"\n" in wire or self.serial_problem or
                    self.serial_observation.ending == "lf" and wire.endswith(b"\r")):
                raise Rejected("serial evidence needs one complete line")
            ending = b"\r\n" if self.serial_observation.ending == "crlf" else b"\n"
            if exchange := self.serial_observation.exchange:
                wire = exchange.prefix() + wire
            wire += ending
            if len(wire) > 4096:
                raise Rejected("serial frame exceeds the observation limit")
            data["serial_observation"] = self.serial_observation.model_dump()
        if wire is not None and digest(wire) != self.sha256:
            raise Rejected("observation does not match its digest")
        if self.serial_problem is not None:
            if wire is not None:
                raise Rejected("a serial fault cannot report a completed observation")
            data["serial_problem"] = self.serial_problem
        if self.analysis:
            if self.value is None:
                raise Rejected("native analysis requires a captured local observation")
            data["analysis"] = self.analysis.model_dump()
        if self.analysis_problem is not None:
            if self.analysis or self.serial_observation is None or self.serial_observation.exchange is None:
                raise Rejected("missing kernel requires a captured device reply without an analysis")
            data["analysis_problem"] = self.analysis_problem
        return data


def digest(payload):
    return sha256(payload).hexdigest()


def render(data):
    return json.dumps(data, ensure_ascii=False, indent=2)


class Bench:
    def __init__(self, path):
        self.path = Path(path)

    @contextmanager
    def _transaction(self, run, *, write):
        if not self.path.is_file():
            raise Rejected("bench database has not been initialized")
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bench_runs'").fetchone()
            record = db.execute("SELECT body FROM bench_runs WHERE id=?", (run,)).fetchone() if table else None
            if record is None:
                raise Rejected("unknown run")
            state = json.loads(record[0])
            before = render(state) if write else None
            yield db, state
            if write and (result := render(state)) != before:
                db.execute("UPDATE bench_runs SET body=? WHERE id=?", (result, run))

    def _operation(self, run):
        return self._transaction(run, write=True)

    def read_scope(self, run):
        return self._transaction(run, write=False)

    @staticmethod
    def require_current(db, state):
        if binding := state.get("binding"):
            from packages.dynamic_workflow.stage_bench import binding_current

            if not binding_current(db, binding):
                raise Rejected("workflow test revision changed; the original bench run cannot continue")

    def start(self, plan):
        self.path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return self.start_in(db, plan, run=uuid.uuid4().hex)

    @staticmethod
    def scoped_retest(origin):
        origin = origin or {}
        return origin.get("kind") == "late_reply" or origin.get("scope") == "affected"

    @staticmethod
    def start_in(db, plan, *, run, binding=None, plan_sha256=None, operation_id=None,
                 retest_origin=None, reviewed_answer=None):
        now = time()
        steps = {}
        scoped = binding is not None and Bench.scoped_retest(retest_origin)
        for step in plan.checked(require_both_roles=not scoped).steps:
            item = step.model_dump(exclude={"question"})
            item.update(state="pending")
            if step.question is not None:
                item["question"] = {**step.question.model_dump(),
                                    "deadline": None if step.after else now + step.question.wait_seconds}
                if reviewed_answer is not None and retest_origin and step.id == retest_origin["step"]:
                    item["question"]["decision"] = {"kind": "answer", "text": reviewed_answer,
                                                    "operator": step.question.operator, "at": now,
                                                    "source": "supplement_review"}
            steps[step.id] = item
        state = {"run": run, "started_at": now, "credentials": {}, "steps": steps}
        if binding is not None:
            state.update(binding=binding, plan_sha256=plan_sha256, operation_id=operation_id)
        if retest_origin is not None:
            state["retest_origin"] = retest_origin
        db.execute("CREATE TABLE IF NOT EXISTS bench_runs(id TEXT PRIMARY KEY, body TEXT NOT NULL)")
        if binding is not None:
            db.execute("CREATE INDEX IF NOT EXISTS bench_stage_session ON bench_runs"
                       "(json_extract(body, '$.binding.stage_session_id'))")
        previous = db.execute("SELECT body FROM bench_runs WHERE id=?", (run,)).fetchone()
        if previous:
            stored = json.loads(previous[0])
            if (binding is None or stored.get("binding") != binding or stored.get("plan_sha256") != plan_sha256
                    or stored.get("retest_origin") != retest_origin):
                raise Rejected("operation is already bound to a different bench plan or workflow review")
            return run
        db.execute("INSERT INTO bench_runs VALUES (?,?)", (run, render(state)))
        return run

    def pair(self, run, role, path):
        token = secrets.token_urlsafe(32)
        peer = Peer(run=run, role=role)
        with self._operation(run) as (db, state):
            self.require_current(db, state)
            self._refresh(state, time())
            if role not in self.participants(state):
                raise Rejected("the role is not part of this bench plan")
            if any(step["role"] == role and step["state"] == "dispatched"
                   for step in state["steps"].values()):
                raise Rejected("the role still has an active dispatch")
            with open(path, "x", encoding="utf-8", opener=_private_file) as file:
                file.write(render({**peer.model_dump(), "token": token}))
            state["credentials"][role] = digest(token.encode())
        return peer.model_dump()

    def unpair(self, run, role):
        with self._operation(run) as (_, state):
            self.unpair_in(state, role)

    @staticmethod
    def unpair_in(state, role):
        state["credentials"].pop(role, None)
        for step in state["steps"].values():
            if step["role"] == role and step["state"] == "dispatched":
                step.update(state="unconfirmed", finished_at=time(), reason="role unpaired")

    @staticmethod
    def credential_version(state, role):
        value = state["credentials"].get(role)
        if value is not None:
            return digest(("cirven-bench-version-v1:" + value).encode())[:32]

    @staticmethod
    def _authenticate(state, peer, token):
        expected = state["credentials"].get(peer.role, "")
        if len(token) > 100 or not secrets.compare_digest(expected, digest(token.encode())):
            raise PermissionError("invalid bench credential")

    @staticmethod
    def _contact_rows(db, run):
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('bench_station_contact', 'bench_station_legacy_analysis')"
        )}
        if "bench_station_contact" not in tables:
            return {}
        contacts = {role: (version, seen, False) for role, version, seen in db.execute(
            "SELECT role, version, seen FROM bench_station_contact WHERE run=?", (run,),
        )}
        if "bench_station_legacy_analysis" in tables:
            for role, version, seen in db.execute(
                "SELECT role, version, seen FROM bench_station_legacy_analysis WHERE run=?", (run,),
            ):
                if contacts.get(role) == (version, seen, False):
                    contacts[role] = (version, seen, True)
        return contacts

    @classmethod
    def _contact_due(cls, db, state, role, now, *, reanalysis_context):
        version, seen, legacy = cls._contact_rows(db, state["run"]).get(role, (None, None, False))
        return (version != cls.credential_version(state, role) or seen is None
                or not 0 <= now - seen < CONTACT_SAMPLE_SECONDS or legacy != (not reanalysis_context))

    @classmethod
    def _record_contact(cls, db, state, role, now, *, reanalysis_context):
        if not cls._contact_due(db, state, role, now, reanalysis_context=reanalysis_context):
            return
        run = state["run"]
        version = cls.credential_version(state, role)
        db.execute("CREATE TABLE IF NOT EXISTS bench_station_contact ("
                   "run TEXT NOT NULL, role TEXT NOT NULL, version TEXT NOT NULL, seen REAL NOT NULL, "
                   "PRIMARY KEY(run,role))")
        db.execute("INSERT INTO bench_station_contact VALUES (?,?,?,?) ON CONFLICT(run,role) "
                   "DO UPDATE SET version=excluded.version, seen=excluded.seen", (run, role, version, now))
        # Keep the original four-column table writable by older controllers.
        # A diagnostic is valid only for the exact sampled contact.
        if not reanalysis_context:
            db.execute("CREATE TABLE IF NOT EXISTS bench_station_legacy_analysis ("
                       "run TEXT NOT NULL, role TEXT NOT NULL, version TEXT NOT NULL, seen REAL NOT NULL, "
                       "PRIMARY KEY(run,role))")
            db.execute("INSERT INTO bench_station_legacy_analysis VALUES (?,?,?,?) ON CONFLICT(run,role) "
                       "DO UPDATE SET version=excluded.version, seen=excluded.seen", (run, role, version, now))
        elif db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='bench_station_legacy_analysis'").fetchone():
            db.execute("DELETE FROM bench_station_legacy_analysis WHERE run=? AND role=?", (run, role))

    @classmethod
    def station_contacts(cls, db, state, steps):
        now = time()
        contacts = {}
        claims = {}
        if cls._has_claim_updates(db):
            claims = {role: (version, dispatch) for role, version, dispatch in db.execute(
                "SELECT role, version, dispatch FROM bench_station_claim_update WHERE run=?", (state["run"],),
            )}
        for role, (version, seen, legacy) in cls._contact_rows(db, state["run"]).items():
            if version != cls.credential_version(state, role):
                continue
            role_steps = [step for step in steps if step["role"] == role]
            active = "stop" not in state and any(step["state"] not in TERMINAL_STEPS for step in role_steps)
            status = "ended" if not active else "recent" if 0 <= now - seen < CONTACT_QUIET_SECONDS else "quiet"
            contact = {"state": status, "at": seen}
            dispatched = next((step for step in role_steps if step["state"] == "dispatched"), None)
            if active and dispatched is not None and claims.get(role) == (version, dispatched["dispatch"]):
                contact["analysis_upgrade_steps"] = [dispatched["id"]]
            elif legacy and status == "recent" and dispatched is None:
                needs_upgrade = [
                    step["id"] for step in cls._ready_steps(state, role_steps, now, reanalysis_context=True)
                    if cls._requires_reanalysis_context(step)
                ]
                if needs_upgrade:
                    contact["analysis_upgrade_steps"] = needs_upgrade
            contacts[role] = contact
        return contacts

    @staticmethod
    def _has_claim_updates(db):
        return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                          "AND name='bench_station_claim_update'").fetchone() is not None

    @classmethod
    def _refresh(cls, state, now):
        steps = state["steps"]
        for step in steps.values():
            if step["state"] == "dispatched" and step["expires"] <= now:
                step.update(state="unconfirmed", finished_at=step["expires"], reason="dispatch_expired")

        @cache
        def provisional(ident):
            step = steps[ident]
            if step["state"] != "passed":
                return frozenset()
            sources = set().union(*(provisional(dep) for dep in step["after"]))
            if any(cls.assumption_dispatch(step, question) for question in cls._questions(step)):
                sources.add(ident)
            return frozenset(sources)

        @cache
        def blocked(ident):
            step = steps[ident]
            if step["state"] == "pending":
                prerequisites = [dep for dep in step["after"] if blocked(dep)]
                if prerequisites:
                    step.update(state="blocked", blocked_by=prerequisites,
                                finished_at=max(steps[dep]["finished_at"] for dep in prerequisites))
                elif cls._starts_serial_exchange(step) and all(steps[dep]["state"] == "passed" for dep in step["after"]):
                    sources = set().union(*(provisional(dep) for dep in step["after"]))
                    if sources:
                        step.update(state="blocked", reason="serial_prerequisite_assumed", blocked_by=sorted(sources),
                                    finished_at=max(steps[dep]["finished_at"] for dep in step["after"]))
            return step["state"] in TERMINAL_STEPS and step["state"] != "passed"

        for ident, step in steps.items():
            blocked(ident)
            question = step.get("question")
            if step["state"] != "pending" or not question:
                continue
            decision = question.get("decision", {})
            if decision.get("kind") == "assumption" and cls.assumption_dispatch(step, question) is None:
                # Earlier versions could persist deadline expiry before any claim.
                question.pop("decision")
            if "decision" in question:
                continue
            if question["deadline"] is None and all(
                state["steps"][dep]["state"] == "passed" for dep in step["after"]
            ):
                ready_at = max(state["steps"][dep]["finished_at"] for dep in step["after"])
                question["deadline"] = ready_at + question["wait_seconds"]

    @staticmethod
    def _answered_analysis_attempt(step):
        previous = step.get("earlier_attempts", [])
        decision = step.get("question", {}).get("decision", {})
        if (step.get("execution") == "kernel_analysis" and previous and decision.get("kind") == "answer"
                and (previous[-1].get("receipt", {}).get("analysis") or {}).get("state") == "needs_input"):
            return previous[-1]

    @classmethod
    def _starts_serial_exchange(cls, step):
        return (step.get("serial_exchange") and not step.get("analysis_recoveries")
                and cls._answered_analysis_attempt(step) is None)

    @staticmethod
    def _fallback_at(step):
        question = step.get("question", {})
        if not step.get("serial_exchange") and question.get("fallback") is not None:
            return question["deadline"]

    @classmethod
    def _ready_steps(cls, state, steps, now, *, reanalysis_context):
        return [step for step in steps if step["state"] == "pending"
                and all(state["steps"][dep]["state"] == "passed" for dep in step["after"])
                and (not step.get("question") or "decision" in step["question"]
                     or ((due := cls._fallback_at(step)) is not None and due <= now))
                and (reanalysis_context or not cls._requires_reanalysis_context(step))]

    @staticmethod
    def _offer(step):
        offer = {"id": step["id"], "probe": step["probe"]}
        if step.get("analysis_recoveries"):
            offer["analysis_only"] = True
        return offer

    def ready(self, request, token, *, reanalysis_context=True):
        with self.read_scope(request.run) as (db, state):
            self._authenticate(state, request, token)
            self.require_current(db, state)
            now = time()
            self._refresh(state, now)
            if "stop" in state:
                return {"state": "stopped", "steps": []}
            steps = [step for step in state["steps"].values() if step["role"] == request.role]
            if all(step["state"] in TERMINAL_STEPS for step in steps):
                return {"state": "finished", "steps": []}
            offers = [] if any(step["state"] == "dispatched" for step in steps) else [
                self._offer(step) for step in self._ready_steps(state, steps, now, reanalysis_context=reanalysis_context)
            ]
            due = self._contact_due(db, state, request.role, now, reanalysis_context=reanalysis_context)
        if due:
            with self._operation(request.run) as (db, state):
                self._authenticate(state, request, token)
                self.require_current(db, state)
                if "stop" in state:
                    return {"state": "stopped", "steps": []}
                self._record_contact(db, state, request.role, time(), reanalysis_context=reanalysis_context)
        return {"state": "ready" if offers else "waiting", "steps": offers}

    def claim(self, request, token, *, reanalysis_context=True):
        with self._operation(request.run) as (db, state):
            result = self._claim(db, state, request, token, reanalysis_context=reanalysis_context)
        if isinstance(result, StationUpdateRequired):
            raise result
        return result

    def _claim(self, db, state, request, token, *, reanalysis_context):
        self._authenticate(state, request, token)
        self.require_current(db, state)
        now = time()
        self._refresh(state, now)
        if "stop" in state:
            return {"state": "stopped"}
        steps = [step for step in state["steps"].values() if step["role"] == request.role]
        if any(step["state"] not in TERMINAL_STEPS for step in steps):
            self._record_contact(db, state, request.role, now, reanalysis_context=reanalysis_context)
        for step in steps:
            if step.get("claim_id") == request.request_id:
                if step["state"] == "dispatched":
                    offer = self._offer(step)
                    if (request.analysis_only and not offer.get("analysis_only") or
                            request.choice and request.choice.model_dump() != offer):
                        raise Rejected("the previous claim belongs to a different step or probe")
                    job = self._dispatch(step)
                    if "reanalysis_context" in job:
                        if not reanalysis_context:
                            # Return the conflict to commit diagnostics while keeping the claim open.
                            db.execute("CREATE TABLE IF NOT EXISTS bench_station_claim_update ("
                                       "run TEXT NOT NULL, role TEXT NOT NULL, version TEXT NOT NULL, "
                                       "dispatch TEXT NOT NULL, PRIMARY KEY(run,role))")
                            db.execute(
                                "INSERT INTO bench_station_claim_update VALUES (?,?,?,?) "
                                "ON CONFLICT(run,role) DO UPDATE SET version=excluded.version,"
                                "dispatch=excluded.dispatch WHERE version!=excluded.version OR dispatch!=excluded.dispatch",
                                (request.run, request.role, self.credential_version(state, request.role), job["dispatch"]),
                            )
                            return StationUpdateRequired(ExchangeClaim(
                                run=request.run, role=request.role, request_id=request.request_id,
                                step=job["id"], dispatch=job["dispatch"],
                            ))
                        if self._has_claim_updates(db):
                            db.execute("DELETE FROM bench_station_claim_update WHERE run=? AND role=? AND dispatch=?",
                                       (request.run, request.role, job["dispatch"]))
                    return job
                if request.recover:
                    return {"state": "previous_claim_closed"}
                raise Rejected("claim already finished or no longer confirmed")
            if any(earlier["claim_id"] == request.request_id for earlier in step.get("earlier_attempts", [])):
                if request.recover:
                    return {"state": "previous_claim_closed"}
                raise Rejected("claim already belongs to an earlier attempt")
        if any(step["state"] == "dispatched" for step in steps):
            return None
        waiting = set(request.waiting_on or [])
        for step in self._ready_steps(state, steps, now, reanalysis_context=reanalysis_context):
            offer = self._offer(step)
            if request.analysis_only and not offer.get("analysis_only"):
                continue
            if step["id"] in waiting:
                step.setdefault("resource_wait_at", now)
                continue
            if request.choice and request.choice.model_dump() != offer:
                continue
            if request.choice is None and request.waiting_on is not None:
                continue
            step.pop("resource_wait_at", None)
            step.update(state="dispatched", dispatch=uuid.uuid4().hex, claim_id=request.request_id,
                        started_at=now, expires=now + CLAIM_SECONDS)
            if step.get("serial_exchange"):
                step["dispatch_credential_version"] = self.credential_version(state, request.role)
            question = step.get("question")
            if question and "decision" not in question:
                question["decision"] = {"kind": "assumption", "text": question["fallback"],
                                        "at": question["deadline"], "dispatched_at": now,
                                        "dispatch": step["dispatch"]}
            return self._dispatch(step)
        if all(step["state"] in TERMINAL_STEPS for step in steps):
            return {"state": "finished"}
        return None


    @staticmethod
    def _dispatch(step):
        dispatch = {key: step[key] for key in ("id", "probe", "dispatch")}
        for key in ("serial_baud", "serial_exchange"):
            if key in step:
                dispatch[key] = step[key]
        if step.get("execution") == "kernel_analysis":
            dispatch["execution"] = "kernel_analysis"
            question = step.get("question", {})
            decision = question.get("decision")
            if decision and question.get("kind") == "analysis" and "wait_seconds" in question:
                dispatch.update(operator_input=decision["text"], operator_question=question["prompt"],
                                operator_input_kind=decision["kind"])
            elif decision and question["operator"] == step["role"]:
                dispatch["operator_input"] = decision["text"]
            if previous := Bench._answered_analysis_attempt(step):
                dispatch["continue_from"] = previous["dispatch"]
                if step.get("serial_baud") is None:
                    dispatch["file_observation_sha256"] = previous["receipt"]["sha256"]
            if attempts := step.get("analysis_recoveries"):
                recovery = attempts[-1]
                source = Bench._earlier_attempt(step, recovery.get("frame_source_dispatch", recovery["source_dispatch"]))
                dispatch["recorded_frame"] = Bench._recorded_frame(source["receipt"]).model_dump()
                if recovery.get("resume_from"):
                    dispatch.setdefault("continue_from", recovery["resume_from"])
                if Bench._fresh_reanalysis(step):
                    for name in ("operator_input", "operator_question", "operator_input_kind"):
                        dispatch.pop(name, None)
                    if context := Bench._reanalysis_context(step):
                        dispatch["reanalysis_context"] = context
        return dispatch

    @classmethod
    def _fresh_reanalysis(cls, step):
        attempts = step.get("analysis_recoveries")
        return (bool(attempts) and attempts[-1].get("mode") == "fresh"
                and not attempts[-1].get("resume_from") and cls._answered_analysis_attempt(step) is None)

    @classmethod
    def _requires_reanalysis_context(cls, step):
        return cls._fresh_reanalysis(step) and bool(cls._reanalysis_context(step))

    @classmethod
    def _reanalysis_context(cls, step):
        context = []
        for question in cls._questions(step):
            decision = question.get("decision")
            if decision and (question["operator"] == step["role"]
                             or question["kind"] == "analysis" and "wait_seconds" in question):
                context.append(AnalysisInput(question=question["prompt"], input=decision["text"],
                                             kind=decision["kind"]).model_dump())
        return context

    @staticmethod
    def _recorded_frame(receipt):
        return RecordedFrame.model_validate({key: receipt.get(key) for key in RecordedFrame.model_fields})

    @staticmethod
    def _earlier_attempt(step, dispatch):
        return next(item for item in step["earlier_attempts"] if item["dispatch"] == dispatch)

    @classmethod
    def _analysis_recovery_source(cls, step):
        if (step["state"] != "unconfirmed" or step.get("execution") != "kernel_analysis"
                or step.get("serial_exchange") is None):
            return None
        if step.get("reason") in {"kernel_missing_after_exchange", "native_turn_unconfirmed"}:
            if step.get("receipt", {}).get("serial_observation") is not None:
                return step["dispatch"]
            return None
        if step.get("reason") != "dispatch_expired" or "receipt" in step:
            return None
        try:
            job = cls._dispatch(step)
            verified = job.get("recorded_frame")
            if verified is None and (previous := job.get("continue_from")):
                verified = cls._earlier_attempt(step, previous)["receipt"]
            if verified is None:
                return None
            frame = cls._recorded_frame(verified)
            observed = frame.serial_observation
            if (observed.baud != step["serial_baud"]
                    or observed.exchange.model_dump(exclude={"dispatch"}) != step["serial_exchange"]):
                return None
            original = cls._earlier_attempt(step, observed.exchange.dispatch)
            if cls._recorded_frame(original["receipt"]) == frame:
                return original["dispatch"]
        except (ValidationError, KeyError, StopIteration):
            return None

    @classmethod
    def recover_analysis(cls, state, ident, dispatch, now):
        cls._refresh(state, now)
        step = state["steps"].get(ident)
        if ("stop" in state or step is None or step.get("dispatch") != dispatch
                or (frame_source := cls._analysis_recovery_source(step)) is None):
            raise Rejected("这次派发没有可恢复的分析。请刷新原步骤。")
        original_job = cls._dispatch(step)
        expired = step["reason"] == "dispatch_expired"
        prior_keys = ("dispatch", "claim_id", "started_at", "finished_at", "expires", "reason")
        if not expired:
            source = cls._recorded_frame(step["receipt"])
            frame = source.serial_observation
            if frame.baud != step["serial_baud"] or frame.exchange.model_dump(exclude={"dispatch"}) != step["serial_exchange"]:
                raise Rejected("原回帧与探针计划不一致。")
            verified = original_job.get("recorded_frame")
            if verified is None and "continue_from" in original_job:
                verified = cls._recorded_frame(cls._earlier_attempt(step, original_job["continue_from"])["receipt"]).model_dump()
            if (verified is not None and source.model_dump() != verified
                    or verified is None and frame.exchange.dispatch != dispatch):
                raise Rejected("原回帧与派发记录不一致。")
            prior_keys += ("receipt",)
        prior = {key: step.pop(key) for key in prior_keys}
        step.setdefault("earlier_attempts", []).append({**prior, "outcome": "unconfirmed"})
        recovery = {"source_dispatch": dispatch, "at": now}
        attempts = step.setdefault("analysis_recoveries", [])
        if expired:
            recovery.update(mode="fresh", frame_source_dispatch=frame_source)
        elif prior["reason"] == "native_turn_unconfirmed":
            # A retry must not send the same input into a native session with unknown completion.
            recovery["mode"] = "fresh"
        elif previous := original_job.get("continue_from"):
            recovery["resume_from"] = previous
        elif attempts and attempts[-1].get("mode") == "fresh":
            # The previous fresh dispatch never launched; it still needs the full answer history.
            recovery["mode"] = "fresh"
        attempts.append(recovery)
        step["state"] = "pending"

        # Reconsider dependents that were blocked by this step. Other failures still block them.
        reopened = {ident}
        for candidate in state["steps"].values():
            if candidate["state"] == "blocked" and reopened.intersection(candidate["blocked_by"]):
                reopened.add(candidate["id"])
                candidate["state"] = "pending"
                candidate.pop("blocked_by")
                candidate.pop("finished_at")
        cls._refresh(state, now)
        return recovery

    def submit(self, submission, token):
        receipt = submission.receipt()
        with self._operation(submission.run) as (db, state):
            self._authenticate(state, submission, token)
            self.require_current(db, state)
            step = state["steps"].get(submission.step)
            if step is None or step["role"] != submission.role:
                raise Rejected("receipt does not match the active role, step and dispatch")
            if step.get("dispatch") != submission.dispatch:
                for prior in step.get("earlier_attempts", []):
                    if prior["dispatch"] == submission.dispatch:
                        if "receipt" not in prior and prior.get("reason") == "dispatch_expired":
                            raise DispatchClosed("expired")
                        if prior.get("receipt") != receipt:
                            raise Rejected("a different receipt was already stored")
                        return prior.get("outcome", "waiting_for_operator")
                raise Rejected("receipt does not match the active role, step and dispatch")
            if "receipt" in step:
                if step["receipt"] != receipt:
                    raise Rejected("a different receipt was already stored")
                return "waiting_for_operator" if step["state"] == "stopped" else step["state"]
            now = time()
            try:
                self._require_open_dispatch(state, step, now)
            except DispatchClosed as closed:
                if closed.reason != "expired" or not self._retain_expired_frame(state, step, receipt, now):
                    raise
            else:
                return self._accept_open_receipt(step, submission, receipt, now)
        # Retention commits in the controller transaction before the existing closure acknowledgement.
        raise DispatchClosed("expired")

    def recover_capture(self, capture, token):
        with self._operation(capture.run) as (db, state):
            self._authenticate(state, capture, token)
            self.require_current(db, state)
            step = state["steps"].get(capture.step)
            if not step or step["role"] != capture.role:
                raise Rejected("capture does not match the original station step")
            frame = capture.frame.model_dump()
            if capture.frame.serial_observation.exchange.dispatch != capture.dispatch:
                raise Rejected("saved device reply has a different dispatch")

            def acknowledgement(status, reason=None):
                return CaptureStatus(**capture.model_dump(exclude={"frame"}), sha256=capture.frame.sha256,
                                     status=status, reason=reason).model_dump()

            for attempt in (*step.get("earlier_attempts", ()), step):
                if (attempt.get("dispatch"), attempt.get("claim_id")) == (capture.dispatch, capture.request_id):
                    break
            else:
                raise Rejected("capture does not match the original claim and dispatch")
            if accepted := attempt.get("receipt"):
                if {key: accepted.get(key) for key in frame} != frame:
                    raise Rejected("saved capture conflicts with the previously received frame")
                return acknowledgement("reported")
            if attempt is not step:
                raise Rejected("the earlier dispatch has no matching accepted frame")

            job = self._dispatch(step)
            if (not step.get("serial_exchange") or job.get("continue_from") or job.get("recorded_frame")
                    or capture.frame.serial_observation.baud != step["serial_baud"]
                    or capture.frame.serial_observation.exchange.model_dump() != {
                        **step["serial_exchange"], "dispatch": capture.dispatch
                    }):
                raise Rejected("saved capture is not from the original device exchange")
            now = time()
            try:
                self._require_open_dispatch(state, step, now)
            except DispatchClosed as closed:
                if closed.reason == "expired" and self._retain_expired_frame(state, step, frame, now):
                    return acknowledgement("retained", closed.reason)
                return acknowledgement("closed", closed.reason)
            return acknowledgement("live")

    @classmethod
    def _late_frame_exchange(cls, state, step):
        version = step.get("dispatch_credential_version")
        if ("stop" not in state and cls._starts_serial_exchange(step)
                and step.get("dispatch") and version and version == cls.credential_version(state, step["role"])):
            return {**step["serial_exchange"], "dispatch": step["dispatch"]}

    @classmethod
    def awaiting_late_frame(cls, state):
        return any(step["state"] == "unconfirmed" and step.get("reason") == "dispatch_expired"
                   and "receipt" not in step and "late_observation" not in step
                   and cls._late_frame_exchange(state, step) for step in state["steps"].values())

    def _retain_expired_frame(self, state, step, receipt, now):
        observation = receipt.get("serial_observation", {})
        proof = observation.get("exchange")
        planned = self._late_frame_exchange(state, step)
        if not proof or not planned:
            return False
        if proof != planned or observation["baud"] != step["serial_baud"]:
            raise Rejected("late serial reply does not match the original request and dispatch")
        frame = self._recorded_frame(receipt).model_dump()
        existing = step.get("late_observation")
        if existing is not None:
            if existing["frame"] != frame:
                raise Rejected("a different late serial reply was already stored")
        else:
            step["late_observation"] = {"dispatch": step["dispatch"], "received_at": now, "frame": frame}
            if step["state"] == "dispatched":
                step.update(state="unconfirmed", finished_at=step["expires"], reason="dispatch_expired")
        return True

    def _accept_open_receipt(self, step, submission, receipt, now):
        value = receipt["value"]
        analysis = submission.analysis
        baud = step.get("serial_baud")
        job = self._dispatch(step)
        continuation = job.get("continue_from")
        recorded = job.get("recorded_frame")
        if recorded is not None and {key: receipt.get(key) for key in recorded} != recorded:
            raise Rejected("recovered analysis must use the exact recorded reply")
        exchange = step.get("serial_exchange")
        if submission.serial_observation is not None:
            if submission.serial_observation.baud != baud:
                raise Rejected("serial evidence does not match the plan baud")
            proof = submission.serial_observation.exchange
            if exchange is not None or proof is not None:
                if recorded:
                    expected = recorded["serial_observation"]["exchange"]
                elif continuation:
                    expected = self._earlier_attempt(step, continuation)["receipt"]["serial_observation"].get("exchange")
                else:
                    expected = {**exchange, "dispatch": submission.dispatch} if exchange else None
                if proof is None or proof.model_dump() != expected:
                    raise Rejected("serial reply does not match the planned request and dispatch")
        elif baud is not None and value is not None:
            raise Rejected("serial step requires a serial frame")
        if submission.serial_problem and baud is None:
            raise Rejected("serial fault does not match the planned source")
        needs_analysis = step.get("execution") == "kernel_analysis"
        has_analysis_reply = analysis is not None or submission.analysis_problem is not None
        if has_analysis_reply and not needs_analysis or needs_analysis and value is not None and not has_analysis_reply:
            raise Rejected("receipt does not satisfy the requested execution mode")
        if submission.serial_problem == "exchange_unconfirmed" and exchange is None:
            raise Rejected("serial exchange fault does not match the planned source")
        if continuation and has_analysis_reply:
            original = self._earlier_attempt(step, continuation)["receipt"]
            keys = ("value", "sha256", "serial_observation")
            if any(receipt.get(key) != original.get(key) for key in keys):
                source = "serial frame" if baud is not None else "file observation"
                raise Rejected(f"analysis continuation requires the original {source}")
            prior_analysis = original["analysis"]
            if analysis and analysis.state != "unconfirmed" and (analysis.session_sha256, analysis.engine) != (
                prior_analysis["session_sha256"], prior_analysis["engine"]
            ):
                raise Rejected("analysis belongs to a different native session")
        elif recorded and analysis and analysis.session_sha256:
            recovery = step["analysis_recoveries"][-1]
            if recovery.get("mode") == "fresh" and any(
                (entry.get("receipt", {}).get("analysis") or {}).get("session_sha256") == analysis.session_sha256
                for entry in step["earlier_attempts"]
            ):
                raise Rejected("fresh analysis must not reuse a previous native session")
        outcome = "passed" if value == step["expected"] else "failed"
        prompt = None
        if submission.serial_problem == "exchange_unconfirmed":
            outcome = "unconfirmed"
            step["reason"] = "serial_exchange_unconfirmed"
        elif value is None and continuation:
            outcome = "unconfirmed"
            step["reason"] = "native_resume_observation_missing"
        elif value is None:
            if exchange is not None and submission.serial_problem == "configuration":
                prompt = f"串口探针 {step['probe']} 未启动问答。请核对本机指令名称与内容、波特率及所需内核，再确认复测。"
            elif baud is not None:
                prompt = f"串口探针 {step['probe']} 未取得完整读数。请核对本机端口、波特率和发送内容，再确认复测。"
            else:
                prompt = f"请在本机登记或检查探针 {step['probe']} 与执行配置，然后确认可以重新读取。"
        elif analysis and analysis.state == "needs_input":
            prompt = analysis.text
        elif submission.analysis_problem is not None:
            outcome = "unconfirmed"
            step["reason"] = submission.analysis_problem
        elif analysis and analysis.state == "unconfirmed":
            outcome = "unconfirmed"
            step["reason"] = "native_turn_unconfirmed"
        if prompt is not None:
            outcome = "waiting_for_operator"
            if question := step.get("question"):
                step.setdefault("question_history", []).append(question)
            step["question"] = {"operator": step["role"], "kind": "analysis" if analysis else "resource",
                                "deadline": None, "fallback": None, "prompt": prompt}
        step.update(state=outcome, receipt=receipt, finished_at=now)
        return outcome

    @staticmethod
    def _require_open_dispatch(state, step, now):
        if step["state"] == "dispatched":
            if step["expires"] <= now:
                raise DispatchClosed("expired")
            return
        if step["state"] == "unconfirmed":
            if step.get("reason") == "dispatch_expired":
                raise DispatchClosed("expired")
            if step.get("reason") == "role unpaired":
                raise DispatchClosed("revoked")
            if "stop" in state:
                raise DispatchClosed("stopped")
        raise Rejected("dispatch is no longer accepting results")

    @staticmethod
    def participants(state):
        steps = state["steps"].values()
        return {step["role"] for step in steps} | {
            question["operator"] for step in steps for question in Bench._questions(step)
        }

    @staticmethod
    def _question_id(step, question, index=None):
        if index is None:
            index = len(step.get("question_history", []))
        basis = [step["id"], index, question["operator"], question["prompt"]]
        return digest(render(basis).encode())

    @staticmethod
    def _questions(step):
        yield from step.get("question_history", [])
        if question := step.get("question"):
            yield question

    @staticmethod
    def assumption_dispatch(step, question):
        decision = question.get("decision", {})
        if decision.get("kind") != "assumption":
            return None
        # Older runs kept the timestamps on the attempt only.
        attempts = [*step.get("earlier_attempts", []), step]
        if dispatch := decision.get("dispatch"):
            return next((attempt for attempt in attempts if attempt.get("dispatch") == dispatch), None)
        return next((attempt for attempt in attempts
                     if "dispatch" in attempt and attempt["started_at"] >= decision["at"]), None)

    @classmethod
    def _supplement_questions(cls, step, role):
        for index, question in enumerate(cls._questions(step)):
            if question["operator"] == role and "supplement" not in question:
                dispatch = cls.assumption_dispatch(step, question)
                if dispatch is not None:
                    yield cls._question_id(step, question, index), question, dispatch

    @staticmethod
    def _pending_question(step, role):
        question = step.get("question")
        if (question and question["operator"] == role and "decision" not in question
                and (step["state"] == "waiting_for_operator"
                     or (step["state"] == "pending" and question["deadline"] is not None))):
            return question

    @classmethod
    def _recorded_answer(cls, state, lookup):
        for step in state["steps"].values():
            for question in cls._questions(step):
                for name in ("decision", "supplement"):
                    entry = question.get(name, {})
                    if entry.get("operation_id") != lookup.operation_id or entry.get("operator") != lookup.role:
                        continue
                    if (step["id"] != lookup.step or entry.get("question_id") != lookup.question_id
                            or bool(lookup.supplement) != (name == "supplement")):
                        raise Rejected("answer operation is bound to another question")
                    return entry

    def answer_status(self, lookup, token):
        with self.read_scope(lookup.run) as (db, state):
            self._authenticate(state, lookup, token)
            if self._recorded_answer(state, lookup):
                return {"status": "recorded"}
            self.require_current(db, state)
            self._refresh(state, time())
            step = state["steps"].get(lookup.step, {})
            if lookup.supplement:
                pending = "stop" not in state and any(
                    ident == lookup.question_id for ident, _, _ in self._supplement_questions(step, lookup.role))
            else:
                question = self._pending_question(step, lookup.role)
                pending = question and self._question_id(step, question) == lookup.question_id
            return {"status": "pending" if pending else "closed"}

    def answer(self, reply, token):
        with self._operation(reply.run) as (db, state):
            self._authenticate(state, reply, token)
            acknowledged = {"step": reply.step, "answered": True}
            if reply.supplement:
                acknowledged["supplement"] = True
            if reply.operation_id:
                acknowledged.update(operation_id=reply.operation_id, question_id=reply.question_id)
                if prior := self._recorded_answer(state, reply):
                    if prior["text"] != reply.text:
                        raise Rejected("answer operation is bound to another response")
                    return acknowledged
            self.require_current(db, state)
            now = time()
            self._refresh(state, now)
            step = state["steps"].get(reply.step, {})
            if reply.supplement:
                if "stop" not in state:
                    for ident, question, dispatch in self._supplement_questions(step, reply.role):
                        if ident == reply.question_id:
                            question["supplement"] = {"question_id": ident, "operation_id": reply.operation_id,
                                                      "dispatch": dispatch["dispatch"], "operator": reply.role,
                                                      "text": reply.text, "at": now}
                            return acknowledged
                raise Rejected("this question is not accepting a supplement")
            question = self._pending_question(step, reply.role)
            if not question or reply.question_id and self._question_id(step, question) != reply.question_id:
                raise Rejected("question is no longer pending for this operator")
            decision = {"kind": "answer", "operator": reply.role, "text": reply.text, "at": now}
            if reply.operation_id:
                decision.update(operation_id=reply.operation_id, question_id=reply.question_id)
            question["decision"] = decision
            if step["state"] == "waiting_for_operator":
                attempt = {key: step.pop(key) for key in (
                    "dispatch", "claim_id", "started_at", "finished_at", "expires", "receipt",
                )}
                attempt.update(outcome="waiting_for_operator", question_index=len(step.get("question_history", [])))
                step.setdefault("earlier_attempts", []).append(attempt)
                step["state"] = "pending"
            return acknowledged

    def questions(self, peer, token):
        with self._operation(peer.run) as (db, state):
            self._authenticate(state, peer, token)
            self.require_current(db, state)
            self._refresh(state, time())
            steps = state["steps"].values()
            pending = [{"step": step["id"], "prompt": question["prompt"],
                        "deadline": self._fallback_at(step),
                        "question_id": self._question_id(step, question)}
                       for step in steps if (question := self._pending_question(step, peer.role))]
            if getattr(peer, "include_supplements", False) and "stop" not in state:
                pending.extend({"step": step["id"], "prompt": question["prompt"], "deadline": None,
                                "question_id": ident, "supplement": True}
                               for step in steps for ident, question, _ in self._supplement_questions(step, peer.role))
            return pending[:128]

    def stop(self, request, token):
        with self._operation(request.run) as (db, state):
            self._authenticate(state, request, token)
            self.require_current(db, state)
            if "stop" not in state:
                now = time()
                self._refresh(state, now)
                state["stop"] = {"role": request.role, "reason": request.reason, "at": now}
                for step in state["steps"].values():
                    if step["state"] in {"pending", "waiting_for_operator", "dispatched"}:
                        step.update(state="unconfirmed" if step["state"] == "dispatched" else "stopped",
                                    finished_at=now)
            return state["stop"]

    def report(self, run):
        with self.read_scope(run) as (db, state):
            observed = self.summarize(state)
            try:
                self.require_current(db, state)
            except Rejected:
                contacts = {}
            else:
                contacts = self.station_contacts(db, state, observed["steps"])
            return {**observed, "station_contacts": contacts}

    @staticmethod
    def summarize(state, *, refresh=True):
        if refresh:
            Bench._refresh(state, time())
        steps = []
        for stored in state["steps"].values():
            step = {key: value for key, value in stored.items() if key != "dispatch_credential_version"}
            if "stop" not in state and (source := Bench._analysis_recovery_source(step)) is not None:
                step["analysis_recovery_available"] = True
                if source != step["dispatch"]:
                    step["analysis_recovery_frame_dispatch"] = source
            steps.append(step)
        decisions = []
        supplements = []
        for step in steps:
            for question in Bench._questions(step):
                if dispatch := Bench.assumption_dispatch(step, question):
                    decisions.append({"step": step["id"], "operator": question["operator"], "prompt": question["prompt"],
                                      **question["decision"], "dispatched_at": dispatch["started_at"]})
                if item := question.get("supplement"):
                    supplements.append({"step": step["id"], "prompt": question["prompt"],
                                        "assumption": question["decision"]["text"], **item})
        statuses = {step["state"] for step in steps}
        if "stop" in state:
            verdict = "stopped"
        elif statuses == {"passed"}:
            verdict = "conditional" if decisions else "passed"
        elif "failed" in statuses:
            verdict = "failed"
        elif statuses.intersection({"waiting_for_operator", "unconfirmed"}) or any(
            step.get("reason") == "serial_prerequisite_assumed"
            or (step["state"] == "pending" and step.get("question") and step["question"]["deadline"] is not None
                and "decision" not in step["question"]) for step in steps
        ):
            verdict = "waiting"
        else:
            verdict = "incomplete"
        return {"run": state["run"], "verdict": verdict, "assumptions": decisions, "steps": steps,
                "paired_roles": sorted(state["credentials"]),
                **({"participants": sorted(Bench.participants(state))}
                   if Bench.scoped_retest(state.get("retest_origin")) else {}),
                **({"supplements": supplements} if supplements else {}),
                **({"stop": state["stop"]} if "stop" in state else {})}


def _private_file(path, flags):
    return os.open(path, flags, 0o600)


class Credential(Peer):
    token: Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{43}$")]


def _probe_file_version(info):
    return (stat.S_IFMT(info.st_mode), info.st_dev, info.st_ino,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def read_probe(path):
    """Capture a bounded, stable snapshot of a file selected locally by the operator."""
    flag = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        selected = os.stat(path)
        if not stat.S_ISREG(selected.st_mode) or not selected.st_ino or selected.st_size > 4096:
            return {}
        version = _probe_file_version(selected)
        with os.fdopen(os.open(path, flag), "rb") as file:
            fd = file.fileno()
            if _probe_file_version(os.fstat(fd)) != version:
                return {}
            data = file.read(4097)
            # An open handle can outlive replacement of the configured path.
            if (len(data) != selected.st_size or _probe_file_version(os.stat(path)) != version
                    or _probe_file_version(os.fstat(fd)) != version):
                return {}
        return {"value": data.decode("utf-8"), "sha256": digest(data)}
    except (OSError, UnicodeError):
        return {}


def _saved_analysis_observation(attempt, job, peer):
    try:
        with (attempt / "observation").open("rb") as file:
            snapshot = json.loads(file.read(32769))
        if not isinstance(snapshot, dict) or set(snapshot) not in (
            {"value", "sha256"}, {"value", "sha256", "serial_observation"},
        ):
            return {}
        result = Result(**peer.model_dump(), step=job["id"], dispatch=job["dispatch"], **snapshot)
        if result.value is not None and (result.serial_observation is None) == (job.get("serial_baud") is None):
            result.receipt()
            return snapshot
    except (OSError, ValueError):
        pass
    return {}


def app_for(bench, *, only_run=None):
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def register(name, schema, action, *, dispatch=False):
        async def endpoint(request: Request):
            authorization = request.headers.get("authorization", "")
            if not authorization.startswith("Bearer ") or len(authorization) != 50:
                return JSONResponse({"error": "invalid bench credential"}, status_code=401)
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > 32 * 1024:
                    return JSONResponse({"error": "request too large"}, status_code=413)
                body.extend(chunk)
            from starlette.concurrency import run_in_threadpool

            try:
                payload = schema.model_validate_json(body)
                if only_run is not None and payload.run != only_run:
                    raise PermissionError("invalid bench credential")
                if dispatch:
                    supported = request.headers.get(REANALYSIS_HEADER) == "1"
                    return await run_in_threadpool(action, payload, authorization[7:], reanalysis_context=supported)
                return await run_in_threadpool(action, payload, authorization[7:])
            except PermissionError:
                return JSONResponse({"error": "invalid bench credential"}, status_code=401)
            except ValidationError:
                return JSONResponse({"error": "invalid bench request"}, status_code=422)
            except DispatchClosed as exc:
                closed = ReceiptClosure(run=payload.run, role=payload.role, step=payload.step,
                                        dispatch=payload.dispatch, reason=exc.reason)
                return JSONResponse({"error": str(exc), "closed_receipt": closed.model_dump()}, status_code=409)
            except StationUpdateRequired as exc:
                return JSONResponse({"error": str(exc), "station_update": exc.claim.model_dump()}, status_code=409)
            except Rejected as exc:
                return JSONResponse({"error": str(exc)}, status_code=409)

        app.add_api_route(f"/bench/v1/{name}", endpoint, methods=["POST"], name=name)

    register("ready", Peer, bench.ready, dispatch=True)
    register("claim", Claim, bench.claim, dispatch=True)
    register("submit", Result, bench.submit)
    register("captured-reply", CapturedReply, bench.recover_capture)
    register("answer", Reply, bench.answer)
    register("answer-status", AnswerLookup, bench.answer_status)
    register("questions", Questions, bench.questions)
    register("stop", Stop, bench.stop)
    return app


def serve(bench, host, port, certificate, key):
    import uvicorn

    address = ipaddress.ip_address(host)
    if not address.is_loopback and (not address.is_private or address.is_unspecified):
        raise Rejected("bind to an explicit local-network address")
    if bool(certificate) != bool(key) or (not address.is_loopback and not certificate):
        raise Rejected("a valid TLS certificate and key are required for LAN service")
    uvicorn.run(app_for(bench), host=host, port=port, ssl_certfile=certificate, ssl_keyfile=key,
                ws="none", proxy_headers=False, access_log=False, server_header=False, limit_concurrency=32)


@contextmanager
def peer_transport(args, credential):
    if not args.url:
        bench = Bench(args.db)
        def send(method, payload):
            handler = bench.recover_capture if method == "captured-reply" else getattr(bench, method)
            return handler(payload, credential.token)

        yield send
        return
    destination = urlsplit(args.url)
    if (not destination.hostname or destination.path not in {"", "/"} or destination.username is not None
            or destination.query or destination.fragment or destination.scheme not in {"https", "http"}):
        raise Rejected("enter a bench server origin")
    if destination.scheme == "http":
        try:
            local = ipaddress.ip_address(destination.hostname).is_loopback
        except ValueError:
            local = False
        if not local:
            raise Rejected("plain HTTP is restricted to an explicit loopback address")
    verify = ssl.create_default_context(cafile=args.ca)
    with station_transport(args.url, verify, credential) as request:
        yield request


@contextmanager
def station_transport(origin, tls, credential):
    import httpx

    with httpx.Client(verify=tls, timeout=10, follow_redirects=False, trust_env=False,
                      headers={"Authorization": f"Bearer {credential.token}"}) as client:
        def send(method, payload):
            headers = {REANALYSIS_HEADER: "1"} if method in {"claim", "ready"} else None
            try:
                response = client.post(f"{origin.rstrip('/')}/bench/v1/{method}",
                                       json=payload.model_dump(exclude_none=True), headers=headers)
            except httpx.RequestError:
                raise Unavailable("bench connection unavailable; any pending receipt has been kept") from None
            if response.status_code in (429, 502, 503, 504):
                raise Unavailable("bench is temporarily unavailable")
            if response.status_code in (401, 403):
                raise CredentialRejected("bench rejected the station credential")
            if method == "submit" and response.status_code == 409:
                closed = _matching_receipt_closure(response, payload)
                if closed is not None:
                    raise DispatchClosed(closed.reason)
            if method == "claim" and response.status_code == 409:
                try:
                    update = ExchangeClaim.model_validate(response.json()["station_update"])
                except (ValueError, TypeError, KeyError):
                    update = None
                if update is not None and (update.run, update.role, update.request_id) == (
                    payload.run, payload.role, payload.request_id
                ) and (payload.choice is None or (payload.choice.analysis_only and payload.choice.id == update.step)):
                    raise StationUpdateRequired(update)
            if response.is_error or response.is_redirect:
                raise Rejected(f"bench service rejected {method} (HTTP {response.status_code})")
            return response.json()

        yield send


def _matching_receipt_closure(response, submission):
    try:
        closed = ReceiptClosure.model_validate(response.json()["closed_receipt"])
    except (ValueError, TypeError, KeyError):
        return None
    if (closed.run, closed.role, closed.step, closed.dispatch) == (
        submission.run, submission.role, submission.step, submission.dispatch
    ):
        return closed
    return None


def _read_receipt(file, peer):
    if file.is_symlink():
        raise Rejected("a station receipt must not be a symlink")
    result = Result.model_validate_json(file.read_bytes())
    if result.run != peer.run or result.role != peer.role or file.stem != result.dispatch:
        raise Rejected("outbox contains a receipt from another run, role or dispatch")
    result.receipt()
    return result


def _read_claim(file, peer):
    claim = Claim.model_validate_json(file.read_bytes())
    if claim.run != peer.run or claim.role != peer.role or not claim.recover:
        raise Rejected("saved station claim does not match its credential")
    return claim


def _archive_closed_receipt(file, reason):
    archive = file.parent / "closed-receipts"
    _station_folder(archive, create=True)
    folder = archive / reason
    _station_folder(folder, create=True)
    target = folder / file.name
    if target.is_symlink():
        raise Rejected("a closed receipt must not be a symlink")
    try:
        existing = target.read_bytes()
    except FileNotFoundError:
        file.rename(target)
        return
    if existing != file.read_bytes():
        raise Rejected("an archived closed receipt has different bytes")
    file.unlink()


def _print_event(event):
    print(render(event), flush=True)


def send_pending(outbox, peer, request, publish=_print_event):
    for file in sorted(outbox.glob("*.json")):
        result = _read_receipt(file, peer)
        try:
            outcome = request("submit", result)
        except DispatchClosed as closed:
            try:
                _archive_closed_receipt(file, closed.reason)
            except OSError:
                raise Rejected("cannot archive this closed receipt; inspect the local station storage") from None
            publish({"step": result.step, "dispatch": result.dispatch,
                     "state": "receipt_archived", "reason": closed.reason})
            continue
        if outcome not in ("passed", "failed", "unconfirmed", "waiting_for_operator"):
            raise Rejected("bench returned an invalid receipt acknowledgement")
        file.unlink()
        publish({"step": result.step, "state": outcome})


def write_local(path, data):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(json.dumps(data, ensure_ascii=False))
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def queue_receipt(outbox, result):
    write_local(outbox / f"{result.dispatch}.json", result.model_dump())


def station_state_root():
    """Find the state root shared by local station processes in this profile."""
    if configured := os.environ.get("CIRVEN_BENCH_STATE_DIR"):
        base = Path(configured)
    elif os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        base = base / "CirvenAgent" / "bench-stations"
    else:
        base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
        base = base / "cirven" / "bench-stations"
    if not base.is_absolute():
        raise Rejected("the station state directory must be absolute")
    return base.resolve()


def station_directory(peer):
    key = digest(render(["cirven-bench-station-v1", peer.run, peer.role]).encode())
    return station_state_root() / key


def _old_outbox(credential_path):
    return credential_path.parent.resolve() / (credential_path.name + ".receipts")


def _has_station_records(folder):
    return any(entry.name == "claim" or re.fullmatch(r"[0-9a-f]{32}(?:\.json)?", entry.name)
               for entry in folder.iterdir())


def _station_folder(folder, *, create=False):
    if create:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        info = folder.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise Rejected("station records require a regular local directory")
    return True


def _legacy_station_owner(folder):
    marker = folder / "station-owner"
    if marker.is_symlink():
        raise Rejected("the station owner record must not be a symlink")
    try:
        return Peer.model_validate_json(marker.read_bytes())
    except FileNotFoundError:
        return None


@contextmanager
def station_outbox(args, peer):
    from packages.runner.worker import WorkerLock

    station = station_directory(peer)
    legacy = _old_outbox(args.credential) if args.credential is not None else None
    requested_path = getattr(args, "previous_credential", None)
    requested = _old_outbox(requested_path) if requested_path else None

    with ExitStack() as locks:
        def lock_folder(folder):
            lock = WorkerLock(folder / "worker.lock")
            if not lock.acquire():
                raise WorkerOwned("another process owns this station run and role")
            locks.callback(lock.release)

        try:
            _station_folder(station, create=True)
            lock_folder(station)
            reference = station / "receipt-directory"
            if reference.is_symlink():
                raise Rejected("the station receipt location must not be a symlink")
            try:
                saved = Path(json.loads(reference.read_bytes()))
            except FileNotFoundError:
                saved = None
            if saved is not None and (not saved.is_absolute() or not _station_folder(saved)):
                raise Rejected("the original station records are missing; restore their directory before running")

            candidates = list(dict.fromkeys(folder for folder in (saved, legacy, requested)
                                            if folder is not None and folder != station))
            matches = []
            for folder in candidates:
                present = _station_folder(folder)
                if folder == requested and not present:
                    raise Rejected("no station records found beside the previous credential path")
                if not present:
                    continue
                owner = _legacy_station_owner(folder)
                if owner is None or owner == peer:
                    lock_folder(folder)
                    owner = _legacy_station_owner(folder)
                if owner is not None and owner != peer:
                    if folder in (saved, requested):
                        raise Rejected("the previous station records already belong to another run or role")
                    continue
                if folder != saved and _has_station_records(folder):
                    matches.append(folder)
            if requested is not None and requested != saved and requested not in matches:
                raise Rejected("no station records found beside the previous credential path")
            if len(matches) > 1 or (saved is not None and any(folder != saved for folder in matches)):
                raise Rejected("multiple station record directories match; review the original records before running")
            outbox = saved or (matches[0] if matches else station)
            if saved is None:
                if (outbox / "claim").exists():
                    _read_claim(outbox / "claim", peer)
                for receipt in outbox.glob("*.json"):
                    _read_receipt(receipt, peer)
                if outbox != station and _legacy_station_owner(outbox) is None:
                    write_local(outbox / "station-owner", peer.model_dump())
                write_local(reference, str(outbox))
        except Rejected:
            raise
        except (OSError, TypeError, ValueError):
            raise Rejected("cannot open the local station records; check the state directory") from None
        yield outbox


def resource_lock(identifier):
    from packages.runner.worker import WorkerLock

    folder = station_state_root() / "resource-locks"
    _station_folder(folder, create=True)
    key = digest(identifier.casefold().encode())
    return WorkerLock(folder / (key + ".lock"))


def _resources(args, definitions):
    entries = getattr(args, "resource_probe", ())
    bindings = {probe: identifier.casefold() for probe, identifier in entries}
    if (len(bindings) != len(entries) or bindings.keys() - definitions.keys() or
            any(not re.fullmatch(r"[a-z0-9_-]{1,64}", value) for value in bindings.values())):
        raise Rejected("use one valid local device identity for each protected probe")
    return bindings


@contextmanager
def _station_attempt(checkpoint, peer, resources, bindings, request, reconnect, publish, paused, *,
                     once, analysis_only, captured=False):
    binding_file = checkpoint.parent / "resource-bindings"
    recovered = checkpoint.is_file()
    saved_claim = _read_claim(checkpoint, peer) if recovered else None
    if recovered and bool(saved_claim.analysis_only) != analysis_only:
        raise ResourceBindingsChanged("the original dispatch requires its previous station mode")
    try:
        original = json.loads(binding_file.read_bytes()) if binding_file.is_file() else {}
    except (OSError, ValueError):
        raise ResourceBindingsChanged("the original device binding record cannot be verified") from None
    if recovered and original != bindings and not (captured or saved_claim.choice and saved_claim.choice.analysis_only):
        raise ResourceBindingsChanged("the original dispatch requires its previous local device bindings")

    with ExitStack() as lease:
        def reserve(probe):
            with ExitStack() as held:
                for identifier in resources.get(probe, ()):
                    lock = resource_lock(identifier)
                    if not lock.acquire():
                        return False
                    held.callback(lock.release)
                lease.callback(held.pop_all().close)
            return True

        def waiting(offer):
            publish({"step": offer.id, "state": "waiting_for_resource"})

        if recovered:
            claim = saved_claim
            if claim.choice and not claim.choice.analysis_only and not captured and not reserve(claim.choice.probe):
                waiting(claim.choice)
                yield None, None, lease.close
                return
        else:
            identity = dict(**peer.model_dump(), request_id=uuid.uuid4().hex, recover=True)
            if analysis_only:
                identity["analysis_only"] = True
            if resources:
                offers = ResourceOffers.model_validate(reconnect("ready", peer))
                if offers.state in {"finished", "stopped"}:
                    yield None, {"state": offers.state}, lease.close
                    return
                blocked = []
                choice = None
                for offered in offers.steps:
                    if offered.analysis_only or reserve(offered.probe):
                        choice = offered
                        break
                    waiting(offered)
                    blocked.append(offered.id)
                if choice is None:
                    if blocked:
                        reconnect("claim", Claim(**identity, waiting_on=blocked))
                    yield None, None, lease.close
                    return
                claim = Claim(**identity, choice=choice, waiting_on=blocked)
            else:
                claim = Claim(**identity)
            if original != bindings:
                write_local(binding_file, bindings)
            write_local(checkpoint, claim.model_dump())

        if claim.choice is None:
            job = reconnect("claim", claim)
        else:
            if paused():
                raise WorkerPaused()
            try:
                job = request("claim", claim)
            except Unavailable:
                if once:
                    raise
                publish({"state": "reconnecting", "request": "claim"})
                yield None, None, lease.close
                return
            if isinstance(job, dict) and "dispatch" in job and (
                job.get("id"), job.get("probe"), "recorded_frame" in job
            ) != (claim.choice.id, claim.choice.probe, bool(claim.choice.analysis_only)):
                raise Rejected("the received dispatch differs from the reserved step")
        yield claim, job, lease.close


def _serial_capture(outbox, job, local, paused, *, permit=None, engine_ready=True, claim=None):
    directory = outbox / "serial-captures"
    _station_folder(directory, create=True)
    record = directory / job["dispatch"]
    if record.is_file():
        return json.loads(record.read_bytes())
    if previous := job.get("continue_from"):
        try:
            observation = json.loads((directory / previous).read_bytes())
        except (OSError, ValueError):
            return {"serial_problem": "prior_frame_unavailable"}
    else:
        exchange = job.get("serial_exchange")
        intent = directory / (job["dispatch"] + ".intent")
        if exchange and intent.exists():
            return {"serial_problem": "exchange_unconfirmed"}
        if exchange and job.get("operator_input_kind") == "assumption":
            # A pre-upgrade controller may still issue this job. Do not open the port.
            return {"serial_problem": "configuration"}
        if local is None or local.binding.baud != job["serial_baud"] or exchange and not engine_ready:
            return {"serial_problem": "configuration"}
        if exchange:
            if permit is None:
                raise Rejected("serial exchange requires a current controller confirmation")
            approved = SerialExchange.model_validate(exchange)
            def record_intent():
                if claim is not None:
                    marker = ExchangeClaim(run=claim.run, role=claim.role, request_id=claim.request_id,
                                           step=job["id"], dispatch=job["dispatch"])
                    write_local(outbox / "captured-exchange", marker.model_dump())
                write_local(intent, approved.model_dump())

            observation = local.exchange(job["serial_baud"], approved, job["dispatch"], paused, permit, record_intent)
        else:
            observation = local.capture(job["serial_baud"], paused)
    if "serial_observation" in observation:
        write_local(record, observation)
    return observation


def _restore_captured_reply(outbox, checkpoint, peer, request, publish):
    marker = outbox / "captured-exchange"
    if marker.is_symlink():
        raise Rejected("the saved exchange identity must not be a symlink")
    if not marker.exists():
        return None, None
    try:
        exchange = ExchangeClaim.model_validate_json(marker.read_bytes())
        if checkpoint.is_symlink():
            raise ValueError("saved claim must be a regular local file")
        claim = _read_claim(checkpoint, peer)
        if ((exchange.run, exchange.role, exchange.request_id) != (peer.run, peer.role, claim.request_id)
                or claim.choice and claim.choice.id != exchange.step):
            raise ValueError("saved exchange belongs to a different original claim")
        directory = outbox / "serial-captures"
        if not _station_folder(directory):
            return exchange, None
        record = directory / exchange.dispatch
        if record.is_symlink():
            raise ValueError("saved capture must be a regular local file")
        if not record.exists():
            return exchange, None
        frame = RecordedFrame.model_validate_json(record.read_bytes())
        if frame.serial_observation.exchange.dispatch != exchange.dispatch:
            raise ValueError("saved device reply has a different dispatch")
        payload = CapturedReply(**exchange.model_dump(), frame=frame)
    except (OSError, ValueError):
        raise Rejected("cannot verify the original saved device reply") from None

    closure = directory / (exchange.dispatch + ".closure")
    if closure.is_symlink():
        raise Rejected("the saved capture acknowledgement must not be a symlink")
    try:
        saved = closure.read_bytes() if closure.exists() else None
    except OSError:
        raise Rejected("cannot read the saved capture acknowledgement") from None
    response = request("captured-reply", payload) if saved is None else None
    try:
        status = CaptureStatus.model_validate(response) if saved is None else CaptureStatus.model_validate_json(saved)
        if (status.model_dump(include=set(ExchangeClaim.model_fields)) != exchange.model_dump()
                or status.sha256 != frame.sha256 or saved is not None and status.status == "live"):
            raise ValueError("capture acknowledgement does not match the saved frame")
    except ValueError:
        raise Rejected("invalid acknowledgement for the original saved device reply") from None
    if status.status == "live":
        return exchange, frame
    if saved is None:
        write_local(closure, status.model_dump())
    marker.unlink()
    checkpoint.unlink()
    if status.reason is not None:
        publish({"step": exchange.step, "dispatch": exchange.dispatch,
                 "state": "receipt_archived", "reason": status.reason})
    return None, None


def worker(args, credential, request, *, stop_event=None, publish=_print_event, native_spawn=None, observe_activity=None):
    definitions = dict(args.probe)
    serial_entries = getattr(args, "serial_probe", ())
    serial = dict(serial_entries)
    if len(definitions) != len(args.probe) or len(serial) != len(serial_entries) or serial.keys() & definitions.keys():
        raise Rejected("each probe must have exactly one local binding")
    command_entries = getattr(args, "serial_command", ())
    commands = dict(command_entries)
    if len(commands) != len(command_entries) or commands.keys() - serial.keys() or any(
        serial[probe].command is not None for probe in commands
    ):
        raise Rejected("each serial probe accepts one local command")
    for probe, command in commands.items():
        serial[probe] = serial[probe].model_copy(update={"command": command})
    devices = _resources(args, definitions | serial)
    bindings = {probe: [identifier, os.path.abspath(definitions[probe])]
                for probe, identifier in devices.items() if probe in definitions}
    resources = {probe: (identifier,) for probe, identifier in devices.items()}
    try:
        serial = {probe: LocalSerial.prepare(binding) for probe, binding in serial.items()}
    except (OSError, ValueError, RuntimeError):
        raise Rejected("select an approved native serial port") from None
    for probe, device in serial.items():
        resources[probe] = tuple(sorted((*resources.get(probe, ()), device.resource)))
        bindings[probe] = [list(resources[probe]), device.port, device.binding.model_dump()]
    engine = getattr(args, "kernel", None)
    analysis_only = bool(getattr(args, "analysis_only", False))
    if analysis_only and (definitions or serial or not engine):
        raise Rejected("analysis-only stations need a kernel and no local probe bindings")
    data_dir = getattr(args, "kernel_data_dir", None)
    if bool(engine) != bool(data_dir):
        raise Rejected("select the local kernel and its Cirven data directory together")

    def paused():
        return stop_event is not None and stop_event.is_set()

    def wait(seconds):
        if stop_event is None:
            sleep(seconds)
        else:
            stop_event.wait(seconds)

    disconnected = False

    def contact(method, payload):
        nonlocal disconnected
        try:
            result = request(method, payload)
        except Unavailable:
            disconnected = True
            raise
        if disconnected and stop_event is not None:
            publish({"state": "running"})
        disconnected = False
        return result

    def reconnect(method, payload):
        delay = 1
        while not paused():
            try:
                return contact(method, payload)
            except Unavailable:
                if args.once:
                    raise
                if delay == 1:
                    publish({"state": "reconnecting", "request": method})
                wait(delay)
                delay = min(15, delay * 2)
        raise WorkerPaused()

    peer = Peer(run=credential.run, role=credential.role)
    with station_outbox(args, peer) as outbox:
        if paused():
            raise WorkerPaused()
        if stop_event is not None:
            publish({"state": "running"})
        checkpoint = outbox / "claim"
        exchange_marker = outbox / "captured-exchange"
        from packages.dynamic_workflow.bench_kernel import analyze, recover_station_processes, saved_file_observation

        recover_station_processes(outbox, write_local)
        send_pending(outbox, peer, reconnect, publish)
        while not paused():
            saved_exchange, captured = _restore_captured_reply(outbox, checkpoint, peer, reconnect, publish)
            with _station_attempt(checkpoint, peer, resources, bindings, contact, reconnect, publish, paused,
                                  once=args.once, analysis_only=analysis_only, captured=captured is not None) as (
                claim, job, release_device
            ):
                if isinstance(job, dict) and "state" in job:
                    state = job["state"]
                    if state not in {"finished", "stopped", "previous_claim_closed"}:
                        raise Rejected("invalid station claim status")
                    if saved_exchange is not None and state == "finished":
                        raise Rejected("a finished run did not confirm closure of the saved exchange")
                    if captured is not None:
                        release_device()
                        continue
                    exchange_marker.unlink(missing_ok=True)
                    checkpoint.unlink(missing_ok=True)
                    if state == "previous_claim_closed":
                        continue
                    publish(job)
                    return state
                if paused():
                    raise WorkerPaused()
                if job is not None:
                    job = Job.model_validate(job).model_dump(exclude_none=True)
                    if observe_activity:
                        observe_activity("working")
                    probe = job["probe"]
                    update_required = None

                    def confirm_dispatch() -> bool | None:
                        nonlocal update_required
                        if paused():
                            return False
                        was_disconnected = disconnected
                        try:
                            current = contact("claim", claim)
                        except Unavailable:
                            if not args.once and not was_disconnected:
                                publish({"state": "reconnecting", "request": "claim"})
                            return False if paused() else None
                        except StationUpdateRequired as exc:
                            if (exc.claim.step, exc.claim.dispatch) == (job["id"], job["dispatch"]):
                                update_required = exc
                            return False
                        except Rejected:
                            return False
                        return not paused() and current == job

                    if (saved_exchange is not None and
                            (job["id"], job["dispatch"]) != (saved_exchange.step, saved_exchange.dispatch)):
                        raise Rejected("the controller returned a different dispatch for the saved exchange")
                    if analysis_only and job.get("recorded_frame") is None:
                        raise Rejected("analysis-only station cannot accept a device observation")
                    attempt = outbox / job["dispatch"]
                    recovering_analysis = job.get("execution") == "kernel_analysis" and attempt.is_dir()
                    if captured is not None:
                        observation = captured.model_dump()
                    elif job.get("recorded_frame") is not None:
                        observation = job["recorded_frame"]
                    elif recovering_analysis:
                        observation = _saved_analysis_observation(attempt, job, peer)
                    elif job.get("serial_baud") is not None:
                        # Check the same claim immediately before any local port can open.
                        try:
                            confirmed = contact("claim", claim)
                        except Unavailable:
                            if args.once:
                                raise
                            release_device()
                            publish({"state": "reconnecting", "request": "claim"})
                            wait(1)
                            continue
                        if confirmed == {"state": "stopped"} or confirmed == {"state": "previous_claim_closed"}:
                            exchange_marker.unlink(missing_ok=True)
                            checkpoint.unlink()
                            if confirmed["state"] == "stopped":
                                publish(confirmed)
                                return "stopped"
                            continue
                        if confirmed != job:
                            raise Rejected("the controller could not confirm the original serial dispatch")
                        observation = _serial_capture(
                            outbox, job, serial.get(probe), paused, permit=lambda: confirm_dispatch() is True,
                            engine_ready=engine is not None or job.get("execution") != "kernel_analysis",
                            claim=claim,
                        )
                    elif job.get("continue_from"):
                        observation = saved_file_observation(outbox, job)
                    else:
                        observation = read_probe(definitions[probe]) if probe in definitions else {}
                    release_device()
                    if paused():
                        raise WorkerPaused()
                    if job.get("execution") == "kernel_analysis" and not observation.get("serial_problem"):
                        if engine or recovering_analysis:
                            observation = analyze(outbox, job, observation, engine=engine, data_dir=data_dir,
                                                  permit=confirm_dispatch, write=write_local, on_spawn=native_spawn)
                        elif job.get("serial_exchange"):
                            observation["analysis_problem"] = "kernel_missing_after_exchange"
                        else:
                            observation = {"serial_problem": "configuration"} if job.get("serial_baud") else {}
                    if update_required is not None:
                        raise update_required
                    queue_receipt(outbox, Result(**peer.model_dump(), step=job["id"],
                                                 dispatch=job["dispatch"], **observation))
                    exchange_marker.unlink(missing_ok=True)
                    send_pending(outbox, peer, reconnect, publish)
                elif observe_activity:
                    observe_activity("waiting")
                if claim is not None:
                    if job is None and saved_exchange is not None:
                        raise Rejected("the controller did not confirm the saved exchange")
                    checkpoint.unlink()
            if args.once:
                return
            wait(1 if job is None else 0.1)
        raise WorkerPaused()


def local_probe(value):
    from argparse import ArgumentTypeError

    ident, sep, filename = value.partition("=")
    if not sep or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", ident) or not filename:
        raise ArgumentTypeError("use PROBE=FILE to bind a local observation")
    return ident, filename


def serial_probe(value):
    from argparse import ArgumentTypeError

    ident, descriptor = local_probe(value)
    try:
        port, baud, *timeout = descriptor.split(",")
        if len(timeout) > 1:
            raise ValueError("too many serial settings")
        binding = SerialBinding(port=port, baud=int(baud), timeout_seconds=int(timeout[0]) if timeout else 5)
    except (ValueError, ValidationError):
        raise ArgumentTypeError("use PROBE=PORT,BAUD[,SECONDS] for a native serial port") from None
    return ident, binding


def serial_command(value):
    from argparse import ArgumentTypeError

    probe, descriptor = local_probe(value)
    command, _, line = descriptor.partition(",")
    try:
        return probe, SerialCommand(name=command, line=line)
    except ValidationError:
        raise ArgumentTypeError("use PROBE=COMMAND,ASCII_TEXT for a local serial command") from None


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("start", "pair", "unpair", "serve", "report"):
        command = commands.add_parser(name)
        command.add_argument("--db", type=Path, required=True)
        if name in {"pair", "unpair", "report"}:
            command.add_argument("run")
    commands.choices["start"].add_argument("plan", type=Path)
    for name in ("pair", "unpair"):
        commands.choices[name].add_argument("role", choices=("upper", "lower"))
    commands.choices["pair"].add_argument("credential", type=Path)
    server = commands.choices["serve"]
    server.add_argument("--host", default="127.0.0.1")
    server.add_argument("--port", type=int, default=8776)
    server.add_argument("--cert")
    server.add_argument("--key")
    for name in ("worker", "answer", "questions", "stop"):
        command = commands.add_parser(name)
        connection = command.add_mutually_exclusive_group(required=True)
        connection.add_argument("--db", type=Path)
        connection.add_argument("--url")
        command.add_argument("--ca")
        command.add_argument("--credential", type=Path, required=True)
    commands.choices["worker"].add_argument("--probe", type=local_probe, action="append", default=[])
    commands.choices["worker"].add_argument("--resource-probe", type=local_probe, action="append", default=[],
                                            metavar="PROBE=DEVICE", help="reserve a local device before dispatch")
    commands.choices["worker"].add_argument("--serial-probe", type=serial_probe, action="append", default=[],
                                            metavar="PROBE=PORT,BAUD[,SECONDS]")
    commands.choices["worker"].add_argument("--serial-command", type=serial_command, action="append", default=[],
                                            metavar="PROBE=COMMAND,ASCII_TEXT")
    commands.choices["worker"].add_argument("--once", action="store_true")
    commands.choices["worker"].add_argument("--analysis-only", action="store_true",
                                            help="claim only analysis of an already recorded reply")
    commands.choices["worker"].add_argument("--kernel", choices=("opencode", "claude-code"))
    commands.choices["worker"].add_argument("--kernel-data-dir", type=Path)
    commands.choices["worker"].add_argument("--previous-credential", type=Path,
                                            help="locate records kept beside a previous credential filename")
    commands.choices["answer"].add_argument("step")
    commands.choices["answer"].add_argument("text")
    commands.choices["stop"].add_argument("reason")
    args = parser.parse_args(argv)
    try:
        if args.command in {"worker", "answer", "questions", "stop"}:
            credential = Credential.model_validate_json(args.credential.read_bytes())
            with peer_transport(args, credential) as request:
                peer = Peer(run=credential.run, role=credential.role)
                if args.command == "worker":
                    worker(args, credential, request)
                elif args.command == "answer":
                    print(render(request("answer", Reply(**peer.model_dump(), step=args.step, text=args.text))))
                elif args.command == "stop":
                    print(render(request("stop", Stop(**peer.model_dump(), reason=args.reason))))
                else:
                    print(render(request("questions", peer)))
            return
        bench = Bench(args.db)
        if args.command == "start":
            print(bench.start(Plan.model_validate_json(args.plan.read_bytes())))
        elif args.command == "pair":
            print(render(bench.pair(args.run, args.role, args.credential)))
        elif args.command == "unpair":
            bench.unpair(args.run, args.role)
        elif args.command == "serve":
            serve(bench, args.host, args.port, args.cert, args.key)
        else:
            print(render(bench.report(args.run)))
    except ValidationError:
        parser.exit(1, "invalid plan, credential or receipt\n")
    except (Rejected, PermissionError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
