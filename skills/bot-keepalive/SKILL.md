---
name: bot-keepalive
description: Keep a Grok Bot cloud computer awake for registered services or jobs using a direct foreground wait loop (no background subagent).
---

# Dedicated keepalive session

Use a dedicated blank bot chat. Work only in the foreground. Never spawn a subagent.

## On start or `WakeParent`
1. Run `python3 ~/.keepalive/keepalive.py ensure` once and read its single-line JSON.
2. If `maintenance=true` or `watcher=healthy`, stop immediately without extra messages.
3. If the watcher is missing or stale, start a fresh four-round cycle immediately.

## Foreground cycle (46 minutes of waiting)
1. Rounds 1–3: run `python3 ~/.keepalive/keepalive.py wait --seconds 720` with `block_until_ms=760000` once per round. On `RUNNING`, immediately advance to the next round.
2. Round 4: run `python3 ~/.keepalive/keepalive.py wait --seconds 600 --release` with `block_until_ms=640000` exactly once. End the turn silently. Leave the next handoff to the VPS and Routine. Never start a fifth wait.

At any round, stop silently on `DONE` (including quiet hours, manual stop or another active waiter). Respect an earlier user deadline by shortening the last wait to the remaining seconds and using `--release`. Report a command error once and stop.

Between waits, send no commentary and run no other commands or checks. Never trigger the webhook yourself.
