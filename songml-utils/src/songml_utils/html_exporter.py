"""HTML chord-chart export from SongML AST."""

from __future__ import annotations

__all__ = ["to_html_string"]

import html as _html
import json as _json
import re as _re
from typing import NamedTuple

from .ast import Bar, Document, Property, Section


class RowSegment(NamedTuple):
    """One section's bars occupying a slice of a rendered row."""

    section: Section
    bars: list[Bar]
    color: str
    show_label: bool  # False for a non-first chunk of a section wrapped across rows


class SyncInfo(NamedTuple):
    """The chart's side of transport-sheet sync (docs/transport-sheet-sync-design.md §2).

    ``off`` is the reason sync can't work for this chart, or None. When it's set,
    ``bar_len`` is None and no bar gets a ``data-beat``.
    """

    meter: tuple[int, int] | None
    lb1: int | None  # Live bar on which chart bar 1 falls
    bar_len: float | None  # quarter notes per bar
    tempo: float | None  # the chart's Tempo:, for the "tempo differs" hint only
    off: str | None


_TIME_RE = _re.compile(r"^(\d+)/(\d+)$")
_LB1_RE = _re.compile(r"^[1-9][0-9]*$")


def sync_info(doc: Document) -> SyncInfo:
    """Work out the bar <-> Live beat map's inputs, or why sync is off for this chart."""
    times = list(dict.fromkeys(v.strip() for v in _props(doc, "Time"))) or ["4/4"]
    m = _TIME_RE.match(times[0])
    meter = (int(m.group(1)), int(m.group(2))) if m else None
    tempo_text = _prop(doc, "Tempo", "")
    try:
        tempo: float | None = float(tempo_text)
    except ValueError:
        tempo = None

    off: str | None = None
    lb1: int | None = None
    lb1_values = list(dict.fromkeys(v.strip() for v in _props(doc, "Live-Bar-1")))
    if len(times) > 1:
        off = "chart changes meter: bar sync off"
    elif meter is None:
        off = f'Time: "{times[0]}" is not a meter: bar sync off'
    elif len(lb1_values) > 1:
        shown = ", ".join(f'"{v}"' for v in lb1_values)
        off = f"Live-Bar-1: set more than once ({shown}): bar sync off"
    elif lb1_values and not _LB1_RE.match(lb1_values[0]):
        off = f'Live-Bar-1: "{lb1_values[0]}" is not a bar number: bar sync off'
    else:
        lb1 = int(lb1_values[0]) if lb1_values else 1
    bar_len = meter[0] * 4 / meter[1] if off is None and meter is not None else None
    return SyncInfo(meter, lb1, bar_len, tempo, off)


def bar_beat(bar_number: int, sync: SyncInfo) -> float:
    """Live beat (quarter notes from 0) where chart bar ``bar_number`` starts."""
    if sync.bar_len is None or sync.lb1 is None:
        raise ValueError(f"bar sync is off: {sync.off}")
    return (bar_number + sync.lb1 - 2) * sync.bar_len


def _sync_json(sync: SyncInfo) -> str:
    blob = {
        "meter": list(sync.meter) if sync.meter else None,
        "lb1": sync.lb1,
        "tempo": sync.tempo,
        "off": sync.off,
    }
    # Inside <script>: keep a "</script>" in a chart value from closing the element.
    return _json.dumps(blob).replace("</", "<\\/")


SECTION_COLORS = [
    "#fffde7",  # soft yellow
    "#e8f5e9",  # soft green
    "#e3f2fd",  # soft blue
    "#fce4ec",  # soft pink
    "#fff3e0",  # soft orange
    "#f3e5f5",  # soft purple
]

_CSS = """\
*,*::before,*::after{box-sizing:border-box}
body{font-family:system-ui,-apple-system,sans-serif;background:#e8e8e8;margin:0;padding:1rem;color:#111}
.song{max-width:1500px;margin:0 auto}
.back-link{display:block;font-size:.85rem;margin-bottom:.6rem}
h1{font-size:1.8rem;margin:0 0 .2rem}
.title-row{display:flex;align-items:baseline;gap:.75rem;flex-wrap:wrap;margin-bottom:.2rem}
.midi-btn{
  padding:.25rem .75rem;background:#1a73e8;color:#fff;border-radius:4px;
  font-size:.8rem;font-weight:600;text-decoration:none;white-space:nowrap
}
.midi-btn:hover{background:#1557b0;text-decoration:none;color:#fff}
.edit-btn{
  padding:.25rem .75rem;background:#0b8043;color:#fff;border:none;border-radius:4px;
  font-size:.8rem;font-weight:600;white-space:nowrap;cursor:pointer
}
.edit-btn:hover{background:#076b37}
#songml-edit-overlay{position:fixed;inset:0;z-index:1000;background:#fff;display:flex;flex-direction:column}
.songml-edit-bar{display:flex;align-items:center;gap:.75rem;padding:.5rem .75rem;background:#f1f3f4;border-bottom:1px solid #dadce0}
.songml-edit-title{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.songml-edit-warn{color:#b06000;font-size:.85rem;flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.songml-edit-bar button{padding:.35rem .9rem;font-size:.9rem;cursor:pointer}
.songml-edit-body{flex:1;min-height:0;overflow:auto}
.meta{color:#555;font-size:.9rem;margin-bottom:1.25rem}
.strip{margin-bottom:.6rem;border:1px solid #bbb;border-radius:4px;overflow:hidden}
.section-label{
  font-size:.72rem;font-weight:700;letter-spacing:.07em;text-transform:uppercase;
  padding:2px 8px;background:rgba(0,0,0,.13);color:#333
}
.grid-row{display:grid}
.bar-num{
  font-size:.68rem;color:#7b1fa2;font-weight:700;padding:1px 4px;white-space:nowrap;
  background:rgba(0,0,0,.07);border-left:2px solid rgba(0,0,0,.22)
}
.bar-num:first-child{border-left:none}
.bar-elapsed{font-style:italic;font-weight:400;color:#555}
.chords-row{min-height:2.5rem}
.chord{
  font-size:.95rem;font-weight:700;padding:3px 4px;
  border-left:1px solid rgba(0,0,0,.1);
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
  display:flex;align-items:center
}
.chord.bar-start{border-left:2px solid rgba(0,0,0,.28)}
.chord.dense{font-size:.72rem;white-space:normal;overflow-wrap:anywhere;text-overflow:clip}
.lyrics-row{}
.lyric{
  font-size:.8rem;font-style:italic;color:#333;
  padding:1px 4px 3px;
  border-left:2px solid rgba(0,0,0,.15);
  border-top:1px solid rgba(0,0,0,.1);
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis
}
.lyric:first-child{border-left:none}
a{color:#1a73e8;text-decoration:none}
a:hover{text-decoration:underline}
"""


_EDIT_CSS = """
.edit-btn{
  padding:.25rem .75rem;background:#0b8043;color:#fff;border:none;border-radius:4px;
  font-size:.8rem;font-weight:600;white-space:nowrap;cursor:pointer
}
.edit-btn:hover{background:#076b37}
#songml-edit-overlay{position:fixed;inset:0;z-index:1000;background:#fff;display:flex;flex-direction:column}
.songml-edit-bar{display:flex;align-items:center;gap:.75rem;padding:.5rem .75rem;background:#f1f3f4;border-bottom:1px solid #dadce0}
.songml-edit-title{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.songml-edit-warn{color:#b06000;font-size:.85rem;flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.songml-edit-bar button{padding:.35rem .9rem;font-size:.9rem;cursor:pointer}
.songml-edit-body{flex:1;min-height:0;overflow:auto}
"""

_EDIT_JS = """
// SongML in-browser editor overlay. Injected by songml-serve only when editing
// is enabled (SONGML_WRITE_TOKEN set). __REL_PATH__ and __WRITE_TOKEN__ are
// substituted server-side with JSON-quoted values.
(function () {
  'use strict';
  var REL_PATH = __REL_PATH__;
  var WRITE_TOKEN = __WRITE_TOKEN__;
  var VEDITOR_BASE = 'https://stabledog.github.io/veditor.web';
  var btn = document.getElementById('songml-edit-btn');
  if (!btn) return;

  var overlay = null;
  var veditor = null;
  var veditorModule = null;  // imported once per page load, reused across opens
  var view = null;  // CodeMirror EditorView returned by createEditor
  var openedContent = '';
  var savedContent = '';

  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  }

  function ensureCss() {
    if (document.getElementById('songml-veditor-css')) return;
    var link = document.createElement('link');
    link.id = 'songml-veditor-css';
    link.rel = 'stylesheet';
    link.href = VEDITOR_BASE + '/veditor.css?v=' + Date.now();
    document.head.appendChild(link);
  }

  async function openOverlay() {
    if (overlay) return;
    var resp;
    try {
      resp = await fetch('/api/source?path=' + encodeURIComponent(REL_PATH) +
                         '&token=' + encodeURIComponent(WRITE_TOKEN));
    } catch (e) {
      alert('Could not load source: ' + e);
      return;
    }
    if (!resp.ok) { alert('Could not load source (HTTP ' + resp.status + ')'); return; }
    var data = await resp.json();
    openedContent = data.content || '';
    savedContent = openedContent;

    ensureCss();

    overlay = document.createElement('div');
    overlay.id = 'songml-edit-overlay';
    overlay.innerHTML =
      '<div class="songml-edit-bar">' +
        '<span class="songml-edit-title">Editing ' + esc(REL_PATH) + '</span>' +
        '<span class="songml-edit-warn" id="songml-edit-warn"></span>' +
        '<button type="button" id="songml-edit-format" title="Renumber bars, align columns, fix chord casing">Format</button>' +
        '<button type="button" id="songml-edit-save">Save</button>' +
        '<button type="button" id="songml-edit-close">Close</button>' +
      '</div>' +
      '<div class="songml-edit-body" id="songml-edit-body"></div>';
    document.body.appendChild(overlay);
    document.getElementById('songml-edit-format').addEventListener('click', doFormat);
    document.getElementById('songml-edit-save').addEventListener('click', doSave);
    document.getElementById('songml-edit-close').addEventListener('click', doClose);

    try {
      // Cache-bust once per page load, not per open: a fresh module instance
      // per open would stack up independent copies of veditor and its vim layer.
      if (!veditorModule) {
        veditorModule = await import(VEDITOR_BASE + '/veditor.js?v=' + Date.now());
      }
      veditor = veditorModule;
    } catch (e) {
      alert('Could not load editor: ' + e);
      closeOverlay();
      return;
    }
    // veditor restores the user's CUA/VIM choice from localStorage itself;
    // don't override it here, or the choice never survives a close/reopen.
    view = veditor.createEditor(
      document.getElementById('songml-edit-body'),
      openedContent,
      { onSave: doSave, onQuit: doClose },
      { storagePrefix: 'songml' }
    );
    veditor.focusEditor();
  }

  async function doFormat() {
    if (!veditor || !view) return;
    var warnEl = document.getElementById('songml-edit-warn');
    var content = veditor.getEditorContent();
    warnEl.textContent = 'Formatting…';
    var resp, data;
    try {
      resp = await fetch('/api/format', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ content: content, token: WRITE_TOKEN })
      });
      data = await resp.json();
    } catch (e) {
      warnEl.textContent = 'Format failed: ' + e;
      return;
    }
    if (!(resp.ok && data.ok)) {
      warnEl.textContent = 'Format failed: ' + (data.error || ('HTTP ' + resp.status));
      return;
    }
    // Bail if the buffer changed while the request was in flight.
    if (!view || veditor.getEditorContent() !== content) {
      warnEl.textContent = 'Buffer changed during format; try again.';
      return;
    }
    if (data.content !== content) {
      // A normal edit (not setEditorContent): undoable, and leaves the buffer
      // dirty so the formatted text still has to be saved.
      view.dispatch({
        changes: { from: 0, to: view.state.doc.length, insert: data.content },
        selection: { anchor: Math.min(view.state.selection.main.head, data.content.length) }
      });
    }
    var what = data.content !== content ? 'Formatted (not saved yet)' : 'Already formatted';
    warnEl.textContent = (data.warnings && data.warnings.length)
      ? what + ', ' + data.warnings.length + ' warning(s): ' + data.warnings.join('; ')
      : what + '.';
    veditor.focusEditor();
  }

  async function doSave() {
    if (!veditor) return;
    var warnEl = document.getElementById('songml-edit-warn');
    var content = veditor.getEditorContent();
    warnEl.textContent = 'Saving\u2026';
    var resp, data;
    try {
      resp = await fetch('/api/save', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: REL_PATH, content: content, token: WRITE_TOKEN })
      });
      data = await resp.json();
    } catch (e) {
      warnEl.textContent = 'Save failed: ' + e;
      return;
    }
    if (resp.ok && data.ok) {
      savedContent = content;
      warnEl.textContent = (data.warnings && data.warnings.length)
        ? 'Saved with ' + data.warnings.length + ' warning(s): ' + data.warnings.join('; ')
        : 'Saved.';
    } else {
      warnEl.textContent = 'Save failed: ' + (data.error || ('HTTP ' + resp.status));
    }
  }

  function doClose() {
    if (veditor && veditor.isEditorDirty(savedContent)) {
      if (!window.confirm('Discard unsaved changes?')) return;
    }
    var changed = savedContent !== openedContent;
    closeOverlay();
    if (changed) window.location.reload();
  }

  function closeOverlay() {
    try { if (veditor) veditor.destroyEditor(); } catch (e) {}
    veditor = null;
    view = null;
    if (overlay && overlay.parentNode) overlay.parentNode.removeChild(overlay);
    overlay = null;
  }

  btn.addEventListener('click', openOverlay);
  // The library's "New song" lands here with #edit: open the editor straight away.
  if (window.location.hash === '#edit') {
    history.replaceState(null, '', window.location.pathname + window.location.search);
    openOverlay();
  }
})();
"""

