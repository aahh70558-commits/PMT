import struct
import unittest

from gm_asset_pipeline import (
    parse_tpag_items, decode_gm_qoi, disassemble_gml_bytecode, detect_game_maker_version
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


if __name__ == "__main__":
    unittest.main()
