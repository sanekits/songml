"""M2 tests: songml-serve --mixroom, the /api/mix/* routes and the song-page panel.

The routes run against the real mix layer and the fake AbletonOSC over loopback UDP, with
the M1 tests' scaled-down timings.
"""

from __future__ import annotations

import json
import socket
from collections.abc import Iterator
from io import BytesIO
from unittest.mock import Mock, patch

import pytest

from songml_utils.fake_abletonosc import FakeAbletonOSC
from songml_utils.html_exporter import to_html_string
from songml_utils.mixroom import MixLayer, MixroomPortTaken
from songml_utils.osc import OSCError, decode_message
from songml_utils.parser import parse_songml
from songml_utils.web_server import _make_handler, main

from .test_mixroom import FAST, free_udp_port, song, wait_until

TOKEN = "secret"

_SONG = """\
Title: Mix Song
Key: Cmaj
Tempo: 120
Time: 4/4

[Intro - 2 bars]
|  0  |  1  |
| C   | G   |
"""


def _handler(**kw):
    handler = object.__new__(kw.pop("cls"))
    handler.send_response = Mock()
    handler.send_header = Mock()
    handler.end_headers = Mock()
    handler.wfile = BytesIO()
    handler.log_date_time_string = Mock(return_value="00:00:00")
    for k, v in kw.items():
        setattr(handler, k, v)
    return handler


def get(cls, path: str) -> tuple[int, bytes]:
    h = _handler(cls=cls, path=path, command="GET")
    h.do_GET()
    return h.send_response.call_args[0][0], h.wfile.getvalue()


def post(cls, path: str, payload: object, raw: bytes | None = None) -> tuple[int, dict | bytes]:
    body = raw if raw is not None else json.dumps(payload).encode("utf-8")
    h = _handler(
        cls=cls,
        path=path,
        command="POST",
        rfile=BytesIO(body),
        headers={"Content-Length": str(len(body))},
    )
    h.do_POST()
    out = h.wfile.getvalue()
    try:
        return h.send_response.call_args[0][0], json.loads(out)
    except ValueError:
        return h.send_response.call_args[0][0], out


def state(cls) -> dict:
    status, body = get(cls, f"/api/mix/state?token={TOKEN}&room=mixroom")
    assert status == 200
    data = json.loads(body)
    assert data["ok"] is True
    return data["state"]


type Served = tuple[FakeAbletonOSC, MixLayer, type]


@pytest.fixture
def served(tmp_path) -> Iterator[Served]:
    (tmp_path / "song.songml").write_text(_SONG)
    reply_port = free_udp_port()
    fake = FakeAbletonOSC(song(), reply_port=reply_port).start()
    layer = MixLayer(live=fake.address, bind=("127.0.0.1", reply_port), timings=FAST).start()
    cls = _make_handler(tmp_path, bars_per_row=8, write_token=TOKEN, mix=layer)
    yield fake, layer, cls
    layer.close()
    fake.close()
    assert fake.dead_reason is None, fake.dead_reason


# -- without --mixroom ---------------------------------------------------------------


@pytest.mark.parametrize("command", ["play", "stop", "locate", "mute", "loop", "brace"])
def test_commands_404_without_mixroom(tmp_path, command) -> None:
    cls = _make_handler(tmp_path, bars_per_row=8, write_token=TOKEN)
    status, _ = post(cls, f"/api/mix/{command}", {"token": TOKEN, "room": "mixroom"})
    assert status == 404


def test_state_404_without_mixroom(tmp_path) -> None:
    cls = _make_handler(tmp_path, bars_per_row=8, write_token=TOKEN)
    assert get(cls, f"/api/mix/state?token={TOKEN}&room=mixroom")[0] == 404


def test_unknown_mix_command_404(served) -> None:
    _, _, cls = served
    assert post(cls, "/api/mix/overdub", {"token": TOKEN, "room": "mixroom"})[0] == 404


# -- token ---------------------------------------------------------------------------


def test_state_needs_token(served) -> None:
    _, _, cls = served
    assert get(cls, "/api/mix/state")[0] == 403
    assert get(cls, "/api/mix/state?token=wrong")[0] == 403


