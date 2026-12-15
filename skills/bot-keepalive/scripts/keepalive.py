#!/usr/bin/env python3
"""Linux cloud computer supervisor and foreground watcher wait."""
import argparse
from collections import namedtuple
from datetime import datetime, timedelta, timezone
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

BOOT = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
LOG_LIMIT = 64 * 1024
TUNNEL_DEFAULTS = dict(min_age=90, grace=90, vm_pause_threshold=5, vm_resume_grace=120,
                       failures=4, retrans=6, retrans_samples=3, sample_interval=10,
                       term_timeout=2, restart_grace=12)
Process = namedtuple("Process", "pid parent start argv")
DETACHED = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True, close_fds=True)

def atomic(path, data):
    tmp = tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False)
    try:
        with tmp:
            json.dump(data, tmp, allow_nan=False)
        os.replace(tmp.name, path)
    except BaseException:
        Path(tmp.name).unlink(missing_ok=True)
        raise

def read(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None

def audit(root, action, *, limit=None, **details):
    """Writers serialize on heal.lock. Never include argv or log text."""
    try:
        if type(limit) is not int or limit < 1:
            limit = LOG_LIMIT
        guard = read(root / "guard.json")
        record = dict(time=datetime.now().astimezone().isoformat(timespec="milliseconds"),
                      guard_pid=guard.get("pid") if isinstance(guard, dict) else None,
                      writer_pid=os.getpid(), action=action, **details)
        line = (json.dumps(record, allow_nan=False, separators=(",", ":")) + "\n").encode()
        if len(line) > limit:
            return
        path = root / "audit.log"
        try:
            info = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if (info.st_mode != stat.S_IFREG | 0o600 or info.st_uid != os.getuid()
                    or info.st_nlink != 1):
                return
            if info.st_size + len(line) > limit:
                path.replace(root / "audit.log.1")
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "ab") as f:
            f.write(line)
    except (OSError, ValueError):
        pass  # Logging must not prevent a heartbeat or recovery.

def process(pid):
    try:
        root = Path("/proc") / str(int(pid))
        fields = (root / "stat").read_text().rsplit(")", 1)[1].split()
        argv = (root / "cmdline").read_bytes()[:-1]
        if argv and fields[0] != "Z" and root.stat().st_uid == os.getuid():
            return Process(int(pid), int(fields[1]), int(fields[19]), os.fsdecode(argv).split("\0"))
    except (OSError, ValueError, IndexError):
        return None

def leaf(wrapper, argv):
    matches = [p for d in Path("/proc").glob("[0-9]*")
               if (p := process(d.name)) and p.argv == argv]
    if len(matches) > 1:
        raise LookupError("ambiguous process")
    if matches:
        child = matches[0]
        parent = process(child.parent)
        while parent and parent.start >= wrapper.start:
            if parent == wrapper:
                return child
            parent = process(parent.parent)

def terminate(p, verify, group=False, *, term_timeout=.5, on_signal=None):
    """Recheck identity and ancestry before each signal, pin the leaf where supported."""
    if p.pid in (1, os.getpid()):
        return False
    fd = os.pidfd_open(p.pid) if hasattr(os, "pidfd_open") else None
    try:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if verify() != p or process(p.pid) != p:
                return False
            if group and os.getpgid(p.pid) == p.pid:
                os.killpg(p.pid, sig)
            elif fd is not None:
                signal.pidfd_send_signal(fd, sig)
            else:
                os.kill(p.pid, sig)
            if on_signal:
                on_signal(sig)
            for _ in range(round(term_timeout * 20) if sig == signal.SIGTERM else 10):
                time.sleep(.05)
                if process(p.pid) != p:
                    return True
        return False
    finally:
        if fd is not None:
            os.close(fd)

