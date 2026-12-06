#!/usr/bin/env python3
"""Standalone, importable DesignaKnit .stp binary reader and data model.

Strictly decoupled from SVG/JSON exporters or UI presentation concerns.
Uses only Python's standard `struct` and `zlib` modules and runs identically
under desktop Python 3 and PyScript / Pyodide.

Binary File Layout (`.stp`, magic `D7c`, little-endian)
-------------------------------------------------------
All multi-byte integers are little-endian; variable strings inside fixed-size
records are Delphi ShortStrings (1-byte length + Windows-1252 characters).
Pattern matrices store row 0 as the bottom knitted row (bottom-to-top).

    Section                 Size                      Encoding
    ----------------------  ------------------------  ------------------------
    Header (tStitchPattern) 0xF8 (248) bytes          Plaintext
    Color pattern chain     variable block chain      4B plaintext hdr + XOR RLE
    Stitch pattern chain    variable block chain      4B plaintext hdr + XOR RLE
    Color palette           71 x 25 = 1,775 bytes     Plaintext (tPaltItem)
    Stitch palette          48 x 2  = 96 bytes        Plaintext (SPchar, SPflags)
    Colour changer table    height x 6 bytes          Plaintext (6 yarn slots/row)
    Note lines              2 + sum(1 + len) bytes    Plaintext (up to 10 lines)
    Cable definitions       cable_count x 590 bytes   Plaintext (version >= 7)
    Stitch definitions      def_count x 1,270 bytes   Plaintext (version >= 16)
    Publication record      variable                  Plaintext (if HasPubrec == ',')
    Trace image             0x148 (328) bytes         Plaintext (if HasTraceImage == 'd')

How XOR Decryption Works
------------------------
Only the RLE-compressed payload bytes inside the color and stitch block chains
are encrypted; every section boundary and every 4-byte block header
(`int16 end_row`, `int16 size`) is plaintext, so `inspect_chunks()` can map the
entire file without decrypting anything.

The cipher is a symmetric XOR stream cipher using a 21,000-byte keystream
derived solely from plaintext fields in the file header (`currentver`,
`DesignerNum`, `PatternCollectionNumber`, `RandomNum`,
`DesignerProtectionOptions`, `DesignersCustomerLicence`, and `DesignerMessage`).
No external secret key is required: `derive_xor_key()` reconstructs the exact
keystream from the header in three deterministic integer/ASCII stages, and each
pattern block is decrypted (or re-encrypted) by XORing byte-for-byte starting
from `key[0]`.

Maintainer / Extension Guide
----------------------------
* Adding header fields: append `(attr, offset, struct_fmt, dk_name)` to
  `_HEADER_FIELDS`. Supported formats: `B`, `h`, `H`, `i`, `f`, `s<N>`
  (ShortString), `c<N>` (NUL-terminated C string), `a<N>` (raw bytes).
* Adding stitch names: add `SPchar -> display name` entries to
  `STITCH_FONT_NAMES`. (Visual icon keys belong in `dak_export.py`.)
* Adding new trailing/versioned chunks: update BOTH `inspect_chunks()` and
  `parse_bytes()` in lockstep so pre-decryption byte offsets stay exact.
"""

import struct
import zlib

__all__ = [
    "STPError",
    "TEXT_ENCODING",
    "KEY_CONCAT_LIMITS_DK9",
    "KEY_CONCAT_LIMITS_LEGACY",
    "SYMBDEF_SLOTS",
    "STITCH_FONT_NAMES",
    "ChunkInfo",
    "DAKColor",
    "DAKStitch",
    "STPBlock",
    "STPHeader",
    "PATHeader",
    "CableDefinition",
    "StitchDefinition",
    "Notation",
    "PubRec",
    "TraceImage",
    "Cell",
    "DAKPatternConverter",
    "signExt_b2d",
    "getByteAt",
    "getWordAt",
    "getSignedWordAt",
    "getDWordAt",
    "getSignedDWordAt",
    "putWordAt",
    "getStringAt",
    "rle",
    "inspect_stp_chunks",
    "parse_stp",
    "read_stp",
    "build_synthetic_stp",
]

TEXT_ENCODING = "cp1252"
_INT32_MIN = -(1 << 31)
_INT32_MAX = (1 << 31) - 1

# Progressive concatenation truncation limits used during Stage 1 of XOR key
# derivation (standard DK9 limits vs. wider limits used by legacy writers).
KEY_CONCAT_LIMITS_DK9 = (0x06, 0x15, 0x24, 0x29, 0x38, 0x47)
KEY_CONCAT_LIMITS_LEGACY = (0x6E, 0x7D, 0x8C, 0xAA, 0xB9, 0xC8)

SYMBDEF_SLOTS = (
    "hand_rs_knit",
    "hand_ws_purl",
    "hand_rs_purl",
    "hand_ws_knit",
    "machine",
)

# Maps DesignaKnit SPchar byte values to human-readable stitch names.
STITCH_FONT_NAMES = {
    0x20: "Knit",
    0x2E: "Purl",
    0x30: "Hold / Non-Knit",
    0x32: "Tuck 2",
    0x34: "Tuck 4",
    0x2B: "Tuck",
    0x3D: "Slip",
    0x22: "Transfer / Double Eye",
    0x23: "Miss / Float",
    0x83: "Yarn Over",
    0x84: "Knit 2 Together",
    0x85: "Slip Slip Knit",
    0x86: "Centered Double Decrease",
    0x87: "Make 1 Left",
    0x88: "Make 1 Right",
    0x89: "Purl 2 Together",
    0x8A: "Slip 1, Knit 1, Pass Over",
}


class STPError(ValueError):
    """Raised when an .stp file is invalid, truncated, or fails structural checks."""


# ---------------------------------------------------------------------------
# Low-level binary helpers
# ---------------------------------------------------------------------------

def signExt_b2d(x):
    return (((x & 0xFF) ^ 0x80) - 0x80) & 0xFFFFFFFF


def getByteAt(data, i):
    return data[i] & 0xFF


def getWordAt(data, i):
    return struct.unpack_from("<H", data, i)[0]


def getSignedWordAt(data, i):
    return struct.unpack_from("<h", data, i)[0]


def getDWordAt(data, i):
    return struct.unpack_from("<I", data, i)[0]


def getSignedDWordAt(data, i):
    return struct.unpack_from("<i", data, i)[0]


def putWordAt(data, i, x):
    data[i] = x & 0xFF
    data[i + 1] = (x >> 8) & 0xFF


def _pascal_bytes(data, i, field_size=None):
    size = getByteAt(data, i)
    if field_size is not None:
        size = min(size, field_size - 1)
    return bytes(data[i + 1 : i + 1 + size])


def getStringAt(data, i, field_size=None):
    """Decode a Delphi ShortString (length byte + Windows-1252 chars)."""
    return _pascal_bytes(data, i, field_size).decode(TEXT_ENCODING, "replace")


def _cstr(data):
    return bytes(data).split(b"\0", 1)[0].decode(TEXT_ENCODING, "replace").rstrip()


def _real48(b):
    """Decode a 6-byte Turbo Pascal / Delphi Real48 floating-point value."""
    exp = b[0]
    if exp == 0:
        return 0.0
    mant = int.from_bytes(bytes(b[1:6]), "little")
    sign = -1.0 if mant & (1 << 39) else 1.0
    mant &= (1 << 39) - 1
    return sign * (1.0 + mant / float(1 << 39)) * (2.0 ** (exp - 129))


def _need(data, pos, size, what):
    if pos < 0 or pos + size > len(data):
        raise STPError(
            "file truncated while reading {} at offset {:#x}".format(what, pos)
        )


def _check_int32(value):
    """Enforce signed 32-bit bounds matching the Pascal/Delphi key arithmetic."""
    if not _INT32_MIN <= value <= _INT32_MAX:
        raise STPError("integer overflow while deriving decryption key")
    return value


def _trunc_mod(a, b):
    """Remainder truncated toward zero (matches signed integer division)."""
    r = abs(a) % abs(b)
    return -r if a < 0 else r


def _int_to_str(value):
    return str(value).encode("ascii")[:15]


def _append_short(dst, src, max_len):
    return (dst + src)[:max_len]


def rle(raw_row, offset=0):
    """Run-length encode a single row of byte values for DK9 .stp blocks.

    Values < 0x7F are stored literally; repeats of 2..126 are emitted as
    (0x80 | count, value). Single values >= 0x7F are emitted as (0x81, value).
    """
    n = len(raw_row)
    if n == 0:
        return b""
    out = bytearray()
    i = 0
    while i < n:
        val = (raw_row[i] + offset) & 0xFF
        run = 1
        while (
            i + run < n
            and run < 0x7E
            and ((raw_row[i + run] + offset) & 0xFF) == val
        ):
            run += 1
        if run == 1 and val < 0x7F:
            out.append(val)
        else:
            out.append(0x80 | run)
            out.append(val)
        i += run
    return bytes(out)


# ---------------------------------------------------------------------------
# Header metadata table (exact DesignaKnit 9 tStitchPattern offsets)
# ---------------------------------------------------------------------------

