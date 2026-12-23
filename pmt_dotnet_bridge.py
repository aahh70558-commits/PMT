"""Python launcher for PMT's UndertaleModLib-backed .NET helper."""
from __future__ import annotations
import json, os, shutil, subprocess
from pathlib import Path
from typing import Any

class BridgeError(RuntimeError):
    pass

class PMTDotNetBridge:
    """Invoke the PMT .NET helper without Python.NET."""
    def __init__(self, project: str | Path | None = None):
        self.root = Path(__file__).resolve().parent
        self.project = Path(project).expanduser() if project else self.root / "backend" / "PMT.Backend.csproj"
        self.dotnet = shutil.which("dotnet")

    @property
    def available(self) -> bool:
        return bool(self.dotnet and self.project.is_file())

    def _invoke(self, *arguments: str, timeout: int = 1800) -> dict[str, Any]:
        if not self.dotnet:
            raise BridgeError(".NET 10 SDK/runtime was not found. Install dotnet and try again.")
        if not self.project.is_file():
            raise BridgeError(f"PMT backend project is missing: {self.project}")
        command = [self.dotnet, "run", "--project", str(self.project), "-c", "Release",
                   "--no-launch-profile", "--", *map(str, arguments)]
        env = os.environ.copy()
        if not env.get("PMT_UMT_SOURCE"):
            candidate = self.root / "vendor" / "UndertaleModTool"
            if candidate.is_dir():
                env["PMT_UMT_SOURCE"] = str(candidate)
        try:
            result = subprocess.run(command, capture_output=True, text=True,
                                    timeout=timeout, check=False, env=env)
        except subprocess.TimeoutExpired as exc:
            raise BridgeError(f".NET backend timed out after {timeout} seconds.") from exc
        if result.returncode:
            detail = (result.stderr or result.stdout or "Unknown .NET backend error").strip()
            raise BridgeError(detail[-6000:])
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        if not lines:
            raise BridgeError("The .NET backend returned no response.")
        try:
            payload = json.loads(lines[-1])
        except json.JSONDecodeError as exc:
            raise BridgeError("The .NET backend returned invalid JSON.") from exc
        if not payload.get("ok", False):
            raise BridgeError(payload.get("error", "The .NET backend operation failed."))
        return payload

    def list_sprites(self, data_file: str | Path) -> list[dict[str, Any]]:
        return self._invoke("list-sprites", str(Path(data_file).resolve())).get("sprites", [])

    def edit_sprite(self, data_file, output, name, width, height, origin_x, origin_y):
        return self._invoke("edit-sprite", str(Path(data_file).resolve()), str(Path(output).resolve()),
                            name, str(width), str(height), str(origin_x), str(origin_y))

    def add_sprite(self, data_file, output, name, width, height, origin_x=0, origin_y=0):
        return self._invoke("add-sprite", str(Path(data_file).resolve()), str(Path(output).resolve()),
                            name, str(width), str(height), str(origin_x), str(origin_y))

    def delete_sprite(self, data_file, output, name):
        return self._invoke("delete-sprite", str(Path(data_file).resolve()), str(Path(output).resolve()), name)

    def assign_sprite(self, data_file, output, object_name, sprite_name):
        return self._invoke("assign-sprite", str(Path(data_file).resolve()), str(Path(output).resolve()),
                            object_name, sprite_name)
