"""LAN web server for viewing SongML files as beat-grid chord charts."""

from __future__ import annotations

import argparse
import contextlib
import errno
import html as _html
import json
import os
import secrets
import signal
import sys
import tempfile
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from .chord_voicings import DEFAULT_VOICINGS_PATH, find_local_voicings_path
from .create import render_song, sanitize_project_name
from .formatter import cleanup_songml
from .html_exporter import _CSS, to_html_string
from .midi_exporter import export_midi
from .mixroom import CommandResult, MixLayer
from .parser import ParseError, parse_songml
from .tempo_bridge import (
    StudioLink,
    StudioPortTaken,
    TempoBridge,
    parse_studio,
    reply_bind_for,
)

_INDEX_CSS = (
    _CSS
    + """
body{padding:2rem}
h1{margin-bottom:1rem}
ul{list-style:none;padding:0;margin:0}
li{margin:.4rem 0;font-size:1rem}
li button{font-size:.75rem;padding:.1rem .5rem;margin-left:.25rem;cursor:pointer}
#fm-new{padding:.3rem .9rem;font-size:.9rem;cursor:pointer}
#fm-msg{color:#b06000;font-size:.9rem}
"""
)

# Library page file management (#13): new / rename / delete. Injected only when
# editing is enabled; __WRITE_TOKEN__ is substituted with a JSON-quoted value.
_INDEX_JS = """
(function () {
  'use strict';
  var WRITE_TOKEN = __WRITE_TOKEN__;
  var msg = document.getElementById('fm-msg');

  async function post(route, body) {
    body.token = WRITE_TOKEN;
    var resp, data;
    try {
      resp = await fetch(route, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      });
      data = await resp.json();
    } catch (e) {
      msg.textContent = 'Failed: ' + e;
      return null;
    }
    if (!(resp.ok && data.ok)) {
      msg.textContent = 'Failed: ' + (data.error || ('HTTP ' + resp.status));
      return null;
    }
    return data;
  }

  function songUrl(rel) {
    return '/song/' + rel.split('/').map(encodeURIComponent).join('/');
  }

  document.getElementById('fm-new').addEventListener('click', async function () {
    var name = window.prompt('New song name:');
    if (name === null || !name.trim()) return;
    var key = window.prompt('Key (e.g. C, F#min, Bb):', 'C');
    if (key === null) return;
    var data = await post('/api/create', { name: name, key: key });
    if (data) window.location.href = songUrl(data.path) + '#edit';
  });

  document.querySelectorAll('.fm-rename').forEach(function (b) {
    b.addEventListener('click', async function () {
      var rel = b.dataset.path;
      var old = rel.split('/').pop();
      var name = window.prompt('Rename ' + rel + ' to:', old);
      if (name === null || !name.trim() || name.trim() === old) return;
      var data = await post('/api/rename', { path: rel, new_name: name });
      // Rename is library maintenance: stay here, as Delete does (#21).
      if (data) window.location.reload();
    });
  });

  document.querySelectorAll('.fm-delete').forEach(function (b) {
    b.addEventListener('click', async function () {
      var rel = b.dataset.path;
      if (!window.confirm('Delete ' + rel + '? This cannot be undone.')) return;
      var data = await post('/api/delete', { path: rel });
      if (data) window.location.reload();
    });
  });
})();
"""


_MAX_SAVE_BYTES = 1_000_000  # max POST /api/save body
_MAX_MIX_BYTES = 4096  # max POST /api/mix/* body
_MAX_FILE_OP_BYTES = 4096  # max POST /api/{create,rename,delete} body

# HTTP status for each mix command outcome (design §3.3, §4.2). Every response carries
# the re-read state, so the page shows what Live reports whatever the outcome.
_MIX_STATUS_HTTP = {"ok": 200, "refused": 409, "unconfirmed": 504, "unreachable": 502}
_MIX_COMMANDS = ("play", "stop", "locate", "mute", "loop", "brace", "record")
# The rooms a panel can target (songml#49). Every /api/mix/* call names one: the target is
# the page's, never the server's, so a panel open in each room never fights over it.
_MIX_ROOMS = ("mixroom", "studio")


