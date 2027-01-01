"""How much filament is left on each CANVAS roll, and whether the next print fits.

:class:`FilamentTracker` follows the printer's status. When a print starts it reads the
print's G-code for the grams it needs per colour (the slicer's ``; filament used [g]``
line) and which CANVAS roll each colour comes from (``CANVAS_SET_COLOR_TABLE T=0,1
CHANNEL=0,2``, as cc2_slice writes it; for a single colour without it, the roll the CANVAS
unit reports as active while printing; else colour n from roll n + 1). If a roll has less
left than the print needs (plus a margin), it warns at once. When the print ends it books
what was used: all of it for a finished print, the share printed for a stopped or failed
one.

The amounts are estimates that drift (purges, a failed first layer, the slicer's
rounding), so they are meant to be corrected by hand: a new spool, the grams left, or the
spool weighed (gross weight less the empty spool's). When the CANVAS unit reports a
different filament in a roll than before (material, colour or code), that roll is flagged
until its amount is set.

Saved to ``filament.json`` in the data folder (:mod:`pycentauri.paths`).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

ROLLS = (1, 2, 3, 4)
RUNNING, ENDED_OK, ENDED_PART = {13}, {9}, {8, 14}
HISTORY = 100  # bookings kept


@dataclass
class Roll:
    remaining_g: float | None = None  # None: never set
    spool_g: float = 1000.0  # a full spool's filament
    empty_spool_g: float = 250.0  # the empty spool, for weighing
    set_at: float | None = None
    # what the CANVAS unit reported last (to notice a change of filament)
    name: str = ""
    type: str = ""
    color: str = ""
    code: str = ""
    changed: bool = False  # the filament in the roll changed since the amount was set


@dataclass
class Booking:
    t: float
    file: str
    roll: int
    grams: float
    result: str


@dataclass
class State:
    rolls: dict[int, Roll] = field(default_factory=lambda: {r: Roll() for r in ROLLS})
    history: list[Booking] = field(default_factory=list)
    low_g: float = 100.0  # warn after a print when a roll drops below this
    margin_g: float = 15.0  # a print "fits" only with this much to spare


# ================================================================ reading the G-code
_USED = re.compile(r"^;\s*(?:total\s+)?filament used \[g\]\s*=\s*(.+)$", re.I)
_TABLE = re.compile(r"^CANVAS_SET_COLOR_TABLE\s+T=([\d,]+)\s+CHANNEL=([\d,]+)", re.I)


def read_usage(lines: Iterable[str]) -> tuple[list[float], dict[int, int] | None]:
    """Grams per colour (tool), and the tool -> CANVAS roll table if the file has one."""
    grams: list[float] = []
    table: dict[int, int] | None = None
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if table is None and line[0] in "Cc":
            m = _TABLE.match(line)
            if m:
                tools = [int(v) for v in m[1].split(",")]
                chans = [int(v) for v in m[2].split(",")]
                table = {t: c + 1 for t, c in zip(tools, chans, strict=False)}
        elif line[0] == ";" and "filament used [g]" in line.lower():
            m = _USED.match(line)
            if m:
                vals = []
                for v in m[1].split(","):
                    with contextlib.suppress(ValueError):
                        vals.append(float(v))
                if vals and (not grams or "total" not in line.lower()):
                    grams = vals
    return grams, table


def per_roll(
    grams: list[float], table: dict[int, int] | None, active_roll: int | None
) -> dict[int, float]:
    """Grams per CANVAS roll."""
    out: dict[int, float] = {}
    for tool, g in enumerate(grams):
        if g <= 0:
            continue
        if table and tool in table:
            roll = table[tool]
        elif len([x for x in grams if x > 0]) == 1 and active_roll:
            roll = active_roll
        else:
            roll = tool + 1
        out[roll] = out.get(roll, 0.0) + g
    return out


# ================================================================ the tracker
class FilamentTracker:
    def __init__(
        self,
        path: Path,
        *,
        fetch_gcode: Callable[[str], Awaitable[Iterable[str]]],
        canvas: Callable[[], Awaitable[Any]] | None = None,
        warn: Callable[[str, str], Awaitable[None]] | None = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.path = path
        self._fetch = fetch_gcode
        self._canvas = canvas
        self._warn = warn
        self._now = now
        self.state = self._load()
        self._file: str | None = None
        self._need: dict[int, float] | None = None  # grams per roll for the running print
        self._grams: list[float] = []
        self._table: dict[int, int] | None = None
        self._pct = 0
        self._active: int | None = None
        self._tasks: set[asyncio.Task[Any]] = set()

    # ------------------------------------------------------------ storage
    def _load(self) -> State:
        try:
            d = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return State()
        st = State()
        for k, v in (d.get("rolls") or {}).items():
            with contextlib.suppress(ValueError, TypeError):
                st.rolls[int(k)] = Roll(**{f: v[f] for f in Roll.__dataclass_fields__ if f in v})
        for b in d.get("history") or []:
            with contextlib.suppress(TypeError):
                st.history.append(Booking(**b))
        st.low_g = float(d.get("low_g", st.low_g))
        st.margin_g = float(d.get("margin_g", st.margin_g))
        return st

    def save(self) -> None:
        d = {
            "rolls": {str(k): asdict(v) for k, v in self.state.rolls.items()},
            "history": [asdict(b) for b in self.state.history[-HISTORY:]],
            "low_g": self.state.low_g,
            "margin_g": self.state.margin_g,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(d, indent=1))
            tmp.replace(self.path)
        except OSError as err:
            log.warning("filament: couldn't save %s: %r", self.path, err)

    # ------------------------------------------------------------ setting by hand
    def set_roll(
        self,
        roll: int,
        *,
        remaining_g: float | None = None,
        full: bool = False,
        weighed_g: float | None = None,
        spool_g: float | None = None,
        empty_spool_g: float | None = None,
    ) -> Roll:
        r = self.state.rolls[roll]
        if spool_g is not None:
            r.spool_g = max(0.0, float(spool_g))
        if empty_spool_g is not None:
            r.empty_spool_g = max(0.0, float(empty_spool_g))
        amount: float | None = None
        if full:
            amount = r.spool_g
        elif weighed_g is not None:
            amount = float(weighed_g) - r.empty_spool_g
        elif remaining_g is not None:
            amount = float(remaining_g)
        if amount is not None:
            r.remaining_g = max(0.0, round(amount, 1))
            r.set_at = self._now()
            r.changed = False
        self.save()
        return r

    # ------------------------------------------------------------ what the printer says
    def canvas_update(self, cs: Any) -> None:
        """Note what's loaded in each roll; flag a roll whose filament changed."""
        units = getattr(cs, "canvas_list", None) or []
        unit = next(
            (u for u in units if getattr(u, "canvas_id", 0) == getattr(cs, "active_canvas_id", 0)),
            None,
        )
        unit = unit or (units[0] if units else None)
        if unit is not None:
            dirty = False
            for tray in getattr(unit, "tray_list", []) or []:
                roll = int(getattr(tray, "tray_id", -1)) + 1
                if roll not in self.state.rolls or not getattr(tray, "status", 0):
                    continue
                r = self.state.rolls[roll]
                now = (
                    tray.filament_name or "",
                    tray.filament_type or "",
                    tray.filament_color or "",
                    tray.filament_code or "",
                )
                before = (r.name, r.type, r.color, r.code)
                if now != before:
                    if any(before) and r.remaining_g is not None:
                        r.changed = True  # a different filament: its amount is unknown
                    r.name, r.type, r.color, r.code = now
                    dirty = True
            if dirty:
                self.save()
        tray_id = getattr(cs, "active_tray_id", -1)
        if isinstance(tray_id, int) and tray_id >= 0:
            self._active = tray_id + 1

    def observe(self, st: Any) -> None:
        code = getattr(st, "print_status", None)
        name = getattr(st, "filename", None) or None
        info = getattr(st, "print_info", None)
        pct = getattr(info, "progress", None) if info is not None else None
        if code in RUNNING:
            if name and name != self._file:
                self._file, self._need, self._pct, self._active = name, None, 0, None
                self._spawn(self._start(name))
            if isinstance(pct, (int, float)):
                self._pct = max(self._pct, int(pct))
        elif code in ENDED_OK | ENDED_PART and self._file is not None:
            share = 1.0 if code in ENDED_OK else min(1.0, self._pct / 100)
            self._spawn(
                self._finish(self._file, share, "completed" if code in ENDED_OK else "stopped")
            )
            self._file = None

    async def _start(self, name: str) -> None:
        if self._canvas is not None:
            with contextlib.suppress(Exception):
                self.canvas_update(await self._canvas())
        try:
            lines = await self._fetch(name)
            self._grams, self._table = await asyncio.to_thread(read_usage, lines)
        except Exception as err:
            log.warning("filament: couldn't read %s: %r", name, err)
            return
        self._need = per_roll(self._grams, self._table, self._active)
        short = [
            (roll, g, self.state.rolls[roll].remaining_g)
            for roll, g in self._need.items()
            if roll in self.state.rolls
            and self.state.rolls[roll].remaining_g is not None
            and g + self.state.margin_g > (self.state.rolls[roll].remaining_g or 0.0)
        ]
        if short and self._warn is not None:
            body = "; ".join(
                f"roll {r} has about {left:.0f} g left, this print needs {g:.0f} g"
                for r, g, left in short
            )
            await self._warn("Filament may run out", f"{name}: {body}.")

    async def _finish(self, name: str, share: float, result: str) -> None:
        if (
            self._need is None
        ):  # the G-code wasn't read at the start (e.g. the server started mid-print)
            await self._start(name)
        need = self._need or {}
        if not need:
            return
        if self._canvas is not None and self._table is None and len(self._grams) == 1:
            with contextlib.suppress(Exception):
                self.canvas_update(await self._canvas())
            need = per_roll(self._grams, self._table, self._active)
        low = []
        for roll, g in need.items():
            used = round(g * share, 1)
            r = self.state.rolls.get(roll)
            if r is None or used <= 0:
                continue
            if r.remaining_g is not None:
                r.remaining_g = max(0.0, round(r.remaining_g - used, 1))
                if r.remaining_g < self.state.low_g:
                    low.append((roll, r.remaining_g))
            self.state.history.append(Booking(self._now(), name, roll, used, result))
        self.state.history = self.state.history[-HISTORY:]
        self._need = None
        self.save()
        if low and self._warn is not None:
            await self._warn(
                "Filament low",
                "; ".join(f"roll {r}: about {g:.0f} g left" for r, g in low) + ".",
            )

    def public(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "rolls": {},
            "low_g": self.state.low_g,
            "margin_g": self.state.margin_g,
        }
        for k, r in self.state.rolls.items():
            out["rolls"][k] = asdict(r) | {"active": self._active == k and self._file is not None}
        out["printing"] = None
        if self._file is not None:
            out["printing"] = {
                "file": self._file,
                "need_g": {str(k): round(v, 1) for k, v in (self._need or {}).items()},
                "progress": self._pct,
            }
        out["history"] = [asdict(b) for b in self.state.history[-20:]][::-1]
        return out

    # ------------------------------------------------------------ running
    def _spawn(self, coro: Awaitable[Any]) -> None:
        task: asyncio.Task[Any] = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def wait_pending(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def run(self, manager: Any, canvas_every_s: float = 600.0) -> None:
        """Follow the status stream; ask the CANVAS unit what's loaded now and then."""

        async def canvas_loop() -> None:
            while True:
                if self._canvas is not None:
                    with contextlib.suppress(Exception):
                        self.canvas_update(await self._canvas())
                await asyncio.sleep(canvas_every_s)

        poll = asyncio.create_task(canvas_loop())
        try:
            while True:
                try:
                    async for st in manager.printer.watch():
                        self.observe(st)
                except asyncio.CancelledError:
                    raise
                except Exception as err:
                    log.debug("filament waiting for printer: %r", err)
                await asyncio.sleep(5.0)
        finally:
            poll.cancel()
