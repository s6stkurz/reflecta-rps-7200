"""Host-side flat-field (shading) correction.

The scanner returns **raw, uncorrected pixels**. It measures its own per-column
sensor response during a calibration pass and hands that measurement back, but
it never applies it: the correction is the host's job. Running the calibration
and discarding the result therefore changes nothing in the image, which is
exactly what was observed here for a long time -- a 1.66 MB reference read from
the device on every session and thrown away, while the vertical stripes it
describes stayed in every scan.

The correction is one division per column, per channel:

    value = shading_mean[c] / shading_ref[c][width_to_loc[j]] * value

This is why a flat captured through film could never replace it. The reference
is measured by the scanner, on its own calibration strip, *at the exposure and
gain the pass will use* -- and the strength of a column defect scales with
exposure, which is why the same defect measured 4.7% in one flat and 9.6% in a
scan taken at other settings. A reference imported from a different pass is
describing a different sensor state.

**Every channel the reference carries is divided, infrared included.** The
calibration pass is asked for in RGB, but the device sends ``I`` lines in it as
well, each channel in a dark and a lit phase, so a reference has a channel 3:
all 1,911 on disk on 2026-10-09, `calibration/` and the library together, did.
Only the headroom dimming in :func:`apply_shading` leaves infrared out, and the
report names the channels divided (``corrected_channels``).

Follows the SANE C backend: pieusb_calculate_shading (pieusb_specific.c:1681)
and sanei_pieusb_correct_shading (pieusb_specific.c:1207).
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

# First byte of a shading line's two-byte header -> channel index. The tag is
# emitted duplicated ('RR', 'GG', ...) and only byte 0 is keyed off. Same
# INDEX-format header as the image data.
TAG_TO_CHANNEL = {0x52: 0, 0x47: 1, 0x42: 2, 0x49: 3}

# A CCD mask byte of 0x00 marks a pixel this pass USES; 0x70 marks one it does
# not. The mask is read per pass, so at reduced resolution it marks the subset
# actually sampled -- which is what keeps the mapping correct at any dpi.
MASK_USED = 0x00


@dataclass(frozen=True)
class ShadingReference:
    """The sensor's per-column response, ready to correct with.

    Outlives a single scan but not the session: it describes the CCD under one
    calibration, so it is cached on the Scanner exactly as the C backend caches
    it on the open handle (pieusb_specific.h:292-294).

    ``ref`` is the **light** reference -- the lit path -- and ``dark`` the
    unlit one, which the device sends in the same pass. ``dark`` may be empty:
    the correction falls back to a single-point division then, as the SANE C
    backend does throughout.

    ``pixels_per_line`` is the CCD-native width it was read at, kept so a
    reference cannot be applied to a pass the device sized differently.

    ``path`` is the scan-path correction (`rps7200/scanpath.py`), per channel
    and per CCD element, 1.0 where there is none: what a scan through an
    *empty* transport reads, over what this reference predicted. Every
    reference since 2026-12-03 has read about 2% too little light at elements
    ~190-320 -- the calibration reads at the far end of the carriage's travel --
    and every scan came out 2.4% too bright there: a full-height line on the
    left of the picture. It is empty (no correction) in a reference that was not
    given one, which is every reference from before this field, and in the
    cache: a cache holds the reduction and nothing else, and the correction is
    attached when it is loaded. A library entry's reference carries the one that
    corrected it, so a view of that entry years on is the same.
    """

    ref: dict[int, np.ndarray]
    mean: dict[int, float]
    pixels_per_line: int
    dark: dict[int, np.ndarray] = field(default_factory=dict)
    dark_mean: dict[int, float] = field(default_factory=dict)
    path: dict[int, np.ndarray] = field(default_factory=dict)

    def with_path(self, path: dict[int, np.ndarray]) -> "ShadingReference":
        """This reference with ``path`` as its scan-path correction."""
        return replace(self, path={c: np.asarray(v, dtype=np.float64)
                                   for c, v in path.items()})

    def without_path(self) -> "ShadingReference":
        """The same reduction, no scan-path correction: what a cache keeps."""
        return replace(self, path={}) if self.path else self

    @property
    def channels(self) -> list[int]:
        return sorted(self.ref)

    @property
    def two_point(self) -> bool:
        return bool(self.dark)

    def save(self, path: str | Path, compress: bool = True) -> None:
        """``compress=False`` for a caller writing with the device open, where
        compressing -- even a few hundred kilobytes -- is what CLAUDE.md keeps
        away from it. `load` reads either."""
        # One dict, built then splatted. The per-channel arrays and their
        # scalar means are different types, and splatting them as separate
        # comprehensions asks `savez_compressed` to accept each comprehension's
        # own narrow value type for every keyword it has.
        arrays: dict[str, Any] = {
            "pixels_per_line": self.pixels_per_line,
            "channels": np.array(self.channels),
            "dark_channels": np.array(sorted(self.dark), dtype=np.int64),
        }
        for c in self.channels:
            arrays[f"ref{c}"] = self.ref[c]
            arrays[f"mean{c}"] = np.float64(self.mean[c])
        for c in sorted(self.dark):
            arrays[f"dark{c}"] = self.dark[c]
            arrays[f"darkmean{c}"] = np.float64(self.dark_mean[c])
        # Only where there is one: a reference without it is the file it
        # always was, key for key.
        if self.path:
            arrays["path_channels"] = np.array(sorted(self.path), dtype=np.int64)
            for c in sorted(self.path):
                arrays[f"path{c}"] = self.path[c]
        (np.savez_compressed if compress else np.savez)(path, **arrays)

    @classmethod
    def load(cls, path: str | Path) -> "ShadingReference":
        with np.load(path) as z:
            channels = [int(c) for c in z["channels"]]
            dark_channels = (
                [int(c) for c in z["dark_channels"]] if "dark_channels" in z else []
            )
            path_channels = (
                [int(c) for c in z["path_channels"]] if "path_channels" in z else []
            )
            return cls(
                ref={c: z[f"ref{c}"] for c in channels},
                mean={c: float(z[f"mean{c}"]) for c in channels},
                pixels_per_line=int(z["pixels_per_line"]),
                dark={c: z[f"dark{c}"] for c in dark_channels},
                dark_mean={c: float(z[f"darkmean{c}"]) for c in dark_channels},
                path={c: z[f"path{c}"] for c in path_channels},
            )


def calculate_shading(
    data: bytes, pixels_per_line: int, split_ratio: float = 5.0
) -> ShadingReference | None:
    """Parse the calibration block into a dark and a light per-column reference.

    Calibration lines are **always 16-bit little-endian regardless of the mode
    depth**, carrying the same two-byte channel tag as image data. Sizing the
    read from an 8-bit mode reads nothing at all.

    The pass returns two phases, unlit first and lit second, interleaved by
    channel throughout. Measured on this scanner: the dark lines average around
    170 counts and the light ones around 47,000, so the two are separated by a
    factor of roughly 250. They are split **by level rather than by counting
    lines**, because the device's own descriptor declares 4 x 20 lines while
    around 160 arrive -- one declaration for two phases -- so any split derived
    from the declared counts would be wrong.

    `pieusb`'s `calculate_shading` averages every line sharing a tag, blending
    the two into one useless reference. That is worth knowing about but not
    copying; the dark half matters here, varying 12-15% column to column
    against the light half's 0.8%.

    ``split_ratio`` is the smallest max/min ratio of line levels that counts as
    two phases. Below it every line is treated as light and the correction
    falls back to a single point.
    """
    stride = 2 + pixels_per_line * 2
    if stride <= 2 or len(data) < stride:
        return None

    # collect the lines per channel first; the split needs their levels
    lines: dict[int, list[np.ndarray]] = {}
    for k in range(len(data) // stride):
        off = k * stride
        channel = TAG_TO_CHANNEL.get(data[off])
        if channel is None:
            continue
        lines.setdefault(channel, []).append(
            np.frombuffer(data, dtype="<u2", count=pixels_per_line, offset=off + 2)
            .astype(np.float64)
        )
    if not lines:
        return None

    ref: dict[int, np.ndarray] = {}
    mean: dict[int, float] = {}
    dark: dict[int, np.ndarray] = {}
    dark_mean: dict[int, float] = {}

    for channel, rows in lines.items():
        levels = np.array([r.mean() for r in rows])
        lo, hi = levels.min(), max(levels.max(), 1e-9)
        if lo > 0 and hi / lo >= split_ratio:
            # Two populations. Cut at the widest ratio gap between consecutive
            # levels rather than at a fixed threshold, so the boundary is the
            # data's own and not a guess about exposure.
            order = np.argsort(levels)
            ranked = levels[order]
            gaps = ranked[1:] / np.maximum(ranked[:-1], 1e-9)
            cut = ranked[int(np.argmax(gaps))]
            is_dark = levels <= cut
            if is_dark.any() and not is_dark.all():
                stack = np.stack(rows)
                dark[channel] = stack[is_dark].mean(axis=0)
                dark_mean[channel] = float(dark[channel].mean())
                ref[channel] = stack[~is_dark].mean(axis=0)
                mean[channel] = float(ref[channel].mean())
                continue
        ref[channel] = np.mean(np.stack(rows), axis=0)
        mean[channel] = float(ref[channel].mean())

    if not ref:
        return None
    return ShadingReference(ref, mean, pixels_per_line, dark, dark_mean)


def build_width_to_loc(ccd_mask: bytes, width: int) -> np.ndarray:
    """Map output column j to its column in the shading reference.

    The reference spans the whole CCD, including pixels this pass does not
    read, so the two cannot be matched by index. The j-th *used* pixel in the
    mask is the reference column for output column j.
    """
    locs = np.flatnonzero(np.frombuffer(ccd_mask, dtype=np.uint8) == MASK_USED)
    return locs[:width]


def apply_shading(
    image: np.ndarray,
    reference: ShadingReference,
    ccd_mask: bytes | np.ndarray | None = None,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Flat-field an ``(H, W, C)`` image from a reference. Returns (image, report).

    Two-point where the calibration gave both phases::

        value = (raw - dark[c][j]) * (mean_light[c] - mean_dark[c])
                                   / (light[c][j] - dark[c][j])

    and the single-point form the SANE C backend uses where it did not::

        value = raw * mean_light[c] / light[c][j]

    The dark half is worth the extra term: it varies 12-15% column to column
    against the light half's 0.8%, and it is an *offset*, so it dominates
    exactly where a negative is densest and the signal is smallest.

    ``j`` is not the output column. The reference spans the whole CCD including
    pixels this pass did not read, so the mask maps them -- see
    :func:`build_width_to_loc`. Passing no mask matches columns one to one,
    which is only right when the pass read every CCD pixel.

    Over-range results are clamped rather than wrapped, and counted: the gain
    exceeds 1 wherever the lamp falls off, so edge columns reach the ceiling at
    a lower raw value than centre ones, and heavy clipping re-introduces
    banding in the highlights. Lower the exposure if it does.

    ``reference`` is always in 16-bit sensor counts -- calibration lines come
    back 16-bit regardless of the mode depth that requested them (see
    ``calibrate_shading``). A pass taken at a narrower depth (an 8-bit prescan)
    returns samples on that narrower scale, so applying the reference as-is
    subtracts a ~170-count dark floor from 8-bit samples that top out at 255
    and drives every one of them to zero. Scaling the whole reference down to
    the pass's own maxval first fixes the subtraction; the gain is a ratio of
    reference quantities and is unchanged by a uniform rescale of all of them.
    """
    h, w, nc = image.shape
    if ccd_mask is None:
        loc = np.arange(min(w, reference.pixels_per_line), dtype=np.intp)
    else:
        loc = build_width_to_loc(bytes(ccd_mask), w)

    out = image.copy()
    maxval = np.iinfo(image.dtype).max if np.issubdtype(image.dtype, np.integer) else None
    # 65535: the calibration pass's own scale, whatever depth this pass is.
    depth_scale = (maxval / 65535.0) if maxval is not None else 1.0
    # `clipped` stays the total, because every stored sidecar holds a scalar
    # there and reading one back must not become a special case.
    # `clipped_per_channel` is what is actually diagnostic: blue is the only
    # channel on this scanner that ever clips, so a sum over all of them buries
    # the one signal worth having.
    report: dict[str, Any] = {
        "columns": int(loc.size), "width": w, "clipped": 0, "uncorrected": 0,
        "clipped_per_channel": [0] * nc,
        "two_point": int(reference.two_point),
        # Whether the reference carried a scan-path correction, so an entry
        # says which correction it had: see `ShadingReference.path`.
        "scan_path": int(bool(reference.path)),
        "headroom_scale": 1.0,
    }

    def flat(c: int) -> np.ndarray:
        """Channel ``c`` corrected, unrounded and unclamped."""
        light = reference.ref[c][loc] * depth_scale
        if c in reference.dark:
            dark = reference.dark[c][loc] * depth_scale
            dark_mean = reference.dark_mean[c] * depth_scale
            mean = reference.mean[c] * depth_scale
            span = light - dark
            gain = np.where(span > 0, (mean - dark_mean) / np.where(span > 0, span, 1.0), 1.0)
            vals = (image[:, : loc.size, c].astype(np.float64) - dark) * gain
        else:
            mean = reference.mean[c] * depth_scale
            gain = np.where(light > 0, mean / np.where(light > 0, light, 1.0), 1.0)
            vals = image[:, : loc.size, c].astype(np.float64) * gain
        # What the reference misjudged about the light a scan sees: a
        # multiplier per element, measured through an empty transport.
        factor = reference.path.get(c)
        if factor is not None:
            vals /= factor[loc]
        return vals

    present = [c for c in range(nc) if c in reference.ref]
    report["uncorrected"] = nc - len(present)
    # Which, not only how many: whether the infrared plane was divided stood
    # open from 2026-09-28 to 2026-10-09, argued from the docs, while every
    # RGBI entry held `uncorrected: 0` -- the answer, but not in a form anyone
    # read as one. Indices into the pass's `channel_order`.
    report["corrected_channels"] = list(present)

    # The correction lifts the edge columns, which the lamp lights less --
    # x1.16 at one edge of a 3600 dpi slide against x0.91 in the centre -- so a
    # highlight the sensor caught below the rail can be pushed over it here.
    # Measured 2026-10-03: a blue slide's raw blue topped out at 96.5% with
    # nothing at the rail, and the corrected file had 0.5% of blue clipped,
    # all of it bright sky at the edges. Only where that would happen, the
    # visible channels are dimmed together, by one factor -- so the balance a
    # slide's cast *is* survives -- just far enough that nothing clips.
    # Infrared is divided by its reference like the rest but never dimmed: it
    # is a separate record, never part of the colour. A picture with nothing
    # near the top is returned exactly as before.
    #
    # Read at the 99.999th percentile, not the maximum, so a handful of hot
    # pixels cannot dim a whole frame; and never by more than half, so a
    # column whose reference is broken cannot turn it black. What still lands
    # over after that is clipped and counted, as it always was. Each channel
    # is computed twice rather than all held at once: at 7200 dpi RGBI the
    # four in float would want ~2.3 GB.
    visible = [c for c in present if c < 3]
    scale = 1.0
    if maxval is not None and visible:
        top = max(float(np.percentile(flat(c), 99.999)) for c in visible)
        if top > maxval:
            scale = max(0.5, maxval / top)
            report["headroom_scale"] = round(scale, 4)

    for c in present:
        vals = flat(c)
        if c < 3 and scale != 1.0:
            vals *= scale
        if maxval is not None:
            # floor(x + 0.5) reproduces the C's lround(); np.rint would not,
            # rounding halves to even.
            np.floor(vals + 0.5, out=vals)
            over = int(np.count_nonzero(vals > maxval))
            report["clipped"] += over
            report["clipped_per_channel"][c] = over
            np.clip(vals, 0, maxval, out=vals)
        out[:, : loc.size, c] = vals.astype(image.dtype)

    return out, report


