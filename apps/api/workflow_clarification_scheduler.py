"""Own durable stage clarification timers for the lifetime of the local API."""

import asyncio
import logging
import threading


logger = logging.getLogger(__name__)


class WorkflowClarificationScheduler:
    def __init__(self, app, stages):
        self.app = app
        self.stages = stages
        self._stopping = threading.Event()
        self._wake = asyncio.Event()
        self._loop = None
        self._task = None

    @property
    def owned_tasks(self):
        return () if self._task is None else (self._task,)

    async def start(self):
        self._loop = asyncio.get_running_loop()
        self._task = asyncio.create_task(self._run(), name="cirven-clarification-timers")

    def wake(self):
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._wake.set)
            except RuntimeError:
                pass  # The API ended between checking and signalling its loop.

    def _stopped(self):
        return self._stopping.is_set() or self.app.state.owner_shutdown.draining

    async def _run(self):
        while not self._stopped():
            self._wake.clear()
            pause_seconds = 30
            try:
                due_at = await asyncio.to_thread(self.stages.next_clarification_due)
                if due_at is not None:
                    pause_seconds = min(pause_seconds, due_at - self.stages.clarification_clock())
                if pause_seconds <= 0:
                    if await asyncio.to_thread(self.stages.dispatch_due_clarification, self._stopped):
                        continue
                    pause_seconds = 1
            except Exception:
                logger.exception("Could not process the current workflow clarification timer")
                pause_seconds = 5
            if not self._stopped():
                try:
                    await asyncio.wait_for(self._wake.wait(), pause_seconds)
                except asyncio.TimeoutError:
                    pass

    async def close(self):
        self._stopping.set()
        self.wake()
        if self._task is not None:
            await asyncio.shield(self._task)
