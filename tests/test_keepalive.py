"""Offline regressions using local child processes, byte streams and temporary files."""
import fcntl
from concurrent.futures import ThreadPoolExecutor
from configparser import ConfigParser
from contextlib import nullcontext
import http.client
import io
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/bot-keepalive/scripts"
sys.path.insert(0, str(SCRIPTS))
import keepalive as ka
import watchdog as wd

HEALTH = dict(ok=True, maintenance=False, guard="healthy", watcher="healthy",
              wrapper="healthy", frpc="healthy", tunnel="disabled")
START = 1700000000


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / "config.json"

    def configure(self, **options):
        self.config.write_text(json.dumps(options))
        self.config.chmod(0o600)


class WatchdogTests(Case):
    def setUp(self):
        super().setUp()
        self.directory = self.root / "state"
        self.path = self.directory / "state.json"
        self.options = dict(state_dir=str(self.directory), probe_url="http://localhost/health",
                            webhook_url="https://webhook.invalid/private-path", key="private-key")
        self.configure(**self.options)

    def tick(self, minute, probe="down", reply=202, mode=None, log=False, *, seconds=0):
        now = START + minute * 60 + seconds
        with patch.object(wd, "probe", return_value=probe), patch.object(wd.time, "time", return_value=now):
            with patch.object(wd, "request") as post:
                if isinstance(reply, BaseException):
                    post.side_effect = reply
                else:
                    post.return_value = (reply, b"")
                result = wd.run(self.config, mode, log=log)
                self.assertEqual(post.call_count, int(result.startswith("HTTP") or result == "network-error"))
                return result

    def state(self):
        return wd.read_state(self.path)

    def test_24h_timeout_and_flapping(self):
        posts = [m for m in range(1440) if self.tick(m, reply=TimeoutError()) == "network-error"]
        self.assertEqual(posts, [2, 4, 9, 24, 54])
        self.assertEqual(self.state()["attempts"], 5)
        self.assertEqual(self.state()["history"], [START + m * 60 for m in posts])
        # A new outage every six minutes, with full recoveries and failed POSTs.
        posts = []
        for m in range(1440, 2880):
            outcome = self.tick(m, "up" if m % 6 < 3 else "down", 429)
            if outcome == "HTTP 429":
                posts.append(m)
        self.assertEqual(len(posts), 6)
        self.assertTrue(all(b - a >= 15 for a, b in zip(posts, posts[1:])))
        self.assertEqual(self.tick(posts[0] + 1439), "budget")
        self.assertEqual(self.tick(posts[0] + 1440), "HTTP 202")

    def test_post_reserved_even_if_process_dies(self):
        self.tick(0)
        self.tick(1)

        def crash(url, timeout, key):
            s = self.state()
            self.assertEqual((s["attempts"], s["last"], s["history"]), (1, START + 120, [START + 120]))
            raise SystemExit

        with patch.object(wd, "probe", return_value="down"), patch.object(wd, "request", crash):
            with patch.object(wd.time, "time", return_value=START + 120), self.assertRaises(SystemExit):
                wd.run(self.config)
        self.assertEqual(self.tick(3), "cooldown")
        self.assertEqual(self.tick(4, reply=OSError()), "network-error")
        self.assertEqual(self.tick(8, seconds=59), "cooldown")
        self.assertEqual(self.tick(9, reply=503), "HTTP 503")
        self.assertEqual(self.tick(24), "HTTP 202")
        self.assertEqual(self.tick(54), "HTTP 202")
        self.assertEqual(self.tick(55), "breaker")

    def test_default_backoff_and_hourly_half_open(self):
        self.configure(**self.options, fail_threshold=1, half_open=3600, budget=7)
        times = [0, 2, 7, 22, 52]
        for attempt, minute in enumerate(times, 1):
            if minute:
                self.assertEqual(self.tick(minute - 1, seconds=59), "cooldown")
            self.assertEqual(self.tick(minute, reply=200), "HTTP 200")
            self.assertEqual(self.state()["attempts"], attempt)
        self.assertEqual(self.state()["history"], [START + m * 60 for m in times])
        self.assertEqual(self.tick(52, seconds=1), "breaker")
        for minute in (112, 172):
            self.assertEqual(self.tick(minute - 1, seconds=59), "breaker")
            self.assertEqual(self.tick(minute), "HTTP 202")
        self.assertEqual(self.tick(232), "budget")
        self.assertEqual(self.state()["attempts"], 7)

    def test_custom_backoff_overrides_fixed_interval_and_repeats_last_step(self):
        self.configure(**self.options, fail_threshold=1, max_attempts=6, cooldown=10,
                       retry_cooldown=3, retry_backoff=[5, 17])
        for t in (0, 5, 22, 39, 56, 73):
            if t:
                self.assertEqual(self.tick(0, seconds=t - 1), "cooldown")
            self.assertEqual(self.tick(0, seconds=t), "HTTP 202")
        self.assertEqual(self.tick(2), "breaker")

    def test_legacy_fixed_interval_keeps_normal_cooldown_cap(self):
        self.configure(**self.options, fail_threshold=1, cooldown=60, retry_cooldown=120)
        for minute in range(5):
            if minute:
                self.assertEqual(self.tick(minute - 1, seconds=59), "cooldown")
            self.assertEqual(self.tick(minute), "HTTP 202")
        self.assertEqual(self.tick(5), "breaker")

    def test_invalid_backoff_rejected_before_probe_or_state_creation(self):
        with patch.object(wd, "probe", side_effect=AssertionError), \
                patch.object(wd, "request", side_effect=AssertionError):
            for bad in (None, False, 120, "120", {}, [], [0], [-1], [True], [False],
                        [1.0], ["120"], [120, None], [120, 0], [120, [300]]):
                self.configure(**self.options, retry_cooldown=60, retry_backoff=bad)
                with self.subTest(value=bad), self.assertRaisesRegex(ValueError, "^invalid config$"):
                    wd.run(self.config, log=True)
                self.assertFalse(self.directory.exists())

    def test_legacy_seven_fields_retry_and_recovery(self):
        # Literal state written by the previous release, independent of wd.EMPTY.
        old = dict(fail=2, success=0, attempts=1, last=START, history=[START],
                   auth=False, paused=False)
        self.directory.mkdir(mode=0o700)
        self.path.write_text(json.dumps(old))
        self.path.chmod(0o600)
        self.configure(**self.options, fail_threshold=2, recovery_threshold=3,
                       cooldown=900, budget=45, half_open=21600)
        self.assertEqual(self.state(), old)
        self.assertEqual(self.tick(1, seconds=59), "cooldown")
        self.assertEqual(self.tick(2, mode="dry-run"), "dry-run post")
        self.assertEqual(self.state()["attempts"], 1)
        self.assertEqual(self.tick(2, reply=200), "HTTP 200")
        self.assertEqual(self.tick(2, "up", seconds=20), "up")
        self.assertEqual(self.tick(2, "up", seconds=40), "up")
        self.assertEqual(self.state()["attempts"], 2)
        self.assertEqual(self.tick(3, "up"), "up")
        self.assertEqual(self.state()["attempts"], 0)
        self.assertEqual(self.tick(4), "debounce")
        self.assertEqual(self.tick(4, seconds=20), "cooldown")
        self.assertEqual(self.tick(16, seconds=59), "cooldown")
        self.assertEqual(self.tick(17), "HTTP 202")
        self.assertEqual(set(self.state()), set(old))
        self.assertEqual(self.state()["history"], [START, START + 120, START + 1020])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_upgrade_continues_old_three_attempt_outage_without_reset(self):
        old = dict(fail=14, success=0, attempts=3, last=START,
                   history=[START - 240, START - 120, START], auth=False, paused=False)
        self.directory.mkdir(mode=0o700)
        self.path.write_text(json.dumps(old))
        self.path.chmod(0o600)
        self.assertEqual(self.tick(14, seconds=59), "cooldown")
        self.assertEqual(self.tick(15), "HTTP 202")
        self.assertEqual(self.tick(44, seconds=59), "cooldown")
        self.assertEqual(self.tick(45), "HTTP 202")
        self.assertEqual(self.tick(46), "breaker")
        self.assertEqual(json.loads(self.path.read_bytes()),
                         dict(old, fail=19, attempts=5, last=START + 2700,
                              history=old["history"] + [START + 900, START + 2700]))

    def test_retry_requires_down_streak_and_unconfirmed_handoff(self):
        self.configure(**self.options, fail_threshold=2, retry_cooldown=90, max_attempts=3)
        self.assertEqual(self.tick(0), "debounce")
        self.assertEqual(self.tick(0, seconds=20, reply=200), "HTTP 200")
        self.assertEqual(self.tick(1, "up"), "up")
        self.assertEqual(self.tick(1, seconds=20), "debounce")
        self.assertEqual(self.tick(1, seconds=49), "cooldown")
        self.assertEqual(self.tick(1, seconds=50, reply=TimeoutError()), "network-error")
        self.assertEqual(self.tick(2, "up"), "up")
        self.assertEqual(self.tick(4), "debounce")
        self.assertEqual(self.tick(4, seconds=20, reply=503), "HTTP 503")
        self.assertEqual(self.tick(6, seconds=20), "breaker")
        self.assertEqual(self.tick(50), "breaker")
        self.assertEqual(self.state()["attempts"], 3)

    def test_retry_budget_half_open_auth_and_reset(self):
        self.configure(**self.options, fail_threshold=1, retry_cooldown=60, budget=2)
        self.assertEqual(self.tick(0), "HTTP 202")
        self.assertEqual(self.tick(1), "HTTP 202")
        self.assertEqual(self.tick(2), "budget")
        self.configure(**self.options, fail_threshold=1, max_attempts=2, half_open=180)
        self.assertEqual(self.tick(3), "breaker")
        self.assertEqual(self.tick(4), "cooldown")  # half-open still observes 900 s
        self.assertEqual(self.tick(16, reply=401), "HTTP 401")
        self.assertEqual(self.tick(40), "breaker")
        self.tick(41, mode="reset")
        self.assertEqual(self.tick(41, reply=403), "HTTP 403")
        self.assertEqual(self.tick(43), "breaker")
        self.assertEqual(self.tick(44, mode="reset"), "reset")
        self.assertEqual(self.tick(45), "cooldown")
        self.assertEqual(len(self.state()["history"]), 4)

    def test_retry_configuration_and_state_file_safety(self):
        for bad in [0, -1, False, 1.5, "120"]:
            self.configure(**self.options, retry_cooldown=bad)
            with self.subTest(value=bad), self.assertRaises(ValueError):
                self.tick(0)
        self.configure(**self.options)
        self.tick(0)
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):
            self.tick(1)
        self.path.chmod(0o600)
        self.path.write_text(json.dumps(dict(wd.EMPTY, extra=0)))
        with self.assertRaises(ValueError):
            self.tick(1)
        self.path.unlink()
        self.path.symlink_to(self.config)
        with self.assertRaises(OSError):
            self.tick(1)

    def test_parallel_ticks_and_failed_write(self):
        self.configure(**self.options, fail_threshold=1)
        with patch.object(wd, "probe", return_value="down"), patch.object(wd, "request", return_value=(202, b"")) as post:
            with patch.object(wd.os, "fsync", side_effect=OSError), self.assertRaises(OSError):
                wd.run(self.config)
            post.assert_not_called()
            self.assertEqual(list(self.directory.iterdir()), [])
            with ThreadPoolExecutor(max_workers=5) as pool:
                outcomes = list(pool.map(wd.run, [self.config] * 5))
            self.assertEqual(outcomes.count("HTTP 202"), 1)
            self.assertEqual(outcomes.count("cooldown"), 4)
            post.assert_called_once()
            self.assertEqual(self.state()["attempts"], 1)
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_recovery_requires_three_and_preserves_cooldown(self):
        for m in range(8):
            self.assertIn(self.tick(m, "up" if m % 3 == 2 else "down"), ("up", "debounce"))
        self.assertEqual(self.tick(8), "HTTP 202")
        for m in (9, 10):
            self.tick(m, "up")
        self.tick(11)
        self.assertEqual(self.state()["attempts"], 1)
        for m in (12, 13, 14):
            self.tick(m, "up")
        self.assertEqual(self.state()["attempts"], 0)
        self.assertEqual(self.state()["history"], [START + 480])
        for m in (15, 16):
            self.assertEqual(self.tick(m), "debounce")
        self.assertEqual(self.tick(17), "cooldown")
        self.assertEqual(self.tick(23), "HTTP 202")

    def test_auth_breaker_survives_recovery_and_reset_keeps_budget(self):
        for m in (0, 1):
            self.tick(m)
        self.assertEqual(self.tick(2, reply=401), "HTTP 401")
        for m in (3, 4, 5):
            self.tick(m, "up")
        for m in (6, 7):
            self.tick(m)
        self.assertEqual(self.tick(20), "breaker")
        self.tick(21, mode="reset")
        self.assertEqual(len(self.state()["history"]), 1)
        for m in (22, 23):
            self.tick(m)
        self.assertEqual(self.tick(24, reply=403), "HTTP 403")
        self.assertEqual(self.tick(1500), "breaker")

    def test_half_open_still_obeys_cooldown_and_budget(self):
        self.configure(**self.options, half_open=1800, max_attempts=1, budget=2, fail_threshold=1)
        self.assertEqual(self.tick(0), "HTTP 202")
        self.assertEqual(self.tick(29), "breaker")
        self.assertEqual(self.tick(30), "HTTP 202")
        self.assertEqual(self.tick(60), "budget")

    def test_systemd_watchdog_units(self):
        def unit(suffix):
            config = ConfigParser(interpolation=None)
            config.optionxform = str
            config.read_string((SCRIPTS.parent / f"bot-keepalive-watchdog.{suffix}").read_text())
            return config

        timer = unit("timer")
        self.assertEqual(timer["Timer"]["OnCalendar"], "*:*:00,20,40")
        self.assertEqual(timer["Timer"]["AccuracySec"], "1s")
        self.assertEqual(timer["Timer"]["RandomizedDelaySec"], "0")
        self.assertEqual(timer["Timer"]["Unit"], "bot-keepalive-watchdog.service")
        self.assertEqual(timer["Install"]["WantedBy"], "timers.target")
        service = unit("service")["Service"]
        self.assertEqual(service["Type"], "oneshot")
        self.assertEqual(service["User"], "root")
        self.assertEqual(service["Environment"], "TZ=Asia/Shanghai")
        self.assertEqual(service["ExecStart"].split(), ["/usr/local/bin/watchdog.py", "--config",
                                                       "/root/.bot-watchdog.json", "--log"])
        self.assertEqual(service["TimeoutStartSec"], "15s")
        self.assertLess(wd.LIMITS["timeout"] + wd.POST_TIMEOUT, int(service["TimeoutStartSec"][:-1]))
        self.assertEqual(service["StandardOutput"], "null")
        self.assertEqual(service["StandardError"], "journal")

    def test_twenty_second_handoff_and_steady_recovery(self):
        self.configure(**self.options, fail_threshold=2)
        self.assertEqual(self.tick(0), "debounce")
        self.assertEqual(self.tick(0, seconds=20), "HTTP 202")
        self.assertEqual(self.tick(0, "up", seconds=40), "up")
        self.assertEqual(self.tick(1, "up"), "up")
        self.assertEqual(self.state()["attempts"], 1)
        self.assertEqual(self.tick(1, "up", seconds=20), "up")
        state = self.state()
        self.assertEqual((state["fail"], state["attempts"], state["success"]), (0, 0, 3))
        self.assertEqual(state["history"], [START + 20])
        with patch.object(wd.tempfile, "NamedTemporaryFile", side_effect=AssertionError):
            self.assertEqual(self.tick(1, "up", seconds=40), "up")
            self.assertEqual(self.tick(1440, "up"), "up")
        self.assertEqual(self.tick(1440, "up", seconds=20), "up")
        self.assertEqual(self.state()["history"], [])

    def test_all_day_six_hour_retry(self):
        self.configure(**self.options, fail_threshold=2, budget=45, cooldown=900, half_open=21600)
        times = (20, 140, 440, 1340, 3140)
        self.assertEqual(self.tick(0), "debounce")
        for t in range(20, 3141, 20):
            self.assertEqual(self.tick(0, seconds=t), "HTTP 202" if t in times else "cooldown")
        self.assertEqual(self.state()["history"], [START + t for t in times])
        self.assertEqual(self.tick(52, seconds=40), "breaker")
        self.assertEqual(self.tick(412), "breaker")
        self.assertEqual(self.tick(412, seconds=20, reply=403), "HTTP 403")
        self.assertEqual(self.tick(772, seconds=20), "breaker")

    def test_log_is_opt_in_redacted_and_dry_run_never_writes(self):
        log = self.directory / "watchdog.log"
        self.assertEqual(self.tick(0, mode="dry-run", log=True), "dry-run debounce")
        self.assertFalse(self.directory.exists())
        self.tick(0)
        self.tick(1, "up", log=True)
        self.assertFalse(log.exists())
        self.tick(2, log=True)
        self.tick(3, log=True)
        self.tick(4, reply=200, log=True)
        self.tick(5, mode="pause", log=True)
        self.tick(6, mode="resume", log=True)
        self.tick(7, "up", log=True)
        self.tick(8, mode="dry-run", log=True)
        wd.log_result(self.directory, "HTTP 200\n" + self.options["webhook_url"])
        wd.log_result(self.directory, self.options["key"])
        lines = log.read_text().splitlines()
        self.assertEqual([line.split(" ", 1)[1] for line in lines],
                         ["debounce", "debounce", "HTTP 200", "pause", "resume"])
        for line in lines:
            self.assertRegex(line, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d{4} ")
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)

    def test_log_rotation_and_symlink_protection(self):
        self.tick(0, "up")
        log = self.directory / "watchdog.log"
        with patch.object(wd, "LOG_LIMIT", 48):
            for result in ("network-error", "breaker", "HTTP 503", "cooldown"):
                wd.log_result(self.directory, result)
        previous = self.directory / "watchdog.log.1"
        self.assertEqual(set(self.directory.glob("watchdog.log*")), {log, previous})
        for path, result in [(log, "cooldown"), (previous, "HTTP 503")]:
            self.assertTrue(path.read_text().endswith(" " + result + "\n"))
            self.assertLessEqual(path.stat().st_size, 48)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        log.unlink()
        before = self.path.read_bytes()
        log.symlink_to(self.path)
        with self.assertRaises(ValueError):
            wd.log_result(self.directory, "debounce")
        self.assertEqual(self.path.read_bytes(), before)

    def test_dry_run_is_read_only_and_redacted(self):
        def snapshot():
            return [(f, f.stat().st_mtime_ns, f.read_bytes() if f.is_file() else None)
                    for f in self.root.rglob("*")]
        before = snapshot()
        self.assertEqual(self.tick(0, mode="dry-run"), "dry-run debounce")
        self.assertEqual(snapshot(), before)
        self.tick(1)
        self.tick(2)
        before = snapshot()
        self.assertEqual(self.tick(3, mode="dry-run"), "dry-run post")
        self.assertEqual(snapshot(), before)

    def test_maintenance_latches_across_lost_tunnel(self):
        self.tick(0)
        self.tick(1)
        self.assertEqual(self.tick(2, "maintenance"), "paused")
        self.assertEqual(self.tick(500), "paused")
        self.tick(501, mode="resume")
        self.assertEqual(self.tick(502), "debounce")
        self.tick(503, mode="pause")
        with patch.object(wd, "probe", side_effect=AssertionError):
            self.assertEqual(wd.run(self.config), "paused")

    def test_invalid_config_permissions_and_state_fail_closed(self):
        self.config.chmod(0o644)
        with self.assertRaises(ValueError):
            wd.run(self.config)
        self.config.chmod(0o600)
        self.tick(0)
        self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)
        self.directory.chmod(0o755)
        with self.assertRaises(ValueError):
            wd.run(self.config)
        self.directory.chmod(0o700)
        for data in ("{", "[]", "{}", '{"unknown":0}', json.dumps(dict(wd.EMPTY, fail=-1)),
                     json.dumps(dict(wd.EMPTY, attempts=False)), json.dumps(dict(wd.EMPTY, history=[1, 0])),
                     json.dumps(dict(wd.EMPTY, history=["123"])), json.dumps(dict(wd.EMPTY, success=1, fail=2))):
            self.path.write_text(data)
            with self.subTest(data=data), self.assertRaises(ValueError):
                wd.run(self.config)
        for mode in ("tcp", "frps_api"):
            self.configure(**self.options, mode=mode)
            with self.assertRaisesRegex(ValueError, "config"):
                wd.run(self.config)

    def test_real_urllib_bearer_and_503_body(self):
        with patch.object(wd.urllib.request.HTTPSHandler, "https_open") as call:
            call.return_value = HTTPError("url", 401, "no", {}, io.BytesIO())
            self.assertEqual(wd.request(self.options["webhook_url"], 15, "private-key"), (401, b""))
            req = call.call_args.args[0]
            self.assertEqual(req.get_method(), "POST")
            self.assertEqual(req.get_header("Authorization"), "Bearer private-key")
            self.assertNotIn(b"private-key", req.data)
            call.return_value = HTTPError("url", 302, "moved", {"location": "https://elsewhere.invalid/"}, io.BytesIO())
            self.assertEqual(wd.request(self.options["webhook_url"], 15, "private-key"), (302, b""))
            self.assertEqual(call.call_count, 2)
        with patch.object(wd.urllib.request.HTTPHandler, "http_open") as call:
            call.return_value = HTTPError("url", 503, "off", {}, io.BytesIO(b'{"maintenance":true}'))
            self.assertEqual(wd.probe(dict(self.options, mode="http", timeout=1)), "maintenance")

    def test_strict_http_probe(self):
        for code, body, expected in [(200, HEALTH, "up"), (503, HEALTH, "down"),
                                     (200, dict(HEALTH, ok=1), "down"), (200, {}, "down"),
                                     (200, dict(HEALTH, watcher="stale"), "down"), (200, None, "down"),
                                     (503, dict(HEALTH, maintenance=True), "maintenance")]:
            with self.subTest(body=body), patch.object(wd, "request", return_value=(code, json.dumps(body).encode())):
                self.assertEqual(wd.probe(dict(self.options, mode="http", timeout=1)), expected)
        with patch.object(wd, "request", return_value=(200, b"<html>login")):
            self.assertEqual(wd.probe(dict(self.options, mode="http", timeout=1)), "down")

    def test_ssh_requires_banner(self):
        for banner, expected in [(b"SSH-2.0-OpenSSH_9.8\r\n", "up"), (b"", "down"),
                                 (b"HTTP/1.1 200 OK\n", "down"), (b"SSH-\n", "down")]:
            stream = SimpleNamespace(makefile=lambda *args: io.BytesIO(banner))
            with patch.object(socket, "create_connection", return_value=nullcontext(stream)):
                self.assertEqual(wd.probe(dict(mode="ssh", port=22, timeout=1)), expected)


