"""Panel target switch (songml#49): the /api/mix/* routes drive the room each call names.

Two fake AbletonOSC instances over loopback UDP, one per room, each behind its own
``MixLayer``; the studio layer is also the tempo bridge's link, as in songml-serve. The
routing tests check both directions: a command for one room never reaches the other
room's fake.
"""

from __future__ import annotations

import errno
import json
import time
from collections.abc import Iterator
from dataclasses import dataclass
from unittest.mock import Mock

import pytest

from songml_utils.fake_abletonosc import FakeAbletonOSC, FakeSong, FakeTrack
from songml_utils.mixroom import MixLayer, Timings
from songml_utils.tempo_bridge import SET_TEMPO, StudioLink, StudioPortTaken, TempoBridge
from songml_utils.web_server import _make_handler

from .test_mix_serve import TOKEN, get, post
from .test_mixroom import song, wait_until
from .test_tempo_bridge import two_udp_ports

_SONG = """\
Title: Two Rooms
Key: Cmaj
Tempo: 120
Time: 4/4

[Intro - 2 bars]
|  0  |  1  |
| C   | G   |
"""

# Slower polls than the M1 tests' FAST: with two layers watched, FAST's 20 ms transport
# polls outrun a fake's replies (each costs a ~10 ms reply-port probe on mirrored WSL),
# and reads time out for reasons that have nothing to do with routing.
TWO_ROOMS = Timings(
    transport_interval=0.1,
    tracks_interval=0.25,
    watch_window=0.5,
    unreachable_after=0.5,
    confirm_timeout=0.3,
)

# What a command sends to Live (polls are reads; these are the writes).
WRITES = {
    "/live/song/continue_playing",
    "/live/song/stop_playing",
    "/live/song/set/current_song_time",
    "/live/song/set/loop",
    "/live/song/set/loop_start",
    "/live/song/set/loop_length",
    "/live/track/set/mute",
    "/live/song/set/record_mode",
}


def studio_song() -> FakeSong:
    return FakeSong(
        tempo=100.0,
        tracks=[
            FakeTrack("Backing", color=0x3366CC),
            FakeTrack("Keys", is_foldable=True, color=0xCC6633),
            FakeTrack("Rhodes", is_grouped=True, group_track=1),
        ],
    )


@dataclass
class Rooms:
    mixroom: FakeAbletonOSC
    studio: FakeAbletonOSC
    mix_layer: MixLayer
    studio_layer: MixLayer
    bridge: TempoBridge
    cls: type
    logs: list[str]

    def fake(self, room: str) -> FakeAbletonOSC:
        return self.mixroom if room == "mixroom" else self.studio

    def writes(self, room: str) -> set[str]:
        fake = self.fake(room)
        with fake.lock:
            return {address for address, _ in fake.received if address in WRITES}

    def received(self, room: str) -> list[str]:
        fake = self.fake(room)
        with fake.lock:
            return [address for address, _ in fake.received]

    def state(self, room: str) -> dict:
        status, body = get(self.cls, f"/api/mix/state?token={TOKEN}&room={room}")
        assert status == 200, body
        data = json.loads(body)
        assert data["ok"] is True
        return data["state"]

    def command(self, room: str, cmd: str, **body: object) -> tuple[int, dict]:
        status, out = post(self.cls, f"/api/mix/{cmd}", {"token": TOKEN, "room": room, **body})
        assert isinstance(out, dict), out
        return status, out


@pytest.fixture
def rooms(tmp_path) -> Iterator[Rooms]:
    (tmp_path / "song.songml").write_text(_SONG)
    mix_reply, studio_reply = two_udp_ports()
    mixroom = FakeAbletonOSC(song(), reply_port=mix_reply).start()
    studio = FakeAbletonOSC(studio_song(), reply_port=studio_reply).start()
    mix_layer = MixLayer(live=mixroom.address, bind=("127.0.0.1", mix_reply), timings=TWO_ROOMS)
    studio_layer = MixLayer(
        live=studio.address,
        bind=("127.0.0.1", studio_reply),
        timings=TWO_ROOMS,
        room="studio",
        port_taken=StudioPortTaken,
    )
    mix_layer.start()
    studio_layer.start()
    logs: list[str] = []
    bridge = TempoBridge(
        mix_layer, StudioLink(studio_layer, confirm_timeout=0.2), interval=0.02, log=logs.append
    )
    cls = _make_handler(
        tmp_path, bars_per_row=8, write_token=TOKEN, mix=mix_layer, studio=studio_layer
    )
    yield Rooms(mixroom, studio, mix_layer, studio_layer, bridge, cls, logs)
    bridge.close()
    studio_layer.close()
    mix_layer.close()
    mixroom.close()
    studio.close()
    assert mixroom.dead_reason is None, mixroom.dead_reason
    assert studio.dead_reason is None, studio.dead_reason


