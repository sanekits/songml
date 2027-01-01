"""Mix layer: transport and track mutes in one Live set over AbletonOSC.

Written for the mixroom Live; since songml#49 songml-serve runs a second one for the
studio Live (``room="studio"``), on the socket the tempo bridge uses.

Design: ``docs/mixroom-transport-design.md`` (sanekits/songml#14, #15). This module is the
M1 slice: the OSC client, the poll loop, the watched window, the command guards and the
read-after-write checks. ``songml-serve --mixroom`` (M2) serves it as ``/api/mix/*``.

Shape:

* It owns the UDP socket on AbletonOSC's fixed reply port (127.0.0.1:11001) for its whole
  life. If the port is taken, ``MixLayer.start`` raises ``MixroomPortTaken``, a
  ``SystemExit``: the server exits non-zero naming the port and the holder. There is no
  other port to fall back to.
* The socket is never closed while a reply may still be on its way: on Windows, a reply
  to an unheld 11001 comes back as ICMP port-unreachable and kills AbletonOSC's receive
  loop (WinError 10054, seen on the rig in M0). ``close`` stops polling, drains the
  in-flight queries, and only then closes.
* Sync is by polling, only while watched: some ``state()`` call in the last 10 s. Transport
  at 4 Hz, track list and loop brace at 1 Hz. At most one query per OSC address is in
  flight, so a reply's address identifies its query.
* Every command reads its guard fresh, sends, then re-reads what it changed and reports
  the read state. A missing re-read is ``unconfirmed``, never assumed.
* **Play is play-then-locate** (M0 row 3): while Live is stopped, a located
  ``current_song_time`` reads back but ``start_playing`` starts at the start marker and
  ``continue_playing`` at the last stop. So Play sends ``continue_playing`` and then
  ``set/current_song_time <the stopped position>`` in one burst, and checks Live is
  playing from that position. One method, no try-A-then-B. One read at the target is
  not that check (songml#39): while the transport is still starting Live reads a dropped
  locate back like a stopped one, then plays from its own start point (the insert
  marker). Play confirms only when a later read shows Live moving on from the target.
* **Locate works stopped or playing** (songml#41). Stopped, it confirms when Live reads
  the target back. Playing, the position is moving, so it uses Play's check: re-send the
  locate until a read sees the target and a later one sees Live moving on from it.
* **A locate while recording ends the take** (songml#55, bisect against the real studio
  Live, 2026-12-31): with ``record_mode`` on, any ``set/current_song_time`` after playback
  starts drops the flag, even one to the position Live is already at. So while Live reads
  ``record_mode`` on, Play sends no locate at all: no mute burst either (there is no jump
  to silence), just ``continue_playing``, confirmed on movement alone. Where Live starts is
  then its own resume point; if that isn't the stopped position, Play says so and never
  corrects it mid-take. A locate while playing and armed is refused.

Positions are Live beats (quarter notes) throughout. Chart-bar arithmetic belongs to the
page (design §6), never here.
"""

from __future__ import annotations

import errno
import math
import os
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TypeGuard

from songml_utils.osc import OSCArg, OSCError, decode_message, encode_message

type Clock = Callable[[], float]
type Address = tuple[str, int]
type MixState = dict[str, Any]
type Status = Literal["ok", "refused", "unconfirmed", "unreachable"]

LIVE_ADDRESS: Address = ("127.0.0.1", 11000)
REPLY_ADDRESS: Address = ("127.0.0.1", 11001)


def unreachable_reason(room: str) -> str:
    return f"{room} Live not answering: is Live open with AbletonOSC selected as a control surface?"


UNREACHABLE_REASON = unreachable_reason("mixroom")

