"""Tests du coup de pinceau derrière les mots surlignés (engine.ass_writer).

Génération .ass pure — pas de ffmpeg. Utilise les polices de render-engine/fonts.

Run with: python3 -m pytest tests/test_ass_brush.py -v
"""
from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from engine.ass_writer import (
    FILL_PASS,
    _brush_outline,
    _line_word_spans,
    write_ass_file,
)
from engine.layout import build_layout
from engine.libass_metrics import load_libass_face
from engine.models import (
    AnimationConfig,
    BackgroundConfig,
    BrushConfig,
    HighlightConfig,
    LayoutConfig,
    RenderConfig,
    StyleConfig,
    WordTimestamp,
)
from engine.probe import VideoInfo

FONTS_DIR = Path(__file__).resolve().parent.parent / "fonts"
TEXT = "Des projets vraiment rentables avec vous à deux pas"
HIGHLIGHTS = {"rentables": 0, "vous": 0, "deux": 1}
VIDEO = VideoInfo(width=1080, height=1920, duration=10.0)
SHORT = "Réponse sous 24H"
SHORT_HL = {"sous": 0, "24H": 0}
_EVENT_RE = re.compile(r"^Dialogue: (\d+),([^,]+),([^,]+),([^,]+),,0,0,0,,(.*)$")
_BRUSH_POS_RE = re.compile(r"\\an7\\pos\((-?[\d.]+),(-?[\d.]+)\)")
_HIDE = r"\1a&HFF&\3a&HFF&\4a&HFF&"


def _words(text: str = TEXT, highlights: dict[str, int] = HIGHLIGHTS) -> list[WordTimestamp]:
    return [
        WordTimestamp(
            word=w, start=0.3 * i, end=0.3 * (i + 1), caption_index=1,
            highlight=w in highlights, highlight_group=highlights.get(w, 0),
        )
        for i, w in enumerate(text.split())
    ]


def _config(preset: str = "none", brush: bool = True, background: bool = False, hl2: bool = True,
            base_fx: dict | None = None, **brush_kw) -> RenderConfig:
    base = dict(font="Playfair Display Bold", size_ratio=0.03, bold=True, **(base_fx or {}))
    return RenderConfig(
        layout=LayoutConfig(anchor="center", max_lines=3, max_width_ratio=1.0),
        base_style=StyleConfig(**base),
        highlight_style=StyleConfig(**{**base, "font": "Bebas Neue Regular", "size_ratio": 0.045}),
        highlight_style2=StyleConfig(**{**base, "font": "Didot", "size_ratio": 0.04}) if hl2 else None,
        highlight=HighlightConfig(keywords=[]),
        animation=AnimationConfig(preset=preset),
        background=BackgroundConfig(enabled=background),
        brush=BrushConfig(enabled=brush, **brush_kw),
    )


def _write(config: RenderConfig, text: str = TEXT, highlights: dict[str, int] = HIGHLIGHTS) -> tuple[list, list[str]]:
    blocks = build_layout(_words(text, highlights), video_info=VIDEO, config=config, fonts_dir=FONTS_DIR)
    with tempfile.TemporaryDirectory() as tmp:
        path = write_ass_file(Path(tmp) / "out.ass", blocks, config, VIDEO, fonts_dir=FONTS_DIR)
        return blocks, path.read_text(encoding="utf-8").splitlines()


def _events(lines: list[str], style: str | None = None) -> list[re.Match]:
    out = [m for m in (_EVENT_RE.match(line) for line in lines) if m]
    return [m for m in out if style is None or m.group(4) == style]


def _brushes(lines: list[str]) -> list[re.Match]:
    return _events(lines, "CaptionBrush")


class BrushOffTest(unittest.TestCase):
    def test_disabled_writes_no_brush(self) -> None:
        _, lines = _write(_config(brush=False))
        self.assertFalse(any("CaptionBrush" in line for line in lines))
        self.assertEqual({int(m.group(1)) for m in _events(lines)}, {0})

    def test_no_target_writes_no_brush(self) -> None:
        _, lines = _write(_config(highlight=False, highlight2=False))
        self.assertFalse(any("CaptionBrush" in line for line in lines))


