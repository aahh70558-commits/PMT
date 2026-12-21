import struct
import unittest

from gm_asset_pipeline import parse_tpag_items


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


if __name__ == "__main__":
    unittest.main()
