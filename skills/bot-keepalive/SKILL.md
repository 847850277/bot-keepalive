---
name: bot-keepalive
description: Keep a Grok Bot cloud computer awake for registered services or jobs using a direct foreground wait loop (no background subagent).
---

# Dedicated keepalive session (foreground loop, no subagent)

Use a dedicated blank keepalive bot/chat. **Never spawn a background subagent** (active background subagents trigger periodic 10-minute platform parent wake-ups).

## On start or `WakeParent`
1. Run `python3 ~/.keepalive/keepalive.py ensure` once and read its single-line JSON.
2. If `maintenance=true` or `watcher=healthy`, stop immediately without extra messages.
3. Otherwise enter the Foreground Wait Loop below right away.

## Foreground wait loop
1. Run `python3 ~/.keepalive/keepalive.py wait` in the foreground with `block_until_ms=760000` (waits up to 720s; near a user deadline pass `--seconds` for remaining seconds).
2. If it prints `RUNNING` and no deadline has passed, immediately run the next `wait`.
   - Do **not** write commentary between waits.
   - Do **not** run `ensure`, `ps`, `sleep`, `CheckSubagent`, or directory listings between waits.
3. If it prints `DONE` (including `quiet_hours` or manual `stop`) or the deadline is reached, stop cleanly. On command error, report the error once and stop.