_MIX_CSS = """
#songml-mix{position:fixed;left:0;right:0;bottom:0;z-index:900;background:#202124;color:#e8eaed;
  box-shadow:0 -2px 8px rgba(0,0,0,.35);font-size:16px;user-select:none;-webkit-user-select:none;
  touch-action:manipulation}
#songml-mix button{font:inherit;color:inherit;border:none;border-radius:8px;cursor:pointer;
  min-width:56px;min-height:56px;padding:0 14px;background:#3c4043}
#songml-mix button:disabled{opacity:.35;cursor:default}
#songml-mix button.busy{outline:3px solid #fbbc04}
.mix-strip{display:flex;align-items:center;gap:8px;padding:4px 8px;min-height:64px;flex-wrap:wrap}
#songml-mix .mix-play,#songml-mix .mix-stop{min-width:72px;min-height:56px;font-size:20px;font-weight:700}
#songml-mix .mix-play{background:#0b8043}
#songml-mix .mix-stop{background:#a50e0e}
/* Record arm (songml#53): the box and the orange Play show Live's record_mode read-back. */
#songml-mix .mix-play.armed{background:#e8710a}
.mix-arm{display:flex;align-items:center;gap:8px;min-height:56px;padding:0 10px;
  border-radius:8px;background:#3c4043;cursor:pointer}
.mix-arm input{width:26px;height:26px;margin:0;accent-color:#e8710a;cursor:inherit}
.mix-arm.off{opacity:.35;cursor:default}
#songml-mix .mix-arm.busy{outline:3px solid #fbbc04}
.mix-pos{font-size:22px;font-weight:700;font-variant-numeric:tabular-nums;min-width:7.5em}
.mix-meta{color:#bdc1c6;font-variant-numeric:tabular-nums}
.mix-live{display:flex;align-items:center;gap:6px;color:#bdc1c6}
.mix-dot{width:12px;height:12px;border-radius:50%;background:#5f6368}
.mix-live.ok .mix-dot{background:#34a853}
.mix-live.down .mix-dot{background:#ea4335}
.mix-msg{flex:1;min-width:8em;color:#fbbc04;font-size:15px;line-height:1.25}
#songml-mix.down .mix-pos,#songml-mix.down .mix-meta{opacity:.4}
/* Target room (songml#49, placed by #51): a list box just left of Tracks, pushed right
   with it; static text when the server offers one room. Studio also tints the strip's top
   edge, so the room shows at a glance. */
.mix-right{display:flex;align-items:center;gap:8px;margin-left:auto}  /* wraps as one */
.mix-room{display:flex;align-items:center}
#songml-mix .mix-room select{font:inherit;font-size:18px;font-weight:700;color:inherit;
  background:#3c4043;border:none;border-radius:8px;min-height:56px;min-width:9em;
  padding:0 12px;cursor:pointer;touch-action:manipulation}
#songml-mix.room-studio .mix-room select{background:#f6ae2d;color:#202124}
.mix-room-name{font-size:18px;font-weight:700;padding:0 6px}
#songml-mix.room-studio{box-shadow:0 -2px 8px rgba(0,0,0,.35),inset 0 4px 0 #f6ae2d}
#songml-mix .mix-toggle.lit{background:#8ab4f8;color:#202124;font-weight:700}
.mix-posctl{display:flex;gap:6px}
#songml-mix .mix-posctl button{min-width:48px;padding:0 10px;font-size:15px}
/* Track drawer (docs/track-tree-design.md §3): right edge, window top to the strip's top
   (bottom set from the strip's height), over the chart. Closed by default on every load. */
.mix-drawer{position:fixed;top:0;right:0;bottom:64px;width:min(420px,90vw);display:flex;
  flex-direction:column;background:#202124;box-shadow:-4px 0 12px rgba(0,0,0,.45);
  transform:translateX(105%);visibility:hidden;transition:transform .15s,visibility 0s .15s}
.mix-drawer.open{transform:none;visibility:visible;transition:transform .15s}
.mix-dhead,.mix-dfoot{display:flex;align-items:center;gap:8px;padding:4px 8px;flex:none}
.mix-dhead{border-bottom:1px solid #3c4043}
.mix-dtitle{flex:1;font-size:20px;font-weight:700;padding-left:6px}
.mix-dfoot{flex-direction:column;align-items:stretch;justify-content:center;gap:2px;
  border-top:1px solid #3c4043;color:#bdc1c6;font-size:15px;min-height:40px}
.mix-dfoot[hidden],.mix-dfoot div[hidden]{display:none}
.mix-dprob,.mix-hmuted{color:#fbbc04}
/* Hide's manage mode (§5.1): every node in place, hidden ones at 40 % with the eye-off mark;
   nodes hidden only by an ancestor are dimmed and not tappable. */
.mix-drawer.manage .mix-dhead{background:#3b3420}
.mix-drawer.manage .mix-dtitle{font-size:16px;font-weight:400}
#songml-mix .mix-showall[hidden]{display:none}
#songml-mix .mix-showall.confirm{background:#fbbc04;color:#202124;font-weight:700}
.mix-row.hid,.mix-row.hid-anc{opacity:.4}
#songml-mix .mix-row.hid-anc button:disabled{opacity:1}
.mix-eye{display:inline-block;vertical-align:-3px;margin-right:6px}
.mix-eye[hidden]{display:none}
.mix-tree{flex:1;overflow-y:auto;overscroll-behavior:contain;padding:6px 8px}
.mix-row{display:flex;align-items:stretch;margin:0 0 4px;border-left:10px solid
  var(--track-color,#808080);border-radius:6px;background:#e8eaed;color:#202124}
.mix-row[hidden]{display:none}
#songml-mix .mix-row button{background:transparent;color:inherit;border-radius:0 6px 6px 0}
#songml-mix .mix-chev{flex:none;width:56px;min-width:56px;padding:0;font-size:22px;
  border-right:1px solid rgba(0,0,0,.15)}
#songml-mix .mix-name{flex:1;min-width:0;min-height:56px;padding:8px 12px;font-size:18px;
  line-height:1.25;text-align:left;white-space:normal;overflow-wrap:anywhere}
#songml-mix .mix-row.group .mix-name{font-weight:700}
.mix-count{font-weight:400;color:#5f6368;font-size:15px}
.mix-why{display:block;font-size:13px;font-style:italic;font-weight:400}
.mix-why[hidden]{display:none}
.mix-row.muted{background:#3c4043;color:#9aa0a6}
.mix-row.muted .mix-label{text-decoration:line-through}
.mix-row.muted .mix-count{color:#9aa0a6}
.mix-row.silenced{background:#80868b;color:#2a2b2e}
.mix-row.silenced .mix-count{color:#2a2b2e}
.mix-empty{color:#9aa0a6;padding:8px}
#songml-playhead{position:absolute;z-index:800;pointer-events:none;border-radius:3px}
#songml-playhead[hidden]{display:none}
#songml-playhead.playing{background:rgba(255,109,0,.25)}
#songml-playhead.stopped{border:3px solid #ff6d00}
#songml-tap-pending{position:absolute;z-index:800;pointer-events:none;border-radius:3px;
  border:3px dashed #ff6d00}
#songml-tap-pending[hidden]{display:none}
body.sync-tap .song .strip{cursor:pointer}
/* A long press at the touchscreen would select chord text; a drag over selected text
   starts drag-and-drop and swallows the next tap. */
.song .strip{-webkit-user-select:none;user-select:none}
#songml-mix .mix-follow.lit{background:#ff6d00;color:#202124;font-weight:700}
/* Loop brace (songml#26): Live's brace on the bar-number cells, solid when looping is on,
   hatched when off. While "Set loop" is armed, a drag on the sheet sets the brace and
   doesn't scroll. */
#songml-mix .mix-loop.lit{background:#1a73e8;color:#fff;font-weight:700}
#songml-mix .mix-brace.lit{background:#fbbc04;color:#202124;font-weight:700}
body.loop-on .song .bar-num.loop-in{background:#1a73e8;color:#fff}
body.loop-on .song .bar-num.loop-in .bar-elapsed{color:#e8f0fe}
body.loop-off .song .bar-num.loop-in{
  background:repeating-linear-gradient(135deg,rgba(26,115,232,.35) 0 6px,transparent 6px 12px)}
.song .bar-num.loop-pending{background:#fbbc04;color:#202124}
body.loop-arm .song .strip{touch-action:none;cursor:crosshair}
/* Bar notes (songml#43): the page's own bar menu, the note editor pane (a quarter of the
   screen, over the chart's top, under the edit overlay), the indicator after a bar's
   number and time, and its hover tip. The indicator keeps the bar-num line's height. */
#songml-bar-menu{position:fixed;z-index:960;min-width:12em;background:#fff;color:#202124;
  border:1px solid #9aa0a6;border-radius:6px;box-shadow:0 4px 14px rgba(0,0,0,.35);
  padding:4px 0;font-size:16px;user-select:none;-webkit-user-select:none}
#songml-bar-menu[hidden]{display:none}
.bm-head{padding:4px 14px;color:#5f6368;font-size:13px;font-weight:700}
.bm-prob{padding:4px 14px;color:#b06000;font-size:13px;max-width:22em}
.bm-prob[hidden]{display:none}
#songml-bar-menu button{display:block;width:100%;min-height:44px;padding:0 14px;border:none;
  background:none;font:inherit;color:inherit;text-align:left;cursor:pointer}
#songml-bar-menu button:hover:not(:disabled),#songml-bar-menu button:focus-visible{
  background:#e8f0fe}
#songml-bar-menu button:disabled{color:#9aa0a6;cursor:default}
#songml-bar-menu button[hidden]{display:none}
#songml-note-pane{position:fixed;z-index:950;top:0;left:50%;transform:translateX(-50%);
  width:min(900px,100vw);height:25vh;min-height:11em;display:flex;flex-direction:column;
  background:#fff;color:#202124;border:1px solid #9aa0a6;border-top:none;
  border-radius:0 0 8px 8px;box-shadow:0 4px 16px rgba(0,0,0,.4)}
#songml-note-pane[hidden]{display:none}
.np-bar{display:flex;align-items:center;gap:8px;padding:4px 8px;background:#f1f3f4;
  border-bottom:1px solid #dadce0;flex:none}
.np-title{font-weight:700;white-space:nowrap}
.np-msg{flex:1;min-width:0;color:#b06000;font-size:14px}
#songml-note-pane button{min-width:72px;min-height:40px;padding:0 12px;font:inherit;
  border:none;border-radius:6px;cursor:pointer;background:#dadce0;color:#202124}
#songml-note-pane .np-save{background:#0b8043;color:#fff;font-weight:700}
#songml-note-pane textarea{flex:1;min-height:0;margin:0;padding:8px 10px;border:none;
  resize:none;font:16px/1.35 system-ui,-apple-system,sans-serif;outline:none}
.song .bar-num .bar-note{display:inline-block;position:relative;margin-left:4px;padding:0 4px;
  line-height:inherit;border-radius:3px;background:#fbbc04;color:#202124;font-style:normal;
  cursor:pointer}
/* A bigger touch target than the glyph, without growing the row. */
.song .bar-num .bar-note::before{content:"";position:absolute;inset:-8px -8px}
#songml-note-tip{position:fixed;z-index:970;max-width:min(360px,80vw);max-height:40vh;
  overflow:auto;padding:6px 10px;background:#fffde7;color:#202124;border:1px solid #c6a700;
  border-radius:6px;box-shadow:0 2px 10px rgba(0,0,0,.3);white-space:pre-wrap;
  overflow-wrap:anywhere;font-size:15px;line-height:1.35}
#songml-note-tip[hidden]{display:none}
"""