class _Handler(BaseHTTPRequestHandler):
    root: Path
    display_root: str | None
    bars_per_row: int
    write_token: str | None = None
    mix: MixLayer | None = None
    # The studio target (songml#49, --studio): its layer, or why it's off when --studio
    # was given but the studio had no route at startup.
    studio: MixLayer | None = None
    studio_off: str | None = None

    def log_message(self, format, *args):  # noqa: A002
        sys.stderr.write(f"[{self.log_date_time_string()}] {format % args}\n")

    def do_GET(self):
        path = unquote(self.path).split("?")[0]
        if path == "/":
            self._serve_index()
        elif path == "/api/source":
            self._serve_source()
        elif path == "/api/mix/state":
            self._serve_mix_state()
        elif path.startswith("/song/"):
            self._serve_song(path[len("/song/") :])
        elif path.startswith("/midi/"):
            self._serve_midi(path[len("/midi/") :])
        else:
            self._send(404, "text/plain", b"Not found")

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        path = unquote(self.path).split("?")[0]
        if path == "/api/save":
            self._handle_save()
        elif path == "/api/format":
            self._handle_format()
        elif path == "/api/create":
            self._handle_create()
        elif path == "/api/rename":
            self._handle_rename()
        elif path == "/api/delete":
            self._handle_delete()
        elif path.startswith("/api/mix/") and path[len("/api/mix/") :] in _MIX_COMMANDS:
            self._handle_mix_command(path[len("/api/mix/") :])
        else:
            self._send(404, "text/plain", b"Not found")

    def _serve_index(self):
        root = self.__class__.root
        token = self.__class__.write_token
        rels = [f.relative_to(root).as_posix() for f in sorted(root.rglob("*.songml"))]
        # File management (#13) rides the editing gate: same token, same 503 without it.
        manage = bool(token)
        items = []
        for rel in rels:
            link = f'<a href="/song/{_html.escape(quote(rel))}">{_html.escape(rel)}</a>'
            if manage:
                data = _html.escape(rel, quote=True)
                link += (
                    f' <button type="button" class="fm-rename" data-path="{data}">Rename</button>'
                    f' <button type="button" class="fm-delete" data-path="{data}">Delete</button>'
                )
            items.append(f"<li>{link}</li>")
        # Where the files live, for maintenance (#21): the path the user can open
        # (--display-root, e.g. the Windows folder behind a WSL mount) or else the
        # runtime root itself. Never hardcoded, so it stays true if --root moves.
        shown_root = self.__class__.display_root or str(root.resolve())
        root_line = f'<p class="fm-root">Files: <code>{_html.escape(shown_root)}</code></p>'
        new_btn = (
            '<p><button type="button" id="fm-new">+ New song</button>'
            ' <span id="fm-msg" role="status"></span></p>'
            if manage
            else ""
        )
        script = (
            "<script>\n"
            + _INDEX_JS.replace("__WRITE_TOKEN__", json.dumps(token).replace("</", "<\\/"))
            + "\n</script>"
            if manage
            else ""
        )
        body = (
            f'<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>SongML Library</title>"
            f"<style>{_INDEX_CSS}</style></head>"
            f"<body><div class='song'><h1>SongML Library</h1>{root_line}{new_btn}"
            f"<ul>{''.join(items)}</ul></div>{script}</body></html>"
        )
        self._send(200, "text/html; charset=utf-8", body.encode())

    def _serve_song(self, rel_path: str):
        base = self.__class__.root.resolve()
        target = (base / rel_path).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            self._send(403, "text/plain", b"Access denied")
            return
        if not target.exists() or not target.is_file():
            self._send(404, "text/plain", f"Not found: {rel_path}".encode())
            return
        try:
            doc = parse_songml(target.read_text(encoding="utf-8"))
            rendered = to_html_string(
                doc,
                bars_per_row=self.__class__.bars_per_row,
                back_url="/",
                midi_url=f"/midi/{rel_path}",
                editable=bool(self.__class__.write_token),
                write_token=self.__class__.write_token,
                song_path=rel_path,
                mixroom=self.__class__.mix is not None,
                rooms=self._rooms(),
            )
            self._send(200, "text/html; charset=utf-8", rendered.encode())
        except ParseError as e:
            self._send(400, "text/plain", str(e).encode())
        except Exception as e:
            self._send(500, "text/plain", str(e).encode())

    def _serve_midi(self, rel_path: str):
        base = self.__class__.root.resolve()
        target = (base / rel_path).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            self._send(403, "text/plain", b"Access denied")
            return
        if not target.exists() or not target.is_file():
            self._send(404, "text/plain", f"Not found: {rel_path}".encode())
            return
        try:
            doc = parse_songml(target.read_text(encoding="utf-8"))
            fd, tmp_path = tempfile.mkstemp(suffix=".mid")
            os.close(fd)
            try:
                # Resolve explicitly (rather than only-if-found) since this is a
                # persistent server handling many songs: an unqualified reload
                # would leave a previous request's local table loaded.
                voicings_path = find_local_voicings_path(target) or DEFAULT_VOICINGS_PATH
                export_midi(doc, tmp_path, voicings_path)
                midi_bytes = Path(tmp_path).read_bytes()
            finally:
                os.unlink(tmp_path)
            filename = target.stem + ".mid"
            self.send_response(200)
            self.send_header("Content-Type", "audio/midi")
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Content-Length", str(len(midi_bytes)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(midi_bytes)
        except (ParseError, ValueError) as e:
            self._send(400, "text/plain", str(e).encode())
        except Exception as e:
            self._send(500, "text/plain", str(e).encode())

    def _resolve_target(self, rel_path: str) -> Path | None:
        # Resolve rel_path under the song root; return None if it escapes.
        base = self.__class__.root.resolve()
        target = (base / rel_path).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            return None
        return target

    def _check_token(self, provided: object) -> bool:
        # Gate for the editing endpoints. Sends the error response when the
        # check fails. 503 when the server has no token (editing disabled),
        # 403 on mismatch. Tokens are compared with compare_digest.
        expected = self.__class__.write_token
        if not expected:
            self._send(
                503,
                "application/json",
                b'{"ok":false,"error":"editing is not enabled on this server"}',
            )
            return False
        if not isinstance(provided, str) or not secrets.compare_digest(provided, expected):
            self._send(
                403, "application/json", b'{"ok":false,"error":"bad or missing write token"}'
            )
            return False
        return True

    def _song_target_or_error(self, rel_path: object) -> Path | None:
        # Validate rel_path for the editing endpoints: must be a .songml file
        # under the song root. Sends the error response and returns None on
        # failure.
        if not isinstance(rel_path, str) or not rel_path or not rel_path.endswith(".songml"):
            self._send(404, "application/json", b'{"ok":false,"error":"not a song path"}')
            return None
        target = self._resolve_target(rel_path)
        if target is None:
            self._send(403, "application/json", b'{"ok":false,"error":"path escapes song root"}')
            return None
        if not target.is_file():
            self._send(404, "application/json", b'{"ok":false,"error":"song not found"}')
            return None
        return target

    def _serve_source(self):
        # GET /api/source?path=<rel>&token=<token> -> {"path","content"}.
        query = parse_qs(urlparse(self.path).query)
        if not self._check_token(query.get("token", [None])[0]):
            return
        target = self._song_target_or_error(query.get("path", [None])[0])
        if target is None:
            return
        try:
            content = target.read_text(encoding="utf-8")
        except OSError:
            self._send(500, "application/json", b'{"ok":false,"error":"read failed"}')
            return
        body = json.dumps({"ok": True, "path": target.name, "content": content}).encode("utf-8")
        self._send(200, "application/json", body)

    def _read_json_payload(self, max_bytes: int) -> dict | None:
        # Read a JSON object body and check its token. Returns the payload, or
        # sends the error response and returns None.
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > max_bytes:
            self._send(413, "application/json", b'{"ok":false,"error":"body too large or empty"}')
            return None
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send(400, "application/json", b'{"ok":false,"error":"invalid JSON body"}')
            return None
        if not isinstance(payload, dict):
            self._send(400, "application/json", b'{"ok":false,"error":"invalid JSON body"}')
            return None
        if not self._check_token(payload.get("token")):
            return None
        return payload

    def _read_edit_payload(self) -> tuple[dict, str] | None:
        # Read a JSON body for the editing POST endpoints, check its token, and
        # require a string "content". Returns (payload, content), or sends the
        # error response and returns None.
        payload = self._read_json_payload(_MAX_SAVE_BYTES)
        if payload is None:
            return None
        content = payload.get("content")
        if not isinstance(content, str):
            self._send(400, "application/json", b'{"ok":false,"error":"content is required"}')
            return None
        return payload, content

    def _handle_format(self):
        # POST /api/format {"content","token"} -> {"ok","content","warnings"}.
        # Runs the songml-format cleanup (renumber bars, align, fix chord
        # casing) on the editor buffer. Never touches disk; the caller saves.
        read = self._read_edit_payload()
        if read is None:
            return
        _, content = read
        try:
            result = cleanup_songml(content)
        except ParseError as exc:
            body = json.dumps({"ok": False, "error": f"parse error: {exc}"}).encode("utf-8")
            self._send(422, "application/json", body)
            return
        body = json.dumps(
            {"ok": True, "content": result.content, "warnings": result.warnings}
        ).encode("utf-8")
        self._send(200, "application/json", body)

    def _handle_save(self):
        # POST /api/save {"path","content","token"} -> parse, atomic write.
        read = self._read_edit_payload()
        if read is None:
            return
        payload, content = read
        target = self._song_target_or_error(payload.get("path"))
        if target is None:
            return
        try:
            doc = parse_songml(content)
        except ParseError as exc:
            body = json.dumps({"ok": False, "error": f"parse error: {exc}"}).encode("utf-8")
            self._send(422, "application/json", body)
            return
        # Atomic write: temp file in the same directory, then rename over.
        try:
            fd, tmp_name = tempfile.mkstemp(
                dir=str(target.parent), prefix=".songml-save-", suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                    fh.write(content)
                os.replace(tmp_name, target)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)
                raise
        except OSError as exc:
            body = json.dumps({"ok": False, "error": f"write failed: {exc}"}).encode("utf-8")
            self._send(500, "application/json", body)
            return
        body = json.dumps({"ok": True, "path": target.name, "warnings": doc.warnings}).encode(
            "utf-8"
        )
        self._send(200, "application/json", body)

    def _rel(self, target: Path) -> str:
        return target.relative_to(self.__class__.root.resolve()).as_posix()

    def _handle_create(self):
        # POST /api/create {"name","key"?,"token"} -> {"ok","path"}. New song at the
        # song root from data/templates/basic.songml, filled and named exactly as
        # songml-create does (render_song + sanitize_project_name). Never overwrites.
        payload = self._read_json_payload(_MAX_FILE_OP_BYTES)
        if payload is None:
            return
        name = payload.get("name")
        key = payload.get("key") or "C"
        if not isinstance(name, str) or not name.strip() or not isinstance(key, str):
            self._send_json(400, {"ok": False, "error": "a song name is required"})
            return
        title = name.strip()
        if title.lower().endswith(".songml"):
            title = title[: -len(".songml")].strip() or title
        try:
            content = render_song(title, key.strip())
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        # Same file name as songml-create, minus leading dots: no hidden or ".."-ish names.
        stem = sanitize_project_name(title).lstrip(".-") or "untitled-song"
        target = self.__class__.root.resolve() / f"{stem}.songml"
        try:
            with open(target, "x", encoding="utf-8", newline="") as fh:
                fh.write(content)
        except FileExistsError:
            self._send_json(409, {"ok": False, "error": f"{target.name} already exists"})
            return
        except OSError as exc:
            self._send_json(500, {"ok": False, "error": f"create failed: {exc}"})
            return
        self._send_json(200, {"ok": True, "path": self._rel(target)})

    def _handle_rename(self):
        # POST /api/rename {"path","new_name","token"} -> {"ok","path"}. Renames
        # within the file's own directory; new_name is a bare file name (".songml"
        # appended if missing). Refuses to replace an existing file.
        payload = self._read_json_payload(_MAX_FILE_OP_BYTES)
        if payload is None:
            return
        source = self._song_target_or_error(payload.get("path"))
        if source is None:
            return
        new_name = payload.get("new_name")
        new_name = new_name.strip() if isinstance(new_name, str) else ""
        if new_name and not new_name.lower().endswith(".songml"):
            new_name += ".songml"
        stem = new_name[: -len(".songml")]
        if (
            not stem.strip()
            or new_name.startswith(".")
            or any(c in new_name for c in '/\\:<>"|?*')
            or any(ord(c) < 32 for c in new_name)
        ):
            self._send_json(
                400,
                {
                    "ok": False,
                    "error": "new name must be a plain file name "
                    '(no folders, no leading dot, none of / \\ : < > " | ? *)',
                },
            )
            return
        dest = source.parent / new_name
        if dest.name == source.name:
            self._send_json(400, {"ok": False, "error": "new name is the same as the old one"})
            return
        # A case-only rename on a case-insensitive filesystem sees dest as existing
        # but it is the same file: allow that, refuse any other existing name.
        if dest.exists() and not (
            dest.name.lower() == source.name.lower() and os.path.samefile(dest, source)
        ):
            self._send_json(409, {"ok": False, "error": f"{new_name} already exists"})
            return
        try:
            os.rename(source, dest)
        except OSError as exc:
            self._send_json(500, {"ok": False, "error": f"rename failed: {exc}"})
            return
        self._send_json(200, {"ok": True, "path": self._rel(dest)})

    def _handle_delete(self):
        # POST /api/delete {"path","token"} -> {"ok","path"}. The browser confirms first.
        payload = self._read_json_payload(_MAX_FILE_OP_BYTES)
        if payload is None:
            return
        target = self._song_target_or_error(payload.get("path"))
        if target is None:
            return
        rel = self._rel(target)
        try:
            target.unlink()
        except OSError as exc:
            self._send_json(500, {"ok": False, "error": f"delete failed: {exc}"})
            return
        self._send_json(200, {"ok": True, "path": rel})

    def _mix_or_404(self) -> MixLayer | None:
        # Without --mixroom the mix routes don't exist (design §4.4).
        mix = self.__class__.mix
        if mix is None:
            self._send(404, "text/plain", b"Not found")
        return mix

    def _rooms(self) -> list[str]:
        """The targets the panel offers: the studio whenever --studio was given, so a
        studio that's off at startup is still named, with its reason."""
        cls = self.__class__
        has_studio = cls.studio is not None or cls.studio_off is not None
        return ["mixroom", "studio"] if has_studio else ["mixroom"]

    def _room_layer(self, room: object) -> MixLayer | None:
        """The layer for a request's ``room``, or None after sending the error response.

        No default room: a call that doesn't name one is refused (a page older than the
        target switch, which must be reloaded), never sent to the mixroom on a guess.
        """
        cls = self.__class__
        if room is None:
            self._send_json(
                400, {"ok": False, "error": "no room named in the request (reload the page)"}
            )
            return None
        if room not in _MIX_ROOMS:
            self._send_json(400, {"ok": False, "error": f"unknown room {room!r}"})
            return None
        if room == "mixroom":
            return cls.mix
        if cls.studio is not None:
            return cls.studio
        if cls.studio_off is not None:
            self._send_json(503, {"ok": False, "error": f"studio target {cls.studio_off}"})
        else:
            self._send_json(
                404,
                {"ok": False, "error": "no studio target: songml-serve runs without --studio"},
            )
        return None

    def _send_json(self, code: int, obj: dict) -> None:
        self._send(code, "application/json", json.dumps(obj).encode("utf-8"))

    def _serve_mix_state(self):
        # GET /api/mix/state?token=<token> -> {"ok": true, "state": {...}}. Token-gated
        # like every /api/mix/* call: 8080 is internet-facing and the state names the
        # mix set's tracks. Counts as a watch, so it keeps the mix layer polling.
        mix = self._mix_or_404()
        if mix is None:
            return
        query = parse_qs(urlparse(self.path).query)
        if not self._check_token(query.get("token", [None])[0]):
            return
        layer = self._room_layer(query.get("room", [None])[0])
        if layer is None:
            return
        self._send_json(200, {"ok": True, "state": layer.state()})

    def _handle_mix_command(self, command: str):
        # POST /api/mix/{play,stop,locate,mute,loop,brace,record} with "token" in the
        # JSON body. -> {"ok", "status", "error", "state"}; HTTP status from _MIX_STATUS_HTTP.
        mix = self._mix_or_404()
        if mix is None:
            return
        payload = self._read_json_payload(_MAX_MIX_BYTES)
        if payload is None:
            return
        mix = self._room_layer(payload.get("room"))
        if mix is None:
            return
        result: CommandResult
        if command == "play":
            result = mix.play()
        elif command == "stop":
            result = mix.stop()
        elif command == "locate":
            result = mix.locate(payload.get("beat"))
        elif command == "loop":
            result = mix.set_loop(payload.get("on"))
        elif command == "record":
            result = mix.set_record_mode(payload.get("on"))
        elif command == "brace":
            result = mix.brace(payload.get("start"), payload.get("length"))
        else:
            result = mix.mute(payload.get("index"), payload.get("name"), payload.get("mute"))
        self._send_json(
            _MIX_STATUS_HTTP[result.status],
            {
                "ok": result.ok,
                "status": result.status,
                "error": result.reason,
                "state": result.state,
            },
        )

    def _send(self, code: int, content_type: str, body: bytes):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)


