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
"""
from __future__ import annotations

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

#: How the default exposure is taken from the walk's frames. Median and mean
#: are per channel, in log space (exposure is multiplicative); "none clip" is
#: the largest exposure at which no frame is over, which is the exposure of
#: the frame nearest the rail.
RULES = ("median", "mean", "none clip")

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

#: A sample at or above this fraction of full scale is at the rail. The same
#: line `auto_exposure` draws to call a probe's level clipped.
RAIL = 0.999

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


@dataclass(eq=False)
class FrameStats:
    """What one prescan says about exposure, from one reading of it.

    ``taken`` is the scale each channel was exposed at (a walk's prescan, 1.0);
    ``levels`` the 99.5th percentile of `metering_slice`, a fraction of full
    scale, at that exposure; ``values`` the slice's samples, sorted, per
    channel, so the fraction at the rail at any other exposure is one
    `numpy.searchsorted` and not another pass over the picture.
    """

    taken: tuple[float, ...]
    levels: tuple[float, ...]
    values: tuple[np.ndarray, ...]

    def level(self, channel: int, factor: float) -> float:
        """The 99.5th percentile were the exposure ``factor`` times what the
        prescan's was: linear, and held at the rail."""
        return float(min(1.0, self.levels[channel] * max(0.0, factor)))

    def clipped(self, channel: int, factor: float) -> float:
        """The fraction of the slice at the rail at ``factor`` times the
        prescan's exposure."""
        values = self.values[channel]
        if values.size == 0 or factor <= 0:
            return 0.0
        first = int(np.searchsorted(values, RAIL / factor, side="left"))
        return float(values.size - first) / values.size


def frame_stats(prescan: np.ndarray,
                taken_scales: Sequence[float] = (1.0, 1.0, 1.0)) -> FrameStats:
    """Read a prescan once: the film's slice, its percentile, its samples.

    ``prescan`` is H x W x C with at least the three visible channels, an
    integer array (8-bit or 16-bit) or floats already in 0..1. The slice is
    where metering reads (`framing.metering_slice`, the film and not the clear
    aperture), found on the prescan as it is -- the same dark-pass rule
    `auto_exposure` keeps.
    """
    image = np.asarray(prescan)
    if image.ndim != 3 or image.shape[2] < 3:
        raise ValueError("a prescan is height x width x at least 3 channels")
    image = image[..., :3]
    taken = tuple(float(v) for v in taken_scales)[:3]
    if len(taken) != 3 or min(taken) <= 0:
        raise ValueError("taken_scales are three positive scales")
    crop = _fractions(image[metering_slice(image)])
    levels = tuple(
        float(np.percentile(crop[..., c], PERCENTILE)) if crop.size else 0.0
        for c in range(3)
    )
    values = tuple(np.sort(crop[..., c].ravel()) for c in range(3))
    return FrameStats(taken, levels, values)


def to_base(prescan: np.ndarray, taken_scales: Sequence[float] = (1.0, 1.0, 1.0),
            max_side: int | None = None) -> np.ndarray:
    """A prescan as the picture at scale 1.0: float32 fractions of full scale
    per unit of base exposure, which is what `render` takes.

    ``max_side`` block-averages it down to at most that many pixels a side --
    the cell the sheet draws, made once, so a slider move never reads the
    prescan again.
    """
    taken = np.asarray([float(v) for v in taken_scales][:3], dtype=np.float32)
    out = _fractions(np.asarray(prescan)[..., :3]).astype(np.float32) / taken
    if max_side and max(out.shape[:2]) > max_side:
        step = int(np.ceil(max(out.shape[:2]) / max_side))
        h, w = (out.shape[0] // step) * step, (out.shape[1] // step) * step
        out = out[:h, :w].reshape(h // step, step, w // step, step, 3
                                  ).mean(axis=(1, 3))
    return out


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
    """Predict one frame at an exposure and say what is wrong with it."""
    levels, clipped, capped, reasons = [], [], [], []
    over = under = False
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
            reasons.append(f"clips: {100 * part:.1f}% of {_NAMES[c]}")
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


def render(base_fraction: np.ndarray, exposure: Exposure, cuts: np.ndarray,
           invert: bool, verdict: Verdict | None = None) -> np.ndarray:
    """One frame as the sheet shows it at an exposure: uint8, H x W x 3.

    ``base_fraction`` is the frame as it is at the device's base exposure
    (`to_base`), a float array of fractions of full scale; it should be the
    frame's own picture, because every pixel of it is judged. The prediction
    is ``pixel * response`` per channel, linear through zero and clipped at
    1.0, shown as log2 through the frozen ``cuts``, inverted for a negative
    (``invert``). A frame whose ``verdict`` is marked is washed with
    `MARK_RGB` at `TINT_ALPHA`; one that is *over* also has every pixel that
    would reach the rail in any channel painted solid `MARK_RGB`. The rail is
    read on the predicted value, per channel.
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
            out[(predicted >= RAIL).any(axis=2)] = MARK_RGB
    return out
