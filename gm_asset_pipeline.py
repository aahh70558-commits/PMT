"""Shared, bounded readers used by PMT's GameMaker asset pipeline.

This module intentionally separates format discovery from rendering. GameMaker
resource layouts are version-dependent; readers return diagnostics when a layout
cannot be established instead of guessing offsets and producing corrupt previews.
"""
from __future__ import annotations

import mmap
import os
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
    file_offset: int = 0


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

    Each record is 22 bytes: ten uint16 atlas fields followed by a signed
    int16 texture-page ID. Pointers in the file are absolute offsets.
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
        sx, sy, sw, sh, tx, ty, tw, th, bw, bh, page_id = struct.unpack_from("<10Hh", data, ptr)
        if sw == 0 or sh == 0 or bw == 0 or bh == 0:
            warnings.append(f"TPAG item {index}: zero-sized atlas rectangle; skipped.")
            continue
        items.append(TexturePageItem(index, sx, sy, sw, sh, tx, ty, tw, th, bw, bh, page_id, ptr))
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


def find_bank_files(game_file: Path, max_depth: int = 6, max_files: int = 20_000) -> list[Path]:
    """Find .bank files beside data.win and in nearby subfolders, with traversal limits.

    The scan starts at data.win's parent, follows nested asset/sound directories,
    skips common cache/VCS folders, and avoids following symlinked directories.
    """
    root = game_file.parent
    if not root.is_dir():
        return []
    found: dict[str, Path] = {}
    skipped = {".git", ".hg", ".svn", "__pycache__", ".cache", "node_modules"}
    visited_files = 0
    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        try:
            depth = len(current_path.relative_to(root).parts)
        except ValueError:
            dirs[:] = []
            continue
        if depth >= max_depth:
            dirs[:] = []
        else:
            dirs[:] = sorted(
                (name for name in dirs if name.casefold() not in skipped
                 and not (current_path / name).is_symlink()),
                key=str.casefold
            )
        for filename in files:
            visited_files += 1
            if visited_files > max_files:
                return sorted(found.values(), key=lambda p: str(p).casefold())
            if Path(filename).suffix.lower() != ".bank":
                continue
            candidate = current_path / filename
            try:
                if candidate.is_file():
                    found[str(candidate.resolve())] = candidate
            except OSError:
                continue
    return sorted(found.values(), key=lambda p: str(p).casefold())

# ---------------------------------------------------------------------------
# Version-aware GameMaker resource readers
# ---------------------------------------------------------------------------

import bz2


@dataclass
class GameMakerVersion:
    bytecode: int = 0
    major: int = 0
    minor: int = 0
    release: int = 0
    build: int = 0
    label: str = "unknown"
    gms2: bool = False
    gm2022_1: bool = False
    gm2022_3: bool = False
    gm2022_5: bool = False
    gm2022_9: bool = False
    gms2_2_2_302: bool = False
    gm2024_13: bool = False


@dataclass
class SpriteFrame:
    index: int
    tpag_item_index: int
    texture_page_id: int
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


@dataclass
class SpriteResource:
    index: int
    name: str
    width: int
    height: int
    origin_x: int
    origin_y: int
    special: bool = False
    sprite_version: int = 0
    sprite_type: int = 0
    frames: list[SpriteFrame] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class ObjectResource:
    index: int
    name: str
    sprite_index: int
    sprite_name: str = ""


@dataclass
class TexturePage:
    index: int
    width: int
    height: int
    format: str
    file_offset: int
    block_size: int
    bgra: bytes | None = None
    warning: str = ""
    png: bytes | None = None


@dataclass
class RoomLayer:
    name: str
    layer_id: int
    layer_type: int
    depth: int
    instance_ids: list[int] = field(default_factory=list)


@dataclass
class ParsedRoom:
    index: int
    name: str
    offset: int
    width: int
    height: int
    instances: list[dict] = field(default_factory=list)
    layers: list[RoomLayer] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _safe_u32(data, offset):
    if offset < 0 or offset + 4 > len(data):
        raise ValueError("uint32 read outside file")
    return struct.unpack_from("<I", data, offset)[0]


def _safe_i32(data, offset):
    if offset < 0 or offset + 4 > len(data):
        raise ValueError("int32 read outside file")
    return struct.unpack_from("<i", data, offset)[0]


def _safe_f32(data, offset):
    if offset < 0 or offset + 4 > len(data):
        raise ValueError("float read outside file")
    return struct.unpack_from("<f", data, offset)[0]


def _read_gm_string(data, ptr):
    if not ptr or ptr < 4 or ptr >= len(data):
        return ""
    try:
        length = _safe_u32(data, ptr - 4)
        if length > 1_000_000 or ptr + length > len(data):
            return ""
        return bytes(data[ptr:ptr + length]).decode("utf-8", "replace")
    except (ValueError, struct.error):
        return ""


