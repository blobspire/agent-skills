#!/usr/bin/env python3
"""Drive a built site in headless Firefox (Marionette, no Selenium) and report what a viewer would hit.

Serves SITE on 127.0.0.1 (a free port), opens _preview.html (index.html in a full skeleton; written if missing), then:
  - collects console errors and uncaught exceptions (a hook installed before the page's own scripts run);
  - checks the page booted: groups in the table, one slot + video + canvas per visible column, lanes drawn;
  - exercises the bench: seek, frame step, play for a moment, next event, A-B loop, align options, a group change,
    lane toggles, tabs, a deep link (#ep--<id>--<k>), a verdict save, and phone width (no horizontal scroll);
  - checks frame sync: after seeking to step k of the focused slot, every video's currentTime equals the page's own
    (frame + 0.5) / fps, i.e. the video shows the frame the readout names;
  - saves screenshots (desktop light, desktop dark, phone) next to the site under _shots/.

    python browser_check.py SITE [--firefox PATH] [--group GID]     exit 0 = no errors and every check passed

Needs Firefox (any recent; a snap build works when the profile lives under $HOME). Never touches the network beyond
127.0.0.1 and the Google Fonts stylesheet the page itself links.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import functools
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import make_viewer_site as M  # noqa: E402

FAILS: list[str] = []


def check(ok, what):
    print(("[PASS] " if ok else "[FAIL] ") + what, flush=True)
    if not ok:
        FAILS.append(what)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


class Marionette:
    def __init__(self, port: int, timeout: float = 60):
        t0 = time.time()
        while True:
            try:
                self.s = socket.create_connection(("127.0.0.1", port), timeout=5)
                break
            except OSError:
                if time.time() - t0 > timeout:
                    raise
                time.sleep(0.3)
        self.s.settimeout(120)
        self.buf = b""
        self.id = 0
        self._recv()                                   # the server's hello

    def _recv(self):
        while b":" not in self.buf:
            self.buf += self.s.recv(65536)
        n, rest = self.buf.split(b":", 1)
        n = int(n)
        while len(rest) < n:
            rest += self.s.recv(65536)
        self.buf = rest[n:]
        return json.loads(rest[:n])

    def cmd(self, name, params=None):
        self.id += 1
        msg = json.dumps([0, self.id, name, params or {}]).encode()
        self.s.sendall(str(len(msg)).encode() + b":" + msg)
        while True:
            r = self._recv()
            if r[0] == 1 and r[1] == self.id:
                if r[2]:
                    raise RuntimeError(f"{name}: {r[2]}")
                return r[3]

    def js(self, script, *args):
        return self.cmd("WebDriver:ExecuteScript", {"script": PRE + script, "args": list(args)}).get("value")

    def ajs(self, script, *args):
        return self.cmd("WebDriver:ExecuteAsyncScript", {"script": PRE + script, "args": list(args)}).get("value")

    def shot(self, path: Path):
        v = self.cmd("WebDriver:TakeScreenshot", {"full": False}).get("value")
        path.write_bytes(base64.b64decode(v))


# Marionette runs a script in a sandbox that cannot see the page's top-level const/let bindings; the page publishes a
# handle (window.SEV) and the page's own objects are reached through wrappedJSObject.
PRE = ("const W = (window.wrappedJSObject || window), SEV = W.SEV || {}, ST = SEV.ST, GBY = SEV.GBY, bench = SEV.bench, "
       "pickGroup = SEV.pickGroup, showTab = SEV.showTab, VERDICTS = W.VERDICTS;\n")

HOOK = """
window.__errs = window.__errs || [];
if (!window.__hooked) { window.__hooked = true;
  addEventListener('error', e => window.__errs.push('error: ' + (e.message || e.type) + ' @' + (e.filename || '') + ':' + (e.lineno || '')), true);
  addEventListener('unhandledrejection', e => window.__errs.push('rejection: ' + (e.reason && e.reason.message || e.reason)));
  const ce = console.error.bind(console); console.error = function () { window.__errs.push('console.error: ' + Array.from(arguments).join(' ')); ce.apply(null, arguments); };
}
"""


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("site", type=Path)
    ap.add_argument("--firefox", default=shutil.which("firefox") or "/snap/bin/firefox")
    ap.add_argument("--group", default=None, help="group id to exercise (default: the first)")
    a = ap.parse_args(argv[1:])
    site = a.site.resolve()
    shots = site / "_shots"
    shots.mkdir(exist_ok=True)
    prev = site / "_preview.html"
    if not prev.exists() or prev.stat().st_mtime < (site / "index.html").stat().st_mtime:
        M.write_preview(site)
    # the error hook must run before the page's scripts: a copy of the preview with the hook first in <head>
    html = prev.read_text().replace("<head>", "<head><script>" + HOOK + "</script>", 1)
    (site / "_check.html").write_text(html)
    port = free_port()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), functools.partial(Quiet, directory=str(site)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    mport = free_port()
    prof = Path(tempfile.mkdtemp(prefix="sev-ff-", dir=str(Path.home() / "snap" / "firefox" / "common")
                                 if (Path.home() / "snap" / "firefox" / "common").is_dir() else None))
    (prof / "user.js").write_text("\n".join([
        f'user_pref("marionette.port", {mport});', 'user_pref("browser.shell.checkDefaultBrowser", false);',
        'user_pref("datareporting.policy.dataSubmissionEnabled", false);', 'user_pref("toolkit.telemetry.reportingpolicy.firstRun", false);',
        'user_pref("media.autoplay.default", 0);', 'user_pref("media.autoplay.blocking_policy", 0);',
        'user_pref("browser.startup.homepage_override.mstone", "ignore");', 'user_pref("app.update.disabledForTesting", true);']) + "\n")
    ff = subprocess.Popen([a.firefox, "--headless", "--marionette", "--no-remote", "--profile", str(prof)],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=dict(os.environ, MOZ_HEADLESS="1"))
    try:
        m = Marionette(mport)
        m.cmd("WebDriver:NewSession", {"capabilities": {"alwaysMatch": {"acceptInsecureCerts": True}}})
        # the page-side waits below give up after 20-30 s and report what they saw; Marionette's own script timeout
        # (30 s by default) must outlast them, or a slow load surfaces as a bare "script timeout"
        m.cmd("WebDriver:SetTimeouts", {"script": 90000})
        m.cmd("WebDriver:SetWindowRect", {"width": 1440, "height": 1100})
        url = f"http://127.0.0.1:{port}/_check.html"
        m.cmd("WebDriver:Navigate", {"url": url})
        ok = m.ajs("const done = arguments[arguments.length - 1]; const t0 = Date.now();"
                   "(function w() { if (document.querySelectorAll('#slots .slot').length) return done(true);"
                   " if (Date.now() - t0 > 20000) return done(false); setTimeout(w, 200); })();")
        check(bool(ok), "the page booted: slots rendered from data.json")
        data = json.loads((site / "data.json").read_text())
        gid = a.group or m.js("return ST.group")
        if a.group:
            m.js("pickGroup(arguments[0])", a.group)
        st = m.js("""const g = GBY[ST.group]; return {groups: document.querySelectorAll('#gtable tbody tr').length,
            slots: document.querySelectorAll('#slots .slot').length, videos: document.querySelectorAll('#slots video').length,
            canv: Array.from(document.querySelectorAll('#slots canvas')).map(c => c.width * c.height > 0),
            cols: g.columns.length, D: bench.D}""")
        check(st["groups"] == len(data.get("groups") or data["episodes"]), f"table lists every group ({st['groups']})")
        check(st["slots"] >= 1 and st["videos"] == st["slots"] and all(st["canv"]), f"group {gid}: {st['slots']} slots, each with a video and a drawn canvas")
        # wait for every video to have metadata
        ok = m.ajs("const done = arguments[arguments.length - 1]; const t0 = Date.now();"
                   "(function w() { const v = Array.from(document.querySelectorAll('#slots video'));"
                   " if (v.every(x => x.readyState >= 2)) return done(true); if (Date.now() - t0 > 30000) return done(v.map(x => x.readyState));"
                   " setTimeout(w, 200); })();")
        check(ok is True, f"every video loaded (readyState >= 2): {ok}")
        durs = m.js("return bench.slots.map(s => [s.ep.id, s.v.duration, s.n / s.fps])")
        check(all(abs(d - nf) < 1.5 / 20 for _, d, nf in durs), f"each video's duration matches n / fps: {[(i, round(d, 2), round(x, 2)) for i, d, x in durs]}")
        # frame sync: seek the focused slot to several steps; every video must sit mid-frame on the frame the page names
        for frac in (0.0, 0.37, 0.81, 1.0):
            r = m.ajs("""const done = arguments[arguments.length - 1]; const f = bench.slots[bench.focus];
                const k = Math.round(f.start + arguments[0] * (f.n - 1 - f.start)); bench.pause(); bench.seek(bench.timeOf(f, k) + 1e-4);
                setTimeout(() => done({k, read: document.querySelector('#readout').textContent,
                  vs: bench.slots.map(s => [s.ep.id, bench.frameOf(s), s.v.currentTime, s.fps])}), 400);""", frac)
            bad = [(i, fr, round(ct, 4)) for i, fr, ct, fps in r["vs"] if abs(ct - (fr + 0.5) / fps) > 1e-3]
            check(not bad and f"step {r['k']}" in r["read"], f"seek to step {r['k']}: readout '{r['read']}', every video at (frame + 0.5) / fps" + (f" -- off: {bad}" if bad else ""))
        r = m.js("const f = bench.slots[bench.focus]; bench.seek(bench.timeOf(f, f.start + 5) + 1e-4); const k0 = bench.frameOf(f);"
                 "bench.step(1); const k1 = bench.frameOf(f); bench.step(-10); const k2 = bench.frameOf(f); return [k0, k1, k2, f.start]")
        check(r[1] == r[0] + 1 and r[2] == max(r[3], r[1] - 10), f"frame step +1 then -10 moves the focused slot by exactly that: {r[:3]}")
        r = m.ajs("const done = arguments[arguments.length - 1]; bench.seek(0); const t0 = bench.t; bench.rate = 2; bench.toggle();"
                  "setTimeout(() => { const t1 = bench.t; const playing = bench.slots.map(s => !s.v.paused); bench.pause(); bench.rate = 1;"
                  " done({adv: t1 - t0, playing}); }, 1500);")
        check(r["adv"] > 0.5, f"playback at 2x advances the clock ({r['adv']:.2f} s in 1.5 s)")
        r = m.js("const n0 = bench.t; bench.evSel.value = 'all'; bench.jumpEvent(1); const n1 = bench.t; bench.jumpEvent(1); const n2 = bench.t;"
                 "bench.jumpEvent(-1); return [n0, n1, n2, bench.t, bench.allEvents('all').length]")
        if r[4]:
            check(r[1] > r[0] and r[2] >= r[1] and r[3] <= r[2], f"next/previous event move the clock forward/back: {[round(x, 2) for x in r[:4]]}")
        r = m.ajs("""const done = arguments[arguments.length - 1]; bench.seek(0.2); bench.bA.click(); bench.seek(0.7); bench.bB.click();
            bench.loop = false; bench.bL.click(); bench.seek(0.25); bench.rate = 1; bench.toggle();
            setTimeout(() => { const t = bench.t; bench.pause(); bench.bL.click(); done({t, A: bench.A, B: bench.B}); }, 1600);""")
        check(r["A"] is not None and r["A"] - 1e-6 <= r["t"] <= r["B"] + 0.1, f"A-B loop keeps the clock inside [A, B] after 1.6 s: t {r['t']:.2f}, A {r['A']:.2f}, B {r['B']:.2f}")
        aligns = m.js("return Array.from(document.querySelectorAll('#align option')).map(o => o.value)")
        for al in aligns:
            r = m.js("bench.align = arguments[0]; document.querySelector('#align').value = arguments[0]; bench.relayout(true);"
                     "return bench.slots.map(s => [s.anchor, bench.frameOf(s), s.shift])", al)
            if al != "start":
                hit = [x for x in r if x[0] is not None]
                check(all(fr == anc for anc, fr, _ in hit), f"align at {al}: every slot with that marker shows it at the anchor time {[(x[0], x[1]) for x in r]}")
        # a picture of the bench as a viewer first sees it: the group's own alignment, a little past its anchor
        m.js("""const g = GBY[ST.group], al = Array.from(document.querySelector('#align').options).map(o => o.value).includes(g.align) ? g.align : 'start';
            bench.A = bench.B = null; bench.loop = false; bench.fixLoop(); bench.align = al; document.querySelector('#align').value = al; bench.relayout(true);
            bench.seek(Math.min(bench.D, bench.anchorT + (al === 'start' ? bench.D * 0.4 : 2.0)));
            const sl = document.querySelector('#slots'); window.scrollTo(0, sl.getBoundingClientRect().top + window.scrollY - 150); bench.draw();""")
        time.sleep(0.8)
        m.shot(shots / f"bench_{gid}_light.png")
        m.js("document.documentElement.setAttribute('data-theme', 'dark')")
        time.sleep(0.5)
        m.shot(shots / f"bench_{gid}_dark.png")
        m.js("document.documentElement.removeAttribute('data-theme'); window.scrollTo(0, 0);")
        m.js("bench.align = 'start'; document.querySelector('#align').value = 'start'; bench.relayout(true);")
        # lanes toggles and tabs
        m.js("document.querySelectorAll('#lanechips input').forEach(i => i.click()); bench.draw(); document.querySelectorAll('#lanechips input').forEach(i => i.click()); bench.draw();")
        for t in ("dist", "defs", "compare"):
            m.js("document.querySelector('#tab-' + arguments[0]).click()", t)
        nd = m.js("showTab('dist'); return document.querySelectorAll('#dist circle').length")
        check(nd > 0, f"distribution tab draws {nd} dots")
        m.js("showTab('compare')")
        # verdict save round trip
        r = m.js("const b = document.querySelector('#slots .verdict button[data-v=\"micro\"]'); if (!b) return null; b.click();"
                 "return new Promise(res => setTimeout(() => res([b.getAttribute('aria-pressed'), JSON.stringify(VERDICTS.load())]), 200));")
        if r is not None:
            check(r[0] == "true" and "micro" in r[1], f"a verdict click is kept by the verdict store ({r[1][:80]})")
            m.js("const b = document.querySelector('#slots .verdict button[data-v=\"micro\"]'); b.click();")
        # deep link to another group's episode at a step
        eps = data["episodes"]
        target = next(iter(e for e in (data.get("groups") or [{}])[-1].get("columns", [])), next(iter(eps)))
        k = eps[target]["n"] // 2
        r = m.ajs("""const done = arguments[arguments.length - 1]; location.hash = 'ep--' + arguments[0] + '--' + arguments[1];
            setTimeout(() => { const f = bench.slots[bench.focus]; done([ST.group, f && f.ep.id, f && bench.frameOf(f)]); }, 600);""", target, k)
        check(r[1] == target and r[2] == k, f"deep link #ep--{target}--{k} opens that episode at that step: {r}")
        m.js("window.scrollTo(0, 0)")
        time.sleep(0.3)
        m.shot(shots / "desktop_top_light.png")
        errs = m.js("return W.__errs || []")
        # phone width: a desktop window cannot be made 390 px wide, so the page runs inside a 390 px iframe
        (site / "_phone.html").write_text('<!doctype html><meta charset=utf-8><body style="margin:0;background:#888">'
                                          '<iframe id="f" src="_check.html#ep--' + str(target) + '--' + str(k) + '" style="width:390px;height:1000px;border:0"></iframe>')
        m.cmd("WebDriver:Navigate", {"url": f"http://127.0.0.1:{port}/_phone.html"})
        r = m.ajs("""const done = arguments[arguments.length - 1]; const t0 = Date.now();
            (function w() { const f = document.querySelector('#f'), d = f && f.contentDocument;
              if (d && d.querySelectorAll('#slots .slot').length) {
                setTimeout(() => { const de = d.documentElement, iw = f.contentWindow.innerWidth;
                  const over = Array.from(d.querySelectorAll('body *')).filter(e => e.getBoundingClientRect().right > iw + 1
                    && !e.closest('.tablebox, .chartbox')).slice(0, 6).map(e => e.tagName + '.' + e.className);
                  done([de.scrollWidth, iw, over, (f.contentWindow.wrappedJSObject || f.contentWindow).__errs || []]); }, 800); return; }
              if (Date.now() - t0 > 20000) return done(null); setTimeout(w, 200); })();""")
        check(r is not None and r[0] <= r[1], f"phone width {r and r[1]} px: no horizontal page scroll (scrollWidth {r and r[0]}); overflowing: {r and r[2]}")
        if r:
            errs = list(errs) + list(r[3])
        m.shot(shots / "phone_light.png")
        (site / "_phone.html").unlink(missing_ok=True)
        fonts_only = [e for e in errs if "fonts.g" not in e]
        check(not fonts_only, f"no console errors or uncaught exceptions ({len(fonts_only)}): {fonts_only[:5]}")
        with contextlib.suppress(Exception):
            m.cmd("WebDriver:DeleteSession")
    finally:
        ff.terminate()
        with contextlib.suppress(Exception):
            ff.wait(10)
        srv.shutdown()
        shutil.rmtree(prof, ignore_errors=True)
        (site / "_check.html").unlink(missing_ok=True)
    print(f"screenshots: {shots}")
    print(f"RESULT: {'PASS' if not FAILS else 'FAIL'} ({len(FAILS)} failed)")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
