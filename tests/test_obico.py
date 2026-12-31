"""Obico's spaghetti detector (pycentauri.obico) and the watchdog's settings."""

from __future__ import annotations

import hashlib
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from pycentauri.models import PrintStatus
from pycentauri.obico import (
    INIT_SAFE_FRAME_NUM,
    Model,
    ObicoConfig,
    ObicoMonitor,
    Prediction,
    decode,
)
from pycentauri.watchdog import WatchdogConfig
from pycentauri.watchdog_settings import WatchdogSettings


def det(conf: float) -> list[Any]:
    return ["failure", conf, [100.0, 100.0, 40.0, 30.0]]


# ------------------------------------------------------------------ Obico's score
def test_clean_frames_never_fail() -> None:
    p = Prediction()
    for _ in range(200):
        p.update([det(0.05)])
    assert not p.failing(1.0)


def test_spaghetti_fails_after_the_safe_frames_and_escalates() -> None:
    # Obico scores against the printer's long-term baseline: clean prints first
    p = Prediction()
    for _ in range(200):
        p.update([det(0.05)])
    p.new_print()
    for _ in range(INIT_SAFE_FRAME_NUM - 1):
        p.update([det(1.5), det(1.0)])
    assert not p.failing(1.0)  # still in the first frames of the print
    p.update([det(1.5), det(1.0)])
    assert p.failing(1.0)  # warn
    assert p.failing(1.0, 1.75)  # and strong enough to pause
    assert p.normalized(1.0) > 2 / 3


def test_a_print_that_always_looked_like_this_is_not_a_failure() -> None:
    p = Prediction()
    for _ in range(100):
        p.update([det(0.9)])  # e.g. a textured part the detector likes: the baseline follows
    assert not p.failing(1.0)


def test_sensitivity_scales_the_score() -> None:
    p = Prediction()
    for _ in range(200):
        p.update([det(0.02)])
    for _ in range(40):
        p.update([det(0.55)])
    assert not p.failing(0.8)
    assert p.failing(1.2)


def test_long_baseline_survives_a_new_print() -> None:
    p = Prediction()
    for _ in range(50):
        p.update([det(0.2)])
    long_mean = p.rolling_mean_long
    p.new_print()
    assert p.current_frame_num == 0 and p.rolling_mean_long == long_mean


# ------------------------------------------------------------------ the model
def test_decode_keeps_confident_boxes_and_drops_overlaps() -> None:
    np = pytest.importorskip("numpy")
    boxes = np.array(
        [
            [0.10, 0.10, 0.30, 0.30],  # a
            [0.11, 0.11, 0.31, 0.31],  # overlaps a, weaker: dropped
            [0.60, 0.60, 0.80, 0.90],  # separate
            [0.40, 0.40, 0.50, 0.50],  # under the threshold
        ]
    )
    conf = np.array([0.9, 0.5, 0.3, 0.05])
    out = decode(boxes, conf, 640, 480)
    assert [round(d[1], 2) for d in out] == [0.9, 0.3]
    xc, yc, w, h = out[0][2]
    assert (round(xc), round(yc), round(w), round(h)) == (128, 96, 128, 96)


def _serve(body: bytes) -> tuple[HTTPServer, threading.Thread]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=server.handle_request, daemon=True)
    t.start()
    return server, t


async def test_model_downloads_once_and_checks_its_checksum(tmp_path: Path) -> None:
    body = b"not really a model" * 1000
    server, t = _serve(body)
    m = Model(
        tmp_path,
        url=f"http://127.0.0.1:{server.server_port}/m.onnx",
        sha256=hashlib.sha256(body).hexdigest(),
    )
    assert m.state == "missing"
    assert await m.ensure()
    t.join(5)
    server.server_close()
    assert m.state == "ready" and m.path.read_bytes() == body and m.progress == 1.0
    assert await m.ensure()  # no second download (the server is gone)


async def test_a_wrong_download_is_thrown_away(tmp_path: Path) -> None:
    server, t = _serve(b"tampered")
    m = Model(tmp_path, url=f"http://127.0.0.1:{server.server_port}/m.onnx", sha256="0" * 64)
    assert not await m.ensure()
    t.join(5)
    server.server_close()
    assert m.state == "error" and "checksum" in (m.error or "")
    assert not m.path.exists() and not list(tmp_path.iterdir())


# ------------------------------------------------------------------ the monitor
def st(code: int = PrintStatus.PRINTING, name: str = "core.gcode") -> Any:
    return SimpleNamespace(print_status=code, filename=name)


