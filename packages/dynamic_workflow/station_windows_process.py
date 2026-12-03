"""Start a Windows station kernel already in its per-turn Job Object."""
from contextlib import ExitStack
import ctypes as c
from ctypes import wintypes as w
from os import fspath
from subprocess import TimeoutExpired, list2cmdline
from threading import Lock


class StationKernelProcess:
    """Keep the original process handle until the station has reaped it."""

    def __init__(self, pid, handle, winapi):
        self.pid = pid
        self.returncode = None
        self._handle = handle
        self._winapi = winapi
        self._lock = Lock()

    def _collect(self, timeout_ms):
        if self._handle is not None and self.returncode is None:
            status = self._winapi.WaitForSingleObject(self._handle, timeout_ms)
            if status == self._winapi.WAIT_OBJECT_0:
                self.returncode = self._winapi.GetExitCodeProcess(self._handle)
        return self.returncode

    def poll(self):
        with self._lock:
            return self._collect(0)

    def close(self):
        with self._lock:
            if self._handle is None:
                return
            try:
                if self._collect(5000) is None:
                    raise TimeoutExpired("station kernel", 5)
            finally:
                handle, self._handle = self._handle, None
                self._winapi.CloseHandle(handle)


class _StartupInfo(c.Structure):
    _fields_ = [("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
                ("x", w.DWORD), ("y", w.DWORD), ("x_size", w.DWORD), ("y_size", w.DWORD),
                ("x_chars", w.DWORD), ("y_chars", w.DWORD), ("fill", w.DWORD), ("flags", w.DWORD),
                ("show", w.WORD), ("reserved_size", w.WORD), ("reserved_bytes", c.c_void_p),
                ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE)]


class _StartupInfoEx(c.Structure):
    _fields_ = [("basic", _StartupInfo), ("attributes", c.c_void_p)]


class _ProcessInfo(c.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


def start_in_job(job, api, args, *, cwd, env, stdin, stdout, stderr):
    """Pass the Job and only the three redirected streams to CreateProcessW."""
    import _winapi
    import msvcrt

    api.InitializeProcThreadAttributeList.argtypes = (c.c_void_p, w.DWORD, w.DWORD, c.POINTER(c.c_size_t))
    api.UpdateProcThreadAttribute.argtypes = (c.c_void_p, w.DWORD, c.c_size_t, c.c_void_p, c.c_size_t,
                                              c.c_void_p, c.c_void_p)
    api.DeleteProcThreadAttributeList.argtypes = (c.c_void_p,)
    api.DeleteProcThreadAttributeList.restype = None
    api.CreateProcessW.argtypes = (w.LPCWSTR, w.LPWSTR, c.c_void_p, c.c_void_p, w.BOOL,
                                   w.DWORD, c.c_void_p, w.LPCWSTR, c.POINTER(_StartupInfoEx),
                                   c.POINTER(_ProcessInfo))

    jobs = (w.HANDLE * 1)(job)
    handles = (w.HANDLE * 3)()
    current = _winapi.GetCurrentProcess()
    command = c.create_unicode_buffer(list2cmdline(args))
    environment = c.create_unicode_buffer("\0".join(f"{key}={env[key]}" for key in sorted(env, key=str.upper)) + "\0")
    with ExitStack() as resources:
        for index, stream in enumerate((stdin, stdout, stderr)):
            duplicate = _winapi.DuplicateHandle(current, msvcrt.get_osfhandle(stream.fileno()), current,
                                                0, True, _winapi.DUPLICATE_SAME_ACCESS)
            resources.callback(_winapi.CloseHandle, duplicate)
            handles[index] = duplicate

        size = c.c_size_t()
        api.InitializeProcThreadAttributeList(None, 2, 0, c.byref(size))
        if not size.value:
            raise c.WinError(c.get_last_error())
        buffer = c.create_string_buffer(size.value)
        if not api.InitializeProcThreadAttributeList(buffer, 2, 0, c.byref(size)):
            raise c.WinError(c.get_last_error())
        resources.callback(api.DeleteProcThreadAttributeList, buffer)
        for attribute, value in ((0x00020002, handles), (0x0002000D, jobs)):  # HANDLE_LIST, JOB_LIST
            if not api.UpdateProcThreadAttribute(buffer, 0, attribute, value, c.sizeof(value), None, None):
                raise c.WinError(c.get_last_error())

        startup = _StartupInfoEx()
        startup.basic.cb = c.sizeof(startup)
        startup.basic.flags = _winapi.STARTF_USESTDHANDLES
        startup.basic.stdin, startup.basic.stdout, startup.basic.stderr = handles
        startup.attributes = c.addressof(buffer)
        info = _ProcessInfo()
        # EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT
        if not api.CreateProcessW(args[0], command, None, None, True, 0x00080400, environment, fspath(cwd),
                                  c.byref(startup), c.byref(info)):
            raise c.WinError(c.get_last_error())
        resources.callback(api.CloseHandle, info.thread)
        return StationKernelProcess(info.pid, info.process, _winapi)
