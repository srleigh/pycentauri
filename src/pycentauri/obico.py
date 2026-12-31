"""Spaghetti detection with Obico's trained detector, built in.

`Obico <https://www.obico.io>`_ (formerly The Spaghetti Detective) trained a neural network
that finds failed-print "spaghetti" in webcam pictures, and publishes it as an ONNX model
with the open-source `obico-server <https://github.com/TheSpaghettiDetective/obico-server>`_
(AGPL-3.0). pycentauri runs that model itself with onnxruntime (about 0.1 s a picture on a
CPU): the first time the detector is switched on, the model file (about 200 MB) is
downloaded from Obico's GitHub release into ``~/.cache/pycentauri/obico`` (see
:mod:`pycentauri.paths`) and checked
against its published SHA-256. Nothing else to install or start; pictures never leave
your network.

Whether a print is failing is decided the way Obico's own server does
(``backend/lib/prediction.py``, reimplemented here): the frame's summed confidence is
smoothed (exponentially, span 12 frames) and compared, after taking off a long-term
baseline, with thresholds; the first 30 frames of a print count as safe. ``sensitivity``
scales the score as Obico's "detective sensitivity" does (0.8 low, 1.0 medium, 1.2 high).
A score past the warning level warns; past 1.75 times that level it can pause the print.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pycentauri import paths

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


# The model Obico's server uses (ml_api/model/model-weights.onnx.url and .sha256)
MODEL_URL = (
    "https://github.com/TheSpaghettiDetective/obico-server/releases/download/"
    "ml-models-2026-11-23/model-weights-5a6b1be1fa.onnx"
)
MODEL_SHA256 = "0a6ebd8e30dbf6a450c50f9c0a5406f04ba7eb1c99fd5996e888c78bb383b9aa"
DETECT_THRESH = 0.08  # a box counts from this confidence (Obico's ml_api THRESH)
NMS_THRESH = 0.45


@dataclass
class ObicoConfig:
    enabled: bool = True
    interval_s: float = 10.0
    sensitivity: float = 1.0
    model_dir: Path = field(default_factory=lambda: paths.cache_dir() / "obico")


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


class Model:
    """Obico's detector: downloaded once, then run in-process with onnxruntime."""

    def __init__(self, model_dir: Path, url: str = MODEL_URL, sha256: str = MODEL_SHA256) -> None:
        self.path = model_dir / f"obico-{sha256[:12]}.onnx"
        self.url = url
        self.sha256 = sha256
        self.state = "ready" if self.path.exists() else "missing"  # missing/downloading/ready/error
        self.progress = 0.0
        self.error: str | None = None
        self._session: Any = None
        self._lock = asyncio.Lock()

    async def ensure(self) -> bool:
        """Download the model if needed (once; concurrent callers wait). True when ready."""
        if self.path.exists():
            self.state = "ready"
            return True
        async with self._lock:
            if self.path.exists():
                self.state = "ready"
                return True
            self.state, self.progress, self.error = "downloading", 0.0, None
            try:
                await self._download()
                self.state = "ready"
                return True
            except Exception as err:
                self.state, self.error = "error", repr(err)
                log.warning("could not download Obico's model: %r", err)
                return False

    async def _download(self) -> None:
        import httpx

        self.path.parent.mkdir(parents=True, exist_ok=True)
        part = self.path.with_suffix(".part")
        digest = hashlib.sha256()
        async with (
            httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(30, read=120)) as c,
            c.stream("GET", self.url) as r,
        ):
            r.raise_for_status()
            total = int(r.headers.get("content-length") or 0)
            done = 0
            with part.open("wb") as fh:
                async for chunk in r.aiter_bytes(1 << 20):
                    fh.write(chunk)
                    digest.update(chunk)
                    done += len(chunk)
                    self.progress = done / total if total else 0.0
        if digest.hexdigest() != self.sha256:
            part.unlink(missing_ok=True)
            raise ValueError("the downloaded model doesn't match Obico's published checksum")
        part.replace(self.path)

    def detect(self, jpeg: bytes) -> list[list[Any]]:
        """Boxes ``[label, confidence, (xc, yc, w, h)]`` in picture pixels (blocking)."""
        import numpy as np
        from PIL import Image

        if self._session is None:
            import onnxruntime

            opts = onnxruntime.SessionOptions()
            opts.intra_op_num_threads = 2  # leave the rest of the computer alone
            self._session = onnxruntime.InferenceSession(
                str(self.path), opts, providers=["CPUExecutionProvider"]
            )
        sess = self._session
        inp = sess.get_inputs()[0]
        h, w = int(inp.shape[2]), int(inp.shape[3])
        im = Image.open(io.BytesIO(jpeg)).convert("RGB")
        width, height = im.size
        x = np.asarray(im.resize((w, h), Image.Resampling.BILINEAR), dtype=np.float32)
        x = (x.transpose(2, 0, 1)[None] / 255.0).astype(np.float32)
        boxes, confs = sess.run(None, {inp.name: x})[:2]
        return decode(boxes[0, :, 0, :], confs[0].max(axis=1), width, height)


def decode(boxes: Any, conf: Any, width: int, height: int) -> list[list[Any]]:
    """YOLO output (normalised x1, y1, x2, y2 and a confidence per box) to picture boxes,
    keeping those over the threshold and dropping overlaps (non-maximum suppression)."""
    import numpy as np

    keep_mask = conf > DETECT_THRESH
    b, c = boxes[keep_mask], conf[keep_mask]
    order = np.argsort(-c)
    kept: list[int] = []
    area = (b[:, 2] - b[:, 0]) * (b[:, 3] - b[:, 1])
    while order.size:
        i = int(order[0])
        kept.append(i)
        rest = order[1:]
        iw = np.maximum(0.0, np.minimum(b[i, 2], b[rest, 2]) - np.maximum(b[i, 0], b[rest, 0]))
        ih = np.maximum(0.0, np.minimum(b[i, 3], b[rest, 3]) - np.maximum(b[i, 1], b[rest, 1]))
        inter = iw * ih
        iou = inter / np.maximum(area[i] + area[rest] - inter, 1e-12)
        order = rest[iou <= NMS_THRESH]
    out: list[list[Any]] = []
    for i in kept:
        x1, y1, x2, y2 = (float(v) for v in b[i])
        out.append(
            [
                "failure",
                float(c[i]),
                (
                    (x1 + x2) / 2 * width,
                    (y1 + y2) / 2 * height,
                    (x2 - x1) * width,
                    (y2 - y1) * height,
                ),
            ]
        )
    return out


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
        *,
        snapshot: Callable[[], Awaitable[bytes]],
        alarm: Callable[[str, str, str, bytes | None, bool], None],
        detect: Callable[[bytes], list[Any]] | None = None,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.model = Model(config.model_dir)
        self._snapshot = snapshot
        self._alarm = alarm
        self._detect = detect or self.model.detect
        self._own_model = detect is None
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
        return self.config.enabled

    def prepare(self) -> None:
        """Fetch the model in the background if the detector is on and it isn't there yet."""
        if self.config.enabled and self._own_model and self.model.state in ("missing", "error"):
            self._spawn(self.model.ensure())

    def _spawn(self, coro: Any) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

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
        if self._own_model and self.model.state != "ready":
            self.prepare()
            return
        t = self._now()
        if t < self._next:
            return
        self._next = t + self.config.interval_s
        self._busy = True
        self._spawn(self._check())

    async def _check(self) -> None:
        try:
            frame = await self._snapshot()
            detections = await asyncio.to_thread(self._detect, frame)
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
