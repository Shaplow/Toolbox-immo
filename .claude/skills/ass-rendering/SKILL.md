---
name: ass-rendering
description: Diagnose and fix ASS subtitle file generation for captions rendering. Use when a task touches ass_writer.py, layout.py, line spacing, shadow rendering, glow effects, animation presets (appear/reveal/word_pop), highlight style inheritance, libass quirks, or visual output that does not match the expected captions style.
---

# ASS Rendering

Use this skill when the task involves the ASS subtitle generation layer: visual bugs (spacing, shadows, effects), animation preset behavior, highlight styling, or libass-specific quirks. This layer is entirely inside `render-engine/engine/`.

It is **not** the same as the captions orchestration layer (jobs, RunPod, R2). For those, use the `captions-transcription` skill.

## Key Files

| File | Role |
|---|---|
| `render-engine/engine/ass_writer.py` | Generates the `.ass` file from layout blocks + config |
| `render-engine/engine/layout.py` | Font metrics, block splitting, line positioning |
| `render-engine/engine/models.py` | `StyleConfig`, `RenderConfig`, `LayoutConfig`, `AnimationConfig` |
| `render-engine/engine/render.py` | Entry point — calls layout then `write_ass_file()`, then FFmpeg subtitle filter |
| `render-engine/engine/fonts.py` | Font path resolution for PIL measurement |
| `render-engine/engine/libass_metrics.py` | Font metrics at libass's real scale (OS/2 win metrics) — used by the background box |

> `_resolve_captions_engine()` in `app.py` always returns `"ass"`. No other captions engine is active or present in the repo.

## Config Model Quick Reference

**`LayoutConfig`** (inside `RenderConfig.layout`):
- `anchor`: `"bottom"` / `"center"` / `"top"` — where the block attaches
- `max_lines`: 1–5 lines per block
- `line_gap_ratio`: extra gap between lines as a ratio of the base font's ink height (default 0.22) — the baseline pitch is constant, see « Line Spacing and Layout »
- `line_height_mode`: accepted but not read by the layout (no effect)
- `vertical_offset`: fractional offset from anchor (–0.5 → +0.5 of video height)
- `safe_area`: per-side safe zone (ratios)

**`StyleConfig`** (used for `base_style`, `highlight_style`, `highlight_style2`):
- `size_ratio`: font size as fraction of video height
- `shadow`: directional shadow distance (pixels at `PlayResY`)
- `shadow_angle`: angle in degrees (90° = straight down)
- `shadow_blur`: radius for soft ambient halo via `\bord`+`\blur`
- `shadow_alpha`: opacity 0–1 (converted to inverted ASS alpha)
- `shadow_color`: hex color
- `glow_intensity`: border size for coloured glow halo
- `glow_color`: hex color
- `outline`: hard outline width (no blur)
- `outline_color`: hex color
- `spacing`: letter spacing (passed directly to ASS `Spacing` field)
- `blur`: legacy `\be` blur (distinct from `shadow_blur`)

**`AnimationConfig.preset`**: `"none"` / `"appear"` / `"reveal"` / `"word_pop"`

## ASS Format Gotchas

### Color encoding
ASS colors are **BGR** (reversed from CSS/RGB), with `&H00` prefix for primary:
```
#FF8800 → &H0088FF  (R=FF, G=88, B=00 → B=00, G=88, R=FF)
```
The helpers `_hex_to_ass_color()`, `_hex_to_ass_tag_color()`, and `_hex_to_bgr6()` handle this. Never write hex colors by hand in inline tags.

### Alpha encoding
ASS alpha is **inverted**: `&H00&` = fully opaque, `&HFF&` = fully transparent.  
`_alpha_to_ass(opacity)` converts correctly: `0.0 → FF`, `1.0 → 00`.

### `\an` is a line-level tag
`\an` (alignment/anchor) **must not appear inside `\r` inline resets**. libass interprets it as a new positioning anchor and jumps the line. All positioning is set once in the outer tag block; `\r` resets only switch named styles.

### `\t(\4a)` is unreliable in libass
Animating shadow alpha (`\4a`) through `\t()` can glitch or not fire reliably in libass.  
**Solution (used in `appear` preset)**: emit separate Dialogue events per word step so that `\4a` is always a static value, never animated. Shadow appears immediately on the current word; only fill (`\1a`) and outline (`\3a`) are faded.

### `\bord` / `\3c` / `\blur` are a shared slot
Only one border effect can use these three tags at a time. The priority is:
```
glow_intensity > shadow_blur > outline > nothing
```
When **both** `glow_intensity > 0` **and** `shadow_blur > 0` are active on the same style, two separate Dialogue events are emitted (the two-layer system — see below).

