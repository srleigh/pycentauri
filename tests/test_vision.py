"""Camera check against the G-code (pycentauri.vision), on synthetic pictures.

The test scene is built like a Centauri Carbon: the camera is fixed to the frame in front,
a little above the nozzle's plane, behind a wide-angle lens (barrel distortion); the head
moves only in x and y; the bed moves down as the print grows, carrying the part with it.
"""

from __future__ import annotations

import io
import itertools
import math
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from PIL import Image, ImageDraw

from pycentauri.models import PrintStatus
from pycentauri.vision import (
    CalObs,
    Camera,
    VisionConfig,
    VisionMonitor,
    _convex_hull,
    check,
    parse_gcode,
    save_chamber,
)

W, H = 640, 360
K1 = -0.18  # a wide lens: straight lines bow outwards
PART = (108.0, 148.0, 128.0, 168.0)  # x0, x1, y0, y1 of a 40 x 40 mm box
MARGIN = 220  # the ideal-lens picture is drawn bigger, then bent into the camera's


def look_at(
    eye: tuple[float, float, float],
    target: tuple[float, float, float],
    f: float = 330.0,
    k1: float = K1,
) -> Camera:
    e, t = np.array(eye), np.array(target)
    zc = (t - e) / np.linalg.norm(t - e)  # the camera looks along +z
    xc = np.cross(zc, [0.0, 0.0, 1.0])
    xc /= np.linalg.norm(xc)
    yc = np.cross(zc, xc)
    R = np.vstack([xc, yc, zc])
    K = np.array([[f, 0, W / 2], [0, f, H / 2], [0, 0, 1]])
    P = K @ np.c_[R, -R @ e]
    return Camera(P.tolist(), W, H, k1)


# frame coordinates: z from the nozzle's plane; in front of the bed, above the nozzle, looking back and down
CAM = look_at((128.0, -95.0, 45.0), (128.0, 170.0, -80.0))
IDEAL = Camera(CAM.P, W, H, 0.0)


def box_gcode(height: float = 60.0, layer: float = 0.2) -> list[str]:
    x0, x1, y0, y1 = PART
    out = ["M83", "G1 Z0.2 F600"]
    z = layer
    while z <= height + 1e-6:
        out += [
            f"G1 Z{z:.2f}",
            ";TYPE:External perimeter",
            f"G0 X{x0} Y{y0}",
            f"G1 X{x1} Y{y0} E1",
            f"G1 X{x1} Y{y1} E1",
            f"G1 X{x0} Y{y1} E1",
            f"G1 X{x0} Y{y0} E1",
            ";TYPE:Internal infill",
            f"G1 X{x1 - 2} Y{y1 - 2} E1",
        ]
        z += layer
    return out


PATH = parse_gcode(box_gcode())


def jpeg(im: Image.Image) -> bytes:
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=92)
    return buf.getvalue()


def _ideal(pts: Any) -> list[tuple[float, float]]:
    p = IDEAL.project(np.asarray(pts, dtype=float)) + MARGIN
    return [tuple(q) for q in p if not np.isnan(q).any()]


_pm = np.random.default_rng(7)
PLATE_MARKS = [
    (
        float(_pm.uniform(5, 251)),
        float(_pm.uniform(5, 251)),
        float(_pm.uniform(1.5, 5)),
        int(_pm.choice([70, 85, 150, 170])),
    )
    for _ in range(90)
]


_sp = np.random.default_rng(11)
SPECKLE = [
    (
        float(_sp.uniform(-4, 260)),
        float(_sp.uniform(-4, 260)),
        float(_sp.uniform(0.6, 1.4)),
        int(_sp.choice([40, 60, 160, 190])),
    )
    for _ in range(5000)
]


def _box_of(pts: list[tuple[float, float]]) -> list[float]:
    (x0, y0), (x1, y1) = pts
    return [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]


