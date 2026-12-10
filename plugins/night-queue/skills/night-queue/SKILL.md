---
name: night-queue
description: Run heavy jobs (GPU runs, long simulations, smoke tests of cluster jobs before you submit them) on a shared machine during its off-hours window, through one queue that every agent on the machine shares. Jobs run one at a time and stop when the window ends, and the agent that queued a job is woken when it finishes, so it can queue a follow-up the same night. Use whenever the user says to use a machine overnight, at night or off-hours, before starting a heavy job on a machine other people use by day, when several agents would otherwise share one GPU, or to set the queue up on a new machine.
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
The job is a plain bash script, and it runs under systemd, not in your shell:
- **Environment.** It starts in `$HOME`, with the PATH recorded at install plus `NIGHT_END`, `NIGHT_QUEUE_JOB` and
  `NIGHT_QUEUE_DIR`. Use absolute paths, and activate any virtual environment yourself.
- **Deadline.** Finish by `$NIGHT_END` (a Unix time). At that moment the job gets TERM, then KILL if it hasn't
  stopped. Pass the deadline down (a worker's `--end-epoch "$NIGHT_END"`), and checkpoint work that can resume.
- **Don't detach** (`setsid`, `nohup … &`, `systemd-run`). The deadline and the memory cap can't reach a detached
  process, and the next job would share the GPU with it.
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
- `add` checks the script's syntax and copies it into the queue, so later edits don't change the queued job. It
  names the job `<priority>_<name>`. The priority is two digits: 50 by default, and lower runs first. `add` also
  prints the policy and when the job will run. `--owner` and `--purpose` are required and are logged.
- Start `night-queue wait <job>` in the background as soon as you queue: in Claude Code, Bash with
  `run_in_background`; elsewhere, any background process your agent hears about when it exits. When it exits, you
  are woken with the job's rc and the last 25 lines of its log. Read them, fix what broke, and queue the next step.
  - The runner checks the queue every minute until shortly before the window ends, so a follow-up queued at 3 a.m.
    runs that night.
  - `wait` exits 0 once the job has run, whatever the job's own rc. It exits 3 if the window ended with the job
    still queued (it stays queued for the next night), and 4 if there is no such job.
- A job's rc: 0 ok; 124 stopped at the window's end; 137 killed after ignoring TERM; `lost` if its runner died (a
  reboot). A lost job is recorded, not rerun.
- Only a live session can be woken. If yours may stop overnight, write what you queued and where its log will be
  into your state file, and pick it up in the morning.
- In the morning, report what ran, each rc, where the logs are, and what waits for the next night.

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
  - writes and enables `night-queue.timer`, which fires at the start time and catches up after a reboot;
  - writes `night-queue.service`, with the memory cap and nice 10.
- Run `install` again with any flag to change that setting; the others are kept. Run it again after this plugin
  updates, to install the new version.
- It needs Linux with a systemd user session and lingering on (otherwise the timer stops when the user logs out;
  `install` warns you). It also needs bash 4+, GNU `date`, `find` and `awk`, `flock` and `timeout`.
- `night-queue uninstall` removes the timer and the service. It keeps the settings, the command and the queue.

## Commands

| Command | Does |
|---|---|
| `add <script> --owner W --purpose P [--needs N] [--priority NN] [--name X]` | queue a job |
| `wait <job>` | block until the job ends, then print its rc and the end of its log |
| `status` | window, policy, timer, running and queued jobs, recent log |
| `window [--at HH:MM]` | whether a time is inside the window, and when jobs stop |
| `where` | the queue directory |
| `run` | the runner (the timer starts it; inside the window you can start it with `systemctl --user start --no-block night-queue.service`) |
| `install`, `uninstall`, `version` | setup |

The queue directory holds `queue/`, `running/`, `done/<job>.<date>.rc<N>.sh`, `logs/<job>.<date>.log` and
`runner.log`. `runner.log` has one line per start and end, with owner, purpose and GPU memory.

## Limits
- One job at a time. Small jobs aren't packed beside a big one.
- The window's end is enforced. Its start is simply when the timer fires. A runner started outside the window does
  nothing.
- While the runner works, `systemctl --user is-active night-queue.service` prints `activating`, not `active` (it is
  a oneshot service).
- Owner and purpose are what each agent says. They make a record, not access control: the queue runs whatever the
  machine's user queues.
