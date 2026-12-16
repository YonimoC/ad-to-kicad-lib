#!/usr/bin/env python3
"""Reusable Altium Designer (.SchDoc / .PcbDoc) -> KiCad 10 library pipeline.

Subcommands:
  inspect  Inspect components in a .SchDoc and/or footprints in a .PcbDoc.
  convert  Convert AD .SchDoc / .PcbDoc into KiCad 10 .kicad_sym & .pretty/.kicad_mod,
           upgrade with kicad-cli, run automated QA checks, and optionally render previews.
  verify   Run automated QA verification on existing KiCad symbol/footprint outputs.
"""

from __future__ import annotations

import argparse
import glob
import math
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

AD_SCH_UNIT_MM = 0.254  # 1 Altium schematic unit = 10 mil = 0.254 mm
DEFAULT_PIN_LEN_MM = 5.08
UUID_NS = uuid.UUID("7f3b9a12-4c8d-4e5a-9b21-ad2c1cad0001")

AD_ELECTRICAL_MAP = {
    "0": "input",
    "1": "bidirectional",
    "2": "output",
    "3": "open_collector",
    "4": "passive",
    "5": "tri_state",
    "6": "open_emitter",
    "7": "power_in",
}


# ---------------------------------------------------------------------------
# Generic utilities (formatting, kicad-cli discovery, OLE2, S-expression)
# ---------------------------------------------------------------------------


def det_uuid(tag: str) -> str:
    """Return a deterministic UUIDv5 string for reproducible library outputs."""
    return str(uuid.uuid5(UUID_NS, tag))


def fmt_num(val: float, decimals: int = 5) -> str:
    """Format a float concisely without trailing zeros or '-0'."""
    rounded = round(val, decimals)
    if abs(rounded) < 10 ** (-decimals - 1):
        rounded = 0.0
    s = f"{rounded:.{decimals}f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def natural_key(text: str) -> list:
    """Sort key splitting digit runs numerically (e.g. '2' < '10', 'A1' < 'A10')."""
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", text)]


def find_kicad_cli(explicit: str | None = None) -> str:
    """Locate kicad-cli executable on PATH or standard Windows/Linux/macOS install paths."""
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    which = shutil.which("kicad-cli")
    if which:
        candidates.append(which)
    candidates.extend(
        [
            r"D:\KiCad\10.0\bin\kicad-cli.exe",
            r"C:\Program Files\KiCad\10.0\bin\kicad-cli.exe",
            "/usr/bin/kicad-cli",
            "/usr/local/bin/kicad-cli",
            "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli",
        ]
    )
    candidates.extend(sorted(glob.glob(r"D:\KiCad\*\bin\kicad-cli.exe"), reverse=True))
    candidates.extend(sorted(glob.glob(r"C:\Program Files\KiCad\*\bin\kicad-cli.exe"), reverse=True))
    for cand in candidates:
        if cand and Path(cand).is_file():
            return str(Path(cand))
    raise FileNotFoundError("Could not find kicad-cli. Pass --kicad-cli <path>.")


def find_headless_browser() -> str | None:
    """Locate Edge or Chrome executable for optional headless PNG rasterization."""
    for cand in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    ):
        if Path(cand).is_file():
            return cand
    for name in ("msedge", "chrome", "google-chrome", "chromium"):
        hit = shutil.which(name)
        if hit:
            return hit
    return None