def dark_floor(reference: ShadingReference, channel: int, width: int,
               mask: bytes | None = None) -> np.ndarray:
    """Per-column dark offset, or zero where the reference has only one point.

    In the reference's own 16-bit counts, whatever depth a pass is at: scale
    it with the pass's maxval where a pass narrower than that is meant
    (:func:`scale_exposure` does).

    Column *j* of a pass is not column *j* of the reference: the reference spans
    the whole CCD, and below native resolution the pass reads only the elements
    its mask marks. So the dark offset is looked up exactly as `apply_shading`
    looks it up, through `build_width_to_loc`. Indexing it by output column
    held every column's floor at another element's dark offset -- which varies
    12-15% from one element to the next -- and so added a column pattern of
    ``(k - 1)`` times the difference to every simulated pass.
    """
    out = np.zeros(width)
    if channel not in reference.dark:
        return out
    loc = (np.arange(min(width, reference.pixels_per_line)) if mask is None
           else build_width_to_loc(bytes(mask), width))
    out[:loc.size] = reference.dark[channel][loc]
    return out


def scale_exposure(
    image: np.ndarray, reference: ShadingReference | None,
    k: Sequence[float], mask: bytes | None = None,
    columns: np.ndarray | None = None,
) -> np.ndarray:
    """Simulate the same frame taken at ``k[c]`` times the exposure.

    The physical model, not a multiply::

        raw' = (raw - dark) * k + dark

    The dark offset is the sensor's floor and does not scale with exposure;
    the signal above it is linear in it (r^2 = 0.99995-0.99998 over a 4x
    range). ``dark`` is the reference's own per-column dark, looked up as the
    correction looks it up (:func:`dark_floor`), and scaled to the image's
    depth the way :func:`apply_shading` scales it. None, or a channel the
    reference has no dark for, is a floor of zero -- which is also what a
    picture stored already corrected has.

    ``columns`` says which column of the reference each column of ``image``
    shows, for a picture sampled from a wider one; None is one to one.

    Clipped at the image's own rail, not at 16 bits: an 8-bit array handed a
    16-bit ceiling wraps on the cast instead of clipping. A channel with
    ``k`` of exactly 1 is left as it is -- through the float round trip a
    fractional dark can move a sample by one count at ``k`` of 1 -- and so is
    a channel ``k`` has no entry for. ``k`` is per channel, in the image's
    order.
    """
    rail = float(np.iinfo(image.dtype).max)
    depth_scale = rail / 65535.0
    out = image.copy()
    stored_width = (int(np.max(columns)) + 1 if columns is not None
                    and np.size(columns) else image.shape[1])
    for c in range(min(image.shape[2], len(k))):
        if k[c] == 1.0:
            continue
        floor = (dark_floor(reference, c, stored_width, mask)
                 if reference is not None else np.zeros(stored_width))
        if columns is not None:
            floor = floor[columns]
        dark = (floor * depth_scale)[None, :]
        vals = (image[..., c].astype(np.float64) - dark) * k[c] + dark
        np.clip(vals, 0, rail, out=vals)
        out[..., c] = vals.astype(image.dtype)
    return out
