"""Automatic calibration (pycentauri.autocal) against a simulated printer and camera."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from pycentauri import autocal
from pycentauri.autocal import AutoCalibrator, find_nozzle, track_bed
from tests.test_vision import CAM, TEST_PTS, scene


class SimPrinter:
    """Moves when told (after homing), reports where it is, takes pictures of the scene."""

    def __init__(
        self, status: int = 0, upscale: int = 1, clamp: float = 1e9, stuck: str = ""
    ) -> None:
        self.clamp = clamp  # moves at most this far per command, silently (some firmware)
        self.stuck = stuck  # an axis that doesn't move at all
        self.upscale = upscale  # a camera with bigger pictures than the test scene's
        self.pos = [0.0, 0.0, 0.0]
        self.homed = False
        self.light = False
        self.status_code = status
        self.moves: list[tuple[str, float]] = []
        self.busy = 0

    async def status(self) -> Any:
        return SimpleNamespace(print_status=self.status_code, coord=tuple(self.pos))

    async def home_axes(self) -> None:
        self.homed, self.pos = True, [0.0, 0.0, 5.0]
        self.busy = 3  # like the real one: busy for a while after accepting the command

    async def move_axes(self, axis: str, step: float) -> None:
        if not self.homed:
            raise RuntimeError("error_code=1003")
        if self.busy > 0:
            self.busy -= 1
            raise RuntimeError("CC2 method 1027 returned error_code=1009")
        if abs(step) > 50.0 + 1e-9:
            raise RuntimeError("error_code=1003")  # at most 50 mm per move here
        i = "XYZ".index(axis)
        if axis in self.stuck:
            return
        step = max(-self.clamp, min(self.clamp, step))
        self.pos[i] = min(256.0, max(0.0, self.pos[i] + step))
        self.moves.append((axis, step))

    async def set_light(self, on: bool) -> None:
        self.light = on

    async def snapshot(self) -> bytes:
        x, y, z = self.pos
        pic = scene(z, None, head=(x, y), seed=int(x + y + z))
        if self.upscale == 1:
            return pic
        import io

        from PIL import Image

        im = Image.open(io.BytesIO(pic))
        im = im.resize(
            (im.width * self.upscale, im.height * self.upscale), Image.Resampling.BICUBIC
        )
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=92)
        return buf.getvalue()


async def nosleep(_: float) -> None:
    return None


def test_the_nozzle_is_found_in_each_picture() -> None:
    pics = [scene(230.0, None, head=xy, seed=i) for i, xy in enumerate(autocal.HEAD_GRID)]
    found = find_nozzle(pics)
    assert all(p is not None for p in found)
    for (x, y), p in zip(autocal.HEAD_GRID, found, strict=True):
        truth = CAM.project(np.array([[x, y, 0.0]]))[0]  # the nozzle tip
        assert np.hypot(*(np.array(p) - truth)) < 5


def test_spots_on_the_bed_are_followed_down() -> None:
    zs = autocal.BED_ZS[:8]
    tracks = track_bed([scene(z, None, head=autocal.PARK, seed=int(z)) for z in zs], zs)
    assert len(tracks) >= 8
    long = [t for t in tracks.values() if len(t) == len(zs)]
    assert len(long) >= 5


async def test_the_whole_calibration_on_a_simulated_printer() -> None:
    printer = SimPrinter()
    saved: dict[str, Any] = {}

    def save(cam: Any, rms: float, chamber: bytes, pos: tuple[float, ...]) -> None:
        saved.update(cam=cam, rms=rms, chamber=chamber, pos=pos)

    cal = AutoCalibrator(lambda: printer, save=save, min_interval_s=0, settle_s=0, sleep=nosleep)
    p = await cal.run()
    assert p.state == "done", p.error
    assert printer.light and printer.homed
    cam = saved["cam"]
    assert saved["pos"][2] == autocal.HEAD_STAGE_Z  # the empty chamber: the bed out of view
    err = np.linalg.norm(cam.project(TEST_PTS) - CAM.project(TEST_PTS), axis=1)
    assert err.max() < 8, err  # at 640 px wide; the check compares at 320
    assert p.result["points"] > 50 and p.done == p.total


async def test_it_wont_move_a_busy_printer() -> None:
    printer = SimPrinter(status=13)
    cal = AutoCalibrator(
        lambda: printer, save=lambda *a: None, min_interval_s=0, settle_s=0, sleep=nosleep
    )
    p = await cal.run()
    assert p.state == "failed" and "busy" in (p.error or "") and printer.moves == []


@pytest.mark.parametrize("bad", ["home", "stuck"])
async def test_a_printer_that_doesnt_move_fails_cleanly(bad: str) -> None:
    printer = SimPrinter()
    if bad == "home":

        async def no_home() -> None:
            raise RuntimeError("error_code=1003")

        printer.home_axes = no_home  # type: ignore[method-assign]
    else:

        async def stuck(axis: str, step: float) -> None:
            return None

        printer.homed = True
        printer.move_axes = stuck  # type: ignore[method-assign]
    cal = AutoCalibrator(
        lambda: printer, save=lambda *a: None, min_interval_s=0, settle_s=0, sleep=nosleep
    )
    p = await cal.run()
    assert p.state == "failed" and p.error


async def test_a_camera_with_bigger_pictures_works_the_same(tmp_path: Any) -> None:
    printer = SimPrinter(upscale=2)  # 1280 x 720, like a real camera
    saved: dict[str, Any] = {}
    cal = AutoCalibrator(
        lambda: printer,
        save=lambda c, r, ch, pos: saved.update(cam=c),
        min_interval_s=0,
        settle_s=0,
        sleep=nosleep,
        keep_dir=tmp_path,
    )
    p = await cal.run()
    assert p.state == "done", p.error
    cam = saved["cam"]
    assert cam.width == 1280
    err = np.linalg.norm(cam.project(TEST_PTS) - CAM.project(TEST_PTS) * 2, axis=1)
    # near the nozzle's plane as sharp as at 640 px; the far corner and 120 mm down are
    # extrapolated, and the scaled-up (blurred) test pictures cost a little there
    assert err[[0, 2]].max() < 10 and err.max() < 30, err
    names = {f.name for f in tmp_path.iterdir()}
    assert (
        "chamber.jpg" in names
        and "head_0.json" in names
        and len([n for n in names if n.startswith("bed_")]) == 2 * len(autocal.BED_ZS)
    )


async def test_moves_learn_a_limit_per_command_and_a_stuck_axis_fails_clearly(
    tmp_path: Any,
) -> None:
    printer = SimPrinter(clamp=10.0)
    cal = AutoCalibrator(
        lambda: printer,
        save=lambda *a: None,
        min_interval_s=0,
        settle_s=0,
        sleep=nosleep,
        keep_dir=tmp_path,
    )
    cal._keep_start()
    await cal._busy_retry(printer.home_axes)
    pos = await cal._goto(z=230.0, x=128.0)
    assert abs(pos[2] - 230.0) < 0.3 and abs(pos[0] - 128.0) < 0.3
    assert cal._limits == {"Z": 10.0, "X": 10.0}  # learned from the first piece of each axis
    assert "at most 10 mm per command" in (tmp_path / "log.txt").read_text()

    stuck = SimPrinter(stuck="Z")
    cal2 = AutoCalibrator(
        lambda: stuck, save=lambda *a: None, min_interval_s=0, settle_s=0, sleep=nosleep
    )
    stuck.homed = True
    with pytest.raises(RuntimeError, match="doesn't move its Z axis"):
        await cal2._goto(z=230.0)


async def test_a_roughly_found_nozzle_is_kept(tmp_path: Any, monkeypatch: Any) -> None:
    # the nozzle tip found to a few pixels only, as on a real camera; the plate spots fit
    # to a pixel: one shared tolerance used to throw every nozzle point out
    real = autocal.find_nozzle
    rng = np.random.default_rng(3)

    def rough(pics: Any) -> Any:
        return [
            None if p is None else (p[0] + rng.uniform(-5, 5), p[1] + rng.uniform(-5, 5))
            for p in real(pics)
        ]

    monkeypatch.setattr(autocal, "find_nozzle", rough)
    printer = SimPrinter()
    cal = AutoCalibrator(
        lambda: printer,
        save=lambda *a: None,
        min_interval_s=0,
        settle_s=0,
        sleep=nosleep,
        keep_dir=tmp_path,
    )
    p = await cal.run()
    assert p.state == "done", (p.error, p.log[-6:])
    assert (tmp_path / "found.jpg").is_file()
    assert any(line.split(" ", 1)[1].startswith("nozzle points off by") for line in p.log)


def test_a_speckled_plate_is_followed() -> None:
    # textured PEI: fine speckle and no marks, plus glints that don't move with the plate
    from tests.test_vision import scene as vscene

    zs = autocal.BED_ZS
    pics = [vscene(z, None, seed=int(z), speckle=True) for z in zs]
    stats: dict[str, Any] = {}
    tracks = autocal.track_bed(pics, zs, stats=stats)
    assert len(tracks) >= 40, stats
    assert set(stats["lost"]) == {
        "edge of the picture",
        "no good match",
        "didn't move",
        "partly still",
    }