def _pointer_list(data, list_ptr, max_count=200_000):
    if not list_ptr or list_ptr + 4 > len(data):
        return []
    count = _safe_u32(data, list_ptr)
    if count > max_count or list_ptr + 4 + count * 4 > len(data):
        return []
    return [_safe_u32(data, list_ptr + 4 + i * 4) for i in range(count)]


def detect_game_maker_version(data, chunks):
    """Read GEN8's stored VM bytecode version and infer newer format gates from chunks."""
    result = GameMakerVersion()
    gen = chunks.get("GEN8")
    if not gen:
        return result
    start, size = gen
    if size < 64 or start + 64 > len(data):
        return result
    result.bytecode = data[start + 1]
    result.major, result.minor, result.release, result.build = struct.unpack_from("<4I", data, start + 44)
    result.gms2 = result.major >= 2 or any(k in chunks for k in ("SEQN", "TGIN", "FEDS"))
    # Chunk markers are authoritative lower bounds for these structural changes.
    result.gm2022_1 = any(k in chunks for k in ("FEAT", "PSEM", "UILR"))
    result.gms2_2_2_302 = any(k in chunks for k in ("SEQN", "FEDS", "FEAT", "PSEM", "UILR"))
    result.gm2024_13 = "UILR" in chunks
    result.gm2022_3 = False
    result.gm2022_5 = False
    result.gm2022_9 = False
    if "TGIN" in chunks and "TXTR" in chunks:
        tx_start, tx_size = chunks["TXTR"]
        try:
            count = _safe_u32(data, tx_start)
            if count and tx_start + 4 + count * 4 <= tx_start + tx_size:
                first = _safe_u32(data, tx_start + 4)
                if first + 28 <= len(data):
                    block = _safe_u32(data, first + 8)
                    width = _safe_i32(data, first + 12)
                    height = _safe_i32(data, first + 16)
                    blob_ptr = _safe_u32(data, first + 24)
                    magic = bytes(data[blob_ptr:blob_ptr + 4]) if blob_ptr + 4 <= len(data) else b""
                    result.gm2022_9 = (
                        0 < block <= 256 * 1024 * 1024
                        and 0 < width <= 16384 and 0 < height <= 16384
                        and magic in (b"2zoq", b"fioq", bytes((137, 80, 78, 71)), b"DDS ")
                    )
                    if result.gm2022_9:
                        result.gm2022_3 = True
                        result.gm2022_5 = True
                    elif first + 16 <= len(data):
                        block23 = _safe_u32(data, first + 8)
                        blob23 = _safe_u32(data, first + 12)
                        magic23 = bytes(data[blob23:blob23 + 4]) if blob23 + 4 <= len(data) else b""
                        if 0 < block23 <= 256 * 1024 * 1024 and magic23 in (b"2zoq", b"fioq", bytes((137, 80, 78, 71)), b"DDS "):
                            result.gm2022_3 = True
                            if magic23 == b"2zoq":
                                result.gm2022_5 = bytes(data[blob23 + 12:blob23 + 15]) == b"BZh"
        except (ValueError, struct.error):
            pass
    if result.gm2022_9:
        result.label = "GameMaker 2022.9+ texture layout"
    elif "FEDS" in chunks:
        result.label = "GameMaker 2.3.6+ (FEDS); bytecode " + str(result.bytecode)
    elif "SEQN" in chunks:
        result.label = "GameMaker 2.3+; bytecode " + str(result.bytecode)
    else:
        result.label = f"runtime {result.major}.{result.minor}.{result.release}.{result.build}; bytecode {result.bytecode}"
    return result


