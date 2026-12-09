# Track tree panel in songml-serve: design

*Mark, 2026-12-08, for sanekits/songml#27 (bert-threads task
k-20261205-songml-track-tree-design-build, wake 20261208-191942-1357829).
This is a design document. It contains no code. It builds on
`docs/mixroom-transport-design.md` (#15, "the transport design") and
`docs/transport-sheet-sync-design.md` (#20, "the sync design"). Their
mix layer, API, panel and sync features are deployed.*

Tags, as in the earlier designs: **[Les]** marks a decision that belongs
to Les, each also listed as one line in §10. **[default]** marks an
engineering choice that stands unless someone objects. **[rig]** marks
something only the mixroom can confirm.

---

## 0. Summary

Les asked for this on 2026-12-05, after using the deployed panel at the
piano. The mute tile grid makes it very hard to find the track he wants:
tiles cut names short and flatten the group structure. He wants three
things:

1. **A vertical tree that pops out from the right.** Groups are parent
   nodes and tracks are leaves, with full names readable. It replaces the
   tile grid.
2. **Hide a track or a group, and have it stay hidden** across sessions
   until he un-hides it.
3. **The panel hides when not in use.**

The transport bar stays as it is.

The design in one paragraph:

- **The tile tray goes. A right-side drawer takes its place.** The bar's
  existing toggle button, in the same place, opens and closes the drawer
  instead of the tray. Nothing else in the bar changes. The drawer
  overlays the chart and doesn't reflow it (§3).
- **The drawer closes itself** when Les presses Play, taps outside it,
  or leaves it untouched for 10 s. It also closes from its own × or the
  toggle. Every page load starts with it closed (§6).
- **Groups:** a row's chevron expands or collapses it. That state
  belongs to the page and is independent of Live's fold state. Tapping a
  group row mutes the group track itself, which is what Live does.
  Children of a muted group show as "silenced by group". Hiding a group
  hides its whole subtree (§4).
- **Hide and un-hide happen in a manage mode** (`Hide…` in the drawer
  header). In manage mode, every node shows in its tree position and a
  tap toggles hidden. Outside it, hidden nodes aren't drawn at all. A
  footer line counts what's hidden and flags hidden tracks that are
  muted (§5).
- **Hide state lives in `localStorage`** (Les, 2026-12-06), keyed by
  **name path**: the track's name with its group ancestry, e.g.
  `["Drums", "Kick"]`. A renamed track reappears, which is the safe way
  to fail (§5.3).
- **Data: one more property in an existing query.** The current payload
  (`grouped`, `foldable`, `color`, `tracks_rev`) is enough for one level
  of groups. It is **not** enough for groups inside groups: `is_grouped`
  says a track has a parent but not which one. AbletonOSC's
  `track_data` already returns `track.group_track` as a parent index, so
  the mix layer adds that property to the `track_data` call it already
  makes. That means no new OSC address, no new route and no change to
  AbletonOSC or Live. The codec learns OSC nil (§2).
- **Three slices:** R0 parent index, R1 tree and drawer, R2 hide (§9).

---

## 1. Starting point

What the app has today that this design uses or replaces:

- **The panel** (`_MIX_HTML`/`_MIX_CSS`/`_MIX_JS` in `html_exporter.py`)
  is a fixed bottom strip: Play, Stop, `|◀ 1.1`, `◀ bar`, `bar ▶`,
  position readout, Follow, tempo/meter, Live status, message area, and
  at the right end a ▴/▾ toggle. Below the strip, a **tray** (up to 40 vh,
  scrolling) holds the **mute grid**. Tiles are 112 × 44 px and show the
  name in two clamped lines, the track colour on the left edge, a "group"
  marker on group tracks, and a double edge on grouped tracks. The open
  or closed tray state persists in `localStorage` (`songml.mix.expanded`).
- **Polling:** 4 Hz while the tray is open or Live is playing, otherwise
  1 Hz. Polling stops while the tab is hidden. The grid is rebuilt only
  when `tracks_rev` changes, and mute classes are re-applied on every
  state.
- **`GET /api/mix/state`** `tracks`: `{index, name, mute, grouped,
  foldable, color}` per entry of `song.tracks`, in Live order. Group
  tracks and normal tracks are included; returns and master are not.
  `tracks_rev` changes when any name, colour, `grouped` or `foldable`
  changes, but not on mute.
- **`POST /api/mix/mute {index, name, mute}`** re-reads the track's name
  and refuses if it isn't `name` any more ("the set changed … reload the
  page"). The response carries the re-read state. The page shows only
  state it has read back.
- **Tap a bar** (sync design §5) locates on a `click` in the chart while
  stopped.
- **The sync design's visible region** is measured vertically (window
  top to panel top). It doesn't depend on anything at the right edge.

## 2. Data: group ancestry

### 2.1 What the current payload can and can't say

Live lists `song.tracks` flat, in arrangement order. Each group track
comes straight before its contents. `is_foldable` marks a group track.
`is_grouped` marks a track that sits in *some* group. For one level of
groups that's enough: a foldable track opens a group, and the grouped
tracks after it belong to it until the first ungrouped one.

It isn't enough once there's a group inside a group:

```
0 Band        foldable
1   Drums     foldable grouped
2     Kick    grouped
3     Snare   grouped
4   Bass      grouped        <- in Band or in Drums?
```

Track 4 reads the same either way. If the tree guessed, it would put
Bass under Drums. Les would then hide or mute the wrong subtree, and
nothing on screen would tell him. That's a masking default, so the
design doesn't guess.

### 2.2 The fix: `track.group_track` in the existing query [default]

AbletonOSC's `/live/song/get/track_data` (checked in the copy installed
on the rig, `song.py`) reads any `track.<prop>` with `getattr`. A
property whose value is a `Live.Track.Track` comes back as that track's
index in `song.tracks`. `group_track` is such a property: it's the
parent group track, or `None` at the top level, and python-osc sends
`None` as OSC nil (`N`).

