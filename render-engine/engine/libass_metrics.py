"""Font metrics as libass actually renders them.

libass (like VSFilter) treats the ASS font size as the height
usWinAscent + usWinDescent from the OS/2 table, NOT as the em. A font is
therefore drawn with an em of ``size × unitsPerEm / (winAscent + winDescent)``
pixels — e.g. ÷1.23 for Libre Caslon Text, ÷1.30 for Bebas Neue, ÷1.41 for
Playfair Display. PIL takes the size as the em.

layout.py measures at the PIL scale: it is historical and kept as is so that
line breaks of existing presets do not move. This module is for calculations
that must match the real render (the block background box).

With ``\\an8\\pos(x, y)``, libass places the top of the line box at ``y`` and
the baseline at ``y + ascent``, where ``ascent`` is the largest line ascender
among the fonts of the line (winAscent scaled to the same size).
"""
from __future__ import annotations

import logging
import struct
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import ImageFont

from .fonts import resolve_font_path

logger = logging.getLogger(__name__)

# Measure at a large size then scale linearly: libass does not hint glyphs, so
# a large measurement scaled down follows its proportions better than
# a measurement at small size (rounded per glyph).
_MEASURE_PX = 1000

# Reference glyphs for the vertical extent of a line: tallest ascenders and
# lowest descenders. Using the font rather than the text keeps the box
# the same height from one block to the next (with or without descenders).
_INK_REFERENCE = "Hdbfhklgjpqy"
# All caps: cap height to baseline. Accents on capitals (É, À) and the tails
# of Q/J go into the margin, so the box stays centred on the caps.
_INK_REFERENCE_UPPER = "H"

# Fallback when the font cannot be read (missing file, unknown table).
_FALLBACK_HEIGHT_PER_EM = 1.25
_FALLBACK_ASCENT_SHARE = 0.8


def _sfnt_tables(data: bytes) -> dict[bytes, int]:
    """Table tag → offset of an sfnt file (TrueType / OpenType)."""
    base = 0
    if data[:4] == b"ttcf":  # collection: first font, as PIL does by default
        base = struct.unpack(">I", data[12:16])[0]
    num_tables = struct.unpack(">H", data[base + 4:base + 6])[0]
    tables: dict[bytes, int] = {}
    for i in range(num_tables):
        rec = base + 12 + 16 * i
        tag, _checksum, offset, _length = struct.unpack(">4sIII", data[rec:rec + 16])
        tables[tag] = offset
    return tables


