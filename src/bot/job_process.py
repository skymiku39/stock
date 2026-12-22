"""Bounded subprocess execution for scheduled jobs."""

from __future__ import annotations

import math
import os
import signal
import subprocess
import time


class ProcessCancelled(RuntimeError):
    """The owner requested shutdown; the child tree has been terminated."""


class ProcessTerminationError(RuntimeError):
    """Termination could not be confirmed; callers must not release the queue."""


def run_with_deadline(cmd, *, cwd, env, stdout, timeout: float,
                      cancel_event=None, guard_parent: bool = False, on_start=None,
                      child_job=None) -> int:
    """Wait with a deadline and terminate the owned process tree on timeout.

    ``child_job``（Windows 才用）：見 ``ChildProcessJob``。子行程以暫停狀態建立，放進 job 後才恢復，
    所以它之後啟動的子孫（例如 venv 的 python.exe 啟動器再起的真正直譯器）一定都在 job 內。
    """
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Job timeout must be positive")
    if cancel_event is not None and cancel_event.is_set():
        raise ProcessCancelled("Service stopped before launch")
    kwargs = dict(cwd=cwd, env=env, stdout=stdout, stderr=subprocess.STDOUT)
    if guard_parent:
        # The dashboard worker watches EOF on this pipe to stop if its owner
        # crashes. Keep the write end open for the entire child lifetime.
        kwargs["stdin"] = subprocess.PIPE
    use_job = child_job is not None and _is_windows()
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        if use_job:
            kwargs["creationflags"] |= CREATE_SUSPENDED
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    if use_job:
        try:
            child_job.adopt(proc)
        except BaseException:
            # 連恢復執行都失敗：子行程停在暫停狀態沒用，收掉再往上報。
            try:
                terminate_process_tree(proc)
            except Exception:
                pass
            if proc.stdin is not None:
                proc.stdin.close()
            raise
    try:
        if on_start is not None:
            on_start(proc)
        if cancel_event is None:
            return proc.wait(timeout=timeout)
        deadline = time.monotonic() + timeout
        while True:
            if cancel_event.is_set():
                raise ProcessCancelled("Service stopped during execution")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(cmd, timeout)
            try:
                return proc.wait(timeout=min(0.2, remaining))
            except subprocess.TimeoutExpired:
                pass
    except (subprocess.TimeoutExpired, ProcessCancelled):
        try:
            terminate_process_tree(proc)
        except Exception as exc:
            raise ProcessTerminationError(f"Cannot confirm termination of PID {proc.pid}: {exc}") from exc
        raise
    finally:
        if proc.stdin is not None:
            proc.stdin.close()


CREATE_SUSPENDED = 0x00000004
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9


def _is_windows() -> bool:
    return os.name == "nt"


