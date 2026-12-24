"""A stand-in scanner backed by the library, for driving the UI with no device.

Every control in the GUI -- the filmstrip, the channel switch, the progress bar,
both stop buttons -- can be exercised against real pixels this way, because the
library keeps each scan's raw bytes and correction alongside it. That is the same
reason the test suite never needs the hardware: "test the host side against
stored bytes, not against the scanner".

It is a demonstration, not a simulation. It does not model the protocol, and
nothing it reports about the device means anything. What it does model is the
*shape* of a session -- how long a pass takes, that progress arrives in batches,
that a roll yields a prescan before each frame, and that a stop lands between
frames rather than inside one.

**Pixels come from the stored raw bytes, not from the TIFF beside them.** The
TIFF is an output; `raw.bin.gz` is what the scanner actually sent, so decoding
it here runs the driver's own decode. The correction comes *last*, as it does
in `DirectScanner.scan`: the corrected picture is returned and the pixels
before it are kept in `last_pixels_raw`, which is what the session files. The
demo used to correct first and keep nothing, so the session filed corrected
pixels as raw beside a reference that corrected them a second time -- a branch
the scanner never takes, which hid the one bug of that shape it did have.
A prescan is drawn from the raw bytes too, not from the `prescan.tif` beside
them: that is the picture as it was shown, corrected when it was taken, and
serving it as a raw read filed every demo prescan as raw pixels that were not.
It is the fallback for an entry with nothing to correct, and is handed over as
the corrected picture it is.

Every pass drawn from raw pixels hands over bytes of its own: those pixels as
the index-format lines the scanner sends, in the order the carriage read
them, decoded by the driver's `decode_index`. Those, and the calibration that
describes *this* pass, are what `capture_record` gives the session -- never a
previous pass's -- so an entry the demo files re-decodes to exactly what it
holds and corrects to exactly what was shown. A pass resized or moved from
its stored picture shows each column somewhere the stored calibration did not
measure it, so it is corrected with that calibration read at the columns it
now shows (`_pass_reference`). The record says which entry it was drawn from.

It refuses what the device refuses, in the driver's own words: infrared on
black and white or Kodachrome, a corrected pass before any calibration, and a
pass wider than any reference the device will produce. A stand-in that
accepts what the hardware rejects teaches the window a shape that does not
exist. With no film in the transport every pass and every move says so, where
a transport would.

A roll is the driver's own loop, `DirectScanner.scan_roll`, run on this
stand-in: only what the film shows is the demo's.

    uv run python tools/gui.py --demo
"""
from __future__ import annotations

import inspect
import json
import os
import random
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

import numpy as np

from . import hostload, library, storage, tiff
from .direct import (
    BLUE_EXPOSURE_FLOOR,
    METER_FIXED,
    SHADING_SKIPPED_EXPLICIT,
    DirectScanner,
    blue_gain_response,
    blue_rgbi_headroom,
    exposure_was_metered,
    supports_infrared,
)
from .direction import encode_index
from .export import to_8bit
from .framing import FULL_FRAME, device_shape, dpi_of_width
from .light import light_of_pass
from .protocol import (
    BACKLASH_UNITS,
    CHANNEL_ORDER,
    DEPTH_8,
    DEPTH_16,
    INDEX_HEADER,
    ONE_PASS_COLOR,
    ONE_PASS_RGBI,
    PROTOCOL_REVISION,
    SLIDE_INIT,
    ScanParameters,
    Settings,
    _is_unity,
    say,
    units_for_param,
)
from .session import (
    _replace,
    estimate_seconds,
)
from .shading import (
    ShadingReference,
    apply_shading,
    build_width_to_loc,
    scale_exposure,
)
from .usb_transport import UsbError


def _scan_mode_defaults() -> dict[str, Any]:
    """What `DirectScanner.scan` records under ``mode`` for a pass asked for
    with its defaults: SLIDE INIT's param, whether shading analysis is
    skipped, and no byte 14 override. Its own defaults, taken, not retyped --
    only the SLIDE INIT param was, and `skip_shading` and `byte14` were
    written in here beside it, so a change to either default would have left
    every demo entry recording the old one. Read as a pass is taken, not at
    import, so the record follows the signature it names."""
    params = inspect.signature(DirectScanner.scan).parameters
    return {"byte14_override": params["byte14"].default,
            "skip_shading": bool(params["skip_shading"].default),
            "slide_init_param": int(params["slide_init_param"].default)}


#: Wall-clock is divided by this. Slow enough that the progress bar has
#: something to do and a stop lands somewhere, fast enough that trying the
#: window out is not spent waiting: a 3600 dpi infrared pass, 334 s on the
#: hardware, takes under three seconds here.
SPEED = 120.0


#: How alike two pictures must be to count as one photograph. Their middles
#: are compared as small grey grids, allowing the picture to have moved
#: sideways by up to a quarter of the frame -- which is how two scans of one
#: frame differ. Measured over both libraries here: 500 negative entries,
#: 129 photographs.
SAME_PICTURE = 0.85
SIGNATURE_ROWS, SIGNATURE_COLUMNS, SIGNATURE_REACH = 24, 48, 12


def libraries_beside(root: str | Path) -> list[Path]:
    """``root`` and every library next to it, with any nested ones.

    `library 2` beside `library`, and its `300dpi` and `600dpi` folders, which
    hold entries of their own. What a roll in the demo draws its pictures
    from, so a second roll has other photographs to show.

    Never a dot folder: the library's trash is one (`library.TRASH`), and a
    deleted entry is not a picture to show -- nor is a spool. The trash is
    two levels down besides, so no glob here reaches an entry in it.
    """
    root = Path(root)
    found: list[Path] = []
    siblings = sorted(p for p in root.parent.glob(f"{root.name} *") if p.is_dir())
    for library_dir in [root, *siblings]:
        if not library_dir.is_dir():
            continue
        if any(library_dir.glob("*/scan.json")):
            found.append(library_dir)
        for sub in sorted(p for p in library_dir.iterdir()
                          if p.is_dir() and not p.name.startswith(".")):
            if not (sub / "scan.json").exists() and any(sub.glob("*/scan.json")):
                found.append(sub)
    return found


