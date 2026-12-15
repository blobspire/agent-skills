# agent-skills

Skills I use with Claude Code, cleaned up for anyone to use. Each is a plain [Agent Skills](https://agentskills.io)
folder (`SKILL.md` plus any scripts), so Codex and other agents that read the format can load it too.

| Skill | Needs | What it does |
|---|---|---|
| [agent-chrome](plugins/agent-chrome/skills/agent-chrome/SKILL.md) | Linux, Claude Code with Claude in Chrome | Gives the agents on an always-on Linux machine their own Chrome, signed in only to the sites you choose. It keeps running when your laptop is closed; one command opens it on your own computer over SSH, you sign in to a site and close it, and the agents can use that site from then on. |
| [fresh-eyes-review](plugins/fresh-eyes-review/skills/fresh-eyes-review/SKILL.md) | An agent that can start subagents | Adversarial review before a change ships. Independent reviewers prove bugs by running the code, you reproduce every finding before fixing it, and the fixes are reviewed in turn until a round finds nothing blocking. |
| [heartbeat](plugins/heartbeat/skills/heartbeat/SKILL.md) | Claude Code (the pattern carries over) | Keeps an unattended session working for hours or days. An hourly wake-up, timed to land inside the one-hour prompt cache so it stays cheap, reads a state file, revives dead jobs, lands finished work and starts the next step. |
| [idle-queue](plugins/idle-queue/skills/idle-queue/SKILL.md) | Linux with systemd | One shared job queue for the agents on a machine. Jobs run one at a time in a nightly window and, with an idle check, by day too whenever nobody needs the machine; a job stops when the window ends or someone needs the machine (then it goes back in the queue), and the agent that queued it is woken when it finishes, so it can queue a follow-up at once. For GPU runs and smoke tests of cluster jobs on a machine people also use. Called night-queue before 2.0.0: [moving to the new name](#night-queue-is-now-idle-queue). |
| [offload](plugins/offload/skills/offload/SKILL.md) | Linux 6.12+ or macOS, Python 3.10+, an OpenAI-compatible API | Hands reviews, boilerplate, small features and questions to agents on another LLM API, such as a university cluster or a self-hosted model. Each job runs OpenCode on a throwaway copy in an OS sandbox, and returns findings with their repros re-run, or a patch with its test result. |
| [synced-episode-viewer](plugins/synced-episode-viewer/skills/synced-episode-viewer/SKILL.md) | Python | Builds a page that plays robot or agent episodes side by side on one clock, with per-step telemetry lanes, event spans and verdicts under each video. Ships a library, a self-test and a headless browser check. |

## Install

**Claude Code.** Each skill is its own plugin. `all` installs every one of them:

```
/plugin marketplace add blobspire/agent-skills
/plugin install all@blobspire-skills
```

Or pick only the ones you want:

```
/plugin install agent-chrome@blobspire-skills
/plugin install fresh-eyes-review@blobspire-skills
/plugin install heartbeat@blobspire-skills
/plugin install idle-queue@blobspire-skills
/plugin install offload@blobspire-skills
/plugin install synced-episode-viewer@blobspire-skills
```

`all` holds no skills itself; it depends on the others, so each skill keeps its own version and updates. To drop one
skill after installing `all`, uninstall `all` first (the skills stay installed), then uninstall the skill you don't
want.

A plugin's skill is named with the plugin in front (`fresh-eyes-review:fresh-eyes-review`). Ask for it in plain words
("give this a fresh-eyes review") or type the name.

**Codex, Cursor, Gemini CLI and others**, with the [skills](https://github.com/vercel-labs/skills) installer. It
offers every skill; `--skill` picks one:

```
npx skills add blobspire/agent-skills -g -a codex
npx skills add blobspire/agent-skills --skill fresh-eyes-review -g -a codex
```

**By hand:** copy a folder from `plugins/<name>/skills/` into your agent's skills directory (`~/.claude/skills/`,
`~/.codex/skills/`, …).

Read a skill before installing it, as you would any code you run: these tell an agent what to do on your machine.

### night-queue is now idle-queue

It runs jobs by day too, whenever the machine is idle, so its old name was misleading. Two things to update, in this order:

1. **The skill.** In Claude Code, run `/plugin marketplace update blobspire-skills`, which carries your setting over to
   the new name, then `/plugin install idle-queue@blobspire-skills`, also if you installed `all` (updating that doesn't
   fetch the renamed skill). With the `skills` installer, `npx skills remove night-queue`, then add `idle-queue` as
   above. By hand, replace the folder.
2. **Each machine that runs the queue.** Until you do this it goes on working as `night-queue`. Ask your agent to move it,
   or run `idle-queue migrate` from the skill's `scripts/` folder while no job runs. It keeps the jobs, logs, settings
   and timer, and leaves the old command, folder and names working as links. An idle check that goes by the name of a
   job's systemd scope must know the new one first. The skill's
   [Moving from night-queue](plugins/idle-queue/skills/idle-queue/SKILL.md#moving-from-night-queue) has the steps.

## What each one costs and needs

- **agent-chrome** needs a Linux machine with a systemd user session, Google Chrome, TigerVNC and openbox, plus the
  Claude in Chrome extension; you view it from macOS or Linux over SSH. Its limit is the list of sites you sign in to:
  every agent on that machine shares them, and the Claude extension in your everyday browser can still be in reach. The
  skill says which accounts to keep out, and has a hook that keeps sessions on the right browser.
- **fresh-eyes-review** spends tokens: one strong reviewer has used about 280k, and a long review ran 29 reviewers
  over 11 hours. The skill tells the agent to size the review by where the next real bug most likely is.
- **heartbeat** is written for Claude Code: it uses CronCreate or `/loop`, and needs a host that wakes an idle session
  (a terminal session does). The skill makes the agent prove the wake-up fires before relying on it. The pattern
  carries over to any agent with a scheduler.
- **idle-queue** is a bash script for Linux with a systemd user session (and lingering on, so the timer runs while
  nobody is logged in). Its `install` adds a systemd user timer that runs queued jobs every night, so the skill tells
  the agent to ask the machine's owner first; the owner picks the window, a one-line policy for what the spare time
  is for, and optionally an idle check: a command, written for that machine, that says whether anyone needs it, so
  jobs also run by day while it is free. A busy machine pauses a job (SIGSTOP) rather than ending it, unless it was
  added with `--no-pause`. Jobs run in priority order, except that, with a memory floor set, a job that fits in memory
  goes before one that doesn't; packing short jobs into the gap before a known busy time (duration-aware backfill) is
  a possible later addition.
- **offload** needs an OpenAI-compatible API that streams and supports tool calls, git, Python 3.10+, and Linux 6.12+
  or macOS. It downloads OpenCode (about 120 MB). It sends the code of the repos you allow to that API, so its config
  lists them. The work is a weaker model's: the skill tells your agent what to check.
- **synced-episode-viewer** needs Python with `numpy`, `Pillow` and `av` (PyAV). The browser check needs Firefox. The
  page publishes as a claude.ai Artifact or as a standalone folder for any static host.

## Related

- [agent-sync](https://github.com/blobspire/agent-sync) keeps a Claude Code setup (skills, settings, notes) in sync
  across computers.
- [docket](https://github.com/blobspire/docket) gives you one queue for everything your agents need from you.
- [rc](https://github.com/blobspire/rc) starts Claude Code and Codex Remote Control sessions on your other computers and
  reconnects them, including after you switch a computer to another Claude account. It comes with its own skill.

## Contributing

Issues and pull requests are welcome. `python scripts/check_repo.py` checks that the manifests agree, and
`python -m unittest discover tests` tests that checker, agent-chrome, idle-queue and offload (agent-chrome and
idle-queue in full only on Linux). A change to a plugin's files needs a version bump in its
`plugin.json`, since installed copies update by version (CI checks this).

MIT licensed.