class KeeperTests(Case):
    def setUp(self):
        super().setUp()
        self.sleeper = [sys.executable, "-c", "import time; time.sleep(120)", self.root.name]
        self.configure(service=self.sleeper)
        self.k = ka.Keeper(self.config)
        # Only the listen socket is stubbed in this child. Lock, PID file, heartbeat,
        # detached workers and signals use the real kernel and the unmodified guard loop.
        self.k.command = [sys.executable, "-c", f"""
import sys
sys.path.insert(0, {str(SCRIPTS)!r})
import keepalive as k
from unittest.mock import MagicMock
k.ThreadingHTTPServer = MagicMock()
k.Keeper(k.Path({str(self.config)!r})).guard()
"""]
        self.children = []
        popen = subprocess.Popen

        def track(*args, **kwargs):
            child = popen(*args, **kwargs)
            self.children.append(child)
            return child

        patched = patch.object(subprocess, "Popen", track)
        patched.start()
        self.addCleanup(patched.stop)
        self.addCleanup(self.reap)

    def reap(self):
        for child in reversed(self.children):
            if child.poll() is None:
                if os.getpgid(child.pid) == child.pid:
                    os.killpg(child.pid, signal.SIGKILL)
                else:
                    child.kill()
            child.wait(timeout=3)

    def http(self, method="GET", path="/health"):
        output = bytearray()
        request = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode()
        sock = SimpleNamespace(makefile=lambda *a: io.BytesIO(request), sendall=output.extend)
        ka.Health(sock, ("127.0.0.1", 1), SimpleNamespace(keeper=self.k))
        reply = http.client.HTTPResponse(SimpleNamespace(makefile=lambda *a: io.BytesIO(output)))
        reply.begin()
        return reply.status, reply.read()

    def hold_wait_lock(self):
        lock = (self.root / "wait.lock").open("a")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock

    def prepare_local_worker(self):
        # In-process worker tests stand in for a child of this test guard.
        (self.root / "heal.lock").touch()
        self.k.remember("guard", ka.process(os.getpid()))
        parent = patch.object(os, "getppid", return_value=os.getpid())
        parent.start()
        self.addCleanup(parent.stop)

    def test_cli_wait_and_heartbeat_boot_expiry(self):
        args = [str(SCRIPTS / "keepalive.py"), "wait", "--config", str(self.config), "--seconds", "0"]
        self.assertEqual(subprocess.check_output(args), b"RUNNING\n")
        beat = self.root / "watcher.lock"
        old = beat.stat().st_ino
        self.assertEqual(self.k.wait(0), "RUNNING")
        self.assertNotEqual(beat.stat().st_ino, old)
        self.assertEqual(self.k.heartbeat("watcher.lock", 60), "stale")  # between wait processes
        for boot, age in [("old", 0), (ka.BOOT, 61), (ka.BOOT, -3600)]:
            ka.atomic(beat, dict(boot_id=boot, time=time.time() - age))
            self.assertEqual(self.k.check()["watcher"], "stale")
            self.assertEqual(self.k.check()["action"], "WAKE_PARENT")
        self.assertEqual(subprocess.check_output(args + ["--release"]), b"DONE\n")
        self.assertFalse(beat.exists())
        self.k.stopped.touch()
        self.assertEqual(subprocess.check_output(args), b"DONE\n")
        self.assertFalse(beat.exists())

    def test_competing_wait_cannot_replace_or_release_owner_heartbeat(self):
        cmd = [sys.executable, str(SCRIPTS / "keepalive.py"), "wait", "--config", str(self.config)]
        owner = subprocess.Popen(cmd + ["--seconds", "60"])
        beat = self.root / "watcher.lock"
        for _ in range(200):
            if beat.exists():
                break
            time.sleep(.01)
        self.assertTrue(beat.exists())
        original = beat.read_bytes()
        self.assertEqual(self.k.check()["watcher"], "healthy")
        for extra in ([], ["--release"]):
            self.assertEqual(subprocess.check_output(cmd + ["--seconds", "0"] + extra, timeout=2), b"DONE\n")
            self.assertEqual(beat.read_bytes(), original)
        self.assertIsNone(owner.poll())
        owner.terminate()
        owner.wait(timeout=2)
        self.assertEqual(self.k.check()["watcher"], "stale")
        self.assertEqual(beat.read_bytes(), original)
        self.assertEqual(self.k.wait(0, release=True), "DONE")
        self.assertFalse(beat.exists())

    def test_legacy_and_new_heartbeat_require_an_active_owner(self):
        path = self.root / "watcher.lock"
        lock = self.hold_wait_lock()
        ka.atomic(path, dict(boot_id=ka.BOOT, time=time.time()))
        self.assertEqual(self.k.check()["watcher"], "healthy")
        lock.close()
        self.assertEqual(self.k.check()["watcher"], "stale")
        self.hold_wait_lock()
        self.k.beat("watcher.lock")
        before = ka.read(path)
        with patch.object(ka.time, "time", return_value=before["time"] + 53.438):
            self.assertEqual(self.k.check()["watcher"], "stale")
            self.k.beat("watcher.lock")
            self.assertEqual(self.k.check()["watcher"], "healthy")
        ka.atomic(path, dict(before, pid=99999999))
        self.assertEqual(self.k.check()["watcher"], "stale")
        self.assertEqual(json.loads(self.http()[1])["watcher"], "stale")

    def test_new_local_worker_clears_only_abandoned_legacy_heartbeat(self):
        self.prepare_local_worker()
        beat = self.root / "watcher.lock"
        lock = self.hold_wait_lock()
        ka.atomic(beat, dict(boot_id=ka.BOOT, time=time.time()))
        self.assertEqual(self.k.manage("ensure", local=True)["watcher"], "healthy")
        original = beat.read_bytes()
        self.k.clear_orphan()  # owner claimed it between stale observation and cleanup
        self.assertEqual(beat.read_bytes(), original)
        lock.close()
        self.assertEqual(json.loads(self.http()[1])["watcher"], "stale")
        self.assertTrue(beat.exists())
        self.assertEqual(self.k.manage("ensure", local=True)["watcher"], "stale")
        self.assertFalse(beat.exists())
        (self.root / "wait.lock").unlink()
        ka.atomic(beat, dict(boot_id=ka.BOOT, time=time.time()))
        self.assertEqual(self.k.manage("ensure", local=True)["watcher"], "stale")
        self.assertFalse(beat.exists())
        self.assertEqual(self.k.wait(0, release=True), "DONE")

    def test_four_foreground_rounds_release_after_46_minutes(self):
        now = [0]
        def advance(seconds):
            now[0] += seconds
        with patch.object(ka.time, "monotonic", lambda: now[0]), patch.object(ka.time, "sleep", advance):
            for _ in range(3):
                self.assertEqual(self.k.wait(720), "RUNNING")
                self.assertTrue((self.root / "watcher.lock").exists())
            self.assertEqual(self.k.wait(600, release=True), "DONE")
        self.assertEqual(now[0], 46 * 60)
        self.assertFalse((self.root / "watcher.lock").exists())

    def test_health_reloads_ttl_and_quiet_hours_without_healing(self):
        self.hold_wait_lock()
        beat = self.root / "watcher.lock"
        ka.atomic(beat, dict(boot_id=ka.BOOT, time=START - 90))
        with patch.object(ka.time, "time", return_value=START), \
                patch.object(ka.Keeper, "launch", side_effect=AssertionError), \
                patch.object(ka.Keeper, "kill", side_effect=AssertionError):
            self.assertEqual(json.loads(self.http()[1])["watcher"], "stale")
            self.configure(service=self.sleeper, watcher_ttl=90)
            self.assertEqual(json.loads(self.http()[1])["watcher"], "healthy")
            self.configure(service=self.sleeper, quiet_hours=["00:00", "06:55"], quiet_tz_offset=480)
            self.assertTrue(json.loads(self.http()[1])["maintenance"])
            self.configure(service=self.sleeper, watcher_ttl=90)
            self.assertFalse(json.loads(self.http()[1])["maintenance"])
            self.config.write_text("{")
            code, data = self.http()
            self.assertEqual((code, json.loads(data)), (503, {"ok": False}))
        self.assertTrue(beat.exists())

    def test_jobs_archive_but_service_survives_crash_and_done(self):
        jobs = self.root / "jobs"
        jobs.mkdir()
        jobdir = self.root / "one time job"
        jobdir.mkdir()
        (jobs / "job").write_text(f"{os.getpid()} {jobdir}")
        (jobs / "gone").write_text(f"99999999 {jobdir}")
        self.k.launch("service")
        self.children[-1].kill()
        self.children[-1].wait()
        self.assertEqual(self.k.wait(0), "RUNNING")
        self.assertTrue((self.root / "ended/gone").is_file())
        (jobdir / "DONE").touch()
        self.assertEqual(self.k.wait(0), "RUNNING")
        self.assertTrue((self.root / "service.json").exists())
        self.assertEqual({f.name for f in (self.root / "ended").iterdir()}, {"job", "gone"})
        self.k.c.pop("service")
        self.assertEqual(self.k.wait(0), "DONE")
        self.assertEqual(self.k.check()["action"], "NONE")

    def test_guard_relaunch_stale_and_dead_and_service_heal(self):
        self.hold_wait_lock()
        self.k.beat("watcher.lock")
        state = self.k.manage("ensure")
        self.assertEqual((state["guard"], state["action"]), ("healthy", "NONE"))
        first = self.k.live("guard")
        self.assertIsNotNone(first)
        self.k.manage("ensure")
        self.assertEqual(first, self.k.live("guard"))
        os.kill(first.pid, signal.SIGKILL)
        self.assertEqual(self.k.manage("ensure")["guard"], "healthy")
        second = self.k.live("guard")
        self.assertNotEqual(first, second)
        os.kill(second.pid, signal.SIGSTOP)
        ka.atomic(self.root / "guard.beat", dict(boot_id=ka.BOOT, time=0))
        self.assertEqual(self.k.guard_state(), "stale")
        self.assertEqual(self.k.manage("ensure")["guard"], "healthy")
        self.assertNotEqual(second, self.k.live("guard"))
        wrapper = self.k.live("service")
        os.kill(wrapper.pid, signal.SIGKILL)
        self.children[0].wait(timeout=2)
        self.assertEqual(self.k.manage("ensure")["wrapper"], "healthy")
        self.assertNotEqual(wrapper.pid, self.k.live("service").pid)
        self.k.manage("stop")

    def test_flocks_are_independent_and_not_inherited(self):
        self.prepare_local_worker()
        with (self.root / "guard.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with patch.object(ka, "ThreadingHTTPServer", side_effect=AssertionError):
                self.k.guard()  # second guard exits before binding
            self.k.manage("ensure", local=True)
            p = self.k.live("service")
            self.assertIsNotNone(p)
        targets = {os.readlink(f) for f in Path(f"/proc/{p.pid}/fd").iterdir()}
        for name in ("guard.lock", "heal.lock"):
            self.assertNotIn(str(self.root / name), targets)
            with (self.root / name).open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_local_cli_only_writes_for_live_parent_outside_maintenance(self):
        self.configure()
        (self.root / "jobs").mkdir()
        (self.root / "jobs" / "active").touch()
        cmd = [sys.executable, str(SCRIPTS / "keepalive.py"), "ensure", "--local",
               "--config", str(self.config)]
        self.k.remember("guard", ka.process(os.getpid()))
        # The lock might have been removed before the worker even started.
        before = set(self.root.iterdir())
        self.assertFalse(json.loads(subprocess.check_output(cmd, timeout=3))["maintenance"])
        self.assertEqual(set(self.root.iterdir()), before)
        (self.root / "heal.lock").touch()
        self.k.stopped.touch()
        before = set(self.root.iterdir())
        self.assertTrue(json.loads(subprocess.check_output(cmd, timeout=3))["maintenance"])
        self.assertEqual(set(self.root.iterdir()), before)
        self.k.stopped.unlink()
        result = json.loads(subprocess.check_output(cmd, timeout=3))
        self.assertFalse(result["maintenance"])
        self.assertEqual(ka.read(self.root / "last-check.json"), result)
        self.assertTrue((self.root / "audit.log").exists())

    def test_queued_local_worker_cannot_write_after_stop_or_guard_replacement(self):
        # The worker inherits this test guard's output pipe. We can wait for
        # the real CLI to exit even after its parent has been terminated.
        self.configure(tunnel=dict(argv=["unused"], log="unused"))
        (self.root / "jobs").mkdir()
        (self.root / "jobs" / "active").touch()
        cmd = [sys.executable, str(SCRIPTS / "keepalive.py"), "ensure", "--local",
               "--config", str(self.config)]
        parent = "import subprocess, sys; subprocess.run(sys.argv[1:])"

        def snapshot():
            return {p.name: (p.stat().st_mtime_ns, p.read_bytes())
                    for p in self.root.iterdir() if p.is_file()}

        for scenario in ("stop", "exit", "replacement", "cleanup"):
            with self.subTest(scenario=scenario):
                self.k.stopped.unlink(missing_ok=True)
                with (self.root / "heal.lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    guard = subprocess.Popen([sys.executable, "-c", parent, *cmd],
                                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    self.k.remember("guard", ka.process(guard.pid))
                    inode = os.fstat(lock.fileno()).st_ino
                    for _ in range(200):
                        lines = Path("/proc/locks").read_text().splitlines()
                        waiting = [ka.process(row.split()[5]) for row in lines
                                   if "-> FLOCK" in row and f":{inode} " in row]
                        if any(p and p.parent == guard.pid for p in waiting):
                            break
                        time.sleep(.01)
                    else:
                        self.fail("local worker did not queue on heal.lock")
                    if scenario == "stop":
                        self.k.stopped.touch()
                    self.assertTrue(self.k.kill("guard"))
                    if scenario == "replacement":
                        replacement = subprocess.Popen(self.sleeper)
                        self.k.remember("guard", ka.process(replacement.pid))
                    if scenario == "cleanup":
                        # The queued process still has the old lock inode open.
                        for name in ("guard.json", "heal.lock", "config.json"):
                            (self.root / name).unlink()
                    before = snapshot()
                out, err = guard.communicate(timeout=3)
                self.assertEqual(err, b"")
                self.assertEqual(json.loads(out)["maintenance"], scenario == "stop")
                self.assertEqual(snapshot(), before)

    def test_timeout_fixed_period_and_loopback(self):
        clock = [0]
        sleeps = []

        def sleep(delay):
            sleeps.append(delay)
            clock[0] += delay
            if len(sleeps) == 3:
                self.k.stopped.touch()

        def worker(args, **kwargs):
            self.assertTrue(kwargs["close_fds"])
            self.assertEqual(kwargs["timeout"], 9)
            clock[0] += 9
            if len(sleeps) < 2:
                raise subprocess.TimeoutExpired(args, 9)

        with patch.object(ka, "ThreadingHTTPServer") as httpd, patch.object(ka.subprocess, "run", worker), \
                patch.object(ka.time, "monotonic", lambda: clock[0]), patch.object(ka.time, "sleep", sleep):
            self.k.guard()
            httpd.assert_called_once_with(("127.0.0.1", 8765), ka.Health)
        self.assertEqual(sleeps, [3, 3, 3])
        events = [json.loads(line) for line in (self.root / "audit.log").read_text().splitlines()]
        self.assertEqual([(e["action"], e["state"], e["error"]) for e in events],
                         [("guard", "worker_error", "TimeoutExpired"), ("guard", "recovered", None)])

    def test_read_only_http_and_maintenance_stop_resume(self):
        self.hold_wait_lock()
        self.k.beat("watcher.lock")
        self.k.manage("ensure")
        self.assertEqual(self.http()[0], 200)
        for method, path in [("POST", "/health"), ("PUT", "/stop"), ("DELETE", "/"),
                             ("GET", "/stop"), ("GET", "/health?resume=1")]:
            self.assertGreaterEqual(self.http(method, path)[0], 400)
        self.assertFalse(self.k.stopped.exists())
        (self.root / "watcher.lock").unlink()
        with patch.object(self.k, "launch", side_effect=AssertionError), patch.object(self.k, "kill", side_effect=AssertionError):
            code, data = self.http()
            self.assertEqual(code, 503)
            self.assertEqual(json.loads(data)["watcher"], "missing")
            self.assertFalse((self.root / "watcher.lock").exists())
        self.assertTrue(self.k.manage("stop")["maintenance"])
        self.assertIsNone(self.k.live("guard"))
        self.assertIsNone(self.k.live("service"))
        with patch.object(ka.subprocess, "Popen", side_effect=AssertionError):
            self.assertEqual(self.k.manage("ensure")["action"], "NONE")
            self.assertEqual(self.k.wait(0), "DONE")
            self.k.guard()
            code, data = self.http()
            self.assertEqual(code, 503)
            self.assertTrue(json.loads(data)["maintenance"])
            with patch.object(wd, "request", return_value=(code, data)):
                self.assertEqual(wd.probe(dict(mode="http", probe_url="offline", timeout=1)), "maintenance")
        self.assertEqual(self.k.manage("resume")["action"], "WAKE_PARENT")
        self.assertIsNotNone(self.k.live("service"))
        self.k.manage("stop")

    def test_frpc_connection_and_restart_throttle(self):
        self.k.c["frpc"] = self.sleeper + ["client"]
        with patch.object(ka, "connections", return_value=[]):
            self.assertEqual(self.k.frpc(True), "starting")
            client = self.k.live("frpc")
            self.assertEqual(self.k.frpc(True), "starting")
            self.assertEqual(client, self.k.live("frpc"))
            (self.root / "frpc.retry").unlink()
            self.assertEqual(self.k.frpc(False), "failed")
            self.assertEqual(self.k.frpc(True), "starting")
            self.assertNotEqual(client, self.k.live("frpc"))
            self.k.frpc(True)
            self.assertEqual(len(self.children), 2)
        with patch.object(ka, "connections", return_value=[0]):
            self.assertEqual(self.k.frpc(True), "healthy")
        self.k.manage("stop")
        self.assertIsNone(self.k.live("frpc"))

    def test_ss_pid_port_sendq_and_unavailable(self):
        rows = [f'ESTAB 0 {q} a:15 b:{port} users:(("cli",pid={pid},fd=9)) timer:(on,1sec,{n})'
                for q, port, pid, n in [(1, 443, 123, 8), (1, 444, 12, 8), (0, 443, 12, 8), (1, 443, 12, 6)]]
        fake = SimpleNamespace(returncode=0, stdout="\n".join(rows), stderr="")
        with patch.object(ka.subprocess, "run", return_value=fake):
            self.assertEqual(list(ka.connections(12, 443)), [0, 6])
            fake.stderr = "permission denied"
            with self.assertRaises(OSError):
                list(ka.connections(12, 443))
        self.k.c["frpc"] = self.sleeper
        self.k.launch("frpc")
        with patch.dict(os.environ, PATH=""):
            self.assertEqual(self.k.frpc(True), "unknown")
            self.assertEqual(len(self.children), 1)

    def tunnel_fixture(self, delay=0):
        # This wrapper really replaces the leaf on exit, including after a recycle.
        wrapper_code = ("import subprocess, sys, time\n"
                        "while True:\n"
                        "    subprocess.run(sys.argv[1:])\n"
                        f"    time.sleep({delay})\n")
        self.k.c["service"] = [sys.executable, "-c", wrapper_code, *self.sleeper]
        self.log = self.root / "cli.log"
        self.k.c["tunnel"] = dict(argv=self.sleeper, log=str(self.log), min_age=0)
        self.configure(**self.k.c)
        self.wrapper = self.k.launch("service")
        self.assertIsNotNone(self.wrapper)
        for _ in range(100):
            self.leaf = ka.leaf(self.wrapper, self.sleeper)
            if self.leaf:
                break
            time.sleep(.01)
        self.assertIsNotNone(self.leaf)
        self.marker = f"Starting language server process with pid {self.leaf.pid}\n"
        self.failure = "Connection status: Failed before open\n"
        self.connected = "Connection status: Connected\n"
        self.silence = ("No inbound traffic from server for 1m0s; assuming dead tunnel and closing\n"
                        "Connection ended with error: inbound silence timeout\n"
                        "Reconnection attempt 4 failed. Retrying in 5.564066977s...\n")
        self.log.write_text(self.marker + self.failure * 4)

    def observe(self, seconds, sockets=(), *, pause=0, heal=True, deadline=None):
        # As in production each guard tick gets a new Python process and config.
        with patch.object(ka.time, "time", return_value=START + seconds + pause), \
                patch.object(ka.time, "monotonic", return_value=1000 + seconds), \
                patch.object(ka, "socket_samples", return_value=sockets):
            return ka.Keeper(self.config).tunnel(self.wrapper, heal, deadline)

    def test_three_vm_pauses_and_autonomous_reconnections(self):
        self.tunnel_fixture()
        self.log.write_text(self.marker + self.connected)
        self.assertEqual(self.observe(0), "healthy")
        paused = 0
        sockets = [("a:42", "b:443", 12)]
        with patch.object(ka, "terminate", side_effect=AssertionError):
            for i, gap in enumerate((53.438, 222.851, 376.555), 1):
                paused += gap
                t = 150 * i
                with self.log.open("a") as log:
                    log.write(self.silence)
                self.assertEqual(self.observe(t, sockets, pause=paused), "starting")
                self.assertEqual(ka.read(self.root / "tunnel.json")["failures"], 0)
                with self.log.open("a") as log:
                    log.write(self.connected)
                self.assertEqual(self.observe(t + 8, sockets, pause=paused), "healthy")
                self.assertNotIn("disconnected_since", ka.read(self.root / "tunnel.json"))
        records = [json.loads(line) for line in (self.root / "audit.log").read_text().splitlines()]
        self.assertEqual([e["vm_pause"] for e in records if e["action"] == "vm_resume"],
                         [53.438, 222.851, 376.555])
        self.assertEqual(ka.process(self.leaf.pid), self.leaf)

    def test_resume_grace_covers_an_old_failure_streak_and_resets_on_new_jump(self):
        self.tunnel_fixture()
        with patch.object(ka, "terminate", side_effect=AssertionError):
            self.assertEqual(self.observe(0), "starting")
            self.assertEqual(self.observe(89), "starting")
            self.assertEqual(self.observe(90, pause=53), "starting")
            self.assertEqual(self.observe(209, pause=53), "starting")
            self.assertEqual(self.observe(210, pause=53, heal=False), "wedged")
            self.assertEqual(self.observe(210, pause=276), "starting")
            self.assertEqual(self.observe(329, pause=276), "starting")
        with patch.object(ka, "terminate", return_value=True) as terminate:
            self.assertEqual(self.observe(330, pause=276), "restarting")
            self.assertEqual(terminate.call_args.kwargs["term_timeout"], 2)

    def test_grace_and_streaks_are_scoped_to_the_same_socket_and_connection(self):
        self.tunnel_fixture()
        self.log.write_text(self.marker + self.connected + self.silence)
        a, b = ("a:22", "b:443", 6), ("a:23", "b:443", 8)
        with patch.object(ka, "terminate", side_effect=AssertionError):
            for t in (0, 12, 24, 60, 89, 90, 91, 92):
                self.assertEqual(self.observe(t, [a]), "starting")
            self.assertEqual(ka.read(self.root / "tunnel.json")["streaks"], {"a:22->b:443": 1})
            self.assertEqual(self.observe(102, [b]), "starting")
            self.assertEqual(self.observe(114, [a]), "starting")
            self.assertEqual(self.observe(126, [a]), "starting")
            self.assertEqual(self.observe(138, [("a:22", "b:443", 5)]), "starting")
            self.assertEqual(self.observe(150, [a]), "starting")
            self.assertEqual(self.observe(162, [a]), "starting")
            with self.log.open("a") as log:
                log.write(self.connected + self.silence)
            self.assertEqual(self.observe(174, [a]), "starting")
            self.assertEqual(ka.read(self.root / "tunnel.json")["disconnected_since"], START + 174)
            self.assertEqual(self.observe(264, [a]), "starting")
            self.assertEqual(self.observe(276, [a]), "starting")
        with patch.object(ka, "terminate", return_value=True) as terminate:
            self.assertEqual(self.observe(288, [a]), "restarting")
            terminate.assert_called_once()
            self.assertEqual(terminate.call_args.args[0], self.leaf)

    def test_retrans_filter_ignores_unrelated_model_connection(self):
        self.tunnel_fixture()
        self.k.c["tunnel"].update(grace=1, retrans_samples=2, sample_interval=5)
        self.configure(**self.k.c)
        model = ("172.30.0.2:43024", "198.18.128.6:443", 12)
        tunnel = ("172.30.0.2:39002", "198.18.128.1:443", 7)
        self.log.write_text(self.marker + self.connected + self.silence +
                            "machine_generate.go:598] read tcp 172.30.0.2:43024->198.18.128.6:443: timeout\n")
        with patch.object(ka, "terminate", side_effect=AssertionError):
            self.assertEqual(self.observe(0, [model]), "starting")
            self.assertEqual(self.observe(5, [model]), "starting")
            self.assertEqual(ka.read(self.root / "tunnel.json")["max_retrans"], 0)
            with self.log.open("a") as log:
                log.write("mesh_routing.go:1048] read tcp 172.30.0.2:39002->198.18.128.1:443: closed\n")
            self.assertEqual(self.observe(10, [("a:2", "unrelated:443", 10)]), "starting")
            self.assertEqual(self.observe(15, [model, tunnel]), "starting")
            self.assertEqual(ka.read(self.root / "tunnel.json")["max_retrans"], 7)
        with patch.object(ka, "terminate", return_value=True):
            self.assertEqual(self.observe(20, [model, tunnel]), "restarting")

    def test_read_only_status_and_health_never_advance_counters_or_log(self):
        self.tunnel_fixture()
        self.log.write_text(self.marker + self.silence)
        self.k.c["tunnel"].update(grace=0, sample_interval=1)
        self.configure(**self.k.c)
        with patch.object(ka, "socket_samples", return_value=[("a:2", "b:443", 9)]), \
                patch.object(ka.time, "time", return_value=START) as wall, \
                patch.object(ka.time, "monotonic", return_value=1000) as mono, \
                patch.object(ka, "terminate", side_effect=AssertionError):
            self.assertEqual(self.k.tunnel(self.wrapper, True), "starting")
            def snapshot():
                return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.root.iterdir()}
            before = snapshot()
            for t in range(2, 12, 2):
                wall.return_value, mono.return_value = START + t, 1000 + t
                self.assertEqual(self.k.check()["tunnel"], "starting")
                code, body = self.http()
                self.assertEqual((code, json.loads(body)["tunnel"]), (503, "starting"))
            self.assertEqual(snapshot(), before)

    def test_wrapper_five_second_delay_returns_restarting_without_waiting(self):
        self.prepare_local_worker()
        self.tunnel_fixture(delay=5)
        self.k.c["tunnel"].update(grace=0)
        self.configure(**self.k.c)
        start = time.monotonic()
        with patch.object(ka, "socket_samples", return_value=[]):
            result = self.k.manage("ensure", local=True)
        self.assertEqual((result["tunnel"], result["ok"], result["action"]),
                         ("restarting", False, "WAKE_PARENT"))
        self.assertLess(time.monotonic() - start, 2)
        self.assertEqual(self.k.live("service"), self.wrapper)
        self.assertIsNone(ka.leaf(self.wrapper, self.sleeper))
        self.assertEqual(self.k.check()["tunnel"], "restarting")
        self.assertEqual(self.http()[0], 503)
        events = [json.loads(line) for line in (self.root / "audit.log").read_text().splitlines()]
        sent = [e for e in events if e["action"] == "signal"]
        self.assertEqual([(e["signal"], e["pid"]) for e in sent], [("SIGTERM", self.leaf.pid)])
        self.assertEqual(sent[0]["failures"], 4)
        for _ in range(130):
            new = ka.leaf(self.wrapper, self.sleeper)
            if new:
                break
            time.sleep(.05)
        self.assertIsNotNone(new)
        self.assertNotEqual(new.pid, self.leaf.pid)
        self.log.write_text(f"Starting language server process with pid {new.pid}\n" + self.connected)
        with patch.object(ka, "socket_samples", return_value=[]):
            self.assertEqual(self.k.tunnel(self.wrapper, True), "healthy")
        self.assertNotIn("since", ka.read(self.root / "tunnel.json"))

    def test_guard_budget_and_revalidation_before_signal(self):
        self.tunnel_fixture()
        self.k.c["tunnel"].update(grace=0, term_timeout=3)
        self.configure(**self.k.c)
        def reconnect(pid, port):
            with self.log.open("a") as log:
                log.write(self.connected)
            return []
        with patch.object(ka, "terminate", side_effect=AssertionError):
            self.assertEqual(self.observe(0, deadline=1003), "wedged")
            with patch.object(ka.time, "time", return_value=START + 12), \
                    patch.object(ka.time, "monotonic", return_value=1012), \
                    patch.object(ka, "socket_samples", reconnect):
                self.assertEqual(self.k.tunnel(self.wrapper, True), "starting")
            self.assertEqual(self.observe(24), "healthy")
        self.assertEqual(ka.process(self.leaf.pid), self.leaf)

    def test_pause_during_socket_sampling_aborts_recycle(self):
        self.tunnel_fixture()
        self.assertEqual(self.observe(0), "starting")
        with patch.object(ka.time, "time", return_value=START + 90) as wall, \
                patch.object(ka.time, "monotonic", return_value=1090), \
                patch.object(ka, "terminate", side_effect=AssertionError):
            def resume(pid, port):
                wall.return_value += 53
                return []
            with patch.object(ka, "socket_samples", resume):
                self.assertEqual(self.k.tunnel(self.wrapper, True), "starting")
            self.assertEqual(self.observe(102, pause=53), "starting")
            self.assertEqual(ka.read(self.root / "tunnel.json")["resumed"], 1102)

    def test_term_grace_before_kill_rechecks_identity(self):
        target = ka.Process(99999999, 33, 55, ["test"])
        sent, sleeps = [], []
        def send(fd, sig):
            sent.append((sig.name, len(sleeps)))
        with patch.object(ka.os, "pidfd_open", create=True, return_value=123), \
                patch.object(ka.os, "close") as close, \
                patch.object(ka.signal, "pidfd_send_signal", create=True, side_effect=send), \
                patch.object(ka, "process", return_value=target), \
                patch.object(ka.time, "sleep", side_effect=sleeps.append):
            self.assertFalse(ka.terminate(target, lambda: target, term_timeout=2))
            self.assertEqual(sent, [("SIGTERM", 0), ("SIGKILL", 40)])
            self.assertAlmostEqual(sum(sleeps), 2.5)
            close.assert_called_once_with(123)
            sent.clear()
            sleeps.clear()
            identities = iter([target, target._replace(start=56)])
            self.assertFalse(ka.terminate(target, lambda: next(identities), term_timeout=2))
            self.assertEqual(sent, [("SIGTERM", 0)])

    def test_grace_resets_for_other_boot_pid_start_unknown_or_damaged_state(self):
        self.tunnel_fixture()
        path = self.root / "tunnel.json"
        with patch.object(ka, "terminate", side_effect=AssertionError):
            self.assertEqual(self.observe(0), "starting")
            old = ka.read(path)
            for changed in (dict(boot_id="old"), dict(pid=1), dict(start=0), dict(streaks="bad"),
                            dict(since="bad"), dict(offset=None)):
                ka.atomic(path, dict(old, **changed))
                with self.subTest(changed=changed):
                    self.assertEqual(self.observe(100), "starting")
                    self.assertEqual(ka.read(path)["since"], 1100)
            path.write_text("{")
            self.assertEqual(self.observe(200), "starting")
            with patch.object(ka, "socket_samples", side_effect=OSError("private-path")):
                self.assertEqual(self.k.tunnel(self.wrapper, True), "unknown")
            self.assertEqual(self.observe(300), "starting")
            self.assertNotIn("private-path", (self.root / "audit.log").read_text())

    def test_vm_pause_breaks_streak_even_with_short_custom_protection(self):
        self.tunnel_fixture()
        self.k.c["tunnel"].update(grace=0, vm_resume_grace=15, vm_pause_threshold=3)
        self.configure(**self.k.c)
        self.log.write_text(self.marker + self.silence)
        stuck = [("a:1", "b:443", 10)]
        with patch.object(ka, "terminate", side_effect=AssertionError):
            self.assertEqual(self.observe(0, stuck), "starting")
            self.assertEqual(self.observe(12, stuck), "starting")
            self.assertEqual(self.observe(24, stuck, pause=4), "starting")
            self.assertEqual(self.observe(38, stuck, pause=4), "starting")
            self.assertEqual(self.observe(39, stuck, pause=4), "starting")
            self.assertEqual(self.observe(51, stuck, pause=4), "starting")
            self.assertEqual(self.observe(99, stuck, pause=4), "starting")  # missing polls break continuity
            self.assertEqual(ka.read(self.root / "tunnel.json")["streaks"], {"a:1->b:443": 1})

    def test_audit_deduplicates_polls_rotates_and_does_not_follow_symlinks(self):
        self.prepare_local_worker()
        self.tunnel_fixture()
        self.log.write_text(self.marker + self.connected + "private contents\n")
        log = self.root / "audit.log"
        with patch.object(ka, "socket_samples", return_value=[]):
            self.k.manage("ensure", local=True)
            original = log.read_bytes()
            for _ in range(4):
                ka.Keeper(self.config).manage("ensure", local=True)
            self.assertEqual(log.read_bytes(), original)
            self.assertNotIn(b"private contents", original)
            self.assertNotIn(b"import time", original)
            self.log.write_text(self.marker + self.silence)
            self.k.manage("ensure", local=True)
        records = [json.loads(line) for line in log.read_text().splitlines()]
        loss = next(e for e in records if e["action"] == "tunnel" and e["state"] == "starting")
        self.assertIsNotNone(loss["disconnected_since"])
        self.assertEqual((loss["pid"], loss["failures"], loss["max_retrans"]), (self.leaf.pid, 0, 0))
        for name in ("tunnel.json", "last-check.json", "audit.log"):
            self.assertEqual((self.root / name).stat().st_mode & 0o777, 0o600)
        for n in range(12):
            ka.audit(self.root, "check", limit=400, state="test", number=n)
        paths = {log, self.root / "audit.log.1"}
        self.assertEqual(set(self.root.glob("audit.log*")), paths)
        for path in paths:
            self.assertLessEqual(path.stat().st_size, 400)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(log.read_text().splitlines()[-1])["number"], 11)
        log.unlink()
        log.symlink_to(self.config)
        before = self.config.read_bytes()
        ka.audit(self.root, "check", state="test")
        self.assertEqual(self.config.read_bytes(), before)

    def test_current_pid_interval_and_retransmission(self):
        self.tunnel_fixture()
        other = self.marker.replace(f"{self.leaf.pid}\n", f"{self.leaf.pid}0\n")
        with patch.object(ka, "socket_samples", return_value=[("a:15", "b:443", 7)]):
            os.utime(self.log, (1, 1))
            self.assertEqual(self.k.tunnel(self.wrapper, True), "unknown")
            for text, expected in [
                    (other + self.failure * 5, "unknown"),
                    (self.marker + self.failure * 4 + other + self.connected, "unknown"),
                    (other + self.failure * 5 + self.marker, "starting"),
                    (self.marker + self.failure * 4 + self.marker + self.connected, "healthy"),
                    (self.marker + self.failure * 4 + self.connected, "healthy"),
                    (self.marker + self.connected + ("noise line\n" * 120000), "healthy"),
                    (self.marker + self.connected + "No inbound traffic from server\n", "starting")]:
                with self.subTest(text=text[:180]):
                    self.log.write_text(text)
                    self.assertEqual(self.k.tunnel(self.wrapper, False), expected)
        self.assertEqual(ka.process(self.leaf.pid), self.leaf)

    def test_recycle_only_after_confirmation_and_grace(self):
        self.tunnel_fixture()
        with patch.dict(os.environ, PATH=""):
            self.assertEqual(self.k.tunnel(self.wrapper, True), "unknown")
        self.k.c["tunnel"]["min_age"] = 90
        self.assertEqual(self.k.tunnel(self.wrapper, True), "starting")
        self.k.c["tunnel"]["min_age"] = 0
        self.k.c["tunnel"]["grace"] = 0
        with patch.object(ka, "socket_samples", return_value=[]):
            self.assertEqual(self.k.tunnel(self.wrapper, False), "wedged")
            with patch.object(ka, "terminate", return_value=False):
                self.assertEqual(self.k.tunnel(self.wrapper, True), "failed")
            self.assertEqual(ka.process(self.leaf.pid), self.leaf)
            self.assertEqual(self.k.tunnel(self.wrapper, True), "restarting")
        self.assertEqual(ka.process(self.wrapper.pid), self.wrapper)
        self.assertIsNone(ka.process(self.leaf.pid))
        for _ in range(100):
            new = ka.leaf(self.wrapper, self.sleeper)
            if new:
                break
            time.sleep(.01)
        self.assertIsNotNone(new)
        self.assertNotEqual(new.pid, self.leaf.pid)

    def test_ambiguous_outside_tree_uid_and_start_time_are_safe(self):
        self.tunnel_fixture()
        stranger = subprocess.Popen(self.sleeper, **ka.DETACHED)
        with patch.object(ka, "socket_samples", return_value=[]), patch.object(ka, "terminate", side_effect=AssertionError):
            self.assertEqual(self.k.tunnel(self.wrapper, True), "unknown")
            self.assertEqual(ka.process(self.leaf.pid), self.leaf)
            self.assertIsNone(stranger.poll())
            stranger.terminate()
            stranger.wait()
            wrong_parent = self.wrapper._replace(start=self.wrapper.start + 1)
            self.assertEqual(self.k.tunnel(wrong_parent, True), "missing")
            unrelated = subprocess.Popen(self.sleeper + ["unrelated"], **ka.DETACHED)
            self.assertIsNone(ka.leaf(ka.process(unrelated.pid), self.sleeper))
            self.assertEqual(self.k.tunnel(ka.process(unrelated.pid), True), "missing")
            other_uid = os.getuid() + 1
            with patch.object(ka.os, "getuid", return_value=other_uid):
                self.assertEqual(self.k.tunnel(self.wrapper, True), "missing")
        for changed in (self.leaf._replace(argv=["other"]), self.leaf._replace(start=0)):
            self.assertFalse(ka.terminate(self.leaf, lambda: changed))
        self.assertEqual(ka.process(self.leaf.pid), self.leaf)
        self.assertEqual(self.k.tunnel(None, True), "missing")
        self.k.c.pop("tunnel")
        self.assertEqual(self.k.tunnel(None, True), "disabled")

    def test_quiet_hours_pauses_wait_and_check(self):
        self.k.c["service"] = self.sleeper
        self.k.c["quiet_hours"] = ["00:00", "06:55"]
        self.k.c["quiet_tz_offset"] = 480
        # 2026-12-15 00:00:00 +08:00 == 2026-12-14 16:00:00 UTC
        t_0000 = 1797264000
        t_2359 = t_0000 - 60
        t_0654 = t_0000 + 6 * 3600 + 54 * 60
        t_0655 = t_0000 + 6 * 3600 + 55 * 60
        self.assertFalse(self.k.in_quiet_hours(t_2359))
        self.assertTrue(self.k.in_quiet_hours(t_0000))
        self.assertTrue(self.k.in_quiet_hours(t_0654))
        self.assertFalse(self.k.in_quiet_hours(t_0655))

        # Cross-midnight window 23:30 - 07:00
        self.k.c["quiet_hours"] = ["23:30", "07:00"]
        self.assertFalse(self.k.in_quiet_hours(t_0000 - 31 * 60))
        self.assertTrue(self.k.in_quiet_hours(t_0000 - 30 * 60))
        self.assertTrue(self.k.in_quiet_hours(t_0000 + 3600))
        self.assertFalse(self.k.in_quiet_hours(t_0000 + 7 * 3600))

        # During quiet hours: wait returns DONE & unlinks watcher.lock; check returns maintenance=True, action=NONE
        self.k.c["quiet_hours"] = ["00:00", "06:55"]
        self.k.beat("watcher.lock")
        with patch.object(ka.time, "time", return_value=t_0000 + 60):
            self.assertEqual(self.k.wait(10), "DONE")
            self.assertFalse((self.root / "watcher.lock").exists())
            state = self.k.check(heal=True)
            self.assertTrue(state["maintenance"])
            self.assertEqual(state["action"], "NONE")


if __name__ == "__main__":
    unittest.main()