def picture_signature(entry: Path) -> np.ndarray | None:
    """One photograph's likeness, small enough to compare hundreds of.

    The middle of the picture as a grey grid: from the entry's prescan where
    it kept one, else from its scan when that is no larger than 600 dpi.
    None where there is nothing small enough to read quickly.
    """
    source = entry / "prescan.tif"
    if not source.exists():
        try:
            record = json.loads((entry / "scan.json").read_text(encoding="utf-8"))
            if int((record.get("scan") or {}).get("resolution_dpi") or 0) > 600:
                return None
        except (OSError, ValueError, TypeError):
            return None
        source = entry / "scan.tif"
    try:
        image = tiff.read(str(source))
    except Exception:                                    # noqa: BLE001
        return None
    if image.ndim != 3 or min(image.shape[:2]) < 32:
        return None
    grey = image[..., :3].astype(np.float32).mean(axis=2)
    h, w = grey.shape
    grey = grey[h // 8: h - h // 8, w // 8: w - w // 8]
    rows = np.linspace(0, grey.shape[0] - 1, SIGNATURE_ROWS).astype(int)
    columns = np.linspace(0, grey.shape[1] - 1, SIGNATURE_COLUMNS).astype(int)
    grid = grey[np.ix_(rows, columns)]
    return grid if float(grid.std()) > 0 else None


def _film_of(entry: Path) -> str | None:
    """The film an entry's record says it holds, or None if it will not say."""
    try:
        record = json.loads((entry / "scan.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return (record.get("scan") or {}).get("film")


def _signature_key(entry: Path) -> str:
    """What a cached signature is filed under: the entry, and the very file
    `picture_signature` reads from it, as the disk last saw that file.

    By path alone, a re-filed or migrated entry -- `migrate-raw`, a prescan
    turned upright -- kept its old likeness for good, and a strip then showed
    one photograph twice or two as one.
    """
    source = entry / "prescan.tif"
    if not source.exists():
        source = entry / "scan.tif"
    try:
        stat = source.stat()
    except OSError:
        return entry.as_posix()
    return (f"{entry.as_posix()}|{source.name}|{stat.st_mtime_ns}|"
            f"{stat.st_size}")


def _signature_library(key: str) -> str:
    """The library a `_signature_key` belongs to, as `Path.as_posix` spells it.

    From the right, because the entry's own path leads the key and may hold
    anything; the three fields after it do not.
    """
    parts = key.rsplit("|", 3)
    return PurePosixPath(parts[0] if len(parts) == 4 else key).parent.as_posix()


def _windows(signature: np.ndarray) -> np.ndarray:
    """The signature's middle at every sideways shift, each normalised."""
    reach, width = SIGNATURE_REACH, SIGNATURE_COLUMNS - 2 * SIGNATURE_REACH
    out = np.stack([signature[:, reach + s: reach + s + width].ravel()
                    for s in range(-reach, reach + 1)]).astype(np.float64)
    out -= out.mean(axis=1, keepdims=True)
    norms = np.linalg.norm(out, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return out / norms


def group_pictures(signatures: Sequence[np.ndarray]) -> list[int]:
    """Which photograph each signature shows, as a group number per signature.

    Greedy, in the order given: a signature joins the first photograph whose
    middle it matches at some sideways shift, or starts a new one.
    """
    centres: list[np.ndarray] = []
    labels: list[int] = []
    for signature in signatures:
        windows = _windows(signature)
        if centres:
            scores = (np.stack(centres) @ windows.T).max(axis=1)
            best = int(scores.argmax())
            if scores[best] > SAME_PICTURE:
                labels.append(best)
                continue
        centres.append(windows[SIGNATURE_REACH])
        labels.append(len(centres) - 1)
    return labels


class _FakeTransport:
    """Just enough of `Transport` for `ScanSession.force_abort` to work on."""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _Inquiry:
    def describe(self) -> str:
        return "DEMO  MF Scanner  fw 1.70  (no scanner attached)"


class DemoScanner:
    """Serves stored library entries as though they had just been scanned."""

    def __init__(self, root: str | Path = "library", speed: float = SPEED,
                 entry: str | Path | None = None, no_film: bool = False,
                 seed: int | None = None,
                 libraries: Sequence[str | Path] | None = None,
                 cache: str | Path | None = None):
        self.root = Path(root)
        #: Where a roll after the first draws its pictures from: ``root`` and,
        #: as the window passes them, every library beside it
        #: (`libraries_beside`). Single passes keep to ``root``.
        self.libraries = [Path(p) for p in (libraries or [root])]
        #: Where each entry's picture signature is kept between sessions, so
        #: telling the photographs apart costs once rather than every launch.
        self.cache = Path(cache) if cache else None
        #: entry -> signature, filled on a thread `open` starts.
        self._signatures: dict[Path, np.ndarray] = {}
        self._signing: threading.Thread | None = None
        #: The entry chosen for each film, so a prescan and the scan after it
        #: show one picture rather than two.
        #: An empty transport. The film is what a demo cannot have when it
        #: is showing a walk from disk, and saying so here rather than in
        #: the window keeps the whole path between the sheet and the hold
        #: loop running.
        self._no_film = bool(no_film)
        self._by_film: dict[str, Path | None] = {}
        #: And where no entry of the film is found, the stored picture (or
        #: test card) chosen in its place, for the same reason: handed out
        #: round-robin per call, a frame's prescan, its metering probes and its
        #: scan were each a different photograph.
        self._fallbacks: dict[Any, Path | int] = {}
        #: The film of the roll in progress, or None outside one. While it is
        #: set, each frame shows the strip's entry for where the film is,
        #: overriding the per-film choice above. A roll is the one place
        #: showing a single picture is wrong: a strip of one picture repeated
        #: is a contact sheet nobody can read, where a wrong pick looks exactly
        #: like a right one. Chosen by position, so a frame's prescan, its
        #: metering and its scan are one photograph, which is what the fixed
        #: pair is for.
        self._rolling: str | None = None
        #: The film a scan is metering for. The driver's probes are `scan`
        #: calls with no film -- on the device that changes nothing, and here
        #: it would change the picture.
        self._metering: str | None = None
        #: The last entry decoded, so a frame's metering probes and its scan
        #: decode it once rather than once each.
        self._decoded: tuple[Path, dict[str, Any]] | None = None
        #: The strip in the transport, per film: one entry per frame, frame N
        #: showing entry N. What a roll walks. See `_next_strip`.
        self._strips: dict[str, list[Path]] = {}
        #: The films whose first strip has been replaced (`_next_strip`):
        #: only the first has a blank place (`BLANK_POSITION`).
        self._relaid: set[str] = set()
        #: Every entry that kept a prescan in ``root``, per film -- what the
        #: first strip is -- and the entries strips have shown this session.
        self._pools: dict[str, list[Path]] = {}
        self._shown: dict[str, set[Path]] = {}
        #: Rolls run this session, per film. The first of a film walks its
        #: strip as it always has; each one after it started from the Roll
        #: button gets a new strip. Counted across films, the first roll of
        #: a second film laid a new strip at once, and its first strip --
        #: and the blank place on it (`BLANK_POSITION`) -- was never shown.
        self._rolls: dict[str, int] = {}
        #: The roll `scan_roll` has been asked for and `_begin_roll` has not
        #: yet counted: its film, and whether it reads a new strip.
        self._starting: tuple[str, bool] | None = None
        #: Lays each new strip. Seeded only where a test wants it repeatable.
        self._rng = random.Random(seed)
        #: The bytes and calibration behind the last pass, and nothing older:
        #: emptied as each pass starts and filled by :meth:`_take`, handed to
        #: the session by :meth:`capture_record`.
        self._capture: dict[str, Any] = {
            "reference": None, "ccd_mask": None, "raw": None, "raw_layout": None,
        }
        #: What shape the device produces at each resolution, read from the
        #: library rather than derived. See :meth:`_shape_for`.
        self._shapes: dict[int, tuple[int, int] | None] = {}
        #: The one entry this demo is showing, when it found a good pair. Its
        #: prescan answers a prescan and its scan answers a scan, so the two
        #: are the same picture -- which is what makes the filmstrip's
        #: "the scan replaces its prescan" behaviour visible at all.
        self.pair: Path | None = Path(entry) if entry else None
        #: The entry `--demo-entry` named, which a pass of its own film is
        #: drawn from. It used to be only the last fallback, so in any library
        #: with a raw-byte entry of that film it was never shown -- while the
        #: log said it was.
        self._asked: Path | None = Path(entry) if entry else None
        self.speed = max(1.0, speed)
        #: Where the film sits, in units from where this frame started,
        #: logged and recorded (`demo_fit`). The picture does not follow it:
        #: the store holds no film beyond the aperture, and every pixel a pass
        #: hands over is a stored one (`_fit`). So an aim or a hold measures
        #: no movement here and says so, as it would on a transport that
        #: slipped.
        self._film_units = 0.0
        #: How the last pass was drawn from its source, for its record.
        self._fitted: dict[str, Any] = {}
        #: Backlash, as the transport really has it: after a direction change
        #: the gear train takes up `BACKLASH_UNITS` of slack before the film
        #: follows. `_last_way` is the way the train is loaded -- forward after
        #: a whole-frame advance, which is how a roll enters every frame -- and
        #: `_slack_units` what is still to be taken up that way. Modelled
        #: because it is the reason the hold loop iterates at all.
        self._slack_units = 0.0
        self._last_way = 0
        #: One frame per strip whose transport slips, so `not_converged` and
        #: the end-of-roll warning can be seen rather than taken on trust.
        #: Keyed on where the film is, and only inside a roll.
        self._slipping_index = 2
        self.t = _FakeTransport()
        self.log_hook: Any = None
        self.progress_hook: Any = None
        self.shading = None
        self.ccd_mask = None
        self.last_raw = None
        self.last_raw_layout = None
        #: The last pass's pixels before correction, and its meta: the same
        #: contract as the real one's. Set on every pass, so neither is ever a
        #: leftover -- `ScanSession` files `last_pixels_raw`, and a roll copies
        #: it onto the frame as the pass happens.
        self.last_pixels_raw: np.ndarray | None = None
        self.last_scan_meta: dict[str, Any] | None = None
        #: What the last metering measured, left by the driver's own
        #: `auto_exposure` for the scan that asked for it.
        self.last_metering: dict[str, Any] | None = None
        #: Where this pretend carriage waits between passes. A pass that
        #: starts at the far end is read bottom-up and ends at home; one that
        #: starts at home is read top-down and stays at the far end when its
        #: byte-14 bit 0 is set -- `DirectScanner.byte14_for`, not a copy.
        #: That is the documented mechanism and nothing more: the hardware
        #: sometimes goes home between passes for reasons not known, so the
        #: demo reads bottom-up at least as often as the scanner does, never
        #: less, which is the useful direction for an exercise.
        self._carriage_far = False
        self._inquiry = _Inquiry()
        self._entries: list[Path] = []
        self._next = 0
        self._position = 0

    # -- lifecycle ---------------------------------------------------------

    def open(self) -> DemoScanner:
        self._entries = sorted(
            p.parent for p in self.root.glob("*/scan.json")
        ) if self.root.exists() else []
        # Off the thread that answers the window: reading every library's
        # pictures takes a while the first time, and only a second roll needs
        # them.
        self._signing = threading.Thread(target=self._sign_pictures, daemon=True,
                                         name="demo-pictures")
        self._signing.start()
        if self.pair is None:
            self.pair = best_pair(self.root)
        if self.pair is not None:
            self._log(f"demo mode: showing {self.pair.name}")
            self._log("a prescan and a scan are drawn from the one entry "
                      "-- the same picture, as if you had just taken both")
        elif self._entries:
            self._log(f"demo mode: {len(self._entries)} stored entries to draw on")
        walkable = len(sorted(self.root.glob("*/prescan.tif")))
        if walkable:
            self._log(f"a roll walks {walkable} different stored pictures, so a "
                      "contact sheet has something to choose between")
        else:
            self._log("no library entries found; showing generated frames instead")
        return self

    def close(self) -> None:
        self.t.close()
        self._decoded = None

    def __enter__(self) -> DemoScanner:
        return self.open()

    def __exit__(self, *exc: object) -> None:
        self.close()

    def inquiry(self, refresh: bool = False) -> _Inquiry:
        return self._inquiry

    #: Where this pretend strip ends: thirty-eight frames, 0 to 37 on the
    #: counter -- a whole 35 mm roll, as Stefan asked, where it used to be the
    #: seventeen of `full_17_strip`. Each frame is a library prescan
    #: (`_pool_for`: 41 on this machine, so a roll repeats none of them), and
    #: 37 stays inside what the driver believes a strip can reach
    #: (`DirectScanner.LAST_PLAUSIBLE_POSITION`, 39). A fact about the film
    #: being pretended, not about the driver, so it is the demo's own number.
    LAST_POSITION = 37

    #: One place of the session's first strip of each film holds no picture
    #: -- a missed shot, unexposed film: frame 21, counter 20 -- so a roll
    #: or walk through it reaches the driver's skip-a-blank path, which
    #: nothing else in the demo could (Stefan's "blank-frame" decision,
    #: 2026-10-13). The input only: the driver's own loop decides what a
    #: blank is and what follows. A strip laid after it has none.
    BLANK_POSITION = 20

    def wait_warm(self, timeout: float = 300.0, poll: float = 5.0) -> None:
        """Answered, because `session.seek` asks it of the real one first.

        There is no lamp here to wait for, so it returns at once -- which is
        also what the real one does once the lamp is warm. The seek above the
        seam calls it on whatever stands at the seam, with no branch for the
        demo, so the demo runs the same seek the scanner does.
        """

    def position(self) -> int | None:
        """Where the film is, or None where the real one would not say.

        The real one answers None rather than raise when READ STATE fails,
        and its callers have a branch for that. The failure this stand-in can
        have is its transport closed under it -- a force abort -- and there
        the real read fails too, so this says nothing either.
        """
        if self.t.closed:
            return None
        return self._position

    def advance(self, steps: int = 1, timeout: float = 30.0, poll: float = 0.5):
        self._need_film("advance")
        self._moves_left_behind(then=DirectScanner.ADVANCED,
                                from_position=self._position)
        self._work(7.0)
        if self._position >= self.LAST_POSITION:         # a strip runs out
            self._log("no advance: treating that as the end of the film")
            return None
        self._position += steps
        self._loaded(1)
        if self._rolling is not None:
            self._new_frame()
        self._log(f"advanced to position {self._position}")
        return self._position

    def _new_frame(self) -> None:
        """A roll's next frame starts where the advance left it.

        The offset an operator asked for is what the hold loop then puts in;
        carrying the last frame's over would hand it a frame already moved.
        The way the gear train is loaded is *not* forgotten: that is what the
        advance left, and resetting it here meant a frame's first backward
        move never met the backlash the driver's hold loop is written around.
        """
        self._film_units = 0.0

    def _loaded(self, way: int) -> None:
        """A whole-frame move leaves the train loaded its way, slack taken up."""
        self._last_way = way
        self._slack_units = 0.0

    def retreat(self, steps: int = 1, timeout: float = 30.0, poll: float = 0.5):
        self._need_film("wind back")
        self._moves_left_behind(then=DirectScanner.WENT_BACK,
                                from_position=self._position)
        self._work(7.0)
        if self._position <= 0:
            self._log("no movement: already at the first frame")
            return None
        self._position = max(0, self._position - steps)
        self._loaded(-1)
        self._log(f"went back to position {self._position}")
        return self._position

    def slide(self, action: int = SLIDE_INIT, param: int = 0x16,
              value: int = 0) -> None:
        """The command the driver's `nudge_units` sends, moving the simulated
        film.

        `nudge_units` itself is the driver's, bound below: which `param` a distance
        becomes, what it reports and where the cap falls are all its own. It
        used to be retyped here, and it went stale exactly as that arrangement
        always does -- it kept `param` capped at 8 and a ramp of 1.57 units
        after the driver moved to 87 and 1.84, so a frame set 38 units out
        held in one command on the hardware and came back `not_converged` in
        the demo. Only what the film then does is the demo's.

        A sub-frame move (action 0 forward, 1 back) delivers what the
        transport's law says a command of that `param` delivers, less any
        backlash still to be taken up, and nothing at all on the one frame
        whose transport slips. Nothing else here sends this: whole frames are
        `advance` and `retreat`.
        """
        self._need_film("move")
        if action not in (0x00, 0x01):
            raise NotImplementedError(
                f"the demo's transport only moves sub-frame (SLIDE 00/01), "
                f"not SLIDE {action:#04x}")
        way = 1 if action == 0x00 else -1
        asked = units_for_param(param)
        if self._last_way and way != self._last_way:
            self._slack_units = self.BACKLASH_UNITS
        self._last_way = way
        if (self._rolling is not None
                and self._position == self._slipping_index):
            # A frame whose transport slips. The command is accepted and
            # reports normally -- which is exactly what makes it worth
            # simulating, because that is how the real one fails too.
            delivered = 0.0
            self._log("slide sub-frame: commanded, and the film did not move")
        else:
            taken = min(asked, self._slack_units)
            self._slack_units -= taken
            delivered = asked - taken
            if taken:
                self._log(f"slide sub-frame: backlash took "
                          f"{say(taken, signed=False)}")
        self._film_units += delivered * way
        self._log(f"slide sub-frame: {say(asked * way)} (param {param}), "
                  f"film now {say(self._film_units)}")
        self._work(1.5)

    def capture_record(self) -> dict[str, Any]:
        """The bytes and calibration behind the last pass, as the real one does.

        This pass's, and no other's. It is emptied as every pass starts, so a
        prescan served from a stored `prescan.tif` -- which has no bytes and
        no calibration of its own -- hands over none, where it used to hand
        over whatever the previous decode had left. What the session files
        from a raw read re-decodes and corrects like any other entry; what it
        files from a stored `prescan.tif` is labelled corrected, and is.
        """
        return dict(self._capture)

    # -- the parts the session calls --------------------------------------

    #: What a demo calibration leaves where the driver caches its reference.
    #: Not a reference -- this calibration measured nothing -- but the record
    #: that one ran, so "reuse" finds it as it finds the driver's. The
    #: driver's `load_shading` refuses it loudly rather than correcting with
    #: it, should a real session ever be pointed here.
    CACHE_MARK = "a demo calibration: not a shading reference"

    def ensure_shading(self, path: Any, reuse: bool = False, skip: bool = False) -> dict:
        """The driver's decision, at the calibration's cost.

        Reuse loads only where a cached reference exists, as the driver's
        does; otherwise it measures, three or four minutes on the hardware.
        This answered "loaded" in a second whatever was on disk, so the
        fallback an operator meets when the cache has gone never showed.

        And a measurement leaves the cache behind, as the driver's does. It
        wrote nothing, so every later "reuse" -- and the window's own "is
        there a cached one?" -- found none and measured again. What is found
        is read, as the driver reads it: the demo's own mark, or a reference
        that loads; anything else fails the way the driver's load would.

        A measurement reaches for the transport, so an empty one refuses it
        like any other pass or move. The calibration frame is below the film,
        but the vendor only ever calibrates with the film in, and calibrating
        an empty transport once preceded a wedge -- and under `--look-only`
        the only way here was to tick "the film is in the transport", which
        was false, and be thanked for it. Loading a cache touches nothing.
        """
        if skip:
            return {"action": "skipped", "reference": None, "path": None,
                    "summary": "shading off (demo)"}
        if reuse and path is not None and Path(path).exists():
            if not self._marked(Path(path)):
                ShadingReference.load(Path(path))
            self._work(1.0)
            self._calibrated = True
            # Said with every pass it corrects, as the driver says it.
            self._shading_origin = {
                "action": "loaded", "path": str(path), "demo": True,
                "loaded_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                            time.gmtime())}
            return {"action": "loaded", "path": Path(path),
                    "summary": f"shading loaded from {path} (demo)"}
        self._need_film(
            "calibrate against: the vendor only ever calibrates with the film "
            "in, and calibrating an empty transport once preceded a wedge")
        self._work(210.0)
        self._calibrated = True
        self._shading_origin = {
            "action": "calibrated", "demo": True,
            "measured_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        saved = self._mark(path)
        return {"action": "calibrated", "path": saved,
                "summary": "shading calibrated (demo)"
                           + (f", saved {saved}" if saved else ", not cached")}

    def scan_path_blocker(self) -> str | None:
        """The driver's answer to "can a scan-path correction be measured?",
        which here is no: every picture this stand-in serves is a stored
        frame of film, and the measurement needs a pass through an empty
        transport, which it has none of. Said before anything moves, and the
        job fails as any does (`ScanSession._measure_scan_path`); no control
        is greyed for it."""
        return ("the demo has no empty transport to measure: every picture "
                "it serves is a stored frame of film, and the scan-path "
                "correction is measured from a pass with the film out -- "
                "on the real scanner")

    def _marked(self, path: Path) -> bool:
        """Whether ``path`` is what `_mark` writes."""
        try:
            with np.load(path) as data:
                return str(data["demo"]) == self.CACHE_MARK
        except Exception:                                # noqa: BLE001
            return False

    def _mark(self, path: Any) -> Path | None:
        """Leave the cache a calibration leaves: beside, then over, as the
        driver's `save_shading` writes it. Never over a real reference -- the
        demo measured nothing that could replace one."""
        if path is None:
            return None
        path = Path(path)
        if path.exists() and not self._marked(path):
            self._log(f"left {path} as it was: a reference this demo did not "
                      "write, and nothing it measured could replace")
            return None
        temp = None
        try:
            # The driver's rule for the reference's folder, not a copy of it:
            # its last folder at most, never the ones above (`storage`).
            storage.make_root(path.parent)
            handle, name = tempfile.mkstemp(dir=path.parent,
                                            prefix=f".{path.stem}.",
                                            suffix=".part")
            temp = Path(name)
            with os.fdopen(handle, "wb") as fh:
                np.savez(fh, demo=np.array(self.CACHE_MARK))
            _replace(temp, path)
        except OSError as exc:
            if temp is not None:
                temp.unlink(missing_ok=True)
            self._log(f"could not cache the demo calibration at {path} "
                      f"({exc}); it is still in force for this session")
            return None
        return path

    def _refuse_uncalibrated(self, shading: bool) -> None:
        """Refuse a corrected pass before any calibration, as the real one does.

        The real scanner used to calibrate inside such a pass; it now refuses
        it, and so does this -- with its words, not a copy of them.
        """
        if shading and not getattr(self, "_calibrated", False):
            raise DirectScanner.uncalibrated()

    def _refuse(self, resolution: int, frame: Any, shading: bool) -> None:
        """Refuse a corrected pass wherever the real one would, before it.

        The driver's own tests and words, in its order: a pass wider than any
        reference the device will produce (`correctable_at`), then one this
        session has not calibrated for. The demo used to take 7200 dpi,
        resize a stored picture to it and file a roll the scanner refuses
        frame by frame -- after the calibration and metering had been spent.
        """
        if shading and not DirectScanner.correctable_at(resolution, frame):
            raise DirectScanner.uncorrectable(resolution, frame)
        self._refuse_uncalibrated(shading)

    #: What READ GAIN/OFFSET answers on this device, whatever was written: a
    #: fixed reference rather than a readback -- across 17 responses in the
    #: strip capture only the live offsets ever moved. The driver meters every
    #: scale against it, and reads its exposures as the timer's ceilings, so
    #: these are the device's own numbers rather than round ones. Its
    #: exposure is the driver's `BASE_EXPOSURE`, taken from there and never
    #: retyped: the window forecasts a manual factor on that one.
    DEVICE_SETTINGS = Settings(exposure=list(DirectScanner.BASE_EXPOSURE),
                               gain=[40, 33, 21, 25], offset=[12, 10, 28, 10])

    def get_gain_offset(self) -> Settings:
        return self.DEVICE_SETTINGS.scaled(1.0)

    def set_gain_offset(self, settings: Settings, infrared: bool = False) -> None:
        """Accepted and forgotten, as the device forgets it across a sequence.

        What a pass was asked for reaches `_take` through `scan`'s own
        arguments, which is how the driver hands it over as well
        (`_exposure_of`).
        """

    def auto_exposure(self, *args: Any, film: str = "negative",
                      **kw: Any) -> list[float]:
        """The driver's own metering, run on this stand-in's passes.

        Its probes are passes here as they are on the device, so a metered
        scan or roll costs what metering costs and files what metering
        measured. They are sent as `scan` calls with no film -- which on the
        device changes nothing, and here would change the picture -- so they
        are held to the film being metered. A stored picture is the film as
        the device sees it at its base exposure, and a probe asking for a
        scale sees it scaled (`_exposure_of`), so the levels it measures
        follow the scale and metering converges as it does on the device.
        """
        held, self._metering = self._metering, film
        try:
            return self._drivers_metering(*args, film=film, **kw)
        finally:
            self._metering = held

    def prescan(
        self, resolution: int = 300, frame: Any = None, keep_raw: bool = False,
        film: str = "negative", shading: bool = True,
        exposure_scale: Any = 1.0, depth: int = DEPTH_8,
        metering: dict[str, Any] | None = None,
    ) -> tuple[np.ndarray, ScanParameters]:
        """A framing pass, as the real one takes it: RGB, 8-bit, whole window.

        At the resolution asked for, which a roll's `prescan_resolution`
        now reaches; corrected unless ``shading=False``; and refused, like a
        scan, where there is no film in the transport. An 8-bit pass comes
        back 8-bit, whatever the stored picture was.

        ``exposure_scale``, ``depth`` and ``metering`` are the driver's, for
        the contact sheet's look prescan: the pass at an exposure and depth
        of its own, with the record that says so. Set, the pass is exposed
        as `scan` exposes one (`_exposure_of`: the stored picture at the
        device's base, scaled by what is sent over it); unset -- every other
        framing pass -- it is the stored picture as it always was.
        """
        frame = frame or FULL_FRAME
        # The driver's refusals, then the transport's, in that order: the
        # real one refuses an uncalibrated pass before a command reaches the
        # transport, so an empty transport is never asked.
        self._refuse(resolution, frame, shading)
        self._need_film("prescan")
        self._forget_last_pass()
        self._refuse_unsized(resolution)
        started_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        started = time.monotonic()
        # The host's work beside the pass, read as the driver reads it: the
        # ledger sits above the transport, so this is the real thing.
        load_since = hostload.now()
        # A framing pass is RGB, always: the real one sets passes=0x80 and
        # 8-bit, so a four-channel prescan is a shape the window would never
        # see from the device.
        source = self._stored("prescan", film, 3)
        self._work(estimate_seconds(resolution, False),
                   lines=self._lines_read(source, resolution, channels=3))
        bits = 8 if depth == DEPTH_8 else 16
        looking = not _is_unity(exposure_scale) or metering is not None
        settings = (self.pass_settings(self.get_gain_offset(), exposure_scale,
                                       metering) if looking else None)
        image, meta = self._take(
            "prescan", film, resolution, channels=3, depth=bits,
            shading=shading, keep_raw=keep_raw, passes=ONE_PASS_COLOR,
            source=source,
            exposure=(self._exposure_of(exposure_scale, settings, metering,
                                        film, 3, source)
                      if settings is not None else None))
        meta.update(self._settings_meta(
                        exposure_scale if looking else 1.0,
                        metered=exposure_was_metered(False, metering),
                        fast=False, settings=settings),
                    resolution_dpi=resolution, film=film, depth=bits,
                    frame=list(frame), started_utc=started_utc,
                    duration_s=round(time.monotonic() - started, 1),
                    host_load=hostload.during(load_since))
        self._moves_into(meta)
        if metering is not None:
            # As `scan` records a record handed in, marked for the reason it
            # marks one: the stand-in's pass is not film.
            meta["metering"] = dict(metering, simulated=True)
        self._says_light(meta, infrared=False)
        self.last_scan_meta = dict(meta)
        return image, ScanParameters(
            width=meta["width"], lines=meta["height"],
            bytes_per_line=meta["bytes_per_line"], filter_offset1=0,
            filter_offset2=0, available_lines=0)

    def _says_light(self, meta: dict[str, Any], infrared: bool) -> None:
        """This pass's light, worked out as the driver works it out, from what
        this pass was fed: its reference and its correction's report. A stored
        picture corrected when it was kept has neither, and says none."""
        meta["light"] = light_of_pass(
            self._capture["reference"], meta.get("exposure_scale"),
            meta.get("shading"), infrared=infrared, gain=meta.get("gain"),
            metering=meta.get("metering"))

    def _read_as_carriage(self, raw: np.ndarray, passes: int, keep_raw: bool
                          ) -> tuple[np.ndarray, dict[str, Any]]:
        """This pass, handed over the way the scanner would hand it over.

        Encoded as index-format lines in the order the carriage reads them --
        bottom-up when it starts at the far end -- and decoded by the driver's
        own `decode_index`, which turns it upright and says which way it came.
        Those lines are this pass's bytes, kept as `last_raw` when the pass
        keeps its bytes, as the real one keeps them: so what is filed decodes
        to exactly what is held, and its record agrees with its bytes
        whichever way it was read. Stored bytes used to be reversed instead,
        which disagreed with the record wherever the stored pass had itself
        been read bottom-up.
        """
        reversed_now = self._carriage_far
        lines, width, channels = raw.shape
        per_line = width * raw.dtype.itemsize
        params = ScanParameters(
            width=width, lines=lines, bytes_per_line=per_line,
            filter_offset1=0, filter_offset2=0, available_lines=0)
        blob = encode_index(raw, reversed=reversed_now)
        upright, direction = DirectScanner.decode_index(blob, params, channels)
        upright = upright.reshape(raw.shape).astype(raw.dtype, copy=False)
        if keep_raw:
            self.last_raw = blob
            self.last_raw_layout = {
                "format": "index",
                "bytes_per_line": per_line,
                "line_stride": per_line + INDEX_HEADER,
                "index_header": INDEX_HEADER,
                "width": width,
                "lines": lines,
                "channels": channels,
                "byte_order": "little",
                "lines_received": len(blob) // (per_line + INDEX_HEADER),
            }
        if reversed_now:
            self._log("the carriage started at the far end: read bottom-up, "
                      "turned upright")
            self._carriage_far = False
        else:
            self._carriage_far = bool(DirectScanner.byte14_for(passes) & 1)
        return upright, {
            "read_direction": direction.as_record(),
            "carriage_state": {"far_end": reversed_now, "stale": False,
                               "modelled": True},
        }

    def scan(
        self,
        resolution: int = 300,
        infrared: bool = True,
        film: str = "negative",
        auto_exposure: bool = False,
        exposure_scale: Any = 1.0,
        shading: bool = True,
        frame: Any = None,
        keep_raw: bool = False,
        fast_infrared: bool = True,
        depth: int = DEPTH_16,
        metering: dict[str, Any] | None = None,
        should_stop: Callable[[], bool] | None = None,
        **kw: Any,
    ) -> tuple[np.ndarray, dict[str, Any]]:
        """A pass, as the driver's `scan` takes one, from the stored film.

        Its defaults are the driver's -- 300 dpi, 16 bits -- and ``depth`` is
        honoured: it was swallowed with the rest of ``**kw``, so a caller
        asking for 8 bits got 16, and the default resolution was 1800 where
        the driver's is 300. What else ``**kw`` takes (``advance``,
        ``byte14``) the stand-in still ignores; no caller above the seam
        passes them.
        """
        bits = 8 if depth == DEPTH_8 else 16
        if infrared and not supports_infrared(film):
            # The demo refuses exactly what the driver refuses, in its words.
            # A stand-in that accepts a combination the driver will not is
            # worse than no stand-in: it teaches the window a shape that does
            # not exist.
            raise DirectScanner.infrared_blind(film)
        frame = frame or FULL_FRAME
        # The driver's refusals before the transport's, as in `prescan`.
        self._refuse(resolution, frame, shading)
        self._need_film("scan")
        if auto_exposure:
            self._log(f"auto-exposure: probing in RGB (scan is "
                      f"{'RGBI' if infrared else 'RGB'})")
            target = kw.get("exposure_target")
            # The stop too, which the driver's metering asks before each
            # probe as its `scan` has it ask: a stop during the demo's
            # metering went on through every round.
            exposure_scale = self.auto_exposure(
                **({"target": target} if target is not None else {}),
                infrared=infrared, film=film, shading=shading,
                should_stop=should_stop)
            self._log(f"auto-exposure: {[round(v, 3) for v in exposure_scale]}")
        # Where the driver asks, and in its words: swallowed with the rest
        # of ``**kw``, a stop asked during metering ran the pass anyway.
        self._stop_before_pass(should_stop, metered=auto_exposure)
        self._forget_last_pass()
        # As `DirectScanner.scan` orders it: metered, last pass cleared, then
        # MODE SELECT, which is where a resolution nothing sized is refused.
        self._refuse_unsized(resolution)
        started_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        started = time.monotonic()
        # The host's work beside the pass, read as the driver reads it: the
        # ledger sits above the transport, so this is the real thing.
        load_since = hostload.now()
        fast = bool(fast_infrared and infrared)
        # Four planes whenever infrared was asked for, as the device sends:
        # an RGBI request used to come back three wide from an RGB entry.
        planes = 4 if infrared else 3
        source = self._stored("scan", film, planes)
        self._work(
            estimate_seconds(resolution, infrared, fast),
            lines=self._lines_read(source, resolution, channels=planes),
        )
        # As the driver's `scan` has it: the record handed in, or the one this
        # pass's own metering just left.
        record = (metering if metering is not None
                  else (self.last_metering if auto_exposure else None))
        settings = self.pass_settings(self.get_gain_offset(), exposure_scale,
                                      record)
        image, meta = self._take(
            "scan", film, resolution, channels=planes,
            depth=bits, shading=shading, keep_raw=keep_raw,
            passes=ONE_PASS_RGBI if infrared else ONE_PASS_COLOR,
            source=source,
            exposure=self._exposure_of(exposure_scale, settings, record,
                                       film, planes, source))
        meta.update(self._settings_meta(
                        exposure_scale,
                        metered=exposure_was_metered(auto_exposure, metering),
                        fast=fast, settings=settings),
                    resolution_dpi=resolution, film=film, depth=bits,
                    frame=list(frame), started_utc=started_utc,
                    duration_s=round(time.monotonic() - started, 1),
                    host_load=hostload.during(load_since))
        self._moves_into(meta)
        # Only for a scan that did its own metering, as on the real one --
        # and marked: these are metered on a stored picture that answers the
        # scale by a model (`_exposure_of`), not on film, so what it converged
        # on is the stand-in's. Filed unmarked, that read as the device's.
        if auto_exposure and self.last_metering is not None:
            meta["metering"] = dict(self.last_metering, simulated=True)
        elif metering is not None:
            # Metered by the caller -- the roll -- as the driver's `scan`
            # takes it, and marked for the same reason.
            meta["metering"] = dict(metering, simulated=True)
        self._says_light(meta, infrared=infrared)
        self.last_scan_meta = dict(meta)
        return image, meta

    def scan_roll(
        self,
        frames: int | None = None,
        resolution: int = 1800,
        infrared: bool = True,
        film: str = "negative",
        only: tuple[int, ...] | None = None,
        first_index: int = 0,
        **kw: Any,
    ):
        """The roll, walked by the driver's own loop on this stand-in's film.

        `DirectScanner.scan_roll` itself, with this stand-in where the scanner
        would be: its per-frame failures and `max_failures`, its end on a
        blank frame, its `prescan_resolution`, its metering, the stop it hands
        the hold and aim loops, and the frames it yields. The demo kept a loop
        of its own that borrowed the driver's decisions one at a time, and it
        had drifted in the parts it had not borrowed: one failed frame ended
        the roll, it prescanned at 300 dpi whatever was asked, and it logged
        every machine proposal as the operator's.

        What is the demo's own is the film. A roll from the Roll button reads
        a strip of its own; a roll scanning frames chosen on the contact sheet
        scans the strip that was walked, or the positions set there would be
        for other pictures. So does one that starts further along than frame
        1: that is more of the strip in the transport -- a walk of 11 to the
        end after one of 1 to 10, added to the same sheet -- and a new strip
        would put other pictures there. An empty transport refuses a roll
        before anything moves.

        The roll is counted, and a new strip laid, at its first pass
        (`_begin_roll`), not here: the driver's loop makes its own refusals
        on its first step, and a roll it refuses has walked nothing.
        """
        self._need_film("roll")
        self._starting = (film, only is None and first_index == 0)
        self._rolling = film
        self._new_frame()
        try:
            yield from self._drivers_roll(
                frames=frames, resolution=resolution, infrared=infrared,
                film=film, only=only, first_index=first_index, **kw)
        finally:
            # Outside a roll again, so a single pass shows its own film rather
            # than the last frame's, and a manual nudge from the window is not
            # mistaken for the slipping frame.
            self._rolling = None
            self._starting = None

    def _begin_roll(self) -> None:
        """Count the roll in progress, and lay its strip, at its first pass.

        Not as `scan_roll` is called. The driver's loop refuses infrared on
        film blind to it, an unknown film or an unknown meter mode on its
        first step, before any pass -- and a roll it refused used to have
        laid a strip and been counted already. The roll after the operator
        fixed his settings then showed a third set of pictures rather than
        the second, and frames chosen on the sheet were scanned from a strip
        nobody had walked. A roll that ends before its first pass for any
        reason -- an empty choice, a stop -- walked nothing either.
        """
        if self._starting is None:
            return
        film, fresh = self._starting
        self._starting = None
        if fresh and self._rolls.get(film):
            self._next_strip(film)
        self._rolls[film] = self._rolls.get(film, 0) + 1

    #: The real loop, run against the simulated film above rather than
    #: reimplemented. It only needs `nudge_units`, `prescan` and `_log`, all of
    #: which this class has -- so the demo exercises the correlation, the
    #: decision table, the move cap, the refused reversal and the direction
    #: check as the scanner would, instead of a hand-written imitation that
    #: cannot disagree with it.
    _hold_to_approved = DirectScanner._hold_to_approved
    _hold_loop = DirectScanner._hold_loop
    #: The roll and the metering, taken the same way: `scan_roll` and
    #: `auto_exposure` above are these, with only the film chosen around them.
    _drivers_roll = DirectScanner.scan_roll
    _drivers_metering = DirectScanner.auto_exposure
    #: What a pass writes to GAIN/OFFSET, as the driver decides it: the
    #: reference with its exposure scaled and blue's gain lowered where the
    #: metering record says. `_exposure_of` reads the stored picture's
    #: exposure off it.
    pass_settings = DirectScanner.pass_settings
    #: Same argument as the lines above, for the same reason: the demo runs the
    #: real ensemble and the real aiming loop, so a change that breaks either
    #: shows up with no scanner on the bus.
    _aim_frame = DirectScanner._aim_frame
    _rejudge_for = DirectScanner._rejudge_for
    #: The sub-frame move, whole: this class has only the `slide` it sends.
    nudge_units = DirectScanner.nudge_units
    #: A slide's RGB pass beside its RGBI one, taken through this class's own
    #: `scan` as the driver takes it through its own: the window's single
    #: scan calls it, and the borrowed roll above does.
    colour_pass = DirectScanner.colour_pass
    colour_pass_exposure = staticmethod(DirectScanner.colour_pass_exposure)
    wants_colour_pass = staticmethod(DirectScanner.wants_colour_pass)
    #: The check a scan's reference is held to, whole. The stand-in's
    #: references carry no calibration log, so it finds nothing to compare
    #: and lets every scan through -- through the driver's own decision.
    reference_mismatch = DirectScanner.reference_mismatch
    reference_settings = DirectScanner.reference_settings
    _reference_settings: dict[str, list[int]] | None = None
    #: And what it keeps of each move for the next pass's record, which this
    #: class's own `scan` and `prescan` then take as the driver's does.
    move_record = staticmethod(DirectScanner.move_record)
    _moves_since_pass = DirectScanner._moves_since_pass
    #: And the one being sent, which a hold or an aim that failed with it
    #: records as the driver's does.
    _move_in_flight = DirectScanner._move_in_flight
    _take_moves = DirectScanner._take_moves
    _moves_left = DirectScanner._moves_left

    def _moves_into(self, meta: dict[str, Any]) -> None:
        """This pass's moves into its meta, through the driver's
        `_take_moves`, as the driver's `scan` puts them: the borrowed loops'
        role taken and cleared as the driver takes it, so a metering probe's
        leaves what a whole-frame move left behind for the pass after."""
        role, self._pass_role = self._pass_role, None
        meta["moves_before"], left = self._take_moves(role)
        if left:
            meta["moves_left_behind"] = left
    #: A whole-frame move leaves them behind, as the driver's does.
    _moves_left_behind = DirectScanner._moves_left_behind
    _stop_before_pass = staticmethod(DirectScanner._stop_before_pass)
    #: The slack a reversal takes up before the film follows: the measured
    #: `protocol.BACKLASH_UNITS`, bound rather than copied, in the units this
    #: pretend film moves in. It was `BACKLASH_COMMANDS` times the smallest
    #: move -- but that is how many whole-frame commands a rewind may spend
    #: before giving up, a retry budget and not a slack, and raising it would
    #: have tripled this without a word. Before that it was a retyped
    #: `2.2 * 0.1057`, in millimetres.
    BACKLASH_UNITS = BACKLASH_UNITS
    HOLD_GIVE_UP_FRAMES = DirectScanner.HOLD_GIVE_UP_FRAMES
    #: The transport's law, taken and not retyped. `_aim_frame`'s dry run
    #: reaches for it and raised `AttributeError` without it -- so the one
    #: place the aimer can be watched with no device was the one place that
    #: died.
    # Re-wrapped:  is a @staticmethod, so the
    # plain function comes back through the class and assigning it here
    # would bind  as its first argument.
    param_for_units = staticmethod(DirectScanner.param_for_units)
    #: The borrowed roll refuses infrared on film blind to it with this.
    infrared_blind = staticmethod(DirectScanner.infrared_blind)
    #: When a roll ends and what a frame is numbered: the loop that asks is
    #: the driver's own now, and these stay taken for the tests and the
    #: window that ask the stand-in directly.
    roll_ends = staticmethod(DirectScanner.roll_ends)
    place_on_strip = staticmethod(DirectScanner.place_on_strip)
    MAX_CORRECTION_PARAM = DirectScanner.MAX_CORRECTION_PARAM
    #: No real settling to wait out; the film here is an array.
    HOLD_SETTLE_S = 0.0
    #: The driver's own refusal, which its borrowed metering asks before its
    #: first command. Taken, not retyped; with `suspect` below it never says
    #: no here.
    _refuse_if_suspect = DirectScanner._refuse_if_suspect
    #: The roll loop ends a roll on a device left mid-scan. Nothing here can
    #: be: a force abort closes the stand-in's transport and every pass after
    #: it refuses, which is the failure the loop sees instead.
    suspect: str | None = None
    #: What the borrowed loops say the next pass is for -- a metering probe, a
    #: verification prescan. The driver records it with a pass only debug
    #: filing keeps; this stand-in has no debug filing, so it is set and
    #: left, as a setting the demo's passes do not need.
    _pass_role: dict[str, Any] | None = DirectScanner._pass_role

    #: Where the reference in force came from, as the driver keeps it; set
    #: by `ensure_shading` and recorded with every pass it corrects.
    _shading_origin: dict[str, Any] | None = None

    # -- one pass ------------------------------------------------------------

    def _forget_last_pass(self) -> None:
        """Nothing the previous pass left may describe this one."""
        self._capture = {"reference": None, "ccd_mask": None, "raw": None,
                         "raw_layout": None}
        self.last_pixels_raw = None
        self.last_raw = None
        self.last_raw_layout = None

    def _settings_meta(self, exposure_scale: Any, metered: bool, fast: bool,
                       settings: Settings | None = None) -> dict[str, Any]:
        """The exposure part of a pass's meta, as the real one records it:
        what was sent (``settings``, from `pass_settings`, where the caller
        has it already)."""
        if settings is None:
            settings = self.get_gain_offset().scaled(exposure_scale)
        return {
            "exposure": settings.exposure,
            "gain": settings.gain,
            "offset": settings.offset,
            "exposure_scale": (exposure_scale
                               if isinstance(exposure_scale, (int, float))
                               else list(exposure_scale)),
            "exposure_metered": bool(metered),
            "fast_infrared": bool(fast),
        }

    def _exposure_of(self, exposure_scale: Any, settings: Settings,
                     metering: dict[str, Any] | None, film: str,
                     channels: int, source: dict[str, Any],
                     ) -> dict[str, Any]:
        """What a pass at this exposure does to the stored picture: a factor
        per channel, and the record of how it was arrived at.

        A stored picture is the film as the device sees it at its base
        exposure (`DEVICE_SETTINGS`, the driver's `BASE_EXPOSURE`), so a pass
        takes it by the exposure it sends over that base. Never the stored
        pass's own exposure: demo prescans are drawn from metered scans, and
        counting that would darken every demo walk three- to tenfold. At
        scale 1.0 every factor is exactly 1 and the picture is the stored one.

        All of it taken from the driver, none retyped. What is sent is
        `pass_settings`' (`Settings.scaled`, with blue's gain lowered where the
        metering record says); blue under the shortest exposure the scanner
        gives it is raised to it, `BLUE_EXPOSURE_FLOOR`, as the scanner does
        without a word; blue's gain is `blue_gain_response` over the device's
        own.

        **Blue in RGB and in RGBI** is the one place a pass is not simply its
        source times a scale. The device returns blue `blue_rgbi_headroom`
        times brighter in an RGBI pass than in an RGB one at the same
        exposure, and metering is built on that: it probes in RGB and aims
        blue that much below its target. So in the metering's own flow -- a
        probe, or a pass carrying a metering record -- blue is taken as an
        RGB read, a stored RGBI picture's divided by the headroom, and an RGBI
        pass multiplies it back; metered, a stored RGBI picture lands where
        metering aimed it. A pass nobody metered is the stored picture times
        its scale and no more: that is what keeps every demo pass at the
        default exposure bit for bit what it was.
        """
        base = self.get_gain_offset()
        sent = list(settings.exposure)
        effective = list(sent)
        if len(effective) > 2 and effective[2] < BLUE_EXPOSURE_FLOOR:
            effective[2] = BLUE_EXPOSURE_FLOOR
        factors = [(e / b if b else 1.0) for e, b in zip(effective, base.exposure)]
        gain_factor = 1.0
        if len(settings.gain) > 2 and len(base.gain) > 2:
            gain_factor = (blue_gain_response(settings.gain[2])
                           / blue_gain_response(base.gain[2]))
            factors[2] *= gain_factor
        planes = np.shape(source["pixels"])[2] if np.ndim(source["pixels"]) > 2 else 1
        # A fixed record (the contact sheet's) is metering's own flow too: it
        # is not counted *metered* (`exposure_was_metered`), but its blue is
        # the RGBI blue metering would have aimed, and `blue_headroom` says so.
        metered = metering is not None or self._metering is not None
        headroom = float((metering or {}).get("blue_headroom")
                         or blue_rgbi_headroom(film))
        rgbi_factor = 1.0
        if metered and source.get("entry") is not None:
            # What the stored blue is the read of. A probe's or a metered
            # pass's: the stored picture's own -- an RGBI entry's blue is an
            # RGBI blue, and an RGB pass sees it that much dimmer. The sheet's
            # decided exposure (`METER_FIXED`) is not metering's flow but the
            # sheet's: it was decided from the walk's prescan, which is the
            # stored picture's planes *as they are* (bit for bit, an RGBI
            # entry's included), and `contact` predicts the scan from that
            # prescan as an RGB read -- its blue times the headroom is the
            # RGBI scan's. So under it the stored blue is the RGB read the
            # sheet took it for, whatever planes it came from, and an RGB
            # pass (the look, an RGB roll) keeps it where an RGBI pass
            # takes the headroom on it. Divided as a probe's, the look came
            # back ~5x dimmer than the sheet said, no clipping where it had
            # predicted 3-44% (tour, 2026-12-04).
            read_in = 1.0 if (metering or {}).get("method") == METER_FIXED else (
                headroom if planes > 3 else 1.0)
            rgbi_factor = (headroom if channels > 3 else 1.0) / read_in
            factors[2] *= rgbi_factor
        factors = factors[:channels]
        return {
            "asked": (exposure_scale if isinstance(exposure_scale, (int, float))
                      else [float(v) for v in exposure_scale]),
            "sent": sent[:channels],
            "factors": [float(f) for f in factors],
            "blue_gain": int(settings.gain[2]) if gain_factor != 1.0 else None,
            "blue_gain_factor": float(gain_factor),
            "blue_rgbi_headroom": headroom if rgbi_factor != 1.0 else None,
            "blue_rgbi_factor": float(rgbi_factor),
        }

    def _take(self, kind: str, film: str, resolution: int, channels: int,
              depth: int, shading: bool, keep_raw: bool, passes: int,
              source: dict[str, Any] | None = None,
              exposure: dict[str, Any] | None = None,
              ) -> tuple[np.ndarray, dict[str, Any]]:
        """One pass, handed over the way `DirectScanner.scan` hands one over.

        The stored picture fitted to this pass (`_fit`) is its raw read: what
        `last_pixels_raw` holds, and what the session files. It is corrected
        *last*, with the calibration that describes these very pixels, and
        the corrected picture is what comes back -- or the raw one, when
        ``shading=False`` asked for it.

        Two stored pictures are not a raw read. A test card, or an entry
        filed without a reference, has no calibration: it comes back as it
        was read, and a pass that asked for correction records why it got
        none (`UNCALIBRATED_SOURCE`), where the real one would have refused.
        A picture corrected before it was stored -- a `prescan.tif`, a
        legacy `scan.tif` -- has no raw pixels to give: it comes back with no
        `last_pixels_raw` and no bytes, its report saying the correction ran
        (`CORRECTED_WHEN_STORED`), so the session files it labelled
        corrected. Handing it over as raw is what filed every demo prescan
        as raw pixels that were not.

        ``source`` is the stored picture `_stored` chose, where the caller
        has it already: it chose it to count the pass's lines. ``exposure``
        is what the pass was exposed at (`_exposure_of`), None for one at the
        device's base -- a framing pass, until it takes a scale of its own.

        Returns the picture and the part of the meta the pass decides.
        """
        if source is None:
            source = self._stored(kind, film, channels)
        raw, reference, mask = self._fit(source, resolution, channels, depth,
                                         exposure)
        finished = bool(source.get("corrected"))
        raw, read = self._read_as_carriage(raw, passes,
                                           keep_raw and not finished)
        image, report, skipped = raw, None, None
        if finished:
            if not shading:
                self._log(f"{source['file']} was corrected when it was kept; "
                          "there are no raw pixels behind it to hand over")
            report = {"applied": CORRECTED_WHEN_STORED, "file": source["file"]}
        else:
            self._capture = {"reference": reference, "ccd_mask": mask,
                             "raw": self.last_raw,
                             "raw_layout": self.last_raw_layout}
            self.last_pixels_raw = raw
            if not shading:
                skipped = SHADING_SKIPPED_EXPLICIT
            elif reference is not None:
                image, report = apply_shading(raw, reference, mask)
            else:
                skipped = UNCALIBRATED_SOURCE
        return image, {
            "channels": raw.shape[2],
            "channel_order": list(CHANNEL_ORDER[: raw.shape[2]]),
            "width": raw.shape[1],
            "height": raw.shape[0],
            "bytes_per_line": raw.shape[1] * raw.dtype.itemsize,
            "shading": report,
            "shading_skipped": skipped,
            # Recorded, not left to be inferred: the bytes filed are this
            # pass's, so nothing was trimmed from their decode.
            "stagger_realigned": 0,
            "demo": True,
            # Which stored picture this pass was drawn from. The pixels and
            # bytes are the pass's own, so without it a demo entry could not
            # be traced to the photograph it shows.
            "demo_source": {"entry": source["entry"], "file": source["file"]},
            # And how it was drawn, which is what makes it something other
            # than a scan: the stored shape and the one fitted, how far the
            # simulated film had moved it, whether its infrared plane was
            # made up, and whether its reference is the source's or one
            # resampled to these columns. None of that could be told from an
            # entry before, nor the entry re-derived from its source.
            "demo_fit": dict(self._fitted),
            # The rest of what `DirectScanner.scan` records, so a demo entry
            # describes itself in every key a real one does. What the stand-in
            # has no answer for is said as such: no command reached a device
            # (`commands` None), no filter offsets were read (the zeros its
            # parameters carry), and every line declared arrived.
            "protocol_revision": PROTOCOL_REVISION,
            "filter_offsets": [0, 0],
            "lines_declared": raw.shape[0],
            "short_read": False,
            "mode": {**_scan_mode_defaults(),
                     "depth": DEPTH_8 if depth == 8 else DEPTH_16,
                     "passes": int(passes)},
            "commands": None,
            "shading_origin": (dict(self._shading_origin)
                               if shading and self._shading_origin else None),
            **read,
        }

    def _fit(self, source: dict[str, Any], resolution: int, channels: int,
             depth: int, exposure: dict[str, Any] | None = None,
             ) -> tuple[np.ndarray, ShadingReference | None, bytes | None]:
        """The stored picture as this pass reads it, and the calibration for it.

        Sized to what the device produces at this resolution: a pass
        reported as 900 dpi that hands back 1800 dpi pixels is a stand-in
        lying about the one thing the window sizes everything from, and every
        readout downstream -- the estimate, the zoom, the crop, whether the
        frame-edge reader takes it -- is then off. So, in this order: a
        stored picture at the resolution asked keeps its own shape, so its
        bytes are the stored ones; else the library's measured shape
        (`_shape_for`); else the device's table (`framing.device_shape`).
        Never a ratio of the dpi: 600 dpi from a 300 dpi source came out 856
        wide where the device sends 860, and a walk the device could not
        have the edges read on had them read in the demo. A resolution none
        of the three sizes never gets here (`_refuse_unsized`). Never moved:
        see `_film_units`. As
        many planes as the pass has, and at its depth: an RGBI pass is four
        planes and a prescan is 8-bit, on the device and so here.

        Nearest-neighbour, as a pair of index maps rather than image
        operations, because the column map is also what says which stored
        column each column of the pass now shows -- and so which calibration
        column corrects it.

        Exposed last of all but depth (``exposure``, `_exposure_of`): each
        channel is ``(raw - dark) * k + dark`` about the source's own dark
        (`shading.scale_exposure`), clipped at the stored rail, before the
        picture is brought to this pass's depth -- so a pass at 8 bits is the
        16-bit one reduced, not scaled in 8. A picture stored corrected has
        no dark to keep, and one that is no stored film -- the blank place,
        the test card -- is left as it is. A pass at a factor of exactly 1
        is the stored picture, bit for bit.
        """
        pixels = np.asarray(source["pixels"])
        if pixels.ndim == 2:
            pixels = pixels[..., None]
        if pixels.shape[2] < 3:
            pixels = np.repeat(pixels[..., :1], 3, axis=2)
        height, width, planes = pixels.shape
        shape = self._pass_shape(source, resolution)
        if shape is None:
            # The pass's own refusal comes first; this is the stand-in's
            # promise that it holds, not a second place that decides.
            raise self._unsized(resolution)
        h, w = shape
        # Each axis by its own ratio, in integers so the map is exact: a
        # recorded shape need not be the stored one's aspect to the pixel.
        rows = (np.arange(h) * height) // h
        # The stored columns, where they were stored, however far the film
        # has been moved. Moving them brought film into the aperture that the
        # store never held, so every column of it was invented -- an edge
        # column repeated as a band of streaks, and before that the far edge
        # wrapped round -- on every aimed frame. A pass is the stored bytes
        # and the calibration, and nothing else.
        shown = np.arange(w)
        columns = (shown * width) // w
        same_columns = w == width and bool(np.array_equal(columns, np.arange(width)))
        kept = min(planes, channels)
        if (h, w) != (height, width):
            self._log(f"{source['entry'] or source['file']}: "
                      f"{height}x{width} fitted to {h}x{w} for {resolution} dpi")
        self._fitted = {
            "source_shape": [height, width], "shape": [h, w],
            "film_units": round(self._film_units, 3),
            "infrared_synthesized": kept < channels,
            "reference": None,
        }
        if h == height and same_columns:
            raw = pixels[..., :kept]
        else:
            raw = pixels[rows[:, None], columns[None, :], :kept]
        # What was done to it, recorded as `demo_fit["exposure"]` so a pass
        # can be replayed from its source (`applied` says whether it moved a
        # sample): the factors per channel as they were applied.
        exposed = dict(exposure) if exposure else {
            "asked": 1.0, "sent": None, "factors": [1.0] * channels,
            "blue_gain": None, "blue_gain_factor": 1.0,
            "blue_rgbi_headroom": None, "blue_rgbi_factor": 1.0}
        factors = exposed["factors"][:kept]
        film_shown = source.get("entry") is not None
        moves = (film_shown and np.issubdtype(raw.dtype, np.integer)
                 and any(f != 1.0 for f in factors))
        if moves:
            raw = scale_exposure(raw, source.get("reference"), factors,
                                 source.get("ccd_mask"), columns=columns)
        exposed["applied"] = bool(moves)
        if not film_shown:
            exposed["not_applied"] = "no stored film: " + str(source["file"])
        self._fitted["exposure"] = exposed
        raw = _at_depth(raw, depth)
        if kept < channels:
            # A stored picture with no infrared record, asked for RGBI. The
            # device always sends four planes, so a clear one is added --
            # film with no dust on it -- rather than a pass one plane short.
            level = int(CLEAR_INFRARED * np.iinfo(raw.dtype).max)
            clear = np.full(raw.shape[:2] + (channels - kept,), level, raw.dtype)
            raw = np.concatenate([raw, clear], axis=2)

        reference, mask = source.get("reference"), source.get("ccd_mask")
        if reference is None:
            return raw, None, None
        added = set(range(kept, channels))
        if same_columns and not added & set(reference.ref):
            # Every column is still the one the stored calibration measured.
            self._fitted["reference"] = "source"
            return raw, reference, mask
        self._fitted["reference"] = "resampled"
        return raw, self._pass_reference(reference, mask, width, columns,
                                         drop=added), None

    @staticmethod
    def _pass_reference(reference: ShadingReference, mask: bytes | None,
                        width: int, columns: np.ndarray,
                        drop: set[int] | frozenset[int] = frozenset(),
                        ) -> ShadingReference:
        """The stored calibration, read at the columns this pass now shows.

        A pass resized or moved from its stored picture shows each stored
        column somewhere else, or twice, or not at all. The device's mask
        cannot say that -- it names CCD columns in order, once each -- but a
        reference as wide as the pass can: its column ``j`` is the stored
        reference column for whatever column ``j`` now shows, so correcting
        with it is the stored correction, moved with the picture. Filed
        beside the pass, it gives `library.corrected` the same picture back.

        A column the stored correction never reached passes through
        unchanged: a gain of one and no dark floor. Channels in ``drop`` --
        a plane the stored picture did not have -- are left out, so nothing
        corrects what no calibration measured.
        """
        width = int(width)
        loc = (build_width_to_loc(bytes(mask), width) if mask is not None
               else np.arange(min(width, reference.pixels_per_line)))
        reached = columns < loc.size
        at = (loc[np.minimum(columns, loc.size - 1)] if loc.size
              else np.zeros_like(columns))
        ref: dict[int, np.ndarray] = {}
        dark: dict[int, np.ndarray] = {}
        for c in reference.channels:
            if c in drop:
                continue
            light = np.asarray(reference.ref[c], dtype=np.float64)[at]
            if c in reference.dark:
                floor = np.asarray(reference.dark[c], dtype=np.float64)[at]
                light[~reached] = reference.mean[c] - reference.dark_mean[c]
                floor[~reached] = 0.0
                dark[c] = floor
            else:
                light[~reached] = reference.mean[c]
            ref[c] = light
        return ShadingReference(
            ref=ref, mean={c: reference.mean[c] for c in ref},
            pixels_per_line=len(columns), dark=dark,
            dark_mean={c: reference.dark_mean[c] for c in dark})

    # -- internals ---------------------------------------------------------

    def _need_film(self, doing: str) -> None:
        """Refuse what an empty transport would refuse, where it would.

        A window showing a walk that was stored earlier has no film behind it,
        and the honest place to say so is here -- the same place a real
        transport fault is raised. `ScanSession` turns it into a `failed`
        event and the window reports it through the path it already has.

        Greying the button instead was the first attempt, and it skipped the
        work: `on_scan_chosen` is the sole writer of `approved.json` and the
        sole submitter of a `Roll`, so nothing between the sheet and the hold
        loop ran at all. A demo that cannot reach the code it is demonstrating
        is not demonstrating it.
        """
        if self._no_film:
            raise UsbError(
                f"there is no film in the transport, so there is nothing to "
                f"{doing}. This window is showing a walk that was stored "
                "earlier; the positions and the ticks are real.")

    def _log(self, message: str) -> None:
        # The driver's rule: a broken display must not take down the pass it
        # is displaying. Here a raising hook aborted a demo pass the scanner
        # would have finished.
        if self.log_hook is not None:
            try:
                self.log_hook(message)
            except Exception:                            # noqa: BLE001
                pass

    def _pass_shape(self, source: dict[str, Any],
                    resolution: int) -> tuple[int, int] | None:
        """``(lines, columns)`` of the pass `_fit` draws from ``source``: the
        stored picture's own at its own resolution, else `_sized`'s."""
        if source.get("dpi") == resolution:
            lines, columns = np.shape(source["pixels"])[:2]
            return int(lines), int(columns)
        return self._sized(resolution)

    def _lines_read(self, source: dict[str, Any], resolution: int,
                    channels: int) -> int:
        """What the device's progress counts a pass in: every plane's lines.

        The driver reports ``channels * lines`` as they arrive, of the lines
        the device declared, which are the pass's. This reported one plane's
        height, from a retyped 0.957, so an 1800 dpi RGBI pass read "1722
        lines" in the demo against 6888 on the scanner; and then every
        plane's, still as a ratio of the dpi, so 1722 a plane at 1800 dpi
        while the pass handed back, sized from the device's table, is 1721.
        Counted from the pass `_fit` will draw instead (`_pass_shape`).
        """
        shape = self._pass_shape(source, resolution)
        if shape is None:
            raise self._unsized(resolution)
        return channels * int(shape[0])

    def _work(self, seconds: float, lines: int = 0) -> None:
        """Spend `seconds` of pretend scanning, reporting progress as it goes."""
        total = max(1, lines)
        steps = 40
        for i in range(steps):
            if self.t.closed:
                # What a force abort feels like from in here.
                raise UsbError("transport is not open")
            time.sleep(seconds / self.speed / steps)
            if lines and self.progress_hook is not None:
                try:
                    self.progress_hook(round(total * (i + 1) / steps), total)
                except Exception:                        # noqa: BLE001
                    pass

    def _source_for(self, film: str) -> Path | None:
        """The entry to show for this film.

        Setting the film to black and white and being shown a colour negative
        rendered through its green channel is not a demonstration of anything.
        The library has real black and white scans in it; this finds one, and
        remembers it so the prescan and the scan that follows are the same
        picture rather than two different ones.

        Falls back to the chosen pair, then to anything at all, so a library
        with no entry of that film still drives the window.

        Inside a roll, the strip's entry for where the film is; and for the
        film being metered, whatever film the probe was sent with.
        """
        if self._rolling is not None:
            self._begin_roll()
            strip = self._strip_for(self._rolling)
            if strip:
                return strip[self._position % len(strip)]
        film = self._rolling or self._metering or film
        if film in self._by_film:
            return self._by_film[film]
        if self._asked is not None and _film_of(self._asked) == film:
            self._log(f"{film}: showing {self._asked.name}, as asked")
            self._by_film[film] = self._asked
            return self._asked

        # One entry per film, not one per resolution. Picking by resolution
        # too would be tidier in shape and wrong in substance: the library's
        # black and white scans are of *two different frames*, so a 300 dpi
        # prescan and a 900 dpi scan would show different photographs and the
        # framing the operator lined up would mean nothing. Every resolution is
        # served by rescaling this one instead.
        best, best_dpi = None, -1
        for path in self._entries:
            try:
                record = json.loads((path / "scan.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            scan = record.get("scan") or {}
            if scan.get("film") != film or not (
                    (path / library.RAW_FILE).exists()
                    or (path / library.RAW_PLAIN).exists()):
                continue
            found = int(scan.get("resolution_dpi") or 0)
            # Nearest 1800: high enough to downscale from for most passes,
            # small enough that decoding it every pass is not 140 MB of work.
            if best is None or abs(found - 1800) < abs(best_dpi - 1800):
                best, best_dpi = path, found
        if best is not None:
            self._log(f"{film}: showing {best.name} ({best_dpi} dpi)")
        self._by_film[film] = best or self.pair
        return self._by_film[film]

    def _sized(self, dpi: int) -> tuple[int, int] | None:
        """A whole-frame pass's shape at ``dpi``: the library's, else the
        device table's, else None -- what `_refuse_unsized` refuses."""
        return self._shape_for(dpi) or device_shape(dpi)

    @staticmethod
    def _unsized(resolution: int) -> UsbError:
        return UsbError(
            f"the demo has no measured width for a {int(resolution)} dpi pass "
            f"(framing.DEVICE_PASS_SHAPES, and no whole-frame entry at "
            f"{int(resolution)} dpi in its library); what the device answers "
            f"at this resolution is not measured, so the demo will not make "
            f"one up.")

    def _refuse_unsized(self, resolution: int) -> None:
        """Refuse a pass at a resolution nothing here can size.

        Where the driver sends MODE SELECT: after its own refusals, the
        transport's, the metering and the stop, and before any pretend time
        is spent -- so a metered pass spends its probes and then fails, as a
        device refusing the mode would fail it. Raised, not greyed: the
        session's failed-job path shows it in these words. What the scanner
        itself does at a resolution off its ladder is not measured, and the
        words say that rather than guess at a width.
        """
        # The table first: `_shape_for` reads every record in the library,
        # once a resolution, and is wanted here only where the table has no
        # row -- not on the first pass at every dpi, whose stored picture is
        # often at that dpi already and never resized.
        if device_shape(resolution) is None and self._shape_for(resolution) is None:
            raise self._unsized(resolution)

    def _shape_for(self, dpi: int) -> tuple[int, int] | None:
        """What the device actually produces at this resolution, as recorded.

        A ratio gets close and not closer: the widths the scanner reports
        (`framing.DEVICE_PASS_SHAPES`) are not a constant multiple of the
        resolution -- it rounds its own way. Where the library has entries
        at a resolution, its own shape is the measurement nearest to hand.
        Any film will do; the frame is the same size whatever is in it.

        Whole-frame passes only, not the demo's own, and the commonest shape
        among them. The first entry at a resolution used to decide it, so one
        probe with a narrower window, or a trimmed height, squashed every
        demo pass at that resolution along its own axis for the session.
        """
        if dpi in self._shapes:
            return self._shapes[dpi]
        seen: dict[tuple[int, int], int] = {}
        for path in self._entries:
            try:
                record = json.loads((path / "scan.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            scan = record.get("scan") or {}
            if int(scan.get("resolution_dpi") or 0) != dpi:
                continue
            if (record.get("extra") or {}).get("demo"):
                continue
            frame = scan.get("frame")
            if frame is not None and tuple(frame) != tuple(FULL_FRAME):
                continue
            h, w = scan.get("height"), scan.get("width")
            if h and w:
                shape = (int(h), int(w))
                seen[shape] = seen.get(shape, 0) + 1
        found = max(seen, key=lambda shape: seen[shape]) if seen else None
        self._shapes[dpi] = found
        return found

    def _decode(self, path: Path) -> dict[str, Any] | None:
        """An entry's pixels from its **raw bytes**, not from its TIFF.

        This is the point of the demo being backed by the library. The stored
        `scan.tif` is an output; `raw.bin.gz` is what the scanner actually
        sent, and decoding it here runs the driver's own decode
        (`library.decode_raw`, which replays whatever `scan()` did after it).
        The pixels come back **uncorrected**, with the entry's reference and
        mask beside them, to be corrected last as a real pass is (`_take`).
        Correcting here, first, is what used to leave the session nothing but
        corrected pixels to file.

        An entry filed without its bytes -- older ones, and some a roll filed
        -- has nothing to decode, and its `scan.tif` is then shown instead:
        that is the decode, stored when it was taken, and it is this entry's
        photograph, where falling back to another entry would show a frame's
        prescan and its scan as two different pictures. One filed before the
        library held raw pixels already carries its correction, and comes
        with no calibration, or it would be corrected twice -- marked
        ``corrected``, so a pass drawn from it is not passed off as raw.

        The same keys as :meth:`_stored` hands back, or None when neither can
        be read. Kept for the next pass: a frame's metering probes and its
        scan are one entry, decoded once.
        """
        if self._decoded is not None and self._decoded[0] == path:
            return self._decoded[1]
        try:
            record = json.loads((path / "scan.json").read_text(encoding="utf-8"))
            image = library.decode_raw(path)
            name = "raw.bin.gz"
            if image is None:
                image = tiff.read(str(path / "scan.tif"))
                name = "scan.tif"
        except Exception as exc:                         # noqa: BLE001
            self._log(f"could not decode {path.name}: {exc}")
            return None

        # Corrected whenever there is a reference to correct with, which is
        # what a real pass does -- the demo shows the picture, not a striped
        # version of it -- unless it was taken raw, or its stored pixels
        # already carry the correction.
        cal = record.get("calibration") or {}
        applied = (record.get("image") or {}).get("corrections_applied") or []
        reference = mask = None
        if not cal.get("skipped") and not (name == "scan.tif"
                                           and "shading" in applied):
            ref_file, mask_file = cal.get("shading"), cal.get("ccd_mask")
            try:
                if ref_file and (path / ref_file).exists():
                    reference = ShadingReference.load(path / ref_file)
                if mask_file and (path / mask_file).exists():
                    mask = (path / mask_file).read_bytes()
            except Exception as exc:                     # noqa: BLE001
                self._log(f"could not read {path.name}'s calibration: {exc}")
                reference = mask = None
        self._log(f"{path.name}: "
                  + ("its raw bytes" if name == "raw.bin.gz"
                     else "no raw bytes, its stored scan.tif")
                  + f" -> {image.shape}")
        got = {
            "pixels": image,
            "dpi": int((record.get("scan") or {}).get("resolution_dpi") or 0) or None,
            "reference": reference, "ccd_mask": mask,
            "entry": path.name, "file": name,
            # A legacy `scan.tif` that carries its correction is handed over
            # as corrected pixels, not as a raw read with nothing to take off.
            "corrected": name == "scan.tif" and "shading" in applied,
        }
        self._decoded = (path, got)
        return got

    def _strip_for(self, film: str) -> list[Path]:
        """The entries the strip in the transport shows, one per frame.

        The first strip of a session is the library's own order, so the demo
        opens on the roll it always has. `_next_strip` lays the ones after it.
        """
        if film not in self._strips:
            self._strips[film] = self._pool_for(film)
            self._shown.setdefault(film, set()).update(
                self._strips[film][: self.LAST_POSITION + 1])
        return self._strips[film]

    def _next_strip(self, film: str) -> list[Path]:
        """Put another strip in the transport: other photographs, in another order.

        Stefan: the first roll is the one it always was, and a second roll in
        the same session reads other pictures. So a new strip is laid from
        every library the demo was given, one entry per *photograph* -- the
        same frame scanned six times is one picture, not six -- taking the
        photographs no strip has shown yet first, then the ones already seen,
        shuffled. Only when the libraries run out of new ones does a strip
        repeat any, and never in the same places.
        """
        self._strip_for(film)                   # the first strip, if not yet laid
        pictures = self._pictures_for(film)
        shown_entries = self._shown.setdefault(film, set())
        shown = {group for group, entries in pictures.items()
                 if shown_entries & set(entries)}
        fresh = [g for g in pictures if g not in shown]
        seen = [g for g in pictures if g in shown]
        self._rng.shuffle(fresh)
        self._rng.shuffle(seen)
        chosen = (fresh + seen)[: self.LAST_POSITION + 1]
        self._rng.shuffle(chosen)
        strip = [self._rng.choice(pictures[g]) for g in chosen]
        if not strip:                           # nothing readable anywhere
            strip = list(self._pool_for(film))
        self._strips[film] = strip
        self._relaid.add(film)
        shown_entries.update(strip)
        self._log(f"a new strip in the transport: {len(strip)} pictures, "
                  f"{min(len(fresh), len(strip))} not shown before, from "
                  f"{len(pictures)} photographs in {len(self.libraries)} "
                  f"librar{'y' if len(self.libraries) == 1 else 'ies'}")
        return strip

    def _sign_pictures(self) -> None:
        """Every entry's picture signature, from the cache where it has one."""
        known: dict[str, np.ndarray] = {}
        if self.cache is not None and self.cache.exists():
            # Anything at all, not only the errors a sound file can give: a
            # cache cut short by quitting mid-write raises EOFError or
            # BadZipFile, which went uncaught, killed this thread, and left
            # every later strip drawing on the first one's pictures -- on
            # every launch, until someone deleted the file.
            try:
                with np.load(self.cache) as data:
                    known = dict(zip(data["paths"].tolist(), data["signatures"]))
            except Exception as exc:                     # noqa: BLE001
                self._log(f"picture signatures unreadable ({exc}); "
                          "measuring them again")
                known = {}
        entries = sorted({p.parent for lib in self.libraries
                          for p in lib.glob("*/scan.json")})
        mine: dict[str, np.ndarray] = {}
        for entry in entries:
            key = _signature_key(entry)
            signature = known.get(key)
            if signature is None:
                signature = picture_signature(entry)
                if signature is None:
                    continue
            mine[key] = signature
            self._signatures[entry] = signature
        # What this pass read, and whatever another window's libraries left
        # here. A key of a library read here that no entry has now -- one
        # refiled, or gone -- is dropped: kept, the file only ever grew.
        read = {lib.as_posix() for lib in self.libraries}
        keep = {key: signature for key, signature in known.items()
                if _signature_library(key) not in read}
        keep.update(mine)
        if keep.keys() != known.keys() and self.cache is not None and keep:
            # Beside, then renamed over: this thread is a daemon, killed where
            # it stands when the window quits, and two demo windows share the
            # file -- written in place, either left it truncated. Beside under
            # a name of its own: under one fixed name the two windows wrote
            # into the same file at once, and one renamed the mixture over
            # the cache.
            temp = None
            try:
                self.cache.parent.mkdir(parents=True, exist_ok=True)
                handle, name = tempfile.mkstemp(
                    dir=self.cache.parent, prefix=f".{self.cache.name}.",
                    suffix=".part")
                temp = Path(name)
                with os.fdopen(handle, "wb") as fh:
                    np.savez(fh, paths=np.array(list(keep)),
                             signatures=np.stack(list(keep.values())))
                _replace(temp, self.cache)
            except OSError as exc:
                if temp is not None:
                    temp.unlink(missing_ok=True)
                self._log(f"could not keep the picture signatures: {exc}")

    def _pictures_for(self, film: str) -> dict[int, list[Path]]:
        """This film's photographs across the libraries: group -> its entries.

        Entries of the right film where there are two or more, as for the first
        strip; each photograph lists every entry that shows it, and a strip
        takes one of them.
        """
        if self._signing is not None:
            self._signing.join()
        entries = sorted(self._signatures)
        films = {}
        for entry in entries:
            try:
                record = json.loads((entry / "scan.json").read_text(encoding="utf-8"))
                films[entry] = (record.get("scan") or {}).get("film")
            except (OSError, ValueError):
                continue
        matching = [e for e in entries if films.get(e) == film]
        chosen = matching if len(matching) >= 2 else [e for e in entries if e in films]
        labels = group_pictures([self._signatures[e] for e in chosen])
        pictures: dict[int, list[Path]] = {}
        for entry, label in zip(chosen, labels):
            pictures.setdefault(label, []).append(entry)
        return pictures

    def _pool_for(self, film: str) -> list[Path]:
        """Every entry a strip of this film can be laid from, in library order.

        Entries of the right film first -- being shown a colour negative for a
        black and white roll is no more a demonstration here than it is for a
        single pass. Two is the point at which a strip is worth calling one; a
        library with fewer of that film walks whatever kept a prescan instead.
        """
        if film in self._pools:
            return self._pools[film]
        matching, any_prescan = [], []
        for path in sorted(self.root.glob("*/prescan.tif")):
            entry = path.parent
            any_prescan.append(entry)
            try:
                record = json.loads((entry / "scan.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (record.get("scan") or {}).get("film") == film:
                matching.append(entry)
        self._pools[film] = matching if len(matching) >= 2 else any_prescan
        return self._pools[film]

    def _stored(self, kind: str, film: str, channels: int) -> dict[str, Any]:
        """The stored picture a pass is drawn from, and what is known of it.

        A prescan is drawn from the entry's own scan -- its raw bytes, fitted
        to the framing pass and corrected last like any other pass -- because
        a framing pass and a scan are the same photograph, and showing the
        right film matters more here than showing the right resolution.

        The entry's stored `prescan.tif` is the fallback, for an entry with
        no raw bytes or no reference to correct them. It is the picture as
        the operator was shown it, **corrected** when it was taken, and it
        used to be served as though it were this pass's raw read: every demo
        prescan and walk frame was then filed as raw pixels that were not,
        the failure CLAUDE.md records of 26 prescans. It is handed over as
        what it is (``corrected``), so the session files it labelled so --
        unless its entry was taken raw on purpose (``calibration.skipped``),
        whose pass ran its prescan raw as well: that one is a raw read with
        nothing to correct it, and is handed over as one.

        Keys: ``pixels``; ``dpi``, None where unknown; ``reference`` and
        ``ccd_mask``, None where nothing describes the pixels; ``entry``
        and ``file``, which stored picture it is; and ``corrected``, true
        where the pixels already carry their correction.
        """
        if (self._rolling is not None and self._position == self.BLANK_POSITION
                and self._rolling not in self._relaid):
            return self._flat(channels)
        source = self._source_for(film)
        if source is None:
            return self._pixels(channels, film)
        if kind == "prescan" and not _correctable(source):
            tif = source / "prescan.tif"
            if tif.exists():
                try:
                    image = tiff.read(str(tif))
                    self._log(f"prescan.tif from {source.name}  {image.shape}")
                    # Its resolution read from its width, which is the
                    # device's answer to one resolution only: a 428-wide
                    # prescan is a 300 dpi one, kept as stored at 300.
                    return {"pixels": image,
                            "dpi": dpi_of_width(image.shape[1]),
                            "reference": None,
                            "ccd_mask": None, "entry": source.name,
                            "file": "prescan.tif",
                            "corrected": not _taken_raw(source)}
                except Exception as exc:                 # noqa: BLE001
                    self._log(f"could not read {tif.name}: {exc}")
        got = self._decode(source)
        return got if got is not None else self._pixels(channels, film)

    def _flat(self, channels: int) -> dict[str, Any]:
        """A place with no picture: unexposed film, flat down every column,
        at the device's 300 dpi shape (`BLANK_POSITION`)."""
        shape = device_shape(300)
        assert shape is not None, "the device table sizes 300 dpi"
        rows, columns = shape
        return {"pixels": np.full((rows, columns, channels), 120, np.uint8),
                "dpi": 300, "reference": None, "ccd_mask": None,
                "entry": None, "file": "blank place"}

    def _pixels(self, channels: int, film: str) -> dict[str, Any]:
        """Real pixels from the library where there are any, else a test card.

        Chosen once per film and kept (`_fallbacks`): a new choice every call
        showed a frame's prescan, its probes and its scan as different
        photographs. Inside a roll, once per frame of the strip, so the sheet
        is not one picture repeated.
        """
        key = film if self._rolling is None else (film, self._position)
        chosen = self._fallbacks.get(key)
        if not isinstance(chosen, int):
            wanted = [
                p for p in self._entries
                if _entry_channels(p) == channels
            ] or self._entries
            path = chosen
            if path is None and wanted:
                path = wanted[self._next % len(wanted)]
                self._next += 1
            if path is not None:
                got = self._decode(path)
                if got is not None:
                    self._fallbacks[key] = path
                    self._log(f"demo frame from {path.name}")
                    return got
            self._next += 1
            chosen = self._fallbacks[key] = self._next
        # The card is drawn at 600 dpi's shape, and says so: with no dpi it
        # came back one shape at every resolution, so a 300 dpi prescan was
        # twice the device's width and every edge reading, offset and
        # estimate made from it in an empty checkout was off by that factor.
        return {"pixels": _test_card(channels, chosen),
                "dpi": TEST_CARD_DPI,
                "reference": None, "ccd_mask": None, "entry": None,
                "file": "test card"}


#: Why a demo pass that asked to be corrected was not: nothing describes the
#: stored picture it was drawn from -- a test card, or an entry filed without
#: a reference. Not `SHADING_SKIPPED_EXPLICIT`, which says the caller chose
#: raw pixels; this pass asked for a correction there was none to give, and
#: its record says so rather than passing for one that needed none.
UNCALIBRATED_SOURCE = ("demo: no calibration describes the stored picture "
                       "this pass was drawn from")

#: What a pass drawn from a picture corrected before it was stored reports
#: as its correction: that one ran, and when. Truthy, as a real report is, so
#: the session files the pixels labelled corrected (its "no raw pixels came
#: with this pass" branch) rather than as raw.
CORRECTED_WHEN_STORED = "before the stored picture was kept"


#: The infrared plane of clear film: what a stored picture with no infrared
#: record is given when an RGBI pass is asked of it. Film with no dust on it
#: is flat in infrared; the level is the test card's.
CLEAR_INFRARED = 0.85


def _at_depth(image: np.ndarray, depth: int) -> np.ndarray:
    """``image`` as a pass at this depth delivers it: 8 or 16 bits a sample.

    The same reduction the driver's own exports make (`export.to_8bit`), so
    an 8-bit pass drawn from a 16-bit stored picture is that picture, not a
    stretched one.
    """
    if depth == 8:
        if image.dtype in (np.uint8, np.uint16):
            return to_8bit(image)
        return np.clip(image, 0, 255).astype(np.uint8)
    if image.dtype == np.uint16:
        return image
    if image.dtype == np.uint8:
        return image.astype(np.uint16) * 257
    return np.clip(image, 0, 65535).astype(np.uint16)


def best_pair(root: Path) -> Path | None:
    """A stored entry that has both a prescan and a full scan of one picture.

    The highest resolution one wins, because the point of showing a real pair
    is having something worth zooming into -- a 3600 dpi frame is 135 MB of
    actual grain, where the generated test card has none.
    """
    best, best_dpi = None, 0
    if not root.exists():
        return None
    for candidate in sorted(root.glob("*/scan.json")):
        entry = candidate.parent
        if not (entry / "prescan.tif").exists():
            continue
        try:
            record = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        dpi = int((record.get("scan") or {}).get("resolution_dpi") or 0)
        if dpi > best_dpi:
            best, best_dpi = entry, dpi
    return best


def _correctable(path: Path) -> bool:
    """Whether an entry holds raw bytes and a reference that corrects them.

    Read from its record, without decoding it: a walk asks this of every
    frame's entry before deciding whether its prescan can be drawn from the
    raw bytes. The same test `_decode` makes before it loads a reference.
    """
    try:
        record = json.loads((path / "scan.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    cal = record.get("calibration") or {}
    ref_file = cal.get("shading")
    return bool(not cal.get("skipped") and ref_file and (path / ref_file).exists()
                and ((path / library.RAW_FILE).exists()
                     or (path / library.RAW_PLAIN).exists()))


def _taken_raw(path: Path) -> bool:
    """Whether an entry's pass was taken with no correction, on purpose.

    Such a pass ran its framing prescan the same way (`scan_roll` hands its
    `shading` to both), so the `prescan.tif` beside it is raw too. Unknown --
    no record, or none that says -- is read as not raw: a prescan kept for
    the operator was corrected unless someone asked otherwise.
    """
    try:
        record = json.loads((path / "scan.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool((record.get("calibration") or {}).get("skipped"))


def _entry_channels(path: Path) -> int:
    try:
        record = json.loads((path / "scan.json").read_text(encoding="utf-8"))
        return int((record.get("scan") or {}).get("channels") or 0)
    except Exception:                                    # noqa: BLE001
        return 0


#: The resolution `_test_card` is drawn at, in the device's shape for it
#: (`framing.DEVICE_PASS_SHAPES`). It was drawn a width retyped from older
#: notes, two columns wider than the device sends at 600 dpi.
TEST_CARD_DPI = 600


def _test_card(channels: int, seed: int) -> np.ndarray:
    """A synthetic negative, for a checkout with an empty library."""
    shape = device_shape(TEST_CARD_DPI)
    assert shape is not None, "the test card's resolution has a table row"
    h, w = shape
    y, x = np.mgrid[0:h, 0:w]
    rng = np.random.default_rng(seed)
    base = (
        0.35
        + 0.25 * np.sin(x / 90.0 + seed)
        + 0.15 * np.cos(y / 60.0)
        + 0.05 * rng.standard_normal((h, w))
    )
    planes = []
    for c in range(channels):
        # An orange mask: a negative's channels sit at very different levels.
        level = (0.75, 0.45, 0.25, 0.85)[c] if c < 4 else 0.5
        planes.append(np.clip(base * level + level * 0.4, 0, 1))
    return (np.stack(planes, axis=-1) * 65535).astype(np.uint16)
