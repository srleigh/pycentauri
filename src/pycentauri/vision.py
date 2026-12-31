"""Camera check of a running print against its G-code (part of the print watchdog).

The printer knows exactly what should be on the bed at every moment: the G-code. This
module draws the part's outline at the current height into the webcam picture and
compares it with what the camera sees:

- **missing**: the share of the expected outline where the camera sees nothing new, and
  the same for the newest layers. A part that has come off the bed, fallen over, shifted
  or stopped growing leaves the outline empty;
- **extra**: new material where nothing should be (spaghetti, a blob, a fallen part).

On the Centauri Carbon the nozzle stays at one height and the bed moves down as the print
grows, so the camera (fixed to the frame) sees a moving bed: everything here works in
*frame coordinates*, z measured from the nozzle's plane (see :func:`frame_z`). "Nothing
new" is judged against empty-bed pictures taken in the first layers, with the bed moved
in the picture from where it was then to where it is now, plus a picture of the empty
chamber with the bed lowered (kept with the calibration) for what the bed hid then.

The camera comes from a one-time calibration (:meth:`Camera.calibrate`): the nozzle tip
clicked at a few places (one plane), marks on the bed clicked at several bed heights (the
depth), and optionally points along straight edges (the lens). It fits a 3 x 4 projection
and the wide lens's radial distortion. The print head and its gantry move through the
picture, so they are left out of both measures.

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

BED_MM = (256.0, 256.0)  # Centauri Carbon 1 and 2: the print area is (0,0) .. (256,256)
PLATE_MARGIN_MM = 20.0  # the plate's edge is somewhere this far beyond the print area
WORK_WIDTH = 320  # pictures are compared at this width (pixels)
# slicers' names for the outermost wall, the part's visible outline
OUTER_TYPES = ("external perimeter", "outer wall", "wall-outer", "perimeter_external")
LAYER_STEP_MM = 1.0  # the outline is drawn every this many mm of height
MAX_REFS = 3  # empty-bed pictures taken in the first layers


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
# Coordinates: the Centauri Carbon lowers its bed as the print grows while the nozzle
# stays at one height, so the camera (fixed to the frame) sees the world in *frame*
# coordinates: x and y as the printer's, and z measured from the nozzle's plane, upwards.
# A point printed at height h, with the bed now at the printer's z, is at frame z = h - z;
# the bed's surface is at -z; the nozzle tip always at 0.


def frame_z(height: float | FloatArray, bed_z: float) -> float | FloatArray:
    return height - bed_z


@dataclass
class CalObs:
    """One clicked point for calibration: the nozzle tip (``x``, ``y`` the printer's
    position, frame z 0), a mark on the bed (``mark`` its name, position unknown;
    ``bed_z`` the printer's z at the time, so it is at frame z ``-bed_z``), or a point on
    a straight edge (``line`` its name): those must line up once the lens is undone."""

    u: float
    v: float
    x: float | None = None
    y: float | None = None
    bed_z: float = 0.0
    mark: str | None = None
    line: str | None = None  # a point on a straight edge (a rail, a post): only the lens uses it

    @property
    def fz(self) -> float:
        return 0.0 if self.mark is None else -self.bed_z


@dataclass
class Camera:
    """A camera: ``P`` is the 3 x 4 matrix taking frame coordinates (mm) to pixels of a
    ``width`` x ``height`` picture for an ideal (pinhole) lens; ``k1`` bends that for a wide
    lens (radial distortion about the picture's centre, radius 1 at its corners; see
    :meth:`distort`)."""

    P: list[list[float]]
    width: int
    height: int
    k1: float = 0.0

    def matrix(self, scale: float = 1.0) -> FloatArray:
        m = np.asarray(self.P, dtype=np.float64).copy()
        m[:2] *= scale
        return m

    def _centre(self, scale: float) -> tuple[FloatArray, float]:
        c = np.array([self.width * scale / 2, self.height * scale / 2])
        return c, float(np.hypot(*c))

    # The lens: the division model (ideal = c + d / (1 + k1 * rho^2), with d the offset from
    # the picture's centre c and rho = |d| over the half diagonal). k1 < 0 for a wide lens.

    def distort(self, p: FloatArray, scale: float = 1.0) -> FloatArray:
        """Ideal-lens pixels -> the camera's pixels."""
        if self.k1 == 0.0:
            return p
        c, r0 = self._centre(scale)
        d = (p - c) / r0
        r = np.sqrt((d**2).sum(1))
        k = self.k1
        disc = 1 - 4 * k * r**2
        with np.errstate(invalid="ignore", divide="ignore"):
            rho = np.where(
                r < 1e-12, 0.0, (1 - np.sqrt(np.maximum(disc, 0))) / (2 * k * np.maximum(r, 1e-12))
            )
        out = c + d * np.where(r < 1e-12, 1.0, rho / np.maximum(r, 1e-12))[:, None] * r0
        out[disc < 0] = np.nan
        return out

    def undistort(self, q: FloatArray, scale: float = 1.0) -> FloatArray:
        """The camera's pixels -> ideal-lens pixels."""
        if self.k1 == 0.0:
            return q
        c, r0 = self._centre(scale)
        d = q - c
        f = 1 + self.k1 * ((d**2).sum(1) / r0**2)
        out = c + d / np.where(np.abs(f) < 1e-6, 1e-6, f)[:, None]
        out[f <= 0.05] = np.nan
        return out

    def project(self, pts: FloatArray, scale: float = 1.0) -> FloatArray:
        """N x 3 frame points -> N x 2 pixels (points behind the camera get NaN)."""
        m = self.matrix(scale)
        h = np.c_[pts, np.ones(len(pts))] @ m.T
        w = h[:, 2:3]
        out = h[:, :2] / np.where(np.abs(w) < 1e-9, np.nan, w)
        out[w[:, 0] <= 0] = np.nan
        return self.distort(out, scale)

    def plane_point(self, q: FloatArray, fz: float, scale: float = 1.0) -> FloatArray:
        """Pixels -> the x, y where their rays meet the horizontal plane at frame z ``fz``."""
        m = self.matrix(scale)
        Hm = np.c_[m[:, 0], m[:, 1], m[:, 2] * fz + m[:, 3]]
        p = self.undistort(q, scale)
        xy = np.c_[p, np.ones(len(p))] @ np.linalg.inv(Hm).T
        return xy[:, :2] / xy[:, 2:3]

    @classmethod
    def calibrate(
        cls, obs: Sequence[CalObs], width: int, height: int
    ) -> tuple[Camera, float, dict[str, tuple[float, float]]]:
        """Fit the camera to the nozzle tip at >= 4 places and marks on the bed, each seen
        at >= 2 bed heights. Returns the camera, the RMS error in pixels and where the
        marks are on the bed."""
        nozzle = [o for o in obs if o.mark is None and o.line is None]
        marks: dict[str, list[CalObs]] = {}
        lines: dict[str, list[CalObs]] = {}
        for o in obs:
            if o.line is not None:
                lines.setdefault(o.line, []).append(o)
            elif o.mark is not None:
                marks.setdefault(o.mark, []).append(o)
        line_uv = [
            np.array([[o.u, o.v] for o in v], dtype=np.float64)
            for v in lines.values()
            if len(v) >= 3
        ]
        if len(nozzle) < 4:
            raise ValueError("calibration needs the nozzle tip at 4 or more places")
        nxy = np.array([[o.x, o.y] for o in nozzle], dtype=np.float64)
        if np.linalg.matrix_rank(np.c_[nxy - nxy.mean(0)], tol=5.0) < 2:
            raise ValueError("the nozzle points are all in a line: spread them over the bed")
        marks = {k: v for k, v in marks.items() if np.ptp([o.bed_z for o in v]) >= 5.0}
        if not marks or sum(len(v) for v in marks.values()) < 3:
            raise ValueError(
                "calibration needs a mark on the bed seen at 2 or more bed heights (at least 3 "
                "pictures of marks in all), e.g. with the bed at Z 10, 100 and 200"
            )
        names = sorted(marks)
        pts = nozzle + [o for k in names for o in marks[k]]
        uv = np.array([[o.u, o.v] for o in pts], dtype=np.float64)
        fz = np.array([o.fz for o in pts], dtype=np.float64)
        known = np.array([[o.x or 0.0, o.y or 0.0] for o in pts], dtype=np.float64)
        which = np.array(
            [-1] * len(nozzle) + [names.index(o.mark or "") for k in names for o in marks[k]]
        )

        def xyz(mxy: FloatArray) -> FloatArray:
            xy = known.copy()
            for i in range(len(names)):
                xy[which == i] = mxy[i]
            return np.c_[xy, fz]

        def residual(cam: Camera, mxy: FloatArray) -> FloatArray:
            r = [np.nan_to_num(cam.project(xyz(mxy)) - uv, nan=1e4).ravel()]
            for pts in line_uv:  # straight edges: distance from the best straight line
                p = cam.undistort(pts)
                c = p - p.mean(0)
                n = np.linalg.svd(np.nan_to_num(c, nan=1e4))[2][-1]
                r.append(np.nan_to_num(c @ n, nan=1e4))
            return np.concatenate(r)

        best: tuple[float, Camera, FloatArray] | None = None
        for k1 in np.arange(-0.5, 0.31, 0.05):
            probe = cls(np.eye(3, 4).tolist(), width, height, float(k1))
            und = probe.undistort(uv)
            H0 = _homography(nxy, und[: len(nozzle)])
            mxy = np.zeros((len(names), 2))
            for i, k in enumerate(names):  # first guess: where the mark's ray meets the bed
                j = (
                    len(nozzle)
                    + int(np.argmin([abs(o.bed_z) for o in marks[k]]))
                    + sum(len(marks[n]) for n in names[:i])
                )
                g = np.linalg.inv(H0) @ np.array([*und[j], 1.0])
                mxy[i] = g[:2] / g[2]
            P = None
            for _ in range(30):  # alternate: the camera from the points, the marks from the camera
                P = _dlt(xyz(mxy), und)
                mxy = _marks_from(P, und, fz, which, len(names), mxy)
            if P is None:
                continue
            cam = cls(P.tolist(), width, height, float(k1))
            rms = float(np.sqrt((residual(cam, mxy) ** 2).mean()))
            if best is None or rms < best[0]:
                best = (rms, cam, mxy)
        assert best is not None
        _, cam, mxy = best
        cam, mxy = _refine(cam, mxy, residual)
        res = residual(cam, mxy)
        rms = float(np.sqrt((res[: 2 * len(pts)] ** 2).mean() * 2))
        return cam, rms, {k: (float(mxy[i, 0]), float(mxy[i, 1])) for i, k in enumerate(names)}

    def save(self, path: Path, rms: float | None = None, **extra: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**asdict(self), "rms_px": rms, **extra}, indent=1))

    @classmethod
    def load(cls, path: Path) -> Camera:
        d = json.loads(path.read_text())
        return cls(d["P"], int(d["width"]), int(d["height"]), float(d.get("k1", 0.0)))


