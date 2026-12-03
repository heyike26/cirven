"""Bounded observation of a locally registered native serial port."""
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
from time import monotonic
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

Baud = Annotated[int, Field(ge=50, le=4_000_000)]
SerialProblem = Literal["configuration", "port_unavailable", "no_complete_frame", "frame_too_large", "invalid_utf8",
                        "prior_frame_unavailable", "exchange_unconfirmed"]


class SerialExchange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    command: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    command_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class SerialCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    line: str = Field(pattern=r"^[ -~]*[!-~][ -~]*$", max_length=256)

    def matches(self, exchange):
        return self.name == exchange.command and sha256(self.line.encode("ascii")).hexdigest() == exchange.command_sha256


class ExchangeFrame(SerialExchange):
    dispatch: str = Field(pattern=r"^[0-9a-f]{32}$")

    def prefix(self):
        return self.dispatch.encode("ascii") + b" "


class SerialBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    port: str = Field(min_length=1, max_length=1024)
    baud: Baud = 115200
    timeout_seconds: int = Field(default=5, ge=1, le=15)
    command: SerialCommand | None = Field(default=None, exclude_if=lambda value: value is None)


class SerialObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    baud: Baud
    ending: Literal["lf", "crlf"]
    exchange: ExchangeFrame | None = Field(default=None, exclude_if=lambda value: value is None)


def native_port(value):
    if os.name == "nt":
        if not re.fullmatch(r"COM[1-9][0-9]{0,3}", value, re.IGNORECASE):
            raise ValueError("select a native COM port")
        return value.upper()
    path = Path(value)
    if not path.is_absolute() or not path.is_relative_to("/dev") or ".." in path.parts or "\0" in value:
        raise ValueError("select a native device under /dev")
    resolved = path.resolve()
    if not resolved.is_relative_to("/dev") or str(resolved) in {"/dev/tty", "/dev/ptmx", "/dev/pts/ptmx"}:
        raise ValueError("serial device escaped /dev")
    return str(resolved)


def port_identity(port):
    if os.name == "nt":
        return port
    mode = os.stat(port)
    if not stat.S_ISCHR(mode.st_mode):
        raise ValueError("serial port is not a character device")
    return str(mode.st_rdev)


@dataclass(frozen=True)
class LocalSerial:
    binding: SerialBinding
    port: str
    identity: str | None

    @classmethod
    def prepare(cls, binding):
        port = native_port(binding.port)
        try:
            identity = port_identity(port)
        except OSError:
            identity = None
        return cls(binding, port, identity)

    @property
    def resource(self):
        return "native-serial:" + (self.identity if self.identity is not None else self.port)

    def capture(self, baud, paused):
        return self._observe(baud, paused)

    def exchange(self, baud, exchange, dispatch, paused, permit, before_write):
        command = self.binding.command
        if command is None or not command.matches(exchange):
            return {"serial_problem": "configuration"}
        proof = ExchangeFrame(**exchange.model_dump(), dispatch=dispatch)
        return self._observe(baud, paused, proof=proof, permit=permit, before_write=before_write)

    def _observe(self, baud, paused, *, proof=None, permit=None, before_write=None):
        from serial import Serial, SerialException

        if baud != self.binding.baud:
            return {"serial_problem": "configuration"}
        if paused():
            return {"serial_problem": "no_complete_frame"}
        armed = False
        try:
            if self.identity is None or native_port(self.binding.port) != self.port or port_identity(self.port) != self.identity:
                return {"serial_problem": "port_unavailable"}
            port = Serial(port=None, baudrate=baud, timeout=0.1, write_timeout=0.75,
                          exclusive=True if os.name != "nt" else None)
            port.port = self.port
            port.dtr = False
            port.rts = False
            with port:
                if os.name != "nt" and str(os.fstat(port.fileno()).st_rdev) != self.identity:
                    return {"serial_problem": "port_unavailable"}
                port.reset_input_buffer()
                if proof is not None:
                    if not permit() or paused():
                        return {"serial_problem": "no_complete_frame"}
                    frame = self.binding.command.line.encode("ascii") + b" " + proof.dispatch.encode("ascii") + b"\n"
                    before_write()
                    armed = True
                    if paused() or port.write(frame) != len(frame):
                        return {"serial_problem": "exchange_unconfirmed"}
                result = read_frame(port, baud, self.binding.timeout_seconds, paused, exchange=proof)
                if armed and "serial_problem" in result:
                    return {"serial_problem": "exchange_unconfirmed"}
                return result
        except (OSError, ValueError, SerialException):
            return {"serial_problem": "exchange_unconfirmed" if armed else "port_unavailable"}


def read_frame(port, baud, seconds, paused, *, exchange=None):
    deadline = monotonic() + seconds
    prefix = exchange.prefix() if exchange is not None else b""
    synchronized = exchange is not None
    frame = bytearray()
    while monotonic() < deadline and not paused():
        byte = port.read(1)
        if not byte:
            continue
        if not synchronized:
            synchronized = byte == b"\n"
            continue
        frame.extend(byte)
        if prefix and len(frame) <= len(prefix) and not prefix.startswith(frame):
            frame.clear()
            synchronized = byte == b"\n"
            continue
        if len(frame) > 4096:
            return {"serial_problem": "frame_too_large"}
        if byte == b"\n":
            ending = "crlf" if frame.endswith(b"\r\n") else "lf"
            ending_size = 2 if ending == "crlf" else 1
            try:
                value = frame[len(prefix):-ending_size].decode("utf-8")
            except UnicodeError:
                return {"serial_problem": "invalid_utf8"}
            return {"value": value, "sha256": sha256(frame).hexdigest(),
                    "serial_observation": SerialObservation(baud=baud, ending=ending, exchange=exchange).model_dump()}
    return {"serial_problem": "no_complete_frame"}
