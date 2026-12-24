"""Scanner control over the direct USB transport.

This drives the scanner the way the vendor's own software does, which differs
from SANE's ``pieusb`` backend in one decisive respect.

``pieusb`` leaves "shading analysis" enabled. The scanner then answers
``MUST_CALIBRATE`` when the scan starts, and the backend tries to read an
82752-byte shading block whose geometry it is openly unsure about (its own
comment reads *"although it's 45 lines, ccd_mask_size pixels, 16 bit depth in
all cases"*). This scanner delivers exactly 32768 bytes of that block and then
stops, the read times out after 30 s, and the device drops off the USB bus.

CyberView sets bit ``0x08`` -- skip shading analysis -- in the mode's quality
byte, documented in ``pieusb_scancmd.c``'s own reference dump of CyberView
traffic, and so never performs that read. This module does the same.
"""
from __future__ import annotations

import copy
import json
import math
import os
import functools
import random
import inspect
import tempfile
import shutil
import threading
import time
import weakref
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Concatenate, ParamSpec, TypeVar

import numpy as np

from . import hostload, locks, storage
from .defects import (
    column_defect_sigma,
    destripe,
    dilate_defects,
    find_column_defects,
    flat_defect_sigma,
    resample_reference,
)
from .framing import (
    BLANK_CONTRAST,
    FRAME_MODEL,
    MAX_CORRECTION_UNITS,
    StripWalk,
    frame_offset,
    CALIBRATION_FRAME,
    CCD_MASK_SIZE,
    CLEAR_RATIO,
    FILM_LEVEL,
    FULL_FRAME,
    MIN_INSET_X,
    MIN_INSET_Y,
    VENDOR_PICTURE_COORDS,
    film_bounds,
    metering_region,
    metering_slice,
    frame_contrast,
    gap_edges,
    registration,
    HOLD_TOLERANCE_UNITS,
    hold_plan,
    measure_shift,
)
from .protocol import (
    ASC_END_OF_DATA,
    ASC_NOT_READY,
    BYTE_ORDER_INTEL,
    CHANNEL_ORDER,
    COORD_PER_INCH,
    DEPTH_8,
    DEPTH_16,
    FILM_BW,
    FILM_KODACHROME,
    FILM_NEGATIVE,
    FILM_POSITIVE,
    FILM_TYPES,
    FORMAT_INDEX,
    FORMAT_LINE,
    FORMAT_PIXEL,
    INDEX_HEADER,
    MAX_BATCH_LINES,
    MEDIA_PRESENT,
    METER_EACH,
    METER_FIXED,
    METER_MODES,
    METER_NONE,
    METER_ONCE,
    MM_PER_COMMAND,
    MM_PER_INCH,
    MM_PER_UNIT,
    say,
    units_for_param,
    untagged_lines,
    ONE_PASS_COLOR,
    ONE_PASS_RGBI,
    PROTOCOL_REVISION,
    QUALITY_CALIBRATE,
    QUALITY_FAST_INFRARED,
    QUALITY_SHARPEN,
    QUALITY_SKIP_SHADING,
    READ_BUDGET_BYTES,
    ROLL_METER_MODES,
    SCSI_COPY,
    SCSI_INQUIRY,
    SCSI_MODE_SELECT,
    SCSI_PARAM,
    SCSI_READ,
    SCSI_READ_GAIN_OFFSET,
    SCSI_READ_STATE,
    SCSI_REQUEST_SENSE,
    SCSI_SCAN,
    SCSI_SET_SCAN_HEAD,
    SCSI_SLIDE,
    SCSI_TEST_UNIT_READY,
    SCSI_VENDOR_E7,
    SCSI_WRITE,
    SCSI_WRITE_GAIN_OFFSET,
    SLIDE_INIT,
    SLIDE_NEXT,
    SLIDE_PREV,
    SLIDE_RELOAD,
    SUB_CAL_DATA,
    SUB_CALIBRATION_INFO,
    SUB_CMD_17,
    SUB_EXPOSURE,
    SUB_HIGHLIGHT_SHADOW,
    SUB_SCAN_FRAME,
    CalibrationRequired,
    DeviceSuspect,
    EndOfData,
    Inquiry,
    NoMediaLoaded,
    ScanParameters,
    ScanReadError,
    ShadingUnavailable,
    Sense,
    StoppedBeforePass,
    Settings,
    State,
    _cmd,
    _is_unity,
    batch_for,
    describe_sense,
    INFRARED_IS_BLIND_TO,
    locks_white_balance,
    supports_infrared,
)
from .direction import ReadDirection, read_direction
from .light import light_of_pass
from .shading import ShadingReference, apply_shading, calculate_shading
from .usb_transport import CheckCondition, NoDataYet, Transport, UsbError

#: This module was one file; tools and tests import these names from here,
#: so the split re-exports every one of them.
__all__ = [
    "ASC_END_OF_DATA",
    "ASC_NOT_READY",
    "BLANK_CONTRAST",
    "BYTE_ORDER_INTEL",
    "CALIBRATION_FRAME",
    "CCD_MASK_SIZE",
    "CHANNEL_ORDER",
    "CLEAR_RATIO",
    "COORD_PER_INCH",
    "CalibrationRequired",
    "CheckCondition",
    "DEPTH_16",
    "DEPTH_8",
    "DirectScanner",
    "EndOfData",
    "FILM_BW",
    "FILM_KODACHROME",
    "FILM_LEVEL",
    "FILM_NEGATIVE",
    "FILM_POSITIVE",
    "FILM_TYPES",
    "FORMAT_INDEX",
    "FORMAT_LINE",
    "FORMAT_PIXEL",
    "FULL_FRAME",
    "INDEX_HEADER",
    "Inquiry",
    "MAX_BATCH_LINES",
    "MEDIA_PRESENT",
    "METER_EACH",
    "METER_FIXED",
    "METER_MODES",
    "METER_NONE",
    "METER_ONCE",
    "MIN_INSET_X",
    "MIN_INSET_Y",
    "MM_PER_INCH",
    "VENDOR_PICTURE_COORDS",
    "NoDataYet",
    "NoMediaLoaded",
    "ONE_PASS_COLOR",
    "ONE_PASS_RGBI",
    "PROTOCOL_REVISION",
    "QUALITY_CALIBRATE",
    "QUALITY_FAST_INFRARED",
    "QUALITY_SHARPEN",
    "QUALITY_SKIP_SHADING",
    "READ_BUDGET_BYTES",
    "ROLL_METER_MODES",
    "RollFrame",
    "SCSI_COPY",
    "SCSI_INQUIRY",
    "SCSI_MODE_SELECT",
    "SCSI_PARAM",
    "SCSI_READ",
    "SCSI_READ_GAIN_OFFSET",
    "SCSI_READ_STATE",
    "SCSI_REQUEST_SENSE",
    "SCSI_SCAN",
    "SCSI_SET_SCAN_HEAD",
    "SCSI_SLIDE",
    "SCSI_TEST_UNIT_READY",
    "SCSI_VENDOR_E7",
    "SCSI_WRITE",
    "SCSI_WRITE_GAIN_OFFSET",
    "SHADING_SKIPPED_EXPLICIT",
    "SLIDE_INIT",
    "SLIDE_NEXT",
    "SLIDE_PREV",
    "SLIDE_RELOAD",
    "SUB_CALIBRATION_INFO",
    "SUB_CAL_DATA",
    "SUB_CMD_17",
    "SUB_EXPOSURE",
    "SUB_HIGHLIGHT_SHADOW",
    "SUB_SCAN_FRAME",
    "BLUE_RGBI_HEADROOM",
    "BLUE_RGBI_HEADROOM_BY_FILM",
    "BLUE_RGBI_HEADROOM_BW",
    "BLUE_RGBI_HEADROOM_POSITIVE",
    "BLUE_RGBI_HEADROOM_UNMEASURED",
    "BLUE_EXPOSURE_FLOOR",
    "BW_EXPOSURE_CAP",
    "exposure_ceiling",
    "BLUE_GAIN_RESPONSE",
    "BLUE_GAIN_DEVICE",
    "ColourPass",
    "blue_at_floor",
    "blue_gain_for",
    "settings_in_log",
    "blue_gain_response",
    "blue_rgbi_headroom",
    "EXPOSURE_TARGET",
    "OVER_TARGET_TOLERANCE",
    "ScanParameters",
    "ScanReadError",
    "ShadingUnavailable",
    "Sense",
    "StoppedBeforePass",
    "Settings",
    "ShadingReference",
    "State",
    "Transport",
    "UsbError",
    "_cmd",
    "_is_unity",
    "apply_shading",
    "batch_for",
    "calculate_shading",
    "column_defect_sigma",
    "describe_sense",
    "destripe",
    "dilate_defects",
    "film_bounds",
    "metering_region",
    "metering_slice",
    "gap_edges",
    "find_column_defects",
    "flat_defect_sigma",
    "frame_contrast",
    "INFRARED_IS_BLIND_TO",
    "locks_white_balance",
    "supports_infrared",
    "registration",
    "resample_reference",
]


#: Where metering puts each channel's 99.5th percentile, as a fraction of full
#: scale. See :meth:`DirectScanner.auto_exposure`.
#:
#: **0.80, chosen by measurement** with `tools/exposure_headroom.py`, which
#: simulates a higher exposure on stored raw bytes and runs the real shading
#: correction over it. Two things bound it, and they disagree:
#:
#: * *Clipping.* The correction's per-column gain exceeds 1 wherever the lamp
#:   falls off, so edge columns reach the ceiling first -- this is why pieusb
#:   holds its own target at 0.85. Measured here over six entries, four frames
#:   and three resolutions, it costs almost nothing: worst case 0.001% of blue
#:   at 0.80, 0.019% at 0.90 and 0.116% at 0.95.
#: * *Linearity.* A CCD compresses before it saturates. Measured on the 9-pass
#:   3600 dpi ladder, departure from linear is under 0.1% below a third of
#:   scale and grows to 1.5-1.9% in the 75-95% band.
#:
#: So clipping would allow well past 0.90 and linearity argues for stopping
#: sooner. 0.80 takes the second: it is :data:`CLIP_START`, the knee above
#: which a sample is no longer trusted to be linear.
#:
#: It replaced 0.70, the most conservative figure of any driver read for
#: comparison -- pieusb 0.85, nkscan 0.97 -- which left about a fifth of a stop
#: unused for no measured reason.
EXPOSURE_TARGET = 0.80

#: A 16-bit sample's full scale, in DN.
FULL_SCALE = 65535.0
#: Where this sensor's response stops being trusted as linear: 0.80 of full
#: scale. A CCD compresses before it saturates -- departure from linear grows
#: to 1.5-1.9% in the 75-95% band on the nine-pass 3600 dpi ladder -- so a
#: sample above this is a measurement of the knee, not of the film. Metering
#: aims no higher (:data:`EXPOSURE_TARGET`). The archived bracket merge
#: (docs/multi-exposure/) stopped weighting samples here, which is where the
#: number came from.
CLIP_START = 0.80 * FULL_SCALE


#: What :meth:`DirectScanner.scan` records in ``meta["shading_skipped"]`` when
#: the caller asked for raw pixels outright, by passing ``shading=False``.
#:
#: **It is the only reason this driver still writes.** A pass that *wanted*
#: correction and could not get one raises :class:`ShadingUnavailable` rather
#: than returning raw pixels quietly, so on anything scanned today a skipped
#: correction is always a choice.
#:
#: Entries filed before that was true carry other reasons -- four in this
#: library, reading "no shading reference in this session" or "this pass is
#: 10344 columns but the reference covers 5172" -- and those were a shortfall,
#: not a choice. :func:`rps7200.library.corrected` compares against this
#: constant to tell the two apart, and `verify` already draws the same line.
#: They must not drift, which is why the string lives here rather than being
#: written out in both places.
SHADING_SKIPPED_EXPLICIT = "shading=False (explicit)"


#: How far *above* its target a channel may land and still be accepted.
#:
#: Deliberately much tighter than the tolerance below the target. Landing under
#: costs a little noise in the shadows; landing over clips, and a clipped
#: highlight cannot be recovered by anything downstream. 0.02 keeps the top of
#: the acceptance band at 0.82 for the shipped 0.80 target -- just past it, and
#: well short of the rail.
OVER_TARGET_TOLERANCE = 0.02


#: How much brighter blue comes back in an RGBI pass than in an RGB one at the
#: same exposure. :meth:`DirectScanner.auto_exposure` divides blue's target by
#: this when the scan that follows will be RGBI, because the probe is always
#: RGB.
#:
#: **It depends on the film, and by roughly a factor of two.** Two matched
#: measurements, each the same frame in both modes minutes apart, with red and
#: green confirming the mode is the only variable (they move by 0.97-1.00):
#:
#: * **colour negative: 4.98-5.02.** ``20260909T103542Z_unknown-film_600dpi``
#:   against ``20260909T104022Z_unknown-film_600dpi_ir``. Flat across density --
#:   5.02 in the densest decile against 4.95 in the brightest.
#: * **black and white: ~9.6** (8.3-10.5 across percentiles).
#:   ``20260910T120705Z_unknown-film_300dpi`` against
#:   ``20260910T121135Z_unknown-film_600dpi_ir``. *Not* flat across density:
#:   10.2 at the densest end against 8.3 at the brightest.
#: * **slide: 17.7-20.4** (medians of two pairs), on an expired, visibly blue
#:   transparency, 2026-10-03: ``20261003T142422Z_unknown-film_300dpi`` and
#:   ``20261003T142524Z_unknown-film_300dpi`` against
#:   ``20261003T143434Z_unknown-film_1800dpi_ir``, red and green at 0.90-1.03.
#:   Not flat either, and in the same sense as black and white: 25-26 at the
#:   densest fifth, 15-20 at the brightest. Metered with the 11 every unmeasured
#:   film used to get, that scan had 27% of its blue at the rail and 41% above
#:   0.80 -- the first measurement past the "safe" value.
#:
#: An earlier reading of this file said one constant was the right model. That
#: was measured on one colour negative and over-generalised: the flat-across-
#: density test shows the effect is multiplicative *within* a film, not that it
#: is the same *between* films. Using the colour-negative 5.2 on black and white
#: put 34% of the blue channel at the rail, unrecoverable, on a scan that had
#: already cost its 212 s infrared floor.
#:
#: The density dependence on black and white points at an additive leak into the
#: blue record rather than a change of gain -- a leak is relatively largest where
#: the true blue signal is smallest, which is what the 10.2-to-8.3 slope says.
#: On a colour negative the mask suppresses blue so hard that the leak dominates
#: everywhere, which would make it *look* multiplicative. Not settled; the
#: numbers above are.
#:
#: Every value here sits above its measurement on purpose. The error is
#: asymmetric: too high only darkens a channel that is already noise-limited and
#: carries no fixed column pattern, while too low clips blue, which nothing
#: downstream can undo.
BLUE_RGBI_HEADROOM = 5.2

#: Black and white: above its 8.3-10.5, as the colour negative's is above its 5.
#: The value every unmeasured film shared until a slide measured past it.
BLUE_RGBI_HEADROOM_BW = 11.0

#: A slide: above the 15-20 its brightest fifth measured, which is the part
#: metering's 99.5th percentile lands on, with a fifth to spare. One expired
#: film so far; a second slide may move it, in which direction nobody knows.
BLUE_RGBI_HEADROOM_POSITIVE = 24.0

#: For film whose ratio has not been measured. The largest known value plus
#: margin, because an unmeasured film is exactly where a guess should fail safe
#: -- and the previous guess, 11, was the one a slide then blew through.
BLUE_RGBI_HEADROOM_UNMEASURED = 26.0

#: Per film type. Kodachrome has no matched pair of its own and takes the safe
#: value until it has one. :attr:`DirectScanner.last_metering` records blue's
#: achieved level on every metered scan, so these become checkable from
#: ordinary work.
BLUE_RGBI_HEADROOM_BY_FILM = {
    FILM_NEGATIVE: BLUE_RGBI_HEADROOM,
    FILM_BW: BLUE_RGBI_HEADROOM_BW,
    FILM_POSITIVE: BLUE_RGBI_HEADROOM_POSITIVE,
    FILM_KODACHROME: BLUE_RGBI_HEADROOM_UNMEASURED,
}


def blue_rgbi_headroom(film: str) -> float:
    """How much to hold blue back when an RGBI pass follows an RGB probe."""
    return BLUE_RGBI_HEADROOM_BY_FILM.get(film, BLUE_RGBI_HEADROOM_UNMEASURED)


#: The shortest exposure the scanner gives blue. Below it a smaller count is
#: taken without complaint and changes nothing. Measured 2026-10-03 on an
#: expired, blue slide: the RGB probe read blue 0.1217 at 6506 and 0.059 at
#: 3151 -- linear -- but 0.0571 at 1476 and ~0.06 at 1494, where linear says
#: 0.028: as though ~3050-3200 had been asked for. The RGBI scans agreed,
#: blue's median 0.676 at 3151 and 0.658 at 1476. 3100 is the middle of that.
#: Where metering wants less, the exposure has run out at the bottom, and only
#: the gain is left (:func:`blue_gain_for`).
BLUE_EXPOSURE_FLOOR = 3100

#: Where a black-and-white pass's exposure stops, in counts, R, G, B: inside
#: the region where the scanner was measured fast. 2026-10-04, 41 B&W passes
#: at 3600 dpi, red at its 65535 ceiling in every one: with green at or
#: under 62063 *and* blue at or under 55753, every pass took 164 s; past
#: that, 308-316 s, and with both near the top 463-468 s -- the time steps
#: with green + blue (fast up to 117.7k, slow from 123.9k), bought for at
#: most a few percent more exposure, invisible against the grain at 3600
#: dpi. A cap of 62000 on both, tried first, put the pair at 124000 and the
#: pass at 308 s: the line is not per channel at 62k. Whether it is the sum
#: or a lower line for blue the passes cannot tell apart, so both caps sit
#: at the edge of what was measured fast. Red was never slowed and keeps
#: its timer.
#:
#: Black and white only, which is where Stefan chose it (2026-10-04). The
#: slides' RGB passes showed a different timing -- slowing steadily with
#: exposure from ~21k counts -- that nothing here explains yet.
BW_EXPOSURE_CAP = (65535, 62000, 55600)


def exposure_ceiling(film: str, channel: int, base: int) -> float:
    """The largest exposure scale metering may give ``channel`` on ``film``.

    The 16-bit timer's, 65535 counts over the device's ``base`` -- except
    on black and white, whose green and blue stop at
    :data:`BW_EXPOSURE_CAP`. A base of 0, reported once just after the
    scanner re-enumerated, falls back to 8x.
    """
    if not base:
        return 8.0
    top = (BW_EXPOSURE_CAP[channel] if film == FILM_BW and channel < 3
           else 65535)
    return top / base


#: What blue's gain field does to blue, relative to the device's own 21, as
#: ``(gain, factor)``. Measured on blue's median at one exposure:
#: ``tools/gain_probe.py`` on 2026-10-03, RGBI, a slide, 21 -> 14 / 7 / 1 gave
#: 0.883 / 0.799 / 0.729 with red and green unmoved; and 2026-09-10, RGB, 21 ->
#: 39 gave 1.484. Digital -- noise scales with it, so upwards it buys nothing --
#: but applied before the 16-bit rail: lowered, blue's top spread out below a
#: maximum few pixels reached, where an earlier saturation would have left it
#: piled flat. So downwards it is headroom the exposure cannot give.
BLUE_GAIN_RESPONSE: tuple[tuple[int, float], ...] = (
    (1, 0.729), (7, 0.799), (14, 0.883), (21, 1.0), (39, 1.484),
)
#: The gain the device holds for blue, which :data:`BLUE_GAIN_RESPONSE` is
#: relative to -- for a reference that does not say.
BLUE_GAIN_DEVICE = 21


def blue_gain_response(gain: float) -> float:
    """Blue's level at ``gain``, relative to the device's own 21.

    Linear between the measured points of :data:`BLUE_GAIN_RESPONSE` and
    held at its ends, since nothing outside them has been measured.
    """
    points = BLUE_GAIN_RESPONSE
    if gain <= points[0][0]:
        return points[0][1]
    for (g0, f0), (g1, f1) in zip(points, points[1:]):
        if gain <= g1:
            return f0 + (f1 - f0) * (gain - g0) / (g1 - g0)
    return points[-1][1]


def settings_in_log(sent: Sequence[dict[str, Any]] | None
                    ) -> dict[str, list[int]] | None:
    """The gain and offsets the device last reported in a command log.

    The last READ GAIN/OFFSET reply in ``sent`` -- a pass's or a
    calibration's ``commands["sent"]`` -- as R, G, B; None where there is
    none whole. A calibration's is what its reference was taken at: the
    device sets red's own gain during the pass, 37 or 39 on 2026-10-03/04,
    settled within its first 12 s and reported in every read after.
    """
    prefix = f"{SCSI_READ_GAIN_OFFSET:02x}"
    for sent_one in reversed(list(sent or [])):
        if not str(sent_one.get("cdb", "")).lower().startswith(prefix):
            continue
        try:
            reply = bytes.fromhex(sent_one.get("in") or "")
        except ValueError:
            continue
        if len(reply) >= 75:
            return {"gain": list(reply[72:75]), "offset": list(reply[66:69])}
    return None


def blue_gain_for(factor: float, base_gain: int) -> tuple[int, float]:
    """The blue gain that dims blue by ``factor`` from ``base_gain``, if any can.

    Returns ``(gain, achieved)``: the highest whole gain whose response is no
    more than ``factor`` of the base's -- so blue lands at or under what
    metering aimed for, never over -- and the factor it actually gives. Where
    not even the lowest measured gain dims blue that far, the lowest is
    returned, and ``achieved > factor`` says by how much it falls short.
    """
    base = blue_gain_response(base_gain)
    lowest = BLUE_GAIN_RESPONSE[0][0]
    for gain in range(int(base_gain), lowest - 1, -1):
        achieved = blue_gain_response(gain) / base
        if achieved <= factor + 1e-9:
            return gain, achieved
    return lowest, blue_gain_response(lowest) / base


def blue_at_floor(base_exposure: int, scale: float, base_gain: int
                  ) -> tuple[float, int, float, float] | None:
    """Blue's scale and gain where ``scale`` would put it under the floor.

    None where ``base_exposure x scale`` is at or above
    :data:`BLUE_EXPOSURE_FLOOR`, which is every pass but a bright one held
    far down. Otherwise ``(scale, gain, achieved, factor)``: the exposure
    held at the floor, where the scanner really puts it; the gain that takes
    blue the rest of the way down (`blue_gain_for`); what that gain gives;
    and the ``factor`` that was wanted. One rule for every pass that sets
    blue -- metering's, and a slide's RGB pass beside its RGBI one.
    """
    if not base_exposure:
        return None
    wanted = base_exposure * scale
    if wanted >= BLUE_EXPOSURE_FLOOR:
        return None
    factor = wanted / BLUE_EXPOSURE_FLOOR
    gain, achieved = blue_gain_for(factor, base_gain)
    return BLUE_EXPOSURE_FLOOR / base_exposure, gain, achieved, factor


def exposure_was_metered(auto_exposure: bool,
                         metering: dict[str, Any] | None) -> bool:
    """Whether a pass's exposure was *metered* -- an outcome -- rather than
    *asked for*, which is what `scan.exposure_metered` records and
    `library.signature` reads.

    A pass that metered itself, or one handed a metering record by a roll
    that metered it. Not one handed a ``fixed`` record: that is the contact
    sheet's decision, a request like any commanded exposure, and filed as
    metered `signature` would drop its scale and call two rolls at different
    exposures the same scan.
    """
    if auto_exposure:
        return True
    return metering is not None and metering.get("method") != METER_FIXED


@dataclass
class ColourPass:
    """The RGB pass a slide takes beside its RGBI one, for its colour.

    See :meth:`DirectScanner.wants_colour_pass`. Carried whole -- pixels, raw
    pixels and `capture_record` -- because it is filed as an entry of its
    own, and taken the moment the pass was, for the reason
    `RollFrame.prescan_capture` is: by the time anybody files it the
    scanner's last pass is another one.
    """

    image: np.ndarray
    meta: dict[str, Any]
    raw_image: np.ndarray | None
    capture: dict[str, Any]


@dataclass
class RollFrame:
    """One picture from a roll, as :meth:`DirectScanner.scan_roll` yields it.

    ``image`` and ``meta`` are None and empty on a frame that failed, or on a
    dry run; ``error`` says which. A failed frame is still yielded, because a
    roll takes hours and the caller needs to know what it lost without losing
    the rest.
    """

    index: int                          # 0-based, its place on the strip
    position: int | None                # what READ_STATE said the transport held
    image: np.ndarray | None
    meta: dict[str, Any]
    prescan: np.ndarray | None
    registration: dict[str, Any]
    error: str | None = None
    # The same two pictures before flat-fielding, for the library, which stores
    # raw pixels and recomputes the correction on the way out. Carried on the
    # frame rather than read off the scanner afterwards: a frame's prescan is
    # taken several passes before its image, so anything like `last_raw` would
    # hand the prescan the image's pixels.
    raw_image: np.ndarray | None = None
    raw_prescan: np.ndarray | None = None
    # The prescan pass's own meta. `meta` above belongs to the frame scan, and
    # a dry run has no frame scan at all, so without this the survey's entries
    # had nothing to describe themselves with.
    prescan_meta: dict[str, Any] = field(default_factory=dict)

    #: The frame's prescan as it arrived, present only when a correction
    #: actually moved the film. Carried rather than re-read: by the time
    #: anybody asks, the corrector's own last pass has already rebound
    #: `last_pixels_raw`, so the scanner no longer holds the bytes this
    #: picture was made from.
    prescan_before: np.ndarray | None = None

    #: The prescan pass's own `capture_record` -- its bytes, its CCD mask and
    #: the reference in force -- taken the moment the pass was, for the same
    #: reason as `raw_prescan`. Read from the scanner when the frame is
    #: yielded, it is the frame scan's on a real roll, and on a walk whatever
    #: pass ran last: a hold's verification prescan that raised after its
    #: read left its bytes there, and the walk filed them beside the prescan
    #: it had not replaced -- the same shape, and a different photograph.
    prescan_capture: dict[str, Any] | None = None
    #: The same three for `prescan_before`, so the picture a hold or an aim
    #: replaced is filed raw as well rather than only drawn as a TIFF.
    raw_prescan_before: np.ndarray | None = None
    prescan_before_meta: dict[str, Any] = field(default_factory=dict)
    prescan_before_capture: dict[str, Any] | None = None

    #: The frame scan's own `capture_record`, where a pass ran after it --
    #: the colour pass below -- and the scanner's last pass is that one.
    capture: dict[str, Any] | None = None
    #: The RGB pass taken for this frame's colour: a slide scanned with
    #: infrared, on a roll asked for it (`scan_roll(colour_pass=True)`).
    #: ``image`` stays the RGBI pass, so a caller that knows nothing of this
    #: one gets exactly the frame it always got.
    colour: ColourPass | None = None
    #: A place whose prescan held no picture (`frame_contrast` below the
    #: roll's ``blank_contrast``): skipped, not the end of the film (Stefan's
    #: "blank-frame" decision, 2026-10-13). ``image`` is None and ``error``
    #: None, as on a dry run, so **every consumer tests this first**: it is
    #: no frame of the roll -- not numbered, not counted, not scanned -- and
    #: its prescan is kept. ``registration`` says ``blank`` and ``contrast``.
    blank: bool = False

    @property
    def ok(self) -> bool:
        return self.error is None and self.image is not None


def raw_bytes_disagree(shape: tuple[int, ...], layout: dict[str, Any] | None,
                       meta: dict[str, Any] | None = None,
                       size: int | None = None) -> dict[str, tuple]:
    """Where raw bytes laid out like this cannot be the pass with this shape.

    Empty when they can. Every writer that files bytes beside pixels asks this
    first: bytes of another pass decode to a different photograph, which is
    the one failure the library exists to make impossible. Here rather than in
    `session`, which re-exports it, so debug filing asks the same question --
    and `library.save`, which asks it of everything filed.

    Each answer is ``(what the bytes say, what the picture is)``. Shape only:
    a pass read bottom-up is turned upright by rows, which no field here
    sees, and nothing is decoded, so it costs nothing with the device open.

    ``size`` is the bytes' own length, where the caller holds them: their
    rows are then counted from the bytes as well as taken on the layout's
    word, and where the two part, ``"bytes"`` says so -- ``(the length, the
    length this picture's rows take)``, the second the least a pass of them
    can be, since a read cut short can end part way through a row's planes.
    Judged only where the layout gives a line stride and a channel count:
    a layout handed over with another pass's bytes agrees with the picture
    and not with them, and the fields above cannot see it.
    """
    layout = dict(layout or {})
    actual = {
        "lines": shape[0],
        "width": shape[1],
        "channels": shape[2] if len(shape) > 2 else 1,
    }
    channels = layout.get("channels")
    trimmed = int((meta or {}).get("stagger_realigned") or 0)

    # The rows the bytes can decode to: what arrived, not what GET PARAMETERS
    # declared, less what the 7200 dpi realignment trimmed. Judged against the
    # declared count, every pass that ended early -- the one whose bytes
    # matter most -- and every 7200 dpi pass looked like another pass's bytes,
    # and was filed without them.
    def rows(received: int | None, declared: int | None) -> int | None:
        if received is not None and channels:
            return int(received) // int(channels) - trimmed
        return int(declared) - trimmed if declared is not None else None

    layout["lines"] = rows(layout.get("lines_received"), layout.get("lines"))
    # Only fields the layout actually declares are judged; an absent one says
    # nothing, and dropping good bytes over it would be its own bug.
    found = {
        k: (layout[k], actual[k])
        for k in actual
        if layout.get(k) is not None and layout[k] != actual[k]
    }
    stride = layout.get("line_stride") or (
        int(layout["bytes_per_line"]) + int(layout["index_header"])
        if layout.get("bytes_per_line") is not None
        and layout.get("index_header") is not None else None)
    if size is not None and stride and channels:
        held = rows(int(size) // int(stride), None)
        if held != actual["lines"]:
            found["bytes"] = (int(size), (actual["lines"] + trimmed)
                              * int(channels) * int(stride))
    return found


def _prescans_kept(capture: dict[str, Any] | None,
                   before: dict[str, Any]) -> dict[str, Any]:
    """A frame's prescan records, as `RollFrame` carries them.

    A function rather than a method: the demo runs `DirectScanner.scan_roll`
    with itself as the scanner, and it is no subclass.
    """
    return {"prescan_capture": capture,
            "raw_prescan_before": before.get("raw"),
            "prescan_before_meta": dict(before.get("meta") or {}),
            "prescan_before_capture": before.get("capture")}


@dataclass(frozen=True, kw_only=True)
class _Aim:
    """A target for :meth:`DirectScanner._hold_to_approved` that no operator set.

    That loop reads `.offset_units` and `.reference` and nothing else, so the
    ensemble can hand it a measured target through the same door. Declared here
    rather than reusing `session.Approved`, because `session` imports `direct`
    and the arrow cannot go both ways.

    Keyword-only, as `Approved.offset_units` is: the field held millimetres
    until 2026-10-13, and a caller still passing a number by position fails
    here rather than asking for a move 9.46 times too small.
    """

    offset_units: float
    reference: Any


def _signed_sent(moves: Sequence[dict[str, Any]],
                 flying: dict[str, Any] | None) -> float:
    """The signed sum of the moves a hold sent, and the one in flight: how far
    the strip went where no look could say. Each record keeps its signed
    ``asked_units`` (`DirectScanner.move_record`)."""
    total = sum(float(m.get("asked_units") or 0.0) for m in moves)
    if flying:
        total += float(flying.get("asked_units") or 0.0)
    return total


def _second_look_record(offset: float | None, note: Any) -> dict[str, Any]:
    """What a hold's second look read, as its history files it. Never raises.

    The distance in units on the hold's scale (``offset_units``), the
    reader's own on its scale (``reader_units``), each member's answer, which
    picture, and which frames it was read against: a look that abandoned a
    hold said only "further out", and the reading behind that was gone. A
    record from before 2026-10-13 holds ``mm`` and ``units`` instead.
    """
    try:
        return {"offset_units": (None if offset is None
                                 else round(float(offset), 3)),
                **{key: note.get(key) for key in (
                    "reader_units", "source", "members", "image_sha1",
                    "against_sha1")}}
    except Exception as exc:                                   # noqa: BLE001
        return {"record_error": f"second look: {type(exc).__name__}: {exc}"}


class _SecondLook:
    """`DirectScanner._rejudge_for`'s look, taken after each verification pass.

    Called as a hold's ``rejudge``. ``last`` is what the latest call read
    (`_second_look_record`) where the reader can say (``reread_note``), and
    None otherwise; `_hold_loop` files it beside the measurement of the
    pass it judged. A class, where it was a closure, so it can carry that.
    """

    def __init__(self, index: int, walk: Any, target_units: float):
        self.index, self.walk, self.target_units = index, walk, target_units
        self.last: dict[str, Any] | None = None

    def __call__(self, image: np.ndarray) -> tuple[bool, str]:
        index, walk, target = self.index, self.walk, self.target_units
        self.last = None
        reader = getattr(walk, "reader", None)
        # The bound the walk judged by: the reader's is the measured
        # frame's, and the strip-level detector's is its walk's model -- the
        # 36 mm one when `tools/roll_registration_history` replays a study,
        # which read the frame through one model and bounded its second
        # look through the other.
        bound = MAX_CORRECTION_UNITS
        if reader is not None:
            read = getattr(reader, "reread_note", None)
            if read is not None:
                offset, note = read(index, image)
                self.last = _second_look_record(offset, note)
            else:
                offset = reader.reread(index, image)
        elif walk.base is None:
            return True, ""
        else:
            model = getattr(walk, "model", None) or FRAME_MODEL
            bound = model.max_correction_units
            offset = frame_offset(image, walk.base, model=model).units
        if offset is None:
            return True, ""          # cannot see; not evidence of trouble
        if abs(offset) > abs(target) + bound:
            return False, (
                f"frame {index + 1}: after moving, the gap reads "
                f"{say(offset)} -- further out than the "
                f"{say(target)} this started from. The frame is "
                "not "
                "where any of this predicted, so it is left alone")
        return True, ""


class _ReadPacing:
    """How the host paced a pass's image READs: the longest gap between one
    READ's return and the next one's issue, and the longest time inside one.

    The gap is the host's own: whatever ran between two reads -- decoding
    nothing, but waiting on the interpreter while another thread filed a
    frame -- and the hazard the open-device rule names is the host failing to
    ask for the next read in time. The time inside a READ is mostly the
    scanner's own pacing, kept apart so the two are not read as one. The
    `waits` count says nothing here: the read blocks inside the bulk transfer
    rather than being answered "not yet", and none of 1359 stored passes
    recorded one.

    **This runs on the read path, and must never raise into it.** A fault in
    the bookkeeping would abandon the read, which is the wedge itself; so
    every step is guarded, the first fault ends the bookkeeping for the pass,
    and the record says why its fields are missing (`summary`).
    """

    #: Gaps kept for the 99th percentile: every one up to here, a uniform
    #: sample of them past it. A 7200 dpi pass makes thousands of reads.
    KEEP = 2048

    def __init__(self, clock: Callable[[], float]):
        self.clock = clock
        self.fault: str | None = None
        #: When the last image READ returned, until the next READ is issued.
        self.returned: float | None = None
        #: When the READ in flight was issued.
        self.issued: float | None = None
        self.gaps: list[float] = []
        self.seen = 0
        self.gap_max = 0.0
        self.transfer_max = 0.0
        self._sample = random.Random(0)

    def _failed(self, exc: BaseException) -> None:
        if self.fault is None:
            self.fault = f"{type(exc).__name__}: {exc}"

    def _add(self, gap: float) -> None:
        self.seen += 1
        self.gap_max = max(self.gap_max, gap)
        if len(self.gaps) < self.KEEP:
            self.gaps.append(gap)
        else:
            slot = self._sample.randrange(self.seen)
            if slot < self.KEEP:
                self.gaps[slot] = gap

    def issuing(self) -> None:
        """A READ is about to be sent: the gap since the last image READ
        returned, once, on its first attempt."""
        if self.fault is not None:
            return
        try:
            now = self.clock()
            self.issued = now
            if self.returned is not None:
                gap, self.returned = now - self.returned, None
                self._add(gap)
        except Exception as exc:                         # noqa: BLE001
            self._failed(exc)

    def image_returned(self) -> None:
        """An image READ has come back with its data."""
        if self.fault is not None:
            return
        try:
            now = self.clock()
            if self.issued is not None:
                self.transfer_max = max(self.transfer_max, now - self.issued)
            self.returned = now
        except Exception as exc:                         # noqa: BLE001
            self._failed(exc)

    def summary(self) -> dict[str, Any]:
        """The fields `image_reads` carries: the gaps, or why they are not
        there."""
        try:
            if self.fault is not None:
                return {"host_gap_missing": self.fault}
            out: dict[str, Any] = {"host_gaps": self.seen,
                                   "in_transfer_max_s": round(
                                       self.transfer_max, 3)}
            if self.gaps:
                ordered = sorted(self.gaps)
                out["host_gap_max_s"] = round(self.gap_max, 3)
                out["host_gap_p99_s"] = round(
                    ordered[int(0.99 * (len(ordered) - 1))], 3)
            return out
        except Exception as exc:                         # noqa: BLE001
            return {"host_gap_missing": f"{type(exc).__name__}: {exc}"}


class _CommandLog:
    """The transport, with the commands of the pass in flight written down.

    Every command a pass sends -- the frame, MODE SELECT, gain and offset,
    SLIDE, START SCAN, the small READs of parameters and mask -- is what
    defines it, and none of it survived the pass: byte 14, the SLIDE INIT
    parameter, the GET PARAMETERS answer were all spent and forgotten, so an
    entry could not say how it was taken. Recorded only while `record` is a
    list (`scan` sets it for one pass). Image-data READs are counted, not
    listed: a 7200 dpi pass makes thousands, and the bytes they returned are
    `raw.bin.gz` already. How the host paced them is kept beside the count
    (`_ReadPacing`).
    """

    #: A response this long or longer is image data, counted rather than kept.
    BULK = 256

    def __init__(self, inner: Any):
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "record", None)
        object.__setattr__(self, "bulk", None)
        object.__setattr__(self, "_t0", 0.0)
        object.__setattr__(self, "_pacing", None)
        #: The clock the pacing reads; a test hands it one that fails. The
        #: performance counter, not `monotonic`: on Windows that ticks every
        #: 15.6 ms, coarser than the gaps worth seeing.
        object.__setattr__(self, "_clock", time.perf_counter)

    def start(self) -> None:
        object.__setattr__(self, "record", [])
        object.__setattr__(self, "bulk", {"reads": 0, "bytes": 0})
        object.__setattr__(self, "_t0", time.monotonic())
        object.__setattr__(self, "_pacing", _ReadPacing(self._clock))

    def stop(self) -> dict[str, Any] | None:
        if self.record is None:
            return None
        pacing = self._pacing
        if pacing is not None:
            self.bulk.update(pacing.summary())
        out = {"sent": self.record, "image_reads": self.bulk}
        object.__setattr__(self, "record", None)
        object.__setattr__(self, "bulk", None)
        object.__setattr__(self, "_pacing", None)
        return out

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._inner, name, value)

    def command(self, command: bytes, *args: Any, **kwargs: Any) -> Any:
        if self.record is None:
            return self._inner.command(command, *args, **kwargs)
        data = kwargs.get("data", args[0] if args else None)
        entry: dict[str, Any] = {
            "t": round(time.monotonic() - self._t0, 3),
            "cdb": bytes(command).hex(),
        }
        if data:
            entry["out"] = bytes(data).hex()
        # Guarded inside, as it must be: see `_ReadPacing`.
        pacing = self._pacing
        if pacing is not None and command[0] == SCSI_READ:
            pacing.issuing()
        try:
            reply = self._inner.command(command, *args, **kwargs)
        except NoDataYet:
            if command[0] != SCSI_READ:
                entry["refused"] = NoDataYet.__name__
                self.record.append(entry)
                raise
            # The scanner has not scanned this far yet, and a read polls
            # every 20 ms until it has: counted, as the reads that returned
            # data are, rather than listed. Listed, a long pass buried the
            # refusals worth reading under thousands of identical waits.
            self.bulk["waits"] = self.bulk.get("waits", 0) + 1
            raise
        except Exception as exc:
            # The message too, not the class alone: "OSError" cannot tell the
            # known stall from any other, and the sense bytes or the libusb
            # code that could are in the message.
            entry["refused"] = f"{type(exc).__name__}: {exc}"
            self.record.append(entry)
            raise
        if reply and len(reply) >= self.BULK and command[0] == SCSI_READ:
            if pacing is not None:
                pacing.image_returned()
            self.bulk["reads"] += 1
            self.bulk["bytes"] += len(reply)
            return reply
        if reply:
            entry["in"] = bytes(reply).hex()
        self.record.append(entry)
        return reply