TRANSPORT_QUERIES = (
    "/live/song/get/is_playing",
    "/live/song/get/current_song_time",
    "/live/song/get/tempo",
    "/live/song/get/signature_numerator",
    "/live/song/get/signature_denominator",
)
LOOP = "/live/song/get/loop"
LOOP_START = "/live/song/get/loop_start"
LOOP_LENGTH = "/live/song/get/loop_length"
# The arrangement loop brace (songml#26). Les can move it in Live too, so it's polled, at
# the track list's 1 Hz: it changes rarely, and a brace/loop command's re-read updates it
# at once.
LOOP_QUERIES = (LOOP, LOOP_START, LOOP_LENGTH)
# Live's Arrangement Record button (songml#53). Polled with the transport at 4 Hz, since
# Play's armed colour follows it, but not part of the transport freshness a waking state()
# waits on: reachability stays is_playing + current_song_time.
RECORD_MODE = "/live/song/get/record_mode"
NUM_TRACKS = "/live/song/get/num_tracks"
TRACK_DATA = "/live/song/get/track_data"
# track.group_track comes back as the parent group's index in song.tracks, or nil at the
# top level (songml#27 design §2.2): the tree needs it once a group sits inside a group.
TRACK_PROPS = (
    "track.name",
    "track.mute",
    "track.is_grouped",
    "track.is_foldable",
    "track.color",
    "track.group_track",
)
TRACK_MUTE = "/live/track/get/mute"
TRACK_NAME = "/live/track/get/name"

# Live reports positions as float32 over OSC.
LOCATE_TOLERANCE = 1e-3
# Slack on top of the beats Live can play between the play burst and the re-read.
PLAY_POSITION_SLACK = 0.25
# Play-then-locate on the rig (M2, 2026-11-22): a set/current_song_time sent in the same
# burst as continue_playing can land before Live's transport is actually running, and
# Live drops it like a stopped locate. So Play re-sends the locate until Live reads back
# playing at the target, up to this many tries, this many seconds apart.
PLAY_LOCATE_TRIES = 6
PLAY_LOCATE_RETRY_S = 0.05
# A read at the target while Live says playing can still be a dropped locate read back
# before the transport runs (songml#39: Play started at Live's insert marker, bar 85).
# Play re-reads after this long and needs the position to have moved on from the target.
PLAY_CONFIRM_GAP_S = 0.05
# songml#55: a locate while playing with record_mode on ends the take in Live.
ARMED_LOCATE_REASON = (
    "record armed: stop or disarm to move the playhead (a locate while recording ends the take)"
)
# After Live confirms the position, hold the jump mutes this long so audio Live already
# rendered from the old position drains before the tracks come back.
PLAY_UNMUTE_DELAY_S = 0.05


@dataclass(frozen=True)
class Timings:
    """Seconds. The defaults are the design's numbers (§3); tests scale them down."""

    transport_interval: float = 0.25
    tracks_interval: float = 1.0
    watch_window: float = 10.0
    unreachable_after: float = 1.5
    confirm_timeout: float = 0.4


@dataclass(frozen=True)
class CommandResult:
    """Outcome of a command. M2 maps ``refused`` to HTTP 409."""

    status: Status
    reason: str | None
    state: MixState

    @property
    def ok(self) -> bool:
        return self.status == "ok"


@dataclass
class _Slot:
    args: list[OSCArg]
    at: float
    seq: int


class MixroomPortTaken(SystemExit):
    """11001 is held by another process. Raised as SystemExit: songml-serve exits loudly."""

    def __init__(self, address: Address, holder: str) -> None:
        self.address = address
        self.holder = holder
        super().__init__(
            f"songml-serve --mixroom: cannot bind {address[0]}:{address[1]}, AbletonOSC's "
            f"fixed reply port: {holder}. Only one process on this host can hold it; stop "
            "that process first."
        )


type PortTaken = Callable[[Address, str], SystemExit]


def find_udp_port_holder(port: int) -> str:
    """Describe which Linux process holds UDP ``port`` (for the port-taken message)."""
    inodes: set[str] = set()
    for table in ("/proc/net/udp", "/proc/net/udp6"):
        try:
            lines = Path(table).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            cols = line.split()
            if len(cols) > 9 and int(cols[1].rsplit(":", 1)[1], 16) == port:
                inodes.add(cols[9])
    if not inodes:
        return (
            "holder not found among Linux processes (in mirrored WSL a Windows process may hold it)"
        )
    targets = {f"socket:[{inode}]" for inode in inodes}
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            for fd in (proc / "fd").iterdir():
                if os.readlink(fd) in targets:
                    cmd = (proc / "cmdline").read_bytes().replace(b"\x00", b" ").decode().strip()
                    return f"held by PID {proc.name} ({cmd or '?'})"
        except OSError:
            continue
    return f"held by socket inode {', '.join(sorted(inodes))}, owning PID not visible to this user"


