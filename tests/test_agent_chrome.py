"""Tests for plugins/agent-chrome/skills/agent-chrome/scripts/agent-chrome.

They run the real script against a throwaway HOME, with stand-ins on PATH for systemctl, ssh, the VNC server and Chrome
that record how they were called. The guard and the viewer side run anywhere; `install` needs Linux. Nothing here
starts a display or a browser. Standard library only.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
AC = REPO / "plugins" / "agent-chrome" / "skills" / "agent-chrome" / "scripts" / "agent-chrome"
PIN = "aaaaaaaa-1111-4222-8333-444444444444"
LINUX = sys.platform.startswith("linux")

# Stand-ins. $CALLS is a log of every call; files in $STATE switch their behaviour.
SYSTEMCTL = """#!/bin/sh
echo "systemctl $*" >> "$CALLS"
case "$*" in
  *is-active*--quiet*) [ ! -e "$STATE/down" ] ;;
  *is-active*) if [ -e "$STATE/down" ]; then echo inactive; exit 3; else echo active; fi ;;
esac
"""
# ssh: the connection is up once `-M` has run, until `-O exit`. Ports listed in $STATE/busy can't be forwarded.
SSH = """#!/bin/sh
echo "ssh $*" >> "$CALLS"
case "$*" in
  *"-O check"*) [ -e "$STATE/up" ] ;;
  *"-O exit"*) rm "$STATE/up" ;;
  *"-O forward"*) for p in $(cat "$STATE/busy" 2>/dev/null); do case "$*" in *":$p:"*) exit 255 ;; esac; done ;;
  *" -M "*) if [ -e "$STATE/refuse" ]; then echo "Permission denied" >&2; exit 255; fi; touch "$STATE/up" ;;
  *viewer-info*) echo "Welcome to the machine"; cat "$STATE/answer" ;;
