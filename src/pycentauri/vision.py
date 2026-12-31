"""Camera check of a running print against its G-code (opt-in; ``pip install "pycentauri[vision]"``).

The printer knows exactly what should be on the bed at every moment: the G-code. This
module projects the part's outline at the current height into the webcam picture and
compares it with what the camera sees, against a picture of the empty bed taken when
the print starts:

- **missing**: the share of the expected outline where the camera sees nothing new. A
  part that has come off the bed, fallen over or shifted leaves the outline empty;
- **extra**: new material where nothing should be (spaghetti, a blob, a fallen part),
  as a share of the bed's area in the picture.

The camera's position comes from a one-time calibration: the four bed corners and the
nozzle tip at a few known positions, clicked in snapshots (at least six points, not all
on the bed). From them :meth:`Camera.calibrate` finds the 3 x 4 projection matrix (the
direct linear transform), so any printer coordinate can be drawn into the picture. The
print head and the gantry move through the picture, so a box round the nozzle and the
gantry's band are left out of both measures.

Pure functions here (G-code reading, calibration, rendering, comparison); the server
side that schedules checks and raises alarms is :class:`VisionMonitor`.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

log = logging.getLogger(__name__)

# numpy arrays (mypy reads numpy as Any: its newest stubs need Python 3.12 syntax)
FloatArray = Any
BoolArray = Any

BED_MM = (256.0, 256.0)  # Centauri Carbon 1 and 2: the bed's corners are (0,0) .. (256,256)
WORK_WIDTH = 320  # pictures are compared at this width (pixels)
# slicers' names for the outermost wall, the part's visible outline
OUTER_TYPES = ("external perimeter", "outer wall", "wall-outer", "perimeter_external")
LAYER_STEP_MM = 1.0  # the outline is drawn every this many mm of height


# ================================================================= G-code
@dataclass
class Toolpath:
    """The part's outline, layer by layer: ``layers`` is a list of ``(z, segments)`` with
    ``segments`` an N x 4 array of ``x0, y0, x1, y1`` (mm), kept every ``LAYER_STEP_MM``.
    ``layer_z`` holds every layer's height, so a layer number maps to a height."""

    layers: list[tuple[float, FloatArray]]
    layer_z: list[float]

    def z_of_layer(self, layer: int) -> float | None:
        if not self.layer_z:
            return None
        i = min(max(layer, 1), len(self.layer_z)) - 1
        return self.layer_z[i]

    def upto(self, z: float) -> Iterable[tuple[float, FloatArray]]:
        for lz, seg in self.layers:
            if lz <= z + 1e-6:
                yield lz, seg

    @property
    def top(self) -> float:
        return self.layer_z[-1] if self.layer_z else 0.0


def parse_gcode(lines: Iterable[str], *, step_mm: float = LAYER_STEP_MM) -> Toolpath:
    """Read the outer walls from G-code (PrusaSlicer, OrcaSlicer, ElegooSlicer). Falls back
    to every extrusion if the file has no ``;TYPE:`` comments."""
    x = y = z = 0.0
    e = 0.0
    rel_e = False
    kind = ""
    have_types = False
    by_z: dict[float, list[tuple[float, float, float, float]]] = {}
    all_by_z: dict[float, list[tuple[float, float, float, float]]] = {}
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if line[0] == ";":
            low = line.lower()
            if low.startswith(";type:"):
                have_types = True
                kind = low[6:].strip()
            continue
        code = line.split(";", 1)[0].split()
        if not code:
            continue
        cmd = code[0].upper()
        if cmd == "M83":
            rel_e = True
        elif cmd == "M82":
            rel_e = False
        elif cmd == "G92":
            for w in code[1:]:
                if w[0] in "Ee":
                    e = float(w[1:])
        elif cmd in ("G0", "G1"):
            nx, ny, nz, de = x, y, z, 0.0
            for w in code[1:]:
                k, v = w[0].upper(), w[1:]
                try:
                    if k == "X":
                        nx = float(v)
                    elif k == "Y":
                        ny = float(v)
                    elif k == "Z":
                        nz = float(v)
                    elif k == "E":
                        ev = float(v)
                        de = ev if rel_e else ev - e
                        if not rel_e:
                            e = ev
                except ValueError:
                    continue
            if de > 0 and (nx != x or ny != y):
                seg = (x, y, nx, ny)
                key = round(nz, 3)
                all_by_z.setdefault(key, []).append(seg)
                if any(t in kind for t in OUTER_TYPES):
                    by_z.setdefault(key, []).append(seg)
            x, y, z = nx, ny, nz
    src = by_z if have_types and by_z else all_by_z
    layer_z = sorted(all_by_z)
    layers: list[tuple[float, FloatArray]] = []
    next_z = -1.0
    zs = sorted(src)
    for i, lz in enumerate(zs):
        if lz >= next_z or i == len(zs) - 1:
            layers.append((lz, np.asarray(src[lz], dtype=np.float64)))
            next_z = lz + step_mm
    return Toolpath(layers, layer_z)


