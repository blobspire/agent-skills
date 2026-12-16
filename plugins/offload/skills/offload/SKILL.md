---
name: offload
description: Hand reviews, boilerplate, small features, questions about a repo and log triage to agents running on another LLM API (a university or company cluster, a self-hosted model, any OpenAI-compatible endpoint), to save your own subscription or to get a reviewer that doesn't share your blind spots. Each job runs OpenCode on a throwaway copy in an OS sandbox and returns findings with re-run repros, or a patch with its test result. Use when orchestrating work that a cheaper model can do and you can check, for an extra independent reviewer, when the user says to use their other models, or to set this up on a machine.
---

# Offload

One command gives a job to an agent on another model. You keep the judgment: what to hand over, and whether the
result is right.

```
scripts/offload review    --repo DIR [--base main] [--focus "..."]... [--brief FILE]
scripts/offload implement --repo DIR --brief FILE [--check "CMD"]
scripts/offload ask "QUESTION" [--repo DIR] [--input log.txt]
```

`scripts/offload` is in this skill's folder. Jobs take minutes, and a thorough review can take hours (it may use 4 by
default), so start each one in the background (in Claude Code, Bash with `run_in_background`) and go on with other
work. Every job prints one JSON object. Nothing is written to your
repo. `--input -` reads stdin.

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
included.

One command can run several reviewers side by side: one for each model that `mode_models.review` lists in the config,
and for each `--focus` you give, so two models and three `--focus` make six. `--model` picks a single model instead.
The findings come back merged, each saying which `model` (and `focus`) found it, with a `reviewers` list that has each
reviewer's count, time, usage and any error. A reviewer that fails costs only its own findings. Several reviewers find
more than one: give each `--focus` a risk surface of its own (the code that moves things, the error and kill paths,
the reports and records), not the same request in other words.

Each reviewer runs code, the project's tests among them, and offload doesn't limit their memory. On a machine that other
people or jobs share, start the command through that machine's job queue or with a memory limit, and say in the brief
which checks are safe to run there.

Put in the brief what a reviewer can't guess: what was built, how to run it, and failures that were there before. Don't
put in your own suspicions or conclusions: an independent read is what you are paying for.

Each finding has a `severity`, a `confidence`, the agent's `repro`, and `rerun`: the repro's exit code and output, run
again on a clean copy of the change. Read `rerun`, not the agent's account of it:
- it shows the failure: check that the expected behaviour is really what the code should do, then fix it;
- it shows something else, or an error in the repro itself: treat the finding as a guess;
- it has an `error`: the repro couldn't be run, and the error says why;
- there is none: the agent only read the code, so reproduce it yourself before you act.

`not_checked` is what the reviewer couldn't exercise. Cover it yourself or say it wasn't covered.

Judge each finding yourself. `severity` is often overstated, and a reviewer sometimes reports as a bug behaviour that
the code or its documents describe as a deliberate choice: check that before you fix it.

Use these reviewers for the repeated rounds, and keep a strong reviewer for the last one. Two open models, at their
highest thinking settings, were replayed on five pull requests with 33 serious bugs that a stronger model's reviews had
found. One pass of the better model found 15 of them, and 5 with only short instructions; the other model found 2.
Three passes with a `--focus` each found 9 of 19 where one pass found 6, and all the passes together found 19, but
never the two most dangerous bugs on one of them. Almost every finding was real, and they found real bugs that the
stronger model had missed. A review took 20 to 100 minutes. So an empty list doesn't show that a change is safe to
ship.

## Implement

Write the brief for someone who has never seen the project: the files to touch, the behaviour wanted with an example,
what is out of scope, and what done looks like. `--check` is the gate. The tool runs it after the agent stops, on a new
copy of the repo with the patch applied, and sends a failure back up to `--rounds` times (default 2). What `--setup`
installed is put back as it was first, so a change the agent made there can't make the check pass. The check also runs
once before the agent starts, for a quarter of `--minutes` at most. Give a check that could hang a time limit of its
own: after the agent it may use up all the time that is left.

The result names a `patch`. Read it before you apply it (`git apply <patch>`), then run the checks in your own tree:
- `check.passed_before_the_change: true` means the check proves nothing about the new behaviour (`null`: it was stopped
  before it could tell);
- a note that lines were removed from existing tests means the gate may have been weakened;
- a note about files git ignores names what the agent made or changed that can't be in a patch;
- a note that `--setup` changed the same files means the patch has those changes too, such as a lock file's;
- a note that the patch lacks files that `--setup` made or changed means the check passed with them in place. If the new
  code needs them (a dependency added to `pyproject.toml`, a generated module), make the same change in your tree, or
  the patch won't work there;
- a note that the patch changes `pyproject.toml` or the like means nobody has installed from it yet, so do that first.

You sign off on the change as if you wrote it.

## Dependencies

