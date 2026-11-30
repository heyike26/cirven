"""Collect declared test output from an isolated Linux test working directory."""
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import struct
import subprocess
import sys
import tempfile

sys.path.insert(0,"/cirven")
from collector import MAX_FILE, MAX_TOTAL, regular_bytes
from runtime_json import MAX_JSON_FILE, evaluate


MAX_STREAM = 64 * 1024
MAGIC = b"CIRVEN-SUITE-OUTPUT-1\n"
_CREATE = 0x00000100
_REMOVE = 0x00000200
_MOVE_FROM = 0x00000040
_MOVE_TO = 0x00000080
_DIRECTORY_CHANGED = 0x00000400 | 0x00000800
_SCOPE_LOST = _DIRECTORY_CHANGED | 0x00002000 | 0x00004000 | 0x00008000
_WATCH_MASK = _CREATE | _REMOVE | _MOVE_FROM | _MOVE_TO | _DIRECTORY_CHANGED
_EVENT = struct.Struct("iIII")
_MAX_EVENTS_BYTES = 1024 * 1024


class AbsenceWatch:
    """Watch resolved directory edges before the isolated program can create the file."""

    def __init__(self, root, paths):
        libc = ctypes.CDLL(None)
        self._socket = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
        if self._socket < 0:
            raise OSError("inotify cannot be initialized")
        self._paths = paths
        self._edges = {}
        self._add = libc.inotify_add_watch
        try:
            for path in paths:
                self._watch(root,path)
        except BaseException:
            self.close()
            raise

    def close(self):
        os.close(self._socket)

    def _watch(self, root, path):
        parts = path.split("/")
        current = os.dup(root)
        try:
            for index, name in enumerate(parts):
                descriptor = self._add(self._socket,os.fsencode(f"/proc/self/fd/{current}"),_WATCH_MASK)
                if descriptor<0:
                    raise OSError("cannot watch a project directory")
                leaf = index==len(parts)-1
                self._edges.setdefault((descriptor,os.fsencode(name)),[]).append((path,leaf))
                if leaf:
                    return
                try:
                    child = os.open(name,os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,dir_fd=current)
                except FileNotFoundError:
                    # Creation of this missing ancestor will invalidate coverage.
                    return
                os.close(current)
                current = child
        finally:
            os.close(current)

    def results(self):
        unknown = dict.fromkeys(self._paths,"unverified")
        # No writer may outlive the collected command in this private PID namespace.
        if os.getpid()!=1 or any(item.isdecimal() and item!="1" for item in os.listdir("/proc")):
            return unknown
        result = dict.fromkeys(self._paths,"maintained")
        total = 0
        while True:
            try:
                events = os.read(self._socket,65536)
            except BlockingIOError:
                return result
            total += len(events)
            if not events or total>_MAX_EVENTS_BYTES:
                return unknown
            offset = 0
            while offset<len(events):
                wd, mask, _, length = _EVENT.unpack_from(events,offset)
                start = offset+_EVENT.size
                offset = start+length
                if offset>len(events) or mask & _SCOPE_LOST:
                    return unknown
                name = events[start:offset].split(b"\0",1)[0]
                for path, leaf in self._edges.get((wd,name),()):
                    if not leaf:
                        result[path] = "unverified"
                    elif result[path]!="unverified" and mask & (_CREATE | _MOVE_TO):
                        result[path] = "activity"


def observe_execution(cfg, root, project, program):
    paths = cfg.get("continuous_paths",[])
    states = dict.fromkeys(paths,"unverified")
    watch = None
    try:
        if paths:
            try:
                watch = AbsenceWatch(root,paths)
            except OSError:
                pass
        started = datetime.now(timezone.utc)
        result = execute(cfg,project,[str(program),*cfg["args"]])
        finished = datetime.now(timezone.utc)
        if watch is not None and result["limit"] is None:
            try:
                states = watch.results()
            except (OSError,struct.error):
                pass
        return result, (started,finished), states
    finally:
        if watch is not None:
            watch.close()


def collect_one(root, path, budget, rules=None, window=None, *, retain=None, retain_budget=0):
    try:
        data = regular_bytes(root, path, budget)
    except FileNotFoundError:
        return {"path": path, "state": "absent"}, 0
    except (OSError, ValueError):
        return {"path": path, "state": "invalid"}, 0
    result = {"path":path,"state":"present","sha256":hashlib.sha256(data).hexdigest()}
    if rules is not None:
        result.update(evaluate(data,rules,*window))
    if retain is not None and len(data)<=retain_budget:
        retain[path] = data.hex()
    return result,len(data)


def execute(cfg, project, argv):
    with tempfile.TemporaryFile(dir="/work") as stdout, tempfile.TemporaryFile(dir="/work") as stderr:
        with subprocess.Popen(argv, cwd=project, start_new_session=True, stdin=sys.stdin.buffer,
                              stdout=stdout, stderr=stderr) as child:
            limit = None
            try:
                child.wait(timeout=cfg["timeout_seconds"])
            except subprocess.TimeoutExpired:
                limit = "timeout"
            finally:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait(timeout=4)
            code = child.returncode
        streams = []
        for target in (stdout, stderr):
            target.seek(0)
            value = target.read(MAX_STREAM+1)
            streams.append((value[:MAX_STREAM].hex(), len(value)>MAX_STREAM))
    return {"exit_code": code, "limit": limit, "stdout": streams[0][0], "stdout_truncated": streams[0][1],
            "stderr": streams[1][0], "stderr_truncated": streams[1][1], "output_files":[]}


def collect(cfg):
    inputs, project = Path("/input"), Path("/work/project")
    program = inputs / cfg["subject_path"]
    with program.open("rb") as stream:
        checksum = hashlib.sha256()
        for chunk in iter(lambda: stream.read(65536), b""):
            checksum.update(chunk)
    if checksum.hexdigest()!=cfg["subject_sha256"]:
        return {"issue":"unconfirmed_subject"}
    shutil.copytree(inputs, project, copy_function=shutil.copyfile)
    root = os.open(project, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if any(collect_one(root,path,MAX_FILE)[0]["state"]!="absent" for path in cfg["paths"]):
            return {"issue":"preexisting_output"}
        result, window, continuity = observe_execution(cfg,root,project,program)
        normalizers = cfg["json_rules"]
        remaining = MAX_TOTAL
        retain_paths = set(cfg.get("retain_paths",[]))
        retain_budget = cfg.get("retain_budget",0)
        retained = {}
        for path in cfg["paths"]:
            rules = normalizers.get(path)
            budget = min(remaining,MAX_JSON_FILE) if rules is not None else remaining
            observation, size = collect_one(root,path,budget,rules,window,
                retain=retained if path in retain_paths else None,retain_budget=retain_budget)
            if path in continuity:
                observation["continuity"] = continuity[path] if observation["state"]=="absent" else (
                    "activity" if observation["state"]=="present" else "unverified")
            if path in retained:
                retain_budget -= size
            remaining -= size
            result["output_files"].append(observation)
        if retain_paths:
            result["retained"] = retained
        return result
    finally:
        os.close(root)


def main():
    # Prevent the observed child from opening the collector's report pipe.
    if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) != 0:
        raise RuntimeError("could not isolate collector descriptors")
    value = collect(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")))
    wire = sys.stdout.buffer
    wire.write(MAGIC + json.dumps(value,separators=(",", ":")).encode("ascii"))
    wire.flush()


if __name__ == "__main__":
    main()