def socket_samples(pid, port):
    ss = subprocess.run(["ss", "-Hntpo"], timeout=2, capture_output=True, text=True)
    if ss.returncode or ss.stderr:
        raise OSError("ss unavailable")
    for row in ss.stdout.splitlines():
        fields = row.split()
        if (len(fields) >= 5 and fields[0] == "ESTAB" and f"pid={pid}," in row
                and fields[4].endswith(f":{port}")):
            timer = re.search(r"timer:\(on,[^,]+,(\d+)\)", row)
            yield fields[3], fields[4], int(timer[1]) if timer and int(fields[2]) else 0

def connections(pid, port):
    return (n for _, _, n in socket_samples(pid, port))

def wait_owner(path):
    """Observe the waiter's flock without competing with its nonblocking acquisition."""
    info = path.stat()
    key = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
    with open("/proc/locks") as locks:
        for row in locks:
            fields = row.split()
            if (len(fields) >= 6 and fields[1:4] == ["FLOCK", "ADVISORY", "WRITE"]
                    and fields[5] == key):
                return int(fields[4])

def tunnel_log(p, config, age):
    """Identify the connection episode even if reconnect and loss fell between polls."""
    matched, state, failures = False, "starting", 0
    peers, other = set(), set()
    with Path(config["log"]).expanduser().open("rb") as log:
        info = os.fstat(log.fileno())
        if info.st_mtime + 1 < time.time() - age:
            raise LookupError("stale log")
        for index, line in enumerate(log):
            if b"Starting language server process with pid " in line:
                m = re.search(rb"Starting language server process with pid (\d+)\b", line)
                if m:
                    matched = int(m[1]) == p.pid
                    state, failures = "starting", 0
                    boundary = index
                    peers.clear()
                    other.clear()
            elif not matched:
                continue
            elif b"Connection status: Connected" in line:
                state, failures = "healthy", 0
                boundary = index
                peers.clear()
                other.clear()
            elif b"Connection status: Failed before open" in line:
                state, failures = "disconnected", failures + 1
            elif b"Connection ended" in line or b"No inbound traffic from server" in line:
                state = "disconnected"
            if matched and b"->" in line:
                endpoint = re.search(rb"\btcp[46]? (\S+:\d+)->(\S+:443)\b", line)
                if endpoint:
                    local, peer = map(os.fsdecode, endpoint.groups())
                    if b"remote_control" in line or b"mesh_routing" in line:
                        peers.add(peer)
                    elif b"machine_generate" in line:
                        other.add((local, peer))
    if not matched:
        raise LookupError("unmatched log")
    return state, failures, [info.st_dev, info.st_ino, boundary], peers, other, info


