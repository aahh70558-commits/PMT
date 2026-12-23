"""Advanced PMT UI: UndertaleModLib sprite tools and UMT script workbench."""
from __future__ import annotations

from pathlib import Path
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QPushButton, QSpinBox, QVBoxLayout, QWidget
)

from pmt_dotnet_bridge import BridgeError, PMTDotNetBridge
from umt_backend import UMTCommand


def install_advanced_tools(window) -> None:
    """Attach the advanced tools tab to the existing PMT QMainWindow."""
    window.pmt_bridge = PMTDotNetBridge()
    tab = QWidget()
    root = QVBoxLayout(tab)

    root.addWidget(QLabel("<h2 style='color:#ff795e'>UndertaleModLib Sprite Workshop</h2>"))
    root.addWidget(QLabel(
        "These operations use UndertaleModLib for real data.win serialization. "
        "Every change is written to a separate output file."
    ))

    sprite_row = QHBoxLayout()
    window.pmt_sprite_name = QLineEdit()
    window.pmt_sprite_name.setPlaceholderText("Sprite resource name")
    sprite_row.addWidget(window.pmt_sprite_name, 2)
    window.pmt_sprite_width = QSpinBox()
    window.pmt_sprite_width.setRange(1, 32768)
    window.pmt_sprite_width.setValue(32)
    window.pmt_sprite_width.setPrefix("W ")
    sprite_row.addWidget(window.pmt_sprite_width)
    window.pmt_sprite_height = QSpinBox()
    window.pmt_sprite_height.setRange(1, 32768)
    window.pmt_sprite_height.setValue(32)
    window.pmt_sprite_height.setPrefix("H ")
    sprite_row.addWidget(window.pmt_sprite_height)
    root.addLayout(sprite_row)

    origin_row = QHBoxLayout()
    window.pmt_sprite_origin_x = QSpinBox()
    window.pmt_sprite_origin_x.setRange(-32768, 32768)
    window.pmt_sprite_origin_x.setPrefix("Origin X ")
    window.pmt_sprite_origin_y = QSpinBox()
    window.pmt_sprite_origin_y.setRange(-32768, 32768)
    window.pmt_sprite_origin_y.setPrefix("Origin Y ")
    origin_row.addWidget(window.pmt_sprite_origin_x)
    origin_row.addWidget(window.pmt_sprite_origin_y)
    root.addLayout(origin_row)

    actions = QHBoxLayout()
    for label, callback in (
        ("List / Refresh Sprites", lambda: _list_sprites(window)),
        ("Edit Sprite Metadata", lambda: _sprite_operation(window, "edit")),
        ("Add Empty Sprite", lambda: _sprite_operation(window, "add")),
        ("Delete Sprite", lambda: _sprite_operation(window, "delete")),
    ):
        button = QPushButton(label)
        button.clicked.connect(callback)
        actions.addWidget(button)
    root.addLayout(actions)

    root.addWidget(QLabel("<b>Assign a sprite to a GameMaker object</b>"))
    assign_row = QHBoxLayout()
    window.pmt_object_name = QLineEdit()
    window.pmt_object_name.setPlaceholderText("Object name (e.g. obj_player)")
    window.pmt_assign_sprite_name = QLineEdit()
    window.pmt_assign_sprite_name.setPlaceholderText("Sprite name (or <none> to clear)")
    assign_row.addWidget(window.pmt_object_name)
    assign_row.addWidget(window.pmt_assign_sprite_name)
    assign_button = QPushButton("Assign")
    assign_button.clicked.connect(lambda: _sprite_operation(window, "assign"))
    assign_row.addWidget(assign_button)
    root.addLayout(assign_row)

    window.pmt_bridge_status = QLabel("Backend status: checking .NET and UMT source configuration…")
    window.pmt_bridge_status.setWordWrap(True)
    root.addWidget(window.pmt_bridge_status)
    _refresh_status(window)

    root.addSpacing(14)
    root.addWidget(QLabel("<h2 style='color:#78c7ff'>GML / UMT Script Workbench</h2>"))
    root.addWidget(QLabel(
        "Use UMT .csx scripts for code/resource edits, GML compilation, room events, "
        "and other advanced operations. The current Python disassembler is not editable GML source."
    ))
    script_row = QHBoxLayout()
    for label, callback in (
        ("Create .csx Script…", lambda: _create_script(window)),
        ("Run .csx on Current data.win…", lambda: _run_script(window)),
        ("Export Selected Bytecode…", lambda: _export_bytecode(window)),
    ):
        button = QPushButton(label)
        button.clicked.connect(callback)
        script_row.addWidget(button)
    root.addLayout(script_row)
    root.addStretch(1)

    window.tabs.addTab(tab, "Advanced Editing")