class BrushStaticTest(unittest.TestCase):
    def test_one_stroke_per_highlighted_word(self) -> None:
        _, lines = _write(_config())
        self.assertEqual(len(_brushes(lines)), len(HIGHLIGHTS))
        self.assertTrue(any(line.startswith("Style: CaptionBrush,") for line in lines))

    def test_consecutive_highlighted_words_share_one_stroke(self) -> None:
        _, lines = _write(_config(hl2=False), text=SHORT, highlights=SHORT_HL)
        self.assertEqual(len(_brushes(lines)), 1)
        # Mais pas deux mots qui se suivent avec deux styles différents.
        _, lines = _write(_config(), text=SHORT, highlights={"sous": 0, "24H": 1})
        self.assertEqual(len(_brushes(lines)), 2)

    def test_targets(self) -> None:
        _, lines = _write(_config(highlight2=False))
        self.assertEqual(len(_brushes(lines)), 2)   # « deux » (Highlight 2) n'a pas de trait
        _, lines = _write(_config(highlight=False))
        self.assertEqual(len(_brushes(lines)), 1)

    def test_layers_text_then_brush_then_fill(self) -> None:
        for background, base_fx, text_layers, brush_layer, fill_layer in (
            (False, None, {0}, 1, 2),
            (True, None, {1}, 2, 3),
            (False, {"shadow_blur": 6, "glow_intensity": 2}, {0, 1}, 2, 3),   # deux couches de texte
        ):
            with self.subTest(background=background, base_fx=base_fx):
                _, lines = _write(_config(background=background, base_fx=base_fx))
                self.assertEqual({int(m.group(1)) for m in _brushes(lines)}, {brush_layer})
                base_layers = {int(m.group(1)) for m in _events(lines, "Base")}
                self.assertEqual(base_layers, text_layers | {fill_layer})

    def test_fill_pass_redraws_every_word_without_effects(self) -> None:
        # Un trait épais peut monter jusqu'à la ligne du dessus : il ne doit
        # cacher aucune lettre, donc la passe du dessus redessine tous les mots.
        _, lines = _write(_config(base_fx={"shadow": 4, "shadow_blur": 6}, highlight2=False))
        fill = [m.group(5) for m in _events(lines, "Base") if int(m.group(1)) == 2]
        self.assertTrue(fill)
        joined = "".join(fill)
        self.assertNotRegex(joined, r"\\bord[1-9]")
        self.assertNotRegex(joined, r"\\[xy]shad[1-9]")
        self.assertNotIn(_HIDE, "\n".join(lines))
        for word in ("Des", "projets", "rentables", "deux", "pas"):
            self.assertIn(word, joined)

    def test_stroke_sits_behind_the_word(self) -> None:
        config = _config(hl2=False)
        blocks, lines = _write(config)
        faces = {
            "Base": load_libass_face("Playfair Display Bold", int(1920 * 0.03), FONTS_DIR),
            "Highlight": load_libass_face("Bebas Neue Regular", int(1920 * 0.045), FONTS_DIR),
        }
        words = []
        for block in blocks:
            for line in block.lines:
                width, line_spans = _line_word_spans(line, faces, config, frozenset())
                left = line.center_x - width / 2
                baseline = line.y + faces["Base"].ascent
                words += [(left + s.x, left + s.x + s.advance, baseline, s.face.body_height()) for s in line_spans if s.style]
        strokes = []
        for m in _brushes(lines):
            x, y = (float(v) for v in _BRUSH_POS_RE.search(m.group(5)).groups())
            coords = [float(v) for v in re.findall(r"-?\d+(?:\.\d+)?", m.group(5).split(r"\p1}", 1)[1])]
            strokes.append((x, x + max(coords[0::2]), y, y + max(coords[1::2])))
        self.assertEqual(len(strokes), len(words))
        for (s0, s1, top, bottom), (w0, w1, baseline, xh) in zip(strokes, words):
            self.assertTrue(w0 < s0 < w0 + 0.5 * xh)      # commence juste après le début du mot…
            self.assertTrue(w1 - 1.0 * xh < s1 < w1)      # …et finit juste avant sa fin
            self.assertLess(top, baseline - 1.3 * xh)     # couvre tout le corps du mot…
            self.assertGreater(bottom, baseline + 0.1 * xh)   # …jusque sous la ligne de base


