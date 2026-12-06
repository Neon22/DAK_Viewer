#!/usr/bin/env python3
"""Presentation, chart rendering, export formatting, and batch triage for `.stp` patterns.

This module consumes parsed `dak_stp.DAKPatternConverter` instances (with zero
binary format parsing of its own) and produces all downstream outputs:
  - 8-bit indexed-color PNG images (pure stdlib `zlib` + `struct`, no Pillow)
  - Graphical Japanese JIS-convention knitting charts (vector SVG)
  - Structured JSON exports and compact metadata summaries
  - Fault-tolerant batch directory triage summaries

Coordinate & Orientation Conventions
------------------------------------
`DAKPatternConverter.color_pattern` and `.stitch_pattern` store row `0` as the
bottom-most knitted row (`row_order = "bottom_to_top"`).
  - PNG scanlines are top-down: `encode_indexed_png(..., top_down=True)`
    reverses rows so row `height - 1` appears at the top of the image.
  - Japanese JIS charts number rows bottom-to-top (`1` at bottom) and stitches
    right-to-left (`1` at right edge), placing RS row arrows (`←`) on the right
    and WS row arrows (`→`) on the left unless `circular_not_flat` is set.

Maintainer / Extension Guide
----------------------------
* Adding a new stitch vector icon:
  1. Ensure the stitch byte (`SPchar`) is named in `dak_stp.STITCH_FONT_NAMES`.
  2. Map `SPchar -> icon_key` in `STITCH_ICON_KEYS` below.
  3. Add the matching JIS SVG drawing branch in `jis_symbol_svg()` (and the
     HTML5 Canvas / toolbar SVG path in `app.py` if displayed in the UI).
* Adding a new JSON field: update `pattern_to_json_dict()`. Core keys
  (`colors`, `color_pattern`, `stitch_palette`, `symbol_pattern`) are always
  emitted; optional header/metadata sections belong under `payload["extra"]`.
* Adding a batch scanner column: add the field to BOTH the `try` and `except`
  return dictionaries in `scan_stp_summary()` so corrupt files keep a uniform
  schema for downstream tables and filters.
"""

import html
import json
import struct
import zlib

import dak_stp

__all__ = [
    "STITCH_ICON_KEYS",
    "stitch_icon_key",
    "cell_icon_key",
    "inspect_png_chunks",
    "encode_indexed_png",
    "write_indexed_png",
    "jis_symbol_svg",
    "render_japanese_chart_svg",
    "pattern_to_json_dict",
    "pattern_to_json",
    "pattern_summary",
    "scan_stp_summary",
]

# Maps DesignaKnit SPchar byte values to vector icon keys.
# Symbols omitted here fall back to text stitch names in renderers.
STITCH_ICON_KEYS = {
    0x20: "knit",
    0x2E: "purl",
    0x30: "hold",
    0x32: "tuck",
    0x34: "tuck_alt",
    0x2B: "tuck",
    0x3D: "slip",
    0x22: "transfer",
    0x23: "miss",
    0x83: "yo",
    0x84: "k2tog",
    0x85: "ssk",
    0x86: "cdd",
    0x87: "m1l",
    0x88: "m1r",
    0x89: "p2tog",
    0x8A: "skpo",
}


def stitch_icon_key(stitch):
    """Return the icon key for a `DAKStitch`, or None to fall back to text."""
    if stitch is None:
        return None
    return STITCH_ICON_KEYS.get(stitch.symbol)


def cell_icon_key(cell):
    """Return the icon key for a resolved `Cell` (stitch or cable slice)."""
    if cell is None:
        return None
    if cell.cable is not None:
        return "cable_r" if cell.cable.crosses_right else "cable_l"
    return stitch_icon_key(cell.stitch)


# ---------------------------------------------------------------------------
# Pure-stdlib Indexed-Color PNG Encoder (zero Pillow)
# ---------------------------------------------------------------------------

def _png_chunk(tag, payload):
    """Wrap a 4-byte chunk tag and payload with big-endian length and CRC32."""
    body = tag + payload
    crc = zlib.crc32(body) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + body + struct.pack(">I", crc)


def inspect_png_chunks(png_bytes):
    """Return a list of `(tag, offset, payload_size)` tuples for a PNG stream."""
    if png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG byte stream")
    pos = 8
    chunks = []
    while pos + 12 <= len(png_bytes):
        length = struct.unpack_from(">I", png_bytes, pos)[0]
        tag = png_bytes[pos + 4 : pos + 8].decode("ascii", "replace")
        chunks.append((tag, pos, length))
        pos += 12 + length
        if tag == "IEND":
            break
    return chunks


