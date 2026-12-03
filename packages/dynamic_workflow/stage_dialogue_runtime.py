"""Own a private OpenCode process and fresh sessions for tool-free workflow turns."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
from secrets import token_hex
from threading import Event, Lock, Thread, Timer
from time import monotonic, sleep

import httpx

from packages.adapters.opencode_profile import CLI_SHA, VERSION
from packages.adapters.opencode_startup_guard import reject_unreviewed_project_origins
from packages.domain.tasks import digest
from packages.dynamic_workflow import stage_kernel as kernel


_REVIEWED_SERVE_VERSIONS = {
    "posix": {CLI_SHA["posix"]: VERSION},
    "nt": {
        CLI_SHA["nt"]: VERSION,
        # Official v1.19.6 Windows x64 ZIP, verified against the published archive digest.
        "9a735720499bfaed8fc62db6f45123aebff929f33af885038068e8068da51cf5": "1.19.6",
    },
}


class DialogueRuntime:
    """Reuse initialization only. Cirven provides and retains the authorized history."""

    idle_seconds = 120
    max_sessions = 16
    startup_seconds = 75

    def __init__(self, data_dir, *, parallel=False):
        self._scratch = Path(data_dir) / "workflow-kernels" / "dialogue"
        self._parallel_root = Path(data_dir) if parallel else None
        self._parallel = None
        self._active_run = None
        self._lock = Lock()
        self._admission = Lock()
        self._closed = Event()
        self._preparing_scope = None
        self._preparation_thread = None
        self._waiting_for_prepare = False
        self._reserved_session = None
        self._process = None
        self._resources = None
        self._client = None
        self._workspace = None
        self._identity = None
        self._sessions = set()
        self._timer = None
        self._cleanup_unconfirmed = False

    @property
    def owned_processes(self):
        process = self._process
        local = () if process is None else (process,)
        parallel = self._parallel
        return local + (parallel.owned_processes if parallel is not None else ())

    @property
    def owned_threads(self):
        thread = self._preparation_thread
        local = (thread,) if thread is not None and thread.is_alive() else ()
        parallel = self._parallel
        return local + (parallel.owned_threads if parallel is not None else ())

    def seal(self):
        self._closed.set()
        with self._admission:
            parallel = self._parallel
        if parallel is not None:
            parallel.seal()

    def close(self):
        self.seal()
        try:
            closed = self._close_local()
        finally:
            parallel = self._parallel
            parallel_closed = parallel is None or parallel.close()["status"] == "CLOSED"
        return {"status": "CLOSED" if closed and parallel_closed else "CLOSE_UNKNOWN"}

    def _close_local(self):
        thread = self._preparation_thread
        if not self._lock.acquire(timeout=22 if thread is not None and thread.is_alive() else 1):
            return False
        try:
            self._dispose()
            if thread is None:
                return True
            thread.join(timeout=1)
            return not thread.is_alive()
        finally:
            self._lock.release()

    def _cancel_expiry(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _expire(self, timer):
        with self._lock:
            if self._timer is timer:
                try:
                    self._dispose()
                except ValueError:
                    pass  # The owner retains the unconfirmed state for the close receipt.

    def _idle(self):
        timer = Timer(self.idle_seconds, lambda: self._expire(timer))
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _dispose(self):
        self._cancel_expiry()
        if self._cleanup_unconfirmed:
            raise ValueError("上一阶段咨询内核尚未确认退出")
        resources, self._resources = self._resources, None
        self._identity = self._client = self._workspace = None
        self._reserved_session = None
        self._sessions.clear()
        if resources is not None:
            try:
                resources.close()
                if self._process is not None and self._process.poll() is None:
                    raise RuntimeError("Unconfirmed owned process exit")
            except Exception as exc:
                self._cleanup_unconfirmed = True
                raise ValueError("阶段咨询内核退出未确认") from exc
        self._process = None

    def _request(self, method, path, body=None, *, timeout=15, empty=False):
        with self._client.stream(method, path, json=body, timeout=httpx.Timeout(timeout, connect=2)) as response:
            response.raise_for_status()
            if empty:
                if response.status_code != 204:
                    raise ValueError("内核未确认已接收本次执行")
                return None
            data = bytearray()
            for contents in response.iter_bytes():
                data.extend(contents)
                if len(data) > kernel.OUTPUT_LIMIT:
                    raise ValueError("阶段咨询内核响应超过上限")
        return json.loads(data)

    def _check_preparation(self):
        if self._closed.is_set():
            with self._admission:
                if not self._waiting_for_prepare:
                    raise ValueError("应用正在关闭，已停止准备阶段咨询")

    def _start(self, binary, route, version, *, check=lambda: None):
        self._scratch.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._resources = stack = ExitStack()
        directory = stack.enter_context(kernel._session_directory(self._scratch))
        self._workspace = work = directory / "work"
        work.mkdir()
        reject_unreviewed_project_origins(work)
        # The pinned child uses its isolated environment and reads only this default system path.
        managed = Path("C:/ProgramData/opencode" if os.name == "nt" else "/etc/opencode")
        if any(path.is_file() or path.is_symlink() for path in (managed / "opencode.json", managed / "opencode.jsonc")):
            raise ValueError("发现系统级 OpenCode 配置，无法核对阶段咨询的独立权限")
        environment = kernel._environment(directory)
        kernel._command("opencode", binary, route, directory, environment, [], directory / "unused.json")
        password = token_hex(24)
        environment.update(OPENCODE_SERVER_USERNAME="cirven-workflow", OPENCODE_SERVER_PASSWORD=password)
        output = directory / "listener.log"
        stream = stack.enter_context(output.open("wb"))
        no_input = stack.enter_context(open(os.devnull, "rb"))
        no_errors = stack.enter_context(open(os.devnull, "wb"))
        self._process = stack.enter_context(kernel._kernel_process(
            [str(binary), "--pure", "serve", "--hostname", "127.0.0.1", "--port", "0"], station=True,
            cwd=work, env=environment, stdin=no_input, stdout=stream, stderr=no_errors,
        ))
        deadline = monotonic() + self.startup_seconds
        address = None
        while monotonic() < deadline and self._process.poll() is None:
            check()
            with output.open("rb") as read:
                announced = read.read(4096)
            match = re.search(rb"^opencode server listening on (http://127\.0\.0\.1:[1-9][0-9]{0,4})\s*$",
                              announced, re.MULTILINE)
            if match:
                address = match[1].decode("ascii")
                break
            sleep(.1)
        if address is None:
            raise ValueError("阶段咨询内核未启动")
        self._client = stack.enter_context(httpx.Client(
            base_url=address, auth=("cirven-workflow", password), trust_env=False,
            headers={"x-opencode-directory": str(work)},
        ))
        if self._request("GET", "/global/health") != {"healthy": True, "version": version}:
            raise ValueError("阶段咨询内核版本无法核对")
        check()
        actual = self._request("GET", "/config")
        agent = actual["agent"]["workflow"]
        providers = actual["provider"]
        model = route["model"]
        expect_provider = providers["cirven"]
        if (actual["permission"] != {"*": "deny"} or actual.get("plugin") != [] or actual.get("mcp")
                or actual.get("instructions") or actual.get("command") or actual.get("skills")
                or actual["enabled_providers"] != ["cirven"] or set(providers) != {"cirven"}
                or actual["lsp"] is not False or actual["autoupdate"] is not False
                or actual["model"] != "cirven/" + model or agent["model"] != actual["model"]
                or agent["permission"] != {"*": "deny"} or agent.get("prompt")
                or expect_provider["npm"] != "@ai-sdk/openai-compatible"
                or expect_provider["options"]["baseURL"] != route["endpoint"]
                or expect_provider["models"][model]["tool_call"] is not False
                or len(expect_provider["models"]) != 1):
            raise ValueError("阶段咨询内核有效配置无法核对")

    @staticmethod
    def _binding(context, binary, route):
        # Only the process initialization is shared. StageRuns still admits and
        # persists each question against its exact node and stage conversation.
        return digest([context["_dialogue_scope"][:2], context["policy_pin"], str(binary), route])

    @staticmethod
    def _reviewed_version(context):
        if context["kernel"] != "opencode" or not context.get("_dialogue_scope"):
            return None
        pinned = (context.get("policy_pin") or {}).get("executable_sha256")
        return _REVIEWED_SERVE_VERSIONS.get(os.name, {}).get(pinned)

    def _parallel_runtime(self, scope, *, admit=False):
        if self._parallel_root is None:
            return None
        run = tuple(scope[:2])
        with self._admission:
            if self._closed.is_set():
                return None
            parallel = self._parallel
            if parallel is not None and parallel._active_run == run:
                return parallel
            if not admit or self._active_run == run:
                return None
            if parallel is None:
                parallel = self._parallel = DialogueRuntime(self._parallel_root)
            return parallel

    def prepare(self, context):
        version = self._reviewed_version(context)
        if version is None or self._closed.is_set():
            return "unavailable"
        scope = context["_dialogue_scope"]
        parallel = self._parallel_runtime(scope)
        if parallel is not None:
            return parallel.prepare(context)
        try:
            binary, route = kernel._validated_runtime(context)
        except (ValueError, OSError):
            return "unavailable"
        identity = self._binding(context, binary, route)
        with self._admission:
            if self._closed.is_set():
                return "unavailable"
            if self._preparing_scope == scope:
                return "preparing"
            if self._waiting_for_prepare or not self._lock.acquire(blocking=False):
                return "busy"
            if self._cleanup_unconfirmed or (identity == self._identity
                    and self._process.poll() is None and len(self._sessions) < self.max_sessions):
                self._lock.release()
                return "unavailable" if self._cleanup_unconfirmed else "ready"
            self._active_run = tuple(scope[:2])
            self._preparing_scope = scope
            self._preparation_thread = thread = Thread(
                target=self._prepare, args=(binary, route, version, identity, scope),
                name="cirven-stage-dialogue-prepare", daemon=True,
            )
            try:
                thread.start()
            except RuntimeError:
                self._preparing_scope = None
                self._lock.release()
                return "unavailable"
        return "preparing"

    def _prepare(self, binary, route, version, identity, scope):
        try:
            self._check_preparation()
            self._dispose()
            self._start(binary, route, version, check=self._check_preparation)
            # Read only local engine metadata. No prompt or project content is available here.
            for path in ("/agent", "/provider"):
                self._check_preparation()
                self._request("GET", path)
            self._check_preparation()
            ident = self._new_session()
            self._check_preparation()
            self._verify_empty_session(ident)
            self._check_preparation()
            self._reserved_session = (scope, ident)
            self._identity = identity
            self._idle()
        except Exception:
            try:
                self._dispose()
            except ValueError:
                pass  # An unconfirmed process exit is surfaced by the owner at shutdown.
        finally:
            with self._admission:
                self._preparing_scope = None
                self._lock.release()

    def _claim_turn(self, scope, *, check=lambda: None):
        with self._admission:
            if self._closed.is_set():
                raise ValueError("应用正在关闭，无法启动新的阶段咨询内核")
            if self._waiting_for_prepare:
                return False
            if self._lock.acquire(blocking=False):
                self._active_run = tuple(scope[:2])
                return True
            if self._preparing_scope != scope:
                return False
            self._waiting_for_prepare = True
        try:
            # One start in progress for this stage. A second process must not
            # send the same admitted turn just because initialization is slow.
            deadline = monotonic() + self.startup_seconds + 90
            while monotonic() < deadline:
                check()
                if self._lock.acquire(timeout=.25):
                    return True
            raise ValueError("阶段咨询内核准备超时，请查看原记录")
        finally:
            with self._admission:
                self._waiting_for_prepare = False

    def answer(self, context, prompt):
        version = self._reviewed_version(context)
        if version is None:
            return None
        if len(prompt.encode()) > 3 * 1024**2:
            raise ValueError("节点输入超过内核上下文上限，请缩减上游资料")
        scope = context["_dialogue_scope"]
        parallel = self._parallel_runtime(scope)
        if parallel is not None:
            return parallel.answer(context, prompt)
        if not self._claim_turn(scope):
            # Only admitted questions in another run can start a second private service.
            parallel = self._parallel_runtime(scope, admit=True)
            return parallel.answer(context, prompt) if parallel is not None else None
        try:
            route = self._activate(context, version)
            result = self._answer_once(context, prompt, route)
        except Exception as exc:
            self._dispose()
            if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError):
                raise
            raise ValueError("阶段咨询未取得可核对的答复，请查看原记录") from exc
        else:
            if self._closed.is_set():
                self._dispose()
            elif self._process is not None:
                self._idle()
            return result
        finally:
            self._lock.release()

    def _activate(self, context, version, *, check=lambda: None):
        if self._cleanup_unconfirmed:
            raise ValueError("上一阶段咨询内核尚未确认退出")
        self._cancel_expiry()
        binary, route = kernel._validated_runtime(context)
        identity = self._binding(context, binary, route)
        reservation = self._reserved_session
        usable_reservation = reservation and reservation[0] == context["_dialogue_scope"]
        if (identity != self._identity or self._process.poll() is not None
                or (len(self._sessions) >= self.max_sessions and not usable_reservation)):
            self._dispose()
            check()
            self._start(binary, route, version, check=check)
            self._identity = identity
        return route

    def _new_session(self):
        session = self._request("POST", "/session", {"title": "Cirven 阶段咨询", "permission": [
            {"permission": "*", "pattern": "*", "action": "deny"},
        ]})
        ident = session["id"]
        if not re.fullmatch(r"ses_[A-Za-z0-9]{1,120}", ident) or ident in self._sessions:
            raise ValueError("阶段咨询内核会话身份无法核对")
        self._sessions.add(ident)
        return ident

    def _verify_empty_session(self, ident):
        if self._request("GET", "/session/" + ident + "/message") != []:
            raise ValueError("本轮原生会话包含既有上下文")

    def _new_turn(self, context, prompt, route):
        reservation, self._reserved_session = self._reserved_session, None
        ident = None
        if reservation:
            reserved_scope, reserved_id = reservation
            if reserved_scope == context["_dialogue_scope"]:
                ident = reserved_id
            elif self._request("DELETE", "/session/" + reserved_id) is not True:
                raise ValueError("上一阶段的空会话未确认回收")
        if ident is None:
            ident = self._new_session()
            self._verify_empty_session(ident)
        path = "/session/" + ident
        reject_unreviewed_project_origins(self._workspace)
        binary, current = kernel._validated_runtime(context)
        if self._binding(context, binary, current) != self._identity:
            raise ValueError("阶段咨询期间内核路由已变化")
        return ident, path, {
            "agent": "workflow", "model": {"providerID": "cirven", "modelID": route["model"]},
            "parts": [{"type": "text", "text": prompt}],
        }

    def _answer_once(self, context, prompt, route):
        ident, path, message = self._new_turn(context, prompt, route)
        reply = self._request("POST", path + "/message", message, timeout=kernel.TIME_LIMIT)
        info = reply["info"]
        if info["sessionID"] != ident or info["role"] != "assistant" or info.get("error"):
            raise ValueError("阶段咨询回复不属于当前会话")
        return self._retire_session(path, reply)

    def execute_tool_free(self, context, prompt):
        """Execute an admitted stage without tools and retain its private engine for review."""
        context = {**context, "_dialogue_scope": tuple(
            context[name] for name in ("project_id", "run_id", "node_id", "stage_session_id")
        )}
        version = self._reviewed_version(context)
        if version is None:
            return None
        if len(prompt.encode()) > 3 * 1024**2:
            raise ValueError("节点输入超过内核上下文上限，请缩减上游资料")
        parallel = self._parallel_runtime(context["_dialogue_scope"])
        if parallel is not None:
            return parallel.execute_tool_free(context, prompt)
        stopped = context["_stop_requested"]
        next_check = 0

        def check_stop():
            nonlocal next_check
            now = monotonic()
            if now >= next_check:
                if stopped():
                    raise ValueError("已停止本次执行")
                next_check = now + .25

        check_stop()
        if not self._claim_turn(context["_dialogue_scope"], check=check_stop):
            return None
        try:
            try:
                route = self._activate(context, version, check=check_stop)
                result = self._execute_tool_free(context, prompt, route)
                if self._closed.is_set():
                    self._dispose()
                elif self._process is not None:
                    self._idle()
                return result
            except Exception as exc:
                try:
                    self._dispose()
                except ValueError as cleanup:
                    raise kernel.TerminationUnconfirmed() from cleanup
                if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError):
                    raise
                raise ValueError("阶段执行未确认，原操作未重新发送，请查看执行记录") from exc
        finally:
            self._lock.release()

    def _execute_tool_free(self, context, prompt, route):
        stopped = context["_stop_requested"]
        if stopped():
            raise ValueError("已停止本次执行")
        ident, path, message = self._new_turn(context, prompt, route)
        if stopped():
            raise ValueError("已停止本次执行")
        try:
            self._request("POST", path + "/prompt_async", message, timeout=5, empty=True)
        except httpx.TimeoutException:
            # The engine may already have accepted the prompt. Inspect this
            # exact session for its result and never send a second prompt.
            pass
        deadline = monotonic() + kernel.TIME_LIMIT
        while monotonic() < deadline:
            if stopped():
                raise ValueError("已停止本次执行")
            try:
                messages = self._request("GET", path + "/message", timeout=4)
            except httpx.TimeoutException:
                continue
            if any(item["info"]["sessionID"] != ident for item in messages) or len(messages) > 2:
                raise ValueError("阶段执行收到其他会话或额外消息")
            if len(messages) == 2:
                user, = [item for item in messages if item["info"]["role"] == "user"]
                reply, = [item for item in messages if item["info"]["role"] == "assistant"]
                info = reply["info"]
                if (info["parentID"] != user["info"]["id"]
                        or [part["text"] for part in user["parts"] if part["type"] == "text"] != [prompt]
                        or info.get("error")):
                    raise ValueError("阶段执行没有取得与本次输入一致的回复")
                if info["time"].get("completed") and info.get("finish") == "stop":
                    if stopped():
                        raise ValueError("已停止本次执行")
                    return self._retire_session(path, reply)
                if info["time"].get("completed"):
                    raise ValueError("阶段执行没有返回完整回复")
            sleep(.25)
        raise ValueError("内核运行超时，请核对本次已记录的操作")

    def _retire_session(self, path, reply):
        parts = reply["parts"]
        if any(part["type"] not in {"text", "reasoning", "step-start", "step-finish"} for part in parts):
            raise ValueError("阶段咨询内核返回未授权的操作结果")
        answer = "\n".join(part["text"] for part in parts if part["type"] == "text")
        if not answer.strip():
            raise ValueError("阶段咨询内核未返回答复")
        try:
            removed = self._request("DELETE", path)
        except (ValueError, httpx.HTTPError):
            removed = False
        if removed is not True:
            self._dispose()  # Keep the verified answer, retire the entire private instance.
        return answer
