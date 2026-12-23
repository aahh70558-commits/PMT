#!/usr/bin/env python3
"""
PizzaModTool (PMT) 0.3
A Pizza Tower / GameMaker data.win Inspector, Texture Viewer, GML Editor & Room Previewer.

Requirements:
    python -m pip install PySide6

Run:
    python pizzamodtool.py
    python pizzamodtool.py /path/to/data.win
"""

from __future__ import annotations

import hashlib
import json
import mmap
import re
import struct
import sys
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import Qt, QRectF, QPointF, QObject, QRunnable, QThreadPool, Signal, QTimer
from PySide6.QtGui import (
    QAction, QColor, QFont, QImage, QPainter, QPen, QPixmap, QBrush, QTransform,
    QSyntaxHighlighter, QTextCharFormat
)
from umt_backend import UMTCommand
from pmt_advanced import install_advanced_tools

from gm_asset_pipeline import (
    parse_tpag_items, inspect_fmod_bank as inspect_fmod_bank_shared, inspect_compiled_payload,
    detect_game_maker_version, parse_sprite_resources, parse_texture_pages, find_bank_files,
    parse_object_resources, parse_room_layers, disassemble_gml_bytecode, decode_texture_blob,
    write_room_instance_positions
)

from PySide6.QtWidgets import (
    QApplication, QCheckBox, QFileDialog, QGraphicsItem, QGraphicsRectItem,
    QGraphicsScene, QGraphicsSimpleTextItem, QGraphicsView, QHBoxLayout,
    QHeaderView, QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMainWindow, QMessageBox, QPlainTextEdit, QPushButton, QSpinBox,
    QSplitter, QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
    QMenu, QDialog
)

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
PNG_IEND = b"IEND\xaeB`\x82"


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------

@dataclass
class Chunk:
    name: str
    offset: int          # Offset of chunk header from start of file
    data_offset: int     # Offset of chunk payload from start of file
    size: int            # Payload size in bytes


@dataclass
class RoomInstance:
    inst_id: int
    object_index: int
    object_name: str
    x: int
    y: int
    scale_x: float = 1.0
    scale_y: float = 1.0
    sprite_name: str = ""
    image_index: int = 0
    rotation: float = 0.0
    nonexistent: bool = False
    source_offset: int | None = None


@dataclass
class RoomInfo:
    index: int
    name: str
    offset: int
    width: int = 960
    height: int = 540
    instances: list[RoomInstance] = field(default_factory=list)
    layers: list[str] = field(default_factory=list)


@dataclass
class TextureEntry:
    index: int
    file_offset: int
    size: int
    width: int = 0
    height: int = 0


@dataclass
class ScanResult:
    path: Path
    file_size: int
    form_size: int | None
    chunks: list[Chunk]
    warnings: list[str]
    strings: dict[int, str] = field(default_factory=dict)
    sprites: list[str] = field(default_factory=list)
    objects: list[str] = field(default_factory=list)
    rooms: list[RoomInfo] = field(default_factory=list)
    code_entries: list[str] = field(default_factory=list)
    sound_entries: list[str] = field(default_factory=list)
    code_details: dict[str, dict] = field(default_factory=dict)
    textures: list[TextureEntry] = field(default_factory=list)
    texture_page_items: list = field(default_factory=list)
    game_version: object | None = None
    sprite_resources: list = field(default_factory=list)
    object_resources: list = field(default_factory=list)
    texture_pages: list = field(default_factory=list)
    original_instance_offsets: set[int] = field(default_factory=set)


class DataWinError(Exception):
    """Raised when a data.win file cannot be scanned safely."""


# ---------------------------------------------------------------------------
# Binary Parsing Helpers (GameMaker FORM / IFF)
# ---------------------------------------------------------------------------

def read_gm_string(mm: mmap.mmap, string_ptr: int) -> str:
    """Resolve a GameMaker STRG pointer (points to char data; length is at ptr - 4)."""
    if string_ptr < 4 or string_ptr >= len(mm):
        return ""
    length = struct.unpack_from("<I", mm, string_ptr - 4)[0]
    if length > 100_000 or string_ptr + length > len(mm):
        return ""
    raw = mm[string_ptr:string_ptr + length]
    return raw.decode("utf-8", errors="replace")


def parse_pointer_list_names(mm: mmap.mmap, chunk: Chunk) -> list[str]:
    """Read a standard GM chunk list: [count: u32][ptr0: u32]... where first u32 at ptr is name_ptr."""
    if chunk.size < 4:
        return []
    count = struct.unpack_from("<I", mm, chunk.data_offset)[0]
    max_possible = (chunk.size - 4) // 4
    count = min(count, max_possible, 50_000)

    names: list[str] = []
    for i in range(count):
        entry_ptr = struct.unpack_from("<I", mm, chunk.data_offset + 4 + i * 4)[0]
        if entry_ptr == 0 or entry_ptr + 4 > len(mm):
            names.append(f"<entry_{i}>")
            continue
        name_ptr = struct.unpack_from("<I", mm, entry_ptr)[0]
        resolved = read_gm_string(mm, name_ptr)
        names.append(resolved if resolved else f"<unnamed_{i}>")
    return names


def parse_rooms(mm: mmap.mmap, chunk: Chunk, object_names: list[str]) -> list[RoomInfo]:
    """Extract room names, dimensions, and basic instance placements from the ROOM chunk."""
    if chunk.size < 4:
        return []
    count = struct.unpack_from("<I", mm, chunk.data_offset)[0]
    max_possible = (chunk.size - 4) // 4
    count = min(count, max_possible, 10_000)

    rooms: list[RoomInfo] = []
    for i in range(count):
        room_ptr = struct.unpack_from("<I", mm, chunk.data_offset + 4 + i * 4)[0]
        if room_ptr == 0 or room_ptr + 24 > len(mm):
            continue

        name_ptr = struct.unpack_from("<I", mm, room_ptr)[0]
        name = read_gm_string(mm, name_ptr) or f"room_{i}"

        # Standard GM Room header layout:
        # +0x00: Name ptr (4), +0x04: Caption ptr (4), +0x08: Width (4), +0x0C: Height (4)
        width, height = struct.unpack_from("<II", mm, room_ptr + 8)
        if not (64 <= width <= 100_000 and 64 <= height <= 100_000):
            width, height = 960, 540

        instances: list[RoomInstance] = []
        # +0x24: Pointer to GameObjects (Instances) list in standard GM rooms
        if room_ptr + 40 <= len(mm):
            inst_list_ptr = struct.unpack_from("<I", mm, room_ptr + 0x24)[0]
            if chunk.data_offset <= inst_list_ptr < chunk.data_offset + chunk.size - 4:
                inst_count = struct.unpack_from("<I", mm, inst_list_ptr)[0]
                if 0 < inst_count <= 5000 and inst_list_ptr + 4 + inst_count * 4 <= len(mm):
                    for j in range(inst_count):
                        inst_ptr = struct.unpack_from("<I", mm, inst_list_ptr + 4 + j * 4)[0]
                        if inst_ptr + 20 <= len(mm):
                            ix, iy, obj_idx, inst_id = struct.unpack_from("<iiIi", mm, inst_ptr)
                            obj_name = (
                                object_names[obj_idx]
                                if 0 <= obj_idx < len(object_names)
                                else f"obj_{obj_idx}"
                            )
                            instances.append(
                                RoomInstance(
                                    inst_id=inst_id,
                                    object_index=obj_idx,
                                    object_name=obj_name,
                                    x=ix,
                                    y=iy,
                                )
                            )

        rooms.append(
            RoomInfo(
                index=i,
                name=name,
                offset=room_ptr,
                width=width,
                height=height,
                instances=instances,
            )
        )
    return rooms


def inspect_fmod_bank(path: Path, max_strings: int = 200) -> dict:
    """Compatibility wrapper around the bounded, mmap-based shared bank reader."""
    try:
        report = inspect_fmod_bank_shared(path, max_strings=max_strings)
        return {"chunks": report.chunks, "strings": report.strings,
                "valid": report.valid_fsbk, "error": "; ".join(report.warnings)}
    except OSError as exc:
        return {"chunks": [], "strings": [], "valid": False, "error": str(exc)}


def parse_code_details(mm: mmap.mmap, chunk: Chunk, bytecode_version: int = 17) -> dict[str, dict]:
    """Resolve CODE payloads using the inline legacy or relative-address 15+ layout."""
    details = {}
    if chunk.size < 4 or bytecode_version <= 0:
        return details
    count = min(struct.unpack_from("<I", mm, chunk.data_offset)[0], 50000)
    if 4 + count * 4 > chunk.size:
        return details
    for index in range(count):
        entry = struct.unpack_from("<I", mm, chunk.data_offset + 4 + index * 4)[0]
        minimum_header = 8 if bytecode_version <= 14 else 16
        if not entry or entry + minimum_header > len(mm):
            continue
        name_ptr = struct.unpack_from("<I", mm, entry)[0]
        name = read_gm_string(mm, name_ptr) or f'<code_{index}>'
        length = struct.unpack_from("<I", mm, entry + 4)[0]
        if length > 64 * 1024 * 1024:
            continue
        if bytecode_version <= 14:
            payload = entry + 8
            locals_count = args_count = 0
            valid = payload + length <= len(mm)
            status = "Legacy inline bytecode payload" if valid else "legacy bytecode extends past EOF"
        else:
            locals_count, args_count = struct.unpack_from("<HH", mm, entry + 8)
            relative = struct.unpack_from("<i", mm, entry + 12)[0]
            payload = entry + 12 + relative
            valid = length == 0 or (0 <= payload and payload + length <= len(mm))
            status = f"GameMaker bytecode {bytecode_version} payload" if valid else "bytecode pointer outside file"
        details[name] = {
            "length": length, "locals": locals_count, "arguments": args_count & 0x7FFF,
            "bytecode_offset": payload if valid else None,
            "bytecode": bytes(mm[payload:payload + length]) if valid and length else b"",
            "status": status
        }
    return details