def encode_indexed_png(conv, palette_mode="compact", top_down=True):
    """Encode a parsed pattern's color matrix as an 8-bit indexed PNG (`color_type=3`).

    Args:
        conv: Parsed `dak_stp.DAKPatternConverter` instance.
        palette_mode:
            `"compact"` — PLTE contains only colors referenced in `color_pattern`
            (indices `0..K-1`), minimizing file size.
            `"full71"` — PLTE contains all 71 palette slots (`0..70`), preserving
            the raw `.stp` palette slot indices directly in IDAT pixels.
        top_down: When `True` (default), emit the top knitted row first as PNG
            scanline 0; set `False` to preserve raw bottom-up `.stp` row order.
    """
    if not conv.color_pattern or conv.width <= 0 or conv.height <= 0:
        raise dak_stp.STPError("no parsed pattern available to export")

    if palette_mode == "compact":
        used = conv.used_colors()
        index_map = {col_idx: pi for pi, col_idx in enumerate(used)}
        palette_rgb = [conv.color_of(col_idx).rgb_tuple for col_idx in used]
    elif palette_mode == "full71":
        max_slot = max(
            [conv.max_colors] + [idx + 1 for idx in conv.colors.keys() if idx < 256]
        )
        index_map = {i: i for i in range(max_slot)}
        palette_rgb = [conv.color_of(i).rgb_tuple for i in range(max_slot)]
    else:
        raise ValueError("palette_mode must be 'compact' or 'full71'")

    plte = bytearray()
    for r, g, b in palette_rgb:
        plte.extend((r & 0xFF, g & 0xFF, b & 0xFF))

    rows = conv.color_pattern[::-1] if top_down else conv.color_pattern
    raw_scanlines = bytearray()
    for row in rows:
        raw_scanlines.append(0)  # PNG filter type 0 (None) per scanline
        for val in row:
            raw_scanlines.append(index_map.get(val, 0))

    # IHDR: width, height, bit_depth=8, color_type=3 (indexed), compression=0, filter=0, interlace=0
    ihdr = struct.pack(">IIBBBBB", conv.width, conv.height, 8, 3, 0, 0, 0)
    idat = zlib.compress(bytes(raw_scanlines), 9)

    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"PLTE", bytes(plte))
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def write_indexed_png(conv, output_path, palette_mode="compact", top_down=True):
    """Write an 8-bit indexed PNG to `output_path` and return the byte count."""
    png_bytes = encode_indexed_png(
        conv, palette_mode=palette_mode, top_down=top_down
    )
    with open(output_path, "wb") as f:
        f.write(png_bytes)
    return len(png_bytes)


# ---------------------------------------------------------------------------
# Structured JSON Export & Pattern Summary
# ---------------------------------------------------------------------------