class MixLayer:
    def __init__(
        self,
        *,
        live: Address = LIVE_ADDRESS,
        bind: Address = REPLY_ADDRESS,
        timings: Timings | None = None,
        clock: Clock = time.monotonic,
        room: str = "mixroom",
        port_taken: PortTaken = MixroomPortTaken,
    ) -> None:
        # ``room`` names the Live this layer drives in its reasons ("studio Live not
        # answering"); ``port_taken`` is the SystemExit raised when ``bind`` is held. The
        # studio's layer (songml#49) passes "studio" and ``StudioPortTaken``.
        self.room = room
        self.unreachable_reason = unreachable_reason(room)
        self.port_taken = port_taken
        self.live = live
        self.bind = bind
        self.t = timings or Timings()
        self.clock = clock
        self._sock: socket.socket | None = None
        self._cv = threading.Condition()
        self._slots: dict[str, _Slot] = {}
        self._inflight: dict[str, float] = {}
        self._tracks: list[dict[str, Any]] = []
        self._tracks_key: tuple[tuple[str, int, bool, bool], ...] | None = None
        self._tracks_rev = 0
        self._tracks_at: float | None = None
        self._last_watch: float | None = None
        self._last_error: str | None = None
        self._stopping = threading.Event()
        self._wake = threading.Event()
        self._threads: list[threading.Thread] = []

    # -- lifecycle -----------------------------------------------------------------

    def start(self) -> MixLayer:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind(self.bind)
        except OSError as e:
            sock.close()
            if e.errno == errno.EADDRINUSE:
                raise self.port_taken(self.bind, find_udp_port_holder(self.bind[1])) from e
            raise
        sock.settimeout(0.05)
        self._sock = sock
        self._threads = [
            threading.Thread(target=self._receive_loop, name="mixroom-recv", daemon=True),
            threading.Thread(target=self._poll_loop, name="mixroom-poll", daemon=True),
        ]
        for th in self._threads:
            th.start()
        return self

    def close(self) -> None:
        """Stop polling, let in-flight replies land on the held port, then release it."""
        if self._sock is None:
            return
        self._stopping.set()
        self._wake.set()
        self._threads[1].join(2)
        with self._cv:
            self._cv.wait_for(lambda: not self._inflight, self.t.confirm_timeout)
        self._threads[0].join(2)
        self._sock.close()
        self._sock = None

    def __enter__(self) -> MixLayer:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- OSC plumbing --------------------------------------------------------------

    def _send(self, address: str, args: list[OSCArg] | tuple[OSCArg, ...] = ()) -> None:
        """Send one message. A send the network refuses is recorded, not raised.

        On loopback a send never fails; to the studio over the LAN (songml#49) it can
        (EHOSTUNREACH once ARP gives up, ENETUNREACH while the link is down). Raised, it
        would kill the poll thread for good. The message is lost like a dropped datagram:
        its query times out, so the layer reads ``unreachable``, and ``live_error`` says
        why.
        """
        assert self._sock is not None, "MixLayer used before start()"
        try:
            self._sock.sendto(encode_message(address, args), self.live)
        except OSError as e:
            self._last_error = f"send to {self.live[0]}:{self.live[1]} failed: {e}"

    def _inflight_live(self, address: str, now: float) -> bool:
        sent = self._inflight.get(address)
        return sent is not None and now - sent < self.t.confirm_timeout

    def _fire(self, address: str, args: list[OSCArg] | tuple[OSCArg, ...] = ()) -> None:
        """Send a poll query unless one for the same address is still in flight."""
        with self._cv:
            now = self.clock()
            if self._inflight_live(address, now):
                return
            self._inflight[address] = now
            self._send(address, args)

    def _query(
        self,
        address: str,
        args: list[OSCArg] | tuple[OSCArg, ...] = (),
        timeout: float | None = None,
    ) -> list[OSCArg] | None:
        """Send a query and wait for its own reply. None if Live doesn't answer in time.

        ``timeout`` (default ``Timings.confirm_timeout``) bounds each wait: for an
        earlier query on the address to clear, then for the reply.
        """
        wait = self.t.confirm_timeout if timeout is None else timeout
        with self._cv:
            # One query per address in flight: wait out the poller's (or another command's).
            self._cv.wait_for(lambda: not self._inflight_live(address, self.clock()), wait)
            slot = self._slots.get(address)
            seq0 = slot.seq if slot else 0
            self._inflight[address] = self.clock()
            self._send(address, args)
            got = self._cv.wait_for(
                lambda: (s := self._slots.get(address)) is not None and s.seq > seq0,
                wait,
            )
            if not got:
                self._inflight.pop(address, None)
                return None
            return list(self._slots[address].args)

    def _receive_loop(self) -> None:
        assert self._sock is not None
        sock = self._sock
        while True:
            try:
                data, _peer = sock.recvfrom(65536)
            except TimeoutError:
                if self._stopping.is_set() and not self._inflight:
                    return
                continue
            except OSError:
                return
            try:
                address, args = decode_message(data)
            except OSCError as e:
                self._last_error = f"bad datagram from Live: {e}"
                continue
            self._on_reply(address, args)

    def _on_reply(self, address: str, args: list[OSCArg]) -> None:
        fire_track_data: int | None = None
        with self._cv:
            now = self.clock()
            if address == "/live/error":
                self._last_error = " ".join(str(a) for a in args)
            slot = self._slots.get(address)
            self._slots[address] = _Slot(args, now, (slot.seq if slot else 0) + 1)
            self._inflight.pop(address, None)
            if address == NUM_TRACKS and args:
                n = int(args[0])
                if n == 0:
                    self._set_tracks([], now)
                else:
                    fire_track_data = n
            elif address == TRACK_DATA:
                self._parse_track_data(args, now)
            elif address == TRACK_MUTE and len(args) == 2:
                index = int(args[0])
                if 0 <= index < len(self._tracks):
                    self._tracks[index]["mute"] = bool(args[1])
            self._cv.notify_all()
        if fire_track_data is not None and not self._stopping.is_set():
            self._fire(TRACK_DATA, [0, fire_track_data, *TRACK_PROPS])

    def _parse_track_data(self, args: list[OSCArg], now: float) -> None:
        width = len(TRACK_PROPS)
        if len(args) % width:
            self._last_error = f"track_data reply has {len(args)} values, not a multiple of {width}"
            return
        tracks: list[dict[str, Any]] = []
        for i in range(0, len(args), width):
            name, mute, grouped, foldable, color, group = args[i : i + width]
            index = i // width
            bad = _bad_group(index, group, bool(grouped), tracks)
            if bad:
                # Never build a tree from a bad parent index, and never guess one from
                # is_grouped (design §2.1): report it and keep the last good list.
                self._last_error = f"track_data: track {index} ({name}): {bad}"
                return
            tracks.append(
                {
                    "index": index,
                    "name": str(name),
                    "mute": bool(mute),
                    "grouped": bool(grouped),
                    "foldable": bool(foldable),
                    "color": int(color),
                    "group": group,
                }
            )
        self._set_tracks(tracks, now)

    def _set_tracks(self, tracks: list[dict[str, Any]], now: float) -> None:
        # Everything the panel draws a tile from except mute (rig M2: a color change in
        # Live must redraw the grid, not wait for a page reload).
        key = tuple(
            (t["name"], t["color"], t["grouped"], t["foldable"], t["group"]) for t in tracks
        )
        if key != self._tracks_key:
            self._tracks_key = key
            self._tracks_rev += 1
        self._tracks = tracks
        self._tracks_at = now

    # -- polling -------------------------------------------------------------------

    def _watched(self, now: float) -> bool:
        return self._last_watch is not None and now - self._last_watch < self.t.watch_window

    def _poll_loop(self) -> None:
        next_transport = next_tracks = 0.0
        while not self._stopping.is_set():
            now = self.clock()
            if not self._watched(now):
                next_transport = next_tracks = 0.0
                self._wake.wait(0.25)
                self._wake.clear()
                continue
            if now >= next_transport:
                for address in TRANSPORT_QUERIES:
                    self._fire(address)
                self._fire(RECORD_MODE)
                next_transport = now + self.t.transport_interval
            if now >= next_tracks:
                self._fire(NUM_TRACKS)
                for address in LOOP_QUERIES:
                    self._fire(address)
                next_tracks = now + self.t.tracks_interval
            self._wake.wait(max(0.0, min(next_transport, next_tracks) - self.clock()))
            self._wake.clear()

    # -- state ---------------------------------------------------------------------

    def _value(self, address: str) -> OSCArg | None:
        slot = self._slots.get(address)
        return slot.args[0] if slot and slot.args else None

    def snapshot(self) -> MixState:
        """The current state, without counting as a watch."""
        with self._cv:
            now = self.clock()
            ages = [
                now - s.at
                for a in ("/live/song/get/is_playing", "/live/song/get/current_song_time")
                if (s := self._slots.get(a)) is not None
            ]
            transport_age = max(ages) if len(ages) == 2 else None
            reachable = transport_age is not None and transport_age <= self.t.unreachable_after
            playing = self._value("/live/song/get/is_playing")
            beat = self._value("/live/song/get/current_song_time")
            tempo = self._value("/live/song/get/tempo")
            loop_on = self._value(LOOP)
            loop_start = self._value(LOOP_START)
            loop_length = self._value(LOOP_LENGTH)
            record = self._value(RECORD_MODE)
            return {
                "live": "ok" if reachable else "unreachable",
                "reason": None if reachable else self.unreachable_reason,
                "playing": bool(playing) if playing is not None else None,
                "beat": float(beat) if beat is not None else None,
                "tempo": float(tempo) if tempo is not None else None,
                "signature": [
                    self._value("/live/song/get/signature_numerator"),
                    self._value("/live/song/get/signature_denominator"),
                ],
                "loop": {
                    "on": bool(loop_on) if loop_on is not None else None,
                    "start": float(loop_start) if loop_start is not None else None,
                    "length": float(loop_length) if loop_length is not None else None,
                },
                # Live's read-back only: None until a read answers (songml#53).
                "record_mode": bool(record) if record is not None else None,
                "transport_age_ms": _ms(transport_age),
                "tracks": [dict(t) for t in self._tracks],
                "tracks_rev": self._tracks_rev,
                "tracks_age_ms": _ms(
                    now - self._tracks_at if self._tracks_at is not None else None
                ),
                "live_error": self._last_error,
            }

    def state(self) -> MixState:
        """The state for ``GET /api/mix/state``. Counts as a watch (keeps polling on)."""
        with self._cv:
            now = self.clock()
            waking = not self._watched(now)
            self._last_watch = now
            seq0 = {a: s.seq if (s := self._slots.get(a)) else 0 for a in TRANSPORT_QUERIES}
        if waking:
            # Polling was idle: wait for one fresh transport read rather than report stale.
            self._wake.set()
            with self._cv:
                self._cv.wait_for(
                    lambda: all(
                        (s := self._slots.get(a)) is not None and s.seq > seq
                        for a, seq in seq0.items()
                    ),
                    self.t.confirm_timeout,
                )
        return self.snapshot()

    def read_tempo(self) -> float | None:
        """One fresh tempo read, without counting as a watch. None if Live doesn't answer.

        The tempo bridge (``tempo_bridge.py``, songml#45) calls this on its own clock: it
        must see mixroom tempo changes while no panel is open, when the poll loop idles.
        """
        reply = self._query("/live/song/get/tempo")
        return float(reply[0]) if reply else None

    # -- commands ------------------------------------------------------------------

    def _result(self, status: Status, reason: str | None = None) -> CommandResult:
        return CommandResult(status, reason, self.snapshot())

    def _unreachable(self) -> CommandResult:
        return self._result("unreachable", self.unreachable_reason)

    def _unconfirmed(self, detail: str = "") -> CommandResult:
        reason = "no confirmation from Live" + (f": {detail}" if detail else "")
        return self._result("unconfirmed", reason)

    def play(self) -> CommandResult:
        """Start playback from the position Live shows while stopped (play-then-locate).

        While record-armed (songml#55) it only starts: see ``_play_armed``.
        """
        playing = self._query("/live/song/get/is_playing")
        if playing is None:
            return self._unreachable()
        if playing[0]:
            return self._result("refused", "already playing: Play never retriggers")
        target_r = self._query("/live/song/get/current_song_time")
        tempo_r = self._query("/live/song/get/tempo")
        if target_r is None or tempo_r is None:
            return self._unreachable()
        target, tempo = float(target_r[0]), float(tempo_r[0])
        # Read fresh, not from the poll: arming in Live a moment ago must count, or the
        # locate below would end the take it just armed.
        armed = self._query(RECORD_MODE)
        if armed is None:
            return self._unreachable()
        if armed[0]:
            return self._play_armed(target, tempo)
        count = self._query(NUM_TRACKS)
        if count is None:
            return self._unreachable()
        n = int(count[0])
        data = self._query(TRACK_DATA, [0, n, *TRACK_PROPS]) if n else []
        if data is None:
            return self._unreachable()
        width = len(TRACK_PROPS)
        names = [str(data[i]) for i in range(0, len(data), width)]
        audible = [i // width for i in range(0, len(data), width) if not data[i + 1]]
        # Silence the bounce (rig M2): Live plays from its last stop for about one tick
        # before the locate lands. Mutes go out before continue_playing, and AbletonOSC
        # applies messages in order, so nothing is audible until the position is right.
        for i in audible:
            self._send("/live/track/set/mute", [i, 1])
        try:
            result = self._play_then_locate(target, tempo)
            if result.ok:
                time.sleep(PLAY_UNMUTE_DELAY_S)
        finally:
            stuck = self._restore_mutes(audible, names)
        if stuck:
            return self._unconfirmed(stuck)
        return result

    def _restore_mutes(self, indices: list[int], names: list[str]) -> str:
        """Unmute what Play muted and confirm it. Returns "" or the reason it didn't stick."""
        if not indices:
            return ""
        for i in indices:
            self._send("/live/track/set/mute", [i, 0])
        width = len(TRACK_PROPS)
        still: list[int] = list(indices)
        for attempt in range(PLAY_LOCATE_TRIES):
            if attempt:
                time.sleep(PLAY_LOCATE_RETRY_S)
            data = self._query(TRACK_DATA, [0, len(names), *TRACK_PROPS])
            if data is None:
                continue
            still = [i for i in indices if i * width + 1 < len(data) and data[i * width + 1]]
            if not still:
                return ""
        listed = ", ".join(names[i] for i in still)
        return f"Play muted tracks for the jump and could not confirm unmuting: {listed}"

    def _play_armed(self, target: float, tempo: float) -> CommandResult:
        """Play while ``record_mode`` is on: start, and confirm on movement alone (#55).

        No locate goes out after the start (it would end the take), so Live records from
        its own resume point. The check is #39's without the re-send: a read while the
        transport is still starting can show the stopped position, so only a later read
        moving on from an earlier one counts, and that later read is judged against
        ``target``. Elsewhere is reported, never corrected.
        """
        sent = self.clock()
        self._send("/live/song/continue_playing")
        reason = "Live is still stopped"
        for attempt in range(PLAY_LOCATE_TRIES):
            if attempt:
                time.sleep(PLAY_LOCATE_RETRY_S)
            playing = self._query("/live/song/get/is_playing")
            pos_r = self._query("/live/song/get/current_song_time")
            if playing is None or pos_r is None:
                return self._unconfirmed()
            if not playing[0]:
                reason = "Live is still stopped"
                continue
            time.sleep(PLAY_CONFIRM_GAP_S)
            again = self._query("/live/song/get/current_song_time")
            if again is None:
                return self._unconfirmed()
            pos, later = float(pos_r[0]), float(again[0])
            if later <= pos:
                reason = f"Live reads beat {later:.2f} but its transport isn't moving"
                continue
            record = self._query(RECORD_MODE)
            if record is None:
                return self._unconfirmed()
            if not record[0]:
                return self._result(
                    "unconfirmed", "Live is playing but dropped record_mode: not recording"
                )
            reach = tempo / 60.0 * (self.clock() - sent) + PLAY_POSITION_SLACK
            if target - LOCATE_TOLERANCE <= later <= target + reach:
                return self._result("ok")
            return self._result(
                "unconfirmed",
                f"recording from Live's own start point, not beat {target:.2f} (Live read "
                f"beat {later:.2f}): a locate now would end the take",
            )
        return self._unconfirmed(reason)

    def _play_then_locate(self, target: float, tempo: float) -> CommandResult:
        self._send("/live/song/continue_playing")
        return self._locate_moving(target, tempo, "Live is still stopped")

    def _locate_moving(self, target: float, tempo: float, stopped_reason: str) -> CommandResult:
        """Send a locate and confirm Live is playing on from ``target``, re-sending it.

        Play's check (#39), shared by a locate while playing (#41): a read near the target
        is not proof, a second read must show the position moving on from it. A read that
        shows Live elsewhere means the locate was dropped, and it is sent again.
        ``stopped_reason`` is the reason given while Live reads stopped.
        """
        reason = stopped_reason

        def from_target(pos: float, sent: float) -> bool:
            reach = tempo / 60.0 * (self.clock() - sent) + PLAY_POSITION_SLACK
            return target - LOCATE_TOLERANCE <= pos <= target + reach

        for attempt in range(PLAY_LOCATE_TRIES):
            if attempt:
                time.sleep(PLAY_LOCATE_RETRY_S)
            sent = self.clock()
            self._send("/live/song/set/current_song_time", [target])
            playing = self._query("/live/song/get/is_playing")
            pos_r = self._query("/live/song/get/current_song_time")
            if playing is None or pos_r is None:
                return self._unconfirmed()
            if not playing[0]:
                reason = stopped_reason
                continue
            pos = float(pos_r[0])
            if not from_target(pos, sent):
                reason = f"Live is playing from beat {pos:.2f}, not {target:.2f}"
                continue
            # Not yet proof (#39): Live may not be running, and still start from its own
            # start point. Re-read: the transport must have moved on from the target.
            time.sleep(PLAY_CONFIRM_GAP_S)
            again = self._query("/live/song/get/current_song_time")
            if again is None:
                return self._unconfirmed()
            later = float(again[0])
            if later > pos and from_target(later, sent):
                return self._result("ok")
            if later == pos:
                reason = f"Live reads beat {pos:.2f} but its transport isn't moving"
            else:
                reason = f"Live is playing from beat {later:.2f}, not {target:.2f}"
        return self._unconfirmed(reason)

    def stop(self) -> CommandResult:
        playing = self._query("/live/song/get/is_playing")
        if playing is None:
            return self._unreachable()
        if not playing[0]:
            return self._result(
                "refused", "already stopped: a second Stop would return Live to the start"
            )
        self._send("/live/song/stop_playing")
        for attempt in range(PLAY_LOCATE_TRIES):
            if attempt:
                time.sleep(PLAY_LOCATE_RETRY_S)
            playing = self._query("/live/song/get/is_playing")
            pos = self._query("/live/song/get/current_song_time")
            if playing is None or pos is None:
                return self._unconfirmed()
            if not playing[0]:
                return self._result("ok")
        return self._unconfirmed("Live is still playing")

    def locate(self, beat: object) -> CommandResult:
        if (
            isinstance(beat, bool)
            or not isinstance(beat, int | float)
            or not math.isfinite(beat)
            or beat < 0
        ):
            return self._result("refused", f"beat must be a number ≥ 0, not {beat!r}")
        playing = self._query("/live/song/get/is_playing")
        if playing is None:
            return self._unreachable()
        if playing[0]:
            # A seek while playing (Les, 2026-12-20, #41). The position is moving, so the
            # check is Play's: seen at the target, then moving on from it.
            # songml#55: while recording, a locate ends the take. Read fresh.
            armed = self._query(RECORD_MODE)
            if armed is None:
                return self._unreachable()
            if armed[0]:
                return self._result("refused", ARMED_LOCATE_REASON)
            tempo_r = self._query("/live/song/get/tempo")
            if tempo_r is None:
                return self._unreachable()
            return self._locate_moving(
                float(beat), float(tempo_r[0]), "Live stopped during the locate"
            )
        self._send("/live/song/set/current_song_time", [float(beat)])
        reason = ""
        for attempt in range(PLAY_LOCATE_TRIES):
            if attempt:
                time.sleep(PLAY_LOCATE_RETRY_S)
            pos = self._query("/live/song/get/current_song_time")
            if pos is None:
                return self._unconfirmed()
            if abs(float(pos[0]) - beat) <= LOCATE_TOLERANCE:
                return self._result("ok")
            reason = f"Live is at beat {float(pos[0]):.3f}, not {beat}"
        return self._unconfirmed(reason)

    # -- loop brace (songml#26) ------------------------------------------------------
    # Live accepts brace and loop changes while playing, so neither is guarded on the
    # transport. AbletonOSC answers a read in the same ~100 ms tick as the write with the
    # old value, so both re-read until Live reports what was sent.

    def set_loop(self, on: object) -> CommandResult:
        """Switch looping on or off. Never moves the brace."""
        if not isinstance(on, bool):
            return self._result("refused", f"on must be a boolean, not {on!r}")
        if self._query(LOOP) is None:
            return self._unreachable()
        self._send("/live/song/set/loop", [int(on)])
        return self._confirm_song({LOOP: on})

    def brace(self, start: object, length: object) -> CommandResult:
        """Set the brace to ``length`` beats from beat ``start`` and switch looping on."""
        if not _is_beat(start):
            return self._result("refused", f"start must be a number ≥ 0, not {start!r}")
        if not _is_beat(length) or length == 0:
            return self._result("refused", f"length must be a number > 0, not {length!r}")
        if self._query(LOOP) is None:
            return self._unreachable()
        self._send("/live/song/set/loop_start", [float(start)])
        self._send("/live/song/set/loop_length", [float(length)])
        self._send("/live/song/set/loop", [1])
        return self._confirm_song(
            {LOOP_START: float(start), LOOP_LENGTH: float(length), LOOP: True}
        )

    def _confirm_song(self, want: dict[str, bool | float]) -> CommandResult:
        reason = ""
        for attempt in range(PLAY_LOCATE_TRIES):
            if attempt:
                time.sleep(PLAY_LOCATE_RETRY_S)
            wrong = []
            for address, value in want.items():
                got = self._query(address)
                if got is None or not got:
                    return self._unconfirmed()
                name = address.rsplit("/", 1)[1]
                if isinstance(value, bool):
                    if bool(got[0]) != value:
                        wrong.append(f"{name} is {bool(got[0])}")
                elif abs(float(got[0]) - value) > LOCATE_TOLERANCE:
                    wrong.append(f"{name} is {float(got[0]):g}, not {value:g}")
            if not wrong:
                return self._result("ok")
            reason = ", ".join(wrong)
        return self._unconfirmed(reason)

    # -- record arm (songml#53) --------------------------------------------------------
    # The global Arrangement Record flag. Live records because the flag is set; Play only
    # changes in that it sends no locate while it's on (songml#55). Live accepts the flag while playing, so it isn't guarded on the
    # transport; the set re-reads until Live reports what was sent, as the loop does.

    def set_record_mode(self, on: object) -> CommandResult:
        """Arm or disarm Live's arrangement record."""
        if not isinstance(on, bool):
            return self._result("refused", f"on must be a boolean, not {on!r}")
        if self._query(RECORD_MODE) is None:
            return self._unreachable()
        self._send("/live/song/set/record_mode", [int(on)])
        return self._confirm_song({RECORD_MODE: on})

    def mute(self, index: object, name: object, mute: object) -> CommandResult:
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            return self._result("refused", f"index must be an integer ≥ 0, not {index!r}")
        if not isinstance(name, str) or not isinstance(mute, bool):
            return self._result("refused", "name must be a string and mute a boolean")
        count = self._query(NUM_TRACKS)
        if count is None:
            return self._unreachable()
        if index >= int(count[0]):
            return self._result(
                "refused", f"the set changed: no track {index} any more (reload the page)"
            )
        current = self._query(TRACK_NAME, [index])
        if current is None:
            return self._unreachable()
        if current != [index, name]:
            return self._result(
                "refused",
                f"the set changed: track {index} is now {current[-1]!r}, not {name!r} "
                "(reload the page)",
            )
        self._send("/live/track/set/mute", [index, int(mute)])
        got = self._query(TRACK_MUTE, [index])
        if got is None:
            return self._unconfirmed()
        # Normalize: AbletonOSC may answer the mute as int 0/1 rather than T/F.
        if len(got) != 2 or got[0] != index or bool(got[1]) != mute:
            return self._unconfirmed(f"track {index} mute reads {got[-1]}")
        return self._result("ok")


def _bad_group(
    index: int, group: OSCArg, grouped: bool, earlier: list[dict[str, Any]]
) -> str | None:
    """Why ``group`` can't be track ``index``'s parent, or None if it can.

    A parent is a foldable track earlier in the list, and ``is_grouped`` agrees with
    whether there is one.
    """
    if group is None:
        return "is_grouped but group_track is nil" if grouped else None
    if isinstance(group, bool) or not isinstance(group, int):
        return f"group_track {group!r} is not a track index"
    if not 0 <= group < index:
        return f"group_track {group} is not an earlier track"
    if not earlier[group]["foldable"]:
        return f"group_track {group} is not a group (not foldable)"
    if not grouped:
        return f"group_track {group} but not is_grouped"
    return None


def _is_beat(value: object) -> TypeGuard[int | float]:
    """A finite number ≥ 0 that JSON gave as a number (not a bool)."""
    return (
        not isinstance(value, bool)
        and isinstance(value, int | float)
        and math.isfinite(value)
        and value >= 0
    )


def _ms(seconds: float | None) -> int | None:
    return None if seconds is None else round(seconds * 1000)
