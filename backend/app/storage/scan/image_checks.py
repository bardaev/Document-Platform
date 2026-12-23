"""Image dimension checks from headers BEFORE any decoding (FILE_SECURITY.md §4).

width*height > 100 MP => block (pixel bomb). Animated GIF frames > 1000 =>
suspicious. Pure header parsing; no image library, no pixel decoding.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path

MAX_PIXELS = 100_000_000
MAX_GIF_FRAMES = 1000


@dataclass
class ImageVerdict:
    width: int | None = None
    height: int | None = None
    flags: list[str] = field(default_factory=list)
    block: bool = False
    suspicious: bool = False


def _bomb(verdict: ImageVerdict) -> None:
    if verdict.width and verdict.height and verdict.width * verdict.height > MAX_PIXELS:
        verdict.flags.append("pixel_bomb")
        verdict.block = True


def check_image(path: Path, format_key: str) -> ImageVerdict:
    verdict = ImageVerdict()
    with open(path, "rb") as handle:
        if format_key == "png":
            handle.seek(16)
            data = handle.read(8)
            if len(data) == 8:
                verdict.width, verdict.height = struct.unpack(">II", data)
        elif format_key == "gif":
            handle.seek(6)
            data = handle.read(4)
            if len(data) == 4:
                verdict.width, verdict.height = struct.unpack("<HH", data)
            frames = _count_gif_frames(path)
            if frames > MAX_GIF_FRAMES:
                verdict.flags.append("too_many_frames")
                verdict.suspicious = True
        elif format_key == "bmp":
            handle.seek(18)
            data = handle.read(8)
            if len(data) == 8:
                verdict.width, verdict.height = struct.unpack("<ii", data)
                verdict.height = abs(verdict.height)
        elif format_key == "jpeg":
            verdict.width, verdict.height = _jpeg_dimensions(handle)
        elif format_key == "webp":
            _webp_dimensions(handle, verdict)
        elif format_key == "tiff":
            _tiff_dimensions(handle, verdict)
    _bomb(verdict)
    return verdict


def _count_gif_frames(path: Path) -> int:
    """Count image descriptors (0x2C) streaming; bounded scan of the whole file."""
    count = 0
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(8 * 1024 * 1024)
            if not chunk:
                break
            count += chunk.count(b"\x2c")
            if count > MAX_GIF_FRAMES:
                break
    return count


def _jpeg_dimensions(handle: object) -> tuple[int | None, int | None]:
    import typing

    h = typing.cast(typing.BinaryIO, handle)
    h.seek(2)
    while True:
        marker = h.read(2)
        if len(marker) < 2 or marker[0] != 0xFF:
            return None, None
        code = marker[1]
        if code in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            segment = h.read(7)
            if len(segment) == 7:
                height, width = struct.unpack(">HH", segment[3:7])
                return width, height
            return None, None
        if code in (0xD8, 0xD9) or 0xD0 <= code <= 0xD7:
            continue
        length_bytes = h.read(2)
        if len(length_bytes) < 2:
            return None, None
        length = struct.unpack(">H", length_bytes)[0]
        h.seek(length - 2, 1)


def _webp_dimensions(handle: object, verdict: ImageVerdict) -> None:
    import typing

    h = typing.cast(typing.BinaryIO, handle)
    h.seek(12)
    fourcc = h.read(4)
    if fourcc == b"VP8X":
        h.seek(24)
        data = h.read(6)
        if len(data) == 6:
            verdict.width = int.from_bytes(data[0:3], "little") + 1
            verdict.height = int.from_bytes(data[3:6], "little") + 1
    elif fourcc == b"VP8 ":
        h.seek(26)
        data = h.read(4)
        if len(data) == 4:
            verdict.width = struct.unpack("<H", data[0:2])[0] & 0x3FFF
            verdict.height = struct.unpack("<H", data[2:4])[0] & 0x3FFF
    elif fourcc == b"VP8L":
        h.seek(21)
        data = h.read(4)
        if len(data) == 4:
            bits = int.from_bytes(data, "little")
            verdict.width = (bits & 0x3FFF) + 1
            verdict.height = ((bits >> 14) & 0x3FFF) + 1


def _tiff_dimensions(handle: object, verdict: ImageVerdict) -> None:
    import typing

    h = typing.cast(typing.BinaryIO, handle)
    h.seek(0)
    endian = h.read(2)
    order = "<" if endian == b"II" else ">"
    h.seek(4)
    offset_data = h.read(4)
    if len(offset_data) < 4:
        return
    offset = struct.unpack(order + "I", offset_data)[0]
    h.seek(offset)
    count_data = h.read(2)
    if len(count_data) < 2:
        return
    count = struct.unpack(order + "H", count_data)[0]
    for _ in range(min(count, 1024)):
        entry = h.read(12)
        if len(entry) < 12:
            break
        tag, typ = struct.unpack(order + "HH", entry[0:4])
        if tag in (256, 257) and typ in (3, 4):
            value = struct.unpack(order + "I", entry[8:12])[0]
            if typ == 3:
                value = struct.unpack(order + "H", entry[8:10])[0]
            if tag == 256:
                verdict.width = value
            else:
                verdict.height = value
