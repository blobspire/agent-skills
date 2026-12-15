r"""Tests for `idle-queue migrate`: moving an install of night-queue, the tool's name before 2.0.0, to the new name.

Each test installs the old version, the script as it was released (out of this repo's history), into a throwaway HOME,
gives it jobs and waiters, and migrates it. The service manager is a stand-in that starts the units' commands; the real
one can't be reached from here, and neither can a real queue. RealManager is the exception: it runs the same move under
the real service manager, with unit names of its own. Linux only; standard library only. About ten minutes.
"""
from __future__ import annotations

import concurrent.futures
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_idle_queue as base  # noqa: E402

IQ = base.NQ
NEW = re.search(r"(?m)^VERSION=([0-9.]+)$", IQ.read_text())[1]            # the version these tests build on
# night-queue 1.2.0 and 1.2.1, or an installed copy to test with instead
OLD = {"1.2.0": "f3a1d66", "1.2.1": "33ae6d1"}
OLD_COPY = os.environ.get("IDLE_QUEUE_TEST_OLD")

# A service manager for one user, as far as these tests need one: `enable`, `disable`, `start`, `show`, `is-enabled`.
# A unit is the file in $HOME/.config/systemd/user (a link is an alias), and a service is its ExecStart in a session of
# its own, with its Environment. It remembers the units as they were when it last read them (NeedDaemonReload).
SYSTEMCTL = r'''#!/usr/bin/env python3
import os, re, subprocess, sys
from pathlib import Path
state, units = Path(os.environ["FAKE_MANAGER"]), Path(os.environ["HOME"]) / ".config/systemd/user"
args = [a for a in sys.argv[1:] if a not in ("--user", "--no-block", "--no-pager", "--value")]
with open(state / "calls", "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\n")
if (state / "silent").exists():
    sys.exit("Failed to connect to bus")
cmd, rest = args[0], args[1:]
now = "--now" in rest
rest = [a for a in rest if a != "--now"]

def file(unit):
    p = units / unit
    return p.resolve() if p.is_file() else None

def running(unit):
    f, p = file(unit), None
    p = state / f"{f.name if f else unit}.pid"
    try:
        pid = int(p.read_text())
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, ValueError):
        return False

def start(unit):
    f = file(unit)
    if not f:
        sys.exit(f"Unit {unit} not found.")
    if running(unit):
        return
    body = f.read_text()
    env = {"HOME": os.environ["HOME"], "FAKE_MANAGER": str(state)}
    env.update(m.split("=", 1) for m in re.findall(r'^Environment="(.*)"$', body, re.M))
    argv = [re.search(r'^ExecStart="(.*)" run$', body, re.M)[1], "run"]
    with open(state / "journal", "a") as out:
        p = subprocess.Popen(argv, env=env, start_new_session=True, stdin=subprocess.DEVNULL, stdout=out, stderr=out)
    (state / f"{f.name}.pid").write_text(str(p.pid))
    with open(state / "pids", "a") as out:
        out.write(f"{p.pid}\n")

def view():
    return repr(sorted((p.name, os.readlink(p) if p.is_symlink() else p.read_text()) for p in units.glob("*-queue.*") if p.is_file()))

if cmd == "show-environment":
    print("PATH=/usr/bin")
elif cmd == "show":
    prop, unit = rest[1], rest[2]
    loaded = state / "loaded"
    print({"FragmentPath": file(unit) or "", "ActiveState": "activating" if running(unit) else "inactive",
           "NeedDaemonReload": "no" if loaded.exists() and loaded.read_text() == view() else "yes"}[prop])
elif cmd == "is-enabled":
    f = file(rest[0])
    word = "not-found" if not f else "alias" if f.name != rest[0] else \
        "enabled" if (state / f"{rest[0]}.enabled").exists() else "disabled"
    print(word)
    sys.exit(word != "enabled")
elif cmd in ("enable", "disable"):
    if file(rest[0]) is None or file(rest[0]).name != rest[0]:
        sys.exit(f"Failed to {cmd} unit: {rest[0]}")
    mark = state / f"{rest[0]}.enabled"
    mark.touch() if cmd == "enable" else mark.unlink(missing_ok=True)
    if cmd == "enable" and now:                                  # OnStartupSec has long passed
        start(rest[0].replace(".timer", ".service"))
elif cmd == "start":
    start(rest[0])
elif cmd not in ("daemon-reload", "list-timers"):
    sys.exit(f"the stand-in doesn't know: {args}")
if cmd in ("enable", "disable", "daemon-reload"):
    (state / "loaded").write_text(view())
'''

# Stands in for each command with which migrate changes something. It counts them (one that is repeated while it waits
# for something, once), and in front of number $KILL_AT it kills migrate and everything migrate started: what a power cut
# or an OOM kill would leave.
SHIM = r'''#!/bin/bash
n=$(cat "$SHIM_DIR/count" 2>/dev/null || echo 0) last=$(tail -n 1 "$SHIM_DIR/calls" 2>/dev/null) again=1
if [ "$last" != "$n ${0##*/} $*" ]; then again=""; n=$((n + 1)); echo $n > "$SHIM_DIR/count"; echo "$n ${0##*/} $*" >> "$SHIM_DIR/calls"; fi
if [ "$n" = "$KILL_AT" ] && [ -z "$again" ]; then kill -KILL -- "-$(ps -o sid= $$ | tr -d ' ')"; kill -KILL -- "-$(ps -o pgid= $$ | tr -d ' ')"; fi
PATH=${PATH#"$SHIM_DIR:"}; exec "${0##*/}" "$@"
'''
SHIMMED = ("mv", "ln", "cp", "rm", "mkdir", "touch", "chmod", "systemctl", "python3")


def program(path: Path, text: str) -> None:
    """Write an executable, from a process of its own: were it open for writing here when another thread forks, that
    child would hold it open a moment longer, and running it would fail with "Text file busy"."""
    subprocess.run(["install", "-m", "755", "/dev/stdin", str(path)], input=text, text=True, check=True)