class TunnelWatch:
    """One observation per ensure process. Only a healer may commit it under heal.lock."""
    def __init__(self, root, config, audit_limit):
        self.path = root / "tunnel.json"
        self.audit_limit = audit_limit
        self.c = {**TUNNEL_DEFAULTS, **config}
        for key in TUNNEL_DEFAULTS:
            minimum = 0 if key in ("min_age", "grace", "vm_resume_grace") else 1
            if type(self.c[key]) is not int or self.c[key] < minimum:
                raise ValueError("invalid tunnel threshold")
        if self.c["term_timeout"] > 3:
            raise ValueError("term_timeout exceeds guard budget")

        self.now = time.monotonic()
        last = self.previous()
        offset = time.time() - self.now
        jump = offset - last.get("offset", offset)
        self.pause = round(jump, 3) if abs(jump) >= self.c["vm_pause_threshold"] else 0
        resumed = self.now if self.pause else last.get("resumed")
        self.last = last
        self.data = dict(boot_id=BOOT, offset=round(offset, 3), resumed=resumed)

    def previous(self):
        # An unreadable or corrupt cache must not authorize a premature signal.
        last = read(self.path)
        if not isinstance(last, dict) or last.get("boot_id") != BOOT:
            return {}
        for key in ("offset", "resumed", "since", "sampled_at", "restarting_at", "disconnected_since"):
            n = last.get(key)
            if n is not None and (type(n) not in (float, int) or not -2**63 < n < 2**63):
                return {}
            if key not in ("offset", "disconnected_since") and n is not None and not 0 <= n <= self.now:
                return {}
        streaks = last.get("streaks", {})
        if (last.get("offset") is None or not isinstance(streaks, dict)
                or any(type(n) is not int or n < 0 for n in streaks.values())):
            return {}
        return last

    def missing(self):
        started = self.last.get("restarting_at")
        if started is not None and 0 <= self.now - started < self.c["restart_grace"]:
            self.data["restarting_at"] = started
            return "restarting"
        return "missing"

    def sample(self, p, age, heal):
        c, data = self.c, self.data
        data.update(pid=p.pid, start=p.start)
        if age < c["min_age"]:
            return "starting"
        state, failures, boundary, peers, other, self.info = tunnel_log(p, c, age)
        sockets = {local + "->" + peer: n for local, peer, n in socket_samples(p.pid, 443)
                   if (not peers or peer in peers) and (local, peer) not in other}
        if state != "disconnected":
            return state

        data.update(boundary=boundary, failures=failures, max_retrans=max(sockets.values(), default=0))
        old = self.last
        if any(old.get(k) != data[k] for k in ("pid", "start", "boundary")):
            old = {}
        if old.get("since") is None:
            old = {}
        data["since"] = old.get("since", self.now)
        data["disconnected_since"] = old.get("disconnected_since", time.time())
        if (self.now - data["since"] < c["grace"]
                or (data["resumed"] is not None and self.now - data["resumed"] < c["vm_resume_grace"])):
            return "starting"

        # A different stalled HTTPS connection must not extend another socket's streak.
        # Neither concurrent /health probes nor repeated ensure calls count as extra ticks.
        previous = old.get("sampled_at")
        interval = c["sample_interval"]
        elapsed = self.now - previous if previous is not None else None
        streaks = old.get("streaks", {})
        if self.pause or elapsed is None or not 0 <= elapsed <= max(36, 3 * interval):
            streaks = {}
        advance = heal and (elapsed is None or elapsed >= interval)
        data["sampled_at"] = self.now if advance else previous
        data["streaks"] = {key: streaks.get(key, 0) + int(advance)
                           for key, n in sockets.items() if n >= c["retrans"]}
        if failures >= c["failures"] or max(data["streaks"].values(), default=0) >= c["retrans_samples"]:
            return "wedged"
        return "starting"

    def unchanged(self):
        # A reconnect, log rotation or VM resume during ss invalidates the decision.
        info = Path(self.c["log"]).expanduser().stat()
        return (os.path.samestat(info, self.info) and info.st_size == self.info.st_size
                and info.st_mtime_ns == self.info.st_mtime_ns
                and abs(time.time() - time.monotonic() - self.data["offset"]) < self.c["vm_pause_threshold"])

    def log(self, action, state, **extra):
        details = {k: self.data.get(k) for k in ("pid", "start", "disconnected_since",
                                                  "failures", "max_retrans")}
        audit(self.path.parent, action, limit=self.audit_limit, state=state, vm_pause=self.pause,
              samples=max(self.data.get("streaks", {}).values(), default=0), **details, **extra)

    def save(self, state, error=None):
        self.data["state"] = state
        if state == "restarting":
            self.data.setdefault("restarting_at", self.now)
        if error:
            self.data["error"] = error
        if self.data != self.last:
            atomic(self.path, self.data)
        if self.pause:
            self.log("vm_resume", state)
        if any(self.last.get(k) != self.data.get(k)
               for k in ("pid", "start", "state", "disconnected_since", "error")):
            self.log("tunnel", state, error=error)


