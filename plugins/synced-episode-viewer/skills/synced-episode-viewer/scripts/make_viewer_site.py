#!/usr/bin/env python3
"""Build and validate a synced-episode-viewer site: v/<id>.mp4 + data.json + index.html.

Library (import this file) and CLI:

    python make_viewer_site.py validate SITE [--no-video]     check data.json against the contract (+ every MP4)
    python make_viewer_site.py index SITE --title "2026-10-26 Rollout inspector" [--viewer PATH] [--standalone]
                                                             (re)write SITE/index.html from the viewer template;
                                                             --standalone gives it its own document skeleton, for
                                                             any static host (default: skeleton-less, for an
                                                             Artifact host that adds its own)
    python make_viewer_site.py preview SITE                  write SITE/_preview.html: index.html wrapped in a full
                                                             document skeleton, for a local static server only

The contract (references/data-contract.md has the full text): frame k of v/<id>.mp4 IS step k of episode <id>, at the
episode's fps, with no title card and no window. Every per-step channel has exactly n entries. A page seeks frame k
with currentTime = (k + 0.5) / fps, which lands mid-frame and so never rounds onto a neighbour.

Needs numpy and Pillow; video I/O needs PyAV (`pip install av`). No ffmpeg binary is used.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from pathlib import Path
from typing import Iterable

SCHEMA = "synced-episode-viewer/1"
HERE = Path(__file__).resolve().parent
VIEWER = HERE.parent / "assets" / "viewer.html"
ID_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")      # hash-safe: letters, digits, single hyphens (no "--")
LANE_KINDS = ("line", "area", "bits", "band")
PUBLISH_FILES, PUBLISH_BYTES, FILE_BYTES = 255, 64 * 1024 * 1024, 16 * 1024 * 1024
DEFAULT_GOP = 10          # a keyframe every 10 frames: a seek decodes at most 9 frames
DEFAULT_CRF = 26


# ------------------------------------------------------------------------------------------------- small helpers

def bits(mask: Iterable) -> str:
    """A boolean sequence as a "0101" string (the compact form of a bits channel)."""
    return "".join("1" if x else "0" for x in mask)


def runs(mask: Iterable, min_len: int = 1) -> list[tuple[int, int]]:
    """(k0, k1) INCLUSIVE spans of every run of truthy entries at least `min_len` long."""
    m = [bool(x) for x in mask]
    out, k, n = [], 0, len(m)
    while k < n:
        if m[k]:
            s = k
            while k < n and m[k]:
                k += 1
            if k - s >= min_len:
                out.append((s, k - 1))
        else:
            k += 1
    return out


def rounded(xs: Iterable, nd: int = 1) -> list:
    """Numbers rounded for a compact data.json (ints when nd == 0); NaN/inf become None (drawn as gaps)."""
    out = []
    for x in xs:
        x = float(x)
        if not math.isfinite(x):
            out.append(None)
        else:
            out.append(int(round(x)) if nd == 0 else round(x, nd))
    return out


def write_text_atomic(path: Path, text: str) -> None:
    """Write via a sibling temp file and rename: never a half-written file, and never writing THROUGH a hard link
    (a site copied with `cp -al` keeps the original's files intact)."""
    path = Path(path)
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(text)
    tmp.replace(path)


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


# ------------------------------------------------------------------------------------------------------- video

def write_video(path: Path, frames: Iterable, fps: float = 20, gop: int = DEFAULT_GOP, crf: int = DEFAULT_CRF,
                preset: str = "medium") -> int:
    """Encode `frames` (PIL images or HxWx3 uint8 arrays, all one size) as H.264 yuv420p MP4 with +faststart, a short
    GOP and no B-frames, so frame k sits at pts k exactly and a seek decodes little. Written to a .part file and renamed
    whole, so a killed run never leaves a truncated video behind. Returns the number of frames written."""
    import av
    import numpy as np
    from PIL import Image

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.stem + ".part.mp4")
    c = av.open(str(part), "w", options={"movflags": "+faststart"})
    s = None
    n = 0
    size = None
    for fr in frames:
        im = fr if isinstance(fr, Image.Image) else Image.fromarray(np.asarray(fr, dtype=np.uint8))
        im = im.convert("RGB")
        if s is None:
            w, h = im.size
            size = (w + (w % 2), h + (h % 2))      # yuv420p needs even dimensions: pad, never crop
            s = c.add_stream("libx264", rate=int(round(fps)) if float(fps).is_integer() else fps)
            s.width, s.height, s.pix_fmt = size[0], size[1], "yuv420p"
            s.options = {"crf": str(crf), "preset": preset, "g": str(gop), "keyint_min": str(gop), "bf": "0",
                         "sc_threshold": "0"}
        if im.size != size:
            if (im.size[0] + im.size[0] % 2, im.size[1] + im.size[1] % 2) != size:
                c.close()
                part.unlink(missing_ok=True)
                raise ValueError(f"frame {n} is {im.size}, the stream is {size}")
            pad = Image.new("RGB", size, (0, 0, 0))
            pad.paste(im, (0, 0))
            im = pad
        for p in s.encode(av.VideoFrame.from_image(im)):
            c.mux(p)
        n += 1
    if s is None:
        c.close()
        part.unlink(missing_ok=True)
        raise ValueError(f"{path}: no frames")
    for p in s.encode():
        c.mux(p)
    c.close()
    part.replace(path)
    return n


