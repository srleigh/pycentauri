"""A coarse timelapse of every print: one camera picture per percent of progress.

Fed the printer's status updates, :class:`TimelapseRecorder` takes a snapshot each time a
running print's progress reaches a new whole percent (0 to 100, so about 101 pictures),
plus one when it ends. Pictures are scaled down (``width``, default 960 px) so a whole
print loads into the browser quickly for scrubbing (a few MB). Each print gets a folder
under ``root`` with ``NNN.jpg`` frames and ``meta.json``; the oldest prints beyond
``keep`` are deleted.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import re
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

RUNNING = {13}  # printing
ENDED = {8: "stopped", 9: "completed", 14: "error"}
_ID = re.compile(r"^[0-9]{8}-[0-9]{6}-[A-Za-z0-9_.-]{1,80}$")


@dataclass
class TimelapseConfig:
    root: Path = field(
        default_factory=lambda: Path("~/.local/share/pycentauri/timelapse").expanduser()
    )
    enabled: bool = True
    width: int = 960  # pictures are scaled down to this width
    keep: int = 50  # prints kept; older ones are deleted


def valid_id(tid: str) -> bool:
    return bool(_ID.match(tid))


def _shrink(jpeg: bytes, width: int) -> bytes:
    from PIL import Image

    src = Image.open(io.BytesIO(jpeg))
    if src.width <= width:
        return jpeg
    im = src.convert("RGB").resize(
        (width, round(src.height * width / src.width)), Image.Resampling.LANCZOS
    )
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=80, optimize=True)
    return buf.getvalue()


class TimelapseRecorder:
    def __init__(
        self,
        config: TimelapseConfig,
        *,
        snapshot: Callable[[], Awaitable[bytes]],
        now: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self._snapshot = snapshot
        self._now = now
        self._dir: Path | None = None
        self._meta: dict[str, Any] = {}
        self._file: str | None = None
        self._last_pct = -1
        self._busy = False
        self._tasks: set[asyncio.Task[None]] = set()

    # ------------------------------------------------------------ status stream
    def observe(self, st: Any) -> None:
        if not self.config.enabled:
            return
        code = getattr(st, "print_status", None)
        name = getattr(st, "filename", None) or None
        info = getattr(st, "print_info", None)
        pct = getattr(info, "progress", None) if info is not None else None
        if code in ENDED:
            if self._dir is not None:
                self._spawn(self._finish(ENDED[code]))
            self._file = None
            return
        if code not in RUNNING or pct is None:
            return
        if self._dir is None or (name and name != self._file):
            self._start(name or "print")
        p = max(0, min(100, int(pct)))
        if p > self._last_pct and not self._busy:
            self._last_pct = p
            self._busy = True
            self._spawn(self._frame(p, getattr(info, "current_layer", None)))

    def _start(self, name: str) -> None:
        t = self._now()
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", Path(name).stem)[:80] or "print"
        tid = time.strftime("%Y%m%d-%H%M%S", time.localtime(t)) + "-" + safe
        self._dir = self.config.root / tid
        self._file = name
        self._last_pct = -1
        self._meta = {
            "id": tid,
            "file": name,
            "started": t,
            "ended": None,
            "result": None,
            "frames": [],
        }
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            self._write_meta()
        except OSError as err:
            log.warning("timelapse: can't write %s: %r", self._dir, err)
            self._dir = None
        self._prune()

    async def _frame(self, pct: int, layer: Any) -> None:
        try:
            jpeg = await self._snapshot()
            small = await asyncio.to_thread(_shrink, jpeg, self.config.width)
            d = self._dir
            if d is None:
                return
            n = len(self._meta["frames"])
            (d / f"{n:03d}.jpg").write_bytes(small)
            self._meta["frames"].append({"n": n, "pct": pct, "layer": layer, "t": self._now()})
            self._write_meta()
        except Exception as err:
            log.debug("timelapse frame failed: %r", err)
        finally:
            self._busy = False

    async def _finish(self, result: str) -> None:
        if self._dir is None:
            return
        while self._busy:  # the last percent's picture still on its way
            await asyncio.sleep(0.05)
        self._busy = True
        await self._frame(100 if result == "completed" else max(self._last_pct, 0), None)
        self._meta["ended"], self._meta["result"] = self._now(), result
        with contextlib.suppress(OSError):
            self._write_meta()
        self._dir = None

    def _write_meta(self) -> None:
        assert self._dir is not None
        tmp = self._dir / "meta.json.tmp"
        tmp.write_text(json.dumps(self._meta))
        tmp.replace(self._dir / "meta.json")

    def _spawn(self, coro: Awaitable[None]) -> None:
        task: asyncio.Task[None] = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def wait_pending(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def run(self, manager: Any) -> None:
        while True:
            try:
                async for st in manager.printer.watch():
                    self.observe(st)
            except asyncio.CancelledError:
                raise
            except Exception as err:
                log.debug("timelapse waiting for printer: %r", err)
            await asyncio.sleep(5.0)

    # ------------------------------------------------------------ storage
    def _prune(self) -> None:
        prints = sorted(p for p in self.config.root.iterdir() if p.is_dir() and valid_id(p.name))
        for old in prints[: max(0, len(prints) - self.config.keep)]:
            if old != self._dir:
                shutil.rmtree(old, ignore_errors=True)

    def list(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        root = self.config.root
        if not root.is_dir():
            return out
        for d in sorted(root.iterdir(), reverse=True):
            if not (d.is_dir() and valid_id(d.name)):
                continue
            m = self.meta(d.name)
            if m is None:
                continue
            out.append(
                {k: m[k] for k in ("id", "file", "started", "ended", "result")}
                | {
                    "frames": len(m["frames"]),
                    "recording": d == self._dir,
                }
            )
        return out

    def meta(self, tid: str) -> dict[str, Any] | None:
        if not valid_id(tid):
            return None
        try:
            m: dict[str, Any] = json.loads((self.config.root / tid / "meta.json").read_text())
        except (OSError, ValueError):
            return None
        m["recording"] = (self.config.root / tid) == self._dir
        return m

    def frame_path(self, tid: str, n: int) -> Path | None:
        if not valid_id(tid) or not 0 <= n < 1000:
            return None
        p = self.config.root / tid / f"{n:03d}.jpg"
        return p if p.is_file() else None

    def delete(self, tid: str) -> bool:
        if not valid_id(tid) or (self.config.root / tid) == self._dir:
            return False
        d = self.config.root / tid
        if not d.is_dir():
            return False
        shutil.rmtree(d, ignore_errors=True)
        return True