def scene(
    bed_z: float,
    part: float | None = None,
    *,
    head: tuple[float, float] | None = None,
    spaghetti: bool = False,
    seed: int = 1,
    brightness: float = 1.0,
    speckle: bool = False,
) -> bytes:
    """A camera picture with the bed at the printer's ``bed_z``, the part ``part`` mm tall."""
    big = Image.new("RGB", (W + 2 * MARGIN, H + 2 * MARGIN), (40, 42, 46))
    d = ImageDraw.Draw(big)
    rng = np.random.default_rng(100)  # the chamber: the same every time
    for _ in range(140):
        x, y = rng.uniform(0, W + 2 * MARGIN), rng.uniform(0, H + 2 * MARGIN)
        c = int(rng.uniform(25, 95))
        d.rectangle([x, y, x + rng.uniform(10, 80), y + rng.uniform(5, 40)], fill=(c, c, c + 4))
    fz = -bed_z
    d.polygon(
        _ideal([[-6, -6, fz], [262, -6, fz], [262, 262, fz], [-6, 262, fz]]), fill=(118, 118, 124)
    )
    if speckle:  # a textured PEI plate: fine speckle, no marks, glints that don't stay put
        for x, y, r, c in SPECKLE:
            d.ellipse(_box_of(_ideal([[x - r, y - r, fz], [x + r, y + r, fz]])), fill=(c, c, c))
        g = np.random.default_rng(seed + 7)
        for _ in range(300):
            u, v = g.uniform(0, W + 2 * MARGIN), g.uniform(0, H + 2 * MARGIN)
            d.rectangle([u, v, u + 1, v + 1], fill=(200, 200, 200))
    for x, y, r, c in [] if speckle else PLATE_MARKS:  # the plate's own marks: they move with it
        d.polygon(
            _ideal(
                [[x - r, y - r, fz], [x + r, y - r, fz], [x + r, y + r, fz], [x - r, y + r, fz]]
            ),
            fill=(c, c, c + 4),
        )
    if spaghetti:
        r2 = np.random.default_rng(3)
        for _ in range(40):  # loops of filament, front left of the part
            cx, cy = r2.uniform(40, 95), r2.uniform(40, 110)
            pts = [
                [cx + 12 * math.cos(t), cy + 12 * math.sin(t * 1.7), fz]
                for t in np.linspace(0, 6, 25)
            ]
            d.line(_ideal(pts), fill=(235, 160, 30), width=3)
    if part:
        x0, x1, y0, y1 = PART
        box = [[x, y, z] for x in (x0, x1) for y in (y0, y1) for z in (fz, fz + part)]
        d.polygon(_convex_hull(np.array(_ideal(box))), fill=(235, 160, 30))
    if head is not None:  # the head's body, and the nozzle below it (its tip at the nozzle's plane)
        hx, hy = head
        box = [[hx + dx, hy + dy, dz] for dx in (-28, 28) for dy in (-28, 28) for dz in (8, 70)]
        d.polygon(_convex_hull(np.array(_ideal(box))), fill=(22, 22, 24))
        tip = [[hx + dx, hy + dy, dz] for dx in (-3, 3) for dy in (-3, 3) for dz in (0, 8)]
        d.polygon(_convex_hull(np.array(_ideal(tip))), fill=(150, 120, 60))
    # bend the ideal picture into the camera's
    ys, xs = np.mgrid[0:H, 0:W]
    q = np.c_[xs.ravel() + 0.5, ys.ravel() + 0.5]
    p = CAM.undistort(q) + MARGIN
    src = np.asarray(big, dtype=np.float64)
    xi = np.clip(p[:, 0].astype(int), 0, src.shape[1] - 1)
    yi = np.clip(p[:, 1].astype(int), 0, src.shape[0] - 1)
    a = src[yi, xi].reshape(H, W, 3) * brightness
    a += np.random.default_rng(seed).normal(0, 3, a.shape)
    return jpeg(Image.fromarray(np.clip(a, 0, 255).astype(np.uint8)))


# ------------------------------------------------------------------ calibration
NOZZLE_XY = [(30, 40), (220, 50), (230, 220), (40, 210), (128, 128), (90, 170)]
MARKS = {"A": (20.0, 250.0), "B": (236.0, 244.0)}
BED_ZS = (10.0, 90.0, 170.0)


# straight edges in the chamber: the rails at the sides above the bed, the plate's front
# edge with the bed lowered, the left lead screw
EDGES = {
    "left rail": [(-25.0, y, 30.0) for y in np.linspace(0, 262, 8)],
    "right rail": [(281.0, y, 30.0) for y in np.linspace(0, 262, 8)],
    "plate edge": [(x, -14.0, -100.0) for x in np.linspace(-14, 270, 8)],
    "screw": [(-20.0, 20.0, z) for z in np.linspace(-200, 20, 8)],
}


def cal_obs(noise: float = 0.0, seed: int = 0, edges: bool = False) -> list[CalObs]:
    rng = np.random.default_rng(seed)
    obs = []
    if edges:
        for name, pts in EDGES.items():
            for p in pts:
                q = CAM.project(np.array([p]))[0]
                if not np.isnan(q).any() and 0 <= q[0] < W and 0 <= q[1] < H:
                    u, v = q + rng.normal(0, noise, 2)
                    obs.append(CalObs(u, v, line=name))
    for x, y in NOZZLE_XY:
        u, v = CAM.project(np.array([[x, y, 0.0]]))[0] + rng.normal(0, noise, 2)
        obs.append(
            CalObs(u, v, x=x, y=y, bed_z=33.0)
        )  # the bed's height doesn't matter for the nozzle
    for name, (x, y) in MARKS.items():
        for z in BED_ZS:
            u, v = CAM.project(np.array([[x, y, -z]]))[0] + rng.normal(0, noise, 2)
            obs.append(CalObs(u, v, bed_z=z, mark=name))
    return obs