def pattern_to_json_dict(conv, include_extra=True):
    """Build a JSON-serializable dict of colors, color matrix, and stitch matrix.

    Both `color_pattern` and `symbol_pattern` preserve the native `.stp`
    bottom-to-top row order (`row 0` is the first knitted row). Set
    `include_extra=False` to omit header/notes/cables/definitions metadata.
    """
    if not conv.header:
        raise dak_stp.STPError("no parsed pattern available to export")
    h = conv.header
    cells_grid = conv.stitch_cells()
    used_color_set = set(conv.used_colors())
    used_stitch_ids = sorted(
        {v for row in conv.stitch_pattern for v in row if not (v & conv.cable_flag)}
    )

    payload = {
        "filename": conv.filename,
        "width": conv.width,
        "height": conv.height,
        "row_order": "bottom_to_top",
        "colors": [
            {
                "index": c.index,
                "symbol": c.symbol,
                "symbol_char": c.symbol_char,
                "name": c.name,
                "rgb": list(c.rgb_tuple),
                "hex_rgb": c.hex_rgb,
                "box_position": c.number,
                "flags": c.flags,
                "used_in_pattern": c.index in used_color_set,
            }
            for c in conv.color_list
            if c.defined or c.index in used_color_set
        ],
        "color_pattern": [list(row) for row in conv.color_pattern],
        "stitch_palette": [
            {
                "index": st.number,
                "symbol": st.symbol,
                "symbol_char": st.symbol_char,
                "name": st.name,
                "flags": st.flags,
                "referenced_in_pattern": st.number in used_stitch_ids,
            }
            for st in conv.stitch_list
            if st.defined
        ],
        "symbol_pattern": [
            [
                {
                    "raw": int(conv.stitch_pattern[r][c]),
                    "kind": "cable" if cell.cable is not None else "stitch",
                    "name": cell.display_name,
                    **(
                        {
                            "cable_id": cell.cable.id,
                            "cable_offset": cell.cable_offset,
                            "abbreviation": cell.cable.abbreviation,
                        }
                        if cell.cable is not None
                        else {
                            "stitch_index": cell.stitch.number,
                            "symbol": cell.stitch.symbol,
                            "symbol_char": cell.stitch.symbol_char,
                        }
                    ),
                }
                for c, cell in enumerate(row_cells)
            ]
            for r, row_cells in enumerate(cells_grid)
        ],
    }

    if include_extra:
        extra = {
            "file_size": len(conv.raw_bytes),
            "header": {
                "format": getattr(h, "file_format", "STP (D7c)"),
                "magic": h.magic.decode("ascii", "replace") if getattr(h, "magic", None) else "D7c",
                "version": h.version,
                "repeats": [h.xrepeats, h.yrepeats],
                "main_colour": h.main_colour,
                "cway_method": h.cway_method,
                "stitch_font_number": h.stitch_font_number,
                "font_name": h.font_name,
                "start_hknitting_at_left": bool(h.start_hknitting_at_left),
                "circular_not_flat": bool(h.circular_not_flat),
                "start_hknitting_wrong_side": bool(h.start_hknitting_wrong_side),
                "has_colour_pattern": bool(h.has_colour_pattern),
                "has_stitch_pattern": bool(h.has_stitch_pattern),
                "stp_use_changer": h.stp_use_changer,
                "e6000_tech_num": h.e6000_tech_num,
                "e8000_tech_num": h.e8000_tech_num,
                "pattern_collection_number": h.pattern_collection_number,
            },
        }
        if conv.notes:
            extra["notes"] = list(conv.notes)
        if conv.cables:
            extra["cables"] = [
                {
                    "id": cab.id,
                    "standard_number": cab.standard_number,
                    "width": cab.width,
                    "front": cab.front,
                    "back": cab.back,
                    "crosses_right": cab.crosses_right,
                    "code": cab.code,
                    "source": cab.source,
                    "name": cab.name,
                    "abbreviation": cab.abbreviation,
                    "knit_purl": cab.knit_purl(),
                    "description": cab.description,
                }
                for cab in conv.cables
            ]
        if conv.stitch_definitions:
            extra["stitch_definitions"] = [
                {
                    "symbol": sd.symbol,
                    "abbreviations": dict(zip(dak_stp.SYMBDEF_SLOTS, sd.abbreviations)),
                    "instructions": dict(zip(dak_stp.SYMBDEF_SLOTS, sd.instructions)),
                }
                for sd in conv.stitch_definitions
            ]
        active_cc = [
            {
                "row": r + 1,
                "slots": [
                    {"color_index": ci, "active": act}
                    for ci, act in conv.row_yarn_slots(r)
                ],
            }
            for r in range(conv.height)
            if conv.row_yarn_slots(r)
        ]
        if active_cc:
            extra["colour_changer_rows"] = active_cc
        if conv.pubrec:
            extra["pubrec"] = {
                "shape_fn": conv.pubrec.shape_fn,
                "notations": [
                    {
                        "feature": n.feature,
                        "font_name": n.font_name,
                        "font_size": n.font_size,
                        "lines": n.lines,
                    }
                    for n in conv.pubrec.notations
                ],
            }
        if conv.trace_image:
            ti = conv.trace_image
            extra["trace_image"] = {
                "file_name": ti.file_name,
                "mid_x_mm": ti.mid_x_mm,
                "mid_y_mm": ti.mid_y_mm,
                "width_mm": ti.width_mm,
                "height_mm": ti.height_mm,
                "brightness": ti.brightness,
                "tint": ti.tint,
                "quality": ti.quality,
                "image_type": ti.image_type,
            }
        if conv.warnings:
            extra["warnings"] = list(conv.warnings)
        payload["extra"] = extra

    return payload


def pattern_to_json(conv, indent=2, include_extra=True):
    """Serialize `pattern_to_json_dict(conv, include_extra)` to a UTF-8 JSON string."""
    return json.dumps(
        pattern_to_json_dict(conv, include_extra=include_extra),
        indent=indent,
        ensure_ascii=False,
    )


