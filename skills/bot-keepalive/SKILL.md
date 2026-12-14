---
name: bot-keepalive
description: Use this when a long-running job (experiment, training run, batch script) has to keep running on a Grok Bot's cloud computer, which is suspended whenever no bot turn is active. One low-effort watcher subagent keeps the whole computer awake until every registered job finishes.
---

# Keep a Grok Bot's cloud computer awake during long jobs

## Why
When no bot is working, Grok Bot suspends the whole cloud computer. Everything on it freezes,
including processes started with `nohup` or in `tmux`. `uptime` does not reset, but a process's
elapsed time falls behind the wall clock. A routine can't keep it awake, because routines run at
most every 5 minutes and the computer still freezes between runs.

What does work: the computer stays awake while a bot turn is blocked on a foreground Shell
command. So one background executor sits in back-to-back Shell waits until the work is done.

**50-minute limit:** the platform stops any background subagent after 50 minutes, with the
notice "A background task was stopped after 50 minutes so it would not hang." So the watcher runs
as a relay: each leg does at most 3 waits (about 39 minutes), exits cleanly, and the main session
starts the next leg.

**Cost:** the watcher uses quota for as long as it runs, and every relay leg wakes the main
session once. Only use it for jobs that really have to run continuously. A job that can resume
from a checkpoint may be fine just running slower. For jobs expected to run longer than 2 hours,
prefer scheduled routines or remote compute (section 5).

## 1. Start each job detached and register it
Start the job so it survives the bot's turn ending, then register it in one shared folder:

```bash
mkdir -p ~/.keepalive/jobs ~/.keepalive/ended
cd /path/to/job
setsid nohup bash -c '<your command> && touch DONE || touch FAILED' > run.log 2>&1 < /dev/null &
echo "$! $(pwd)" > ~/.keepalive/jobs/<job-name>
```

Each registry file holds `<PID> <job dir>`. A job counts as finished once `DONE` exists in its
folder or its PID is gone. For always-on services with a restart script (e.g. `start.sh`), verify
`/proc/$pid/cmdline` rather than relying on `kill -0 "$pid"` alone, so post-reboot PID reuse cannot
trick the script into thinking a dead service is already running.

## 2. Make the job suspension-safe and reboot-safe
- Measure timeouts in run time, not wall-clock time. A monotonic clock or the process's own CPU
  time works. Otherwise a long freeze looks like a hang and kills the job.
- Checkpoint regularly so a crash, freeze, or VM rebuild costs little.
- Cap or rotate log files (e.g. rotate above 10 MB) so long-running jobs never fill the disk.

## 3. Run one watcher for the whole computer
All of a user's bots share the same cloud computer, so one watcher covers every job on it.
Before starting one, check `~/.keepalive/watcher.lock`:
- A watcher is alive **only** if `~/.keepalive/watcher.lock` exists, its recorded `boot_id` matches
  `/proc/sys/kernel/random/boot_id`, and its timestamp is within the last **3 minutes (180s)**
  (for a legacy 0-byte lock file, confirm its `mtime` advances within 7 seconds).
- If alive: register the new job and stop there. The running watcher picks it up.
- If missing, from a previous `boot_id` (VM reboot/recreate), or older than 180s: delete the stale
  lock and start a new watcher.

Otherwise, start a background executor subagent at low effort. Tell it the hard deadline (an
absolute time), that it only reads and never modifies anything, and to repeat this loop **at
most 3 times**:

