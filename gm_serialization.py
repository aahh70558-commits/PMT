"""Experimental, layout-driven GameMaker chunk serializers.

These helpers deliberately do not guess Pizza Tower's version-specific layouts.
Callers must obtain offsets and record encodings from a verified parser/profile.
All offsets passed to this module are relative to the containing chunk payload.
"""
from __future__ import annotations

from dataclasses import dataclass
import struct
from typing import Iterable


class SerializationError(ValueError):
    """A binary edit cannot be applied without risking data corruption."""


@dataclass(frozen=True)
class ChunkEdit:
    payload: bytes
    old_size: int
    new_size: int
    # Bytes inserted (+) or removed (-) before each original payload offset.
    # This maps offsets in the original payload to their new positions.
    def relocate_offset(self, old_offset: int) -> int:
        if not 0 <= old_offset <= self.old_size:
            raise SerializationError("Offset is outside the original chunk")
        return old_offset if self.new_size == self.old_size else old_offset


def _u32(value: int) -> bytes:
    if not 0 <= value <= 0xFFFFFFFF:
        raise SerializationError(f"Value does not fit an unsigned 32-bit field: {value}")
    return struct.pack("<I", value)


def rebuild_pointer_table(
    payload: bytes,
    *,
    count_offset: int,
    entries_offset: int,
    pointers: Iterable[int],
    table_end: int | None = None,
) -> ChunkEdit:
    """Replace a count + u32 pointer array inside a chunk payload.

    The table is rebuilt in place conceptually: bytes following the old table are
    preserved and shifted as needed. The caller must relocate every other
    absolute/relative pointer affected by that shift before writing the chunk.
    """
    values = list(pointers)
    if count_offset < 0 or entries_offset < count_offset + 4:
        raise SerializationError("Invalid pointer-table offsets")
    if count_offset + 4 > len(payload) or entries_offset > len(payload):
        raise SerializationError("Pointer table begins outside the chunk")
    old_count = struct.unpack_from("<I", payload, count_offset)[0]
    old_end = entries_offset + old_count * 4
    if old_end > len(payload):
        raise SerializationError("Existing pointer table extends outside the chunk")
    if table_end is not None and table_end != old_end:
        raise SerializationError("Declared table_end does not match its encoded count")
    encoded = b"".join(_u32(value) for value in values)
    result = payload[:count_offset] + _u32(len(values))
    result += payload[count_offset + 4:entries_offset] + encoded
    result += payload[old_end:]
    return ChunkEdit(result, len(payload), len(result))


def replace_sized_blob(
    payload: bytes,
    *,
    pointer_offset: int,
    size_offset: int,
    blob_offset: int,
    blob: bytes,
    alignment: int = 4,
) -> ChunkEdit:
    """Replace a blob and update its pointer/size fields within one chunk.

    The replacement is appended to the chunk payload (with alignment); old blob
    bytes remain untouched so other references are not invalidated. The caller
    must update the enclosing chunk/FORM sizes and any outer pointers.
    """
    if alignment <= 0 or alignment & (alignment - 1):
        raise SerializationError("Alignment must be a positive power of two")
    if min(pointer_offset, size_offset, blob_offset) < 0:
        raise SerializationError("Offsets cannot be negative")
    if pointer_offset + 4 > len(payload) or size_offset + 4 > len(payload):
        raise SerializationError("Blob pointer/size field is outside the chunk")
    if blob_offset >= len(payload):
        raise SerializationError("Original blob offset is outside the chunk")
    new_blob_offset = (len(payload) + alignment - 1) & ~(alignment - 1)
    result = bytearray(payload)
    result.extend(b"\0" * (new_blob_offset - len(result)))
    result.extend(blob)
    struct.pack_into("<I", result, pointer_offset, new_blob_offset)
    struct.pack_into("<I", result, size_offset, len(blob))
    return ChunkEdit(bytes(result), len(payload), len(result))