@pytest.mark.parametrize("command", ["play", "stop", "locate", "mute", "loop", "brace"])
def test_commands_need_token(served, command) -> None:
    fake, _, cls = served
    assert post(cls, f"/api/mix/{command}", {})[0] == 403
    assert post(cls, f"/api/mix/{command}", {"token": "wrong"})[0] == 403
    # Refused before reaching Live: nothing but polling was sent.
    with fake.lock:
        sent = {address for address, _ in fake.received}
    assert not sent & {
        "/live/song/continue_playing",
        "/live/song/stop_playing",
        "/live/song/set/current_song_time",
        "/live/track/set/mute",
    }


def test_mix_routes_503_without_server_token(tmp_path) -> None:
    layer = Mock(spec=MixLayer)
    cls = _make_handler(tmp_path, bars_per_row=8, write_token=None, mix=layer)
    assert get(cls, "/api/mix/state?token=x")[0] == 503
    assert post(cls, "/api/mix/play", {"token": "x"})[0] == 503
    layer.play.assert_not_called()


def test_bad_bodies(served) -> None:
    _, _, cls = served
    assert post(cls, "/api/mix/play", None, raw=b"not json")[0] == 400
    assert post(cls, "/api/mix/play", None, raw=b"[1]")[0] == 400
    assert post(cls, "/api/mix/play", None, raw=b"")[0] == 413
    big = json.dumps({"token": TOKEN, "room": "mixroom", "pad": "x" * 5000}).encode()
    assert post(cls, "/api/mix/play", None, raw=big)[0] == 413


# -- routes ----------------------------------------------------------------------------


def test_state_reports_live(served) -> None:
    _, _, cls = served
    s = state(cls)
    assert s["live"] == "ok"
    assert s["playing"] is False
    assert s["signature"] == [4, 4]
    assert wait_until(lambda: len(state(cls)["tracks"]) == 4)
    names = [t["name"] for t in state(cls)["tracks"]]
    assert names == ["Mic 1", "Bite piano", "Ballroom Blues", "MONITOR"]


def test_play_then_refused(served) -> None:
    fake, _, cls = served
    status, body = post(cls, "/api/mix/locate", {"token": TOKEN, "room": "mixroom", "beat": 32.0})
    assert (status, body["ok"]) == (200, True)
    assert body["state"]["beat"] == pytest.approx(32.0)
    status, body = post(cls, "/api/mix/play", {"token": TOKEN, "room": "mixroom"})
    assert (status, body["status"]) == (200, "ok")
    assert body["state"]["playing"] is True
    assert fake.position() >= 32.0  # play-then-locate: started from the located bar
    status, body = post(cls, "/api/mix/play", {"token": TOKEN, "room": "mixroom"})
    assert (status, body["status"]) == (409, "refused")
    assert "never retriggers" in body["error"]
    assert body["state"]["playing"] is True


def test_stop_then_refused(served) -> None:
    _, _, cls = served
    assert post(cls, "/api/mix/play", {"token": TOKEN, "room": "mixroom"})[0] == 200
    status, body = post(cls, "/api/mix/stop", {"token": TOKEN, "room": "mixroom"})
    assert (status, body["ok"], body["state"]["playing"]) == (200, True, False)
    status, body = post(cls, "/api/mix/stop", {"token": TOKEN, "room": "mixroom"})
    assert (status, body["status"]) == (409, "refused")
    assert "already stopped" in body["error"]


def test_locate_refusals(served) -> None:
    _, _, cls = served
    for bad in [-1, "8", None, True]:
        status, body = post(
            cls, "/api/mix/locate", {"token": TOKEN, "room": "mixroom", "beat": bad}
        )
        assert (status, body["status"]) == (409, "refused"), bad


def test_locate_while_playing(served) -> None:
    """songml#41: the locate route seeks while playing too."""
    fake, _, cls = served
    assert post(cls, "/api/mix/play", {"token": TOKEN, "room": "mixroom"})[0] == 200
    status, body = post(cls, "/api/mix/locate", {"token": TOKEN, "room": "mixroom", "beat": 32.0})
    assert (status, body["ok"]) == (200, True), body
    assert body["state"]["playing"] is True
    assert fake.position() >= 32.0