OTHER = {"mixroom": "studio", "studio": "mixroom"}


# -- routing, both ways ------------------------------------------------------------------


def test_state_follows_the_room(rooms: Rooms) -> None:
    assert rooms.state("mixroom")["tempo"] == 120.0
    assert rooms.state("studio")["tempo"] == 100.0
    assert wait_until(lambda: len(rooms.state("studio")["tracks"]) == 3)
    names = [t["name"] for t in rooms.state("studio")["tracks"]]
    assert names == ["Backing", "Keys", "Rhodes"]
    # The studio's group tree comes through: track.group_track works unchanged.
    assert [t["group"] for t in rooms.state("studio")["tracks"]] == [None, None, 1]
    assert wait_until(lambda: len(rooms.state("mixroom")["tracks"]) == 4)


@pytest.mark.parametrize("room", ["mixroom", "studio"])
def test_locate_reaches_only_its_room(rooms: Rooms, room: str) -> None:
    status, body = rooms.command(room, "locate", beat=16.0)
    assert (status, body["status"]) == (200, "ok")
    assert body["state"]["beat"] == pytest.approx(16.0)
    assert rooms.writes(room) == {"/live/song/set/current_song_time"}
    assert rooms.writes(OTHER[room]) == set()
    with rooms.fake(OTHER[room]).lock:
        assert rooms.fake(OTHER[room]).song.stopped_time == 0.0


@pytest.mark.parametrize("room", ["mixroom", "studio"])
def test_mute_reaches_only_its_room(rooms: Rooms, room: str) -> None:
    name = "Mic 1" if room == "mixroom" else "Backing"
    status, body = rooms.command(room, "mute", index=0, name=name, mute=True)
    assert (status, body["status"]) == (200, "ok")
    assert rooms.writes(room) == {"/live/track/set/mute"}
    assert rooms.writes(OTHER[room]) == set()
    other = rooms.fake(OTHER[room])
    with other.lock:
        assert not any(t.mute for t in other.song.tracks)


def test_mute_checks_the_target_rooms_track_names(rooms: Rooms) -> None:
    # Track 0 is "Mic 1" in the mixroom, "Backing" in the studio: a mixroom name sent to
    # the studio is refused by the studio's own check, and nothing is muted anywhere.
    status, body = rooms.command("studio", "mute", index=0, name="Mic 1", mute=True)
    assert (status, body["status"]) == (409, "refused")
    assert "'Backing'" in body["error"]
    assert rooms.writes("studio") == rooms.writes("mixroom") == set()


@pytest.mark.parametrize("room", ["mixroom", "studio"])
def test_transport_and_loop_reach_only_their_room(rooms: Rooms, room: str) -> None:
    assert rooms.command(room, "play")[0] == 200
    assert rooms.command(room, "locate", beat=8.0)[0] == 200  # while playing (#41)
    assert rooms.command(room, "brace", start=4, length=8)[0] == 200
    assert rooms.command(room, "loop", on=False)[0] == 200
    status, body = rooms.command(room, "stop")
    assert (status, body["state"]["playing"]) == (200, False)
    assert rooms.writes(room) >= {
        "/live/song/continue_playing",
        "/live/song/stop_playing",
        "/live/song/set/current_song_time",
        "/live/song/set/loop_start",
        "/live/song/set/loop",
    }
    assert rooms.writes(OTHER[room]) == set()
    with rooms.fake(OTHER[room]).lock:
        assert rooms.fake(OTHER[room]).song.playing is False


@pytest.mark.parametrize("room", ["mixroom", "studio"])
def test_record_arm_reaches_only_its_room(rooms: Rooms, room: str) -> None:
    # songml#53: the box shows the targeted room's flag; a set reaches only that Live.
    status, body = rooms.command(room, "record", on=True)
    assert (status, body["state"]["record_mode"]) == (200, True)
    assert rooms.writes(room) == {"/live/song/set/record_mode"}
    assert rooms.writes(OTHER[room]) == set()
    with rooms.fake(OTHER[room]).lock:
        assert rooms.fake(OTHER[room]).song.record_mode is False
    assert wait_until(lambda: rooms.state(OTHER[room])["record_mode"] is False)
    # Armed in the other room's Live: that room's state shows it, this room's is unmoved.
    with rooms.fake(OTHER[room]).lock:
        rooms.fake(OTHER[room]).song.record_mode = True
    assert wait_until(lambda: rooms.state(OTHER[room])["record_mode"] is True)
    assert rooms.state(room)["record_mode"] is True
    with rooms.fake(room).lock:
        rooms.fake(room).song.record_mode = False  # disarmed in this room's Live
    assert wait_until(lambda: rooms.state(room)["record_mode"] is False)
    assert rooms.state(OTHER[room])["record_mode"] is True


