"""FastAPI HTTP server exposing the printer over REST + SSE.

A single long-lived connection (WebSocket for CC1, MQTT for CC2 — chosen
by :func:`pycentauri.connect_auto`) is held for the lifetime of the
server and reused across requests, staying well under CC1's 5-slot
limit. On connection errors a supervisor reconnects in the background
with exponential backoff.

Routes (start with ``centauri server``):

* ``GET /`` — redirect to ``/ui/`` (the web dashboard)
* ``GET /api/info`` — health, version, and connection state (JSON)
* ``GET /status`` / ``GET /attributes`` — printer state (JSON)
* ``GET /snapshot`` / ``GET /stream`` — webcam JPEG / MJPEG proxy
* ``GET /events/status`` — Server-Sent Events stream of status pushes
* ``GET /discover`` — UDP LAN scan (finds CC1s)
* ``GET /canvas`` — Canvas multi-filament state (CC2)
* ``GET /files`` / ``GET /disk`` / ``GET /history`` — file list, disk usage
  (CC2), and print history (both models)
* ``GET|POST /api/rtsp*`` — RTSP bridge state/control (with ``--rtsp``)
* ``POST /print/{start,pause,resume,stop,speed,fan,temperature}``,
  ``POST /canvas/refill``, ``POST /light``, ``POST /files/upload``, and
  ``POST /files/delete`` — registered only with ``--enable-control``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import subprocess
import tempfile
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.resources import files as resource_files
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse

from pycentauri import __version__, mjpeg_broadcast, paths
from pycentauri import rtsp as rtsp_module
from pycentauri import thumbnail as thumbnail_module
from pycentauri.camera import CAMERA_PATH
from pycentauri.client import (
    ControlDisabledError,
    Printer,
    PrinterError,
    RequestTimeoutError,
)
from pycentauri.connect import connect_auto
from pycentauri.discovery import DiscoveredPrinter
from pycentauri.discovery import discover as lan_discover
from pycentauri.notify import NotifyConfig, PrintNotifier, ntfy_sender
from pycentauri.obico import ObicoConfig, ObicoMonitor
from pycentauri.timelapse import TimelapseConfig, TimelapseRecorder, valid_id
from pycentauri.watchdog import PrintWatchdog, WatchdogConfig
from pycentauri.watchdog_settings import WatchdogSettings

log = logging.getLogger(__name__)

RECONNECT_BACKOFF_START = 1.0
RECONNECT_BACKOFF_MAX = 30.0


class PrinterManager:
    """Owns a single long-lived :class:`Printer` connection for the whole server.

    Runs a background supervisor that keeps a connection open, reconnects
    with exponential backoff on failure, and re-subscribes to status pushes
    after each reconnect. The Printer instance is exposed via :attr:`printer`
    for tool use — callers that need write operations should pass
    ``enable_control=True`` at construction.
    """

    def __init__(
        self,
        host: str,
        *,
        enable_control: bool = False,
        mainboard_id: str | None = None,
        access_code: str | None = None,
        rtsp_config: rtsp_module.RtspConfig | None = None,
    ) -> None:
        self.host = host
        self.enable_control = enable_control
        self.access_code = access_code
        self._mainboard_id = mainboard_id
        self._rtsp_config = rtsp_config
        self._printer: Printer | None = None
        self._supervisor: asyncio.Task[None] | None = None
        self._ready = asyncio.Event()
        self._closing = False
        # One shared upstream camera connection for all browsers — the
        # printer's MJPEG server starves under connection churn.
        self.camera = mjpeg_broadcast.CameraBroadcaster(
            lambda: f"http://{self.host}:{self.printer.camera_port}{CAMERA_PATH}"
        )

    @property
    def printer(self) -> Printer:
        """The currently active Printer. Raises if not connected."""
        if self._printer is None or self._printer._closed:
            raise HTTPException(status_code=503, detail="printer connection not ready")
        return self._printer

    async def start(self) -> None:
        """Launch the supervisor task and wait for the first connection."""
        self._supervisor = asyncio.create_task(self._run(), name="pycentauri-supervisor")
        # Don't block startup indefinitely; server is still useful even while
        # reconnecting (endpoints will 503 cleanly).
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._ready.wait(), timeout=10.0)

    async def stop(self) -> None:
        self._closing = True
        with contextlib.suppress(Exception):
            await self.camera.close()
        if self._supervisor is not None and not self._supervisor.done():
            self._supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._supervisor
        if self._printer is not None:
            with contextlib.suppress(Exception):
                await self._printer.close()

    async def _run(self) -> None:
        backoff = RECONNECT_BACKOFF_START
        while not self._closing:
            # Learn the mainboard via discovery if we don't have one yet.
            if self._mainboard_id is None:
                found = await lan_discover(timeout=1.5, retries=2)
                for p in found:
                    if p.host == self.host and p.mainboard_id:
                        self._mainboard_id = p.mainboard_id
                        log.info("learned mainboard id %s", self._mainboard_id)
                        break

            try:
                self._printer = await connect_auto(
                    self.host,
                    enable_control=self.enable_control,
                    mainboard_id=self._mainboard_id,
                    access_code=self.access_code,
                )
                # CC1: prime subscription so status pushes flow.
                # CC2: no-op (status is polled or pushed via MQTT).
                if hasattr(self._printer, "_ensure_subscribed"):
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(
                            self._printer._ensure_subscribed(),
                            timeout=5.0,
                        )
                log.info("connected to %s", self.host)
                # The MJPEG port differs per model (CC1 :3031, CC2 :8080)
                # and we only know which we got after connecting.
                if self._rtsp_config is not None:
                    self._rtsp_config.camera_port = self._printer.camera_port
                self._ready.set()
                backoff = RECONNECT_BACKOFF_START
                # CC1: hold until the WS reader dies (disconnect).
                # CC2: hold until the MQTT loop ends (or we close).
                reader = getattr(self._printer, "_reader", None)
                if reader is not None:
                    await reader
                else:
                    # CC2: just sleep until closed; the MQTT loop_start
                    # thread handles reconnects internally.
                    while not self._closing and not self._printer._closed:
                        await asyncio.sleep(2.0)
            except Exception as e:
                log.warning("connection to %s failed: %r", self.host, e)

            if self._closing:
                break
            self._ready.clear()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, RECONNECT_BACKOFF_MAX)


class RtspController:
    """Start / stop a MediaMTX subprocess on demand from the HTTP server.

    Designed to be held on ``app.state`` alongside the PrinterManager and
    driven by the web UI. Idempotent: multiple start calls while already
    running are a no-op; stop on a stopped server is a no-op.
    """

    def __init__(self, cfg: rtsp_module.RtspConfig) -> None:
        self.cfg = cfg
        self._proc: subprocess.Popen[bytes] | None = None
        self._cfg_path: str | None = None
        self._last_error: str | None = None
        self._lock = asyncio.Lock()

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def urls(self, advertised_host: str | None = None) -> list[str]:
        return rtsp_module.build_urls(self.cfg, advertised_host=advertised_host)

    def available(self) -> bool:
        try:
            rtsp_module.ensure_binaries(self.cfg)
            return True
        except rtsp_module.RtspError:
            return False

    def unavailable_reason(self) -> str | None:
        try:
            rtsp_module.ensure_binaries(self.cfg)
            return None
        except rtsp_module.RtspError as err:
            return str(err)

    async def start(self) -> None:
        async with self._lock:
            if self.running:
                return
            # The subprocess spawn itself is fast but blocks briefly; run it
            # in a thread so we don't stall the event loop.
            loop = asyncio.get_running_loop()
            try:
                proc, cfg_path = await loop.run_in_executor(
                    None, rtsp_module.start_detached, self.cfg
                )
            except rtsp_module.RtspError as err:
                self._last_error = str(err)
                raise
            self._proc = proc
            self._cfg_path = cfg_path
            self._last_error = None

    async def stop(self) -> None:
        async with self._lock:
            proc, cfg_path = self._proc, self._cfg_path
            self._proc = None
            self._cfg_path = None
        if proc is None and cfg_path is None:
            return
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, rtsp_module.stop_detached, proc, cfg_path)


# --- Pydantic request bodies ------------------------------------------------


class StartPrintBody(BaseModel):
    filename: str = Field(..., description="File name as it appears on the printer.")
    storage: str = Field("local", description="'local' or 'udisk'.")
    auto_leveling: bool = True
    timelapse: bool = False


class PrintSpeedBody(BaseModel):
    """Print-speed mode. Firmware accepts only 4 discrete values."""

    mode: str | int = Field(
        ...,
        description=(
            "Mode name ('silent'|'balanced'|'sport'|'ludicrous') or "
            "the corresponding PrintSpeedPct value (50|100|130|160)."
        ),
    )


class FanSpeedBody(BaseModel):
    model: int | None = Field(None, ge=0, le=100)
    auxiliary: int | None = Field(None, ge=0, le=100)
    chamber: int | None = Field(None, ge=0, le=100)


class TemperatureBody(BaseModel):
    nozzle: float | None = Field(None, ge=0, le=300)
    bed: float | None = Field(None, ge=0, le=110)
    chamber: float | None = Field(None, ge=0, le=60)


class CalPoint(BaseModel):
    """A calibration click: ``kind`` "nozzle" (the nozzle tip; x, y the printer's position),
    "mark" (a mark on the bed called ``name``; z the printer's z when captured) or "line"
    (a point on the straight edge ``name``); u, v where it is in the picture (px);
    ``capture`` the capture it was clicked in."""

    kind: str = "nozzle"
    name: str | None = None
    capture: str | None = None
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0
    u: float
    v: float


class FilamentBody(BaseModel):
    remaining_g: float | None = None
    full: bool = False
    weighed_g: float | None = None
    spool_g: float | None = None
    empty_spool_g: float | None = None


class CalBody(BaseModel):
    points: list[CalPoint]
    width: int
    height: int


class RefillBody(BaseModel):
    enabled: bool = Field(..., description="true to enable auto-refill, false to disable.")


class LightBody(BaseModel):
    on: bool = Field(..., description="true to turn the chamber light on, false for off.")


# --- Dependency helpers -----------------------------------------------------


def _check_filename(filename: str) -> None:
    """Reject names that could leave the printer's file folder."""
    if not filename:
        raise HTTPException(status_code=400, detail="filename is required")
    if (
        "/" in filename
        or "\\" in filename
        or filename in (".", "..")
        or any(ord(c) < 32 for c in filename)
    ):
        raise HTTPException(status_code=400, detail="invalid filename")


def get_manager(request: Request) -> PrinterManager:
    mgr: PrinterManager | None = getattr(request.app.state, "manager", None)
    if mgr is None:
        raise HTTPException(status_code=503, detail="printer manager not initialised")
    return mgr


def require_control(manager: PrinterManager = Depends(get_manager)) -> PrinterManager:
    if not manager.enable_control:
        raise HTTPException(
            status_code=403,
            detail=(
                "control actions are disabled. Launch the server with "
                "--enable-control to enable POST /print/* endpoints."
            ),
        )
    return manager


# --- App factory ------------------------------------------------------------


# --- optional PyPI update check (opt-in via --check-updates) ----------------

PYPI_JSON_URL = "https://pypi.org/pypi/pycentauri/json"
UPDATE_CHECK_INTERVAL_S = 12 * 3600


class _UpdateState:
    """The latest version seen on PyPI, or ``None`` until a successful check."""

    def __init__(self) -> None:
        self.latest: str | None = None


def _update_available(current: str, latest: str | None) -> bool:
    """True when ``latest`` (from PyPI) is a newer release than ``current``.

    Uses PEP 440 parsing so a locally-run dev build that's *ahead* of PyPI
    (e.g. between commit and publish) never shows a spurious "update".
    """
    if not latest:
        return False
    try:
        from packaging.version import InvalidVersion, parse

        try:
            return parse(latest) > parse(current)
        except InvalidVersion:
            return False
    except Exception:
        return False


async def _update_check_loop(state: _UpdateState) -> None:
    """Poll PyPI for the latest version on an interval. Fail-silent.

    This is the single outbound (non-printer) call in the whole server, and
    it runs only when ``--check-updates`` is set. It reads a version string
    and sends nothing about the user or the printer.
    """
    import httpx

    while True:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(PYPI_JSON_URL, headers={"Accept": "application/json"})
            if resp.status_code == 200:
                latest = (resp.json().get("info") or {}).get("version")
                if isinstance(latest, str):
                    state.latest = latest
        except Exception:
            pass  # network down / PyPI hiccup — try again next interval
        await asyncio.sleep(UPDATE_CHECK_INTERVAL_S)


async def _download_gcode(manager: PrinterManager, name: str) -> list[str]:
    """The job's G-code, from the printer's HTTP download (local storage, then USB)."""
    import httpx

    last: Exception | None = None
    for storage in ("local", "u-disk"):
        url = manager.printer.file_download_url(name, storage)
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(connect=10, read=300, write=10, pool=10)
            ) as c:
                resp = await c.get(url)
                resp.raise_for_status()
                return resp.text.splitlines()
        except Exception as err:
            last = err
    raise RuntimeError(f"could not download {name}: {last!r}")


def create_app(
    host: str,
    *,
    enable_control: bool = False,
    mainboard_id: str | None = None,
    access_code: str | None = None,
    rtsp_config: rtsp_module.RtspConfig | None = None,
    check_updates: bool = False,
    notify: NotifyConfig | None = None,
    watchdog: WatchdogConfig | None = None,
    vision: Any = None,
    obico: ObicoConfig | None = None,
    watchdog_settings: Path | None = None,
    self_update: bool = False,
    self_update_interval: float = 60.0,
    timelapse: TimelapseConfig | None = None,
    filament: bool = False,
) -> FastAPI:
    """Build the FastAPI app. ``host`` is the printer's IP/hostname.

    The app runs a single background :class:`PrinterManager` that owns the
    connection lifecycle (WebSocket for CC1, MQTT for CC2 — auto-detected).
    Control endpoints are registered only when ``enable_control`` is ``True``.
    ``rtsp_config`` enables the ``/api/rtsp/*`` endpoints and the "STREAM"
    panel in the web UI. ``notify`` sends a phone notification (ntfy) when a
    print ends. ``watchdog`` watches running prints for stalls, temperatures
    off target and error codes, and warns through the same ntfy topic (only
    logs, if none is set); with ``watchdog.pause`` it also pauses the print.
    ``vision`` (a :class:`pycentauri.vision.VisionConfig`) adds the camera check
    against the G-code to the watchdog, and the ``/api/vision/*`` endpoints and
    the calibration page (``/ui/calibrate.html``). ``obico`` sends snapshots to
    Obico's spaghetti detector. The three detectors' switches and tuning can be
    changed while running (``/api/watchdog``, ``/ui/watchdog.html``) and are saved
    to ``watchdog_settings``; ``None`` for a detector starts it switched off.
    ``self_update`` keeps pycentauri up to date from GitHub while nothing prints
    (see :mod:`pycentauri.selfupdate`; ``/api/update``). ``timelapse`` keeps a
    picture per percent of every print (``/api/timelapse``, ``/ui/timelapse.html``).
    ``filament`` tracks the filament left on each CANVAS roll (``/api/filament``,
    ``/ui/filament.html``).
    """
    tl_cfg = timelapse if timelapse is not None else TimelapseConfig(enabled=False)
    wd_cfg = watchdog if watchdog is not None else WatchdogConfig(enabled=False)
    vis_cfg = vision
    if vis_cfg is None:
        try:
            from pycentauri.vision import VisionConfig

            vis_cfg = VisionConfig(
                calibration=paths.config_dir() / "vision-calibration.json",
                enabled=False,
            )
        except ImportError:  # numpy / Pillow not installed: no camera check
            vis_cfg = None
    ob_cfg = obico if obico is not None else ObicoConfig(enabled=False)
    settings = WatchdogSettings(
        wd_cfg, ob_cfg, vis_cfg, path=watchdog_settings, control=enable_control
    )
    settings.load()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        manager = PrinterManager(
            host,
            enable_control=enable_control,
            mainboard_id=mainboard_id,
            access_code=access_code,
            rtsp_config=rtsp_config,
        )
        app.state.manager = manager
        app.state.rtsp = RtspController(rtsp_config) if rtsp_config is not None else None
        app.state.update = _UpdateState()
        update_task: asyncio.Task[None] | None = None
        if check_updates:
            update_task = asyncio.create_task(
                _update_check_loop(app.state.update), name="pycentauri-update-check"
            )
        notifier: PrintNotifier | None = None
        notify_task: asyncio.Task[None] | None = None
        if notify is not None:
            notifier = PrintNotifier(
                ntfy_sender(notify.ntfy_url),
                bed_temp_c=notify.bed_temp_c,
                max_wait_s=notify.max_wait_s,
            )
            notify_task = asyncio.create_task(notifier.run(manager), name="pycentauri-notifier")
        # the watchdog always runs; its detectors follow their switches (settings)

        async def log_only(msg: Any) -> None:
            log.warning("watchdog (no ntfy topic set): %s: %s", msg.title, msg.body)

        async def take_snapshot() -> bytes:
            return await manager.printer.snapshot()

        async def pause_print() -> Any:
            return await manager.printer.pause()

        dog = PrintWatchdog(
            ntfy_sender(notify.ntfy_url) if notify is not None else log_only,
            wd_cfg,
            snapshot=take_snapshot if notify is not None else None,
            pause=pause_print if enable_control else None,
        )
        if vis_cfg is not None:
            from pycentauri.vision import VisionMonitor

            async def fetch_gcode(name: str) -> list[str]:
                return await _download_gcode(manager, name)

            dog.vision = VisionMonitor(
                vis_cfg, snapshot=take_snapshot, fetch_gcode=fetch_gcode, alarm=dog.vision_alarm
            )
        dog.obico = ObicoMonitor(ob_cfg, snapshot=take_snapshot, alarm=dog.detector_alarm)
        dog.obico.prepare()  # fetch the detector's model in the background, once
        dog_task: asyncio.Task[None] | None = asyncio.create_task(
            dog.run(manager), name="pycentauri-watchdog"
        )
        app.state.watchdog = dog
        recorder = TimelapseRecorder(tl_cfg, snapshot=take_snapshot)
        app.state.timelapse = recorder
        tl_task: asyncio.Task[None] | None = None
        if tl_cfg.enabled:
            tl_task = asyncio.create_task(recorder.run(manager), name="pycentauri-timelapse")

        from pycentauri.filament import FilamentTracker

        async def fetch_gcode_any(name: str) -> list[str]:
            return await _download_gcode(manager, name)

        async def canvas_now() -> Any:
            return await manager.printer.canvas_status()

        async def filament_warn(title: str, body: str) -> None:
            from pycentauri.notify import Message

            send = ntfy_sender(notify.ntfy_url) if notify is not None else log_only
            await send(Message(title, body, tags="warning"))

        tracker = FilamentTracker(
            paths.data_dir() / "filament.json",
            fetch_gcode=fetch_gcode_any,
            canvas=canvas_now,
            warn=filament_warn,
        )
        app.state.filament = tracker
        fil_task: asyncio.Task[None] | None = None
        if filament:
            fil_task = asyncio.create_task(tracker.run(manager), name="pycentauri-filament")

        from pycentauri import selfupdate

        async def printer_idle() -> bool | None:
            try:
                st = await asyncio.wait_for(manager.printer.status(), timeout=10)
            except Exception:
                return None
            return st.print_status in selfupdate.IDLE_CODES

        def request_restart() -> None:
            app.state.restart_requested = True
            stop = getattr(app.state, "request_exit", None)
            if stop is not None:
                stop()

        updater = selfupdate.SelfUpdater(
            await asyncio.to_thread(selfupdate.detect)
            if self_update
            else selfupdate.Install(None, reason="off"),
            enabled=self_update,
            interval_s=max(30.0, self_update_interval),
            printer_idle=printer_idle,
            request_restart=request_restart,
        )
        app.state.updater = updater
        update_self_task: asyncio.Task[None] | None = None
        if self_update:
            if updater.install.kind is None:
                log.warning("self-update not possible: %s", updater.install.reason)
            else:
                i = updater.install
                log.info("self-update: watching github.com/%s/%s@%s", i.owner, i.repo, i.branch)
                update_self_task = asyncio.create_task(updater.run(), name="pycentauri-self-update")
        await manager.start()
        try:
            yield
        finally:
            if fil_task is not None:
                fil_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await fil_task
            if tl_task is not None:
                tl_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await tl_task
            if update_self_task is not None:
                update_self_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await update_self_task
            if dog_task is not None:
                dog_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await dog_task
                await dog.close()
            if notify_task is not None and notifier is not None:
                notify_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await notify_task
                await notifier.close()
            if update_task is not None:
                update_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await update_task
            if app.state.rtsp is not None:
                with contextlib.suppress(Exception):
                    await app.state.rtsp.stop()
            await manager.stop()

    app = FastAPI(
        title="pycentauri HTTP API",
        version=__version__,
        description=(
            "HTTP + SSE surface for an Elegoo Centauri Carbon 3D printer. "
            "Wrapping the same client library that powers the `centauri` "
            "CLI and the MCP server."
        ),
        lifespan=lifespan,
    )

    @app.get("/status", tags=["read"])
    async def status_endpoint(
        manager: PrinterManager = Depends(get_manager),
    ) -> dict[str, Any]:
        try:
            st = await asyncio.wait_for(manager.printer.status(), timeout=10)
        except asyncio.TimeoutError as err:
            raise HTTPException(status_code=504, detail="printer status timeout") from err
        except PrinterError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err
        return {
            "state": st.state,
            "print_status": st.print_status,
            "progress": st.progress,
            "filename": st.filename,
            "layer": {
                "current": st.print_info.current_layer if st.print_info else None,
                "total": st.print_info.total_layer if st.print_info else None,
            },
            "temperatures": {
                "nozzle": {"actual": st.temp_nozzle, "target": st.temp_nozzle_target},
                "bed": {"actual": st.temp_bed, "target": st.temp_bed_target},
                "chamber": {"actual": st.temp_chamber, "target": st.temp_chamber_target},
            },
            "position": st.coord,
            "z_offset": st.z_offset,
            "fans": st.fan_speed,
            "raw": st.raw,
        }

    @app.get("/attributes", tags=["read"])
    async def attributes_endpoint(
        manager: PrinterManager = Depends(get_manager),
    ) -> dict[str, Any]:
        try:
            attrs = await asyncio.wait_for(manager.printer.attributes(), timeout=10)
        except asyncio.TimeoutError as err:
            raise HTTPException(status_code=504, detail="printer attributes timeout") from err
        except PrinterError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err
        return {
            "mainboard_id": attrs.mainboard_id,
            "name": attrs.name,
            "machine_name": attrs.machine_name,
            "firmware_version": attrs.firmware_version,
            "capabilities": attrs.capabilities,
            "raw": attrs.raw,
        }

    @app.get("/frame.jpg", tags=["read"], response_class=Response)
    async def frame_endpoint(manager: PrinterManager = Depends(get_manager)) -> Response:
        """The live stream's newest frame, from the one shared camera connection. The web UI
        polls this when the stream doesn't get through (a phone over a slow VPN)."""
        try:
            jpeg = await manager.camera.latest_frame()
        except mjpeg_broadcast.CameraUnavailable as err:
            raise HTTPException(status_code=502, detail=str(err)) from err
        return Response(
            content=jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"}
        )

    @app.get("/snapshot", tags=["read"], response_class=Response)
    async def snapshot_endpoint(
        manager: PrinterManager = Depends(get_manager),
    ) -> Response:
        try:
            jpeg = await asyncio.wait_for(manager.printer.snapshot(), timeout=15)
        except Exception as err:
            raise HTTPException(status_code=502, detail=f"snapshot failed: {err}") from err
        return Response(
            content=jpeg,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store"},
        )

    def _recorder(request: Request) -> TimelapseRecorder:
        rec = getattr(request.app.state, "timelapse", None)
        if rec is None:
            raise HTTPException(status_code=503, detail="timelapse not running")
        return rec  # type: ignore[no-any-return]

    @app.get("/api/timelapse", tags=["timelapse"])
    async def timelapse_list(request: Request) -> dict[str, Any]:
        """Prints with a timelapse, newest first."""
        rec = _recorder(request)
        return {"enabled": rec.config.enabled, "prints": await asyncio.to_thread(rec.list)}

    @app.get("/api/timelapse/{tid}", tags=["timelapse"])
    async def timelapse_meta(tid: str, request: Request) -> dict[str, Any]:
        """One print's timelapse: its frames (``n``, percent, layer, time)."""
        m = _recorder(request).meta(tid)
        if m is None:
            raise HTTPException(status_code=404, detail="no such timelapse")
        return m

    @app.get("/api/timelapse/{tid}/{n}.jpg", tags=["timelapse"], response_class=Response)
    async def timelapse_frame(tid: str, n: int, request: Request) -> Response:
        p = _recorder(request).frame_path(tid, n)
        if p is None:
            raise HTTPException(status_code=404, detail="no such frame")
        return Response(
            p.read_bytes(),
            media_type="image/jpeg",
            headers={
                "Cache-Control": "private, max-age=31536000, immutable"
            },  # frames never change
        )

    def _tracker(request: Request) -> Any:
        tr = getattr(request.app.state, "filament", None)
        if tr is None:
            raise HTTPException(status_code=503, detail="filament tracking not running")
        return tr

    @app.get("/api/filament", tags=["filament"])
    async def filament_info(request: Request) -> dict[str, Any]:
        """Filament left on each CANVAS roll (estimates), the running print's needs, bookings."""
        return dict(_tracker(request).public()) | {"enabled": filament}

    @app.put("/api/filament/{roll}", tags=["filament"])
    async def filament_set(roll: int, body: FilamentBody, request: Request) -> dict[str, Any]:
        """Correct a roll by hand: a new spool (``full``), the grams left (``remaining_g``),
        or the spool weighed (``weighed_g``: gross; the empty spool's weight is taken off).
        ``spool_g`` and ``empty_spool_g`` set a full spool's filament and the empty spool."""
        tr = _tracker(request)
        if roll not in tr.state.rolls:
            raise HTTPException(status_code=404, detail="rolls are 1 to 4")
        tr.set_roll(
            roll,
            remaining_g=body.remaining_g,
            full=body.full,
            weighed_g=body.weighed_g,
            spool_g=body.spool_g,
            empty_spool_g=body.empty_spool_g,
        )
        return dict(tr.public())

    @app.get("/api/filament/check", tags=["filament"])
    async def filament_check(
        request: Request,
        filename: str = "",
        storage: str = "local",
        manager: PrinterManager = Depends(get_manager),
    ) -> dict[str, Any]:
        """What a file on the printer needs from each roll, against what's left."""
        from pycentauri.filament import per_roll, read_usage

        _check_filename(filename)
        tr = _tracker(request)
        import httpx

        url = manager.printer.file_download_url(filename, storage)
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(connect=10, read=120, write=10, pool=10)
            ) as c:
                resp = await c.get(url)
                resp.raise_for_status()
                grams, table = await asyncio.to_thread(read_usage, resp.text.splitlines())
        except Exception as err:
            raise HTTPException(status_code=502, detail=f"could not read the file: {err}") from err
        need = per_roll(grams, table, tr._active)
        rolls = {}
        for roll, g in need.items():
            r = tr.state.rolls.get(roll)
            left = r.remaining_g if r is not None else None
            rolls[str(roll)] = {
                "need_g": round(g, 1),
                "remaining_g": left,
                "fits": None if left is None else g + tr.state.margin_g <= left,
                "changed": bool(r and r.changed),
            }
        return {"file": filename, "rolls": rolls, "known": bool(need)}

    @app.get("/api/update", tags=["meta"])
    async def update_info(request: Request) -> dict[str, Any]:
        """The self-updater: where it updates from, the installed and newest commit."""
        updater = getattr(request.app.state, "updater", None)
        return updater.public() if updater is not None else {"enabled": False}

    @app.get("/api/watchdog", tags=["watchdog"])
    async def watchdog_info(request: Request) -> dict[str, Any]:
        """The watchdog's settings and what its detectors last saw."""
        dog = getattr(request.app.state, "watchdog", None)
        out = settings.public()
        out["notify"] = notify is not None
        vis = getattr(dog, "vision", None)
        if vis is not None:
            last = vis.last
            out["vision_state"] = {
                "calibrated": vis.camera is not None,
                "last": None
                if last is None
                else {
                    "missing": last.missing,
                    "top_missing": last.top_missing,
                    "extra": last.extra,
                },
            }
        ob = getattr(dog, "obico", None)
        if ob is not None:
            out["obico_state"] = {
                "active": ob.active,
                "model": ob.model.state,
                "download": ob.model.progress,
                "model_error": ob.model.error,
                "frames": ob.prediction.current_frame_num,
                "score": ob.prediction.normalized(ob_cfg.sensitivity),
                "last_error": ob.last_error,
            }
        return out

    @app.put("/api/watchdog", tags=["watchdog"])
    async def watchdog_update(body: dict[str, Any], request: Request) -> dict[str, Any]:
        """Change detectors and tuning (a partial update), apply at once and save."""
        ignored = settings.apply(body)
        settings.save()
        dog = getattr(request.app.state, "watchdog", None)
        if dog is not None and getattr(dog, "vision", None) is not None:
            dog.vision.reload()
        if dog is not None and getattr(dog, "obico", None) is not None:
            dog.obico.prepare()
        out = await watchdog_info(request)
        out["ignored"] = ignored
        return out

    if vis_cfg is not None:
        _captures: dict[str, tuple[bytes, list[float] | None]] = {}

        def _vision_cfg_camera() -> Any:
            from pycentauri.vision import Camera

            try:
                return Camera.load(vis_cfg.calibration)
            except (OSError, ValueError, KeyError):
                return None

        @app.get("/api/vision", tags=["vision"])
        async def vision_info(request: Request) -> dict[str, Any]:
            """Calibration state and the last camera check."""
            import json as _json

            cal: dict[str, Any] = {}
            with contextlib.suppress(OSError, ValueError):
                cal = _json.loads(vis_cfg.calibration.read_text())
            dog = getattr(request.app.state, "watchdog", None)
            last = getattr(getattr(dog, "vision", None), "last", None)
            return {
                "calibrated": bool(cal.get("P")),
                "rms_px": cal.get("rms_px"),
                "chamber_picture": getattr(getattr(dog, "vision", None), "chamber", None)
                is not None,
                "calibration_file": str(vis_cfg.calibration),
                "watching": bool(
                    vis_cfg.enabled and dog is not None and getattr(dog, "vision", None)
                ),
                "last": None
                if last is None
                else {
                    "expected_px": last.expected_px,
                    "missing": last.missing,
                    "top_missing": last.top_missing,
                    "extra": last.extra,
                },
            }

        @app.post("/api/vision/capture", tags=["vision"])
        async def vision_capture(manager: PrinterManager = Depends(get_manager)) -> dict[str, Any]:
            """A snapshot together with the nozzle's position, for calibration."""
            import io as _io
            import uuid

            from PIL import Image

            try:
                jpeg = await asyncio.wait_for(manager.printer.snapshot(), timeout=15)
                st = await manager.printer.status()
            except Exception as err:
                raise HTTPException(status_code=502, detail=f"capture failed: {err}") from err
            coord = list(st.coord) if st.coord else None
            w, h = Image.open(_io.BytesIO(jpeg)).size
            cid = uuid.uuid4().hex[:10]
            _captures[cid] = (jpeg, coord)
            while len(_captures) > 20:
                _captures.pop(next(iter(_captures)))
            return {"id": cid, "coord": coord, "width": w, "height": h}

        @app.get("/api/vision/capture/{cid}", tags=["vision"], response_class=Response)
        async def vision_capture_image(cid: str) -> Response:
            if cid not in _captures:
                raise HTTPException(status_code=404, detail="no such capture")
            return Response(
                _captures[cid][0], media_type="image/jpeg", headers={"Cache-Control": "no-store"}
            )

        @app.post("/api/vision/calibrate", tags=["vision"])
        async def vision_calibrate(body: CalBody, request: Request) -> dict[str, Any]:
            """Fit the camera to the clicked points and save it."""
            from pycentauri.vision import CalObs, Camera, save_chamber

            obs = []
            for p in body.points:
                if p.kind == "mark":
                    obs.append(CalObs(p.u, p.v, bed_z=p.z, mark=p.name or "mark"))
                elif p.kind == "line":
                    obs.append(CalObs(p.u, p.v, line=p.name or "edge"))
                else:
                    obs.append(CalObs(p.u, p.v, x=p.x, y=p.y, bed_z=p.z))
            try:
                cam, rms, marks = await asyncio.to_thread(
                    Camera.calibrate, obs, body.width, body.height
                )
            except ValueError as err:
                raise HTTPException(status_code=400, detail=str(err)) from err
            cam.save(vis_cfg.calibration, rms, marks=marks)
            # the empty chamber with the bed lowest: what's behind the part's newest layers
            chamber = None
            for jpeg, coord in _captures.values():
                if (
                    coord
                    and len(coord) > 2
                    and coord[2] >= 50
                    and (chamber is None or coord[2] > chamber[1][2])
                ):
                    chamber = (jpeg, coord)
            if chamber is not None:
                save_chamber(vis_cfg.calibration, chamber[0], chamber[1])
            dog = getattr(request.app.state, "watchdog", None)
            if dog is not None and getattr(dog, "vision", None) is not None:
                dog.vision.reload()
            return {
                "rms_px": rms,
                "lens": cam.k1,
                "points": len(body.points),
                "marks": marks,
                "chamber_picture": chamber is not None,
            }

        from pycentauri.autocal import AutoCalibrator

        def _save_auto(cam: Any, rms: float, chamber: bytes, pos: tuple[float, ...]) -> None:
            from pycentauri.vision import save_chamber

            cam.save(vis_cfg.calibration, rms, method="automatic")
            save_chamber(vis_cfg.calibration, chamber, pos)
            dog = getattr(app.state, "watchdog", None)
            if dog is not None and getattr(dog, "vision", None) is not None:
                dog.vision.reload()

        _auto: dict[str, Any] = {"cal": None, "task": None}

        @app.get("/api/vision/autocalibrate", tags=["vision"])
        async def autocalibrate_status() -> dict[str, Any]:
            """Progress of the automatic calibration."""
            cal = _auto["cal"]
            base = {"control": enable_control}
            if cal is None:
                return base | {"state": "idle"}
            p = cal.progress
            return base | {
                "state": p.state,
                "step": p.step,
                "done": p.done,
                "total": p.total,
                "error": p.error,
                "result": p.result,
                "log": p.log[-300:],
            }

        @app.get("/api/vision/autocalibrate/found.jpg", tags=["vision"], response_class=Response)
        async def autocalibrate_found() -> Response:
            """What the last automatic calibration found: nozzle rings, plate-spot trails."""
            f = paths.data_dir() / "autocal" / "found.jpg"
            if not f.is_file():
                raise HTTPException(status_code=404, detail="no calibration picture yet")
            return Response(
                f.read_bytes(), media_type="image/jpeg", headers={"Cache-Control": "no-store"}
            )

        @app.get("/api/vision/autocalibrate/pictures", tags=["vision"], response_class=Response)
        async def autocalibrate_pictures() -> Response:
            """The last automatic calibration's pictures and positions, as a zip."""
            import io as _io
            import zipfile

            d = paths.data_dir() / "autocal"
            files = (
                sorted(d.glob("*.jpg")) + sorted(d.glob("*.json")) + sorted(d.glob("*.txt"))
                if d.is_dir()
                else []
            )
            if not files:
                raise HTTPException(status_code=404, detail="no pictures from a calibration yet")
            buf = _io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
                for f in files:
                    z.write(f, f.name)
            return Response(
                buf.getvalue(),
                media_type="application/zip",
                headers={"Content-Disposition": 'attachment; filename="autocal-pictures.zip"'},
            )

        if enable_control:

            @app.post("/api/vision/autocalibrate", tags=["vision"])
            async def autocalibrate_start(
                manager: PrinterManager = Depends(require_control),
            ) -> dict[str, Any]:
                """Calibrate the camera automatically: homes the printer, moves the head
                and the bed and takes pictures (a few minutes). The bed must be empty."""
                task = _auto["task"]
                if task is not None and not task.done():
                    raise HTTPException(status_code=409, detail="already calibrating")
                cal = AutoCalibrator(
                    lambda: manager.printer, save=_save_auto, keep_dir=paths.data_dir() / "autocal"
                )
                _auto["cal"] = cal
                _auto["task"] = asyncio.create_task(cal.run(), name="pycentauri-autocal")
                return await autocalibrate_status()

        @app.get("/api/vision/preview", tags=["vision"], response_class=Response)
        async def vision_preview(manager: PrinterManager = Depends(get_manager)) -> Response:
            """A fresh snapshot with the calibrated bed outline and grid drawn on it."""
            from pycentauri.vision import bed_preview

            cam = _vision_cfg_camera()
            if cam is None:
                raise HTTPException(status_code=409, detail="not calibrated yet")
            try:
                jpeg = await asyncio.wait_for(manager.printer.snapshot(), timeout=15)
                st = await manager.printer.status()
            except Exception as err:
                raise HTTPException(status_code=502, detail=f"snapshot failed: {err}") from err
            bed_z = float(st.coord[2]) if st.coord and len(st.coord) > 2 else 0.0
            pic = await asyncio.to_thread(bed_preview, cam, jpeg, bed_z)
            return Response(pic, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.get("/stream", tags=["read"])
    async def stream_endpoint(
        manager: PrinterManager = Depends(get_manager),
    ) -> StreamingResponse:
        """Proxy the printer's MJPEG stream.

        The printer serves ``multipart/x-mixed-replace`` (CC1 :3031,
        CC2 :8080). Browsers render it directly in an ``<img src=…>``.
        Every browser here attaches to a *single* shared upstream
        connection (see :class:`CameraBroadcaster`): the printer's camera
        server starves under connection churn, so no matter how many tabs
        or reloads hit ``/stream``, the printer only ever sees one.
        """
        try:
            media_type, chunks = await manager.camera.subscribe()
        except mjpeg_broadcast.CameraUnavailable as err:
            raise HTTPException(status_code=502, detail=f"webcam unavailable: {err}") from err
        return StreamingResponse(chunks, media_type=media_type)

    @app.get("/discover", tags=["read"])
    async def discover_endpoint() -> list[dict[str, Any]]:
        found: list[DiscoveredPrinter] = await lan_discover(timeout=2.0, retries=2)
        return [
            {
                "host": p.host,
                "mainboard_id": p.mainboard_id,
                "name": p.name,
                "machine_name": p.machine_name,
                "firmware_version": p.firmware_version,
            }
            for p in found
        ]

    @app.get("/events/status", tags=["read"])
    async def status_stream(
        request: Request, manager: PrinterManager = Depends(get_manager)
    ) -> EventSourceResponse:
        """Server-Sent Events stream of live status pushes.

        Clients subscribe once and receive one ``data:`` line per push.
        Disconnects are handled silently on the server side.
        """

        async def gen() -> AsyncIterator[dict[str, str]]:
            try:
                async for st in manager.printer.watch():
                    if await request.is_disconnected():
                        break
                    yield {"event": "status", "data": json.dumps(st.raw, default=str)}
            except PrinterError as err:
                yield {"event": "error", "data": str(err)}

        return EventSourceResponse(gen())

    # --- Canvas -------------------------------------------------------------

    @app.get("/canvas", tags=["read"])
    async def canvas_status(
        manager: PrinterManager = Depends(get_manager),
    ) -> dict[str, Any]:
        """Canvas multi-filament system status (CC2 only)."""
        try:
            cs = await manager.printer.canvas_status()
        except RequestTimeoutError as err:
            # Transient (e.g. the CC2's rate-limit cooldown) — not a
            # capability gap. 504 so clients know to retry.
            raise HTTPException(status_code=504, detail=str(err)) from err
        except PrinterError as err:
            raise HTTPException(status_code=501, detail=str(err)) from err
        return cs.raw

    @app.get("/files", tags=["read"])
    async def list_files(
        manager: PrinterManager = Depends(get_manager),
        storage: str = "local",
        offset: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        """List files on the printer. Query: ?storage=local|u-disk&offset=0&limit=100."""
        try:
            return await manager.printer.list_files(storage, offset=offset, limit=limit)
        except RequestTimeoutError as err:
            raise HTTPException(status_code=504, detail=str(err)) from err
        except PrinterError as err:
            raise HTTPException(status_code=501, detail=str(err)) from err

    @app.post("/files/delete", tags=["control"])
    async def delete_files(
        body: dict[str, Any],
        manager: PrinterManager = Depends(require_control),
    ) -> dict[str, Any]:
        """Delete file(s) from the printer. Body: {"filenames": [...], "storage": "local"}."""
        filenames = body.get("filenames", [])
        storage = body.get("storage", "local")
        if not filenames:
            raise HTTPException(status_code=400, detail="filenames list is required")
        if not isinstance(filenames, list) or not all(isinstance(f, str) for f in filenames):
            # Guard the SDCP channel: a bare string would iterate per-character
            # into a batch of malformed delete Cmds.
            raise HTTPException(status_code=400, detail="filenames must be a list of strings")
        try:
            result = await manager.printer.delete_files(filenames, storage=storage)
        except RequestTimeoutError as err:
            raise HTTPException(status_code=504, detail=str(err)) from err
        except PrinterError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err
        return {"ok": True, "deleted": filenames, "response": result}

    thumb_cache: OrderedDict[tuple[str, str, str], tuple[bytes, str] | None] = OrderedDict()

    @app.get("/files/thumbnail", tags=["read"], response_class=Response)
    async def file_thumbnail(
        manager: PrinterManager = Depends(get_manager),
        filename: str = "",
        storage: str = "local",
        v: str = "",
    ) -> Response:
        """The preview image the slicer embedded in a gcode file on the printer (the
        picture the printer's screen shows). 404 if the file has none. Pass ``v`` (e.g.
        the file's create_time) to cache it in the browser."""
        _check_filename(filename)
        key = (storage, filename, v)
        if key in thumb_cache:
            thumb_cache.move_to_end(key)
            found = thumb_cache[key]
        else:
            url = manager.printer.file_download_url(filename, storage)
            try:
                found = await thumbnail_module.fetch_thumbnail(url)
            except Exception as err:  # printer HTTP errors of any kind
                raise HTTPException(status_code=502, detail=f"could not read file: {err}") from err
            thumb_cache[key] = found
            while len(thumb_cache) > 128:
                thumb_cache.popitem(last=False)
        if found is None:
            raise HTTPException(status_code=404, detail="no thumbnail in this file")
        data, media = found
        age = 86400 if v else 300
        return Response(
            data, media_type=media, headers={"Cache-Control": f"private, max-age={age}"}
        )

    @app.get("/files/download", tags=["read"])
    async def download_file(
        manager: PrinterManager = Depends(get_manager),
        filename: str = "",
        storage: str = "local",
    ) -> StreamingResponse:
        """Stream a gcode file from the printer to the browser."""
        _check_filename(filename)
        import httpx

        url = manager.printer.file_download_url(filename, storage)
        client = httpx.AsyncClient(timeout=httpx.Timeout(connect=10, read=300, write=10, pool=10))

        async def stream() -> AsyncIterator[bytes]:
            try:
                async with client.stream("GET", url) as resp:
                    resp.raise_for_status()
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        yield chunk
            finally:
                await client.aclose()

        safe = filename.replace('"', "_")
        return StreamingResponse(
            stream(),
            media_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{safe}"'},
        )

    @app.get("/disk", tags=["read"])
    async def disk_info(
        manager: PrinterManager = Depends(get_manager),
    ) -> dict[str, Any]:
        """Disk usage (CC2 only): total_bytes, used_bytes."""
        try:
            return await manager.printer.disk_info()
        except RequestTimeoutError as err:
            raise HTTPException(status_code=504, detail=str(err)) from err
        except PrinterError as err:
            raise HTTPException(status_code=501, detail=str(err)) from err

    @app.get("/history", tags=["read"])
    async def print_history(
        manager: PrinterManager = Depends(get_manager),
    ) -> dict[str, Any]:
        """Print history."""
        try:
            return await manager.printer.print_history()
        except RequestTimeoutError as err:
            raise HTTPException(status_code=504, detail=str(err)) from err
        except PrinterError as err:
            raise HTTPException(status_code=501, detail=str(err)) from err

    # --- RTSP bridge --------------------------------------------------------

    def _rtsp_state(request: Request) -> dict[str, Any]:
        controller: RtspController | None = getattr(request.app.state, "rtsp", None)
        if controller is None:
            return {
                "enabled": False,
                "available": False,
                "running": False,
                "urls": [],
                "advertised_urls": [],
                "reason": "RTSP feature not enabled on server; pass --rtsp on centauri server",
            }
        advertised_host = request.url.hostname
        return {
            "enabled": True,
            "available": controller.available(),
            "running": controller.running,
            "port": controller.cfg.rtsp_port,
            "path": controller.cfg.path,
            "fps": controller.cfg.fps,
            "bitrate": controller.cfg.bitrate,
            "urls": controller.urls(),
            "advertised_urls": controller.urls(advertised_host=advertised_host),
            "reason": controller.unavailable_reason() or controller.last_error,
        }

    @app.get("/api/rtsp", tags=["rtsp"])
    async def rtsp_status(request: Request) -> dict[str, Any]:
        return _rtsp_state(request)

    @app.post("/api/rtsp/start", tags=["rtsp"])
    async def rtsp_start(request: Request) -> dict[str, Any]:
        controller: RtspController | None = getattr(request.app.state, "rtsp", None)
        if controller is None:
            raise HTTPException(
                status_code=404,
                detail="RTSP feature not enabled. Launch server with --rtsp.",
            )
        try:
            await controller.start()
        except rtsp_module.RtspError as err:
            raise HTTPException(status_code=503, detail=str(err)) from err
        return _rtsp_state(request)

    @app.post("/api/rtsp/stop", tags=["rtsp"])
    async def rtsp_stop(request: Request) -> dict[str, Any]:
        controller: RtspController | None = getattr(request.app.state, "rtsp", None)
        if controller is None:
            raise HTTPException(
                status_code=404,
                detail="RTSP feature not enabled. Launch server with --rtsp.",
            )
        await controller.stop()
        return _rtsp_state(request)

    # --- Meta / health ------------------------------------------------------

    @app.get("/api/info", tags=["meta"])
    async def api_info(
        manager: PrinterManager = Depends(get_manager),
    ) -> dict[str, Any]:
        update: _UpdateState | None = getattr(app.state, "update", None)
        latest = update.latest if update is not None else None
        updater = getattr(app.state, "updater", None)
        commit = getattr(getattr(updater, "install", None), "commit", None)
        return {
            "service": "pycentauri",
            "version": __version__,
            "commit": commit[:7]
            if isinstance(commit, str)
            else None,  # the installed commit (self-update)
            "latest_version": latest,
            "update_available": _update_available(__version__, latest),
            "printer_host": manager.host,
            "mainboard_id": manager._mainboard_id,
            "connected": manager._printer is not None and not manager._printer._closed,
            "enable_control": manager.enable_control,
        }

    # --- Static web UI ------------------------------------------------------

    class _NoCacheStatic(StaticFiles):
        # The dashboard updates with pycentauri; force browsers to revalidate
        # (cheap via ETag) so a redeploy is picked up on a normal reload
        # instead of serving a stale cached app.js.
        async def get_response(self, path: str, scope: Any) -> Response:
            resp = await super().get_response(path, scope)
            resp.headers["Cache-Control"] = "no-cache"
            return resp

    _web_root = resource_files("pycentauri").joinpath("web")
    if _web_root.is_dir():
        app.mount("/ui", _NoCacheStatic(directory=str(_web_root), html=True), name="ui")

        @app.get("/", include_in_schema=False)
        async def root_redirect() -> RedirectResponse:
            return RedirectResponse(url="/ui/", status_code=307)
    else:

        @app.get("/", tags=["meta"])
        async def root_fallback(
            manager: PrinterManager = Depends(get_manager),
        ) -> dict[str, Any]:
            # Web UI assets not present — fall back to JSON health.
            return {
                "service": "pycentauri",
                "version": __version__,
                "printer_host": manager.host,
                "enable_control": manager.enable_control,
                "ui": "not installed",
            }

    if not enable_control:
        return app

    # --- Control endpoints (registered only when --enable-control) ----------

    def _sent_unconfirmed(verb: str, err: Exception) -> str:
        return (
            f"{verb} command was sent but the printer did not confirm in time "
            f"({err}). It may still complete — check the printer status."
        )

    @app.post("/print/start", tags=["control"])
    async def start_print(
        body: StartPrintBody, manager: PrinterManager = Depends(require_control)
    ) -> dict[str, Any]:
        try:
            result = await manager.printer.start_print(
                body.filename,
                storage=body.storage,
                auto_leveling=body.auto_leveling,
                timelapse=body.timelapse,
            )
        except ControlDisabledError as err:
            raise HTTPException(status_code=403, detail=str(err)) from err
        except RequestTimeoutError as err:
            raise HTTPException(status_code=504, detail=_sent_unconfirmed("start", err)) from err
        except PrinterError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err
        return {"ok": True, "response": result.inner}

    @app.post("/print/pause", tags=["control"])
    async def pause_print(
        manager: PrinterManager = Depends(require_control),
    ) -> dict[str, Any]:
        try:
            result = await manager.printer.pause()
        except RequestTimeoutError as err:
            raise HTTPException(status_code=504, detail=_sent_unconfirmed("pause", err)) from err
        except PrinterError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err
        return {"ok": True, "response": result.inner}

    @app.post("/print/resume", tags=["control"])
    async def resume_print(
        manager: PrinterManager = Depends(require_control),
    ) -> dict[str, Any]:
        try:
            result = await manager.printer.resume()
        except RequestTimeoutError as err:
            raise HTTPException(status_code=504, detail=_sent_unconfirmed("resume", err)) from err
        except PrinterError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err
        return {"ok": True, "response": result.inner}

    @app.post("/print/stop", tags=["control"])
    async def stop_print(
        manager: PrinterManager = Depends(require_control),
    ) -> dict[str, Any]:
        try:
            result = await manager.printer.stop()
        except RequestTimeoutError as err:
            raise HTTPException(status_code=504, detail=_sent_unconfirmed("stop", err)) from err
        except PrinterError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err
        return {"ok": True, "response": result.inner}

    @app.post("/print/speed", tags=["control"])
    async def set_speed(
        body: PrintSpeedBody, manager: PrinterManager = Depends(require_control)
    ) -> dict[str, Any]:
        try:
            result = await manager.printer.set_print_speed(body.mode)
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err)) from err
        except PrinterError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err
        return {"ok": True, "response": result.inner}

    @app.post("/print/fan", tags=["control"])
    async def set_fan(
        body: FanSpeedBody, manager: PrinterManager = Depends(require_control)
    ) -> dict[str, Any]:
        try:
            result = await manager.printer.set_fan_speed(
                model=body.model,
                auxiliary=body.auxiliary,
                chamber=body.chamber,
            )
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err)) from err
        except PrinterError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err
        return {"ok": True, "response": result.inner}

    @app.post("/print/temperature", tags=["control"])
    async def set_temperature(
        body: TemperatureBody, manager: PrinterManager = Depends(require_control)
    ) -> dict[str, Any]:
        try:
            result = await manager.printer.set_temperatures(
                nozzle=body.nozzle, bed=body.bed, chamber=body.chamber
            )
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err)) from err
        except PrinterError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err
        return {"ok": True, "response": result.inner}

    @app.post("/canvas/refill", tags=["control"])
    async def set_refill(
        body: RefillBody, manager: PrinterManager = Depends(require_control)
    ) -> dict[str, Any]:
        try:
            result = await manager.printer.set_auto_refill(body.enabled)
        except PrinterError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err
        return {"ok": True, "response": result.inner}

    @app.delete("/api/timelapse/{tid}", tags=["control"])
    async def timelapse_delete(
        tid: str, request: Request, manager: PrinterManager = Depends(require_control)
    ) -> dict[str, Any]:
        if not valid_id(tid) or not _recorder(request).delete(tid):
            raise HTTPException(status_code=404, detail="no such timelapse (or still recording)")
        return {"ok": True}

    @app.post("/light", tags=["control"])
    async def set_light(
        body: LightBody, manager: PrinterManager = Depends(require_control)
    ) -> dict[str, Any]:
        """Turn the chamber light on/off."""
        try:
            result = await manager.printer.set_light(body.on)
        except PrinterError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err
        return {"ok": True, "response": result.inner}

    @app.post("/files/upload", tags=["control"])
    async def upload_file_route(
        file: UploadFile = File(..., description="The file to upload (e.g. a .gcode)."),
        start: bool = Form(False),
        manager: PrinterManager = Depends(require_control),
    ) -> dict[str, Any]:
        # Spool the browser upload to a temp file, then chunk it to the
        # printer over HTTP. Path(...).name strips any directory components
        # from the client-supplied filename (no traversal).
        remote_name = Path(file.filename or "upload.gcode").name
        fd, tmp_path = tempfile.mkstemp(suffix=f"_{remote_name}")
        try:
            with os.fdopen(fd, "wb") as tmp:
                while chunk := await file.read(1024 * 1024):
                    tmp.write(chunk)
            remote = await manager.printer.upload_file(tmp_path, remote_name=remote_name)
            resp: dict[str, Any] = {"ok": True, "filename": remote}
            if start:
                started = await manager.printer.start_print(remote)
                resp["start_response"] = started.inner
            return resp
        except PrinterError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)

    return app


