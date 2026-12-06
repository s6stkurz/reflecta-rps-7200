"""The contact sheet's exposure, decided on the walk's prescans and shown as a
prediction -- pure arithmetic, no window and no device.

A contact sheet is printed with one exposure and one filtration for every
frame, and read by what that does to each: the frames that come out too dark
or too light are the information. This module is that for a scan. From the
walk's prescans it settles on **one exposure for the whole roll**, predicts
what a scan at it would hold, and says which frames it would spoil -- all of
it arithmetic on small arrays, so the window re-runs it on every slider move.

What it rests on, each measured rather than assumed:

* **The sensor is linear in exposure** (under 1%, `docs/exposure-negative-plan.md`),
  and a prescan is dark-subtracted, so it is linear through zero. A scan at
  per-channel scale ``k`` therefore looks like the prescan times ``k / taken``,
  clipped at the rail -- what `DirectScanner.colour_pass_exposure` already
  predicts with. How far that holds from an 8-bit prescan is what
  ``tools/contact_ladder.py`` measures on the 2026-09-20 ladder.
* **Metering is one proportional step** from the 99.5th percentile of
  `framing.metering_slice` to `EXPOSURE_TARGET`, then the lock, the timer's
  ceilings, blue's RGBI headroom and blue's floor. Those are
  `DirectScanner.metering_step` and `metering_floor`, **called here, never
  copied**, so a frame is metered the way `auto_exposure` would meter it.

The units are the driver's: scales of the device's base exposure, and stops
(factors of two) for the operator's sliders.

**Sign convention: the sliders read like a print editor.** ``overall`` and
each of ``channels`` are in stops *in the direction of the print*: plus is a
brighter print, and a red plus is a redder one. A positive's scan and its
print move the same way. A negative's do not: a brighter print wants *less*
light through the film, so the scan exposure moves the other way. With
``print_sign`` -1 for a negative or black and white and +1 for a slide or
Kodachrome::

    scan scale = default * 2 ** (print_sign * (overall + channel))

Worked example. A colour negative metered to ``default = (3.4, 7.3, 10.1)``,
slider ``overall = +1`` (a stop brighter print) and ``red = +0.5`` (half a
stop redder): red goes to ``3.4 * 2 ** -1.5 = 1.20`` -- one and a half stops
*less* exposure, and green to ``7.3 * 2 ** -1 = 3.65``. The same sliders on
a slide give ``3.4 * 2 ** 1.5`` and ``7.3 * 2``: one and a half stops more.
After that the ceilings, the lock and blue's floor take what the hardware
will not give (`scan_scales`).

**The look is one mapping for the whole roll, fixed while the sliders move**
(`display_cuts`): log2 of the predicted level, per-channel cuts measured once
over every frame pooled at the default exposure, inverted for a negative. In
log space an exposure change is a uniform shift -- how an enlarger's exposure
and filtration act on paper -- so moving a slider moves every frame by the
same amount and the differences between frames stay on the sheet, where a
per-frame stretch (`preview.render`) would take them off.

**Clipping is judged where the sensor clipped, not on the corrected picture.**
The correction dims every visible channel together (`shading.apply_shading`,
``headroom_scale``, down to x0.5) when flat-fielding would push a pixel past
full scale, so a sample the sensor read at its rail lands at 0.76-0.88 of it
in the picture and a test at `RAIL` there sees nothing: a look with 56.6% of
blue at the rail had 0.5% of it past 0.999 and was called "none over"
(demo tour, 2026-12-04). So a prescan is read twice. Its picture (levels,
the display) has the dimming undone, divided by the pass's ``headroom_scale``.
Its **rail fractions** (`rail_fractions`) are the raw sample less its own
column's dark floor, over what the sensor can still give above it: 1.0
exactly at the rail, linear in exposure through zero, and independent of the
correction's dimming and of column gain. A sample clips at an exposure where
its rail fraction times the factor reaches 1, and **one already at the rail
where it was read stays counted at any exposure** (Stefan's call, 2026-12-04):
read at the rail it says only that it was at least that bright, so a slider
that lowers the exposure cannot clear it -- "prescan again" can. A frame with
no raw behind it (``rail=None``) is judged on the corrected picture as before,
and says so.
"""
from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field

import numpy as np

from .direct import (
    BLUE_GAIN_DEVICE,
    EXPOSURE_TARGET,
    DirectScanner,
    blue_gain_response,
    blue_rgbi_headroom,
    exposure_ceiling,
    locks_white_balance,
)
from .framing import metering_slice
from .protocol import FILM_BW, FILM_KODACHROME, FILM_NEGATIVE, FILM_POSITIVE
from .shading import ShadingReference, dark_floor

#: How the default exposure is taken from the walk's frames. Median and mean
#: are per channel, in log space (exposure is multiplicative); "none clip" is
#: the largest exposure at which no frame is over, which is the exposure of
#: the frame nearest the rail.
RULES = ("median", "mean", "none clip")

