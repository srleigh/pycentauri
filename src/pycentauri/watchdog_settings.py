"""The watchdog's settings: which detectors run and their high-level tuning, changeable
while the server runs (``GET``/``PUT /api/watchdog``, the page ``/ui/watchdog.html``).

Three detectors, each with its own switch:

- **status** (:mod:`pycentauri.watchdog`): layer progress, temperatures, error codes;
- **vision** (:mod:`pycentauri.vision`): the camera picture against the G-code;
- **obico** (:mod:`pycentauri.obico`): Obico's spaghetti detector.

The command-line options give the starting values. Changes made on the page apply at once
and are saved to a JSON file (``~/.config/pycentauri/watchdog.json`` by default), which
overrides the command line from then on; delete it to go back. Pausing a print stays
tied to the server's ``--enable-control``: the page can turn the pausing on or off, but
can't give the server control it wasn't started with. The Obico token is never sent back.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from pycentauri.obico import ObicoConfig
from pycentauri.watchdog import WatchdogConfig

log = logging.getLogger(__name__)

DEFAULT_PATH = Path("~/.config/pycentauri/watchdog.json")

# what the page may change, and the limits it's held to
_LIMITS: dict[str, dict[str, tuple[float, float]]] = {
    "status": {
        "stall_min": (1, 600),
        "stall_factor": (1.5, 20),
        "nozzle_tolerance_c": (3, 60),
        "bed_tolerance_c": (2, 40),
        "temp_for_s": (30, 1800),
    },
    "vision": {
        "interval_s": (10, 3600),
        "consecutive": (1, 20),
        "missing_limit": (0.1, 0.99),
        "top_missing_limit": (0.1, 0.99),
        "extra_limit": (0.001, 0.5),
        "min_z_mm": (0.5, 100),
    },
    "obico": {"interval_s": (5, 600), "sensitivity": (0.5, 2.0)},
}
_BOOLS = {"status": ("enabled", "pause"), "vision": ("enabled",), "obico": ("enabled",)}
_STRINGS = {"obico": ("url", "image_base", "token")}


class WatchdogSettings:
    """Wraps the live config objects the detectors read, so a change applies at once."""

    def __init__(
        self,
        status: WatchdogConfig,
        obico: ObicoConfig,
        vision: Any = None,
        *,
        path: Path | None = None,
        control: bool = False,
    ) -> None:
        self.status = status
        self.obico = obico
        self.vision = vision  # a pycentauri.vision.VisionConfig, or None if not installed
        self.path = path.expanduser() if path is not None else None
        self.control = control  # whether the server can pause prints at all

    def _section(self, name: str) -> Any:
        return {"status": self.status, "vision": self.vision, "obico": self.obico}[name]

    def public(self) -> dict[str, Any]:
        """The settings as the page shows them (the Obico token as set or not)."""
        out: dict[str, Any] = {"control": self.control, "vision_available": self.vision is not None}
        for name in ("status", "vision", "obico"):
            cfg = self._section(name)
            if cfg is None:
                continue
            d: dict[str, Any] = {}
            for key in (*_BOOLS.get(name, ()), *_STRINGS.get(name, ()), *_LIMITS[name]):
                if key == "token":
                    d["token_set"] = bool(cfg.token)
                else:
                    d[key] = getattr(cfg, key)
            out[name] = d
        return out

    def apply(self, changes: dict[str, Any]) -> list[str]:
        """Apply a partial update ``{"status": {...}, "vision": {...}, "obico": {...}}``.
        Values are checked and held to their limits; returns what was ignored."""
        ignored: list[str] = []
        for name, values in changes.items():
            cfg = self._section(name) if name in _LIMITS else None
            if cfg is None or not isinstance(values, dict):
                ignored.append(name)
                continue
            for key, value in values.items():
                where = f"{name}.{key}"
                if key in _BOOLS.get(name, ()):
                    setattr(cfg, key, bool(value))
                elif key in _STRINGS.get(name, ()):
                    if value is None:
                        continue
                    setattr(cfg, key, str(value).strip())
                elif key in _LIMITS[name]:
                    try:
                        v = float(value)
                    except (TypeError, ValueError):
                        ignored.append(where)
                        continue
                    lo, hi = _LIMITS[name][key]
                    v = min(hi, max(lo, v))
                    setattr(cfg, key, round(v) if key == "consecutive" else v)
                else:
                    ignored.append(where)
        return ignored

    def save(self) -> None:
        if self.path is None:
            return
        data: dict[str, Any] = {}
        for name in ("status", "vision", "obico"):
            cfg = self._section(name)
            if cfg is None:
                continue
            keys = (*_BOOLS.get(name, ()), *_STRINGS.get(name, ()), *_LIMITS[name])
            data[name] = {k: getattr(cfg, k) for k in keys}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(data, indent=1))
            self.path.chmod(0o600)  # it can hold the Obico token
        except OSError as err:
            log.warning("could not save the watchdog settings to %s: %r", self.path, err)

    def load(self) -> bool:
        """Apply the saved settings, if there are any. Returns whether a file was read."""
        if self.path is None or not self.path.exists():
            return False
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError) as err:
            log.warning("could not read the watchdog settings %s: %r", self.path, err)
            return False
        if isinstance(data, dict):
            self.apply(data)
        return True
