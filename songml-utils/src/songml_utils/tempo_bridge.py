"""Tempo bridge: the studio Live follows the mixroom Live's tempo, push on change.

Issue: sanekits/songml#45. ``songml-serve --mixroom --studio HOST[:PORT]`` runs it.

Behaviour (Les, 2026-12-21):

* **One way, mixroom -> studio.** The mixroom set owns the tempo.
* **Push on change, never re-assert.** The bridge reads the mixroom tempo every
  ``interval`` seconds. When it differs from the last value read, the bridge sets the
  studio tempo once (``/live/song/set/tempo``) and confirms it by reading it back. It
  never reads or sets the studio tempo otherwise, so a tempo Les sets in the studio on
  purpose afterwards (a practice tempo) stays until the mixroom tempo next changes.
* **Baseline at startup.** The first mixroom tempo read is recorded, not pushed. The first
  change after it pushes.
* **Studio down is a quiet no-op.** A push the studio doesn't answer is logged on
  songml-serve's stderr (the unit's journal) and dropped; nothing reaches the piano. The
  bridge doesn't retry: the next mixroom change pushes again.

Shape:

* The mixroom side reuses the mix layer's AbletonOSC client (``MixLayer.read_tempo``):
  127.0.0.1:11001 has one owner per host (design §2.5).
* The studio side is its own UDP socket. AbletonOSC answers a query at
  ``<sender IP>:11001``, so the socket is bound to port 11001 on the address this host
  uses to reach the studio (192.168.1.99 on Stablebeast), next to the mix layer's
  127.0.0.1:11001. Sending from that port also matters for the Windows Hyper-V firewall in
  mirrored WSL: unsolicited inbound UDP is blocked, but the studio's reply is the reverse
  of the bridge's own query flow (studio:11000 -> us:11001), so the firewall lets it in.
  The socket is held for the bridge's whole life, like the mix layer's.
"""

from __future__ import annotations

import errno
import socket
import sys
import threading
import time
from collections.abc import Callable
from typing import Literal

from songml_utils.mixroom import Address, Clock, MixLayer, find_udp_port_holder
from songml_utils.osc import OSCError, decode_message, encode_message

type Log = Callable[[str], None]
type PushOutcome = Literal["confirmed", "unconfirmed", "studio-unreachable"]
type StepOutcome = Literal["baseline", "unchanged", "mixroom-unreachable"] | PushOutcome

STUDIO_PORT = 11000
REPLY_PORT = 11001
GET_TEMPO = "/live/song/get/tempo"
SET_TEMPO = "/live/song/set/tempo"
# Live reports the tempo as float32 over OSC: 87.3 reads back as 87.30000305.
TEMPO_TOLERANCE = 1e-3


def stderr_log(message: str) -> None:
    print(f"tempo bridge: {message}", file=sys.stderr, flush=True)


def parse_studio(spec: str) -> Address:
    """``HOST`` or ``HOST:PORT`` (default port 11000) -> address. Raises ValueError."""
    host, sep, port = spec.strip().rpartition(":")
    if not sep:
        host, port = port, str(STUDIO_PORT)
    if not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(f"--studio wants HOST or HOST:PORT, got {spec!r}")
    return host, int(port)


def reply_bind_for(studio: Address) -> Address:
    """The address the studio's replies come back to: this host's source IP for it, :11001.

    ``connect`` on a UDP socket sends nothing; it only asks the kernel for the route.
    """
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(studio)
        return probe.getsockname()[0], REPLY_PORT
    finally:
        probe.close()


class StudioPortTaken(SystemExit):
    """The studio reply port is held by another process: songml-serve exits loudly."""

    def __init__(self, address: Address, holder: str) -> None:
        self.address = address
        self.holder = holder
        super().__init__(
            f"songml-serve --studio: cannot bind {address[0]}:{address[1]}, where the studio "
            f"AbletonOSC sends its replies: {holder}. Stop that process first."
        )


def same_tempo(a: float, b: float) -> bool:
    return abs(a - b) <= TEMPO_TOLERANCE