def test_mute_and_unmute(served) -> None:
    fake, _, cls = served
    status, body = post(
        cls,
        "/api/mix/mute",
        {"token": TOKEN, "room": "mixroom", "index": 1, "name": "Bite piano", "mute": True},
    )
    assert (status, body["ok"]) == (200, True)
    assert fake.song.tracks[1].mute is True
    status, body = post(
        cls,
        "/api/mix/mute",
        {"token": TOKEN, "room": "mixroom", "index": 1, "name": "Bite piano", "mute": False},
    )
    assert (status, body["ok"]) == (200, True)
    assert fake.song.tracks[1].mute is False


def test_mute_stale_name_refused(served) -> None:
    fake, _, cls = served
    status, body = post(
        cls,
        "/api/mix/mute",
        {"token": TOKEN, "room": "mixroom", "index": 1, "name": "Old name", "mute": True},
    )
    assert (status, body["status"]) == (409, "refused")
    assert "reload the page" in body["error"]
    assert fake.song.tracks[1].mute is False


def test_brace_and_loop_routes(served) -> None:
    fake, _, cls = served
    status, body = post(
        cls, "/api/mix/brace", {"token": TOKEN, "room": "mixroom", "start": 4, "length": 8}
    )
    assert (status, body["ok"]) == (200, True)
    assert body["state"]["loop"] == {"on": True, "start": 4.0, "length": 8.0}
    status, body = post(cls, "/api/mix/loop", {"token": TOKEN, "room": "mixroom", "on": False})
    assert (status, body["ok"]) == (200, True)
    assert body["state"]["loop"] == {"on": False, "start": 4.0, "length": 8.0}
    assert fake.song.loop is False
    assert state(cls)["loop"]["start"] == 4.0


def test_brace_and_loop_refusals(served) -> None:
    fake, _, cls = served
    status, body = post(cls, "/api/mix/brace", {"token": TOKEN, "room": "mixroom", "start": 4})
    assert (status, body["status"]) == (409, "refused")
    assert body["error"].startswith("length must be")
    status, body = post(cls, "/api/mix/loop", {"token": TOKEN, "room": "mixroom", "on": 1})
    assert (status, body["status"]) == (409, "refused")
    assert fake.song.loop is False


def test_record_route(served) -> None:
    fake, _, cls = served
    assert wait_until(lambda: state(cls)["record_mode"] is False)
    status, body = post(cls, "/api/mix/record", {"token": TOKEN, "room": "mixroom", "on": True})
    assert (status, body["ok"]) == (200, True)
    assert body["state"]["record_mode"] is True and fake.song.record_mode is True
    with fake.lock:
        fake.song.record_mode = False  # disarmed in Live
    assert wait_until(lambda: state(cls)["record_mode"] is False)
    status, body = post(cls, "/api/mix/record", {"token": TOKEN, "room": "mixroom", "on": 1})
    assert (status, body["status"]) == (409, "refused")
    with fake.lock:
        fake.ignore.add("/live/song/set/record_mode")
    status, body = post(cls, "/api/mix/record", {"token": TOKEN, "room": "mixroom", "on": True})
    assert (status, body["status"]) == (504, "unconfirmed")
    assert body["state"]["record_mode"] is False


def test_armed_routes(served) -> None:
    """songml#55: armed Play reports Live's own start point; armed seek is refused (409)."""
    fake, _, cls = served
    with fake.lock:
        fake.song.last_stop = 4.0
        fake.song.record_mode = True
    status, body = post(cls, "/api/mix/locate", {"token": TOKEN, "room": "mixroom", "beat": 32.0})
    assert (status, body["ok"]) == (200, True)  # stopped: untouched
    status, body = post(cls, "/api/mix/play", {"token": TOKEN, "room": "mixroom"})
    assert (status, body["status"]) == (504, "unconfirmed")
    assert "own start point" in body["error"]
    assert body["state"]["playing"] is True and body["state"]["record_mode"] is True
    status, body = post(cls, "/api/mix/locate", {"token": TOKEN, "room": "mixroom", "beat": 32.0})
    assert (status, body["status"]) == (409, "refused")
    assert "a locate while recording ends the take" in body["error"]
    assert fake.song.record_mode is True and fake.takes_ended == 0


