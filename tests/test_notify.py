"""Print-end notifications (pycentauri.notify)."""

from __future__ import annotations

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from typing import Any

from pycentauri.models import PrintStatus
from pycentauri.notify import Message, PrintNotifier, ntfy_sender


def st(code: int | None, name: str | None = "cones.gcode", bed: float | None = 60.0) -> Any:
    return SimpleNamespace(print_status=code, filename=name, temp_bed=bed)


class Box:
    def __init__(self) -> None:
        self.sent: list[Message] = []

    async def send(self, msg: Message) -> None:
        self.sent.append(msg)


async def test_finished_print_is_announced_when_the_bed_has_cooled() -> None:
    box = Box()
    n = PrintNotifier(box.send, bed_temp_c=40, max_wait_s=3600)
    n.observe(st(PrintStatus.PRINTING, bed=60))
    n.observe(st(PrintStatus.COMPLETED, bed=59))
    n.observe(st(PrintStatus.COMPLETED, bed=48))
    await asyncio.sleep(0.01)
    assert box.sent == []  # still warm
    n.observe(st(PrintStatus.IDLE, bed=39.6))
    await n.wait_pending()
    assert len(box.sent) == 1
    assert box.sent[0].title == "Print finished"
    assert "cones.gcode" in box.sent[0].body
    assert "40 °C" in box.sent[0].body
    # later updates don't repeat it
    n.observe(st(PrintStatus.IDLE, bed=30))
    await n.wait_pending()
    assert len(box.sent) == 1


async def test_finished_print_falls_back_to_the_timer_without_temperatures() -> None:
    box = Box()
    n = PrintNotifier(box.send, bed_temp_c=40, max_wait_s=0.05)
    n.observe(st(PrintStatus.PRINTING, bed=None))
    n.observe(st(PrintStatus.COMPLETED, bed=None))
    await n.wait_pending()
    assert len(box.sent) == 1
    assert "finished" in box.sent[0].body


async def test_bed_already_cool_at_the_end_announces_at_once() -> None:
    box = Box()
    n = PrintNotifier(box.send, bed_temp_c=40, max_wait_s=3600)
    n.observe(st(PrintStatus.PRINTING, bed=35))  # e.g. a print with the bed heater off
    n.observe(st(PrintStatus.COMPLETED, bed=35))
    await n.wait_pending()
    assert len(box.sent) == 1


async def test_finished_print_already_on_the_bed_at_startup_sends_nothing() -> None:
    box = Box()
    n = PrintNotifier(box.send, max_wait_s=0)
    n.observe(st(PrintStatus.COMPLETED))
    n.observe(st(PrintStatus.IDLE))
    await n.wait_pending()
    assert box.sent == []


async def test_stopped_and_failed_prints_are_announced_at_once() -> None:
    box = Box()
    n = PrintNotifier(box.send, max_wait_s=3600)
    n.observe(st(PrintStatus.PRINTING))
    n.observe(st(PrintStatus.STOPPED))
    await n.wait_pending()
    n.observe(st(PrintStatus.PREHEATING))
    n.observe(st(PrintStatus.ERROR))
    await n.wait_pending()
    assert [m.title for m in box.sent] == ["Print stopped", "Print failed"]
    assert box.sent[1].priority == "high"


async def test_starting_a_new_print_cancels_the_waiting_message() -> None:
    box = Box()
    n = PrintNotifier(box.send, max_wait_s=0.05)
    n.observe(st(PrintStatus.PRINTING, "a.gcode"))
    n.observe(st(PrintStatus.COMPLETED, "a.gcode"))
    n.observe(st(PrintStatus.PREHEATING, "b.gcode"))  # next print started within the delay
    await asyncio.sleep(0.08)
    assert box.sent == []


async def test_pauses_and_filament_switches_are_not_the_end() -> None:
    box = Box()
    n = PrintNotifier(box.send, max_wait_s=0)
    for code in (
        PrintStatus.PRINTING,
        PrintStatus.PAUSED,
        PrintStatus.FILAMENT_SWITCHING,
        PrintStatus.PRINTING,
    ):
        n.observe(st(code))
    await n.wait_pending()
    assert box.sent == []


async def test_file_name_is_remembered_when_the_final_update_lacks_it() -> None:
    box = Box()
    n = PrintNotifier(box.send, max_wait_s=0)
    n.observe(st(PrintStatus.PRINTING, "seesaw.gcode"))
    n.observe(st(PrintStatus.COMPLETED, None))
    await n.wait_pending()
    assert "seesaw.gcode" in box.sent[0].body


async def test_ntfy_sender_posts_title_tags_and_body() -> None:
    got: dict[str, Any] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            got["path"] = self.path
            got["title"] = self.headers.get("Title")
            got["tags"] = self.headers.get("Tags")
            got["body"] = self.rfile.read(int(self.headers["Content-Length"])).decode()
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=server.handle_request, daemon=True)
    t.start()
    url = f"http://127.0.0.1:{server.server_port}/my-topic"
    await ntfy_sender(url)(Message("Print finished", "cones.gcode finished.", "white_check_mark"))
    t.join(5)
    server.server_close()
    assert got == {
        "path": "/my-topic",
        "title": "Print finished",
        "tags": "white_check_mark",
        "body": "cones.gcode finished.",
    }


async def test_ntfy_sender_does_not_raise_when_the_server_is_down() -> None:
    await ntfy_sender("http://127.0.0.1:9/nothing", timeout=1)(Message("t", "b"))
