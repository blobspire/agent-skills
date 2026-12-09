# data.json: the synced-episode-viewer contract (schema `synced-episode-viewer/1`)

The page (`assets/viewer.html`) reads everything from `data.json` beside it. Nothing about a particular robot, task
or dataset is in the page. `scripts/make_viewer_site.py validate` enforces the rules marked **must**.

## Contents
1. Top level
2. sources
3. episodes (channels, events, markers, stats, status)
4. lanes and tracks
5. event_kinds and marker_kinds
6. groups and table
7. stats, dist, definitions, page
8. Colors
9. The video contract
10. A minimal example

## 1. Top level

| key | type | meaning |
|---|---|---|
| `schema` | `"synced-episode-viewer/1"` | **must** |
| `fps` | number | default frames (steps) per second for episodes without their own |
| `video_aspect` | `[w, h]` | the video box's aspect ratio (e.g. `[512, 284]` for two 256 px panels under a 28 px band) |
| `page` | object | header copy, see 7 |
| `sources` | object | **must**, see 2 |
| `episodes` | object | **must**, id -> episode, see 3 |
| `lanes`, `tracks` | arrays | how to draw channels and events, see 4 |
| `lanes_off` | array of lane/track keys | hidden until the viewer ticks them (`"track:<key>"` for a track) |
| `event_kinds`, `marker_kinds` | objects | see 5 |
| `default_event_filter` | string | `"all"`, `"track:<key>"` or an event kind: what n / N and the jump list start with |
| `groups`, `table` | see 6 | the comparison units and the table that lists them |
| `stats`, `dist`, `definitions` | see 7 | |
| `caption_idle` | string | caption text when no caption-track event covers the frame |
| `verdicts` | `false` | hides the verdict widget |
| `provenance` | string | printed at the end of the Definitions tab |

## 2. sources

`{"<key>": {"label": "Baseline policy", "short": "baseline", "color": "s4", "sub": "one line on what it is"}}`.
The key order is the legend order, the table's column order and the distribution tab's row order. `label` **must**
exist. A source may have no episodes yet (e.g. a column you will fill later): it is listed, never drawn.

## 3. episodes

Episode ids **must** match `^[a-z0-9]+(-[a-z0-9]+)*$` (lowercase, digits, single hyphens). They travel in the URL hash,
and an Artifact host passes only `#name` fragments made of letters, digits and hyphens; `--` is the hash separator.
Put attempt numbers and variants in the id: `task12-tuned-v2-a1`.

| key | type | meaning |
|---|---|---|
| `src` | source key | **must** |
| `n` | int | **must**: number of steps = number of video frames |
| `fps` | number | steps per second (default: top-level `fps`) |
| `video` | path | **must**: relative to the page, e.g. `v/<id>.mp4`; its decoded frame count **must** equal `n` |
| `label` | string | the line under the source name in the slot header |
| `col_label` | string | the column toggle chip's text (default: the source's `short`) |
| `summary` | string | the instance-table cell and the reference picker entry |
| `status` | `{text, tone}` | the status strip; `tone` is `ok`, `bad`, `warn` or empty |
| `flags` | array of strings | red chips before the status (e.g. `["DROP"]`) |
| `aspect` | `[w, h]` | overrides `video_aspect` |
| `channels` | object | per-step data, see below |
| `events` | array | `{k0, k1, kind, label, detail, say}`: an inclusive step span; `say` is a short caption line |
| `markers` | array | `{k, kind, label}`: one step |
| `stats` | object | numbers (or short strings) for the stats panel, the distribution tab and table sorts |
| `meta` | object | free-form, ignored by the page (keep provenance here: source paths, hashes) |

**Channels.** Each channel **must** have exactly `n` entries: a list of numbers (`null` = no value, drawn as a gap)
or a bit string such as `"000111100"` (only `0` and `1`). Index k is step k is video frame k. Store numbers
pre-rounded in display units (mm, deg) to keep data.json small; a lane's `scale` multiplies them if needed.

**Events** **must** satisfy `0 <= k0 <= k1 <= n - 1` and name a kind in `event_kinds`. A zero-length event
(`k0 == k1`) of an `instant` kind draws as a tick. Event spans are where n / N jump to and what the jump list shows.

**Markers** **must** satisfy `0 <= k <= n - 1` and name a kind in `marker_kinds`. A marker kind is an alignment
anchor unless it says `"align": false`: the Align menu offers every marker kind present in the open group.

## 4. lanes and tracks

A lane draws channels under each video, in order:

```json
{"key": "z", "label": "TCP height", "kind": "line", "min": 0, "max": 320, "units": "mm", "fmt": "int",
 "height": 46, "refs": [30], "series": [{"ch": "z"}], "shade": "hover", "def": "what it is, for the Definitions tab"}
```

