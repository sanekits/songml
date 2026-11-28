"""T1 tests: the bar <-> Live beat map songml-serve emits for the playhead.

Design: docs/transport-sheet-sync-design.md §2. The page's JS only looks these numbers
up, so the arithmetic and the sync-off checks are covered here.
"""

from __future__ import annotations

import json
import re

import pytest

from songml_utils.ast import Property
from songml_utils.html_exporter import bar_beat, sync_info, to_html_string
from songml_utils.parser import parse_songml

TOKEN = "secret-token-0123456789"


def _chart(props: str = "", time: str | None = None) -> str:
    head = "Title: Sync test\nTempo: 78\n" + (f"Time: {time}\n" if time else "") + props
    return (
        head + "\n[Pad - 1 bar]\n| 1 |\n| . |\n\n[Verse 1 - 3 bars]\n| 2 | 3 | 4 |\n| C | F | G |\n"
    )


def _page(text: str, **kw) -> str:
    opts = {
        "editable": True,
        "write_token": TOKEN,
        "song_path": "s.songml",
        "mixroom": True,
    }
    opts.update(kw)
    return to_html_string(parse_songml(text), **opts)


def _bar_cells(page: str) -> list[dict[str, str]]:
    cells = re.findall(r'<div class="bar-num"([^>]*)>', page)
    return [dict(re.findall(r'data-([a-z]+)="([^"]*)"', c)) for c in cells]


def _sync_blob(page: str) -> dict:
    m = re.search(r'<script type="application/json" id="songml-sync">(.*?)</script>', page)
    assert m, "no SYNC blob"
    return json.loads(m.group(1))


def test_default_map_chart_bar_n_is_live_bar_n() -> None:
    page = _page(_chart())
    cells = _bar_cells(page)
    assert [(c["bar"], c["beat"]) for c in cells] == [
        ("1", "0"),
        ("2", "4"),
        ("3", "8"),
        ("4", "12"),
    ]
    assert [c["section"] for c in cells] == ["Pad", "Verse 1", "Verse 1", "Verse 1"]
    assert _sync_blob(page) == {"meter": [4, 4], "lb1": 1, "tempo": 78.0, "off": None}


def test_explicit_live_bar_1_shifts_the_map() -> None:
    page = _page(_chart("Live-Bar-1: 5\n"))
    assert [c["beat"] for c in _bar_cells(page)] == ["16", "20", "24", "28"]
    assert _sync_blob(page)["lb1"] == 5


def test_live_bar_1_is_a_property() -> None:
    doc = parse_songml(_chart("Live-Bar-1: 5\n"))
    assert Property("Live-Bar-1", "5", 3) in doc.items


@pytest.mark.parametrize(
    ("time", "bar_len"),
    [("6/4", 6.0), ("3/4", 3.0), ("6/8", 3.0), ("7/8", 3.5)],
)
def test_bar_length_follows_the_meter(time: str, bar_len: float) -> None:
    sync = sync_info(parse_songml(_chart(time=time)))
    assert sync.off is None
    assert sync.bar_len == bar_len
    assert bar_beat(3, sync) == 2 * bar_len


def test_six_four_page_beats() -> None:
    page = _page(_chart(time="6/4"))
    assert [c["beat"] for c in _bar_cells(page)] == ["0", "6", "12", "18"]
    assert _sync_blob(page)["meter"] == [6, 4]


def test_seven_eight_page_beats_are_fractional() -> None:
    page = _page(_chart(time="7/8"))
    assert [c["beat"] for c in _bar_cells(page)] == ["0", "3.5", "7", "10.5"]


def test_meter_change_turns_sync_off() -> None:
    text = _chart(time="4/4") + "\nTime: 3/4\n\n[Bridge - 1 bar]\n| 5 |\n| D |\n"
    page = _page(text)
    assert _sync_blob(page)["off"] == "chart changes meter: bar sync off"
    cells = _bar_cells(page)
    assert cells and all("beat" not in c for c in cells)


def test_repeated_same_meter_is_not_a_change() -> None:
    text = _chart(time="4/4") + "\nTime: 4/4\n\n[Bridge - 1 bar]\n| 5 |\n| D |\n"
    assert sync_info(parse_songml(text)).off is None


@pytest.mark.parametrize("value", ["0", "x", "-2", "1.5", "05"])
def test_bad_live_bar_1_turns_sync_off(value: str) -> None:
    page = _page(_chart(f"Live-Bar-1: {value}\n"))
    blob = _sync_blob(page)
    assert blob["off"] == f'Live-Bar-1: "{value}" is not a bar number: bar sync off'
    assert blob["lb1"] is None
    assert all("beat" not in c for c in _bar_cells(page))


def test_conflicting_live_bar_1_turns_sync_off() -> None:
    sync = sync_info(parse_songml(_chart("Live-Bar-1: 5\nLive-Bar-1: 6\n")))
    assert sync.off == 'Live-Bar-1: set more than once ("5", "6"): bar sync off'


def test_bar_beat_refuses_when_off() -> None:
    sync = sync_info(parse_songml(_chart("Live-Bar-1: x\n")))
    with pytest.raises(ValueError, match="bar sync is off"):
        bar_beat(1, sync)


def test_untempo_chart_has_no_tempo_for_the_hint() -> None:
    doc = parse_songml(_chart().replace("Tempo: 78\n", "Tempo: fast\n"))
    assert sync_info(doc).tempo is None


def test_blob_cannot_close_its_script_element() -> None:
    page = _page(_chart("Live-Bar-1: </script><b>\n"))
    m = re.search(r'id="songml-sync">(.*?)</script>', page)
    assert m and json.loads(m.group(1))["off"].startswith('Live-Bar-1: "</script><b>"')


@pytest.mark.parametrize(
    "kw",
    [
        {"mixroom": False},
        {"editable": False, "write_token": None},
    ],
)
def test_no_sync_markup_without_the_panel(kw: dict) -> None:
    page = _page(_chart(), **kw)
    assert "data-beat" not in page
    assert "data-bar" not in page
    assert "songml-sync" not in page
    assert "songml-playhead" not in page
    assert "mix-follow" not in page
    assert "songml-tap-pending" not in page


def test_follow_button_starts_disabled() -> None:
    # T2 (design §4.2): Follow lights up only once a user scroll pauses follow.
    page = _page(_chart())
    assert re.search(
        r'<button type="button" class="mix-follow"[^>]* disabled>Follow</button>', page
    )


def test_page_without_panel_is_unchanged_by_sync() -> None:
    text = _chart()
    plain = to_html_string(parse_songml(text))
    assert plain == to_html_string(parse_songml(text), mixroom=True)
    assert 'class="bar-num" style=' in plain
