"""Tempo bridge (songml#45): fake AbletonOSC on both ends, over real loopback UDP.

The mixroom end is a ``MixLayer`` on a fake; the studio end is a second fake behind the
studio's own ``MixLayer`` (songml#49: the panel's Studio target), which the ``StudioLink``
sets and reads through: one owner for the studio reply port. ``step()`` is driven by hand so each test controls when the
bridge polls. One test runs the bridge's own thread.
"""

from __future__ import annotations

import errno
import socket
from collections.abc import Iterator
from dataclasses import dataclass
from unittest.mock import Mock, patch

import pytest

from songml_utils.fake_abletonosc import FakeAbletonOSC, FakeSong
from songml_utils.mixroom import MixLayer, Timings
from songml_utils.tempo_bridge import (
    REPLY_PORT,
    SET_TEMPO,
    StudioLink,
    StudioPortTaken,
    TempoBridge,
    parse_studio,
    reply_bind_for,
)
from songml_utils.web_server import main

from .test_mixroom import FAST, wait_until

TOKEN = "t0k"


def two_udp_ports() -> tuple[int, int]:
    """Two distinct free ports: both held while picking, so they can't come back equal."""
    socks = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
    for s in socks:
        s.bind(("127.0.0.1", 0))
    a, b = (s.getsockname()[1] for s in socks)
    for s in socks:
        s.close()
    return a, b


@dataclass
class Bridge:
    mixroom: FakeAbletonOSC
    studio: FakeAbletonOSC
    layer: MixLayer
    studio_layer: MixLayer
    bridge: TempoBridge
    logs: list[str]

    def sets(self) -> list[float]:
        with self.studio.lock:
            return [float(a[0]) for addr, a in self.studio.received if addr == SET_TEMPO]

    def mixroom_tempo(self, bpm: float) -> None:
        with self.mixroom.lock:
            self.mixroom.song.tempo = bpm

    def studio_tempo(self) -> float:
        with self.studio.lock:
            return self.studio.song.tempo


def _bridge(*, run_thread: bool = False, timings: Timings = FAST) -> Iterator[Bridge]:
    mix_reply, studio_reply = two_udp_ports()
    mixroom = FakeAbletonOSC(FakeSong(tempo=120.0), reply_port=mix_reply).start()
    studio = FakeAbletonOSC(FakeSong(tempo=100.0), reply_port=studio_reply).start()
    layer = MixLayer(live=mixroom.address, bind=("127.0.0.1", mix_reply), timings=timings)
    layer.start()
    studio_layer = MixLayer(
        live=studio.address,
        bind=("127.0.0.1", studio_reply),
        timings=timings,
        room="studio",
        port_taken=StudioPortTaken,
    ).start()
    logs: list[str] = []
    link = StudioLink(studio_layer, confirm_timeout=0.2)
    bridge = TempoBridge(layer, link, interval=0.02, log=logs.append)
    if run_thread:
        bridge.start()
    yield Bridge(mixroom, studio, layer, studio_layer, bridge, logs)
    bridge.close()
    studio_layer.close()
    layer.close()
    mixroom.close()
    studio.close()
    assert mixroom.dead_reason is None, mixroom.dead_reason
    assert studio.dead_reason is None, studio.dead_reason


@pytest.fixture
def rig() -> Iterator[Bridge]:
    yield from _bridge()


def test_baseline_observes_without_pushing(rig: Bridge) -> None:
    assert rig.bridge.step() == "baseline"
    assert rig.bridge.last == 120.0
    assert rig.sets() == []
    assert rig.studio_tempo() == 100.0  # the studio keeps its own tempo until a change
    assert "baseline 120 BPM" in rig.logs[-1]