def pattern_summary(conv):
    """Return a lightweight CLI-friendly summary dictionary for a parsed pattern."""
    h = conv.header
    return {
        "filename": conv.filename,
        "file_size": len(conv.raw_bytes),
        "width": conv.width,
        "height": conv.height,
        "repeats": [h.xrepeats, h.yrepeats] if h else [1, 1],
        "cway_method": h.cway_method if h else 0,
        "version": h.version if h else 0,
        "colors_used": [
            {
                "index": i,
                "symbol": conv.color_of(i).symbol_char or "?",
                "name": conv.color_of(i).name,
                "rgb": conv.color_of(i).hex_rgb,
            }
            for i in conv.used_colors()
        ],
        "stitch_types": [
            {
                "index": s.number,
                "symbol": s.symbol,
                "symbol_char": s.symbol_char,
                "name": s.name,
                "flags": s.flags,
            }
            for s in conv.stitch_list
            if s.defined
        ],
        "cables": [
            {
                "id": c.id,
                "code": c.code,
                "name": c.name,
                "abbreviation": c.abbreviation,
                "knit_purl": c.knit_purl(),
            }
            for c in conv.cables
        ],
        "notes": conv.notes,
        "warnings": conv.warnings,
    }


# ---------------------------------------------------------------------------
# Graphical Japanese Knitting Chart (JIS Conventions) SVG Renderer
# ---------------------------------------------------------------------------

def jis_symbol_svg(x, y, cs, icon_key, stroke, label_fallback):
    """Render a standard Japanese JIS knitting symbol inside cell (x, y, cs)."""
    p = cs * 0.20
    x0, y0 = x + p, y + p
    x1, y1 = x + cs - p, y + cs - p
    xm, ym = x + cs * 0.5, y + cs * 0.5
    sw = max(1.2, cs * 0.085)

    if icon_key == "knit":
        return f'<line x1="{xm:.2f}" y1="{y0:.2f}" x2="{xm:.2f}" y2="{y1:.2f}" stroke="{stroke}" stroke-width="{sw:.2f}" stroke-linecap="round"/>'
    if icon_key == "purl":
        return f'<line x1="{x0:.2f}" y1="{ym:.2f}" x2="{x1:.2f}" y2="{ym:.2f}" stroke="{stroke}" stroke-width="{sw:.2f}" stroke-linecap="round"/>'
    if icon_key == "yo":
        r = cs * 0.23
        return f'<circle cx="{xm:.2f}" cy="{ym:.2f}" r="{r:.2f}" fill="none" stroke="{stroke}" stroke-width="{sw:.2f}"/>'
    if icon_key in ("k2tog", "p2tog"):
        tx, ty = x + cs * 0.56, y + cs * 0.44
        extra = (
            f'<line x1="{x0:.2f}" y1="{y0 + cs*0.18:.2f}" x2="{xm:.2f}" y2="{y0 + cs*0.18:.2f}" stroke="{stroke}" stroke-width="{sw:.2f}" stroke-linecap="round"/>'
            if icon_key == "p2tog"
            else ""
        )
        return (
            f'<path d="M{x0:.2f} {y1:.2f} L{x1:.2f} {y0:.2f} M{tx:.2f} {ty:.2f} L{x1:.2f} {y1:.2f}" '
            f'fill="none" stroke="{stroke}" stroke-width="{sw:.2f}" stroke-linecap="round"/>'
            + extra
        )
    if icon_key in ("ssk", "skpo"):
        tx, ty = x + cs * 0.44, y + cs * 0.44
        return (
            f'<path d="M{x1:.2f} {y1:.2f} L{x0:.2f} {y0:.2f} M{tx:.2f} {ty:.2f} L{x0:.2f} {y1:.2f}" '
            f'fill="none" stroke="{stroke}" stroke-width="{sw:.2f}" stroke-linecap="round"/>'
        )
    if icon_key == "cdd":
        return (
            f'<path d="M{xm:.2f} {y0:.2f} L{xm:.2f} {y1:.2f} M{x0:.2f} {y1:.2f} L{xm:.2f} {ym:.2f} L{x1:.2f} {y1:.2f}" '
            f'fill="none" stroke="{stroke}" stroke-width="{sw:.2f}" stroke-linecap="round" stroke-linejoin="round"/>'
        )
    if icon_key in ("tuck", "tuck_alt"):
        base = f'<path d="M{x0:.2f} {y1:.2f} L{xm:.2f} {y0:.2f} L{x1:.2f} {y1:.2f}" fill="none" stroke="{stroke}" stroke-width="{sw:.2f}" stroke-linecap="round" stroke-linejoin="round"/>'
        if icon_key == "tuck_alt":
            base += f'<line x1="{x0:.2f}" y1="{y1 + cs*0.08:.2f}" x2="{x1:.2f}" y2="{y1 + cs*0.08:.2f}" stroke="{stroke}" stroke-width="{sw*0.85:.2f}" stroke-linecap="round"/>'
        return base
    if icon_key == "slip":
        return f'<path d="M{x0:.2f} {y0:.2f} L{xm:.2f} {y1:.2f} L{x1:.2f} {y0:.2f}" fill="none" stroke="{stroke}" stroke-width="{sw:.2f}" stroke-linecap="round" stroke-linejoin="round"/>'
    if icon_key == "miss":
        return (
            f'<path d="M{x0:.2f} {y + cs*0.38:.2f} L{x1:.2f} {y + cs*0.38:.2f} '
            f'M{x0:.2f} {y + cs*0.62:.2f} L{x1:.2f} {y + cs*0.62:.2f}" '
            f'stroke="{stroke}" stroke-width="{sw:.2f}" stroke-linecap="round"/>'
        )
    if icon_key == "hold":
        return f'<circle cx="{xm:.2f}" cy="{ym:.2f}" r="{cs*0.16:.2f}" fill="{stroke}"/>'
    if icon_key in ("m1l", "m1r"):
        r = cs * 0.16
        return (
            f'<path d="M{x0:.2f} {y1:.2f} C{x0:.2f} {y0:.2f}, {x1:.2f} {y0:.2f}, {x1:.2f} {y1:.2f}" '
            f'fill="none" stroke="{stroke}" stroke-width="{sw:.2f}" stroke-linecap="round"/>'
            f'<circle cx="{xm:.2f}" cy="{ym + r*0.4:.2f}" r="{r*0.55:.2f}" fill="none" stroke="{stroke}" stroke-width="{sw*0.85:.2f}"/>'
        )
    if icon_key == "transfer":
        return (
            f'<path d="M{xm:.2f} {y1:.2f} L{xm:.2f} {y0:.2f} M{x0:.2f} {ym:.2f} L{xm:.2f} {y0:.2f} L{x1:.2f} {ym:.2f}" '
            f'fill="none" stroke="{stroke}" stroke-width="{sw:.2f}" stroke-linecap="round" stroke-linejoin="round"/>'
        )
    txt = html.escape((label_fallback or "?")[:3])
    fs = max(7.0, cs * 0.38)
    return (
        f'<text x="{xm:.2f}" y="{ym + fs*0.35:.2f}" text-anchor="middle" '
        f'font-family="Inter, sans-serif" font-size="{fs:.1f}" font-weight="600" fill="{stroke}">{txt}</text>'
    )


