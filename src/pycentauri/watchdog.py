"""Print watchdog: warns (and optionally pauses) when a running print looks wrong (opt-in).

It reads only the printer's own status updates, so it needs no camera and no
extra hardware. While a print is running it checks:

- **progress**: the layer number must keep advancing. It alarms when a layer has
  taken longer than ``stall_min`` minutes *and* ``stall_factor`` times the
  typical recent layer time (so a long first layer or a slow tall part doesn't
  count). Time spent paused, heating or levelling doesn't count;
- **temperatures**: once the nozzle (bed) has reached its target in this print,
  it alarms if it stays more than ``nozzle_tolerance_c`` (``bed_tolerance_c``)
  away from it for ``temp_for_s`` seconds. A new target restarts that timer;
- **error codes**: a non-zero ``ErrNum`` while printing.

Each kind of alarm is sent once per print and re-armed when the condition
clears. A message carries a camera snapshot when one can be taken, and the
watchdog can pause the print (``pause=True``; the server must run with control
enabled). Messages go through the same ntfy sender as the print-end notices.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import statistics
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pycentauri.models import PrintStatus
from pycentauri.notify import Message, Sender

if TYPE_CHECKING:
    from pycentauri.server import PrinterManager

log = logging.getLogger(__name__)

# States in which no job is running (as in notify.py).
_NOT_RUNNING = {PrintStatus.IDLE, PrintStatus.STOPPED, PrintStatus.COMPLETED, PrintStatus.ERROR}
RECENT_LAYERS = 10  # layer times the "typical layer" is taken from


@dataclass
class WatchdogConfig:
    enabled: bool = True  # the status checks (the camera detectors have their own switches)
    stall_min: float = 20.0
    stall_factor: float = 4.0
    nozzle_tolerance_c: float = 15.0
    bed_tolerance_c: float = 10.0
    temp_for_s: float = 180.0
    pause: bool = False


@dataclass
class _Heater:
    """Tracks one heater against its target during a print."""

    tolerance: float
    target: float | None = None
    reached: bool = False
    off_since: float | None = None

    def update(self, actual: float | None, target: float | None, now: float) -> float | None:
        """Feed a reading; returns how long (s) it has been off target, or None."""
        if actual is None or target is None or target <= 0:
            self.off_since = None
            return None
        if target != self.target:  # a new target: wait for it to be reached again
            self.target, self.reached, self.off_since = target, False, None
        if abs(actual - target) <= self.tolerance:
            self.reached, self.off_since = True, None
            return None
        if not self.reached:
            return None
        if self.off_since is None:
            self.off_since = now
        return now - self.off_since


@dataclass
class _Job:
    """State of the print being watched."""

    name: str
    layer: int | None = None
    layer_active_s: float = 0.0  # printing time spent on the current layer
    layer_times: list[float] = field(default_factory=list)
    alarmed: set[str] = field(default_factory=set)


def _min(seconds: float) -> str:
    m = round(seconds / 60)
    return f"{m} minute{'s' if m != 1 else ''}"


class PrintWatchdog:
    """Watches status updates during a print and raises alarms."""

    def __init__(
        self,
        send: Sender,
        config: WatchdogConfig | None = None,
        *,
        snapshot: Callable[[], Awaitable[bytes]] | None = None,
        pause: Callable[[], Awaitable[Any]] | None = None,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        self._send = send
        self.config = config or WatchdogConfig()
        self._snapshot = snapshot
        self._pause = pause
        self._now = now
        self._job: _Job | None = None
        self._last_t: float | None = None
        self._nozzle = _Heater(self.config.nozzle_tolerance_c)
        self._bed = _Heater(self.config.bed_tolerance_c)
        self._tasks: set[asyncio.Task[None]] = set()
        self.vision: Any = None  # a pycentauri.vision.VisionMonitor, fed the same status updates
        self.obico: Any = None  # a pycentauri.obico.ObicoMonitor, likewise

    # ------------------------------------------------------------------ status
    def observe(self, st: Any) -> None:
        """Feed one status update."""
        code = getattr(st, "print_status", None)
        if code is None:
            return
        for det in (self.vision, self.obico):
            if det is not None:
                try:
                    det.observe(st)
                except Exception as err:  # a camera detector must never stop the watchdog
                    log.debug("detector observe failed: %r", err)
        t = self._now()
        dt = 0.0 if self._last_t is None else max(0.0, t - self._last_t)
        self._last_t = t
        info = getattr(st, "print_info", None)
        name = getattr(st, "filename", None) or "the print"

        if code in _NOT_RUNNING:
            self._job = None
            return
        if self._job is None or (getattr(st, "filename", None) and name != self._job.name):
            self._job = _Job(name)
            self._nozzle = _Heater(self.config.nozzle_tolerance_c)
            self._bed = _Heater(self.config.bed_tolerance_c)
        job = self._job
        if not self.config.enabled:  # the status checks are switched off
            return
        printing = code == PrintStatus.PRINTING

        # progress: time on the current layer, counted only while printing
        layer = getattr(info, "current_layer", None) if info is not None else None
        total = getattr(info, "total_layer", None) if info is not None else None
        if layer is not None and layer != job.layer:
            if job.layer is not None and layer > job.layer and job.layer_active_s > 0:
                job.layer_times = [*job.layer_times, job.layer_active_s][-RECENT_LAYERS:]
            job.layer, job.layer_active_s = layer, 0.0
            job.alarmed.discard("stall")
        elif printing:
            job.layer_active_s += dt
        if printing and job.layer is not None:
            limit = self.stall_limit_s()
            if job.layer_active_s > limit and "stall" not in job.alarmed:
                typical = (
                    f" Layers have been taking about {_min(statistics.median(job.layer_times))}."
                    if job.layer_times
                    else ""
                )
                of = f" of {total}" if total else ""
                self._alarm(
                    job,
                    "stall",
                    "Print not progressing",
                    f"{job.name} has been on layer {job.layer}{of} for {_min(job.layer_active_s)}.{typical}",
                )

        # temperatures, while printing
        if printing:
            for heater, key, label in (
                (self._nozzle, "nozzle", "nozzle"),
                (self._bed, "bed", "bed"),
            ):
                actual = getattr(st, f"temp_{key}", None)
                target = getattr(st, f"temp_{key}_target", None)
                off = heater.update(actual, target, t)
                if off is None:
                    job.alarmed.discard(key)
                elif off >= self.config.temp_for_s and key not in job.alarmed:
                    self._alarm(
                        job,
                        key,
                        f"Print problem: {label} temperature",
                        f"{job.name}: the {label} is at {actual:.0f} °C, target {target:.0f} °C, "
                        f"for {_min(off)}.",
                    )

        # error codes reported while running
        errno = getattr(info, "err_num", None) if info is not None else None
        if errno:
            if f"err{errno}" not in job.alarmed:
                self._alarm(
                    job,
                    f"err{errno}",
                    "Print problem: printer error",
                    f"{job.name}: the printer reports error code {errno}.",
                )
        else:
            job.alarmed = {a for a in job.alarmed if not a.startswith("err")}

    def stall_limit_s(self) -> float:
        """Seconds a layer may take before the watchdog alarms."""
        limit = self.config.stall_min * 60
        if self._job is not None and len(self._job.layer_times) >= 3:
            limit = max(limit, self.config.stall_factor * statistics.median(self._job.layer_times))
        return limit

    # ------------------------------------------------------------------ alarms
    def vision_alarm(self, kind: str, title: str, body: str, picture: bytes | None) -> None:
        """An alarm from the camera check (once per print and kind), with its overlay picture."""
        self.detector_alarm(kind, title, body, picture, True)

    def detector_alarm(
        self, kind: str, title: str, body: str, picture: bytes | None, may_pause: bool
    ) -> None:
        """An alarm from a camera detector, once per print and kind. ``may_pause``: whether
        it may pause the print (Obico's first warning only warns)."""
        if self._job is not None and kind not in self._job.alarmed:
            self._alarm(self._job, kind, title, body, picture, may_pause)

    def _alarm(
        self,
        job: _Job,
        kind: str,
        title: str,
        body: str,
        picture: bytes | None = None,
        may_pause: bool = True,
    ) -> None:
        job.alarmed.add(kind)
        log.warning("watchdog: %s: %s", title, body)
        task = asyncio.create_task(
            self._raise(title, body, picture, may_pause), name="pycentauri-watchdog"
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _raise(
        self, title: str, body: str, picture: bytes | None = None, may_pause: bool = True
    ) -> None:
        if may_pause and self.config.pause and self._pause is not None:
            try:
                await self._pause()
                body += " The print has been paused."
            except Exception as err:
                log.warning("watchdog could not pause the print: %r", err)
                body += " Pausing it failed."
        if picture is None and self._snapshot is not None:
            try:
                picture = await self._snapshot()
            except Exception as err:
                log.debug("watchdog snapshot failed: %r", err)
        await self._send(Message(title, body, "warning", "high", attachment=picture))

    async def wait_pending(self) -> None:
        """Wait for alarms being sent (tests)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        with contextlib.suppress(Exception):
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def run(self, manager: PrinterManager) -> None:
        """Follow the printer's status stream for as long as the server runs."""
        while True:
            try:
                async for st in manager.printer.watch():
                    self.observe(st)
            except asyncio.CancelledError:
                raise
            except Exception as err:
                log.debug("watchdog waiting for printer: %r", err)
            await asyncio.sleep(5.0)