def _refresh_status(window):
    bridge = window.pmt_bridge
    if not bridge.dotnet:
        window.pmt_bridge_status.setText("⚠ .NET SDK/runtime not found. Install .NET 10 to enable UndertaleModLib operations.")
    elif not bridge.project.is_file():
        window.pmt_bridge_status.setText(
            "⚠ Backend project exists only after checkout. Clone OG UMT source into "
            "vendor/UndertaleModTool or set PMT_UMT_SOURCE to its folder."
        )
    else:
        window.pmt_bridge_status.setText("✓ .NET detected. UndertaleModLib backend will build on first use.")


def _current_file(window) -> Path | None:
    if not window.result:
        QMessageBox.information(window, "No data.win", "Open a Pizza Tower data.win first.")
        return None
    return window.result.path


def _save_target(window, source: Path) -> Path | None:
    default = source.with_name(source.stem + "_pmt_edited" + source.suffix)
    name, _ = QFileDialog.getSaveFileName(
        window, "Save modified data.win", str(default),
        "GameMaker data files (*.win *.unx *.dat);;All files (*)"
    )
    if not name:
        return None
    target = Path(name).expanduser().resolve()
    if target == source.resolve():
        QMessageBox.warning(window, "Unsafe output", "PMT will not overwrite the original data.win.")
        return None
    return target


def _list_sprites(window):
    source = _current_file(window)
    if not source:
        return
    try:
        sprites = window.pmt_bridge.list_sprites(source)
        lines = [
            f"{s['name']} — {s['width']}×{s['height']} — origin ({s['originX']}, {s['originY']}) "
            f"— {s['frameCount']} frame(s)"
            for s in sprites
        ]
        QMessageBox.information(window, f"UMT Sprites ({len(sprites)})",
                                "\n".join(lines[:150]) or "No sprites found.")
        window.pmt_bridge_status.setText(f"✓ UndertaleModLib loaded {len(sprites)} sprite resources.")
    except (BridgeError, OSError, ValueError) as exc:
        QMessageBox.critical(window, "Sprite listing failed", str(exc))
        _refresh_status(window)


def _sprite_operation(window, operation):
    source = _current_file(window)
    if not source:
        return
    name = window.pmt_sprite_name.text().strip()
    if operation in ("edit", "add", "delete") and not name:
        QMessageBox.warning(window, "Sprite name required", "Enter a sprite resource name.")
        return
    target = _save_target(window, source)
    if not target:
        return
    try:
        if operation == "edit":
            result = window.pmt_bridge.edit_sprite(
                source, target, name, window.pmt_sprite_width.value(),
                window.pmt_sprite_height.value(), window.pmt_sprite_origin_x.value(),
                window.pmt_sprite_origin_y.value()
            )
        elif operation == "add":
            result = window.pmt_bridge.add_sprite(
                source, target, name, window.pmt_sprite_width.value(),
                window.pmt_sprite_height.value(), window.pmt_sprite_origin_x.value(),
                window.pmt_sprite_origin_y.value()
            )
        elif operation == "delete":
            result = window.pmt_bridge.delete_sprite(source, target, name)
        else:
            obj = window.pmt_object_name.text().strip()
            sprite = window.pmt_assign_sprite_name.text().strip() or "<none>"
            if not obj:
                QMessageBox.warning(window, "Object name required", "Enter the GameMaker object name.")
                return
            result = window.pmt_bridge.assign_sprite(source, target, obj, sprite)
        window.xdelta_target.setText(str(target))
        window.load_file(target)
        QMessageBox.information(window, "PMT edit saved",
                                f"Saved {target}\n\n{result.get('note', 'UMT serialized the modified data.win.')}")
        window.statusBar().showMessage(f"UndertaleModLib operation saved: {target.name}")
    except (BridgeError, OSError, ValueError) as exc:
        QMessageBox.critical(window, "UndertaleModLib operation failed", str(exc))