_MIX_JS = """
// SongML transport panel (design: docs/mixroom-transport-design.md §4). Injected by
// songml-serve only with --mixroom and editing enabled. __WRITE_TOKEN__ is
// substituted server-side with a JSON-quoted value. It drives one Live at a time, the
// page's target room (songml#49): ROOMS lists the rooms this server offers. The page only ever shows state
// read back from Live: a press shows "busy" until the command's re-read arrives.
(function () {
  'use strict';
  var WRITE_TOKEN = __WRITE_TOKEN__;
  var SONG_PATH = __SONG_PATH__;  // the song's path under --root: keys its bar notes
  var ROOMS = __MIX_ROOMS__;      // ['mixroom'] or ['mixroom', 'studio']
  var panel = document.getElementById('songml-mix');
  if (!panel) return;

  function $(cls) { return panel.querySelector('.' + cls); }
  var playBtn = $('mix-play'), stopBtn = $('mix-stop'), posEl = $('mix-pos');
  var metaEl = $('mix-meta'), liveEl = $('mix-live'), liveText = $('mix-live-text');
  var msgEl = $('mix-msg'), toggleBtn = $('mix-toggle');
  var homeBtn = $('mix-home'), prevBtn = $('mix-prev'), nextBtn = $('mix-next');
  var followBtn = $('mix-follow');
  var loopBtn = $('mix-loop'), braceBtn = $('mix-brace');
  var armEl = $('mix-arm'), armBox = armEl.querySelector('input');
  var drawer = $('mix-drawer'), tree = $('mix-tree'), dfoot = $('mix-dfoot');
  var dcloseBtn = $('mix-dclose'), dtitle = $('mix-dtitle');
  var hideBtn = $('mix-hide'), showAllBtn = $('mix-showall');
  var roomEl = $('mix-room');

  // -- Target room (songml#49) ----------------------------------------------------------
  // Per page and browser (localStorage), never server-global: a panel open in each room
  // must not fight over one switch. Every /api/mix/* call carries it.
  var KEY_ROOM = 'songml.mix.room.v1';
  var ROOM_LABEL = { mixroom: 'Mixroom', studio: 'Studio' };
  var roomNote = '';  // why the saved target couldn't be used or saved; '' when fine
  var room = (function () {
    var saved;
    try { saved = localStorage.getItem(KEY_ROOM); } catch (e) {
      roomNote = 'target not saved: browser storage unavailable';
      return 'mixroom';
    }
    if (saved === null) return 'mixroom';
    if (ROOMS.indexOf(saved) >= 0) return saved;
    // Named, never silent: the panel says it is driving the mixroom instead.
    roomNote = 'saved target ' + JSON.stringify(saved) +
      ' is not offered by this server: driving the mixroom';
    return 'mixroom';
  })();

  var state = null;          // last state read from the server, for the target room
  var roomGen = 0;           // bumped on a room switch: a read still out is dropped
  var renderedRev = null;    // tracks_rev the tree was built for
  var busy = false;          // a command is in flight
  var pollTimer = null, polling = false;
  var statusMsg = '';        // standing condition (Live down, server down); '' when fine
  var flashMsg = '', flashUntil = 0;  // a command's refusal or failure, shown for 4 s
  var drawerOpen = false;    // never persisted: every load starts closed (tree design §6.2)

  function barLen(s) {
    var num = s.signature && s.signature[0], den = s.signature && s.signature[1];
    if (!num || !den) return null;
    return num * 4 / den;  // Live beats are quarter notes
  }

  function curBar(s) {  // 1-based Live bar containing the current position
    var len = barLen(s);
    if (len === null || s.beat === null) return null;
    return Math.floor(s.beat / len + 1e-6) + 1;
  }

  function posText(s) {
    var len = barLen(s);
    if (len === null || s.beat === null) return 'bar \\u2013';
    var bar = curBar(s);
    var inBar = (s.beat - (bar - 1) * len) * s.signature[1] / 4;
    return 'bar ' + bar + ' . ' + (Math.floor(inBar + 1e-6) + 1);
  }

  function showMsg() {
    msgEl.textContent = Date.now() < flashUntil ? flashMsg
      : (statusMsg || syncMsg || roomNote || notesProblem);
  }

  // -- Transport-sheet sync, slice T1: bar map and playhead ----------------------------
  // Design: docs/transport-sheet-sync-design.md §2, §3. The bar -> beat map is computed
  // server-side (data-beat on each .bar-num cell); the page only looks numbers up.
  var SYNC = JSON.parse(document.getElementById('songml-sync').textContent);
  var chartBars = Array.prototype.map.call(
    document.querySelectorAll('.bar-num[data-beat]'), function (el) {
      return { bar: Number(el.dataset.bar), beat: Number(el.dataset.beat),
               section: el.dataset.section, el: el, strip: el.closest('.strip') };
    });
  chartBars.sort(function (a, b) { return a.beat - b.beat; });
  var chartBarLen = SYNC.meter ? SYNC.meter[0] * 4 / SYNC.meter[1] : null;
  var box = document.createElement('div');
  box.id = 'songml-playhead';
  box.hidden = true;
  document.body.appendChild(box);

  var anchor = null;     // last state accepted for the playhead: {beat, t0, playing, tempo, jump}
  var shown = null;      // chartBars index the box is on, or null when no box
  var shownMode = '';    // 'playing' | 'stopped'
  var cmdGen = 0;        // bumped at each command's start and end (poll-during-busy rule)
  var syncMsg = '';      // why sync is off, or the tempo hint; '' when fine
  var rafId = 0;

  function editOpen() { return !!document.getElementById('songml-edit-overlay'); }

  function syncReason(s) {  // '' when bar sync works against state s (Live reachable)
    if (SYNC.off) return SYNC.off;
    var sig = s.signature || [];
    if (sig[0] !== SYNC.meter[0] || sig[1] !== SYNC.meter[1]) {
      return 'chart is ' + SYNC.meter.join('/') + ', Live is ' +
        (sig[0] && sig[1] ? sig.join('/') : '?') + ': bar sync off';
    }
    return '';
  }

  function estimate(now) {  // dead reckoning from the anchor, capped at 1 s past it
    if (!anchor.playing) return anchor.beat;
    var dt = Math.min(Math.max(now - anchor.t0, 0), 1000);
    return anchor.beat + dt * anchor.tempo / 60000;
  }

  function adopt(s, arrived) {  // re-anchor the playhead on a state read back from Live
    if (!s || s.live !== 'ok' || s.beat === null || s.tempo === null ||
        s.transport_age_ms === null || s.playing === null) {
      anchor = null;
      return;
    }
    var playing = s.playing === true;
    var jump = !anchor || !playing || !anchor.playing ||
      Math.abs(estimate(arrived) - s.beat) > 1;
    anchor = { beat: s.beat, t0: arrived - s.transport_age_ms, playing: playing,
               tempo: s.tempo, jump: jump };
  }

  function barIndex(beat) {  // -1 before the chart, chartBars.length past its end
    var n = chartBars.length;
    if (!n || beat < chartBars[0].beat - 1e-6) return -1;
    if (beat >= chartBars[n - 1].beat + chartBarLen - 1e-6) return n;
    var lo = 0, hi = n - 1;
    while (lo < hi) {  // last bar starting at or before beat
      var mid = (lo + hi + 1) >> 1;
      if (chartBars[mid].beat <= beat + 1e-6) lo = mid; else hi = mid - 1;
    }
    return lo;
  }

  function syncText(beat, idx) {  // the readout, Live's view then the chart's
    var liveBar = Math.floor(beat / chartBarLen + 1e-6) + 1;
    var inBar = (beat - (liveBar - 1) * chartBarLen) * SYNC.meter[1] / 4;
    var text = (SYNC.lb1 !== 1 ? 'Live ' : 'bar ') + liveBar + ' . ' +
      (Math.floor(inBar + 1e-6) + 1);
    if (idx < 0) return text + ' (before chart)';
    if (idx >= chartBars.length) return text + ' (past end)';
    var b = chartBars[idx];
    return text + (SYNC.lb1 !== 1 ? ' \\u00b7 chart ' + b.bar : '') + ' \\u00b7 ' + b.section;
  }

  function cover(el, idx) {  // put el over bar idx: its .bar-num column, its strip's height
    var cell = chartBars[idx].el.getBoundingClientRect();
    var strip = chartBars[idx].strip.getBoundingClientRect();
    el.style.left = (cell.left + window.scrollX) + 'px';
    el.style.width = cell.width + 'px';
    el.style.top = (strip.top + window.scrollY) + 'px';
    el.style.height = strip.height + 'px';
    el.hidden = false;
  }

  function placeBox(idx, mode) {
    cover(box, idx);
    box.className = mode;
  }

  function drawPlayhead() {
    var s = state, now = performance.now();
    var up = !!s && s.live === 'ok';
    var reason = up ? syncReason(s) : '';
    var hint = '';
    if (up && !reason && SYNC.tempo !== null && s.tempo !== null &&
        Math.abs(SYNC.tempo - s.tempo) > 0.5) hint = 'tempo differs from chart';
    if ((reason || hint) !== syncMsg) { syncMsg = reason || hint; showMsg(); }
    // While playing, an anchor older than 1.5 s is stale: no box until the next one.
    var live = up && !reason && !editOpen() && anchor !== null &&
      !(anchor.playing && now - anchor.t0 > 1500);
    if (paused && !(live && anchor.playing)) setPaused(false);
    if (!live) {
      box.hidden = true;
      shown = null;
      wantPlace = false;  // no box, no row to bring into view
      return;
    }
    var est = estimate(now), idx = barIndex(est);
    var mode = anchor.playing ? 'playing' : 'stopped';
    // Don't flick back a bar at a bar line: only an anchor more than 1/4 beat before
    // the shown bar's start (or a jump) moves the highlight back.
    if (mode === 'playing' && shownMode === 'playing' && !anchor.jump && shown !== null &&
        idx === shown - 1 && est >= chartBars[shown].beat - 0.25) idx = shown;
    var text = syncText(est, idx);
    if (posEl.textContent !== text) posEl.textContent = text;
    if (idx < 0 || idx >= chartBars.length) {
      box.hidden = true;
      shown = null;
      wantPlace = false;  // no box, no row to bring into view
      return;
    }
    var moved = idx !== shown || mode !== shownMode || box.hidden;
    if (moved) placeBox(idx, mode);
    shown = idx;
    shownMode = mode;
    if (moved) autoScroll(idx);
  }

  // -- Slice T2: auto-scroll (design §4) ------------------------------------------------
  // A row is a .strip. The visible region is the viewport above the panel. Checked only
  // when the box moves (a bar change, a jump, or a relayout), never per frame.
  var strips = Array.prototype.slice.call(document.querySelectorAll('.song .strip'));
  chartBars.forEach(function (b) { b.row = strips.indexOf(b.strip); });
  var paused = false;        // a user scroll paused follow (§4.2); only while playing
  var wantPlace = false;     // bring the box's row into view on its next placement
  var lastIdx = null, lastPlaying = false;  // what autoScroll last saw: tells a bar change
  var ownTo = null, ownUntil = 0;  // our own smooth scroll in flight, and its target

  function viewRows() {  // strip rects as they will be once our own scroll lands
    var shift = ownTo !== null && performance.now() < ownUntil ? ownTo - window.scrollY : 0;
    var v = { y: window.scrollY + shift, bottom: window.innerHeight - panel.offsetHeight,
              first: -1, last: -1, rects: [] };
    strips.forEach(function (el, i) {
      var r = el.getBoundingClientRect(), top = r.top - shift, bot = r.bottom - shift;
      v.rects.push({ top: top, bottom: bot });
      if (v.first < 0 && bot > 0) v.first = i;          // first (maybe partly) visible
      if (bot > 0 && bot <= v.bottom) v.last = i;       // last fully visible bottom
    });
    v.few = v.last < 0 || v.last - v.first <= 1;  // only one or two rows fit
    return v;
  }

  function inView(v, row) {
    var r = v.rects[row];
    return r.top < v.bottom && r.bottom > 0;
  }

  function scrollToY(y) {
    var max = document.documentElement.scrollHeight - window.innerHeight;
    y = Math.round(Math.max(0, Math.min(max, y)));  // the browser clamps at the end anyway
    if (Math.abs(y - window.scrollY) < 1) return;
    ownTo = y;
    ownUntil = performance.now() + 800;
    window.scrollTo({ top: y, behavior: 'smooth' });
  }

  function placeRow(v, row) {  // §4.3: second from the top, or the top for the first row
    if (v.few) scrollToY(v.y + v.rects[row].top);  // second from the top would hide it
    else scrollToY(row > 0 ? v.y + v.rects[row - 1].top : 0);
  }

  function autoScroll(idx) {
    // Play counts as entering the row it starts in.
    var barChanged = idx !== lastIdx || (anchor.playing && !lastPlaying);
    lastIdx = idx;
    lastPlaying = anchor.playing;
    var row = chartBars[idx].row, v = viewRows();
    if (wantPlace) {  // Follow pressed (§4.2) or Les's own locate (§5.3)
      wantPlace = false;
      if (!inView(v, row)) { placeRow(v, row); return; }
    }
    if (!anchor.playing) return;  // stopped: never scrolls on its own
    if (!inView(v, row)) {        // jump, re-entry, load while playing
      if (!paused) placeRow(v, row);
      return;
    }
    if (!barChanged) return;
    // The second-to-last visible row; the first row when only one or two fit.
    if (row < (v.few ? v.first : v.last - 1)) return;
    if (paused) setPaused(false);  // caught up with the view Les scrolled to
    // One row: the strip after the first visible one goes to the top. When only one or
    // two rows fit, that's the current row itself (§4.1).
    var to = v.few ? row : v.first + 1;
    if (to < strips.length) scrollToY(v.y + v.rects[to].top);
  }

  function setPaused(on) {
    paused = on;
    followBtn.disabled = !on;
    followBtn.classList.toggle('lit', on);
  }

  // User scrolls, not 'scroll' events (our own scrolling fires those too). Scrolls inside
  // the panel (the track drawer) and in the editor don't count.
  // Space isn't one: it's the transport key and never scrolls (#28, onSpace below).
  var NAV_KEYS = ['PageUp', 'PageDown', 'ArrowUp', 'ArrowDown', 'Home', 'End'];
  function userScroll(e) {
    if (paused || !anchor || !anchor.playing || editOpen() || braceArmed) return;
    if (e.target && e.target.nodeType === 1 && panel.contains(e.target)) return;
    // Scrolling a bar note's editor, tip or menu isn't scrolling the chart (#43).
    if (e.target && e.target.closest &&
        e.target.closest('#songml-note-pane, #songml-note-tip, #songml-bar-menu')) return;
    setPaused(true);
  }
  window.addEventListener('wheel', function (e) { if (!e.ctrlKey) userScroll(e); },
                          { passive: true });
  window.addEventListener('touchmove', userScroll, { passive: true });
  window.addEventListener('keydown', function (e) {
    if (NAV_KEYS.indexOf(e.key) < 0 || e.altKey || e.ctrlKey || e.metaKey) return;
    var t = e.target && e.target.closest ? e.target : null;
    if (t && t.closest('input, textarea, select, [contenteditable]')) return;
    userScroll(e);
  });
  followBtn.addEventListener('click', function () {
    setPaused(false);
    wantPlace = true;
    relayout();
  });

  function tick() {  // animation loop, only while Live plays
    rafId = 0;
    drawPlayhead();
    if (anchor && anchor.playing) rafId = requestAnimationFrame(tick);
  }

  function syncUpdated() {  // after each state change
    drawPlayhead();
    if (anchor && anchor.playing && !rafId) rafId = requestAnimationFrame(tick);
  }

  function relayout() {  // bar cells moved: re-place the box
    shown = null;
    drawPlayhead();
    if (pendIdx !== null) cover(pend, pendIdx);
  }

  function flash(text, ms) {
    ms = ms || 4000;
    flashMsg = text;
    flashUntil = Date.now() + ms;
    showMsg();
    setTimeout(showMsg, ms + 50);
  }

  // -- Slice T3: tap a bar (design §5) ----------------------------------------------------
  // Stopped or playing (Les, 2026-12-20, #41). The tapped bar gets a pending outline at
  // once; the playhead then lands where Live reports, from the locate's re-read: the
  // stopped outline, or the playing fill moving on from there. The page never shows a
  // position it only asked for.
  var pend = document.createElement('div');
  pend.id = 'songml-tap-pending';
  pend.hidden = true;
  document.body.appendChild(pend);
  var pendIdx = null;   // chartBars index awaiting the locate's re-read
  var downAt = null;    // where the last press went down, to tell a tap from a drag

  function tapState() {  // '' when a tap may locate, or 'off' (ignored)
    var s = state;
    if (!s || s.live !== 'ok' || busy || editOpen() || !chartBars.length || syncReason(s)) {
      return 'off';
    }
    return s.playing === true || s.playing === false ? '' : 'off';
  }

  function barAt(e) {  // chartBars index under a tap: its strip, then the bar's column
    var strip = e.target && e.target.closest ? e.target.closest('.song .strip') : null;
    if (!strip) return -1;
    for (var i = 0; i < chartBars.length; i++) {
      if (chartBars[i].strip !== strip) continue;
      var r = chartBars[i].el.getBoundingClientRect();
      if (e.clientX >= r.left && e.clientX < r.right) return i;
    }
    return -1;
  }

  async function onTap(e) {
    if (menuPress) { menuPress = false; return; }  // the press that closed the bar menu
    if (braceArmed || braceEnded) { braceEnded = false; return; }  // a brace drag, not a tap
    var idx = barAt(e);
    var moved = downAt && Math.abs(e.clientX - downAt.x) + Math.abs(e.clientY - downAt.y) > 10;
    downAt = null;
    if (idx < 0 || moved) return;  // a drag isn't a tap (§5.1)
    if (tapState() || chartBars[idx].beat < 0) return;  // < 0: before Live's bar 1
    // A tap while playing says where Les is looking: follow resumes, as Play does (§4.2).
    if (state.playing === true) setPaused(false);
    pendIdx = idx;
    cover(pend, idx);
    await command('locate', { beat: chartBars[idx].beat });
    pendIdx = null;
    pend.hidden = true;
  }
  document.addEventListener('pointerdown', function (e) {
    downAt = { x: e.clientX, y: e.clientY };
  }, true);
  document.addEventListener('click', onTap);

  // -- Loop brace (songml#26) -----------------------------------------------------------
  // "Set loop" arms one drag on the sheet: press on a bar = loop start (its beat 1),
  // release on a bar = loop end, included. The drag sets the brace and switches looping
  // on. The Loop button only switches looping on or off; it never moves the brace. The
  // sheet shows the brace Live reports, never one it only asked for.
  var braceArmed = false;  // the next press on the sheet starts a brace drag
  var braceFrom = null;    // chartBars index the drag started on, while dragging
  var braceEnded = false;  // a drag just ended: swallow the click that follows it
  var loopKey = '';        // the brace the bar cells were last drawn for

  function braceState() {  // '' when a brace may be set from the sheet, else why not
    var s = state;
    if (!s || s.live !== 'ok') return 'Live not answering';
    if (busy) return 'busy';
    if (editOpen()) return 'editor open';
    if (!chartBars.length) return 'no bars';
    return syncReason(s);
  }

  function setArmed(on) {
    braceArmed = on;
    braceFrom = null;
    document.body.classList.toggle('loop-arm', on);
    braceBtn.classList.toggle('lit', on);
    braceBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
    markPending(-1, -1);
    if (on) closeMenu();
    if (on) flash('drag across the bars to loop (Set loop or L again to cancel)', 6000);
  }

  function markPending(lo, hi) {
    chartBars.forEach(function (b, i) {
      b.el.classList.toggle('loop-pending', i >= lo && i <= hi);
    });
  }

  function barUnder(x, y) {  // chartBars index under a viewport point, or -1
    var el = document.elementFromPoint(x, y);
    return el ? barAt({ target: el, clientX: x }) : -1;
  }

  function braceDown(e) {
    if (!braceArmed || e.button > 0) return;
    var idx = barAt(e);
    if (idx < 0) return;  // not on the chart: the press does whatever it did before
    e.preventDefault();
    braceFrom = idx;
    markPending(idx, idx);
  }

  function braceMove(e) {
    if (braceFrom === null) return;
    var idx = barUnder(e.clientX, e.clientY);
    if (idx >= 0) markPending(Math.min(braceFrom, idx), Math.max(braceFrom, idx));
  }

  async function braceUp(e) {
    if (braceFrom === null) return;
    var from = braceFrom, to = barUnder(e.clientX, e.clientY);
    braceEnded = true;
    setTimeout(function () { braceEnded = false; }, 400);  // in case no click follows
    setArmed(false);
    if (to < 0) { flash('loop not set: release on a bar'); return; }
    var lo = Math.min(from, to), hi = Math.max(from, to);  // dragged back: still lo..hi
    var why = braceState();
    if (why) { flash('loop not set: ' + why); return; }
    if (chartBars[lo].beat < 0) { flash('loop not set: that bar is before Live bar 1'); return; }
    markPending(lo, hi);
    await command('brace', {
      start: chartBars[lo].beat,
      length: chartBars[hi].beat - chartBars[lo].beat + chartBarLen
    }, braceBtn);
    markPending(-1, -1);
  }

  document.addEventListener('pointerdown', braceDown);
  document.addEventListener('pointermove', braceMove);
  document.addEventListener('pointerup', braceUp);
  document.addEventListener('pointercancel', function () {
    if (braceFrom !== null) { setArmed(false); flash('loop not set: the drag was cancelled'); }
  });
  window.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && braceArmed) setArmed(false);
  });
  braceBtn.addEventListener('click', function () { setArmed(!braceArmed); });
  loopBtn.addEventListener('click', function () {
    command('loop', { on: !(state && state.loop && state.loop.on) }, loopBtn);
  });

  function loopLabel(lp, len) {  // the brace in Live bars, as the position readout counts
    if (lp.start === null || lp.length === null) return 'Loop';
    var a = lp.start / len, n = lp.length / len;
    var whole = Math.abs(a - Math.round(a)) < 1e-3 && Math.abs(n - Math.round(n)) < 1e-3;
    if (!whole) return 'Loop beats ' + (+lp.start.toFixed(2)) + '+' + (+lp.length.toFixed(2));
    a = Math.round(a) + 1; n = Math.round(n);
    return 'Loop ' + (n === 1 ? 'bar ' + a : a + '\\u2013' + (a + n - 1));
  }

  // Record arm (#53): the box is Live's record_mode, never the click. A click asks Live
  // for the other state and puts the box back at once; only the read-back (the command's
  // re-read, or the next poll) ticks it, and only a read-back of true turns Play orange.
  // Arming in Live shows here on the next poll. Pressing Play stays the ordinary Play.
  armBox.addEventListener('click', function (e) {
    e.preventDefault();
    armBox.blur();  // a focused box would swallow Space
    var s = state;
    if (busy || !s || s.live !== 'ok' || typeof s.record_mode !== 'boolean') return;
    command('record', { on: !s.record_mode }, armEl);
  });

  function drawArm(s) {
    var known = !!s && s.live === 'ok' && typeof s.record_mode === 'boolean';
    var armed = known && s.record_mode === true;
    armBox.checked = armed;
    armBox.disabled = busy || !known;
    armEl.classList.toggle('off', !known);
    playBtn.classList.toggle('armed', armed);
    playBtn.setAttribute('aria-label', armed ? 'Play (record armed)' : 'Play');
  }

  function drawLoop(s) {  // the Loop button and the brace on the bar cells
    var lp = s && s.live === 'ok' && s.loop ? s.loop : null;
    var known = !!lp && lp.on !== null;
    loopBtn.disabled = busy || !known;
    loopBtn.classList.toggle('lit', known && lp.on);
    loopBtn.setAttribute('aria-pressed', known && lp.on ? 'true' : 'false');
    var len = barLen(s || {});
    loopBtn.textContent = lp && len ? loopLabel(lp, len) : 'Loop';
    var why = braceState();
    braceBtn.disabled = !braceArmed && !!why;
    if (braceArmed && why && braceFrom === null) setArmed(false);
    var draw = known && !(s && syncReason(s)) && lp.start !== null && lp.length !== null;
    var key = draw ? [lp.on, lp.start, lp.length].join(',') : '';
    if (key === loopKey) return;
    loopKey = key;
    document.body.classList.toggle('loop-on', draw && lp.on);
    document.body.classList.toggle('loop-off', draw && !lp.on);
    var end = draw ? lp.start + lp.length : 0;
    chartBars.forEach(function (b) {
      b.el.classList.toggle('loop-in', draw && b.beat < end - 1e-6 &&
                            b.beat + chartBarLen > lp.start + 1e-6);
    });
  }

  function fitBody() {  // keep the last chart row clear of the strip; the drawer ends at it
    document.body.style.paddingBottom = (panel.offsetHeight + 16) + 'px';
    drawer.style.bottom = panel.offsetHeight + 'px';
  }

  // -- Track tree drawer (docs/track-tree-design.md §3, §4, §6, §7) ----------------------
  // The tree comes from each track's `group` (its parent's index, or null), never from
  // is_grouped. Expand/collapse is the page's own state, keyed by name path; Live's fold
  // state is neither read nor written. Hide (§5) is a flag on a node, keyed by name path in
  // the same store; a node is drawn only if neither it nor an ancestor is hidden (§4.3).
  // One store per room (songml#49): the studio set's tracks differ from the mixroom's.
  // The mixroom keeps the key it had before the target switch, so its hide state stays.
  function treeKey() {
    return room === 'mixroom' ? 'songml.mix.tree.v1' : 'songml.mix.tree.' + room + '.v1';
  }
  var NO_STORAGE = 'hide not saved: browser storage unavailable';
  var store = { hidden: [], collapsed: [] };  // name paths, format v1 (§5.3)
  var collapsed = {};       // pathKey -> true, from store.collapsed
  var hiddenKeys = {};      // pathKey -> true, from store.hidden
  var storeProblem = '';    // the footer's text when the store can't be read or written
  var storeLocked = false;  // the saved value is unreadable: never overwrite it ourselves
  var nodes = [];           // tree nodes in Live order: {t, parent, depth, path, leaves, ...}
  var manage = false;       // hide's manage mode (§5.1); never persisted, loads start normal
  var confirmTimer = 0;     // Show all's confirming tap is armed while this runs
  var EYE_OFF = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" ' +
    'stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M2 12s3.5-7 10-7 ' +
    '10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>' +
    '<line x1="3" y1="21" x2="21" y2="3"/></svg>';

  function pathKey(p) { return JSON.stringify(p); }

  function validPaths(v) {
    return Array.isArray(v) && v.every(function (p) {
      return Array.isArray(p) && p.length > 0 &&
        p.every(function (n) { return typeof n === 'string'; });
    });
  }

  function loadStore() {  // at load, and when another tab changes the store
    var raw;
    try {
      localStorage.removeItem('songml.mix.expanded');  // the retired tray's key (§6.2)
      raw = localStorage.getItem(treeKey());
    } catch (e) {
      storeProblem = NO_STORAGE;
      return;  // collapse still works for this page's lifetime
    }
    storeProblem = '';
    storeLocked = false;
    var v = null;
    if (raw !== null) {
      try { v = JSON.parse(raw); } catch (e) { v = null; }
      if (!v || typeof v !== 'object' || Array.isArray(v) ||
          !validPaths(v.hidden) || !validPaths(v.collapsed)) {
        // Loud, and left as it is: not read as empty, not overwritten. Show all (confirmed)
        // is the one way to replace it (§5.3).
        storeProblem = 'saved hide list unreadable';
        storeLocked = true;
        return;
      }
    }
    store = v ? { hidden: v.hidden, collapsed: v.collapsed } : { hidden: [], collapsed: [] };
    collapsed = keySet(store.collapsed);
    hiddenKeys = keySet(store.hidden);
  }

  function keySet(paths) {
    var m = {};
    paths.forEach(function (p) { m[pathKey(p)] = true; });
    return m;
  }

  function saveStore() {
    if (storeLocked) return;
    try {
      localStorage.setItem(treeKey(), JSON.stringify(store));
      storeProblem = '';
    } catch (e) {
      storeProblem = NO_STORAGE;
    }
  }

  function hiddenByHide() {  // nodes of this set that hide keeps out of the normal tree
    return nodes.filter(function (n) { return n.selfHidden || n.ancHidden; });
  }

  // The footer (§3.2, §5.2): a store problem, and `9 hidden · 1 of them muted` with the
  // muted part amber, since a hidden muted track is easy to forget. Muted counts every
  // hidden node, group tracks too: a hidden muted group silences its whole subtree.
  function drawFoot(mute) {
    var prob = $('mix-dprob'), cnt = $('mix-dcount');
    prob.textContent = storeProblem;
    prob.hidden = !storeProblem;
    var hid = hiddenByHide();
    var k = hid.filter(function (n) { return mute[n.t.index]; }).length;
    cnt.textContent = '';
    if (hid.length) {
      cnt.appendChild(document.createTextNode(hid.length + ' hidden'));
      if (k) {
        var m = document.createElement('span');
        m.className = 'mix-hmuted';
        m.textContent = ' \\u00b7 ' + k + ' of them muted';
        cnt.appendChild(m);
      }
    }
    cnt.hidden = !hid.length;
    showAllBtn.disabled = !hid.length && !storeLocked;
    dfoot.hidden = !storeProblem && !hid.length;
  }

  function trackColor(t) { return '#' + ('000000' + t.color.toString(16)).slice(-6); }

  function treeMessage(text) {
    var m = document.createElement('div');
    m.className = 'mix-empty';
    m.textContent = text;
    tree.appendChild(m);
  }

  function buildTree(tracks) {  // on a tracks_rev change; keeps the drawer's scroll (§7)
    var scroll = tree.scrollTop;
    tree.textContent = '';
    nodes = [];
    if (!tracks.length) { treeMessage('No tracks in the ' + room + ' set.'); return; }
    var byIndex = {};
    for (var i = 0; i < tracks.length; i++) {
      var t = tracks[i], parent = null;
      if (t.group === undefined) {
        nodes = [];
        tree.textContent = '';
        treeMessage('Mix state has no group field: the server is older than this page.');
        return;
      }
      if (t.group !== null) {
        parent = byIndex[t.group];
        if (!parent || !parent.t.foldable) {  // the mix layer validates this; never guess
          nodes = [];
          tree.textContent = '';
          treeMessage('Track "' + t.name + '" names group ' + t.group +
                      ', which isn\\u2019t an earlier group track: tree not drawn.');
          return;
        }
      }
      var node = { t: t, parent: parent, depth: parent ? parent.depth + 1 : 0,
                   path: (parent ? parent.path : []).concat([t.name]), leaves: [] };
      node.key = pathKey(node.path);
      if (!t.foldable) for (var a = parent; a; a = a.parent) a.leaves.push(node);
      byIndex[t.index] = node;
      nodes.push(node);
      tree.appendChild(makeRow(node));
    }
    applyView();
    tree.scrollTop = scroll;
  }

  function makeRow(node) {
    var t = node.t;
    var row = document.createElement('div');
    row.className = 'mix-row' + (t.foldable ? ' group' : '');
    row.style.marginLeft = (node.depth * 24) + 'px';
    row.style.setProperty('--track-color', trackColor(t));
    if (t.foldable) {
      var chev = document.createElement('button');
      chev.type = 'button';
      chev.className = 'mix-chev';
      chev.addEventListener('click', function () { toggleCollapse(node); });
      row.appendChild(chev);
      node.chev = chev;
    }
    var b = document.createElement('button');
    b.type = 'button';
    b.className = 'mix-name';
    b.dataset.index = String(t.index);
    b.dataset.name = t.name;
    node.eye = document.createElement('span');
    node.eye.className = 'mix-eye';
    node.eye.innerHTML = EYE_OFF;
    node.eye.hidden = true;
    b.appendChild(node.eye);
    var label = document.createElement('span');
    label.className = 'mix-label';
    label.textContent = t.name;  // the full name, wrapped: never clamped (§3.2)
    b.appendChild(label);
    if (t.foldable) {
      node.count = document.createElement('span');
      node.count.className = 'mix-count';
      b.appendChild(node.count);
    }
    node.why = document.createElement('span');
    node.why.className = 'mix-why';
    node.why.textContent = 'silenced by group';
    node.why.hidden = true;
    b.appendChild(node.why);
    node.hwhy = document.createElement('span');
    node.hwhy.className = 'mix-why mix-hwhy';
    node.hwhy.textContent = 'hidden with its group';
    node.hwhy.hidden = true;
    b.appendChild(node.hwhy);
    // In manage mode a row tap toggles hide and never mutes (§5.1).
    b.addEventListener('click', function () { if (manage) toggleHidden(node); else onMute(node); });
    row.appendChild(b);
    node.row = row;
    node.btn = b;
    return row;
  }

  function folded(node) {  // under a collapsed ancestor
    for (var a = node.parent; a; a = a.parent) if (collapsed[a.key]) return true;
    return false;
  }

  // Collapse and hide, from the page's state. Outside manage mode a hidden node isn't drawn
  // at all; in it, every node is drawn in place with its hide look (§5.1).
  function applyView() {
    nodes.forEach(function (n) {
      n.selfHidden = !!hiddenKeys[n.key];
      n.ancHidden = false;
      for (var a = n.parent; a; a = a.parent) if (hiddenKeys[a.key]) n.ancHidden = true;
      var hideLook = manage && (n.selfHidden || n.ancHidden);
      n.row.hidden = folded(n) || (!manage && (n.selfHidden || n.ancHidden));
      n.row.classList.toggle('hid', manage && n.selfHidden);
      n.row.classList.toggle('hid-anc', manage && n.ancHidden && !n.selfHidden);
      n.eye.hidden = !(manage && n.selfHidden);
      n.hwhy.hidden = !(hideLook && !n.selfHidden);
      if (!n.chev) return;
      var open = !collapsed[n.key];
      n.chev.textContent = open ? '\\u25be' : '\\u25b8';
      n.chev.setAttribute('aria-expanded', open ? 'true' : 'false');
      n.chev.setAttribute('aria-label', (open ? 'Collapse ' : 'Expand ') + n.t.name);
    });
    drawMutes();
  }

  function togglePath(map, list, node) {  // flips node's path in a store list; the new list
    if (map[node.key]) {
      delete map[node.key];
      return list.filter(function (p) { return pathKey(p) !== node.key; });
    }
    map[node.key] = true;
    return list.concat([node.path]);
  }

  function toggleCollapse(node) {
    store.collapsed = togglePath(collapsed, store.collapsed, node);
    saveStore();
    applyView();
  }

  // Hide touches only this node's own flag: its subtree follows it, and the children's own
  // flags stay as they were (§4.3). Hide never acts on the mix (§5.2).
  function toggleHidden(node) {
    if (node.ancHidden && !node.selfHidden) return;  // not tappable: un-hide the group
    disarmShowAll();
    store.hidden = togglePath(hiddenKeys, store.hidden, node);
    saveStore();
    applyView();
  }

  function setManage(on) {
    manage = on;
    drawer.classList.toggle('manage', on);
    dtitle.textContent = on ? 'Hiding \\u2014 tap to hide or show' : treeTitle();
    hideBtn.textContent = on ? 'Done' : 'Hide\\u2026';
    hideBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
    showAllBtn.hidden = !on;
    disarmShowAll();
    applyView();
  }

  function disarmShowAll() {
    clearTimeout(confirmTimer);
    confirmTimer = 0;
    showAllBtn.classList.remove('confirm');
    showAllBtn.textContent = 'Show all';
  }

  // Show all (§5.1, §5.3): one confirming tap, then clears the hidden flag of every node in
  // this set. Other sets' paths stay. With an unreadable saved value it is the invited
  // reset: the confirmed tap writes a fresh v1 value over it.
  function onShowAll() {
    var n = hiddenByHide().length;
    if (!confirmTimer) {
      if (!n && !storeLocked) return;
      showAllBtn.classList.add('confirm');
      showAllBtn.textContent = n ? 'Show all ' + n + '?' : 'Show all: replace the saved list?';
      confirmTimer = setTimeout(disarmShowAll, 5000);
      return;
    }
    disarmShowAll();
    var here = {};
    nodes.forEach(function (x) { here[x.key] = true; });
    store.hidden = store.hidden.filter(function (p) { return !here[pathKey(p)]; });
    hiddenKeys = keySet(store.hidden);
    storeLocked = false;
    storeProblem = '';
    saveStore();
    applyView();
  }

  function drawMutes() {  // mute look, silenced-by-group, counts and footer, from state
    var s = state, up = !!s && s.live === 'ok', mute = {};
    if (s) s.tracks.forEach(function (t) { mute[t.index] = t.mute; });
    nodes.forEach(function (n) {
      var muted = !!mute[n.t.index], silenced = false;
      for (var a = n.parent; a && !muted; a = a.parent) if (mute[a.t.index]) silenced = true;
      // A hidden muted track keeps its muted look in manage mode (§5.2).
      n.row.classList.toggle('muted', muted);
      n.row.classList.toggle('silenced', silenced);
      n.why.hidden = !silenced;
      if (manage) {  // the row is a hide toggle: it doesn't need Live, only a visible flag
        n.btn.setAttribute('aria-pressed', n.selfHidden ? 'true' : 'false');
        n.btn.disabled = n.ancHidden && !n.selfHidden;
      } else {
        n.btn.setAttribute('aria-pressed', muted ? 'true' : 'false');
        n.btn.disabled = busy || !up;
      }
      if (n.count) {  // counts every leaf under it, hidden ones too (§5.2)
        var k = n.leaves.filter(function (l) { return mute[l.t.index]; }).length;
        n.count.textContent = collapsed[n.key] && n.leaves.length
          ? ' \\u00b7 ' + k + ' of ' + n.leaves.length + ' muted' : '';
      }
    });
    drawFoot(mute);
  }

  // Auto-hide (§6.2): Play, a tap outside, x, the toggle, Esc, the edit overlay opening,
  // the tab going hidden. No idle timer: the drawer stays open until one of those.
  var swallowClick = false;  // the chart tap that closed the drawer: it does nothing else

  function setDrawer(on) {
    if (on === drawerOpen) return;
    drawerOpen = on;
    drawer.classList.toggle('open', on);
    toggleBtn.classList.toggle('lit', on);
    toggleBtn.setAttribute('aria-expanded', on ? 'true' : 'false');
    if (!on && manage) setManage(false);  // closing leaves manage mode (§5.1)
    if (on) tree.scrollTop = 0;
    schedule(0);  // 4 Hz while the drawer is open
  }

  // Window capture runs before the page's own handlers (tap a bar, the brace drag).
  window.addEventListener('pointerdown', function (e) {
    swallowClick = false;
    if (!drawerOpen) return;
    var t = e.target && e.target.nodeType === 1 ? e.target : null;
    if (t && (drawer.contains(t) || toggleBtn.contains(t))) return;
    setDrawer(false);
    if (t && panel.contains(t)) return;  // the strip: a control still does its job
    swallowClick = true;  // the chart: close only, no locate, no brace (§3.3)
    e.stopPropagation();
  }, true);
  window.addEventListener('click', function (e) {
    if (!swallowClick) return;
    swallowClick = false;
    e.stopPropagation();
    e.preventDefault();
  }, true);
  window.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && drawerOpen) setDrawer(false);
  });
  new MutationObserver(function () {
    if (drawerOpen && editOpen()) setDrawer(false);
  }).observe(document.body, { childList: true });
  window.addEventListener('storage', function (e) {
    if (e.key !== treeKey() && e.key !== null) return;
    loadStore();
    applyView();
  });
  toggleBtn.addEventListener('click', function () { setDrawer(!drawerOpen); });
  dcloseBtn.addEventListener('click', function () { setDrawer(false); });
  hideBtn.addEventListener('click', function () { setManage(!manage); });
  showAllBtn.addEventListener('click', onShowAll);

  // -- Bar notes (songml#43) ------------------------------------------------------------
  // A right-click on a bar opens the page's own bar menu; Notes opens the editor pane.
  // Notes are a mouse-and-keyboard activity: no touch gesture opens the menu (Les, #47).
  // Notes live in one localStorage store for every song: per song path, then per chart
  // bar number. A bar with a note gets an indicator after its number and time; hovering it
  // shows the note, a tap or click opens the editor. Renaming a song orphans its notes,
  // and editing a chart so bars shift leaves notes on their old bar numbers (accepted, as
  // with the tree's hide store). Notes need neither Live nor bar sync.
  var KEY_NOTES = 'songml.notes.v1';
  var NOTES_NO_STORAGE = 'bar notes unavailable: browser storage unavailable';
  var NOTES_UNREADABLE = 'saved bar notes unreadable: not shown, not saved';
  var notesStore = { songs: {} };  // format v1: {songs: {songPath: {bar: text}}}
  var notesProblem = '';     // why notes can't be used, shown in the menu and the strip
  var notesLocked = false;   // the saved value is unreadable: never overwrite it ourselves
  var noteBars = Array.prototype.map.call(
    document.querySelectorAll('.song .bar-num[data-bar]'), function (el) {
      return { bar: el.dataset.bar, el: el, strip: el.closest('.strip'), ind: null };
    });
  var menuPress = false;     // this chart press closed the bar menu: no tap-a-bar
  var menuBar = null;        // the bar number the menu is for
  var noteBar = null;        // the bar number the editor is for, while it's open
  var noteOpened = '';       // the note's text when the editor opened

  function validNotes(v) {
    if (!v || typeof v !== 'object' || Array.isArray(v)) return false;
    var songs = v.songs;
    if (!songs || typeof songs !== 'object' || Array.isArray(songs)) return false;
    return Object.keys(songs).every(function (k) {
      var bars = songs[k];
      if (!bars || typeof bars !== 'object' || Array.isArray(bars)) return false;
      return Object.keys(bars).every(function (b) {
        return /^-?[0-9]+$/.test(b) && typeof bars[b] === 'string' && bars[b].trim() !== '';
      });
    });
  }

  function loadNotes() {  // at load, before each save, and when another tab changes it
    var raw;
    try {
      raw = localStorage.getItem(KEY_NOTES);
    } catch (e) {
      notesProblem = NOTES_NO_STORAGE;
      notesStore = { songs: {} };
      return;
    }
    notesProblem = '';
    notesLocked = false;
    var v = null;
    if (raw !== null) {
      try { v = JSON.parse(raw); } catch (e) { v = null; }
      if (!validNotes(v)) {
        // Loud, and left as it is: not read as empty, not overwritten. The menu's
        // "Replace saved notes" (confirmed) is the one way to replace it.
        notesProblem = NOTES_UNREADABLE;
        notesLocked = true;
        notesStore = { songs: {} };
        return;
      }
    }
    notesStore = v || { songs: {} };
  }

  function songNotes() { return notesStore.songs[SONG_PATH] || {}; }

  function noteFor(bar) {
    var notes = songNotes();
    return Object.prototype.hasOwnProperty.call(notes, bar) ? notes[bar] : '';
  }

  function writeNotes(store) {  // '' when written, else why not
    try {
      localStorage.setItem(KEY_NOTES, JSON.stringify(store));
    } catch (e) {
      return 'note not saved: browser storage refused it (' + e.name + ')';
    }
    return '';
  }

  function drawNotes() {  // the indicators, from the store; the strip's standing message
    noteBars.forEach(function (b) {
      var text = noteFor(b.bar);
      if (!text) {
        if (b.ind) { b.ind.parentNode.removeChild(b.ind); b.ind = null; }
        return;
      }
      if (!b.ind) b.ind = makeIndicator(b);
      b.ind.setAttribute('aria-label', 'Note on bar ' + b.bar);
    });
    if (tipFor && !tipFor.ind) hideTip();
    showMsg();
    relayout();  // in case an indicator moved a bar cell
  }

  function makeIndicator(b) {
    var ind = document.createElement('span');
    ind.className = 'bar-note';
    ind.setAttribute('role', 'button');
    ind.textContent = '✎';
    b.el.appendChild(ind);
    ind.addEventListener('pointerenter', function (e) {
      if (e.pointerType === 'mouse') showTip(b);
    });
    ind.addEventListener('pointerleave', function (e) {
      if (e.pointerType === 'mouse') hideTipSoon();
    });
    ind.addEventListener('click', function (e) {
      // A brace drag's release, or the press that closed the bar menu: those handlers
      // own this click.
      if (braceArmed || braceEnded || menuPress) return;
      e.stopPropagation();  // a tap on the indicator opens the note; it doesn't locate
      hideTip();
      openNote(b.bar);
    });
    return ind;
  }

  // The tip: shown while the mouse is over the indicator or the tip itself. A short grace
  // lets the mouse cross from one to the other; leaving both hides it.
  var tip = document.createElement('div');
  tip.id = 'songml-note-tip';
  tip.setAttribute('role', 'tooltip');
  tip.hidden = true;
  document.body.appendChild(tip);
  var tipFor = null, tipTimer = 0;

  function showTip(b) {
    clearTimeout(tipTimer);
    var text = noteFor(b.bar);
    if (!text || !b.ind) { hideTip(); return; }
    tipFor = b;
    tip.textContent = text;
    tip.hidden = false;
    var r = b.ind.getBoundingClientRect();
    var w = tip.offsetWidth, h = tip.offsetHeight;
    var room = window.innerHeight - panel.offsetHeight;
    var top = r.bottom + 2 + h <= room ? r.bottom + 2 : Math.max(0, r.top - 2 - h);
    tip.style.left = Math.max(0, Math.min(r.left, window.innerWidth - w)) + 'px';
    tip.style.top = top + 'px';
  }

  function hideTipSoon() {
    clearTimeout(tipTimer);
    tipTimer = setTimeout(hideTip, 250);
  }

  function hideTip() {
    clearTimeout(tipTimer);
    tipFor = null;
    tip.hidden = true;
  }

  tip.addEventListener('pointerenter', function () { clearTimeout(tipTimer); });
  tip.addEventListener('pointerleave', hideTipSoon);
  window.addEventListener('scroll', function () {  // the indicator moved out from under it
    if (tipFor) hideTip();
  }, { passive: true });

  // The bar menu: the page's own popup (the browser's can't carry an item of ours). Built
  // as a real menu, so later items have a home.
  var menu = document.createElement('div');
  menu.id = 'songml-bar-menu';
  menu.setAttribute('role', 'menu');
  menu.hidden = true;
  menu.innerHTML = '<div class="bm-head"></div><div class="bm-prob" hidden></div>' +
    '<button type="button" role="menuitem" class="bm-notes">Notes…</button>' +
    '<button type="button" role="menuitem" class="bm-reset" hidden>' +
    'Replace saved notes…</button>';
  document.body.appendChild(menu);
  var menuHead = menu.querySelector('.bm-head'), menuProb = menu.querySelector('.bm-prob');
  var menuNotes = menu.querySelector('.bm-notes'), menuReset = menu.querySelector('.bm-reset');

  function noteBarAt(e) {  // the noteBars entry under an event: its strip, then its column
    var strip = e.target && e.target.closest ? e.target.closest('.song .strip') : null;
    if (!strip) return null;
    for (var i = 0; i < noteBars.length; i++) {
      if (noteBars[i].strip !== strip) continue;
      var r = noteBars[i].el.getBoundingClientRect();
      if (e.clientX >= r.left && e.clientX < r.right) return noteBars[i];
    }
    return null;
  }

  function openMenu(bar, x, y) {
    loadNotes();  // fresh: another tab may have fixed or broken the store
    menuBar = bar;
    menuHead.textContent = 'Bar ' + bar;
    menuProb.textContent = notesProblem;
    menuProb.hidden = !notesProblem;
    menuNotes.disabled = !!notesProblem;
    menuReset.hidden = !notesLocked;
    menu.hidden = false;
    var w = menu.offsetWidth, h = menu.offsetHeight;
    menu.style.left = Math.max(0, Math.min(x, window.innerWidth - w)) + 'px';
    menu.style.top = Math.max(0, Math.min(y, window.innerHeight - h)) + 'px';
    if (!menuNotes.disabled) menuNotes.focus({ preventScroll: true });
  }

  function closeMenu() {
    menu.hidden = true;
    menuBar = null;
  }

  // Capture phase, registered after the drawer's: a press outside an open menu closes it,
  // and a press on the chart that does so does nothing else (no locate, no brace).
  window.addEventListener('pointerdown', function (e) {
    menuPress = false;
    if (menu.hidden) return;
    var t = e.target && e.target.nodeType === 1 ? e.target : null;
    if (t && menu.contains(t)) return;
    closeMenu();
    if (t && t.closest('.song .strip') && !braceArmed) menuPress = true;
  }, true);

  document.addEventListener('contextmenu', function (e) {
    var b = noteBarAt(e);
    if (!b) return;           // off the bars: the browser's own menu, as before
    e.preventDefault();       // on a bar: never the browser's menu
    if (editOpen()) return;   // the edit overlay covers the chart
    if (braceArmed || braceFrom !== null) return;  // armed Set loop owns the sheet
    if (swallowClick) return; // this press closed the track drawer: close only (§3.3)
    hideTip();
    openMenu(b.bar, e.clientX, e.clientY);
  });

  window.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && !menu.hidden) closeMenu();
  });
  window.addEventListener('resize', closeMenu);
  window.addEventListener('wheel', function () { if (!menu.hidden) closeMenu(); },
                          { passive: true });
  menuNotes.addEventListener('click', function () {
    var bar = menuBar;
    closeMenu();
    if (bar !== null) openNote(bar);
  });
  menuReset.addEventListener('click', function () {
    closeMenu();
    if (!window.confirm('The saved bar notes for every song can’t be read. ' +
                        'Replace them with an empty store? They are lost for good.')) return;
    var why = writeNotes({ songs: {} });
    if (why) { flash(why); return; }
    loadNotes();
    drawNotes();
  });

  // The editor pane: a quarter of the screen over the chart's top. Save writes the note
  // and closes; saving an empty note clears it; Cancel discards. Space and L don't reach
  // the transport while focus is in it (panelKey).
  var pane = document.createElement('div');
  pane.id = 'songml-note-pane';
  pane.setAttribute('role', 'dialog');
  pane.hidden = true;
  pane.innerHTML = '<div class="np-bar"><span class="np-title"></span>' +
    '<span class="np-msg" role="status"></span>' +
    '<button type="button" class="np-cancel">Cancel</button>' +
    '<button type="button" class="np-save">Save</button></div>' +
    '<textarea class="np-text" aria-label="Bar note" spellcheck="true"></textarea>';
  document.body.appendChild(pane);
  var paneTitle = pane.querySelector('.np-title'), paneMsg = pane.querySelector('.np-msg');
  var paneText = pane.querySelector('.np-text');
  pane.setAttribute('aria-label', 'Bar note');

  function openNote(bar) {
    if (noteBar !== null && paneText.value !== noteOpened && String(bar) !== noteBar) {
      if (!window.confirm('Discard the unsaved note for bar ' + noteBar + '?')) return;
    }
    loadNotes();
    if (notesProblem) { closeNote(); drawNotes(); flash(notesProblem); return; }
    noteBar = String(bar);
    noteOpened = noteFor(noteBar);
    paneTitle.textContent = 'Notes · bar ' + noteBar;
    paneMsg.textContent = '';
    paneText.value = noteOpened;
    pane.hidden = false;
    paneText.focus({ preventScroll: true });
  }

  function closeNote() {
    pane.hidden = true;
    noteBar = null;
    noteOpened = '';
    paneText.value = '';
    paneMsg.textContent = '';
    if (document.activeElement === paneText) paneText.blur();
  }

  function saveNote() {
    if (noteBar === null) return;
    loadNotes();  // re-read: another tab may have saved notes since this page loaded
    if (notesProblem) { paneMsg.textContent = notesProblem; drawNotes(); return; }
    var text = paneText.value, songs = notesStore.songs;
    var notes = Object.assign({}, songs[SONG_PATH] || {});
    if (text.trim() === '') delete notes[noteBar]; else notes[noteBar] = text;
    var next = { songs: Object.assign({}, songs) };
    if (Object.keys(notes).length) next.songs[SONG_PATH] = notes;
    else delete next.songs[SONG_PATH];
    var why = writeNotes(next);
    if (why) { paneMsg.textContent = why; return; }  // the pane stays open: nothing lost
    notesStore = next;
    closeNote();
    drawNotes();
  }

  pane.querySelector('.np-save').addEventListener('click', saveNote);
  pane.querySelector('.np-cancel').addEventListener('click', closeNote);
  pane.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); saveNote(); }
    if (e.key !== 'Escape') return;
    if (paneText.value === noteOpened) closeNote();
    else paneMsg.textContent = 'unsaved: Save or Cancel';
  });
  window.addEventListener('storage', function (e) {
    if (e.key !== KEY_NOTES && e.key !== null) return;
    loadNotes();
    drawNotes();
  });

  function render() {
    var s = state;
    var up = !!s && s.live === 'ok';
    liveEl.classList.toggle('ok', up);
    liveEl.classList.toggle('down', !!s && !up);
    panel.classList.toggle('down', !up);  // greys the last-read position: it's stale
    liveText.textContent = !s ? 'Live \\u2026' : up ? 'Live' : 'Live not answering';
    liveEl.title = (s && s.reason) || '';
    if (s) statusMsg = up ? '' : (s.reason || room + ' Live not answering');
    showMsg();
    if (!s) {
      document.body.classList.remove('sync-tap');
      [playBtn, stopBtn, homeBtn, prevBtn, nextBtn].forEach(function (b) { b.disabled = true; });
      drawMutes();  // greys the rows; the tree stays, built from the last state read (§7)
      drawLoop(null);
      drawArm(null);
      syncUpdated();
      return;
    }
    posEl.textContent = posText(s);
    var sig = s.signature && s.signature[0] ? s.signature[0] + '/' + s.signature[1] : '';
    metaEl.textContent = (s.tempo !== null ? Math.round(s.tempo * 10) / 10 + ' BPM ' : '') + sig;
    var stopped = up && s.playing === false, playing = up && s.playing === true;
    playBtn.disabled = busy || !stopped;
    stopBtn.disabled = busy || !playing;
    // The position buttons locate stopped or playing, as a tap does (#41).
    var bar = curBar(s), known = stopped || playing;
    homeBtn.disabled = busy || !known;
    prevBtn.disabled = busy || !known || bar === null || s.beat <= 0;
    nextBtn.disabled = busy || !known || bar === null;
    if (s.tracks_rev !== renderedRev) {
      buildTree(s.tracks);
      renderedRev = s.tracks_rev;
    }
    document.body.classList.toggle('sync-tap', tapState() === '');
    drawMutes();
    drawLoop(s);
    drawArm(up ? s : null);
    syncUpdated();
  }

  function treeTitle() { return 'Tracks \\u00b7 ' + ROOM_LABEL[room]; }

  // The target, named next to Tracks (#51): a list box when the server offers two rooms,
  // the room's name as static text when it offers one. Built once; drawRoom() keeps it
  // showing the current room.
  var roomSel = null;
  if (ROOMS.length < 2) {
    var roomName = document.createElement('span');
    roomName.className = 'mix-room-name';
    roomEl.appendChild(roomName);
  } else {
    roomSel = document.createElement('select');
    roomSel.setAttribute('aria-label', 'Target room');
    ROOMS.forEach(function (r) {
      var o = document.createElement('option');
      o.value = r;
      o.textContent = ROOM_LABEL[r];
      roomSel.appendChild(o);
    });
    roomSel.addEventListener('change', function () {
      var r = roomSel.value;
      // Hand focus back to the page: a focused select would swallow Space and L.
      roomSel.blur();
      setRoom(r);
    });
    roomEl.appendChild(roomSel);
  }

  function drawRoom() {
    panel.classList.toggle('room-studio', room === 'studio');
    if (roomSel) roomSel.value = room;
    else roomName.textContent = ROOM_LABEL[room];
    if (!manage) dtitle.textContent = treeTitle();
  }

  function setRoom(r) {  // exclusive: the panel drives exactly one room (Bert's default 1)
    if (r === room) return;
    if (busy) {  // the select already shows r: put it back on the room still targeted
      drawRoom();
      flash('wait for the command to finish before switching room');
      return;
    }
    room = r;
    roomNote = '';
    try { localStorage.setItem(KEY_ROOM, r); } catch (e) {
      roomNote = 'target not saved: browser storage unavailable';
    }
    // Nothing read from the other room carries over: no state, no playhead, no tree.
    roomGen++;
    if (braceArmed) setArmed(false);
    disarmShowAll();
    state = null;
    anchor = null;
    renderedRev = null;
    nodes = [];
    tree.textContent = '';
    loadStore();
    treeMessage('Reading tracks from Live\\u2026');
    statusMsg = '';
    drawRoom();
    render();
    schedule(0);
  }

  function schedule(delay) {
    clearTimeout(pollTimer);
    if (document.hidden) return;  // resumes on visibilitychange
    pollTimer = setTimeout(poll, delay);
  }

  async function poll() {
    if (polling) return;
    if (editOpen()) {  // the editor covers the chart: nothing to show (§3.3)
      syncUpdated();   // hides the box
      schedule(1000);
      return;
    }
    polling = true;
    // A poll that overlaps a command may catch the Play burst's position flick
    // (transport design §1): the panel shows it, the playhead doesn't (§3.1).
    var gen = cmdGen, startedBusy = busy, rgen = roomGen;
    try {
      var resp = await fetch('/api/mix/state?token=' + encodeURIComponent(WRITE_TOKEN) +
                             '&room=' + encodeURIComponent(room), { cache: 'no-store' });
      var data = await resp.json();
      var arrived = performance.now();
      if (rgen !== roomGen) {
        // The target switched while this read was out: it is the other room's state.
      } else if (resp.ok && data.ok) {
        state = data.state;
        if (!startedBusy && gen === cmdGen) adopt(state, arrived);
      } else {
        state = null;
        anchor = null;
        statusMsg = 'Mix state failed: ' + (data.error || ('HTTP ' + resp.status));
      }
    } catch (e) {
      if (rgen === roomGen) {
        state = null;
        anchor = null;
        statusMsg = 'songml-serve not answering';
      }
    } finally {
      polling = false;
    }
    render();
    // 4 Hz while the drawer is open or Live plays (the playhead needs it), else 1 Hz.
    schedule(drawerOpen || (state && state.playing === true) ? 250 : 1000);
  }

  async function command(name, body, btn) {  // resolves to the reply, or null
    if (busy) return null;
    var data = null;
    busy = true;
    cmdGen++;
    if (btn) btn.classList.add('busy');
    drawRoom();
    render();
    var payload = Object.assign({ token: WRITE_TOKEN, room: room }, body || {});
    try {
      var resp = await fetch('/api/mix/' + name, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      data = await resp.json();
      if (data.state) {  // the re-read state, whatever the outcome
        state = data.state;
        adopt(state, performance.now());
      }
      if (!data.ok) flash(data.error || ('HTTP ' + resp.status));
    } catch (e) {
      flash(name + ' failed: ' + e);
    } finally {
      busy = false;
      cmdGen++;
      if (btn) btn.classList.remove('busy');
    }
    drawRoom();
    render();
    schedule(0);  // pick up the 4 Hz rate at once after Play
    return data;
  }

  async function panelLocate(beat, btn) {
    // §5.3: Les's own locate may move the stopped playhead off-screen; bring its row
    // back. The box re-placed from the re-read state does it (autoScroll's wantPlace).
    wantPlace = true;
    await command('locate', { beat: beat }, btn);
    wantPlace = false;
  }

  function beatNow() {  // Live's position now: dead-reckoned from the anchor while playing
    return anchor && anchor.playing ? estimate(performance.now()) : state.beat;
  }

  function locateBar(bar, btn) {  // bar is a 1-based Live bar
    var len = barLen(state);
    if (len === null) return;
    return panelLocate(Math.max(0, (bar - 1) * len), btn);
  }

  function onMute(node) {  // a group row mutes the group track itself (tree design §4.2)
    var muted = node.row.classList.contains('muted');
    command('mute', { index: node.t.index, name: node.t.name, mute: !muted }, node.btn);
  }

  // Buttons act on click, which fires only when the press is released inside the
  // target: a finger sliding off cancels (§4.1).
  async function onPlay() {
    setPaused(false);  // Play resumes follow (§4.2)
    setDrawer(false);  // Les has set his mutes (tree design §6.2); Stop leaves it open
    var s = state, from = s && s.record_mode === true && s.playing === false ? s.beat : null;
    var data = await command('play', null, playBtn);
    // Armed Play (#55) sends no locate, since one would end the take, so Live records from
    // its own resume point. When that isn't the bar Les chose, say where, in bars, and
    // leave it up longer than a routine failure: he is playing by now.
    var t = data && data.state;
    if (from === null || !data || data.status !== 'unconfirmed' || !t) return;
    if (t.playing !== true || t.record_mode !== true || t.beat === null) return;
    var len = barLen(t);
    if (len === null) return;
    flash('Recording from Live bar ' + (Math.floor(t.beat / len) + 1) + ', not bar ' +
          (Math.floor(from / len) + 1) + ' (Live starts where it last stopped): ' +
          'a locate now would end the take', 8000);
  }
  function onStop() { command('stop', null, stopBtn); }
  playBtn.addEventListener('click', onPlay);
  stopBtn.addEventListener('click', onStop);

  // Spacebar toggles Play/Stop, as in Live (#28), through the buttons' own handlers: same
  // busy outline, same re-read, same flash when Live doesn't confirm. It never scrolls the
  // page. Typing keeps its spaces: with the edit overlay open, or focus in a field.
  function panelKey(e, key) {  // a bare key press meant for the panel, not for typing
    if (e.key !== key || e.altKey || e.ctrlKey || e.metaKey || e.isComposing) return false;
    if (editOpen()) return false;
    var t = e.target && e.target.nodeType === 1 ? e.target : null;
    if (t && t.closest('#songml-note-pane')) return false;  // the bar-note editor: typing
    return !(t && (t.isContentEditable || t.closest('input, textarea, select')));
  }
  function spaceIsTransport(e) { return panelKey(e, ' '); }
  function onSpace() {
    if (busy) return;  // a command is in flight: its busy outline is showing
    var s = state, up = !!s && s.live === 'ok';
    if (up && s.playing === true) onStop();
    else if (up && s.playing === false) onPlay();
    else flash('Space: transport not available (' + (statusMsg || 'Live state unknown') + ')');
  }
  // Capture phase, so it runs before anything on the page. preventDefault on keydown stops
  // the scroll; on keyup too, because a focused button fires its click on Space's keyup:
  // without it, Space on a focused Play would toggle twice.
  window.addEventListener('keydown', function (e) {
    if (!spaceIsTransport(e)) return;
    e.preventDefault();
    if (e.repeat) return;  // a held space doesn't strobe play/stop
    onSpace();
  }, true);
  window.addEventListener('keyup', function (e) {
    if (spaceIsTransport(e)) e.preventDefault();
  }, true);
  // L arms or disarms the brace drag, as tapping Set loop does (#37): the button's own
  // click, so a disabled button ignores L too. Same typing guards as Space; l or L.
  window.addEventListener('keydown', function (e) {
    if (!panelKey(e, 'l') && !panelKey(e, 'L')) return;
    e.preventDefault();
    if (e.repeat) return;  // a held L doesn't strobe arm/disarm
    braceBtn.click();
  }, true);
  homeBtn.addEventListener('click', function () { panelLocate(0, homeBtn); });
  prevBtn.addEventListener('click', function () {
    // From mid-bar, back to this bar's start; from a bar start, the previous bar. While
    // playing the position has moved on before a press lands, so "a bar start" is its
    // first beat: repeated presses keep stepping back (#41).
    var len = barLen(state), beat = beatNow();
    if (len === null) return;
    var bar = Math.floor(beat / len + 1e-6) + 1;
    var grace = state.playing === true ? 1 : 1e-3;
    var atStart = Math.abs(beat - (bar - 1) * len) < grace;
    locateBar(Math.max(1, atStart ? bar - 1 : bar), prevBtn);
  });
  nextBtn.addEventListener('click', function () {
    var len = barLen(state);
    if (len === null) return;
    locateBar(Math.floor(beatNow() / len + 1e-6) + 2, nextBtn);
  });
  document.addEventListener('visibilitychange', function () {
    if (document.hidden) { setDrawer(false); clearTimeout(pollTimer); } else schedule(0);
  });
  window.addEventListener('resize', function () { fitBody(); relayout(); });
  // The strip wraps to more lines as its texts change (loop label, messages): the drawer's
  // bottom and the body's padding follow it.
  new ResizeObserver(fitBody).observe(panel.querySelector('.mix-strip'));

  loadNotes();
  drawNotes();
  loadStore();
  treeMessage('Reading tracks from Live\u2026');
  drawRoom();
  fitBody();
  render();
  schedule(0);
})();
"""