So:

- `mixroom.TRACK_PROPS` gains `track.group_track`. It's the same
  `track_data` call, one value wider per track.
- Each track in the payload gains **`group`**: the parent's index, or
  `null`. `grouped` and `foldable` stay. `grouped` equals
  `group !== null`, and the page draws from `group` and `foldable`.
- `tracks_rev`'s key includes `group`, so moving a track between groups
  rebuilds the tree.
- **`osc.py` decodes tag `N` as `None`.** The decoder doesn't know that
  tag today. As things stand it would hit the unknown-tag error, so a
  rig without the codec change fails loudly instead of drawing a wrong
  tree.
- **Validation:** if a `group` isn't the index of a foldable track that
  comes earlier in the list, the mix layer reports a `track_data` error
  (the same `last_error` path as a bad reply width). It doesn't build a
  tree from it.
- **`fake_abletonosc`** gains `group_track` on `FakeTrack` and a nested
  group in its default set.

It's one property in a call the mix layer already makes, so it adds no
new Live-side surface. **[rig]** Slice R0's rig check confirms the
index and the nil on the mixroom's Live 12.

I rejected these alternatives:

- **Infer nesting from `is_grouped` alone.** That's the guess from
  §2.1.
- **Support only one level and flag nested sets.** It's no cheaper than
  §2.2 and gives up a real case: group buses inside a band group.
- **`/live/song/export/structure`.** It has the parent index too, but it
  writes a JSON file on the Windows side, with every device parameter in
  it.
- **Use `is_visible` or `fold_state` to work out nesting.** It depends
  on how Les left the arrangement folded.

## 3. The drawer

### 3.1 Placement and size

- A `position:fixed` drawer on the **right edge**, from the window top
  down to the top of the transport strip. It **overlays** the chart and
  doesn't push it **[default]**. Pushing would narrow the chart grid,
  reflow every strip and move the playhead box and the scroll position,
  each time the drawer opened. The drawer is transient (§6), so covering
  the right-hand bars for a few seconds costs less.
- **Width:** `min(420px, 90vw)` **[default, rig]**. It's sized so that
  Les's longer track names fit in one or two lines at 18 px. It is tuned
  at the R1 rig session on the piano touchscreen.
- It slides in from the right (150 ms) and has a shadow on its left
  edge. When it opens, it scrolls to the top. When the tree is rebuilt
  while it's open, it keeps its scroll position.
