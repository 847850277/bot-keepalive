#!/usr/bin/env python3
"""Run one watchdog tick on the frps VPS."""
import argparse, json, re, time
import fcntl, os, stat, tempfile
import http.client
from pathlib import Path
import socket
import urllib.request
from urllib.parse import urlsplit

LIMITS = dict(fail_threshold=3, recovery_threshold=3, cooldown=900,
              max_attempts=5, budget=6, half_open=0, timeout=5)
DEFAULT_RETRY_BACKOFF = [120, 300, 900, 1800]
EMPTY = dict(fail=0, success=0, attempts=0, last=0, history=[], auth=False, paused=False)
LOG_LIMIT = 64 * 1024
POST_TIMEOUT = 8  # Leave room for the default 5s probe within the service's 15s timeout.

# Only these transports. Never follow redirects or discard a maintenance 503 body.
HTTP = urllib.request.OpenerDirector()
HTTP.add_handler(urllib.request.HTTPHandler())
HTTP.add_handler(urllib.request.HTTPSHandler())

class InvalidConfig(ValueError):
    """Report a validation failure without printing configuration values."""

def request(url, timeout, key=None):
    req = urllib.request.Request(url)
    if key:
        req.add_unredirected_header("Authorization", "Bearer " + key)
        req.add_header("Content-Type", "application/json")
        req.data = b'{"source":"frps-watchdog"}'
    with HTTP.open(req, timeout=timeout) as response:
        return response.code, b"" if key else response.read(4097)

def probe(c):
    try:
        if c["mode"] == "ssh":
            address = (c.get("host", "127.0.0.1"), c["port"])
            with socket.create_connection(address, c["timeout"]) as s, s.makefile("rb") as stream:
                banner = stream.readline(256)
                return "up" if re.fullmatch(rb"SSH-(2\.0|1\.99)-[!-~]+( [ -~]*)?\r?\n", banner) else "down"
        code, data = request(c["probe_url"], c["timeout"])
        body = json.loads(data) if len(data) <= 4096 else None
        if isinstance(body, dict) and code in (200, 503):
            if body.get("maintenance") is True:
                return "maintenance"
            if (code == 200 and body.get("ok") is True and body.get("maintenance") is False
                    and body.get("guard") == body.get("watcher") == "healthy"
                    and all(body.get(k) in ("healthy", "disabled") for k in ("wrapper", "frpc", "tunnel"))):
                return "up"
    except (OSError, ValueError, http.client.HTTPException, RecursionError):
        pass
    return "down"