def parse_textures(mm: mmap.mmap, chunk: Chunk | None = None) -> list[TextureEntry]:
    """
    Find valid embedded PNG images anywhere in data.win.

    GameMaker texture pages are commonly stored as compressed/raw GPU data rather
    than standalone PNG files. This scanner therefore does not assume that PNGs
    must live inside TXTR. It safely discovers ordinary embedded PNG resources
    wherever they occur in the file. It deliberately does not mistake arbitrary
    byte sequences containing the PNG signature for complete images.
    """
    textures: list[TextureEntry] = []
    pos = 0
    file_end = len(mm)
    max_images = 100_000

    while pos < file_end and len(textures) < max_images:
        png_start = mm.find(PNG_MAGIC, pos, file_end)
        if png_start < 0:
            break

        cursor = png_start + len(PNG_MAGIC)
        width = height = 0
        valid = False
        png_end = 0

        # PNG starts with a 13-byte IHDR chunk. Walk chunk lengths rather than
        # searching for the byte string "IEND", which can occur inside image data.
        if cursor + 8 <= file_end:
            ihdr_len = struct.unpack_from(">I", mm, cursor)[0]
            ihdr_type = mm[cursor + 4:cursor + 8]
            if ihdr_len == 13 and ihdr_type == b"IHDR" and cursor + 8 + ihdr_len + 4 <= file_end:
                width, height = struct.unpack_from(">II", mm, cursor + 8)
                valid = 0 < width <= 65536 and 0 < height <= 65536
                cursor += 8 + ihdr_len + 4

                while valid and cursor + 12 <= file_end:
                    length = struct.unpack_from(">I", mm, cursor)[0]
                    chunk_type = mm[cursor + 4:cursor + 8]
                    next_cursor = cursor + 12 + length
                    if length > file_end or next_cursor > file_end:
                        valid = False
                        break
                    cursor = next_cursor
                    if chunk_type == b"IEND":
                        png_end = cursor
                        break

                valid = valid and png_end > png_start

        if valid:
            textures.append(
                TextureEntry(
                    index=len(textures),
                    file_offset=png_start,
                    size=png_end - png_start,
                    width=width,
                    height=height,
                )
            )
            pos = png_end
        else:
            # Continue after the signature so a false positive cannot trap the scan.
            pos = png_start + len(PNG_MAGIC)

    return textures