def _make_handler(
    root: Path,
    bars_per_row: int,
    write_token: str | None = None,
    mix: MixLayer | None = None,
    display_root: str | None = None,
    studio: MixLayer | None = None,
    studio_off: str | None = None,
) -> type[_Handler]:
    class Handler(_Handler):
        pass

    Handler.root = root
    Handler.display_root = display_root
    Handler.bars_per_row = bars_per_row
    Handler.write_token = write_token
    Handler.mix = mix
    Handler.studio = studio
    Handler.studio_off = studio_off
    return Handler


def _raise_system_exit(signum, frame):
    # systemd stops the unit with SIGTERM. Turn it into SystemExit so main's finally
    # runs and the mix layer drains in-flight replies before releasing 11001 (§2.5).
    raise SystemExit(0)


def _pids_listening_on_port(port: int) -> set[int]:
    """Find PIDs with a socket in LISTEN state bound to the given TCP port.

    Parses /proc directly (Linux-only) so this works with no external tools
    (lsof, fuser, ss) required.
    """
    target_hex = f"{port:04X}"
    inodes: set[str] = set()
    for proc_file in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(proc_file, encoding="ascii") as f:
                next(f)  # header row
                for line in f:
                    fields = line.split()
                    local_addr, state, inode = fields[1], fields[3], fields[9]
                    local_port = local_addr.rsplit(":", 1)[-1]
                    if local_port.upper() == target_hex and state == "0A":  # TCP_LISTEN
                        inodes.add(inode)
        except FileNotFoundError:
            continue

    if not inodes:
        return set()

    pids: set[int] = set()
    for pid_dir in Path("/proc").iterdir():
        if not pid_dir.name.isdigit():
            continue
        try:
            for fd in (pid_dir / "fd").iterdir():
                try:
                    target = os.readlink(fd)
                except OSError:
                    continue
                if target.startswith("socket:[") and target[8:-1] in inodes:
                    pids.add(int(pid_dir.name))
                    break
        except (FileNotFoundError, PermissionError):
            continue
    return pids


