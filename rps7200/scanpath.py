"""The scan-path correction: what a scan reads, over what its reference predicted.

**Why it exists.** The reference is measured by a calibration pass, and the
calibration reads at the far end of the carriage's travel. Every reference taken
since 2026-12-03 has read about 2% too little light at CCD elements ~190-320
there, and a scan -- which reads the same elements everywhere else -- found the
light the reference never promised: a full-height line on the left of every
picture, +2.4% in the negative, darker in the positive. Measured 2026-12-06 on
an empty transport, against one reference, at every resolution from 300 to 3600
dpi (+2.2% at 190-320, none elsewhere), constant down every row, and fading only
in the last 0.3 mm of a pass -- where the carriage nears the calibration. Not the
film (it is as strong with the film out), not the dark reference (it scales with
the light), not the resolution. The cause is a physical something at that end
of the transport; this corrects what it does, not it.

**What it is.** A multiplier per CCD element and per channel, measured once from
a pass through an empty transport and kept beside the reference. The picture
is divided by it (`ShadingReference.path`, applied in `apply_shading`). It is in
element space, so one measurement serves every resolution, and smooth: the
hill is ~130 elements wide, the pixel noise of a profile is not, so what is
kept is the profile at ~44 elements' resolution and nothing finer.

**What it is not.** It is not a flat taken from film. A clear-film flat was
tried and failed (ee79bf7, 5537b99): film adds its own shape (about -2.5% at
the left edge and a shallow bowl, 2026-12-06) that belongs to that film. An
empty transport has none, which is why this is measured there, and why it
corrects the scanner's disagreement with its own reference and nothing about
the film. It does not touch the infrared plane: an RGBI pass at the same
exposure would put blue at the rail, so the measurement is RGB, and the plane
keeps what it had.

**When it goes stale.** If the cause is later cleaned away, the next calibration
has no dip and the correction over-corrects by the same 2%. So it records when
it was measured, and the window offers to measure it again.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from .shading import ShadingReference, apply_shading, build_width_to_loc

#: Where it is kept: in the folder of the reference it belongs to, never inside
#: a library entry (the entry's own reference carries what corrected it).
SCAN_PATH_FILE = "scan_path.npz"

#: The profile is kept at this resolution, in CCD elements. The hill is ~130
#: wide at half height; a column's pixel noise is not part of it.
SMOOTH_ELEMENTS = 44

#: The pass's last rows are left out: the carriage there nears the calibration
#: position and already sees part of what the reference does (the hill fades
#: from +2.4% to +0.4% over the last 0.3 mm). 2% of a pass is far more. Both
#: ends are left out, because a pass read bottom-up arrives turned upright
#: (`rps7200/direction.py`) and its fading end is then the first rows, and
#: nothing in the pixels says which it was.
TAIL_FRACTION = 0.02

#: A pass through an empty transport at the device's own exposure reads about
#: what the reference measured; one through film reads a quarter of it or less.
#: Below this the film is still in.
MIN_LEVEL = 0.5

#: A plausible correction is within this of 1. The one measured was +2.8%.
#: Beyond it the pass was not a clear one -- a hair across the lens, a label
#: left in the carrier -- and keeping it would paint that into every scan.
MAX_DEPARTURE = 0.08

#: The visible channels are measured; infrared is not (see the module).
CHANNELS = (0, 1, 2)


class ScanPathRefused(ValueError):
    """A measurement that cannot be kept, said in words an operator can act on."""


@dataclass(frozen=True)
class ScanPath:
    """The correction and what it was measured from."""

    #: Channel -> a multiplier per CCD element, ``pixels_per_line`` long.
    factor: dict[int, np.ndarray]
    measured_utc: str
    resolution_dpi: int = 0
    #: The library entry of the pass it was measured from, where there was one.
    source: str = ""
    #: Per channel, the largest departure from 1, in percent, and where.
    peak_percent: dict[int, float] = field(default_factory=dict)
    peak_element: dict[int, int] = field(default_factory=dict)

    def said(self) -> str:
        """One line for the log: what was found."""
        parts = [f"{'RGB'[c]} {self.peak_percent[c]:+.1f}% at element "
                 f"{self.peak_element[c]}" for c in sorted(self.peak_percent)]
        return "scan-path correction: " + ", ".join(parts)


def path_beside(reference: str | Path) -> Path:
    """Where the correction belonging to the reference ``reference`` is kept."""
    return Path(reference).with_name(SCAN_PATH_FILE)


def _smooth(x: np.ndarray, window: int) -> np.ndarray:
    window = max(1, int(window)) | 1
    pad = window // 2
    return np.convolve(np.pad(x, pad, mode="reflect"),
                       np.ones(window) / window, mode="valid")


def measure(
    raw: np.ndarray,
    ccd_mask: bytes | np.ndarray,
    reference: ShadingReference,
    *,
    resolution_dpi: int = 0,
    source: str = "",
    measured_utc: str | None = None,
) -> ScanPath:
    """The correction a pass through an empty transport asks for.

    ``raw`` is the pass as the scanner sent it, ``(H, W, C)`` with the visible
    channels first, and ``ccd_mask`` that pass's own. ``reference`` is the one
    it is corrected with -- *without* any correction it already carries, which
    is set aside here: what is measured is the reference's own error, so a
    second measurement made with the first in force would find nothing and
    replace it with 1.

    Raises :class:`ScanPathRefused` where the pass is not one that can be used:
    too dark to be an empty transport, or too uneven to be a clear one.
    """
    plain = reference.without_path()
    if raw.ndim != 3 or raw.shape[2] < 3:
        raise ScanPathRefused("the pass has fewer than three colour channels")
    if raw.shape[0] < 50 or raw.shape[1] < 200:
        raise ScanPathRefused(
            f"a {raw.shape[1]} x {raw.shape[0]} pass is too small to measure "
            "from; 900 dpi is 1292 x 860")
    loc = build_width_to_loc(bytes(ccd_mask), raw.shape[1])
    if loc.size != raw.shape[1]:
        raise ScanPathRefused(
            f"the pass's mask maps {loc.size} of its {raw.shape[1]} columns "
            "onto the sensor")
    if any(c not in plain.ref for c in CHANNELS):
        raise ScanPathRefused("the reference does not carry all three colours")
    corrected, _ = apply_shading(raw, plain, bytes(ccd_mask))

    trim = max(1, int(raw.shape[0] * TAIL_FRACTION))
    rows = slice(trim, raw.shape[0] - trim)
    step = max(1, int(round(float(np.median(np.diff(loc))))))
    window = max(3, int(round(SMOOTH_ELEMENTS / step)) | 1)
    elements = np.arange(plain.pixels_per_line)
    lo, hi = loc.size // 5, loc.size - loc.size // 5

    factor: dict[int, np.ndarray] = {}
    peak_percent: dict[int, float] = {}
    peak_element: dict[int, int] = {}
    maxval = float(np.iinfo(corrected.dtype).max)
    for c in CHANNELS:
        profile = np.median(corrected[rows, :, c].astype(np.float64), axis=0)
        centre = float(np.median(profile[lo:hi]))
        # Against what the reference itself calls full light, in the scale of
        # this pass's depth: an empty transport reads about that, film a
        # fraction of it.
        level = centre / (plain.mean[c] * (maxval / 65535.0))
        if level < MIN_LEVEL:
            raise ScanPathRefused(
                f"{'RGB'[c]} reads {level * 100:.0f}% of what the reference "
                "measured: the transport does not look empty. Take the film "
                "out and take the pass again at the device's own exposure "
                "(exposure scale 1)")
        smooth = _smooth(profile / centre, window)
        f = np.interp(elements, loc, smooth)
        departure = float(np.abs(f - 1.0).max())
        if departure > MAX_DEPARTURE:
            raise ScanPathRefused(
                f"{'RGB'[c]} departs from flat by {departure * 100:.1f}% -- "
                "that is not a clear transport (something is in the light "
                "path), and would be painted into every scan")
        factor[c] = f
        k = int(np.argmax(np.abs(f - 1.0)))
        peak_element[c] = k
        peak_percent[c] = float(100.0 * (f[k] - 1.0))
    return ScanPath(
        factor=factor, resolution_dpi=int(resolution_dpi), source=source,
        measured_utc=measured_utc or time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                   time.gmtime()),
        peak_percent=peak_percent, peak_element=peak_element)


def attach(reference: ShadingReference, scan_path: ScanPath) -> ShadingReference:
    """``reference`` with ``scan_path`` as its correction.

    Refused where it was measured for a sensor of another width -- a
    correction in element space is only meaningful against the same elements.
    """
    for c, f in scan_path.factor.items():
        if f.size != reference.pixels_per_line:
            raise ScanPathRefused(
                f"the correction describes {f.size} sensor elements and this "
                f"reference {reference.pixels_per_line}")
    return reference.with_path(scan_path.factor)


def save(path: str | Path, scan_path: ScanPath) -> Path:
    """Write the correction beside its reference, whole or not at all."""
    from . import storage
    from .library import _discard, _replace, _sync

    path = Path(path)
    # Its own folder at most, as the cache is: a vanished drive is said, not
    # made again somewhere else.
    storage.make_root(path.parent)
    temp = path.with_name(f".{path.stem}.part.npz")
    arrays: dict[str, Any] = {
        "channels": np.array(sorted(scan_path.factor), dtype=np.int64),
        "measured_utc": np.array(scan_path.measured_utc),
        "resolution_dpi": np.int64(scan_path.resolution_dpi),
        "source": np.array(scan_path.source),
    }
    for c, f in scan_path.factor.items():
        arrays[f"factor{c}"] = np.asarray(f, dtype=np.float64)
    try:
        np.savez(temp, **arrays)
        _sync(temp)
        _replace(temp, path)
    finally:
        _discard(temp)
    return path


def load(path: str | Path) -> ScanPath:
    """Read a correction written by :func:`save`; ValueError where it is not one."""
    try:
        with np.load(Path(path), allow_pickle=False) as z:
            channels = [int(c) for c in z["channels"]]
            factor = {c: np.array(z[f"factor{c}"], dtype=np.float64)
                      for c in channels}
            measured = str(z["measured_utc"])
            dpi = int(z["resolution_dpi"])
            source = str(z["source"])
    except (OSError, KeyError, EOFError, ValueError) as exc:
        raise ValueError(f"{path} is not a scan-path correction ({exc})") from exc
    if not factor or any(not np.all(np.isfinite(f)) or np.any(f <= 0)
                         for f in factor.values()):
        raise ValueError(f"{path} holds a correction that is not usable")
    peak_percent: dict[int, float] = {}
    peak_element: dict[int, int] = {}
    for c, f in factor.items():
        k = int(np.argmax(np.abs(f - 1.0)))
        peak_element[c] = k
        peak_percent[c] = float(100.0 * (f[k] - 1.0))
    return ScanPath(factor=factor, measured_utc=measured, resolution_dpi=dpi,
                    source=source, peak_percent=peak_percent,
                    peak_element=peak_element)