def _normaliser(p: FloatArray) -> FloatArray:
    c = p.mean(0)
    s = math.sqrt(p.shape[1]) / max(np.sqrt(((p - c) ** 2).sum(1)).mean(), 1e-9)
    T = np.eye(p.shape[1] + 1) * s
    T[-1, -1] = 1.0
    T[:-1, -1] = -s * c
    return T


def _homography(src: FloatArray, dst: FloatArray) -> FloatArray:
    """The 3 x 3 map from plane points to pixels (normalised DLT)."""
    Ts, Td = _normaliser(src), _normaliser(dst)
    a = np.c_[src, np.ones(len(src))] @ Ts.T
    b = np.c_[dst, np.ones(len(dst))] @ Td.T
    rows = []
    for (x, y, w), (u, v, _) in zip(a, b, strict=True):
        rows.append([x, y, w, 0, 0, 0, -u * x, -u * y, -u * w])
        rows.append([0, 0, 0, x, y, w, -v * x, -v * y, -v * w])
    Hn = np.linalg.svd(np.asarray(rows))[2][-1].reshape(3, 3)
    return np.asarray(np.linalg.inv(Td) @ Hn @ Ts)


def _dlt(X: FloatArray, u: FloatArray) -> FloatArray:
    """The 3 x 4 matrix from point pairs (normalised direct linear transform)."""
    T, U = _normaliser(X), _normaliser(u)
    Xn = np.c_[X, np.ones(len(X))] @ T.T
    un = np.c_[u, np.ones(len(u))] @ U.T
    rows = []
    for (a, b, c, d), (p, q, _) in zip(Xn, un, strict=True):
        rows.append([a, b, c, d, 0, 0, 0, 0, -p * a, -p * b, -p * c, -p * d])
        rows.append([0, 0, 0, 0, a, b, c, d, -q * a, -q * b, -q * c, -q * d])
    Pn = np.linalg.svd(np.asarray(rows))[2][-1].reshape(3, 4)
    P = np.linalg.inv(U) @ Pn @ T
    P /= np.linalg.norm(P[2, :3])
    if (np.c_[X, np.ones(len(X))] @ P[2]).mean() < 0:  # the points are in front of the camera
        P = -P
    return np.asarray(P)


