"""
Manages the optional local AI sidecar executable (AI-API.exe) when placed
alongside SystemCleaner.exe. Starts it silently on launch (unless port 5050
is already in use) and terminates the entire process tree on exit.
"""
from __future__ import annotations

import atexit
import ctypes
import os
import socket
import subprocess
import sys
from ctypes import wintypes
from typing import Optional


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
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


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _WindowsJobObject:
    """Binds child processes to the parent lifetime via JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE."""

    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    JobObjectExtendedLimitInformation = 9

    def __init__(self) -> None:
        self._handle = None
        if os.name != "nt":
            return
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.CreateJobObjectW(None, None)
            if not handle:
                return
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = self.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                handle,
                self.JobObjectExtendedLimitInformation,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if ok:
                self._handle = handle
            else:
                kernel32.CloseHandle(handle)
        except Exception:
            self._handle = None

    def assign(self, pid: int) -> None:
        if os.name != "nt" or not self._handle:
            return
        try:
            kernel32 = ctypes.windll.kernel32
            PROCESS_SET_QUOTA = 0x0100
            PROCESS_TERMINATE = 0x0001
            proc_handle = kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)
            if proc_handle:
                try:
                    kernel32.AssignProcessToJobObject(self._handle, proc_handle)
                finally:
                    kernel32.CloseHandle(proc_handle)
        except Exception:
            pass

    def close(self) -> None:
        if os.name == "nt" and self._handle:
            try:
                ctypes.windll.kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None


class LocalServiceManager:
    """Starts and stops AI-API.exe silently alongside System Cleaner."""

    EXE_NAME = "AI-API.exe"
    DEFAULT_HOST = "127.0.0.1"
    DEFAULT_PORT = 5050

    def __init__(self) -> None:
        self._process: Optional[subprocess.Popen] = None
        self._job: Optional[_WindowsJobObject] = None
        self._stopped = False

    @staticmethod
    def _is_port_open(host: str, port: int, timeout: float = 0.3) -> bool:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False

    @classmethod
    def find_executable(cls) -> Optional[str]:
        candidates = []
        if getattr(sys, "frozen", False):
            candidates.append(os.path.join(os.path.dirname(sys.executable), cls.EXE_NAME))
        else:
            project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            candidates.append(os.path.join(project_root, cls.EXE_NAME))
            candidates.append(os.path.join(project_root, "dist", cls.EXE_NAME))

        for path in candidates:
            if os.path.isfile(path):
                return path
        return None

    def start(self) -> bool:
        if self._process is not None and self._process.poll() is None:
            return True
        if self._is_port_open(self.DEFAULT_HOST, self.DEFAULT_PORT):
            return False

        exe_path = self.find_executable()
        if not exe_path:
            return False

        try:
            creation_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            self._process = subprocess.Popen(
                [exe_path],
                cwd=os.path.dirname(exe_path),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creation_flags,
            )
            self._stopped = False
            if os.name == "nt":
                self._job = _WindowsJobObject()
                self._job.assign(self._process.pid)
            atexit.register(self.stop)
            return True
        except Exception as e:
            print(f"[LocalServiceManager] Failed to start {exe_path}: {e}")
            self._process = None
            return False

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True

        proc = self._process
        self._process = None

        if proc is not None and proc.poll() is None:
            if os.name == "nt":
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                        timeout=5,
                    )
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            else:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

        if self._job is not None:
            self._job.close()
            self._job = None