def _cmap_format4(data: bytes, sub: int, out: set[int]) -> None:
    seg_x2 = struct.unpack(">H", data[sub + 6:sub + 8])[0]
    ends = sub + 14
    starts = ends + seg_x2 + 2  # + reservedPad
    deltas = starts + seg_x2
    range_offsets = deltas + seg_x2
    for i in range(seg_x2 // 2):
        end = struct.unpack(">H", data[ends + 2 * i:ends + 2 * i + 2])[0]
        start = struct.unpack(">H", data[starts + 2 * i:starts + 2 * i + 2])[0]
        delta = struct.unpack(">H", data[deltas + 2 * i:deltas + 2 * i + 2])[0]
        ro_pos = range_offsets + 2 * i
        ro = struct.unpack(">H", data[ro_pos:ro_pos + 2])[0]
        for code in range(start, min(end, 0xFFFE) + 1):
            if ro == 0:
                glyph = (code + delta) & 0xFFFF
            else:
                at = ro_pos + ro + 2 * (code - start)
                glyph = struct.unpack(">H", data[at:at + 2])[0]
                if glyph:
                    glyph = (glyph + delta) & 0xFFFF
            if glyph:
                out.add(code)


def _cmap_format12(data: bytes, sub: int, out: set[int]) -> None:
    n_groups = struct.unpack(">I", data[sub + 12:sub + 16])[0]
    for g in range(n_groups):
        rec = sub + 16 + 12 * g
        start, end, start_glyph = struct.unpack(">III", data[rec:rec + 12])
        # Glyph 0 is .notdef: a group starting on it does not cover its first code.
        out.update(range(start + (1 if start_glyph == 0 else 0), end + 1))


@lru_cache(maxsize=64)
def font_codepoints(font_path: str) -> frozenset[int] | None:
    """Unicode code points the font has a glyph for (cmap formats 4 and 12, the
    Unicode subtables). ``None`` if the file cannot be read: callers then make
    no assumption about the font's coverage."""
    try:
        data = Path(font_path).read_bytes()
        cmap = _sfnt_tables(data)[b"cmap"]
        num = struct.unpack(">H", data[cmap + 2:cmap + 4])[0]
        out: set[int] = set()
        parsed = False
        for i in range(num):
            rec = cmap + 4 + 8 * i
            platform, encoding, offset = struct.unpack(">HHI", data[rec:rec + 8])
            if not (platform == 0 or (platform == 3 and encoding in (1, 10))):
                continue
            sub = cmap + offset
            fmt = struct.unpack(">H", data[sub:sub + 2])[0]
            if fmt == 4:
                _cmap_format4(data, sub, out)
                parsed = True
            elif fmt == 12:
                _cmap_format12(data, sub, out)
                parsed = True
        return frozenset(out) if parsed else None
    except (OSError, KeyError, struct.error, IndexError) as exc:
        logger.warning("[libass_metrics] unreadable cmap %s: %s", font_path, exc)
    return None


@lru_cache(maxsize=128)
def font_vertical_metrics(font_path: str) -> tuple[int, int, int] | None:
    """(unitsPerEm, ascent, descent) in font units, by libass's rule
    (``set_font_metrics``): OS/2 usWinAscent/usWinDescent when their sum is
    non-zero, otherwise hhea. ``None`` if the file cannot be read."""
    try:
        data = Path(font_path).read_bytes()
        tables = _sfnt_tables(data)

        head = tables[b"head"]
        upm = struct.unpack(">H", data[head + 18:head + 20])[0]
        if upm <= 0:
            return None

        os2 = tables.get(b"OS/2")
        if os2 is not None:
            # Read as signed shorts, like libass ((short) cast).
            win_ascent, win_descent = struct.unpack(">hh", data[os2 + 74:os2 + 78])
            if win_ascent + win_descent != 0:
                return upm, win_ascent, win_descent

        hhea = tables.get(b"hhea")
        if hhea is not None:
            ascender, descender = struct.unpack(">hh", data[hhea + 4:hhea + 8])
            if ascender - descender != 0:
                return upm, ascender, -descender
    except (OSError, KeyError, struct.error, IndexError) as exc:
        logger.warning("[libass_metrics] unreadable font metrics %s: %s", font_path, exc)
    return None


def libass_ascent(font_name: str, ass_size: float, fonts_dir: str | Path | None) -> float:
    """libass line ascender of ``font_name`` at ASS size ``ass_size``: with
    ``\\an8\\pos(x, y)`` the baseline of a line set in this font is at
    ``y + libass_ascent``. Always <= ``ass_size``, whatever the font, since
    libass scales a face so that ascent + descent = size.

    Typical share of the size when the font file is unknown (no fonts_dir, or
    a font libass will take from the system)."""
    font_path = resolve_font_path(font_name, fonts_dir) if fonts_dir is not None else None
    metrics = font_vertical_metrics(str(font_path)) if font_path is not None else None
    if metrics is None:
        return ass_size * _FALLBACK_ASCENT_SHARE
    _upm, ascent_units, descent_units = metrics
    return ass_size * ascent_units / (ascent_units + descent_units)


@lru_cache(maxsize=32)
def _measure_font(font_path: str):
    return ImageFont.truetype(font_path, size=_MEASURE_PX)


@dataclass(frozen=True)
class LibassFace:
    """One ASS style (font + size + spacing) measured at libass's scale.
    All values are in video pixels (PlayRes = video resolution)."""

    font: object          # PIL font loaded at _MEASURE_PX
    scale: float          # video px per measured px
    ascent: float         # libass line ascender: baseline = pos_y + ascent
    spacing: float        # ASS letter spacing (px added after each glyph)
    text_transform: str   # 'none' | 'upper' | 'lower' | 'title'

    def advance(self, text: str) -> float:
        """Advance width of ``text`` — what libass centres with \\an8."""
        if not text:
            return 0.0
        return self.font.getlength(text) * self.scale + self.spacing * len(text)

    def ink_extent(self) -> tuple[float, float]:
        """(top, bottom) of the reference ink relative to the baseline
        (top < 0 above the baseline, bottom > 0 below)."""
        reference = _INK_REFERENCE_UPPER if self.text_transform == "upper" else _INK_REFERENCE
        try:
            _, top, _, bottom = self.font.getbbox(reference, anchor="ls")
        except (TypeError, ValueError):
            # Non-TrueType fallback font (no anchor support): rough estimate.
            em = self.scale * _MEASURE_PX
            return -0.75 * em, 0.25 * em
        return top * self.scale, bottom * self.scale

    def body_height(self) -> float:
        """Height above the baseline of the body of the letters, in video px:
        the x-height, at most 3/4 of the cap height — in all caps (a caps-only
        font, or text_transform 'upper') the « x » is as tall as the « H ».
        Used to sit the brush stroke on the lower part of a word."""
        try:
            cap = -self.font.getbbox(_INK_REFERENCE_UPPER, anchor="ls")[1]
            x_height = cap if self.text_transform == "upper" else -self.font.getbbox("x", anchor="ls")[1]
        except (TypeError, ValueError):
            return 0.5 * self.scale * _MEASURE_PX
        return max(0.0, min(x_height, 0.75 * cap)) * self.scale


def load_libass_face(
    font_name: str,
    ass_size: int,
    fonts_dir: str | Path,
    spacing: float = 0.0,
    text_transform: str = "none",
) -> LibassFace:
    """Measure ``font_name`` at ASS size ``ass_size`` as libass will draw it."""
    font_path = resolve_font_path(font_name, fonts_dir)
    metrics = font_vertical_metrics(str(font_path)) if font_path is not None else None

    if font_path is not None:
        font = _measure_font(str(font_path))
    else:
        # libass will fall back to a font we do not know: approximate measurement.
        logger.warning("[libass_metrics] font not found for measurement: %s", font_name)
        try:
            font = ImageFont.load_default(size=_MEASURE_PX)
        except TypeError:  # Pillow < 10.1
            font = ImageFont.load_default()

    if metrics is not None:
        upm, ascent_units, descent_units = metrics
        height_units = ascent_units + descent_units
        em_px = ass_size * upm / height_units
        ascent_px = ass_size * ascent_units / height_units
    else:
        em_px = ass_size / _FALLBACK_HEIGHT_PER_EM
        ascent_px = ass_size * _FALLBACK_ASCENT_SHARE

    return LibassFace(
        font=font,
        scale=em_px / _MEASURE_PX,
        ascent=ascent_px,
        spacing=spacing,
        text_transform=text_transform,
    )
