---
name: agent-chrome
description: Give the agents on an always-on Linux machine their own Chrome, and let the person open it from their own computer to sign in to only the sites those agents should have. Chrome runs all the time on a virtual display, agents drive it with Claude in Chrome, and one command opens it in a viewer over SSH. Use when the user wants agents on a server, desktop or other remote machine to browse, or to use sites while signed in, when their laptop is closed; when an agent there hits a login page and the person has to sign in; when the user wants to see, open or sign in to that machine's Chrome; when browser tools reach the wrong computer's Chrome or find no browser there; or to set this up on a new machine.
---

# Agent Chrome

Claude in Chrome normally drives the Chrome on the person's own computer. That stops when the laptop closes, and it
puts agents in the browser that is signed in to everything. This gives the agents a separate Chrome on the machine
where they run. It is always on, and it starts signed in to nothing. The person opens it from their own computer, signs
in to the sites they choose, and closes the viewer. The agents can use those sites from then on.

`agent-chrome` is one script with two sides. `view` and `close` run on the person's computer; everything else runs on
the machine with the agents.

## When a site needs a sign-in
1. On the agents' machine, run `agent-chrome open <login page URL>`, so the page is waiting in front.
2. Ask the person to run `agent-chrome view <ssh-host>` on their own computer, and say which site and why. The person
   signs in, then runs `agent-chrome close <ssh-host>`. Chrome keeps running, and the sign-in stays.
3. Carry on once they say it's done.

The person types the password and any code, in the viewer. Never ask for either in chat, and never type them yourself.
If you don't need the account, don't ask for it: every sign-in widens what agents on that machine can do.

`agent-chrome view <ssh-host> <URL>` does steps 1 and 2 at once, from the person's computer.

## What this protects, and what it doesn't
Tell the person this before they sign in to anything.
- **The limit is the list of signed-in sites.** An agent that goes wrong, or someone who takes over the machine, gets
  the accounts signed in on this Chrome, and not the rest of the person's browser.
- **Every agent there shares them.** The sign-ins are files in the profile, readable by anything that runs as that
  user. There is no per-agent or per-site permission.
- **Some accounts open others.** Keep these out of this Chrome: the person's main email (it receives password resets),
  the Google, Apple or GitHub account they use for "Sign in with …", a password manager, and Chrome sync. Use each
  site's own login, or better, a separate account with only the rights the agents need. The extension's own Claude
  sign-in can use "Continue with email", with the email read on the person's own computer.
