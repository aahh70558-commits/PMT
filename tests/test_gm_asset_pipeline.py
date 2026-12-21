import bz2
import struct
import unittest

from gm_asset_pipeline import (
    parse_tpag_items, decode_gm_qoi, disassemble_gml_bytecode, detect_game_maker_version,
    parse_sprite_resources, parse_texture_pages, parse_object_resources, parse_room_layers,
    TexturePageItem, SpriteResource, ObjectResource, GameMakerVersion, decode_texture_blob,
    find_bank_files, write_room_instance_positions
)


def make_tpag(records):
    """Build a minimal TPAG payload with absolute record pointers."""
    count = len(records)
    payload_offset = 64
    table_end = payload_offset + 4 + count * 4
    payload = bytearray(4 + count * 4 + 22 * count)
    struct.pack_into("<I", payload, 0, count)
    for index, fields in enumerate(records):
        ptr = table_end + index * 22
        struct.pack_into("<I", payload, 4 + index * 4, ptr)
        struct.pack_into("<11H", payload, ptr - payload_offset, *fields)
    data = bytearray(payload_offset) + payload
    return bytes(data), payload_offset, len(payload)


class BankDiscoveryTests(unittest.TestCase):
    def test_finds_banks_in_nested_sound_folders_and_deduplicates(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            game_file = root / "data.win"
            game_file.write_bytes(b"FORM")
            (root / "audio").mkdir()
            (root / "audio" / "music.bank").write_bytes(b"bank")
            (root / "sound" / "nested").mkdir(parents=True)
            (root / "sound" / "nested" / "events.bank").write_bytes(b"bank")
            found = find_bank_files(game_file)
            self.assertEqual({p.name for p in found}, {"music.bank", "events.bank"})

    def test_does_not_descend_past_depth_limit(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            game_file = root / "data.win"
            game_file.write_bytes(b"FORM")
            deep = root / "a" / "b" / "c" / "d" / "e" / "f" / "g"
            deep.mkdir(parents=True)
            (deep / "too_deep.bank").write_bytes(b"bank")
            self.assertEqual(find_bank_files(game_file, max_depth=3), [])


class DataWinWritebackTests(unittest.TestCase):
    def test_writes_existing_instance_positions_and_preserves_other_bytes(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "base.win"
            output = root / "edited.win"
            blob = bytearray(128)
            blob[:4] = b"FORM"
            struct.pack_into("<ii", blob, 64, 10, 20)
            source.write_bytes(blob)
            count = write_room_instance_positions(
                source, output, [(64, -100, 250)], {64}
            )
            saved = output.read_bytes()
            self.assertEqual(count, 1)
            self.assertEqual(struct.unpack_from("<ii", saved, 64), (-100, 250))
            self.assertEqual(saved[:64], bytes(blob[:64]))
            self.assertEqual(source.read_bytes(), bytes(blob))

    def test_rejects_added_or_deleted_instances(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "base.win"
            source.write_bytes(b"FORM" + bytes(100))
            with self.assertRaisesRegex(ValueError, "only supports moving existing"):
                write_room_instance_positions(source, root / "out.win", [], {16})

    def test_refuses_to_overwrite_source(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "base.win"
            source.write_bytes(b"FORM" + bytes(100))
            with self.assertRaisesRegex(ValueError, "must not overwrite"):
                write_room_instance_positions(source, source, [], set())


class TpagParserTests(unittest.TestCase):
    def test_reads_all_eleven_fields(self):
        fields = (12, 34, 128, 96, 4, 8, 128, 96, 128, 96, 7)
        data, offset, size = make_tpag([fields])
        items, warnings = parse_tpag_items(data, offset, size)
        self.assertEqual(warnings, [])
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(
            (item.source_x, item.source_y, item.source_width, item.source_height,
             item.target_x, item.target_y, item.target_width, item.target_height,
             item.bounding_width, item.bounding_height, item.texture_page_id),
            fields,
        )

    def test_rejects_pointer_outside_record_area(self):
        data, offset, size = make_tpag([(0, 0, 16, 16, 0, 0, 16, 16, 16, 16, 0)])
        broken = bytearray(data)
        struct.pack_into("<I", broken, offset + 4, offset + size + 1)
        items, warnings = parse_tpag_items(bytes(broken), offset, size)
        self.assertEqual(items, [])
        self.assertTrue(any("outside the record area" in w for w in warnings))

    def test_rejects_impossible_pointer_count(self):
        data, offset, size = make_tpag([])
        broken = bytearray(data)
        struct.pack_into("<I", broken, offset, 999999)
        items, warnings = parse_tpag_items(bytes(broken), offset, size)
        self.assertEqual(items, [])
        self.assertTrue(any("inconsistent with chunk size" in w for w in warnings))


class GameMakerDecoderTests(unittest.TestCase):
    def test_decodes_custom_qoi_pixel_to_bgra(self):
        # fioq + width/height + payload length + one RGBA color opcode.
        qoi = b"fioq" + struct.pack("<HHI", 1, 1, 5) + bytes((0xFF, 0x12, 0x34, 0x56, 0x78))
        width, height, bgra = decode_gm_qoi(qoi)
        self.assertEqual((width, height), (1, 1))
        self.assertEqual(bgra, bytes((0x56, 0x34, 0x12, 0x78)))

    def test_decodes_run_and_index_qoi_pixels(self):
        # First pixel is opaque black; the second repeats it with a run opcode.
        qoi = b"fioq" + struct.pack("<HHI", 2, 1, 2) + bytes((0x40, 0x40))
        width, height, bgra = decode_gm_qoi(qoi)
        self.assertEqual((width, height), (2, 1))
        self.assertEqual(bgra, bytes((0, 0, 0, 255)) * 2)

    def test_decodes_signed_two_bit_qoi_deltas(self):
        # Signed 2-bit deltas: R=0, G=+1, B=-1 from opaque black.
        qoi = b"fioq" + struct.pack("<HHI", 1, 1, 1) + bytes((0xA7,))
        width, height, bgra = decode_gm_qoi(qoi)
        self.assertEqual((width, height), (1, 1))
        self.assertEqual(bgra, bytes((255, 1, 254, 255)))

    def test_decodes_bzip2_qoi_texture_blob(self):
        qoi = b"fioq" + struct.pack("<HHI", 1, 1, 5) + bytes((0xFF, 0x12, 0x34, 0x56, 0x78))
        blob = b"2zoq" + struct.pack("<HHI", 1, 1, len(qoi)) + bz2.compress(qoi)
        fmt, width, height, bgra, png = decode_texture_blob(blob, gm2022_5=True)
        self.assertEqual((fmt, width, height), ("BZ2+QOI", 1, 1))
        self.assertEqual(bgra, bytes((0x56, 0x34, 0x12, 0x78)))
        self.assertIsNone(png)

    def test_rejects_bzip2_qoi_oversized_header(self):
        qoi = b"fioq" + struct.pack("<HHI", 1, 1, 5) + bytes((0xFF, 0x12, 0x34, 0x56, 0x78))
        blob = b"2zoq" + struct.pack("<HHI", 1, 1, 10_000_000) + bz2.compress(qoi)
        with self.assertRaises(ValueError):
            decode_texture_blob(blob, gm2022_5=True)

    def test_disassembles_bytecode_17_push_and_exit(self):
        payload = struct.pack("<II", 0xC0020000, 42) + struct.pack("<I", 0x9D000000)
        output = disassemble_gml_bytecode(payload, 17)
        self.assertIn("push.int32 0x0000002A", output)
        self.assertIn("exit", output)

    def test_reports_unknown_vm_version_without_guessing(self):
        output = disassemble_gml_bytecode(b"\\x00\\x00\\x00\\x00", 99)
        self.assertIn("Unsupported/legacy bytecode version 99", output)

    def test_detects_gen8_bytecode_and_feature_chunks(self):
        data = bytearray(64)
        data[1] = 17
        struct.pack_into("<4I", data, 44, 2, 0, 0, 0)
        version = detect_game_maker_version(data, {
            "GEN8": (0, 64), "SEQN": (0, 0), "FEDS": (0, 0)
        })
        self.assertEqual(version.bytecode, 17)
        self.assertTrue(version.gms2)
        self.assertIn("2.3.6", version.label)



def write_gm_string(data, address, value):
    encoded = value.encode("utf-8")
    struct.pack_into("<I", data, address - 4, len(encoded))
    data[address:address + len(encoded)] = encoded


class ResourceParserTests(unittest.TestCase):
    def test_sprite_frame_pointer_resolves_to_tpag_record(self):
        data = bytearray(4096)
        chunk_offset, sprite_ptr, name_ptr, tpag_ptr = 100, 500, 2000, 3000
        struct.pack_into("<II", data, chunk_offset, 1, sprite_ptr)
        write_gm_string(data, name_ptr, "spr_test")
        struct.pack_into("<I", data, sprite_ptr, name_ptr)
        struct.pack_into("<II", data, sprite_ptr + 4, 32, 48)
        struct.pack_into("<ii", data, sprite_ptr + 48, 3, 7)
        struct.pack_into("<i", data, sprite_ptr + 56, -1)
        struct.pack_into("<II", data, sprite_ptr + 60, 3, 0)
        struct.pack_into("<fI", data, sprite_ptr + 68, 1.0, 0)
        struct.pack_into("<II", data, sprite_ptr + 76, 0, 0)
        struct.pack_into("<II", data, sprite_ptr + 84, 1, tpag_ptr)
        tpag = TexturePageItem(0, 10, 20, 16, 24, 1, 2, 16, 24, 32, 48, 5, tpag_ptr)
        sprites, warnings = parse_sprite_resources(bytes(data), (chunk_offset, 8), [tpag])
        self.assertEqual(warnings, [])
        self.assertEqual(len(sprites), 1)
        self.assertEqual(sprites[0].name, "spr_test")
        self.assertEqual((sprites[0].origin_x, sprites[0].origin_y), (3, 7))
        self.assertEqual(sprites[0].frames[0].texture_page_id, 5)

    def test_object_sprite_resource_id_is_resolved(self):
        data = bytearray(4096)
        chunk_offset, object_ptr, name_ptr = 100, 500, 2000
        struct.pack_into("<II", data, chunk_offset, 1, object_ptr)
        write_gm_string(data, name_ptr, "obj_test")
        struct.pack_into("<Ii", data, object_ptr, name_ptr, 0)
        sprites = [SpriteResource(0, "spr_test", 32, 48, 0, 0)]
        objects, warnings = parse_object_resources(bytes(data), (chunk_offset, 8), sprites)
        self.assertEqual(warnings, [])
        self.assertEqual(objects[0].name, "obj_test")
        self.assertEqual(objects[0].sprite_name, "spr_test")

    def test_gms2_room_layers_resolve_instance_ids_and_object_sprites(self):
        data = bytearray(4096)
        chunk_offset, room_ptr = 100, 500
        name_ptr, layer_name_ptr = 2000, 2100
        game_list_ptr, instance_ptr = 800, 900
        layer_list_ptr, layer_ptr = 1000, 1100
        struct.pack_into("<II", data, chunk_offset, 1, room_ptr)
        write_gm_string(data, name_ptr, "room_test")
        write_gm_string(data, layer_name_ptr, "Instances")
        struct.pack_into("<I", data, room_ptr, name_ptr)
        struct.pack_into("<II", data, room_ptr + 8, 640, 360)
        struct.pack_into("<I", data, room_ptr + 48, game_list_ptr)
        struct.pack_into("<I", data, room_ptr + 88, layer_list_ptr)
        struct.pack_into("<II", data, game_list_ptr, 1, instance_ptr)
        struct.pack_into("<II", data, layer_list_ptr, 1, layer_ptr)
        # GMS2 instance record, including ImageSpeed/ImageIndex and pre-create code.
        struct.pack_into("<iiIIi", data, instance_ptr, 24, 48, 0, 100000, -1)
        struct.pack_into("<ffffI", data, instance_ptr + 20, 1.0, 1.0, 1.0, 0.0, 0xFFFFFFFF)
        struct.pack_into("<I", data, instance_ptr + 40, 0)
        struct.pack_into("<i", data, instance_ptr + 44, -1)
        # Layer header: name, ID, type, depth, four floats, visible, effects, then IDs.
        struct.pack_into("<I", data, layer_ptr, layer_name_ptr)
        struct.pack_into("<IIi", data, layer_ptr + 4, 7, 2, 0)
        struct.pack_into("<4fI", data, layer_ptr + 16, 0.0, 0.0, 0.0, 0.0, 1)
        struct.pack_into("<III", data, layer_ptr + 36, 1, 0, 0)  # effect enabled, type pointer, property count
        struct.pack_into("<II", data, layer_ptr + 48, 1, 100000)
        objects = [ObjectResource(0, "obj_test", 0, "spr_test")]
        version = GameMakerVersion(bytecode=17, gms2=True, gm2022_1=True, gm2022_9=True, gms2_2_2_302=True)
        rooms, warnings = parse_room_layers(bytes(data), (chunk_offset, 8), objects, version)
        self.assertEqual(warnings, [])
        self.assertEqual(rooms[0].name, "room_test")
        self.assertEqual(rooms[0].layers[0].name, "Instances")
        self.assertEqual(len(rooms[0].instances), 1)
        self.assertEqual(rooms[0].instances[0]["sprite_name"], "spr_test")
        self.assertEqual((rooms[0].instances[0]["x"], rooms[0].instances[0]["y"]), (24, 48))

    def test_texture_page_metadata_is_parsed_without_eager_decode(self):
        data = bytearray(1024)
        chunk_offset, record_ptr, blob_ptr = 100, 500, 700
        struct.pack_into("<II", data, chunk_offset, 1, record_ptr)
        struct.pack_into("<6I", data, record_ptr, 1, 0, 12, 1, 1, 0)
        struct.pack_into("<I", data, record_ptr + 24, blob_ptr)
        data[blob_ptr:blob_ptr + 12] = b"2zoq" + struct.pack("<HHI", 1, 1, 4)
        version = GameMakerVersion(gm2022_9=True, gm2022_5=True, gm2022_3=True)
        pages, warnings = parse_texture_pages(bytes(data), (chunk_offset, 8), version)
        self.assertEqual(warnings, [])
        self.assertEqual((pages[0].width, pages[0].height), (1, 1))
        self.assertEqual(pages[0].format, "BZ2+QOI")
        self.assertIsNone(pages[0].bgra)

if __name__ == "__main__":
    unittest.main()
