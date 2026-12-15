---
name: idle-queue
description: Run heavy jobs (GPU runs, long simulations, smoke tests of cluster jobs before you submit them) on a shared machine through one queue that every agent on the machine shares. Jobs run one at a time in a nightly window and, if the owner set an idle check, by day too, whenever nobody needs the machine. A job stops when the window ends or someone needs the machine, and the agent that queued it is woken when it ends, so it can queue a follow-up at once. Use whenever the user says to use a machine overnight, off-hours or while it's idle, before starting a heavy job on a machine other people use, when several agents would otherwise share one GPU, to keep jobs from starting while someone works on the machine (a person driving a real robot), or to set the queue up on a new machine. It was called night-queue before 2.0.0: use it for anything about the night queue, and to move an installed night-queue to the new name. Needs Linux with systemd.
---

# Idle queue

A machine that people use has hours when nobody needs it: most nights, and often much of the day. That time is worth
having for two kinds of work: runs too big to start while people work, and smoke tests of cluster jobs (a job that
fails on a cluster after a day in its queue costs that day again). Two things waste it:
- **Collisions.** Two agents that each start a job when the machine falls idle run one GPU out of memory, and both jobs
  fail.
- **Silence.** A job that fails at 1 a.m., found at 9 a.m., cost the whole night.

`idle-queue` fixes both. There is one queue per machine, and jobs run from it one at a time. The agent that queued
a job is woken when it ends, so it can fix the job and queue the next one while the machine is still free.

Jobs run at two times:
- in a nightly **window** (00:00-07:50, say);
- at any other hour while the machine is idle, if its owner set an **idle check** (a command that says whether anyone
  needs the machine) and the check has passed for a while.

