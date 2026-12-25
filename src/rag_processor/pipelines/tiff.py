"""Count the pages of a TIFF file.

Prepare-Doc reads a TIFF as one picture: it processes the first page only, and
neither `num_pages` nor `pages_truncated` in its answer says that there were
more. The gateway therefore counts them itself.

A TIFF is a chain of directories, one for each image in it, so only those are
read and no picture is decoded.
"""

from __future__ import annotations

import struct
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path
    from typing import BinaryIO

# A chain is not followed further than this.
MAX_PAGES = 10_000
_MAX_ENTRIES = 65_535

_BYTE_ORDERS = {b"II": "<", b"MM": ">"}
_CLASSIC = 42
_BIG = 43
_SHORT = 3

# Tags that mark a directory as something other than a page: NewSubfileType has
# a bit for a smaller copy of another image (1) and one for a transparency mask
# (4). The older SubfileType uses the value 2 for a smaller copy.
_NEW_SUBFILE_TYPE = 254
_OLD_SUBFILE_TYPE = 255
_NOT_A_PAGE_BITS = 0b101
_OLD_SMALLER_COPY = 2


def _number(order: str, code: str, data: bytes, at: int) -> int:
    """Read one unsigned integer.

    Args:
        order (str): Byte order, for `struct`.
        code (str): Its `struct` format: H, I or Q.
        data (bytes): Where to read.
        at (int): Where it starts.

    Returns:
        int: The number.
    """
    return int.from_bytes(
        data[at : at + struct.calcsize(f"={code}")],
        "little" if order == "<" else "big",
    )


def count_pages(path: Path) -> int | None:
    """Count the pages of a TIFF.

    Args:
        path (Path): The file.

    Returns:
        int | None: Its pages, without thumbnails and masks, as far as the file
        can be followed. None if it is not a TIFF.

    Raises:
        OSError: If the file cannot be read.
    """
    size = path.stat().st_size
    with path.open("rb") as file:
        return _count(file, size)


def _count(file: BinaryIO, size: int) -> int | None:
    """Follow the chain of directories.

    Args:
        file (BinaryIO): The TIFF, at its start.
        size (int): Its length in bytes.

    Returns:
        int | None: The pages, or None if this is not a TIFF.
    """
    header = file.read(16)
    order = _BYTE_ORDERS.get(header[:2])
    if order is None or len(header) < 8:
        return None
    version = _number(order, "H", header, 2)
    # A directory is a count, that many entries, and where the next one starts
    if version == _CLASSIC:
        count_code, offset_code, entry_size, value_at = "H", "I", 12, 8
        offset = _number(order, "I", header, 4)
    elif version == _BIG and len(header) == 16:
        count_code, offset_code, entry_size, value_at = "Q", "Q", 20, 12
        offset = _number(order, "Q", header, 8)
    else:
        return None
    count_size = struct.calcsize(f"={count_code}")
    offset_size = struct.calcsize(f"={offset_code}")

    # #CRITICAL: Security: the offsets come from an uploaded file.
    # #VERIFY: none is followed twice or beyond the end, and both the number of
    # directories and what is read for one are bounded.
    pages = 0
    seen: set[int] = set()
    while 0 < offset < size and offset not in seen and len(seen) < MAX_PAGES:
        seen.add(offset)
        file.seek(offset)
        raw = file.read(count_size)
        if len(raw) < count_size:
            break
        entries = _number(order, count_code, raw, 0)
        if entries > _MAX_ENTRIES:
            break
        table = file.read(entries * entry_size + offset_size)
        if len(table) < entries * entry_size + offset_size:
            break
        pages += not any(
            _marks_another_kind(table, start, order, value_at)
            for start in range(0, entries * entry_size, entry_size)
        )
        offset = _number(order, offset_code, table, entries * entry_size)
    return pages


def _marks_another_kind(table: bytes, start: int, order: str, value_at: int) -> bool:
    """Tell whether an entry says that its directory is not a page.

    Args:
        table (bytes): The entries of one directory.
        start (int): Where the entry starts.
        order (str): Byte order, for `struct`.
        value_at (int): Where the value starts within an entry.

    Returns:
        bool: True for a thumbnail or mask.
    """
    tag = _number(order, "H", table, start)
    if tag not in (_NEW_SUBFILE_TYPE, _OLD_SUBFILE_TYPE):
        return False
    code = "H" if _number(order, "H", table, start + 2) == _SHORT else "I"
    value = _number(order, code, table, start + value_at)
    if tag == _NEW_SUBFILE_TYPE:
        return bool(value & _NOT_A_PAGE_BITS)
    return value == _OLD_SMALLER_COPY