#: The common exposure is **beta** (Stefan's call, 2026-12-05): "meter all
#: frames the same", its rules and sliders, "Prescan again at this exposure"
#: and a roll scanned ``fixed``. It was tried on one strip -- six frames of
#: colour negative at 600 dpi, scanned four ways (per-frame metering, median,
#: mean, none clip) -- and inverted, the four looked the same, so it is neither
#: better nor worse for how the scans are used. What is known to be rough:
#: blue's prediction (its RGBI response is not proportional to its exposure;
#: -22..+18% against the constant `blue_rgbi_headroom` gives), and a look read
#: on its own `framing.metering_slice`, which on one scan came out a different
#: part of the frame than the walk's. The look has not run on the scanner.
#:
#: The words are here, once, so the window, its dialogs and log, and
#: `tools/scan_roll.py` say the same thing and a test can hold them to it.
BETA_BADGE = "BETA"
#: The sheet's note under the switch, while it is on.
BETA_NOTE = (
    "Beta. Tried on one colour-negative strip at 600 dpi only: there it made "
    "no visible difference to the inverted pictures. Blue is predicted only "
    "roughly (up to about 20% off), so go by red and green, and a prescan "
    "taken again can be read on a different part of a frame than the walk "
    "was.")
#: Said where a roll is scanned at the sheet's one exposure: its question,
#: the log, and `tools/scan_roll.py --meter fixed`.
BETA_ROLL = (
    "Beta: scanning a roll at one exposure has been tried on one "
    "colour-negative strip at 600 dpi only, where it made no visible "
    "difference to the inverted pictures; blue is predicted only roughly.")
#: Said where a look is taken: its question and the log.
BETA_LOOK = (
    "Beta: prescanning again at this exposure has not been checked on real "
    "film yet, and the look can be read on a different part of a frame than "
    "the walk was.")

#: A frame is *over* where more than this fraction of its metering slice would
#: sit at the rail in any channel. Half a percent is what metering's own 99.5th
#: percentile already tolerates.
OVER_CLIPPED = 0.005

#: A channel is *under* where its 99.5th percentile would land below this:
#: a stop under `EXPOSURE_TARGET`.
UNDER_LEVEL = 0.40

#: How much of the red wash an over or under frame is blended with.
TINT_ALPHA = 0.35

#: The colour a clipped pixel is painted and the wash is made of: the sheet's
#: own edge red (`tools/gui.EDGE_RGB`), which `rps7200` cannot import.
MARK_RGB = (224, 48, 42)

#: A sample of the *corrected* picture at or above this fraction of full scale
#: is at the rail: the same line `auto_exposure` draws to call a probe's level
#: clipped, and what a frame with no raw behind it is judged by. Where the raw
#: is held a sample is at the rail when its rail fraction reaches 1.0
#: (`rail_fractions`) -- the sensor's own, which the correction's dimming
#: cannot move.
RAIL = 0.999

#: A channel's reason names how much of it was already at the rail where it
#: was read once that is at least this much of the slice (half a tenth of a
#: percent, which prints as 0.1%), and says "prescan again to see" only where
#: the exposure judged is more than this many stops from the one it was read
#: at: the same line `tools/gui.looks_said` draws for "taken at the exposure
#: now chosen". At the exposure it was taken at a prescan is the measurement
#: and there is nothing more to see.
ALREADY_AT_RAIL = 0.0005
READ_AT_THIS_STOPS = 0.05

#: Where the percentile is read: metering's own.
PERCENTILE = 99.5

#: The darkest a log is taken of, as a fraction of full scale. One 16-bit count.
LOG_FLOOR = 1.0 / 65536.0

#: Samples per frame the display cuts are pooled from: enough for a
#: percentile, and a roll of 38 stays a few hundred thousand numbers.
POOL_PER_FRAME = 20000

_NAMES = ("red", "green", "blue")


def print_sign(film: str) -> int:
    """-1 where the scan moves against the print (a negative, black and
    white), +1 where it moves with it (a slide, Kodachrome).

    A negative is dense where the picture is light, so a brighter print wants
    less light through it. Black and white is a negative here, the same
    inversion: it is the one `locks_white_balance` does not group with the
    slides, and its print is made from a negative too.
    """
    if film in (FILM_NEGATIVE, FILM_BW):
        return -1
    if film in (FILM_POSITIVE, FILM_KODACHROME):
        return 1
    raise ValueError(f"unknown film type {film!r}")


@dataclass(frozen=True)
class Common:
    """What the sheet decided: the rule for the default, and the operator's
    sliders on top of it, in stops in the *print's* direction."""

    rule: str = "median"
    overall: float = 0.0
    channels: tuple[float, ...] = (0.0, 0.0, 0.0)

    def stops(self) -> tuple[float, ...]:
        """Each channel's slider in all: overall plus its own."""
        r, g, b = self.channels
        return (self.overall + r, self.overall + g, self.overall + b)


