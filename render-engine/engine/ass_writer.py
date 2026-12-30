from __future__ import annotations

import re
import math
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .fonts import resolve_font_path
from .layout import PositionedLine, SubtitleBlock
from .libass_metrics import LibassFace, font_codepoints, libass_ascent, load_libass_face
from .models import BACKGROUND_REFERENCE_HEIGHT, RenderConfig, StyleConfig
from .probe import VideoInfo


# Ranges Unicode CJK pour détecter chinois / japonais / coréen.
# Si présent dans le texte, on substitue la Font du Style vers "Noto Sans SC"
# car libass ne fait pas un fallback fiable depuis les fonts custom (Playfair,
# Geist, etc.) qui n'ont aucun glyph CJK → on retombe sur des tofu carrés.
# Noto Sans SC contient aussi les latins, donc l'override total est safe.
_CJK_RE = re.compile(
    r"[一-鿿"   # CJK Unified Ideographs (le gros du chinois moderne)
    r"㐀-䶿"    # CJK Extension A
    r"　-〿"    # CJK Symbols and Punctuation
    r"＀-￯"    # Halfwidth / Fullwidth Forms
    r"぀-ゟ"    # Hiragana (JP)
    r"゠-ヿ"    # Katakana (JP)
    r"가-힯"    # Hangul Syllables (KR)
    r"]"
)

CJK_FALLBACK_FONT = "Noto Sans SC"


def _blocks_contain_cjk(blocks: list) -> bool:
    """True si au moins un mot dans les blocks contient un caractère CJK."""
    for block in blocks:
        for line in block.lines:
            for word in line.words:
                if _CJK_RE.search(word.word):
                    return True
    return False


def _ass_time(seconds: float) -> str:
    cs_total = int(round(seconds * 100))
    hours = cs_total // 360000
    minutes = (cs_total % 360000) // 6000
    secs = (cs_total % 6000) // 100
    centis = cs_total % 100
    return f"{hours}:{minutes:02d}:{secs:02d}.{centis:02d}"


def _to_cs_floor(seconds: float) -> int:
    return max(0, int(math.floor(seconds * 100 + 1e-6)))


def _to_cs_ceil(seconds: float) -> int:
    return max(0, int(math.ceil(seconds * 100 - 1e-6)))


def _ass_time_cs(cs_total: int) -> str:
    cs_total = max(0, int(cs_total))
    hours = cs_total // 360000
    minutes = (cs_total % 360000) // 6000
    secs = (cs_total % 6000) // 100
    centis = cs_total % 100
    return f"{hours}:{minutes:02d}:{secs:02d}.{centis:02d}"


def _hex_to_ass_color(hex_color: str) -> str:
    hex_color = hex_color.strip().lstrip("#")[:6]  # strip alpha channel if present
    if len(hex_color) != 6:
        return "&H00FFFFFF"
    r = hex_color[0:2]
    g = hex_color[2:4]
    b = hex_color[4:6]
    return f"&H00{b}{g}{r}"


def _hex_to_ass_tag_color(hex_color: str) -> str:
    hex_color = hex_color.strip().lstrip("#")[:6]  # strip alpha channel if present
    if len(hex_color) != 6:
        return "&HFFFFFF&"
    r = hex_color[0:2]
    g = hex_color[2:4]
    b = hex_color[4:6]
    return f"&H{b}{g}{r}&"


def _hex_to_bgr6(hex_color: str) -> str:
    hex_color = hex_color.strip().lstrip("#")[:6]  # strip alpha channel if present
    if len(hex_color) != 6:
        return "FFFFFF"
    r = hex_color[0:2]
    g = hex_color[2:4]
    b = hex_color[4:6]
    return f"{b}{g}{r}"


def _alpha_to_ass(alpha: float) -> str:
    # ASS alpha: 0x00 = opaque, 0xFF = transparent — inverse of opacity.
    # We accept opacity (0=invisible, 1=fully visible), so invert before converting.
    a = max(0, min(255, int(round((1.0 - alpha) * 255))))
    return f"{a:02X}"


def _escape_ass_text(text: str) -> str:
    text = text.replace("\\", r"\\")
    text = text.replace("{", r"\{")
    text = text.replace("}", r"\}")
    return text


# ── Glyphes absents d'une police de highlight ────────────────────────────────
# Les polices d'accent (manuscrites, display) n'ont souvent ni « ² » ni « ³ »
# ni « € ». libass prend alors le caractère dans une police système, mais à la
# taille du highlight — souvent bien plus grande que la base pour compenser le
# petit œil des scripts : « m² » sort avec un 2 énorme. On rend chaque
# caractère absent dans la police et à la taille de la base (là où libass
# n'a pas le glyphe non plus, il retombe comme pour un mot de base), en gardant
# la couleur et les effets du highlight.


@dataclass(frozen=True)
class GlyphFallback:
    covered: dict[str, frozenset[int]]  # style ASS → code points de sa police
    enter: str                          # tags qui passent à la police de base
    leave: dict[str, str]               # style ASS → tags qui reviennent à sa police


def _font_tags(font: str, size: int, bold: bool, italic: bool) -> str:
    return rf"\fn{font}\fs{size}\b{int(bold)}\i{int(italic)}"


def _missing_glyph(char: str, covered: frozenset[int]) -> bool:
    return not char.isspace() and ord(char) not in covered


def _hl_text(text: str, style_name: str, glyphs: GlyphFallback | None) -> str:
    """Texte échappé d'un mot surligné ; chaque suite de caractères absents de
    la police du style passe à la police de base le temps de la suite."""
    covered = glyphs.covered.get(style_name) if glyphs else None
    if covered is None:
        return _escape_ass_text(text)
    out: list[str] = []
    in_fallback = False
    for char in text:
        missing = _missing_glyph(char, covered)
        if missing != in_fallback:
            out.append("{" + (glyphs.enter if missing else glyphs.leave[style_name]) + "}")
            in_fallback = missing
        out.append(_escape_ass_text(char))
    if in_fallback:
        out.append("{" + glyphs.leave[style_name] + "}")
    return "".join(out)


def _hl_char_tag(char: str, style_name: str, glyphs: GlyphFallback | None) -> str:
    """Tags à ajouter devant un caractère isolé (reveal lettre à lettre, où
    chaque lettre repart d'un \\r)."""
    covered = glyphs.covered.get(style_name) if glyphs else None
    if covered is None or not _missing_glyph(char, covered):
        return ""
    return glyphs.enter


def _build_glyph_fallback(
    fonts_dir: str | Path | None,
    base: tuple[str, int, bool, bool],
    highlights: dict[str, tuple[str, int, bool, bool]],
) -> GlyphFallback | None:
    """`base` / `highlights[style]` = (font, size, bold, italic) tels qu'écrits
    dans les Styles. Un style dont la police est introuvable ou illisible est
    laissé tel quel (comportement d'avant)."""
    if fonts_dir is None:
        return None
    covered: dict[str, frozenset[int]] = {}
    leave: dict[str, str] = {}
    for style_name, (font, size, bold, italic) in highlights.items():
        path = resolve_font_path(font, fonts_dir)
        codepoints = font_codepoints(str(path)) if path is not None else None
        if codepoints is None:
            continue
        covered[style_name] = codepoints
        leave[style_name] = _font_tags(font, size, bold, italic)
    if not covered:
        return None
    return GlyphFallback(covered=covered, enter=_font_tags(*base), leave=leave)


# ── Étai de ligne ─────────────────────────────────────────────────────────────
# Avec \an8\pos(x, y), libass pose le HAUT de la boîte de ligne à y : la ligne
# de base tombe à y + la plus grande ascendante des polices présentes sur la
# ligne. Un mot surligné dans une police plus haute, un glyphe pris dans une
# police système ou un mot affiché seul (word_pop) déplaçaient donc la ligne de
# base, et l'interligne changeait d'un bloc à l'autre.
#
# L'étai est un caractère invisible et de largeur nulle (\fscx0), dans la
# police de base, à une taille dont l'ascendante dépasse celle de toute police
# de la ligne : c'est lui, et lui seul, qui fixe l'ascendante de CHAQUE ligne.
# On remonte \pos de la différence, et la ligne de base tombe toujours à
# line.y + ascendante de la base — exactement là où tombe une ligne sans
# surlignage. Rien à savoir du contenu de la ligne.

_STRUT_CHAR = "H"
# libass met une police à l'échelle pour que ascendante + descendante = taille :
# aucune police, même de repli, n'a une ascendante plus grande que sa taille.
# Il suffit donc que l'ascendante de l'étai dépasse la plus grande taille en
# jeu ; la marge couvre les arrondis et une police de base mal lue.
_STRUT_MARGIN = 1.25
# Plancher de la part d'ascendante : borne la taille de l'étai si la police de
# base annonce des métriques absurdes.
_STRUT_MIN_ASCENT_SHARE = 0.4


