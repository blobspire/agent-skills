---
name: fresh-eyes-review
description: Adversarial review of a change before it ships. Independent reviewers hunt for bugs by running the code, every finding is reproduced before it's fixed, and the fixes are reviewed in turn until a round finds nothing blocking. Use before merging a feature, milestone or PR, when asked for a "fresh eyes" review or an audit, or when you want proof the code works rather than an opinion that it looks fine.
---

# Fresh-eyes review

Whoever wrote a change believed it worked, so the bugs left in it are the ones the author can't see. Get reviewers who
didn't write it, and have them prove bugs by running the code. Reading code forms a hypothesis; running it confirms one.

## What the review has to do

- **Review what ships.** Cover the diff, and the way it actually runs: the real entry point, real config, a cold
  start. Write the commands to build, test and run it, plus the current check-suite result (the baseline), into one
  brief every reviewer reads.
- **Cover each risk surface the change touches,** with someone who exercises it:
  - render and click the UI, and read the console;
  - force the interleavings;
  - run the migration on realistic data;
  - call the API across its real boundary;
  - attempt the bypass.

  Surfaces the change doesn't touch need no reviewer.
- **Check the tests are real evidence.** A new test must fail when its fix is reverted, and must grade against
  something other than the code under test.
- **Reviewers report and don't edit.** Parallel editors corrupt one tree, and unchecked fixes turn false findings into
  real bugs. A reviewer that changes state (servers, ports, files) gets its own worktree and its own ports. In Claude
  Code, make the worktree yourself (`git worktree add <path> -b <branch>`) rather than using the Agent tool's
  `isolation: "worktree"`, which puts it under `.claude/worktrees/`: that folder can count as protected config, so in
  auto mode every command the reviewer runs there may ask the user for approval. If the project's instructions put
  worktrees under `.claude/worktrees/` and its settings allow them, follow the project.
- **Have reviewers grade a frozen copy** of the commit under review (`git archive <sha> | tar -x -C <dir>`), not the
  worktree you keep editing while they work. Otherwise your fixes land mid-review and produce false findings. Run one
  gate at a time, with nothing else of yours on the machine: a quiet machine is part of a green result.
- **Reproduce every finding yourself before acting on it.** Record rejected findings, with the evidence, so later
  rounds don't relitigate them.
- **Fix what blocks shipping:** broken or unsafe on the shipped path, data loss, or a real behaviour change. Each fix
  gets a regression test that fails when the fix is reverted. Log the rest instead of fixing it inside the loop.
- **Fixes are new, unreviewed code.** Review the fix diff, and the code it touches, until a round finds nothing
  blocking.
  - If the same seam breaks again, redesign it rather than patching it again.
  - If findings stop narrowing, run the real job (a smoke, the deployment path) instead of another round.
- **Don't push a change with a known blocking bug.**

## What a reviewer's brief contains
- the premise: assume there are bugs, and confirm each one by running something;
- its surface;
- what was built;
- the git range, which from round 2 on is the fix diff;
- how to run it, and the baseline failures that aren't this diff's fault;
- its workspace;
- what earlier rounds fixed or rejected;
- the report it owes: each finding with a repro command, observed versus expected, severity, and how sure it is.
  Plus what it probed and found clean.

## Cost
Reviews are expensive. One strong reviewer at high effort has used about 280k tokens, and one review ran 8 rounds
with 29 reviewers over 11 hours, plateauing from round 2 to round 6. Keep to any budget the user's instructions set.
Choose the reviewers, their model and effort, and the number of rounds by where the next real bug most likely is.

### Rounds on another model's API
If the `offload` skill is set up and its config allows this repo, its reviewers run on another model's API: use them
for every round but the last, in place of your own reviewers.
- **One command per round:** `offload review` with a `--focus` for each risk surface, `--base`/`--head` set to the
  range under review (from round 2, the fix diff), and the reviewer's brief from above as `--brief`. It runs a reviewer
  for each model its config lists and each `--focus`, side by side, and merges their findings. It may take hours: run it
  in the background, through the machine's job queue if it is shared.
- **Their findings are leads, like anyone's:** it reruns each repro on a clean copy, and you still reproduce each one
  before acting. Expect overstated severities, and deliberate, documented behaviour reported as a bug.
- **The last round is a strong reviewer's,** your own, on the whole change, before you call it clean. These reviewers
  found about half of the serious bugs that a strong one found, and they missed the most dangerous ones. If that round
  finds something blocking, fix it, review the fix diff on the API again, and end with a strong reviewer once more.
- **Where a missed bug harms people, equipment or data**, also give that surface a strong reviewer in the first round.
- **If the repo isn't allowed, don't send it** and don't edit the list: run every round with your own reviewers.

## Report
The user often reads this after the fact. Include:
- one row per round: the diff reviewed, the reviewers, blocking findings found and fixed, findings rejected, rough
  cost, and why you ran another round or stopped;
- deferred items, and where they're logged;
- the final check-suite output;
- a verdict: **clean**, **clean with deferrals**, or **not converging (don't ship)**.