### libass font size ≠ em (PIL ≠ libass)
libass (like VSFilter) treats the ASS `Fontsize` as **usWinAscent + usWinDescent** (OS/2), not as the em: rendered em = `size × unitsPerEm / (winAscent + winDescent)` — ÷1.23 Libre Caslon Text, ÷1.30 Bebas Neue, ÷1.41 Playfair Display. With `\an8\pos(x,y)` the baseline sits at `y + size × winAscent / (winAscent + winDescent)` of the **tallest** font on the line — which is why every line carries a strut (see « Line Spacing and Layout »).
`layout.py` measures with PIL using the size as the em, so its widths are 1.2–1.4× too large: lines wrap earlier than "Largeur max" suggests (with auto safe area, ~65 % of the frame for Caslon). **Deliberately not fixed**: it would move the line breaks of every existing preset. Anything that must match the rendered pixels (e.g. the background box) goes through `libass_metrics.load_libass_face()`.

### `ScaledBorderAndShadow: yes`
This must be in `[Script Info]`. It scales border and shadow values with the video resolution so that `\bord4` looks the same on 720p and 1080p.

## Effect System

### Border priority (single layer)
`_style_effect_tags(style)` outputs the correct tags in priority order:
1. `glow_intensity > 0` → `\bord{glow_intensity}\3c{glow_color}\3a&H00&\blur{...}`
2. `shadow_blur > 0` → `\bord{shadow_blur}\3c{shadow_color}\3a{alpha}\blur{shadow_blur}`
3. `outline > 0` → `\bord{outline}\3c{outline_color}\3a&H00&\blur0`
4. else → `\bord0`

### Directional shadow
Uses `\xshad`/`\yshad` computed from `shadow` (distance) and `shadow_angle`:
```python
radians = math.radians(style.shadow_angle)
xshad = style.shadow * math.cos(radians)
yshad = style.shadow * math.sin(radians)
```

### Glow + directional shadow combined
When `glow_intensity > 0` **and** `shadow > 0`, the glow takes `\bord`, so the directional shadow uses the `\4c` layer (`\xshad\yshad\4c{color}\4a{alpha}`).

### Two-layer rendering
`_needs_two_layers(style)` returns `True` when `shadow_blur > 0` AND (`glow_intensity > 0` OR `outline > 0`).  
In this case `write_ass_file` emits **two Dialogue events** per line:
- **Layer 0**: shadow-blur halo (glow suppressed)
- **Layer 1**: glow or outline (shadow_blur suppressed)

libass composites layer 0 below layer 1, so the halo sits behind the glow as intended.

Checked via `_style_for_layer(style, layer)` which returns a copy with the unused effect set to 0.

### Highlight shadow inheritance
`_hl_style_with_shadow(hl_style, base_style)` — if the highlight style has no shadow of its own (`shadow=0` and `shadow_blur=0`), it **inherits the base style shadow settings**. This prevents highlighted words from floating without a shadow when the base has one.

### Background box (`RenderConfig.background`)
UI keys `effects.background_*` → `BackgroundConfig` (disabled by default — the .ass output is then byte-identical to the one produced before the option existed). One rounded rectangle **per block** (not one per line): `\p1` drawing with Bézier corners, style `CaptionBox`, `\an7\pos(x0,y0)\bord0\shad0`, on **Layer 0**. Text layers shift by `layer_base = 1` (two-layer mode → 1 and 2). It is fixed for the whole block under every animation. Width = longest line's advance (libass scale) + 2 × padding_x, centred like libass centres (`line.center_x`, the frame centre for reveal). Height = reference ink (`Hdbfhklgjpqy`, or `H` in all caps) of the first and last lines + 2 × padding_y. Margins/radius are px of a 1080×1920 video, scaled by `height / 1920`. `write_ass_file(..., fonts_dir=...)` is required when the background is on. Do not use BorderStyle 3: one square box per line, and the alpha accumulates where the boxes overlap.

