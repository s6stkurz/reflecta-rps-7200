"""The stand-in scanner, which the window is tried out against.

Two things matter here beyond "it returns an array". It must decode the
**raw bytes** a library entry stores rather than reading back the TIFF beside
them -- that is what makes trying the window out exercise the path that can
break -- and it must refuse what the hardware refuses, because a stand-in that
accepts a combination the device rejects teaches the window a shape that does
not exist.
"""


import inspect
import json

import numpy as np
import pytest

from rps7200 import library, tiff
from rps7200.demo import DemoScanner
from rps7200.export import to_8bit
from rps7200.library import FilmNotes
from rps7200.protocol import DEPTH_8, units_for_param


def entry(root, channels=3, lines=6, width=8, film="negative", dpi=900,
          prescan=None, skipped=None, frame=None):
    """A library entry with raw bytes, its TIFF, and nothing corrected.

    `prescan` stores a framing pass beside the scan, which is what makes an
    entry one a roll can walk. `skipped` records the pass as taken raw on
    purpose, with that reason.
    """
    tags = "RGBI"[:channels]
    rows, raw = [], bytearray()
    for _ in range(lines):
        for c in range(channels):
            row = np.arange(width, dtype="<u2") * (c + 1) * 100
            raw += tags[c].encode() * 2 + row.tobytes()
            rows.append(row)
    image = np.stack(
        [np.array(rows[c::channels]) for c in range(channels)], axis=-1
    ).astype(np.uint16)
    meta = {
        "resolution_dpi": dpi, "channels": channels, "film": film,
        "channel_order": list(tags), "width": width, "height": lines,
        "bytes_per_line": width * 2, "depth": 16,
    }
    if skipped:
        meta["shading_skipped"] = skipped
    if frame is not None:
        meta["frame"] = list(frame)
    return library.save(
        image, meta, root=root, film=FilmNotes(frame="demo"),
        prescan=prescan,
        raw=bytes(raw),
        raw_layout={"format": "index", "bytes_per_line": width * 2,
                    "line_stride": width * 2 + 2, "index_header": 2,
                    "width": width, "lines": lines, "channels": channels},
    ), image


@pytest.fixture(autouse=True)
def calibrated(monkeypatch):
    """Every stand-in here has been calibrated, as the window insists on first.

    These tests are about decoding, framing and rolls. The refusal an
    uncalibrated pass gets is its own test below, which undoes this.
    """
    monkeypatch.setattr(DemoScanner, "_calibrated", True, raising=False)


def test_an_uncalibrated_pass_is_refused_as_the_real_one_refuses_it(
        tmp_path, monkeypatch):
    """The real scanner used to calibrate inside such a pass, and now refuses
    it with `DirectScanner.uncalibrated` -- which the stand-in raises too,
    rather than a retyped copy of its words."""
    from rps7200.direct import DirectScanner
    from rps7200.protocol import ShadingUnavailable

    monkeypatch.setattr(DemoScanner, "_calibrated", False, raising=False)
    entry(tmp_path)
    s = DemoScanner(tmp_path, speed=1e9)
    with pytest.raises(ShadingUnavailable) as refused:
        s.scan(resolution=900, infrared=False)
    assert str(refused.value) == str(DirectScanner.uncalibrated())
    with pytest.raises(ShadingUnavailable):
        s.prescan()
    s.ensure_shading(None)
    s.scan(resolution=900, infrared=False)       # calibrated: it scans


def test_calibrating_through_a_session_follows_the_drivers_decision(
        tmp_path, monkeypatch):
    """Through the window's own job, with nothing bypassed. Reuse answered
    "loaded" in a second whatever was on disk, where the driver measures when
    the cache has gone; and an empty transport -- `make run-sheet` -- took a
    measurement the operator could reach only by ticking that the film was
    in, which it was not."""
    from rps7200.session import Calibrate
    from rps7200.shading import ShadingReference

    monkeypatch.setattr(DemoScanner, "_calibrated", False, raising=False)
    cache = tmp_path / "shading.npz"

    def said(events):
        return [e.text for e in events if e.kind in ("log", "failed")]

    missing = _through_a_session(
        DemoScanner("no-library-here", speed=1e9), tmp_path,
        [Calibrate(mode="reuse", reference=str(cache))])
    assert any("calibrated" in t for t in said(missing)), said(missing)

    # The measurement left its cache, as the driver's does -- it wrote
    # nothing, and every later "reuse" measured again -- so the next reuse
    # loads it. It is no reference, and the driver's load says so rather
    # than correcting a real scan with it.
    assert cache.exists()
    with pytest.raises(KeyError):
        ShadingReference.load(cache)
    present = _through_a_session(
        DemoScanner("no-library-here", speed=1e9), tmp_path,
        [Calibrate(mode="reuse", reference=str(cache))])
    assert any("loaded" in t for t in said(present)), said(present)

    # What it finds is read, as the driver reads it: a file that is neither
    # the demo's mark nor a reference fails the load, and is not overwritten
    # by a measurement either.
    cache.write_bytes(b"a reference")
    damaged = _through_a_session(
        DemoScanner("no-library-here", speed=1e9), tmp_path,
        [Calibrate(mode="reuse", reference=str(cache))])
    assert [e for e in damaged if e.kind == "failed"], said(damaged)
    _through_a_session(
        DemoScanner("no-library-here", speed=1e9), tmp_path,
        [Calibrate(mode="measure", reference=str(cache))])
    assert cache.read_bytes() == b"a reference"

    empty = _through_a_session(
        DemoScanner("no-library-here", speed=1e9, no_film=True), tmp_path,
        [Calibrate(mode="measure", reference=str(tmp_path / "none.npz"))])
    assert [e for e in empty if e.kind == "failed"], said(empty)
    assert any("no film" in t for t in said(empty)), said(empty)
    assert [e.done for e in empty if e.kind == "calibrated"] == [0]


def test_progress_counts_every_planes_lines_as_the_device_does(tmp_path):
    """The driver reports `channels * lines` as they arrive, and the window
    prints it as 'N/M lines'. The demo reported one plane's height, from a
    retyped 0.957 -- '1722 lines' for an RGBI pass the scanner calls 6888 --
    and then every plane's, still from that ratio of the dpi, where the pass
    it handed back is sized from the device's table: 1722 lines a plane at
    1800 dpi against a 1721-line pass. The total is the pass's own height."""
    entry(tmp_path, channels=4)
    totals = []
    s = DemoScanner(tmp_path, speed=1e9)
    s.progress_hook = lambda done, total: totals.append(total)
    image, _ = s.scan(resolution=1800, infrared=True)
    assert set(totals) == {4 * image.shape[0]}
    totals.clear()
    image, _ = s.prescan(resolution=300)
    assert set(totals) == {3 * image.shape[0]}


@pytest.mark.real_pass_shapes
def test_progress_counts_the_lines_of_the_pass_it_hands_back(tmp_path):
    """At the device's own sizes: a picture stored at the resolution asked
    keeps its height, a line short of the table's (286 of 287 at 300 dpi,
    as 37 library entries are), and one sized from the table counts the
    table's 860 at 900 dpi, not 6888 / 8 = 861."""
    entry(tmp_path, channels=3, dpi=300, lines=286, width=428)
    totals = []
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    s.progress_hook = lambda done, total: totals.append(total)
    image, _ = s.prescan(resolution=300)
    assert image.shape[0] == 286
    assert set(totals) == {3 * 286}
    totals.clear()
    image, _ = s.scan(resolution=900, infrared=False)
    s.close()
    assert image.shape[0] == 860
    assert set(totals) == {3 * 860}


def test_a_pass_at_its_sources_resolution_reads_no_library_to_size_it(
        tmp_path, monkeypatch):
    """`_shape_for` reads every record in the library, once a resolution: on
    a library of two thousand entries, the first pass at a dpi whose stored
    picture is already at that dpi -- which `_fit` never resizes -- paid for
    it, only so `_refuse_unsized` could ask whether the pass was sizable."""
    entry(tmp_path, channels=3, dpi=300, lines=6, width=8)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    asked = []
    monkeypatch.setattr(s, "_shape_for", lambda dpi: asked.append(dpi))
    image, _ = s.prescan(resolution=300)
    s.close()
    assert image.shape[:2] == (6, 8)
    assert asked == [], "the library was read to size a pass kept as stored"


def test_a_display_that_raises_does_not_take_down_the_pass(tmp_path):
    """The driver swallows its hooks' failures, 'least of all mid-read'; the
    demo let one abort a pass the scanner would have finished."""
    entry(tmp_path)
    s = DemoScanner(tmp_path, speed=1e9)

    def broken(*a):
        raise RuntimeError("the log pane went away")

    s.log_hook = broken
    s.progress_hook = broken
    image, _ = s.scan(resolution=900, infrared=False)
    assert image is not None


def test_it_decodes_the_raw_bytes_not_the_tiff(tmp_path):
    """Proved by corrupting the TIFF: the pixels must still come back right."""
    path, truth = entry(tmp_path)
    tiff_path = path / "scan.tif"
    tiff_path.write_bytes(b"not a tiff at all")

    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, _ = s.scan(resolution=900, infrared=False)
    s.close()
    assert np.array_equal(image, truth), (
        "the demo read the TIFF; it must decode raw.bin.gz"
    )


def test_what_it_files_can_be_reconstructed(tmp_path):
    """The bytes it hands back have to be the bytes behind its pixels."""
    entry(tmp_path)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    _, meta = s.scan(resolution=900, infrared=False, keep_raw=True)
    capture = s.capture_record()
    s.close()

    assert capture["raw"] is not None
    out = library.save(s.last_pixels_raw, meta, root=tmp_path / "out",
                       film=FilmNotes(), **capture)
    _, verdict = library.reconstruct(out)
    assert verdict.startswith("identical"), verdict


def test_bytes_are_kept_only_when_the_pass_keeps_them(tmp_path):
    """As on the real one: `keep_raw` decides, and a pass that did not keep
    its bytes hands over none -- not the previous pass's."""
    entry(tmp_path)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    s.scan(resolution=900, infrared=False, keep_raw=True)
    s.scan(resolution=900, infrared=False)
    s.close()
    assert s.capture_record()["raw"] is None
    assert s.last_raw is None


def test_reshaping_the_image_hands_over_the_reshaped_pass(tmp_path):
    """Asking a four-channel entry for RGB is a three-channel pass.

    The stored bytes describe four, and filing them would make an entry whose
    raw decodes to a different picture -- the one failure the library exists
    to make impossible. So the pass hands over bytes of its own, three planes
    wide, which decode to exactly what it holds.
    """
    entry(tmp_path, channels=4)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, meta = s.scan(resolution=900, infrared=False, keep_raw=True)
    capture = s.capture_record()
    s.close()
    assert image.shape[2] == 3
    assert capture["raw_layout"]["channels"] == 3
    out = library.save(s.last_pixels_raw, meta, root=tmp_path / "out",
                       film=FilmNotes(), **capture)
    assert library.reconstruct(out)[1].startswith("identical")


@pytest.mark.parametrize("film", ["bw", "kodachrome"])
def test_it_refuses_infrared_where_the_device_would(tmp_path, film):
    from rps7200.direct import DirectScanner

    entry(tmp_path)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    with pytest.raises(ValueError, match="infrared is blind") as refused:
        s.scan(resolution=900, infrared=True, film=film)
    # In the driver's words exactly, as `uncalibrated` is: the demo's copy
    # had lost the advice about chromogenic black and white.
    assert str(refused.value) == str(DirectScanner.infrared_blind(film))
    assert "C-41" in str(refused.value)
    with pytest.raises(ValueError, match="infrared is blind"):
        list(s.scan_roll(frames=1, infrared=True, film=film))
    s.close()


def test_it_allows_infrared_on_film_that_can_use_it(tmp_path):
    entry(tmp_path, channels=4)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, _ = s.scan(resolution=900, infrared=True, film="negative")
    s.close()
    assert image.shape[2] == 4


def test_an_entry_with_no_bytes_falls_back_rather_than_failing(tmp_path):
    """A library full of older entries must still drive the window."""
    path, _ = entry(tmp_path)
    (path / "raw.bin.gz").unlink()
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, _ = s.scan(resolution=900, infrared=False)
    s.close()
    assert image.ndim == 3 and image.size > 0


def test_it_shows_the_film_that_was_asked_for(tmp_path):
    """Setting the film to black and white and being shown a colour negative
    through its green channel demonstrates nothing.

    The library has real black and white scans; the demo has to reach for one.
    """
    entry(tmp_path, film="negative", dpi=1800)
    entry(tmp_path, film="bw", dpi=1800)

    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    for film in ("negative", "bw"):
        source = s._source_for(film)
        assert source is not None, film
        record = json.loads((source / "scan.json").read_text(encoding="utf-8"))
        assert record["scan"]["film"] == film, (
            f"asked for {film}, was shown {record['scan']['film']}"
        )
    s.close()


def test_the_prescan_and_the_scan_are_the_same_picture(tmp_path):
    """Two different pictures either side of a framing pass would make the
    frame the operator lined up meaningless.

    They are normally at different resolutions, so the check is that they come
    from one entry and agree once sized alike -- not that the arrays match.
    """
    entry(tmp_path, film="negative", dpi=900)
    entry(tmp_path, film="bw", dpi=900)
    entry(tmp_path, film="bw", dpi=1800, lines=12, width=16)

    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    chosen = s._source_for("bw")
    pre, _ = s.prescan(resolution=300, film="bw")
    scan, meta = s.scan(resolution=900, infrared=False, film="bw")
    assert s._source_for("bw") == chosen, "the picture changed under us"
    assert meta["film"] == "bw"
    # Same resolution as the prescan, so the two can be compared at all -- and
    # the same depth: a prescan is 8-bit, as the device takes it.
    same = s.scan(resolution=300, infrared=False, film="bw")[0]
    s.close()
    assert np.array_equal(pre[..., 1], to_8bit(same)[..., 1]), (
        "the prescan and the scan are different photographs"
    )


def test_a_film_with_nothing_stored_still_drives_the_window(tmp_path):
    """A library with no slide in it must not stop the demo working."""
    entry(tmp_path, film="negative")
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, meta = s.scan(resolution=900, infrared=False, film="positive")
    s.close()
    assert image.ndim == 3 and image.size > 0
    assert meta["film"] == "positive"


@pytest.mark.real_pass_shapes
def test_an_empty_library_still_answers_at_the_resolution_asked(tmp_path):
    """With nothing stored the test card came back 574 x 862 whatever was
    asked, so a fresh checkout's 300 dpi prescan was twice the device's
    width, and every edge reading and offset made from it was off by that.
    Then it was scaled from the card by the ratio of the resolutions, 287 x
    431 at 300 dpi, three columns wider than the device sends: the shapes
    are the device's own (`framing.DEVICE_PASS_SHAPES`), the card's too."""
    from rps7200.framing import DEVICE_PASS_SHAPES

    s = DemoScanner(tmp_path / "nothing-here", speed=1e9)
    s.open()
    card, _ = s.scan(resolution=600, infrared=False)
    low, _ = s.prescan(resolution=300)
    high, _ = s.scan(resolution=1200, infrared=False)
    s.close()
    assert card.shape[:2] == (574, 860) == DEVICE_PASS_SHAPES[600]
    assert low.shape[:2] == (287, 428)
    assert high.shape[:2] == (1148, 1724)


def test_a_pass_comes_back_at_the_resolution_it_asked_for(tmp_path):
    """A pass reported as 900 dpi that hands back 1800 dpi pixels is a
    stand-in lying about the one thing the window sizes everything from -- the
    estimate, the zoom and the crop are then all off by a factor.
    """
    entry(tmp_path, film="bw", dpi=900, lines=8, width=12)
    entry(tmp_path, film="bw", dpi=1800, lines=16, width=24)

    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    for dpi, shape in ((900, (8, 12)), (1800, (16, 24))):
        image, _ = s.scan(resolution=dpi, infrared=False, film="bw")
        assert image.shape[:2] == shape, f"{dpi} dpi gave {image.shape}"
    s.close()


def test_a_resolution_with_nothing_stored_takes_the_devices_shape(
        tmp_path, pass_shapes):
    """The device's shape at that resolution (`framing.DEVICE_PASS_SHAPES`),
    never the stored one scaled by the ratio of the resolutions: the device
    rounds its widths its own way, and a ratio gave 856 columns at 600 dpi
    where it sends 860. A row that is no ratio of the stored 8 x 12 at 900
    dpi -- the ratio's 16 x 24 -- shows which one was used."""
    pass_shapes({1800: (10, 30)})
    entry(tmp_path, film="bw", dpi=900, lines=8, width=12)

    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, _ = s.scan(resolution=1800, infrared=False, film="bw",
                      keep_raw=True)
    capture = s.capture_record()
    s.close()
    assert image.shape[:2] == (10, 30), image.shape
    layout = capture["raw_layout"]
    assert (layout["lines"], layout["width"]) == (10, 30), (
        "bytes from a 900 dpi pass were kept against resized 1800 dpi pixels"
    )


def test_a_prescan_is_always_three_channels(tmp_path):
    """The real one sets passes=0x80 and 8-bit, so a four-channel prescan is a
    shape the window would never see from the device."""
    entry(tmp_path, film="bw", channels=4)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, _ = s.prescan(resolution=900, film="bw")
    s.close()
    assert image.ndim == 3 and image.shape[2] == 3, image.shape


def test_the_shape_comes_from_the_library_not_from_a_ratio(tmp_path):
    """The widths the device reports -- 428, 860, 1292, 2584, 5172 for 300 to
    3600 dpi -- are not a constant multiple of the resolution. It rounds its
    own way, so the shape is looked up rather than derived, and any film's
    entry at that resolution will do: the frame is the same size whatever is
    in it.
    """
    entry(tmp_path, film="bw", dpi=1800, lines=20, width=30)
    entry(tmp_path, film="negative", dpi=900, lines=9, width=14)  # odd on purpose

    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    assert s._shape_for(900) == (9, 14)
    image, _ = s.scan(resolution=900, infrared=False, film="bw")
    s.close()
    assert image.shape[:2] == (9, 14), (
        f"a ratio would have given {(10, 15)}, the device gives (9, 14)"
    )


