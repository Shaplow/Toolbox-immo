"""Interligne des sous-titres, mesuré sur des pixels rendus par libass.

L'écart entre deux lignes ne doit dépendre que de la police de base et du
réglage « Interligne » — jamais de ce que la ligne contient (mot surligné dans
une police plus grande, glyphe pris dans une police système, mot seul à
l'écran en word_pop…). Une génération .ass ne suffit pas à le vérifier : c'est
libass qui décide où tombe la ligne de base, donc on rend de vraies images.

Il faut un ffmpeg qui a le filtre `subtitles` (libass). Ordre de recherche :
$FFMPEG_LIBASS, `ffmpeg` du PATH, ffmpeg-full de Homebrew. Sans lui les tests
sont sautés.

Run with: python3 -m pytest tests/test_ass_line_pitch.py -v
"""
from __future__ import annotations

import math
import os
import shutil
import subprocess
import tempfile
import unittest
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageFont

from engine.ass_writer import write_ass_file
from engine.fonts import resolve_font_path
from engine.layout import build_layout
from engine.libass_metrics import load_libass_face
from engine.models import (
    AnimationConfig,
    BackgroundConfig,
    HighlightConfig,
    LayoutConfig,
    RenderConfig,
    StyleConfig,
    WordTimestamp,
)
from engine.probe import VideoInfo

FONTS_DIR = Path(__file__).resolve().parent.parent / "fonts"
WIDTH, HEIGHT = 1080, 1920
VIDEO = VideoInfo(width=WIDTH, height=HEIGHT, duration=60.0)
FPS = 20

# Couleurs pures : chaque style se lit sur un canal, même quand un jambage
# de highlight passe sur une lettre de base.
BASE_COLOR, HL_COLOR, HL2_COLOR = "#ff0000", "#0000ff", "#00ff00"
# Mots de base sans jambage : le bas de l'encre EST la ligne de base.
BASE_WORD = "nnnnnnnn"
# Mots surlignés avec jambages hauts et bas, pour pousser la boîte de ligne.
HL_WORD = "gfypgfyp"

# (mot, groupe de highlight ou None). Chaque ligne garde un mot de base en tête.
B = (BASE_WORD, None)
H = (HL_WORD, 0)
H2 = (HL_WORD, 1)
TWO_LINES = {
    "aucun surlignage": [B, B, B, B],
    "surlignage en bas": [B, B, B, H],
    "surlignage en haut": [B, H, B, B],
    "surlignage partout": [B, H, B, H],
}

FONT_PAIRS = [
    # (base, surlignage) — une manuscrite haute, puis une display étroite
    ("Glacial Indifference", "Kugile"),
    ("Playfair Display", "Bebas Neue"),
]


