"""How much light a delivered picture got, said in its file.

NegPy says how many stops more or less light a frame needs than a reference
frame, and it opens only the delivered TIFF or DNG, so the file has to say what
`scan.json` knows. One ASCII line in ImageDescription:

    rps7200 scan: light R 2.7819 G 5.7032 B 7.3309     colour
    rps7200 scan: light R 2.1170 G 4.9245 B -          a pass with infrared
    rps7200 scan: light 5.9110                         one channel

``light`` is what an empty transport would read in this file, as a multiple of
full scale. For each visible channel:

    (reference.mean - reference.dark_mean) / 65535
        * exposure_scale * headroom_scale

and blue also by its gain's response over the base gain's
(`direct.blue_gain_response`). ``headroom_scale`` is the dimming
`shading.apply_shading` reports for exactly the picture written.

A pass with infrared has no blue: blue does not follow its exposure there, off
by up to 0.35 stops on six frames where red and green stayed within 0.04.

**Nothing is ever guessed.** A picture not shading-corrected, or one value
missing, gives no line, and never an error: a scan must not stop for a tag.

**The meaning of ``light`` is fixed.** NegPy reads it. A different quantity
gets a different word.
"""

from __future__ import annotations

import math
from typing import Any

from .mono import MONO_AVERAGE

#: What every line starts with.
PREFIX = "rps7200 scan: light "

_VISIBLE = ("R", "G", "B")


def light_of_pass(reference: Any, exposure_scale: Any,
                  report: dict[str, Any] | None, *, infrared: bool,
                  gain: Any = None, metering: Any = None
                  ) -> dict[str, float | None] | None:
    """``{"R": .., "G": .., "B": ..}`` for one corrected pass, or None.

    ``reference`` and ``report`` are what `apply_shading` corrected the picture
    with and said of it; ``report`` None means it was not corrected.
    ``exposure_scale`` is the pass's, one number or one per channel.
    ``infrared`` is whether *this pass* read an infrared plane, and leaves B
    None -- not whether the picture ends up with one: a slide's merged picture
    takes its colour, and so this, from its RGB pass.

    ``gain`` is what the pass was taken at and ``metering`` its record, which
    holds the base gain; without one the gain factor is left out.
    """
    from .direct import blue_gain_response                # noqa: PLC0415

    if reference is None or not report:
        return None
    try:
        headroom = float(report["headroom_scale"])
        if isinstance(exposure_scale, (int, float)):
            scales = [float(exposure_scale)] * 3
        else:
            scales = [float(v) for v in exposure_scale]
        values: list[float] = []
        for c in range(3):
            if c not in reference.ref:
                return None               # this channel was not corrected
            # No dark mean in a single-point reference: there is none to take.
            span = reference.mean[c] - reference.dark_mean.get(c, 0.0)
            values.append(float(span) / 65535.0 * scales[c] * headroom)
        if not infrared:
            record = metering or {}
            base = record.get("base_gain")
            if base:
                values[2] *= (blue_gain_response(float(gain[2]))
                              / blue_gain_response(float(base[2])))
            elif record.get("blue_gain") is not None:
                return None               # lowered, from a base nobody kept
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(v) and v > 0 for v in values):
        return None
    return {"R": values[0], "G": values[1],
            "B": None if infrared else values[2]}


def light_line(light: dict[str, float | None] | None,
               mono: str | None = None) -> str | None:
    """The line for a delivered file, or None where nothing may be said.

    ``light`` is `light_of_pass`'s. ``mono`` is the channel a one-channel file
    was made from -- ``"R"``, ``"G"``, ``"B"`` or ``"avg"`` -- and None for a
    colour file. A one-channel file that needs a blue nobody has gets no line.
    """
    if not light:
        return None
    try:
        values = [light[c] for c in _VISIBLE]
        if mono is None:
            if values[0] is None or values[1] is None:
                return None
            return PREFIX + " ".join(
                f"{name} -" if v is None else f"{name} {v:.4f}"
                for name, v in zip(_VISIBLE, values))
        chosen = (values if mono == MONO_AVERAGE
                  else [values[_VISIBLE.index(mono)]])
        known = [v for v in chosen if v is not None]
        if len(known) != len(chosen):
            return None
        return f"{PREFIX}{sum(known) / len(known):.4f}"
    except (KeyError, TypeError, ValueError):
        return None
