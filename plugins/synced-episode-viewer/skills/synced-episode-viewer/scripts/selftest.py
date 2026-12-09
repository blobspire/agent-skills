#!/usr/bin/env python3
"""The skill's eval: build a synthetic two-episode site with make_viewer_site.py and check it headlessly.

Each synthetic frame carries its own step number twice: drawn as text (for a human) and as a 12-bit code of black and
white squares (for this check). The check then proves, by decoding the MP4s:
  1. every video's decoded frame count equals its episode's n;
  2. decoded frame k shows step k (the code read back from the pixels), at the start, around keyframe boundaries,
     in the middle and at the end;
  3. the encoding is what the page relies on: H.264, yuv420p, first frame at t = 0, fps = the episode's fps, and no gap
     between keyframes longer than the GOP;
  4. data.json validates, and index.html carries the title and parses (its scripts, when esprima is installed).
Anti-vacuity: the same checks are run on deliberately broken inputs and must FAIL -- a video with one dropped frame
(count and frame-k checks), and data.json mutations the validator must reject.

    python selftest.py [--keep DIR]        exit 0 = every check passed
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent))
import make_viewer_site as M  # noqa: E402

W, H, BITS, SQ = 320, 180, 12, 20
FPS = 20
FAILS: list[str] = []


def check(ok: bool, what: str) -> None:
    print(("[PASS] " if ok else "[FAIL] ") + what)
    if not ok:
        FAILS.append(what)


def frame(k: int, tint: tuple) -> Image.Image:
    im = Image.new("RGB", (W, H), tint)
    d = ImageDraw.Draw(im)
    for b in range(BITS):                              # bit b of k as a square: white = 1, black = 0
        x = 10 + b * (SQ + 4)
        d.rectangle([x, 120, x + SQ - 1, 120 + SQ - 1], fill=(255, 255, 255) if (k >> b) & 1 else (0, 0, 0))
    d.text((12, 20), f"step {k}", fill=(255, 255, 255))
    return im


def read_code(arr: np.ndarray) -> int:
    k = 0
    for b in range(BITS):
        x = 10 + b * (SQ + 4)
        if arr[124:136, x + 4:x + SQ - 4].mean() > 127:
            k |= 1 << b
    return k


def episode(eid: str, n: int, ho: int, tint: tuple, site: Path, drop: int | None = None) -> dict:
    frames = [frame(k, tint) for k in range(n) if k != drop]
    M.write_video(site / "v" / f"{eid}.mp4", frames, fps=FPS)
    t = np.arange(n)
    z = 200 - 150 * np.clip((t - ho) / max(1, n - ho - 10), 0, 1)
    sp = np.abs(np.gradient(z))
    close = t >= n - 10
    still = sp < 0.5
    return {"src": "a" if eid.endswith("a") else "b", "n": n, "fps": FPS, "video": f"v/{eid}.mp4",
            "label": f"synthetic {eid}", "summary": f"{n} steps",
            "status": {"text": f"hands over at {ho}", "tone": "ok"},
            "channels": {"z": M.rounded(z, 0), "speed": M.rounded(sp, 2), "close": M.bits(close), "still": M.bits(still)},
            "events": [{"k0": a, "k1": b, "kind": "still", "label": "still run"} for a, b in M.runs(still, 3)]
                      + [{"k0": ho, "k1": min(n - 1, ho + 7), "kind": "call", "label": "move_tcp", "detail": "synthetic call"}],
            "markers": [{"k": ho, "kind": "handover"}, {"k": n - 10, "kind": "first_close"}],
            "stats": {"steps": n, "still_steps": int(still.sum())}}


def site_data(eps: dict) -> dict:
    return {
        "schema": M.SCHEMA, "fps": FPS, "video_aspect": [W, H],
        "page": {"id": "selftest", "eyebrow": "synced-episode-viewer self-test", "heading": "Two synthetic episodes",
                 "lede": ["Each frame shows its own step number. Scrub and check the readout matches the frame."]},
        "sources": {"a": {"label": "Source A", "short": "A", "color": "s2"}, "b": {"label": "Source B", "short": "B", "color": "s4"}},
        "lanes": [{"key": "z", "label": "height", "kind": "line", "min": 0, "max": 220, "units": "mm", "refs": [30],
                   "series": [{"ch": "z"}], "shade": "still"},
                  {"key": "speed", "label": "speed", "kind": "area", "min": 0, "max": 10, "units": "mm/step", "series": [{"ch": "speed"}]},
                  {"key": "flags", "label": "close · still", "kind": "bits", "series": [{"ch": "close"}, {"ch": "still", "color": "e1"}]}],
        "tracks": [{"key": "calls", "label": "calls", "rows": "single", "caption": True},
                   {"key": "events", "label": "events", "rows": "kind"}],
        "event_kinds": {"call": {"label": "tool call", "track": "calls", "color": "e7", "def": "a synthetic call"},
                        "still": {"label": "still run", "track": "events", "color": "e1", "def": "3+ still steps"}},
        "marker_kinds": {"handover": {"label": "handover", "color": "ink"}, "first_close": {"label": "first close", "color": "bad", "dash": True}},
        "stats": [{"key": "steps", "label": "steps", "fmt": "int"}, {"key": "still_steps", "label": "still steps", "fmt": "int"}],
        "groups": [{"id": "pair", "label": "Both synthetic episodes", "columns": list(eps), "align": "handover",
                    "keys": {"name": "pair", "n": sum(e["n"] for e in eps.values())}}],
        "table": {"columns": [{"key": "name", "label": "Group"}, {"key": "n", "label": "Steps", "mono": True}], "sources": ["a", "b"]},
        "definitions": [{"title": "About", "items": [{"term": "Frames", "text": "frame k is step k"}]}],
        "episodes": eps,
    }


def frame_checks(path: Path, n: int, label: str) -> bool:
    ks = sorted({0, 1, 9, 10, 11, n // 2, n - 2, n - 1})
    got = M.read_frames(path, ks)
    bad = [(k, read_code(got[k])) for k in ks if k in got and read_code(got[k]) != k]
    missing = [k for k in ks if k not in got]
    return not bad and not missing, f"{label}: decoded frames {ks} show their own step" + (f" -- mismatches {bad}" if bad else "") + (f" -- missing {missing}" if missing else "")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", type=Path, help="build the site here and keep it (default: a temp dir, removed)")
    a = ap.parse_args(argv[1:])
    site = a.keep or Path(tempfile.mkdtemp(prefix="sev-selftest-"))
    try:
        if site.exists() and a.keep:
            shutil.rmtree(site)
        site.mkdir(parents=True, exist_ok=True)
        eps = {"syn-a": episode("syn-a", 57, 20, (40, 70, 90), site), "syn-b": episode("syn-b", 83, 31, (90, 50, 60), site)}
        data = site_data(eps)
        budget = M.write_site(site, data, title="2026-10-26 Viewer self-test")
        check(budget["fits_one_publish"], f"site fits one Artifact publish ({budget['files']} files, {budget['mb']} MB)")
        for eid, e in eps.items():
            p = site / e["video"]
            info = M.video_info(p)
            check(info["frames"] == e["n"], f"{eid}: decoded frame count {info['frames']} == n {e['n']}")
            ok, msg = frame_checks(p, e["n"], eid)
            check(ok, msg)
            check(info["codec"] == "h264" and info["pix_fmt"] == "yuv420p", f"{eid}: H.264 yuv420p ({info['codec']}, {info['pix_fmt']})")
            check(info["first_pts_s"] == 0.0, f"{eid}: first frame at t = 0 (got {info['first_pts_s']})")
            check(info["fps"] is not None and abs(info["fps"] - FPS) < 1e-6, f"{eid}: stream fps {info['fps']} == {FPS}")
            check(info["keyframe_interval_max"] <= M.DEFAULT_GOP, f"{eid}: longest keyframe gap {info['keyframe_interval_max']} <= GOP {M.DEFAULT_GOP}")
        on_disk = json.loads((site / "data.json").read_text())
        check(M.validate(on_disk, site) == [], "data.json on disk validates (videos decoded)")
        html = (site / "index.html").read_text()
        check("<title>2026-10-26 Viewer self-test</title>" in html, "index.html carries the dated title")
        check("<!doctype" not in html.lower()[:200] and "<html" not in html.lower()[:200],
              "index.html has no skeleton of its own (the Artifact host adds it)")
        prev = (site / M.write_preview(site).name).read_text()
        check(prev.lower().startswith("<!doctype") and html in prev, "_preview.html wraps index.html in a full document")

        # ------------------------------------------------------------- standalone: the same page for any static host
        solo = site / "_standalone"
        solo.mkdir(exist_ok=True)
        (solo / "v").mkdir(exist_ok=True)
        for e in eps.values():
            shutil.copy(site / e["video"], solo / e["video"])
        M.write_site(solo, data, title="2026-10-26 Viewer self-test", check_videos=False, standalone=True)
        shtml = (solo / "index.html").read_text()
        check(shtml.lower().startswith("<!doctype html>") and "<meta charset" in shtml.lower()[:300] and html in shtml,
              "standalone index.html is the same page inside its own document skeleton")
        check(shtml.rstrip().endswith("</body></html>"), "standalone index.html closes its document")
        check((solo / M.write_preview(solo).name).read_text() == shtml,
              "_preview.html of a standalone site is index.html unchanged (no second skeleton)")
        check(M.main(["x", "index", str(solo), "--title", "2026-10-26 Viewer self-test", "--standalone"]) == 0
              and (solo / "index.html").read_text() == shtml, "the CLI's index --standalone writes the same page")

        try:
            import esprima  # type: ignore
            for i, js in enumerate(re.findall(r"<script>(.*?)</script>", html, re.S)):
                esprima.parseScript(js)
            check(True, "every inline script parses (esprima)")
        except ImportError:
            print("[SKIP] esprima not installed: inline scripts not parsed here")
        except Exception as ex:  # noqa: BLE001 -- a parse error is the finding
            check(False, f"inline script parses: {ex}")

        # ------------------------------------------------------------- anti-vacuity: the checks must catch breakage
        bad_site = site / "_broken"
        bad_site.mkdir(exist_ok=True)
        e = episode("syn-c", 40, 10, (60, 60, 60), bad_site, drop=17)      # frame 17 dropped: 39 frames for n = 40
        nf = M.count_frames(bad_site / e["video"])
        check(nf == 39 and M.validate(site_data({"syn-c": e}), bad_site) != [],
              f"a video with a dropped frame is caught by the count check ({nf} frames for n 40)")
        ok, _ = frame_checks(bad_site / e["video"], 40, "syn-c")
        check(not ok, "a video with a dropped frame is caught by the frame-k check")
        mut = [("channel one entry short", lambda d: d["episodes"]["syn-a"]["channels"]["z"].pop()),
               ("bit channel with a stray char", lambda d: d["episodes"]["syn-a"]["channels"].__setitem__("close", "2" + d["episodes"]["syn-a"]["channels"]["close"][1:])),
               ("event past the end", lambda d: d["episodes"]["syn-b"]["events"].append({"k0": 80, "k1": 83, "kind": "still"})),
               ("marker past the end", lambda d: d["episodes"]["syn-b"]["markers"].append({"k": 83, "kind": "handover"})),
               ("id with an underscore", lambda d: d["episodes"].__setitem__("syn_x", copy.deepcopy(d["episodes"]["syn-a"]))),
               ("unknown event kind", lambda d: d["episodes"]["syn-a"]["events"].append({"k0": 0, "k1": 1, "kind": "nope"})),
               ("group naming a missing episode", lambda d: d["groups"][0]["columns"].append("syn-zz")),
               ("n disagrees with the video", lambda d: d["episodes"]["syn-a"].__setitem__("n", 58))]
        for name, f in mut:
            d = copy.deepcopy(on_disk)
            f(d)
            probs = M.validate(d, site)
            check(bool(probs), f"validator rejects: {name}" + (f" ({probs[0]})" if probs else ""))
        shutil.rmtree(bad_site)
    finally:
        if not a.keep:
            shutil.rmtree(site, ignore_errors=True)
    print(f"RESULT: {'PASS' if not FAILS else 'FAIL'} ({len(FAILS)} failed)")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