# ================================================================= the camera
@dataclass
class Camera:
    """A pinhole camera: ``P`` is the 3 x 4 matrix taking printer coordinates (mm) to
    pixels of a ``width`` x ``height`` picture."""

    P: list[list[float]]
    width: int
    height: int

    def matrix(self, scale: float = 1.0) -> FloatArray:
        m = np.asarray(self.P, dtype=np.float64).copy()
        m[:2] *= scale
        return m

    def project(self, pts: FloatArray, scale: float = 1.0) -> FloatArray:
        """N x 3 printer points -> N x 2 pixels (points behind the camera get NaN)."""
        m = self.matrix(scale)
        h = np.c_[pts, np.ones(len(pts))] @ m.T
        w = h[:, 2:3]
        out = h[:, :2] / np.where(np.abs(w) < 1e-9, np.nan, w)
        out[w[:, 0] <= 0] = np.nan
        return out

    @classmethod
    def calibrate(
        cls,
        world: Sequence[Sequence[float]],
        image: Sequence[Sequence[float]],
        width: int,
        height: int,
    ) -> tuple[Camera, float]:
        """Fit the camera to >= 6 point pairs (printer mm -> pixels), not all in one plane.
        Returns the camera and the RMS reprojection error in pixels."""
        X = np.asarray(world, dtype=np.float64)
        u = np.asarray(image, dtype=np.float64)
        if len(X) < 6 or len(X) != len(u):
            raise ValueError("calibration needs at least 6 point pairs")
        if np.linalg.matrix_rank(np.c_[X, np.ones(len(X))]) < 4:
            raise ValueError("calibration points are all in one plane: add points above the bed")
        # normalise both sides (Hartley), solve A p = 0 by SVD, undo the normalisation
        cx, cu = X.mean(0), u.mean(0)
        sx = math.sqrt(3) / max(np.sqrt(((X - cx) ** 2).sum(1)).mean(), 1e-9)
        su = math.sqrt(2) / max(np.sqrt(((u - cu) ** 2).sum(1)).mean(), 1e-9)
        T = np.diag([sx, sx, sx, 1.0])
        T[:3, 3] = -sx * cx
        U = np.diag([su, su, 1.0])
        U[:2, 2] = -su * cu
        Xn = np.c_[X, np.ones(len(X))] @ T.T
        un = np.c_[u, np.ones(len(u))] @ U.T
        rows = []
        for (a, b, c, d), (p, q, _) in zip(Xn, un, strict=True):
            rows.append([a, b, c, d, 0, 0, 0, 0, -p * a, -p * b, -p * c, -p * d])
            rows.append([0, 0, 0, 0, a, b, c, d, -q * a, -q * b, -q * c, -q * d])
        _, _, vt = np.linalg.svd(np.asarray(rows))
        Pn = vt[-1].reshape(3, 4)
        P = np.linalg.inv(U) @ Pn @ T
        P /= np.linalg.norm(P[2, :3])
        if (np.c_[X, np.ones(len(X))] @ P[2]).mean() < 0:  # points in front of the camera
            P = -P
        cam = cls(P.tolist(), int(width), int(height))
        err = cam.project(X) - u
        rms = float(np.sqrt(np.nanmean((err**2).sum(1))))
        return cam, rms

    def save(self, path: Path, rms: float | None = None) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**asdict(self), "rms_px": rms}, indent=1))

    @classmethod
    def load(cls, path: Path) -> Camera:
        d = json.loads(path.read_text())
        return cls(d["P"], int(d["width"]), int(d["height"]))


