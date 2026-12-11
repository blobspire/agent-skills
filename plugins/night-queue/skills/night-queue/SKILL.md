---
name: night-queue
description: Run heavy jobs (GPU runs, long simulations, smoke tests of cluster jobs before you submit them) on a shared machine during its off-hours window, through one queue that every agent on the machine shares. Jobs run one at a time and stop when the window ends, and the agent that queued a job is woken when it finishes, so it can queue a follow-up the same night. Use whenever the user says to use a machine overnight, at night or off-hours, before starting a heavy job on a machine other people use by day, when several agents would otherwise share one GPU, to push the night's start back while someone still works on the machine (a person driving a real robot past the window's start), or to set the queue up on a new machine.
---

# Night queue

A machine that people use by day is often idle at night. The night is worth having for two kinds of work: runs too
big to start by day, and smoke tests of cluster jobs (a job that fails on a cluster after a day in its queue costs
that day again). Two things waste it:
- **Collisions.** Two agents that each start a job at midnight run one GPU out of memory, and both jobs fail.
- **Silence.** A job that fails at 1 a.m., found at 9 a.m., cost the whole night.

`night-queue` fixes both. There is one queue per machine, and jobs run from it one at a time. The agent that queued
a job is woken when it ends, so it can fix the job and queue the next one while the window is still open.

## Before you queue
- Run `night-queue status`. It shows the window, the policy, what is running and what is queued. If `night-queue`
  isn't installed, see [Set it up](#set-it-up-once-per-machine).
- Read the **policy** line. It is the owner's rule for what the machine's nights are for. Queue only work it covers.
- Outside the window, keep using the machine as you already did. Don't start full-load runs by hand to get around
  the queue.

## Write the job
The job is a script, and it runs under systemd, not in your shell:
- **Language.** With no `#!` line it runs with bash. With one it runs as written, flags included (`#!/bin/bash -e`,
  `#!/usr/bin/env python3`). `add` puts its header lines (`# owner:` …) right after the `#!` line, so use a language
  where `#` starts a comment.
- **Environment.** It starts in `$HOME`, with no stdin, no display (`DISPLAY` is unset) and only the PATH recorded
  at install, plus `NIGHT_END`, `NIGHT_QUEUE_JOB` and `NIGHT_QUEUE_DIR`. Set everything else yourself: absolute
  paths, the virtual environment, library paths, and the display or headless rendering settings (`MUJOCO_GL=egl`,
  for example) if your code draws anything.
- **Deadline.** Finish by `$NIGHT_END` (a Unix time). At that moment the job gets TERM, then KILL if it hasn't
  stopped. Pass the deadline down (a worker's `--end-epoch "$NIGHT_END"`), and checkpoint work that can resume.
- **Background processes.** Wait for anything you start in the background. When the script exits, the runner
  stops whatever it left running in its process group, so the next job runs alone. Don't detach (`setsid`,
  `systemd-run`): a detached process escapes both that cleanup and the deadline, and the next job would share the
  GPU with it.
- **Outputs** go in your own run directory, never in the queue's directory.
- **GPU memory.** Check what is free first (`nvidia-smi`): other users' processes may hold some.
- **Size.** Keep a job to a few hours, so other agents' jobs also run. Split long work into resumable chunks.
- **Smoke tests.** A smoke test of a cluster job should use the cluster's environment (the same Python and library
  versions). Otherwise it can pass here and fail there.

## Queue it, and get woken
```
night-queue add job.sh --owner "<your session>" --purpose "<one line: what it is for>" \
  [--needs "gpu ~12 GB, 20 min"] [--priority 30] [--name NAME]
night-queue wait 30_job        # start this in the background, right away
```
- `add` checks a shell script's syntax and copies it into the queue, so later edits don't change the queued job.
  It names the job `<priority>_<name>`. The priority is two digits: 50 by default, and lower runs first; jobs with
  the same priority run in name order. `add` also prints the policy and when the job will run. `--owner` and
  `--purpose` are required and are logged.
- `night-queue cancel <job>` drops a queued job (its waiter exits 4) or stops a running one (its waiter reports
  "cancelled"). To replace a job, cancel it and add the new version. Don't delete or signal the queue's files and
  processes by hand.
- Start `night-queue wait <job>` in the background as soon as you queue: in Claude Code, Bash with
  `run_in_background`; elsewhere, any background process your agent hears about when it exits. When it exits, you
  are woken with the job's rc and the last 25 lines of its log. Read them, fix what broke, and queue the next step.
  - The runner checks the queue every minute until shortly before the window ends, so a follow-up queued at 3 a.m.
    runs that night.
  - `wait` exits 0 once the job has run, whatever the job's own rc. It exits 3 if the window ended with the job
    still queued (it stays queued for the next night), and 4 if there is no such job.
- A job's rc, as `wait` explains it: 0 ok; "cancelled" after `night-queue cancel`; 124 or 137 marked "at the
  window's end" when the deadline stopped it
  (137: it ignored TERM); 137 before the deadline usually means the memory cap or the kernel's OOM killer; other
  values above 128 are signals; `lost` means its runner died (a reboot, or the runner was killed). A lost job is
  recorded, not rerun; if its processes are still alive, the next runner stops them before starting anything.
- Every run keeps its own log, `logs/<job>.<date>_<time>.log`, so running the same job again doesn't overwrite the
  last one.