def test_mixroom_change_pushes_exactly_one_confirmed_set(rig: Bridge) -> None:
    rig.bridge.step()
    rig.mixroom_tempo(87.3)
    assert rig.bridge.step() == "confirmed"
    assert rig.sets() == [pytest.approx(87.3, abs=1e-3)]
    assert rig.studio_tempo() == pytest.approx(87.3, abs=1e-3)
    assert "120 -> 87.3 BPM: studio set and confirmed" in rig.logs[-1]
    for _ in range(5):  # the same tempo on later polls is not a change
        assert rig.bridge.step() == "unchanged"
    assert len(rig.sets()) == 1


def test_no_change_no_push(rig: Bridge) -> None:
    rig.bridge.step()
    for _ in range(10):
        assert rig.bridge.step() == "unchanged"
    assert rig.sets() == []
    with rig.studio.lock:
        assert rig.studio.received == []  # not even a read: the studio is left alone


def test_deliberate_studio_change_after_push_survives(rig: Bridge) -> None:
    rig.bridge.step()
    rig.mixroom_tempo(130.0)
    assert rig.bridge.step() == "confirmed"
    with rig.studio.lock:
        rig.studio.song.tempo = 110.0  # Les sets a practice tempo in the studio
    for _ in range(10):
        assert rig.bridge.step() == "unchanged"
    assert rig.studio_tempo() == 110.0
    assert rig.sets() == [130.0]
    # The next mixroom change pushes again, over the practice tempo.
    rig.mixroom_tempo(140.0)
    assert rig.bridge.step() == "confirmed"
    assert rig.studio_tempo() == 140.0


def test_studio_down_is_a_quiet_noop_and_next_change_retries(rig: Bridge) -> None:
    rig.bridge.step()
    rig.studio.silent = True  # Live closed, or AbletonOSC not selected
    rig.mixroom_tempo(95.0)
    assert rig.bridge.step() == "studio-unreachable"
    assert "not answering; the next change will try again" in rig.logs[-1]
    # No retry while the mixroom tempo holds.
    for _ in range(5):
        assert rig.bridge.step() == "unchanged"
    assert rig.sets() == [95.0]
    rig.studio.silent = False
    rig.mixroom_tempo(96.0)
    assert rig.bridge.step() == "confirmed"
    assert rig.studio_tempo() == 96.0


def test_studio_host_gone_is_a_quiet_noop(rig: Bridge) -> None:
    rig.bridge.step()
    rig.studio.close()  # nothing listens on the studio port at all
    rig.mixroom_tempo(91.0)
    assert rig.bridge.step() == "studio-unreachable"
    assert rig.bridge.step() == "unchanged"


def test_stale_read_back_is_reread_not_resent(rig: Bridge) -> None:
    rig.bridge.step()
    rig.studio.stale_tempo_reads = 2  # AbletonOSC answers the same-tick read with the old value
    rig.mixroom_tempo(72.0)
    assert rig.bridge.step() == "confirmed"
    assert rig.sets() == [72.0]  # one set, more than one read
    with rig.studio.lock:
        reads = [addr for addr, _ in rig.studio.received if addr == "/live/song/get/tempo"]
    assert len(reads) >= 3


def test_studio_that_ignores_the_set_is_unconfirmed_once(rig: Bridge) -> None:
    rig.bridge.step()
    rig.studio.ignore = {SET_TEMPO}
    rig.mixroom_tempo(150.0)
    assert rig.bridge.step() == "unconfirmed"
    assert "it reads 100; not re-sending" in rig.logs[-1]
    assert rig.bridge.step() == "unchanged"


def test_mixroom_down_logs_once_and_keeps_baseline(rig: Bridge) -> None:
    rig.bridge.step()
    rig.mixroom.silent = True
    assert rig.bridge.step() == "mixroom-unreachable"
    assert rig.bridge.step() == "mixroom-unreachable"
    assert sum("mixroom Live not answering" in m for m in rig.logs) == 1
    assert rig.sets() == []
    # Back with a new song at another tempo: that's a change from the baseline.
    rig.mixroom.silent = False
    rig.mixroom_tempo(84.0)
    assert rig.bridge.step() == "confirmed"
    assert "answering again" in rig.logs[-2]