| kind | draws | needs |
|---|---|---|
| `line` | one polyline per series on a fixed y range | `min < max` (**must**) |
| `area` | the same, filled from 0 (or `min`) | `min < max` (**must**) |
| `bits` | one row per series, a tick where the bit is 1 | bit-string series |
| `band` | one full-height row per series, a block where the bit is 1 | bit-string series |

Options: `series[].color` (default: the episode's source color), `series[].label` (tooltips), `refs` (dashed reference
values), `shade` (a bit channel shaded behind a line/area lane), `shade_color`, `scale`, `fmt` (`int`, `pct`, `f1`,
`f2`), `height` in px. Keep y ranges FIXED across episodes so columns compare by eye; never autoscale per episode.

A track draws events of the kinds that name it:
`{"key": "calls", "label": "tool calls", "rows": "single", "caption": true, "row_height": 14, "empty": "no transcript"}`.
`rows: "single"` puts every event in one row with its label inside the span; `rows: "kind"` gives each kind its own
thin row. `caption: true` shows the event under the cursor (label + `say`) beneath the video. `empty` is drawn when an
episode has no event on the track.

## 5. event_kinds and marker_kinds

`{"pause": {"label": "pre-close pause", "track": "micro", "color": "e1", "def": "...", "instant": false}}` -- `track`
**must** be a track key. `{"handover": {"label": "handover", "color": "ink", "dash": false, "align": true, "def": "..."}}`.
Every `def` is printed in the Definitions tab: state each threshold and its reason there.

## 6. groups and table

A group is one comparison: the episodes that play side by side.

```json
{"id": "task12", "label": "Task 12 · red mug", "sub": "one line", "columns": ["task12-base", "task12-tuned"],
 "hidden": ["task12-base"], "refs": ["demo-0042"], "refs_label": "Human demo", "align": "handover",
 "keys": {"set": "v2", "task": 12, "object": "red mug"}}
```

`columns` **must** name existing episodes (one slot each; `hidden` start unticked); `refs` are offered in a picker
as one extra, dashed column. `align` is the default anchor (a marker kind). `keys` feed the table. Group ids follow
the episode-id rule. Without `groups`, every episode becomes its own group.

```json
"table": {"noun": "tasks", "columns": [{"key": "task", "label": "Task", "mono": true}],
          "sources": ["base", "tuned"], "filters": [{"key": "object", "label": "Object"}],
          "sorts": [{"label": "Task", "by": [{"field": "task"}]},
                    {"label": "Tuned: most events", "by": [{"src": "tuned", "stat": "micro_n", "desc": true}]}]}
```

The table shows one row per group: its `keys` columns, then one cell per source present among the listed groups
(each episode's `summary`, a status dot and the viewer's verdict). Header clicks sort by a key column.

## 7. stats, dist, definitions, page

`stats`: `[{"key": "n_hold", "label": "steps holding", "fmt": "int", "units": "", "def": "...", "more": false,
"dist": true, "flag_above": null}]` -- the per-slot numbers, in order; `more: true` puts one behind a "More numbers"
disclosure; `dist: false` keeps it off the distribution tab. `dist.metrics` overrides the distribution tab's list.
`definitions`: `[{"title": "...", "items": [{"term": "...", "text": "..."}]}]`. `page`: `{"id": "rollout-inspector",
"eyebrow": "...", "heading": "...", "lede": ["paragraph", ...], "notice": "an optional dashed callout"}` -- `id` scopes
the browser-local verdict store.

## 8. Colors

Name tokens, never literal colors, so both themes work: sources `s1`..`s8` (slate, teal, amber, violet, blue, red,
green, magenta), events `e1`..`e8` (amber, red, blue, teal, violet, magenta, grey, green), and `ink`, `muted`, `ok`,
`bad`, `warn`. A `#hex` value is accepted but reads in one theme only.

## 9. The video contract

- Frame k of `v/<id>.mp4` IS step k: no title card, no padding frames, no trimming, one frame per step at the
  episode's fps. Put any title, legend or explanation in data.json, never in frames.
- H.264, yuv420p, `+faststart`, a short GOP (10) and no B-frames: a seek decodes at most 9 frames, frame k sits at
  pts k, and there is no edit list to offset t = 0. `make_viewer_site.write_video` does exactly this with PyAV.
- The page seeks with `currentTime = (k + 0.5) / fps`: mid-frame, so rounding never lands on a neighbour.
- Even dimensions (yuv420p); `write_video` pads an odd frame rather than crop it.
- A thin band on top of each frame naming who is in control and the step number costs nothing and lets a viewer
  check the readout against the picture.

## 10. A minimal example

`scripts/selftest.py --keep DIR` writes a complete two-episode site (two lanes of each kind, both tracks, markers,
a group, a table) into DIR; read its data.json as the worked example.