def run(
    host: str,
    *,
    bind: str = "127.0.0.1",
    port: int = 8787,
    enable_control: bool = False,
    mainboard_id: str | None = None,
    access_code: str | None = None,
    log_level: str = "info",
    rtsp_config: rtsp_module.RtspConfig | None = None,
    check_updates: bool = False,
    notify: NotifyConfig | None = None,
    watchdog: WatchdogConfig | None = None,
    vision: Any = None,
    obico: ObicoConfig | None = None,
    watchdog_settings: Path | None = None,
    self_update: bool = False,
    self_update_interval: float = 60.0,
    timelapse: TimelapseConfig | None = None,
    filament: bool = False,
) -> None:
    """Launch the server with uvicorn (blocks).

    Defaults bind to loopback. Set ``bind="0.0.0.0"`` to expose on the LAN —
    in that case put an authenticating reverse proxy in front, since the
    HTTP surface itself is unauthenticated.
    """
    import uvicorn

    # Surface pycentauri's own log lines (reconnects, speed-mode restores)
    # in the journal — uvicorn only configures its own loggers, and the
    # root logger's lastResort handler hides INFO.
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s: %(message)s")

    app = create_app(
        host,
        enable_control=enable_control,
        mainboard_id=mainboard_id,
        access_code=access_code,
        rtsp_config=rtsp_config,
        check_updates=check_updates,
        notify=notify,
        watchdog=watchdog,
        vision=vision,
        obico=obico,
        watchdog_settings=watchdog_settings,
        self_update=self_update,
        self_update_interval=self_update_interval,
        timelapse=timelapse,
        filament=filament,
    )
    # Bound graceful shutdown: open SSE/MJPEG streams never close on
    # their own, and without a timeout uvicorn waits for them forever —
    # leaving a zombie process that still holds a printer connection
    # (observed twice: 2026-06-23 and 2026-07-05).
    server = uvicorn.Server(
        uvicorn.Config(app, host=bind, port=port, log_level=log_level, timeout_graceful_shutdown=5)
    )
    app.state.request_exit = lambda: setattr(server, "should_exit", True)
    server.run()
    if getattr(app.state, "restart_requested", False):  # updated itself: start the new version
        from pycentauri.selfupdate import restart_command

        cmd = restart_command()
        log.warning("restarting after the update: %s", " ".join(cmd))
        os.execv(cmd[0], cmd)


__all__ = ["JSONResponse", "PrinterManager", "create_app", "run"]