def _fractions(image: np.ndarray) -> np.ndarray:
    """An image as float fractions of full scale: an integer array by its own
    dtype's top (255 for an 8-bit prescan, 65535 for a 16-bit pass), a float
    array as it is."""
    if np.issubdtype(image.dtype, np.integer):
        return image.astype(np.float64) / float(np.iinfo(image.dtype).max)
    return image.astype(np.float64)


def rail_fractions(raw: np.ndarray, reference: ShadingReference | None,
                   ccd_mask: bytes | None = None,
                   maxval: int | None = None) -> np.ndarray:
    """How far each visible sample of a raw pass is up its own column's range:
    ``(raw - dark_j) / (maxval - dark_j)``, H x W x 3 float32, 1.0 exactly
    where the sensor was at its rail.

    ``raw`` is the pass as the scanner sent it, before the correction -- an
    integer array of 8 or 16 bits, with the three visible channels first
    (anything after them, infrared, is left out). ``dark_j`` is the
    reference's own dark floor for the column (`shading.dark_floor`, found
    through the pass's ``ccd_mask`` exactly as the correction finds it) and is
    in 16-bit counts whatever the pass's depth, so it is brought to the pass's
    ``maxval`` as `shading.scale_exposure` brings it, which is the pass's own
    top (255 or 65535) where none is given. A reference with no dark phase, or
    none at all, has a floor of zero.

    What it is for: the correction can dim a picture to keep it off the rail
    (``headroom_scale``), so the corrected picture says nothing certain of
    where the sensor clipped; this does, because it is the raw sample over the
    raw ceiling. It is linear in exposure through zero (the dark is an offset
    the signal sits on), so a pass at ``k`` times the exposure reaches the
    rail where ``rail * k`` reaches 1. Not clipped to anything below 0 -- a
    sample under its floor is 0.
    """
    image = np.asarray(raw)
    if image.ndim != 3 or image.shape[2] < 3:
        raise ValueError("a raw pass is height x width x at least 3 channels")
    if maxval is None:
        if not np.issubdtype(image.dtype, np.integer):
            raise ValueError("a float pass needs its maxval said")
        maxval = int(np.iinfo(image.dtype).max)
    top = float(maxval)
    width = image.shape[1]
    out = np.empty(image.shape[:2] + (3,), dtype=np.float32)
    for c in range(3):
        dark = (dark_floor(reference, c, width, ccd_mask) * (top / 65535.0)
                if reference is not None else np.zeros(width))
        span = np.maximum(top - dark, 1.0)
        sample = image[..., c].astype(np.float64)
        fraction = np.clip((sample - dark) / span, 0.0, 1.0)
        # Exactly 1.0 at the rail, whatever the rounding above: a sample the
        # sensor could not read higher than it did is the one thing this
        # exists to find.
        fraction[sample >= top] = 1.0
        out[..., c] = fraction
    return out


@dataclass(eq=False)
class FrameStats:
    """What one prescan says about exposure, from one reading of it.

    ``taken`` is the scale each channel was exposed at (a walk's prescan, 1.0);
    ``levels`` the 99.5th percentile of `metering_slice`, a fraction of full
    scale, at that exposure; ``values`` the slice's samples, sorted, per
    channel, so the fraction at the rail at any other exposure is one
    `numpy.searchsorted` and not another pass over the picture. Both are of
    the picture with the correction's dimming undone (``headroom_scale``),
    which is what an undimmed probe reads.

    ``rail`` is the same slice's rail fractions (`rail_fractions`), sorted,
    per channel -- None where there was no raw behind the prescan, and the
    clipping is then judged on ``values`` against `RAIL`. ``source_clipped``
    is, per channel, the fraction of the slice that was at the sensor's rail
    where it was read: counted as clipped at every exposure (`clipped`).
    """

    taken: tuple[float, ...]
    levels: tuple[float, ...]
    values: tuple[np.ndarray, ...]
    rail: tuple[np.ndarray, ...] | None = None
    source_clipped: tuple[float, ...] = (0.0, 0.0, 0.0)
    headroom_scale: float = 1.0

    def level(self, channel: int, factor: float) -> float:
        """The 99.5th percentile were the exposure ``factor`` times what the
        prescan's was: linear, and held at the rail."""
        return float(min(1.0, self.levels[channel] * max(0.0, factor)))

    def clipped(self, channel: int, factor: float) -> float:
        """The fraction of the slice at the rail at ``factor`` times the
        prescan's exposure.

        On the rail fractions where the prescan has them: the samples whose
        fraction times ``factor`` reaches 1, **and every one that was already
        at the rail where it was read, at any factor** -- below the exposure it
        was taken at too, where the rule alone would clear it. On the
        corrected picture against `RAIL` where it has not.
        """
        if self.rail is None:
            values = self.values[channel]
            if values.size == 0 or factor <= 0:
                return 0.0
            first = int(np.searchsorted(values, RAIL / factor, side="left"))
            return float(values.size - first) / values.size
        rail = self.rail[channel]
        if rail.size == 0:
            return 0.0
        already = rail.size - int(np.searchsorted(rail, 1.0, side="left"))
        if factor <= 0:
            return float(already) / rail.size
        reached = rail.size - int(np.searchsorted(rail, 1.0 / factor,
                                                  side="left"))
        return float(max(already, reached)) / rail.size