- The body's bottom padding doesn't change. The drawer doesn't touch the
  bottom strip, and the tray that used to need room there is gone.

### 3.2 Rows

- **One row per visible node**, in Live order, indented 24 px per depth
  level. A row is at least 56 px tall (the transport design's touch rule,
  which replaces the 44 px tile exception), with 4 px between rows.
- **Full name**, 18 px, wrapping onto as many lines as it needs. No
  clamping and no ellipsis. Wrapping replaces truncation because Les's
  complaint was about names he couldn't read.
- The **track colour** is a 10 px bar at the row's left edge, as on the
  tiles.
- **Mute look:** the same Track Activator meaning as the tiles. A
  sounding row is lit, and a muted row is dark with its name struck
  through.
- **Group rows** are bold, with a chevron target (56 × 56, ▸/▾) at the
  left of the name. A collapsed group shows a quiet count after its name:
  `· 2 of 7 muted`, counting the leaves under it. Hidden leaves count too
  (§5.2).
- **Tap targets:** the chevron expands or collapses. **The rest of the
  row toggles mute.** That's the `click` rule from the sync design §5.1,
  so a drag that scrolls the drawer doesn't mute anything.
- **Busy and errors:** the same as tiles today. The tapped row shows the
  busy outline until the re-read state arrives. A refusal or
  "no confirmation" shows in the strip's message area. Every row is
  disabled while a command is in flight or Live is unreachable.
- **Header** (sticky): `Tracks`, then `Hide…` (§5.1), then `×`. Each is
  a 56 px target.
- **Footer** (sticky, shown only when something is hidden):
  `9 hidden · 1 of them muted`. The "muted" part is amber, because a
  muted track that's hidden is easy to forget (§5.2).

### 3.3 Interplay with the chart

- **Tap a bar:** while the drawer is open, a tap in the chart closes the
  drawer and **does nothing else** (§6.2). It doesn't locate. A tap meant
  to dismiss the drawer shouldn't move the transport.
- **Playhead and auto-scroll** don't change. The visible region is
  vertical (§1), and the drawer doesn't change the panel's height. The
  sync design's "tray expanding over the playhead's row" re-entry case
  (§4.3 there) goes away with the tray.
- **Poll rate:** "4 Hz while the tray is open" becomes "4 Hz while the
  drawer is open". The rest of the rule stays.
- **Edit overlay:** it covers everything as before. Opening the editor
  closes the drawer.

## 4. Group semantics

### 4.1 Expand and collapse: the page's own state [default]

The chevron folds the drawer's tree only. Live's `fold_state` is
**neither read nor written**.

- Live's fold state is how Les arranged the session view at the Live
  machine. It's a layout choice for a different screen. Folding a group
  at the piano shouldn't rearrange Live, and a group folded in Live may
  well be one he wants open at the piano.
- Reading it would cost one more property and give the drawer a second
  meaning of "collapsed" for no clear gain.

Default: **all groups expanded**. A collapse persists in the same
`localStorage` store as hide (§5.3), with the same key, so a group Les
keeps folded stays folded.

I rejected these alternatives:

- **Mirror Live's fold state, read-only.** It's the layout-coupling
  problem above.
- **Write fold state to Live.** Writing to Live for a display preference
  is a side effect nobody asked for.

### 4.2 Parent mute is the group track's own mute

Tapping a group row sends the existing `POST /api/mix/mute` for **the
group track's own index**, exactly as the group tile does today. That's
Live's behaviour: a muted group silences its contents, and each child
keeps its own mute state.

The drawer shows that honestly:

- A child of a muted group (at any depth) that isn't muted itself is
  drawn **"silenced by group"**: dimmed, but **not** struck through. Its
  name is readable, and it plainly isn't sounding. It's still tappable,
  and a tap toggles its own mute, which takes effect once the group is
  un-muted.
- No "mute all children" action. It would overwrite the children's own
  mute states, and Live has no such gesture either.

### 4.3 Hiding a group hides its subtree

- Hide is a flag **on a node**. A node is drawn only if neither it nor
  any ancestor is hidden.
- Hiding a group doesn't touch its children's own flags. Un-hiding the
  group brings back the subtree as it was, and a child that was hidden
  on its own stays hidden.