1. Run one foreground Shell command with `block_until_ms` set to `760000` (the per-call limit is
   13 minutes). The command writes `<boot_id> <unix_ts>` into the lock (immune to snapshot-restore
   `mtime` spoofing after VM reboots), polls every 5 seconds, and returns early once nothing is
   running:
   ```bash
   BOOT_ID=$(cat /proc/sys/kernel/random/boot_id)
   alive() { for f in ~/.keepalive/jobs/*; do [ -e "$f" ] || continue; read pid dir < "$f"
     if [ -f "$dir/DONE" ] || ! kill -0 "$pid" 2>/dev/null; then mv "$f" ~/.keepalive/ended/; else echo 1; fi
   done; }
   for i in $(seq 1 144); do printf '%s %s\n' "$BOOT_ID" "$(date +%s)" > ~/.keepalive/watcher.lock; [ -z "$(alive)" ] && break; sleep 5; done
   date; ls ~/.keepalive/jobs ~/.keepalive/ended
   ```
2. If jobs are still running, the deadline hasn't passed, and fewer than 3 waits are done,
   start the next wait right away. Don't pause between waits or write commentary, since every
   token costs quota.
3. After 3 waits, exit **without** deleting the lock and reply with one line: `RELAY` plus the
   registry files still running.
4. When no jobs are left or the deadline passes, delete `~/.keepalive/watcher.lock` and report on
   each job: whether it finished (`DONE`), disappeared, or was still running at the deadline,
   plus its end time and the last few lines of its `run.log`.

**Relay in the main session:** when a leg replies `RELAY`, start the next leg at once with the
same prompt and deadline. The work is finished only when a leg sends the final report.