def scan_data_win(path: Path) -> ScanResult:
    """Memory-map data.win and parse top-level chunks plus friendly asset lists."""
    try:
        file_size = path.stat().st_size
    except OSError as exc:
        raise DataWinError(f"Could not stat file: {exc}") from exc

    if file_size < 8:
        raise DataWinError("File is too small to contain a FORM header.")

    try:
        with path.open("rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            if mm[:4] != b"FORM":
                found = mm[:4].decode("ascii", errors="replace")
                raise DataWinError(
                    f"Expected a GameMaker FORM container, but the first four bytes are {found!r}."
                )

            form_size = struct.unpack_from("<I", mm, 4)[0]
            chunks: list[Chunk] = []
            chunk_map: dict[str, Chunk] = {}
            warnings: list[str] = []

            offset = 8
            while offset < file_size:
                remaining = file_size - offset
                if remaining < 8:
                    if any(mm[offset:]):
                        warnings.append(
                            f"{remaining} trailing byte(s) at offset 0x{offset:X}."
                        )
                    break

                raw_name = mm[offset:offset + 4]
                name = raw_name.decode("ascii", errors="replace")
                size = struct.unpack_from("<I", mm, offset + 4)[0]
                payload_offset = offset + 8
                end_offset = payload_offset + size

                if not all(32 <= b <= 126 for b in raw_name):
                    warnings.append(
                        f"Non-printable chunk ID at offset 0x{offset:X}; stopped scanning."
                    )
                    break

                if end_offset > file_size:
                    warnings.append(
                        f"Chunk {name!r} at 0x{offset:X} extends past EOF; stopped scanning."
                    )
                    break

                c = Chunk(name, offset, payload_offset, size)
                chunks.append(c)
                if name in chunk_map:
                    warnings.append(
                        f"Duplicate top-level chunk {name!r} at 0x{offset:X}; "
                        "the first occurrence is used for structured parsing."
                    )
                else:
                    chunk_map[name] = c
                offset = end_offset

            if form_size and form_size + 8 != file_size:
                warnings.append(
                    f"FORM length field is {form_size:,}; file size is {file_size:,}."
                )

            chunk_spans = {name: (item.data_offset, item.size) for name, item in chunk_map.items()}
            game_version = detect_game_maker_version(mm, chunk_spans)

            texture_page_items = []
            if "TPAG" in chunk_map:
                tpag = chunk_map["TPAG"]
                texture_page_items, tpag_warnings = parse_tpag_items(mm, tpag.data_offset, tpag.size)
                warnings.extend(tpag_warnings)

            sprite_resources, sprite_warnings = (
                parse_sprite_resources(mm, chunk_spans["SPRT"], texture_page_items)
                if "SPRT" in chunk_spans else ([], [])
            )
            warnings.extend(sprite_warnings)
            object_resources, object_warnings = (
                parse_object_resources(mm, chunk_spans["OBJT"], sprite_resources)
                if "OBJT" in chunk_spans else ([], [])
            )
            warnings.extend(object_warnings)

            parsed_rooms, room_warnings = (
                parse_room_layers(mm, chunk_spans["ROOM"], object_resources, game_version)
                if "ROOM" in chunk_spans else ([], [])
            )
            warnings.extend(room_warnings)
            rooms = [
                RoomInfo(
                    index=room.index, name=room.name, offset=room.offset,
                    width=room.width, height=room.height,
                    instances=[
                        RoomInstance(
                            inst_id=item["id"], object_index=item["object_index"],
                            object_name=item["object_name"], x=item["x"], y=item["y"],
                            scale_x=item.get("scale_x", 1.0), scale_y=item.get("scale_y", 1.0),
                            sprite_name=item.get("sprite_name", ""),
                            image_index=item.get("image_index", 0), rotation=item.get("rotation", 0.0),
                            nonexistent=item.get("nonexistent", False),
                            source_offset=item.get("data_offset")
                        ) for item in room.instances
                    ],
                    layers=[layer.name for layer in room.layers]
                ) for room in parsed_rooms
            ]

            sprites = [item.name for item in sprite_resources]
            objects = [item.name for item in object_resources]
            code_entries = parse_pointer_list_names(mm, chunk_map["CODE"]) if "CODE" in chunk_map else []
            code_details = parse_code_details(mm, chunk_map["CODE"], game_version.bytecode) if "CODE" in chunk_map else {}
            for detail in code_details.values():
                detail["bytecode_version"] = game_version.bytecode
                detail["game_version"] = game_version.label
            sound_entries = parse_pointer_list_names(mm, chunk_map["SOND"]) if "SOND" in chunk_map else {}

            texture_pages, texture_warnings = (
                parse_texture_pages(mm, chunk_spans["TXTR"], game_version)
                if "TXTR" in chunk_spans else ([], [])
            )
            warnings.extend(texture_warnings)
            # Keep the old embedded-PNG scanner as a fallback for loose PNGs.
            textures = parse_textures(mm)
            if not texture_pages and not textures:
                warnings.append("No decodable TXTR texture pages or standalone PNG images were found.")

            return ScanResult(
                path=path,
                file_size=file_size,
                form_size=form_size,
                chunks=chunks,
                warnings=warnings,
                sprites=sprites,
                objects=objects,
                rooms=rooms,
                code_entries=code_entries,
                sound_entries=sound_entries,
                code_details=code_details,
                textures=textures,
                texture_page_items=texture_page_items,
                game_version=game_version,
                sprite_resources=sprite_resources,
                object_resources=object_resources,
                texture_pages=texture_pages,
                original_instance_offsets={
                    inst.source_offset for room in rooms for inst in room.instances
                    if inst.source_offset is not None
                },
            )
    except OSError as exc:
        raise DataWinError(f"Could not read file: {exc}") from exc


def format_bytes(value: int) -> str:
    if value < 1024:
        return f"{value} B"
    if value < 1024 * 1024:
        return f"{value / 1024:.2f} KiB"
    if value < 1024 * 1024 * 1024:
        return f"{value / (1024 * 1024):.2f} MiB"
    return f"{value / (1024 * 1024 * 1024):.2f} GiB"


# ---------------------------------------------------------------------------
# GML Syntax Highlighter
# ---------------------------------------------------------------------------

class GmlHighlighter(QSyntaxHighlighter):
    KEYWORDS = {
        "if", "else", "for", "while", "do", "until", "repeat", "switch",
        "case", "default", "break", "continue", "return", "exit", "with",
        "var", "globalvar", "enum", "function", "constructor", "new",
        "true", "false", "noone", "self", "other", "all", "global", "local"
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rules: list[tuple[re.Pattern, QTextCharFormat]] = []

        kw_fmt = QTextCharFormat()
        kw_fmt.setForeground(QColor("#569CD6"))
        kw_fmt.setFontWeight(QFont.Weight.Bold)
        kw_pattern = r"\b(" + "|".join(self.KEYWORDS) + r")\b"
        self.rules.append((re.compile(kw_pattern), kw_fmt))

        num_fmt = QTextCharFormat()
        num_fmt.setForeground(QColor("#B5CEA8"))
        self.rules.append((re.compile(r"\b\d+(\.\d+)?\b"), num_fmt))

        str_fmt = QTextCharFormat()
        str_fmt.setForeground(QColor("#CE9178"))
        self.rules.append((re.compile(r'("[^"\n]*"|\'[^\'\n]*\')'), str_fmt))

        comment_fmt = QTextCharFormat()
        comment_fmt.setForeground(QColor("#6A9955"))
        self.rules.append((re.compile(r"//[^\n]*"), comment_fmt))

    def highlightBlock(self, text: str):
        for pattern, fmt in self.rules:
            for match in pattern.finditer(text):
                self.setFormat(match.start(), match.end() - match.start(), fmt)


# ---------------------------------------------------------------------------
# AFOM-Style Interactive Room Instance Item
# ---------------------------------------------------------------------------

class RoomCanvasView(QGraphicsView):
    """Canvas that places the selected palette object on a normal left-click."""
    def __init__(self, scene, on_canvas_click=None, parent=None):
        super().__init__(scene, parent)
        self.on_canvas_click = on_canvas_click

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.on_canvas_click:
            point = event.position().toPoint()
            hit = self.itemAt(point)
            parent = hit
            while parent is not None and not isinstance(parent, DraggableObjectItem):
                parent = parent.parentItem()
            if parent is None:
                self.on_canvas_click(self.mapToScene(point))
        super().mousePressEvent(event)


class DraggableObjectItem(QGraphicsRectItem):
    def __init__(self, instance: RoomInstance, grid_size: int = 32, on_select=None, on_context_menu=None, sprite_pixmap=None, origin_x=0, origin_y=0):
        super().__init__(0, 0, 32, 32)
        self.instance = instance
        self.grid_size = grid_size
        self.on_select = on_select
        self.on_context_menu = on_context_menu
        self.origin_x = origin_x
        self.origin_y = origin_y

        if sprite_pixmap is not None and not sprite_pixmap.isNull():
            self.setRect(0, 0, sprite_pixmap.width(), sprite_pixmap.height())
            self.setBrush(QBrush(sprite_pixmap))
            self.setPen(QPen(Qt.PenStyle.NoPen))
        self.setTransformOriginPoint(self.origin_x, self.origin_y)
        self.setTransform(QTransform.fromScale(instance.scale_x, instance.scale_y))
        self.setRotation(instance.rotation)
        self.setPos(instance.x - self.origin_x, instance.y - self.origin_y)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges, True)

        # Color-code common Pizza Tower object prefixes
        name = instance.object_name.lower()
        if "player" in name or "peppino" in name or "noise" in name:
            fill = QColor(235, 80, 80, 190)
        elif "solid" in name or "wall" in name or "slope" in name:
            fill = QColor(90, 140, 220, 160)
        elif "baddie" in name or "enemy" in name or "cheeseslime" in name:
            fill = QColor(140, 210, 90, 190)
        elif "collect" in name or "topping" in name or "pizza" in name:
            fill = QColor(245, 195, 65, 190)
        else:
            fill = QColor(180, 120, 220, 175)

        self.setBrush(fill)
        self.setPen(QPen(Qt.GlobalColor.white, 1))
        self.setToolTip(f"{instance.object_name} (ID: {instance.inst_id})")

        label = QGraphicsSimpleTextItem(instance.object_name[:14], self)
        label.setBrush(Qt.GlobalColor.white)
        font = QFont("Sans", 7)
        label.setFont(font)
        label.setPos(2, -12)

    def contextMenuEvent(self, event):
        if not self.on_context_menu:
            return super().contextMenuEvent(event)
        menu = QMenu()
        menu.addAction("Edit Object…")
        menu.addAction("Add / Edit Script…")
        menu.addAction("Edit Object Sprite…")
        menu.addSeparator()
        menu.addAction("Delete Object")
        chosen = menu.exec(event.screenPos())
        if chosen:
            self.on_context_menu(self.instance, chosen.text())
        event.accept()

    def itemChange(self, change, value):
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionChange and self.scene():
            new_pos: QPointF = value
            if self.grid_size > 1:
                x = round(new_pos.x() / self.grid_size) * self.grid_size
                y = round(new_pos.y() / self.grid_size) * self.grid_size
                new_pos = QPointF(x, y)
            self.instance.x = int(new_pos.x()) + self.origin_x
            self.instance.y = int(new_pos.y()) + self.origin_y
            if self.on_select:
                self.on_select(self.instance)
            return new_pos
        elif change == QGraphicsItem.GraphicsItemChange.ItemSelectedHasChanged and value:
            if self.on_select:
                self.on_select(self.instance)
        return super().itemChange(change, value)


# ---------------------------------------------------------------------------
# Asynchronous texture decoding
# ---------------------------------------------------------------------------


class TextureDecodeSignals(QObject):
    completed = Signal(object, int, object, str, str)


class TextureDecodeWorker(QRunnable):
    """Read and decode one TXTR page away from the GUI thread."""
    def __init__(self, page_index, path, file_offset, block_size, gm2022_5):
        super().__init__()
        self.page_index = page_index
        self.path = path
        self.file_offset = file_offset
        self.block_size = block_size
        self.gm2022_5 = gm2022_5
        self.signals = TextureDecodeSignals()

    def run(self):
        try:
            with self.path.open("rb") as handle:
                handle.seek(self.file_offset)
                blob = handle.read(self.block_size)
            if len(blob) != self.block_size:
                raise OSError("texture block was truncated")
            fmt, width, height, bgra, png = decode_texture_blob(blob, self.gm2022_5)
            if bgra is not None:
                image = QImage(bgra, width, height, width * 4, QImage.Format.Format_ARGB32).copy()
            elif png is not None:
                image = QImage.fromData(png, "PNG")
            else:
                image = QImage()
            if image.isNull():
                raise ValueError(f"{fmt} texture identified, but this renderer cannot decode it")
            self.signals.completed.emit(self, self.page_index, image, fmt, "")
        except Exception as exc:
            self.signals.completed.emit(self, self.page_index, QImage(), "", str(exc))


# ---------------------------------------------------------------------------
# Main Window
# ---------------------------------------------------------------------------

class PizzaModTool(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("PizzaModTool 0.3 — Pizza Tower Modding Workbench")
        self.resize(1240, 780)
        self.result: ScanResult | None = None
        self.custom_scripts: dict[str, str] = {
            "gml_Object_obj_player_Step_0 (Sample)": (
                "// Sample Pizza Tower GML Hook\n"
                'if (keyboard_check_pressed(ord("K"))) {\n'
                "    // Give instant Mach 3 speed\n"
                "    movespeed = 16;\n"
                "    state = states.mach3;\n"
                "}\n"
            )
        }
        self.current_room: RoomInfo | None = None
        self.sprite_pixmaps: dict[str, QPixmap] = {}
        self.sprite_origins: dict[str, tuple[int, int]] = {}
        self.sprite_resource_by_name = {}
        self.page_images: dict[int, QImage] = {}
        self._texture_jobs: dict[int, TextureDecodeWorker] = {}
        self._room_render_queue: list[RoomInstance] = []
        self._room_render_generation = 0
        self._room_batch_scheduled = False
        self._room_batch_size = 64
        self._selected_sprite_index: int | None = None
        self._next_instance_id = 100000
        self._xdelta_temp_dir: Path | None = None
        self._xdelta_base_path: Path | None = None
        self._xdelta_applied_path: Path | None = None

        self._build_ui()
        self._build_menu()
        install_advanced_tools(self)

    def _build_ui(self):
        self.setStyleSheet("""
            QMainWindow, QWidget { background: #20232b; color: #e8eaf0; }
            QTabWidget::pane { border: 1px solid #424958; border-radius: 8px; top: -1px; }
            QTabBar::tab { background: #303642; color: #cbd2df; padding: 9px 15px;
                           margin-right: 3px; border-top-left-radius: 7px;
                           border-top-right-radius: 7px; }
            QTabBar::tab:selected { background: #e85d3f; color: white; font-weight: 700; }
            QPushButton { background: #394354; color: #f4f6fb; border: 1px solid #59677d;
                          border-radius: 6px; padding: 7px 12px; }
            QPushButton:hover { background: #4a5b73; border-color: #8aa4c7; }
            QPushButton:pressed { background: #273244; }
            QPushButton:disabled { background: #292e38; color: #727b89; border-color: #3b414d; }
            QLineEdit, QPlainTextEdit, QListWidget, QTableWidget {
                background: #171a21; color: #e8eaf0; border: 1px solid #465064;
                border-radius: 5px; padding: 5px; selection-background-color: #b94d3a;
            }
            QLabel { color: #e8eaf0; }
            QHeaderView::section { background: #343d4b; color: #f4f6fb; padding: 6px;
                                   border: 1px solid #465064; }
            QStatusBar { background: #171a21; color: #aeb8c8; }
            QMenuBar, QMenu { background: #282e39; color: #e8eaf0; }
            QMenu::item:selected { background: #b94d3a; }
        """)
        central = QWidget()
        root = QVBoxLayout(central)

        # Top file bar
        top = QHBoxLayout()
        self.open_button = QPushButton("Open data.win")
        self.open_button.clicked.connect(self.open_dialog)
        top.addWidget(self.open_button)

        self.path_label = QLabel(
            "No data.win loaded — Open Pizza Tower's data.win to inspect rooms, textures & GML"
        )
        self.path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        top.addWidget(self.path_label, 1)
        self.music_button = QPushButton("♫ Music / Soundbanks")
        self.music_button.setToolTip("Browse music resources and nearby soundbanks (S)")
        self.music_button.clicked.connect(self.show_music_browser)
        top.addWidget(self.music_button)
        self.music_action = QAction("Music / Soundbanks", self)
        self.music_action.setShortcut("S")
        self.music_action.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        self.music_action.triggered.connect(self.show_music_browser)
        self.addAction(self.music_action)
        root.addLayout(top)

        # Main Tabs
        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)

        self.tabs.addTab(self._build_room_tab(), "Room Editor (AFOM-style)")
        self.tabs.addTab(self._build_textures_tab(), "Textures & Sprites")
        self.tabs.addTab(self._build_gml_tab(), "GML Scripts")
        self.tabs.addTab(self._build_chunks_tab(), "Raw Chunks (FORM)")
        self.tabs.addTab(self._build_xdelta_tab(), "XDelta Patch")

        self.setCentralWidget(central)
        self.statusBar().showMessage("Ready — Read-only safe mode active.")

    # --- Tab 1: Room Editor (AFOM-style) ---
    def _build_room_tab(self) -> QWidget:
        tab = QWidget()
        layout = QHBoxLayout(tab)

        # Left sidebar: Room list & Object palette
        left_panel = QWidget()
        left_layout = QVBoxLayout(left_panel)
        left_panel.setMaximumWidth(280)

        left_layout.addWidget(QLabel("<b>Rooms in data.win</b>"))
        self.room_search = QLineEdit()
        self.room_search.setPlaceholderText("Filter rooms (e.g. tower_1, entrance)...")
        self.room_search.textChanged.connect(self.filter_rooms)
        left_layout.addWidget(self.room_search)

        self.room_list = QListWidget()
        self.room_list.currentRowChanged.connect(self.on_room_selected)
        left_layout.addWidget(self.room_list, 2)

        left_layout.addWidget(QLabel("<b>Object Palette (Place in Room)</b>"))
        self.obj_search = QLineEdit()
        self.obj_search.setPlaceholderText("Filter objects (e.g. obj_solid)...")
        self.obj_search.textChanged.connect(self.filter_objects)
        left_layout.addWidget(self.obj_search)

        self.object_list = QListWidget()
        left_layout.addWidget(self.object_list, 2)

        self.add_obj_btn = QPushButton("+ Place Selected Object in Room")
        self.add_obj_btn.clicked.connect(self.place_selected_object)
        left_layout.addWidget(self.add_obj_btn)

        layout.addWidget(left_panel)

        # Right area: Toolbar + Interactive Graphics Canvas
        right_panel = QWidget()
        right_layout = QVBoxLayout(right_panel)

        toolbar = QHBoxLayout()
        self.room_info_label = QLabel("Select a room on the left to view or edit instances.")
        toolbar.addWidget(self.room_info_label, 1)

        toolbar.addWidget(QLabel("Grid:"))
        self.grid_spin = QSpinBox()
        self.grid_spin.setRange(1, 128)
        self.grid_spin.setValue(32)
        self.grid_spin.valueChanged.connect(self.refresh_room_canvas)
        toolbar.addWidget(self.grid_spin)

        self.show_grid_chk = QCheckBox("Show Grid")
        self.show_grid_chk.setChecked(True)
        self.show_grid_chk.toggled.connect(self.refresh_room_canvas)
        toolbar.addWidget(self.show_grid_chk)

        zoom_in_btn = QPushButton("Zoom +")
        zoom_in_btn.clicked.connect(lambda: self.room_view.scale(1.25, 1.25))
        toolbar.addWidget(zoom_in_btn)

        zoom_out_btn = QPushButton("Zoom -")
        zoom_out_btn.clicked.connect(lambda: self.room_view.scale(0.8, 0.8))
        toolbar.addWidget(zoom_out_btn)

        export_room_btn = QPushButton("Export Room JSON")
        export_room_btn.clicked.connect(self.export_room_json)
        toolbar.addWidget(export_room_btn)

        right_layout.addLayout(toolbar)

        self.room_scene = QGraphicsScene()
        self.room_view = RoomCanvasView(self.room_scene, self.place_selected_object_at)
        self.room_view.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.room_view.setDragMode(QGraphicsView.DragMode.RubberBandDrag)
        self.room_view.setBackgroundBrush(QColor("#1E1E24"))
        right_layout.addWidget(self.room_view, 1)

        self.inst_inspector_label = QLabel(
            "Instance Inspector: Click any object box on the canvas to inspect/move it."
        )
        right_layout.addWidget(self.inst_inspector_label)

        layout.addWidget(right_panel, 1)
        return tab

    # --- Tab 2: Textures & Sprites ---
    def _build_textures_tab(self) -> QWidget:
        tab = QWidget()
        layout = QHBoxLayout(tab)

        left = QWidget()
        left_layout = QVBoxLayout(left)
        left.setMaximumWidth(300)

        left_layout.addWidget(QLabel("<b>TXTR Texture Pages</b>"))
        self.texture_list = QListWidget()
        self.texture_list.currentRowChanged.connect(self.on_texture_selected)
        left_layout.addWidget(self.texture_list, 1)

        self.export_tex_btn = QPushButton("Export Selected Texture as PNG")
        self.export_tex_btn.clicked.connect(self.export_selected_texture)
        left_layout.addWidget(self.export_tex_btn)

        self.export_all_tex_btn = QPushButton("Export All TXTR Pages…")
        self.export_all_tex_btn.clicked.connect(self.export_all_textures)
        left_layout.addWidget(self.export_all_tex_btn)

        left_layout.addWidget(QLabel("<b>Sprites in data.win (SPRT)</b>"))
        self.sprite_search = QLineEdit()
        self.sprite_search.setPlaceholderText("Filter sprites (e.g. spr_player)...")
        self.sprite_search.textChanged.connect(self.filter_sprites)
        left_layout.addWidget(self.sprite_search)

        self.sprite_list = QListWidget()
        self.sprite_list.currentRowChanged.connect(self.on_sprite_selected)
        left_layout.addWidget(self.sprite_list, 1)

        layout.addWidget(left)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        self.texture_meta_label = QLabel(
            "Select a decoded TXTR page or a sprite to preview its real image."
        )
        right_layout.addWidget(self.texture_meta_label)

        self.texture_scene = QGraphicsScene()
        self.texture_view = QGraphicsView(self.texture_scene)
        self.texture_view.setBackgroundBrush(QColor("#252526"))
        right_layout.addWidget(self.texture_view, 1)

        layout.addWidget(right, 1)
        return tab

    # --- Tab 3: GML Script Editor ---
    def _build_gml_tab(self) -> QWidget:
        tab = QWidget()
        layout = QHBoxLayout(tab)

        left = QWidget()
        left_layout = QVBoxLayout(left)
        left.setMaximumWidth(300)

        left_layout.addWidget(QLabel("<b>Scripts & Code Entries (CODE)</b>"))
        self.script_search = QLineEdit()
        self.script_search.setPlaceholderText("Filter scripts (e.g. gml_Object_obj_player)...")
        self.script_search.textChanged.connect(self.filter_scripts)
        left_layout.addWidget(self.script_search)

        self.script_list = QListWidget()
        self.script_list.currentItemChanged.connect(self.on_script_selected)
        left_layout.addWidget(self.script_list, 1)

        new_btn = QPushButton("+ New GML Script")
        new_btn.clicked.connect(self.create_new_script)
        left_layout.addWidget(new_btn)

        save_gml_btn = QPushButton("Save / Export .gml File")
        save_gml_btn.clicked.connect(self.export_current_gml)
        left_layout.addWidget(save_gml_btn)

        layout.addWidget(left)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        self.script_header_label = QLabel("<b>GML Script Editor</b>")
        right_layout.addWidget(self.script_header_label)

        self.gml_editor = QPlainTextEdit()
        self.gml_editor.setFont(QFont("Consolas", 11))
        self.gml_editor.setStyleSheet("background-color: #1E1E1E; color: #D4D4D4;")
        self.gml_editor.textChanged.connect(self.on_gml_text_changed)
        self.highlighter = GmlHighlighter(self.gml_editor.document())
        right_layout.addWidget(self.gml_editor, 1)

        layout.addWidget(right, 1)
        return tab

    # --- Tab 4: Original Raw Chunks Inspector ---
    def _build_chunks_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)

        self.summary = QLabel(
            "Open a Pizza Tower data.win file to inspect its top-level FORM chunks."
        )
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)

        splitter = QSplitter(Qt.Orientation.Vertical)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(
            ["Chunk ID", "Header offset", "Payload size", "Payload offset"]
        )
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.itemSelectionChanged.connect(self.show_selected_chunk)
        splitter.addWidget(self.table)

        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setFont(QFont("monospace", 10))
        splitter.addWidget(self.details)
        splitter.setSizes([380, 240])

        layout.addWidget(splitter, 1)
        return tab

    # --- Tab 5: XDelta patch workflow ---
    def _build_xdelta_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        intro = QLabel(
            "<h2 style='color:#ff795e'>🍕 Pizza Tower XDelta Workshop</h2>"
            "<span style='color:#b8c4d8'>Apply community mods, inspect the result, "
            "or package your own changes into a shareable .xdelta patch.</span>"
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        apply_box = QWidget()
        apply_box.setStyleSheet("QWidget { background:#293342; border:1px solid #52647c; border-radius:9px; }")
        apply_layout = QVBoxLayout(apply_box)
        apply_layout.addWidget(QLabel("<b style='color:#78c7ff'>1 · APPLY A MOD PATCH</b>"))
        apply_layout.addWidget(QLabel("Choose the .xdelta mod and the exact clean base file it was built for."))
        patch_row = QHBoxLayout()
        self.xdelta_patch_input = QLineEdit()
        self.xdelta_patch_input.setPlaceholderText("Select a community .xdelta / .vcdiff mod")
        patch_btn = QPushButton("Browse mod…")
        patch_btn.clicked.connect(self._browse_xdelta_patch)
        patch_row.addWidget(self.xdelta_patch_input, 1)
        patch_row.addWidget(patch_btn)
        apply_layout.addLayout(patch_row)

        base_row = QHBoxLayout()
        self.xdelta_base_input = QLineEdit()
        self.xdelta_base_input.setPlaceholderText("Clean Pizza Tower data.win required by this mod")
        base_btn = QPushButton("Choose base data.win…")
        base_btn.clicked.connect(lambda: self._browse_xdelta_file(self.xdelta_base_input))
        base_row.addWidget(self.xdelta_base_input, 1)
        base_row.addWidget(base_btn)
        apply_layout.addLayout(base_row)

        self.xdelta_base_status = QLabel("Base compatibility: not checked")
        self.xdelta_base_status.setStyleSheet("color:#f2c879; padding:3px;")
        apply_layout.addWidget(self.xdelta_base_status)
        apply_row = QHBoxLayout()
        self.xdelta_apply_btn = QPushButton("▶  Apply mod and open result in PMT")
        self.xdelta_apply_btn.setStyleSheet("QPushButton { background:#2479a8; font-weight:700; padding:10px; } QPushButton:hover { background:#3294c9; }")
        self.xdelta_apply_btn.clicked.connect(self.apply_xdelta_patch)
        self.xdelta_export_btn = QPushButton("Export patched data.win…")
        self.xdelta_export_btn.clicked.connect(self.export_applied_xdelta_data)
        self.xdelta_export_btn.setEnabled(False)
        apply_row.addWidget(self.xdelta_apply_btn, 2)
        apply_row.addWidget(self.xdelta_export_btn, 1)
        apply_layout.addLayout(apply_row)
        layout.addWidget(apply_box)

        create_box = QWidget()
        create_box.setStyleSheet("QWidget { background:#303044; border:1px solid #625779; border-radius:9px; }")
        create_layout = QVBoxLayout(create_box)
        create_layout.addWidget(QLabel("<b style='color:#c6a6ff'>2 · CREATE YOUR OWN MOD PATCH</b>"))
        create_layout.addWidget(QLabel("The original is the exact base game file. The modified file contains your edits."))
        source_row = QHBoxLayout()
        self.xdelta_source = QLineEdit()
        self.xdelta_source.setPlaceholderText("Original / clean base data.win")
        source_btn = QPushButton("Choose original…")
        source_btn.clicked.connect(lambda: self._browse_xdelta_file(self.xdelta_source))
        source_row.addWidget(self.xdelta_source, 1)
        source_row.addWidget(source_btn)
        create_layout.addLayout(source_row)

        target_row = QHBoxLayout()
        self.xdelta_target = QLineEdit()
        self.xdelta_target.setPlaceholderText("Modified data.win (your edited build)")
        target_btn = QPushButton("Choose modified…")
        target_btn.clicked.connect(lambda: self._browse_xdelta_file(self.xdelta_target))
        target_row.addWidget(self.xdelta_target, 1)
        target_row.addWidget(target_btn)
        create_layout.addLayout(target_row)

        output_row = QHBoxLayout()
        self.xdelta_output = QLineEdit()
        self.xdelta_output.setPlaceholderText("Name your mod, e.g. my_pizza_tower_mod.xdelta")
        output_btn = QPushButton("Save patch as…")
        output_btn.clicked.connect(self._browse_xdelta_output)
        output_row.addWidget(self.xdelta_output, 1)
        output_row.addWidget(output_btn)
        create_layout.addLayout(output_row)

        self.xdelta_create_btn = QPushButton("✦  BUILD .XDELTA MOD")
        self.xdelta_create_btn.setStyleSheet("QPushButton { background:#27875d; font-weight:800; padding:11px; } QPushButton:hover { background:#35a875; }")
        self.xdelta_create_btn.clicked.connect(self.create_xdelta_patch)
        create_layout.addWidget(self.xdelta_create_btn)
        layout.addWidget(create_box)

        self.xdelta_info = QLabel(
            "Tip: PMT writes a small .json compatibility sidecar beside patches it creates. "
            "When present, PMT checks the base file's SHA-256 before applying the patch. "
            "Patches from elsewhere may not include this metadata."
        )
        self.xdelta_info.setWordWrap(True)
        self.xdelta_info.setStyleSheet("color:#aebbd0; padding:8px;")
        layout.addWidget(self.xdelta_info)
        layout.addStretch(1)
        return tab

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    def _browse_xdelta_patch(self):
        filename, _ = QFileDialog.getOpenFileName(
            self, "Open XDelta patch", str(Path.home()),
            "XDelta patches (*.xdelta *.vcdiff);;All files (*)"
        )
        if filename:
            self.xdelta_patch_input.setText(filename)

    def apply_xdelta_patch(self):
        patch = Path(self.xdelta_patch_input.text().strip()).expanduser()
        base = Path(self.xdelta_base_input.text().strip()).expanduser()
        if not patch.is_file() or patch.suffix.lower() not in (".xdelta", ".vcdiff"):
            QMessageBox.warning(self, "Missing patch", "Choose an existing .xdelta patch.")
            return
        if not base.is_file():
            QMessageBox.warning(self, "Missing base file", "Choose the clean data.win required by this patch.")
            return
        try:
            with base.open("rb") as handle:
                if handle.read(4) != b"FORM":
                    raise ValueError("The selected base file does not start with a GameMaker FORM header.")
            base_hash = self._sha256_file(base)
            sidecar = Path(str(patch) + ".json")
            if sidecar.is_file():
                metadata = json.loads(sidecar.read_text(encoding="utf-8"))
                expected = metadata.get("base_sha256")
                if expected and expected.lower() != base_hash.lower():
                    self.xdelta_base_status.setText(
                        "⚠ BASE MISMATCH — this patch was created from a different data.win!"
                    )
                    self.xdelta_base_status.setStyleSheet("color:#ff7777; font-weight:700; padding:3px;")
                    answer = QMessageBox.warning(
                        self, "Wrong base file?",
                        "The selected data.win does NOT match the base file recorded when this patch was created.\n\n"
                        f"Expected SHA-256: {expected}\nSelected SHA-256: {base_hash}\n\n"
                        "Applying it may fail or produce an unexpected game build (for example, a different modded version). Continue anyway?",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                        QMessageBox.StandardButton.No
                    )
                    if answer != QMessageBox.StandardButton.Yes:
                        return
                else:
                    self.xdelta_base_status.setText("✓ Base file matches this patch's recorded SHA-256.")
                    self.xdelta_base_status.setStyleSheet("color:#75d6a0; font-weight:700; padding:3px;")
            else:
                self.xdelta_base_status.setText("ℹ No PMT metadata found; compatibility cannot be verified.")
                self.xdelta_base_status.setStyleSheet("color:#f2c879; padding:3px;")
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            QMessageBox.critical(self, "Cannot inspect base / patch metadata", str(exc))
            return

        executable = shutil.which("xdelta3") or shutil.which("xdelta")
        if not executable:
            QMessageBox.critical(self, "xdelta3 not found", "Install xdelta3 and make sure it is available on PATH.")
            return

        workdir = Path(tempfile.mkdtemp(prefix="pmt_xdelta_"))
        output = workdir / "patched_data.win"
        try:
            completed = subprocess.run(
                [executable, "-d", "-s", str(base), str(patch), str(output)],
                capture_output=True, text=True, timeout=900, check=False
            )
            if completed.returncode != 0 or not output.is_file():
                output.unlink(missing_ok=True)
                detail = (completed.stderr or completed.stdout or "xdelta3 did not produce an output file").strip()
                raise RuntimeError(detail)
            with output.open("rb") as handle:
                if handle.read(4) != b"FORM":
                    raise ValueError("Patch output is not a valid GameMaker FORM data.win.")
            old_temp = self._xdelta_temp_dir
            self._xdelta_temp_dir = workdir
            self._xdelta_base_path = base.resolve()
            self._xdelta_applied_path = output
            self.xdelta_source.setText(str(base.resolve()))
            self.xdelta_target.setText("")
            self.xdelta_export_btn.setEnabled(True)
            self.load_file(output)
            if old_temp and old_temp.exists():
                shutil.rmtree(old_temp, ignore_errors=True)
            self.xdelta_info.setText(
                f"✓ Applied {patch.name}. Reconstructed data.win: {format_bytes(output.stat().st_size)}. "
                "You can now inspect the modded resources or export the reconstructed file."
            )
            self.statusBar().showMessage(f"Applied XDelta patch: {patch.name}")
        except (OSError, subprocess.TimeoutExpired, RuntimeError, ValueError) as exc:
            shutil.rmtree(workdir, ignore_errors=True)
            QMessageBox.critical(self, "Could not apply XDelta patch", str(exc))

    def export_applied_xdelta_data(self):
        if not self._xdelta_applied_path or not self._xdelta_applied_path.is_file():
            QMessageBox.information(self, "No applied patch", "Apply an .xdelta patch first.")
            return
        filename, _ = QFileDialog.getSaveFileName(
            self, "Export patched data.win", "patched_data.win",
            "GameMaker data files (*.win);;All files (*)"
        )
        if not filename:
            return
        destination = Path(filename).expanduser()
        try:
            if destination.resolve() == self._xdelta_base_path:
                raise ValueError("The export must not overwrite the clean vanilla base data.win.")
            shutil.copy2(self._xdelta_applied_path, destination)
            self.xdelta_target.setText(str(destination))
            self.xdelta_info.setText(
                f"Exported {destination.name}. It is now selected as the modified target for patch creation."
            )
            self.statusBar().showMessage(f"Exported patched data.win: {destination}")
        except (OSError, ValueError) as exc:
            QMessageBox.critical(self, "Export failed", str(exc))

    def _browse_xdelta_file(self, field: QLineEdit):
        filename, _ = QFileDialog.getOpenFileName(
            self, "Choose data.win file", str(Path.home()),
            "GameMaker files (*.win *.dat);;All files (*)"
        )
        if filename:
            field.setText(filename)

    def _browse_xdelta_output(self):
        filename, _ = QFileDialog.getSaveFileName(
            self, "Save XDelta Patch", "pizza_tower_changes.xdelta",
            "XDelta patches (*.xdelta);;All files (*)"
        )
        if filename:
            self.xdelta_output.setText(filename)

    def create_xdelta_patch(self):
        source = Path(self.xdelta_source.text().strip()).expanduser()
        target = Path(self.xdelta_target.text().strip()).expanduser()
        output_text = self.xdelta_output.text().strip()
        if not source.is_file() or not target.is_file():
            QMessageBox.warning(self, "Missing input", "Choose an existing original and modified data.win file.")
            return
        if source.resolve() == target.resolve():
            QMessageBox.warning(self, "Invalid input", "Original and modified files must be different.")
            return
        try:
            for label, candidate in (("Original", source), ("Modified", target)):
                with candidate.open("rb") as handle:
                    if handle.read(4) != b"FORM":
                        raise ValueError(f"{label} file is not a GameMaker FORM data.win: {candidate}")
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Invalid GameMaker input", str(exc))
            return
        if not output_text:
            QMessageBox.warning(self, "Missing output", "Choose where to save the .xdelta patch.")
            return
        output = Path(output_text).expanduser()
        if output.suffix.lower() != ".xdelta":
            output = output.with_suffix(".xdelta")
            self.xdelta_output.setText(str(output))
        if output.resolve() in (source.resolve(), target.resolve()):
            QMessageBox.warning(self, "Invalid output", "The patch must not overwrite either input file.")
            return
        if not output.parent.exists():
            QMessageBox.warning(self, "Missing folder", "The selected output folder does not exist.")
            return
        executable = shutil.which("xdelta3") or shutil.which("xdelta")
        if not executable:
            QMessageBox.critical(
                self, "xdelta3 not found",
                "Install xdelta3 and make sure the xdelta3 command is available on PATH."
            )
            return
        self.xdelta_info.setText("Building patch… hashing the exact base and modified files.")
        QApplication.processEvents()
        try:
            source_hash = self._sha256_file(source)
            target_hash = self._sha256_file(target)
            completed = subprocess.run(
                [executable, "-e", "-s", str(source), str(target), str(output)],
                capture_output=True, text=True, timeout=900, check=False
            )
            if completed.returncode != 0 or not output.is_file():
                output.unlink(missing_ok=True)
                detail = (completed.stderr or completed.stdout or "Unknown xdelta error").strip()
                raise RuntimeError(detail)
            metadata = {
                "format": "PMT XDelta compatibility metadata",
                "metadata_version": 1,
                "patch_file": output.name,
                "base_file": source.name,
                "base_size": source.stat().st_size,
                "base_sha256": source_hash,
                "modified_file": target.name,
                "modified_size": target.stat().st_size,
                "modified_sha256": target_hash,
                "created_by": "Pizza Mod Tool"
            }
            sidecar = Path(str(output) + ".json")
            sidecar.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
        except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
            output.unlink(missing_ok=True)
            QMessageBox.critical(self, "Patch creation failed", str(exc))
            return
        self.xdelta_info.setText(
            f"✓ Created {output.name} ({format_bytes(output.stat().st_size)}). "
            f"Base: {source.name} · Modified: {target.name}. "
            f"Compatibility metadata saved as {sidecar.name}."
        )
        self.statusBar().showMessage(f"Created XDelta mod: {output}")

    def run_umt_script(self):
        if not self.result:
            QMessageBox.information(self, "No data file", "Open a Pizza Tower data.win or reconstructed mod first.")
            return
        cli_path, _ = QFileDialog.getOpenFileName(
            self, "Select UndertaleModTool CLI (optional)", str(Path.home()),
            "UTMT CLI (*.dll *.exe);;All files (*)"
        )
        backend = UMTCommand.discover(cli_path or None)
        if backend is None:
            QMessageBox.warning(
                self, "UTMT CLI not found",
                "Install/build the UndertaleModTool Community Edition CLI and select its executable or DLL. "
                "On Linux, a .dll requires the .NET runtime and dotnet on PATH."
            )
            return
        script_name, _ = QFileDialog.getOpenFileName(
            self, "Choose UMT C# script", str(Path.home()),
            "UndertaleModTool scripts (*.csx);;All files (*)"
        )
        if not script_name:
            return
        default_name = f"{self.result.path.stem}_umt_edited.win"
        output_name, _ = QFileDialog.getSaveFileName(
            self, "Save UMT-processed data.win", str(self.result.path.with_name(default_name)),
            "GameMaker data files (*.win);;All files (*)"
        )
        if not output_name:
            return
        try:
            completed = backend.run_script(self.result.path, script_name, output_name)
            self.xdelta_target.setText(str(Path(output_name).resolve()))
            self.load_file(Path(output_name))
            self.xdelta_info.setText(
                f"✓ UMT script completed. Output: {Path(output_name).name}. "
                "The output is selected as the modified target for .xdelta creation."
            )
            self.tabs.setCurrentWidget(self.tabs.widget(4))
            self.statusBar().showMessage("UndertaleModTool script completed successfully.")
            if completed.stdout.strip():
                QMessageBox.information(
                    self, "UMT script completed",
                    f"Saved {output_name}\n\n{completed.stdout[-3500:]}"
                )
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            QMessageBox.critical(self, "UMT script failed", str(exc))

    def _build_menu(self):
        file_menu = self.menuBar().addMenu("&File")
        open_action = QAction("&Open data.win…", self)
        open_action.setShortcut("Ctrl+O")
        open_action.triggered.connect(self.open_dialog)
        file_menu.addAction(open_action)

        save_action = QAction("&Save Edited data.win As…", self)
        save_action.setShortcut("Ctrl+Shift+S")
        save_action.triggered.connect(self.save_edited_data_win)
        file_menu.addAction(save_action)

        umt_action = QAction("Run UMT script on current data.win…", self)
        umt_action.setToolTip("Use UndertaleModTool's serializer/compiler through its CLI")
        umt_action.triggered.connect(self.run_umt_script)
        file_menu.addAction(umt_action)

        exit_action = QAction("E&xit", self)
        exit_action.setShortcut("Ctrl+Q")
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)

    # -----------------------------------------------------------------------
    # File Loading & Populating Views
    # -----------------------------------------------------------------------

    def open_dialog(self):
        filename, _ = QFileDialog.getOpenFileName(
            self,
            "Open Pizza Tower data.win",
            str(Path.home()),
            "GameMaker data files (data.win *.win);;All files (*)"
        )
        if filename:
            self.load_file(Path(filename))

    def load_file(self, path: Path):
        try:
            result = scan_data_win(path)
        except DataWinError as exc:
            QMessageBox.critical(self, "Could not open data.win", str(exc))
            return

        self.result = result
        self.page_images.clear()
        self.sprite_pixmaps.clear()
        self.sprite_origins.clear()
        self._texture_jobs.clear()
        self._selected_sprite_index = None
        self.path_label.setText(
            f"{path} ({format_bytes(result.file_size)} | "
            f"{len(result.rooms)} Rooms, {len(result.sprites)} Sprites, "
            f"{len(result.texture_pages)} TXTR Pages, {len(result.texture_page_items)} Atlas Entries, {len(result.code_entries)} Scripts)"
        )

        # Populate Chunks table
        self.table.setRowCount(0)
        for chunk in result.chunks:
            row = self.table.rowCount()
            self.table.insertRow(row)
            values = [
                chunk.name,
                f"0x{chunk.offset:X}",
                f"{chunk.size:,} ({format_bytes(chunk.size)})",
                f"0x{chunk.data_offset:X}",
            ]
            for col, val in enumerate(values):
                item = QTableWidgetItem(val)
                if col in (1, 2, 3):
                    item.setTextAlignment(
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                    )
                self.table.setItem(row, col, item)

        self.summary.setText(
            f"<b>{path.name}</b> — {format_bytes(result.file_size)} — "
            f"{len(result.chunks)} chunks found."
        )

        # Populate Rooms, Objects, Sprites, Textures, Scripts
        self.filter_rooms()
        self.filter_objects()
        self._build_sprite_preview_pixmaps()
        self.filter_sprites()
        self.filter_scripts()

        self.texture_list.clear()
        if result.texture_pages:
            for page in result.texture_pages:
                suffix = f" — {page.warning}" if page.warning else ""
                self.texture_list.addItem(
                    f"TXTR Page #{page.index} ({page.width}x{page.height}, {page.format}){suffix}"
                )
        else:
            for tex in result.textures:
                self.texture_list.addItem(f"Embedded PNG #{tex.index} ({tex.width}x{tex.height})")

        if result.rooms:
            self.room_list.setCurrentRow(0)
        if self.texture_list.count():
            self.texture_list.setCurrentRow(0)
        if result.chunks:
            self.table.selectRow(0)

        self.statusBar().showMessage(f"Loaded {path.name} successfully.")

    def save_edited_data_win(self):
        if not self.result:
            QMessageBox.information(self, "No data.win", "Open a data.win file first.")
            return
        if not self.result.original_instance_offsets:
            QMessageBox.information(
                self, "No supported room instances",
                "This file has no room instances with verified writable record offsets."
            )
            return
        filename, _ = QFileDialog.getSaveFileName(
            self, "Save Edited data.win", f"{self.result.path.stem}_edited.win",
            "GameMaker data files (*.win);;All files (*)"
        )
        if not filename:
            return
        destination = Path(filename).expanduser()
        instances = []
        for room in self.result.rooms:
            for instance in room.instances:
                if instance.source_offset is None and not instance.nonexistent:
                    QMessageBox.warning(
                        self, "Cannot serialize this room edit",
                        "This room contains a newly added or unsupported instance. "
                        "The current writer only saves position changes for existing parsed instances."
                    )
                    return
                if instance.source_offset is not None:
                    instances.append((instance.source_offset, instance.x, instance.y))
        try:
            count = write_room_instance_positions(
                self.result.path, destination, instances,
                self.result.original_instance_offsets
            )
            self.xdelta_target.setText(str(destination))
            self.xdelta_info.setText(
                f"Saved {destination.name}: updated X/Y for {count} existing room instances. "
                "The file is selected as the modified target for XDelta export."
            )
            self.statusBar().showMessage(
                f"Saved {destination.name} with {count} room-instance position(s)."
            )
            QMessageBox.information(
                self, "data.win saved",
                f"Saved {destination}\n\nUpdated {count} existing room-instance position(s). "
                "You can now use this file as the modified input in the XDelta tab."
            )
        except (OSError, ValueError) as exc:
            QMessageBox.critical(self, "Could not save data.win", str(exc))

    # -----------------------------------------------------------------------
    # Room Editor Actions
    # -----------------------------------------------------------------------

    def filter_rooms(self):
        self.room_list.clear()
        if not self.result:
            return
        query = self.room_search.text().strip().lower()
        for room in self.result.rooms:
            if not query or query in room.name.lower():
                item = QListWidgetItem(f"{room.name} ({room.width}x{room.height})")
                item.setData(Qt.ItemDataRole.UserRole, room)
                self.room_list.addItem(item)

    def filter_objects(self):
        self.object_list.clear()
        if not self.result:
            return
        query = self.obj_search.text().strip().lower()
        for idx, name in enumerate(self.result.objects):
            if not query or query in name.lower():
                item = QListWidgetItem(name)
                item.setData(Qt.ItemDataRole.UserRole, (idx, name))
                self.object_list.addItem(item)

    def on_room_selected(self, row: int):
        if row < 0:
            return
        item = self.room_list.item(row)
        if not item:
            return
        self.current_room = item.data(Qt.ItemDataRole.UserRole)
        self.refresh_room_canvas()

    def refresh_room_canvas(self):
        self._room_render_generation += 1
        generation = self._room_render_generation
        self._room_batch_scheduled = False
        self._room_render_queue = []
        self.room_scene.clear()
        if not self.current_room:
            return

        room = self.current_room
        grid = self.grid_spin.value()
        bounds = QGraphicsRectItem(0, 0, room.width, room.height)
        bounds.setPen(QPen(QColor("#FF9900"), 2))
        bounds.setBrush(QColor("#14141A"))
        self.room_scene.addItem(bounds)

        if self.show_grid_chk.isChecked() and grid >= 8:
            grid_pen = QPen(QColor(255, 255, 255, 18), 1)
            for x in range(0, room.width + 1, grid):
                self.room_scene.addLine(x, 0, x, room.height, grid_pen)
            for y in range(0, room.height + 1, grid):
                self.room_scene.addLine(0, y, room.width, y, grid_pen)

        # Resolve the sprite set before painting; page decoding is requested once
        # per page and shared by every instance that references it.
        self._room_render_queue = list(room.instances)
        self.room_scene.setSceneRect(-64, -64, room.width + 128, room.height + 128)
        self.room_info_label.setText(
            f"<b>{room.name}</b> — {room.width}×{room.height}px — "
            f"{len(room.instances)} object(s), {len(room.layers)} layer(s) — rendering…"
        )
        QTimer.singleShot(0, lambda g=generation: self._render_room_batch(g))

    def _render_room_batch(self, generation):
        if generation != self._room_render_generation or not self.current_room:
            return
        self._room_batch_scheduled = True
        grid = self.grid_spin.value()
        batch = self._room_render_queue[:self._room_batch_size]
        del self._room_render_queue[:len(batch)]
        for inst in batch:
            sprite = self._get_sprite_pixmap(inst.sprite_name)
            origin = self.sprite_origins.get(inst.sprite_name, (0, 0))
            box = DraggableObjectItem(
                inst, grid_size=grid, on_select=self.on_instance_selected,
                on_context_menu=self.on_instance_context_menu,
                sprite_pixmap=sprite, origin_x=origin[0], origin_y=origin[1]
            )
            self.room_scene.addItem(box)
        if self._room_render_queue:
            QTimer.singleShot(0, lambda g=generation: self._render_room_batch(g))
        else:
            self._room_batch_scheduled = False
            self.room_info_label.setText(
                f"<b>{self.current_room.name}</b> — {self.current_room.width}×{self.current_room.height}px — "
                f"{len(self.current_room.instances)} object(s), {len(self.current_room.layers)} layer(s)"
            )
            # Once every needed page has finished decoding, repaint once with
            # the real sprite pixmaps instead of leaving temporary placeholders.
            if not self._texture_jobs and any(
                inst.sprite_name and self._get_sprite_pixmap(inst.sprite_name) is None
                for inst in self.current_room.instances
            ):
                return

    def on_instance_selected(self, inst: RoomInstance):
        self.inst_inspector_label.setText(
            f"Selected Instance: <b>{inst.object_name}</b> | ID: {inst.inst_id} | "
            f"X: {inst.x}, Y: {inst.y}"
        )

    def place_selected_object_at(self, position: QPointF):
        if not self.current_room:
            return
        item = self.object_list.currentItem()
        if not item:
            self.statusBar().showMessage("Select an object in the Object Palette, then left-click the room to place it.")
            return
        obj_idx, obj_name = item.data(Qt.ItemDataRole.UserRole)
        grid = self.grid_spin.value()
        x = int(round(position.x() / grid) * grid)
        y = int(round(position.y() / grid) * grid)
        self._next_instance_id = max(self._next_instance_id + 1, 100000 + len(self.current_room.instances) + 1)
        inst = RoomInstance(inst_id=self._next_instance_id, object_index=obj_idx, object_name=obj_name, x=x, y=y)
        self.current_room.instances.append(inst)
        self.refresh_room_canvas()
        self.statusBar().showMessage(f"Placed {obj_name} in {self.current_room.name} at ({x}, {y}).")

    def place_selected_object(self):
        if not self.current_room:
            QMessageBox.information(self, "No Room Selected", "Please select a room first.")
            return
        item = self.object_list.currentItem()
        if not item:
            QMessageBox.information(
                self, "No Object Selected", "Select an object from the Object Palette."
            )
            return

        obj_idx, obj_name = item.data(Qt.ItemDataRole.UserRole)
        self._next_instance_id = max(self._next_instance_id + 1, 100000 + len(self.current_room.instances) + 1)
        new_id = self._next_instance_id
        inst = RoomInstance(
            inst_id=new_id,
            object_index=obj_idx,
            object_name=obj_name,
            x=64,
            y=64,
        )
        self.current_room.instances.append(inst)
        self.refresh_room_canvas()
        self.statusBar().showMessage(f"Placed {obj_name} in {self.current_room.name} at (64, 64).")


    def on_instance_context_menu(self, inst: RoomInstance, action: str):
        if action == "Delete Object":
            answer = QMessageBox.question(self, "Delete room instance", f"Delete {inst.object_name} (instance {inst.inst_id}) from this room?")
            if answer == QMessageBox.StandardButton.Yes:
                self.current_room.instances = [item for item in self.current_room.instances if item is not inst]
                self.refresh_room_canvas()
        elif action == "Edit Object…":
            x, ok_x = QInputDialog.getInt(self, "Edit Object", "X position:", inst.x, -100000, 100000)
            if not ok_x:
                return
            y, ok_y = QInputDialog.getInt(self, "Edit Object", "Y position:", inst.y, -100000, 100000)
            if ok_y:
                inst.x, inst.y = x, y
                self.refresh_room_canvas()
        elif action == "Add / Edit Script…":
            default = f"gml_Object_{inst.object_name}_Create_0"
            name, ok = QInputDialog.getText(self, "Object Script", "Script/event name:", text=default)
            if ok and name.strip():
                clean = name.strip()
                if clean not in self.custom_scripts:
                    self.custom_scripts[clean] = f"// Script attached to {inst.object_name}\n// Select the appropriate event when integrating this script.\n"
                self.filter_scripts()
                for i in range(self.script_list.count()):
                    item = self.script_list.item(i)
                    if item.data(Qt.ItemDataRole.UserRole) == ("custom", clean):
                        self.script_list.setCurrentItem(item)
                        self.tabs.setCurrentIndex(2)
                        break
        elif action == "Edit Object Sprite…":
            if not self.result or not self.result.sprites:
                QMessageBox.information(self, "No Sprites", "No sprite names were parsed from SPRT yet.")
                return
            selected, ok = QInputDialog.getItem(self, "Edit Object Sprite", f"Choose sprite for {inst.object_name}:", self.result.sprites, 0, False)
            if ok:
                inst.sprite_name = selected
                self.statusBar().showMessage(f"Preview override for {inst.object_name}: {selected} (session preview only; not written into data.win).")

    def show_music_browser(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Music & Soundbank Browser")
        dialog.resize(760, 560)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel("<b>Music resources and FMOD banks near the loaded data.win</b>"))
        listing = QListWidget()
        layout.addWidget(listing, 1)
        found = 0
        if self.result:
            for name in self.result.sound_entries:
                listing.addItem(QListWidgetItem(f"[data.win / SOND] {name}"))
                found += 1

            root = self.result.path.parent
            audio_exts = {".ogg", ".mp3", ".wav", ".flac", ".opus", ".wem", ".bank",
                          ".bnk", ".m4a", ".mid", ".midi"}
            seen = set()
            try:
                bank_paths = find_bank_files(self.result.path)
            except OSError:
                bank_paths = []
            candidates = []
            # Keep loose audio discovery shallow; the dedicated bank finder handles
            # nested .bank files with explicit depth/file-count limits.
            for folder in (root, root / "sound"):
                if not folder.is_dir():
                    continue
                try:
                    candidates.extend(
                        path for path in folder.iterdir()
                        if path.is_file() and path.suffix.lower() in audio_exts
                    )
                except OSError:
                    pass
            by_path = {str(path.resolve()): path for path in candidates}
            for path in bank_paths:
                by_path[str(path.resolve())] = path

            for candidate in sorted(by_path.values(), key=lambda p: str(p).casefold()):
                resolved = str(candidate.resolve())
                if resolved in seen:
                    continue
                seen.add(resolved)
                try:
                    size = format_bytes(candidate.stat().st_size)
                except OSError:
                    size = "size unavailable"
                relative = candidate.relative_to(root) if candidate.is_relative_to(root) else candidate
                listing.addItem(QListWidgetItem(f"[{relative.parent}] {candidate.name} — {size}"))
                found += 1
                if candidate.suffix.lower() == ".bank":
                    bank = inspect_fmod_bank(candidate)
                    if bank["valid"]:
                        listing.addItem(QListWidgetItem(f"    FMOD bank metadata — {len(bank['chunks'])} chunks"))
                        for tag, length, offset in bank["chunks"]:
                            listing.addItem(QListWidgetItem(
                                f"      {tag}: {format_bytes(length)} at 0x{offset:X}"
                            ))
                        for value in bank["strings"][:100]:
                            listing.addItem(QListWidgetItem(f"      • {value}"))
                        for warning in bank.get("warnings", []):
                            listing.addItem(QListWidgetItem(f"      ! {warning}"))
                    else:
                        detail = bank.get("error") or "; ".join(bank.get("warnings", []))
                        listing.addItem(QListWidgetItem(f"    Bank inspection: {detail or 'unrecognized bank format'}"))
        if not found:
            listing.addItem("No named SOND entries or supported audio/soundbank files found.")
            listing.addItem("Searched the data.win directory and its subfolders (including sound/).")
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(dialog.accept)
        layout.addWidget(close_btn)
        dialog.exec()

    def export_room_json(self):
        if not self.current_room:
            return
        out_path, _ = QFileDialog.getSaveFileName(
            self,
            "Export Room Layout JSON",
            f"{self.current_room.name}.json",
            "JSON files (*.json)"
        )
        if not out_path:
            return
        payload = {
            "room_name": self.current_room.name,
            "width": self.current_room.width,
            "height": self.current_room.height,
            "instances": [
                {
                    "id": i.inst_id,
                    "object": i.object_name,
                    "x": i.x,
                    "y": i.y,
                }
                for i in self.current_room.instances
            ],
        }
        Path(out_path).write_text(json.dumps(payload, indent=2), encoding="utf-8")
        self.statusBar().showMessage(f"Exported room layout to {out_path}")

    # -----------------------------------------------------------------------
    # Textures & Sprites Actions
    # -----------------------------------------------------------------------

    def filter_sprites(self):
        self.sprite_list.clear()
        if not self.result:
            return
        query = self.sprite_search.text().strip().lower()
        for index, sprite in enumerate(self.result.sprite_resources):
            name = sprite.name
            if not query or query in name.lower():
                item = QListWidgetItem(name)
                item.setData(Qt.ItemDataRole.UserRole, index)
                self.sprite_list.addItem(item)

    def _get_texture_page_image(self, page_index: int):
        if not self.result or page_index < 0 or page_index >= len(self.result.texture_pages):
            return None
        return self.page_images.get(page_index)

    def _request_texture_page_image(self, page_index: int):
        if (not self.result or page_index < 0 or
                page_index >= len(self.result.texture_pages) or
                page_index in self.page_images or page_index in self._texture_jobs):
            return
        page = self.result.texture_pages[page_index]
        worker = TextureDecodeWorker(
            page_index, self.result.path, page.file_offset, page.block_size,
            bool(self.result.game_version and self.result.game_version.gm2022_5)
        )
        worker.signals.completed.connect(self._on_texture_page_decoded)
        self._texture_jobs[page_index] = worker
        QThreadPool.globalInstance().start(worker)

    def _on_texture_page_decoded(self, worker, page_index, image, fmt, error):
        # Ignore late results from a previous data.win after the user opens another file.
        if self._texture_jobs.get(page_index) is not worker:
            return
        self._texture_jobs.pop(page_index, None)
        if not self.result or not (0 <= page_index < len(self.result.texture_pages)):
            return
        page = self.result.texture_pages[page_index]
        if error:
            page.warning = error
        elif not image.isNull():
            page.width, page.height, page.format = image.width(), image.height(), fmt
            # Keep decoded pages for this loaded data.win: repeated sprite and
            # room previews never decompress the same page again.
            self.page_images[page_index] = image
            selected_row = self.texture_list.currentRow() if hasattr(self, "texture_list") else -1
            if selected_row == page_index:
                self.on_texture_selected(selected_row)
            if self._selected_sprite_index is not None:
                self._render_selected_sprite_preview()
        if (not error and self.current_room and not self._room_render_queue and
                not self._room_batch_scheduled and not self._texture_jobs):
            self.refresh_room_canvas()

    def _get_sprite_pixmap(self, sprite_name: str):
        if not self.result or not sprite_name:
            return None
        sprite = self.sprite_resource_by_name.get(sprite_name)
        if sprite is None or not sprite.frames:
            return None
        cache_key = sprite.index
        if cache_key in self.sprite_pixmaps:
            return self.sprite_pixmaps[cache_key]
        frame = sprite.frames[0]
        page_image = self._get_texture_page_image(frame.texture_page_id)
        if page_image is None:
            page = self.result.texture_pages[frame.texture_page_id]
            if not page.warning:
                self._request_texture_page_image(frame.texture_page_id)
            return None
        bw, bh = max(1, frame.bounding_width), max(1, frame.bounding_height)
        canvas = QImage(bw, bh, QImage.Format.Format_ARGB32)
        canvas.fill(Qt.GlobalColor.transparent)
        painter = QPainter(canvas)
        painter.drawImage(
            QRectF(frame.target_x, frame.target_y, frame.target_width, frame.target_height),
            page_image,
            QRectF(frame.source_x, frame.source_y, frame.source_width, frame.source_height)
        )
        painter.end()
        pixmap = QPixmap.fromImage(canvas)
        self.sprite_pixmaps[cache_key] = pixmap
        self.sprite_origins[sprite_name] = (sprite.origin_x, sprite.origin_y)
        return pixmap

    def on_texture_selected(self, row: int):
        if not self.result or row < 0:
            return
        self.texture_scene.clear()
        if self.result.texture_pages:
            if row >= len(self.result.texture_pages):
                return
            page = self.result.texture_pages[row]
            image = self._get_texture_page_image(row)
            if image is None:
                self.texture_meta_label.setText(
                    f"<b>TXTR Page #{page.index}</b> — {page.warning or 'Decoding in background…'}"
                )
                self._request_texture_page_image(row)
                return
            pixmap = QPixmap.fromImage(image)
            self.texture_scene.addPixmap(pixmap)
            self.texture_scene.setSceneRect(QRectF(pixmap.rect()))
            self.texture_meta_label.setText(
                f"<b>TXTR Page #{page.index}</b> — {page.width}×{page.height}px — "
                f"{page.format} — {format_bytes(page.block_size)} at 0x{page.file_offset:X}"
            )
            return
        if row >= len(self.result.textures):
            return
        tex = self.result.textures[row]
        try:
            with self.result.path.open("rb") as f:
                f.seek(tex.file_offset)
                png_bytes = f.read(tex.size)
        except OSError as exc:
            self.texture_meta_label.setText(f"Failed to read texture: {exc}")
            return
        image = QImage.fromData(png_bytes, "PNG")
        if image.isNull():
            self.texture_meta_label.setText("Could not decode PNG data for this texture.")
            return
        pixmap = QPixmap.fromImage(image)
        self.texture_scene.addPixmap(pixmap)
        self.texture_scene.setSceneRect(QRectF(pixmap.rect()))
        self.texture_meta_label.setText(
            f"<b>Embedded PNG #{tex.index}</b> — {pixmap.width()}×{pixmap.height()}px "
            f"({format_bytes(tex.size)}) at offset 0x{tex.file_offset:X}"
        )

    def _build_sprite_preview_pixmaps(self):
        # Build lookup tables only. TXTR decode and sprite reconstruction are lazy.
        self.sprite_pixmaps.clear()
        self.sprite_origins.clear()
        self.page_images.clear()
        self._texture_jobs.clear()
        self.sprite_resource_by_name = {
            sprite.name: sprite for sprite in self.result.sprite_resources
        } if self.result else {}

    def on_sprite_selected(self, row: int):
        if not self.result or row < 0:
            self._selected_sprite_index = None
            return
        item = self.sprite_list.item(row)
        if item is None:
            return
        sprite_index = item.data(Qt.ItemDataRole.UserRole)
        if sprite_index is None or not (0 <= sprite_index < len(self.result.sprite_resources)):
            return
        self._selected_sprite_index = sprite_index
        self._render_selected_sprite_preview()

    def _render_selected_sprite_preview(self):
        if not self.result or self._selected_sprite_index is None:
            return
        sprite = self.result.sprite_resources[self._selected_sprite_index]
        pixmap = self._get_sprite_pixmap(sprite.name)
        self.texture_scene.clear()
        if pixmap is not None:
            self.texture_scene.addPixmap(pixmap)
            self.texture_scene.setSceneRect(QRectF(pixmap.rect()))
            self.texture_meta_label.setText(
                f"<b>{sprite.name}</b> — {sprite.width}×{sprite.height}px — "
                f"{len(sprite.frames)} frame(s), origin ({sprite.origin_x}, {sprite.origin_y})"
            )
        elif sprite.frames:
            self.texture_meta_label.setText(
                f"<b>{sprite.name}</b> — decoding TXTR page {sprite.frames[0].texture_page_id}…"
            )
        else:
            self.texture_meta_label.setText(
                f"<b>{sprite.name}</b> — {sprite.width}×{sprite.height}px — "
                f"No renderable frame (special type {sprite.sprite_type} or missing TXTR page)."
            )

    def export_all_textures(self):
        if not self.result or (not self.result.texture_pages and not self.result.textures):
            QMessageBox.information(self, "No Textures", "No TXTR pages or standalone PNG images were found.")
            return
        out_dir = QFileDialog.getExistingDirectory(
            self, "Choose Folder for Exported Textures", str(self.result.path.parent)
        )
        if not out_dir:
            return
        folder = Path(out_dir)
        exported, errors = 0, []
        if self.result.texture_pages:
            for page in self.result.texture_pages:
                image = self._get_texture_page_image(page.index)
                if image is None:
                    errors.append(f"TXTR page {page.index}: {page.warning or 'unsupported format'}")
                    continue
                target = folder / f"txtr_page_{page.index:04d}.png"
                if image.save(str(target), "PNG"):
                    exported += 1
                else:
                    errors.append(f"TXTR page {page.index}: PNG save failed")
                self.page_images.pop(page.index, None)
        else:
            for tex in self.result.textures:
                try:
                    with self.result.path.open("rb") as source:
                        source.seek(tex.file_offset)
                        data = source.read(tex.size)
                    (folder / f"embedded_png_{tex.index:04d}_{tex.width}x{tex.height}.png").write_bytes(data)
                    exported += 1
                except OSError as exc:
                    errors.append(f"PNG #{tex.index}: {exc}")
        message = f"Exported {exported} texture image(s) to:\n{folder}"
        if errors:
            message += "\n\nSkipped / errors:\n" + "\n".join(errors[:20])
        QMessageBox.information(self, "Texture Export Complete", message)
        self.statusBar().showMessage(f"Exported {exported} texture image(s).")

    def export_selected_texture(self):
        row = self.texture_list.currentRow()
        if not self.result or row < 0:
            return
        out_path, _ = QFileDialog.getSaveFileName(
            self, "Export Texture PNG", f"pizza_tower_txtr_{row}.png", "PNG Images (*.png)"
        )
        if not out_path:
            return
        if self.result.texture_pages:
            if row >= len(self.result.texture_pages):
                return
            image = self._get_texture_page_image(row)
            if image is None or not image.save(out_path, "PNG"):
                QMessageBox.warning(self, "Texture Export Failed", self.result.texture_pages[row].warning or "Could not decode this page.")
                return
        else:
            if row >= len(self.result.textures):
                return
            tex = self.result.textures[row]
            with self.result.path.open("rb") as f:
                f.seek(tex.file_offset)
                Path(out_path).write_bytes(f.read(tex.size))
        self.statusBar().showMessage(f"Saved texture to {out_path}")

    # -----------------------------------------------------------------------
    # GML Script Editor Actions
    # -----------------------------------------------------------------------

    def filter_scripts(self):
        self.script_list.clear()
        query = self.script_search.text().strip().lower()

        for name in self.custom_scripts:
            if not query or query in name.lower():
                item = QListWidgetItem(f"[Custom] {name}")
                item.setData(Qt.ItemDataRole.UserRole, ("custom", name))
                self.script_list.addItem(item)

        if self.result:
            for name in self.result.code_entries:
                if not query or query in name.lower():
                    item = QListWidgetItem(name)
                    item.setData(Qt.ItemDataRole.UserRole, ("datawin", name))
                    self.script_list.addItem(item)

    def on_script_selected(self, current: QListWidgetItem | None, _previous):
        if not current:
            return
        kind, name = current.data(Qt.ItemDataRole.UserRole)
        self.script_header_label.setText(f"<b>Editing:</b> {name}")
        if kind == "custom":
            self.gml_editor.setPlainText(self.custom_scripts.get(name, ""))
        else:
            detail = self.result.code_details.get(name, {}) if self.result else {}
            raw = detail.get("bytecode", b"")
            if raw:
                header = (
                    f"// COMPILED GAMEMAKER BYTECODE — {name}\n"
                    f"// {detail.get('length', 0)} bytes | locals={detail.get('locals', 0)} | args={detail.get('arguments', 0)}\n"
                    f"// Offset: 0x{detail.get('bytecode_offset', 0):X}\n"
                    "// Actual compiled payload, not reconstructed GML source.\n"
                    "// VM instruction disassembly follows; this is not reconstructed source-level GML.\n\n"
                )
                vm_version = detail.get("bytecode_version", 0)
                decoded = disassemble_gml_bytecode(raw, vm_version)
                header += f"// Detected format: {detail.get('game_version', 'unknown')}\n\n"
                self.gml_editor.setPlainText(header + decoded)
            else:
                self.gml_editor.setPlainText(
                    f"// {name}\n"
                    "// No safely resolved bytecode payload was found.\n"
                    f"// Parser status: {detail.get('status', 'CODE metadata unavailable')}\n"
                    "// A CODE entry name is not the script source.\n"
                )

    def on_gml_text_changed(self):
        current = self.script_list.currentItem()
        if not current:
            return
        kind, name = current.data(Qt.ItemDataRole.UserRole)
        if kind == 'custom':
            self.custom_scripts[name] = self.gml_editor.toPlainText()

    def create_new_script(self):
        name, ok = QInputDialog.getText(
            self,
            "New GML Script",
            "Enter script name (e.g. gml_GlobalScript_scr_custom_move):"
        )
        if ok and name.strip():
            clean = name.strip()
            self.custom_scripts[clean] = f"// {clean}\n"
            self.filter_scripts()

    def export_current_gml(self):
        current = self.script_list.currentItem()
        default_name = "custom_script.gml"
        if current:
            _kind, name = current.data(Qt.ItemDataRole.UserRole)
            default_name = f"{name.replace(' ', '_')}.gml"

        out_path, _ = QFileDialog.getSaveFileName(
            self,
            "Export GML Script",
            default_name,
            "GameMaker Language (*.gml);;All files (*)"
        )
        if out_path:
            Path(out_path).write_text(self.gml_editor.toPlainText(), encoding="utf-8")
            self.statusBar().showMessage(f"Exported GML script to {out_path}")

    # -----------------------------------------------------------------------
    # Raw Chunk Hex Preview
    # -----------------------------------------------------------------------

    def show_selected_chunk(self):
        if self.result is None:
            return
        row = self.table.currentRow()
        if row < 0 or row >= len(self.result.chunks):
            return

        chunk = self.result.chunks[row]
        try:
            with self.result.path.open("rb") as file:
                file.seek(chunk.data_offset)
                preview = file.read(min(chunk.size, 128))
        except OSError as exc:
            self.details.setPlainText(f"Could not read chunk preview: {exc}")
            return

        hex_lines = []
        for start in range(0, len(preview), 16):
            part = preview[start:start + 16]
            hex_part = " ".join(f"{byte:02X}" for byte in part)
            ascii_part = "".join(chr(byte) if 32 <= byte <= 126 else "." for byte in part)
            hex_lines.append(f"{start:04X}  {hex_part:<47}  {ascii_part}")

        self.details.setPlainText(
            f"Chunk: {chunk.name}\n"
            f"Header offset: 0x{chunk.offset:X}\n"
            f"Payload offset: 0x{chunk.data_offset:X}\n"
            f"Payload size: {chunk.size:,} bytes ({format_bytes(chunk.size)})\n\n"
            f"First {len(preview)} payload byte(s):\n"
            + ("\n".join(hex_lines) if hex_lines else "(empty chunk)")
        )


def main():
    app = QApplication(sys.argv)
    window = PizzaModTool()
    window.show()

    if len(sys.argv) > 1:
        candidate = Path(sys.argv[1]).expanduser()
        if candidate.is_file():
            window.load_file(candidate)

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