def test_a_probe_with_a_narrower_window_does_not_set_the_shape(tmp_path):
    """The first entry at a resolution decided the device's shape, whatever
    window it was scanned through: one half-width probe, filed first, made
    every demo pass at that resolution half as wide."""
    from rps7200.framing import FULL_FRAME

    x0, y0, x1, y1 = FULL_FRAME
    entry(tmp_path, dpi=900, lines=9, width=7,
          frame=(x0, y0, (x0 + x1) // 2, y1))
    for _ in range(2):
        entry(tmp_path, dpi=900, lines=9, width=14, frame=FULL_FRAME)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    assert s._shape_for(900) == (9, 14)
    s.close()


def test_the_entry_asked_for_is_the_one_shown(tmp_path):
    """--demo-entry was only the last fallback: in any library holding a
    raw-byte entry of that film, the one nearest 1800 dpi was shown instead,
    while the log said 'showing' the one asked for."""
    entry(tmp_path, dpi=1800, lines=12, width=16)
    asked, _ = entry(tmp_path, dpi=900, lines=6, width=8)
    s = DemoScanner(tmp_path, entry=asked, speed=1e9)
    s.open()
    _image, meta = s.scan(resolution=900, infrared=False)
    s.close()
    assert meta["demo_source"]["entry"] == asked.name


# -- the stand-in must not drift from what it stands in for -----------------
#
# The demo is how this driver is judged when the scanner is off. A demo that
# diverges does not fail loudly: it reports something plausible and wrong, and
# the fix then asked for damages the real path. `nudge` was typed out here once
# and kept a cap of param 8 and a 1.57-unit ramp after the driver moved to 87
# and 1.84 -- so a frame set 38 units out held in one command on the hardware
# and came back `not_converged` in the demo.


def test_the_demo_has_every_attribute_the_borrowed_methods_reach_for():
    """`_hold_to_approved` and `_aim_frame` are the real ones, bound onto this
    class. They reach through `self` for things `DirectScanner` has, and a
    missing one is an `AttributeError` in the middle of a roll rather than at
    import. `_aim_frame`'s dry run did exactly that: it wanted the param
    rounding and the stand-in did not have it."""
    from rps7200.demo import DemoScanner

    for name in ("param_for_units", "BACKLASH_UNITS",
                 "MAX_CORRECTION_PARAM", "HOLD_SETTLE_S",
                 "HOLD_GIVE_UP_FRAMES", "nudge_units", "prescan", "_log",
                 "_hold_loop", "move_record", "_take_moves",
                 "_moves_left_behind"):
        assert hasattr(DemoScanner, name), name


def test_the_transport_law_is_the_drivers_own_and_not_a_copy():
    """One home for the snapping, which is why `param_for_units` is a
    staticmethod. Equal values are not enough -- these must be the same
    objects, or the next time one moves the other stays where it was."""
    from rps7200 import protocol
    from rps7200.demo import DemoScanner
    from rps7200.direct import DirectScanner

    assert DemoScanner.param_for_units is DirectScanner.param_for_units
    assert DemoScanner.MAX_CORRECTION_PARAM is DirectScanner.MAX_CORRECTION_PARAM
    assert DemoScanner.BACKLASH_UNITS is protocol.BACKLASH_UNITS
    # What a param delivers is the protocol's law, which the demo's `slide`
    # calls, never a copy of it.
    assert "units_for_param(param)" in inspect.getsource(DemoScanner.slide)


def test_the_demos_exposure_is_the_drivers_usual_base_and_not_a_copy():
    """The window forecasts a manual factor on `DirectScanner.BASE_EXPOSURE`;
    the stand-in answers READ GAIN/OFFSET with its exposure, taken from
    there. Retyped, the two would drift, and the demo would contradict the
    forecast it is meant to show working."""
    import inspect

    from rps7200.demo import DemoScanner
    from rps7200.direct import DirectScanner

    assert DemoScanner.DEVICE_SETTINGS.exposure == list(
        DirectScanner.BASE_EXPOSURE)
    # Equal values are not enough, as above: no copy of the numbers.
    assert "9604" not in inspect.getsource(DemoScanner)


def test_when_a_roll_ends_is_the_drivers_decision_and_not_a_copy():
    """The demo's roll loop retyped the driver's end-of-roll rule, and the
    copy drifted three ways -- a six-frame default, the end of `only`
    ignored, walking past its own strip -- before it was retyped again. It
    is taken now, as `param_for_units` is, and so is what a frame is numbered
    when the counter disagrees with the count."""
    from rps7200.demo import DemoScanner
    from rps7200.direct import DirectScanner

    assert DemoScanner.roll_ends is DirectScanner.roll_ends
    assert DemoScanner.place_on_strip is DirectScanner.place_on_strip


def test_the_demo_answers_everything_the_seek_asks_of_the_scanner():
    """`session.seek` runs above the seam and asks the scanner to wait for
    its lamp before anything else. The demo answers it as the real one does
    once warm, so the demo runs the seek with no branch of its own."""
    from rps7200.demo import DemoScanner
    from rps7200.direct import DirectScanner

    for name in ("wait_warm", "position", "advance", "retreat"):
        assert callable(getattr(DirectScanner, name)), name
        assert callable(getattr(DemoScanner, name, None)), name
    assert DemoScanner("library").wait_warm() is None


def test_the_demo_roll_logs_distances_in_the_transports_units(tmp_path):
    """As the real loop does. It said 'offset +0.00 mm' where the scanner's
    own log says units, in lines a person reads beside each other."""
    lines = []
    with DemoScanner(root=tmp_path, speed=1e9) as s:
        s.log_hook = lines.append
        list(s.scan_roll(frames=2, dry_run=True))
    measured = [line for line in lines if "contrast" in line]
    assert len(measured) == 2
    for line in measured:
        assert " mm" not in line, line
        assert "units" in line, line
    assert measured[0].startswith("frame 1:"), "counted from 1, as shown"


def test_a_nudge_picks_the_same_param_the_scanner_would():
    """The distance the operator asks for becomes the same byte either way.

    38 units is the case that exposed the drift: one command on the hardware,
    and the stale copy capped it at param 8 and gave up after three moves.
    """
    from rps7200.demo import DemoScanner
    from rps7200.direct import DirectScanner

    demo = DemoScanner("library")
    for units in (1, 3, 8, 20, 38, 87, 200):
        assert (demo.param_for_units(units)
                == DirectScanner.param_for_units(units)), units


def test_a_nudge_answers_with_everything_the_hold_loop_reads():
    """`_hold_to_approved` reads `clamped` to say a command fell short, and
    `asked_units` to know what it spent. The copy returned neither, so the
    shortfall warning was unreachable at any distance."""
    from rps7200.demo import DemoScanner

    got = DemoScanner("library").nudge_units(38.0)
    for key in ("param", "forward", "asked_units", "requested_units",
                "clamped", "short_units"):
        assert key in got, key


def test_a_nudge_decides_exactly_what_the_drivers_would(monkeypatch, tmp_path):
    """The keys being present, and `param_for_units` being the driver's, still
    left the demo's own copy of what a param delivers and when it falls short
    free to drift -- the arithmetic whose stale copy once turned a one-command
    hold into `not_converged`. So the two answers are compared whole, either
    side of zero, the first rung, the ramp and the cap, with the driver's
    run on its own code down to the SLIDE it sends."""
    from conftest import scanner_at_commands
    from rps7200.protocol import SCSI_SLIDE

    scanner, device = scanner_at_commands(monkeypatch)
    demo = DemoScanner(str(tmp_path / "nothing"), speed=1e9)
    for units in (0.0, 0.4, 1.0, 2.84, 3.5, 38.0, 88.8, 88.9, 150.0):
        for sign in (1, -1):
            driver = scanner.nudge_units(sign * units)
            assert demo.nudge_units(sign * units) == driver, (units, sign)
            sent = device.sent[-1]
            assert sent[0] == SCSI_SLIDE and sent[1][1] == driver["param"]


def test_a_demo_pass_says_everything_about_itself_a_real_one_does(
        monkeypatch, tmp_path):
    """T-09: a demo pass's meta lacked seven keys a real one records --
    protocol_revision, filter_offsets, mode, commands and shading_origin
    among them -- so a demo entry did not describe itself as a real one."""
    from conftest import scanner_at_commands

    scanner, _ = scanner_at_commands(monkeypatch)
    scanner.calibrate_shading()
    _, real = scanner.scan(resolution=300, infrared=True)
    demo = DemoScanner(str(tmp_path / "nothing"), speed=1e9)
    demo.open()
    try:
        demo.ensure_shading(tmp_path / "shading.npz")
        _, pretend = demo.scan(resolution=300, infrared=True)
    finally:
        demo.close()
    assert sorted(set(real) - set(pretend)) == []
    assert pretend["protocol_revision"] == real["protocol_revision"]
    assert pretend["mode"] == real["mode"]
    assert pretend["commands"] is None
    assert pretend["shading_origin"]["action"] == "calibrated"


def test_a_demo_pass_takes_its_mode_from_the_drivers_defaults(
        monkeypatch, tmp_path):
    """T-09 review: `skip_shading` and `byte14_override` were written into
    the demo's `mode` beside the SLIDE INIT param read from the driver, so a
    change to either default in `DirectScanner.scan` would have left every
    demo entry recording the old one, and the comparison with a real pass
    would only say so if someone scanned with the new defaults."""
    from rps7200.direct import DirectScanner

    real_scan = DirectScanner.scan

    def scan(self, resolution=300, skip_shading=False, byte14=0x01,
             slide_init_param=0x21):
        return real_scan(self, resolution)

    monkeypatch.setattr(DirectScanner, "scan", scan)
    demo = DemoScanner(str(tmp_path / "nothing"), speed=1e9)
    demo.open()
    try:
        _, meta = demo.scan(resolution=300, infrared=False)
    finally:
        demo.close()
    assert {k: meta["mode"][k] for k in
            ("byte14_override", "skip_shading", "slide_init_param")} == {
        "byte14_override": 0x01, "skip_shading": False,
        "slide_init_param": 0x21}


def test_reusing_a_reference_that_is_not_there_calibrates_as_the_driver_does(
        monkeypatch, tmp_path):
    from conftest import scanner_at_commands

    scanner, _ = scanner_at_commands(monkeypatch)
    real = scanner.ensure_shading(tmp_path / "real" / "shading.npz",
                                  reuse=True)
    demo = DemoScanner(str(tmp_path / "nothing"), speed=1e9)
    pretend = demo.ensure_shading(tmp_path / "demo" / "shading.npz",
                                  reuse=True)
    assert real["action"] == "calibrated"
    assert pretend["action"] == real["action"]
    assert (tmp_path / "demo" / "shading.npz").exists()


def test_a_reference_folder_on_a_drive_that_has_gone_is_not_made_by_either(
        monkeypatch, tmp_path):
    """The demo's cache stood in for `save_shading` with a `mkdir` of its
    own that made parents, so it made a folder above the reference's where
    the driver makes none and says so. Both calibrate, and cache nothing."""
    from conftest import scanner_at_commands

    scanner, _ = scanner_at_commands(monkeypatch)
    real = scanner.ensure_shading(tmp_path / "gone" / "real" / "shading.npz")
    demo = DemoScanner(str(tmp_path / "nothing"), speed=1e9)
    pretend = demo.ensure_shading(tmp_path / "gone" / "demo" / "shading.npz")
    assert real["action"] == pretend["action"] == "calibrated"
    assert real["path"] is None and pretend["path"] is None
    assert not (tmp_path / "gone").exists()


# -- what a roll walks, which is what a contact sheet shows -----------------


def _walkable(root, name, seed, film="negative"):
    """An entry with a prescan in it, of a known film."""
    rng = np.random.default_rng(seed)
    picture = (rng.random((48, 72, 3)) * 40000 + seed * 900).astype(np.uint16)
    return entry(root, channels=3, lines=6, width=8, film=film,
                 prescan=picture)[0]


def test_a_roll_walks_a_different_picture_every_frame(tmp_path):
    """A roll used to hand back one picture for every frame. On a contact sheet
    that is six identical thumbnails, where a wrong pick and a right one look
    exactly alike."""
    for n in range(4):
        _walkable(tmp_path, f"e{n}", seed=n + 1)
    with DemoScanner(root=tmp_path, speed=100000.0) as s:
        frames = list(s.scan_roll(frames=4, dry_run=True))
    assert len({f.prescan.tobytes() for f in frames}) == 4


def test_the_frames_are_measured_not_invented(tmp_path):
    """The captions under a contact sheet have to come from the pictures, or
    they say the same thing about every frame and mean nothing."""
    for n in range(4):
        _walkable(tmp_path, f"e{n}", seed=n + 1)
    with DemoScanner(root=tmp_path, speed=100000.0) as s:
        frames = list(s.scan_roll(frames=4, dry_run=True))
    assert len({f.registration["contrast"] for f in frames}) > 1
    for f in frames:
        assert ("offset_units" in f.registration
                and "shortfall_units" in f.registration)
        assert "offset_mm" not in f.registration


def test_each_frame_shows_the_entry_it_walked_to(tmp_path, pass_shapes):
    """Frames differ from each other; a frame does not differ from itself. The
    prescan and the scan of one frame both come from that frame's entry, which
    is what the fixed pair does for a single pass."""
    pass_shapes({300: (48, 72)})       # `_walkable`'s prescans are 300 dpi
    for n in range(3):
        _walkable(tmp_path, f"e{n}", seed=n + 1)
    with DemoScanner(root=tmp_path, speed=100000.0) as s:
        walked = s._strip_for("negative")
        frames = list(s.scan_roll(frames=3, infrared=False))
        # Dropped when the roll ends, or every later single pass would be
        # served the last frame of the last roll instead of its own film.
        assert s._rolling is None
    for f, source in zip(frames, walked, strict=True):
        stored = tiff.read(str(source / "prescan.tif"))
        # at the prescan's own depth, 8 bits, whatever was stored
        assert np.array_equal(f.prescan, to_8bit(stored))
        assert f.image is not None


def test_a_roll_walks_the_film_it_was_asked_for(tmp_path):
    """Being shown colour negatives for a black and white roll is no more a
    demonstration than it is for a single pass."""
    for n in range(2):
        _walkable(tmp_path, f"c{n}", seed=n + 1, film="negative")
    for n in range(2):
        _walkable(tmp_path, f"b{n}", seed=n + 10, film="bw")
    with DemoScanner(root=tmp_path, speed=100000.0) as s:
        walked = s._strip_for("bw")
    films = set()
    for path in walked:
        films.add((json.loads((path / "scan.json").read_text(encoding="utf-8"))
                   ["scan"]).get("film"))
    assert films == {"bw"}


def test_the_choice_a_sheet_makes_reaches_the_roll(tmp_path):
    """`only` is what the contact sheet's ticks become."""
    for n in range(5):
        _walkable(tmp_path, f"e{n}", seed=n + 1)
    with DemoScanner(root=tmp_path, speed=100000.0) as s:
        frames = list(s.scan_roll(frames=5, only=(0, 3), dry_run=True))
    assert [f.index for f in frames] == [0, 3]


def test_one_frame_is_one_picture_with_nothing_of_its_film(tmp_path):
    """DEMO-10(b): with no entry of the film, every pass drew the next stored
    picture or test card, so a frame's prescan, its probes and its scan could
    be three different photographs."""
    with DemoScanner(root=tmp_path, speed=1e9) as s:
        first, _ = s.scan(resolution=300, infrared=False)
        again, _ = s.scan(resolution=300, infrared=False)
        prescan, _ = s.prescan()
    assert np.array_equal(first, again)
    assert np.corrcoef(prescan.ravel().astype(float),
                       first.ravel().astype(float))[0, 1] > 0.99


def test_a_library_with_no_prescans_still_walks_a_strip(tmp_path):
    """Test cards, seeded per frame, so the sheet is readable on a machine with
    an empty library rather than being one picture six times."""
    with DemoScanner(root=tmp_path, speed=100000.0) as s:
        frames = list(s.scan_roll(frames=3, dry_run=True))
    assert len({f.prescan.tobytes() for f in frames}) == 3


# --- a roll starts where the film is, in the demo as on the hardware --------
#
# The demo's roll used to put the film straight on frame `skip + i` whatever
# it was on. The real one starts where the film is -- which is how a roll from
# frame 10 was numbered 1 on the scanner while the demo, asked the same thing,
# got it right and hid it. The stand-in now moves its film with its own
# `advance`, so `session.seek` above the seam has something true to work on.


class _Counting(DemoScanner):
    """The demo, counting its own whole-frame moves."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.advances = self.retreats = 0

    def advance(self, *a, **kw):
        self.advances += 1
        return super().advance(*a, **kw)

    def retreat(self, *a, **kw):
        self.retreats += 1
        return super().retreat(*a, **kw)


def _on_frame(s, position):
    for _ in range(position):
        s.advance()
    assert s.position() == position


def test_a_demo_roll_starts_where_its_film_is(tmp_path):
    with DemoScanner(root=tmp_path, speed=1e9) as s:
        _on_frame(s, 5)
        frames = list(s.scan_roll(frames=2, dry_run=True, first_index=5))
    assert [f.position for f in frames] == [5, 6]
    assert [f.index for f in frames] == [5, 6]


def _end_of_strip(tmp_path):
    """Where the demo's own `advance` stops, found by asking it."""
    with DemoScanner(root=tmp_path, speed=1e9) as s:
        while s.advance() is not None:
            pass
        return s.position()


def test_a_demo_roll_with_no_count_runs_to_the_end_of_its_strip(tmp_path):
    """As the real one does, which has no count to stop at either. The demo's
    used to stop after six whatever the strip held."""
    end = _end_of_strip(tmp_path)
    with DemoScanner(root=tmp_path, speed=1e9) as s:
        _on_frame(s, end - 2)
        frames = list(s.scan_roll(dry_run=True, first_index=end - 2))
    assert [f.position for f in frames] == [end - 2, end - 1, end]


@pytest.mark.real_pass_shapes
def test_a_demo_roll_never_walks_past_the_end_of_its_strip(tmp_path):
    """It used to hand back frames at positions its own `advance` would have
    refused to reach. (At the device's shapes: the test card at the tests'
    few pixels reads as blank film, and a roll ends at blank film.)"""
    end = _end_of_strip(tmp_path)
    with DemoScanner(root=tmp_path, speed=1e9) as s:
        frames = list(s.scan_roll(frames=end + 5, dry_run=True))
    assert len(frames) == end + 1
    assert frames[-1].position == end


def test_a_demo_roll_ends_after_its_last_chosen_frame(tmp_path):
    """Not walked on to the end of the strip past frames nobody chose."""
    with DemoScanner(root=tmp_path, speed=1e9) as s:
        frames = list(s.scan_roll(only=(1, 3), dry_run=True))
        assert s.position() == 3
    assert [f.index for f in frames] == [1, 3]


def test_a_demo_roll_numbers_its_frames_by_where_its_film_is(tmp_path):
    """The driver's `place_on_strip`, called by the demo's own loop -- which
    nothing checked, only that the demo had it. Told it starts on 2 with its
    film on 5, it files the pictures under 5 and 6 as the scanner would,
    where counting would have filed the pictures on 8 and 9 there."""
    with DemoScanner(root=tmp_path, speed=1e9) as s:
        _on_frame(s, 5)
        frames = list(s.scan_roll(only=(5, 6), first_index=2, dry_run=True))
    assert [(f.index, f.position) for f in frames] == [(5, 5), (6, 6)]


def test_a_demo_roll_behind_its_count_ends_as_the_drivers_does(tmp_path):
    """Film on 0, told it starts on 5, two frames: the counter reads behind
    the count, so the roll ends before it takes anything and says which
    frames it would have gone back over. Following it, the demo walked seven
    frames, 0 to 6, for two asked."""
    lines = []
    with DemoScanner(root=tmp_path, speed=1e9) as s:
        s.log_hook = lines.append
        frames = list(s.scan_roll(frames=2, first_index=5, dry_run=True))
        assert s.position() == 0, "nothing moved"
    assert frames == []
    assert any("went back over frames 1, 2, 3, 4, 5" in line
               for line in lines), lines


def test_the_demo_is_wound_back_by_the_sessions_own_seek(tmp_path):
    """The reported case, run through the whole of the real software with the
    demo standing where the scanner stands: nine frames on, a roll from frame
    1 winds back with the demo's own `retreat` and walks 1, 2, 3."""
    import time

    from rps7200.session import Roll, ScanSession

    demo = _Counting(root=tmp_path / "lib", speed=1e9)
    demo.open()
    _on_frame(demo, 9)
    s = ScanSession(root=str(tmp_path / "lib"), rolls=str(tmp_path / "rolls"),
                    open_scanner=lambda: demo, verbose=False)
    s.start()
    s.submit(Roll(frames=3, start_at=1, dry_run=True, name="walk"))
    s.shutdown()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if any(e.kind == "closed" for e in s.poll()):
            break
        time.sleep(0.01)
    s.join(timeout=5)
    survey = json.loads((tmp_path / "rolls" / "walk" / "survey.json")
                        .read_text(encoding="utf-8"))
    assert [(f["number"], f["transport_position"])
            for f in survey["frames"]] == [(1, 0), (2, 1), (3, 2)]
    assert demo.retreats == 9


def _through_the_session(tmp_path, job) -> dict:
    """``job``, a `Roll` named "aimed", run in a session of its own with the
    demo where the scanner stands and the edge reader the window hands it;
    the manifest it wrote."""
    import sys
    import time
    from pathlib import Path

    from rps7200.session import ScanSession

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from tools import frame_edges

    demo = DemoScanner(root=tmp_path / "lib", speed=1e9)
    demo.open()
    s = ScanSession(root=str(tmp_path / "lib"), rolls=str(tmp_path / "rolls"),
                    open_scanner=lambda: demo, verbose=False)
    s.edge_reader = frame_edges.walk_reader
    s.start()
    s.submit(job)
    s.shutdown()
    deadline = time.monotonic() + 60
    events = []
    while time.monotonic() < deadline:
        events += s.poll()
        if any(e.kind == "closed" for e in events):
            break
        time.sleep(0.01)
    s.join(timeout=5)
    assert not [e for e in events if e.kind == "failed"], events
    folder = tmp_path / "rolls" / job.name
    name, other = (("survey.json", "roll.json") if job.dry_run
                   else ("roll.json", "survey.json"))
    assert not (folder / other).exists(), f"{other} beside {name}"
    return json.loads((folder / name).read_text(encoding="utf-8"))


def _aimed_through_the_session(tmp_path, *, dry_run: bool) -> dict:
    """A roll of three frames that aims each one, through `_through_the_session`."""
    from rps7200.session import Roll

    return _through_the_session(tmp_path, Roll(
        frames=3, start_at=1, dry_run=dry_run, correct=True, resolution=300,
        meter="none", name="aimed"))


@pytest.mark.parametrize("dry_run", [True, False], ids=["walk", "roll"])
def test_an_aiming_roll_files_every_reading_and_the_code_behind_it(tmp_path,
                                                                    dry_run):
    """FE-05: an in-walk decision kept neither the members' answers nor what
    it was read against, and nothing said which code made it. A walk keeps
    them in survey.json, a roll in roll.json -- through the demo, which runs
    the driver's own roll, aim and hold.

    The demo's synthetic 300 dpi prescan is 431 columns, which the detector
    refuses to read (`propose._downscaled`), so here every frame is refused
    and no frame summarised: what is checked is that each record is kept,
    in its place. What the records hold is checked on frames the detector
    reads, in `test_frame_edges.py`."""
    manifest = _aimed_through_the_session(tmp_path, dry_run=dry_run)
    # Named on each frame, never once for the file: see the test below.
    assert "code" not in manifest["settings"]
    frames = manifest["frames"]
    assert [f["number"] for f in frames] == [1, 2, 3]
    for f in frames:
        assert f["read_by"] == library.code_identity()
        marks = f["registration"]
        base = marks["base"]
        assert base["reader"] == "frame_edges" and base["index"] == f["index"]
        assert base["image_sha1"] and "summary" in base
        judged = marks["correction"]["ensemble"]
        assert isinstance(judged["members"], dict)
        assert judged["member_columns"] == 428
        assert isinstance(judged["against_index"], list)
        assert judged["against_sha1"] and judged["image_sha1"]
        assert "record_error" not in judged and "record_error" not in base


def test_a_roll_that_does_not_aim_names_no_code(tmp_path):
    """Nothing read where its frames go, so there is nothing to name."""
    import time

    from rps7200.session import Roll, ScanSession

    demo = DemoScanner(root=tmp_path / "lib", speed=1e9)
    demo.open()
    s = ScanSession(root=str(tmp_path / "lib"), rolls=str(tmp_path / "rolls"),
                    open_scanner=lambda: demo, verbose=False)
    s.start()
    s.submit(Roll(frames=2, start_at=1, dry_run=True, name="walk"))
    s.shutdown()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if any(e.kind == "closed" for e in s.poll()):
            break
        time.sleep(0.01)
    s.join(timeout=5)
    survey = json.loads((tmp_path / "rolls" / "walk" / "survey.json")
                        .read_text(encoding="utf-8"))
    assert "code" not in survey["settings"]
    assert all("base" not in (f.get("registration") or {})
               for f in survey["frames"])
    assert not [f for f in survey["frames"] if "read_by" in f]


@pytest.mark.parametrize("aims", [False, True], ids=["then-plain", "then-aims"])
@pytest.mark.parametrize("dry_run", [True, False], ids=["walk", "roll"])
def test_frames_carried_into_a_later_run_keep_the_code_that_read_them(
        tmp_path, monkeypatch, dry_run, aims):
    """A walk added to and a roll resumed carry the earlier run's frames on,
    readings and all, under settings the later run writes afresh. Named once
    for the file, the first run's readings were named by no code when the
    second run did not aim, and by the second run's when it did -- and the
    hashes differ across sessions on any edit to the source. So each frame
    names its own; the identities here stand for two such sessions."""
    from rps7200.session import Roll

    monkeypatch.setattr(library, "code_identity", lambda: {"session": 1})
    _through_the_session(tmp_path, Roll(
        frames=2, start_at=1, dry_run=dry_run, correct=True, resolution=300,
        meter="none", name="aimed"))
    monkeypatch.setattr(library, "code_identity", lambda: {"session": 2})
    manifest = _through_the_session(tmp_path, Roll(
        frames=1, start_at=3, dry_run=dry_run, extend_walk=dry_run,
        correct=aims, resolution=300, meter="none", name="aimed"))
    by = {f["number"]: f for f in manifest["frames"]}
    assert sorted(by) == [1, 2, 3]
    for n in (1, 2):
        assert by[n]["registration"]["base"]["reader"] == "frame_edges"
        assert by[n]["read_by"] == {"session": 1}, n
    if aims:
        assert by[3]["read_by"] == {"session": 2}
    else:
        assert "base" not in by[3]["registration"]
        assert "read_by" not in by[3]
    assert "code" not in manifest["settings"]


def _in_one_session(tmp_path, *jobs) -> None:
    """``jobs`` run in one session with the demo where the scanner stands,
    and the edge reader the window hands it; none of them may fail."""
    import sys
    import time
    from pathlib import Path

    from rps7200.session import ScanSession

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from tools import frame_edges

    demo = DemoScanner(root=tmp_path / "lib", speed=1e9)
    demo.open()
    s = ScanSession(root=str(tmp_path / "lib"), rolls=str(tmp_path / "rolls"),
                    open_scanner=lambda: demo, verbose=False)
    s.edge_reader = frame_edges.walk_reader
    s.start()
    for job in jobs:
        s.submit(job)
    s.shutdown()
    deadline = time.monotonic() + 60
    events = []
    while time.monotonic() < deadline:
        events += s.poll()
        if any(e.kind == "closed" for e in events):
            break
        time.sleep(0.01)
    s.join(timeout=5)
    assert not [e for e in events if e.kind == "failed"], events


def test_a_commission_leaves_its_walks_aim_as_the_walk_had_it(tmp_path):
    """GUI2-10: a frame held to its position is never aimed, so the sheet's
    nudge tick acted on nothing, and is gone. A commission that holds every
    frame it scans records "aim each frame" as not applicable (None), which
    the reading of a roll's settings passes over: the walk's own answer
    stands, where the roll's False used to untick it on every reopen. Its
    frames carry no reading of the walk's: none was taken. A roll from the
    Roll button records what it was asked."""
    from rps7200.session import (Approved, Roll, aiming_of, aiming_said,
                                 manifest_settings)

    folder = tmp_path / "rolls" / "aimed"
    _in_one_session(tmp_path, Roll(
        frames=3, start_at=1, dry_run=True, correct=True, resolution=300,
        meter="none", name="aimed"))
    survey = json.loads((folder / "survey.json").read_text(encoding="utf-8"))
    assert survey["settings"]["correct"] is True
    references = {n: np.asarray(tiff.read(str(folder / f"prescan{n:02d}.tif")))
                  for n in (1, 2)}
    commission = Roll(
        frames=2, start_at=1, only=(1, 2), resolution=300, infrared=False,
        meter="none", name="aimed",
        approved=tuple(Approved(n, offset_units=0.0, reference=references[n],
                                source="measured") for n in (1, 2)))
    assert aiming_said(commission) is None
    _in_one_session(tmp_path, commission)
    roll = json.loads((folder / "roll.json").read_text(encoding="utf-8"))
    assert roll["settings"]["correct"] is None
    # The run's own entry in `runs` too, which the top is a copy of.
    assert roll["runs"][-1]["settings"]["correct"] is None
    assert manifest_settings(survey, roll)["correct"] is True
    assert [f["number"] for f in roll["frames"]] == [1, 2]
    assert all("base" not in (f.get("registration") or {})
               and "read_by" not in f for f in roll["frames"])

    # What a roll was asked, wherever a frame could be aimed.
    assert aiming_said(Roll(frames=2)) is False
    assert aiming_said(Roll(frames=2, correct=True)) is True
    assert aiming_said(Roll(frames=2, only=(1, 3),
                            approved=(Approved(1),))) is False
    assert aiming_said(Roll(frames=2, approved=(Approved(1),))) is False
    # The same rule from a roll's parts, as the roll tool builds no `Roll`.
    assert aiming_of(False, (1, 2), [2]) is None
    assert aiming_of(False, (1, 2), [2, 3]) is False
    assert aiming_of(False, (1, 2), None) is False, "to the strip's end"
    assert aiming_of(False, (), [1]) is False
    assert aiming_of(True, (1, 2), [1]) is True


# --- the stand-in has to behave like the thing it stands in for -------------
#
# Two real bugs reached the scanner because the demo diverged from it: the
# hold loop was imitated rather than run, so nothing the loop actually does
# was ever exercised without hardware.


def test_the_demo_runs_the_real_hold_loop_not_an_imitation():
    """Bound from DirectScanner, so it cannot drift from the code it stands in
    for. An imitation can never disagree with itself."""
    from rps7200.demo import DemoScanner
    from rps7200.direct import DirectScanner

    assert DemoScanner._hold_to_approved is DirectScanner._hold_to_approved


def test_nudging_the_demo_actually_moves_the_film():
    """The film position, logged and recorded. The picture deliberately does
    not follow it: see `test_a_pass_after_a_move_is_the_stored_bytes_and_the_
    calibration`."""
    from rps7200.demo import DemoScanner

    scanner = DemoScanner("library", speed=1e9)
    before = scanner._film_units
    scanner.nudge_units(4.73)
    assert scanner._film_units > before


def _textured(place):
    """A prescan-shaped picture per strip place, with enough structure for
    the hold loop's correlation to lock on to."""
    rng = np.random.default_rng(place)
    width, height = 428, 287
    base = np.linspace(20, 90, width)[None, :, None] * np.ones((height, 1, 3))
    base = base + 30 * np.sin(np.linspace(0, 9 + place, width))[None, :, None]
    return np.clip(base + rng.normal(0, 5, (height, width, 3)),
                   0, 255).astype(np.uint8)


class _TexturedStrip(DemoScanner):
    """The demo on a strip of `_textured` pictures: no library needed, so the
    hold loop's own tests run in every checkout rather than skipping in all
    of them but one."""

    def __init__(self):
        super().__init__("no-library-here", speed=1e9)

    def _stored(self, kind, film, channels):
        # 300 dpi pictures, as the passes the hold reads are: served as
        # stored at that resolution.
        return {"pixels": _textured(self._position), "dpi": 300,
                "reference": None, "ccd_mask": None, "entry": None,
                "file": "strip"}


def _hold(monkeypatch, frames, approved):
    """Walk `frames` of the textured strip, holding the ones in `approved`
    (index: units), and return what each hold recorded."""
    from conftest import NoWaiting

    from rps7200 import direct
    from rps7200.session import Approved

    monkeypatch.setattr(direct, "time", NoWaiting())
    held = {}
    for rf in _TexturedStrip().scan_roll(
            frames=frames, resolution=300, infrared=False, dry_run=True,
            meter="none",
            approved={i: Approved(i + 1, offset_units=units,
                                  reference=_textured(i))
                      for i, units in approved.items()}):
        if "approved" in rf.registration:
            held[rf.index] = rf.registration["approved"]
    return held


def test_the_demo_records_a_move_with_the_pass_after_it_as_the_driver_does(
        monkeypatch):
    """The move is the driver's `nudge_units`, and so is what it keeps; the demo's
    own passes must hand it on, or the demo's entries say less than the
    scanner's about how a frame was placed."""
    from conftest import NoWaiting

    from rps7200 import direct

    monkeypatch.setattr(direct, "time", NoWaiting())
    scanner = _TexturedStrip()
    answer = scanner.nudge_units(4.73)
    scanner.prescan()
    assert scanner.last_scan_meta["moves_before"] == [
        direct.DirectScanner.move_record(answer)]
    scanner.prescan()
    assert scanner.last_scan_meta["moves_before"] is None


def test_the_demo_leaves_a_move_behind_with_its_frame_as_the_driver_does(
        monkeypatch):
    """A whole-frame move forgets the nudges no pass saw, in the driver; the
    demo's own `advance` and `retreat` must too, or its next frame's entry
    says a move on the last one placed it."""
    from conftest import NoWaiting

    from rps7200 import direct

    monkeypatch.setattr(direct, "time", NoWaiting())
    scanner = _TexturedStrip()
    for move in (scanner.advance, scanner.retreat):
        scanner.nudge_units(4.73)
        assert move() is not None
        scanner.prescan()
        assert scanner.last_scan_meta["moves_before"] is None, move.__name__


def test_a_stop_asked_during_the_demos_metering_is_taken_before_the_pass(
        monkeypatch):
    """The driver's `scan` asks `should_stop` after metering and raises
    before the pass; the demo's swallowed it in ``**kw`` and ran the pass."""
    from conftest import NoWaiting

    from rps7200 import direct
    from rps7200.direct import StoppedBeforePass

    monkeypatch.setattr(direct, "time", NoWaiting())
    scanner = _TexturedStrip()
    passes = []
    take = scanner._take

    def taken(kind, *a, **kw):
        passes.append(kind)
        return take(kind, *a, **kw)

    monkeypatch.setattr(scanner, "_take", taken)
    # Asked once metering has ended: `last_metering` is set as it ends.
    with pytest.raises(StoppedBeforePass, match="after metering"):
        scanner.scan(resolution=300, infrared=False, auto_exposure=True,
                     should_stop=lambda: scanner.last_metering is not None)
    # The probes are passes of their own, and nothing beyond them ran.
    probes = len(passes)
    assert probes and probes == len(scanner.last_metering["rounds"]), \
        "a pass beyond the probes was started"
    # And a pass not stopped runs as before.
    scanner.scan(resolution=300, infrared=False, should_stop=lambda: False)
    assert len(passes) == probes + 1


def test_a_stop_during_the_demos_metering_starts_no_further_probe(
        monkeypatch):
    """The stop reaches the driver's own metering through the demo's `scan`,
    as the driver's `scan` hands it on, and is asked before each probe in
    the driver's words: a stop during the demo's first probe went on
    through every round."""
    from conftest import NoWaiting

    from rps7200 import direct
    from rps7200.direct import StoppedBeforePass

    monkeypatch.setattr(direct, "time", NoWaiting())
    scanner = _TexturedStrip()
    passes = []
    take = scanner._take

    def taken(kind, *a, **kw):
        passes.append(kind)
        return take(kind, *a, **kw)

    monkeypatch.setattr(scanner, "_take", taken)
    with pytest.raises(StoppedBeforePass,
                       match="during metering, before probe round 2"):
        scanner.scan(resolution=300, infrared=False, auto_exposure=True,
                     should_stop=lambda: len(passes) >= 1)
    assert passes == ["scan"], "a second probe or the pass was started"
    with pytest.raises(StoppedBeforePass, match="before probe round 1"):
        scanner.scan(resolution=300, infrared=False, auto_exposure=True,
                     should_stop=lambda: True)
    assert passes == ["scan"]


def test_a_demo_roll_frame_is_filed_as_metered_as_the_drivers_is(monkeypatch):
    """The driver's roll hands each frame the metering that decided it; the
    demo's `scan` must take it the same way, marked simulated as its own
    metered passes are."""
    from conftest import NoWaiting

    from rps7200 import direct

    monkeypatch.setattr(direct, "time", NoWaiting())
    scanner = _TexturedStrip()
    frame = list(scanner.scan_roll(frames=1, resolution=300, infrared=False,
                                   meter="each", shading=False))[0]
    assert frame.error is None, frame.error
    assert frame.meta["exposure_metered"] is True
    assert frame.meta["metering"] == dict(scanner.last_metering,
                                          simulated=True)


def test_a_demo_hold_measures_the_stored_picture_and_so_no_movement(
        monkeypatch):
    """Every pixel the demo hands over is a stored one, and the store holds
    no film beyond the aperture, so the picture does not follow a move. A
    hold therefore sees nothing move and says so, as it would on a
    transport that slipped -- rather than being shown film nobody scanned.
    It names it, `no_effect`: three 4.8-unit moves asked for more than any
    backlash swallows, and the picture did not move."""
    held = _hold(monkeypatch, 2, {0: 4.73, 1: 0.0})
    assert held[0]["outcome"] == "no_effect"
    assert held[0]["moves"] == 3, "it tries until the run says so"
    assert held[0]["final_units"] == pytest.approx(0.0, abs=1e-9)
    assert held[1]["outcome"] == "held"
    assert held[1]["moves"] == 0, "no offset asked for, so nothing to do"


def test_a_frame_is_entered_loaded_forward_so_going_back_costs_backlash():
    """The transport advances into every frame, so the first backward
    command is spent on backlash. The demo forgot the advance at each new
    frame and had no slack to take up, so the film position it logs and
    records was a transport the hardware does not have."""
    # Where the demo says the film is, which the log and the entry record;
    # the picture no longer follows it (`_fit`).
    scanner = DemoScanner("no-library-here", speed=1e9)
    scanner._loaded(1)                         # as an advance leaves it
    scanner.slide(0x01, param=6)               # the first move back
    asked = units_for_param(6)
    assert scanner._film_units == pytest.approx(
        -(asked - DemoScanner.BACKLASH_UNITS))
    scanner._film_units = 0.0
    scanner._loaded(1)
    scanner.slide(0x00, param=6)               # forward: no slack to take up
    assert scanner._film_units == pytest.approx(asked)


def test_the_demo_backlash_is_the_measured_slack():
    """Retyped as `2.2 * 0.1057` once, then taken as `BACKLASH_COMMANDS`
    smallest moves -- 8.5 units, from a rewind's retry budget rather than a
    slack, so raising the rewind's patience would have tripled it. It is the
    slack measured in docs/protocol.md section 11, held in protocol.py."""
    from rps7200 import protocol
    from rps7200.direct import DirectScanner

    assert DemoScanner.BACKLASH_UNITS is protocol.BACKLASH_UNITS
    assert DemoScanner.BACKLASH_UNITS == pytest.approx(3.9)
    # And the move itself is the driver's, arithmetic, cap and answer.
    assert DemoScanner.nudge_units is DirectScanner.nudge_units


#: What the demo's roll sent, frame held to each offset, at b0b546a -- the
#: last commit that held positions in millimetres -- run on the code there
#: with each offset given as ``units * MM_PER_UNIT``. A hold to a stored
#: picture sees nothing move (`test_a_demo_hold_measures_the_stored_picture_
#: and_so_no_movement`), so each frame repeats its first command until the
#: hold calls it: the param is what the offset rounds to, and how many is
#: the loop's own rule. 3.34, 23.34 and -3.34 sit where a half in units is
#: not one in millimetres, and went as params 2, 21 and 2.
SLIDES_AT_B0B546A = [
    (4.73, [(0, 3)] * 3), (-7.57, [(1, 6)] * 2), (3.34, [(0, 2)] * 3),
    (23.34, [(0, 21)] * 2), (25.34, [(0, 23)] * 2), (88.0, [(0, 86)] * 2),
    (120.0, [(0, 87)] * 2), (-0.5, []), (-23.34, [(1, 21)] * 2), (0.34, []),
    (-3.34, [(1, 2)] * 3), (2.84, [(0, 1)] * 3), (-2.84, [(1, 1)] * 3),
    (1.42, []), (1.43, []), (-88.84, [(1, 87)] * 2), (13.34, [(0, 12)] * 2),
    (-45.5, [(1, 44)] * 2)]


@pytest.mark.parametrize(("units", "sent"), SLIDES_AT_B0B546A)
def test_a_demo_hold_sends_what_it_sent_in_millimetres(monkeypatch, units,
                                                       sent):
    """Stored units, read both (Stefan, 2026-10-13): "nothing sent to the
    scanner changes". Every SLIDE a held frame sends, compared with what the
    millimetre code sent for the same offset."""
    from conftest import NoWaiting

    from rps7200 import direct
    from rps7200.session import Approved

    monkeypatch.setattr(direct, "time", NoWaiting())
    strip = _TexturedStrip()
    slid = []
    real = strip.slide

    def slide(action=0x10, param=0x16, value=0):
        slid.append((action, param))
        return real(action, param=param, value=value)

    monkeypatch.setattr(strip, "slide", slide)
    for frame in strip.scan_roll(
            frames=1, resolution=300, infrared=False, dry_run=True,
            meter="none",
            approved={0: Approved(1, offset_units=units,
                                  reference=_textured(0))}):
        assert frame.error is None, frame.error
        assert frame.registration["approved"]["target_units"] == pytest.approx(
            units, abs=1e-3)
    assert slid == sent


#: What a hand Move of each many units sent at b0b546a, through the session
#: and the planner, as above. 100 to 351 units are several commands -- the
#: window asks for one at most, `tools/scan_roll.py --nudge` for more. 704
#: units sent eight then, and nothing since the move past one frame is
#: refused (Stefan's fine-limit decision, 2026-10-13).
MOVES_AT_B0B546A = [
    (3.34, [(0, 2)]), (-3.34, [(1, 2)]), (23.34, [(0, 21)]), (0.34, []),
    (1.42, [(0, 1)]), (1.43, [(0, 1)]), (2.84, [(0, 1)]), (88.84, [(0, 87)]),
    (100.0, [(0, 87), (0, 9)]), (-200.0, [(1, 87), (1, 87), (1, 20)]),
    (351.0, [(0, 87)] * 3 + [(0, 83)]), (704.0, []),
    (25.345, [(0, 24)]), (48.5, [(0, 47)])]


@pytest.mark.parametrize(("units", "sent"), MOVES_AT_B0B546A)
def test_a_move_through_the_session_sends_what_it_sent_in_millimetres(
        tmp_path, units, sent):
    from rps7200.session import Move

    demo = DemoScanner("no-library-here", speed=1e9)
    slid = []
    real = demo.slide

    def slide(action=0x10, param=0x16, value=0):
        slid.append((action, param))
        return real(action, param=param, value=value)

    demo.slide = slide
    _through_a_session(demo, tmp_path, [Move(units=units)])
    assert slid == sent


def test_the_demos_slide_logs_its_move_in_units():
    """The pretend transport's own line: param 6 is 7.84 units, said as the
    driver says a distance (`protocol.say`)."""
    lines = []
    scanner = DemoScanner("no-library-here", speed=1e9)
    scanner.log_hook = lines.append
    scanner.slide(0x00, param=6)
    moved = [line for line in lines if "slide sub-frame" in line]
    assert moved and "+7.8 units (param 6)" in moved[-1], moved
    assert not any(" mm" in line for line in lines), lines


def test_one_frame_is_made_to_miss_on_purpose(monkeypatch):
    """A flag nobody has ever seen fire is a flag nobody trusts. The demo has
    a frame whose transport slips, so `no_effect` and the end-of-roll
    warning can be watched rather than taken on faith."""
    slipping = DemoScanner("no-library-here")._slipping_index
    out = _hold(monkeypatch, slipping + 1, {slipping: 7.57})[slipping]
    assert out["outcome"] == "no_effect"
    assert out["moves"] == 2, "7.8 units twice and nothing moved"


# --- the carriage: a pass after an RGBI scan comes back bottom-up ------------


def picture_entry(root, channels=4, lines=10, width=8):
    """An entry whose rows differ, so reading it bottom-up would show."""
    from rps7200.direction import encode_index

    rng = np.random.default_rng(3)
    image = rng.integers(0, 65535, (lines, width, channels), dtype=np.uint16)
    meta = {"resolution_dpi": 900, "channels": channels, "film": "negative",
            "channel_order": list("RGBI"[:channels]), "width": width,
            "height": lines, "bytes_per_line": width * 2, "depth": 16}
    path = library.save(
        image, meta, root=root, film=FilmNotes(frame="demo"),
        raw=encode_index(image),
        raw_layout={"format": "index", "bytes_per_line": width * 2,
                    "line_stride": width * 2 + 2, "index_header": 2,
                    "width": width, "lines": lines, "channels": channels})
    return path, image


def _read(meta):
    return (meta.get("read_direction") or {}).get("direction")


def test_the_pass_after_an_rgbi_scan_is_read_bottom_up_and_shown_upright(tmp_path):
    _, truth = picture_entry(tmp_path)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    first, meta = s.scan(resolution=900, infrared=True)
    second, again = s.scan(resolution=900, infrared=True)
    third, last = s.scan(resolution=900, infrared=True)
    s.close()
    assert [_read(m) for m in (meta, again, last)] == ["forward", "reversed", "forward"]
    for image in (first, second, third):
        assert np.array_equal(image, truth), "every pass is shown upright"
    assert again["carriage_state"]["far_end"] is True


def test_an_rgb_pass_leaves_the_carriage_at_home(tmp_path):
    picture_entry(tmp_path)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    s.scan(resolution=900, infrared=False)
    s.prescan(film="negative")
    assert _read(s.last_scan_meta) == "forward"
    s.scan(resolution=900, infrared=True)
    s.prescan(film="negative")
    assert _read(s.last_scan_meta) == "reversed", "the prescan after an RGBI scan"
    s.prescan(film="negative")
    assert _read(s.last_scan_meta) == "forward", "and the one after that is home"
    s.close()


def test_the_carriage_takes_its_rule_from_the_driver(tmp_path, monkeypatch):
    """`DirectScanner.byte14_for` decides whether a pass leaves the carriage
    at the far end; the demo asks it rather than keeping its own copy."""
    from rps7200.direct import DirectScanner

    picture_entry(tmp_path)
    monkeypatch.setattr(DirectScanner, "byte14_for", staticmethod(lambda passes: 0x10))
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    s.scan(resolution=900, infrared=True)
    s.prescan(film="negative")
    s.close()
    assert _read(s.last_scan_meta) == "forward"


def test_a_pass_read_bottom_up_files_bytes_that_agree_with_its_record(tmp_path):
    """The stored bytes are reversed the way the carriage reverses them, so
    the entry decodes to what was shown and its record matches its tags."""
    picture_entry(tmp_path)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    s.scan(resolution=900, infrared=True)
    _, meta = s.scan(resolution=900, infrared=True, keep_raw=True)
    capture = s.capture_record()
    s.close()
    assert _read(meta) == "reversed" and capture["raw"] is not None
    out = library.save(s.last_pixels_raw, meta, root=tmp_path / "out",
                       film=FilmNotes(), **capture)
    _, verdict = library.reconstruct(out)
    assert verdict.startswith("identical"), verdict


# -- a second roll in one session reads other pictures ------------------------


def _shown(frames):
    """Which picture each frame showed, by its prescan's bytes."""
    return [f.prescan.tobytes() for f in frames]


def test_the_first_roll_is_the_one_it_always_was(tmp_path):
    for n in range(5):
        _walkable(tmp_path, f"e{n}", seed=n + 1)
    with DemoScanner(root=tmp_path, speed=100000.0, seed=1) as a:
        first = _shown(a.scan_roll(frames=5, dry_run=True))
    with DemoScanner(root=tmp_path, speed=100000.0, seed=2) as b:
        again = _shown(b.scan_roll(frames=5, dry_run=True))
    assert first == again, "a fresh session opens on the library's own strip"


def test_a_second_roll_reads_a_new_strip_and_fresh_pictures_first(tmp_path):
    """Stefan: another roll in the same session reads other pictures. With
    more pictures than one strip holds, the second strip starts from the ones
    not shown yet."""
    for n in range(8):
        _walkable(tmp_path, f"e{n}", seed=n + 1)
    with DemoScanner(root=tmp_path, speed=100000.0, seed=3) as s:
        s.LAST_POSITION = 3                    # a four-frame strip of eight
        first = _shown(s.scan_roll(frames=4, dry_run=True))
        for _ in range(4):
            s.retreat()
        second = _shown(s.scan_roll(frames=4, dry_run=True))
    assert len(set(first)) == len(set(second)) == 4
    assert not set(first) & set(second), "the unseen four come first"


def test_a_new_strip_repeats_pictures_only_in_other_places(tmp_path):
    for n in range(5):
        _walkable(tmp_path, f"e{n}", seed=n + 1)
    with DemoScanner(root=tmp_path, speed=100000.0, seed=4) as s:
        first = _shown(s.scan_roll(frames=5, dry_run=True))
        for _ in range(5):
            s.retreat()
        second = _shown(s.scan_roll(frames=5, dry_run=True))
    assert sorted(first) == sorted(second), "the same five pictures"
    assert first != second, "laid out differently"


def test_a_walk_further_along_the_strip_reads_the_same_strip(tmp_path):
    """A walk of 1 to 4, then of 5 and 6 added to the same sheet: the second
    starts past frame 1, which is more of the strip in the transport, not a
    new one -- or the sheet would put another strip's pictures on 5 and 6."""
    for n in range(8):
        _walkable(tmp_path, f"e{n}", seed=n + 1)
    with DemoScanner(root=tmp_path, speed=100000.0, seed=6) as s:
        s.LAST_POSITION = 5                    # a six-frame strip of eight
        first = _shown(s.scan_roll(frames=4, dry_run=True))
        s.advance()
        further = _shown(s.scan_roll(frames=2, first_index=4, dry_run=True))
        for _ in range(5):
            s.retreat()
        # Chosen frames always read the strip that was walked.
        whole = _shown(s.scan_roll(frames=6, only=tuple(range(6)),
                                   dry_run=True))
    assert whole == first + further


def test_scanning_chosen_frames_scans_the_strip_that_was_walked(tmp_path):
    """The contact sheet's positions belong to the pictures it showed. A roll
    commissioned from it must not find other ones in the transport."""
    for n in range(5):
        _walkable(tmp_path, f"e{n}", seed=n + 1)
    with DemoScanner(root=tmp_path, speed=100000.0, seed=5) as s:
        s.scan_roll(frames=1, dry_run=True).__next__()     # an earlier roll
        for _ in range(1):
            s.retreat()
        walked = _shown(s.scan_roll(frames=5, dry_run=True))
        for _ in range(5):
            s.retreat()
        chosen = list(s.scan_roll(frames=5, only=(1, 3), dry_run=True))
    assert [f.prescan.tobytes() for f in chosen] == [walked[1], walked[3]]


def test_a_roll_the_driver_refuses_lays_no_strip(tmp_path):
    """The driver's loop refuses infrared on film blind to it, and an unknown
    meter mode, on its first step. The demo had laid a new strip and counted
    the roll before that step, so a refused roll used up a strip: frames then
    chosen on the sheet were scanned from pictures nobody walked, and the
    roll after the operator fixed his settings showed a third set."""
    for n in range(8):
        _walkable(tmp_path, f"e{n}", seed=n + 1)

    def session(refuse):
        with DemoScanner(root=tmp_path, speed=100000.0, seed=3) as s:
            s.LAST_POSITION = 3                # a four-frame strip of eight
            first = _shown(s.scan_roll(frames=4, dry_run=True))
            for _ in range(4):
                s.retreat()
            if refuse:
                rolls, strips = s._rolls, dict(s._strips)
                with pytest.raises(ValueError, match="infrared is blind"):
                    list(s.scan_roll(frames=4, dry_run=True, infrared=True,
                                     film="bw"))
                with pytest.raises(ValueError, match="unknown meter mode"):
                    list(s.scan_roll(frames=4, dry_run=True, meter="sometimes"))
                assert (s._rolls, s._strips) == (rolls, strips)
            chosen = _shown(s.scan_roll(frames=4, only=(1, 3), dry_run=True))
            for _ in range(3):
                s.retreat()
            second = _shown(s.scan_roll(frames=4, dry_run=True))
        return first, chosen, second

    first, chosen, second = session(refuse=True)
    assert chosen == [first[1], first[3]], "the strip that was walked"
    assert second == session(refuse=False)[2], "the second set, not a third"


# -- the pictures a later roll can draw on: every library, one per photograph -


def _photograph(seed, h=60, w=90):
    """A picture with structure across and down, so a shift is still it."""
    rng = np.random.default_rng(seed)
    base = rng.random((h // 6, w // 6, 3))
    big = np.kron(base, np.ones((6, 6, 1)))
    return (big * 50000 + 2000).astype(np.uint16)


def _scan_only(root, seed, shift=0, raw=True):
    """An entry with no stored prescan: only a 300 dpi scan of ``seed``'s picture."""
    from rps7200.direction import encode_index

    image = np.roll(_photograph(seed), shift, axis=1)
    h, w = image.shape[:2]
    meta = {"resolution_dpi": 300, "channels": 3, "film": "negative",
            "channel_order": ["R", "G", "B"], "width": w, "height": h,
            "bytes_per_line": w * 2, "depth": 16}
    extra = ({"raw": encode_index(image),
              "raw_layout": {"format": "index", "bytes_per_line": w * 2,
                             "line_stride": w * 2 + 2, "index_header": 2,
                             "width": w, "lines": h, "channels": 3}}
             if raw else {})
    return library.save(image, meta, root=root, film=FilmNotes(frame=f"p{seed}"),
                        **extra), image


def test_the_libraries_beside_one_are_found_with_their_nested_ones(tmp_path):
    from rps7200.demo import libraries_beside

    first, second = tmp_path / "library", tmp_path / "library 2"
    _scan_only(first, 1)
    _scan_only(second, 2)
    _scan_only(second / "600dpi", 3)
    (tmp_path / "library-old").mkdir()
    assert libraries_beside(first) == [first, second, second / "600dpi"]


@pytest.mark.parametrize("layout", ["one level", "two levels"])
def test_the_demo_never_draws_a_picture_from_the_trash(tmp_path, layout):
    """NEW-T3: any folder holding */scan.json was taken for a library, and a
    library's trash held one level deep would have been: the demo drew its
    pictures from deleted entries. Dot folders are passed over, and the
    trash is two levels deep besides."""
    from rps7200.demo import libraries_beside

    first = tmp_path / "library"
    entry, _image = _scan_only(first, 1)
    gone, _image = _scan_only(first, 2)
    if layout == "one level":
        (first / library.TRASH).mkdir()
        gone.rename(first / library.TRASH / gone.name)
    else:
        library.trash(first, [gone], by="a test")
    assert libraries_beside(first) == [first]
    assert [r["id"] for r in library.entries(first)] == [entry.name]


def test_one_photograph_scanned_twice_is_one_picture(tmp_path):
    """Two scans of one frame differ by where the frame sat in the aperture."""
    from rps7200.demo import group_pictures, picture_signature

    a, _ = _scan_only(tmp_path, 7)
    b, _ = _scan_only(tmp_path, 7, shift=12)
    c, _ = _scan_only(tmp_path, 8)
    labels = group_pictures([picture_signature(p) for p in (a, b, c)])
    assert labels[0] == labels[1] != labels[2]


def test_a_second_roll_draws_its_photographs_from_every_library(tmp_path):
    first, second = tmp_path / "library", tmp_path / "library 2"
    for n in range(2):
        _walkable(first, f"e{n}", seed=n + 1)
    twenty = _scan_only(second, 20)[0]
    elsewhere = {twenty, _scan_only(second, 21)[0], _scan_only(second, 22)[0]}
    again, _ = _scan_only(second, 20, shift=10)          # the same photograph again
    with DemoScanner(root=first, speed=100000.0, seed=6,
                     libraries=[first, second]) as s:
        s.LAST_POSITION = 2
        list(s.scan_roll(frames=2, dry_run=True))
        for _ in range(2):
            s.retreat()
        list(s.scan_roll(frames=3, dry_run=True))
        strip = s._strips["negative"]
    assert len(strip) == 3
    assert set(strip) <= elsewhere | {again}, "the three unseen photographs"
    assert len([p for p in strip if p in (twenty, again)]) == 1, (
        "one photograph appears once, whichever of its entries shows it")


def test_an_entry_without_bytes_shows_its_own_picture(tmp_path):
    """Nothing to decode, so its stored scan -- not another entry's picture."""
    path, image = _scan_only(tmp_path, 9, raw=False)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    got = s._decode(path)
    s.close()
    assert got is not None and np.array_equal(got["pixels"], image)
    assert got["file"] == "scan.tif", "and says that is what it read"


def test_the_likenesses_are_kept_between_sessions(tmp_path, monkeypatch):
    from rps7200 import demo

    for n in range(3):
        _scan_only(tmp_path / "lib", 30 + n)
    cache = tmp_path / "demo" / "pictures.npz"
    with DemoScanner(tmp_path / "lib", speed=1e9, cache=cache) as s:
        s._signing.join()
    assert cache.exists()
    monkeypatch.setattr(demo, "picture_signature",
                        lambda entry: pytest.fail("read again despite the cache"))
    with DemoScanner(tmp_path / "lib", speed=1e9, cache=cache) as s:
        s._signing.join()
        assert len(s._signatures) == 3


@pytest.mark.parametrize("damage", [b"", b"PK\x03\x04 cut short"])
def test_a_damaged_likeness_cache_is_measured_again(tmp_path, damage):
    """Quitting while the cache was written left it empty or truncated; the
    load raised what it did not catch, the signing thread died, and every
    later strip drew on the first one's pictures, launch after launch."""
    for n in range(3):
        _scan_only(tmp_path / "lib", 30 + n)
    cache = tmp_path / "demo" / "pictures.npz"
    cache.parent.mkdir(parents=True)
    cache.write_bytes(damage)
    with DemoScanner(tmp_path / "lib", speed=1e9, cache=cache) as s:
        s._signing.join()
        assert len(s._signatures) == 3
    with np.load(cache) as data:                 # and written back whole
        assert len(data["paths"]) == 3
    assert not list(cache.parent.glob("*.part"))


def test_a_refiled_picture_is_not_given_its_old_likeness(tmp_path):
    """Keyed by path alone, an entry whose picture was rewritten -- by
    migrate-raw, or a prescan turned upright -- kept the likeness of what it
    used to hold, for good."""
    import os

    from rps7200 import demo, tiff

    path, _ = _scan_only(tmp_path / "lib", 30)
    cache = tmp_path / "demo" / "pictures.npz"
    with DemoScanner(tmp_path / "lib", speed=1e9, cache=cache) as s:
        s._signing.join()
        before = s._signatures[path]
    other = _photograph(77)
    tiff.write(str(path / "scan.tif"), other)
    stat = (path / "scan.tif").stat()
    os.utime(path / "scan.tif", ns=(stat.st_atime_ns,
                                    stat.st_mtime_ns + 10**9))
    with DemoScanner(tmp_path / "lib", speed=1e9, cache=cache) as s:
        s._signing.join()
        after = s._signatures[path]
    assert not np.array_equal(before, after)
    assert np.array_equal(after, demo.picture_signature(path))
    with np.load(cache) as data:
        # And the old likeness goes: kept, the file only ever grew.
        assert len(data["paths"]) == 1


def test_another_windows_half_written_cache_is_left_alone(tmp_path):
    """Two demo windows share the cache. Both wrote it beside itself under
    one fixed name, so they wrote into the same file at once and one renamed
    the mixture over the cache. Each writes under a name of its own now."""
    for n in range(3):
        _scan_only(tmp_path / "lib", 30 + n)
    cache = tmp_path / "demo" / "pictures.npz"
    cache.parent.mkdir(parents=True)
    theirs = cache.with_name(f".{cache.name}.part")
    theirs.write_bytes(b"another window, half way through")
    with DemoScanner(tmp_path / "lib", speed=1e9, cache=cache) as s:
        s._signing.join()
    assert theirs.read_bytes() == b"another window, half way through"
    with np.load(cache) as data:
        assert len(data["paths"]) == 3
    assert [p.name for p in cache.parent.glob("*.part")] == [theirs.name]


def test_another_librarys_likenesses_are_kept(tmp_path):
    """Pruning drops what the libraries read here no longer hold, and only
    that: a window showing other libraries shares the file."""
    for n in range(2):
        _scan_only(tmp_path / "one", 30 + n)
        _scan_only(tmp_path / "two", 40 + n)
    cache = tmp_path / "demo" / "pictures.npz"
    for lib in ("one", "two"):
        with DemoScanner(tmp_path / lib, speed=1e9, cache=cache) as s:
            s._signing.join()
    with np.load(cache) as data:
        assert len(data["paths"]) == 4


# -- what the demo files: raw pixels, corrected last, as the scanner does -----
#
# The demo corrected every picture as it decoded it and kept nothing else, so
# the session filed corrected pixels as raw -- beside the stored entry's
# reference, which then corrected them a second time on every view and export.
# A branch the scanner never takes, and the one that hid the window's own bug
# of that shape. These hold the stand-in to `DirectScanner.scan`'s contract.


def calibrated_entry(root, lines=8, width=12, channels=3, dpi=900,
                     prescan=None, seed=5, high=60000, image=None):
    """An entry as the scanner files one: raw pixels, their bytes, and the
    reference and mask that correct them.

    The reference varies column to column and the mask reads every other CCD
    column, as a pass below the native resolution does -- so a correction
    applied at the wrong columns shows, where a flat one would hide it.
    ``image`` is the raw pass itself, where a test wants one of its own
    (``lines``, ``width`` and ``channels`` then follow it).
    """
    from rps7200.direction import encode_index
    from rps7200.shading import MASK_USED, ShadingReference

    rng = np.random.default_rng(seed)
    if image is None:
        image = rng.integers(2000, high, (lines, width, channels),
                             dtype=np.uint16)
    lines, width, channels = image.shape
    ccd = 2 * width + 4
    mask = bytearray([0x70]) * ccd
    for j in range(width):
        mask[1 + 2 * j] = MASK_USED
    reference = ShadingReference(
        ref={c: rng.uniform(30000, 45000, ccd) for c in range(4)},
        mean={c: 40000.0 for c in range(4)},
        pixels_per_line=ccd,
        dark={c: rng.uniform(100, 300, ccd) for c in range(4)},
        dark_mean={c: 170.0 for c in range(4)},
    )
    meta = {"resolution_dpi": dpi, "channels": channels, "film": "negative",
            "channel_order": list("RGBI"[:channels]), "width": width,
            "height": lines, "bytes_per_line": width * 2, "depth": 16}
    path = library.save(
        image, meta, root=root, film=FilmNotes(frame="demo"),
        reference=reference, ccd_mask=bytes(mask), prescan=prescan,
        raw=encode_index(image),
        raw_layout={"format": "index", "bytes_per_line": width * 2,
                    "line_stride": width * 2 + 2, "index_header": 2,
                    "width": width, "lines": lines, "channels": channels})
    return path, image, reference, bytes(mask)


def test_a_pass_is_corrected_last_and_its_raw_pixels_kept(tmp_path):
    from rps7200.shading import apply_shading

    _, truth, reference, mask = calibrated_entry(tmp_path)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, meta = s.scan(resolution=900, infrared=False, keep_raw=True)
    capture = s.capture_record()
    s.close()
    assert np.array_equal(s.last_pixels_raw, truth), "the decode, before correction"
    expected, _ = apply_shading(truth, reference, mask)
    assert np.array_equal(image, expected)
    assert not np.array_equal(image, truth), "and a correction did run"
    assert meta["shading"] is not None and meta["shading_skipped"] is None
    # the stored pass's own mask, since every column is where it measured it
    assert capture["ccd_mask"] == mask


def test_a_resized_pass_is_corrected_where_its_columns_came_from(tmp_path):
    """Half the resolution shows every other stored column. Each is corrected
    by the reference column that measured it, and what is filed gives the
    same picture back."""
    from rps7200.shading import apply_shading

    _, truth, reference, mask = calibrated_entry(tmp_path)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, meta = s.scan(resolution=450, infrared=False, keep_raw=True)
    capture = s.capture_record()
    s.close()
    whole, whole_report = apply_shading(truth, reference, mask)
    rows, columns = np.arange(4) * 2, np.arange(6) * 2
    # Each picture is dimmed only as far as its own highlights need, so the
    # half and the whole can carry different factors: the columns are what
    # is checked here, the factor taken out of both.
    half_scale = meta["shading"].get("headroom_scale", 1.0)
    expected = (whole[np.ix_(rows, columns)].astype(np.float64)
                / whole_report["headroom_scale"] * half_scale)
    # The reported factor is rounded to four places: a few counts at the top.
    assert np.allclose(image[..., :3], expected[..., :3], rtol=2e-4, atol=2)
    assert np.array_equal(image[..., 3:], whole[np.ix_(rows, columns)][..., 3:])
    assert np.array_equal(s.last_pixels_raw, truth[np.ix_(rows, columns)])
    out = library.save(s.last_pixels_raw, meta, root=tmp_path / "out",
                       film=FilmNotes(), **capture)
    assert np.array_equal(library.corrected(out)[0], image)
    assert library.reconstruct(out)[1].startswith("identical")


def test_a_demo_entry_says_how_it_was_drawn_from_its_source(tmp_path):
    """Only `demo` and the source's name were recorded: not the fitted
    shape, the simulated film's shift, a made-up infrared plane or a
    reference resampled to the pass -- so a demo entry could not be told
    from a scan by its parts, nor re-derived from its source."""
    calibrated_entry(tmp_path)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    s.nudge_units(85.1)           # a column of this 6-wide pass is 57 units
    _image, meta = s.scan(resolution=450, infrared=True, keep_raw=True)
    capture = s.capture_record()
    s.close()
    fit = meta["demo_fit"]
    assert fit["source_shape"] == [8, 12] and fit["shape"] == [4, 6]
    assert fit["infrared_synthesized"] is True
    assert fit["reference"] == "resampled"
    assert "column_shift" not in fit, "the picture is never moved"
    assert fit["film_units"] > 0, "where the film is, all the same"
    out = library.save(s.last_pixels_raw, meta, root=tmp_path / "out",
                       film=FilmNotes(), **capture)
    record = json.loads((out / "scan.json").read_text(encoding="utf-8"))
    assert record["extra"]["demo_fit"] == fit


def test_a_pass_after_a_move_is_the_stored_bytes_and_the_calibration(
        tmp_path):
    """Moved, a pass showed film the store never held: the far edge wrapped
    round, and after that its edge column repeated as a band of streaks down
    every aimed frame. Every pixel is the stored one, corrected by the
    calibration, and nothing else."""
    from rps7200.shading import apply_shading

    _, truth, reference, mask = calibrated_entry(tmp_path)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    s.nudge_units(85.1)
    image, meta = s.scan(resolution=900, infrared=False, keep_raw=True)
    capture = s.capture_record()
    s.close()
    assert s._film_units != 0
    whole, _ = apply_shading(truth, reference, mask)
    assert np.array_equal(image, whole)
    out = library.save(s.last_pixels_raw, meta, root=tmp_path / "out",
                       film=FilmNotes(), **capture)
    assert np.array_equal(library.corrected(out)[0], image)


def test_a_prescan_from_a_stored_tiff_carries_nothing_of_the_pass_before(
        tmp_path, pass_shapes):
    """A stored prescan has no bytes and no calibration of its own. It used
    to hand over whatever the previous decode had left: that pass's bytes,
    reference and mask, filed beside pixels they do not describe. And it is
    the picture as it was shown, corrected when it was taken, so it has no
    raw pixels to hand over either: it used to be passed off as a raw read."""
    rng = np.random.default_rng(8)
    stored = rng.integers(0, 255, (6, 9, 3), dtype=np.uint8)
    pass_shapes({300: (6, 9)})                        # a 300 dpi prescan's width
    calibrated_entry(tmp_path)                        # the pass before: negative
    entry(tmp_path, film="bw", prescan=stored)        # no reference: its prescan.tif
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    s.scan(resolution=900, infrared=False, keep_raw=True)
    assert s.capture_record()["reference"] is not None, "the pass before had one"
    image, _ = s.prescan(keep_raw=True, film="bw")
    capture = s.capture_record()
    s.close()
    assert np.array_equal(image, stored)
    assert s.last_pixels_raw is None, "corrected when kept: no raw pixels behind it"
    assert capture == {"reference": None, "ccd_mask": None, "raw": None,
                       "raw_layout": None}
    meta = s.last_scan_meta
    # The report says a correction ran -- which is what makes the session
    # file these pixels labelled corrected -- and nothing says one was missed.
    assert meta["shading"] and meta["shading_skipped"] is None
    assert meta["demo_source"]["file"] == "prescan.tif"


def test_a_prescan_kept_raw_on_purpose_is_handed_over_raw(tmp_path, pass_shapes):
    """A roll taken with --no-shading ran its prescans raw too, so the
    `prescan.tif` beside its frames is raw. Handed over as corrected, it was
    filed as a corrected picture that never was."""
    from rps7200.demo import UNCALIBRATED_SOURCE

    stored = np.random.default_rng(8).integers(0, 255, (6, 9, 3), dtype=np.uint8)
    pass_shapes({300: (6, 9)})                        # a 300 dpi prescan's width
    entry(tmp_path, film="bw", prescan=stored, skipped="raw on purpose")
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, _ = s.prescan(keep_raw=True, film="bw")
    s.close()
    assert np.array_equal(image, stored)
    assert s.last_pixels_raw is not None, "a raw read, handed over as one"
    assert np.array_equal(s.last_pixels_raw, stored)
    meta = s.last_scan_meta
    assert meta["shading"] is None
    assert meta["shading_skipped"] == UNCALIBRATED_SOURCE
    assert meta["demo_source"]["file"] == "prescan.tif"


def test_a_prescan_is_drawn_from_the_raw_bytes_where_they_can_be_corrected(
        tmp_path):
    """The demo's commonest prescan: an entry with a stored prescan, raw bytes
    and a reference. The stored `prescan.tif` is corrected already, and was
    served as this pass's raw read -- filed as raw pixels that were not. The
    scan's raw bytes, fitted to the framing pass and corrected last, are a raw
    read like any other."""
    stored = np.random.default_rng(8).integers(0, 255, (6, 9, 3), dtype=np.uint8)
    source, truth, reference, mask = calibrated_entry(tmp_path, prescan=stored)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, _ = s.prescan(keep_raw=True)
    meta, capture = s.last_scan_meta, s.capture_record()
    s.close()
    assert meta["demo_source"] == {"entry": source.name, "file": "raw.bin.gz"}
    assert capture["reference"] is not None and capture["raw"] is not None
    assert meta["shading"] is not None and meta["shading_skipped"] is None
    assert image.dtype == np.uint8 and image.shape == (3, 4, 3)
    assert not np.array_equal(s.last_pixels_raw, image), "a correction ran"
    out = library.save(s.last_pixels_raw, meta, root=tmp_path / "out",
                       film=FilmNotes(), **capture)
    assert library.reconstruct(out)[1].startswith("identical")
    assert np.array_equal(library.corrected(out)[0], image)


def test_a_pass_nothing_calibrates_says_it_went_uncorrected(tmp_path):
    """A shading=True pass from an entry filed without a reference comes back
    uncorrected. It used to say neither that it was corrected nor why not --
    the record of a pass that needed no correction, which the real one never
    hands back: it refuses instead."""
    from rps7200.direct import SHADING_SKIPPED_EXPLICIT

    _, truth = entry(tmp_path)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, meta = s.scan(resolution=900, infrared=False, keep_raw=True)
    capture = s.capture_record()
    s.close()
    assert np.array_equal(image, truth)
    assert meta["shading"] is None
    assert meta["shading_skipped"], "why it went uncorrected"
    assert meta["shading_skipped"] != SHADING_SKIPPED_EXPLICIT, "not by choice"
    out = library.save(s.last_pixels_raw, meta, root=tmp_path / "out",
                       film=FilmNotes(), **capture)
    assert library.corrected(out)[1]["corrected"] == "raw -- correction was asked for"


def test_what_a_demo_session_files_is_raw_and_reconstructs(tmp_path):
    """The whole of the real software, with the demo where the scanner is: a
    prescan, a scan at the stored resolution, a resized one and a metered
    RGBI one. Every entry holds raw pixels labelled raw, re-decodes to
    exactly them, corrects to exactly what the window was shown, and says it
    came from the demo and from which stored picture."""
    import time
    from pathlib import Path

    from rps7200.session import Prescan, Scan, ScanSession

    source, *_ = calibrated_entry(tmp_path / "lib")
    demo = DemoScanner(tmp_path / "lib", speed=1e9)
    session = ScanSession(root=str(tmp_path / "demo-library"),
                          rolls=str(tmp_path / "rolls"),
                          reference=str(tmp_path / "shading.npz"),
                          open_scanner=lambda: demo, verbose=False)
    session.start()
    for job in (Prescan(resolution=300),
                Scan(resolution=900, infrared=False, auto_exposure=False),
                Scan(resolution=450, infrared=False, auto_exposure=False),
                Scan(resolution=900, infrared=True)):
        session.submit(job)
    session.shutdown()
    events = []
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        batch = session.poll()
        events += batch
        if any(e.kind == "closed" for e in batch):
            break
        time.sleep(0.01)
    session.join(timeout=5)

    assert not [e.text for e in events if e.kind == "failed"]
    shown = {e.result.seq: e.result.image for e in events if e.kind == "result"}
    filed = {e.done: e.text for e in events if e.kind == "filed"}
    assert len(filed) == 4
    records = []
    for seq, path in filed.items():
        record = json.loads((Path(path) / "scan.json").read_text(encoding="utf-8"))
        records.append(record)
        assert record["image"]["corrections_applied"] == [], path
        assert library.reconstruct(path)[1].startswith("identical"), path
        assert np.array_equal(library.corrected(path)[0], shown[seq]), path
        assert record["extra"]["demo"] is True
        assert record["extra"]["demo_source"]["entry"] == source.name
    assert any(r["metering"] for r in records), "the RGBI scan metered itself"
    # Metered on stored pictures that ignore the exposure, and filed saying so.
    assert all(r["metering"]["simulated"] is True
               for r in records if r["metering"])


def _through_a_session(demo, root, jobs):
    """Run ``jobs`` through the real session with ``demo`` at the seam; the
    events, once it has closed."""
    import time

    from rps7200.session import ScanSession

    session = ScanSession(root=str(root / "demo-library"),
                          rolls=str(root / "rolls"),
                          reference=str(root / "shading.npz"),
                          open_scanner=lambda: demo, verbose=False)
    session.start()
    for job in jobs:
        session.submit(job)
    session.shutdown()
    events = []
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        batch = session.poll()
        events += batch
        if any(e.kind == "closed" for e in batch):
            break
        time.sleep(0.01)
    session.join(timeout=5)
    return events


def test_a_demo_prescan_is_filed_as_what_it_is(tmp_path):
    """Through the session, as the window files one. An entry with a stored
    prescan and a reference used to have its corrected `prescan.tif` filed as
    raw pixels with no correction recorded -- CLAUDE.md's 26 prescans, rebuilt
    for every demo prescan and walk frame. Now it is a raw read with its
    reference, and verify finds nothing; a `prescan.tif` with nothing to
    correct behind it is filed as the corrected picture it is."""
    from pathlib import Path

    from rps7200.session import Prescan

    stored = np.random.default_rng(8).integers(0, 255, (6, 9, 3), dtype=np.uint8)
    calibrated_entry(tmp_path / "lib", prescan=stored)
    entry(tmp_path / "lib", film="bw", prescan=stored)   # raw, no reference
    events = _through_a_session(
        DemoScanner(tmp_path / "lib", speed=1e9), tmp_path,
        [Prescan(film="negative"), Prescan(film="bw")])
    assert not [e.text for e in events if e.kind == "failed"]
    shown = {e.result.seq: e.result.image for e in events if e.kind == "result"}
    filed = {e.done: Path(e.text) for e in events if e.kind == "filed"}
    assert len(filed) == 2
    raw_read, kept = filed[min(filed)], filed[max(filed)]

    record = json.loads((raw_read / "scan.json").read_text(encoding="utf-8"))
    assert record["extra"]["demo_source"]["file"] == "raw.bin.gz"
    assert record["image"]["corrections_applied"] == []
    assert record["calibration"]["shading"] == "shading.npz"
    assert library.reconstruct(raw_read)[1].startswith("identical")
    assert np.array_equal(library.corrected(raw_read)[0], shown[min(filed)])

    record = json.loads((kept / "scan.json").read_text(encoding="utf-8"))
    assert record["extra"]["demo_source"]["file"] == "prescan.tif"
    assert record["image"]["corrections_applied"] == ["shading"]
    assert record["raw"]["file"] is None, "no bytes stand behind it"
    image, said = library.corrected(kept)
    assert said["corrected"] == "already"
    assert np.array_equal(image, shown[max(filed)])

    # The raw read is clean; the kept picture says only what is true of it.
    assert library.verify(tmp_path / "demo-library") == [
        f"{kept.name}: no raw bytes, so it cannot be re-decoded"]


def test_a_demo_walk_of_calibrated_entries_is_filed_as_raw_reads(tmp_path):
    """The demo's commonest walk on a real library: every frame's entry has
    raw bytes and a reference, so every walk prescan is drawn from the bytes
    and corrected last. Each is filed as the raw read it is, reconstructs
    identically, and corrects to the picture the sheet was shown."""
    from pathlib import Path

    from rps7200.session import Roll

    for n in range(3):
        stored = np.random.default_rng(n).integers(0, 255, (6, 9, 3),
                                                   dtype=np.uint8)
        calibrated_entry(tmp_path / "lib", prescan=stored, seed=n + 11)
    events = _through_a_session(
        DemoScanner(tmp_path / "lib", speed=1e9), tmp_path,
        [Roll(frames=3, resolution=900, dry_run=True, name="walk")])
    assert not [e.text for e in events if e.kind == "failed"]
    filed = [Path(e.text) for e in events if e.kind == "filed"]
    assert len(filed) == 3
    for path in filed:
        record = json.loads((path / "scan.json").read_text(encoding="utf-8"))
        assert record["extra"]["demo_source"]["file"] == "raw.bin.gz", path
        assert record["image"]["corrections_applied"] == [], path
        assert library.reconstruct(path)[1].startswith("identical"), path
    shown = [tiff.read(str(p)) for p in
             sorted((tmp_path / "rolls" / "walk").glob("prescan0*.tif"))]
    assert len(shown) == 3
    for path, picture in zip(filed, shown, strict=True):
        assert np.array_equal(library.corrected(path)[0], picture), path


# -- what the demo refuses, and how it answers ---------------------------------


def test_shading_false_hands_back_the_raw_pass(tmp_path, monkeypatch):
    """As on the scanner: raw on purpose, recorded as such -- and asked of a
    session that never calibrated, taken rather than refused."""
    from rps7200.direct import SHADING_SKIPPED_EXPLICIT
    from rps7200.protocol import ShadingUnavailable

    monkeypatch.setattr(DemoScanner, "_calibrated", False, raising=False)
    _, truth, *_ = calibrated_entry(tmp_path)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, meta = s.scan(resolution=900, infrared=False, shading=False)
    assert np.array_equal(image, truth)
    assert meta["shading"] is None
    assert meta["shading_skipped"] == SHADING_SKIPPED_EXPLICIT
    s.prescan(shading=False)
    assert s.last_scan_meta["shading_skipped"] == SHADING_SKIPPED_EXPLICIT
    with pytest.raises(ShadingUnavailable):
        s.scan(resolution=900, infrared=False)
    s.close()


def test_a_pass_no_calibration_can_cover_is_refused_in_the_drivers_words(
        tmp_path, monkeypatch):
    """7200 dpi is twice the widest reference the device will produce. The
    scanner refuses it before sending anything; the demo used to resize a
    stored picture to it, and a roll the scanner refuses frame by frame ran
    to the end with sane-looking pictures."""
    from conftest import FakeTransport

    from rps7200.direct import DirectScanner
    from rps7200.protocol import ShadingUnavailable

    entry(tmp_path)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    with pytest.raises(ShadingUnavailable) as refused:
        s.scan(resolution=7200, infrared=False)
    words = str(DirectScanner.uncorrectable(7200))
    assert str(refused.value) == words
    real = DirectScanner(transport=FakeTransport())
    real.verbose = False
    with pytest.raises(ShadingUnavailable) as also:
        real.scan(resolution=7200, infrared=False, require_media=False)
    assert str(also.value) == words, "one refusal, in one set of words"
    with pytest.raises(ShadingUnavailable):
        s.prescan(resolution=7200)
    # asked for raw pixels, it is a pass like any other, at the table's
    # 7200 dpi row: documented rather than measured, and Stefan's call
    # (2026-10-13) that the demo answers it rather than refusing it
    from rps7200 import demo

    image, meta = s.scan(resolution=7200, infrared=False, shading=False)
    assert meta["resolution_dpi"] == 7200
    assert image.shape[:2] == demo.device_shape(7200)
    # and the width comes before the calibration, as on the scanner
    monkeypatch.setattr(DemoScanner, "_calibrated", False, raising=False)
    with pytest.raises(ShadingUnavailable, match="cannot be corrected at all"):
        s.scan(resolution=7200, infrared=False)
    s.close()


def test_a_roll_at_7200_dpi_fails_frame_by_frame_as_the_scanners_does(tmp_path):
    """Through the driver's own loop, which catches the refusal per frame:
    each frame is yielded with its error and its prescan, and nothing is
    scanned. (A picture with something in it: `entry`'s rows are all alike,
    and the driver's loop rightly ends a roll on clear film.)"""
    calibrated_entry(tmp_path)
    with DemoScanner(tmp_path, speed=1e9) as s:
        frames = list(s.scan_roll(frames=2, resolution=7200, infrared=False,
                                  meter="none"))
    assert len(frames) == 2
    for f in frames:
        assert f.image is None and "cannot be corrected at all" in f.error
        assert f.prescan is not None


def test_the_position_is_unknown_once_the_transport_is_closed(tmp_path):
    """The real one answers None when READ STATE fails, and its callers have
    a branch for that; a force abort is where the stand-in's read fails."""
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    assert s.position() == 0
    s.t.close()
    assert s.position() is None


def test_an_rgbi_pass_is_four_planes_whatever_was_stored(tmp_path):
    """The device always sends four; an RGB entry used to answer three. The
    plane it has no record of is clear film, and nothing corrects it: no
    calibration measured it."""
    from rps7200.shading import apply_shading

    _, truth, reference, mask = calibrated_entry(tmp_path)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, meta = s.scan(resolution=900, infrared=True, keep_raw=True)
    capture = s.capture_record()
    s.close()
    assert image.shape[2] == 4 and meta["channels"] == 4
    assert meta["channel_order"] == list("RGBI")
    assert len(np.unique(image[..., 3])) == 1
    expected, _ = apply_shading(truth, reference, mask)
    assert np.array_equal(image[..., :3], expected)
    out = library.save(s.last_pixels_raw, meta, root=tmp_path / "out",
                       film=FilmNotes(), **capture)
    assert np.array_equal(library.corrected(out)[0], image)


def test_a_prescan_is_eight_bit_as_the_devices_is(tmp_path, pass_shapes):
    """Stored prescans were handed on as they were, 16-bit among them, while
    the record said depth 8 -- so a walk could mix dtypes the device never
    sends. A prescan decoded from a scan was 16-bit too."""
    stored = (np.random.default_rng(4).random((6, 9, 3)) * 60000).astype(np.uint16)
    pass_shapes({300: (6, 9)})                        # a 300 dpi prescan's width
    entry(tmp_path, prescan=stored)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, _ = s.prescan()
    assert image.dtype == np.uint8 and s.last_scan_meta["depth"] == 8
    assert np.array_equal(image, to_8bit(stored))
    s.close()

    other = tmp_path / "other"
    entry(other)                                   # no stored prescan
    s = DemoScanner(other, speed=1e9)
    s.open()
    image, _ = s.prescan()
    s.close()
    assert image.dtype == np.uint8


def test_a_scan_takes_the_drivers_depth_and_defaults(tmp_path):
    """`depth` went into **kw and was dropped, so asking the stand-in for
    8 bits gave 16; and its default resolution was 1800 where the driver's
    is 300."""
    import inspect

    from rps7200.direct import DirectScanner
    from rps7200.protocol import DEPTH_8

    entry(tmp_path)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, meta = s.scan(resolution=900, infrared=False, depth=DEPTH_8)
    s.close()
    assert image.dtype == np.uint8 and meta["depth"] == 8
    for name in ("resolution", "depth"):
        assert (inspect.signature(DemoScanner.scan).parameters[name].default
                == inspect.signature(DirectScanner.scan).parameters[name]
                .default), name


def test_a_demo_roll_prescans_at_the_resolution_it_is_given(tmp_path):
    """It prescanned at 300 dpi whatever `prescan_resolution` said, so the
    detectors read the demo's walks at settings the hardware never used."""
    calibrated_entry(tmp_path)                     # 900 dpi, 8 x 12
    with DemoScanner(tmp_path, speed=1e9) as s:
        at_300 = list(s.scan_roll(frames=1, dry_run=True))[0]
        at_600 = list(s.scan_roll(frames=1, dry_run=True,
                                  prescan_resolution=600))[0]
    assert at_300.prescan_meta["resolution_dpi"] == 300
    assert at_600.prescan_meta["resolution_dpi"] == 600
    assert at_300.prescan.shape[:2] == (3, 4)
    assert at_600.prescan.shape[:2] == (5, 8)


def test_an_empty_transport_refuses_a_framing_pass(tmp_path):
    """`--look-only` promises that anything reaching for film says there is
    none. A prescan used to return a stored photograph of film that was not
    there."""
    from rps7200.usb_transport import UsbError

    entry(tmp_path)
    empty = DemoScanner(tmp_path, no_film=True, speed=1e9)
    empty.open()
    for call in (empty.prescan,
                 lambda: empty.scan(resolution=900, infrared=False)):
        with pytest.raises(UsbError, match="no film in the transport"):
            call()
    empty.close()


def test_an_empty_uncalibrated_transport_is_refused_in_the_drivers_order(
        tmp_path, monkeypatch):
    """Uncalibrated, the driver refuses a corrected pass before a command
    reaches the transport, so an empty one is never asked. The stand-in's
    empty transport answers where a transport would -- after the driver's
    own refusal, not ahead of it. (The window never gets this far: it asks
    for a calibration first, and asks whether the film is in.)"""
    from conftest import FakeTransport

    from rps7200.direct import DirectScanner
    from rps7200.protocol import ShadingUnavailable
    from rps7200.usb_transport import UsbError

    real = DirectScanner(transport=FakeTransport())
    real.verbose = False
    with pytest.raises(ShadingUnavailable) as refused:
        real.scan(resolution=900, infrared=False)
    assert real.t.sent == [], "refused before anything reached the transport"

    monkeypatch.setattr(DemoScanner, "_calibrated", False, raising=False)
    entry(tmp_path)
    empty = DemoScanner(tmp_path, no_film=True, speed=1e9)
    empty.open()
    for call in (empty.prescan,
                 lambda: empty.scan(resolution=900, infrared=False)):
        with pytest.raises(ShadingUnavailable) as also:
            call()
        assert str(also.value) == str(refused.value)
    # raw on purpose needs no calibration, so it reaches the transport
    with pytest.raises(UsbError, match="no film in the transport"):
        empty.scan(resolution=900, infrared=False, shading=False)
    empty.close()


# -- the roll is the driver's own loop ------------------------------------------
#
# The demo's roll was a loop of its own that borrowed the driver's decisions
# one at a time, and drifted in everything it had not borrowed: a failed frame
# ended the roll, a blank one did not, the prescan resolution was swallowed,
# the stop never reached the hold loop. It runs `DirectScanner.scan_roll` now.
# These walk the same strip under both -- the driver on a transport-level
# double, the demo with only its film replaced -- and compare what comes out.


def _strip(blank=(), failing=()):
    """The strip both walk: `strip_picture` per place, with clear film at the
    places in ``blank`` and a transport that refuses at those in ``failing``."""
    from conftest import strip_picture

    from rps7200.usb_transport import UsbError

    def picture(place):
        if place in failing:
            raise UsbError(f"the transport refused frame {place + 1}")
        if place in blank:
            return np.full((40, 60, 3), 200, np.uint8)
        return strip_picture(place)
    return picture


def _driver_on(picture):
    from conftest import ScannerOnStrip

    class Driver(ScannerOnStrip):
        def prescan(self, resolution=300, frame=None, keep_raw=False, **kw):
            self.last_scan_meta = {"resolution_dpi": resolution}
            return picture(self.t.at), None

    return Driver(at=0, last=16)


class _DemoOnStrip(DemoScanner):
    """The demo, with nothing replaced but the film in its transport."""

    def __init__(self, picture):
        super().__init__("no-library-here", speed=1e9)
        self.picture = picture
        self.LAST_POSITION = 16
        self.logged = []
        self.log_hook = self.logged.append

    def _stored(self, kind, film, channels):
        # A 300 dpi prescan, which is what the strip's pictures stand for:
        # at the resolution asked, a stored picture is served as stored.
        return {"pixels": self.picture(self._position), "dpi": 300,
                "reference": None, "ccd_mask": None, "entry": None,
                "file": "strip"}


def _walk(scanner, **kw):
    kw.setdefault("dry_run", True)
    kw.setdefault("meter", "none")
    return [(f.index, f.position, f.error, f.registration,
             None if f.prescan is None else f.prescan.tobytes())
            for f in scanner.scan_roll(infrared=False, **kw)]


def _said(lines):
    """The loop's own account of the roll, less its timings."""
    import re
    return [line for line in lines
            if re.match(r"frame \d+", line) and " took " not in line]


@pytest.mark.parametrize("case", [
    {"kw": {"frames": 5}},
    {"kw": {"only": (1, 3)}},
    {"kw": {"frames": 8}, "blank": (3,)},
    {"kw": {"frames": 6}, "failing": (1, 2)},
    {"kw": {"frames": 8}, "failing": (1, 2, 3)},
    {"kw": {"frames": 5, "skip": 2}},
], ids=["plain", "chosen", "blank-ends-it", "failures-cost-a-frame",
        "three-failures-end-it", "skip"])
def test_the_demo_roll_is_the_drivers_loop(monkeypatch, case):
    from conftest import NoWaiting

    from rps7200 import direct

    monkeypatch.setattr(direct, "time", NoWaiting())
    picture = _strip(case.get("blank", ()), case.get("failing", ()))
    driver, demo = _driver_on(picture), _DemoOnStrip(picture)
    walked = _walk(demo, **case["kw"])
    assert walked == _walk(driver, **case["kw"])
    assert walked, "something was walked"
    assert _said(driver.logged), "and the loop said something about it"
    assert _said(demo.logged) == _said(driver.logged)
    assert demo.position() == driver.t.at, "and the film ends in one place"


def test_the_demo_roll_stops_where_the_drivers_does(monkeypatch):
    from conftest import NoWaiting

    from rps7200 import direct

    monkeypatch.setattr(direct, "time", NoWaiting())
    ended = []
    for scanner in (_driver_on(_strip()), _DemoOnStrip(_strip())):
        got = []
        for f in scanner.scan_roll(frames=6, dry_run=True, meter="none",
                                   infrared=False,
                                   should_stop=lambda: len(got) >= 2):
            got.append(f.index)
        where = (scanner.position() if isinstance(scanner, DemoScanner)
                 else scanner.t.at)
        ended.append((got, where))
    assert ended[0] == ended[1] == ([0, 1], 1)


def test_the_demo_runs_the_drivers_roll_and_metering_not_copies():
    """Taken, as `_hold_to_approved` is: the same function objects, so the
    next change to either reaches the demo without anyone remembering to."""
    from rps7200.direct import DirectScanner

    assert DemoScanner._drivers_roll is DirectScanner.scan_roll
    assert DemoScanner._drivers_metering is DirectScanner.auto_exposure


def test_the_demo_has_everything_the_drivers_roll_reaches_for():
    """Every `self.` the borrowed loops read, found by reading them rather
    than listed by hand -- a hand list is how `_aim_frame`'s dry run died on
    a param rounding nobody had listed."""
    import inspect
    import re

    from rps7200.direct import DirectScanner

    demo = DemoScanner("library")
    for method in (DirectScanner.scan_roll, DirectScanner._hold_to_approved,
                   DirectScanner._aim_frame, DirectScanner._rejudge_for,
                   DirectScanner.auto_exposure, DirectScanner.nudge_units):
        # Read, not only written: the loop sets `roll_cut_short` itself
        # before anything reads it.
        wanted = set(re.findall(r"self\.(\w+)\b(?!\s*=[^=])",
                                inspect.getsource(method)))
        missing = [name for name in sorted(wanted) if not hasattr(demo, name)]
        assert not missing, (method.__name__, missing)


def test_a_demo_slide_takes_its_colour_pass_through_the_drivers_loop(tmp_path):
    """The roll is the driver's own loop, so a slide scanned with infrared
    takes its RGB pass here exactly as on the device -- metered by the
    borrowed metering, its exposure from `colour_pass_exposure`."""
    _walkable(tmp_path, "slide", seed=1, film="positive")
    with DemoScanner(root=tmp_path, speed=1e9) as s:
        frames = list(s.scan_roll(frames=1, infrared=True, film="positive",
                                  colour_pass=True))
    f = frames[0]
    assert f.ok, f.error
    assert f.image.shape[2] == 4
    assert f.colour is not None and f.colour.image.shape[2] == 3
    assert f.capture is not None
    assert f.colour.meta["metering"]["infrared"] is False


def test_a_demo_launched_where_there_is_no_demo_folder_files_and_refuses(
        tmp_path, monkeypatch):
    """`demo/` is in no checkout until a demo has run. The window makes it,
    so its library and rolls are folders whose parent is there -- all a
    configured folder may have made -- and a demo scan files. And with its
    output folder gone, the demo's Scan is refused by the session, as the
    real one's is: the failed-job path the window reports, nothing greyed."""
    import shutil
    import sys
    import time
    import types

    pytest.importorskip("tkinter")
    from conftest import load_tool

    from rps7200.session import Scan

    gui = load_tool("gui")
    calibrated_entry(tmp_path / "lib")
    here = tmp_path / "checkout"
    here.mkdir()
    monkeypatch.chdir(here)
    built = {}

    class Window:
        def __init__(self, root, session, **kwargs):
            built["session"] = session

    class Root:
        def mainloop(self):
            pass

    monkeypatch.setattr(gui, "tk", types.SimpleNamespace(Tk=Root))
    monkeypatch.setattr(gui, "ScannerGui", Window)
    monkeypatch.setattr(gui, "_claim_real_pixels", lambda: None)
    monkeypatch.setattr(sys, "argv", ["gui.py", "--demo", "--demo-source",
                                      str(tmp_path / "lib")])
    assert gui.main() == 0
    assert (here / "demo").is_dir()
    session = built["session"]
    out = here / "out"
    out.mkdir()
    session.out_dir = out
    session.start()

    def ran(job):
        session.submit(job)
        events = []
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not any(
                e.kind in ("finished", "failed") for e in events):
            events += session.poll()
            time.sleep(0.01)
        return events

    try:
        first = ran(Scan(resolution=900, infrared=False, auto_exposure=False))
        assert not [e.text for e in first if e.kind == "failed"]
        shutil.rmtree(out)
        second = ran(Scan(resolution=900, infrared=False,
                          auto_exposure=False))
    finally:
        session.shutdown()
        session.join(timeout=10)
    (failed,) = [e for e in second if e.kind == "failed"]
    assert "not scanning" in failed.text
    assert "Choose the output folder again, or clear it" in failed.text
    assert not out.exists()
    assert len(library.entries(here / "demo" / "library")) == 1


def test_a_reopened_roll_finished_in_the_demo_keeps_the_walked_strip(
        tmp_path):
    """DEMO-fresh: the demo lays a new strip for a roll after the first that
    starts at frame 1 with no frames chosen. A reopened roll finished from
    frame 1 to the end of the strip was handed over just so, and scanned
    other pictures than the walk's. The window hands it over as the frames
    left and then the rest (`ScannerGui._skip_done`): its first part chooses
    frame 1, its second starts past it -- the walked strip, both."""
    import time

    from rps7200.session import Calibrate, Roll, ScanSession

    for n in range(8):
        _walkable(tmp_path / "stored", f"e{n}", seed=n + 1)
    demo = DemoScanner(root=tmp_path / "stored", speed=1e9, seed=3)
    demo.LAST_POSITION = 3                       # a four-frame strip of eight
    demo.open()
    s = ScanSession(root=str(tmp_path / "lib"), rolls=str(tmp_path / "rolls"),
                    reference=str(tmp_path / "shading.npz"),
                    open_scanner=lambda: demo, verbose=False)
    s.start()
    for job in (Calibrate(mode="measure"),
                Roll(dry_run=True, meter="none", name="fresh"),
                # Frame 1 failed, 2 and 3 done, the rest never reached: as
                # the window finishes it from frame 1 with no last frame.
                Roll(start_at=1, only=(1,), rest_from=4, resolution=300,
                     infrared=False, meter="none", name="fresh")):
        s.submit(job)
    s.shutdown()
    events = []
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        events += s.poll()
        if any(e.kind == "closed" for e in events):
            break
        time.sleep(0.01)
    s.join(timeout=5)
    assert not [e.text for e in events if e.kind == "failed"]
    said = [e.text for e in events if e.kind == "log"]
    assert not any("a new strip in the transport" in line for line in said)
    prescans = [e.result for e in events if e.kind == "result"
                and e.result.kind == "prescan"]
    walked = {r.number: r.image.tobytes() for r in prescans[:4]}
    finished = {r.number: r.image.tobytes() for r in prescans[4:]}
    assert sorted(walked) == [1, 2, 3, 4] and sorted(finished) == [1, 4]
    assert all(finished[n] == walked[n] for n in finished), \
        "another strip's pictures"


def test_two_strips_of_a_roll_walk_through_the_demo(tmp_path):
    """A roll of strips through the demo, which stays as it is: strip 2 is
    claimed after strip 1 and numbered on from the frames strip 1 had, and
    shows other pictures, as the demo's next strip does. What the roll of
    strips refuses arrives as a failed job, as with the scanner."""
    import time

    from rps7200.session import Roll, ScanSession

    for n in range(8):
        _walkable(tmp_path / "lib", f"e{n}", seed=n + 1)
    demo = DemoScanner(root=tmp_path / "lib", speed=1e9)
    demo.open()
    rolls = tmp_path / "rolls"
    roll = rolls / "Gold200"
    s = ScanSession(root=str(tmp_path / "lib"), rolls=str(rolls),
                    open_scanner=lambda: demo, verbose=False)
    s.start()
    for job in (
            Roll(frames=3, start_at=1, dry_run=True, meter="none",
                 out=str(roll), new_strip=True, strip_plan=(1, 1)),
            Roll(frames=3, start_at=1, dry_run=True, meter="none",
                 out=str(roll), new_strip=True, strip_plan=(2, 4)),
            # The roll moved on since this was asked: refused.
            Roll(frames=3, start_at=1, dry_run=True, meter="none",
                 out=str(roll), new_strip=True, strip_plan=(2, 4)),
            # A roll into the roll's own folder: refused.
            Roll(frames=2, start_at=1, dry_run=False, meter="none",
                 resolution=300, infrared=False, out=str(roll))):
        s.submit(job)
    s.shutdown()
    events = []
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        events += s.poll()
        if any(e.kind == "closed" for e in events):
            break
        time.sleep(0.01)
    s.join(timeout=5)
    failed = [e.text for e in events if e.kind == "failed"]
    assert len(failed) == 2, failed
    assert "next strip is strip 3, numbered from 7, not strip 2 from 4" \
        in failed[0]
    assert "Gold200 is a roll of strips" in failed[1]
    index = json.loads((roll / "strips.json").read_text(encoding="utf-8"))
    assert [(x["strip"], x["first"], x["last"]) for x in index["strips"]] \
        == [(1, 1, 3), (2, 4, None)]
    survey = json.loads((roll / "strip-02" / "survey.json").read_text(
        encoding="utf-8"))
    assert [(f["number"], f["roll_number"]) for f in survey["frames"]] == [
        (1, 4), (2, 5), (3, 6)]
    # Strip 2 is another strip in the demo's transport, as any roll after
    # the first is (`DemoScanner._next_strip`).
    said = [e.text for e in events if e.kind == "log"]
    assert sum("a new strip in the transport" in line for line in said) == 1


def test_a_demo_pass_records_the_host_work_beside_it(tmp_path, monkeypatch):
    """The ledger sits above the transport seam, so the stand-in's passes
    read it as the driver's do: the window's Save all beside a demo scan is
    in that scan's record, as it would be beside a real one."""
    from rps7200 import hostload

    monkeypatch.setattr(hostload, "LEDGER", hostload.Ledger())
    entry(tmp_path)
    s = DemoScanner(tmp_path, speed=1e9)
    _, meta = s.scan(resolution=900, infrared=False)
    assert meta["host_load"] == {}
    with hostload.stamp("save-all"):
        _, meta = s.scan(resolution=900, infrared=False)
        s.prescan()
    assert set(meta["host_load"]) == {"save-all"}
    assert set(s.last_scan_meta["host_load"]) == {"save-all"}


# -- the device's pass shapes (FE-A1) ----------------------------------------


@pytest.mark.real_pass_shapes
def test_a_600_dpi_walk_from_a_300_dpi_library_is_as_wide_as_the_devices(
        tmp_path):
    """Scaled from a 300 dpi source by the ratio, a 600 dpi demo prescan was
    856 wide -- twice 428 -- where the device sends 860. The frame-edge
    reader takes an exact multiple of 428 and nothing else, so the demo's
    walk had its edges read where the device's never would."""
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from tools.frame_edges import propose

    entry(tmp_path, dpi=300, lines=3, width=4)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, _ = s.prescan(resolution=600)
    s.close()
    assert image.shape[:2] == (574, 860)
    assert propose._downscaled(image) is None


@pytest.mark.real_pass_shapes
def test_a_stored_pass_at_the_resolution_asked_keeps_its_own_shape(tmp_path):
    """Its bytes are the stored ones: a 300 dpi entry that came back a line
    short, as 37 in the library did, is served a line short, not stretched
    to the table's row."""
    entry(tmp_path, dpi=300, lines=286, width=428)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, _ = s.scan(resolution=300, infrared=False)
    s.close()
    assert image.shape[:2] == (286, 428)
    assert s.last_scan_meta["demo_fit"]["shape"] == [286, 428]


@pytest.mark.real_pass_shapes
def test_a_stored_prescan_tiff_is_read_as_the_resolution_its_width_is(
        tmp_path):
    """A kept `prescan.tif` does not say its resolution. With none, it was
    served at its stored shape whatever was asked; 428 wide is the device's
    300 dpi width, so it is a 300 dpi pass: as stored at 300, and at the
    device's shape at 600."""
    stored = np.random.default_rng(3).integers(
        0, 255, (286, 428, 3), dtype=np.uint8)
    entry(tmp_path, film="bw", prescan=stored)          # no reference
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    at_300, _ = s.prescan(film="bw")
    at_600, _ = s.prescan(resolution=600, film="bw")
    s.close()
    assert np.array_equal(at_300, stored)
    assert at_600.shape[:2] == (574, 860)


def test_a_resolution_nothing_sizes_is_refused_where_the_mode_is_sent(
        tmp_path):
    """After the driver's refusals and the transport's, and before any
    pretend time or any capture: what the device answers at 1000 dpi is not
    measured, and the demo says so rather than make a width up."""
    from rps7200.usb_transport import UsbError

    entry(tmp_path)
    progress = []
    s = DemoScanner(tmp_path, speed=1e9)
    s.progress_hook = lambda done, total: progress.append(done)
    s.open()
    s.scan(resolution=900, infrared=False, keep_raw=True)
    progress.clear()
    with pytest.raises(UsbError, match="no measured width for a 1000 dpi"):
        s.scan(resolution=1000, infrared=False, keep_raw=True)
    assert progress == [], "no pretend time was spent"
    assert s.capture_record() == {"reference": None, "ccd_mask": None,
                                  "raw": None, "raw_layout": None}
    with pytest.raises(UsbError, match="not measured"):
        s.prescan(resolution=1000)
    # The driver's own refusal first: uncalibrated, as the real one is.
    s._calibrated = False
    with pytest.raises(Exception) as first:
        s.scan(resolution=1000, infrared=False)
    assert "measured width" not in str(first.value)
    s.close()
    # And the empty transport's before it, as the transport is asked first.
    empty = DemoScanner(tmp_path, speed=1e9, no_film=True)
    empty.open()
    with pytest.raises(UsbError, match="no film in the transport"):
        empty.scan(resolution=1000, infrared=False)
    empty.close()


def test_a_metered_pass_at_an_unsized_resolution_meters_and_then_fails(
        tmp_path):
    """The driver meters, then clears the last pass, then sends MODE SELECT
    -- so a metered pass at a resolution the device refuses spends its
    probes first. The demo refused before metering would be a demo cheaper
    than the device in exactly the case it should show."""
    from rps7200.usb_transport import UsbError

    entry(tmp_path)
    logged = []
    s = DemoScanner(tmp_path, speed=1e9)
    s.log_hook = logged.append
    s.open()
    with pytest.raises(UsbError, match="no measured width"):
        s.scan(resolution=1000, infrared=False, auto_exposure=True)
    s.close()
    assert s.last_metering is not None, "the probes ran"
    assert any(line.startswith("auto-exposure: [") for line in logged)


@pytest.mark.real_pass_shapes
def test_the_demo_retypes_no_width_of_the_devices():
    """The widths live in one table (`framing.DEVICE_PASS_SHAPES`). Read as
    tokens, so a number in a comment or a docstring is prose and a number
    in the code is a second home for one of them."""
    import io
    import tokenize
    from pathlib import Path

    import rps7200.demo as demo
    from rps7200.framing import DEVICE_PASS_SHAPES

    def value(text):
        try:
            return int(text, 0)
        except ValueError:
            try:
                return float(text)
            except ValueError:                     # an imaginary literal
                return None

    shapes = {n for shape in DEVICE_PASS_SHAPES.values() for n in shape}
    source = Path(demo.__file__).read_text(encoding="utf-8")
    found = [
        (token.start[0], token.string)
        for token in tokenize.generate_tokens(io.StringIO(source).readline)
        if token.type == tokenize.NUMBER and value(token.string) in shapes
    ]
    assert found == []


@pytest.mark.real_pass_shapes
def test_the_demo_strip_has_a_blank_place_the_drivers_loop_skips(
        tmp_path, monkeypatch):
    """Stefan's "blank-frame" decision: the demo's first strip holds one
    place with no picture, so `make run-demo` reaches the driver's skip path
    -- the input only; `DirectScanner.scan_roll` decides. Moved nearer the
    start here so the test walks three places, not twenty-two."""
    monkeypatch.setattr(DemoScanner, "BLANK_POSITION", 1)
    with DemoScanner(root=tmp_path, speed=1e9) as s:
        frames = list(s.scan_roll(frames=3, dry_run=True))
        assert s.roll_strip_end is None
    assert [f.index for f in frames] == [0, 1, 2]
    assert [f.blank for f in frames] == [False, True, False]
    assert frames[1].prescan is not None and frames[1].image is None
    assert frames[1].registration["blank"] is True


def test_a_strip_laid_after_the_first_has_no_blank_place(tmp_path):
    with DemoScanner(root=tmp_path, speed=1e9) as s:
        s._next_strip("negative")
        assert "negative" in s._relaid


def test_each_films_first_strip_has_its_blank_place(tmp_path, monkeypatch):
    """`BLANK_POSITION` is on the session's first strip of *each* film. The
    relay counted rolls of every film, so the first roll of a second film
    laid a new strip at once and never reached the blank; a second roll of
    the same film still reads a new strip, with none."""
    monkeypatch.setattr(DemoScanner, "BLANK_POSITION", 1)
    with DemoScanner(root=tmp_path, speed=1e9) as s:
        first = list(s.scan_roll(frames=3, dry_run=True, film="negative"))
        s._position = 0
        other = list(s.scan_roll(frames=3, dry_run=True, film="bw",
                                 infrared=False))
        s._position = 0
        again = list(s.scan_roll(frames=3, dry_run=True, film="negative"))
    assert [f.blank for f in first] == [False, True, False]
    assert [f.blank for f in other] == [False, True, False]
    assert [f.blank for f in again] == [False, False, False]


# --- the stand-in answers the exposure it is asked for ----------------------
#
# A stored picture is the film as the device sees it at its base exposure.
# A pass takes it by the exposure it sends over that base: at 1.0 it is the
# stored picture bit for bit, and away from it, `(raw - dark) * k + dark`
# clipped at the rail -- which is what lets the driver's own metering meet a
# picture that answers it.


def _independent_scale(truth, reference, mask, factors):
    """What an exposure does to a stored picture, written out here and not
    taken from `shading.scale_exposure`, which the stand-in calls."""
    from rps7200.shading import build_width_to_loc

    out = truth.copy()
    loc = build_width_to_loc(mask, truth.shape[1])
    for c, k in enumerate(factors):
        dark = reference.dark[c][loc][None, :]
        vals = (truth[..., c].astype(np.float64) - dark) * k + dark
        out[..., c] = np.clip(vals, 0, 65535).astype(np.uint16)
    return out


def _exposed_pass(tmp_path, scale=1.0, channels=3, infrared=False, **scan_kw):
    path, truth, reference, mask = calibrated_entry(tmp_path, channels=channels)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, meta = s.scan(resolution=900, infrared=infrared, keep_raw=True,
                         exposure_scale=scale, **scan_kw)
    raw = s.last_pixels_raw
    s.close()
    return raw, image, meta, truth, reference, mask


@pytest.mark.parametrize("channels,infrared", [(3, False), (4, True)])
def test_a_pass_at_the_base_exposure_is_the_stored_bytes_bit_for_bit(
        tmp_path, channels, infrared):
    """The default, and an explicit 1.0: nothing about the stored picture
    moves, RGB or RGBI, and the record says nothing was applied."""
    raw, _image, meta, truth, _ref, _mask = _exposed_pass(
        tmp_path, 1.0, channels, infrared)
    assert np.array_equal(raw, truth)
    exposure = meta["demo_fit"]["exposure"]
    assert exposure["applied"] is False
    assert exposure["factors"] == [1.0] * channels


def test_an_8_bit_pass_at_the_base_exposure_is_the_stored_picture_reduced(
        tmp_path):
    _path, truth, _ref, _mask = calibrated_entry(tmp_path)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    s.scan(resolution=900, infrared=False, keep_raw=True, depth=DEPTH_8)
    raw = s.last_pixels_raw
    s.close()
    assert np.array_equal(raw, to_8bit(truth))


def test_twice_the_exposure_is_the_picture_doubled_about_its_dark_and_clipped(
        tmp_path):
    raw, _image, meta, truth, reference, mask = _exposed_pass(tmp_path, 2.0)
    want = _independent_scale(truth, reference, mask, [2.0] * 3)
    assert np.array_equal(raw, want)
    assert (want == 65535).any() and (truth < 30000).any(), (
        "the fixture has samples that clip and samples that do not")
    assert (raw[truth < 25000] > truth[truth < 25000]).all()
    exposure = meta["demo_fit"]["exposure"]
    assert exposure["applied"] is True
    assert exposure["asked"] == 2.0 and exposure["sent"] == [19208, 13012, 13012]
    assert exposure["factors"] == [2.0, 2.0, 2.0]


def test_each_channel_takes_the_scale_it_was_asked_for(tmp_path):
    raw, _image, meta, truth, reference, mask = _exposed_pass(
        tmp_path, [2.0, 1.0, 0.5])
    assert np.array_equal(raw, _independent_scale(truth, reference, mask,
                                                  [2.0, 1.0, 0.5]))
    assert np.array_equal(raw[..., 1], truth[..., 1]), "green asked for no change"
    assert (raw[..., 2] < truth[..., 2]).all(), "blue asked for half"
    assert meta["demo_fit"]["exposure"]["asked"] == [2.0, 1.0, 0.5]


def test_blue_held_back_by_its_gain_comes_back_dimmer(tmp_path):
    """The metering record's `blue_gain`, through the driver's `pass_settings`
    and `blue_gain_response`: gain 1 is x0.729 on blue and nothing on red or
    green, and the gain written is the one the record carries."""
    from rps7200.direct import blue_gain_response

    record = {"blue_gain": 1, "infrared": False}
    raw, _image, meta, truth, reference, mask = _exposed_pass(
        tmp_path, 1.0, metering=record)
    factor = blue_gain_response(1) / blue_gain_response(21)
    assert factor == pytest.approx(0.729)
    assert np.array_equal(raw, _independent_scale(
        truth, reference, mask, [1.0, 1.0, factor]))
    assert meta["gain"][2] == 1 and meta["gain"][:2] == [40, 33]
    exposure = meta["demo_fit"]["exposure"]
    assert exposure["blue_gain"] == 1
    assert exposure["factors"][2] == pytest.approx(factor)


def test_blue_asked_for_under_the_scanners_shortest_exposure_gets_the_shortest(
        tmp_path):
    """The scanner raises blue to about `BLUE_EXPOSURE_FLOOR` without a word,
    so asking for less changes nothing more."""
    from rps7200.direct import BLUE_EXPOSURE_FLOOR, DirectScanner

    low, _i, meta_low, *_ = _exposed_pass(tmp_path, [1.0, 1.0, 0.1])
    base = DirectScanner.BASE_EXPOSURE[2]
    assert meta_low["demo_fit"]["exposure"]["factors"][2] == pytest.approx(
        BLUE_EXPOSURE_FLOOR / base)
    assert meta_low["exposure"][2] < BLUE_EXPOSURE_FLOOR, "what was sent"
    # And it is the same picture as asking for the floor itself.
    floor = BLUE_EXPOSURE_FLOOR / base
    other, *_ = _exposed_pass(tmp_path / "again", [1.0, 1.0, floor])
    assert np.array_equal(low, other)


def _metered_for(infrared, headroom=5.2):
    return {"infrared": infrared, "blue_gain": None,
            "blue_headroom": headroom if infrared else None}


def test_blue_of_a_metered_rgbi_pass_is_brighter_by_the_drivers_headroom(
        tmp_path):
    """Metering aims blue lower by `blue_rgbi_headroom` because an RGBI pass
    brings it back that much brighter: a pass metered for RGBI from an RGB
    stored picture has it, and one nobody metered does not."""
    from rps7200.direct import blue_rgbi_headroom

    headroom = blue_rgbi_headroom("negative")
    raw, _i, meta, truth, reference, mask = _exposed_pass(
        tmp_path / "metered", 1.0, 3, False)
    raw_i, _i, meta_i, truth_i, *_ = _exposed_pass(
        tmp_path / "unmetered", 1.0, 3, True)
    assert meta_i["demo_fit"]["exposure"]["blue_rgbi_headroom"] is None
    assert np.array_equal(raw_i[..., :3], truth_i), "unmetered: the stored picture"

    raw_m, _i, meta_m, truth_m, reference_m, mask_m = _exposed_pass(
        tmp_path / "rgbi", 1.0, 3, True, metering=_metered_for(True, headroom))
    assert np.array_equal(raw_m[..., :2], truth_m[..., :2])
    assert np.array_equal(raw_m[..., 2], _independent_scale(
        truth_m, reference_m, mask_m, [1.0, 1.0, headroom])[..., 2])
    assert meta_m["demo_fit"]["exposure"]["blue_rgbi_headroom"] == headroom


def test_a_stored_rgbi_picture_is_rgb_blue_over_the_headroom_for_a_metered_pass(
        tmp_path):
    """Its blue is already an RGBI blue: a metered RGB pass sees it that
    much dimmer, and a metered RGBI pass takes it as it is."""
    headroom = 5.2
    raw_rgbi, _i, meta_i, truth, reference, mask = _exposed_pass(
        tmp_path / "a", 1.0, 4, True, metering=_metered_for(True, headroom))
    assert np.array_equal(raw_rgbi, truth), "metered RGBI from RGBI: as stored"
    assert meta_i["demo_fit"]["exposure"]["applied"] is False

    raw_rgb, _i, meta, truth, reference, mask = _exposed_pass(
        tmp_path / "b", 1.0, 4, False, metering=_metered_for(False))
    assert np.array_equal(raw_rgb[..., :2], truth[..., :2])
    assert np.array_equal(raw_rgb[..., 2], _independent_scale(
        truth, reference, mask, [1.0, 1.0, 1 / headroom, 1.0])[..., 2])


def _fit_source(pixels, entry_name="stored", file="scan.tif", corrected=True):
    return {"pixels": pixels, "dpi": 900, "reference": None, "ccd_mask": None,
            "entry": entry_name, "file": file, "corrected": corrected}


def test_a_picture_stored_corrected_is_scaled_as_corrected_pixels(tmp_path):
    """No dark behind it: it is a plain multiply, clipped at the rail."""
    stored = np.random.default_rng(3).integers(
        1000, 20000, (6, 9, 3), dtype=np.uint16)
    s = DemoScanner(tmp_path / "none", speed=1e9)
    exposure = s._exposure_of(2.0, s.get_gain_offset().scaled(2.0), None,
                              "negative", 3, _fit_source(stored))
    raw, reference, mask = s._fit(_fit_source(stored), 900, 3, 16, exposure)
    assert reference is None and mask is None
    assert np.array_equal(raw, (stored.astype(np.uint32) * 2).astype(np.uint16))
    assert s._fitted["exposure"]["applied"] is True


def test_the_blank_place_and_the_test_card_are_left_as_they_are(tmp_path):
    """Neither is a stored film: no scale was ever applied to them, however
    much is asked."""
    s = DemoScanner(tmp_path / "none", speed=1e9)
    for source in (s._flat(3), s._pixels(3, "negative")):
        exposure = s._exposure_of(4.0, s.get_gain_offset().scaled(4.0), None,
                                  "negative", 3, source)
        raw, _ref, _mask = s._fit(source, source["dpi"], 3, 8, exposure)
        want = _at_depth_of(source["pixels"])
        assert np.array_equal(raw, want), source["file"]
        recorded = s._fitted["exposure"]
        assert recorded["applied"] is False and "no stored film" in recorded[
            "not_applied"]


def _at_depth_of(pixels):
    from rps7200.demo import _at_depth

    return _at_depth(pixels, 8)


def test_what_a_pass_was_exposed_at_is_filed_with_it(tmp_path):
    path, truth, reference, mask = calibrated_entry(tmp_path)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    _image, meta = s.scan(resolution=900, infrared=False, keep_raw=True,
                          exposure_scale=2.0)
    capture = s.capture_record()
    s.close()
    out = library.save(s.last_pixels_raw, meta, root=tmp_path / "out",
                       film=FilmNotes(), **capture)
    record = json.loads((out / "scan.json").read_text(encoding="utf-8"))
    recorded = record["extra"]["demo_fit"]["exposure"]
    assert recorded["factors"] == [2.0, 2.0, 2.0] and recorded["applied"]
    assert library.reconstruct(out)[1].startswith("identical")


def _negative_entry(root, levels, dpi=300, lines=40, width=60, seed=11,
                    light=40000.0):
    """A stored negative at the device's base exposure: each channel's level
    as a share of the rail, with texture, a dark of 150 counts and a flat
    reference -- so the correction is the dark taken off and nothing more."""
    from rps7200.direction import encode_index
    from rps7200.shading import MASK_USED, ShadingReference

    rng = np.random.default_rng(seed)
    channels = len(levels)
    texture = rng.uniform(0.85, 1.0, (lines, width, channels))
    image = np.clip(np.asarray(levels)[None, None, :] * 65535 * texture,
                    0, 65535).astype(np.uint16)
    reference = ShadingReference(
        ref={c: np.full(width, light) for c in range(4)},
        mean={c: 40000.0 for c in range(4)}, pixels_per_line=width,
        dark={c: np.full(width, 150.0) for c in range(4)},
        dark_mean={c: 150.0 for c in range(4)})
    meta = {"resolution_dpi": dpi, "channels": channels, "film": "negative",
            "channel_order": list("RGBI"[:channels]), "width": width,
            "height": lines, "bytes_per_line": width * 2, "depth": 16}
    return library.save(
        image, meta, root=root, film=FilmNotes(frame="demo"),
        reference=reference, ccd_mask=bytes([MASK_USED]) * width,
        raw=encode_index(image),
        raw_layout={"format": "index", "bytes_per_line": width * 2,
                    "line_stride": width * 2 + 2, "index_header": 2,
                    "width": width, "lines": lines, "channels": channels})


def _levels_of(image):
    from rps7200.framing import metering_slice

    crop = image[metering_slice(image)]
    return [float(np.percentile(crop[..., c], 99.5)) / 65535
            for c in range(crop.shape[2])]


@pytest.mark.parametrize("stored,infrared", [
    ((0.22, 0.14, 0.09), False),          # an RGB negative, scanned RGB
    ((0.22, 0.14, 0.09), True),           # ... scanned RGBI: blue aimed lower
    ((0.74, 0.75, 0.74, 0.6), True),      # a metered RGBI scan, shown again
    ((0.74, 0.75, 0.74, 0.6), False),     # ... and scanned RGB
])
def test_the_demos_metering_lands_each_channel_where_it_aimed(
        tmp_path, pass_shapes, stored, infrared):
    """The driver's own metering, probing a stored negative that now answers
    the scale: R, G and B land at the target (blue lower where RGBI follows),
    within the driver's tolerance, and the probes do not loop."""
    from rps7200.direct import (
        EXPOSURE_TARGET,
        OVER_TARGET_TOLERANCE,
        DirectScanner,
        blue_rgbi_headroom,
    )

    pass_shapes({300: (40, 60)})
    _negative_entry(tmp_path, stored)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, meta = s.scan(resolution=300, infrared=infrared, auto_exposure=True,
                         depth=16)
    s.close()
    record = meta["metering"]
    assert record["simulated"] is True and len(record["rounds"]) <= 3
    assert not any(any(r["clipped"]) for r in record["rounds"])
    targets = DirectScanner.metering_targets(
        3, EXPOSURE_TARGET, infrared, blue_rgbi_headroom("negative"))
    # The pass's own blue is RGBI-bright where infrared was asked for.
    aimed = [targets[0], targets[1], EXPOSURE_TARGET]
    for level, target in zip(_levels_of(image)[:3], aimed):
        assert target - 0.08 - 0.02 <= level <= target + OVER_TARGET_TOLERANCE, (
            _levels_of(image), aimed)
    assert meta["demo_fit"]["exposure"]["asked"] == pytest.approx(
        record["scales"], abs=1e-3)


def test_the_demos_metering_backs_off_a_stored_channel_that_is_clipped(
        tmp_path, pass_shapes):
    """Red stored at the rail: the first probe reads it clipped, and metering
    retreats until the probe shows it under the rail -- the stand-in answers,
    where it used to read the same clipped level every round."""
    from rps7200.direct import EXPOSURE_TARGET, OVER_TARGET_TOLERANCE

    pass_shapes({300: (40, 60)})
    _negative_entry(tmp_path, (1.2, 0.5, 0.4),      # red at the rail
                    light=38000.0)               # and the correction lifts it
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    image, meta = s.scan(resolution=300, infrared=False, auto_exposure=True,
                         depth=16)
    s.close()
    record = meta["metering"]
    assert record["rounds"][0]["clipped"][0] is True
    assert record["scales"][0] < 1.0, "red was backed off"
    assert len(record["rounds"]) <= 3
    red = _levels_of(image)[0]
    assert red <= EXPOSURE_TARGET + OVER_TARGET_TOLERANCE, red


# --- the contact sheet's one exposure: meter "fixed" --------------------------


def test_a_fixed_record_is_not_metered_but_is_metering_s_own_flow_for_blue(
        tmp_path):
    """`exposure_metered` is False for the sheet's decision, as the driver's
    is (`exposure_was_metered`), and its blue is still taken as an RGB read
    -- the record carries the RGBI headroom, as a metered one does -- so a
    stored RGB picture scanned RGBI lands where the sheet's levels say."""
    from rps7200.direct import blue_rgbi_headroom

    headroom = blue_rgbi_headroom("negative")
    fixed = {"method": "fixed", "infrared": True, "blue_gain": None,
             "blue_headroom": headroom}
    raw_f, _i, meta_f, *_ = _exposed_pass(
        tmp_path / "fixed", 1.0, 3, True, metering=fixed)
    raw_m, _i, meta_m, *_ = _exposed_pass(
        tmp_path / "metered", 1.0, 3, True, metering=_metered_for(True, headroom))
    assert meta_f["exposure_metered"] is False
    assert meta_m["exposure_metered"] is True
    assert np.array_equal(raw_f, raw_m), "the same picture"
    assert meta_f["demo_fit"]["exposure"]["blue_rgbi_headroom"] == headroom
    assert meta_f["metering"]["method"] == "fixed"
    assert meta_f["metering"]["simulated"] is True


def test_a_demo_roll_scanned_at_the_sheets_exposure_through_the_session(
        tmp_path):
    """The real session and the driver's own roll loop, with the demo where
    the scanner stands: no metering probe, the exposure and blue's gain as
    decided, and the decision in the roll's record and each frame's."""
    from rps7200.direct import DirectScanner
    from rps7200.session import Roll

    decided = {"rule": "mid-grey", "overall": 0.0, "channels": [0, 0, 0],
               "blue_gain": 10, "blue_gain_short": None,
               "limited": ["", "", "floor"]}
    scales = (1.5, 2.0, 3100 / 6506)
    manifest = _through_the_session(tmp_path, Roll(
        frames=2, start_at=1, resolution=300, infrared=False, meter="fixed",
        exposure_scale=scales, exposure=decided, name="fixed"))
    assert manifest["settings"]["meter"] == "fixed"
    assert manifest["settings"]["exposure_scale"] == list(scales)
    assert manifest["settings"]["exposure"] == decided
    base = DirectScanner.BASE_EXPOSURE
    for frame in manifest["frames"]:
        assert frame["exposure"][:3] == [round(base[0] * 1.5),
                                         round(base[1] * 2.0), 3100]
        assert frame["gain"][2] == 10
    entries = [r for r in library.entries(tmp_path / "lib")
               if "prescan" not in r["tags"]]
    assert len(entries) == 2
    for record in entries:
        assert record["scan"]["exposure_metered"] is False
        assert record["metering"]["method"] == "fixed"
        assert record["metering"]["decided"]["rule"] == "mid-grey"
    probes = [r for r in library.entries(tmp_path / "lib")
              if "probe" in r["tags"]]
    assert probes == [], "a fixed roll meters nothing"


# -- the look prescan: a framing pass at an exposure and a depth -------------


def test_a_demo_prescan_takes_what_the_drivers_takes_and_defaults_alike():
    """The stand-in stands where the driver stands: the same parameters, the
    same defaults, so a call written for one reaches the other."""
    from rps7200.direct import DirectScanner

    real = inspect.signature(DirectScanner.prescan).parameters
    demo = inspect.signature(DemoScanner.prescan).parameters
    for name in ("exposure_scale", "depth", "metering"):
        assert name in real and name in demo, name
        assert real[name].default == demo[name].default, name


def test_a_prescan_with_no_exposure_asked_is_the_stored_picture_as_it_was(
        tmp_path):
    """The default is what every walk takes: nothing about it moves where
    no exposure is asked -- not the pixels, not the record."""
    calibrated_entry(tmp_path, dpi=300)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    plain, _ = s.prescan(resolution=300)
    plain_meta = dict(s.last_scan_meta)
    again, _ = s.prescan(resolution=300, exposure_scale=1.0, depth=DEPTH_8)
    again_meta = dict(s.last_scan_meta)
    s.close()
    assert plain.dtype == np.uint8 and np.array_equal(plain, again)
    assert "metering" not in plain_meta
    for key in ("duration_s", "started_utc", "host_load"):
        plain_meta.pop(key, None)
        again_meta.pop(key, None)
    assert plain_meta == again_meta


def test_a_look_prescan_is_exposed_by_what_it_is_sent_and_is_16_bit(tmp_path):
    from rps7200.protocol import DEPTH_16

    calibrated_entry(tmp_path, dpi=300)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    base, _ = s.prescan(resolution=300, exposure_scale=(1.0, 1.0, 1.0),
                        depth=DEPTH_16)
    record = {"method": "fixed", "scales": [1.5, 1.5, 1.5], "blue_gain": None,
              "limited": ["", "", ""]}
    brighter, _ = s.prescan(resolution=300, exposure_scale=(1.5, 1.5, 1.5),
                            depth=DEPTH_16, metering=record)
    meta = dict(s.last_scan_meta)
    s.close()
    assert base.dtype == np.uint16 and brighter.dtype == np.uint16
    assert meta["depth"] == 16
    assert meta["metering"]["simulated"] is True
    assert meta["metering"]["scales"] == [1.5, 1.5, 1.5]
    # the sensor is linear about its dark level: more exposure, more signal
    assert brighter.mean() > base.mean() * 1.2
    assert brighter.mean() < base.mean() * 1.8


@pytest.mark.parametrize("infrared", [True, False])
@pytest.mark.parametrize("sliders", [
    {}, {"overall": 1.0}, {"overall": -1.0}, {"channels": (0.5, 0.25, 0.5)}])
def test_the_sheets_prediction_and_the_look_agree_for_a_stored_rgbi_frame(
        tmp_path, infrared, sliders):
    """The demo feeds the sheet's walk prescan a stored RGBI entry's own RGB
    planes, whose blue is already the RGBI blue -- ~5x a real RGB prescan's,
    and bit for bit what is stored. The sheet decides its exposure from that
    prescan and predicts the scan; the look is sent that exposure and
    measures the picture. They have to say the same thing, however the demo
    treats the stored blue: a look that took it as an RGB read (divided by the
    headroom, as a metering probe does) found blue ~5x lower than predicted,
    no clipping where 3-44% had been predicted (tour 2026-12-04).

    Real-device behaviour is the sheet's -- an RGB prescan's blue times the
    headroom is the RGBI scan's -- and is not touched: this only checks that
    the stand-in's two answers agree, and that the scan it then sends comes
    back where both said."""
    from rps7200 import contact
    from rps7200.direct import DirectScanner
    from rps7200.protocol import DEPTH_16

    # Raw reads under the reference, so the corrected picture holds below the
    # rail at the base exposure, as a real one does.
    calibrated_entry(tmp_path, lines=120, width=160, channels=4, dpi=300,
                     high=22000)
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    film = "negative"
    walk, _ = s.prescan(resolution=300, film=film)
    stats = contact.frame_stats(walk)
    default = contact.default_scales([stats], film, infrared)
    exposure = contact.scan_scales(default, contact.Common(**sliders), film,
                                   infrared)
    verdict = contact.judge(stats, exposure)

    look = contact.look_scales(exposure)
    base = s.get_gain_offset()
    scales, record = DirectScanner.fixed_exposure_record(
        look.scales, {"blue_gain": look.blue_gain, "limited": ["", "", ""]},
        film=film, infrared=False, base_exposure=base.exposure,
        base_gain=base.gain)
    seen, _ = s.prescan(resolution=300, film=film, exposure_scale=tuple(scales),
                        depth=DEPTH_16, metering=record)
    measured = contact.frame_stats(seen, look.taken)
    for c in range(3):
        if look.capped[c]:
            continue                          # the look could not reach it
        if verdict.clipped[c] > 0.01:
            # past the rail the level says no more than that it got there:
            # the look reaches it too, where blue came back at 0.15-0.36
            # against a predicted rail.
            assert measured.level(c, 1.0) >= 0.97, c
        else:
            assert measured.level(c, 1.0) == pytest.approx(
                verdict.levels[c], rel=0.05, abs=0.02), c

    # And the scan the sheet then commissions: the same exposure, as the
    # roll sends it -- infrared as the roll scans it -- lands where the sheet
    # said, so that what the sheet shows is what the operator is handed.
    scan_scales, scan_record = DirectScanner.fixed_exposure_record(
        exposure.scales, {"blue_gain": exposure.blue_gain,
                          "limited": list(exposure.limited)},
        film=film, infrared=infrared, base_exposure=base.exposure,
        base_gain=base.gain)
    image, _meta = s.scan(resolution=300, infrared=infrared, film=film,
                          depth=DEPTH_16, exposure_scale=tuple(scan_scales),
                          metering=scan_record, shading=True)
    s.close()
    taken = contact.frame_stats(np.asarray(image)[..., :3])
    for c in range(3):
        if exposure.limited[c] in ("timer", "cap"):
            continue
        if verdict.clipped[c] > 0.01:
            assert taken.level(c, 1.0) >= 0.97, c
        else:
            assert taken.level(c, 1.0) == pytest.approx(
                verdict.levels[c], rel=0.05, abs=0.02), c


def _film_between_clear_margins(lines=120, width=160, margin=14, seed=5):
    """A raw RGBI pass as an entry stores one: a dark film, a good part of
    its blue read at the sensor's rail, between two clear margins read at the
    rail in every channel.

    The margins are what the correction cannot hold under full scale at the
    columns it lifts, so it dims the whole pass to keep them there
    (`headroom_scale`) -- and, outside the metering slice as they are, they
    leave nothing in it to say so: the film's own blue, at the rail, lands
    at three quarters of it.
    """
    rng = np.random.default_rng(seed)
    image = np.empty((lines, width, 4), dtype=np.uint16)
    for c in (0, 1, 3):
        image[..., c] = rng.integers(1500, 6000, (lines, width))
    image[..., 2] = np.minimum(rng.integers(3000, 80000, (lines, width)),
                               65535)
    image[:, :margin] = 65535
    image[:, -margin:] = 65535
    return image


def _walk_and_look(tmp_path, infrared, sliders):
    """The sheet's walk prescan and its look at the exposure the sheet
    decided, for `_film_between_clear_margins`, read as the sheet reads them:
    ``(exposure, look, walk stats, look stats, the look's picture, taken)``.
    Each with the rail fractions and dimming the session hands the sheet
    (`session.pass_rail`, from the pass's own raw, reference and mask)."""
    from rps7200 import contact
    from rps7200.direct import DirectScanner
    from rps7200.protocol import DEPTH_16
    from rps7200.session import pass_rail

    calibrated_entry(tmp_path, dpi=300, image=_film_between_clear_margins())
    s = DemoScanner(tmp_path, speed=1e9)
    s.open()
    film = "negative"
    walk, _ = s.prescan(resolution=300, film=film)
    walked = pass_rail(s.last_pixels_raw, s.capture_record(), s.last_scan_meta)
    assert walked is not None and walked[0].shape == walk.shape[:2] + (3,)
    stats = contact.frame_stats(walk, rail=walked[0], headroom_scale=walked[1])
    default = contact.default_scales([stats], film, infrared)
    exposure = contact.scan_scales(default, contact.Common(**sliders), film,
                                   infrared)
    look = contact.look_scales(exposure)
    base = s.get_gain_offset()
    scales, record = DirectScanner.fixed_exposure_record(
        look.scales, {"blue_gain": look.blue_gain, "limited": ["", "", ""]},
        film=film, infrared=False, base_exposure=base.exposure,
        base_gain=base.gain)
    seen, _ = s.prescan(resolution=300, film=film, exposure_scale=tuple(scales),
                        depth=DEPTH_16, metering=record)
    looked = pass_rail(s.last_pixels_raw, s.capture_record(), s.last_scan_meta)
    s.close()
    assert looked is not None
    measured = contact.frame_stats(seen, look.taken, rail=looked[0],
                                   headroom_scale=looked[1])
    return exposure, look, stats, measured, seen, (walked[1], looked[1])


@pytest.mark.parametrize("sliders", [{}, {"overall": 1.0}])
def test_the_sheets_prediction_and_the_look_agree_on_clipping_for_a_source_that_clips(
        tmp_path, sliders):
    """What the test above could not catch: its source never reaches the rail
    and has no clear margin, so the correction never dims it. Here a good part
    of blue is read at the sensor's rail and the margins outside the metering
    slice make the correction dim the whole pass to 0.75 -- so the film's rail
    pixels sit at three quarters of the corrected picture, and the sheet, which
    asked whether a pixel was past 0.999 *there*, found 0.5% of blue clipped
    in the look where it was 57%, and called a frame "none over" that the
    walk's prediction had called over (demo tour, 2026-12-04).

    Judged on the rail fractions the walk's prediction and the look, which
    measures it, say the same: over, with the same share of blue."""
    from rps7200 import contact

    exposure, look, walk, measured, seen, (walk_dim, look_dim) = _walk_and_look(
        tmp_path, True, sliders)
    assert walk_dim < 0.8 and look_dim < 0.8, "both passes are dimmed"
    assert not any(look.capped)
    assert measured.source_clipped[2] > 0.3, "a good part of blue is at the rail"
    predicted, found = contact.judge(walk, exposure), contact.judge(measured,
                                                                    exposure)
    assert predicted.over and found.over
    for c in range(3):
        assert predicted.clipped[c] == pytest.approx(found.clipped[c], abs=0.03), c
    # at the exposure it was taken at the look is its own measurement: what it
    # holds at the rail is what clips, and its reason says no more than that
    assert found.clipped[2] == pytest.approx(measured.source_clipped[2], abs=1e-9)
    blue = next(r for r in found.reasons if "% of blue" in r)
    assert "already at the rail where it was read)" in blue
    assert "prescan again" not in blue
    # while the walk's, at an exposure it was not read at, says where to look
    assert any("prescan again to see" in r for r in predicted.reasons)
    # the corrected picture's own 0.999 saw almost none of it, in the look and
    # in the walk alike, where the rail fractions see what the sensor clipped
    blind = contact.frame_stats(seen, look.taken)
    assert blind.clipped(2, 1.0) < 0.02 < measured.clipped(2, 1.0) / 20


def test_a_walk_prescan_at_the_rail_is_over_at_a_lower_exposure_until_a_look_clears_it(
        tmp_path):
    """Read at the sensor's rail, a sample says only that it was at least that
    bright, so the sheet keeps it clipped at an exposure below the one it was
    read at (Stefan's call, 2026-12-04) -- and says to prescan again, because
    that is what shows what it was. Without infrared blue is scanned a good
    way under the walk's exposure: the walk holds the frame over, and the look
    at that exposure finds nothing at the rail."""
    from rps7200 import contact

    exposure, look, walk, measured, _seen, _dim = _walk_and_look(
        tmp_path, False, {})
    assert exposure.response[2] < 0.8, "blue is taken under the walk's"
    predicted, found = contact.judge(walk, exposure), contact.judge(measured,
                                                                    exposure)
    assert predicted.over and walk.source_clipped[2] > 0.15
    assert predicted.clipped[2] == pytest.approx(walk.source_clipped[2],
                                                 abs=1e-12)
    assert any("already at the rail where it was read: prescan again to see)"
               in r for r in predicted.reasons)
    assert not found.over and found.clipped[2] == 0.0


def test_the_demo_refuses_the_scan_path_measurement_as_a_failed_job(tmp_path):
    """The measurement needs a pass through an empty transport, which a
    stand-in made of stored film does not have. It says so itself, before the
    carriage moves, and the job fails as any does: no button is greyed for it,
    so the window's own path -- the question, the job, the failure line -- is
    what the demo exercises."""
    from rps7200.session import MeasureScanPath

    demo = DemoScanner("no-library-here", speed=1e9)
    events = _through_a_session(
        demo, tmp_path, [MeasureScanPath(reference=str(tmp_path / "s.npz"))])
    failed = [e for e in events if e.kind == "failed"]
    assert failed and "no empty transport" in failed[0].text, \
        [e.text for e in events]
    assert not list((tmp_path / "demo-library").glob("*/scan.json")), \
        "a pass was taken and filed"
    assert not (tmp_path / "scan_path.npz").exists()
