"""Camera check against the G-code (pycentauri.vision), on synthetic pictures."""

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
from pycentauri.vision import Camera, VisionConfig, VisionMonitor, check, parse_gcode

W, H = 640, 480
PART = (108.0, 148.0, 108.0, 148.0)  # x0, x1, y0, y1 of a 40 x 40 mm box in the bed's middle


def look_at(
    eye: tuple[float, float, float], target: tuple[float, float, float], f: float = 520.0
) -> Camera:
    e, t = np.array(eye), np.array(target)
    zc = (t - e) / np.linalg.norm(t - e)  # the camera looks along +z
    xc = np.cross(zc, [0.0, 0.0, 1.0])
    xc /= np.linalg.norm(xc)
    yc = np.cross(zc, xc)
    R = np.vstack([xc, yc, zc])
    K = np.array([[f, 0, W / 2], [0, f, H / 2], [0, 0, 1]])
    P = K @ np.c_[R, -R @ e]
    return Camera(P.tolist(), W, H)


CAM = look_at((128.0, -170.0, 260.0), (128.0, 128.0, 0.0))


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


def bed_picture(seed: int = 1, brightness: float = 1.0) -> Image.Image:
    """A grey textured bed with a grid, on a dark background."""
    rng = np.random.default_rng(seed)
    im = Image.new("RGB", (W, H), (20, 20, 24))
    d = ImageDraw.Draw(im)
    corners = CAM.project(
        np.array([[0, 0, 0], [256, 0, 0], [256, 256, 0], [0, 256, 0]], dtype=float)
    )
    d.polygon([tuple(p) for p in corners], fill=(120, 120, 125))
    for v in range(0, 257, 32):
        for a, b in (((v, 0), (v, 256)), ((0, v), (256, v))):
            p = CAM.project(np.array([[a[0], a[1], 0.0], [b[0], b[1], 0.0]]))
            d.line([tuple(p[0]), tuple(p[1])], fill=(100, 100, 105), width=1)
    a = np.asarray(im, dtype=np.float64) * brightness + rng.normal(0, 3, (H, W, 3))
    return Image.fromarray(np.clip(a, 0, 255).astype(np.uint8))


def with_part(im: Image.Image, height: float) -> Image.Image:
    x0, x1, y0, y1 = PART
    pts = np.array([[x, y, z] for x in (x0, x1) for y in (y0, y1) for z in (0.0, height)])
    p = CAM.project(pts)
    from pycentauri.vision import _convex_hull

    im = im.copy()
    ImageDraw.Draw(im).polygon([tuple(q) for q in _convex_hull(p)], fill=(235, 160, 30))
    return im


def with_spaghetti(im: Image.Image, seed: int = 3) -> Image.Image:
    rng = np.random.default_rng(seed)
    im = im.copy()
    d = ImageDraw.Draw(im)
    for _ in range(40):  # loops of filament, front left of the part
        cx, cy = rng.uniform(30, 90), rng.uniform(20, 80)
        pts = [
            CAM.project(np.array([[cx + 12 * math.cos(t), cy + 12 * math.sin(t * 1.7), 0.0]]))[0]
            for t in np.linspace(0, 6, 25)
        ]
        d.line([tuple(q) for q in pts], fill=(235, 160, 30), width=3)
    return im


# ------------------------------------------------------------------ calibration
def test_calibration_recovers_the_camera() -> None:
    world = [
        (0, 0, 0),
        (256, 0, 0),
        (256, 256, 0),
        (0, 256, 0),
        (60, 80, 120),
        (200, 40, 60),
        (128, 200, 180),
        (30, 150, 40),
    ]
    image = CAM.project(np.array(world, dtype=float))
    cam, rms = Camera.calibrate(world, image.tolist(), W, H)
    assert rms < 0.01
    test = np.array([[17.0, 233.0, 5.0], [140.0, 90.0, 222.0]])
    assert np.allclose(cam.project(test), CAM.project(test), atol=0.05)


def test_calibration_tolerates_clicking_a_pixel_or_two_off() -> None:
    rng = np.random.default_rng(0)
    world = [
        (0, 0, 0),
        (256, 0, 0),
        (256, 256, 0),
        (0, 256, 0),
        (60, 80, 120),
        (200, 40, 60),
        (128, 200, 180),
        (30, 150, 40),
        (220, 220, 90),
        (128, 128, 250),
    ]
    image = CAM.project(np.array(world, dtype=float)) + rng.normal(0, 1.5, (len(world), 2))
    cam, rms = Camera.calibrate(world, image.tolist(), W, H)
    assert rms < 3
    test = np.array([[128.0, 128.0, 30.0]])
    assert np.linalg.norm(cam.project(test) - CAM.project(test)) < 3