def frame_stats(prescan: np.ndarray,
                taken_scales: Sequence[float] = (1.0, 1.0, 1.0), *,
                rail: np.ndarray | None = None,
                headroom_scale: float = 1.0) -> FrameStats:
    """Read a prescan once: the film's slice, its percentile, its samples.

    ``prescan`` is H x W x C with at least the three visible channels, an
    integer array (8-bit or 16-bit) or floats already in 0..1. The slice is
    where metering reads (`framing.metering_slice`, the film and not the clear
    aperture), found on the prescan as it is -- the same dark-pass rule
    `auto_exposure` keeps.

    ``rail`` is the pass's rail fractions (`rail_fractions`), the same height
    and width as ``prescan``, and ``headroom_scale`` the dimming the
    correction applied to it (its report's, 1.0 where none): the picture is
    divided by it before it is read, so levels and samples are what an
    undimmed probe holds, and clipping is judged on ``rail``. Both left out,
    it is read as it always was.
    """
    image = np.asarray(prescan)
    if image.ndim != 3 or image.shape[2] < 3:
        raise ValueError("a prescan is height x width x at least 3 channels")
    image = image[..., :3]
    taken = tuple(float(v) for v in taken_scales)[:3]
    if len(taken) != 3 or min(taken) <= 0:
        raise ValueError("taken_scales are three positive scales")
    if not 0.0 < headroom_scale <= 1.0:
        raise ValueError("headroom_scale is a factor above 0 and at most 1")
    rail_array = None if rail is None else np.asarray(rail)
    if rail_array is not None and (rail_array.ndim != 3
                                   or rail_array.shape[2] < 3
                                   or rail_array.shape[:2] != image.shape[:2]):
        raise ValueError(
            f"the rail fractions {rail_array.shape} are not the prescan's "
            f"{image.shape[:2]}")
    where = metering_slice(image)
    crop = _fractions(image[where])
    if headroom_scale != 1.0:
        # What the correction took off to keep the picture off the rail, put
        # back; held at 1.0, where an undimmed probe clips.
        crop = np.minimum(crop / headroom_scale, 1.0)
    levels = tuple(
        float(np.percentile(crop[..., c], PERCENTILE)) if crop.size else 0.0
        for c in range(3)
    )
    values = tuple(np.sort(crop[..., c].ravel()) for c in range(3))
    if rail_array is None:
        return FrameStats(taken, levels, values, None, (0.0, 0.0, 0.0),
                          float(headroom_scale))
    seen = rail_array[where][..., :3]
    rails = tuple(np.sort(seen[..., c].ravel()) for c in range(3))
    source = tuple(
        float(r.size - np.searchsorted(r, 1.0, side="left")) / r.size
        if r.size else 0.0 for r in rails)
    return FrameStats(taken, levels, values, rails, source,
                      float(headroom_scale))


