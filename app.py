"""PyScript (Pyodide) browser controller for the DesignaKnit `.stp` workbench.

Orchestrates DOM interactions between the static HTML UI (`index.html`), the
binary `.stp` parser (`dak_stp`), and the rendering/export library (`dak_export`).

Architecture & Data Flow
------------------------
1. **Single-file ingestion** (`load_sample_by_key`, `on_file_input`, `on_drop`)
   reads bytes from a sample fetch, file picker, or drag-and-drop and passes them
   to `dak_stp.DAKPatternConverter.parse_bytes()`, storing the converter,
   pre-resolved `stitch_cells()`, and chunk map in `STATE`.
2. **Renderers** update each tab independently from `STATE`:
   - `render_chunks_view()` -> Chunk Map metrics & pre-decryption section table
   - `render_pattern_canvas()` -> Interactive HTML5 `<canvas>` pixel/glyph grid
   - `render_png_export()` -> 8-bit indexed PNG preview & chunk breakdown
   - `render_japanese_chart()` -> Japanese JIS SVG chart host & metadata
   - `render_json_export()` -> JSON preview & metadata
   - `render_palettes_and_meta()` -> Color palette, stitch table, notes/cables/header
3. **Batch Scanner** (`scan_file_list`, `on_batch_scan_samples`, `render_batch_table`)
   sniffs file headers (`D7c`), delegates triage to `dak_export.scan_stp_summary()`,
   filters rows client-side, and lets users open any row in the main inspector.

Maintainer / Extension Notes
----------------------------
* **Pyodide Event Proxies**: All JS `addEventListener` callbacks are wrapped
  with `pyodide.ffi.create_proxy(...)`. Dynamic `.batch-inspect-btn` rows are
  re-bound each time `render_batch_table()` rebuilds `#batch-table-body`.
* **Row Orientation Math**: `.stp` stores row 0 at the bottom. Both
  `render_pattern_canvas()` and `on_canvas_mousemove()` share the mapping:
      `src_r = (height - 1 - disp_r) if STATE["top_down"] else disp_r`
  Keep both functions aligned if adding pan/zoom transforms.
* **Adding a stitch glyph**: add SVG inner markup to `STITCH_SVG_PATHS` (for
  toolbar/table/legend badges) and add a matching Canvas 2D branch in
  `_draw_canvas_stitch_glyph()` keyed by the same `icon_key` from `dak_export`.
* **Adding a batch filter**: add a `<button data-bfilter="mykey">` in
  `index.html` and a matching `elif filt == "mykey":` check in
  `render_batch_table()`.
* **Parser variant toggle**: set `USE_MINIMAL_STP_PARSER = True` below to
  route both `app.py` and `dak_export.py` through the cutdown
  `dak_stp_minimal.py` module instead of full `dak_stp.py`.
"""

import asyncio
import base64
import html
import sys
from js import Blob, Uint8Array, URL, document, fetch, window
from pyodide.ffi import create_proxy

# Parser variant toggle:
#   False -> full `dak_stp.py` (parses all sections incl. TraceImage, PubRec, Colour Changer, all 71 header fields)
#   True  -> cutdown `dak_stp_minimal.py` (labels non-essential chunks/regions as ignored while keeping core outputs)
USE_MINIMAL_STP_PARSER = False

if USE_MINIMAL_STP_PARSER:
    import dak_stp_minimal as dak_stp
    sys.modules["dak_stp"] = dak_stp
else:
    import dak_stp

import dak_export


SAMPLES = [
    (
        "./assets/054.pat",
        "054.pat",
    ),
    (
        "./assets/065.pat",
        "065.pat",
    ),
        (
        "./assets/166.pat",
        "166.pat",
    ),
        (
        "./assets/169.pat",
        "169.pat",
    ),
    (
        "./assets/Juki67_12x44.stp",
        "Juki67_12x44.stp",
    ),
    (
        "./assets/Mylars7_19_30x44.stp",
        "Mylars7_19_30x44.stp",
    ),
    (
        "./assets/Passap_143_40x37.stp",
        "Passap_143_40x37.stp",
    ),
    (
        "./assets/pb5_087.stp",
        "pb5_087.stp",
    ),
    (
        "./assets/pb5_217.stp",
        "pb5_217.stp",
    ),
    (
        "./assets/pb5_876.stp",
        "pb5_876.stp",
    ),
    (
        "./assets/StitchWorld3_26_14x52.stp",
        "StitchWorld3_26_14x52.stp",
    ),
    (
        "./assets/StitchWorld3_74_26x62.stp",
        "StitchWorld3_74_26x62.stp",
    ),
    (
        "./assets/StitchWorld_392_24x76.stp",
        "StitchWorld_392_24x76.stp",
    ),
    (
        "./assets/StitchWorld_7_75x80.stp",
        "StitchWorld_7_75x80.stp",
    ),
    (
        "./assets/StitchWorld_II_808_50x80.stp",
        "StitchWorld_II_808_50x80.stp",
    ),
    (
        "./assets/Web_147_24x54.stp",
        "Web_147_24x54.stp",
    ),
    (
        "./assets/Web_61_24x60.stp",
        "Web_61_24x60.stp",
    ),
    ("__synthetic__", "Synthetic 24x24 (Colors + Stitches + Cable)"),
]

STITCH_SVG_PATHS = {
    "knit": '<path d="M5 4v10M9 4v10" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>',
    "purl": '<path d="M2 7h10" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>',
    "hold": '<circle cx="7" cy="7" r="2.2" fill="currentColor"/>',
    "tuck": '<path d="M3 10L7 4l4 6" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>',
    "tuck_alt": '<path d="M3 10L7 4l4 6M3 12h8" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/>',
    "slip": '<path d="M3 4l4 6 4-6" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>',
    "transfer": '<path d="M3 9l4-5 4 5M7 4v7" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/>',
    "miss": '<path d="M2 5h10M2 9h10" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>',
    "yo": '<circle cx="7" cy="7" r="3.6" fill="none" stroke="currentColor" stroke-width="1.5"/>',
    "k2tog": '<path d="M3 11L11 3" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>',
    "ssk": '<path d="M11 11L3 3" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>',
    "cdd": '<path d="M3 11L7 3l4 8M7 3v8" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/>',
    "m1l": '<path d="M4 11V3l6 4" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>',
    "m1r": '<path d="M10 11V3L4 7" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>',
    "p2tog": '<path d="M3 11L11 3M4 5h4" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>',
    "skpo": '<path d="M11 11L3 3M6 10h5" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>',
    "cable_r": '<path d="M3 11L11 3M3 3l3 3M8 8l3 3" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>',
    "cable_l": '<path d="M11 11L3 3M11 3L8 6M6 8L3 11" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>',
}

