# PMT Development Roadmap

This roadmap tracks the major resource-editing features needed to make PMT a practical Pizza Tower modding tool. Parser support, experimental serialization helpers, and complete in-game writeback are different milestones; a feature is not considered complete until an edited `data.win` or `.bank` works in-game.

## 1. FMOD `.bank` audio
- [ ] Parse bank structure and identify events, metadata, and embedded audio assets across the target FMOD versions.
- [ ] Extract audio assets to usable files where the bank format permits.
- [ ] Replace/import audio while preserving required bank metadata and alignment.
- [ ] Rebuild banks and validate them with the game or compatible FMOD tooling.

## 2. Textures (`TXTR`)
- [x] Parse supported texture-page formats and decode supported QOI/BZip2+QOI and PNG pages.
- [ ] Add support for remaining relevant formats, including DDS where applicable.
- [ ] Import/replace texture pages and rebuild the `TXTR` chunk.
- [ ] Repair all affected pointers, sizes, alignment, and dependent atlas references.

## 3. Sprites (`SPRT` / `TPAG`)
- [x] Parse sprite metadata and resolve normal frame references through `TPAG`.
- [x] Connect object sprite references to parsed sprite resources.
- [ ] Support editing sprite dimensions, origins, frame lists, and frame atlas references.
- [ ] Serialize sprite changes and verify the resulting game file.

## 4. Rooms and room layers
- [x] Parse supported GMS2 room instances, layers, and layer instance-ID arrays.
- [x] Preview room instances using their resolved sprite resources.
- [x] Save position changes for supported existing room instances.
- [ ] Support adding, deleting, and duplicating room instances.
- [ ] Edit and serialize supported room layers and their instance-ID arrays.
- [ ] Preserve unknown room data and validate all rebuilt room pointers.

## 5. GML / `CODE`
- [x] Read the bytecode version and disassemble supported VM instruction formats.
- [ ] Expand version-aware bytecode decoding and diagnostics.
- [ ] Reconstruct editable GML source where the bytecode format permits reliable decompilation.
- [ ] Compile edited GML back into bytecode for the matching GameMaker VM version.
- [ ] Serialize rebuilt `CODE` resources and repair dependent pointers.

## 6. Binary serialization and room-instance writeback
- [x] Add experimental primitives for pointer tables, sized blobs, resource records, room instance tables, and FORM framing.
- [ ] Connect serializers to verified, version-specific resource layouts.
- [ ] Implement full room-instance add/delete serialization, including room pointer tables and layer instance-ID arrays.
- [ ] Add relocation handling for every pointer affected by changed chunk/resource sizes.
- [ ] Keep source files untouched; write to a separate output and validate it before patch export.

## Completion criteria

A feature is complete only when:
1. PMT can parse the target resource without guessing unsupported layouts.
2. The UI can make the intended edit.
3. PMT can serialize the edit and repair all affected references.
4. The output passes regression tests and loads correctly in the target game.

Unsupported versions or resource variants must produce clear warnings and must not be written as though they were understood.
