"""
Windows process-tree control for Worker jobs.

A Job Object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE owns a process and every descendant it
creates. The process is created suspended inside the job and only then resumed, so it cannot
spawn anything outside the job, and an owner that dies in between leaves nothing behind.
Terminating the job (or losing its last handle, e.g. when the owner crashes) ends the whole tree.

Public API:
    create_job() -> Job
    launch_suspended(args, ...) -> Process
    launch_in_job(job, args, ...) -> Process      (suspended in the job -> resume)
    is_pid_alive(pid, creation_time=None) -> bool
    is_pid_in_job(pid, job=None) -> bool
    process_creation_time(pid) -> int | None
    ancestor_processes(pid=None) -> list[(pid, creation_time)]

Pure ctypes, no third-party dependencies. CREATE_BREAKAWAY_FROM_JOB is never used.
"""

import ctypes
import msvcrt
import os
import shutil
import subprocess
import sys
import time
from ctypes import wintypes as w
from typing import List, Optional, Sequence

if sys.platform != "win32":
    raise ImportError("winjob is Windows-only")

__all__ = [
    "Job", "Process", "create_job", "launch_suspended", "launch_in_job",
    "is_pid_alive", "is_pid_in_job", "process_creation_time", "ancestor_processes",
]

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_SIZE_T = ctypes.c_size_t
_INVALID_HANDLE = ctypes.c_void_p(-1).value

# Creation flags
_CREATE_SUSPENDED = 0x00000004
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_CREATE_NO_WINDOW = 0x08000000
_STARTF_USESTDHANDLES = 0x00000100
_PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
_PROC_THREAD_ATTRIBUTE_JOB_LIST = 0x0002000D

# Access rights
_PROCESS_TERMINATE = 0x0001
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_FILE_SHARE_RW = 0x00000003
_OPEN_EXISTING = 3
_DUPLICATE_SAME_ACCESS = 0x00000002

# Job object
_JOB_EXTENDED_LIMIT_INFORMATION = 9
_JOB_BASIC_PROCESS_ID_LIST = 3
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

# Toolhelp snapshot
_TH32CS_SNAPPROCESS = 0x00000002

# Wait / error codes
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102
_INFINITE = 0xFFFFFFFF
_ERROR_ACCESS_DENIED = 5
_ERROR_INSUFFICIENT_BUFFER = 122
_ERROR_MORE_DATA = 234