- Only a live session can be woken. If yours may stop overnight, write what you queued and where its log will be
  into your state file, and pick it up in the morning.
- In the morning, report what ran, each rc, where the logs are, and what waits for the next night.

## Push the start back while someone works
The night's load can starve work that is still going on when the window opens. A person driving hardware from the
machine past the start (a real robot, whose control loop misses its deadlines on a loaded machine) is the main case.
Hold the queue, so no job starts until they are done:
```
night-queue hold --until 01:30 --owner "<your session>" --reason "<one line: who is using the machine, for what>"
night-queue release --owner "<your session>"      # once they have stopped (the robot is off)
```
- Hold until a conservative estimate of when they'll stop. A hold that ends too early lets the load in while they
  still work; one that ends late only costs the night some time, because you release it as soon as they stop.
- `--until` is a time inside the window: this window if it is open, else the next one. So a hold always ends by the
  window's end, and even a forgotten one can't outlive its night. A time outside the window is refused, not capped
  (12:30 typed for 00:30 would otherwise hold the whole night); to hold the whole night, give the window's stop time.
  A time already past is refused too.
- Run `hold` again to move the time, later or earlier. Any agent can move or release a hold; `hold` prints the one it
  replaced, and every hold and release is logged with its owner.
- A hold stops jobs from starting. It doesn't stop a job that is already running: `hold` names it, and
  `night-queue cancel <job>` stops it if it must.
- A hold doesn't move the deadline: jobs still stop at the window's end (`$NIGHT_END`), so it shortens their night.
  The runner still starts no job with less than `NQ_MIN_LEFT_S` left (600 s by default).
- The runner reads the hold at least once a minute (`NQ_POLL_S`), so a job starts within a minute of a release.
  `status` shows the hold (until when, who set it and why), and `runner.log` records each hold, release, and the
  hold's end.

## Set it up (once per machine)
Ask the machine's owner first. Setup installs a systemd user timer that runs queued jobs every night, and the owner
chooses the window and the policy.
```
<this skill's directory>/scripts/night-queue install --start 00:00 --stop 07:50 \
  --policy "<what the nights are for>" [--memory-max 40G] [--dir <queue directory>]
```
- `install` does four things:
  - copies itself to `~/.local/bin/night-queue`;
  - writes the settings to `~/.config/night-queue/config`;
  - writes and enables `night-queue.timer`, which fires at the start time, and again two minutes after the user's
    service manager starts (after a reboot), so a reboot inside the window resumes the night (a job that was
    running is recorded lost, not rerun). Enabling it also starts the runner once right away, which does nothing
    outside the window;
  - writes `night-queue.service`, with the memory cap and nice 10.
- Run `install` again with any flag to change that setting; the others are kept, including hand edits to the
  config's `NQ_POLL_S`, `NQ_MIN_LEFT_S` (no job starts with less than this left, 600 s) and `NQ_KILL_AFTER_S` (TERM
  to KILL, 120 s). Run it again after this plugin updates, to install the new version. It records the PATH of the
  shell you run it from, so run it from a shell whose PATH jobs should get.
- It needs Linux with a systemd user session and lingering on (otherwise the timer stops when the user logs out;
  `install` warns you). It also needs bash 4.4+, GNU (or uutils) `date`, `find`, `awk` and `cmp`, `flock` and
  `timeout`.
- `night-queue uninstall` removes the timer and the service. It keeps the settings, the command and the queue.

## Commands

| Command | Does |
|---|---|
| `add <script> --owner W --purpose P [--needs N] [--priority NN] [--name X]` | queue a job |
| `wait <job>` | block until the job ends, then print its rc and the end of its log |
| `cancel <job>` | drop a queued job, or stop a running one |
| `hold --until HH:MM --owner W --reason R` | start no job before then (run it again to move the time) |
| `release [--owner W]` | clear the hold |
| `status` | window, policy, timer, any hold, running and queued jobs, recent log |
| `window [--at [YYYY-MM-DD] HH:MM]` | whether a time is inside the window, and when jobs stop |
| `where` | the queue directory |
| `run` | the runner (the timer starts it; inside the window you can start it with `systemctl --user start --no-block night-queue.service`) |
| `install`, `uninstall`, `version` | setup |

The queue directory holds `queue/`; `running/` (the job, plus `<job>.pid`, which identifies its processes);
`done/<job>.<date>_<time>.rc<N>.sh` (with `-at-window-end` or `-cancelled` after the rc when that applies, or
`.lost.sh`); `logs/<job>.<date>_<time>.log`; `hold`, while a hold is set (an ended one may stay; it is ignored); and
`runner.log`, with a line for every job queued, started, ended and cancelled, its owner, purpose and the GPU memory
in use at its start, and for every hold and release.

## Limits
- One job at a time. Small jobs aren't packed beside a big one.
- The window's end is enforced. Its start is when the timer fires, or when a hold ends. A runner started outside the
  window does nothing.
- A hold is set by hand. Nothing notices that the machine is in use, so the agent working with the person sets and
  releases it.
- While the runner works, `systemctl --user is-active night-queue.service` prints `activating`, not `active` (it is
  a oneshot service).
- Owner and purpose are what each agent says. They make a record, not access control: the queue runs whatever the
  machine's user queues.