@lru_cache(maxsize=1)
def _ffmpeg() -> str | None:
    candidates = [os.environ.get("FFMPEG_LIBASS"), shutil.which("ffmpeg"),
                  "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg"]
    for candidate in candidates:
        if not candidate or not Path(candidate).exists():
            continue
        try:
            out = subprocess.run([candidate, "-hide_banner", "-filters"], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            continue
        if any(line.split()[1:2] == ["subtitles"] for line in out.stdout.splitlines() if line.strip()):
            return candidate
    return None


def _config(
    preset: str = "none",
    fonts: tuple[str, str] = FONT_PAIRS[0],
    *,
    anchor: str = "center",
    max_lines: int = 2,
    line_gap_ratio: float = 0.22,
    spacing: float = 0.0,
    background: bool = False,
    highlight2: bool = False,
) -> RenderConfig:
    base_font, hl_font = fonts
    return RenderConfig(
        layout=LayoutConfig(anchor=anchor, max_lines=max_lines, max_width_ratio=0.6, line_gap_ratio=line_gap_ratio),
        base_style=StyleConfig(font=base_font, size_ratio=0.03, color=BASE_COLOR, spacing=spacing),
        highlight_style=StyleConfig(font=hl_font, size_ratio=0.05, color=HL_COLOR),
        highlight_style2=StyleConfig(font=hl_font, size_ratio=0.065, color=HL2_COLOR) if highlight2 else None,
        highlight=HighlightConfig(keywords=[]),
        animation=AnimationConfig(preset=preset),
        background=BackgroundConfig(enabled=background, color="#202020", opacity=1.0),
    )


def _case_words(case: list[tuple[str, int | None]], index: int) -> list[WordTimestamp]:
    """Le cas n° `index` occupe la seconde [index, index+1) : un mot toutes
    les 0,8/n s, donc tout est affiché à index + 0,7."""
    step = 0.8 / len(case)
    return [
        WordTimestamp(
            word=word, start=index + i * step, end=index + (i + 1) * step, caption_index=index + 1,
            highlight=group is not None, highlight_group=group or 0,
        )
        for i, (word, group) in enumerate(case)
    ]


def _render(config: RenderConfig, cases: list[list[tuple[str, int | None]]], times: list[float],
            ass_text: str | None = None) -> tuple[list[Image.Image], list]:
    """Rend les cas (un bloc par seconde) et renvoie les images aux instants
    `times`, plus les blocs de mise en page. `ass_text` remplace le .ass
    produit par le moteur (rendu de référence écrit à la main)."""
    words = [w for index, case in enumerate(cases) for w in _case_words(case, index)]
    blocks = build_layout(words, video_info=VIDEO, config=config, fonts_dir=FONTS_DIR)
    frames = sorted({int(round(t * FPS)) for t in times})
    select = "+".join(rf"eq(n\,{n})" for n in frames)
    with tempfile.TemporaryDirectory() as tmp:
        ass_path = Path(tmp) / "out.ass"
        if ass_text is None:
            write_ass_file(ass_path, blocks, config, VIDEO, fonts_dir=FONTS_DIR)
        else:
            ass_path.write_text(ass_text, encoding="utf-8")
        duration = math.ceil(max(times)) + 1
        cmd = [
            _ffmpeg(), "-v", "error", "-f", "lavfi",
            "-i", f"color=black:s={WIDTH}x{HEIGHT}:r={FPS}:d={duration}",
            "-vf", f"subtitles='{ass_path}':fontsdir='{FONTS_DIR}',select='{select}',setpts=N",
            "-pix_fmt", "rgb24", "-f", "rawvideo", "-",
        ]
        raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    size = WIDTH * HEIGHT * 3
    assert len(raw) == size * len(frames), f"{len(raw) // size} images reçues, {len(frames)} attendues"
    by_frame = {n: Image.frombytes("RGB", (WIDTH, HEIGHT), raw[i * size:(i + 1) * size]) for i, n in enumerate(frames)}
    return [by_frame[int(round(t * FPS))] for t in times], blocks


def _ink_rows(image: Image.Image, channel: int) -> list[tuple[int, int]]:
    """Bandes verticales (haut, bas exclu) où le canal `channel` a de l'encre."""
    data = image.getchannel(channel).point(lambda v: 255 if v > 128 else 0).tobytes()
    bands: list[tuple[int, int]] = []
    start = None
    for y in range(HEIGHT):
        inked = b"\xff" in data[y * WIDTH:(y + 1) * WIDTH]
        if inked and start is None:
            start = y
        elif not inked and start is not None:
            bands.append((start, y))
            start = None
    if start is not None:
        bands.append((start, HEIGHT))
    return bands


def _baselines(image: Image.Image) -> list[int]:
    """Ligne de base de chaque ligne : le bas de l'encre des mots de base
    (canal rouge), qui n'ont pas de jambage."""
    return [bottom for _top, bottom in _ink_rows(image, 0)]


def _ink_columns(image: Image.Image, channel: int) -> tuple[int, int]:
    box = image.getchannel(channel).point(lambda v: 255 if v > 128 else 0).getbbox()
    return (box[0], box[2]) if box else (0, 0)


def _legacy_pitch(config: RenderConfig) -> int:
    """Écart entre lignes de base d'un bloc SANS surlignage : la valeur de
    référence, celle que les presets existants ont été réglés à l'œil avec."""
    size = max(10, int(HEIGHT * config.base_style.size_ratio))
    font = ImageFont.truetype(str(resolve_font_path(config.base_style.font, FONTS_DIR)), size=size)
    ascent, _ = font.getmetrics()
    _, top, _, bottom = font.getbbox("Hg")
    return ascent + (bottom - ascent) + int(math.ceil((bottom - top) * config.layout.line_gap_ratio))


@unittest.skipUnless(_ffmpeg(), "ffmpeg avec libass (filtre subtitles) introuvable")
class LinePitchTest(unittest.TestCase):
    maxDiff = None

    def _assert_same(self, measured: dict[str, list[int]], tolerance: int = 1) -> None:
        reference_name, reference = next(iter(measured.items()))
        for name, baselines in measured.items():
            self.assertEqual(len(baselines), len(reference), f"{name}: {baselines} vs {reference_name}: {reference}")
            for got, want in zip(baselines, reference):
                self.assertLessEqual(
                    abs(got - want), tolerance,
                    f"lignes de base différentes — {name}: {baselines} / {reference_name}: {reference}",
                )

    def _measure(self, config: RenderConfig, cases: dict[str, list], at: float = 0.7,
                 lines: list[int] | None = None) -> dict[str, list[int]]:
        images, blocks = _render(config, list(cases.values()), [i + at for i in range(len(cases))])
        self.assertEqual(len(blocks), len(cases))
        for block in blocks:
            self.assertEqual([len(line.words) for line in block.lines], lines or [2, 2])
        return {name: _baselines(image) for name, image in zip(cases, images)}

    def test_pitch_does_not_depend_on_highlight(self) -> None:
        for fonts in FONT_PAIRS:
            for preset in ("none", "appear", "reveal"):
                with self.subTest(fonts=fonts, preset=preset):
                    config = _config(preset, fonts)
                    measured = self._measure(config, TWO_LINES)
                    self._assert_same(measured)
                    first = measured["aucun surlignage"]
                    self.assertEqual(len(first), 2)
                    self.assertLessEqual(abs((first[1] - first[0]) - _legacy_pitch(config)), 1)

    def test_three_lines_are_evenly_spaced(self) -> None:
        cases = {
            "aucun surlignage": [B, B, B, B, B, B],
            "surlignage au milieu": [B, B, B, H, B, B],
            "surlignage haut et bas": [B, H, B, B, B, H],
            "surlignage partout": [B, H, B, H, B, H],
        }
        config = _config("none", max_lines=3)
        measured = self._measure(config, cases, lines=[2, 2, 2])
        self._assert_same(measured)
        for name, baselines in measured.items():
            self.assertLessEqual(abs((baselines[2] - baselines[1]) - (baselines[1] - baselines[0])), 1, name)

    def test_second_highlight_style(self) -> None:
        cases = {
            "aucun surlignage": [B, B, B, B],
            "style 2 en haut": [B, H2, B, B],
            "styles 1 et 2": [B, H, B, H2],
        }
        self._assert_same(self._measure(_config("none", highlight2=True), cases))

    def test_each_anchor_and_gap(self) -> None:
        for anchor in ("top", "center", "bottom"):
            for gap in (-0.15, 0.6):
                with self.subTest(anchor=anchor, gap=gap):
                    self._assert_same(self._measure(_config("none", anchor=anchor, line_gap_ratio=gap), TWO_LINES))

    def test_glyph_from_a_system_font_does_not_move_the_line(self) -> None:
        # « ★ » n'est ni dans la police de base ni dans celle du surlignage :
        # libass le prend ailleurs, dans une police aux métriques inconnues.
        # Le mot est surligné (canal bleu) pour ne pas fausser la mesure.
        star = ("nnn★★nnn", 0)
        cases = {
            "aucun surlignage": [B, B, B, B],
            "glyphe absent en haut": [B, star, B, B],
            "glyphe absent en bas": [B, B, B, star],
        }
        self._assert_same(self._measure(_config("none"), cases))

    def test_background_box_does_not_move_the_text(self) -> None:
        plain = self._measure(_config("none"), TWO_LINES)
        boxed = self._measure(_config("none", background=True), TWO_LINES)
        self._assert_same(boxed)
        # ± 1 px : sur le fond de l'encadré, le bord antialiasé des lettres
        # franchit le seuil une rangée plus bas que sur du noir.
        self._assert_same({"sans encadré": plain["aucun surlignage"], "avec encadré": boxed["aucun surlignage"]})

    def test_word_pop_words_sit_on_their_line(self) -> None:
        case = [B, H, B, H]
        # Interligne large : les jambages des deux mots surlignés ne se
        # touchent pas, chaque ligne a sa bande d'encre bleue.
        gap = 1.6
        static, _ = _render(_config("none", line_gap_ratio=gap), [case], [0.7])
        baselines = _baselines(static[0])
        hl_rows = _ink_rows(static[0], 2)  # canal bleu : les mots surlignés
        self.assertEqual(len(baselines), 2)
        self.assertEqual(len(hl_rows), 2)

        times = [i * 0.2 + 0.1 for i in range(4)]
        popped, _ = _render(_config("word_pop", line_gap_ratio=gap), [case], times)
        for index, image in enumerate(popped):
            line = index // 2
            with self.subTest(word=index):
                if case[index][1] is None:
                    got = _baselines(image)
                    self.assertEqual(len(got), 1)
                    self.assertLessEqual(abs(got[0] - baselines[line]), 1)
                else:
                    got = _ink_rows(image, 2)
                    self.assertEqual(len(got), 1)
                    self.assertLessEqual(abs(got[0][0] - hl_rows[line][0]), 1)
                    self.assertLessEqual(abs(got[0][1] - hl_rows[line][1]), 1)

    def test_plain_line_is_where_libass_puts_a_bare_line(self) -> None:
        """Un bloc sans surlignage ne bouge pas : même encre qu'une ligne ASS
        nue posée à line.y, au pixel près — y compris avec un interlettrage,
        que l'étai ne doit pas décaler."""
        for spacing in (0.0, 12.0):
            with self.subTest(spacing=spacing):
                config = _config("none", spacing=spacing)
                case = [B, B, B, B]
                images, blocks = _render(config, [case], [0.7])
                size = int(HEIGHT * config.base_style.size_ratio)
                events = "\n".join(
                    f"Dialogue: 0,0:00:00.00,0:00:01.00,Base,,0,0,0,,{{\\an8\\pos({line.center_x},{line.y})}}{line.text}"
                    for line in blocks[0].lines
                )
                bare = "\n".join([
                    "[Script Info]", "ScriptType: v4.00+", "WrapStyle: 2", "ScaledBorderAndShadow: yes",
                    f"PlayResX: {WIDTH}", f"PlayResY: {HEIGHT}", "", "[V4+ Styles]",
                    "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,"
                    "Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,"
                    "MarginR,MarginV,Encoding",
                    f"Style: Base,{config.base_style.font},{size},&H000000FF,&H00000000,&H00000000,&H00000000,"
                    f"0,0,0,0,100,100,{spacing:.1f},0,1,0,0,8,10,10,10,1",
                    "", "[Events]", "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text", events,
                ])
                reference, _ = _render(config, [case], [0.7], ass_text=bare)
                self.assertEqual(_ink_rows(images[0], 0), _ink_rows(reference[0], 0))
                self.assertEqual(_ink_columns(images[0], 0), _ink_columns(reference[0], 0))

    def test_baseline_matches_the_layout(self) -> None:
        """Ligne de base = line.y + ascendante libass de la police de base,
        quel que soit le contenu : c'est ce sur quoi l'encadré se cale."""
        config = _config("none")
        images, blocks = _render(config, list(TWO_LINES.values()), [i + 0.7 for i in range(len(TWO_LINES))])
        face = load_libass_face(config.base_style.font, int(HEIGHT * config.base_style.size_ratio), FONTS_DIR)
        for name, image, block in zip(TWO_LINES, images, blocks):
            with self.subTest(case=name):
                expected = [line.y + face.ascent for line in block.lines]
                got = _baselines(image)
                self.assertEqual(len(got), len(expected))
                for g, e in zip(got, expected):
                    self.assertLessEqual(abs(g - e), 1.5)


if __name__ == "__main__":
    unittest.main()