- A group whose children are all hidden still shows, as a row with no
  children and its own mute. It's still a sound source.

## 5. Hide and un-hide

### 5.1 Manage mode [Les]

`Hide…` in the header turns on **manage mode**. The header then reads
`Hiding — tap to hide or show` and the button becomes `Done`.

- **Every node** is drawn in its tree position, including hidden ones
  and the subtrees of hidden groups. Hidden nodes are drawn at 40 %
  opacity with an "eye-off" mark. Nodes hidden only because an ancestor
  is hidden are dimmed and not tappable, which shows that un-hiding the
  parent brings them back.
- **A row tap toggles that node's hidden flag.** Mute is off in manage
  mode, so a tap meant for hide can't mute a track by mistake.
- Chevrons still work, and collapsed groups stay collapsed.
- `Show all` in the header clears the hidden flags of **every node in
  the current set**. It asks for one confirming tap (`Show all 9?`).
  Entries for tracks not in this set are left alone (§5.3).
- `Done`, `×`, or the drawer closing (§6) leaves manage mode. Page loads
  always start in normal mode.

Outside manage mode, hidden nodes aren't drawn at all. There's no
in-place affordance per row, so the working tree stays clean, which was
the requirement.

I rejected these alternatives:

- **A collapsed "Hidden" section at the bottom.** It lifts hidden nodes
  out of their tree. "Kick" would show without "Drums", and un-hiding a
  group from a flat list is confusing. It also needs its own rules for a
  hidden child inside a hidden group.
- **A per-row hide button in normal mode.** That's a second target on
  every row, next to the mute target, at the piano, which invites
  accidental hides and clutters every row.
- **Long-press to hide.** The transport design rules out hover and hold
  affordances, and nothing on the screen would hint that it exists.

### 5.2 Hidden but muted

A hidden track can be muted. It may have been muted before it was hidden,
or muted in Live later. That silence can't be seen in the tree, so:

- The footer (§3.2) counts **hidden leaves that are muted** and shows
  the count in amber.
- A collapsed group's `n of m muted` count includes its hidden leaves.
- In manage mode, a hidden muted track shows its muted look as well as
  the hidden mark.

The drawer never un-mutes on hide, and never hides on mute. Hide only
filters the view. It doesn't act on the mix.

### 5.3 Persistence and keying

Les ruled on 2026-12-06 that `localStorage` is acceptable. The benefit
goes to a few long-lived browser sessions (mostly the piano
touchscreen), and having to redo hides now and then is fine. So
**hide and collapse state live in `localStorage`**. Server-side storage
is considered below and not chosen.

**Key: the name path [Les].** A node's identity is the list of names
from the top-level ancestor down to the node itself, built from the
`group` chain in §2.2:

```
["Band", "Drums", "Kick"]
```

- **Not the index.** Inserting a track in Live would shift every index
  after it, and the wrong tracks would hide.
- **Not the name alone.** Les's sets reuse names under different groups
  (`L`/`R`, `Audio 1`, `Click`). The path tells them apart.
- **Same path twice** (two tracks with the same name in the same group):
  both get the same key, so hiding one hides both. This is accepted. An
  ordinal suffix would re-key on every insert, which is worse. In manage
  mode, both rows show the same state, so the effect is visible.
- **Renames:** a renamed track or group has a new key, so it **shows up
  again**. That's the safe failure. A stale key can never hide a track
  Les needs. He hides it again once. Renaming a group re-shows its
  subtree the same way.
- **One store for all sets.** AbletonOSC doesn't name the open set (sync
  design §2.3), so keys can't be per set. A path hidden in one set is
  hidden in every set that has that path. For Les's sets, which come from
  a shared template, that's mostly a gain: hide `Click` or `Guide` once
  and it's hidden everywhere. The cost is that a path he wants in one
  set but not another can't be both. **[Les]**
