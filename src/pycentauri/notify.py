"""Phone notifications when a print ends, via `ntfy <https://ntfy.sh>`_ (opt-in).

A finished print is announced once the bed has cooled to a temperature where
the part comes off easily (43 °C by default: PLA comes off easily), read from the printer's own status
updates; if the printer stops reporting the bed temperature, after at most an
hour. A print that stops or fails is announced at once.

Only transitions seen while running count: a server that starts up with a
finished print still on the bed sends nothing. The message is one plain HTTP
POST to the ntfy topic URL you configure (``https://ntfy.sh/<topic>`` or your
own ntfy server); nothing is sent unless a topic is set.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import urllib.request
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pycentauri.models import PrintStatus

if TYPE_CHECKING:
    from pycentauri.models import Status
    from pycentauri.server import PrinterManager

log = logging.getLogger(__name__)

DEFAULT_BED_TEMP_C = 43.0
DEFAULT_MAX_WAIT_MIN = 60.0
# States in which no job is running (see Status.active_filename).
_NOT_RUNNING = {PrintStatus.IDLE, PrintStatus.STOPPED, PrintStatus.COMPLETED, PrintStatus.ERROR}


@dataclass
class NotifyConfig:
    """Where and when to notify. ``ntfy_url`` is the full topic URL."""

    ntfy_url: str
    bed_temp_c: float = DEFAULT_BED_TEMP_C
    max_wait_s: float = DEFAULT_MAX_WAIT_MIN * 60


@dataclass
class Message:
    title: str
    body: str
    tags: str = ""
    priority: str = "default"
    attachment: bytes | None = None  # e.g. a camera snapshot (JPEG), sent as a file
    filename: str = "snapshot.jpg"


Sender = Callable[[Message], Awaitable[None]]


def _header(value: str) -> str:
    """An HTTP header value: plain ASCII as is, anything else as an RFC 2047
    encoded word, which ntfy decodes (headers can't carry raw UTF-8)."""
    if value.isascii():
        return value
    return "=?UTF-8?B?" + base64.b64encode(value.encode("utf-8")).decode("ascii") + "?="


def ntfy_sender(url: str, *, timeout: float = 10.0) -> Sender:
    """A sender that POSTs to an ntfy topic URL. Fail-silent (logs a warning).

    A message with an attachment is sent as the request body (ntfy shows it as
    a picture), with the text in the ``Message`` header."""

    def post(msg: Message) -> None:
        if msg.attachment is not None:
            req = urllib.request.Request(url, data=msg.attachment, method="PUT")
            req.add_header("Message", _header(msg.body))
            req.add_header("Filename", msg.filename)
        else:
            req = urllib.request.Request(url, data=msg.body.encode("utf-8"), method="POST")
        req.add_header("Title", _header(msg.title))
        req.add_header("Priority", msg.priority)
        if msg.tags:
            req.add_header("Tags", msg.tags)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()

    async def send(msg: Message) -> None:
        try:
            await asyncio.to_thread(post, msg)
        except Exception as err:
            log.warning("ntfy notification failed: %r", err)

    return send


def _deg(t: float) -> str:
    return f"{t:.0f} °C"


def _minutes(seconds: float) -> str:
    m = round(seconds / 60)
    return f"{m} minute{'s' if m != 1 else ''}"


class PrintNotifier:
    """Watches status updates and sends a message when a print ends."""

    def __init__(
        self,
        send: Sender,
        *,
        bed_temp_c: float = DEFAULT_BED_TEMP_C,
        max_wait_s: float = DEFAULT_MAX_WAIT_MIN * 60,
    ) -> None:
        self._send = send
        self.bed_temp_c = bed_temp_c
        self.max_wait_s = max_wait_s
        self._running = False
        self._file: str | None = None
        self._cooling: str | None = None  # file name while waiting for the bed to cool
        self._pending: asyncio.Task[None] | None = None

    def observe(self, st: Status) -> None:
        """Feed one status update. Sends or schedules a message when a print ends."""
        code = st.print_status
        if code is None:
            return
        running = code not in _NOT_RUNNING
        if running:
            if not self._running:
                # A new print: a "finished" message still waiting is moot.
                self._cooling = None
                self._cancel_pending()
            self._file = st.filename or self._file
        elif self._running:
            name = st.filename or self._file or "the print"
            if code == PrintStatus.COMPLETED:
                # Wait for the bed to cool; the timer is the fallback if no
                # temperature arrives.
                self._cooling = name
                self._schedule(
                    Message(
                        "Print finished",
                        f"{name} finished {_minutes(self.max_wait_s)} ago.",
                        "white_check_mark",
                    ),
                    self.max_wait_s,
                )
            elif code == PrintStatus.STOPPED:
                self._schedule(Message("Print stopped", f"{name} was stopped.", "stop_sign"), 0)
            elif code == PrintStatus.ERROR:
                self._schedule(
                    Message("Print failed", f"{name} stopped with an error.", "warning", "high"), 0
                )
        self._running = running
        bed = getattr(st, "temp_bed", None)
        if self._cooling is not None and bed is not None and bed <= self.bed_temp_c:
            name, self._cooling = self._cooling, None
            self._schedule(
                Message(
                    "Print finished",
                    f"{name} finished. The bed has cooled to {_deg(bed)}: ready to take off.",
                    "white_check_mark",
                ),
                0,
            )

    def _schedule(self, msg: Message, delay_s: float) -> None:
        self._cancel_pending()

        async def later() -> None:
            if delay_s > 0:
                await asyncio.sleep(delay_s)
            await self._send(msg)

        self._pending = asyncio.create_task(later(), name="pycentauri-notify")

    def _cancel_pending(self) -> None:
        if self._pending is not None and not self._pending.done():
            self._pending.cancel()
        self._pending = None

    async def wait_pending(self) -> None:
        """Wait for a scheduled message (tests)."""
        if self._pending is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._pending

    async def close(self) -> None:
        self._cancel_pending()

    async def run(self, manager: PrinterManager) -> None:
        """Follow the printer's status stream for as long as the server runs,
        surviving reconnects."""
        while True:
            try:
                async for st in manager.printer.watch():
                    self.observe(st)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # not connected yet, or the stream broke
                log.debug("notifier waiting for printer: %r", err)
            await asyncio.sleep(5.0)
