"""Keep pycentauri up to date from GitHub, on its own, while nothing is printing.

Every ``interval_s`` (default 60) the server asks GitHub for the newest commit on the
branch it was installed from, through git's own ref listing
(``https://github.com/<owner>/<repo>.git/info/refs``), which isn't subject to the
REST API's hourly limit. When there is a newer commit and the printer is idle (or has been
unreachable for 10 minutes, e.g. switched off), it installs that commit into the same
Python environment, checks that the new version imports, and restarts the server in
place (same process id, same command line). If the new version doesn't import, the old
commit is put back.

How it installs depends on how pycentauri was installed, found out at start:

- **from a git URL with pip** (``pip install "git+https://github.com/owner/repo"``): pip
  records the URL and commit (PEP 610 ``direct_url.json``); the update installs the new
  commit's source archive from GitHub with the same extras;
- **an editable install from a git checkout** (``pip install -e .``): ``git pull
  --ff-only`` in the checkout, then the dependencies again;
- **from a GitHub archive URL** (``pip install "pycentauri @ https://github.com/owner/repo/
  archive/refs/heads/main.zip"``, e.g. a container that installs it at every start): as
  above. A fresh install (in the last 15 minutes, as at a container's start) is taken to
  be the branch's newest commit;
- from PyPI or anything else: no self-update; the reason is shown in ``/api/update``.

The installed commit is kept in the cache folder (:mod:`pycentauri.paths`).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

IDLE_CODES = {0, 8, 9}  # idle, stopped, completed
UNREACHABLE_IDLE_S = 600.0  # the printer away this long counts as idle (switched off)
FRESH_INSTALL_S = 900.0  # installed this recently: it's the branch's newest commit
_GITHUB = re.compile(r"github\.com[/:]([^/]+)/([^/]+?)(?:\.git)?/?$")
_ARCHIVE = re.compile(
    r"github\.com/([^/]+)/([^/]+)/archive/(?:refs/heads/(.+?)|([0-9a-f]{7,40}))\.(?:zip|tar\.gz)$"
)


def state_path() -> Path:
    from pycentauri import paths

    return paths.cache_dir() / "installed-commit.json"


@dataclass
class Install:
    """Where this pycentauri came from and how to update it (``kind`` None: it can't)."""

    kind: str | None  # "pip-git", "checkout" or None
    owner: str = ""
    repo: str = ""
    branch: str = "main"
    commit: str | None = None
    path: Path | None = None  # the checkout, for "checkout"
    reason: str = ""  # why it can't update itself
    extras: list[str] = field(default_factory=list)
    assume_latest: bool = False  # commit unknown but just installed: take the newest as it


def _run(cmd: list[str], cwd: Path | None = None, timeout: float = 900) -> str:
    out = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)
    if out.returncode != 0:
        raise RuntimeError(
            f"{' '.join(cmd[:4])} ... failed: {(out.stderr or out.stdout).strip()[-400:]}"
        )
    return out.stdout


def _extras() -> list[str]:
    found = ["server"]
    with contextlib.suppress(ImportError):
        import mcp  # noqa: F401

        found.append("mcp")
    return found


def _distribution(name: str) -> Any:
    return metadata.distribution(name)


def _installed_at(dist: Any) -> float | None:
    """When pip wrote this install (its ``direct_url.json``)."""
    with contextlib.suppress(Exception):
        for f in dist.files or []:
            if f.name == "direct_url.json":
                return float(Path(f.locate()).stat().st_mtime)
    return None


