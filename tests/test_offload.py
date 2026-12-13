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

    def test_falls_through_to_a_route_that_works(self) -> None:
        self.cfg["routes"] = ["ssh:no-such-host.invalid", "direct"]
        self.assertEqual(self.run_it("ask", "hi")[0], 0)


class RelayTest(Case):
    def relay(self, limit: int = 4, most: int = 50):
        offload.STATE = self.tmp / "state"
        os.environ["OFFLOAD_BACKOFF_S"] = "0.02"
        self.addCleanup(os.environ.pop, "OFFLOAD_BACKOFF_S", None)
        r = offload.Relay(offload.Api(self.cfg), "m1", limit, most)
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


class Sandbox(Case):
    def test_it_holds(self) -> None:
        self.assertEqual(offload.sandbox_problems(self.cfg), [])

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
        self.assertEqual((code, r["files"]), (0, ["M\tcalc.py"]), text)
        self.assertIn("submodules", r["notes"][0])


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

    def test_awkward_leftovers_cost_nothing(self) -> None:
        second = {"title": "second", "confidence": "proven", "repro": "echo fine"}
        for repro in ("mkdir ro; touch ro/x; chmod 555 ro", "touch .git/index.lock", "rm -rf .git; git init -q fixture",
                      "touch f; chmod 000 f", "mkfifo pipe"):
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

    def test_an_api_failure_is_not_blamed_on_the_agent(self) -> None:
        self.api.replies = [400]
        code, r, _ = self.job("review", ["call()"])
        self.assertEqual(code, 4)
        self.assertIn("HTTP 400", r["error"])

    def test_usage_is_reported(self) -> None:
        _, r, _ = self.job("review", ["call(); call()\n" + report()])
        self.assertEqual(r["usage"]["requests"], 2)
        self.assertEqual(r["usage"]["output_tokens"], 6)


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

    def test_a_check_that_hangs_is_out_of_time(self) -> None:
        offload_min = {"OFFLOAD_CHECK_SECONDS": "2"}
        brief = "STEPS=" + json.dumps([self.GOOD])
        code, r, _ = self.run_it("implement", "--repo", str(self.repo), "--brief", brief, "--minutes", "0.1", "--check",
                                 "grep -q triple calc.py && sleep 60", env=offload_min)
        self.assertEqual(code, 124)
        self.assertIn("triple", Path(r["patch"]).read_text())

    def test_files_shared_by_hard_links_are_the_agents_own(self) -> None:
        shared = self.tmp / "shared"
        shared.write_text("owner's")
        self.write(".gitignore", "deps/\n")
        step = "open('deps/a', 'w').write('changed')\n" + self.GOOD
        code, _, text = self.job("implement", [step], "--setup", f"mkdir deps; ln {shared} deps/a")
        self.assertEqual(code, 0, text)
        self.assertEqual(shared.read_text(), "owner's")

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


class Processes(Case):
    def start(self, step: str, *args: str) -> tuple[subprocess.Popen, Path]:
        """Start a review in the background, and wait until its agent has written the file `ready`."""
        (self.tmp / "config.json").write_text(json.dumps(self.cfg))
        self.write("calc.py", "def double(x):\n    return x\n")
        p = subprocess.Popen([sys.executable, str(SCRIPT), "review", "--repo", str(self.repo), "--brief",
                              "STEPS=" + json.dumps([step]), *args], env=self.env, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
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