With an idle check, a job, by night or by day, is paused while the machine is busy and goes on once it is idle again; it
stops and goes back in the queue when someone needs what it holds. See [Idle time](#idle-time-the-idle-check).

This tool was called `night-queue` before 2.0.0. On a machine where it was moved to the new name, the old command,
folder, settings file, unit names and `NIGHT_*` variables still work. Use the new ones. See
[Moving from night-queue](#moving-from-night-queue).

## Before you queue
- Run `idle-queue status`. It shows the window, the mode (`window`, `idle` or `off`), the idle check's last result,
  the policy, what is running and what is queued. If there is no `idle-queue` command, try `night-queue status`: a
  machine whose queue still has the old name takes the same commands under that name (`night-queue add`, …). If there
  is neither, see [Set it up](#set-it-up-once-per-machine).
- Read the **policy** line. It is the owner's rule for what the machine's spare time is for. Queue only work it
  covers.
- Don't start full-load runs by hand to get around the queue. With an idle check, the queue already runs them as
  soon as the machine is free.

## Write the job
The job is a script, and it runs under systemd, not in your shell:
- **Language.** With no `#!` line it runs with bash. With one it runs as written, flags included (`#!/bin/bash -e`,
  `#!/usr/bin/env python3`). `add` puts its header lines (`# owner:` …) right after the `#!` line, so use a language
  where `#` starts a comment.
- **Environment.** It starts in `$HOME`, with no stdin, no display (`DISPLAY` is unset) and only the PATH recorded
  at install, plus `IDLE_QUEUE_DEADLINE`, `IDLE_QUEUE_MODE`, `IDLE_QUEUE_JOB` and `IDLE_QUEUE_DIR`. Set everything else
  yourself: absolute paths, the virtual environment, library paths, and the display or headless rendering settings
  (`MUJOCO_GL=egl`, for example) if your code draws anything.
- **Deadline.** Finish by `$IDLE_QUEUE_DEADLINE` (a Unix time). At that moment the job gets TERM, then KILL if it hasn't
  stopped. Pass the deadline down (a worker's `--end-epoch "$IDLE_QUEUE_DEADLINE"`).
  - Started inside the window (`IDLE_QUEUE_MODE=window`), `IDLE_QUEUE_DEADLINE` is the window's end.
  - Started outside it, while the machine is idle (`IDLE_QUEUE_MODE=idle`), `IDLE_QUEUE_DEADLINE` is the start plus the
    job's max runtime: `add --max-runtime` (4h by default).
- **It can be paused.** While the machine is busy (with an idle check), the job's processes get SIGSTOP, and SIGCONT
  once it has been idle for a while (2 min by default). It loses no work, but the clock runs on: its deadline, and any
  timeout inside the job, count the paused time. A job that times itself (a test suite with per-test timeouts) or
  holds live network sessions (transfers, API calls) would fail after a pause: add it with `--no-pause`, and it is
  stopped instead, as below.
- **It can be stopped at any moment.** The window's end, a cancel, someone needing what the job holds (the idle check
  says so with exit 3), memory running short (`--mem` below), and, for a job added with `--no-pause`, any busy
  result: all stop a job the same way, TERM to its processes, then KILL after a grace. Only the runner signals a job,
  and it keeps the deadline itself, within a second, even while a slow check runs. The job is held still while its
  TERMs go out (its scope frozen for that moment; without a scope, its process group stopped), so a process it starts
  just then gets one too. A paused job is continued first, and then stopped as a running one
  is, so its TERM handlers run (those of the programs it started too). The grace is 120 s at the deadline or on a
  cancel, but only 20 s (or less, as the owner set it) when someone needs the machine. Each process gets one TERM from
  the runner: once a stop has begun, nothing sends it another. (A program of the job that passes a TERM on to its own
  children, such as a `timeout` inside the job or a launcher, adds one of its own: its children may get two.) A busy
  machine takes nothing from a grace that has begun; someone who needs the machine (or memory running short) only
  brings its KILL sooner, to the shorter grace. A job stopped because the machine got busy goes back in the queue and later
  runs again from the top, so checkpoint as you go (a few seconds may be all you get after TERM) and resume from the
  checkpoint, or make the job safe to rerun. A job that truly can't be interrupted by day should be added with
  `--night-only`: it then runs only in the nightly window.
- **Exit 0 means done**, even when the job was being stopped at that moment: it is then recorded as ended, not put
  back. So if your script catches TERM to save its state, make it exit non-zero afterwards. (A script that doesn't
  catch TERM needs nothing: it dies of it, and is put back.)
- **Background processes.** Wait for anything you start in the background. When the script exits, the runner stops
  whatever it left running, so the next job runs alone. That covers processes it detached with `setsid`, and ones it
  started in a scope of their own (`systemd-run --user --scope`): the queue knows them by a mark in their environment,
  `IDLE_QUEUE_JOB_MARK`, so pass your environment on to the job's own processes, and to nothing else (next point).
  Work that a service manager or a daemon starts for you (`systemd-run` without `--scope`, `systemctl start`, a
  container daemon) doesn't have it: that escapes the cleanup, the deadline and a preemption, and the next job would
  share the GPU with it. See [What a stop can reach](#what-a-stop-can-reach).
- **Don't spread the job's environment.** Whatever inherits the mark is stopped with the job:
  - never source or export a running job's environment (a saved `env`, a copy of `/proc/<pid>/environ`) into a shell, a
    session or the service manager: what you start from there would be killed when the job ends;
  - don't start anything from a job that others will share, like a tmux server or an ssh master connection
    (`ControlMaster`, also `auto`): the sessions opened through it later would die with the job. Start those outside the
    queue, before the job.
- **Outputs** go in your own run directory, never in the queue's directory.
- **Memory.** Say the most RAM the job uses with `--mem` (below). It is the job's cap, with no swap beyond it: a
  process of the job that goes over it is killed by the kernel, and the service manager then stops what is left of the
  job (only the job's own processes, not anyone else's). A script that runs on after such a kill may still exit 0:
  `wait` says it ran out of memory. Each job also gets `oom_score_adj` 500, so if the machine runs out
  of memory the kernel takes the queue's job before someone's session; `wait` then says it was killed under its
  `--mem`, which raising `--mem` won't help.
- **GPU memory.** Check what is free first (`nvidia-smi`): other users' processes may hold some.
- **Size.** Keep a job to a few hours, so other agents' jobs also run, and so a preemption costs little. Split long
  work into resumable chunks.
- **Smoke tests.** A smoke test of a cluster job should use the cluster's environment (the same Python and library
  versions). Otherwise it can pass here and fail there.

## Queue it, and get woken
```
idle-queue add job.sh --owner "<your session>" --purpose "<one line: what it is for>" \
  [--needs "gpu ~12 GB, 20 min"] [--priority 30] [--name NAME] [--max-runtime 2h] [--night-only] \
  [--mem 6G] [--no-pause]
idle-queue wait 30_job        # start this in the background, right away
```
- `add` checks a shell script's syntax and copies it into the queue, so later edits don't change the queued job.
  It names the job `<priority>_<name>`. `add` also prints the policy and when the job will run. `--owner` and
  `--purpose` are required and are logged.
- **Priority** is two digits, and lower runs first; jobs with the same priority run in name order. A job put back
  after a preemption keeps its name, so it keeps its place, until it has been preempted 3 times: then every job that
  was preempted less goes first, whatever its priority, so a job that can't run through doesn't block the rest. The
  count for this starts again when a window opens, so being stopped for people by day doesn't cost a job its place at
  night. By convention:
  - **10-29**: work that blocks people's robot or hardware time in the coming day (a model they will run in the
    morning, a check they wait on);
  - **50**: the default;
  - **80 and up**: background work that can wait for days.
- `--max-runtime` (90m, 2h, 1h30m) bounds a job that starts outside the window; give a realistic figure plus some
  margin. `--night-only` keeps the job to the window: it never starts on idle time.
- `--mem` (6G, 512M, 1.5G: binary units; at least 64M) is the most memory the job uses. It becomes the cap of the
  job's scope (`MemoryMax`, and `MemorySwapMax=0`), in place of the queue's `--memory-max` (which leaves swap as it
  is). Where the owner set a memory floor (`install --mem-keep`), the job starts only once that much plus the floor is
  available, and a job without `--mem` is taken to need the owner's default (`status` shows both). Size it from a
  measurement: the end of each run's log line, and `wait`, give two figures. `anon` is the most of its own memory
  the job held (anon + shmem: what it can't give back with no swap), as last seen: the runner looks every 5 s
  (`NQ_QUICK_POLL_S`), so a job that ends within a few seconds shows none. Size `--mem` from it, plus some headroom.
  The scope's `peak memory` also counts file cache, so a job that reads more files than its `--mem` has a peak at its
  cap: that is not running out, since the kernel frees cache under the cap. "All of its --mem" means its own memory
  reached the cap; "out of memory" means the service manager says a process of it was killed there: raise `--mem`
  then. (Without the service manager's word, `wait` only says it may have been.) Without a scope (see
  [Limits](#limits)), `--mem` is no cap and no peak is known; it still counts for the start.
- `--no-pause`: when the machine gets busy, stop the job and put it back in the queue, instead of pausing it. For jobs
  that time themselves or hold live network sessions (see [Write the job](#write-the-job)). Jobs queued before 2.1.0
  are treated this way too.
- `idle-queue cancel <job>` drops a queued job (its waiter exits 4) or stops a running one (its waiter reports
  "cancelled"). It also removes a file that `status` shows as `skipped` because its name can't run. To replace a job,
  cancel it and add the new version. Don't delete or signal the queue's files and processes by hand.
  - For a running job, `cancel` asks the runner, which stops it at its next look (within 5 s, `NQ_QUICK_POLL_S`, and
    within half a second while a check runs), and waits for its end. If the runner hasn't begun within that plus 10 s
    (a loaded machine, a runner that is stopped), it says the runner hasn't answered and exits 1: the request stands,
    and the runner acts on it when it gets to it. An interrupted cancel leaves its request too, and a second cancel
    finds it and only waits. If the job's runner has died, `cancel` stops the job itself (a Ctrl-C waits until it
    has let go of the job, held still for its TERMs); so it does under a runner from before 2.1.0, which doesn't
    answer requests and names itself in no `.runner`. A runner from 2.1.0 on writes a missing `.runner` again at each
    look, so `cancel` gives the lock's holder a look and 2 s more to show up or to answer before it takes it for an
    older one.
- Start `idle-queue wait <job>` in the background as soon as you queue: in Claude Code, Bash with
  `run_in_background`; elsewhere, any background process your agent hears about when it exits. When it exits, you
  are woken with the job's rc and the last 25 lines of its log. Read them, fix what broke, and queue the next step.
  - The runner checks the queue every minute, so a follow-up queued at 3 a.m. runs that night.
  - A preemption doesn't wake you at first: the job is back in the queue and `wait` keeps waiting. The third one does:
    `wait` exits 5 and says why each happened, so you can make the job shorter, resumable or `--night-only`, or tell
    the owner that the check counts the job's own load. The job is still queued; run `wait` again to go on waiting
    (it returns after three more). When the job ends, `wait` also says how often it was preempted and why.
  - `wait` exits 0 once the job has run, whatever the job's own rc. It exits 3 if the window ended with the job still
    queued and the job can't run on idle time (no idle check, or `--night-only`): it stays queued for the next
    night. It exits 4 if there is no such job, and 5 at the third preemption.
- `wait` also says how long the job was paused in all, which explains a timeout inside it, and how much memory it
  used at most.
- A job's rc, as `wait` explains it: 0 ok; "cancelled" after `idle-queue cancel`; 124 or 137 marked "at the
  window's end" or "at its max runtime" when the deadline stopped it (137: it ignored TERM). A job stopped by its
  deadline or a cancel while its script still ran ends 124 (137 after the KILL) whatever it then exits with: one that
  exits 0 on TERM is not "ok". 137 before the deadline
  usually means the memory cap or the kernel's OOM killer (`wait` says which, when the service manager can tell);
  other values above 128 are signals; "not-started" means
  systemd could not make its scope (its log has the error); `lost` means its runner died (a
  reboot, or the runner was stopped or killed). A lost job is recorded, not rerun; if its processes are still alive,
  the next runner stops them before starting anything.
- Every run keeps its own log, `logs/<job>.<date>_<time>.log`, so a rerun or a run after a preemption doesn't
  overwrite the last one.
- Only a live session can be woken. If yours may stop, write what you queued and where its log will be into your
  state file, and pick it up later.
- When you next report, say what ran, each rc, where the logs are, and what still waits.

## Idle time: the idle check
With an idle check set (`install --idle-check`), the queue also uses the machine whenever nobody needs it:
- **Starting.** Outside the window, the runner runs the check every 30 s while a job waits. A job starts once the
  check has passed without a break for the settle time (`--idle-settle`, 15 min by default), so a person who steps
  away for a minute doesn't come back to a loaded machine. Then the next job starts as soon as the last one ends,
  as long as the check keeps passing.
- **Pausing.** While any job runs, inside the window or out, the runner looks at it every 5 s (`NQ_QUICK_POLL_S`):
  the owner's quick check, if there is one, runs at each look, the check every 30 s. When either says busy, the job
  is paused: SIGSTOP to each of its processes (but not to its `timeout`, only a backstop: the runner keeps the
  deadline), and again to any process of it that runs later. It goes on (SIGCONT) once the check has passed for 2 min
  (`NQ_RESUME_AFTER_S`) without a busy result from either check in between. `runner.log` has a line for each pause (with the reason) and each resume; `status` shows `paused
  since HH:MM (<reason>)`. A pause is not a preemption: it doesn't count toward the three below.
- **Stopping.** When a check exits 3 (someone needs what the job holds), and for a job added with `--no-pause` (or
  queued before 2.1.0) when it says busy at all, the job is stopped (continued first if it was paused, then TERM to its
  own processes, KILL after 20 s, `NQ_PREEMPT_KILL_AFTER_S`), logged as `preempted` with the check's reason, and put
  back in the queue under its own name. It runs again at the next idle time or night. A job that ends by itself at that
  moment is recorded as it ended. A job already being stopped (its deadline, a cancel) isn't stopped again, paused, or
  put back: a busy result changes nothing, and a stop result only brings its KILL sooner, to the 20 s. While a job
  stops, the checks go on as before until its KILL: a stop result late in its grace still brings the KILL sooner. A
  check doesn't hold anything up: while it runs, the runner acts within half a second on the deadline, a cancel and a
  KILL that is due, and a cancel that came during it is read again before its result is acted on: the job is
  cancelled, not paused or put back. A paused job is continued at its deadline or on a cancel, so it gets to its TERM
  handler. But a job that reaches its deadline after being paused for more than a quarter of its run is put back, as
  a preemption, whatever it exits with: the machine took its time.
- **Memory** (with `install --mem-keep`). A job starts only when MemAvailable is at least its `--mem` (or the
  default) plus the floor. That is looked at when the job would start, after the settle, and doesn't restart the
  settle. If the next job doesn't fit, the first one behind it that fits starts instead, so a big job may wait up to a
  small job's run after memory frees; `status` and `runner.log` say `waiting for memory` when none fits. While a job
  runs or is paused, MemAvailable is looked at every 5 s: under the floor, the job is stopped and put back.
- **Inside the window** the check applies too: a busy check starts nothing, and pauses or stops a running job. There
  a job starts as soon as the check passes, unless it said busy within the settle time; then the same settle applies.
- **Status.** `idle-queue status` shows the mode, the check's last result and reason, and how far the settle has
  got. `runner.log` records each preemption, pause and resume, each start's mode, and changes of the check's result:
  at most one every 5 minutes (`NQ_IDLE_LOG_S`), with a count of the changes it left out and the last busy reason
  among them, so a check that flaps doesn't fill it and a settle that kept starting over can still be traced. A job's
  end line ends with how long it was paused and the most memory it used, in parentheses.
- The runner stays up all the time. It crosses windows, and restarts itself between jobs when its command or its
  settings change; the timer starts it again a minute after it stops for any reason.
- A check that was still running when the job ended saw half of it, so it is ended there and its answer dropped; the
  check runs again before the next job starts.
- **To pause the queue, hold it** (`idle-queue hold`, next section). Stopping `idle-queue.service` doesn't: it
  stops the running job (recorded `lost`, not put back), and the timer starts the runner again a minute later. A hold
  lasts up to 24 hours; run it again to extend it. A running job goes on through a hold, so cancel it if it must stop
  too. To turn idle-time runs off for good, run `install --idle-check ''`.

### Writing an idle check (the machine's owner)
The check is a command, run as the queue's user:
- Exit 0 when nobody needs the machine, 3 when someone needs what the running job holds (it is stopped and put back
  at once), anything else when the machine is busy (the job is paused, or, if it can't be, stopped), and print one
  line saying why (the first line of output is kept and logged). With no job running, 3 counts as busy. It is run in
  `$HOME` with no stdin.
- A **quick check** (`install --idle-quick-check`) is optional: a light command with the same answers, run every 5 s
  while a job runs or is paused, so a person is seen within seconds. It never starts a job, and its passing results
  aren't recorded: only the full check tells that the machine is idle. The two never run at the same time. `install`
  tries it, again after 2 s if it exits anything but 0, 1 or 3 (a slow sensor), and refuses one that still does,
  saying the rc (a check that doesn't know an option it was given would otherwise pause every job as it starts).
- It must finish within 20 s (`NQ_IDLE_TIMEOUT_S`). A timeout, a crash or a command that can't run counts as busy.
- Keep it read-only: it runs every 30 s while jobs wait or run, and must never stop or signal anything itself.
- Leave out the job's own load, and nothing else, or a job would preempt itself. While a job runs, the check gets two
  things to know its processes by, and a process is the job's if either holds:
  - `IDLE_QUEUE_JOB_CGROUP` is the exact cgroup that holds the job: its processes have that cgroup
    (`/proc/<pid>/cgroup`) or one below it. Compare the whole path, not a name like `idle-queue`, so a process an
    earlier job left behind still counts as busy. It is empty for a job without a scope whose runner was started by
    hand (then go by the process group, `IDLE_QUEUE_JOB_PGID`).
  - `IDLE_QUEUE_RUNNING_MARK` is the job's mark: its processes have exactly `IDLE_QUEUE_JOB_MARK=<that value>` in
    their environment (`/proc/<pid>/environ`), also the ones in a scope the job made itself, which is beside the
    job's cgroup and not below it. `grep -lzxF -- "IDLE_QUEUE_JOB_MARK=$IDLE_QUEUE_RUNNING_MARK"
    /proc/[0-9]*/environ` finds them all in some 10 ms.

  Both are empty when no job runs: never match on an empty one. The check also gets `IDLE_QUEUE_JOB` and
  `IDLE_QUEUE_JOB_UNIT` (its scope), `IDLE_QUEUE_PAUSED_S` (how long the running job has been paused this time, 0 if
  it isn't; a check may stop a job that has been paused too long while it holds something others may need) and
  `IDLE_QUEUE_MEM_KEEP` (the floor in bytes, when the queue sees to memory itself: then leave memory out). A check
  written for `night-queue` gets all of these under their old names too.
- When a sensor fails (a command missing, exiting non-zero, timing out, or printing something unexpected), say busy.
  A failed sensor can't tell that nobody is there.
- What it should look at depends on the machine: a person's recent keyboard input at the console or in a terminal,
  hardware programs (a robot driver), other users' GPU and CPU load, and the owner's own GPU work outside the
  queue. Agents' own sessions run all the time and are not a person typing; count terminal input, not processes.

## Hold the queue while someone works
The queue's load can starve work that is still going on. A person driving hardware from the machine (a real robot,
whose control loop misses its deadlines on a loaded machine) is the main case. With a good idle check this happens by
itself. Without one past the window's start, or when you know more than the check can see (someone is setting up the
hardware by hand, away from the computer), hold the queue, so no job starts until they are done:
```
idle-queue hold --until 01:30 --owner "<your session>" --reason "<one line: who is using the machine, for what>"
idle-queue release --owner "<your session>"      # once they have stopped (the robot is off)
```
- Hold until a conservative estimate of when they'll stop. A hold that ends too early lets the load in while they
  still work; one that ends late only costs the queue some time, because you release it as soon as they stop.
- Look at `status` first. There is one hold at a time: a new one replaces the one that is there, also somebody else's,
  and `release` then clears it. If somebody holds the queue, ask them, or leave it.
- `--until` is the next time the clock shows that time, by day or by night, so within the next 24 hours. `hold`
  prints when that is and how far off. Read it: 12:30 typed for 00:30 holds the whole night. `hold` adds a note when
  a hold covers a whole window, but doesn't refuse it.
- A hold stops every start until its time, idle-time starts included: one set at 18:00 until 01:30 keeps the queue
  idle from 18:00.
- Run `hold` again to move the time, later or earlier. Any agent can move or release a hold; `hold` prints the one it
  replaced, and every hold and release is logged with its owner.
- A hold stops jobs from starting. It doesn't stop a job that is already running: `hold` names it, and
  `idle-queue cancel <job>` stops it if it must.
- A hold doesn't move the deadline: jobs still stop at the window's end (`$IDLE_QUEUE_DEADLINE`), so it shortens their
  night. The runner still starts no job in the window with less than `NQ_MIN_LEFT_S` left (600 s by default).
- The runner reads the hold at least once a minute (`NQ_POLL_S`), so a job starts within a minute of a release.
  `status` shows the hold (until when, who set it and why), and `runner.log` records each hold, release, and the
  hold's end.

## Set it up (once per machine)
Ask the machine's owner first. (If the machine has a `night-queue`, don't set up a second queue: `install` refuses to.
[Move it](#moving-from-night-queue).) Setup installs a systemd user timer that runs queued jobs every night, and the
owner chooses the window, the policy, and whether jobs may also run on idle time (and with which check).
```
<this skill's directory>/scripts/idle-queue install --start 00:00 --stop 07:50 \
  --policy "<what the machine's spare time is for>" [--memory-max 40G] [--dir <queue directory>] \
  [--idle-check "<command>" [--idle-settle 15m] [--idle-quick-check "<command>"]] \
  [--mem-keep 8G [--mem-default 16G]]
```
- `install` does four things:
  - copies itself to `~/.local/bin/idle-queue`;
  - writes the settings to `~/.config/idle-queue/config` (their names start with `NQ_`, from the tool's old name);
  - writes and enables `idle-queue.timer`, which fires at the start time, and again two minutes after the user's
    service manager starts (after a reboot), so a reboot inside the window resumes the night (a job that was
    running is recorded lost, not rerun). Enabling it also starts the runner once right away, which does nothing
    outside the window unless an idle check is set. With an idle check, the timer also starts the runner a minute
    after it stops for any reason, since it is meant to be up all the time;
  - writes `idle-queue.service`, with the memory cap and nice 10 (and no start timeout with an idle check).
- `--idle-check` runs the check once and shows its answer; a command that can't run is refused. `--idle-check ''`
  removes it, and its quick check with it: back to the window only. `--idle-quick-check` (needs an idle check) is tried
  the same way, and must answer 0, 1 or 3.
- `--mem-keep` is the memory floor: the queue then sees to memory itself (start a job when its `--mem` plus the floor
  is available, stop it when less than the floor is) and tells the check so. `--mem-default` is what a job without
  `--mem` is taken to need. `''` turns either off. Each is at least 64M, and the two together must be less than the
  machine's memory. A smaller value set by hand in the config is flagged by `status` and `runner.log`: the floor is
  then off, and the default 0.
- **Setting an idle check for the first time changes what the jobs already queued may do.** They were queued for the
  window, and now any that wasn't added with `--night-only` may run by day as well. `install` lists them. Tell their
  owners, or cancel one and add it again with `--night-only`.
- Run `install` again with any flag to change that setting; the others are kept, including hand edits to the config's
  `NQ_POLL_S`, `NQ_MIN_LEFT_S` (no job starts in the window with less than this left, 600 s), `NQ_KILL_AFTER_S` (TERM to
  KILL, 120 s), `NQ_IDLE_POLL_S` (how often the check runs, 30 s), `NQ_IDLE_TIMEOUT_S` (20 s), `NQ_MAX_RUNTIME_S` (the
  default max runtime outside the window, 14400 s), `NQ_PREEMPT_KILL_AFTER_S` (TERM to KILL when someone needs the
  machine, 20 s; never more than `NQ_KILL_AFTER_S`), `NQ_IDLE_LOG_S` (300 s), `NQ_JOB_SCOPE` (`auto`, or `off` to track
  jobs by process group only), `NQ_QUICK_POLL_S` (5 s), `NQ_RESUME_AFTER_S` (120 s) and `NQ_OOM_SCORE_ADJ` (500; empty
  leaves it alone). Run it again after you edit `NQ_KILL_AFTER_S` (the service's stop timeout follows it) and after this
  plugin updates, to install the new version; a runner that is up picks it up between jobs. It records the PATH of the
  shell you run it from, so run it from a shell whose PATH jobs (and the check) should get.
- It needs Linux with a systemd user session and lingering on (otherwise the timer stops when the user logs out;
  `install` warns you). It also needs bash 4.4+, GNU (or uutils) `date`, `find`, `awk`, `cmp`, `ps`, `flock` and
  `timeout`, and cgroup v2 for the jobs' scopes.
- `idle-queue uninstall` removes the timer and the service. It keeps the settings, the command and the queue. With
  an idle check the runner stays up until `systemctl --user stop idle-queue.service`.

## Commands

| Command | Does |
|---|---|
| `add <script> --owner W --purpose P [--needs N] [--priority NN] [--name X] [--max-runtime D] [--night-only] [--mem SIZE] [--no-pause]` | queue a job |
| `wait <job>` | block until the job ends, then print its rc, any preemptions, how long it was paused, its peak memory, and the end of its log; also returns at its third preemption |
| `cancel <job>` | drop a queued job (or a skipped file), or stop a running one |
| `hold --until HH:MM --owner W --reason R` | start no job before then, within 24 h (run it again to move the time) |
| `release [--owner W]` | clear the hold |
| `status` | window, mode, idle check, memory, policy, timer, any hold, running (and whether paused) and queued jobs in the order they run (with their preemptions and memory), skipped ones, recent log |
| `window [--at [YYYY-MM-DD] HH:MM]` | whether a time is inside the window, and when jobs stop |
| `where` | the queue directory |
| `run` | the runner (the timer starts it; inside the window, or with an idle check, you can start it with `systemctl --user start --no-block idle-queue.service`) |
| `install [--idle-check CMD] [--idle-quick-check CMD] [--idle-settle D] [--mem-keep SIZE] [--mem-default SIZE] …`, `uninstall`, `version` | setup |
| `migrate [--undo]` | move an installed `night-queue` to the new name, or go back |

The queue directory holds `queue/`; `running/` (the job, plus `<job>.pid` and `<job>.cg`, which identify its
processes: pid, start time, boot, scope, mark and cgroup, `<job>.paused` while it is paused, `<job>.cancel` once a
cancel has asked for its stop, `<job>.stop` for its deadline and, once its stop has begun, when and why, when its
KILL is due and whether all its TERMs have gone out, for the run named in `<job>.pid` (for a runner that takes over),
and `<job>.left` for what a stop had to leave until the service manager answers); `.runner`, the pid, start time and
version of the runner that holds `.lock` (a cancel tells a runner from before 2.1.0 by its absence);
`done/<job>.<date>_<time>.rc<N>.sh` (with `-at-window-end`, `-at-max-runtime`, `-cancelled`
or `-not-started` after the rc when that applies, or `.lost.sh`); `logs/<job>.<date>_<time>.log`; `hold`, while a hold
is set (an ended one may stay; it is ignored); `idle`, the idle check's last result; and `runner.log`, with a line for
every job queued, started, paused, resumed, ended, preempted and cancelled, its owner, purpose and the GPU memory in
use at its start,
for every hold and release, and for changes of the idle check's result.

## Moving from night-queue
Before 2.0.0 this tool was `night-queue`. It got the new name because it runs by day too. A machine that has the old one
keeps working until its queue is moved, and afterwards under both names.

**Moving it** (ask the machine's owner; other agents' jobs are in that queue):
```
night-queue status       # a "hold:" line? Stop here: somebody needs the machine, and your hold would replace theirs
night-queue hold --until HH:MM --owner "<your session>" --reason "renaming the queue"   # leave yourself an hour
night-queue status       # again, until it has no "running:" line: a running job finishes, and nothing new starts
<this skill's directory>/scripts/idle-queue migrate
idle-queue status        # the same jobs, "runner up", and the hold: is it still yours?
idle-queue release --owner "<your session>"              # only if it is
```
- Don't `wait` for the running job instead of looking at `status`. If it is stopped because someone needs the machine, it
  goes back in the queue, and your hold keeps it there.
- If the queue has an idle check that goes by the name of a job's scope or of the service, first make it accept
  `idle-queue-job-<...>.scope` and `idle-queue.service` beside the old names. Otherwise it takes a job's own load for
  someone else's, and stops it.
- `migrate` refuses, and changes nothing, while a job runs; also when a runner without an idle check is up (it stays up
  until the window ends), and when there is already another queue under the new name.
- It keeps everything: queued and finished jobs, logs, a hold, the settings, the jobs' PATH. Agents that were already
  waiting with `night-queue wait` get their job's result as if nothing had happened.
- It is safe to run again. If it was cut short (a reboot, a kill), the queue works, with all its jobs; run it again and
  it does the rest.
- `idle-queue migrate --undo`, under the same conditions, puts the old command, settings and units back, from a whole
  move or one that was cut short. They are in `before-idle-queue/` in the queue directory. Jobs and logs stay as they
  are, and a change made to the settings since the move is lost.

**What the old names lead to** after the move:

| Old | New |
|---|---|
| `night-queue <anything>` | `idle-queue <anything>`. The old name prints the same on stdout as it always did, exits the same, and adds a line on stderr with the new name |
| the folder `…/night-queue` | a link to `…/idle-queue` (a folder with another name stays as it is) |
| `~/.config/night-queue/config` | a link to `~/.config/idle-queue/config` |
| `night-queue.service`, `night-queue.timer` | the same units as `idle-queue.service`, `idle-queue.timer` |
| `$NIGHT_END` in a job | the same value as `$IDLE_QUEUE_DEADLINE` |
| `$NIGHT_QUEUE_<X>` in a job, in the idle check, or set for the command | the same as `$IDLE_QUEUE_<X>` |

## What a stop can reach
The queue shares its user with everything else that user runs, so it is careful about what it signals:
- It signals only the job's own processes: the ones in the scope it made for that job (for a job without a scope, in
  the process group it started), the one the job's `timeout` runs (wherever it went), and the ones that carry the
  job's mark. Every run of a job gets its own random mark in
  its environment, which whatever it starts inherits, through `setsid` and into scopes the job makes itself. It never
  goes by a process's name.
- It checks this again before every signal: the scope and the mark carry the queue's and the job's name, the cgroup is
  the one the job itself recorded, and neither the cgroup nor the mark is the runner's own. If a check fails, it
  signals nothing and `runner.log` says `refusing to stop <job>` and why. The job then runs on until its `timeout`
  stops it, `NQ_KILL_AFTER_S` + 60 s past its deadline, and no other job starts until it has ended.
- These escape it, and so the deadline, a preemption and the cleanup:
  - work that a service manager or a daemon starts for the job, without its environment: `systemd-run` without
    `--scope`, `systemctl start`, containers run by a daemon, a command sent to a tmux server that was already up;
  - in a scope the job made itself: a program started with a cleared environment (`env -i`), one that overwrites its
    environment to show a title in `ps` (setproctitle), and one whose environment the kernel hides from its own user
    (a setuid program, an ssh agent).
- The other way round, a daemon that a job starts (a tmux server, say) is the job's, with everything later started
  from it, and is stopped with the job.
- If a job hands its environment to the service manager (`systemctl --user import-environment`, which some desktop
  start scripts run), every service started after that carries the mark. The queue asks the manager before it signals.
  If the manager has the mark, that mark is never used again, and only the scope or the process group is stopped;
  `runner.log` says so. It asks at every look while a job runs (every 30 s with an idle check, every 5 s with a quick
  check or a memory floor) and before each stop, so it misses a mark that the manager was given and lost again in
  between.
- If the manager doesn't answer within 3 s (a loaded machine), the job keeps its mark and the idle check still gets it.
  A stop then reaches the scope or the process group, and what carried the mark when the manager last said it didn't have
  it. Something that started since may be the job's or a service, so it isn't signalled. It isn't forgotten either:
  `runner.log` names it, `status` shows it as `left`, no job starts, and the runner stops it as soon as the manager says
  that the mark is the job's alone. The job's main process, the one its `timeout` runs, is stopped all the same.
- A scope that a job makes itself isn't under the job's memory cap (`--mem`, or the queue's `--memory-max`). Give it
  its own (`-p MemoryMax=`).

## Limits
- One job at a time. Small jobs aren't packed beside a big one.
- A paused job keeps its memory (and GPU memory) until it goes on or is stopped. The floor, its `--mem` cap and its
  `oom_score_adj` bound the harm; a check can stop a job that has been paused too long (`IDLE_QUEUE_PAUSED_S`).
- A pause reaches the job's processes as a stop does: what escapes a stop (see above) isn't paused either.
- A runner killed outright (SIGKILL, the OOM killer) while its job is paused, or, without a scope, in the moment its
  job's process group is stopped for its TERMs, leaves that group orphaned with stopped processes in it: the kernel
  then sends the group HUP and CONT, so the job dies of the HUP before it gets its TERM, or runs on, unwatched, if it
  ignores HUP. The next runner records it lost and stops what is left; with no runner, the job's `timeout` stops its
  process group `NQ_KILL_AFTER_S` + 60 s past its deadline. A runner killed while it was sending a job's TERMs leaves
  that to the next one, which sends them again (a process can get two, unless it is still held: then they are one).
  A scope left frozen in that moment, by a runner or by a `cancel` killed outright, stays frozen, timeout included,
  until the next runner, `status`, `add` or `cancel` takes the stop over and thaws it; its TERMs arrive then.
- A job that stops its own process group (`kill -STOP 0`) stops its timeout process too; the runner continues that
  one at each look, so it sees the job end. The job's own processes stay as the job left them until a stop continues
  them.
- The window's end is enforced. Its start is when the timer fires, or when a hold ends. Without an idle check, a
  runner started outside the window does nothing.
- The idle check is only as good as what it looks at. A person it can't see (someone at the hardware who isn't on
  the computer) gets no protection from it; a hold covers what you know and it doesn't.
- A preempted job reruns from the top. Only its own checkpoints save the work it did.
- The queue's own files are regular files. A FIFO, a device or a link under one of their names is ignored or refused,
  never read, and only a bounded part of a file is read. `runner.log` is the exception: it may be a link to a regular
  file, and `wait` reads all of it.
- Without a systemd user manager or cgroup v2 (or with `NQ_JOB_SCOPE=off`), a job has no scope and is tracked by its
  process group and its mark: a process that leaves the group and clears its environment then escapes every stop.
  It then has no memory cap of its own either (`--mem` only decides when it starts), and no peak memory is known.
- A job's scope that the service manager marks failed (an OOM kill) is cleared once the runner has read why, or, if
  the runner couldn't, when the next runner starts (only the queue's own scopes).
- A job that can't be moved out of `queue/` (a full or read-only disk) is skipped, and tried again after a minute, then
  after twice as long each time, up to an hour. `status` shows it as `skipped`, as it does a file whose name can't
  run. Cancelling the job and adding it again clears the wait.
- While the runner works, `systemctl --user is-active idle-queue.service` prints `activating`, not `active` (it is
  a oneshot service).
- Owner and purpose are what each agent says. They make a record, not access control: the queue runs whatever the
  machine's user queues.
