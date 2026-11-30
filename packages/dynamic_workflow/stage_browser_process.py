"""Contain browser descendants started by a workflow observation."""
from contextlib import contextmanager
import os
import subprocess
import time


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
    api.TerminateJobObject.argtypes = (w.HANDLE, w.UINT)
    api.CloseHandle.argtypes = (w.HANDLE,)
    job = api.CreateJobObjectW(None, None)
    if not job:
        raise c.WinError(c.get_last_error())
    try:
        policy = ExtendedLimits()
        policy.limits.flags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not api.SetInformationJobObject(job, 9, c.byref(policy), c.sizeof(policy)):
            raise c.WinError(c.get_last_error())
        yield lambda process: _attach_browser(job, api, process)
    finally:
        try:
            if not api.TerminateJobObject(job, 0):
                raise c.WinError(c.get_last_error())
            deadline = time.monotonic() + 8
            snapshot = Accounting()
            while True:
                if not api.QueryInformationJobObject(job, 1, c.byref(snapshot), c.sizeof(snapshot), None):
                    raise c.WinError(c.get_last_error())
                if not snapshot.active_processes:
                    break
                if time.monotonic() >= deadline:
                    raise ValueError("浏览器作业未确认全部退出")
                time.sleep(0.1)
        finally:
            api.CloseHandle(job)


def _attach_browser(job, api, process):
    import ctypes as c
    import psutil

    if not api.AssignProcessToJobObject(job, int(process._handle)):
        code = c.get_last_error()
        process.kill()
        process.wait(timeout=5)
        raise c.WinError(code)
    psutil.Process(process.pid).resume()


@contextmanager
def browser_process(args, **options):
    if os.name == "nt":
        with _windows_job() as attach:
            process = subprocess.Popen(args, creationflags=0x00000004, **options)  # CREATE_SUSPENDED
            attach(process)
            yield process
        process.wait(timeout=5)
    else:
        from packages.dynamic_workflow.stage_kernel import _stop

        process = subprocess.Popen(args, **options)
        try:
            yield process
        finally:
            if process.poll() is None:
                _stop(process)
