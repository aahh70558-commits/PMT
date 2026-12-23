import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from pmt_dotnet_bridge import BridgeError, PMTDotNetBridge


class DotNetBridgeTests(unittest.TestCase):
    def test_missing_dotnet_is_reported(self):
        bridge = PMTDotNetBridge()
        bridge.dotnet = None
        with self.assertRaisesRegex(BridgeError, r"\.NET"):
            bridge._invoke("list-sprites", "data.win")

    def test_json_response_is_decoded(self):
        bridge = PMTDotNetBridge()
        bridge.dotnet = "/usr/bin/dotnet"
        bridge.project = Path(__file__).resolve().parents[1] / "backend" / "PMT.Backend.csproj"
        result = subprocess.CompletedProcess([], 0, '{"ok":true,"sprites":[{"name":"spr_test"}]}\n', "")
        with patch("pmt_dotnet_bridge.subprocess.run", return_value=result):
            response = bridge._invoke("list-sprites", "data.win")
        self.assertEqual(response["sprites"][0]["name"], "spr_test")

    def test_nonzero_backend_exit_is_reported(self):
        bridge = PMTDotNetBridge()
        bridge.dotnet = "/usr/bin/dotnet"
        bridge.project = Path(__file__).resolve().parents[1] / "backend" / "PMT.Backend.csproj"
        result = subprocess.CompletedProcess([], 1, "", "serialization failed")
        with patch("pmt_dotnet_bridge.subprocess.run", return_value=result):
            with self.assertRaisesRegex(BridgeError, "serialization failed"):
                bridge._invoke("list-sprites", "data.win")


if __name__ == "__main__":
    unittest.main()
