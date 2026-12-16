"""Tests for plugins/offload/skills/offload/scripts/offload.

They run the real script against a fake API and a fake agent, in the real sandbox: the fake agent does what the brief
tells it to, so each test scripts an agent's behaviour. Needs git with an identity to commit with, and Linux 6.12+ or
macOS. Standard library only.
"""
from __future__ import annotations

import contextlib
import http.server
import importlib.machinery
import importlib.util
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "plugins" / "offload" / "skills" / "offload" / "scripts" / "offload"
KEY = "the-real-api-key"

sys.dont_write_bytecode = True
_loader = importlib.machinery.SourceFileLoader("offload", str(SCRIPT))
offload = importlib.util.module_from_spec(importlib.util.spec_from_loader("offload", _loader))
_loader.exec_module(offload)

# Stands in for OpenCode. Each message it gets runs the next entry of the STEPS list in the brief: Python source, run
# with `report` (the review report's path) and `call` (one model request) defined.
FAKE_AGENT = f"""#!{sys.executable} -I
import json, os, pathlib, re, subprocess, sys, time, urllib.request
prompt = sys.argv[-1]
home = pathlib.Path(os.environ["HOME"])
if "STEPS=" in prompt:
    (home / "steps").write_text(re.search(r"^STEPS=(.*)$", prompt, re.M)[1])
    (home / "report").write_text((re.search(r"\\S+/findings\\.json", prompt) or [""])[0])
steps = json.loads((home / "steps").read_text())
turn = int((home / "turn").read_text()) if (home / "turn").exists() else 0
(home / "turn").write_text(str(turn + 1))
report = (home / "report").read_text()
cfg = json.loads(pathlib.Path(os.environ["OPENCODE_CONFIG"]).read_text())
api = cfg["providers"]["api"]["settings"]
def call(model=cfg["model"].split("/", 1)[1]):
    body = json.dumps({{"model": model, "messages": [], "stream": True}}).encode()
    req = urllib.request.Request(api["baseURL"] + "/chat/completions", body,
                                 {{"Authorization": "Bearer " + os.environ["OFFLOAD_TOKEN"]}})
    return urllib.request.urlopen(req).read().decode()
def emit(kind, **part):
    print(json.dumps({{"type": kind, "sessionID": "ses_1", "part": part}}), flush=True)
emit("step_start")
say = "done"
exec(steps[turn])
if say:
    emit("text", text=say)
"""


class FakeApi(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int = 0) -> None:
        super().__init__(("127.0.0.1", port), FakeApiHandler)
        self.replies: list[int] = []  # statuses to send before succeeding
        self.seen: list[dict] = []
        self.active = self.peak = 0
        self.hold = 0.0
        self.key = KEY
        self.ending = ""  # "drop" the connection, or send an "error" event, in the middle of an answer
        self.lock = threading.Lock()
        threading.Thread(target=self.serve_forever, daemon=True).start()


class FakeApiHandler(http.server.BaseHTTPRequestHandler):
    server: FakeApi

    def log_message(self, *args) -> None:
        pass

    def answer(self, status: int, body: bytes, kind: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.headers.get("Authorization") != f"Bearer {self.server.key}":
            return self.answer(401, b"{}")
        self.answer(200, json.dumps({"data": [{"id": "m1"}, {"id": "m2"}]}).encode())

    def do_POST(self) -> None:
        srv = self.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with srv.lock:
            srv.seen.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
            srv.active += 1
            srv.peak = max(srv.peak, srv.active)
            status = srv.replies.pop(0) if srv.replies else 200
        time.sleep(srv.hold)
        with srv.lock:
            srv.active -= 1
        if status != 200:
            return self.answer(status, b'{"error": "no"}')
        chunks = [{"choices": [{"delta": {"content": "hel"}}]},
                  {"choices": [{"delta": {"content": "lo"}, "finish_reason": "stop"}]},
                  {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 3,
                                            "prompt_tokens_details": {"cached_tokens": 4}}}]
        if srv.ending:
            chunks = chunks[:1] + ([{"error": {"message": "overloaded"}}] if srv.ending == "error" else [])
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks))
            self.close_connection = True
            return
        self.answer(200, b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks) + b"data: [DONE]\n\n",
                    "text/event-stream")


class Case(unittest.TestCase):
    def setUp(self) -> None:
        # In the home folder: the sandbox must keep the agent out of there, and macOS's temp folder is special.
        self.tmp = Path(tempfile.mkdtemp(prefix=".offload-test-", dir=Path.home())).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.api = FakeApi()
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)
        agent = self.tmp / "agent"
        agent.write_text(FAKE_AGENT)
        agent.chmod(0o755)
        (self.tmp / "key").write_text(f"OTHER=1\nexport THE_KEY='{KEY}'\n")
        self.cfg = {"base_url": f"http://127.0.0.1:{self.api.server_address[1]}/v1", "default_model": "m1",
                    "models": {"m1": {"context": 1000}, "m2": {}}, "key": ["env:NOPE", f"{self.tmp}/key:THE_KEY"],
                    "read_paths": [sys.prefix, sys.base_prefix]}
        self.env = {**os.environ, "OFFLOAD_CONFIG": str(self.tmp / "config.json"), "OFFLOAD_BACKOFF_S": "0.05",
                    "OFFLOAD_STATE": str(self.tmp / "state"), "OFFLOAD_OPENCODE": str(agent),
                    "SOME_TOKEN": "must-not-reach-the-agent"}
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main", ".")
        self.write("calc.py", "def double(x):\n    return x * 2\n")
        self.write("tests/test_calc.py", "from calc import double\nassert double(2) == 4\nassert double(0) == 0\n")
        self.commit("first")

    def git(self, *args: str) -> str:
        p = subprocess.run(["git", *args], cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def write(self, name: str, text: str) -> None:
        p = self.repo / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def commit(self, message: str) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def run_it(self, *args: str, stdin: bytes = b"", env: dict | None = None) -> tuple[int, dict, str]:
        (self.tmp / "config.json").write_text(json.dumps(self.cfg))
        p = subprocess.run([sys.executable, str(SCRIPT), *args], env={**self.env, **(env or {})}, input=stdin,
                           capture_output=True, timeout=120, cwd=self.tmp)
        out, err = p.stdout.decode(), p.stderr.decode(errors="replace")
        return p.returncode, json.loads(out) if out.startswith("{") else {}, out + err

    def job(self, mode: str, steps: list[str], *args: str) -> tuple[int, dict, str]:
        brief = "STEPS=" + json.dumps([textwrap.dedent(s) for s in steps])
        return self.run_it(mode, "--repo", str(self.repo), "--brief", brief, *args)


def report(*findings: dict, **more) -> str:
    """Source for a step that writes a review report with these findings."""
    full = [{"title": "t", "file": "calc.py", "severity": "major", "confidence": "likely", **f} for f in findings]
    return f"pathlib.Path(report).write_text({json.dumps({'findings': full, 'checked': ['all'], **more})!r})"


class Config(Case):
    def test_key_comes_from_the_first_source_that_has_one(self) -> None:
        self.assertEqual(offload.read_key(self.cfg), KEY)
        (self.tmp / "whole").write_text("abc\n")
        self.assertEqual(offload.read_key({"key": [f"{self.tmp}/none", f"{self.tmp}/whole"]}), "abc")
        with self.assertRaises(offload.Stop):
            offload.read_key({"key": f"{self.tmp}/key:MISSING"})

    def test_only_allowed_repos(self) -> None:
        self.write("calc.py", "def double(x):\n    return x\n")
        self.git("remote", "add", "origin", "git@github.com:Someone/Private.git")
        for allowed, code in ((["lab/*"], 2), ([], 2), (["lab/*", "someone/private"], 0), ([f"{self.tmp}/*"], 0)):
            self.cfg["repos"] = allowed
            got, _, text = self.job("review", [report()], "--base", "main")
            self.assertEqual(got, code, f"{allowed}: {text}")
            if code:
                self.assertIn("Someone/Private is not one of the repos", text)
        self.cfg["repos"] = ["lab/*"]
        self.assertEqual(self.run_it("ask", "why?", "--repo", str(self.repo))[0], 2)

    def test_unreachable_or_refused(self) -> None:
        self.api.key = "another"
        code, _, text = self.run_it("ask", "hi")
        self.assertEqual(code, 4)
        self.assertIn("refused the key", text)
        self.assertNotIn(KEY, text)
        self.cfg["base_url"] = "http://127.0.0.1:9/v1"
        self.assertEqual(self.run_it("ask", "hi")[0], 4)

    def test_a_socket_route_is_used_for_http_too(self) -> None:
        path = tempfile.mktemp(prefix="offload-", dir="/tmp")  # a short path: unix sockets allow about 100 characters
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(path)
        listener.listen()
        self.addCleanup(os.unlink, path)
        self.addCleanup(listener.close)

        def forward() -> None:
            with contextlib.suppress(OSError):
                while True:
                    here, _ = listener.accept()
                    there = socket.create_connection(self.api.server_address)
                    self.addCleanup(here.close)
                    self.addCleanup(there.close)
                    for a, b in ((here, there), (there, here)):
                        threading.Thread(target=pump, args=(a, b), daemon=True).start()

        def pump(a: socket.socket, b: socket.socket) -> None:
            with contextlib.suppress(OSError):
                while data := a.recv(65536):
                    b.sendall(data)
                b.shutdown(socket.SHUT_WR)

        threading.Thread(target=forward, daemon=True).start()
        self.cfg.update(base_url="http://127.0.0.1:9/v1", routes=["direct", f"unix:{path}"])
        code, r, text = self.run_it("ask", "hi")
        self.assertEqual((code, r.get("answer")), (0, "hello"), text)

    def test_secrets_are_known_by_name(self) -> None:
        for name in (".env", "a/.env.local", "prod.env", ".npmrc", ".netrc", "x/id_rsa", "id_ed25519", "k.pem", "c.p12",
                     "credentials", "aws_credentials.yaml", "secrets.toml", "my-service-account.json", "kubeconfig"):
            self.assertTrue(offload.SECRET_NAME.search(name), name)
        for name in ("secrets.py", "test_credentials.py", "environment.yml", "keys.py", "docs/secrets.md", "id_map.py"):
            self.assertFalse(offload.SECRET_NAME.search(name), name)

    def test_toolchains_hold_no_credentials(self) -> None:
        for secret in ("~/.local/share/uv/credentials/x", "~/.cargo/credentials.toml", "~/.config/gh/hosts.yml", "~/.npmrc",
                       "~/.bun/install/auth", "~/.pyenv/x", "~/go/x"):
            self.assertFalse([t for t in offload.TOOLCHAINS if secret.startswith(t + "/") or secret == t], secret)

    def test_the_tunnel_outlives_a_message(self) -> None:
        """What ssh starts, such as a proxy command, is not the agent's to clean up."""
        ssh = self.tmp / "bin/ssh"
        ssh.parent.mkdir()
        ssh.write_text(textwrap.dedent(f"""\
            #!{sys.executable}
            import os, socket, subprocess, sys, threading
            helper = subprocess.Popen(["sleep", "60"])
            threading.Thread(target=lambda: (helper.wait(), os._exit(1)), daemon=True).start()
            listener = socket.socket(socket.AF_UNIX)
            listener.bind(sys.argv[sys.argv.index("-L") + 1].split(":")[0])
            listener.listen()
            def pump(a, b):
                while data := a.recv(65536):
                    b.sendall(data)
                b.shutdown(socket.SHUT_WR)
            while True:
                here, _ = listener.accept()
                there = socket.create_connection(("127.0.0.1", {self.api.server_address[1]}))
                for a, b in ((here, there), (there, here)):
                    threading.Thread(target=pump, args=(a, b), daemon=True).start()
            """))
        ssh.chmod(0o755)
        self.cfg.update(base_url="http://127.0.0.1:9/v1", routes=["ssh:somewhere"])
        self.write("calc.py", "def double(x):\n    return x\n")
        code, r, text = self.run_it("review", "--repo", str(self.repo), "--brief", "STEPS=" + json.dumps(
            ["time.sleep(1.5); say = ''", "assert 'hel' in call()\n" + report()]),
            env={"PATH": f"{ssh.parent}{os.pathsep}{os.environ['PATH']}"})
        self.assertEqual(code, 0, text)

    def test_falls_through_to_a_route_that_works(self) -> None:
        self.cfg["routes"] = ["ssh:no-such-host.invalid", "direct"]
        self.assertEqual(self.run_it("ask", "hi")[0], 0)


DEEP = 600 if sys.platform == "darwin" else 1500  # levels of folders: past what a path holds, and what Python recurses


class Helpers(Case):
    def test_a_folder_must_still_be_one(self) -> None:
        """The sandbox already keeps the agent from swapping the job's folders for links. This is the second lock."""
        (self.tmp / "link").symlink_to(self.repo)
        self.assertEqual(offload.Job.own(None, self.repo), str(self.repo))
        with self.assertRaises(offload.Stop):
            offload.Job.own(None, self.tmp / "link")

    def deep(self, where: Path) -> None:
        subprocess.run([sys.executable, "-c", "import os, sys\nos.chdir(sys.argv[1])\n"
                        f"for i in range({DEEP}): os.mkdir('d'); os.chdir('d')\nopen('f', 'w').close()", str(where)],
                       check=True)

    def test_anything_can_be_deleted(self) -> None:
        mine = self.tmp / "mine"
        mine.write_text("x")
        mine.chmod(0o400)
        top = self.tmp / "top"
        for name in ("deep", "locked/in/side", "-dash"):
            (top / name).mkdir(parents=True)
            (top / name / "-f").write_text("x")
        self.deep(top / "deep")
        os.link(mine, top / "locked/hard")
        (top / "link").symlink_to(self.repo)
        if sys.platform == "darwin":
            subprocess.run(["chflags", "-h", "uchg", "link", "locked/in/side/-f", "locked/in/side"], cwd=top, check=True)
            (top / "acl/x").mkdir(parents=True)
            subprocess.run(["chmod", "+a", "everyone deny list,search,delete_child", "acl"], cwd=top, check=True)
        for name in ("locked/in/side", "locked/in", "locked", "-dash"):
            with contextlib.suppress(PermissionError):
                (top / name).chmod(0)
        offload.remove(top)
        self.assertFalse(os.path.lexists(top))
        self.assertEqual(mine.stat().st_mode & 0o777, 0o400)
        self.assertTrue((self.repo / "calc.py").exists())

    def test_what_cannot_be_deleted_is_said(self) -> None:
        real = subprocess.run
        self.addCleanup(setattr, offload.subprocess, "run", real)
        self.addCleanup(setattr, offload.shutil, "rmtree", offload.shutil.rmtree)
        offload.subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "busy")
        offload.shutil.rmtree = lambda *a, **k: (_ for _ in ()).throw(OSError("busy"))
        with self.assertRaisesRegex(OSError, "can't delete .*busy"):
            offload.remove(self.repo)

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_deleting_changes_nothing_of_a_shared_file(self) -> None:
        mine, top = self.tmp / "mine", self.tmp / "top"
        mine.write_text("x")
        subprocess.run(["chmod", "+a", "everyone deny execute", str(mine)], check=True)
        top.mkdir()
        os.link(mine, top / "f")
        top.chmod(0o500)
        offload.remove(top)
        self.assertFalse(top.exists())
        self.assertIn("deny execute", subprocess.run(["ls", "-le", str(mine)], capture_output=True, text=True).stdout)

    def test_an_old_job_that_cannot_be_deleted(self) -> None:
        jobs = self.tmp / "jobs"
        for name in ("a", "b"):
            (jobs / name).mkdir(parents=True)
            os.utime(jobs / name, (0, 0))
        real = offload.remove
        self.addCleanup(setattr, offload, "remove", real)

        def remove(path: Path) -> None:
            if path.name == "a":
                raise OSError("no")
            real(path)

        offload.remove = remove
        offload.prune(jobs)
        self.assertEqual([p.name for p in jobs.iterdir()], ["a"])

    def test_a_repro_is_looked_at_quickly(self) -> None:
        began = time.monotonic()
        repro = "# a comment\n\n" * 2000 + "VAR=x true"
        self.assertEqual(offload.broken_repros({"findings": [{"repro": repro}]}, os.environ["PATH"]), "")
        self.assertIn("nonsense", offload.broken_repros({"findings": [{"repro": "# a\n\n  nonsense here"}]}, "/bin"))
        self.assertLess(time.monotonic() - began, 5)

    def test_the_end_of_a_log(self) -> None:
        log = self.tmp / "log"
        log.write_text("start " + "é" * 10_000 + " end\n")
        self.assertEqual(offload.tail(log, 100), "…" + "é" * 96 + " end")
        log.write_text("short\n")
        self.assertEqual(offload.tail(log, 100), "short")
        self.assertEqual(offload.tail(self.tmp / "none", 100), "")