class Keeper:
    def __init__(self, path):
        self.path = path.expanduser().resolve()
        self.root = self.path.parent
        self.c = json.loads(self.path.read_text())
        self.command = [sys.executable, str(Path(__file__).resolve()), "--config", str(self.path)]
        self.stopped = self.root / "maintenance"

    def beat(self, name):
        data = dict(boot_id=BOOT, time=time.time())
        if name == "watcher.lock":
            data.update(pid=os.getpid(), monotonic=time.monotonic())
        atomic(self.root / name, data)

    def heartbeat(self, name, ttl):
        b = read(self.root / name)
        if not isinstance(b, dict) or not isinstance(b.get("time"), (float, int)):
            return "missing"
        if b.get("boot_id") != BOOT or not 0 <= time.time() - b["time"] <= ttl:
            return "stale"
        if name == "watcher.lock":
            try:
                owner = wait_owner(self.root / "wait.lock")
                # Pre-upgrade waiters have only boot_id and time.
                if not owner or b.get("pid", owner) != owner:
                    return "stale"
                if "monotonic" in b:
                    elapsed = time.monotonic() - b["monotonic"]
                    threshold = (self.c.get("tunnel") or {}).get("vm_pause_threshold", 5)
                    if not 0 <= elapsed <= ttl or abs(time.time() - b["time"] - elapsed) >= threshold:
                        return "stale"
            except (OSError, ValueError, TypeError):
                return "stale"
        return "healthy"

    def remember(self, name, p):
        atomic(self.root / (name + ".json"), dict(boot_id=BOOT, pid=p.pid, start=p.start, argv=p.argv))

    def live(self, name):
        r = read(self.root / (name + ".json"))
        if isinstance(r, dict) and r.get("boot_id") == BOOT and type(r.get("pid")) is int:
            p = process(r["pid"])
            if p and p.start == r.get("start") and p.argv == r.get("argv"):
                return p

    def kill(self, name):
        p = self.live(name)
        try:
            return not p or terminate(p, lambda: self.live(name), group=name != "guard")
        except ProcessLookupError:
            return True
        except OSError:
            return False

    def launch(self, name):
        child = None
        try:
            child = subprocess.Popen(self.c[name], **DETACHED)
            time.sleep(.05)
            p = process(child.pid)
            if p and p.argv == self.c[name]:
                self.remember(name, p)
                return p
        except OSError:
            pass
        if child and child.poll() is None:
            child.terminate()

    def frpc(self, heal):
        if not self.c.get("frpc"):
            return "disabled"
        p = self.live("frpc")
        if p:
            try:
                if any(n < 6 for n in connections(p.pid, self.c.get("frps_port", 7000))):
                    return "healthy"
            except (OSError, subprocess.TimeoutExpired, ValueError):
                return "unknown"
        if self.heartbeat("frpc.retry", self.c.get("frpc_retry", 60)) == "healthy":
            return "starting" if p else "failed"
        if not heal:
            return "failed" if p else "missing"
        self.beat("frpc.retry")
        if not self.kill("frpc") or not self.launch("frpc"):
            return "failed"
        return self.frpc(False)

    def tunnel(self, wrapper, heal, deadline=None):
        config = self.c.get("tunnel")
        if not config:
            return "disabled"
        try:
            watch = TunnelWatch(self.root, config, self.c.get("audit_limit"))
        except (ValueError, TypeError):
            return "unknown"
        error = None
        try:
            def find():
                if wrapper and self.live("service") == wrapper:
                    return leaf(wrapper, config["argv"])
            p = find()
            state = watch.missing() if wrapper else "missing"
            if p:
                age = time.clock_gettime(time.CLOCK_BOOTTIME) - p.start / os.sysconf("SC_CLK_TCK")
                state = watch.sample(p, age, heal)
            if heal and state == "wedged":
                delay = watch.c["term_timeout"]
                if deadline is not None and time.monotonic() + delay + .5 > deadline:
                    watch.log("defer", state, error="guard_budget")
                elif not watch.unchanged():
                    state = "starting"
                else:
                    stopped = terminate(p, find, term_timeout=delay,
                                        on_signal=lambda sig: watch.log("signal", "wedged", signal=sig.name))
                    # The wrapper sleeps five seconds. Check its replacement next tick.
                    state = "restarting" if stopped else "failed"
        except (LookupError, OSError, subprocess.TimeoutExpired, ValueError, TypeError) as exc:
            state, error = "unknown", type(exc).__name__
        if heal:
            watch.save(state, error)
        return state

    def guard_state(self):
        return self.heartbeat("guard.beat", 36) if self.live("guard") else "missing"

    def ensure_guard(self):
        if self.guard_state() == "healthy":
            return "healthy"
        if self.kill("guard"):
            child = subprocess.Popen(self.command + ["guard"], **DETACHED)
            for _ in range(30):
                if self.guard_state() == "healthy":
                    return "healthy"
                if child.poll() is not None:
                    break
                time.sleep(.05)
        return "failed"

    def in_quiet_hours(self, now=None):
        window = self.c.get("quiet_hours")
        if not isinstance(window, list) or len(window) != 2:
            return False
        try:
            sh, sm = (int(x) for x in str(window[0]).split(":", 1))
            eh, em = (int(x) for x in str(window[1]).split(":", 1))
            if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
                return False
        except ValueError:
            return False
        offset = self.c.get("quiet_tz_offset")
        tz = timezone(timedelta(minutes=offset)) if type(offset) is int else None
        dt = datetime.fromtimestamp(time.time() if now is None else now, tz)
        cur, start, end = dt.hour * 60 + dt.minute, sh * 60 + sm, eh * 60 + em
        if start == end:
            return False
        return (start <= cur < end) if start < end else (cur >= start or cur < end)

    def check(self, heal=False, local=False, deadline=None):
        maintenance = (self.stopped.exists() or self.in_quiet_hours()
                       or not (self.c.get("service") or any(self.jobs())))
        heal = heal and not maintenance
        wrapper = self.live("service")
        service = bool(self.c.get("service"))
        if heal and service and not wrapper:
            wrapper = self.launch("service")
        states = dict(wrapper="healthy" if wrapper else ("failed" if service else "disabled"),
                      frpc=self.frpc(heal), tunnel=self.tunnel(wrapper, heal, deadline),
                      guard=self.ensure_guard() if heal and not local else self.guard_state(),
                      watcher=self.heartbeat("watcher.lock", self.c.get("watcher_ttl", 60)))
        ok = not maintenance and all(v in ("healthy", "disabled") for v in states.values())
        return dict(states, maintenance=maintenance, ok=ok,
                    action="NONE" if maintenance or ok else "WAKE_PARENT")

    def manage(self, command, local=False):
        deadline = time.monotonic() + 8 if local else None
        worker = local and command == "ensure"
        # A late worker must not recreate even the lock during teardown.
        try:
            lock = (self.root / "heal.lock").open("r+" if worker else "a")
        except FileNotFoundError:
            if worker:
                return self.check()
            raise
        with lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if worker:
                # stop or a guard replacement may have run while we queued.
                # Only the registered guard's own child may heal or write state.
                guard = self.live("guard")
                if self.stopped.exists() or not guard or guard.pid != os.getppid():
                    return self.check()
            failed = []
            if command == "stop":
                self.stopped.touch()
                failed = [n for n in ("service", "frpc", "guard") if not self.kill(n)]
                for name in ("watcher.lock", "frpc.retry"):
                    (self.root / name).unlink(missing_ok=True)
            elif command == "resume":
                self.stopped.unlink(missing_ok=True)
            result = self.check(True, local, deadline)
            if result["watcher"] == "stale" and not result["maintenance"]:
                self.clear_orphan()
            if failed:
                result["stop_failed"] = failed
            last = self.root / "last-check.json"
            if read(last) != result:
                audit(self.root, "check", limit=self.c.get("audit_limit"), state=result)
                atomic(last, result)
            return result

    def jobs(self):
        return (self.root / "jobs").glob("*")

    def active(self):
        running = bool(self.c.get("service"))
        for job in self.jobs():
            try:
                pid, directory = job.read_text().strip().split(maxsplit=1)
            except (OSError, ValueError):
                continue
            if process(pid) and not any((Path(directory) / f).exists() for f in ("DONE", "FAILED")):
                running = True
            else:
                (self.root / "ended").mkdir(exist_ok=True)
                job.replace(self.root / "ended" / job.name)
        return running

    def clear_orphan(self):
        """An already resident old /health handler only understands watcher.lock TTL."""
        try:
            with (self.root / "wait.lock").open("a") as lock:
                fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                (self.root / "watcher.lock").unlink(missing_ok=True)
        except (FileNotFoundError, BlockingIOError):
            pass

    def wait(self, seconds, release=False):
        # watcher.lock is replaced on every heartbeat. Lock a stable inode instead.
        with (self.root / "wait.lock").open("a") as lock:
            # Serialize just the claim with orphan cleanup. The long-lived flock
            # remains nonblocking and interoperates with already running waiters.
            fcntl.lockf(lock, fcntl.LOCK_EX)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "DONE"
            finally:
                fcntl.lockf(lock, fcntl.LOCK_UN)
            return self._wait(seconds, release)

    def _wait(self, seconds, release):
        end = time.monotonic() + seconds
        while not self.stopped.exists() and not self.in_quiet_hours() and self.active():
            self.beat("watcher.lock")
            remaining = end - time.monotonic()
            if remaining <= 0:
                if release:
                    (self.root / "watcher.lock").unlink(missing_ok=True)
                    return "DONE"
                return "RUNNING"
            time.sleep(min(5, remaining))
        (self.root / "watcher.lock").unlink(missing_ok=True)
        return "DONE"

    def guard(self):
        with (self.root / "guard.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            if self.stopped.exists():
                return
            # Also initialize the worker lock when guard is started directly.
            (self.root / "heal.lock").touch(mode=0o600)
            with ThreadingHTTPServer(("127.0.0.1", self.c.get("health_port", 8765)), Health) as server:
                server.keeper = self
                threading.Thread(target=server.serve_forever, daemon=True).start()
                self.remember("guard", process(os.getpid()))
                self.beat("guard.beat")
                deadline = time.monotonic()
                last_error = None
                while not self.stopped.exists():
                    try:
                        subprocess.run(self.command + ["ensure", "--local"], timeout=9,
                                       check=True, stdout=subprocess.DEVNULL, close_fds=True)
                        self.beat("guard.beat")
                        error = None
                    except (OSError, subprocess.SubprocessError) as exc:
                        error = type(exc).__name__
                    if error != last_error:
                        # A timed-out worker cannot report its own failure. Never
                        # wait behind a busy healer just to rotate the audit log.
                        try:
                            with (self.root / "heal.lock").open("a") as heal:
                                fcntl.flock(heal, fcntl.LOCK_EX | fcntl.LOCK_NB)
                                audit(self.root, "guard", limit=self.c.get("audit_limit"),
                                      state="worker_error" if error else "recovered", error=error)
                                last_error = error
                        except OSError:
                            pass
                    deadline += 12 * max(1, int((time.monotonic() - deadline) / 12) + 1)
                    time.sleep(max(0, deadline - time.monotonic()))


class Health(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path != "/health":
            return self.send_error(404)
        # Match the fresh config seen by each local worker without mutating the
        # long-lived guard or sharing a mutable config between HTTP threads.
        try:
            state = Keeper(self.server.keeper.path).check()
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            state = {"ok": False}
        body = json.dumps(state).encode()
        self.send_response(200 if state["ok"] else 503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["ensure", "guard", "wait", "stop", "resume", "status"])
    parser.add_argument("--config", type=Path, default=Path("~/.keepalive/config.json"))
    parser.add_argument("--seconds", type=int, default=720)
    parser.add_argument("--release", action="store_true")
    parser.add_argument("--local", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    keeper = Keeper(args.config)
    if args.command == "guard":
        keeper.guard()
    elif args.command == "wait":
        print(keeper.wait(args.seconds, release=args.release))
    else:
        state = keeper.check() if args.command == "status" else keeper.manage(args.command, args.local)
        print(json.dumps(state))
