"""Preview images embedded in G-code files.

Slicers (PrusaSlicer, OrcaSlicer, ElegooSlicer, ...) put base64 images at the top of
the file, in comment blocks::

    ; thumbnail begin 144x144 3100
    ; iVBORw0KGgo...
    ; thumbnail end

(also ``; thumbnail_PNG begin`` / ``thumbnail_JPG`` / ``thumbnail_QOI``). The printer
shows one on its screen; :func:`fetch_thumbnail` reads the start of a file from the
printer's HTTP download and returns the largest PNG or JPEG, so the web UI can show the
same picture. QOI images are skipped (browsers can't show them).
"""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Iterable

_BEGIN = re.compile(r"^;\s*thumbnail(?:_(PNG|JPG|JPEG|QOI))?\s+begin\s+(\d+)\s*x\s*(\d+)", re.I)
_END = re.compile(r"^;\s*thumbnail(?:_\w+)?\s+end", re.I)

# Thumbnails sit in the header; stop reading once the G-code proper starts or after this
# much text, whichever comes first.
HEAD_LIMIT = 2 * 1024 * 1024


def _media_type(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    return None


def extract_thumbnail(lines: Iterable[str]) -> tuple[bytes, str] | None:
    """Return ``(image bytes, media type)`` of the largest PNG/JPEG thumbnail in the
    header of a G-code file given as lines, or ``None`` if there is none."""
    best: tuple[int, bytes, str] | None = None
    size = 0
    chunks: list[str] | None = None
    area = 0
    read = 0
    for raw in lines:
        read += len(raw)
        line = raw.strip()
        if chunks is None:
            m = _BEGIN.match(line)
            if m:
                chunks = []
                area = int(m.group(2)) * int(m.group(3))
                continue
            if line and not line.startswith(";"):
                break  # G-code starts: the header is over
            if read > HEAD_LIMIT:
                break
            continue
        if _END.match(line):
            try:
                data = base64.b64decode("".join(chunks), validate=True)
            except (binascii.Error, ValueError):
                data = b""
            media = _media_type(data)
            if media and (best is None or area > size):
                best, size = (area, data, media), area
            chunks = None
            continue
        if not line.startswith(";") or read > HEAD_LIMIT:
            break  # a block that never ends
        chunks.append(line[1:].strip())
    return (best[1], best[2]) if best else None


async def fetch_thumbnail(url: str) -> tuple[bytes, str] | None:
    """Read the start of a G-code file over HTTP and return its thumbnail (see
    :func:`extract_thumbnail`). Only the header is downloaded."""
    import httpx

    async with (
        httpx.AsyncClient(timeout=httpx.Timeout(connect=10, read=30, write=10, pool=10)) as client,
        client.stream("GET", url) as resp,
    ):
        resp.raise_for_status()
        lines: list[str] = []
        read = 0
        async for line in resp.aiter_lines():
            lines.append(line)
            read += len(line)
            s = line.strip()
            if (s and not s.startswith(";")) or read > HEAD_LIMIT:
                break
        return extract_thumbnail(lines)
