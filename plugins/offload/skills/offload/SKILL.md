---
name: offload
description: Hand reviews, boilerplate, small features, questions about a repo and log triage to agents running on another LLM API (a university or company cluster, a self-hosted model, any OpenAI-compatible endpoint), to save your own subscription or to get a reviewer that doesn't share your blind spots. Each job runs OpenCode on a throwaway clone in an OS sandbox and returns findings with re-run repros, or a patch with its test result. Use when orchestrating work that a cheaper model can do and you can check, for an extra independent reviewer, when the user says to use their other models, or to set this up on a machine.
---

# Offload

One command gives a job to an agent on another model. You keep the judgment: what to hand over, and whether the
result is right.

```
scripts/offload review    --repo DIR [--base main] [--focus "..."] [--brief FILE]
scripts/offload implement --repo DIR --brief FILE [--check "CMD"]
scripts/offload ask "QUESTION" [--repo DIR] [< log.txt]
```

`scripts/offload` is in this skill's folder. Jobs take minutes, so start each one in the background (in Claude Code,
Bash with `run_in_background`) and go on with other work. Every job prints one JSON object. Nothing is written to your
repo.

If it says the repo isn't one it allows, stop there. The list in its config is the owner's decision about which code
may go to that API: do the work another way, and don't edit the list.

## What to hand over

- **Reviews** suit it best: a wrong finding costs you one look, and every finding comes with its repro already re-run.
- **Building** suits work with a clear brief and a check that would fail if the work were wrong: boilerplate, a parser,
  an endpoint like its neighbours, tests for existing code. Keep design, cross-cutting changes and anything subtle.
- **Questions** suit "where is X handled", "does anything call Y with a null", "why did this log stop".
- **Watching a job:** wait for it with a plain script that exits on a condition. Use `ask` on the log only when
  someone has to interpret it, for example when the script sees no progress.
- **Web research** doesn't work: the agent has no internet.

## Review

`--base` defaults to the repo's main branch. Without `--head` it reviews the working tree, uncommitted and new files
included. Run several at once for more coverage: one per risk surface with a different `--focus`, or the same one with
a different `--model`.

Put in the brief what a reviewer can't guess: what was built, how to run it, and failures that were there before. Don't
put in your own suspicions or conclusions: an independent read is what you are paying for.

Each finding has a `severity`, a `confidence`, the agent's `repro`, and `rerun`: the repro's exit code and output, run
again on a clean copy of the change. Read `rerun`, not the agent's account of it:
- it shows the failure: check that the expected behaviour is really what the code should do, then fix it;
- it shows something else, or an error in the repro itself: treat the finding as a guess;
- there is none: the agent only read the code, so reproduce it yourself before you act.

`not_checked` is what the reviewer couldn't exercise. Cover it yourself or say it wasn't covered. An empty list of
findings from one weaker reviewer is not proof that a change is safe to ship.

## Implement

Write the brief for someone who has never seen the project: the files to touch, the behaviour wanted with an example,
what is out of scope, and what done looks like. `--check` is the gate. The tool runs it after the agent stops, and sends
a failure back up to `--rounds` times (default 2).

The result names a `patch`. Read it before you apply it (`git apply <patch>`), then run the checks in your own tree:
- `check.passed_before_the_change: true` means the check proves nothing about the new behaviour;
- a note that lines were removed from existing tests means the gate may have been weakened.

You sign off on the change as if you wrote it.

## Dependencies

The clone has only what git tracks, so there is no virtual environment or `node_modules`. Either:
- `--setup "uv sync --frozen"` installs them in the clone first. It runs outside the sandbox, with the network, and
  executes whatever the project's install step does;
- or `--allow-read /path/to/repo/.venv` lets the agent use an environment you already have. Say in the brief how to
  call it. If the project is installed in it as editable, imports would go to your checkout, so add
  `PYTHONPATH=src` (or the project's equivalent) to the command.

## Exit codes

| | |
|---|---|
| 0 | The result is ready |
| 2 | Usage, setup or config problem; the message says which |
| 3 | The agent gave nothing usable. Try once more or another `--model`, then do it yourself |
| 4 | The API can't be reached or refused the request |
| 5 | There is a patch, but `--check` still fails |
| 124 | Out of time (`--minutes`). A partial patch, if there is one, is in the result |

`offload doctor` checks the sandbox, the route, the key and the models. `offload jobs` lists recent jobs. Each job's
folder (`job` in the result) keeps the prompts, the agent's full transcript and the logs for 14 days.

## What the sandbox does

The agent can write only in its job folder, and read only that folder, the system and common toolchains: not your home
folder, your other repos, or any credentials. It can't signal other processes. The API key stays in the `offload`
process, which relays the model requests.
- **Linux** (Landlock and seccomp, kernel 6.7+): outgoing TCP is limited to ephemeral ports, so the agent's own test
  servers work while SSH, HTTP(S) and services on fixed ports don't. UDP is blocked. Not blocked: an unusual service on
  a high port, and a unix socket whose path the agent knows.
- **macOS** (`sandbox-exec`): no host but this machine is reachable, but every local port is.

It guards against a model's mistakes. It isn't built to hold hostile code, so don't point it at a repo you don't trust.

Files that look like secrets (`.env`, keys) and untracked files over 5 MB are left out of the clone. Secrets committed
to git are not: whatever git tracks can be sent to the API.

## Set it up (once per machine)

Ask the owner first: which API, which models, and which repos may be sent there. Then write
`~/.config/offload/config.json`:

```json
{
  "base_url": "https://llm.example.edu/api/v1",
  "key": ["env:LLM_API_KEY", "~/.config/offload/key", "~/project/.env:LLM_API_KEY"],
  "routes": ["direct", "ssh:campus-host"],
  "default_model": "big-coder",
  "models": {
    "big-coder": {"context": 1000000, "output": 16384},
    "other-coder": {"context": 131072, "output": 16384}
  },
  "repos": ["my-lab/*", "me/one-project"],
  "concurrency": 4
}
```

- `key`: the first source that has one is used: an environment variable, a file holding only the key, or `FILE:NAME`
  for a `NAME=value` line. Keep the file private (`chmod 600`).
- `routes`: tried in order. `direct`; `ssh:HOST` opens a tunnel through a machine that can reach the API;
  `unix:SOCKET` uses a socket that already forwards to it.
- `models`: the API's ids, with the context and output limits it really has. The agent compacts its history before it
  reaches `context`.
- `mode_models` (optional): a different default per mode, such as `{"review": "other-coder"}`.
- `repos`: patterns for a remote's `OWNER/NAME`, or for a path. Leave it out only if every repo may be sent.
- `concurrency`: requests at a time, over all jobs on this machine. Stay under the API's per-user limit.
- `read_paths` (optional): more folders every agent may read, such as a toolchain in an unusual place.

Then run `offload setup`. It downloads OpenCode (about 120 MB, a pinned version with its checksum verified) and runs
`doctor`, which tries to break out of the sandbox and must report that it holds.

Before relying on a model, replay a few past changes whose bugs you already know (`--base` the parent, `--head` the
commit before the fixes), and see what it finds and what it makes up.