def decode_gm_qoi(qoi_data, max_pixels=64_000_000):
    """Decode GameMaker's fioq QOI variant to BGRA bytes."""
    if len(qoi_data) < 12 or qoi_data[:4] != b"fioq":
        raise ValueError("Invalid GameMaker QOI header")
    width, height = struct.unpack_from("<HH", qoi_data, 4)
    payload_len = _safe_u32(qoi_data, 8)
    if width <= 0 or height <= 0 or width * height > max_pixels:
        raise ValueError(f"Unsafe QOI dimensions {width}x{height}")
    if payload_len > len(qoi_data) - 12:
        raise ValueError("QOI payload length exceeds texture block")
    src = memoryview(qoi_data)[12:12 + payload_len]
    out = bytearray(width * height * 4)
    index = bytearray(64 * 4)
    r, g, b, a = 0, 0, 0, 255
    pos = 0
    run = 0
    for pixel in range(width * height):
        if run:
            run -= 1
        else:
            if pos >= len(src):
                raise ValueError("QOI stream ended before all pixels were decoded")
            b1 = src[pos]
            pos += 1
            if (b1 & 0xC0) == 0x00:
                ip = (b1 & 0x3F) * 4
                r, g, b, a = index[ip:ip + 4]
            elif (b1 & 0xE0) == 0x40:
                run = b1 & 0x1F
            elif (b1 & 0xE0) == 0x60:
                if pos >= len(src): raise ValueError("Truncated QOI run")
                run = (((b1 & 0x1F) << 8) | src[pos]) + 32
                pos += 1
            elif (b1 & 0xC0) == 0x80:
                # GameMaker's compact diff uses signed 2-bit deltas (two's complement).
                def signed2(value):
                    return value if value < 2 else value - 4
                r = (r + signed2((b1 >> 4) & 3)) & 255
                g = (g + signed2((b1 >> 2) & 3)) & 255
                b = (b + signed2(b1 & 3)) & 255
            elif (b1 & 0xE0) == 0xC0:
                if pos >= len(src): raise ValueError("Truncated QOI diff16")
                b2 = src[pos]; pos += 1
                merged = (b1 << 8) | b2
                def signed(value, bits):
                    sign = 1 << (bits - 1)
                    return (value ^ sign) - sign
                r = (r + signed((merged >> 8) & 0x1F, 5)) & 255
                g = (g + signed((merged >> 4) & 0x0F, 4)) & 255
                b = (b + signed(merged & 0x0F, 4)) & 255
            elif (b1 & 0xF0) == 0xE0:
                if pos + 2 > len(src): raise ValueError("Truncated QOI diff24")
                b2, b3 = src[pos], src[pos + 1]; pos += 2
                merged = (b1 << 16) | (b2 << 8) | b3
                def signed(value, bits):
                    sign = 1 << (bits - 1)
                    return (value ^ sign) - sign
                dr = signed((merged >> 15) & 0x1F, 5)
                dg = signed((merged >> 10) & 0x1F, 5)
                db = signed((merged >> 5) & 0x1F, 5)
                da = signed(merged & 0x1F, 5)
                r = (r + dr) & 255
                g = (g + dg) & 255
                b = (b + db) & 255
                a = (a + da) & 255
            elif (b1 & 0xF0) == 0xF0:
                if b1 & 8:
                    if pos >= len(src): raise ValueError("Truncated QOI color")
                    r = src[pos]; pos += 1
                if b1 & 4:
                    if pos >= len(src): raise ValueError("Truncated QOI color")
                    g = src[pos]; pos += 1
                if b1 & 2:
                    if pos >= len(src): raise ValueError("Truncated QOI color")
                    b = src[pos]; pos += 1
                if b1 & 1:
                    if pos >= len(src): raise ValueError("Truncated QOI color")
                    a = src[pos]; pos += 1
            ip = ((r ^ g ^ b ^ a) & 63) * 4
            index[ip:ip + 4] = bytes((r, g, b, a))
        out[pixel * 4:pixel * 4 + 4] = bytes((b, g, r, a))
    return width, height, bytes(out)


def decode_texture_blob(blob, gm2022_5=True):
    """Decode PNG, GameMaker QOI, and BZip2+QOI TXTR blobs."""
    if blob.startswith(bytes((137, 80, 78, 71, 13, 10, 26, 10))):
        # PNG chunk walking bounds the image; Qt handles pixel decoding.
        pos = 8
        while pos + 12 <= len(blob):
            n = struct.unpack_from(">I", blob, pos)[0]
            if n > len(blob) - pos - 12:
                raise ValueError("PNG chunk extends past TXTR block")
            kind = blob[pos + 4:pos + 8]
            pos += n + 12
            if kind == b"IEND":
                return ("PNG", 0, 0, None, blob[:pos])
        raise ValueError("PNG IEND not found inside TXTR block")
    if blob.startswith(b"fioq"):
        w, h, bgra = decode_gm_qoi(blob)
        return ("QOI", w, h, bgra, None)
    if blob.startswith(b"2zoq"):
        if len(blob) < 12:
            raise ValueError("Truncated BZip2+QOI header")
        w, h = struct.unpack_from("<HH", blob, 4)
        if w <= 0 or h <= 0 or w * h > 64_000_000:
            raise ValueError(f"Unsafe BZip2+QOI dimensions {w}x{h}")
        # 2022.5+ stores the expected decompressed QOI size in the 12-byte header.
        expected_size = _safe_u32(blob, 8) if gm2022_5 else 0
        max_output = expected_size or (12 + (w * h * 5))
        if max_output < 12 or max_output > 12 + (w * h * 5):
            raise ValueError("Unsafe BZip2+QOI decompressed-size field")
        decompressor = bz2.BZ2Decompressor()
        compressed = blob[12:] if gm2022_5 else blob[8:]
        payload = decompressor.decompress(compressed, max_length=max_output + 1)
        if len(payload) > max_output:
            raise ValueError("BZip2+QOI payload exceeds its dimension-based size limit")
        while not decompressor.eof and not decompressor.needs_input:
            extra = decompressor.decompress(b"", max_length=max_output + 1 - len(payload))
            payload += extra
            if len(payload) > max_output:
                raise ValueError("BZip2+QOI payload exceeds its dimension-based size limit")
            if not extra and not decompressor.eof:
                break
        if not decompressor.eof:
            raise ValueError("BZip2+QOI stream is truncated or exceeds its output limit")
        if expected_size and len(payload) != expected_size:
            raise ValueError("BZip2+QOI decompressed length does not match its header")
        if payload[:4] != b"fioq":
            raise ValueError("BZip2 payload is not GameMaker QOI")
        qw, qh, bgra = decode_gm_qoi(payload)
        if (qw, qh) != (w, h):
            raise ValueError("QOI dimensions disagree with BZip2 header")
        return ("BZ2+QOI", w, h, bgra, None)
    if blob.startswith(b"DDS "):
        return ("DDS", 0, 0, None, blob)
    raise ValueError(f"Unsupported TXTR image magic: {blob[:4]!r}")