def count_frames(path: Path) -> int:
    """The number of frames a decoder actually produces (the container's own count can be absent or wrong)."""
    import av
    with av.open(str(path)) as c:
        return sum(1 for _ in c.decode(video=0))


def video_info(path: Path) -> dict:
    """{frames, fps, width, height, keyframe_interval_max, codec, pix_fmt, first_pts_s} by decoding the whole file."""
    import av
    with av.open(str(path)) as c:
        st = c.streams.video[0]
        info = {"codec": st.codec_context.name, "pix_fmt": st.codec_context.pix_fmt, "width": st.codec_context.width,
                "height": st.codec_context.height, "fps": float(st.average_rate) if st.average_rate else None}
        n, last_key, gap, first = 0, 0, 0, None
        for f in c.decode(video=0):
            if first is None and f.pts is not None:
                first = float(f.pts * f.time_base)
            if f.key_frame:
                gap = max(gap, n - last_key)
                last_key = n
            n += 1
        gap = max(gap, n - last_key)
    info.update(frames=n, keyframe_interval_max=gap, first_pts_s=first)
    return info


def read_frames(path: Path, ks: Iterable[int]):
    """{k: HxWx3 uint8} for the requested frame indices, by sequential decode (exact, independent of seeking)."""
    import av
    want = sorted(set(int(k) for k in ks))
    out, i = {}, 0
    with av.open(str(path)) as c:
        for f in c.decode(video=0):
            if want and i == want[0]:
                out[i] = f.to_ndarray(format="rgb24")
                want.pop(0)
                if not want:
                    break
            i += 1
    return out


# -------------------------------------------------------------------------------------------------- validation