def _create_script(window):
    path, _ = QFileDialog.getSaveFileName(
        window, "Create UMT C# script", str(Path.home() / "pmt_script.csx"),
        "UMT C# scripts (*.csx);;All files (*)"
    )
    if not path:
        return
    template = (
        "// Pizza Mod Tool — UndertaleModTool C# script\n"
        "// UMT provides the loaded UndertaleData as the global variable Data.\n"
        "// Use UndertaleModLib models for resource editing and serialization.\n"
        "// Run this script from PMT's Advanced Editing tab.\n\n"
        "using UndertaleModLib.Models;\n\n"
        "// TODO: add your modding operation here.\n"
    )
    try:
        Path(path).write_text(template, encoding="utf-8")
        QMessageBox.information(window, "Script created", f"Created {path}")
    except OSError as exc:
        QMessageBox.critical(window, "Could not create script", str(exc))


def _run_script(window):
    source = _current_file(window)
    if not source:
        return
    cli_path, _ = QFileDialog.getOpenFileName(
        window, "Select UMT CLI (or cancel to auto-detect)", str(Path.home()),
        "UTMT CLI (*.dll *.exe);;All files (*)"
    )
    backend = UMTCommand.discover(cli_path or None)
    if backend is None:
        QMessageBox.warning(window, "UMT CLI not found",
                            "Select an installed UMT CLI, or install it and make it available on PATH.")
        return
    script, _ = QFileDialog.getOpenFileName(
        window, "Choose UMT C# script", str(Path.home()),
        "UMT C# scripts (*.csx);;All files (*)"
    )
    if not script:
        return
    output = _save_target(window, source)
    if not output:
        return
    try:
        completed = backend.run_script(source, script, output)
        window.xdelta_target.setText(str(output))
        window.load_file(output)
        QMessageBox.information(window, "UMT script completed",
                                f"Saved {output}\n\n{completed.stdout[-3000:]}")
    except Exception as exc:
        QMessageBox.critical(window, "UMT script failed", str(exc))


def _export_bytecode(window):
    source = _current_file(window)
    if not source:
        return
    current = window.script_list.currentItem()
    if not current:
        QMessageBox.information(window, "Select a script", "Select a CODE entry in the GML Scripts tab first.")
        return
    kind, name = current.data(Qt.ItemDataRole.UserRole)
    if kind != "datawin":
        QMessageBox.information(window, "Custom script selected", "Select a compiled CODE entry, not a local custom script.")
        return
    detail = window.result.code_details.get(name, {})
    bytecode = detail.get("bytecode", b"")
    if not bytecode:
        QMessageBox.warning(window, "No bytecode", "No safely parsed compiled payload is available for this CODE entry.")
        return
    path, _ = QFileDialog.getSaveFileName(window, "Export compiled bytecode",
                                           f"{name}.bin", "Binary files (*.bin);;All files (*)")
    if not path:
        return
    try:
        Path(path).write_bytes(bytecode)
        QMessageBox.information(window, "Bytecode exported", f"Exported {len(bytecode)} bytes to {path}.")
    except OSError as exc:
        QMessageBox.critical(window, "Export failed", str(exc))