def old_script(version: str) -> str:
    if OLD_COPY:
        return Path(OLD_COPY).read_text()
    r = subprocess.run(["git", "-C", str(base.REPO), "show",
                        f"{OLD[version]}:plugins/night-queue/skills/night-queue/scripts/night-queue"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise unittest.SkipTest(f"night-queue {version} is not in this checkout's history (a shallow clone or a copy)")
    return r.stdout


class Machine:
    """A throwaway HOME with the old version installed the way its users have it: every path at its default but the
    queue's folder, an idle check, the timer on."""

    def __init__(self, version: str = "1.2.0", extra: str = "", check: str = "echo nobody around", window: bool = False,
                 enable: bool = True, dir_name: str = "night-queue", hasty: bool = False) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="iq-migrate-"))
        self.home, self.fake, self.bin = self.tmp / "home", self.tmp / "manager", self.tmp / "fakebin"
        for d in (self.home, self.fake, self.bin, self.tmp / "jobs"):
            d.mkdir()
        program(self.bin / "systemctl", SYSTEMCTL)
        self.env = {**base.clean_env(), "HOME": str(self.home), "FAKE_MANAGER": str(self.fake),
                    "PATH": f"{self.bin}:{self.home}/.local/bin:{os.environ['PATH']}",
                    # (nothing here may reach the real service manager, whatever the script does)
                    "XDG_RUNTIME_DIR": str(self.tmp / "none"), "NIGHT_QUEUE_WAIT_POLL_S": "0.3"}
        self.env.pop("DBUS_SESSION_BUS_ADDRESS", None)
        assert shutil.which("systemctl", path=self.env["PATH"]) == str(self.bin / "systemctl")
        self.old = self.home / "runs" / dir_name
        self.new = self.home / "runs" / dir_name.replace("night", "idle")
        self.cmd = self.home / ".local/bin/night-queue"
        self.newcmd = self.home / ".local/bin/idle-queue"
        self.cfg = self.home / ".config/night-queue/config"
        self.units = self.home / ".config/systemd/user"
        self.procs: list[subprocess.Popen] = []
        src = self.tmp / "night-queue"
        self.released = old_script(version)
        if hasty:     # for the tests that migrate a hundred times: its runner gives up on the lock after 2 s, not 10
            assert self.released.count("flock -w 10 9") == 1
            self.released = self.released.replace("flock -w 10 9", "flock -w 2 9")
        program(src, self.released)
        now = time.localtime()
        hours = [(now.tm_hour + h) % 24 for h in ((-1, 2) if window else (2, 3))]
        args = ["install", "--start", f"{hours[0]:02d}:00", "--stop", f"{hours[1]:02d}:30", "--dir", str(self.old),
                "--policy", "it's for research", "--memory-max", "3G"]
        if check:
            args += ["--idle-check", check, "--idle-settle", "0"]
        self.run(src, *args, "--no-enable")
        with self.cfg.open("a") as f:
            f.write("NQ_POLL_S=1\nNQ_IDLE_POLL_S=1\nNQ_IDLE_TIMEOUT_S=3\nNQ_KILL_AFTER_S=1\nNQ_MIN_LEFT_S=1\n"
                    f"NQ_JOB_SCOPE=off\n{extra}")
        if enable:
            self.systemctl("enable", "--now", "night-queue.timer")

    def close(self) -> None:
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.communicate()
        pids = [int(x) for x in (self.fake / "pids").read_text().split()] if (self.fake / "pids").exists() else []
        for pid in pids:                                         # the runners this stand-in started, each a child of nobody
            try:
                if b"-queue" in Path(f"/proc/{pid}/cmdline").read_bytes():
                    os.kill(pid, signal.SIGTERM)                 # it stops its job
            except (OSError, ProcessLookupError):
                pass
        for _ in range(100):
            if not any(Path(f"/proc/{pid}").exists() for pid in pids):
                break
            time.sleep(0.05)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run(self, cmd, *args: str, check: bool = True, env: dict | None = None, **kw) -> subprocess.CompletedProcess:
        r = subprocess.run([str(cmd), *args], env={**self.env, **(env or {})}, capture_output=True, text=True,
                           timeout=120, stdin=subprocess.DEVNULL, **kw)
        if check and r.returncode != 0:
            raise AssertionError(f"{cmd} {' '.join(args)}: rc {r.returncode}\n{r.stdout}\n{r.stderr}\n{self.log()[-3000:]}")
        return r

    def systemctl(self, *args: str) -> str:
        return self.run(self.bin / "systemctl", "--user", *args, check=False).stdout

    def start(self, cmd, *args: str) -> subprocess.Popen:
        p = subprocess.Popen([str(cmd), *args], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             stdin=subprocess.DEVNULL)
        self.procs.append(p)
        return p

    def add(self, name: str, body: str, *extra: str, cmd=None) -> str:
        path = self.tmp / "jobs" / f"{name}.sh"
        path.write_text(body)
        out = self.run(cmd or self.cmd, "add", str(path), "--owner", "agent", "--purpose", f"test {name}", *extra).stdout
        return out.splitlines()[0].split()[-1]

    def hold(self, cmd=None) -> None:
        until = time.strftime("%H:%M", time.localtime(time.time() + 3600))
        self.run(cmd or self.cmd, "hold", "--until", until, "--owner", "lead", "--reason", "the rename")

    def log(self) -> str:
        p = self.old / "runner.log"
        return p.read_text() if p.is_file() else ""

    def wait_for(self, needle: str, seconds: float = 25) -> None:
        self.until(lambda: needle in self.log(), seconds, f"{needle!r} in runner.log")

    def until(self, what, seconds: float = 25, why: str = "") -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if what():
                return
            time.sleep(0.05)
        journal = (self.fake / "journal").read_text()[-1500:] if (self.fake / "journal").exists() else ""
        raise AssertionError(f"timed out: {why}\nrunner.log:\n{self.log()[-3000:]}\njournal:\n{journal}")

    def runner_up(self) -> bool:
        return subprocess.run(["flock", "-n", str(self.old / ".lock"), "true"]).returncode != 0

    def tree(self) -> dict[str, str]:
        """Every file and link of the install: its contents, or where it leads. Not what a runner writes as it idles."""
        out = {}
        for p in sorted(self.home.rglob("*")):
            rel = str(p.relative_to(self.home))
            if p.is_symlink():
                out[rel] = "-> " + os.readlink(p)
            elif (p.is_file() and p.name not in ("idle", "runner.log", ".lock", ".hold.lock") and ".idle" not in p.name
                  and not p.name.startswith(".runner")):     # (rewritten by a runner that starts anew)
                out[rel] = p.read_text()
        return out

    def check_migrated(self, t: unittest.TestCase) -> None:
        t.assertTrue(self.new.is_dir() and not self.new.is_symlink())
        t.assertEqual(os.readlink(self.old), self.new.name)
        t.assertEqual(os.readlink(self.cmd), "idle-queue")
        t.assertEqual(self.newcmd.read_text(), IQ.read_text())
        new_cfg = self.home / ".config/idle-queue/config"
        t.assertEqual(os.readlink(self.cfg), str(new_cfg))
        t.assertIn(f"NQ_DIR={self.new}\n", new_cfg.read_text())
        for x in ("service", "timer"):
            t.assertEqual(os.readlink(self.units / f"night-queue.{x}"), f"idle-queue.{x}")
        t.assertEqual(self.systemctl("is-enabled", "idle-queue.timer").strip(), "enabled")
        t.assertFalse((self.fake / "night-queue.timer.enabled").exists())
        t.assertEqual(self.systemctl("show", "-p", "NeedDaemonReload", "--value", "idle-queue.service").strip(), "no")
        t.assertEqual(sorted(p.name for p in self.home.rglob("*.new")), [])
        t.assertEqual(self.systemctl("show", "-p", "ActiveState", "--value", "idle-queue.service").strip(), "activating")
        kept = self.new / "before-idle-queue"
        t.assertEqual(sorted(p.name for p in kept.iterdir()),
                      ["config", "night-queue", "night-queue.service", "night-queue.timer"])


