r"""Tests for plugins/idle-queue/skills/idle-queue/scripts/idle-queue.

They run the real script against a throwaway HOME and config, with windows a few seconds long around the current
time, so the runner's order, polling, deadline, lock, recovery and the waiter are exercised end to end; a stub idle
check, whose answer a file sets, drives idle-time runs and preemption. StopTargets checks what a stop may signal with
`kill` replaced by a printed line. Linux only (GNU date, flock, timeout); standard library only. About seven minutes in
all.

The end-to-end tests start and stop real processes as you. On a machine where that matters, run them in a PID namespace
without the session bus, where a wrong signal can reach nothing outside (only the tests that need scopes are skipped):
  bwrap --ro-bind / / --dev /dev --tmpfs /tmp --tmpfs /run --proc /proc --unshare-user --unshare-pid --die-with-parent \
    python3 -m unittest tests.test_idle_queue
"""
from __future__ import annotations

import datetime as dt
import fcntl
import functools
import json
import os
import re
import resource
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
NQ = REPO / "plugins" / "idle-queue" / "skills" / "idle-queue" / "scripts" / "idle-queue"
NEEDED = ("bash", "flock", "timeout", "date", "find", "awk", "ps")


def clean_env() -> dict[str, str]:
    """This process's environment without anything that leads to a real queue: this suite may itself run as a job of
    one, with that queue's settings in its environment."""
    return {k: v for k, v in os.environ.items()
            if not k.startswith(("IDLE_QUEUE_", "NIGHT_QUEUE_", "NIGHT_END")) and k not in ("XDG_CONFIG_HOME", "XDG_STATE_HOME")}


def hms(t: dt.datetime) -> str:
    return t.strftime("%H:%M:%S")


@functools.lru_cache(maxsize=None)
def scopes_usable() -> bool:
    """A systemd user manager that can make transient scopes (not on most CI runners, nor in a sandbox without the
    session bus). Asked only by the tests that use it, so importing this file makes no unit."""
    if not Path("/sys/fs/cgroup/cgroup.controllers").exists():
        return False
    try:
        return subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "--collect", "true"],
                              capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def text(path: Path, limit: int = 1 << 20) -> str:
    """The start of a regular file, at most `limit` bytes. Never anything else: a device or a FIFO (these tests make
    some) would be read without end, or block."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    with open(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise AssertionError(f"{path} is not a regular file")
        return f.read(limit).decode(errors="replace")


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return text(Path(f"/proc/{pid}/stat")).rsplit(") ", 1)[1].split()[0] != "Z"


def proc_state(pid: int) -> str:
    """The process's state letter (T: stopped), or "gone"."""
    try:
        return text(Path(f"/proc/{pid}/stat")).rsplit(") ", 1)[1].split()[0]
    except (OSError, IndexError):
        return "gone"


@unittest.skipUnless(sys.platform.startswith("linux") and all(shutil.which(x) for x in NEEDED),
                     "needs Linux with bash, flock, timeout and GNU date")