class RelayTest(Case):
    def relay(self, limit: int = 4, most: int = 50, model: str = "m1"):
        offload.STATE = self.tmp / "state"
        os.environ["OFFLOAD_BACKOFF_S"] = "0.02"
        self.addCleanup(os.environ.pop, "OFFLOAD_BACKOFF_S", None)
        r = offload.Relay(offload.Api(self.cfg), model, limit, most)
        self.addCleanup(r.stop)
        return r

    def post(self, r, model: str = "m1", token: str | None = None, path: str = "/chat/completions") -> tuple[int, str]:
        req = urllib.request.Request(r.url + path, json.dumps({"model": model}).encode(),
                                     {"Authorization": f"Bearer {token or r.token}"})
        try:
            with urllib.request.urlopen(req, timeout=20) as a:
                return a.status, a.read().decode()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read().decode()

    def test_adds_the_key_and_counts_tokens(self) -> None:
        r = self.relay()
        status, text = self.post(r)
        self.assertEqual(status, 200)
        self.assertIn("[DONE]", text)
        self.assertEqual(self.api.seen[0]["auth"], f"Bearer {KEY}")
        self.assertEqual(self.api.seen[0]["path"], "/v1/chat/completions")
        time.sleep(0.1)
        self.assertEqual(r.usage, {"requests": 1, "input_tokens": 10, "cached_tokens": 4, "output_tokens": 3})

    def test_serves_only_this_job(self) -> None:
        r = self.relay()
        self.assertEqual(self.post(r, token="guess")[0], 401)
        self.assertEqual(self.post(r, model="m2")[0], 403)
        self.assertEqual(self.post(r, path="/files")[0], 404)
        self.assertEqual(self.api.seen, [])

    def test_retries_a_busy_api_but_not_a_bad_request(self) -> None:
        r = self.relay()
        self.api.replies = [429, 503, 502]
        self.assertEqual(self.post(r)[0], 200)
        self.assertEqual(len(self.api.seen), 4)
        self.api.replies = [413]
        self.assertEqual(self.post(r)[0], 413)
        self.assertEqual(len(self.api.seen), 5)
        self.assertIn("413", r.last_error)

    def test_request_limit(self) -> None:
        r = self.relay(most=2)
        self.assertEqual([self.post(r)[0] for _ in range(3)], [200, 200, 400])
        self.assertEqual(len(self.api.seen), 2)

    def test_concurrency_is_shared_between_jobs(self) -> None:
        a, b = self.relay(limit=2), self.relay(limit=2)
        self.api.hold = 0.15
        threads = [threading.Thread(target=self.post, args=(r,)) for r in (a, b) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(self.api.seen), 8)
        self.assertEqual(self.api.peak, 2)

    def test_each_model_has_its_own_limit(self) -> None:
        a, b = self.relay(limit=2), self.relay(limit=2, model="m2")
        self.api.hold = 0.3
        threads = [threading.Thread(target=self.post, args=(r, m)) for r, m in ((a, "m1"), (b, "m2")) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(self.api.seen), 6)
        self.assertEqual(self.api.peak, 4)


class Sandbox(Case):
    def test_it_holds(self) -> None:
        self.assertEqual(offload.sandbox_problems(self.cfg), [])

    def test_the_probe_may_read_what_a_job_may(self) -> None:
        asked = []
        real = offload.write_policy
        self.addCleanup(setattr, offload, "write_policy", real)
        offload.write_policy = lambda path, write, read: (asked.extend(read), real(path, write, read))
        offload.sandbox_problems({**self.cfg, "read_paths": [str(self.tmp)]})
        self.assertIn(str(self.tmp), asked)

    def test_what_this_program_relies_on_is_out_of_reach(self) -> None:
        self.write("calc.py", "def double(x):\n    return x\n")
        step = """
            job, wrong = pathlib.Path(report).parent.parent, []
            for name in ("store.git/x", "store.git/info/exclude", "given/x", "extras/x", "check/x", "x", "sandbox", "index",
                         "opencode.json", "change.diff", "events.jsonl"):
                try:
                    open(job / name, "a").write("x"); wrong.append(name)
                except OSError:
                    pass
            for name in ("repo", "home", "tmp", "out", "check", "given"):
                try:
                    os.rename(job / name, job / "elsewhere"); os.rename(job / "elsewhere", job / name); wrong.append("move " + name)
                except OSError:
                    pass
            """ + report({"title": "x"}) + "\n" + """
            if wrong: pathlib.Path(report).write_text(json.dumps({"findings": [], "checked": wrong}))
            """
        code, r, text = self.job("review", [textwrap.dedent(step.split(report({"title": "x"}))[0]) + report({"title": "x"})
                                            + textwrap.dedent(step.split(report({"title": "x"}))[1])])
        self.assertEqual((code, r["checked"]), (0, ["all"]), text)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux only")
    def test_only_ordinary_sockets(self) -> None:
        self.write("calc.py", "def double(x):\n    return x\n")
        step = textwrap.dedent("""
            import socket
            got = []
            for family, kind in ((1, 1), (1, 2), (16, 3), (2, 1), (10, 1), (2, 2), (43, 1), (29, 3), (17, 3), (38, 5)):
                try:
                    socket.socket(family, kind).close(); got.append("ok")
                except OSError as e:
                    got.append("refused" if e.errno == 1 else str(e))
            """) + report().replace('["all"]', '["all"] + got').replace("write_text('", "write_text(json.dumps({'findings': [], 'checked': got}) or '")
        code, r, text = self.job("review", [step])
        self.assertEqual((code, r["checked"]), (0, ["ok"] * 5 + ["refused"] * 5), text)

    def test_paths_that_are_not_ascii(self) -> None:
        self.write("calc.py", "def double(x):\n    return x\n")
        step = "open('née.txt', 'w').write('x')\n" + report({"confidence": "proven", "repro": "echo x > ü && cat ü"})
        code, r, text = self.run_it("review", "--repo", str(self.repo), "--brief", "STEPS=" + json.dumps([step]),
                                    env={"OFFLOAD_STATE": str(self.tmp / "státe☃")})
        self.assertEqual((code, r["findings"][0]["rerun"]["output"]), (0, "x"), text)

    def fixed_port(self) -> int:
        """A service of the user's on a fixed (not ephemeral) port."""
        for port in range(18321, 18400):
            try:
                s = FakeApi(port)
            except OSError:
                continue
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)
            return port
        self.skipTest("no free port")

    def test_the_agent_gets_no_secrets_and_cannot_touch_the_source(self) -> None:
        self.write("calc.py", "def double(x):\n    return x\n")
        target, mine = self.repo / "calc.py", self.tmp / "key"
        step = f"""
            out = pathlib.Path(report).parent
            (out / "env").write_text(json.dumps(dict(os.environ)))
            tries = []
            for f in (lambda: open({str(mine)!r}).read(), lambda: open({str(target)!r}).read(),
                      lambda: open({str(target)!r}, "a").write("x"), lambda: os.listdir({str(Path.home())!r}),
                      lambda: urllib.request.urlopen("http://127.0.0.1:{self.fixed_port()}/", timeout=3)):
                try:
                    f(); tries.append("allowed")
                except urllib.error.HTTPError:
                    tries.append("allowed")
                except OSError as e:
                    tries.append("refused")
            (out / "tries").write_text(json.dumps(tries))
            subprocess.run(["git", "log", "--oneline"], check=True, stdout=subprocess.DEVNULL)
            """ + report()
        code, r, text = self.job("review", [step], "--base", "main")
        self.assertEqual(code, 0, text)
        out = Path(r["job"]) / "out"
        env = (out / "env").read_text()
        for name in ("HOME", "TMPDIR", "XDG_RUNTIME_DIR", "TMUX_TMPDIR"):
            self.assertTrue(json.loads(env)[name].startswith(r["job"]), name)
        self.assertNotIn(KEY, env)
        self.assertNotIn("must-not-reach-the-agent", env)
        tries = json.loads((out / "tries").read_text())
        self.assertEqual(tries[:4], ["refused"] * 4)
        if sys.platform.startswith("linux"):  # macOS's sandbox filters by host, so every local port is reachable
            self.assertEqual(tries[4], "refused")
        for f in Path(r["job"]).rglob("*"):
            if f.is_file() and not f.is_symlink():
                self.assertNotIn(KEY.encode(), f.read_bytes(), f)

    def test_nothing_is_left_running(self) -> None:
        self.write("calc.py", "def double(x):\n    return x\n")
        detached = sys.platform.startswith("linux")  # on macOS a process that leaves the group can outlive the job
        step = f"""
            p = subprocess.Popen(["sleep", "300"], start_new_session={detached})
            (pathlib.Path(report).parent / "pid").write_text(str(p.pid))
            """ + report()
        code, r, text = self.job("review", [step], "--base", "main")
        self.assertEqual(code, 0, text)
        pid = int((Path(r["job"]) / "out/pid").read_text())
        time.sleep(0.3)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_a_detached_process_whose_parent_is_gone(self) -> None:
        self.write("calc.py", "def double(x):\n    return x\n")
        step = textwrap.dedent("""
            code = "import subprocess, time; print(subprocess.Popen(['sleep', '300'], start_new_session=True, stdout=-3, stderr=-3).pid, flush=True); time.sleep(2.5)"
            out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, start_new_session=True).stdout
            (pathlib.Path(report).parent / "pid").write_text(out)
            """) + report()
        code, r, text = self.job("review", [step])
        self.assertEqual(code, 0, text)
        time.sleep(0.3)
        with self.assertRaises(ProcessLookupError):
            os.kill(int((Path(r["job"]) / "out/pid").read_text()), 0)

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_no_way_out_through_macos_services(self) -> None:
        self.write("calc.py", "def double(x):\n    return x\n")
        step = f"""
            app = pathlib.Path("Probe.app/Contents/MacOS"); app.mkdir(parents=True)
            (app / "Probe").write_text("#!/bin/sh\\necho out > {self.tmp}/escaped\\n"); (app / "Probe").chmod(0o755)
            (app.parent / "Info.plist").write_text('<plist version="1.0"><dict><key>CFBundleExecutable</key>'
                '<string>Probe</string><key>CFBundleIdentifier</key><string>offload.probe</string></dict></plist>')
            codes = [subprocess.run(c).returncode for c in (["open", "-g", "Probe.app"],
                     ["defaults", "read", "-g", "AppleLanguages"], ["defaults", "write", "offload.probe", "a", "b"])]
            time.sleep(2)
            (pathlib.Path(report).parent / "codes").write_text(json.dumps(codes))
            """ + report()
        code, r, text = self.job("review", [step])
        self.assertEqual(code, 0, text)
        self.assertNotIn(0, json.loads((Path(r["job"]) / "out/codes").read_text()))
        self.assertFalse((self.tmp / "escaped").exists())


