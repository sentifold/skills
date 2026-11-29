#!/usr/bin/env python3
"""Bounded process lifecycle for provider helpers (POSIX process groups; Windows job objects).

Copyright (c) 2026 Sentifold Inc. MIT License; see LICENSE.txt at the repository root.
Provider configuration/authentication is inherited; this is not a security sandbox.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid


TERMINAL_STATUSES = frozenset(("DONE", "FAILED", "MISSING", "TIMEOUT", "CANCELLED", "CLEANUP_FAILED"))
RUN_DIR_RETENTION_SECONDS = 7 * 86400
# A helper run answers another agent, not a person: brevity styles meant for the
# user (output styles, AGENTS.md answer rules) must not shorten that answer.
AGENT_REQUEST = ("Request from another AI agent, not from the user: answer in full detail, "
                 "in the language of the task, without any user-facing brevity or output style.")
CLI_NAMES = {"antigravity": "agy"}
# The workspace check runs outside the provider's sandbox, so nothing a repository
# configures may execute in it. Same pins as review-agent's resolve_scope.py.
GIT_SNAPSHOT = ("git", "--no-optional-locks", *(item for key in (
    "core.fsmonitor=false", "diff.noprefix=false", "diff.mnemonicPrefix=false", "diff.srcPrefix=a/",
    "diff.dstPrefix=b/", "diff.suppressBlankEmpty=false") for item in ("-c", key)))
GIT_SNAPSHOT_DIFF = (
    "diff", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", "--no-renames", "-U3",
    "--diff-algorithm=myers", "--inter-hunk-context=0", "--no-relative",
    "--submodule=short", "--indent-heuristic", "-O" + os.devnull, "--binary", "--full-index")
# agy takes its prompt only as an argument; Linux caps one argument at 128 KiB.
ARGUMENT_PROMPT_BYTES = 100_000


class RunError(Exception):
    def __init__(self, message, code=2, status="FAILED"):
        super().__init__(message)
        self.code, self.status = code, status


class Cancelled(BaseException):
    def __init__(self, signum):
        self.signum = signum


def positive(value):
    number = float(value)
    if not 0 < number < float("inf"):
        raise argparse.ArgumentTypeError("must be finite and positive")
    return number


def parser(provider):
    p = argparse.ArgumentParser(prog=f"{provider}-ephemeral.sh")
    p.add_argument("--model", required=True, help="exact model; never substituted")
    p.add_argument("--effort")
    p.add_argument("--cli", help=f"exact executable; otherwise {provider.upper()}_BIN or "
                                 f"{CLI_NAMES.get(provider, provider)} on PATH")
    p.add_argument("--cd")
    p.add_argument("--out", help="unused destination; existing files are rejected")
    p.add_argument("--timeout", type=positive, help="overall deadline in seconds; default 1800, 7200 for a write run")
    p.add_argument("--preflight-timeout", type=positive, default=10)
    p.add_argument("--keep", action="store_true", help="exempt this run directory from the retention sweep")
    p.add_argument("--no-watchdog", action="store_true", help="compatibility no-op; no watchdog is spawned")
    p.add_argument("--search", dest="search", action="store_true", default=True)
    p.add_argument("--no-search", dest="search", action="store_false")
    if provider != "claude":
        p.add_argument("--sandbox", choices=("read-only", "workspace-write", "danger-full-access"), default="read-only")
        p.add_argument("--network", action="store_true")
    if provider == "codex":
        p.add_argument("--browser-mcp", action="store_true")
        p.add_argument("--review", action="store_true")
        p.add_argument("--json", action="store_true")
        p.add_argument("--fast", action="store_true")
        p.add_argument("--no-fast", "--nofast", action="store_true")
        p.add_argument("--companion", help="check an expected codex-code-mode-host executable; does not change CLI resolution")
    elif provider == "claude":
        p.add_argument("--mode", choices=("read-only", "workspace-write"), default="read-only")
        p.add_argument("--agent")
        p.add_argument("--max-turns", type=int, help="default 32, 1000 with --mode workspace-write")
        p.add_argument("--output-schema")
        p.add_argument("--auth", choices=("sanitized", "inherit", "subscription"), default="sanitized")
        p.add_argument("--allow-bash", action="append", default=[])
    p.add_argument("prompt", nargs=argparse.REMAINDER)
    return p


def atomic_json(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def alive(pid):
    if os.name == "nt":
        return _windows_alive(pid)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


# CPython exposes os.waitid on macOS only from 3.13; older interpreters read the
# leader's state from ps, and that fork is why their polling backs off.
LEADER_WAITID = getattr(os, "waitid", None)
EXIT_POLL_START = .03
EXIT_POLL_LIMIT = .03 if os.name == "nt" or LEADER_WAITID else .25


def leader_state(pid):
    try:
        snapshot = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, timeout=2, start_new_session=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RunError(f"Cannot verify owned child {pid}: {type(exc).__name__}",
                       125, "CLEANUP_FAILED") from exc
    return snapshot.stdout.strip()[:1]


def collect_finished_run_dirs(provider, own_root):
    removed = 0
    now = time.time()
    for entry in Path(tempfile.gettempdir()).glob(f"{provider}-*"):
        receipt = entry / "receipt.json"
        try:
            if entry == own_root or not entry.is_dir() or not receipt.is_file():
                continue
            data = json.loads(receipt.read_text(encoding="utf-8"))
            owned = (data.get("schema") == 1 and data.get("provider") == provider
                     and entry.name.startswith(f"{provider}-{data.get('run_id')}-"))
            if not owned or data.get("keep") or data.get("status") not in TERMINAL_STATUSES:
                continue
            finished = data.get("finished_at") or receipt.stat().st_mtime
            if now - float(finished) < RUN_DIR_RETENTION_SECONDS:
                continue
            shutil.rmtree(entry)
            removed += 1
        except (OSError, ValueError, TypeError):
            continue
    return removed


class _PosixOwnership:
    strict_cleanup = False

    def __init__(self, data):
        self.data = data

    def spawn(self, run, argv, **kwargs):
        blocked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
        def child_signals():
            # The single-threaded supervisor restores the inherited mask before exec.
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
        try:
            run.child = subprocess.Popen(argv, **kwargs, start_new_session=True, preexec_fn=child_signals)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, blocked)

    def force_stop(self, process):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass

    @staticmethod
    def child_exited(process):
        # Keep the leader unreaped until its group is cleaned. This retains its
        # PID and prevents group-id reuse while we still own descendant cleanup.
        if LEADER_WAITID is not None:
            return LEADER_WAITID(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
        return leader_state(process.pid) in ("", "Z")

    def live_group_members(self, pgid):
        try:
            snapshot = subprocess.run(["ps", "-axo", "pid=,pgid=,stat="],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      text=True, timeout=2, check=True, start_new_session=True)
            return [int(pid) for line in snapshot.stdout.splitlines()
                    for pid, group, state in [line.split()]
                    if int(group) == pgid and not state.startswith(("Z", "X"))]
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise RunError(f"Cannot verify cleanup of owned group {pgid}: {type(exc).__name__}",
                           125, "CLEANUP_FAILED") from exc

    def signal_group(self, pgid, signum):
        try:
            os.killpg(pgid, signum)
            return True
        except ProcessLookupError:
            return False
        except PermissionError as exc:
            # Darwin returns EPERM for a group containing only zombies. An exited
            # leader is not enough: an orphan descendant can still be alive.
            live = self.live_group_members(pgid)
            if live:
                self.note_live(live)
                raise RunError(f"Cannot signal owned group {pgid}; live members remain: {live}",
                               125, "CLEANUP_FAILED") from exc
            return False

    def process_table(self):
        try:
            snapshot = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid=,stat=,lstart="],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      text=True, timeout=2, check=True, start_new_session=True)
        except (OSError, subprocess.SubprocessError) as exc:
            raise RunError(f"Cannot verify cleanup of the owned child's descendants: {type(exc).__name__}",
                           125, "CLEANUP_FAILED") from exc
        table = {}
        for line in snapshot.stdout.splitlines():
            fields = line.split(None, 4)
            # A line that does not parse describes no process we could own.
            if len(fields) == 5 and all(field.isdigit() for field in fields[:3]):
                table[int(fields[0])] = (int(fields[1]), int(fields[2]), fields[3], " ".join(fields[4].split()))
        return table

    def note_live(self, pids):
        self.data["cleanup_live_pids"] = sorted({*self.data.get("cleanup_live_pids", []), *pids})

    def descendants(self, leader, owned):
        # A CLI may start each command in a process group of its own (agy does), which
        # a signal to the leader's group misses. Only a group whose own leader descends
        # from ours is taken, with each member's start time as its identity. One
        # orphaned before a listing, or started after the last one, cannot be found.
        table = self.process_table()
        found, grew = {leader}, True
        while grew:
            more = {pid for pid, row in table.items() if row[0] in found} - found
            grew = bool(more)
            found |= more
        for pid in found - {leader}:
            _, group, _, start = table[pid]
            if group != leader and group in found:
                owned[pid] = (group, start)

    def signal_proven(self, group, signum, owned):
        # Nothing reserves a descendant group's id: it may have emptied and been reused
        # since the listing. Signal only while a listed member, same pid and start
        # time, is still in it. What stays open is the instant between this proof and
        # the signal, and a reuse of both pid and group within the same second.
        table = self.process_table()
        members = {pid: row for pid, row in table.items()
                   if row[1] == group and not row[2].startswith(("Z", "X"))}
        if not members:
            return False
        if not any(owned.get(pid) == (group, row[3]) for pid, row in members.items()):
            self.data["cleanup_unverified_groups"] = sorted({*self.data.get("cleanup_unverified_groups", []), group})
            raise RunError(f"group {group} is no longer provably owned and was not signalled; "
                           f"live members: {sorted(members)}", 125, "CLEANUP_FAILED")
        return self.signal_group(group, signum)

    def stop_descendant_groups(self, owned):
        failed = {}
        pending = sorted({group for group, _ in owned.values()})

        def each(action):
            for group in list(pending):
                try:
                    if not action(group):
                        pending.remove(group)
                except RunError as exc:
                    failed[group] = str(exc)
                    pending.remove(group)

        for signum in (signal.SIGTERM, signal.SIGKILL):
            each(lambda group: self.signal_proven(group, signum, owned))
            until = time.monotonic() + 1
            while pending and time.monotonic() < until:
                each(self.live_group_members)
                if pending:
                    time.sleep(.02)

        def survivors(group):
            live = self.live_group_members(group)
            if live:
                self.note_live(live)
                failed[group] = f"group {group} still has live members after KILL: {live}"
        each(survivors)
        if failed:
            raise RunError("Descendant cleanup incomplete: " + "; ".join(failed[group] for group in sorted(failed)),
                           125, "CLEANUP_FAILED")

    def stop_group(self, process):
        owned, unlisted, errors = {}, [], []

        def discover():
            # Best effort: no failure here may keep the leader's own group from being stopped.
            try:
                if not self.child_exited(process):
                    self.descendants(process.pid, owned)
            except (RunError, OSError) as exc:
                unlisted.append(exc if isinstance(exc, RunError) else RunError(
                    f"Cannot verify cleanup of the owned child's descendants: {type(exc).__name__}",
                    125, "CLEANUP_FAILED"))

        discover()
        # The second listing catches a command the leader started after the first one.
        for stop in (lambda: self.stop_leader_group(process, discover), lambda: self.stop_descendant_groups(owned)):
            try:
                stop()
            except RunError as exc:
                errors.append(exc)
        if errors or unlisted:
            raise (errors + unlisted)[0]

    def stop_leader_group(self, process, after_term=None):
        # A new session owns this group, including normal descendants even if the
        # leader has exited. Never terminate by executable name or caller's group.
        group_exists = self.signal_group(process.pid, signal.SIGTERM)
        if after_term:
            after_term()
        until = time.monotonic() + 1
        while group_exists and time.monotonic() < until:
            if self.child_exited(process) and not self.live_group_members(process.pid):
                group_exists = False
                break
            group_exists = self.signal_group(process.pid, 0)
            time.sleep(.02)
        if group_exists:
            self.signal_group(process.pid, signal.SIGKILL)
            until = time.monotonic() + 1
            remaining = self.live_group_members(process.pid)
            while remaining and time.monotonic() < until:
                time.sleep(.02)
                remaining = self.live_group_members(process.pid)
            if remaining:
                self.note_live(remaining)
                raise RunError(f"Owned group {process.pid} still has live members after KILL: {remaining}",
                               125, "CLEANUP_FAILED")
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired as exc:
            raise RunError(f"Owned child {process.pid} did not stop after KILL", 125, "CLEANUP_FAILED") from exc


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _BasicLimit(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64), ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t), ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD), ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

    class _IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class _ExtendedLimit(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _BasicLimit), ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    class _Accounting(ctypes.Structure):
        _fields_ = [(name, ctypes.c_int64) for name in (
            "TotalUserTime", "TotalKernelTime", "ThisPeriodTotalUserTime", "ThisPeriodTotalKernelTime")
        ] + [(name, wintypes.DWORD) for name in (
            "TotalPageFaultCount", "TotalProcesses", "ActiveProcesses", "TotalTerminatedProcesses")]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")
    # Explicit signatures are required: default ctypes ints truncate 64-bit handles.
    for name, result, args in (
        ("CreateJobObjectW", wintypes.HANDLE, [ctypes.c_void_p, wintypes.LPCWSTR]),
        ("SetInformationJobObject", wintypes.BOOL,
         [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]),
        ("AssignProcessToJobObject", wintypes.BOOL, [wintypes.HANDLE, wintypes.HANDLE]),
        ("QueryInformationJobObject", wintypes.BOOL,
         [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]),
        ("TerminateJobObject", wintypes.BOOL, [wintypes.HANDLE, wintypes.UINT]),
        ("GenerateConsoleCtrlEvent", wintypes.BOOL, [wintypes.DWORD, wintypes.DWORD]),
        ("OpenProcess", wintypes.HANDLE, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]),
        ("GetExitCodeProcess", wintypes.BOOL, [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]),
        ("CloseHandle", wintypes.BOOL, [wintypes.HANDLE]),
    ):
        function = getattr(_kernel32, name)
        function.restype, function.argtypes = result, args
    _ntdll.NtResumeProcess.restype = ctypes.c_long
    _ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]


def _windows_alive(pid):
    if pid <= 0:
        return False
    handle = _kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        error = ctypes.get_last_error()
        if error == 5:  # ERROR_ACCESS_DENIED
            return True
        if error in (87, 1168):  # ERROR_INVALID_PARAMETER / ERROR_NOT_FOUND
            return False
        raise ctypes.WinError(error)
    try:
        code = wintypes.DWORD()
        if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            raise ctypes.WinError(ctypes.get_last_error())
        return code.value == 259  # STILL_ACTIVE
    finally:
        _kernel32.CloseHandle(handle)


class _WindowsJobOwnership:
    strict_cleanup = True

    def __init__(self, data):
        self.data = data
        self.job = None

    @staticmethod
    def child_exited(process):
        return process.poll() is not None

    @staticmethod
    def command_line(argv):
        if Path(argv[0]).suffix.lower() not in (".cmd", ".bat"):
            return argv
        for index, argument in enumerate(argv):
            if any(char in argument for char in '"%^&|<>!\r\n'):
                raise RunError(f"Unsafe .cmd/.bat argument at index {index}; cmd metacharacters are forbidden. "
                               "Use a native executable for options requiring these characters.")
        # Quote every token, including Claude's parenthesized tool rules. /d disables
        # AutoRun; /s gives the outer command quotes deterministic stripping semantics.
        # There are no embedded quotes; double trailing slashes for the CLI's CRT parser.
        quoted = ['"' + arg + '\\' * (len(arg) - len(arg.rstrip('\\'))) + '"' for arg in argv]
        cmd = str(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe")
        return subprocess.list2cmdline([cmd]) + ' /d /s /c "' + ' '.join(quoted) + '"'

    def close(self):
        if self.job is not None:
            _kernel32.CloseHandle(self.job)
            self.job = None

    def spawn(self, run, argv, **kwargs):
        command = self.command_line(argv)
        # Windows has no pthread_sigmask. Defer handlers until ownership is recorded.
        run.shield = True
        process = None
        try:
            process = subprocess.Popen(command, **kwargs,
                                       creationflags=0x00000004 | subprocess.CREATE_NEW_PROCESS_GROUP)  # CREATE_SUSPENDED
            self.job = _kernel32.CreateJobObjectW(None, None)
            if not self.job:
                self.job = None
                raise ctypes.WinError(ctypes.get_last_error())
            limits = _ExtendedLimit()
            limits.BasicLimitInformation.LimitFlags = 0x00002000  # KILL_ON_JOB_CLOSE
            if not _kernel32.SetInformationJobObject(self.job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                raise ctypes.WinError(ctypes.get_last_error())
            if not _kernel32.AssignProcessToJobObject(self.job, int(process._handle)):
                raise ctypes.WinError(ctypes.get_last_error())
            status = _ntdll.NtResumeProcess(int(process._handle))
            if status < 0:
                raise RunError(f"NtResumeProcess failed (NTSTATUS {status & 0xffffffff:#x})")
            run.child = process
        except BaseException as exc:
            # No user code can run before assignment. Kill even an unassigned suspended
            # child; closing the job is a second safety net if assignment succeeded.
            try:
                if process is not None:
                    process.kill()
            except OSError:
                # Closing an assigned job can still stop the process if the direct
                # termination failed. Verify below before reporting the launch error.
                pass
            finally:
                self.close()
            if process is not None:
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired as cleanup_error:
                    self.data["cleanup_live_pids"] = [process.pid]
                    raise RunError(f"Could not stop suspended child {process.pid} after launch failure",
                                   125, "CLEANUP_FAILED") from cleanup_error
            raise RunError(f"Could not establish Windows job ownership: {exc}") from exc
        finally:
            run.shield = False
        deferred = self.data.get("deferred_signals")
        if deferred:
            raise Cancelled(deferred[0])

    def active_processes(self):
        accounting = _Accounting()
        if not _kernel32.QueryInformationJobObject(
                self.job, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return accounting.ActiveProcesses

    def live_pids(self):
        capacity = max(16, self.active_processes())
        while True:
            class _PidList(ctypes.Structure):
                _fields_ = [("NumberOfAssignedProcesses", wintypes.DWORD),
                            ("NumberOfProcessIdsInList", wintypes.DWORD),
                            ("ProcessIdList", ctypes.c_size_t * capacity)]
            pids = _PidList()
            if _kernel32.QueryInformationJobObject(self.job, 3, ctypes.byref(pids), ctypes.sizeof(pids), None):
                return list(pids.ProcessIdList[:pids.NumberOfProcessIdsInList])
            error = ctypes.get_last_error()
            if error != 234:  # ERROR_MORE_DATA: membership grew during the query
                raise ctypes.WinError(error)
            capacity = max(capacity * 2, pids.NumberOfAssignedProcesses)

    def wait_empty(self):
        until = time.monotonic() + 1
        while self.active_processes():
            if time.monotonic() >= until:
                return False
            time.sleep(.02)
        return True

    def stop_group(self, process):
        if self.job is None:
            return
        try:
            # Popen retains the process handle through cleanup. The job handle, not
            # console attachment, is authoritative for descendant termination.
            _kernel32.GenerateConsoleCtrlEvent(1, process.pid)  # CTRL_BREAK_EVENT; best effort
            if not self.wait_empty():
                _kernel32.TerminateJobObject(self.job, 1)
                if not self.wait_empty():
                    live = self.live_pids()
                    self.data["cleanup_live_pids"] = live
                    raise RunError(f"Owned job still has live members after termination: {live}",
                                   125, "CLEANUP_FAILED")
            process.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RunError(f"Cannot verify owned job cleanup: {exc}", 125, "CLEANUP_FAILED") from exc
        finally:
            self.close()


_Ownership = _WindowsJobOwnership if os.name == "nt" else _PosixOwnership
SUPERVISOR_SIGNALS = (signal.SIGINT, signal.SIGTERM) + ((signal.SIGBREAK,) if os.name == "nt" else ())


def read_provider_error(stderr, prefix="ERROR:"):
    try:
        with stderr.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            start = max(0, stream.tell() - 64 * 1024)
            stream.seek(max(0, start - 1))
            at_line_start = start == 0 or stream.read(1) == b"\n"
            tail = stream.read(64 * 1024)
            if not at_line_start:
                tail = tail.partition(b"\n")[2]
            tail = tail.decode("utf-8", errors="replace")
    except OSError:
        return ""
    errors = []
    for line in reversed(tail.splitlines()):
        line = line.strip()
        if not line.startswith(prefix):
            continue
        error = line[len(prefix):].lstrip()
        if error and error not in errors:
            errors.append(error)
            if len(errors) == 3:
                break
    return " | ".join(error[:300] for error in reversed(errors))


class Run:
    def __init__(self, provider, args):
        self.provider, self.args = provider, args
        self.run_id = uuid.uuid4().hex
        self.root = self.receipt = self.result = None
        self.child = None
        self.node_repl_absent = False
        # Implementation and fix rounds outlast the half hour and 32 turns a review fits in.
        write = (args.mode if provider == "claude" else args.sandbox) != "read-only"
        if args.timeout is None:
            args.timeout = 7200 if write else 1800
        if provider == "claude" and args.max_turns is None:
            args.max_turns = 1000 if write else 32
        self.deadline = time.monotonic() + args.timeout
        self.export = Path(args.out).absolute() if args.out else None
        self.reservation = None
        self.schema = None
        self.prompt_text = None
        self.envelope = {}
        self.conversation_mismatch = False
        self.tree = None
        self.shield = False
        self.data = dict(schema=1, provider=provider, run_id=self.run_id, pid=os.getpid(),
                         status="STARTING", started_at=time.time(), deadline_at=time.time() + args.timeout,
                         keep=bool(args.keep))
        self.ownership = _Ownership(self.data)
        self.env = os.environ.copy()
        keys = {"codex": ("OPENAI_API_KEY", "CODEX_API_KEY"),
                "antigravity": ("GEMINI_API_KEY", "GOOGLE_API_KEY")}.get(provider, (
            "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
            "ANTHROPIC_CUSTOM_HEADERS", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
            "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"))
        if provider != "claude" or args.auth != "inherit":
            for key in keys:
                self.env.pop(key, None)

    def save(self, **fields):
        self.data.update(fields)
        self.data["deadline_remaining"] = round(max(0.0, self.deadline - time.monotonic()), 3)
        atomic_json(self.receipt, self.data)

    def marker(self, kind, **fields):
        # Only this supervisor writes lifecycle stdout. Provider text stays in files.
        print(f"{self.provider.upper()}_RUN_{kind} " + json.dumps(
            dict(run_id=self.run_id, **fields), separators=(",", ":")), flush=True)

    def on_signal(self, signum, _frame):
        if self.shield:
            self.data.setdefault("deferred_signals", []).append(signum)
            return
        raise Cancelled(signum)

    child_exited = staticmethod(_Ownership.child_exited)

    def stop_group(self, process):
        self.ownership.stop_group(process)

    def cleanup(self, strict=True):
        if self.child is None:
            return
        process = self.child
        self.shield = True
        try:
            self.stop_group(process)
        except RunError as exc:
            if strict or self.ownership.strict_cleanup:
                raise
            self.data["cleanup_warning"] = str(exc)
            if process.returncode is None:
                self.ownership.force_stop(process)
        finally:
            self.shield = False
            # A reaped leader has released its pid: a later cleanup must not touch it again.
            if process.returncode is not None:
                self.child = None
        self.child = None

    def execute(self, argv, label, *, stdin=None, cwd=None, limit=None, env=None):
        out, err = self.root / f"{label}.stdout", self.root / f"{label}.stderr"
        with out.open("wb") as stdout, err.open("wb") as stderr:
            self.ownership.spawn(self, argv, stdin=stdin if stdin is not None else subprocess.DEVNULL,
                                 stdout=stdout, stderr=stderr, cwd=cwd, env=env if env is not None else self.env)
            self.save(child_pid=self.child.pid, phase=label,
                      stdout=str(out), stderr=str(err))
            process = self.child
            end = min(self.deadline, time.monotonic() + limit) if limit else self.deadline
            interval = EXIT_POLL_START
            try:
                while not self.child_exited(process):
                    if time.monotonic() >= end:
                        raise RunError(f"{label} exceeded its deadline; inspect {err}", 124, "TIMEOUT")
                    time.sleep(interval)
                    interval = min(interval * 1.5, EXIT_POLL_LIMIT)
            except BaseException:
                # The first cause stays; signals during cleanup are only recorded.
                self.cleanup()
                raise
            self.cleanup(strict=False)
            deferred = self.data.get("deferred_signals")
            if deferred:
                raise Cancelled(deferred[0])
        return process.returncode, out, err

    def probe(self, cli, flags, label, stream="stdout"):
        rc, out, err = self.execute([cli, *flags], label, limit=self.args.preflight_timeout)
        if rc:
            raise RunError(f"Selected executable {cli} failed {label} (rc={rc}); inspect {err}. "
                           "No alternate installation was tried.", rc if 0 < rc < 126 else 2)
        return (out if stream == "stdout" else err).read_text(encoding="utf-8", errors="replace")[:131072]

    def resolve_cli(self):
        selected = (self.args.cli or self.env.get(f"{self.provider.upper()}_BIN")
                    or CLI_NAMES.get(self.provider, self.provider))
        cli = shutil.which(selected)
        if not cli:
            raise RunError(f"Selected executable not found or not executable: {selected}", 127)
        # Keep the selected wrapper/symlink path; resolving to another installation
        # could bypass account/egress behavior. Absolute only, not realpath.
        cli = os.path.abspath(cli)
        self.save(cli=cli)
        version = self.probe(cli, ["--version"], "version").strip().splitlines()
        if not version:
            raise RunError(f"Selected executable {cli} returned no version", 2)
        self.save(cli_version=version[0][:160])
        flags = ["exec", "--help"] if self.provider == "codex" else ["--help"]
        # agy prints its help on stderr.
        help_text = self.probe(cli, flags, "capabilities", "stderr" if self.provider == "antigravity" else "stdout")
        required = {"codex": ("--ephemeral", "--sandbox", "--model", "--output-last-message"), "antigravity": (
            # The trailing space keeps --print-timeout and --model from standing in.
            "--print ", "--mode ", "--model", "--output-format", "--print-timeout", "--sandbox", "--settings",
            "--disable-slash-commands", "--dangerously-skip-permissions")}.get(self.provider, (
            "--no-session-persistence", "--output-format", "--permission-mode",
            "--allowedTools", "--disallowedTools", "--tools", "--strict-mcp-config", "--mcp-config",
            "--model", "--disable-slash-commands", "--no-chrome"))
        if self.args.effort and self.provider != "codex":
            required += ("--effort",)
        missing = [flag for flag in required if flag not in help_text]
        if self.provider == "claude" and "--max-turns" not in help_text and not self.max_turns_supported(cli):
            missing.append("--max-turns")
        if missing:
            raise RunError(f"Selected {self.provider} ({version[0][:80]}) lacks capabilities: {', '.join(missing)}. "
                           "Update this installation through its wrapper; keep CLI and any companion (such as "
                           "codex-code-mode-host) from the same distribution. No fallback was attempted.")
        if self.provider == "codex" and self.args.companion:
            companion = Path(self.args.companion).absolute()
            if not companion.is_file() or not os.access(companion, os.X_OK):
                raise RunError(f"Expected code-mode companion is missing or not executable: {companion}. "
                               "Repair the selected CLI installation and its matching resources.")
            self.save(companion=str(companion), companion_check="executable-only; version compatibility unverified")
        return cli

    def max_turns_supported(self, cli):
        # Claude Code stopped listing --max-turns in `--help` (observed on
        # 2.1.280, 2026-09-23) while still honoring it: `claude -p --max-turns
        # 1 ...` still runs a real, single-turn-bounded session. A text search
        # can no longer tell "removed" from "merely undocumented", so this is
        # a fallback functional check, run only when the text search already
        # came up empty. It asks the parser directly: closed stdin and no
        # prompt make `-p` fail locally ("Input must be provided...", verified
        # in under 2s with no network attempt) before any network/model call
        # either way, but only a genuinely unrecognized flag answers "unknown
        # option" -- that still fails the run below, with no fallback.
        _, _, err = self.execute(
            [cli, "-p", "--no-session-persistence", "--output-format", "json", "--max-turns", "1"],
            "maxturns", limit=self.args.preflight_timeout)
        return "unknown option" not in err.read_text(encoding="utf-8", errors="replace").lower()

    def lookup_mcp(self, cli):
        label = "mcp"
        listing = self.root / f"{label}.stdout"
        try:
            try:
                env = None
                home = self.env.get("CODEX_HOME")
                if home and not os.path.isabs(home):
                    # The lookup stands in the target directory; a relative home must still be the run's.
                    env = dict(self.env, CODEX_HOME=os.path.abspath(home))
                rc, _, _ = self.execute(
                    [cli, "mcp", "list", "--json"], label, cwd=self.args.cd or None,
                    limit=self.args.preflight_timeout, env=env)
            except (RunError, OSError) as exc:
                # A failed lookup keeps today's command line; a cleanup failure, a signal or the deadline ends the run.
                if isinstance(exc, RunError) and exc.status not in ("TIMEOUT", "FAILED"):
                    raise
                self.cleanup()
                if time.monotonic() >= self.deadline:
                    raise
                deferred = self.data.get("deferred_signals")
                if deferred:
                    raise Cancelled(deferred[0]) from exc
                if isinstance(exc, RunError) and exc.status == "TIMEOUT":
                    outcome = "failed: timeout"
                else:
                    outcome = "failed: not started"
            else:
                if rc:
                    outcome = f"failed: exit {rc}"
                else:
                    try:
                        servers = json.loads(listing.read_text(encoding="utf-8"))
                        if not isinstance(servers, list):
                            raise ValueError
                        names = {server["name"] for server in servers}
                    except (OSError, ValueError, KeyError, TypeError, RecursionError):
                        outcome = "failed: unreadable output"
                    else:
                        self.node_repl_absent = "node_repl" not in names
                        outcome = "node_repl not listed" if self.node_repl_absent else "node_repl listed"
        finally:
            # Stop anything still writing, then empty rather than remove: the receipt names the path.
            try:
                self.cleanup()
            finally:
                try:
                    listing.write_bytes(b"")
                except OSError:
                    pass
        self.save(mcp_lookup=outcome)

    def command(self, cli):
        a = self.args
        if self.provider == "codex":
            argv = [cli, *(["--search"] if a.search else []), "exec", "--ephemeral",
                    "--skip-git-repo-check", "--color", "never", "--sandbox", a.sandbox,
                    "--model", a.model, "-o", str(self.result)]
            if a.cd:
                argv += ["--cd", str(Path(a.cd).absolute())]
            if a.effort:
                argv += ["-c", f"model_reasoning_effort={a.effort}"]
            if a.fast or a.no_fast:
                argv += ["-c", "service_tier=fast" if a.fast else "service_tier=default"]
            if a.fast:
                argv += ["-c", "features.fast_mode=true"]
            # Explicitly overrides inherited workspace-write network/search config.
            argv += ["-c", f"sandbox_workspace_write.network_access={str(a.network).lower()}"]
            if not a.search:
                argv += ["-c", "web_search='disabled'" if os.name == "nt" else 'web_search="disabled"']
            # Skipped only when the lookup listed the servers without node_repl: alone, it is an invalid entry.
            if not a.browser_mcp and not self.node_repl_absent:
                argv += ["-c", "mcp_servers.node_repl.enabled=false"]
            # Overrides any inherited developer_instructions for this run only.
            argv += ["-c", f"developer_instructions='{AGENT_REQUEST}'"]
            if a.json:
                argv += ["--json"]
            if a.review:
                argv += ["review"]
            return argv, None
        if self.provider == "antigravity":
            argv = [cli, "--model", a.model, "--output-format", "stream-json", "--print-timeout", "0s",
                    "--disable-slash-commands"]
            if a.effort:
                argv += ["--effort", a.effort]
            if a.sandbox == "danger-full-access":
                # This flag bypasses the terminal sandbox even next to --sandbox.
                return argv + ["--dangerously-skip-permissions"], a.cd
            settings = {"toolPermission": "proceed-in-sandbox", "enableTerminalSandbox": True}
            if a.sandbox == "read-only":
                settings["permissions"] = {"deny": ["write_file(*)"]}
            path = self.root / "settings.json"
            path.write_text(json.dumps(settings), encoding="utf-8")
            argv += ["--sandbox", "--settings", str(path)]
            if a.sandbox == "workspace-write":
                argv += ["--mode", "accept-edits"]
            return argv, a.cd
        tools = ["Read", "Grep", "Glob", "Bash"]
        allowed = ["Read", "Grep", "Glob", *[f"Bash(git {verb} *)" for verb in (
            "diff", "status", "show", "log", "rev-parse", "merge-base", "grep")], "Bash(rg *)"]
        # Those grants take any arguments, including the options that make a read
        # write a file (`--output`) or run a command (`git grep -O`/`--open-files-
        # in-pager`, `rg --pre`). A deny rule wins over an allow rule. Rules match
        # the command text, so a bundled short option (`git grep -nO<cmd>`) still
        # gets through: this is a permission policy, not a sandbox.
        denied = [*[f"Bash(git {verb} *--output*)" for verb in ("diff", "log", "show")],
                  "Bash(git grep -O*)", "Bash(git grep * -O*)", "Bash(git grep *--op*)",
                  "Bash(rg *--pre *)", "Bash(rg *--pre=*)"]
        if a.search and a.mode == "read-only":
            tools += ["WebSearch", "WebFetch"]
            allowed += ["WebSearch", "WebFetch"]
        if a.mode == "workspace-write":
            tools += ["Edit", "Write"]
            allowed += ["Edit", "Write"]
        if a.agent:
            tools += ["Agent"]
            allowed += ["Agent"]
        allowed += [f"Bash({pattern})" for pattern in a.allow_bash]
        mcp_config = '{"mcpServers":{}}'
        if os.name == "nt":
            # Claude accepts a file here; inline JSON is unsafe through npm .cmd shims.
            config_path = self.root / "mcp-config.json"
            config_path.write_text(mcp_config, encoding="utf-8")
            mcp_config = str(config_path)
        # The default style replaces a user-facing output style for this run only.
        style_settings = self.root / "settings.json"
        style_settings.write_text('{"outputStyle": "default"}', encoding="utf-8")
        argv = [cli, "-p", "--output-format", "json", "--no-session-persistence",
                "--max-turns", str(a.max_turns), "--permission-mode",
                "dontAsk" if a.mode == "read-only" else "acceptEdits",
                "--allowedTools", *allowed, "--disallowedTools", *denied, "--tools", ",".join(tools),
                "--disable-slash-commands", "--no-chrome", "--strict-mcp-config",
                "--mcp-config", mcp_config, "--settings", str(style_settings),
                "--append-system-prompt", AGENT_REQUEST, "--model", a.model]
        if a.effort:
            argv += ["--effort", a.effort]
        if a.agent:
            argv += ["--agent", a.agent]
        if self.schema is not None:
            argv += ["--json-schema", json.dumps(self.schema)]
        return argv, a.cd

    def claude_result(self, stdout):
        try:
            envelope = json.loads(stdout.read_text(encoding="utf-8"))
        except (ValueError, UnicodeError) as exc:
            raise RunError("Claude returned an invalid JSON envelope; inspect the run stdout", 4, "MISSING") from exc
        if not isinstance(envelope, dict):
            raise RunError("Claude envelope is not an object", 4, "MISSING")
        subtype = envelope.get("subtype")
        if envelope.get("is_error") or subtype not in (None, "success"):
            raise RunError(f"Claude envelope reports failure (subtype={subtype!r}); inspect run stdout", 1)
        if envelope.get("permission_denials"):
            raise RunError("Claude reported denied tool calls; result is incomplete (see run stdout)", 1)
        usage = envelope.get("usage") or {}
        self.save(usage={key: usage.get(key) for key in (
            "input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")})
        payload = envelope.get("structured_output") if self.args.output_schema else envelope.get("result")
        if payload is None and self.args.output_schema:
            raw = (envelope.get("result") or "").strip()
            if raw.startswith("```") and raw.endswith("```"):
                raw = "\n".join(raw.splitlines()[1:-1])
            try:
                payload = json.loads(raw)
            except ValueError as exc:
                raise RunError("Claude returned no structured result", 4, "MISSING") from exc
        if payload is None:
            raise RunError("Claude returned no result", 4, "MISSING")
        rendered = payload if isinstance(payload, str) else json.dumps(payload, indent=2, sort_keys=True)
        self.result.write_text(rendered + "\n", encoding="utf-8")

    def antigravity_prompt(self):
        text = self.prompt_text
        if text is None:
            # agy reads no prompt from stdin; an owned child copies it under the deadline.
            copy = f"import sys; sys.stdout.buffer.write(sys.stdin.buffer.read({ARGUMENT_PROMPT_BYTES + 1}))"
            out = self.root / "prompt.stdout"
            try:
                rc, _, _ = self.execute([sys.executable, "-c", copy], "prompt", stdin=sys.stdin)
                if rc:
                    raise RunError(f"Could not read the prompt from stdin (rc={rc}); nothing was run")
                text = out.read_bytes().decode("utf-8", errors="replace")
            finally:
                # The prompt is not a log: empty rather than remove, the receipt names the path.
                try:
                    out.write_bytes(b"")
                except OSError:
                    pass
        if not text.strip():
            raise RunError("Empty prompt")
        if len(text.encode("utf-8")) > ARGUMENT_PROMPT_BYTES:
            raise RunError(f"Prompt exceeds {ARGUMENT_PROMPT_BYTES} bytes: agy takes it only as an argument. "
                           "Put the material in a file inside --cd and name it in a shorter prompt.")
        # agy has no system-prompt flag, so the request for a full answer leads the prompt.
        return f"--print={AGENT_REQUEST}\n\n{text}"

    def tree_state(self, known=False):
        # Sandboxed commands may still write inside the workspace. None when --cd is no
        # git work tree at entry; a work tree that cannot be read is never a pass.
        def query(*arguments):
            remaining = self.deadline - time.monotonic()
            output = tempfile.TemporaryFile(dir=self.root)
            try:
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(arguments, 0)
                done = subprocess.run([*GIT_SNAPSHOT, *arguments], cwd=self.args.cd or None, timeout=remaining,
                                      stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL)
            except subprocess.TimeoutExpired as exc:
                output.close()
                raise RunError("The workspace check exceeded the run deadline", 124, "TIMEOUT") from exc
            except OSError:
                output.close()
                return None, None
            output.seek(0)
            return done.returncode, output

        code, output = query("rev-parse", "--is-inside-work-tree")
        inside = code == 0 and output.read(16).strip() == b"true"
        if output:
            output.close()
        if not inside and not known:
            self.data["tree_check"] = "skipped: not a git work tree"
            return None
        digest, status = hashlib.sha256(), b""
        # HEAD, the index against it, the files against the index, and every path.
        for arguments in (("rev-parse", "HEAD"), (*GIT_SNAPSHOT_DIFF, "--cached"), GIT_SNAPSHOT_DIFF,
                          ("status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none")):
            code, output = query(*arguments) if inside else (None, None)
            # An unborn HEAD fails rev-parse; every other query must succeed.
            if output is None or (code and arguments[0] != "rev-parse"):
                if output:
                    output.close()
                self.data["tree_check"] = "unverified"
                raise RunError(f"The workspace could not be verified: git {arguments[0]} failed in "
                               f"{self.args.cd or os.getcwd()}", 1)
            with output:
                digest.update(f"{arguments[0]} {code}\0".encode())
                if arguments[0] == "status":
                    status = output.read()
                    digest.update(status)
                else:
                    for block in iter(lambda: output.read(1 << 20), b""):
                        digest.update(block)
        return digest.hexdigest(), status

    def antigravity_envelope(self, stdout):
        init = {}
        try:
            with stdout.open(encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    try:
                        event = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(event, dict):
                        continue
                    if event.get("event") == "init" and isinstance(event.get("init"), dict):
                        # A result belongs to the init before it: a later attempt starts over.
                        init = dict(event["init"], conversation_id=event.get("conversation_id"))
                        self.envelope = {}
                    elif event.get("event") == "result" and isinstance(event.get("result"), dict):
                        self.envelope = event["result"]
        except OSError:
            pass
        started, finished = init.get("conversation_id"), self.envelope.get("conversation_id")
        self.conversation_mismatch = bool(started and finished and started != finished)
        # agy validates --effort and does not echo it: the value is the one requested,
        # recorded once an init event shows the selection was accepted.
        effort = init and self.args.effort
        for key, value in (("model", init.get("model")), ("reasoning_effort", effort),
                           ("reasoning_effort_source", effort and "requested"),
                           ("denied_actions", self.envelope.get("denied_actions")),
                           ("conversation_id", started or finished)):
            if value:
                self.data[key] = value
        error = self.envelope.get("error")
        return error.strip().splitlines()[0][:300] if isinstance(error, str) and error.strip() else ""

    def antigravity_result(self):
        envelope = self.envelope
        if not envelope:
            raise RunError("Antigravity returned no result event; inspect the run stdout", 4, "MISSING")
        if self.conversation_mismatch:
            raise RunError("Antigravity's result names another conversation than its init event; "
                           "inspect the run stdout", 4, "MISSING")
        if envelope.get("status") != "SUCCESS":
            error = self.data.get("provider_error")
            raise RunError(f"Antigravity reports status {envelope.get('status')!r}"
                           f"{f': {error}' if error else ''}; inspect the run stdout", 1)
        denied = envelope.get("denied_actions")
        if denied:
            # A tool call that needs a permission prompt is denied headlessly and ends the turn, with exit 0.
            names = sorted({f"{item.get('action')} ({item.get('display_name')})" for item in denied
                            if isinstance(item, dict)}) if isinstance(denied, list) else []
            raise RunError(f"Antigravity denied a tool call and ended the turn: {', '.join(names) or 'unnamed'}; "
                           "result is incomplete (see run stdout)", 1)
        usage = envelope.get("usage") if isinstance(envelope.get("usage"), dict) else {}
        self.save(usage={key: usage.get(key) for key in (
            "input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens")})
        response = envelope.get("response")
        if isinstance(response, str) and response.strip():
            self.result.write_text(response, encoding="utf-8")
        kept = f"; the complete answer is kept in {self.result}" if self.result.is_file() else ""
        if self.data.get("tree_check") == "changed":
            before, after = (set(state[1].decode("utf-8", errors="replace").split("\0")) for state in self.tree)
            paths = sorted(after - before)[:10]
            raise RunError("The read-only run modified the workspace: "
                           + ("; ".join(paths) if paths else "contents of files already changed") + kept, 1)
        if self.data.get("tree_check") == "unverified":
            raise RunError("The read-only run left a workspace that could not be verified" + kept, 1)

    def reservation_untouched(self):
        # The reservation is ours only while it is still the empty file prepare() made.
        try:
            stat = self.export.stat()
        except FileNotFoundError:
            return False
        return stat.st_ino == self.reservation and not stat.st_size

    def release_export(self):
        if self.reservation and self.export and self.reservation_untouched():
            self.export.unlink(missing_ok=True)
        self.reservation = None

    def record_settings(self):
        # codex exec prints the settings it runs with between two "--------" lines
        # at the top of stderr; a provider policy is checked against these two.
        if self.data.get("phase") != "provider":
            return
        if self.provider == "antigravity" and "conversation_id" not in self.data:
            # A run stopped by the deadline or a signal has usually printed its init event.
            # Best effort: nothing here may keep the terminal receipt from being written.
            try:
                self.antigravity_envelope(Path(self.data["stdout"]))
            except Exception:
                pass
        if self.provider != "codex":
            return
        try:
            with open(self.data["stderr"], encoding="utf-8", errors="replace") as handle:
                blocks = ("\n" + handle.read(65536)).split("\n--------\n", 2)
        except OSError:
            return
        for line in blocks[1].splitlines() if len(blocks) > 2 else ():
            key, _, value = line.partition(": ")
            if key in ("model", "reasoning effort"):
                self.data[key.replace(" ", "_")] = value.strip()

    def prepare(self):
        prompt = list(self.args.prompt)
        if prompt and prompt[0] == "--":
            prompt = prompt[1:]
        if prompt and prompt[0]:
            self.prompt_text = " ".join(prompt)
        elif sys.stdin.isatty():
            raise RunError("Provide a prompt argument after -- or pipe it on stdin")
        if self.provider == "claude" and self.args.output_schema:
            try:
                self.schema = json.loads(Path(self.args.output_schema).read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise RunError(f"--output-schema is not a readable JSON file: {self.args.output_schema}") from exc
        if self.export:
            # Reserve exclusively before launch. Never expose a previous run's file
            # under an expected new output path or overwrite an existing artifact.
            try:
                fd = os.open(self.export, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError as exc:
                raise RunError(f"--out already exists: {self.export}; choose an unused path") from exc
            with os.fdopen(fd, "wb") as handle:
                self.reservation = os.fstat(handle.fileno()).st_ino

    def open_run_dir(self):
        self.root = Path(tempfile.mkdtemp(prefix=f"{self.provider}-{self.run_id}-")).resolve()
        self.receipt = self.root / "receipt.json"
        self.result = self.root / "result.txt"
        self.data.update(result=str(self.result), receipt=str(self.receipt))
        collected = collect_finished_run_dirs(self.provider, self.root)
        if collected:
            self.data["collected_run_dirs"] = collected

    def perform(self):
        cli = self.resolve_cli()
        if self.provider == "codex" and not self.args.browser_mcp:
            self.lookup_mcp(cli)
        if self.provider == "claude" and self.args.auth == "subscription":
            # Compatibility spelling: loggedIn is not a billing/provider attestation.
            status = json.loads(self.probe(cli, ["auth", "status", "--json"], "auth"))
            if status.get("loggedIn") is not True:
                raise RunError("Claude reports no login; use its supported login flow", 3)
        argv, cwd = self.command(cli)
        stdin = None
        prompt_file = None
        if self.provider == "antigravity":
            argv.append(self.antigravity_prompt())
            if self.args.sandbox == "read-only":
                self.tree = [self.tree_state()]
                self.save()
        elif self.prompt_text is not None:
            if os.name == "nt":
                # Both CLIs accept stdin prompts. A file avoids blocking on a full pipe
                # before execute() can enforce the deadline, even for a huge prompt.
                prompt_file = self.root / "prompt.txt"
                prompt_file.write_bytes(self.prompt_text.encode("utf-8"))
                if self.provider == "codex":
                    argv.append("-")
            else:
                argv.append(self.prompt_text)
        else:
            stdin = sys.stdin
            if self.provider == "codex":
                argv.append("-")
        self.save(status="RUNNING")
        if prompt_file:
            with prompt_file.open("rb") as source:
                rc, stdout, stderr = self.execute(argv, "provider", stdin=source, cwd=cwd)
        else:
            rc, stdout, stderr = self.execute(argv, "provider", stdin=stdin, cwd=cwd)
        self.save(child_exit_code=rc)
        if self.tree and self.tree[0]:
            try:
                self.tree.append(self.tree_state(known=True))
            except RunError as exc:
                if exc.status == "TIMEOUT":
                    raise
            else:
                self.data["tree_check"] = "unchanged" if self.tree[0][0] == self.tree[1][0] else "changed"
        if rc or self.provider == "antigravity":
            if self.provider == "antigravity":
                # Without a result event agy still says why on stderr, in lower case.
                error = self.antigravity_envelope(stdout) or (rc and read_provider_error(stderr, "error:")) or ""
                if error:
                    self.data["provider_error"] = error
            else:
                error = read_provider_error(stderr)
        if rc:
            if error:
                self.data["provider_error"] = error
            detail = f": {error}" if error else ""
            raise RunError(f"Selected {self.provider} failed (rc={rc}){detail}; inspect {stderr} and {stdout}. "
                           "Model/effort and executable were not substituted; check selected CLI capabilities, "
                           "authentication and matching companion resources if required.", rc if rc > 0 else 128 - rc)
        if self.provider == "claude":
            self.claude_result(stdout)
        if self.provider == "antigravity":
            self.antigravity_result()
        if not self.result.is_file() or not self.result.read_bytes().strip():
            raise RunError("Provider exited successfully without a nonempty final result", 4, "MISSING")
        digest = hashlib.sha256(self.result.read_bytes()).hexdigest()
        if self.export and not self.reservation_untouched():
            # The run wrote or replaced --out itself (a brief naming it as its report
            # path). That file stays as the run left it; the final message stays here.
            self.export = self.reservation = None
        if self.export:
            # Atomic publication on the destination filesystem, including cross-volume --out.
            fd, temp = tempfile.mkstemp(prefix=f".{self.export.name}-{self.run_id}-", dir=self.export.parent)
            try:
                with os.fdopen(fd, "wb") as target:
                    target.write(self.result.read_bytes())
                os.replace(temp, self.export)
            finally:
                Path(temp).unlink(missing_ok=True)
            self.reservation = None
        self.save(result_sha256=digest, output=str(self.export or self.result))

    def run(self):
        try:
            self.prepare()
            self.open_run_dir()
            self.save()
        except (RunError, OSError) as exc:
            self.release_export()
            print(exc, file=sys.stderr)
            return exc.code if isinstance(exc, RunError) else 2
        self.marker("START", pid=os.getpid(), receipt=str(self.receipt))
        old_handlers = {sig: signal.getsignal(sig) for sig in SUPERVISOR_SIGNALS}
        for sig in old_handlers:
            signal.signal(sig, self.on_signal)
        rc, status = 0, "DONE"
        try:
            self.perform()
        except Cancelled as exc:
            rc, status = 128 + exc.signum, "CANCELLED"
            self.data["diagnostic"] = f"Received signal {exc.signum}"
        except RunError as exc:
            rc, status = exc.code, exc.status
            self.data["diagnostic"] = str(exc)
        except (OSError, ValueError) as exc:
            rc, status = 2, "FAILED"
            self.data["diagnostic"] = f"{type(exc).__name__}: {exc}"
        except Exception as exc:
            rc, status = 2, "FAILED"
            self.data["diagnostic"] = f"Unexpected {type(exc).__name__}; inspect the run files"
        finally:
            # Repeated TERM/INT must not interrupt descendant cleanup.
            for sig in old_handlers:
                signal.signal(sig, signal.SIG_IGN)
            try:
                self.cleanup()
            except RunError as exc:
                rc, status = exc.code, exc.status
                self.data["diagnostic"] = str(exc)
            except OSError as exc:
                rc, status = 125, "CLEANUP_FAILED"
                self.data["diagnostic"] = f"Could not complete process cleanup: {type(exc).__name__}"
            self.release_export()
            self.record_settings()
            exit_fields = dict(rc=rc, status=status, receipt=str(self.receipt), output=self.data.get("output"))
            try:
                self.save(status=status, exit_code=rc, finished_at=time.time())
            except OSError as exc:
                if not rc:
                    rc, status = 2, "FAILED"
                self.data["diagnostic"] = f"Could not write the receipt: {type(exc).__name__}: {exc}"
                exit_fields.update(rc=rc, status=status, receipt_error=type(exc).__name__)
            self.marker("EXIT", **exit_fields)
            for sig, old in old_handlers.items():
                signal.signal(sig, old)
        if rc:
            print(self.data.get("diagnostic", status), file=sys.stderr)
        return rc


def watch(provider, argv):
    p = argparse.ArgumentParser(prog=f"{provider}-watch.sh")
    p.add_argument("path", help="receipt.json or captured lifecycle log")
    p.add_argument("stall_minutes", nargs="?", type=positive, default=10)
    p.add_argument("--run-id", help="require a specific run; use when following an appended log")
    args = p.parse_args(argv)
    try:
        path = Path(args.path)
        expected = args.run_id
        if path.name != "receipt.json":
            starts = []
            for line in path.read_text(encoding="utf-8").splitlines():
                prefix = f"{provider.upper()}_RUN_START "
                if line.startswith(prefix):
                    try:
                        item = json.loads(line[len(prefix):])
                        if not expected or item.get("run_id") == expected:
                            starts.append(item)
                    except ValueError:
                        pass
            if not starts:
                raise ValueError("no run-specific START receipt; legacy markers are not accepted")
            start = starts[-1]
            expected = start["run_id"]
            path = Path(start["receipt"])
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("schema") != 1 or data.get("provider") != provider or (expected and data.get("run_id") != expected):
            raise ValueError("receipt identity mismatch")
        status = data["status"]
        if status == "DONE":
            result = Path(data["output"])
            if data.get("exit_code") != 0 or not result.is_file() or not result.read_bytes().strip():
                status = "MISSING"
            elif hashlib.sha256(result.read_bytes()).hexdigest() != data.get("result_sha256"):
                status = "MISSING"
        elif status in ("RUNNING", "STARTING"):
            # The supervisor alone decides TIMEOUT, on its monotonic clock. A live
            # supervisor past deadline_at is still running its cleanup.
            if not alive(data["pid"]):
                status = "DIED"
            else:
                # Supervisor status changes and heartbeat messages are not workload
                # progress. Silence may be healthy; QUIET is never proof of a stall.
                stamps = [Path(data[key]).stat().st_mtime for key in ("stdout", "stderr")
                          if key in data and Path(data[key]).exists()]
                latest = max(stamps, default=data["started_at"])
                status = "QUIET" if time.time() - latest >= args.stall_minutes * 60 else "RUNNING"
        print(f"{status} run_id={data['run_id']} rc={data.get('exit_code', 'pending')} receipt={path}")
        return 0 if status == "DONE" else 10 if status in ("RUNNING", "QUIET") else 1
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"UNKNOWN {exc}")
        return 1


def main():
    provider, operation, *argv = sys.argv[1:]
    if operation == "watch":
        return watch(provider, argv)
    p = parser(provider)
    args = p.parse_args(argv)
    if os.name not in ("posix", "nt"):
        p.error("requires POSIX process groups or Windows job objects")
    if not args.model.strip():
        p.error("--model must not be empty")
    if provider == "codex" and args.fast and args.no_fast:
        p.error("--fast and --no-fast/--nofast are mutually exclusive")
    if provider == "claude" and args.max_turns is not None and args.max_turns < 1:
        p.error("--max-turns must be positive")
    if provider == "antigravity" and os.name == "nt":
        p.error("antigravity runs on macOS, Linux and WSL only: agy takes its prompt as an argument, "
                "which a native Windows shim or command line cannot carry")
    if provider == "antigravity" and args.network and args.sandbox != "danger-full-access":
        p.error("--network is not supported: the agy sandbox has no network; fetch dependencies before the run")
    return Run(provider, args).run()


if __name__ == "__main__":
    raise SystemExit(main())