_HEADER_FIELDS = (
    ("stitchmem", 0x03, "h", "stitchmem"),
    ("rowmem", 0x05, "h", "rowmem"),
    ("width", 0x07, "h", "patternstitches"),
    ("height", 0x09, "h", "patternrows"),
    ("xrepeats", 0x0B, "h", "xrepeats"),
    ("yrepeats", 0x0D, "h", "yrepeats"),
    ("sel_x1", 0x0F, "h", "SelX1"),
    ("sel_x2", 0x11, "h", "SelX2"),
    ("sel_y1", 0x13, "h", "SelY1"),
    ("sel_y2", 0x15, "h", "SelY2"),
    ("box_y1", 0x17, "h", "BoxY1"),
    ("box_y2", 0x19, "h", "BoxY2"),
    ("cable_count", 0x1B, "h", "StoredPatContainsCables"),
    ("stitch_def_count", 0x1D, "h", "StoredPatContainsSymbDefs"),
    ("main_colour", 0x1F, "B", "PatMainColour"),
    ("currentver", 0x20, "B", "currentver"),
    ("palt_paint_lmb", 0x21, "B", "PaltPaintLMB"),
    ("palt_paint_mmb", 0x22, "B", "PaltPaintMMB"),
    ("palt_paint_rmb", 0x23, "B", "PaltPaintRMB"),
    ("stitch_paint_lmb", 0x24, "B", "StitchPaintLMB"),
    ("stitch_paint_mmb", 0x25, "B", "StitchPaintMMB"),
    ("stitch_paint_rmb", 0x26, "B", "StitchPaintRMB"),
    ("dragged_colway", 0x27, "B", "DraggedColWay"),
    ("modified_since_cway", 0x28, "B", "ModifiedSinceCway"),
    ("juggled_colway", 0x29, "B", "JuggledColway"),
    ("cway_stored_for_over4needles", 0x2A, "B", "cwayStoredForOver4needles"),
    ("cut_and_sew", 0x2B, "B", "CutAndSew"),
    ("cway_method", 0x2C, "B", "cwayMethod"),
    ("cway_stored_for_method", 0x2D, "B", "cwayStoredForMethod"),
    ("stitch_font_number", 0x2E, "B", "StitchFontNumber"),
    ("num_note_lines", 0x2F, "B", "NumNoteLines"),
    ("has_stitch_pattern", 0x30, "B", "HasStitchPattern"),
    ("spalt_priority", 0x31, "B", "SPaltPriority"),
    ("grid_intervals_centred", 0x32, "B", "xxxGridIntervalsCentred"),
    ("spbyte5", 0x33, "B", "spbyte5"),
    ("spbyte6", 0x34, "B", "spbyte6"),
    ("designer_num", 0x35, "i", "DesignerNum"),
    ("pattern_collection_number", 0x39, "i", "PatternCollectionNumber"),
    ("random_num", 0x3D, "h", "RandomNum"),
    ("designer_protection_options", 0x3F, "H", "DesignerProtectionOptions"),
    ("designers_customer_licence", 0x41, "s31", "DesignersCustomerLicence"),
    ("designer_message", 0x60, "s81", "DesignerMessage"),
    ("hacked_licence", 0x9C, "B", "HackedLicenceStp"),
    ("palt_cols_y", 0x9D, "B", "PaltColsY"),
    ("palt_cols_s", 0x9E, "B", "PaltColsS"),
    ("palt_cols_ys", 0x9F, "B", "PaltColsYS"),
    ("palt_rows_y", 0xA0, "B", "PaltRowsY"),
    ("palt_rows_s", 0xA1, "B", "PaltRowsS"),
    ("palt_rows_ys", 0xA2, "B", "PaltRowsYS"),
    ("cway_stored_for_cc_type", 0xA3, "B", "CwayStoredForCcType"),
    ("cway_stored_for_cc_used", 0xA4, "B", "CwayStoredForCcUsed"),
    ("cway_stored_for_preselect", 0xA5, "B", "CwayStoredForPreselect"),
    ("font_name", 0xB1, "c32", "FontNameVer7"),
    ("best_guess_jacq_seq", 0xD1, "a6", "BestGuessJacqSeq"),
    ("srds_dat_file", 0xD7, "B", "SRDS_Dat_File"),
    ("version", 0xD8, "B", "CreatedOrSavedByDK89"),
    ("sd_h_ruler_x", 0xD9, "f", "SDhRulerX"),
    ("sd_h_ruler_y", 0xDD, "f", "SDhRulerY"),
    ("sd_v_ruler_x", 0xE1, "f", "SDvRulerX"),
    ("sd_v_ruler_y", 0xE5, "f", "SDvRulerY"),
    ("start_hknitting_at_left", 0xE9, "B", "StartHKnittingAtLeft"),
    ("circular_not_flat", 0xEA, "B", "CircularNotFlat"),
    ("main_back_symbol_type", 0xEB, "B", "MainBackSymbolType"),
    ("start_hknitting_wrong_side", 0xEC, "B", "StartHKnittingWrongSide"),
    ("has_colour_pattern", 0xED, "B", "HasColourPattern"),
    ("stp_use_changer", 0xEE, "B", "StpUseChanger"),
    ("has_pubrec", 0xEF, "B", "HasPubrec"),
    ("e6000_tech_num", 0xF0, "h", "E6000techNumStp"),
    ("e8000_tech_num", 0xF2, "h", "E8000techNumStp"),
    ("has_trace_image", 0xF4, "B", "HasTraceImage"),
    ("spare_bytes", 0xF5, "a3", "SpareBytes"),
)


# ---------------------------------------------------------------------------
# Domain classes (decoded .stp sections, palettes, cables, and resolved cells)
# ---------------------------------------------------------------------------

class ChunkInfo:
    """Structural section/block metadata extracted without decryption."""

    def __init__(
        self,
        kind,
        label,
        offset,
        size,
        encrypted=False,
        end_row=None,
        detail="",
    ):
        self.kind = kind
        self.label = label
        self.offset = offset
        self.size = size
        self.encrypted = encrypted
        self.end_row = end_row
        self.detail = detail

    @property
    def end_offset(self):
        return self.offset + self.size

    def as_dict(self):
        return {
            "kind": self.kind,
            "label": self.label,
            "offset": self.offset,
            "end_offset": self.end_offset,
            "size": self.size,
            "encrypted": self.encrypted,
            "end_row": self.end_row,
            "detail": self.detail,
        }


class STPHeader:
    """The 0xF8-byte unencrypted tStitchPattern file header."""

    FIELDS = _HEADER_FIELDS
    file_format = "STP (D7c)"

    def __init__(self, raw):
        self.raw = bytes(raw[:0xF8])
        self.magic = self.raw[0:3]
        for name, off, kind, _ in _HEADER_FIELDS:
            if kind == "B":
                v = self.raw[off]
            elif kind in ("h", "H", "i", "f"):
                v = struct.unpack_from("<" + kind, self.raw, off)[0]
            elif kind[0] == "s":
                v = getStringAt(self.raw, off, int(kind[1:]))
            elif kind[0] == "c":
                v = _cstr(self.raw[off : off + int(kind[1:])])
            else:
                v = bytes(self.raw[off : off + int(kind[1:])])
            setattr(self, name, v)

    @property
    def background_color_index(self):
        return self.main_colour or 0x20

    @property
    def stores_cables(self):
        return self.version >= 7

    @property
    def stores_stitch_definitions(self):
        return self.version >= 16

    def field_rows(self):
        rows = []
        for attr, off, kind, dk_name in _HEADER_FIELDS:
            val = getattr(self, attr)
            if isinstance(val, bytes):
                val = val.hex()
            elif isinstance(val, float):
                val = round(val, 4)
            rows.append(
                {
                    "offset": off,
                    "dk_name": dk_name,
                    "attr": attr,
                    "kind": kind,
                    "value": val,
                }
            )
        return rows


_PAT_HEADER_FIELDS = (
    ("dos_color_map", 0x03, "a129", "DOS ASCII Color Map (0..128)"),
    ("dos_secondary_map", 0x84, "a129", "DOS Secondary Color Map"),
    ("ega_bgr_palette", 0x105, "a48", "16-Color EGA/VGA BGR Palette"),
    ("dos_flags_pre", 0x135, "a5", "Legacy Color Count / Mode Bytes"),
    ("width", 0x13A, "h", "patternstitches"),
    ("height", 0x13C, "h", "patternrows"),
    ("xrepeats", 0x13E, "h", "xrepeats"),
    ("yrepeats", 0x140, "h", "yrepeats"),
    ("sel_x1", 0x142, "h", "SelX1"),
    ("sel_x2", 0x144, "h", "SelX2"),
    ("sel_y1", 0x146, "h", "SelY1"),
    ("sel_y2", 0x148, "h", "SelY2"),
    ("box_y1", 0x14A, "h", "BoxY1"),
    ("pat_box_flags", 0x14C, "a5", "BoxY2 / Pre-DK7 Header Bytes"),
    ("main_colour", 0x151, "B", "PatMainColour"),
    ("currentver", 0x152, "B", "currentver"),
    ("palt_paint_lmb", 0x153, "B", "PaltPaintLMB"),
    ("palt_paint_mmb", 0x154, "B", "PaltPaintMMB"),
    ("palt_paint_rmb", 0x155, "B", "PaltPaintRMB"),
    ("pat_paint_extra", 0x156, "a4", "Legacy Paint / Stitch State"),
    ("cway_method", 0x15A, "B", "Legacy Mode / cwayMethod"),
    ("pat_tail_flags", 0x15B, "a6", "Legacy DOS Tail Flags"),
    ("stitchmem", 0x161, "h", "stitchmem"),
    ("rowmem", 0x163, "h", "rowmem"),
)