def replace_record_pointer(
    payload: bytes, *, pointer_offset: int, record_offset: int
) -> bytes:
    """Update one u32 pointer field after a caller has rebuilt its target record."""
    if pointer_offset < 0 or pointer_offset + 4 > len(payload):
        raise SerializationError("Pointer field is outside the chunk")
    result = bytearray(payload)
    struct.pack_into("<I", result, pointer_offset, record_offset)
    return bytes(result)


def rebuild_form(chunks: Iterable[tuple[bytes, bytes]]) -> bytes:
    """Build a FORM container from (four-byte chunk ID, payload) pairs.

    This only rebuilds top-level framing. It does not repair pointers embedded
    in chunk payloads; callers must perform version-aware relocation first.
    """
    encoded = bytearray(b"FORM\0\0\0\0")
    for chunk_id, payload in chunks:
        if len(chunk_id) != 4:
            raise SerializationError("Chunk IDs must be exactly four bytes")
        if len(payload) > 0xFFFFFFFF:
            raise SerializationError("Chunk payload exceeds the GameMaker u32 size field")
        encoded.extend(chunk_id)
        encoded.extend(_u32(len(payload)))
        encoded.extend(payload)
    struct.pack_into("<I", encoded, 4, len(encoded) - 8)
    return bytes(encoded)


def serialize_room_instance_tables(
    room_payload: bytes,
    *,
    instance_pointer_count_offset: int,
    instance_pointer_entries_offset: int,
    instance_pointers: Iterable[int],
    layer_id_tables: Iterable[tuple[int, int, Iterable[int]]],
) -> ChunkEdit:
    """Rebuild the room's instance pointer table and each supplied layer ID table.

    Each layer tuple is (count_offset, entries_offset, instance_ids). Offsets
    refer to the progressively rebuilt room payload, so callers should apply
    tables in descending offset order when multiple tables can shift.
    """
    edit = rebuild_pointer_table(
        room_payload,
        count_offset=instance_pointer_count_offset,
        entries_offset=instance_pointer_entries_offset,
        pointers=instance_pointers,
    )
    current = edit.payload
    for count_offset, entries_offset, ids in sorted(
        layer_id_tables, key=lambda item: item[0], reverse=True
    ):
        current = rebuild_pointer_table(
            current, count_offset=count_offset, entries_offset=entries_offset,
            pointers=ids,
        ).payload
    return ChunkEdit(current, len(room_payload), len(current))


def serialize_texture_blob(
    txtr_payload: bytes, *, pointer_offset: int, size_offset: int,
    old_blob_offset: int, encoded_texture: bytes
) -> ChunkEdit:
    """TXTR blob replacement primitive; format-specific encoding happens upstream."""
    return replace_sized_blob(
        txtr_payload, pointer_offset=pointer_offset, size_offset=size_offset,
        blob_offset=old_blob_offset, blob=encoded_texture,
    )


def serialize_compiled_code(
    code_payload: bytes, *, pointer_offset: int, size_offset: int,
    old_code_offset: int, compiled_bytecode: bytes
) -> ChunkEdit:
    """CODE bytecode replacement primitive; VM compilation happens upstream."""
    return replace_sized_blob(
        code_payload, pointer_offset=pointer_offset, size_offset=size_offset,
        blob_offset=old_code_offset, blob=compiled_bytecode,
    )


def serialize_resource_record(
    resource_payload: bytes, *, pointer_offset: int, new_record_offset: int,
    encoded_record: bytes, alignment: int = 4
) -> ChunkEdit:
    """SPRT/OBJT record replacement primitive with an appended aligned record."""
    if alignment <= 0 or alignment & (alignment - 1):
        raise SerializationError("Alignment must be a positive power of two")
    if pointer_offset < 0 or pointer_offset + 4 > len(resource_payload):
        raise SerializationError("Resource pointer field is outside the chunk")
    new_offset = (len(resource_payload) + alignment - 1) & ~(alignment - 1)
    result = bytearray(resource_payload)
    result.extend(b"\0" * (new_offset - len(result)))
    result.extend(encoded_record)
    struct.pack_into("<I", result, pointer_offset, new_offset)
    return ChunkEdit(bytes(result), len(resource_payload), len(result))