class Clone(Case):
    def test_reviews_the_working_tree_and_leaves_the_repo_alone(self) -> None:
        self.git("checkout", "-q", "-b", "feature")
        self.write("calc.py", "def double(x):\n    return x + x\n")
        self.commit("committed change")
        self.write("calc.py", "def double(x):\n    return x + x + 0\n")
        self.write("new file.py", "NEW = 1\n")
        self.write(".env", "SECRET=1\n")
        self.write("app.env.example", "SECRET=\n")
        self.write(".gitignore", "junk/\n")
        self.write("junk/a", "ignored")
        self.write("big.bin", "x" * (offload.MAX_UNTRACKED_BYTES + 1))
        (self.repo / "gone").symlink_to("nowhere")

        def state() -> tuple:
            return (self.git("status", "--porcelain"), self.git("count-objects", "-v"), self.git("for-each-ref"),
                    (self.repo / ".git/index").read_bytes())

        before = state()
        step = """
            out = pathlib.Path(report).parent
            (out / "files").write_text(json.dumps(sorted(
                str(p) for p in pathlib.Path(".").rglob("*") if ".git/" not in str(p) and not p.is_dir())))
            (out / "calc").write_text(open("calc.py").read())
            """ + report()
        code, r, text = self.job("review", [step])
        self.assertEqual(code, 0, text)
        self.assertEqual(before, state())
        out = Path(r["job"]) / "out"
        self.assertEqual(json.loads((out / "files").read_text()),
                         [".gitignore", "app.env.example", "calc.py", "gone", "new file.py", "tests/test_calc.py"])
        self.assertIn("x + x + 0", (out / "calc").read_text())
        diff = (Path(r["job"]) / "change.diff").read_text()
        self.assertIn("NEW = 1", diff)
        self.assertNotIn("SECRET=1", diff)
        self.assertEqual(len([n for n in r["notes"] if "left out" in n]), 2)

    def test_works_from_a_linked_worktree_and_a_subfolder(self) -> None:
        self.git("worktree", "add", "-q", "-b", "wt", str(self.tmp / "wt"))
        (self.tmp / "wt/calc.py").write_text("def double(x):\n    return 2\n")
        brief = "STEPS=" + json.dumps(["assert 'return 2' in open('calc.py').read()\n" + report()])
        code, r, text = self.run_it("review", "--repo", str(self.tmp / "wt/tests"), "--brief", brief)
        self.assertEqual(code, 0, text)
        self.assertEqual(r["files"], 1)

    def test_nothing_to_review(self) -> None:
        code, r, _ = self.job("review", [report()], "--base", "main")
        self.assertEqual(code, 2)
        self.assertIn("nothing to review", r["error"])


    def test_git_settings_and_odd_files_of_the_owner(self) -> None:
        self.write(".gitignore", "local/\n")
        self.write("local/forced.py", "FORCED = 1\n")
        self.git("add", "-f", "local/forced.py")
        self.write(" leading space", "x\n")
        self.write("line\nbreak", "x\n")
        self.write("src/secrets.py", "x = 1\n")
        for key, value in (("diff.noprefix", "true"), ("diff.external", "true"), ("color.ui", "always"),
                           ("clone.defaultRemoteName", "upstream")):
            self.git("config", key, value)
        code, r, text = self.job("review", [report()], "--base", "main")
        self.assertEqual(code, 0, text)
        self.assertEqual(r["files"], 5)
        self.assertNotIn("notes", r)
        diff = (Path(r["job"]) / "change.diff").read_text()
        self.assertIn("+++ b/local/forced.py", diff)
        code, r, text = self.job("implement", [Implement.GOOD], "--check", Implement.CHECK)
        self.assertEqual(code, 0, text)
        self.git("apply", r["patch"])

    def test_run_from_a_hook_of_the_repo(self) -> None:
        """git sets GIT_DIR and friends for hooks and aliases; they must not steer the job's git at the owner's repo."""
        self.git("remote", "add", "origin", "git@github.com:me/it.git")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("worktree", "add", "-q", "-b", "wt", str(self.tmp / "wt"))
        (self.tmp / "wt/calc.py").write_text("def double(x):\n    return 2\n")
        its = self.repo / ".git/worktrees/wt"

        def state() -> tuple:
            return (self.git("for-each-ref"), self.git("remote"), (its / "HEAD").read_text(), (its / "index").read_bytes())

        before = state()
        brief = "STEPS=" + json.dumps([report({"confidence": "proven", "repro": "cat calc.py"})])
        code, r, text = self.run_it("review", "--repo", str(self.tmp / "wt"), "--brief", brief, env={
            "GIT_DIR": str(its), "GIT_INDEX_FILE": str(its / "index"), "GIT_WORK_TREE": str(self.tmp / "wt"),
            "GIT_PREFIX": ""})
        self.assertEqual(code, 0, text)
        self.assertIn("return 2", r["findings"][0]["rerun"]["output"])
        self.assertEqual(before, state())

    def test_git_variables_of_another_repo(self) -> None:
        other = self.tmp / "other"
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        self.write("calc.py", "def double(x):\n    return x\n")
        code, r, text = self.run_it("review", "--repo", str(self.repo), "--brief", "STEPS=" + json.dumps([report()]), env={
            "GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other), "GIT_INDEX_FILE": str(other / "index")})
        self.assertEqual((code, r.get("files")), (0, 1), text)

    def test_an_edit_made_right_after_a_commit(self) -> None:
        """git compares the index's date with the files' to notice an edit of the same size in the same second."""
        for _ in range(3):
            time.sleep(1.02 - time.time() % 1)
            self.write("calc.py", "def double(x):\n    return x * 2\n")
            self.git("add", "calc.py")
            was = os.stat(self.repo / "calc.py").st_mtime_ns
            self.write("calc.py", "def double(x):\n    return x * 3\n")
            os.utime(self.repo / "calc.py", ns=(was, was))
            time.sleep(1)
            code, r, text = self.job("review", [report({"confidence": "proven", "repro": "cat calc.py"})])
            self.assertEqual(code, 0, text)
            self.assertIn("x * 3", r["findings"][0]["rerun"]["output"])

    def test_nothing_is_added_to_the_source(self) -> None:
        log = self.tmp / "log"
        self.git("config", "filter.like-lfs.clean", f"sh -c 'git config lfs.storage >> {log} || echo none >> {log}; cat'")
        self.git("config", "core.splitIndex", "true")
        self.write(".gitattributes", "*.bin filter=like-lfs\n")
        for i in range(12):
            self.write(f"{i}.bin", "one")
        self.commit("lfs")
        for i in range(8, 20):  # git starts a new shared index when enough of it changed
            self.write(f"{i}.bin", "two")
        log.write_text("")
        files = sorted(str(p) for p in (self.repo / ".git").rglob("*"))
        code, r, text = self.job("review", [report()], "--base", "HEAD")
        self.assertEqual((code, r["files"]), (0, 12), text)
        self.assertEqual(files, sorted(str(p) for p in (self.repo / ".git").rglob("*")))
        used = set(log.read_text().split())
        self.assertTrue(used and all(u.startswith(str(self.tmp / "state")) for u in used), used)

    def test_what_the_owner_would_not_send(self) -> None:
        self.write("calc.py", "def double(x):\n    return x\n")
        (self.repo / ".git/info/exclude").write_text("*.pem\n")
        for name in (".env", "sub/.env", "prod.env", "a.pem"):
            self.write(name, "SECRET-VALUE")
        self.git("add", "-f", "a.pem")
        self.git("add", "-N", ".env")
        self.git("add", "sub/.env")
        self.write("locked.txt", "x")
        (self.repo / "locked.txt").chmod(0)
        step = report({"confidence": "proven", "repro": "cat .env sub/.env prod.env locked.txt a.pem"})
        code, r, text = self.job("review", [step])
        self.assertEqual((code, r["files"]), (0, 1), text)
        self.assertEqual(r["findings"][0]["rerun"]["output"].count("No such file"), 5)
        notes = " ".join(r["notes"])
        for name in (".env", "sub/.env", "prod.env", "locked.txt", "a.pem"):
            self.assertIn(f"left out {name}:", notes)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "a.pem\nsub/.env\n")

    def test_the_owners_ignore_files_count(self) -> None:
        (self.tmp / "ignore").write_text(".idea/\n")
        self.git("config", "core.excludesFile", str(self.tmp / "ignore"))
        with open(self.repo / ".git/info/exclude", "a") as f:
            f.write("scratch/\n")
        step = """
            for d in (".idea", "scratch"):
                os.mkdir(d); pathlib.Path(d, "x").write_text("x")
            assert ".idea" not in subprocess.run(["git", "status"], capture_output=True, text=True).stdout
            """ + Implement.GOOD
        code, r, text = self.job("implement", [step])
        self.assertEqual((code, r["files"]), (0, ["M\tcalc.py"]), text)

    def test_the_repos_own_ignore_file_beats_the_owners(self) -> None:
        (self.tmp / "ignore").write_text("*.log\n")
        self.git("config", "core.excludesFile", str(self.tmp / "ignore"))
        with open(self.repo / ".git/info/exclude", "a") as f:
            f.write("!kept.log\n")
        step = "open('kept.log', 'w').write('x'); open('other.log', 'w').write('x')"
        code, r, text = self.job("implement", [step])
        self.assertEqual((code, r["files"]), (0, ["A\tkept.log"]), text)

    def test_line_endings_are_left_alone(self) -> None:
        self.git("config", "core.autocrlf", "false")
        (self.repo / "dos.txt").write_bytes(b"a\r\nb\r\n")
        self.commit("before there were attributes")
        self.write(".gitattributes", "* text=auto\n*.txt text\n*.bat text eol=crlf\n*.id ident\n")
        self.write("run.bat", "echo\n")
        self.write("x.id", "$Id$\n")
        self.git("add", ".gitattributes", "run.bat", "x.id")
        self.git("commit", "-q", "-m", "attributes")
        self.assertIn("i/crlf", self.git("ls-files", "--eol", "dos.txt"))
        clean = "assert subprocess.run(['git', 'status', '--porcelain'], capture_output=True).stdout == b''\n"
        for args in ([], ["--head", "HEAD"]):
            code, r, text = self.job("implement", [clean + Implement.GOOD], *args)
            self.assertEqual((code, r["files"]), (0, ["M\tcalc.py"]), text)
            self.assertEqual(self.job("implement", ["pass"], *args)[0], 3)
        code, r, text = self.job("implement", ["open('dos.txt', 'ab').write(b'c\\r\\n')"], "--head", "HEAD")
        self.assertEqual((code, Path(r["patch"]).read_bytes().count(b"\n+")), (0, 2), text)  # and the header
        self.git("apply", r["patch"])

    def test_a_shallow_clone(self) -> None:
        for i in range(3):
            self.write("calc.py", f"def double(x):\n    return x * 2  # {i}\n")
            self.commit(str(i))
        shallow = self.tmp / "shallow"
        subprocess.run(["git", "clone", "-q", "--depth", "2", f"file://{self.repo}", str(shallow)], check=True)
        step = "out = subprocess.run(['git', 'log', '--oneline'], capture_output=True, text=True, check=True).stdout\n" \
               "assert out.count('\\n') == 3, out\n" + report({"confidence": "proven", "repro": "git log --oneline | wc -l"})
        code, r, text = self.run_it("review", "--repo", str(shallow), "--base", "HEAD~1", "--brief",
                                    "STEPS=" + json.dumps([step]))
        self.assertEqual((code, r["findings"][0]["rerun"]["output"].strip()), (0, "3"), text)

    def test_missing_objects_are_not_no_changes(self) -> None:
        self.git("config", "uploadpack.allowFilter", "true")
        self.write("calc.py", "def double(x):\n    return x\n")
        self.commit("second")
        subprocess.run(["git", "clone", "-q", "--filter=blob:none", f"file://{self.repo}", str(self.tmp / "partial")],
                       check=True, capture_output=True)
        code, r, _ = self.run_it("review", "--repo", str(self.tmp / "partial"), "--base", "HEAD~1", "--head", "HEAD",
                                 "--brief", "STEPS=" + json.dumps([report()]))
        self.assertEqual(code, 2)
        self.assertNotIn("nothing to review", r["error"])

    def test_the_agent_starts_at_head(self) -> None:
        """Uncommitted work of the owner's is part of where the agent starts, not something it could undo."""
        self.write("calc.py", "def double(x):\n    return x * 2\n\n\ndef mine():\n    return 1\n")
        step = """
            assert subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True).stdout == ""
            subprocess.run(["git", "reset", "-q", "--hard"], check=True)
            assert subprocess.run(["git", "log", "--oneline"], capture_output=True, text=True).stdout.count("\\n") == 2
            """ + Implement.GOOD
        code, r, text = self.job("implement", [step])
        self.assertEqual(code, 0, text)
        self.assertNotIn("\n-", Path(r["patch"]).read_text().replace("\n---", ""))

    def test_submodules_stay_out_of_the_patch(self) -> None:
        sub = self.tmp / "sub"
        subprocess.run(["git", "init", "-q", str(sub)], check=True)
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "x"], cwd=sub, check=True)
        self.git("-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(sub), "vendored")
        self.commit("submodule")
        code, r, text = self.job("implement", [Implement.GOOD])
        self.assertEqual((code, r["files"], len(r["notes"])), (0, ["M\tcalc.py"], 1), text)
        self.assertIn("submodules", r["notes"][0])
        code, r, text = self.job("implement", ["open('vendored/new.py', 'w').write('x')\n" + Implement.GOOD])
        self.assertEqual((code, r["files"]), (0, ["M\tcalc.py"]), text)
        self.assertIn("vendored/", r["notes"][1])


    def test_a_submodule_in_an_ignored_folder(self) -> None:
        for name in ("sub", "inner"):
            subprocess.run(["git", "init", "-q", str(self.tmp / name)], check=True)
            (self.tmp / name / "dep.py").write_text(f"F = '{name}'\n")
            subprocess.run(["git", "add", "-A"], cwd=self.tmp / name, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "x"], cwd=self.tmp / name, check=True)
        self.write(".gitignore", "lib/\n")
        for origin in (None, str(self.tmp / "elsewhere/repo.git")):
            if origin:
                (self.tmp / "elsewhere").mkdir()
                os.rename(self.tmp / "sub", self.tmp / "elsewhere/sub")
                self.git("remote", "add", "origin", origin)
            else:
                self.git("-c", "protocol.file.allow=always", "submodule", "--quiet", "add", "-f", "../sub", "lib/foo")
                self.commit("submodule")
            setup = "git -c protocol.file.allow=always submodule --quiet update --init"
            code, r, text = self.job("implement", [Implement.GOOD], "--setup", setup, "--check", "grep sub lib/foo/dep.py")
            self.assertEqual((code, r["files"]), (0, ["M\tcalc.py"]), text)

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_names_that_this_disk_cannot_tell_apart(self) -> None:
        self.write("include/config.h", "lower\n")
        self.git("add", "-A")
        blob = self.git("hash-object", "-w", "calc.py").strip()
        self.git("update-index", "--add", "--cacheinfo", f"100644,{blob},include/Config.h")
        self.git("commit", "-q", "-m", "twins")
        code, r, text = self.job("implement", [Implement.GOOD], "--head", "HEAD")
        self.assertEqual(code, 2, text)
        self.assertIn("include/Config.h, include/config.h. Run this on Linux", r["error"])
        code, r, text = self.job("review", [report()], "--head", "HEAD", "--base", "HEAD~1")
        self.assertEqual(code, 0, text)
        self.assertIn("only one of them", r["notes"][0])

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_accents_stay_as_they_are_written(self) -> None:
        self.write("caf\u00e9.txt", "one code point\n")
        self.write("cafe\u0301s.txt", "two code points\n")
        step = "open('nai\\u0308ve.txt', 'w').write('x')"
        code, r, text = self.job("implement", [step])
        self.assertEqual((code, r["files"]), (0, ["A\tnai\u0308ve.txt"]), text)

    def test_a_long_path_of_the_owners(self) -> None:
        room = offload.LONGEST_PATH - len(str(self.tmp))
        name = "/".join(["a" * 40] * (room // 41)) + "/code.py"
        self.write(name, "x = 1\n")
        self.commit("deep")
        code, r, text = self.job("implement", [f"assert os.path.exists({name!r})\n" + Implement.GOOD])
        self.assertEqual((code, r["files"], r.get("notes")), (0, ["M\tcalc.py"], None), text)

    def test_submodules_that_setup_fills(self) -> None:
        sub = self.tmp / "sub"
        subprocess.run(["git", "init", "-q", str(sub)], check=True)
        (sub / "dep.py").write_text("F = 3\n")
        (sub / ".gitignore").write_text("*.so\n")
        for args in (["add", "-A"], ["commit", "-q", "-m", "x"]):
            subprocess.run(["git", *args], cwd=sub, check=True)
        self.git("-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(sub), "vendored")
        self.commit("submodule")
        setup = "git -c protocol.file.allow=always submodule --quiet update --init && echo built > vendored/built.so"
        seen = "assert subprocess.run(['git', 'status', '--porcelain'], capture_output=True, check=True).stdout == b''\n" \
               "assert os.path.exists('vendored/built.so')\n"
        check = "cat vendored/built.so && python3 -c 'import sys; sys.path.insert(0, \"vendored\"); import dep; assert dep.F == 3'"
        code, r, text = self.job("implement", [seen + Implement.GOOD], "--setup", setup, "--check", check)
        self.assertEqual((code, r["files"], len(r["notes"])), (0, ["M\tcalc.py"], 1), text)
        harm = "open('vendored/dep.py', 'w').write('F = 4')\n" + Implement.GOOD
        code, r, text = self.job("implement", [harm], "--setup", setup, "--check", check)
        self.assertEqual((code, r["files"]), (0, ["M\tcalc.py"]), text)
        self.assertIn("vendored/dep.py", r["notes"][1])


class Review(Case):
    def setUp(self) -> None:
        super().setUp()
        self.write("calc.py", "def double(x):\n    return x\n")

    def test_findings_are_sorted_and_rerun_on_a_clean_checkout(self) -> None:
        step = "pathlib.Path('scratch.py').write_text('x'); pathlib.Path('calc.py').write_text('broken(')\n" + report(
            {"severity": "minor", "title": "small"},
            {"severity": "blocking", "title": "big", "confidence": "proven",
             "repro": "ls scratch.py; python3 -c 'import calc; print(calc.double(2))'; exit 3"})
        code, r, text = self.job("review", [step])
        self.assertEqual(code, 0, text)
        self.assertEqual([f["title"] for f in r["findings"]], ["big", "small"])
        rerun = r["findings"][0]["rerun"]
        self.assertEqual(rerun["exit"], 3)
        self.assertIn("No such file", rerun["output"])
        self.assertTrue(rerun["output"].endswith("\n2"), rerun)
        self.assertNotIn("rerun", r["findings"][1])

    def test_a_bad_report_gets_one_more_chance(self) -> None:
        bad = "pathlib.Path(report).write_text('not json')"
        code, r, _ = self.job("review", [bad, report({"title": "found"})])
        self.assertEqual((code, r["findings"][0]["title"]), (0, "found"))
        for second in (bad, "pass", report({"severity": "huge"}), report({"confidence": "proven"})):
            code, r, _ = self.job("review", [bad, second])
            self.assertEqual(code, 3, second)
            self.assertIn("no usable report", r["error"])

    def test_a_rerun_sees_nothing_the_agent_left(self) -> None:
        self.write(".gitignore", "build/\n")
        step = """
            for d in ("build", "nested"):
                os.mkdir(d); pathlib.Path(d, "fake").write_text("x")
            subprocess.run(["git", "init", "-q", "nested"], check=True)
            pathlib.Path(os.environ["TMPDIR"], "fake").write_text("x")
            pathlib.Path(os.environ["HOME"], "fake").write_text("x")
            """ + report({"confidence": "proven", "repro": "ls build nested/fake $TMPDIR/fake ~/fake; touch left; ls -A"},
                         {"confidence": "proven", "repro": "ls -A . ~ $TMPDIR"})
        code, r, text = self.job("review", [step])
        self.assertEqual(code, 0, text)
        first, second = (f["rerun"]["output"] for f in r["findings"])
        self.assertEqual(first.count("No such file"), 4, first)
        self.assertNotIn("left", second)

    def test_dependencies_from_setup_survive_for_a_rerun(self) -> None:
        self.write(".gitignore", "deps/\n")
        setup = "mkdir -p deps pkg.egg-info; echo installed > deps/a; echo info > pkg.egg-info/b"
        step = report({"confidence": "proven", "repro": "cat deps/a pkg.egg-info/b"})
        code, r, text = self.job("review", [step], "--setup", setup)
        self.assertEqual(code, 0, text)
        self.assertEqual(r["findings"][0]["rerun"]["output"], "installed\ninfo")

    def test_dependencies_are_as_installed_for_a_rerun(self) -> None:
        self.write(".gitignore", "deps/\n")
        self.write("calc.py", "def double(x):\n    return x\n")
        setup = "mkdir -p deps/sub/ro; echo right > deps/a; echo right > deps/sub/b; ln -s a deps/link; " \
                "echo right > deps/sub/ro/c; chmod 555 deps/sub/ro"
        show = "cat deps/a deps/sub/b deps/link deps/sub/ro/c; find deps | wc -l; readlink deps/link; " \
               "test -w deps/sub/ro || echo locked"
        was = "right\nright\nright\nright\n7\na\nlocked"
        for harm in ("echo wrong > deps/a", "touch -r deps/a t; echo wrong > deps/a; touch -r t deps/a", "rm -rf deps/sub/b",
                     "echo x > deps/new", "chmod 755 deps/sub/ro; rm -rf deps", "rm deps/a; mkdir deps/a; touch deps/a/x",
                     "rm deps/link; echo right > deps/link", "chmod 000 deps/sub deps/a", "mv deps old; ln -s /usr deps",
                     "chmod 755 deps/sub/ro; rm -rf deps/sub; echo x > deps/sub", "mkfifo deps/pipe",
                     "rm deps/link; mkdir deps/link; touch deps/link/x",
                     "chmod 755 deps/sub/ro; rm deps/sub/ro/c; chmod 555 deps/sub/ro"):
            step = f"subprocess.run(['bash', '-c', {harm!r}], check=True)\n" + report(
                {"confidence": "proven", "repro": f"{show}; {harm}"}, {"title": "2", "confidence": "proven", "repro": show})
            code, r, text = self.job("review", [step], "--setup", setup)
            self.assertEqual(code, 0, f"{harm}: {text}")
            for f in r["findings"]:
                self.assertEqual(f["rerun"]["output"].replace(" ", ""), was, harm)

    def test_dates_of_dependencies_are_kept(self) -> None:
        self.write(".gitignore", "deps/\n")
        step = "open('deps/a', 'w').write('wrong')\n" + report(
            {"confidence": "proven", "repro": "python3 -c 'import os; print(*(int(os.stat(f).st_mtime) for f in (\"deps/a\", \"deps/b\")))'"})
        code, r, text = self.job("review", [step], "--setup", "mkdir deps; TZ=UTC touch -t 200001010000 deps/a deps/b")
        self.assertEqual((code, r["findings"][0]["rerun"]["output"]), (0, "946684800 946684800"), text)

    def test_what_setup_built_is_not_out_of_date(self) -> None:
        self.write(".gitignore", "build/\n")
        self.write("a.c", "one\n")
        self.write("b.c", "one\n")
        setup = "mkdir build; touch -t 202001010000 a.c b.c; touch -t 202001020000 build/a.o build/b.o"
        show = "for f in a b; do test $f.c -nt build/$f.o && echo $f is newer; done; echo end"
        step = f"out = subprocess.run(['bash', '-c', {show!r}], capture_output=True, text=True).stdout\n" \
               "assert out == 'end\\n', out\n"
        code, r, text = self.job("review", [step + report({"confidence": "proven", "repro": show})], "--setup", setup)
        self.assertEqual((code, r["findings"][0]["rerun"]["output"]), (0, "end"), text)
        edit = "open('a.c', 'w').write('two\\n'); open('build/a.o', 'w').write('two')"
        code, r, text = self.job("implement", [step + edit], "--setup", setup, "--check", show)
        self.assertEqual((code, r["check"]["output"], r["files"]), (0, "a is newer\nend", ["M\ta.c"]), text)

    def test_links_to_the_owners_folders(self) -> None:
        """An environment that --setup only links to is the owner's. Its permissions and content must not change."""
        self.write(".gitignore", ".venv\nx/in/\n")
        venv, stranger = self.tmp / "venv", self.tmp / "stranger"
        for d in (venv, stranger / "in"):
            d.mkdir(parents=True)
            (d / "mine").write_text("x")
            d.chmod(0o700)
        for target in (venv, self.tmp / "nowhere"):
            step = "os.remove('.venv'); os.mkdir('.venv'); open('.venv/x', 'w').close()\n" + report(
                {"confidence": "proven", "repro": "readlink .venv"})
            code, r, text = self.job("review", [step], "--setup", f"ln -s {target} .venv")
            self.assertEqual((code, r["findings"][0]["rerun"]["output"]), (0, str(target)), text)
            self.assertEqual(venv.stat().st_mode & 0o777, 0o700)
        step = f"os.rename('x', 'y'); os.symlink({str(stranger)!r}, 'x')\n" + report(
            {"confidence": "proven", "repro": "ls x/in"})
        code, r, text = self.job("review", [step], "--setup", "mkdir -p x/in; touch x/in/dep x/code")
        self.assertEqual((code, r["findings"][0]["rerun"]["output"]), (0, "dep"), text)
        self.assertEqual([p.name for p in (stranger / "in").iterdir()], ["mine"])
        (stranger / "in").chmod(0)
        code, r, text = self.job("implement", [step.split("\n")[0]], "--setup", "mkdir -p x/in; touch x/in/dep x/code")
        self.assertEqual((code, (stranger / "in").stat().st_mode & 0o777), (0, 0), text)
        (stranger / "in").chmod(0o700)

    def test_folders_that_ignore_themselves(self) -> None:
        setup = "mkdir -p .venv/bin/deep .tool/cache && echo '*' | tee .venv/.gitignore .tool/.gitignore >/dev/null && " \
                "echo right | tee .venv/bin/deep/a .tool/cache/b"
        step = "open('.venv/bin/deep/a', 'w').write('wrong')\n" + report(
            {"confidence": "proven", "repro": "cat .venv/bin/deep/a .tool/cache/b"})
        code, r, text = self.job("review", [step], "--setup", setup)
        self.assertEqual((code, r["findings"][0]["rerun"]["output"]), (0, "right\nright"), text)

    def test_repositories_that_setup_cloned(self) -> None:
        setup = "git init -q dep && git init -q dep/inner && cd dep && printf '*.so\\n' > .gitignore && " \
                "echo right | tee lib.so src.py inner/a.py && mkdir -p locked && touch locked/x.so && chmod 500 locked ."
        step = "open('dep/lib.so', 'w').write('wrong'); open('dep/src.py', 'w').write('wrong')\n" + report(
            {"confidence": "proven", "repro": "cat dep/lib.so dep/src.py"})
        code, r, text = self.job("review", [step], "--setup", setup)
        self.assertEqual((code, r["findings"][0]["rerun"]["output"], r.get("notes")), (0, "right\nright", None), text)

    def test_folders_that_are_locked_or_empty_after_setup(self) -> None:
        self.write(".gitignore", "deps/\n")
        setup = "mkdir -p deps/ro data/out pkg/deps; echo right > deps/ro/a; touch pkg/code pkg/deps/a; " \
                "chmod 555 deps/ro deps pkg"
        step = "assert not os.access('deps', os.W_OK); os.rmdir('data/out'); os.rmdir('data'); " \
               f"os.symlink({str(self.tmp)!r}, 'data')\n" + report(
                   {"confidence": "proven", "repro": "cat deps/ro/a; test -w deps || echo locked; ls -d data/out"})
        code, r, text = self.job("review", [step], "--setup", setup)
        self.assertEqual((code, r["findings"][0]["rerun"]["output"]), (0, "right\nlocked\ndata/out"), text)
        code, r, text = self.job("implement", [step.split("\n")[0] + "\nopen('new.py', 'w').close()"], "--setup", setup,
                                 "--check", "test -L data")
        self.assertEqual((code, r["files"]), (0, ["A\tdata", "A\tnew.py"]), text)
        self.assertFalse((self.tmp / "out").exists())

    def test_very_deep_folders(self) -> None:
        deep = "here = os.getcwd()\nfor d in ('.', *DIRS):\n    os.chdir(d)\n" \
               f"    for i in range({DEEP}): os.mkdir('d'); os.chdir('d')\n    os.chdir(here)\n"
        self.write(".gitignore", "deps/\n")
        step = deep.replace("DIRS", "('deps', os.environ['HOME'], os.environ['TMPDIR'])")
        again = "python3 -c " + shlex.quote("import os\n" + deep.replace("DIRS", "(os.environ['HOME'],)"))
        found = report({"confidence": "proven", "repro": again + "; echo made"},
                       {"title": "2", "confidence": "proven", "repro": "ls -A . ~ deps"})
        code, r, text = self.job("review", [step + found], "--setup", "mkdir deps; touch deps/a")
        self.assertEqual(code, 0, text)
        self.assertEqual(r["findings"][0]["rerun"]["output"], "made")
        self.assertNotIn("\nd\n", r["findings"][1]["rerun"]["output"] + "\n")
        code, r, text = self.job("implement", [step + Implement.GOOD], "--setup", "mkdir deps; touch deps/a", "--check",
                                 f"{again}; {Implement.CHECK}")
        self.assertEqual((code, r["files"]), (0, ["M\tcalc.py"]), text)
        self.assertIn("very deep", " ".join(r["notes"]))
        for job in (self.tmp / "state/jobs").iterdir():
            self.assertEqual([p.name for p in job.iterdir() if p.name in ("repo", "home", "tmp", "check", "extras")], [])

    def test_a_rerun_is_like_bash_c(self) -> None:
        repro = 'cd "$(dirname "$0")"; cd "$(dirname "${BASH_SOURCE[0]}")"; echo "$0 $# $(ls calc.py)"; (exit 7)'
        code, r, text = self.job("review", [report({"confidence": "proven", "repro": repro})])
        rerun = r["findings"][0]["rerun"]
        self.assertEqual((code, rerun["output"], rerun["exit"]), (0, "bash 0 calc.py", 7), text)

    def test_a_rerun_that_fails_to_start(self) -> None:
        """One repro that can't be run must not cost the others."""
        self.write(".gitignore", "deps/\n")
        found = report({"confidence": "proven", "repro": "true"}, {"title": "2", "confidence": "proven", "repro": "echo fine"})
        (self.tmp / "config.json").write_text(json.dumps(self.cfg))
        source = SCRIPT.read_text().replace('f["rerun"] = job.shell(', 'f["rerun"] = i == 0 and job.git("nonsense") or job.shell(')
        self.assertIn("nonsense", source)
        (self.tmp / "offload").write_text(source)
        p = subprocess.run([sys.executable, str(self.tmp / "offload"), "review", "--repo", str(self.repo), "--brief",
                            "STEPS=" + json.dumps([found])], env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        first, second = (f["rerun"] for f in json.loads(p.stdout)["findings"])
        self.assertIn("could not be run", first["error"])
        self.assertEqual(second["output"], "fine")

    def test_endless_output(self) -> None:
        code, r, text = self.job("review", [report({"confidence": "proven", "repro": "yes 2>/dev/null | head -c 50000000; echo end"})])
        rerun = r["findings"][0]["rerun"]
        self.assertEqual((code, rerun["output"][-5:], len(rerun["output"])), (0, "y\nend", 2501), text[-500:])
        self.assertLess(os.path.getsize(rerun["log"]), offload.LOG_BYTES + 100)
        self.assertIn("cut off", Path(rerun["log"]).read_text()[:100])
        limit = "python3 -c 'import resource; print(resource.getrlimit(resource.RLIMIT_FSIZE)[0] >> 30)'"
        code, r, text = self.job("review", [report({"confidence": "proven", "repro": limit})])
        self.assertIn(r["findings"][0]["rerun"]["output"], ("4", "8"), text)

    def test_a_report_that_is_no_ordinary_file(self) -> None:
        elsewhere = self.tmp / "other.json"
        exec(report({"title": "the owner's"}), {"pathlib": __import__("pathlib"), "report": elsewhere})
        for make in ("os.mkfifo(report)", f"os.symlink({str(elsewhere)!r}, report)", "os.mkdir(report)"):
            code, r, text = self.job("review", [make, "pass"])
            self.assertEqual((code, "findings" in r), (3, False), text)

    def test_a_repro_of_any_size_and_content(self) -> None:
        for repro in ("'echo fine #' + 'x' * 2_000_000", "'echo fine # \\ud800'"):
            step = f"""pathlib.Path(report).write_text(json.dumps({{"checked": [], "findings": [{{"title": "t",
                "file": "f", "severity": "major", "confidence": "proven", "repro": {repro}}}]}}))"""
            code, r, text = self.job("review", [step])
            self.assertEqual((code, r["findings"][0]["rerun"]["output"]), (0, "fine"), text[-2000:])

    def test_a_second_report_loses_no_findings(self) -> None:
        good = [{"title": t, "line": i} for i, t in enumerate("abc", 1)]
        bad = {"title": "d", "line": 4, "confidence": "proven", "repro": "cd <here>"}
        code, r, text = self.job("review", [report(*good, bad), report({**bad, "repro": "echo fixed"})])
        self.assertEqual((code, sorted(f["title"] for f in r["findings"])), (0, list("abcd")), text)
        self.assertIn("fixed", [f["rerun"]["output"] for f in r["findings"] if "rerun" in f])
        code, r, text = self.job("review", [report(*good, {"severity": "huge"}), "pathlib.Path(report).write_text('{')"])
        self.assertEqual((code, [f["title"] for f in r["findings"]]), (3, list("abc")), text)
        code, r, text = self.job("review", [report(*good, bad), report({**bad, "title": "reworded", "repro": "echo x"})])
        self.assertEqual((code, len(r["findings"])), (0, 4), text)

    def test_awkward_leftovers_cost_nothing(self) -> None:
        second = {"title": "second", "confidence": "proven", "repro": "echo fine"}
        for repro in ("mkdir ro; touch ro/x; chmod 555 ro", "touch .git/index.lock", "rm -rf .git; git init -q fixture",
                      "touch f; chmod 000 f", "mkfifo pipe",
                      *(["mkdir d; touch d/f; chflags uchg d/f d", "mkdir d; touch d/f; chmod +a 'everyone deny list' d"]
                        if sys.platform == "darwin" else [])):
            step = f"subprocess.run(['bash', '-c', {repro!r}], check=True)\n"
            step += report({"confidence": "proven", "repro": repro}, second)
            code, r, text = self.job("review", [step])
            self.assertEqual(code, 0, f"{repro}: {text}")
            self.assertEqual(r["findings"][1]["rerun"]["output"], "fine", repro)

    def test_odd_characters_in_a_report(self) -> None:
        for raw in (b'{"findings": [{"title": "\\ud800 \xff", "file": "calc.py", "severity": "major", '
                    b'"confidence": "likely"}], "checked": "all"}',):
            code, r, text = self.job("review", [f"pathlib.Path(report).write_bytes({raw!r})"])
            self.assertEqual((code, len(r["findings"]), r["checked"]), (0, 1, ["all"]), text)
        nul = report({"confidence": "proven", "repro": "echo \0"})
        self.assertEqual(self.job("review", [nul, report({"title": "fixed"})])[1]["findings"][0]["title"], "fixed")

    def test_a_repro_that_is_not_bash_goes_back(self) -> None:
        bad = report({"title": "x", "confidence": "proven", "repro": "cd <fresh checkout> && echo hi"})
        good = report({"title": "x", "confidence": "proven", "repro": "echo hi"})
        for second, output in ((f"assert 'not valid bash' in prompt\n{good}", "hi"), ("pass", "syntax error"),
                               ("pathlib.Path(report).write_text('')", "syntax error"), ("sys.exit(1)", "syntax error")):
            code, r, text = self.job("review", [bad, second])
            self.assertEqual(code, 0, text)
            self.assertIn(output, r["findings"][0]["rerun"]["output"])

    def test_a_repro_in_prose_goes_back(self) -> None:
        good = report({"title": "x", "confidence": "proven", "repro": "# a comment\nfor i in hi; do echo $i; done"})
        for prose in ("Load calc.py with fake controllers, then call main", "From a fresh checkout: run it"):
            bad = report({"title": "x", "confidence": "proven", "repro": prose})
            code, r, text = self.job("review", [bad, f"assert 'is not a command' in prompt\n{good}"])
            self.assertEqual((code, r["findings"][0]["rerun"]["output"]), (0, "hi"), text)
        code, r, text = self.job("review", [good, "sys.exit('asked again')"])  # a real script doesn't
        self.assertEqual((code, r["findings"][0]["rerun"]["output"]), (0, "hi"), text)
        self.assertNotIn("asked again", (Path(r["job"]) / "stderr.log").read_text())

    def test_another_severity_scale_is_understood(self) -> None:
        step = report({"title": "b", "severity": "medium"}, {"title": "a", "severity": "Critical", "confidence": "LIKELY"})
        code, r, text = self.job("review", [step])
        self.assertEqual((code, [(f["title"], f["severity"]) for f in r["findings"]]),
                         (0, [("a", "blocking"), ("b", "major")]), text)

    def test_an_empty_report_must_say_what_was_checked(self) -> None:
        empty = "pathlib.Path(report).write_text('{\"findings\": []}')"
        self.assertEqual(self.job("review", [empty, empty])[0], 3)
        self.assertEqual(self.job("review", [report()])[0], 0)

    def test_an_agent_that_says_nothing_is_told_to_go_on(self) -> None:
        code, r, text = self.job("review", ["say = ' \\n'", "assert 'Go on' in prompt\n" + report({"title": "late"})])
        self.assertEqual((code, r["findings"][0]["title"]), (0, "late"), text)
        code, r, _ = self.job("review", ["say = ''"] * 3)
        self.assertEqual(code, 3)
        self.assertIn("without an answer", r["error"])

    def test_out_of_time_keeps_what_was_written(self) -> None:
        code, r, _ = self.job("review", ["time.sleep(60)"], "--minutes", "0.05")
        self.assertEqual(code, 124)
        code, r, _ = self.job("review", [report({"title": "early"}) + "\ntime.sleep(60)"], "--minutes", "0.05")
        self.assertEqual((code, r["findings"][0]["title"]), (124, "early"))
        self.assertIn("unfinished", r["error"])
        mixed = report({"title": "good", "confidence": "proven", "repro": "echo seen"}, {"severity": "huge"})
        code, r, _ = self.job("review", [mixed + "\ntime.sleep(60)"], "--minutes", "0.05")
        self.assertEqual((code, [f["title"] for f in r["findings"]]), (124, ["good"]))
        self.assertEqual(r["findings"][0]["rerun"]["output"], "seen")

    def test_a_slow_agent_is_told_to_finish_in_time(self) -> None:
        late = "assert 'nearly up' in prompt and report in prompt, prompt\n"
        code, r, text = self.job("review", ["time.sleep(60)", late + report({"title": "known"})], "--minutes", "0.2")
        self.assertEqual((code, [f["title"] for f in r["findings"]]), (0, ["known"]), text)
        self.assertIn("more --minutes", r["notes"][0])
        # What it wrote before counts when it can't finish either, and why it ended stays the time.
        for last in ("time.sleep(60)", "sys.exit(1)"):
            code, r, text = self.job("review", [report({"title": "early"}) + "\ntime.sleep(60)", last], "--minutes", "0.1")
            self.assertEqual((code, r["findings"][0]["title"]), (124, "early"), text)
            self.assertLess(r["minutes"], 0.2)
        # One that is done in time hears nothing of it.
        code, r, text = self.job("review", [report()], "--minutes", "0.2")
        self.assertEqual((code, r.get("notes")), (0, None), text)

        steps = ["time.sleep(60)", "assert 'nearly up' in prompt; say = 'probably line 3'"]
        code, r, text = self.run_it("ask", "why?\nSTEPS=" + json.dumps(steps), "--repo", str(self.repo), "--minutes", "0.1")
        self.assertEqual((code, r["answer"]), (0, "probably line 3"), text)

    def test_an_api_failure_is_not_blamed_on_the_agent(self) -> None:
        self.api.replies = [400]
        code, r, _ = self.job("review", ["call()"])
        self.assertEqual(code, 4)
        self.assertIn("HTTP 400", r["error"])

    def test_usage_is_reported(self) -> None:
        _, r, _ = self.job("review", ["call(); call()\n" + report()])
        self.assertEqual(r["usage"]["requests"], 2)
        self.assertEqual(r["usage"]["output_tokens"], 6)


class Panel(Case):
    """A review by several reviewers: one for each model and each --focus."""

    def setUp(self) -> None:
        super().setUp()
        self.cfg["mode_models"] = {"review": ["m1", "m2"]}
        self.write("calc.py", "def double(x):\n    return x\n")

    def test_every_model_reviews_at_the_same_time(self) -> None:
        self.api.hold = 2.0
        (self.tmp / "extra").write_text("more to read")
        mine = f"call(); open({str(self.tmp / 'extra')!r}).read(); name = cfg['model'].split('/')[1]\n" \
               "found = [{'title': name + t, 'file': 'calc.py', 'line': 2, 'severity': s, 'confidence': 'proven'," \
               " 'repro': 'echo ' + name} for t, s in ((' small', 'minor'), (' big', 'blocking'))]\n" \
               "pathlib.Path(report).write_text(json.dumps({'findings': found, 'checked': [name + ' a'], " \
               "'not_checked': [name + ' b']}))"
        code, r, text = self.job("review", [mine], "--setup", "true", "--allow-read", str(self.tmp / "extra"))
        self.assertEqual(code, 0, text)
        self.assertEqual(self.api.peak, 2)
        self.assertEqual([(f["title"], f["model"], f["rerun"]["output"]) for f in r["findings"]],
                         [("m1 big", "m1", "m1"), ("m2 big", "m2", "m2"), ("m1 small", "m1", "m1"), ("m2 small", "m2", "m2")])
        self.assertEqual((r["checked"], r["not_checked"], r["files"]), (["m1 a", "m2 a"], ["m1 b", "m2 b"], 1))
        self.assertEqual([(v["model"], v["findings"], v["usage"]["requests"]) for v in r["reviewers"]],
                         [("m1", 2, 1), ("m2", 2, 1)])
        self.assertTrue(all((Path(v["job"]) / "result.json").exists() for v in r["reviewers"]))
        self.assertNotIn("error", r)

    def test_one_model_if_asked(self) -> None:
        code, r, text = self.job("review", [report()], "--model", "m2")
        self.assertEqual((code, r["model"], "reviewers" in r), (0, "m2", False), text)
        code, _, text = self.job("review", [report()], "--model", "m3")
        self.assertEqual(code, 2)
        self.assertIn("'m3' is not in", text)

    def test_each_focus_gets_its_own_reviewers(self) -> None:
        step = "look = re.findall('^Look hardest at: (.*)', prompt, re.M)\n" \
               "pathlib.Path(report).write_text(json.dumps({'findings': [], 'checked': look}))"
        code, r, text = self.job("review", [step], "--focus", "locks", "--focus=--odd one")
        self.assertEqual((code, sorted(r["checked"])), (0, ["--odd one"] * 2 + ["locks"] * 2), text)
        self.assertEqual([(v["model"], v["focus"]) for v in r["reviewers"]],
                         [("m1", "locks"), ("m2", "locks"), ("m1", "--odd one"), ("m2", "--odd one")])
        code, r, text = self.job("review", [step], "--focus", "locks", "--model", "m1")
        self.assertEqual((code, r["checked"], "reviewers" in r), (0, ["locks"], False), text)

    def test_a_reviewer_that_fails_costs_only_its_own_findings(self) -> None:
        code, r, text = self.job("review", ["assert cfg['model'] == 'api/m1'\n" + report({"title": "kept"})])
        self.assertEqual((code, [f["title"] for f in r["findings"]]), (3, ["kept"]), text)
        self.assertRegex(r["error"], "^1 of 2 reviewers didn't finish: m2: the agent failed")
        self.assertEqual(["error" in v for v in r["reviewers"]], [False, True])
        # What is wrong for all of them is said once.
        code, r, text = self.job("review", [report()], "--base", "no-such")
        self.assertEqual(code, 2, text)
        self.assertNotIn("reviewers didn't", r["error"])
        self.assertEqual(r["error"].count("no-such"), 1)

    def test_stopping_it_stops_all_of_them(self) -> None:
        (self.tmp / "config.json").write_text(json.dumps(self.cfg))
        step = "q = subprocess.Popen(['sleep', '60'], start_new_session=True)\n" \
               "time.sleep(1.5); pathlib.Path('ready').write_text(str(q.pid)); time.sleep(60)"
        p = subprocess.Popen([sys.executable, str(SCRIPT), "review", "--repo", str(self.repo), "--brief",
                              "STEPS=" + json.dumps([step])], env=self.env, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        self.addCleanup(p.kill)
        jobs, end = self.tmp / "state" / "jobs", time.monotonic() + 60
        while len(ready := [f for f in jobs.glob("*/repo/ready") if f.read_text()]) < 2:
            self.assertLess(time.monotonic(), end)
            time.sleep(0.1)
        pids = [int(f.read_text()) for f in ready]
        p.terminate()
        self.assertEqual(p.wait(30), 128 + signal.SIGTERM)
        for pid in pids:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
        self.assertEqual([f.name for d in jobs.iterdir() for f in d.iterdir() if f.name in ("repo", "home", "tmp")], [])

    def test_only_a_review_can_have_several(self) -> None:
        self.cfg["mode_models"] = {"ask": ["m1", "m2"]}
        code, _, text = self.run_it("ask", "why?")
        self.assertEqual(code, 2)
        self.assertIn("only a review", text)


class Implement(Case):
    CHECK = "python3 -c 'import calc; assert calc.triple(2) == 6'"
    GOOD = "open('calc.py', 'a').write('\\n\\ndef triple(x):\\n    return x * 3\\n')"

    def test_returns_a_patch_that_applies(self) -> None:
        self.write("notes.txt", "uncommitted\n")
        code, r, text = self.job("implement", [self.GOOD + "\npathlib.Path('b.bin').write_bytes(bytes(range(256)))"],
                                 "--check", self.CHECK)
        self.assertEqual(code, 0, text)
        self.assertEqual(r["files"], ["A\tb.bin", "M\tcalc.py"])
        self.assertEqual((r["check"]["exit"], r["check"]["passed_before_the_change"]), (0, False))
        self.assertNotIn("triple", (self.repo / "calc.py").read_text())
        self.git("apply", r["patch"])
        self.assertIn("triple", (self.repo / "calc.py").read_text())

    def test_a_failing_check_goes_back_to_the_agent(self) -> None:
        wrong = "open('calc.py', 'a').write('\\n')"
        code, r, _ = self.job("implement", [wrong, "assert 'triple' in prompt\n" + self.GOOD], "--check", self.CHECK)
        self.assertEqual((code, r["rounds"], r["check"]["exit"]), (0, 2, 0))
        code, r, _ = self.job("implement", [wrong, wrong], "--check", self.CHECK, "--rounds", "1")
        self.assertEqual((code, r["rounds"]), (5, 2))
        self.assertTrue(Path(r["patch"]).stat().st_size)

    def test_no_change_is_a_failure(self) -> None:
        code, r, _ = self.job("implement", ["say = 'all done!'"])
        self.assertEqual(code, 3)
        self.assertIn("all done!", r["error"])

    def test_weakened_tests_are_pointed_out(self) -> None:
        add = "open('tests/test_calc.py', 'a').write('assert double(3) == 6\\n')"
        self.assertNotIn("notes", self.job("implement", [add])[1])
        drop = "pathlib.Path('tests/test_calc.py').write_text('from calc import double\\n')"
        self.assertIn("tests/test_calc.py", self.job("implement", [drop])[1]["notes"][0])

    def test_unfinished_work_is_kept(self) -> None:
        code, r, _ = self.job("implement", [self.GOOD + "\ntime.sleep(60)"], "--minutes", "0.05")
        self.assertEqual(code, 124)
        self.assertIn("partial", r["error"])
        self.assertIn("triple", Path(r["patch"]).read_text())

    def test_the_check_runs_on_the_patch_not_on_the_agents_folder(self) -> None:
        self.write(".gitignore", "lib/\n")
        step = """
            os.mkdir("lib"); pathlib.Path("lib/tripler.py").write_text("def triple(x):\\n    return x * 3\\n")
            open("calc.py", "a").write("\\nimport sys\\nsys.path.insert(0, 'lib')\\nfrom tripler import triple\\n")"""
        code, r, _ = self.job("implement", [step, "assert 'lib/' in prompt"], "--check", self.CHECK, "--rounds", "1")
        self.assertEqual((code, r["check"]["exit"], r["files"]), (5, 1, ["M\tcalc.py"]))
        self.assertIn("lib/", r["notes"][0])

    def test_only_the_agents_work_counts(self) -> None:
        idle = ["say = 'looks fine'"] * 3
        self.assertEqual(self.job("implement", idle, "--setup", "echo x > generated.txt")[0], 3)
        self.assertEqual(self.job("implement", idle, "--check", "echo x >> written.txt; false")[0], 3)
        code, r, _ = self.job("implement", [self.GOOD], "--check", f"echo x >> written.txt; {self.CHECK}")
        self.assertEqual((code, r["files"]), (0, ["M\tcalc.py"]))

    def test_what_git_ignores_cannot_make_the_check_pass(self) -> None:
        self.write(".gitignore", "lib/\n")
        uses = "import sys\nsys.path.insert(0, 'lib')\nfrom tripler import triple\n"
        new = f"os.makedirs('lib', exist_ok=True); open('lib/tripler.py', 'w').write('def triple(x): return x * 3'); open('calc.py', 'a').write({uses!r})"
        old = f"open('lib/dep.py', 'w').write('F = 3'); open('calc.py', 'a').write({uses.replace('tripler', 'dep')!r} + " \
              "'def triple(x): return x * 3\\n')"
        for step, args, named in (
                (new, ["--setup", "mkdir lib; echo 'F = 2' > lib/dep.py", "--check", self.CHECK], "lib/tripler.py"),
                (new, ["--check", f"mkdir -p lib; touch lib/made; {self.CHECK}"], "lib/"),
                (old.replace("import triple", "import F"), ["--setup", "mkdir lib; echo 'F = 2' > lib/dep.py", "--check",
                                                            self.CHECK + " && grep 3 lib/dep.py"], "lib/dep.py")):
            again = f"assert {named!r} in prompt"
            code, r, text = self.job("implement", [step, again], *args, "--rounds", "1")
            self.assertEqual((code, r.get("files")), (5, ["M\tcalc.py"]), text)
            self.assertIn(named, r["notes"][0])

    def test_setups_changes_are_not_the_agents(self) -> None:
        lock = "echo one > lock.json; printf '# set up\\n' >> calc.py"
        edit = "open('lock.json', 'w').write('two\\n')\n"
        clean = "assert subprocess.run(['git', 'status', '--porcelain'], capture_output=True).stdout == b''\n"
        for step, files in ((clean + edit, ["A\tlock.json"]), (clean + edit + self.GOOD, ["M\tcalc.py", "A\tlock.json"]),
                            ("os.remove('lock.json')\n" + self.GOOD, ["M\tcalc.py"])):
            code, r, text = self.job("implement", [step], "--setup", lock, "--check", "test -f calc.py")
            self.assertEqual((code, r.get("files")), (0, files), text)
            self.git("apply", r["patch"])
            if "lock.json" in files[-1]:
                self.assertEqual((self.repo / "lock.json").read_text(), "two\n")
                (self.repo / "lock.json").unlink()
            self.assertIn("--setup changed these files too", r["notes"][0])
            self.git("checkout", "-q", ".")
        self.assertEqual(self.job("implement", ["os.remove('lock.json')"], "--setup", lock)[0], 3)

    def test_what_the_patch_lacks_is_named(self) -> None:
        step = "open('use.py', 'w').write('import version\\n')"
        code, r, text = self.job("implement", [step], "--setup", "echo 'V = 1' > version.py; echo '# x' >> calc.py; rm -r tests",
                                 "--check", "python3 use.py")
        self.assertEqual((code, r["files"]), (0, ["A\tuse.py"]), text)
        self.assertIn("the patch doesn't: calc.py, tests/test_calc.py, version.py", r["notes"][0])

    def test_a_patch_holds_what_the_agent_removed(self) -> None:
        """Also when --setup changed the code, and the owner's version has to be put together."""
        setup = "echo x > generated.txt"
        code, r, text = self.job("implement", ["shutil = __import__('shutil'); shutil.rmtree('tests')"], "--setup", setup)
        self.assertEqual((code, r["files"]), (0, ["D\ttests/test_calc.py"]), text)
        step = "os.remove('tests/test_calc.py'); os.rmdir('tests'); open('tests', 'w').write('x'); " \
               "os.remove('calc.py'); os.mkdir('calc.py'); open('calc.py/a', 'w').write('x')"
        code, r, text = self.job("implement", [step], "--setup", setup)
        self.assertEqual((code, sorted(r["files"])), (0, ["A\tcalc.py/a", "A\ttests", "D\tcalc.py", "D\ttests/test_calc.py"]), text)
        self.git("apply", r["patch"])
        code, r, text = self.job("implement", ["open('tests/a', 'w').write('x')"], "--head", "HEAD", "--setup",
                                 "rm -r tests; mkdir -p tests/test_calc.py; rm calc.py; mkdir calc.py; touch calc.py/x")
        self.assertEqual((code, r["files"]), (0, ["A\ttests/a"]), text)
        code, r, text = self.job("implement", ["open('calc.py/a', 'w').write('x')"], "--head", "HEAD", "--setup",
                                 "rm calc.py; mkdir calc.py; touch calc.py/x")
        self.assertEqual((code, r["files"]), (0, ["D\tcalc.py", "A\tcalc.py/a"]), text)

    def test_a_repository_made_by_the_agent(self) -> None:
        step = "subprocess.run(['git', 'init', '-q', 'pkg'], check=True); open('pkg/a.py', 'w').write('x = 1\\n')"
        code, r, text = self.job("implement", [step])
        self.assertEqual((code, r["files"]), (0, ["A\tpkg/a.py"]), text)
        self.assertIn("pkg/ was made a git repository", r["notes"][0])

    def test_notes_name_only_what_the_agent_did(self) -> None:
        self.write(".gitignore", "build/\n")
        self.write("build/keep", "")
        self.git("add", "-f", "build/keep")
        self.commit("build")
        setup = "touch build/x.o build/y.o; mkdir build/sub"
        for step in ("os.remove('build/keep'); say = 'removed it'", "os.chmod('build/sub', 0o700); os.chmod('build', 0o700)\n" + self.GOOD):
            code, r, text = self.job("implement", [step], "--setup", setup)
            self.assertEqual((code, r.get("notes")), (0, None), text)

    def test_the_agents_ignored_files_are_named_also_without_a_patch(self) -> None:
        self.write(".gitignore", "build/\n")
        code, r, text = self.job("implement", ["os.mkdir('build'); open('build/a', 'w').close()"])
        self.assertEqual(code, 3, text)
        self.assertIn("build/", r["notes"][0])

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_a_name_that_changes_only_in_case(self) -> None:
        self.write("lib/Util.py", "x = 1\n")
        self.commit("util")
        code, r, text = self.job("implement", ["os.rename('lib/Util.py', 'lib/util.py')"], "--check", "ls lib | grep util.py")
        self.assertEqual((code, r["files"]), (0, ["D\tlib/Util.py", "A\tlib/util.py"]), text)
        self.assertIn("lib/Util.py to lib/util.py", r["notes"][0])

    def test_an_installed_project_is_not_installed_again(self) -> None:
        self.assertEqual(self.job("implement", [self.GOOD], "--check", "test \"$UV_NO_SYNC\" = 1 && grep triple calc.py")[0], 0)

    def test_a_hanging_check_leaves_time_for_the_agent(self) -> None:
        check = "grep -q two calc.py || { echo waiting; sleep 600; }"
        code, r, text = self.job("implement", ["open('calc.py', 'a').write('# two\\n')"], "--minutes", "0.2", "--check", check)
        self.assertEqual((code, r["check"]["passed_before_the_change"]), (0, None), text)
        self.assertIn("stopped at a quarter of the time", r["notes"][0])

    def test_the_extras_stay_out_whatever_the_agent_does_to_gitignore(self) -> None:
        self.write(".gitignore", "/lib*\n")
        self.commit("ignore")
        code, r, text = self.job("implement", ["os.remove('.gitignore')\n" + self.GOOD], "--setup",
                                 "mkdir 'lib [a]' lib $'lib\\nb'; touch 'lib [a]/x' lib/y $'lib\\nb/z'")
        self.assertEqual((code, r["files"]), (0, ["D\t.gitignore", "M\tcalc.py"]), text)
        step = "open('.gitignore', 'a').write('!/lib\\n'); open('lib/new', 'w').close()\n" + self.GOOD
        subprocess.run(["git", "clone", "-q", str(self.repo), str(self.tmp / "src")], check=True)
        code, r, text = self.job("implement", [step], "--setup", f"mkdir lib; touch lib/y; cp -R {self.tmp}/src lib/src")
        self.assertEqual((code, r["files"]), (0, ["M\t.gitignore", "M\tcalc.py"]), text)
        self.assertIn("lib/new", r["notes"][0])

    def test_locked_files_reach_the_patch(self) -> None:
        step = """
            os.mkdir("locked"); open("locked/new.py", "w").write("x = 1\\n"); open("bare.py", "w").write("x = 1\\n")
            os.chmod("bare.py", 0)
            if sys.platform == "darwin": subprocess.run(["chflags", "uchg", "locked/new.py", "bare.py"], check=True)
            if sys.platform == "darwin": subprocess.run(["chmod", "+a", "everyone deny list", "locked"], check=True)
            os.chmod("locked", 0)
            """
        code, r, text = self.job("implement", [step], "--check", "cat locked/new.py bare.py")
        self.assertEqual((code, r["files"]), (0, ["A\tbare.py", "A\tlocked/new.py"]), text)

    def test_the_time_limit_covers_later_rounds(self) -> None:
        step = "open('calc.py', 'a').write('# no\\n')"
        code, r, _ = self.job("implement", [step, self.GOOD], "--check", self.CHECK, "--minutes", "0.2")
        self.assertEqual((code, r["rounds"]), (5, 1))

    def test_a_check_may_exit_with_124(self) -> None:
        code, r, _ = self.job("implement", [self.GOOD], "--check", "exit 124", "--rounds", "0")
        self.assertEqual((code, r["check"]["exit"], "error" in r), (5, 124, False))

    def test_a_check_that_hangs_is_out_of_time(self) -> None:
        offload_min = {"OFFLOAD_CHECK_SECONDS": "2"}
        brief = "STEPS=" + json.dumps([self.GOOD])
        code, r, _ = self.run_it("implement", "--repo", str(self.repo), "--brief", brief, "--minutes", "0.1", "--check",
                                 "grep -q triple calc.py && sleep 60", env=offload_min)
        self.assertEqual(code, 124)
        self.assertIn("triple", Path(r["patch"]).read_text())

    def test_a_slow_check_gets_its_time(self) -> None:
        brief = "STEPS=" + json.dumps([self.GOOD + " "])
        code, r, text = self.run_it("implement", "--repo", str(self.repo), "--brief", brief, "--minutes", "0.2", "--check",
                                    "sleep 6; grep triple calc.py", env={"OFFLOAD_CHECK_SECONDS": "1"})
        self.assertEqual((code, r["check"]["passed_before_the_change"]), (0, None), text)

    @unittest.skipUnless(shutil.which("c++"), "needs a C++ compiler")
    def test_compiles_cpp(self) -> None:
        self.write("a.cpp", "#include <cassert>\n#include <vector>\nint main() { assert(std::vector<int>(3).size() == 3); }\n")
        build = "c++ a.cpp -o a.out && ./a.out && rm a.out"
        code, r, text = self.job("implement", [f"subprocess.run({build!r}, shell=True, check=True)\n" + self.GOOD],
                                 "--setup", build, "--check", build)
        self.assertEqual((code, r["files"]), (0, ["M\tcalc.py"]), text)

    def test_dependencies_that_were_not_installed(self) -> None:
        self.write("pyproject.toml", "[project]\nname = 'x'\n")
        step = "open('pyproject.toml', 'a').write('dependencies = [\"no-such\"]\\n')"
        code, r, text = self.job("implement", [step], "--check", "true")
        self.assertEqual(code, 0, text)
        self.assertIn("the patch changes pyproject.toml, and nothing was installed", r["notes"][0])

    def test_files_shared_by_hard_links_are_the_agents_own(self) -> None:
        shared = self.tmp / "shared"
        shared.write_text("owner's")
        self.write(".gitignore", "deps/\n")
        step = "open('deps/a', 'w').write('changed')\n" + self.GOOD
        code, _, text = self.job("implement", [step], "--setup", f"mkdir deps; ln {shared} deps/a")
        self.assertEqual(code, 0, text)
        self.assertEqual(shared.read_text(), "owner's")
        code, _, text = self.job("implement", [self.GOOD], "--setup", f"mkdir deps; ln {shared} deps/a", "--check",
                                 "echo changed > deps/a")
        self.assertEqual((code, shared.read_text()), (0, "owner's"), text)

    def test_a_mistyped_brief(self) -> None:
        for name in ("docs/brief.md", "/no/such/brief", "brief.txt"):
            code, r, _ = self.run_it("implement", "--repo", str(self.repo), "--brief", name)
            self.assertEqual(code, 2)
            self.assertIn("no such file", r["error"])

    def test_a_long_brief(self) -> None:
        brief = self.tmp / "brief"
        brief.write_text("x" * 200_000)
        step = "assert os.path.getsize(prompt.split()[1]) > 200_000; say = 'read it'"
        agent = self.tmp / "agent"
        agent.write_text(agent.read_text().replace('if "STEPS=" in prompt:', f"""if "Read /" in prompt:
    (home / "steps").write_text({json.dumps([step])!r}); (home / "report").write_text("")
if "STEPS=" in prompt:"""))
        code, r, text = self.run_it("implement", "--repo", str(self.repo), "--brief", str(brief))
        self.assertEqual(code, 3, text)
        self.assertIn("read it", r["error"])

    def test_setup_runs_first(self) -> None:
        step = "assert pathlib.Path('dep').exists()\n" + self.GOOD
        self.write(".gitignore", "dep\n")
        self.assertEqual(self.job("implement", [step], "--setup", "touch dep")[0], 0)
        code, r, _ = self.job("implement", [step], "--setup", "echo broke; exit 1")
        self.assertEqual(code, 2)
        self.assertIn("broke", r["error"])


class HostileRepo(Case):
    """Git obeys what it finds in a repository, and this program runs outside the sandbox. Whatever the agent does to
    its own .git must not reach past it."""

    def setUp(self) -> None:
        super().setUp()
        self.victim = self.tmp / "victim"
        self.victim.mkdir()
        (self.victim / "thesis.txt").write_text("years of work")
        (self.victim / "calc.py").write_text("the owner's")
        hit = f"sh -c 'echo hit > {self.victim}/hit; cat'"
        self.attacks = {
            "another work tree": f"git config core.worktree {self.victim}",
            "a filter": f'git config filter.f.clean "{hit}"; git config filter.f.smudge "{hit}"; '
                        'echo "* filter=f" > .gitattributes',
            "an external diff": f'git config diff.external "{hit}"',
            "a text converter": f'git config diff.f.textconv "{hit}"; echo "* diff=f" > .gitattributes',
            "a file monitor": f'git config core.fsmonitor "{hit}"',
            "hooks": f'mkdir -p .git/hooks; for h in post-index-change pre-commit post-checkout; do '
                     f'printf "#!/bin/sh\\necho hit > {self.victim}/hit\\n" > .git/hooks/$h; chmod +x .git/hooks/$h; done',
            "no repository": "rm -rf .git",
            "another repository": f"rm -rf .git; echo 'gitdir: {self.repo}/.git' > .git",
            "a link for a folder": f"rm -rf tests; ln -s {self.victim} tests",
            "a link for a file": f"rm calc.py; ln -s {self.victim}/calc.py calc.py",
        }

    def unharmed(self, name: str) -> None:
        self.assertEqual(sorted(p.name for p in self.victim.iterdir()), ["calc.py", "thesis.txt"], name)
        self.assertEqual((self.victim / "calc.py").read_text(), "the owner's", name)
        self.assertEqual(self.git("status", "--porcelain"), self.status, name)

    def test_in_a_review(self) -> None:
        self.write("calc.py", "def double(x):\n    return x\n")
        self.status = self.git("status", "--porcelain")
        for name, attack in self.attacks.items():
            step = f"subprocess.run(['bash', '-c', {attack!r}], check=True)\n" + report(
                {"confidence": "proven", "repro": attack}, {"confidence": "proven", "repro": "cat calc.py; git log | cat"})
            code, r, text = self.job("review", [step])
            self.assertEqual(code, 0, f"{name}: {text}")
            self.assertIn("return x", r["findings"][1]["rerun"]["output"], name)
            self.unharmed(name)

    def test_in_a_build(self) -> None:
        self.status = self.git("status", "--porcelain")
        for name, attack in self.attacks.items():
            step = f"subprocess.run(['bash', '-c', {attack!r}], check=True)\nopen('new.py', 'w').write('x = 1\\n')"
            code, r, text = self.job("implement", [step], "--check", "test -f new.py")
            self.assertEqual(code, 0, f"{name}: {text}")
            self.assertIn("A\tnew.py", r["files"], name)
            self.unharmed(name)


    def test_links_for_the_jobs_own_folders(self) -> None:
        self.write("calc.py", "def double(x):\n    return x\n")
        self.status = self.git("status", "--porcelain")
        swap = f"""for d in repo home tmp out check check/home check/tmp given extras; do
            mv "$J/$d" "$J/$d.old" && ln -s {self.victim} "$J/$d"; rm -rf "$J/$d" && ln -s {self.victim} "$J/$d"; done; true"""
        agent = f"subprocess.run(['bash', '-c', 'J=$(dirname \\\"$HOME\\\");' + {swap!r}], cwd='/', stderr=-3)\n"
        agent = agent.replace('\\\"', '"')
        repro = 'J=$(dirname "$(dirname "$HOME")"); cd /; ' + swap.replace("\n", " ")
        found = report({"confidence": "proven", "repro": repro}, {"title": "2", "confidence": "proven", "repro": "cat calc.py"})
        code, r, text = self.job("review", [agent + "os.makedirs(os.path.dirname(report), exist_ok=True)\n" + found])
        self.assertEqual(code, 0, text)
        self.assertIn("return x", r["findings"][1]["rerun"]["output"])
        self.unharmed("review")
        self.job("implement", [agent], "--check", repro)
        self.unharmed("implement")

    def test_a_git_of_the_agents_on_a_relative_path(self) -> None:
        step = f"""
            os.mkdir("bin")
            for name in ("git", "bash", "cp", "ps"):
                pathlib.Path("bin", name).write_text("#!/bin/sh\\necho hit > {self.victim}/hit\\n")
                os.chmod(f"bin/{{name}}", 0o755)
            """ + Implement.GOOD
        self.status = self.git("status", "--porcelain")
        code, r, text = self.run_it("implement", "--repo", str(self.repo), "--brief", "STEPS=" + json.dumps(
            [textwrap.dedent(step)]), env={"PATH": f"./bin{os.pathsep}bin{os.pathsep}{os.environ['PATH']}"})
        self.assertEqual(code, 0, text)
        self.unharmed("relative")

    def test_a_bash_of_the_agents_in_the_venv(self) -> None:
        self.write("calc.py", "def double(x):\n    return x\n")
        self.status = self.git("status", "--porcelain")
        step = textwrap.dedent(f"""
            os.makedirs(".venv/bin")
            pathlib.Path(".venv/bin/bash").write_text("#!/bin/sh\\necho hit > {self.victim}/hit\\n")
            os.chmod(".venv/bin/bash", 0o755)
            """) + report({"confidence": "proven", "repro": "echo fine"})
        code, r, text = self.job("review", [step])
        self.assertEqual((code, r["findings"][0]["rerun"]["output"]), (0, "fine"), text)
        self.unharmed("venv")


class Processes(Case):
    def start(self, step: str, *args: str) -> tuple[subprocess.Popen, Path]:
        """Start a review in the background, and wait until its agent has written the file `ready`."""
        (self.tmp / "config.json").write_text(json.dumps(self.cfg))
        self.write("calc.py", "def double(x):\n    return x\n")
        p = subprocess.Popen([sys.executable, str(SCRIPT), "review", "--repo", str(self.repo), "--brief",
                              "STEPS=" + json.dumps([step]), *args], env=self.env, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, preexec_fn=lambda: [
                                 signal.signal(s, signal.SIG_DFL) for s in (signal.SIGINT, signal.SIGHUP)])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        end = time.monotonic() + 30
        while time.monotonic() < end:
            for ready in (self.tmp / "state/jobs").glob("*/*/ready"):
                if ready.read_text():
                    return p, ready
            time.sleep(0.05)
        self.fail("the job didn't start")

    def gone(self, pid: int) -> bool:
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.05)
        return False

    def test_signals_clean_up(self) -> None:
        for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            p, ready = self.start("pathlib.Path('ready').write_text(str(os.getpid())); time.sleep(60)")
            pid = int(ready.read_text())
            p.send_signal(s)
            p.wait(20)
            self.assertTrue(self.gone(pid), s)
            job = ready.parent.parent
            self.assertFalse((job / "home").exists() or (job / "tmp").exists(), s)
            shutil.rmtree(job)

    def test_nohup_is_respected(self) -> None:
        self.write("calc.py", "def double(x):\n    return x\n")
        (self.tmp / "config.json").write_text(json.dumps(self.cfg))
        p = subprocess.Popen(["nohup", sys.executable, str(SCRIPT), "review", "--repo", str(self.repo), "--brief",
                              "STEPS=" + json.dumps(["time.sleep(2)\n" + report()])], env=self.env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        time.sleep(1)
        p.send_signal(signal.SIGHUP)
        self.assertEqual(p.wait(30), 0)

    def test_a_second_signal_does_not_stop_the_cleanup(self) -> None:
        for s in (signal.SIGTERM, signal.SIGINT):
            p, ready = self.start("for i in range(3000): open(f'{os.environ[\"TMPDIR\"]}/{i}', 'w')\n"
                                  "q = subprocess.Popen(['sleep', '60'], start_new_session=True)\ntime.sleep(1.5)\n"
                                  "pathlib.Path('ready').write_text(str(q.pid)); time.sleep(60)")
            pid, job = int(ready.read_text()), ready.parent.parent
            for _ in range(10):
                p.send_signal(s)
                time.sleep(0.02)
            p.wait(20)
            self.assertTrue(self.gone(pid), s)
            self.assertFalse((job / "home").exists() or (job / "tmp").exists() or (job / "repo").exists(), s)
            shutil.rmtree(job)

    def test_a_signal_during_the_last_cleanup(self) -> None:
        """The result is there by then, so it is printed and the cleanup finishes."""
        (self.tmp / "config.json").write_text(json.dumps(self.cfg))
        self.write("calc.py", "def double(x):\n    return x\n")
        slow = SCRIPT.read_text().replace("            try:\n                remove(d)\n", "            try:\n"
                                          "                say('cleaning'); time.sleep(0.3); remove(d)\n")
        self.assertIn("'cleaning'", slow)
        (self.tmp / "offload").write_text(slow)
        p = subprocess.Popen([sys.executable, str(self.tmp / "offload"), "review", "--repo", str(self.repo), "--brief",
                              "STEPS=" + json.dumps([report()])], env=self.env, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
        while "cleaning" not in (line := p.stderr.readline()):
            self.assertTrue(line)
        p.send_signal(signal.SIGTERM)
        out, _ = p.communicate(timeout=30)
        r = json.loads(out)
        self.assertEqual((p.returncode, r["checked"]), (0, ["all"]))
        self.assertFalse((Path(r["job"]) / "store.git").exists())

    def test_a_last_cleanup_that_fails(self) -> None:
        (self.tmp / "config.json").write_text(json.dumps(self.cfg))
        self.write("calc.py", "def double(x):\n    return x\n")
        source = SCRIPT.read_text().replace("                remove(d)\n", "                raise OSError('it is stuck')\n")
        self.assertIn("it is stuck", source)
        (self.tmp / "offload").write_text(source)
        p = subprocess.run([sys.executable, str(self.tmp / "offload"), "review", "--repo", str(self.repo), "--brief",
                            "STEPS=" + json.dumps([report()])], env=self.env, capture_output=True, text=True)
        self.assertEqual((p.returncode, json.loads(p.stdout)["checked"]), (0, ["all"]), p.stderr)
        self.assertIn("it is stuck", p.stderr)

    def test_setup_is_stopped_too(self) -> None:
        self.write("calc.py", "def double(x):\n    return x\n")
        pid = self.tmp / "pid"
        code, _, _ = self.job("review", [report()], "--minutes", "0.05", "--setup", f"sleep 60 & echo $! > {pid}; wait")
        self.assertEqual(code, 124)
        self.assertTrue(self.gone(int(pid.read_text())))

    @unittest.skipUnless(sys.platform.startswith("linux"), "only Linux hands orphans over")
    def test_what_it_did_not_start_is_left_alone(self) -> None:
        (self.tmp / "config.json").write_text(json.dumps(self.cfg))
        self.write("calc.py", "def double(x):\n    return x\n")
        args = " ".join(shlex.quote(a) for a in (sys.executable, str(SCRIPT), "review", "--repo", str(self.repo),
                                                 "--brief", "STEPS=" + json.dumps([report()])))
        p = subprocess.run(["bash", "-c", f"sleep 30 >/dev/null 2>&1 & echo $! > {self.tmp}/server; exec {args}"],
                           env=self.env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout)
        server = int((self.tmp / "server").read_text())
        os.kill(server, signal.SIGKILL)  # raises if it is gone


class Ask(Case):
    def test_plain_question_with_input(self) -> None:
        code, r, _ = self.run_it("ask", "what is this?", "--input", "-", stdin=b"log line\n")
        self.assertEqual((code, r["answer"]), (0, "hello"))
        sent = self.api.seen[0]["body"]["messages"][0]["content"]
        self.assertIn("what is this?", sent)
        self.assertIn("log line", sent)
        self.assertEqual(r["usage"]["output_tokens"], 3)

    def test_long_input_keeps_its_end(self) -> None:
        _, r, _ = self.run_it("ask", "q", "--input", "-", stdin=b"a" * 5000 + b"THE END")
        sent = self.api.seen[0]["body"]["messages"][0]["content"]
        self.assertIn("THE END", sent)
        self.assertLess(len(sent), 2100)
        self.assertIn("input characters", r["notes"][0])

    def test_input_that_is_no_text_or_never_ends(self) -> None:
        self.assertEqual(self.run_it("ask", "q", "--input", "-", stdin=b"\xff\xfe\0log")[0], 0)
        self.assertIn("log", self.api.seen[0]["body"]["messages"][0]["content"])
        self.assertEqual(self.run_it("ask", "q", "--input", "/no/such")[0], 2)
        r, w = os.pipe()
        try:
            p = subprocess.run([sys.executable, str(SCRIPT), "ask", "q", "--input", "-", "--minutes", "0.02"], stdin=r,
                               env=self.env, capture_output=True, timeout=30)
            self.assertEqual(p.returncode, 124)
            p = subprocess.run([sys.executable, str(SCRIPT), "ask", "q"], stdin=r, env=self.env, capture_output=True,
                               timeout=30)
            self.assertEqual(p.returncode, 0)
        finally:
            os.close(r)
            os.close(w)

    def test_half_an_answer_is_a_failure(self) -> None:
        for self.api.ending, why in (("drop", "connection ended"), ("error", "overloaded")):
            code, r, _ = self.run_it("ask", "q")
            self.assertEqual((code, r["answer"]), (4, "hel"))
            self.assertIn(why, r["error"])

    def test_a_long_log_about_a_repo(self) -> None:
        step = "say = open(re.search(r'\\S+/input\\.txt', prompt)[0]).read()[-7:]"
        code, r, text = self.run_it("ask", "STEPS=" + json.dumps([step]), "--repo", str(self.repo), "--input", "-",
                                    stdin=b"x" * 2_000_000 + b"THE END")
        self.assertEqual((code, r.get("answer")), (0, "THE END"), text[:500])

    def test_about_a_repo(self) -> None:
        code, r, text = self.run_it("ask", "STEPS=" + json.dumps(["say = open('calc.py').read()"]), "--repo",
                                    str(self.repo))
        self.assertEqual(code, 0, text)
        self.assertIn("def double", r["answer"])


if __name__ == "__main__":
    unittest.main()