def detect(
    dist_name: str = "pycentauri", state_file: Path | None = None, now: float | None = None
) -> Install:
    """Find out how pycentauri was installed."""
    state_file = state_file or state_path()
    now = time.time() if now is None else now
    try:
        dist = _distribution(dist_name)
    except metadata.PackageNotFoundError:
        return Install(None, reason="pycentauri isn't installed as a package")
    raw = dist.read_text("direct_url.json")
    if not raw:
        return Install(None, reason="installed from PyPI: update with pip")  # no direct URL
    info = json.loads(raw)
    url = str(info.get("url", ""))
    if info.get("dir_info", {}).get("editable") and url.startswith("file://"):
        path = Path(url[len("file://") :])
        try:
            remote = _run(["git", "remote", "get-url", "origin"], cwd=path).strip()
            head = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=path).strip()
            sha = _run(["git", "rev-parse", "HEAD"], cwd=path).strip()
        except (OSError, RuntimeError, subprocess.SubprocessError) as err:
            return Install(None, reason=f"editable install, but not a git checkout ({err})")
        m = _GITHUB.search(remote)
        if not m:
            return Install(None, reason=f"the checkout's origin isn't on GitHub: {remote}")
        return Install("checkout", m[1], m[2], head, sha, path, extras=_extras())
    vcs = info.get("vcs_info") or {}
    commit: str | None = vcs.get("commit_id")
    branch: str = vcs.get("requested_revision") or "main"
    a = _ARCHIVE.search(url)
    m = a or _GITHUB.search(url.removeprefix("git+"))
    if not m:
        why = "installed from PyPI" if not url else f"installed from {url}: not a GitHub repository"
        return Install(None, reason=why)
    if a is not None:  # an archive: of a branch, or of a commit (our own updates)
        branch, commit = (a[3], None) if a[3] else ("main", a[4])
    if re.fullmatch(r"[0-9a-f]{7,40}", branch):  # pinned to a commit: follow main
        branch = "main"
    installed_at = _installed_at(dist)
    with contextlib.suppress(OSError, ValueError, KeyError):  # what we installed last
        saved = json.loads(state_file.expanduser().read_text())
        newer = installed_at is None or state_file.stat().st_mtime >= installed_at - 5
        if newer and saved.get("owner") == m[1] and saved.get("repo") == m[2]:
            commit, branch = saved["commit"], saved.get("branch", branch)
    fresh = commit is None and installed_at is not None and now - installed_at < FRESH_INSTALL_S
    return Install("pip-git", m[1], m[2], branch, commit, extras=_extras(), assume_latest=fresh)


def parse_refs(body: bytes, branch: str) -> str | None:
    """The commit of ``refs/heads/<branch>`` in a git smart-HTTP ref advertisement."""
    want = f"refs/heads/{branch}".encode()
    for line in body.split(b"\n"):
        parts = line.split(b"\x00", 1)[0].split(b" ")
        if len(parts) == 2 and parts[1] == want:
            sha = parts[0][-40:]
            if re.fullmatch(rb"[0-9a-f]{40}", sha):
                return sha.decode()
    return None


async def latest_commit(owner: str, repo: str, branch: str) -> str | None:
    import httpx

    url = f"https://github.com/{owner}/{repo}.git/info/refs?service=git-upload-pack"
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
        r = await c.get(url, headers={"User-Agent": "git/2.40 pycentauri-self-update"})
        r.raise_for_status()
        return parse_refs(r.content, branch)