@dataclass(frozen=True)
class LineStrut:
    tags: str     # tags du caractère-étai (police de base, taille, largeur nulle, invisible)
    shift: float  # px à retrancher de line.y dans \pos : ascendante étai − ascendante base


def _build_strut(base_font: str, base_size: int, sizes: list[int], fonts_dir: str | Path | None) -> LineStrut:
    """`sizes` : toutes les tailles de police des Styles du fichier."""
    share = libass_ascent(base_font, base_size, fonts_dir) / base_size if base_size > 0 else 1.0
    strut_size = max(
        base_size,
        math.ceil(_STRUT_MARGIN * max([base_size, *sizes]) / max(share, _STRUT_MIN_ASCENT_SHARE)),
    )
    return LineStrut(
        # \rBase : la police de base même dans un événement de style Highlight.
        tags=rf"\rBase\fs{strut_size}\fscx0\fsp0\bord0\shad0\alpha&HFF&",
        shift=(strut_size - base_size) * share,
    )


def _line_open(x: int, y: int, effect_tags: str, strut: LineStrut) -> str:
    """Début du texte d'une ligne : position, étai, puis retour au style de
    l'événement (\\r) avec ses effets. `y` est line.y."""
    return (
        "{" + rf"\an8\pos({x},{_fmt_num(y - strut.shift)}){strut.tags}" + "}" + _STRUT_CHAR
        + "{" + rf"\r{effect_tags}" + "}"
    )


def _clean_keyword(word: str) -> str:
    return re.sub(r"[^\wÀ-ÿ]", "", word.lower())


def _highlight_keywords(config: RenderConfig) -> frozenset[str]:
    """Pre-build the normalized keyword set for highlight matching."""
    return frozenset(_clean_keyword(item) for item in config.highlight.keywords if item.strip())


def _should_highlight(word, config: RenderConfig, keywords: frozenset[str] | None = None) -> Optional[int]:
    """Returns highlight group (0-based) if word should be highlighted, else None."""
    if getattr(word, "highlight", False):
        return int(getattr(word, "highlight_group", 0))
    if keywords is None:
        keywords = _highlight_keywords(config)
    if _clean_keyword(word.word) in keywords:
        return 0
    return None


def _hl_style_for_group(group: int, config: RenderConfig) -> tuple[str, StyleConfig]:
    """Returns (ASS style name, StyleConfig) for the given highlight group."""
    if group >= 1 and config.highlight_style2 is not None:
        return "Highlight2", config.highlight_style2
    return "Highlight", config.highlight_style


def _hl_style_with_shadow(hl_style: StyleConfig, base_style: StyleConfig) -> StyleConfig:
    """Return hl_style, inheriting directional shadow settings from base_style
    when the highlight style has no shadow of its own (both shadow=0 and
    shadow_blur=0).  Only the directional shadow (distance + angle + colour) is
    inherited — NOT shadow_blur — so highlights with glow_intensity > 0 stay
    single-layer and remain sharp instead of getting a blurry ambient halo from
    the base style."""
    if hl_style.shadow == 0 and hl_style.shadow_blur == 0:
        return hl_style.model_copy(update={
            "shadow":       base_style.shadow,
            "shadow_color": base_style.shadow_color,
            "shadow_alpha": base_style.shadow_alpha,
            "shadow_angle": base_style.shadow_angle,
        })
    return hl_style


def _apply_transform(word: str, text_transform: str, strip_punct: bool = False) -> str:
    if strip_punct:
        word = re.sub(r"[.,;:!?]+$", "", word)
    if text_transform == 'upper': return word.upper()
    if text_transform == 'lower': return word.lower()
    if text_transform == 'title': return word.title()
    return word


# ── Passe « remplissage seul » (coup de pinceau) ─────────────────────────────
# Le trait de pinceau doit passer AU-DESSUS du halo d'ombre de son mot (sinon
# l'ombre floue le salit) mais SOUS les lettres. libass dessine remplissage,
# contour et ombre d'un événement d'un seul tenant : le texte est donc écrit
# normalement (avec ses effets), puis les traits par-dessus, puis une dernière
# passe qui redessine le remplissage de TOUS les mots, sans aucun effet, avec la
# même animation. Tous, et pas seulement les mots surlignés : un trait épais
# peut monter jusqu'aux lettres de la ligne du dessus, il ne doit jamais les
# cacher.

FILL_PASS = 2   # clé de couche de cette passe (les couches de texte sont 0 et 1)


def _base_pass_tags(config: RenderConfig, layer: int | None) -> str:
    """Tags d'effets du style Base dans la passe `layer`."""
    style = _style_for_layer(config.base_style, layer) if layer is not None else config.base_style
    return _style_effect_tags(style)


def _base_words_text(words, config: RenderConfig, layer: int | None = None, glyphs: GlyphFallback | None = None) -> str:
    """Build the inline ASS text for one line.
    \\r switches style only — never includes \\an as that is a line-level tag
    and repeating it inline causes libass to jump back to the anchor position.
    `layer` is None for single-layer mode, 0/1 for two-layer rendering, or
    FILL_PASS."""
    def _eff(style):
        s = _style_for_layer(style, layer) if layer is not None else style
        return _style_effect_tags(s)

    base_effects = _base_pass_tags(config, layer)
    hl_kw = _highlight_keywords(config)
    parts = []
    for w in words:
        hl_group = _should_highlight(w, config, hl_kw)
        if hl_group is not None:
            style_name, hl_style = _hl_style_for_group(hl_group, config)
            hl_style = _hl_style_with_shadow(hl_style, config.base_style)
            hl_effects = _eff(hl_style)
            text = _apply_transform(w.word, hl_style.text_transform)
            parts.append(
                rf"{{\r{style_name}{hl_effects}}}" + _hl_text(text, style_name, glyphs)
                + rf"{{\r{base_effects}}}"
            )
        else:
            text = _apply_transform(w.word, config.base_style.text_transform)
            parts.append(_escape_ass_text(text))
    return " ".join(parts)


def _base_words_text_appear(words, visible_up_to: int, config: RenderConfig, fade_in: bool = False, layer: int | None = None, glyphs: GlyphFallback | None = None) -> str:
    """Like _base_words_text but future words are fully transparent.
    Invisible words keep their real style so the line-box height is stable on
    every frame — otherwise a highlight word (different font size) would make
    the line jump when it first becomes visible.
    When fade_in=True the word at position visible_up_to fades its fill+outline
    over 60 ms relative to t=0 of the Dialogue event (which starts at word.start).
    Shadow (\\4a) is NOT masked so it appears immediately, avoiding the
    unreliable \\t(\\4a) animation in libass.
    `layer` mirrors the two-layer rendering used by _base_words_text:
    None = single-layer, 0 = shadow-blur halo, 1 = glow/outline.
    No \\an inside \\r resets — see _base_words_text."""
    def _eff(style):
        s = _style_for_layer(style, layer) if layer is not None else style
        return _style_effect_tags(s)

    base_effects = _base_pass_tags(config, layer)
    hl_kw = _highlight_keywords(config)
    parts = []
    for i, w in enumerate(words):
        hl_group = _should_highlight(w, config, hl_kw)
        if i > visible_up_to:
            # ── Future word — fully invisible, static (no \t() needed) ──────
            if hl_group is not None:
                style_name, hl_style = _hl_style_for_group(hl_group, config)
                hl_style = _hl_style_with_shadow(hl_style, config.base_style)
                hl_effects = _eff(hl_style)
                text = _apply_transform(w.word, hl_style.text_transform)
                parts.append(
                    rf"{{\r{style_name}{hl_effects}\1a&HFF&\3a&HFF&\4a&HFF&}}" + _hl_text(text, style_name, glyphs)
                    + rf"{{\r{base_effects}}}"
                )
            else:
                text = _apply_transform(w.word, config.base_style.text_transform)
                parts.append(
                    r"{\1a&HFF&\3a&HFF&\4a&HFF&}" + _escape_ass_text(text)
                    + rf"{{\r{base_effects}}}"
                )
        elif fade_in and i == visible_up_to:
            # ── Currently appearing word — 60 ms fade on fill+outline only ──
            # The Dialogue event starts at word.start so \t(0,60,...) aligns
            # exactly. \4a is NOT masked: shadow appears immediately.
            if hl_group is not None:
                style_name, hl_style = _hl_style_for_group(hl_group, config)
                hl_style = _hl_style_with_shadow(hl_style, config.base_style)
                eff_hl_s = _style_for_layer(hl_style, layer) if layer is not None else hl_style
                hl_effects = _style_effect_tags(eff_hl_s)
                a3 = _style_3a(eff_hl_s)
                fade_tag = rf"\1a&HFF&\3a&HFF&\t(0,60,\1a&H00&\3a{a3})"
                text = _apply_transform(w.word, hl_style.text_transform)
                parts.append(
                    rf"{{\r{style_name}{hl_effects}{fade_tag}}}" + _hl_text(text, style_name, glyphs)
                    + rf"{{\r{base_effects}}}"
                )
            else:
                eff_base_s = _style_for_layer(config.base_style, layer) if layer is not None else config.base_style
                a3 = _style_3a(eff_base_s)
                fade_tag = rf"\1a&HFF&\3a&HFF&\t(0,60,\1a&H00&\3a{a3})"
                text = _apply_transform(w.word, config.base_style.text_transform)
                parts.append(rf"{{{base_effects}{fade_tag}}}" + _escape_ass_text(text))
        else:
            # ── Past word — fully visible ────────────────────────────────────
            if hl_group is not None:
                style_name, hl_style = _hl_style_for_group(hl_group, config)
                hl_style = _hl_style_with_shadow(hl_style, config.base_style)
                hl_effects = _eff(hl_style)
                text = _apply_transform(w.word, hl_style.text_transform)
                parts.append(
                    rf"{{\r{style_name}{hl_effects}}}" + _hl_text(text, style_name, glyphs)
                    + rf"{{\r{base_effects}}}"
                )
            else:
                text = _apply_transform(w.word, config.base_style.text_transform)
                parts.append(_escape_ass_text(text))
    return " ".join(parts)


