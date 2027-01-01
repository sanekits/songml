"""Fake AbletonOSC: a loopback UDP simulator of the calls the mix layer uses.

Run standalone for off-rig development (M2 points a dev ``songml-serve --mixroom`` at it)::

    python -m songml_utils.fake_abletonosc [--port 11000] [--reply-port 11001]

It reproduces the AbletonOSC behaviour the mixroom design depends on, including the two
things the M0 spike found on the real rig (sanekits/songml#14, 2026-11-22):

* **Locate is ignored while stopped.** ``set/current_song_time`` while stopped reads back
  the new value, but ``start_playing`` starts at the insert marker and
  ``continue_playing`` resumes where Live last stopped. A set while playing moves the
  playhead.
* **A click in Live's arrangement** (``click_arrangement``, songml#39) moves the insert
  marker and the stopped position, and Live then starts from there: Les's bar-85 report,
  where Play started at the green insert marker he had last clicked in Live itself.
* **The transport starts late** (``start_latency``, rig M2). For that long after
  ``continue_playing``/``start_playing`` Live reads ``is_playing`` true but its transport
  isn't running: ``current_song_time`` still reads the stopped value, and a locate is
  dropped like a stopped one (it reads back, then the transport starts from Live's own
  start point anyway).
* **A locate while recording ends the take** (songml#55, bisect on the real studio Live,
  2026-12-31). A ``set/current_song_time`` received while playing (including while the
  transport is still starting) with ``record_mode`` on drops ``record_mode`` and counts one
  in ``takes_ended``, even when it targets the current position. Not modelled: a locate
  while stopped (unverified on the rig).
* **A reply to an unheld 11001 kills the receive loop** (WinError 10054 on Windows).
  Before every reply the fake checks that the reply port is held; if it isn't, the fake
  stops answering for good and records ``dead_reason``.

Faults for tests: ``silent`` (receive but never answer), ``ignore`` (addresses whose
*effects and replies* are dropped), and ``reply_delay`` (seconds added before each reply).
``stale_loop_reads`` makes the next N reads of a loop property after its set return the
old value (AbletonOSC answers a same-tick read before the write lands); ``stale_tempo_reads``
does the same for ``set/tempo`` (the studio end of the tempo bridge, songml#45), and
``stale_record_reads`` for ``set/record_mode`` (record arm, songml#53).
``drop_playing_locates`` loses the next N ``set/current_song_time`` sent while the
transport runs (songml#41: the locate-while-playing re-send). ``int_mutes`` answers ``track/get/mute`` with int 0/1 instead of T/F, which real
AbletonOSC may do.
"""

from __future__ import annotations

import argparse
import contextlib
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from songml_utils.osc import OSCArg, OSCError, decode_message, encode_message

type Clock = Callable[[], float]


@dataclass
class FakeTrack:
    name: str
    mute: bool = False
    is_grouped: bool = False
    is_foldable: bool = False
    color: int = 0x808080
    # The parent group track's index, or None at the top level (Live's track.group_track,
    # which AbletonOSC sends as the index, or nil).
    group_track: int | None = None


@dataclass
class FakeSong:
    """Scripted Live set state. Mutate it directly from tests (under ``FakeAbletonOSC.lock``)."""

    tempo: float = 120.0
    signature_numerator: int = 4
    signature_denominator: int = 4
    tracks: list[FakeTrack] = field(default_factory=list)
    playing: bool = False
    # While stopped: the value get/current_song_time reads back.
    stopped_time: float = 0.0
    # Where continue_playing resumes from (the last stop position).
    last_stop: float = 0.0
    # Live's insert marker (the green mark in Arrangement View): where start_playing starts.
    insert_marker: float = 0.0
    # While playing: position = play_base + (now - play_t0) * tempo / 60. Until play_t0 the
    # transport is still starting (start_latency) and the position reads stopped_time.
    play_base: float = 0.0
    play_t0: float = 0.0
    # The arrangement loop brace, in beats. The fake doesn't wrap playback at the brace.
    loop: bool = False
    loop_start: float = 0.0
    loop_length: float = 16.0
    # Live's Arrangement Record button (Song.record_mode, songml#53). Tests flip it directly
    # to model Les arming in Live itself.
    record_mode: bool = False


