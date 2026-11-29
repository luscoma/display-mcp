"""`photo_document()`: a photograph dithered onto the six inks as one
full-bleed `sprite` op (render/photo.py).

No pixel-hash pin here, deliberately. The published pins (test_scaffold's
sample/sprite hashes, test_swatches' sheet) exist because those documents
are *fixed* artwork whose reflow is a decision someone made; a photo
converter's output is a judgement call that will be retuned, and a hash
pinning it would only ever be updated to whatever it happened to produce.
What is pinned instead is what has to stay true for the result to be
publishable at all: it is a legal document, it covers the canvas, every
character resolves, it fits the byte ceiling, and a flat input comes out
as exactly the ink it is.

Fixture note: `font_dir` comes from tests/conftest.py.
"""

from __future__ import annotations

import functools
import json

import pytest
from PIL import Image

from display_mcp.render import (
    BUILTIN_MIXES,
    HEIGHT,
    INK,
    PHOTO_CELL,
    PHOTO_MAX_CELL,
    SPRITE_MAX_PALETTE,
    WIDTH,
    Background,
    Grade,
    check,
    photo_document,
)
from display_mcp.render.canvas import OFF_CANVAS_TOLERANCE
from display_mcp.render.photo import _CHARS, _candidates
from display_mcp.store import MAX_DOC_BYTES

# Four ellipses over the left half, so background tests have something to
# be a background *of*.
_SUBJECTS = (
    (0.25, 0.30, 0.18, 0.16),
    (0.25, 0.60, 0.30, 0.22),
    (0.35, 0.80, 0.22, 0.20),
    (0.70, 0.45, 0.18, 0.20),
)


@functools.lru_cache(maxsize=1)
def _photo() -> Image.Image:
    """A deterministic stand-in for a photograph: a two-axis colour ramp
    with a darker blob in it, so there is both a gradient to dither and an
    edge to keep.

    Small (it is upscaled to the canvas anyway) and built once: every test
    in this file wants the same one, and drawing it pixel by pixel in
    Python is the slowest thing here otherwise.
    """
    im = Image.new("RGB", (300, 400))
    px = im.load()
    for y in range(400):
        for x in range(300):
            r = 40 + (x * 180) // 300
            g = 50 + (y * 150) // 400
            b = 60 + ((x + y) % 120)
            if 66 < x < 166 and 100 < y < 233:
                r, g, b = r // 2, g // 2, b // 2
            px[x, y] = (r, g, b)
    return im


def _solid(rgb: tuple[int, int, int]) -> Image.Image:
    return Image.new("RGB", (600, 800), rgb)


def _sprite(doc):
    (op,) = doc["ops"]
    return op