LONG = 'for i in $(seq 40); do echo "{0} line $i"; done; exit {1}\n'


@unittest.skipUnless(sys.platform.startswith("linux") and all(shutil.which(x) for x in base.NEEDED), "needs Linux")
class Migrate(unittest.TestCase):
    maxDiff = None

    def machine(self, *args, **kw) -> Machine:
        m = Machine(*args, **kw)
        self.addCleanup(m.close)
        return m

    def outcome(self, waiter: subprocess.Popen, name: str, word: str, rc: int) -> None:
        """What a waiter of the old version must say: that job's rc, and the last 25 lines of its log."""
        out, err = waiter.communicate(timeout=40)
        self.assertEqual(waiter.returncode, 0, out + err)
        self.assertIn(f"night-queue job {name} ended rc {rc} (", out)
        self.assertEqual(out.split("--- last 25 lines\n")[1].splitlines(), [f"{word} line {i}" for i in range(16, 41)])
        log = re.search(r"; log: (\S+)$", out, re.M)[1]
        self.assertIn(f"{word} line 1\n", Path(log).read_text())

    def test_the_switch_between_two_jobs_with_old_waiters(self) -> None:
        """One job runs, three are queued, and agents wait for them with the old command. Hold, let the job end, migrate,
        release: every waiter gets its own job's rc and log, and the old command shows the same queue throughout."""
        for version in OLD:
            with self.subTest(old=version):
                m = self.machine(version)
                go = m.tmp / "go"
                early = m.add("early", "echo done-long-ago\n", "--priority", "05")
                m.wait_for(f"end {early} rc 0")
                a = m.add("a", f"until [ -e {go} ]; do sleep 0.1; done\n" + LONG.format("a", 0), "--priority", "10")
                m.wait_for(f"start {a} ")
                b = m.add("b", 'echo "$NIGHT_END $NIGHT_QUEUE_MODE $NIGHT_QUEUE_JOB $NIGHT_QUEUE_DIR" > "$HOME/env"\n'
                          + LONG.format("b", 3), "--priority", "20", "--max-runtime", "1h", "--needs", "one GPU")
                c = m.add("c", LONG.format("c", 0), "--priority", "30")
                d = m.add("d", "echo never\n", "--priority", "40", "--night-only")
                waiters = {n: m.start(m.cmd, "wait", n) for n in (a, b, c)}
                before = m.tree()
                for _ in range(2):                                # a job runs: refused, and nothing is different
                    r = m.run(IQ, "migrate", check=False)
                    self.assertEqual(r.returncode, 2)
                    self.assertIn(f"migrate: {a} is running. Nothing was changed. For a gap between two jobs, hold", r.stderr)
                    self.assertEqual(m.tree(), before)
                m.hold()
                go.touch()
                self.outcome(waiters[a], a, "a", 0)
                time.sleep(2.5)
                self.assertNotIn(f"start {b} ", m.log())
                files = {n: (m.old / "queue" / f"{n}.sh").read_text() for n in (b, c, d)}
                status = m.run(m.cmd, "status").stdout
                r = m.run(IQ, "migrate")
                self.assertIn(f"queue:    {m.new} (3 job(s) queued); {m.old} leads there", r.stdout)
                self.assertIn("timer:    on; the runner is up", r.stdout)
                m.check_migrated(self)
                # the old command: the same queue, the same words
                now = m.run(m.cmd, "status")
                jobs = [ln for ln in status.splitlines() if ln.startswith(("queued:", "hold:", "policy:", "window:"))]
                self.assertEqual(len(jobs), 6)
                after = [ln for ln in now.stdout.splitlines() if ln.startswith(("queued:", "hold:", "policy:", "window:"))]
                # the same, but jobs from before 2.1.0 are stopped, never paused, when the machine gets busy
                self.assertEqual([ln.replace(" [no-pause]", "") for ln in after], jobs)
                self.assertTrue(all(ln.endswith(" [no-pause]") for ln in after if ln.startswith("queued:")), after)
                self.assertEqual({n: (m.old / "queue" / f"{n}.sh").read_text() for n in (b, c, d)}, files)
                self.assertTrue(all(w.poll() is None for n, w in waiters.items() if n != a))
                self.assertIn("ended rc 0 (ok)", m.run(m.cmd, "wait", early).stdout)       # a job from before
                time.sleep(1.5)
                self.assertNotIn(f"start {b} ", m.log())          # the hold came along
                m.run(m.cmd, "release", "--owner", "lead")
                self.outcome(waiters[b], b, "b", 3)
                self.outcome(waiters[c], c, "c", 0)
                end, mode, job, where = (m.home / "env").read_text().split()
                self.assertEqual((mode, job, where), ("idle", b, str(m.new)))
                self.assertLess(abs(int(end) - time.time() - 3600), 60)
                self.assertTrue((m.old / "queue" / f"{d}.sh").exists())
                self.assertIn(f"runner up (idle-queue {NEW})", m.log())
                self.assertIn(f"runner up (night-queue {version})", m.log())
                self.assertEqual(len(list((m.new / "done").iterdir())), 4)

    def test_twice_is_as_good_as_once(self) -> None:
        m = self.machine()
        m.hold()
        m.add("a", "true\n")
        m.run(IQ, "migrate")
        tree = m.tree()
        for cmd in (IQ, m.newcmd, m.cmd):
            r = m.run(cmd, "migrate")
            self.assertIn(f"nothing to migrate: the queue here has its new name ({m.new})", r.stdout)
            self.assertIn("the runner is up", r.stdout)
            self.assertEqual(m.tree(), tree)
        m.check_migrated(self)

    def test_the_old_path_never_goes_missing(self) -> None:
        """A waiter that finds its job's file gone takes it for removed, so there must be no such moment. Three ways to
        move the folder: the mv there is, a mv that can't exchange two names, and no way to exchange them at all."""
        for how in ("as it is", "without mv --exchange", "without any"):
            with self.subTest(how=how):
                m = self.machine()
                m.hold()
                name = m.add("a", LONG.format("a", 4))
                file, gone, stop = str(m.old / "queue" / f"{name}.sh"), [0, 0], threading.Event()

                def watch() -> None:
                    while not stop.is_set():
                        gone[0] += not os.path.exists(file)
                        gone[1] += 1

                real = {x: shutil.which(x, path=m.env["PATH"]) for x in ("mv", "python3")}
                if how != "as it is":
                    program(m.bin / "mv", '#!/bin/bash\n[ "$1" != --exchange ] || exit 1\n' f'exec {real["mv"]} "$@"\n')
                if how == "without any":
                    program(m.bin / "python3", f'#!/bin/bash\n[ "$1" != -I ] || exit 1\nexec {real["python3"]} "$@"\n')
                waiter = m.start(m.cmd, "wait", name)
                watcher = threading.Thread(target=watch)
                watcher.start()
                try:
                    r = m.run(IQ, "migrate")
                finally:
                    stop.set()
                    watcher.join()
                self.assertGreater(gone[1], 1000)
                self.assertEqual(gone[0], 0, f"missing in {gone[0]} of {gone[1]} looks")
                if how == "without any":                          # the folder stays, and the new name leads to it
                    self.assertIn("so the folder stays", r.stdout)
                    self.assertTrue(m.old.is_dir() and not m.old.is_symlink())
                    self.assertEqual(os.readlink(m.new), "night-queue")
                    self.assertIn("nothing to migrate", m.run(m.newcmd, "migrate").stdout)
                else:
                    m.check_migrated(self)
                m.run(m.newcmd, "release")
                self.outcome(waiter, name, "a", 4)

    def test_no_name_goes_missing_on_the_way_back(self) -> None:
        """The runner starts anew the moment --undo has its lock, and agents may be calling either command. One that
        found its settings file gone would go by the defaults, and run, or queue into, another queue."""
        m = self.machine(hasty=True)
        m.hold()
        name = m.add("a", "true\n")
        # For the runners a slow machine: half a second between looking the settings file up and reading it.
        program(m.home / ".local/bin/stat", f'#!/bin/bash\nsleep 0.5\nexec {shutil.which("stat")} "$@"\n')
        quick = {"PATH": f"{m.bin}:{os.environ['PATH']}"}
        paths = [m.old / "queue" / f"{name}.sh", m.new / "queue" / f"{name}.sh", m.cmd, m.newcmd, m.cfg,
                 m.home / ".config/idle-queue/config"]
        for args, names in ((["migrate"], [0, 2, 4]), (["migrate", "--undo"], range(6)), (["migrate"], range(6))):
            gone, looks, stop = set(), [0], threading.Event()

            def watch() -> None:
                while not stop.is_set():
                    gone.update(str(paths[i]) for i in names if not os.path.exists(paths[i]))
                    looks[0] += 1

            watcher = threading.Thread(target=watch)
            watcher.start()
            try:
                self.assertIn("the runner is up", m.run(IQ, *args, env=quick).stdout)
            finally:
                stop.set()
                watcher.join()
            self.assertGreater(looks[0], 500)
            self.assertEqual(gone, set(), args)
        m.check_migrated(self)
        self.assertFalse((m.home / ".local/state").exists())     # no second queue, at the default place

    def test_a_runner_never_goes_by_the_defaults(self) -> None:
        """The units name the settings file. One that moves while a runner starts is found again; without one, the runner
        says so and ends. By the defaults it would have been up on an empty queue, with no idle check."""
        m = self.machine(enable=False)
        m.run(IQ, "migrate")
        new_cfg = m.home / ".config/idle-queue/config"
        looked = m.tmp / "looked"
        program(m.bin / "stat", f'#!/bin/bash\ntouch {looked}\nsleep 1\nexec {shutil.which("stat")} "$@"\n')
        m.env.update({"IDLE_QUEUE_CONFIG": str(new_cfg), "NIGHT_QUEUE_CONFIG": str(new_cfg)})
        runner = m.start(m.newcmd, "run")
        m.until(looked.exists, why="the runner looked its settings file up")
        new_cfg.replace(m.home / "c")                             # as a restore by hand would: gone here, back there
        m.cfg.unlink()
        (m.home / "c").replace(m.cfg)
        m.wait_for(f"runner up (idle-queue {NEW})")
        runner.terminate()
        runner.communicate(timeout=30)
        m.cfg.unlink()
        before = m.log()
        for cmd in (m.newcmd, m.cmd):
            r = m.run(cmd, "run", check=False)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn(f"run: the settings file {new_cfg} is gone, and a runner doesn't go by the defaults", r.stderr)
        self.assertEqual(m.log(), before)
        self.assertFalse((m.home / ".local/state").exists())

    def test_jobs_that_keep_starting_and_no_hold(self) -> None:
        """Nobody held the queue: migrate is refused while a job runs, and gets in between two of them. Every job runs
        once, whichever version starts it."""
        m = self.machine(check="sleep 0.5; echo quiet")
        (m.home / "ran").mkdir()
        names = [m.add("j", f"echo x >> $HOME/ran/{i}\nsleep 0.3\n" + LONG.format(f"j{i}", i % 4), "--priority", str(i))
                 for i in range(10, 30)]
        waiters = {i: m.start(m.cmd, "wait", names[i - 10]) for i in (10, 20, 29)}
        for _ in range(100):
            r = m.run(IQ, "migrate", check=False)
            if r.returncode == 0:
                break
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("Nothing was changed", r.stderr)
            # a try takes about 2 s, two of the jobs' cycles of about 1 s: without this, every try could come at the
            # same point of a job's run, and the jobs could all end before one came between two of them
            time.sleep(0.15)
        left = int(re.search(r"\((\d+) job\(s\) queued\)", r.stdout)[1])
        self.assertGreater(left, 0, "the jobs had all ended by then, so this showed nothing")
        for i, w in waiters.items():
            self.outcome(w, names[i - 10], f"j{i}", i % 4)
        m.check_migrated(self)
        self.assertEqual({p.name: p.read_text() for p in (m.home / "ran").iterdir()}, {str(i): "x\n" for i in range(10, 30)})
        self.assertEqual(len(list((m.new / "done").iterdir())), 20)
        starts = re.findall(r" (start \S+|migrated:) ", m.log())
        self.assertEqual([x for x in starts if x != "migrated:"], [f"start {n}" for n in names])
        self.assertEqual(starts.index("migrated:"), 20 - left)

    def shimmed(self, m: Machine, kill_at: int) -> dict[str, str]:
        d = m.tmp / f"shim{kill_at}-{time.time_ns()}"
        d.mkdir()
        for x in SHIMMED:
            program(d / x, SHIM)
        return {"PATH": f"{d}:{m.env['PATH']}", "SHIM_DIR": str(d), "KILL_AT": str(kill_at)}

    def cut_short(self, kill_at: int, then: str) -> str:
        """Kill migrate in front of its change number `kill_at`. Whatever it leaves must be one working queue with
        everything in it; then run it again, or undo it."""
        m = Machine(hasty=True)
        try:
            early = m.add("early", "echo long-ago\n")
            m.wait_for(f"end {early} rc 0")
            m.hold()
            x = m.add("x", LONG.format("x", 5), "--priority", "20")
            y = m.add("y", LONG.format("y", 0), "--priority", "30")
            waiters = {n: m.start(m.cmd, "wait", n) for n in (x, y)}
            time.sleep(0.5)
            env = self.shimmed(m, kill_at)
            r = m.run(IQ, "migrate", check=False, env=env, start_new_session=True)
            self.assertEqual(r.returncode, -signal.SIGKILL, r.stdout + r.stderr)
            at = (Path(env["SHIM_DIR"]) / "calls").read_text().splitlines()[-1]
            with self.subTest(then=then, killed_at=at):
                # everything is there, under the old name, for the old command and for the new one
                self.assertEqual(sorted(p.name for p in (m.old / "queue").glob("*.sh")), [f"{x}.sh", f"{y}.sh"])
                self.assertIn("until ", (m.old / "hold").read_text())
                self.assertEqual(len(list((m.old / "done").iterdir())), 1)
                for cmd in (m.cmd, IQ):
                    out = m.run(cmd, "status").stdout
                    self.assertIn(f"queued:  {x} ", out)
                    self.assertIn("hold:    no job starts before", out)
                    self.assertIn("ended rc 0 (ok)", m.run(cmd, "wait", early).stdout)
                timers = [u for u in ("night-queue", "idle-queue") if (m.fake / f"{u}.timer.enabled").exists()]
                self.assertTrue(timers, "no timer is on")
                kept = (m.old / "before-idle-queue").exists()
                if then == "undo first":
                    r = m.run(IQ, "migrate", "--undo")
                else:
                    # the timers go off as they would: one runner, and it runs the first job. Then the rest of the move.
                    for u in timers:
                        m.systemctl("start", "--no-block", f"{u}.service")
                    m.run(m.cmd, "release")
                    self.outcome(waiters[x], x, "x", 5)
                    m.hold()
                    m.until(lambda: not list((m.old / "running").glob("*.sh")), why="the second job may have started")
                    r = m.run(IQ, "migrate", *(["--undo"] if then == "run, then undo" else []))
                    if then == "again":
                        kept = True
                self.assertIn("the runner is up" if kept else "nothing to undo", r.stdout)
                if "undo" in then:
                    self.assertEqual(m.cmd.read_text(), m.released)
                    self.assertFalse(m.cfg.is_symlink())
                    self.assertIn(f"NQ_DIR={m.old}\n", m.cfg.read_text())
                    new_cfg = m.home / ".config/idle-queue/config"
                    self.assertTrue(not os.path.lexists(new_cfg) or os.readlink(new_cfg) == str(m.cfg))
                    self.assertFalse((m.old / "before-idle-queue").exists())
                    for u in ("service", "timer"):
                        self.assertFalse((m.units / f"night-queue.{u}").is_symlink())
                        self.assertFalse((m.units / f"idle-queue.{u}").exists())
                    self.assertEqual(m.systemctl("is-enabled", "night-queue.timer").strip(), "enabled")
                    self.assertFalse((m.fake / "idle-queue.timer.enabled").exists())
                    self.assertEqual(m.systemctl("show", "-p", "NeedDaemonReload", "--value", "night-queue.timer").strip(), "no")
                    if kept:
                        self.assertIn("activating", m.systemctl("show", "-p", "ActiveState", "--value", "night-queue.service"))
                else:
                    m.check_migrated(self)
                for u in timers:
                    if (m.units / f"{u}.service").exists():
                        m.systemctl("start", "--no-block", f"{u}.service")
                m.run(m.cmd, "release")
                if then == "undo first":
                    self.outcome(waiters[x], x, "x", 5)
                self.outcome(waiters[y], y, "y", 0)
                self.assertEqual(m.log().count(f"start {x} "), 1)
                self.assertEqual(m.log().count(f"start {y} "), 1)
            return at
        except Exception as e:
            raise AssertionError(f"killed at {kill_at}, then {then}: {e}") from e
        finally:
            m.close()

    def changes(self, *args: str, before=lambda m: None) -> list[str]:
        """The changes a whole run makes, in order."""
        m = self.machine()
        m.hold()
        before(m)
        env = self.shimmed(m, 0)
        m.run(IQ, *args, env=env)
        return (Path(env["SHIM_DIR"]) / "calls").read_text().splitlines()

    def test_a_migration_killed_at_any_point_leaves_a_working_queue(self) -> None:
        calls = self.changes("migrate")
        self.assertGreater(len(calls), 25)
        for word in ("--exchange", "enable --now idle-queue.timer", "disable --now night-queue.timer"):
            self.assertTrue(any(word in c for c in calls), calls)
        last = max(i for i, c in enumerate(calls, 1) if c.split()[1] == "mv")
        with concurrent.futures.ThreadPoolExecutor(6) as pool:   # (nearly all of it is waiting)
            runs = [pool.submit(self.cut_short, n, then) for n in range(1, last + 2)
                    for then in ("again", "undo first") + (("run, then undo",) if n % 4 == 0 else ())]
            bad = [str(r.exception()) for r in runs if r.exception()]
        self.assertEqual(bad, [])

    def test_undo_goes_back_and_can_be_cut_short_too(self) -> None:
        calls = self.changes("migrate", "--undo", before=lambda m: m.run(IQ, "migrate"))
        last = max(i for i, c in enumerate(calls, 1) if c.split()[1] in ("mv", "rm"))

        def one(kill_at: int) -> None:
            m = Machine(hasty=True)
            try:
                m.hold()
                before = {k: v for k, v in m.tree().items() if not k.startswith("runs/")}
                x = m.add("x", LONG.format("x", 5))
                waiter = m.start(m.cmd, "wait", x)
                m.run(IQ, "migrate")
                m.check_migrated(self)
                if kill_at:
                    r = m.run(IQ, "migrate", "--undo", check=False, env=self.shimmed(m, kill_at), start_new_session=True)
                    self.assertEqual(r.returncode, -signal.SIGKILL)
                    self.assertIn(f"queued:  {x} ", m.run(m.cmd, "status").stdout)
                    self.assertTrue((m.fake / "night-queue.timer.enabled").exists() or (m.fake / "idle-queue.timer.enabled").exists())
                self.assertIn("the runner is up", m.run(m.newcmd, "migrate", "--undo").stdout)
                after = {k: v for k, v in m.tree().items() if not k.startswith("runs/")}
                after.pop(".local/bin/idle-queue")                # the new command stays, for whoever learned the name,
                self.assertEqual(after.pop(".config/idle-queue/config"), f"-> {m.cfg}")       # and has the same settings
                self.assertEqual(after, before)
                self.assertIn(f"queued:  {x} ", m.run(m.newcmd, "status").stdout)
                m.run(m.cmd, "release")
                self.outcome(waiter, x, "x", 5)
                self.assertEqual(m.log().count("runner up (night-queue 1.2.0)") >= 2, True)
                # and forward again
                m.run(m.newcmd, "migrate")
                m.check_migrated(self)
            except Exception as e:
                raise AssertionError(f"undo killed at {kill_at}: {e}") from e
            finally:
                m.close()

        with concurrent.futures.ThreadPoolExecutor(6) as pool:
            runs = [pool.submit(one, n) for n in range(last + 2)]
            bad = [str(r.exception()) for r in runs if r.exception()]
        self.assertEqual(bad, [])

    def test_the_old_command_prints_what_it_printed(self) -> None:
        """The same commands on the same queue: what the old version prints to stdout and returns, the old name of the new
        one does too, with one more line on stderr."""
        old, new = self.machine(check="", enable=False), self.machine(check="", enable=False)
        for m in (old, new):
            m.hold()                                              # (a first line in both logs)
            m.run(m.cmd, "release")
        new.run(IQ, "migrate")
        job = "echo hello; exit 7\n"
        script = [  # (arguments, whether stderr is the same too)
            ["where"], ["window"], ["window", "--at", "12:00"], ["window", "--at", "noon"], ["status"],
            ["add", "JOB", "--owner", "o", "--purpose", "p", "--max-runtime", "2h"], ["add", "JOB", "--owner", "o"],
            ["add", "JOB", "--owner", "o", "--purpose", "again"], ["add", "JOB", "--owner", "o", "--purpose", "n", "--night-only",
                                                                   "--name", "n"],
            ["status"], ["hold", "--until", "03:10", "--owner", "o", "--reason", "r"], ["status"], ["release", "--owner", "o"],
            ["release"], ["cancel", "50_n"], ["cancel", "50_n"], ["wait", "50_nope"], ["hold"], ["bogus"], ["run", "x"],
        ]

        def plain(m: Machine, s: str) -> str:
            s = s.replace(str(m.new), "QUEUE").replace(str(m.old), "QUEUE").replace(str(m.tmp), "TMP")
            s = re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\S+", "DATE", s)
            return re.sub(r"\(in \d+h\d\dm\)", "(in TIME)", re.sub(r"\d\d:\d\d:\d\d", "TIME", s))

        for m in (old, new):
            (m.tmp / "job.sh").write_text(job)
        for args in script:
            got = []
            for m in (old, new):
                r = m.run(m.cmd, *[str(m.tmp / "job.sh") if a == "JOB" else a for a in args], check=False)
                # (the last lines of `status` are the log, where the migration has a line of its own)
                out = "".join(ln + "\n" for ln in r.stdout.splitlines() if " migrated: " not in ln)
                got.append((r.returncode, plain(m, out), plain(m, r.stderr)))
            with self.subTest(args=args):
                self.assertEqual(got[1][:2], got[0][:2])
                first, rest = got[1][2].split("\n", 1)
                self.assertEqual(first, f"night-queue is now called idle-queue: use 'idle-queue {args[0]}' from now on "
                                        "(the old name still works)")
                self.assertEqual(rest, got[0][2])
        # a stderr that is full, closed or a pipe whose reader has gone changes nothing
        for how in ("full", "closed", "broken pipe"):
            got = []
            for m in (old, new):
                read_end, broken = os.pipe()
                os.close(read_end)
                redirect = {"full": "2> /dev/full", "closed": "2>&-", "broken pipe": ""}[how]
                r = subprocess.run(["bash", "-c", f'"$0" where {redirect}', str(m.cmd)], env=m.env, stderr=broken,
                                   stdout=subprocess.PIPE, text=True)
                os.close(broken)
                got.append((r.returncode, plain(m, r.stdout)))
            with self.subTest(stderr=how):
                self.assertEqual(got, [(0, "QUEUE\n")] * 2)
        # a run: the same log, as far as a reader of the old one goes
        for m in (old, new):
            c = m.cfg.read_text()
            m.cfg.resolve().write_text(re.sub("NQ_START=.*", "NQ_START=00:00:00", re.sub("NQ_STOP=.*", "NQ_STOP=23:59:59", c))
                                       + "NQ_IDLE_CHECK=true\nNQ_IDLE_SETTLE_S=0\n")
            m.start(m.cmd, "run")
            m.wait_for("end 50_job rc 7")
        outs = [plain(m, m.run(m.cmd, "wait", "50_job").stdout) for m in (old, new)]
        outs = [re.sub(r"_\d{6}\.log", ".log", o) for o in outs]
        self.assertEqual(outs[0], outs[1])
        self.assertIn("night-queue job 50_job ended rc 7 (failed)", outs[1])
        for m in (old, new):
            m.procs[-1].terminate()
            m.procs[-1].wait(timeout=20)

    def test_jobs_and_checks_get_both_names(self) -> None:
        m = self.machine(check=f"env | grep -E '^(NIGHT|IDLE)_QUEUE_' | sort >> $HOME/check-env; echo fine")
        m.run(IQ, "migrate")
        name = m.add("e", "env | sort > $HOME/job-env; sleep 2\n", cmd=m.newcmd)
        m.wait_for(f"end {name} rc 0")
        job = dict(ln.split("=", 1) for ln in (m.home / "job-env").read_text().splitlines() if "=" in ln)
        self.assertEqual(job["NIGHT_END"], job["IDLE_QUEUE_DEADLINE"])
        self.assertTrue(job["NIGHT_END"].isdigit())
        for x in ("DIR", "JOB", "MODE", "JOB_MARK", "CONFIG"):
            self.assertEqual(job[f"NIGHT_QUEUE_{x}"], job[f"IDLE_QUEUE_{x}"])
            self.assertTrue(job[f"IDLE_QUEUE_{x}"])
        seen = (m.home / "check-env").read_text()
        for x in ("JOB", "JOB_PGID", "RUNNING_MARK", "DIR"):
            for old_or_new in ("NIGHT", "IDLE"):
                self.assertRegex(seen, rf"(?m)^{old_or_new}_QUEUE_{x}=.+$")
        self.assertNotIn("_JOB_MARK=", seen)                     # the check is not the job's

    def test_no_second_queue_beside_the_old_one(self) -> None:
        """Before it is migrated, the new command uses the old install's queue, and doesn't set one up of its own."""
        m = self.machine()
        m.hold()
        before = m.tree()
        for args in (["install", "--no-enable"], ["uninstall"]):
            r = m.run(IQ, *args, check=False)
            self.assertEqual(r.returncode, 2)
            self.assertIn("its old name", r.stderr)
        self.assertEqual(m.tree(), before)
        name = m.add("a", LONG.format("a", 0), cmd=IQ)
        self.assertTrue((m.old / "queue" / f"{name}.sh").exists())
        out = m.run(IQ, "status").stdout
        self.assertIn(f"queue:   {m.old}\n", out)
        self.assertIn("timer:   enabled; runner up", out)
        self.assertIn("name:    this machine still has the queue as night-queue; 'idle-queue migrate' moves it", out)
        waiter = m.start(IQ, "wait", name)
        m.run(IQ, "release")
        out, _ = waiter.communicate(timeout=30)
        self.assertIn(f"idle-queue job {name} ended rc 0 (ok)", out)

    def test_what_stands_in_the_way_is_found_before_anything_changes(self) -> None:
        def refused(m: Machine, why: str) -> None:
            before = m.tree()
            r = m.run(IQ, "migrate", check=False)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertRegex(r.stderr, why)
            self.assertEqual(m.tree(), before)

        with self.subTest("another queue under the new name"):
            m = self.machine(enable=False)
            (m.new / "queue").mkdir(parents=True)
            (m.new / "queue" / "50_other.sh").write_text("true\n")
            refused(m, "both exist, as two queues")
        with self.subTest("a service manager that doesn't answer"):
            m = self.machine()
            (m.fake / "silent").touch()
            refused(m, "the service manager doesn't answer")
        with self.subTest("a window-only runner, up until its window ends"):
            m = self.machine(check="", window=True)
            m.until(m.runner_up, why="the runner never started")
            refused(m, r"it stays up until the window ends \(\d\d:30\)")
        with self.subTest("a job that outlived its runner"):
            m = self.machine()
            name = m.add("orphan", "sleep 300\n")
            m.wait_for(f"start {name} ")
            record = m.old / "running" / f"{name}.pid"            # "0 0 ..." until the job has a process
            m.until(lambda: record.exists() and record.read_text()[:1] not in ("", "0"), why="no record of the job")
            m.hold()
            runner = int((m.fake / "pids").read_text().split()[-1])
            pgid = int(record.read_text().split()[0])
            os.kill(runner, signal.SIGKILL)
            try:
                m.until(lambda: not m.runner_up())
                refused(m, f"{name} still has processes, though its runner is gone")
            finally:
                os.killpg(pgid, signal.SIGKILL)                   # the group the runner made for it
            time.sleep(0.5)
            r = m.run(IQ, "migrate")                              # gone: the job is a lost one, and recorded so
            self.assertIn("night-queue is now idle-queue", r.stdout)
            self.assertIn("rc lost", m.run(m.cmd, "wait", name).stdout)

    def test_units_of_the_same_name_from_elsewhere_are_not_touched(self) -> None:
        """An install with its units in another folder (a test, a second one): the manager's own night-queue.timer is not
        this one's."""
        m = self.machine(enable=False)
        m.systemctl("enable", "night-queue.timer")                # the one in ~/.config/systemd/user, where this manager looks
        other = m.tmp / "units"
        shutil.copytree(m.units, other)
        (m.fake / "calls").unlink()
        r = m.run(IQ, "migrate", env={"IDLE_QUEUE_SYSTEMD_DIR": str(other)})
        self.assertIn("timer:    not on", r.stdout)
        self.assertEqual(os.readlink(other / "night-queue.timer"), "idle-queue.timer")
        calls = (m.fake / "calls").read_text()
        self.assertNotRegex(calls, "(?m)enable |disable|start|reload")
        self.assertTrue((m.fake / "night-queue.timer.enabled").exists())
        self.assertFalse((m.units / "night-queue.timer").is_symlink())

    def test_other_layouts(self) -> None:
        with self.subTest("a folder with a name of its own stays where it is"):
            m = self.machine(dir_name="gpu-jobs")
            m.hold()
            name = m.add("a", LONG.format("a", 2))
            waiter = m.start(m.cmd, "wait", name)
            m.run(IQ, "migrate")
            self.assertTrue(m.old.is_dir() and not m.old.is_symlink())
            self.assertIn(f"NQ_DIR={m.old}\n", (m.home / ".config/idle-queue/config").read_text())
            self.assertIn("nothing to migrate", m.run(m.newcmd, "migrate").stdout)
            m.run(m.newcmd, "release")
            self.outcome(waiter, name, "a", 2)
        with self.subTest("settings somewhere else, with lines added by hand, stay there"):
            m = self.machine(enable=False)
            cfg = m.home / "etc" / "q.conf"
            cfg.parent.mkdir()
            cfg.write_text("# mine: night-queue\n" + m.cfg.read_text() + "NQ_NICE=7   # nicer\n")
            cfg.chmod(0o600)
            m.cfg.unlink()
            m.env["NIGHT_QUEUE_CONFIG"] = str(cfg)
            m.run(IQ, "migrate")
            got = cfg.read_text()
            self.assertIn(f"NQ_DIR={m.new}\n", got)
            self.assertIn("NQ_NICE=7   # nicer\n", got)
            self.assertIn("NQ_POLICY=it\\'s\\ for\\ research\n", got)
            self.assertEqual(cfg.stat().st_mode & 0o777, 0o600)
            self.assertIn(f'IDLE_QUEUE_CONFIG={cfg}"', (m.units / "idle-queue.service").read_text())
            self.assertIn(f"queue:   {m.new}\n", m.run(m.newcmd, "status").stdout)
        with self.subTest("the PATH for jobs and what was added beside the units are kept"):
            m = self.machine()
            m.hold()
            (m.units / "night-queue.service.d").mkdir()
            (m.units / "night-queue.service.d" / "mine.conf").write_text("[Service]\nCPUQuota=50%\n")
            m.run(IQ, "migrate", env={"PATH": f"{m.tmp}/elsewhere:{m.env['PATH']}"})
            self.assertIn(f'Environment="PATH={m.env["PATH"]}"\n', (m.units / "idle-queue.service").read_text())
            self.assertIn("MemoryMax=3G\n", (m.units / "idle-queue.service").read_text())
            self.assertIn("CPUQuota", (m.units / "idle-queue.service.d" / "mine.conf").read_text())
            m.run(m.newcmd, "migrate", "--undo")
            self.assertIn("CPUQuota", (m.units / "night-queue.service.d" / "mine.conf").read_text())
        with self.subTest("nothing installed"):
            m = self.machine(enable=False)
            empty = m.tmp / "empty"
            empty.mkdir()
            r = m.run(IQ, "migrate", env={"HOME": str(empty)})
            self.assertIn("nothing to migrate: no night-queue is installed here", r.stdout)
            self.assertIn("nothing to undo", m.run(IQ, "migrate", "--undo", env={"HOME": str(empty)}).stdout)
            self.assertEqual(list(empty.iterdir()), [])