def render_japanese_chart_svg(conv, show_colors=True, cell_size=24):
    """Generate a graphical Japanese-style knitting chart SVG (JIS conventions).

    Conventions applied from extracted `.stp` metadata:
      - Rows run bottom-to-top (Row 1 at bottom, Row `height` at top).
      - Columns are numbered right-to-left (1 at right edge, `width` at left).
      - Flat knitting (`circular_not_flat == 0`): odd RS rows are labeled on
        the right (`← N`), even WS rows on the left (`N →`). Circular knitting
        places all row labels on the right margin (`← N`).
      - Major 5-stitch / 5-row accent rules count from the bottom-right origin.
      - Performance: when `show_colors=True`, the most frequent yarn color is
        painted as one background rectangle so individual cells only emit
        `<rect>` elements when they differ from the dominant color.
    """
    if not conv.header or not conv.color_pattern:
        raise dak_stp.STPError("no parsed pattern available to chart")

    w, h = conv.width, conv.height
    cs = max(12, min(36, int(cell_size)))
    if w > 80 and cs > 16:
        cs = 16

    cells_grid = conv.stitch_cells()
    is_circular = bool(conv.header.circular_not_flat)

    margin_l = 52
    margin_r = 52
    margin_top = 56
    col_axis_h = 30
    grid_w = w * cs
    grid_h = h * cs

    used_cols = conv.used_colors()
    used_stitch_ids = sorted(
        {v for row in conv.stitch_pattern for v in row if not (v & conv.cable_flag)}
    )

    legend_rows = max(len(used_cols), len(used_stitch_ids) + len(conv.cables), 1)
    legend_h = 46 + legend_rows * 24 + (26 if conv.notes else 0)
    svg_w = max(460, margin_l + grid_w + margin_r)
    svg_h = margin_top + grid_h + col_axis_h + legend_h + 20

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{svg_w}" height="{svg_h}" '
        f'viewBox="0 0 {svg_w} {svg_h}" role="img" aria-label="Japanese knitting chart">',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
    ]

    title = html.escape(conv.filename or "DesignaKnit Pattern")
    knit_mode = "Circular (In the Round)" if is_circular else "Flat (RS/WS Alternating)"
    parts.append(
        f'<text x="{margin_l}" y="24" font-family="Noto Serif, Georgia, serif" font-size="16" font-weight="700" fill="#0f172a">{title}</text>'
    )
    parts.append(
        f'<text x="{margin_l}" y="42" font-family="Inter, sans-serif" font-size="11.5" fill="#475569">'
        f'{w} sts × {h} rows · {knit_mode} · Repeats {conv.header.xrepeats}×{conv.header.yrepeats}</text>'
    )

    gx0 = margin_l
    gy0 = margin_top

    bg_slot = None
    if show_colors and used_cols:
        counts = {}
        for row in conv.color_pattern:
            for b in row:
                counts[b] = counts.get(b, 0) + 1
        bg_slot = max(counts, key=counts.get)
        bg_hex = conv.color_of(bg_slot).hex_rgb
        parts.append(
            f'<rect x="{gx0}" y="{gy0}" width="{grid_w}" height="{grid_h}" fill="{bg_hex}"/>'
        )

    for src_r in range(h):
        display_r = h - 1 - src_r
        y = gy0 + display_r * cs
        crow = conv.color_pattern[src_r]
        srow = cells_grid[src_r]

        c = 0
        while c < w:
            cell = srow[c]
            col_obj = conv.color_of(crow[c])

            if cell.cable is not None and cell.cable_offset == 0:
                cw = min(cell.cable.width, w - c)
                x = gx0 + c * cs
                span_w = cw * cs
                if show_colors:
                    for k in range(cw):
                        c_slot = crow[c + k]
                        if c_slot != bg_slot:
                            ccol = conv.color_of(c_slot)
                            parts.append(
                                f'<rect x="{gx0 + (c + k)*cs}" y="{y}" width="{cs}" height="{cs}" fill="{ccol.hex_rgb}"/>'
                            )
                    r_v, g_v, b_v = col_obj.rgb_tuple
                    stroke = "#0f172a" if (0.299 * r_v + 0.587 * g_v + 0.114 * b_v) > 135 else "#ffffff"
                    fill_bg = col_obj.hex_rgb
                else:
                    parts.append(
                        f'<rect x="{x}" y="{y}" width="{span_w}" height="{cs}" fill="#ffffff"/>'
                    )
                    stroke = "#0f172a"
                    fill_bg = "#ffffff"

                pad_y = cs * 0.16
                y_top = y + pad_y
                y_bot = y + cs - pad_y
                sw_c = max(1.4, cs * 0.09)
                x_l = x + cs * 0.18
                x_r = x + span_w - cs * 0.18
                if cell.cable.crosses_right:
                    parts.append(
                        f'<line x1="{x_l:.2f}" y1="{y_top:.2f}" x2="{x_r:.2f}" y2="{y_bot:.2f}" stroke="{stroke}" stroke-width="{sw_c:.2f}" stroke-linecap="round"/>'
                        f'<line x1="{x_l:.2f}" y1="{y_bot:.2f}" x2="{x_r:.2f}" y2="{y_top:.2f}" stroke="{fill_bg}" stroke-width="{sw_c*2.8:.2f}" stroke-linecap="round"/>'
                        f'<line x1="{x_l:.2f}" y1="{y_bot:.2f}" x2="{x_r:.2f}" y2="{y_top:.2f}" stroke="{stroke}" stroke-width="{sw_c:.2f}" stroke-linecap="round"/>'
                    )
                else:
                    parts.append(
                        f'<line x1="{x_l:.2f}" y1="{y_bot:.2f}" x2="{x_r:.2f}" y2="{y_top:.2f}" stroke="{stroke}" stroke-width="{sw_c:.2f}" stroke-linecap="round"/>'
                        f'<line x1="{x_l:.2f}" y1="{y_top:.2f}" x2="{x_r:.2f}" y2="{y_bot:.2f}" stroke="{fill_bg}" stroke-width="{sw_c*2.8:.2f}" stroke-linecap="round"/>'
                        f'<line x1="{x_l:.2f}" y1="{y_top:.2f}" x2="{x_r:.2f}" y2="{y_bot:.2f}" stroke="{stroke}" stroke-width="{sw_c:.2f}" stroke-linecap="round"/>'
                    )
                c += cw
                continue

            x = gx0 + c * cs
            if show_colors:
                if crow[c] != bg_slot:
                    parts.append(
                        f'<rect x="{x}" y="{y}" width="{cs}" height="{cs}" fill="{col_obj.hex_rgb}"/>'
                    )
                r_v, g_v, b_v = col_obj.rgb_tuple
                stroke = "#0f172a" if (0.299 * r_v + 0.587 * g_v + 0.114 * b_v) > 135 else "#ffffff"
            else:
                stroke = "#0f172a"

            if cell.stitch is not None:
                parts.append(
                    jis_symbol_svg(
                        x,
                        y,
                        cs,
                        stitch_icon_key(cell.stitch),
                        stroke,
                        cell.stitch.name,
                    )
                )
            c += 1

    # Grid lines (thin cell lines + major every 5 stitches/rows + bold outer frame)
    for c in range(1, w):
        x = gx0 + c * cs
        col_from_right = w - c
        is_major = (col_from_right % 5 == 0)
        col_stroke = "#334155" if is_major else "#cbd5e1"
        col_w = "1.4" if is_major else "0.7"
        parts.append(
            f'<line x1="{x}" y1="{gy0}" x2="{x}" y2="{gy0 + grid_h}" stroke="{col_stroke}" stroke-width="{col_w}"/>'
        )

    for r in range(1, h):
        y = gy0 + r * cs
        row_from_bottom = h - r
        is_major = (row_from_bottom % 5 == 0)
        row_stroke = "#334155" if is_major else "#cbd5e1"
        row_w = "1.4" if is_major else "0.7"
        parts.append(
            f'<line x1="{gx0}" y1="{y}" x2="{gx0 + grid_w}" y2="{y}" stroke="{row_stroke}" stroke-width="{row_w}"/>'
        )

    parts.append(
        f'<rect x="{gx0}" y="{gy0}" width="{grid_w}" height="{grid_h}" fill="none" stroke="#0f172a" stroke-width="2"/>'
    )

    row_step = 1 if h <= 30 else (2 if h <= 80 else 5)
    for src_r in range(h):
        row_num = src_r + 1
        if row_num != 1 and row_num != h and (row_num % row_step != 0) and (row_num % 5 != 0):
            if h > 30:
                continue
        y_mid = gy0 + (h - 1 - src_r) * cs + cs * 0.5 + 3.5
        is_odd = (row_num % 2 == 1)
        if is_circular or is_odd:
            parts.append(
                f'<text x="{gx0 + grid_w + 8}" y="{y_mid:.1f}" font-family="Inter, sans-serif" '
                f'font-size="10.5" fill="#0f172a">← {row_num}</text>'
            )
        else:
            parts.append(
                f'<text x="{gx0 - 8}" y="{y_mid:.1f}" text-anchor="end" font-family="Inter, sans-serif" '
                f'font-size="10.5" fill="#475569">{row_num} →</text>'
            )

    col_step = 1 if w <= 26 else (5 if w <= 100 else 10)
    y_col_lbl = gy0 + grid_h + 16
    for c in range(w):
        col_num = w - c
        if col_num == 1 or col_num == w or (col_num % col_step == 0):
            x_mid = gx0 + c * cs + cs * 0.5
            parts.append(
                f'<text x="{x_mid:.1f}" y="{y_col_lbl}" text-anchor="middle" '
                f'font-family="Inter, sans-serif" font-size="10" fill="#334155">{col_num}</text>'
            )

    ly = gy0 + grid_h + col_axis_h + 14
    parts.append(
        f'<line x1="{margin_l}" y1="{ly - 8}" x2="{svg_w - margin_r}" y2="{ly - 8}" stroke="#e2e8f0" stroke-width="1"/>'
    )
    parts.append(
        f'<text x="{margin_l}" y="{ly + 8}" font-family="Noto Serif, Georgia, serif" font-size="12.5" font-weight="700" fill="#0f172a">Chart Legend (JIS Convention)</text>'
    )

    cur_y = ly + 26
    for idx in used_cols:
        cobj = conv.color_of(idx)
        cname = html.escape(cobj.name or f"Slot {idx}")
        parts.append(
            f'<rect x="{margin_l}" y="{cur_y - 11}" width="14" height="14" rx="2" fill="{cobj.hex_rgb}" stroke="#334155" stroke-width="0.8"/>'
        )
        parts.append(
            f'<text x="{margin_l + 22}" y="{cur_y}" font-family="Inter, sans-serif" font-size="11" fill="#0f172a">'
            f'{cobj.hex_rgb} · {cname} (Slot {idx})</text>'
        )
        cur_y += 22

    sym_x = margin_l + 230
    sym_y = ly + 26
    for sid in used_stitch_ids:
        if 1 <= sid <= len(conv.stitch_list):
            st = conv.stitch_list[sid - 1]
            parts.append(
                f'<rect x="{sym_x}" y="{sym_y - 13}" width="18" height="18" fill="#ffffff" stroke="#cbd5e1" stroke-width="0.8"/>'
            )
            parts.append(
                jis_symbol_svg(
                    sym_x, sym_y - 13, 18, stitch_icon_key(st), "#0f172a", st.name
                )
            )
            parts.append(
                f'<text x="{sym_x + 26}" y="{sym_y}" font-family="Inter, sans-serif" font-size="11" fill="#0f172a">{html.escape(st.name)}</text>'
            )
            sym_y += 22

    for cab in conv.cables:
        cname = html.escape(f"{cab.abbreviation or cab.code}: {cab.name} ({cab.knit_purl()})")
        parts.append(
            f'<text x="{sym_x}" y="{sym_y}" font-family="Inter, sans-serif" font-size="11" fill="#0f172a">Cable #{cab.id} — {cname}</text>'
        )
        sym_y += 22

    if conv.notes:
        ny = max(cur_y, sym_y) + 6
        note_txt = html.escape(" | ".join(conv.notes))
        parts.append(
            f'<text x="{margin_l}" y="{ny}" font-family="Inter, sans-serif" font-size="10.5" fill="#475569">Notes: {note_txt}</text>'
        )

    parts.append("</svg>")
    return "".join(parts)