_MIX_HTML = """<div id="songml-mix" role="region" aria-label="Live transport">
<div class="mix-strip">
<button type="button" class="mix-play" aria-label="Play" disabled>&#9654;</button>
<button type="button" class="mix-stop" aria-label="Stop" disabled>&#9632;</button>
<label class="mix-arm off"><input type="checkbox" disabled> Record arm</label>
<span class="mix-posctl">
<button type="button" class="mix-home" disabled>|&#9664; 1.1</button>
<button type="button" class="mix-prev" disabled>&#9664; bar</button>
<button type="button" class="mix-next" disabled>bar &#9654;</button>
</span>
<span class="mix-pos">bar &ndash;</span>
<button type="button" class="mix-follow" aria-label="Follow the playhead" disabled>Follow</button>
<button type="button" class="mix-loop" aria-pressed="false" disabled>Loop</button>
<button type="button" class="mix-brace" aria-pressed="false" disabled>Set loop</button>
<span class="mix-meta"></span>
<span class="mix-live"><span class="mix-dot"></span><span class="mix-live-text">Live &hellip;</span></span>
<span class="mix-msg" role="status"></span>
<span class="mix-right"><span class="mix-room"></span>
<button type="button" class="mix-toggle" aria-expanded="false" aria-label="Tracks">&#9776; Tracks</button></span>
</div>
<div class="mix-drawer" role="dialog" aria-label="Tracks">
<div class="mix-dhead"><span class="mix-dtitle">Tracks</span>
<button type="button" class="mix-showall" hidden>Show all</button>
<button type="button" class="mix-hide" aria-pressed="false">Hide&hellip;</button>
<button type="button" class="mix-dclose" aria-label="Close tracks">&times;</button></div>
<div class="mix-tree"></div>
<div class="mix-dfoot" hidden><div class="mix-dprob"></div><div class="mix-dcount"></div></div>
</div>
</div>
"""


