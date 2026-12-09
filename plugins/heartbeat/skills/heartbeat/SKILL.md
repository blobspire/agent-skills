---
name: heartbeat
description: Keep an unattended agent session working for hours or days with an hourly heartbeat, a recurring in-session wake-up timed to land inside the one-hour prompt cache, whose prompt reads a state file and runs a fixed checklist (jobs alive, finished work landed, next step started). Use whenever the user leaves a session to keep working on its own ("keep going overnight", "work on this while I'm away", "babysit this run", "check on it every hour"), before ending a turn that has long-running jobs in flight, or when an unattended run has stalled silently.
---

# Heartbeat for unattended runs

A session only runs when something wakes it. A turn that ends with prose and no tool call stops the run until a
person pokes it, and a waiter for an event that never comes gives only silence. Runs that stopped this way have
lost a night, then 15 hours, then 8 hours. So before you end any turn in an unattended run, leave something that
will wake you, and for any run longer than an hour or two, make one of those things a heartbeat: a recurring wake
that checks everything, whether or not an event arrived.

## Arm it

- **About hourly, just inside the cache.** Claude Code on a subscription caches the prompt for one hour (recent
  versions state the session's TTL in the ScheduleWakeup tool's description). A wake that lands inside that hour
  rereads the conversation from cache, so it's cheap. One that lands after it pays to write the whole context to the
  cache again, more than reading it at full price, and a 10-minute wake spends turns without learning anything new.
  - With `/loop`, set ScheduleWakeup to about 3300 s. That leaves a few minutes of margin.
  - With CronCreate, use `17 * * * *` (recurring, at an off-minute). The scheduler gives each job a fixed offset, so
    firings stay exactly 60 minutes apart. The cache was last refreshed at the end of the previous wake's turn, so
    the margin is how long that turn ran. A checklist pass that takes a minute or two keeps it warm. A one-line
    "nothing changed" turn sits at the edge.
  - If the cache is 5 minutes (API keys, Bedrock, Vertex, a plan in usage overage), no idle cadence stays warm.
    Choose the interval for how quickly a stall has to be noticed.
- **Keep event waiters too.** Use a background job that notifies when it exits, or a Monitor on a log. They answer in
  seconds; the heartbeat is the backstop for when they die or never fire.
- **Prove it fires.** Schedule a one-shot two minutes out and watch it arrive before relying on the schedule. Some
  hosts never wake an idle session: in the Claude desktop app's Code tab, CronCreate never fired and ScheduleWakeup ran
  88 minutes late (seen 2026-09). A terminal session (`claude`, or `claude --remote-control <name>` to reach it from a
  phone) fires on time. Keep the machine awake (`caffeinate -i` on macOS).

## Write the prompt so it stands alone

Each firing may come after a context compaction, so the prompt carries everything:

1. **"Read `<state file>` first; it is authoritative."** Keep a short state file in the repo: the goal and the
   definition of done, the current phase, each running job with its log path and its exact resume command, what is
   waiting on what, and decisions already made.
2. **The checklist:**
   1. Check whether the machine rebooted since the last wake (`uptime -s`). A reboot kills background jobs and the
      session's own schedule.
   2. Check each job: is it alive, and is its log advancing? Relaunch a dead one with the resume command from the
      state file. A waiter the harness killed isn't a killed job: read the job's own log before relaunching.
   3. Land finished work: collect results, commit, push.
   4. If nothing is running and work remains, start the next step. If you are waiting, confirm a waiter is armed.
   5. Update the state file.
3. **The standing rules** the run must keep: what not to touch, the budget, when to stop and ask.
4. **Its own deadline**, for example: "created 2026-12-09 14:17; recurring jobs expire after 30 days: re-arm by
   2027-01-06". Check CronList after any gap.

If a firing finds nothing changed, it should still run the checklist, then say so in a line and end. A quiet wake
costs little when the cache is warm.

## Keep it alive, then end it

- **Recurring jobs expire.** Read the limit in CronCreate's description (30 days in December 2026, 7 days a month
  earlier). They also die with the session. Re-arm before the deadline, and on
  every restart.
- **Run long jobs outside the harness:** `nohup`, `tmux`, or `systemd-run --user --scope` on Linux. The harness can
  stop its own background tasks (it once stopped one for "low memory" on a machine with plenty free), and a job it
  owns dies with them.
- **At a usage limit**, stop the subagents but leave the heartbeat armed: its next firing is what resumes the work
  once the limit resets.
- **Re-arm at phase changes** if the checklist changes. Delete the heartbeat only when the work is done and the
  results are where the user will look. Then say so.