def test_mixroom_down_at_startup_defers_the_baseline(rig: Bridge) -> None:
    rig.mixroom.silent = True
    assert rig.bridge.step() == "mixroom-unreachable"
    rig.mixroom.silent = False
    assert rig.bridge.step() == "baseline"
    assert rig.sets() == []


@pytest.fixture
def running() -> Iterator[Bridge]:
    yield from _bridge(run_thread=True)


def test_bridge_thread_pushes_on_its_own(running: Bridge) -> None:
    assert wait_until(lambda: running.bridge.last == 120.0)
    running.mixroom_tempo(101.0)
    assert wait_until(lambda: running.studio_tempo() == 101.0)
    running.bridge.close()
    assert running.sets() == [101.0]


def test_mixlayer_read_tempo_is_not_a_watch(rig: Bridge) -> None:
    assert rig.layer.read_tempo() == 120.0
    assert not rig.layer._watched(rig.layer.clock())  # the panel's poll loop stays idle


# -- StudioLink plumbing -------------------------------------------------------------------


def test_studio_port_taken_exits_loudly() -> None:
    holder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    holder.bind(("127.0.0.1", 0))
    try:
        layer = MixLayer(
            live=("127.0.0.1", 9),
            bind=holder.getsockname(),
            room="studio",
            port_taken=StudioPortTaken,
        )
        with pytest.raises(StudioPortTaken) as exc:
            layer.start()
        assert str(holder.getsockname()[1]) in str(exc.value.code)
    finally:
        holder.close()


def test_reply_bind_is_the_route_source_on_11001() -> None:
    assert reply_bind_for(("127.0.0.1", 11000)) == ("127.0.0.1", REPLY_PORT)


@pytest.mark.parametrize(
    ("spec", "want"),
    [
        ("192.168.1.98", ("192.168.1.98", 11000)),
        ("192.168.1.98:11000", ("192.168.1.98", 11000)),
        ("studio.lan:12000", ("studio.lan", 12000)),
    ],
)
def test_parse_studio(spec: str, want: tuple[str, int]) -> None:
    assert parse_studio(spec) == want


@pytest.mark.parametrize("spec", ["", ":11000", "host:", "host:abc", "host:0", "host:70000"])
def test_parse_studio_rejects(spec: str) -> None:
    with pytest.raises(ValueError, match="HOST or HOST:PORT"):
        parse_studio(spec)


# -- songml-serve --studio -----------------------------------------------------------------


def _run_main(argv: list[str], studio_start_error: BaseException | None = None):
    with (
        patch("songml_utils.web_server.ThreadingHTTPServer") as srv_cls,
        patch("songml_utils.web_server.MixLayer") as mix_cls,
        patch("songml_utils.web_server.TempoBridge") as bridge_cls,
        patch("songml_utils.web_server.signal.signal"),
        patch.dict("os.environ", {"SONGML_WRITE_TOKEN": TOKEN}),
        patch("sys.argv", ["songml-serve", *argv]),
    ):
        srv_cls.return_value.serve_forever.side_effect = KeyboardInterrupt()
        order: list[str] = []
        # The first MixLayer built is the mixroom's, the second the studio's (songml#49).
        layers: list[Mock] = []

        def make_layer(**kw):
            layer = Mock(spec=MixLayer)
            layer.live = kw.get("live", ("127.0.0.1", 11000))
            layer.bind = kw.get("bind", ("127.0.0.1", 11001))
            name = kw.get("room", "mixroom")
            layer.close.side_effect = lambda: order.append(name)
            if name == "studio" and studio_start_error is not None:
                layer.start.side_effect = studio_start_error
            layers.append(layer)
            return layer

        mix_cls.side_effect = make_layer
        bridge = bridge_cls.return_value
        bridge.studio.live, bridge.studio.bind = ("127.0.0.1", 11000), ("127.0.0.1", 11001)
        bridge.close.side_effect = lambda: order.append("bridge")
        rc = main()
        return rc, mix_cls, layers, bridge_cls, order