class SelfUpdater:
    """Polls GitHub and updates pycentauri while the printer is idle; then asks the server
    to restart (``request_restart``)."""

    def __init__(
        self,
        install: Install,
        *,
        enabled: bool = True,
        interval_s: float = 60.0,
        printer_idle: Callable[[], Awaitable[bool | None]],
        request_restart: Callable[[], None],
        fetch_latest: Callable[[str, str, str], Awaitable[str | None]] = latest_commit,
        run: Callable[[list[str], Path | None], str] | None = None,
        now: Callable[[], float] = time.monotonic,
        state_file: Path | None = None,
    ) -> None:
        self.install = install
        self.enabled = enabled
        self.interval_s = interval_s
        self._idle = printer_idle
        self._restart = request_restart
        self._fetch = fetch_latest
        self._run = run or (lambda cmd, cwd: _run(cmd, cwd))
        self._now = now
        self._state_file = (state_file or state_path()).expanduser()
        self.latest: str | None = None
        self.state = "off" if not enabled else ("watching" if install.kind else "unavailable")
        self.last_error: str | None = None
        self.last_check: float | None = None
        self._unreachable_since: float | None = None

    @property
    def active(self) -> bool:
        return self.enabled and self.install.kind is not None

    def public(self) -> dict[str, Any]:
        i = self.install
        return {
            "enabled": self.enabled,
            "available": i.kind is not None,
            "reason": i.reason or None,
            "source": f"github.com/{i.owner}/{i.repo}@{i.branch}" if i.kind else None,
            "installed": i.commit,
            "latest": self.latest,
            "state": self.state,
            "last_error": self.last_error,
            "interval_s": self.interval_s,
        }

    async def run(self) -> None:
        while True:
            if self.active:
                with contextlib.suppress(asyncio.CancelledError):
                    await self.check()
            await asyncio.sleep(self.interval_s)

    async def check(self) -> bool:
        """One round: returns True when it updated (and asked for a restart)."""
        if not self.active:
            return False
        i = self.install
        self.last_check = self._now()
        try:
            self.latest = await self._fetch(i.owner, i.repo, i.branch)
        except Exception as err:
            self.last_error = f"could not reach GitHub: {err!r}"
            return False
        if self.latest and i.commit is None and i.assume_latest:  # just installed: it's this one
            i.commit, i.assume_latest = self.latest, False
            self._record(self.latest)
        if not self.latest or self.latest == i.commit:
            self.state, self.last_error = "up to date", None
            return False
        idle = await self._idle()
        if idle is None:  # the printer doesn't answer: idle once it's been away a while
            if self._unreachable_since is None:
                self._unreachable_since = self._now()
            idle = self._now() - self._unreachable_since >= UNREACHABLE_IDLE_S
        else:
            self._unreachable_since = None
        if not idle:
            self.state = "update waiting for the print to finish"
            return False
        self.state = "updating"
        log.warning("self-update: %s -> %s", (i.commit or "?")[:10], self.latest[:10])
        try:
            await asyncio.to_thread(self._install, self.latest)
        except Exception as err:
            self.state, self.last_error = "update failed", repr(err)
            log.warning("self-update failed: %r", err)
            return False
        self.state = "restarting"
        self._restart()
        return True

    def _pip(self, *args: str) -> None:
        self._run(
            [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-q", *args],
            None,
        )

    def _source(self, commit: str) -> str:
        i = self.install
        extras = f"[{','.join(i.extras)}]" if i.extras else ""
        return f"pycentauri{extras} @ https://github.com/{i.owner}/{i.repo}/archive/{commit}.tar.gz"

    def _verify(self) -> None:
        self._run([sys.executable, "-c", "import pycentauri.server, pycentauri.cli"], None)

    def _install(self, commit: str) -> None:
        i = self.install
        old = i.commit
        if i.kind == "checkout":
            assert i.path is not None
            self._run(["git", "fetch", "-q", "origin", i.branch], i.path)
            self._run(["git", "merge", "-q", "--ff-only", commit], i.path)
            try:
                self._pip("-e", f"{i.path}[{','.join(i.extras)}]")
                self._verify()
            except Exception:
                if old:
                    self._run(["git", "reset", "-q", "--hard", old], i.path)
                raise
        else:
            try:
                self._pip("--force-reinstall", "--no-deps", self._source(commit))
                self._pip(self._source(commit))  # dependencies the new version added
                self._verify()
            except Exception:
                if old:
                    with contextlib.suppress(Exception):
                        self._pip("--force-reinstall", "--no-deps", self._source(old))
                raise
            self._record(commit)
        i.commit = commit

    def _record(self, commit: str) -> None:
        i = self.install
        with contextlib.suppress(OSError):
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            self._state_file.write_text(
                json.dumps({"owner": i.owner, "repo": i.repo, "branch": i.branch, "commit": commit})
            )


def restart_command() -> list[str]:
    """The command line this process was started with, to start it again."""
    orig = getattr(sys, "orig_argv", None) or [sys.executable, *sys.argv]
    return [sys.executable, *orig[1:]]