class PATHeader:
    """The 0x165-byte header of legacy DesignaKnit .pat (D4C/D6C) files."""

    FIELDS = _PAT_HEADER_FIELDS
    stores_cables = False
    stores_stitch_definitions = False
    cable_count = 0
    stitch_def_count = 0
    stitch_font_number = 0
    start_hknitting_at_left = 0
    circular_not_flat = 0
    start_hknitting_wrong_side = 0
    has_colour_pattern = 1
    has_stitch_pattern = 0
    stp_use_changer = 0
    e6000_tech_num = 0
    e8000_tech_num = 0
    pattern_collection_number = 0
    has_pubrec = 0
    has_trace_image = 0

    def __init__(self, raw):
        self.raw = bytes(raw[:0x165])
        self.magic = self.raw[0:3]
        self.version = 4 if self.magic == b"D4C" else 6
        self.file_format = "PAT ({})".format(self.magic.decode("ascii", "replace"))
        self.font_name = ""
        for name, off, kind, _ in _PAT_HEADER_FIELDS:
            if kind == "B":
                v = self.raw[off]
            elif kind == "h":
                v = struct.unpack_from("<h", self.raw, off)[0]
            else:
                v = bytes(self.raw[off : off + int(kind[1:])])
            setattr(self, name, v)

    @property
    def background_color_index(self):
        return self.main_colour

    def field_rows(self):
        rows = []
        for attr, off, kind, dk_name in _PAT_HEADER_FIELDS:
            val = getattr(self, attr)
            if isinstance(val, bytes):
                hex_str = val.hex()
                val = hex_str if len(hex_str) <= 32 else hex_str[:32] + "..."
            rows.append(
                {
                    "offset": off,
                    "dk_name": dk_name,
                    "attr": attr,
                    "kind": kind,
                    "value": val,
                }
            )
        return rows


class DAKColor:
    """A 25-byte DesignaKnit tPaltItem entry."""

    def __init__(
        self,
        code=0x10,
        n=None,
        symbol=0,
        name="",
        r=0,
        g=0,
        b=0,
        binary=None,
        index=0,
    ):
        self.index = index
        if binary is not None:
            self.raw = bytes(binary[:25])
            self.code = getByteAt(self.raw, 0)
            self.flags = self.code
            self.symbol = getByteAt(self.raw, 1)
            self.temp_flag = getByteAt(self.raw, 2)
            self.n = getByteAt(self.raw, 3)
            self.number = self.n
            self.memo = getByteAt(self.raw, 4)
            self.texture = getByteAt(self.raw, 5)
            self.rgb = bytearray(
                [getByteAt(self.raw, 6), getByteAt(self.raw, 7), getByteAt(self.raw, 8)]
            )
            self.name = getStringAt(self.raw, 9, 16)
        else:
            self.raw = b""
            self.code = code
            self.flags = code
            self.n = n
            self.number = n
            self.symbol = ord(symbol) if isinstance(symbol, str) and symbol else (symbol or 0)
            self.temp_flag = 0
            self.memo = 0
            self.texture = 0
            self.name = name
            self.rgb = bytearray([r & 0xFF, g & 0xFF, b & 0xFF])

    @property
    def defined(self):
        return bool(self.code & 0x10)

    @property
    def hex_rgb(self):
        return "#{:02X}{:02X}{:02X}".format(self.rgb[0], self.rgb[1], self.rgb[2])

    @property
    def rgb_tuple(self):
        return (self.rgb[0], self.rgb[1], self.rgb[2])

    @property
    def symbol_char(self):
        if 32 <= self.symbol < 127:
            return chr(self.symbol)
        return ""

    def string(self):
        ch = self.symbol_char or "?"
        return "{0}, {1}, '{2}', '{3}', {4}".format(
            hex(self.code), str(self.n), ch, self.name, self.hex_rgb
        )


class DAKStitch:
    """An entry from the 48-slot stitch palette (SPchar, SPflags)."""

    def __init__(self, index, symbol, flags, stitch_def=None):
        self.index = index          # 0-based index in stitch_types
        self.number = index + 1     # 1-based cell value in stitch_pattern
        self.symbol = symbol        # SPchar byte
        self.flags = flags          # SPflags byte
        self.stitch_def = stitch_def

    @property
    def defined(self):
        return self.symbol != 0

    @property
    def symbol_char(self):
        if 32 <= self.symbol < 127:
            return chr(self.symbol)
        return ""

    @property
    def name(self):
        if self.symbol in STITCH_FONT_NAMES:
            return STITCH_FONT_NAMES[self.symbol]
        if self.stitch_def is not None:
            for abbr in self.stitch_def.abbreviations:
                if abbr:
                    return abbr
        if self.symbol_char:
            return "Stitch '{}'".format(self.symbol_char)
        if self.symbol == 0:
            return "Undefined"
        return "Stitch 0x{:02X}".format(self.symbol)

    def string(self):
        return "#{0}: sym=0x{1:02X} ('{2}'), flags=0x{3:02X}, name={4}".format(
            self.number, self.symbol, self.symbol_char or "?", self.flags, self.name
        )


class STPBlock:
    """One RLE block of a pattern chain (`int16 end_row`, `int16 size`, payload).

    If `xorkey` is supplied, the encrypted payload bytes are decrypted in place
    by XORing with `xorkey[0 : size]`. Note that every block restarts at byte 0
    of the keystream rather than continuing from the previous block's offset.
    """

    def __init__(self, buffer, start, xorkey=None, end_row=None, data=None):
        self.offset = start
        if data is not None and end_row is not None:
            self.end_row = end_row
            self.height = end_row
            self.size = len(data)
            self.data = bytearray(data)
            return

        self.end_row = getSignedWordAt(buffer, start)
        self.height = self.end_row
        self.size = getSignedWordAt(buffer, start + 2)
        if self.size < 0:
            raise STPError("negative block size {} at {:#x}".format(self.size, start))
        _need(buffer, start + 4, self.size, "block payload")
        if xorkey is not None:
            if self.size > len(xorkey):
                raise STPError(
                    "block size {} exceeds key length {} at {:#x}".format(
                        self.size, len(xorkey), start
                    )
                )
            self.data = bytearray(self.size)
            for i in range(self.size):
                self.data[i] = buffer[start + 4 + i] ^ xorkey[i]
        else:
            self.data = bytearray(buffer[start + 4 : start + 4 + self.size])

    def raw(self):
        return (
            bytearray(
                [
                    self.end_row & 0xFF,
                    (self.end_row >> 8) & 0xFF,
                    self.size & 0xFF,
                    (self.size >> 8) & 0xFF,
                ]
            )
            + self.data
        )


class CableDefinition:
    """A 590-byte tCable record."""

    def __init__(self, raw):
        self.raw = bytes(raw)
        self.width = raw[0]
        self.front = raw[1]
        self.back = raw[2]
        self.flags = raw[3]
        self.abbrev_suffix = raw[4]
        self.used = raw[5]
        self.code = getStringAt(raw, 0x06, 9)
        self.source = getStringAt(raw, 0x0F, 11)
        self.name = getStringAt(raw, 0x1A, 41)
        self.standard_number = getSignedWordAt(raw, 0x44)
        self.id = getSignedWordAt(raw, 0x46)
        self.abbreviation = getStringAt(raw, 0x48, 9)
        self.temp_byte = raw[0x51]
        self.alert_sound_type = raw[0x52]
        self.instruction1 = getStringAt(raw, 0x58, 201)
        self.instruction2 = getStringAt(raw, 0x121, 201)

    @property
    def description(self):
        return " ".join(s for s in (self.instruction1, self.instruction2) if s)

    @property
    def crosses_right(self):
        return bool(self.flags & 1)

    @property
    def purl_centre(self):
        return not (2 <= (self.flags >> 4) <= 3)

    def knit_purl(self):
        w, n1, n2 = self.width, self.front, self.back
        if n2 == 0:
            if self.crosses_right:
                return "K" * n1 + "P" * max(0, w - n1)
            return "P" * max(0, w - n1) + "K" * n1
        if n1 + n2 >= w or not self.purl_centre:
            return "K" * w
        mid = "P" * (w - n1 - n2)
        if self.crosses_right:
            return "K" * n1 + mid + "K" * n2
        return "K" * n2 + mid + "K" * n1


class StitchDefinition:
    """A 1270-byte tSymbDef record."""

    def __init__(self, raw):
        self.raw = bytes(raw)
        self.symbol = raw[0]
        self.abbreviations = [
            getStringAt(raw, 0x01 + 21 * i, 21) for i in range(5)
        ]
        self.instructions = [
            getStringAt(raw, 0x6A + 225 * i, 225) for i in range(5)
        ]

    def abbreviation(self, slot):
        return self.abbreviations[SYMBDEF_SLOTS.index(slot)]

    def instruction(self, slot):
        return self.instructions[SYMBDEF_SLOTS.index(slot)]