### Brush stroke behind highlighted words (`RenderConfig.brush`)
UI keys `effects.brush_enabled / brush_color / brush_opacity / brush_targets {highlight, highlight2}` → `BrushConfig` (disabled by default — .ass byte-identical to before; opacity 1 by default). **One stroke per run of consecutive highlighted words of the same targeted style on a line** (« sous 24H » = one stroke), one per word in word_pop. Dense polyline `\p1` (exact bbox, so `\an7\pos` is unambiguous), style `CaptionBrush`, crisp edges (`\blur0.8`, antialiasing only — a marker, not a glow).
Shape (`_brush_outline`, proportions measured on the Casora example, in x-heights of the word — `LibassFace.body_height()`: x-height, capped at ¾ cap height for all-caps fonts): the whole stroke rises to the right (~5°: `_BRUSH_SLOPE`, capped by `_BRUSH_RISE_MAX`), top AND bottom edges; centre `_BRUSH_CENTER` above the baseline; thickest (`_BRUSH_THICKNESS`) a bit right of the middle (`_BRUSH_PEAK`), thin tapered start on the left, full round end on the right (`_BRUSH_TAPER_LEFT/RIGHT`); it covers the whole body of the word, from under the baseline to above the x-height on the right. Horizontally from `_BRUSH_INSET_LEFT` after the word's start to `_BRUSH_INSET_RIGHT` before its end (`_line_word_spans()`, same measure as the box), leading/trailing punctuation excluded; very short words get `_BRUSH_MIN_LENGTH`, centred.
**Layering — the stroke must sit above the shadows but under every letter**: libass draws fill + border + shadow of one event together, so the text is written normally (layers `layer_base + 0/1`, unchanged), the strokes go on `brush_layer = layer_base + len(layers_to_emit)`, then a **fill-only pass** (`FILL_PASS` layer key, `fill_layer = brush_layer + 1`) redraws **every** word with all effects stripped (`_style_for_layer(style, FILL_PASS)`), same animation. Every word, not only the brushed ones: a thick stroke reaches the letters of the line above and must never hide them. Without this pass, the blurred halo of the word muddies the stroke.
Timing: `none` whole block; `appear` from the first word's step (`_compute_step_pairs`) with the same 60 ms fade, a shared stroke growing word by word (`_appear_clip`); `reveal` painted left to right, each word's part while its letters are typed (`_reveal_clip`: one `\t(\clip)` per word, relative to block.start like the letters); `word_pop` only during the word's event (`_word_pop_steps`), centred like the word shown alone. Tests: `tests/test_ass_brush.py`.

## Animation Presets

### `none`
One static Dialogue event per line per block. All words always visible.

### `appear`
Word-by-word appearance with a 60 ms fill+outline fade.
- One Dialogue event per **line** per **word step** (not one event per line per block).
- Future words on the same line: `\1a&HFF&\3a&HFF&\4a&HFF&` (all channels hidden, static).
- Current word: `\1a&HFF&\3a&HFF&\t(0,60,\1a&H00&\3a{a3})` — shadow `\4a` NOT animated (avoids libass bug).
- Past words: fully visible.
- All lines of the block are emitted on every step as placeholders so block height is stable.

### `reveal`
Letter-by-letter typewriter. One Dialogue event per line for the whole block duration.  
Each letter has: `\1a&HFF&\3a&HFF&\4a&HFF&\t({delay},{delay+1},\1a&H00&\3a{a3}\4a&H00&)`.  
The 1 ms reveal window makes the shadow artefact imperceptible.

### `word_pop`
One word visible at a time, no overlap, instant cut.  
Each word gets its own Dialogue event spanning from its start to the next word's start.

## Line Spacing and Layout

### The rule: constant baseline-to-baseline pitch
The distance between two baselines depends **only** on the base font and on `line_gap_ratio` — never on what a line contains. Computed once in `build_layout` (PIL scale, size = em):
```python
_, top, _, bottom = base_font.getbbox("Hg")
line_gap   = ceil((bottom - top) * line_gap_ratio)
line_pitch = bottom + line_gap                       # same for every line
total_h    = n * bottom + (n - 1) * line_gap         # depends on the line count only
```
`line.y` is the top of the box of a line set in the base font; the baseline of **every** line is at `line.y + libass ascender of the base font`. Two blocks with the same number of lines land on the same baselines.

> **Never** make `line.y`, the pitch or the block height depend on the highlight font (its descent, its ascent, its size). That was the long-standing bug: the pitch took four values on one video (106 / 110 / 155 / 159 px in 4K) depending on which line carried a highlighted word.

### The line strut (`LineStrut`, `ass_writer.py`)
With `\an8\pos(x, y)` libass puts the **top of the line box** at `y`; the baseline is at `y + the largest ascender among the fonts on the line`. A taller highlight font, a glyph taken from a system font, or a word shown alone (word_pop) therefore moved the baseline.

Every text line now starts with a strut: an invisible, zero-width character in the base font, at a size whose ascender exceeds any font on the line:
```
{\an8\pos(x, line.y - shift)\rBase\fs<S>\fscx0\fsp0\bord0\shad0\alpha&HFF&}H{\r<effects>}…text…
```
- libass scales a face so that ascent + descent = size, so no font — fallback included — has an ascender larger than its size. `S` is chosen so that the strut's ascender is ≥ 1.25 × the largest font size of the file.
- `shift = (S − base size) × ascender share of the base font` (`libass_metrics.libass_ascent`). The baseline lands exactly where a plain base-font line lands: blocks without highlight are pixel-identical to the pre-strut output.
- All four presets go through `_line_open()`. A new way of emitting text lines must too — never write `\an8\pos` by hand.
- `\r` after the strut returns to the **event's** style (Base, or Highlight/Highlight2 for word_pop events).
- The background box takes its baseline from the same place (`line.y + Base ascender`).

