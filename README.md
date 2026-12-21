# PMT
A lightweight tool for inspecting, exploring, and modifying Pizza Tower game files, with user-friendly interfaces and advanced raw byte inspection capabilities.


## Asset pipeline work

PMT now has a shared `gm_asset_pipeline.py` module for bounded asset inspection:

- FMOD `.bank` inspection uses a memory map rather than reading the entire bank into a second in-memory copy.
- The `TPAG` pointer list is parsed as 22-byte records containing source position/size, target position/size, bounding size, and texture-page ID, with bounds checks and warnings.
- TPAG regression tests cover valid records, invalid pointers, and impossible pointer counts (`python -m unittest discover -s tests`).
- Compiled GML payloads have a reusable byte/word inspection formatter. This is **not** presented as reconstructed GML source.
- Nearby bank discovery is limited to the folder containing the selected `.win` file and its direct `sound/` child.

### Current limitations

This is the foundation of the integrated pipeline, not the finished renderer. Decoding GameMaker `TXTR` blobs (including version-dependent QOI/BZip2-QOI and external texture groups), parsing every `SPRT` variant, resolving object sprite references, GMS 2.3+ room layers, and VM-version-aware GML decompilation still require additional format-specific work and test files. PMT should report unsupported variants rather than silently treating guessed offsets as valid resources.

### XDelta patch export

PMT includes a dedicated **XDelta Patch** tab. Select the clean/original file,
the modified file, and an output `.xdelta` path, then choose **Convert changes
into .xdelta**. Patch generation invokes the external `xdelta3` command-line
program (`xdelta3 -e -s original modified patch.xdelta`); install it separately
and make sure it is available on `PATH`.

The patch tab compares two files. It does not yet serialize unsaved room/object
editor changes into a modified `data.win`, so those changes must first exist in
the selected modified file. To apply a patch, use
`xdelta3 -d -s original patch.xdelta reconstructed.data.win`.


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

### Parser regression tests

Run locally with:

```bash
python -m unittest discover -s tests -v
python -m py_compile pizzamodtool.py gm_asset_pipeline.py
```

GitHub Actions runs the same checks on pushes and pull requests.