class IdleQueue(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="iq-test-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.q = self.tmp / "q"
        self.cfg = self.tmp / "config"
        self.env = {**clean_env(), "HOME": str(self.home), "IDLE_QUEUE_CONFIG": str(self.cfg),
                    "IDLE_QUEUE_WAIT_POLL_S": "1", "IDLE_QUEUE_SYSTEMD_DIR": str(self.tmp / "units"),
                    "IDLE_QUEUE_BIN_DIR": str(self.tmp / "bin")}
        self.procs: list[subprocess.Popen] = []

    def tearDown(self) -> None:
        for p in self.procs:
            if p.poll() is None:
                p.terminate()                 # a runner stops its job on TERM; a runner with an idle check stays up
                try:
                    p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    p.kill()
            p.communicate()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers ---------------------------------------------------------------------------------------------------
    def window(self, start: str, stop: str, policy: str = "", min_left: int | str = 1, kill_after: int = 1,
               poll: int = 1) -> None:
        self.cfg.write_text(f"NQ_DIR='{self.q}'\nNQ_START={start}\nNQ_STOP={stop}\nNQ_POLICY='{policy}'\n"
                            f"NQ_POLL_S={poll}\nNQ_MIN_LEFT_S={min_left}\nNQ_KILL_AFTER_S={kill_after}\n")

    def open_for(self, seconds: int, **kw) -> None:
        """A window that opened a minute ago and stops `seconds` from now (crossing midnight is fine)."""
        now = dt.datetime.now()
        self.window(hms(now - dt.timedelta(seconds=60)), hms(now + dt.timedelta(seconds=seconds)), **kw)

    def nq(self, *args: str, check: bool = True, timeout: float = 60) -> subprocess.CompletedProcess:
        r = subprocess.run([str(NQ), *args], env=self.env, capture_output=True, text=True, timeout=timeout)
        if check and r.returncode != 0:
            self.fail(f"idle-queue {' '.join(args)} exited {r.returncode}\nstdout:\n{r.stdout}\nstderr:\n{r.stderr}")
        return r

    def start(self, *args: str) -> subprocess.Popen:
        p = subprocess.Popen([str(NQ), *args], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True)
        self.procs.append(p)
        return p

    def job(self, name: str, body: str) -> Path:
        path = self.tmp / f"{name}.sh"
        path.write_text(body)
        return path

    def add(self, name: str, body: str, *extra: str, pause: bool = False) -> str:
        """Queue a job. Most tests here are about stopping one, which a busy machine does only to a job that is not
        paused instead (--no-pause, or one queued before 2.1.0), so jobs are added so unless pause=True."""
        if not pause and "--no-pause" not in extra:
            extra = (*extra, "--no-pause")
        r = self.nq("add", str(self.job(name, body)), "--owner", "tester", "--purpose", f"test {name}", *extra)
        return r.stdout.splitlines()[0].split()[-1]

    def log(self) -> str:
        p = self.q / "runner.log"
        return text(p) if p.is_file() else ""

    def run_window(self, timeout: float = 60) -> None:
        self.nq("run", timeout=timeout)

    # -- the window ------------------------------------------------------------------------------------------------
    def test_window_arithmetic(self) -> None:
        today = dt.date.today()
        tomorrow = today + dt.timedelta(days=1)

        def epoch(d: dt.date, t: str) -> int:
            return int(dt.datetime.combine(d, dt.time.fromisoformat(t)).timestamp())

        cases = [  # (start, stop, at, state, epoch)
            ("00:00", "07:50", "00:00", "in", epoch(today, "07:50")),
            ("00:00", "07:50", "07:49:59", "in", epoch(today, "07:50")),
            ("00:00", "07:50", "07:50", "out", epoch(tomorrow, "00:00")),
            ("00:00", "07:50", "23:59:59", "out", epoch(tomorrow, "00:00")),
            ("22:00", "06:00", "23:00", "in", epoch(tomorrow, "06:00")),
            ("22:00", "06:00", "05:00", "in", epoch(today, "06:00")),
            ("22:00", "06:00", "06:00", "out", epoch(today, "22:00")),
            ("22:00", "06:00", "12:00", "out", epoch(today, "22:00")),
        ]
        for start, stop, at, state, when in cases:
            with self.subTest(window=f"{start}-{stop}", at=at):
                self.window(start, stop)
                out = self.nq("window", "--at", at).stdout.split()
                self.assertEqual(out[:2], [state, str(when)])
        self.window("01:00", "01:00")
        self.assertNotEqual(self.nq("window", check=False).returncode, 0)
        self.assertNotEqual(self.nq("status", check=False).returncode, 0)
        self.assertEqual(self.nq("run", check=False).returncode, 2)
        self.assertIn("cannot start: idle-queue: the window's start and stop are the same time", self.log())
        self.window("00:00", "7:50")
        self.assertEqual(self.nq("run", check=False).returncode, 2)
        self.assertIn("not a time of day", self.log())
        self.window("00:00", "07:50")
        self.assertEqual(self.nq("window", "--at", "24:00", check=False).returncode, 2)

    def test_outside_the_window_the_runner_does_not_start(self) -> None:
        now = dt.datetime.now()
        self.window(hms(now + dt.timedelta(hours=2)), hms(now + dt.timedelta(hours=3)))
        r = self.nq("add", str(self.job("early", "echo should-not-run\n")), "--owner", "t", "--purpose", "p")
        self.assertIn("it runs in the next window", r.stdout)
        self.run_window(timeout=20)
        self.assertIn("outside the window", self.log())
        self.assertTrue((self.q / "queue" / "50_early.sh").exists())
        self.assertIn("closed; opens", self.nq("status").stdout)

    # -- running jobs ----------------------------------------------------------------------------------------------
    def test_runs_in_priority_order_and_a_failure_does_not_stop_the_queue(self) -> None:
        self.open_for(6)
        b = self.add("second", 'echo "cwd=$PWD end=$IDLE_QUEUE_DEADLINE job=$IDLE_QUEUE_JOB"\n', "--priority", "20")
        a = self.add("first", "echo first; exit 3\n", "--priority", "10")
        self.assertEqual((a, b), ("10_first", "20_second"))
        self.run_window()
        log = self.log()
        self.assertLess(log.index(f"start {a}"), log.index(f"start {b}"))
        self.assertIn(f"end {a} rc 3", log)
        self.assertIn(f"end {b} rc 0", log)
        self.assertIn("owner: tester; purpose: test first", log)
        done = sorted(p.name for p in (self.q / "done").iterdir())
        self.assertTrue(any(n.startswith(f"{a}.") and n.endswith(".rc3.sh") for n in done), done)
        out = text(next((self.q / "logs").glob(f"{b}.*.log")))
        self.assertIn(f"cwd={self.home}", out)
        self.assertIn(f"job={b}", out)
        self.assertRegex(out, r"end=\d{10}")
        self.assertIn("window over; 0 job(s) wait", log)

    def test_a_job_queued_while_the_runner_waits_runs_that_night(self) -> None:
        self.open_for(9)
        runner = self.start("run")
        time.sleep(3)
        self.assertIn("queue empty", self.log())
        name = self.add("late", "echo late-job-ran\n")
        runner.wait(timeout=30)
        self.assertIn(f"end {name} rc 0", self.log())

    def test_the_window_end_stops_a_job_and_its_children(self) -> None:
        self.open_for(5, kill_after=1)
        pidfile = self.tmp / "child.pid"
        name = self.add("long", f"sleep 300 & echo $! > {pidfile}\nsleep 300\n")
        t0 = time.monotonic()
        self.run_window()
        self.assertLess(time.monotonic() - t0, 20)
        self.assertIn(f"end {name} rc 124 at-window-end", self.log())
        child = int(text(pidfile))
        time.sleep(0.5)
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)

    def test_a_job_that_ignores_term_is_killed(self) -> None:
        self.open_for(5, kill_after=1)
        name = self.add("stubborn", "trap '' TERM\nwhile :; do sleep 0.2; done\n")
        self.run_window()
        self.assertIn(f"end {name} rc 137 at-window-end", self.log())
        self.assertIn("killed: it did not stop after TERM at the window's end", self.nq("wait", name).stdout)

    def test_a_second_runner_exits_at_once(self) -> None:
        self.open_for(20)
        first = self.start("run")
        time.sleep(1.5)
        t0 = time.monotonic()
        self.nq("run", timeout=30)
        self.assertLess(time.monotonic() - t0, 14)
        self.assertIn("another runner holds the lock", self.log())
        first.wait(timeout=30)

    def test_a_job_left_running_by_a_dead_runner_is_recorded_as_lost(self) -> None:
        self.open_for(3)
        (self.q / "running").mkdir(parents=True)
        (self.q / "running" / "50_orphan.sh").write_text("# owner: x\necho never\n")
        self.run_window()
        self.assertIn("end 50_orphan rc lost", self.log())
        self.assertTrue(list((self.q / "done").glob("50_orphan.*.lost.sh")))
        r = self.nq("wait", "50_orphan")
        self.assertIn("rc lost", r.stdout)

    # -- what a job leaves behind --------------------------------------------------------------------------------
    def test_a_jobs_background_children_are_stopped_before_the_next_job(self) -> None:
        self.open_for(12)
        pidfile = self.tmp / "bg.pid"
        self.add("leaves", f"sleep 300 & echo $! > {pidfile}\nexit 0\n", "--priority", "10")
        later = self.add("next", f'kill -0 "$(cat {pidfile})" 2>/dev/null && echo bg-ALIVE || echo bg-gone\n',
                         "--priority", "20")
        self.run_window()
        self.assertIn("bg-gone", text(next((self.q / "logs").glob(f"{later}.*.log"))))
        self.assertIn("stopped what 10_leaves left running in the background", self.log())

    def test_a_child_that_ignores_term_is_killed_at_the_window_end(self) -> None:
        self.open_for(5, kill_after=1)
        pidfile = self.tmp / "stubborn.pid"
        name = self.add("deaf", f"( trap '' TERM; exec sleep 300 ) &\necho $! > {pidfile}\nsleep 300\n")
        self.run_window()
        self.assertIn(f"end {name} rc 124 at-window-end", self.log())
        time.sleep(0.5)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(text(pidfile)), 0)

    def test_a_kill_before_the_window_end_is_not_blamed_on_it(self) -> None:
        self.open_for(20)
        name = self.add("oom", "sleep 1\nkill -KILL $$\n")
        waiter = self.start("wait", name)
        runner = self.start("run")
        out, _ = waiter.communicate(timeout=30)
        self.assertIn(f"{name} ended rc 137 (killed by SIGKILL before the window's end", out)
        self.assertRegex(self.log(), rf"end {name} rc 137( \(.*\))?\n")        # (a note on its memory may follow)
        runner.kill()

    def test_a_job_gets_no_stdin(self) -> None:
        self.open_for(8)
        name = self.add("reader", 'read -r x; echo "read rc $?"\n')
        self.run_window()
        self.assertIn("read rc 1", text(next((self.q / "logs").glob(f"{name}.*.log"))))

    def test_the_shebang_is_kept_with_its_flags_and_other_languages_run(self) -> None:
        self.open_for(8)
        strict = self.add("strict", "#!/bin/bash -e\nfalse\necho kept-going\n")
        py = self.add("py", "#!/usr/bin/env python3\nimport sys\nprint('python', sys.version_info[0])\n")
        self.run_window()
        self.assertIn(f"end {strict} rc 1", self.log())
        self.assertNotIn("kept-going", text(next((self.q / "logs").glob(f"{strict}.*.log"))))
        self.assertIn(f"end {py} rc 0", self.log())
        self.assertIn("python 3", text(next((self.q / "logs").glob(f"{py}.*.log"))))
        self.assertTrue(text(next((self.q / "done").glob(f"{py}.*.sh"))).startswith(
            "#!/usr/bin/env python3\n# owner: tester\n"))

    def test_running_the_same_job_again_keeps_both_logs(self) -> None:
        self.open_for(14)
        runner = self.start("run")
        job = self.job("retry", "echo attempt\nexit 1\n")
        self.nq("add", str(job), "--owner", "t", "--purpose", "p")
        self.assertIn("ended rc 1", self.nq("wait", "50_retry", timeout=30).stdout)
        time.sleep(1.1)
        self.nq("add", str(job), "--owner", "t", "--purpose", "p again")
        self.assertIn("ended rc 1", self.nq("wait", "50_retry", timeout=30).stdout)
        runner.wait(timeout=30)
        self.assertEqual(len(list((self.q / "logs").glob("50_retry.*.log"))), 2)
        self.assertEqual(len(list((self.q / "done").glob("50_retry.*.rc1.sh"))), 2)

    def test_an_odd_file_name_is_not_started_and_does_not_stall_the_queue(self) -> None:
        """`add` refuses such a name. A job under it has no scope of that name, and could not be stopped."""
        self.open_for(8)
        (self.q / "queue").mkdir(parents=True)
        ran, odd = self.tmp / "ran", [self.q / "queue" / n for n in ("10_a\nb.sh", "11_a b.sh")]
        for path in odd:
            path.write_text(f"touch {ran}\n")
        good = self.add("good", "echo good-ran\n", "--priority", "60")
        t0 = time.monotonic()
        self.run_window()
        self.assertLess(time.monotonic() - t0, 15)
        self.assertFalse(ran.exists())
        for path, shown in zip(odd, ("10_a; b.sh", "11_a b.sh")):   # the name can't start a line of its own in the log
            self.assertTrue(path.exists(), "a file that isn't started stays where it is")
            self.assertEqual(self.log().count(f"not starting {shown}: job names use"), 1)
        self.assertNotIn("\nb", self.log())
        self.assertIn(f"end {good} rc 0", self.log())
        status = self.nq("status").stdout
        self.assertIn("skipped: $'10_a\\nb' ", status)           # quoted, so it can be pasted into a cancel
        self.assertIn("idle-queue cancel 11_a\\ b removes it", status)
        self.assertNotIn("queued:  1", status)
        for path in odd:
            self.nq("cancel", path.name.removesuffix(".sh"))
            self.assertFalse(path.exists())
        self.assertEqual(self.nq("cancel", "../11_a b", check=False).returncode, 2)

    def test_a_name_with_letters_only_some_locales_know_is_refused(self) -> None:
        have = subprocess.run(["locale", "-a"], capture_output=True, text=True).stdout.lower().split()
        if "en_us.utf8" not in have:
            self.skipTest("no en_US.UTF-8 locale")
        self.open_for(60)
        for var in ("LC_ALL", "LC_COLLATE", "LC_CTYPE"):
            self.env.pop(var, None)
        self.env["LANG"] = "en_US.UTF-8"                          # there, [a-z] takes in an e with an accent
        r = self.nq("add", str(self.job("x", "true\n")), "--owner", "t", "--purpose", "p", "--name", "r\u00e9sum\u00e9",
                    check=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("job names use letters", r.stderr)

    def test_an_entry_that_cannot_be_moved_is_skipped_without_spinning(self) -> None:
        self.open_for(6)
        name = self.add("stuck", "echo never\n")
        (self.q / "running").chmod(0o555)
        try:
            before = resource.getrusage(resource.RUSAGE_CHILDREN)
            self.run_window()
            after = resource.getrusage(resource.RUSAGE_CHILDREN)
        finally:
            (self.q / "running").chmod(0o755)
        cpu = (after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime)
        # it waits 1, 2, 4 s between tries: longer each time
        tries = self.log().count(f"could not move {name}.sh into running/; skipping it until")
        self.assertGreaterEqual(tries, 2, self.log())
        self.assertLessEqual(tries, 4, self.log())
        self.assertLess(cpu, 3.0, "the runner spun on an entry it could not move")

    def test_a_job_that_could_not_be_moved_is_tried_again(self) -> None:
        self.idle_setup(settle=1, poll=2)
        ran = self.tmp / "ran"
        first = self.add("a", f"echo a >> {ran}\n")
        (self.q / "running").chmod(0o555)
        runner = self.start("run")
        try:
            self.wait_for_log(f"could not move {first}.sh", 15)
            self.assertRegex(self.nq("status").stdout, rf"skipped: {first} .*could not be moved into running/; skipping it until")
        finally:
            (self.q / "running").chmod(0o755)
        self.wait_for_log(f"end {first} rc 0", 15)                # once running/ can be written, without a restart
        self.assertNotIn("skipped:", self.nq("status").stdout)
        # a file that was cancelled and added again is another file: the old one's wait doesn't hold it back, and its own
        # waits start small again
        second = self.add("b", "echo never\n")

        def tries() -> int:
            return self.log().count(f"could not move {second}.sh")

        (self.q / "running").chmod(0o555)
        try:
            for n in range(1, 5):                                 # 2, 4, 8 and then 16 s
                self.wait_until(lambda: tries() >= n, 20, f"try {n}")
            self.nq("cancel", second)
            t0 = time.monotonic()
            self.assertEqual(self.add("b", f"echo b >> {ran}\n"), second)
            self.wait_until(lambda: tries() >= 6, 12, "two tries of the new file")    # at once, and 2 s later
            self.assertLess(time.monotonic() - t0, 9)
        finally:
            (self.q / "running").chmod(0o755)
        self.wait_for_log(f"end {second} rc 0", 15)
        self.assertEqual(text(ran), "a\nb\n")
        self.stop(runner)

    def test_a_hung_nvidia_smi_does_not_hold_up_the_job(self) -> None:
        fake = self.tmp / "fakebin"
        fake.mkdir()
        (fake / "nvidia-smi").write_text("#!/bin/sh\nexec sleep 1000\n")
        (fake / "nvidia-smi").chmod(0o755)
        self.env["PATH"] = f"{fake}:{self.env['PATH']}"
        self.open_for(20)
        name = self.add("gpu", "echo ran\n")
        self.run_window()
        self.assertIn(f"end {name} rc 0", self.log())
        self.assertIn("GPU memory used, total: unknown", self.log())

    def test_a_job_is_not_started_with_too_little_window_left(self) -> None:
        self.open_for(4, min_left=10)
        name = self.add("late", "echo should-not-run\n")
        self.run_window()
        self.assertIn("window over; 1 job(s) wait", self.log())
        self.assertNotIn(f"start {name}", self.log())

    def test_bad_numeric_settings_stop_the_runner_loudly(self) -> None:
        self.open_for(5, min_left="10m")
        self.assertEqual(self.nq("run", check=False).returncode, 2)
        self.assertIn("cannot start: idle-queue: NQ_MIN_LEFT_S must be a whole number", self.log())
        self.assertEqual(self.nq("add", str(self.job("x", "true\n")), "--owner", "t", "--purpose", "p",
                                 check=False).returncode, 2)
        self.assertFalse((self.q / "queue").exists() and list((self.q / "queue").glob("*.sh")))

    def test_a_lost_job_is_cleared_outside_the_window_too(self) -> None:
        now = dt.datetime.now()
        self.window(hms(now + dt.timedelta(hours=2)), hms(now + dt.timedelta(hours=3)))
        (self.q / "running").mkdir(parents=True)
        (self.q / "running" / "50_train.sh").write_text("# owner: x\necho never\n")
        status = self.nq("status").stdout
        self.assertNotIn("running: 50_train", status)
        self.assertIn("end 50_train rc lost", self.log())
        self.add("train", "echo again\n")

    # -- round 2 ---------------------------------------------------------------------------------------------------
    def test_cancelling_a_job_that_ran_before_tells_its_waiter_it_was_removed(self) -> None:
        self.open_for(4)
        job = self.job("train", "exit 1\n")
        self.nq("add", str(job), "--owner", "t", "--purpose", "p")
        self.run_window()
        self.assertIn("end 50_train rc 1", self.log())
        now = dt.datetime.now()
        self.window(hms(now + dt.timedelta(hours=1)), hms(now + dt.timedelta(hours=2)))
        self.nq("add", str(job), "--owner", "t", "--purpose", "p, fixed")
        waiter = self.start("wait", "50_train")
        time.sleep(1.5)
        (self.q / "queue" / "50_train.sh").unlink()
        out, err = waiter.communicate(timeout=30)
        self.assertEqual(waiter.returncode, 4, out + err)
        self.assertIn("left the queue without running", err)

    def test_a_killed_runners_job_is_stopped_before_the_next_job(self) -> None:
        self.open_for(25)
        pidfile = self.tmp / "a.pid"
        self.add("a", f"echo $$ > {pidfile}\nsleep 300\n", "--priority", "10")
        runner = self.start("run")
        for _ in range(50):
            if pidfile.exists() and text(pidfile).strip():
                break
            time.sleep(0.2)
        runner.send_signal(signal.SIGKILL)
        runner.wait(timeout=10)
        job_pid = int(text(pidfile))
        os.kill(job_pid, 0)                               # the job outlived its runner
        self.nq("status")
        self.assertNotIn("end 10_a rc lost", self.log())  # status leaves a live job alone
        later = self.add("b", f'kill -0 {job_pid} 2>/dev/null && echo a-ALIVE || echo a-gone\n', "--priority", "20")
        self.start("run")
        self.assertIn("ended rc 0", self.nq("wait", later, timeout=40).stdout)
        self.assertIn("stopping 10_a: still running, but its runner died", self.log())
        self.assertIn("a-gone", text(next((self.q / "logs").glob(f"{later}.*.log"))))

    def test_a_runner_stopped_by_a_signal_stops_its_job(self) -> None:
        self.open_for(25)
        pidfile = self.tmp / "a.pid"
        self.add("a", f"echo $$ > {pidfile}\nsleep 300\n")
        runner = self.start("run")
        for _ in range(50):
            if pidfile.exists() and text(pidfile).strip():
                break
            time.sleep(0.2)
        runner.send_signal(signal.SIGTERM)
        runner.wait(timeout=10)
        time.sleep(0.5)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(text(pidfile)), 0)
        self.assertIn("runner stopped by a signal while 50_a ran", self.log())
        self.assertIn("end 50_a rc lost", self.log())
        self.assertTrue(list((self.q / "done").glob("50_a.*.lost.sh")))
        self.assertFalse((self.q / "running" / "50_a.pid").exists())

    def test_the_overrun_after_the_deadline_stays_within_the_grace(self) -> None:
        stop = dt.datetime.now() + dt.timedelta(seconds=5)
        self.window(hms(stop - dt.timedelta(seconds=65)), hms(stop), kill_after=4)
        self.add("slow", "( trap '' TERM; exec sleep 300 ) &\ntrap 'sleep 2.5; exit 0' TERM\nsleep 300 & wait\n")
        self.run_window()
        overrun = time.time() - stop.replace(microsecond=0).timestamp()
        # 4 s of grace, up to 1 s because deadlines are whole seconds, and the runner's own time; a second full grace for
        # what the job leaves behind makes it 7 s and more
        self.assertLess(overrun, 6.3, f"ran {overrun:.1f}s past the stop with a 4s grace")

    def test_the_window_end_mark_survives_a_lost_log_line(self) -> None:
        self.open_for(4, kill_after=1)
        name = self.add("long", "sleep 300\n")
        self.run_window()
        (self.q / "runner.log").write_text("")
        self.assertIn(f"{name} ended rc 124 (stopped at the window's end)", self.nq("wait", name).stdout)

    def test_add_refuses_crlf_binaries_and_checks_env_s_shebangs(self) -> None:
        self.open_for(3)
        crlf = self.tmp / "crlf.sh"
        crlf.write_bytes(b"#!/bin/bash\r\necho hi\r\n")
        r = self.nq("add", str(crlf), "--owner", "t", "--purpose", "p", check=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("CRLF", r.stderr)
        binary = self.tmp / "bin.sh"
        binary.write_bytes(b"\x7fELF\x00\x01\x02")
        r = self.nq("add", str(binary), "--owner", "t", "--purpose", "p", check=False)
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("null byte", r.stderr)
        late_crlf = self.tmp / "late.sh"
        late_crlf.write_bytes(b"#!/bin/bash\necho a\r\necho b\n")
        self.assertEqual(self.nq("add", str(late_crlf), "--owner", "t", "--purpose", "p", check=False).returncode, 2)
        broken = self.job("envs", "#!/usr/bin/env -S bash -e\nif then fi (\n")
        self.assertEqual(self.nq("add", str(broken), "--owner", "t", "--purpose", "p", check=False).returncode, 2)

    def test_add_does_not_link_into_a_directory_of_the_jobs_name(self) -> None:
        self.open_for(3)
        (self.q / "queue" / "50_x.sh").mkdir(parents=True)
        r = self.nq("add", str(self.job("x", "true\n")), "--owner", "t", "--purpose", "p", check=False)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(list((self.q / "queue" / "50_x.sh").iterdir()), [])

    def test_a_job_does_not_get_the_runners_lock(self) -> None:
        self.open_for(6)
        name = self.add("fds", "[ -e /proc/self/fd/9 ] && echo has-fd-9 || echo no-fd-9\n")
        self.run_window()
        self.assertIn("no-fd-9", text(next((self.q / "logs").glob(f"{name}.*.log"))))

    def test_a_runner_waits_out_a_brief_lock(self) -> None:
        self.open_for(8)
        (self.q).mkdir(parents=True, exist_ok=True)
        with open(self.q / ".lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            runner = self.start("run")
            time.sleep(2)
            fcntl.flock(f, fcntl.LOCK_UN)
        runner.wait(timeout=30)
        self.assertIn("runner up", self.log())
        self.assertNotIn("another runner holds the lock", self.log())

    def test_add_clears_a_lost_job_of_the_same_name(self) -> None:
        now = dt.datetime.now()
        self.window(hms(now + dt.timedelta(hours=2)), hms(now + dt.timedelta(hours=3)))
        (self.q / "running").mkdir(parents=True)
        (self.q / "running" / "50_train.sh").write_text("# owner: x\necho never\n")
        self.add("train", "echo again\n")
        self.assertIn("end 50_train rc lost", self.log())

    # -- round 3 ---------------------------------------------------------------------------------------------------
    def test_a_stale_pid_file_never_aims_at_someone_elses_processes(self) -> None:
        self.open_for(6)
        other = subprocess.Popen(["setsid", "sleep", "120"])
        self.procs.append(other)
        time.sleep(0.3)
        boot = text(Path("/proc/sys/kernel/random/boot_id")).strip()
        start = text(Path(f"/proc/{other.pid}/stat")).rsplit(") ", 1)[1].split()[19]
        (self.q / "running").mkdir(parents=True)
        for name, record in [("wrong_start", f"{other.pid} {int(start) + 7} {boot}"),
                             ("wrong_boot", f"{other.pid} {start} 00000000-0000-0000-0000-000000000000")]:
            (self.q / "running" / f"50_{name}.sh").write_text("# owner: x\necho never\n")
            (self.q / "running" / f"50_{name}.pid").write_text(record + "\n")
        self.run_window()
        self.assertIsNone(other.poll(), "the runner signalled an unrelated process group")
        self.assertNotIn("stopping", self.log())
        self.assertIn("end 50_wrong_start rc lost", self.log())
        self.assertIn("end 50_wrong_boot rc lost", self.log())

    def test_removing_a_running_jobs_file_does_not_stop_the_runner(self) -> None:
        self.open_for(10)
        first = self.add("a", "sleep 2\n", "--priority", "10")
        second = self.add("b", "echo b-ran\n", "--priority", "20")
        runner = self.start("run")
        for _ in range(50):
            if (self.q / "running" / f"{first}.sh").exists():
                break
            time.sleep(0.1)
        (self.q / "running" / f"{first}.sh").unlink()
        runner.wait(timeout=30)
        self.assertEqual(runner.returncode, 0)
        self.assertIn(f"the file of {first} left running/ while it ran", self.log())
        self.assertIn(f"end {second} rc 0", self.log())

    def test_cancel_a_queued_and_a_running_job(self) -> None:
        self.open_for(20)
        running = self.add("long", "sleep 300\n", "--priority", "10")
        queued = self.add("later", "echo never\n", "--priority", "20")
        w_queued = self.start("wait", queued)
        w_running = self.start("wait", running)
        runner = self.start("run")
        for _ in range(50):
            if (self.q / "running" / f"{running}.pid").exists():
                break
            time.sleep(0.1)
        self.assertIn(f"removed {queued}", self.nq("cancel", queued).stdout)
        self.assertIn(f"stopped {running}", self.nq("cancel", running).stdout)
        out, _ = w_running.communicate(timeout=30)
        self.assertIn("cancelled (idle-queue cancel)", out)
        w_queued.communicate(timeout=30)
        self.assertEqual(w_queued.returncode, 4)
        self.assertEqual(self.nq("cancel", "50_nothing", check=False).returncode, 2)
        runner.kill()

    def test_an_idle_runner_stops_at_once_on_term(self) -> None:
        self.open_for(60, poll=30)
        runner = self.start("run")
        for _ in range(50):
            if "queue empty" in self.log():
                break
            time.sleep(0.1)
        t0 = time.monotonic()
        runner.send_signal(signal.SIGTERM)
        runner.wait(timeout=40)
        self.assertLess(time.monotonic() - t0, 3)
        self.assertIn("runner stopped by a signal", self.log())

    # -- the waiter, again -----------------------------------------------------------------------------------------
    def test_another_jobs_purpose_text_does_not_end_a_waiter(self) -> None:
        now = dt.datetime.now()
        self.window(hms(now + dt.timedelta(hours=1)), hms(now + dt.timedelta(hours=2)))
        mine = self.add("mine", "echo mine\n")
        waiter = self.start("wait", mine)
        self.nq("add", str(self.job("theirs", "true\n")), "--owner", "other", "--purpose",
                "train until the window over; then checkpoint")
        time.sleep(3)
        self.assertIsNone(waiter.poll(), "the waiter exited on another job's purpose text")

    def test_a_waiter_ignores_a_job_whose_name_starts_with_its_own(self) -> None:
        self.open_for(8)
        self.add("a-b", "exit 7\n", "--priority", "10")
        self.add("a", "sleep 3\nexit 0\n", "--priority", "10")   # 10_a-b ends while the waiter watches
        waiter = self.start("wait", "10_a")
        self.run_window()
        out, _ = waiter.communicate(timeout=20)
        self.assertIn("10_a ended rc 0", out)

    def test_parallel_adds_of_one_name_queue_it_once(self) -> None:
        now = dt.datetime.now()
        self.window(hms(now + dt.timedelta(hours=1)), hms(now + dt.timedelta(hours=2)))
        a, b = self.job("one", "echo one\n"), self.job("two", "echo two\n")
        for trial in range(5):
            procs = [subprocess.Popen([str(NQ), "add", str(s), "--name", f"smoke{trial}", "--owner", "t",
                                       "--purpose", "p"], env=self.env, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL) for s in (a, b)]
            codes = sorted(p.wait(timeout=30) for p in procs)
            self.assertEqual(codes, [0, 2], f"trial {trial}")

    def test_window_on_a_dst_night(self) -> None:
        self.env["TZ"] = "America/New_York"
        self.window("00:00", "02:30")
        out = self.nq("window", "--at", "2026-03-08 01:00").stdout.split()
        self.assertEqual(out[0], "in")
        self.assertRegex(out[1], r"^\d{10}$")
        self.nq("window", "--at", "2026-03-08 02:15")   # a time that does not exist that night

    def test_add_odd_arguments(self) -> None:
        self.open_for(3)
        ok = self.job("ok", "echo ok\n")
        self.assertEqual(self.nq("add", str(ok), "--owner", "me", "--purpose", "   ", check=False).returncode, 2)
        self.assertEqual(self.nq("add", str(ok), "--owner", "me", "--purpose", "a\rb", check=False).returncode, 2)
        self.assertIn("queued 50_ok", self.nq("add", "--owner", "me", "--purpose", "p", "--", str(ok)).stdout)

    # -- the waiter ------------------------------------------------------------------------------------------------
    def test_the_waiter_wakes_when_its_job_ends(self) -> None:
        self.open_for(8)
        name = self.add("fails", "echo some-output\nexit 5\n")
        waiter = self.start("wait", name)
        time.sleep(1)
        self.assertIsNone(waiter.poll())
        self.run_window()
        out, _ = waiter.communicate(timeout=20)
        self.assertEqual(waiter.returncode, 0)
        self.assertIn(f"{name} ended rc 5 (failed)", out)
        self.assertIn("some-output", out)
        again = self.nq("wait", name)
        self.assertIn("ended rc 5", again.stdout)

    def test_the_waiter_says_when_its_job_did_not_run_tonight(self) -> None:
        self.open_for(5, kill_after=1)
        self.add("hog", "sleep 300\n", "--priority", "10")
        name = self.add("behind", "echo never\n", "--priority", "20")
        waiter = self.start("wait", name)
        self.run_window()
        out, _ = waiter.communicate(timeout=30)
        self.assertEqual(waiter.returncode, 3, out)
        self.assertIn("stays queued", out)
        self.assertTrue((self.q / "queue" / f"{name}.sh").exists())

    def test_waiting_on_an_unknown_job(self) -> None:
        self.open_for(3)
        self.assertEqual(self.nq("wait", "50_nothing", check=False).returncode, 4)
        self.assertEqual(self.nq("wait", "bad name", check=False).returncode, 2)

    # -- adding ----------------------------------------------------------------------------------------------------
    def test_add_checks_its_input_and_shows_the_policy(self) -> None:
        self.open_for(3, policy="lab research only")
        ok = self.job("ok", "echo ok\n")
        missing_purpose = self.nq("add", str(ok), "--owner", "me", check=False)
        self.assertEqual(missing_purpose.returncode, 2)
        self.assertIn("lab research only", missing_purpose.stderr)
        self.assertEqual(self.nq("add", str(ok), "--purpose", "p", check=False).returncode, 2)
        broken = self.job("broken", "if then fi (\n")
        self.assertEqual(self.nq("add", str(broken), "--owner", "me", "--purpose", "p", check=False).returncode, 2)
        self.assertEqual(self.nq("add", str(ok), "--owner", "me", "--purpose", "p", "--priority", "5",
                                 check=False).returncode, 2)
        self.assertEqual(self.nq("add", str(ok), "--owner", "me", "--purpose", "p", "--name", "a.b",
                                 check=False).returncode, 2)
        self.assertEqual(self.nq("add", str(ok), "--owner", "me", "--purpose", "two\nlines",
                                 check=False).returncode, 2)
        first = self.nq("add", str(ok), "--owner", "me", "--purpose", "p", "--needs", "cpu, 1 min")
        self.assertIn("queued 50_ok", first.stdout)
        self.assertIn("policy: lab research only", first.stdout)
        self.assertIn("idle-queue wait 50_ok", first.stdout)
        self.assertEqual(self.nq("add", str(ok), "--owner", "me", "--purpose", "p", check=False).returncode, 2)
        queued = text(self.q / "queue" / "50_ok.sh")
        self.assertIn("# owner: me\n# purpose: p\n# needs: cpu, 1 min\n", queued)
        self.assertTrue(queued.endswith("echo ok\n"))
        status = self.nq("status").stdout
        self.assertIn("queued:  50_ok (owner: me; purpose: p)", status)
        self.assertIn("policy:  lab research only", status)

    # -- the hold --------------------------------------------------------------------------------------------------
    def hold(self, until: dt.datetime, owner: str = "holder", reason: str = "robot in use",
             check: bool = True) -> subprocess.CompletedProcess:
        return self.nq("hold", "--until", hms(until), "--owner", owner, "--reason", reason, check=check)

    def logged_at(self, needle: str) -> float:
        """The Unix time of the first runner.log line containing `needle`."""
        for line in self.log().splitlines():
            if needle in line:
                return dt.datetime.fromisoformat(line.split(" ", 1)[0]).timestamp()
        self.fail(f"{needle!r} is not in runner.log (its end):\n{self.log()[-4000:]}")

    def wait_for_log(self, needle: str, seconds: float = 10) -> None:
        for _ in range(int(seconds * 10)):
            if needle in self.log():
                return
            time.sleep(0.1)
        self.fail(f"{needle!r} did not appear in runner.log (its end):\n{self.log()[-4000:]}")

    def held_until(self) -> int:
        return int(next(ln.split()[1] for ln in text(self.q / "hold").splitlines() if ln.startswith("until ")))

    def test_a_held_runner_starts_jobs_once_the_hold_ends_with_the_same_deadline(self) -> None:
        self.open_for(12)
        end = int(self.nq("window").stdout.split()[1])
        name = self.add("after", 'echo "end=$IDLE_QUEUE_DEADLINE"\n')
        until = dt.datetime.now().replace(microsecond=0) + dt.timedelta(seconds=4)
        out = self.hold(until).stdout
        self.assertIn(f"held: no job starts before {until:%a %F %H:%M:%S}", out)
        self.assertIn("a hold doesn't stop a job that is already running (none is running now)", out)
        self.assertIn(f"hold:    no job starts before {until:%a %F %H:%M:%S} (owner: holder; reason: robot in use)",
                      self.nq("status").stdout)
        runner = self.start("run")
        self.wait_for_log("held: no job starts before")
        self.assertNotIn(f"start {name}", self.log())
        runner.wait(timeout=40)
        self.assertGreaterEqual(self.logged_at(f"start {name}"), until.timestamp())
        self.assertIn(f"hold over (it ended at {until:%a %F %H:%M:%S}); jobs may start now", self.log())
        self.assertIn(f"end {name} rc 0", self.log())
        self.assertIn(f"end={end}", text(next((self.q / "logs").glob(f"{name}.*.log"))))
        self.assertEqual(self.log().count("held: "), 1)                  # logged once, not every poll
        self.assertNotIn("hold:", self.nq("status").stdout.split("--- runner.log")[0])  # an ended hold isn't shown

    def test_release_lets_a_held_runner_start_at_its_next_look(self) -> None:
        self.open_for(14)
        end = int(self.nq("window").stdout.split()[1])
        out = self.hold(dt.datetime.fromtimestamp(end)).stdout   # the window's stop: the whole night
        self.assertIn("so no job starts in this window", out)
        self.assertEqual(self.held_until(), end)
        added = self.nq("add", str(self.job("freed", "echo freed\n")), "--owner", "t", "--purpose", "p").stdout
        self.assertIn("the queue is held: no job starts before", added)
        runner = self.start("run")
        self.wait_for_log("held: no job starts before")
        time.sleep(1.5)
        self.assertNotIn("start 50_freed", self.log())
        out = self.nq("release", "--owner", "releaser").stdout
        self.assertIn("released the hold until", out)
        self.assertIn("the runner looks at the queue again within 1s", out)
        self.assertIn("ended rc 0", self.nq("wait", "50_freed", timeout=30).stdout)
        self.assertIn("release by releaser: cleared the hold until", self.log())
        self.assertIn("hold over (released)", self.log())
        self.assertFalse((self.q / "hold").exists())
        self.assertEqual(self.nq("release").stdout.strip(), "no hold is set")
        runner.wait(timeout=30)

    def test_a_hold_does_not_stop_a_running_job_but_holds_the_next(self) -> None:
        self.open_for(16)
        first = self.add("busy", "sleep 3\necho first-done\n", "--priority", "10")
        second = self.add("next", "echo next\n", "--priority", "20")
        runner = self.start("run")
        for _ in range(50):
            if (self.q / "running" / f"{first}.pid").exists():
                break
            time.sleep(0.1)
        until = dt.datetime.now().replace(microsecond=0) + dt.timedelta(seconds=6)
        out = self.hold(until).stdout
        self.assertIn(f"{first} keeps running (idle-queue cancel {first} stops it)", out)
        runner.wait(timeout=40)
        self.assertRegex(self.log(), rf"end {first} rc 0( \(.*\))?\n")
        self.assertLess(self.logged_at(f"end {first}"), until.timestamp())
        self.assertGreaterEqual(self.logged_at(f"start {second}"), until.timestamp())

    def test_hold_again_moves_the_time_earlier_or_later(self) -> None:
        self.open_for(14)
        now = dt.datetime.now().replace(microsecond=0)
        self.hold(now + dt.timedelta(seconds=8))
        later = self.hold(now + dt.timedelta(seconds=10), owner="second", reason="longer").stdout
        self.assertIn(f"it replaces the hold until {now + dt.timedelta(seconds=8):%a %F %H:%M:%S} (owner: holder",
                      later)
        soon = now + dt.timedelta(seconds=3)
        earlier = self.hold(soon, owner="third", reason="done sooner").stdout
        self.assertIn(f"held: no job starts before {soon:%a %F %H:%M:%S}", earlier)
        self.assertIn("owner: third; reason: done sooner", self.nq("status").stdout)
        self.assertEqual(self.held_until(), int(soon.timestamp()))
        name = self.add("soon", "echo soon\n")
        runner = self.start("run")
        self.assertIn("ended rc 0", self.nq("wait", name, timeout=30).stdout)
        self.assertGreaterEqual(self.logged_at(f"start {name}"), soon.timestamp())
        self.assertEqual(self.log().count("it replaces the hold until"), 2)
        runner.wait(timeout=30)

    def test_a_hold_that_leaves_too_little_time_starts_nothing(self) -> None:
        self.open_for(10, min_left=6)
        name = self.add("late", "echo should-not-run\n")
        waiter = self.start("wait", name)
        out = self.hold(dt.datetime.now() + dt.timedelta(seconds=5)).stdout
        self.assertIn("so no job starts in this window", out)
        self.run_window()
        out, _ = waiter.communicate(timeout=30)
        self.assertEqual(waiter.returncode, 3, out)
        self.assertIn("held: no job starts before", self.log())
        self.assertNotIn(f"start {name}", self.log())
        self.assertIn("window over; 1 job(s) wait", self.log())

    def test_hold_times_are_the_next_time_the_clock_shows_them(self) -> None:
        now = dt.datetime.now().replace(microsecond=0)
        start, stop = now + dt.timedelta(hours=1), now + dt.timedelta(hours=2)
        self.window(hms(start), hms(stop))   # opens in an hour
        # by day too, before the window opens: the fallback for someone at work whom an idle check can't see
        out = self.hold(now + dt.timedelta(minutes=30)).stdout
        self.assertEqual(self.held_until(), int((now + dt.timedelta(minutes=30)).timestamp()))
        self.assertRegex(out, r"\(in 0h(30|29)m\)")               # rounded down, and a second may have passed
        self.assertIn("after it, jobs start in the next window", out)
        self.assertNotIn("note:", out)
        # inside the window, as before
        out = self.hold(now + dt.timedelta(minutes=90)).stdout
        self.assertEqual(self.held_until(), int((now + dt.timedelta(minutes=90)).timestamp()))
        self.assertIn("jobs still stop at", out)
        self.assertNotIn("note:", out)
        self.hold(stop)
        self.assertEqual(self.held_until(), int(stop.timestamp()))
        # past the window's end: it holds the whole window, and says so
        out = self.hold(now + dt.timedelta(hours=3)).stdout
        self.assertEqual(self.held_until(), int((now + dt.timedelta(hours=3)).timestamp()))
        self.assertIn(f"note: it holds the whole window from {start:%a %F %H:%M:%S}", out)
        # a time already past today is tomorrow's
        self.hold(now - dt.timedelta(hours=1))
        self.assertEqual(self.held_until(), int((now + dt.timedelta(hours=23)).timestamp()))
        for args in (["--until", "24:00", "--owner", "o", "--reason", "r"],
                     ["--until", "7:50", "--owner", "o", "--reason", "r"],
                     ["--owner", "o", "--reason", "r"],
                     ["--until", hms(now + dt.timedelta(seconds=30)), "--reason", "r"],
                     ["--until", hms(now + dt.timedelta(seconds=30)), "--owner", "o", "--reason", " "],
                     ["--until", hms(now + dt.timedelta(seconds=30)), "--owner", "o", "--reason", "two\nlines"],
                     ["--until", hms(now + dt.timedelta(seconds=30)), "--owner", "o", "--reason", "r", "extra"]):
            with self.subTest(args=args):
                self.assertEqual(self.nq("hold", *args, check=False).returncode, 2)
        self.assertEqual(self.nq("release", "stray", check=False).returncode, 2)

    def test_an_unreadable_hold_is_ignored_and_release_removes_it(self) -> None:
        self.open_for(6)
        self.q.mkdir(parents=True, exist_ok=True)
        (self.q / "hold").write_text("until soon\nowner x\n")
        self.assertIn("hold:    ignored", self.nq("status").stdout)
        name = self.add("runs", "echo ran\n")
        self.run_window()
        self.assertIn(f"end {name} rc 0", self.log())
        self.assertEqual(self.log().count("ignoring"), 1)
        self.assertIn("released an unreadable hold file", self.nq("release").stdout)
        self.assertFalse((self.q / "hold").exists())

    def test_a_hand_edited_hold_cannot_crash_the_runner_or_stick(self) -> None:
        self.open_for(8)
        name = self.add("runs", "echo ran\n")
        # a leading zero would be read as octal by bash arithmetic; too many digits overflow date
        (self.q / "hold").write_text(f"until 0{int(time.time()) + 60}\nowner x\nreason r\n")
        self.run_window()
        self.assertIn(f"end {name} rc 0", self.log())
        self.assertIn("ignoring", self.log())
        (self.q / "hold").write_text("until 999999999999\nowner x\nreason r\n")
        self.assertIn("released an unreadable hold file", self.nq("release").stdout)
        self.assertFalse((self.q / "hold").exists())
        self.open_for(60)
        (self.q / "hold").mkdir()
        self.assertEqual(self.nq("release", check=False).returncode, 2)
        r = self.nq("hold", "--until", hms(dt.datetime.now() + dt.timedelta(seconds=30)), "--owner", "o",
                    "--reason", "r", check=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("is a directory", r.stderr)

    # -- the idle check --------------------------------------------------------------------------------------------
    def idle_setup(self, *, open_for: int | None = None, settle: int = 1, state: str = "idle",
                   check: str | None = None, preempt_grace: int = 1, log_every: int = 0, extra: str = "",
                   **kw) -> None:
        """Settings with a stub idle check. Its answer is the word in self.machine: idle (exit 0), hang, crash, a
        line that starts with "stop" (exit 3: someone needs what the job holds), or anything else (busy, exit 1).
        Without open_for, the window opens in two hours, so the runner is in idle mode."""
        self.machine = self.tmp / "machine"
        self.set_machine(state)
        self.checks = self.tmp / "checks.log"
        stub = self.tmp / "idle-check"
        stub.write_text("#!/bin/bash\n"
                        f'echo "$(date +%s) paused=${{IDLE_QUEUE_PAUSED_S:-}} memkeep=${{IDLE_QUEUE_MEM_KEEP:-}} '
                        f'mark=${{IDLE_QUEUE_RUNNING_MARK:-}} own=${{IDLE_QUEUE_JOB_MARK:-}} '
                        f'job=${{IDLE_QUEUE_JOB:-}} pgid=${{IDLE_QUEUE_JOB_PGID:-}} '
                        f'cg=${{IDLE_QUEUE_JOB_CGROUP:-}}" >> {self.checks}\n'
                        f's=$(cat {self.machine})\n'
                        'case $s in\n'
                        '  idle) echo "nobody around"; exit 0 ;;\n'
                        '  hang) sleep 300 ;;\n'
                        '  crash) kill -HUP $$ ;;\n'
                        '  silent) exit 3 ;;\n'
                        '  stop*) echo "$s"; exit 3 ;;\n'
                        '  *) echo "someone is $s"; exit 1 ;;\n'
                        'esac\n')
        stub.chmod(0o755)
        if open_for is None:
            now = dt.datetime.now()
            self.window(hms(now + dt.timedelta(hours=2)), hms(now + dt.timedelta(hours=3)), **kw)
        else:
            self.open_for(open_for, **kw)
        with self.cfg.open("a") as f:
            f.write(f"NQ_IDLE_CHECK={shlex.quote(check or str(stub))}\nNQ_IDLE_SETTLE_S={settle}\nNQ_IDLE_POLL_S=1\n"
                    f"NQ_IDLE_TIMEOUT_S=2\nNQ_PREEMPT_KILL_AFTER_S={preempt_grace}\nNQ_IDLE_LOG_S={log_every}\n{extra}")

    def set_machine(self, state: str, which: Path | None = None) -> None:
        which = which or self.machine
        tmp = which.with_suffix(".tmp")
        tmp.write_text(state + "\n")
        tmp.replace(which)

    def stop(self, runner: subprocess.Popen) -> None:
        runner.send_signal(signal.SIGTERM)
        runner.wait(timeout=20)

    def wait_until(self, what, seconds: float = 15, why: str = "") -> None:
        for _ in range(int(seconds * 10)):
            if what():
                return
            time.sleep(0.1)
        self.fail(f"timed out: {why}\nrunner.log (its end):\n{self.log()[-4000:]}")

    def job_log(self, name: str) -> str:
        return "".join(text(p) for p in sorted((self.q / "logs").glob(f"{name}.*.log")))

    def test_without_an_idle_check_nothing_changes_outside_the_window(self) -> None:
        now = dt.datetime.now()
        self.window(hms(now + dt.timedelta(hours=2)), hms(now + dt.timedelta(hours=3)))
        r = self.nq("add", str(self.job("early", "echo should-not-run\n")), "--owner", "t", "--purpose", "p",
                    "--max-runtime", "1h")
        self.assertIn("it runs in the next window", r.stdout)
        self.run_window(timeout=20)
        self.assertIn("outside the window", self.log())
        self.assertNotIn("idle check", self.log())
        status = self.nq("status").stdout
        self.assertIn("mode:    off: no idle check is set", status)
        self.assertNotIn("idle:", status)

    def test_an_idle_machine_starts_a_job_only_after_the_settle_time(self) -> None:
        self.idle_setup(settle=3)
        name = self.add("idle", 'echo "mode=$IDLE_QUEUE_MODE end=$IDLE_QUEUE_DEADLINE start=$(date +%s)"\n',
                        "--max-runtime", "1h")
        runner = self.start("run")
        self.wait_for_log(f"end {name} rc 0", 20)
        self.assertIn("outside the window", self.log().splitlines()[1])          # runner up, in idle mode
        settled_after = self.logged_at(f"start {name}") - self.logged_at("idle check: idle (nobody around)")
        self.assertGreaterEqual(settled_after, 2, self.log())                    # 3 s, less the log's rounding
        self.assertIn("if it stays idle", self.log())
        self.assertIn("idle mode", self.log())
        out = self.job_log(name)
        self.assertIn("mode=idle", out)
        end, start = (int(x.split("=")[1]) for x in out.split()[1:3])
        self.assertLessEqual(abs(end - start - 3600), 3)                          # IDLE_QUEUE_DEADLINE = start + max runtime
        status = self.nq("status").stdout
        self.assertIn("mode:    idle: outside the window", status)
        self.assertIn("idle (nobody around); idle since", status)
        self.assertIsNone(runner.poll(), "a runner with an idle check stays up")
        self.stop(runner)

    def test_a_busy_machine_preempts_the_job_which_runs_again_later_and_wait_reports_it(self) -> None:
        self.idle_setup(settle=1, kill_after=2)
        count = self.tmp / "count"
        name = self.add("resumable", f"n=$(( $(cat {count} 2>/dev/null || echo 0) + 1 )); echo $n > {count}\n"
                                     'echo "run $n mode=$IDLE_QUEUE_MODE"\n'
                                     '[ "$n" -ge 2 ] && exit 0\n'
                                     "trap 'echo checkpointed; exit 143' TERM\n"
                                     "sleep 300 & wait\n", "--priority", "30")
        waiter = self.start("wait", name)
        runner = self.start("run")
        self.wait_until(lambda: count.exists(), 15, "the job never started")
        time.sleep(1.5)
        self.set_machine("at the robot")
        t0 = time.monotonic()
        self.wait_for_log(f"preempted {name}", 10)
        self.assertLess(time.monotonic() - t0, 1 + 2 + 2.5, "not preempted within one poll and a check")
        self.assertIn("busy: someone is at the robot", self.log())
        self.assertTrue((self.q / "queue" / f"{name}.sh").exists(), "it was not put back in the queue")
        self.assertFalse((self.q / "running" / f"{name}.sh").exists())
        self.assertIn("checkpointed", self.job_log(name))
        self.assertIn(f"job={name}", text(self.checks))          # the check is told which job runs
        time.sleep(2)
        self.assertIsNone(waiter.poll(), "the waiter woke on a preemption")
        self.assertEqual(self.log().count(f"start {name}"), 1)       # busy: it waits
        status = self.nq("status").stdout
        self.assertIn("busy (someone is at the robot); busy since", status)
        self.assertIn(f"queued:  {name}", status)
        self.set_machine("idle")
        out, _ = waiter.communicate(timeout=30)
        self.assertEqual(waiter.returncode, 0, out)
        self.assertIn(f"{name} ended rc 0 (ok)", out)
        self.assertIn("preempted 1 time(s) before this run, when the machine got busy:", out)
        self.assertIn("(someone is at the robot)", out)
        self.assertIn("run 2 mode=idle", out)
        self.assertEqual(self.log().count(f"start {name}"), 2)
        self.assertEqual(len(list((self.q / "logs").glob(f"{name}.*.log"))), 2)
        self.stop(runner)

    def test_preemption_stops_only_the_jobs_own_processes_with_the_shorter_grace(self) -> None:
        self.idle_setup(settle=1, kill_after=60, preempt_grace=1)    # the window end's grace would be a minute
        other = subprocess.Popen(["setsid", "sleep", "120"])     # someone else's process
        self.procs.append(other)
        child = self.tmp / "child.pid"
        name = self.add("tree", f"( trap '' TERM; exec sleep 300 ) & echo $! > {child}\nsleep 300\n")
        runner = self.start("run")
        self.wait_until(lambda: child.exists() and text(child).strip(), 15, "the job never started")
        self.set_machine("busy")
        t0 = time.monotonic()
        self.wait_for_log(f"preempted {name}", 10)
        self.assertLess(time.monotonic() - t0, 1 + 2 + 1 + 2, "the KILL did not come after the preemption's grace")
        self.assertFalse(alive(int(text(child))), "its child ignored TERM, and should be killed after the grace")
        self.assertIsNone(other.poll(), "preemption hit a process that is not the job's")
        self.assertIsNone(runner.poll(), "the runner itself stopped")
        self.stop(runner)

    def test_a_failing_hanging_or_missing_idle_check_counts_as_busy(self) -> None:
        cases = [("crash", None, "the idle check died (signal 1)"),
                 ("silent", None, "the idle check said busy (rc 3) without a reason"),
                 ("hang", None, "the idle check took over 2s, so it counts as busy"),
                 ("idle", "/nonexistent/idle-check", "the idle check could not run (rc 127)")]
        for state, check, reason in cases:
            with self.subTest(state=state, check=check):
                shutil.rmtree(self.q, ignore_errors=True)
                self.idle_setup(settle=1, state=state, check=check)
                name = self.add("blocked", "echo should-not-run\n")
                runner = self.start("run")
                self.wait_for_log("idle check: busy", 10)
                time.sleep(3.5)
                self.assertNotIn(f"start {name}", self.log())
                self.assertIn(reason, self.log())
                self.assertIn(reason, self.nq("status").stdout)
                self.stop(runner)

    def test_a_night_only_job_never_starts_outside_the_window(self) -> None:
        self.idle_setup(settle=1)
        night = self.add("nightly", "echo should-not-run\n", "--priority", "10", "--night-only")
        other = self.add("anytime", "echo ran\n", "--priority", "20")
        self.assertIn("night-only", text(self.q / "queue" / f"{night}.sh"))
        waiter = self.start("wait", night)
        runner = self.start("run")
        self.wait_for_log(f"end {other} rc 0", 15)
        time.sleep(2)
        self.assertNotIn(f"start {night}", self.log())
        self.assertIn("nothing to run outside the window (1 night-only job(s) wait for it)", self.log())
        self.assertIn(f"queued:  {night} (owner: tester; purpose: test nightly) [night-only]", self.nq("status").stdout)
        self.assertIsNone(waiter.poll())
        self.stop(runner)

    def test_a_hold_also_holds_idle_starts(self) -> None:
        self.idle_setup(settle=1)
        start = dt.datetime.now() + dt.timedelta(hours=2)
        self.hold(start + dt.timedelta(minutes=30))
        name = self.add("held", "echo ran\n")
        runner = self.start("run")
        self.wait_for_log("held: no job starts before", 10)
        time.sleep(3)
        self.assertNotIn(f"start {name}", self.log())
        self.nq("release", "--owner", "releaser")
        self.assertIn("ended rc 0", self.nq("wait", name, timeout=30).stdout)
        self.stop(runner)

    def test_a_job_started_outside_the_window_stops_at_its_max_runtime(self) -> None:
        self.idle_setup(settle=1, kill_after=1)
        name = self.add("overrun", "sleep 300\n", "--max-runtime", "3s")
        runner = self.start("run")
        out = self.nq("wait", name, timeout=30).stdout
        self.assertIn(f"{name} ended rc 124 (stopped at its max runtime", out)
        self.assertIn(f"end {name} rc 124 at-max-runtime", self.log())
        self.assertTrue(list((self.q / "done").glob(f"{name}.*.rc124-at-max-runtime.sh")))
        self.stop(runner)
        r = self.nq("add", str(self.job("x", "true\n")), "--owner", "t", "--purpose", "p", "--max-runtime", "2d",
                    check=False)
        self.assertEqual(r.returncode, 2)

    def test_inside_the_window_an_idle_machine_starts_at_once(self) -> None:
        self.idle_setup(open_for=20, settle=60)
        end = int(self.nq("window").stdout.split()[1])
        name = self.add("night", 'echo "mode=$IDLE_QUEUE_MODE end=$IDLE_QUEUE_DEADLINE"\n', "--max-runtime", "1h")
        runner = self.start("run")
        self.wait_for_log(f"end {name} rc 0", 10)
        self.assertIn(f"mode=window end={end}", self.job_log(name))   # the window's end, not start + max runtime
        self.assertIn("mode:    window: jobs start while the idle check passes", self.nq("status").stdout)
        self.stop(runner)

    def test_inside_the_window_a_busy_check_holds_jobs_back_and_preempts_them(self) -> None:
        self.idle_setup(open_for=60, settle=4, state="busy", kill_after=1)
        count = self.tmp / "count"
        name = self.add("night", f"n=$(( $(cat {count} 2>/dev/null || echo 0) + 1 )); echo $n > {count}\n"
                                 'echo "run $n mode=$IDLE_QUEUE_MODE"\n[ "$n" -ge 2 ] && exit 0\nsleep 300\n')
        runner = self.start("run")
        self.wait_for_log("idle check: busy (someone is busy)", 10)
        time.sleep(2)
        self.assertNotIn(f"start {name}", self.log())
        self.set_machine("idle")
        self.wait_until(lambda: count.exists(), 15, "the job never started")
        # the check said busy just now, so the settle applies inside the window too (in whole seconds, counted from the
        # last busy answer: 2 s at least of the 4)
        self.assertGreaterEqual(self.logged_at(f"start {name}") - self.logged_at("idle check: idle"), 1, self.log())
        self.set_machine("busy")
        self.wait_for_log(f"preempted {name}", 10)
        self.set_machine("idle")
        self.assertIn("ended rc 0", self.nq("wait", name, timeout=30).stdout)
        self.assertIn("run 2 mode=window", self.job_log(name))
        self.stop(runner)

    def test_the_runner_stays_up_past_the_window_and_restarts_on_new_settings(self) -> None:
        self.idle_setup(open_for=3, settle=1)
        runner = self.start("run")
        self.wait_for_log("window over; 0 night-only job(s) wait for the next window", 15)
        self.assertIsNone(runner.poll(), "the runner left at the window's end")
        with self.cfg.open("a") as f:
            f.write("# changed\n")
        self.wait_for_log("its command or settings changed; the runner restarts to load them", 10)
        self.wait_until(lambda: self.log().count("runner up (idle-queue") == 2, 10, "it did not come back")
        name = self.add("after", 'echo "mode=$IDLE_QUEUE_MODE"\n')
        self.wait_for_log(f"end {name} rc 0", 15)
        self.assertIn("mode=idle", self.job_log(name))
        self.assertIsNone(runner.poll())
        self.stop(runner)
        self.assertIn("runner stopped by a signal", self.log())

    def test_install_with_an_idle_check(self) -> None:
        stub = self.tmp / "check"
        stub.write_text("#!/bin/sh\necho all quiet\n")
        stub.chmod(0o755)
        now = dt.datetime.now()                                  # a window that isn't open, whenever this test runs
        window = [(now + dt.timedelta(hours=h)).strftime("%H:%M") for h in (2, 3)]
        r = self.nq("install", "--start", window[0], "--stop", window[1], "--dir", str(self.q), "--idle-check", str(stub),
                    "--idle-settle", "20m", "--no-enable")
        self.assertIn("idle check: idle now (all quiet)", r.stdout)
        self.assertIn("idle check: " + str(stub) + ", settle 20m", r.stdout)
        service = text(self.tmp / "units" / "idle-queue.service")
        timer = text(self.tmp / "units" / "idle-queue.timer")
        self.assertIn("TimeoutStartSec=infinity", service)
        self.assertRegex(service, r"TimeoutStopSec=\d+s")   # longer than the grace its job gets, see below
        self.assertIn("whenever the machine is idle", service)
        self.assertIn("OnUnitInactiveSec=1min", timer)          # it comes back a minute after it stops
        self.assertIn("OnStartupSec=2min", timer)
        got = subprocess.run(["bash", "-c", '. "$1"; echo "$NQ_IDLE_CHECK|$NQ_IDLE_SETTLE_S|$NQ_IDLE_POLL_S|'
                              '$NQ_IDLE_TIMEOUT_S|$NQ_MAX_RUNTIME_S"', "_", str(self.cfg)],
                             check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(got, f"{stub}|1200|30|20|14400")
        r = self.nq("install", "--idle-check", "/nonexistent/check", "--no-enable", check=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("could not run", r.stderr)
        self.assertIn(str(stub), text(self.cfg))             # a refused install changes nothing
        self.assertEqual(self.nq("install", "--idle-settle", "soon", "--no-enable", check=False).returncode, 2)
        self.nq("install", "--idle-check", "", "--no-enable")      # '' removes it: the window-only units again
        self.assertNotIn("OnUnitInactiveSec", text(self.tmp / "units" / "idle-queue.timer"))
        self.assertRegex(text(self.tmp / "units" / "idle-queue.service"), r"TimeoutStartSec=\d+s")
        self.assertIn("mode:    off", self.nq("status").stdout)

    # -- review round 1 ----------------------------------------------------------------------------------------------
    def detached_job(self, name: str, *extra: str, tail: str = "sleep 300\n") -> tuple[str, Path]:
        """A job that starts a child in a new session (as start_new_session=True does), then runs `tail`."""
        child = self.tmp / f"{name}.child"
        job = self.add(name, f"setsid sleep 600 & echo $! > {child}\n{tail}", *extra)
        return job, child

    def cap_memory(self) -> None:
        with self.cfg.open("a") as f:
            f.write("NQ_MEMORY_MAX=1G\n")                     # each job's scope gets it

    def child_pid(self, child: Path) -> int:
        self.wait_until(lambda: child.exists() and text(child).strip(), 15, "the job never started its child")
        pid = int(text(child))

        def detached() -> bool:
            try:
                return os.getsid(pid) == pid
            except ProcessLookupError:
                return True                                       # it has already ended

        # the job writes the pid before setsid has run, and until then the child is still in the job's process group
        self.wait_until(detached, 15, "the job's child never got a session of its own")
        # if a test fails with it still alive, stop it: only this pid, and only while it is still that sleep
        self.addCleanup(lambda: alive(pid) and "sleep 600" in Path(f"/proc/{pid}/cmdline").read_bytes()
                        .replace(b"\0", b" ").decode() and os.kill(pid, signal.SIGKILL))
        return pid

    def test_a_preempted_jobs_detached_children_are_stopped_before_it_reruns(self) -> None:
        if not scopes_usable():
            self.skipTest("needs a systemd user manager (systemd-run --user --scope)")
        self.idle_setup(settle=1, kill_after=60, extra="NQ_MEMORY_MAX=1G\n")
        count = self.tmp / "count"
        name, child = self.detached_job("detach", tail=f"echo run >> {count}\nsleep 300\n")
        runner = self.start("run")
        first = self.child_pid(child)
        self.wait_for_log("start", 5)
        unit = text(self.q / "running" / f"{name}.pid").split()[3]
        cgroup = text(self.q / "running" / f"{name}.cg").strip()
        self.assertRegex(unit, rf"^idle-queue-job-\d+-{name}-\d+\.scope$")   # its own transient scope
        self.assertTrue(cgroup.endswith("/" + unit), cgroup)
        self.assertEqual(text(Path(f"/proc/{first}/cgroup")).strip(), f"0::{cgroup}")
        time.sleep(1.5)
        self.assertIn(f"cg={cgroup}\n", text(self.checks))   # the check is told exactly where the job runs
        self.set_machine("busy")
        self.wait_for_log(f"preempted {name}", 10)
        self.assertFalse(alive(first), "the job's setsid child outlived its preemption")
        child.unlink()
        self.set_machine("idle")
        second = self.child_pid(child)
        self.assertNotEqual(first, second)
        self.assertEqual(text(count).count("run"), 2)
        self.stop(runner)
        self.assertFalse(alive(second), "a runner stopped by a signal left the job's setsid child")

    def test_nothing_a_job_detached_outlives_its_end_its_deadline_or_a_cancel(self) -> None:
        if not scopes_usable():
            self.skipTest("needs a systemd user manager (systemd-run --user --scope)")
        self.open_for(30, kill_after=1)
        self.cap_memory()
        done, c1 = self.detached_job("done", "--priority", "10", tail="exit 0\n")
        cancelled, c2 = self.detached_job("cancelled", "--priority", "20")
        runner = self.start("run")
        k1 = self.child_pid(c1)
        self.wait_for_log(f"end {done} rc 0", 10)
        self.assertIn(f"stopped what {done} left running in the background", self.log())
        self.assertFalse(alive(k1), "a finished job's setsid child outlived it")
        k2 = self.child_pid(c2)
        self.assertIn(f"stopped {cancelled}", self.nq("cancel", cancelled).stdout)
        self.wait_for_log(f"end {cancelled}", 10)
        self.assertFalse(alive(k2), "a cancelled job's setsid child outlived it")
        self.stop(runner)
        self.open_for(4, kill_after=1)
        self.cap_memory()
        late, c3 = self.detached_job("late")
        self.run_window()
        self.assertIn(f"end {late} rc 124 at-window-end", self.log())
        self.assertFalse(alive(int(text(c3))), "the window's end left a job's setsid child")

    def unmarked(self) -> Path:
        """The script with its jobs' marks taken out."""
        nq = self.tmp / "unmarked"
        code = text(NQ)
        self.assertEqual(code.count("\nnew_mark() {\n"), 1)
        nq.write_text(code.replace("\nnew_mark() {\n", "\nnew_mark() {\n  return 1\n"))
        nq.chmod(0o755)
        return nq

    def stopped_wherever_it_runs(self, elsewhere: str, extra: str) -> None:
        """A job moves its work to where the runner didn't put it, with the command `elsewhere`: one starts it in the
        background, the other becomes it (exec), so that only the job's timeout is left where the runner put the job.
        A preemption, a cancel and the window's end must stop that work. The control: without the mark a preemption
        doesn't (it can't see the work, and once even takes the job for ended)."""
        global NQ
        shipped, unmarked = NQ, self.unmarked()
        # The work, which has a child in a session of its own: the job's timeout passes a TERM on to its own child and
        # its group, and would reach an exec'd job that way. (In a file, since systemd-run may expand a $ in arguments.)
        sleeper = self.tmp / "sleeper"
        sleeper.write_text('setsid sleep 600 &\necho $! > "$1"\nwait\n')
        for n, (kind, how) in enumerate((k, h) for k in ("background", "exec")
                                        for h in ("preemption", "cancel", "window end", "preemption, without the mark")):
            with self.subTest(work=kind, stopped_by=how):
                self.q = self.tmp / f"q{n}"
                child = self.tmp / f"child{n}"
                work = f"{elsewhere} bash {sleeper} {child}"
                if how == "window end":
                    self.open_for(8, kill_after=1)
                    with self.cfg.open("a") as f:
                        f.write(extra)
                else:
                    self.idle_setup(settle=1, extra=extra)
                name = self.add("job", f"{work} &\nsleep 300\n" if kind == "background" else f"exec {work}\n")
                if "without" in how:
                    NQ = unmarked
                runner = None
                try:
                    if how == "window end":
                        self.run_window()
                        self.assertIn(f"end {name} rc 124 at-window-end", self.log())
                        pid = self.child_pid(child)
                    else:
                        runner = self.start("run")
                        pid = self.child_pid(child)
                        self.assertTrue(alive(pid))
                        if how == "cancel":
                            self.nq("cancel", name)
                            self.wait_for_log(f"end {name} rc", 10)
                        else:
                            self.set_machine("busy")
                            if how == "preemption":
                                self.wait_for_log(f"preempted {name}", 10)
                            else:
                                time.sleep(5)                     # the check, the grace and the KILL: 3 s at most
                    self.assertEqual(alive(pid), "without" in how, self.log())
                finally:
                    NQ = shipped
                    if runner:
                        self.stop(runner)

    def test_work_in_another_session_is_stopped_without_scopes_too(self) -> None:
        self.stopped_wherever_it_runs("setsid", "NQ_JOB_SCOPE=off\n")

    def test_work_in_a_scope_the_job_made_itself_is_stopped(self) -> None:
        if not scopes_usable():
            self.skipTest("needs a systemd user manager (systemd-run --user --scope)")
        self.stopped_wherever_it_runs("systemd-run --user --scope --quiet --collect -p MemoryMax=1G", "NQ_MEMORY_MAX=1G\n")

    def test_a_lost_jobs_detached_work_is_stopped_by_the_next_runner(self) -> None:
        """The runner and the job's own timeout process are killed: only the mark on record leads to what is left."""
        self.idle_setup(settle=1, extra="NQ_JOB_SCOPE=off\n")
        name, child = self.detached_job("lost")
        runner = self.start("run")
        pid = self.child_pid(child)
        record = text(self.q / "running" / f"{name}.pid").split()
        self.assertRegex(record[4], rf"^\d+\.{name}\.\d{{14}}\.[0-9a-f]{{16}}$")
        runner.kill()
        runner.wait()
        os.killpg(int(record[0]), signal.SIGKILL)                 # the group the runner made for the job, this test's own
        self.wait_until(lambda: not alive(int(record[0])), 5)
        self.assertTrue(alive(pid))
        self.assertIn(f"running: {name}", self.nq("status").stdout)   # status leaves it to the next runner
        runner = self.start("run")
        self.wait_for_log(f"end {name} rc lost", 10)
        self.assertIn(f"stopping {name}: still running, but its runner died", self.log())
        self.assertFalse(alive(pid))
        self.stop(runner)

    def test_the_check_gets_the_mark_under_another_name(self) -> None:
        self.idle_setup(settle=1)
        name = self.add("marked", "echo \"mark=$IDLE_QUEUE_JOB_MARK\"\nsleep 300\n")
        runner = self.start("run")
        self.wait_until(lambda: "mark=" in self.job_log(name), 15, "the job never started")
        mark = self.job_log(name).split("mark=")[1].split()[0]
        self.assertEqual(text(self.q / "running" / f"{name}.pid").split()[4], mark)
        self.wait_until(lambda: f"mark={mark} own= job={name} " in text(self.checks), 5, "the check did not get the mark")
        self.assertIn(" mark= own= job= ", text(self.checks))     # and no mark while no job runs
        self.stop(runner)

    def test_services_that_got_the_jobs_environment_from_the_manager_are_left_alone(self) -> None:
        """A job that hands its environment to the service manager (systemctl --user import-environment) marks every
        service started after that. The manager is a stand-in here, and so is the service."""
        fake, manager = self.tmp / "fakebin", self.tmp / "manager.env"
        fake.mkdir()
        (fake / "systemctl").write_text(f'#!/bin/bash\n[ "$*" = "--user show-environment" ] && cat {manager} 2>/dev/null\n')
        (fake / "systemctl").chmod(0o755)
        self.env["PATH"] = f"{fake}:{self.env['PATH']}"
        self.idle_setup(settle=1, extra="NQ_JOB_SCOPE=off\n")
        mine = self.tmp / "child.pid"
        name = self.add("desktop", f"env | grep ^IDLE_QUEUE_JOB_MARK > {manager}\nsleep 300 & echo $! > {mine}\nsleep 300\n")
        runner = self.start("run")
        self.wait_until(lambda: mine.exists() and text(mine).strip(), 15, "the job never started")
        var, value = text(manager).strip().split("=")
        service = subprocess.Popen(["sleep", "60"], env={**self.env, var: value}, start_new_session=True)
        self.procs.append(service)
        self.set_machine("busy")
        self.wait_for_log(f"preempted {name}", 10)
        self.assertFalse(alive(int(text(mine))))
        self.assertIsNone(service.poll(), "a service the job did not start was stopped")
        self.assertIn(f"the service manager has the environment of {name}", self.log())
        self.stop(runner)

    @staticmethod
    def stop_cause(stop: Path) -> str:
        """The cause running/<job>.stop gives ("planned" until a stop begins), or "" while there is none to read."""
        try:
            f = text(stop).split()
        except (FileNotFoundError, AssertionError):
            return ""
        return f[2] if len(f) > 2 else ""

    def silent_manager(self) -> Path:
        """Put a stand-in for systemctl on the PATH, which doesn't answer while the returned file exists."""
        silent, fake = self.tmp / "silent", self.tmp / "fakebin"
        fake.mkdir()
        (fake / "systemctl").write_text(f"#!/bin/bash\n[ ! -e {silent} ] || exec sleep 20\nexit 0\n")
        (fake / "systemctl").chmod(0o755)
        self.env["PATH"] = f"{fake}:{self.env['PATH']}"
        return silent

    def stopped_once_the_manager_answers(self, elsewhere: str, extra: str) -> None:
        """The service manager stops answering (a loaded machine) while a job has work outside its scope. That work is
        still the job's for the idle check. A preemption stops at once what ran before the silence. What started since
        could as well be a service that got the mark from the manager: it is left until the manager answers, and
        nothing starts beside it."""
        silent = self.silent_manager()
        old, new, go, seen = (self.tmp / x for x in ("old", "new", "go", "seen"))
        seen.touch()
        sleeper, chk = self.tmp / "sleeper", self.tmp / "by-mark"
        sleeper.write_text('setsid sleep 600 &\necho $! > "$1"\nwait\n')
        # as a real check: the job's work is its own by the mark only, and anything else of it is someone's load
        chk.write_text(f'#!/bin/bash\nfor f in {old} {new}; do\n'
                       '  p=$(cat $f 2>/dev/null); [ -n "$p" ] && [ -e "/proc/$p" ] || continue\n'
                       '  if [ -z "$IDLE_QUEUE_RUNNING_MARK" ] \\\n'
                       '      || ! grep -qzxF "IDLE_QUEUE_JOB_MARK=$IDLE_QUEUE_RUNNING_MARK" "/proc/$p/environ"; then\n'
                       '    echo "own work outside the job"; exit 1\n  fi\n'
                       f'  echo "${{f##*/}}" >> {seen}\ndone\n'
                       f's=$(cat {self.tmp}/machine); echo "someone is $s"; [ "$s" = idle ]\n')
        chk.chmod(0o755)
        self.idle_setup(settle=1, check=str(chk), extra=extra)
        name = self.add("twin", f"[ ! -e {go} ] || exec sleep 300\n{elsewhere} bash {sleeper} {old} &\n"
                                f"while [ ! -e {go} ]; do sleep 0.1; done\n{elsewhere} bash {sleeper} {new} &\nsleep 300\n")
        runner = self.start("run")
        before = self.child_pid(old)
        self.wait_until(lambda: text(seen).count("old") >= 2, 15, "the check did not run twice")
        silent.touch()
        time.sleep(4)                                             # longer than the runner waits for an answer
        go.touch()
        after = self.child_pid(new)
        self.wait_until(lambda: text(seen).count("new") >= 2, 25, "the check did not see the job's work as its own")
        self.assertNotIn("preempted", self.log())
        self.set_machine("busy")
        self.wait_for_log(f"preempted {name}", 25)
        self.assertFalse(alive(before), self.log())
        self.assertTrue(alive(after), self.log())
        self.assertIn(f"{name} is stopped, except for what may be someone else's: process(es) ", self.log())
        self.set_machine("idle")
        time.sleep(5)
        self.assertEqual(self.log().count(f"start {name} "), 1, "a job was started beside what is left of the last one")
        self.assertRegex(self.nq("status").stdout, f"(?m)^left:    {name}: ")
        silent.unlink()
        self.wait_until(lambda: self.log().count(f"start {name} ") == 2, 25, "the job did not run again")
        self.assertFalse(alive(after))
        self.assertIn(f"stopped what {name} had left running", self.log())
        self.assertNotIn("left:  ", self.nq("status").stdout.split("--- runner.log")[0])
        self.stop(runner)

    def test_a_silent_service_manager_neither_hides_the_jobs_work_nor_orphans_it(self) -> None:
        self.stopped_once_the_manager_answers("setsid", "NQ_JOB_SCOPE=off\n")

    def test_a_silent_service_manager_does_not_orphan_work_in_a_scope_the_job_made(self) -> None:
        if not scopes_usable():
            self.skipTest("needs a systemd user manager (systemd-run --user --scope)")
        self.stopped_once_the_manager_answers("systemd-run --user --scope --quiet --collect -p MemoryMax=1G",
                                              "NQ_MEMORY_MAX=1G\n")

    def test_a_jobs_main_process_is_stopped_wherever_it_went(self) -> None:
        """The manager is silent from the job's start, and the process the job's timeout runs left the job's scope (or
        its process group): it is still the job's, as the child of the job's timeout process, so a stop reaches it
        without the manager's word, and the job goes back in the queue."""
        silent = self.silent_manager()
        cases = [("", "NQ_JOB_SCOPE=off\n")]
        if scopes_usable():
            cases.append(("systemd-run --user --scope --quiet --collect -p MemoryMax=1G ", "NQ_MEMORY_MAX=1G\n"))
        for n, (elsewhere, extra) in enumerate(cases):
            with self.subTest(elsewhere=elsewhere):
                silent.touch()
                self.q, main = self.tmp / f"q{n}", self.tmp / f"main{n}"
                self.idle_setup(settle=1, extra=extra)
                name = self.add("moved", f"echo $$ > {main}\nexec {elsewhere}setsid sleep 600\n")
                runner = self.start("run")
                pid = self.child_pid(main)
                self.set_machine("busy")
                self.wait_for_log(f"preempted {name}", 25)
                self.assertFalse(alive(pid))
                self.assertIn("doesn't answer whether it has the mark", self.log())
                self.assertNotIn(f"{name} is stopped, except for", self.log())
                self.stop(runner)

    def test_a_preempted_job_goes_back_however_slowly_its_timeout_process_exits(self) -> None:
        # what may not be signalled yet is left over, and the job's own timeout process takes a second to exit
        silent = self.silent_manager()
        silent.touch()
        slow = self.tmp / "fakebin" / "timeout"
        slow.write_text("#!/usr/bin/env python3\nimport os, subprocess, sys, time\na = sys.argv[1:]\n"
                        f"if '/running/' not in a[-1]:\n    os.execv({shutil.which('timeout')!r}, ['timeout', *a])\n"
                        "os.setpgid(0, 0)\nrc = subprocess.call(a[3:])\ntime.sleep(1)\nsys.exit(rc if rc >= 0 else 128 - rc)\n")
        slow.chmod(0o755)
        self.idle_setup(settle=1, extra="NQ_JOB_SCOPE=off\n")
        name, child = self.detached_job("slow")
        runner = self.start("run")
        pid = self.child_pid(child)
        self.set_machine("busy")
        self.wait_until(lambda: f"preempted {name}" in self.log() or f"end {name}" in self.log(), 30, "it was not stopped")
        self.assertIn(f"preempted {name}", self.log())
        self.assertTrue((self.q / "queue" / f"{name}.sh").exists())
        self.assertTrue(alive(pid))                               # (left for later)
        silent.unlink()
        self.wait_for_log(f"stopped what {name} had left running", 20)
        self.stop(runner)

    def test_a_silent_manager_at_the_deadline_is_logged_once(self) -> None:
        self.silent_manager().touch()
        self.idle_setup(settle=1, kill_after=25, extra="NQ_JOB_SCOPE=off\n")
        main = self.tmp / "main"
        name = self.add("late", f"trap '' TERM\necho $$ > {main}\nexec setsid sleep 600\n", "--max-runtime", "8")
        runner = self.start("run")
        self.child_pid(main)
        # busy only once the deadline has begun its stop: a busy result before it preempts this --no-pause job
        stop = self.q / "running" / f"{name}.stop"
        self.wait_until(lambda: self.stop_cause(stop) == "deadline", 30, "no stop at its deadline")
        self.set_machine("busy")
        self.wait_for_log(f"end {name} rc 137 at-max-runtime", 60)
        self.assertEqual(self.log().count(f"{name} is already stopping at its deadline"), 1, self.log())
        self.stop(runner)

    def test_a_runner_does_not_end_the_night_before_a_silent_manager_answers(self) -> None:
        silent = self.silent_manager()
        silent.touch()
        self.open_for(6, kill_after=1)
        with self.cfg.open("a") as f:
            f.write("NQ_JOB_SCOPE=off\nNQ_IDLE_POLL_S=1\n")
        name, child = self.detached_job("night")
        runner = self.start("run")
        pid = self.child_pid(child)
        self.wait_for_log(f"end {name} rc 124 at-window-end", 25)
        time.sleep(3)
        self.assertTrue(alive(pid))
        self.assertIsNone(runner.poll(), "the runner left without stopping it")
        silent.unlink()
        runner.wait(timeout=25)
        self.assertFalse(alive(pid))
        self.assertIn(f"stopped what {name} had left running", self.log())
        self.assertIn("window over; 0 job(s) wait", self.log())

    def test_a_silent_manager_does_not_hold_up_a_runner_that_is_stopped(self) -> None:
        # systemd kills a service that takes too long to stop, and then nothing finishes the job
        silent = self.silent_manager()
        silent.touch()
        self.idle_setup(settle=1, extra="NQ_JOB_SCOPE=off\n")
        name, child = self.detached_job("served")
        runner = self.start("run")
        pid = self.child_pid(child)
        t0 = time.monotonic()
        runner.send_signal(signal.SIGTERM)
        runner.wait(timeout=90)
        self.assertLess(time.monotonic() - t0, 17)                # 4 questions at most, 3 s each, and 1 s of grace
        self.assertIn(f"end {name} rc lost", self.log())
        self.assertTrue(alive(pid))
        # the next runner finishes it, and starts nothing before that, though this check sees nobody
        other = self.add("other", "true\n")
        runner = self.start("run")
        time.sleep(14)
        self.assertTrue(alive(pid))
        self.assertNotIn(f"start {other} ", self.log())
        silent.unlink()
        self.wait_for_log(f"end {other} rc 0", 20)
        self.assertFalse(alive(pid))
        self.assertLess(self.log().index(f"stopped what {name} had left running"), self.log().index(f"start {other} "))
        self.stop(runner)

    def test_a_grace_is_real_time_however_many_processes_a_job_has(self) -> None:
        self.idle_setup(settle=1, kill_after=60, preempt_grace=8)
        ready = self.tmp / "ready"
        name = self.add("many", f"trap '' TERM\nfor i in $(seq 400); do sleep 600 & done\ntouch {ready}\n"
                                "while :; do sleep 1; done\n")
        runner = self.start("run")
        self.wait_until(ready.exists, 20, "the job never started")
        self.set_machine("busy")
        t0 = time.monotonic()
        self.wait_for_log(f"preempted {name}", 60)
        took = time.monotonic() - t0                              # the check within 1 s, 8 s of grace, and the KILL: 10 s
        self.assertGreaterEqual(took, 7.5)                        # (counted in looks at 400 processes, it was 18 s)
        self.assertLess(took, 14)
        self.stop(runner)

    def test_a_job_that_keeps_being_preempted_lets_the_others_go_first(self) -> None:
        # the check takes this job's own load for someone else's, as it may: it can never run through
        chk = self.tmp / "unfair"
        chk.write_text('#!/bin/bash\n[ "$IDLE_QUEUE_JOB" != 10_unfair ] || { echo "busy: its own load"; exit 1; }\n'
                       'echo idle\n')
        chk.chmod(0o755)
        self.idle_setup(open_for=600, settle=1, check=str(chk))
        unfair = self.add("unfair", "sleep 300\n", "--priority", "10")
        other = self.add("other", "echo other-ran\n", "--priority", "90")
        waiter = self.start("wait", unfair)
        time.sleep(1)
        runner = self.start("run")
        self.wait_for_log(f"end {other} rc 0", 40)
        before = self.log().split(f"start {other} ")[0]
        self.assertEqual(before.count(f"preempted {unfair} "), 3)
        out, _ = waiter.communicate(timeout=15)                   # woken once, at the third
        self.assertEqual(waiter.returncode, 5, out)
        self.assertRegex(out, rf"{unfair} has not ended: it was stopped 3 times .*: \d\d:\d\d \(busy: its own load\);")
        self.assertIn(f"idle-queue wait {unfair}", out)
        self.stop(runner)
        self.nq("cancel", unfair, check=False)                    # (unless the stop found it running again)
        # the count starts over when it is queued again
        self.assertEqual(self.add("unfair", "sleep 300\n", "--priority", "10"), unfair)
        self.assertNotIn("preempted", self.nq("status").stdout.split("--- runner.log")[0])

    def test_preemptions_before_the_window_opened_do_not_cost_a_job_its_place(self) -> None:
        def preempted_by_day() -> tuple[str, str]:
            hog, fine = self.add("hog", "true\n", "--priority", "10"), self.add("fine", "true\n", "--priority", "50")
            with (self.q / "runner.log").open("a") as f:
                for at in ("10:00", "12:00", "14:00"):
                    f.write(f"2026-01-01T{at}:00+00:00 preempted {hog} after 0h01m; back in the queue; busy: people\n")
            queued = [ln for ln in self.nq("status").stdout.splitlines() if ln.startswith("queued:")]
            self.assertIn(fine, queued[0])
            self.assertIn("jobs preempted less go first", queued[1])
            return hog, fine

        def order(runner: subprocess.Popen, *names: str) -> list[str]:
            for n in names:
                self.wait_for_log(f"end {n} rc 0", 25)
            self.stop(runner)
            return sorted(names, key=lambda n: self.log().index(f" start {n} "))

        # the window opens while the runner is up: the day's preemptions are forgotten (settle: nothing starts before it)
        self.idle_setup(settle=60)
        now = dt.datetime.now()
        cfg = re.sub(r"NQ_START=.*", f"NQ_START={hms(now + dt.timedelta(seconds=8))}", text(self.cfg))
        self.cfg.write_text(re.sub(r"NQ_STOP=.*", f"NQ_STOP={hms(now + dt.timedelta(seconds=600))}", cfg))
        hog, fine = preempted_by_day()
        runner = self.start("run")
        self.assertEqual(order(runner, hog, fine), [hog, fine])
        self.assertIn("outside the window", self.log())
        self.assertIn("window open; jobs stop at", self.log())
        # a runner that starts again in the same window doesn't open it again: preemptions in it still count
        self.q = self.tmp / "q2"
        self.idle_setup(settle=1, open_for=600)
        runner = self.start("run")
        self.wait_for_log("jobs stop at", 10)
        self.stop(runner)
        hog, fine = preempted_by_day()
        self.assertEqual(order(self.start("run"), hog, fine), [fine, hog])

    def test_status_shows_the_preemptions_and_the_order_and_wait_counts_on_from_them(self) -> None:
        self.idle_setup(settle=1)
        hog, fine = self.add("hog", "true\n", "--priority", "10"), self.add("fine", "true\n", "--priority", "50")

        def preempted(name: str, at: str) -> None:
            with (self.q / "runner.log").open("a") as f:
                f.write(f"2026-01-01T{at}:00+00:00 preempted {name} after 0h01m; back in the queue; busy: GPU at {at}\n")

        preempted(hog, "01:00")
        preempted(hog, "02:00")
        queued = [ln for ln in self.nq("status").stdout.splitlines() if ln.startswith("queued:")]
        self.assertIn(hog, queued[0])                             # twice is not enough to lose its place
        self.assertTrue(queued[0].endswith("[preempted 2 time(s), last at 02:00 (GPU at 02:00)]"), queued[0])
        waiter = self.start("wait", hog)
        time.sleep(2)
        self.assertIsNone(waiter.poll())
        preempted(hog, "03:00")
        out, _ = waiter.communicate(timeout=10)
        self.assertEqual(waiter.returncode, 5, out)
        self.assertIn("stopped 3 times", out)
        self.assertIn("it is still queued, behind the jobs that were preempted less", out)
        queued = [ln for ln in self.nq("status").stdout.splitlines() if ln.startswith("queued:")]
        self.assertIn(fine, queued[0])
        self.assertTrue(queued[1].endswith("last at 03:00 (GPU at 03:00); jobs preempted less go first]"), queued[1])
        waiter = self.start("wait", hog)                          # waiting again is for three more, not over at once
        time.sleep(2)
        preempted(hog, "04:00")
        time.sleep(2)
        self.assertIsNone(waiter.poll())
        self.nq("cancel", hog)
        waiter.wait(timeout=10)

    def test_a_check_that_outlasts_the_job_is_run_again(self) -> None:
        # it starts while the job runs, and says busy because the job is gone by its end
        chk, calls = self.tmp / "slow", self.tmp / "calls"
        chk.write_text(f'#!/bin/bash\necho "job=$IDLE_QUEUE_JOB" >> {calls}\n'
                       '[ -n "$IDLE_QUEUE_JOB" ] || { echo idle; exit 0; }\nsleep 1.5\n'
                       'kill -0 "$IDLE_QUEUE_JOB_PGID" 2>/dev/null || { echo "could not tell"; exit 1; }\necho idle\n')
        chk.chmod(0o755)
        self.idle_setup(open_for=600, settle=30, check=str(chk), extra="NQ_IDLE_TIMEOUT_S=5\n")
        first = self.add("a", "sleep 2\n", "--priority", "10")
        second = self.add("b", "true\n", "--priority", "20")
        runner = self.start("run")
        self.wait_for_log(f"end {second} rc 0", 15)               # busy would have made it wait out the settle
        self.assertIn(f"end {first} rc 0", self.log())
        self.assertNotIn("could not tell", self.log())
        seen = text(calls).split()
        self.assertIn(f"job={first}", seen)
        self.assertEqual(seen[seen.index(f"job={first}") + 1], "job=")
        self.stop(runner)

    def test_settings_changed_while_the_runner_starts_are_loaded(self) -> None:
        self.idle_setup(settle=1, kill_after=4)
        name = self.add("stubborn", "trap '' TERM\nwhile :; do sleep 0.2; done\n")
        runner = self.start("run")
        self.wait_until((self.q / "running" / f"{name}.sh").exists, 15)
        time.sleep(1)
        runner.kill()
        runner.wait()
        runner = self.start("run")                                # it first stops what the killed one left
        self.wait_for_log("still running, but its runner died", 10)
        with self.cfg.open("a") as f:
            f.write("NQ_POLICY='new settings'\n")
        self.wait_for_log("its command or settings changed; the runner restarts to load them", 20)
        self.stop(runner)

    def test_a_job_cancelled_while_it_is_being_preempted_is_not_put_back(self) -> None:
        self.idle_setup(settle=1, kill_after=4, preempt_grace=4)
        name = self.add("stubborn", "trap 'echo got-TERM' TERM\necho up\nwhile :; do sleep 0.2; done\n")
        runner = self.start("run")
        self.wait_until(lambda: "up" in self.job_log(name), 15)
        self.set_machine("busy")
        self.wait_until(lambda: "got-TERM" in self.job_log(name), 10)
        self.nq("cancel", name)
        self.wait_for_log(f"end {name} rc", 10)
        self.assertRegex(self.log(), rf"end {name} rc (124|137) cancelled")    # (as its timeout process gave it)
        self.assertNotIn(f"preempted {name}", self.log())
        self.assertFalse((self.q / "queue" / f"{name}.sh").exists())
        self.stop(runner)

    def test_a_lost_job_that_asks_for_the_status_is_not_marked_lost(self) -> None:
        self.idle_setup(settle=1, extra="NQ_JOB_SCOPE=off\n")
        go, asked = self.tmp / "go", self.tmp / "asked"
        name = self.add("asks", f"until [ -e {go} ]; do sleep 0.1; done\n{NQ} status > {asked}.tmp\n"
                                f"mv {asked}.tmp {asked}\nsleep 300\n")
        runner = self.start("run")
        self.wait_until((self.q / "running" / f"{name}.sh").exists, 15)
        time.sleep(1)
        runner.kill()
        runner.wait()
        go.touch()
        self.wait_until(asked.exists, 10)
        self.assertIn(f"running: {name}", text(asked))
        self.assertNotIn("rc lost", self.log())
        runner = self.start("run")                                # the next runner stops it
        self.wait_for_log(f"end {name} rc lost", 10)
        self.stop(runner)

    def test_without_scopes_only_the_jobs_process_group_is_stopped(self) -> None:
        """Without a scope the job shares the runner's cgroup with whatever else runs there. The runner and a bystander
        get a throwaway scope of their own where there are scopes, so a stop by cgroup could only reach those two."""
        self.idle_setup(settle=1, extra="NQ_JOB_SCOPE=off\n")
        child, bystander = self.tmp / "child.pid", self.tmp / "bystander.pid"
        name = self.add("plain", f"sleep 300 & echo $! > {child}\nsleep 300\n")
        cmd = ["bash", "-c", f'sleep 60 & echo $! > {bystander}; exec "$0" run', str(NQ)]
        if scopes_usable():
            cmd = ["systemd-run", "--user", "--scope", "--quiet", "--collect", "-p", "MemoryMax=1G",
                   f"--unit=nq-unittest-{os.getpid()}-{time.time_ns()}", "--", *cmd]
        runner = subprocess.Popen(cmd, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(runner)
        self.wait_until(lambda: child.exists() and text(child).strip(), 15, "the job never started")
        self.assertEqual(text(self.q / "running" / f"{name}.pid").split()[3], "-")
        self.set_machine("busy")
        self.wait_for_log(f"preempted {name}", 10)
        self.assertFalse(alive(int(text(child))))
        self.assertTrue(alive(int(text(bystander))), "the stop reached a process that is not the job's")
        self.assertIsNone(runner.poll(), "the stop reached the runner")
        self.assertNotIn("no systemd user manager", self.log())   # off by choice: nothing to warn about
        # that cgroup is not the job's alone, so the check is not told to leave it out
        self.assertRegex(text(self.checks), rf"job={name} pgid=\d+ cg=\n")
        self.stop(runner)
        pid = int(text(bystander))                               # only this pid, and only while it is still that sleep
        if alive(pid) and text(Path(f"/proc/{pid}/cmdline")).startswith("sleep\x0060"):
            os.kill(pid, signal.SIGKILL)

    def test_a_preemption_needs_no_write_to_the_queue_directory(self) -> None:
        self.idle_setup(settle=1)
        name = self.add("unwritable", "sleep 300\n")
        runner = self.start("run")
        self.wait_for_log(f"start {name}", 10)
        # where a watcher once left its note: a full disk made that write fail, and the watcher die. A directory there
        # makes the write fail too.
        (self.q / "running" / f"{name}.preempt").mkdir()
        time.sleep(1.5)
        self.set_machine("busy")
        t0 = time.monotonic()
        self.wait_for_log(f"preempted {name}", 10)
        self.assertLess(time.monotonic() - t0, 6)
        self.assertTrue((self.q / "queue" / f"{name}.sh").exists())
        self.stop(runner)

    def test_a_job_that_finishes_as_the_machine_turns_busy_is_not_run_again(self) -> None:
        # The check, called while the job runs, lets the job finish (exit 0) and says busy: a job that finished by
        # itself must be recorded as ended, never put back to run twice. First it finishes while the check still runs;
        # then the moment of its exit sweeps across the runner's stop.
        trials = [(0.05, 0.0)] + [(0.0, ms / 1000) for ms in range(4, 41, 4)]
        for i, (check_sleep, delay) in enumerate(trials):
            with self.subTest(check_sleep=check_sleep, delay=delay):
                shutil.rmtree(self.q, ignore_errors=True)
                d = self.tmp / f"race{i}"
                d.mkdir()
                chk = d / "check"
                chk.write_text("#!/bin/bash\n"
                               'if [ -z "$IDLE_QUEUE_JOB" ]; then echo idle; exit 0; fi\n'
                               f'touch {d}/go; sleep {check_sleep}; echo "busy now"; exit 1\n')
                chk.chmod(0o755)
                self.idle_setup(settle=0, check=str(chk))
                name = self.add(f"work{i}", "#!/usr/bin/env python3\nimport os, signal, sys, time\n"
                                            f"D = {str(d)!r}\n"
                                            "def term(*a):\n    open(D + '/term', 'w').write('x'); os._exit(143)\n"
                                            "signal.signal(signal.SIGTERM, term)\n"
                                            "while not os.path.exists(D + '/go'): time.sleep(0.0002)\n"
                                            f"time.sleep({delay})\n"
                                            "open(D + '/completed', 'a').write('x')\n"
                                            "sys.exit(0)\n")
                runner = self.start("run")
                self.wait_until(lambda: f"end {name}" in self.log() or f"preempted {name}" in self.log(), 20,
                                "the job neither ended nor was preempted")
                self.stop(runner)
                if (d / "completed").exists() and not (d / "term").exists():   # it exited 0 before any stop
                    self.assertNotIn(f"preempted {name}", self.log(), "a job that finished by itself was put back")

    def test_a_preemptions_grace_is_never_longer_than_the_window_ends(self) -> None:
        self.idle_setup(settle=1, kill_after=1, preempt_grace=30)
        ready = self.tmp / "ready"
        name = self.add("stubborn", f"trap '' TERM\ntouch {ready}\nsleep 300\n")
        runner = self.start("run")
        self.wait_until(ready.exists, 15, "the job never started")
        self.set_machine("busy")
        self.wait_for_log(f"preempted {name}", 8)                # the check within 1 s, KILL 1 s after TERM
        self.stop(runner)

    def test_a_job_that_exits_0_when_stopped_counts_as_done_and_the_waiter_is_told(self) -> None:
        self.idle_setup(settle=1, preempt_grace=5)
        ready = self.tmp / "ready"
        name = self.add("saves", f"trap 'echo saved; exit 0' TERM\ntouch {ready}\nwhile :; do sleep 0.2; done\n")
        waiter = self.start("wait", name)
        runner = self.start("run")
        self.wait_until(ready.exists, 15, "the job never started")
        self.set_machine("busy")
        out, _ = waiter.communicate(timeout=30)
        self.assertIn(f"{name} ended rc 0", out)
        self.assertIn("note: it exited 0 while it was being stopped", out)
        self.assertFalse((self.q / "queue" / f"{name}.sh").exists())
        self.stop(runner)

    def test_a_job_past_its_deadline_is_not_preempted(self) -> None:
        self.idle_setup(settle=1, kill_after=30, preempt_grace=1)
        count = self.tmp / "count"
        name = self.add("overrun", f"echo run >> {count}\ntrap 'echo got-TERM' TERM\nwhile :; do sleep 0.2; done\n",
                        "--max-runtime", "3s")
        runner = self.start("run")
        self.wait_for_log(f"start {name}", 10)
        time.sleep(3.6)                       # past its 3 s: timeout sent TERM, and gives it 30 s before KILL
        self.set_machine("busy")
        t0 = time.monotonic()
        self.wait_for_log(f"end {name}", 15)
        self.assertLess(time.monotonic() - t0, 6, "a busy machine should cut the deadline's grace short")
        self.assertRegex(self.log(), rf"end {name} rc (124|137) at-max-runtime")
        self.assertIn("is already stopping at its deadline", self.log())
        self.assertNotIn(f"preempted {name}", self.log())
        self.assertFalse((self.q / "queue" / f"{name}.sh").exists())
        self.assertEqual(text(count).count("run"), 1)
        self.stop(runner)

    def test_writes_that_fail_do_not_end_the_runner(self) -> None:
        """As on a full disk: no log line can be written, and at first no record of the running job either."""
        if os.geteuid() == 0:
            self.skipTest("root can write anything")
        self.idle_setup(settle=1)
        name = self.add("train", "sleep 300\n")
        (self.q / "runner.log").chmod(0o444)                     # every log line fails
        record = self.q / "running" / f"{name}.pid"
        record.mkdir(parents=True)                               # and so does the record of the running job
        job, queued = self.q / "running" / f"{name}.sh", self.q / "queue" / f"{name}.sh"
        runner = self.start("run")
        # the check runs before every try, and has settled after the second: by the fifth the job has been tried
        self.wait_until(lambda: self.checks.exists() and len(text(self.checks).splitlines()) >= 5, 15, "no checks ran")
        self.wait_until(queued.exists, 5, "a job that can't be recorded should go back in the queue")
        self.assertFalse(list((self.q / "logs").glob(f"{name}.*.log")), "it started a job it could not record")
        self.assertIsNone(runner.poll(), "a write that failed ended the runner")
        record.rmdir()
        self.wait_until(lambda: record.is_file() and job.exists(), 15, "with the record writable it should start")
        time.sleep(1)
        self.set_machine("busy")
        self.wait_until(lambda: queued.exists() and not job.exists(), 10, "the job was not stopped and put back")
        self.assertIsNone(runner.poll(), "a log line that can't be written ended the runner")
        self.stop(runner)

    def bounded(self, *args: str, seconds: float = 20) -> subprocess.CompletedProcess:
        """Run a command in its own session with at most 1 GiB of address space per process, 16 MiB of output and
        `seconds` of time, so one that reads or prints without end fails the test and nothing else."""
        def limits() -> None:
            resource.setrlimit(resource.RLIMIT_AS, (1 << 30, 1 << 30))
            resource.setrlimit(resource.RLIMIT_FSIZE, (16 << 20, 16 << 20))

        out, err = self.tmp / "bounded.out", self.tmp / "bounded.err"      # files, so the limit holds for output too
        with out.open("wb") as o, err.open("wb") as e:
            p = subprocess.Popen([str(NQ), *args], env=self.env, stdout=o, stderr=e, start_new_session=True,
                                 preexec_fn=limits)
        try:
            p.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)                     # its own new session: p and what it started
            p.wait()
            self.fail(f"idle-queue {' '.join(args)} did not end within {seconds} s")
        return subprocess.CompletedProcess(args, p.returncode, text(out), text(err))

    def test_a_queue_file_that_is_not_a_plain_small_file_neither_blocks_nor_fills_the_memory(self) -> None:
        def fifo(path: Path) -> None:
            os.mkfifo(path)

        def device(path: Path) -> None:
            path.symlink_to("/dev/zero")

        def huge(path: Path) -> None:                            # 8 GiB without a newline, sparse: no disk is used
            with path.open("wb") as f:
                f.truncate(8 << 30)

        for make in (fifo, device, huge):
            for where in ("hold", "idle", "running/50_gone.pid", "running/50_gone.cg", "running/50_gone.sh"):
                with self.subTest(kind=make.__name__, file=where):
                    shutil.rmtree(self.q, ignore_errors=True)
                    self.idle_setup(open_for=4)
                    for d in ("queue", "running", "done", "logs"):
                        (self.q / d).mkdir(parents=True)
                    (self.q / "running" / "50_gone.sh").write_text("#!/bin/bash\n# owner: x\n")
                    if where.endswith(".cg"):                    # .cg is read when the record names a scope
                        boot = text(Path("/proc/sys/kernel/random/boot_id")).strip()
                        (self.q / "running" / "50_gone.pid").write_text(f"0 0 {boot} idle-queue-job-1-50_gone-1.scope\n")
                    path = self.q / where
                    path.unlink(missing_ok=True)
                    make(path)
                    r = self.bounded("status")
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertIn("queue:", r.stdout)
            for where in ("runner.log", "logs/50_old.2026-01-01_000000.log"):
                if (make, where) == (huge, "runner.log"):
                    continue                                     # only the queue writes it, a line at a time
                with self.subTest(kind=make.__name__, file=where):
                    shutil.rmtree(self.q, ignore_errors=True)
                    self.open_for(4)
                    for d in ("queue", "running", "done", "logs"):
                        (self.q / d).mkdir(parents=True)
                    (self.q / "done" / "50_old.2026-01-01_000000.rc0.sh").write_text("#!/bin/bash\n")
                    make(self.q / where)
                    self.assertEqual(self.bounded("status").returncode, 0)
                    r = self.bounded("wait", "50_old")
                    if where == "runner.log":
                        self.assertEqual(r.returncode, 2)
                        self.assertIn("is not a regular file", r.stderr)
                    else:
                        self.assertEqual(r.returncode, 0, r.stderr)
                        self.assertIn("idle-queue job 50_old ended rc 0", r.stdout)
                        self.assertLess(len(r.stdout), 100_000)
        for make in (fifo, device):
            with self.subTest(kind=make.__name__, file=".lock"):
                shutil.rmtree(self.q, ignore_errors=True)
                self.open_for(4)
                self.q.mkdir()
                make(self.q / ".lock")
                for cmd in ("status", "run"):
                    r = self.bounded(cmd)
                    self.assertEqual(r.returncode, 2)
                    self.assertIn(".lock is not a regular file", r.stderr)

    def test_the_runner_works_on_beside_such_files(self) -> None:
        self.open_for(8)
        (self.q / "logs").mkdir(parents=True)
        (self.q / "hold").symlink_to("/dev/zero")
        os.mkfifo(self.q / "runner.log")                         # nobody reads it: opening it to write would block
        ran, target = self.tmp / "ran", self.tmp / "target"
        target.write_text("mine\n")
        job = self.job("plain", f"echo ran > {ran}\n")
        r = self.bounded("add", str(job), "--owner", "t", "--purpose", "p")
        self.assertEqual(r.returncode, 0, r.stderr)
        (self.q / "running" / "50_plain.pid").symlink_to(target)
        r = self.bounded("run", seconds=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(text(ran), "ran\n")
        self.assertEqual(text(target), "mine\n", "the job's record was written through a link")

    def test_a_job_whose_scope_cannot_be_made_ends_as_not_started(self) -> None:
        fake = self.tmp / "fakebin"
        fake.mkdir()
        (fake / "systemd-run").write_text('#!/bin/bash\ncase "$*" in *--unit=*) echo "Failed to start transient scope '
                                          'unit" >&2; exit 1 ;; esac\nexit 0\n')
        (fake / "systemd-run").chmod(0o755)
        self.env["PATH"] = f"{fake}:{self.env['PATH']}"
        self.open_for(8)
        ran = self.tmp / "ran"
        name = self.add("unlucky", f"touch {ran}\n")
        self.run_window()
        if not Path("/sys/fs/cgroup/cgroup.controllers").exists():
            self.skipTest("no cgroup v2, so no scopes are tried")
        self.assertIn(f"end {name} rc 1 not-started", self.log())
        self.assertFalse(ran.exists())
        out = self.nq("wait", name).stdout
        self.assertIn("it never started: its systemd scope could not be made", out)
        self.assertIn("Failed to start transient scope unit", out)

    def test_a_flapping_check_is_logged_at_most_once_per_interval(self) -> None:
        flip = self.tmp / "flip"
        chk = self.tmp / "flapping"
        chk.write_text(f"#!/bin/bash\nn=$(( $(cat {flip} 2>/dev/null || echo 0) + 1 )); echo $n > {flip}\n"
                       '[ $(( n % 2 )) = 0 ] && { echo quiet; exit 0; }\necho "someone"; exit 1\n')
        chk.chmod(0o755)
        self.idle_setup(settle=60, check=str(chk), log_every=60)
        self.add("waits", "echo never\n")
        runner = self.start("run")
        self.wait_until(lambda: flip.exists() and int(text(flip).strip() or 0) >= 6, 20,  # (read mid-write: empty)
                        "the check did not run 6 times")
        self.stop(runner)
        self.assertEqual(self.log().count("idle check: busy") + self.log().count("idle check: idle"), 1, self.log())
        self.assertEqual(self.log().count("if it stays idle"), 1, self.log())
        self.assertRegex(text(self.q / "idle"), r"unlogged [1-9]")

    def test_install_lists_the_queued_jobs_that_may_now_run_by_day(self) -> None:
        now = dt.datetime.now()
        self.window(hms(now + dt.timedelta(hours=2)), hms(now + dt.timedelta(hours=3)))
        self.add("byday", "true\n")
        self.add("nightly", "true\n", "--night-only")
        stub = self.tmp / "check"
        stub.write_text("#!/bin/sh\necho all quiet\n")
        stub.chmod(0o755)
        out = self.nq("install", "--dir", str(self.q), "--idle-check", str(stub), "--no-enable").stdout
        self.assertIn("1 queued job(s) may now also run outside the window, whenever the machine is idle: 50_byday",
                      out)
        self.assertIn("--night-only", out)
        again = self.nq("install", "--idle-settle", "10m", "--no-enable").stdout   # already set: nothing new to say
        self.assertNotIn("may now also run", again)

    # -- install ---------------------------------------------------------------------------------------------------
    def test_install_writes_settings_units_and_the_command(self) -> None:
        r = self.nq("install", "--start", "00:00", "--stop", "07:50", "--dir", str(self.q), "--policy",
                    "lab research only", "--memory-max", "40G", "--no-enable")
        self.assertIn("not enabled", r.stdout)
        service = text(self.tmp / "units" / "idle-queue.service")
        timer = text(self.tmp / "units" / "idle-queue.timer")
        self.assertIn(f'ExecStart="{self.tmp}/bin/idle-queue" run', service)
        self.assertIn("MemoryMax=40G", service)
        self.assertIn(f"TimeoutStartSec={7 * 3600 + 50 * 60 + 3600 + 900}s", service)  # an hour for a DST night
        self.assertIn(f"TimeoutStopSec={120 + 30}s", service)   # the runner stops its job (120 s grace) before it dies
        self.assertIn("OnStartupSec=2min", timer)
        self.assertIn("OnCalendar=*-*-* 00:00", timer)
        self.assertIn("Persistent=true", timer)
        self.assertTrue(os.access(self.tmp / "bin" / "idle-queue", os.X_OK))
        # a second install without flags keeps the settings, and the installed copy can reinstall itself
        self.env["IDLE_QUEUE_CONFIG"] = str(self.cfg)
        with self.cfg.open("a") as f:
            f.write("NQ_MIN_LEFT_S=1800\nNQ_KILL_AFTER_S=30\nNQ_POLL_S=20\n")
        subprocess.run([str(self.tmp / "bin" / "idle-queue"), "install", "--stop", "06:30", "--no-enable"],
                       env=self.env, check=True, capture_output=True, text=True)
        cfg = subprocess.run(["bash", "-c", '. "$1"; printf "%s|%s|%s|%s" "$NQ_STOP" "$NQ_POLICY" "$NQ_DIR" "$NQ_MEMORY_MAX"',
                              "_", str(self.cfg)], check=True, capture_output=True, text=True).stdout
        self.assertEqual(cfg, f"06:30|lab research only|{self.q}|40G")
        kept = subprocess.run(["bash", "-c", '. "$1"; echo "$NQ_MIN_LEFT_S $NQ_KILL_AFTER_S $NQ_POLL_S"', "_",
                               str(self.cfg)], check=True, capture_output=True, text=True).stdout.split()
        self.assertEqual(kept, ["1800", "30", "20"])
        self.assertEqual(self.nq("install", "--nice", "100", "--no-enable", check=False).returncode, 2)
        self.assertEqual(self.nq("install", "--start", "1:00", "--no-enable", check=False).returncode, 2)

    # -- pausing and memory (2.1.0) ----------------------------------------------------------------------------
    def quick_setup(self, state: str = "idle", seconds: float = 0) -> None:
        """A quick check beside the stub idle check, run every second: it answers as the stub does, from the word in
        self.quick, and logs each call (with the job it was told of) to self.quick_log."""
        self.quick, self.quick_log = self.tmp / "quick", self.tmp / "quick.log"
        self.set_machine(state, self.quick)
        stub = self.tmp / "quick-check"
        stub.write_text("#!/bin/bash\n"
                        f'echo "$(date +%s.%N) job=${{IDLE_QUEUE_JOB:-}}" >> {self.quick_log}\n'
                        f's=$(cat {self.quick})\n'
                        'case $s in\n'
                        '  idle) echo "nobody near"; exit 0 ;;\n'
                        '  stop*) echo "$s"; exit 3 ;;\n'
                        '  *) echo "quick: someone is $s"; exit 1 ;;\n'
                        'esac\n')
        stub.chmod(0o755)
        with self.cfg.open("a") as f:
            f.write(f"NQ_IDLE_QUICK_CHECK={shlex.quote(str(stub))}\nNQ_QUICK_POLL_S=1\n")

    def mem_setup(self, avail_gib: float, keep: str = "1G", default: str = "") -> None:
        """The runner sees to memory, and reads MemAvailable from a file of the test's (a machine with 64 GiB)."""
        self.meminfo = self.tmp / "meminfo"
        self.set_mem(avail_gib)
        with self.cfg.open("a") as f:
            f.write(f"NQ_MEMINFO={self.meminfo}\nNQ_MEM_KEEP={keep}\nNQ_MEM_DEFAULT={default}\nNQ_QUICK_POLL_S=1\n")

    def set_mem(self, avail_gib: float) -> None:
        tmp = self.meminfo.with_suffix(".tmp")
        tmp.write_text(f"MemTotal:       {64 * 1048576} kB\nMemFree:        1024 kB\n"
                       f"MemAvailable:   {int(avail_gib * 1048576)} kB\n")
        tmp.replace(self.meminfo)

    def logged_last(self, needle: str, before: str) -> float:
        """The Unix time of the last runner.log line containing `needle` before the first one containing `before`."""
        at = None
        for line in self.log().splitlines():
            if before in line:
                break
            if needle in line:
                at = dt.datetime.fromisoformat(line.split(" ", 1)[0]).timestamp()
        self.assertIsNotNone(at, f"{needle!r} is not in runner.log before {before!r}:\n{self.log()[-4000:]}")
        return at

    def test_a_busy_machine_pauses_a_job_that_then_goes_on_where_it_was(self) -> None:
        self.idle_setup(settle=1, extra="NQ_RESUME_AFTER_S=2\n")
        count, pidf = self.tmp / "count", self.tmp / "pid"
        # it counts in tenths of a second, and says where it got to: a run that started over would not get to 60
        name = self.add("counter", f"echo $$ > {pidf}\nfor i in $(seq 60); do echo $i > {count}; sleep 0.1; done\n"
                                   f'echo "done at $(cat {count})"\n', pause=True)
        self.assertIn("\n# pause: yes\n", text(self.q / "queue" / f"{name}.sh"))
        waiter = self.start("wait", name)
        runner = self.start("run")
        self.wait_until(lambda: count.exists() and int(text(count).strip() or 0) >= 5, 20, "the job never started")
        self.set_machine("at the robot")
        self.wait_for_log(f"paused {name}: someone is at the robot", 10)
        pid = int(text(pidf))
        timeout_pid = int(text(self.q / "running" / f"{name}.pid").split()[0])
        time.sleep(0.5)
        at = text(count)
        looks = text(self.checks).count(f"job={name} ")
        self.wait_until(lambda: text(self.checks).count(f"job={name} ") >= looks + 3, 15, "the runner stopped looking")
        self.assertEqual(text(count), at, "a paused job went on")
        self.assertEqual(proc_state(pid), "T")
        self.assertNotIn(proc_state(timeout_pid), ("T", "gone", "Z"), "its timeout process was stopped, or ended")
        log = self.log()
        self.assertNotIn(f"end {name}", log)
        self.assertNotIn(f"preempted {name}", log)
        self.assertTrue((self.q / "running" / f"{name}.sh").exists())
        self.assertRegex(text(self.checks), rf"paused=[1-9]\d* .* job={name} ")   # the check is told how long
        status = self.nq("status").stdout
        self.assertRegex(status, rf"running: {name} \(.*\) \[paused since \d\d:\d\d \(someone is at the robot\)\]")
        self.assertIn("; a busy machine pauses it (or stops it and puts it back in the queue", status)
        held = self.nq("hold", "--until", hms(dt.datetime.now() + dt.timedelta(minutes=30)), "--owner", "t",
                       "--reason", "r").stdout
        self.assertIn(f"{name} is paused now, and goes on once the machine is idle", held)
        self.nq("release", "--owner", "t")
        self.set_machine("idle")
        self.wait_for_log(f"resumed {name} after", 15)
        # it went on once the check had passed for 2 s (counted from the first check that passed, in whole seconds)
        waited = self.logged_at(f"resumed {name}") - self.logged_last("idle check: idle", f"resumed {name}")
        self.assertGreaterEqual(waited, 1, self.log())
        out, _ = waiter.communicate(timeout=30)
        self.assertIn(f"{name} ended rc 0 (ok)", out)
        self.assertIn("done at 60", out)
        self.assertRegex(out, r"it was paused \d+s in all while the machine was busy")
        self.assertNotIn("preempted", out)                          # a pause is not a preemption
        self.assertRegex(self.log(), rf"end {name} rc 0 \(paused \d+s")
        self.assertEqual(self.log().count(f"start {name}"), 1)
        self.assertFalse((self.q / "running" / f"{name}.paused").exists())
        self.stop(runner)

    def test_what_runs_of_a_paused_job_is_stopped_again_but_never_its_timeout_process(self) -> None:
        self.idle_setup(settle=1, extra="NQ_RESUME_AFTER_S=1\n")
        pidf = self.tmp / "child.pid"
        name = self.add("kids", f"sleep 300 & echo $! > {pidf}\nwait\n", pause=True)
        runner = self.start("run")
        self.wait_until(lambda: pidf.exists() and text(pidf).strip(), 15, "the job never started")
        child = int(text(pidf))
        self.set_machine("busy")
        self.wait_for_log(f"paused {name}", 10)
        self.wait_until(lambda: proc_state(child) == "T", 5, "its child was not stopped")
        timeout_pid = int(text(self.q / "running" / f"{name}.pid").split()[0])
        mark = next(e.split("=", 1)[1] for e in Path(f"/proc/{child}/environ").read_bytes().decode().split("\0")
                    if e.startswith("IDLE_QUEUE_JOB_MARK="))
        os.kill(child, signal.SIGCONT)                              # (as something else may do)
        # and a process that joins the job while it is paused: it carries the job's mark
        late = subprocess.Popen(["setsid", "sleep", "300"], env={**clean_env(), "IDLE_QUEUE_JOB_MARK": mark})
        self.procs.append(late)
        self.wait_until(lambda: proc_state(child) == "T" and proc_state(late.pid) == "T", 5,
                        "what ran of the paused job was not stopped again")
        for _ in range(3):
            self.assertNotIn(proc_state(timeout_pid), ("T", "gone", "Z"), "its timeout process was stopped")
            time.sleep(1)
        self.set_machine("idle")
        self.wait_for_log(f"resumed {name}", 15)
        self.wait_until(lambda: proc_state(child) not in ("T", "t"), 5, "it was not resumed")
        self.nq("cancel", name)
        self.wait_for_log(f"end {name} rc", 15)
        self.wait_until(lambda: not alive(late.pid), 10, "what joined the job outlived it")
        self.stop(runner)

    def test_a_check_that_exits_3_stops_a_running_or_paused_job_and_puts_it_back(self) -> None:
        for paused_first in (False, True):
            with self.subTest(paused_first=paused_first):
                shutil.rmtree(self.q, ignore_errors=True)
                d = self.tmp / f"case{int(paused_first)}"
                d.mkdir()
                self.idle_setup(settle=1, preempt_grace=8, kill_after=30)
                ready, trapped = d / "ready", d / "trapped"
                name = self.add("held", f"trap 'touch {trapped}; exit 143' TERM\ntouch {ready}\n"
                                        "while :; do sleep 0.1; done\n", pause=True)
                runner = self.start("run")
                self.wait_until(ready.exists, 15, "the job never started")
                if paused_first:
                    self.set_machine("busy")
                    self.wait_for_log(f"paused {name}", 10)
                    time.sleep(1)
                self.set_machine("stop: someone at the console")
                t0 = time.monotonic()
                self.wait_for_log(f"preempted {name}", 15)
                # the check within a second or two; the job ends on its TERM, long before its KILL (8 s)
                self.assertLess(time.monotonic() - t0, 6, "it was not continued after its TERM, so it waited for KILL")
                self.assertTrue(trapped.exists(), "its TERM handler did not run")
                self.assertIn("back in the queue; busy: stop: someone at the console", self.log())
                self.assertTrue((self.q / "queue" / f"{name}.sh").exists())
                self.stop(runner)

    def test_a_paused_job_is_continued_before_it_is_stopped_so_a_childs_term_handler_runs(self) -> None:
        """A script that doesn't catch TERM, running a program that does (to save its state, say). TERMed while it is
        stopped, the script would die at once, and its timeout process with it, while the program is still stopped: the
        kernel then sends the program's process group, orphaned, a HUP, which comes before its TERM."""
        for how, scope in (("stop", "auto"), ("stop", "off"), ("floor", "auto"), ("cancel", "auto")):
            with self.subTest(how=how, scope=scope):
                shutil.rmtree(self.q, ignore_errors=True)
                d = self.tmp / f"{how}-{scope}"
                d.mkdir()
                ready, handled = d / "ready", d / "handled"
                self.idle_setup(settle=0, preempt_grace=8, kill_after=30,
                                extra=f"NQ_RESUME_AFTER_S=60\nNQ_JOB_SCOPE={scope}\n")
                if how == "floor":
                    self.mem_setup(20, keep="2G")
                name = self.add("saver", f"bash -c 'trap \"echo TERM-handler >> {handled}; exit 1\" TERM; touch {ready}; "
                                         "while :; do sleep 0.1; done'\n", pause=True)
                runner = self.start("run")
                self.wait_until(ready.exists, 20, "the job never started")
                self.set_machine("busy")
                self.wait_for_log(f"paused {name}", 10)
                time.sleep(0.5)
                if how == "stop":
                    self.set_machine("stop: someone sat down")
                elif how == "floor":
                    self.set_mem(1)
                else:
                    self.nq("cancel", name)
                self.wait_for_log(f"end {name} rc" if how == "cancel" else f"preempted {name}", 15)
                self.assertEqual(text(handled).split() if handled.exists() else [], ["TERM-handler"])
                self.assertRegex(self.log(), rf"resumed {name} after \S+ paused; "
                                             rf"{'it is being cancelled' if how == 'cancel' else 'to stop it'}")
                self.stop(runner)
                self.set_machine("idle")

    def test_a_job_that_stops_its_own_timeout_process_still_meets_its_deadline_and_its_stop(self) -> None:
        """A job that stops its own process group (kill -STOP 0) stops its timeout process too, which leads that group:
        its deadline must still come, and a stop must not leave the runner waiting for it, checking nothing. Its timeout
        process is looked at every NQ_QUICK_POLL_S, with no quick check or memory floor to look at too, so its deadline
        comes on time, not up to an idle check's NQ_IDLE_POLL_S late."""
        for idle in (True, False):                                  # (the runner watches a job without a check too)
            with self.subTest(idle=idle):
                shutil.rmtree(self.q, ignore_errors=True)
                ready = self.tmp / f"ready{int(idle)}"
                if idle:
                    self.idle_setup(settle=0, kill_after=2, extra="NQ_IDLE_POLL_S=30\nNQ_QUICK_POLL_S=1\n")
                    extra: tuple[str, ...] = ("--max-runtime", "4s")
                else:
                    self.open_for(5, kill_after=2)
                    with self.cfg.open("a") as f:
                        f.write("NQ_IDLE_POLL_S=30\nNQ_QUICK_POLL_S=1\n")
                    extra = ()
                name = self.add("selfstop", f"touch {ready}\nkill -STOP 0\nwhile :; do sleep 0.2; done\n", *extra,
                                pause=True)
                runner = self.start("run")
                self.wait_until(ready.exists, 20, "the job never started")
                self.wait_for_log(f"end {name} rc", 10)                 # (its deadline, 4-5 s from its start)
                self.assertRegex(self.log(), rf"end {name} rc (124|137) at-(max-runtime|window-end)")
                self.stop(runner)
        # stopped again and again, up to the moment it is stopped for good
        shutil.rmtree(self.q, ignore_errors=True)
        ready = self.tmp / "ready-again"
        self.idle_setup(settle=0, preempt_grace=2, kill_after=30)
        name = self.add("stopper", f"( while :; do kill -STOP $PPID; sleep 0.02; done ) &\ntouch {ready}\n"
                                   "while :; do sleep 0.1; done\n", pause=True)
        runner = self.start("run")
        self.wait_until(ready.exists, 20, "the job never started")
        time.sleep(1.5)
        self.set_machine("stop: someone sat down")
        self.wait_for_log(f"preempted {name}", 15)
        self.stop(runner)

    def test_a_job_over_its_mem_is_killed_rather_than_left_to_swap(self) -> None:
        if not scopes_usable():
            self.skipTest("needs systemd user scopes")
        self.open_for(30)
        body = ('cg=$(sed -n "s/^0:://p" /proc/self/cgroup); echo "swap.max=$(cat /sys/fs/cgroup$cg/memory.swap.max)"\n'
                "python3 -I -c 'b = bytearray(192 << 20)\nfor i in range(0, len(b), 4096): b[i] = 1\nprint(\"ali\" + \"ve\")'\n"
                "sleep 1\n")
        name = self.add("over", body, "--mem", "64M", pause=True)
        self.run_window(timeout=60)
        self.assertIn("swap.max=0", self.job_log(name))
        self.assertNotIn("alive", self.job_log(name))               # 192 MiB in 64: killed, not swapped out
        # the service manager says so, and keeps its peak, as its scope is gone moments after such an end
        self.assertRegex(self.log(), rf"end {name} rc \d+ \(peak memory 64 MiB(, anon \d+ MiB)?(, all of its --mem)?; "
                                     r"out of memory: a process of it was killed at its --mem\)")
        out = self.nq("wait", name).stdout
        self.assertIn("it ran out of memory: a process of it went over its --mem (its scope's peak: 64 MiB)", out)
        self.assertNotIn("size its --mem from", out)
        qtag = subprocess.run(["cksum"], input=str(self.q), capture_output=True, text=True).stdout.split()[0]
        self.assertEqual(subprocess.run(["systemctl", "--user", "list-units", "--all", "--no-legend", "--plain",
                                         f"idle-queue-job-{qtag}-{name}-*.scope"], capture_output=True,
                                        text=True).stdout, "", "its failed scope was not reset")

    # A job's TERM handler that logs each TERM it gets ("TERM"), then saves for `save` seconds ("saved"), then exits 1
    SAVER = ("import os, signal, sys, time\nlog, ready, save = sys.argv[1], sys.argv[2], float(sys.argv[3])\n"
             "def h(s, f):\n    open(log, 'a').write('TERM\\n')\n    t = time.time()\n"
             "    while time.time() - t < save: time.sleep(0.05)\n    open(log, 'a').write('saved\\n'); os._exit(1)\n"
             "signal.signal(signal.SIGTERM, h)\nopen(ready, 'w').close()\nwhile True: time.sleep(0.1)\n")

    def saver(self, tag: str, save: float, *extra: str, exec_: bool = False) -> tuple[str, Path, Path]:
        """A job that runs SAVER: under its shell, which dies of its TERM (so the job's script has ended while the
        handler saves), or, with exec_, in its place (the script is still running then)."""
        py, log, ready = self.tmp / f"saver-{tag}.py", self.tmp / f"saved-{tag}", self.tmp / f"ready-{tag}"
        py.write_text(self.SAVER)
        name = self.add(tag, f"{'exec ' if exec_ else ''}python3 -I {py} {log} {ready} {save}\n", *extra, pause=True)
        return name, log, ready

    def test_a_job_at_its_deadline_keeps_its_grace_on_a_busy_machine_and_gets_one_term(self) -> None:
        """At its deadline a job's timeout process TERMs it, and gives it NQ_KILL_AFTER_S: a busy machine (exit 1) takes
        nothing from that, paused or running, so its handler gets to save; someone who needs the machine (exit 3) only
        brings its KILL sooner, the preemption's grace; and no stop sends it a second TERM."""
        for case, exec_ in (("paused", True), ("busy-later", True), ("busy-later", False), ("stop-later", True),
                            ("stop-later", False)):
            with self.subTest(case=case, exec_=exec_):
                shutil.rmtree(self.q, ignore_errors=True)
                self.idle_setup(settle=0, preempt_grace=1, kill_after=30, extra="NQ_RESUME_AFTER_S=60\n")
                name, saved, ready = self.saver(f"dl{case[0]}{int(exec_)}", 20 if case == "stop-later" else 3,
                                                "--max-runtime", "5s", exec_=exec_)
                runner = self.start("run")
                self.wait_until(ready.exists, 20, "the job never started")
                if case == "paused":
                    self.set_machine("busy")
                    self.wait_for_log(f"paused {name}", 10)
                self.wait_until(saved.exists, 15, "its deadline's TERM never came")
                t0 = time.monotonic()
                if case != "paused":
                    self.set_machine("busy" if case == "busy-later" else "stop: someone sat down")
                self.wait_until(lambda: f"end {name} rc" in self.log() or (self.q / "queue" / f"{name}.sh").exists(),
                                30, "it never ended")
                time.sleep(0.5)
                got = text(saved).split()
                self.assertEqual(got.count("TERM"), 1, got)
                log = self.log()
                self.assertEqual(log.count(f"paused {name}:"), int(case == "paused"), log)   # never paused at its end
                # its end is recorded (paused for more than a quarter of its run, it is put back: the machine took its
                # time, not the job)
                ended = rf"end {name} rc \d+ at-max-runtime"
                self.assertRegex(log, rf"preempted {name} after .*; back in the queue; busy: paused |{ended}"
                                 if case == "paused" else ended)
                if case == "stop-later":
                    self.assertLess(time.monotonic() - t0, 8, "someone needs the machine: its KILL should come sooner")
                    self.assertNotIn("saved", got)
                    self.assertIn(f"{name} is already stopping at its deadline; someone needs the machine", self.log())
                else:
                    self.assertEqual(got, ["TERM", "saved"])
                    self.assertNotIn("before KILL", self.log())
                self.stop(runner)

    def test_a_cancel_sends_one_term_whatever_the_machine_says_meanwhile(self) -> None:
        """Cancelling a paused job while the machine stays busy: the job is continued, and gets one TERM (the cancel's,
        with its NQ_KILL_AFTER_S), not another from a preemption, nor one passed on by its timeout process. Someone who
        needs the machine meanwhile only brings its KILL sooner. Nor does a cancel TERM a job whose deadline has TERMed
        it already. And a job cancelled in its first minute gets no advice on its --mem."""
        for case, exec_ in (("busy", True), ("busy", False), ("stop-later", True), ("stop-later", False),
                            ("at-deadline", True)):
            with self.subTest(case=case, exec_=exec_):
                shutil.rmtree(self.q, ignore_errors=True)
                self.idle_setup(settle=0, preempt_grace=1, kill_after=30, extra="NQ_RESUME_AFTER_S=60\n")
                self.quick_setup("idle")
                extra = ("--max-runtime", "4s") if case == "at-deadline" else ()
                name, saved, ready = self.saver(f"c{case[0]}{int(exec_)}", 20 if case == "stop-later" else 3, *extra,
                                                exec_=exec_)
                runner = self.start("run")
                self.wait_until(ready.exists, 20, "the job never started")
                if case == "at-deadline":
                    self.wait_until(saved.exists, 15, "its deadline's TERM never came")
                else:
                    self.set_machine("busy", self.quick)
                    self.wait_for_log(f"paused {name}", 10)
                cancel = self.start("cancel", name)
                if case == "stop-later":
                    self.wait_until(saved.exists, 15, "the cancel's TERM never came")
                    t0 = time.monotonic()
                    self.set_machine("stop: someone sat down", self.quick)
                cancel.communicate(timeout=60)
                self.wait_for_log(f"end {name} rc", 30)
                got = text(saved).split()
                self.assertEqual(got.count("TERM"), 1, got)
                if case == "stop-later":
                    self.assertLess(time.monotonic() - t0, 8, "someone needs the machine: its KILL should come sooner")
                    self.assertIn(f"{name} is already being cancelled; someone needs the machine", self.log())
                else:
                    self.assertEqual(got, ["TERM", "saved"])
                self.assertRegex(self.log(), rf"end {name} rc (124|137) cancelled")
                self.assertEqual(self.log().count(f"paused {name}:"), int(case != "at-deadline"))  # not again once cancelled
                self.assertNotIn("size its --mem", self.nq("wait", name).stdout)
                self.stop(runner)

    # SAVER with the time on each line ("TERM <t>", "saved <t>"); timed() writes it, and gives its command
    TIMED = SAVER.replace("write('TERM\\n')", "write('TERM %.2f\\n' % time.time())").replace(
        "write('saved\\n')", "write('saved %.2f\\n' % time.time())")

    def timed(self, tag: str, save: float) -> tuple[str, Path, Path]:
        py, log, ready = self.tmp / f"timed-{tag}.py", self.tmp / f"saved-{tag}", self.tmp / f"ready-{tag}"
        py.write_text(self.TIMED)
        return f"python3 -I {py} {log} {ready} {save}", log, ready

    @staticmethod
    def events(log: Path) -> list[tuple[str, float]]:
        lines = text(log).splitlines() if log.exists() else []          # (none: it never got a TERM)
        return [(w[0], float(w[1])) for w in (ln.split() for ln in lines) if len(w) == 2]

    def test_a_job_stopped_before_its_deadline_gets_no_term_at_it(self) -> None:
        """A cancel, a preemption or the runner's own TERM stops a job shortly before its deadline. Its handler is still
        saving when the deadline comes, and gets no second TERM then: the runner keeps the deadline, and a stop that
        has begun goes on; the job's timeout process is only a backstop, far past it."""
        for case in ("cancel", "preempt", "runner-term"):
            with self.subTest(case=case):
                shutil.rmtree(self.q, ignore_errors=True)
                self.idle_setup(settle=0, preempt_grace=10, kill_after=30, extra="NQ_RESUME_AFTER_S=60\n")
                cmd, saved, ready = self.timed(f"bd{case[0]}", 5)
                name = self.add(f"bd{case[0]}", f"exec {cmd}\n", "--max-runtime", "4s", pause=True)
                runner = self.start("run")
                self.wait_until(ready.exists, 20, "the job never started")
                time.sleep(0.5)
                if case == "cancel":
                    cancel = self.start("cancel", name)
                elif case == "preempt":
                    self.set_machine("stop: someone sat down")
                else:
                    runner.send_signal(signal.SIGTERM)
                self.wait_until(lambda: "saved" in text(saved) if saved.exists() else False, 20, "it never saved")
                if case == "cancel":
                    self.assertRegex(cancel.communicate(timeout=60)[0], rf"^stopped {name}: it ended rc 124 cancelled")
                    self.wait_for_log(f"end {name} rc 124 cancelled", 10)
                elif case == "preempt":
                    self.wait_for_log(f"preempted {name} after", 10)
                else:
                    runner.wait(timeout=30)
                    self.assertIn(f"end {name} rc lost", self.log())
                got = self.events(saved)
                self.assertEqual([e for e, _ in got], ["TERM", "saved"], got)
                if runner.poll() is None:
                    self.stop(runner)

    def test_an_interrupted_cancel_still_stops_the_job(self) -> None:
        """A cancel only asks the runner (running/<job>.cancel): interrupted before the runner has acted, its request
        stands, and the runner stops the job at its next look, paused as it is, with one TERM, and records it cancelled."""
        self.idle_setup(settle=0, preempt_grace=1, kill_after=30,
                        extra="NQ_RESUME_AFTER_S=60\nNQ_IDLE_POLL_S=4\nNQ_QUICK_POLL_S=4\n")
        cmd, saved, ready = self.timed("ic", 3)
        name = self.add("ic", f"exec {cmd}\n", pause=True)
        runner = self.start("run")
        self.wait_until(ready.exists, 20, "the job never started")
        self.set_machine("busy")
        self.wait_for_log(f"paused {name}", 15)
        cancel = subprocess.Popen([str(NQ), "cancel", name], env=self.env, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, start_new_session=True)
        self.wait_for_log(f"cancel {name}: stopping it", 10)
        os.killpg(cancel.pid, signal.SIGINT)                   # Ctrl-C, before the runner's next look
        cancel.communicate(timeout=10)
        self.assertNotEqual(cancel.returncode, 0)
        self.assertTrue((self.q / "running" / f"{name}.cancel").exists())
        self.wait_for_log(f"end {name} rc", 20)
        self.assertEqual([e for e, _ in self.events(saved)], ["TERM", "saved"])
        log = self.log()
        self.assertIn(f"resumed {name} after", log)
        self.assertRegex(log, rf"end {name} rc 124 cancelled")
        self.assertFalse((self.q / "running" / f"{name}.cancel").exists())
        self.stop(runner)

    def test_a_job_and_what_it_started_elsewhere_get_their_term_at_its_deadline(self) -> None:
        """At its deadline the runner TERMs every process of the job, a child in a session of its own too (it is not in
        the job's process group), at once and once, whether or not someone needs the machine during its grace; the
        job's script, which traps TERM and waits for it, gets one as well."""
        scopes = ["off"] + (["auto"] if scopes_usable() else [])
        for scope in scopes:
            for with3 in (False, True):
                with self.subTest(scope=scope, with3=with3):
                    shutil.rmtree(self.q, ignore_errors=True)
                    self.idle_setup(settle=0, preempt_grace=6, kill_after=20,
                                    extra=f"NQ_RESUME_AFTER_S=60\nNQ_JOB_SCOPE={scope}\n")
                    cmd, saved, ready = self.timed(f"ss{scope[0]}{int(with3)}", 3)
                    st = self.tmp / f"st-{scope}-{int(with3)}"
                    name = self.add(f"ss{scope[0]}{int(with3)}",
                                    f"trap 'echo TERM >> {st}' TERM\nsetsid {cmd} &\nc=$!\n"
                                    "while kill -0 $c 2>/dev/null; do wait $c; done\n", "--max-runtime", "4s", pause=True)
                    runner = self.start("run")
                    self.wait_until(ready.exists, 20, "the job never started")
                    deadline = int(text(self.q / "running" / f"{name}.stop").split()[0])
                    if with3:
                        while time.time() < deadline + 1.5:
                            time.sleep(0.05)
                        self.set_machine("stop: someone sat down")
                    self.wait_for_log(f"end {name} rc", 30)
                    got = self.events(saved)
                    self.assertEqual([e for e, _ in got], ["TERM", "saved"], got)
                    self.assertLess(got[0][1] - deadline, 1.5, "its TERM came late")
                    self.assertGreaterEqual(got[0][1] - deadline, -0.1, "its TERM came early")
                    self.assertEqual(text(st).split(), ["TERM"])
                    self.assertRegex(self.log(), rf"end {name} rc 124 at-max-runtime")
                    self.stop(runner)

    def test_a_paused_jobs_children_in_groups_of_their_own_get_their_term_at_its_deadline(self) -> None:
        """A paused job at its deadline is continued, then TERMed, every process of it: a child in a process group of its
        own (setpgid) gets its TERM and saves, though its parent, a shell with no trap, dies of its own TERM; and so does
        the child of a `timeout` in the job (which makes a group of its own and passes a TERM on to it)."""
        for inner in ("setpgid", "timeout"):
            with self.subTest(inner=inner):
                shutil.rmtree(self.q, ignore_errors=True)
                self.idle_setup(settle=0, preempt_grace=6, kill_after=20, extra="NQ_RESUME_AFTER_S=60\n")
                cmd, saved, ready = self.timed(f"pg{inner[0]}", 2)
                if inner == "setpgid":
                    argv = json.dumps(cmd.split())                  # (double quotes, inside the shell's single ones)
                    body = f"python3 -I -c 'import os; os.setpgid(0, 0); os.execvp(\"python3\", {argv})' &\nwait\n"
                else:
                    body = f"timeout 1000 {cmd}\n"
                name = self.add(f"pg{inner[0]}", body, "--max-runtime", "4s", pause=True)
                runner = self.start("run")
                self.wait_until(ready.exists, 20, "the job never started")
                self.set_machine("busy")
                self.wait_for_log(f"paused {name}", 10)
                self.wait_until(lambda: f"end {name} rc" in self.log() or f"preempted {name}" in self.log(), 30,
                                "it never ended")
                time.sleep(0.5)
                got = [e for e, _ in self.events(saved)]
                self.assertIn("saved", got, got)
                # one TERM from the runner; a `timeout` of the job's own passes the one it gets on, which can be a
                # second (see SKILL.md)
                self.assertIn(got.count("TERM"), (1,) if inner == "setpgid" else (1, 2), got)
                self.assertIn(f"resumed {name} after", self.log())
                self.stop(runner)

    def test_a_cancel_that_comes_while_a_check_runs_is_acted_on_before_its_verdict(self) -> None:
        """A cancel that lands while the runner's look waits for a slow idle check: once the check is done the runner
        reads the request again, before it acts on the verdict. A busy machine then pauses nothing, someone who needs it
        only brings the KILL sooner; one TERM, and the job ends cancelled."""
        for verdict in ("slowbusy", "slowstop"):
            with self.subTest(verdict=verdict):
                shutil.rmtree(self.q, ignore_errors=True)
                self.idle_setup(settle=0, preempt_grace=10, kill_after=30,
                                extra="NQ_RESUME_AFTER_S=60\nNQ_IDLE_TIMEOUT_S=10\n")
                stub = self.tmp / "idle-check"
                stub.write_text(text(stub).replace("  stop*)", '  slowstop) sleep 2.5; echo "stop: slow"; exit 3 ;;\n'
                                                   '  slowbusy) sleep 2.5; echo "slow"; exit 1 ;;\n  stop*)'))
                cmd, saved, ready = self.timed(f"sc{verdict[4]}", 3)
                name = self.add(f"sc{verdict[4]}", f"exec {cmd}\n", pause=True)
                runner = self.start("run")
                self.wait_until(ready.exists, 20, "the job never started")
                n0 = len(text(self.checks).splitlines())
                self.set_machine(verdict)
                self.wait_until(lambda: len(text(self.checks).splitlines()) > n0, 10, "no check began")
                time.sleep(0.5)
                out = self.start("cancel", name).communicate(timeout=60)[0]
                self.assertRegex(out, rf"^stopped {name}: it ended rc 124 cancelled")
                self.assertEqual([e for e, _ in self.events(saved)], ["TERM", "saved"])
                log = self.log()
                self.assertNotIn(f"paused {name}", log)
                self.assertNotIn(f"preempted {name}", log)
                if verdict == "slowstop":
                    self.assertIn(f"{name} is already being cancelled; someone needs the machine", log)
                self.stop(runner)

    def test_two_cancels_at_once_ask_once(self) -> None:
        """Two cancels of a job at once: one asks, the other finds the request and waits with it; one TERM."""
        self.idle_setup(settle=0, preempt_grace=10, kill_after=30, extra="NQ_RESUME_AFTER_S=60\n")
        cmd, saved, ready = self.timed("tc", 3)
        name = self.add("tc", f"exec {cmd}\n", pause=True)
        runner = self.start("run")
        self.wait_until(ready.exists, 20, "the job never started")
        cancels = [self.start("cancel", name) for _ in range(2)]
        outs = [c.communicate(timeout=60)[0] for c in cancels]
        for c, out in zip(cancels, outs):
            self.assertEqual(c.returncode, 0, out)
            self.assertRegex(out, rf"^stopped {name}: it ended rc 124 cancelled")
        self.assertEqual([e for e, _ in self.events(saved)], ["TERM", "saved"])
        self.assertEqual(self.log().count(f"cancel {name}: stopping it"), 1)
        self.stop(runner)

    def test_a_runner_killed_during_a_stop_leaves_the_rest_of_it_to_the_next(self) -> None:
        """The runner is killed outright while its job saves after a cancel's TERM: the next runner finishes that stop
        (running/<job>.stop says when it began and when its KILL is due), with no second TERM, and records it lost."""
        self.idle_setup(settle=0, preempt_grace=10, kill_after=30, extra="NQ_RESUME_AFTER_S=60\n")
        cmd, saved, ready = self.timed("rk", 4)
        name = self.add("rk", f"exec {cmd}\n", pause=True)
        runner = self.start("run")
        self.wait_until(ready.exists, 20, "the job never started")
        cancel = self.start("cancel", name)
        self.wait_until(lambda: saved.exists() and "TERM" in text(saved), 15, "the cancel's TERM never came")
        runner.kill()
        runner.wait(timeout=10)
        self.assertRegex(text(self.q / "running" / f"{name}.stop"), r"^\d+ \d+ cancel termed \d+[.]\d+\n$")
        runner = self.start("run")
        self.wait_for_log(f"end {name} rc lost", 20)
        cancel.communicate(timeout=60)
        self.assertEqual([e for e, _ in self.events(saved)], ["TERM", "saved"])
        self.stop(runner)

    def test_a_cancel_left_from_an_earlier_run_does_not_cancel_the_next(self) -> None:
        # (a cancel that came just as a job ended, after the runner had cleared its request)
        self.open_for(6)
        (self.q / "running").mkdir(parents=True, exist_ok=True)
        name = self.add("again", "echo ran\n")
        (self.q / "running" / f"{name}.cancel").touch()
        self.run_window()
        self.assertRegex(self.log(), rf"end {name} rc 0(?! cancelled)")
        self.assertIn("ran", self.job_log(name))

    def test_a_job_stopped_at_its_deadline_or_cancelled_ends_as_its_timeout_would_have_ended_it(self) -> None:
        """Once its deadline or a cancel has TERMed a job whose script still ran, its end is the stop's, as a timeout
        process at its deadline gave it before 2.1.0 (rc 124; 137 after its KILL), whatever the script then exits with:
        one that exits 0 on TERM is not recorded as done. Paused for over a quarter of its run, it goes back in the
        queue all the same."""
        for case in ("deadline", "cancel", "paused"):
            with self.subTest(case=case):
                shutil.rmtree(self.q, ignore_errors=True)
                self.idle_setup(settle=0, preempt_grace=4, kill_after=6, extra="NQ_RESUME_AFTER_S=60\n")
                ready, once = self.tmp / f"ready-z{case[0]}", self.tmp / f"once-z{case[0]}"
                body = (f"[ -e {once} ] && exit 0\n: > {once}\n"         # (run again once put back, it ends at once)
                        f"trap 'exit 0' TERM\n: > {ready}\nsleep 300 & wait\n")
                name = self.add(f"z{case[0]}", body, *(() if case == "cancel" else ("--max-runtime", "4s")), pause=True)
                runner = self.start("run")
                self.wait_until(ready.exists, 20, "the job never started")
                if case == "paused":
                    self.set_machine("busy")
                    self.wait_for_log(f"preempted {name} after", 20)
                    self.assertIn("so the deadline doesn't count against it", self.log())
                    self.set_machine("idle")
                    self.wait_for_log(f"end {name} rc 0", 30)            # (its second run)
                else:
                    mark = "cancelled" if case == "cancel" else "at-max-runtime"
                    if case == "cancel":
                        out = self.start("cancel", name).communicate(timeout=60)[0]
                        self.assertRegex(out, rf"^stopped {name}: it ended rc 124 cancelled")
                    self.wait_for_log(f"end {name} rc 124 {mark}", 20)
                    self.assertTrue(list((self.q / "done").glob(f"{name}.*.rc124-{mark}.sh")))
                    self.assertRegex(self.nq("wait", name).stdout,
                                     rf"ended rc 124 \((cancelled|stopped at its max runtime) ")
                self.stop(runner)

    # a job that takes its TERMs and runs on, writing the time of each to the file it is given
    STUBBORN = ("import signal, sys, time\nlog = sys.argv[1]\n"
                "signal.signal(signal.SIGTERM, lambda s, f: open(log, 'a').write('TERM %.2f\\n' % time.time()))\n"
                "open(sys.argv[2], 'w').close()\nwhile True: time.sleep(0.1)\n")

    def stubborn(self, tag: str, *extra: str) -> tuple[str, Path, Path]:
        py, log, ready = self.tmp / f"stubborn-{tag}.py", self.tmp / f"terms-{tag}", self.tmp / f"ready-{tag}"
        py.write_text(self.STUBBORN)
        return self.add(tag, f"exec python3 -I {py} {log} {ready}\n", *extra, pause=True), log, ready

    def slow_check(self, seconds: int) -> None:
        stub = self.tmp / "idle-check"
        stub.write_text(text(stub).replace("  idle)", f'  slowidle) sleep {seconds}; echo "slow"; exit 0 ;;\n  idle)'))

    def test_a_slow_check_holds_up_neither_the_deadline_nor_the_kill(self) -> None:
        """A check that takes long (30 s here, within its timeout) delays nothing that falls due meanwhile: the job's
        TERM comes at its deadline, its KILL NQ_KILL_AFTER_S later, and its end is logged then, the check being
        dropped (its result would not count). The job's timeout process, a backstop 60 s further on, plays no part."""
        self.idle_setup(settle=0, preempt_grace=3, kill_after=3, extra="NQ_RESUME_AFTER_S=60\nNQ_IDLE_TIMEOUT_S=40\n")
        self.slow_check(30)
        name, terms, ready = self.stubborn("sk", "--max-runtime", "4s")
        runner = self.start("run")
        self.wait_until(ready.exists, 20, "the job never started")
        deadline = int(text(self.q / "running" / f"{name}.stop").split()[0])
        n0 = len(text(self.checks).splitlines())
        self.set_machine("slowidle")
        self.wait_until(lambda: len(text(self.checks).splitlines()) > n0, 10, "no check began")
        self.assertLess(time.time(), deadline - 0.5, "the check began too late to hold anything up")
        self.wait_for_log(f"end {name} rc", 15)
        got = self.events(terms)
        self.assertEqual([e for e, _ in got], ["TERM"], got)
        self.assertLess(got[0][1] - deadline, 1.0, "its TERM waited for the check")
        self.assertLess(time.time() - deadline, 3 + 2.0, "its KILL, or its end, waited for the check")
        self.assertIn(f"end {name} rc 137 at-max-runtime", self.log())
        self.stop(runner)

    def test_a_cancel_is_answered_while_a_long_check_runs(self) -> None:
        """A cancel that comes while the runner waits for a check that takes longer than a cancel waits for an answer
        (NQ_QUICK_POLL_S + 10 s) is answered at once: the job gets its TERM, and the cancel says how it ended."""
        self.idle_setup(settle=0, preempt_grace=4, kill_after=10,
                        extra="NQ_RESUME_AFTER_S=60\nNQ_IDLE_TIMEOUT_S=30\nNQ_QUICK_POLL_S=1\n")
        self.slow_check(20)
        cmd, saved, ready = self.timed("lc", 1)
        name = self.add("lc", f"exec {cmd}\n", pause=True)
        runner = self.start("run")
        self.wait_until(ready.exists, 20, "the job never started")
        n0 = len(text(self.checks).splitlines())
        self.set_machine("slowidle")
        self.wait_until(lambda: len(text(self.checks).splitlines()) > n0, 10, "no check began")
        time.sleep(0.5)
        t0 = time.monotonic()
        c = self.nq("cancel", name, check=False)
        self.assertEqual(c.returncode, 0, c.stdout + c.stderr)
        self.assertRegex(c.stdout, rf"^stopped {name}: it ended rc 124 cancelled")
        self.assertLess(time.monotonic() - t0, 6)
        self.assertEqual([e for e, _ in self.events(saved)], ["TERM", "saved"])
        self.stop(runner)

    def test_a_stop_result_late_in_a_grace_still_brings_the_kill_sooner(self) -> None:
        """While a job stops, its checks go on until its KILL: a 3 in the last seconds of a long grace (here within
        NQ_IDLE_TIMEOUT_S + 2 s of it, when a check begun then could still run at the KILL) brings the KILL sooner,
        from the quick check or from the idle check. A check that runs at the KILL holds up nothing (see
        test_a_slow_check_holds_up_neither_the_deadline_nor_the_kill)."""
        for which in ("quick", "idle"):
            with self.subTest(check=which):
                shutil.rmtree(self.q, ignore_errors=True)
                self.idle_setup(settle=0, preempt_grace=1, kill_after=20,
                                extra="NQ_RESUME_AFTER_S=60\nNQ_IDLE_TIMEOUT_S=10\n")
                self.quick_setup("idle")
                name, terms, ready = self.stubborn(f"l{which[0]}", "--max-runtime", "3s")
                runner = self.start("run")
                self.wait_until(ready.exists, 20, "the job never started")
                deadline = int(text(self.q / "running" / f"{name}.stop").split()[0])
                while time.time() < deadline + 10:
                    time.sleep(0.1)
                self.set_machine("stop: sat down", self.quick if which == "quick" else None)
                self.wait_for_log(f"end {name} rc 137 at-max-runtime", 20)
                self.assertLess(time.time() - deadline, 15, "the 3 didn't bring its KILL sooner (due at +20 s)")
                self.assertIn(f"{name} is already stopping at its deadline; someone needs the machine", self.log())
                self.assertEqual(text(terms).count("TERM"), 1)
                self.stop(runner)

    def test_a_cancel_waits_for_a_runner_that_is_stalled_and_its_request_stands(self) -> None:
        """A runner that has stopped answering (stopped here, as if before it wrote the job's .stop) is still the one
        that holds the lock, as $Q/.runner says: a cancel doesn't stop the job behind its back, nor say it can't be
        verified. It says the runner hasn't answered, and leaves its request, which the runner acts on once it goes on."""
        self.idle_setup(settle=0, preempt_grace=4, kill_after=10, extra="NQ_RESUME_AFTER_S=60\nNQ_QUICK_POLL_S=1\n")
        cmd, saved, ready = self.timed("sl", 1)
        name = self.add("sl", f"exec {cmd}\n", pause=True)
        runner = self.start("run")
        self.wait_until(ready.exists, 20, "the job never started")
        self.assertEqual(text(self.q / ".runner").split()[0], str(runner.pid))
        os.kill(runner.pid, signal.SIGSTOP)
        try:
            (self.q / "running" / f"{name}.stop").unlink()
            c = self.nq("cancel", name, check=False)
        finally:
            os.kill(runner.pid, signal.SIGCONT)
        self.assertEqual(c.returncode, 1, c.stdout + c.stderr)
        self.assertRegex(c.stderr, rf"the runner \(pid {runner.pid}\) has not answered: .* The request stands")
        self.assertFalse(saved.exists(), "the cancel signalled the job itself")
        self.wait_for_log(f"end {name} rc 124 cancelled", 20)
        self.assertEqual([e for e, _ in self.events(saved)], ["TERM", "saved"])
        self.stop(runner)
        self.assertFalse((self.q / ".runner").exists())

    def test_a_cancel_stops_the_job_itself_under_a_runner_from_before_2_1(self) -> None:
        """A runner from before 2.1.0 doesn't answer a cancel's request, and names itself nowhere: when the lock's holder
        is not the runner $Q/.runner names (none, or one that has ended), the cancel stops the job itself, as that runner
        expects, and leaves no running/<job>.stop behind (that runner would not clear it)."""
        def start_time(pid: int) -> str:
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        for record in ("none", "ended"):
            with self.subTest(record=record):
                shutil.rmtree(self.q, ignore_errors=True)
                self.open_for(300, kill_after=6)
                (self.q / "running").mkdir(parents=True)
                cmd, saved, ready = self.timed(f"o{record[0]}", 1)
                job = subprocess.Popen(["timeout", "1000", *cmd.split()], start_new_session=True)
                self.procs.append(job)
                self.wait_until(ready.exists, 10, "the job never started")
                (self.q / "running" / "50_old.sh").write_text("true\n")
                (self.q / "running" / "50_old.pid").write_text(f"{job.pid} {start_time(job.pid)} {boot} - -\n")
                if record == "ended":
                    (self.q / ".runner").write_text(f"{job.pid} 1 {boot} 2.1.0\n")    # (that pid, but not that process)
                holder = subprocess.Popen(["flock", str(self.q / ".lock"), "sleep", "60"])
                self.procs.append(holder)
                self.wait_until(lambda: subprocess.run(["flock", "-n", str(self.q / ".lock"), "true"]).returncode != 0,
                                10, "the lock was never taken")
                c = self.nq("cancel", "50_old", check=False)
                holder.kill()
                holder.wait()
                self.assertEqual(c.returncode, 0, c.stdout + c.stderr)
                self.assertIn("stopped 50_old; the runner logs its end", c.stdout)
                self.assertEqual([e for e, _ in self.events(saved)], ["TERM", "saved"])
                self.assertFalse((self.q / "running" / "50_old.stop").exists())
                job.wait(timeout=10)

    def fake(self, name: str, script: str) -> None:
        """An executable `name` in front of the others on the PATH that the queue's commands get."""
        d = self.tmp / "fakes"
        d.mkdir(exist_ok=True)
        (d / name).write_text(script)
        (d / name).chmod(0o755)
        if not self.env["PATH"].startswith(f"{d}:"):
            self.env["PATH"] = f"{d}:{self.env['PATH']}"

    @staticmethod
    def thaw(cg: Path) -> None:
        """(cleanup) Let go of a job a failed test left held still, and end what is left of it: the test's own."""
        try:
            (cg / "cgroup.freeze").write_text("0")
            pids = [int(x) for x in (cg / "cgroup.procs").read_text().split()]
        except (OSError, ValueError):
            return
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def test_a_job_its_runner_left_held_still_is_let_go_by_whoever_takes_its_stop_over(self) -> None:
        """A runner killed outright just after it recorded a stop's TERMs as sent ("termed"), its job still held still
        (its scope frozen, the TERMs waiting, its timeout process too): the next runner, `status` or a `cancel` thaws it
        as it takes the stop over, and the job takes its one TERM and saves, long before its KILL. (An `mv` in front of
        the runner kills it at that moment.)"""
        if not scopes_usable():
            self.skipTest("needs systemd user scopes")
        real_mv = shutil.which("mv", path=self.env["PATH"])
        for who in ("runner", "status", "cancel"):
            with self.subTest(who=who):
                shutil.rmtree(self.q, ignore_errors=True)
                self.idle_setup(settle=0, preempt_grace=4, kill_after=30, extra="NQ_RESUME_AFTER_S=60\n")
                once = self.tmp / f"killed-{who}"
                self.fake("mv", f'#!/bin/bash\n{real_mv} "$@" || exit\n'
                                f'case ${{@: -1}} in *.stop) if [ ! -e {once} ] && grep -q " termed " "${{@: -1}}"; then '
                                f': > {once}; kill -KILL $PPID; fi ;; esac\n')
                cmd, saved, ready = self.timed(f"h{who[0]}", 2)
                name = self.add(f"h{who[0]}", f"exec {cmd}\n", "--max-runtime", "3s", pause=True)
                runner = self.start("run")
                self.wait_until(ready.exists, 20, "the job never started")
                cg = Path("/sys/fs/cgroup" + text(self.q / "running" / f"{name}.cg").strip())
                self.addCleanup(self.thaw, cg)
                runner.wait(timeout=20)                     # (killed at its deadline, as it was to let go of the job)
                self.assertEqual(runner.returncode, -signal.SIGKILL)
                self.assertRegex(text(self.q / "running" / f"{name}.stop"), r" deadline termed ")
                self.assertEqual(text(cg / "cgroup.freeze").strip(), "1")
                time.sleep(1)
                self.assertFalse(saved.exists(), "it took its TERM while it was held")
                t0 = time.time()
                if who == "runner":
                    runner = self.start("run")
                    self.wait_for_log(f"end {name} rc lost", 20)
                    self.stop(runner)
                elif who == "status":
                    self.nq("status")
                    self.wait_until(lambda: "saved" in text(saved), 10, "it never saved")
                    runner = self.start("run")
                    self.wait_for_log(f"end {name} rc lost", 20)
                    self.stop(runner)
                else:
                    c = self.nq("cancel", name)
                    self.assertIn(f"stopped {name}; its runner had died, so it is recorded as lost", c.stdout)
                self.assertEqual([e for e, _ in self.events(saved)], ["TERM", "saved"])
                self.assertLess(self.events(saved)[1][1] - t0, 10, "it was KILLed, not let go")
                self.assertIn(f"letting go of {name}: it was left held still", self.log())

    def test_a_ctrl_c_on_a_cancel_that_stops_the_job_itself_waits_until_it_has_let_go(self) -> None:
        """A cancel that stops a job itself (here one whose runner died) holds it still while it sends the TERMs. A
        Ctrl-C then (to the cancel's process group, as from its terminal: a `grep` in front of the cancel sends it, as
        the cancel waits for the scope to freeze) ends the cancel only once the TERMs are out, on record, and the job is
        let go: it takes its TERM and saves."""
        if not scopes_usable():
            self.skipTest("needs systemd user scopes")
        real_grep = shutil.which("grep", path=self.env["PATH"])
        self.idle_setup(settle=0, preempt_grace=4, kill_after=30, extra="NQ_RESUME_AFTER_S=60\n")
        cmd, saved, ready = self.timed("ci", 2)
        name = self.add("ci", f"exec {cmd}\n", pause=True)
        runner = self.start("run")
        self.wait_until(ready.exists, 20, "the job never started")
        cg = Path("/sys/fs/cgroup" + text(self.q / "running" / f"{name}.cg").strip())
        self.addCleanup(self.thaw, cg)
        runner.kill()
        runner.wait(timeout=10)
        once = self.tmp / "interrupted"
        self.fake("grep", f'#!/bin/bash\ncase "$*" in "-qsx frozen 1 "*) if [ ! -e {once} ]; then : > {once}; '
                          f'kill -INT -- -$PPID; fi ;; esac\nexec {real_grep} "$@"\n')
        c = subprocess.run([str(NQ), "cancel", name], env=self.env, capture_output=True, text=True, timeout=60,
                           start_new_session=True)               # (its own process group, which the Ctrl-C reaches)
        self.assertTrue(once.exists(), "the cancel never held the job still")
        self.assertEqual(c.returncode, 130, c.stdout + c.stderr)
        self.assertEqual(text(cg / "cgroup.freeze").strip(), "0", "the cancel left the job held still")
        self.assertRegex(text(self.q / "running" / f"{name}.stop"), r" cancel termed ")
        self.wait_until(lambda: "saved" in text(saved), 10, "it never saved")
        self.assertEqual([e for e, _ in self.events(saved)], ["TERM", "saved"])
        runner = self.start("run")
        self.wait_for_log(f"end {name} rc lost", 20)
        self.stop(runner)

    def test_a_runner_keeps_its_record_and_a_cancel_gives_it_a_look_when_the_record_is_gone(self) -> None:
        """$Q/.runner gone while a runner from 2.1.0 on runs a job (a write that failed, say): the runner writes it
        again at its next look, and a cancel that finds it gone gives the lock's holder that look, and 2 s, before it
        takes it for a runner from before 2.1.0: the runner stops the job, with one TERM."""
        self.idle_setup(settle=0, preempt_grace=4, kill_after=10, extra="NQ_RESUME_AFTER_S=60\nNQ_QUICK_POLL_S=2\n")
        cmd, saved, ready = self.timed("rr", 2)
        name = self.add("rr", f"exec {cmd}\n", pause=True)
        runner = self.start("run")
        self.wait_until(ready.exists, 20, "the job never started")
        rec = self.q / ".runner"
        self.assertEqual(text(rec).split()[0], str(runner.pid))
        rec.unlink()
        self.wait_until(lambda: rec.exists() and text(rec).split()[0] == str(runner.pid), 5,
                        "the runner never wrote its record again")
        rec.unlink()
        c = self.nq("cancel", name, check=False)
        self.assertEqual(c.returncode, 0, c.stdout + c.stderr)
        self.assertIn(f"stopped {name}: it ended rc 124 cancelled", c.stdout)
        self.assertEqual([e for e, _ in self.events(saved)], ["TERM", "saved"])
        self.stop(runner)

    def test_a_stop_file_left_from_an_earlier_run_is_gone_before_the_next_starts(self) -> None:
        """running/<job>.stop left from an earlier run of that name (by a cancel beside a runner from before 2.1.0, or
        a runner that died) is removed before the job is moved into running/ again, so nothing that looks between that
        and the job's start finds a stop that isn't this run's (here an nvidia-smi in front, which the runner asks
        just before the start)."""
        self.open_for(6)
        (self.q / "running").mkdir(parents=True, exist_ok=True)
        name = self.add("again", "echo ran\n")
        (self.q / "running" / f"{name}.stop").write_text("1 2 cancel termed 1.2\n")
        seen = self.tmp / "seen"
        self.fake("nvidia-smi", f'#!/bin/sh\nls {self.q / "running"} > {seen}\necho "1 MiB, 2 MiB"\n')
        self.run_window()
        self.assertIn(f"{name}.sh", text(seen))
        self.assertNotIn(f"{name}.stop", text(seen))
        self.assertRegex(self.log(), rf"end {name} rc 0")

    def test_file_cache_at_its_mem_is_not_taken_for_running_out_of_it(self) -> None:
        """A job that reads more than its --mem of files fills its scope with file cache, which memory.peak counts and
        the kernel frees under the cap: its own (anon) memory sizes it, and it didn't run out of memory."""
        if not scopes_usable():
            self.skipTest("needs systemd user scopes")
        # on a disk (not a tmpfs, whose pages aren't file cache), written out, so the job's reading caches it
        fd, path = tempfile.mkstemp(prefix="iq-test-cache-", dir="/var/tmp")
        self.addCleanup(os.unlink, path)
        with os.fdopen(fd, "wb") as f:
            for _ in range(96):
                f.write(b"\0" * (1 << 20))
            f.flush()
            os.fsync(f.fileno())
        self.open_for(8)
        with self.cfg.open("a") as f:
            f.write("NQ_IDLE_POLL_S=1\n")
        body = (f"python3 -I -c 'import os; os.posix_fadvise(os.open(\"{path}\", os.O_RDONLY), 0, 0, os.POSIX_FADV_DONTNEED)'\n"
                f"cat {path} > /dev/null\nsleep 2.5\necho 'an error of its own'; exit 1\n")
        name = self.add("cache", body, "--mem", "64M", pause=True)
        self.run_window()
        end = next(ln for ln in self.log().splitlines() if f"end {name} rc" in ln)
        self.assertRegex(end, rf"end {name} rc 1 \(peak memory 6[34] MiB, anon \d+ MiB\)$")   # its cap: file cache
        out = self.nq("wait", name).stdout
        self.assertRegex(out, r"it used at most \d+ MiB of its own memory .* size its --mem from the first, with some "
                              r"headroom \(a total at its cap is usually file cache")
        for wrong in ("raise its --mem", "killed", "out of memory"):
            self.assertNotIn(wrong, out)

    def test_failed_job_scopes_left_behind_are_reset_when_a_runner_starts(self) -> None:
        """A job with --mem that is OOM-killed leaves its scope failed, for the runner to read and reset. One the runner
        could not (here the service manager doesn't answer it) is reset as the next runner starts: only this queue's."""
        if not scopes_usable():
            self.skipTest("needs systemd user scopes")
        real = shutil.which("systemctl")
        fake = self.tmp / "fakebin"
        fake.mkdir()
        (fake / "systemctl").write_text(f'#!/bin/bash\ncase " $* " in *" show -p ActiveState "*) exit 1 ;; esac\nexec {real} "$@"\n')
        (fake / "systemctl").chmod(0o755)
        qtag = subprocess.run(["cksum"], input=str(self.q), capture_output=True, text=True).stdout.split()[0]
        units = lambda: subprocess.run([real, "--user", "list-units", "--all", "--no-legend", "--plain",
                                        f"idle-queue-job-{qtag}-*"], capture_output=True, text=True).stdout
        self.addCleanup(lambda: [subprocess.run([real, "--user", "reset-failed", "--", u.split()[0]], capture_output=True)
                                 for u in units().splitlines() if u.startswith(f"idle-queue-job-{qtag}-")])
        self.open_for(6)
        name = self.add("oom", "python3 -I -c 'b = bytearray(128 << 20)\nfor i in range(0, len(b), 4096): b[i] = 1'\n",
                        "--mem", "64M", pause=True)
        env = dict(self.env)
        self.env["PATH"] = f"{fake}:{env['PATH']}"
        self.run_window()
        self.env = env
        self.assertRegex(units(), rf"idle-queue-job-{qtag}-{name}-\S+\.scope +loaded +failed")
        self.run_window()                                           # (the window is over: it only starts, and ends)
        self.assertEqual(units(), "")

    def test_a_quick_check_that_hangs_is_named_in_the_reason(self) -> None:
        self.idle_setup(settle=0, extra="NQ_RESUME_AFTER_S=60\n")
        self.quick_setup("idle")
        (self.tmp / "quick-check").write_text("#!/bin/bash\nsleep 10\n")
        ready = self.tmp / "ready"
        name = self.add("hq", f"touch {ready}\nsleep 300\n", pause=True)
        runner = self.start("run")
        self.wait_until(ready.exists, 20, "the job never started")
        self.wait_for_log(f"paused {name}: the quick check took over 2s, so it counts as busy", 15)
        self.stop(runner)

    def test_jobs_added_with_no_pause_or_before_2_1_are_stopped_as_before(self) -> None:
        self.idle_setup(settle=1)
        a = self.add("nopause", "sleep 300\n", "--no-pause")
        self.assertIn("\n# pause: no\n", text(self.q / "queue" / f"{a}.sh"))
        b = self.add("older", "sleep 300\n", pause=True)
        f = self.q / "queue" / f"{b}.sh"
        f.write_text(text(f).replace("# pause: yes\n", ""))       # as a job queued before 2.1.0 is
        self.assertIn(f"queued:  {b} (owner: tester; purpose: test older) [no-pause]", self.nq("status").stdout)
        runner = self.start("run")
        for name in (a, b):
            self.wait_for_log(f"start {name}", 15)
            self.set_machine("busy")
            self.wait_for_log(f"preempted {name}", 10)
            self.assertNotIn(f"paused {name}", self.log())
            self.nq("cancel", name)                                 # (out of the queue, so the next one runs)
            self.set_machine("idle")
        self.stop(runner)

    def test_the_quick_check_runs_every_quick_poll_while_a_job_runs_and_can_pause_or_stop_it(self) -> None:
        self.idle_setup(settle=0, extra="NQ_IDLE_POLL_S=6\n")       # the full check every 6 s
        self.quick_setup("busy")                                    # never asked about a start
        ready = self.tmp / "ready"
        name = self.add("quick", f"touch {ready}\nsleep 300\n", pause=True)
        runner = self.start("run")
        self.wait_until(ready.exists, 20, "the job never started")
        t0 = time.monotonic()
        self.wait_for_log(f"paused {name}: quick: someone is busy", 5)
        self.assertLess(time.monotonic() - t0, 3.5, "paused only at a full check")
        before = text(self.quick_log).count("\n")
        time.sleep(4)
        self.assertGreaterEqual(text(self.quick_log).count("\n") - before, 3, "the quick check isn't run every second")
        self.assertTrue(all(f"job={name}" in line for line in text(self.quick_log).splitlines()),
                        "the quick check ran while no job did")
        self.set_machine("stop: someone sat down", self.quick)
        self.wait_for_log(f"preempted {name}", 5)
        self.assertIn("busy: stop: someone sat down", self.log())
        self.assertIn("quick check: busy (quick: someone is busy)", self.log())
        self.stop(runner)

    def test_the_quick_and_the_full_check_never_run_at_once(self) -> None:
        # each holds a lock while it runs, for long enough that two at once would meet
        lock, met = self.tmp / "check.lock", self.tmp / "overlap"
        guard = f'mkdir {lock} 2>/dev/null || echo "$0" >> {met}\nsleep 0.3\nrmdir {lock} 2>/dev/null\n'
        self.idle_setup(settle=0)
        full = self.tmp / "full-check"
        full.write_text(f"#!/bin/bash\n{guard}echo quiet\n")
        self.quick_setup()
        quick = self.tmp / "locked-quick"
        quick.write_text(f"#!/bin/bash\n{guard}echo near\n")
        for f in (full, quick):
            f.chmod(0o755)
        with self.cfg.open("a") as f:
            f.write(f"NQ_IDLE_CHECK={shlex.quote(str(full))}\nNQ_IDLE_QUICK_CHECK={shlex.quote(str(quick))}\n")
        ready = self.tmp / "ready"
        self.add("both", f"touch {ready}\nsleep 8\n", pause=True)
        runner = self.start("run")
        self.wait_until(ready.exists, 20, "the job never started")
        time.sleep(6)
        self.stop(runner)
        self.assertFalse(met.exists(), f"two checks ran at once: {text(met) if met.exists() else ''}")

    def test_a_job_starts_when_its_memory_and_the_floor_are_free_and_a_smaller_one_may_go_first(self) -> None:
        self.idle_setup(settle=4)
        self.mem_setup(4)
        big = self.add("big", "echo big ran\n", "--priority", "10", "--mem", "8G", pause=True)
        small = self.add("small", "echo small ran\n", "--priority", "20", "--mem", "1G", pause=True)
        self.assertIn("\n# mem: 8589934592\n", text(self.q / "queue" / f"{big}.sh"))
        self.assertIn(f"; {small} fits, so it goes first\n", self.nq("status").stdout)
        self.nq("hold", "--until", hms(dt.datetime.now() + dt.timedelta(minutes=30)), "--owner", "t", "--reason", "r")
        self.assertIn(f"; {small} fits, so it goes first once the hold ends\n", self.nq("status").stdout)
        self.nq("release", "--owner", "t")
        runner = self.start("run")
        self.wait_for_log(f"end {small} rc 0", 20)
        self.assertRegex(self.log(), rf"idle since .*; {small} starts at ")   # the one that will start, not the first
        self.assertNotIn(f"start {big}", self.log())
        self.assertIn("memory available 4 GiB", self.log())         # the start line says what it found
        self.wait_for_log(f"waiting for memory: {big} needs 8 GiB + 1 GiB floor, 4 GiB available", 10)
        self.assertIn(f"waiting for memory: {big} needs 8 GiB + 1 GiB floor, 4 GiB available", self.nq("status").stdout)

        def since() -> str:
            return next(x for x in text(self.q / "idle").splitlines() if x.startswith("since "))

        settled = since()
        time.sleep(3)                                               # several checks, all idle, while it waits
        self.assertEqual(since(), settled, "waiting for memory started the settle over")
        self.set_mem(9)                                             # 8 + 1: just enough
        t0 = time.monotonic()
        self.wait_for_log(f"end {big} rc 0", 10)
        self.assertLess(time.monotonic() - t0, 3.5, "it waited for a new settle (4 s)")
        self.stop(runner)

    def test_a_running_job_is_stopped_and_put_back_below_the_memory_floor(self) -> None:
        self.idle_setup(settle=1)
        self.mem_setup(20, keep="2G")
        ready = self.tmp / "ready"
        name = self.add("hog", f"touch {ready}\nsleep 300\n", "--mem", "4G", pause=True)
        runner = self.start("run")
        self.wait_until(ready.exists, 20, "the job never started")
        self.wait_until(lambda: f"job={name} " in text(self.checks), 5, "no check ran")
        self.assertIn(f"memkeep={2 << 30} ", text(self.checks))     # the check is told the runner sees to memory
        self.set_mem(1.5)
        self.wait_for_log(f"preempted {name}", 10)
        self.assertIn("busy: memory: 1.5 GiB available, under the 2 GiB floor", self.log())
        self.assertNotIn(f"paused {name}", self.log())               # stopped, not paused: it holds the memory
        self.assertTrue((self.q / "queue" / f"{name}.sh").exists())
        self.stop(runner)

    def test_a_jobs_memory_cap_is_its_mem_and_the_oom_killer_takes_it_first(self) -> None:
        own = int(text(Path("/proc/self/oom_score_adj")).strip())
        probe = ('cat /proc/self/oom_score_adj\n'
                 'cg=$(sed -n "s/^0:://p" /proc/self/cgroup); cat "/sys/fs/cgroup$cg/memory.max" 2>/dev/null || echo none\n'
                 'cat "/sys/fs/cgroup$cg/memory.swap.max" 2>/dev/null || echo none\n'
                 'head -c 50000000 /dev/zero | tail -c 1 > /dev/null; sleep 2.5\n')
        self.idle_setup(settle=0, extra="NQ_MEMORY_MAX=1G\n")
        a = self.add("capped", probe, "--mem", "256M", "--priority", "10", pause=True)
        b = self.add("plain", probe, "--priority", "20", pause=True)
        runner = self.start("run")
        self.wait_for_log(f"end {b} rc", 30)
        self.stop(runner)
        got = {n: self.job_log(n).split() for n in (a, b)}
        self.assertEqual(int(got[a][0]), max(500, own))             # (lowering it would need a privilege)
        if scopes_usable():
            self.assertEqual(got[a][1:3], [str(256 << 20), "0"])    # its --mem, and no swap beyond it
            self.assertEqual(got[b][1:3], [str(1 << 30), "max"])    # NQ_MEMORY_MAX, as before
            self.assertRegex(self.log(), rf"end {a} rc 0 \(peak memory \d+ MiB, anon \d+ MiB\)")
            self.assertRegex(self.nq("wait", a).stdout, r"it used at most \d+ MiB of its own memory \(anon \+ shmem, as "
                                                        r"last seen\), and \d+ MiB in all with file cache")
        # empty: left as the runner has it; and a queue without an idle check or a memory floor knows the peak too
        shutil.rmtree(self.q)
        self.open_for(8)
        with self.cfg.open("a") as f:
            f.write("NQ_OOM_SCORE_ADJ=''\nNQ_IDLE_POLL_S=1\n")
        c = self.add("left", "cat /proc/self/oom_score_adj\nsleep 2.5\n", "--mem", "64M", pause=True)
        self.run_window()
        self.assertEqual(int(self.job_log(c).split()[0]), own)
        if scopes_usable():
            self.assertRegex(self.log(), rf"end {c} rc 0 \(peak memory \d+ MiB, anon \d+ MiB\)")

    def test_a_job_paused_for_much_of_its_run_is_put_back_at_its_deadline(self) -> None:
        self.idle_setup(settle=1, kill_after=5)
        ready, trapped = self.tmp / "ready", self.tmp / "trapped"
        name = self.add("slowed", f"trap 'touch {trapped}; exit 143' TERM\ntouch {ready}\nwhile :; do sleep 0.1; done\n",
                        "--max-runtime", "6s", pause=True)
        runner = self.start("run")
        self.wait_until(ready.exists, 20, "the job never started")
        self.set_machine("busy")
        self.wait_for_log(f"paused {name}", 10)
        self.wait_for_log(f"preempted {name}", 20)                   # at its deadline, 6 s after its start
        self.assertRegex(self.log(), rf"preempted {name} after .*; back in the queue; busy: paused \d+s of \d+s, "
                                     r"so the deadline doesn't count against it")
        self.assertIn(f"resumed {name} after", self.log())           # to get to its TERM handler
        self.assertTrue(trapped.exists(), "its TERM handler did not run")
        self.assertNotIn(f"end {name}", self.log())
        self.assertTrue((self.q / "queue" / f"{name}.sh").exists())
        self.stop(runner)

    def test_the_log_names_the_last_busy_reason_it_left_out(self) -> None:
        flip, chk = self.tmp / "flip", self.tmp / "flapping"
        chk.write_text(f"#!/bin/bash\nn=$(( $(cat {flip} 2>/dev/null || echo 0) + 1 )); echo $n > {flip}\n"
                       '[ $(( n % 2 )) = 0 ] && { echo quiet; exit 0; }\necho "someone typed $n"; exit 1\n')
        chk.chmod(0o755)
        self.idle_setup(settle=60, check=str(chk), log_every=3)
        self.add("waits", "echo never\n")
        runner = self.start("run")
        self.wait_until(lambda: flip.exists() and int(text(flip)) >= 9, 30, "the check did not run 9 times")
        self.stop(runner)
        self.assertRegex(self.log(), r"change\(s\) since .* not logged, the last busy one at .*: someone typed \d+")

    def test_install_writes_and_keeps_the_pause_and_memory_settings(self) -> None:
        stub = self.tmp / "check"
        stub.write_text("#!/bin/sh\necho all quiet\n")
        stub.chmod(0o755)

        def settings() -> str:
            return subprocess.run(["bash", "-c", '. "$1"; echo "$NQ_IDLE_QUICK_CHECK|$NQ_MEM_KEEP|$NQ_MEM_DEFAULT|'
                                   '$NQ_QUICK_POLL_S|$NQ_RESUME_AFTER_S|$NQ_OOM_SCORE_ADJ"', "_", str(self.cfg)],
                                  check=True, capture_output=True, text=True).stdout.strip()

        self.meminfo = self.tmp / "meminfo"                         # (a machine with 64 GiB, whatever this one has:
        self.set_mem(30)                                            # 8G + 34G is refused on a smaller one)
        with self.cfg.open("a") as f:
            f.write(f"NQ_MEMINFO={self.meminfo}\n")
        r = self.nq("install", "--start", "00:00", "--stop", "07:50", "--dir", str(self.q), "--idle-check", str(stub),
                    "--idle-quick-check", f"{stub} --quick", "--mem-keep", "8G", "--mem-default", "34G", "--no-enable")
        self.assertIn("quick check: idle now (all quiet)", r.stdout)
        self.assertIn("memory kept free: 8G", r.stdout)
        self.assertEqual(settings(), f"{stub} --quick|8G|34G|5|120|500")
        with self.cfg.open("a") as f:                               # hand edits are kept; flags change theirs
            f.write("NQ_QUICK_POLL_S=3\nNQ_RESUME_AFTER_S=60\nNQ_OOM_SCORE_ADJ=''\n")
        self.nq("install", "--mem-keep", "", "--no-enable")
        self.assertEqual(settings(), f"{stub} --quick||34G|3|60|")
        status = self.nq("status").stdout
        self.assertIn(f"quick check: {stub} --quick (every 3s while a job runs or is paused)", status)
        self.assertNotIn("memory:", status)
        unknown = self.tmp / "old-check"                            # a check that doesn't know --quick
        unknown.write_text("#!/bin/sh\necho 'error: unrecognized arguments: --quick' >&2; exit 2\n")
        unknown.chmod(0o755)
        for bad, why in ((["--mem-keep", "8X"], "NQ_MEM_KEEP is a size"), (["--mem-default", "0"], "NQ_MEM_DEFAULT"),
                         (["--idle-quick-check", "/nonexistent/quick"], "could not run"),
                         (["--idle-check", "", "--idle-quick-check", str(stub)], "needs an idle check"),
                         (["--idle-quick-check", f"{unknown} --quick"], "the quick check exited 2 (error: unrecognized"),
                         (["--mem-keep", "8"], "--mem-keep 8 is 8 bytes; did you mean 8G?"),
                         (["--mem-keep", "8G", "--mem-default", "32M"], "--mem-default 32M is less than 64M"),
                         (["--mem-keep", "8G", "--mem-default", "56G"], "leaves no room in this machine's memory (64 GiB)"),
                         (["--mem-keep", "64G", "--mem-default", ""], "leaves no room")):
            with self.subTest(bad=bad):
                r = self.nq("install", *bad, "--no-enable", check=False)
                self.assertEqual(r.returncode, 2)
                self.assertIn(why, r.stderr)
        self.assertEqual(settings(), f"{stub} --quick||34G|3|60|")   # a refused install changes nothing
        slow = self.tmp / "slow-check"                              # "could not tell" once: a sensor slow to answer
        slow.write_text(f"#!/bin/sh\nif [ -e {self.tmp}/answered ]; then echo 'someone typed'; exit 1; fi\n"
                        f"touch {self.tmp}/answered; echo 'could not tell: a sensor was slow'; exit 2\n")
        slow.chmod(0o755)
        r = self.nq("install", "--idle-quick-check", str(slow), "--no-enable")
        self.assertIn("quick check: exited 2 (could not tell: a sensor was slow); trying it again in 2 s\n"
                      "quick check: busy now (someone typed)", r.stdout)
        self.nq("install", "--mem-keep", "8G", "--mem-default", "55G", "--no-enable")
        self.nq("install", "--idle-check", "", "--no-enable")          # back to the window only: no quick check either
        self.assertEqual(settings(), "|8G|55G|3|60|")
        self.nq("install", "--mem-keep", "", "--no-enable")
        # a floor under 64M set by hand: flagged, and not taken for a floor; install names the setting, not a flag
        with self.cfg.open("a") as f:
            f.write("NQ_MEM_KEEP=6\n")
        status = self.nq("status").stdout
        self.assertIn("memory:  a setting is wrong: NQ_MEM_KEEP=6 is 6 bytes; did you mean 6G? (at least 64M), so the "
                      "memory floor is off", status)
        self.assertNotIn("floor are available", status)
        r = self.nq("install", "--no-enable", check=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn(f"install: NQ_MEM_KEEP 6 (set in {self.cfg}; --mem-keep changes it) is 6 bytes", r.stderr)
        self.nq("install", "--mem-keep", "", "--no-enable")
        with self.cfg.open("a") as f:
            f.write("NQ_OOM_SCORE_ADJ=2000\n")
        self.assertEqual(self.nq("status", check=False).returncode, 2)

    def test_add_takes_a_jobs_memory_and_whether_it_may_be_paused(self) -> None:
        now = dt.datetime.now()
        self.window(hms(now + dt.timedelta(hours=2)), hms(now + dt.timedelta(hours=3)))
        self.meminfo = self.tmp / "meminfo"
        self.set_mem(30)
        with self.cfg.open("a") as f:
            f.write(f"NQ_MEMINFO={self.meminfo}\n")
        for size, want in (("6G", 6 << 30), ("512M", 512 << 20), ("1.5G", 3 << 29), ("67108864", 64 << 20), ("2g", 2 << 30)):
            with self.subTest(size=size):
                name = self.add(f"m{want}", "true\n", "--mem", size, pause=True)
                body = text(self.q / "queue" / f"{name}.sh")
                self.assertIn(f"\n# mem: {want}\n# pause: yes\n", body)
        for size in ("0", "0G", "x", "6GB", "-1G", "1.2345G", "65G", "6", "63M", "1K", "67108863", ""):  # (64 GiB)
            with self.subTest(size=size):
                r = self.nq("add", str(self.job("bad", "true\n")), "--owner", "o", "--purpose", "p", "--mem", size,
                            check=False)
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertIn("--mem", r.stderr)
                if size == "6":                                     # a size without a unit is bytes
                    self.assertIn("--mem 6 is 6 bytes; did you mean 6G?", r.stderr)
                if size == "67108863":                              # (not a G count anyone means)
                    self.assertIn("--mem 67108863 is less than 64M", r.stderr)
                    self.assertNotIn("did you mean", r.stderr)
                if size == "":
                    self.assertIn("--mem needs a size", r.stderr)
        self.assertFalse((self.q / "queue" / "50_bad.sh").exists())
        with self.cfg.open("a") as f:
            f.write("NQ_MEM_KEEP=8G\nNQ_MEM_DEFAULT=16G\n")
        r = self.nq("add", str(self.job("toobig", "true\n")), "--owner", "o", "--purpose", "p", "--mem", "60G", check=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("it could never start", r.stderr)
        out = self.nq("add", str(self.job("dflt", "true\n")), "--owner", "o", "--purpose", "p").stdout
        self.assertIn("it starts when 16 GiB (the default for a job without --mem) and the 8 GiB floor are available "
                      "(now: 30 GiB)", out)
        self.assertIn("\n# mem: -\n# pause: yes\n", text(self.q / "queue" / "50_dflt.sh"))
        # a `# mem:` line in the script itself is not the job's --mem: neither after add's own line, nor in a job queued
        # before 2.1.0, which has no `# pause:` line
        body = self.add("body", "# mem: 4096\ntrue\n", pause=True)
        old = self.add("old", "# mem: 4096\ntrue\n", pause=True)
        f = self.q / "queue" / f"{old}.sh"
        f.write_text(text(f).replace("# mem: -\n", "").replace("# pause: yes\n", ""))
        status = self.nq("status").stdout
        self.assertIn(f"queued:  50_m{6 << 30} (owner: tester; purpose: test m{6 << 30}) [mem 6 GiB]", status)
        self.assertIn("memory:  30 GiB available now; a job starts when its --mem (without one: 16 GiB) and the 8 GiB "
                      "floor are available", status)
        for n in (body, old):
            self.assertRegex(status, rf"queued:  {n} \(owner: tester; purpose: test {n[3:]}\)( \[no-pause\])?\n")


@unittest.skipUnless(sys.platform.startswith("linux") and all(shutil.which(x) for x in NEEDED), "needs Linux")
class StopTargets(unittest.TestCase):
    """What the script may signal. Its functions are loaded with `kill` and everything else that could reach a process
    replaced by a printed line, so nothing here can send a signal, whatever the script does."""

    STUBS = ('. "$NQ" version > /dev/null\nset +e\n'
             'kill() { echo "KILL $*"; }\nsystemctl() { echo "SYSTEMCTL $*"; }\n'
             'systemd-run() { echo "SYSTEMD-RUN $*"; }\n'
             'timeout() { if [ "$*" = "--signal=KILL 3 systemctl --user show-environment" ]; then\n'
             '  if [ -n "$SILENT" ]; then return "$SILENT"; fi; echo "$MANAGER"; else echo "TIMEOUT $*"; fi; }\n'
             'MANAGER="PATH=/bin" SILENT=""\nsleep() { :; }\nlog() { echo "LOG $*"; }\n'
             'readonly -f kill systemctl systemd-run timeout sleep log\n'
             'U=idle-queue-job-$QTAG-50_a-20261212000000.scope\n\n'
             # (its own mark for each shell, or what one case left running would be another's)
             'M=$QTAG.50_a.20261212$$.0123456789abcdef\n'
             # a real process with that environment, outside every scope and group named here; it ends by itself
             'proc() { env "$@" setsid sleep 6 > /dev/null 2>&1 & P=$!; command sleep 0.3; }\n'
             'elsewhere() { cgroup_of() { if [ "$1" = $$ ]; then echo /x/me; else echo /x/other.scope; fi; }; }\n'
             'try() { aim "$@"; stop_job 1; echo "rc $?"; }\n')

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="iq-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "config").write_text(f"NQ_DIR={self.tmp}/q\n")

    def sh(self, body: str, **more: str) -> str:
        env = {**clean_env(), "HOME": str(self.tmp), "IDLE_QUEUE_CONFIG": str(self.tmp / "config"), "NQ": str(NQ), **more}
        # its own session, so its process group is its own (in a PID namespace an inherited one can read as 0)
        r = subprocess.run(["bash", "-c", self.STUBS + body], env=env, capture_output=True, text=True, timeout=60,
                           start_new_session=True)
        self.assertEqual(r.stderr, "")
        return r.stdout

    def refused(self, body: str, why: str) -> None:
        with self.subTest(body=body):
            out = self.sh(body)
            self.assertNotRegex(out, "(?m)^(KILL|SYSTEMCTL|SYSTEMD-RUN|TIMEOUT)")
            self.assertIn("rc 1", out)
            self.assertRegex(out, f"(?m)^LOG refusing to stop 50_[ab]: .*{why}")

    def test_a_target_that_is_not_the_jobs_own_is_refused(self) -> None:
        own = 'O=$(cgroup_of $$)\n'
        # the runner's own cgroup, whatever unit it is said to be, with a scope on record or without one
        self.refused(own + 'try 50_a "$U" "$O" "" ""', "is not its scope's")
        self.refused(own + 'try 50_a "${O##*/}" "$O" "" ""', "is not one made for it")
        self.refused(own + 'try 50_a "" "$O" "" ""', "no scope and no process group")
        # a cgroup that is the job's by name, but holds the runner (itself, or further down)
        self.refused('cgroup_of() { echo "/x/$U"; }\ntry 50_a "$U" "/x/$U" "" ""', "holds this process itself")
        self.refused('cgroup_of() { echo "/x/$U/in/side"; }\ntry 50_a "$U" "/x/$U" "" ""', "holds this process itself")
        self.refused('cgroup_of() { :; }\ntry 50_a "$U" "/x/$U" "" ""', "own cgroup is unknown")
        # another job's scope, another queue's, none at all, a path that climbs
        self.refused('try 50_b "$U" "/x/$U" "" ""', "is not one made for it")
        self.refused('V=${U/$QTAG/${QTAG}1}; try 50_a "$V" "/x/$V" "" ""', "is not one made for it")
        self.refused('try 50_a "$U" "" "" ""', "is not its scope's")
        self.refused('try 50_a "$U" "/x/../$U" "" ""', "is not its scope's")
        # no scope: never the runner's own group, never a process the runner did not start, never 0, 1 or rubbish
        self.refused('try 50_a "" "" "$(proc_field $$ 3)" "$(proc_start "$(proc_field $$ 3)")"', "holds this process")
        self.refused(f'try 50_a "" "" {os.getpid()} 7', "is not the one the runner started|holds this process")
        for pgid in ("", "0", "1", "-5", "x"):
            self.refused(f'try 50_a "" "" "{pgid}" ""', "no scope and no process group")

    def test_a_job_with_a_scope_is_never_stopped_by_process_group_instead(self) -> None:
        other = subprocess.Popen(["sleep", "8"], start_new_session=True)
        self.refused(f'try 50_a "$U" "" {other.pid} "$(proc_start {other.pid})"', "is not its scope's")
        self.assertIsNone(other.poll())
        other.wait()

    def test_only_the_jobs_own_processes_are_signalled(self) -> None:
        # 101 is in the job's scope, 102 in a cgroup below it, 103 left it after the listing, 104 is the one spared
        out = self.sh('cgroup_of() { case $1 in 101 | 104) echo "/x/$U" ;; 102) echo "/x/$U/sub" ;;\n'
                      '  *) echo /x/other ;; esac; }\n'
                      'job_procs() { printf "%s\\n" 101 102 103 104 $$; }\n'
                      'aim 50_a "$U" "/x/$U" 104 5; stop_job 1 104')
        signals = {line for line in out.splitlines() if line.startswith("KILL")}
        self.assertEqual(signals, {"KILL -TERM 101", "KILL -TERM 102", "KILL -KILL 101", "KILL -KILL 102"})
        # its timeout process (104, the group's leader) gets its KILL once nothing else of it is left: one that dies
        # first passes a TERM on to the job, a second one
        out = self.sh('cgroup_of() { case $1 in 101 | 104) echo "/x/$U" ;; *) echo /x/other ;; esac; }\n'
                      'job_procs() { printf "%s\\n" 101 104; }\naim 50_a "$U" "/x/$U" 104 5; S_CAUSE=x S_KILL=0; kill_due\n'
                      'job_procs() { echo 104; }; kill_due')
        self.assertEqual([x for x in out.splitlines() if x.startswith("KILL")], ["KILL -KILL 101", "KILL -KILL 104"])

    def test_without_a_scope_the_cgroup_is_never_used(self) -> None:
        other = subprocess.Popen(["sleep", "8"], start_new_session=True)
        out = self.sh(f'try 50_a "" "$(cgroup_of $$)" {other.pid} "$(proc_start {other.pid})"')
        signals = {line for line in out.splitlines() if line.startswith("KILL")}
        # (its process group is held still while it gets its TERM: see the next test)
        self.assertEqual(signals, {f"KILL -STOP -- -{other.pid}", f"KILL -TERM {other.pid}", f"KILL -CONT -- -{other.pid}",
                                   f"KILL -KILL {other.pid}"})
        other.wait()

    def test_a_term_goes_out_with_the_job_held_still(self) -> None:
        """A process the job starts while its TERMs go out gets one too: without a scope its process group is stopped
        in one step first, and continued in one step after; a scope is frozen (cgroup.freeze) and thawed. No other
        signal is held so."""
        out = self.sh('proc; aim 50_a "" "" "$P" "$(proc_start $P)"; signal_job TERM; signal_job KILL; echo "P $P"')
        pid = re.search(r"^P (\d+)$", out, re.M).group(1)
        self.assertEqual([x.replace(pid, "P") for x in out.splitlines() if x.startswith("KILL")],
                         ["KILL -STOP -- -P", "KILL -TERM P", "KILL -CONT -- -P", "KILL -KILL P"])
        # a stop's TERMs are on record as sent ("termed") before the job, held still, can act on one: a runner killed
        # once the job has begun to save can't leave a stop that the next one begins again
        out = self.sh('mkdir -p "$Q/running"; proc; : > "$Q/running/50_a.sh"; S=$(proc_start $P)\n'
                      'echo "$P $S $(boot_id) - -" > "$Q/running/50_a.pid"\n'
                      'eval "orig_$(declare -f save_stop)"\n'
                      'save_stop() { orig_save_stop "$@"; echo "SAVED $(cut -d" " -f4 "$Q/running/50_a.stop")"; }\n'
                      'aim 50_a "" "" "$P" "$S"; begin_stop deadline 5; echo "P $P"')
        pid = re.search(r"^P (\d+)$", out, re.M).group(1)
        self.assertEqual([x.replace(pid, "P") for x in out.splitlines() if x.startswith(("KILL", "SAVED"))],
                         ["SAVED terming", "KILL -STOP -- -P", "KILL -TERM P", "SAVED termed", "KILL -CONT -- -P"])
        if not scopes_usable():
            self.skipTest("needs systemd user scopes")
        qtag = subprocess.run(["cksum"], input=str(self.tmp / "q"), capture_output=True, text=True).stdout.split()[0]
        unit = f"idle-queue-job-{qtag}-50_a-20261212000000.scope"
        job = subprocess.Popen(["systemd-run", "--user", "--scope", "--quiet", f"--unit={unit}", "sleep", "20"])
        try:
            self.addCleanup(subprocess.run, ["systemctl", "--user", "stop", unit], capture_output=True)
            out = self.sh(f'for i in 1 2 3 4 5 6 7 8 9 10; do CG=$(cgroup_of {job.pid}); [[ $CG != */"$U" ]] || break; '
                          'command sleep 0.2; done\n'
                          'E="/sys/fs/cgroup$CG/cgroup.events"\n'
                          # (what the sweep sees: job_procs runs once the scope is frozen)
                          f'job_procs() {{ sed -n "s/^frozen /DURING /p" "$E" >> "$HOME/fz"; echo {job.pid}; }}\n'
                          'aim 50_a "$U" "$CG" "" ""; signal_job TERM; cat "$HOME/fz"; sed -n "s/^frozen /AFTER /p" "$E"')
            self.assertEqual([x for x in out.splitlines() if x.startswith(("KILL", "DURING", "AFTER"))],
                             [f"KILL -TERM {job.pid}", "DURING 1", "AFTER 0"])
        finally:
            job.kill()
            job.wait()

    def test_a_stop_is_taken_over_only_once_all_its_terms_went_out_and_only_by_its_own_run(self) -> None:
        """running/<job>.stop says "terming" while the TERMs go out and "termed" once they all have. A runner that takes
        over a job whose runner died finishes a "termed" stop without a second TERM, but begins a "terming" one again
        (some of its processes may have had none). A .stop of another run of the job (not the "<pid>.<start>" that
        running/<job>.pid names), or of no known form, is ignored."""
        out = self.sh(
            'mkdir -p "$Q/running"; proc; : > "$Q/running/50_a.sh"; S=$(proc_start $P)\n'
            'echo "$P $S $(boot_id) - -" > "$Q/running/50_a.pid"\n'
            # as the TERMs go out, and after
            'saved() { cut -d" " -f3- "$Q/running/50_a.stop" | sed "s/$P[.]$S/RUN/"; }\n'
            '( signal_job() { if [ "$1" = TERM ]; then echo "SENDING $(saved)"; fi; }\n'
            '  aim 50_a "" "" "$P" "$S"; begin_stop deadline 5; echo "SENT $(saved)" )\n'
            'now=$(date +%s)\n'
            'for st in "preempt terming $P.$S" "preempt termed $P.$S" "preempt termed 1.2" "preempt"; do\n'
            '  echo "$now $(( now + 100 )) $st" > "$Q/running/50_a.stop"\n'
            '  load_stop 50_a; stop_begun 50_a && b=yes || b=no; echo "LOADED ${S_CAUSE:-none} begun=$b ${st/$P.$S/RUN}"\n'
            '  aim 50_a "" "" "$P" "$S"; begin_stop lost 5\n'
            'done\necho "P $P"')
        pid = re.search(r"^P (\d+)$", out, re.M).group(1)
        got = [x.replace(pid, "P") for x in out.splitlines() if x.startswith(("SENDING", "SENT", "LOADED", "KILL -TERM"))]
        self.assertEqual(got, ["SENDING deadline terming RUN", "SENT deadline termed RUN",
                               "LOADED none begun=yes preempt terming RUN", "KILL -TERM P",
                               "LOADED preempt begun=yes preempt termed RUN",
                               "LOADED none begun=no preempt termed 1.2", "KILL -TERM P",
                               "LOADED none begun=no preempt", "KILL -TERM P"])

    def signals(self, body: str, **more: str) -> set[str]:
        out = self.sh(body, **more)
        pid = re.search(r"^P (\d+)$", out, re.M)
        return {x.replace(pid.group(1), "P") if pid else x for x in out.splitlines() if x.startswith("KILL")}

    def test_a_process_with_the_jobs_mark_is_its_own_wherever_it_runs(self) -> None:
        both = {"KILL -TERM P", "KILL -KILL P"}
        with_scope = 'elsewhere; try 50_a "$U" "/x/$U" "" "" "$M"; echo "P $P"'
        no_scope = 'try 50_a "" "" "" "" "$M"; echo "P $P"'           # its timeout process is gone
        for aim in (with_scope, no_scope):
            with self.subTest(aim=aim):
                self.assertEqual(self.signals(f'proc IDLE_QUEUE_JOB_MARK="$M"; {aim}'), both)
                # a mark that only looks like it, another run's, the name the check gets it under, none
                for other in ('IDLE_QUEUE_JOB_MARK="${M}0"', 'IDLE_QUEUE_JOB_MARK="x$M"', 'XIDLE_QUEUE_JOB_MARK="$M"',
                              'IDLE_QUEUE_JOB_MARK="${M%f}e"', 'IDLE_QUEUE_JOB_MARK=', 'IDLE_QUEUE_RUNNING_MARK="$M"',
                              'NOTE="a IDLE_QUEUE_JOB_MARK=$M"', "NOTE=x"):
                    self.assertEqual(self.signals(f"proc {other}; {aim}"), set(), other)
        # the one spared (its timeout process) gets no TERM, only the KILL; one that lost the mark (another process by
        # then) after the listing gets nothing
        self.assertEqual(self.signals('proc IDLE_QUEUE_JOB_MARK="$M"; aim 50_a "" "" "" "" "$M"; stop_job 1 "$P"; echo "P $P"'),
                         {"KILL -KILL P"})
        self.assertEqual(self.signals('proc NOTE=x; job_procs() { echo "$P"; }; aim 50_a "" "" "" "" "$M"; stop_job 1'), set())

    def test_a_job_that_the_old_version_started_is_still_the_queues(self) -> None:
        """Before 2.0.0 this was night-queue: its jobs' scopes and marks have that name, and a runner that takes over
        from one must know them, and nothing that only looks like them."""
        both = {"KILL -TERM P", "KILL -KILL P"}
        for aim in ('elsewhere; try 50_a "$U" "/x/$U" "" "" "$M"; echo "P $P"', 'try 50_a "" "" "" "" "$M"; echo "P $P"'):
            self.assertEqual(self.signals(f'proc NIGHT_QUEUE_JOB_MARK="$M"; {aim}'), both)
            self.assertEqual(self.signals(f'proc NIGHT_QUEUE_JOB_MARK="$M" IDLE_QUEUE_JOB_MARK="$M"; {aim}'), both)
            for other in ('NIGHT_QUEUE_JOB_MARK="${M}0"', 'NIGHT_QUEUE_RUNNING_MARK="$M"', 'DAY_QUEUE_JOB_MARK="$M"'):
                self.assertEqual(self.signals(f"proc {other}; {aim}"), set(), other)
        out = self.sh('U=${U/idle/night}; cgroup_of() { if [ "$1" = $$ ]; then echo /x/me; else echo "/x/$U"; fi; }\n'
                      'job_procs() { echo 101; }\ntry 50_a "$U" "/x/$U" "" ""')
        self.assertEqual({x for x in out.splitlines() if x.startswith("KILL")}, {"KILL -TERM 101", "KILL -KILL 101"})
        self.refused('U=${U/idle/day}; try 50_a "$U" "/x/$U" "" ""', "is not one made for it")
        self.refused('U=x${U/idle/night}; try 50_a "$U" "/x/$U" "" ""', "is not one made for it")
        # the service manager has it under the old name, and this process itself
        out = self.sh('MANAGER="NIGHT_QUEUE_JOB_MARK=$M"; proc IDLE_QUEUE_JOB_MARK="$M"; try 50_a "" "" "" "" "$M"')
        self.assertNotIn("KILL", out)
        self.assertIn("LOG the service manager has the environment of 50_a", out)
        tag = self.sh("echo $QTAG").strip()
        out = self.sh('M=$NIGHT_QUEUE_JOB_MARK; try 50_a "" "" "" "" "$M"',
                      NIGHT_QUEUE_JOB_MARK=f"{tag}.50_a.20261212000000.0123456789abcdef")
        self.assertIn("LOG refusing to stop 50_a: this process itself carries its mark", out)

    def test_a_mark_that_cannot_be_trusted_is_not_used(self) -> None:
        self.refused('proc IDLE_QUEUE_JOB_MARK="$M"; try 50_b "" "" "" "" "$M"', "is not one made for it")
        for bad in ("x", "$M.", "${M/$QTAG/1$QTAG}", "${M%?}", "${M%?}G", "$QTAG.50_a..0123456789abcdef", "${M/50_a/.*}"):
            self.refused(f'proc IDLE_QUEUE_JOB_MARK="{bad}"; try 50_a "" "" "" "" "{bad}"', "is not one made for it")
        self.refused('proc IDLE_QUEUE_JOB_MARK=; try 50_a "" "" "" "" ""', "no scope and no process group")
        # this process is itself one of the job's: never, whatever else is known of the job
        sure = '50_a "$U" "/x/$U" "" "" "$M"'
        tag = self.sh("echo $QTAG").strip()
        mark = {"IDLE_QUEUE_JOB_MARK": f"{tag}.50_a.20261212000000.0123456789abcdef"}
        for aim in (sure, '50_a "" "" "" "" "$M"'):
            out = self.sh(f"M=$IDLE_QUEUE_JOB_MARK; elsewhere; try {aim}", **mark)
            self.assertNotIn("KILL", out)
            self.assertIn("LOG refusing to stop 50_a: this process itself carries its mark", out)
        # the service manager has it: the mark is dropped, the rest still holds
        for manager in ('MANAGER=$\'A=1\\nIDLE_QUEUE_JOB_MARK=\'$M$\'\\nB=2\'', "mark_shared() { true; }"):
            out = self.sh(f'{manager}; proc IDLE_QUEUE_JOB_MARK="$M"; try 50_a "" "" "" "" "$M"')
            self.assertNotIn("KILL", out)
            self.assertIn("LOG the service manager has the environment of 50_a", out)
            out = self.sh(f'{manager}; proc IDLE_QUEUE_JOB_MARK="$M"; elsewhere; job_procs() {{ echo 101; echo "$P"; }}\n'
                          'cgroup_of() { case $1 in $$) echo /x/me ;; 101) echo "/x/$U" ;; *) echo /x/other ;; esac; }\n'
                          'try 50_a "$U" "/x/$U" "" "" "$M"')
            self.assertEqual({x for x in out.splitlines() if x.startswith("KILL")}, {"KILL -TERM 101", "KILL -KILL 101"})
        # it gets the mark between the TERM and the KILL
        out = self.sh('proc IDLE_QUEUE_JOB_MARK="$M"; aim 50_a "" "" "" "" "$M"; signal_job TERM; echo "P $P"\n'
                      'MANAGER="IDLE_QUEUE_JOB_MARK=$M"; signal_job KILL; echo "rc $?"')
        self.assertRegex(out, r"KILL -TERM \d+")
        self.assertNotIn("KILL -KILL", out)

    def test_a_mark_the_manager_had_is_never_used_again(self) -> None:
        # it lost the mark again, but what it started meanwhile still carries it; another command reads the record
        out = self.sh('mkdir -p "$Q/running"; echo "7 8 boot - $M" > "$Q/running/50_a.pid"; proc IDLE_QUEUE_JOB_MARK="$M"\n'
                      'MANAGER="IDLE_QUEUE_JOB_MARK=$M"; aim 50_a "" "" "" "" "$M"; MANAGER=A=1; try 50_a "" "" "" "" "$M"\n'
                      'cat "$Q/running/50_a.pid"')
        self.assertNotIn("KILL", out)
        self.assertIn("\n7 8 boot - -\n", out)

    def test_what_a_silent_manager_may_have_started_is_not_signalled(self) -> None:
        both = {"KILL -TERM P", "KILL -KILL P"}
        proc, stop = 'proc IDLE_QUEUE_JOB_MARK="$M"', 'stop_job 1; echo "P $P"'
        scope, none = 'elsewhere; aim 50_a "$U" "/x/$U" "" "" "$M"', 'aim 50_a "" "" "" "" "$M"'
        for aim, rc in ((scope, 124), (scope, 1), (none, 124), (none, 137)):    # (a manager that made the job's scope exists)
            with self.subTest(aim=aim, rc=rc):
                # it ran when the manager last said it doesn't have the mark; it started since; it never said so
                self.assertEqual(self.signals(f"{proc}; {aim}; SILENT={rc}; {stop}"), both)
                self.assertEqual(self.signals(f"{aim}; SILENT={rc}; {proc}; {stop}"), set())
                self.assertEqual(self.signals(f"{proc}; SILENT={rc}; {aim}; {stop}"), set())
                # the idle check still gets it
                self.assertIn("MARK=1\n", self.sh(f'SILENT={rc}; {aim}; [ "$T_MARK" = "$M" ] && echo MARK=1'))
        # no scope and an error at once: there is no manager, so nothing else has the mark
        self.assertEqual(self.signals(f"{proc}; SILENT=1; {none}; {stop}"), both)
        # what is in the scope is the job's, whatever the manager says
        out = self.sh('cgroup_of() { if [ "$1" = $$ ]; then echo /x/me; else echo "/x/$U"; fi; }\njob_procs() { echo 101; }\n'
                      'SILENT=124; try 50_a "$U" "/x/$U" "" "" "$M"')
        self.assertEqual({x for x in out.splitlines() if x.startswith("KILL")}, {"KILL -TERM 101", "KILL -KILL 101"})

    def test_what_was_left_for_a_silent_manager_is_finished_once_it_answers(self) -> None:
        # a lost job: the next runner has only its record, and the manager doesn't answer
        lost = ('mkdir -p "$Q/running" "$Q/done"; echo true > "$Q/running/50_a.sh"; echo "0 0 $(boot_id) - $M" > "$Q/running/50_a.pid"\n'
                'proc IDLE_QUEUE_JOB_MARK="$M"; echo "P $P"; SILENT=124; recover_lost runner; finish_left; echo "unfinished $?"\n')
        done = 'finish_left; echo "finished $?"; ls "$Q/running"; echo end'
        out = self.sh(lost + 'SILENT=; ' + done)                  # the mark is the job's alone
        pid = re.search(r"^P (\d+)$", out, re.M).group(1)
        first, then = out.split("unfinished 1\n")
        self.assertNotIn("KILL", first)
        self.assertIn(f"LOG 50_a is stopped, except for what may be someone else's: process(es) {pid} carry its mark", first)
        self.assertIn("LOG end 50_a rc lost", first)
        self.assertIn(f"KILL -TERM {pid}\n", then)
        self.assertTrue(then.endswith("LOG stopped what 50_a had left running\nfinished 0\nend\n"), then)
        # noted before a reboot (or where the boot can't be told): the mark is from then, so nothing goes by it
        for boot in ("another-boot", "unknown"):
            out = self.sh('mkdir -p "$Q/running"; proc IDLE_QUEUE_JOB_MARK="$M"; boot_id() { echo "${BOOT:-unknown}"; }\n'
                          f'echo "{boot} $M - -" > "$Q/running/50_a.left"; ' + done, BOOT="this-boot" * (boot != "unknown"))
            self.assertEqual(out, "finished 0\nend\n", boot)
        # other things under such a name: removed, and never shown as a job's
        out = self.sh('mkdir -p "$Q/running/50_full.left/x" "$Q/running/50_empty.left"; ln -s nowhere "$Q/running/50_link.left"\n'
                      'cmd_status | grep "^left:"; ' + done + '; rm -r "$Q/running/50_full.left"')
        self.assertEqual(out, "finished 0\n50_full.left\nend\n")
        # a cancel says what it could not stop
        out = self.sh(lost.split("SILENT=")[0] + 'SILENT=124; cmd_cancel 50_a')
        self.assertNotIn("KILL", out)
        self.assertRegex(out, r"(?m)^stopped 50_a, except for process\(es\) \d+: the service manager doesn't answer")
        # the manager has it too: what carries it is left alone for good
        out = self.sh(lost + 'SILENT= MANAGER="IDLE_QUEUE_JOB_MARK=$M"; ' + done)
        self.assertNotIn("KILL", out)
        self.assertIn("LOG the service manager has the environment of 50_a", out)
        self.assertTrue(out.endswith("finished 0\nend\n"), out)

    def test_a_stop_continues_what_is_stopped_before_its_term_and_right_after_it(self) -> None:
        for paused in (True, False):
            with self.subTest(paused=paused):
                # (killed whatever the test finds: a stopped process would outlive it, and hold any pipe it has)
                other = subprocess.Popen(["sleep", "8"], start_new_session=True, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.addCleanup(other.wait)
                self.addCleanup(other.kill)
                if paused:
                    os.kill(other.pid, signal.SIGSTOP)
                    for _ in range(50):
                        if proc_state(other.pid) == "T":
                            break
                        time.sleep(0.05)
                out = self.sh(f'try 50_a "" "" {other.pid} "$(proc_start {other.pid})"')
                sent = [x for x in out.splitlines() if x.startswith("KILL")]
                # (its process group is held still around its TERM: see test_a_term_goes_out_with_the_job_held_still)
                want = {f"KILL -TERM {other.pid}", f"KILL -KILL {other.pid}", f"KILL -STOP -- -{other.pid}",
                        f"KILL -CONT -- -{other.pid}"}
                if paused:                                          # (here no signal arrives: it stays stopped)
                    want.add(f"KILL -CONT {other.pid}")
                    term = sent.index(f"KILL -TERM {other.pid}")
                    self.assertEqual(sent[term - 2:term + 3],
                                     [f"KILL -CONT {other.pid}", f"KILL -STOP -- -{other.pid}", f"KILL -TERM {other.pid}",
                                      f"KILL -CONT -- -{other.pid}", f"KILL -CONT {other.pid}"])
                    self.assertLess(term, sent.index(f"KILL -KILL {other.pid}"))
                self.assertEqual(set(sent), want)

    def test_a_record_of_another_process_gives_no_group(self) -> None:
        other = subprocess.Popen(["sleep", "5"], start_new_session=True)
        out = self.sh(f'mkdir -p "$Q/running"; s=$(proc_start {other.pid}); for start in "$s" "$(( s + 7 ))"; do\n'
                      f'echo "{other.pid} $start $(boot_id) -" > "$Q/running/50_a.pid"; read_rec 50_a; echo "pid=$REC_PID"; done')
        self.assertEqual(out.split(), [f"pid={other.pid}", "pid="])
        other.wait()

    def test_what_a_job_leaves_running_is_stopped_once(self) -> None:
        # its script has ended, and processes of it are left: a stop begins, with NQ_KILL_AFTER_S, if none had; one
        # that had begun (a preemption here) goes on as it was, with no second TERM
        watch = ('NQ_IDLE_POLL_S=0; machine_verdict() { VERDICT="" WHY="" FULL_OK=""; }; target_ok() { true; }\n'
                 'begin_stop() { echo "BEGIN $1 $2"; S_CAUSE=$1; }; kill_due() { :; }\n'
                 'n=0; stop_left() { n=$(( n + 1 )); [ "$n" -le 3 ]; }\n')
        for how, want in ((":", "BEGIN leftover 120\n"), ("S_CAUSE=preempt", "")):
            out = self.sh(watch + f'( exit 0 ) & CUR_JOB=50_a LATE="" PREEMPTED=""; {how}\n'
                          'watch_job $! $(( $(date +%s) + 60 )); echo "left=$LEFT_BEHIND rc=$JOB_RC"')
            out = "".join(x for x in out.splitlines(True) if not x.startswith("KILL -TERM"))   # (its tick, maybe)
            self.assertEqual(out, want + "left=1 rc=0\n", how)
        # and the runner says so; the job's timeout process is a backstop only, NQ_KILL_AFTER_S + 60 s past its deadline
        out = self.sh('mkdir -p "$Q/running" "$Q/logs"; SCOPES=0\n'
                      'echo \'tr "\\\\0" " " < /proc/$PPID/cmdline\' > "$Q/running/50_a.sh"\n'   # (its parent: the timeout)
                      'idle_on() { true; }; watch_job() { wait "$1"; JOB_RC=0 LEFT_BEHIND=1; }; new_mark() { return 1; }\n'
                      'run_job 50_a 60 "$Q/logs/x.log" $(( $(date +%s) + 60 )) idle 2026-12-12_000000; cat "$Q/logs/x.log"')
        self.assertIn("timeout --signal=TERM --kill-after=120 240 bash ", out)
        self.assertIn("LOG stopped what 50_a left running in the background", out)

    def test_a_job_stopped_at_its_deadline_is_recorded_so_whatever_its_own_status(self) -> None:
        # as its timeout process gave it: 124, or 137 once it had sent the KILL; a script that had ended before the
        # deadline's TERM (S_MAIN empty) keeps its own
        for own, killed, main, recorded in ((3, "", 1, 124), (143, "", 1, 124), (0, "", 1, 124), (137, 1, 1, 137),
                                            (137, "", 1, 124), (0, "", "", 0), (3, "", "", 3)):
            out = self.sh('NQ_IDLE_POLL_S=0; idle_on() { true; }; idle_check() { false; }; target_ok() { true; }\n'
                          f'begin_stop() {{ S_CAUSE=$1 S_MAIN={main}; }}\n'
                          f'kill_due() {{ if [ -n "$S_CAUSE" ]; then S_KILLED=${{S_KILLED:-{killed}}}; fi; }}\n'
                          f'( command sleep 1; exit {own} ) & CUR_JOB=50_a LATE="" PREEMPTED=""\n'
                          'watch_job $! "$(date +%s)"; echo "rc=$JOB_RC late=$LATE preempted=$PREEMPTED"')
            self.assertIn(f"rc={recorded} late=1 preempted=\n", out, (own, killed, main))

    def test_an_end_means_what_its_mark_says_whatever_its_rc(self) -> None:
        # (an end recorded with rc 0 and a mark: by a runner from 2.1.0's reviews, or by hand)
        out = self.sh('for e in "0 cancelled" "0 at-max-runtime" "0 at-window-end" "1 at-window-end" "137 at-window-end" '
                      '"0 not-started" "0" "124"; do echo "$e: $(rc_meaning $e)"; done')
        self.assertEqual(out.splitlines(), [
            "0 cancelled: cancelled (idle-queue cancel)",
            "0 at-max-runtime: stopped at its max runtime (add --max-runtime; it had started outside the window)",
            "0 at-window-end: stopped at the window's end", "1 at-window-end: stopped at the window's end",
            "137 at-window-end: killed: it did not stop after TERM at the window's end",
            "0 not-started: it never started: its systemd scope could not be made (its log has the error)", "0: ok",
            "124: exit 124, before the window's end (a timeout inside the job, or its scope stopped by the service "
            "manager: after an OOM kill, say)"])

    def test_systemd_has_nothing_to_expand_in_what_starts_a_job(self) -> None:
        # newer versions expand ${...} in a scope's arguments; older ones don't know the option that turns it off
        self.assertNotIn("${", self.sh('echo "$IN_SCOPE"'))

    def test_the_aim_is_checked_again_before_every_signal(self) -> None:
        # between the TERM and the KILL the target stops being the job's: the KILL must not be sent
        out = self.sh('cgroup_of() { if [ "$1" = $$ ]; then echo /x/me; else echo "/x/$U"; fi; }\n'
                      'job_procs() { echo 101; }\n'
                      'aim 50_a "$U" "/x/$U" "" ""; signal_job TERM; T_CG=/x/me; signal_job KILL; echo "rc $?"')
        self.assertIn("KILL -TERM 101", out)
        self.assertNotIn("KILL -KILL", out)
        self.assertIn("rc 1", out)

    def test_a_helper_is_signalled_only_while_it_is_the_runners_child(self) -> None:
        out = self.sh('command sleep 3 &\nc=$!\nkill_child $c; kill_child $c group; kill_child $PPID; kill_child ""; '
                      f'kill_child {os.getpid()} group; echo "child $c"')
        child = re.search(r"child (\d+)", out).group(1)
        self.assertEqual([x for x in out.splitlines() if x.startswith("KILL")], [f"KILL -TERM {child}"])

    def test_a_runner_that_ends_unexpectedly_stops_its_job(self) -> None:
        out = self.sh('stop_job() { echo "STOP $T_JOB $T_PGID"; }\nset_aside() { echo "ASIDE $T_JOB"; }\nmark_lost() { echo "LOST $1"; }\n'
                      'trap on_runner_exit EXIT\nCUR_JOB=50_a CUR_PID=4242 CUR_START=1\n'
                      'set -e\nfalse\necho not-reached')
        self.assertIn("LOG runner ended unexpectedly while 50_a ran; stopping it\nSTOP 50_a 4242\nASIDE 50_a\nLOST 50_a", out)
        self.assertNotIn("not-reached", out)

    def test_the_script_has_no_other_way_to_signal(self) -> None:
        fn, users = None, set()
        for line in text(NQ).splitlines():
            m = re.match(r"(\w+)\(\) \{", line)
            fn = m.group(1) if m else fn
            code = re.sub(r"(^|\s)#.*", "", line)
            if re.search(r'\bkill\s+[-"$]', code):
                users.add(fn)
            self.assertNotRegex(code, r"\b(pkill|killall|cgroup\.kill)\b")
            self.assertNotRegex(code, r"^\s*systemctl --user (stop|kill|restart)\b")
        self.assertEqual(users, {"signal_job", "kill_child"})


class MemoryVerdicts(unittest.TestCase):
    """What the runner says of a job's memory, from what the service manager says and what its runner.log records. The
    script's functions are loaded with the service manager and the log replaced; nothing here starts or signals one."""

    STUBS = ('. "$NQ" version > /dev/null\nset +e\nlog() { echo "LOG $*"; }\nsleep() { :; }\n'
             'timeout() { shift 2; "$@"; }\n'
             'systemctl() { case $2 in show) printf "ActiveState=failed\\nResult=%s\\nMemoryPeak=%s\\n" "$R" "$MP" ;;\n'
             '  reset-failed) echo "RESET $4" >> "$HOME/resets" ;; esac; }\n')

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="iq-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "config").write_text(f"NQ_DIR={self.tmp}/q\n")

    def sh(self, body: str) -> str:
        env = {**clean_env(), "HOME": str(self.tmp), "IDLE_QUEUE_CONFIG": str(self.tmp / "config"), "NQ": str(NQ)}
        r = subprocess.run(["bash", "-c", self.STUBS + body], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.stderr, "")
        return r.stdout

    def test_an_oom_kill_is_put_down_to_its_mem_only_when_it_reached_its_mem(self) -> None:
        mem = 256 << 20
        for result, peak, want in (("oom-kill", 256 << 20, "at-mem"), ("oom-kill", 252 << 20, "at-mem"),
                                   ("oom-kill", 50 << 20, "under-mem"), ("success", 256 << 20, ""),
                                   ("oom-kill", "[not set]", "under-mem")):
            with self.subTest(result=result, peak=peak):
                out = self.sh(f'rm -f "$HOME/resets"; R={result} MP="{peak}" PEAK_MEM="" JOB_OOM="" UNIT_RESULT=""\n'
                              f'unit_result u.scope {mem}; echo "oom=$JOB_OOM result=$UNIT_RESULT peak=$PEAK_MEM"\n'
                              'cat "$HOME/resets"')
                self.assertIn(f"oom={want} result={result} peak={peak if isinstance(peak, int) else ''}\n", out)
                self.assertIn("RESET u.scope", out)                  # a failed scope is reset once read

    def test_the_end_line_and_wait_tell_its_own_memory_from_file_cache_and_from_the_machines(self) -> None:
        mem = 64 << 20
        for anon, oom, note in ((3 << 20, "", "(peak memory 64 MiB, anon 3 MiB)"),
                                (mem - (1 << 20), "", "(peak memory 64 MiB, anon 63 MiB, all of its --mem)"),
                                (3 << 20, "under-mem", "(peak memory 64 MiB, anon 3 MiB; killed by the OOM killer under "
                                                       "its --mem: the machine ran short of memory)")):
            with self.subTest(anon=anon, oom=oom):
                out = self.sh(f'JOB_PAUSED=0 JOB_PEAK={mem} JOB_ANON={anon} JOB_MEM={mem} JOB_OOM={oom}\nrun_note')
                self.assertEqual(out, f" {note}\n")
        said = {"": "a total at its cap is usually file cache", "under-mem": "raising its --mem won't help",
                "at-mem": "it ran out of memory", "maybe": "it may have been killed for going over its --mem"}
        notes = {"": "peak memory 64 MiB, anon 3 MiB", "under-mem": "peak memory 64 MiB, anon 3 MiB; killed by the OOM "
                 "killer under its --mem: the machine ran short of memory", "at-mem": "peak memory 64 MiB, anon 63 MiB, all "
                 "of its --mem; out of memory: a process of it was killed at its --mem", "maybe": "peak memory 64 MiB; "
                 "perhaps out of memory: killed with its peak at its --mem"}
        for oom, note in notes.items():
            with self.subTest(oom=oom):
                out = self.sh("log_lines() { printf '%s\\n' '2026-12-15T05:00:00-05:00 start 50_a (owner: o)' "
                              f"'2026-12-15T05:10:00-05:00 end 50_a rc 137 ({note})'; }}\nnewest() {{ :; }}\n"
                              '( report 50_a 137 "" )')
                self.assertIn(said[oom], out)
                if oom != "at-mem":
                    self.assertNotIn("raise its --mem", out)
        # a job cancelled or preempted in its first minute: too soon to size anything by
        for start, advice in (("05:09:30", False), ("05:08:30", True)):
            with self.subTest(start=start):
                out = self.sh(f"log_lines() {{ printf '%s\\n' '2026-12-15T{start}-05:00 start 50_a (owner: o)' "
                              "'2026-12-15T05:10:00-05:00 end 50_a rc 143 cancelled (peak memory 64 MiB, anon 3 MiB)'; }\n"
                              'newest() { :; }\n( report 50_a 143 cancelled )')
                self.assertEqual("size its --mem" in out, advice, out)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.default_int_handler)
    unittest.main()
