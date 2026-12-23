# PMT
A lightweight tool for inspecting, exploring, and modifying Pizza Tower game files, with user-friendly interfaces and advanced raw byte inspection capabilities.


## Asset pipeline work

PMT now has a shared `gm_asset_pipeline.py` module for bounded asset inspection:

- FMOD `.bank` inspection uses a memory map rather than reading the entire bank into a second in-memory copy.
- The `TPAG` pointer list is parsed as 22-byte records containing source position/size, target position/size, bounding size, and texture-page ID, with bounds checks and warnings.
- TPAG regression tests cover valid records, invalid pointers, and impossible pointer counts (`python -m unittest discover -s tests`).
- Compiled GML payloads have a reusable byte/word inspection formatter. This is **not** presented as reconstructed GML source.
- FMOD `.bank` discovery searches nested folders beside `data.win`, with depth and file-count limits.

### Experimental binary serialization layer

A new `gm_serialization.py` module provides layout-driven primitives for the four requested writeback areas:

- **Room instances:** rebuild count/pointer tables and layer instance-ID arrays, including growth and shrinkage.
- **Textures:** append an encoded texture blob and update its pointer and size fields.
- **GML / CODE:** append compiler-produced bytecode and update its pointer and size fields.
- **Sprites / objects:** append a serialized resource record and update its resource pointer.
- **FORM assembly:** rebuild top-level chunk framing and container/chunk sizes.

These are deliberately low-level building blocks, **not yet end-to-end Pizza Tower serializers**. They require verified version-specific offsets, record encoders, and relocation maps from the resource parser. Rebuilding a table or appending a blob can move later data; every affected pointer must be repaired before the resulting file is safe to load. The current UI does not yet call these experimental APIs, and they must not be used to write a real Pizza Tower `data.win` without a validated layout profile. Tests use synthetic payloads only.

### Current limitations

The integrated pipeline is still being developed. Version-aware serializers must connect the experimental primitives to parsed `ROOM`, `TXTR`, `CODE`, `SPRT`, and `OBJT` structures and repair all affected pointers. VM-version-aware GML compilation/decompilation, special sprite variants, external texture groups, and broader room-layer support also need format-specific work and real game-file fixtures. PMT should report unsupported variants rather than silently treating guessed offsets as valid resources.

### XDelta patch export

PMT includes a dedicated **XDelta Patch** tab. Select the clean/original file,
the modified file, and an output `.xdelta` path, then choose **Convert changes
into .xdelta**. Patch generation invokes the external `xdelta3` command-line
program (`xdelta3 -e -s original modified patch.xdelta`); install it separately
and make sure it is available on `PATH`.

PMT can apply an existing patch from the clean base file, load the reconstructed
`data.win`, and export the patched file. The File menu also provides
**Save Edited data.win As…**. The current guarded writer serializes position
changes (X/Y) for existing parsed GMS2 room instances and preserves all other
bytes. It refuses to overwrite the source file and refuses to save when room
instances have been added or deleted, because those operations require rebuilding
the version-specific room pointer and layer-ID arrays. The saved file is
automatically selected as the modified input for XDelta export.

This is real binary writeback for the supported room-position operation, not a
complete GameMaker serializer. Scale/rotation edits, adding/deleting instances,
sprite/object resource reassignment, texture replacement, and GML source editing
are not yet wired into the UI's save path. The CODE view is bytecode disassembly,
not reconstructed GML source, so editing that text cannot be compiled back into
CODE. Unsupported edits are deliberately rejected rather than silently producing
a potentially corrupt game file.


## Resource parsing and previews

The shared parser now follows the GameMaker resource references used by the
vanilla Pizza Tower data file:

- **GML / CODE:** reads the VM bytecode version from GEN8 and disassembles
  bytecode 15–17 instructions with operand-aware decoding. This is a VM
  disassembly, not a source-level GML decompiler; unsupported VM versions stay
  labeled as raw compiled payloads.
- **SPRT → TPAG:** reads sprite dimensions, origins, special-sprite metadata,
  and normal/vector frame pointers, then resolves each frame to its TPAG atlas
  rectangle.
- **TXTR:** reads version-gated texture records and decodes GameMaker's
  `2zoq` BZip2+QOI / `fioq` QOI formats. Page decoding is lazy: PMT reads page
  metadata at load time and only decompresses pages when previewed, used by a
  room sprite, or exported. PNG pages are also supported. DDS pages are
  identified but are not yet rendered by PMT.
- **OBJT → SPRT:** resolves each object's sprite resource ID to its SPRT entry.
- **ROOM layers:** reads GMS2 room GameObjects, layer records, and instance-ID
  arrays, then resolves the IDs back to object instances and their sprite names.