def _marks_from(
    P: FloatArray, und: FloatArray, fz: FloatArray, which: Any, n: int, old: FloatArray
) -> FloatArray:
    """Each mark's x, y on the bed that best fits its pictures, for a given camera."""
    out = old.copy()
    for i in range(n):
        rows, rhs = [], []
        for (u, v), z in zip(und[which == i], fz[which == i], strict=True):
            for r, c in ((P[0], u), (P[1], v)):
                a = c * P[2] - r
                rows.append([a[0], a[1]])
                rhs.append(-(a[2] * z + a[3]))
        sol = np.linalg.lstsq(np.asarray(rows), np.asarray(rhs), rcond=None)[0]
        out[i] = sol
    return out


def _refine(
    cam: Camera, mxy: FloatArray, residual: Callable[[Camera, FloatArray], FloatArray]
) -> tuple[Camera, FloatArray]:
    """Levenberg-Marquardt over the matrix, the lens and the marks together."""
    n = len(mxy)

    def unpack(t: FloatArray) -> tuple[Camera, FloatArray]:
        P = t[:12].reshape(3, 4)
        return Camera(P.tolist(), cam.width, cam.height, float(t[12])), t[13:].reshape(n, 2)

    t = np.r_[np.asarray(cam.P).ravel(), cam.k1, mxy.ravel()]
    r = residual(*unpack(t))
    lam = 1e-3
    for _ in range(100):
        J = np.empty((len(r), len(t)))
        for j in range(len(t)):
            h = 1e-6 * max(abs(t[j]), 1e-3)
            tj = t.copy()
            tj[j] += h
            J[:, j] = (residual(*unpack(tj)) - r) / h
        A, g = J.T @ J, J.T @ r
        improved = False
        for _ in range(10):
            step = np.linalg.solve(A + lam * np.diag(np.diag(A) + 1e-12), -g)
            tn = t + step
            rn = residual(*unpack(tn))
            if (rn**2).sum() < (r**2).sum():
                t, r, lam, improved = tn, rn, lam / 3, True
                break
            lam *= 4
        if not improved or np.abs(step).max() < 1e-12:
            break
    c, m = unpack(t)
    P = np.asarray(c.P)
    P /= np.linalg.norm(P[2, :3])
    return Camera(P.tolist(), c.width, c.height, c.k1), m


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


