# Vendored code

## InventorLoader

`InventorLoader/` holds the file readers of
[InventorLoader](https://github.com/jmplonka/InventorLoader) by Jens M. Plonka, copied unmodified
from commit `e94bdf5e29052a0dc7ce6fdf755e956ae507caec` (2024-12-17). It is licensed under the
GNU General Public License v2.0; see `InventorLoader/LICENSE`.

Only the modules that `Import_IPT.read()` needs are included, plus `colors.json`, which
`importerUtils` loads. The FreeCAD workbench, GUI and other importers (`Init*.py`,
`InventorWorkbench.py`, `importerDXF.py`, `importerF3D.py`, `importerIL.py`, `Resources/`, ...)
are left out.

The readers import FreeCAD and Qt. `freecad_shim.py` in the repository root provides the small
part of FreeCAD they use while reading (vectors, matrices, rotations, bounding boxes, logging,
preferences) and inert stand-ins for the rest, so `il_decode.py` runs on plain Python. Under
FreeCAD's own console the same files run against the real FreeCAD.

To update: copy the same file list from a newer InventorLoader checkout, update the commit
above, and re-run the parity check described in the main README.
