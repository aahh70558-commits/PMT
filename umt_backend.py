"""Optional UndertaleModTool CLI bridge for full GameMaker serialization.

PMT delegates format-aware resource operations to the user's installed
UndertaleModTool Community Edition CLI. The actual .csx scripts are supplied
by the user; PMT does not guess UMT object layouts or silently mutate files.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shutil
import subprocess


@dataclass(frozen=True)
class UMTCommand:
    prefix: tuple[str, ...]

    @classmethod
    def discover(cls, configured: str | Path | None = None) -> "UMTCommand | None":
        if configured:
            candidate = Path(configured).expanduser()
            if candidate.is_file() and candidate.suffix.lower() == ".dll":
                dotnet = shutil.which("dotnet")
                return cls((dotnet, str(candidate.resolve()))) if dotnet else None
            if candidate.is_file():
                return cls((str(candidate.resolve()),))
            found = shutil.which(str(configured))
            return cls((found,)) if found else None
        for name in ("UndertaleModCli", "utmtcli", "UndertaleModCli.exe"):
            found = shutil.which(name)
            if found:
                return cls((found,))
        dotnet = shutil.which("dotnet")
        if dotnet:
            for candidate in (
                Path.home() / ".local/share/utmt/UndertaleModCli.dll",
                Path("/usr/local/share/utmt/UndertaleModCli.dll"),
            ):
                if candidate.is_file():
                    return cls((dotnet, str(candidate)))
        return None

    def build_load_command(
        self, data_file: str | Path, script_file: str | Path,
        output_file: str | Path,
    ) -> list[str]:
        data = Path(data_file).expanduser().resolve()
        script = Path(script_file).expanduser().resolve()
        output = Path(output_file).expanduser().resolve()
        if not data.is_file():
            raise FileNotFoundError(f"Input GameMaker file does not exist: {data}")
        if not script.is_file() or script.suffix.lower() != ".csx":
            raise ValueError("Choose an existing UMT C# script (.csx).")
        if output in (data, script):
            raise ValueError("Output must not overwrite the input data file or script.")
        output.parent.mkdir(parents=True, exist_ok=True)
        return [*self.prefix, "load", str(data), "--scripts", str(script),
                "--output", str(output)]

    def run_script(
        self, data_file: str | Path, script_file: str | Path,
        output_file: str | Path, *, timeout: int = 1800,
    ) -> subprocess.CompletedProcess[str]:
        command = self.build_load_command(data_file, script_file, output_file)
        completed = subprocess.run(
            command, capture_output=True, text=True, timeout=timeout, check=False
        )
        output = Path(output_file).expanduser()
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or
                      f"UMT CLI exited with status {completed.returncode}").strip()
            raise RuntimeError(detail)
        if not output.is_file() or output.stat().st_size < 8:
            raise RuntimeError("UMT CLI reported success but did not create a valid output file.")
        with output.open("rb") as handle:
            if handle.read(4) != b"FORM":
                raise RuntimeError("UMT output is not a GameMaker FORM data file.")
        return completed
