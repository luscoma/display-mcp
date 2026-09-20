"""photo_document(): a photograph as one full-bleed `sprite` op.

The inverse direction from the rest of this package -- pixels in, a display
list out -- but it belongs here for the same reason `swatches.py` does: it is
entirely a question of the ink vocabulary. Every colour it can reach is
`Ink(a, b, density).avg` for two of the six inks, so `colour.py` stays the
single source of truth for what a mix looks like and this module never
repeats that arithmetic.

The panel has six inks and no anti-aliasing, so a photograph has to be
*dithered* onto them; the sprite grid is the dither's resolution. At the
default `cell` of 6 the grid is 200x267 = 53,400 cells and the document
lands near 56 KB against `store.MAX_DOC_BYTES`' 64 KB ceiling, which is
the reason the default is not smaller. A cell is itself drawn as a 2x2 ink
checkerboard for any mix, so the panel is dithering a dither: 6 px is about
as fine as that stays legible, and `--cell 8` (150x200, ~33 KB) is the
calmer, softer fallback.

Three things here are not obvious and are load-bearing:

- **Matching is against every legal colour, not the named palette.** The 21
  names in `BUILTIN_MIXES` are the tested, human-facing set; for matching,
  all 15 ink pairs at all three densities are legal and skin tones in
  particular live in pairs nobody bothered to name.
- **Distance is CIELab with lightness weighted.** Six inks cannot reproduce
  a face's hue, so getting its *structure* right matters more: weighting L
  keeps a cheekbone where it was instead of trading it for a closer hue.
- **The grade runs before the background is simplified, not after.** A flat
  backdrop is only quiet if it lands on an exact ink; graded afterwards it
  lands a few values off one and Floyd-Steinberg turns the whole background
  into speckle.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

from .canvas import HEIGHT, OFF_CANVAS_TOLERANCE, WIDTH
from .colour import BUILTIN_MIXES, COLORS, DENSITIES, INK, Ink, builtin_ink

# Default sprite cell, in px. See the module docstring for why it is 6.
PHOTO_CELL = 6

# Floyd-Steinberg strength. Full diffusion scatters isolated green and blue
# cells through skin -- the error has to go somewhere and a face is nowhere
# near the inks' own hues; 0.7 keeps the gradients and drops the confetti.
PHOTO_DITHER = 0.7

# How much more a lightness error costs than a chroma one, in the Lab
# distance below.
PHOTO_LIGHTNESS_WEIGHT = 2.0

# The largest cell that still produces a legal document. The grid is
# rounded *up* to cover the canvas, so it overhangs the far edge by up to
# `cell - 1` px; past `OFF_CANVAS_TOLERANCE` that overhang is exactly what
# `check()` reports as an off-canvas op.
PHOTO_MAX_CELL = OFF_CANVAS_TOLERANCE + 1

# Palette-key prefix for the mixes this module invents -- the ink-pair
# densities with no name in `BUILTIN_MIXES`. Prefixed so a reader of the
# published document can tell a generated recipe from a hand-written one
# at a glance, and so a caller that ever merges its own palette into one
# of these documents has a reserved namespace to merge into.
# `swatch_document()` does merge a caller's palette, which is what makes
# its `sw:` guard load-bearing; nothing merges here yet, so this is
# legibility and a reservation, not a live guard.
PHOTO_PALETTE_PREFIX = "px:"

# What `display-mcp-cli photo` uses for `--background` when subjects were
# placed but no amount was given. Subjects have no other purpose than
# saying what the background is behind, so placing them and getting
# nothing would be a silent no-op; this is the setting the family
# portrait these were tuned on was published at -- enough that the room
# reads as a haze rather than a scene. The library's own default stays 0,
# because a library should do what it was asked and nothing else.
PHOTO_BACKGROUND_AMOUNT = 0.82

# How the background is quietened before any of it is replaced: blurred to
# lose its detail, drained of colour, flattened toward its own mean. None
# of these are per-photograph decisions -- they are what "stop competing
# with the faces" means on six inks -- so they are constants rather than
# fields nothing can reach. `Background` carries only the two that are
# genuinely a choice.
_BACKGROUND_MASK_BLUR = 46
_BACKGROUND_BLUR = 22
_BACKGROUND_SATURATION = 0.18
_BACKGROUND_CONTRAST = 0.45

# Where an auto-chosen background tone sits on the 0..1 lightness scale.
# The rule it implements is "a pale version of the room's own colour", and
# this number is what makes it *pale*: measured as it stands, a background
# comes back the colour of whatever furniture the people were sitting on,
# which spends the panel's whole contrast range on the part nobody is
# looking at.
#
# Deliberately well below paper-white, too. Push it past ~0.8 and the
# measured tone lands in the cluster of near-white candidates -- `white`
# itself and white at 25% of each of red, green and blue, all within a few
# units of each other -- where which one wins is a coin toss, and losing it
# tints the whole background pink.
_BACKGROUND_LEVEL = 0.68

# What fraction the automatic black and white points clip off each end of
# the histogram. Small but not zero: one blown specular highlight or one
# crushed shadow pixel should not set the range for a whole photograph.
_AUTO_LEVEL_CLIP = 0.005

# Sprite palette characters. `.` and space are transparent, `"` and `\`
# would need escaping in the one place where every byte is a pixel.
_CHARS = (
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789!#$%&()*+,-/:;<=>?@[]^_{|}~'`"
)

# The nearest-colour search memoises on RGB binned to `1 << _BIN_SHIFT`
# units per channel. The memo is what makes this tractable at all; the
# *binning* on top of it buys about a quarter of a second on a
# full-resolution conversion and costs about one cell in eight landing on
# a near-tied neighbour of the exact match rather than the match itself --
# a trade worth making only because the dither averages near-ties anyway.
# The key packs three `_BIN_BITS`-wide fields, so the two must stay in
# step; derived, because a hand-written field width silently collides the
# moment the shift changes.
_BIN_SHIFT = 3
_BIN_BITS = 8 - _BIN_SHIFT
_BIN_MAX = 255 >> _BIN_SHIFT


@dataclass(frozen=True)
class Grade:
    """The tone curve applied before quantising.

    `brightness`/`contrast`/`saturation` are about the photograph and are
    the three worth reaching for. `black_point`/`white_point` are too, but
    default to `None`, which measures each image's own histogram
    (`_AUTO_LEVEL_CLIP`) instead of assuming a range: an underexposed
    photo and a bright one want different numbers, and a general tool
    should not have to be told which it was handed.

    `sharpen` and `shoulder` are about the *medium*, not the image, and
    have no reason to vary -- `sharpen` because a 6 px cell needs the
    edges it is about to lose put back, `shoulder` because a specular
    highlight that clips to paper-white reads as a hole punched in the
    picture rather than as a highlight.
    """

    brightness: float = 0.97
    contrast: float = 1.16
    saturation: float = 1.08
    black_point: int | None = None
    white_point: int | None = None
    gamma: float = 1.02
    sharpen: tuple[int, int] = (3, 110)
    shoulder: tuple[int, int] = (196, 238)


@dataclass(frozen=True)
class Background:
    """How much of the room survives, and what replaces what does not.

    These were three named modes once (`keep`/`wash`/`white`), which
    described one thing badly: at full replacement the blur and the
    desaturation are all discarded and only the flat colour survives, so
    the modes were really two independent numbers wearing an enum's
    costume.

    - `subjects` are normalised `(cx, cy, rx, ry)` ellipses in 0..1 of the
      canvas, unioned and blurred into a soft mask. There is no face
      detection here on purpose: placing four ellipses by eye takes a
      minute and a wrong automatic mask costs far more than that to
      discover. With no subjects there is nothing to be a background *of*,
      and the photograph is converted as it stands whatever `amount` says.
    - `amount` is how much of the background is replaced: 0 leaves the
      room alone, 1 replaces it outright, and 0.82 -- enough that the room
      reads as a haze rather than a scene -- is what these were tuned at.
    - `ink` is what replaces it: any base ink or built-in mix by name, or
      `None` for a pale version of the room's own colour
      (`_BACKGROUND_LEVEL`). Naming `white` floats the subjects on the
      paper; watch for anything dark directly behind one, which survives
      inside the mask and reads as a lumpy drop shadow.
    """

    subjects: tuple[tuple[float, float, float, float], ...] = ()
    amount: float = 0.0
    ink: str | None = None


@dataclass
class PhotoResult:
    """`photo_document()`'s return: the document plus what it took.

    `graded` is the full-resolution image the grid was sampled from --
    after the grade and the background pass, before quantising. It is the
    picture to look at when the result is wrong but you cannot tell
    whether the grade or the dither did it, which is what
    `display-mcp-cli photo --graded` writes out.
    """

    document: dict[str, Any]
    cols: int
    rows: int
    colours: int
    graded: Image.Image = field(repr=False)


def _candidates() -> list[tuple[str, dict[str, Any] | None, tuple[int, int, int]]]:
    """Every colour a cell can be: the six inks, then all 15 ink pairs at
    all three densities.

    Returns `(name, palette_spec, rgb)`. `palette_spec` is `None` when the
    name needs no document `palette` entry -- a plain ink, or one of the 21
    built-in mixes the renderer already knows by name -- and the
    `{c, c2, mix}` object otherwise. Colour comes from `Ink.avg`, the same
    property `render(dithered_colors=False)` paints with, so a candidate
    here and the pixel the panel eventually dithers cannot disagree.

    The built-in lookup tries the reversed recipe too, and has to:
    `BUILTIN_MIXES` writes eight of its entries with `white` second
    (`pink` is `red+white 50`) while the enumeration below walks `COLORS`
    order, where white comes first. Without the second lookup those eight
    -- the whole pastel and skin-tone range, and so most of a face --
    would be emitted as invented `px:` entries carrying a document palette
    entry each. `Ink(a, b, d).avg == Ink(b, a, 100 - d).avg`, so it is the
    same colour either way round; only the Bayer phase differs, which is
    a 1 px shift inside a cell.
    """
    out: list[tuple[str, dict[str, Any] | None, tuple[int, int, int]]] = [
        (name, None, INK[name]) for name in COLORS
    ]
    by_recipe = {recipe: name for name, recipe in BUILTIN_MIXES.items()}
    for i, a in enumerate(COLORS):
        for b in COLORS[i + 1 :]:
            for density in DENSITIES:
                rgb = Ink(INK[a], INK[b], density).avg
                builtin = by_recipe.get((a, b, density)) or by_recipe.get((b, a, 100 - density))
                if builtin is not None:
                    out.append((builtin, None, rgb))
                else:
                    name = f"{PHOTO_PALETTE_PREFIX}{a}-{b}-{density}"
                    out.append((name, {"c": a, "c2": b, "mix": density}, rgb))
    return out


def _lab(rgb: tuple[float, float, float]) -> tuple[float, float, float]:
    """sRGB -> CIELab (D65), the usual two-step. Plain floats rather than a
    library: this runs once per memo bin, tens of thousands of times at
    worst, and an array dependency for it would follow the package onto the
    panel host where nothing ever converts a photograph."""
    out = []
    for v in rgb:
        u = v / 255.0
        out.append(u / 12.92 if u <= 0.04045 else ((u + 0.055) / 1.055) ** 2.4)
    r, g, b = out
    x = (r * 0.4124 + g * 0.3576 + b * 0.1805) / 0.95047
    y = r * 0.2126 + g * 0.7152 + b * 0.0722
    z = (r * 0.0193 + g * 0.1192 + b * 0.9505) / 1.08883

    def f(t: float) -> float:
        return t ** (1 / 3) if t > 0.008856 else 7.787 * t + 16 / 116

    fx, fy, fz = f(x), f(y), f(z)
    return (116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz))


def _nearest_fn(rgbs: list[tuple[int, int, int]], lightness_weight: float):
    """A memoised `(r, g, b) -> candidate index`, binned per `_BIN_SHIFT`.

    Callers pass in-gamut values -- `_quantise()` clamps its accumulator
    before asking, precisely so the error it diffuses is an error a cell
    can actually carry -- so the clamp here is a guard, not the contract.
    """
    labs = [_lab(rgb) for rgb in rgbs]
    memo: dict[int, int] = {}
    half = 1 << (_BIN_SHIFT - 1)

    def nearest(r: float, g: float, b: float) -> int:
        ri = 0 if r < 0 else (_BIN_MAX if r > 255 else int(r) >> _BIN_SHIFT)
        gi = 0 if g < 0 else (_BIN_MAX if g > 255 else int(g) >> _BIN_SHIFT)
        bi = 0 if b < 0 else (_BIN_MAX if b > 255 else int(b) >> _BIN_SHIFT)
        key = (ri << (2 * _BIN_BITS)) | (gi << _BIN_BITS) | bi
        hit = memo.get(key)
        if hit is not None:
            return hit
        tl, ta, tb = _lab(
            ((ri << _BIN_SHIFT) + half, (gi << _BIN_SHIFT) + half, (bi << _BIN_SHIFT) + half)
        )
        best, best_d = 0, float("inf")
        for i, (cl, ca, cb) in enumerate(labs):
            dl = tl - cl
            d = dl * dl * lightness_weight + (ta - ca) ** 2 + (tb - cb) ** 2
            if d < best_d:
                best_d, best = d, i
        memo[key] = best
        return best

    return nearest


def _flatten_alpha(im: Image.Image) -> Image.Image:
    """Composite anything with transparency onto the white ink.

    `convert("RGB")` on its own drops an alpha channel onto black, which
    turns a cut-out PNG into a photograph of a black rectangle. White is
    both the page colour and what a transparent pixel means here.
    """
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        backing = Image.new("RGBA", im.size, (*INK["white"], 255))
        return Image.alpha_composite(backing, im.convert("RGBA")).convert("RGB")
    return im.convert("RGB")


def _fit(im: Image.Image, focus: tuple[float, float]) -> Image.Image:
    """Upright, crop to the canvas aspect around `focus`, resize onto it.

    `exif_transpose` first: a phone writes the sensor's own orientation
    into EXIF and leaves the pixels alone, and Pillow does not apply it on
    open -- so a portrait photo straight off a phone is a landscape image
    with a tag on it, and without this it would be cropped to a strip of
    the middle and hung on the wall sideways.

    `focus` is where in the source the crop window is centred, normalised.
    The default centres it, which is wrong for any photograph whose subject
    is not in the middle -- the usual case for a snapshot. Clamped to the
    image, so a focus at the very edge slides the window flush against it
    rather than off it.
    """
    im = ImageOps.exif_transpose(im) or im
    fx, fy = focus
    src, dst = im.width / im.height, WIDTH / HEIGHT
    if src > dst:
        w = round(im.height * dst)
        left = max(0, min(im.width - w, round(fx * im.width - w / 2)))
        im = im.crop((left, 0, left + w, im.height))
    elif src < dst:
        h = round(im.width / dst)
        top = max(0, min(im.height - h, round(fy * im.height - h / 2)))
        im = im.crop((0, top, im.width, top + h))
    return im.resize((WIDTH, HEIGHT), Image.LANCZOS)


def _auto_levels(im: Image.Image) -> tuple[int, int]:
    """`im`'s own black and white points, clipping `_AUTO_LEVEL_CLIP` off
    each end of its luminance histogram.

    A flat image gives `hi == lo` and a zero span; left alone rather than
    amplified, since stretching one value to the full range turns a blank
    wall into whatever its rounding happened to be.
    """
    hist = im.convert("L").histogram()
    cut = sum(hist) * _AUTO_LEVEL_CLIP
    lo, hi = 0, 255
    seen = 0
    for v, n in enumerate(hist):
        seen += n
        if seen > cut:
            lo = v
            break
    seen = 0
    for v in range(255, -1, -1):
        seen += hist[v]
        if seen > cut:
            hi = v
            break
    return (lo, hi) if hi > lo else (0, 255)


def _grade(im: Image.Image, g: Grade) -> Image.Image:
    radius, percent = g.sharpen
    im = im.filter(ImageFilter.UnsharpMask(radius=radius, percent=percent, threshold=3))
    im = ImageEnhance.Brightness(im).enhance(g.brightness)
    im = ImageEnhance.Contrast(im).enhance(g.contrast)
    im = ImageEnhance.Color(im).enhance(g.saturation)

    auto_lo, auto_hi = _auto_levels(im)
    lo = auto_lo if g.black_point is None else g.black_point
    hi = auto_hi if g.white_point is None else g.white_point
    span = max(1e-6, (hi - lo) / 255.0)
    levels = [
        0
        if v <= lo
        else max(0, min(255, round((((v / 255.0 - lo / 255.0) / span) ** g.gamma) * 255)))
        for v in range(256)
    ]
    knee, ceiling = g.shoulder
    headroom = max(1, 255 - knee)
    shoulder = [
        v if v <= knee else round(knee + (ceiling - knee) * (v - knee) / headroom)
        for v in range(256)
    ]
    return im.point(levels * 3).point(shoulder * 3)


def _subject_mask(subjects, blur: int) -> Image.Image:
    mask = Image.new("L", (WIDTH, HEIGHT), 0)
    draw = ImageDraw.Draw(mask)
    for cx, cy, rx, ry in subjects:
        draw.ellipse(
            [(cx - rx) * WIDTH, (cy - ry) * HEIGHT, (cx + rx) * WIDTH, (cy + ry) * HEIGHT],
            fill=255,
        )
    return mask.filter(ImageFilter.GaussianBlur(blur))


def _outside(img: Image.Image, mask: Image.Image) -> list[tuple[int, int, int]]:
    """The pixels of `img` that fall outside `mask`, sampled on a 60x80
    grid -- enough to measure a background by, cheap enough to do twice."""
    small = img.resize((60, 80), Image.LANCZOS)
    msmall = mask.resize((60, 80), Image.LANCZOS)
    return [
        small.getpixel((x, y)) for y in range(80) for x in range(60) if msmall.getpixel((x, y)) < 64
    ]


def _luma(p) -> float:
    return 0.2126 * p[0] + 0.7152 * p[1] + 0.0722 * p[2]


def _level_gain(back: Image.Image, mask: Image.Image, level: float) -> float:
    """The brightness multiplier that puts the background's mean luminance
    at `level`.

    Clamped to 0.5..3.0: a background that is almost black would otherwise
    ask for an enormous gain and come back as noise amplified to mid-grey.
    """
    pixels = _outside(back, mask)
    if not pixels:
        return 1.0
    mean = sum(_luma(p) for p in pixels) / len(pixels)
    if mean < 1.0:
        return 1.0
    return max(0.5, min(3.0, (level * 255.0) / mean))


def _auto_ink(back: Image.Image, mask: Image.Image, rgbs, nearest) -> tuple[int, int, int]:
    """A pale version of the room's own colour: the median tone outside the
    mask, snapped to the nearest colour a cell can actually be.

    A real pixel rather than a per-channel average, so the tone keeps a
    coherent hue instead of the muddy grey that averaging three channels
    separately would give. Snapped, because the point of replacing a
    background is that it quantises to one colour instead of dithering,
    and a target that is not itself reachable cannot do that however hard
    it is blended.

    `back` has already been through `_level_gain()`, which is what makes
    it *pale*; measured before that, an indoor room snaps to `grey-mid`
    and the background comes out darker than the faces.
    """
    outside = _outside(back, mask)
    if not outside:
        return INK["white"]
    outside.sort(key=_luma)
    return rgbs[nearest(*outside[len(outside) // 2])]


def _simplify(im: Image.Image, bg: Background, rgbs, nearest) -> Image.Image:
    if bg.amount <= 0 or not bg.subjects:
        return im
    mask = _subject_mask(bg.subjects, _BACKGROUND_MASK_BLUR)
    back = im.filter(ImageFilter.GaussianBlur(_BACKGROUND_BLUR))
    back = ImageEnhance.Color(back).enhance(_BACKGROUND_SATURATION)
    back = ImageEnhance.Contrast(back).enhance(_BACKGROUND_CONTRAST)
    if bg.ink is None:
        back = ImageEnhance.Brightness(back).enhance(_level_gain(back, mask, _BACKGROUND_LEVEL))
        flat = _auto_ink(back, mask, rgbs, nearest)
    else:
        flat = builtin_ink(bg.ink).avg
    back = Image.blend(back, Image.new("RGB", (WIDTH, HEIGHT), flat), bg.amount)
    return Image.composite(im, back, mask)


def _quantise(
    small: Image.Image, cols: int, rows: int, rgbs, dither: float, nearest
) -> list[list[int]]:
    """Serpentine Floyd-Steinberg onto `rgbs`, returning candidate indices.

    Serpentine (alternating scan direction) rather than left-to-right: a
    one-way scan drags its error into a visible diagonal grain, which on a
    face lands as a herringbone across the cheek.

    The accumulator is clamped to 0..255 *before* the match, and the error
    measured from the clamped value. Left unclamped, any region outside
    the ink gamut -- solid black, a blown highlight -- accumulates an
    error it can never discharge, as a geometric series in `dither`:
    convergent at 0.7, divergent at 1.0, where it eventually dumps
    thousands of units into a neighbour and punches black cells through a
    mid-grey wall.
    """
    px = [[list(small.getpixel((x, y))) for x in range(cols)] for y in range(rows)]
    out = [[0] * cols for _ in range(rows)]
    last = cols - 1
    for y in range(rows):
        forward = y % 2 == 0
        row = px[y]
        below = px[y + 1] if y + 1 < rows else None
        for x in range(cols) if forward else range(last, -1, -1):
            cur = row[x]
            clamped = [0.0 if v < 0 else (255.0 if v > 255 else v) for v in cur]
            i = nearest(clamped[0], clamped[1], clamped[2])
            out[y][x] = i
            target = rgbs[i]
            err = [(clamped[c] - target[c]) * dither for c in range(3)]
            nxt = x + 1 if forward else x - 1
            prv = x - 1 if forward else x + 1
            for cell_, weight in (
                (row[nxt] if 0 <= nxt <= last else None, 0.4375),
                (below[prv] if below is not None and 0 <= prv <= last else None, 0.1875),
                (below[x] if below is not None else None, 0.3125),
                (below[nxt] if below is not None and 0 <= nxt <= last else None, 0.0625),
            ):
                if cell_ is not None:
                    cell_[0] += err[0] * weight
                    cell_[1] += err[1] * weight
                    cell_[2] += err[2] * weight
    return out


# What `Store.publish()` adds on top of the bytes built here: `meta.hash`
# and `meta.generated`. Counted against `max_bytes` so that "fits" means
# fits once published rather than fits as written -- `photo_document()`
# cannot stamp a document itself, since stamping is `Store.publish()`'s
# alone (docs/PLAN.md), so it has to allow for it instead.
_STAMP_BYTES = len(
    ',"meta":{"hash":"0123456789abcdef",'
    '"generated":"2026-09-20T08:25:28.507263-07:00"}'
)


def _grid_for(cell: int) -> tuple[int, int]:
    """The grid a cell gives, rounded up so it covers the canvas."""
    return (-(-WIDTH // cell), -(-HEIGHT // cell))


def photo_document(
    image: Image.Image,
    *,
    cell: int = PHOTO_CELL,
    grade: Grade | None = None,
    background: Background | None = None,
    dither: float = PHOTO_DITHER,
    focus: tuple[float, float] = (0.5, 0.5),
    max_bytes: int | None = None,
) -> PhotoResult:
    """A photograph as a one-op display list.

    `image` is fitted to the canvas (cropped to 3:4 around `focus`, then
    resized), graded, background-simplified per `background`, reduced to a
    `WIDTH/cell` x `HEIGHT/cell` grid and dithered onto the inks. The grid
    is rounded *up*, so it covers the canvas edge to edge and may overhang
    by up to `cell - 1` px -- which is why `cell` is bounded by
    `PHOTO_MAX_CELL`, past which that overhang is an off-canvas op.

    `max_bytes` is the publish ceiling to check the result against, passed
    in rather than imported: this package does not know `store`'s
    `MAX_DOC_BYTES`, for the same reason `vocabulary()` takes it as an
    argument. `None` skips the check; what is measured includes
    `_STAMP_BYTES`, so a document that fits here fits once published.

    Raises `ValueError` for a `cell` outside 1..`PHOTO_MAX_CELL` or one
    whose document does not fit the ceiling, an unknown `background.ink`,
    or a `dither`, `background.amount` or `focus` outside 0..1.
    """
    grade = grade or Grade()
    background = background or Background()
    if not 0.0 <= dither <= 1.0:
        raise ValueError(f"dither must be between 0 and 1, got {dither}")
    if not 0.0 <= background.amount <= 1.0:
        raise ValueError(f"background amount must be between 0 and 1, got {background.amount}")
    if not all(0.0 <= v <= 1.0 for v in focus):
        raise ValueError(f"focus must be two values between 0 and 1, got {focus}")
    if not 1 <= cell <= PHOTO_MAX_CELL:
        raise ValueError(
            f"cell must be between 1 and {PHOTO_MAX_CELL} px, got {cell} — a larger cell "
            f"overhangs the canvas by more than its {OFF_CANVAS_TOLERANCE} px tolerance"
        )
    if background.ink is not None and background.ink not in INK | BUILTIN_MIXES.keys():
        legal = ", ".join(list(INK) + sorted(BUILTIN_MIXES))
        raise ValueError(f"background ink {background.ink!r} is not one of: {legal}")

    cands = _candidates()
    rgbs = [rgb for _, _, rgb in cands]
    nearest = _nearest_fn(rgbs, PHOTO_LIGHTNESS_WEIGHT)

    im = _grade(_fit(_flatten_alpha(image), focus), grade)
    im = _simplify(im, background, rgbs, nearest)

    cols, rows = _grid_for(cell)
    grid = _quantise(im.resize((cols, rows), Image.LANCZOS), cols, rows, rgbs, dither, nearest)

    used = sorted({i for line in grid for i in line})
    if len(used) > len(_CHARS):
        raise ValueError(f"{len(used)} colours needs more than {len(_CHARS)} sprite characters")
    char_of = {i: _CHARS[n] for n, i in enumerate(used)}

    sprite_palette = {char_of[i]: cands[i][0] for i in used}
    doc_palette = {cands[i][0]: cands[i][1] for i in used if cands[i][1] is not None}

    document: dict[str, Any] = {"v": 1, "bg": "white"}
    if doc_palette:
        document["palette"] = doc_palette
    document["ops"] = [
        {
            "op": "sprite",
            "x": 0,
            "y": 0,
            "cell": cell,
            "palette": sprite_palette,
            "rows": ["".join(char_of[i] for i in line) for line in grid],
        }
    ]

    if max_bytes is not None:
        body = len(json.dumps(document, separators=(",", ":")))
        size = body + _STAMP_BYTES
        if size > max_bytes:
            # Everything but the grid: the palettes, the op's own fields,
            # and three bytes of quoting and comma per row. Walked up
            # rather than reported as `cell + 1`, because the cost falls
            # as the square of the cell -- at cell 2 the answer is 6, and
            # four rejected conversions is a poor way to be told so.
            overhead = body - (cols * rows + 3 * rows)
            bigger = cell
            while bigger < PHOTO_MAX_CELL:
                bigger += 1
                c, r = _grid_for(bigger)
                if overhead + c * r + 3 * r + _STAMP_BYTES <= max_bytes:
                    break
            raise ValueError(
                f"cell {cell} gives a {cols}x{rows} grid ({cols * rows:,} cells) and "
                f"{size:,} bytes once stamped, over the {max_bytes:,} ceiling — "
                f"try --cell {bigger}"
            )
    return PhotoResult(document=document, cols=cols, rows=rows, colours=len(used), graded=im)