def test_studio_polls_only_while_targeted(rooms: Rooms) -> None:
    # A panel on the mixroom keeps the mixroom polled; the studio hears nothing.
    for _ in range(5):
        rooms.state("mixroom")
    assert wait_until(lambda: len(rooms.received("mixroom")) > 10)
    assert rooms.received("studio") == []
    # A panel on the studio wakes its polling...
    rooms.state("studio")
    assert wait_until(lambda: len(rooms.received("studio")) > 10)
    # ...and once no page has asked for the studio in the watch window, it goes quiet.
    assert wait_until(lambda: not rooms.studio_layer._watched(rooms.studio_layer.clock()))
    rooms.studio_layer.snapshot()  # not a watch
    time.sleep(0.1)  # queries already sent may still be landing
    quiet = len(rooms.received("studio"))
    time.sleep(0.4)
    assert rooms.received("studio")[quiet:] == []


def test_studio_down_names_the_studio(rooms: Rooms) -> None:
    rooms.studio.silent = True
    assert wait_until(lambda: rooms.state("studio")["live"] == "unreachable")
    s = rooms.state("studio")
    assert s["reason"].startswith("studio Live not answering")
    status, body = rooms.command("studio", "play")
    assert (status, body["status"]) == (502, "unreachable")
    assert body["error"].startswith("studio Live not answering")
    assert rooms.state("mixroom")["live"] == "ok"  # the mixroom panel is unaffected


# -- the room is required ----------------------------------------------------------------


def test_state_without_room_is_refused(rooms: Rooms) -> None:
    status, body = get(rooms.cls, f"/api/mix/state?token={TOKEN}")
    assert status == 400
    assert "reload the page" in json.loads(body)["error"]


@pytest.mark.parametrize("command", ["play", "stop", "locate", "mute", "loop", "brace"])
def test_command_without_room_reaches_no_live(rooms: Rooms, command: str) -> None:
    status, body = post(rooms.cls, f"/api/mix/{command}", {"token": TOKEN, "beat": 4.0})
    assert status == 400
    assert "no room named" in body["error"]
    assert rooms.writes("mixroom") == rooms.writes("studio") == set()


def test_unknown_room_is_refused(rooms: Rooms) -> None:
    assert get(rooms.cls, f"/api/mix/state?token={TOKEN}&room=kitchen")[0] == 400
    status, body = post(rooms.cls, "/api/mix/play", {"token": TOKEN, "room": "kitchen"})
    assert status == 400
    assert "unknown room 'kitchen'" in body["error"]


def test_token_is_checked_before_the_room(rooms: Rooms) -> None:
    assert get(rooms.cls, "/api/mix/state?room=studio")[0] == 403
    assert post(rooms.cls, "/api/mix/play", {"room": "studio"})[0] == 403


def test_studio_without_studio_flag_is_404(tmp_path) -> None:
    layer = Mock(spec=MixLayer)
    cls = _make_handler(tmp_path, bars_per_row=8, write_token=TOKEN, mix=layer)
    status, body = get(cls, f"/api/mix/state?token={TOKEN}&room=studio")
    assert status == 404
    assert "without --studio" in json.loads(body)["error"]
    status, body = post(cls, "/api/mix/play", {"token": TOKEN, "room": "studio"})
    assert status == 404
    layer.play.assert_not_called()


def test_studio_off_at_startup_says_why(tmp_path) -> None:
    layer = Mock(spec=MixLayer)
    off = "DISABLED: no route to studio 192.0.2.7:11000 at startup (unreachable)"
    cls = _make_handler(tmp_path, bars_per_row=8, write_token=TOKEN, mix=layer, studio_off=off)
    status, body = get(cls, f"/api/mix/state?token={TOKEN}&room=studio")
    assert status == 503
    assert json.loads(body)["error"] == f"studio target {off}"
    assert post(cls, "/api/mix/play", {"token": TOKEN, "room": "studio"})[0] == 503
    layer.play.assert_not_called()


# -- the page ----------------------------------------------------------------------------


def _page(cls) -> str:
    status, body = get(cls, "/song/song.songml")
    assert status == 200
    return body.decode()