async def test_monitor_warns_then_asks_to_pause() -> None:
    clock = SimpleNamespace(t=0.0)
    alarms: list[tuple[str, bool]] = []
    seen: list[bytes] = []
    level = {"conf": 0.05}

    async def snapshot() -> bytes:
        return b"jpeg"

    def detect(jpeg: bytes) -> list[Any]:
        seen.append(jpeg)
        return [det(level["conf"])]

    mon = ObicoMonitor(
        ObicoConfig(interval_s=10),
        snapshot=snapshot,
        detect=detect,
        alarm=lambda k, t, b, p, pause: alarms.append((k, pause)),
        now=lambda: clock.t,
    )
    for _ in range(40):  # a clean print
        clock.t += 10
        mon.observe(st())
        await mon.wait_pending()
    assert alarms == []
    assert seen[0] == b"jpeg" and len(seen) == 40
    level["conf"] = 0.8  # spaghetti, moderately sure
    for _ in range(12):
        clock.t += 10
        mon.observe(st())
        await mon.wait_pending()
    assert alarms and alarms[0] == ("obico-warn", False)
    level["conf"] = 2.5  # very sure
    for _ in range(12):
        clock.t += 10
        mon.observe(st())
        await mon.wait_pending()
    assert ("obico-fail", True) in alarms
    assert len(alarms) == 2


async def test_monitor_waits_for_the_model(tmp_path: Path) -> None:
    calls: list[int] = []

    async def snapshot() -> bytes:
        calls.append(1)
        return b""

    mon = ObicoMonitor(ObicoConfig(model_dir=tmp_path), snapshot=snapshot, alarm=lambda *a: None)
    started: list[int] = []

    async def fake_ensure() -> bool:
        started.append(1)
        return False

    mon.model.ensure = fake_ensure  # type: ignore[method-assign]
    mon.observe(st())
    await mon.wait_pending()
    assert calls == [] and started == [1]  # no snapshot before the model is there


async def test_switched_off_does_nothing(tmp_path: Path) -> None:
    mon = ObicoMonitor(
        ObicoConfig(enabled=False, model_dir=tmp_path),
        snapshot=None,  # type: ignore[arg-type]
        alarm=lambda *a: None,
    )
    mon.prepare()
    mon.observe(st())
    await mon.wait_pending()
    assert mon.model.state == "missing"


# ------------------------------------------------------------------ settings
def test_settings_apply_clamp_and_persist(tmp_path: Path) -> None:
    f = tmp_path / "wd.json"
    s = WatchdogSettings(
        WatchdogConfig(enabled=False), ObicoConfig(enabled=False), None, path=f, control=True
    )
    ignored = s.apply(
        {
            "status": {"enabled": True, "stall_min": 0.1, "pause": True, "bogus": 1},
            "obico": {"enabled": True, "sensitivity": 5, "interval_s": "x"},
            "vision": {"enabled": True},
        }
    )
    assert s.status.enabled and s.status.stall_min == 1 and s.status.pause
    assert s.obico.enabled and s.obico.sensitivity == 2.0
    assert set(ignored) == {"status.bogus", "obico.interval_s", "vision"}  # no camera check here
    assert s.public()["obico"] == {"enabled": True, "interval_s": 10.0, "sensitivity": 2.0}
    s.save()
    again = WatchdogSettings(
        WatchdogConfig(enabled=False), ObicoConfig(enabled=False), None, path=f
    )
    assert again.load()
    assert again.status.enabled and again.status.stall_min == 1 and again.obico.sensitivity == 2.0


def test_settings_without_a_file_keep_the_start_values(tmp_path: Path) -> None:
    s = WatchdogSettings(
        WatchdogConfig(stall_min=33), ObicoConfig(), None, path=tmp_path / "none.json"
    )
    assert not s.load() and s.status.stall_min == 33


async def test_status_checks_switched_off_still_carry_camera_alarms() -> None:
    from pycentauri.notify import Message
    from pycentauri.watchdog import PrintWatchdog

    sent: list[Message] = []

    async def send(m: Message) -> None:
        sent.append(m)

    dog = PrintWatchdog(send, WatchdogConfig(enabled=False, stall_min=1), now=lambda: 0.0)
    dog.observe(SimpleNamespace(print_status=13, filename="a.gcode", print_info=None))
    dog.detector_alarm("obico-warn", "t", "b", None, False)
    dog.detector_alarm("obico-warn", "t", "b", None, False)  # once per print
    await dog.wait_pending()
    assert len(sent) == 1