def validate(data: dict, site: Path | None = None, check_videos: bool = True) -> list[str]:
    """Every way `data` breaks the contract, as readable strings (empty = valid). With `site`, also checks that each
    video exists and that its decoded frame count equals the episode's n."""
    P: list[str] = []
    if data.get("schema") != SCHEMA:
        P.append(f"schema is {data.get('schema')!r}, expected {SCHEMA!r}")
    src = data.get("sources") or {}
    eps = data.get("episodes") or {}
    lanes = data.get("lanes") or []
    ekinds = data.get("event_kinds") or {}
    mkinds = data.get("marker_kinds") or {}
    tracks = {t.get("key") for t in data.get("tracks") or []}
    if not eps:
        P.append("no episodes")
    if not src:
        P.append("no sources")
    for k, s in src.items():
        if not s.get("label"):
            P.append(f"source {k}: no label")
    for k, e in ekinds.items():
        if e.get("track") not in tracks:
            P.append(f"event kind {k}: track {e.get('track')!r} is not in tracks")
    seen_ch: set[str] = set()
    for i, (eid, e) in enumerate(eps.items()):
        w = f"episode {eid}"
        if not ID_RE.match(eid):
            P.append(f"{w}: id must match {ID_RE.pattern} (it travels in the URL hash)")
        if e.get("src") not in src:
            P.append(f"{w}: src {e.get('src')!r} is not a source")
        n = e.get("n")
        if not isinstance(n, int) or n < 1:
            P.append(f"{w}: n must be a positive int, is {n!r}")
            continue
        fps = e.get("fps", data.get("fps"))
        if not isinstance(fps, (int, float)) or fps <= 0:
            P.append(f"{w}: no positive fps (episode or top level)")
        for ch, v in (e.get("channels") or {}).items():
            seen_ch.add(ch)
            if isinstance(v, str):
                if len(v) != n or set(v) - {"0", "1"}:
                    P.append(f"{w}: channel {ch} is a bit string of length {len(v)} (n {n}) or has chars other than 0/1")
            elif isinstance(v, list):
                if len(v) != n:
                    P.append(f"{w}: channel {ch} has {len(v)} entries, n is {n}")
                elif any(x is not None and not isinstance(x, (int, float)) for x in v):
                    P.append(f"{w}: channel {ch} holds a non-number")
            else:
                P.append(f"{w}: channel {ch} is neither a list nor a bit string")
        for j, ev in enumerate(e.get("events") or []):
            k0, k1 = ev.get("k0"), ev.get("k1")
            if not (isinstance(k0, int) and isinstance(k1, int) and 0 <= k0 <= k1 <= n - 1):
                P.append(f"{w}: event {j} ({ev.get('kind')}) span [{k0}, {k1}] is not inside [0, {n - 1}]")
            if ev.get("kind") not in ekinds:
                P.append(f"{w}: event {j} kind {ev.get('kind')!r} is not in event_kinds")
        for j, m in enumerate(e.get("markers") or []):
            k = m.get("k")
            if not (isinstance(k, int) and 0 <= k <= n - 1):
                P.append(f"{w}: marker {j} ({m.get('kind')}) at {k} is not inside [0, {n - 1}]")
            if m.get("kind") not in mkinds:
                P.append(f"{w}: marker {j} kind {m.get('kind')!r} is not in marker_kinds")
        if not e.get("video"):
            P.append(f"{w}: no video path")
        elif site is not None:
            vp = Path(site) / e["video"]
            if not vp.exists():
                P.append(f"{w}: video {e['video']} is missing")
            elif check_videos:
                nf = count_frames(vp)
                if nf != n:
                    P.append(f"{w}: video {e['video']} has {nf} frames, n is {n}")
    for L in lanes:
        if L.get("kind") not in LANE_KINDS:
            P.append(f"lane {L.get('key')}: kind {L.get('kind')!r} not in {LANE_KINDS}")
        for s_ in L.get("series") or []:
            if s_.get("ch") not in seen_ch:
                P.append(f"lane {L.get('key')}: channel {s_.get('ch')!r} appears in no episode")
        if L.get("kind") in ("line", "area") and not (isinstance(L.get("min"), (int, float))
                                                       and isinstance(L.get("max"), (int, float))
                                                       and L["min"] < L["max"]):
            P.append(f"lane {L.get('key')}: a {L.get('kind')} lane needs min < max")
    for g in data.get("groups") or []:
        if not ID_RE.match(str(g.get("id", ""))):
            P.append(f"group {g.get('id')!r}: id must match {ID_RE.pattern}")
        for c in list(g.get("columns") or []) + list(g.get("refs") or []):
            if c not in eps:
                P.append(f"group {g.get('id')}: episode {c!r} does not exist")
        if not g.get("columns"):
            P.append(f"group {g.get('id')}: no columns")
    return P


def site_budget(site: Path) -> dict:
    """File count and bytes of everything an Artifact publish of `site` would send. Anything whose path has a part
    starting with "_" (_preview.html, _build_state.json, _shots/) is local-only and excluded, as are .part files."""
    site = Path(site)
    files = [p for p in site.rglob("*") if p.is_file() and ".part." not in p.name
             and not any(x.startswith("_") for x in p.relative_to(site).parts)]
    sizes = {str(p.relative_to(site)): p.stat().st_size for p in files}
    big = {k: v for k, v in sizes.items() if v > FILE_BYTES}
    total = sum(sizes.values())
    return {"files": len(sizes), "bytes": total, "mb": round(total / 1e6, 2), "over_16mb": big,
            "fits_one_publish": len(sizes) <= PUBLISH_FILES and total <= PUBLISH_BYTES and not big}


# ------------------------------------------------------------------------------------------------------- writing

