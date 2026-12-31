"""Spaghetti detection with Obico's detector (opt-in).

`Obico <https://www.obico.io>`_ (formerly The Spaghetti Detective) trained a neural network
that finds failed-print "spaghetti" in webcam pictures. Its detector runs as a small
web service, the ``ml_api`` container of the open-source `obico-server
<https://github.com/TheSpaghettiDetective/obico-server>`_ (AGPL-3.0), which you run
yourself, e.g. with Docker on a home computer. It doesn't take uploads: it downloads the
picture from a URL it's given. So pycentauri keeps each snapshot for a minute at
``/api/obico/frame/<token>.jpg`` and passes that URL; ``image_base`` must be an address of
this server that the detector can reach.

The detector returns boxes with a confidence each. Whether a print is failing is decided
the way Obico's own server does (``backend/lib/prediction.py``, reimplemented here): the
frame's summed confidence is smoothed (exponentially, span 12 frames) and compared, after
taking off a long-term baseline, with thresholds; the first 30 frames of a print count as
safe. ``sensitivity`` scales the score as Obico's "detective sensitivity" does (0.8 low,
1.0 medium, 1.2 high). A score past the warning level warns; past 1.75 times that level it
can pause the print.
"""

from __future__ import annotations

import asyncio
import io
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

# Obico's hyperparameters for its detection model (backend/config/settings.py, FD_1ST_GEN_PARAMS)
EWM_SPAN = 12
ROLLING_WIN_SHORT = 310
ROLLING_WIN_LONG = 7200
THRESHOLD_LOW = 0.38
THRESHOLD_HIGH = 0.78
INIT_SAFE_FRAME_NUM = 30
ROLLING_MEAN_SHORT_MULTIPLE = 3.8
ESCALATING_FACTOR = 1.75
VISUALIZATION_THRESH = 0.2
FRAME_TTL_S = 120.0


@dataclass
class ObicoConfig:
    url: str = ""  # the detector, e.g. http://192.168.1.20:3333
    image_base: str = ""  # this server as the detector reaches it, e.g. http://192.168.1.10:8787
    token: str = ""  # ML_API_TOKEN, if the detector was started with one
    interval_s: float = 10.0
    sensitivity: float = 1.0
    enabled: bool = True


@dataclass
class Prediction:
    """Obico's running score for one printer (current_frame_num restarts with each print)."""

    current_p: float = 0.0
    current_frame_num: int = 0
    lifetime_frame_num: int = 0
    ewm_mean: float = 0.0
    rolling_mean_short: float = 0.0
    rolling_mean_long: float = 0.0

    def update(self, detections: list[Any]) -> None:
        p = sum(float(d[1]) for d in detections)
        alpha = 2 / (EWM_SPAN + 1)
        self.current_p = p
        self.current_frame_num += 1
        self.lifetime_frame_num += 1
        self.ewm_mean = p * alpha + self.ewm_mean * (1 - alpha)
        self.rolling_mean_short = _rolling(
            p, self.rolling_mean_short, self.current_frame_num, ROLLING_WIN_SHORT
        )
        self.rolling_mean_long = _rolling(
            p, self.rolling_mean_long, self.lifetime_frame_num, ROLLING_WIN_LONG
        )

    def failing(self, sensitivity: float, escalating: float = 1.0) -> bool:
        if self.current_frame_num < INIT_SAFE_FRAME_NUM:
            return False
        adj = (self.ewm_mean - self.rolling_mean_long) * sensitivity / escalating
        if adj < THRESHOLD_LOW:
            return False
        if adj > THRESHOLD_HIGH:
            return True
        return (
            adj > (self.rolling_mean_short - self.rolling_mean_long) * ROLLING_MEAN_SHORT_MULTIPLE
        )

    def normalized(self, sensitivity: float) -> float:
        """0 .. 1: how close to failing (Obico's "normalized p"), for display."""
        warn = (self.rolling_mean_short - self.rolling_mean_long) * ROLLING_MEAN_SHORT_MULTIPLE
        warn = min(THRESHOLD_HIGH, max(THRESHOLD_LOW, warn))
        fail = warn * ESCALATING_FACTOR
        p = (self.ewm_mean - self.rolling_mean_long) * sensitivity
        if p > fail:
            return min(1.0, 2 / 3 + (p - fail) / (fail * 3))
        if p > warn:
            return 1 / 3 + (p - warn) / (fail - warn) / 3
        return max(0.0, p / warn / 3)

    def new_print(self) -> None:
        self.current_frame_num = 0
        self.rolling_mean_short = 0.0
        self.ewm_mean = 0.0


def _rolling(p: float, mean: float, count: int, win: int) -> float:
    return mean + (p - mean) / float(win if win <= count else count + 1)


