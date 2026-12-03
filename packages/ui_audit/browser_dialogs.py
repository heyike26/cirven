"""Match Chromium user prompts to explicit actions in an isolated audit context."""

from collections import deque
from hashlib import sha256
from time import monotonic


DIALOG_TYPES = ("alert", "confirm", "prompt", "beforeunload")


def digest(text):
    return sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()


def validate(steps, actions):
    follow_up_page = None
    for step in steps:
        op = step["op"]
        page = step.get("page", "main")
        if op in actions and follow_up_page is not None:
            raise ValueError("A browser dialog needs a visible text or value result before the next action")
        if op in {"text", "value"} and page == follow_up_page and "frame" not in step:
            follow_up_page = None
        if "browser_dialogs" not in step:
            continue
        rows = step["browser_dialogs"]
        if (op not in actions or "frame" in step
                or not isinstance(rows, list) or not 1 <= len(rows) <= 8):
            raise ValueError("Browser dialogs require 1–8 expectations on an action in an existing top-level page")
        for row in rows:
            if (not isinstance(row, dict) or set(row) - {"type", "message", "action", "default", "input"}
                    or row.get("type") not in DIALOG_TYPES
                    or row.get("action") not in ("accept", "dismiss")
                    or not isinstance(row.get("message"), str) or len(row["message"]) > 4096):
                raise ValueError("A browser dialog needs an exact type, message and accept or dismiss action")
            if row["type"] == "prompt":
                keys = ("default", "input") if row["action"] == "accept" else ("default",)
                if any(not isinstance(row.get(key), str) or len(row[key]) > 4096 for key in keys):
                    raise ValueError("A prompt requires its exact default and an explicit input when accepted")
                if row["action"] == "dismiss" and "input" in row:
                    raise ValueError("A dismissed prompt accepts no input")
            elif "default" in row or "input" in row:
                raise ValueError("Only prompts can specify a default or input")
        follow_up_page = step.get("popup", page)
    if follow_up_page is not None:
        raise ValueError("A browser dialog requires a following visible text or value result in its registered window")


class BrowserDialogs:
    def __init__(self, context, pages, evidence):
        self.context = context
        self.pages = pages
        self.rows = evidence["browser_dialogs"] = []
        self.issues = evidence["browser_dialog_issues"] = []
        self.required = deque()
        self.page = None
        self.url = None
        self.index = 0
        self.frames_changed = False

    def listen(self):
        self.context.on("dialog", self.on_dialog)

    def close(self):
        self.context.remove_listener("dialog", self.on_dialog)
        self.disarm()

    def frame_attached(self, _):
        self.frames_changed = True

    def disarm(self):
        if self.page is not None:
            self.page.remove_listener("frameattached", self.frame_attached)
        self.page = None
        self.required.clear()

    def start(self, index, page, expected):
        self.check()
        self.index = index
        if expected:
            if len(page.frames) != 1:
                raise AssertionError("Cannot bind a browser dialog to a page that has embedded frames")
            self.page, self.url = page, page.url
            self.frames_changed = False
            self.required.extend(expected)
            page.on("frameattached", self.frame_attached)

    def finish(self, timeout):
        if self.page is None:
            self.check()
            return
        from playwright.sync_api import TimeoutError

        deadline = monotonic() + timeout / 1000
        while self.required and not self.issues:
            remaining = max(0, round((deadline - monotonic()) * 1000))
            if not remaining:
                break
            try:
                self.context.wait_for_event("dialog", timeout=remaining)
            except TimeoutError:
                break
        if self.required and not self.issues:
            self.issues.append(f"Step {self.index}: {len(self.required)} registered browser dialogs did not appear")
        self.disarm()
        self.check()

    def check(self):
        if self.issues:
            raise AssertionError(self.issues[0])

    def on_dialog(self, dialog):
        page = dialog.page
        alias = next((name for name, opened in self.pages.items() if opened is page), None)
        kind, message = dialog.type, dialog.message
        default = dialog.default_value if kind == "prompt" else None
        row = {
            "step": self.index, "page": alias, "type": kind,
            "message_sha256": digest(message),
            "matched": False, "action": "dismiss", "handled": False,
        }
        if default is not None:
            row["default_sha256"] = digest(default)
        if len(self.rows) < 128:
            self.rows.append(row)
        elif not self.issues:
            self.issues.append("Browser dialog evidence limit exceeded")
        expected = self.required[0] if self.required else None
        matches = (not self.issues and expected is not None and page is not None and page is self.page
                   and page.url == self.url and len(page.frames) == 1 and not self.frames_changed
                   and kind == expected["type"] and message == expected["message"]
                   and (kind != "prompt" or default == expected["default"]))
        if matches:
            self.required.popleft()
            row.update(matched=True, action=expected["action"])
        elif not self.issues:
            self.issues.append(f"Step {self.index}: unexpected browser {kind} in {alias or 'an unregistered window'}")
        try:
            if row["action"] == "accept":
                dialog.accept(expected["input"] if kind == "prompt" else None)
            else:
                dialog.dismiss()
            row["handled"] = True
        except Exception:
            self.issues.append(f"Step {self.index}: browser dialog action could not be confirmed")
