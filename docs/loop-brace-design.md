# Loop brace from the mix panel: design note

Issue: sanekits/songml#26. Builds on the mixroom panel
(`docs/mixroom-transport-design.md`) and transport-sheet sync
(`docs/transport-sheet-sync-design.md`).

## Settled by Les (2026-12-05, on #26)

- **The brace is set by a drag on the sheet.** The press lands on the loop's
  first bar, at beat 1. The release lands on its last bar, which is included:
  `loop_start = beat(first)`, `loop_length = (last − first + 1)` bars.
- **Finishing the drag switches looping on.**
- **A separate Loop toggle** switches looping on and off. It never moves or
  clears the brace. Switching it back on uses the existing brace.

## Live surface (checked against the installed AbletonOSC)

The installed copy is `C:\ProgramData\Ableton\Live 12 Suite\Resources\MIDI Remote Scripts\AbletonOSC`.
In `abletonosc/song.py`, `loop`, `loop_start` and `loop_length` are in
`properties_rw`. So `/live/song/get/<prop>` and `/live/song/set/<prop>` both
exist. `_set_property` is a plain `setattr(song, prop, params[0])`. Positions
are in beats (quarter notes), like `current_song_time`. `loop` is a bool. The
layer sends 0/1 for it, the same as track mute.

## Telling a loop drag from a scroll drag: an armed "Set loop" button

A plain drag on the sheet still scrolls, and a plain tap still locates
(sync §5). The strip gets a **Set loop** button. It arms the sheet for **one**
gesture:

- While armed, the button is lit, the strips get `touch-action:none` (a
  finger drag doesn't scroll), and the cursor is a crosshair.
- Press on a bar, drag, release on a bar. Each bar under the finger goes
  yellow as the drag passes it. The release sends `POST /api/mix/brace` and
  disarms.
- A tap while armed (press and release on the same bar) makes a one-bar
  loop. A backwards drag covers the same bars as a forwards one, from the
  earlier bar.
- Releasing off the chart, a cancelled pointer (`pointercancel`), Escape, or
  a second press on Set loop all disarm without sending anything.
- The click that follows the release is swallowed, so a brace gesture never
  also locates.
- The **L** key (l or L) does what a tap on Set loop does: arm, or disarm
  when armed (#37). Not while typing (edit overlay open, focus in a field),
  not with Ctrl/Alt/Meta, and a held L is one press. It goes through the
  button's own click, so L does nothing while the button is disabled.

Options I considered and rejected:

- **(a) Drag on the bar-number row only.** That row is about 16 px tall. The
  transport design asks for touch targets of 56 px or more (§4.1). The
  touchscreen is the main way Les uses this. A tap on that row already
  locates (T3), so a one-bar loop would collide with locate. Making the row
  taller changes the layout of every chart.
- **(c) Long-press, then drag.** Touch browsers start panning before a long
  press can register, unless panning is turned off everywhere, which kills
  scrolling. Long presses also select chord text (the reason the strips have
  `user-select:none`), and the timing is fiddly at the piano.

The armed button costs one extra tap for each brace. In return it is
explicit, it leaves scroll and tap-to-locate exactly as they are, and every
bar is a full-size target.

## Showing the brace

- The state poll carries `loop: {on, start, length}`, read at the 1 Hz
  track-list rate. The brace changes rarely, and a brace or loop command's
  re-read updates it immediately. Les can also move the brace in Live; the
  sheet shows Live's brace within about 1 s.
- Bars that overlap the brace get `.loop-in` on their `.bar-num` cell. The
  cell is solid blue when looping is on and hatched when it is off. Nothing
  is drawn while bar sync is off (§2.3); the Loop button still works.
- The Loop button is lit when looping is on. It names the brace in Live bars,
  the way the position readout counts: `Loop 9–16`, `Loop bar 5`, or
  `Loop beats 33.5+6` if the brace doesn't fall on whole bars.

## Guards and Live behaviour

- **Allowed while playing.** Live takes brace changes during playback, and
  setting a loop to practise over is a while-playing act. This is unlike
  locate: a brace change doesn't jump the playhead.
- **Read-after-write:** `brace` sends `set/loop_start`, `set/loop_length` and
  `set/loop 1`. `loop` sends `set/loop`. Each then re-reads until Live
  reports what was sent, retrying as Stop and locate do: AbletonOSC answers a
  read in the same ~100 ms tick as the write with the old value. If Live
  never confirms, the result is `unconfirmed` (504), and the reason names the
  property that didn't land.
- **Refused (409):** `start` that isn't a number ≥ 0, `length` that isn't a
  number > 0, or `on` that isn't a boolean. The page also refuses a bar that
  falls before Live's bar 1 (a negative `data-beat` under `Live-Bar-1:`).
- **Play and the brace:** Play still starts from the stopped position (the
  Play burst is unchanged). If that position is before the brace, Live plays
  into the loop. If it is after the brace, Live plays on past it. That is
  Live's own behaviour. To start inside the loop, tap its first bar before
  Play. Moving the playhead automatically when a brace is set was not asked
  for, and it isn't built.

## Not covered by the fake

The fake AbletonOSC stores and reports the brace. It doesn't wrap playback
at the loop end, so the playhead's jump back at the loop end is checked on
the rig. Dead reckoning already re-anchors on a jump of more than 1 beat
(sync §3.1).