class FakeAbletonOSC:
    def __init__(
        self,
        song: FakeSong | None = None,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        reply_port: int = 11001,
        clock: Clock = time.monotonic,
    ) -> None:
        self.song = song if song is not None else FakeSong()
        self.reply_port = reply_port
        self.clock = clock
        self.lock = threading.RLock()
        self.silent = False
        self.ignore: set[str] = set()
        self.reply_delay = 0.0
        self.int_mutes = False
        self.stale_loop_reads = 0
        self.stale_tempo_reads = 0
        self.stale_record_reads = 0
        self._stale: dict[str, tuple[OSCArg, int]] = {}  # prop -> (old value, reads left)
        # Seconds after continue/start_playing during which a locate is dropped (rig M2).
        self.start_latency = 0.0
        # The next N locates sent while the transport runs are lost (songml#41 fault).
        self.drop_playing_locates = 0
        # Takes ended by a locate while playing with record_mode on (songml#55).
        self.takes_ended = 0
        self.dead_reason: str | None = None
        self.received: list[tuple[str, list[OSCArg]]] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.bind((host, port))
        self._sock.settimeout(0.05)
        self.address = self._sock.getsockname()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="fake-abletonosc", daemon=True)

    # -- lifecycle -----------------------------------------------------------------

    def start(self) -> FakeAbletonOSC:
        self._thread.start()
        return self

    def close(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(2)
        self._sock.close()

    def __enter__(self) -> FakeAbletonOSC:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- song model ----------------------------------------------------------------

    def position(self) -> float:
        with self.lock:
            s = self.song
            now = self.clock()
            if s.playing and now >= s.play_t0:
                return s.play_base + (now - s.play_t0) * s.tempo / 60.0
            return s.stopped_time

    def click_arrangement(self, beat: float) -> None:
        """Les clicks in Live's own Arrangement View while stopped (songml#39).

        Moves the insert marker, the stopped position and the point Live resumes from.
        """
        with self.lock:
            s = self.song
            assert not s.playing, "click_arrangement models a click while stopped"
            s.insert_marker = s.stopped_time = s.last_stop = float(beat)

    def _play_from(self, beat: float) -> None:
        s = self.song
        s.playing = True
        s.play_base = beat
        s.play_t0 = self.clock() + self.start_latency

    def _handle(self, address: str, args: list[OSCArg]) -> list[tuple[str, list[OSCArg]]]:
        """Apply one message; return the replies AbletonOSC would send."""
        s = self.song
        tracks = s.tracks
        song_get = {
            "/live/song/get/is_playing": lambda: [s.playing],
            "/live/song/get/current_song_time": lambda: [float(self.position())],
            "/live/song/get/tempo": lambda: [float(s.tempo)],
            "/live/song/get/signature_numerator": lambda: [s.signature_numerator],
            "/live/song/get/signature_denominator": lambda: [s.signature_denominator],
            "/live/song/get/num_tracks": lambda: [len(tracks)],
            "/live/song/get/loop": lambda: [s.loop],
            "/live/song/get/loop_start": lambda: [float(s.loop_start)],
            "/live/song/get/loop_length": lambda: [float(s.loop_length)],
            "/live/song/get/record_mode": lambda: [s.record_mode],
        }
        if address == "/live/test":
            return [(address, ["ok"])]
        if address in song_get:
            prop = address.rsplit("/", 1)[1]
            if prop in self._stale:
                old, left = self._stale[prop]
                if left > 1:
                    self._stale[prop] = (old, left - 1)
                else:
                    del self._stale[prop]
                return [(address, [old])]
            return [(address, song_get[address]())]
        if address == "/live/song/start_playing":
            if not s.playing:
                self._play_from(s.insert_marker)  # never the located position
            return []
        if address == "/live/song/continue_playing":
            if not s.playing:
                self._play_from(s.last_stop)  # ignores a locate made while stopped
            return []
        if address == "/live/song/stop_playing":
            if s.playing:
                pos = self.position()
                s.playing = False
                s.stopped_time = pos
                s.last_stop = pos
            return []
        if address == "/live/song/set/current_song_time":
            beat = float(args[0])
            if s.playing and s.record_mode:
                # songml#55: Live ends the take and drops the flag, whatever the target.
                s.record_mode = False
                self.takes_ended += 1
            if s.playing and self.clock() < s.play_t0:
                # Rig M2: the transport isn't running yet. The locate reads back like a
                # stopped one and is lost when the transport starts (songml#39).
                s.stopped_time = beat
                return []
            if s.playing and self.drop_playing_locates:
                self.drop_playing_locates -= 1  # lost: Live plays on where it was
                return []
            if s.playing:
                s.play_base = beat
                s.play_t0 = self.clock()
            else:
                s.stopped_time = beat
            return []
        if address in (
            "/live/song/set/loop",
            "/live/song/set/loop_start",
            "/live/song/set/loop_length",
        ):
            prop = address.rsplit("/", 1)[1]
            old = getattr(s, prop)
            if self.stale_loop_reads:
                self._stale[prop] = (old, self.stale_loop_reads)
            # Live's loop is a bool; an int 0/1 sets it too.
            setattr(s, prop, bool(args[0]) if prop == "loop" else float(args[0]))
            return []
        if address == "/live/song/set/record_mode":
            if self.stale_record_reads:
                self._stale["record_mode"] = (s.record_mode, self.stale_record_reads)
            s.record_mode = bool(args[0])  # Live takes 0/1 for the bool
            return []
        if address == "/live/song/set/tempo":
            if self.stale_tempo_reads:
                self._stale["tempo"] = (float(s.tempo), self.stale_tempo_reads)
            s.tempo = float(args[0])
            return []
        if address == "/live/song/get/track_data":
            lo, hi, *props = args
            if not (0 <= int(lo) <= int(hi) <= len(tracks)):
                return [("/live/error", [f"track_data: index out of range {lo}..{hi}"])]
            out: list[OSCArg] = []
            for t in tracks[int(lo) : int(hi)]:
                for prop in props:
                    obj, _, attr = str(prop).partition(".")
                    if obj != "track" or not hasattr(t, attr):
                        return [("/live/error", [f"track_data: unknown property {prop}"])]
                    out.append(getattr(t, attr))
            return [(address, out)]
        if address in ("/live/track/get/mute", "/live/track/get/name"):
            index = int(args[0])
            if not 0 <= index < len(tracks):
                return [("/live/error", [f"{address}: index out of range {index}"])]
            attr = address.rsplit("/", 1)[1]
            value = getattr(tracks[index], attr)
            if attr == "mute" and self.int_mutes:
                value = int(value)
            return [(address, [index, value])]
        if address == "/live/track/set/mute":
            index = int(args[0])
            if not 0 <= index < len(tracks):
                return [("/live/error", [f"{address}: index out of range {index}"])]
            tracks[index].mute = bool(args[1])
            return []
        return [("/live/error", [f"Unknown OSC address: {address}"])]

    # -- transport -----------------------------------------------------------------

    def _reply_port_held(self, host: str) -> bool:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.bind((host, self.reply_port))
        except OSError:
            return True
        finally:
            probe.close()
        return False

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                data, (host, _port) = self._sock.recvfrom(65536)
            except TimeoutError:
                continue
            except OSError:
                return
            if self.dead_reason is not None:
                continue
            try:
                address, args = decode_message(data)
            except OSCError as e:
                print(f"fake-abletonosc: bad datagram: {e}")
                continue
            with self.lock:
                self.received.append((address, args))
                if address in self.ignore:
                    continue
                replies = self._handle(address, args)
                silent = self.silent
                delay = self.reply_delay
            if silent or not replies:
                continue
            if delay:
                time.sleep(delay)
            for reply_address, reply_args in replies:
                if not self._reply_port_held(host):
                    self.dead_reason = (
                        f"reply {reply_address} to unheld {host}:{self.reply_port} "
                        "(WinError 10054: receive loop dead)"
                    )
                    break
                self._sock.sendto(
                    encode_message(reply_address, reply_args), (host, self.reply_port)
                )


def default_song() -> FakeSong:
    """The dev set ``main`` serves: flat tracks, a group, and a group inside a group."""
    return FakeSong(
        tracks=[
            FakeTrack("Drums", color=0xFF5050),
            FakeTrack("Bass", color=0x50A0FF),
            FakeTrack("Keys", is_foldable=True, color=0x50FF80),
            FakeTrack("Keys L", is_grouped=True, color=0x50FF80, group_track=2),
            FakeTrack("Keys R", is_grouped=True, color=0x50FF80, group_track=2),
            # A group inside a group (songml#27 design §2.1): Horns > Brass > Tpt, Tbn; Sax
            # comes after Brass's tracks but belongs to Horns.
            FakeTrack("Horns", is_foldable=True, color=0xFFC040),
            FakeTrack("Brass", is_grouped=True, is_foldable=True, color=0xFFC040, group_track=5),
            FakeTrack("Tpt", is_grouped=True, color=0xFFC040, group_track=6),
            FakeTrack("Tbn", is_grouped=True, color=0xFFC040, group_track=6),
            FakeTrack("Sax", is_grouped=True, color=0xFFC040, group_track=5),
            FakeTrack("Click", mute=True, color=0xFFFFFF),
        ]
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Fake AbletonOSC on loopback, for dev.")
    parser.add_argument("--port", type=int, default=11000)
    parser.add_argument("--reply-port", type=int, default=11001)
    opts = parser.parse_args()
    song = default_song()
    fake = FakeAbletonOSC(song, port=opts.port, reply_port=opts.reply_port).start()
    print(f"fake AbletonOSC on {fake.address[0]}:{fake.address[1]}, replies to :{opts.reply_port}")
    with contextlib.suppress(KeyboardInterrupt):
        while fake.dead_reason is None:
            time.sleep(0.5)
        print(f"fake AbletonOSC receive loop dead: {fake.dead_reason}")
    fake.close()


if __name__ == "__main__":
    main()