STATE = {
    "converter": dak_stp.DAKPatternConverter(),
    "cells": [],
    "chunks": [],
    "raw_bytes": b"",
    "filename": "",
    "active_tab": "chunks",
    "primary_view": "grid",     # "grid" | "jpchart"
    "export_pane": "png",       # "png" | "jp" | "json"
    "layer_mode": "combined",   # "color" | "stitch" | "combined"
    "zoom": 14,
    "top_down": True,
    "palette_mode": "compact",  # "compact" | "full71"
    "jp_show_colors": True,
    "jp_svg": "",
    "json_include_extra": True,
    "json_text": "",
    "png_bytes": b"",
    "batch_items": [],          # list of {"summary": dict, "raw_bytes": bytes}
    "batch_filter": "all",
    "batch_search": "",
}


def stitch_icon_svg(icon_key):
    inner = STITCH_SVG_PATHS.get(icon_key)
    if not inner:
        return None
    return (
        '<svg class="stitch-icon" viewBox="0 0 14 14" aria-hidden="true">'
        + inner
        + "</svg>"
    )


def render_stitch_badge(name, icon_key):
    esc_name = html.escape(name)
    svg = stitch_icon_svg(icon_key)
    if svg:
        return (
            f'<span class="stitch-badge" title="{esc_name}" '
            f'aria-label="{esc_name}">{svg}</span>'
        )
    return (
        f'<span class="stitch-badge" title="{esc_name}">'
        f'<span class="stitch-text-fallback">{esc_name}</span></span>'
    )


def render_color_block(hex_rgb, extra_title="", small=False):
    tip = hex_rgb if not extra_title else f"{hex_rgb} — {extra_title}"
    esc_tip = html.escape(tip)
    cls = "color-block color-block-sm" if small else "color-block"
    return (
        f'<span class="{cls}" style="background-color: {hex_rgb};" '
        f'title="{esc_tip}" aria-label="{esc_tip}"></span>'
    )


def set_banner(message="", is_error=False):
    el = document.getElementById("status-banner")
    if not message:
        el.className = "status-banner is-hidden"
        el.textContent = ""
    else:
        el.className = "status-banner is-error" if is_error else "status-banner"
        el.textContent = message


def format_hex(val):
    return f"0x{val:04X}"


def switch_tab(tab_name):
    STATE["active_tab"] = tab_name
    for btn in document.querySelectorAll(".nav-tab"):
        btn.classList.toggle("is-active", btn.getAttribute("data-tab") == tab_name)
    for panel in document.querySelectorAll(".tab-panel"):
        panel.classList.toggle("is-active", panel.id == f"tab-{tab_name}")


def switch_primary_view(view_name):
    STATE["primary_view"] = view_name
    for btn in document.querySelectorAll("[data-view]"):
        btn.classList.toggle("is-active", btn.getAttribute("data-view") == view_name)
    grid_wrap = document.getElementById("grid-controls-wrap")
    jp_wrap = document.getElementById("jpchart-viewport-wrap")
    if view_name == "jpchart":
        grid_wrap.classList.add("is-hidden")
        jp_wrap.classList.remove("is-hidden")
        on_canvas_mouseleave(None)
        if not STATE["jp_svg"]:
            render_japanese_chart()
    else:
        jp_wrap.classList.add("is-hidden")
        grid_wrap.classList.remove("is-hidden")


def switch_export_pane(pane_name):
    STATE["export_pane"] = pane_name
    for btn in document.querySelectorAll("[data-export]"):
        btn.classList.toggle("is-active", btn.getAttribute("data-export") == pane_name)
    for pane in document.querySelectorAll(".export-pane"):
        pane.classList.toggle("is-active", pane.id == f"export-pane-{pane_name}")
    if pane_name == "jp":
        switch_primary_view("jpchart")
    elif pane_name == "png":
        switch_primary_view("grid")


def render_file_meta():
    conv = STATE["converter"]
    el = document.getElementById("file-meta-line")
    if not conv.header:
        el.textContent = "No pattern file loaded."
        return
    h = conv.header
    fmt = getattr(h, "file_format", "STP (D7c)")
    warn_str = f" · {len(conv.warnings)} warning(s)" if conv.warnings else ""
    el.innerHTML = (
        f'<span class="file-meta-strong">{html.escape(STATE["filename"])}</span>'
        f'<span class="meta-sep">/</span>'
        f'<span class="mono">{html.escape(fmt)}</span>'
        f'<span class="meta-sep">·</span>'
        f'<span class="mono">{conv.width} × {conv.height}</span>'
        f'<span class="meta-sep">·</span>'
        f'<span class="mono">{len(STATE["raw_bytes"]):,} bytes</span>'
        f'<span class="meta-sep">·</span>'
        f'<span>DK Version {h.version}</span>'
        f'<span class="meta-sep">·</span>'
        f'<span>Repeats {h.xrepeats}×{h.yrepeats}</span>'
        f'{html.escape(warn_str)}'
    )


def render_chunks_view():
    chunks = STATE["chunks"]
    raw_len = len(STATE["raw_bytes"])
    enc_bytes = sum(c.size for c in chunks if c.encrypted)
    plain_bytes = raw_len - enc_bytes
    block_count = sum(1 for c in chunks if c.kind in ("color_block", "stitch_block"))

    metrics_html = f"""
      <div class="metric-cell">
        <span class="metric-label">Total File Size</span>
        <span class="metric-value mono">{raw_len:,} B</span>
      </div>
      <div class="metric-cell">
        <span class="metric-label">Sections &amp; Blocks</span>
        <span class="metric-value mono">{len(chunks)}</span>
      </div>
      <div class="metric-cell">
        <span class="metric-label">Encrypted Pattern Blocks</span>
        <span class="metric-value mono">{block_count}</span>
      </div>
      <div class="metric-cell">
        <span class="metric-label">Plaintext vs. Encrypted</span>
        <span class="metric-value mono">{plain_bytes:,} B / {enc_bytes:,} B</span>
      </div>
    """
    document.getElementById("chunk-metrics").innerHTML = metrics_html

    rows_html = []
    for idx, ch in enumerate(chunks, start=1):
        status_cls = "state-enc" if ch.encrypted else "state-plain"
        status_txt = "XOR-Encrypted Payload" if ch.encrypted else "Plaintext"
        row_span = f"1..{ch.end_row}" if ch.end_row is not None else "—"
        rows_html.append(
            f"<tr>"
            f'<td class="num">{idx}</td>'
            f"<td>{html.escape(ch.label)}</td>"
            f'<td class="num">{format_hex(ch.offset)}</td>'
            f'<td class="num">{format_hex(ch.end_offset)}</td>'
            f'<td class="num">{ch.size:,}</td>'
            f'<td class="num">{html.escape(row_span)}</td>'
            f'<td><span class="{status_cls}">{status_txt}</span></td>'
            f"<td>{html.escape(ch.detail)}</td>"
            f"</tr>"
        )
    document.getElementById("chunk-table-body").innerHTML = "".join(rows_html)