class Notation:
    """One tPubNotationHeader record + text lines."""

    def __init__(self, raw, lines):
        self.raw = bytes(raw)
        self.feature = raw[0]
        self.font_name = getStringAt(raw, 0x01, 81)
        self.font_size = getSignedWordAt(raw, 0x52)
        self.num_text_lines = getSignedWordAt(raw, 0x5E)
        self.line_bytes = list(struct.unpack_from("<8h", raw, 0x88))
        self.lines = lines


class PubRec:
    """tPubRec publication record."""

    def __init__(self, header, notations):
        self.raw_header = bytes(header)
        self.has_unicode = header[0x1C]
        self.num_notations = header[0x1D]
        self.shape_fn = _cstr(header[0x21 : 0x21 + 1001])
        self.notations = notations


class TraceImage:
    """tOpdTrace background trace record."""

    def __init__(self, raw):
        self.raw = bytes(raw)
        self.file_name = getStringAt(raw, 0, 256)
        self.mid_x_mm = _real48(raw[0x100:0x106])
        self.mid_y_mm = _real48(raw[0x106:0x10C])
        self.width_mm = _real48(raw[0x10C:0x112])
        self.height_mm = _real48(raw[0x112:0x118])
        self.brightness = raw[0x118]
        self.tint = raw[0x119]
        self.quality = raw[0x11A]
        self.image_type = raw[0x11B]


class Cell:
    """Resolved stitch-pattern cell (either a DAKStitch or a CableDefinition slice)."""

    def __init__(self, stitch=None, cable=None, cable_offset=0):
        self.stitch = stitch
        self.cable = cable
        self.cable_offset = cable_offset

    @property
    def display_name(self):
        if self.cable is not None:
            kp = self.cable.knit_purl()
            ch = kp[self.cable_offset] if self.cable_offset < len(kp) else "K"
            return "{} ({} {}/{}, {})".format(
                self.cable.name or self.cable.abbreviation or "Cable",
                ch,
                self.cable_offset + 1,
                self.cable.width,
                self.cable.abbreviation or self.cable.code,
            )
        return self.stitch.name if self.stitch is not None else "Unknown"


# ---------------------------------------------------------------------------
# Main Binary Extraction & Decryption Class
# ---------------------------------------------------------------------------