def run_cmd(cmd: list[str]) -> subprocess.CompletedProcess:
    """Run a command and raise a clear error if it exits non-zero."""
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def read_ole_streams(path: Path) -> dict[str, bytes]:
    """Read all binary streams from an OLE2 Compound Document (.SchDoc / .PcbDoc)."""
    data = path.read_bytes()
    if data[:8] != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise ValueError(f"Not an OLE2 compound file: {path}")

    sec_shift, mini_shift = struct.unpack_from("<HH", data, 0x1E)
    sec_size = 1 << sec_shift
    mini_size = 1 << mini_shift
    (
        num_fat,
        first_dir,
        _,
        mini_cutoff,
        first_mini_fat,
        _num_mini_fat,
        first_difat,
        _num_difat,
    ) = struct.unpack_from("<IIIIIIII", data, 0x2C)

    difat = list(struct.unpack_from("<109I", data, 0x4C))
    cur = first_difat
    while cur < 0xFFFFFFFC:
        off = (cur + 1) * sec_size
        vals = struct.unpack_from(f"<{sec_size // 4}I", data, off)
        difat.extend(vals[:-1])
        cur = vals[-1]

    fat: list[int] = []
    for s in difat[:num_fat]:
        if s >= 0xFFFFFFFC:
            break
        off = (s + 1) * sec_size
        fat.extend(struct.unpack_from(f"<{sec_size // 4}I", data, off))

    def read_chain(start: int) -> bytes:
        out = bytearray()
        s = start
        seen: set[int] = set()
        while s < 0xFFFFFFFC and s not in seen:
            seen.add(s)
            off = (s + 1) * sec_size
            out.extend(data[off : off + sec_size])
            s = fat[s]
        return bytes(out)

    dir_bytes = read_chain(first_dir)
    entries = []
    for i in range(0, len(dir_bytes), 128):
        e = dir_bytes[i : i + 128]
        nlen = struct.unpack_from("<H", e, 64)[0]
        if nlen == 0:
            continue
        name = e[: nlen - 2].decode("utf-16le", errors="replace")
        etype = e[66]
        left, right, child = struct.unpack_from("<iii", e, 68)
        start_sec, size = struct.unpack_from("<II", e, 116)
        entries.append((i // 128, name, etype, left, right, child, start_sec, size))

    root = entries[0]
    mini_stream = read_chain(root[6])[: root[7]] if root[6] < 0xFFFFFFFC else b""
    mf_raw = read_chain(first_mini_fat) if first_mini_fat < 0xFFFFFFFC else b""
    mini_fat = list(struct.unpack_from(f"<{len(mf_raw) // 4}I", mf_raw, 0)) if mf_raw else []

    def read_stream(start: int, size: int) -> bytes:
        if size < mini_cutoff:
            out = bytearray()
            s = start
            seen: set[int] = set()
            while s < 0xFFFFFFFC and s not in seen:
                seen.add(s)
                out.extend(mini_stream[s * mini_size : (s + 1) * mini_size])
                s = mini_fat[s]
            return bytes(out[:size])
        return read_chain(start)[:size]

    by_id = {e[0]: e for e in entries}
    streams: dict[str, bytes] = {}

    def walk(nid: int, prefix: str = "") -> None:
        if nid < 0 or nid not in by_id:
            return
        _idx, name, et, left, right, child, st, sz = by_id[nid]
        walk(left, prefix)
        full = f"{prefix}/{name}" if prefix else name
        if et == 2:
            streams[full] = read_stream(st, sz)
        if child >= 0:
            walk(child, full)
        walk(right, prefix)

    walk(root[5])
    return streams


class SAtom(str):
    """Unquoted S-expression atom (symbol / keyword / number)."""


class SStr(str):
    """Quoted S-expression string literal."""


def parse_sexp(text: str) -> list:
    """Parse a KiCad S-expression string into nested lists of SAtom / SStr."""
    tokens: list = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
        elif ch in "()":
            tokens.append(ch)
            i += 1
        elif ch == '"':
            j = i + 1
            buf: list[str] = []
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    nxt = text[j + 1]
                    buf.append("\n" if nxt == "n" else ("\t" if nxt == "t" else nxt))
                    j += 2
                elif text[j] == '"':
                    break
                else:
                    buf.append(text[j])
                    j += 1
            tokens.append(SStr("".join(buf)))
            i = j + 1
        else:
            j = i
            while j < n and not text[j].isspace() and text[j] not in "()":
                j += 1
            tokens.append(SAtom(text[i:j]))
            i = j

    stack: list[list] = [[]]
    for tok in tokens:
        if tok == "(":
            node: list = []
            stack[-1].append(node)
            stack.append(node)
        elif tok == ")":
            stack.pop()
        else:
            stack[-1].append(tok)
    if len(stack) != 1 or not stack[0]:
        raise ValueError("Malformed S-expression input")
    return stack[0][0]


def format_sexp(node, indent: int = 0) -> str:
    """Pretty-print nested lists of SAtom / SStr into KiCad-style S-expression text."""
    if not isinstance(node, list):
        if isinstance(node, SStr):
            esc = node.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
            return f'"{esc}"'
        return str(node)

    has_sublist = any(isinstance(el, list) for el in node)
    # Keep short leaf expressions like (at 0 0 0), (size 1 1), (xy x y) inline
    inline_tags = {"at", "start", "mid", "end", "center", "size", "xy", "stroke", "fill", "font", "offset", "justify", "layers", "net", "uuid"}
    if not has_sublist or (node and node[0] in ("pts", "stroke", "fill", "effects") and len(str(node)) < 90):
        inner = " ".join(format_sexp(el, 0) for el in node)
        if not has_sublist or (node[0] in inline_tags and len(inner) < 95):
            return f"({inner})"

    pad = "\t" * indent
    child_pad = "\t" * (indent + 1)
    head_parts: list[str] = []
    idx = 0
    while idx < len(node) and not isinstance(node[idx], list):
        head_parts.append(format_sexp(node[idx], 0))
        idx += 1
    out = [f"{pad}({' '.join(head_parts)}"]
    for el in node[idx:]:
        if isinstance(el, list):
            out.append(format_sexp(el, indent + 1))
        else:
            out.append(f"{child_pad}{format_sexp(el, 0)}")
    out.append(f"{pad})")
    return "\n".join(out)


def find_children(node: list, tag: str) -> list[list]:
    """Return all direct child lists starting with `tag`."""
    return [c for c in node if isinstance(c, list) and c and c[0] == tag]


def find_one(node: list, tag: str) -> list | None:
    """Return the first direct child list starting with `tag`."""
    for c in node:
        if isinstance(c, list) and c and c[0] == tag:
            return c
    return None


# ---------------------------------------------------------------------------
# Altium SchDoc parser & KiCad .kicad_sym builder
# ---------------------------------------------------------------------------


def parse_sch_coord(kv: dict[str, str], key: str, default: float = 0.0) -> float:
    """Read an Altium schematic coordinate combining integer base and *_FRAC (1e-5)."""
    if key not in kv:
        return default
    base = float(kv[key])
    frac_key = f"{key}_FRAC"
    if frac_key in kv:
        frac = float(kv[frac_key]) / 100000.0
        base = base + frac if base >= 0 else base - frac
    return base


def altium_overbar_to_kicad(name: str) -> str:
    """Convert Altium backslash overbar syntax (e.g. R\\E\\S\\E\\T\\) to KiCad ~{RESET}."""
    if "\\" not in name:
        return name
    out: list[str] = []
    buf: list[str] = []
    i = 0
    while i < len(name):
        if i + 1 < len(name) and name[i + 1] == "\\":
            buf.append(name[i])
            i += 2
        else:
            if buf:
                out.append("~{" + "".join(buf) + "}")
                buf.clear()
            out.append(name[i])
            i += 1
    if buf:
        out.append("~{" + "".join(buf) + "}")
    return "".join(out)


def parse_schdoc_records(sch_path: Path) -> list[dict[str, str]]:
    """Parse FileHeader records from a binary .SchDoc with uppercased keys."""
    streams = read_ole_streams(sch_path)
    fh = streams["FileHeader"]
    pos = 0
    records: list[dict[str, str]] = []
    while pos < len(fh):
        hdr = struct.unpack_from("<I", fh, pos)[0]
        length = hdr & 0x00FFFFFF
        payload = fh[pos + 4 : pos + 4 + length]
        pos += 4 + length
        txt = payload.rstrip(b"\x00").decode("latin1", errors="replace")
        kv: dict[str, str] = {}
        for part in txt.split("|"):
            if "=" in part:
                k, v = part.split("=", 1)
                kv[k.upper()] = v
        records.append(kv)
    return records


def extract_sch_components(records: list[dict[str, str]]) -> list[dict]:
    """Extract all components (RECORD=1) and their direct/grandchild metadata from SchDoc."""
    children_by_owner: dict[str, list[tuple[int, dict[str, str]]]] = {}
    for i, kv in enumerate(records):
        if i == 0:
            continue
        owner = kv.get("OWNERINDEX")
        if owner is not None:
            children_by_owner.setdefault(owner, []).append((i - 1, kv))

    comps: list[dict] = []
    for i, kv in enumerate(records):
        if i == 0 or kv.get("RECORD") != "1":
            continue
        cid = i - 1
        ch = children_by_owner.get(str(cid), [])
        pins = [c for _, c in ch if c.get("RECORD") == "2"]
        des = next((c.get("TEXT", "") for _, c in ch if c.get("RECORD") == "34"), "")
        comment = next(
            (c.get("TEXT", "") for _, c in ch if c.get("RECORD") == "41" and c.get("NAME", "").upper() == "COMMENT"),
            "",
        )
        # Find footprint implementation model name under RECORD=44 -> RECORD=45
        fp_model = ""
        for impl_id, impl_kv in ch:
            if impl_kv.get("RECORD") == "44":
                for _, gkv in children_by_owner.get(str(impl_id), []):
                    if gkv.get("RECORD") == "45" and gkv.get("MODELTYPE", "").upper() == "PCBLIB":
                        fp_model = gkv.get("MODELNAME", "")
                        break
        rec_types = sorted({c.get("RECORD", "") for _, c in ch})
        comps.append(
            {
                "cid": cid,
                "kv": kv,
                "libref": kv.get("LIBREFERENCE", "").strip(),
                "designator": des.strip(),
                "comment": comment.strip(),
                "part_count": max(1, int(kv.get("PARTCOUNT", "2")) - 1),
                "current_part": int(kv.get("CURRENTPARTID", "1")),
                "description": kv.get("COMPONENTDESCRIPTION", "").strip(),
                "fp_model": fp_model.strip(),
                "children": [c for _, c in ch],
                "pin_count": len(pins),
                "rec_types": rec_types,
            }
        )
    return comps


def select_sch_component(comps: list[dict], selector: str | None) -> dict:
    """Pick the target schematic component by LIBREFERENCE, designator, or comment."""
    if not comps:
        raise ValueError("No components found in .SchDoc")
    # Prefer components that actually have pins
    with_pins = [c for c in comps if c["pin_count"] > 0]
    pool = with_pins if with_pins else comps

    if selector is None:
        unique_refs = {c["libref"] for c in pool}
        if len(unique_refs) == 1:
            return pool[0]
        summary = ", ".join(sorted(f"{c['libref']}({c['designator']})" for c in pool[:10]))
        raise ValueError(
            f"Multiple components found in .SchDoc ({summary}); pass --component <libref_or_designator>."
        )

    sel_low = selector.strip().lower()
    for field in ("libref", "designator", "comment"):
        hits = [c for c in pool if c[field].lower() == sel_low]
        if hits:
            return hits[0]
    hits = [c for c in pool if sel_low in c["libref"].lower()]
    if hits:
        return hits[0]
    raise ValueError(f"Component '{selector}' not found in .SchDoc")


def _circle_arc_pts(cx: float, cy: float, rx: float, ry: float, steps: int = 24) -> list[tuple[float, float]]:
    return [
        (cx + rx * math.cos(2 * math.pi * k / steps), cy + ry * math.sin(2 * math.pi * k / steps))
        for k in range(steps + 1)
    ]


def compact_rectangular_unit_layout(
    pdata: dict,
    target_pitch_mm: float,
    is_multi_unit: bool,
    center_value_text: str,
) -> bool:
    """Compact sparse rectangular symbol units (e.g. 5.08mm -> 2.54mm) with balanced box size."""
    pins = pdata["pins"]
    if not pins or pdata["circles"]:
        return False

    # Identify single rectangular body (either RECORD=14 rect or single 4-corner closed polyline)
    rect_box: tuple[float, float, float, float] | None = None
    body_kind = ""
    if len(pdata["rects"]) == 1 and not pdata["polys"]:
        rect_box = pdata["rects"][0]
        body_kind = "rect"
    elif not pdata["rects"] and len(pdata["polys"]) == 1 and pdata["polys"][0][1]:
        pts = pdata["polys"][0][0]
        uniq_x = sorted({round(pt[0], 4) for pt in pts})
        uniq_y = sorted({round(pt[1], 4) for pt in pts})
        if len(uniq_x) == 2 and len(uniq_y) == 2:
            rect_box = (uniq_x[0], uniq_y[0], uniq_x[1], uniq_y[1])
            body_kind = "poly"

    if rect_box is None:
        return False

    rx1, ry1, rx2, ry2 = rect_box
    # Require every pin to sit on the 4 edges of the rectangle
    for p in pins:
        ori = p["ori"]
        if ori == 2 and abs(p["bx"] - rx1) > 1e-2:
            return False
        if ori == 0 and abs(p["bx"] - rx2) > 1e-2:
            return False
        if ori == 3 and abs(p["by"] - ry1) > 1e-2:
            return False
        if ori == 1 and abs(p["by"] - ry2) > 1e-2:
            return False

    # Measure dominant spacing between adjacent pins along each side
    spacings: list[float] = []
    for ori in (0, 1, 2, 3):
        coords = sorted(p["by"] if ori in (0, 2) else p["bx"] for p in pins if p["ori"] == ori)
        for a, b in zip(coords, coords[1:]):
            if b - a > 1e-3:
                spacings.append((b - a) * AD_SCH_UNIT_MM)
    if not spacings:
        return False

    min_spacing = min(spacings)
    if min_spacing <= target_pitch_mm + 0.15:
        return False  # Already at or tighter than target pitch

    target_ad = target_pitch_mm / AD_SCH_UNIT_MM
    base_ad = min_spacing / AD_SCH_UNIT_MM

    def compact_axis(vals: list[float]) -> dict[float, float]:
        if not vals:
            return {}
        uniq = sorted({round(v, 4) for v in vals})
        mapped = [0.0]
        for prev, cur in zip(uniq, uniq[1:]):
            gap = cur - prev
            # Preserve intentional visual group gaps (> 1.25x base pitch) as 2x target pitch
            step = target_ad * 2.0 if gap > base_ad * 1.25 else target_ad
            mapped.append(mapped[-1] + step)
        mid_ad = round(0.5 * (mapped[0] + mapped[-1]) / target_ad) * target_ad
        return {u: m - mid_ad for u, m in zip(uniq, mapped)}

    lr_pins = [p for p in pins if p["ori"] in (0, 2)]
    tb_pins = [p for p in pins if p["ori"] in (1, 3)]
    y_map = compact_axis([p["by"] for p in lr_pins])
    x_map = compact_axis([p["bx"] for p in tb_pins])

    # Estimate KiCad 1.27mm stroke-font label length in mm
    def label_mm(txt: str) -> float:
        clean = txt.replace("~{", "").replace("}", "")
        return 1.016 + 1.22 * len(clean)

    max_lr_lbl = max((label_mm(p["name"]) for p in lr_pins), default=0.0)
    max_tb_lbl = max((label_mm(p["name"]) for p in tb_pins), default=0.0)
    lr_half_span = max((abs(y_map[round(p["by"], 4)]) * AD_SCH_UNIT_MM for p in lr_pins), default=0.0)
    tb_half_span = max((abs(x_map[round(p["bx"], 4)]) * AD_SCH_UNIT_MM for p in tb_pins), default=0.0)

    center_half_w = 0.64 * len(center_value_text) + 1.6 if is_multi_unit else 2.54
    req_half_w = max_lr_lbl + center_half_w if lr_pins else 5.08
    if tb_pins:
        req_half_w = max(req_half_w, tb_half_span + 2.54)
        if lr_pins:
            req_half_w = max(req_half_w, tb_half_span + max_lr_lbl + 1.8)

    req_half_h = lr_half_span + 2.54 if lr_pins else 5.08
    if tb_pins:
        req_half_h = max(req_half_h, max_tb_lbl + (5.08 if is_multi_unit else 2.54))
    if is_multi_unit:
        req_half_h = max(req_half_h, 7.62)  # Room for centered Ref (U?x) and Value
    if lr_pins and tb_pins:
        req_half_h = max(req_half_h, 0.8 * req_half_w)

    half_w_ad = math.ceil(req_half_w / 2.54) * 10.0
    half_h_ad = math.ceil(req_half_h / 2.54) * 10.0

    # Update body & pin coordinates in-place
    if body_kind == "rect":
        pdata["rects"] = [(-half_w_ad, -half_h_ad, half_w_ad, half_h_ad)]
    else:
        pdata["polys"] = [
            (
                [
                    (-half_w_ad, -half_h_ad),
                    (-half_w_ad, half_h_ad),
                    (half_w_ad, half_h_ad),
                    (half_w_ad, -half_h_ad),
                    (-half_w_ad, -half_h_ad),
                ],
                True,
            )
        ]

    for p in pins:
        ori = p["ori"]
        if ori == 2:
            p["bx"] = -half_w_ad
            p["by"] = y_map[round(p["by"], 4)]
        elif ori == 0:
            p["bx"] = half_w_ad
            p["by"] = y_map[round(p["by"], 4)]
        elif ori == 3:
            p["bx"] = x_map[round(p["bx"], 4)]
            p["by"] = -half_h_ad
        elif ori == 1:
            p["bx"] = x_map[round(p["bx"], 4)]
            p["by"] = half_h_ad

    return True


def build_symbol_from_schdoc(
    sch_path: Path,
    symbol_name: str,
    footprint_ref: str,
    component_selector: str | None,
    pin_length_arg: str,
    pin_pitch_arg: str,
    electrical_mode: str,
    keywords: str,
    description: str,
    manufacturer: str,
    mpn: str,
) -> tuple[str, dict]:
    """Convert selected .SchDoc component into KiCad 10 .kicad_sym text + metadata."""
    records = parse_schdoc_records(sch_path)
    comps = extract_sch_components(records)
    comp = select_sch_component(comps, component_selector)
    part_count = comp["part_count"]

    # Collect per-part primitives & pins relative to component origin
    parts: dict[int, dict] = {
        pid: {"rects": [], "polys": [], "circles": [], "pins": []} for pid in range(1, part_count + 1)
    }

    def collect_comp_into_parts(target_comp: dict, only_missing: bool = False) -> None:
        t_ckv = target_comp["kv"]
        t_cx = parse_sch_coord(t_ckv, "LOCATION.X")
        t_cy = parse_sch_coord(t_ckv, "LOCATION.Y")
        for ch in target_comp["children"]:
            rec = ch.get("RECORD", "")
            pid_raw = int(ch.get("OWNERPARTID", "1"))
            target_pids = list(range(1, part_count + 1)) if pid_raw <= 0 else ([pid_raw] if pid_raw in parts else [1])
            if only_missing:
                target_pids = [p for p in target_pids if not parts[p]["pins"] and not parts[p]["rects"] and not parts[p]["polys"]]
                if not target_pids:
                    continue

            if rec == "14":  # Rectangle
                x1 = parse_sch_coord(ch, "LOCATION.X") - t_cx
                y1 = parse_sch_coord(ch, "LOCATION.Y") - t_cy
                x2 = parse_sch_coord(ch, "CORNER.X") - t_cx
                y2 = parse_sch_coord(ch, "CORNER.Y") - t_cy
                for pid in target_pids:
                    parts[pid]["rects"].append((min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)))

            elif rec in ("6", "7"):  # Polyline / Polygon
                cnt = int(ch.get("LOCATIONCOUNT", "0"))
                pts = [(parse_sch_coord(ch, f"X{k}") - t_cx, parse_sch_coord(ch, f"Y{k}") - t_cy) for k in range(1, cnt + 1)]
                if len(pts) >= 2:
                    closed = (rec == "7") or (math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1e-4)
                    for pid in target_pids:
                        parts[pid]["polys"].append((pts, closed))

            elif rec == "13":  # Line
                x1 = parse_sch_coord(ch, "LOCATION.X") - t_cx
                y1 = parse_sch_coord(ch, "LOCATION.Y") - t_cy
                x2 = parse_sch_coord(ch, "CORNER.X") - t_cx
                y2 = parse_sch_coord(ch, "CORNER.Y") - t_cy
                for pid in target_pids:
                    parts[pid]["polys"].append(([(x1, y1), (x2, y2)], False))

            elif rec == "8":  # Ellipse / Circle
                ex = parse_sch_coord(ch, "LOCATION.X") - t_cx
                ey = parse_sch_coord(ch, "LOCATION.Y") - t_cy
                rx = abs(parse_sch_coord(ch, "RADIUS"))
                ry = abs(parse_sch_coord(ch, "SECONDARYRADIUS", rx))
                for pid in target_pids:
                    if abs(rx - ry) < 1e-4:
                        parts[pid]["circles"].append((ex, ey, rx))
                    else:
                        parts[pid]["polys"].append((_circle_arc_pts(ex, ey, rx, ry), True))

            elif rec == "12":  # Arc
                ax = parse_sch_coord(ch, "LOCATION.X") - t_cx
                ay = parse_sch_coord(ch, "LOCATION.Y") - t_cy
                r = abs(parse_sch_coord(ch, "RADIUS"))
                sa = float(ch.get("STARTANGLE", "0"))
                ea = float(ch.get("ENDANGLE", "360"))
                if ea < sa:
                    ea += 360.0
                steps = max(8, int((ea - sa) / 10))
                pts = [
                    (
                        ax + r * math.cos(math.radians(sa + (ea - sa) * k / steps)),
                        ay + r * math.sin(math.radians(sa + (ea - sa) * k / steps)),
                    )
                    for k in range(steps + 1)
                ]
                for pid in target_pids:
                    parts[pid]["polys"].append((pts, False))

            elif rec == "2":  # Pin
                pnum = ch.get("DESIGNATOR", "").strip()
                pname = altium_overbar_to_kicad(ch.get("NAME", pnum).strip())
                bx = parse_sch_coord(ch, "LOCATION.X") - t_cx
                by = parse_sch_coord(ch, "LOCATION.Y") - t_cy
                cong = int(ch.get("PINCONGLOMERATE", "0"))
                ori = cong & 3
                hidden = bool(cong & 4)
                ad_len = float(ch.get("PINLENGTH", "20"))
                elec = "passive" if electrical_mode == "passive" else AD_ELECTRICAL_MAP.get(ch.get("ELECTRICAL", "4"), "passive")
                for pid in target_pids:
                    parts[pid]["pins"].append(
                        {
                            "number": pnum,
                            "name": pname,
                            "bx": bx,
                            "by": by,
                            "ori": ori,
                            "hidden": hidden,
                            "ad_len": ad_len,
                            "elec": elec,
                        }
                    )

    collect_comp_into_parts(comp, only_missing=False)
    if part_count > 1 and any(not parts[pid]["pins"] for pid in range(1, part_count + 1)):
        for sib in comps:
            if sib["cid"] != comp["cid"] and sib["libref"] == comp["libref"] and sib["designator"] == comp["designator"]:
                collect_comp_into_parts(sib, only_missing=True)

    # Compute grid-preserving centering shift (multiples of 10 AD units = 2.54 mm) per unit
    unit_bboxes: dict[int, tuple[float, float, float, float]] = {}
    unit_tip_y_ranges: dict[int, tuple[float, float]] = {}
    unit_nodes: list[list] = []
    all_pin_numbers: list[str] = []
    max_grid_dev = 0.0

    for pid in range(1, part_count + 1):
        pdata = parts[pid]
        if pin_pitch_arg != "keep":
            compact_rectangular_unit_layout(
                pdata,
                target_pitch_mm=float(pin_pitch_arg),
                is_multi_unit=(part_count > 1),
                center_value_text=symbol_name,
            )
        xs: list[float] = []
        ys: list[float] = []
        for x1, y1, x2, y2 in pdata["rects"]:
            xs.extend([x1, x2])
            ys.extend([y1, y2])
        for pts, _ in pdata["polys"]:
            for px, py in pts:
                xs.append(px)
                ys.append(py)
        for ex, ey, r in pdata["circles"]:
            xs.extend([ex - r, ex + r])
            ys.extend([ey - r, ey + r])
        for p in pdata["pins"]:
            xs.append(p["bx"])
            ys.append(p["by"])

        if xs and ys:
            mid_x = 0.5 * (min(xs) + max(xs))
            mid_y = 0.5 * (min(ys) + max(ys))
            # Snap shift to nearest 10 AD units (2.54 mm) to preserve pin grid alignment
            sx_ad = -round(mid_x / 10.0) * 10.0
            sy_ad = -round(mid_y / 10.0) * 10.0
        else:
            sx_ad, sy_ad = 0.0, 0.0

        bxmin = (min(xs) + sx_ad) * AD_SCH_UNIT_MM if xs else -5.08
        bxmax = (max(xs) + sx_ad) * AD_SCH_UNIT_MM if xs else 5.08
        bymin = (min(ys) + sy_ad) * AD_SCH_UNIT_MM if ys else -5.08
        bymax = (max(ys) + sy_ad) * AD_SCH_UNIT_MM if ys else 5.08
        unit_bboxes[pid] = (bxmin, bymin, bxmax, bymax)
        tip_ymin, tip_ymax = bymin, bymax

        u_node: list = [SAtom("symbol"), SStr(f"{symbol_name}_{pid}_1")]

        for x1, y1, x2, y2 in pdata["rects"]:
            u_node.append(
                [
                    SAtom("rectangle"),
                    [SAtom("start"), SAtom(fmt_num((x1 + sx_ad) * AD_SCH_UNIT_MM, 4)), SAtom(fmt_num((y1 + sy_ad) * AD_SCH_UNIT_MM, 4))],
                    [SAtom("end"), SAtom(fmt_num((x2 + sx_ad) * AD_SCH_UNIT_MM, 4)), SAtom(fmt_num((y2 + sy_ad) * AD_SCH_UNIT_MM, 4))],
                    [SAtom("stroke"), [SAtom("width"), SAtom("0.254")], [SAtom("type"), SAtom("default")]],
                    [SAtom("fill"), [SAtom("type"), SAtom("background")]],
                ]
            )

        for pts, closed in pdata["polys"]:
            pt_nodes = [SAtom("pts")]
            for px, py in pts:
                pt_nodes.append(
                    [SAtom("xy"), SAtom(fmt_num((px + sx_ad) * AD_SCH_UNIT_MM, 4)), SAtom(fmt_num((py + sy_ad) * AD_SCH_UNIT_MM, 4))]
                )
            u_node.append(
                [
                    SAtom("polyline"),
                    pt_nodes,
                    [SAtom("stroke"), [SAtom("width"), SAtom("0.254")], [SAtom("type"), SAtom("default")]],
                    [SAtom("fill"), [SAtom("type"), SAtom("background" if closed else "none")]],
                ]
            )

        for ex, ey, r in pdata["circles"]:
            u_node.append(
                [
                    SAtom("circle"),
                    [SAtom("center"), SAtom(fmt_num((ex + sx_ad) * AD_SCH_UNIT_MM, 4)), SAtom(fmt_num((ey + sy_ad) * AD_SCH_UNIT_MM, 4))],
                    [SAtom("radius"), SAtom(fmt_num(r * AD_SCH_UNIT_MM, 4))],
                    [SAtom("stroke"), [SAtom("width"), SAtom("0.254")], [SAtom("type"), SAtom("default")]],
                    [SAtom("fill"), [SAtom("type"), SAtom("background")]],
                ]
            )

        ori_order = {2: 0, 3: 1, 0: 2, 1: 3}
        sorted_pins = sorted(
            pdata["pins"],
            key=lambda p: (
                ori_order[p["ori"]],
                -p["by"] if p["ori"] == 2 else (p["bx"] if p["ori"] == 3 else (p["by"] if p["ori"] == 0 else -p["bx"])),
                natural_key(p["number"]),
            ),
        )

        for p in sorted_pins:
            bx = (p["bx"] + sx_ad) * AD_SCH_UNIT_MM
            by = (p["by"] + sy_ad) * AD_SCH_UNIT_MM
            plen = round(p["ad_len"] * AD_SCH_UNIT_MM, 2) if pin_length_arg == "auto" else float(pin_length_arg)
            ori = p["ori"]
            if ori == 2:
                tx, ty, ang = bx - plen, by, 0
            elif ori == 0:
                tx, ty, ang = bx + plen, by, 180
            elif ori == 1:
                tx, ty, ang = bx, by + plen, 270
            else:
                tx, ty, ang = bx, by - plen, 90

            tip_ymin = min(tip_ymin, ty)
            tip_ymax = max(tip_ymax, ty)

            max_grid_dev = max(
                max_grid_dev,
                abs(tx - round(tx / 2.54) * 2.54),
                abs(ty - round(ty / 2.54) * 2.54),
            )
            pin_node: list = [
                SAtom("pin"),
                SAtom(p["elec"]),
                SAtom("line"),
                [SAtom("at"), SAtom(fmt_num(tx, 4)), SAtom(fmt_num(ty, 4)), SAtom(str(ang))],
                [SAtom("length"), SAtom(fmt_num(plen, 4))],
            ]
            if p["hidden"]:
                pin_node.extend([[SAtom("hide"), SAtom("yes")]])
            pin_node.extend(
                [
                    [SAtom("name"), SStr(p["name"]), [SAtom("effects"), [SAtom("font"), [SAtom("size"), SAtom("1.27"), SAtom("1.27")]]]],
                    [SAtom("number"), SStr(p["number"]), [SAtom("effects"), [SAtom("font"), [SAtom("size"), SAtom("1.27"), SAtom("1.27")]]]],
                ]
            )
            u_node.append(pin_node)
            all_pin_numbers.append(p["number"])

        unit_tip_y_ranges[pid] = (tip_ymin, tip_ymax)
        unit_nodes.append(u_node)

    # Choose Reference / Value positions: center for multi-unit boxes with clear center, else outside pin tips
    min_w = min(b[2] - b[0] for b in unit_bboxes.values())
    min_h = min(b[3] - b[1] for b in unit_bboxes.values())
    if part_count > 1 and min_w >= 20.0 and min_h >= 12.0:
        ref_xy = (0.0, 2.54)
        val_xy = (0.0, -2.54)
    else:
        max_y_all = max(r[1] for r in unit_tip_y_ranges.values())
        min_y_all = min(r[0] for r in unit_tip_y_ranges.values())
        ref_xy = (0.0, math.ceil(max_y_all / 2.54 + 1.0) * 2.54)
        val_xy = (0.0, math.floor(min_y_all / 2.54 - 1.0) * 2.54)

    def prop_node(name: str, val: str, x: float, y: float, hide: bool = False) -> list:
        n: list = [
            SAtom("property"),
            SStr(name),
            SStr(val),
            [SAtom("at"), SAtom(fmt_num(x, 2)), SAtom(fmt_num(y, 2)), SAtom("0")],
            [SAtom("show_name"), SAtom("no")],
            [SAtom("do_not_autoplace"), SAtom("no")],
        ]
        if hide:
            n.append([SAtom("hide"), SAtom("yes")])
        n.append([SAtom("effects"), [SAtom("font"), [SAtom("size"), SAtom("1.27"), SAtom("1.27")]]])
        return n

    desc_final = description or comp["description"] or f"Converted from {sch_path.name}"
    mfg_final = manufacturer or next(
        (c.get("TEXT", "") for c in comp["children"] if c.get("RECORD") == "41" and c.get("NAME", "").upper() == "MANUFACTURER"),
        "",
    )
    mpn_final = mpn or comp["libref"] or symbol_name

    sym_node: list = [
        SAtom("symbol"),
        SStr(symbol_name),
        [SAtom("pin_names"), [SAtom("offset"), SAtom("1.016")]],
        [SAtom("exclude_from_sim"), SAtom("no")],
        [SAtom("in_bom"), SAtom("yes")],
        [SAtom("on_board"), SAtom("yes")],
        [SAtom("in_pos_files"), SAtom("yes")],
        [SAtom("duplicate_pin_numbers_are_jumpers"), SAtom("no")],
        prop_node("Reference", "U", ref_xy[0], ref_xy[1], hide=False),
        prop_node("Value", symbol_name, val_xy[0], val_xy[1], hide=False),
        prop_node("Footprint", footprint_ref, 0.0, val_xy[1] - 5.08, hide=True),
        prop_node("Datasheet", "", 0.0, val_xy[1] - 7.62, hide=True),
        prop_node("Description", desc_final, 0.0, val_xy[1] - 10.16, hide=True),
    ]
    if mfg_final:
        sym_node.append(prop_node("Manufacturer", mfg_final, 0.0, val_xy[1] - 12.70, hide=True))
    if mpn_final:
        sym_node.append(prop_node("MPN", mpn_final, 0.0, val_xy[1] - 15.24, hide=True))
    if part_count > 1:
        sym_node.append(prop_node("ki_locked", "", 0.0, 0.0, hide=False))
    if keywords:
        sym_node.append(prop_node("ki_keywords", keywords, 0.0, 0.0, hide=True))
    if footprint_ref:
        fp_filter = f"*{footprint_ref.split(':')[-1]}*"
        sym_node.append(prop_node("ki_fp_filters", fp_filter, 0.0, 0.0, hide=True))

    sym_node.extend(unit_nodes)
    sym_node.append([SAtom("embedded_fonts"), SAtom("no")])

    lib_tree = [
        SAtom("kicad_symbol_lib"),
        [SAtom("version"), SAtom("20251024")],
        [SAtom("generator"), SStr("kicad_symbol_editor")],
        [SAtom("generator_version"), SStr("10.0")],
        sym_node,
    ]

    meta = {
        "source_libref": comp["libref"],
        "part_count": part_count,
        "pin_numbers": all_pin_numbers,
        "max_grid_dev_mm": max_grid_dev,
    }
    return format_sexp(lib_tree) + "\n", meta


# ---------------------------------------------------------------------------
# KiCad PCB Altium importer & .kicad_mod normalizer
# ---------------------------------------------------------------------------


def import_pcb_with_kicad(pcb_path: Path, kicad_cli: str, out_pcb: Path) -> list:
    """Import an Altium .PcbDoc into a temporary .kicad_pcb and return its S-exp tree."""
    run_cmd([kicad_cli, "pcb", "import", "--format", "altium", "-o", str(out_pcb), str(pcb_path)])
    return parse_sexp(out_pcb.read_text(encoding="utf-8"))


def summarize_pcb_footprints(pcb_tree: list) -> list[dict]:
    """Summarize all footprints inside a parsed .kicad_pcb tree."""
    fps = []
    for idx, fp in enumerate(find_children(pcb_tree, "footprint")):
        props = {p[1]: p[2] for p in find_children(fp, "property") if len(p) >= 3}
        pads = find_children(fp, "pad")
        layers = sorted({l[1] for g in fp if isinstance(g, list) and g and g[0].startswith("fp_") for l in find_children(g, "layer")})
        fps.append(
            {
                "index": idx,
                "name": str(fp[1]),
                "ref": str(props.get("Reference", "")),
                "value": str(props.get("Value", "")),
                "pad_count": len(pads),
                "layers": layers,
                "node": fp,
            }
        )
    return fps


def select_pcb_footprint(fps: list[dict], selector: str | None) -> dict:
    """Pick the target footprint from an imported .kicad_pcb."""
    if not fps:
        raise ValueError("No footprints found in .PcbDoc")
    non_empty = [f for f in fps if f["pad_count"] > 0]
    pool = non_empty if non_empty else fps

    if selector is None:
        if len(pool) == 1:
            return pool[0]
        summary = ", ".join(f"{f['ref'] or f['name']}({f['pad_count']}p)" for f in pool[:10])
        raise ValueError(
            f"Multiple footprints found in .PcbDoc ({summary}); pass --footprint <name_or_ref>."
        )

    sel_low = selector.strip().lower()
    for field in ("ref", "value", "name"):
        hits = [f for f in pool if f[field].lower() == sel_low]
        if hits:
            return hits[0]
    hits = [f for f in pool if sel_low in f["name"].lower() or sel_low in f["value"].lower()]
    if hits:
        return hits[0]
    raise ValueError(f"Footprint '{selector}' not found in .PcbDoc")


def _extract_node_layer(node: list) -> str | None:
    ln = find_one(node, "layer")
    return str(ln[1]) if ln and len(ln) >= 2 else None


def _set_node_layer(node: list, new_layer: str) -> None:
    for c in node:
        if isinstance(c, list) and c and c[0] == "layer":
            c[1] = SStr(new_layer)


def _set_stroke_width(node: list, width: float, min_only: bool = False) -> None:
    st = find_one(node, "stroke")
    if st is None:
        return
    w = find_one(st, "width")
    if w is not None and len(w) >= 2:
        cur = float(w[1])
        if not min_only or cur < width:
            w[1] = SAtom(fmt_num(width, 4))


def _bbox_of_graphics(nodes: list[list]) -> tuple[float, float, float, float] | None:
    xs: list[float] = []
    ys: list[float] = []
    for n in nodes:
        tag = n[0]
        if tag in ("fp_line", "fp_rect"):
            for k in ("start", "end"):
                pt = find_one(n, k)
                if pt:
                    xs.append(float(pt[1]))
                    ys.append(float(pt[2]))
        elif tag == "fp_arc":
            for k in ("start", "mid", "end"):
                pt = find_one(n, k)
                if pt:
                    xs.append(float(pt[1]))
                    ys.append(float(pt[2]))
        elif tag == "fp_circle":
            c = find_one(n, "center")
            e = find_one(n, "end")
            if c and e:
                r = math.hypot(float(e[1]) - float(c[1]), float(e[2]) - float(c[2]))
                xs.extend([float(c[1]) - r, float(c[1]) + r])
                ys.extend([float(c[2]) - r, float(c[2]) + r])
        elif tag == "fp_poly":
            pts = find_one(n, "pts")
            if pts:
                for xy in find_children(pts, "xy"):
                    xs.append(float(xy[1]))
                    ys.append(float(xy[2]))
    if not xs:
        return None
    return min(xs), min(ys), max(xs), max(ys)


def _bbox_of_pads(pads: list[list]) -> tuple[float, float, float, float] | None:
    if not pads:
        return None
    xs: list[float] = []
    ys: list[float] = []
    for p in pads:
        at = find_one(p, "at")
        sz = find_one(p, "size")
        if at and sz:
            x, y = float(at[1]), float(at[2])
            ang = float(at[3]) if len(at) >= 4 else 0.0
            w, h = float(sz[1]), float(sz[2])
            if abs(ang % 180.0 - 90.0) < 1e-3:
                w, h = h, w
            xs.extend([x - w / 2.0, x + w / 2.0])
            ys.extend([y - h / 2.0, y + h / 2.0])
    return (min(xs), min(ys), max(xs), max(ys)) if xs else None


def _merge_collinear_lines(lines: list[list], layer: str, width: float) -> list[list]:
    """Merge touching collinear fp_line segments (e.g. AD split edges) on a single layer."""
    segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    others: list[list] = []
    for n in lines:
        if n[0] == "fp_line":
            st, en = find_one(n, "start"), find_one(n, "end")
            if st and en:
                p1 = (round(float(st[1]), 4), round(float(st[2]), 4))
                p2 = (round(float(en[1]), 4), round(float(en[2]), 4))
                if p1 != p2:
                    segs.append((p1, p2))
                continue
        others.append(n)

    merged = True
    while merged:
        merged = False
        for i in range(len(segs)):
            for j in range(i + 1, len(segs)):
                a1, a2 = segs[i]
                b1, b2 = segs[j]
                # Check shared endpoint and identical direction (cross product ~ 0 and dot > 0)
                for p_mid, p_a, p_b in (
                    (a2, a1, b2) if a2 == b1 else (None, None, None),
                    (a2, a1, b1) if a2 == b2 else (None, None, None),
                    (a1, a2, b2) if a1 == b1 else (None, None, None),
                    (a1, a2, b1) if a1 == b2 else (None, None, None),
                ):
                    if p_mid is None:
                        continue
                    v1 = (p_mid[0] - p_a[0], p_mid[1] - p_a[1])
                    v2 = (p_b[0] - p_mid[0], p_b[1] - p_mid[1])
                    cross = v1[0] * v2[1] - v1[1] * v2[0]
                    dot = v1[0] * v2[0] + v1[1] * v2[1]
                    if abs(cross) < 1e-4 and dot > 0:
                        segs[i] = (p_a, p_b)
                        segs.pop(j)
                        merged = True
                        break
                if merged:
                    break
            if merged:
                break

    out = list(others)
    for idx, (p1, p2) in enumerate(segs):
        out.append(
            [
                SAtom("fp_line"),
                [SAtom("start"), SAtom(fmt_num(p1[0], 4)), SAtom(fmt_num(p1[1], 4))],
                [SAtom("end"), SAtom(fmt_num(p2[0], 4)), SAtom(fmt_num(p2[1], 4))],
                [SAtom("stroke"), [SAtom("width"), SAtom(fmt_num(width, 4))], [SAtom("type"), SAtom("solid")]],
                [SAtom("layer"), SStr(layer)],
                [SAtom("uuid"), SStr(det_uuid(f"merged_{layer}_{idx}_{p1}_{p2}"))],
            ]
        )
    return out


def _make_rect_lines(x1: float, y1: float, x2: float, y2: float, layer: str, width: float, tag: str) -> list[list]:
    pts = [(x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1)]
    out = []
    for k in range(4):
        ax, ay = pts[k]
        bx, by = pts[k + 1]
        out.append(
            [
                SAtom("fp_line"),
                [SAtom("start"), SAtom(fmt_num(ax, 4)), SAtom(fmt_num(ay, 4))],
                [SAtom("end"), SAtom(fmt_num(bx, 4)), SAtom(fmt_num(by, 4))],
                [SAtom("stroke"), [SAtom("width"), SAtom(fmt_num(width, 4))], [SAtom("type"), SAtom("solid")]],
                [SAtom("layer"), SStr(layer)],
                [SAtom("uuid"), SStr(det_uuid(f"{tag}_{k}"))],
            ]
        )
    return out


def build_footprint_from_pcb_node(
    raw_fp: list,
    fp_name: str,
    value_name: str,
    description: str,
    tags: str,
    courtyard_layer: str,
    min_silk_width: float,
) -> tuple[str, dict]:
    """Normalize an imported board footprint node into standalone KiCad 10 .kicad_mod text."""
    # Extract board placement rotation to restore pad local orientation
    at_node = find_one(raw_fp, "at")
    fp_rot = float(at_node[3]) if at_node and len(at_node) >= 4 else 0.0

    # Deep copy and separate graphics / pads / attr
    graphics: list[list] = []
    pads: list[list] = []
    attr_node = [SAtom("attr"), SAtom("smd")]
    for item in raw_fp[2:]:
        if not isinstance(item, list) or not item:
            continue
        tag = item[0]
        if tag == "attr":
            attr_node = parse_sexp(format_sexp(item))
        elif tag == "pad":
            p = parse_sexp(format_sexp(item))
            # Strip board net assignment
            p = [c for c in p if not (isinstance(c, list) and c and c[0] == "net")]
            # Restore local pad rotation when extracted from rotated board component
            p_at = find_one(p, "at")
            if p_at and len(p_at) >= 4 and abs(fp_rot) > 1e-6:
                local_rot = (float(p_at[3]) - fp_rot) % 360.0
                if abs(local_rot) < 1e-4 or abs(local_rot - 360.0) < 1e-4:
                    del p_at[3]
                else:
                    p_at[3] = SAtom(fmt_num(local_rot, 3))
            pads.append(p)
        elif tag.startswith("fp_"):
            g = parse_sexp(format_sexp(item))
            graphics.append(g)

    pads.sort(key=lambda p: natural_key(str(p[1])))

    # Normalize graphics by layer
    silks_nodes: list[list] = []
    fab_nodes: list[list] = []
    crtyd_nodes: list[list] = []
    other_nodes: list[list] = []
    mech_candidates: dict[str, list[list]] = {}

    for g in graphics:
        lay = _extract_node_layer(g) or ""
        if lay == "F.SilkS":
            _set_stroke_width(g, min_silk_width, min_only=True)
            silks_nodes.append(g)
        elif lay == "F.Fab":
            fab_nodes.append(g)
        elif lay == "F.CrtYd":
            crtyd_nodes.append(g)
        elif lay.startswith("User."):
            mech_candidates.setdefault(lay, []).append(g)
        else:
            other_nodes.append(g)

    pad_bbox = _bbox_of_pads(pads)
    silk_bbox = _bbox_of_graphics(silks_nodes)

    def _encloses(outer: tuple[float, float, float, float] | None, inner: tuple[float, float, float, float] | None) -> bool:
        if outer is None or inner is None:
            return True
        return (
            outer[0] <= inner[0] + 0.01
            and outer[1] <= inner[1] + 0.01
            and outer[2] >= inner[2] - 0.01
            and outer[3] >= inner[3] - 0.01
        )

    # Map courtyard layer (auto -> User.5/User.1/User.15 only if enclosing pads; body-sized User.* goes to F.Fab)
    chosen_crtyd_src = None
    if courtyard_layer != "none" and not crtyd_nodes:
        if courtyard_layer != "auto" and courtyard_layer in mech_candidates:
            chosen_crtyd_src = courtyard_layer
        elif courtyard_layer == "auto":
            for cand in ("User.5", "User.1", "User.15"):
                if cand in mech_candidates:
                    cand_box = _bbox_of_graphics(mech_candidates[cand])
                    if _encloses(cand_box, pad_bbox):
                        chosen_crtyd_src = cand
                        break
                    elif not any(g[0] != "fp_text" for g in fab_nodes):
                        # Smaller mechanical outline represents component body -> promote to F.Fab
                        for g in mech_candidates.pop(cand):
                            _set_node_layer(g, "F.Fab")
                            _set_stroke_width(g, 0.1, min_only=False)
                            fab_nodes.append(g)
        if chosen_crtyd_src:
            remapped = []
            for g in mech_candidates.pop(chosen_crtyd_src):
                _set_node_layer(g, "F.CrtYd")
                _set_stroke_width(g, 0.05, min_only=False)
                remapped.append(g)
            crtyd_nodes = _merge_collinear_lines(remapped, "F.CrtYd", 0.05)

    if courtyard_layer != "none" and not crtyd_nodes:
        boxes = [b for b in (pad_bbox, silk_bbox) if b is not None]
        if boxes:
            cx1 = min(b[0] for b in boxes) - 0.25
            cy1 = min(b[1] for b in boxes) - 0.25
            cx2 = max(b[2] for b in boxes) + 0.25
            cy2 = max(b[3] for b in boxes) + 0.25
            crtyd_nodes = _make_rect_lines(cx1, cy1, cx2, cy2, "F.CrtYd", 0.05, "synth_crtyd")
            chosen_crtyd_src = "synthesized"

    # Synthesize F.Fab if missing (copy body lines from F.SilkS or pad/silk bbox)
    has_fab_geom = any(g[0] != "fp_text" for g in fab_nodes)
    if not has_fab_geom:
        if silk_bbox is not None and len(silks_nodes) >= 4:
            # Find connected F.SilkS lines forming the main body outline (>= 50% of silk bbox span)
            sw = silk_bbox[2] - silk_bbox[0]
            sh = silk_bbox[3] - silk_bbox[1]
            body_lines = []
            for g in silks_nodes:
                if g[0] == "fp_line":
                    st, en = find_one(g, "start"), find_one(g, "end")
                    if st and en:
                        dx = abs(float(st[1]) - float(en[1]))
                        dy = abs(float(st[2]) - float(en[2]))
                        if dx >= sw * 0.45 or dy >= sh * 0.45:
                            body_lines.append(g)
            if len(body_lines) >= 4:
                for idx, g in enumerate(body_lines):
                    fg = parse_sexp(format_sexp(g))
                    _set_node_layer(fg, "F.Fab")
                    _set_stroke_width(fg, 0.1, min_only=False)
                    fab_nodes.append(fg)
            else:
                fab_nodes.extend(
                    _make_rect_lines(silk_bbox[0], silk_bbox[1], silk_bbox[2], silk_bbox[3], "F.Fab", 0.1, "synth_fab")
                )
        elif pad_bbox is not None:
            fab_nodes.extend(
                _make_rect_lines(pad_bbox[0], pad_bbox[1], pad_bbox[2], pad_bbox[3], "F.Fab", 0.1, "synth_fab")
            )

    if not any(g[0] == "fp_text" for g in fab_nodes):
        fab_nodes.append(
            [
                SAtom("fp_text"),
                SAtom("user"),
                SStr("${REFERENCE}"),
                [SAtom("at"), SAtom("0"), SAtom("0"), SAtom("0")],
                [SAtom("layer"), SStr("F.Fab")],
                [SAtom("uuid"), SStr(det_uuid("fp_text_ref"))],
                [SAtom("effects"), [SAtom("font"), [SAtom("size"), SAtom("1"), SAtom("1")], [SAtom("thickness"), SAtom("0.15")]]],
            ]
        )

    # Reference & Value Y positions cleanly outside courtyard / silkscreen
    all_outer = [b for b in (_bbox_of_graphics(crtyd_nodes), silk_bbox, pad_bbox) if b is not None]
    top_y = min(b[1] for b in all_outer) - 1.15 if all_outer else -2.5
    bot_y = max(b[3] for b in all_outer) + 1.15 if all_outer else 2.5

    def fp_prop(name: str, val: str, x: float, y: float, layer: str, hide: bool, size: float = 1.0) -> list:
        n: list = [
            SAtom("property"),
            SStr(name),
            SStr(val),
            [SAtom("at"), SAtom(fmt_num(x, 3)), SAtom(fmt_num(y, 3)), SAtom("0")],
            [SAtom("layer"), SStr(layer)],
        ]
        if hide:
            n.append([SAtom("hide"), SAtom("yes")])
        n.append([SAtom("uuid"), SStr(det_uuid(f"fp_prop_{name}"))])
        n.append(
            [SAtom("effects"), [SAtom("font"), [SAtom("size"), SAtom(fmt_num(size)), SAtom(fmt_num(size))], [SAtom("thickness"), SAtom("0.15")]]]
        )
        return n

    fp_node: list = [
        SAtom("footprint"),
        SStr(fp_name),
        [SAtom("version"), SAtom("20260206")],
        [SAtom("generator"), SStr("pcbnew")],
        [SAtom("generator_version"), SStr("10.0")],
        [SAtom("layer"), SStr("F.Cu")],
        [SAtom("descr"), SStr(description or f"Converted from Altium footprint {raw_fp[1]}")],
        [SAtom("tags"), SStr(tags or fp_name)],
        fp_prop("Reference", "REF**", 0.0, top_y, "F.SilkS", hide=False, size=1.0),
        fp_prop("Value", value_name, 0.0, bot_y, "F.Fab", hide=False, size=1.0),
        fp_prop("Datasheet", "", 0.0, 0.0, "F.Fab", hide=True, size=1.27),
        fp_prop("Description", "", 0.0, 0.0, "F.Fab", hide=True, size=1.27),
        attr_node,
        [SAtom("duplicate_pad_numbers_are_jumpers"), SAtom("no")],
    ]
    fp_node.extend(silks_nodes)
    fp_node.extend(fab_nodes)
    fp_node.extend(crtyd_nodes)
    fp_node.extend(other_nodes)
    # Keep custom paste polygons etc. that might have been on non-User layers, discard unused User.* unless requested
    fp_node.extend(pads)
    fp_node.append([SAtom("embedded_fonts"), SAtom("no")])

    meta = {
        "source_fp": str(raw_fp[1]),
        "pad_count": len(pads),
        "crtyd_source": chosen_crtyd_src or ("native" if crtyd_nodes else "none"),
    }
    return format_sexp(fp_node) + "\n", meta


# ---------------------------------------------------------------------------
# QA Verification (Pads, Silkscreen clearance, Bijection, Grid)
# ---------------------------------------------------------------------------


def _parse_pads_map(fp_node: list) -> dict[str, list[dict]]:
    """Map pad number -> list of pad parameter dicts."""
    out: dict[str, list[dict]] = {}
    for p in find_children(fp_node, "pad"):
        num = str(p[1])
        at = find_one(p, "at")
        sz = find_one(p, "size")
        layers = find_one(p, "layers")
        sm = find_one(p, "solder_mask_margin")
        out.setdefault(num, []).append(
            {
                "type": str(p[2]),
                "shape": str(p[3]),
                "x": float(at[1]),
                "y": float(at[2]),
                "rot": float(at[3]) if len(at) >= 4 else 0.0,
                "w": float(sz[1]),
                "h": float(sz[2]),
                "layers": set(str(x) for x in layers[1:]) if layers else set(),
                "solder_mask_margin": float(sm[1]) if sm else 0.0,
            }
        )
    return out


def _dist_seg_to_aabb(
    x1: float, y1: float, x2: float, y2: float, rx1: float, ry1: float, rx2: float, ry2: float
) -> float:
    def pt_d(px: float, py: float) -> float:
        cx = min(max(px, rx1), rx2)
        cy = min(max(py, ry1), ry2)
        return math.hypot(px - cx, py - cy)

    md = min(pt_d(x1, y1), pt_d(x2, y2))
    for k in range(1, 50):
        t = k / 50.0
        md = min(md, pt_d(x1 + t * (x2 - x1), y1 + t * (y2 - y1)))
    return md


def verify_outputs(
    sym_path: Path | None,
    mod_path: Path | None,
    ref_fp_node: list | None = None,
) -> dict:
    """Run automated QA assertions on generated KiCad symbol and/or footprint."""
    report: dict = {"passed": True, "checks": []}
    sym_pins: set[str] | None = None
    mod_pads_set: set[str] | None = None

    if mod_path is not None:
        mod_tree = parse_sexp(mod_path.read_text(encoding="utf-8"))
        mod_pads = _parse_pads_map(mod_tree)
        mod_pads_set = set(mod_pads.keys())

        if ref_fp_node is not None:
            ref_pads = _parse_pads_map(ref_fp_node)
            if set(mod_pads.keys()) != set(ref_pads.keys()):
                report["passed"] = False
                report["checks"].append(f"[FAIL] Pad set mismatch vs Altium import: {set(mod_pads) ^ set(ref_pads)}")
            else:
                max_xy, max_wh = 0.0, 0.0
                for k in mod_pads:
                    mlist = sorted(mod_pads[k], key=lambda d: (d["x"], d["y"]))
                    rlist = sorted(ref_pads[k], key=lambda d: (d["x"], d["y"]))
                    if len(mlist) != len(rlist):
                        report["passed"] = False
                        report["checks"].append(f"[FAIL] Pad '{k}' count mismatch")
                        continue
                    for mp, rp in zip(mlist, rlist):
                        max_xy = max(max_xy, abs(mp["x"] - rp["x"]), abs(mp["y"] - rp["y"]))
                        max_wh = max(max_wh, abs(mp["w"] - rp["w"]), abs(mp["h"] - rp["h"]))
                ok = max_xy <= 1e-4 and max_wh <= 1e-4
                if not ok:
                    report["passed"] = False
                report["checks"].append(
                    f"[{'PASS' if ok else 'FAIL'}] Pads vs Altium import ({len(mod_pads)} unique numbers): "
                    f"max_xy_err={max_xy:.6f}mm, max_wh_err={max_wh:.6f}mm"
                )

        # Silkscreen clearance against pad solder mask AABB
        min_center, min_edge = 1e9, 1e9
        silk_segs = []
        for ln in find_children(mod_tree, "fp_line"):
            if _extract_node_layer(ln) == "F.SilkS":
                st, en = find_one(ln, "start"), find_one(ln, "end")
                w = float(find_one(find_one(ln, "stroke"), "width")[1])
                silk_segs.append((float(st[1]), float(st[2]), float(en[1]), float(en[2]), w))
        if silk_segs and mod_pads:
            for x1, y1, x2, y2, w in silk_segs:
                for plist in mod_pads.values():
                    for p in plist:
                        pw, ph = p["w"], p["h"]
                        if abs(p["rot"] % 180.0 - 90.0) < 1e-3:
                            pw, ph = ph, pw
                        m = p["solder_mask_margin"]
                        d = _dist_seg_to_aabb(
                            x1, y1, x2, y2,
                            p["x"] - pw / 2.0 - m, p["y"] - ph / 2.0 - m,
                            p["x"] + pw / 2.0 + m, p["y"] + ph / 2.0 + m,
                        )
                        min_center = min(min_center, d)
                        min_edge = min(min_edge, d - w / 2.0)
            status = "PASS" if min_edge >= 0.0 else "WARN"
            report["checks"].append(
                f"[{status}] F.SilkS clearance to pad mask: centerline_min={min_center:.4f}mm, edge_min={min_edge:.4f}mm"
            )

    if sym_path is not None:
        sym_tree = parse_sexp(sym_path.read_text(encoding="utf-8"))
        syms = find_children(sym_tree, "symbol")
        if not syms:
            report["passed"] = False
            report["checks"].append("[FAIL] No symbol found in .kicad_sym")
        else:
            main_sym = syms[0]
            units = find_children(main_sym, "symbol")
            pins: list[str] = []
            max_grid = 0.0
            for u in units:
                for p in find_children(u, "pin"):
                    at = find_one(p, "at")
                    num = str(find_one(p, "number")[1])
                    tx, ty = float(at[1]), float(at[2])
                    max_grid = max(max_grid, abs(tx - round(tx / 2.54) * 2.54), abs(ty - round(ty / 2.54) * 2.54))
                    pins.append(num)
            sym_pins = set(pins)
            dup = len(pins) - len(sym_pins)
            grid_tag = "PASS" if max_grid <= 1e-4 else "INFO"
            report["checks"].append(
                f"[{grid_tag}] Symbol '{main_sym[1]}': {len(units)} unit(s), {len(pins)} pins "
                f"({len(sym_pins)} unique, {dup} stacked), max_2.54mm_grid_dev={max_grid:.4f}mm"
            )

    if sym_pins is not None and mod_pads_set is not None:
        only_sym = sorted(sym_pins - mod_pads_set, key=natural_key)
        only_fp = sorted(mod_pads_set - sym_pins, key=natural_key)
        ok = not only_sym and not only_fp
        if not ok:
            report["passed"] = False
        report["checks"].append(
            f"[{'PASS' if ok else 'FAIL'}] Pin<->Pad bijection ({len(sym_pins)}/{len(mod_pads_set)})"
            + ("" if ok else f" only_sym={only_sym[:8]} only_fp={only_fp[:8]}")
        )

    return report


# ---------------------------------------------------------------------------
# Visual preview (SVG export + optional headless browser PNG)
# ---------------------------------------------------------------------------


def export_previews(
    kicad_cli: str,
    sym_path: Path | None,
    mod_dir: Path | None,
    preview_dir: Path,
    fp_name: str | None,
) -> None:
    """Export KiCad SVGs and optionally rasterize PNG check sheets to preview_dir."""
    preview_dir.mkdir(parents=True, exist_ok=True)
    sym_svgs: list[Path] = []
    fp_svg: Path | None = None

    if sym_path is not None:
        sym_svg_dir = preview_dir / "sym"
        sym_svg_dir.mkdir(parents=True, exist_ok=True)
        run_cmd([kicad_cli, "sym", "export", "svg", "-o", str(sym_svg_dir), str(sym_path)])
        sym_svgs = sorted(sym_svg_dir.glob("*.svg"), key=lambda p: natural_key(p.stem))

    if mod_dir is not None and fp_name:
        fp_svg_dir = preview_dir / "fp"
        fp_svg_dir.mkdir(parents=True, exist_ok=True)
        run_cmd(
            [
                kicad_cli,
                "fp",
                "export",
                "svg",
                "-l",
                "F.Cu,F.Mask,F.Paste,F.SilkS,F.Fab,F.CrtYd",
                "-o",
                str(fp_svg_dir),
                str(mod_dir),
            ]
        )
        cand = fp_svg_dir / f"{fp_name}.svg"
        fp_svg = cand if cand.is_file() else next(fp_svg_dir.glob("*.svg"), None)

    cards = []
    for p in sym_svgs:
        rel = p.relative_to(preview_dir).as_posix()
        cards.append(f'<div class="card"><h3>{p.stem}</h3><img src="{rel}"></div>')
    if fp_svg:
        rel = fp_svg.relative_to(preview_dir).as_posix()
        cards.append(f'<div class="card dark"><h3>Footprint: {fp_svg.stem}</h3><img src="{rel}"></div>')

    preview_html = preview_dir / "preview.html"
    preview_html.write_text(
        "<!DOCTYPE html><html><head><meta charset='utf-8'><style>"
        "body{background:#1e1e1e;color:#eee;font-family:sans-serif;margin:16px;}"
        ".grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(360px,1fr));gap:16px;}"
        ".card{background:#fff;color:#111;border-radius:6px;padding:10px;text-align:center;}"
        ".card.dark{background:#111418;color:#eee;}"
        ".card h3{margin:0 0 8px 0;font-size:14px;}"
        ".card img{max-width:100%;max-height:460px;object-fit:contain;}"
        "</style></head><body><div class='grid'>"
        + "\n".join(cards)
        + "</div></body></html>\n",
        encoding="utf-8",
    )

    browser = find_headless_browser()
    if browser:
        prof = Path(tempfile.mkdtemp(prefix="ad2kicad_edge_"))
        try:
            subprocess.run(
                [
                    browser,
                    "--headless=new",
                    "--disable-gpu",
                    f"--user-data-dir={prof}",
                    "--window-size=1600,1000",
                    f"--screenshot={preview_dir / 'preview.png'}",
                    preview_html.as_uri(),
                ],
                capture_output=True,
                timeout=30,
            )
            if fp_svg:
                fp_html = preview_dir / "fp_large.html"
                fp_rel = fp_svg.relative_to(preview_dir).as_posix()
                fp_html.write_text(
                    "<!DOCTYPE html><html><body style='margin:0;background:#111418;display:flex;"
                    "justify-content:center;align-items:center;height:100vh;'>"
                    f"<img src='{fp_rel}' style='width:760px;height:940px;object-fit:contain;'>"
                    "</body></html>\n",
                    encoding="utf-8",
                )
                subprocess.run(
                    [
                        browser,
                        "--headless=new",
                        "--disable-gpu",
                        f"--user-data-dir={prof}",
                        "--window-size=900,1050",
                        f"--screenshot={preview_dir / 'fp_large.png'}",
                        fp_html.as_uri(),
                    ],
                    capture_output=True,
                    timeout=30,
                )
        finally:
            shutil.rmtree(prof, ignore_errors=True)


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------


def cmd_inspect(args: argparse.Namespace) -> int:
    if not args.sch and not args.pcb:
        raise ValueError("Pass at least one of --sch or --pcb")

    if args.sch:
        sch = Path(args.sch)
        comps = extract_sch_components(parse_schdoc_records(sch))
        print(f"=== SchDoc Components ({sch.name}) ===")
        for c in comps:
            print(
                f"  cid={c['cid']:4d} | Des={c['designator'] or '-':<8} | "
                f"LibRef={c['libref']:<24} | parts={c['part_count']} | pins={c['pin_count']:3d} | "
                f"FP={c['fp_model'] or '-'} | recs={','.join(c['rec_types'])}"
            )

    if args.pcb:
        pcb = Path(args.pcb)
        kicad_cli = find_kicad_cli(args.kicad_cli)
        with tempfile.TemporaryDirectory(prefix="ad2kicad_insp_") as td:
            tmp_pcb = Path(td) / "import.kicad_pcb"
            tree = import_pcb_with_kicad(pcb, kicad_cli, tmp_pcb)
            fps = summarize_pcb_footprints(tree)
            print(f"=== PcbDoc Footprints ({pcb.name}) ===")
            for f in fps:
                print(
                    f"  [{f['index']:3d}] Ref={f['ref'] or '-':<8} | Value={f['value'] or '-':<16} | "
                    f"FP={f['name']:<34} | pads={f['pad_count']:3d} | layers={','.join(f['layers'])}"
                )
    return 0


def cmd_convert(args: argparse.Namespace) -> int:
    if not args.sch and not args.pcb:
        raise ValueError("Pass at least one of --sch or --pcb")

    kicad_cli = find_kicad_cli(args.kicad_cli)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    sym_path: Path | None = None
    mod_dir: Path | None = None
    mod_path: Path | None = None
    ref_fp_node: list | None = None
    fp_name: str | None = None

    with tempfile.TemporaryDirectory(prefix="ad2kicad_conv_") as td:
        tmp_dir = Path(td)

        # Inspect PCB first if present so we can resolve default footprint name
        selected_fp: dict | None = None
        if args.pcb:
            pcb = Path(args.pcb)
            tree = import_pcb_with_kicad(pcb, kicad_cli, tmp_dir / "imported.kicad_pcb")
            fps = summarize_pcb_footprints(tree)
            selected_fp = select_pcb_footprint(fps, args.footprint)
            ref_fp_node = selected_fp["node"]

        # Resolve names
        sch_comp_name: str | None = None
        if args.sch:
            comps = extract_sch_components(parse_schdoc_records(Path(args.sch)))
            sch_comp = select_sch_component(comps, args.component)
            sch_comp_name = sch_comp["libref"] or sch_comp["designator"]

        raw_fp_base = selected_fp["name"].split(":")[-1] if selected_fp else None
        lib_name = args.name or sch_comp_name or raw_fp_base or "Converted_Part"
        sym_name = args.symbol_name or lib_name
        fp_name = args.footprint_name or lib_name

        if args.sch:
            fp_binding = f"{lib_name}:{fp_name}" if (args.pcb or args.footprint_name) else ""
            sym_text, sym_meta = build_symbol_from_schdoc(
                sch_path=Path(args.sch),
                symbol_name=sym_name,
                footprint_ref=fp_binding,
                component_selector=args.component,
                pin_length_arg=args.pin_length,
                pin_pitch_arg=args.pin_pitch,
                electrical_mode=args.electrical_mode,
                keywords=args.keywords or "",
                description=args.description or "",
                manufacturer=args.manufacturer or "",
                mpn=args.mpn or "",
            )
            sym_path = out_dir / f"{lib_name}.kicad_sym"
            sym_path.write_text(sym_text, encoding="utf-8", newline="\n")
            run_cmd([kicad_cli, "sym", "upgrade", "--force", str(sym_path)])
            print(
                f"[OK] Symbol: {sym_path} "
                f"(symbol={sym_name}, units={sym_meta['part_count']}, pins={len(sym_meta['pin_numbers'])})"
            )

        if args.pcb and selected_fp is not None:
            mod_text, fp_meta = build_footprint_from_pcb_node(
                raw_fp=selected_fp["node"],
                fp_name=fp_name,
                value_name=sym_name,
                description=args.description or "",
                tags=args.keywords or "",
                courtyard_layer=args.courtyard_layer,
                min_silk_width=args.min_silk_width,
            )
            mod_dir = out_dir / f"{lib_name}.pretty"
            mod_dir.mkdir(parents=True, exist_ok=True)
            mod_path = mod_dir / f"{fp_name}.kicad_mod"
            mod_path.write_text(mod_text, encoding="utf-8", newline="\n")
            run_cmd([kicad_cli, "fp", "upgrade", "--force", str(mod_dir)])
            print(
                f"[OK] Footprint: {mod_path} "
                f"(pads={fp_meta['pad_count']}, crtyd={fp_meta['crtyd_source']})"
            )

        qa = verify_outputs(sym_path, mod_path, ref_fp_node)
        for line in qa["checks"]:
            print(line)

        if args.preview:
            export_previews(kicad_cli, sym_path, mod_dir, Path(args.preview), fp_name)
            print(f"[OK] Previews exported to: {args.preview}")

        if not qa["passed"]:
            return 1
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    if not args.sym and not args.mod:
        raise ValueError("Pass at least one of --sym or --mod")
    ref_fp_node = None
    with tempfile.TemporaryDirectory(prefix="ad2kicad_ver_") as td:
        if args.pcb_ref:
            pcb_ref = Path(args.pcb_ref)
            if pcb_ref.suffix.lower() == ".pcbdoc":
                kicad_cli = find_kicad_cli(args.kicad_cli)
                tree = import_pcb_with_kicad(pcb_ref, kicad_cli, Path(td) / "ref.kicad_pcb")
            else:
                tree = parse_sexp(pcb_ref.read_text(encoding="utf-8"))
            fps = summarize_pcb_footprints(tree)
            ref_fp_node = select_pcb_footprint(fps, args.footprint)["node"]

        qa = verify_outputs(
            Path(args.sym) if args.sym else None,
            Path(args.mod) if args.mod else None,
            ref_fp_node,
        )
        for line in qa["checks"]:
            print(line)
        return 0 if qa["passed"] else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Altium Designer -> KiCad 10 library pipeline")
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("inspect", help="Inspect components/footprints in AD SchDoc/PcbDoc")
    pi.add_argument("--sch", help="Path to Altium .SchDoc")
    pi.add_argument("--pcb", help="Path to Altium .PcbDoc")
    pi.add_argument("--kicad-cli", help="Explicit path to kicad-cli executable")
    pi.set_defaults(func=cmd_inspect)

    pc = sub.add_parser("convert", help="Convert AD SchDoc/PcbDoc to KiCad 10 symbol & footprint")
    pc.add_argument("--sch", help="Path to Altium .SchDoc")
    pc.add_argument("--pcb", help="Path to Altium .PcbDoc")
    pc.add_argument("--out", required=True, help="Output directory for KiCad libraries")
    pc.add_argument("--name", help="Library & default symbol/footprint name")
    pc.add_argument("--symbol-name", help="Override symbol name")
    pc.add_argument("--footprint-name", help="Override footprint name")
    pc.add_argument("--component", help="Component LIBREFERENCE or Designator in .SchDoc")
    pc.add_argument("--footprint", help="Footprint Reference or name in .PcbDoc")
    pc.add_argument("--pin-length", default="5.08", help="Pin length in mm or 'auto' (default: 5.08)")
    pc.add_argument("--pin-pitch", default="2.54", help="Target pin pitch in mm (e.g. 2.54) or 'keep' (default: 2.54)")
    pc.add_argument("--electrical-mode", choices=("passive", "preserve"), default="passive")
    pc.add_argument("--courtyard-layer", default="auto", help="auto | none | User.5 | User.1 | User.15")
    pc.add_argument("--min-silk-width", type=float, default=0.12, help="Minimum F.SilkS line width in mm")
    pc.add_argument("--keywords", default="", help="Search keywords / footprint tags")
    pc.add_argument("--description", default="", help="Symbol and footprint description")
    pc.add_argument("--manufacturer", default="", help="Manufacturer property")
    pc.add_argument("--mpn", default="", help="MPN property")
    pc.add_argument("--preview", help="Optional output folder for SVG/PNG visual inspection")
    pc.add_argument("--kicad-cli", help="Explicit path to kicad-cli executable")
    pc.set_defaults(func=cmd_convert)

    pv = sub.add_parser("verify", help="Verify KiCad symbol and/or footprint QA checks")
    pv.add_argument("--sym", help="Path to .kicad_sym")
    pv.add_argument("--mod", help="Path to .kicad_mod")
    pv.add_argument("--pcb-ref", help="Optional .PcbDoc or .kicad_pcb reference for pad comparison")
    pv.add_argument("--footprint", help="Footprint selector inside --pcb-ref")
    pv.add_argument("--kicad-cli", help="Explicit path to kicad-cli executable")
    pv.set_defaults(func=cmd_verify)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