def _needs_two_layers(style) -> bool:
    """True when both glow and shadow_blur are active on the same style.
    Both effects compete for the single ASS border slot (\\bord/\\3c/\\blur),
    so they must be rendered on separate Layer-numbered Dialogue events."""
    has_blur = style.shadow_blur > 0
    return has_blur and (style.glow_intensity > 0 or style.outline > 0)


def _style_for_layer(style, layer: int):
    """Return a style copy with only the border effect relevant to `layer`.
    layer=0 → shadow-blur halo layer (suppress glow and hard outline)
    layer=1 → glow/outline layer (suppress shadow_blur so \\bord is free)
    For styles that only have one of the two effects the returned copy is
    identical to the original, so single-effect styles are handled correctly
    in two-layer mode without any special-casing.
    layer=FILL_PASS → fill only, every effect suppressed (cf. FILL_PASS)."""
    if layer == FILL_PASS:
        return style.model_copy(update={"glow_intensity": 0.0, "outline": 0.0, "shadow_blur": 0.0, "shadow": 0.0})
    if layer == 0:
        return style.model_copy(update={"glow_intensity": 0.0, "outline": 0.0})
    return style.model_copy(update={"shadow_blur": 0.0})


def _style_3a(style) -> str:
    """Return the correct \\3a (outline/border alpha) value for this style.
    Used to restore \\3a after a hide-and-reveal animation — must match exactly
    what _style_effect_tags sets so the shadow looks identical before and after."""
    if style.glow_intensity > 0:
        return "&H00&"          # glow border is always fully opaque
    if style.shadow_blur > 0:
        return f"&H{_alpha_to_ass(style.shadow_alpha)}&"  # blur halo alpha
    if style.outline > 0:
        return "&H00&"          # hard outline is opaque
    return "&HFF&"              # no border at all — transparent (irrelevant)


def _style_effect_tags(style) -> str:
    tags = ""
    has_glow = style.glow_intensity > 0
    has_offset = style.shadow > 0
    has_blur = style.shadow_blur > 0

    # ── Border layer: glow > shadow-blur halo > outline > nothing ──
    # When blur>0 we always render a blurred coloured border as a soft ambient
    # halo — regardless of whether there is also a directional offset.  With
    # offset=0 this gives a pure diffuse shadow; with offset>0 the border halo
    # combines naturally with the directional \xshad/\yshad component below.
    if has_glow:
        # Blurred coloured border = glow halo
        tags += rf"\bord{style.glow_intensity:.2f}"
        tags += rf"\3c{_hex_to_ass_tag_color(style.glow_color)}"
        tags += r"\3a&H00&"  # glow fully opaque
        tags += rf"\blur{min(1.5, max(0.6, style.glow_intensity * 0.55)):.2f}"
    elif has_blur:
        # Ambient shadow halo (works for distance=0 AND distance>0)
        tags += rf"\bord{style.shadow_blur:.2f}"
        tags += rf"\3c{_hex_to_ass_tag_color(style.shadow_color)}"
        tags += rf"\3a&H{_alpha_to_ass(style.shadow_alpha)}&"
        tags += rf"\blur{style.shadow_blur:.2f}"
    elif style.outline > 0:
        tags += rf"\bord{style.outline:.2f}"
        tags += rf"\3c{_hex_to_ass_tag_color(style.outline_color)}"
        tags += r"\3a&H00&"  # hard outline fully opaque
        tags += r"\blur0"
    else:
        tags += r"\bord0"

    # ── Shadow layer ──
    # When glow is active the border slot is already taken by the glow colour,
    # so a diffuse dark halo must come from the \4c shadow layer instead.
    # With \xshad0\yshad0 the shadow sits exactly behind the text; the glow's
    # own \blur diffuses it outward creating a dark depth halo behind the glow.
    # For a plain drop shadow (no glow) keep the classic \xshad\yshad approach.
    if has_glow and (has_blur or has_offset):
        if has_offset:
            radians = math.radians(style.shadow_angle)
            xshad = style.shadow * math.cos(radians)
            yshad = style.shadow * math.sin(radians)
            tags += rf"\xshad{xshad:.2f}\yshad{yshad:.2f}"
        else:
            tags += r"\xshad0\yshad0"
        tags += rf"\4c{_hex_to_ass_tag_color(style.shadow_color)}"
        tags += rf"\4a&H{_alpha_to_ass(style.shadow_alpha)}&"
    elif has_offset:
        radians = math.radians(style.shadow_angle)
        xshad = style.shadow * math.cos(radians)
        yshad = style.shadow * math.sin(radians)
        tags += rf"\xshad{xshad:.2f}\yshad{yshad:.2f}"
        tags += rf"\4c{_hex_to_ass_tag_color(style.shadow_color)}"
        tags += rf"\4a&H{_alpha_to_ass(style.shadow_alpha)}&"
        # Note: the ambient halo for shadow_blur is already handled by
        # \bord{shadow_blur}\blur{shadow_blur} in the border section above.
        # Do NOT add \be here — it would blur the entire text fill as well.
    else:
        tags += r"\xshad0\yshad0"

    return tags


def _animated_line_text(
    line_words,
    block_start: float,
    config: RenderConfig,
    preset: str,
    layer: int | None = None,
    glyphs: GlyphFallback | None = None,
) -> str:
    """Build inline ASS text for one line in 'reveal' (letter-by-letter) mode.

    Each letter starts fully hidden and pops in at its scheduled timestamp
    via \\t() with a 1 ms window.  The 'appear' preset is handled separately
    by _write_appear_base_events (per-step Dialogue events) so that \\4a is
    never animated through \\t(), sidestepping the libass reliability issue."""

    letter_by_letter = (preset == "reveal")
    fade_dur_ms = 60 if preset == "appear" else 1

    def _eff(style):
        """Return (filtered_style, effect_tags_str)."""
        s = _style_for_layer(style, layer) if layer is not None else style
        return s, _style_effect_tags(s)

    eff_base_s, base_effects = _eff(config.base_style)

    def _alpha_tag(delay_ms: int, eff_s, fade: int) -> str:
        """Return the hide-then-reveal alpha tags for a future element.
        Hides fill (\\1a), outline (\\3a) and shadow (\\4a) before the letter
        is due.  With a 1 ms reveal window the shadow artefact is imperceptible."""
        if delay_ms <= 0:
            return ""
        a3 = _style_3a(eff_s)
        return (
            rf"\1a&HFF&\3a&HFF&\4a&HFF&"
            rf"\t({delay_ms},{delay_ms + fade},\1a&H00&\3a{a3}\4a&H00&)"
        )

    hl_kw = _highlight_keywords(config)
    out: list[str] = []

    for wi, word in enumerate(line_words):
        word_delay_ms = max(0, int(round((word.start - block_start) * 1000)))
        hl_group = _should_highlight(word, config, hl_kw)

        if hl_group is not None:
            style_name, hl_style = _hl_style_for_group(hl_group, config)
            hl_style = _hl_style_with_shadow(hl_style, config.base_style)
            eff_hl_s, hl_effect_tags = _eff(hl_style)
        else:
            style_name = None
            eff_hl_s, hl_effect_tags = None, None

        # ── Space between words — appears with the first char/word that follows ─
        if wi > 0:
            space_alpha = _alpha_tag(word_delay_ms, eff_base_s, 1)
            out.append(rf"{{{base_effects}{space_alpha}}} ")

        if letter_by_letter:
            # ── Letter-by-letter typewriter (reveal) ─────────────────────────
            text_raw = _apply_transform(
                word.word,
                hl_style.text_transform if hl_group is not None else config.base_style.text_transform,
            )
            chars = list(text_raw)
            n = len(chars)
            word_dur = word.end - word.start

            for ci, char in enumerate(chars):
                t = word.start + word_dur * ci / max(n, 1)
                delay_ms = max(0, int(round((t - block_start) * 1000)))
                char_escaped = _escape_ass_text(char)

                if hl_group is not None:
                    alpha = _alpha_tag(delay_ms, eff_hl_s, 1)
                    fallback = _hl_char_tag(char, style_name, glyphs)
                    seg = rf"{{\r{style_name}{hl_effect_tags}{fallback}{alpha}}}{char_escaped}"
                    if ci == n - 1:
                        seg += rf"{{\r{base_effects}}}"
                    out.append(seg)
                else:
                    alpha = _alpha_tag(delay_ms, eff_base_s, 1)
                    out.append(rf"{{{base_effects}{alpha}}}{char_escaped}")
        else:
            # ── Word-by-word fade (appear) ────────────────────────────────────
            if hl_group is not None:
                alpha = _alpha_tag(word_delay_ms, eff_hl_s, fade_dur_ms)
                word_text = _hl_text(_apply_transform(word.word, hl_style.text_transform), style_name, glyphs)
                out.append(
                    rf"{{\r{style_name}{hl_effect_tags}{alpha}}}{word_text}"
                    rf"{{\r{base_effects}}}"
                )
            else:
                alpha = _alpha_tag(word_delay_ms, eff_base_s, fade_dur_ms)
                word_text = _escape_ass_text(_apply_transform(word.word, config.base_style.text_transform))
                out.append(rf"{{{base_effects}{alpha}}}{word_text}")

    return "".join(out)


