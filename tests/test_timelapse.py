"""pycentauri.timelapse: a picture per percent of every print."""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("PIL")
from PIL import Image

from pycentauri.timelapse import TimelapseConfig, TimelapseRecorder, valid_id


def jpeg(w: int = 1920, h: int = 1080, shade: int = 100) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (shade, shade, shade)).save(buf, "JPEG")
    return buf.getvalue()


def st(code: int, pct: int | None, name: str = "box.gcode", layer: int = 5) -> Any:
    return SimpleNamespace(
        print_status=code,
        filename=name,
        print_info=SimpleNamespace(progress=pct, current_layer=layer),
    )


def rig(tmp: Path, keep: int = 50) -> tuple[TimelapseRecorder, list[int], SimpleNamespace]:
    shots: list[int] = []
    clock = SimpleNamespace(t=1_700_000_000.0)

    async def snap() -> bytes:
        shots.append(1)
        return jpeg()

    rec = TimelapseRecorder(
        TimelapseConfig(root=tmp, keep=keep), snapshot=snap, now=lambda: clock.t
    )
    return rec, shots, clock


async def test_a_picture_per_percent_and_one_at_the_end(tmp_path: Path) -> None:
    rec, _, clock = rig(tmp_path)
    rec.observe(st(16, 0))  # heating: nothing yet
    for pct in [0, 0, 1, 1, 2, 5, 5, 99, 100]:
        clock.t += 60
        rec.observe(st(13, pct))
        await rec.wait_pending()
    rec.observe(st(9, 100))  # completed
    await rec.wait_pending()
    [p] = rec.list()
    assert p["frames"] == 7 and p["result"] == "completed" and not p["recording"]
    m = rec.meta(p["id"])
    assert m is not None
    assert [f["pct"] for f in m["frames"]] == [
        0,
        1,
        2,
        5,
        99,
        100,
        100,
    ]  # the last: the finished part
    path = rec.frame_path(p["id"], 0)
    assert path is not None and Image.open(path).size == (960, 540)  # scaled down for the browser


async def test_a_new_file_starts_a_new_timelapse_and_old_ones_are_pruned(tmp_path: Path) -> None:
    rec, _, clock = rig(tmp_path, keep=2)
    for name in ("a.gcode", "b.gcode", "c.gcode"):
        clock.t += 3600
        rec.observe(st(13, 10, name))
        await rec.wait_pending()
        rec.observe(st(8, 10, name))  # stopped
        await rec.wait_pending()
    ids = [p["id"] for p in rec.list()]
    assert len(ids) == 2 and ids[0].endswith("-c") and ids[1].endswith("-b")
    assert rec.list()[0]["result"] == "stopped"


async def test_switched_off_records_nothing(tmp_path: Path) -> None:
    rec, shots, _ = rig(tmp_path)
    rec.config.enabled = False
    rec.observe(st(13, 1))
    await rec.wait_pending()
    assert shots == [] and rec.list() == []


async def test_ids_are_checked(tmp_path: Path) -> None:
    rec, _, _ = rig(tmp_path)
    assert not valid_id("../etc") and not valid_id("20260101-000000-a/b")
    assert valid_id("20260101-000000-box_v2.gcode")
    assert rec.meta("../../x") is None and rec.frame_path("..", 0) is None
    assert not rec.delete("../x")


async def test_a_recording_print_cant_be_deleted(tmp_path: Path) -> None:
    rec, _, _ = rig(tmp_path)
    rec.observe(st(13, 3))
    await rec.wait_pending()
    [p] = rec.list()
    assert p["recording"] and not rec.delete(p["id"])
    rec.observe(st(9, 100))
    await rec.wait_pending()
    assert rec.delete(p["id"]) and rec.list() == []
    assert json.dumps(rec.list()) == "[]"
