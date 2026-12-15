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
import subprocess
import sys
import threading
import time

BOOT = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
Process = namedtuple("Process", "pid parent start argv")
DETACHED = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True, close_fds=True)

def atomic(path, data):
    tmp = path.with_name(f".{path.name}.{os.getpid()}")
    tmp.write_text(json.dumps(data))
    tmp.replace(path)

def read(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None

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

def terminate(p, verify, group=False):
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
            for _ in range(10):
                time.sleep(.05)
                if process(p.pid) != p:
                    return True
        return False
    finally:
        if fd is not None:
            os.close(fd)

def connections(pid, port):
    ss = subprocess.run(["ss", "-Hntpo"], timeout=2, capture_output=True, text=True)
    if ss.returncode or ss.stderr:
        raise OSError("ss unavailable")
    for row in ss.stdout.splitlines():
        fields = row.split()
        if (len(fields) >= 5 and fields[0] == "ESTAB" and f"pid={pid}," in row
                and fields[4].endswith(f":{port}")):
            timer = re.search(r"timer:\(on,[^,]+,(\d+)\)", row)
            yield int(timer[1]) if timer and int(fields[2]) else 0

def tunnel_state(p, config, age):
    matched, state, failures = False, "starting", 0
    with Path(config["log"]).expanduser().open("rb") as log:
        info = os.fstat(log.fileno())
        if info.st_mtime + 1 < time.time() - age:
            return "unknown"
        for line in log:
            if b"Starting language server process with pid " in line:
                m = re.search(rb"Starting language server process with pid (\d+)\b", line)
                if m:
                    matched = int(m[1]) == p.pid
                    state, failures = "starting", 0
            elif not matched:
                continue
            elif b"Connection status: Connected" in line:
                state, failures = "healthy", 0
            elif b"Connection status: Failed before open" in line:
                state, failures = "disconnected", failures + 1
            elif b"Connection ended" in line or b"No inbound traffic from server" in line:
                state = "disconnected"
    if not matched:
        return "unknown"
    retrans = max(connections(p.pid, 443), default=0)
    if state == "disconnected":
        if failures >= config.get("failures", 4) or retrans >= config.get("retrans", 6):
            return "wedged"
        return "starting"
    return state


class Keeper:
    def __init__(self, path):
        self.path = path.expanduser().resolve()
        self.root = self.path.parent
        self.c = json.loads(self.path.read_text())
        self.command = [sys.executable, str(Path(__file__).resolve()), "--config", str(self.path)]
        self.stopped = self.root / "maintenance"

    def beat(self, name):
        atomic(self.root / name, dict(boot_id=BOOT, time=time.time()))

    def heartbeat(self, name, ttl):
        b = read(self.root / name)
        if not isinstance(b, dict) or not isinstance(b.get("time"), (float, int)):
            return "missing"
        if b.get("boot_id") != BOOT or not 0 <= time.time() - b["time"] <= ttl:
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

    def tunnel(self, wrapper, heal):
        config = self.c.get("tunnel")
        if not config:
            return "disabled"
        if not wrapper:
            return "missing"
        try:
            def find():
                if self.live("service") == wrapper:
                    return leaf(wrapper, config["argv"])
            p = find()
            if not p:
                return "missing"
            age = time.clock_gettime(time.CLOCK_BOOTTIME) - p.start / os.sysconf("SC_CLK_TCK")
            if age < config.get("min_age", 90):
                return "starting"
            state = tunnel_state(p, config, age)
            if not heal or state != "wedged":
                return state
            if terminate(p, find):
                for _ in range(20):
                    if (new := find()) and new != p:
                        return "recycled"
                    time.sleep(.05)
            return "failed"
        except (LookupError, OSError, subprocess.TimeoutExpired, ValueError):
            return "unknown"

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

    def check(self, heal=False, local=False):
        maintenance = (self.stopped.exists() or self.in_quiet_hours()
                       or not (self.c.get("service") or any(self.jobs())))
        heal = heal and not maintenance
        wrapper = self.live("service")
        service = bool(self.c.get("service"))
        if heal and service and not wrapper:
            wrapper = self.launch("service")
        states = dict(wrapper="healthy" if wrapper else ("failed" if service else "disabled"),
                      frpc=self.frpc(heal), tunnel=self.tunnel(wrapper, heal),
                      guard=self.ensure_guard() if heal and not local else self.guard_state(),
                      watcher=self.heartbeat("watcher.lock", self.c.get("watcher_ttl", 60)))
        ok = not maintenance and all(v in ("healthy", "disabled") for v in states.values())
        return dict(states, maintenance=maintenance, ok=ok,
                    action="NONE" if maintenance or ok else "WAKE_PARENT")

    def manage(self, command, local=False):
        with (self.root / "heal.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            failed = []
            if command == "stop":
                self.stopped.touch()
                failed = [n for n in ("service", "frpc", "guard") if not self.kill(n)]
                for name in ("watcher.lock", "frpc.retry"):
                    (self.root / name).unlink(missing_ok=True)
            elif command == "resume":
                self.stopped.unlink(missing_ok=True)
            result = self.check(True, local)
            if failed:
                result["stop_failed"] = failed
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

    def wait(self, seconds, release=False):
        # watcher.lock is replaced on every heartbeat. Lock a stable inode instead.
        with (self.root / "wait.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "DONE"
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
            with ThreadingHTTPServer(("127.0.0.1", self.c.get("health_port", 8765)), Health) as server:
                server.keeper = self
                threading.Thread(target=server.serve_forever, daemon=True).start()
                self.remember("guard", process(os.getpid()))
                self.beat("guard.beat")
                deadline = time.monotonic()
                while not self.stopped.exists():
                    try:
                        subprocess.run(self.command + ["ensure", "--local"], timeout=9,
                                       check=True, stdout=subprocess.DEVNULL, close_fds=True)
                        self.beat("guard.beat")
                    except subprocess.SubprocessError:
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