Special SWF/Spine sprite payloads, nonstandard external texture groups, full
GMS2 asset/tile-layer rendering, and source-level GML reconstruction remain
outside this parser pass. Room previews draw the first available normal sprite
frame and apply parsed instance position, scale, and rotation. Unsupported or
missing sprite frames fall back to the placeholder box; unresolved layer IDs
are preserved as explicit missing-instance placeholders.

### Parser and serializer regression tests

Run locally with:

```bash
python -m unittest discover -s tests -v
python -m py_compile pizzamodtool.py gm_asset_pipeline.py gm_serialization.py
```

GitHub Actions runs the same checks on pushes and pull requests.


## Safe editing primitives (experimental)

`gm_editing.py` adds profile-driven binary edit helpers with regression tests:

- FMOD bank chunk listing and verbatim chunk export for inspection; same-size chunk payload replacement only.
- TXTR blob append-and-pointer update for callers with verified record offsets.
- Fixed-width SPRT dimension/origin and TPAG atlas-rectangle edits.
- GMS2 instance record encoding and room GameObjects pointer-list rebuilds, including adding/removing instance IDs.
- Fixed-count layer instance-ID updates.

These helpers are **not yet a complete end-to-end editor workflow**. In particular, bank chunk export is not decoding individual audio samples, changing bank chunk sizes is rejected, and variable-size layer record rebuilding is not implemented. The room pointer-list helper does not itself rebuild layer records; callers must keep layer membership consistent. Sprite frame-count changes and resource-table insertion/removal are not implemented.

GML VM disassembly remains available for supported bytecode versions, but source-level GML decompilation and recompilation are not implemented. Texture decoding remains available for the supported formats listed above; arbitrary image import/re-encoding into every target GameMaker texture format is not implemented.

The editing helpers require offsets and format flags from a verified parser/version profile. Do not use them to write a real game file unless the relevant resource layout has been validated against that exact Pizza Tower build. Run all regression tests with `python -m unittest discover -s tests -v`.


## UndertaleModTool Community Edition backend

PMT can optionally invoke the **UndertaleModTool Community Edition (UTMTCE) CLI**
to run user-selected `.csx` scripts against the currently loaded GameMaker file.
This is the preferred route for complex operations already implemented by UMT,
including room/layer edits, instance insertion/removal, GML compilation, and
resource import/export. The script and the selected UTMT build determine which
operations are supported.

Use **File → Run UMT script on current data.win…**, select the UTMT CLI
executable (or its .NET DLL on Linux with `dotnet` installed), choose a
`.csx` script, and save the rebuilt output. PMT then loads the result and
selects it as the modified input for XDelta export.

PMT's Python room/resource code remains the native UI and preview layer. The
UMT CLI integration delegates serialization/compiler work rather than
pretending PMT's experimental fixed-offset helpers are a complete GameMaker
writer. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for attribution
and licensing details.

## XDelta compatibility metadata

When PMT creates a patch, it also writes `<patch>.xdelta.json` with the base
file's SHA-256 and size, plus the modified file's SHA-256 and size. When that
sidecar is present, applying the patch checks the selected base file and warns
before continuing if its hash does not match. This helps catch the wrong
Pizza Tower build (such as accidentally using a Lap 3 DX-derived base).
Patches from other tools may not have a sidecar, in which case PMT cannot
verify their expected base automatically.


## UndertaleModLib .NET bridge

PMT now has an optional C# backend that references the original UMT
\`UndertaleModLib\` project. The existing PySide6 application remains Python;
it communicates with the backend through a JSON process interface.

To build the backend, install the .NET 10 SDK and clone the OG UMT source into
\`vendor/UndertaleModTool\` (or set \`PMT_UMT_SOURCE\` to an existing checkout):

\`\`\`bash
git clone https://github.com/UnderminersTeam/UndertaleModTool.git vendor/UndertaleModTool
dotnet build backend/PMT.Backend.csproj -c Release
\`\`\`

The new **Advanced Editing** tab currently supports:
- Listing sprites through UndertaleModLib.
- Editing sprite dimensions and origin.
- Creating an empty sprite resource (metadata only; image-frame import is not implemented yet).
- Deleting a sprite only when no GameMaker object references it.
- Assigning or clearing an object's sprite reference.
- Creating UMT C# script files, running a selected \`.csx\` script through the UMT CLI,
  and exporting the selected compiled CODE bytecode for inspection.

Every .NET write uses UMT's serializer and saves to a new output file; PMT will not
overwrite the currently opened source file. Special Spine/SWF sprite variants are
refused by the initial metadata editor until their extra data can be handled safely.

**Script limitation:** The existing Python CODE view still shows bytecode disassembly,
not reconstructed GML source. Full source-level GML decompilation and recompilation
through the library is a separate next milestone; the script runner delegates those
operations to UMT C# scripts rather than pretending the disassembly is editable GML.