def _draw_canvas_stitch_glyph(ctx, x, y, cell_px, icon_key, stroke_color, fallback_label):
    """Draw a vector stitch glyph (or abbreviated text fallback) onto the 2D canvas."""
    if cell_px < 10:
        return
    ctx.save()
    ctx.strokeStyle = stroke_color
    ctx.fillStyle = stroke_color
    ctx.lineWidth = max(1.0, cell_px * 0.1)
    ctx.lineCap = "round"
    ctx.lineJoin = "round"

    pad = cell_px * 0.22
    x0 = x + pad
    y0 = y + pad
    x1 = x + cell_px - pad
    y1 = y + cell_px - pad
    xm = x + cell_px * 0.5
    ym = y + cell_px * 0.5
    r = max(1.5, cell_px * 0.14)

    if icon_key == "knit":
        ctx.beginPath()
        ctx.moveTo(x + cell_px * 0.36, y0)
        ctx.lineTo(x + cell_px * 0.36, y1)
        ctx.moveTo(x + cell_px * 0.64, y0)
        ctx.lineTo(x + cell_px * 0.64, y1)
        ctx.stroke()
    elif icon_key == "purl":
        ctx.beginPath()
        ctx.moveTo(x0, ym)
        ctx.lineTo(x1, ym)
        ctx.stroke()
    elif icon_key == "hold":
        ctx.beginPath()
        ctx.arc(xm, ym, r, 0, 6.28318)
        ctx.fill()
    elif icon_key in ("tuck", "tuck_alt"):
        ctx.beginPath()
        ctx.moveTo(x0, y1)
        ctx.lineTo(xm, y0)
        ctx.lineTo(x1, y1)
        ctx.stroke()
    elif icon_key == "slip":
        ctx.beginPath()
        ctx.moveTo(x0, y0)
        ctx.lineTo(xm, y1)
        ctx.lineTo(x1, y0)
        ctx.stroke()
    elif icon_key == "miss":
        ctx.beginPath()
        ctx.moveTo(x0, y + cell_px * 0.36)
        ctx.lineTo(x1, y + cell_px * 0.36)
        ctx.moveTo(x0, y + cell_px * 0.64)
        ctx.lineTo(x1, y + cell_px * 0.64)
        ctx.stroke()
    elif icon_key == "yo":
        ctx.beginPath()
        ctx.arc(xm, ym, cell_px * 0.24, 0, 6.28318)
        ctx.stroke()
    elif icon_key == "k2tog":
        ctx.beginPath()
        ctx.moveTo(x0, y1)
        ctx.lineTo(x1, y0)
        ctx.stroke()
    elif icon_key == "ssk":
        ctx.beginPath()
        ctx.moveTo(x1, y1)
        ctx.lineTo(x0, y0)
        ctx.stroke()
    elif icon_key == "cable_r":
        ctx.beginPath()
        ctx.moveTo(x0, y1)
        ctx.lineTo(x1, y0)
        ctx.moveTo(x0, y0)
        ctx.lineTo(xm - 1, ym - 1)
        ctx.moveTo(xm + 1, ym + 1)
        ctx.lineTo(x1, y1)
        ctx.stroke()
    elif icon_key == "cable_l":
        ctx.beginPath()
        ctx.moveTo(x1, y1)
        ctx.lineTo(x0, y0)
        ctx.moveTo(x1, y0)
        ctx.lineTo(xm + 1, ym - 1)
        ctx.moveTo(xm - 1, ym + 1)
        ctx.lineTo(x0, y1)
        ctx.stroke()
    else:
        font_px = max(8, int(cell_px * 0.45))
        ctx.font = f"600 {font_px}px Inter, sans-serif"
        ctx.textAlign = "center"
        ctx.textBaseline = "middle"
        ctx.fillText(fallback_label[:3], xm, ym)
    ctx.restore()


def render_pattern_canvas():
    """Render the interactive pattern `<canvas>` and color/stitch legends from `STATE`."""
    conv = STATE["converter"]
    if not conv.color_pattern:
        return
    canvas = document.getElementById("pattern-canvas")
    ctx = canvas.getContext("2d")
    zoom = STATE["zoom"]
    w = conv.width
    h = conv.height
    canvas.width = w * zoom
    canvas.height = h * zoom

    layer_mode = STATE["layer_mode"]
    top_down = STATE["top_down"]
    cells_grid = STATE["cells"]

    for display_r in range(h):
        src_r = (h - 1 - display_r) if top_down else display_r
        crow = conv.color_pattern[src_r]
        srow = cells_grid[src_r]
        y = display_r * zoom
        for c in range(w):
            x = c * zoom
            col = conv.color_of(crow[c])
            cell = srow[c]
            if layer_mode == "stitch":
                ctx.fillStyle = "#ffffff"
                ctx.fillRect(x, y, zoom, zoom)
                if zoom >= 8:
                    ctx.strokeStyle = "#e2e8f0"
                    ctx.lineWidth = 1
                    ctx.strokeRect(x + 0.5, y + 0.5, zoom - 1, zoom - 1)
                _draw_canvas_stitch_glyph(
                    ctx,
                    x,
                    y,
                    zoom,
                    dak_export.cell_icon_key(cell),
                    "#0f172a",
                    cell.display_name,
                )
            else:
                ctx.fillStyle = col.hex_rgb
                ctx.fillRect(x, y, zoom, zoom)
                if layer_mode == "combined":
                    r_v, g_v, b_v = col.rgb_tuple
                    luma = 0.299 * r_v + 0.587 * g_v + 0.114 * b_v
                    stroke = "#0f172a" if luma > 140 else "#f8fafc"
                    _draw_canvas_stitch_glyph(
                        ctx,
                        x,
                        y,
                        zoom,
                        dak_export.cell_icon_key(cell),
                        stroke,
                        cell.display_name,
                    )

    used_swatches = []
    for idx in conv.used_colors():
        cobj = conv.color_of(idx)
        used_swatches.append(
            f'<div class="stitch-badge" title="{html.escape(cobj.hex_rgb)}">'
            + render_color_block(cobj.hex_rgb, f"{cobj.name or 'Color'} (slot {idx})")
            + f'<span class="mono">{html.escape(cobj.hex_rgb)}</span>'
            + f"</div>"
        )
    document.getElementById("pattern-color-legend").innerHTML = "".join(used_swatches)

    used_stitch_ids = sorted(
        {v for row in conv.stitch_pattern for v in row if not (v & conv.cable_flag)}
    )
    stitch_items = []
    for sid in used_stitch_ids:
        if 1 <= sid <= len(conv.stitch_list):
            st = conv.stitch_list[sid - 1]
            stitch_items.append(
                render_stitch_badge(st.name, dak_export.stitch_icon_key(st))
                + f'<span class="control-label">{html.escape(st.name)}</span>'
            )
    for cab in conv.cables:
        ik = "cable_r" if cab.crosses_right else "cable_l"
        cname = cab.name or cab.abbreviation or f"Cable {cab.id}"
        stitch_items.append(
            render_stitch_badge(cname, ik)
            + f'<span class="control-label">{html.escape(cname)}</span>'
        )
    document.getElementById("pattern-stitch-legend").innerHTML = "".join(
        f'<div class="control-group">{item}</div>' for item in stitch_items
    )