def test_unconfirmed_is_504(served) -> None:
    fake, _, cls = served
    with fake.lock:
        fake.ignore.add("/live/track/get/mute")
    status, body = post(
        cls,
        "/api/mix/mute",
        {"token": TOKEN, "room": "mixroom", "index": 0, "name": "Mic 1", "mute": True},
    )
    assert (status, body["status"]) == (504, "unconfirmed")
    assert body["error"].startswith("no confirmation from Live")


def test_unreachable_is_502(served) -> None:
    fake, _, cls = served
    with fake.lock:
        fake.silent = True
    status, body = post(cls, "/api/mix/play", {"token": TOKEN, "room": "mixroom"})
    assert (status, body["status"]) == (502, "unreachable")
    assert "Live not answering" in body["error"]
    assert wait_until(lambda: state(cls)["live"] == "unreachable")


# -- Bert's #16 review items -----------------------------------------------------------


def test_osc_decode_wraps_bad_utf8() -> None:
    with pytest.raises(OSCError):
        decode_message(b"/x\xff\x00")


def test_garbage_datagram_does_not_kill_receive_loop(served) -> None:
    _, layer, cls = served
    assert state(cls)["live"] == "ok"
    junk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        junk.sendto(b"/live/song/get/tempo\x00\x00\x00\x00,s\x00\x00\xff\xfe\x00\x00", layer.bind)
    finally:
        junk.close()
    assert wait_until(lambda: (layer.snapshot()["live_error"] or "").startswith("bad datagram"))
    assert all(th.is_alive() for th in layer._threads)
    status, body = post(cls, "/api/mix/locate", {"token": TOKEN, "room": "mixroom", "beat": 8})
    assert (status, body["ok"]) == (200, True)


def test_mute_confirms_int_reply(served) -> None:
    fake, _, cls = served
    with fake.lock:
        fake.int_mutes = True
    status, body = post(
        cls,
        "/api/mix/mute",
        {"token": TOKEN, "room": "mixroom", "index": 2, "name": "Ballroom Blues", "mute": True},
    )
    assert (status, body["ok"]) == (200, True)
    status, body = post(
        cls,
        "/api/mix/mute",
        {"token": TOKEN, "room": "mixroom", "index": 2, "name": "Ballroom Blues", "mute": False},
    )
    assert (status, body["ok"]) == (200, True)


# -- the panel in the song page ---------------------------------------------------------


def _page(**kw) -> str:
    return to_html_string(parse_songml(_SONG), **kw)


def test_panel_with_token_and_mixroom() -> None:
    page = _page(editable=True, write_token=TOKEN, song_path="song.songml", mixroom=True)
    assert 'id="songml-mix"' in page
    assert "/api/mix/state" in page
    assert '"secret"' in page
    assert "__WRITE_TOKEN__" not in page


def test_panel_has_loop_controls() -> None:
    page = _page(editable=True, write_token=TOKEN, song_path="song.songml", mixroom=True)
    assert 'class="mix-loop"' in page and 'class="mix-brace"' in page
    assert "command('brace'" in page and "command('loop'" in page
    # An armed drag mustn't scroll the sheet by touch (songml#26).
    assert "body.loop-arm .song .strip{touch-action:none" in page


def test_panel_has_record_arm() -> None:
    page = _page(editable=True, write_token=TOKEN, song_path="song.songml", mixroom=True)
    assert 'class="mix-arm' in page and "Record arm" in page
    # The box sits in the left cluster, after Stop and before the position controls.
    assert page.index('class="mix-stop"') < page.index('class="mix-arm')
    assert page.index('class="mix-arm') < page.index('class="mix-posctl"')
    assert "command('record'" in page


def test_no_loop_controls_without_panel() -> None:
    page = _page(editable=True, write_token=TOKEN, song_path="song.songml")
    assert "mix-loop" not in page and "mix-brace" not in page and "loop-arm" not in page
    assert "mix-arm" not in page


def test_no_panel_without_token() -> None:
    page = _page(editable=False, write_token=None, song_path="song.songml", mixroom=True)
    assert "songml-mix" not in page
    assert "/api/mix/" not in page