def _word_pop_steps(block: SubtitleBlock) -> list[tuple[object, int, int, PositionedLine]]:
    """(word, start_cs, end_cs, line) of each word in word_pop: all the words of
    the block in chronological order, each one on screen until the next starts."""
    all_words = [
        (li, word)
        for li, line in enumerate(block.lines)
        for word in line.words
    ]
    steps = []
    for step, (li, word) in enumerate(all_words):
        start_cs = _to_cs_floor(word.start)
        if step + 1 < len(all_words):
            end_cs = _to_cs_floor(all_words[step + 1][1].start)
        else:
            end_cs = _to_cs_ceil(block.end)
        steps.append((word, start_cs, max(start_cs, end_cs), block.lines[li]))
    return steps


def _write_word_pop_events(
    content: list[str],
    block: SubtitleBlock,
    config: RenderConfig,
    use_two_layers: bool,
    layers_to_emit: list[int],
    strut: LineStrut,
    layer_base: int = 0,
    glyphs: GlyphFallback | None = None,
) -> None:
    """Word-pop: exactly ONE word visible at any given time, no fade.
    Each word gets its own Dialogue event that lasts until the next word starts.
    All words across all lines are treated as a flat chronological sequence.
    `layer_base` shifts the text layers up (above the background box and the
    brush strokes, when they are on)."""
    hl_kw = _highlight_keywords(config)
    for word, start_cs, end_cs, line in _word_pop_steps(block):
        ev_start = _ass_time_cs(start_cs)
        ev_end   = _ass_time_cs(end_cs)

        hl_group = _should_highlight(word, config, hl_kw)

        for lyr in layers_to_emit:
            lyr_key = lyr if use_two_layers else None

            if hl_group is not None:
                sname, hl_style = _hl_style_for_group(hl_group, config)
                hl_style = _hl_style_with_shadow(hl_style, config.base_style)
                eff_s = _style_for_layer(hl_style, lyr) if use_two_layers else hl_style
                etags = _style_effect_tags(eff_s)
                wtext = _hl_text(_apply_transform(word.word, hl_style.text_transform), sname, glyphs)
                opening = _line_open(line.center_x, line.y, etags, strut)
                content.append(f"Dialogue: {lyr + layer_base},{ev_start},{ev_end},{sname},,0,0,0,,{opening}{wtext}")
            else:
                eff_base = _style_for_layer(config.base_style, lyr) if use_two_layers else config.base_style
                etags = _style_effect_tags(eff_base)
                wtext = _escape_ass_text(_apply_transform(word.word, config.base_style.text_transform))
                opening = _line_open(line.center_x, line.y, etags, strut)
                content.append(f"Dialogue: {lyr + layer_base},{ev_start},{ev_end},Base,,0,0,0,,{opening}{wtext}")


# Minimum centiseconds the last step (= last word fully visible) must stay on screen.
# When the natural voice timing leaves less than this, all intermediate word-onset
# times are compressed proportionally so the last step gains enough reading room.
_MIN_LAST_WORD_CS = 30  # 0.3 s

# Minimum centiseconds between consecutive word onsets for a perceptible step.
# When the per-word average falls below this (e.g. because timecode realignment
# heavily compressed a window that Whisper had inflated with a trailing silence),
# all onsets are redistributed evenly, capped by _MAX_REDISTRIB_STEP_CS.
_MIN_STEP_CS = 10  # 100 ms per word minimum

# Maximum centiseconds per step during redistribution.
# Prevents inflated block_end (caused by the +1 s last-word cap applied by the
# web app on trailing-silence words) from spreading onsets over the full silence
# window — which would delay words by 0.5-1 s relative to actual speech timing.
_MAX_REDISTRIB_STEP_CS = 50  # 500 ms per word maximum


