---
name: ad-to-kicad-lib
description: >-
  Convert Altium Designer (.SchDoc / .PcbDoc) schematics and PCB footprints into clean,
  verified KiCad 10 symbol (.kicad_sym) and footprint (.pretty/*.kicad_mod) libraries.
  Use whenever the user asks to convert AD files to KiCad, extract a component symbol or
  footprint from Altium files, or mentions .SchDoc, .PcbDoc, AD转KiCad, 原理图符号, PCB封装.
---

# Altium Designer -> KiCad 10 Library Conversion Workflow

Follow this standardized pipeline whenever converting Altium Designer `.SchDoc` / `.PcbDoc` source files into ready-to-import KiCad 10 libraries. Full technical reference and troubleshooting details are documented in [README.md](./README.md), and the upstream repository is maintained at <https://github.com/YonimoC/ad-to-kicad-lib>.

## Scope & Hygiene Guardrails

- Keep all intermediate `.kicad_pcb`, SVG, and PNG verification files strictly in a temporary/scratch directory (e.g., OS temp), NEVER inside the user-facing deliverable directory.
- Inspect any revision-history spreadsheet (`.xlsx`) or datasheet in the source folder first so pin-change errata (e.g., version updates) can be cross-checked after conversion.

## Procedure

### 1. Inspect the AD Source Files
Run [scripts/ad2kicad.py](./scripts/ad2kicad.py) in `inspect` mode to discover component `LIBREFERENCE`, `Designator`, `PARTCOUNT`, and PCB footprint names:

```powershell
python "<skill_dir>/scripts/ad2kicad.py" inspect `
  --sch "<path_to_SchDoc>" `
  --pcb "<path_to_PcbDoc>"
```

If multiple components or footprints exist, identify the exact `--component` and `--footprint` selectors (and check if the datasheet uses a specific marketing part number alias to add to `--keywords`).

### 2. Run Conversion + KiCad 10 Upgrade + Automated QA + Preview
Execute `convert` targeting a clean deliverable folder (e.g., `*_KiCad`) and writing previews into a temporary directory:

```powershell
python "<skill_dir>/scripts/ad2kicad.py" convert `
  --sch "<path_to_SchDoc>" `
  --pcb "<path_to_PcbDoc>" `
  --out "<deliverable_dir>" `
  --name "<Library_And_Part_Name>" `
  --component "<LibRef_or_Des>" `
  --footprint "<Footprint_or_Ref>" `
  --keywords "<search_aliases>" `
  --preview "<temp_dir>/ad2kicad_preview"
```

### 3. Verify Automated QA & Visual Renders
1. Confirm the command exited with `0` and all QA checks passed:
   - `[PASS] Pads vs Altium import`: `max_xy_err=0.000000mm`, `max_wh_err=0.000000mm`
   - `[PASS] F.SilkS clearance to pad mask`: `edge_min >= 0` (no silkscreen on exposed copper/mask)
   - `[PASS] Symbol ...`: expected unit count, pin count, and `2.54mm` grid alignment
   - `[PASS] Pin<->Pad bijection`: exact 1-to-1 pin/pad number set match
2. Visually inspect `<temp_dir>/ad2kicad_preview/preview.png` and `<temp_dir>/ad2kicad_preview/fp_large.png` to verify:
   - Zero overlapping pin labels or Reference/Value text across all units.
   - Pin 1 chamfer / dot / triangle aligns with Pad 1, and `F.CrtYd` / `F.Fab` / `F.SilkS` layers look clean.
3. Verify `<deliverable_dir>` contains only `<name>.kicad_sym` and `<name>.pretty/<fp>.kicad_mod`.
4. If the source package has a revision history `.xlsx`, cross-check those updated pin numbers directly in the generated `.kicad_sym`.