def render_png_export():
    conv = STATE["converter"]
    if not conv.color_pattern:
        return
    png_bytes = dak_export.encode_indexed_png(
        conv, palette_mode=STATE["palette_mode"], top_down=STATE["top_down"]
    )
    STATE["png_bytes"] = png_bytes
    b64 = base64.b64encode(png_bytes).decode("ascii")
    document.getElementById("png-preview-img").src = f"data:image/png;base64,{b64}"

    png_chunks = dak_export.inspect_png_chunks(png_bytes)
    chunk_rows = []
    for tag, off, sz in png_chunks:
        extra = f" ({sz // 3} colors)" if tag == "PLTE" else ""
        chunk_rows.append(
            f'<div class="png-meta-item">'
            f'<span class="mono">{tag}{extra}</span>'
            f'<span class="mono">{sz:,} B @ 0x{off:X}</span>'
            f"</div>"
        )
    chunk_rows.append(
        f'<div class="png-meta-item">'
        f'<span class="file-meta-strong">Total Indexed PNG</span>'
        f'<span class="mono file-meta-strong">{len(png_bytes):,} bytes</span>'
        f"</div>"
    )
    document.getElementById("png-meta-list").innerHTML = "".join(chunk_rows)


def render_japanese_chart():
    conv = STATE["converter"]
    if not conv.color_pattern:
        return
    svg = dak_export.render_japanese_chart_svg(
        conv, show_colors=STATE["jp_show_colors"], cell_size=22
    )
    STATE["jp_svg"] = svg
    document.getElementById("jpchart-svg-host").innerHTML = svg

    h = conv.header
    knit_mode = "Circular" if (h and h.circular_not_flat) else "Flat (RS/WS)"
    meta_html = (
        f'<div class="png-meta-item"><span>Reading Order</span><span class="mono">Bottom-to-Top, R→L</span></div>'
        f'<div class="png-meta-item"><span>Knitting Mode</span><span>{knit_mode}</span></div>'
        f'<div class="png-meta-item"><span>Vector SVG Size</span><span class="mono">{len(svg.encode("utf-8")):,} bytes</span></div>'
    )
    document.getElementById("jp-meta-list").innerHTML = meta_html


def render_json_export():
    conv = STATE["converter"]
    if not conv.header:
        return
    txt = dak_export.pattern_to_json(
        conv, indent=2, include_extra=STATE["json_include_extra"]
    )
    STATE["json_text"] = txt
    preview_lines = txt.splitlines()[:45]
    suffix = "\n..." if len(txt.splitlines()) > 45 else ""
    document.getElementById("json-preview-code").textContent = "\n".join(preview_lines) + suffix

    extra_note = "Included" if STATE["json_include_extra"] else "Omitted"
    document.getElementById("json-meta-list").innerHTML = (
        f'<div class="png-meta-item"><span>Colors</span><span class="mono">{len(conv.colors)}</span></div>'
        f'<div class="png-meta-item"><span>Grid Dimensions</span><span class="mono">{conv.width} × {conv.height}</span></div>'
        f'<div class="png-meta-item"><span>Extra .stp Fields</span><span>{extra_note}</span></div>'
        f'<div class="png-meta-item"><span class="file-meta-strong">JSON Size</span>'
        f'<span class="mono file-meta-strong">{len(txt.encode("utf-8")):,} bytes</span></div>'
    )


