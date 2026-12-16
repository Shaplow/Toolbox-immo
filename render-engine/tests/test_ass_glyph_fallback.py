"""Caractères absents d'une police de highlight (engine.ass_writer.GlyphFallback).

« m² » surligné dans une police sans « ² » : libass prenait le 2 dans une police
système à la taille du highlight (énorme). Il doit sortir dans la police et à la
taille de la base. Pure génération .ass, polices de render-engine/fonts.

Run with: python3 -m pytest tests/test_ass_glyph_fallback.py -v
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from engine.ass_writer import write_ass_file
from engine.fonts import resolve_font_path
from engine.layout import build_layout
from engine.libass_metrics import font_codepoints
from engine.models import (
    AnimationConfig,
    HighlightConfig,
    LayoutConfig,
    RenderConfig,
    StyleConfig,
    WordTimestamp,
)
from engine.probe import VideoInfo

FONTS_DIR = Path(__file__).resolve().parent.parent / "fonts"
VIDEO = VideoInfo(width=1080, height=1920, duration=10.0)
BASE_SIZE = int(1920 * 0.03)
HL_SIZE = int(1920 * 0.05)
ENTER = rf"\fnPlayfair Display\fs{BASE_SIZE}\b0\i0"


def _words(text: str, highlighted: str) -> list[WordTimestamp]:
    tokens = text.split()
    return [
        WordTimestamp(word=w, start=i * 0.5, end=(i + 1) * 0.5, caption_index=1, highlight=(w == highlighted))
        for i, w in enumerate(tokens)
    ]


def _config(preset: str = "none", hl_font: str = "Kugile") -> RenderConfig:
    return RenderConfig(
        layout=LayoutConfig(anchor="center", max_lines=2, max_width_ratio=1.0),
        base_style=StyleConfig(font="Playfair Display", size_ratio=0.03),
        highlight_style=StyleConfig(font=hl_font, size_ratio=0.05),
        highlight=HighlightConfig(keywords=[]),
        animation=AnimationConfig(preset=preset),
    )


def _dialogues(config: RenderConfig, text: str = "on gagne un m²", highlighted: str = "m²",
               fonts_dir: Path | None = FONTS_DIR) -> list[str]:
    blocks = build_layout(_words(text, highlighted), video_info=VIDEO, config=config, fonts_dir=FONTS_DIR)
    with tempfile.TemporaryDirectory() as tmp:
        path = write_ass_file(Path(tmp) / "out.ass", blocks, config, VIDEO, fonts_dir=fonts_dir)
        return [l for l in path.read_text(encoding="utf-8").splitlines() if l.startswith("Dialogue:")]


class FontCodepointsTest(unittest.TestCase):
    def test_script_font_lacks_superscript(self):
        kugile = font_codepoints(str(resolve_font_path("Kugile", FONTS_DIR)))
        self.assertIsNotNone(kugile)
        self.assertIn(ord("m"), kugile)
        self.assertNotIn(ord("²"), kugile)

    def test_text_font_has_superscript(self):
        playfair = font_codepoints(str(resolve_font_path("Playfair Display", FONTS_DIR)))
        self.assertIn(ord("²"), playfair)
        self.assertIn(ord("é"), playfair)

    def test_unreadable_font(self):
        with tempfile.NamedTemporaryFile(suffix=".ttf") as f:
            f.write(b"not a font")
            f.flush()
            self.assertIsNone(font_codepoints(f.name))


class GlyphFallbackTest(unittest.TestCase):
    def test_static_switches_missing_char_to_base_font_and_back(self):
        text = "\n".join(_dialogues(_config("none")))
        self.assertIn(rf"m{{{ENTER}}}²{{\fnKugile\fs{HL_SIZE}\b0\i0}}", text)

    def test_appear_and_word_pop(self):
        for preset in ("appear", "word_pop"):
            with self.subTest(preset=preset):
                text = "\n".join(_dialogues(_config(preset)))
                self.assertIn(rf"m{{{ENTER}}}²", text)

    def test_reveal_tags_the_missing_letter_only(self):
        text = "\n".join(_dialogues(_config("reveal")))
        self.assertIn(ENTER, text)
        # Une seule lettre concernée : le « ² ».
        self.assertEqual(text.count(r"\fnPlayfair Display"), 1)
        self.assertRegex(text, r"\{\\rHighlight[^}]*" + ENTER.replace("\\", r"\\") + r"[^}]*\}²")

    def test_base_words_untouched(self):
        # « m² » dans un mot de base : pas de bascule (la base a le glyphe).
        text = "\n".join(_dialogues(_config("none"), highlighted="gagne"))
        self.assertNotIn(r"\fn", text)

    def test_highlight_font_with_glyph_untouched(self):
        text = "\n".join(_dialogues(_config("none", hl_font="Bebas Neue")))
        self.assertNotIn(r"\fn", text)

    def test_no_fonts_dir_keeps_previous_output(self):
        text = "\n".join(_dialogues(_config("none"), fonts_dir=None))
        self.assertNotIn(r"\fn", text)
        self.assertIn("m²", text)


if __name__ == "__main__":
    unittest.main()
