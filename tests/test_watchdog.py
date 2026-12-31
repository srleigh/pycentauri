"""Print watchdog (pycentauri.watchdog)."""

from __future__ import annotations

import base64
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from typing import Any

from pycentauri.models import PrintStatus
from pycentauri.notify import Message, ntfy_sender
from pycentauri.watchdog import PrintWatchdog, WatchdogConfig


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class Box:
    def __init__(self) -> None:
        self.sent: list[Message] = []

    async def send(self, msg: Message) -> None:
        self.sent.append(msg)


def st(
    code: int = PrintStatus.PRINTING,
    layer: int | None = 1,
    *,
    total: int | None = 900,
    name: str = "core_module.gcode",
    nozzle: float | None = 220.0,
    nozzle_target: float | None = 220.0,
    bed: float | None = 60.0,
    bed_target: float | None = 60.0,
    err: int | None = 0,
) -> Any:
    info = SimpleNamespace(current_layer=layer, total_layer=total, err_num=err)
    return SimpleNamespace(
        print_status=code,
        print_info=info,
        filename=name,
        temp_nozzle=nozzle,
        temp_nozzle_target=nozzle_target,
        temp_bed=bed,
        temp_bed_target=bed_target,
    )


def make(**cfg: Any) -> tuple[PrintWatchdog, Box, Clock]:
    box, clock = Box(), Clock()
    return PrintWatchdog(box.send, WatchdogConfig(**cfg), now=clock), box, clock