def test_calibration_refuses_points_all_on_the_bed() -> None:
    world = [(0, 0, 0), (256, 0, 0), (256, 256, 0), (0, 256, 0), (50, 50, 0), (100, 200, 0)]
    image = CAM.project(np.array(world, dtype=float))
    with pytest.raises(ValueError, match="one plane"):
        Camera.calibrate(world, image.tolist(), W, H)


def test_camera_saves_and_loads(tmp_path: Any) -> None:
    f = tmp_path / "cal.json"
    CAM.save(f, 0.7)
    c = Camera.load(f)
    assert c.width == W and np.allclose(c.matrix(), CAM.matrix())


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
REF = jpeg(bed_picture(1))


def test_part_where_it_should_be_passes() -> None:
    r = check(CAM, PATH, 40.0, jpeg(with_part(bed_picture(2), 40.0)), REF)
    assert r.expected_px > 100
    assert r.missing < 0.25 and r.top_missing < 0.25
    assert r.extra < 0.005


def test_part_gone_is_missing() -> None:
    r = check(CAM, PATH, 40.0, jpeg(bed_picture(2)), REF)
    assert r.missing > 0.8 and r.top_missing > 0.8


def test_part_that_stopped_growing_misses_its_top() -> None:
    # it broke off (or came loose) at 10 mm; the G-code is at 40 mm
    r = check(CAM, PATH, 40.0, jpeg(with_part(bed_picture(2), 10.0)), REF)
    assert r.missing < 0.6  # most of the outline is still there ...
    assert r.top_missing > 0.7  # ... but not the newest layers


def test_spaghetti_beside_the_part_is_extra() -> None:
    r = check(CAM, PATH, 40.0, jpeg(with_spaghetti(with_part(bed_picture(2), 40.0))), REF)
    assert r.extra > 0.02


def test_a_darker_picture_is_not_a_fault() -> None:
    r = check(CAM, PATH, 40.0, jpeg(with_part(bed_picture(2, brightness=0.85), 40.0)), REF)
    assert r.missing < 0.25 and r.extra < 0.005


def test_the_print_head_is_left_out() -> None:
    frame = with_part(bed_picture(2), 30.0)
    ref = bed_picture(1)
    for im, (x, y, z) in ((frame, (60.0, 60.0, 30.0)), (ref, (200.0, 200.0, 0.3))):
        p = CAM.project(
            np.array(
                [[x + dx, y + dy, z + dz] for dx in (-30, 30) for dy in (-30, 30) for dz in (0, 60)]
            )
        )
        from pycentauri.vision import _convex_hull

        ImageDraw.Draw(im).polygon([tuple(q) for q in _convex_hull(p)], fill=(30, 30, 30))
    r = check(CAM, PATH, 30.0, jpeg(frame), jpeg(ref), (60.0, 60.0, 30.0), (200.0, 200.0, 0.3))
    assert r.extra < 0.005 and r.missing < 0.3


def test_overlay_is_a_picture() -> None:
    r = check(CAM, PATH, 40.0, jpeg(bed_picture(2)), REF)
    assert Image.open(io.BytesIO(r.overlay)).size == (W, H)


# ------------------------------------------------------------------ the monitor
def st(code: int, layer: int, z: float) -> Any:
    return SimpleNamespace(
        print_status=code,
        filename="box.gcode",
        coord=(128.0, 250.0, z),
        print_info=SimpleNamespace(current_layer=layer),
    )


async def test_monitor_takes_a_reference_and_alarms_after_three_bad_checks(tmp_path: Any) -> None:
    cal = tmp_path / "cal.json"
    CAM.save(cal)
    frames = {"now": jpeg(bed_picture(1))}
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
    mon.observe(st(PrintStatus.PREHEATING, 0, 5.0))  # empty bed: the reference
    await mon.wait_pending()
    frames["now"] = jpeg(with_part(bed_picture(2), 30.0))
    for _ in range(3):  # printing fine
        clock.t += 61
        mon.observe(st(PrintStatus.PRINTING, 150, 30.0))
        await mon.wait_pending()
    assert alarms == []
    assert mon.last is not None and mon.last.missing < 0.3
    frames["now"] = jpeg(bed_picture(3))  # the part has gone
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
    mon.observe(st(PrintStatus.PREHEATING, 0, 5.0))
    mon.observe(st(PrintStatus.PRINTING, 10, 20.0))
    await mon.wait_pending()
    assert calls == []
