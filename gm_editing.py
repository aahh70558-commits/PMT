"""Safe, profile-driven editing helpers for Pizza Tower/GameMaker resources.

These functions deliberately require offsets and record encodings from PMT's
version-aware parsers. They do not guess binary layouts. The helpers are useful
building blocks; a format is only fully supported when its caller supplies a
verified layout profile and validates the result in the target game.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import struct
import tempfile
from typing import Iterable


class EditError(ValueError):
    """An edit cannot be applied safely."""


@dataclass(frozen=True)
class BankChunk:
    tag: str
    header_offset: int
    payload_offset: int
    size: int


@dataclass(frozen=True)
class RoomInstanceRecord:
    instance_id: int
    object_index: int
    x: int
    y: int
    record_offset: int | None = None
    creation_code: int = -1
    scale_x: float = 1.0
    scale_y: float = 1.0
    image_speed: float = 0.0
    image_index: int = 0
    color: int = 0xFFFFFFFF
    rotation: float = 0.0
    pre_create_code: int = -1


def parse_fmod_chunks(data: bytes, *, max_chunks: int = 4096) -> list[BankChunk]:
    """Parse bounded top-level FMOD bank chunks (tag + little-endian size)."""
    if len(data) < 8 or len(data) > 512 * 1024 * 1024:
        raise EditError("Bank size is outside PMT's safe limits.")
    chunks = []
    pos = 0
    while pos + 8 <= len(data) and len(chunks) < max_chunks:
        raw_tag = data[pos:pos + 4]
        if not all(32 <= byte <= 126 for byte in raw_tag):
            break
        size = struct.unpack_from("<I", data, pos + 4)[0]
        end = pos + 8 + size
        if end > len(data):
            raise EditError(f"FMOD chunk {raw_tag!r} extends beyond the bank.")
        chunks.append(BankChunk(raw_tag.decode("ascii"), pos, pos + 8, size))
        pos = end
    if not chunks or chunks[0].tag != "BKHD":
        raise EditError("No valid FMOD BKHD header was found.")
    return chunks


def extract_fmod_chunks(bank_path: Path, output_dir: Path) -> list[Path]:
    """Export bank chunks verbatim for inspection/backup; not decoded audio stems."""
    bank_path, output_dir = Path(bank_path), Path(output_dir)
    data = bank_path.read_bytes()
    chunks = parse_fmod_chunks(data)
    output_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for index, chunk in enumerate(chunks):
        target = output_dir / f"{index:03d}_{chunk.tag}.bin"
        target.write_bytes(data[chunk.payload_offset:chunk.payload_offset + chunk.size])
        written.append(target)
    return written


def replace_fmod_chunk_same_size(bank: bytes, tag: str, replacement: bytes,
                                 occurrence: int = 0) -> bytes:
    """Replace a top-level bank chunk payload without changing any offsets.

    Size-changing audio replacement is intentionally rejected until PMT has a
    version-aware FMOD event/sample relocation and bank rebuild implementation.
    """
    chunks = parse_fmod_chunks(bank)
    matches = [chunk for chunk in chunks if chunk.tag == tag]
    if occurrence < 0 or occurrence >= len(matches):
        raise EditError(f"FMOD chunk {tag!r} occurrence {occurrence} was not found.")
    chunk = matches[occurrence]
    if len(replacement) != chunk.size:
        raise EditError("FMOD chunk replacement must be exactly the original size; "
                        "size-changing sample replacement is not supported yet.")
    result = bytearray(bank)
    result[chunk.payload_offset:chunk.payload_offset + chunk.size] = replacement
    return bytes(result)


def replace_txtr_blob(data: bytes, *, pointer_offset: int, size_offset: int,
                      blob: bytes, alignment: int = 4) -> bytes:
    """Append a replacement TXTR blob and patch its absolute pointer/size fields.

    The caller must pass offsets for a verified TXTR record layout. Appending
    avoids invalidating existing file offsets. FORM size is updated when present.
    """
    if alignment <= 0 or alignment & (alignment - 1):
        raise EditError("Alignment must be a positive power of two.")
    if min(pointer_offset, size_offset) < 0 or max(pointer_offset, size_offset) + 4 > len(data):
        raise EditError("TXTR pointer/size field is outside the file.")
    new_offset = (len(data) + alignment - 1) & ~(alignment - 1)
    result = bytearray(data)
    result.extend(bytes(new_offset - len(result)))
    result.extend(blob)
    struct.pack_into("<I", result, pointer_offset, new_offset)\n    struct.pack_into("<I", result, size_offset, len(blob))
    if result[:4] == b"FORM":
        struct.pack_into("<I", result, 4, len(result) - 8)
    return bytes(result)


def patch_sprite_metadata(data: bytes, *, sprite_offset: int, width: int | None = None,
                          height: int | None = None, origin_x: int | None = None,
                          origin_y: int | None = None) -> bytes:
    """Patch fixed-width SPRT dimensions/origin for a parsed normal sprite."""
    if sprite_offset < 0 or sprite_offset + 56 > len(data):
        raise EditError("SPRT record is outside the file.")
    result = bytearray(data)
    for value, offset, fmt, label in (
        (width, sprite_offset + 4, "<I", "width"),
        (height, sprite_offset + 8, "<I", "height"),
        (origin_x, sprite_offset + 48, "<i", "origin_x"),
        (origin_y, sprite_offset + 52, "<i", "origin_y"),
    ):
        if value is not None:
            try:
                struct.pack_into(fmt, result, offset, value)
            except struct.error as exc:
                raise EditError(f"Invalid sprite {label}: {value}") from exc
    return bytes(result)


def patch_tpag_rectangle(data: bytes, *, tpag_record_offset: int,
                         source_x: int, source_y: int, source_width: int,
                         source_height: int, target_x: int, target_y: int,
                         target_width: int, target_height: int,
                         bounding_width: int, bounding_height: int,
                         texture_page_id: int) -> bytes:
    """Patch one fixed 22-byte TPAG atlas record after validating all fields."""
    if tpag_record_offset < 0 or tpag_record_offset + 22 > len(data):
        raise EditError("TPAG record is outside the file.")
    values = (source_x, source_y, source_width, source_height, target_x, target_y,
              target_width, target_height, bounding_width, bounding_height)
    if any(not 0 <= value <= 0xFFFF for value in values):
        raise EditError("TPAG rectangle fields must fit unsigned 16-bit values.")
    if not -0x8000 <= texture_page_id <= 0x7FFF:
        raise EditError("TPAG texture page ID must fit a signed 16-bit value.")
    result = bytearray(data)
    struct.pack_into("<10Hh", result, tpag_record_offset, *values, texture_page_id)
    return bytes(result)


def encode_room_instance(record: RoomInstanceRecord, *, has_image_speed_index: bool,
                         has_pre_create_code: bool) -> bytes:
    """Encode the GMS2 instance record layout currently decoded by PMT."""
    if not 0 <= record.instance_id <= 0xFFFFFFFF:
        raise EditError("Instance ID must fit an unsigned 32-bit value.")
    if not 0 <= record.object_index <= 0x7FFFFFFF:
        raise EditError("Object index must be non-negative.")
    try:
        payload = bytearray(struct.pack(
            "<iiIiiff", record.x, record.y, record.object_index,
            record.instance_id, record.creation_code, record.scale_x, record.scale_y
        ))
        if has_image_speed_index:
            payload.extend(struct.pack("<fi", record.image_speed, record.image_index))
        payload.extend(struct.pack("<If", record.color, record.rotation))
        if has_pre_create_code:
            payload.extend(struct.pack("<i", record.pre_create_code))
    except struct.error as exc:
        raise EditError(f"Room instance contains an out-of-range value: {exc}") from exc
    return bytes(payload)


def _append_u32_array(result: bytearray, values: Iterable[int]) -> int:
    values = list(values)
    if len(values) > 1_000_000 or any(not 0 <= value <= 0xFFFFFFFF for value in values):
        raise EditError("Pointer/ID array contains an invalid value or too many entries.")
    offset = (len(result) + 3) & ~3
    result.extend(bytes(offset - len(result)))
    result.extend(struct.pack("<I", len(values)))
    if values:
        result.extend(struct.pack(f"<{len(values)}I", *values))
    return offset


def rebuild_room_instance_pointer_list(data: bytes, *, list_pointer_field: int,
                                       existing_instances: Iterable[RoomInstanceRecord],
                                       added_instances: Iterable[RoomInstanceRecord] = (),
                                       deleted_instance_ids: Iterable[int] = (),
                                       has_image_speed_index: bool = True,
                                       has_pre_create_code: bool = True) -> tuple[bytes, dict[int, int]]:
    """Append records and a replacement instance pointer array for one room.

    This updates the room's GameObjects-list pointer and FORM length. Layer ID
    arrays must be rebuilt by the caller using the returned ID/offset mapping;
    this function intentionally does not guess layer-record boundaries.
    """
    if list_pointer_field < 0 or list_pointer_field + 4 > len(data):
        raise EditError("Room GameObjects pointer field is outside the file.")
    deleted = set(deleted_instance_ids)
    existing = list(existing_instances)
    added = list(added_instances)
    ids = [item.instance_id for item in existing if item.instance_id not in deleted]
    ids.extend(item.instance_id for item in added)
    if len(ids) != len(set(ids)):
        raise EditError("Duplicate instance IDs would make the room ambiguous.")
    result = bytearray(data)
    new_offsets: dict[int, int] = {}
    for item in existing:
        if item.instance_id in deleted:
            continue
        if item.record_offset is None or item.record_offset < 0 or item.record_offset + 36 > len(result):
            raise EditError(f"Existing instance {item.instance_id} has no valid record offset.")
        # Existing records remain in place; callers may separately patch their fields.
        new_offsets[item.instance_id] = item.record_offset
    for item in added:
        encoded = encode_room_instance(
            item, has_image_speed_index=has_image_speed_index,
            has_pre_create_code=has_pre_create_code
        )
        offset = (len(result) + 3) & ~3
        result.extend(bytes(offset - len(result)))
        result.extend(encoded)
        new_offsets[item.instance_id] = offset
    pointer_list_offset = _append_u32_array(result, [new_offsets[item_id] for item_id in ids])
    struct.pack_into("<I", result, list_pointer_field, pointer_list_offset)
    if result[:4] == b"FORM":
        struct.pack_into("<I", result, 4, len(result) - 8)
    return bytes(result), new_offsets


def rebuild_layer_instance_id_list(data: bytes, *, count_offset: int,
                                   instance_ids: Iterable[int]) -> bytes:
    """Replace an inline layer ID array in place only when its encoded size is unchanged.

    Variable-size layer records require a complete version-specific layer encoder;
    this helper provides a safe fixed-size path and rejects growth/shrinkage.
    """
    ids = list(instance_ids)
    if count_offset < 0 or count_offset + 4 > len(data):
        raise EditError("Layer instance count field is outside the file.")
    old_count = struct.unpack_from("<I", data, count_offset)[0]
    if old_count != len(ids):
        raise EditError("Layer ID count changed. Variable-size layer serialization "
                        "requires a verified layer-record encoder.")
    if count_offset + 4 + old_count * 4 > len(data):
        raise EditError("Layer instance-ID array extends past EOF.")
    if any(not 0 <= value <= 0xFFFFFFFF for value in ids):
        raise EditError("Layer instance IDs must fit unsigned 32-bit values.")
    result = bytearray(data)
    if ids:
        struct.pack_into(f"<{len(ids)}I", result, count_offset + 4, *ids)
    return bytes(result)


def atomic_write(path: Path, payload: bytes) -> None:
    """Atomically write an edited binary to a new path (never overwrite input implicitly)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise
