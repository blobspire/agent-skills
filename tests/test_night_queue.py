"""Tests for plugins/night-queue/skills/night-queue/scripts/night-queue.

They run the real script against a throwaway HOME and config, with windows a few seconds long around the current
time, so the runner's order, polling, deadline, lock, recovery and the waiter are exercised end to end; a stub idle
check, whose answer a file sets, drives idle-time runs and preemption. Linux only (GNU date, flock, timeout); standard
library only. About six minutes in all.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import os
import resource
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
NQ = REPO / "plugins" / "night-queue" / "skills" / "night-queue" / "scripts" / "night-queue"
NEEDED = ("bash", "flock", "timeout", "date", "find", "awk")


def hms(t: dt.datetime) -> str:
    return t.strftime("%H:%M:%S")


@unittest.skipUnless(sys.platform.startswith("linux") and all(shutil.which(x) for x in NEEDED),
                     "needs Linux with bash, flock, timeout and GNU date")
class NightQueue(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="nq-test-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.q = self.tmp / "q"
        self.cfg = self.tmp / "config"
        self.env = {**os.environ, "HOME": str(self.home), "NIGHT_QUEUE_CONFIG": str(self.cfg),
                    "NIGHT_QUEUE_WAIT_POLL_S": "1", "NIGHT_QUEUE_SYSTEMD_DIR": str(self.tmp / "units"),
                    "NIGHT_QUEUE_BIN_DIR": str(self.tmp / "bin")}
        self.env.pop("NIGHT_QUEUE_OWNER", None)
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
            self.fail(f"night-queue {' '.join(args)} exited {r.returncode}\nstdout:\n{r.stdout}\nstderr:\n{r.stderr}")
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

    def add(self, name: str, body: str, *extra: str) -> str:
        r = self.nq("add", str(self.job(name, body)), "--owner", "tester", "--purpose", f"test {name}", *extra)
        return r.stdout.splitlines()[0].split()[-1]

    def log(self) -> str:
        p = self.q / "runner.log"
        return p.read_text() if p.exists() else ""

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
        self.assertIn("cannot start: night-queue: the window's start and stop are the same time", self.log())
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
        b = self.add("second", 'echo "cwd=$PWD end=$NIGHT_END job=$NIGHT_QUEUE_JOB"\n', "--priority", "20")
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
        out = next((self.q / "logs").glob(f"{b}.*.log")).read_text()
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
        child = int(pidfile.read_text())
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
        self.assertIn("bg-gone", next((self.q / "logs").glob(f"{later}.*.log")).read_text())
        self.assertIn("stopped what 10_leaves left running in the background", self.log())

    def test_a_child_that_ignores_term_is_killed_at_the_window_end(self) -> None:
        self.open_for(5, kill_after=1)
        pidfile = self.tmp / "stubborn.pid"
        name = self.add("deaf", f"( trap '' TERM; exec sleep 300 ) &\necho $! > {pidfile}\nsleep 300\n")
        self.run_window()
        self.assertIn(f"end {name} rc 124 at-window-end", self.log())
        time.sleep(0.5)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pidfile.read_text()), 0)

    def test_a_kill_before_the_window_end_is_not_blamed_on_it(self) -> None:
        self.open_for(20)
        name = self.add("oom", "sleep 1\nkill -KILL $$\n")
        waiter = self.start("wait", name)
        runner = self.start("run")
        out, _ = waiter.communicate(timeout=30)
        self.assertIn(f"{name} ended rc 137 (killed by SIGKILL before the window's end", out)
        self.assertIn(f"end {name} rc 137\n", self.log())
        runner.kill()

    def test_a_job_gets_no_stdin(self) -> None:
        self.open_for(8)
        name = self.add("reader", 'read -r x; echo "read rc $?"\n')
        self.run_window()
        self.assertIn("read rc 1", next((self.q / "logs").glob(f"{name}.*.log")).read_text())

    def test_the_shebang_is_kept_with_its_flags_and_other_languages_run(self) -> None:
        self.open_for(8)
        strict = self.add("strict", "#!/bin/bash -e\nfalse\necho kept-going\n")
        py = self.add("py", "#!/usr/bin/env python3\nimport sys\nprint('python', sys.version_info[0])\n")
        self.run_window()
        self.assertIn(f"end {strict} rc 1", self.log())
        self.assertNotIn("kept-going", next((self.q / "logs").glob(f"{strict}.*.log")).read_text())
        self.assertIn(f"end {py} rc 0", self.log())
        self.assertIn("python 3", next((self.q / "logs").glob(f"{py}.*.log")).read_text())
        self.assertTrue(next((self.q / "done").glob(f"{py}.*.sh")).read_text().startswith(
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

    def test_an_odd_file_name_runs_and_does_not_stall_the_queue(self) -> None:
        self.open_for(8)
        (self.q / "queue").mkdir(parents=True)
        (self.q / "queue" / "10_a\nb.sh").write_text("echo odd\n")
        good = self.add("good", "echo good-ran\n", "--priority", "60")
        t0 = time.monotonic()
        self.run_window()
        self.assertLess(time.monotonic() - t0, 15)
        self.assertIn("end 10_a; b rc 0", self.log())     # the name can't start a line of its own in the log
        self.assertNotIn("\nb rc 0", self.log())
        self.assertIn(f"end {good} rc 0", self.log())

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
        self.assertEqual(self.log().count(f"could not move {name}.sh into running/; skipping it tonight"), 1)
        self.assertLess(cpu, 3.0, "the runner spun on an entry it could not move")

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
        self.assertIn("cannot start: night-queue: NQ_MIN_LEFT_S must be a whole number", self.log())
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
            if pidfile.exists() and pidfile.read_text().strip():
                break
            time.sleep(0.2)
        runner.send_signal(signal.SIGKILL)
        runner.wait(timeout=10)
        job_pid = int(pidfile.read_text())
        os.kill(job_pid, 0)                               # the job outlived its runner
        self.nq("status")
        self.assertNotIn("end 10_a rc lost", self.log())  # status leaves a live job alone
        later = self.add("b", f'kill -0 {job_pid} 2>/dev/null && echo a-ALIVE || echo a-gone\n', "--priority", "20")
        self.start("run")
        self.assertIn("ended rc 0", self.nq("wait", later, timeout=40).stdout)
        self.assertIn("stopping 10_a: still running, but its runner died", self.log())
        self.assertIn("a-gone", next((self.q / "logs").glob(f"{later}.*.log")).read_text())

    def test_a_runner_stopped_by_a_signal_stops_its_job(self) -> None:
        self.open_for(25)
        pidfile = self.tmp / "a.pid"
        self.add("a", f"echo $$ > {pidfile}\nsleep 300\n")
        runner = self.start("run")
        for _ in range(50):
            if pidfile.exists() and pidfile.read_text().strip():
                break
            time.sleep(0.2)
        runner.send_signal(signal.SIGTERM)
        runner.wait(timeout=10)
        time.sleep(0.5)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pidfile.read_text()), 0)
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
        self.assertLess(overrun, 5.5, f"ran {overrun:.1f}s past the stop with a 4s grace")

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
        self.assertIn("no-fd-9", next((self.q / "logs").glob(f"{name}.*.log")).read_text())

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
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        start = Path(f"/proc/{other.pid}/stat").read_text().rsplit(") ", 1)[1].split()[19]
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
        self.assertIn("cancelled (night-queue cancel)", out)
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
        self.assertIn("night-queue wait 50_ok", first.stdout)
        self.assertEqual(self.nq("add", str(ok), "--owner", "me", "--purpose", "p", check=False).returncode, 2)
        text = (self.q / "queue" / "50_ok.sh").read_text()
        self.assertIn("# owner: me\n# purpose: p\n# needs: cpu, 1 min\n", text)
        self.assertTrue(text.endswith("echo ok\n"))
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
        self.fail(f"{needle!r} is not in runner.log:\n{self.log()}")

    def wait_for_log(self, needle: str, seconds: float = 10) -> None:
        for _ in range(int(seconds * 10)):
            if needle in self.log():
                return
            time.sleep(0.1)
        self.fail(f"{needle!r} did not appear in runner.log:\n{self.log()}")

    def held_until(self) -> int:
        return int(next(ln.split()[1] for ln in (self.q / "hold").read_text().splitlines() if ln.startswith("until ")))

    def test_a_held_runner_starts_jobs_once_the_hold_ends_with_the_same_deadline(self) -> None:
        self.open_for(12)
        end = int(self.nq("window").stdout.split()[1])
        name = self.add("after", 'echo "end=$NIGHT_END"\n')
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
        self.assertIn(f"end={end}", next((self.q / "logs").glob(f"{name}.*.log")).read_text())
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
        self.assertIn(f"{first} keeps running (night-queue cancel {first} stops it)", out)
        runner.wait(timeout=40)
        self.assertIn(f"end {first} rc 0\n", self.log())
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

    def test_hold_times_resolve_inside_the_window(self) -> None:
        now = dt.datetime.now().replace(microsecond=0)
        start, stop = now + dt.timedelta(hours=1), now + dt.timedelta(hours=2)
        self.window(hms(start), hms(stop))   # opens in an hour
        # a time outside the window is refused, whether it is before the opening, after the end, or earlier today
        for outside in (now + dt.timedelta(minutes=30), now + dt.timedelta(hours=3), now - dt.timedelta(hours=1)):
            with self.subTest(until=hms(outside)):
                r = self.hold(outside, check=False)
                self.assertEqual(r.returncode, 2)
                self.assertIn(f"is outside the window; give a time inside it, or --until {hms(stop)}",
                              r.stderr.replace(f" ({hms(start)}-{hms(stop)})", ""))
        r = self.hold(start, check=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("is when the window opens", r.stderr)
        self.assertFalse((self.q / "hold").exists())
        self.hold(now + dt.timedelta(minutes=90))
        self.assertEqual(self.held_until(), int((now + dt.timedelta(minutes=90)).timestamp()))
        self.hold(stop)
        self.assertEqual(self.held_until(), int(stop.timestamp()))
        self.open_for(60)
        r = self.hold(dt.datetime.now() - dt.timedelta(seconds=20), check=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("has already passed in this window", r.stderr)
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
                   check: str | None = None, **kw) -> None:
        """Settings with a stub idle check. Its answer is the word in self.machine: idle (exit 0), hang, crash, or
        anything else (busy, exit 1). Without open_for, the window opens in two hours, so the runner is in idle mode."""
        self.machine = self.tmp / "machine"
        self.set_machine(state)
        self.checks = self.tmp / "checks.log"
        stub = self.tmp / "idle-check"
        stub.write_text("#!/bin/bash\n"
                        f'echo "$(date +%s) job=${{NIGHT_QUEUE_JOB:-}} pgid=${{NIGHT_QUEUE_JOB_PGID:-}}" >> {self.checks}\n'
                        f's=$(cat {self.machine})\n'
                        'case $s in\n'
                        '  idle) echo "nobody around"; exit 0 ;;\n'
                        '  hang) sleep 300 ;;\n'
                        '  crash) kill -HUP $$ ;;\n'
                        '  silent) exit 3 ;;\n'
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
                    "NQ_IDLE_TIMEOUT_S=2\n")

    def set_machine(self, state: str) -> None:
        tmp = self.machine.with_suffix(".tmp")
        tmp.write_text(state + "\n")
        tmp.replace(self.machine)

    def stop(self, runner: subprocess.Popen) -> None:
        runner.send_signal(signal.SIGTERM)
        runner.wait(timeout=20)

    def wait_until(self, what, seconds: float = 15, why: str = "") -> None:
        for _ in range(int(seconds * 10)):
            if what():
                return
            time.sleep(0.1)
        self.fail(f"timed out: {why}\nrunner.log:\n{self.log()}")

    def job_log(self, name: str) -> str:
        return "".join(p.read_text() for p in sorted((self.q / "logs").glob(f"{name}.*.log")))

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
        name = self.add("idle", 'echo "mode=$NIGHT_QUEUE_MODE end=$NIGHT_END start=$(date +%s)"\n',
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
        self.assertLessEqual(abs(end - start - 3600), 3)                          # NIGHT_END = start + max runtime
        status = self.nq("status").stdout
        self.assertIn("mode:    idle: outside the window", status)
        self.assertIn("idle (nobody around); idle since", status)
        self.assertIsNone(runner.poll(), "a runner with an idle check stays up")
        self.stop(runner)

    def test_a_busy_machine_preempts_the_job_which_runs_again_later_and_wait_reports_it(self) -> None:
        self.idle_setup(settle=1, kill_after=2)
        count = self.tmp / "count"
        name = self.add("resumable", f"n=$(( $(cat {count} 2>/dev/null || echo 0) + 1 )); echo $n > {count}\n"
                                     'echo "run $n mode=$NIGHT_QUEUE_MODE"\n'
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
        self.assertIn(f"job={name}", self.checks.read_text())          # the check is told which job runs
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

    def test_preemption_stops_only_the_jobs_own_processes(self) -> None:
        self.idle_setup(settle=1, kill_after=1)
        other = subprocess.Popen(["setsid", "sleep", "120"])     # someone else's process
        self.procs.append(other)
        child = self.tmp / "child.pid"
        name = self.add("tree", f"( trap '' TERM; exec sleep 300 ) & echo $! > {child}\nsleep 300\n")
        runner = self.start("run")
        self.wait_until(lambda: child.exists() and child.read_text().strip(), 15, "the job never started")
        self.set_machine("busy")
        self.wait_for_log(f"preempted {name}", 10)
        time.sleep(0.3)
        with self.assertRaises(ProcessLookupError):   # its child ignored TERM, and was killed after the grace
            os.kill(int(child.read_text()), 0)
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
        self.assertIn("night-only", (self.q / "queue" / f"{night}.sh").read_text())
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
        name = self.add("night", 'echo "mode=$NIGHT_QUEUE_MODE end=$NIGHT_END"\n', "--max-runtime", "1h")
        runner = self.start("run")
        self.wait_for_log(f"end {name} rc 0", 10)
        self.assertIn(f"mode=window end={end}", self.job_log(name))   # the window's end, not start + max runtime
        self.assertIn("mode:    window: jobs start while the idle check passes", self.nq("status").stdout)
        self.stop(runner)

    def test_inside_the_window_a_busy_check_holds_jobs_back_and_preempts_them(self) -> None:
        self.idle_setup(open_for=60, settle=2, state="busy", kill_after=1)
        count = self.tmp / "count"
        name = self.add("night", f"n=$(( $(cat {count} 2>/dev/null || echo 0) + 1 )); echo $n > {count}\n"
                                 'echo "run $n mode=$NIGHT_QUEUE_MODE"\n[ "$n" -ge 2 ] && exit 0\nsleep 300\n')
        runner = self.start("run")
        self.wait_for_log("idle check: busy (someone is busy)", 10)
        time.sleep(2)
        self.assertNotIn(f"start {name}", self.log())
        self.set_machine("idle")
        self.wait_until(lambda: count.exists(), 15, "the job never started")
        # the check said busy just now, so the settle applies inside the window too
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
        self.wait_until(lambda: self.log().count("runner up (night-queue") == 2, 10, "it did not come back")
        name = self.add("after", 'echo "mode=$NIGHT_QUEUE_MODE"\n')
        self.wait_for_log(f"end {name} rc 0", 15)
        self.assertIn("mode=idle", self.job_log(name))
        self.assertIsNone(runner.poll())
        self.stop(runner)
        self.assertIn("runner stopped by a signal", self.log())

    def test_install_with_an_idle_check(self) -> None:
        stub = self.tmp / "check"
        stub.write_text("#!/bin/sh\necho all quiet\n")
        stub.chmod(0o755)
        r = self.nq("install", "--dir", str(self.q), "--idle-check", str(stub), "--idle-settle", "20m", "--no-enable")
        self.assertIn("idle check: idle now (all quiet)", r.stdout)
        self.assertIn("idle check: " + str(stub) + ", settle 20m", r.stdout)
        service = (self.tmp / "units" / "night-queue.service").read_text()
        timer = (self.tmp / "units" / "night-queue.timer").read_text()
        self.assertIn("TimeoutStartSec=infinity", service)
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
        self.assertIn(str(stub), self.cfg.read_text())             # a refused install changes nothing
        self.assertEqual(self.nq("install", "--idle-settle", "soon", "--no-enable", check=False).returncode, 2)
        self.nq("install", "--idle-check", "", "--no-enable")      # '' removes it: the window-only units again
        self.assertNotIn("OnUnitInactiveSec", (self.tmp / "units" / "night-queue.timer").read_text())
        self.assertRegex((self.tmp / "units" / "night-queue.service").read_text(), r"TimeoutStartSec=\d+s")
        self.assertIn("mode:    off", self.nq("status").stdout)

    # -- install ---------------------------------------------------------------------------------------------------
    def test_install_writes_settings_units_and_the_command(self) -> None:
        r = self.nq("install", "--start", "00:00", "--stop", "07:50", "--dir", str(self.q), "--policy",
                    "lab research only", "--memory-max", "40G", "--no-enable")
        self.assertIn("not enabled", r.stdout)
        service = (self.tmp / "units" / "night-queue.service").read_text()
        timer = (self.tmp / "units" / "night-queue.timer").read_text()
        self.assertIn(f'ExecStart="{self.tmp}/bin/night-queue" run', service)
        self.assertIn("MemoryMax=40G", service)
        self.assertIn(f"TimeoutStartSec={7 * 3600 + 50 * 60 + 3600 + 900}s", service)  # an hour for a DST night
        self.assertIn("OnStartupSec=2min", timer)
        self.assertIn("OnCalendar=*-*-* 00:00", timer)
        self.assertIn("Persistent=true", timer)
        self.assertTrue(os.access(self.tmp / "bin" / "night-queue", os.X_OK))
        # a second install without flags keeps the settings, and the installed copy can reinstall itself
        self.env["NIGHT_QUEUE_CONFIG"] = str(self.cfg)
        with self.cfg.open("a") as f:
            f.write("NQ_MIN_LEFT_S=1800\nNQ_KILL_AFTER_S=30\nNQ_POLL_S=20\n")
        subprocess.run([str(self.tmp / "bin" / "night-queue"), "install", "--stop", "06:30", "--no-enable"],
                       env=self.env, check=True, capture_output=True, text=True)
        cfg = subprocess.run(["bash", "-c", '. "$1"; printf "%s|%s|%s|%s" "$NQ_STOP" "$NQ_POLICY" "$NQ_DIR" "$NQ_MEMORY_MAX"',
                              "_", str(self.cfg)], check=True, capture_output=True, text=True).stdout
        self.assertEqual(cfg, f"06:30|lab research only|{self.q}|40G")
        kept = subprocess.run(["bash", "-c", '. "$1"; echo "$NQ_MIN_LEFT_S $NQ_KILL_AFTER_S $NQ_POLL_S"', "_",
                               str(self.cfg)], check=True, capture_output=True, text=True).stdout.split()
        self.assertEqual(kept, ["1800", "30", "20"])
        self.assertEqual(self.nq("install", "--nice", "100", "--no-enable", check=False).returncode, 2)
        self.assertEqual(self.nq("install", "--start", "1:00", "--no-enable", check=False).returncode, 2)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.default_int_handler)
    unittest.main()