# ================================================================= rendering
def _poly(draw: ImageDraw.ImageDraw, pts: FloatArray, fill: int) -> None:
    pts = pts[~np.isnan(pts).any(1)]
    if len(pts) >= 3:
        hull = _convex_hull(pts)
        draw.polygon([tuple(p) for p in hull], fill=fill)


def _convex_hull(pts: FloatArray) -> list[tuple[float, float]]:
    p = sorted({(float(a), float(b)) for a, b in pts})
    if len(p) <= 2:
        return p

    def cross(o: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list[tuple[float, float]] = []
    for q in p:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], q) <= 0:
            lower.pop()
        lower.append(q)
    upper: list[tuple[float, float]] = []
    for q in reversed(p):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], q) <= 0:
            upper.pop()
        upper.append(q)
    return lower[:-1] + upper[:-1]


def _box(x0: float, x1: float, y0: float, y1: float, z0: float, z1: float) -> FloatArray:
    return np.array(
        [[x, y, z] for x in (x0, x1) for y in (y0, y1) for z in (z0, z1)], dtype=np.float64
    )


def work_size(cam: Camera) -> tuple[int, int, float]:
    s = WORK_WIDTH / cam.width
    return WORK_WIDTH, max(1, round(cam.height * s)), s


def bed_mask(cam: Camera) -> BoolArray:
    w, h, s = work_size(cam)
    im = Image.new("L", (w, h), 0)
    _poly(ImageDraw.Draw(im), cam.project(_box(0, BED_MM[0], 0, BED_MM[1], 0, 0), s), 255)
    return np.asarray(im) > 127


def head_mask(cam: Camera, head: Sequence[float] | None) -> BoolArray:
    """The print head round the nozzle and the gantry across the bed at its height."""
    w, h, s = work_size(cam)
    im = Image.new("L", (w, h), 0)
    if head is not None:
        hx, hy, hz = head
        d = ImageDraw.Draw(im)
        _poly(d, cam.project(_box(hx - 40, hx + 40, hy - 40, hy + 40, hz - 4, hz + 90), s), 255)
        _poly(d, cam.project(_box(-20, BED_MM[0] + 20, hy - 30, hy + 30, hz + 15, hz + 90), s), 255)
    return np.asarray(im) > 127


def expected_mask(cam: Camera, path: Toolpath, z: float, *, wall_mm: float = 1.2) -> BoolArray:
    """Where the part's outline up to height ``z`` appears in the picture (work size)."""
    w, h, s = work_size(cam)
    im = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(im)
    for lz, seg in path.upto(z):
        if not len(seg):
            continue
        a = cam.project(np.c_[seg[:, 0], seg[:, 1], np.full(len(seg), lz)], s)
        b = cam.project(np.c_[seg[:, 2], seg[:, 3], np.full(len(seg), lz)], s)
        # line width: how big a wall's thickness (and a layer step) looks there
        up = cam.project(
            np.c_[seg[:, 0], seg[:, 1], np.full(len(seg), lz + max(wall_mm, LAYER_STEP_MM))], s
        )
        px = np.nan_to_num(np.sqrt(((up - a) ** 2).sum(1)), nan=1.0)
        width = max(1, round(float(np.median(px)))) if len(px) else 1
        for p, q in zip(a, b, strict=True):
            if not (np.isnan(p).any() or np.isnan(q).any()):
                d.line([tuple(p), tuple(q)], fill=255, width=width)
    return np.asarray(im) > 127