class _Kernel32JobApi:
    """kernel32 的薄包裝（ctypes）；失敗一律丟 OSError。單元測試用假物件取代。"""

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self._ctypes = ctypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        k.CreateJobObjectW.restype = wintypes.HANDLE
        k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        k.SetInformationJobObject.restype = wintypes.BOOL
        k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k.AssignProcessToJobObject.restype = wintypes.BOOL
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenThread.restype = wintypes.HANDLE
        k.ResumeThread.argtypes = [wintypes.HANDLE]
        k.ResumeThread.restype = wintypes.DWORD
        k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle.restype = wintypes.BOOL

        class THREADENTRY32(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                        ("th32ThreadID", wintypes.DWORD), ("th32OwnerProcessID", wintypes.DWORD),
                        ("tpBasePri", wintypes.LONG), ("tpDeltaPri", wintypes.LONG),
                        ("dwFlags", wintypes.DWORD)]

        class BASIC_LIMIT(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class EXTENDED_LIMIT(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC_LIMIT), ("IoInfo", IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(THREADENTRY32)]
        k.Thread32First.restype = wintypes.BOOL
        k.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(THREADENTRY32)]
        k.Thread32Next.restype = wintypes.BOOL
        self._k = k
        self._thread_entry = THREADENTRY32
        self._extended_limit = EXTENDED_LIMIT

    def _error(self, what: str) -> OSError:
        code = self._ctypes.get_last_error()
        return OSError(code, f"{what} failed: {self._ctypes.FormatError(code).strip()}")

    def create_kill_on_close_job(self) -> int:
        handle = self._k.CreateJobObjectW(None, None)  # 安全屬性為 NULL：handle 不會被子行程繼承
        if not handle:
            raise self._error("CreateJobObjectW")
        info = self._extended_limit()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self._k.SetInformationJobObject(handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                                               self._ctypes.byref(info), self._ctypes.sizeof(info)):
            error = self._error("SetInformationJobObject")
            self._k.CloseHandle(handle)
            raise error
        return handle

    def assign(self, job_handle: int, pid: int) -> None:
        process = self._k.OpenProcess(0x0100 | 0x0001, False, pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        if not process:
            raise self._error("OpenProcess")
        try:
            if not self._k.AssignProcessToJobObject(job_handle, process):
                raise self._error("AssignProcessToJobObject")
        finally:
            self._k.CloseHandle(process)

    def resume(self, pid: int) -> None:
        """恢復以 CREATE_SUSPENDED 建立的行程（Popen 不保留主執行緒 handle，所以列舉執行緒）。"""
        ctypes = self._ctypes
        snapshot = self._k.CreateToolhelp32Snapshot(0x00000004, 0)  # TH32CS_SNAPTHREAD
        if not snapshot or snapshot == ctypes.c_void_p(-1).value:
            raise self._error("CreateToolhelp32Snapshot")
        resumed = 0
        try:
            entry = self._thread_entry()
            entry.dwSize = ctypes.sizeof(entry)
            ok = self._k.Thread32First(snapshot, ctypes.byref(entry))
            while ok:
                if entry.th32OwnerProcessID == pid:
                    thread = self._k.OpenThread(0x0002, False, entry.th32ThreadID)  # THREAD_SUSPEND_RESUME
                    if not thread:
                        raise self._error("OpenThread")
                    try:
                        if self._k.ResumeThread(thread) == 0xFFFFFFFF:
                            raise self._error("ResumeThread")
                    finally:
                        self._k.CloseHandle(thread)
                    resumed += 1
                ok = self._k.Thread32Next(snapshot, ctypes.byref(entry))
        finally:
            self._k.CloseHandle(snapshot)
        if not resumed:
            raise OSError(f"no thread found for PID {pid}")

    def close(self, handle: int) -> None:
        self._k.CloseHandle(handle)


class ChildProcessJob:
    """Windows job object（JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE），讓子行程跟著擁有者一起結束。

    handle 只由建立它的行程持有；這個行程結束（包括被 Stop-ScheduledTask／TerminateProcess 強制結束，
    信號處理程式來不及跑）時 OS 關閉 handle，job 內所有行程一併被結束。放進 job 失敗（例如外層 job
    不允許巢狀）只記警告，子行程照常執行，也就是退回沒有 job 的原本行為。
    """

    def __init__(self, api, handle, logger=None):
        self._api = api
        self._handle = handle
        self._logger = logger
        self.assign_failures = 0

    def adopt(self, proc) -> bool:
        """把以 CREATE_SUSPENDED 建立的子行程放進 job，然後恢復執行；回傳是否放進 job。

        恢復執行失敗才丟例外（子行程會一直停住）；放進 job 失敗只記警告。
        """
        assigned = False
        try:
            self._api.assign(self._handle, proc.pid)
            assigned = True
        except Exception as exc:
            self.assign_failures += 1
            if self._logger is not None:
                log = self._logger.warning if self.assign_failures == 1 else self._logger.debug
                log("子行程 PID %s 無法放進 job object，排程器結束時它不會一併結束：%s", proc.pid, exc)
        self._api.resume(proc.pid)
        return assigned

    def close(self) -> None:
        if self._handle:
            self._api.close(self._handle)
            self._handle = None


def create_child_process_job(logger=None, api=None):
    """建立 ChildProcessJob；非 Windows 或建立失敗時回傳 None（呼叫端照原本方式啟動子行程）。"""
    if not _is_windows():
        return None
    try:
        api = api or _Kernel32JobApi()
        handle = api.create_kill_on_close_job()
    except Exception as exc:
        if logger is not None:
            logger.warning("無法建立 job object，排程器結束時子行程不會一併結束：%s", exc)
        return None
    return ChildProcessJob(api, handle, logger)


def process_created_at(pid):
    import datetime as dt
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return None
        try:
            values = [wintypes.FILETIME() for _ in range(4)]
            if not kernel.GetProcessTimes(handle, *(ctypes.byref(v) for v in values)):
                return None
            created = ((values[0].dwHighDateTime << 32) + values[0].dwLowDateTime) / 10000000 - 11644473600
            return dt.datetime.fromtimestamp(created, dt.timezone.utc).isoformat()
        finally:
            kernel.CloseHandle(handle)
    return dt.datetime.now(dt.timezone.utc).isoformat()


def terminate_process_tree(proc):
    """Terminate only the owned process group/tree and reap its leader."""
    try:
        if os.name == "nt":
            cleanup = subprocess.run(
                ["taskkill.exe", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if cleanup.returncode != 0 and proc.poll() is None:
                raise RuntimeError("Process tree termination failed")
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