def test_main_studio_needs_mixroom(tmp_path, capsys) -> None:
    rc, _mix, _layers, bridge_cls, _ = _run_main(["--root", str(tmp_path), "--studio", "127.0.0.1"])
    assert rc == 1
    assert "--studio needs --mixroom" in capsys.readouterr().err
    bridge_cls.assert_not_called()


def test_main_studio_bad_spec(tmp_path, capsys) -> None:
    rc, _mix, _layers, bridge_cls, _ = _run_main(
        ["--root", str(tmp_path), "--mixroom", "--studio", "host:abc"]
    )
    assert rc == 1
    assert "HOST or HOST:PORT" in capsys.readouterr().err
    bridge_cls.assert_not_called()


def test_main_studio_starts_bridge_and_closes_it_before_the_layer(tmp_path, capsys) -> None:
    rc, mix_cls, layers, bridge_cls, order = _run_main(
        ["--root", str(tmp_path), "--mixroom", "--studio", "127.0.0.1:11000"]
    )
    assert rc == 0
    mix, studio = layers
    assert bridge_cls.call_args[0][0] is mix
    link = bridge_cls.call_args[0][1]
    # The bridge speaks through the studio's mix layer, which holds the reply port.
    assert link.layer is studio
    assert mix_cls.call_args_list[1].kwargs == {
        "live": ("127.0.0.1", 11000),
        "bind": ("127.0.0.1", REPLY_PORT),
        "room": "studio",
        "port_taken": StudioPortTaken,
    }
    studio.start.assert_called_once()
    bridge_cls.return_value.start.assert_called_once()
    # No bridge read left in flight on either socket when the layers close.
    assert order == ["bridge", "studio", "mixroom"]
    out = capsys.readouterr().out
    assert "Tempo bridge:   mixroom -> studio 127.0.0.1:11000" in out
    assert "Studio:         panel target (AbletonOSC 127.0.0.1:11000" in out


def test_main_studio_unroutable_still_serves_and_says_why(tmp_path, capsys) -> None:
    # No route to the studio at startup is a network condition: the panel serves,
    # the bridge is off, and both the banner and stderr say so and why (PR #46 review).
    with patch(
        "songml_utils.web_server.reply_bind_for",
        side_effect=OSError(errno.ENETUNREACH, "Network is unreachable"),
    ):
        rc, mix_cls, layers, bridge_cls, order = _run_main(
            ["--root", str(tmp_path), "--mixroom", "--studio", "192.0.2.7"]
        )
    assert rc == 0
    bridge_cls.assert_not_called()
    assert len(layers) == 1  # no studio layer either: no reply address to bind
    layers[0].start.assert_called_once()
    assert order == ["mixroom"]
    out, err = capsys.readouterr()
    assert "tempo bridge and studio target DISABLED: no route to studio 192.0.2.7:11000" in err
    assert "Network is unreachable" in err
    assert "restart songml-serve to retry" in err
    assert "Tempo bridge:   DISABLED: no route to studio 192.0.2.7:11000" in out
    assert "Studio:         DISABLED: no route to studio 192.0.2.7:11000" in out
    assert "SongML server:" in out  # the panel serves


def test_main_studio_port_taken_still_exits_loudly(tmp_path) -> None:
    # A held reply port on this host is local misconfiguration: still a loud exit.
    taken = StudioPortTaken(("127.0.0.1", REPLY_PORT), "pid 4242 (squatter)")
    with pytest.raises(StudioPortTaken):
        _run_main(
            ["--root", str(tmp_path), "--mixroom", "--studio", "127.0.0.1"],
            studio_start_error=taken,
        )


def test_main_without_studio_has_no_bridge(tmp_path, capsys) -> None:
    rc, _mix, _layers, bridge_cls, _ = _run_main(["--root", str(tmp_path), "--mixroom"])
    assert rc == 0
    bridge_cls.assert_not_called()
    assert "Tempo bridge:   disabled" in capsys.readouterr().out