def render_palettes_and_meta():
    conv = STATE["converter"]
    if not conv.header:
        return

    used_set = set(conv.used_colors())
    color_rows = []
    for c in conv.color_list:
        if not c.defined and c.index not in used_set:
            continue
        used_mark = "Used" if c.index in used_set else "Defined"
        sym = html.escape(c.symbol_char or f"0x{c.symbol:02X}")
        color_rows.append(
            "<tr>"
            f'<td class="num">{c.index}</td>'
            f"<td>{render_color_block(c.hex_rgb)}</td>"
            f'<td class="mono">{c.hex_rgb}</td>'
            f'<td class="mono">{sym}</td>'
            f'<td class="num">{c.number}</td>'
            f'<td class="num">0x{c.flags:02X}</td>'
            f"<td>{html.escape(c.name or '—')}</td>"
            f"<td>{used_mark}</td>"
            "</tr>"
        )
    document.getElementById("color-table-body").innerHTML = "".join(color_rows)

    stitch_rows = []
    for st in conv.stitch_list:
        if not st.defined:
            continue
        sym_disp = html.escape(st.symbol_char) if st.symbol_char else "—"
        stitch_rows.append(
            "<tr>"
            f'<td class="num">{st.number}</td>'
            f"<td>{render_stitch_badge(st.name, dak_export.stitch_icon_key(st))}</td>"
            f"<td>{html.escape(st.name)}</td>"
            f'<td class="mono">0x{st.symbol:02X} ({sym_disp})</td>'
            f'<td class="num">0x{st.flags:02X}</td>'
            "</tr>"
        )
    document.getElementById("stitch-table-body").innerHTML = "".join(stitch_rows)

    extras = []
    if conv.notes:
        notes_li = "".join(f"<li>{html.escape(n)}</li>" for n in conv.notes)
        extras.append(f"<h3>Pattern Notes</h3><ul>{notes_li}</ul>")
    else:
        extras.append('<h3>Pattern Notes</h3><p class="empty-note">No note lines in this file.</p>')

    if conv.cables:
        c_rows = []
        for cab in conv.cables:
            ik = "cable_r" if cab.crosses_right else "cable_l"
            cname = cab.name or cab.abbreviation or f"Cable {cab.id}"
            c_rows.append(
                f"<tr>"
                f'<td class="num">{cab.id}</td>'
                f"<td>{render_stitch_badge(cname, ik)}</td>"
                f"<td>{html.escape(cname)}</td>"
                f'<td class="mono">{html.escape(cab.knit_purl())}</td>'
                f"<td>{html.escape(cab.description or '—')}</td>"
                f"</tr>"
            )
        extras.append(
            '<h3>Cable Definitions (tCable)</h3>'
            '<div class="table-wrap"><table class="data-table">'
            '<thead><tr><th class="num">ID</th><th>Icon</th><th>Name</th><th>K/P</th><th>Instructions</th></tr></thead>'
            f"<tbody>{''.join(c_rows)}</tbody></table></div>"
        )

    if conv.stitch_definitions:
        sd_rows = []
        for sd in conv.stitch_definitions:
            st_name = dak_stp.STITCH_FONT_NAMES.get(sd.symbol, f"Symbol 0x{sd.symbol:02X}")
            st_icon = dak_export.STITCH_ICON_KEYS.get(sd.symbol)
            sd_rows.append(
                "<tr>"
                f"<td>{render_stitch_badge(st_name, st_icon)}</td>"
                f'<td class="mono">0x{sd.symbol:02X}</td>'
                f"<td>{html.escape(sd.abbreviations[0] or '—')}</td>"
                f"<td>{html.escape(sd.instructions[0] or '—')}</td>"
                f"<td>{html.escape(sd.instructions[4] or '—')}</td>"
                "</tr>"
            )
        extras.append(
            '<h3>Stitch Definitions (tSymbDef)</h3>'
            '<div class="table-wrap"><table class="data-table">'
            "<thead><tr><th>Stitch</th><th>Code</th><th>Hand RS Knit</th><th>Hand Instructions</th><th>Machine Instructions</th></tr></thead>"
            f"<tbody>{''.join(sd_rows)}</tbody></table></div>"
        )

    active_cc = [
        (r + 1, conv.row_yarn_slots(r))
        for r in range(conv.height)
        if conv.row_yarn_slots(r)
    ]
    if active_cc:
        cc_preview = []
        for rnum, slots in active_cc[:16]:
            blocks = " ".join(
                render_color_block(
                    conv.color_of(cidx).hex_rgb,
                    f"Slot {cidx} ({'Active' if active else 'Idle'})",
                )
                for cidx, active in slots
            )
            cc_preview.append(f'<tr><td class="num">{rnum}</td><td>{blocks}</td></tr>')
        extras.append(
            f'<h3>Colour Changer Table (showing {min(len(active_cc), 16)} of {len(active_cc)} non-empty rows)</h3>'
            '<div class="table-wrap"><table class="data-table">'
            '<thead><tr><th class="num">Row</th><th>Yarns</th></tr></thead>'
            f"<tbody>{''.join(cc_preview)}</tbody></table></div>"
        )

    if conv.pubrec:
        notations_li = "".join(
            f"<li>{html.escape(' / '.join(n.lines))}</li>"
            for n in conv.pubrec.notations
        )
        extras.append(
            f"<h3>Publication Record (tPubRec)</h3>"
            f'<p class="panel-subtitle">Shape: {html.escape(conv.pubrec.shape_fn or "—")}</p>'
            f"<ul>{notations_li}</ul>"
        )

    if conv.trace_image:
        ti = conv.trace_image
        extras.append(
            f"<h3>Trace Image (tOpdTrace)</h3>"
            f'<p class="panel-subtitle">{html.escape(ti.file_name or "—")} · '
            f'<span class="mono">{ti.width_mm:.1f} × {ti.height_mm:.1f} mm</span></p>'
        )

    document.getElementById("extras-container").innerHTML = "".join(extras)

    h_rows = []
    for row in conv.header.field_rows():
        val = row["value"]
        if isinstance(val, str):
            disp = html.escape(val) if val else '<span class="empty-note">(empty)</span>'
        else:
            disp = f'<span class="mono">{html.escape(str(val))}</span>'
        h_rows.append(
            "<tr>"
            f'<td class="num">0x{row["offset"]:02X}</td>'
            f'<td class="mono">{html.escape(row["dk_name"])}</td>'
            f'<td class="mono">{html.escape(row["kind"])}</td>'
            f"<td>{disp}</td>"
            "</tr>"
        )
    document.getElementById("header-table-body").innerHTML = "".join(h_rows)


def load_stp_bytes(raw_bytes, filename):
    """Parse a raw `.stp` byte buffer and refresh all single-file inspector views."""
    try:
        set_banner("")
        conv = dak_stp.DAKPatternConverter()
        conv.parse_bytes(raw_bytes, filename=filename)
        cells = conv.stitch_cells()
        STATE["converter"] = conv
        STATE["cells"] = cells
        STATE["chunks"] = conv.chunks
        STATE["raw_bytes"] = bytes(raw_bytes)
        STATE["filename"] = filename
        STATE["jp_svg"] = ""

        render_file_meta()
        render_chunks_view()
        render_pattern_canvas()
        render_png_export()
        render_japanese_chart()
        render_json_export()
        render_palettes_and_meta()
    except Exception as exc:
        set_banner(f"Failed to parse {filename}: {exc}", is_error=True)


# ---------------------------------------------------------------------------
# Batch Scanner logic
# ---------------------------------------------------------------------------

