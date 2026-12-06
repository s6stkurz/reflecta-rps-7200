#!/usr/bin/env python3
"""Does the contact sheet's prediction hold on real film? Read off a strip's
walk, its looks and the scans taken at the sheet's exposure -- offline.

    uv run python tools/contact_check.py rolls/<roll>/strip-NN
    uv run python tools/contact_check.py rolls/<roll>/strip-NN --library library \\
        --json check.json

**No scanner, and nothing written** but the one file ``--json`` names. It
reads a strip's folder and the library and opens no device, takes no lock and
sends no command: it is what is done afterwards, with the numbers in front of
you, to the window's walk, "meter all frames the same" and "Prescan again at
this exposure" (and, where there were any, the frames scanned from the sheet at
that one exposure). Each of those was pressed by a person; this reads what they
left.

### What it reads, and how

* **The walk** is read as the window reads a reopened sheet: through
  `session.walked_prescans` and `session.read_walk_prescan` for the pictures
  (the 8-bit prescans, un-turned), the survey's own record for which places
  are blank (left out of everything, as the sheet leaves them out), and for
  each prescan's library entry the rail fractions and the dimming of its
  correction that `library.rail_of` gives -- which is what the sheet judges
  clipping by. Every frame goes through `contact.frame_stats` exactly as the
  sheet's `_stats_of` does it.
* **The looks** are every look prescan of the walk
  (`session.look_entries`), not only the newest of a place: a strip looked at
  with infrared off and then on has two, and each is checked against its own
  exposure. They are grouped by what they say they were taken at -- the film,
  infrared, the sliders' decision and the scales sent. Each place's newest look
  in a group is read as the sheet reads it (`library.corrected`, its own
  `extra.look.taken_scales`, its own rail and dimming).
* **The scans** are the frames of the strip's `roll.json` filed with meter
  `fixed`, found through the entry each frame names; grouped the same way by
  their record's decision and scales.

### What it checks

For each group the exposure is **rebuilt**, from the walk's prescans as the sheet
decides it: `contact.default_scales` with the group's film, infrared and rule,
`contact.scan_scales` with its overall and channel sliders, and for a look
`contact.look_scales` of that. The scales that gives are held against the ones
the look or the scan was sent. Where they are not the same -- the walk was
changed since, a frame was deleted, the code has moved -- it says so and by how
many stops, and predicts at the exposure the pass was actually taken at: the
rebuilt one with its response scaled by what was sent over what was rebuilt.
A comparison made at another exposure than the measurement's is no comparison.

Then, per place, **predicted** is `contact.judge` of the walk's prescan at that
exposure and **measured** is `contact.judge` of the pass itself at its own:
the 99.5th percentile in each channel, the fraction of the metering slice at
the rail, and the sheet's *over* and *thin* verdicts. Both go through the
code the window draws its red marks with; none of it is copied here.

A scan is read at the **prescan's scale**: one at the prescan's 300 dpi as it
is, one above it block-averaged down by the whole number of times it is more
(its picture and its rail fractions alike; a block is at the rail only where
every sample in it was). That is what a probe at 300 dpi would have read of the
same film, which is the thing the prediction claims to predict; a full-
resolution 99.5th percentile would also hold the grain. It means a scan above
300 dpi shows its clipping as a floor -- a block with some of its samples at
the rail and some under is not counted -- and the output says which it was.

Per channel the table gives the median and 95th percentile of the level
error (predicted over measured, and in stops) over the places where neither
side was clipped -- past the rail a level says only that it got there -- and of
the clipped fraction's error in percentage points over all of them, and how
often the *over*, *thin* and *marked* verdicts agree. The words at the end are
`tools/contact_ladder.py`'s, on the same lines.

What it cannot say: a look is an RGB pass, so with infrared on blue is judged
at the look's blue times the film's RGBI headroom (`contact.look_scales`), a
constant a little over what was measured; only a scan, which is RGBI, tests it.
The walk's prescans are 8 bits and the looks and scans 16, so a thin channel
differs by what rounding to 256 levels costs. And one strip on one day.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import textwrap
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path, PureWindowsPath
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rps7200 import contact, library, session              # noqa: E402
from rps7200.console import use_utf8_stdout                 # noqa: E402
from rps7200.protocol import METER_FIXED                    # noqa: E402
from tools import contact_ladder, probing                   # noqa: E402

CHANNELS = contact_ladder.CHANNELS

#: Two exposures are the same where no channel is further apart than this, in
#: stops (0.7%): the scales a pass records are rounded at the fourth decimal
#: and a walk read again may differ in its last bit. A line chosen, not
#: measured.
SAME_STOPS = 0.01

#: The scale a prescan's dpi is read at where the walk does not say.
PRESCAN_DPI = 300

#: How many output rows a scan is block-averaged at a time, so a 7200 dpi pass
#: is never held as floats twice over.
CHUNK_ROWS = 64


def is_blank(record: dict) -> bool:
    """Whether a walk's frame record says its place held no picture: what
    `tools/gui.is_blank` reads off a result (its registration's ``blank``),
    which this file cannot import without a display."""
    return bool((record.get("registration") or {}).get("blank"))


# -- the walk ----------------------------------------------------------------


class WalkedFrame:
    """One walked place as the sheet reads it: its prescan's statistics, the
    library entry its rail came from (None where it has none), and whether the
    clipping is judged on the rail fractions.

    Plain classes here, as in `tools/gui`: a tool is loaded by path in the
    tests, where a dataclass cannot find its module to read annotations in.
    """

    def __init__(self, number: int, stats: contact.FrameStats,
                 entry: Path | None = None) -> None:
        self.number = number
        self.stats = stats
        self.entry = entry

    @property
    def on_the_rail(self) -> bool:
        return self.stats.rail is not None


class Walk:
    """A walked strip as `tools/gui.read_survey` and the sheet read it."""

    def __init__(self, folder: Path, walk_id: str | None, prescan_dpi: int,
                 progress: dict) -> None:
        self.folder = folder
        self.walk_id = walk_id
        self.prescan_dpi = prescan_dpi
        self.progress = progress
        self.frames: dict[int, WalkedFrame] = {}
        self.blank: list[int] = []
        self.unread: list[int] = []


def _rail_pair(image: np.ndarray, found: tuple[np.ndarray, float] | None
               ) -> tuple[np.ndarray | None, float]:
    """The rail fractions and dimming of a pass if they are this picture's,
    else ``(None, 1.0)``: `tools/gui.rail_read`'s guard, never matched to a
    picture of another shape or a dimming a correction cannot apply."""
    if found is None:
        return None, 1.0
    rail, scale = found
    if (np.ndim(rail) != 3 or np.shape(rail)[:2] != np.shape(image)[:2]
            or not 0.0 < scale <= 1.0):
        return None, 1.0
    return rail, float(scale)


def read_walk(folder: Path, root: Path | None, say: Callable[[str], Any]) -> Walk:
    """The strip's walk, every non-blank prescan read once for exposure.

    As `tools/gui.read_survey` reads it for the sheet: the manifests through
    `session.read_manifest` and `session.renumbered`, the prescans through
    `session.walked_prescans` and `session.read_walk_prescan` (made again from
    their entry where the file no longer matches), each prescan's own library
    entry from `session.walked_prescan_entries` and its rail and dimming from
    `library.rail_of`. A prescan whose entry holds no raw, or cannot be read,
    is judged on its corrected picture, as the sheet judges it, and said.
    """
    survey = folder / "survey.json"
    if not survey.is_file():
        raise ValueError(f"{folder} holds no survey.json: it is not a walked "
                         "strip (a roll of strips is named by one of its "
                         "strip-NN folders)")
    manifest = session.read_manifest(survey, say=say)
    progress = session.read_manifest(folder / "roll.json", say=say)
    shift = session.legacy_shift(manifest) or 0
    manifest = session.renumbered(manifest, say=say)
    progress = session.renumbered(progress, fallback=shift, say=say)
    settings = session.manifest_settings(manifest, progress)
    walk_id = manifest.get("walk_id")
    walk = Walk(folder,
                walk_id if isinstance(walk_id, str) and walk_id else None,
                int(settings.get("prescan_resolution") or PRESCAN_DPI), progress)
    walked = session.walked_prescans(folder, manifest, say=say)
    entries: dict[int, Path] = {}
    if root is not None:
        entries = dict(session.walked_prescan_entries(
            folder, [(n, r) for n, _p, r in walked], root, walk=manifest,
            roll=progress))
    stood_in: dict[int, str] = {}
    for number, path, record in walked:
        if is_blank(record):
            walk.blank.append(number)
            continue
        image = session.read_walk_prescan(
            manifest, number, path, record, library_root=root, say=say,
            stood_in=stood_in)
        if image is None:
            walk.unread.append(number)
            continue
        if number in stood_in and root is not None:
            entries[number] = root / stood_in[number]
        found = None
        if number in entries:
            try:
                found = library.rail_of(entries[number])
            except (OSError, ValueError, KeyError) as exc:
                say(f"frame {number}: {entries[number].name}'s raw could not "
                    f"be read for the rail ({exc}); clipping is judged on its "
                    "corrected picture")
        rail, scale = _rail_pair(image, found)
        walk.frames[number] = WalkedFrame(
            number, contact.frame_stats(image, (1.0, 1.0, 1.0), rail=rail,
                                        headroom_scale=scale),
            entries.get(number))
    return walk


# -- the passes that are measured ---------------------------------------------


class Group:
    """Passes taken at one exposure of one decision: its looks or its scans,
    by place, each place's newest. ``sent`` is what they were sent and
    ``taken`` a look's own record of what its picture holds of it."""

    def __init__(self, kind: str, film: str, infrared: bool,
                 decision: dict[str, Any], sent: tuple[float, ...],
                 taken: tuple[float, ...] | None) -> None:
        self.kind = kind                           # "look" or "scan"
        self.film = film
        self.infrared = infrared
        self.decision = decision
        self.sent = sent
        self.taken = taken
        self.entries: dict[int, Path] = {}

    def key(self) -> tuple:
        return (self.kind, self.film, self.infrared, _decided(self.decision),
                tuple(round(v, 4) for v in self.sent))


def _decided(decision: dict[str, Any]) -> tuple:
    """The sliders of a decision as a key: the rule, the overall and the
    three channels, which are all a sheet's exposure is made from."""
    channels = decision.get("channels") or (0.0, 0.0, 0.0)
    return (decision.get("rule") or "median",
            round(float(decision.get("overall") or 0.0), 4),
            tuple(round(float(v), 4) for v in channels))


def _record(entry: Path) -> dict | None:
    """An entry's record, or None where it cannot be read. Read-only."""
    try:
        record = json.loads((entry / "scan.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _floats(values: Any, n: int = 3) -> tuple[float, ...] | None:
    try:
        out = tuple(float(v) for v in values)[:n]
    except (TypeError, ValueError):
        return None
    return out if len(out) == n and min(out) > 0 else None


def look_groups(root: Path, folder: Path, walk_id: str | None,
                say: Callable[[str], Any]) -> list[Group]:
    """Every look of the walk, by what it was taken at.

    One group a decision and exposure; within it a place's newest look. A look
    whose record does not say what it was taken at is no measurement and is
    left out, said -- as the sheet leaves it out.
    """
    groups: dict[tuple, Group] = {}
    found = session.look_entries(root, folder, walk_id)
    for number, entries in sorted(found.items()):
        for entry in entries:                     # oldest first: the newest wins
            record = _record(entry)
            said = ((record or {}).get("extra") or {}).get("look")
            sent = _floats((said or {}).get("exposure_scale"))
            taken = _floats((said or {}).get("taken_scales"))
            if sent is None or taken is None:
                say(f"look of frame {number} ({entry.name}) does not say what "
                    "it was taken at; left out")
                continue
            group = Group("look", str((said or {}).get("film") or ""),
                          bool((said or {}).get("infrared")),
                          dict((said or {}).get("decision") or {}), sent, taken)
            held = groups.setdefault(group.key(), group)
            held.entries[number] = entry
    return sorted(groups.values(), key=lambda g: min(
        (p.name for p in g.entries.values()), default=""))


def scan_groups(walk: Walk, root: Path, say: Callable[[str], Any]) -> list[Group]:
    """The strip's frames that were scanned at one exposure (meter ``fixed``),
    by the exposure each was sent, from the entry each frame's record names.

    Only a frame that is done and whose entry is still in the library; and
    only one whose own record says ``fixed`` -- a frame of an earlier run at
    another meter is not one.
    """
    groups: dict[tuple, Group] = {}
    for record in walk.progress.get("frames") or ():
        if not isinstance(record, dict) or not record.get("entry"):
            continue
        if not session.frame_finished(record) or session.entry_trashed(record, root):
            continue
        try:
            number = int(record["number"])
        except (KeyError, TypeError, ValueError):
            continue
        entry = root / PureWindowsPath(str(record["entry"])).name
        stored = _record(entry)
        if stored is None:
            say(f"frame {number}: its entry {entry.name} cannot be read; "
                "not measured")
            continue
        metering = stored.get("metering") or {}
        if metering.get("method") != METER_FIXED:
            continue
        sent = _floats(metering.get("scales"))
        if sent is None:
            say(f"frame {number}: {entry.name} is filed as fixed but records "
                "no scales; not measured")
            continue
        group = Group("scan", str(metering.get("film") or ""),
                      bool(metering.get("infrared")),
                      dict(metering.get("decided") or {}), sent, None)
        groups.setdefault(group.key(), group).entries[number] = entry
    return sorted(groups.values(), key=lambda g: min(
        (p.name for p in g.entries.values()), default=""))


# -- rebuilding the exposure --------------------------------------------------


def rebuilt(group: Group, walk: Walk) -> contact.Exposure:
    """The exposure the sheet decides for this group from the walk's prescans:
    the default by the group's rule over every non-blank walked frame, then the
    sliders and what the hardware allows (`contact.scan_scales`). Raises
    ValueError, as the sheet's own derivation does, where it cannot be made."""
    if not walk.frames:
        raise ValueError("no walked frame holds a picture to decide an "
                         "exposure from")
    rule, overall, channels = _decided(group.decision)
    default = contact.default_scales(
        [f.stats for _n, f in sorted(walk.frames.items())], group.film,
        group.infrared, rule)
    return contact.scan_scales(
        default, contact.Common(rule=rule, overall=overall, channels=channels),
        group.film, group.infrared)


def stops_apart(a: Sequence[float], b: Sequence[float]) -> float:
    """The largest distance between two exposures in any channel, in stops."""
    return max(abs(math.log2(x / y)) for x, y in zip(a, b))


def retargeted(exposure: contact.Exposure, sent: Sequence[float],
               rebuilt_sent: Sequence[float]) -> contact.Exposure:
    """``exposure`` with its response moved to where the pass was really taken:
    each channel's response times what the pass was sent over what the rebuild
    would have sent. The sensor is linear, so that is the picture the pass
    holds; the sheet's own arithmetic then judges both sides at it."""
    return replace(exposure, response=tuple(
        float(r) * float(s) / float(w)
        for r, s, w in zip(exposure.response, sent, rebuilt_sent)))


# -- reading a pass as the sheet reads it -------------------------------------


def block_mean(array: np.ndarray, step: int) -> np.ndarray:
    """``array`` (H x W x C) averaged in ``step`` x ``step`` blocks, the
    remainder dropped, as float32 -- made a strip of rows at a time."""
    if step <= 1:
        return array
    rows = array.shape[0] // step
    cols = array.shape[1] // step
    out = np.empty((rows, cols, array.shape[2]), dtype=np.float32)
    for start in range(0, rows, CHUNK_ROWS):
        stop = min(rows, start + CHUNK_ROWS)
        part = array[start * step:stop * step, :cols * step].astype(np.float32)
        out[start:stop] = part.reshape(stop - start, step, cols, step,
                                       array.shape[2]).mean(axis=(1, 3))
    return out


def _fractions(image: np.ndarray) -> np.ndarray:
    """An integer picture as fractions of its own full scale."""
    if np.issubdtype(image.dtype, np.integer):
        return image[..., :3].astype(np.float32) / float(np.iinfo(image.dtype).max)
    return image[..., :3].astype(np.float32)


class Read:
    """A pass read for exposure: its statistics, the dimming its correction
    made, and what was done to it to read it (``step``, the block it was
    averaged in, 1 for none)."""

    def __init__(self, stats: contact.FrameStats, entry: Path,
                 headroom_scale: float, on_the_rail: bool, step: int = 1,
                 note: str = "") -> None:
        self.stats = stats
        self.entry = entry
        self.headroom_scale = headroom_scale
        self.on_the_rail = on_the_rail
        self.step = step
        self.note = note


def read_pass(entry: Path, taken: Sequence[float], dpi_from: int | None,
              prescan_dpi: int) -> Read:
    """One filed pass as the sheet reads a look (`tools/gui._load_look`): its
    corrected picture (`library.corrected`, today's code), its rail fractions
    and dimming (`library.rail_of`, the dimming `corrected` has just applied
    where it says), and `contact.frame_stats` of them at ``taken``.

    ``dpi_from`` is the pass's own resolution where it is to be brought down
    to the prescan's (a scan): averaged in blocks by the whole number of times
    it is more, picture and rail alike.
    """
    image, record = library.corrected(entry)
    note = ""
    if record.get("corrected") not in ("applied", "already"):
        note = (f"{entry.name} came back uncorrected "
                f"({record.get('corrected')!r}); its levels are the raw ones")
    found = None
    try:
        found = library.rail_of(entry)
    except (OSError, ValueError, KeyError) as exc:
        note = (note + "; " if note else "") + (
            f"its raw could not be read for the rail ({exc}); judged on the "
            "corrected picture")
    rail, scale = _rail_pair(image, found)
    scale = (record.get("shading_report") or {}).get("headroom_scale", scale)
    if not isinstance(scale, (int, float)) or not 0.0 < scale <= 1.0:
        scale = 1.0
    step = 1
    if dpi_from and dpi_from > prescan_dpi:
        step = max(1, int(round(dpi_from / prescan_dpi)))
    picture = image
    if step > 1:
        picture = block_mean(_fractions(image), step)
        if rail is not None:
            rail = block_mean(rail, step)
    return Read(contact.frame_stats(picture, taken, rail=rail,
                                    headroom_scale=float(scale)),
                entry, float(scale), rail is not None, step, note)


# -- comparing ----------------------------------------------------------------


def _round(values: Sequence[float], places: int = 4) -> list[float]:
    return [round(float(v), places) for v in values]


def verdict_row(verdict: contact.Verdict) -> dict[str, Any]:
    return {"levels": _round(verdict.levels), "clipped": _round(verdict.clipped),
            "over": verdict.over, "thin": verdict.under,
            "marked": verdict.marked, "reasons": list(verdict.reasons)}


def compare_group(group: Group, walk: Walk, prescan_dpi: int,
                  say: Callable[[str], Any]) -> dict[str, Any]:
    """Everything about one group: the exposure rebuilt and held against what
    was sent, and each place predicted and measured. A plain dict, which is
    what ``--json`` writes and `report` prints."""
    out: dict[str, Any] = {
        "kind": group.kind, "film": group.film, "infrared": group.infrared,
        "decision": _decided(group.decision), "sent": _round(group.sent),
        "taken": _round(group.taken) if group.taken else None,
        "frames": [], "left_out": [],
    }
    try:
        exposure = rebuilt(group, walk)
    except ValueError as exc:
        out["error"] = f"the exposure cannot be rebuilt from this walk: {exc}"
        return out
    # What the rebuild would have sent the pass, held against what it was.
    if group.kind == "look":
        wanted_sent = contact.look_scales(exposure).scales
        wanted_taken = contact.look_scales(exposure).taken
        against = group.taken or group.sent
        versus = wanted_taken
    else:
        wanted_sent = exposure.scales
        wanted_taken = None
        against = group.sent
        versus = wanted_sent
    apart = stops_apart(group.sent, wanted_sent)
    if group.taken is not None and wanted_taken is not None:
        apart = max(apart, stops_apart(group.taken, wanted_taken))
    out["rebuilt_sent"] = _round(wanted_sent)
    out["rebuilt_taken"] = _round(wanted_taken) if wanted_taken else None
    out["apart_stops"] = round(apart, 4)
    out["same_exposure"] = apart <= SAME_STOPS
    used = exposure if out["same_exposure"] else retargeted(
        exposure, against, versus)
    out["response"] = _round(used.response)
    out["limited"] = list(used.limited)
    out["blue_gain"] = used.blue_gain
    for number, entry in sorted(group.entries.items()):
        walked = walk.frames.get(number)
        if walked is None:
            why = ("blank" if number in walk.blank else
                   "its walk prescan could not be read" if number in walk.unread
                   else "not in the walk")
            out["left_out"].append({"number": number, "why": why})
            continue
        try:
            taken = group.taken if group.kind == "look" else used.response
            assert taken is not None
            dpi = None
            if group.kind == "scan":
                dpi = ((_record(entry) or {}).get("scan") or {}).get("resolution_dpi")
            read = read_pass(entry, taken, dpi, prescan_dpi)
        except (OSError, ValueError, KeyError) as exc:
            say(f"frame {number}: {entry.name} cannot be read ({exc}); left out")
            out["left_out"].append({"number": number, "why": f"unreadable: {exc}"})
            continue
        if read.note:
            say(f"frame {number}: {read.note}")
        predicted = contact.judge(walked.stats, used)
        measured = contact.judge(read.stats, used)
        out["frames"].append({
            "number": number, "entry": entry.name,
            "walk_entry": walked.entry.name if walked.entry else None,
            "walk_headroom_scale": round(walked.stats.headroom_scale, 4),
            "walk_on_the_rail": walked.on_the_rail,
            "walk_source_clipped": _round(walked.stats.source_clipped),
            "measured_headroom_scale": round(read.headroom_scale, 4),
            "measured_on_the_rail": read.on_the_rail,
            "measured_source_clipped": _round(read.stats.source_clipped),
            "averaged_in_blocks_of": read.step,
            "predicted": verdict_row(predicted),
            "measured": verdict_row(measured),
        })
    out["summary"] = summarise(out["frames"])
    return out


def _q(values: Sequence[float], q: float) -> float | None:
    return float(np.percentile(values, q)) if len(values) else None


def summarise(frames: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Per channel the level error and the clipped fraction's, and how often
    the verdicts agree.

    The level error is predicted over measured, as a ratio and in stops, and
    is taken only where neither side was clipped (`contact.OVER_CLIPPED`):
    past the rail a level is 1.0 and says only that it got there. The clipped
    fraction's error is predicted less measured, in percentage points, over
    every place.
    """
    channels = []
    for c in range(3):
        stops, ratios, clip = [], [], []
        for f in frames:
            p, m = f["predicted"], f["measured"]
            clip.append(100.0 * (p["clipped"][c] - m["clipped"][c]))
            if (m["levels"][c] > 0 and p["clipped"][c] <= contact.OVER_CLIPPED
                    and m["clipped"][c] <= contact.OVER_CLIPPED):
                ratio = p["levels"][c] / m["levels"][c]
                ratios.append(ratio)
                stops.append(math.log2(ratio) if ratio > 0 else float("nan"))
        absolute = [abs(v) for v in stops if math.isfinite(v)]
        channels.append({
            "n": len(frames), "n_level": len(stops),
            "ratio_median": _q(ratios, 50),
            "stops_bias": _q([v for v in stops if math.isfinite(v)], 50),
            "stops_median": _q(absolute, 50), "stops_p95": _q(absolute, 95),
            "relative_median": _q([abs(r - 1.0) for r in ratios], 50),
            "relative_p95": _q([abs(r - 1.0) for r in ratios], 95),
            "clip_bias_pt": _q(clip, 50),
            "clip_median_pt": _q([abs(v) for v in clip], 50),
            "clip_p95_pt": _q([abs(v) for v in clip], 95),
        })
    agree = {}
    for key in ("over", "thin", "marked"):
        yes = sum(1 for f in frames if f["predicted"][key] == f["measured"][key])
        agree[key] = {"agree": yes, "of": len(frames)}
    return {"channels": channels, "agreement": agree}


def ladder_words(summary: dict[str, Any], name: str) -> list[str]:
    """The result in `tools/contact_ladder.py`'s words, from this group's
    numbers: its `verdict`, given the shape its `summarise` makes. A channel
    with no place where neither side clipped has no level to judge by and is
    named instead, never counted as agreeing."""
    channels = [{"level_median": ch["relative_median"] or 0.0,
                 "level_p95": ch["relative_p95"] or 0.0}
                for ch in summary["channels"]]
    bare = [CHANNELS[c] for c, ch in enumerate(summary["channels"])
            if ch["relative_median"] is None]
    if len(bare) == 3:
        return [f"{name}: no channel had a place where neither side clipped, "
                "so there is no level to say how well they agree"]
    marked = summary["agreement"]["marked"]
    lines = contact_ladder.verdict({name: {
        "channels": channels,
        "over_agreement": marked["agree"] / marked["of"] if marked["of"] else 1.0,
    }})
    if bare:
        lines.append(f"  ({', '.join(bare)}: clipped on one side or the other "
                     "everywhere, so it is not in the levels above)")
    return lines


# -- saying it ----------------------------------------------------------------


def _stops(values: Sequence[float]) -> str:
    return "/".join(f"{v:+.2f}" for v in values)


def _times(values: Sequence[float]) -> str:
    return " ".join(f"{n} x{v:.3f}" for n, v in zip("RGB", values))


def _num(value: float | None, width: int, places: int = 3,
         signed: bool = False) -> str:
    """A number right-aligned in ``width``, or dashes where there is none."""
    if value is None or not math.isfinite(value):
        return "--".rjust(width)
    return format(value, f"{'+' if signed else ''}{width}.{places}f")


def _yes(value: bool) -> str:
    return "yes" if value else "no"


def _said(text: str, indent: str = "   ", width: int = 98) -> list[str]:
    """``text`` wrapped to the report's width, each line indented."""
    return textwrap.wrap(text, width=width, initial_indent=indent,
                         subsequent_indent=indent)


def walk_lines(walk: Walk) -> list[str]:
    """What the walk is, per frame: the dimming its correction made and what
    of its metering slice the sensor had at the rail."""
    head = f"{walk.folder}: {len(walk.frames)} places judged"
    if walk.blank:
        head += f"; blank, left out: {', '.join(map(str, sorted(walk.blank)))}"
    if walk.unread:
        head += f"; unreadable: {', '.join(map(str, sorted(walk.unread)))}"
    lines = [f"walk {walk.walk_id or '(no id)'}"] + textwrap.wrap(
        head, width=98, initial_indent="  ", subsequent_indent="    ")
    lines.append(f"  {'frame':>5}  {'headroom':>8}   raw at the rail, % of the "
                 "slice      judged on")
    for number, frame in sorted(walk.frames.items()):
        s = frame.stats
        lines.append(
            f"  {number:>5}  x{s.headroom_scale:<7.3f}   "
            + "   ".join(f"{n} {100 * v:5.1f}"
                         for n, v in zip("RGB", s.source_clipped))
            + f"      {'the rail' if frame.on_the_rail else 'the corrected picture'}")
    at = [n for n, f in sorted(walk.frames.items())
          if any(v > 0 for v in f.stats.source_clipped)]
    bare = sum(1 for f in walk.frames.values() if not f.on_the_rail)
    lines += _said(
        f"{len(at)} of {len(walk.frames)} walked frames had a sample at the raw "
        "rail in the metering slice" + (f" (frames {', '.join(map(str, at))})"
                                        if at else "")
        + (f"; {bare} had no raw behind them and are judged on the corrected "
           "picture" if bare else "") + ".", indent="  ")
    return lines


_HELD = {"timer": "the timer's top", "cap": "black and white's cap",
         "floor": "blue's exposure floor"}


def group_lines(index: int, count: int, got: dict[str, Any]) -> list[str]:
    """One group as the report prints it."""
    what = "look prescans" if got["kind"] == "look" else "scans at one exposure"
    rule, overall, channels = got["decision"]
    lines = [
        "",
        f"== {what}, group {index} of {count}: {got['film']}, infrared "
        f"{'on' if got['infrared'] else 'off'} ==",
        f"   decided: rule {rule}, overall {overall:+.2f} stops, channels "
        f"{_stops(channels)} (print direction)",
        f"   sent {_times(got['sent'])}"
        + (f"; taken {_times(got['taken'])}" if got["taken"] else ""),
    ]
    if "error" in got:
        return lines + _said(got["error"])
    if got["same_exposure"]:
        lines.append("   the walk's prescans rebuild the same exposure (largest "
                     f"difference {got['apart_stops']:.3f} stops)")
    else:
        lines += _said(
            f"THE WALK'S PRESCANS DO NOT REBUILD IT: the sheet would send "
            f"{_times(got['rebuilt_sent'])}, {got['apart_stops']:.2f} stops from "
            "what was sent -- the walk was changed since, or the code has "
            "moved. Predicted at the exposure the pass was really taken at: "
            "the rebuilt response scaled by what was sent over what was "
            "rebuilt.")
    held = [f"{n} at {_HELD.get(w, w)}"
            for n, w in zip(CHANNELS, got["limited"]) if w]
    lines += _said(f"response judged at: {_times(got['response'])}"
                   + (f"; held back: {', '.join(held)}" if held else ""))
    for note in got["left_out"]:
        lines.append(f"   frame {note['number']} left out: {note['why']}")
    if not got["frames"]:
        return lines + ["   nothing to compare."]
    blocks = sorted({f["averaged_in_blocks_of"] for f in got["frames"]} - {1})
    if blocks:
        lines += _said(
            "scans read at the prescan's scale, averaged in blocks of "
            f"{', '.join(map(str, blocks))}: their clipping is a floor.")
    lines.append("")
    lines.append(f"   {'frame':>5} {'':<5}  {'level':^25}  {'clipped, % of slice':^22}"
                 f"  {'raw at rail %':^13}")
    lines.append(f"   {'':>5} {'':<5}  {'pred':>6} {'meas':>6} {'ratio':>6} {'stops':>5}"
                 f"  {'pred':>6} {'meas':>6} {'diff':>6}  {'walk':>6} {'meas':>6}")
    for f in got["frames"]:
        p, m = f["predicted"], f["measured"]
        for c in range(3):
            ratio = p["levels"][c] / m["levels"][c] if m["levels"][c] > 0 else None
            stops = math.log2(ratio) if ratio and ratio > 0 else None
            lines.append(
                f"   {f['number'] if c == 0 else '':>5} {CHANNELS[c]:<5}  "
                f"{p['levels'][c]:6.3f} {m['levels'][c]:6.3f} "
                f"{_num(ratio, 6)} {_num(stops, 5, 2, True)}"
                f"  {100 * p['clipped'][c]:6.1f} {100 * m['clipped'][c]:6.1f} "
                f"{100 * (p['clipped'][c] - m['clipped'][c]):+6.1f}"
                f"  {100 * f['walk_source_clipped'][c]:6.1f} "
                f"{100 * f['measured_source_clipped'][c]:6.1f}")
        pad = f"   {'':>5} {'':<5}  "
        lines.append(
            f"{pad}over {_yes(p['over'])}/{_yes(m['over'])}  thin "
            f"{_yes(p['thin'])}/{_yes(m['thin'])}  (predicted/measured)   "
            f"headroom: walk x{f['walk_headroom_scale']:.3f}, measured "
            f"x{f['measured_headroom_scale']:.3f}")
        if p["marked"] != m["marked"]:
            lines += textwrap.wrap(
                "DISAGREE -- predicted: " + ("; ".join(p["reasons"]) or "nothing")
                + ". Measured: " + ("; ".join(m["reasons"]) or "nothing") + ".",
                width=98, initial_indent=pad, subsequent_indent=pad)
    lines.append("")
    lines += summary_lines(got["summary"], got["frames"])
    return lines


def summary_lines(summary: dict[str, Any], frames: Sequence[dict[str, Any]]
                  ) -> list[str]:
    """The per-channel error table and the verdict agreement."""
    lines = _said(f"error, predicted against measured over {len(frames)} places "
                  "(the level only where neither side clipped, n of them)")
    lines.append(f"   {'':<6} {'n':>3}  {'ratio':>6} {'bias':>7}  {'|stops| med':>11}"
                 f" {'p95':>6}  {'clipped, points: bias':>21} {'|med|':>6} {'|p95|':>6}")
    for c, ch in enumerate(summary["channels"]):
        lines.append(
            f"   {CHANNELS[c]:<6} {ch['n_level']:>3}  {_num(ch['ratio_median'], 6)} "
            f"{_num(ch['stops_bias'], 7, 3, True)}  {_num(ch['stops_median'], 11)}"
            f" {_num(ch['stops_p95'], 6)}  {_num(ch['clip_bias_pt'], 21, 2, True)}"
            f" {_num(ch['clip_median_pt'], 6, 2)} {_num(ch['clip_p95_pt'], 6, 2)}")
    agree = summary["agreement"]
    lines.append("   verdicts agree on: " + ", ".join(
        f"{k} {v['agree']} of {v['of']}" for k, v in agree.items()))
    return lines


def report(walk: Walk, groups: Sequence[dict[str, Any]], notes: Sequence[str]
           ) -> list[str]:
    lines = [f"  note: {n}" for n in notes] + walk_lines(walk)
    counts = {"look": 0, "scan": 0}
    totals = {k: sum(1 for g in groups if g["kind"] == k) for k in counts}
    for got in groups:
        counts[got["kind"]] += 1
        lines += group_lines(counts[got["kind"]], totals[got["kind"]], got)
    lines.append("")
    for got in groups:
        if got.get("summary") and got["frames"]:
            name = (f"{got['kind']} (infrared {'on' if got['infrared'] else 'off'}, "
                    f"{_times(got['sent'])})")
            lines += ladder_words(got["summary"], name)
    return lines


def payload(walk: Walk, root: Path, groups: Sequence[dict[str, Any]],
            notes: Sequence[str]) -> dict[str, Any]:
    """What ``--json`` writes: the same numbers the report prints."""
    return {
        "strip": str(walk.folder), "library": str(root),
        "walk_id": walk.walk_id, "prescan_dpi": walk.prescan_dpi,
        "blank": sorted(walk.blank), "unread": sorted(walk.unread),
        "walk": [{"number": n, "entry": f.entry.name if f.entry else None,
                  "headroom_scale": round(f.stats.headroom_scale, 4),
                  "judged_on_the_rail": f.on_the_rail,
                  "source_clipped": _round(f.stats.source_clipped),
                  "levels": _round(f.stats.levels)}
                 for n, f in sorted(walk.frames.items())],
        "frames_with_a_sample_at_the_raw_rail": sum(
            1 for f in walk.frames.values() if any(v > 0 for v in f.stats.source_clipped)),
        "groups": list(groups), "notes": list(notes),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("strip", help="a strip's folder: rolls/<roll>/strip-NN, "
                        "or a roll from before strips")
    parser.add_argument("--library", default="library",
                        help="the library the strip's passes were filed in")
    parser.add_argument("--walk-id", default=None,
                        help="the walk the looks are of, where it is not the "
                        "survey's own (a strip walked again since)")
    parser.add_argument("--json", default=None, metavar="FILE",
                        help="also write the numbers to FILE, whose folder "
                        "must be there")
    args = parser.parse_args(argv)
    use_utf8_stdout()

    folder, root = Path(args.strip), Path(args.library)
    if not folder.is_dir():
        print(f"{folder} is not a folder: name a strip's, rolls/<roll>/strip-NN. "
              "Nothing was read and no device was opened.")
        return 1
    if library.roll_kind(folder) == "strips":
        strips = sorted(p.name for p in folder.iterdir()
                        if p.is_dir() and library.strip_number(p.name) is not None)
        print(f"{folder} is a roll of strips; name one of its strips: "
              f"{', '.join(strips) or 'none is there'}. Nothing was read.")
        return 1
    if not root.is_dir():
        print(f"{root} is not a folder: the library holding the strip's passes "
              "is needed (--library). Nothing was read and no device was opened.")
        return 1
    if args.json:
        target = Path(args.json).resolve()
        if not target.parent.is_dir():
            print(f"{target.parent} is not a folder: --json writes beside its "
                  "name and makes no folder. Nothing was read.")
            return 1
        if any(root_.resolve() in target.parents for root_ in (folder, root)):
            print(f"{target} is inside what is being read: name a file "
                  "elsewhere, so that the strip and the library are left as "
                  "they are. Nothing was read.")
            return 1

    notes: list[str] = []
    try:
        walk = read_walk(folder, root, notes.append)
    except ValueError as exc:
        print(f"{exc}. Nothing was compared and no device was opened.")
        return 1
    if args.walk_id and args.walk_id != walk.walk_id:
        notes.append(f"the looks are those of walk {args.walk_id}, the survey's "
                     f"own is {walk.walk_id or 'not named'}: their exposure is "
                     "rebuilt from the survey's prescans, which are not the "
                     "ones it was decided on if the strip was walked again")
    looks_of = args.walk_id or walk.walk_id
    groups = look_groups(root, folder, looks_of, notes.append)
    groups += scan_groups(walk, root, notes.append)
    compared = [compare_group(g, walk, walk.prescan_dpi, notes.append)
                for g in groups]
    lines = report(walk, compared, notes)
    print("\n".join(lines))
    if not compared:
        print("\nno look prescan of this walk and no frame scanned at one "
              "exposure was found in this library; nothing to compare. "
              "(Switch on \"meter all frames the same\" and press \"Prescan "
              "again at this exposure\" in the window first.)")
    if args.json:
        probing.write_json(args.json, payload(walk, root, compared, notes))
        print(f"\nwritten: {args.json}")
    return 0 if any(c.get("frames") for c in compared) else 1


if __name__ == "__main__":
    sys.exit(main())