@unittest.skipUnless(sys.platform.startswith("linux") and all(shutil.which(x) for x in base.NEEDED), "needs Linux")
class RealManager(unittest.TestCase):
    """The same move under the real systemd user manager, with jobs in scopes of their own. Both versions get unit names
    of this test's own, and their units go in the runtime folder, which is gone after a reboot. Nothing here names a unit
    or a path of a real install."""

    def setUp(self) -> None:
        runtime = os.environ.get("XDG_RUNTIME_DIR", "")
        if not runtime or not base.scopes_usable():
            self.skipTest("needs a systemd user manager")
        self.tmp = Path(tempfile.mkdtemp(prefix="iq-real-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        tag = f"iqtest{os.getpid()}x{time.time_ns() % 10**6}"
        self.old_unit, self.new_unit = f"{tag}-old", f"{tag}-new"
        self.units = Path(runtime) / "systemd" / "user"
        self.units.mkdir(parents=True, exist_ok=True)
        self.addCleanup(self.remove_units)
        home = self.tmp / "home"
        home.mkdir()
        self.cmd, self.q = home / ".local/bin/night-queue", home / "runs/night-queue"
        self.env = {**base.clean_env(), "HOME": str(home), "NIGHT_QUEUE_SYSTEMD_DIR": str(self.units),
                    "NIGHT_QUEUE_WAIT_POLL_S": "0.3"}
        self.src = {}
        for name, code, old_line in (("night-queue", old_script("1.2.0"), "\nUNIT=night-queue\n"),
                                     ("idle-queue", IQ.read_text(), "\nOLD_UNIT=\"night-queue\"\n")):
            self.assertEqual(code.count(old_line), 1)
            code = code.replace(old_line, old_line.replace("night-queue", self.old_unit))
            if name == "idle-queue":
                self.assertEqual(code.count('\nUNIT="idle-queue"\n'), 1)
                code = code.replace('\nUNIT="idle-queue"\n', f'\nUNIT="{self.new_unit}"\n')
            self.assertNotRegex(code, r"(night|idle)-queue\.(service|timer)")   # (no unit named but through those lines)
            self.src[name] = self.tmp / "src" / name
            self.src[name].parent.mkdir(exist_ok=True)
            program(self.src[name], code)

    def systemctl(self, *args: str) -> str:
        return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=60).stdout.strip()

    def remove_units(self) -> None:
        for u in (self.old_unit, self.new_unit):
            for x in ("timer", "service"):
                if (self.units / f"{u}.{x}").is_file() and not (self.units / f"{u}.{x}").is_symlink():
                    if x == "timer":
                        self.systemctl("disable", "--now", f"{u}.{x}")
                    else:
                        self.systemctl("stop", f"{u}.{x}")
        for u in (self.old_unit, self.new_unit):
            for x in ("timer", "service"):
                (self.units / f"{u}.{x}").unlink(missing_ok=True)
                # (`disable` has removed these, unless the test was cut short)
                (Path.home() / ".config/systemd/user/timers.target.wants" / f"{u}.{x}").unlink(missing_ok=True)
        self.systemctl("daemon-reload")
        for u in (self.old_unit, self.new_unit):                  # (a runner that is stopped ends with 143)
            self.systemctl("reset-failed", f"{u}.service")

    def run_(self, cmd, *args: str) -> str:
        r = subprocess.run([str(cmd), *args], env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, f"{args}: {r.stdout}{r.stderr}")
        return r.stdout

    def add(self, name: str, body: str) -> str:
        path = self.tmp / f"{name}.sh"
        path.write_text(body)
        return self.run_(self.cmd, "add", str(path), "--owner", "o", "--purpose", "p").splitlines()[0].split()[-1]

    def wait_job(self, name: str) -> subprocess.Popen:
        p = subprocess.Popen([str(self.cmd), "wait", name], env=self.env, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.communicate()))
        return p

    def test_there_and_back(self) -> None:
        now = time.localtime()
        self.run_(self.src["night-queue"], "install", "--start", f"{(now.tm_hour + 2) % 24:02d}:00", "--stop",
                  f"{(now.tm_hour + 3) % 24:02d}:00", "--dir", str(self.q), "--idle-check", "echo quiet", "--idle-settle", "0",
                  "--no-enable")
        with (Path(self.env["HOME"]) / ".config/night-queue/config").open("a") as f:
            f.write("NQ_POLL_S=1\nNQ_IDLE_POLL_S=1\nNQ_KILL_AFTER_S=2\n")
        self.systemctl("daemon-reload")
        self.systemctl("enable", "--now", f"{self.old_unit}.timer")
        self.assertEqual(self.systemctl("is-enabled", f"{self.old_unit}.timer"), "enabled")
        go, cg = self.tmp / "go", self.tmp / "cg"
        body = f"sed 's/^0:://' /proc/self/cgroup > {cg}; "
        a = self.add("a", body + f"until [ -e {go} ]; do sleep 0.1; done\n")
        for _ in range(200):
            if cg.exists():
                break
            time.sleep(0.1)
        self.assertRegex(cg.read_text(), rf"/night-queue-job-\d+-{a}-\d+\.scope$")
        b, c = self.add("b", body + LONG.format("b", 3)), self.add("c", body + LONG.format("c", 4))
        waiters = [self.wait_job(x) for x in (a, b, c)]
        hold = ["hold", "--until", time.strftime("%H:%M", time.localtime(time.time() + 3600)), "--owner", "o", "--reason", "r"]
        self.run_(self.cmd, *hold)
        self.assertEqual(subprocess.run([str(self.src["idle-queue"]), "migrate"], env=self.env, capture_output=True).returncode, 2)
        go.touch()
        self.assertIn("ended rc 0", waiters[0].communicate(timeout=30)[0])
        out = self.run_(self.src["idle-queue"], "migrate")
        self.assertIn("the runner is up", out)
        self.assertEqual(self.systemctl("is-enabled", f"{self.new_unit}.timer"), "enabled")
        self.assertEqual(self.systemctl("show", "-p", "ActiveState", "--value", f"{self.new_unit}.timer"), "active")
        self.assertEqual(self.systemctl("show", "-p", "ActiveState", "--value", f"{self.new_unit}.service"), "activating")
        # the old unit names are the same two units now
        for x in ("timer", "service"):
            self.assertEqual(self.systemctl("show", "-p", "Id", "--value", f"{self.old_unit}.{x}"), f"{self.new_unit}.{x}")
        # one of the queued jobs runs under the new version
        self.run_(self.cmd, "cancel", c)
        self.run_(self.cmd, "release")
        out, _ = waiters[1].communicate(timeout=40)
        self.assertIn(f"night-queue job {b} ended rc 3 (failed)", out)
        self.assertTrue(out.rstrip().endswith("b line 40"), out)
        self.assertRegex(cg.read_text(), rf"/idle-queue-job-\d+-{b}-\d+\.scope$")
        self.assertEqual(waiters[2].wait(timeout=30), 4)          # (cancelled: it left the queue)
        # and back
        self.run_(self.cmd, *hold)
        d = self.add("d", body + LONG.format("d", 5))
        waiter = self.wait_job(d)
        out = self.run_(self.src["idle-queue"], "migrate", "--undo")
        self.assertIn("the runner is up", out)
        self.assertEqual(self.systemctl("show", "-p", "Id", "--value", f"{self.old_unit}.timer"), f"{self.old_unit}.timer")
        self.assertEqual(self.systemctl("show", "-p", "ActiveState", "--value", f"{self.old_unit}.timer"), "active")
        self.assertEqual(self.systemctl("show", "-p", "ActiveState", "--value", f"{self.new_unit}.timer"), "inactive")
        self.run_(self.cmd, "release")
        out, _ = waiter.communicate(timeout=40)
        self.assertIn(f"night-queue job {d} ended rc 5 (failed)", out)
        self.assertRegex(cg.read_text(), rf"/night-queue-job-\d+-{d}-\d+\.scope$")


if __name__ == "__main__":
    unittest.main()