# ================================================================= comparing
def _work_image(jpeg: bytes, cam: Camera) -> Image.Image:
    w, h, _ = work_size(cam)
    return Image.open(io.BytesIO(jpeg)).convert("RGB").resize((w, h), Image.Resampling.BILINEAR)


def foreground(
    frame: Image.Image,
    reference: Image.Image,
    region: BoolArray,
    norm: BoolArray | None = None,
    *,
    min_diff: float = 28.0,
) -> BoolArray:
    """What has changed since the reference picture, inside ``region``: both pictures are
    blurred and evened out for brightness first (over ``norm``: bed the part doesn't
    cover), then differenced per colour channel."""
    f = frame.filter(ImageFilter.GaussianBlur(1.2))
    r = reference.filter(ImageFilter.GaussianBlur(1.2))
    fa = np.asarray(f, dtype=np.float64)
    ra = np.asarray(r, dtype=np.float64)
    nm = norm if norm is not None and norm.sum() > 100 else region
    if nm.any():  # even out the exposure
        fa *= ra[nm].mean() / max(fa[nm].mean(), 1.0)
    diff = np.abs(fa - ra).max(axis=2)
    thr = max(min_diff, 3.0 * float(np.median(diff[region])) if region.any() else min_diff)
    m = Image.fromarray(((diff > thr) & region).astype(np.uint8) * 255)
    m = m.filter(ImageFilter.MinFilter(3)).filter(
        ImageFilter.MaxFilter(5)
    )  # specks out, gaps closed
    return np.asarray(m) > 127


@dataclass
class VisionResult:
    expected_px: int
    missing: float  # share of the expected outline not seen
    top_missing: (
        float  # the same for the newest part only (the top band): a part that stopped growing
    )
    extra: float  # new material outside the expected part, share of the bed's area
    overlay: bytes = field(repr=False, default=b"")


def _dilate(mask: BoolArray, px: int) -> BoolArray:
    im = Image.fromarray(mask.astype(np.uint8) * 255).filter(ImageFilter.MaxFilter(2 * px + 1))
    return np.asarray(im) > 127


def check(
    cam: Camera,
    path: Toolpath,
    z: float,
    frame: bytes,
    reference: bytes,
    head: Sequence[float] | None = None,
    ref_head: Sequence[float] | None = None,
    *,
    overlay: bool = True,
) -> VisionResult:
    """Compare one snapshot with the G-code at height ``z``. ``head`` and ``ref_head`` are
    the nozzle's positions when the snapshot and the reference were taken: the head is
    left out of the comparison at both."""
    fr, rf = _work_image(frame, cam), _work_image(reference, cam)
    bed = bed_mask(cam)
    exp = expected_mask(cam, path, z)
    away = head_mask(cam, head) | head_mask(cam, ref_head)
    region = _dilate(bed | exp, 3) & ~away
    near = _dilate(exp, 6)
    fg = foreground(fr, rf, region, bed & ~near & ~away)
    want = exp & ~away
    band = max(5.0, 0.15 * z)
    top = want & ~expected_mask(cam, path, z - band) if z - band > 0 else want
    n = int(want.sum())
    seen = _dilate(fg, 2)
    missing = float((want & ~seen).sum() / n) if n else 0.0
    nt = int(top.sum())
    top_missing = float((top & ~seen).sum() / nt) if nt >= 15 else 0.0
    bed_px = max(int((bed & ~away).sum()), 1)
    extra = float((fg & ~near).sum() / bed_px)
    pic = b""
    if overlay:
        ov = fr.copy().convert("RGB")
        a = np.asarray(ov).copy()
        a[exp] = (0.5 * a[exp] + [0, 110, 0]).astype(np.uint8)
        a[want & ~seen] = [230, 40, 40]
        a[fg & ~near] = [230, 40, 230]
        a[away] = (0.6 * a[away]).astype(np.uint8)
        buf = io.BytesIO()
        Image.fromarray(a).resize((cam.width, cam.height), Image.Resampling.NEAREST).save(
            buf, "JPEG", quality=85
        )
        pic = buf.getvalue()
    return VisionResult(n, missing, top_missing, extra, pic)


