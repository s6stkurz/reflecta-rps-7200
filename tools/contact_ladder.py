#!/usr/bin/env python3
"""How well one pass predicts another: the contact sheet's arithmetic, checked
against the 2026-09-20 exposure ladder.

    uv run python tools/contact_ladder.py
    uv run python tools/contact_ladder.py --probe probe/exposure.json --frames 4

**No scanner.** It reads the stored library and `probe/exposure.json`, and
opens no device. The sheet (`rps7200.contact`) shows a roll as a *prediction*:
a prescan taken at the device's base exposure, 8 bits deep, multiplied up to
the exposure a scan would have. Whether that is good enough to choose an
exposure by is a question about the world, not about the code, and this is
where it is asked of real film.

### What it does

`tools/exposure_probe.py` took fifteen colour negatives at 300 dpi, RGB,
16 bits: four of them on a ladder of x0.55 ... x1.15 of the exposure metering
chose for the frame, every other frame at that exposure alone. The pass
entries are found as `tools/linearity.py --probe` finds them, by the exposure
the device recorded, and read through `library.corrected`: the shading-
corrected, dark-subtracted pixels the sheet shows, linear through zero.

For each frame the **dimmest pass is the source** and every other pass of the
frame is predicted from it with `contact`'s own arithmetic (`frame_stats`,
`FrameStats.level`, `FrameStats.clipped`) and then measured. Three sources:

* ``16-bit rung``: the source as it is. What the arithmetic alone costs.
* ``8-bit rung``: the source rounded to 256 levels at its own exposure. What
  an 8-bit prescan at that exposure costs on top.
* ``8-bit at base``: the source scaled *down* to the device's base exposure
  (scale 1.0, where a walk's prescan is taken) and then rounded to 256
  levels -- blue sits near 0.06 there, some sixteen levels, which is the
  posterisation the look walk exists to remove. The honest one.

Per channel it reports the relative error of the predicted 99.5th percentile
against the measured one, and the predicted against the measured fraction of
the metering slice at the rail, in percentage points. Last, how often the
prediction and the measurement agree on whether a pass is *over*
(`contact.OVER_CLIPPED`), which is what the sheet marks.

What it cannot say: the passes' noise is the scanner's own and the 8-bit
versions are made by rounding, so it has no ADC noise of its own; red's gain
moved a few percent on its own in places (CLAUDE.md), which reads as error
here. And the ladder is one film on one day.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rps7200 import contact, library                        # noqa: E402
from rps7200.console import use_utf8_stdout                 # noqa: E402
from rps7200.direct import DirectScanner                    # noqa: E402

VARIANTS = ("16-bit rung", "8-bit rung", "8-bit at base")
CHANNELS = ("red", "green", "blue")

#: Where the verdict's words change: a line chosen, not measured. A level
#: within 3% at the median and 10% at the 95th is a prediction the sheet can
#: be read by; past 8% at the median it is a guess.
GOOD_MEDIAN, GOOD_P95, POOR_MEDIAN = 0.03, 0.10, 0.08


def quantise8(fractions: np.ndarray) -> np.ndarray:
    """Fractions of full scale rounded to the 256 levels of an 8-bit pass.

    Rounded, not truncated: a ``value >> 8`` would sit half a level low in
    every sample, which at blue's ~16 levels is 3% of its level by itself and
    would be charged to the prediction. Which the device does is not known.
    """
    return np.rint(np.clip(fractions, 0.0, 1.0) * 255.0) / 255.0


def sources(image: np.ndarray, scales: Sequence[float],
            base_scales: Sequence[float] = (1.0, 1.0, 1.0),
            ) -> dict[str, tuple[np.ndarray, tuple[float, ...]]]:
    """The three pictures a prediction is made from, and the scale each was
    taken at: ``image`` is a pass's fractions of full scale (H x W x 3) taken
    at ``scales`` of the device's base."""
    frac = np.asarray(image, dtype=np.float64)[..., :3]
    s = np.asarray(scales, dtype=np.float64)
    return {
        "16-bit rung": (frac, tuple(float(v) for v in s)),
        "8-bit rung": (quantise8(frac), tuple(float(v) for v in s)),
        # Scaled down to the base exposure first: a pixel at 0.4 of full
        # scale at x6.5 was 0.06 at x1.0, and that is what gets rounded.
        "8-bit at base": (quantise8(frac / s),
                          tuple(float(v) for v in base_scales)),
    }