def test_result_is_one_full_bleed_sprite_covering_the_canvas():
    result = photo_document(_photo())
    op = _sprite(result.document)
    assert op["op"] == "sprite"
    assert (op["x"], op["y"]) == (0, 0)
    assert op["cell"] == PHOTO_CELL
    assert result.cols == len(op["rows"][0]) == -(-WIDTH // PHOTO_CELL)
    assert result.rows == len(op["rows"]) == -(-HEIGHT // PHOTO_CELL)
    # Rounded up, so it covers the far edge rather than leaving a strip.
    assert result.cols * PHOTO_CELL >= WIDTH
    assert result.rows * PHOTO_CELL >= HEIGHT


def test_every_row_is_the_same_width_and_every_character_is_in_the_palette():
    op = _sprite(photo_document(_photo()).document)
    palette = op["palette"]
    assert {len(row) for row in op["rows"]} == {len(op["rows"][0])}
    used = {ch for row in op["rows"] for ch in row}
    assert used <= set(palette)
    # No transparent cells: a photograph covers the canvas.
    assert not used & {".", " "}


def test_document_validates_clean_and_fits_the_ceiling(font_dir):
    doc = photo_document(_photo(), max_bytes=MAX_DOC_BYTES).document
    assert check(doc, font_dir) == []
    assert len(json.dumps(doc, separators=(",", ":"))) <= MAX_DOC_BYTES


def test_every_built_in_mix_is_reachable_by_its_own_name():
    """`BUILTIN_MIXES` writes eight entries with `white` second while
    `_candidates()` walks `COLORS` order, where white comes first. A
    lookup that does not also try the reversed recipe silently emits
    `px:white-red-50` instead of `pink` -- for the whole pastel range, so
    most of a face -- costing a document palette entry each."""
    named = {name for name, spec, _ in _candidates() if spec is None}
    assert named >= set(BUILTIN_MIXES), set(BUILTIN_MIXES) - named
    assert named >= set(INK)
    # Exactly the 6 inks + 21 built-ins are named; the other 30 densities
    # have no name to find.
    assert len(named) == len(INK) + len(BUILTIN_MIXES)


def test_invented_palette_entries_are_prefixed_and_built_ins_are_named():
    doc = photo_document(_photo()).document
    names = set(_sprite(doc)["palette"].values())
    invented = doc.get("palette", {})
    # Anything needing a document palette entry carries the reserved
    # prefix; anything else is a plain ink or a built-in mix by name.
    assert all(name.startswith("px:") for name in invented)
    assert set(invented) <= names
    for name in names - set(invented):
        assert not name.startswith("px:")
        assert name in INK or name in BUILTIN_MIXES


def test_palette_stays_inside_the_sprite_palette_bound():
    # 51 candidates is already under SPRITE_MAX_PALETTE, so no real photo
    # can exceed it -- but the character alphabet has to keep up too.
    assert len(_candidates()) <= SPRITE_MAX_PALETTE
    assert len(_candidates()) <= len(_CHARS)
    assert len(set(_CHARS)) == len(_CHARS)
    assert not set(_CHARS) & set('." \\')


@pytest.mark.parametrize("ink", ["white", "black", "red", "blue"])
def test_a_flat_image_of_one_ink_comes_back_as_exactly_that_ink(ink):
    """The end-to-end colour identity: an image that already *is* an ink
    must not be dithered into a neighbourhood of it. Graded first, so this
    also pins that the grade leaves the two endpoints alone."""
    flat = Grade(brightness=1.0, contrast=1.0, saturation=1.0, sharpen=(1, 0), gamma=1.0)
    op = _sprite(photo_document(_solid(INK[ink]), grade=flat, dither=0.0).document)
    assert set(op["palette"].values()) == {ink}


def test_full_replacement_with_a_named_ink_leaves_the_corners_exactly_that_ink():
    """`amount=1` replaces everything outside the subjects outright -- and
    it has to land on the ink exactly, or Floyd-Steinberg turns the whole
    background into speckle (the reason the grade runs first)."""
    doc = photo_document(
        _photo(), background=Background(subjects=_SUBJECTS, amount=1.0, ink="white")
    ).document
    op = _sprite(doc)
    corner = {op["palette"][ch] for row in op["rows"][:12] for ch in row[-24:]}
    assert corner == {"white"}


def test_replacing_the_background_leaves_the_subjects_alone():
    """Both halves of the promise: outside the ellipses is rewritten,
    inside them is not. Only the first half used to be checked, which a
    mask covering the whole canvas would also have passed.

    The "inside" half is checked on `graded` -- the image the grid is
    sampled from -- not on the grid, and that is not a dodge: Floyd-
    Steinberg carries its error across the mask edge, so changing the
    background genuinely does move cells inside the subjects. What has to
    hold is that the *compositing* left them alone; the dither's reach is
    a property of dithering, not a bug in the mask.
    """
    kept = photo_document(_photo())
    washed = photo_document(_photo(), background=Background(subjects=_SUBJECTS, amount=0.82))
    cols = kept.cols

    # Top-right: outside every ellipse in _SUBJECTS, so nearly all of it
    # has to have changed.
    outside = sum(
        kept.document["ops"][0]["rows"][y][x] != washed.document["ops"][0]["rows"][y][x]
        for y in range(10)
        for x in range(cols - 20, cols)
    )
    assert outside > 100

    # Dead centre of the second ellipse (0.25, 0.60), well inside its
    # radii -- the photograph itself, pixel for pixel.
    box = (round(0.20 * WIDTH), round(0.55 * HEIGHT), round(0.30 * WIDTH), round(0.65 * HEIGHT))
    assert kept.graded.crop(box).tobytes() == washed.graded.crop(box).tobytes()


def test_an_amount_with_no_subjects_is_a_no_op():
    """Replacing the background with nothing masked off would flatten the
    whole picture. The CLI rejects that combination outright; the library
    has nothing to mask and leaves the photograph alone."""
    plain = _sprite(photo_document(_photo()).document)
    no_subjects = _sprite(
        photo_document(_photo(), background=Background(subjects=(), amount=1.0)).document
    )
    assert plain["rows"] == no_subjects["rows"]


def test_a_bigger_cell_is_a_smaller_document():
    six = photo_document(_photo(), cell=6).document
    eight = photo_document(_photo(), cell=8).document
    assert len(json.dumps(eight)) < len(json.dumps(six))
    assert _sprite(eight)["cell"] == 8


def test_cell_over_the_byte_ceiling_suggests_a_cell_that_actually_fits():
    """Not `cell + 1`: the byte cost falls as the square of the cell, so
    the next cell up is usually still too big and each rejected guess
    costs another conversion.

    What is pinned is that the suggestion *works*, not that it is the
    smallest one that does -- the estimate cannot know how many colours a
    coarser grid will end up using, so it is deliberately allowed to
    overshoot rather than send you round again. Run at a tiny ceiling so
    the failing conversion is a 50x67 grid, not a 480,000-cell one."""
    with pytest.raises(ValueError) as exc:
        photo_document(_photo(), cell=24, max_bytes=4000)
    message = str(exc.value)
    assert "4,000 ceiling" in message
    suggested = int(message.rsplit("--cell ", 1)[1])
    assert suggested > 24
    # It is advice, so it has to be true: converting at it succeeds.
    photo_document(_photo(), cell=suggested, max_bytes=4000)


def test_the_byte_ceiling_allows_for_the_stamp_publish_adds():
    """`photo_document()` cannot stamp -- that is `Store.publish()`'s
    alone -- so it has to leave room for `meta.hash`/`meta.generated`
    rather than measure the unstamped body and call it a fit."""
    doc = photo_document(_photo(), cell=24).document
    bare = len(json.dumps(doc, separators=(",", ":")))
    # A ceiling exactly at the bare size must still be refused.
    with pytest.raises(ValueError):
        photo_document(_photo(), cell=24, max_bytes=bare)


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"background": Background(ink="taupe")}, "is not one of"),
        ({"background": Background(amount=1.5)}, "between 0 and 1"),
        ({"dither": 1.5}, "between 0 and 1"),
        ({"focus": (0.5, 2.0)}, "between 0 and 1"),
        ({"cell": 0}, f"between 1 and {PHOTO_MAX_CELL}"),
        ({"cell": PHOTO_MAX_CELL + 1}, f"between 1 and {PHOTO_MAX_CELL}"),
    ],
)
def test_bad_arguments_raise_with_the_legal_values(kwargs, message):
    with pytest.raises(ValueError) as exc:
        photo_document(_photo(), **kwargs)
    assert message in str(exc.value)