def _box(
    x0: float, x1: float, y0: float, y1: float, z0: float, z1: float, step: float = 8.0
) -> FloatArray:
    """Points along a box's 12 edges (closely enough that a bent lens bends them too)."""
    out = []
    for (a0, a1), b, c, axis in (
        ((x0, x1), (y0, y1), (z0, z1), 0),
        ((y0, y1), (x0, x1), (z0, z1), 1),
        ((z0, z1), (x0, x1), (y0, y1), 2),
    ):
        t = np.linspace(a0, a1, max(2, int(abs(a1 - a0) / step) + 2))
        for bb in b:
            for cc in c:
                if axis == 0:
                    out.append(np.c_[t, np.full_like(t, bb), np.full_like(t, cc)])
                elif axis == 1:
                    out.append(np.c_[np.full_like(t, bb), t, np.full_like(t, cc)])
                else:
                    out.append(np.c_[np.full_like(t, bb), np.full_like(t, cc), t])
    return np.vstack(out)


def _rect(x0: float, x1: float, y0: float, y1: float, z: float, step: float = 8.0) -> FloatArray:
    """A horizontal rectangle's outline, in order."""
    out = []
    for (ax, ay), (bx, by) in (
        ((x0, y0), (x1, y0)),
        ((x1, y0), (x1, y1)),
        ((x1, y1), (x0, y1)),
        ((x0, y1), (x0, y0)),
    ):
        n = max(2, int(math.hypot(bx - ax, by - ay) / step) + 1)
        t = np.linspace(0, 1, n, endpoint=False)
        out.append(np.c_[ax + (bx - ax) * t, ay + (by - ay) * t, np.full(n, z)])
    return np.vstack(out)


