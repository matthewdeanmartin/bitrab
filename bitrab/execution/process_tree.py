"""Start a process so that it can be stopped together with everything it started.

Killing only the shell leaves its children running.  They keep the output pipes open
and carry on working after the job was reported as timed out or cancelled.

POSIX: the process leads its own session, and signals go to the whole group.
Windows: the process is put in a Job Object, which owns all descendants.
"""

from __future__ import annotations

import os
import signal
import subprocess  # nosec
import sys
import time
from contextlib import suppress
from typing import Any

# Processes outlive the calls that start them; ProcessTree.close() is their end.
# pylint: disable=consider-using-with

# How long processes get to react to SIGTERM before SIGKILL.
TERMINATE_GRACE_SECONDS = 2.0


class ProcessTree:
    """A child process with pipes on all three streams, plus all of its descendants."""

    def __init__(self, command: list[str], env: dict[str, str], cwd: str | None) -> None:
        options: dict[str, Any] = {
            "env": env,
            "cwd": cwd,
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if sys.platform == "win32":
            self.job_object = WindowsJobObject()
            try:
                self.process = self.job_object.start(command, options)
            except BaseException:
                self.job_object.close()
                raise
        else:
            self.process = subprocess.Popen(command, start_new_session=True, **options)  # nosec

    def terminate(self) -> None:
        """Stop the process and every descendant that is still running."""
        if sys.platform == "win32":
            self.job_object.terminate()
        else:
            self.signal_group(signal.SIGTERM)
            deadline = time.monotonic() + TERMINATE_GRACE_SECONDS
            while self.group_exists():
                if time.monotonic() >= deadline:
                    self.signal_group(signal.SIGKILL)
                    break
                time.sleep(0.02)
        with suppress(subprocess.TimeoutExpired):
            self.process.wait(timeout=TERMINATE_GRACE_SECONDS)

    def close(self) -> None:
        """Release operating system resources.  Call after :meth:`terminate`."""
        if sys.platform == "win32":
            self.job_object.close()

    if sys.platform != "win32":

        def signal_group(self, signum: int) -> bool:
            """Send *signum* to the process group; return False if no member is left."""
            try:
                os.killpg(self.process.pid, signum)
            except (ProcessLookupError, PermissionError):  # macOS reports zombies as EPERM
                return False
            return True

        def group_exists(self) -> bool:
            """Return True while any member runs.  Reaps the leader, which would count as one."""
            self.process.poll()
            return self.signal_group(0)


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    CREATE_SUSPENDED = 0x00000004
    EXTENDED_LIMIT_INFORMATION = 9
    LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    # Exactly the rights needed to assign, terminate and resume.
    PROCESS_RIGHTS = 0x0100 | 0x0001 | 0x0800

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]

    class BasicLimitInformation(ctypes.Structure):
        """JOBOBJECT_BASIC_LIMIT_INFORMATION."""

        _fields_ = [
            ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
            ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class ExtendedLimitInformation(ctypes.Structure):
        """JOBOBJECT_EXTENDED_LIMIT_INFORMATION."""

        _fields_ = [
            ("BasicLimitInformation", BasicLimitInformation),
            ("IoInfo", ctypes.c_ulonglong * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    def check(succeeded: Any) -> None:
        """Raise the last Windows error unless the call succeeded."""
        if not succeeded:
            raise ctypes.WinError(ctypes.get_last_error())

    class WindowsJobObject:
        """A Job Object that kills its processes when terminated or closed."""

        def __init__(self) -> None:
            self.handle = kernel32.CreateJobObjectW(None, None)
            check(self.handle)
            limits = ExtendedLimitInformation()
            limits.BasicLimitInformation.LimitFlags = LIMIT_KILL_ON_JOB_CLOSE
            check(
                kernel32.SetInformationJobObject(
                    self.handle, EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits)
                )
            )

        def start(self, command: list[str], options: dict[str, Any]) -> subprocess.Popen[bytes]:
            """Start *command* inside the job.

            The process starts suspended.  Git's bash.exe is a launcher that starts the
            real bash at once, which could otherwise happen before the assignment.
            """
            process = subprocess.Popen(command, creationflags=CREATE_SUSPENDED, **options)  # nosec
            handle = kernel32.OpenProcess(PROCESS_RIGHTS, False, process.pid)
            try:
                check(handle)
                check(kernel32.AssignProcessToJobObject(self.handle, handle))
                if ntdll.NtResumeProcess(handle) != 0:
                    raise OSError(f"Could not resume process {process.pid}")
            except BaseException:
                process.kill()
                raise
            finally:
                if handle:
                    kernel32.CloseHandle(handle)
            return process

        def terminate(self) -> None:
            """Kill every process in the job."""
            if self.handle:
                kernel32.TerminateJobObject(self.handle, 1)

        def close(self) -> None:
            """Close the handle, which also kills anything still in the job."""
            if self.handle:
                kernel32.CloseHandle(self.handle)
                self.handle = None
