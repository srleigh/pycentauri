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

    def __init__(self, status: int = 0) -> None:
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
        self.pos[i] = min(256.0, max(0.0, self.pos[i] + step))
        self.moves.append((axis, step))

    async def set_light(self, on: bool) -> None:
        self.light = on

    async def snapshot(self) -> bytes:
        x, y, z = self.pos
        return scene(z, None, head=(x, y), seed=int(x + y + z))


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
    assert saved["pos"][2] == max(autocal.BED_ZS)  # the empty chamber: the bed lowest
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