def render_batch_table():
    """Filter `STATE['batch_items']`, update summary metrics, and bind Inspect buttons."""
    items = STATE["batch_items"]
    filt = STATE["batch_filter"]
    query = STATE["batch_search"].strip().lower()

    total = len(items)
    valid = sum(1 for it in items if it["summary"]["ok"])
    with_notes = sum(1 for it in items if it["summary"]["has_notes"])
    with_cables = sum(1 for it in items if it["summary"]["has_cables"])
    with_defs = sum(1 for it in items if it["summary"]["has_stitch_defs"])

    document.getElementById("batch-metrics").innerHTML = f"""
      <div class="metric-cell">
        <span class="metric-label">Files Scanned</span>
        <span class="metric-value mono">{total}</span>
      </div>
      <div class="metric-cell">
        <span class="metric-label">Valid Pattern Files</span>
        <span class="metric-value mono">{valid}</span>
      </div>
      <div class="metric-cell">
        <span class="metric-label">With Pattern Notes</span>
        <span class="metric-value mono">{with_notes}</span>
      </div>
      <div class="metric-cell">
        <span class="metric-label">With Cables</span>
        <span class="metric-value mono">{with_cables}</span>
      </div>
      <div class="metric-cell">
        <span class="metric-label">With Stitch Definitions</span>
        <span class="metric-value mono">{with_defs}</span>
      </div>
    """

    filtered = []
    for idx, item in enumerate(items):
        s = item["summary"]
        if query and query not in s["filename"].lower():
            continue
        if filt == "pat" and not str(s.get("format", "")).startswith("PAT"):
            continue
        if filt == "notes" and not s["has_notes"]:
            continue
        if filt == "cables" and not s["has_cables"]:
            continue
        if filt == "symdefs" and not s["has_stitch_defs"]:
            continue
        if filt == "multistitch" and len(s["unique_symbols"]) < 2:
            continue
        if filt == "multicolor" and len(s["colors_used"]) < 3:
            continue
        filtered.append((idx, item))

    if not filtered:
        msg = (
            "No files match the current filter."
            if items
            else "No files scanned yet. Select a folder, drop multiple files, or click Scan Built-in Samples (9)."
        )
        document.getElementById("batch-table-body").innerHTML = (
            f'<tr><td colspan="9" class="empty-note">{msg}</td></tr>'
        )
        return

    rows = []
    for orig_idx, item in filtered:
        s = item["summary"]
        if not s["ok"]:
            rows.append(
                f"<tr>"
                f'<td class="mono">{html.escape(s["filename"])}</td>'
                f'<td class="mono">{html.escape(s.get("format", "Unknown"))}</td>'
                f'<td class="num">—</td>'
                f'<td colspan="5"><span class="batch-err">{html.escape(s["error"])}</span></td>'
                f"<td>—</td>"
                f"</tr>"
            )
            continue

        color_blocks = "".join(
            render_color_block(
                c["hex_rgb"],
                f"{c['name'] or 'Color'} (slot {c['index']})",
                small=True,
            )
            for c in s["colors_used"]
        )
        colors_cell = (
            f'<div class="inline-swatches">'
            f'<span class="mono" style="margin-right:4px;">{len(s["colors_used"])}</span>'
            f"{color_blocks}</div>"
        )

        sym_badges = "".join(
            render_stitch_badge(sym["name"], sym["icon_key"])
            for sym in s["unique_symbols"]
        )
        syms_cell = (
            f'<div class="inline-swatches">'
            f'<span class="mono" style="margin-right:4px;">{len(s["unique_symbols"])}</span>'
            f"{sym_badges}</div>"
        )

        notes_cell = (
            f'<span class="batch-yes">Yes ({s["note_count"]})</span>'
            if s["has_notes"]
            else '<span class="batch-no">No</span>'
        )
        cables_cell = (
            f'<span class="batch-yes">Yes ({s["cable_count"]})</span>'
            if s["has_cables"]
            else '<span class="batch-no">No</span>'
        )
        defs_cell = (
            f'<span class="batch-yes">Yes ({s["stitch_def_count"]})</span>'
            if s["has_stitch_defs"]
            else '<span class="batch-no">No</span>'
        )

        rows.append(
            f"<tr>"
            f'<td>{html.escape(s["filename"])}</td>'
            f'<td class="mono">{html.escape(s.get("format", "STP (D7c)"))}</td>'
            f'<td class="num">{s["width"]}×{s["height"]}</td>'
            f"<td>{colors_cell}</td>"
            f"<td>{syms_cell}</td>"
            f"<td>{notes_cell}</td>"
            f"<td>{cables_cell}</td>"
            f"<td>{defs_cell}</td>"
            f'<td><button type="button" class="btn btn-sm batch-inspect-btn" data-batch-idx="{orig_idx}">Inspect</button></td>'
            f"</tr>"
        )

    document.getElementById("batch-table-body").innerHTML = "".join(rows)
    for btn in document.querySelectorAll(".batch-inspect-btn"):
        btn.addEventListener("click", create_proxy(on_batch_inspect_click))


def on_batch_inspect_click(event):
    idx_str = event.currentTarget.getAttribute("data-batch-idx")
    if idx_str is None:
        return
    idx = int(idx_str)
    if 0 <= idx < len(STATE["batch_items"]):
        item = STATE["batch_items"][idx]
        if item["summary"]["ok"]:
            load_stp_bytes(item["raw_bytes"], item["summary"]["filename"])
            switch_tab("pattern")


async def scan_file_list(file_list):
    """Inspect selected/dropped files, skipping non-pattern assets via header sniff."""
    if not file_list or file_list.length == 0:
        return
    status_el = document.getElementById("batch-status-line")
    status_el.textContent = f"Scanning {file_list.length} file(s)..."
    results = []
    valid_magics = (b"D7c", b"D4C", b"D6C")
    for i in range(file_list.length):
        fitem = file_list.item(i)
        name = getattr(fitem, "webkitRelativePath", "") or fitem.name
        lower = name.lower()
        if not lower.endswith((".stp", ".pat")):
            head_buf = await fitem.slice(0, 4).arrayBuffer()
            head = Uint8Array.new(head_buf).to_bytes()
            if head[:3] not in valid_magics:
                continue
        buf = await fitem.arrayBuffer()
        raw = Uint8Array.new(buf).to_bytes()
        sm = dak_export.scan_stp_summary(raw, filename=name)
        results.append({"summary": sm, "raw_bytes": raw})

    STATE["batch_items"] = results
    status_el.textContent = (
        f"Scanned {len(results)} .stp/.pat file(s) out of {file_list.length} selected."
    )
    render_batch_table()


async def on_batch_files_input(event):
    await scan_file_list(event.target.files)


async def on_batch_drop(event):
    event.preventDefault()
    document.getElementById("batch-dropzone").classList.remove("is-dragover")
    dt = event.dataTransfer
    if dt and dt.files:
        await scan_file_list(dt.files)


def on_batch_dragover(event):
    event.preventDefault()
    document.getElementById("batch-dropzone").classList.add("is-dragover")


def on_batch_dragleave(_event):
    document.getElementById("batch-dropzone").classList.remove("is-dragover")


def _sample_display_name(key, raw):
    ext = ".pat" if raw[:3] in (b"D4C", b"D6C") else ".stp"
    return key.split("/")[-1].replace(".txt", ext)