TEST_PTS = np.array(
    [[17.0, 233.0, -5.0], [140.0, 90.0, -120.0], [128.0, 128.0, 0.0], [250.0, 20.0, -40.0]]
)


def test_calibration_recovers_the_camera_lens_and_marks() -> None:
    cam, rms, marks = Camera.calibrate(cal_obs(), W, H)
    assert rms < 0.05
    assert cam.k1 == pytest.approx(K1, abs=0.01)
    assert np.allclose(cam.project(TEST_PTS), CAM.project(TEST_PTS), atol=0.3)
    assert np.allclose(marks["A"], MARKS["A"], atol=0.5)


@pytest.mark.parametrize("seed", range(5))
def test_calibration_tolerates_clicking_a_pixel_off(seed: int) -> None:
    obs = cal_obs(noise=1.0, seed=seed, edges=True)
    assert sum(o.line is not None for o in obs) >= 12
    cam, rms, _ = Camera.calibrate(obs, W, H)
    assert rms < 2.5
    err = np.linalg.norm(cam.project(TEST_PTS) - CAM.project(TEST_PTS), axis=1)
    assert err[:3].max() < 6  # where the clicks were: within a few pixels
    assert err[3] < 20  # the far corner, where nothing was clicked: a guess from the lens


def test_calibration_needs_marks_at_several_bed_heights() -> None:
    nozzle_only = [o for o in cal_obs() if o.mark is None]
    with pytest.raises(ValueError, match="bed heights"):
        Camera.calibrate(nozzle_only, W, H)
    one_height = [
        *nozzle_only,
        CalObs(300, 300, bed_z=50, mark="A"),
        CalObs(310, 300, bed_z=50, mark="A"),
    ]
    with pytest.raises(ValueError, match="bed heights"):
        Camera.calibrate(one_height, W, H)


def test_calibration_needs_the_nozzle_spread_out() -> None:
    obs = [CalObs(100 + i, 100, x=20 + 40 * i, y=128) for i in range(5)] + cal_obs()[
        len(NOZZLE_XY) :
    ]
    with pytest.raises(ValueError, match="line"):
        Camera.calibrate(obs, W, H)


def test_camera_saves_and_loads(tmp_path: Any) -> None:
    f = tmp_path / "cal.json"
    CAM.save(f, 0.7)
    c = Camera.load(f)
    assert c.width == W and c.k1 == K1 and np.allclose(c.matrix(), CAM.matrix())


def test_undistort_inverts_distort() -> None:
    q = np.array([[5.0, 5.0], [320.0, 180.0], [630.0, 20.0]])
    assert np.allclose(CAM.distort(CAM.undistort(q)), q, atol=1e-6)


# ------------------------------------------------------------------ G-code
def test_gcode_outline_only_and_every_millimetre() -> None:
    assert len(PATH.layer_z) == 300  # 60 mm at 0.2 mm
    zs = [z for z, _ in PATH.layers]
    assert zs[0] == pytest.approx(0.2) and zs[-1] == pytest.approx(60.0)
    assert all(b - a >= 0.99 for a, b in itertools.pairwise(zs[:-1]))
    assert all(len(seg) == 4 for _, seg in PATH.layers)  # the four outline segments, no infill
    assert PATH.z_of_layer(50) == pytest.approx(10.0)


def test_gcode_without_types_uses_every_extrusion() -> None:
    lines = [ln for ln in box_gcode(2.0) if not ln.startswith(";TYPE")]
    p = parse_gcode(lines)
    assert all(len(seg) == 5 for _, seg in p.layers)


# ------------------------------------------------------------------ the check
REF_HEAD = (200.0, 230.0, 0.2)  # the reference: first layer, the head back right
CHAMBER_HEAD = (128.0, 250.0, 200.0)  # from the calibration: the bed lowered, the head at the back
REFS = [
    (scene(0.2, head=REF_HEAD[:2]), REF_HEAD),
    (scene(200.0, head=CHAMBER_HEAD[:2]), CHAMBER_HEAD),
]
REF = REFS[0][0]


def test_part_where_it_should_be_passes() -> None:
    r = check(CAM, PATH, 40.0, scene(40.0, 40.0, seed=2), REFS)
    assert r.expected_px > 100
    assert r.missing < 0.25 and r.top_missing < 0.25
    assert r.extra < 0.005


def test_the_moved_bed_alone_is_not_a_fault() -> None:
    # nothing printed yet must look like nothing, however far the bed has gone down
    for z in (5.0, 60.0, 150.0):
        r = check(CAM, PATH, z, scene(z, None, seed=5), REFS)
        assert r.extra < 0.005, z


