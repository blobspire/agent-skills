---
name: synced-episode-viewer
description: Build an inspection page that plays several robot or agent episodes as synced videos on one master clock, with per-step telemetry lanes, event spans (tool calls, detected behaviours) and verdicts under each video. Use this whenever someone wants to compare or inspect episodes, rollouts, demos, interventions, policy runs or recordings side by side as videos with per-step data (heights, speeds, gripper, actions, flags), scrub or step them frame by frame, align them at an event, or mark them good/bad -- even if they only say "make a viewer", "put the videos next to each other" or "a page to check these rollouts".
---

# Synced episode viewer

A data-driven page: N video players on one clock, each with lanes drawn from per-step channels, event tracks, markers
and a stats panel; a table of comparison groups; a distribution tab; a definitions tab; per-episode verdicts. You
supply episodes; the page (`assets/viewer.html`) is generic and reads everything from `data.json`.

Why it works for inspection: video frame k IS step k, so the readout, the lanes and the picture can never disagree,
and every column shares one clock, so differences in timing are visible rather than inferred.

## When to use it

Any page where someone must LOOK at several episodes in lockstep with their per-step data: interventions vs
demos, a policy before and after training, a failure next to a success, multiple attempts at one task. Not for a
single static chart (use dataviz) or a plain video gallery without per-step data.

## Files

- `assets/viewer.html` -- the page: no document skeleton, a `__TITLE__` placeholder, theme tokens. `write_site` fills
  the title and, with `standalone=True`, adds the skeleton.
- `scripts/make_viewer_site.py` -- library + CLI: `write_video`, `validate`, `write_site`, `write_preview`,
  `bits`, `runs`, `rounded`, `count_frames`, `read_frames`, `video_info`, `site_budget`.
- `scripts/selftest.py` -- the eval: builds a synthetic two-episode site and checks it by decoding (run it after any
  change to the library or the page).
- `scripts/browser_check.py` -- drives a built site in headless Firefox (Marionette, no Selenium): boot, sync,
  stepping, play, events, A-B loop, alignment, tabs, deep links, verdicts, phone width, console errors, screenshots.
- `references/data-contract.md` -- the full data.json contract. Read it before writing a generator.

## Build pipeline

1. **Decide the comparison.** What is one group (a task instance, a start state, a seed)? Which sources are
   columns, which are optional references? What per-step channels and events would let someone SEE the behaviour in
   question? Give every episode a hash-safe id (`task12-tuned-v2-a1`: lowercase, digits, single hyphens) that leaves
   room for future attempts.
2. **Write a generator** (a script in the project, not a one-off): for each episode, load its frames and per-step
   records, compute channels/events/markers/stats, and call
   `write_video(site/"v"/f"{id}.mp4", frames, fps=fps)` -- frames are PIL images or uint8 arrays, one per step, with
   no title cards. Compose multi-camera frames side by side with a thin band naming who is in control and the step.
   Then `write_site(site, data, title="YYYY-MM-DD Name")` (add `standalone=True` unless it goes to a claude.ai
   Artifact; see Publishing), which validates everything (including decoding each video
   to compare its frame count with `n`) and refuses to write a site that breaks the contract.
3. **Make it incremental.** Re-encode a video only when its source or the encoder settings changed (keep a
   `_build_state.json` of source hashes), so adding one new episode later is cheap.
4. **Design for growth.** A source can exist with no episodes yet; a new attempt is a new episode id and a new column
   in its group. Write the generator so a future run adds episodes by argument (e.g. `--tuned a1=DIR`).
5. **Verify** (next section), then publish or hand over the folder.