def bed_preview(cam: Camera, frame: bytes) -> bytes:
    """The bed's outline and a 32 mm grid drawn over a snapshot: shows at a glance
    whether a calibration is right."""
    im = Image.open(io.BytesIO(frame)).convert("RGB")
    d = ImageDraw.Draw(im)
    for v in np.arange(0, BED_MM[0] + 1, 32):
        for a, b in (((v, 0), (v, BED_MM[1])), ((0, v), (BED_MM[0], v))):
            p = cam.project(np.array([[a[0], a[1], 0.0], [b[0], b[1], 0.0]]))
            if not np.isnan(p).any():
                d.line([tuple(p[0]), tuple(p[1])], fill=(60, 230, 90), width=2)
    corners = cam.project(_box(0, BED_MM[0], 0, BED_MM[1], 0, 0))
    for p in corners:
        if not np.isnan(p).any():
            d.ellipse([p[0] - 5, p[1] - 5, p[0] + 5, p[1] + 5], outline=(255, 220, 0), width=2)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return buf.getvalue()


# ================================================================= the monitor
@dataclass
class VisionConfig:
    calibration: Path
    interval_s: float = 60.0
    consecutive: int = 3  # bad checks in a row before an alarm
    missing_limit: float = 0.6  # share of the outline not seen
    top_missing_limit: float = 0.7  # share of the top band not seen
    extra_limit: float = 0.02  # new material outside the part, share of the bed
    min_z_mm: float = 2.0  # start checking once the part is this tall
    debug_dir: Path | None = None
    enabled: bool = True


# states before the first layer: the bed is still empty
_EMPTY_BED = {1, 15, 16, 18, 19, 20, 21}