def parse_texture_pages(data, txtr_chunk, version):
    """Parse TXTR metadata only; pixel decoding is deferred until a page is previewed/exported."""
    pages, warnings = [], []
    start, size = txtr_chunk
    if size < 4:
        return pages, ["TXTR chunk is too small."]
    try:
        count = _safe_u32(data, start)
        if count > MAX_POINTERS or start + 4 + count * 4 > start + size:
            return pages, ["TXTR pointer table is invalid."]
        entries = [_safe_u32(data, start + 4 + i * 4) for i in range(count)]
        for index, entry in enumerate(entries):
            try:
                if version.gm2022_9:
                    if entry + 28 > len(data): raise ValueError("texture record is truncated")
                    block_size = _safe_u32(data, entry + 8)
                    width = _safe_i32(data, entry + 12)
                    height = _safe_i32(data, entry + 16)
                    blob_ptr = _safe_u32(data, entry + 24)
                elif version.gm2022_3:
                    if entry + 16 > len(data): raise ValueError("texture record is truncated")
                    block_size = _safe_u32(data, entry + 8)
                    width = height = 0
                    blob_ptr = _safe_u32(data, entry + 12)
                else:
                    if entry + 12 > len(data): raise ValueError("texture record is truncated")
                    block_size = 0
                    width = height = 0
                    blob_ptr = _safe_u32(data, entry + 8)
                if not blob_ptr:
                    pages.append(TexturePage(index, width, height, "external", 0, block_size,
                                             warning="External texture page; not embedded in TXTR."))
                    continue
                if blob_ptr >= len(data):
                    raise ValueError("texture blob pointer is outside the file")
                if not block_size:
                    candidates = []
                    for other in entries:
                        field = 24 if version.gm2022_9 else 12 if version.gm2022_3 else 8
                        if other + field + 4 > len(data):
                            continue
                        candidate = _safe_u32(data, other + field)
                        if candidate > blob_ptr and candidate < len(data):
                            candidates.append(candidate)
                    bound = min(candidates) if candidates else len(data)
                    block_size = bound - blob_ptr
                if block_size <= 0 or blob_ptr + block_size > len(data):
                    raise ValueError("texture block bounds are invalid")
                magic = bytes(data[blob_ptr:blob_ptr + 4])
                blob = bytes(data[blob_ptr:blob_ptr + min(block_size, 32)])
                fmt = "unsupported"
                if magic == b"2zoq":
                    fmt = "BZ2+QOI"
                    if len(blob) >= 8:
                        width, height = struct.unpack_from("<HH", blob, 4)
                elif magic == b"fioq":
                    fmt = "QOI"
                    if len(blob) >= 8:
                        width, height = struct.unpack_from("<HH", blob, 4)
                elif magic == bytes((137, 80, 78, 71)):
                    fmt = "PNG"
                    if blob_ptr + 24 <= len(data):
                        width, height = struct.unpack_from(">II", data, blob_ptr + 16)
                elif magic == b"DDS ":
                    fmt = "DDS"
                    if blob_ptr + 20 <= len(data):
                        height, width = struct.unpack_from("<II", data, blob_ptr + 12)
                pages.append(TexturePage(index, width, height, fmt, blob_ptr, block_size))
            except Exception as exc:
                warnings.append(f"TXTR page {index}: {exc}")
                pages.append(TexturePage(index, 0, 0, "unsupported", 0, 0, warning=str(exc)))
    except (ValueError, struct.error) as exc:
        warnings.append(f"TXTR parse failed: {exc}")
    return pages, warnings