class DAKPatternConverter:
    """Importable DesignaKnit .stp binary parser and chunk inspector."""

    stp_max_x = 2000
    stp_max_y = 3000
    header_size = 0xF8
    max_colors = 71
    color_size = 25
    color_data_size = max_colors * color_size  # 1775 (0x6EF)
    color_gap = 13
    max_stitches = 48
    stitch_size = 2
    stitch_data_size = max_stitches * stitch_size  # 96 (0x60)
    row_yarn_slot_count = 6
    max_note_lines = 10
    cable_record_size = 590
    stitch_record_size = 1270
    pubrec_header_size = 0x4D2
    notation_header_size = 0xCA
    max_notations = 30
    max_notation_lines = 8
    trace_record_size = 0x148
    cable_flag = 0x40
    xor_key_length = 21000
    stp_magic = b"D7c"
    pat_magics = (b"D4C", b"D6C")
    pat_header_size = 0x165
    symbol_offset = 0x20

    def __init__(self, debug=False):
        self.debug = debug
        self.reset()

    def reset(self):
        self.filename = None
        self.raw_bytes = b""
        self.header = None
        self.height = 0
        self.width = 0
        self.color_blocks = []
        self.stitch_blocks = []
        self.color_pattern = []    # list[bytes], row 0 = bottom knitted row
        self.stitch_pattern = []   # list[bytes], row 0 = bottom knitted row
        self.colors = {}           # dict[int, DAKColor] (0..70)
        self.color_list = []       # list[DAKColor] length 71
        self.stitches = {}         # dict[int, DAKStitch] (1..48)
        self.stitch_list = []      # list[DAKStitch] length 48
        self.row_yarns = []
        self.notes = []
        self.cables = []
        self.stitch_definitions = []
        self.pubrec = None
        self.trace_image = None
        self.trailing_bytes = b""
        self.chunks = []
        self.offsets = {}
        self.warnings = []
        self.output_data = b""

    # ---- Pre-decryption structural chunk walker -------------------------

    def _decode_pat_rle(self, data, start, width, height):
        """Decode plaintext .pat RLE stream starting at `start` (0x165)."""
        pos = start
        rows = []
        for row_idx in range(height):
            out = bytearray()
            while len(out) < width:
                _need(data, pos, 1, ".pat RLE row {}".format(row_idx))
                val = data[pos]
                pos += 1
                run = 1
                if val & 0x80:
                    run = val & 0x7F
                    _need(data, pos, 1, ".pat RLE repeat value")
                    val = data[pos]
                    pos += 1
                if run > 0:
                    out.extend(bytes((val,)) * run)
            if len(out) != width:
                raise STPError(".pat row {} overruns pattern width".format(row_idx))
            rows.append(bytes(out))
        return rows, pos

    def _skip_pat_post_rle(self, data, pos):
        """Advance past the optional DOS record block terminated by 0xFE."""
        n = len(data)
        if pos >= n:
            return pos
        if data[pos] == 0xFE:
            return pos + 1
        if pos + 1 < n and data[pos] == 0xFF and data[pos + 1] == 0xFE:
            return pos + 2
        cur = pos + 1
        while cur < n:
            b = data[cur]
            cur += 1
            if b == 0xFE:
                return cur
            if cur >= n:
                break
            cur += data[cur] + 1
            if cur >= n:
                break
            cur += data[cur] + 3
        return min(cur, n)

    def _inspect_pat_chunks(self, data):
        if len(data) < self.pat_header_size:
            raise STPError("file is too short for a .pat header (need 357 bytes)")
        hdr = PATHeader(data)
        width, height = hdr.width, hdr.height
        if not (0 < width <= self.stp_max_x and 0 < height <= self.stp_max_y):
            raise STPError("unsupported .pat dimensions {}x{}".format(width, height))

        chunks = [
            ChunkInfo(
                kind="header",
                label="Header (.pat DOS Tables + Properties)",
                offset=0,
                size=self.pat_header_size,
                encrypted=False,
                detail="Magic {}, {}x{}, main color slot {}".format(
                    hdr.magic.decode("ascii", "replace"), width, height, hdr.main_colour
                ),
            )
        ]

        rle_start = self.pat_header_size
        _, rle_end = self._decode_pat_rle(data, rle_start, width, height)
        chunks.append(
            ChunkInfo(
                kind="color_block",
                label="Color Pattern (Plaintext RLE)",
                offset=rle_start,
                size=rle_end - rle_start,
                encrypted=False,
                end_row=height,
                detail="Rows 1..{} ({}B unencrypted RLE)".format(
                    height, rle_end - rle_start
                ),
            )
        )

        pos = rle_end
        if pos < len(data):
            sep_end = self._skip_pat_post_rle(data, pos)
            chunks.append(
                ChunkInfo(
                    kind="pat_separator",
                    label="Post-RLE / 0xFE Marker",
                    offset=pos,
                    size=sep_end - pos,
                    encrypted=False,
                    detail="DOS separator / legacy trailer marker",
                )
            )
            pos = sep_end

        if pos + self.color_data_size <= len(data):
            chunks.append(
                ChunkInfo(
                    kind="color_palette",
                    label="Color Palette (71 x tPaltItem)",
                    offset=pos,
                    size=self.color_data_size,
                    encrypted=False,
                    detail="71 slots x 25 bytes (flags, symbol, box pos, RGB, name)",
                )
            )
            pos += self.color_data_size

        changer_len = self.row_yarn_slot_count * height
        if pos + changer_len <= len(data):
            chunks.append(
                ChunkInfo(
                    kind="row_yarns",
                    label="Colour Changer Table",
                    offset=pos,
                    size=changer_len,
                    encrypted=False,
                    detail="{} rows x 6 yarn slots".format(height),
                )
            )
            pos += changer_len

        if pos + 32 <= len(data) and data[pos] != 0:
            chunks.append(
                ChunkInfo(
                    kind="font_name",
                    label="Font Name (FontNameVer7)",
                    offset=pos,
                    size=32,
                    encrypted=False,
                    detail="Font '{}'".format(_cstr(data[pos : pos + 32])),
                )
            )
            pos += 32

        if pos < len(data):
            chunks.append(
                ChunkInfo(
                    kind="trailing",
                    label="Trailing / Zero-Padded Notes Buffer",
                    offset=pos,
                    size=len(data) - pos,
                    encrypted=False,
                    detail="{} trailing byte(s)".format(len(data) - pos),
                )
            )

        return chunks

    def inspect_chunks(self, data):
        """Divide an .stp or .pat byte buffer into sections WITHOUT decryption."""
        data = bytes(data)
        if len(data) < 3:
            raise STPError("file is too short to inspect")
        magic = data[0:3]
        if magic in self.pat_magics:
            return self._inspect_pat_chunks(data)
        if magic != self.stp_magic:
            raise STPError(
                "not an .stp or .pat file (expected magic b'D7c', b'D4C', or b'D6C', got {!r})".format(
                    magic
                )
            )
        if len(data) < self.header_size:
            raise STPError("file is too short for an .stp header (need 248 bytes)")

        hdr = STPHeader(data)
        width, height = hdr.width, hdr.height
        if not (0 < width <= self.stp_max_x and 0 < height <= self.stp_max_y):
            raise STPError("unsupported pattern dimensions {}x{}".format(width, height))

        chunks = [
            ChunkInfo(
                kind="header",
                label="Header (tStitchPattern)",
                offset=0,
                size=self.header_size,
                encrypted=False,
                detail="Magic D7c, {}x{}, DK version {}, collection #{}".format(
                    width, height, hdr.version, hdr.pattern_collection_number
                ),
            )
        ]

        pos = self.header_size

        def walk_block_chain(chain_kind, chain_label):
            nonlocal pos
            prev_row = 0
            idx = 0
            while prev_row != height:
                _need(data, pos, 4, "{} block header".format(chain_label))
                end_row = getSignedWordAt(data, pos)
                size = getSignedWordAt(data, pos + 2)
                if end_row > height or end_row <= prev_row:
                    raise STPError(
                        "bad {} block end_row {} at {:#x}".format(chain_label, end_row, pos)
                    )
                if not (0 <= size <= self.xor_key_length):
                    raise STPError(
                        "bad {} block size {} at {:#x}".format(chain_label, size, pos)
                    )
                _need(data, pos + 4, size, "{} block payload".format(chain_label))
                chunks.append(
                    ChunkInfo(
                        kind=chain_kind,
                        label="{} Block #{}".format(chain_label, idx + 1),
                        offset=pos,
                        size=4 + size,
                        encrypted=True,
                        end_row=end_row,
                        detail="Rows {}..{} (4B plaintext hdr + {}B XOR RLE payload)".format(
                            prev_row + 1, end_row, size
                        ),
                    )
                )
                pos += 4 + size
                prev_row = end_row
                idx += 1

        walk_block_chain("color_block", "Color Pattern")
        walk_block_chain("stitch_block", "Stitch Pattern")

        _need(data, pos, self.color_data_size, "color palette")
        chunks.append(
            ChunkInfo(
                kind="color_palette",
                label="Color Palette (71 x tPaltItem)",
                offset=pos,
                size=self.color_data_size,
                encrypted=False,
                detail="71 slots x 25 bytes (flags, symbol, box pos, RGB, name)",
            )
        )
        pos += self.color_data_size

        _need(data, pos, self.stitch_data_size, "stitch palette")
        chunks.append(
            ChunkInfo(
                kind="stitch_palette",
                label="Stitch Palette (48 x 2B)",
                offset=pos,
                size=self.stitch_data_size,
                encrypted=False,
                detail="48 entries of (SPchar, SPflags)",
            )
        )
        pos += self.stitch_data_size

        changer_size = self.row_yarn_slot_count * height
        _need(data, pos, changer_size, "colour changer table")
        chunks.append(
            ChunkInfo(
                kind="row_yarns",
                label="Colour Changer Table",
                offset=pos,
                size=changer_size,
                encrypted=False,
                detail="{} rows x 6 yarn slots".format(height),
            )
        )
        pos += changer_size

        _need(data, pos, 2, "note count")
        note_count = getWordAt(data, pos)
        if note_count > self.max_note_lines:
            raise STPError("{} note lines (max {})".format(note_count, self.max_note_lines))
        notes_start = pos
        pos += 2
        for _ in range(note_count):
            _need(data, pos, 1, "note length")
            slen = data[pos]
            _need(data, pos, 1 + slen, "note string")
            pos += 1 + slen
        chunks.append(
            ChunkInfo(
                kind="notes",
                label="Note Lines",
                offset=notes_start,
                size=pos - notes_start,
                encrypted=False,
                detail="{} note line(s)".format(note_count),
            )
        )

        ncables = hdr.cable_count if hdr.stores_cables else 0
        if ncables < 0:
            raise STPError("negative cable count")
        cables_size = self.cable_record_size * ncables
        _need(data, pos, cables_size, "cable definitions")
        if ncables > 0 or hdr.stores_cables:
            chunks.append(
                ChunkInfo(
                    kind="cables",
                    label="Cable Definitions (tCable)",
                    offset=pos,
                    size=cables_size,
                    encrypted=False,
                    detail="{} record(s) x 590 bytes".format(ncables),
                )
            )
        pos += cables_size

        ndefs = hdr.stitch_def_count if hdr.stores_stitch_definitions else 0
        if ndefs < 0:
            raise STPError("negative stitch definition count")
        defs_size = self.stitch_record_size * ndefs
        _need(data, pos, defs_size, "stitch definitions")
        if ndefs > 0 or hdr.stores_stitch_definitions:
            chunks.append(
                ChunkInfo(
                    kind="stitch_definitions",
                    label="Stitch Definitions (tSymbDef)",
                    offset=pos,
                    size=defs_size,
                    encrypted=False,
                    detail="{} record(s) x 1270 bytes".format(ndefs),
                )
            )
        pos += defs_size

        if hdr.has_pubrec == ord(","):
            pub_start = pos
            _, pos = self._read_pubrec(data, pos)
            chunks.append(
                ChunkInfo(
                    kind="pubrec",
                    label="Publication Record (tPubRec)",
                    offset=pub_start,
                    size=pos - pub_start,
                    encrypted=False,
                    detail="Chart annotations & margins",
                )
            )

        if hdr.has_trace_image == ord("d") and pos + self.trace_record_size <= len(data):
            chunks.append(
                ChunkInfo(
                    kind="trace_image",
                    label="Trace Image (tOpdTrace)",
                    offset=pos,
                    size=self.trace_record_size,
                    encrypted=False,
                    detail="Background trace coordinates (Real48)",
                )
            )
            pos += self.trace_record_size

        if pos < len(data):
            chunks.append(
                ChunkInfo(
                    kind="trailing",
                    label="Trailing / Padding Bytes",
                    offset=pos,
                    size=len(data) - pos,
                    encrypted=False,
                    detail="{} trailing byte(s)".format(len(data) - pos),
                )
            )

        return chunks

    # ---- Keystream derivation -------------------------------------------

    def _apply_legacy_salt_fixups(self, header):
        """Normalize legacy 2-byte collection salt prefixes before key derivation."""
        h = bytearray(header)
        pair = bytes(h[0x39:0x3B])
        if pair == b"Su":
            h[0x3A] = ord("v")
        elif pair == b"Si":
            h[0x3A] = ord("h")
        elif pair == b"Jt":
            h[0x39] = ord("I")
            h[0x3A] = ord("u")
        return bytes(h)

    def derive_xor_key(
        self,
        header,
        length=None,
        concat_limits=KEY_CONCAT_LIMITS_DK9,
        legacy_fixups=False,
    ):
        """Derive the 21,000-byte XOR keystream from plaintext header fields.

        All seeds used by this cipher are stored unencrypted in the `.stp`
        header—there are no external or user-entered secret keys. Because XOR
        is its own inverse, the exact same keystream both decrypts `.stp`
        pattern blocks on read and re-encrypts them on write.

        Algorithm overview:
          1. Seed a signed 32-bit accumulator `key` and two integer salts from
             header fields `currentver` (0x20), `DesignerNum` (0x35),
             `PatternCollectionNumber` (0x39), `RandomNum` (0x3D), and
             `DesignerProtectionOptions` (0x3F).
          2. Concatenate `DesignerMessage` (0x60), `DesignersCustomerLicence`
             (0x41), `str(RandomNum)`, and `str(currentver)` using the progressive
             length caps in `concat_limits`, then mix each byte (`b >> 1`) into
             `key` using a 3-branch (`i % 3`) accumulation loop.
          3. Format decimal multiples `[3k, k, 4k, 2k, 5k, 6k, 8k, 7k]` into an
             ASCII byte table `ks` (max 120 bytes).
          4. Expand to `length` (default 21,000) bytes:
                 keystream[i - 1] = ((key trunc_mod i) & 0xFF) ^ ks[i % len(ks)]
        """
        if length is None:
            length = self.xor_key_length
        if len(header) < 0xB1:
            raise STPError("header too short to derive key")
        h = self._apply_legacy_salt_fixups(header) if legacy_fixups else bytes(header)

        # Stage 1a: Read plaintext header seeds and initialize 32-bit accumulator
        designer_num = getDWordAt(h, 0x35)
        collection = getSignedDWordAt(h, 0x39)
        random_num = getSignedWordAt(h, 0x3D)
        protection = getWordAt(h, 0x3F)
        currentver = h[0x20]

        key = _check_int32((designer_num >> 1) + (protection << 2))
        key = _check_int32(key + collection)
        key = _check_int32(key + random_num)
        key = _check_int32(key + currentver)

        salt1 = getDWordAt(h, 0x39) & 0xFFFF
        salt2 = min(1, designer_num & 0xFFF)

        # Stage 1b: Build bounded seed string and mix bytes into `key`
        licence = _pascal_bytes(h, 0x41)
        message = _pascal_bytes(h, 0x60)
        l1, l2, l3, l4, l5, l6 = concat_limits

        ks = message
        ks = _append_short(ks, licence, l1)
        ks = _append_short(ks, _int_to_str(random_num), l2)
        ks = _append_short(ks, _int_to_str(currentver), l3)
        ks = _append_short(ks, licence, l4)
        ks = _append_short(ks, _int_to_str(currentver), l5)
        ks = _append_short(ks, _int_to_str(random_num), l6)

        for i in range(1, len(ks) + 1):
            b = ks[i - 1] >> 1
            r = i % 3
            if r == 0:
                key = _check_int32(key + i * b + (salt2 + b) // 7)
            elif r == 1:
                key = _check_int32(key + (b // 5) * protection + i * salt2 + b * 6)
            else:
                key = _check_int32(key + i * salt1 + b * 4)

        # Stage 2: Build repeating ASCII digit table from multiples of `key`
        ks = _int_to_str(_check_int32(key * 3))
        for mult, max_len in (
            (1, 0x1E),
            (4, 0x2D),
            (2, 0x3C),
            (5, 0x4B),
            (6, 0x5A),
            (8, 0x69),
            (7, 0x78),
        ):
            ks = _append_short(ks, _int_to_str(_check_int32(key * mult)), max_len)

        # Stage 3: Expand to 21,000-byte XOR pad
        n = len(ks)
        out = bytearray(length)
        for i in range(1, length + 1):
            out[i - 1] = (_trunc_mod(key, i) & 0xFF) ^ ks[i % n]
        return bytes(out)

    # ---- Block chain decryption & RLE decode ------------------------------

    def _decrypt_block_chain(self, data, pos, height, key):
        """Read and XOR-decrypt a contiguous sequence of blocks up to `height` rows."""
        blocks = []
        prev = 0
        while prev != height:
            _need(data, pos, 4, "block header")
            block = STPBlock(data, pos, xorkey=key)
            if block.end_row > height or block.end_row <= prev:
                raise STPError(
                    "bad block row {} at {:#x}".format(block.end_row, pos)
                )
            blocks.append(block)
            pos += 4 + block.size
            prev = block.end_row
        return blocks, pos

    def _decode_rle(self, blocks, width, height):
        """Expand decrypted RLE blocks into `height` rows of `width` byte values.

        Byte < 0x7F encodes a single literal stitch/color value; byte >= 0x7F
        encodes a repeat count `(byte & 0x7F)` applied to the following byte.
        """
        rows = []
        start = 0
        for bi, block in enumerate(blocks):
            buf = block.data
            pos = 0
            for row in range(start, block.end_row):
                out = bytearray()
                while len(out) < width:
                    if pos >= len(buf):
                        raise STPError("row {} is truncated".format(row))
                    val = buf[pos]
                    pos += 1
                    count = 1
                    if val >= 0x7F:
                        count = val & 0x7F
                        if pos >= len(buf):
                            raise STPError("row {} is truncated".format(row))
                        val = buf[pos]
                        pos += 1
                    if count > 0:
                        out.extend(bytes((val,)) * count)
                if len(out) != width:
                    raise STPError("row {} overruns pattern width".format(row))
                rows.append(bytes(out))
            if pos != len(buf):
                self.warnings.append(
                    "block {} has {} unused bytes".format(bi, len(buf) - pos)
                )
            start = block.end_row
        if len(rows) != height:
            raise STPError(
                "pattern has {} rows, expected {}".format(len(rows), height)
            )
        return rows

    def _read_pubrec(self, data, pos):
        _need(data, pos, self.pubrec_header_size, "publication record")
        header = data[pos : pos + self.pubrec_header_size]
        pos += self.pubrec_header_size
        count = header[0x1D]
        if count > self.max_notations:
            raise STPError("{} notations (max {})".format(count, self.max_notations))
        encoding = "utf-8" if header[0x1C] else TEXT_ENCODING
        notations = []
        for _ in range(count):
            _need(data, pos, self.notation_header_size, "notation")
            raw = data[pos : pos + self.notation_header_size]
            pos += self.notation_header_size
            nlines = getSignedWordAt(raw, 0x5E) & 0xFF
            if nlines > self.max_notation_lines:
                raise STPError("notation with {} text lines".format(nlines))
            lengths = struct.unpack_from("<8h", raw, 0x88)
            lines = []
            for k in range(nlines):
                n = lengths[k]
                if not (0 <= n <= 0xFF):
                    raise STPError("bad notation line length {}".format(n))
                _need(data, pos, n, "notation text")
                lines.append(data[pos : pos + n].decode(encoding, "replace"))
                pos += n
            notations.append(Notation(raw, lines))
        return PubRec(header, notations), pos

    # ---- Public parsing API ---------------------------------------------

    def _parse_pat_bytes(self, data, filename):
        """Parse a legacy DesignaKnit .pat (D4C / D6C) byte buffer."""
        self.chunks = self._inspect_pat_chunks(data)
        self.header = hdr = PATHeader(data)
        self.width, self.height = hdr.width, hdr.height

        self.offsets["color_pattern"] = self.pat_header_size
        self.color_pattern, pos = self._decode_pat_rle(
            data, self.pat_header_size, self.width, self.height
        )
        # .pat files carry no stitch pattern; default cells to Knit (1) so
        # visualizers, JIS charts, and JSON exports work uniformly.
        self.stitch_pattern = [bytes([1]) * self.width for _ in range(self.height)]
        self.stitch_list = [
            DAKStitch(i, 0x20 if i == 0 else 0, 0x0F if i == 0 else 0)
            for i in range(self.max_stitches)
        ]
        self.stitches = {1: self.stitch_list[0]}

        pos = self._skip_pat_post_rle(data, pos)
        self.color_list = []
        self.colors = {}
        if pos + self.color_data_size <= len(data):
            self.offsets["colors"] = pos
            for i in range(self.max_colors):
                entry = data[pos + self.color_size * i : pos + self.color_size * (i + 1)]
                col = DAKColor(binary=entry, index=i)
                self.color_list.append(col)
                if col.defined:
                    self.colors[i] = col
            pos += self.color_data_size

        # Fall back to the DOS 128-entry ASCII map + 16x3 EGA BGR table if no
        # tPaltItem block is present or populated.
        if not self.colors:
            self.color_list = [
                DAKColor(code=0, n=0, symbol=0, name="", r=0, g=0, b=0, index=i)
                for i in range(self.max_colors)
            ]
            seq = 0
            for i in range(0x80):
                a = data[0x03 + i]
                if a != 0xFF:
                    seq += 1
                    k = a & 0x0F
                    r, g, b = data[0x107 + 3 * k], data[0x106 + 3 * k], data[0x105 + 3 * k]
                    flags = 0x50 if (hdr.main_colour == i) else 0x10
                    col = DAKColor(
                        code=flags,
                        n=seq,
                        symbol=i,
                        name="DOS EGA #{}".format(k),
                        r=r,
                        g=g,
                        b=b,
                        index=i,
                    )
                    self.colors[i] = col
                    if i < self.max_colors:
                        self.color_list[i] = col
            for idx in self.used_colors():
                if idx not in self.colors and idx < 16:
                    r, g, b = data[0x107 + 3 * idx], data[0x106 + 3 * idx], data[0x105 + 3 * idx]
                    col = DAKColor(
                        code=0x10, n=idx + 1, symbol=idx, name="EGA #{}".format(idx),
                        r=r, g=g, b=b, index=idx,
                    )
                    self.colors[idx] = col
                    self.color_list[idx] = col

        changer_len = self.row_yarn_slot_count * self.height
        if pos + changer_len <= len(data):
            self.offsets["row_yarns"] = pos
            self.row_yarns = [
                data[pos + self.row_yarn_slot_count * r : pos + self.row_yarn_slot_count * (r + 1)]
                for r in range(self.height)
            ]
            pos += changer_len

        if pos + 32 <= len(data) and data[pos] != 0:
            hdr.font_name = _cstr(data[pos : pos + 32])
            pos += 32

        self.offsets["end"] = pos
        self.trailing_bytes = data[pos:]
        self.output_data = bytes(data)
        return self

    def parse_bytes(
        self,
        data,
        filename="<bytes>",
        concat_limits=KEY_CONCAT_LIMITS_DK9,
        legacy_fixups=False,
    ):
        """Parse raw .stp or .pat bytes and populate all fields on this converter."""
        self.reset()
        self.filename = filename
        data = bytes(data)
        self.raw_bytes = data

        if len(data) >= 3 and data[0:3] in self.pat_magics:
            return self._parse_pat_bytes(data, filename)

        self.chunks = self.inspect_chunks(data)
        self.header = hdr = STPHeader(data)
        self.width, self.height = hdr.width, hdr.height

        if (hdr.stitchmem, hdr.rowmem) != (self.width, self.height):
            self.warnings.append(
                "stitchmem/rowmem ({}x{}) differ from pattern size ({}x{})".format(
                    hdr.stitchmem, hdr.rowmem, self.width, self.height
                )
            )

        key = self.derive_xor_key(
            data, concat_limits=concat_limits, legacy_fixups=legacy_fixups
        )

        pos = self.header_size
        self.offsets["color_pattern"] = pos
        self.color_blocks, pos = self._decrypt_block_chain(data, pos, self.height, key)

        self.offsets["stitch_pattern"] = pos
        self.stitch_blocks, pos = self._decrypt_block_chain(data, pos, self.height, key)

        self.color_pattern = self._decode_rle(
            self.color_blocks, self.width, self.height
        )
        self.stitch_pattern = self._decode_rle(
            self.stitch_blocks, self.width, self.height
        )

        # Color palette (71 x 25 bytes)
        self.offsets["colors"] = pos
        _need(data, pos, self.color_data_size, "color palette")
        self.color_list = []
        self.colors = {}
        for i in range(self.max_colors):
            entry = data[pos + self.color_size * i : pos + self.color_size * (i + 1)]
            col = DAKColor(binary=entry, index=i)
            self.color_list.append(col)
            if col.defined:
                self.colors[i] = col
        pos += self.color_data_size

        # Stitch palette (48 x 2 bytes)
        self.offsets["stitch_types"] = pos
        _need(data, pos, self.stitch_data_size, "stitch palette")
        raw_stitches = data[pos : pos + self.stitch_data_size]
        pos += self.stitch_data_size

        # Colour changer table (height x 6 bytes)
        self.offsets["row_yarns"] = pos
        changer_len = self.row_yarn_slot_count * self.height
        _need(data, pos, changer_len, "colour changer table")
        self.row_yarns = [
            data[
                pos + self.row_yarn_slot_count * r : pos + self.row_yarn_slot_count * (r + 1)
            ]
            for r in range(self.height)
        ]
        pos += changer_len

        # Note lines
        self.offsets["notes"] = pos
        _need(data, pos, 2, "note count")
        count = getWordAt(data, pos)
        pos += 2
        if count > self.max_note_lines:
            raise STPError("{} note lines (max {})".format(count, self.max_note_lines))
        for _ in range(count):
            _need(data, pos, 1, "note line")
            slen = data[pos]
            _need(data, pos, 1 + slen, "note line")
            self.notes.append(getStringAt(data, pos, 81))
            pos += 1 + slen

        # Cables (version >= 7)
        self.offsets["cables"] = pos
        ncables = hdr.cable_count if hdr.stores_cables else 0
        if ncables < 0:
            raise STPError("negative cable count")
        _need(data, pos, self.cable_record_size * ncables, "cable definitions")
        self.cables = [
            CableDefinition(
                data[
                    pos + self.cable_record_size * i : pos + self.cable_record_size * (i + 1)
                ]
            )
            for i in range(ncables)
        ]
        pos += self.cable_record_size * ncables
        if self.cables and hdr.version < 17:
            self.warnings.append(
                "DesignaKnit ignores cable records of files saved before version 17"
            )

        # Stitch definitions (version >= 16)
        self.offsets["stitch_definitions"] = pos
        ndefs = hdr.stitch_def_count if hdr.stores_stitch_definitions else 0
        if ndefs < 0:
            raise STPError("negative stitch definition count")
        _need(data, pos, self.stitch_record_size * ndefs, "stitch definitions")
        self.stitch_definitions = [
            StitchDefinition(
                data[
                    pos + self.stitch_record_size * i : pos + self.stitch_record_size * (i + 1)
                ]
            )
            for i in range(ndefs)
        ]
        pos += self.stitch_record_size * ndefs

        # Associate stitch palette entries with any matching tSymbDef
        self.stitch_list = []
        self.stitches = {}
        for i in range(self.max_stitches):
            sym = raw_stitches[2 * i]
            flags = raw_stitches[2 * i + 1]
            sdef = self.stitch_definition(sym) if sym else None
            st = DAKStitch(i, sym, flags, stitch_def=sdef)
            self.stitch_list.append(st)
            if st.defined:
                self.stitches[i + 1] = st

        # Publication record
        if hdr.has_pubrec == ord(","):
            self.offsets["pubrec"] = pos
            self.pubrec, pos = self._read_pubrec(data, pos)

        # Trace image record
        if hdr.has_trace_image == ord("d") and pos + self.trace_record_size <= len(data):
            self.offsets["trace_image"] = pos
            self.trace_image = TraceImage(data[pos : pos + self.trace_record_size])
            pos += self.trace_record_size

        self.offsets["end"] = pos
        self.trailing_bytes = data[pos:]
        if self.trailing_bytes:
            self.warnings.append(
                "{} unparsed trailing bytes at EOF".format(len(self.trailing_bytes))
            )

        deob = bytearray(data[0 : self.header_size])
        for blk in self.color_blocks:
            deob += blk.raw()
        for blk in self.stitch_blocks:
            deob += blk.raw()
        deob += data[self.offsets["colors"] :]
        self.output_data = bytes(deob)
        return self

    def deobfuscate(self, filename, **kwargs):
        with open(filename, "rb") as f:
            return self.parse_bytes(f.read(), filename=filename, **kwargs)

    def stp2dat(self, filename, **kwargs):
        self.deobfuscate(filename, **kwargs)
        return self.output_data

    def obfuscate_bytes(self, deobfuscated_data, **kwargs):
        """Re-encrypt an unencrypted .stp buffer produced by deobfuscate()."""
        data = bytes(deobfuscated_data)
        if len(data) < self.header_size or data[0:3] != self.stp_magic:
            raise STPError("invalid deobfuscated .stp header")
        hdr = STPHeader(data)
        key = self.derive_xor_key(data, **kwargs)
        pos = self.header_size
        color_blocks, pos = self._decrypt_block_chain(data, pos, hdr.height, key)
        stitch_blocks, pos = self._decrypt_block_chain(data, pos, hdr.height, key)
        out = bytearray(data[: self.header_size])
        for blk in color_blocks:
            out += blk.raw()
        for blk in stitch_blocks:
            out += blk.raw()
        out += data[pos:]
        return bytes(out)

    # ---- Derived query helpers ------------------------------------------

    def used_colors(self):
        seen = set()
        for row in self.color_pattern:
            seen.update(row)
        return sorted(seen)

    def color_of(self, index):
        if index in self.colors:
            return self.colors[index]
        if 0 <= index < len(self.color_list):
            return self.color_list[index]
        return DAKColor(code=0, n=0, symbol=0, name="Out of range", r=128, g=128, b=128, index=index)

    def cable_by_id(self, cable_id):
        for cable in self.cables:
            if cable.id == cable_id:
                return cable
        return None

    def stitch_definition(self, symbol):
        for d in self.stitch_definitions:
            if d.symbol == symbol:
                return d
        return None

    def row_yarn_slots(self, row):
        out = []
        for b in self.row_yarns[row]:
            if b:
                out.append((b & 0x7F, not (b & 0x80)))
        return out

    def stitch_cells(self):
        """Resolve stitch_pattern rows into Cell objects (bottom row 0 first).

        Cable encoding in `stitch_pattern`:
          - A cable covering `w` stitches occupies `w` consecutive cells (may
            wrap past the end of a repeat row via modulo `width`).
          - Cell 0 holds `cseq & 0x3F` (bit 6 / `0x40` clear).
          - Cell 1 holds `0x40 | (cseq >> 6)` (bit 6 set, bits 0..5 = high ID).
          - Cells 2..w-1 hold `0x40`.
          - Non-cable cells store 1-based indices into `stitch_list`.
        """
        grid = []
        for r, row in enumerate(self.stitch_pattern):
            w = len(row)
            cells = [None] * w
            for i in range(w):
                v = row[i]
                nxt = row[(i + 1) % w]
                if (v & self.cable_flag) or not (nxt & self.cable_flag):
                    continue
                cid = v | ((nxt & 0x3F) << 6)
                cable = self.cable_by_id(cid)
                if cable is None:
                    raise STPError("row {} col {}: unknown cable id {}".format(r, i, cid))
                for k in range(cable.width):
                    j = (i + k) % w
                    if k and not (row[j] & self.cable_flag):
                        raise STPError(
                            "row {} col {}: cable {} is cut short".format(r, j, cid)
                        )
                    cells[j] = Cell(cable=cable, cable_offset=k)
            for i in range(w):
                if cells[i] is not None:
                    continue
                v = row[i]
                if v & self.cable_flag:
                    raise STPError("row {} col {}: stray cable cell".format(r, i))
                if not (1 <= v <= len(self.stitch_list)):
                    raise STPError("row {} col {}: bad stitch value {}".format(r, i, v))
                cells[i] = Cell(stitch=self.stitch_list[v - 1])
            grid.append(cells)
        return grid

    # ---- Standalone Indexed-Color PNG Export ----------------------------

    @staticmethod
    def _png_chunk(tag, payload):
        body = tag + payload
        crc = zlib.crc32(body) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + body + struct.pack(">I", crc)

    def to_indexed_png(self, palette_mode="compact", top_down=True):
        """Encode `color_pattern` as an 8-bit indexed PNG (`color_type=3`).

        Args:
            palette_mode:
                `"compact"` (aliases: `"minimal"`, `"reduced"`) — includes only
                the colors actually used in `color_pattern`, remapped to
                indices `0..K-1`.
                `"full71"` (aliases: `"original"`, `"full"`) — writes all 71
                palette slots (`0..70`) into the PNG PLTE chunk so pixel bytes
                preserve the exact `.stp` palette indices.
            top_down:
                If `True` (default), row `height - 1` (top knitted row) is
                written as PNG scanline 0. Set `False` for bottom-up row order.
        """
        if not self.color_pattern or self.width <= 0 or self.height <= 0:
            raise STPError("no parsed pattern available to export")

        mode = str(palette_mode).lower()
        if mode in ("compact", "minimal", "reduced"):
            used = self.used_colors()
            index_map = {col_idx: pi for pi, col_idx in enumerate(used)}
            palette_rgb = [self.color_of(col_idx).rgb_tuple for col_idx in used]
        elif mode in ("full71", "original", "full"):
            max_slot = max(
                [self.max_colors] + [idx + 1 for idx in self.colors.keys() if idx < 256]
            )
            index_map = {i: i for i in range(max_slot)}
            palette_rgb = [self.color_of(i).rgb_tuple for i in range(max_slot)]
        else:
            raise ValueError(
                "palette_mode must be 'compact'/'minimal' or 'full71'/'original'"
            )

        plte = bytearray()
        for r, g, b in palette_rgb:
            plte.extend((r & 0xFF, g & 0xFF, b & 0xFF))

        rows = self.color_pattern[::-1] if top_down else self.color_pattern
        raw_scanlines = bytearray()
        for row in rows:
            raw_scanlines.append(0)
            for val in row:
                raw_scanlines.append(index_map.get(val, 0))

        ihdr = struct.pack(">IIBBBBB", self.width, self.height, 8, 3, 0, 0, 0)
        idat = zlib.compress(bytes(raw_scanlines), 9)
        return (
            b"\x89PNG\r\n\x1a\n"
            + self._png_chunk(b"IHDR", ihdr)
            + self._png_chunk(b"PLTE", bytes(plte))
            + self._png_chunk(b"IDAT", idat)
            + self._png_chunk(b"IEND", b"")
        )

    def save_indexed_png(self, output_path, palette_mode="compact", top_down=True):
        """Save `color_pattern` to `output_path` as an 8-bit indexed PNG.

        Args:
            output_path: Destination `.png` file path.
            palette_mode: `"compact"`/`"minimal"` (minimally reduced palette) or
                `"full71"`/`"original"` (original 71-entry `.stp` palette indices).
            top_down: Emit top knitted row first when `True` (default).

        Returns:
            Number of bytes written.
        """
        png_bytes = self.to_indexed_png(palette_mode=palette_mode, top_down=top_down)
        with open(output_path, "wb") as f:
            f.write(png_bytes)
        return len(png_bytes)


# ---------------------------------------------------------------------------
# Module-level convenience functions + synthetic encrypted .stp generator
# ---------------------------------------------------------------------------

def inspect_stp_chunks(data):
    return DAKPatternConverter().inspect_chunks(data)


def parse_stp(data, filename="<bytes>", **kwargs):
    return DAKPatternConverter().parse_bytes(data, filename=filename, **kwargs)


def read_stp(path, **kwargs):
    with open(path, "rb") as f:
        return parse_stp(f.read(), filename=path, **kwargs)


def build_synthetic_stp(width=24, height=24):
    """Build a valid, XOR-encrypted DesignaKnit 9 .stp file for verification."""
    conv = DAKPatternConverter()
    hdr = bytearray(conv.header_size)
    hdr[0:3] = conv.stp_magic
    putWordAt(hdr, 0x03, width)
    putWordAt(hdr, 0x05, height)
    putWordAt(hdr, 0x07, width)
    putWordAt(hdr, 0x09, height)
    putWordAt(hdr, 0x0B, 1)
    putWordAt(hdr, 0x0D, 1)
    putWordAt(hdr, 0x1B, 1)   # 1 cable record
    putWordAt(hdr, 0x1D, 1)   # 1 stitch definition record
    hdr[0x1F] = 32            # PatMainColour = slot 32 (' ')
    hdr[0x20] = ord("F")      # currentver
    struct.pack_into("<i", hdr, 0x35, 10000000)  # DesignerNum
    struct.pack_into("<i", hdr, 0x39, 123)       # PatternCollectionNumber
    struct.pack_into("<h", hdr, 0x3D, 4821)      # RandomNum
    struct.pack_into("<H", hdr, 0x3F, 0)         # DesignerProtectionOptions
    hdr[0x41] = 0
    hdr[0x60] = 0
    hdr[0xB1:0xB6] = b"Arial"
    hdr[0xD8] = 0x12          # DK9 version 18
    hdr[0xD9:0xE9] = struct.pack("<ffff", 9999.0, 9999.0, 9999.0, 9999.0)
    hdr[0xED] = 1             # HasColourPattern

    key = conv.derive_xor_key(hdr)

    # Build a crisp Fair Isle + cable motif
    color_rows = []
    stitch_rows = []
    for r in range(height):
        crow = bytearray()
        srow = bytearray()
        for c in range(width):
            dx = abs(c - width // 2)
            dy = abs(r - height // 2)
            if (dx + dy) % 6 == 0:
                crow.append(35)  # cobalt yarn
            elif (dx + dy) % 6 == 3:
                crow.append(39)  # terracotta yarn
            elif r in (0, height - 1) or c in (0, width - 1):
                crow.append(33)  # slate border yarn
            else:
                crow.append(32)  # cream background

            if r in (8, 16) and 10 <= c < 14:
                if c == 10:
                    srow.append(1)          # cseq = 1 (low 6 bits)
                elif c == 11:
                    srow.append(0x40)       # continuation + high bits (0)
                else:
                    srow.append(0x40)       # continuation
            elif (r + c) % 7 == 0:
                srow.append(2)              # Purl
            elif (r % 4 == 2) and (c % 5 == 0):
                srow.append(5)              # Tuck '+'
            else:
                srow.append(1)              # Knit
        color_rows.append(bytes(crow))
        stitch_rows.append(bytes(srow))

    def pack_encrypted_chain(rows):
        payload = bytearray()
        for idx, row in enumerate(rows):
            enc_row = rle(row)
            xored = bytes(b ^ k for b, k in zip(enc_row, key))
            payload.extend(struct.pack("<hh", idx + 1, len(xored)))
            payload.extend(xored)
        return bytes(payload)

    color_chain = pack_encrypted_chain(color_rows)
    stitch_chain = pack_encrypted_chain(stitch_rows)

    palette = bytearray(conv.color_data_size)
    defined_colors = {
        32: (ord(" "), 1, (244, 241, 234), "Natural Cream"),
        33: (ord("1"), 2, (30, 41, 59), "Deep Slate"),
        35: (ord("2"), 3, (37, 99, 235), "Cobalt Blue"),
        39: (ord("3"), 4, (194, 65, 12), "Rust Terracotta"),
    }
    for slot, (sym, box_pos, rgb, cname) in defined_colors.items():
        off = slot * conv.color_size
        palette[off] = 0x50 if slot == 32 else 0x10
        palette[off + 1] = sym
        palette[off + 3] = box_pos
        palette[off + 6 : off + 9] = bytes(rgb)
        name_b = cname.encode(TEXT_ENCODING)[:15]
        palette[off + 9] = len(name_b)
        palette[off + 10 : off + 10 + len(name_b)] = name_b

    stitches = bytearray(conv.stitch_data_size)
    stitch_entries = {
        0: (0x20, 0x0F),  # Knit
        1: (0x2E, 0x01),  # Purl
        2: (0x32, 0x05),  # Tuck 2
        3: (0x34, 0x05),  # Tuck 4
        4: (0x2B, 0x05),  # Tuck '+'
        5: (0x3D, 0x05),  # Slip '='
        6: (0x83, 0x04),  # Yarn Over
        7: (0x84, 0x04),  # K2tog
    }
    for idx, (sp_char, sp_flags) in stitch_entries.items():
        stitches[2 * idx] = sp_char
        stitches[2 * idx + 1] = sp_flags

    row_yarns = bytearray(conv.row_yarn_slot_count * height)
    for r in range(height):
        row_yarns[r * 6] = 32
        row_yarns[r * 6 + 1] = 35 if (r % 2 == 0) else (35 | 0x80)

    note_lines = [
        b"Synthetic DesignaKnit 9 Verification Sample",
        b"Includes Fair Isle motif, tuck stitches, and 2/2 right cable",
    ]
    notes_buf = bytearray(struct.pack("<H", len(note_lines)))
    for line in note_lines:
        notes_buf.append(len(line))
        notes_buf.extend(line)

    cable = bytearray(conv.cable_record_size)
    cable[0] = 4   # width
    cable[1] = 2   # front
    cable[2] = 2   # back
    cable[3] = 1   # crosses right
    for off, txt in (
        (0x06, b"C422KKR"),
        (0x0F, b"[DK9]"),
        (0x1A, b"2/2 Right Cross Cable"),
        (0x48, b"C4F"),
        (0x58, b"Slip 2 sts to cable needle, hold in back, K2, K2 from cable needle."),
    ):
        cable[off] = len(txt)
        cable[off + 1 : off + 1 + len(txt)] = txt
    struct.pack_into("<hh", cable, 0x44, 12, 1)

    symdef = bytearray(conv.stitch_record_size)
    symdef[0] = 0x2B
    abbr = b"Tuck"
    instr = b"Tuck stitch in main bed"
    for i in range(5):
        aoff = 0x01 + 21 * i
        symdef[aoff] = len(abbr)
        symdef[aoff + 1 : aoff + 1 + len(abbr)] = abbr
        ioff = 0x6A + 225 * i
        symdef[ioff] = len(instr)
        symdef[ioff + 1 : ioff + 1 + len(instr)] = instr

    return (
        bytes(hdr)
        + color_chain
        + stitch_chain
        + bytes(palette)
        + bytes(stitches)
        + bytes(row_yarns)
        + bytes(notes_buf)
        + bytes(cable)
        + bytes(symdef)
    )
