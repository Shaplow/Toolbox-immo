from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path

from PIL import ImageFont

from .fonts import resolve_font_path
from .models import RenderConfig, WordTimestamp
from .probe import VideoInfo


@dataclass(slots=True)
class PositionedWord:
    word: str
    start: float
    end: float
    x: int
    center_x: int
    y: int
    highlight: bool
    highlight_group: int = 0


@dataclass(slots=True)
class PositionedLine:
    text: str
    x: int
    center_x: int
    y: int
    words: list[PositionedWord]


@dataclass(slots=True)
class SubtitleBlock:
    start: float
    end: float
    lines: list[PositionedLine]


_ENDING_PUNCTUATION = re.compile(r"[.!?;:]$")


def _load_font(font_name: str, font_size: int, fonts_dir: Path):
    font_path = resolve_font_path(font_name, fonts_dir)
    if font_path is not None:
        return ImageFont.truetype(str(font_path), size=font_size)
    return ImageFont.load_default()


def _text_width(font, text: str) -> int:
    left, _, right, _ = font.getbbox(text)
    return max(0, right - left)


def _text_advance(font, text: str) -> int:
    """Advance width — how far the cursor moves after rendering `text`.
    libass uses advance width internally, so all cursor / line-width
    calculations must use this to avoid per-word drift."""
    return max(0, int(round(font.getlength(text))))


def _should_split_block(prev_word: WordTimestamp, next_word: WordTimestamp, max_duration: float, pause_threshold: float, current_start: float) -> bool:
    # caption_index boundaries are hard split points: each caption corresponds to
    # a complete phrase as segmented by the web editor.  Natural signals (pauses,
    # sentence-ending punctuation, max duration) are kept as additional triggers.
    gap = next_word.start - prev_word.end
    duration = next_word.end - current_start
    return (
        prev_word.caption_index != next_word.caption_index
        or gap > pause_threshold
        or _ENDING_PUNCTUATION.search(prev_word.word) is not None
        or duration > max_duration
    )


def _split_blocks(words: list[WordTimestamp], config: RenderConfig) -> list[list[WordTimestamp]]:
    if not words:
        return []

    blocks: list[list[WordTimestamp]] = []
    current_block: list[WordTimestamp] = [words[0]]
    current_start = words[0].start

    for word in words[1:]:
        prev = current_block[-1]
        if _should_split_block(
            prev_word=prev,
            next_word=word,
            max_duration=config.block_rules.max_duration,
            pause_threshold=config.block_rules.pause_threshold,
            current_start=current_start,
        ):
            blocks.append(current_block)
            current_block = [word]
            current_start = word.start
            continue
        current_block.append(word)

    if current_block:
        blocks.append(current_block)
    return blocks


def _wrap_segment(
    segment: list[WordTimestamp],
    max_text_width: int,
    max_lines: int,
    measure_line_width,
) -> tuple[list[list[WordTimestamp]], int]:
    lines: list[list[WordTimestamp]] = []
    current: list[WordTimestamp] = []
    consumed = 0

    for index, word in enumerate(segment):
        probe_words = current + [word]
        if current and measure_line_width(probe_words) > max_text_width:
            lines.append(current)
            if len(lines) >= max_lines:
                break
            current = [word]
            consumed = index + 1
            continue

        current = probe_words
        consumed = index + 1

    if current and len(lines) < max_lines:
        lines.append(current)

    return lines, consumed


def _wrap_into_blocks(
    block_words: list[WordTimestamp],
    max_text_width: int,
    max_lines: int,
    measure_line_width,
) -> list[list[list[WordTimestamp]]]:
    chunks: list[list[list[WordTimestamp]]] = []
    cursor = 0
    total = len(block_words)
    while cursor < total:
        lines, consumed = _wrap_segment(
            segment=block_words[cursor:],
            max_text_width=max_text_width,
            max_lines=max_lines,
            measure_line_width=measure_line_width,
        )
        if consumed == 0:
            consumed = 1
            lines = [[block_words[cursor]]]
        chunks.append(lines)
        cursor += consumed
    return chunks