def work_size(cam: Camera) -> tuple[int, int, float]:
    s = WORK_WIDTH / cam.width
    return WORK_WIDTH, max(1, round(cam.height * s)), s


def bed_mask(cam: Camera, bed_z: float = 0.0, margin: float = 0.0) -> BoolArray:
    """Where the bed is in the picture, with the bed at the printer's ``bed_z``: the print
    area, grown by ``margin`` mm on every side."""
    w, h, s = work_size(cam)
    im = Image.new("L", (w, h), 0)
    m = margin
    p = cam.project(_rect(-m, BED_MM[0] + m, -m, BED_MM[1] + m, float(frame_z(0.0, bed_z))), s)
    p = p[~np.isnan(p).any(1)]
    if len(p) >= 3:
        ImageDraw.Draw(im).polygon([tuple(q) for q in p], fill=255)
    return np.asarray(im) > 127


def head_mask(cam: Camera, head: Sequence[float] | None) -> BoolArray:
    """The print head round the nozzle and the gantry it runs on (they don't move up or
    down: the bed does)."""
    w, h, s = work_size(cam)
    im = Image.new("L", (w, h), 0)
    if head is not None:
        hx, hy = head[0], head[1]
        d = ImageDraw.Draw(im)
        _poly(d, cam.project(_box(hx - 35, hx + 35, hy - 35, hy + 35, -4, 75), s), 255)
        _poly(d, cam.project(_box(-20, BED_MM[0] + 20, hy - 15, hy + 15, 25, 60), s), 255)
    return np.asarray(im) > 127


def expected_mask(
    cam: Camera, path: Toolpath, upto: float, bed_z: float, *, wall_mm: float = 1.2
) -> BoolArray:
    """Where the part's outline up to height ``upto`` appears in the picture (work size),
    with the bed at the printer's ``bed_z``."""
    w, h, s = work_size(cam)
    im = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(im)
    for lz, seg in path.upto(upto):
        if not len(seg):
            continue
        seg = _split(seg, 5.0)
        fzl = float(frame_z(lz, bed_z))
        a = cam.project(np.c_[seg[:, 0], seg[:, 1], np.full(len(seg), fzl)], s)
        b = cam.project(np.c_[seg[:, 2], seg[:, 3], np.full(len(seg), fzl)], s)
        # line width: how big a wall's thickness (and a layer step) looks there
        up = cam.project(
            np.c_[seg[:, 0], seg[:, 1], np.full(len(seg), fzl + max(wall_mm, LAYER_STEP_MM))], s
        )
        px = np.nan_to_num(np.sqrt(((up - a) ** 2).sum(1)), nan=1.0)
        width = max(1, round(float(np.median(px)))) if len(px) else 1
        ok = ~(np.isnan(a).any(1) | np.isnan(b).any(1))
        for p, q in zip(a[ok], b[ok], strict=True):
            d.line([tuple(p), tuple(q)], fill=255, width=width)
    return np.asarray(im) > 127


def _split(seg: FloatArray, step: float) -> FloatArray:
    """Long segments cut into pieces of at most ``step`` mm (a bent lens bends them)."""
    n = np.maximum(
        1, np.ceil(np.hypot(seg[:, 2] - seg[:, 0], seg[:, 3] - seg[:, 1]) / step)
    ).astype(int)
    if (n == 1).all():
        return seg
    rep = np.repeat(seg, n, axis=0)
    k = np.concatenate([np.arange(m) for m in n]) / np.repeat(n, n)
    k1 = k + 1 / np.repeat(n, n)
    dx, dy = rep[:, 2] - rep[:, 0], rep[:, 3] - rep[:, 1]
    return np.c_[rep[:, 0] + dx * k, rep[:, 1] + dy * k, rep[:, 0] + dx * k1, rep[:, 1] + dy * k1]


