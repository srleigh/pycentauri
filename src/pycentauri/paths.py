"""Where pycentauri keeps its files.

By default the usual places in the home folder: ``~/.config/pycentauri`` (camera
calibration, watchdog settings), ``~/.cache/pycentauri`` (Obico's model, the installed
commit) and ``~/.local/share/pycentauri`` (timelapses). With ``PYCENTAURI_DATA`` set, all
of them go under that one folder instead (``config``, ``cache`` and ``data`` in it): in a
container, map it to a host folder so nothing is lost when the container is recreated.
"""

from __future__ import annotations

import os
from pathlib import Path


def _base() -> Path | None:
    v = os.environ.get("PYCENTAURI_DATA", "").strip()
    return Path(v).expanduser() if v else None


def config_dir() -> Path:
    b = _base()
    return b / "config" if b else Path("~/.config/pycentauri").expanduser()


def cache_dir() -> Path:
    b = _base()
    return b / "cache" if b else Path("~/.cache/pycentauri").expanduser()


def data_dir() -> Path:
    b = _base()
    return b / "data" if b else Path("~/.local/share/pycentauri").expanduser()