def test_the_largest_legal_cell_is_the_largest_that_check_accepts(font_dir):
    """`PHOTO_MAX_CELL` is not a taste call: the grid is rounded up, so it
    overhangs the far edge by up to `cell - 1` px, and one px past
    `OFF_CANVAS_TOLERANCE` is an op `check()` refuses. Pinned from both
    sides, because a bound that is merely *near* the real one silently
    ships documents the panel will not draw."""
    assert PHOTO_MAX_CELL == OFF_CANVAS_TOLERANCE + 1
    assert check(photo_document(_photo(), cell=PHOTO_MAX_CELL).document, font_dir) == []
    # One past it is refused here rather than left for check() to find.
    with pytest.raises(ValueError):
        photo_document(_photo(), cell=PHOTO_MAX_CELL + 1)


def test_dither_never_diffuses_an_error_a_cell_cannot_carry():
    """Out-of-gamut input -- solid black is well past the darkest ink --
    accumulates error as a geometric series in `dither` unless the
    accumulator is clamped before the match. Unclamped at 1.0 it diverges
    and dumps thousands of units into a neighbour, punching black cells
    through a wall that is nowhere near black."""
    im = Image.new("RGB", (120, 160), (150, 150, 150))
    im.paste(Image.new("RGB", (120, 80), (0, 0, 0)), (0, 0))
    flat = Grade(brightness=1.0, contrast=1.0, saturation=1.0, sharpen=(1, 0), gamma=1.0,
                 black_point=0, white_point=255, shoulder=(255, 255))
    for dither in (0.7, 1.0):
        op = _sprite(photo_document(im, cell=24, dither=dither, grade=flat).document)
        rows = op["rows"]
        lower = [op["palette"][ch] for row in rows[len(rows) // 2 + 2 :] for ch in row]
        assert "black" not in lower, (dither, set(lower))


def test_a_wide_photograph_is_cropped_not_squashed():
    """Centre-cropped to the canvas aspect. A 2:1 frame keeps its middle:
    the left and right thirds are gone, so a photo with a distinctive
    centre survives and one with distinctive edges does not."""
    wide = Image.new("RGB", (1600, 800), (200, 40, 40))
    band = Image.new("RGB", (400, 800), (40, 40, 200))
    wide.paste(band, (600, 0))  # blue band across the middle third
    op = _sprite(photo_document(wide, dither=0.0).document)
    blue_cells = sum(1 for row in op["rows"] for ch in row if "blue" in op["palette"][ch])
    assert blue_cells > len(op["rows"]) * len(op["rows"][0]) * 0.5


def test_focus_moves_the_crop_window():
    """A 2:1 frame keeps only its middle third by default. `focus` is what
    makes a snapshot whose subject is off to one side usable at all."""
    wide = Image.new("RGB", (1600, 800), (200, 40, 40))
    wide.paste(Image.new("RGB", (300, 800), (40, 40, 200)), (0, 0))  # blue at the far left

    def blue_fraction(**kw):
        op = _sprite(photo_document(wide, cell=24, dither=0.0, **kw).document)
        cells = [op["palette"][ch] for row in op["rows"] for ch in row]
        return sum("blue" in name for name in cells) / len(cells)

    assert blue_fraction() == 0
    # The crop window is 600 of 1600 px wide; flush left it holds the
    # whole 300 px band, so half of it is blue.
    assert blue_fraction(focus=(0.0, 0.5)) > 0.4


def test_transparency_is_flattened_onto_white_not_black():
    """`convert("RGB")` alone drops alpha onto black, which turns a
    cut-out PNG into a photograph of a black rectangle."""
    cutout = Image.new("RGBA", (600, 800), (0, 0, 0, 0))
    op = _sprite(photo_document(cutout, cell=24, dither=0.0).document)
    assert set(op["palette"].values()) == {"white"}


def test_exif_orientation_is_applied_before_the_crop():
    """A phone writes orientation into EXIF and leaves the pixels
    landscape. Without `exif_transpose` the crop takes a strip out of the
    middle of a sideways picture and the panel hangs it on its side."""
    upright = Image.new("RGB", (600, 800), (200, 40, 40))
    upright.paste(Image.new("RGB", (600, 200), (40, 40, 200)), (0, 0))  # blue band on top

    # The same picture as a phone stores it: the pixels rotated 90°
    # anticlockwise, with EXIF orientation 6 -- which Pillow maps to
    # ROTATE_270 -- saying how to put it back.
    sideways = upright.rotate(90, expand=True)
    assert sideways.size == (800, 600)
    exif = Image.Exif()
    exif[274] = 6
    tagged = sideways.copy()
    tagged.info["exif"] = exif.tobytes()
    tagged = Image.open(_roundtrip(tagged))

    plain = photo_document(sideways, cell=24, dither=0.0)
    fixed = photo_document(tagged, cell=24, dither=0.0)
    assert fixed.document != plain.document

    # Upright, the top twelfth is the blue band and the bottom is red.
    op = _sprite(fixed.document)
    top = {op["palette"][ch] for row in op["rows"][:5] for ch in row}
    bottom = {op["palette"][ch] for row in op["rows"][-5:] for ch in row}
    assert any("blue" in name for name in top), top
    assert not any("blue" in name for name in bottom), bottom


def _roundtrip(im: Image.Image):
    """Save to an in-memory JPEG and hand back the buffer, so the EXIF is
    read back off a real file the way Pillow reads a phone's."""
    import io

    buf = io.BytesIO()
    im.save(buf, format="JPEG", exif=im.info["exif"])
    buf.seek(0)
    return buf