def _compute_step_pairs(
    all_words: list,   # list of (li, wi, word) tuples
    block_end_cs: int,
) -> list[tuple[int, int]]:
    """Return (start_cs, end_cs) for each word step.

    Normal path: respect natural onset timestamps, with a compression pass when
    the last word's screen time would be less than _MIN_LAST_WORD_CS.

    Compressed / degenerate path: when the average onset gap per word is less
    than _MIN_STEP_CS (e.g. Whisper inflated the last word's end with trailing
    silence and timecode realignment squashed all onsets into a tiny window),
    redistribute evenly over the full available block duration so each word
    gets at least _MIN_STEP_CS of screen time.

    Pairs where start_cs == end_cs are zero-duration and should be skipped
    by the caller."""
    n = len(all_words)
    if n == 0:
        return []

    onsets = [_to_cs_floor(all_words[i][2].start) for i in range(n)]
    first_cs = onsets[0]
    last_cs  = onsets[-1]
    natural_range = last_cs - first_cs
    avg_step = natural_range // n if n > 1 else natural_range

    # Compressed or degenerate timestamps: redistribute evenly so each word
    # gets at least _MIN_STEP_CS centiseconds before the next one appears.
    # Step is capped at _MAX_REDISTRIB_STEP_CS to avoid spreading onsets over
    # the block's trailing silence (the web app inflates block_end by up to +2 s
    # for the last word of each Whisper segment).
    if n > 1 and avg_step < _MIN_STEP_CS and block_end_cs > first_cs:
        available = max(0, block_end_cs - first_cs - _MIN_LAST_WORD_CS)
        step = max(_MIN_STEP_CS, min(_MAX_REDISTRIB_STEP_CS, available // (n - 1)))
        onsets = [first_cs + i * step for i in range(n)]
        last_cs = onsets[-1]
        natural_range = last_cs - first_cs

    natural_last_dur = block_end_cs - last_cs

    if natural_last_dur < _MIN_LAST_WORD_CS and n > 1:
        target_last = block_end_cs - _MIN_LAST_WORD_CS
        if natural_range > 0 and target_last > first_cs:
            scale = (target_last - first_cs) / natural_range
            onsets = [first_cs + int(round((s - first_cs) * scale)) for s in onsets]

    pairs: list[tuple[int, int]] = []
    for i in range(n):
        s = onsets[i]
        e = onsets[i + 1] if i + 1 < n else block_end_cs
        pairs.append((s, max(s, e)))
    return pairs


def _write_appear_base_events(content: list[str], block: SubtitleBlock, config: RenderConfig, block_end_cs: int, strut: LineStrut, use_two_layers: bool = False, layers_to_emit: list[int] | None = None, layer_base: int = 0, glyphs: GlyphFallback | None = None):
    """Word-pop appear — same multi-line structure as reveal mode.
    Supports two-layer rendering (layers_to_emit=[0,1]) so that shadow-blur
    halo (Layer 0) and glow (Layer 1) are emitted as separate Dialogue events,
    matching the behavior of the reveal and static presets.
    `layer_base` shifts the text layers up (1 when a background box sits on 0)."""
    if not block.lines:
        return
    if layers_to_emit is None:
        layers_to_emit = [0]
    all_words = [
        (li, wi, word)
        for li, line in enumerate(block.lines)
        for wi, word in enumerate(line.words)
    ]
    step_pairs = _compute_step_pairs(all_words, block_end_cs)
    for lyr in layers_to_emit:
        lyr_key = lyr if use_two_layers else None
        for step, ((start_cs, end_cs), (cur_li, cur_wi, _cur_word)) in enumerate(zip(step_pairs, all_words)):
            # Skip zero-duration steps — libass ignores them; the next valid step
            # shows all accumulated words, preserving the appear effect.
            if end_cs <= start_cs:
                continue
            ev_start = _ass_time_cs(start_cs)
            ev_end = _ass_time_cs(end_cs)
            for li, line in enumerate(block.lines):
                if not line.words:
                    continue
                if li < cur_li:
                    text = _base_words_text(line.words, config, layer=lyr_key, glyphs=glyphs)
                elif li == cur_li:
                    text = _base_words_text_appear(line.words, cur_wi, config, fade_in=True, layer=lyr_key, glyphs=glyphs)
                else:
                    text = _base_words_text_appear(line.words, -1, config, layer=lyr_key, glyphs=glyphs)
                opening = _line_open(line.center_x, line.y, _base_pass_tags(config, lyr_key), strut)
                content.append(f"Dialogue: {lyr + layer_base},{ev_start},{ev_end},Base,,0,0,0,,{opening}{text}")


# ── Background box ────────────────────────────────────────────────────────────
# One rounded rectangle per block, drawn as a vector shape (\p1) on Layer 0 —
# below every text layer — and fixed for the whole block whatever the
# animation. BorderStyle 3 is not used: it draws one square box per line
# (per event) and the alpha accumulates where the boxes overlap.

BOX_STYLE_NAME = "CaptionBox"
# Control-point distance (fraction of the radius) of a cubic Bézier that
# approximates a quarter circle.
_BEZIER_KAPPA = 0.5523


def _fmt_num(value: float) -> str:
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _rounded_rect_drawing(width: float, height: float, radius: float) -> str:
    """ASS drawing of a width×height rectangle with its top-left corner at the
    drawing origin and corners rounded by `radius` (clamped to half a side).
    The shape's bounding box is exactly [0, width]×[0, height], so \\an7\\pos
    places it at the right spot in libass and VSFilter alike."""
    w, h = width, height
    r = max(0.0, min(radius, w / 2, h / 2))
    f = _fmt_num
    if r <= 0:
        return f"m 0 0 l {f(w)} 0 {f(w)} {f(h)} 0 {f(h)}"
    c = r * (1 - _BEZIER_KAPPA)
    return " ".join([
        f"m {f(r)} 0",
        f"l {f(w - r)} 0",
        f"b {f(w - c)} 0 {f(w)} {f(c)} {f(w)} {f(r)}",
        f"l {f(w)} {f(h - r)}",
        f"b {f(w)} {f(h - c)} {f(w - c)} {f(h)} {f(w - r)} {f(h)}",
        f"l {f(r)} {f(h)}",
        f"b {f(c)} {f(h)} 0 {f(h - c)} 0 {f(h - r)}",
        f"l 0 {f(r)}",
        f"b 0 {f(c)} {f(c)} 0 {f(r)} 0",
    ])


@dataclass(frozen=True)
class WordSpan:
    """One word of a line as libass lays it out, in video px."""
    word: object             # PositionedWord
    style: str | None        # ASS style of a highlighted word (Highlight / Highlight2), None for Base
    x: float                 # start of the word's advance box, from the start of the line
    advance: float           # advance of the word, letter spacing after its last glyph included
    face: LibassFace


def _line_word_spans(
    line: PositionedLine,
    faces: dict[str, LibassFace],
    config: RenderConfig,
    keywords: frozenset[str],
) -> tuple[float, list[WordSpan]]:
    """(advance width of the line, its words). Width: sum of the advances of
    each word in its own style + Base-style spaces (spaces stay Base after the
    \\r resets) — the box libass centres with \\an8."""
    base_face = faces["Base"]
    width = 0.0
    spans: list[WordSpan] = []
    for index, word in enumerate(line.words):
        group = _should_highlight(word, config, keywords)
        style = _hl_style_for_group(group, config)[0] if group is not None else None
        face = faces[style] if style is not None else base_face
        if index > 0:
            width += base_face.advance(" ")
        advance = face.advance(_apply_transform(word.word, face.text_transform))
        spans.append(WordSpan(word=word, style=style, x=width, advance=advance, face=face))
        width += advance
    return width, spans


def _measure_line_for_box(
    line: PositionedLine,
    faces: dict[str, LibassFace],
    config: RenderConfig,
    keywords: frozenset[str],
) -> tuple[float, float, float, float] | None:
    """(advance width, trailing spacing, ink top, ink bottom) of one line as
    libass draws it, in video px — ink values are absolute y.

    Width: sum of the advances of each word in its own style + Base-style
    spaces (spaces stay Base after the \\r resets). libass centres this
    advance box, which includes the letter spacing added after the LAST glyph
    too: that trailing spacing is returned so the box can drop it on the right.
    Vertical: the strut pins the baseline of every line at line.y + the line
    ascender of the Base font (cf. LineStrut); the ink spans the reference
    glyphs of the fonts in the line."""
    if not line.words:
        return None
    base_face = faces["Base"]
    width, spans = _line_word_spans(line, faces, config, keywords)
    line_faces: list[LibassFace] = []
    for span in spans:
        if span.face not in line_faces:
            line_faces.append(span.face)
    baseline = line.y + base_face.ascent
    extents = [f.ink_extent() for f in line_faces]
    ink_top = baseline + min(top for top, _ in extents)
    ink_bottom = baseline + max(bottom for _, bottom in extents)
    return width, spans[-1].face.spacing, ink_top, ink_bottom


def _background_event(
    lines: list[PositionedLine],
    faces: dict[str, LibassFace],
    config: RenderConfig,
    keywords: frozenset[str],
    video_info: VideoInfo,
    start: str,
    end: str,
    center_x: int | None = None,
) -> str | None:
    """Dialogue event (Layer 0) of the rounded box wrapping every line of a
    block. `center_x` overrides line.center_x for the presets that centre
    differently (reveal uses the frame centre)."""
    bg = config.background
    measured = []
    for line in lines:
        metrics = _measure_line_for_box(line, faces, config, keywords)
        if metrics is not None:
            measured.append((line.center_x if center_x is None else center_x, *metrics))
    if not measured:
        return None

    scale = video_info.height / BACKGROUND_REFERENCE_HEIGHT
    pad_x = bg.padding_x * scale
    pad_y = bg.padding_y * scale
    x0 = round(min(cx - width / 2 for cx, width, _, _, _ in measured) - pad_x)
    x1 = round(max(cx + width / 2 - trailing for cx, width, trailing, _, _ in measured) + pad_x)
    y0 = round(min(top for _, _, _, top, _ in measured) - pad_y)
    y1 = round(max(bottom for _, _, _, _, bottom in measured) + pad_y)
    if x1 <= x0 or y1 <= y0:
        return None

    drawing = _rounded_rect_drawing(x1 - x0, y1 - y0, bg.radius * scale)
    tag = (
        rf"\an7\pos({x0},{y0})\bord0\shad0\blur0\be0"
        rf"\1c{_hex_to_ass_tag_color(bg.color)}\1a&H{_alpha_to_ass(bg.opacity)}&\p1"
    )
    return f"Dialogue: 0,{start},{end},{BOX_STYLE_NAME},,0,0,0,,{{{tag}}}{drawing}{{\\p0}}"


# ── Coup de pinceau derrière les mots surlignés ──────────────────────────────
# Un aplat net derrière chaque mot surligné, comme un coup de surligneur donné
# de gauche à droite en montant un peu. Proportions relevées sur l'exemple de
# la DA Casora, en hauteurs d'x (hauteur des minuscules du mot) :
#   - tout le trait monte vers la droite d'environ 5° : bord haut ET bord bas ;
#   - il démarre fin à gauche, s'épaissit (≈ 1,9 x un peu après le milieu) et
#     finit par un bout plein et rond à droite ;
#   - il couvre tout le corps du mot : de sous la ligne de base jusqu'au haut
#     des minuscules à gauche, un peu au-dessus à droite ;
#   - il commence un peu après le début du mot et finit un peu avant sa fin ;
#   - bords nets (l'anticrénelage seul) et aplat opaque par défaut.
# Dessin vectoriel (\p1) au-dessus du texte et de ses ombres, sous la passe
# remplissage (cf. FILL_PASS) ; il suit l'animation de son mot :
#   none     : tout le bloc ;
#   appear   : apparaît avec le mot (même fondu de 60 ms) ;
#   reveal   : se peint de gauche à droite pendant que les lettres s'écrivent
#              (\clip animé par \t) ;
#   word_pop : seulement pendant que le mot est affiché, centré comme lui.
# Polyligne dense plutôt que courbes de Bézier : sa boîte englobante est
# exactement celle des points, donc \an7\pos le place sans ambiguïté.

BRUSH_STYLE_NAME = "CaptionBrush"
_BRUSH_THICKNESS = 1.9    # épaisseur au milieu du trait, en hauteurs d'x
_BRUSH_CENTER = 0.70      # milieu du trait au-dessus de la ligne de base, en hauteurs d'x
_BRUSH_SLOPE = 0.09       # montée du trait par px de longueur (≈ 5°)
_BRUSH_RISE_MAX = 0.9     # montée totale maximale, en hauteurs d'x
_BRUSH_INSET_LEFT = 0.25  # le trait commence après le début du mot, en hauteurs d'x
_BRUSH_INSET_RIGHT = 0.15 # … et finit avant sa fin
_BRUSH_MIN_LENGTH = 2.6   # longueur minimale (mots très courts), en hauteurs d'x
_BRUSH_PEAK = 0.55        # endroit le plus épais, en part de la longueur
_BRUSH_TAPER_LEFT = 2.5   # profil d'épaisseur à gauche : 2 = ellipse (bout effilé)
_BRUSH_TAPER_RIGHT = 3.5  # … à droite : plus grand = bout plus plein
_BRUSH_BLUR = 0.8         # flou des bords, en px : l'anticrénelage seul, comme un surligneur
_BRUSH_POINTS = 48        # points par bord
_TRAILING_PUNCT = ".,;:!?…»”)]\"'"
_LEADING_PUNCT = "«“([\"'"


def _brush_outline(length: float, x_height: float, seed: int) -> list[tuple[float, float]]:
    """Contour fermé d'un coup de pinceau long de `length` px : x de 0 à
    `length`, y vers le bas depuis la ligne de base (négatif au-dessus). Bord
    haut de gauche à droite, puis bord bas de droite à gauche. `seed` fait
    varier un peu l'ondulation des bords d'un mot à l'autre."""
    length, xh = max(length, 1.0), max(x_height, 1.0)
    rise = min(_BRUSH_RISE_MAX * xh, _BRUSH_SLOPE * length)
    half = _BRUSH_THICKNESS * xh / 2
    phase_top = (seed % 997) / 997 * 2 * math.pi
    phase_bottom = (seed % 773) / 773 * 2 * math.pi

    def edges(u: float) -> tuple[float, float]:
        centre = -(_BRUSH_CENTER * xh + rise * (u - 0.5))      # monte vers la droite
        if u < _BRUSH_PEAK:
            t, n = (_BRUSH_PEAK - u) / _BRUSH_PEAK, _BRUSH_TAPER_LEFT
        else:
            t, n = (u - _BRUSH_PEAK) / (1 - _BRUSH_PEAK), _BRUSH_TAPER_RIGHT
        profile = max(0.0, 1 - t ** n) ** (1 / n)
        wobble = math.sin(math.pi * u)                         # bords un peu irréguliers, pas aux bouts
        top = centre - half * profile + 0.04 * half * math.sin(3 * math.pi * u + phase_top) * wobble
        bottom = centre + half * profile + 0.03 * half * math.sin(2 * math.pi * u + phase_bottom) * wobble
        return top, bottom

    # Points resserrés aux deux bouts, là où le contour tourne.
    us = [(1 - math.cos(math.pi * i / _BRUSH_POINTS)) / 2 for i in range(_BRUSH_POINTS + 1)]
    top = [(u * length, edges(u)[0]) for u in us]
    bottom = [(u * length, edges(u)[1]) for u in reversed(us[1:-1])]
    return top + bottom


def _brush_drawing(points: list[tuple[float, float]]) -> tuple[float, float, str]:
    """(min x, min y, dessin ASS) : le dessin est ramené pour que sa boîte
    englobante commence en (0, 0)."""
    min_x = min(x for x, _ in points)
    min_y = min(y for _, y in points)
    f = _fmt_num
    coords = [f"{f(x - min_x)} {f(y - min_y)}" for x, y in points]
    return min_x, min_y, f"m {coords[0]} l " + " ".join(coords[1:])


@dataclass(frozen=True)
class BrushStroke:
    words: tuple        # PositionedWord sous le trait (plusieurs mots surlignés qui se suivent)
    cuts: tuple         # x où s'arrête la part de chaque mot (le dernier = right), pour les \clip
    x: float            # coin haut-gauche du dessin (\an7\pos)
    y: float
    drawing: str
    left: float         # étendue du trait
    right: float
    top: float
    bottom: float
    blur: float


def _brush_targets(config: RenderConfig) -> frozenset[str]:
    targets = set()
    if config.brush.highlight:
        targets.add("Highlight")
    if config.brush.highlight2:
        targets.add("Highlight2")
    return frozenset(targets)


def _brush_stroke(spans: list[WordSpan], line_left: float, baseline: float) -> BrushStroke | None:
    """Un seul trait derrière des mots qui se suivent sur la ligne (même style),
    dont les boîtes d'avance commencent à `line_left + span.x`."""
    first, last = spans[0], spans[-1]
    face = last.face
    text = _apply_transform(last.word.word, face.text_transform)
    core = text.rstrip(_TRAILING_PUNCT) or text   # ni sous la ponctuation finale…
    ink_width = face.advance(core) - face.spacing
    if ink_width <= 0 and len(spans) == 1:
        return None
    x_height = max(1.0, face.body_height())
    first_text = _apply_transform(first.word.word, first.face.text_transform)
    lead = first_text[: len(first_text) - len(first_text.lstrip(_LEADING_PUNCT))]
    start = line_left + first.x   # … ni sous la ponctuation d'ouverture
    if lead and lead != first_text:
        start += first.face.advance(lead)
    end = line_left + last.x + max(0.0, ink_width)
    left = start + _BRUSH_INSET_LEFT * x_height
    right = end - _BRUSH_INSET_RIGHT * x_height
    min_length = _BRUSH_MIN_LENGTH * x_height
    if right - left < min_length:   # mot très court : trait centré sur le mot
        middle = (start + end) / 2
        left, right = middle - min_length / 2, middle + min_length / 2
    seed = zlib.crc32(" ".join(s.word.word for s in spans).encode("utf-8"))
    points = [(left + x, baseline + y) for x, y in _brush_outline(right - left, x_height, seed)]
    min_x, min_y, drawing = _brush_drawing(points)
    cuts = tuple(line_left + s.x + s.advance for s in spans[:-1]) + (right,)
    return BrushStroke(
        words=tuple(s.word for s in spans), cuts=cuts, x=min_x, y=min_y, drawing=drawing,
        left=left, right=right, top=min_y, bottom=max(y for _, y in points),
        blur=_BRUSH_BLUR,
    )


def _brush_strokes(
    line: PositionedLine,
    faces: dict[str, LibassFace],
    config: RenderConfig,
    keywords: frozenset[str],
    center_x: int,
    word_pop: bool = False,
) -> list[BrushStroke]:
    """Traits d'une ligne centrée sur `center_x` : un par suite de mots
    surlignés du même style. En word_pop, chaque mot est affiché seul : un
    trait par mot, centré sur `center_x` comme lui."""
    if not line.words:
        return []
    targets = _brush_targets(config)
    width, spans = _line_word_spans(line, faces, config, keywords)
    baseline = line.y + faces["Base"].ascent
    if word_pop:
        runs = [[span] for span in spans if span.style in targets]
        lefts = [center_x - run[0].advance / 2 - run[0].x for run in runs]
    else:
        runs = []
        for index, span in enumerate(spans):
            if span.style not in targets:
                continue
            if runs and spans[index - 1] is runs[-1][-1] and runs[-1][-1].style == span.style:
                runs[-1].append(span)
            else:
                runs.append([span])
        lefts = [center_x - width / 2] * len(runs)
    strokes = [_brush_stroke(run, line_left, baseline) for run, line_left in zip(runs, lefts)]
    return [stroke for stroke in strokes if stroke is not None]


def _brush_event(stroke: BrushStroke, config: RenderConfig, layer: int, start: str, end: str, extra: str = "") -> str:
    brush = config.brush
    tag = (
        rf"\an7\pos({_fmt_num(stroke.x)},{_fmt_num(stroke.y)})\bord0\shad0\be0\blur{_fmt_num(stroke.blur)}"
        rf"\1c{_hex_to_ass_tag_color(brush.color)}\1a&H{_alpha_to_ass(brush.opacity)}&{extra}\p1"
    )
    return f"Dialogue: {layer},{start},{end},{BRUSH_STYLE_NAME},,0,0,0,,{{{tag}}}{stroke.drawing}{{\\p0}}"


def _clip_box(stroke: BrushStroke) -> tuple[int, int, int, int, list[int]]:
    """(x0, y0, x1, y1, bords droits de la part de chaque mot) du \\clip d'un trait."""
    margin = 3 * stroke.blur
    x0 = math.floor(stroke.left - margin)
    y0 = math.floor(stroke.top - margin)
    y1 = math.ceil(stroke.bottom + margin)
    edges = [math.ceil(cut) for cut in stroke.cuts[:-1]] + [math.ceil(stroke.right + margin)]
    return x0, y0, edges[-1], y1, edges


def _reveal_clip(stroke: BrushStroke, windows_ms: list[tuple[int, int]]) -> str:
    """\\clip qui peint le trait de gauche à droite : la part de chaque mot
    pendant que ses lettres s'écrivent (`windows_ms`, une fenêtre par mot)."""
    x0, y0, _x1, y1, edges = _clip_box(stroke)
    tags = [rf"\clip({x0},{y0},{x0},{y1})"]
    for (delay_ms, end_ms), edge in zip(windows_ms, edges):
        tags.append(rf"\t({delay_ms},{max(end_ms, delay_ms + 1)},\clip({x0},{y0},{edge},{y1}))")
    return "".join(tags)


def _appear_clip(stroke: BrushStroke, delays_ms: list[int]) -> str:
    """\\clip qui allonge le trait à chaque mot qui apparaît (`delays_ms` : début
    de l'étape de chaque mot, depuis le début de l'événement). Vide pour un mot seul."""
    if len(stroke.words) < 2:
        return ""
    x0, y0, _x1, y1, edges = _clip_box(stroke)
    tags = [rf"\clip({x0},{y0},{edges[0]},{y1})"]
    for delay_ms, edge in zip(delays_ms[1:], edges[1:]):
        tags.append(rf"\t({delay_ms},{delay_ms + 1},\clip({x0},{y0},{edge},{y1}))")
    return "".join(tags)


def _write_brush_events(
    content: list[str],
    block: SubtitleBlock,
    faces: dict[str, LibassFace],
    config: RenderConfig,
    keywords: frozenset[str],
    video_info: VideoInfo,
    layer: int,
    preset: str,
    block_start_cs: int,
    block_end_cs: int,
    reveal_origin: float,
) -> None:
    """Traits du bloc, avec le timing de l'animation `preset` (cf. plus haut).
    `reveal_origin` : l'instant (s) d'où le reveal compte les délais des
    lettres — le même que le texte."""
    start, end = _ass_time_cs(block_start_cs), _ass_time_cs(block_end_cs)
    if preset == "word_pop":
        for word, start_cs, end_cs, line in _word_pop_steps(block):
            if end_cs <= start_cs:
                continue
            for stroke in _brush_strokes(line, faces, config, keywords, line.center_x, word_pop=True):
                if stroke.words[0] is word:
                    content.append(_brush_event(stroke, config, layer, _ass_time_cs(start_cs), _ass_time_cs(end_cs)))
        return

    if preset == "appear":
        all_words = [(li, wi, w) for li, line in enumerate(block.lines) for wi, w in enumerate(line.words)]
        step_start = {
            id(w): start_cs
            for (start_cs, _end_cs), (_li, _wi, w) in zip(_compute_step_pairs(all_words, block_end_cs), all_words)
        }
        fade = rf"\1a&HFF&\t(0,60,\1a&H{_alpha_to_ass(config.brush.opacity)}&)"
        for line in block.lines:
            for stroke in _brush_strokes(line, faces, config, keywords, line.center_x):
                starts = [step_start.get(id(w), block_start_cs) for w in stroke.words]
                if block_end_cs <= starts[0]:
                    continue
                clip = _appear_clip(stroke, [(s - starts[0]) * 10 for s in starts])
                content.append(_brush_event(stroke, config, layer, _ass_time_cs(starts[0]), end, fade + clip))
        return

    if preset == "reveal":
        center_x = video_info.width // 2
        for line in block.lines:
            for stroke in _brush_strokes(line, faces, config, keywords, center_x):
                windows = [
                    (max(0, int(round((w.start - reveal_origin) * 1000))), max(0, int(round((w.end - reveal_origin) * 1000))))
                    for w in stroke.words
                ]
                content.append(_brush_event(stroke, config, layer, start, end, _reveal_clip(stroke, windows)))
        return

    for line in block.lines:
        for stroke in _brush_strokes(line, faces, config, keywords, line.center_x):
            content.append(_brush_event(stroke, config, layer, start, end))


def _style_line(
    name: str,
    font: str,
    size: int,
    color: str,
    outline_color: str,
    back_color: str,
    outline: float,
    shadow: int,
    bold: bool,
    italic: bool,
    spacing: float = 0.0,
) -> str:
    bold_value = -1 if bold else 0
    italic_value = -1 if italic else 0
    return (
        f"Style: {name},{font},{size},{color},&H00000000,{outline_color},{back_color},"
        f"{bold_value},{italic_value},0,0,100,100,{spacing:.1f},0,1,{outline:.1f},{shadow},8,10,10,10,1"
    )


def write_ass_file(
    output_path: str | Path,
    blocks: list[SubtitleBlock],
    config: RenderConfig,
    video_info: VideoInfo,
    fonts_dir: str | Path | None = None,
) -> Path:
    """`fonts_dir` is required when config.background or config.brush is
    enabled: the box and the brush strokes are measured from the font files at
    libass's scale. It should always be given: the line strut reads the base
    font's ascender from it (a typical value is assumed otherwise — the line
    pitch stays constant, the block may sit a few px off)."""
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    background_on = config.background.enabled
    if background_on and fonts_dir is None:
        raise ValueError("write_ass_file: fonts_dir is required to measure the background box")
    brush_on = config.brush.enabled and bool(_brush_targets(config))
    if brush_on and fonts_dir is None:
        raise ValueError("write_ass_file: fonts_dir is required to measure the brush strokes")

    base_style = config.base_style
    base_size = int(video_info.height * base_style.size_ratio)
    highlight_size = int(video_info.height * config.highlight_style.size_ratio)

    # Détection CJK : si au moins un mot contient des caractères CJK, on force
    # "Noto Sans SC" comme Fontname sur TOUS les Styles. Sinon les fonts custom
    # (Playfair, Geist…) renvoient des tofu carrés car elles n'ont aucun glyph
    # CJK et le fallback automatique libass est trop incertain en pratique.
    cjk_mode = _blocks_contain_cjk(blocks)
    base_font = CJK_FALLBACK_FONT if cjk_mode else base_style.font
    hl_font = CJK_FALLBACK_FONT if cjk_mode else config.highlight_style.font

    content: list[str] = []
    content.append("[Script Info]")
    content.append("ScriptType: v4.00+")
    content.append("WrapStyle: 2")
    content.append("ScaledBorderAndShadow: yes")
    content.append(f"PlayResX: {video_info.width}")
    content.append(f"PlayResY: {video_info.height}")
    content.append("")
    content.append("[V4+ Styles]")
    content.append(
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,"
        "StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding"
    )
    content.append(
        _style_line(
            name="Base",
            font=base_font,
            size=base_size,
            color=_hex_to_ass_color(base_style.color),
            outline_color=_hex_to_ass_color(base_style.glow_color),
            back_color=f"&H{_alpha_to_ass(base_style.shadow_alpha)}{_hex_to_bgr6(base_style.shadow_color)}",
            outline=0,
            shadow=0,
            bold=base_style.bold,
            italic=base_style.italic,
            spacing=base_style.spacing,
        )
    )
    content.append(
        _style_line(
            name="Highlight",
            font=hl_font,
            size=highlight_size,
            color=_hex_to_ass_color(config.highlight_style.color),
            outline_color=_hex_to_ass_color(config.highlight_style.glow_color),
            back_color=f"&H{_alpha_to_ass(config.highlight_style.shadow_alpha)}{_hex_to_bgr6(config.highlight_style.shadow_color)}",
            outline=0,
            shadow=0,
            bold=config.highlight_style.bold,
            italic=config.highlight_style.italic,
            spacing=config.highlight_style.spacing,
        )
    )
    if config.highlight_style2 is not None:
        hl2 = config.highlight_style2
        hl2_size = int(video_info.height * hl2.size_ratio)
        hl2_font = CJK_FALLBACK_FONT if cjk_mode else hl2.font
        content.append(
            _style_line(
                name="Highlight2",
                font=hl2_font,
                size=hl2_size,
                color=_hex_to_ass_color(hl2.color),
                outline_color=_hex_to_ass_color(hl2.glow_color),
                back_color=f"&H{_alpha_to_ass(hl2.shadow_alpha)}{_hex_to_bgr6(hl2.shadow_color)}",
                outline=0,
                shadow=0,
                bold=hl2.bold,
                italic=hl2.italic,
                spacing=hl2.spacing,
            )
        )
    if background_on:
        bg = config.background
        content.append(
            _style_line(
                name=BOX_STYLE_NAME,
                font=base_font,
                size=base_size,
                color=f"&H{_alpha_to_ass(bg.opacity)}{_hex_to_bgr6(bg.color)}",
                outline_color="&H00000000",
                back_color="&H00000000",
                outline=0,
                shadow=0,
                bold=False,
                italic=False,
                spacing=0.0,
            )
        )
    if brush_on:
        brush = config.brush
        content.append(
            _style_line(
                name=BRUSH_STYLE_NAME,
                font=base_font,
                size=base_size,
                color=f"&H{_alpha_to_ass(brush.opacity)}{_hex_to_bgr6(brush.color)}",
                outline_color="&H00000000",
                back_color="&H00000000",
                outline=0,
                shadow=0,
                bold=False,
                italic=False,
                spacing=0.0,
            )
        )
    content.append("")
    content.append("[Events]")
    content.append("Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text")

    # Caractères absents d'une police de highlight (« ² » d'un script…) :
    # rendus dans la police et à la taille de la base, cf. GlyphFallback.
    hl_fonts: dict[str, tuple[str, int, bool, bool]] = {
        "Highlight": (hl_font, highlight_size, config.highlight_style.bold, config.highlight_style.italic),
    }
    if config.highlight_style2 is not None:
        hl_fonts["Highlight2"] = (hl2_font, hl2_size, hl2.bold, hl2.italic)
    glyphs = _build_glyph_fallback(
        fonts_dir, (base_font, base_size, base_style.bold, base_style.italic), hl_fonts,
    )
    # Étai : fixe la ligne de base de chaque ligne, cf. LineStrut.
    strut = _build_strut(base_font, base_size, [size for _font, size, _b, _i in hl_fonts.values()], fonts_dir)

    # Strip trailing punctuation from displayed words if requested.
    # Width measurement in layout.py is already done at this point, so the tiny
    # visual difference from removing a trailing period is acceptable.
    if config.strip_punctuation:
        _punct_re = re.compile(r"[.,;:!?]+$")
        for _blk in blocks:
            for _ln in _blk.lines:
                for _pw in _ln.words:
                    _pw.word = _punct_re.sub("", _pw.word) or _pw.word

    preset = config.animation.preset
    animated = preset in ("reveal", "appear")
    word_pop = preset == "word_pop"

    # Two-layer rendering: when a style has both glow AND shadow_blur active,
    # they both compete for the single ASS border slot.  We resolve this by
    # emitting two Dialogue events per line — Layer 0 carries the shadow-blur
    # border and Layer 1 carries the glow border.  libass composites them in
    # order so the glow sits on top of the shadow halo, exactly as intended.
    # We also check post-inheritance styles: _hl_style_with_shadow can give a
    # highlight glow_intensity>0 AND an inherited shadow_blur>0, which requires
    # two-layer rendering even if the original highlight_style had shadow_blur=0.
    _hl_eff = _hl_style_with_shadow(config.highlight_style, config.base_style)
    _styles_in_use = [config.base_style, config.highlight_style, _hl_eff]
    if config.highlight_style2 is not None:
        _hl2_eff = _hl_style_with_shadow(config.highlight_style2, config.base_style)
        _styles_in_use.extend([config.highlight_style2, _hl2_eff])
    use_two_layers = any(_needs_two_layers(s) for s in _styles_in_use)
    layers_to_emit = [0, 1] if use_two_layers else [0]

    # Background box: Layer 0 belongs to it, text layers move up by one.
    # When it is off, layer_base = 0 and the output is unchanged.
    # Brush strokes: on the layer above the text (above the shadow halos of
    # their words), then the fill-only pass of the brushed words on top of
    # them (cf. FILL_PASS). Nothing changes below when the brush is off.
    layer_base = 1 if background_on else 0
    brush_layer = layer_base + len(layers_to_emit)
    fill_layer = brush_layer + 1
    # (event layer, layer key) of each text pass: the normal ones, then the
    # fill-only pass when the brush is on.
    text_passes = [(lyr + layer_base, lyr if use_two_layers else None) for lyr in layers_to_emit]
    if brush_on:
        text_passes.append((fill_layer, FILL_PASS))
    box_faces: dict[str, LibassFace] = {}
    box_keywords: frozenset[str] = frozenset()
    if background_on or brush_on:
        box_faces["Base"] = load_libass_face(
            base_font, base_size, fonts_dir, base_style.spacing, base_style.text_transform,
        )
        box_faces["Highlight"] = load_libass_face(
            hl_font, highlight_size, fonts_dir,
            config.highlight_style.spacing, config.highlight_style.text_transform,
        )
        if config.highlight_style2 is not None:
            hl2 = config.highlight_style2
            box_faces["Highlight2"] = load_libass_face(
                CJK_FALLBACK_FONT if cjk_mode else hl2.font,
                int(video_info.height * hl2.size_ratio), fonts_dir, hl2.spacing, hl2.text_transform,
            )
        box_keywords = _highlight_keywords(config)

    # Fin de bloc : on respecte le timecode déclaré par l'utilisateur (block.end
    # = fin du dernier mot après realignSegment). Pas de queue de lecture ajoutée
    # — l'utilisateur a posé les timecodes, on ne déborde pas.
    # Le MIN_BLOCK_DUR_CS reste comme filet anti-flash uniquement.
    MIN_BLOCK_DUR_CS = 30   # durée minimale anti-flash d'un bloc (0.3 s)
    INTER_BLOCK_GAP_CS = 5  # gap minimal à laisser entre deux blocs (50 ms)

    for index, block in enumerate(blocks):
        block_start_cs = _to_cs_floor(block.start)
        natural_end_cs = _to_cs_ceil(block.end)

        # Fin = timecode déclaré, avec juste le filet anti-flash
        target_end_cs = max(
            natural_end_cs,
            block_start_cs + MIN_BLOCK_DUR_CS,
        )

        # Limiter pour ne pas empiéter sur le bloc suivant
        if index + 1 < len(blocks):
            next_start_cs = _to_cs_floor(blocks[index + 1].start)
            cap_cs = max(block_start_cs, next_start_cs - INTER_BLOCK_GAP_CS)
            target_end_cs = min(target_end_cs, cap_cs)

        block_end_cs = max(block_start_cs, target_end_cs)
        block_start = _ass_time_cs(block_start_cs)
        block_end = _ass_time_cs(block_end_cs)
        effective_end = block_end_cs / 100.0
        effective_block = SubtitleBlock(start=block.start, end=effective_end, lines=block.lines)

        if background_on and block_end_cs > block_start_cs:
            # One box per block, for the block's whole duration — words that
            # appear one by one (appear / reveal / word_pop) do not resize it.
            box_event = _background_event(
                effective_block.lines, box_faces, config, box_keywords, video_info,
                block_start, block_end,
                center_x=video_info.width // 2 if preset == "reveal" else None,
            )
            if box_event is not None:
                content.append(box_event)

        if brush_on and block_end_cs > block_start_cs:
            # Strokes under the highlighted words, timed like their word.
            _write_brush_events(
                content, effective_block, box_faces, config, box_keywords, video_info,
                brush_layer, preset, block_start_cs, block_end_cs, reveal_origin=block.start,
            )

        if word_pop:
            # ── Word-pop: one word visible at a time, instant switch ──────────
            _write_word_pop_events(content, effective_block, config, use_two_layers, layers_to_emit, strut, layer_base, glyphs)
            if brush_on:
                _write_word_pop_events(content, effective_block, config, True, [FILL_PASS], strut, fill_layer - FILL_PASS, glyphs)
        elif animated:
            if preset == "appear":
                # ── Appear: one Dialogue per line per word-step ───────────────
                # Per-step events allow static \4a masking for future words so
                # libass \t(\4a) issues are bypassed entirely.
                _write_appear_base_events(content, effective_block, config, block_end_cs, strut, use_two_layers, layers_to_emit, layer_base, glyphs)
                if brush_on:
                    _write_appear_base_events(content, effective_block, config, block_end_cs, strut, True, [FILL_PASS], fill_layer - FILL_PASS, glyphs)
            else:
                # ── Reveal: letter-by-letter via \t() in one Dialogue per line ─
                center_x = video_info.width // 2
                for event_layer, lyr_key in text_passes:
                    for line in effective_block.lines:
                        if not line.words:
                            continue
                        opening = _line_open(center_x, line.y, _base_pass_tags(config, lyr_key), strut)
                        text = _animated_line_text(line.words, block.start, config, preset, layer=lyr_key, glyphs=glyphs)
                        content.append(f"Dialogue: {event_layer},{block_start},{block_end},Base,,0,0,0,,{opening}{text}")
        else:
            # ── Static (none) — one event per line ───────────────────────────
            for event_layer, lyr_key in text_passes:
                for line in effective_block.lines:
                    text = _base_words_text(line.words, config, layer=lyr_key, glyphs=glyphs)
                    opening = _line_open(line.center_x, line.y, _base_pass_tags(config, lyr_key), strut)
                    content.append(f"Dialogue: {event_layer},{block_start},{block_end},Base,,0,0,0,,{opening}{text}")

    output_path.write_text("\n".join(content), encoding="utf-8")
    return output_path