def to_html_string(
    doc: Document,
    bars_per_row: int = 8,
    back_url: str | None = None,
    midi_url: str | None = None,
    editable: bool = False,
    write_token: str | None = None,
    song_path: str | None = None,
    mixroom: bool = False,
    rooms: list[str] | None = None,
) -> str:
    title = _prop(doc, "Title", "Untitled")
    key = _prop(doc, "Key", "")
    tempo = _prop(doc, "Tempo", "")
    time_sig = _prop(doc, "Time", "4/4")
    beats_per_bar = int(time_sig.split("/")[0])
    cols_per_bar = beats_per_bar * 2  # half-beat column resolution
    max_cols = bars_per_row * cols_per_bar  # fixed grid width so all bars are equal-width

    sections = [item for item in doc.items if isinstance(item, Section)]

    rows: list[list[RowSegment]] = []
    open_row: list[RowSegment] | None = None
    open_row_cols = 0

    for color_idx, section in enumerate(sections):
        color = SECTION_COLORS[color_idx % len(SECTION_COLORS)]
        bars = section.bars
        needed_cols = len(bars) * cols_per_bar

        # A "same-row" section packs into whatever space is left on the previous
        # row if (and only if) it fits there whole. Otherwise it falls back to
        # starting its own row(s), same as an unmarked section.
        if section.same_row and open_row is not None and open_row_cols + needed_cols <= max_cols:
            open_row.append(RowSegment(section, bars, color, True))
            open_row_cols += needed_cols
            continue

        if open_row is not None:
            rows.append(open_row)
            open_row = None
            open_row_cols = 0

        chunk_starts = range(0, len(bars), bars_per_row)
        last_chunk_start = ((len(bars) - 1) // bars_per_row) * bars_per_row
        for row_start in chunk_starts:
            row_bars = bars[row_start : row_start + bars_per_row]
            segment = RowSegment(section, row_bars, color, row_start == 0)
            if row_start == last_chunk_start:
                open_row = [segment]
                open_row_cols = len(row_bars) * cols_per_bar
            else:
                rows.append([segment])

    if open_row is not None:
        rows.append(open_row)

    can_edit = bool(editable and write_token and song_path)
    # The mixroom panel needs the write token too: every /api/mix/* call is gated.
    show_mix = can_edit and mixroom
    sync = sync_info(doc) if show_mix else None
    strips = [_render_row(row, cols_per_bar, max_cols, beats_per_bar, tempo, sync) for row in rows]

    meta_parts = [
        p
        for p in [
            f"Key: {key}" if key else "",
            f"Tempo: {tempo}" if tempo else "",
            f"Time: {time_sig}",
        ]
        if p
    ]

    t = _html.escape(title)
    back_html = (
        f'<a class="back-link" href="{_html.escape(back_url)}">&larr; Library</a>'
        if back_url
        else ""
    )
    midi_btn = (
        f'<a class="midi-btn" href="{_html.escape(midi_url)}">&#9654; Download MIDI</a>'
        if midi_url
        else ""
    )
    edit_btn = (
        '<button type="button" class="edit-btn" id="songml-edit-btn">\u270e Edit</button>'
        if can_edit
        else ""
    )
    edit_css = _EDIT_CSS if can_edit else ""
    edit_script = (
        "<script>\n"
        + _EDIT_JS.replace("__REL_PATH__", _json.dumps(song_path)).replace(
            "__WRITE_TOKEN__", _json.dumps(write_token)
        )
        + "\n</script>"
        if can_edit
        else ""
    )
    mix_css = _MIX_CSS if show_mix else ""
    mix_html = (
        _MIX_HTML
        + f'<script type="application/json" id="songml-sync">{_sync_json(sync)}</script>\n'
        if show_mix and sync is not None
        else ""
    )
    mix_script = (
        "<script>\n"
        + _MIX_JS.replace("__WRITE_TOKEN__", _json.dumps(write_token))
        .replace("__SONG_PATH__", _json.dumps(song_path).replace("</", "<\\/"))
        .replace("__MIX_ROOMS__", _json.dumps(rooms or ["mixroom"]))
        + "\n</script>"
        if show_mix
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{t}</title>
<style>{_CSS}{edit_css}{mix_css}</style>
</head>
<body>
<div class="song">
{back_html}
<div class="title-row"><h1>{t}</h1>{midi_btn}{edit_btn}</div>
<div class="meta">{" &bull; ".join(meta_parts)}</div>
{"".join(strips)}
</div>
{mix_html}{edit_script}{mix_script}</body>
</html>"""


def _render_row(
    segments: list[RowSegment],
    cols_per_bar: int,
    max_cols: int,
    beats_per_bar: int,
    tempo: str,
    sync: SyncInfo | None = None,
) -> str:
    gs = f"grid-template-columns:repeat({max_cols},1fr)"
    parts: list[str] = []

    offsets: list[int] = []
    col = 0
    for seg in segments:
        offsets.append(col)
        col += len(seg.bars) * cols_per_bar

    # Section-label row — one label per segment that starts a section, positioned
    # over that segment's own bars (so packed sections each keep their own label).
    if any(seg.show_label for seg in segments):
        cells: list[str] = []
        for seg, offset in zip(segments, offsets, strict=True):
            if not seg.show_label:
                continue
            span = len(seg.bars) * cols_per_bar
            cells.append(
                f'<div class="section-label" style="grid-column:{offset + 1}/span {span}">'
                f"{_html.escape(seg.section.name)}</div>"
            )
        parts.append(f'<div class="grid-row" style="{gs}">{"".join(cells)}</div>')

    # Bar numbers row
    cells = []
    for seg, offset in zip(segments, offsets, strict=True):
        for i, bar in enumerate(seg.bars):
            bcol = offset + i * cols_per_bar + 1
            elapsed = _format_elapsed(bar.number, beats_per_bar, tempo)
            cells.append(
                f'<div class="bar-num"{_sync_attrs(bar, seg.section, sync)}'
                f' style="grid-column:{bcol}/span {cols_per_bar}">'
                f'{bar.number} <span class="bar-elapsed">[{elapsed}]</span></div>'
            )
    parts.append(f'<div class="grid-row" style="{gs}">{"".join(cells)}</div>')

    # Chords row
    cells = []
    for seg_idx, (seg, offset) in enumerate(zip(segments, offsets, strict=True)):
        for i, bar in enumerate(seg.bars):
            bar_offset = offset + i * cols_per_bar
            is_first_bar_of_row = seg_idx == 0 and i == 0
            for j, chord in enumerate(bar.chords):
                ccol = bar_offset + int(round(chord.start_beat * 2)) + 1
                span = max(1, int(round(chord.duration_beats * 2)))
                bar_start_cls = " bar-start" if j == 0 and not is_first_bar_of_row else ""
                dense_cls = " dense" if span <= 2 else ""
                text = "" if chord.text in ("...", ".") else _html.escape(chord.text)
                tip = _html.escape(chord.text)
                cells.append(
                    f'<div class="chord{bar_start_cls}{dense_cls}" title="{tip}" style="grid-column:{ccol}/span {span}">'
                    f"{text}</div>"
                )
    parts.append(f'<div class="grid-row chords-row" style="{gs}">{"".join(cells)}</div>')

    # Lyrics row — only if any bar in this row has lyrics
    if any(bar.lyrics for seg in segments for bar in seg.bars):
        cells = []
        for seg, offset in zip(segments, offsets, strict=True):
            for i, bar in enumerate(seg.bars):
                lcol = offset + i * cols_per_bar + 1
                lyric = _html.escape(bar.lyrics or "")
                cells.append(
                    f'<div class="lyric" title="{lyric}" style="grid-column:{lcol}/span {cols_per_bar}">'
                    f"{lyric}</div>"
                )
        parts.append(f'<div class="grid-row lyrics-row" style="{gs}">{"".join(cells)}</div>')

    bg = _row_background(segments, cols_per_bar, max_cols)
    return f'<div class="strip" style="background:{bg}">{"".join(parts)}</div>\n'


def _sync_attrs(bar: Bar, section: Section, sync: SyncInfo | None) -> str:
    """data-* attributes the playhead reads off a .bar-num cell; '' without the panel."""
    if sync is None:
        return ""
    attrs = f' data-bar="{bar.number}" data-section="{_html.escape(section.name)}"'
    if sync.off is None:
        attrs += f' data-beat="{bar_beat(bar.number, sync):.10g}"'
    return attrs


def _row_background(segments: list[RowSegment], cols_per_bar: int, max_cols: int) -> str:
    """Build a hard-edged left-to-right gradient: one color band per segment,
    plus a trailing gray band for any unused space at the end of the row."""
    stops: list[str] = []
    cum_cols = 0
    for seg in segments:
        start_pct = cum_cols / max_cols * 100
        cum_cols += len(seg.bars) * cols_per_bar
        end_pct = cum_cols / max_cols * 100
        stops.append(f"{seg.color} {start_pct:.4f}%")
        stops.append(f"{seg.color} {end_pct:.4f}%")

    if cum_cols < max_cols:
        used_pct = cum_cols / max_cols * 100
        stops.append(f"#d0d0d0 {used_pct:.4f}%")

    return f"linear-gradient(to right,{','.join(stops)})"


def _format_elapsed(bar_number: int, beats_per_bar: int, tempo: str) -> str:
    """Elapsed time at the start of a bar, as M:SS. "-:--" if tempo is unknown."""
    try:
        bpm = float(tempo)
    except ValueError:
        bpm = 0.0
    if bpm <= 0:
        return "-:--"

    seconds = (bar_number - 1) * beats_per_bar * 60.0 / bpm
    total_seconds = round(seconds)
    minutes, secs = divmod(total_seconds, 60)
    return f"{minutes}:{secs:02d}"


def _props(doc: Document, name: str) -> list[str]:
    """Every value the chart gives property ``name``, in order."""
    return [item.value for item in doc.items if isinstance(item, Property) and item.name == name]


def _prop(doc: Document, name: str, default: str) -> str:
    for item in doc.items:
        if isinstance(item, Property) and item.name == name:
            return item.value
    return default