- **The person's other browsers may still be in reach.** Claude in Chrome finds browsers through the Claude account,
  not through the machine: a session on any computer can use any Chrome whose extension is signed in to the same
  account. If the laptop's Chrome is connected too, agents on the server can select it, and use it by themselves when
  it is the only one connected. The firm fix is to sign the Claude extension out in the everyday Chrome. If the person
  wants it in both, set up the [guard](#keep-sessions-on-this-chrome).
- **Pages can carry instructions** written to steer an agent, and a signed-in agent can act on them. Don't sign in to
  accounts where one wrong click is costly (banking, for example).
- **To take access back,** sign out at the site, or use its "sign out everywhere" if the machine may be compromised.
  Deleting the profile doesn't end a session that was copied.

## Set it up (once per machine)
Ask the machine's owner first: this adds services that run all the time. On a machine other people administer,
remember that they can read the sign-ins too.

1. **Packages,** on the agents' machine (Ubuntu or Debian; the person runs `sudo`):
   `sudo apt install tigervnc-standalone-server tigervnc-tools openbox xauth`, and
   [Google Chrome](https://www.google.com/chrome/). `imagemagick` is optional, for `screenshot`.
2. **Install,** on the agents' machine, as the user the agents run as:
   `<this skill's directory>/scripts/agent-chrome install`. It copies itself to `~/.local/bin/agent-chrome`, starts
   Chrome as systemd user services and prints the status. If it says lingering is off, the person runs the command it
   prints; otherwise Chrome stops when they log out.
   - `--display N` picks another display if :20 is taken (the VNC port is 5900 + N), `--geometry 1920x1080` the size.
   - `--profile DIR` uses another Chrome profile. The default is a new, empty one. Don't point it at a profile someone
     browses with: that hands the agents every site it is signed in to.
   - Run it again with any flag to change that setting, or after this plugin updates. It restarts Chrome only if
     something changed.
3. **The viewer,** on the person's computer (macOS or Linux): copy the same script to a directory on their PATH, for
   example `install -m 755 <this skill's directory>/scripts/agent-chrome ~/.local/bin/`. They need to reach the machine
   with `ssh <ssh-host>` without typing a password (a key). On Linux, also `sudo apt install tigervnc-viewer`. macOS
   uses its own Screen Sharing. On Windows, use the script in WSL, or forward the port
   (`ssh -L 5921:127.0.0.1:5920 <ssh-host>`) and use any VNC viewer; the password is in
   `~/.local/share/agent-chrome/password` on the agents' machine.
4. **The extension.** The person runs `agent-chrome view <ssh-host> <URL>` with the Web Store page,
   `https://chromewebstore.google.com/detail/claude/fcoeoabgfenejglbffodgkkbkcdhcgfn`, adds Claude in Chrome, and signs
   it in to the Claude account that Claude Code uses on that machine.
5. **Claude Code,** on the agents' machine: start it with `claude --chrome`, or run `/chrome` once and turn it on by
   default. `claude -p` needs `--chrome` each time. Sessions that were already running get the browser tools only after
   a restart. Claude Code there must be signed in with `/login` on a paid Claude plan: with an API key or a
   `claude setup-token` token it keeps the browser tools off.
6. **Check it:** in a new session there, open a page with the browser tools, then run
   `agent-chrome screenshot /tmp/shot.png` and look at it. The page must be on this display, not on the person's
   laptop.

## Keep sessions on this Chrome
Do this if the Claude extension is also signed in on another computer. With the person's yes:
1. In a session on the agents' machine, call `list_connected_browsers`. Have the person confirm which `deviceId` is
   this machine's (`onThisComputer` or `isLocal` and the platform are hints), then run `agent-chrome pin <deviceId>` and
   call `select_browser` with it. Claude Code remembers the choice.
2. Add the guard to that machine's `~/.claude/settings.json`, beside any hooks already there:
   ```json
   {"hooks": {"PreToolUse": [{"matcher": "mcp__claude-in-chrome__.*",
     "hooks": [{"type": "command", "command": "$HOME/.local/bin/agent-chrome guard"}]}]}}
   ```

The guard blocks browser tools while this Chrome is down, and blocks selecting any browser but the pinned one. It
stops mistakes, not a hostile agent: whatever can run a shell there can edit the settings. It also can't tell when
Chrome is up but its extension is signed out, and then a session uses another connected browser. If browser tools show
tabs you don't expect, stop and call `list_connected_browsers`.

## When something is wrong
- `agent-chrome status` shows each service, the profile, and whether the extension is installed.
- `agent-chrome restart` restarts the display and Chrome. Sign-ins are kept, except on sites that end the session when
  the browser closes. It interrupts every agent using the browser, so check that none is in the middle of something.
- `journalctl --user -u agent-chrome -u agent-chrome-display` has the logs.
- **No browser connected:** the extension is signed out. The person signs it in again in the viewer.
- **`view` says it can't connect:** `ssh <ssh-host>` must work first. After the laptop sleeps, run `view` again.

Chrome restarts by itself after a crash, after someone closes its last window, and about 90 seconds after its package
is updated. It holds sign-ins, so keep it updated: Chrome's apt source is added by its package, but
`unattended-upgrades` installs from it only if `"Google LLC:stable"` is among its allowed origins.

## Commands

| Command | Where | Does |
|---|---|---|
| `view <ssh-host> [URL]` | the person's computer | open that Chrome in a viewer over SSH |
| `close <ssh-host>` | the person's computer | close the tunnel; Chrome keeps running |
| `open <URL>` | the agents' machine | open a page for the person to find |
| `status`, `restart` | the agents' machine | look, or start again |
| `screenshot <file.png>` | the agents' machine | save what the display shows |
| `pin <deviceId>`, `guard` | the agents' machine | keep sessions on this Chrome |
| `install`, `uninstall` | the agents' machine | setup; `uninstall` keeps the profile and says where it is |

The viewer's port listens on 127.0.0.1 only and needs a password, and the display needs a cookie, so other users of the
machine can't watch it. The viewer reaches it through SSH, and nothing is opened to the network.
