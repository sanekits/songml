"""M1 tests: the mix layer against the fake AbletonOSC, over real loopback UDP.

Timings are scaled down from the design's (``FAST``); ``test_default_timings_match_design``
pins the real numbers.
"""

from __future__ import annotations

import os
import re
import socket
import time
from collections.abc import Callable, Iterator

import pytest

from songml_utils.fake_abletonosc import FakeAbletonOSC, FakeSong, FakeTrack, default_song
from songml_utils.mixroom import (
    TRACK_DATA,
    UNREACHABLE_REASON,
    MixLayer,
    MixroomPortTaken,
    Timings,
)
from songml_utils.osc import OSCError, decode_message, encode_message

FAST = Timings(
    transport_interval=0.02,
    tracks_interval=0.05,
    watch_window=0.5,
    unreachable_after=0.3,
    confirm_timeout=0.2,
)


def free_udp_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_until(pred: Callable[[], bool], timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def song() -> FakeSong:
    return FakeSong(
        tempo=120.0,
        tracks=[
            FakeTrack("Mic 1", color=16249980),
            FakeTrack("Bite piano", color=1090798),
            FakeTrack("Ballroom Blues", is_foldable=True, color=13408551),
            FakeTrack("MONITOR", is_grouped=True, color=16777215, group_track=2),
        ],
    )


type Rig = tuple[FakeAbletonOSC, MixLayer]


@pytest.fixture
def rig() -> Iterator[Rig]:
    reply_port = free_udp_port()
    fake = FakeAbletonOSC(song(), reply_port=reply_port).start()
    layer = MixLayer(live=fake.address, bind=("127.0.0.1", reply_port), timings=FAST).start()
    yield fake, layer
    layer.close()
    fake.close()
    assert fake.dead_reason is None, fake.dead_reason


# -- OSC codec -------------------------------------------------------------------


def test_osc_round_trip() -> None:
    args = [0, 4, "track.name", True, False, 1.5, "Bite piano", -3]
    address, got = decode_message(encode_message("/live/song/get/track_data", args))
    assert address == "/live/song/get/track_data"
    assert got == args


def test_osc_padding_edge_lengths() -> None:
    for text in ["", "a", "ab", "abc", "abcd", "abcde"]:
        assert decode_message(encode_message("/x", [text]))[1] == [text]
    assert decode_message(encode_message("/live/test")) == ("/live/test", [])


def test_osc_refuses_unsupported() -> None:
    with pytest.raises(OSCError):
        encode_message("/x", [b"blob"])  # type: ignore[list-item]
    with pytest.raises(OSCError):
        decode_message(b"#bundle\x00" + b"\x00" * 8)
    with pytest.raises(OSCError):
        decode_message(b"/x\x00\x00,b\x00\x00")


def test_osc_nil_round_trip() -> None:
    # AbletonOSC sends a top-level track's group_track as OSC nil (songml#27 §2.2).
    args = ["Kick", None, 3, None]
    raw = encode_message("/live/song/get/track_data", args)
    assert b",sNiN\x00" in raw
    assert decode_message(raw)[1] == args


def test_default_timings_match_design() -> None:
    t = Timings()
    assert (t.transport_interval, t.tracks_interval) == (0.25, 1.0)
    assert (t.watch_window, t.unreachable_after, t.confirm_timeout) == (10.0, 1.5, 0.4)


# -- startup ---------------------------------------------------------------------


def test_loud_exit_when_reply_port_taken() -> None:
    holder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    holder.bind(("127.0.0.1", 0))
    port = holder.getsockname()[1]
    try:
        layer = MixLayer(live=("127.0.0.1", 9), bind=("127.0.0.1", port), timings=FAST)
        with pytest.raises(SystemExit) as exc:
            layer.start()
        assert isinstance(exc.value, MixroomPortTaken)
        message = str(exc.value.code)
        assert f"127.0.0.1:{port}" in message

        assert f"PID {os.getpid()}" in message
    finally:
        holder.close()


# -- state and polling -----------------------------------------------------------


def test_state_reads_transport_and_tracks(rig: Rig) -> None:
    fake, layer = rig
    st = layer.state()
    assert st["live"] == "ok" and st["reason"] is None
    assert st["playing"] is False and st["beat"] == 0.0
    assert st["tempo"] == 120.0 and st["signature"] == [4, 4]
    assert wait_until(lambda: len(layer.state()["tracks"]) == 4)
    st = layer.state()
    assert [t["name"] for t in st["tracks"]] == ["Mic 1", "Bite piano", "Ballroom Blues", "MONITOR"]
    assert st["tracks"][2]["foldable"] and st["tracks"][3]["grouped"]
    assert st["tracks"][0]["color"] == 16249980
    assert [t["group"] for t in st["tracks"]] == [None, None, None, 2]
    assert st["tracks_rev"] == 1


def test_polls_only_while_watched(rig: Rig) -> None:
    fake, layer = rig
    time.sleep(0.15)
    assert fake.received == [], "no traffic before anyone watches"
    layer.state()
    time.sleep(0.15)
    assert len(fake.received) > 5
    time.sleep(FAST.watch_window + 0.1)  # window lapses
    with fake.lock:
        n = len(fake.received)
    time.sleep(0.2)
    assert len(fake.received) == n, "polling stops once nobody watches"
    assert layer.state()["live"] == "ok", "a watch after idle waits for a fresh read"


def test_hand_mute_in_live_shows_up(rig: Rig) -> None:
    fake, layer = rig
    assert wait_until(lambda: len(layer.state()["tracks"]) == 4)
    with fake.lock:
        fake.song.tracks[1].mute = True
    assert wait_until(lambda: layer.state()["tracks"][1]["mute"] is True)
    assert layer.state()["tracks_rev"] == 1, "a mute change is not a set change"


def test_tracks_rev_bumps_on_set_change(rig: Rig) -> None:
    fake, layer = rig
    assert wait_until(lambda: len(layer.state()["tracks"]) == 4)
    with fake.lock:
        fake.song.tracks.append(FakeTrack("Click"))
    assert wait_until(lambda: layer.state()["tracks_rev"] == 2)
    with fake.lock:
        fake.song.tracks[0].name = "Mic 1 (dbl)"
    assert wait_until(lambda: layer.state()["tracks_rev"] == 3)
    with fake.lock:
        fake.song.tracks[1].color = 0x00FF00  # rig M2: recolor alone redraws the grid
    assert wait_until(lambda: layer.state()["tracks_rev"] == 4)
    with fake.lock:
        fake.song.tracks.clear()
    assert wait_until(lambda: layer.state()["tracks_rev"] == 5)
    assert layer.state()["tracks"] == []


# -- group ancestry (songml#27 R0) ------------------------------------------------


def nested_tracks() -> list[FakeTrack]:
    """design §2.1's set: Bass sits in Band, after Drums's tracks, not in Drums."""
    return [
        FakeTrack("Band", is_foldable=True),
        FakeTrack("Drums", is_grouped=True, is_foldable=True, group_track=0),
        FakeTrack("Kick", is_grouped=True, group_track=1),
        FakeTrack("Snare", is_grouped=True, group_track=1),
        FakeTrack("Bass", is_grouped=True, group_track=0),
        FakeTrack("Click"),
    ]


def test_group_in_state_for_nested_set(rig: Rig) -> None:
    fake, layer = rig
    with fake.lock:
        fake.song.tracks[:] = nested_tracks()
    assert wait_until(lambda: len(layer.state()["tracks"]) == 6)
    tracks = layer.state()["tracks"]
    assert [t["group"] for t in tracks] == [None, 0, 1, 1, 0, None]
    assert all(t["grouped"] == (t["group"] is not None) for t in tracks)
    assert layer.state()["live_error"] is None


def test_tracks_rev_bumps_on_regroup(rig: Rig) -> None:
    fake, layer = rig
    with fake.lock:
        fake.song.tracks[:] = nested_tracks()
    assert wait_until(lambda: len(layer.state()["tracks"]) == 6)
    rev = layer.state()["tracks_rev"]
    with fake.lock:
        fake.song.tracks[4].group_track = 1  # Bass moves from Band into Drums
    assert wait_until(lambda: layer.state()["tracks_rev"] == rev + 1)
    assert layer.state()["tracks"][4]["group"] == 1


@pytest.mark.parametrize(
    ("index", "group", "why"),
    [
        (4, 3, "not a group"),  # Snare isn't foldable
        (1, 2, "not an earlier track"),  # Drums's parent after it
        (0, 0, "not an earlier track"),  # its own parent
        (4, 6, "not an earlier track"),  # off the end
    ],
)
def test_bad_group_is_a_track_data_error(rig: Rig, index: int, group: int, why: str) -> None:
    fake, layer = rig
    with fake.lock:
        tracks = nested_tracks()
        tracks[index].group_track = group
        tracks[index].is_grouped = True
        fake.song.tracks[:] = tracks
    assert wait_until(lambda: layer.state()["live_error"] is not None)
    st = layer.state()
    assert st["live_error"].startswith("track_data:") and why in st["live_error"]
    assert st["tracks"] == [], "no tree from a bad parent index"
    assert st["tracks_rev"] == 0


def test_grouped_without_group_is_a_track_data_error(rig: Rig) -> None:
    # The §2.1 guess: is_grouped alone never places a track in a group.
    fake, layer = rig
    with fake.lock:
        fake.song.tracks[3].group_track = None
    assert wait_until(lambda: layer.state()["live_error"] is not None)
    st = layer.state()
    assert "is_grouped but group_track is nil" in st["live_error"]
    assert st["tracks"] == []


def test_default_fake_set_has_nested_group() -> None:
    reply_port = free_udp_port()
    with (
        FakeAbletonOSC(default_song(), reply_port=reply_port) as fake,
        MixLayer(live=fake.address, bind=("127.0.0.1", reply_port), timings=FAST) as layer,
    ):
        assert wait_until(lambda: len(layer.state()["tracks"]) == 11)
        st = layer.state()
        assert st["live_error"] is None
        group = {t["name"]: t["group"] for t in st["tracks"]}
        assert group["Keys L"] == 2 and group["Brass"] == 5
        assert group["Tpt"] == 6 and group["Sax"] == 5 and group["Click"] is None


def test_unreachable_after_silence(rig: Rig) -> None:
    fake, layer = rig
    assert layer.state()["live"] == "ok"
    fake.silent = True
    t0 = time.monotonic()
    assert wait_until(lambda: layer.state()["live"] == "unreachable")
    assert time.monotonic() - t0 >= FAST.unreachable_after - 0.05
    st = layer.state()
    assert st["reason"] == UNREACHABLE_REASON
    fake.silent = False
    assert wait_until(lambda: layer.state()["live"] == "ok")


def test_unreachable_when_nothing_answers() -> None:
    reply_port = free_udp_port()
    dead = ("127.0.0.1", free_udp_port())
    with MixLayer(live=dead, bind=("127.0.0.1", reply_port), timings=FAST) as layer:
        st = layer.state()
        assert st["live"] == "unreachable" and st["transport_age_ms"] is None
        assert layer.play().status == "unreachable"
        assert layer.mute(0, "Mic 1", True).status == "unreachable"


def test_bad_track_data_is_reported_not_parsed(rig: Rig) -> None:
    fake, layer = rig
    layer._on_reply(TRACK_DATA, ["only", True, False])
    assert "not a multiple of 6" in layer.snapshot()["live_error"]
    assert layer.snapshot()["tracks"] == []


# -- commands --------------------------------------------------------------------


def test_play_is_play_then_locate(rig: Rig) -> None:
    fake, layer = rig
    # Live last stopped at beat 4; Les then locates to bar 9 (beat 32) while stopped.
    with fake.lock:
        fake.song.last_stop = 4.0
    assert layer.locate(32).ok
    res = layer.play()
    assert res.ok, res.reason
    assert res.state["playing"] is True
    assert 32.0 <= res.state["beat"] < 33.0
    sent = [a for a, _ in fake.received if not a.startswith("/live/song/get")]
    burst = [a for a in sent if a != "/live/track/set/mute"]
    assert burst[-2:] == ["/live/song/continue_playing", "/live/song/set/current_song_time"]
    assert "/live/song/start_playing" not in sent


def test_play_mutes_audible_tracks_through_the_jump(rig: Rig) -> None:
    """Rig M2: nothing is audible from the old position; Les's own mutes are untouched."""
    fake, layer = rig
    with fake.lock:
        fake.song.tracks[1].mute = True  # Les muted Bite piano
        fake.song.last_stop = 80.0
    fake.start_latency = 0.08
    assert layer.locate(0).ok
    with fake.lock:
        n = len(fake.received)
    res = layer.play()
    assert res.ok, res.reason
    msgs = [(a, list(args)) for a, args in fake.received[n:] if not a.startswith("/live/song/get")]
    cont = msgs.index(("/live/song/continue_playing", []))
    last_locate = max(i for i, (a, _) in enumerate(msgs) if a == "/live/song/set/current_song_time")
    mutes = [args for a, args in msgs[:cont] if a == "/live/track/set/mute"]
    unmutes = [args for a, args in msgs[last_locate:] if a == "/live/track/set/mute"]
    assert sorted(mutes) == [[0, 1], [2, 1], [3, 1]]
    assert sorted(unmutes) == [[0, 0], [2, 0], [3, 0]]
    with fake.lock:
        assert [t.mute for t in fake.song.tracks] == [False, True, False, False]


def test_play_restores_mutes_when_unconfirmed(rig: Rig) -> None:
    fake, layer = rig
    with fake.lock:
        fake.song.last_stop = 80.0
    fake.start_latency = 60.0
    assert layer.locate(0).ok
    res = layer.play()
    assert res.status == "unconfirmed"
    with fake.lock:
        assert not any(t.mute for t in fake.song.tracks)


def test_play_relocates_when_live_starts_late(rig: Rig) -> None:
    """Rig M2: the first locate after continue_playing is lost; Play re-sends it."""
    fake, layer = rig
    with fake.lock:
        fake.song.last_stop = 80.0
    fake.start_latency = 0.08
    assert layer.locate(0).ok
    res = layer.play()
    assert res.ok, res.reason
    assert 0.0 <= res.state["beat"] < 1.0
    sets = [a for a, _ in fake.received if a == "/live/song/set/current_song_time"]
    assert len(sets) >= 3, "the stopped locate, the lost one, and at least one retry"


BAR_85 = 84 * 4.0


def test_play_starts_at_the_page_position_not_lives_insert_marker(rig: Rig) -> None:
    """songml#39: Les last clicked bar 85 in Live itself, then tapped bar 9 on the chart.

    While Live's transport is starting it reads the dropped locate back as the position, so
    one read at the target once confirmed Play while Live went on to play from bar 85.
    """
    fake, layer = rig
    fake.click_arrangement(BAR_85)
    assert layer.locate(32).ok  # the chart tap: the page and Live's stopped position agree
    assert layer.state()["beat"] == 32.0
    fake.start_latency = 0.08
    res = layer.play()
    assert res.ok, res.reason
    time.sleep(0.15)  # past the start latency: where is Live actually playing?
    pos = fake.position()
    assert 32.0 <= pos < 34.0, f"Live is playing from beat {pos:.2f} (bar 85 is {BAR_85})"


def test_fake_start_latency_reads_like_a_stopped_locate() -> None:
    clock = [100.0]
    fake = FakeAbletonOSC(song(), clock=lambda: clock[0])
    try:
        fake.click_arrangement(BAR_85)
        assert fake.song.insert_marker == BAR_85
        fake._handle("/live/song/set/current_song_time", [32.0])
        fake.start_latency = 0.1
        fake._handle("/live/song/continue_playing", [])
        assert fake._handle("/live/song/get/is_playing", [])[0][1] == [True]
        fake._handle("/live/song/set/current_song_time", [32.0])
        assert fake.position() == 32.0, "reads back like a stopped locate"
        clock[0] += 0.1
        assert fake.position() == BAR_85, "then the transport starts at Live's own point"
        fake._handle("/live/song/stop_playing", [])
        fake._handle("/live/song/start_playing", [])
        clock[0] += 0.1
        assert fake.position() == BAR_85, "start_playing starts at the insert marker"
    finally:
        fake.close()


def test_play_unconfirmed_when_locate_never_sticks(rig: Rig) -> None:
    fake, layer = rig
    with fake.lock:
        fake.song.last_stop = 80.0
    fake.start_latency = 60.0
    assert layer.locate(0).ok
    res = layer.play()
    # Live says playing and reads the dropped locate back at the target, but its transport
    # never runs: a read at the target alone is not a confirmation (#39).
    assert res.status == "unconfirmed" and "isn't moving" in res.reason


def test_fake_reproduces_m0_row3() -> None:
    """The fake ignores a stopped locate exactly as Live did in M0 (probes A and B)."""
    clock = [100.0]
    fake = FakeAbletonOSC(song(), clock=lambda: clock[0])
    try:
        s = fake.song
        s.last_stop = 1.04
        fake._handle("/live/song/set/current_song_time", [32.0])
        assert fake._handle("/live/song/get/current_song_time", [])[0][1] == [32.0]
        fake._handle("/live/song/start_playing", [])
        assert fake.position() == 0.0  # probe A: start marker
        fake._handle("/live/song/stop_playing", [])
        s.last_stop = 1.04
        fake._handle("/live/song/set/current_song_time", [32.0])
        fake._handle("/live/song/continue_playing", [])
        assert fake.position() == 1.04  # probe B: last stop
        fake._handle("/live/song/set/current_song_time", [32.0])
        assert fake.position() == 32.0  # probe E/H: locate while playing sticks
    finally:
        fake.close()


def test_play_refused_while_playing(rig: Rig) -> None:
    fake, layer = rig
    assert layer.play().ok
    with fake.lock:
        n = len(fake.received)
    res = layer.play()
    assert res.status == "refused" and "never retriggers" in res.reason
    later = [a for a, _ in fake.received[n:]]
    assert "/live/song/continue_playing" not in later
    assert "/live/song/start_playing" not in later


def test_play_unconfirmed_when_live_ignores_it(rig: Rig) -> None:
    fake, layer = rig
    fake.ignore = {"/live/song/continue_playing", "/live/song/set/current_song_time"}
    res = layer.play()
    assert res.status == "unconfirmed" and "still stopped" in res.reason
    assert res.state["playing"] is False, "the page shows what Live read back"


def test_play_unconfirmed_when_position_wrong(rig: Rig) -> None:
    fake, layer = rig
    assert layer.locate(32).ok
    fake.ignore = {"/live/song/set/current_song_time"}  # like start/continue alone
    with fake.lock:
        fake.song.last_stop = 1.0
    res = layer.play()
    assert res.status == "unconfirmed" and "not 32.00" in res.reason


def test_stop(rig: Rig) -> None:
    fake, layer = rig
    assert layer.play().ok
    res = layer.stop()
    assert res.ok, res.reason
    assert res.state["playing"] is False


def test_stop_refused_when_stopped(rig: Rig) -> None:
    fake, layer = rig
    with fake.lock:
        n = len(fake.received)
    res = layer.stop()
    assert res.status == "refused" and "second Stop" in res.reason
    assert "/live/song/stop_playing" not in [a for a, _ in fake.received[n:]]


def test_locate(rig: Rig) -> None:
    fake, layer = rig
    res = layer.locate(16.5)
    assert res.ok and res.state["beat"] == 16.5
    assert fake.position() == 16.5


def sets_since(fake: FakeAbletonOSC, n: int) -> int:
    with fake.lock:
        return sum(a == "/live/song/set/current_song_time" for a, _ in fake.received[n:])


def test_locate_while_playing_lands_and_advances(rig: Rig) -> None:
    """songml#41: a tap while playing seeks, and Live plays on from the tapped bar."""
    fake, layer = rig
    assert layer.play().ok
    with fake.lock:
        n = len(fake.received)
    res = layer.locate(32)
    assert res.ok, res.reason
    assert res.state["playing"] is True
    assert 32.0 <= res.state["beat"] < 33.0
    time.sleep(0.1)
    pos = fake.position()
    assert 32.0 < pos < 34.0, f"Live is playing from beat {pos:.2f}, not on from 32"
    assert sets_since(fake, n) == 1, "a locate that lands is sent once"
    with fake.lock:
        assert "/live/song/stop_playing" not in [a for a, _ in fake.received[n:]]


def test_locate_while_playing_resends_dropped(rig: Rig) -> None:
    fake, layer = rig
    assert layer.play().ok
    with fake.lock:
        n = len(fake.received)
    fake.drop_playing_locates = 2
    res = layer.locate(32)
    assert res.ok, res.reason
    assert 32.0 <= fake.position() < 34.0
    assert sets_since(fake, n) == 3, "two lost, the third lands"


def test_locate_while_playing_unconfirmed_when_it_never_lands(rig: Rig) -> None:
    fake, layer = rig
    assert layer.play().ok
    fake.ignore = {"/live/song/set/current_song_time"}
    with fake.lock:
        n = len(fake.received)
    res = layer.locate(32)
    assert res.status == "unconfirmed"
    assert "Live is playing from beat" in res.reason and "not 32.00" in res.reason
    assert res.state["playing"] is True and res.state["beat"] < 32.0
    assert sets_since(fake, n) == 6, "re-sent on every try"


def test_locate_while_playing_unconfirmed_when_transport_frozen(rig: Rig) -> None:
    """A position that reads the target but never moves on is not a landed seek."""
    fake, layer = rig
    assert layer.play().ok
    with fake.lock:
        fake.song.tempo = 0.0  # the fake's transport stands still, Live still says playing
    res = layer.locate(32)
    assert res.status == "unconfirmed" and "isn't moving" in res.reason


@pytest.mark.parametrize("beat", [-1, float("nan"), float("inf"), True, "8", None])
def test_locate_refuses_bad_beat(rig: Rig, beat: object) -> None:
    fake, layer = rig
    res = layer.locate(beat)
    assert res.status == "refused" and "beat must be" in res.reason
    assert fake.received == []


def test_locate_unconfirmed_when_ignored(rig: Rig) -> None:
    fake, layer = rig
    fake.ignore = {"/live/song/set/current_song_time"}
    res = layer.locate(8)
    assert res.status == "unconfirmed" and "not 8" in res.reason


# -- loop brace (songml#26) ----------------------------------------------------------


def test_state_reports_loop(rig: Rig) -> None:
    fake, layer = rig
    with fake.lock:
        fake.song.loop, fake.song.loop_start, fake.song.loop_length = True, 32.0, 16.0
    assert wait_until(lambda: layer.state()["loop"] == {"on": True, "start": 32.0, "length": 16.0})


def test_brace_sets_and_enables(rig: Rig) -> None:
    fake, layer = rig
    res = layer.brace(32, 16)
    assert res.ok, res.reason
    assert res.state["loop"] == {"on": True, "start": 32.0, "length": 16.0}
    assert (fake.song.loop, fake.song.loop_start, fake.song.loop_length) == (True, 32.0, 16.0)


def test_brace_while_playing(rig: Rig) -> None:
    # Live takes brace changes during playback: no transport guard.
    fake, layer = rig
    assert layer.play().ok
    res = layer.brace(8, 4)
    assert res.ok, res.reason
    assert fake.song.playing and fake.song.loop_start == 8.0


def test_loop_toggle_keeps_brace(rig: Rig) -> None:
    fake, layer = rig
    assert layer.brace(32, 16).ok
    res = layer.set_loop(False)
    assert res.ok and res.state["loop"] == {"on": False, "start": 32.0, "length": 16.0}
    res = layer.set_loop(True)
    assert res.ok and res.state["loop"] == {"on": True, "start": 32.0, "length": 16.0}
    sets = [a for a, _ in fake.received if a.startswith("/live/song/set/loop")]
    assert sets.count("/live/song/set/loop_start") == 1  # only the brace moved it


def test_loop_confirms_through_stale_reads(rig: Rig) -> None:
    # AbletonOSC answers a read in the write's own tick with the old value.
    fake, layer = rig
    fake.stale_loop_reads = 2
    res = layer.brace(16, 8)
    assert res.ok, res.reason
    assert res.state["loop"] == {"on": True, "start": 16.0, "length": 8.0}
    res = layer.set_loop(False)
    assert res.ok and res.state["loop"]["on"] is False


def test_brace_unconfirmed_when_ignored(rig: Rig) -> None:
    fake, layer = rig
    fake.ignore = {"/live/song/set/loop_length"}
    res = layer.brace(16, 8)
    assert res.status == "unconfirmed" and "loop_length is 16, not 8" in res.reason


@pytest.mark.parametrize(
    ("start", "length", "word"),
    [
        (-4, 4, "start"),
        (float("nan"), 4, "start"),
        ("0", 4, "start"),
        (None, 4, "start"),
        (True, 4, "start"),
        (0, 0, "length"),
        (0, -4, "length"),
        (0, float("inf"), "length"),
        (0, False, "length"),
    ],
)
def test_brace_refuses_bad_numbers(rig: Rig, start: object, length: object, word: str) -> None:
    fake, layer = rig
    res = layer.brace(start, length)
    assert res.status == "refused" and res.reason.startswith(f"{word} must be")
    assert fake.received == []


@pytest.mark.parametrize("on", [1, 0, "true", None])
def test_loop_refuses_non_bool(rig: Rig, on: object) -> None:
    fake, layer = rig
    res = layer.set_loop(on)
    assert res.status == "refused" and "boolean" in res.reason
    assert fake.received == []


def test_loop_unreachable(rig: Rig) -> None:
    fake, layer = rig
    fake.silent = True
    assert layer.set_loop(True).status == "unreachable"
    assert layer.brace(0, 4).status == "unreachable"
    sent = {a for a, _ in fake.received}
    assert not any(a.startswith("/live/song/set/") for a in sent)


# -- record arm (songml#53) ----------------------------------------------------------


def test_state_reports_record_mode_from_live(rig: Rig) -> None:
    # Arming in Live itself shows in the next state read: the flag is ground truth.
    fake, layer = rig
    assert wait_until(lambda: layer.state()["record_mode"] is False)
    with fake.lock:
        fake.song.record_mode = True
    assert wait_until(lambda: layer.state()["record_mode"] is True)
    with fake.lock:
        fake.song.record_mode = False
    assert wait_until(lambda: layer.state()["record_mode"] is False)


def test_record_arm_and_disarm(rig: Rig) -> None:
    fake, layer = rig
    res = layer.set_record_mode(True)
    assert res.ok, res.reason
    assert res.state["record_mode"] is True and fake.song.record_mode is True
    assert ("/live/song/set/record_mode", [1]) in fake.received
    res = layer.set_record_mode(False)
    assert res.ok and res.state["record_mode"] is False and fake.song.record_mode is False


def test_record_arm_while_playing(rig: Rig) -> None:
    # Live takes the flag during playback: no transport guard, and Play isn't re-sent.
    fake, layer = rig
    assert layer.play().ok
    res = layer.set_record_mode(True)
    assert res.ok, res.reason
    assert fake.song.playing and fake.song.record_mode


def test_record_arm_confirms_through_stale_reads(rig: Rig) -> None:
    fake, layer = rig
    fake.stale_record_reads = 2
    res = layer.set_record_mode(True)
    assert res.ok, res.reason
    assert res.state["record_mode"] is True


def test_record_arm_unconfirmed_when_ignored(rig: Rig) -> None:
    # A set Live never applies reads back off: unconfirmed, and the state says off.
    fake, layer = rig
    fake.ignore = {"/live/song/set/record_mode"}
    res = layer.set_record_mode(True)
    assert res.status == "unconfirmed" and "record_mode is False" in res.reason
    assert res.state["record_mode"] is False


@pytest.mark.parametrize("on", [1, 0, "true", None])
def test_record_arm_refuses_non_bool(rig: Rig, on: object) -> None:
    fake, layer = rig
    res = layer.set_record_mode(on)
    assert res.status == "refused" and "boolean" in res.reason
    assert fake.received == []


def test_record_arm_unreachable(rig: Rig) -> None:
    fake, layer = rig
    fake.silent = True
    assert layer.set_record_mode(True).status == "unreachable"
    assert "/live/song/set/record_mode" not in {a for a, _ in fake.received}


# -- Play and locate while record-armed (songml#55) ----------------------------------
# The real studio Live (bisect, 2026-12-31): with record_mode on, any set/current_song_time
# after playback starts ends the take and drops the flag, even one to Live's own position.

LOCATE = "/live/song/set/current_song_time"


def arm(fake: FakeAbletonOSC) -> None:
    with fake.lock:
        fake.song.record_mode = True


def after_start(fake: FakeAbletonOSC) -> list[tuple[str, list]]:
    """What the layer sent from the (last) play verb on, polls and reads left out."""
    with fake.lock:
        msgs = [(a, list(x)) for a, x in fake.received if not a.startswith("/live/song/get")]
    starts = [
        i for i, (a, _) in enumerate(msgs) if a.endswith(("continue_playing", "start_playing"))
    ]
    assert starts, "no play verb sent"
    return msgs[starts[-1] :]


def test_fake_locate_while_recording_ends_the_take(rig: Rig) -> None:
    """The unarmed sequence (continue_playing + locate re-sends) against the new fake."""
    fake, layer = rig
    arm(fake)
    res = layer._play_then_locate(0.0, 120.0)  # the pre-#55 Play, target = Live's own 0
    assert res.ok, res.reason
    with fake.lock:
        assert fake.song.record_mode is False, "the old Play would drop the flag"
        assert fake.takes_ended == 1


def test_fake_locate_while_stopped_keeps_the_flag(rig: Rig) -> None:
    # Not verified on the rig either way, so not modelled: the stopped locate is untouched.
    fake, layer = rig
    arm(fake)
    assert layer.locate(8).ok
    assert fake.song.record_mode is True and fake.takes_ended == 0


def test_armed_play_sends_no_locate_after_start(rig: Rig) -> None:
    fake, layer = rig
    with fake.lock:
        fake.song.last_stop = fake.song.stopped_time = 16.0  # Les stopped at bar 5
    arm(fake)
    res = layer.play()
    assert res.ok, res.reason
    assert res.state["playing"] is True and res.state["record_mode"] is True
    assert after_start(fake) == [("/live/song/continue_playing", [])]
    assert not [a for a, _ in fake.received if a == "/live/track/set/mute"], "no mute burst"
    with fake.lock:
        assert fake.song.record_mode is True and fake.takes_ended == 0
    assert 16.0 < fake.position() < 18.0


def test_armed_play_confirms_through_start_latency(rig: Rig) -> None:
    """#39's trap without the re-send: a starting transport reads the stopped position."""
    fake, layer = rig
    with fake.lock:
        fake.song.last_stop = fake.song.stopped_time = 16.0
    fake.start_latency = 0.08
    arm(fake)
    res = layer.play()
    assert res.ok, res.reason
    assert after_start(fake) == [("/live/song/continue_playing", [])]
    assert fake.song.record_mode is True


@pytest.mark.parametrize("last_stop", [4.0, 80.0])
@pytest.mark.parametrize("latency", [0.0, 0.08])
def test_armed_play_reports_lives_start_point(rig: Rig, last_stop: float, latency: float) -> None:
    """Les taps bar 9 stopped, then Plays armed: Live records from its own resume point.

    Play says so and never corrects it: a locate now would end the take.
    """
    fake, layer = rig
    with fake.lock:
        fake.song.last_stop = last_stop
    assert layer.locate(32).ok
    fake.start_latency = latency
    arm(fake)
    res = layer.play()
    assert res.status == "unconfirmed"
    assert "recording from Live's own start point" in res.reason, res.reason
    assert "not beat 32.00" in res.reason and "would end the take" in res.reason
    read = float(re.search(r"Live read beat ([0-9.]+)", res.reason).group(1))
    assert last_stop <= read < last_stop + 2.0
    assert after_start(fake) == [("/live/song/continue_playing", [])]
    with fake.lock:
        assert fake.song.record_mode is True and fake.takes_ended == 0
    assert res.state["record_mode"] is True and res.state["playing"] is True


def test_armed_play_reads_the_flag_fresh(rig: Rig) -> None:
    """Armed in Live a moment before Play, before any poll has seen it."""
    fake, layer = rig
    assert wait_until(lambda: layer.state()["record_mode"] is False)
    arm(fake)
    res = layer.play()
    assert res.ok, res.reason
    assert after_start(fake) == [("/live/song/continue_playing", [])]
    assert fake.song.record_mode is True


def test_armed_play_unconfirmed_when_transport_frozen(rig: Rig) -> None:
    fake, layer = rig
    with fake.lock:
        fake.song.tempo = 0.0
    arm(fake)
    res = layer.play()
    assert res.status == "unconfirmed" and "isn't moving" in res.reason
    assert after_start(fake) == [("/live/song/continue_playing", [])]


def test_armed_play_reports_a_dropped_flag(rig: Rig) -> None:
    """If Live drops record_mode at the start anyway, Play doesn't call it recording."""
    fake, layer = rig
    with fake.lock:
        fake.song.record_mode = False  # Live itself has let go ...
        fake._stale["record_mode"] = (True, 1)  # ... but the read before Play still says on
    res = layer.play()
    assert res.status == "unconfirmed" and "dropped record_mode" in res.reason
    assert after_start(fake) == [("/live/song/continue_playing", [])]


def test_armed_play_unreachable_when_the_flag_cant_be_read(rig: Rig) -> None:
    fake, layer = rig
    fake.ignore = {"/live/song/get/record_mode"}
    res = layer.play()
    assert res.status == "unreachable"
    assert not fake.song.playing, "nothing sent without knowing whether Live records"


def test_unarmed_play_unchanged(rig: Rig) -> None:
    fake, layer = rig
    with fake.lock:
        fake.song.last_stop = 4.0
    assert layer.locate(32).ok
    res = layer.play()
    assert res.ok, res.reason
    sent = after_start(fake)
    assert sent[0] == ("/live/song/continue_playing", [])
    assert sent[1] == (LOCATE, [32.0])


def test_locate_while_playing_armed_is_refused(rig: Rig) -> None:
    fake, layer = rig
    assert layer.play().ok
    arm(fake)
    with fake.lock:
        n = len(fake.received)
    res = layer.locate(32)
    assert res.status == "refused"
    assert res.reason.startswith("record armed: stop or disarm to move the playhead")
    assert sets_since(fake, n) == 0
    with fake.lock:
        assert fake.song.record_mode is True and fake.takes_ended == 0


def test_locate_while_playing_after_disarm(rig: Rig) -> None:
    fake, layer = rig
    assert layer.play().ok
    arm(fake)
    assert layer.locate(32).status == "refused"
    assert layer.set_record_mode(False).ok
    res = layer.locate(32)
    assert res.ok, res.reason


def test_mute_and_unmute(rig: Rig) -> None:
    fake, layer = rig
    assert wait_until(lambda: len(layer.state()["tracks"]) == 4)
    res = layer.mute(0, "Mic 1", True)
    assert res.ok, res.reason
    assert fake.song.tracks[0].mute is True
    assert res.state["tracks"][0]["mute"] is True
    res = layer.mute(0, "Mic 1", False)
    assert res.ok and fake.song.tracks[0].mute is False
    assert res.state["tracks"][0]["mute"] is False


def test_mute_refused_on_stale_index(rig: Rig) -> None:
    fake, layer = rig
    with fake.lock:
        fake.song.tracks.insert(0, FakeTrack("New track"))  # the page still has the old set
    res = layer.mute(0, "Mic 1", True)
    assert res.status == "refused" and "is now 'New track'" in res.reason
    assert not any(t.mute for t in fake.song.tracks)


def test_mute_refused_on_index_gone(rig: Rig) -> None:
    fake, layer = rig
    with fake.lock:
        del fake.song.tracks[3]
    res = layer.mute(3, "MONITOR", True)
    assert res.status == "refused" and "no track 3" in res.reason


@pytest.mark.parametrize(
    ("index", "name", "mute"),
    [(-1, "Mic 1", True), (True, "Mic 1", True), (0, 5, True), (0, "Mic 1", 1)],
)
def test_mute_refuses_bad_args(rig: Rig, index: object, name: object, mute: object) -> None:
    fake, layer = rig
    assert layer.mute(index, name, mute).status == "refused"
    assert fake.received == []


def test_mute_unconfirmed_when_ignored(rig: Rig) -> None:
    fake, layer = rig
    fake.ignore = {"/live/track/set/mute"}
    res = layer.mute(1, "Bite piano", True)
    assert res.status == "unconfirmed" and "mute reads False" in res.reason


def test_confirmation_timeout(rig: Rig) -> None:
    fake, layer = rig
    assert layer.locate(4).ok
    fake.reply_delay = FAST.confirm_timeout * 2  # Live slower than the re-read window
    t0 = time.monotonic()
    res = layer.locate(8)
    elapsed = time.monotonic() - t0
    assert res.status in {"unconfirmed", "unreachable"}
    assert elapsed < 4 * FAST.confirm_timeout + 0.5, "never blocks past the confirm window"
    fake.reply_delay = 0.0
    time.sleep(FAST.confirm_timeout * 3)  # let the late replies land on the held port


def test_confirmation_timeout_after_send(rig: Rig) -> None:
    """Guard read answered, then Live goes quiet: the command is unconfirmed, not ok."""
    fake, layer = rig
    original = fake._handle

    def go_quiet(address, args):  # noqa: ANN001, ANN202
        if address == "/live/song/set/current_song_time":
            fake.silent = True
        return original(address, args)

    fake._handle = go_quiet  # type: ignore[method-assign]
    res = layer.locate(8)
    assert res.status == "unconfirmed" and res.reason == "no confirmation from Live"


# -- the 11001 lifetime (WinError 10054) -------------------------------------------


def test_fake_dies_on_reply_to_unheld_port() -> None:
    """The fake reproduces AbletonOSC's 10054 death, so the next test means something."""
    reply_port = free_udp_port()
    with FakeAbletonOSC(song(), reply_port=reply_port) as fake:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.sendto(encode_message("/live/test"), fake.address)
        s.close()
        assert wait_until(lambda: fake.dead_reason is not None)
        assert "10054" in fake.dead_reason


def test_reply_port_held_across_idle_and_close() -> None:
    reply_port = free_udp_port()
    with FakeAbletonOSC(song(), reply_port=reply_port) as fake:
        layer = MixLayer(live=fake.address, bind=("127.0.0.1", reply_port), timings=FAST).start()
        layer.state()
        time.sleep(FAST.watch_window + 0.2)  # watched → idle
        assert layer.state()["live"] == "ok"  # idle → watched, same socket
        fake.reply_delay = 0.1  # replies still in flight at close
        layer.state()
        layer.close()
        time.sleep(0.3)
        assert fake.dead_reason is None, fake.dead_reason