def render_index(title: str, viewer: Path = VIEWER) -> str:
    """The viewer template with its <title> filled in. The page reads everything else from data.json."""
    html = Path(viewer).read_text()
    if "__TITLE__" not in html:
        raise ValueError(f"{viewer}: no __TITLE__ placeholder")
    esc = title.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return html.replace("__TITLE__", esc, 1)


def write_site(site: Path, data: dict, title: str, viewer: Path = VIEWER, check_videos: bool = True,
               standalone: bool = False) -> dict:
    """Validate `data` (and every video under `site`), then write data.json and index.html. Raises on any problem, so
    a site on disk always satisfies the contract. Returns the publish budget (files, bytes).

    standalone=False writes index.html without a document skeleton, for an Artifact host that adds its own.
    standalone=True wraps it in a full document, for any static host (a web server, GitHub Pages, a file share)."""
    site = Path(site)
    data = dict(data)
    data.setdefault("schema", SCHEMA)
    probs = validate(data, site, check_videos=check_videos)
    if probs:
        raise ValueError("data.json breaks the contract:\n  " + "\n  ".join(probs[:40])
                         + (f"\n  ... and {len(probs) - 40} more" if len(probs) > 40 else ""))
    site.mkdir(parents=True, exist_ok=True)
    write_text_atomic(site / "data.json", json.dumps(data, separators=(",", ":"), allow_nan=False))
    page = render_index(title, viewer)
    write_text_atomic(site / "index.html", wrap_document(page) if standalone else page)
    return site_budget(site)


def wrap_document(body: str) -> str:
    """`body` (a skeleton-less page) inside a full document: doctype, charset, viewport and the Artifact host's small
    reset, so the page renders the same on any static host as it does inside an Artifact."""
    head = ('<!doctype html><html><head><meta charset=utf8><meta name=viewport content="width=device-width,'
            'initial-scale=1,viewport-fit=cover"><style>:root{color-scheme:light;box-sizing:border-box;'
            'padding-top:env(safe-area-inset-top,0px);padding-bottom:env(safe-area-inset-bottom,0px)}'
            'body{margin:0;padding:0;font:14px -apple-system,BlinkMacSystemFont,sans-serif;background:#fff;color:#000}'
            'img{max-width:100%}[hidden]:not([hidden=until-found i]){display:none!important}</style></head><body>')
    return head + body + "</body></html>"


def write_preview(site: Path) -> Path:
    """_preview.html: a skeleton-less index.html wrapped in a full document, for viewing with a local static server.
    The Artifact host adds this skeleton itself at publish time, so publish index.html, never this file. A standalone
    index.html already has its skeleton and is copied as is."""
    site = Path(site)
    body = (site / "index.html").read_text()
    out = site / "_preview.html"
    write_text_atomic(out, body if is_document(body) else wrap_document(body))
    return out


def is_document(html: str) -> bool:
    """True if `html` already starts with a doctype (a standalone page)."""
    return html.lstrip()[:15].lower().startswith("<!doctype")


# ----------------------------------------------------------------------------------------------------------- CLI

def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate")
    v.add_argument("site", type=Path)
    v.add_argument("--no-video", action="store_true", help="skip decoding the videos (structure only)")
    i = sub.add_parser("index")
    i.add_argument("site", type=Path)
    i.add_argument("--title", required=True)
    i.add_argument("--viewer", type=Path, default=VIEWER)
    i.add_argument("--standalone", action="store_true",
                   help="give index.html its own document skeleton, for any static host")
    p = sub.add_parser("preview")
    p.add_argument("site", type=Path)
    a = ap.parse_args(argv[1:])
    if a.cmd == "validate":
        data = json.loads((a.site / "data.json").read_text())
        probs = validate(data, a.site, check_videos=not a.no_video)
        for x in probs:
            print("FAIL", x)
        b = site_budget(a.site)
        print(f"{len(data.get('episodes', {}))} episodes; {b['files']} files, {b['mb']} MB; "
              f"fits one Artifact publish: {b['fits_one_publish']}")
        print("OK" if not probs else f"{len(probs)} problem(s)")
        return 0 if not probs else 1
    if a.cmd == "index":
        page = render_index(a.title, a.viewer)
        write_text_atomic(a.site / "index.html", wrap_document(page) if a.standalone else page)
        print("wrote", a.site / "index.html")
        return 0
    if a.cmd == "preview":
        print("wrote", write_preview(a.site))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