def _cell_blocks(shape: tuple[int, ...], max_side: int | None
                 ) -> tuple[int, int, int] | None:
    """How a picture is shrunk to at most ``max_side`` a side: the block
    size and the rows and columns it keeps, None where it is left as it is."""
    if not (max_side and max(shape[:2]) > max_side):
        return None
    step = int(np.ceil(max(shape[:2]) / max_side))
    return step, (shape[0] // step) * step, (shape[1] // step) * step


def to_base(prescan: np.ndarray, taken_scales: Sequence[float] = (1.0, 1.0, 1.0),
            max_side: int | None = None, *,
            headroom_scale: float = 1.0) -> np.ndarray:
    """A prescan as the picture at scale 1.0: float32 fractions of full scale
    per unit of base exposure, which is what `render` takes.

    ``max_side`` block-averages it down to at most that many pixels a side --
    the cell the sheet draws, made once, so a slider move never reads the
    prescan again. ``headroom_scale`` is the dimming the correction applied,
    undone here as `frame_stats` undoes it, so the picture and the statistics
    it is judged by are on one scale.
    """
    taken = np.asarray([float(v) for v in taken_scales][:3], dtype=np.float32)
    out = _fractions(np.asarray(prescan)[..., :3]).astype(np.float32) / taken
    if headroom_scale != 1.0:
        out = out / np.float32(headroom_scale)
    blocks = _cell_blocks(out.shape, max_side)
    if blocks is not None:
        step, h, w = blocks
        out = out[:h, :w].reshape(h // step, step, w // step, step, 3
                                  ).mean(axis=(1, 3))
    return out


@dataclass(frozen=True)
class CellRail:
    """A frame's rail fractions at the size its picture is drawn, per unit of
    the base exposure: what `render` paints red by.

    ``base`` is the rail fraction over the scale it was taken at, so a pixel
    clips at an exposure whose response multiplies it to 1 -- the same
    arithmetic as the picture's own (`to_base`). ``source`` marks, per
    channel, the pixels that were at the sensor's rail where they were read,
    which clip at every exposure.
    """

    base: np.ndarray
    source: np.ndarray


def cell_rail(rail: np.ndarray,
              taken_scales: Sequence[float] = (1.0, 1.0, 1.0),
              max_side: int | None = None) -> CellRail:
    """A pass's rail fractions (`rail_fractions`, or the cell-size sample of
    them) as `render` takes them, at the picture's size.

    ``max_side`` shrinks it as `to_base` does, by the largest sample in a
    block and not their mean: a block is red where any sample in it clips.
    """
    taken = np.asarray([float(v) for v in taken_scales][:3], dtype=np.float32)
    fractions = np.asarray(rail, dtype=np.float32)[..., :3]
    blocks = _cell_blocks(fractions.shape, max_side)
    if blocks is not None:
        step, h, w = blocks
        fractions = fractions[:h, :w].reshape(h // step, step, w // step,
                                              step, 3).max(axis=(1, 3))
    return CellRail(base=fractions / taken, source=fractions >= 1.0)


def metered(stats: FrameStats, film: str, infrared: bool, *,
            base_exposure: Sequence[int] = DirectScanner.BASE_EXPOSURE,
            target: float = EXPOSURE_TARGET) -> list[float]:
    """What `auto_exposure` would settle on for this frame, from this one
    reading: red, green, blue scales of the device's base.

    One proportional step is what metering's first round is, and the second
    only confirms it on a linear sensor (a clipped reading, which this one
    cannot tell the size of, is where the second matters). The lock, the
    timer's ceilings, the black-and-white caps and blue's RGBI headroom are
    `DirectScanner.metering_step`'s. **Blue's floor is not applied here**:
    it is the last thing done to what is *sent*, so it is applied once to the
    roll's exposure (`scan_scales`) and not to every frame before they are
    combined, which would pin blue's median at the floor for all of them.
    """
    locked = locks_white_balance(film)
    targets = DirectScanner.metering_targets(
        3, target, infrared, blue_rgbi_headroom(film))
    scales, _, _ = DirectScanner.metering_step(
        list(stats.levels), list(stats.taken), list(stats.taken), targets,
        target=target, film=film, locked=locked,
        base_exposure=base_exposure)
    return [float(v) for v in scales[:3]]


def default_scales(stats_list: Sequence[FrameStats], film: str, infrared: bool,
                   rule: str = "median", *,
                   base_exposure: Sequence[int] = DirectScanner.BASE_EXPOSURE,
                   target: float = EXPOSURE_TARGET) -> list[float]:
    """The roll's one exposure by ``rule``, before the sliders.

    ``median`` and ``mean`` take each channel's per-frame metered scale in log
    space (the middle one, the geometric mean); ``none clip`` the smallest per
    channel, which is the exposure the frame nearest the rail was metered to,
    so at it no frame is over -- every other is metered at least as high.

    A locked film (a slide, Kodachrome) is combined as one number, green's,
    and red and blue are then derived from it as metering derives them, so
    the channels cannot drift apart however the frames differ.
    """
    if rule not in RULES:
        raise ValueError(f"unknown rule {rule!r}; expected one of {RULES}")
    if not len(stats_list):
        raise ValueError("no frames to decide an exposure from")
    per_frame = np.array([
        metered(s, film, infrared, base_exposure=base_exposure, target=target)
        for s in stats_list
    ])

    def combine(column: np.ndarray) -> float:
        logs = np.log(np.maximum(column, 1e-9))
        if rule == "median":
            return float(np.exp(np.median(logs)))
        if rule == "mean":
            return float(np.exp(np.mean(logs)))
        return float(np.min(column))

    if locks_white_balance(film):
        group = combine(per_frame[:, 1])
        blue = DirectScanner.metering_targets(
            3, target, infrared, blue_rgbi_headroom(film))[2] / target
        return [group, group, group * blue]
    return [combine(per_frame[:, c]) for c in range(3)]


@dataclass(frozen=True)
class Exposure:
    """What a roll would be scanned at, and what that does to the picture.

    ``scales`` are what is sent (a scale of the device's base, per channel),
    after the timer's ceilings and blue's floor; ``wanted`` what the default
    and the sliders asked for before them. ``limited`` says per channel what
    held it: ``"timer"`` (the 16-bit timer's top), ``"cap"`` (black and
    white's, `BW_EXPOSURE_CAP`), ``"floor"`` (blue held at the shortest the
    scanner gives, its gain taking the rest), or ``""``.

    ``response`` is what the *picture* sees, per channel: the factor from a
    pixel at the device's base exposure to the pixel the scan would hold.
    It is the scale sent, and for blue also what the RGBI pass does to it
    (``blue_ratio``, the film's headroom -- the same figure metering aims
    under, a little over what was measured) and what the lowered gain does
    (``blue_gain_factor``).
    """

    film: str
    infrared: bool
    wanted: tuple[float, ...]
    scales: tuple[float, ...]
    counts: tuple[int, ...]
    limited: tuple[str, ...]
    held: float
    blue_gain: int | None
    blue_gain_factor: float
    blue_gain_short: float | None
    blue_ratio: float
    response: tuple[float, ...]
    notes: tuple[str, ...] = field(default=())


def scan_scales(default: Sequence[float], common: Common, film: str,
                infrared: bool, *,
                base_exposure: Sequence[int] = DirectScanner.BASE_EXPOSURE,
                base_gain: int = BLUE_GAIN_DEVICE) -> Exposure:
    """The exposure a roll is scanned at: the default, the sliders, and then
    what the hardware allows.

    ``default * 2 ** (print_sign * (overall + channel))`` -- see the module's
    note on the sign -- held to each channel's ceiling (the timer's, or
    black and white's cap). A locked film is held back as a group, by the one
    factor the tightest ceiling needs, as `metering_step` does, so a slider
    that asks past red's ceiling keeps the cast the sliders chose and not the
    ceiling's. Blue's floor is last (`DirectScanner.metering_floor`): where
    blue wants less than the scanner gives, it is held there and its gain
    takes the rest.
    """
    sign = print_sign(film)
    stops = common.stops()
    wanted = [float(default[c]) * 2.0 ** (sign * stops[c]) for c in range(3)]
    ceilings = [exposure_ceiling(film, c, base_exposure[c]) for c in range(3)]
    held = 1.0
    if locks_white_balance(film):
        for c in range(3):
            if wanted[c] > ceilings[c] > 0:
                held = min(held, ceilings[c] / wanted[c])
    sent = [max(0.01, min(ceilings[c], wanted[c] * held)) for c in range(3)]
    limited = [
        ("cap" if film == FILM_BW and c in (1, 2) else "timer")
        if wanted[c] * held >= ceilings[c] * (1 - 1e-9) else ""
        for c in range(3)
    ]
    sent, blue_gain, short, notes = DirectScanner.metering_floor(
        sent, base_exposure, base_gain, target=EXPOSURE_TARGET,
        infrared=infrared)
    if blue_gain is not None:
        limited[2] = "floor"
    gain_factor = (blue_gain_response(blue_gain) / blue_gain_response(base_gain)
                   if blue_gain is not None else 1.0)
    ratio = blue_rgbi_headroom(film) if infrared else 1.0
    counts = tuple(
        int(min(65535, round(base_exposure[c] * sent[c]))) for c in range(3))
    response = (sent[0], sent[1], sent[2] * ratio * gain_factor)
    return Exposure(
        film=film, infrared=bool(infrared),
        wanted=tuple(wanted),
        scales=tuple(sent[:3]),
        counts=counts,
        limited=tuple(limited),
        held=held, blue_gain=blue_gain, blue_gain_factor=gain_factor,
        blue_gain_short=short, blue_ratio=ratio, response=response,
        notes=tuple(notes))


@dataclass(frozen=True)
class LookExposure:
    """What the look prescan -- an RGB pass at 300 dpi, 16-bit -- is sent so
    that its pixels are the ones the roll's scan will hold.

    ``scales`` are what is sent (scales of the device's base exposure, R, G,
    B), ``blue_gain`` the gain blue is written at where its exposure has to
    stand at the scanner's shortest (None otherwise: the device's own), and
    ``counts`` the three timer values. ``taken`` is what the *picture* sees
    of them -- the factor from a pixel at the base exposure to a pixel of the
    look, blue's lowered gain included -- which is what `frame_stats` and
    `to_base` divide by, so the look is read back as fractions of the base
    exposure like the walk's own prescan. ``capped`` says per channel that the
    look could not reach what the scan will see (``response``): it was held at
    the timer's top, or black and white's cap, and the look is dimmer than the
    scan will be there, said and never hidden. ``notes`` are the driver's
    own lines about blue's floor.
    """

    scales: tuple[float, ...]
    blue_gain: int | None
    counts: tuple[int, ...]
    taken: tuple[float, ...]
    capped: tuple[bool, ...]
    notes: tuple[str, ...] = field(default=())


def look_scales(exposure: Exposure, *,
                base_exposure: Sequence[int] = DirectScanner.BASE_EXPOSURE,
                base_gain: int = BLUE_GAIN_DEVICE) -> LookExposure:
    """The exposure of an RGB prescan that shows what ``exposure``'s scan will
    hold.

    The scan is RGBI where infrared is on, and blue then returns
    ``exposure.blue_ratio`` times brighter than in an RGB pass at the same
    exposure -- the headroom metering aims blue lower for -- and its gain
    may be lowered. The look is an RGB pass, so it is sent the exposure whose
    *pixel factor* is the scan's: ``exposure.response`` per channel, which
    already holds that ratio and blue's gain. For red and green that is the
    scale itself. For blue it is the scan's scale times the ratio, held to
    the timer's top (`exposure_ceiling`) -- where it cannot reach, the
    channel is ``capped`` -- and to blue's floor, with its gain lowered
    exactly as the scan's would be (`DirectScanner.metering_floor`). The
    device's own gain is kept unless the floor forces it down.

    Without infrared and with blue's gain left alone the response *is* the
    scale sent, and so is the look's: the same scales, the same gain.
    """
    ceilings = [exposure_ceiling(exposure.film, c, base_exposure[c])
                for c in range(3)]
    if not exposure.infrared:
        # The scan is RGB: the look is the scan's own exposure, gain and all.
        taken = tuple(float(v) for v in exposure.response[:3])
        return LookExposure(
            scales=tuple(float(v) for v in exposure.scales[:3]),
            blue_gain=exposure.blue_gain,
            counts=tuple(int(v) for v in exposure.counts[:3]),
            taken=taken, capped=(False, False, False))
    wanted = [float(v) for v in exposure.response[:3]]
    sent = [max(0.01, min(ceilings[c], wanted[c])) for c in range(3)]
    capped = [wanted[c] > ceilings[c] * (1 + 1e-9) for c in range(3)]
    sent, blue_gain, _short, notes = DirectScanner.metering_floor(
        sent, base_exposure, base_gain, target=EXPOSURE_TARGET, infrared=False)
    gain_factor = (blue_gain_response(blue_gain) / blue_gain_response(base_gain)
                   if blue_gain is not None else 1.0)
    taken = (sent[0], sent[1], sent[2] * gain_factor)
    counts = tuple(
        int(min(65535, round(base_exposure[c] * sent[c]))) for c in range(3))
    return LookExposure(
        scales=tuple(sent[:3]), blue_gain=blue_gain, counts=counts,
        taken=taken, capped=tuple(capped), notes=tuple(notes))


@dataclass(frozen=True)
class Verdict:
    """What an exposure does to one frame.

    ``levels`` and ``clipped`` are per channel: the 99.5th percentile the scan
    would read and the fraction of the slice at the rail. ``over`` is any
    channel past `OVER_CLIPPED`. ``under`` is a channel peaking below
    `UNDER_LEVEL` *that was free to give more*: a channel held at the timer's
    top or black and white's cap is ``capped`` and never ``under``, because
    nothing the operator can do on the sheet brings it up -- a negative's blue
    sits there as a matter of course. ``reasons`` is what the caption says.
    """

    levels: tuple[float, ...]
    clipped: tuple[float, ...]
    over: bool
    under: bool
    capped: tuple[bool, ...]
    reasons: tuple[str, ...] = field(default=())

    @property
    def marked(self) -> bool:
        """Whether the sheet draws the red wash over this frame."""
        return self.over or self.under


def judge(stats: FrameStats, exposure: Exposure) -> Verdict:
    """Predict one frame at an exposure and say what is wrong with it.

    A channel's ``clipped`` is `FrameStats.clipped` at the factor from the
    prescan's exposure to this one, so where the prescan has its rail
    fractions it includes every sample already at the sensor's rail, and the
    reason says how many (and that a prescan again at this exposure would
    show the rest, where this is not the exposure it was read at). A frame
    judged on the corrected picture says that, as its last word on clipping.
    """
    levels, clipped, capped, reasons = [], [], [], []
    over = under = False
    judged_on_corrected = False
    for c in range(3):
        factor = exposure.response[c] / stats.taken[c]
        level = stats.level(c, factor)
        part = stats.clipped(c, factor)
        levels.append(level)
        clipped.append(part)
        # At the timer's top and short of the target: said, never "under".
        # Reaching the target from a ceiling is not a thing to flag.
        bound = exposure.limited[c] in ("timer", "cap") and level < EXPOSURE_TARGET
        capped.append(bound)
        if part > OVER_CLIPPED:
            over = True
            said = f"clips: {100 * part:.1f}% of {_NAMES[c]}"
            already = stats.source_clipped[c]
            if already >= ALREADY_AT_RAIL:
                said += (f" ({100 * already:.1f}% already at the rail where "
                         "it was read")
                # Only where this is not the exposure it was read at: there
                # it is the measurement, and a prescan would say the same.
                if factor <= 0 or abs(math.log2(factor)) >= READ_AT_THIS_STOPS:
                    said += ": prescan again to see"
                said += ")"
            reasons.append(said)
            judged_on_corrected = judged_on_corrected or stats.rail is None
    if judged_on_corrected:
        # No raw behind this prescan: its clipping is read off the corrected
        # picture, where a dimmed pass hides what the sensor clipped.
        reasons.append("clipping judged on the corrected picture")
    for c in range(3):
        if capped[c]:
            continue
        if levels[c] < UNDER_LEVEL:
            under = True
            reasons.append(f"thin: {_NAMES[c]} peaks at {levels[c]:.2f}")
    for c in range(3):
        if capped[c]:
            where = ("black and white's cap" if exposure.limited[c] == "cap"
                     else "the timer's top")
            reasons.append(f"{_NAMES[c]} at {where}")
    return Verdict(
        levels=tuple(levels), clipped=tuple(clipped),
        over=over, under=under,
        capped=tuple(capped),
        reasons=tuple(reasons))


def display_cuts(stats_list: Sequence[FrameStats], default: Exposure,
                 low: float = 0.5, high: float = 99.5) -> np.ndarray:
    """The log2 cut points the whole roll is shown through: shape (3, 2).

    Measured **once**, over every frame pooled at the default exposure, and
    then held while the sliders move -- re-measured per redraw they would
    take every slider move back out of the picture. Per channel, like
    `preview.levels`, but over the roll and not the frame. A channel with no
    range gets a one-stop one, never a zero (`render` divides by it).
    """
    cuts = np.empty((3, 2))
    for c in range(3):
        pooled = []
        for stats in stats_list:
            values = stats.values[c]
            if values.size > POOL_PER_FRAME:
                values = values[np.linspace(0, values.size - 1, POOL_PER_FRAME
                                            ).astype(int)]
            factor = default.response[c] / stats.taken[c]
            pooled.append(np.clip(values * factor, LOG_FLOOR, 1.0))
        if not pooled:
            cuts[c] = (-8.0, 0.0)
            continue
        logs = np.log2(np.concatenate(pooled))
        lo, hi = np.percentile(logs, [low, high])
        if not hi - lo > 1e-6:
            hi = lo + 1.0
        cuts[c] = (lo, hi)
    return cuts


def clip_mask(base_fraction: np.ndarray, exposure: Exposure,
              rail: CellRail | None = None) -> np.ndarray:
    """Which pixels of a frame the exposure puts at the rail, per channel:
    a bool array shaped as ``base_fraction``.

    With ``rail`` (`cell_rail`) it is where the sensor would clip -- the
    pixel's rail fraction times the response reaches 1, or it was already at
    the rail where it was read, which holds at every exposure. Without, it is
    the corrected picture's prediction against `RAIL`, as it always was.
    """
    base = np.asarray(base_fraction, dtype=np.float32)[..., :3]
    response = np.asarray(exposure.response, dtype=np.float32)
    if rail is None:
        return base * response >= RAIL
    if rail.base.shape != base.shape:
        raise ValueError(f"the rail {rail.base.shape} is not the picture's "
                         f"{base.shape}")
    return (rail.base * response >= 1.0) | rail.source


def render(base_fraction: np.ndarray, exposure: Exposure, cuts: np.ndarray,
           invert: bool, verdict: Verdict | None = None,
           rail: CellRail | None = None) -> np.ndarray:
    """One frame as the sheet shows it at an exposure: uint8, H x W x 3.

    ``base_fraction`` is the frame as it is at the device's base exposure
    (`to_base`), a float array of fractions of full scale; it should be the
    frame's own picture, because every pixel of it is judged. The prediction
    is ``pixel * response`` per channel, linear through zero and clipped at
    1.0, shown as log2 through the frozen ``cuts``, inverted for a negative
    (``invert``). A frame whose ``verdict`` is marked is washed with
    `MARK_RGB` at `TINT_ALPHA`; one that is *over* also has every pixel that
    would reach the rail in any channel painted solid `MARK_RGB`. Where that
    is read is `clip_mask`'s: on ``rail`` -- the frame's rail fractions at
    this size -- where it is given, else on the predicted value, per channel.
    """
    base = np.asarray(base_fraction, dtype=np.float32)[..., :3]
    response = np.asarray(exposure.response, dtype=np.float32)
    predicted = base * response
    lo = np.asarray(cuts, dtype=np.float32)[:, 0]
    span = np.maximum(np.asarray(cuts, dtype=np.float32)[:, 1] - lo, 1e-6)
    logs = np.log2(np.clip(predicted, LOG_FLOOR, 1.0))
    shown = np.clip((logs - lo) / span, 0.0, 1.0)
    if invert:
        shown = 1.0 - shown
    out = np.rint(shown * 255.0).astype(np.uint8)
    if verdict is not None and verdict.marked:
        wash = np.asarray(MARK_RGB, dtype=np.float32)
        out = np.rint(out * (1.0 - TINT_ALPHA) + wash * TINT_ALPHA
                      ).astype(np.uint8)
        if verdict.over:
            out[clip_mask(base, exposure, rail).any(axis=2)] = MARK_RGB
    return out