def build_layout(
    words: list[WordTimestamp],
    video_info: VideoInfo,
    config: RenderConfig,
    fonts_dir: str | Path,
) -> list[SubtitleBlock]:
    fonts_dir = Path(fonts_dir)
    sorted_words = sorted(words, key=lambda item: item.start)

    base_font_size = max(10, int(video_info.height * config.base_style.size_ratio))
    base_font = _load_font(config.base_style.font, base_font_size, fonts_dir)

    safe_left = int(video_info.width * config.layout.safe_area.left)
    safe_right = int(video_info.width * config.layout.safe_area.right)
    safe_top = int(video_info.height * config.layout.safe_area.top)
    safe_bottom = int(video_info.height * config.layout.safe_area.bottom)
    usable_width = video_info.width - safe_left - safe_right
    max_text_width = max(120, min(usable_width, int(video_info.width * config.layout.max_width_ratio)))

    # ── Interligne ────────────────────────────────────────────────────────────
    # L'écart entre deux lignes de base est CONSTANT : il ne dépend que de la
    # police de base et du réglage « Interligne », jamais de ce que la ligne
    # contient. Un mot surligné dans une police plus grande ne pousse donc ni
    # la ligne suivante ni le bloc — sinon l'écart change d'un bloc à l'autre
    # (106 / 110 / 155 / 159 px mesurés sur une même vidéo 4K).
    #
    # line.y est le haut de la boîte d'une ligne en police de base : la ligne
    # de base tombe à line.y + ascendante libass de la base, pour toutes les
    # lignes. C'est ass_writer qui l'impose à libass (étai, cf. LineStrut).
    #
    # Les mesures sont à l'échelle PIL (taille = em), pas à celle de libass :
    # historique, gardé tel quel pour que les blocs sans surlignage des presets
    # existants ne bougent pas d'un pixel.
    _, bbox_top, _, bbox_bottom = base_font.getbbox("Hg")
    ink_height = bbox_bottom - bbox_top       # encre d'une ligne de base, jambages compris
    line_gap = int(math.ceil(ink_height * config.layout.line_gap_ratio))
    # Haut de boîte → bas des jambages de la base (sans l'interlignage interne
    # de la police, qui rendrait le réglage sans effet autour de 0).
    line_extent = bbox_bottom
    line_pitch = line_extent + line_gap

    # Case transform for accurate width measurement
    def _make_transform(tt: str):
        if tt == 'upper':  return str.upper
        if tt == 'lower':  return str.lower
        if tt == 'title':  return str.title
        return lambda s: s  # noqa: E731
    base_transform = _make_transform(config.base_style.text_transform)
    hl_transform = _make_transform(config.highlight_style.text_transform)
    hl2_transform = _make_transform(config.highlight_style2.text_transform) if config.highlight_style2 else base_transform

    hl_font = _load_font(
        config.highlight_style.font,
        max(10, int(video_info.height * config.highlight_style.size_ratio)),
        fonts_dir,
    )
    hl2_font = None
    if config.highlight_style2 is not None:
        hl2_font = _load_font(
            config.highlight_style2.font,
            max(10, int(video_info.height * config.highlight_style2.size_ratio)),
            fonts_dir,
        )

    keywords = {re.sub(r"[^\wÀ-ÿ]", "", item.lower()) for item in config.highlight.keywords if item.strip()}

    def _highlight_group(word: WordTimestamp) -> int | None:
        if getattr(word, 'highlight', False):
            return int(getattr(word, 'highlight_group', 0))
        cleaned = re.sub(r"[^\wÀ-ÿ]", "", word.word.lower())
        if cleaned in keywords:
            return 0
        return None

    def _word_render_info(word: WordTimestamp):
        group = _highlight_group(word)
        if group is not None:
            if group >= 1 and hl2_font is not None:
                return hl2_font, hl2_transform, group
            return hl_font, hl_transform, group
        return base_font, base_transform, None

    space_w = _text_advance(base_font, " ")

    def _measure_line_width(words_on_line: list[WordTimestamp]) -> int:
        """Measure line width using base font advance width for all words.
        Using the actual per-word highlight font here causes highlight words
        (larger font) to trigger earlier line-breaks, leaving orphan words.
        Base-font measurement restores the previous stable wrapping behaviour."""
        if not words_on_line:
            return 0
        total = 0
        for idx, item in enumerate(words_on_line):
            total += _text_advance(base_font, base_transform(item.word))
            if idx + 1 < len(words_on_line):
                total += space_w
        return total

    blocks: list[SubtitleBlock] = []

    for raw_block in _split_blocks(sorted_words, config=config):
        wrapped_chunks = _wrap_into_blocks(
            block_words=raw_block,
            max_text_width=max_text_width,
            max_lines=config.layout.max_lines,
            measure_line_width=_measure_line_width,
        )
        for line_word_groups in wrapped_chunks:
            line_texts = [" ".join(_word_render_info(item)[1](item.word) for item in line_words) for line_words in line_word_groups]
            n = len(line_word_groups)

            # Hauteur du bloc : ne dépend que du nombre de lignes, donc deux
            # blocs de n lignes tombent sur les mêmes lignes de base.
            total_h = n * line_extent + max(0, n - 1) * line_gap
            vertical_shift = int(video_info.height * config.layout.vertical_offset)

            if config.layout.anchor == "top":
                start_y = safe_top
            elif config.layout.anchor == "center":
                start_y = int((video_info.height - total_h) / 2)
                start_y = max(start_y, safe_top)
                start_y = min(start_y, video_info.height - safe_bottom - total_h)
            else:  # bottom
                start_y = video_info.height - safe_bottom - total_h
            start_y += vertical_shift

            line_objects: list[PositionedLine] = []
            y_cursor = start_y

            for line_index, line_words in enumerate(line_word_groups):
                line_text = line_texts[line_index]
                line_y = y_cursor
                y_cursor += line_pitch

                # Line width uses actual per-word advance widths (same as libass).
                actual_line_width = (
                    sum(_text_advance(_word_render_info(w)[0], _word_render_info(w)[1](w.word)) for w in line_words)
                    + space_w * max(0, len(line_words) - 1)
                )
                line_x = safe_left + int((usable_width - actual_line_width) / 2)

                cursor_x = line_x
                word_positions: list[PositionedWord] = []
                for word in line_words:
                    font_obj, transform_fn, _ = _word_render_info(word)
                    word_adv = _text_advance(font_obj, transform_fn(word.word))
                    word_positions.append(
                        PositionedWord(
                            word=word.word,
                            start=word.start,
                            end=word.end,
                            x=cursor_x,
                            center_x=cursor_x + word_adv // 2,
                            y=line_y,
                            highlight=word.highlight,
                            highlight_group=getattr(word, 'highlight_group', 0),
                        )
                    )
                    cursor_x += word_adv + space_w

                line_objects.append(
                    PositionedLine(
                        text=line_text,
                        x=line_x,
                        center_x=line_x + int(actual_line_width / 2),
                        y=line_y,
                        words=word_positions,
                    )
                )

            block_start = min(line.words[0].start for line in line_objects if line.words)
            block_end = max(line.words[-1].end for line in line_objects if line.words)
            blocks.append(SubtitleBlock(start=block_start, end=block_end, lines=line_objects))

    return blocks
