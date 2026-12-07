"""Starting and stopping restic child processes on Windows and POSIX.

On Windows the server has no console, so a console signal can't reach
restic. Each restic process instead gets its own Job Object, created with
KILL_ON_JOB_CLOSE: terminating the job stops restic and any rclone it spawned,
and if the server dies its handles close and the children die with it.
"""

import os
import platform
import signal
import subprocess

from gevent import subprocess as gsubprocess

IS_WINDOWS = os.name == "nt"

# What a stopped process exits with on Windows; restic uses it for "interrupted".
STOPPED_EXIT_CODE = 130

# "Run at low priority". Windows: the below-normal priority class, which
# the job's processes (restic and the rclone it starts) are held to.
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
_JOB_OBJECT_LIMIT_PRIORITY_CLASS = 0x00000020
# POSIX: nice 10, and the lowest best-effort IO priority (Linux). Both are
# inherited by anything restic starts.
LOW_NICE = 10
_IOPRIO_CLASS_BE = 2
_IOPRIO_CLASS_SHIFT = 13
_IOPRIO_WHO_PROCESS = 1
LOW_IOPRIO = (_IOPRIO_CLASS_BE << _IOPRIO_CLASS_SHIFT) | 7
# ioprio_set's system call number per Linux architecture.
_IOPRIO_SET_SYSCALL = {
    "x86_64": 251, "amd64": 251,
    "i386": 289, "i686": 289,
    "aarch64": 30, "arm64": 30,
    "armv7l": 314, "armv6l": 314,
    "ppc64le": 273, "s390x": 282, "riscv64": 30,
}


def _linux_ioprio_setter(machine=None):
    """A function that sets the calling process's IO priority, or None.

    Resolved before the fork: the child only calls it.
    """
    number = _IOPRIO_SET_SYSCALL.get((machine or platform.machine()).lower())
    if number is None:
        return None
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        syscall = libc.syscall
    except (OSError, AttributeError, TypeError):
        return None

    def set_ioprio():
        return syscall(number, _IOPRIO_WHO_PROCESS, 0, LOW_IOPRIO)

    return set_ioprio


def low_priority_preexec(setpriority=None, ioprio=None):
    """The ``preexec_fn`` that lowers a POSIX child's priority.

    Runs in the child between fork and exec, so it must not raise: a
    priority that can't be lowered leaves the backup running as normal.
    """
    setpriority = setpriority or getattr(os, "setpriority", None)

    def lower():
        try:
            setpriority(os.PRIO_PROCESS, 0, LOW_NICE)
        except (OSError, AttributeError, TypeError):
            pass
        if ioprio is not None:
            try:
                ioprio()
            except Exception:
                pass

    return lower


def popen_kwargs(low_priority=False, windows=IS_WINDOWS, linux=None):
    """Platform options for starting restic."""
    kwargs = {
        "stdin": subprocess.DEVNULL,  # restic must never wait for a prompt
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if windows:
        flags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
        if low_priority:
            flags |= BELOW_NORMAL_PRIORITY_CLASS
        kwargs["creationflags"] = flags
    else:
        # Its own session, so signals meant for the server don't reach it.
        kwargs["start_new_session"] = True
        if low_priority:
            if linux is None:
                linux = platform.system() == "Linux"
            kwargs["preexec_fn"] = low_priority_preexec(
                ioprio=_linux_ioprio_setter() if linux else None
            )
    return kwargs

if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9

    class _IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
        )]

    class _BasicLimitInformation(ctypes.Structure):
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

    class _ExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimitInformation),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    def _kernel32():
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
        ]
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        return kernel32


class _WindowsJob:
    """A Job Object holding one restic process and its children."""

    def __init__(self, pid, low_priority=False):
        kernel32 = _kernel32()
        self.handle = kernel32.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        info = _ExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if low_priority:
            # Every process in the job, including rclone, keeps this class.
            info.BasicLimitInformation.LimitFlags |= _JOB_OBJECT_LIMIT_PRIORITY_CLASS
            info.BasicLimitInformation.PriorityClass = BELOW_NORMAL_PRIORITY_CLASS
        process = None
        try:
            if not kernel32.SetInformationJobObject(
                self.handle,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            process = kernel32.OpenProcess(
                _PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid
            )
            if not process:
                raise ctypes.WinError(ctypes.get_last_error())
            if not kernel32.AssignProcessToJobObject(self.handle, process):
                raise ctypes.WinError(ctypes.get_last_error())
        except Exception:
            self.close()
            raise
        finally:
            if process:
                kernel32.CloseHandle(process)

    def terminate(self):
        if self.handle:
            _kernel32().TerminateJobObject(self.handle, STOPPED_EXIT_CODE)

    def close(self):
        # With KILL_ON_JOB_CLOSE this also ends anything still in the job.
        if self.handle:
            _kernel32().CloseHandle(self.handle)
            self.handle = None


class ChildProcess:
    """A started restic process with a platform-appropriate stop."""

    def __init__(self, argv, env, low_priority=False):
        kwargs = popen_kwargs(low_priority)
        self.popen = gsubprocess.Popen(argv, env=env, **kwargs)
        self._job = None
        if IS_WINDOWS:
            try:
                self._job = _WindowsJob(self.popen.pid, low_priority=low_priority)
            except OSError:
                # Already exited, or Job Objects unavailable: plain kill on stop.
                # The creation flag still set restic's own priority.
                self._job = None

    @property
    def pid(self):
        return self.popen.pid

    def poll(self):
        return self.popen.poll()

    def terminate(self):
        """Ask restic to stop (POSIX) or end it and its children (Windows)."""
        if self.popen.poll() is not None:
            return
        if IS_WINDOWS:
            if self._job is not None:
                self._job.terminate()
            else:
                self.popen.kill()
        else:
            self._signal_group(signal.SIGTERM)

    def kill(self):
        if self.popen.poll() is not None:
            return
        if IS_WINDOWS:
            if self._job is not None:
                self._job.terminate()
            else:
                try:
                    self.popen.kill()
                except ProcessLookupError:
                    pass
        else:
            self._signal_group(signal.SIGKILL)

    def _signal_group(self, sig):
        """Signal restic's whole process group (POSIX).

        restic runs in its own session, so its group also holds any rclone it
        started for an ``rclone:`` repository; a kill then ends both.
        """
        try:
            os.killpg(self.popen.pid, sig)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                self.popen.send_signal(sig)
            except ProcessLookupError:
                pass

    def release(self):
        """Close the Job Object handle once the process has exited.

        Its pipes and, on Windows, its process handle are closed too. restic
        treats a lock as stale when its PID is dead on this host, but Windows
        still finds a PID while a handle to it is open, or while the killed
        process had a write into a pipe that nobody reads any more (a
        cancelled download). Without this, ``restic unlock`` after a stop
        leaves the killed process's lock in place for 30 minutes.
        """
        if self._job is not None:
            self._job.close()
            self._job = None
        if self.popen.returncode is None:
            return
        for stream in (self.popen.stdout, self.popen.stderr):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass
        if IS_WINDOWS:
            close = getattr(getattr(self.popen, "_handle", None), "Close", None)
            if close is not None:
                try:
                    close()
                except OSError:
                    pass
