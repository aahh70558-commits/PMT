import struct

import pytest

from gm_editing import (
    BankChunk, EditError, RoomInstanceRecord, encode_room_instance,
    parse_fmod_chunks, replace_fmod_chunk_same_size, extract_fmod_chunks,
    patch_sprite_metadata, patch_tpag_rectangle, rebuild_layer_instance_id_list,
    rebuild_room_instance_pointer_list, replace_txtr_blob,
)


def test_parse_and_extract_fmod_chunks(tmp_path):
    bank = b"BKHD" + struct.pack("<I", 4) + b"head" + b"STID" + struct.pack("<I", 3) + b"abc"
    chunks = parse_fmod_chunks(bank)
    assert [(c.tag, c.size) for c in chunks] == [("BKHD", 4), ("STID", 3)]
    outputs = extract_fmod_chunks(_write(tmp_path / "test.bank", bank), tmp_path / "out")
    assert [p.read_bytes() for p in outputs] == [b"head", b"abc"]


def _write(path, data):
    path.write_bytes(data)
    return path


def test_bank_chunk_replace_requires_same_size():
    bank = b"BKHD" + struct.pack("<I", 4) + b"head" + b"DATA" + struct.pack("<I", 3) + b"abc"
    edited = replace_fmod_chunk_same_size(bank, "DATA", b"xyz")
    assert edited.endswith(b"xyz")
    with pytest.raises(EditError, match="exactly the original size"):
        replace_fmod_chunk_same_size(bank, "DATA", b"longer")


def test_sprite_and_tpag_fixed_width_edits():
    data = bytes(256)
    sprite = patch_sprite_metadata(data, sprite_offset=16, width=64, height=32,
                                   origin_x=5, origin_y=7)
    assert struct.unpack_from("<II", sprite, 20) == (64, 32)
    assert struct.unpack_from("<ii", sprite, 64) == (5, 7)
    tpag = patch_tpag_rectangle(
        data, tpag_record_offset=100, source_x=1, source_y=2,
        source_width=16, source_height=24, target_x=3, target_y=4,
        target_width=16, target_height=24, bounding_width=32,
        bounding_height=48, texture_page_id=6
    )
    assert struct.unpack_from("<10Hh", tpag, 100) == (1, 2, 16, 24, 3, 4, 16, 24, 32, 48, 6)


def test_txtr_blob_append_patches_absolute_pointer_and_form_size():
    data = bytearray(64)
    data[:4] = b"FORM"
    struct.pack_into("<I", data, 4, 56)
    edited = replace_txtr_blob(bytes(data), pointer_offset=20, size_offset=28, blob=b"PNGDATA")
    pointer = struct.unpack_from("<I", edited, 20)[0]\n    size = struct.unpack_from("<I", edited, 28)[0]
    assert pointer == 64
    assert size == 7
    assert edited[pointer:pointer + size] == b"PNGDATA"
    assert struct.unpack_from("<I", edited, 4)[0] == len(edited) - 8


def test_room_instance_record_and_pointer_list_add_delete():
    data = bytearray(128)
    data[:4] = b"FORM"
    struct.pack_into("<I", data, 4, 120)
    # One existing instance record at offset 64 and room list pointer field at 32.
    struct.pack_into("<iiIiiff", data, 64, 10, 20, 2, 1001, -1, 1.0, 1.0)
    struct.pack_into("<I", data, 32, 16)
    existing = RoomInstanceRecord(1001, 2, 10, 20, record_offset=64)
    added = RoomInstanceRecord(1002, 3, 200, 300)
    edited, offsets = rebuild_room_instance_pointer_list(
        bytes(data), list_pointer_field=32,
        existing_instances=[existing], added_instances=[added],
        has_image_speed_index=False, has_pre_create_code=False
    )
    list_ptr = struct.unpack_from("<I", edited, 32)[0]
    count = struct.unpack_from("<I", edited, list_ptr)[0]
    ptrs = struct.unpack_from("<2I", edited, list_ptr + 4)
    assert count == 2
    assert ptrs == (64, offsets[1002])
    assert struct.unpack_from("<ii", edited, offsets[1002]) == (200, 300)
    # Deleting the newly-added instance leaves only the original pointer.
    deleted, _ = rebuild_room_instance_pointer_list(
        edited, list_pointer_field=32,
        existing_instances=[
            RoomInstanceRecord(1001, 2, 10, 20, record_offset=64),
            RoomInstanceRecord(1002, 3, 200, 300, record_offset=offsets[1002]),
        ],
        deleted_instance_ids=[1002],
        has_image_speed_index=False, has_pre_create_code=False
    )
    new_list = struct.unpack_from("<I", deleted, 32)[0]
    assert struct.unpack_from("<II", deleted, new_list) == (1, 64)


def test_layer_id_array_fixed_count_update_and_reject_resize():
    data = bytearray(64)
    struct.pack_into("<I3I", data, 8, 2, 11, 12, 0)
    edited = rebuild_layer_instance_id_list(data, count_offset=8, instance_ids=[21, 22])
    assert struct.unpack_from("<3I", edited, 8) == (2, 21, 22)
    with pytest.raises(EditError, match="count changed"):
        rebuild_layer_instance_id_list(data, count_offset=8, instance_ids=[1, 2, 3])


def test_room_instance_encoding_has_version_gated_fields():
    record = RoomInstanceRecord(7, 4, 12, 34, image_speed=0.5, image_index=2)
    short = encode_room_instance(record, has_image_speed_index=False, has_pre_create_code=False)
    long = encode_room_instance(record, has_image_speed_index=True, has_pre_create_code=True)
    assert len(short) == 36
    assert len(long) == 48
