# Third-party notices

## UndertaleModTool Community Edition (UTMTCE)

PMT integrates with the UTMTCE command-line interface as an optional GameMaker
resource-processing backend. This allows PMT users to run UTMT C# scripts
(`.csx`) against a Pizza Tower data file for operations such as room/layer
serialization, instance creation/deletion, GML compilation, and resource
import/export, subject to the selected UTMT build's capabilities.

- Project: https://github.com/BerscheM/UndertaleModToolCE
- Upstream project: https://github.com/UnderminersTeam/UndertaleModTool
- License: GNU General Public License v3.0 (GPL-3.0)
- The original UMT team and the UTMTCE contributors retain their respective
  copyrights. See the upstream repositories and their license files for the
  complete contributor notices.

PMT's `umt_backend.py` is an integration/launcher written for PMT; it invokes
an independently installed UTMT CLI and does not bundle UTMT source code.
Any UTMT-derived source code added to PMT in the future must retain its
copyright/license notices and be distributed in compliance with GPL-3.0.
