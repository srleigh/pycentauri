"""pycentauri.selfupdate: polling GitHub and updating while nothing prints."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from pycentauri import selfupdate
from pycentauri.selfupdate import Install, SelfUpdater, parse_refs

OLD, NEW = "a" * 40, "b" * 40


def test_parse_refs_finds_the_branch() -> None:
    body = (
        b"001e# service=git-upload-pack\n0000"
        + b"0155"
        + OLD.encode()
        + b" HEAD\x00multi_ack thin-pack side-band\n"
        + b"003f"
        + NEW.encode()
        + b" refs/heads/main\n"
        + b"0044"
        + OLD.encode()
        + b" refs/heads/feature\n0000"
    )
    assert parse_refs(body, "main") == NEW
    assert parse_refs(body, "feature") == OLD
    assert parse_refs(body, "nope") is None


class Rig:
    def __init__(self, tmp: Path, kind: str = "pip-git", fail: str | None = None) -> None:
        self.clock = SimpleNamespace(t=0.0)
        self.idle: bool | None = True
        self.latest = NEW
        self.cmds: list[list[str]] = []
        self.restarts = 0
        self.fail = fail
        self.state = tmp / "state.json"
        install = Install(
            kind,
            "srleigh",
            "pycentauri",
            "main",
            OLD,
            tmp if kind == "checkout" else None,
            extras=["server"],
        )

        async def idle() -> bool | None:
            return self.idle

        async def fetch(o: str, r: str, b: str) -> str | None:
            assert (o, r, b) == ("srleigh", "pycentauri", "main")
            return self.latest

        def run(cmd: list[str], cwd: Path | None) -> str:
            self.cmds.append(cmd)
            if self.fail and any(self.fail in c for c in cmd):
                raise RuntimeError("boom")
            return ""

        def restart() -> None:
            self.restarts += 1

        self.up = SelfUpdater(
            install,
            printer_idle=idle,
            request_restart=restart,
            fetch_latest=fetch,
            run=run,
            now=lambda: self.clock.t,
            state_file=self.state,
        )


async def test_nothing_new_does_nothing(tmp_path: Path) -> None:
    r = Rig(tmp_path)
    r.latest = OLD
    assert not await r.up.check()
    assert r.cmds == [] and r.up.state == "up to date"


async def test_waits_while_printing_then_updates_and_restarts(tmp_path: Path) -> None:
    r = Rig(tmp_path)
    r.idle = False
    assert not await r.up.check()
    assert r.cmds == [] and "waiting" in r.up.state
    r.idle = True
    assert await r.up.check()
    pip = [c for c in r.cmds if "pip" in c]
    assert len(pip) == 2 and any("--force-reinstall" in c for c in pip)
    assert (
        f"pycentauri[server] @ https://github.com/srleigh/pycentauri/archive/{NEW}.tar.gz" in pip[0]
    )
    assert r.cmds[-1][:2] == [sys.executable, "-c"]  # the new version imports
    assert r.restarts == 1 and r.up.install.commit == NEW
    assert json.loads(r.state.read_text())["commit"] == NEW


async def test_a_switched_off_printer_counts_as_idle_after_ten_minutes(tmp_path: Path) -> None:
    r = Rig(tmp_path)
    r.idle = None
    assert not await r.up.check()
    r.clock.t = 599
    assert not await r.up.check()
    r.clock.t = 601
    assert await r.up.check()


async def test_a_broken_new_version_is_rolled_back(tmp_path: Path) -> None:
    r = Rig(tmp_path, fail="import pycentauri.server")
    assert not await r.up.check()
    assert r.restarts == 0 and r.up.state == "update failed"
    assert f"archive/{OLD}.tar.gz" in r.cmds[-1][-1]  # the old commit put back
    assert r.up.install.commit == OLD and not r.state.exists()


async def test_checkout_pulls_and_resets_on_failure(tmp_path: Path) -> None:
    r = Rig(tmp_path, kind="checkout")
    assert await r.up.check()
    assert ["git", "merge", "-q", "--ff-only", NEW] in r.cmds
    r2 = Rig(tmp_path, kind="checkout", fail="import pycentauri.server")
    assert not await r2.up.check()
    assert ["git", "reset", "-q", "--hard", OLD] in r2.cmds


async def test_github_unreachable_is_reported_not_fatal(tmp_path: Path) -> None:
    r = Rig(tmp_path)

    async def down(*a: Any) -> str | None:
        raise OSError("no network")

    r.up._fetch = down
    assert not await r.up.check()
    assert "GitHub" in (r.up.last_error or "")


def test_detect_reads_pips_record(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    record = {
        "url": "https://github.com/srleigh/pycentauri",
        "vcs_info": {"vcs": "git", "commit_id": OLD, "requested_revision": "main"},
    }

    class Dist:
        def read_text(self, name: str) -> str | None:
            return json.dumps(record) if name == "direct_url.json" else None

    monkeypatch.setattr(selfupdate, "_distribution", lambda n: Dist())
    i = selfupdate.detect(state_file=tmp_path / "none.json")
    assert (i.kind, i.owner, i.repo, i.branch, i.commit) == (
        "pip-git",
        "srleigh",
        "pycentauri",
        "main",
        OLD,
    )
    # after our own update, the state file knows the commit
    (tmp_path / "s.json").write_text(
        json.dumps({"owner": "srleigh", "repo": "pycentauri", "commit": NEW})
    )
    record = {
        "url": f"https://github.com/srleigh/pycentauri/archive/{NEW}.tar.gz",
        "archive_info": {},
    }
    i = selfupdate.detect(state_file=tmp_path / "s.json")
    assert i.kind == "pip-git" and i.commit == NEW
    record = {"url": "https://example.com/x.tar.gz", "archive_info": {}}
    assert selfupdate.detect(state_file=tmp_path / "s.json").kind is None


class _ArchiveDist:
    def __init__(self, url: str, written: Path) -> None:
        self.url, self.written = url, written
        self.files = [SimpleNamespace(name="direct_url.json", locate=lambda: written)]

    def read_text(self, name: str) -> str | None:
        return (
            json.dumps({"url": self.url, "archive_info": {}}) if name == "direct_url.json" else None
        )


ZIP = "https://github.com/srleigh/pycentauri/archive/refs/heads/main.zip"


def test_container_install_from_a_branch_archive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import os
    import time as _time

    written = tmp_path / "direct_url.json"
    written.write_text("{}")
    monkeypatch.setattr(selfupdate, "_distribution", lambda n: _ArchiveDist(ZIP, written))
    state = tmp_path / "state.json"
    i = selfupdate.detect(state_file=state)  # installed just now, as at a container's start
    assert (i.kind, i.branch, i.commit, i.assume_latest) == ("pip-git", "main", None, True)
    old = _time.time() - 3600
    os.utime(written, (old, old))
    i = selfupdate.detect(state_file=state)  # installed an hour ago, commit unknown: update once
    assert i.kind == "pip-git" and i.commit is None and not i.assume_latest
    # a state file from before the last reinstall (the container started again) is ignored
    state.write_text(json.dumps({"owner": "srleigh", "repo": "pycentauri", "commit": OLD}))
    os.utime(state, (old - 100, old - 100))
    assert selfupdate.detect(state_file=state).commit is None
    os.utime(state, None)
    assert selfupdate.detect(state_file=state).commit == OLD


async def test_a_fresh_install_is_taken_as_the_newest(tmp_path: Path) -> None:
    r = Rig(tmp_path)
    r.up.install.commit, r.up.install.assume_latest = None, True
    assert not await r.up.check()
    assert r.cmds == [] and r.up.install.commit == NEW and r.up.state == "up to date"
    assert json.loads(r.state.read_text())["commit"] == NEW


async def test_an_unknown_old_install_updates_once(tmp_path: Path) -> None:
    r = Rig(tmp_path)
    r.up.install.commit = None
    assert await r.up.check()
    assert r.up.install.commit == NEW


def test_one_data_folder_for_everything(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from pycentauri import paths
    from pycentauri.obico import ObicoConfig
    from pycentauri.timelapse import TimelapseConfig

    monkeypatch.setenv("PYCENTAURI_DATA", str(tmp_path))
    assert paths.config_dir() == tmp_path / "config"
    assert ObicoConfig().model_dir == tmp_path / "cache" / "obico"
    assert TimelapseConfig().root == tmp_path / "data" / "timelapse"
    assert selfupdate.state_path() == tmp_path / "cache" / "installed-commit.json"
    monkeypatch.delenv("PYCENTAURI_DATA")
    assert paths.config_dir() == Path("~/.config/pycentauri").expanduser()