def test_page_offers_both_rooms_with_studio(rooms: Rooms) -> None:
    page = _page(rooms.cls)
    assert 'var ROOMS = ["mixroom", "studio"];' in page
    # #51: the target control sits next to Tracks, not between Stop and the position controls
    assert '<span class="mix-room"></span>\n<button type="button" class="mix-toggle"' in page
    stop = page.index('class="mix-stop"')
    assert page.index('class="mix-posctl"') < page.index('class="mix-room"')
    assert "mix-room" not in page[stop : page.index('class="mix-posctl"')]
    assert "'songml.mix.room.v1'" in page
    assert "'&room=' + encodeURIComponent(room)" in page
    assert "{ token: WRITE_TOKEN, room: room }" in page


def test_page_offers_the_mixroom_alone_without_studio(tmp_path) -> None:
    (tmp_path / "song.songml").write_text(_SONG)
    cls = _make_handler(tmp_path, bars_per_row=8, write_token=TOKEN, mix=Mock(spec=MixLayer))
    assert 'var ROOMS = ["mixroom"];' in _page(cls)


def test_page_names_a_studio_that_is_off(tmp_path) -> None:
    (tmp_path / "song.songml").write_text(_SONG)
    cls = _make_handler(
        tmp_path, bars_per_row=8, write_token=TOKEN, mix=Mock(spec=MixLayer), studio_off="x"
    )
    assert 'var ROOMS = ["mixroom", "studio"];' in _page(cls)


# -- the tempo bridge is unaffected --------------------------------------------------------


def _sets(rooms: Rooms) -> list[float]:
    with rooms.studio.lock:
        return [float(a[0]) for addr, a in rooms.studio.received if addr == SET_TEMPO]


def test_bridge_pushes_while_a_panel_drives_the_studio(rooms: Rooms) -> None:
    assert rooms.bridge.step() == "baseline"
    rooms.state("studio")  # a panel targets the studio: its layer polls at panel cadence
    assert wait_until(lambda: len(rooms.received("studio")) > 10)
    assert rooms.command("studio", "play")[0] == 200
    for _ in range(5):
        rooms.state("studio")
        assert rooms.bridge.step() == "unchanged"
    assert _sets(rooms) == []  # the studio's own polling never pushes
    with rooms.mixroom.lock:
        rooms.mixroom.song.tempo = 92.0
    assert rooms.bridge.step() == "confirmed"
    assert _sets(rooms) == [92.0]
    assert wait_until(lambda: rooms.state("studio")["tempo"] == 92.0)
    # A practice tempo in the studio survives the studio panel's polling, as before.
    with rooms.studio.lock:
        rooms.studio.song.tempo = 80.0
    for _ in range(5):
        rooms.state("studio")
        assert rooms.bridge.step() == "unchanged"
    assert wait_until(lambda: rooms.state("studio")["tempo"] == 80.0)
    assert rooms.bridge.step() == "unchanged"
    assert _sets(rooms) == [92.0]


def test_bridge_ignores_the_panel_target(rooms: Rooms) -> None:
    # Bert's default 4: mixroom -> studio push on change whatever room a panel targets.
    rooms.bridge.step()
    for room in ("mixroom", "studio", "mixroom"):
        rooms.state(room)
        with rooms.mixroom.lock:
            rooms.mixroom.song.tempo += 1.0
        assert rooms.bridge.step() == "confirmed"
    assert _sets(rooms) == [121.0, 122.0, 123.0]
    with rooms.mixroom.lock:
        assert rooms.mixroom.song.tempo == 123.0  # never set from the studio side


def test_bridge_thread_and_studio_commands_share_the_socket(rooms: Rooms) -> None:
    rooms.bridge.start()
    assert wait_until(lambda: rooms.bridge.last == 120.0)
    rooms.state("studio")
    for beat in (4.0, 8.0, 12.0):
        with rooms.mixroom.lock:
            rooms.mixroom.song.tempo = 100.0 + beat
        status, body = rooms.command("studio", "locate", beat=beat)
        assert (status, body["status"]) == (200, "ok")
        assert wait_until(lambda b=beat: rooms.state("studio")["tempo"] == 100.0 + b)
    rooms.bridge.close()
    assert _sets(rooms) == [104.0, 108.0, 112.0]


# -- a send the network refuses ----------------------------------------------------------


def test_send_failure_is_recorded_not_raised() -> None:
    layer = MixLayer(live=("192.0.2.7", 11000), room="studio")
    layer._sock = Mock()
    layer._sock.sendto.side_effect = OSError(errno.EHOSTUNREACH, "No route to host")
    layer._send("/live/song/get/tempo")  # must not raise: it would kill the poll thread
    assert layer.snapshot()["live_error"] == (
        "send to 192.0.2.7:11000 failed: [Errno 113] No route to host"
    )
    layer._sock = None