class BrushAnimationTest(unittest.TestCase):
    _CLIP = r"\\clip\((\d+),(\d+),(\d+),(\d+)\)"
    _STEP = r"\\t\((\d+),(\d+),\\clip\((\d+),(\d+),(\d+),(\d+)\)\)"

    def test_reveal_paints_left_to_right_while_the_word_is_typed(self) -> None:
        _, lines = _write(_config(preset="reveal", highlight2=False))
        brushes = _brushes(lines)
        self.assertEqual(len(brushes), 2)
        for m, word_index in zip(brushes, (3, 5)):   # rentables, vous
            clip = re.search(self._CLIP + self._STEP, m.group(5))
            self.assertIsNotNone(clip)
            x0, _, x0b, _, t0, t1, x0c, _, x1, _ = (int(v) for v in clip.groups())
            self.assertEqual(x0, x0b)                # vide au départ
            self.assertEqual(x0, x0c)
            self.assertGreater(x1, x0)
            self.assertEqual(t0, round(0.3 * word_index * 1000))
            self.assertEqual(t1, round(0.3 * (word_index + 1) * 1000))

    def test_reveal_of_a_shared_stroke_follows_each_word(self) -> None:
        _, lines = _write(_config(preset="reveal", hl2=False), text=SHORT, highlights=SHORT_HL)
        (m,) = _brushes(lines)
        steps = re.findall(self._STEP, m.group(5))
        self.assertEqual(len(steps), 2)
        (a0, a1, _, _, edge_a, _), (b0, b1, _, _, edge_b, _) = [tuple(int(v) for v in st) for st in steps]
        self.assertEqual((a0, a1), (300, 600))       # « sous »
        self.assertEqual((b0, b1), (600, 900))       # « 24H »
        self.assertLess(edge_a, edge_b)

    def test_appear_starts_with_its_word(self) -> None:
        _, lines = _write(_config(preset="appear", highlight2=False))
        starts = sorted(m.group(2) for m in _brushes(lines))
        self.assertEqual(starts, ["0:00:00.90", "0:00:01.50"])
        for m in _brushes(lines):
            self.assertIn(r"\1a&HFF&\t(0,60,", m.group(5))
            self.assertNotIn(r"\clip", m.group(5))  # un mot seul : pas de découpe

    def test_appear_of_a_shared_stroke_grows_word_by_word(self) -> None:
        _, lines = _write(_config(preset="appear", hl2=False), text=SHORT, highlights=SHORT_HL)
        (m,) = _brushes(lines)
        self.assertEqual(m.group(2), "0:00:00.30")
        clip = re.search(self._CLIP + self._STEP, m.group(5))
        self.assertIsNotNone(clip)
        x0, _, edge_a, _, t0, t1, _, _, edge_b, _ = (int(v) for v in clip.groups())
        self.assertLess(x0, edge_a)
        self.assertLess(edge_a, edge_b)
        self.assertEqual((t0, t1), (300, 301))       # « 24H » apparaît 0,3 s après « sous »

    def test_word_pop_lasts_as_long_as_its_word(self) -> None:
        _, lines = _write(_config(preset="word_pop", highlight2=False))
        brushes = {(m.group(2), m.group(3)) for m in _brushes(lines)}
        hl_events = {(m.group(2), m.group(3)) for m in _events(lines, "Highlight")}
        self.assertEqual(brushes, hl_events & brushes)
        self.assertEqual(len(brushes), 2)
        # Passe remplissage : tous les mots, chacun pendant son étape.
        fill = [m for m in _events(lines) if int(m.group(1)) == 2]
        self.assertEqual(len(fill), len(TEXT.split()))
        self.assertEqual({m.group(4) for m in fill}, {"Base", "Highlight", "Highlight2"})


class BrushOutlineTest(unittest.TestCase):
    def test_outline_rises_to_the_right_with_a_full_right_end(self) -> None:
        xh = 40.0
        for length in (300.0, 80.0, 900.0):
            with self.subTest(length=length):
                pts = _brush_outline(length, xh, seed=12345)
                xs, ys = [p[0] for p in pts], [p[1] for p in pts]
                self.assertAlmostEqual(min(xs), 0.0, places=6)
                self.assertAlmostEqual(max(xs), length, places=6)
                self.assertGreater(min(ys), -2.3 * xh)   # y vers le bas, 0 = ligne de base
                self.assertLess(max(ys), 0.6 * xh)
                self.assertLess(min(ys), -1.3 * xh)
                self.assertGreater(max(ys), 0.1 * xh)

                def extent(lo: float, hi: float) -> tuple[float, float]:
                    band = [y for x, y in pts if lo * length <= x <= hi * length]
                    return min(band), max(band)

                left_top, left_bottom = extent(0.05, 0.2)
                right_top, right_bottom = extent(0.8, 0.95)
                self.assertLess(right_top, left_top)            # le haut monte vers la droite…
                self.assertLess(right_bottom, left_bottom + 1)  # …le bas aussi
                self.assertGreater(right_bottom - right_top, 0.8 * (left_bottom - left_top))

    def test_fill_pass_key_is_not_a_text_layer(self) -> None:
        self.assertNotIn(FILL_PASS, (0, 1))


if __name__ == "__main__":
    unittest.main()