def predict(source: np.ndarray, taken: Sequence[float],
            target_scales: Sequence[float]) -> tuple[list[float], list[float]]:
    """Predicted 99.5th-percentile level and clipped fraction per channel of a
    pass at ``target_scales``, from ``source`` taken at ``taken``."""
    stats = contact.frame_stats(source, taken)
    factors = [target_scales[c] / taken[c] for c in range(3)]
    return ([stats.level(c, factors[c]) for c in range(3)],
            [stats.clipped(c, factors[c]) for c in range(3)])


def measure(image: np.ndarray) -> tuple[list[float], list[float]]:
    """The level and clipped fraction a pass actually holds, read where
    metering reads."""
    stats = contact.frame_stats(np.asarray(image, dtype=np.float64)[..., :3])
    return ([stats.level(c, 1.0) for c in range(3)],
            [stats.clipped(c, 1.0) for c in range(3)])


def compare(passes: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every prediction one frame's passes allow, as rows.

    ``passes`` hold ``image`` (fractions, H x W x 3) and ``scales`` (of the
    device's base). The dimmest by green is the source; every other is a
    target. One row per variant, target and channel.
    """
    if len(passes) < 2:
        return []
    order = sorted(passes, key=lambda p: p["scales"][1])
    source, targets = order[0], order[1:]
    base = source.get("base_scales", (1.0, 1.0, 1.0))
    rows = []
    measured = [(t, *measure(t["image"])) for t in targets]
    for name, (picture, taken) in sources(
            source["image"], source["scales"], base).items():
        for target, level_m, clipped_m in measured:
            level_p, clipped_p = predict(picture, taken, target["scales"])
            for c in range(3):
                rows.append({
                    "variant": name, "channel": c,
                    "level_error": ((level_p[c] - level_m[c]) / level_m[c]
                                    if level_m[c] > 0 else float("nan")),
                    "clipped_error": clipped_p[c] - clipped_m[c],
                    "over_predicted": clipped_p[c] > contact.OVER_CLIPPED,
                    "over_measured": clipped_m[c] > contact.OVER_CLIPPED,
                    "target": target["scales"][c] / source["scales"][c],
                })
    return rows


def summarise(rows: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per variant: per channel the median and 95th percentile of the
    absolute relative level error and of the clipped-fraction error, and the
    share of (pass, channel) readings on which prediction and measurement
    agree about *over*."""
    out: dict[str, dict[str, Any]] = {}
    for name in VARIANTS:
        mine = [r for r in rows if r["variant"] == name]
        if not mine:
            continue
        per = []
        for c in range(3):
            theirs = [r for r in mine if r["channel"] == c]
            level = np.array([abs(r["level_error"]) for r in theirs])
            level = level[np.isfinite(level)]
            clip = np.array([abs(r["clipped_error"]) for r in theirs])
            per.append({
                "n": len(theirs),
                "level_median": _q(level, 50), "level_p95": _q(level, 95),
                "clip_median": _q(clip, 50), "clip_p95": _q(clip, 95),
            })
        agree = [r["over_predicted"] == r["over_measured"] for r in mine]
        out[name] = {"channels": per,
                     "over_agreement": float(np.mean(agree))}
    return out


def _q(values: np.ndarray, q: float) -> float:
    return float(np.percentile(values, q)) if values.size else float("nan")


def verdict(summary: dict[str, dict[str, Any]]) -> list[str]:
    """The result in plain words, per variant."""
    lines = []
    for name, got in summary.items():
        worst_median = max(ch["level_median"] for ch in got["channels"])
        worst_p95 = max(ch["level_p95"] for ch in got["channels"])
        worst = CHANNELS[int(np.argmax(
            [ch["level_median"] for ch in got["channels"]]))]
        if worst_median <= GOOD_MEDIAN and worst_p95 <= GOOD_P95:
            word = "good enough to choose an exposure by"
        elif worst_median <= POOR_MEDIAN:
            word = "usable as a guide, not as a measurement"
        else:
            word = "poor -- the sheet would mislead"
        lines.append(
            f"{name}: {word} (worst channel {worst}: median "
            f"{100 * worst_median:.1f}%, 95th {100 * worst_p95:.1f}% off in "
            f"level; over/not-over agrees on "
            f"{100 * got['over_agreement']:.0f}% of readings)")
    return lines


def table(summary: dict[str, dict[str, Any]]) -> list[str]:
    """The summary as a compact table."""
    lines = [f"{'source':<15}{'channel':<8}{'n':>4}  "
             f"{'level median':>12}{'level p95':>10}  "
             f"{'rail median':>12}{'rail p95':>9}"]
    for name, got in summary.items():
        for c, ch in enumerate(got["channels"]):
            lines.append(
                f"{name if c == 0 else '':<15}{CHANNELS[c]:<8}{ch['n']:>4}  "
                f"{100 * ch['level_median']:>11.1f}%{100 * ch['level_p95']:>9.1f}%"
                f"  {100 * ch['clip_median']:>10.2f}pt{100 * ch['clip_p95']:>7.2f}pt")
    return lines


def ladder_frames(probe: Path, root: Path, base: Sequence[int],
                  only: int | None = None) -> tuple[dict[int, list[dict]], list[str]]:
    """Every frame's passes from the probe's own record and the library.

    Joined as `tools/linearity.py --probe` joins them, on the exposure the
    device was sent, and read corrected. Returns the passes by frame and what
    could not be found.
    """
    from tools.linearity import entries_by_exposure          # noqa: E402

    data = json.loads(probe.read_text(encoding="utf-8"))
    found = entries_by_exposure(str(root))
    notes: list[str] = []
    frames: dict[int, list[dict]] = {}
    seen: set[tuple[int, tuple[int, ...]]] = set()
    for row in data.get("passes", []):
        frame = int(row["frame"])
        if only is not None and len(frames) >= only and frame not in frames:
            continue
        key = tuple(int(v) for v in row["exposure"][:3])
        if (frame, key) in seen:
            continue
        seen.add((frame, key))
        entries = found.get(key, [])
        if not entries:
            notes.append(f"frame {frame} x{row['rung']}: no entry with "
                         f"exposure {list(key)}")
            continue
        try:
            image, record = library.corrected(entries[0])
        except Exception as exc:                            # a damaged entry
            notes.append(f"{entries[0].name}: {exc}")
            continue
        if record.get("corrected") != "applied" or image.dtype != np.uint16:
            notes.append(f"{entries[0].name}: correction "
                         f"{record.get('corrected')!r}, {image.dtype} -- left out")
            continue
        frames.setdefault(frame, []).append({
            "name": entries[0].name,
            "rung": float(row["rung"]),
            "image": image[..., :3].astype(np.float64) / 65535.0,
            "scales": tuple(key[c] / float(base[c]) for c in range(3)),
        })
    return {f: p for f, p in frames.items() if len(p) >= 2}, notes


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--probe", default="probe/exposure.json")
    parser.add_argument("--library", default="library")
    parser.add_argument("--frames", type=int, default=None,
                        help="study only the first N frames")
    args = parser.parse_args(argv)
    use_utf8_stdout()

    probe, root = Path(args.probe), Path(args.library)
    if not probe.is_file():
        print(f"{probe} is not here: the exposure ladder's record is needed "
              "(tools/exposure_probe.py wrote it, and it is not in every "
              "checkout). Nothing was read and no device was opened.")
        return 1
    if not root.is_dir():
        print(f"{root} is not a folder: the library holding the ladder's "
              "passes is needed. Nothing was read and no device was opened.")
        return 1

    base = DirectScanner.BASE_EXPOSURE
    frames, notes = ladder_frames(probe, root, base, args.frames)
    for note in notes:
        print(f"  note: {note}")
    if not frames:
        print("no frame had two readable passes in this library; nothing to "
              "compare.")
        return 1

    rows: list[dict[str, Any]] = []
    for frame, passes in sorted(frames.items()):
        for p in passes:
            p["base_scales"] = (1.0, 1.0, 1.0)
        got = compare(passes)
        print(f"frame {frame}: {len(passes)} passes, "
              f"{len(got) // (3 * len(VARIANTS))} predicted from the dimmest")
        rows.extend(got)
    summary = summarise(rows)
    print()
    print("\n".join(table(summary)))
    print()
    print("level: |predicted - measured| / measured, 99.5th percentile; "
          "rail: |predicted - measured| fraction of the slice at the rail")
    print()
    print("\n".join(verdict(summary)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