- **Stale entries** (paths that aren't in the current set) are kept.
  They may belong to another set. There's no pruning and no cap: the
  store is a few kilobytes at most.

**Format** **[default]:** one key, `songml.mix.tree.v1`, holding JSON:

```json
{"hidden": [["Band","Drums"], ["Click"]], "collapsed": [["Band","Keys"]]}
```

Name lists are JSON arrays, not joined strings, so a `/` in a track name
needs no escaping. The page reads the key once at load, and writes it on
every hide, show or collapse change. Another tab of the same browser
picks up the change through the `storage` event.

**No silent fallbacks** (the review rules):

- If `localStorage` throws, for example in private mode or with storage
  blocked, hide and collapse still work for the page's lifetime. The
  drawer footer says `hide not saved: browser storage unavailable`. It
  doesn't quietly forget. (The existing `songml.mix.expanded`
  try/catch goes away with the tray.)
- If the stored value doesn't parse as format v1, the page doesn't treat
  it as empty. The footer says `saved hide list unreadable`, the page
  doesn't overwrite it on its own, and `Show all` (with confirmation)
  replaces it with a fresh v1 value.

**Server-side storage, considered and rejected.** Its gain would be the
same hide set on every device. Its cost is a new token-gated write route,
a state file under the service user, a format with migration,
concurrent writes from two tabs, and deploy and backup handling for one
more piece of state. For a convenience that mostly matters on one device
(Les's ruling), that cost is the expensive part he asked this design to
avoid. If a second device turns out to matter, the v1 JSON above is the
file format, and the change is local to the load and save functions.

## 6. Hiding when not in use

### 6.1 Summon [Les]

The **existing toggle button** at the right end of the transport strip
opens and closes the drawer. Its slot, size and position stay the same.
Only its glyph and label change: from ▴/▾ "Show track mutes" to
`☰ Tracks`, highlighted while the drawer is open. That's the only change
in the bar. Every transport control, the readout and the message area
stay as they are, and the bar's height doesn't change.

I rejected these alternatives:

- **An edge tab or swipe-in from the right edge.** A swipe at the screen
  edge conflicts with the browser's own edge gestures on touch, and a
  floating tab would sit over the chart all the time.
- **A new button next to the toggle.** It would leave the toggle with
  nothing to do and make the bar wider.

### 6.2 Auto-hide rule [Les]

The drawer closes on any of these:

1. **Play is pressed** (the button, or Space once #29 lands). Pressing
   Play means Les has finished setting up his mutes. Stop doesn't close
   it.
2. **A tap outside the drawer**, on the chart or on the strip's
   non-control area. A tap on the chart only closes the drawer, as in
   §3.3. A tap on a strip control does that control's job *and* closes
   the drawer.
3. **10 s with no touch inside the drawer** **[Les: value]**. Any
   `pointerdown`, scroll or key in the drawer restarts the timer, and so
   does a command in flight. **Manage mode lengthens it to 30 s**, since
   reading the whole tree takes longer.
4. `×`, the toggle again, or `Esc` (desktop).
5. The edit overlay opening, or the tab going hidden.

On page load it's always closed. `songml.mix.expanded` is retired and
its key is removed on first load. The drawer's open state isn't
persisted, because a drawer that reopens on every load is permanently
in use.

Why a timer here, when the sync design rejected "snap back after idle"
(its §4.2)? The cost of guessing wrong is different. An idle snap-back
*moves the chart* while Les may be reading it. An idle drawer close
moves nothing and *uncovers* chart, and getting the drawer back is one
tap on a button that never moves. Muting while playing still works: a
mute is a tap, the drawer stays open during the play, and it closes
after the last touch.

I rejected these alternatives:

- **Manual close only.** It misses the requirement: a forgotten drawer
  covers the right-hand bars for the whole take.
- **Close on Play only.** A drawer opened while playing, or opened and
  left while stopped, stays up.
- **Close after every mute.** Les often sets several mutes in a row.

## 7. Live changes while the drawer is open

- **`tracks_rev` changes** (a rename, regroup, colour change, added or
  removed track): the tree rebuilds with its scroll position kept.
  Expand/collapse and hide apply by key, so they survive. A renamed node
  shows up again (§5.3).
- **A mute in flight across a rebuild:** the existing name check in
  `POST /api/mix/mute` refuses with "the set changed", and the strip
  shows it, as it does today.
- **Live unreachable:** the rows grey out, as the tiles do today. The
  tree stays, built from the last state read, so names stay readable
  while Les looks at what's wrong.
- **An empty set:** `No tracks in the mixroom set.`, as today.

## 8. What changes where

| file | change |
|---|---|
| `osc.py` | decode `N` (nil) as `None`. Encode `None` as `N` too, for the fake's sake |
| `mixroom.py` | `track.group_track` in `TRACK_PROPS`. `group` in each track. `group` in the `tracks_rev` key. Parent-index validation (§2.2) |
| `fake_abletonosc.py` | `FakeTrack.group_track`. A nested group in the default set |
| `html_exporter.py` (`_MIX_HTML`, `_MIX_CSS`) | tray and grid out, drawer in. Toggle glyph and label |
| `html_exporter.py` (`_MIX_JS`) | tree build from `group`, rows, chevrons, mute, silenced-by-group, manage mode, store load and save, footer counts, the auto-hide rules, tap-outside handling ahead of tap-a-bar, poll rule wording |
| `web_server.py`, routes, `/api/mix/*` shape | **no change**, apart from the extra `group` field in the state that the mix layer passes through |
| `CLAUDE.md` (repo) | `html_exporter` row: drawer in place of the mute grid |

Without `--mixroom` or without the write token, the page stays as it is
today: no panel, no drawer.

## 9. Slices and sequencing

| slice | content | tested by | depends |
|---|---|---|---|
| **R0 parent index** | §2.2 | pytest: codec round-trips `N`; `group` in state for flat and nested sets; `tracks_rev` changes on regroup; a bad `group` (not foldable, or later in the list) gives a `track_data` error and no tracks. At the rig: state against a set with a nested group shows the correct parent indices and `null` at top level | — |
| **R1 drawer and tree** | §3, §4, §6, §7 (no hide yet) | pytest: drawer markup present only with the panel; tray markup gone. Browser against the fake: open, close, auto-close on Play, tap outside, 10 s, Esc; tap outside doesn't locate; nested tree in order; chevron persists; group mute and silenced-by-group; long names wrap. At the rig: find and mute a named track at the piano; width tuning; 10 s feel | R0 |
| **R2 hide** | §5 | browser against the fake: hide a leaf or a group and reload, still hidden; un-hide the group, child's own flag kept; footer counts and hidden-muted amber; rename in the fake re-shows; `Show all` confirms and leaves other paths alone; storage blocked → footer message; corrupt value → footer message and no overwrite | R1 |

Each slice is one PR and goes live through the usual path (release, then
`setup.sh songml` as `songml`, then restart the unit). R0 changes
nothing on screen and can ship alone. R1 is the one Les will see.

**Sequencing with #29** (Space toggles Play/Stop, open): R1 starts from
main after #29 lands, since both edit `_MIX_JS`. R0 doesn't touch
`html_exporter.py` and can go first. This design PR touches only
`docs/` and can be reviewed now.

## 10. Decisions for Les

1. **Un-hide path:** a `Hide…` manage mode, with the whole tree in place
   and tap to toggle (recommended, §5.1). The alternatives are a
   "Hidden" section at the bottom, or a hide button on every row.
2. **Hide keying:** by name path, one store for all sets, so `Click`
   hidden once is hidden in every set (recommended, §5.3). Renamed
   tracks reappear.
3. **Summon:** the existing toggle at the right end of the bar becomes
   `☰ Tracks` (recommended, §6.1). This is the only change in the bar.
4. **Auto-hide:** close on Play, a tap outside, or 10 s untouched (30 s
   in manage mode) (recommended, §6.2). The other options are manual
   only, or close on Play only. If you pick the timer, the values are
   yours.

Engineering choices that stand unless someone objects: `group_track` in
the existing `track_data` query, no inference (§2.2); the drawer
overlays the chart (§3.1); a tap outside only closes, it doesn't locate
(§3.3); expand/collapse is page-local and Live's fold state isn't
touched (§4.1); a group row mutes the group track only, children show
"silenced by group" (§4.2); hide is a node flag, the subtree follows its
ancestors (§4.3); hidden-but-muted is flagged (§5.2); store format v1
with loud failures (§5.3); 56 px rows, full names wrapped (§3.2);
slices R0 → R1 → R2, R1 after #29 (§9).