def read_state(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return EMPTY.copy()
    with os.fdopen(fd) as f:
        info = os.fstat(fd)
        if info.st_mode != stat.S_IFREG | 0o600 or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError("state requires a private 0600 file")
        s = json.load(f)
    if (not isinstance(s, dict) or s.keys() != EMPTY.keys()
            or any(type(s[k]) is not type(v) for k, v in EMPTY.items())
            or any(type(n) is not int or not 0 <= n < 2**63
                   for n in [s["fail"], s["success"], s["attempts"], s["last"], *s["history"]])
            or s["history"] != sorted(s["history"]) or s["fail"] and s["success"]
            or s["history"] and s["history"][-1] != s["last"]):
        raise ValueError("invalid state")
    return s

def decide(c, s, result, now):
    s["history"] = [t for t in s["history"] if t > now - 86400]
    if result == "maintenance":
        s["paused"] = True
        return "paused"
    if result == "up":
        s["fail"] = 0
        if s["success"] < c["recovery_threshold"]:
            s["success"] += 1
        if s["success"] >= c["recovery_threshold"]:
            s["attempts"] = 0
        return "up"
    s.update(success=0, fail=s["fail"] + 1)
    if s["fail"] < c["fail_threshold"]:
        return "debounce"
    elapsed = now - s["last"]
    can_retry = c["half_open"] and elapsed >= c["half_open"]
    if s["auth"] or (s["attempts"] >= c["max_attempts"] and not can_retry):
        return "breaker"
    # Count reservations since the last confirmed recovery, including timeouts.
    # New incidents and half-open probes keep the normal cooldown.
    cooldown = c["cooldown"]
    if 0 < s["attempts"] < c["max_attempts"]:
        if "retry_cooldown" in c and "retry_backoff" not in c:
            cooldown = min(cooldown, c["retry_cooldown"])  # Legacy fixed interval.
        else:
            steps = c.get("retry_backoff", DEFAULT_RETRY_BACKOFF)
            cooldown = steps[min(s["attempts"], len(steps)) - 1]
    if (s["last"] or s["history"]) and elapsed < cooldown:
        return "cooldown"
    if len(s["history"]) >= c["budget"]:
        return "budget"
    s.update(last=now, attempts=s["attempts"] + 1)
    s["history"].append(now)
    return "post"

def tick(c, path, directory, mode):
    s = read_state(path)

    def save():
        tmp = tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False)
        try:
            with tmp:
                json.dump(s, tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        except BaseException:
            Path(tmp.name).unlink(missing_ok=True)
            raise
        os.fsync(directory)

    if mode in ("pause", "resume", "reset"):
        s.update(fail=0, success=0)
        s.update(dict(auth=False, attempts=0) if mode == "reset" else dict(paused=mode == "pause"))
        save()
        return mode
    if s["paused"]:
        return "paused"
    previous = s.copy()
    result = decide(c, s, probe(c), int(time.time()))
    if mode == "dry-run":
        return "dry-run " + result
    if result == "up" and s == previous:
        return result
    save()  # Reserve the attempt durably before POST, including on timeout or crash.
    if result != "post":
        return result
    try:
        code, _ = request(c["webhook_url"], POST_TIMEOUT, c["key"])
    except (OSError, ValueError, http.client.HTTPException):
        return "network-error"
    if code in (401, 403):
        s["auth"] = True
        save()
    return f"HTTP {code}"

def log_result(root, result):
    """Called under the state directory lock. Never log arbitrary response text."""
    if not re.fullmatch(r"debounce|cooldown|breaker|budget|paused|pause|resume|reset|network-error|HTTP [0-9]{3}", result):
        return
    line = (time.strftime("%Y-%m-%dT%H:%M:%S%z ") + result + "\n").encode("ascii")
    path = root / "watchdog.log"
    try:
        info = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if (info.st_mode != stat.S_IFREG | 0o600 or info.st_uid != os.getuid()
                or info.st_nlink != 1):
            raise ValueError("log requires a private 0600 file")
        if info.st_size + len(line) > LOG_LIMIT:
            path.replace(root / "watchdog.log.1")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "ab") as f:
        f.write(line)


def run(config, mode=None, *, log=False):
    with config.open() as f:
        info = os.fstat(f.fileno())
        if info.st_mode != stat.S_IFREG | 0o600 or info.st_uid != os.getuid():
            raise ValueError("config requires 0600")
        c = {**LIMITS, "mode": "http", **json.load(f)}
    hook = urlsplit(c["webhook_url"])
    steps = c.get("retry_backoff", DEFAULT_RETRY_BACKOFF)
    if (any(type(c[k]) is not int or c[k] < int(k != "half_open") for k in LIMITS)
            or not isinstance(steps, list) or not steps
            or any(type(n) is not int or n < 1 for n in steps)
            or "retry_cooldown" in c and (type(c["retry_cooldown"]) is not int or c["retry_cooldown"] < 1)
            or not re.fullmatch(r"[!-~]+", c["key"]) or hook.scheme != "https" or not hook.hostname
            or c["mode"] not in ("http", "ssh")
            or c["mode"] == "ssh" and not (type(c["port"]) is int and 0 < c["port"] < 65536)
            or c["mode"] == "http" and urlsplit(c["probe_url"]).scheme not in ("http", "https")):
        raise InvalidConfig("invalid config")
    root = Path(c.get("state_dir", "~/.local/state/bot-keepalive")).expanduser()
    path = root / "state.json"
    if mode == "dry-run":
        return tick(c, path, None, mode)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("state directory requires 0700")
        fcntl.flock(fd, fcntl.LOCK_EX)
        result = tick(c, path, fd, mode)
        if log:
            log_result(root, result)
        return result
    finally:
        os.close(fd)

if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--log", action="store_true", help="log non-up results in the state directory")
    group = parser.add_mutually_exclusive_group()
    for option in ("dry-run", "pause", "resume", "reset"):
        group.add_argument("--" + option, action="store_const", dest="mode", const=option)
    args = parser.parse_args()
    try:
        print(run(args.config, args.mode, log=args.log))
    except InvalidConfig:
        parser.exit(1, "Watchdog stopped (invalid config).\n")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        parser.exit(1, "Watchdog stopped. Check configuration, permissions and state JSON.\n")