# ================================================================= comparing
def _work_image(jpeg: bytes, cam: Camera) -> Image.Image:
    w, h, _ = work_size(cam)
    return Image.open(io.BytesIO(jpeg)).convert("RGB").resize((w, h), Image.Resampling.BILINEAR)


def _sample(img: FloatArray, q: FloatArray) -> tuple[FloatArray, BoolArray]:
    """Bilinear samples of an H x W x 3 picture at N x 2 pixel positions, and which fell inside."""
    h, w = img.shape[:2]
    x, y = q[:, 0] - 0.5, q[:, 1] - 0.5
    ok = (x >= 0) & (y >= 0) & (x <= w - 1) & (y <= h - 1) & ~np.isnan(x) & ~np.isnan(y)
    x, y = np.clip(np.nan_to_num(x), 0, w - 1.001), np.clip(np.nan_to_num(y), 0, h - 1.001)
    x0, y0 = x.astype(int), y.astype(int)
    fx, fy = (x - x0)[:, None], (y - y0)[:, None]
    out = (
        img[y0, x0] * (1 - fx) * (1 - fy)
        + img[y0, x0 + 1] * fx * (1 - fy)
        + img[y0 + 1, x0] * (1 - fx) * fy
        + img[y0 + 1, x0 + 1] * fx * fy
    )
    return out, ok


def background(
    cam: Camera,
    refs: Sequence[tuple[Image.Image, float, BoolArray]],
    bed_z: float,
    frame: FloatArray | None = None,
    skip: BoolArray | None = None,
) -> tuple[FloatArray, BoolArray, BoolArray]:
    """What the camera would see now without the part, from empty-bed references
    ``(picture, the bed's z then, where the head was in it)``: the chamber as it was, and
    the print area moved from where it was then to where it is now. Each pixel comes from
    the first reference that saw it, its brightness matched to ``frame`` (measured away
    from ``skip``: the part and the head). The plate's edge, whose exact size isn't known,
    is left out. Returns the picture, where it is known and where the print area is now."""
    w, h, s = work_size(cam)
    bed_now = bed_mask(cam, bed_z)
    plate_now = bed_mask(cam, bed_z, PLATE_MARGIN_MM)
    bg = np.zeros((h, w, 3))
    known = np.zeros((h, w), dtype=bool)
    ys, xs = np.nonzero(bed_now)
    xy = (
        cam.plane_point(np.c_[xs + 0.5, ys + 0.5], float(frame_z(0.0, bed_z)), s)
        if len(xs)
        else np.zeros((0, 2))
    )
    for picture, ref_z, ref_away in refs:
        ref = np.asarray(picture, dtype=np.float64)
        bed_ref = bed_mask(cam, ref_z)
        plate_ref = bed_mask(cam, ref_z, PLATE_MARGIN_MM)
        static = ~plate_ref & ~ref_away & ~plate_now & ~known
        add = np.zeros((h, w, 3))
        add[static] = ref[static]
        got = static.copy()
        if len(xs):
            src = cam.project(np.c_[xy, np.full(len(xy), frame_z(0.0, ref_z))], s)
            vals, ok = _sample(ref, src)
            si = np.clip(np.nan_to_num(src).astype(int), 0, [w - 1, h - 1])
            ok &= bed_ref[si[:, 1], si[:, 0]] & ~ref_away[si[:, 1], si[:, 0]] & ~known[ys, xs]
            add[ys[ok], xs[ok]] = vals[ok]
            got[ys[ok], xs[ok]] = True
        if frame is not None:  # the light may have changed since: match it, area by area
            for area in (got & bed_now, got & ~bed_now):
                m = area & ~skip if skip is not None else area
                if m.sum() > 50:
                    add[area] *= frame[m].mean() / max(add[m].mean(), 1.0)
        bg[got] = add[got]
        known |= got
    return bg, known, bed_now


