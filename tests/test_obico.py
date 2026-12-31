"""Obico's spaghetti detector (pycentauri.obico) and the watchdog's settings."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse

from pycentauri.models import PrintStatus
from pycentauri.obico import (
    INIT_SAFE_FRAME_NUM,
    FrameStore,
    ObicoConfig,
    ObicoMonitor,
    Prediction,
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


# ------------------------------------------------------------------ frames
def test_frames_expire() -> None:
    clock = SimpleNamespace(t=0.0)
    fs = FrameStore(ttl_s=60, now=lambda: clock.t)
    tok = fs.put(b"jpeg")
    assert fs.get(tok) == b"jpeg" and fs.get("nope") is None
    clock.t = 61
    assert fs.get(tok) is None


# ------------------------------------------------------------------ the monitor
def st(code: int = PrintStatus.PRINTING, name: str = "core.gcode") -> Any:
    return SimpleNamespace(print_status=code, filename=name)


async def test_monitor_warns_then_asks_to_pause() -> None:
    clock = SimpleNamespace(t=0.0)
    alarms: list[tuple[str, bool]] = []
    urls: list[str] = []
    level = {"conf": 0.05}

    async def snapshot() -> bytes:
        return b"jpeg"

    async def detect(url: str) -> list[Any]:
        urls.append(url)
        return [det(level["conf"])]

    frames = FrameStore()
    mon = ObicoMonitor(
        ObicoConfig(url="http://det:3333", image_base="http://me:8787", interval_s=10),
        frames,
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
    assert urls[0].startswith("http://me:8787/api/obico/frame/") and urls[0].endswith(".jpg")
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


async def test_monitor_needs_both_addresses() -> None:
    calls: list[int] = []

    async def snapshot() -> bytes:
        calls.append(1)
        return b""

    mon = ObicoMonitor(
        ObicoConfig(url="http://det:3333", image_base=""),
        FrameStore(),
        snapshot=snapshot,
        alarm=lambda *a: None,
    )
    mon.observe(st())
    await mon.wait_pending()
    assert calls == [] and not mon.active


async def test_http_detect_asks_the_detector_with_the_frame_url_and_token() -> None:
    got: dict[str, Any] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            q = urlparse(self.path)
            got["path"] = q.path
            got["img"] = parse_qs(q.query)["img"][0]
            got["auth"] = self.headers.get("Authorization")
            body = b'{"detections": [["failure", 0.61, [10, 20, 30, 40]]]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=server.handle_request, daemon=True)
    t.start()
    mon = ObicoMonitor(
        ObicoConfig(
            url=f"http://127.0.0.1:{server.server_port}", image_base="http://me", token="s3cret"
        ),
        FrameStore(),
        snapshot=lambda: None,
        alarm=lambda *a: None,  # type: ignore[arg-type,return-value]
    )
    dets = await mon._http_detect("http://me/api/obico/frame/abc.jpg")
    t.join(5)
    server.server_close()
    assert got == {
        "path": "/p/",
        "img": "http://me/api/obico/frame/abc.jpg",
        "auth": "Bearer s3cret",
    }
    assert dets[0][1] == 0.61


# ------------------------------------------------------------------ settings
def test_settings_apply_clamp_hide_the_token_and_persist(tmp_path: Path) -> None:
    f = tmp_path / "wd.json"
    s = WatchdogSettings(
        WatchdogConfig(enabled=False), ObicoConfig(enabled=False), None, path=f, control=True
    )
    ignored = s.apply(
        {
            "status": {"enabled": True, "stall_min": 0.1, "pause": True, "bogus": 1},
            "obico": {
                "enabled": True,
                "url": " http://det:3333 ",
                "token": "s3cret",
                "sensitivity": 5,
            },
            "vision": {"enabled": True},
        }
    )
    assert s.status.enabled and s.status.stall_min == 1 and s.status.pause
    assert s.obico.url == "http://det:3333" and s.obico.sensitivity == 2.0
    assert set(ignored) == {"status.bogus", "vision"}  # no camera check installed here
    pub = s.public()
    assert pub["obico"]["token_set"] is True and "token" not in pub["obico"]
    assert "s3cret" not in str(pub)
    s.save()
    assert (f.stat().st_mode & 0o777) == 0o600
    again = WatchdogSettings(
        WatchdogConfig(enabled=False), ObicoConfig(enabled=False), None, path=f
    )
    assert again.load()
    assert again.status.enabled and again.status.stall_min == 1 and again.obico.token == "s3cret"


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
