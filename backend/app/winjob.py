"""Windows Job Object 进程容器：无 Docker 条件下能拿到的最强进程级约束。

黑名单挡不住的东西：模型写出 `node -e "require('child_process').spawn(...)"`，
子进程会脱离 subprocess 的管辖，超时只杀父进程，孙进程变孤儿继续跑。

Job Object 是内核对象，能解决三件事：
1. KILL_ON_JOB_CLOSE —— 句柄一关，整棵进程树被内核连带终止，不留孤儿
2. ProcessMemoryLimit / JobMemoryLimit —— 内存超限直接被系统拒绝分配
3. ActiveProcessLimit —— 限制同时存活的进程数，挡 fork 炸弹

诚实边界：这**不是**容器。进程仍与宿主同用户，文件系统与网络不受内核限制，
那部分靠路径校验与命令白名单兜。真正的强隔离需要容器或低权限账户。
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from ctypes import wintypes
from typing import Any

IS_WINDOWS = os.name == "nt"

JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectExtendedLimitInformation = 9

DEFAULT_MEMORY_BYTES = 512 * 1024 * 1024
DEFAULT_PROCESS_LIMIT = 8


if IS_WINDOWS:
    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class _BASIC_LIMIT(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _EXTENDED_LIMIT(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BASIC_LIMIT),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _k32.SetInformationJobObject.restype = wintypes.BOOL
    _k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _k32.AssignProcessToJobObject.restype = wintypes.BOOL
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.TerminateJobObject.restype = wintypes.BOOL
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, ctypes.c_uint]
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]


class JobContainer:
    """with 语句包住一次命令执行；退出时整棵进程树被内核回收。"""

    def __init__(self, memory_bytes: int = DEFAULT_MEMORY_BYTES,
                 process_limit: int = DEFAULT_PROCESS_LIMIT):
        self.memory_bytes = memory_bytes
        self.process_limit = process_limit
        self.handle: Any = None
        self.active = False
        self.error = ""

    def __enter__(self) -> "JobContainer":
        if not IS_WINDOWS:
            return self
        try:
            self.handle = _k32.CreateJobObjectW(None, None)
            if not self.handle:
                self.error = f"CreateJobObjectW 失败（winerror={ctypes.get_last_error()}）"
                return self
            info = _EXTENDED_LIMIT()
            info.BasicLimitInformation.LimitFlags = (
                JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                | JOB_OBJECT_LIMIT_PROCESS_MEMORY
                | JOB_OBJECT_LIMIT_JOB_MEMORY
                | JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            )
            info.BasicLimitInformation.ActiveProcessLimit = self.process_limit
            info.ProcessMemoryLimit = self.memory_bytes
            info.JobMemoryLimit = self.memory_bytes * 2
            ok = _k32.SetInformationJobObject(
                self.handle, JobObjectExtendedLimitInformation,
                ctypes.byref(info), ctypes.sizeof(info))
            if not ok:
                self.error = f"SetInformationJobObject 失败（winerror={ctypes.get_last_error()}）"
                _k32.CloseHandle(self.handle)
                self.handle = None
                return self
            self.active = True
        except Exception as e:  # noqa: BLE001
            self.error = f"{type(e).__name__}: {e}"
        return self

    def adopt(self, proc: subprocess.Popen) -> bool:
        if not self.active or not IS_WINDOWS:
            return False
        try:
            return bool(_k32.AssignProcessToJobObject(self.handle, int(proc._handle)))  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            return False

    def terminate(self, exit_code: int = 124) -> None:
        if self.active and IS_WINDOWS:
            try:
                _k32.TerminateJobObject(self.handle, exit_code)
            except Exception:  # noqa: BLE001
                pass

    def __exit__(self, *exc) -> None:
        if self.handle and IS_WINDOWS:
            # KILL_ON_JOB_CLOSE：关句柄即杀全树，这是不留孤儿的关键
            try:
                _k32.CloseHandle(self.handle)
            except Exception:  # noqa: BLE001
                pass
            self.handle = None
            self.active = False


def containment_note() -> str:
    if not IS_WINDOWS:
        return "非 Windows：未启用 Job Object，仅超时与输出上限"
    return (f"Job Object 已启用：内存上限 {DEFAULT_MEMORY_BYTES // (1024 * 1024)}MB、"
            f"进程数上限 {DEFAULT_PROCESS_LIMIT}、关闭句柄连带终止整棵进程树")


def python_executable() -> str:
    return sys.executable or "python"