def foreground(
    frame: FloatArray, bg: FloatArray, region: BoolArray, *, min_diff: float = 28.0
) -> BoolArray:
    """What differs from the expected background ``bg`` inside ``region`` (both blurred,
    then differenced per colour channel)."""

    def blur(a: FloatArray) -> FloatArray:
        im = Image.fromarray(np.clip(a, 0, 255).astype(np.uint8)).filter(
            ImageFilter.GaussianBlur(1.2)
        )
        return np.asarray(im, dtype=np.float64)

    diff = np.abs(blur(frame) - blur(bg)).max(axis=2)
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
    top_missing: float  # the same for the newest layers (the top band): a part that stopped growing
    extra: float  # new material away from the part, share of the checked area
    overlay: bytes = field(repr=False, default=b"")


def _dilate(mask: BoolArray, px: int) -> BoolArray:
    im = Image.fromarray(mask.astype(np.uint8) * 255).filter(ImageFilter.MaxFilter(2 * px + 1))
    return np.asarray(im) > 127


def check(
    cam: Camera,
    path: Toolpath,
    z: float,
    frame: bytes,
    reference: bytes | Sequence[tuple[bytes, Sequence[float] | None]],
    head: Sequence[float] | None = None,
    ref_head: Sequence[float] | None = None,
    *,
    overlay: bool = True,
) -> VisionResult:
    """Compare one snapshot with the G-code, the bed at the printer's ``z``. ``head`` is the
    printer's position (x, y, z) when the snapshot was taken, ``reference`` an empty-bed
    picture taken at ``ref_head`` (or a list of ``(picture, position)``): the head is left
    out, and the references' bed is moved from its z then to ``z``."""
    fr = _work_image(frame, cam)
    pairs = [(reference, ref_head)] if isinstance(reference, bytes) else list(reference)
    refs = [
        (
            _work_image(pic, cam),
            float(pos[2]) if pos is not None and len(pos) > 2 else 0.0,
            head_mask(cam, pos),
        )
        for pic, pos in pairs
    ]
    away = head_mask(cam, head)
    exp = expected_mask(cam, path, z, z)
    near = _dilate(exp, 6)
    fa = np.asarray(fr, dtype=np.float64)
    bg, known, bed = background(cam, refs, z, fa, near | away)
    region = _dilate(bed | exp, 3) & ~away & known
    fg = foreground(fa, bg, region)
    want = exp & ~away & known
    band = max(5.0, 0.15 * z)
    top = want & ~expected_mask(cam, path, z - band, z) if z - band > 0 else want
    n = int(want.sum())
    seen = _dilate(fg, 2)
    missing = float((want & ~seen).sum() / n) if n else 0.0
    nt = int(top.sum())
    top_missing = float((top & ~seen).sum() / nt) if nt >= 15 else 0.0
    area = max(int((region & ~near).sum()), 500)
    extra = float((fg & ~near).sum() / area)
    pic = b""
    if overlay:
        a = np.asarray(fr.convert("RGB")).copy()
        a[exp] = (0.5 * a[exp] + [0, 110, 0]).astype(np.uint8)
        a[want & ~seen] = [230, 40, 40]
        a[fg & ~near] = [230, 40, 230]
        a[away | ~(known | exp)] = (0.6 * a[away | ~(known | exp)]).astype(np.uint8)
        buf = io.BytesIO()
        Image.fromarray(a).resize((cam.width, cam.height), Image.Resampling.NEAREST).save(
            buf, "JPEG", quality=85
        )
        pic = buf.getvalue()
    return VisionResult(n, missing, top_missing, extra, pic)


def bed_preview(cam: Camera, frame: bytes, bed_z: float = 0.0) -> bytes:
    """The bed's outline and a 32 mm grid (with the bed at the printer's ``bed_z``) and the
    nozzle's plane drawn over a snapshot: shows at a glance whether a calibration is right."""
    im = Image.open(io.BytesIO(frame)).convert("RGB")
    d = ImageDraw.Draw(im)
    fz = float(frame_z(0.0, bed_z))

    def line(
        a: tuple[float, float], b: tuple[float, float], z: float, colour: tuple[int, int, int]
    ) -> None:
        t = np.linspace(0, 1, 40)[:, None]
        p = cam.project(np.c_[a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, np.full(40, z)])
        p = p[~np.isnan(p).any(1)]
        if len(p) >= 2:
            d.line([tuple(q) for q in p], fill=colour, width=2)

    for v in np.arange(0, BED_MM[0] + 1, 32):
        line((v, 0), (v, BED_MM[1]), fz, (60, 230, 90))
        line((0, v), (BED_MM[0], v), fz, (60, 230, 90))
    for a, b in (
        ((0, 0), (256, 0)),
        ((256, 0), (256, 256)),
        ((256, 256), (0, 256)),
        ((0, 256), (0, 0)),
    ):
        line(a, b, 0.0, (255, 200, 0))  # the nozzle's plane: where the newest layer is printed
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def chamber_path(calibration: Path) -> Path:
    """The empty chamber with the bed lowered, kept with the calibration: it shows what's
    behind the part's newest layers, which the first-layer pictures can't (the bed hides it)."""
    return calibration.with_name(calibration.stem + "-chamber.jpg")