def parse_sprite_resources(data, sprt_chunk, tpag_items):
    """Parse SPRT metadata and frame-to-TPAG pointers for normal GameMaker sprites."""
    sprites, warnings = [], []
    start, size = sprt_chunk
    try:
        count = _safe_u32(data, start)
        if count > MAX_POINTERS or start + 4 + count * 4 > start + size:
            return sprites, ["SPRT pointer table is invalid."]
        tpag_by_offset = {item.file_offset: item for item in tpag_items}
        for index in range(count):
            ptr = _safe_u32(data, start + 4 + index * 4)
            try:
                if ptr + 60 > len(data): raise ValueError("sprite header is truncated")
                name = _read_gm_string(data, _safe_u32(data, ptr))
                width, height = struct.unpack_from("<II", data, ptr + 4)
                origin_x, origin_y = struct.unpack_from("<ii", data, ptr + 48)
                marker = _safe_i32(data, ptr + 56)
                special = marker == -1
                cursor = ptr + (60 if special else 56)
                sprite_version = 0
                sprite_type = 0
                if special:
                    sprite_version = _safe_u32(data, cursor); cursor += 4
                    sprite_type = _safe_u32(data, cursor); cursor += 4
                    # GMS2 sprites carry playback speed and speed type.
                    cursor += 8
                    if sprite_version >= 2:
                        cursor += 4
                    if sprite_version >= 3:
                        cursor += 4
                if special and sprite_type not in (0, 3):
                    # SWF/Spine formats are not standard frame lists; keep metadata and explain.
                    sprites.append(SpriteResource(index, name or f"<sprite_{index}>", width, height, origin_x, origin_y, special, sprite_version, sprite_type, [], [f"Special sprite type {sprite_type} is not a standard frame list."]))
                    continue
                if special and sprite_type == 3:
                    cursor += 4  # VectorVersion precedes its texture list.
                frame_count = _safe_u32(data, cursor)
                if frame_count > 100_000 or cursor + 4 + frame_count * 4 > len(data):
                    raise ValueError("sprite frame pointer list is invalid")
                cursor += 4
                frames = []
                for frame_index in range(frame_count):
                    # SPRT's simple frame list stores direct pointers to TPAG records.
                    tpag_ptr = _safe_u32(data, cursor + frame_index * 4)
                    if not tpag_ptr or tpag_ptr + 22 > len(data):
                        continue
                    item = tpag_by_offset.get(tpag_ptr)
                    if item is None:
                        continue
                    frames.append(SpriteFrame(
                        frame_index, item.index, item.texture_page_id,
                        item.source_x, item.source_y, item.source_width, item.source_height,
                        item.target_x, item.target_y, item.target_width, item.target_height,
                        item.bounding_width, item.bounding_height
                    ))
                sprites.append(SpriteResource(index, name or f"<sprite_{index}>", width, height, origin_x, origin_y, special, sprite_version, sprite_type, frames))
            except Exception as exc:
                warnings.append(f"SPRT sprite {index}: {exc}")
                sprites.append(SpriteResource(index, f"<sprite_{index}>", 0, 0, 0, 0, warnings=[str(exc)]))
    except (ValueError, struct.error) as exc:
        warnings.append(f"SPRT parse failed: {exc}")
    return sprites, warnings


def parse_object_resources(data, objt_chunk, sprite_resources):
    """Resolve each OBJT resource's sprite ID to the corresponding SPRT resource."""
    objects, warnings = [], []
    start, size = objt_chunk
    try:
        count = _safe_u32(data, start)
        if count > MAX_POINTERS or start + 4 + count * 4 > start + size:
            return objects, ["OBJT pointer table is invalid."]
        sprite_names = [s.name for s in sprite_resources]
        for index in range(count):
            ptr = _safe_u32(data, start + 4 + index * 4)
            try:
                if ptr + 8 > len(data): raise ValueError("object header is truncated")
                name = _read_gm_string(data, _safe_u32(data, ptr))
                sprite_id = _safe_i32(data, ptr + 4)
                sprite_name = sprite_names[sprite_id] if 0 <= sprite_id < len(sprite_names) else ""
                objects.append(ObjectResource(index, name or f"<object_{index}>", sprite_id, sprite_name))
            except Exception as exc:
                warnings.append(f"OBJT object {index}: {exc}")
                objects.append(ObjectResource(index, f"<object_{index}>", -1, ""))
    except (ValueError, struct.error) as exc:
        warnings.append(f"OBJT parse failed: {exc}")
    return objects, warnings


