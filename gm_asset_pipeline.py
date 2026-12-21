"""Shared, bounded readers used by PMT's GameMaker asset pipeline.

This module intentionally separates format discovery from rendering. GameMaker
resource layouts are version-dependent; readers return diagnostics when a layout
cannot be established instead of guessing offsets and producing corrupt previews.
"""
from __future__ import annotations

import mmap
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable


MAX_BANK_SIZE = 512 * 1024 * 1024
MAX_BANK_STRINGS = 2000
MAX_BANK_STRING_LENGTH = 256
MAX_POINTERS = 100_000


@dataclass
class BankReport:
    path: Path
    size: int
    valid_fsbk: bool = False
    chunks: list[tuple[str, int, int]] = field(default_factory=list)
    strings: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class TexturePageItem:
    index: int
    source_x: int
    source_y: int
    source_width: int
    source_height: int
    target_x: int
    target_y: int
    target_width: int
    target_height: int
    bounding_width: int
    bounding_height: int
    texture_page_id: int


@dataclass
class PipelineReport:
    game_version: tuple[int, int, int, int] | None = None
    texture_page_items: list[TexturePageItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _u32(data: bytes | mmap.mmap, offset: int) -> int:
    if offset < 0 or offset + 4 > len(data):
        raise ValueError("32-bit read outside buffer")
    return struct.unpack_from("<I", data, offset)[0]


def inspect_fmod_bank(path: Path, max_strings: int = MAX_BANK_STRINGS) -> BankReport:
    """Inspect an FMOD bank without loading the complete bank into memory.

    FMOD banks are chunked with a four-byte tag and a little-endian payload size.
    String extraction is deliberately limited to known metadata chunks and a
    bounded scan window. This does not decode sample data or claim to enumerate
    every event in every FMOD bank generation.
    """
    size = path.stat().st_size
    report = BankReport(path=path, size=size)
    if size < 8 or size > MAX_BANK_SIZE:
        report.warnings.append("Bank size is outside PMT's safe inspection limit.")
        return report

    known_metadata = {"STID", "STRG", "FSTR", "ENVS", "PLAT"}
    seen: set[str] = set()
    with path.open("rb") as handle:
        with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
            pos = 0
            while pos + 8 <= size and len(report.chunks) < 512:
                tag_bytes = data[pos:pos + 4]
                if not all(32 <= b <= 126 for b in tag_bytes):
                    break
                tag = tag_bytes.decode("ascii", "replace")
                length = _u32(data, pos + 4)
                start, end = pos + 8, pos + 8 + length
                if end > size:
                    report.warnings.append(f"{tag} chunk at 0x{pos:X} extends past EOF.")
                    break
                report.chunks.append((tag, length, pos))
                if tag == "BKHD":
                    report.valid_fsbk = True
                if tag in known_metadata:
                    # Scan this metadata chunk in small blocks; do not copy sample
                    # payloads or allocate a second bank-sized buffer.
                    cursor = start
                    carry = b""
                    while cursor < end and len(report.strings) < max_strings:
                        block = bytes(data[cursor:min(cursor + 256 * 1024, end)])
                        cursor += len(block)
                        sample = carry + block
                        for match in re.finditer(rb"[ -~]{4,256}", sample):
                            value = match.group(0).decode("utf-8", "replace").strip()
                            if value and value not in seen:
                                seen.add(value)
                                report.strings.append(value)
                                if len(report.strings) >= max_strings:
                                    break
                        carry = sample[-255:]
                pos = end

            # Event paths can appear in metadata or string tables. Keep this
            # bounded and deduplicate against the chunk scan above.
            if report.valid_fsbk and len(report.strings) < max_strings:
                limit = min(size, 16 * 1024 * 1024)
                scan = data[:limit]
                for match in re.finditer(rb"event:/[^\x00\r\n]{1,160}", scan):
                    value = match.group(0).decode("utf-8", "replace").strip()
                    if value and value not in seen:
                        seen.add(value)
                        report.strings.append(value)
                        if len(report.strings) >= max_strings:
                            break

    if not report.valid_fsbk:
        report.warnings.append("No BKHD header was found; this may not be an FMOD Studio bank.")
    return report


def parse_tpag_items(data: bytes | mmap.mmap, chunk_offset: int, chunk_size: int) -> tuple[list[TexturePageItem], list[str]]:
    """Parse GameMaker TPAG's pointer table and 22-byte texture-page records.

    Each record contains eleven uint16 values:
    source x/y/width/height, target x/y/width/height, bounding width/height,
    and texture-page ID. Pointers in the file are absolute offsets.
    """
    warnings: list[str] = []
    items: list[TexturePageItem] = []
    if chunk_size < 4 or chunk_offset < 0 or chunk_offset + chunk_size > len(data):
        return items, ["TPAG chunk bounds are invalid."]
    # Callers pass the payload offset and payload size (not the 8-byte
    # outer chunk header), matching the main scanner's chunk descriptor.
    payload_start = chunk_offset
    payload_end = chunk_offset + chunk_size
    if payload_end > len(data) or payload_start + 4 > payload_end:
        return items, ["TPAG payload bounds are invalid."]
    count = _u32(data, payload_start)
    table_end = payload_start + 4 + count * 4
    if count > MAX_POINTERS or table_end > payload_end:
        return items, [f"TPAG pointer count {count} is inconsistent with chunk size."]
    for index in range(count):
        ptr = _u32(data, payload_start + 4 + index * 4)
        if ptr < table_end or ptr + 22 > payload_end:
            warnings.append(f"TPAG item {index}: pointer is outside the record area.")
            continue
        sx, sy, sw, sh, tx, ty, tw, th, bw, bh, page_id = struct.unpack_from("<11H", data, ptr)
        if sw == 0 or sh == 0 or bw == 0 or bh == 0:
            warnings.append(f"TPAG item {index}: zero-sized atlas rectangle; skipped.")
            continue
        items.append(TexturePageItem(index, sx, sy, sw, sh, tx, ty, tw, th, bw, bh, page_id))
    return items, warnings


def inspect_compiled_payload(payload: bytes, words_per_line: int = 4) -> str:
    """Return a readable byte/word view of compiled GML payload bytes.

    This is inspection, not decompilation: opcode meaning depends on the exact
    GameMaker VM version and instruction encoding.
    """
    lines = [
        f"Compiled payload: {len(payload):,} bytes",
        "Offset      Bytes                                         32-bit words",
    ]
    width = max(1, min(16, words_per_line * 4))
    for offset in range(0, len(payload), width):
        block = payload[offset:offset + width]
        hex_bytes = " ".join(f"{b:02X}" for b in block)
        words = []
        for pos in range(0, len(block), 4):
            part = block[pos:pos + 4]
            words.append(f"{int.from_bytes(part.ljust(4, bytes([0])), 'little'):08X}")
        lines.append(f"{offset:08X}  {hex_bytes:<47}  {' '.join(words)}")
    return "\n".join(lines)


def find_bank_files(game_file: Path) -> list[Path]:
    """Find nearby FMOD banks without recursively crawling the whole game tree."""
    roots = [game_file.parent, game_file.parent / "sound"]
    found: dict[str, Path] = {}
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for path in root.iterdir():
                if path.is_file() and path.suffix.lower() == ".bank":
                    found[str(path.resolve())] = path
        except OSError:
            continue
    return sorted(found.values(), key=lambda p: p.name.casefold())
