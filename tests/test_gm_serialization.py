import struct

import pytest

from gm_serialization import (
    SerializationError,
    rebuild_pointer_table,
    rebuild_form,
    serialize_compiled_code,
    serialize_resource_record,
    serialize_room_instance_tables,
    serialize_texture_blob,
)


def test_rebuild_pointer_table_grows_and_preserves_trailing_data():
    original = struct.pack("<IIIII", 1, 10, 0xAAAAAAAA, 0xBBBBBBBB, 0xCCCCCCCC)
    edit = rebuild_pointer_table(
        original, count_offset=0, entries_offset=4, pointers=[10, 20, 30]
    )
    assert struct.unpack_from("<I", edit.payload, 0)[0] == 3
    assert struct.unpack_from("<III", edit.payload, 4) == (10, 20, 30)
    assert edit.payload[-12:] == original[-12:]
    assert edit.new_size > edit.old_size


def test_rebuild_pointer_table_rejects_truncated_table():
    with pytest.raises(SerializationError):
        rebuild_pointer_table(b"\x02\x00\x00\x00\x01", count_offset=0,
                              entries_offset=4, pointers=[])


def test_texture_and_code_replacements_append_and_patch_metadata():
    payload = bytearray(32)
    struct.pack_into("<I", payload, 4, 12)
    struct.pack_into("<I", payload, 8, 4)
    texture = serialize_texture_blob(
        bytes(payload), pointer_offset=4, size_offset=8,
        old_blob_offset=12, encoded_texture=b"PNGDATA"
    )
    ptr, size = struct.unpack_from("<II", texture.payload, 4)
    assert ptr == 32
    assert size == 7
    assert texture.payload[ptr:ptr + size] == b"PNGDATA"

    code = serialize_compiled_code(
        bytes(payload), pointer_offset=4, size_offset=8,
        old_code_offset=12, compiled_bytecode=b"BYTECODE"
    )
    ptr, size = struct.unpack_from("<II", code.payload, 4)
    assert code.payload[ptr:ptr + size] == b"BYTECODE"


def test_room_instance_pointer_and_layer_id_tables():
    payload = bytearray(40)
    struct.pack_into("<I", payload, 0, 1)
    struct.pack_into("<I", payload, 4, 100)
    struct.pack_into("<I", payload, 20, 1)
    struct.pack_into("<I", payload, 24, 7)
    edit = serialize_room_instance_tables(
        bytes(payload),
        instance_pointer_count_offset=0,
        instance_pointer_entries_offset=4,
        instance_pointers=[100, 200],
        layer_id_tables=[(20, 24, [7, 8])],
    )
    assert struct.unpack_from("<III", edit.payload, 0) == (2, 100, 200)
    assert struct.unpack_from("<III", edit.payload, 20) == (2, 7, 8)


def test_sprite_object_record_appends_and_updates_pointer():
    payload = bytes(16)
    edit = serialize_resource_record(
        payload, pointer_offset=0, new_record_offset=0,
        encoded_record=b"record"
    )
    ptr = struct.unpack_from("<I", edit.payload, 0)[0]
    assert ptr == 16
    assert edit.payload[ptr:ptr + 6] == b"record"


def test_rebuild_form_updates_container_and_chunk_sizes():
    result = rebuild_form([(b"TEST", b"abc"), (b"DATA", b"1234")])
    assert result[:4] == b"FORM"
    assert struct.unpack_from("<I", result, 4)[0] == len(result) - 8
    assert result[8:12] == b"TEST"
    assert struct.unpack_from("<I", result, 12)[0] == 3
    assert result[19:23] == b"DATA"
