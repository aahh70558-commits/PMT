import tempfile
import unittest
from pathlib import Path

from umt_backend import UMTCommand


class UMTBackendTests(unittest.TestCase):
    def test_build_load_command_for_script(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = root / "data.win"
            script = root / "room_edit.csx"
            output = root / "edited.win"
            data.write_bytes(b"FORM\x00\x00\x00\x00")
            script.write_text("// UMT script", encoding="utf-8")
            command = UMTCommand(("utmtcli",)).build_load_command(data, script, output)
            self.assertEqual(command[:2], ["utmtcli", "load"])
            self.assertIn("--scripts", command)
            self.assertIn(str(script.resolve()), command)
            self.assertIn("--output", command)

    def test_rejects_overwriting_source(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = root / "data.win"
            script = root / "room_edit.csx"
            data.write_bytes(b"FORM\x00\x00\x00\x00")
            script.write_text("// UMT script", encoding="utf-8")
            with self.assertRaises(ValueError):
                UMTCommand(("utmtcli",)).build_load_command(data, script, data)


if __name__ == "__main__":
    unittest.main()