def test_part_gone_is_missing() -> None:
    r = check(CAM, PATH, 40.0, scene(40.0, None, seed=2), REFS)
    assert r.missing > 0.8 and r.top_missing > 0.8


def test_without_the_chamber_picture_the_top_is_left_out_not_guessed() -> None:
    r = check(CAM, PATH, 40.0, scene(40.0, None, seed=2), REF, None, REF_HEAD)
    assert r.missing > 0.8 and r.top_missing == 0.0 and r.extra < 0.005


def test_part_that_stopped_growing_misses_its_top() -> None:
    # it broke off (or came loose) at 10 mm; the G-code is at 40 mm
    r = check(CAM, PATH, 40.0, scene(40.0, 10.0, seed=2), REFS)
    assert r.missing < 0.75  # much of the outline is still there ...
    assert r.top_missing > 0.7  # ... but not the newest layers


def test_spaghetti_beside_the_part_is_extra() -> None:
    r = check(CAM, PATH, 40.0, scene(40.0, 40.0, spaghetti=True, seed=2), REFS)
    assert r.extra > 0.02


def test_a_darker_picture_is_not_a_fault() -> None:
    r = check(CAM, PATH, 40.0, scene(40.0, 40.0, seed=2, brightness=0.85), REFS)
    assert r.missing < 0.25 and r.extra < 0.005


def test_the_print_head_is_left_out() -> None:
    head = (60.0, 90.0, 30.0)
    r = check(CAM, PATH, 30.0, scene(30.0, 30.0, head=head[:2], seed=2), REFS, head)
    assert r.extra < 0.005 and r.missing < 0.3


def test_overlay_is_a_picture() -> None:
    r = check(CAM, PATH, 40.0, scene(40.0, None), REFS)
    assert Image.open(io.BytesIO(r.overlay)).size == (W, H)


# ------------------------------------------------------------------ the monitor
def st(code: int, layer: int, z: float) -> Any:
    return SimpleNamespace(
        print_status=code,
        filename="box.gcode",
        coord=(200.0, 230.0, z),
        print_info=SimpleNamespace(current_layer=layer),
    )


async def test_monitor_takes_a_reference_and_alarms_after_three_bad_checks(tmp_path: Any) -> None:
    cal = tmp_path / "cal.json"
    CAM.save(cal)
    save_chamber(cal, *REFS[1])
    frames = {"now": scene(0.2, head=(200.0, 230.0))}
    alarms: list[tuple[str, str]] = []
    clock = SimpleNamespace(t=0.0)

    async def snapshot() -> bytes:
        return frames["now"]

    async def fetch(name: str) -> list[str]:
        return box_gcode()

    mon = VisionMonitor(
        VisionConfig(calibration=cal, interval_s=60, debug_dir=tmp_path / "debug"),
        snapshot=snapshot,
        fetch_gcode=fetch,
        alarm=lambda k, t, b, p: alarms.append((k, t)),
        now=lambda: clock.t,
    )
    mon.observe(st(PrintStatus.PREHEATING, 0, 5.0))  # not yet: the bed may still move
    await mon.wait_pending()
    assert mon._refs == []
    mon.observe(st(PrintStatus.PRINTING, 1, 0.2))  # the first layer: the reference
    await mon.wait_pending()
    assert len(mon._refs) == 1 and mon._refs[0][1] == (200.0, 230.0, 0.2)
    frames["now"] = scene(30.0, 30.0, head=(200.0, 230.0), seed=2)
    for _ in range(3):  # printing fine
        clock.t += 61
        mon.observe(st(PrintStatus.PRINTING, 150, 30.0))
        await mon.wait_pending()
    assert alarms == []
    assert mon.last is not None and mon.last.missing < 0.3
    assert mon.chamber is not None
    frames["now"] = scene(32.0, None, head=(200.0, 230.0), seed=3)  # the part has gone
    for _ in range(3):
        clock.t += 61
        mon.observe(st(PrintStatus.PRINTING, 160, 32.0))
        await mon.wait_pending()
    assert [k for k, _ in alarms] == ["vision-missing"]
    assert any(f.suffix == ".json" for f in (tmp_path / "debug").iterdir())


async def test_monitor_without_calibration_does_nothing(tmp_path: Any) -> None:
    calls: list[int] = []

    async def snapshot() -> bytes:
        calls.append(1)
        return b""

    async def fetch(name: str) -> list[str]:
        return []

    mon = VisionMonitor(
        VisionConfig(calibration=tmp_path / "none.json"),
        snapshot=snapshot,
        fetch_gcode=fetch,
        alarm=lambda *a: None,
    )
    mon.observe(st(PrintStatus.PRINTING, 1, 0.2))
    mon.observe(st(PrintStatus.PRINTING, 10, 20.0))
    await mon.wait_pending()
    assert calls == []
