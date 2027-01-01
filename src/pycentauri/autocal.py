"""Automatic camera calibration: pycentauri moves the printer and finds the points itself.

With the bed empty and the printer idle (and the server started with control enabled),
:class:`AutoCalibrator` does what the manual calibration page asks of a person:

1. turns the light on, homes the axes and lowers the bed out of the way;
2. puts the head at 9 places over the bed and takes a picture at each. The head is the
   only thing that moved, so the per-pixel median of the pictures is the chamber without
   it; in each picture the largest region that differs is the head (with its gantry), and
   its lowest point is the nozzle (:func:`find_nozzle`);
3. parks the head and steps the bed down from near the nozzle, a picture at each step.
   Sharp spots on the plate (its corners and edges, marks, texture) are found and followed
   from picture to picture (:func:`track_bed`); each moves straight down in reality, which
   gives the depth and shows how the lens bends straight lines;
4. solves the camera from the nozzle points and the tracked spots
   (:meth:`pycentauri.vision.Camera.calibrate`), drops points that don't fit and solves
   again (:func:`solve`), and keeps the picture with the bed lowest as the empty chamber.

The point on the head that is found is its lowest visible point, a few mm from the actual
nozzle tip; the camera absorbs that as a small shift, well within the check's margins.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view
from PIL import Image, ImageFilter

from pycentauri.vision import CalObs, Camera

log = logging.getLogger(__name__)

Array = Any
# 9 places, each in its own column (seen from the front, heads in one column overlap),
# over the middle and back of the bed: near the camera, the front of the head's body looks
# lower than the nozzle tip (the camera is above it). The bed's spots cover the front.
HEAD_GRID = [(20.0 + 27.0 * i, (90.0, 230.0, 160.0)[i % 3]) for i in range(9)]
HEAD_STAGE_Z = 230.0  # the bed this far down while the head is photographed
PARK = (250.0, 250.0)  # the head's place while the bed moves
# The bed from right down (the plate seen from above, as the camera sits about at the
# gantry's height) up in 5 mm steps, 250 .. 105 mm: further up the plate turns edge-on
# and the spots simply end. Small steps keep each spot's move between pictures short.
BED_ZS = [250.0 - 5.0 * i for i in range(30)]
WORK_W = 640  # pictures are worked on at this width (any camera resolution behaves alike)
IDLE_CODES = {0, 8, 9}
MAX_STEP = 50.0  # mm per move command
MAX_TRACKS, POINTS_PER_TRACK = 40, 8  # used in the fit


def _gray(jpeg: bytes) -> tuple[Array, Array]:
    rgb, gray, _ = _work(jpeg)
    return rgb, gray


def _work(jpeg: bytes) -> tuple[Array, Array, float]:
    """The picture at WORK_W wide (RGB and grey), and the scale from the original to it."""
    im = Image.open(io.BytesIO(jpeg)).convert("RGB")
    s = min(1.0, WORK_W / im.width)
    if s < 1.0:
        im = im.resize((round(im.width * s), round(im.height * s)), Image.Resampling.BILINEAR)
    rgb = np.asarray(im, dtype=np.float32)
    return rgb, rgb.mean(axis=2), s


# ================================================================= the nozzle
def _components(mask: Array) -> Array:
    """Labels of the 4-connected regions of a (small) boolean mask."""
    h, w = mask.shape
    lab = np.zeros((h, w), dtype=np.int32)
    n = 0
    for y0, x0 in zip(*np.nonzero(mask), strict=True):
        if lab[y0, x0]:
            continue
        n += 1
        stack = [(y0, x0)]
        lab[y0, x0] = n
        while stack:
            y, x = stack.pop()
            for yy, xx in ((y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1)):
                if 0 <= yy < h and 0 <= xx < w and mask[yy, xx] and not lab[yy, xx]:
                    lab[yy, xx] = n
                    stack.append((yy, xx))
    return lab


def _head_regions(rgbs: list[Array], background: Array) -> list[Array | None]:
    """In each picture, the largest region that differs from ``background`` (full size)."""
    h, w = background.shape[:2]
    f = 4  # find the regions at a quarter of the size
    out: list[Array | None] = []
    for rgb in rgbs:
        diff = np.nan_to_num(np.abs(rgb - background).max(axis=2), nan=0.0)
        thr = max(15.0, 5.0 * float(np.median(diff)))
        m = Image.fromarray(((diff > thr) * 255).astype(np.uint8))
        m = m.filter(ImageFilter.MinFilter(3)).filter(ImageFilter.MaxFilter(5))
        full = np.asarray(m) > 127
        small = np.asarray(m.resize((max(1, w // f), max(1, h // f)), Image.Resampling.BOX)) > 40
        lab = _components(small)
        if lab.max() == 0:
            out.append(None)
            continue
        sizes = np.bincount(lab.ravel())
        sizes[0] = 0
        big = Image.fromarray((lab == sizes.argmax()).astype(np.uint8) * 255)
        big_full = np.asarray(big.resize((w, h), Image.Resampling.NEAREST)) > 127
        region = full & Image_dilate(big_full, 3)
        out.append(region if region.sum() >= 30 else None)
    return out


def find_nozzle(pictures: Sequence[bytes]) -> list[tuple[float, float] | None]:
    """The nozzle in each of several pictures that differ only in where the head is: the
    lowest point of the largest region that differs from the chamber without the head.
    The chamber is the per-pixel median of the pictures, then again leaving out where the
    head was found in each (where heads overlap, the first median still holds some)."""
    works = [_work(p) for p in pictures]
    rgbs = [w[0] for w in works]
    scale = works[0][2] if works else 1.0
    stack = np.stack(rgbs)
    regions = _head_regions(rgbs, np.median(stack, axis=0))
    for _ in range(2):
        masked = stack.copy()
        for i, r in enumerate(regions):
            if r is not None:
                masked[i][Image_dilate(r, 8)] = np.nan
        background = np.nanmedian(masked, axis=0)
        background = np.where(np.isnan(background), np.median(stack, axis=0), background)
        regions = _head_regions(rgbs, background)
    out: list[tuple[float, float] | None] = []
    for region in regions:
        if region is None:
            out.append(None)
            continue
        ys, xs = np.nonzero(region)
        # the nozzle hangs in the middle of the head: look for the lowest point only in
        # the middle of the head's lower part (its body's corners can reach lower in a
        # picture taken from the side)
        top = ys.max() - 0.4 * (ys.max() - ys.min())
        lower = ys >= top
        x0, x1 = np.percentile(xs[lower], [30, 70])
        mid = lower & (xs >= x0) & (xs <= x1)
        if mid.sum() < 5:
            mid = lower
        low = ys[mid].max()
        sel = mid & (ys >= low - 3)
        out.append(((float(np.median(xs[sel])) + 0.5) / scale, (float(low) + 0.5) / scale))
    return out


def Image_dilate(mask: Array, px: int) -> Array:
    im = Image.fromarray(mask.astype(np.uint8) * 255).filter(ImageFilter.MaxFilter(2 * px + 1))
    return np.asarray(im) > 127


# ================================================================= the bed
def _box(a: Array, r: int) -> Array:
    """Box filter (sum over a (2r+1) square) by cumulative sums."""
    p = np.pad(a, r + 1, mode="edge").cumsum(0).cumsum(1)
    k = 2 * r + 1
    return p[k:, k:] - p[:-k, k:] - p[k:, :-k] + p[:-k, :-k]


def corners(gray: Array, n: int = 120, min_dist: float = 14.0, border: int = 20) -> Array:
    """Harris corners: the ``n`` strongest, at least ``min_dist`` apart (N x 2, x and y)."""
    gy, gx = np.gradient(gray)
    sxx, syy, sxy = _box(gx * gx, 2), _box(gy * gy, 2), _box(gx * gy, 2)
    h, w = gray.shape
    sxx, syy, sxy = sxx[:h, :w], syy[:h, :w], sxy[:h, :w]
    r = sxx * syy - sxy * sxy - 0.04 * (sxx + syy) ** 2
    r[:border] = r[-border:] = 0
    r[:, :border] = r[:, -border:] = 0
    flat = np.argsort(r.ravel())[::-1][: 40 * n]
    keep: list[tuple[float, float]] = []
    top = r.ravel()[flat[0]] if len(flat) else 0
    for i in flat:
        if r.ravel()[i] < 1e-4 * top:
            break
        y, x = divmod(int(i), w)
        if all((x - a) ** 2 + (y - b) ** 2 >= min_dist**2 for a, b in keep):
            keep.append((float(x), float(y)))
            if len(keep) >= n:
                break
    return np.asarray(keep).reshape(-1, 2)


def _match(img: Array, tpl: Array, x: float, y: float, r: int) -> tuple[float, float, float]:
    """Best normalised cross-correlation of ``tpl`` around (x, y) within ``r`` px."""
    p = tpl.shape[0] // 2
    h, w = img.shape
    x0, y0 = round(x) - r - p, round(y) - r - p
    x1, y1 = round(x) + r + p + 1, round(y) + r + p + 1
    if x0 < 0 or y0 < 0 or x1 > w or y1 > h:
        return x, y, -1.0
    win = sliding_window_view(img[y0:y1, x0:x1], tpl.shape)
    wm = win.mean(axis=(2, 3), keepdims=True)
    ws = win.std(axis=(2, 3))
    t = tpl - tpl.mean()
    ts = tpl.std()
    if ts < 1e-3:
        return x, y, -1.0
    ncc = ((win - wm) * t).mean(axis=(2, 3)) / np.maximum(ws * ts, 1e-6)
    j = np.unravel_index(int(np.argmax(ncc)), ncc.shape)
    return x0 + p + j[1], y0 + p + j[0], float(ncc[j])


def _smooth(gray: Array) -> Array:
    im = Image.fromarray(np.clip(gray, 0, 255).astype(np.uint8))
    return np.asarray(im.filter(ImageFilter.GaussianBlur(1.2)), dtype=np.float32)


def track_bed(
    pictures: Sequence[bytes],
    bed_zs: Sequence[float],
    *,
    patch: int = 12,
    search: int = 36,
    min_score: float = 0.6,
    stats: dict[str, Any] | None = None,
) -> dict[str, list[tuple[float, float, float]]]:
    """Follow sharp spots through pictures of the bed at increasing heights. Returns
    ``{name: [(u, v, bed_z), ...]}`` (in the original pictures' pixels) for spots followed
    through enough pictures that moved. ``stats`` gets how far the spots got, for a message."""
    works = [_work(p) for p in pictures]
    # smoothed a little: a speckled (textured PEI) plate glitters differently from every
    # angle; its coarser pattern is what moves with the plate. Big windows (25 x 25 px)
    # hold enough of that pattern to match.
    grays = [_smooth(w[1]) for w in works]
    scale = works[0][2] if works else 1.0
    pts = corners(grays[0], n=400, min_dist=9.0)
    lengths: list[int] = []
    short: list[list[tuple[float, float, float]]] = []
    lost = {"edge of the picture": 0, "no good match": 0, "didn't move": 0, "partly still": 0}
    tracks: dict[str, list[tuple[float, float, float]]] = {}
    for k, (x, y) in enumerate(pts):
        tr = [(x + 0.5, y + 0.5, float(bed_zs[0]))]
        cx, cy = x, y
        vx = vy = 0.0
        for i in range(1, len(grays)):
            prev = grays[i - 1]
            iy, ix = round(cy), round(cx)
            tpl = prev[iy - patch : iy + patch + 1, ix - patch : ix + patch + 1]
            if tpl.shape != (2 * patch + 1, 2 * patch + 1):
                lost["edge of the picture"] += 1
                break
            # search wide at first, then around where its motion so far says it'll be
            # (a repeating pattern on the plate mustn't make it jump to a neighbour)
            r = search if i == 1 else max(6, search // 3)
            nx, ny, score = _match(grays[i], tpl, cx + vx, cy + vy, r)
            if score < min_score:
                lost["no good match"] += 1
                break
            if (round(nx), round(ny)) == (ix, iy):
                lost["didn't move"] += 1
                break
            if _partly_still(tpl, grays[i], ix, iy, nx, ny, patch):
                lost["partly still"] += 1
                break
            vx, vy = nx - cx, ny - cy
            cx, cy = nx, ny
            tr.append((cx + 0.5, cy + 0.5, float(bed_zs[i])))
        lengths.append(len(tr))
        if len(tr) >= 2 and len(short) < 200:
            short.append([(u / scale, v / scale, z) for u, v, z in tr])
        tr = _steady(tr)
        moved = np.hypot(tr[-1][0] - tr[0][0], tr[-1][1] - tr[0][1]) if len(tr) > 1 else 0.0
        if len(tr) >= 4 and moved >= 8.0:
            tracks[f"spot{k}"] = [(u / scale, v / scale, z) for u, v, z in tr]
    kept = _common_vanishing_point(tracks)
    if stats is not None:
        stats.update(
            spots=len(pts),
            followed_4=sum(n >= 4 for n in lengths),
            lost=lost,
            short=short,
            moving=len(tracks),
            kept=len(kept),
            longest=max(lengths, default=0),
        )
    return kept


def _partly_still(tpl: Array, img: Array, ix: int, iy: int, nx: float, ny: float, p: int) -> bool:
    """Whether part of the window stayed where it was while the rest moved: a false corner
    where the plate's edge crosses something behind it (it slides along the edge), not a
    spot on the plate."""
    jx, jy = round(nx), round(ny)
    if (jx, jy) == (ix, iy):
        return True  # didn't move at all: not on the bed
    h, w = img.shape
    if min(ix, jx) < p or min(iy, jy) < p or max(ix, jx) + p >= w or max(iy, jy) + p >= h:
        return True
    still = np.abs(tpl - img[iy - p : iy + p + 1, ix - p : ix + p + 1])
    moved = np.abs(tpl - img[jy - p : jy + p + 1, jx - p : jx + p + 1])
    return float((still + 10.0 < moved).mean()) > 0.12


def _steady(tr: list[tuple[float, float, float]]) -> list[tuple[float, float, float]]:
    """A spot on the plate moves steadily: cut the track where it turns or jumps (a
    tracker sliding along the plate's edge, or caught by the background)."""
    for i in range(2, len(tr)):
        a = np.subtract(tr[i - 1][:2], tr[i - 2][:2])
        b = np.subtract(tr[i][:2], tr[i - 1][:2])
        na, nb = float(np.hypot(*a)), float(np.hypot(*b))
        if na < 0.3 or nb < 0.3:
            return tr[:i]
        if float(a @ b) / (na * nb) < np.cos(np.radians(25)) or not 0.5 < nb / na < 2.0:
            return tr[:i]
    return tr


def _common_vanishing_point(
    tracks: dict[str, list[tuple[float, float, float]]], tol_deg: float = 4.0
) -> dict[str, list[tuple[float, float, float]]]:
    """Spots on the plate all move straight down, so in the picture their tracks point at
    one vanishing point. Find it by voting (pairs of tracks) and keep the tracks that agree."""
    if len(tracks) < 3:
        return tracks
    names = list(tracks)
    lines, cents, dirs = [], [], []
    for n in names:
        pts = np.asarray([t[:2] for t in tracks[n]])
        c = pts.mean(0)
        d = np.linalg.svd(pts - c)[2][0]
        cents.append(c)
        dirs.append(d)
        lines.append(np.cross([*c, 1.0], [*(c + d), 1.0]))
    cents_a, dirs_a = np.asarray(cents), np.asarray(dirs)

    def agree(vp: Any) -> Any:
        to = vp[:2] / vp[2] - cents_a if abs(vp[2]) > 1e-9 else np.tile(vp[:2], (len(cents_a), 1))
        to /= np.maximum(np.linalg.norm(to, axis=1, keepdims=True), 1e-9)
        cos = np.abs((to * dirs_a).sum(1))
        return cos >= np.cos(np.radians(tol_deg))

    best = np.zeros(len(names), dtype=bool)
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            vp = np.cross(lines[i], lines[j])
            if np.linalg.norm(vp) < 1e-12:
                continue
            ok = agree(vp)
            if ok.sum() > best.sum():
                best = ok
    return {n: tracks[n] for n, ok in zip(names, best, strict=True) if ok}


# ================================================================= solving
def _errors(cam: Camera, obs: Sequence[CalObs], marks: dict[str, tuple[float, float]]) -> Array:
    pts = []
    for o in obs:
        if o.mark is None:
            pts.append([o.x or 0.0, o.y or 0.0, 0.0])
        else:
            mx, my = marks.get(o.mark, (np.nan, np.nan))
            pts.append([mx, my, -o.bed_z])
    p = cam.project(np.asarray(pts, dtype=np.float64))
    return np.nan_to_num(
        np.hypot(p[:, 0] - [o.u for o in obs], p[:, 1] - [o.v for o in obs]), nan=1e4
    )


def solve(
    obs: list[CalObs], width: int, height: int, note: Callable[[str], None] | None = None
) -> tuple[Camera, float, int]:
    """Calibrate, drop points that don't fit (spots that weren't on the plate, a wrong
    head point) and calibrate again. Returns the camera, its RMS error and points kept.

    Nozzle points and plate spots get separate tolerances: the spots (hundreds, sharp)
    fit to a pixel or two, the nozzle tip is found only to a few pixels, and one shared
    tolerance threw every nozzle point out. The 4 best nozzle points are always kept."""
    say = note or (lambda _t: None)
    px = max(1.0, width / WORK_W)  # a working pixel in the camera's pixels
    cam, rms, marks = Camera.calibrate(obs, width, height)
    for _ in range(4):
        err = _errors(cam, obs, marks)
        is_n = np.array([o.mark is None and o.line is None for o in obs])
        en, es = err[is_n], err[~is_n]
        lim_s = max(2.0 * px, 2.5 * float(np.median(es))) if len(es) else np.inf
        lim_n = max(8.0 * px, 2.5 * float(np.median(en))) if len(en) else np.inf
        say(
            "nozzle points off by "
            + ", ".join(f"{e:.1f}" for e in en)
            + f" px (kept up to {lim_n:.1f})"
        )
        best_n = set(np.argsort(np.where(is_n, err, np.inf))[:4].tolist())
        bad_marks = {
            o.mark for o, e in zip(obs, err, strict=True) if o.mark is not None and e > lim_s
        }
        keep = [
            o
            for k, (o, e) in enumerate(zip(obs, err, strict=True))
            if (is_n[k] and (e <= lim_n or k in best_n))
            or (o.mark is not None and o.mark not in bad_marks)
            or (o.line is not None)
        ]
        if len(keep) == len(obs):
            break
        try:
            cam2, rms2, marks2 = Camera.calibrate(keep, width, height)
        except ValueError as err2:
            say(f"dropping points that don't fit failed ({err2}): keeping them")
            break
        obs, cam, rms, marks = keep, cam2, rms2, marks2
    say(f"fit: {rms:.2f} px rms over {len(obs)} points")
    return cam, rms, len(obs)


# ================================================================= the routine
@dataclass
class Progress:
    state: str = "idle"  # idle / running / done / failed
    step: str = ""
    done: int = 0
    total: int = 0
    error: str | None = None
    result: dict[str, Any] = field(default_factory=dict)
    log: list[str] = field(default_factory=list)  # what the printer was asked and did


class AutoCalibrator:
    """Drives the printer through the calibration. ``printer`` needs ``status()``,
    ``snapshot()``, ``home_axes()``, ``move_axes(axis, step)`` and ``set_light(on)``."""

    def __init__(
        self,
        printer: Callable[[], Any],
        *,
        save: Callable[[Camera, float, bytes, tuple[float, ...]], None],
        min_interval_s: float = 2.0,
        settle_s: float = 1.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        keep_dir: Path | None = None,
    ) -> None:
        self._printer = printer
        self._save = save
        self._keep = keep_dir  # the last run's pictures go here, for a closer look
        self._lines: list[str] = []
        self._limits: dict[str, float] = {}
        self._found: list[tuple[float, float] | None] = []
        self._tracks: dict[str, list[tuple[float, float, float]]] = {}
        self._gap = min_interval_s  # the CC2 drops answers to rapid requests
        self._settle = settle_s
        self._sleep = sleep
        self._last = 0.0
        self.progress = Progress()

    async def _req(self, coro_fn: Callable[[], Awaitable[Any]]) -> Any:
        wait = self._last + self._gap - time.monotonic()
        if wait > 0:
            await self._sleep(wait)
        try:
            return await coro_fn()
        finally:
            self._last = time.monotonic()

    async def _position(self) -> tuple[float, float, float]:
        st = await self._req(lambda: self._printer().status())
        c = st.coord
        if not c or len(c) < 3:
            raise RuntimeError("the printer doesn't report its position")
        return float(c[0]), float(c[1]), float(c[2])

    async def _busy_retry(self, call: Callable[[], Awaitable[Any]]) -> Any:
        """A command the printer may refuse with 1009 (busy: still homing or moving): retry."""
        for _ in range(60):
            try:
                return await self._req(call)
            except Exception as err:
                if "error_code=1009" not in str(err):
                    raise
                await self._sleep(3.0)
        raise RuntimeError("the printer stayed busy for 3 minutes")

    async def _wait_idle(self, timeout_s: float = 240.0) -> None:
        """Wait until the printer is idle (machine_status 1, where reported) and still."""
        last = None
        waited = 0.0
        while waited < timeout_s:
            st = await self._req(lambda: self._printer().status())
            ms = ((getattr(st, "raw", None) or {}).get("machine_status") or {}).get("status")
            pos = tuple(st.coord) if st.coord else None
            if pos is not None and pos == last and ms in (None, 1):
                return
            last = pos
            await self._sleep(self._settle + 1.0)
            waited += self._settle + 1.0 + self._gap
        raise RuntimeError("the printer didn't come to rest after homing")

    def _log(self, text: str) -> None:
        """What the printer was asked and did: kept with the pictures (log.txt), for a closer look."""
        line = f"{time.strftime('%H:%M:%S')} {text}"
        log.info("auto-calibration: %s", text)
        self._lines.append(line)
        self.progress.log.append(line)
        if self._keep is not None:
            try:
                with open(self._keep / "log.txt", "a") as fh:
                    fh.write(line + "\n")
            except OSError:
                pass

    async def _settled(self, timeout_s: float = 180.0) -> tuple[float, float, float]:
        """The position once it stops changing (two readings alike, idle where reported)."""
        last = None
        t0 = time.monotonic()
        waited = 0.0
        for _ in range(400):
            st = await self._req(lambda: self._printer().status())
            c = st.coord
            if not c or len(c) < 3:
                raise RuntimeError("the printer doesn't report its position")
            pos = (float(c[0]), float(c[1]), float(c[2]))
            ms = ((getattr(st, "raw", None) or {}).get("machine_status") or {}).get("status")
            if (
                last is not None
                and max(abs(a - b) for a, b in zip(pos, last, strict=True)) < 0.02
                and ms in (None, 1)
            ):
                return pos
            last = pos
            await self._sleep(self._settle)
            waited += self._settle + self._gap
            if waited > timeout_s or (self._gap and time.monotonic() - t0 > timeout_s):
                return pos
        return pos

    async def _move_to(self, axis: str, target: float) -> tuple[float, float, float]:
        """Move one axis to ``target`` in pieces, each checked: how far it really went shows
        a per-command limit (then used for the rest), or an axis that doesn't move."""
        i = "XYZ".index(axis)
        pos = await self._settled()
        limit = self._limits.get(axis, MAX_STEP)
        stuck = 0
        while abs(target - pos[i]) > 0.3:
            step = max(-limit, min(limit, target - pos[i]))

            async def call(s: float = step) -> Any:
                return await self._printer().move_axes(axis, s)

            await self._busy_retry(call)
            new = await self._settled()
            moved = new[i] - pos[i]
            self._log(
                f"move {axis} {step:+.2f}: {axis} {pos[i]:.2f} -> {new[i]:.2f} (moved {moved:+.2f})"
            )
            if abs(moved) < 0.05:
                stuck += 1
                if stuck >= 2:
                    raise RuntimeError(
                        f"the printer doesn't move its {axis} axis (asked for {step:+.1f} mm twice, it stays "
                        f"at {new[i]:.1f}). The pictures link has a log of what it did."
                    )
            else:
                stuck = 0
                if abs(moved) < 0.9 * abs(step):  # it went less far: a limit per command
                    limit = max(1.0, float(int(abs(moved))))
                    self._limits[axis] = limit
                    self._log(f"{axis}: at most {limit:.0f} mm per command from now on")
            pos = new
        return pos

    async def _goto(
        self, x: float | None = None, y: float | None = None, z: float | None = None
    ) -> tuple[float, ...]:
        pos: tuple[float, ...] = await self._settled()
        for axis, target in (("Z", z), ("X", x), ("Y", y)):
            if target is not None and abs(pos["XYZ".index(axis)] - target) > 0.3:
                pos = await self._move_to(axis, target)
        return pos

    async def _picture(self) -> bytes:
        await self._sleep(self._settle)
        return bytes(await self._printer().snapshot())

    def _step(self, text: str) -> None:
        self.progress.step = text
        self.progress.done += 1
        self._log(text)

    async def run(self) -> Progress:
        p = self.progress = Progress(state="running", total=3 + len(HEAD_GRID) + len(BED_ZS) + 1)
        chamber: tuple[bytes, tuple[float, ...]]
        try:
            st = await self._req(lambda: self._printer().status())
            if st.print_status not in IDLE_CODES:
                raise RuntimeError("the printer is busy: calibrate when nothing is printing")
            self._step("turning the light on and homing")
            await self._req(lambda: self._printer().set_light(True))
            self._keep_start()
            self._log("homing")
            await self._busy_retry(lambda: self._printer().home_axes())
            await self._wait_idle()
            self._log(f"homed: at {await self._settled()}")
            await self._goto(z=HEAD_STAGE_Z)
            self._step("lowering the bed")
            heads: list[tuple[bytes, tuple[float, ...]]] = []
            for i, (x, y) in enumerate(HEAD_GRID):
                pos = await self._goto(x=x, y=y)
                heads.append((await self._picture(), pos))
                self._keep_picture(f"head_{i}", *heads[-1])
                self._step(f"photographing the head at X{x:.0f} Y{y:.0f}")
            await self._goto(x=PARK[0], y=PARK[1])
            beds: list[tuple[bytes, tuple[float, ...]]] = []
            for z in BED_ZS:
                pos = await self._goto(z=z)
                beds.append((await self._picture(), pos))
                self._keep_picture(f"bed_z{z:05.1f}", *beds[-1])
                self._step(f"photographing the bed at Z{z:.0f}")
            pos = await self._goto(z=HEAD_STAGE_Z)  # the bed out of view: the empty chamber
            chamber = (await self._picture(), pos)
            self._keep_picture("chamber", *chamber)
            self._step("working out where the camera is")
            p.done = p.total - 1
            self._found, self._tracks = [], {}
            try:
                cam, rms, kept = await asyncio.to_thread(self._solve, heads, beds)
            finally:
                await asyncio.to_thread(self._draw_found, heads, beds)
            self._save(cam, rms, chamber[0], chamber[1])
            p.result = {"rms_px": rms, "lens": cam.k1, "points": kept}
            p.done, p.state = p.total, "done"
        except Exception as err:
            log.warning("auto-calibration failed: %r", err)
            self._log(f"FAILED: {err}")
            p.state, p.error = "failed", str(err) or repr(err)
        return p

    def _draw_found(
        self,
        heads: list[tuple[bytes, tuple[float, ...]]],
        beds: list[tuple[bytes, tuple[float, ...]]],
    ) -> None:
        """found.jpg: every head picture (nozzle found: a red ring), and the first bed picture
        with the spots followed (green trails), for a look at what went wrong."""
        if self._keep is None or not heads:
            return
        try:
            from PIL import ImageDraw

            tiles = []
            for (pic, pos), pt in zip(heads, self._found or [None] * len(heads), strict=False):
                im = Image.open(io.BytesIO(pic)).convert("RGB")
                d = ImageDraw.Draw(im)
                r = max(8, im.width // 60)
                if pt is not None:
                    d.ellipse(
                        (pt[0] - r, pt[1] - r, pt[0] + r, pt[1] + r),
                        outline=(255, 0, 0),
                        width=max(2, r // 3),
                    )
                d.text(
                    (10, 10),
                    f"X{pos[0]:.0f} Y{pos[1]:.0f}" + ("" if pt else "  nozzle not found"),
                    fill=(255, 255, 0),
                )
                tiles.append(im)
            if beds:
                im = Image.open(io.BytesIO(beds[0][0])).convert("RGB")
                d = ImageDraw.Draw(im)
                for tr in getattr(self, "_short", []):
                    d.line([(u, v) for u, v, _ in tr], fill=(255, 60, 60), width=2)
                for tr in self._tracks.values():
                    d.line([(u, v) for u, v, _ in tr], fill=(0, 255, 0), width=2)
                d.text((10, 10), f"bed: {len(self._tracks)} spots followed", fill=(255, 255, 0))
                tiles.append(im)
            tw, th = 480, round(480 * tiles[0].height / tiles[0].width)
            sheet = Image.new("RGB", (tw * 3, th * ((len(tiles) + 2) // 3)))
            for k, im in enumerate(tiles):
                sheet.paste(im.resize((tw, th)), ((k % 3) * tw, (k // 3) * th))
            sheet.save(self._keep / "found.jpg", quality=85)
        except Exception as err:  # a picture for a closer look: never the reason a run fails
            log.debug("auto-calibration: can't draw found.jpg: %r", err)

    def _keep_start(self) -> None:
        if self._keep is None:
            return
        try:
            self._keep.mkdir(parents=True, exist_ok=True)
            for f in self._keep.glob("*"):
                if f.suffix in (".jpg", ".json", ".txt"):
                    f.unlink()
        except OSError as err:
            log.debug("auto-calibration: can't keep pictures: %r", err)

    def _keep_picture(self, name: str, picture: bytes, pos: tuple[float, ...]) -> None:
        if self._keep is None:
            return
        try:
            (self._keep / f"{name}.jpg").write_bytes(picture)
            (self._keep / f"{name}.json").write_text(json.dumps({"position": list(pos)}))
        except OSError as err:
            log.debug("auto-calibration: can't keep %s: %r", name, err)

    def _solve(
        self,
        heads: list[tuple[bytes, tuple[float, ...]]],
        beds: list[tuple[bytes, tuple[float, ...]]],
    ) -> tuple[Camera, float, int]:
        w, h = Image.open(io.BytesIO(heads[0][0])).size
        obs: list[CalObs] = []
        found = find_nozzle([pic for pic, _ in heads])
        self._found = found
        for (_, pos), pt in zip(heads, found, strict=True):
            self._log(
                f"nozzle at X{pos[0]:.0f} Y{pos[1]:.0f}: "
                + (f"({pt[0]:.0f}, {pt[1]:.0f}) px" if pt else "not found")
            )
            if pt is not None:
                obs.append(CalObs(pt[0], pt[1], x=pos[0], y=pos[1], bed_z=pos[2]))
        if len(obs) < 4:
            raise RuntimeError(f"found the head in only {len(obs)} of {len(heads)} pictures")
        stats: dict[str, Any] = {}
        tracks = track_bed([pic for pic, _ in beds], [pos[2] for _, pos in beds], stats=stats)
        if not tracks:
            raise RuntimeError(
                f"couldn't follow any spot on the bed: {stats.get('spots', 0)} spots found in the first "
                f"picture, {stats.get('followed_4', 0)} followed through 4 or more pictures "
                f"(the longest through {stats.get('longest', 0)} of {len(beds)}), "
                f"{stats.get('moving', 0)} of them moving with the bed; lost at: {stats.get('lost')}. "
                "Is the light on and the plate in view?"
            )
        # the 40 longest tracks, 8 points each at most: plenty for the fit, and its cost grows
        # quickly with every spot (each has its own unknown place on the bed)
        for name, tr in sorted(tracks.items(), key=lambda kv: -len(kv[1]))[:MAX_TRACKS]:
            idx = np.unique(
                np.linspace(0, len(tr) - 1, min(len(tr), POINTS_PER_TRACK)).round().astype(int)
            )
            obs += [CalObs(tr[i][0], tr[i][1], bed_z=tr[i][2], mark=name) for i in idx]
        self._short = stats.pop("short", [])
        self._log(f"plate spots: {stats}")
        self._tracks = tracks
        cam, rms, kept = solve(obs, w, h, note=self._log)
        return cam, rms, kept
