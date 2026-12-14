"""A rendered page as the model is shown it: one picture per part, each small enough to be
read as it is (never shrunk until its text is a blur), so a page of any size is seen whole
across its parts: a spreadsheet's sheet drawn on one page (every row and column) comes in as
many parts as it takes, row bands by column bands, in reading order.

Used by the build tool and ``plx.look`` (``operator_api.file_build``) and the Ask
workspace's ``plx-look`` / ``plx-show`` (``operating.ask_shell``): one definition of how a
page becomes the images a model sees. Needs Pillow to cut a page into parts; without it a
page goes whole when it fits one image and is otherwise said not shown (never dropped
silently: ``Parts.why``)."""
from __future__ import annotations

import base64
import io
import logging
from dataclasses import dataclass, field
from typing import Optional

_LOG = logging.getLogger("operating.page_images")

# one part's longest side in pixels: what the model reads without it being shrunk
TILE = 1280
# parts shown of a picture when none are named (any may be asked for)
LOOK = 4
# a picture decoded on the host at most (its header is read first: a larger one is said,
# never decoded); a PDF page is never decoded whole: it is drawn part by part
MOST_PIXELS = 100_000_000
# one image block's encoded size (the model's input bound for one image)
MOST_BYTES = 1_000_000
MEDIA = {b"\x89PNG": "image/png", b"\xff\xd8\xff": "image/jpeg", b"GIF8": "image/gif"}


@dataclass
class Parts:
    """A page's parts as image blocks (``{"type": "image", "data", "mimeType"}``), how many
    parts it has, and why any part is not shown."""
    blocks: list[dict[str, str]] = field(default_factory=list)
    count: int = 0
    grid: tuple[int, int] = (1, 1)   # (row bands, column bands)
    why: str = ""


def _mime(data: bytes) -> Optional[str]:
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return next((m for magic, m in MEDIA.items() if data.startswith(magic)), None)


def _block(data: bytes, mime: str) -> dict[str, str]:
    return {"type": "image", "data": base64.b64encode(data).decode("ascii"), "mimeType": mime}


def parts(data: bytes, wanted: Optional[list[int]] = None, tile: int = TILE) -> Parts:
    """The page ``data`` (PNG, JPEG, GIF or WebP bytes) cut into parts of at most ``tile``
    pixels a side; ``wanted``: which parts (1-based, reading order) become blocks (None:
    every part)."""
    mime = _mime(data or b"")
    if mime is None:
        return Parts(why="not a picture (PNG, JPEG, GIF or WebP)")
    try:
        from PIL import Image
    except ImportError:
        if len(data) <= MOST_BYTES:
            return Parts([_block(data, mime)] if not wanted or 1 in wanted else [], 1)
        return Parts(count=1, why="too large to show whole and Pillow is not installed here to "
                     "cut it into parts")
    try:
        with Image.open(io.BytesIO(data)) as raw:
            if raw.size[0] * raw.size[1] > MOST_PIXELS:
                return Parts(why=f"{raw.size[0]} x {raw.size[1]} pixels: more than "
                             f"{MOST_PIXELS:,} are not decoded here; draw it smaller or in "
                             "pieces")
            raw.load()
            img = raw.convert("RGBA" if "A" in raw.getbands() else "RGB")
    except Exception as err:  # noqa: BLE001 - said in the result, never a silent blank
        _LOG.warning("page image unreadable: %s", type(err).__name__)
        return Parts(why=f"the picture could not be read ({type(err).__name__})")
    w, h = img.size
    cols, rows = -(-w // tile), -(-h // tile)
    out = Parts(count=rows * cols, grid=(rows, cols))
    n = 0
    for r in range(rows):
        for c in range(cols):
            n += 1
            if wanted and n not in wanted:
                continue
            piece = img.crop((c * tile, r * tile, min(w, (c + 1) * tile), min(h, (r + 1) * tile)))
            buf = io.BytesIO()
            piece.save(buf, format="PNG", optimize=True)
            if buf.tell() > MOST_BYTES:
                buf = io.BytesIO()
                piece.convert("RGB").save(buf, format="JPEG", quality=85)
            if buf.tell() > MOST_BYTES:
                out.why = f"part {n} is larger than one image may be even as a JPEG"
                continue
            out.blocks.append(_block(buf.getvalue(),
                                     "image/png" if buf.getvalue()[:4] == b"\x89PNG"
                                     else "image/jpeg"))
    return out


def stripped(content: list) -> list:
    """MCP content with each image's data left out (``{"type": "image", "mimeType",
    "bytes"}``): what a session keeps of a result it has passed on to the model."""
    out = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "image" \
                and isinstance(block.get("data"), str):
            out.append({"type": "image", "mimeType": block.get("mimeType"),
                        "bytes": len(block["data"]) * 3 // 4})
        else:
            out.append(block)
    return out


__all__ = ["LOOK", "MOST_BYTES", "MOST_PIXELS", "Parts", "TILE", "parts", "stripped"]