Copy `make_viewer_site.py` and `viewer.html` next to the generator when it lives in a repository (record their sha256
in the page's provenance), so the site can be rebuilt without this skill installed.

## Feature checklist (what the page already does -- configure, don't rebuild)

- Shared clock with drift resync; scrub; speed 0.1x-8x; play/pause (space); one frame (left/right) and ten frames
  (shift+arrows) of the focused slot (click a slot to focus it).
- Align at the start or at any marker kind present (handover, first close, latch...): slots lacking the marker start
  at the anchor time. "Start at the anchor" hides what comes before it.
- Lanes under each video from `lanes` (line / area / bits / band, fixed scales, reference lines, shading), event
  tracks from `tracks` (single-row call spans with labels, or one thin row per kind), markers through every lane;
  click or drag a trace to seek; hover for values and event details; lane toggles.
- Next / previous event (n / N) through a kind or track filter; a jump list of the focused episode's events.
- A-B loop (a / b / l); deep links (Copy link -> `#ep--<id>--<step>[--<col>...]`; `#compare`, `#dist`, `#defs`).
- Group table with filters, sorts, per-source summary cells and verdict marks; column toggles; a reference column.
- Per-slot stats (with a "More numbers" disclosure), a distribution tab (dot per episode, median tick, click to
  open), a definitions tab generated from every `def`.
- Verdicts (good / micro-adjusts / bad + note) through `window.VERDICTS`; Copy verdicts exports JSON.
- Light and dark themes from tokens, phone width (videos and lanes stack to one column), no horizontal page scroll.

## Verify before handing it over

1. `python scripts/selftest.py` passes (after any change to the page or the library).
2. `python scripts/make_viewer_site.py validate SITE` -- every video decodes to exactly `n` frames, every channel has
   `n` entries, spans and markers are in range; it also prints the publish budget.
3. An INDEPENDENT cross-check in the project: a separate script that reads the raw recordings directly (not through
   the generator) and confirms data.json's channels for a few random episodes, that decoded frame k matches recorded
   image k (closest among k +- 3 on frames where the scene moves), and that event spans match their source logs.
   Mutate data.json (shift a channel one row, clear a bit, shorten a span) and confirm the cross-check fails.
4. `python scripts/browser_check.py SITE [--group ID]` (needs Firefox) -- zero console errors, sync holds at every
   seek, phone width has no horizontal scroll; look at the screenshots it saves in `SITE/_shots/`.
   Without Firefox: parse each inline `<script>` (e.g. esprima) and serve the folder with
   `python -m http.server --bind 127.0.0.1 <free port>`; open `_preview.html` (which works for both kinds of build).

## Publishing

Pick where the page lives before the final `write_site`:

- **Any static host** (a web server, GitHub Pages, a shared folder served over HTTP): build with
  `write_site(..., standalone=True)` (CLI: `index SITE --title ... --standalone`), so `index.html` carries its own
  document skeleton, and copy the folder without its `_`-prefixed files. Video seeking needs a server that answers
  HTTP range requests; most do, including `python -m http.server`. Opening `index.html` as a `file://` URL won't load
  `data.json` in most browsers.
- **A claude.ai Artifact** (when your agent has the Artifact tool): keep the default skeleton-less `index.html`, since
  the host adds its own, and follow the rest of this section.

### Artifact publishing

- Load `artifact-design` first (the page contract); if verdicts must be shared or read back by Claude, load
  `artifact-capabilities` and swap the verdict store (below).
- Publish `index.html` as `file_path`, with `files` mapping `data.json` and every `v/<id>.mp4` to their paths.
  Limits: 255 files and 64 MB per publish, 16 MB per file (`site_budget` reports all three). A bigger site goes up in
  several publishes to the same URL (later publishes add files), or shrinks: raise CRF, lower resolution, or split.
- Files and folders starting with `_` (`_preview.html`, `_build_state.json`, `_shots/`) are local-only; never map them.
- A date at the start of the title (`YYYY-MM-DD Name`) tells viewers apart in a long artifact list.
- The host passes only plain `#name` fragments, which is why links use `#ep--<id>--<step>` and ids allow hyphens only.

### Shared verdicts

The default `window.VERDICTS` keeps verdicts in the viewer's browser (localStorage, try/catch). For verdicts Claude
can read, declare `capabilities: {db: {}, user: {}}` and add, in a `<script>` placed BEFORE the viewer's scripts:

```html
<script>
window.VERDICTS = (function () {
  let db = null; const ready = (window.claude && claude.use) ? claude.use("db").then(d => { db = d; }) : Promise.resolve();
  const local = {};
  return { where: "the page's shared store",
    async load() { await ready; if (!db) return local; const s = await db.collection("verdicts").get();
      const o = {}; s.docs.forEach(d => { o[d.id] = d.data(); }); return o; },
    async save(id, v) { await ready; if (!db) { if (v) local[id] = v; else delete local[id]; return false; }
      if (v) await db.doc("verdicts/" + id).set(v); else await db.doc("verdicts/" + id).delete(); return true; } };
})();
</script>
```

Then read them back with the `ArtifactData` tool (`list` on `verdicts`).

## Pitfalls (each one bit a real build)

- **Title cards or trimmed windows in the video** break frame k = step k; every lane then lies by an offset.
- **Autoscaled lanes** make a 2 mm wobble look like a 20 cm move; keep `min`/`max` fixed across episodes.
- **Raw camera images may be upside down** (some simulation benchmarks render them that way): rotate before composing, and check one frame by eye.
- **Two rotation conventions in one dataset** (e.g. a tool frame vs the raw quaternion frame): measure the fixed
  transform on episodes that carry both and assert it per row before deriving yaw/tilt for episodes that carry one.
- **Reworded instructions** (benchmarks that paraphrase the task) break object names parsed from the episode's text;
  take canonical names from the benchmark's own task list.
- **Tool-call timing from transcripts**: a non-motion call consumes no steps; find what the result text reports
  (e.g. a running env-step count) and map spans from that, never from wall-clock timestamps.
- **`replaceChildren(a, null)` renders the text "null"** -- the page's `el()` helper filters nulls; direct
  `append`/`replaceChildren` calls must too.
- **Marionette scripts cannot see the page's top-level `const`/`let`**; the page exposes `window.SEV` for checks.
- **A skeleton-less index.html has no doctype** (the Artifact host adds it): served as is it runs in quirks mode, so
  preview `_preview.html`, or build with `standalone=True` for a static host.
- **A headless desktop window cannot shrink below ~500 px**; the phone check loads the page in a 390 px iframe.
- **Big sites**: one MP4 per episode, both cameras side by side; ~0.3-1 MB per 300-600-step episode at 512x284,
  CRF 28, GOP 10.