The copy has only what git would commit, so there is no virtual environment or `node_modules`. Either:
- `--setup "uv sync --frozen"` installs them in the copy first. It runs outside the sandbox, with the network, and
  executes whatever the project's install step does. A server it starts is stopped when it ends, so start servers in
  `--check` or say in the brief how to;
- or `--allow-read /path/to/repo/.venv` lets the agent use an environment you already have. Say in the brief how to
  call it. If the project is installed in it as editable, imports would go to your checkout, so add
  `PYTHONPATH=src` (or the project's equivalent) to the command. Pass `--allow-read` again for anything else the code
  needs, such as a sibling repo it imports; without it, the agent can only list those parts under `not_checked`.

## Exit codes

| | |
|---|---|
| 0 | The result is ready |
| 2 | Usage, setup or config problem; the message says which |
| 3 | The agent gave nothing usable. Try once more or another `--model`, then do it yourself |
| 4 | The API can't be reached, refused the request or stopped halfway |
| 5 | There is a patch, but `--check` still fails |
| 124 | Out of time (`--minutes`) |
| 1 | A bug in `offload` |

A result with an `error` and also findings, a patch or an answer is unfinished work: use what is there, and don't
count the job as done. The agent never gets more than `--minutes`, but the tool gives its own reruns and checks at
least 5 minutes after that if they need it. A reviewer that is still working when a fifth of the time is left (5 minutes
at most) is told to write down what it has, and so is an agent answering a question about a repo. A note says so: what
it reports counts, but it didn't look at everything.

`offload doctor` checks the sandbox, the route, the key and the models. `offload jobs` lists recent jobs. Each job's
folder (`job` in the result) keeps the prompts, the agent's full transcript and the logs for 14 days.

## What the sandbox does

The agent can write only in its job folder, and read only that folder, the system and common toolchains: not your home
folder, your other repos, or any credentials. It can't signal other processes, or make a file grow past 4 GB (8 on
macOS). The API key stays in the `offload` process, which relays the model requests. After the agent stops, nothing of
its git repository is trusted or used.
- **Linux** (Landlock and seccomp, kernel 6.12+): outgoing TCP is limited to ephemeral ports, so the agent's own test
  servers work while SSH, HTTP(S) and services on fixed ports don't. UDP and other kinds of network socket, such as a
  robot's CAN bus, are blocked. Still open to it: a service on an ephemeral port, shared memory in `/dev/shm`, a local
  service that listens on a unix socket (a database, Docker), and the permissions and dates (not the contents) of files
  you own.
- **macOS** (`sandbox-exec`): no host but this machine is reachable, but every local port is. A process that detaches
  from the agent within a second can outlive the job, still sandboxed.

It guards against a model's mistakes. It isn't built to hold hostile code, so don't point it at a repo you don't trust.

New files that look like secrets (`.env`, keys, tokens) or are over 5 MB are left out of the copy, and a note names
them. Secrets committed to git are not left out: whatever is in the repo's history can be sent to the API. Submodules
are empty unless `--setup` fills them (`git submodule update --init`), and Git LFS files are pointers.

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
    "big-coder": {"context": 1000000, "output": 65536},
    "other-coder": {"context": 131072, "output": 32768}
  },
  "mode_models": {"review": ["big-coder", "other-coder"]},
  "repos": ["my-lab/*", "me/one-project"],
  "concurrency": 4
}
```

- `key`: the first source that has one is used: an environment variable, a file holding only the key, or `FILE:NAME`
  for a `NAME=value` line. Keep the file private (`chmod 600`).
- `routes`: tried in order. `direct`; `ssh:HOST` opens a tunnel through a machine that can reach the API;
  `unix:SOCKET` uses a socket that already forwards to it.
- `models`: the API's ids, with the context and output limits it really has. The agent compacts its history before it
  reaches `context`. Where the API offers a model at several thinking levels, reviews do much better at the highest.
  `output` is the most one reply may use, and with most APIs a model's thinking counts in it, so give a thinking model
  room: a reply cut off mid-thought is wasted.
- `mode_models` (optional): a different default per mode, such as `{"ask": "other-coder"}`. `review` may list several
  models: each review then has a reviewer on each.
- `repos`: patterns for a remote's `OWNER/NAME`, or for a path. Leave it out only if every repo may be sent.
- `concurrency`: requests at a time to each model, over all jobs on this machine. Stay under the API's per-user
  limit.
- `read_paths` (optional): more folders every agent may read, such as a toolchain in an unusual place.

Then run `offload setup`. It downloads OpenCode (about 120 MB, a pinned version with its checksum verified) and runs
`doctor`, which tries to break out of the sandbox and must report that it holds. A machine where it doesn't hold, such
as one with an older kernel, can't run agent jobs, only `ask` without `--repo`.

Before relying on a model, replay a few past changes whose bugs you already know (`--base` the parent, `--head` the
commit before the fixes), and see what it finds and what it makes up.