class VisionMonitor:
    """Feeds on status updates (from :class:`~pycentauri.watchdog.PrintWatchdog`) and checks
    a snapshot against the G-code every ``interval_s`` while printing."""

    def __init__(
        self,
        config: VisionConfig,
        *,
        snapshot: Callable[[], Awaitable[bytes]],
        fetch_gcode: Callable[[str], Awaitable[Iterable[str]]],
        alarm: Callable[[str, str, str, bytes | None], None],
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._snapshot = snapshot
        self._fetch = fetch_gcode
        self._alarm = alarm
        self._now = now
        self.camera: Camera | None = None
        self._file: str | None = None
        self._path: Toolpath | None = None
        self._reference: bytes | None = None
        self._ref_head: tuple[float, ...] | None = None
        self._ref_pending = False
        self._next = 0.0
        self._bad = {"missing": 0, "extra": 0}
        self._busy = False
        self._tasks: set[asyncio.Task[None]] = set()
        self.last: VisionResult | None = None
        self.reload()

    def _spawn(self, coro: Awaitable[None], name: str) -> None:
        task: asyncio.Task[None] = asyncio.ensure_future(coro)
        task.set_name(name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def wait_pending(self) -> None:
        """Wait for G-code loading, reference pictures and checks in flight (tests)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    def reload(self) -> None:
        try:
            self.camera = Camera.load(self.config.calibration)
        except (OSError, ValueError, KeyError):
            self.camera = None

    def observe(self, st: Any) -> None:
        if self.camera is None or not self.config.enabled:
            return
        code = getattr(st, "print_status", None)
        name = getattr(st, "filename", None)
        if code in (0, 8, 9, 14) or code is None:
            self._file = None
            return
        if name and name != self._file:  # a new print
            self._file, self._path, self._reference, self._ref_head = name, None, None, None
            self._bad = {"missing": 0, "extra": 0}
            self._spawn(self._load(name), "pycentauri-vision-gcode")
            # an empty bed now? (heating, levelling, or the first layer not reached)
            info = getattr(st, "print_info", None)
            layer = getattr(info, "current_layer", None) if info is not None else None
            if code in _EMPTY_BED or (code == 13 and (layer or 0) <= 1):
                self._ref_pending = True
        info = getattr(st, "print_info", None)
        layer = getattr(info, "current_layer", None) if info is not None else None
        coord = getattr(st, "coord", None)
        if self._ref_pending and (code in _EMPTY_BED or (code == 13 and (layer or 0) <= 1)):
            self._ref_pending = False
            self._spawn(
                self._take_reference(tuple(coord) if coord else None), "pycentauri-vision-ref"
            )
        if code != 13 or self._path is None or self._reference is None or self._busy:
            return
        t = self._now()
        if t < self._next:
            return
        self._next = t + self.config.interval_s
        z = float(coord[2]) if coord else (self._path.z_of_layer(layer) if layer else None)
        if z is None or z < self.config.min_z_mm:
            return
        self._busy = True
        self._spawn(self._check(z, tuple(coord) if coord else None), "pycentauri-vision-check")

    async def _load(self, name: str) -> None:
        try:
            lines = await self._fetch(name)
            self._path = await asyncio.to_thread(parse_gcode, lines)
            log.info("vision: read %s (%d layers)", name, len(self._path.layer_z))
        except Exception as err:
            log.warning("vision: could not read %s: %r", name, err)

    async def _take_reference(self, head: tuple[float, ...] | None) -> None:
        try:
            self._reference = await self._snapshot()
            self._ref_head = head
        except Exception as err:
            log.debug("vision: no reference picture: %r", err)

    async def _check(self, z: float, head: tuple[float, ...] | None) -> None:
        assert self.camera is not None and self._path is not None and self._reference is not None
        self._busy = True
        try:
            frame = await self._snapshot()
            res = await asyncio.to_thread(
                check, self.camera, self._path, z, frame, self._reference, head, self._ref_head
            )
        except Exception as err:
            log.debug("vision check failed: %r", err)
            return
        finally:
            self._busy = False
        self.last = res
        self._save_debug(z, head, frame, res)
        cfg = self.config
        for kind, bad in (
            (
                "missing",
                (res.missing > cfg.missing_limit or res.top_missing > cfg.top_missing_limit)
                and res.expected_px >= 30,
            ),
            ("extra", res.extra > cfg.extra_limit),
        ):
            self._bad[kind] = self._bad[kind] + 1 if bad else 0
            if self._bad[kind] == cfg.consecutive:
                name = self._file or "the print"
                if kind == "missing":
                    self._alarm(
                        "vision-missing",
                        "Print problem: part not where it should be",
                        f"{name}: at {z:.0f} mm the camera sees {100 * (1 - res.missing):.0f} % of the part's "
                        f"outline and {100 * (1 - res.top_missing):.0f} % of its newest layers. It may have "
                        "come off the bed, shifted or stopped growing.",
                        res.overlay,
                    )
                else:
                    self._alarm(
                        "vision-extra",
                        "Print problem: plastic where there should be none",
                        f"{name}: new material over {100 * res.extra:.1f} % of the bed, away from the "
                        f"part, at {z:.0f} mm. Spaghetti or a loose part?",
                        res.overlay,
                    )

    def _save_debug(
        self, z: float, head: tuple[float, ...] | None, frame: bytes, res: VisionResult
    ) -> None:
        d = self.config.debug_dir
        if d is None:
            return
        try:
            d.mkdir(parents=True, exist_ok=True)
            stem = time.strftime("%Y%m%d-%H%M%S")
            (d / f"{stem}-frame.jpg").write_bytes(frame)
            (d / f"{stem}-overlay.jpg").write_bytes(res.overlay)
            ref = d / f"reference-{Path(self._file or 'print').stem}.jpg"
            if self._reference is not None and not ref.exists():
                ref.write_bytes(self._reference)
            (d / f"{stem}.json").write_text(
                json.dumps(
                    {
                        "file": self._file,
                        "z": z,
                        "head": head,
                        "ref_head": self._ref_head,
                        "expected_px": res.expected_px,
                        "missing": res.missing,
                        "top_missing": res.top_missing,
                        "extra": res.extra,
                    }
                )
            )
        except OSError as err:
            log.debug("vision: debug save failed: %r", err)