**Keep the main session lean (prevent context snowball):** every 39-minute relay wakes the main
session (~37 times/day) after prompt cache TTL has expired, so each wake-up is a cold prefill of
the entire main chat history. For multi-day 7×24 services, use a **dedicated relay-only main
session** (don't debug or paste logs in it) and **rotate to a fresh empty session every 1–2 days**
(re-creating the self-heal Routine in the new session so `WakeParent` points to it).

## 4. Report progress separately
For progress updates, use a separate hourly routine. The watcher stays silent until it exits.
Once a watcher is running, drop any frequent "wake-up" routines, since they only add cost.

## 5. Remote kernels and quota resets: use routines, not a watcher
Jobs on remote compute (a Kaggle or Colab kernel) keep running while the cloud computer sleeps,
so they need no watcher.
- After submitting, create a **one-off routine** at the expected finish time that checks the
  status. If it's done, it fetches the results, reports, and deletes the fallback routine.
- Also create an **hourly fallback routine** that checks the status and deletes itself once the
  job completes, errors, or runs past an agreed maximum time (reporting each case).
- A small status helper keeps routines cheap. For example, a script that prints one line of JSON
  with a `bucket` of COMPLETE, RUNNING, QUEUED, ERROR or OTHER and exits 0 (complete),
  1 (running or queued), 2 (error) or 3 (other or CLI failure).
- If you do watch a remote kernel from the computer for a while, give the guard script the same
  relay rule: after `MAX_ROUNDS` rounds (default 3) it exits with code 7 (HANDOFF, the same as
  `RELAY`), keeping its round count in a file in the output folder and resetting it on handoff or
  a final state. A single-check mode (for example `ROUND_SECS=0`) that doesn't count rounds is
  what the routines call.
- Waiting for a quota reset (such as a weekly GPU quota) works the same way: a one-off routine at
  the reset time starts the next step.

## 6. Reboot, relay-drop & dead-tunnel self-healing (0-Token Plan A vs. Scheduled Routine)
`bot-keepalive` prevents 5-minute idle **suspension**, but cannot prevent platform **VM reboots /
recreates** (runtime rollouts, host maintenance), dropped relay legs, or **half-open blackholed TCP
connections** that wedge a long-lived tunnel's HTTP/2 pool while the process itself stays alive.

### 6A. Recommended (0-Token Steady State): Local Guard + External `frps` Watchdog → Webhook Routine
Scheduled Routines burn quota even when healthy (every 15 min = 96 fresh bot runs/day ≈ 2.3M–3.1M
tokens/day, often **more than the watcher itself**). If you have an external VPS running `frps`,
eliminate scheduled polling completely:

```text
[Inside Grok Bot Cloud VM]                        [External frps VPS (0 tokens)]
  ├── Business service (e.g. agy wrapper)
  ├── frpc (connects to external frps)   <======>   frps + frps-webhook-watchdog.sh (1-min cron)
  └── local-guard.sh (60s loop, 0 tokens)                 │
       └─ check-and-heal.sh --local-only                  │ (only when frp stays down >= 3 min)
          • Layer 1a: restart dead wrapper                ▼ HTTP POST (debounce + cooldown + breaker)
          • Layer 1b: restart dead frpc          [xAI / Grok Bot Platform Webhook URL]
          • Layer 2:  recycle wedged leaf PID             │ unfreezes / boots VM
                                                          ▼
                                                 [Webhook-triggered Routine]
                                                   └─ check-and-heal.sh (full mode)
                                                      └─ WakeParent -> main session resumes watcher
```

1. **Make `START_SCRIPT` start 3 things idempotently** (detached with `setsid nohup`):
   - Your service wrapper (registered in `~/.keepalive/jobs/<job-name>`)
   - `frpc` (connecting to your external `frps`)
   - `scripts/local-guard.sh` (0-token 60s local loop running `check-and-heal.sh --local-only`;
     protected by `flock` so duplicate starts are no-ops)
2. **Create a Webhook-triggered Routine in your relay main session** (no timer schedule):
   - Instruct the bot: *"Create a routine named `keepalive-webhook-heal` with a **Webhook trigger**
     (no schedule). On trigger, run `check-and-heal.sh` with my env vars; if `"action":"NONE"`
     (exit 0), exit silently; if `"action":"WAKE_PARENT"` (exit 1), call `WakeParent` with the
     JSON output so this main session immediately resumes the `bot-keepalive` relay."*
   - Copy the **Webhook URL** and **Key / Signing Secret** from the Grok desktop app (shown once).
3. **Run `scripts/frps-webhook-watchdog.sh` on your external `frps` VPS** (1-min cron):
   - Put credentials in a `chmod 600` config file (e.g. `/etc/grok-watchdog.env`) with `WEBHOOK_URL`,
     `WEBHOOK_SECRET` (auto-detects Bearer token vs. `whsec_` Standard Webhooks HMAC), and
     `PROBE_MODE` (`tcp`, `ssh`, `http`, or `frps_api`).
   - Built-in safeguards: **debounce** (default 3 consecutive fails), **cooldown** (default 15m),
     and **circuit breaker** (default 3 consecutive wake attempts + optional `ALERT_CMD`).
   - Steady-state cost: **0 Grok Bot tokens/day**; Layer 2 wedged-tunnel recovery: **≤ 60s**;
     VM freeze / reboot recovery: **~1–3 min**.

### 6B. Fallback (No External VPS): Local Guard + Hourly Scheduled Routine
If you don't have an external VPS:
1. Still run `scripts/local-guard.sh` inside the cloud VM so Layer 1/2 crashes and wedged tunnels
   self-heal within **60s for 0 tokens** (without waiting for the next Routine).
2. Set the server-side scheduled Routine to **every 60 minutes** (not 15 minutes — moving from 15m
   to 60m cuts Routine burn by 75%, down to ~0.6M–0.8M tokens/day) running `scripts/check-and-heal.sh`:
   - If `"action":"NONE"` (exit 0), exit **silently** without messaging anyone or calling `WakeParent`.
   - If `"action":"WAKE_PARENT"` (exit 1), call **`WakeParent`** with the JSON output so the main
     session restarts the `bot-keepalive` watcher relay leg. (Never run the watcher directly inside
     a Routine run, because a Routine run has no parent session to catch `RELAY`.)

## Notes
- If the watcher stalls or repeats itself, stop it and start a fresh one. The jobs keep running
  either way.
- This is a temporary workaround. Remove it once Grok Bot stops suspending computers with jobs
  still running.