async def on_batch_scan_samples(_event):
    status_el = document.getElementById("batch-status-line")
    status_el.textContent = "Scanning built-in sample files..."
    results = []
    for key, _lbl in SAMPLES:
        if key == "__synthetic__":
            raw = dak_stp.build_synthetic_stp(24, 24)
            name = "synthetic_24x24.stp"
        else:
            resp = await fetch(key)
            if not resp.ok:
                continue
            buf = await resp.arrayBuffer()
            raw = Uint8Array.new(buf).to_bytes()
            name = _sample_display_name(key, raw)
        sm = dak_export.scan_stp_summary(raw, filename=name)
        results.append({"summary": sm, "raw_bytes": raw})

    STATE["batch_items"] = results
    status_el.textContent = f"Scanned {len(results)} built-in sample files."
    render_batch_table()


def on_batch_filter_click(event):
    flt = event.currentTarget.getAttribute("data-bfilter")
    if not flt:
        return
    STATE["batch_filter"] = flt
    for btn in document.querySelectorAll("[data-bfilter]"):
        btn.classList.toggle("is-active", btn.getAttribute("data-bfilter") == flt)
    render_batch_table()


def on_batch_search_input(event):
    STATE["batch_search"] = event.target.value
    render_batch_table()


# ---------------------------------------------------------------------------
# Single-file UI handlers & Downloads
# ---------------------------------------------------------------------------

async def load_sample_by_key(key):
    if key == "__synthetic__":
        raw = dak_stp.build_synthetic_stp(24, 24)
        load_stp_bytes(raw, "synthetic_24x24.stp")
        return
    set_banner(f"Loading sample {key.split('/')[-1]}...")
    try:
        resp = await fetch(key)
        if not resp.ok:
            raise RuntimeError(f"HTTP {resp.status}")
        buf = await resp.arrayBuffer()
        raw = Uint8Array.new(buf).to_bytes()
        label_name = _sample_display_name(key, raw)
        load_stp_bytes(raw, label_name)
    except Exception as exc:
        set_banner(f"Could not fetch sample ({exc}); falling back to synthetic .stp.", is_error=True)
        raw = dak_stp.build_synthetic_stp(24, 24)
        load_stp_bytes(raw, "synthetic_24x24.stp")


async def on_sample_change(event):
    await load_sample_by_key(event.target.value)


async def on_file_input(event):
    files = event.target.files
    if not files or files.length == 0:
        return
    item = files.item(0)
    buf = await item.arrayBuffer()
    raw = Uint8Array.new(buf).to_bytes()
    load_stp_bytes(raw, item.name)


async def on_drop(event):
    event.preventDefault()
    document.getElementById("control-strip").classList.remove("is-dragover")
    dt = event.dataTransfer
    if not dt or not dt.files or dt.files.length == 0:
        return
    item = dt.files.item(0)
    buf = await item.arrayBuffer()
    raw = Uint8Array.new(buf).to_bytes()
    load_stp_bytes(raw, item.name)


def on_dragover(event):
    event.preventDefault()
    document.getElementById("control-strip").classList.add("is-dragover")


def on_dragleave(_event):
    document.getElementById("control-strip").classList.remove("is-dragover")


def on_tab_click(event):
    tab = event.currentTarget.getAttribute("data-tab")
    if tab:
        switch_tab(tab)


def on_primary_view_click(event):
    view = event.currentTarget.getAttribute("data-view")
    if view:
        switch_primary_view(view)


def on_export_tab_click(event):
    pane = event.currentTarget.getAttribute("data-export")
    if pane:
        switch_export_pane(pane)


def on_jp_color_click(event):
    val = event.currentTarget.getAttribute("data-jpcolor")
    STATE["jp_show_colors"] = val == "1"
    for btn in document.querySelectorAll("[data-jpcolor]"):
        btn.classList.toggle("is-active", btn.getAttribute("data-jpcolor") == val)
    render_japanese_chart()


def on_json_extra_change(event):
    STATE["json_include_extra"] = bool(event.target.checked)
    render_json_export()


def on_layer_click(event):
    mode = event.currentTarget.getAttribute("data-layer")
    if not mode:
        return
    STATE["layer_mode"] = mode
    for btn in document.querySelectorAll("[data-layer]"):
        btn.classList.toggle("is-active", btn.getAttribute("data-layer") == mode)
    render_pattern_canvas()


def on_zoom_change(event):
    STATE["zoom"] = int(event.target.value)
    render_pattern_canvas()


def on_row_order_click(event):
    order = event.currentTarget.getAttribute("data-order")
    STATE["top_down"] = order == "top_down"
    for btn in document.querySelectorAll("[data-order]"):
        btn.classList.toggle("is-active", btn.getAttribute("data-order") == order)
    render_pattern_canvas()
    render_png_export()


def on_palette_mode_click(event):
    pm = event.currentTarget.getAttribute("data-palette")
    if not pm:
        return
    STATE["palette_mode"] = pm
    for btn in document.querySelectorAll("[data-palette]"):
        btn.classList.toggle("is-active", btn.getAttribute("data-palette") == pm)
    render_png_export()