_ALLOWED_EXTENSIONS = (".exe", ".com")


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", w.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p), ("bInheritHandle", w.BOOL)]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", w.DWORD), ("lpReserved", w.LPWSTR), ("lpDesktop", w.LPWSTR), ("lpTitle", w.LPWSTR),
        ("dwX", w.DWORD), ("dwY", w.DWORD), ("dwXSize", w.DWORD), ("dwYSize", w.DWORD),
        ("dwXCountChars", w.DWORD), ("dwYCountChars", w.DWORD), ("dwFillAttribute", w.DWORD),
        ("dwFlags", w.DWORD), ("wShowWindow", w.WORD), ("cbReserved2", w.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", w.HANDLE), ("hStdOutput", w.HANDLE), ("hStdError", w.HANDLE),
    ]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", _STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", w.HANDLE), ("hThread", w.HANDLE), ("dwProcessId", w.DWORD), ("dwThreadId", w.DWORD)]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", w.DWORD), ("MinimumWorkingSetSize", _SIZE_T), ("MaximumWorkingSetSize", _SIZE_T),
        ("ActiveProcessLimit", w.DWORD), ("Affinity", _SIZE_T), ("PriorityClass", w.DWORD),
        ("SchedulingClass", w.DWORD),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION), ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", _SIZE_T), ("JobMemoryLimit", _SIZE_T),
        ("PeakProcessMemoryUsed", _SIZE_T), ("PeakJobMemoryUsed", _SIZE_T),
    ]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD),
        ("th32DefaultHeapID", _SIZE_T), ("th32ModuleID", w.DWORD), ("cntThreads", w.DWORD),
        ("th32ParentProcessID", w.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", w.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


def _api(name, restype, *argtypes):
    fn = getattr(_k32, name)
    fn.restype = restype
    fn.argtypes = list(argtypes)
    return fn


_CloseHandle = _api("CloseHandle", w.BOOL, w.HANDLE)
_GetCurrentProcess = _api("GetCurrentProcess", w.HANDLE)
_OpenProcess = _api("OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
_TerminateProcess = _api("TerminateProcess", w.BOOL, w.HANDLE, w.UINT)
_GetExitCodeProcess = _api("GetExitCodeProcess", w.BOOL, w.HANDLE, ctypes.POINTER(w.DWORD))
_GetProcessTimes = _api("GetProcessTimes", w.BOOL, w.HANDLE, ctypes.POINTER(w.FILETIME),
                        ctypes.POINTER(w.FILETIME), ctypes.POINTER(w.FILETIME), ctypes.POINTER(w.FILETIME))
_WaitForSingleObject = _api("WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
_ResumeThread = _api("ResumeThread", w.DWORD, w.HANDLE)
_DuplicateHandle = _api("DuplicateHandle", w.BOOL, w.HANDLE, w.HANDLE, w.HANDLE, ctypes.POINTER(w.HANDLE),
                        w.DWORD, w.BOOL, w.DWORD)
_CreateFileW = _api("CreateFileW", w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p, w.DWORD, w.DWORD,
                    w.HANDLE)
_CreateProcessW = _api("CreateProcessW", w.BOOL, w.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                       w.BOOL, w.DWORD, ctypes.c_void_p, w.LPCWSTR, ctypes.c_void_p,
                       ctypes.POINTER(_PROCESS_INFORMATION))
_InitializeProcThreadAttributeList = _api("InitializeProcThreadAttributeList", w.BOOL, ctypes.c_void_p, w.DWORD,
                                          w.DWORD, ctypes.POINTER(_SIZE_T))
_UpdateProcThreadAttribute = _api("UpdateProcThreadAttribute", w.BOOL, ctypes.c_void_p, w.DWORD, _SIZE_T,
                                  ctypes.c_void_p, _SIZE_T, ctypes.c_void_p, ctypes.c_void_p)
_DeleteProcThreadAttributeList = _api("DeleteProcThreadAttributeList", None, ctypes.c_void_p)
_CreateJobObjectW = _api("CreateJobObjectW", w.HANDLE, ctypes.c_void_p, w.LPCWSTR)
_SetInformationJobObject = _api("SetInformationJobObject", w.BOOL, w.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                w.DWORD)
_QueryInformationJobObject = _api("QueryInformationJobObject", w.BOOL, w.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                  w.DWORD, ctypes.c_void_p)
_AssignProcessToJobObject = _api("AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
_TerminateJobObject = _api("TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)
_IsProcessInJob = _api("IsProcessInJob", w.BOOL, w.HANDLE, w.HANDLE, ctypes.POINTER(w.BOOL))
_CreateToolhelp32Snapshot = _api("CreateToolhelp32Snapshot", w.HANDLE, w.DWORD, w.DWORD)
_Process32FirstW = _api("Process32FirstW", w.BOOL, w.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))
_Process32NextW = _api("Process32NextW", w.BOOL, w.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))


def _win_error(api: str, code: Optional[int] = None) -> OSError:
    """OSError carrying the precise WinError code and the system message."""
    if code is None:
        code = ctypes.get_last_error()
    return OSError(0, f"{api} failed: {ctypes.FormatError(code).strip()}", None, code)


def _close(handle) -> None:
    if handle and handle != _INVALID_HANDLE:
        _CloseHandle(handle)


def _filetime_to_int(ft: w.FILETIME) -> int:
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime


def _creation_time_of(handle) -> Optional[int]:
    created, exited, kernel, user = w.FILETIME(), w.FILETIME(), w.FILETIME(), w.FILETIME()
    if not _GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel),
                            ctypes.byref(user)):
        return None
    return _filetime_to_int(created)


class Job:
    """A dedicated Job Object with kill-on-close. Closing the last handle kills every process in it."""

    def __init__(self, handle):
        self._handle = handle

    @property
    def handle(self):
        if not self._handle:
            raise ValueError("job handle is closed")
        return self._handle

    @property
    def closed(self) -> bool:
        return not self._handle

    def assign(self, process: "Process") -> None:
        if not _AssignProcessToJobObject(self.handle, process.handle):
            raise _win_error("AssignProcessToJobObject")

    def terminate(self, exit_code: int = 1) -> None:
        """Ends every process currently in the job (the whole tree)."""
        if not _TerminateJobObject(self.handle, exit_code):
            raise _win_error("TerminateJobObject")

    def active_pids(self) -> List[int]:
        capacity = 64
        while True:
            class _PidList(ctypes.Structure):
                _fields_ = [("NumberOfAssignedProcesses", w.DWORD), ("NumberOfProcessIdsInList", w.DWORD),
                            ("ProcessIdList", _SIZE_T * capacity)]
            info = _PidList()
            if _QueryInformationJobObject(self.handle, _JOB_BASIC_PROCESS_ID_LIST, ctypes.byref(info),
                                          ctypes.sizeof(info), None):
                return sorted(int(p) for p in info.ProcessIdList[:info.NumberOfProcessIdsInList])
            code = ctypes.get_last_error()
            if code != _ERROR_MORE_DATA or capacity >= 65536:
                raise _win_error("QueryInformationJobObject", code)
            capacity *= 4

    def wait_empty(self, timeout: float = 5.0) -> bool:
        """True once no process is left in the job, False if the timeout expires first."""
        deadline = time.monotonic() + timeout
        while True:
            if not self.active_pids():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def limit_flags(self) -> int:
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        if not _QueryInformationJobObject(self.handle, _JOB_EXTENDED_LIMIT_INFORMATION, ctypes.byref(info),
                                          ctypes.sizeof(info), None):
            raise _win_error("QueryInformationJobObject")
        return int(info.BasicLimitInformation.LimitFlags)

    def close(self) -> None:
        """Releases the handle. With kill-on-close this ends any process still in the job."""
        handle, self._handle = self._handle, None
        if handle and not _CloseHandle(handle):
            raise _win_error("CloseHandle")

    def __enter__(self) -> "Job":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class Process:
    """A process created by launch_suspended. Holds the process handle until close()."""

    def __init__(self, pid: int, handle, thread_handle, creation_time: Optional[int]):
        self.pid = pid
        self.creation_time = creation_time
        self._handle = handle
        self._thread = thread_handle

    @property
    def handle(self):
        if not self._handle:
            raise ValueError("process handle is closed")
        return self._handle

    def resume(self) -> None:
        """Starts the suspended main thread and releases the thread handle."""
        if not self._thread:
            raise ValueError("process was already resumed")
        if _ResumeThread(self._thread) == 0xFFFFFFFF:
            raise _win_error("ResumeThread")
        thread, self._thread = self._thread, None
        _close(thread)

    def wait(self, timeout: Optional[float] = None) -> Optional[int]:
        """Exit code once the process ends, or None if the timeout (seconds) expires first."""
        millis = _INFINITE if timeout is None else max(0, min(int(timeout * 1000), _INFINITE - 1))
        result = _WaitForSingleObject(self.handle, millis)
        if result == _WAIT_TIMEOUT:
            return None
        if result != _WAIT_OBJECT_0:
            raise _win_error("WaitForSingleObject")
        code = w.DWORD()
        if not _GetExitCodeProcess(self.handle, ctypes.byref(code)):
            raise _win_error("GetExitCodeProcess")
        return int(code.value)

    def exit_code(self) -> Optional[int]:
        return self.wait(0)

    def kill(self, exit_code: int = 1) -> None:
        """Ends this single process (not its descendants; use Job.terminate for the tree)."""
        if not _TerminateProcess(self.handle, exit_code):
            code = ctypes.get_last_error()
            if code == _ERROR_ACCESS_DENIED and self.exit_code() is not None:
                return
            raise _win_error("TerminateProcess", code)

    def close(self) -> None:
        thread, self._thread = self._thread, None
        handle, self._handle = self._handle, None
        _close(thread)
        _close(handle)

    def __enter__(self) -> "Process":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def create_job() -> Job:
    """Creates an unnamed Job Object configured with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE."""
    handle = _CreateJobObjectW(None, None)
    if not handle:
        raise _win_error("CreateJobObjectW")
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not _SetInformationJobObject(handle, _JOB_EXTENDED_LIMIT_INFORMATION, ctypes.byref(info),
                                    ctypes.sizeof(info)):
        error = _win_error("SetInformationJobObject")
        _close(handle)
        raise error
    return Job(handle)


def _resolve_executable(program: str) -> str:
    path = shutil.which(program)
    if not path:
        raise OSError(0, f"executable not found: {program}", None, 2)
    path = os.path.abspath(path)
    if not path.lower().endswith(_ALLOWED_EXTENSIONS):
        raise ValueError(f"only {'/'.join(_ALLOWED_EXTENSIONS)} programs can be launched (no shell): {path}")
    return path


def _environment_block(env) -> Optional[ctypes.Array]:
    if env is None:
        return None
    parts = []
    for key, value in sorted(env.items(), key=lambda kv: str(kv[0]).upper()):
        key, value = str(key), str(value)
        if not key or "=" in key[1:] or "\0" in key or "\0" in value:
            raise ValueError(f"invalid environment entry: {key!r}")
        parts.append(f"{key}={value}")
    return ctypes.create_unicode_buffer("\0".join(parts) + "\0\0")


def _inheritable_std_handle(target, write: bool):
    """A new inheritable handle for the child: NUL when target is None, else a duplicate of target."""
    if target is None:
        attrs = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
        handle = _CreateFileW("NUL", _GENERIC_WRITE if write else _GENERIC_READ, _FILE_SHARE_RW,
                              ctypes.byref(attrs), _OPEN_EXISTING, 0, None)
        if not handle or handle == _INVALID_HANDLE:
            raise _win_error("CreateFileW(NUL)")
        return handle
    fd = target if isinstance(target, int) else target.fileno()
    source = msvcrt.get_osfhandle(fd)
    duplicate = w.HANDLE()
    current = _GetCurrentProcess()
    if not _DuplicateHandle(current, source, current, ctypes.byref(duplicate), 0, True, _DUPLICATE_SAME_ACCESS):
        raise _win_error("DuplicateHandle")
    return duplicate.value


def launch_suspended(args: Sequence[str], *, cwd: Optional[str] = None, env=None,
                     stdin=None, stdout=None, stderr=None, job: Optional[Job] = None) -> Process:
    """Creates a process with CREATE_SUSPENDED and no window; nothing runs until Process.resume().

    args: program and arguments as a list of strings (never a shell command line).
    stdin/stdout/stderr: a file object or file descriptor, or None for the NUL device.
    The child inherits only those three handles.
    job: the Job Object the process belongs to from its creation, or None.
    """
    if isinstance(args, (str, bytes)) or not isinstance(args, (list, tuple)):
        raise TypeError("args must be a list of strings, not a command line")
    if not args or not all(isinstance(a, str) for a in args):
        raise TypeError("args must be a non-empty list of strings")
    if any("\0" in a for a in args):
        raise ValueError("args must not contain NUL characters")

    executable = _resolve_executable(args[0])
    command_line = ctypes.create_unicode_buffer(subprocess.list2cmdline([executable, *args[1:]]))
    env_block = _environment_block(env)
    if cwd is not None and not os.path.isdir(cwd):
        raise OSError(0, f"working directory not found: {cwd}", None, 267)

    job_handle = job.handle if job is not None else None
    std_handles = []
    attribute_list = None
    attribute_list_ready = False
    info = _PROCESS_INFORMATION()
    try:
        for target, write in ((stdin, False), (stdout, True), (stderr, True)):
            std_handles.append(_inheritable_std_handle(target, write))

        size = _SIZE_T(0)
        count = 1 if job_handle is None else 2
        _InitializeProcThreadAttributeList(None, count, 0, ctypes.byref(size))
        if ctypes.get_last_error() != _ERROR_INSUFFICIENT_BUFFER or not size.value:
            raise _win_error("InitializeProcThreadAttributeList(size)")
        attribute_list = (ctypes.c_byte * size.value)()
        if not _InitializeProcThreadAttributeList(attribute_list, count, 0, ctypes.byref(size)):
            raise _win_error("InitializeProcThreadAttributeList")
        attribute_list_ready = True
        handle_array = (w.HANDLE * len(std_handles))(*std_handles)
        if not _UpdateProcThreadAttribute(attribute_list, 0, _PROC_THREAD_ATTRIBUTE_HANDLE_LIST, handle_array,
                                          ctypes.sizeof(handle_array), None, None):
            raise _win_error("UpdateProcThreadAttribute")
        if job_handle is not None:
            job_array = (w.HANDLE * 1)(job_handle)
            if not _UpdateProcThreadAttribute(attribute_list, 0, _PROC_THREAD_ATTRIBUTE_JOB_LIST, job_array,
                                              ctypes.sizeof(job_array), None, None):
                raise _win_error("UpdateProcThreadAttribute(job)")

        startup = _STARTUPINFOEXW()
        startup.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
        startup.StartupInfo.dwFlags = _STARTF_USESTDHANDLES
        startup.StartupInfo.hStdInput, startup.StartupInfo.hStdOutput, startup.StartupInfo.hStdError = std_handles
        startup.lpAttributeList = ctypes.cast(attribute_list, ctypes.c_void_p)

        flags = (_CREATE_SUSPENDED | _CREATE_NO_WINDOW | _CREATE_UNICODE_ENVIRONMENT
                 | _EXTENDED_STARTUPINFO_PRESENT)
        if not _CreateProcessW(executable, command_line, None, None, True, flags, env_block, cwd,
                               ctypes.byref(startup), ctypes.byref(info)):
            raise _win_error("CreateProcessW")
    finally:
        if attribute_list_ready:
            _DeleteProcThreadAttributeList(attribute_list)
        for handle in std_handles:
            _close(handle)

    return Process(int(info.dwProcessId), info.hProcess, info.hThread, _creation_time_of(info.hProcess))


def launch_in_job(job: Job, args: Sequence[str], **kwargs) -> Process:
    """Create suspended inside the job -> resume. On any failure the process is killed and closed."""
    process = launch_suspended(args, job=job, **kwargs)
    try:
        process.resume()
    except BaseException:
        try:
            process.kill()
        except (OSError, ValueError):
            pass
        process.close()
        raise
    return process


def _open_pid(pid: int, access: int):
    if not isinstance(pid, int) or pid <= 0:
        return None
    return _OpenProcess(access, False, pid) or None


def process_creation_time(pid: int) -> Optional[int]:
    """Creation time of the process (FILETIME, 100 ns units), or None when it cannot be read."""
    handle = _open_pid(pid, _PROCESS_QUERY_LIMITED_INFORMATION)
    if not handle:
        return None
    try:
        return _creation_time_of(handle)
    finally:
        _close(handle)


def is_pid_alive(pid: int, creation_time: Optional[int] = None) -> bool:
    """True if the PID is a running process. With creation_time, it must also be that same
    process, which protects against PID reuse."""
    handle = _open_pid(pid, _PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE)
    if not handle:
        # A process we are not allowed to open exists; any other failure means it is gone.
        return ctypes.get_last_error() == _ERROR_ACCESS_DENIED and creation_time is None
    try:
        if _WaitForSingleObject(handle, 0) != _WAIT_TIMEOUT:
            return False
        if creation_time is not None and _creation_time_of(handle) != creation_time:
            return False
        return True
    finally:
        _close(handle)


def is_pid_in_job(pid: int, job: Optional[Job] = None) -> bool:
    """True if the process belongs to `job`, or to any Job Object when job is None."""
    handle = _open_pid(pid, _PROCESS_QUERY_LIMITED_INFORMATION)
    if not handle:
        raise _win_error("OpenProcess")
    try:
        result = w.BOOL()
        if not _IsProcessInJob(handle, job.handle if job is not None else None, ctypes.byref(result)):
            raise _win_error("IsProcessInJob")
        return bool(result.value)
    finally:
        _close(handle)


def ancestor_processes(pid: Optional[int] = None) -> List[tuple]:
    """Verified [(pid, creation_time), ...] chain from `pid` (default: current process) up
    through its ancestors using a Toolhelp32 snapshot.

    Requires parent_creation_time <= child_creation_time at every link so a reused PID is never
    mistaken for a parent.
    """
    target = os.getpid() if pid is None else pid
    if not isinstance(target, int) or target <= 0:
        return []
    cur_ct = process_creation_time(target)
    if cur_ct is None:
        return []

    snapshot = _CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == _INVALID_HANDLE:
        raise _win_error("CreateToolhelp32Snapshot")
    parents = {}
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        more = _Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            parents[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
            more = _Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        _close(snapshot)

    chain = [(target, cur_ct)]
    seen = {target}
    cur_pid = target
    while True:
        parent_pid = parents.get(cur_pid)
        if not parent_pid or parent_pid <= 0 or parent_pid in seen:
            break
        parent_ct = process_creation_time(parent_pid)
        if parent_ct is None or parent_ct > cur_ct:
            break
        seen.add(parent_pid)
        chain.append((parent_pid, parent_ct))
        cur_pid, cur_ct = parent_pid, parent_ct
    return chain