esac
"""


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ac-test-"))
        self.home, self.state, self.stubs = self.tmp / "home", self.tmp / "state", self.tmp / "stubs"
        for d in (self.home, self.state, self.stubs):
            d.mkdir()
        self.calls_file = self.tmp / "calls"
        self.calls_file.touch()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("XDG_", "AGENT_CHROME_"))}
        self.env.update(HOME=str(self.home), PATH=f"{self.stubs}:{os.environ['PATH']}", STATE=str(self.state),
                        CALLS=str(self.calls_file), XDG_RUNTIME_DIR=str(self.tmp))
        self.stub("systemctl", SYSTEMCTL)
        self.stub("ssh", SSH)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def stub(self, name: str, body: str) -> None:
        (self.stubs / name).write_text(body)
        (self.stubs / name).chmod(0o755)

    def ac(self, *args: str, stdin: str = "", **env: str) -> subprocess.CompletedProcess:
        return subprocess.run([str(AC), *args], env={**self.env, **env}, input=stdin, capture_output=True, text=True,
                              timeout=60)

    def calls(self) -> list[str]:
        out = self.calls_file.read_text().splitlines()
        self.calls_file.write_text("")
        return out

    def configure(self, **kw: str) -> None:
        d = self.home / ".config" / "agent-chrome"
        d.mkdir(parents=True, exist_ok=True)
        (d / "config").write_text("".join(f"{k}={v}\n" for k, v in {"AC_DISPLAY": "20", **kw}.items()))


class Guard(Base):
    def guard(self, tool: str, **tool_input) -> subprocess.CompletedProcess:
        return self.ac("guard", stdin=json.dumps({"tool_name": f"mcp__claude-in-chrome__{tool}",
                                                  "tool_input": tool_input}))

    def test_allows_ordinary_tools_only_while_chrome_runs(self) -> None:
        self.configure()
        self.assertEqual(self.guard("navigate", url="https://example.com").returncode, 0)
        (self.state / "down").touch()
        r = self.guard("navigate", url="https://example.com")
        self.assertEqual(r.returncode, 2)
        self.assertIn("isn't running", r.stderr)

    def test_only_the_pinned_browser_can_be_selected(self) -> None:
        self.configure()
        self.assertEqual(self.guard("select_browser", deviceId=PIN).returncode, 2, "nothing pinned yet")
        self.assertEqual(self.ac("pin", PIN).returncode, 0)
        self.assertEqual(self.guard("select_browser", deviceId=PIN).returncode, 0)
        self.assertEqual(self.guard("select_browser", deviceId="bbbbbbbb-2222").returncode, 2)
        self.assertEqual(self.guard("select_browser", deviceId=PIN + "x").returncode, 2)
        self.assertEqual(self.guard("select_browser").returncode, 2)
        self.assertEqual(self.guard("switch_browser").returncode, 2)

    def test_a_batch_cannot_select_a_browser(self) -> None:
        self.configure(AC_DEVICE=PIN)
        self.assertEqual(self.guard("browser_batch", actions=[{"name": "navigate"}]).returncode, 0)
        for name in ("select_browser", "switch_browser", "mcp__claude-in-chrome__select_browser"):
            self.assertEqual(self.guard("browser_batch", actions=[{"name": name}]).returncode, 2, name)

    def test_page_text_cannot_pose_as_the_tool_name(self) -> None:
        self.configure()
        text = '"tool_name": "mcp__claude-in-chrome__navigate"'
        raw = json.dumps({"tool_input": {"text": text}, "tool_name": "mcp__claude-in-chrome__switch_browser"})
        self.assertEqual(self.ac("guard", stdin=raw).returncode, 2)

    def test_blocks_when_it_cannot_tell(self) -> None:
        self.assertEqual(self.guard("navigate").returncode, 2, "not installed")
        self.configure()
        self.assertEqual(self.ac("guard", stdin="").returncode, 2)

    def test_pin_refuses_what_is_not_an_id(self) -> None:
        self.configure()
        for bad in ("", "x", "a b c d e f g h", "$(touch pwned)"):
            self.assertEqual(self.ac("pin", bad).returncode, 2, bad)


class Viewer(Base):
    def setUp(self) -> None:
        super().setUp()
        self.env["AGENT_CHROME_NO_VIEWER"] = "1"
        (self.state / "answer").write_text("agent-chrome-viewer 5920 Abcd1234 AAECAwQFBgc=\n")

    def forwards(self) -> list[str]:
        return [c.split(" -L ")[1].split()[0] for c in self.calls() if "-O forward" in c]

    def test_view_reuses_its_tunnel_and_close_ends_it(self) -> None:
        r = self.ac("view", "box")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("127.0.0.1:5921", r.stdout)
        self.assertNotIn("Abcd1234", r.stdout + r.stderr, "the password must not be printed")
        self.assertEqual(self.forwards(), ["127.0.0.1:5921:127.0.0.1:5920"])
        self.assertIn("127.0.0.1:5921", self.ac("view", "box").stdout)
        self.assertEqual(self.forwards(), [])
        self.assertEqual(self.ac("close", "box").returncode, 0)
        self.assertFalse((self.state / "up").exists())
        self.assertEqual(list((self.home / ".cache" / "agent-chrome").iterdir()), [])
        self.assertIn("no tunnel", self.ac("close", "box").stdout)

    def test_view_takes_the_next_free_port(self) -> None:
        (self.state / "busy").write_text("5921 5922")
        self.assertIn("127.0.0.1:5923", self.ac("view", "box").stdout)

    def test_the_url_reaches_the_other_shell_as_one_word(self) -> None:
        url = "https://example.com/?a=1&b=$(id);c='d'"
        self.assertEqual(self.ac("view", "box", url).returncode, 0)
        cmd = next(c for c in self.calls() if "viewer-info" in c).split(" viewer-info ")[1]
        words = subprocess.run(["sh", "-c", f"printf '%s\\n' {cmd}"], capture_output=True, text=True).stdout
        self.assertEqual(words.splitlines(), [url])

    def test_bad_arguments_never_reach_ssh(self) -> None:
        for args in (["-oProxyCommand=x"], ["a b"], [""], ["box", "file:///etc/passwd"], ["box", "javascript:1"], []):
            self.assertEqual(self.ac("view", *args).returncode, 2, args)
        self.assertEqual(self.calls(), [])

    def test_failures_are_reported(self) -> None:
        (self.state / "answer").write_text("")
        self.assertIn("no answer", self.ac("view", "box").stderr)
        self.ac("close", "box")
        (self.state / "refuse").touch()
        r = self.ac("view", "box")
        self.assertEqual(r.returncode, 2)
        self.assertIn("Permission denied", r.stderr)


@unittest.skipUnless(LINUX, "install needs Linux")
class Install(Base):
    def setUp(self) -> None:
        super().setUp()
        for name in ("Xvnc", "openbox", "google-chrome"):
            self.stub(name, "#!/bin/sh\n")
        self.stub("vncpasswd", "#!/bin/sh\ncat\n")
        self.stub("mcookie", "#!/bin/sh\necho 00112233445566778899aabbccddeeff\n")
        self.stub("loginctl", "#!/bin/sh\necho yes\n")
        # `list` says a cookie is there once nmerge has stored one.
        self.stub("xauth", '#!/bin/sh\ncase "$*" in *nmerge*) cat > "$STATE/cookie"; echo x > "$3" ;; '
                           '*nlist*) echo "0100 0001 61 0002 3737 0012 4d49 0010 00" ;; '
                           '*list*) [ -e "$STATE/cookie" ] && echo "#ffff#61#:77  MIT-MAGIC-COOKIE-1  00" ;; esac\n')
        self.units = self.home / ".config" / "systemd" / "user"

    def install(self, *args: str) -> subprocess.CompletedProcess:
        return self.ac("install", "--display", "77", *args)

    def test_install_writes_services_and_keeps_secrets_private(self) -> None:
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        display = (self.units / "agent-chrome-display.service").read_text()
        for want in (" :77 ", "-rfbport 5977", "-interface 127.0.0.1", "-localhost", "VncAuth", "-auth ", "-nolisten tcp"):
            self.assertIn(want, display)
        data = self.home / ".local" / "share" / "agent-chrome"
        self.assertIn(f'"--user-data-dir={data}/profile"', (self.units / "agent-chrome.service").read_text())
        self.assertEqual(len((data / "password").read_text()), 8)
        for f in (data, data / "profile", data / "password", data / "vncpasswd", data / "Xauthority"):
            self.assertEqual(f.stat().st_mode & 0o077, 0, f)
        self.assertTrue((self.state / "cookie").read_text().startswith("ffff "))
        self.assertTrue(os.access(self.home / ".local" / "bin" / "agent-chrome", os.X_OK))

    def test_chrome_restarts_only_when_something_changed(self) -> None:
        restart = "systemctl --user restart agent-chrome.service"
        self.install()
        self.assertIn(restart, self.calls())
        password = (self.home / ".local/share/agent-chrome/password").read_text()
        self.assertEqual(self.ac("install").returncode, 0)
        self.assertNotIn(restart, self.calls())
        self.assertEqual(self.ac("install", "--geometry", "1280x800").returncode, 0)
        self.assertIn(restart, self.calls())
        self.assertEqual((self.home / ".local/share/agent-chrome/password").read_text(), password)

    def test_install_leaves_services_it_did_not_write(self) -> None:
        self.units.mkdir(parents=True)
        (self.units / "agent-chrome.service").write_text("[Unit]\nDescription=mine\n")
        r = self.install()
        self.assertEqual(r.returncode, 2)
        self.assertIn("isn't from agent-chrome", r.stderr)
        self.ac("uninstall")
        self.assertIn("mine", (self.units / "agent-chrome.service").read_text())

    def test_uninstall_removes_services_and_keeps_the_profile(self) -> None:
        self.install()
        self.assertEqual(self.ac("uninstall").returncode, 0)
        self.assertEqual(list(self.units.iterdir()), [])
        self.assertTrue((self.home / ".local/share/agent-chrome/profile").is_dir())

    def test_special_characters_in_the_profile_path_are_escaped(self) -> None:
        self.assertEqual(self.install("--profile", f"{self.home}/a b%c$d").returncode, 0)
        self.assertIn("/a b%%c$$d\"", (self.units / "agent-chrome.service").read_text())
        self.assertIn("/a b%c$d", self.ac("status").stdout)

    def test_bad_settings_are_refused(self) -> None:
        for args in (["--display", "0"], ["--display", "x"], ["--geometry", "big"], ["--profile", "rel"],
                     ["--browser", "no-such-browser"], ["--nope"], ["--display"]):
            self.assertEqual(self.ac("install", *args).returncode, 2, args)
        self.assertFalse(self.units.exists())


if __name__ == "__main__":
    unittest.main()