def on_canvas_mousemove(event):
    conv = STATE["converter"]
    if not conv.color_pattern:
        return
    canvas = document.getElementById("pattern-canvas")
    rect = canvas.getBoundingClientRect()
    zoom = STATE["zoom"]
    col = int((event.clientX - rect.left) // zoom)
    disp_r = int((event.clientY - rect.top) // zoom)
    if not (0 <= col < conv.width and 0 <= disp_r < conv.height):
        on_canvas_mouseleave(None)
        return

    src_r = (conv.height - 1 - disp_r) if STATE["top_down"] else disp_r
    c_idx = conv.color_pattern[src_r][col]
    c_obj = conv.color_of(c_idx)
    cell = STATE["cells"][src_r][col]

    readout = document.getElementById("hover-readout")
    readout.innerHTML = (
        f'<span class="mono">Col {col + 1}, Row {src_r + 1}</span>'
        f'<span class="meta-sep">·</span>'
        + render_color_block(c_obj.hex_rgb)
        + f'<span class="mono">{c_obj.hex_rgb}</span>'
        + f'<span>{html.escape(c_obj.name or f"Slot {c_idx}")}</span>'
        f'<span class="meta-sep">·</span>'
        + render_stitch_badge(cell.display_name, dak_export.cell_icon_key(cell))
        + f'<span>{html.escape(cell.display_name)}</span>'
    )

    tip = document.getElementById("canvas-tooltip")
    tip.innerHTML = (
        render_color_block(c_obj.hex_rgb)
        + f'<div><div class="mono">{c_obj.hex_rgb} · ({col + 1}, {src_r + 1})</div>'
        + f'<div>{html.escape(cell.display_name)}</div></div>'
    )
    tip.style.left = f"{int(event.clientX + 14)}px"
    tip.style.top = f"{int(event.clientY + 14)}px"
    tip.classList.add("is-visible")


def on_canvas_mouseleave(_event):
    document.getElementById("canvas-tooltip").classList.remove("is-visible")


def trigger_download(raw_bytes, filename, mime_type):
    u8 = Uint8Array.new(list(raw_bytes))
    blob = Blob.new([u8], {"type": mime_type})
    obj_url = URL.createObjectURL(blob)
    a = document.createElement("a")
    a.href = obj_url
    a.download = filename
    document.body.appendChild(a)
    a.click()
    a.remove()
    URL.revokeObjectURL(obj_url)


def on_download_png(_event):
    if not STATE["png_bytes"]:
        return
    base_name = STATE["filename"].rsplit(".", 1)[0] or "pattern"
    trigger_download(
        STATE["png_bytes"],
        f"{base_name}_{STATE['palette_mode']}.png",
        "image/png",
    )


def on_download_jp_svg(_event):
    if not STATE["jp_svg"]:
        render_japanese_chart()
    if not STATE["jp_svg"]:
        return
    base_name = STATE["filename"].rsplit(".", 1)[0] or "pattern"
    trigger_download(
        STATE["jp_svg"].encode("utf-8"),
        f"{base_name}_japanese_chart.svg",
        "image/svg+xml",
    )


def on_download_jp_png(_event):
    """Rasterize the current Japanese chart SVG at 2x scale via an offscreen canvas."""
    if not STATE["jp_svg"]:
        render_japanese_chart()
    svg_text = STATE["jp_svg"]
    if not svg_text:
        return
    base_name = STATE["filename"].rsplit(".", 1)[0] or "pattern"
    svg_blob = Blob.new([svg_text], {"type": "image/svg+xml;charset=utf-8"})
    svg_url = URL.createObjectURL(svg_blob)
    img = document.createElement("img")

    def handle_load(_ev):
        scale = 2
        w = img.naturalWidth or img.width
        h = img.naturalHeight or img.height
        off = document.createElement("canvas")
        off.width = w * scale
        off.height = h * scale
        ctx = off.getContext("2d")
        ctx.fillStyle = "#ffffff"
        ctx.fillRect(0, 0, off.width, off.height)
        ctx.scale(scale, scale)
        ctx.drawImage(img, 0, 0)
        URL.revokeObjectURL(svg_url)

        def handle_blob(png_blob):
            if png_blob:
                dl_url = URL.createObjectURL(png_blob)
                a = document.createElement("a")
                a.href = dl_url
                a.download = f"{base_name}_japanese_chart.png"
                document.body.appendChild(a)
                a.click()
                a.remove()
                URL.revokeObjectURL(dl_url)

        off.toBlob(create_proxy(handle_blob), "image/png")

    img.addEventListener("load", create_proxy(handle_load))
    img.src = svg_url


def on_download_json(_event):
    if not STATE["json_text"]:
        render_json_export()
    if not STATE["json_text"]:
        return
    base_name = STATE["filename"].rsplit(".", 1)[0] or "pattern"
    trigger_download(
        STATE["json_text"].encode("utf-8"),
        f"{base_name}.json",
        "application/json",
    )


async def init():
    sel = document.getElementById("sample-select")
    sel.innerHTML = "".join(
        f'<option value="{html.escape(k)}">{html.escape(lbl)}</option>'
        for k, lbl in SAMPLES
    )
    sel.addEventListener("change", create_proxy(on_sample_change))

    document.getElementById("stp-file-input").addEventListener(
        "change", create_proxy(on_file_input)
    )

    strip = document.getElementById("control-strip")
    strip.addEventListener("dragover", create_proxy(on_dragover))
    strip.addEventListener("dragleave", create_proxy(on_dragleave))
    strip.addEventListener("drop", create_proxy(on_drop))

    for btn in document.querySelectorAll(".nav-tab"):
        btn.addEventListener("click", create_proxy(on_tab_click))
    for btn in document.querySelectorAll("[data-view]"):
        btn.addEventListener("click", create_proxy(on_primary_view_click))
    for btn in document.querySelectorAll("[data-export]"):
        btn.addEventListener("click", create_proxy(on_export_tab_click))
    for btn in document.querySelectorAll("[data-jpcolor]"):
        btn.addEventListener("click", create_proxy(on_jp_color_click))
    for btn in document.querySelectorAll("[data-layer]"):
        btn.addEventListener("click", create_proxy(on_layer_click))
    for btn in document.querySelectorAll("[data-order]"):
        btn.addEventListener("click", create_proxy(on_row_order_click))
    for btn in document.querySelectorAll("[data-palette]"):
        btn.addEventListener("click", create_proxy(on_palette_mode_click))

    document.getElementById("zoom-select").addEventListener(
        "change", create_proxy(on_zoom_change)
    )
    document.getElementById("json-extra-toggle").addEventListener(
        "change", create_proxy(on_json_extra_change)
    )

    canvas = document.getElementById("pattern-canvas")
    canvas.addEventListener("mousemove", create_proxy(on_canvas_mousemove))
    canvas.addEventListener("mouseleave", create_proxy(on_canvas_mouseleave))

    document.getElementById("download-png-btn").addEventListener(
        "click", create_proxy(on_download_png)
    )
    document.getElementById("download-jpsvg-btn").addEventListener(
        "click", create_proxy(on_download_jp_svg)
    )
    document.getElementById("download-jppng-btn").addEventListener(
        "click", create_proxy(on_download_jp_png)
    )
    document.getElementById("download-json-btn").addEventListener(
        "click", create_proxy(on_download_json)
    )

    # Batch Scanner wiring
    document.getElementById("batch-files-input").addEventListener(
        "change", create_proxy(on_batch_files_input)
    )
    document.getElementById("batch-dir-input").addEventListener(
        "change", create_proxy(on_batch_files_input)
    )
    document.getElementById("batch-scan-samples-btn").addEventListener(
        "click", create_proxy(on_batch_scan_samples)
    )
    bdrop = document.getElementById("batch-dropzone")
    bdrop.addEventListener("dragover", create_proxy(on_batch_dragover))
    bdrop.addEventListener("dragleave", create_proxy(on_batch_dragleave))
    bdrop.addEventListener("drop", create_proxy(on_batch_drop))

    for btn in document.querySelectorAll("[data-bfilter]"):
        btn.addEventListener("click", create_proxy(on_batch_filter_click))
    document.getElementById("batch-search-input").addEventListener(
        "input", create_proxy(on_batch_search_input)
    )

    await load_sample_by_key(SAMPLES[0][0])


asyncio.ensure_future(init())