def test_no_panel_without_mixroom() -> None:
    page = _page(editable=True, write_token=TOKEN, song_path="song.songml")
    assert "songml-mix" not in page


def test_served_song_page_has_panel(served) -> None:
    _, _, cls = served
    status, body = get(cls, "/song/song.songml")
    assert status == 200
    assert b'id="songml-mix"' in body


def test_served_song_page_no_panel_without_mixroom(tmp_path) -> None:
    (tmp_path / "song.songml").write_text(_SONG)
    cls = _make_handler(tmp_path, bars_per_row=8, write_token=TOKEN)
    status, body = get(cls, "/song/song.songml")
    assert status == 200
    assert b"songml-mix" not in body


# -- main --mixroom -----------------------------------------------------------------------


def _run_main(argv: list[str], env: dict[str, str]):
    with (
        patch("songml_utils.web_server.ThreadingHTTPServer") as srv_cls,
        patch("songml_utils.web_server.MixLayer") as mix_cls,
        patch("songml_utils.web_server.signal.signal") as sig,
        patch.dict("os.environ", env, clear=False),
        patch("sys.argv", ["songml-serve", *argv]),
    ):
        srv = srv_cls.return_value
        srv.serve_forever.side_effect = KeyboardInterrupt()
        mix = mix_cls.return_value
        mix.live, mix.bind = ("127.0.0.1", 11000), ("127.0.0.1", 11001)
        try:
            rc = main()
        except SystemExit as e:
            rc = e
        return rc, srv_cls, mix_cls, sig