def parse_room_layers(data, room_chunk, object_resources, version):
    """Parse GMS2 room records, their GameObjects and layer-owned instance ID lists."""
    rooms, warnings = [], []
    start, size = room_chunk
    try:
        count = _safe_u32(data, start)
        if count > MAX_POINTERS or start + 4 + count * 4 > start + size:
            return rooms, ["ROOM pointer table is invalid."]
        object_names = [o.name for o in object_resources]
        if not version.gms2:
            for room_index in range(count):
                room_ptr = _safe_u32(data, start + 4 + room_index * 4)
                try:
                    name = _read_gm_string(data, _safe_u32(data, room_ptr)) or f"room_{room_index}"
                    width, height = struct.unpack_from("<II", data, room_ptr + 8)
                    rooms.append(ParsedRoom(room_index, name, room_ptr, width, height, [], [],
                                            ["GMS1 room instance layout is not decoded by this GMS2 layer parser."]))
                except Exception as exc:
                    warnings.append(f"ROOM room {room_index}: {exc}")
            return rooms, warnings
        for room_index in range(count):
            room_ptr = _safe_u32(data, start + 4 + room_index * 4)
            room_warnings = []
            try:
                if room_ptr + (96 if version.gm2024_13 else 92) > len(data): raise ValueError("room header is truncated")
                name = _read_gm_string(data, _safe_u32(data, room_ptr)) or f"room_{room_index}"
                width, height = struct.unpack_from("<II", data, room_ptr + 8)
                if not (1 <= width <= 100_000 and 1 <= height <= 100_000):
                    raise ValueError("room dimensions are outside safe bounds")
                flags = _safe_u32(data, room_ptr + 30)
                # UMT's room serializer places the four legacy list pointers after a 40-byte fixed header.
                game_objects_ptr = _safe_u32(data, room_ptr + 48)
                # The world/physics block is 32 bytes including alignment before GMS2 layer pointers.
                layers_ptr = _safe_u32(data, room_ptr + (92 if version.gm2024_13 else 88)) if version.gms2 else 0
                game_object_ptrs = _pointer_list(data, game_objects_ptr)
                instances_by_id = {}
                instances = []
                for inst_ptr in game_object_ptrs:
                    try:
                        if inst_ptr + 36 > len(data): continue
                        x, y = struct.unpack_from("<ii", data, inst_ptr)
                        object_id = _safe_i32(data, inst_ptr + 8)
                        instance_id = _safe_u32(data, inst_ptr + 12)
                        creation_code = _safe_i32(data, inst_ptr + 16)
                        scale_x, scale_y = struct.unpack_from("<ff", data, inst_ptr + 20)
                        cursor = inst_ptr + 28
                        image_speed, image_index = 0.0, 0
                        if version.gms2_2_2_302:
                            # The ImageSpeed/ImageIndex pair appeared in 2.2.2.302;
                            # for newer runtimes the fields are present.
                            image_speed = _safe_f32(data, cursor); image_index = _safe_i32(data, cursor + 4); cursor += 8
                        color = _safe_u32(data, cursor); rotation = _safe_f32(data, cursor + 4); cursor += 8
                        pre_create = _safe_i32(data, cursor) if version.bytecode >= 16 and cursor + 4 <= len(data) else -1
                        object_name = object_names[object_id] if 0 <= object_id < len(object_names) else f"obj_{object_id}"
                        sprite_name = object_resources[object_id].sprite_name if 0 <= object_id < len(object_resources) else ""
                        item = {"id": instance_id, "data_offset": inst_ptr,
                                "object_index": object_id, "object_name": object_name,
                                "sprite_name": sprite_name, "x": x, "y": y, "scale_x": scale_x,
                                "scale_y": scale_y, "image_index": image_index, "rotation": rotation,
                                "color": color, "creation_code": creation_code, "pre_create_code": pre_create}
                        instances.append(item)
                        instances_by_id[instance_id] = item
                    except (ValueError, struct.error) as exc:
                        room_warnings.append(f"Room instance at 0x{inst_ptr:X}: {exc}")
                layers = []
                layer_ptrs = _pointer_list(data, layers_ptr) if layers_ptr else []
                for layer_ptr in layer_ptrs:
                    try:
                        if layer_ptr + 36 > len(data): continue
                        layer_name = _read_gm_string(data, _safe_u32(data, layer_ptr)) or "<unnamed layer>"
                        layer_id = _safe_u32(data, layer_ptr + 4)
                        layer_type = _safe_u32(data, layer_ptr + 8)
                        depth = _safe_i32(data, layer_ptr + 12)
                        # Four floats plus the four-byte IsVisible field make a 36-byte base header.
                        cursor = layer_ptr + 36
                        if version.gm2022_1:
                            cursor += 4  # EffectEnabled is serialized as a 32-bit bool.
                            cursor += 4  # EffectType string pointer.
                            effect_count = _safe_u32(data, cursor)
                            if effect_count > 4096 or cursor + 4 + effect_count * 12 > len(data):
                                raise ValueError("layer effect-property list is invalid")
                            cursor += 4 + effect_count * 12
                        layer = RoomLayer(layer_name, layer_id, layer_type, depth)
                        if layer_type == 2:
                            instance_count = _safe_u32(data, cursor)
                            if instance_count > 1_000_000 or cursor + 4 + instance_count * 4 > len(data):
                                raise ValueError("layer instance-ID array is invalid")
                            layer.instance_ids = [_safe_u32(data, cursor + 4 + k * 4) for k in range(instance_count)]
                        layers.append(layer)
                    except Exception as exc:
                        room_warnings.append(f"Room layer at 0x{layer_ptr:X}: {exc}")
                # Prefer the layer ID lists as the canonical room ordering, but preserve all instances.
                if layers:
                    seen = set()
                    ordered = []
                    for layer in layers:
                        for instance_id in layer.instance_ids:
                            if instance_id in seen:
                                continue
                            if instance_id in instances_by_id:
                                ordered.append(instances_by_id[instance_id])
                            else:
                                # UMT preserves unresolved layer IDs as explicit nonexistent instances.
                                ordered.append({
                                    "id": instance_id, "object_index": -1,
                                    "object_name": f"<missing instance {instance_id}>",
                                    "sprite_name": "", "x": 0, "y": 0,
                                    "scale_x": 1.0, "scale_y": 1.0,
                                    "image_index": 0, "rotation": 0.0,
                                    "color": 0xFFFFFFFF, "nonexistent": True
                                })
                            seen.add(instance_id)
                    ordered.extend(item for item in instances if item["id"] not in seen)
                    instances = ordered
                rooms.append(ParsedRoom(room_index, name, room_ptr, width, height, instances, layers, room_warnings))
            except Exception as exc:
                warnings.append(f"ROOM room {room_index}: {exc}")
        return rooms, warnings
    except (ValueError, struct.error) as exc:
        return rooms, [f"ROOM parse failed: {exc}"]


