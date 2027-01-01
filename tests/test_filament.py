"""pycentauri.filament: filament left per CANVAS roll."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from pycentauri.filament import FilamentTracker, per_roll, read_usage

ONE = [
    "G90",
    "CANVAS_SET_COLOR_TABLE T=0 CHANNEL=0 ; T0 = CANVAS roll 1",
    "T0",
    "G1 X1 E1",
    "; filament used [mm] = 20956.46",
    "; filament used [g] = 63.01",
]
TWO = [
    "; start_gcode = ...CANVAS_SET_COLOR_TABLE T=0 CHANNEL=3 (a comment: ignored)",
    "CANVAS_SET_COLOR_TABLE T=0,1 CHANNEL=1,3",
    "; filament used [g] = 12.5, 3.25",
]


def test_read_usage_and_rolls() -> None:
    assert read_usage(ONE) == ([63.01], {0: 1})
    g, t = read_usage(TWO)
    assert g == [12.5, 3.25] and t == {0: 2, 1: 4}
    assert per_roll(g, t, None) == {2: 12.5, 4: 3.25}
    # no table: one colour comes from the roll the CANVAS unit reports as active
    assert per_roll([40.0], None, 3) == {3: 40.0}
    assert per_roll([40.0, 0.0, 5.0], None, None) == {1: 40.0, 3: 5.0}


def st(code: int, pct: int = 0, name: str = "box.gcode") -> Any:
    return SimpleNamespace(
        print_status=code, filename=name, print_info=SimpleNamespace(progress=pct)
    )


def canvas(trays: list[tuple[int, str, str]], active: int = -1) -> Any:
    return SimpleNamespace(
        active_canvas_id=0,
        active_tray_id=active,
        canvas_list=[
            SimpleNamespace(
                canvas_id=0,
                tray_list=[
                    SimpleNamespace(
                        tray_id=i,
                        filament_name=n,
                        filament_type="PLA",
                        filament_color=c,
                        filament_code="",
                        status=1,
                    )
                    for i, n, c in trays
                ],
            )
        ],
    )


def rig(
    tmp: Path, gcode: list[str], cs: Any = None
) -> tuple[FilamentTracker, list[tuple[str, str]]]:
    warned: list[tuple[str, str]] = []

    async def fetch(name: str) -> list[str]:
        return gcode

    async def can() -> Any:
        return cs

    async def warn(t: str, b: str) -> None:
        warned.append((t, b))

    tr = FilamentTracker(
        tmp / "filament.json",
        fetch_gcode=fetch,
        canvas=can if cs else None,
        warn=warn,
        now=lambda: 1000.0,
    )
    return tr, warned


async def test_a_finished_print_is_booked_and_saved(tmp_path: Path) -> None:
    tr, warned = rig(tmp_path, ONE)
    tr.set_roll(1, full=True)
    tr.observe(st(13, 1))
    await tr.wait_pending()
    assert tr.public()["printing"]["need_g"] == {"1": 63.0}
    tr.observe(st(13, 100))
    tr.observe(st(9, 100))
    await tr.wait_pending()
    assert tr.state.rolls[1].remaining_g == 937.0 and warned == []
    d = json.loads((tmp_path / "filament.json").read_text())
    assert d["rolls"]["1"]["remaining_g"] == 937.0 and d["history"][0]["grams"] == 63.0
    again = FilamentTracker(tmp_path / "filament.json", fetch_gcode=None)  # type: ignore[arg-type]
    assert again.state.rolls[1].remaining_g == 937.0


async def test_a_stopped_print_books_its_share(tmp_path: Path) -> None:
    tr, _ = rig(tmp_path, ONE)
    tr.set_roll(1, remaining_g=500)
    tr.observe(st(13, 0))
    await tr.wait_pending()
    tr.observe(st(13, 40))
    tr.observe(st(8, 40))
    await tr.wait_pending()
    assert tr.state.rolls[1].remaining_g == round(500 - 63.01 * 0.4, 1)
    assert tr.state.history[-1].result == "stopped"


async def test_warns_when_a_print_wont_fit_and_when_low(tmp_path: Path) -> None:
    tr, warned = rig(tmp_path, ONE)
    tr.set_roll(1, remaining_g=70)  # 63 g + 15 g margin doesn't fit
    tr.observe(st(13, 0))
    await tr.wait_pending()
    assert warned and "roll 1 has about 70 g left, this print needs 63 g" in warned[0][1]
    tr.observe(st(9, 100))
    await tr.wait_pending()
    assert warned[-1][0] == "Filament low" and "about 7 g" in warned[-1][1]


async def test_setting_by_hand(tmp_path: Path) -> None:
    tr, _ = rig(tmp_path, ONE)
    r = tr.set_roll(2, spool_g=750, empty_spool_g=180)
    assert r.remaining_g is None and r.spool_g == 750
    assert tr.set_roll(2, full=True).remaining_g == 750
    assert (
        tr.set_roll(2, weighed_g=600).remaining_g == 420
    )  # 600 g on the scale less the 180 g spool
    assert tr.set_roll(2, remaining_g=-5).remaining_g == 0


async def test_a_new_filament_in_a_roll_is_flagged_until_set(tmp_path: Path) -> None:
    tr, _ = rig(tmp_path, ONE)
    tr.canvas_update(canvas([(0, "PLA Matte", "#f5c400")]))
    tr.set_roll(1, full=True)
    tr.canvas_update(canvas([(0, "PLA Matte", "#f5c400")]))
    assert not tr.state.rolls[1].changed
    tr.canvas_update(canvas([(0, "PLA Silk", "#ff0000")]))
    assert tr.state.rolls[1].changed
    tr.set_roll(1, remaining_g=300)
    assert not tr.state.rolls[1].changed


async def test_single_colour_without_a_table_uses_the_active_roll(tmp_path: Path) -> None:
    gcode = ["; filament used [g] = 20"]
    tr, _ = rig(tmp_path, gcode, cs=canvas([(0, "A", "#fff"), (2, "C", "#000")], active=2))
    tr.set_roll(3, remaining_g=100)
    tr.observe(st(13, 0))
    await tr.wait_pending()
    tr.observe(st(9, 100))
    await tr.wait_pending()
    assert tr.state.rolls[3].remaining_g == 80