def debug_from_env() -> bool:
    """Whether `RPS7200_DEBUG` turns debug filing on: 1, true, yes or on.

    The one reading of it, for `DirectScanner` and for every probe that
    refuses to run without it. The probes guarded on the variable being set
    at all, so `RPS7200_DEBUG=0` -- or 2, or y -- passed a guard whose whole
    purpose is to refuse a run that files nothing, and the run then filed
    nothing.
    """
    return (os.environ.get(DirectScanner.DEBUG_ENV, "").strip().lower()
            in {"1", "true", "yes", "on"})


def library_named(root: str | Path) -> str:
    """A library's path as a spool's record names it: absolute, so the name
    still means the same library to a tool run from another directory."""
    try:
        return str(Path(root).resolve())
    except (OSError, RuntimeError):
        return os.path.abspath(root)


#: What a spooled pass's sidecar is written as before it is renamed in
#: (`DirectScanner._debug_note`): a kill between the two leaves one, which
#: is nothing of the pass's own.
SPOOL_PART = ".part"


def spooled_for(folder: str | Path) -> set[str | None]:
    """The libraries the passes in a spool were taken for, from their records.

    None for a record that names none -- written before records named one.
    A spool in the system's temporary directory may be any library's: it is
    where every session spools whose own library could not be written, so
    `tools/library.py file-spool` files one into a library only when its
    records name that library.
    """
    named: set[str | None] = set()
    for side in Path(folder).glob("*-meta.json"):
        try:
            record = json.loads(side.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            named.add(None)
            continue
        named.add(record.get("library") if isinstance(record, dict) else None)
    return named


def file_spool(folder: str | Path, root: str | Path, *,
               claimed: bool = False,
               say: Callable[[str], None] = print) -> list[Path]:
    """File a debug spool left behind, from the record beside each pass.

    One is left when a filing failed -- a full disk, a root that could not be
    made -- or when a process died before close(). Its comment always said it
    "can be filed later by hand", and nothing could. Run this with no window
    or tool holding the scanner: a session files its own spool as it closes,
    and this would file the same passes again.

    A pass a caller claimed (`DirectScanner.debug_claim`) was probably filed
    by that caller; its sidecar says so, and it is left unless ``claimed``.
    A spool written before sidecars named their files is read by its numbers:
    each pass takes the latest `NNN-shading.npz` at or before its own. Each
    pass filed is removed from the spool, and the spool once only references
    are left in it. Returns the entries written.

    A spool its session still holds (`DirectScanner._debug_spool_dir`) is
    left whole, and said: that session files it as it closes, and this
    filed its passes from under it. Held here while it is filed, so no
    other `file-spool` files it twice meanwhile.
    """
    folder = Path(folder)
    try:
        owner = locks.take(locks.SPOOL, folder, exclusive=True,
                           what=f"{locks.program()} file-spool")
    except locks.Refused as exc:
        say(f"{folder}: in use by {exc.who}, whose session files it as it "
            "closes; left")
        return []
    if owner.note:
        say(f"{owner.note}; filing it all the same")
    with owner:
        return _file_spool(folder, root, claimed=claimed, say=say)


def _file_spool(folder: Path, root: str | Path, *, claimed: bool,
                say: Callable[[str], None]) -> list[Path]:
    """`file_spool`, with the spool held."""
    written: list[Path] = []
    references: dict[str, ShadingReference | None] = {}

    def reference(path: Path | None) -> ShadingReference | None:
        if path is None or not path.exists():
            return None
        if path.name not in references:
            references[path.name] = ShadingReference.load(path)
        return references[path.name]

    def latest_reference(number: int) -> Path | None:
        found = [p for p in folder.glob("*-shading.npz")
                 if p.name.split("-")[0].isdigit()
                 and int(p.name.split("-")[0]) <= number]
        if not found:
            return None
        return max(found, key=lambda p: int(p.name.split("-")[0]))

    for side in sorted(folder.glob("*-meta.json")):
        prefix = side.name[: -len("-meta.json")]
        try:
            record = json.loads(side.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            say(f"{side.name}: cannot be read ({exc}); left as it is")
            continue
        if record.get("claimed") and not claimed:
            say(f"{prefix}: claimed by the caller that took it, which files "
                "its own; left as it is (--claimed files it too)")
            continue
        files = record.get("files")
        if files is None:                                 # written before
            files = {"image": f"{prefix}-image.npy",
                     "raw": f"{prefix}-raw.bin",
                     "ccd_mask": f"{prefix}-ccd_mask.bin"}
            shading = (latest_reference(int(prefix)) if prefix.isdigit()
                       else None)
        else:
            shading = folder / files["shading"] if files.get("shading") else None
        paths = {key: folder / name for key, name in files.items()
                 if key != "shading" and name}
        image = paths.get("image")
        if image is None or not image.exists():
            say(f"{prefix}: its pixels are not here; left as it is")
            continue
        raw = paths.get("raw")
        mask = paths.get("ccd_mask")
        item = {
            "image_path": image,
            "meta": record.get("meta") or {},
            "raw_path": raw if raw is not None and raw.exists() else None,
            "raw_layout": record.get("raw_layout"),
            "reference": reference(shading),
            "ccd_mask": (mask.read_bytes()
                         if mask is not None and mask.exists() else None),
            "tags": list(record.get("tags") or ["debug"]) + ["from-spool"],
            "notes": record.get("notes") or "filed from a spool left behind",
            "captured": record.get("captured"),
        }
        try:
            entry = DirectScanner._file_spooled(item, root)
        except Exception as exc:                          # noqa: BLE001
            say(f"{prefix}: could not be filed ({exc}); left as it is")
            continue
        written.append(entry)
        say(f"{prefix} -> {entry}")
        for path in (image, raw, mask, side):
            if path is not None:
                path.unlink(missing_ok=True)
    # Only references left, and a sidecar's rename a kill cut short
    # (`DirectScanner._debug_note`), are a spool with nothing in it.
    if folder.exists() and not [p for p in folder.iterdir()
                                if not p.name.endswith("-shading.npz")
                                and not p.name.endswith(SPOOL_PART)]:
        shutil.rmtree(folder, ignore_errors=True)
    return written


_P = ParamSpec("_P")
_R = TypeVar("_R")

#: What a failure record calls each wrapped pass (`_record_failure`).
_PASS_KINDS = {"scan": "scan", "calibrate_shading": "calibration"}


def _keeps_what_a_failed_pass_left(
    method: Callable[Concatenate[DirectScanner, _P], _R],
) -> Callable[Concatenate[DirectScanner, _P], _R]:
    """A pass, with what it leaves behind when it raises kept rather than lost.

    Its command log, stopped: it went on recording every later command into a
    list the next pass then threw away, so the commands that led to a failure
    were the ones never kept. And, where every line of it was read before the
    failure -- a decode that refused the bytes, a realignment, a correction --
    the pass itself, filed tagged ``failed`` (`_after_a_failed_pass`). Those
    bytes were dropped, debug filing included, which is exactly the case they
    are kept for.

    A wrapper, so every way out of the pass is covered without the pass
    itself being re-indented around a handler.

    What the pass was asked for goes with it, read off the call: a pass that
    fails before it has set anything up -- the wedge cases among them -- has
    no other record of its resolution, its channels or its frame
    (`_record_failure`).
    """
    name = getattr(method, "__name__", "pass")
    kind = _PASS_KINDS.get(name, name)
    signature = inspect.signature(method)

    def asked(args: tuple, kwargs: dict) -> dict[str, Any] | None:
        # Never raises: it runs inside the failure, which must reach the
        # caller as it was.
        try:
            bound = signature.bind(None, *args, **kwargs)
            bound.apply_defaults()
        except Exception:                                 # noqa: BLE001
            return None
        # Less the scanner itself, and less what is code rather than a
        # setting: `should_stop` is a function, and its printed form says
        # nothing about the pass.
        return {name: value
                for name, value in list(bound.arguments.items())[1:]
                if not callable(value)}

    @functools.wraps(method)
    def run(self: DirectScanner, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        try:
            return method(self, *args, **kwargs)
        except BaseException as exc:
            self._after_a_failed_pass(exc, kind, asked(args, kwargs))
            raise

    return run


class DirectScanner:
    """Command-level control of the scanner."""

    #: The last pass's pixels before flat-fielding, and that pass's meta.
    #: Class attributes as well as instance ones, because stand-ins subclass
    #: this without running its `__init__` -- a stand-in that never scans
    #: should read "nothing yet", not raise AttributeError.
    last_pixels_raw: np.ndarray | None = None
    last_scan_meta: dict[str, Any] | None = None
    #: And what `capture_record` hands over, for the same reason: a roll
    #: takes each prescan's record as it is taken, stand-in or not.
    last_raw: bytes | None = None
    last_raw_layout: dict[str, Any] | None = None
    _shading: ShadingReference | None = None
    _ccd_mask: bytes | None = None
    #: What the pass in flight was asked for and, once read, its bytes and
    #: pixels: see `_keeps_what_a_failed_pass_left`. None between passes.
    _in_flight: dict[str, Any] | None = None
    #: The command log of the last pass that raised, kept for a caller that
    #: wants to know what it sent. A pass read in full files its own, and
    #: one with nothing to file writes it down (`_record_failure`).
    last_failed_commands: dict[str, Any] | None = None
    #: The lines of the last calibration that raised, and what it was, for
    #: `ensure_shading` to archive tagged failed. None once taken.
    last_failed_calibration: dict[str, Any] | None = None
    #: What the next pass is being taken for, set by the loop that takes it
    #: -- a metering probe, a hold's verification prescan -- and recorded in
    #: its meta as ``pass_role``. Consumed by `scan`, so it describes one pass.
    _pass_role: dict[str, Any] | None = None
    #: The library tag a debug-filed pass gets for its ``pass_role``. The
    #: hold loop takes an aim's verification passes too.
    _ROLE_TAGS = {"metering probe": "probe", "verification prescan": "hold"}
    #: The sub-frame moves sent since the last pass, in the transport's own
    #: terms (`move_record`), for the next pass's meta as ``moves_before``.
    #: Consumed by `scan`, so each move is recorded with the one pass that
    #: first saw where it left the film.
    _moves_since_pass: list[dict[str, Any]] | None = None
    #: The groups of sub-frame moves no pass saw before a whole-frame move
    #: took the film on (`_moves_left_behind`), each ``{"moves", "then",
    #: "from_position"}``, until a prescan or a scan files them as its
    #: ``moves_left_behind``. A list, so a second Move then Next keeps both.
    _moves_left: list[dict[str, Any]] | None = None
    #: The sub-frame move being sent, from just before its SLIDE until the
    #: command returns (`nudge_units`): set still after one that raised, for the
    #: hold or aim that sent it to record.
    _move_in_flight: dict[str, Any] | None = None
    #: The infrared floor: an **untied** pass with infrared on holds the device
    #: this long however few lines were asked for. Measured at 212-227 s across
    #: resolutions; this is the conservative end, which the estimates use.
    #: It guards no read: `UNTIED_INFRARED_IDLE_S` below does, from the top
    #: of the range. Changing this moves no timeout.
    INFRARED_FLOOR_S = 212.0
    #: How long a read waits for data that has not come yet before it gives up.
    READ_IDLE_S = 120.0
    #: The top of the measured range, which the read is held to.
    INFRARED_FLOOR_MAX_S = 227.0
    #: What an untied infrared pass may sit silent for: the 227 s top of its
    #: measured range, and a minute on top. Short of the floor, the read gave
    #: up after 120 s -- the combination that wedged the device once, as a
    #: 60 s timeout. Waiting longer only delays noticing a stall; giving up
    #: early *is* the stall.
    UNTIED_INFRARED_IDLE_S = INFRARED_FLOOR_MAX_S + 60.0

    #: Why this device may still be mid-scan, once a pass or a calibration
    #: stopped part way through its read; None while it is not. Set, it makes
    #: every command that would drive the device raise `DeviceSuspect`. Never
    #: cleared on this object: the recovery is a power cycle and a new session.
    suspect: str | None = None
    #: Why the last roll ended before its strip did where it gave up rather
    #: than found an end: after `max_failures` consecutive failures, or with
    #: the film behind its count (`place_on_strip`). None for a roll that
    #: ran to an end, was stopped, or reached what it was asked for. Read by
    #: the caller once the roll is over: a strip whose walk was cut short is
    #: not whole, and the next walk is offered to add to it. No command
    #: changes for it.
    roll_cut_short: str | None = None
    #: Where the reference in force came from (`load_shading`,
    #: `calibrate_shading`); recorded with every pass it corrects.
    _shading_origin: dict[str, Any] | None = None
    #: The gain and offsets (R, G, B) the reference in force was taken at,
    #: from its calibration's own command log; None where unknown. See
    #: `reference_mismatch`.
    _reference_settings: dict[str, list[int]] | None = None

    #: Environment variable that turns automatic filing on without touching
    #: code, so a probe script inherits it rather than having to remember.
    DEBUG_ENV = "RPS7200_DEBUG"
    #: Where debug entries go. Overridable so a test never writes into the real
    #: library -- which it did, once, before this existed.
    DEBUG_ROOT_ENV = "RPS7200_DEBUG_ROOT"
    #: The library the caller files into -- the window's, a tool's
    #: `--library` -- which debug filing then files into too. It went to
    #: RPS7200_DEBUG_ROOT or `./library` whatever the caller used, so with
    #: `--library D:/lib` the frames landed there and the probes and prescans
    #: that explain them in whatever directory the window was started from.
    #: None, and the variable above decides, and then `library.DEFAULT_ROOT`.
    debug_root: str | Path | None = None
    #: The library the caller files into, where each calibration's own bytes
    #: are kept (`archive_calibration`), beside the entries whose references
    #: they explain. Set with `debug_root` by `session.debug_filing_into`,
    #: but not moved by RPS7200_DEBUG_ROOT: that says where debug passes go,
    #: and the frames this calibration corrects are filed here. None, and it
    #: is wherever debug filing files (`_debug_root`).
    library_root: str | Path | None = None
    #: The spool beside that library, not in the system's temporary
    #: directory: that is RAM on many Linux machines and the system disk on
    #: Windows, and a spool there ran out long before the library's disk did.
    #: A dot-directory, so no listing of entries and no `verify` takes it
    #: for one.
    DEBUG_SPOOL_DIR = ".spool"
    #: What each session's own spool folder in there is called before
    #: `tempfile.mkdtemp`'s eight characters: how `file-spool` finds one, and
    #: how a path check tells the spool folder from the folder it is made in.
    DEBUG_SPOOL_PREFIX = "rps7200-debug-"
    #: Where a pass that failed with nothing to file leaves its record
    #: (`_record_failure`): beside the entries of that same library. Not a
    #: dot-directory, unlike the spool, because it is for the operator to
    #: find -- `tools/library.py verify` counts it, and `library.verify`
    #: passes over it rather than calling it an entry with no record.
    FAILURES_DIR = "failures"
    #: The same, in the system's temporary directory, for a library that
    #: cannot be written: the spool's fallback, for the spool's reason.
    FAILURES_FALLBACK = "rps7200-failures"
    #: The spool's bookkeeping is touched from two threads: the scanning one
    #: spools and flushes, a caller's writer answers for the passes it
    #: claimed (`debug_claim`). On the class so a stand-in built without
    #: `__init__` has one.
    _debug_lock = threading.Lock()
    #: This session's hold on its spool (`_debug_spool_dir`), and on the
    #: libraries it files into while open (`_hold_libraries`). On the class
    #: too, for a stand-in built without `__init__`.
    _spool_owner: locks.Held | None = None
    _library_holds: list[locks.Held] = []

    #: Where a display listens in. Declared on the class as well as set in
    #: __init__, because the test doubles stand in for a scanner without
    #: running its constructor and would otherwise not have them at all.
    #: `verbose` too: a failed pass is logged from inside its failure
    #: (`_after_a_failed_pass`), where an AttributeError would have taken
    #: the failure's place.
    verbose: bool = False
    log_hook: Callable[[str], None] | None = None
    progress_hook: Callable[[int, int], None] | None = None

    def __init__(
        self,
        transport: Transport | None = None,
        verbose: bool = False,
        debug: bool | None = None,
        log_hook: Callable[[str], None] | None = None,
        progress_hook: Callable[[int, int], None] | None = None,
    ):
        # `debug` files every scan in the library automatically. Off by default
        # so ordinary use is not burdened; see the class docstring and
        # CLAUDE.md for who has to turn it on and why.
        self.debug = debug_from_env() if debug is None else bool(debug)
        #: Scans waiting to be filed. Only paths and metadata live here; the
        #: pixels are spooled to disk, because a 7200 dpi roll would otherwise
        #: want 19 GB of RAM.
        self._debug_pending: list[dict[str, Any]] = []
        self._debug_spool: Path | None = None
        self._debug_lock = threading.Lock()
        self.verbose = verbose
        # Where a display listens. Both are host-side and optional: nothing the
        # device is sent changes, which is why PROTOCOL_REVISION stays put.
        self.log_hook = log_hook
        self.progress_hook = progress_hook
        self._own_transport = transport is None
        self.t = _CommandLog(transport or Transport(verbose=verbose))
        self._scanning = False
        self._inquiry: Inquiry | None = None
        # The shading reference this session has acquired. The scanner returns
        # raw pixels and never applies it itself -- see rps7200.shading.
        self._shading: ShadingReference | None = None
        self._ccd_mask: bytes | None = None
        # The last pass's bytes exactly as the scanner sent them, kept only
        # when asked: enough to rebuild the image if the decode ever changes.
        self.last_raw: bytes | None = None
        self.last_raw_layout: dict[str, Any] | None = None
        # The last pass's pixels before flat-fielding. Unlike `last_raw` this
        # is set on every pass, so it cannot be a leftover from an earlier one;
        # it is what a caller files in the library, which stores raw.
        self.last_pixels_raw = None
        self.last_scan_meta = None
        # Which way the last pass was read, from its own line tags. Same
        # contract as `last_pixels_raw`: this pass, read it now.
        self.last_read_direction: ReadDirection | None = None
        # The last READ STATE, and whether a calibration has moved the
        # carriage since it was read. Recorded with each pass as evidence of
        # where the carriage was; nothing decides on it (see `scan`).
        self.last_state: State | None = None
        self._calibrated_since_state = False
        # What the last auto_exposure() probe actually measured, filed with the
        # scan by :meth:`scan`. See :meth:`auto_exposure`.
        self.last_metering: dict[str, Any] | None = None

    def _mark_suspect(self, why: str) -> None:
        if self.suspect is None:
            self.suspect = why
            self._log(f"the scanner may still be mid-scan ({why}); nothing more "
                      "will be sent to it that could drive it. Power-cycle it "
                      "and open a new session.")

    @classmethod
    def correctable_at(cls, resolution: int,
                       frame: tuple[int, int, int, int] | None = None) -> bool:
        """Whether a pass at this resolution can be shading-corrected at all.

        The same test `scan` makes before a pass, for a caller that wants to
        refuse before opening the device -- a 7200 dpi request refused after
        a calibration and metering has spent minutes to learn this.
        """
        needed = cls._shading_columns_needed(frame or FULL_FRAME, resolution)
        return needed <= cls.MAX_SHADING_COLUMNS

    @classmethod
    def uncorrectable(cls, resolution: int,
                      frame: tuple[int, int, int, int] | None = None
                      ) -> ShadingUnavailable:
        """The refusal a corrected pass gets where `correctable_at` says no.

        A class method for the reason `uncalibrated` is a static one: the
        demo refuses a 7200 dpi pass with these words rather than a retyped
        copy of them. It used to accept one, resample a stored picture and
        file a roll the scanner would refuse frame by frame.
        """
        needed = cls._shading_columns_needed(frame or FULL_FRAME, resolution)
        return ShadingUnavailable(
            f"a {resolution} dpi pass over this frame is {needed} "
            f"columns, and this scanner's calibration will not produce "
            f"a reference wider than {cls.MAX_SHADING_COLUMNS} at any "
            f"resolution -- so it cannot be corrected at all, and no "
            f"calibration will change that. Scan at 3600 dpi or below, "
            f"or pass shading=False to accept raw pixels deliberately."
        )

    @classmethod
    def read_idle_s(cls, infrared: bool, fast_infrared: bool) -> float:
        """How long this pass's read may go without data before giving up."""
        if infrared and not fast_infrared:
            return max(cls.READ_IDLE_S, cls.UNTIED_INFRARED_IDLE_S)
        return cls.READ_IDLE_S

    @staticmethod
    def infrared_blind(film: str, roll: bool = False) -> ValueError:
        """The refusal an infrared pass gets on film its plane cannot see.

        Static for the reason `uncalibrated` is: the demo refuses with these
        words. It carried a retyped copy that had already lost the C-41
        sentence and compared against a literal "bw".
        """
        cost = ("every frame of this roll would spend its infrared time "
                "and hand back" if roll else
                "the pass would spend its infrared time and hand back")
        return ValueError(
            f"infrared is blind to {film}: its "
            + ("grain" if film == FILM_BW else "cyan layer")
            + f" absorbs infrared, so {cost} the picture rather than the dust. "
            "Scan it RGB. (Chromogenic C-41 black and white does clean "
            "properly -- scan that as a negative.)"
        )

    @staticmethod
    def uncalibrated(reason: str = "no shading reference in this session"
                     ) -> ShadingUnavailable:
        """The refusal a corrected pass gets when no calibration covers it.

        A static method so a stand-in refuses with the same words rather than
        a retyped copy of them.
        """
        return ShadingUnavailable(
            f"{reason}. Calibrate first (the window's Calibrate, "
            f"`ensure_shading`, or the tool without --no-shading), or pass "
            f"shading=False to accept raw pixels deliberately."
        )

    def _refuse_if_suspect(self, what: str) -> None:
        """Refuse to drive a device a pass was abandoned in.

        Status queries -- READ STATE, REQUEST SENSE, TEST UNIT READY, INQUIRY --
        are not refused: they are how anybody finds out what state it is in.
        """
        if self.suspect is not None:
            raise DeviceSuspect(
                f"not starting {what}: {self.suspect}. The scanner may still "
                "be mid-scan; power-cycle it and open a new session.")

    def _log(self, message: str) -> None:
        if self.verbose:
            try:
                print(f"[scan] {message}")
            except (OSError, ValueError):
                # A terminal that has closed answers every write with EIO,
                # and read_planes logs every chunk: raised, a line of progress
                # abandoned the read it was reporting on.
                pass
        # A UI wants these lines without capturing stdout. Swallowing the hook's
        # own failures is deliberate: a broken display must not take down the
        # scan it is displaying, least of all mid-read.
        if self.log_hook is not None:
            try:
                self.log_hook(message)
            except Exception:                            # noqa: BLE001
                pass

    # -- the session's calibration -----------------------------------------
    #
    # The scanner hands back its per-column response and never applies it, so
    # correcting a scan needs the reference, the CCD mask for that pass, and --
    # to correct it again later, differently -- the raw bytes. All three belong
    # to the session and vanish with it, which is why they are reachable rather
    # than private: every tool needs them to file a scan, and reaching into
    # `_shading` from outside is how that was done before.

    @property
    def shading(self) -> ShadingReference | None:
        """The reference this session will correct with, or None."""
        return self._shading

    @shading.setter
    def shading(self, reference: ShadingReference | None) -> None:
        self._shading = reference

    @property
    def ccd_mask(self) -> bytes | None:
        """The column mapping for the most recent pass.

        Read per pass, not per session: the mask says which CCD pixels *this*
        resolution sampled, so a scan saved with the calibration pass's mask
        cannot be corrected afterwards.
        """
        return self._ccd_mask

    def load_shading(self, path: str | Path) -> ShadingReference:
        """Use a reference saved earlier instead of calibrating.

        Saves the 3-4 minutes a calibration costs, at the price of a reference
        that describes the sensor at the exposure and gain of the pass that
        measured it -- prefer a fresh one when the exposure has moved.
        """
        self._shading = ShadingReference.load(Path(path))
        # Said in every entry this reference corrects: a cached reference
        # belongs to the power-on that measured it, and an entry corrected by
        # one from another day looked exactly like one measured that morning.
        self._shading_origin = {
            "action": "loaded", "path": str(path),
            "file_modified_utc": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(Path(path).stat().st_mtime)),
            "loaded_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        # And the calibration it was reduced from, where `save_shading` left
        # word of one: the next calibration overwrites the cache, so a path to
        # it names nothing a month later, and `verify` checks only the
        # archives an entry names. Trusted only while it describes these
        # very bytes -- a sidecar left beside some other file names the
        # wrong calibration, which is worse than naming none.
        link = self._shading_link(Path(path))
        if link is not None:
            self._shading_origin.update(link)
        # What it was measured at, from the calibration's own command log --
        # None where that cannot be read, and then nothing is compared.
        self._reference_settings = self._archived_settings(link)
        if self._reference_settings is not None:
            self._shading_origin["device_settings"] = dict(
                self._reference_settings)
        self._log(
            f"loaded shading from {path}: {self._shading.pixels_per_line} columns, "
            f"channels {self._shading.channels}"
        )
        # And the scan-path correction kept beside it, where there is one. Not
        # in the cache itself (see `save_shading`), so one measured after the
        # cache was written still reaches every session that reuses it.
        if not self._shading.path:
            self.attach_scan_path(path)
        return self._shading

    def attach_scan_path(self, reference: str | Path) -> Any:
        """Give the reference in force the scan-path correction kept beside
        ``reference``. Returns it, or None where there is none to give.

        A correction that cannot be read, or was measured for another sensor,
        is said and left out: the session scans as it did before it existed
        rather than refusing every pass over a damaged file, and the log line
        is where that is read. See `rps7200/scanpath.py`.
        """
        from . import scanpath

        if self._shading is None:
            return None
        found = scanpath.path_beside(reference)
        if not found.exists():
            return None
        try:
            correction = scanpath.load(found)
            self._shading = scanpath.attach(self._shading, correction)
        except (OSError, ValueError) as exc:
            self._log(f"scan-path correction {found} not used: {exc}")
            return None
        if self._shading_origin is not None:
            import hashlib
            self._shading_origin["scan_path"] = {
                "file": str(found),
                "measured_utc": correction.measured_utc,
                "sha256": hashlib.sha256(found.read_bytes()).hexdigest(),
            }
        self._log(f"{correction.said()} (measured {correction.measured_utc})")
        return correction

    def scan_path_blocker(self) -> str | None:
        """Why a scan-path correction cannot be measured now, in words; None
        where it can. Asked by the session before the carriage moves: the
        measurement is made against the reference in force, so without one
        there is nothing for the pass to be held to."""
        if self._shading is None:
            return ("there is no calibration to measure against -- calibrate "
                    "first, with the film in")
        return None

    def set_scan_path(self, correction: Any, reference: str | Path) -> None:
        """Put a freshly measured correction in force and keep it beside
        ``reference``, where the next session finds it."""
        from . import scanpath

        if self._shading is None:
            raise scanpath.ScanPathRefused("there is no reference to correct")
        attached = scanpath.attach(self._shading.without_path(), correction)
        saved = scanpath.save(scanpath.path_beside(reference), correction)
        self._shading = attached
        if self._shading_origin is not None:
            import hashlib
            self._shading_origin["scan_path"] = {
                "file": str(saved),
                "measured_utc": correction.measured_utc,
                "sha256": hashlib.sha256(saved.read_bytes()).hexdigest(),
            }

    def save_shading(self, path: str | Path) -> Path | None:
        """Write this session's reference. Returns None when there is none."""
        if self._shading is None:
            return None
        path = Path(path)
        # Its own folder at most, never the ones above it: a reference
        # folder on a drive that has gone is said, not made again on C:.
        storage.make_root(path.parent)
        # Beside, then over: a cache cut short by a kill or a full disk made
        # "reuse" fail to load and "Use the cached one" offer a broken file.
        # On the disk before it is named, and nothing of it left beside on
        # any failure: a `.shading.part.npz` nothing would ever remove.
        temp = path.with_name(f".{path.stem}.part.npz")
        from .library import _discard, _replace, _sync, _write_atomic

        try:
            # Uncompressed: `ensure_shading` writes it with the device open.
            # The reduction alone: the scan-path correction lives in its own
            # file and is attached on load, so one measured later is not
            # shadowed by the copy a cache would hold.
            self._shading.without_path().save(temp, compress=False)
            _sync(temp)
            _replace(temp, path)
        finally:
            _discard(temp)
        # The word on where it came from only once the cache is in. The old
        # one is not removed first: it names the old cache by its checksum
        # (`_shading_link`), so it is refused for this one whatever happens
        # here -- and removed first, a rename that then failed left the old
        # cache in force naming no calibration, and with it no gain to hold
        # a scan to (`reference_settings`) in any session that reused it.
        sidecar = self._shading_sidecar(path)
        origin = self._shading_origin or {}
        if not origin.get("archive"):
            # Nothing to name: an earlier calibration's word is no longer
            # about this cache.
            try:
                sidecar.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            import hashlib
            # The archive by path and by id: ``archive_sha256`` is the
            # SHA-256 of its lines and its folder's name in the library, so
            # it still finds the archive once the path no longer does.
            try:
                _write_atomic(sidecar, json.dumps({
                    "archive": origin["archive"],
                    "archive_sha256": origin.get("archive_sha256"),
                    "reference_sha256": hashlib.sha256(
                        path.read_bytes()).hexdigest(),
                }, indent=2))
            except OSError as exc:
                # Costs the link, not the cache: `library.calibration_of`
                # still finds the archive by content.
                self._log(f"could not say beside {path} which calibration it "
                          f"came from ({exc})")
        return path

    @staticmethod
    def _shading_sidecar(path: Path) -> Path:
        """Where `save_shading` says which archived calibration a cache is."""
        return path.with_name(path.name + ".json")

    def _shading_link(self, path: Path) -> dict[str, Any] | None:
        """The archive a cached reference names, if it names one for these
        bytes; None otherwise, and never raises -- a reference that loaded is
        in force whatever its sidecar says."""
        import hashlib
        try:
            link = json.loads(
                self._shading_sidecar(path).read_text(encoding="utf-8"))
            if (not isinstance(link, dict) or not link.get("archive")
                    or link.get("reference_sha256")
                    != hashlib.sha256(path.read_bytes()).hexdigest()):
                return None
        except (OSError, ValueError):
            return None
        return {"archive": str(link["archive"]),
                "archive_sha256": link.get("archive_sha256")}

    def _archived_settings(self, link: dict[str, Any] | None
                           ) -> dict[str, list[int]] | None:
        """The gain and offsets an archived calibration was taken at.

        Read from this session's library by the archive's id first, then
        from the path the link names: that was recorded relative to wherever
        the calibration ran, and a window started from another folder found
        nothing there.
        """
        if not link or not link.get("archive"):
            return None
        from .library import _is_sha, calibration_folder
        sha = link.get("archive_sha256")
        places = ([calibration_folder(self._library_root(), sha)]
                  if _is_sha(sha) else [])
        for folder in [*places, Path(link["archive"])]:
            try:
                record = json.loads((folder / "calibration.json")
                                    .read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(record, dict):
                return settings_in_log((record.get("commands") or {})
                                       .get("sent"))
        return None

    @property
    def reference_settings(self) -> dict[str, list[int]] | None:
        """The gain and offsets (R, G, B) the reference in force was taken
        at, or None where they are not known -- then there is nothing to
        hold a scan to, and no reason to ask the device for its own."""
        return self._reference_settings

    def reference_mismatch(self, now: Settings) -> dict[str, Any] | None:
        """Where the device's gain has moved off the reference's.

        None while it agrees, or while either side is unknown -- a reference
        loaded from an archive this machine cannot read says nothing. The
        device sets red's gain itself during a calibration, and has been seen
        to change it again with no calibration from here: 96 of 122 scans
        after the 2026-10-04 00:06Z reference ran at red gain 37 against the
        39 it was taken at, and corrected red comes out ~4% off for it.

        **The gain only.** The offsets are live values that wander by a count
        from one read to the next -- 13/11/30 then 14/12/31 within one
        calibration, 13/10/29 and 13/11/29 on consecutive scans against a
        13/11/30 reference -- so holding them to the reference refused every
        scan. They come back with a mismatch, to be said beside it.
        """
        ref = self._reference_settings
        if ref is None:
            return None
        gain = [int(v) for v in now.gain[:3]]
        if gain == list(ref["gain"][:3]):
            return None
        return {"now": {"gain": gain,
                        "offset": [int(v) for v in now.offset[:3]]},
                "reference": {"gain": list(ref["gain"][:3]),
                              "offset": list(ref["offset"][:3])}}

    @locks.letting_go
    def archive_calibration(self, result: dict[str, Any],
                            root: str | Path) -> Path | None:
        """Keep one calibration's own bytes, in the library, for good.

        ``root`` is the library. ``root/calibrations/<sha256 of the lines>/``
        holds ``data.bin`` -- every calibration line exactly as read -- with
        ``calibration.json`` (width, line stride, resolution, when, every
        command sent and what came back, checksum), the reference reduced
        from it and the calibration's CCD mask. The checksum is the folder's
        name and the id every entry it corrects records (`ensure_shading`),
        so lines already kept there are not written again.

        Written uncompressed: the device is still open, and compressing with
        it open and idle is what preceded a wedge. It is 1.7 MB.

        Written as a library entry is: ``INCOMPLETE`` first, held while
        this writes and removed last, the record beside and renamed over
        (`library.calibration_slot`). A folder a kill or a full disk cut
        short passed for a whole calibration.

        A calibration that raised is kept too, with what it said
        (``failed``) and no reference: see `ensure_shading`.
        """
        from .library import (INCOMPLETE, _plain, _sync, _unmark,
                              _write_atomic, calibration_folder,
                              calibration_slot)

        data = result.get("data")
        if not data:
            return None
        import hashlib
        sha = hashlib.sha256(data).hexdigest()
        slot = calibration_slot(root, sha)
        if slot is None:
            folder = calibration_folder(root, sha)
            self._log(f"the calibration's lines are already kept in {folder}")
            return folder
        folder, marker = slot
        # Each on the disk before the record that vouches for them, as an
        # entry's files are (`library.save`): a power cut after the record
        # could otherwise leave lines of zeros named whole.
        (folder / "data.bin").write_bytes(data)
        _sync(folder / "data.bin")
        mask = result.get("ccd_mask")
        if mask is not None:
            (folder / "ccd_mask.bin").write_bytes(bytes(mask))
            _sync(folder / "ccd_mask.bin")
        if result.get("reference") is not None:
            result["reference"].save(folder / "shading.npz", compress=False)
            _sync(folder / "shading.npz")
        record = {
            # Its own time where it carries one: a calibration that failed,
            # or was not taken, never became the session's, and the origin of
            # the reference in force is another day's.
            "measured_utc": (result.get("measured_utc")
                             or (self._shading_origin or {}).get("measured_utc")),
            # When it was kept, which the folder's name said while it was
            # one: named by its lines, it no longer does.
            "archived_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "media_loaded": result.get("media_loaded"),
            "resolution": result.get("resolution"),
            "pixels_per_line": result.get("pixels_per_line"),
            "bytes_per_line": result.get("bytes_per_line"),
            "index_header": INDEX_HEADER,
            "bytes": len(data),
            "sha256": sha,
            "duration_s": result.get("duration_s"),
            "commands": result.get("commands"),
            "reference": "shading.npz" if result.get("reference") is not None else None,
            "ccd_mask": "ccd_mask.bin" if mask is not None else None,
            "protocol_revision": PROTOCOL_REVISION,
            # Why there is no reference beside lines that reduce to one: the
            # device sent fewer than it declared, or a channel came back as
            # one phase (`calibration_shortfall`). The one reason, under both
            # names a reader may look for it by.
            "lines_declared": result.get("lines_declared"),
            "lines_arrived": result.get("lines_arrived"),
            "incomplete": result.get("incomplete"),
            "refused": result.get("refused"),
            # Where it stopped and what it said, for one that raised.
            "failed": result.get("failed"),
        }
        # Losslessly, as an entry's record is (`library._plain`): with
        # `default=str` a numpy number reached this file as its printed form,
        # a string, and a reply's bytes as "b'...'".
        _write_atomic(folder / "calibration.json",
                      json.dumps(record, indent=2, default=_plain))
        # Let go first: Windows refuses to remove a file that is open.
        marker.release()
        # As patient with a reader as an entry's save is (`library._unmark`),
        # and a refusal costs the marker, not the archive. Raised, it reached
        # `ensure_shading` as "could not keep the calibration's bytes" --
        # which were kept, whole -- and the cache named no archive.
        try:
            _unmark(folder)
        except OSError as exc:
            self._log(f"the calibration is kept in {folder}, but its "
                      f"{INCOMPLETE} marker could not be removed ({exc}); "
                      "`make verify` names it")
        return folder

    def _archive_failed_calibration(self, root: Path) -> None:
        """Archive the lines of a calibration that raised, tagged failed.

        They went with it: the lines of one refused part way, or read in
        full and then lost to whatever raised after the read, are the only
        evidence of what the device sent. (A refused mask no longer raises:
        it costs the mask, not the calibration.) Never raises: the failure
        being reported is the calibration's.
        """
        failed, self.last_failed_calibration = self.last_failed_calibration, None
        if not failed or not failed.get("data"):
            return
        try:
            folder = self.archive_calibration(
                dict(failed, commands=self.last_failed_commands), root)
        except Exception as exc:                      # noqa: BLE001
            self._log(f"could not keep the failed calibration's bytes ({exc})")
            return
        self._log(f"the calibration failed; the {len(failed['data'])} bytes it "
                  f"read are kept in {folder}")

    def ensure_shading(
        self, path: str | Path, reuse: bool = False, skip: bool = False
    ) -> dict[str, Any]:
        """Have a shading reference for this session: load one, or measure one.

        Once per session, as the vendor does once per power-on -- every later
        scan reuses the result. Returns what happened, so a caller can report it
        without repeating the decision:

        ``action``     one of ``"skipped"``, ``"loaded"``, ``"calibrated"``
        ``reference``  the reference now in force, or None
        ``path``       where it was read from or written to, or None
        ``duration_s`` what the calibration cost, when one ran
        ``summary``    one line saying which of those happened, to print

        ``skip`` leaves the session with no reference at all. A pass that then
        asks for correction is refused rather than calibrated for (see `scan`);
        one taken with ``shading=False`` comes back raw, and striped: the
        scanner never corrects its own output.

        A calibration that comes back incomplete (`calibration_shortfall`)
        raises `ShadingUnavailable` once its bytes are archived, leaving the
        reference in force and the cache as they were.

        ``path`` is the cache and nothing else: a calibration's own bytes go
        to the library this session files into (`archive_calibration`,
        `library_root`), whatever folder the cache is in.
        """
        path = Path(path)
        if skip:
            return {
                "action": "skipped",
                "reference": None,
                "path": None,
                "summary": "shading correction disabled: expect vertical striping",
            }

        if reuse and path.exists():
            reference = self.load_shading(path)
            return {
                "action": "loaded",
                "reference": reference,
                "path": path,
                "summary": (
                    f"reusing {path} ({reference.pixels_per_line} columns, "
                    f"channels {reference.channels})"
                ),
            }

        started = time.monotonic()
        try:
            result = self.calibrate_shading(keep_data=True)
        except BaseException:
            self._archive_failed_calibration(self._library_root())
            raise
        duration = round(time.monotonic() - started, 1)
        # The calibration's own bytes, kept: the reference is a reduction of
        # them, and a reduction cannot be redone with better code once its
        # input is gone. Without this no correction in the library could ever
        # be recomputed from scratch. In the library the session files into,
        # not beside the cache: there a library copied or moved went without
        # them.
        archive = None
        try:
            archive = self.archive_calibration(result, self._library_root())
        except Exception as exc:                      # noqa: BLE001
            # Anything, not only a disk: a record that would not serialise
            # raised past this and threw away a successful 3-4 minute
            # calibration, neither cached nor put in force. The bytes are the
            # loss; the reference is still good.
            self._log(f"could not keep the calibration's bytes ({exc})")
        if result["reference"] is None:
            # Kept, and said, but neither cached nor put in force: see
            # `calibration_shortfall`. Raised, so a window job fails and a
            # tool stops, rather than a summary line going by while the
            # reference in force is still the one from before.
            raise ShadingUnavailable(
                "the calibration came back incomplete ("
                + (result.get("incomplete") or "no usable lines")
                + "), so no reference was taken from it and the cache was left "
                "as it was. "
                + ("The reference in force before it still is"
                   if self._shading is not None else
                   "A corrected scan will be refused until a calibration "
                   "succeeds")
                + (f"; its bytes are in {archive}." if archive is not None
                   else "."))
        if archive is not None and self._shading_origin is not None:
            import hashlib
            self._shading_origin["archive"] = str(archive)
            # Which bytes, not only where: `save_shading` passes both on, so
            # a pass corrected by this reference reloaded another day still
            # names the lines it was reduced from. It is also the archive's
            # id -- its folder's name in the library -- by which
            # `library.calibration_of` finds it wherever the library has gone.
            self._shading_origin["archive_sha256"] = hashlib.sha256(
                result["data"]).hexdigest()
        # The scan-path correction measured through an empty transport, kept
        # beside the cache: this reference has the dip it corrects, as every
        # one since 2026-12-03 has. Attached after the archive is named, and
        # never part of the cache.
        self.attach_scan_path(path)
        # A cache that cannot be written costs the cache, not the calibration:
        # the reference is in hand, and discarding a successful 3-4 minute
        # calibration over a full disk left every scan refused.
        saved = None
        try:
            saved = self.save_shading(path)
        except OSError as exc:
            self._log(f"could not cache the reference at {path} ({exc}); "
                      "it is still in force for this session")
        drained = result["bytes_drained"] / 1e6
        summary = f"  {drained:.2f} MB in {duration:.0f}s"
        summary += f", saved {saved}" if saved else ", not cached"
        if archive is not None:
            summary += f"; its bytes are in {archive}"
        return {
            "action": "calibrated",
            "reference": result["reference"],
            "path": saved,
            "duration_s": duration,
            "bytes_drained": result["bytes_drained"],
            "summary": summary,
        }

    def capture_record(self) -> dict[str, Any]:
        """Everything `rps7200.library.save` needs beyond the pixels and meta.

        Gathered while the session is open and written after it closes: filing
        an entry gzips well over a hundred megabytes, and holding the device
        open and idle through that has preceded it going unresponsive.

        Only the most recent pass is described. A caller taking several passes
        has to call this once per pass, as each is captured, because `last_raw`
        is overwritten.
        """
        return {
            "reference": self._shading,
            "ccd_mask": self._ccd_mask,
            "raw": self.last_raw,
            "raw_layout": self.last_raw_layout,
        }

    # -- automatic filing (debug mode) -------------------------------------

    def _debug_capture(self, image: np.ndarray, meta: dict[str, Any],
                       capture: dict[str, Any] | None = None,
                       failed: bool = False) -> bool:
        """Spool a scan to disk for filing after the session.

        ``capture`` is the pass's own record where the caller has it, and
        then trusted as this pass's; otherwise the scanner's is read. A
        ``failed`` pass is spooled whether or not debug filing is on, and
        filed tagged so (`_after_a_failed_pass`). Returns whether it was
        spooled.

        **Held on disk, not in memory.** A 7200 dpi RGBI frame is 570 MB of
        pixels and about as much again of raw bytes, so queueing seventeen of
        them would want 19 GB of RAM. Only paths and metadata stay resident.

        Written uncompressed and sequentially, which is a memcpy and a disk
        write. The thing to keep away from an open device is *compression* --
        gzipping an entry with the scanner open and idle preceded a wedge -- and
        that is deferred to the flush, after close(). A plain write of a few
        hundred megabytes costs a second or two against a scan measured in
        minutes.
        """
        if not (getattr(self, "debug", False) or failed):
            return False
        try:
            spool = self._debug_spool_dir()
            # Counted, never taken from the queue's length: a pass its caller
            # has filed leaves the queue (`debug_claim`), and the length then
            # named a number a pass still waiting had -- whose files the next
            # one would have written over.
            n = self._debug_count = getattr(self, "_debug_count", 0) + 1
            # The pass's meta itself, not a copy: its caller goes on to add
            # what only it knows -- a bracket's index and ratio, a roll
            # frame's index, position and registration -- and a copy taken
            # here filed the pass without them, so a bracket debug filing
            # kept could not be told apart or merged again. The sidecar
            # below is the copy, as the pass stood when it was spooled.
            item: dict[str, Any] = {"meta": meta, "captured": time.time()}
            # Which library it is to be filed in, for a spool left behind in
            # the system's temporary directory, which is every library's
            # fallback (`spooled_for`).
            item["library"] = library_named(self._debug_root())
            item["tags"] = (["failed"] if failed else []) + (
                ["debug"] if getattr(self, "debug", False) else [])
            # And what it was for, where the loop that took it said
            # (`pass_role`), so the library can be asked for a roll's probes
            # or a hold's verification passes: every one was tagged "debug"
            # and nothing else, and could be found only by reading records.
            role = self._ROLE_TAGS.get(
                str((meta.get("pass_role") or {}).get("kind")))
            if role is not None:
                item["tags"].append(role)
            item["notes"] = ("a pass read in full that then failed: "
                             f"{(meta.get('failed') or {}).get('error')}"
                             if failed else "captured with RPS7200_DEBUG on")
            record = self.capture_record() if capture is None else capture
            # So a caller that files this very pass itself can say so, and the
            # flush does not file it twice (`debug_claim`). Weak, because the
            # pixels of a 7200 dpi roll must not be held alive by the spool.
            try:
                item["pixels"] = weakref.ref(image)
            except TypeError:
                item["pixels"] = None

            image_path = spool / f"{n:03d}-image.npy"
            np.save(image_path, image)
            item["image_path"] = image_path

            raw = record.get("raw")
            layout = record.get("raw_layout") or {}
            # The bytes must be this pass's. `read_planes` no longer leaves an
            # earlier pass's behind, and this is the second guard: bytes laid
            # out for another width, channel count or height are another
            # photograph. The session's own question, which judges the rows
            # the bytes can decode to -- what arrived, less what the 7200 dpi
            # realignment trimmed -- so it asks about height too, where this
            # used to leave height out rather than get those two wrong.
            if capture is None and raw is not None and raw_bytes_disagree(
                    image.shape, layout, meta):
                self._log("debug: the raw bytes held do not describe this "
                          "pass; spooling it without them")
                raw, layout = None, {}
            if raw is not None:
                raw_path = spool / f"{n:03d}-raw.bin"
                raw_path.write_bytes(raw)
                item["raw_path"] = raw_path
            item["raw_layout"] = layout or None
            # Small enough to keep: a shading reference is a few hundred kB and
            # the CCD mask is 5172 bytes.
            item["reference"] = record.get("reference")
            item["ccd_mask"] = record.get("ccd_mask")
            if item["reference"] is not None:
                # Once per reference, not once per pass: every pass of a
                # session shares it. Uncompressed, as everything else here:
                # the device is open. Removed with the spool, never per pass,
                # because the passes after this one still point at it.
                saved = getattr(self, "_debug_reference_saved", None)
                if saved is None or saved[0] is not item["reference"] \
                        or not saved[1].exists():
                    ref_path = spool / f"{n:03d}-shading.npz"
                    item["reference"].save(ref_path, compress=False)
                    saved = (item["reference"], ref_path)
                    self._debug_reference_saved = saved
                item["reference_path"] = saved[1]
            if item["ccd_mask"] is not None:
                mask_path = spool / f"{n:03d}-ccd_mask.bin"
                mask_path.write_bytes(bytes(item["ccd_mask"]))
                item["mask_path"] = mask_path

            # And on disk beside the pixels, last, so a spool left behind --
            # by a failed filing, a force abort, a process that died before
            # close() -- says what each pass was and which of the files
            # beside it are its own, and `file_spool` can file it.
            item["meta_path"] = spool / f"{n:03d}-meta.json"
            self._debug_note(item)

            with self._debug_lock:
                self._debug_pending.append(item)
        except Exception as exc:                      # never break a scan
            self._log(f"debug: could not spool this scan ({exc})")
            return False
        return True

    @staticmethod
    def _debug_note(item: dict[str, Any]) -> None:
        """Write a spooled pass's sidecar: its record, and whose files are
        whose. Rewritten when the pass is claimed, or its claim given back,
        so a spool left behind says which passes a caller may have filed.

        The reference is named per pass because it is written once per
        calibration, beside the first pass that used it: without the name, a
        spool filed by hand had to guess which of its `NNN-shading.npz`
        applied to which pass.

        Serialised as the entry's record is (`library._plain`), because
        `file_spool` files the entry from this and not from the meta in
        memory: with `default=str` a numpy number, an array or a reply's
        bytes reached a spool filed by hand as its printed form, where the
        same pass filed at close() kept the value.
        """
        from .library import _discard, _plain

        def name(key: str) -> str | None:
            path = item.get(key)
            return Path(path).name if path is not None else None

        text = json.dumps(
            {"meta": item["meta"], "raw_layout": item.get("raw_layout"),
             "captured": item.get("captured"),
             "files": {"image": name("image_path"), "raw": name("raw_path"),
                       "shading": name("reference_path"),
                       "ccd_mask": name("mask_path")},
             "tags": item.get("tags"), "notes": item.get("notes"),
             "claimed": bool(item.get("claimed")),
             "library": item.get("library")},
            indent=2, default=_plain)
        # Beside and renamed over, once. Rewritten in place on a claim, a
        # kill part way left a sidecar `file_spool` could not read, and the
        # pass beside it was left in the spool for good. No fsync and no
        # retries: this runs on the scanning thread under `_debug_lock`, and
        # the spool is scratch -- a kill is what the rename covers. A rename
        # refused, a reader holding the sidecar for an instant on Windows,
        # writes it in place as before.
        meta_path = Path(item["meta_path"])
        temp = meta_path.with_name(f".{meta_path.name}{SPOOL_PART}")
        try:
            try:
                temp.write_text(text, encoding="utf-8")
                os.replace(temp, meta_path)
            except PermissionError:
                meta_path.write_text(text, encoding="utf-8")
        finally:
            _discard(temp)

    def _after_a_failed_pass(self, exc: BaseException, kind: str = "scan",
                             request: dict[str, Any] | None = None) -> None:
        """Keep what a pass that raised left: see `_keeps_what_a_failed_pass_left`.

        Its lines, spooled to be filed tagged failed, where it read any and
        kept them. Otherwise -- no line arrived, the caller kept none, or
        spooling them failed -- a small record of what it was sent, what came
        back and why it failed (`_record_failure`). ``kind`` and ``request``
        are the wrapper's: which pass this was, and what it was asked for.

        Never raises: the failure being reported is the pass's, and this must
        not replace it with its own.
        """
        flight, self._in_flight = getattr(self, "_in_flight", None), None
        commands: dict[str, Any] | None = None
        kept = False
        try:
            stopper = getattr(getattr(self, "t", None), "stop", None)
            leftover = stopper() if callable(stopper) else None
            commands = (flight or {}).get("commands") or leftover
            if commands is not None:
                self.last_failed_commands = commands
            if flight and not flight.get("raw") and flight.get("chunks"):
                # Given up part way: the lines that did arrive.
                blob = b"".join(flight.pop("chunks"))
                flight.update(raw=blob, cut_short=True,
                              raw_layout=self._raw_layout(
                                  flight["params"], flight["channels"], blob))
            if flight and flight.get("raw"):
                kept = self._keep_failed_pass(flight, exc, commands)
        except Exception as problem:                      # noqa: BLE001
            self._log(f"could not keep what the failed pass left ({problem})")
        if kind == "scan":
            # Spooled above or never kept, the bytes are not this object's to
            # hand over any more. `read_planes` sets `last_raw` before the
            # decode, so a pass whose decode or correction then raised left
            # them for the next `capture_record`, which would have handed
            # them over as whatever pass a caller filed next. The next pass
            # clears them as it starts; this closes the time between.
            self.last_raw = None
            self.last_raw_layout = None
            self.last_pixels_raw = None
        # Only a pass that sent something: a scan refused before its first
        # command -- no reference, a suspect device, a Stop -- has nothing to
        # say, and a scan whose metering probe failed finds the log already
        # stopped, the probe having written its own record.
        if commands is not None and not kept and not (
                kind == "calibration" and self._calibration_kept_elsewhere()):
            self._record_failure(kind, exc, flight, commands, request)

    def _calibration_kept_elsewhere(self) -> bool:
        """Whether a failed calibration's lines wait for `ensure_shading` to
        archive, with its commands: then they need no record of their own."""
        failed = getattr(self, "last_failed_calibration", None)
        return bool(failed and failed.get("data"))

    def _keep_failed_pass(self, flight: dict[str, Any], exc: BaseException,
                          commands: dict[str, Any] | None) -> bool:
        """Spool a pass that failed after its lines were read, to be filed:
        all of them, or those that arrived before the read was given up.
        Whether it was spooled: where it could not be, `_record_failure`
        keeps what it can of the pass instead.

        Its decoded pixels where the decode got that far. Where it did not,
        the lines exactly as they arrived, one row each with their tags --
        not a picture, and the record says so, but what scan.tif can hold of
        bytes nothing could decode; `raw.bin.gz` beside it is the pass.
        """
        why = f"{type(exc).__name__}: {exc}"
        layout = dict(flight.get("raw_layout") or {})
        pixels = flight.get("pixels")
        stage = "after the decode" if pixels is not None else "in the decode"
        if flight.get("cut_short"):
            # The lines of a read given up part way decode as any short read
            # does -- to the rows every plane reached -- where they decode.
            stage = "during the read"
            try:
                pixels = self.decode_index(flight["raw"], flight["params"],
                                           flight["channels"])[0]
            except Exception:                             # noqa: BLE001
                pixels = None
        decoded = pixels is not None
        if pixels is None:
            stride = int(layout.get("line_stride") or 0) or 1
            blob = flight["raw"]
            lines = len(blob) // stride
            pixels = np.frombuffer(blob, np.uint8, count=lines * stride
                                   ).reshape(lines, stride, 1)
        meta = dict(flight.get("meta") or {})
        meta.update({
            "width": layout.get("width"),
            "height": int(pixels.shape[0]),
            "bytes_per_line": layout.get("bytes_per_line"),
            "read_direction": (self.last_read_direction.as_record()
                               if self.last_read_direction is not None
                               else None),
            "commands": commands,
            "shading": None,
            # Not corrected, and not to be as though nothing had happened:
            # `library.corrected` hands it over as it came, saying why. Except
            # where it was never to be corrected: `shading=False` stays the
            # sentinel that says so, and the failure is `failed` and the tag.
            # Written over with this, a raw-on-purpose pass with no reference
            # -- calibration off -- read "correction was asked for" in
            # `verify` for good, and in `library.corrected`, both false.
            "shading_skipped": (f"the pass failed {stage}: {why}"
                                if flight.get("shading", True)
                                else SHADING_SKIPPED_EXPLICIT),
            "failed": {
                "stage": stage, "error": why,
                "pixels": ("decoded" if decoded else
                           "the lines as they arrived, one row each, tags "
                           "included -- not a picture"),
            },
        })
        spooled = self._debug_capture(pixels, meta, failed=True, capture={
            "reference": self._shading, "ccd_mask": self._ccd_mask,
            "raw": flight["raw"], "raw_layout": layout})
        if spooled:
            self._log(f"this pass was read in full and then failed ({why}); "
                      "its bytes are kept, and filed tagged failed once the "
                      "device has closed")
        return spooled

    @classmethod
    def failure_folders(cls, root: str | Path) -> tuple[Path, Path]:
        """Where `_record_failure` writes for the library at ``root``: beside
        its entries, and the system's temporary directory where that cannot
        be written -- in that order, which is the order to look in."""
        return (Path(root) / cls.FAILURES_DIR,
                Path(tempfile.gettempdir()) / cls.FAILURES_FALLBACK)

    def _record_failure(self, kind: str, exc: BaseException,
                        flight: dict[str, Any] | None,
                        commands: dict[str, Any] | None,
                        request: dict[str, Any] | None) -> Path | None:
        """Write down a pass that failed with nothing of it to file.

        The wedge cases -- START SCAN's status never coming, "no data for
        120 s at 0/N lines" -- fail before a line arrives, so there are no
        bytes for `_keep_failed_pass` to spool, and the commands that led
        there lived only in `last_failed_commands`, which went with the
        process. Each such failure leaves one small JSON instead, whatever
        the debug setting, under the library its pass would have been filed
        in (`failure_folders`): what it was asked for and set up as, every
        command sent with what came back (as `extra.commands` holds them),
        what it raised, the last READ STATE, the INQUIRY, and the source
        that sent it. A pass that read lines and kept none -- a caller that
        asked for no bytes -- leaves one too.

        A few kilobytes, written plain and renamed into place: the device is
        open, and nothing heavy is done with it open. Serialised as an
        entry's record is (`library._plain`). Never raises: a record that
        cannot be written is said, and the failure goes on as it was.
        """
        try:
            from . import library

            failed = (getattr(self, "last_failed_calibration", None)
                      if kind == "calibration" else None)
            state = getattr(self, "last_state", None)
            record = {
                "kind": kind,
                "failed_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                            time.gmtime()),
                "error": f"{type(exc).__name__}: {exc}",
                # Why there are no bytes beside this, for whoever looks for
                # the pass's entry and finds none.
                "bytes": self._why_no_bytes(kind, flight, failed, request),
                # How far a scan's read got, counted as its error counts them
                # -- one per plane per row -- whether or not they were kept;
                # None where it never began. A calibration's is counted in
                # bytes, as `calibration.bytes_drained`.
                "lines_arrived": (flight or {}).get("lines_arrived"),
                # Whether the device may still be mid-scan, and so wedged.
                "suspect": getattr(self, "suspect", None),
                "request": request,
                # What the pass had been set up as, where it got that far:
                # the exposure, gain and offset it sent, its mode, its role.
                "pass": (flight or {}).get("meta"),
                "calibration": ({k: v for k, v in failed.items() if k != "data"}
                                if failed else None),
                "commands": commands,
                # The last READ STATE this session read, which may be from
                # before the pass: nothing more is asked of a device that
                # may be wedged. `calibrated_since` as `carriage_record`'s
                # `stale`: a calibration ran after it.
                "last_state": None if state is None else {
                    "read_state": bytes(getattr(state, "raw", b"") or b"").hex()
                    or None,
                    "position": getattr(state, "position", None),
                    "warming_up": getattr(state, "warming_up", None),
                    "media_loaded": getattr(state, "media_loaded", None),
                    "calibrated_since": bool(
                        getattr(self, "_calibrated_since_state", False)),
                },
                # As this session last read it; never asked again here.
                "inquiry": library._describe_inquiry(
                    getattr(self, "_inquiry", None)),
                "shading_origin": getattr(self, "_shading_origin", None),
                "protocol_revision": PROTOCOL_REVISION,
                # Which code sent it: as an entry's `provenance` names it,
                # less what would run git with the device open.
                "driver": {
                    "commit_at_import": library._AT_IMPORT.get("commit"),
                    "dirty_at_import": library._AT_IMPORT.get("dirty"),
                    "source_sha256_at_import":
                        library._AT_IMPORT.get("source_sha256"),
                },
                # The library it was meant for: the temporary directory's
                # fallback is every library's. The session's library, as
                # its calibrations are, and not RPS7200_DEBUG_ROOT: `verify`
                # and `list` on the library the run files into are where
                # anyone looks for it.
                "library": library_named(self._library_root()),
            }
            text = json.dumps(record, indent=2, default=library._plain)
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            refused: list[str] = []
            for folder in self.failure_folders(self._library_root()):
                try:
                    # Below a library or a temporary folder that is there;
                    # a library whose drive has gone is the next place's.
                    storage.make_within(folder.parent, folder)
                    # Never over another: two failures in one second -- a
                    # metering probe and the retry after it -- are two.
                    path, n = folder / f"{stamp}_{kind}.json", 2
                    while path.exists():
                        path, n = folder / f"{stamp}_{kind}-{n}.json", n + 1
                    library._write_atomic(path, text)
                except OSError as why:
                    refused.append(f"{folder}: {why}")
                    continue
                self._log(f"this {kind} failed with nothing of it to file; "
                          f"what it sent, what came back and why it failed "
                          f"are in {path}")
                return path
            raise OSError("; ".join(refused))
        except Exception as problem:                      # noqa: BLE001
            self._log(f"could not write down the failed {kind} ({problem})")
            return None

    def _why_no_bytes(self, kind: str, flight: dict[str, Any] | None,
                      failed: dict[str, Any] | None,
                      request: dict[str, Any] | None) -> str:
        """Why a failure record has no lines beside it, in a few words."""
        if kind == "calibration":
            return ("no line of it arrived" if failed is not None
                    else "it failed before its read began")
        if flight is None:                    # before the pass was set up
            return "it failed before its read began"
        if flight.get("raw"):
            return "its lines could not be spooled"
        # Set by `read_planes` as the read begins and as each line comes,
        # whatever the caller kept: so the wedge reads as the wedge for a
        # caller that kept no bytes too -- `--no-library`, a roll filed
        # nowhere, a probe -- rather than as "kept no bytes", which its own
        # "no data ... at 0/N lines" contradicted.
        arrived = flight.get("lines_arrived")
        if arrived is None:
            return "it failed before its read began"
        if not arrived:
            return "no line of it arrived"
        if not ((request or {}).get("keep_raw")
                or getattr(self, "debug", False)):
            return ("its caller kept no bytes (keep_raw off, debug filing "
                    "off)")
        # Lines arrived, were to be kept, and are not: what joins them for
        # the spool failed before they were set down (`_after_a_failed_pass`).
        return "its lines could not be kept"

    def _debug_root(self) -> Path:
        """Where debug filing files: see `debug_root`."""
        if self.debug_root:
            return Path(self.debug_root)
        return self.debug_root_for(None)

    @classmethod
    def debug_root_for(cls, library_root: str | Path | None) -> Path:
        """Where debug filing files for a caller filing into ``library_root``.

        RPS7200_DEBUG_ROOT when the operator set it, that library otherwise,
        and `library.DEFAULT_ROOT` where there is none -- the rule
        `session.debug_filing_into` applies as a scanner opens, for a tool
        that has to know the disk before it opens anything (its free-space
        check counts the spool there).
        """
        from . import library
        return Path(os.environ.get(cls.DEBUG_ROOT_ENV) or library_root
                    or library.DEFAULT_ROOT)

    @classmethod
    def fallback_defaults(cls, library_root: str | Path | None
                          ) -> list[tuple[Path, str]]:
        """The default folder a session filing into ``library_root`` falls
        back on, with what names another, as `storage.default_refused` takes
        them: `library.DEFAULT_ROOT` where it names no library and
        RPS7200_DEBUG_ROOT is not set -- its calibrations, its failure
        records and its debug filing go there -- and nothing otherwise.
        Asked by the tools before they open anything, and by `open`."""
        from . import library
        if library_root or os.environ.get(cls.DEBUG_ROOT_ENV):
            return []
        return [(Path(library.DEFAULT_ROOT), cls.DEBUG_ROOT_ENV)]

    def _falls_back(self) -> bool:
        """Whether anything this session keeps goes to `library.DEFAULT_ROOT`
        (`debug_root_for`): its calibrations and failure records where it
        names no library, its debug filing where that is on and names none."""
        if self.debug_root or os.environ.get(self.DEBUG_ROOT_ENV):
            return False
        return not self.library_root or bool(getattr(self, "debug", False))

    def spool_place(self) -> Path | None:
        """The folder debug filing spools in, or will: None with it off.

        The spool itself once there is one -- the system's temporary folder,
        where the library could not take it, is a disk of its own -- and
        the folder it would be made in before. Asked by a free-space check,
        which counts a pass spooled twice over until it is filed.
        """
        if self._debug_spool is not None:
            return self._debug_spool
        if self.debug:
            return self._debug_root() / self.DEBUG_SPOOL_DIR
        return None

    def _library_root(self) -> Path:
        """Where this session keeps its calibrations: see `library_root`."""
        return (Path(self.library_root) if self.library_root
                else self._debug_root())

    def _debug_spool_dir(self) -> Path:
        """This session's spool, made on first use beside the library.

        Held as this session's (`locks.SPOOL`) for as long as it is: `tools/
        library.py file-spool` filed the passes of a spool a live session
        was still using and then removed it, and the session filed them
        again at its close -- or found its spool gone. The lock is kept in
        the lock folder, never in the spool, so it stops nothing removing
        the spool.
        """
        if self._debug_spool is not None and not self._debug_spool.is_dir():
            # Gone under a session that is still open -- a temporary-file
            # cleaner, where the library could not be written, or a hand.
            # Every pass after was refused at np.save, one log line each, and
            # the session's unfiled passes went with it. Made again, and said.
            self._log(f"debug: the spool {self._debug_spool} has gone; "
                      "passes spooled there before are lost, and a new one "
                      "is made for the rest of this session")
            self._forget_spool()
        if self._debug_spool is None:
            parent = self._debug_root() / self.DEBUG_SPOOL_DIR
            try:
                # The library's own folder at most, never the ones above it:
                # a library on a drive that has gone spools in the system's
                # temporary folder below, rather than in one made on C:.
                storage.make_within(self._debug_root(), parent)
                self._debug_spool = Path(tempfile.mkdtemp(
                    prefix=self.DEBUG_SPOOL_PREFIX, dir=parent))
            except OSError:
                # A library that cannot be written to is no reason to spool
                # nothing: the pass then waits in the system's temporary
                # directory, and the flush says where when it cannot file it.
                self._debug_spool = Path(
                    tempfile.mkdtemp(prefix=self.DEBUG_SPOOL_PREFIX))
            # A new folder, made by mkdtemp alone: nobody else can be
            # holding it. A lock folder that cannot be written costs only
            # this guard, and is said.
            try:
                self._spool_owner = locks.take(
                    locks.SPOOL, self._debug_spool, exclusive=True)
            except OSError as exc:
                self._spool_owner = None
                self._log(f"debug: the spool {self._debug_spool} is not held "
                          f"as this session's ({exc})")
            else:
                if self._spool_owner.note:
                    self._log(f"debug: {self._spool_owner.note}")
        return self._debug_spool

    def _forget_spool(self) -> None:
        """Let go of this session's spool: gone, removed, or left to be
        filed by hand -- which `file-spool` may do from now on."""
        owner = getattr(self, "_spool_owner", None)
        self._spool_owner = None
        if owner is not None:
            owner.release()
        self._debug_spool = None
        self._debug_reference_saved = None

    def debug_claim(self, pixels: np.ndarray | None
                    ) -> Callable[[Any], None] | None:
        """Say that the caller files the pass these raw pixels came from.

        Debug filing then leaves it out, so a tool that files its own entries
        can keep debug on and still not file each of its passes twice -- which
        at 7200 dpi was 43 GB of duplicate on a roll, and the reason the window
        and the tools used to switch debug off outright. With it off they filed
        nothing of the passes they do not keep themselves: metering probes,
        hold and aim prescans. Pass the very array `last_pixels_raw` held.

        **A claim is a promise, and the spooled copy is kept until it is
        kept.** Returns the caller's receipt, or None when nothing spooled is
        this pass: call it once the caller's own filing is over, with the
        entry it wrote -- the spooled copy is deleted then, not later, so a
        roll holds one or two frames in the spool rather than every frame
        until the window closes -- or with None when it could not file the
        pass, and debug filing files it after all. It used to delete a claimed
        pass at close() on the claim alone, and every claimant files *after*
        close(): a full library disk lost the pass from both places, which is
        the one case the spool is there for.

        Claim only a pass filed *with its bytes*. A caller that files one
        without them -- the session drops bytes that describe another pass --
        leaves the spooled copy, which has them, to be filed as well.
        """
        if pixels is None:
            return None
        # `getattr`: stand-ins subclass this without running `__init__`.
        with self._debug_lock:
            for item in getattr(self, "_debug_pending", ()):
                ref = item.get("pixels")
                if ref is not None and ref() is pixels:
                    item["claimed"] = True
                    self._debug_renote(item)
                    return functools.partial(self._debug_receipt, item)
        return None

    def _debug_renote(self, item: dict[str, Any]) -> None:
        """`_debug_note`, never costing the caller its pass for a sidecar."""
        try:
            self._debug_note(item)
        except Exception as exc:                          # noqa: BLE001
            self._log(f"debug: could not update {item.get('meta_path')} ({exc})")

    def _debug_receipt(self, item: dict[str, Any], entry: Any) -> None:
        """The claimant's answer for one pass: see `debug_claim`."""
        with self._debug_lock:
            if entry is None:
                # Not filed after all, so it goes back to being ours: the
                # flush files it, and until then its spool stays put.
                item["claimed"] = False
                self._debug_renote(item)
                self._log("debug: a pass its caller could not file is kept, "
                          "and filed with the rest")
                return
            self._debug_pending = [i for i in self._debug_pending
                                   if i is not item]
        if self._debug_unlink(item):
            self._log(f"debug: a filed pass left files behind in "
                      f"{self._debug_spool}")

    def debug_settle(self) -> None:
        """File what the spool still holds, now that every claimant is done.

        For a caller that claims passes (`debug_claim`) and files them after
        close(), as the window and the tools do: call this after that
        filing, with the device closed. close() files what nobody claimed and
        leaves a claimed pass still waiting for its caller's answer to this,
        with the spool it sits in. Here a claim that was never answered is
        taken as a pass nobody filed, and filed.
        """
        self._debug_flush(settle=True)

    @staticmethod
    def _debug_unlink(item: dict[str, Any]) -> int:
        """Remove one spooled pass's files. Returns how many would not go."""
        stuck = 0
        for key in ("image_path", "raw_path", "meta_path", "mask_path"):
            path = item.get(key)
            if path is not None:
                try:
                    Path(path).unlink(missing_ok=True)
                except Exception:                    # noqa: BLE001
                    stuck += 1
        return stuck

    @staticmethod
    def _file_spooled(item: dict[str, Any], root: str | Path,
                      inquiry: Any = None) -> Path:
        """File one spooled pass in the library at ``root``. Returns the entry.

        Its pixels are mapped, not loaded -- tifffile's writer walks them a
        strip at a time, so a 570 MB frame need not be resident; the built-in
        writer, without tifffile, copies the whole of it into one `bytes` and
        so does not keep this promise -- and the mapping is let go before
        this returns. POSIX lets a file be unlinked while it is mapped and
        keeps the inode until the mapping goes; Windows refuses outright, with
        WinError 32. That refusal was swallowed, so on Windows nothing was
        ever freed -- a 38-frame roll at 7200 dpi left 43 GB in the temporary
        directory, for ever. Letting go of the array is enough:
        `library.save` keeps no reference to it.
        """
        from datetime import datetime, timezone

        from . import library
        from .library import FilmNotes

        # When the pass was taken, which is what its id and `created` say:
        # filed after close(), or days later from a spool left behind, they
        # said when it was filed.
        captured = item.get("captured")
        created = (datetime.fromtimestamp(float(captured), timezone.utc)
                   if captured else None)
        image = np.load(item["image_path"], mmap_mode="r")
        try:
            return library.save(
                image, item["meta"],
                root=root,
                film=FilmNotes(notes=item.get(
                    "notes", "captured with RPS7200_DEBUG on")),
                tags=item.get("tags") or ["debug"],
                reference=item.get("reference"),
                ccd_mask=item.get("ccd_mask"),
                raw_path=item.get("raw_path"),
                raw_layout=item.get("raw_layout"),
                inquiry=inquiry,
                created=created,
            )
        finally:
            del image

    def _debug_flush(self, settle: bool = False) -> None:
        """Write the queued scans. Called after the transport is closed.

        Failures are logged and swallowed. Filing is a record-keeping duty, and
        losing the record is better than losing the session that produced it.

        A pass that is claimed, its caller not yet having answered for it, is
        left for `debug_settle` (``settle``), which the caller runs once its
        own filing is done; everything else is filed here. See `debug_claim`.
        """
        with self._debug_lock:
            # `getattr`: stand-ins subclass this without running `__init__`.
            queued: list[dict[str, Any]] = list(
                getattr(self, "_debug_pending", None) or ())
            # Only the claimed ones wait. close() used to file nothing at all
            # while any claim was open, and the tools file and settle after
            # their `with` block: a second Ctrl-C, or anything else that
            # escaped before that, left every metering probe and hold prescan
            # nobody had claimed unfiled in the spool, where before the claim
            # existed close() had filed them. Filing beside a claimant still
            # writing is safe -- `library._reserve` hands each writer a
            # directory of its own -- and it is what close() always did.
            waiting: list[dict[str, Any]] = (
                [] if settle else [i for i in queued if i.get("claimed")])
            pending = (queued if settle else
                       [i for i in queued if not i.get("claimed")])
            if queued:
                self._debug_pending = waiting
        if waiting:
            self._log(f"debug: {len(waiting)} claimed scan(s) still to be filed "
                      "by their caller; they stay in the spool until it has "
                      f"answered ({self._debug_spool})")
        if not pending:
            # Nothing to file, and perhaps still a spool: every pass in it
            # claimed and answered for leaves the reference they shared,
            # which is removed with the spool and never per pass. Returning
            # here left that directory behind in the library's `.spool`, one
            # per session, on any session whose every pass was claimed.
            if not waiting:
                self._debug_remove_spool()
            return
        self._log(f"debug: filing {len(pending)} scan(s) in the library ...")
        try:
            from . import library  # noqa: F401  (fails here, not per pass)
        except Exception as exc:
            self._log(f"debug: library unavailable ({exc}); {len(pending)} "
                      f"scan(s) left unfiled in {self._debug_spool}")
            # Forgotten, so a later pass spools elsewhere; see `failed` below.
            self._forget_spool()
            return

        root = self._debug_root()
        stuck = 0
        failed = 0
        lost = 0
        for n, item in enumerate(pending, 1):
            filed = False
            if item.get("claimed"):
                # Claimed and never answered for, with the claimant done: it
                # was not filed, as far as anybody can tell, and a pass filed
                # twice is a nuisance where one filed nowhere is a loss.
                self._log(f"debug: scan {n}/{len(pending)} was claimed and "
                          "never filed by its caller; filing it here")
            # Its files, before the library is asked: a spool whose files
            # were removed under it was reported "kept in" a folder that did
            # not hold them, and a pass whose raw bytes alone had gone left
            # an INCOMPLETE entry around an empty raw.bin.gz.
            spooled = [Path(p) for p in (item.get("image_path"),
                                         item.get("raw_path"))
                       if p is not None]
            gone = [str(p) for p in spooled if not p.exists()]
            if gone:
                left = [str(p) for p in spooled if p.exists()]
                self._log(f"debug: scan {n}/{len(pending)} cannot be filed: "
                          f"its spooled {', '.join(gone)} was deleted before "
                          "it could be"
                          + (f"; {', '.join(left)} is kept" if left else ""))
                # What is left of it stays, as a failure's does. With nothing
                # left it is lost, not failed: counted as failed, a spool
                # made again after the first was deleted was reported as
                # holding a pass it never saw, and kept on disk, empty, for
                # the sake of it.
                if left:
                    failed += 1
                else:
                    lost += 1
                continue
            try:
                entry = self._file_spooled(item, root, self._inquiry)
                self._log(f"debug: filed {n}/{len(pending)} -> {entry}")
                filed = True
            except Exception as exc:
                failed += 1
                self._log(f"debug: could not file scan {n} ({exc}); its spooled "
                          f"pixels, bytes and record are kept in {self._debug_spool}")
            finally:
                # Free each frame's spool as soon as it is filed, not at the
                # end. At 7200 dpi a frame spools 1.1 GB, so holding all 38 of
                # a roll through the flush would want 43 GB of disk on top of
                # the library being written -- the peak is what runs a machine
                # out of space, not the total.
                #
                # Only once it is filed. A spool unlinked after a failed save
                # was the only copy of that pass -- a full disk or a mistyped
                # RPS7200_DEBUG_ROOT deleted every scan it could not file.
                if filed:
                    stuck += self._debug_unlink(item)
        if stuck:
            # Said out loud rather than swallowed. The silence is what let the
            # leak above run for a whole platform without anyone noticing.
            self._log(f"debug: {stuck} spooled file(s) could not be removed; "
                      f"{self._debug_spool} is still on disk")
        if lost:
            self._log(f"debug: {lost} scan(s) were deleted from the spool "
                      "before they could be filed, and are lost")
        if failed:
            # Kept, all of it: the directory is the only copy of what failed.
            self._log(f"debug: {failed} scan(s) could not be filed and remain "
                      f"in {self._debug_spool}")
            # Forgotten rather than reused, so a later pass spools into a fresh
            # directory and cannot overwrite what is left here -- and let go,
            # so `file-spool` may file what is.
            self._forget_spool()
            return
        if not waiting:
            # Not while a claimed pass is still in it: its files are the only
            # copy until its caller answers.
            self._debug_remove_spool()

    def _debug_remove_spool(self) -> None:
        """Remove this session's spool, once nothing in it is waiting."""
        spool = getattr(self, "_debug_spool", None)
        try:
            if spool is not None:
                shutil.rmtree(spool, ignore_errors=True)
                # Only forget it once it is actually gone: this is the one
                # handle to the directory, and dropping it on a failed clean
                # loses the chance to say where the leftovers are.
                if not spool.exists():
                    parent = spool.parent
                    self._forget_spool()
                    # The library's `.spool` too, once nothing is in it --
                    # another session's spool, or one left by a failed filing,
                    # keeps it, which is what an rmdir refuses to remove.
                    if parent.name == self.DEBUG_SPOOL_DIR:
                        try:
                            parent.rmdir()
                        except OSError:
                            pass
        except Exception:
            pass

    # -- lifecycle ---------------------------------------------------------

    def open(self) -> DirectScanner:
        # The library this session files into held as in use, before the
        # device is claimed: a probe or a script opened beside `compact
        # --write` or a migration had its calibration and debug filing
        # written into entries being rewritten. Refused, nothing is sent.
        self._hold_libraries()
        if self._own_transport:
            try:
                self.t.open()
            except BaseException:
                self._let_go_of_libraries()
                raise
        return self

    def _hold_libraries(self) -> None:
        """Hold every library this session writes in -- its calibrations',
        and debug filing's where that is on -- as in use (`locks.LIBRARY`).

        The catch-all for the probes and scripts that open the scanner
        themselves; the window and the tools hold theirs for longer. Raises
        `locks.Refused` only for a holder that is rewriting one; a lock that
        cannot be taken for any other reason is said and does not refuse.

        And the catch-all for the default folder: a session that names no
        library keeps its calibrations, failure records and debug filing in
        ``./library``, wherever it was started. One that is not there is
        made only in the driver's own folder, and refused anywhere else
        with `storage.DriveMissing` (`storage.default_refused`): a probe
        run from another folder made a library of its own there, out of
        sight of `make verify`. Asked here, before the claim, so nothing is
        sent.
        """
        self._let_go_of_libraries()
        if self._falls_back():
            said = storage.default_refused(self.fallback_defaults(None))
            if said is not None:
                raise storage.DriveMissing(
                    f"not opening the scanner: {said} -- a script names its "
                    "library with `session.debug_filing_into(scanner, "
                    "<library>)`. Nothing was sent.")
        roots = [self._library_root()]
        if self.debug and self._debug_root() not in roots:
            roots.append(self._debug_root())
        held: list[locks.Held] = []
        for root in roots:
            try:
                taken = locks.take(locks.LIBRARY, root, exclusive=False)
            except locks.Refused as exc:
                for each in held:
                    each.release()
                raise locks.Refused(
                    f"not opening the scanner: {exc.who} is rewriting the "
                    f"library {root}; run this once it has finished. "
                    "Nothing was sent.", exc.holders, kind=exc.kind,
                    path=exc.path) from exc
            if taken.note:
                self._log(f"{taken.note}; going ahead")
            held.append(taken)
        self._library_holds = held

    def _let_go_of_libraries(self) -> None:
        held, self._library_holds = getattr(self, "_library_holds", []), []
        for each in held:
            each.release()

    def close(self) -> None:
        # Always attempt both, whatever state we think we are in: a scan left
        # running, or a command left half-issued, wedges the scanner until it is
        # power-cycled, and our idea of the state may be wrong.
        # No STOP SCAN and no bridge reset: the vendor software sends neither,
        # and resetting here is what left the next session unable to talk to the
        # scanner.
        self._scanning = False
        if self._own_transport:
            self.t.close()
        # Only now, with the device closed, is it safe to spend time writing.
        try:
            self._debug_flush()
        finally:
            # And only then is the library let go: debug filing writes in it.
            self._let_go_of_libraries()

    def __enter__(self) -> DirectScanner:
        return self.open()

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- basic commands ----------------------------------------------------

    def inquiry(self, refresh: bool = False) -> Inquiry:
        if not refresh and self._inquiry is not None:
            return self._inquiry
        head = self.t.command(_cmd(SCSI_INQUIRY, 5), read_size=5)
        length = head[4] + 4
        d = self.t.command(_cmd(SCSI_INQUIRY, length), read_size=length)

        def text(start: int, size: int) -> str:
            return d[start : start + size].decode("ascii", "replace").rstrip("\x00 ")

        def short(offset: int) -> int:
            return int.from_bytes(d[offset : offset + 2], "little")

        # Offsets follow sanei_pieusb_cmd_inquiry in pieusb_scancmd.c.
        result = Inquiry(
            vendor=text(8, 8),
            product=text(16, 16),
            model=short(116),
            firmware=text(32, 4),
            max_resolution=short(36),
            ccd_width=short(40),
            ccd_length=short(42),
            filters=d[44],
            depths=d[45],
            formats=d[46],
            optional_devices=d[50],
            frame=(short(108), short(110), short(112), short(114)),
            preview_resolution=short(54),
            raw_hex=bytes(d).hex(),
        )
        self._inquiry = result
        return result

    def _query(
        self, command: bytes, read_size: int, label: str, retries: int = 3
    ) -> bytes:
        """Run a status/parameter command, absorbing one-shot CHECK CONDITIONs.

        The scanner queues a sense condition and reports it on whatever command
        comes next, whether or not that command is the one it relates to.
        Reading the sense clears it, so a retry generally succeeds.

        A response shorter than asked for is refused here rather than handed
        back, because every caller decodes by fixed offset -- `get_gain_offset`
        reads d[102], `read_state` reads d[8] -- and a short buffer therefore
        raises IndexError from somewhere far from the cause. That is not
        theoretical: it wedged the scanner on 2026-09-13. `get_gain_offset`
        came back short inside `calibrate_shading`'s read loop, which catches
        ScanReadError and would have shrugged it off, but an IndexError is not
        a ScanReadError -- it escaped the loop, abandoned the calibration
        mid-read, and cost a power cycle.
        """
        last: Sense | str = ""
        for attempt in range(1, retries + 1):
            try:
                data = self.t.command(command, read_size=read_size)
            except CheckCondition:
                last = self.read_sense()
                self._log(f"  {label}: {last}")
                time.sleep(0.3)
                continue
            if len(data) < read_size:
                raise ScanReadError(
                    f"{label} returned {len(data)} bytes, expected {read_size}"
                )
            return data
        raise ScanReadError(f"{label} failed after {retries} attempts: {last}")

    def read_state(self, retries: int = 3) -> State:
        d = self._query(
            _cmd(SCSI_READ_STATE, 13), 13, "read_state", retries=retries
        )
        state = State(
            button=bool(d[0]),
            warming_up=bool(d[5]),
            scanning=d[6],
            busy=d[8],
            position=d[2],
            raw=bytes(d),
        )
        self.last_state = state
        self._calibrated_since_state = False
        return state

    def carriage_record(self) -> dict[str, Any] | None:
        """The last READ STATE before a pass, as evidence of where the carriage was.

        Recorded, not acted on: the bit is tied to the carriage only by the
        vendor captures. ``stale`` when a calibration ran after the read --
        calibration moves the carriage, which is exactly why the captures'
        three misses were each session's first pass.
        """
        state = self.last_state
        if state is None or not state.raw:
            return None
        return {"read_state": state.raw.hex(), "far_end": state.carriage_far,
                "stale": bool(self._calibrated_since_state)}

    def sense(self) -> bytes:
        return self.t.command(_cmd(SCSI_REQUEST_SENSE, 14), read_size=14)

    def read_sense(self) -> Sense:
        """REQUEST SENSE, parsed. Never raises.

        A sense read can itself fail -- the condition it was going to explain is
        often the reason -- and a caller deciding what a refusal meant still has
        to decide something. `Sense.unreadable` is that case, and it answers no
        to every question rather than pretending to be a code.
        """
        try:
            return Sense.parse(self.sense())
        except (UsbError, IndexError) as exc:
            return Sense.unreadable(str(exc))

    def _unit_ready_sense(self) -> Sense | None:
        """TEST UNIT READY; returns None when good, else what it complained of."""
        try:
            self.t.command(_cmd(SCSI_TEST_UNIT_READY, 0))
            return None
        except CheckCondition:
            return self.read_sense()

    def wait_warm(self, timeout: float = 300.0, poll: float = 5.0) -> None:
        """Wait out the lamp warm-up (about 80 s from cold).

        Polls TEST UNIT READY rather than READ STATE: while the lamp warms, the
        scanner answers NOT READY (ASC 0x04) to *every* command, READ STATE
        included, so asking it for its state cannot work.
        """
        deadline = time.monotonic() + timeout
        announced = False
        while True:
            info = self._unit_ready_sense()
            if info is None:
                return
            warming = info.key == 0x02 or info.not_ready
            if not warming:
                # Some other one-shot condition; reading the sense cleared it.
                self._log(f"  wait_warm: {info}")
                if time.monotonic() > deadline:
                    return
                time.sleep(0.5)
                continue
            if not announced:
                print(
                    f"  lamp warming up (up to {timeout:.0f}s) ...", flush=True
                )
                announced = True
            if time.monotonic() > deadline:
                raise TimeoutError(f"lamp still warming after {timeout:.0f}s")
            time.sleep(poll)

    def test_unit_ready(self) -> bool:
        """Standard SCSI TEST UNIT READY.

        Also the conventional way to clear a pending sense condition, which is
        why the backend leans on it between phases -- the scanner refuses data
        reads while one is outstanding.
        """
        try:
            self.t.command(_cmd(SCSI_TEST_UNIT_READY, 0))
            return True
        except CheckCondition:
            try:
                self._log(f"  unit not ready: {self.read_sense()}")
            except UsbError:
                pass
            return False

    def wait_ready(self, timeout: float = 120.0, poll: float = 0.5) -> bool:
        """Poll TEST UNIT READY until the scanner reports good, as SANE does."""
        deadline = time.monotonic() + timeout
        while True:
            if self.test_unit_ready():
                return True
            if time.monotonic() > deadline:
                self._log("wait_ready timed out")
                return False
            time.sleep(poll)

    # -- configuration -----------------------------------------------------

    def _write_sub(self, sub: int, filter_mask: int, value: int) -> None:
        """Send an 8-byte sub-command payload via SCSI WRITE."""
        data = bytearray(8)
        data[0:2] = sub.to_bytes(2, "little")
        data[2:4] = (8 - 4).to_bytes(2, "little")
        data[4:6] = filter_mask.to_bytes(2, "little")
        data[6:8] = value.to_bytes(2, "little")
        self.t.command(_cmd(SCSI_WRITE, 8), data=bytes(data))

    def set_exposure_time(self, values: tuple[int, int, int] = (100, 100, 100)) -> None:
        """Set relative exposure time per channel (0-100), one write each."""
        self._log(f"exposure time {values}")
        for mask, value in zip((0x02, 0x04, 0x08), values):
            self._write_sub(SUB_EXPOSURE, mask, value)

    def set_highlight_shadow(
        self, values: tuple[int, int, int] = (100, 100, 100)
    ) -> None:
        self._log(f"highlight/shadow {values}")
        for mask, value in zip((0x02, 0x04, 0x08), values):
            self._write_sub(SUB_HIGHLIGHT_SHADOW, mask, value)

    def get_shading_parms(self) -> list[dict[str, int]]:
        """Read the shading/calibration descriptor (prepare-then-read)."""
        prep = bytearray(6)
        prep[0] = SUB_CALIBRATION_INFO | 0x80  # bit 7 = prepare read
        self.t.command(_cmd(SCSI_WRITE, 6), data=bytes(prep))
        d = self._query(_cmd(SCSI_READ, 32), 32, "get_shading_parms")

        entries, entry_size = d[4], d[5]
        out = []
        for k in range(entries):
            base = 8 + entry_size * k
            out.append(
                {
                    "type": d[base],
                    "send_bits": d[base + 1],
                    "receive_bits": d[base + 2],
                    "lines": d[base + 3],
                    "pixels_per_line": int.from_bytes(
                        d[base + 4 : base + 6], "little"
                    ),
                }
            )
        self._log(f"shading parms: {out}")
        return out

    def set_scan_frame(
        self, x0: int, y0: int, x1: int, y1: int, index: int = 0x80
    ) -> None:
        """Set the scan window.

        Coordinates are 0-based pixels at the scanner's maximum resolution, so
        a full frame is ``(0, 0, ccd_width - 1, ccd_length - 1)`` -- not the
        ``x0,y0,x1,y1`` reported by INQUIRY, which describe something else.
        ``index`` is 0x80, matching what the backend sends; 0 is not accepted.
        """
        data = bytearray(14)
        data[0:2] = SUB_SCAN_FRAME.to_bytes(2, "little")
        data[2:4] = (14 - 4).to_bytes(2, "little")
        data[4:6] = index.to_bytes(2, "little")
        data[6:8] = x0.to_bytes(2, "little")
        data[8:10] = y0.to_bytes(2, "little")
        data[10:12] = x1.to_bytes(2, "little")
        data[12:14] = y1.to_bytes(2, "little")
        self._log(f"scan frame {x0},{y0} -> {x1},{y1}")
        self.t.command(_cmd(SCSI_WRITE, 14), data=bytes(data))

    @staticmethod
    def byte14_for(passes: int) -> int:
        """MODE SELECT byte 14 as this driver sends it, when not overridden.

        Its bit 0 leaves the carriage at the far end after the pass, so the
        pass after it may come back bottom-up. A static method so the demo's
        carriage takes the decision from here rather than a copy.
        """
        return 0x21 if passes == ONE_PASS_RGBI else 0x10

    def set_mode(
        self,
        resolution: int,
        passes: int = ONE_PASS_RGBI,
        depth: int = DEPTH_16,
        color_format: int = FORMAT_PIXEL,
        skip_shading: bool = True,
        calibrate: bool = False,
        sharpen: bool = False,
        fast_infrared: bool = False,
        halftone_pattern: int = 0,
        line_threshold: int = 0x80,
        byte14: int | None = None,
    ) -> None:
        """Configure the scan.

        ``skip_shading`` defaults to True deliberately: leaving it off is what
        sends the backend into the shading read this scanner cannot complete.

        ``byte14`` overrides the last meaningful byte, whose default below is
        known to be wrong -- see the comment there. It exists so the byte can be
        driven directly and measured; nothing in normal operation passes it.
        """
        quality = 0
        if sharpen:
            quality |= QUALITY_SHARPEN
        if calibrate:
            quality |= QUALITY_CALIBRATE      # byte 10; excludes skip-shading
        elif skip_shading:
            quality |= QUALITY_SKIP_SHADING   # byte 9
        if fast_infrared:
            quality |= QUALITY_FAST_INFRARED

        data = bytearray(16)
        data[1] = 16 - 1
        data[2:4] = resolution.to_bytes(2, "little")
        data[4] = passes
        data[5] = depth
        data[6] = color_format
        data[8] = BYTE_ORDER_INTEL
        data[9:11] = int(quality).to_bytes(2, "little")
        data[12] = halftone_pattern if halftone_pattern else 0x02
        data[13] = line_threshold
        # Byte 14 was read as "0x21 for RGBI, 0x10 for RGB" from two captures.
        # Bit 0 is now known to leave the carriage at the far end after the
        # pass, so the next pass may be read bottom-up; `rps7200.direction`
        # reads that from each pass's own lines rather than predicting it.
        # The full set of seven refutes that: RGB passes carry 0x21 twenty-six
        # times. What holds across all 71 MODE SELECTs is that *bit 0* tracks
        # the scan frame's y0 shifting by one line, which is bidirectional
        # scanning -- the carriage images going down, then coming back. The
        # upper nibble is not explained. See docs/protocol.md section 4.
        #
        # The default is left alone until the hardware says what it should be;
        # `byte14` is how that gets asked.
        data[14] = byte14 if byte14 is not None else self.byte14_for(passes)

        self._log(
            f"mode res={resolution} passes={passes:#04x} depth={depth:#04x} "
            f"format={color_format:#04x} quality={quality:#04x}"
        )
        self.t.command(_cmd(SCSI_MODE_SELECT, 16), data=bytes(data))

    # -- scanning ----------------------------------------------------------

    def cmd_17(self, value: int = 1) -> None:
        """Vendor command 0x17, sent right after the scan frame.

        This is what makes the scanner *grant* "skip shading analysis". Without
        it, MODE SELECT with quality bit 0x08 is refused with sense 0x82
        ("calibration disable not granted"), the scanner insists on a shading
        pass, and the shading read then stalls at 32768 bytes.

        pieusb has this command but only issues it for models its config marks
        as having a slide transport -- which is 0 for model 0x31 -- so the stock
        backend never sends it here. CyberView always does.

        Captured bytes: cmd `0a 00 00 00 06 00`, data `17 00 02 00 01 00`.
        """
        data = bytearray(6)
        data[0:2] = SUB_CMD_17.to_bytes(2, "little")
        data[2:4] = (2).to_bytes(2, "little")
        data[4:6] = value.to_bytes(2, "little")
        self._log(f"cmd_17({value})")
        self.t.command(_cmd(SCSI_WRITE, 6), data=bytes(data))

    def slide(
        self, action: int = SLIDE_INIT, param: int = 0x16, value: int = 0
    ) -> None:
        """Drive the film/slide transport.

        pieusb only issues this when its config marks the model as having a
        slide transport, and for model 0x31 that flag is 0, so the stock backend
        never initialises the transport at all -- even though INQUIRY reports an
        ADF. SLIDE_NEXT is also how a whole strip gets advanced frame by frame.

        The payload is four bytes, ``action param 00 value``. ``param`` is 0x16
        in the capture this driver was reconstructed from; it takes 0x01, 0x13,
        0x14, 0x15 and 0x16 across the six captures with no visible difference,
        so it is left where it is. ``value`` matters: every film advance the
        vendor performs carries 1 there (once 2), never 0, which is what this
        driver used to send.
        """
        names = {
            SLIDE_NEXT: "next",
            SLIDE_PREV: "prev",
            SLIDE_INIT: "init",
            SLIDE_RELOAD: "reload",
        }
        self._refuse_if_suspect(f"a film move ({names.get(action, hex(action))})")
        self._log(f"slide transport: {names.get(action, hex(action))}")
        data = bytes([action, param, 0x00, value])
        self.t.command(_cmd(SCSI_SLIDE, 4), data=data)

    def _whole_frames(
        self, action: int, steps: int, timeout: float, poll: float, verb: str
    ) -> int | None:
        """Move whole frames and wait until `READ_STATE` says it happened.

        Waiting is the point, and it is the same waiting in both directions.
        `READ_STATE` byte 2 is the transport position, and it is the only signal
        in any capture that says the film has actually moved: it stepped
        0 -> 1 -> 2 -> 3 -> 4 across the strip session's four advances, and
        stayed put through a session that never advanced. The new value showed
        up 1.6 s to 6.2 s later, and the READ_STATE issued immediately after the
        command came back empty every time -- so the poll has to survive a
        failed read rather than treat it as the end.

        One frame per command, ``steps`` times. The value byte does not count
        frames -- ``04 01 00 02`` moved the film one, as ``04 01 00 01`` does
        (`docs/protocol.md` section 5) -- and a move of several frames sent
        as one command with ``value=steps`` moved one and reported success on
        the first change, where the demo moved them all.
        """
        if steps != 1:
            if steps < 1:
                raise ValueError(f"a move of {steps} frames")
            position = None
            for _ in range(steps):
                position = self._whole_frames(action, 1, timeout, poll, verb)
                if position is None:
                    return None
            return position
        before = self.position()
        # Where the film was has to be known before the move, or the first
        # poll to answer counts as the move whatever it says: the counter
        # lags the command by 1.6-6.2 s, so an unknown `before` took the old
        # position, read a second later, for the new one. Asked again, and
        # failing that the last reading there was.
        for _ in range(3):
            if before is not None:
                break
            time.sleep(poll)
            before = self.position()
        if before is None and self.last_state is not None:
            before = self.last_state.position
        self._moves_left_behind(then=verb, from_position=before)
        self.slide(action, param=0x01, value=0x01)

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(poll)
            now = self.position()
            if now is not None and now != before:
                self._log(f"{verb} to position {now}")
                return now
        self._log(
            f"no movement: position still {before} after {timeout:.0f}s"
        )
        return None

    def advance(
        self, steps: int = 1, timeout: float = 30.0, poll: float = 0.5
    ) -> int | None:
        """Move the film on by one frame, and wait until it has.

        The payload is the vendor's: ``04 01 00 01``, seen three times in
        ``600_ICE_FILM_STRIP_5.pcapng`` (with ``04 01 00 02`` once, for reasons
        the capture does not explain -- the position still moved by one).

        Returns the new position, or None if it never moved -- which is how a
        roll ends.
        """
        position = self._whole_frames(
            SLIDE_NEXT, steps, timeout, poll, self.ADVANCED
        )
        if position is None:
            self._log("treating that as the end of the film")
        return position

    def retreat(
        self, steps: int = 1, timeout: float = 30.0, poll: float = 0.5
    ) -> int | None:
        """Move the film back by one frame, and wait until it has.

        ``05 01 00 01``, the mirror of :meth:`advance`. This is what the vendor
        sends to rewind a finished roll, one frame per step, and it has been
        driven here five times in a row with the position stepping down by
        exactly one each time.

        Unlike an advance, a refusal is not the end of anything -- it usually
        means the film is already at the first frame. Returns the new position,
        or None if it did not move.
        """
        return self._whole_frames(SLIDE_PREV, steps, timeout, poll,
                                  self.WENT_BACK)

    def position(self) -> int | None:
        """Where the transport has the film, or None if it would not say.

        The one trustworthy signal that an advance happened -- see
        :meth:`advance`. Never raises: a READ_STATE issued right after a
        transport command comes back empty every time, so a caller polling this
        has to be able to tell "not yet" from "failed".
        """
        try:
            return self.read_state(retries=1).position
        except (CheckCondition, UsbError, ScanReadError, IndexError):
            return None

    def start_scan(
        self,
        retries: int = 15,
        ready_timeout: float = 600.0,
        ready_poll: float = 1.0,
    ) -> None:
        """Begin scanning.

        Two distinct conditions have to be waited out, and they are counted
        separately:

        * NOT READY (ASC 0x04) -- the scanner is still preparing. This is not a
          failure and does not consume a retry; higher resolutions take longer,
          60+ seconds at 1800 dpi. Polled until ``ready_timeout``.
        * UNIT ATTENTION 0x82 ("calibration disable not granted") and friends --
          one-shot conditions that clear when read. These do consume a retry,
          but typically need two or three attempts before the scan starts.
        """
        self._refuse_if_suspect("a scan")
        deadline = time.monotonic() + ready_timeout
        attempts = 0
        last = Sense.unreadable("the scanner never refused with a sense")

        while True:
            try:
                self.t.command(_cmd(SCSI_SCAN, 1))
                self._scanning = True
                return
            except CheckCondition:
                # read_sense rather than sense(): a REQUEST SENSE that itself
                # fails used to propagate straight out of this handler, leaving
                # the start abandoned mid-sequence, which is what wedges the
                # scanner. An unreadable sense is a reason to retry, not to
                # walk away.
                last = self.read_sense()

                if last.not_ready:        # still becoming ready
                    if time.monotonic() > deadline:
                        break
                    time.sleep(ready_poll)
                    continue

                attempts += 1
                self._log(f"  start_scan: {last} (retry {attempts}/{retries})")
                if attempts >= retries or time.monotonic() > deadline:
                    break
                time.sleep(0.5)
            except BaseException as exc:
                # Not a refusal: the SCAN went out and what the device made of
                # it is not known -- a status read that timed out, BUSY past
                # its deadline, Ctrl-C. It may be scanning. This used to escape
                # before any guard, so a roll counted the frame an ordinary
                # failure, advanced the film and started the next pass into it.
                self._scanning = False
                self._mark_suspect(f"{type(exc).__name__} as a scan was "
                                   f"started: {exc}")
                raise

        # Leave the scanner usable; an abandoned start wedges it otherwise.
        self._scanning = False
        raise CalibrationRequired(f"scanner refused to start: {last}")

    def finish_scan(self, polls: int = 3) -> None:
        """End a completed scan the way the vendor software does.

        CyberView never sends STOP SCAN. It reads all the data and then polls
        READ_STATE while the scanner settles. Sending STOP SCAN after a
        successful read appears to be what leaves this scanner unresponsive to
        the next session, and CLAUDE.md lists it among the commands never to
        send -- not to cancel a scan still running either: the recovery from
        an abandoned pass is a power cycle (`suspect`).
        """
        self._scanning = False
        for _ in range(polls):
            try:
                self.read_state()
            except (CheckCondition, UsbError, ScanReadError):
                return
            time.sleep(0.2)

    def get_gain_offset(self) -> Settings:
        """Read the scanner's current exposure/gain/offset."""
        d = self._query(
            _cmd(SCSI_READ_GAIN_OFFSET, 123), 123, "get_gain_offset"
        )

        def short(offset: int) -> int:
            return int.from_bytes(d[offset : offset + 2], "little")

        return Settings(
            exposure=[short(60), short(62), short(64), short(98)],
            offset=[d[66], d[67], d[68], d[100]],
            gain=[d[72], d[73], d[74], d[102]],
            light=d[75],
        )

    def set_gain_offset(self, s: Settings, infrared: bool = False) -> None:
        """Write exposure/gain/offset.

        The scanner will not accept a data READ until this has been sent -- it
        answers ILLEGAL REQUEST otherwise. This is the calibration step it means
        by "calibration disable not granted".
        """
        # A byte each, refused rather than masked, as the exposure's two bytes
        # already are by `to_bytes`: masked, a gain of 256 went to the device
        # as 0 while the pass's record said 256 -- a record that disagrees
        # with what was sent, which is what re-evaluating a pass cannot have.
        for name, values in (("gain", s.gain), ("offset", s.offset)):
            wrong = [int(v) for v in values if not 0 <= int(v) <= 0xFF]
            if wrong:
                raise ValueError(f"{name} {wrong} does not fit the one byte "
                                 "it is sent in (0-255)")
        data = bytearray(29)
        for i in range(3):
            data[i * 2 : i * 2 + 2] = int(s.exposure[i]).to_bytes(2, "little")
            data[6 + i] = int(s.offset[i]) & 0xFF
            data[12 + i] = int(s.gain[i]) & 0xFF
        data[15] = s.light & 0xFF
        # With infrared enabled the vendor software sets byte 16 (extra
        # entries) and byte 27; both are 0 for a plain RGB pass.
        data[16] = 1 if infrared else (s.extra_entries & 0xFF)
        data[17] = s.double_times & 0xFF
        if infrared:
            data[27] = 1
        data[18:20] = int(s.exposure[3]).to_bytes(2, "little")
        data[20] = int(s.offset[3]) & 0xFF
        data[22] = int(s.gain[3]) & 0xFF

        self._log(f"gain/offset {s.describe()}")
        # Not a status query: a write, which probes and the roll also make
        # outside a pass -- a probe's restore after a read it abandoned.
        self._refuse_if_suspect("a gain and offset write")
        self.t.command(_cmd(SCSI_WRITE_GAIN_OFFSET, 29), data=bytes(data))

    def get_ccd_mask(self, size: int) -> bytes:
        """Read the CCD mask (SCSI COPY).

        ``sane_start`` performs this in "scan phase 3", immediately before
        reading scan parameters and image data. ``size`` is the shading width
        from :meth:`get_shading_parms`.
        """
        data = self._query(_cmd(SCSI_COPY, size), size, "get_ccd_mask")
        self._log(f"ccd mask: {len(data)} bytes")
        return data

    def get_parameters(self) -> ScanParameters:
        d = self._query(_cmd(SCSI_PARAM, 18), 18, "get_parameters")
        return ScanParameters(
            width=int.from_bytes(d[0:2], "little"),
            lines=int.from_bytes(d[2:4], "little"),
            bytes_per_line=int.from_bytes(d[4:6], "little"),
            filter_offset1=d[6],
            filter_offset2=d[7],
            available_lines=int.from_bytes(d[14:16], "little"),
        )

    def read_lines(
        self,
        lines: int,
        bytes_per_line: int,
        retries: int = 3,
        timeout_ms: int = 120_000,
        max_wait_s: float = 300.0,
    ) -> bytes:
        """Read ``lines`` scan lines.

        Retries like :meth:`_query` does: a queued one-shot sense condition is
        reported against whichever command arrives next, so the first attempt
        can be rejected for something that has nothing to do with this read.

        ``max_wait_s`` is well above the transport's 60 s default because a
        read here waits on the scanner physically scanning, not on a bus
        round trip. Infrared holds the device busy for its own ~212 s floor
        however few lines were asked for, so at low resolution with IR the
        60 s default expired first -- and abandoning a read mid-scan is what
        leaves this device needing a power cycle.
        """
        last = Sense.unreadable("no attempt was made")
        for _ in range(retries):
            try:
                data = self.t.command(
                    _cmd(SCSI_READ, lines),
                    read_size=lines * bytes_per_line,
                    timeout_ms=timeout_ms,
                    max_wait_s=max_wait_s,
                )
                # Every caller counts `lines` as read on return. A READ
                # answered OK with no data phase came back as b"" and was
                # counted anyway: a pass could reach its declared line count
                # early and be taken as complete while the device still held
                # lines. Refused, so the pass is not taken for whole.
                if len(data) != lines * bytes_per_line:
                    raise ScanReadError(
                        f"reading {lines} lines x {bytes_per_line} bytes "
                        f"returned {len(data)} bytes")
                if getattr(self.t, "last_breaks", 0):
                    self._check_resumed(data, bytes_per_line)
                return data
            except CheckCondition:
                last = self.read_sense()
                self._log(f"  read_lines: {last}")
                time.sleep(0.3)
        if last.end_of_data:
            raise EndOfData(
                f"scanner has no more lines (asked for {lines}): {last}"
            )
        raise ScanReadError(
            f"reading {lines} lines x {bytes_per_line} bytes was refused: {last}"
        )

    def _check_resumed(self, data: bytes, line_stride: int) -> None:
        """Say whether a read the bus broke came back with its lines in place.

        The transport read on from where the data stopped instead of
        abandoning the read (`Transport._read_payload`), and where it stopped
        is counted from the buffer, which can be a packet off. A slip shows as
        lines that no longer start with their colour letter. Reported, not
        acted on: the bytes are kept either way, because the library keeps raw
        bytes, and a pass read to its end is one the scanner survives.
        """
        breaks = self.t.last_breaks
        lines = len(data) // line_stride
        bad = untagged_lines(data, line_stride)
        if bad:
            self._log(f"  read resumed after {breaks} broken transfer(s), but "
                      f"{bad} of {lines} lines lost their colour tag: the "
                      "resumed bytes are out of place")
        else:
            self._log(f"  read resumed after {breaks} broken transfer(s); all "
                      f"{lines} lines in place")

    def read_planes(
        self,
        params: ScanParameters,
        channels: int,
        batch: int | None = None,
        timeout: float = 3600.0,
        poll: float = 0.02,
        idle_timeout: float | None = None,
        keep_raw: bool = False,
    ) -> np.ndarray:
        """Read a frame and deinterleave it into ``(H, W, channels)``.

        In INDEX colour format the scanner sends one colour plane per line,
        each prefixed with a 2-byte header whose first byte is the ASCII channel
        letter -- 'R', 'G', 'B' or 'I'. A frame is therefore ``channels x height``
        lines of ``bytes_per_line + 2``.

        Reads are paced against ``available_lines``, which rises as the scanner
        physically scans. Asking for more lines than it has ready makes the read
        stall until it times out, and a bulk timeout is unrecoverable -- the
        device then needs a power cycle. This is why the vendor software's reads
        come in uneven sizes (216, 3, 216, 216, 105, 105): it takes whatever is
        ready.
        """
        bpl = params.bytes_per_line + INDEX_HEADER
        total_lines = channels * params.lines
        if batch is None:
            batch = batch_for(bpl)
        if idle_timeout is None:
            idle_timeout = self.READ_IDLE_S
        deadline = time.monotonic() + timeout

        self._log(
            f"reading {total_lines} lines x {bpl} bytes, {batch} per request"
        )

        chunks: list[bytes] = []
        # The pass in flight holds its lines as they arrive, not only once
        # they are all in: a read given up part way -- a timeout, a refused
        # read, Ctrl-C -- is the pass whose bytes are most worth keeping, and
        # they went with this list (`_keeps_what_a_failed_pass_left`).
        flight = getattr(self, "_in_flight", None)
        if flight is not None:
            # That the read began, and how far it got, whatever was kept: a
            # caller that keeps no bytes has no list of lines to tell a read
            # no line of which arrived -- the wedge -- from one that never
            # began, and its failure record called both "kept no bytes"
            # (`_why_no_bytes`).
            flight["lines_arrived"] = 0
        if flight is not None and keep_raw:
            flight.update(chunks=chunks, params=params, channels=channels)
        got = 0
        idle_since: float | None = None
        while got < total_lines:
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"read {got}/{total_lines} lines before timing out"
                )

            n = min(batch, total_lines - got)
            try:
                # The bulk transfer, and a pause part way through its payload,
                # get the same patience as a READ answered "not yet": a device
                # that stays silent rather than saying so used to be given up
                # at 120 s whatever the pass, short of an untied infrared
                # pass's ~220 s floor (`read_idle_s`).
                chunk = self.read_lines(n, bpl, retries=1,
                                        timeout_ms=int(idle_timeout * 1000))
            except NoDataYet:
                # The scanner has not scanned this far yet. This is its normal
                # way of saying "wait" -- the vendor software sees it on most
                # of its reads and simply asks again a moment later. Notably it
                # does not poll scan parameters to pace itself, and doing so
                # here was slow enough at high resolution to abort the scan.
                now = time.monotonic()
                idle_since = idle_since or now
                if now - idle_since > idle_timeout:
                    raise ScanReadError(
                        f"no data for {idle_timeout:.0f}s at "
                        f"{got}/{total_lines} lines"
                    ) from None
                time.sleep(poll)
                continue
            except EndOfData:
                self._log(f"end of data at {got}/{total_lines} lines")
                break

            idle_since = None
            chunks.append(chunk)
            got += n
            if flight is not None:
                flight["lines_arrived"] = got
            self._log(f"{got}/{total_lines} lines")
            # Structured, so a progress bar does not have to parse the line
            # above and then go quietly dead the day it is reworded.
            if self.progress_hook is not None:
                try:
                    self.progress_hook(got, total_lines)
                except Exception:                        # noqa: BLE001
                    pass

        blob = b"".join(chunks)
        # Every line is in: whatever goes wrong from here on is the host's, and
        # leaves nothing outstanding on the device.
        self._read_complete = True
        # Whether the device ended the read before the lines GET PARAMETERS
        # declared, which `scan` records with the pass: see `short_read`.
        self.last_read_short = len(blob) // bpl < total_lines
        layout = self._raw_layout(params, channels, blob)
        # And for the pass in flight, so one whose decode below -- or whose
        # realignment or correction after it -- then fails is still filed
        # with them (`_keeps_what_a_failed_pass_left`). Only where the bytes
        # are kept at all: a caller that asked for none files nothing. The
        # lines themselves are let go: the joined bytes are all of them.
        if flight is not None and keep_raw:
            flight.pop("chunks", None)
            flight.update(raw=blob, raw_layout=layout)
        if keep_raw:
            self.last_raw = blob
            self.last_raw_layout = layout
        else:
            # Cleared, never left over. A pass that did not keep its bytes used
            # to leave the previous pass's here, and `capture_record` handed
            # them on: debug filing put them beside this pass's pixels, which
            # is an entry whose bytes decode to a different photograph.
            self.last_raw = None
            self.last_raw_layout = None
        image, direction = self.decode_index(blob, params, channels)
        self.last_read_direction = direction
        if flight is not None and keep_raw:
            flight["pixels"] = image
        if direction.reversed:
            self._log("this pass was read bottom-up (its first line is "
                      f"{direction.lead}, its last {direction.trail or 'cut short'}); "
                      "turned upright")
        elif not direction.known:
            self._log(f"which way this pass was read is unknown: {direction.why}; "
                      "left as it came")
        return image

    @staticmethod
    def _raw_layout(params: ScanParameters, channels: int,
                    blob: bytes) -> dict[str, Any]:
        """Everything a decoder needs, so the bytes stay meaningful without
        this object. Line stride includes the 2-byte channel tag."""
        return {
            "format": "index",
            "bytes_per_line": int(params.bytes_per_line),
            "line_stride": int(params.bytes_per_line) + INDEX_HEADER,
            "index_header": INDEX_HEADER,
            "width": int(params.width),
            "lines": int(params.lines),
            "channels": int(channels),
            "byte_order": "little",
            "lines_received": len(blob) // (int(params.bytes_per_line) + INDEX_HEADER),
        }

    @staticmethod
    def _deinterleave(
        blob: bytes, params: ScanParameters, channels: int
    ) -> np.ndarray:
        """The pass's pixels, upright. See :meth:`decode_index`."""
        return DirectScanner.decode_index(blob, params, channels)[0]

    @staticmethod
    def decode_index(
        blob: bytes, params: ScanParameters, channels: int
    ) -> tuple[np.ndarray, ReadDirection]:
        """Deinterleave index-format lines into ``(H, W, channels)``, upright.

        Returns the image and the direction its own line tags say the pass was
        read in (`rps7200.direction`). A pass read bottom-up comes back with
        its rows in reverse order; they are turned here, in the decode, so
        every path from bytes to pixels -- a scan, the library's re-decode,
        the demo -- delivers the same upright picture and nothing downstream
        has to know. The raw bytes are not touched.

        Truncated to the planes' common height *before* turning: the lines
        are aligned by their index from the start of the read, and a short
        read loses its last lines -- the top of the picture, on a pass read
        bottom-up. Turning each plane first would misalign the planes by
        however many lines each one lost.
        """
        bpl = params.bytes_per_line + INDEX_HEADER
        depth_bytes = params.bytes_per_line // params.width if params.width else 2
        dtype = np.dtype("<u2") if depth_bytes == 2 else np.dtype(np.uint8)

        planes: dict[str, list[np.ndarray]] = {}
        for i in range(len(blob) // bpl):
            line = blob[i * bpl : (i + 1) * bpl]
            tag = chr(line[0])
            planes.setdefault(tag, []).append(
                np.frombuffer(line[INDEX_HEADER:], dtype=dtype)
            )

        order = [c for c in CHANNEL_ORDER if c in planes]
        if not order:
            raise ScanReadError(
                "no recognisable channel tags in scan data; "
                f"saw {sorted(set(planes))!r}"
            )
        if len(order) != channels:
            raise ScanReadError(
                f"expected {channels} channels {list(CHANNEL_ORDER[:channels])}, "
                f"but the scanner produced {len(order)}: {order} "
                f"({ {c: len(v) for c, v in planes.items()} })"
            )

        height = min(len(planes[c]) for c in order)
        direction = read_direction(blob, bpl, lines=params.lines, channels=channels)
        step = -1 if direction.reversed else 1
        image = np.stack([np.array(planes[c][:height][::step]) for c in order],
                         axis=-1)
        return image, direction

    #: The widest shading reference this device will produce, in columns.
    #:
    #: **Measured on the hardware 2026-09-13, and it is a ceiling, not a
    #: default.** `calibrate_shading(resolution=7200)` was run on the device:
    #: the shading descriptor came back declaring `pixels_per_line=10344` --
    #: a *byte* count, so 5172 columns -- which is the identical descriptor it
    #: declares at 3600 dpi. The calibration does not widen with the MODE
    #: SELECT resolution field, so no resolution argument can produce a
    #: reference for a 7200 dpi pass's 10344 columns. Asking again costs two
    #: minutes of scanner time and returns 5172 again.
    #:
    #: Numerically the same as :data:`CCD_MASK_SIZE`, and for the same reason:
    #: the mask carries one byte per calibration column.
    MAX_SHADING_COLUMNS = CCD_MASK_SIZE

    #: The only resolution wide enough that adjacent output columns are
    #: adjacent CCD elements rather than a subsampling of them. Below this,
    #: one of the two staggered element rows described below is simply never
    #: read, which is why the stagger has no visible effect at 3600 dpi and
    #: under -- see :meth:`_realign_native_column_stagger`.
    NATIVE_COLUMN_STAGGER_DPI = 7200

    #: Measured 2026-09-13 by cross-correlating a 7200 dpi frame's even and
    #: odd columns against each other, per channel, after removing each
    #: column's own fixed offset (its mean) so the correlation is about
    #: picture content and not the ordinary shading pattern. On two unrelated
    #: entries (different frames, `20260911T103600Z` and `20260911T104244Z`)
    #: and three crops each, correlation peaks cleanly at lag 4 -- 0.995-0.997
    #: against 0.95-0.96 at lag 0 -- for every one of R, G and B. This is the
    #: signature of a staggered linear CCD: two rows of elements, offset from
    #: each other along the scan direction to pack more columns than one row's
    #: pitch allows, so odd columns are physically reading the frame this many
    #: lines later than even ones.
    NATIVE_COLUMN_STAGGER_LINES = 4

    @staticmethod
    def _realign_native_column_stagger(
        image: np.ndarray, lines: int = NATIVE_COLUMN_STAGGER_LINES
    ) -> np.ndarray:
        """Undo the even/odd column stagger a native 7200 dpi read comes with.

        Without this, the two interleaved element rows are decoded as if they
        shared a scan line, which draws every other column shifted up or down
        against its neighbours -- a zigzag, column by column, that widens with
        distance from wherever the two happen to agree.

        Realigning costs the last ``lines`` rows of whichever parity leads:
        there is no data to shift the other parity *into*, so the frame is
        trimmed rather than padded. At 4 lines out of several thousand this is
        not worth trading for a seam.
        """
        if lines <= 0:
            return image
        h = image.shape[0]
        if h <= lines:
            raise ValueError(
                f"frame is only {h} lines; cannot realign a {lines}-line "
                "column stagger"
            )
        aligned = np.empty((h - lines, *image.shape[1:]), dtype=image.dtype)
        aligned[:, 0::2, ...] = image[: h - lines, 0::2, ...]
        aligned[:, 1::2, ...] = image[lines:, 1::2, ...]
        return aligned

    @staticmethod
    def _shading_columns_needed(
        frame: tuple[int, int, int, int], resolution: int
    ) -> int:
        """Predicted column count for a pass at this frame and resolution.

        Matches :meth:`calibrate_shading`'s own width formula, so ``scan()``
        can decide *before* physically taking a pass whether the reference
        already in hand will cover it, rather than discovering the mismatch
        only after the device has been read.
        """
        x0, _, x1, _ = frame
        return round((x1 - x0 + 1) * resolution / COORD_PER_INCH)

    # -- prescan and framing -----------------------------------------------

    def prescan(
        self,
        resolution: int = 300,
        frame: tuple[int, int, int, int] | None = None,
        keep_raw: bool = False,
        film: str = FILM_NEGATIVE,
        shading: bool = True,
        exposure_scale: float | Sequence[float] = 1.0,
        depth: int = DEPTH_8,
        metering: dict[str, Any] | None = None,
    ) -> tuple[np.ndarray, ScanParameters]:
        """Low-resolution RGB pass over the full transport.

        This is what the vendor software runs before every frame: 300 dpi,
        three channels, 8-bit, covering the whole scan area. It carries no
        infrared -- captures confirm the prescan is always ``passes=0x80`` --
        and exists to find where the picture actually sits.

        Shading is on, like every other pass: the reference is measured in
        16-bit units and this pass is 8-bit, so applying it unscaled used to
        drive every pixel to zero -- ``apply_shading`` now scales the whole
        reference down to the pass's own depth before subtracting the dark
        half, which is the fix, not skipping the correction. A raw prescan is
        still a picture shown before calibration is applied, which is exactly
        what this driver no longer does anywhere.

        ``exposure_scale``, ``depth`` and ``metering`` are for the contact
        sheet's look prescan only: the pass at the roll's one exposure, in
        16-bit, that shows what the scan will hold (`rps7200.contact.
        look_scales`; ``metering`` is the `fixed_exposure_record` that says
        so, carrying blue's lowered gain where its exposure is at the
        floor). Left at their defaults -- the device's own settings, 8-bit,
        no record -- the pass is exactly what it always was, and the scale and
        the record are handed to `scan` only when set, so a framing prescan
        sends the same commands as before.
        """
        looking: dict[str, Any] = {}
        if not _is_unity(exposure_scale):
            looking["exposure_scale"] = exposure_scale
        if metering is not None:
            looking["metering"] = metering
        image, meta = self.scan(
            resolution=resolution,
            infrared=False,
            depth=depth,
            **looking,
            frame=frame or FULL_FRAME,
            # True unless the caller chose raw on purpose (`--no-shading`).
            shading=shading,
            keep_raw=keep_raw,
            # Does not change the pass -- a framing pass runs at the device's
            # own settings and meters nothing. It is carried so the entry says
            # what was in the transport.
            film=film,
        )
        params = ScanParameters(
            width=meta["width"],
            lines=meta["height"],
            bytes_per_line=meta["bytes_per_line"],
            filter_offset1=0,
            filter_offset2=0,
            available_lines=0,
        )
        return image, params

    def session_start(self) -> None:
        """Open a session nearly the way the vendor software does after power-on.

        INQUIRY, then the vendor command 0xE7, then REQUEST SENSE and a SLIDE.
        0xE7 is refused on this model as an invalid opcode, and the vendor is
        refused too -- its REQUEST SENSE is the answer to that; measured, it is
        not what lets a calibration run (`docs/protocol.md` section 11).

        The SLIDE is not the vendor's. CyberView sends `00 01 00 04`; this
        sends `00 01 00 00`, `slide`'s value left at 0 -- and a value-0
        sub-frame command does move the film. So this moves it forward from
        where the operator put it, by `param 1`'s 2.84 units if value 0 moves
        as value 4 does, and no caller -- the probes, all of them -- records
        the move. Said here rather than changed: which of the two to send is
        a change to what the device is sent.
        """
        self.inquiry(refresh=True)
        try:
            self.t.command(_cmd(SCSI_VENDOR_E7, 4))
            self._log("0xE7 accepted")
        except CheckCondition:
            try:
                self._log(f"0xE7: {self.read_sense()}")
            except UsbError:
                pass
        except UsbError as exc:
            self._log(f"0xE7 failed: {exc}")
        try:
            self.sense()
        except UsbError:
            pass
        try:
            self.slide(0x00, param=0x01)
        except (CheckCondition, UsbError) as exc:
            self._log(f"opening slide failed: {exc}")

    @_keeps_what_a_failed_pass_left
    def calibrate_shading(
        self,
        resolution: int = 3600,
        timeout: float = 300.0,
        keep_data: bool = False,
    ) -> dict[str, Any]:
        """Run the scanner's shading calibration, as the vendor does at startup.

        This runs and returns data: 40 blocks, 1.66 MB, the scanner ending the
        pass itself. Whether it actually improves striping is UNVERIFIED -- the
        scan that would have measured it stalled before completing.

        What blocked this for four attempts was a PARAM call of my own: the
        vendor issues none during calibration, and mine was refused and
        evidently disturbed the pass. The width comes from the frame instead.
        The 0xe7 vendor command is not involved -- it is refused with ASC 0x20,
        and the vendor follows it immediately with REQUEST SENSE, so it is
        refused there too.

        Reconstructed from a capture taken from scanner power-on: this is the
        very first thing the vendor software does once the device is ready, and
        every later scan reuses the result (mode quality 0x0008, "reuse", versus
        0x0800 here, "calibrate now"). The vendor always calibrates at 3600 dpi,
        whatever resolution scans then follow, which is why that stayed the
        default here for a long time.

        ``resolution`` widens the pass so a reference can cover a scan the
        3600 dpi calibration cannot -- 7200 dpi's 10344 columns against 3600's
        5172. **No capture and no prior session has ever calibrated at
        anything but 3600 dpi.** Everything below this line is reconstructed
        from that one resolution and only verified there; a non-default value
        is exercising an untested combination and should be watched the first
        time it runs for real, not trusted on the strength of this docstring.

        Details that matter, all of which differ from an ordinary scan:

        * frame ``(0, 3431, 10343, 6888)`` -- the lower part of the transport,
          unrelated to ``resolution``: it is a physical span in the device's
          own 1/7200" coordinates, and a higher resolution only samples it
          more finely, the same way an ordinary scan frame does
        * three channels, mode depth 8-bit -- and four come back. The device
          sends infrared lines in this pass too, each channel in a dark and a
          lit phase, so the reference has a channel 3 and an RGBI pass's
          infrared plane is divided by it like the colour (``apply_shading``;
          every reference on record carries it)
        * ``SLIDE INIT`` carries ``10 01 00 00`` here, not the 0x15/0x16 second
          byte seen elsewhere
        * calibration lines come back **16-bit regardless of the mode depth**:
          2 * width + 2 bytes, so 10346 at 3600 dpi. Sizing the read from the
          mode depth reads nothing at all, which is why an earlier attempt
          drained zero bytes.
        * the vendor alternates 4-line and 72-line reads, re-reading and
          re-writing gain/offset between them
        """
        self._refuse_if_suspect("a calibration")
        self.last_failed_calibration = None
        # Every command of the calibration, with what came back -- the
        # 128-byte calibration info block, the shading descriptor, the gain
        # read-back -- kept with its bytes (`archive_calibration`).
        logger = getattr(self.t, "start", None)
        if callable(logger):
            logger()
        opened_on: State | None = None
        for _ in range(4):
            try:
                opened_on = self.read_state()
                if not opened_on.warming_up:
                    break
            # Empty is "not yet" here too, as in `scan`'s opening polls.
            except (CheckCondition, NoDataYet, ScanReadError):
                pass
            time.sleep(1)
        # What byte 8 said as the calibration began, said and kept with its
        # bytes. Not acted on: it was measured against the film once, with one
        # variable changed, and nothing corroborates it -- whoever started
        # this was asked instead (the window's box, the tools' --film-loaded).
        # It lay only in the READ STATE reply among the calibration's commands,
        # where nothing read it.
        media_loaded = None if opened_on is None else opened_on.media_loaded
        if media_loaded is False:
            self._log("note: READ STATE byte 8 says the transport is empty. "
                      "A calibration runs with the film in; if it is not, "
                      "stop and load it")
        self.wait_warm()
        self.test_unit_ready()

        self.set_exposure_time()
        self.set_highlight_shadow()

        prep = bytearray(6)
        prep[0:2] = (SUB_CALIBRATION_INFO | 0x80).to_bytes(2, "little")
        prep[2:4] = (2).to_bytes(2, "little")
        try:
            self.t.command(_cmd(SCSI_WRITE, 6), data=bytes(prep))
            info = self._query(_cmd(SCSI_READ, 128), 128, "calibration_info")
            self._log(f"calibration info: {info[:12].hex(' ')}")
        except (CheckCondition, ScanReadError) as exc:
            self._log(f"calibration info read failed ({exc}); continuing")

        self.set_scan_frame(*CALIBRATION_FRAME)
        try:
            self.cmd_17(1)
        except CheckCondition:
            pass
        # Read and write it back, as the vendor does immediately before this
        # pass. The values are not ours to choose: the device meters the
        # calibration pass itself and returns the same ~48000 light level
        # whatever is written here -- measured 2026-09-10, writing
        # 7540/5108/5108 still produced 9604/6506/6506 on all 40 blocks. A
        # `exposure_scale` parameter existed to make that testable and is gone
        # now that the answer is in: it looked effective and was not.
        #
        # Which is not the same as exposure being irrelevant to the reference.
        # It is not: a channel calibrated 3x below its scan exposure corrected
        # 13.0% -> 1.4%, one 6x below 8.2% -> 2.0%, and one 10x below got
        # WORSE, 10.0% -> 11.2%. The device simply does not let the host pick.
        self.set_gain_offset(self.get_gain_offset())

        self.set_mode(
            resolution=resolution,
            passes=ONE_PASS_COLOR,
            depth=DEPTH_8,
            color_format=FORMAT_INDEX,
            calibrate=True,
        )
        self.slide(SLIDE_INIT, param=0x01)
        self.wait_ready()

        started = time.monotonic()
        # Width comes from the frame, not from PARAM: the vendor issues no
        # PARAM at all during calibration, and calling it here is rejected and
        # may disturb the scan. Lines are 16-bit whatever the mode depth says.
        # Column count from the device's own descriptor. `pixels_per_line`
        # there is a BYTE count -- 10344 = 5172 columns x 16 bits -- which is
        # easy to read as columns and be exactly twice wrong. The frame-derived
        # value is the fallback, and the two are compared so a mismatch is
        # visible rather than silent.
        #
        # +1: the frame is inclusive of both endpoints, so its span is
        # x1 - x0 + 1 units. At 3600 dpi this only shows up as which way a
        # .5 rounds (5171.5 -> 5172, either way); at 7200 dpi there is no
        # rounding to hide behind and the off-by-one is exact -- 10343
        # against the 10344 every 7200 dpi pass has actually reported.
        x0, _, x1, _ = CALIBRATION_FRAME
        width = round((x1 - x0 + 1) * resolution / COORD_PER_INCH)
        #: The lines the descriptor declares, all entries together, where it
        #: could be read: see the check after the read.
        lines_declared: int | None = None
        try:
            parms = self.get_shading_parms()
        except (CheckCondition, ScanReadError) as exc:
            self._log(f"shading descriptor unreadable ({exc}); sizing from the frame")
        else:
            declared = [e["pixels_per_line"] // 2 for e in parms if e.get("pixels_per_line")]
            if declared:
                if declared[0] != width:
                    self._log(
                        f"note: descriptor says {declared[0]} columns, the frame "
                        f"implies {width}; using the descriptor"
                    )
                width = declared[0]
            lines_declared = sum(int(e.get("lines", 0) or 0) for e in parms)
            self._log(
                f"shading descriptor: {len(parms)} entries, "
                f"{lines_declared} lines declared, "
                f"{width} columns"
            )
        bpl = 2 * width + INDEX_HEADER

        self.start_scan()
        drained = 0
        collected: list[bytes] = []
        # Whether the scanner said it had finished. Anything that ends the
        # read before then leaves the device mid-scan.
        ended = False
        try:
            self._log(f"calibration reads: {bpl} bytes/line (width {width})")

            # The vendor issues nothing at all for nine seconds after START
            # SCAN -- not a poll, literal silence -- then TEST UNIT READY and
            # its first read. Polling here instead appears to disturb the
            # calibration: doing so left every read refused with ASC 0x20.
            self._log("waiting 10s in silence, as the vendor does")
            time.sleep(10.0)
            self.test_unit_ready()

            # The vendor alternates 4-line and 72-line reads, but conditionally
            # -- after a 4-line read it sometimes takes 72 and sometimes not,
            # judging by the data. Since that condition is unknown, read in
            # small fixed blocks until the scanner refuses. A refusal (ASC 0x20)
            # is answered before any transfer and is harmless; asking for lines
            # that do not exist stalls the bulk transfer instead, and a bulk
            # timeout leaves the device needing a power cycle.
            deadline = time.monotonic() + timeout
            blocks = 0
            while time.monotonic() < deadline:
                try:
                    self.set_gain_offset(self.get_gain_offset())
                except (CheckCondition, ScanReadError):
                    pass
                try:
                    chunk = self.read_lines(4, bpl, retries=1)
                except NoDataYet:
                    time.sleep(0.05)
                    continue
                except EndOfData:
                    # "No more lines", ASC 0x20: the only refusal that says
                    # the pass is over. Any other -- NOT READY, a one-shot
                    # UNIT ATTENTION, a sense that could not be read -- is not
                    # the scanner finishing, and used to be taken for it: the
                    # device was left mid-calibration and driven on, and the
                    # blocks read so far became the reference. It now leaves
                    # this loop as it came, as a lost read does, and the
                    # device suspect (below).
                    self._log(f"  scanner finished after {blocks} blocks")
                    ended = True
                    break
                drained += len(chunk)
                # Always kept: the reference is built from these bytes, so
                # collecting only on request meant the default path parsed an
                # empty buffer and quietly produced no reference at all.
                # `keep_data` decides whether the caller also gets them back.
                collected.append(chunk)
                blocks += 1
                if blocks % 10 == 0:
                    self._log(f"  {blocks} blocks, {drained/1e6:.2f} MB")
                # From the last block, not from the first read: the pass is
                # given up only once it has gone silent, as `read_planes`
                # gives up a pass. Counted from the start, a calibration still
                # sending at 300 s was abandoned mid-read -- the wedge -- for
                # being slow rather than for having stopped.
                deadline = time.monotonic() + timeout
            if not ended:
                # The scanner went silent without saying it had finished.
                # Building a reference from what arrived would be a partial
                # calibration passed off as a whole one, and the read it
                # leaves is an abandoned one.
                self._mark_suspect(f"the calibration sent nothing for "
                                   f"{timeout:.0f} s after {blocks} blocks")
                raise ScanReadError(
                    f"calibration went {timeout:.0f} s without a block after "
                    f"{blocks} and never said it had finished; no reference "
                    "was built from it")
            # This calibration's own width, not the module constant: the two
            # only coincide because every calibration before this one ran at
            # 3600 dpi. A wider pass needs a wider mask read to match.
            try:
                mask: bytes | None = self.get_ccd_mask(width)
            except ScanReadError as exc:
                # Refused after the scanner said it had finished, so nothing
                # is outstanding -- and every pass reads its own mask, which
                # is the one a correction uses. This one is only kept with the
                # calibration's bytes, and losing it cost the whole
                # calibration: 3-4 minutes, and the bytes with it.
                self._log(f"the calibration's CCD mask was refused ({exc}); "
                          "its lines are kept without it")
                mask = None
        except BaseException as exc:
            if not ended:
                self._mark_suspect(f"{type(exc).__name__} during the calibration "
                                   f"read: {exc}")
            # The lines that did arrive, for `ensure_shading` to archive
            # tagged failed. A calibration that raised -- part way through
            # its read, or after it -- dropped them, and they are the only
            # evidence of what the device sent.
            self.last_failed_calibration = {
                "data": b"".join(collected), "bytes_drained": drained,
                "pixels_per_line": width, "bytes_per_line": bpl,
                "resolution": int(resolution),
                "measured_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                              time.gmtime()),
                "failed": {"stage": ("after the read" if ended
                                     else "during the read"),
                           "error": f"{type(exc).__name__}: {exc}"},
            }
            raise
        finally:
            self.finish_scan()

        stopper = getattr(self.t, "stop", None)
        commands = stopper() if callable(stopper) else None
        data = b"".join(collected)
        measured_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        # The point of the pass. The scanner measured its per-column response
        # and handed it back; it does not apply it, so a calibration whose
        # result is discarded genuinely changes nothing in the image.
        reference = calculate_shading(data, width)
        # Held to the device's own count and to its two phases, channel by
        # channel (`calibration_shortfall`): end of data early looks, to the
        # loop above, exactly like the real end. The lines are kept all the
        # same (`archive_calibration`).
        arrived = len(data) // bpl
        shortfall = self.calibration_shortfall(reference, arrived, lines_declared)
        if shortfall is None and reference is not None:
            self._shading = reference
            self._shading_origin = {
                "action": "calibrated", "resolution": int(resolution),
                "width": int(width), "measured_utc": measured_utc,
            }
            # The gain and offsets this reference describes: the device sets
            # red's gain itself during the pass, so what was in force before
            # it is not the answer (`reference_mismatch`).
            self._reference_settings = settings_in_log(
                (commands or {}).get("sent"))
            if self._reference_settings is not None:
                self._shading_origin["device_settings"] = dict(
                    self._reference_settings)
            if mask is not None:
                self._ccd_mask = mask
            self._log(
                f"shading reference: {width} columns, channels "
                f"{reference.channels}, means "
                f"{[round(reference.mean[c], 1) for c in reference.channels]}"
            )
        else:
            # Not taken, and nothing it would have replaced is lost: a
            # calibration that ended after its dark lines used to become the
            # session's reference -- the dark level averaged as a one-point
            # "light" one, cached over the good file for every later --reuse
            # -- and one that ended with no lines at all left the session
            # none, whatever it had before.
            reference = None
            self._log(f"calibration incomplete after {blocks} blocks: "
                      f"{shortfall}; no reference was taken from it")

        # The calibration pass moved the carriage, so a READ STATE taken before
        # it no longer says where the carriage is. See `carriage_record`.
        self._calibrated_since_state = True
        return {
            "shading_calibration": True,
            "data": data if keep_data else None,
            "reference": reference,
            # Why `reference` is None, when it is; None for a whole one. The
            # one reason, under both names a reader may look for it by.
            "incomplete": shortfall,
            "measured_utc": measured_utc,
            # Byte 8 of the READ STATE it began with, as `media_loaded` reads
            # it; None when no READ STATE was answered.
            "media_loaded": media_loaded,
            "ccd_mask": mask,
            "bytes_per_line": bpl,
            "pixels_per_line": width,
            "bytes_drained": drained,
            "duration_s": round(time.monotonic() - started, 1),
            "resolution": int(resolution),
            "commands": commands,
            "lines_declared": lines_declared,
            "lines_arrived": arrived,
            "refused": shortfall,
        }

    @staticmethod
    def calibration_shortfall(
        reference: ShadingReference | None,
        arrived: int | None = None,
        declared: int | None = None,
    ) -> str | None:
        """Why a calibration's lines cannot stand as a reference, or None.

        The pass is two phases, unlit and then lit, in every channel:
        measured here at ~170-200 counts against ~47,000, 160 lines in 40
        blocks (`docs/shading-calibration-plan.md`), and a pass that stopped
        short stopped in the dark phase, the one that comes first. Its
        reference is the dark floor, divided into every scan after it and
        each filed as corrected. Two things are known well enough to hold it
        to, and it is held to both:

        * the device's own count, ``declared`` against the ``arrived`` lines.
          It declares one phase's lines (4 x 20) and sends both, about 160,
          so fewer than it declares is a calibration that ended in its dark
          phase.
        * its two phases, channel by channel, because the count alone cannot
          see an end of data exactly at the phase boundary: as many lines as
          declared, every one of them dark, and no level gap to split. Per
          channel, not ``reference.two_point``, which one channel splitting
          already makes true: cut off after red's first lit line, green and
          blue are still the dark floor alone. Red, green and blue must be
          there, and every channel that came back must split -- infrared
          too, which every calibration on record returned with a dark phase
          of its own (`docs/vignette-plan.md`). A channel that did not is
          one whose lit lines never came -- or, never seen, a device that
          sent only lit ones, where refusing costs a recalibration and not
          a roll divided by 170 counts.

        Every reason that applies is given, not only the first.
        """
        if reference is None:
            return "no calibration lines it could read"
        why = []
        if declared and arrived is not None and arrived < declared:
            why.append(f"{arrived} lines arrived where the descriptor declared "
                       f"{declared}; a reference from them would be the dark "
                       "phase, or part of it")
        missing = [name for channel, name in enumerate(("red", "green", "blue"))
                   if channel not in reference.ref]
        if missing:
            why.append(f"no {' or '.join(missing)} lines came back")
        unlit = [c for c in reference.channels if c not in reference.dark]
        if unlit:
            names = ", ".join("RGBI"[c] if c < 4 else str(c) for c in unlit)
            why.append(f"channel{'s' if len(unlit) > 1 else ''} {names} did "
                       "not split into a dark and a lit phase; a reference "
                       "from them would be one phase alone, most likely the "
                       "dark")
        return " -- and ".join(why) or None

    # -- exposure ----------------------------------------------------------

    #: This scanner's exposure, R, G, B, I, as READ GAIN/OFFSET answers it:
    #: a fixed reference rather than a readback, which every scale is
    #: metered against -- 9604/6506/6506/7745 in 1353 of 1359 recorded
    #: replies (read 2026-10-12). The other six read zeros, each a walk's
    #: first prescan after a refused first read.
    #:
    #: **For display and the demo only: never sent.** A pass scales what the
    #: device answers on the day (`pass_settings`); this only lets the window
    #: say beforehand what a manual factor will send (`manual_exposure`) --
    #: a forecast, and said as one -- and the demo's stand-in answer as the
    #: device does, from here rather than a copy of its own.
    BASE_EXPOSURE = (9604, 6506, 6506, 7745)

    @classmethod
    def manual_exposure(cls, factors: float | Sequence[float], film: str
                        ) -> list[tuple[str, int, str]]:
        """What a manual exposure factor would send on `BASE_EXPOSURE`, by
        channel: ``(name, counts, limit)``, the limit said where one holds
        it -- the 16-bit timer's top, which `Settings.scaled` clamps every
        pass to, and where it is reached; under blue's floor, which the
        scanner raises to about `BLUE_EXPOSURE_FLOOR` without a word; past
        black and white's cap for green and blue (`BW_EXPOSURE_CAP`), where
        its passes ran twice as long, which metering keeps to and a factor
        typed by hand is not held to. Pure: nothing is asked of the device.

        ``factors`` is one factor for every channel, or one a channel in R,
        G, B, I order, the rest unchanged -- as `scan` takes them."""
        base = Settings(exposure=list(cls.BASE_EXPOSURE),
                        gain=[0] * len(cls.BASE_EXPOSURE),
                        offset=[0] * len(cls.BASE_EXPOSURE))
        sent = base.scaled(factors).exposure
        if isinstance(factors, (int, float)):
            asked = [float(factors)] * len(sent)
        else:
            asked = [float(f) for f in factors]
            asked += [1.0] * (len(sent) - len(asked))
        out = []
        for channel, (counts, own, factor) in enumerate(
                zip(sent, cls.BASE_EXPOSURE, asked)):
            limit = ""
            # Blue's floor before the field's 100: under x0.0154 blue is
            # under both, and "B 100 (the shortest the field holds)" said a
            # count the scanner raises to about 3100 without a word.
            if own * factor > 65535:
                limit = f"the timer's top, reached at x{65535 / own:.2f}"
            elif channel == 2 and counts < BLUE_EXPOSURE_FLOOR:
                limit = (f"under blue's floor: the scanner gives it about "
                         f"{BLUE_EXPOSURE_FLOOR}")
            elif own * factor < 100:
                limit = "the shortest the field holds"
            elif (film == FILM_BW and channel in (1, 2)
                    and counts > BW_EXPOSURE_CAP[channel]):
                limit = (f"past black and white's {BW_EXPOSURE_CAP[channel]}, "
                         "where its passes ran twice as long")
            out.append((("R", "G", "B", "IR")[channel], int(counts), limit))
        return out

    def pass_settings(
        self,
        reference: Settings,
        exposure_scale: float | Sequence[float],
        metering: dict[str, Any] | None,
    ) -> Settings:
        """What a pass writes to GAIN/OFFSET: the reference, its exposure scaled,
        and blue's gain lowered where the metering behind the pass said so.

        The gain travels in the metering record rather than in the scales
        because every caller already hands that record to :meth:`scan` -- a
        roll as ``metering``, a metered pass through `last_metering` -- and
        a pass that was not metered keeps the device's own gain.
        """
        settings = reference.scaled(exposure_scale)
        blue_gain = (metering or {}).get("blue_gain")
        if blue_gain is not None and len(settings.gain) > 2:
            settings.gain[2] = int(blue_gain)
            self._log(f"blue gain {reference.gain[2]} -> {blue_gain}: its "
                      "exposure is at the scanner's shortest")
        return settings

    @staticmethod
    def wants_colour_pass(film: str, infrared: bool) -> bool:
        """Whether an RGBI pass on this film gets an RGB pass for its colour.

        A slide, scanned with infrared. Blue comes back 17.7-20.4x brighter
        in RGBI than in RGB on slide film, against ~5 on colour negative, and
        on a bright slide not even the exposure floor and the lowest gain
        together take it down far enough: on 2026-10-03 the RGBI pass of one
        clipped its sky and drew lines through it, where an RGB pass taken
        straight after had neither. So the colour comes from an RGB pass and
        the RGBI pass gives only its infrared (`rps7200.merge`). A negative's
        ~5 fits under its headroom, and it keeps its one pass.
        """
        return bool(infrared) and film == FILM_POSITIVE

    @staticmethod
    def fixed_scales(meter: str, exposure_scale: Sequence[float] | None
                     ) -> tuple[float, float, float] | None:
        """The scales a roll's ``exposure_scale`` names, or None where the
        roll is not ``fixed`` -- and a ValueError in words where the two do
        not agree: ``fixed`` with none, three finite positive numbers or
        not, or scales handed to any other meter, which would be ignored
        and leave the operator believing the roll ran at them."""
        if meter != METER_FIXED:
            if exposure_scale is not None:
                raise ValueError(
                    f"an exposure was given but the roll is metered "
                    f"{meter!r}, and would meter and ignore it; meter "
                    f"{METER_FIXED!r} scans at it")
            return None
        if exposure_scale is None:
            raise ValueError(
                f"meter {METER_FIXED!r} scans every frame at an exposure "
                "chosen beforehand, and none was given: it needs the R, G, B "
                "scales to send (the contact sheet's, or `--exposure-scale`)")
        try:
            values = tuple(float(v) for v in exposure_scale)
        except (TypeError, ValueError):
            values = ()
        if (len(values) != 3
                or not all(math.isfinite(v) and v > 0 for v in values)):
            raise ValueError(
                f"the exposure of a {METER_FIXED!r} roll is three positive "
                f"numbers, R, G, B; got {exposure_scale!r}")
        return values        # type: ignore[return-value]

    @staticmethod
    def fixed_exposure_record(
        scales: Sequence[float],
        decision: dict[str, Any] | None,
        *,
        film: str,
        infrared: bool,
        base_exposure: Sequence[int],
        base_gain: Sequence[int],
    ) -> tuple[list[float], dict[str, Any]]:
        """What a ``fixed`` roll sends and the record every frame is filed
        with: ``(scales, metering)``.

        ``scales`` are as sent. Where ``decision`` carries a ``blue_gain``
        key -- the sheet's, None where blue's exposure reaches -- it is
        written as it stands; where it does not, blue is held at the
        scanner's shortest exposure and its gain lowered as metering does
        (:meth:`metering_floor`), which is what a caller handing over scales
        alone is asking for. A count the 16-bit timer would wrap is refused:
        the pass would come out darker, not brighter.

        The record has `auto_exposure`'s keys that read the same for a
        decided exposure -- ``film``, ``locked``, ``infrared``,
        ``blue_headroom``, ``base_exposure``, ``base_gain``, ``scales``,
        ``limited``, ``blue_gain``, ``blue_gain_short`` -- so that
        `pass_settings` writes blue's gain from it and `colour_pass_exposure`
        sets a slide's RGB pass from it, and none of what only a probe has:
        no ``rounds``, ``levels``, ``target`` or ``region``. ``method`` says
        it was decided, and `scan` does not count it metered: its exposure
        is the request (`library.signature`).
        """
        out = [float(v) for v in scales]
        for c, v in enumerate(out):
            if c < len(base_exposure) and v * base_exposure[c] > 65535 + 0.5:
                raise ValueError(
                    f"{('R', 'G', 'B')[c]} at x{v:g} of {base_exposure[c]} "
                    f"is {v * base_exposure[c]:.0f} counts, past the 16-bit "
                    "timer's 65535, where it wraps and the pass comes out "
                    "darker, not brighter")
        decision = dict(decision or {})
        gain = base_gain[2] if len(base_gain) > 2 else BLUE_GAIN_DEVICE
        if "blue_gain" in decision:
            blue_gain = decision["blue_gain"]
            blue_gain_short = decision.get("blue_gain_short")
            limited = decision.get("limited")
        else:
            out, blue_gain, blue_gain_short, _ = DirectScanner.metering_floor(
                out, base_exposure, gain, target=EXPOSURE_TARGET,
                infrared=infrared)
            limited = None
        if limited is None:
            limited = ["", "", "floor" if blue_gain is not None else ""]
        record = {
            "method": METER_FIXED,
            "source": "contact sheet",
            "film": film,
            "locked": locks_white_balance(film),
            "infrared": bool(infrared),
            "blue_headroom": blue_rgbi_headroom(film) if infrared else None,
            "base_exposure": list(base_exposure),
            "base_gain": list(base_gain),
            "scales": [round(v, 4) for v in out],
            "limited": list(limited),
            "blue_gain": blue_gain,
            "blue_gain_short": blue_gain_short,
            "decided": {k: decision[k] for k in ("rule", "overall", "channels")
                        if k in decision},
        }
        return out, record

    @staticmethod
    def colour_pass_exposure(
        exposure_scale: float | Sequence[float],
        metering: dict[str, Any] | None,
    ) -> tuple[list[float], dict[str, Any] | None]:
        """The exposure for the RGB pass beside an RGBI one, from the RGBI pass's.

        Returns ``(scales, metering)`` to hand to :meth:`scan`. No probe is
        spent: metering's own probes were RGB passes, which is what this is.

        Red and green keep the RGBI pass's scales -- infrared changes nothing
        for them. Blue was held back for the infrared by its headroom, 24 on
        a slide, and needs none here: on a film metered locked it rejoins the
        group at green's scale, where locked metering puts it when no
        infrared follows; metered per channel, it takes the one proportional
        step from the last probe's reading that metering would have taken.
        Then every channel is predicted from that probe -- the sensor is
        linear -- and the group held back together if any would land over
        target, since a probe that sent blue at its floor never read blue at
        the group's exposure. Last, blue is held at its floor where it must be
        (:func:`blue_at_floor`), with the gain the record then carries.

        An exposure nobody metered -- the operator's own -- is taken as given.
        """
        if isinstance(exposure_scale, (int, float)):
            scales = [float(exposure_scale)] * 3
        else:
            scales = [float(v) for v in list(exposure_scale)[:3]]
        if not metering or len(scales) < 3:
            return scales, None
        target = float(metering.get("target") or EXPOSURE_TARGET)
        rounds = metering.get("rounds") or []
        last = rounds[-1] if rounds else None
        locked = bool(metering.get("locked"))
        wanted = list(scales)
        if locked:
            wanted[2] = wanted[1]
        elif last is not None and last["levels"][2] > 0.001:
            wanted[2] = last["scales"][2] * target / last["levels"][2]
        predicted = None
        held = 1.0
        if last is not None:
            predicted = [
                last["levels"][c] * wanted[c] / last["scales"][c]
                if last["scales"][c] else last["levels"][c]
                for c in range(3)
            ]
            over = [p for p in predicted if p > target + OVER_TARGET_TOLERANCE]
            if over:
                if locked:
                    held = target / max(predicted)
                    wanted = [v * held for v in wanted]
                else:
                    wanted = [v * min(1.0, target / p)
                              for v, p in zip(wanted, predicted)]
        base = list(metering.get("base_exposure") or [])
        gains = list(metering.get("base_gain") or [])
        base_gain = gains[2] if len(gains) > 2 else BLUE_GAIN_DEVICE
        blue_gain = None
        if len(base) > 2:
            ceiling = 65535 / base[2] if base[2] else wanted[2]
            wanted[2] = min(wanted[2], ceiling)
            at_floor = blue_at_floor(base[2], wanted[2], base_gain)
            if at_floor is not None:
                wanted[2], blue_gain, _, _ = at_floor
        record = dict(
            metering,
            infrared=False,
            blue_headroom=None,
            scales=[round(v, 4) for v in wanted],
            blue_gain=blue_gain,
            blue_gain_short=None,
            colour_pass={
                "from_scales": metering.get("scales"),
                "predicted": (None if predicted is None
                              else [round(v, 4) for v in predicted]),
                "held": round(held, 4),
            },
        )
        return wanted, record

    def colour_pass(
        self,
        rgbi_meta: dict[str, Any],
        *,
        resolution: int,
        frame: tuple[int, int, int, int] | None = None,
        film: str = FILM_POSITIVE,
        keep_raw: bool = True,
        shading: bool = True,
    ) -> ColourPass:
        """Take the RGB pass that gives an RGBI pass on a slide its colour.

        Straight after the RGBI pass, at its resolution and in its window,
        with nothing moved between, so the two differ by the carriage alone
        -- a pixel or two, which `rps7200.merge` registers. Its exposure is
        the RGBI pass's with blue's own (:meth:`colour_pass_exposure`).

        No ``should_stop``: a Stop pressed during the RGBI pass would land
        here and throw away a frame that had already been scanned. The one
        exception is the window's console closing, after which Windows ends
        the process within seconds, part way through this pass: the session
        does not call this then, and files the RGBI pass alone
        (`ScanSession._without_colour`).
        """
        scales, metering = self.colour_pass_exposure(
            rgbi_meta.get("exposure_scale", 1.0), rgbi_meta.get("metering"))
        self._log("colour pass: RGB at "
                  f"{[round(v, 3) for v in scales]}, for the colour the RGBI "
                  "pass's blue cannot hold on a slide")
        self._pass_role = {"kind": "colour pass"}
        image, meta = self.scan(
            resolution=resolution,
            infrared=False,
            frame=frame,
            exposure_scale=scales,
            film=film,
            keep_raw=keep_raw,
            shading=shading,
            metering=metering,
        )
        return ColourPass(image, meta, self.last_pixels_raw,
                          self.capture_record())

    # -- what metering does with a reading ---------------------------------
    #
    # The arithmetic that turns one reading of a probe's levels into the next
    # scales, kept out of `auto_exposure` so that it has one home. The contact
    # sheet (`rps7200.contact`) reads a walk's prescans and has to settle on
    # exactly what metering would have: the same lock, the same timer ceilings
    # and black-and-white caps, the same blue headroom and floor. Each is pure
    # -- nothing here asks the device -- and `auto_exposure` calls them in the
    # order it always did the same sums, so what it sends and what it logs have
    # not changed. Not the loop around them (rounds, tolerance, the stop
    # asked between probes), which is the scanner's alone.

    @staticmethod
    def metering_targets(count: int, target: float, infrared: bool,
                         infrared_blue_headroom: float) -> list[float]:
        """The level each of ``count`` channels is metered to.

        ``target`` for all of them, except blue when an RGBI pass follows: it
        comes back several times brighter there than in the RGB probe at the
        same exposure, so the probe aims it lower by ``infrared_blue_headroom``
        (:func:`blue_rgbi_headroom` for the film).
        """
        targets = [target] * count
        if infrared and len(targets) > 2:
            targets[2] = target / max(1.0, infrared_blue_headroom)
        return targets

    @staticmethod
    def metering_step(
        levels: Sequence[float],
        scales: Sequence[float],
        asked: Sequence[float],
        targets: Sequence[float],
        *,
        target: float,
        film: str,
        locked: bool,
        base_exposure: Sequence[int],
    ) -> tuple[list[float], list[bool], float]:
        """One proportional step from a probe's levels to the next scales.

        ``levels`` are what the probe read, a fraction of full scale per
        channel, taken at ``asked`` (what it was sent -- for a blue held at its
        floor, the floor, not the lower value it wanted); ``scales`` are what
        the loop wants so far, ``targets`` what each channel is aimed at and
        ``target`` the visible channels' own, which a locked blue is held back
        from. ``base_exposure`` is the device's, which the timer's ceilings
        are counted against.

        Returns ``(scales, limited, held)``: the new scales, which channels
        reached a ceiling this step, and the one factor a locked group was
        held back by (1.0 where it was not).
        """
        locked = bool(locked)
        visible = list(levels)[:3]
        ceilings = [
            exposure_ceiling(film, c, base_exposure[c])
            for c in range(len(scales))
        ]
        growth = []
        for c, level in enumerate(levels):
            if c >= len(scales):
                break
            # Locked: every visible channel moves by the one factor the
            # brightest of them needs, so none clips and the proportions --
            # the film's own cast -- survive. Infrared is metered alone.
            measured = max(visible) if (locked and c < 3) else level
            if measured <= 0.001:
                growth.append(4.0)          # far too dark to measure
            elif measured >= 0.999:
                growth.append(0.25)         # clipped; back well off
            else:
                growth.append(targets[c] / measured)

        # A locked film has to stay *locked* against the ceiling too. The
        # per-channel clamp below cannot do that: the ceilings are not
        # equal -- red's is x6.82 against x10.07 for green and blue,
        # because its base exposure is higher -- so clamping each channel
        # on its own silently pulls red 45% below the other two and puts a
        # cast on exactly the films the lock exists to keep the cast of.
        #
        # So hold the whole group back by one factor instead, the tightest
        # any of them needs. That under-exposes the scan rather than
        # colouring it, and `limited` says it happened.
        held = 1.0
        if locked:
            for c in range(min(3, len(growth))):
                want = scales[c] * growth[c]
                if want > ceilings[c] > 0:
                    held = min(held, ceilings[c] / want)

        out = list(scales)
        limited = [False] * len(out)
        for c in range(len(growth)):
            if locked and c == 2 and len(growth) > 2:
                # The group's own scale, held back by blue's share of the
                # target -- not this round's growth on top of the last,
                # which divided blue by its headroom again every round.
                out[2] = out[1] * (targets[2] / target)
                continue
            # From what this probe was sent, which for a blue at its floor
            # is the floor, not the lower value it wanted.
            sent = out[c] if (locked and c < 3) else asked[c]
            out[c] = sent * growth[c] * (held if (locked and c < 3) else 1.0)
            # Bound by what the timer can actually hold, not by a
            # guess. A fixed cap of 8x used to stop blue short: with film
            # loaded the device's own blue exposure sits low (6506 in one
            # scan), leaving room for 10x, and the cap -- not the hardware
            # -- was what kept the blue record dark.
            if out[c] > ceilings[c]:
                limited[c] = True
            out[c] = max(0.01, min(ceilings[c], out[c]))
        if held < 1.0:
            for c in range(min(3, len(growth))):
                if abs(out[c] - ceilings[c]) < 1e-6:
                    limited[c] = True
        return out, limited, held

    @staticmethod
    def metering_floor(
        scales: Sequence[float],
        base_exposure: Sequence[int],
        base_gain: int,
        *,
        target: float,
        infrared: bool,
    ) -> tuple[list[float], int | None, float | None, list[str]]:
        """Blue held at the scanner's shortest exposure, its gain doing the rest.

        Blue can be metered below the shortest exposure the scanner gives
        it -- a blue slide scanned RGBI, held back by its headroom, asked for
        1476 counts and got what ~3100 gives, a third of blue at the rail.
        The exposure is set to the floor, where it truly goes, and the gain
        takes the rest of the way down (:func:`blue_gain_for`), which it can
        do because it acts before the rail. `scan()` writes it with the pass.

        Returns ``(scales, blue_gain, blue_gain_short, notes)``: ``scales``
        with blue at the floor where it had to be, the gain to write (None
        where the exposure reaches), how far over its target blue still lands
        at the lowest gain (None unless it does), and the lines
        `auto_exposure` logs for it, in order.
        """
        out = list(scales)
        blue_gain = None
        blue_gain_short = None
        notes: list[str] = []
        if len(out) > 2 and len(base_exposure) > 2:
            wanted = base_exposure[2] * out[2]
            held_blue = blue_at_floor(base_exposure[2], out[2], base_gain)
            if held_blue is not None:
                out[2], blue_gain, achieved, factor = held_blue
                notes.append(
                    f"  blue wanted {wanted:.0f} counts, under the scanner's "
                    f"shortest of ~{BLUE_EXPOSURE_FLOOR}: exposure held there "
                    f"and blue's gain {base_gain} -> {blue_gain} "
                    f"(x{achieved:.2f} of the x{factor:.2f} wanted)"
                )
                if achieved > factor * (1 + OVER_TARGET_TOLERANCE / target):
                    blue_gain_short = round(achieved / factor, 3)
                    notes.append(
                        f"  note: blue still lands x{blue_gain_short:.2f} over "
                        f"its target at the lowest gain"
                        + ("; with infrared it will clip on this film -- "
                           "its colour wants an RGB pass of its own "
                           "(`colour_pass`)"
                           if infrared else "")
                    )
        return out, blue_gain, blue_gain_short, notes

    def auto_exposure(
        self,
        target: float = EXPOSURE_TARGET,
        percentile: float = 99.5,
        resolution: int = 300,
        infrared: bool = False,
        rounds: int = 2,
        tolerance: float = 0.08,
        start: Sequence[float] | None = None,
        film: str = FILM_NEGATIVE,
        infrared_blue_headroom: float | None = None,
        max_rounds: int | None = None,
        shading: bool = True,
        role: dict[str, Any] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> list[float]:
        """Find per-channel exposure scales by probing at low resolution.

        ``role`` is added to each probe's ``pass_role``: the roll and frame
        it metered for, where a roll does the metering.

        ``should_stop`` is asked before each probe round, before its first
        command, and a yes raises `StoppedBeforePass` naming the round: the
        probe in flight is read to its last line and no other is started.
        It was asked only once every round was done, so a Stop in round 1
        sat through round 2, and round 3 where a channel clipped. A roll
        meters with none; it stops between frames.

        Aims to put ``percentile`` of each channel at ``target`` of full scale
        -- high enough to use the range, with headroom so highlights do not
        clip. Returns scales to hand to :meth:`scan` as ``exposure_scale``.

        **Always probes in RGB, never in infrared**, and in at most two rounds:
        this is what the vendor software does. An infrared pass costs its own
        ~212 s floor however few lines are asked for, so metering in infrared
        would spend ten minutes to learn what a three-second pass can tell us.

        ``infrared`` therefore does not change how the probe is taken. It says
        the scan that follows will be RGBI, which matters only for blue: blue
        comes back several times brighter in an RGBI pass than in an RGB one at
        the *same* exposure, so a blue metered to fill the range in RGB clips in
        RGBI. Blue's target is divided by ``infrared_blue_headroom`` to leave
        room for that; passing None takes the value this ``film`` needs, which
        is not the same for all of them -- see :data:`BLUE_RGBI_HEADROOM`.

        Costing blue some exposure is the right trade here, and the vendor
        makes it too: its own captures meter blue to 1475-5906 where green sits
        near 40000, an order of magnitude down, and reuse those values verbatim
        for the infrared scan.

        Worth knowing how far that goes, from the three single-stock captures
        (`docs/protocol.md`): CyberView meters a colour negative's blue *below*
        the device's own base -- 5834 against 6506 -- meters black and white
        high on all three channels, and **does not meter a slide at all**,
        scanning it at `9604, 6506, 6506` on every pass. This driver meters
        everything. That is a deliberate divergence, not an oversight: metering
        a negative per channel is what takes the mask off before the ADC
        instead of quantising the blue record through it. Blue on this scanner carries no fixed column
        pattern -- it is noise-limited, not detail-limited -- so a darker blue
        costs little, while a clipped blue is unrecoverable.

        ``rounds`` is the normal number of probes and ``max_rounds`` the most
        that may be spent. They differ only for a clipped channel: a level at
        full scale says the channel is somewhere *above* it, so the retreat
        applied there is a guess rather than a measurement and is worth
        confirming. Everything else is settled in one proportional step,
        because the sensor is linear in exposure -- measured r^2 = 0.9999 over
        a 4x range on the 3600 dpi ladder in the library.

        What each round measured is left on :attr:`last_metering`, and
        :meth:`scan` files it with the entry. That is what makes the headroom
        above checkable from ordinary scans instead of a special experiment.

        ``film`` decides whether the visible channels are metered together or
        apart -- see :func:`locks_white_balance`. This matters: metering a slide
        per channel stretches each one to the same target and takes the cast
        off the picture. Infrared is always metered on its own, being no part
        of the colour balance.

        The channels differ enormously -- with no film in the transport blue
        saturates while red sits near a fifth of scale -- so a negative is
        metered per channel rather than with one global factor.
        """
        # Before the gain read and write below, which went to a suspect device
        # ahead of the first probe's refusal.
        self._refuse_if_suspect("metering")
        locked = locks_white_balance(film)
        # None means "whatever this film needs" -- the ratio differs by roughly
        # a factor of two between colour negative and black and white, and a
        # single number blew a third of the blue channel on the latter. An
        # explicit value still wins, so a probe can pin it.
        if infrared_blue_headroom is None:
            infrared_blue_headroom = blue_rgbi_headroom(film)
        # Cleared up front so a run that raises leaves no stale telemetry for
        # the next scan to file as its own.
        self.last_metering = None
        # The probe is always three-channel; `infrared` describes the scan
        # that follows, not this pass.
        channels = 3
        scales = list(start) if start else [1.0] * channels
        limited = [False] * channels
        full = 65535.0

        # The exposure every scale is relative to, read once and written back
        # before each round. On this device READ GAIN/OFFSET returns a fixed
        # reference rather than what was last written -- the exposure fields
        # hold 9604/6506/6506/7745 however different the value just written,
        # see `scan_roll` -- so the scales cannot compound either way; reading
        # it once and writing it back is what keeps that true if the device
        # ever did echo, rather than a premise the arithmetic leans on.
        base = self.get_gain_offset()
        self._log(
            f"auto-exposure: film={film}, "
            f"{'locked (one factor for R/G/B)' if locked else 'per channel'}"
        )

        # One further round is allowed, and spent only on a clipped channel --
        # see the ``rounds``/``max_rounds`` note in the docstring.
        budget = max(rounds, rounds + 1 if max_rounds is None else max_rounds)
        probes: list[dict[str, Any]] = []
        #: Where the film is, found on the first probe while it is still dark.
        region: tuple[slice, slice] | None = None
        #: The same, as a record: rows and columns of the probe, and the
        #: probe's size, so a pass at another resolution can be read over it.
        region_record: dict[str, list[int]] | None = None

        # Blue's floor as a scale of its base. A probe never asks for less: on
        # 2026-10-03 probes that did -- blue at ~1200 counts -- came back with
        # red and green on the rail at exposures that had read 0.17 a round
        # earlier, every round after the first, and metering backed them off
        # to a quarter until the scans were black. `scales` keeps what blue
        # *wants*; only what is sent is held at the floor, and the gain makes
        # up the difference after the rounds (see below).
        floor_scale = (BLUE_EXPOSURE_FLOOR / base.exposure[2]
                       if len(base.exposure) > 2 and base.exposure[2] else 0.0)

        for round_no in range(1, budget + 1):
            # Between probes, where stopping abandons nothing: the last one
            # is read whole, and nothing of this one has been sent.
            if should_stop is not None and should_stop():
                raise StoppedBeforePass(
                    f"stopped during metering, before probe round {round_no}")
            self.set_gain_offset(base)
            asked = list(scales)
            if len(asked) > 2 and asked[2] < floor_scale:
                asked[2] = floor_scale
            pinned = len(scales) > 2 and asked[2] > scales[2]
            self._pass_role = dict(role or {}, kind="metering probe",
                                   round=round_no)
            image, _ = self.scan(
                resolution=resolution,
                infrared=False,
                exposure_scale=asked,
                # The film in the transport, so a probe's entry says what it
                # measured. It changes nothing sent: the probe is RGB, and it
                # meters nothing itself. Every probe was filed "negative".
                film=film,
                # As the pass being metered: a scan taken raw on purpose is
                # metered raw, rather than its probe asking for a correction
                # the session has no reference for.
                shading=shading,
                # CLAUDE.md's rule is "file every scan, with its raw bytes",
                # without an exception for throwaway passes -- and a metering
                # probe is only throwaway until someone asks what it saw. At
                # 300 dpi it costs about 1.3 MB.
                keep_raw=True,
            )
            # Inside the film, not the whole window. The empty aperture is far
            # brighter than any part of the picture, so metering the whole frame
            # lets however much of it is in view decide the exposure -- measured
            # at 5.6-10.0% short on real prescans.
            #
            # Measured once, on this first pass, and reused. The detector needs
            # the aperture to be twice the median, and metering's whole job is
            # to brighten the film until it is nearly as bright as the aperture
            # -- so by the round that settles the exposure the contrast it
            # depends on is gone. Detecting each round would quietly stop
            # working exactly when it mattered.
            if region is None:
                region = metering_slice(image)
                rows, cols = image.shape[:2]
                region_record = {
                    "rows": list(region[0].indices(rows)[:2]),
                    "cols": list(region[1].indices(cols)[:2]),
                    "of": [int(rows), int(cols)],
                }
            crop = image[region]
            levels = [
                float(np.percentile(crop[..., c], percentile)) / full
                for c in range(crop.shape[2])
            ]
            self._log(
                f"auto-exposure round {round_no}: "
                + " ".join(
                    f"{'RGBI'[c]}={levels[c]:.0%}" for c in range(len(levels))
                )
            )
            # Blue's target is the one that moves: it comes back about 5x
            # brighter in an RGBI pass than in the RGB probe at the same
            # exposure, so a blue metered to fill the range here clips there.
            targets = DirectScanner.metering_targets(
                len(levels), target, infrared, infrared_blue_headroom)

            clipped = [level >= 0.999 for level in levels]
            probes.append({
                "round": round_no,
                "scales": [round(v, 4) for v in asked],
                "levels": [round(v, 4) for v in levels],
                "targets": [round(v, 4) for v in targets],
                "clipped": clipped,
            })

            # Asymmetric, and it has to be. `tolerance` is how far *under* a
            # target is close enough to stop; going over is not symmetric with
            # going under, because under costs a little noise and over clips,
            # which nothing downstream can undo.
            #
            # This was `abs(v - t) <= tolerance`, which at the old target of
            # 0.70 accepted up to 0.78 and was harmless. Raising the target to
            # 0.80 moved the top of that band to 0.88 -- past the knee at
            # CLIP_START -- and a B&W frame duly landed at 87%
            # with samples at the rail. Raising a target is not safe unless the
            # band above it is looked at too.
            over = OVER_TARGET_TOLERANCE
            # A blue held at its floor and still over target cannot be brought
            # down by another round; the gain does that afterwards.
            if all(-tolerance <= v - t <= over or (c == 2 and pinned and v > t)
                   for c, (v, t) in enumerate(zip(levels, targets))):
                break
            # Past the normal budget only to re-measure a retreat. A level at
            # full scale says the channel is somewhere above it, so the 0.25
            # below is a guess; every other correction is one proportional step
            # on a linear sensor and needs no confirming.
            if round_no >= rounds and not any(clipped):
                break

            scales, limited_now, held = DirectScanner.metering_step(
                levels, scales, asked, targets, target=target, film=film,
                locked=locked, base_exposure=base.exposure)
            for c, was_limited in enumerate(limited_now):
                if was_limited:
                    limited[c] = True
            if held < 1.0:
                self._log(
                    f"  locked metering held to x{held:.3f} of what it wanted, "
                    f"so R/G/B keep their proportions; the scan lands "
                    f"{100 * (1 - held):.0f}% under target"
                )

        self._log(f"auto-exposure result: {[round(v, 3) for v in scales]}")

        # Blue can be metered below the shortest exposure the scanner gives
        # it -- a blue slide scanned RGBI, held back by its headroom, asked for
        # 1476 counts and got what ~3100 gives, a third of blue at the rail.
        # The exposure is set to the floor, where it truly goes, and the gain
        # takes the rest of the way down (`blue_gain_for`), which it can do
        # because it acts before the rail. `scan()` writes it with the pass.
        base_gain = base.gain[2] if len(base.gain) > 2 else BLUE_GAIN_DEVICE
        # Through the class, not `self`: a stand-in that borrows this method
        # (the demo's) need not carry the helpers.
        scales, blue_gain, blue_gain_short, notes = (
            DirectScanner.metering_floor(
                scales, base.exposure, base_gain, target=target,
                infrared=infrared))
        for note in notes:
            self._log(note)

        # Left for scan() to file with the entry. Metering is the one step whose
        # inputs are otherwise unrecoverable -- the probe is thrown away and only
        # its conclusion survives -- so a scan that came out wrong could not be
        # told from one metered against a frame that asked for something odd.
        # With this, blue's RGBI headroom is measurable from ordinary scans.
        self.last_metering = {
            "target": target,
            "percentile": percentile,
            "film": film,
            "locked": locked,
            "infrared": infrared,
            "blue_headroom": infrared_blue_headroom if infrared else None,
            "resolution_dpi": resolution,
            "base_exposure": list(base.exposure),
            # What blue's gain is relative to, for a pass that sets it from
            # this record later -- a slide's RGB pass (`colour_pass_exposure`).
            "base_gain": list(base.gain),
            "rounds": probes,
            "scales": [round(v, 4) for v in scales],
            "limited": list(limited),
            # Set where blue's exposure ran out at the floor: the gain `scan()`
            # writes for blue, and, if even the lowest could not dim it enough,
            # how far over its target blue still lands.
            "blue_gain": blue_gain,
            "blue_gain_short": blue_gain_short,
            # Where every round was read. Detected once, on the first probe
            # (see above), and otherwise lost: a caller that reads the passes
            # it meters had to detect it again on each, and could judge two
            # rungs of one ladder over different pixels.
            "region": region_record,
        }

        # Exposure is a 16-bit timer count, and past full scale the firmware
        # wraps -- the pass comes out darker, not brighter. A channel that
        # wanted more than the timer holds was held at the ceiling and did not
        # reach the target; say so, because silently returning a scale that
        # could not be applied reads as a metering failure later.
        for c, was_limited in enumerate(limited):
            if was_limited and c < len(base.exposure):
                # The same guard the ceiling above carries. Without it this
                # message -- which exists only to explain the ceiling -- was the
                # one thing that could not survive the case it describes: the
                # scanner reported a zero exposure just after re-enumerating and
                # metering died here, inside the branch that reports the
                # problem, rather than in the arithmetic that handles it.
                room = (
                    f"{exposure_ceiling(film, c, base.exposure[c]):.2f}x of "
                    f"exposure {base.exposure[c]}"
                    if base.exposure[c]
                    else "the device reported an exposure of 0, so the fallback "
                    "ceiling of 8x"
                )
                where = (f"the black-and-white cap of {BW_EXPOSURE_CAP[c]} "
                         "counts, below the scanner's slow zone"
                         if film == FILM_BW and c in (1, 2) and base.exposure[c]
                         else "the timer ceiling")
                self._log(
                    f"  note: {'RGBI'[c]} is held at {where} "
                    f"({room} is all there is); this channel could "
                    f"not reach the target"
                )
        return scales

    # -- flat field --------------------------------------------------------

    # -- orchestration -----------------------------------------------------

    @_keeps_what_a_failed_pass_left
    def scan(
        self,
        resolution: int = 300,
        infrared: bool = True,
        depth: int = DEPTH_16,
        frame: tuple[int, int, int, int] | None = None,
        advance: bool = False,
        require_media: bool = True,
        exposure_scale: float | Sequence[float] = 1.0,
        auto_exposure: bool = False,
        exposure_target: float = EXPOSURE_TARGET,
        skip_shading: bool = True,
        shading: bool = True,
        film: str = FILM_NEGATIVE,
        keep_raw: bool = False,
        byte14: int | None = None,
        fast_infrared: bool = True,
        slide_init_param: int = 0x16,
        metering: dict[str, Any] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> tuple[np.ndarray, dict[str, Any]]:
        """Run one scan and return ``(image, metadata)``.

        The command order follows the vendor software's, recovered from a USB
        capture, where it is known to be load-bearing: :meth:`cmd_17` must
        follow the scan frame, or the scanner refuses to skip shading analysis
        and the scan cannot complete. See the README. It is not the vendor's
        order throughout -- gain and offset come after the frame, COPY and
        PARAM between SCAN and the first READ -- and `docs/protocol.md`
        section 8 lists where it differs.

        ``film`` reaches auto-exposure, and only auto-exposure: it decides
        whether the visible channels are metered together or apart. Getting it
        wrong on a slide takes the cast off the picture -- see
        :func:`locks_white_balance`.

        ``shading`` applies this session's shading reference, which is what
        removes the vertical striping. The scanner measures its per-column
        response but returns raw pixels, so the session calibrates once, up
        front, as the vendor does at power-on (`ensure_shading`). This method
        never returns a pass it was asked to correct uncorrected, and never
        calibrates inside one either -- that path stalled the device. Where the
        reference is missing or too narrow for this pass it raises
        :class:`~rps7200.protocol.ShadingUnavailable` (`uncalibrated`), and it
        raises *before* sending anything -- metering included -- so a refusal
        costs no scanner time. Pass ``shading=False`` to accept raw pixels on
        purpose.

        **A 7200 dpi pass cannot be corrected at all on this hardware** and is
        refused outright: the device's calibration will not produce a
        reference past :data:`MAX_SHADING_COLUMNS` columns whatever resolution
        it is asked for, and a 7200 dpi frame is twice that. See
        `docs/7200dpi-plan.md`.

        ``fast_infrared`` **ties the infrared plane's cost to the resolution
        asked for, and is on by default.** Without it an infrared pass costs
        ~220 s at every resolution -- a floor, indifferent to the line count.
        With it the floor is not spent at all and the pass costs what its lines
        cost: `7.5 s + 59.9 ms/line`, measured across five resolutions and
        fitting each to within 0.16 s.

        So the saving is whatever the floor was worth there -- 89% at 300 dpi,
        50% at 1800, and nothing above about 3700 dpi, where the line count has
        already overtaken the floor. Quality was measured at 1800 dpi on colour
        negative and 3600 on slide, eleven passes: the picture, the infrared
        plane and the dust it carries are all unchanged.

        Pass ``False`` for the fixed-cost pass. Worth knowing either way: the
        bit shifts where the carriage starts by a line or two, so passes taken
        with and without it are not pixel-aligned with each other.

        **CyberView sends it in none of 3,955 captured commands**, so this is
        the one field here with no capture behind it -- `tests/test_fast_infrared.py`
        holds the payload byte by byte instead. See `docs/fast-infrared-plan.md`.

        ``metering`` is the `last_metering` of a caller that metered this pass
        itself and hands over its ``exposure_scale`` -- a roll meters each
        frame before scanning it. The pass is then recorded as metered, with
        that record, exactly as one that set ``auto_exposure``.

        ``should_stop`` is asked before each metering probe (`auto_exposure`)
        and once more after metering, before the pass's first command, and a
        yes raises `StoppedBeforePass`: a Ctrl-C through metering's probes
        was otherwise followed by the rest of them and the whole pass it was
        pressed to prevent.
        """
        # What the caller took this pass for (`_pass_role`), taken now so that
        # a pass refused below cannot leave it to describe the next one.
        role, self._pass_role = self._pass_role, None
        if infrared and not supports_infrared(film):
            # Refused rather than warned. This spends an infrared pass --
            # about 110 s at 1800 dpi tied to the resolution, ~220 s untied --
            # and returns a plane holding the photograph instead of the dust --
            # measured on a B&W frame here at +0.97 correlation with green --
            # and it drags blue's metering along with it, which is what put 34%
            # of that scan's blue channel at the rail.
            #
            # Chromogenic black and white (XP2, BW400CN, anything C-41) is
            # dye-based and does clean properly. It is not FILM_BW: it is a
            # colour negative that looks grey, and belongs under
            # FILM_NEGATIVE, which is where the exception lives.
            raise self.infrared_blind(film)

        if frame is None:
            frame = FULL_FRAME

        if shading:
            # Never fall through to raw pixels for lack of a reference wide
            # enough, and never find out after the pass: both checks are made
            # before anything is sent -- before metering too, whose probes
            # would otherwise be spent on a pass that is then refused. Finding
            # out afterwards spends 5.5 minutes at 7200 dpi to learn what is
            # knowable here.
            needed = self._shading_columns_needed(frame, resolution)
            if not self.correctable_at(resolution, frame):
                # No resolution argument can widen the reference past this --
                # measured on the device, see MAX_SHADING_COLUMNS. Calibrating
                # would cost two minutes and return the same 5172 columns.
                raise self.uncorrectable(resolution, frame)
            if self._shading is None or needed > self._shading.pixels_per_line:
                reason = (
                    "no shading reference in this session" if self._shading is None
                    else f"the reference covers {self._shading.pixels_per_line} "
                         f"columns and this pass needs {needed}"
                )
                # Refused, not calibrated here. A calibration started inside a
                # pass used to be the fallback, and it is the one path recorded
                # as stalling the device: measured twice, `bulk read of 16384
                # bytes failed after 0 bytes: LIBUSB_ERROR_PIPE` right after the
                # shading descriptor, and the scanner stopped answering. The
                # same calibration asked for up front -- `ensure_shading`, the
                # window's Calibrate, the tools -- works. It was also reached
                # without anyone choosing it: `--no-shading` on a roll, a scan
                # queued behind a calibration that failed, a metering probe.
                raise self.uncalibrated(reason)

        # Here, before the first command, and not left to SLIDE INIT: a pass
        # on a device an earlier one was abandoned in used to send READ STATE,
        # the lamp wait, both sub-command ladders, the frame, gain and offset
        # and MODE SELECT -- metering's probes too -- before that refused it.
        self._refuse_if_suspect("a scan")

        if auto_exposure:
            # Probe in RGB whatever the scan will be, in at most two rounds --
            # the vendor's own sequence. Scans otherwise run at the scanner's
            # defaults, which land around 3-10% of full scale, most of the
            # 16-bit range unused.
            #
            # Blue does behave differently with infrared enabled, coming back
            # about 5x brighter at the same exposure (BLUE_RGBI_HEADROOM). That
            # is handled by metering blue lower when an RGBI scan follows, not
            # by probing in RGBI: an infrared probe costs its own ~212 s floor
            # per round.
            self._log(f"auto-exposure: probing in RGB (scan is "
                      f"{'RGBI' if infrared else 'RGB'})")
            exposure_scale = self.auto_exposure(
                target=exposure_target, infrared=infrared, film=film,
                shading=shading, should_stop=should_stop,
            )
            self._log(
                f"auto-exposure: {[round(v, 3) for v in exposure_scale]}"
            )

        # Between the probes and the pass, where stopping abandons nothing:
        # the probes are read to their last line, and nothing of this pass
        # has been sent.
        self._stop_before_pass(should_stop, metered=auto_exposure)

        # From here to the last line read is this pass: recorded, so the entry
        # can say exactly what it was sent. After metering on purpose -- the
        # probes are passes of their own, each with its own record.
        started_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        logger = getattr(self.t, "start", None)
        if callable(logger):
            logger()
        # And what the host does beside it, read once the last READ is in
        # (`hostload`): on the ledger's own clock, which no test replaces.
        load_since = hostload.now()
        # Nothing a pass before this one left may describe it -- a metering
        # probe's included. `read_planes` cleared `last_raw` only once a read
        # completed, so a pass that raised before its last line, or before
        # its read at all, left the previous pass's bytes for the next
        # `capture_record` to hand over as this one's.
        self.last_raw = None
        self.last_raw_layout = None
        self.last_pixels_raw = None
        self.last_scan_meta = None
        self._in_flight = None

        # Open with READ_STATE polling, as the vendor software does.
        for _ in range(4):
            try:
                if not self.read_state().warming_up:
                    break
            # An empty answer too: `position()` already takes it as "not yet",
            # and the READ STATE after a film move comes back empty every
            # time, so a hold's prescan 0.4 s after its nudge failed the frame
            # here over a status query the next poll would have answered.
            except (CheckCondition, NoDataYet, ScanReadError):
                pass
            time.sleep(1)
        self.wait_warm()
        self.test_unit_ready()

        if require_media:
            try:
                state: State | None = self.read_state()
            except (CheckCondition, NoDataYet, ScanReadError):
                state = None             # a note, not worth the pass
            if state is not None and not state.media_loaded:
                # Reported, not enforced: byte 8 was measured against the film
                # once, with one variable changed, and no capture can
                # corroborate it -- every one was taken with film in. This
                # printed byte 6 and called it unreliable, which it is; the
                # byte the driver reads is 8, and it is what said empty.
                self._log(
                    f"note: READ STATE byte 8 reads {state.busy:#04x}, which "
                    "has meant an empty transport; not enforced, since "
                    "nothing corroborates it -- continuing"
                )

        self.set_exposure_time()
        self.set_highlight_shadow()

        self.set_scan_frame(*frame)

        # Must come after the scan frame. Without it the scanner will not grant
        # "skip shading analysis" and insists on a shading pass it cannot serve.
        try:
            self.cmd_17(1)
        except CheckCondition:
            self._log("  cmd_17 reported a condition; continuing")

        settings = self.pass_settings(
            self.get_gain_offset(), exposure_scale,
            metering if metering is not None
            else (self.last_metering if auto_exposure else None))
        self.set_gain_offset(settings, infrared=infrared)
        if not _is_unity(exposure_scale):
            shown = (
                f"x{exposure_scale:g}"
                if isinstance(exposure_scale, (int, float))
                else "x" + "/".join(f"{v:g}" for v in exposure_scale)
            )
            self._log(f"exposure scaled {shown}: {settings.describe()}")

        passes = ONE_PASS_RGBI if infrared else ONE_PASS_COLOR
        channels = 4 if infrared else 3
        # Gated on `infrared` here rather than left to each caller. The bit
        # governs how the infrared plane is acquired, so on an RGB pass there
        # is nothing for it to govern -- and its behaviour there is simply
        # unmeasured: `docs/fast-infrared-plan.md` characterises it on RGBI
        # passes and says nothing about RGB. `tools/scan.py` and
        # `tools/scan_roll.py` each cleared it locally; the window did not, and
        # `gui-settings.json` persists the box ticked, so an ordinary RGB scan
        # from it was sending an untested combination. One gate here closes all
        # three callers, which is why the tools' own guards are now redundant
        # rather than load-bearing.
        fast_infrared = bool(fast_infrared and infrared)
        self.set_mode(
            resolution=resolution,
            passes=passes,
            depth=depth,
            color_format=FORMAT_INDEX,
            skip_shading=skip_shading,
            byte14=byte14,
            fast_infrared=fast_infrared,
        )
        self.test_unit_ready()

        self.slide(SLIDE_INIT, param=slide_init_param)
        self.wait_ready()

        # Taken at the last moment the carriage cannot have moved since: the
        # READ STATE polled above, marked stale if a calibration ran after it.
        carriage = self.carriage_record()
        self.last_read_direction = None
        mode = {"byte14_override": byte14, "skip_shading": bool(skip_shading),
                "slide_init_param": int(slide_init_param),
                "depth": int(depth), "passes": int(passes)}
        # What this pass is, for the record of one that is read in full and
        # then fails (`_keeps_what_a_failed_pass_left`). The meta below says
        # it again, and more, for one that does not.
        flight: dict[str, Any] = {"meta": {
            "resolution_dpi": resolution, "channels": channels, "film": film,
            "protocol_revision": PROTOCOL_REVISION,
            "channel_order": list(CHANNEL_ORDER[:channels]),
            "depth": 16 if depth == DEPTH_16 else 8, "frame": list(frame),
            "exposure": settings.exposure, "gain": settings.gain,
            "offset": settings.offset, "fast_infrared": bool(fast_infrared),
            "started_utc": started_utc, "mode": mode,
            "carriage_state": carriage,
        }}
        if role is not None:
            flight["meta"]["pass_role"] = role
        # Whether it asked to be corrected: a pass taken raw on purpose is
        # still that when it fails (`_keep_failed_pass`).
        flight["shading"] = bool(shading)
        self._in_flight = flight
        started = time.monotonic()
        try:
            image, params, ccd_mask = self._read_pass(
                channels, keep_raw, resolution,
                idle_timeout=self.read_idle_s(infrared, fast_infrared))
        finally:
            stopper = getattr(self.t, "stop", None)
            commands = stopper() if callable(stopper) else None
            flight["commands"] = commands
            # Once, here: after the read loop and never inside it, nor from
            # `progress_hook`. It cannot raise (`hostload.during`), and a
            # pass that failed is filed with it too.
            host_load = hostload.during(load_since)
            flight["meta"]["host_load"] = host_load

        # After the scan has settled, never inside it: the vendor polls
        # READ_STATE for several seconds once the last line is read and only
        # then moves the film.
        if advance:
            self.advance()

        # Recorded when applied: `scan.tif` then holds the decode *and* this,
        # and `library.decode_raw`/`reconstruct` replay it from the record.
        # Unrecorded, every 7200 dpi entry read "decode CHANGED" for ever, and
        # the session's shape guard took the 4 missing rows for another
        # pass's bytes and dropped them.
        stagger_realigned = 0
        if resolution == self.NATIVE_COLUMN_STAGGER_DPI:
            before = image.shape[0]
            image = self._realign_native_column_stagger(image)
            stagger_realigned = self.NATIVE_COLUMN_STAGGER_LINES
            if "pixels" in flight:
                flight["pixels"] = image
                flight["meta"]["stagger_realigned"] = stagger_realigned
            self._log(
                f"realigned {self.NATIVE_COLUMN_STAGGER_LINES}-line native "
                f"column stagger: {before} -> {image.shape[0]} lines"
            )

        # What the scanner sent, before flat-fielding. The library stores this
        # and not the corrected pixels: the reference is stored beside it, so
        # the corrected image is always recomputable, while a corrected file
        # cannot be un-corrected if the correction later turns out to be wrong.
        # Callers still get the corrected image -- see the return below.
        raw_pixels = image
        shading_report = None
        # Set only for a deliberate `shading=False` pass -- library.save reads
        # it as "raw on purpose", distinct from `shading_report`, which means a
        # correction happened. `shading=True` no longer has a soft-failure
        # path: see the raise below. It used to, and that silence was the bug
        # -- six 3600 dpi RGBI frames were filed uncorrectable on 2026-09-09
        # because a restarted session had no reference and every scan simply
        # logged one line and carried on. Half an hour of scanning, and nothing
        # in the entries said the correction had been wanted.
        shading_skipped = None
        if shading and self._shading is not None and params.width > self._shading.pixels_per_line:
            # Belt and braces. The width was checked against the frame before
            # the pass ran, so reaching here means the device produced a wider
            # pass than its own frame and resolution implied. Refuse anyway:
            # correcting half a frame is worse than correcting none, and
            # returning either silently is the bug this replaced.
            raise ShadingUnavailable(
                f"this pass came back {params.width} columns, wider than the "
                f"{self._shading_columns_needed(frame, resolution)} its frame "
                f"and resolution implied, and past the reference's "
                f"{self._shading.pixels_per_line}. Pass shading=False to "
                "accept raw pixels deliberately."
            )
        elif shading and self._shading is not None:
            image, shading_report = apply_shading(image, self._shading, ccd_mask)
            # Name the channel, not just the count. Clipping here is almost
            # always one channel -- blue -- and a total says nothing about
            # which exposure to lower.
            per = shading_report.get("clipped_per_channel") or []
            worst = ""
            if shading_report["clipped"] and per:
                c = max(range(len(per)), key=lambda i: per[i])
                share = per[c] / shading_report["clipped"]
                worst = f", worst {CHANNEL_ORDER[c]} at {share:.0%} of them"
            self._log(
                f"shading corrected: {shading_report['columns']}/"
                f"{shading_report['width']} columns"
                + (f", {shading_report['clipped']} samples clipped{worst}"
                   if shading_report["clipped"] else "")
            )
        elif shading:
            # The check before the pass makes this unreachable; kept so a
            # correction that was asked for can never quietly not happen.
            raise ShadingUnavailable(
                "no shading reference for this pass. Pass shading=False to "
                "accept raw pixels deliberately."
            )
        else:
            shading_skipped = SHADING_SKIPPED_EXPLICIT

        meta = {
            "resolution_dpi": resolution,
            "channels": channels,
            "film": film,
            "protocol_revision": PROTOCOL_REVISION,
            "shading": shading_report,
            "shading_skipped": shading_skipped,
            "channel_order": list(CHANNEL_ORDER[:channels]),
            "depth": 16 if depth == DEPTH_16 else 8,
            "frame": list(frame),
            "width": int(params.width),
            "height": int(image.shape[0]),
            # The lines GET PARAMETERS declared, a plane each, and whether
            # the device ended the read on "end of data" before they were
            # in. Such a pass decodes to fewer rows and was filed as an
            # ordinary one: without its raw bytes, whose layout alone held
            # the declared count, nothing in the entry said it was short.
            "lines_declared": int(params.lines),
            "short_read": bool(getattr(self, "last_read_short", False)),
            "bytes_per_line": int(params.bytes_per_line),
            # Read by get_parameters() and otherwise discarded. Recorded
            # because two passes at an identical frame and dpi have correlated
            # at lag -16 columns rather than lag 0, and these are the prime
            # suspect -- a suspicion that cannot be tested without the numbers.
            "filter_offsets": [int(params.filter_offset1), int(params.filter_offset2)],
            "exposure": settings.exposure,
            "gain": settings.gain,
            "offset": settings.offset,
            "exposure_scale": list(exposure_scale)
            if not isinstance(exposure_scale, (int, float))
            else exposure_scale,
            # Whether the exposure above was *metered* or *asked for*. The
            # library's signature() excludes a metered exposure deliberately --
            # it is an outcome that lands slightly differently every run without
            # changing what was requested. A commanded exposure is the opposite:
            # it is the request, and it is the only thing distinguishing the
            # members of a bracket, which are otherwise the same frame at the
            # same dpi, depth and channel count.
            "exposure_metered": exposure_was_metered(auto_exposure, metering),
            # Recorded on every pass, not only the ones that set it. A ladder
            # is six passes of one frame differing in nothing else, so an
            # entry that does not say which side it came from is not evidence.
            "fast_infrared": bool(fast_infrared),
            "duration_s": round(time.monotonic() - started, 1),
            # Which way the carriage read this pass, from its own line tags,
            # and whether the rows were turned upright -- `decode_index`.
            "read_direction": (self.last_read_direction.as_record()
                               if self.last_read_direction is not None else None),
            # Rows the native column-stagger realignment trimmed, 0 when none
            # ran. The one host transform `scan.tif` carries beyond the decode.
            "stagger_realigned": stagger_realigned,
            # When the pass began, in UTC. An entry's id and `created` are when
            # it was filed, which for a spooled or queued pass is later.
            "started_utc": started_utc,
            # What defined the pass and was otherwise spent and forgotten: the
            # mode choices, and every command sent with what came back.
            "mode": mode,
            "commands": commands,
            # The seconds of each kind of heavy host work -- filing, the
            # window's Save all, Export, Duplicate, its full view -- that ran
            # while this pass did, `{}` for none (`hostload`). With the gaps
            # in `commands.image_reads`, the record of what CLAUDE.md's
            # open-device question has never had measured.
            "host_load": host_load,
            # Where this pass's shading reference came from, and when --
            # whenever there is one in force, applied or not: a pass taken raw
            # on purpose is filed with it all the same (`capture_record`), and
            # its entry said nothing of whether that was this session's
            # reference or a cache from weeks before.
            "shading_origin": (dict(origin)
                               if self._shading is not None
                               and (origin := self._shading_origin)
                               else None),
            # The READ STATE taken before the pass, kept as evidence of where
            # the carriage was. `carriage_record` says why nothing acts on it.
            "carriage_state": carriage,
        }
        # The sub-frame moves since the pass before (`nudge_units`): what put
        # the film where this pass saw it. And those a whole-frame move left
        # behind, kept under their own name, never as how this frame got
        # here -- taken by a prescan or a scan, not a metering probe, so they
        # land on a pass every caller files (`_take_moves`).
        meta["moves_before"], left = self._take_moves(role)
        if left:
            meta["moves_left_behind"] = left
        # Only for a scan that did its own metering. The probe passes inside
        # auto_exposure() are scans too, and attaching this to them would file
        # the *previous* frame's metering against them.
        if auto_exposure and self.last_metering is not None:
            meta["metering"] = self.last_metering
        elif metering is not None:
            # Metered by the caller, and so every roll frame: they were filed
            # `exposure_metered: false` with no block at all, which is what
            # a commanded exposure looks like -- and `signature` then took
            # an outcome of metering for the request.
            meta["metering"] = metering
        # What the delivered files say of the light this pass got (`light`):
        # worked out here, where the reference and the correction's report are
        # at hand, and for this pass -- a slide's merged picture carries its
        # RGB pass's record, and so its light. Never filed (`library.save`).
        meta["light"] = light_of_pass(
            self._shading, meta["exposure_scale"], shading_report,
            infrared=infrared, gain=settings.gain,
            metering=meta.get("metering"))
        # A pass only debug filing keeps -- a metering probe, a verification
        # prescan -- says what it was for, where nothing else would: filed
        # tagged `debug` and nothing more, it could not be told from any other
        # pass, nor matched to the frame it served.
        if role is not None:
            meta["pass_role"] = role
        # The raw pixels, not the corrected ones: see `raw_pixels` above.
        self._debug_capture(raw_pixels, meta)
        # Done: the pass did not fail, and its bytes are not held twice.
        self._in_flight = None
        # For a caller that files this pass itself rather than through debug
        # filing. Set on every pass, so it is never a stale leftover the way
        # `last_raw` once was -- but it describes the pass that *just* ran, so
        # read it immediately. `scan_roll` copies it onto the frame instead of
        # reading it later, because a frame's prescan runs several passes
        # before its image.
        self.last_pixels_raw = raw_pixels
        # Same contract as `last_pixels_raw`: this pass, read it now. It exists
        # for `prescan()`, which returns ScanParameters rather than meta, and
        # whose callers were hand-building a meta instead -- which is how every
        # prescan came to be filed describing itself wrongly.
        self.last_scan_meta = dict(meta)
        return image, meta

    def _read_pass(
        self, channels: int, keep_raw: bool, resolution: int,
        idle_timeout: float | None = None,
    ) -> tuple[np.ndarray, ScanParameters, bytes]:
        """START SCAN, read every line of the pass, and settle it.

        Returns the decoded pixels, the pass's parameters and its CCD mask. A
        pass that fails before its last line is in leaves the device mid-scan,
        and marks it so (`suspect`): nothing may drive it again until it has
        been power-cycled.
        """
        self.start_scan()
        # Set by `read_planes` once every byte of the pass is in; an exception
        # before that leaves the device mid-scan, one after it does not.
        self._read_complete = False
        try:
            self.wait_ready()
            # Read per pass, not once: the mask marks which CCD pixels *this*
            # pass samples, which is what keeps the shading columns aligned at
            # reduced resolutions. Sized from the active calibration's own
            # width -- they only coincide with CCD_MASK_SIZE because every
            # calibration before this one ran at 3600 dpi.
            mask_size = (
                self._shading.pixels_per_line
                if self._shading is not None else CCD_MASK_SIZE
            )
            ccd_mask = self.get_ccd_mask(mask_size)
            # Kept for the caller: this pass's mask, not the calibration
            # pass's. They differ -- the mask says which CCD pixels *this*
            # resolution sampled -- so correcting a saved scan later needs
            # this one.
            self._ccd_mask = ccd_mask
            params = self.get_parameters()
            self._log(
                f"params width={params.width} lines={params.lines} "
                f"bpl={params.bytes_per_line}"
            )
            # Debug filing keeps every pass's own bytes, whatever the caller
            # asked for: a pass it files has to carry the bytes it came from,
            # and the spool is on disk, so the cost is one pass in memory.
            image = self.read_planes(
                params, channels, idle_timeout=idle_timeout,
                keep_raw=keep_raw or bool(getattr(self, "debug", False)))
        except BaseException as exc:
            # Deliberately no STOP SCAN. The vendor software never sends it,
            # and issuing it here reliably leaves the scanner unresponsive to
            # the next session, needing a power cycle. Settling the bridge is
            # enough to leave things usable.
            self._scanning = False
            if not self._read_complete:
                # A timeout, a refused read, a Ctrl-C: the pass was abandoned
                # with lines still to come. Nothing may drive the device now.
                self._mark_suspect(f"{type(exc).__name__} during a {resolution} "
                                   f"dpi pass: {exc}")
            raise
        else:
            self.finish_scan()
        return image, params, ccd_mask

    #: Consecutive frames whose moves did not move the film (`no_effect`)
    #: before holding stops for the rest of the roll. The same shape as
    #: `max_failures`: a fault that repeats is a fault with the setup -- and a
    #: transport that does not follow its commands is one, where a frame that
    #: could not be measured or did not quite get there is not. It used to
    #: count every outcome but `held`, so three frames that each *arrived* too
    #: far off for the old travel budget turned holding off and left the rest
    #: of the roll wherever it landed (2026-10-05-195753, 204523; 2026-10-03-
    #: 221354). Those misses are the frame's own now: scanned, recorded and
    #: marked. A wrong-way move still stops holding at once.
    HOLD_GIVE_UP_FRAMES = 3

    #: How long to let the transport settle after a sub-frame move before
    #: looking again. A class attribute so a stand-in can run this same loop
    #: without waiting out real seconds it is only pretending to need.
    HOLD_SETTLE_S = 0.4

    def _hold_to_approved(
        self,
        index: int,
        image: np.ndarray,
        prescan_resolution: int,
        approved: Any,
        keep_raw: bool = False,
        rejudge: Callable[[np.ndarray], tuple[bool, str]] | None = None,
        source: str = "operator",
        shading: bool = True,
        film: str = FILM_NEGATIVE,
        roll: str | None = None,
    ) -> dict[str, Any]:
        """Move the film until this frame sits where it was decided to go.

        Usually the reference is not a measurement -- it is the picture the
        operator looked at in the contact sheet and accepted -- and then this
        never decides where the frame *should* be; it only asks whether it is
        still where he left it, and closes the gap if not. `_aim_frame` passes
        a target the ensemble measured instead, which is the one case where the
        reference did come from a detector; `source` says which, so that a log
        line never claims the operator asked for something he did not.

        ``rejudge`` is looked at after each verification pass and may only
        **stop**. It never re-aims, because `target` staying a constant of the
        frame is exactly what makes `hold_plan`'s no-limit-cycle argument hold:
        a loop that re-aims on its own noise can chase itself.

        It iterates, because a backward offset spends its first command on
        backlash: the transport advances
        forward between frames, so it enters each one loaded forward, and a
        move the other way loses two to three commands before anything happens.
        One shot would report that as a failure. Two converge.

        It moves on whatever residual it can measure -- however far the frame
        arrived from, which sub-frame moves carried over from the walk and
        from earlier frames decide -- reverses at most once, and caps at
        :data:`~rps7200.framing.MAX_HOLD_MOVES` moves (`hold_plan` has the
        rules). Whatever happens, the frame is scanned: the outcome is
        recorded, not enforced.

        A Stop does not cut it short. The button says "stop after this frame",
        and a hold cut off part way scanned the frame wherever the film had
        got to (2026-10-04-020611 frame 2, 4 units out): placing it costs at
        most three prescans, and then the frame is scanned where he put it.

        The target is never negated. It is a distance in the *picture*,
        measured against the reference by `measure_shift`, so the loop is
        closed where the operator looked and the transport's physical sense
        does not enter it. It used to take the window's "reverse the direction"
        tick, which is for hand moves, and negate the target with it: on a
        transport that goes the way the code assumes, every frame of the roll
        was driven to the mirror of where he put it and reported `held`, and on
        one that did not, the first move tripped `wrong_way`. An inverted
        transport is what the direction check below exists to catch.
        """
        target = approved.offset_units
        out: dict[str, Any] = {
            "target_units": round(target, 3), "outcome": "held", "moves": 0,
            "spent_units": 0.0,
            "history": [], "prescan": None, "roll_abort": None,
            "source": source, "clamped": False,
            # Where the first look found the frame against its reference, in
            # units, before anything moved it. What carried over from earlier
            # moves shows here and nowhere else, and a replay of a roll needs
            # it to tell a walk's carry from an advance that landed off.
            "arrived_units": None,
            # Whether one of its moves went back the way the one before came.
            "reversed": False,
            # Every SLIDE this hold sent, in units of `param`
            # (`move_record`): `history` holds only what was measured, and
            # the moves were a log line.
            "moves_sent": [],
            # What every measurement in `history` was taken against. An
            # operator's reference is a walk's prescan, filed as its own
            # entry; named nowhere, the confidences could not be recomputed.
            "reference_entry": (str(entry) if (entry := getattr(
                approved, "reference_entry", None)) else None),
            "reference_shape": (list(shape) if (shape := getattr(
                approved.reference, "shape", None)) is not None else None),
        }
        # Only this hold's own: one a window Move left behind as it failed is
        # no move of this frame's.
        self._move_in_flight = None
        try:
            return self._hold_loop(index, image, prescan_resolution, approved,
                                   out, keep_raw=keep_raw, rejudge=rejudge,
                                   source=source, shading=shading, film=film,
                                   roll=roll)
        except BaseException as exc:
            # A verification pass that raised took with it the only record
            # of the moves already sent: the film has moved, and the frame's
            # marks said nothing about how. Carried on the exception for the
            # roll to put in the failed frame's marks.
            held = {k: v for k, v in out.items() if k != "prescan"}
            # And the move that raised as it was sent, which counts in
            # neither `moves` nor `spent_units`: those grow once `nudge_units` has
            # returned. In units, as every move here is (`move_record`).
            flying, self._move_in_flight = self._move_in_flight, None
            if flying is not None:
                held["move_in_flight"] = flying
            setattr(exc, "hold", held)
            raise

    def _hold_loop(
        self, index: int, image: np.ndarray, prescan_resolution: int,
        approved: Any, out: dict[str, Any], *, keep_raw: bool,
        rejudge: Callable[[np.ndarray], tuple[bool, str]] | None,
        source: str, shading: bool, film: str, roll: str | None = None,
    ) -> dict[str, Any]:
        """`_hold_to_approved`'s loop, filling ``out`` as it goes."""
        target = approved.offset_units
        measured, detail = measure_shift(approved.reference, image)
        out["history"].append(detail)
        if measured is not None:
            out["arrived_units"] = round(measured, 2)
        # Every look and every move of this frame, in order: `hold_plan`
        # decides from the whole record rather than from counters kept here.
        looks: list[float | None] = [measured]
        moves: list[float] = []
        spent = 0.0

        while True:
            want, outcome = hold_plan(target_units=target, looks=looks, moves=moves)
            out["outcome"] = outcome
            if want is None:
                break

            before = measured
            asked = self.nudge_units(want)
            out["moves_sent"].append(self.move_record(asked))
            out["clamped"] = out["clamped"] or bool(asked.get("clamped"))
            # Signed already: `nudge_units` hands back `asked_units` negative
            # for a backward move. It used to be multiplied by the direction
            # again, which made every backward move positive -- harmless
            # while only its size was used, and a reversal nobody could see
            # once the sign decides `hold_plan`.
            delivered = asked["asked_units"]
            if moves and (delivered > 0) != (moves[-1] > 0):
                out["reversed"] = True
            moves.append(delivered)
            spent += abs(delivered)
            out["moves"] += 1
            out["spent_units"] = round(spent, 3)

            time.sleep(self.HOLD_SETTLE_S)
            # What this pass is and which frame it served, and the roll's
            # film. This pass replaces the frame's prescan, and a walk files
            # it as that prescan's entry: without the film every frame a hold
            # or an aim moved was recorded as a colour negative, and filed by
            # debug filing alone it said "negative" and nothing else.
            self._pass_role = {"kind": "verification prescan", "for": source,
                               "roll": roll, "roll_index": index,
                               "move": out["moves"]}
            image, _ = self.prescan(resolution=prescan_resolution,
                                    keep_raw=keep_raw, shading=shading,
                                    film=film)
            out["prescan"] = image
            measured, detail = measure_shift(approved.reference, image)
            out["history"].append(detail)
            looks.append(measured)

            if out["moves"] == 1 and measured is not None and before is not None:
                # The one free check on direction. If the film went the other
                # way, the transport's sense is not what this roll assumed and
                # every frame after this would be driven wrong -- so this stops
                # the roll correcting, not just this frame. It is a measurement
                # of direction, not a second opinion about his number.
                went = measured - before
                if abs(went) > HOLD_TOLERANCE_UNITS and (went > 0) != (want > 0):
                    out["outcome"] = "wrong_way"
                    out["roll_abort"] = (
                        f"frame {index + 1}: asked for {say(want)} and "
                        f"the film went {say(went)}. The direction is "
                        "inverted, so "
                        "every frame would be driven the wrong way -- holding "
                        "is off for the rest of this roll."
                    )
                    self._log(out["roll_abort"])
                    break

            if rejudge is not None:
                keep, why = rejudge(image)
                # What the look read, beside the measurement of the pass it
                # judged: one that abandoned a hold left only its words.
                seen = getattr(rejudge, "last", None)
                if seen is not None:
                    out["history"][-1]["second_look"] = seen
                if not keep:
                    # Not a disagreement about the distance -- the loop does
                    # not take a second opinion on that. This is the frame no
                    # longer looking like the one that was judged at all.
                    out["outcome"] = "abandoned"
                    out["abandoned"] = why
                    self._log(f"frame {index + 1}: {why}")
                    break

        final = measured
        out["final_units"] = None if final is None else round(final, 3)
        out["residual_units"] = (None if final is None
                                 else round(target - final, 3))
        out["confidence"] = out["history"][-1].get("confidence")
        out["dy"] = out["history"][-1].get("dy")
        # Which way up the prescans read. It matters downstream and nothing
        # else can tell: `reversal_against` compares a scan against its own
        # prescan and cannot say which of the two reversed, so it blames the
        # scan. Here there is a third picture -- the approved reference -- and
        # it settles the question for free.
        out["row_reversed"] = any(h.get("row_reversed")
                                  for h in out["history"])
        self._log(
            f"frame {index + 1}: {source} {say(target)} -> "
            f"{out['outcome']}"
            + (f", now {say(final)} after {out['moves']} move(s)"
               if final is not None else ", not verified")
        )
        return out

    def _aim_frame(
        self, index: int, image: np.ndarray, prescan_resolution: int,
        walk: Any, *, dry_run: bool = False, keep_raw: bool = False,
        shading: bool = True, film: str = FILM_NEGATIVE,
        roll: str | None = None,
    ) -> dict[str, Any]:
        """Judge where this frame sits, put it there, and check the work.

        Replaces `_correct_registration`, now deleted, which was one shot on
        one detector: `registration_error` (retired with the 36 mm model, and
        kept in `tools/roll_registration_history.py`) -> `gap_edges`, which
        anchors its runs at column 0 and so answers "0.0, registered" for any frame
        whose gap has a sliver of the neighbour beside it. Four of nine such
        calls on a real sixteen-frame walk were provably false, and a positive
        assertion of correctness is worse than an abstention because nothing
        downstream can tell them apart.

        The judgment is made **once**, from the pass the caller already took,
        and then delivered by the same loop that holds a frame to an operator's
        position -- which already iterates through backlash, reverses at most
        once inside a frame, watches the direction on its first move and caps
        at `MAX_HOLD_MOVES`. What is new here is only the number and where it
        came from. The roll's own limit (`StripWalk.affordable`), on how far
        the aims have moved the strip net and signed, still bounds what an aim
        may ask for: that is a judgment about the detector, which a hold to an
        operator's picture does not need.
        """
        decision, detail = walk.judge(index, image)
        out: dict[str, Any] = {
            "decision_units": None if decision is None else round(decision, 3),
            "ensemble": detail, "moved": False, "prescan": None,
            "outcome": "abstained", "roll_abort": None,
        }
        # A reading placed in doubt -- the film may not be what it was set
        # to -- is said in the aim's own record whatever was decided, beside
        # the reader's note: a walk that aims refuses it (`WalkReader.judge`),
        # and the frame's marks are where anyone looks for why.
        if isinstance(detail, dict) and detail.get("doubt"):
            out["doubt"] = str(detail["doubt"])

        if decision is None:
            out["reason"] = detail.get("reason", "")
            self._log(f"frame {index + 1}: left as it came -- {out['reason']}")
            return out

        # The edge reader's note says `source`, not the legacy ensemble's
        # `agreed` and `chose`, and these lines read "by " and "from ?".
        agreed = ("+".join(detail.get("agreed", []))
                  or str(detail.get("source") or "the detector"))
        if abs(decision) < HOLD_TOLERANCE_UNITS:
            # Inside the smallest move the hardware can make, so there is
            # nothing to ask for. Not "close enough" -- unaskable.
            out["outcome"] = "in_place"
            self._log(f"frame {index + 1}: {say(decision)} by {agreed}, "
                      f"inside the "
                      f"{say(HOLD_TOLERANCE_UNITS, signed=False)} the "
                      "transport can move")
            return out

        if not walk.affordable(decision):
            walk.record(index, None, 0.0)
            walk.stop(
                f"frame {index + 1} wants {say(decision)} on top of the "
                f"{say(walk.net_units)} this strip's aims have already "
                "moved it")
            out["outcome"] = "budget"
            out["reason"] = walk.off_reason
            self._log(f"frame {index + 1}: {walk.off_reason}")
            return out

        if dry_run:
            param = self.param_for_units(decision)
            out["would_send"] = {
                "action": 0x00 if decision >= 0 else 0x01, "param": param,
                "asked_units": round(
                    units_for_param(param) * (1 if decision >= 0 else -1), 3),
            }
            out["outcome"] = "dry_run"
            self._log(
                f"frame {index + 1}: {say(decision)} by {agreed}; "
                f"would send "
                f"{out['would_send']['action']:#04x} {param:#04x} 00 04 "
                f"({say(out['would_send']['asked_units'])}) -- dry run")
            return out

        self._log(f"frame {index + 1}: {say(decision)} by {agreed} "
                  f"(from {detail.get('chose') or detail.get('reason', '?')})")
        try:
            fix = self._hold_to_approved(
                index, image, prescan_resolution,
                _Aim(offset_units=decision, reference=image),
                keep_raw=keep_raw, source="ensemble",
                rejudge=self._rejudge_for(index, walk, decision),
                shading=shading, film=film, roll=roll,
            )
        except BaseException as exc:
            # The decision with the moves it had sent (`_hold_to_approved`),
            # for the failed frame's marks, as a finished aim leaves them.
            setattr(exc, "aim", dict(out, **(getattr(exc, "hold", None) or {}),
                                     moved=bool((getattr(exc, "hold", None)
                                                 or {}).get("moves"))))
            # And counted against the walk, as a finished aim's are: the film
            # has moved by them, and `affordable` let the next frame's aim
            # spend the strip's budget again. Not verified, so the frame's
            # arrival is dropped from the history the prior builds on, and
            # the moves count as sent, signed, the one in flight with them.
            # Never in the way of the failure itself, which is what is raised.
            try:
                held = getattr(exc, "hold", None) or {}
                flying = held.get("move_in_flight")
                sent = _signed_sent(held.get("moves_sent") or (), flying)
                if held.get("moves") or flying:
                    walk.record(index, None, sent, verified=False)
            except Exception:                            # noqa: BLE001
                pass
            raise
        out.update({k: v for k, v in fix.items() if k != "prescan"})
        out["prescan"] = fix.get("prescan")
        out["moved"] = fix["moves"] > 0

        # Where the frame was actually left, and whether anybody can say so. An
        # unverified move is the dangerous one: the film has moved and nothing
        # knows how far, so the arrival this frame contributed is now a stale
        # number. `record` drops it rather than let the prior build on it.
        # How far it moved the strip: measured where the hold verified it --
        # `final_units` is where the last look found the frame against the
        # picture it arrived as -- and the signed sum sent otherwise.
        verified = fix.get("final_units") is not None
        walk.record(index, fix.get("residual_units"),
                    (float(fix["final_units"]) if verified
                     else _signed_sent(fix.get("moves_sent") or (), None)),
                    verified=verified)
        if fix["outcome"] == "held":
            walk.landed()
        else:
            walk.missed(fix["outcome"])
        if fix.get("roll_abort"):
            walk.stop(fix["roll_abort"])
        return out

    def _rejudge_for(self, index: int, walk: Any, target_units: float):
        """The second look, which may stop this frame and nothing else.

        The operator asked for a judgment call after each pass, and this is it
        -- but deliberately only in the direction that can refuse. Letting it
        re-aim would put the detector's own noise inside the feedback loop, and
        a constant target is what makes `hold_plan` provably unable to chatter.

        So it fires on the gross case only: the frame is no longer anywhere
        this decision predicted. Reasons that happens are real -- the film
        slipping, a band that was picture all along -- and none of them are
        improved by nudging further.

        What it read is kept, and filed in the hold's history as that pass's
        ``second_look`` (`_SecondLook`): reading it sends nothing.
        """
        return _SecondLook(index, walk, target_units)

    # The calibrated law for SLIDE actions 0x00 / 0x01: one command travels
    # `param + COMMAND_UNITS` (1.84) units -- `protocol.units_for_param`,
    # docs/protocol.md section 5. The fit of ten points with a 0.18-unit
    # residual that stood here was the first one, whose 1.57-unit ramp is
    # ruled out. It was held here as `STEP_MM` and `OVERHEAD_MM` until
    # 2026-10-13, in millimetres; it is the protocol's now, in units.

    #: The largest `param` a single correction may use, and therefore the
    #: largest correction there is: past it, `plan_nudges` chains commands and
    #: pays the ramp and the scatter again for each.
    #:
    #: It was 8, on the reasoning that "the aperture allows 4.6 units of
    #: registration error, so anything beyond about ten means the
    #: measurement is wrong rather than the film being far out". That premise
    #: is gone. `MAX_REGISTRATION_UNITS` -- retired with the 36 mm model on
    #: 2026-10-13 -- was how precisely a frame can be
    #: *placed* in the aperture, never how badly the transport can *leave*
    #: one: the walk of 2026-09-22 proposed corrections out to 13.78 units and
    #: every one of them placed its frame, and walk A sat 13 to 21 units out.
    #: The old cap turned those into three chained commands each.
    #:
    #: 87 rather than higher because it is the largest move two prescans can
    #: still confirm. Measured the same day, `verify_protocol.py` stage 15:
    #: param 87 moved 109 px at confidence 129, param 160 moved 196 px at
    #: confidence **27** against a floor of 55 -- it goes somewhere and cannot
    #: say where, and a correction that cannot be checked is worse than a
    #: smaller one that can. 87 is also the largest the vendor itself sends.
    MAX_CORRECTION_PARAM = 87

    @staticmethod
    def param_for_units(units: float) -> int:
        """The `param` byte that moves the film this far, in units. See
        :meth:`nudge_units`.

        Static so the move planner in :mod:`rps7200.session` can ask the same
        question without a device: the snapping has to have one home, or the
        planner and the mover drift apart and a plan stops predicting what the
        hardware does.

        **Written as the millimetre expression it replaced**, through
        `MM_PER_UNIT` and the ramp in millimetres, so that every distance
        becomes the param it always became. The plain ``round(units - 1.84)``
        is the same law and rounds differently: on a 0.01-unit grid from 0 to
        100 it moves nineteen typed values by one param -- 3.34 units went as
        param 2 and would go as 1, 23.34 as 21 and would go as 22 -- because a
        value that sits on a half in units does not in millimetres, and the
        floats fall either side. A test holds this to the old expression on
        that grid and on a 0.0001 mm one.
        """
        return DirectScanner.param_for_travel(abs(float(units)) * MM_PER_UNIT)

    @staticmethod
    def param_for_travel(travel: float) -> int:
        """`param_for_units` for a distance already on the scale it rounds
        in: units times `MM_PER_UNIT`, the millimetre figure the mover
        computed with until 2026-10-13. Never shown to anyone and never
        stored; it exists so `session.plan_nudges`, which counts a chain of
        commands on that scale to send exactly what it always sent, rounds
        each one here rather than in a copy."""
        n = round((abs(travel) - MM_PER_COMMAND) / MM_PER_UNIT)
        return max(1, min(DirectScanner.MAX_CORRECTION_PARAM, n))

    def nudge_units(self, units: float) -> dict[str, Any]:
        """Move the film a sub-frame distance, without touching the frame count.

        In units on the hold's scale, signed; positive toward +x. It was
        `nudge(millimetres)` until 2026-10-13, and took a number by position:
        renamed rather than changed in place, so a caller left passing
        millimetres fails where it stands instead of moving the film a tenth
        as far.

        `SLIDE 00 <param> 00 04` forward, `01 <param> 00 04` back. Calibrated in
        docs/protocol.md section 11; `value` has no measurable effect and is left
        at the 0x04 the vendor pairs with small params.

        **Backlash matters.** After a change of direction about 3.9 units go
        into the gears (`protocol.BACKLASH_UNITS`): param 1 delivered 0.4 and
        then 1.8 units where it settles at 3.0, so the first small moves land
        short. The caller is expected to re-measure rather than assume.
        """
        param = self.param_for_units(units)
        forward = units >= 0
        asked = units_for_param(param)
        # `param_for_units` clamps at MAX_CORRECTION_PARAM, and its own comment
        # calls that a refusal -- but it returns a smaller move instead, which
        # looks exactly like success. An iterating caller absorbs the shortfall
        # on its next pass; one that does not deserves to be told.
        #
        # Only at the cap. Below it `param_for_units` rounds to the nearest
        # step, and a request that rounds down is snapped, not clamped: it
        # was logged "the largest single command is 4.8 units" for a 5.2-unit
        # error sent as param 3, and recorded as clamped, eighty params
        # short of the real largest.
        short = abs(units) - asked
        clamped = param >= self.MAX_CORRECTION_PARAM and short > 1e-9
        self._log(
            f"nudge {'+' if forward else '-'}"
            f"{say(asked, signed=False)} (param {param}) for a "
            f"{say(units)} error"
            + (f" -- the largest single command is "
               f"{say(asked, signed=False)}, so "
               f"{say(short, signed=False)} remains" if clamped else "")
        )
        answer = {"param": param, "forward": forward,
                  "asked_units": round(asked if forward else -asked, 3),
                  "requested_units": round(float(units), 3),
                  "clamped": clamped,
                  "short_units": round(short, 3) if clamped else 0.0}
        # Named before it is sent and forgotten once it returns, so a SLIDE
        # that raises -- the likeliest place a hold or an aim fails -- is
        # still on record: `_hold_to_approved` puts it in the failed frame's
        # marks, and `_aim_frame` counts its travel against the walk's.
        self._move_in_flight = self.move_record(answer)
        self.slide(0x00 if forward else 0x01, param=param, value=0x04)
        self._move_in_flight = None
        # Kept for the next pass's record. The window's Move button, a hold
        # and an aim all come through here, and none of them left the SLIDE
        # bytes anywhere a library entry could show: which command placed a
        # frame was a log line.
        if self._moves_since_pass is None:
            self._moves_since_pass = []
        self._moves_since_pass.append(self.move_record(answer))
        return answer

    @staticmethod
    def move_record(answer: dict[str, Any]) -> dict[str, Any]:
        """One `nudge_units` as a record: the bytes it sent and what they
        were for, in units of `param`."""
        return {
            "action": 0x00 if answer["forward"] else 0x01,
            "param": int(answer["param"]),
            "asked_units": round(answer["asked_units"], 2),
            "requested_units": round(answer["requested_units"], 2),
            "clamped": bool(answer["clamped"]),
            "short_units": round(answer["short_units"], 2),
        }

    def _take_moves(self, role: dict[str, Any] | None = None
                    ) -> tuple[list[dict[str, Any]] | None,
                               list[dict[str, Any]] | None]:
        """``(moves_before, moves_left_behind)`` for the pass being taken.

        The moves since the last pass, handed to this one and forgotten; and
        the groups a whole-frame move left behind (`_moves_left_behind`),
        handed over only to a pass every caller files -- a prescan or a
        scan, never a metering probe (``role``'s ``kind``), which only
        debug filing keeps. The one path the driver's passes and the demo's
        take, so the stand-in records what the scanner does.
        """
        moves, self._moves_since_pass = self._moves_since_pass, None
        left = None
        if (role or {}).get("kind") != "metering probe":
            left, self._moves_left = self._moves_left, None
        return moves or None, left or None

    @staticmethod
    def _stop_before_pass(should_stop: Callable[[], bool] | None,
                          metered: bool) -> None:
        """Raise `StoppedBeforePass` if a stop has been asked for.

        Asked between metering and a pass's first command, where stopping
        abandons nothing. Here rather than in `scan` so the demo's `scan`
        stops where this one does, with the same words.
        """
        if should_stop is not None and should_stop():
            raise StoppedBeforePass(
                "stopped before the pass" + (", after metering"
                                             if metered else ""))

    #: What a whole-frame move says it did, in the log and as the ``then``
    #: of a group of `moves_left_behind`: the stand-in takes these, so the
    #: record the demo files is the one the scanner files. It wrote
    #: "advance" and "wind back" of its own.
    ADVANCED = "advanced"
    WENT_BACK = "went back"

    def _moves_left_behind(self, then: str = ADVANCED,
                           from_position: int | None = None) -> None:
        """Put aside the sub-frame moves no pass saw, before a whole-frame move.

        They placed the frame being left, not the one the film is going to:
        filed as ``moves_before``, a Move on frame 3 and then Next filed frame
        4's pass with frame 3's nudges as how it got there -- and so did the
        next frame's prescan after a hold whose verification pass raised. So
        they are kept under their own name, never as how this frame got here:
        a group ``{"moves", "then", "from_position"}`` -- the whole-frame move
        that followed, and the counter it left -- appended to a list the next
        prescan or scan files as ``moves_left_behind`` (`_take_moves`). They
        are still on the strip: nothing undoes a sub-frame move. Dropped,
        they were a log line only (P09-e).
        """
        moves, self._moves_since_pass = self._moves_since_pass, None
        if moves:
            if self._moves_left is None:
                self._moves_left = []
            self._moves_left.append({"moves": moves, "then": then,
                                     "from_position": from_position})
            self._log(f"{len(moves)} sub-frame move(s) seen by no pass, "
                      f"left behind with the frame; the next pass files them "
                      "under their own name")

    # -- rolls -------------------------------------------------------------

    #: The highest transport position taken at its word. READ_STATE byte 2
    #: counts whole frames from where the strip went in, and a 36-exposure roll
    #: is about 38 of them -- the longest this driver is written for. The one
    #: reading ever seen past that was a stale 72, left over with no strip in
    #: and reset to 0 when one went in (`docs/protocol.md` section 9). A number
    #: no strip can have is not a place to count frames from, so above this the
    #: position is unknown.
    #:
    #: Here rather than in :mod:`rps7200.session`, which re-exports it, because
    #: both roll loops -- this one and the demo's -- decide with it, and a
    #: decision the stand-in needs is taken from this class, never retyped.
    LAST_PLAUSIBLE_POSITION = 39

    @staticmethod
    def plausible_position(position: int | None) -> bool:
        """Whether a counter reading is a place on a strip at all."""
        return (position is not None
                and 0 <= position <= DirectScanner.LAST_PLAUSIBLE_POSITION)

    @staticmethod
    def roll_ends(
        first_index: int,
        skip: int,
        frames: int | None,
        only: Sequence[int] | frozenset[int] | None,
    ) -> Callable[[int], bool]:
        """When a roll is over, as a test on the index it has reached.

        Over at ``frames`` places on from where it started (``skip`` of them
        advanced past first), or once it is past the last frame in ``only`` --
        there is nothing left to do there, so it ends rather than advancing
        through the rest of the strip looking for pictures the operator has
        already said no to. Neither given: never, and the roll runs until the
        strip does.

        Static, and asked by :meth:`scan_roll` and the demo's roll alike, for
        the reason :meth:`param_for_units` is. The demo carried its own copy of
        this and it drifted three ways in one day -- a six-frame default,
        ignoring the end of ``only``, walking past its own strip -- each of
        which made the demo report something the scanner would not do.
        """
        end = None if frames is None else first_index + skip + frames
        last_wanted = max(only) if only else None

        def finished(index: int) -> bool:
            if end is not None and index >= end:
                return True
            return last_wanted is not None and index > last_wanted

        return finished

    @staticmethod
    def place_on_strip(
        index: int,
        position: int | None,
        wanted: frozenset[int] | None = None,
        finished: Callable[[int], bool] | None = None,
    ) -> tuple[int | None, str | None]:
        """The index a frame is filed under, and what to log if it moved.

        A roll counts one place per advance, and that count is what every file
        and record is named by -- which is right only while the film moves one
        place per advance. An advance that took two, or a key pressed on the
        scanner mid-roll, left the count naming a picture it was not: the
        counter said so, the log said so, and the frame was filed under the
        other picture's number anyway, where a sheet's tick or an approved
        position then reached the wrong photograph.

        So the counter's word is taken whenever it has one that a strip can
        have: the index becomes ``position``, and the count carries on from
        there. Returns ``(index, None)`` when there is nothing to say.

        ``wanted`` is the roll's chosen indexes, so a jump that passed one of
        them says which -- that frame was not scanned, and nothing else would
        say so. A reading no strip can have is logged and the count kept.

        ``(None, why)`` says the roll ends here, and it ends on either side of
        the count. Past its end, by the roll's own ``finished``
        (:meth:`roll_ends`), where the frame is not in the roll at all. And
        **behind its count**, naming the frames the film went back over:
        followed backwards, the count went over them again -- re-scanning
        places this roll had already taken, filing them under numbers it had
        already used, overwriting their prescans, and yielding more than
        ``frames`` pictures, because where a roll ends is fixed from where it
        started. Neither has been seen on this transport, and the second
        takes a counter going back mid-roll or a caller that did not seek: the
        seek puts the film on ``first_index`` before a roll begins.

        Static and asked by both roll loops, for the reason :meth:`roll_ends`
        is: a decision the demo needs is taken from here, never retyped.
        """
        if position is None or position == index:
            return index, None
        if not DirectScanner.plausible_position(position):
            return index, (f"frame {index + 1}: the transport's counter reads "
                           f"{position}, which no strip has, so the frame "
                           "keeps the number the roll counted")
        said = (f"frame {index + 1}: the transport says the film is on frame "
                f"{position + 1}")

        def listed(numbers: list[int]) -> str:
            return (("frame " if len(numbers) == 1 else "frames ")
                    + ", ".join(str(n) for n in numbers))

        if position < index:
            return None, (f"{said}, behind the roll -- it went back over "
                          f"{listed(list(range(position + 1, index + 1)))}, "
                          "so the roll ends here rather than take them again")
        passed = [n + 1 for n in range(index, position)
                  if wanted is None or n in wanted]
        unscanned = (f" -- the film went past {listed(passed)} without it "
                     "being scanned") if passed else ""
        if finished is not None and finished(position):
            return None, (f"{said}, past the end of this roll, so it ends "
                          f"here{unscanned}")
        return position, (f"{said}, so it is filed as frame {position + 1}"
                          f"{unscanned}")

    def scan_roll(
        self,
        frames: int | None = None,
        resolution: int = 1800,
        infrared: bool = True,
        film: str = FILM_NEGATIVE,
        meter: str = METER_EACH,
        exposure_target: float = EXPOSURE_TARGET,
        prescan_resolution: int = 300,
        blank_contrast: float = BLANK_CONTRAST,
        drift_warning: int = 240,
        skip: int = 0,
        only: tuple[int, ...] | None = None,
        keep_raw: bool = True,
        max_failures: int = 3,
        should_stop: Callable[[], bool] | None = None,
        scan_frame: tuple[int, int, int, int] | None = None,
        dry_run: bool = False,
        correct: bool = False,
        correct_dry_run: bool = False,
        approved: dict[int, Any] | None = None,
        fast_infrared: bool = True,
        first_index: int = 0,
        edge_reader: Callable[[str], Any] | None = None,
        shading: bool = True,
        roll: str | None = None,
        colour_pass: bool = False,
        aimed_units: float = 0.0,
        take_blank: Iterable[int] = (),
        exposure_scale: Sequence[float] | None = None,
        exposure_decision: dict[str, Any] | None = None,
        prescan_exposure: Sequence[float] | None = None,
        prescan_depth: int = DEPTH_8,
        prescan_metering: dict[str, Any] | None = None,
    ) -> Iterator[RollFrame]:
        """Walk a roll or strip, yielding one :class:`RollFrame` per picture.

        A generator, not a list. At 3600 dpi a frame is ~142 MB of pixels plus
        its raw bytes, so the caller has to write each one out and let it go;
        collecting a roll in memory is not possible. It also means the caller
        can stop mid-roll, and that a frame reaches disk the moment it exists
        rather than at the end of a three-hour run.

        The first picture is scanned **before** any advance -- the film is
        already positioned at it when the roll starts. ``skip`` advances that
        many times first.

        ``first_index`` is where the film is when the roll starts, as the
        transport counts it, and so the index the first frame is given. The
        caller puts the film there first -- `session.seek` does, from wherever
        it was -- so that a frame's index is its place on the strip and the
        same picture has the same number in every roll and walk. Counting from
        0 wherever the film happened to be is what numbered frame 11 as 1.
        ``only``, ``approved`` and ``frames`` all count from it, and where the
        counter disagrees with the count part-way, the counter wins: see
        :meth:`place_on_strip`.

        Every frame is scanned at the full transport window. Cropping is a
        host-side decision that can be revisited; a window detected wrongly
        during an unattended run cannot.

        ``drift_warning`` is how much narrower than a whole frame a picture may
        measure before the log says the film has drifted -- 240 scanner
        coordinates (1/7200 inch), 8.0 units, comfortably past detection
        jitter and well short of losing anything.

        Stops on whichever comes first: ``frames`` places on from where it
        started -- pictures, while the counter agrees with the count -- an
        advance that does not move the film, a counter that reads past the end
        of the roll or behind its count, two places in a row whose prescans
        hold no picture, or ``max_failures`` consecutive failures. A single
        failed frame does not end the roll -- it is yielded with ``error`` set
        and the roll goes on.

        **A blank place does not end it either** (Stefan's "blank-frame"
        decision, 2026-10-13): a prescan with no picture in it
        (:func:`frame_contrast` below ``blank_contrast``) is yielded as a
        `RollFrame` with ``blank`` set and its prescan, neither metered,
        held, aimed nor observed by the walk, and the roll advances. A missed
        shot or a fogged frame used to read as the end of the film; the
        lowest real frame stored read 0.0207 against the 0.02 line, and clear
        base past a strip's end 0.292, so contrast is no end marker -- the
        transport refusing to advance is. The roll ends on two blanks at
        adjacent places both prescanned, on a blank whose advance does not
        move, or where it was going to end anyway; each of those sets
        ``roll_strip_end``, the 1-based place of the first blank, for the
        caller to record where the strip ends.

        ``take_blank`` is the places, counted as ``only`` is, that an earlier
        walk or roll found blank and the operator chose again -- a tick on
        the sheet, ``--only`` -- knowing that: each is metered and scanned
        whatever its contrast, its marks saying ``blank_chosen`` (Stefan's
        "blank-resume" answer, adopted: settled unless chosen). A dense
        frame that only read blank -- one stored at 0.0207 against the 0.02
        line -- is the case. A place nobody knew was blank is still skipped.

        ``meter`` is one of:

        ``"each"``
            re-meter before every frame, which is what CyberView does -- its
            gain/offset writes differ frame to frame.
        ``"once"``
            meter on the first picture and hold those scales for the roll. The
            frames stay comparable to each other, which matters when the whole
            roll is inverted with one set of parameters, and it saves ~45 s a
            frame.
        ``"none"``
            scan at whatever the device holds.
        ``"fixed"``
            scan every frame at ``exposure_scale``, which the caller decided
            -- the contact sheet's one exposure for the whole roll. No
            metering probe is sent, for the roll or for any frame; the
            scales, and blue's lowered gain where it was decided, are
            written as given. Refused, before anything moves, without it.

        ``exposure_scale`` is the R, G, B scales a ``"fixed"`` roll sends --
        what is *sent*, after the timer's ceilings and blue's floor, which
        is what `rps7200.contact.Exposure.scales` holds -- and is refused
        with any other meter. ``exposure_decision`` is the sheet's account of
        them -- ``rule``, ``overall``, ``channels``, ``blue_gain``,
        ``blue_gain_short``, ``limited`` -- filed with every frame as its
        ``metering`` (`fixed_exposure_record`). Where it holds no
        ``blue_gain``, blue's is derived from the scales as metering does
        (`metering_floor`); where it does, it is written as it stands.

        ``only`` is the frame indexes worth scanning, in the same numbering the
        yielded :class:`RollFrame` carries. Everything else is advanced past
        without being prescanned or scanned, so a frame nobody chose costs its
        ~7 s advance rather than 13 s surveyed or six minutes scanned, and the
        roll ends after the last chosen frame instead of walking out the strip.
        It is meant to follow a ``dry_run`` survey, which is where the numbers
        come from; ``None`` scans every frame, and an empty selection scans
        none. Metering, registration, failure counting and the manifest are
        untouched by it.

        ``aimed_units`` is how far, signed, the aims already sent moved this
        strip -- a sub-frame move stays on the strip -- which a roll that
        aims counts its own aims on from (`StripWalk.net_units`): its walk's
        and its own earlier runs', as `session.strip_aimed` reads them. That
        is only a frame's latest take, as roll.json keeps it, and no hold
        to an approved position, which has no budget. 0 for a strip nothing
        aimed.

        ``colour_pass`` takes an RGB pass straight after each frame's RGBI
        one where the film wants it (:meth:`wants_colour_pass` -- a slide),
        carried as `RollFrame.colour` with the RGBI pass's own record in
        `RollFrame.capture`. Off by default: a caller that files a frame from
        `capture_record()` after it is yielded would read the RGB pass's.

        ``prescan_exposure``, ``prescan_depth`` and ``prescan_metering`` are
        the contact sheet's look walk (`session.Look`): the roll's own
        prescan of each place -- and only that one; a hold's or an aim's
        stay at the device's own settings -- is taken at that exposure, in
        that depth, with that record (`prescan`). Handed to the prescan only
        where ``prescan_exposure`` is set, so every other walk and roll
        sends what it always did. A walk that is not told to correct or
        hold sends no sub-frame move, whatever the exposure.
        """
        # Why this roll ended before its strip did, where it gave up rather
        # than reached an end: read by the caller once the roll is over.
        self.roll_cut_short = None
        # Where blank places ended the roll, 1-based: the first of two in a
        # row, or a blank whose advance did not move. None otherwise.
        self.roll_strip_end = None
        if meter not in ROLL_METER_MODES:
            raise ValueError(
                f"unknown meter mode {meter!r}; expected one of "
                f"{ROLL_METER_MODES}"
            )
        # Through the class: the demo borrows this loop with itself as `self`.
        fixed_scales = DirectScanner.fixed_scales(meter, exposure_scale)
        # Up front, not on the first frame: a bad film type raises from inside
        # metering, and a roll would otherwise spend three failures discovering
        # a typo it could have refused in the first second.
        locks_white_balance(film)
        # Same reasoning, and it costs far more here: a roll calibrates for
        # three or four minutes before the first frame, so an infrared setting
        # the film is blind to would be discovered after the expensive part.
        if infrared and not supports_infrared(film):
            raise self.infrared_blind(film, roll=True)

        window = scan_frame or FULL_FRAME

        # The reference every frame is metered from. On this device READ
        # GAIN/OFFSET returns a fixed reference rather than a readback, so this
        # is the same value every frame anyway -- but reading it once and
        # writing it back explicitly is what makes that assumption checkable
        # instead of load-bearing and invisible.
        baseline = self.get_gain_offset()
        self._log(f"roll baseline exposure: {baseline.describe()}")

        scales: float | Sequence[float] = 1.0
        metered = False
        fixed_record: dict[str, Any] | None = None
        if fixed_scales is not None:
            # The exposure the roll was told to use, held against the timer
            # and with blue's gain worked out, here at the top: a scale the
            # timer would wrap is refused before the film moves, not on the
            # first frame's pass. Through the class, as `auto_exposure`'s
            # helpers are, for a stand-in that borrows this loop.
            scales, fixed_record = DirectScanner.fixed_exposure_record(
                fixed_scales, exposure_decision, film=film,
                infrared=infrared, base_exposure=baseline.exposure,
                base_gain=baseline.gain)
            self._log(f"roll exposure fixed at "
                      f"{[round(v, 3) for v in scales]} for every frame"
                      + (f", blue's gain {baseline.gain[2]} -> "
                         f"{fixed_record['blue_gain']}"
                         if fixed_record["blue_gain"] is not None else "")
                      + ": no metering")
        failures = 0
        #: Holding stays on until the transport says it should not: the
        #: direction came back inverted, or several frames running moved the
        #: film and it did not follow (`HOLD_GIVE_UP_FRAMES`). A frame that
        #: could not be measured or did not quite get there is that frame's
        #: miss, not the roll's. Scanning continues either way.
        holding = True
        # The only thing in a roll that remembers anything across frames. Built
        # once so the base level and the advance it learns carry forward; None
        # when nothing asked for aiming, so an ordinary roll is untouched.
        # ``edge_reader(film)`` makes a fresh reader for this roll (the
        # window passes `tools/frame_edges.walk_reader`); None, or a film it
        # does not read, leaves the strip-level detector in charge.
        walk = (StripWalk(reader=edge_reader(film) if edge_reader else None,
                          net_units=float(aimed_units))
                if (correct or correct_dry_run) else None)
        # Consecutive held frames whose moves did not move the film.
        stuck = 0
        index = first_index
        #: The places whose prescans held no picture: two adjacent ones end
        #: the roll. Only places actually prescanned, so with a sparse
        #: ``only`` a place passed unchosen breaks the run.
        blanks: set[int] = set()
        chosen_blank = frozenset(take_blank)

        wanted = frozenset(only) if only is not None else None
        if wanted is not None and not wanted:
            self._log("no frames were chosen, so there is nothing to scan")
            return
        finished = self.roll_ends(first_index, skip, frames, wanted)

        def keep_going() -> bool:
            """Advance to the next frame, unless stop was asked for first."""
            # Checked here, immediately before the film moves, because this is
            # the last instant at which stopping is free. A caller that only
            # checks after consuming a frame has already let this advance and
            # the prescan after it happen.
            if should_stop is not None and should_stop():
                self._log("stopping before the next advance, as asked")
                return False
            return self.advance() is not None

        for _ in range(skip):
            position = self.advance()
            if position is None:
                self._log("nothing to skip to: the transport did not move")
                return
            index += 1

        while not finished(index):
            # The frame has not begun here, so this is where stopping is
            # cheapest -- and it covers the advance, which takes 2-7 seconds
            # during which a stop would otherwise not be looked at again until
            # the frame after it had been prescanned. At 3600 dpi RGBI that is
            # six minutes and 250 MB spent after the operator said stop.
            if should_stop is not None and should_stop():
                self._log("stopping before the next frame, as asked")
                return

            # Where the film is, before anything is decided about this frame:
            # whether it was chosen, which approved position it is held to and
            # what it is filed as all follow from its place on the strip, and
            # the counter is what knows that. Read for a frame that is only
            # being passed as well, so a jump is caught where it happened
            # rather than at the next chosen frame.
            position = self.position()
            placed, moved = self.place_on_strip(index, position, wanted,
                                                finished)
            if moved is not None:
                self._log(moved)
            if placed is None:
                if position is not None and position < index:
                    # Behind its count: the roll stops short of the strip's
                    # end, which was never seen.
                    self.roll_cut_short = moved
                return                # past the end, or behind the count
            index = placed

            if wanted is not None and index not in wanted:
                # Surveyed and not chosen. The prescan that would decide this
                # has already been taken and looked at, so taking another one
                # here would only spend the operator's time re-asking.
                self._log(f"frame {index + 1}: not chosen, advancing past it")
                index += 1
                if finished(index) or not keep_going():
                    return
                continue

            started = time.monotonic()
            prescan_before = None
            prescan_image = None
            raw_prescan = None
            prescan_meta: dict[str, Any] = {}
            prescan_capture: dict[str, Any] | None = None
            #: The raw pixels, meta and record of the picture a hold or an
            #: aim replaced, beside `prescan_before`.
            before: dict[str, Any] = {}
            marks: dict[str, Any] = {}
            #: This place was yielded blank: what follows in the try is the
            #: roll's own advance, whose failure is not this place's.
            yielded_blank = False

            try:
                prescan_image, _ = self.prescan(
                    resolution=prescan_resolution, keep_raw=keep_raw,
                    shading=shading,
                    # The roll's film, so the prescan's entry says what was in
                    # the transport; it was recorded as "negative" whatever it was.
                    film=film,
                    # Only where a look walk asks for it: the other walks
                    # and rolls call it exactly as they did.
                    **({"exposure_scale": prescan_exposure,
                        "depth": prescan_depth,
                        "metering": (copy.deepcopy(prescan_metering)
                                     if prescan_metering is not None
                                     else None)}
                       if prescan_exposure is not None else {}),
                )
                raw_prescan = self.last_pixels_raw
                prescan_meta = dict(self.last_scan_meta or {})
                # Now, while the last pass is this one: see `prescan_capture`.
                prescan_capture = self.capture_record()
                contrast = frame_contrast(prescan_image)
                marks = dict(registration(prescan_image, window))
                marks["contrast"] = round(contrast, 4)
                self._log(
                    f"frame {index + 1}: contrast {contrast:.3f}, "
                    f"picture x{marks['x0']}..{marks['x1']}, "
                    f"offset {say(marks['offset_units'])}, "
                    f"short by {say(marks['shortfall_units'], signed=False)}"
                )

                if contrast < blank_contrast and index in chosen_blank:
                    marks["blank_chosen"] = True
                    self._log(
                        f"frame {index + 1}: nothing in the window "
                        f"(contrast {contrast:.3f} < {blank_contrast}), as "
                        "before; chosen again, so it is scanned")
                elif contrast < blank_contrast:
                    marks.update(blank=True)
                    self._log(
                        f"frame {index + 1}: nothing in the window "
                        f"(contrast {contrast:.3f} < {blank_contrast}); "
                        "skipped as blank, its prescan kept"
                    )
                    yield RollFrame(index, position, None, {}, prescan_image,
                                    marks, raw_prescan=raw_prescan,
                                    prescan_meta=prescan_meta, blank=True,
                                    **_prescans_kept(prescan_capture, before))
                    yielded_blank = True
                    failures = 0
                    if index - 1 in blanks:
                        self.roll_strip_end = index
                        self._log(f"two blank frames in a row ({index}, "
                                  f"{index + 1}): the end of the film")
                        return
                    blanks.add(index)
                    index += 1
                    if finished(index):
                        return
                    if should_stop is not None and should_stop():
                        self._log("stopping before the next advance, as asked")
                        return
                    if self.advance() is None:
                        self.roll_strip_end = index
                        self._log(f"frame {index} was blank and the advance "
                                  "after it did not move: the end of the film")
                        return
                    continue

                if walk is not None:
                    marks["base"] = walk.observe(index, prescan_image)

                # An approved position beats the automatic detector outright.
                # That is the whole point of it: the operator looked at this
                # frame and said where it goes, and a gap measurement that has
                # been wrong before must not overrule him. A frame he did not
                # adjust still gets the old behaviour, so a mixed roll is
                # coherent and a roll with no approvals is unchanged.
                held = approved.get(index) if approved else None
                if held is not None and holding:
                    fix = self._hold_to_approved(
                        index, prescan_image, prescan_resolution, held,
                        keep_raw=keep_raw,
                        # Without this every machine proposal logged as
                        # `operator` -- the one thing `source`'s own docstring
                        # says the field exists to prevent.
                        source=getattr(held, "source", None) or "operator",
                        shading=shading, film=film, roll=roll,
                    )
                    if fix.get("roll_abort"):
                        holding = False
                    # Only frames that moved say anything about the transport:
                    # one that sent nothing neither proves nor clears it.
                    if fix.get("moves"):
                        stuck = stuck + 1 if fix.get("outcome") == "no_effect" else 0
                        if holding and stuck >= self.HOLD_GIVE_UP_FRAMES:
                            holding = False
                            self._log(
                                f"{stuck} frames in a row were moved and the "
                                "film did not follow; holding is off for the "
                                "rest of this roll. Frames are still scanned."
                            )
                    marks["approved"] = {k: v for k, v in fix.items()
                                         if k != "prescan"}
                    if fix.get("prescan") is not None:
                        # The picture as it arrived, kept as the aim below
                        # keeps it: the hold moved the film away from it, and
                        # it is what the hold was judged from.
                        prescan_before = prescan_image
                        before = {"raw": raw_prescan, "meta": prescan_meta,
                                  "capture": prescan_capture}
                        prescan_image = fix["prescan"]
                        # The replacement prescan was the helper's last pass,
                        # so its raw pixels are the ones on hand now.
                        raw_prescan = self.last_pixels_raw
                        prescan_meta = dict(self.last_scan_meta or {})
                        prescan_capture = self.capture_record()
                        marks.update(
                            {k: v for k, v in registration(
                                prescan_image, window).items()}
                        )
                        marks["contrast"] = round(
                            frame_contrast(prescan_image), 4)
                elif held is not None:
                    marks["approved"] = {
                        "target_units": round(held.offset_units, 3),
                        "outcome": "off",
                        "reason": "holding was switched off earlier in this roll",
                    }
                elif correct or correct_dry_run:
                    fix = self._aim_frame(
                        index, prescan_image, prescan_resolution, walk,
                        dry_run=correct_dry_run, keep_raw=keep_raw,
                        shading=shading, film=film, roll=roll,
                    )
                    marks["correction"] = {k: v for k, v in fix.items()
                                           if k != "prescan"}
                    if fix.get("prescan") is not None:
                        # The picture as it arrived, kept because the pass that
                        # replaced it is otherwise the only one anybody sees --
                        # and a correction that moved the frame somewhere worse
                        # would look exactly like one that worked.
                        prescan_before = prescan_image
                        before = {"raw": raw_prescan, "meta": prescan_meta,
                                  "capture": prescan_capture}
                        prescan_image = fix.pop("prescan")
                        # The replacement prescan was the helper's last pass,
                        # so its raw pixels are the ones on hand now.
                        raw_prescan = self.last_pixels_raw
                        prescan_meta = dict(self.last_scan_meta or {})
                        prescan_capture = self.capture_record()
                        marks.update(
                            {k: v for k, v in registration(
                                prescan_image, window).items()}
                        )
                        marks["contrast"] = round(
                            frame_contrast(prescan_image), 4)

                if marks["shortfall"] > drift_warning:
                    # Reported, not corrected by this branch. Sub-frame movement
                    # exists and is calibrated -- see `correct` above and
                    # docs/protocol.md section 11 -- but a shortfall this large
                    # is picture hanging outside the aperture, which no amount
                    # of nudging brings back.
                    self._log(
                        f"frame {index + 1}: picture is "
                        f"{say(marks['shortfall_units'], signed=False)} "
                        "narrower than a whole frame -- the film has drifted and "
                        "part of it is outside the aperture"
                    )

                if dry_run:
                    yield RollFrame(index, position, None, {}, prescan_image,
                                    marks, raw_prescan=raw_prescan,
                                    prescan_meta=prescan_meta,
                                    prescan_before=prescan_before,
                                    **_prescans_kept(prescan_capture,
                                                     before))
                else:
                    if (meter in (METER_EACH, METER_ONCE)
                            and not (meter == METER_ONCE and metered)):
                        # `infrared` here says the scan that follows is RGBI;
                        # it does not make the probe infrared. auto_exposure
                        # always probes in RGB. What the flag buys is blue's
                        # headroom: blue comes back several times brighter in
                        # RGBI than in RGB at the same exposure -- measured
                        # 4.98-5.02 on colour negative and ~9.6 on black and
                        # white, which is why `BLUE_RGBI_HEADROOM` is per film --
                        # so a blue metered to fill the range on an RGB probe
                        # clips in the scan. Passing False here cost exactly
                        # that -- one roll metered blue to 10.07x, which on a
                        # 6506 base pins the 16-bit timer at its 65535 ceiling
                        # before the RGBI gain is applied.
                        self.set_gain_offset(baseline, infrared=infrared)
                        scales = self.auto_exposure(
                            target=exposure_target, infrared=infrared, film=film,
                            shading=shading,
                            # Which roll and frame the probes served: kept
                            # only by debug filing, a probe named neither.
                            role={"roll": roll, "roll_index": index},
                        )
                        metered = True

                    # Correct whether or not the device echoes back what was
                    # written. It does not: across 17 READ GAIN/OFFSET
                    # responses in the strip capture only bytes 66-68 -- the
                    # live R/G/B offsets -- ever change, and the exposure fields
                    # hold 9604/6506/6506/7745 however different the value just
                    # written. So the read is a fixed reference, `scaled()`
                    # always yields base x scale, and exposure cannot compound
                    # frame to frame. One write costs nothing and keeps the roll
                    # right if that ever stops being true.
                    self.set_gain_offset(baseline, infrared=infrared)
                    # What decided `scales`: this frame's metering or, metering
                    # once, the roll's first.
                    last = getattr(self, "last_metering", None)
                    decided_by = dict(last) if metered and last else None
                    if fixed_record is not None:
                        # The sheet's, the same for every frame and copied
                        # for each, so no filed record shares a list with
                        # another's. `last_metering` is neither read nor set.
                        decided_by = copy.deepcopy(fixed_record)
                    image, meta = self.scan(
                        resolution=resolution,
                        infrared=infrared,
                        frame=window,
                        exposure_scale=scales,
                        film=film,
                        keep_raw=keep_raw,
                        fast_infrared=fast_infrared,
                        shading=shading,
                        metering=decided_by,
                    )
                    meta["roll_index"] = index
                    meta["roll_position"] = position
                    meta["registration"] = marks
                    raw_image = self.last_pixels_raw
                    capture = colour = None
                    if colour_pass and self.wants_colour_pass(film, infrared):
                        # The RGBI pass's own record first: the RGB pass
                        # rebinds everything `capture_record` reads.
                        capture = self.capture_record()
                        colour = self.colour_pass(
                            meta, resolution=resolution, frame=window,
                            film=film, keep_raw=keep_raw, shading=shading)
                        colour.meta["roll_index"] = index
                        colour.meta["roll_position"] = position
                    yield RollFrame(index, position, image, meta, prescan_image,
                                    marks, raw_image=raw_image,
                                    raw_prescan=raw_prescan,
                                    prescan_meta=prescan_meta,
                                    prescan_before=prescan_before,
                                    capture=capture, colour=colour,
                                    **_prescans_kept(prescan_capture,
                                                     before))
                failures = 0
            # UsbError covers CheckCondition and NoDataYet. ValueError is in
            # here because a roll runs for hours unattended: one frame that
            # decodes to an unexpected shape should cost that frame, not the
            # thirty after it.
            except (UsbError, ScanReadError, CalibrationRequired,
                    ShadingUnavailable, TimeoutError, ValueError) as exc:
                if yielded_blank:
                    # The advance after a blank place raised. It is the
                    # roll's advance, as `keep_going`'s is, and leaves the
                    # roll as that one does: caught here, it was filed as a
                    # failure of the next place, carrying the blank's
                    # prescan, and the film was advanced a second time --
                    # the counter then read behind the count and the rest
                    # of the strip went unscanned.
                    raise
                failures += 1
                self._log(f"frame {index + 1} failed "
                          f"({failures}/{max_failures}): {exc}")
                # A hold or an aim that raised part way had already moved the
                # film: what it sent and measured comes with the exception
                # (`_hold_to_approved`), and belongs in this frame's marks as
                # it would have been had the frame finished.
                aimed, held_part = (getattr(exc, "aim", None),
                                    getattr(exc, "hold", None))
                if aimed is not None:
                    marks["correction"] = {k: v for k, v in aimed.items()
                                           if k != "prescan"}
                elif held_part is not None:
                    marks["approved"] = held_part
                # With the prescans it did take, and their records: a frame
                # that failed is the one whose prescan is the only account
                # of it, and it was dropped by every caller.
                yield RollFrame(
                    index, position, None, {}, prescan_image, marks,
                    error=str(exc), raw_prescan=raw_prescan,
                    prescan_meta=prescan_meta,
                    prescan_before=prescan_before,
                    **_prescans_kept(prescan_capture, before),
                )
                if self.suspect is not None:
                    # Not a frame that failed but a device that may still be
                    # mid-scan. Advancing and scanning the next frame into it
                    # is how one lost frame became a lost roll.
                    self._log("ending the roll: the scanner may still be mid-scan")
                    raise DeviceSuspect(self.suspect)
                if failures >= max_failures:
                    self._log(f"giving up after {failures} consecutive failures")
                    self.roll_cut_short = (f"gave up after {failures} "
                                           "consecutive failures")
                    return

            self._log(f"frame {index + 1} took "
                      f"{time.monotonic() - started:.0f}s")
            index += 1
            if finished(index):
                break
            if not keep_going():
                return