class StudioLink:
    """Set-and-confirm the studio Live's tempo over AbletonOSC. Used from one thread."""

    def __init__(
        self,
        *,
        live: Address,
        bind: Address,
        confirm_timeout: float = 0.4,
        reread_gap: float = 0.05,
        clock: Clock = time.monotonic,
    ) -> None:
        self.live = live
        self.bind = bind
        self.confirm_timeout = confirm_timeout
        self.reread_gap = reread_gap
        self.clock = clock
        self._sock: socket.socket | None = None

    def start(self) -> StudioLink:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind(self.bind)
        except OSError as e:
            sock.close()
            if e.errno == errno.EADDRINUSE:
                raise StudioPortTaken(self.bind, find_udp_port_holder(self.bind[1])) from e
            raise
        self._sock = sock
        return self

    def close(self) -> None:
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    def _drain(self) -> None:
        """Drop replies that arrived late for an earlier push."""
        assert self._sock is not None
        self._sock.setblocking(False)
        try:
            while True:
                self._sock.recvfrom(65536)
        except OSError:  # BlockingIOError: nothing left to drop
            pass
        finally:
            self._sock.setblocking(True)

    def _read_tempo(self, deadline: float) -> float | None:
        """Wait for a get/tempo reply until ``deadline``. Other datagrams are skipped."""
        assert self._sock is not None
        while (left := deadline - self.clock()) > 0:
            self._sock.settimeout(left)
            try:
                data, _peer = self._sock.recvfrom(65536)
            except TimeoutError:
                return None
            try:
                address, args = decode_message(data)
            except OSCError:
                continue
            if address == GET_TEMPO and args and isinstance(args[0], int | float):
                return float(args[0])
        return None

    def push(self, tempo: float) -> tuple[PushOutcome, float | None]:
        """Set the studio tempo once and read it back. Returns the outcome and the last read.

        AbletonOSC can answer a read in the same tick as the write, before it lands, so a
        read of the old value is re-read until ``confirm_timeout``. The set itself is sent
        once: re-sending it would be re-asserting.
        """
        assert self._sock is not None, "StudioLink used before start()"
        self._drain()
        deadline = self.clock() + self.confirm_timeout
        last: float | None = None
        try:
            self._sock.sendto(encode_message(SET_TEMPO, [float(tempo)]), self.live)
            while True:
                self._sock.sendto(encode_message(GET_TEMPO), self.live)
                read = self._read_tempo(deadline)
                if read is not None:
                    last = read
                    if same_tempo(read, tempo):
                        return "confirmed", read
                if self.clock() + self.reread_gap >= deadline:
                    break
                time.sleep(self.reread_gap)
        except OSError:
            # No route, host down, network not up: the studio is unreachable this time.
            pass
        return ("studio-unreachable" if last is None else "unconfirmed"), last


class TempoBridge:
    def __init__(
        self,
        mix: MixLayer,
        studio: StudioLink,
        *,
        interval: float = 1.0,
        log: Log = stderr_log,
    ) -> None:
        self.mix = mix
        self.studio = studio
        self.interval = interval
        self.log = log
        self.last: float | None = None
        self._mix_down = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def step(self) -> StepOutcome:
        """One poll: read the mixroom tempo, push it to the studio if it changed."""
        tempo = self.mix.read_tempo()
        if tempo is None:
            if not self._mix_down:
                self._mix_down = True
                self.log("mixroom Live not answering; waiting for it")
            return "mixroom-unreachable"
        if self._mix_down:
            self._mix_down = False
            self.log(f"mixroom Live answering again ({tempo:g} BPM)")
        if self.last is None:
            self.last = tempo
            self.log(f"baseline {tempo:g} BPM (observed, not pushed)")
            return "baseline"
        if same_tempo(tempo, self.last):
            return "unchanged"
        old, self.last = self.last, tempo
        outcome, read = self.studio.push(tempo)
        host, port = self.studio.live
        if outcome == "confirmed":
            self.log(f"mixroom {old:g} -> {tempo:g} BPM: studio set and confirmed")
        elif outcome == "unconfirmed":
            self.log(
                f"mixroom {old:g} -> {tempo:g} BPM: studio set sent, but it reads {read:g}; "
                "not re-sending"
            )
        else:
            self.log(
                f"mixroom {old:g} -> {tempo:g} BPM: studio {host}:{port} not answering; "
                "the next change will try again"
            )
        return outcome

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            self.step()

    def start(self) -> TempoBridge:
        self.studio.start()
        self._thread = threading.Thread(target=self._run, name="tempo-bridge", daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        """Stop polling. Call before ``MixLayer.close`` so no read is left in flight."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(2 + self.studio.confirm_timeout)
            self._thread = None
        self.studio.close()