def test_main_mixroom_needs_token(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("SONGML_WRITE_TOKEN", raising=False)
    rc, srv, mix_cls, _ = _run_main(["--root", str(tmp_path), "--mixroom"], {})
    assert rc == 1
    assert "--mixroom needs SONGML_WRITE_TOKEN" in capsys.readouterr().err
    mix_cls.assert_not_called()


def test_main_mixroom_starts_and_closes_layer(tmp_path, capsys) -> None:
    rc, srv, mix_cls, sig = _run_main(
        ["--root", str(tmp_path), "--mixroom"], {"SONGML_WRITE_TOKEN": TOKEN}
    )
    assert rc == 0
    mix = mix_cls.return_value
    mix.start.assert_called_once()
    mix.close.assert_called_once()
    assert srv.call_args[0][1].mix is mix  # ThreadingHTTPServer(addr, handler)
    assert sig.call_args[0][0].name == "SIGTERM"  # systemd stop drains, too
    assert "Mixroom:        enabled" in capsys.readouterr().out


def test_main_without_mixroom_has_no_layer(tmp_path, capsys) -> None:
    rc, srv, mix_cls, sig = _run_main(["--root", str(tmp_path)], {"SONGML_WRITE_TOKEN": TOKEN})
    assert rc == 0
    mix_cls.assert_not_called()
    sig.assert_not_called()
    assert srv.call_args[0][1].mix is None
    assert "Mixroom:        disabled" in capsys.readouterr().out


def test_main_mixroom_port_taken_exits_loudly(tmp_path) -> None:
    taken = MixroomPortTaken(("127.0.0.1", 11001), "held by PID 42 (python3)")
    with (
        patch("songml_utils.web_server.ThreadingHTTPServer") as srv_cls,
        patch("songml_utils.web_server.MixLayer") as mix_cls,
        patch("songml_utils.web_server.signal.signal"),
        patch.dict("os.environ", {"SONGML_WRITE_TOKEN": TOKEN}),
        patch("sys.argv", ["songml-serve", "--root", str(tmp_path), "--mixroom"]),
    ):
        mix_cls.return_value.start.side_effect = taken
        with pytest.raises(SystemExit) as exc:
            main()
    assert exc.value is taken
    assert "11001" in str(exc.value.code)
    srv_cls.return_value.server_close.assert_called_once()
    srv_cls.return_value.serve_forever.assert_not_called()


# -- spacebar = Play/Stop (#28) ------------------------------------------------------------


def test_panel_space_toggles_transport() -> None:
    page = _page(editable=True, write_token=TOKEN, song_path="song.songml", mixroom=True)
    # Capture-phase keydown and keyup: no scroll, no second press of a focused button.
    assert (
        "window.addEventListener('keydown', function (e) {\n    if (!spaceIsTransport(e))" in page
    )
    assert "window.addEventListener('keyup', function (e) {\n    if (spaceIsTransport(e))" in page
    assert "if (e.repeat) return;" in page  # a held space doesn't strobe
    # The buttons' own handlers, so busy and unconfirmed feedback are the same.
    assert "playBtn.addEventListener('click', onPlay);" in page
    assert "stopBtn.addEventListener('click', onStop);" in page
    assert "if (up && s.playing === true) onStop();" in page
    # Typing keeps its spaces.
    assert "if (editOpen()) return false;" in page
    assert "t.isContentEditable || t.closest('input, textarea, select')" in page


def test_panel_l_key_arms_set_loop() -> None:
    # L does what a tap on Set loop does (#37): the button's own click, so a disabled
    # button ignores it; both cases; typing guards shared with Space; no strobe.
    page = _page(editable=True, write_token=TOKEN, song_path="song.songml", mixroom=True)
    assert "if (!panelKey(e, 'l') && !panelKey(e, 'L')) return;" in page
    assert "braceBtn.click();" in page
    assert "function spaceIsTransport(e) { return panelKey(e, ' '); }" in page
    assert "if (e.key !== key || e.altKey || e.ctrlKey || e.metaKey || e.isComposing)" in page
    handler = page.split("if (!panelKey(e, 'l')")[1].split("}, true);")[0]
    assert "if (e.repeat) return;" in handler
    assert handler.index("e.repeat") < handler.index("braceBtn.click()")


def test_tap_and_position_buttons_locate_while_playing() -> None:
    # Les overruled stopped-only (2026-12-20, #41): no flash, no 'playing' tap state, and
    # the position buttons are enabled whenever Live's transport state is known.
    page = _page(editable=True, write_token=TOKEN, song_path="song.songml", mixroom=True)
    assert "stop first" not in page
    assert "'playing'" not in page.split("function tapState()")[1].split("function barAt")[0]
    for btn in ("homeBtn", "prevBtn", "nextBtn"):
        assert f"{btn}.disabled = busy || !known" in page
    # Prev/next work from the dead-reckoned position while playing, with a one-beat grace
    # so repeated Prev presses keep stepping back.
    assert "var grace = state.playing === true ? 1 : 1e-3;" in page
    assert "locateBar(Math.floor(beatNow() / len + 1e-6) + 2, nextBtn);" in page


def test_space_is_not_a_scroll_key() -> None:
    # Space no longer scrolls, so it must not pause follow (sync design §4.2).
    page = _page(editable=True, write_token=TOKEN, song_path="song.songml", mixroom=True)
    assert "var NAV_KEYS = ['PageUp', 'PageDown', 'ArrowUp', 'ArrowDown', 'Home', 'End'];" in page


@pytest.mark.parametrize(
    "kw",
    [
        {"editable": True, "write_token": TOKEN, "song_path": "song.songml"},
        {"editable": False, "write_token": None, "song_path": "song.songml", "mixroom": True},
    ],
)
def test_no_space_handler_without_panel(kw: dict) -> None:
    page = _page(**kw)
    assert "spaceIsTransport" not in page
    assert "panelKey" not in page
    assert "keydown" not in page


# -- track tree drawer, slice R1 (docs/track-tree-design.md §3, §6) -----------------------


def test_panel_has_track_drawer_not_tray() -> None:
    page = _page(editable=True, write_token=TOKEN, song_path="song.songml", mixroom=True)
    assert 'class="mix-drawer"' in page and 'class="mix-tree"' in page
    assert 'class="mix-toggle" aria-expanded="false" aria-label="Tracks">&#9776; Tracks<' in page
    # The tray and its tiles are gone, and so is the tray's persisted open state.
    for gone in ("mix-tray", "mix-grid", "mix-tile", "KEY_EXPANDED"):
        assert gone not in page
    assert "localStorage.removeItem('songml.mix.expanded')" in page
    # The tree comes from the parent index, and the drawer's state is never persisted.
    assert "t.group" in page and "t.grouped" not in page
    assert "room === 'mixroom' ? 'songml.mix.tree.v1'" in page
    # Rows wrap full names: no line clamp anywhere.
    assert "line-clamp" not in page


def test_drawer_auto_hide_rules_present() -> None:
    page = _page(editable=True, write_token=TOKEN, song_path="song.songml", mixroom=True)
    # No idle close, in either mode (Les 2026-12-08, #35): the timer machinery is gone.
    for gone in ("IDLE_MS", "idleTimer", "armIdle"):
        assert gone not in page
    assert "setDrawer(false);  // Les has set his mutes" in page  # Play closes it
    assert "if (e.key === 'Escape' && drawerOpen) setDrawer(false);" in page
    assert "if (drawerOpen && editOpen()) setDrawer(false);" in page
    assert "toggleBtn.addEventListener('click', function () { setDrawer(!drawerOpen); });" in page
    assert "dcloseBtn.addEventListener('click', function () { setDrawer(false); });" in page
    assert "if (document.hidden) { setDrawer(false);" in page
    # A chart tap that closes the drawer is swallowed before tap-a-bar sees it.
    assert "swallowClick = true;" in page


@pytest.mark.parametrize(
    "kw",
    [
        {"editable": True, "write_token": TOKEN, "song_path": "song.songml"},
        {"editable": False, "write_token": None, "song_path": "song.songml", "mixroom": True},
    ],
)
def test_no_drawer_without_panel(kw: dict) -> None:
    page = _page(**kw)
    assert "mix-drawer" not in page and "songml.mix.tree" not in page


# -- track tree hide, slice R2 (docs/track-tree-design.md §5) -----------------------------


def test_drawer_has_hide_manage_mode() -> None:
    page = _page(editable=True, write_token=TOKEN, song_path="song.songml", mixroom=True)
    # Header: Tracks, Hide..., x; Show all only shows in manage mode.
    assert '<button type="button" class="mix-showall" hidden>Show all</button>' in page
    assert (
        '<button type="button" class="mix-hide" aria-pressed="false">Hide&hellip;</button>' in page
    )
    assert "'Hiding \\u2014 tap to hide or show'" in page
    # Closing the drawer leaves manage mode.
    assert "if (!on && manage) setManage(false);" in page
    # In manage mode a row tap toggles hide and never mutes.
    assert "if (manage) toggleHidden(node); else onMute(node);" in page


def test_hide_store_failures_are_loud() -> None:
    page = _page(editable=True, write_token=TOKEN, song_path="song.songml", mixroom=True)
    assert "'hide not saved: browser storage unavailable'" in page
    assert "'saved hide list unreadable'" in page
    assert "if (storeLocked) return;" in page  # never overwrites an unreadable value itself
    assert "try/catch" not in page and "catch (e) { }" not in page


# -- bar notes (#43) ------------------------------------------------------------------------


def _notes_page(song_path: str = "song.songml") -> str:
    return _page(editable=True, write_token=TOKEN, song_path=song_path, mixroom=True)


def test_bar_menu_offers_notes() -> None:
    page = _notes_page()
    # The page's own menu on contextmenu (a right-click), never the browser's on a bar;
    # Notes is a real menu item.
    assert "document.addEventListener('contextmenu', function (e) {" in page
    handler = page.split("document.addEventListener('contextmenu'")[1].split("});")[0]
    assert handler.index("e.preventDefault();") < handler.index("openMenu(")
    assert "menu.setAttribute('role', 'menu');" in page
    assert 'role="menuitem" class="bm-notes">Notes\u2026</button>' in page


def test_bar_menu_conflict_guards() -> None:
    page = _notes_page()
    handler = page.split("document.addEventListener('contextmenu'")[1].split("});")[0]
    # Armed Set loop owns the sheet; a press that closed the drawer only closes it.
    assert "if (braceArmed || braceFrom !== null) return;" in handler
    assert "if (swallowClick) return;" in handler
    assert "if (editOpen()) return;" in handler
    # No long-press support (#47): opening the menu swallows no click; a right-click
    # sends none.
    assert "menuPress" not in handler
    # The chart press that closes the menu does nothing else: it never locates.
    close = page.split("window.addEventListener('pointerdown', function (e) {\n    menuPress")[1]
    close = close.split("}, true);")[0]
    assert "closeMenu();" in close
    assert "if (t && t.closest('.song .strip') && !braceArmed) menuPress = true;" in close
    assert "if (menuPress) { menuPress = false; return; }" in page
    tap = page.split("async function onTap(e) {")[1]
    assert tap.index("menuPress") < tap.index("braceArmed")
    # Arming Set loop closes the menu.
    assert "if (on) closeMenu();" in page


def test_note_editor_is_typing_for_transport_keys() -> None:
    page = _notes_page()
    assert "if (t && t.closest('#songml-note-pane')) return false;" in page
    key = page.split("function panelKey(e, key)")[1].split("function spaceIsTransport")[0]
    assert "#songml-note-pane" in key
    # Scrolling the editor, tip or menu doesn't pause follow.
    assert "e.target.closest('#songml-note-pane, #songml-note-tip, #songml-bar-menu')" in page


def test_note_save_clear_and_cancel() -> None:
    page = _notes_page()
    assert "if (text.trim() === '') delete notes[noteBar]; else notes[noteBar] = text;" in page
    assert "pane.querySelector('.np-cancel').addEventListener('click', closeNote);" in page
    # A refused write keeps the pane open with the text.
    assert "if (why) { paneMsg.textContent = why; return; }" in page
    # Saving re-reads the store first, so another tab's notes survive.
    save = page.split("function saveNote() {")[1].split("\n  }\n")[0]
    assert save.index("loadNotes();") < save.index("writeNotes(next)")


def test_notes_store_keyed_per_song_then_bar() -> None:
    page = _notes_page("Set 1/My Song.songml")
    assert "var KEY_NOTES = 'songml.notes.v1';" in page
    assert 'var SONG_PATH = "Set 1/My Song.songml";' in page
    assert "function songNotes() { return notesStore.songs[SONG_PATH] || {}; }" in page
    # Chart bar numbers come from the bar cells' data-bar.
    assert "document.querySelectorAll('.song .bar-num[data-bar]')" in page
    assert 'data-bar="1"' in page


def test_song_path_cannot_close_the_script() -> None:
    page = _notes_page("x</script><b>.songml")
    assert 'var SONG_PATH = "x<\\/script><b>.songml";' in page


def test_notes_store_failures_are_loud() -> None:
    page = _notes_page()
    assert "'bar notes unavailable: browser storage unavailable'" in page
    assert "'saved bar notes unreadable: not shown, not saved'" in page
    # An unreadable value is left as it is; the confirmed menu item is the one way out.
    assert "notesLocked = true;" in page
    assert "menuReset.hidden = !notesLocked;" in page
    assert "if (!window.confirm('The saved bar notes" in page
    # The strip shows the standing problem after Live's own conditions.
    assert "(statusMsg || syncMsg || roomNote || notesProblem)" in page


def test_note_indicator_and_tip() -> None:
    page = _notes_page()
    assert "ind.className = 'bar-note';" in page
    assert "b.el.appendChild(ind);" in page  # after the bar number and time stamp
    # The tip is for the mouse; touch taps the indicator, which opens the editor.
    assert "if (e.pointerType === 'mouse') showTip(b);" in page
    assert "tip.addEventListener('pointerenter', function () { clearTimeout(tipTimer); });" in page
    assert "tip.addEventListener('pointerleave', hideTipSoon);" in page
    click = page.split("ind.addEventListener('click'")[1].split("});")[0]
    assert "if (braceArmed || braceEnded || menuPress) return;" in click
    assert "e.stopPropagation();" in click and "openNote(b.bar);" in click


@pytest.mark.parametrize(
    "kw",
    [
        {"editable": True, "write_token": TOKEN, "song_path": "song.songml"},
        {"editable": False, "write_token": None, "song_path": "song.songml", "mixroom": True},
    ],
)
def test_no_notes_without_panel(kw: dict) -> None:
    page = _page(**kw)
    assert "songml.notes" not in page and "songml-bar-menu" not in page
