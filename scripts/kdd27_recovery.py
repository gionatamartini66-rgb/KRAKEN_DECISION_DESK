"""KDD-27 Android recovery. No enrollment or network acquisition at import.
The Android job and Boot invoke the same bounded reconciler; runit remains
responsible for individual services. A separate KDD-only service directory
avoids restarting the global Termux service-daemon or other applications.
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import shlex
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request

ROLES = ("monitor", "web")
UTC = dt.timezone.utc


def instant(value):
    v = dt.datetime.fromisoformat(value)
    if v.tzinfo is None:
        raise ValueError("UTC timestamp with offset required")
    return v.astimezone(UTC)


def now():
    return dt.datetime.now(UTC)


def atomic(path, value):
    tmp = path.with_name(path.name + ".tmp." + str(os.getpid()))
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(value, out, sort_keys=True)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        tmp.unlink(missing_ok=True)


@contextlib.contextmanager
def lock(path, *, blocking=False):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield None
        else:
            yield fd
    finally:
        os.close(fd)


def held(path):
    with lock(path) as fd:
        return fd is None


def read_json(path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text())


def clocks():
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        boot = None
    clock = getattr(time, "CLOCK_BOOTTIME", None)
    return dict(utc=now().isoformat(), monotonic=time.monotonic(),
                boottime=time.clock_gettime(clock) if clock is not None else None,
                boot_id=boot)


def journal(state, event, **data):
    record = dict(clocks(), event=event, **data)
    with lock(state / "journal.lock", blocking=True):
        fd = os.open(state / "events.jsonl", os.O_WRONLY | os.O_APPEND |
                     os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as out:
            out.write(json.dumps(record, sort_keys=True) + "\n")
            out.flush()
            os.fsync(out.fileno())
    return record


def proc(pid):
    """Only same-UID process identity; no command lines persisted."""
    p = Path("/proc") / str(pid)
    if p.stat().st_uid != os.getuid():
        return None
    raw = (p / "stat").read_text()
    fields = raw[raw.rfind(")") + 2:].split()
    if fields[0] == "Z":
        return None
    args = (p / "cmdline").read_bytes().split(b"\0")
    args = [os.fsdecode(x) for x in args if x]
    if not args:
        return None
    return dict(pid=int(pid), start=int(fields[19]), ppid=int(fields[1]),
                status=fields[0], args=args, cwd=os.readlink(p / "cwd"),
                exe=os.path.realpath(os.readlink(p / "exe")))


def identity(p):
    return {k: p[k] for k in ("pid", "start", "status")} if p else None


def processes():
    """Fail closed on loss of visibility of a process previously recorded."""
    result = []
    for p in Path("/proc").iterdir():
        if not p.name.isdecimal():
            continue
        try:
            item = proc(int(p.name))
            if item:
                result.append(item)
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
    return result


def leaders(c, ps):
    return [p for p in ps if p["exe"] == c["runsvdir"] and
            len(p["args"]) >= 2 and p["args"][1] == str(services(c))]


def services(c):
    return Path(c["state"]) / "services"


def role_dir(c, role):
    return services(c) / ("kdd-" + role)


def supervisors(c, ps, role):
    return [p for p in ps if p["exe"] == c["runsv"] and
            os.path.realpath(p["cwd"]) == str(role_dir(c, role))]


def config(state):
    c = read_json(state / "config.json")
    if not isinstance(c, dict) or c.get("state") != str(state) or c.get("schema") != 1:
        raise ValueError("Invalid recovery configuration")
    return c


def permitted(c, role, clock=None):
    clock = clock or now()
    if not (Path(c["state"]) / "armed").is_file() or clock < instant(c["not_before"]):
        return False
    if role == "web":
        return c["web"] is True
    if role != "monitor" or not c["monitor_until"]:
        return False
    until = instant(c["monitor_until"])
    if clock >= until:
        return False
    db = Path(c["root"]) / ".kdd27_private" / "monitor.sqlite3"
    if not db.is_file() or db.is_symlink():
        return False
    try:
        with contextlib.closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
            row = conn.execute("SELECT starts,expires FROM trial_policy WHERE id=1").fetchone()
        return bool(row and instant(row[0]) <= clock < instant(row[1]) and instant(row[1]) == until)
    except (sqlite3.Error, ValueError, TypeError):
        return False


def legacy_conflicts(c, ps=None):
    """Existing shared runit units must be down before migration.
    Also detect unmanaged copies of the old runtime. No signals are sent.
    """
    conflicts = []
    prefix = Path(c["runsvdir"]).parent.parent
    for role in ROLES:
        old = prefix / "var/service" / ("kdd-" + role)
        if old.is_dir() and not (old / "down").is_file():
            conflicts.append("OLD_UNIT_ENABLED_" + role.upper())
    owned = {x["pid"] for x in (role_identity(c, r) for r in ("monitor", "web", "server")) if x}
    root = Path(c["root"])
    for p in (processes() if ps is None else ps):
        if p["pid"] in owned or os.path.realpath(p["cwd"]) != str(root):
            continue
        args = p["args"]
        if ("scripts.kdd27_service" in args and any(x in args for x in ("run", "watch-web"))) or (
                len(args) >= 2 and args[1] in (str(root / "serve.py"), "serve.py")):
            conflicts.append("UNMANAGED_KDD_PROCESS_" + str(p["pid"]))
    return conflicts


def environment(c):
    env = os.environ.copy()
    env["PATH"] = str(Path(c["runsv"]).parent) + os.pathsep + str(Path(c["sv"]).parent) + os.pathsep + env.get("PATH", "")
    env["SVDIR"] = str(services(c))
    env["PYTHONPATH"] = os.pathsep.join((c["root"], str(Path(c["root"]) / "scripts")))
    return env


def invoke(c, action, role, seconds=8):
    try:
        p = subprocess.run([c["sv"], "-w", str(seconds), action, str(role_dir(c, role))],
                           env=environment(c), stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=seconds + 3)
        return p.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def preflight(c):
    # Verify both self and an independent same-UID child before relying on /proc.
    if not proc(os.getpid()):
        raise RuntimeError("PROC_SELF_UNAVAILABLE")
    child = subprocess.Popen([c["python"], "-c", "import time; time.sleep(20)"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        if not proc(child.pid) or not any(p["pid"] == child.pid for p in processes()):
            raise RuntimeError("PROC_CHILD_UNAVAILABLE")
    finally:
        child.terminate()
        child.wait(timeout=5)
    for k in ("python", "bash", "runsv", "runsvdir", "sv"):
        if not os.access(c[k], os.X_OK):
            raise RuntimeError("MISSING_" + k.upper())
    return True


def classify(before, after):
    if not before:
        return ["FIRST_CHECK"]
    old, new = before["clock"], after["clock"]
    if (old["boot_id"] and new["boot_id"] and old["boot_id"] != new["boot_id"]) or (
            old["boottime"] is not None and new["boottime"] is not None and new["boottime"] < old["boottime"]):
        return ["DEVICE_REBOOT"]
    events = []
    a, b = old["boottime"], new["boottime"]
    if a is not None and b is not None:
        slept = (b - a) - (new["monotonic"] - old["monotonic"])
        if slept > 5:
            events.append("DEVICE_SUSPEND_INTERVAL")
    for role in ("leader", "monitor_supervisor", "web_supervisor", "monitor", "web", "server"):
        previous, current = before.get(role), after.get(role)
        def key(x):
            return (x["pid"], x["start"]) if x else None
        if key(previous) != key(current):
            events.append(role.upper() + "_INSTANCE_CHANGED")
    return events or ["UNCHANGED_OR_CAUSE_UNKNOWN"]


def role_identity(c, name):
    state = Path(c["state"])
    if not held(state / (name + ".lock")):
        return None
    saved = read_json(state / (name + ".json"))
    if not saved:
        return None
    try:
        p = proc(saved["pid"])
    except (OSError, ValueError):
        return None
    return identity(p) if p and p["start"] == saved["start"] else None


def heartbeat(c):
    db = Path(c["root"]) / ".kdd27_private" / "monitor.sqlite3"
    if not db.is_file() or db.is_symlink():
        return None
    try:
        with contextlib.closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
            row = conn.execute("SELECT value FROM service_state WHERE key='heartbeat'").fetchone()
        value = json.loads(row[0]) if row else None
        return instant(value).isoformat() if isinstance(value, str) else None
    except (sqlite3.Error, ValueError, TypeError):
        return None


def open_pidfd(pid):
    native = getattr(os, "pidfd_open", None)
    if callable(native):
        return native(pid, 0)
    # Termux Python 3.14 on SM-A546B lacks the Python wrapper, but Bionic
    # exports both APIs. Use the supported libc symbols, never raw syscall IDs.
    libc = ctypes.CDLL(None, use_errno=True)
    fn = libc.pidfd_open
    fn.argtypes = (ctypes.c_int, ctypes.c_uint)
    fn.restype = ctypes.c_int
    fd = fn(pid, 0)
    if fd < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return fd


def send_pidfd(fd, sig):
    native = getattr(signal, "pidfd_send_signal", None)
    if callable(native):
        return native(fd, sig)
    libc = ctypes.CDLL(None, use_errno=True)
    fn = libc.pidfd_send_signal
    fn.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint)
    fn.restype = ctypes.c_int
    result = fn(fd, sig, None, 0)
    if result < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return result


def signal_owned(c, role):
    """Gracefully signal a verified, guarded orphan without a PID reuse race.
    No fallback to a global kill or a stale numeric PID.
    """
    owner = role_identity(c, role)
    if not owner:
        return False
    try:
        fd = open_pidfd(owner["pid"])
        try:
            current = proc(owner["pid"])
            check = role_identity(c, role)
            if not current or not check or current["start"] != owner["start"] or (
                    check["pid"], check["start"]) != (owner["pid"], owner["start"]):
                return False
            args = current["args"]
            if os.path.realpath(current["cwd"]) != c["root"] or current["exe"] != c["python"]:
                return False
            expected = (role == "server" and len(args) >= 2 and
                        args[1] == str(Path(c["root"]) / "serve.py")) or (
                        role == "monitor" and args[1:] == ["-m", "scripts.kdd27_service", "run"]) or (
                        args[1:] == ["-m", "scripts.kdd27_recovery", "--state", c["state"], "role", role])
            if not expected:
                return False
            send_pidfd(fd, signal.SIGTERM)
            return True
        finally:
            os.close(fd)
    except (AttributeError, OSError):
        return False


def snapshot(c, ps=None):
    ps = processes() if ps is None else ps
    lead = leaders(c, ps)
    sups = {r: supervisors(c, ps, r) for r in ROLES}
    return dict(clock=clocks(), leader=identity(lead[0]) if len(lead) == 1 else None,
                monitor_supervisor=identity(sups["monitor"][0]) if len(sups["monitor"]) == 1 else None,
                web_supervisor=identity(sups["web"][0]) if len(sups["web"]) == 1 else None,
                monitor=role_identity(c, "monitor"), web=role_identity(c, "web"),
                server=role_identity(c, "server"), heartbeat=heartbeat(c))


def reconcile(c, source):
    state = Path(c["state"])
    with lock(state / "reconcile.lock") as fd:
        if fd is None:
            return "BUSY"
        if not (state / "armed").is_file():
            return "DISARMED"
        allowed = [r for r in ROLES if permitted(c, r)]
        before = read_json(state / "last-check.json")
        entry = snapshot(c)
        journal(state, "CHECK", source=source, allowed=allowed, snapshot=entry,
                classification=classify(before, entry))
        if not allowed:
            atomic(state / "last-check.json", entry)
            return "NO_AUTHORIZED_SERVICE"
        ps = processes()
        conflicts = legacy_conflicts(c, ps)
        if conflicts:
            journal(state, "STOP_LEGACY_RUNTIME", conflicts=conflicts)
            return "STOP_LEGACY_RUNTIME"
        lead = leaders(c, ps)
        if len(lead) > 1:
            journal(state, "STOP_DUPLICATE_SUPERVISOR")
            return "STOP_DUPLICATE"
        # A recorded leader that remains but cannot be identified must not be
        # replaced. A vanished PID or an observed reused PID is safe.
        prior = read_json(state / "leader.json")
        if not lead and prior:
            try:
                p = proc(prior["pid"])
            except (FileNotFoundError, ProcessLookupError):
                p = None
            except (PermissionError, OSError):
                journal(state, "STOP_LEADER_VISIBILITY")
                return "STOP_VISIBILITY"
            if p and p["start"] == prior["start"]:
                journal(state, "STOP_LEADER_IDENTITY")
                return "STOP_IDENTITY"
        if not lead:
            preflight(c)
            # runsv cannot be reparented to a new runsvdir. Stop only orphaned
            # supervisors of this private tree, gracefully, without global kill.
            for role in ROLES:
                if supervisors(c, ps, role) and not invoke(c, "exit", role):
                    journal(state, "ORPHAN_SUPERVISOR_BUSY", role=role)
                    return "DEFER_ORPHAN"
            ps = processes()
            if any(supervisors(c, ps, role) for role in ROLES):
                journal(state, "ORPHAN_SUPERVISOR_PRESENT")
                return "DEFER_ORPHAN"
            p = subprocess.Popen([c["runsvdir"], str(services(c))],
                                 cwd=c["root"], env=environment(c), start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
            # Popen returns after exec, but runsvdir may not have registered yet.
            for _ in range(30):
                lead = leaders(c, processes())
                if lead or p.poll() is not None:
                    break
                time.sleep(.1)
            if len(lead) != 1:
                journal(state, "SUPERVISOR_START_UNVERIFIED")
                return "START_UNVERIFIED"
            atomic(state / "leader.json", identity(lead[0]))
            journal(state, "SUPERVISOR_STARTED", identity=identity(lead[0]))
        if c["wake_lock"]:
            try:
                result = subprocess.run([c["wake_lock"]], timeout=5,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                journal(state, "WAKE_LOCK_REQUEST", rc=result.returncode)
            except (OSError, subprocess.TimeoutExpired):
                journal(state, "WAKE_LOCK_REQUEST_FAILED")
        results = {}
        for role in allowed:
            # Recheck at point of action, not merely at entry.
            if not permitted(c, role):
                continue
            for _ in range(3):
                if invoke(c, "up", role):
                    results[role] = True
                    break
                time.sleep(.5)
            else:
                results[role] = False
        # Commands accepted by runit are not evidence of a restored service.
        # Wait briefly for owned process identities and the local web endpoint.
        ready = {}
        for attempt in range(10):
            end = snapshot(c)
            ready = {r: bool(end[r] and end[r + "_supervisor"] and
                             (r != "web" or (end["server"] and health(c))))
                     for r in results}
            if ready and all(ready.values()):
                break
            if attempt < 9:
                time.sleep(1)
        atomic(state / "last-check.json", end)
        journal(state, "CHECK_RESULT", source=source, requested=results, ready=ready, snapshot=end)
        return "INFRASTRUCTURE_READY" if ready and all(ready.values()) and all(results.values()) else "DEFER_SERVICE"


def save_role(c, role):
    state = Path(c["state"])
    p = proc(os.getpid())
    if not p:
        raise RuntimeError("ROLE_IDENTITY_UNAVAILABLE")
    atomic(state / (role + ".json"), identity(p))
    journal(state, "ROLE_START", role=role, identity=identity(p))


def health(c):
    # No market acquisition: /stato is the existing local health endpoint.
    try:
        with urllib.request.urlopen("http://127.0.0.1:" + str(c["port"]) + "/stato", timeout=3) as res:
            return res.status == 200
    except (OSError, ValueError):
        return False


def port_free(c):
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", c["port"]))
            return True
        except OSError:
            return False


def web(c):
    state = Path(c["state"])
    stop = False
    def stopping(*_):
        nonlocal stop
        stop = True
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stopping)
    child = None
    failures = 0
    orphan_reported = False
    orphan_failures = 0
    orphan_signal_sent = False
    try:
        while not stop and permitted(c, "web"):
            if child is not None and child.poll() is not None:
                journal(state, "SERVER_EXIT", rc=child.returncode)
                child = None
                failures = 0
            if child is None:
                if held(state / "server.lock") or not port_free(c):
                    # An orphan owned server may still be healthy. Never start a
                    # second listener or kill an unidentified process.
                    owner = role_identity(c, "server")
                    healthy = health(c)
                    if not orphan_reported:
                        journal(state, "EXISTING_LISTENER", owned=bool(owner), healthy=healthy)
                        orphan_reported = True
                    orphan_failures = orphan_failures + 1 if owner and not healthy else 0
                    if orphan_failures >= 3 and not orphan_signal_sent:
                        result = signal_owned(c, "server")
                        journal(state, "ORPHAN_SERVER_RECOVERY", signalled=result)
                        orphan_signal_sent = result
                        orphan_failures = 0
                else:
                    child = subprocess.Popen([c["python"], "-m", "scripts.kdd27_recovery",
                                               "--state", c["state"], "role", "server"],
                                              cwd=c["root"], env=environment(c))
                    failures = 0
                    orphan_reported = False
                    orphan_failures = 0
                    orphan_signal_sent = False
            else:
                failures = 0 if health(c) else failures + 1
                if failures >= 3:
                    journal(state, "OWNED_SERVER_UNHEALTHY")
                    child.terminate()
                    try:
                        child.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
                    child = None
                    failures = 0
            for _ in range(20):
                if stop:
                    break
                time.sleep(.5)
    finally:
        if child is not None and child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def run_role(c, role):
    state = Path(c["state"])
    grant = "web" if role == "server" else role
    while permitted(c, grant):
        with lock(state / (role + ".lock")) as fd:
            if fd is not None and permitted(c, grant):
                if role == "monitor" and legacy_conflicts(c):
                    journal(state, "ROLE_LEGACY_CONFLICT", role=role)
                    time.sleep(5)
                    continue
                save_role(c, role)
                os.chdir(c["root"])
                if role == "web":
                    return web(c)
                # Retain this guard across exec. A surviving orphan therefore
                # prevents a new worker or listener, even if runsv was killed.
                os.set_inheritable(fd, True)
                argv = ([c["python"], "-m", "scripts.kdd27_service", "run"]
                        if role == "monitor" else [c["python"], str(Path(c["root"]) / "serve.py")])
                os.execve(c["python"], argv, environment(c))
        if role == "server":
            return
        time.sleep(5)
    journal(state, "ROLE_NOT_AUTHORIZED", role=role)
    # A runit restart after expiration must not spin or launch the producer.
    if role != "server":
        while not permitted(c, grant):
            time.sleep(10)


def prepare(state, root, *, python, bash, runsvdir, runsv, sv, not_before,
            web_allowed=False, monitor_until=None, wake_lock=None, port=8765):
    state, root = state.resolve(), root.resolve()
    if state.exists() or state.is_relative_to(root) or not root.is_dir():
        raise ValueError("A new private state directory OUTSIDE runtime is required")
    if not (root / "scripts/kdd27_service.py").is_file() or not (root / "serve.py").is_file():
        raise ValueError("Invalid installed runtime")
    if monitor_until and instant(monitor_until) <= instant(not_before):
        raise ValueError("Expired or empty monitor grant")
    instant(not_before)
    c = dict(schema=1, state=str(state), root=str(root), python=str(Path(python).resolve()),
             bash=str(Path(bash).resolve()), runsvdir=str(Path(runsvdir).resolve()),
             runsv=str(Path(runsv).resolve()), sv=str(Path(sv).resolve()),
             not_before=not_before, web=bool(web_allowed), monitor_until=monitor_until,
             wake_lock=str(Path(wake_lock).resolve()) if wake_lock else None, port=port)
    preflight(c)
    state.mkdir(mode=0o700)
    atomic(state / "config.json", c)
    command = " ".join(shlex.quote(x) for x in (c["python"], "-m", "scripts.kdd27_recovery", "--state", str(state)))
    head = "#!" + c["bash"] + "\ncd " + shlex.quote(str(root)) + " || exit 1\nexport PYTHONPATH=" + shlex.quote(c["root"] + ":" + str(root / "scripts")) + "\n"
    def script(path, line):
        path.write_text(head + "exec " + command + " " + line + "\n")
        path.chmod(0o700)
    services(c).mkdir(mode=0o700)
    for role in ROLES:
        d = role_dir(c, role)
        d.mkdir(mode=0o700)
        (d / "down").touch()
        script(d / "run", "role " + role)
        script(d / "finish", 'finish ' + role + ' "$1" "$2"')
    for trigger in ("job", "boot"):
        script(state / (trigger + ".sh"), "recover --source " + trigger)
    return c


def disarm(c):
    state = Path(c["state"])
    with lock(state / "reconcile.lock", blocking=True):
        (state / "armed").unlink(missing_ok=True)
        # A dormant dedicated runsvdir with both down markers is harmless.
        # Prefer pidfd (no PID reuse race); never signal a global supervisor.
        for p in leaders(c, processes()):
            try:
                fd = open_pidfd(p["pid"])
                try:
                    current = proc(p["pid"])
                    if current and current["start"] == p["start"]:
                        send_pidfd(fd, signal.SIGTERM)
                finally:
                    os.close(fd)
            except (AttributeError, OSError):
                journal(state, "DORMANT_LEADER_REQUIRES_MANUAL_STOP", identity=identity(p))
        for role in ROLES:
            if supervisors(c, processes(), role):
                invoke(c, "exit", role)
        # A SIGKILL of the old watchdog can leave its guarded server alive.
        # After disarm, ask only proven residual roles to exit gracefully.
        for r in ("monitor", "web", "server"):
            if held(state / (r + ".lock")):
                journal(state, "ROLLBACK_RESIDUAL_ROLE", role=r, signalled=signal_owned(c, r))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and any(held(state / (r + ".lock")) for r in ("monitor", "web", "server")):
            time.sleep(.2)
        result = {r: held(state / (r + ".lock")) for r in ("monitor", "web", "server")}
        journal(state, "DISARMED", residual_roles=result)
        return result


def receipt_plan(root):
    db = root / ".kdd27_private" / "monitor.sqlite3"
    if not db.is_file() or db.is_symlink():
        raise ValueError("Existing archive required")
    with contextlib.closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        return [dict(observation_id=r[0], filename=r[1], sha256=r[2]) for r in conn.execute(
            "SELECT e.observation_id,e.filename,e.sha256 FROM monitor_exports e "
            "LEFT JOIN drive_receipts r ON r.observation_id=e.observation_id "
            "WHERE r.observation_id IS NULL ORDER BY e.filename")]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    sub = parser.add_subparsers(dest="action", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--root", type=Path, required=True)
    for name in ("python", "bash", "runsvdir", "runsv", "sv", "not-before"):
        p.add_argument("--" + name, required=True)
    p.add_argument("--web", action="store_true")
    p.add_argument("--monitor-until")
    p.add_argument("--wake-lock")
    p = sub.add_parser("recover")
    p.add_argument("--source", choices=("job", "boot", "manual"), required=True)
    p = sub.add_parser("role")
    p.add_argument("role", choices=("monitor", "web", "server"))
    p = sub.add_parser("finish")
    p.add_argument("role", choices=ROLES)
    p.add_argument("rc", type=int)
    p.add_argument("sig", type=int)
    sub.add_parser("preflight")
    p = sub.add_parser("arm")
    p.add_argument("--confirm", action="store_true", required=True)
    sub.add_parser("disarm")
    sub.add_parser("receipt-plan")
    a = parser.parse_args()
    state = a.state.resolve()
    if a.action == "prepare":
        prepare(state, a.root, python=a.python, bash=a.bash, runsvdir=a.runsvdir,
                runsv=a.runsv, sv=a.sv, not_before=a.not_before,
                web_allowed=a.web, monitor_until=a.monitor_until, wake_lock=a.wake_lock)
        return
    c = config(state)
    if a.action == "preflight":
        print(preflight(c))
    elif a.action == "arm":
        if now() < instant(c["not_before"]):
            raise SystemExit("NOT BEFORE authorization")
        with lock(state / "reconcile.lock", blocking=True):
            if (state / "armed").exists():
                raise SystemExit("Already armed")
            preflight(c)
            if legacy_conflicts(c) or (c["web"] and not port_free(c)):
                raise SystemExit("STOP: legacy services or listener still present")
            atomic(state / "armed", {"armed": now().isoformat()})
    elif a.action == "disarm":
        print(json.dumps(disarm(c)))
    elif a.action == "recover":
        print(reconcile(c, a.source))
    elif a.action == "role":
        run_role(c, a.role)
    elif a.action == "finish":
        journal(state, "ROLE_EXIT", role=a.role, rc=a.rc, signal=a.sig)
    elif a.action == "receipt-plan":
        print(json.dumps(receipt_plan(Path(c["root"])), indent=2))


if __name__ == "__main__":
    main()