def _describe_pid(pid: int) -> str:
    try:
        comm = Path(f"/proc/{pid}/comm").read_text(encoding="utf-8").strip()
    except OSError:
        comm = "?"
    return f"pid {pid} ({comm})"


def _force_free_port(port: int, timeout: float = 3.0) -> bool:
    """Kill whatever is listening on `port`. Returns True once the port is free.

    Sends SIGTERM first, then SIGKILL to anything still holding the port
    after `timeout` seconds. Never targets our own process.
    """
    pids = _pids_listening_on_port(port) - {os.getpid()}
    if not pids:
        return True

    for pid in pids:
        print(
            f"--force-port-grab: killing {_describe_pid(pid)} to free port {port}",
            file=sys.stderr,
        )
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            print(f"--force-port-grab: permission denied killing pid {pid}", file=sys.stderr)

    deadline = time.monotonic() + timeout
    remaining = pids
    while time.monotonic() < deadline:
        remaining = _pids_listening_on_port(port) - {os.getpid()}
        if not remaining:
            return True
        time.sleep(0.1)

    for pid in remaining:
        print(
            f"--force-port-grab: {_describe_pid(pid)} didn't exit, sending SIGKILL",
            file=sys.stderr,
        )
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    time.sleep(0.2)

    return not (_pids_listening_on_port(port) - {os.getpid()})


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Serve SongML files as chord charts over HTTP (LAN)"
    )
    parser.add_argument("--root", default=".", help="Directory of .songml files (default: .)")
    parser.add_argument(
        "--display-root",
        metavar="PATH",
        help=(
            "Path shown on the library page for where the files live, when the user "
            "opens them somewhere other than --root (e.g. the Windows folder behind a "
            "WSL mount). Display only (default: the resolved --root)"
        ),
    )
    parser.add_argument("--port", type=int, default=8000, help="Port to listen on (default: 8000)")
    parser.add_argument(
        "--bars-per-row", type=int, default=8, metavar="N", help="Bars per display row (default: 8)"
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        help="Auto-restart when source files change (development mode)",
    )
    parser.add_argument(
        "--force-port-grab",
        action="store_true",
        help="If --port is already in use, kill whatever is listening on it and take it over",
    )
    parser.add_argument(
        "--mixroom",
        action="store_true",
        help=(
            "Enable the mixroom transport/mute panel: drive AbletonOSC on 127.0.0.1:11000 "
            "and hold its reply port 127.0.0.1:11001. Requires SONGML_WRITE_TOKEN"
        ),
    )
    parser.add_argument(
        "--studio",
        metavar="HOST[:PORT]",
        help=(
            "The studio Live's AbletonOSC at HOST:PORT (default port 11000; needs "
            "--mixroom). Adds the panel's Studio target and runs the tempo bridge: when "
            "the mixroom tempo changes, set the studio tempo once and confirm it. Replies "
            "come back on this host's address for HOST, :11001"
        ),
    )
    args = parser.parse_args()

    if args.reload:
        from hupper import start_reloader

        start_reloader("songml_utils.web_server.main")

    root = Path(args.root).resolve()
    if not root.is_dir():
        print(f"Error: {root} is not a directory", file=sys.stderr)
        return 1

    write_token = os.environ.get("SONGML_WRITE_TOKEN") or None
    if args.mixroom and not write_token:
        # Every /api/mix/* call is token-gated (design §4.4): without a token the
        # panel could never work, so asking for it is an error, not a quiet no-op.
        print(
            "Error: --mixroom needs SONGML_WRITE_TOKEN set (the mix routes are token-gated)",
            file=sys.stderr,
        )
        return 1
    mix = MixLayer() if args.mixroom else None
    bridge: TempoBridge | None = None
    studio_layer: MixLayer | None = None
    bridge_off = "disabled (--studio to enable)"
    studio_off: str | None = None
    if args.studio is not None:
        if mix is None:
            print(
                "Error: --studio needs --mixroom (the bridge reads the mixroom tempo)",
                file=sys.stderr,
            )
            return 1
        try:
            studio = parse_studio(args.studio)
        except ValueError as e:
            print(f"Error: --studio {args.studio}: {e}", file=sys.stderr)
            return 1
        try:
            reply_bind = reply_bind_for(studio)
        except OSError as e:
            # No route to the studio (LAN not up, subnet unreachable) is a network
            # condition, not a misconfiguration: the panel still serves (#45, PR #46
            # review). The bridge stays off until a restart finds the route, and the
            # banner and stderr both say so.
            studio_off = (
                f"DISABLED: no route to studio {studio[0]}:{studio[1]} at startup ({e}); "
                "restart songml-serve to retry"
            )
            bridge_off = studio_off
            print(f"songml-serve: tempo bridge and studio target {studio_off}", file=sys.stderr)
        else:
            # One owner for the studio reply port (songml#49): the studio's mix layer
            # holds it, and the bridge speaks through that layer.
            studio_layer = MixLayer(
                live=studio, bind=reply_bind, room="studio", port_taken=StudioPortTaken
            )
            bridge = TempoBridge(mix, StudioLink(studio_layer))
    if args.display_root is not None and not args.display_root.strip():
        print("Error: --display-root is empty", file=sys.stderr)
        return 1
    handler = _make_handler(
        root, args.bars_per_row, write_token, mix, args.display_root, studio_layer, studio_off
    )
    try:
        server = ThreadingHTTPServer(("0.0.0.0", args.port), handler)
    except OSError as e:
        if e.errno != errno.EADDRINUSE:
            raise
        if not args.force_port_grab:
            print(
                f"Error: port {args.port} is already in use "
                f"(use --force-port-grab to take it over)",
                file=sys.stderr,
            )
            return 1
        if not _force_free_port(args.port):
            print(f"Error: could not free port {args.port}", file=sys.stderr)
            return 1
        try:
            server = ThreadingHTTPServer(("0.0.0.0", args.port), handler)
        except OSError as e2:
            print(
                f"Error: port {args.port} still in use after --force-port-grab: {e2}",
                file=sys.stderr,
            )
            return 1

    if mix is not None:
        signal.signal(signal.SIGTERM, _raise_system_exit)
        try:
            # Raises MixroomPortTaken (a SystemExit naming port and holder) if 11001
            # is held: songml-serve never runs without the mix layer it was asked for.
            mix.start()
            if studio_layer is not None and bridge is not None:
                # Raises StudioPortTaken the same way for the studio reply port.
                studio_layer.start()
                bridge.start()
        except BaseException:
            if bridge is not None:
                bridge.close()
            if studio_layer is not None:
                studio_layer.close()
            mix.close()
            server.server_close()
            raise

    print(f"SongML server:  http://localhost:{args.port}/")
    print(f"Serving files:  {root}")
    print(
        "Editing:        "
        + ("enabled" if write_token else "disabled (set SONGML_WRITE_TOKEN to enable)")
    )
    print(
        "Mixroom:        "
        + (
            f"enabled (AbletonOSC {mix.live[0]}:{mix.live[1]}, replies on :{mix.bind[1]})"
            if mix is not None
            else "disabled (--mixroom to enable)"
        )
    )
    print(
        "Studio:         "
        + (
            f"panel target (AbletonOSC {studio_layer.live[0]}:{studio_layer.live[1]}, "
            f"replies on {studio_layer.bind[0]}:{studio_layer.bind[1]})"
            if studio_layer is not None
            else studio_off or "disabled (--studio to enable)"
        )
    )
    print(
        "Tempo bridge:   "
        + (
            f"mixroom -> studio {bridge.studio.live[0]}:{bridge.studio.live[1]} "
            f"(replies on {bridge.studio.bind[0]}:{bridge.studio.bind[1]}), push on change"
            if bridge is not None
            else bridge_off
        )
    )
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
    finally:
        server.server_close()
        if bridge is not None:
            bridge.close()
        if studio_layer is not None:
            studio_layer.close()
        if mix is not None:
            mix.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
