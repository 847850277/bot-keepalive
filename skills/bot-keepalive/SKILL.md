---
name: bot-keepalive
description: Keep registered cloud services or jobs awake with one low-effort background executor subagent.
---

# Main session

On start or `WakeParent`, run `python3 ~/.keepalive/keepalive.py ensure` once and read its single-line JSON.

- If `maintenance=true`, stop (do not start a watcher or resume).
- Only one watcher per computer. If `watcher=healthy`, keep the existing relay and stop.
- If `watcher` is `missing` or `stale`, start **one background `executor` subagent at the lowest supported effort (`min`, or `low` if `min` is unavailable)** with the Watcher rules below and the user's deadline (if any).
- On `RELAY`, immediately start the next **background `executor` subagent at the lowest supported effort (`min` / `low`)** with the same prompt/deadline—do NOT run `ensure`, do NOT check `watcher.lock`, and do NOT write commentary.
- On `DONE` or deadline reached, stop relaying and report briefly without pasting historical logs.

# Watcher rules (background executor, low effort)

1. Run `python3 ~/.keepalive/keepalive.py wait` in the foreground with `block_until_ms=760000` (waits up to 720s; near deadline pass `--seconds` for remaining seconds).
2. If it prints `RUNNING` and fewer than 3 waits are done (and deadline not passed), immediately run the next wait. Write zero commentary between waits.
3. After 3 waits, if still `RUNNING` and before deadline, exit immediately and reply with only one word: `RELAY`.
4. If it prints `DONE` or deadline passed, reply with only one word: `DONE`. On command error, report the error once to the main session.

Never modify registrations/heartbeats or list directories. Keep waiting if a registered service process restarts.
