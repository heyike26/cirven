"""Contain descendants started by workflow observations or station kernels."""
from contextlib import ExitStack, contextmanager
import os
import subprocess
import time


class WindowsJobCleanupError(ValueError):
    """The processes owned by a Windows workflow job could not be confirmed stopped."""


def _member_handles(job, api, close_handles):
    import ctypes as c
    from ctypes import wintypes as w

    capacity = 16
    while capacity <= 1024:
        class ProcessIds(c.Structure):
            _fields_ = [("assigned", w.DWORD), ("listed", w.DWORD), ("ids", c.c_size_t * capacity)]

        members = ProcessIds()
        queried = api.QueryInformationJobObject(job, 3, c.byref(members), c.sizeof(members), None)
        if queried and members.assigned == members.listed <= capacity:
            break
        if not queried and c.get_last_error() != 234:  # ERROR_MORE_DATA
            raise c.WinError(c.get_last_error())
        capacity = max(capacity * 2, members.assigned)
    else:
        raise WindowsJobCleanupError("工作流进程过多，未能核对退出")

    for pid in members.ids[:members.listed]:
        handle = api.OpenProcess(0x00101000, False, pid)  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            if c.get_last_error() == 87:  # The process no longer has an openable PID.
                continue
            raise c.WinError(c.get_last_error())
        close_handles.callback(api.CloseHandle, handle)
        belongs = w.BOOL()
        if not api.IsProcessInJob(handle, job, c.byref(belongs)):
            raise c.WinError(c.get_last_error())
        if belongs.value:
            yield handle


@contextmanager
def _windows_job():
    import ctypes as c
    from ctypes import wintypes as w

    class Limits(c.Structure):
        _fields_ = [("per_process_time", c.c_longlong), ("per_job_time", c.c_longlong),
                    ("flags", w.DWORD), ("min_working_set", c.c_size_t), ("max_working_set", c.c_size_t),
                    ("active_limit", w.DWORD), ("affinity", c.c_size_t), ("priority", w.DWORD),
                    ("scheduling", w.DWORD)]

    class ExtendedLimits(c.Structure):
        _fields_ = [("limits", Limits), ("io", c.c_ulonglong * 6),
                    ("memory", c.c_size_t * 4)]

    class Accounting(c.Structure):
        _fields_ = [("times", c.c_longlong * 4), ("page_faults", w.DWORD),
                    ("total_processes", w.DWORD), ("active_processes", w.DWORD),
                    ("terminated_processes", w.DWORD)]

    api = c.WinDLL("kernel32", use_last_error=True)
    api.CreateJobObjectW.argtypes, api.CreateJobObjectW.restype = (c.c_void_p, w.LPCWSTR), w.HANDLE
    api.SetInformationJobObject.argtypes = (w.HANDLE, w.INT, c.c_void_p, w.DWORD)
    api.QueryInformationJobObject.argtypes = (w.HANDLE, w.INT, c.c_void_p, w.DWORD, c.c_void_p)
    api.AssignProcessToJobObject.argtypes = (w.HANDLE, w.HANDLE)
    api.IsProcessInJob.argtypes = (w.HANDLE, w.HANDLE, c.POINTER(w.BOOL))
    api.OpenProcess.argtypes, api.OpenProcess.restype = (w.DWORD, w.BOOL, w.DWORD), w.HANDLE
    api.TerminateJobObject.argtypes = (w.HANDLE, w.UINT)
    api.WaitForSingleObject.argtypes, api.WaitForSingleObject.restype = (w.HANDLE, w.DWORD), w.DWORD
    api.CloseHandle.argtypes = (w.HANDLE,)
    job = api.CreateJobObjectW(None, None)
    if not job:
        raise c.WinError(c.get_last_error())
    try:
        policy = ExtendedLimits()
        policy.limits.flags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not api.SetInformationJobObject(job, 9, c.byref(policy), c.sizeof(policy)):
            raise c.WinError(c.get_last_error())
        try:
            yield job, api
        finally:
            try:
                with ExitStack() as handles:
                    members = tuple(_member_handles(job, api, handles))
                    if not api.TerminateJobObject(job, 0):
                        raise c.WinError(c.get_last_error())
                    deadline = time.monotonic() + 8
                    # Job accounting can reach zero before the process objects are signaled.
                    for member in members:
                        timeout_ms = max(0, int((deadline - time.monotonic()) * 1000))
                        if api.WaitForSingleObject(member, timeout_ms) != 0:  # WAIT_OBJECT_0
                            raise WindowsJobCleanupError("未能确认工作流进程全部退出")
                snapshot = Accounting()
                if not api.QueryInformationJobObject(job, 1, c.byref(snapshot), c.sizeof(snapshot), None):
                    raise c.WinError(c.get_last_error())
                if snapshot.active_processes:
                    raise WindowsJobCleanupError("工作流作业仍有活跃进程")
            except OSError as exc:
                raise WindowsJobCleanupError("未能确认工作流进程全部退出") from exc
    finally:
        api.CloseHandle(job)


def _attach_process(job, api, process):
    import ctypes as c
    import psutil

    if not api.AssignProcessToJobObject(job, int(process._handle)):
        code = c.get_last_error()
        try:
            process.kill()
            process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WindowsJobCleanupError("未能确认挂起的工作流进程退出") from exc
        raise c.WinError(code)
    psutil.Process(process.pid).resume()


@contextmanager
def windows_job_process(args, **options):
    with _windows_job() as (job, api):
        process = subprocess.Popen(args, creationflags=0x00000004, **options)  # CREATE_SUSPENDED
        _attach_process(job, api, process)
        yield process
    try:
        process.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WindowsJobCleanupError("未能确认工作流主进程退出") from exc


@contextmanager
def station_job_process(args, **options):
    from packages.dynamic_workflow.station_windows_process import start_in_job

    process = None
    try:
        with _windows_job() as (job, api):
            process = start_in_job(job, api, args, **options)
            yield process
    finally:
        if process is not None:
            try:
                process.close()
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise WindowsJobCleanupError("未能确认工位内核退出") from exc


@contextmanager
def browser_process(args, **options):
    if os.name == "nt":
        with windows_job_process(args, **options) as process:
            yield process
    else:
        from packages.dynamic_workflow.stage_kernel import _stop

        process = subprocess.Popen(args, **options)
        try:
            yield process
        finally:
            if process.poll() is None:
                _stop(process)