def save_chamber(calibration: Path, picture: bytes, position: Sequence[float]) -> None:
    p = chamber_path(calibration)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(picture)
    p.with_suffix(".json").write_text(json.dumps({"position": list(position)}))


def load_chamber(calibration: Path) -> tuple[bytes, tuple[float, ...]] | None:
    p = chamber_path(calibration)
    try:
        pos = json.loads(p.with_suffix(".json").read_text())["position"]
        return p.read_bytes(), tuple(float(v) for v in pos)
    except (OSError, ValueError, KeyError, TypeError):
        return None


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
        self._refs: list[tuple[bytes, tuple[float, ...]]] = []  # empty-bed pictures and positions
        self.chamber: tuple[bytes, tuple[float, ...]] | None = None  # from the calibration
        self._ref_next = 0.0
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
        self.chamber = load_chamber(self.config.calibration)

    def observe(self, st: Any) -> None:
        if self.camera is None or not self.config.enabled:
            return
        code = getattr(st, "print_status", None)
        name = getattr(st, "filename", None)
        if code in (0, 8, 9, 14) or code is None:
            self._file = None
            return
        if name and name != self._file:  # a new print
            self._file, self._path, self._refs, self._ref_next = name, None, [], 0.0
            self._bad = {"missing": 0, "extra": 0}
            self._spawn(self._load(name), "pycentauri-vision-gcode")
        info = getattr(st, "print_info", None)
        layer = getattr(info, "current_layer", None) if info is not None else None
        coord = getattr(st, "coord", None)
        # the references: the bed as good as empty, in the first layers, with the head's and
        # the bed's positions (so the bed can be moved to where it is later); up to three,
        # with the head in different places, so what it hides in one another shows
        first_layers = code == 13 and (layer or 0) <= 2 and len(self._refs) < MAX_REFS
        if first_layers and coord and self._now() >= self._ref_next:
            self._ref_next = self._now() + 15.0
            self._spawn(self._take_reference(tuple(coord)), "pycentauri-vision-ref")
        if code != 13 or self._path is None or not self._refs or self._busy:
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

    async def _take_reference(self, head: tuple[float, ...]) -> None:
        try:
            self._refs.append((await self._snapshot(), head))
        except Exception as err:
            log.debug("vision: no reference picture: %r", err)

    async def _check(self, z: float, head: tuple[float, ...] | None) -> None:
        assert self.camera is not None and self._path is not None and self._refs
        self._busy = True
        try:
            frame = await self._snapshot()
            refs = list(self._refs) + ([self.chamber] if self.chamber is not None else [])
            res = await asyncio.to_thread(check, self.camera, self._path, z, frame, refs, head)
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
            for i, (pic, pos) in enumerate(self._refs):
                ref = d / f"reference-{Path(self._file or 'print').stem}-{i}.jpg"
                if not ref.exists():
                    ref.write_bytes(pic)
                    ref.with_suffix(".json").write_text(json.dumps({"head": pos}))
            (d / f"{stem}.json").write_text(
                json.dumps(
                    {
                        "file": self._file,
                        "z": z,
                        "head": head,
                        "ref_heads": [pos for _, pos in self._refs],
                        "expected_px": res.expected_px,
                        "missing": res.missing,
                        "top_missing": res.top_missing,
                        "extra": res.extra,
                    }
                )
            )
        except OSError as err:
            log.debug("vision: debug save failed: %r", err)