def run_layers(dog: PrintWatchdog, clock: Clock, n: int, seconds: float, start: int = 1) -> int:
    """n layers of `seconds` each, a status every 10 s."""
    layer = start
    for _ in range(n):
        for _ in range(int(seconds // 10)):
            clock.t += 10
            dog.observe(st(layer=layer))
        layer += 1
        dog.observe(st(layer=layer))
    return layer


async def test_steady_print_raises_nothing() -> None:
    dog, box, clock = make()
    dog.observe(st(layer=1))
    run_layers(dog, clock, 30, 60)
    await dog.wait_pending()
    assert box.sent == []


async def test_a_stalled_layer_is_reported_once() -> None:
    dog, box, clock = make(stall_min=20)
    dog.observe(st(layer=1))
    layer = run_layers(dog, clock, 5, 60)
    for _ in range(int(25 * 60 / 10)):  # 25 minutes on one layer
        clock.t += 10
        dog.observe(st(layer=layer, total=900))
    await dog.wait_pending()
    assert len(box.sent) == 1
    msg = box.sent[0]
    assert msg.title == "Print not progressing"
    assert f"layer {layer} of 900" in msg.body
    assert "about 1 minute" in msg.body
    assert msg.priority == "high"


async def test_the_limit_follows_slow_layers() -> None:
    # layers of 8 minutes: 20 minutes on a layer is normal-ish, 4 x 8 = 32 is the limit
    dog, box, clock = make(stall_min=20, stall_factor=4)
    dog.observe(st(layer=1))
    layer = run_layers(dog, clock, 4, 8 * 60)
    assert abs(dog.stall_limit_s() - 32 * 60) < 1
    for _ in range(int(25 * 60 / 10)):
        clock.t += 10
        dog.observe(st(layer=layer))
    await dog.wait_pending()
    assert box.sent == []
    for _ in range(int(8 * 60 / 10)):  # now past 32 minutes
        clock.t += 10
        dog.observe(st(layer=layer))
    await dog.wait_pending()
    assert len(box.sent) == 1


async def test_paused_and_heating_time_does_not_count() -> None:
    dog, box, clock = make(stall_min=20)
    dog.observe(st(PrintStatus.PREHEATING, layer=0))
    for _ in range(int(40 * 60 / 10)):  # 40 minutes heating and levelling
        clock.t += 10
        dog.observe(st(PrintStatus.AUTO_LEVELING, layer=0))
    dog.observe(st(layer=1))
    for _ in range(int(10 * 60 / 10)):
        clock.t += 10
        dog.observe(st(layer=1))
    for _ in range(int(60 * 60 / 10)):  # an hour paused
        clock.t += 10
        dog.observe(st(PrintStatus.PAUSED, layer=1))
    for _ in range(int(5 * 60 / 10)):
        clock.t += 10
        dog.observe(st(layer=1))
    await dog.wait_pending()
    assert box.sent == []  # 15 minutes of printing on layer 1


async def test_progress_rearms_and_a_new_print_starts_fresh() -> None:
    dog, box, clock = make(stall_min=20)
    dog.observe(st(layer=1))
    for _ in range(int(21 * 60 / 10)):
        clock.t += 10
        dog.observe(st(layer=1))
    dog.observe(st(layer=2))  # it moved on: re-armed
    for _ in range(int(21 * 60 / 10)):
        clock.t += 10
        dog.observe(st(layer=2))
    await dog.wait_pending()
    assert len(box.sent) == 2
    dog.observe(st(PrintStatus.COMPLETED, layer=2))
    dog.observe(st(layer=1, name="next.gcode"))
    clock.t += 60
    dog.observe(st(layer=1, name="next.gcode"))
    await dog.wait_pending()
    assert len(box.sent) == 2


async def test_nozzle_off_target_after_reaching_it() -> None:
    dog, box, clock = make(temp_for_s=180)
    dog.observe(st(nozzle=150, nozzle_target=220))  # still heating: fine
    clock.t += 300
    dog.observe(st(nozzle=150, nozzle_target=220))
    dog.observe(st(nozzle=219))  # reached
    for _ in range(17):  # 170 s too cold: not yet
        clock.t += 10
        dog.observe(st(nozzle=190))
    await dog.wait_pending()
    assert box.sent == []
    for _ in range(3):
        clock.t += 10
        dog.observe(st(nozzle=190))
    await dog.wait_pending()
    assert len(box.sent) == 1
    assert box.sent[0].title == "Print problem: nozzle temperature"
    assert "190 °C, target 220 °C" in box.sent[0].body


async def test_a_new_target_is_not_a_fault() -> None:
    dog, box, clock = make(temp_for_s=180)
    dog.observe(st(nozzle=220, nozzle_target=220))
    for _ in range(60):  # target raised: heating up for 10 min
        clock.t += 10
        dog.observe(st(nozzle=225, nozzle_target=250))
    await dog.wait_pending()
    assert box.sent == []


async def test_error_codes_are_reported() -> None:
    dog, box, _ = make()
    dog.observe(st(err=0))
    dog.observe(st(err=1003))
    dog.observe(st(err=1003))
    await dog.wait_pending()
    assert len(box.sent) == 1
    assert "error code 1003" in box.sent[0].body


async def test_pause_and_snapshot() -> None:
    box, clock = Box(), Clock()
    paused: list[bool] = []

    async def pause() -> None:
        paused.append(True)

    async def snapshot() -> bytes:
        return b"\xff\xd8jpeg\xff\xd9"

    dog = PrintWatchdog(
        box.send, WatchdogConfig(stall_min=1, pause=True), snapshot=snapshot, pause=pause, now=clock
    )
    dog.observe(st(layer=3))
    for _ in range(7):
        clock.t += 10
        dog.observe(st(layer=3))
    await dog.wait_pending()
    assert paused == [True]
    assert box.sent[0].attachment == b"\xff\xd8jpeg\xff\xd9"
    assert box.sent[0].body.endswith("The print has been paused.")


async def test_a_failing_snapshot_still_sends_the_warning() -> None:
    box, clock = Box(), Clock()

    async def snapshot() -> bytes:
        raise RuntimeError("camera down")

    dog = PrintWatchdog(box.send, WatchdogConfig(stall_min=1), snapshot=snapshot, now=clock)
    dog.observe(st(layer=3))
    for _ in range(7):
        clock.t += 10
        dog.observe(st(layer=3))
    await dog.wait_pending()
    assert len(box.sent) == 1 and box.sent[0].attachment is None


async def test_ntfy_sender_sends_a_picture_with_the_text_in_headers() -> None:
    got: dict[str, Any] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_PUT(self) -> None:
            got["title"] = self.headers.get("Title")
            got["message"] = self.headers.get("Message")
            got["filename"] = self.headers.get("Filename")
            got["body"] = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=server.handle_request, daemon=True)
    t.start()
    url = f"http://127.0.0.1:{server.server_port}/topic"
    await ntfy_sender(url)(
        Message("Print problem: nozzle temperature", "at 190 °C", attachment=b"JPEG")
    )
    t.join(5)
    server.server_close()
    assert got["title"] == "Print problem: nozzle temperature"
    assert got["filename"] == "snapshot.jpg"
    assert got["body"] == b"JPEG"
    enc = got["message"]
    assert enc.startswith("=?UTF-8?B?") and base64.b64decode(enc[10:-2]).decode() == "at 190 °C"