Guard: `tests/test_ass_line_pitch.py` renders real frames through libass and measures the baselines (highlight on either line, 3 lines, second highlight style, every anchor, every preset, glyph from a system font, background box). It needs an ffmpeg with the `subtitles` filter: `$FFMPEG_LIBASS`, `ffmpeg` on PATH, or Homebrew's ffmpeg-full; it is skipped otherwise. To run it in the production image: `docker run --rm --platform linux/amd64 -e PYTHONDONTWRITEBYTECODE=1 -v "$PWD/render-engine":/work:ro -w /work --entrypoint python kodexfr/toolbox-render:vNN -m unittest tests.test_ass_line_pitch`.

### `line_gap_ratio`
Extra gap between lines as a ratio of the base font's **ink height** (`getbbox("Hg")`). `0.0` packs the lines (descenders of one line touch the ascenders of the next); `0.22` is the default. The UI shows `1 + line_gap` as « Interligne ». With a tall script highlight font, tails can reach the line below: that is the slider's job, not the layout's.

### `vertical_offset`
Applied after anchor positioning as a fraction of video height. Positive = down, negative = up. Useful for nudging captions slightly without touching the safe area.

### `line_height_mode`
Accepted by the API and stored, but **not read** by the layout (no effect).

## Common Bug Patterns

| Symptom | Likely cause | Where to look |
|---|---|---|
| Shadow missing on highlighted words | `_hl_style_with_shadow()` not inheriting from base | `ass_writer.py` — shadow check |
| Lines jump vertically on reveal/appear | `\an` inside `\r` reset, or a text line emitted without the strut | `_line_open()` — every text line must start with it |
| Line spacing differs from one block to the next | Something made `line.y` / the pitch depend on the line's content (highlight font, fallback glyph) | `layout.py` (`line_pitch`), `LineStrut` in `ass_writer.py`; run `tests/test_ass_line_pitch.py` |
| Shadow appears but immediately disappears on appear preset | `\t(\4a)` libass reliability issue — `\4a` is being animated | Must use static `\4a` masking in separate Dialogue events |
| Glow and soft shadow both present but only one shows | Both effects competing for `\bord` slot — two-layer mode not triggered | `_needs_two_layers()` condition in `ass_writer.py` |
| Reveal letters appearing at wrong time | `block_start` reference point wrong in `_animated_line_text` | `word.start - block_start` must use block's first word start |
| Letter spacing not applied | `spacing` field not set in `StyleConfig` | Passed as `Spacing` in `_style_line()` |
| Colors wrong (orange becomes blue) | BGR vs RGB confusion | Use `_hex_to_ass_tag_color()` — never hand-write inline hex |
| Alpha appears fully opaque or transparent | Alpha inversion not applied | Use `_alpha_to_ass(opacity)` — never write raw alpha hex |
| Huge « ² » / « ³ » / « € » in a highlighted word | Highlight font has no glyph → libass falls back to a system font at the highlight size | `GlyphFallback` in `ass_writer.py`: missing chars of highlighted words get inline `\fn<base>\fs<base size>\b\i`, then the highlight font back. Coverage read by `libass_metrics.font_codepoints()` (cmap 4/12). Needs `fonts_dir`; highlighted text must go through `_hl_text` / `_hl_char_tag`, never raw `_escape_ass_text` |

## Diagnostic Approach

1. **Isolate the layer**: is the problem in the generated `.ass` file itself, or in how FFmpeg applies it?  
   Extract the `.ass` file from the render pipeline and open it in a player (VLC, mpv) with the same video to confirm.

2. **Check the effect branch**: print `_style_effect_tags(config.base_style)` for the failing config to see which border path was taken.

3. **Check two-layer mode**: if both glow and blur are set, confirm `use_two_layers` is `True` and two Dialogue events appear per line in the file.

4. **Line spacing debug**: do not reason on the `.ass` alone — libass decides where the baseline falls. Render a frame and measure it, as `tests/test_ass_line_pitch.py` does (base words in pure red without descenders: the bottom of the red ink is the baseline).

5. **Animation timing**: dump the raw `.ass` event list and verify start/end times are in centiseconds (`H:MM:SS.cc` format, not milliseconds).