# ---------------------------------------------------------------------------
# Batch Directory Triage
# ---------------------------------------------------------------------------

def scan_stp_summary(data, filename="<bytes>"):
    """Parse an `.stp` buffer and return a fault-tolerant triage summary dict.

    Used by the Batch Scanner tab to inspect large folders safely: parse errors
    return `ok=False` with `error` populated and empty arrays rather than raising,
    keeping every returned record compatible with table rendering and filtering.
    """
    try:
        conv = dak_stp.DAKPatternConverter().parse_bytes(data, filename=filename)
        used_stitch_ids = sorted(
            {v for row in conv.stitch_pattern for v in row if not (v & conv.cable_flag)}
        )
        unique_symbols = []
        for sid in used_stitch_ids:
            if 1 <= sid <= len(conv.stitch_list):
                st = conv.stitch_list[sid - 1]
                unique_symbols.append(
                    {
                        "index": st.number,
                        "symbol": st.symbol,
                        "symbol_char": st.symbol_char,
                        "name": st.name,
                        "icon_key": stitch_icon_key(st),
                    }
                )
        return {
            "filename": filename,
            "ok": True,
            "error": "",
            "format": getattr(conv.header, "file_format", "STP (D7c)"),
            "file_size": len(data),
            "width": conv.width,
            "height": conv.height,
            "version": conv.header.version,
            "colors_used": [
                {
                    "index": idx,
                    "hex_rgb": conv.color_of(idx).hex_rgb,
                    "name": conv.color_of(idx).name,
                }
                for idx in conv.used_colors()
            ],
            "unique_symbols": unique_symbols,
            "has_notes": len(conv.notes) > 0,
            "note_count": len(conv.notes),
            "has_cables": len(conv.cables) > 0,
            "cable_count": len(conv.cables),
            "has_stitch_defs": len(conv.stitch_definitions) > 0,
            "stitch_def_count": len(conv.stitch_definitions),
            "has_pubrec": conv.pubrec is not None,
            "has_trace_image": conv.trace_image is not None,
        }
    except Exception as exc:
        return {
            "filename": filename,
            "ok": False,
            "error": str(exc),
            "format": "Unknown",
            "file_size": len(data),
            "width": 0,
            "height": 0,
            "version": 0,
            "colors_used": [],
            "unique_symbols": [],
            "has_notes": False,
            "note_count": 0,
            "has_cables": False,
            "cable_count": 0,
            "has_stitch_defs": False,
            "stitch_def_count": 0,
            "has_pubrec": False,
            "has_trace_image": False,
        }


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("Usage: python dak_export.py <file.stp|file.pat> [--png out.png] [--full71] [--svg chart.svg] [--json out.json]")
        sys.exit(1)
    target = sys.argv[1]
    conv = dak_stp.read_stp(target)
    print(json.dumps(pattern_summary(conv), indent=2, ensure_ascii=False))
    if "--png" in sys.argv:
        idx = sys.argv.index("--png")
        out_png = sys.argv[idx + 1]
        mode = "full71" if "--full71" in sys.argv else "compact"
        written = write_indexed_png(conv, out_png, palette_mode=mode)
        print("Wrote {} ({} bytes, mode={})".format(out_png, written, mode))
    if "--svg" in sys.argv:
        idx = sys.argv.index("--svg")
        out_svg = sys.argv[idx + 1]
        with open(out_svg, "w", encoding="utf-8") as f:
            f.write(render_japanese_chart_svg(conv))
        print("Wrote Japanese chart {}".format(out_svg))
    if "--json" in sys.argv:
        idx = sys.argv.index("--json")
        out_json = sys.argv[idx + 1]
        with open(out_json, "w", encoding="utf-8") as f:
            f.write(pattern_to_json(conv))
        print("Wrote JSON {}".format(out_json))