def disassemble_gml_bytecode(payload, bytecode_version):
    """Decode instruction boundaries and operands for GameMaker bytecode 15-17.

    This is a version-aware VM disassembly, not a source-level GML decompiler.
    """
    if bytecode_version not in (15, 16, 17):
        return (f"Unsupported/legacy bytecode version {bytecode_version}; raw payload follows.\\n"
                + inspect_compiled_payload(payload))
    names = {
        0x07:"conv",0x08:"mul",0x09:"div",0x0A:"rem",0x0B:"mod",0x0C:"add",0x0D:"sub",
        0x0E:"and",0x0F:"or",0x10:"xor",0x11:"neg",0x12:"not",0x13:"shl",0x14:"shr",
        0x15:"cmp",0x45:"pop",0x86:"dup",0x9C:"ret",0x9D:"exit",0x9E:"popz",
        0xB6:"b",0xB7:"bt",0xB8:"bf",0xBA:"pushenv",0xBB:"popenv",
        0xC0:"push",0xC1:"pushloc",0xC2:"pushglb",0xC3:"pushbltn",0x84:"pushi",
        0xD9:"call",0x99:"callv",0xFF:"break"
    }
    types = {0:"double",1:"float",2:"int32",3:"int64",4:"bool",5:"variable",6:"string",
             7:"instance",8:"delete",9:"undefined",10:"uint",15:"int16"}
    old_map = {0x03:0x07,0x04:0x08,0x05:0x09,0x06:0x0A,0x07:0x0B,0x08:0x0C,
               0x09:0x0D,0x0A:0x0E,0x0B:0x0F,0x0C:0x10,0x0D:0x11,0x0E:0x12,
               0x0F:0x13,0x10:0x14,0x11:0x15,0x12:0x15,0x13:0x15,0x14:0x15,
               0x16:0x15,0x41:0x45,0x82:0x86,0xB7:0xB6,0xB8:0xB7,0xB9:0xB8,
               0xBB:0xBA,0x9D:0x9C,0x9E:0x9D,0x9F:0x9E,0xBC:0xBB,0xDA:0xD9}
    lines = [f"// GameMaker VM bytecode {bytecode_version} — instruction disassembly",
             "// Operands are decoded where their encoding is known; this is not reconstructed GML source.",
             f"// Payload: {len(payload):,} bytes", ""]
    pos = 0
    while pos + 4 <= len(payload):
        first = struct.unpack_from("<I", payload, pos)[0]
        raw_op = (first >> 24) & 255
        op = old_map.get(raw_op, raw_op) if bytecode_version <= 14 else raw_op
        name = names.get(op)
        if name is None:
            lines.append(f"{pos // 4:06X}  .word 0x{first:08X}  ; unknown opcode 0x{raw_op:02X}; stopped")
            break
        type_byte = (first >> 16) & 255
        type_name = types.get(type_byte & 15, f"type_{type_byte:02X}")
        consumed = 4
        operand = ""
        if op in (0x07,0x08,0x09,0x0A,0x0B,0x0C,0x0D,0x0E,0x0F,0x10,0x11,0x12,0x13,0x14,0x15):
            t1 = types.get((first >> 16) & 15, "unknown")
            t2 = types.get((first >> 20) & 15, "unknown")
            operand = f".{t1}" + (f".{t2}" if op not in (0x11,0x12) else "")
            if op == 0x15:
                operand += f" cmp={((first >> 8) & 255)}"
        elif op in (0xB6,0xB7,0xB8,0xBA,0xBB):
            jump = first & 0xFFFFFF
            if jump & 0x800000: jump -= 0x1000000
            operand = f" -> word {(pos // 4) + jump:+d}"
            if (first & 0xFFFFFF) == 0xF00000: operand = " <drop>"
        elif op in (0xC0,0xC1,0xC2,0xC3,0x84):
            if op == 0x84:
                operand = f" {struct.unpack_from('<h', payload, pos)[0] & 0xFFFF}"
            elif type_byte == 15:
                operand = f".int16 {struct.unpack_from('<h', payload, pos)[0]}"
            elif type_byte == 0:
                if pos + 12 > len(payload): operand = " <truncated double>"
                else: operand = f".double {struct.unpack_from('<d', payload, pos + 4)[0]!r}"; consumed = 12
            elif type_byte == 3:
                if pos + 12 > len(payload): operand = " <truncated int64>"
                else: operand = f".int64 {struct.unpack_from('<q', payload, pos + 4)[0]}"; consumed = 12
            elif type_byte in (2,5,6,10,1):
                if pos + 8 > len(payload): operand = " <truncated operand>"
                else:
                    value = _safe_u32(payload, pos + 4)
                    operand = f".{types.get(type_byte, 'unknown')} 0x{value:08X}"
                    consumed = 8
            else:
                operand = f".{types.get(type_byte, 'unknown')}"
        elif op == 0x45:
            t1 = (first >> 16) & 15
            operand = f".{types.get(t1, 'unknown')}"
            if t1 != 15:
                if pos + 8 > len(payload): operand += " <truncated variable ref>"
                else: operand += f" ref=0x{_safe_u32(payload, pos + 4):08X}"; consumed = 8
        elif op == 0xD9:
            if pos + 8 > len(payload): operand = " <truncated call target>"
            else: operand = f".{type_name} target=0x{_safe_u32(payload, pos + 4):08X} argc={first & 0xFFFF}"; consumed = 8
        elif op == 0xFF:
            ext = struct.unpack_from("<h", payload, pos)[0]
            operand = f".{type_name} extended={ext}"
            if type_byte == 2:
                if pos + 8 > len(payload): operand += " <truncated int32>"
                else: operand += f" arg={_safe_i32(payload, pos + 4)}"; consumed = 8
        elif op == 0x86:
            operand = f".{type_name} extra={(first & 255)}"
        elif op == 0x99:
            operand = f".{type_name} extra={(first & 255)}"
        elif op in (0x9C,0x9D,0x9E):
            operand = f".{type_name}"
        lines.append(f"{pos // 4:06X}  {name}{operand}  ; {payload[pos:pos + consumed].hex(' ').upper()}")
        pos += consumed
    if pos < len(payload):
        lines.append(f"\\n// {len(payload) - pos} trailing byte(s) not decoded at offset 0x{pos:X}")
    return "\\n".join(lines)