class FrameStore:
    """Snapshots kept for a short while under random tokens, for the detector to fetch."""

    def __init__(
        self, ttl_s: float = FRAME_TTL_S, now: Callable[[], float] = time.monotonic
    ) -> None:
        self._frames: dict[str, tuple[float, bytes]] = {}
        self._ttl = ttl_s
        self._now = now

    def put(self, jpeg: bytes) -> str:
        t = self._now()
        self._frames = {k: v for k, v in self._frames.items() if t - v[0] < self._ttl}
        token = secrets.token_urlsafe(16)
        self._frames[token] = (t, jpeg)
        return token

    def get(self, token: str) -> bytes | None:
        hit = self._frames.get(token)
        if hit is None or self._now() - hit[0] >= self._ttl:
            return None
        return hit[1]


def draw_boxes(jpeg: bytes, detections: list[Any]) -> bytes:
    """The detector's boxes over the snapshot (those above Obico's display threshold)."""
    from PIL import Image, ImageDraw

    im = Image.open(io.BytesIO(jpeg)).convert("RGB")
    d = ImageDraw.Draw(im)
    for det in detections:
        conf, (xc, yc, w, h) = float(det[1]), det[2]
        if conf < VISUALIZATION_THRESH:
            continue
        d.rectangle(
            [xc - w / 2, yc - h / 2, xc + w / 2, yc + h / 2], outline=(230, 40, 230), width=3
        )
        d.text((xc - w / 2 + 4, yc - h / 2 + 2), f"{conf:.2f}", fill=(230, 40, 230))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return buf.getvalue()


class ObicoMonitor:
    """Sends a snapshot to the detector every ``interval_s`` while printing, keeps Obico's
    running score, and raises alarms (through the watchdog)."""

    def __init__(
        self,
        config: ObicoConfig,
        frames: FrameStore,
        *,
        snapshot: Callable[[], Awaitable[bytes]],
        alarm: Callable[[str, str, str, bytes | None, bool], None],
        detect: Callable[[str], Awaitable[list[Any]]] | None = None,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._frames = frames
        self._snapshot = snapshot
        self._alarm = alarm
        self._detect = detect or self._http_detect
        self._now = now
        self.prediction = Prediction()
        self._file: str | None = None
        self._next = 0.0
        self._busy = False
        self._warned = self._paused = False
        self.last_error: str | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def active(self) -> bool:
        return bool(self.config.enabled and self.config.url and self.config.image_base)

    def observe(self, st: Any) -> None:
        if not self.active:
            return
        code = getattr(st, "print_status", None)
        name = getattr(st, "filename", None)
        if code is None or code in (0, 8, 9, 14):
            self._file = None
            return
        if name and name != self._file:
            self._file = name
            self.prediction.new_print()
            self._warned = self._paused = False
        if code != 13 or self._busy:
            return
        t = self._now()
        if t < self._next:
            return
        self._next = t + self.config.interval_s
        self._busy = True
        task = asyncio.ensure_future(self._check())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _http_detect(self, image_url: str) -> list[Any]:
        import httpx

        headers = {"Authorization": f"Bearer {self.config.token}"} if self.config.token else {}
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.get(
                self.config.url.rstrip("/") + "/p/", params={"img": image_url}, headers=headers
            )
            r.raise_for_status()
            return list(r.json().get("detections", []))

    async def _check(self) -> None:
        try:
            frame = await self._snapshot()
            token = self._frames.put(frame)
            url = f"{self.config.image_base.rstrip('/')}/api/obico/frame/{token}.jpg"
            detections = await self._detect(url)
            self.last_error = None
        except Exception as err:
            self.last_error = repr(err)
            log.debug("obico check failed: %r", err)
            return
        finally:
            self._busy = False
        self.prediction.update(detections)
        s = self.config.sensitivity
        name = self._file or "the print"
        pause = self.prediction.failing(s, ESCALATING_FACTOR)
        warn = self.prediction.failing(s)
        if (pause and not self._paused) or (warn and not self._warned):
            pic = None
            try:
                pic = await asyncio.to_thread(draw_boxes, frame, detections)
            except Exception as err:
                log.debug("obico overlay failed: %r", err)
                pic = frame
            if pause:
                self._paused = self._warned = True
            else:
                self._warned = True
            self._alarm(
                "obico-fail" if pause else "obico-warn",
                "Print problem: spaghetti detected"
                if pause
                else "Print problem: possible spaghetti",
                f"{name}: Obico's detector sees what looks like failed print "
                f"(score {100 * self.prediction.normalized(s):.0f} %).",
                pic,
                pause,
            )

    async def wait_pending(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