def write_room_instance_positions(source_path: Path, output_path: Path,
                                  instances: list[tuple[int, int, int]],
                                  expected_offsets: set[int]) -> int:
    """Copy a data.win and patch X/Y for every original parsed GMS2 room instance.

    Each tuple is (absolute instance-record offset, x, y). This intentionally
    refuses additions/deletions and duplicate/unknown offsets: changing pointer
    tables or variable-length room records requires a version-specific serializer.
    """
    import shutil
    import tempfile

    source_path = Path(source_path)
    output_path = Path(output_path)
    if not source_path.is_file():
        raise FileNotFoundError(source_path)
    if source_path.resolve() == output_path.resolve():
        raise ValueError("Save As must not overwrite the source data.win.")
    offsets = [item[0] for item in instances]
    if len(offsets) != len(set(offsets)):
        raise ValueError("Duplicate room-instance record offsets were found.")
    if set(offsets) != set(expected_offsets):
        raise ValueError(
            "This safe save mode only supports moving existing room instances. "
            "Adding or deleting instances requires rebuilding room pointer and layer arrays."
        )
    for offset, x, y in instances:
        if offset < 0 or offset > 0xFFFFFFFF - 8:
            raise ValueError(f"Invalid room-instance offset: {offset}")
        if not (-0x80000000 <= x <= 0x7FFFFFFF and -0x80000000 <= y <= 0x7FFFFFFF):
            raise ValueError("Room instance coordinates exceed signed 32-bit limits.")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{output_path.name}.", suffix=".tmp", dir=str(output_path.parent)
    )
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        shutil.copyfile(source_path, temporary)
        size = temporary.stat().st_size
        with temporary.open("r+b") as handle:
            if handle.read(4) != b"FORM":
                raise ValueError("Source is not a GameMaker FORM data.win.")
            for offset, x, y in instances:
                if offset + 8 > size:
                    raise ValueError(f"Room instance at 0x{offset:X} extends past EOF.")
                handle.seek(offset)
                handle.write(struct.pack("<ii", x, y))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, output_path)
        return len(instances)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
