"""Scanning a whole roll, without a scanner attached.

Two things are load-bearing here and neither is guessable from the SANE source,
because the stock backend never drives this transport at all.

*The advance payload.* `SLIDE 04 01 00 01`, recovered from
`captures/600_ICE_FILM_STRIP_5.pcapng` -- CyberView walking a 5-frame strip.
This driver used to send `04 16 00 00`, with a zero where every observed advance
carried a 1.

*The confirmation.* `READ_STATE` byte 2 is the transport position, and it is the
only signal in any capture that says the film actually moved. It stepped
0 -> 1 -> 2 -> 3 -> 4 across that session's four advances and stayed put through
a session that never advanced. The reading taken immediately after the command
came back empty every time, so the poll has to survive a failed read rather than
read it as the end of the film.
"""

import inspect
import json
from dataclasses import replace

import numpy as np
import pytest

from rps7200 import framing, protocol
from rps7200.framing import MAX_HOLD_MOVES
from rps7200.direct import (
    SLIDE_PREV,
    FULL_FRAME,
    METER_EACH,
    METER_FIXED,
    METER_MODES,
    METER_NONE,
    METER_ONCE,
    ROLL_METER_MODES,
    SCSI_SLIDE,
    SLIDE_INIT,
    SLIDE_NEXT,
    VENDOR_PICTURE_COORDS,
    DirectScanner,
    UsbError,
    film_bounds,
    metering_region,
    frame_contrast,
    registration,
)
from conftest import (DEVICE_GAIN, DeviceAtCommands, FakeTransport, load_tool,
                      settings)


# --------------------------------------------------------------------------
# the transport commands
# --------------------------------------------------------------------------


def scanner_on(positions):
    s = DirectScanner(transport=FakeTransport(positions))
    s.verbose = False
    return s


def slides(transport):
    return [data for opcode, data in transport.sent if opcode == SCSI_SLIDE]


def test_the_advance_is_the_payload_the_vendor_sends():
    """04 01 00 01. The old 04 16 00 00 put a zero where the 1 has to be."""
    s = scanner_on([0, 1])
    s.advance(poll=0.0)
    assert slides(s.t) == [bytes([SLIDE_NEXT, 0x01, 0x00, 0x01])]


def test_slide_init_payload_is_unchanged():
    """Every scan sends this, so moving it would invalidate the library.

    `PROTOCOL_REVISION` marks entries as comparable only while the conversation
    with the device is identical; changing what a scan says would split every
    existing entry from every new one.
    """
    s = scanner_on([0])
    s.slide(SLIDE_INIT)
    assert slides(s.t) == [bytes([SLIDE_INIT, 0x16, 0x00, 0x00])]


def test_advance_waits_for_the_position_to_change():
    s = scanner_on([0, 0, 0, 1])
    assert s.advance(poll=0.0) == 1


def test_advance_survives_the_empty_read_that_follows_it():
    """The reading straight after the command came back empty in all four."""
    s = scanner_on([0, None, None, 1])
    assert s.advance(poll=0.0) == 1


def test_advance_that_never_moves_is_the_end_of_the_film():
    s = scanner_on([3, 3, 3, 3])
    assert s.advance(timeout=0.05, poll=0.0) is None


def test_read_state_reports_the_transport_position():
    s = scanner_on([4])
    assert s.read_state().position == 4


# --------------------------------------------------------------------------
# reading a prescan
# --------------------------------------------------------------------------


# Levels from a real 300 dpi prescan of a C-41 negative on this scanner: the
# empty aperture read 143/153/153 in R/G/B and the film 34/15/7. Getting that
# ratio right in the fixtures matters -- an earlier version had film at half the
# clear level, which is nothing like real film, and it hid a detector that was
# reporting a perfectly registered frame as 35 mm of drift.
CLEAR_LEVEL = 150
FILM_LEVELS = (34, 15, 7)


def blank(height=40, width=60, falloff=0.22):
    """An empty aperture: bright, with the lamp's falloff across the width.

    The falloff is ~22% centre to edge and is constant *down* each column, which
    is why it must not read as a picture.
    """
    profile = CLEAR_LEVEL * (1 - falloff * np.linspace(-1, 1, width) ** 2)
    return np.repeat(np.tile(profile, (height, 1))[:, :, None], 3, axis=2).astype(
        np.uint8
    )


def picture(height=40, width=60, seed=0):
    """Film with a picture on it: 5-20x darker than the empty aperture."""
    rng = np.random.default_rng(seed)
    varied = np.array(FILM_LEVELS) * (1 + rng.normal(0, 0.55, (height, width, 3)))
    return np.clip(varied, 0, 255).astype(np.uint8)


def test_blank_film_scores_no_contrast_despite_the_lamp_falloff():
    """The metric is column-wise for exactly this reason.

    Vignetting is ~22% across the sensor and constant down it. Measured across
    the width, empty film would read as a picture.
    """
    assert frame_contrast(blank()) < 0.001
    assert frame_contrast(picture()) > 0.1


def test_registration_reports_a_signed_offset_in_units():
    marks = registration(picture())
    assert set(marks) >= {"x0", "x1", "offset", "offset_units", "margin",
                          "margin_units"}
    assert not any(key.endswith("_mm") for key in marks), marks
    assert isinstance(marks["offset"], int)


# --------------------------------------------------------------------------
# the roll loop
# --------------------------------------------------------------------------


class FakeRoll(DirectScanner):
    """A strip of pictures, driven with no USB underneath.

    ``strip`` is one entry per transport position: an image for a picture, None
    for clear film past the end.
    """

    def __init__(self, strip, base=(8000, 20000, 50000, 8000), fail_at=(),
                 echoes=False):
        self.verbose = False
        self.strip = list(strip)
        self.at = 0
        self.fail_at = set(fail_at)
        # `echoes` is the question this device answers in the negative. Across
        # 17 READ GAIN/OFFSET responses in the strip capture only bytes 66-68 --
        # the live R/G/B offsets -- ever change; the exposure fields hold the
        # same reference however different the value just written. The roll has
        # to be right either way, so both models are exercised.
        self.echoes = echoes
        self.reference = settings(*base)
        self._settings = self.reference
        self.exposures = []
        self.prescans = []
        self.slid = []
        self.metered_channels = []
        self.frames_scanned = []
        self.metered_for_infrared = []
        self.advances = 0
        self.prescan_keep_raw = []

    # -- the device
    def get_gain_offset(self):
        return self._settings if self.echoes else self.reference

    def set_gain_offset(self, s, infrared=False):
        self._settings = s

    def position(self):
        return self.at

    def advance(self, steps=1, timeout=30.0, poll=0.5):
        if self.at + 1 >= len(self.strip):
            return None
        self.at += 1
        self.advances += 1
        return self.at

    # -- the passes
    def prescan(self, resolution=300, frame=None, keep_raw=False, shading=True,
                film="negative"):
        self.prescan_keep_raw.append(keep_raw)
        # `prescans` lets a test script what successive looks return, which is
        # how a correction's before/after pair gets simulated.
        if self.prescans:
            return self.prescans.pop(0), None
        frame_at = self.strip[self.at]
        return (blank() if frame_at is None else frame_at), None

    def slide(self, action=SLIDE_INIT, param=0x16, value=0):
        self.slid.append((action, param, value))

    def auto_exposure(self, target=0.7, infrared=False, film="negative", **kw):
        # The real one ALWAYS probes in RGB. `infrared` does not change the
        # probe; it says the scan that follows is RGBI, which is what gives
        # blue its headroom.
        self.metered_channels.append(3)
        self.metered_for_infrared.append(infrared)
        scales = [2.0] * 3
        # Metering leaves the device metered, as the real one does.
        self._settings = self._settings.scaled(scales)
        return scales

    def scan(self, resolution=300, infrared=True, exposure_scale=1.0, **kw):
        if self.at in self.fail_at:
            raise TimeoutError(f"pretend failure at position {self.at}")
        self.frames_scanned.append(tuple(kw.get("frame") or FULL_FRAME))
        settings = self.get_gain_offset().scaled(exposure_scale)
        self.set_gain_offset(settings)
        self.exposures.append(list(settings.exposure))
        n = 4 if infrared else 3
        return np.zeros((4, 4, n), np.uint16), {"resolution_dpi": resolution}


def test_the_first_picture_is_scanned_before_any_advance():
    """The film is already at picture 1; advancing first would skip it."""
    s = FakeRoll([picture(seed=i) for i in range(3)])
    out = list(s.scan_roll(frames=3, meter=METER_NONE))
    assert [f.index for f in out] == [0, 1, 2]
    assert [f.position for f in out] == [0, 1, 2]
    assert s.advances == 2          # between the three, not before the first


def test_a_blank_frame_is_skipped_and_the_roll_goes_on():
    """Stefan's "blank-frame" decision (2026-10-13): a place with no picture
    -- a missed shot, a fogged frame -- is skipped, not the end of the film.
    It is yielded `blank`, with its prescan and no image, and the frame after
    it is scanned. It used to end the roll there and then."""
    s = FakeRoll([picture(seed=0), picture(seed=1), None, picture(seed=3)])
    out = list(s.scan_roll(meter=METER_NONE))
    assert [f.index for f in out] == [0, 1, 2, 3]
    assert [f.blank for f in out] == [False, False, True, False]
    blank = out[2]
    assert blank.image is None and blank.error is None
    assert blank.prescan is not None and blank.registration["blank"] is True
    assert out[3].image is not None
    assert s.roll_strip_end is None


def test_two_blanks_in_a_row_are_the_end_of_the_film():
    """Clear film past the last frame ends the roll without being told how
    many -- on the second blank place, both prescanned and yielded. The
    strip's end is the first of them, 1-based."""
    s = FakeRoll([picture(seed=0), None, None, picture(seed=3)])
    out = list(s.scan_roll(meter=METER_NONE))
    assert [(f.index, f.blank) for f in out] == [(0, False), (1, True),
                                                 (2, True)]
    assert s.roll_strip_end == 2


def test_a_blank_whose_advance_does_not_move_ends_the_roll_there():
    s = FakeRoll([picture(seed=0), None])
    out = list(s.scan_roll(meter=METER_NONE))
    assert [(f.index, f.blank) for f in out] == [(0, False), (1, True)]
    assert s.roll_strip_end == 2


def test_a_blank_on_the_last_frame_asked_for_ends_where_asked():
    s = FakeRoll([picture(seed=0), None, picture(seed=2)])
    out = list(s.scan_roll(frames=2, meter=METER_NONE))
    assert [(f.index, f.blank) for f in out] == [(0, False), (1, True)]
    assert s.roll_strip_end is None


def test_blanks_apart_with_a_frame_passed_between_are_not_two_in_a_row():
    """With a sparse ``only`` the places between are advanced past, not
    prescanned, so two blanks at chosen places are not 'in a row'."""
    s = FakeRoll([picture(seed=0), None, picture(seed=2), picture(seed=3),
                  picture(seed=4), None, picture(seed=6)])
    out = list(s.scan_roll(only=(1, 5), meter=METER_NONE))
    assert [(f.index, f.blank) for f in out] == [(1, True), (5, True)]
    assert s.roll_strip_end is None


def test_an_advance_that_raises_after_a_blank_ends_the_roll_as_before():
    """The advance after a blank is the roll's own, as `keep_going`'s is: a
    SLIDE_NEXT that raises there leaves the roll with the exception. Caught
    by the frame's own handler, it was filed as a failure of the next place
    -- carrying the blank's prescan -- and the film advanced a second time,
    so the counter read behind the count and the rest of the strip was
    never scanned."""
    class RaisesOnce(FakeRoll):
        raised = False

        def advance(self, steps=1, timeout=30.0, poll=0.5):
            if self.at == 1 and not self.raised:
                self.raised = True
                raise UsbError("SLIDE refused")
            return super().advance(steps, timeout, poll)

    s = RaisesOnce([picture(seed=0), None, picture(seed=2), picture(seed=3)])
    out = []
    with pytest.raises(UsbError, match="SLIDE refused"):
        for frame in s.scan_roll(meter=METER_NONE):
            out.append(frame)
    assert [(f.index, f.blank, f.error) for f in out] == [
        (0, False, None), (1, True, None)]
    assert s.advances == 1


def test_a_blank_place_chosen_again_is_scanned():
    """Stefan's "blank-resume" answer, as adopted: a place found blank is
    settled unless chosen, and ticking it on the sheet or naming it in
    --only takes it again. The caller names the places it chose knowing
    they had read blank (``take_blank``); one of them is scanned whatever
    its contrast -- a dense frame that only read blank is the case -- and a
    place nobody knew was blank is still skipped."""
    s = FakeRoll([picture(seed=0), None, picture(seed=2), None,
                  picture(seed=4)])
    out = list(s.scan_roll(only=(1, 3), take_blank=frozenset({1}),
                           meter=METER_NONE))
    assert [(f.index, f.blank) for f in out] == [(1, False), (3, True)]
    assert out[0].image is not None
    assert out[0].registration["blank_chosen"] is True
    assert "blank_chosen" not in out[1].registration


def test_a_roll_stops_when_the_transport_will_not_move():
    s = FakeRoll([picture(seed=0)])
    out = list(s.scan_roll(frames=10, meter=METER_NONE))
    assert len(out) == 1


def test_a_roll_stops_at_the_frame_count():
    s = FakeRoll([picture(seed=i) for i in range(6)])
    out = list(s.scan_roll(frames=2, meter=METER_NONE))
    assert len(out) == 2


def test_skip_resumes_a_part_scanned_roll():
    s = FakeRoll([picture(seed=i) for i in range(6)])
    out = list(s.scan_roll(frames=2, skip=3, meter=METER_NONE))
    assert [f.index for f in out] == [3, 4]


def test_a_roll_counts_from_where_the_film_was_put():
    """`first_index` is the transport position the caller put the film on, so
    a frame's index is its place on the strip -- and `only` and `frames` count
    the same way. Counting from 0 wherever the film was is what numbered the
    frame on the counter's 10 as frame 1."""
    s = FakeRoll([picture(seed=i) for i in range(9)])
    s.at = 3
    out = list(s.scan_roll(frames=2, first_index=3, meter=METER_NONE))
    assert [f.index for f in out] == [3, 4]
    assert [f.position for f in out] == [3, 4]

    s = FakeRoll([picture(seed=i) for i in range(9)])
    s.at = 3
    out = list(s.scan_roll(only=(5,), first_index=3, meter=METER_NONE))
    assert [(f.index, f.position) for f in out] == [(5, 5)]
    assert s.at == 5, "and the roll ends at its last chosen frame"


def test_only_scans_the_frames_that_were_chosen():
    """The point of a survey: pay for the four good frames, not the seventeen."""
    s = FakeRoll([picture(seed=i) for i in range(6)])
    out = list(s.scan_roll(only=(1, 3), meter=METER_NONE))
    assert [f.index for f in out] == [1, 3]
    assert [f.position for f in out] == [1, 3]


def test_a_frame_nobody_chose_is_not_even_prescanned():
    """It costs its advance and nothing else -- 7 seconds rather than 13."""
    s = FakeRoll([picture(seed=i) for i in range(6)])
    list(s.scan_roll(only=(2,), meter=METER_NONE))
    assert len(s.prescan_keep_raw) == 1      # frame 2 only
    assert s.advances == 2                   # 0 -> 1 -> 2, then stop


def test_the_roll_ends_after_the_last_chosen_frame():
    """No walking out the rest of a strip the operator has already judged."""
    s = FakeRoll([picture(seed=i) for i in range(9)])
    out = list(s.scan_roll(only=(0, 1), meter=METER_NONE))
    assert [f.index for f in out] == [0, 1]
    assert s.advances == 1
    assert s.at == 1


def test_choosing_no_frames_scans_nothing_and_never_moves_the_film():
    s = FakeRoll([picture(seed=i) for i in range(4)])
    assert list(s.scan_roll(only=(), meter=METER_NONE)) == []
    assert s.advances == 0
    assert s.prescan_keep_raw == []


def test_a_stop_is_looked_at_while_advancing_past_unchosen_frames():
    """Walking past ten frames must not be ten seconds of ignoring stop."""
    s = FakeRoll([picture(seed=i) for i in range(8)])
    out = list(s.scan_roll(
        only=(6,), meter=METER_NONE, should_stop=lambda: s.advances >= 2
    ))
    assert out == []
    assert s.advances == 2


def test_a_failed_frame_does_not_end_the_roll():
    """A roll takes hours; one bad frame must not cost the rest of it."""
    s = FakeRoll([picture(seed=i) for i in range(4)], fail_at={1})
    out = list(s.scan_roll(frames=4, meter=METER_NONE))
    assert [f.ok for f in out] == [True, False, True, True]
    assert "pretend failure" in out[1].error


def test_a_roll_gives_up_after_enough_consecutive_failures():
    s = FakeRoll([picture(seed=i) for i in range(6)], fail_at={0, 1, 2, 3, 4})
    out = list(s.scan_roll(frames=6, meter=METER_NONE, max_failures=3))
    assert len(out) == 3
    assert all(f.error for f in out)


@pytest.mark.parametrize("echoes", [False, True], ids=["measured", "if-it-echoed"])
def test_exposure_does_not_compound_across_a_roll(echoes):
    """Every frame is exposed from the reference, never from the frame before.

    On this device that comes free: READ GAIN/OFFSET returns a fixed reference,
    not a readback, so scaling it always gives base x scale whatever was written
    before. The roll must not *depend* on that, so the same assertion runs
    against a device that does echo -- where getting it wrong would walk the
    exposure x2, x4, x8 over three frames.
    """
    base = [8000, 20000, 50000, 8000]
    s = FakeRoll([picture(seed=i) for i in range(3)], base=tuple(base),
                 echoes=echoes)
    list(s.scan_roll(frames=3, meter=METER_EACH))
    assert len(s.exposures) == 3
    for got in s.exposures:
        assert got[:3] == [min(65535, round(b * 2.0)) for b in base[:3]]


def test_infrared_is_never_metered():
    """Only R, G and B are. The fourth channel keeps the device's own value.

    From the strip capture: across all 17 passes the infrared exposure is 7745 --
    in the 300 dpi RGB metering passes and the 600 dpi RGBI scans alike -- while
    R, G and B move freely between them. Metering it would also cost a full
    scan's time per round, since a four-channel pass has a ~212 s floor whatever
    the resolution.
    """
    base = [8000, 20000, 50000, 7745]
    s = FakeRoll([picture(seed=i) for i in range(3)], base=tuple(base))
    list(s.scan_roll(frames=3, meter=METER_EACH, infrared=True))

    assert all(e[3] == 7745 for e in s.exposures), s.exposures
    assert all(e[0] != base[0] for e in s.exposures)      # R was metered
    # The probe is three-channel, never four -- that is not what the flag does.
    assert s.metered_channels == [3, 3, 3], s.metered_channels
    # But an RGBI scan must still be metered *as* one, or blue loses the
    # headroom it needs and clips: measured, a roll metered without it put blue
    # at 10.07x on a 6506 base, pinning the 16-bit timer at 65535.
    assert s.metered_for_infrared == [True, True, True], s.metered_for_infrared


def test_metering_once_holds_the_first_frames_exposure():
    base = [8000, 20000, 50000, 8000]
    s = FakeRoll([picture(seed=i) for i in range(3)], base=tuple(base))
    list(s.scan_roll(frames=3, meter=METER_ONCE))
    assert all(e == s.exposures[0] for e in s.exposures)


def test_a_dry_run_prescans_and_advances_but_never_scans():
    s = FakeRoll([picture(seed=i) for i in range(4)])
    out = list(s.scan_roll(frames=4, dry_run=True))
    assert s.exposures == []
    assert s.advances == 3
    assert all(f.prescan is not None and f.image is None for f in out)
    assert all("offset_units" in f.registration for f in out)


def test_an_unknown_meter_mode_is_refused():
    s = FakeRoll([picture()])
    with pytest.raises(ValueError, match="unknown meter mode"):
        list(s.scan_roll(meter="auto"))


def test_a_drifted_frame_shows_up_as_a_narrower_picture():
    """A frame hanging outside the aperture cannot be seen; a short one can.

    The prescan only covers the transport window, so a picture that has drifted
    partly out of it is simply not there to be detected. What is detectable is
    that what remains is narrower than a whole frame -- the vendor's fifth strip
    frame measured 8472 units against 10079 for the four before it.
    """
    whole = registration(picture(width=600))
    assert whole["shortfall"] < 0.05 * VENDOR_PICTURE_COORDS

    # A picture occupying only the right two thirds of the window: the rest of
    # the frame never reached the sensor.
    drifted = picture(width=600)
    drifted[:, :200] = blank(height=40, width=600)[:, :200]
    marks = registration(drifted)
    assert marks["shortfall"] > 0.2 * VENDOR_PICTURE_COORDS
    assert marks["offset"] > 0        # sits right of centre: under-advanced


def test_a_full_window_frame_is_not_reported_as_drift():
    """The failure this replaced, reproduced.

    The shape below is the one that catches a frame-finder out: a bright empty
    strip, a violent step at the film's edge, then a whole frame that is dark
    and nearly flat. Anything keying on how much a column *varies* picks the
    border, because the border varies far more than the picture does -- the film
    edge is not square to the sensor, so its columns hold clear on some rows and
    film on others.

    film_bounds keys on level instead, which does not depend on picture content,
    and has to report this frame as covering the window rather than as a sliver
    of drift.
    """
    height, width, edge = 40, 428, 9
    frame = picture(height=height, width=width, seed=3)
    clear = blank(height=height, width=width)
    # The film edge is not square to the sensor, so the boundary columns hold
    # clear on some rows and film on others. That is where the variance rule's
    # peak comes from: those columns read std 36-59 against the picture's 1-10.
    rng = np.random.default_rng(0)
    for row in range(height):
        cut = edge + int(rng.integers(0, 4))
        frame[row, :cut] = clear[row, :cut]


    # The border columns are the highest-variance thing in the frame, which is
    # exactly the trap: they must not be mistaken for where the picture stops.
    grey = frame.astype(float).mean(axis=2)
    assert grey.std(axis=0)[:edge + 4].max() > 3 * grey.std(axis=0)[edge + 8:].max()

    # The film covers all but the strip, so nothing is missing.
    level = registration(frame)
    assert level["shortfall"] < 0.05 * VENDOR_PICTURE_COORDS


def test_film_bounds_returns_the_whole_window_when_film_fills_it():
    """No empty aperture in view is the normal case, not a failure."""
    assert film_bounds(picture(width=200)) == FULL_FRAME


def test_the_roll_never_crops():
    """Every frame is scanned at the full transport window. No exceptions.

    A crop computed from a prescan cannot be undone: the pixels outside it were
    never read. The vendor does crop -- to 10080 x 6745 against the window's
    10344 x 6888 -- and on the strip capture's drifted fifth picture that cost
    it 1607 units, 5.7 mm of picture, unrecoverably. Scanning the whole window
    keeps that decision on the host, where it can be revisited.

    `registration` is recorded so a badly positioned frame can be *found*. It
    must never be wired to `set_scan_frame`.
    """
    s = FakeRoll([picture(seed=i) for i in range(3)])
    list(s.scan_roll(frames=3, meter=METER_NONE))
    assert s.frames_scanned, "no frames recorded"
    for got in s.frames_scanned:
        assert got == FULL_FRAME, f"scanned {got}, not the full window"


def test_media_is_read_from_byte_8_not_byte_6():
    """Measured with one variable changed: a strip going into the transport.

    Byte 8 read 1 empty and 0 loaded. Byte 6 said 0x1d -- no film by the old
    test -- in the very same reading that had a strip demonstrably loaded, which
    is why that reading could never be believed and was never allowed to block a
    scan.

    The captures cannot corroborate byte 8 and that is the point: all 737 of
    their READ STATE responses hold 0 there, because every one was taken with
    film in. An empty transport is the state they never contained.
    """
    from rps7200.protocol import State

    empty = State(button=False, warming_up=False, scanning=0x1D, busy=1, position=2)
    loaded = State(button=False, warming_up=False, scanning=0x1D, busy=0, position=4)

    assert empty.no_media and not empty.media_loaded
    assert loaded.media_loaded and not loaded.no_media
    # Byte 6 is identical in both, which is exactly why it cannot decide this.
    assert empty.scanning == loaded.scanning


# --- registration correction ------------------------------------------------

def framed(gap_left=0, gap_right=0, height=40, width=428, seed=0):
    """A frame with a gap of the given width at one or both edges.

    The gap is unexposed base: brighter than the picture and flat down the
    column. Both properties are needed -- the detector requires both, because
    every earlier one keyed on a single property and was wrong somewhere.
    """
    rng = np.random.default_rng(seed)
    a = np.clip(np.array(FILM_LEVELS) * (1 + rng.normal(0, 0.55, (height, width, 3))),
                0, 255)
    if gap_left:
        a[:, :gap_left] = 200.0
    if gap_right:
        a[:, -gap_right:] = 200.0
    return a.astype(np.uint8)


def test_gap_needs_to_be_bright_and_flat():
    """Either property alone is what made four earlier detectors wrong."""
    from rps7200.framing import gap_edges

    assert gap_edges(framed(gap_left=5)) == (5, 0)
    assert gap_edges(framed(gap_right=5)) == (0, 5)
    assert gap_edges(framed()) == (0, 0)

    # bright but not flat -- a sunlit area, not a gap
    rng = np.random.default_rng(1)
    noisy = framed()
    noisy[:, :6] = np.clip(rng.normal(200, 60, (40, 6, 3)), 0, 255).astype(np.uint8)
    assert gap_edges(noisy)[0] == 0


def test_a_reading_beyond_the_aperture_is_refused():
    """The bound is arithmetic: 345.2 units of aperture, ~340.6 of frame.

    A larger reading is the detector failing, and acting on it would drive the
    transport on the strength of a number known to be impossible. The 36 mm
    model's detector, retired from the driver on 2026-10-13 and kept for the
    stored studies.
    """
    from conftest import load_tool

    history = load_tool("roll_registration_history")
    registration_error = history.registration_error
    MAX_REGISTRATION_UNITS = history.MAX_REGISTRATION_UNITS

    off, why = registration_error(framed(gap_left=4))
    assert off is not None and 0 < off <= MAX_REGISTRATION_UNITS

    off, why = registration_error(framed(gap_left=20))
    assert off is None and "exceeds" in why


def test_gaps_at_both_edges_are_not_drift():
    from conftest import load_tool

    registration_error = load_tool("roll_registration_history").registration_error

    off, why = registration_error(framed(gap_left=4, gap_right=4))
    assert off is None and "both edges" in why


@pytest.mark.parametrize("reader", [True, False])
def test_the_second_look_bounds_both_readers_alike(monkeypatch, reader):
    """One gross bound for a hold's second look, whichever detector reads the
    frame: `framing.MAX_CORRECTION_UNITS`, from the measured frame (21.8
    units since 2026-10-13, 22.3 under the 36 mm model). A reading just
    inside it lets the hold go on; just past it, the frame is left alone."""
    from rps7200 import direct

    bound = framing.MAX_CORRECTION_UNITS
    assert bound == pytest.approx(21.82, abs=0.01)

    def look_at(offset):
        class Reader:
            def reread(self, number, image):
                return offset

        if reader:
            walk = framing.StripWalk(reader=Reader())
        else:
            walk = framing.StripWalk()
            walk.base = framing.FilmBase(level=37.0, flatness=1.0, bands=4,
                                         spread=0.0)
            monkeypatch.setattr(direct, "frame_offset",
                                lambda image, base, model=None:
                                framing.Reading(offset, 1.0, "left-gap"))
        return direct._SecondLook(0, walk, 2.0)(np.zeros((4, 4, 3)))

    assert look_at(-(2.0 + bound - 0.05))[0] is True
    ok, why = look_at(-(2.0 + bound + 0.05))
    assert ok is False and "not where any of this predicted" in why


def test_the_second_look_reads_through_the_walks_own_model(monkeypatch):
    """A walk built on another model -- the 36 mm one
    `tools/roll_registration_history` replays -- judges through it, and its
    hold's second look did not: it read the frame and bounded it through
    the measured frame whatever the walk was built on."""
    from rps7200 import direct

    history = load_tool("roll_registration_history")
    model = history.HISTORIC_MODEL
    walk = framing.StripWalk(model=model)
    walk.base = framing.FilmBase(level=37.0, flatness=1.0, bands=4,
                                 spread=0.0)
    seen = []

    def offset_of(reading):
        def frame_offset(image, base, *, model=None):
            seen.append(model)
            return framing.Reading(reading, 1.0, "left-gap")
        return frame_offset

    # Between the two bounds: inside the 36 mm model's 22.3, past 21.8.
    between = -(2.0 + (model.max_correction_units
                       + framing.MAX_CORRECTION_UNITS) / 2)
    monkeypatch.setattr(direct, "frame_offset", offset_of(between))
    ok, _why = direct._SecondLook(0, walk, 2.0)(np.zeros((4, 4, 3)))
    assert seen == [model]
    assert ok is True


def test_correction_is_off_unless_asked():
    s = FakeRoll([framed(gap_left=4) for _ in range(3)])
    list(s.scan_roll(frames=3, meter=METER_NONE))
    assert s.slid == [] or all(a == SLIDE_INIT for a, _, _ in s.slid), s.slid


#: A gap this wide is a real error: 10 columns of base where the measured
#: frame, centred, shows none -- it overhangs both edges by 3.8 columns -- so
#: the frame wants about -11.1 units, past the 2.84 the transport can deliver.
OUT_BY_A_GAP = 10


class _ReaderSaying:
    """An edge reader that reads every frame at one offset, for the paths the
    strip-level detector cannot reach: a frame the measured frame calls
    nearly centred shows no base at all, so its left gap abstains."""

    def __init__(self, units: float):
        self.units = units

    def observe(self, number, image):
        return {"reader": "test"}

    def judge(self, number, image):
        return self.units, {"source": "measured"}

    def reread(self, number, image):
        return None


def aimable(count, gap=OUT_BY_A_GAP):
    """A strip long enough for the ensemble to arm on.

    One frame cannot be aimed and neither can two, by construction rather than
    by accident: the base needs bands from two frames, and the prior needs an
    advance between two placed ones before it can say anything. Frame 3 is the
    first that two members can both see, which is the bootstrap the operator
    asked for and also the earliest the evidence allows.
    """
    return [framed(gap_left=gap, seed=n) for n in range(count)]


def test_a_frame_on_its_own_is_never_aimed():
    """The gate, at the roll level. `gap_edges` would have moved film here on
    one detector's word, which is what it did wrongly on four of nine frames."""
    s = FakeRoll(aimable(1))
    frames = list(s.scan_roll(frames=1, meter=METER_NONE, correct=True))
    assert [x for x in s.slid if x[0] in (0x00, 0x01)] == []
    fix = frames[0].registration["correction"]
    assert fix["outcome"] == "abstained"
    assert "base level is not calibrated" in fix["reason"]


def test_a_dry_run_measures_but_never_moves():
    s = FakeRoll(aimable(3))
    frames = list(s.scan_roll(frames=3, meter=METER_NONE, correct_dry_run=True))
    sub = [x for x in s.slid if x[0] in (0x00, 0x01)]
    assert sub == [], sub
    fix = frames[2].registration["correction"]
    assert fix["moved"] is False
    assert fix["outcome"] == "dry_run"
    assert fix["would_send"]["action"] == 0x01      # gap left -> move back
    assert fix["would_send"]["param"] >= 1


def test_an_error_inside_the_deadband_is_left_alone():
    """Smallest possible move is 2.84 units, so correcting 1.0 cannot help.

    Through a reader that says so: the strip-level detector cannot say it any
    more. Its frame is the measured one since 2026-10-13, wider than the
    aperture, so a frame inside the deadband shows no base at the left and
    the left gap abstains -- see the test below.
    """
    s = FakeRoll(aimable(3))
    frames = list(s.scan_roll(frames=3, meter=METER_NONE, correct=True,
                              edge_reader=lambda film: _ReaderSaying(1.0)))
    assert [x for x in s.slid if x[0] in (0x00, 0x01)] == []
    assert all(f.registration["correction"]["outcome"] == "in_place"
               for f in frames)


def test_a_frame_showing_no_base_is_left_as_it_came():
    """Centred, the measured frame overhangs both edges (-3.05 units of base
    each side), so a frame that needs no move shows no base, and the left
    gap -- and with it the strip-level detector -- abstains. Under the 36 mm
    model a 3-column gap read as in place; it reads as -5.5 units now."""
    s = FakeRoll(aimable(3, gap=0))
    frames = list(s.scan_roll(frames=3, meter=METER_NONE, correct=True))
    assert [x for x in s.slid if x[0] in (0x00, 0x01)] == []
    assert all(f.registration["correction"]["outcome"] == "abstained"
               for f in frames)


def test_a_real_error_is_corrected_the_other_way():
    """A gap on the left means the frame sits too far +x, so it must come back.

    Getting this backwards drives every frame of a roll the wrong way, and the
    transport gives no signal that it happened.
    """
    s = FakeRoll(aimable(3))
    frames = list(s.scan_roll(frames=3, meter=METER_NONE, correct=True))
    sub = [x for x in s.slid if x[0] in (0x00, 0x01)]
    assert sub, "frame 3 is measurable by two members and should have moved"
    action, param, value = sub[0]
    assert action == 0x01                      # backward
    assert value == 0x04
    fix = frames[2].registration["correction"]
    assert fix["moved"] is True
    assert fix["decision_units"] < 0
    # Aimed at the measured frame: 10 columns of base and 3.8 of overhang,
    # -11.1 units, param 9. The 36 mm model aimed at +2.3 units of base and
    # asked for -6.2, param 4.
    assert fix["decision_units"] == pytest.approx(
        (framing.target_base_columns(428) - OUT_BY_A_GAP)
        * framing.units_per_column_hold(428), abs=0.01)
    assert param == DirectScanner.param_for_units(fix["decision_units"]) == 9


def test_a_correction_that_does_not_land_is_reported():
    """Backlash swallows a move. Saying so is the whole point of re-measuring.

    Here the prescan never changes, so the film never appears to move. It
    must say so -- `no_effect`, the transport did not follow -- rather than
    report the distance it asked for as though it had been delivered, and it
    says it as soon as two moves have asked for more than any backlash could
    swallow rather than spending its last move first.
    """
    s = FakeRoll(aimable(3))
    frames = list(s.scan_roll(frames=3, meter=METER_NONE, correct=True))
    fix = frames[2].registration["correction"]
    assert fix["moved"] is True
    assert fix["outcome"] == "no_effect"
    assert 2 <= fix["moves"] <= MAX_HOLD_MOVES
    asked = sum(m["asked_units"] for m in fix["moves_sent"])
    assert abs(asked) >= framing.NO_EFFECT_UNITS


def test_a_corrected_frame_keeps_the_picture_it_arrived_as():
    """A corrected prescan replaces the original outright, so without this the
    only account of whether a correction helped is the detector's own."""
    s = FakeRoll(aimable(3))
    # Scripted so the verification pass is a different picture from the one
    # the frame arrived as; the strip fixture hands back one array object
    # every time, which cannot show a replacement happening at all.
    arrived = framed(gap_left=OUT_BY_A_GAP, seed=2)
    after = framed(gap_left=3, seed=9)
    s.prescans = [framed(gap_left=OUT_BY_A_GAP, seed=0),
                  framed(gap_left=OUT_BY_A_GAP, seed=1),
                  arrived, after, after, after]
    frames = list(s.scan_roll(frames=3, meter=METER_NONE, correct=True))
    moved = frames[2]
    assert moved.registration["correction"]["moved"] is True
    assert moved.prescan_before is arrived
    assert moved.prescan is not arrived


def test_a_frame_that_needed_no_move_keeps_no_before_picture():
    """No clutter for the frames that were already right -- and a file that
    exists only where something happened is itself a signal."""
    s = FakeRoll(aimable(3, gap=0))         # centred: no base in view
    frames = list(s.scan_roll(frames=3, meter=METER_NONE, correct=True))
    assert all(f.prescan_before is None for f in frames)


def test_an_ordinary_roll_carries_no_walk_at_all():
    """Nothing asked for aiming, so nothing is calibrated, remembered or
    recorded. A roll that does not want this must be untouched by it."""
    s = FakeRoll(aimable(3))
    frames = list(s.scan_roll(frames=3, meter=METER_NONE))
    assert all("correction" not in (f.registration or {}) for f in frames)
    assert all("base" not in (f.registration or {}) for f in frames)


def test_an_unverified_move_leaves_no_trace_in_the_prior():
    """The film has moved and nothing knows how far, so what this frame
    contributed is now a stale number -- and one bad delta is the poison a
    median cannot fix once a few of them agree."""
    from rps7200.framing import StripWalk

    walk = StripWalk()
    walk.placed[4] = -5.7
    walk.record(4, None, 9.5, verified=False)
    assert 4 not in walk.placed
    assert walk.history() == []


# --- automatic filing -------------------------------------------------------

def _debug_scanner(**kw):
    from rps7200.direct import DirectScanner

    class Detached(DirectScanner):
        def __init__(self, **kw):
            super().__init__(transport=object(), **kw)
            self._own_transport = False

    return Detached(**kw)


def test_filing_is_off_by_default(monkeypatch):
    """Ordinary use is not burdened. CLAUDE.md says who must turn it on.

    Unset rather than assumed unset: CLAUDE.md also tells Claude to export it
    always, and in that shell the default this is about is not the one read.
    """
    monkeypatch.delenv("RPS7200_DEBUG", raising=False)
    assert _debug_scanner().debug is False
    assert _debug_scanner(debug=True).debug is True


def test_the_environment_can_turn_filing_on(monkeypatch):
    """A probe script inherits it rather than having to remember."""
    monkeypatch.setenv("RPS7200_DEBUG", "1")
    assert _debug_scanner().debug is True
    monkeypatch.setenv("RPS7200_DEBUG", "0")
    assert _debug_scanner().debug is False
    monkeypatch.setenv("RPS7200_DEBUG", "on")
    assert _debug_scanner().debug is True


def test_nothing_is_written_while_the_device_is_open(tmp_path, monkeypatch):
    """Queue during, write after. Gzipping an entry with the device open and
    idle preceded a wedge once, which is why the tools have always worked this
    way and why the driver now does too."""
    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path))
    s = _debug_scanner(debug=True)
    img = np.random.default_rng(0).integers(0, 255, (8, 16, 3), dtype=np.uint8)
    meta = {"resolution_dpi": 300, "channels": 3, "channel_order": ["r", "g", "b"],
            "width": 16, "height": 8, "depth": 8, "frame": [0, 0, 10343, 6887],
            "bytes_per_line": 48, "film": "negative", "protocol_revision": 1}

    s._debug_capture(img, meta)
    s._debug_capture(img, meta)
    assert len(s._debug_pending) == 2
    # Spooled beside the library, and nothing filed in it: a plain write of
    # the pass is all that happens with the device open.
    assert [p.name for p in tmp_path.iterdir()] == [".spool"], \
        "wrote while the session was open"

    s.close()
    assert s._debug_pending == []
    entries = [p for p in tmp_path.iterdir() if p.is_dir()]
    assert len(entries) == 2, sorted(p.name for p in tmp_path.iterdir())
    # This double keeps no bytes, so none may appear: bytes in an entry whose
    # pass kept none are another pass's. That a pass which did keep them is
    # filed with them, and reconstructs, is test_real_pass.py's.
    assert not any((e / "raw.bin.gz").exists() for e in entries)


def test_a_filing_failure_never_breaks_the_session(tmp_path, monkeypatch):
    """Losing the record beats losing the session that produced it."""
    blocker = tmp_path / "a-file-not-a-directory"
    blocker.write_text("", encoding="utf-8")
    # The library cannot create a directory underneath a regular file, so this
    # makes filing fail for a real reason rather than a contrived one.
    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(blocker / "library"))
    s = _debug_scanner(debug=True)
    s._debug_capture(np.zeros((4, 4, 3), np.uint8), {"resolution_dpi": 300})
    s.close()                      # must not raise
    assert s._debug_pending == []


_META = {"resolution_dpi": 300, "channels": 3, "channel_order": ["r", "g", "b"],
         "width": 16, "height": 8, "depth": 8, "frame": [0, 0, 10343, 6887],
         "bytes_per_line": 48, "film": "negative", "protocol_revision": 1}


def test_a_failed_filing_keeps_the_only_copy(tmp_path, monkeypatch):
    """The spool is the only copy of a pass until it is filed.

    It used to be unlinked in a `finally`, filed or not, so a full disk or a
    mistyped RPS7200_DEBUG_ROOT deleted every scan it could not file and left
    one log line per scan to say so.
    """
    blocker = tmp_path / "a-file-not-a-directory"
    blocker.write_text("", encoding="utf-8")
    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(blocker / "library"))
    said = []
    s = _debug_scanner(debug=True, log_hook=said.append)
    s._debug_capture(np.zeros((8, 16, 3), np.uint8), dict(_META))
    item = s._debug_pending[0]
    spool = item["image_path"].parent
    s.close()                                  # must not raise
    assert item["image_path"].exists(), "the pixels were deleted unfiled"
    assert item["meta_path"].exists(), "the record of the pass was deleted"
    assert any(str(spool) in m for m in said), "nobody was told where it is"
    # and the next pass cannot overwrite what was kept
    s._debug_capture(np.ones((8, 16, 3), np.uint8), dict(_META))
    assert s._debug_pending[0]["image_path"].parent != spool


def test_a_spooled_pass_describes_itself(tmp_path, monkeypatch):
    """A spool left behind -- a failed filing, a process that died before
    close() -- has to say what each pass was, or it cannot be filed later."""
    import json
    from rps7200.shading import ShadingReference

    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "lib"))
    s = _debug_scanner(debug=True)
    s._shading = ShadingReference(ref={0: np.full(16, 3.0)}, mean={0: 3.0},
                                  pixels_per_line=16)
    s._ccd_mask = b"\x01" * 16
    s._debug_capture(np.zeros((8, 16, 3), np.uint8), dict(_META))
    item = s._debug_pending[0]
    side = json.loads(item["meta_path"].read_text(encoding="utf-8"))
    assert side["meta"]["resolution_dpi"] == 300
    assert "captured" in side
    assert item["reference_path"].exists()
    assert item["mask_path"].read_bytes() == b"\x01" * 16
    # one reference file per calibration, not one per pass
    s._debug_capture(np.zeros((8, 16, 3), np.uint8), dict(_META))
    assert s._debug_pending[1]["reference_path"] == item["reference_path"]
    s.close()
    assert not item["meta_path"].exists(), "a filed pass left its record behind"
    assert not item["reference_path"].exists(), "the spool outlived its filing"


def _left_behind(tmp_path, monkeypatch, claim=False):
    """A spool a filing could not file: two passes under one reference, the
    second claimed by a caller when ``claim``."""
    from rps7200.shading import ShadingReference

    blocker = tmp_path / "a-file-not-a-directory"
    blocker.write_text("", encoding="utf-8")
    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(blocker / "library"))
    s = _debug_scanner(debug=True)
    s._shading = ShadingReference(ref={0: np.full(16, 3.0)}, mean={0: 3.0},
                                  pixels_per_line=16)
    first, second = (np.full((8, 16, 3), v, np.uint8) for v in (1, 2))
    for n, image in enumerate((first, second)):
        s._ccd_mask = bytes([n]) * 16
        s.last_raw = bytes([n]) * 48
        s.last_raw_layout = {"width": 16, "channels": 3, "lines": 8}
        s._debug_capture(image, dict(_META))
    if claim:
        s.debug_claim(second)
    spool = s._debug_pending[0]["image_path"].parent
    s._debug_flush(settle=True)                  # fails: the root is a file
    return spool, (first, second)


def test_nothing_is_compressed_while_the_device_is_open(tmp_path, monkeypatch):
    """CLAUDE.md's rule, held of the shading reference too: the spool's copy,
    the session's cached one, the calibration archive's and a plain library
    entry's were all compressed with the device open."""
    import zipfile

    from rps7200 import library
    from rps7200.shading import ShadingReference

    def stored(path):
        with zipfile.ZipFile(path) as z:
            return all(i.compress_type == zipfile.ZIP_STORED
                       for i in z.infolist())

    reference = ShadingReference(ref={0: np.full(16, 3.0)}, mean={0: 3.0},
                                 pixels_per_line=16)
    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "lib"))
    s = _debug_scanner(debug=True)
    s._shading = reference
    s._debug_capture(np.zeros((8, 16, 3), np.uint8), dict(_META))
    assert stored(s._debug_pending[0]["reference_path"])
    assert stored(s.save_shading(tmp_path / "cache" / "shading.npz"))
    archive = s.archive_calibration(
        {"reference": reference, "data": b"\x00" * 34, "ccd_mask": b"\x00" * 16,
         "resolution": 3600, "pixels_per_line": 16, "bytes_per_line": 34},
        tmp_path / "calibration")
    assert stored(archive / "shading.npz")
    entry = library.save(np.zeros((8, 16, 3), np.uint8), dict(_META),
                         root=tmp_path / "plain", reference=reference,
                         compress=False)
    assert stored(entry / "shading.npz")
    assert ShadingReference.load(entry / "shading.npz").pixels_per_line == 16


def test_a_spooled_pass_names_its_own_files(tmp_path, monkeypatch):
    """The reference is written once per calibration, beside the first pass
    that used it: without its name, a spool filed by hand had to guess which
    `NNN-shading.npz` applied to which pass."""
    import json

    spool, _ = _left_behind(tmp_path, monkeypatch, claim=True)
    sides = [json.loads(p.read_text(encoding="utf-8"))
             for p in sorted(spool.glob("*-meta.json"))]
    assert [side["files"]["shading"] for side in sides] == [
        "001-shading.npz", "001-shading.npz"]
    assert [side["files"]["raw"] for side in sides] == [
        "001-raw.bin", "002-raw.bin"]
    assert [side["claimed"] for side in sides] == [False, True]


def test_a_spool_left_behind_can_be_filed(tmp_path, monkeypatch):
    """Its comment said it "can be filed later by hand", and nothing could."""
    from rps7200 import library, tiff
    from rps7200.direct import file_spool

    spool, (first, second) = _left_behind(tmp_path, monkeypatch)
    filed = file_spool(spool, tmp_path / "lib", say=lambda m: None)
    assert len(filed) == 2
    for entry, image, n in zip(filed, (first, second), (0, 1)):
        assert np.array_equal(tiff.read(str(entry / "scan.tif")), image)
        assert library.read_raw(entry) == bytes([n]) * 48
        assert (entry / "ccd_mask.bin").read_bytes() == bytes([n]) * 16
        assert (entry / "shading.npz").exists()
        record = json.loads((entry / "scan.json").read_text(encoding="utf-8"))
        assert "from-spool" in record["tags"] and "debug" in record["tags"]
    assert not spool.exists(), "the spool outlived its filing"


def test_a_spooled_pass_is_filed_under_the_time_it_was_taken(
        tmp_path, monkeypatch):
    """Filed after close(), or days later from a spool left behind, its id
    and `created` said when it was filed -- among another day's scans."""
    from rps7200 import library
    from rps7200.direct import file_spool

    taken = 1767323045.0                                 # 2026-01-02 03:04:05
    spool, _ = _left_behind(tmp_path, monkeypatch)
    for side in spool.glob("*-meta.json"):
        record = json.loads(side.read_text(encoding="utf-8"))
        side.write_text(json.dumps(dict(record, captured=taken)),
                        encoding="utf-8")
    later = file_spool(spool, tmp_path / "lib", say=lambda m: None)

    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "own"))
    s = _debug_scanner(debug=True)
    s._debug_capture(np.zeros((8, 16, 3), np.uint8), dict(_META))
    s._debug_pending[0]["captured"] = taken
    s.close()
    own = [tmp_path / "own" / r["id"] for r in library.entries(tmp_path / "own")]

    assert len(later) == 2 and len(own) == 1
    for entry in later + own:
        record = json.loads((entry / "scan.json").read_text(encoding="utf-8"))
        assert record["created"] == "2026-01-02T03:04:05+00:00"
        assert entry.name.startswith("20260102T030405Z")


def test_a_debug_filed_probe_or_hold_pass_is_tagged_for_what_it_was(
        tmp_path, monkeypatch):
    """Every one was tagged "debug" and nothing else, so a roll's probes or a
    hold's verification passes could be found only by reading records."""
    from rps7200 import library

    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path))
    s = _debug_scanner(debug=True)
    for role in ({"kind": "metering probe", "round": 1},
                 {"kind": "verification prescan", "for": "operator",
                  "roll_index": 2, "move": 1},
                 None):
        s._debug_capture(np.zeros((8, 16, 3), np.uint8),
                         dict(_META, **({"pass_role": role} if role else {})))
    s.close()
    tags = {str(((r.get("extra") or {}).get("pass_role") or {}).get("kind")):
            set(r["tags"]) - {"debug"} for r in library.entries(tmp_path)}
    assert tags == {"metering probe": {"probe"},
                    "verification prescan": {"hold"}, "None": set()}


def test_a_claimed_pass_in_a_spool_left_behind_is_filed_only_when_asked(
        tmp_path, monkeypatch):
    """Its caller files its own, and probably did."""
    from rps7200.direct import file_spool

    spool, _ = _left_behind(tmp_path, monkeypatch, claim=True)
    assert len(file_spool(spool, tmp_path / "lib", say=lambda m: None)) == 1
    assert spool.exists()
    assert len(file_spool(spool, tmp_path / "lib", claimed=True,
                          say=lambda m: None)) == 1
    assert not spool.exists()


def test_bytes_laid_out_for_another_pass_are_not_spooled(tmp_path, monkeypatch):
    """Another width or channel count is another photograph."""
    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "lib"))
    s = _debug_scanner(debug=True)
    s.last_raw = b"\x00" * 64
    s.last_raw_layout = {"width": 860, "lines": 573, "channels": 4}
    s._debug_capture(np.zeros((8, 16, 3), np.uint8), dict(_META))
    assert "raw_path" not in s._debug_pending[0]


def test_bytes_of_another_height_are_not_spooled_either(tmp_path, monkeypatch):
    """Bytes of another window, or of a read cut short, can share this pass's
    width and channels; only the rows they decode to tell them apart. Judged,
    as the session judges them, on what arrived less what realignment
    trimmed."""
    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "lib"))
    s = _debug_scanner(debug=True)
    s.last_raw = b"\x00" * 64
    s.last_raw_layout = {"width": 16, "lines": 20, "channels": 3,
                         "lines_received": 3 * 20}
    s._debug_capture(np.zeros((8, 16, 3), np.uint8), dict(_META))
    assert "raw_path" not in s._debug_pending[0]
    # 12 rows arrived and the realignment trimmed 4: these are the 8 rows'.
    s.last_raw_layout = {"width": 16, "lines": 12, "channels": 3,
                         "lines_received": 3 * 12}
    s._debug_capture(np.zeros((8, 16, 3), np.uint8),
                     dict(_META, stagger_realigned=4))
    assert "raw_path" in s._debug_pending[1]


def test_a_wait_for_image_data_is_counted_not_listed():
    """A read polls every 20 ms until the scanner has scanned that far: a long
    pass listed thousands of identical waits, burying the refusals that
    matter, against the log's own word that image READs are counted."""
    from rps7200.direct import _CommandLog
    from rps7200.protocol import SCSI_READ, _cmd
    from rps7200.usb_transport import NoDataYet

    class NotYet:
        def command(self, command, *a, **kw):
            raise NoDataYet("nothing yet")

    log = _CommandLog(NotYet())
    log.start()
    for _ in range(3):
        with pytest.raises(NoDataYet):
            log.command(_cmd(SCSI_READ, 4096), read_size=4096)
    with pytest.raises(NoDataYet):
        log.command(_cmd(0x15, 16), data=b"\x00")
    record = log.stop()
    assert record["image_reads"]["waits"] == 3
    assert [e["refused"] for e in record["sent"]] == ["NoDataYet"], \
        "a refusal of anything but image data is still listed"


def test_a_gain_or_offset_that_does_not_fit_its_byte_is_refused():
    """Masked, a gain of 256 went to the device as 0 while the pass's record
    said 256."""
    from conftest import FakeTransport

    s = DirectScanner(transport=FakeTransport(), debug=False)
    good = settings(8000, 20000, 50000, 8000)
    for bad in (replace(good, gain=[21, 33, 256, 25]),
                replace(good, offset=[-1, 10, 28, 10])):
        with pytest.raises(ValueError, match="one byte"):
            s.set_gain_offset(bad)
    assert s.t.sent == [], "sent something it could not have meant"
    s.set_gain_offset(good)
    assert len(s.t.sent) == 1


def test_nothing_sends_stop_scan():
    """The vendor never sends it, and it leaves the device unresponsive. An
    unused public `stop_scan` said the opposite -- that leaving a scan
    running is what wedges it, so this always makes the attempt -- which is
    an invitation to call it on a cleanup path."""
    from pathlib import Path

    assert not hasattr(DirectScanner, "stop_scan")
    repo = Path(__file__).resolve().parent.parent
    for path in [*(repo / "rps7200").glob("*.py"), *(repo / "tools").glob("*.py")]:
        assert "SCSI_SCAN, 0)" not in path.read_text(encoding="utf-8"), path


def test_a_pass_its_caller_files_is_not_filed_twice(tmp_path, monkeypatch):
    """Debug on, a tool filing its own entries, no duplicates.

    The window and the tools used to switch debug off to avoid writing every
    frame twice, and so filed none of the passes they do not keep themselves.
    Claiming a pass is how both can be true.
    """
    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "lib"))
    s = _debug_scanner(debug=True)
    kept = np.zeros((8, 16, 3), np.uint8)
    probe = np.ones((8, 16, 3), np.uint8)
    s._debug_capture(probe, dict(_META))
    s._debug_capture(kept, dict(_META))
    receipt = s.debug_claim(kept)
    receipt(tmp_path / "the-callers-own-entry")
    s.close()
    filed = [p for p in (tmp_path / "lib").iterdir() if p.is_dir()]
    assert len(filed) == 1, sorted(p.name for p in filed)
    from rps7200 import tiff
    assert np.array_equal(tiff.read(filed[0] / "scan.tif"), probe)


def test_a_claimed_pass_is_kept_until_its_caller_has_filed_it(
        tmp_path, monkeypatch):
    """A claim is a promise, and the spooled copy is the pass until it is kept.

    The flush at close() deleted a claimed pass on the claim alone, and every
    claimant files *after* close(): the window's writer, `tools/scan.py`'s
    loop, `tools/scan_roll.py`'s writer. A full library disk then lost the
    pass from both places -- the one case the spool exists for.
    """
    from rps7200 import library, tiff

    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "lib"))
    s = _debug_scanner(debug=True)
    kept = np.full((8, 16, 3), 7, np.uint8)
    s._debug_capture(kept, dict(_META))
    item = s._debug_pending[0]
    receipt = s.debug_claim(kept)
    s.close()                          # the claimant has not filed it yet
    assert item["image_path"].exists(), "deleted on the claim alone"
    assert library.entries(tmp_path / "lib") == []
    receipt(None)                      # ... and then it could not
    s.debug_settle()
    filed = library.entries(tmp_path / "lib")
    assert len(filed) == 1
    assert np.array_equal(
        tiff.read(tmp_path / "lib" / filed[0]["id"] / "scan.tif"), kept)
    assert not (tmp_path / "lib" / ".spool").exists(), "the spool outlived it"


def test_a_claimed_pass_is_let_go_as_soon_as_it_is_filed(tmp_path, monkeypatch):
    """Not at close(): the window holds one session all day, and a claimed
    frame kept until then put every frame of every roll in the spool twice
    over -- 43 GB for one roll at 7200 dpi."""
    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "lib"))
    s = _debug_scanner(debug=True)
    kept = np.zeros((8, 16, 3), np.uint8)
    s._debug_capture(kept, dict(_META))
    item = s._debug_pending[0]
    s.debug_claim(kept)(tmp_path / "the-callers-own-entry")
    assert not item["image_path"].exists()
    assert s._debug_pending == []


def test_a_claim_nobody_answers_for_is_filed_when_the_claimant_is_done(
        tmp_path, monkeypatch):
    """close() waits for an unanswered claim; `debug_settle` does not."""
    from rps7200 import library, tiff

    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "lib"))
    s = _debug_scanner(debug=True)
    kept = np.zeros((8, 16, 3), np.uint8)
    s._debug_capture(np.ones((8, 16, 3), np.uint8), dict(_META))
    s._debug_capture(kept, dict(_META))
    s.debug_claim(kept)
    s.close()
    # The probe nobody claimed is filed at close(), as it was before claims:
    # left to `debug_settle`, a second Ctrl-C in a tool -- which files and
    # settles after its `with` block -- left it unfiled in the spool.
    [probe] = library.entries(tmp_path / "lib")
    assert np.array_equal(
        tiff.read(tmp_path / "lib" / probe["id"] / "scan.tif"),
        np.ones((8, 16, 3), np.uint8))
    s.debug_settle()
    assert len(library.entries(tmp_path / "lib")) == 2


def test_a_session_whose_every_pass_was_claimed_leaves_no_spool(
        tmp_path, monkeypatch):
    """The reference is written once per calibration and removed with the
    spool, never per pass -- and with every pass claimed and answered for,
    nothing was left to file, so the flush returned before removing it: one
    directory per session in the library's `.spool`."""
    from rps7200.shading import ShadingReference

    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "lib"))
    s = _debug_scanner(debug=True)
    s._shading = ShadingReference(ref={0: np.full(16, 3.0)}, mean={0: 3.0},
                                  pixels_per_line=16)
    kept = np.zeros((8, 16, 3), np.uint8)
    s._debug_capture(kept, dict(_META))
    shading = s._debug_pending[0]["reference_path"]
    s.debug_claim(kept)(tmp_path / "the-callers-own-entry")
    assert shading.exists(), "the passes after this one still point at it"
    s.close()
    s.debug_settle()
    assert not shading.exists()
    assert not (tmp_path / "lib" / ".spool").exists(), "the spool outlived it"


def test_what_the_caller_adds_to_a_pass_reaches_its_debug_entry(
        tmp_path, monkeypatch):
    """A bracket's index and ratio, a roll frame's index and registration,
    are added after `scan` returns. The spool copied the meta before, so a
    bracket debug filing kept -- `--no-library` -- could not be merged again."""
    from rps7200 import library

    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "lib"))
    s = _debug_scanner(debug=True)
    meta = dict(_META)
    s._debug_capture(np.zeros((8, 16, 3), np.uint8), meta)
    meta["bracket_index"] = 2                   # as scan_bracket does, after
    s.close()
    [record] = library.entries(tmp_path / "lib")
    assert record["extra"]["bracket_index"] == 2


class Probed(DirectScanner):
    """`auto_exposure` with its probes answered, and what each was asked."""

    def __init__(self):
        self.verbose = False
        self.seen = []

    def get_gain_offset(self):
        return settings(8000, 20000, 50000, 8000)

    def set_gain_offset(self, s, infrared=False):
        pass

    def scan(self, **kw):
        self.seen.append((kw.get("film"), self._pass_role))
        self._pass_role = None
        return np.full((40, 60, 3), 30000, np.uint16), {}


def test_a_metering_probe_says_what_it_was_and_on_which_film():
    """Filed by debug filing alone, every probe said "negative" -- on a slide
    or a black and white roll too -- and nothing said it was a probe."""
    s = Probed()
    s.auto_exposure(film="bw", rounds=2, max_rounds=2)
    assert [film for film, _ in s.seen] == ["bw"] * len(s.seen)
    assert [role for _, role in s.seen] == [
        {"kind": "metering probe", "round": n} for n in range(1, len(s.seen) + 1)]


def test_a_verification_prescan_says_which_frame_it_served():
    reference = _lit()

    class Asked(FakeRoll):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.asked = []

        def prescan(self, **kw):
            self.asked.append((kw.get("film"), self._pass_role))
            self._pass_role = None
            return super().prescan(**kw)

    scanner = Asked([reference])
    scanner.prescans = [reference.copy(), np.roll(reference, 6, axis=1)]
    list(scanner.scan_roll(frames=1, resolution=300, infrared=False,
                           meter=METER_NONE, film="bw", roll="strip-a",
                           approved={0: _approved(1, 4.73, reference)}))
    verification = scanner.asked[1:]
    # The roll by name: an index alone is the same in every roll.
    assert verification == [("bw", {"kind": "verification prescan",
                                     "for": "operator", "roll": "strip-a",
                                     "roll_index": 0, "move": 1})]


def test_a_roll_s_metering_probes_say_which_roll_and_frame_they_served(
        monkeypatch):
    """Kept only by debug filing, a probe said `metering probe` and its
    round, and nothing tied it to a frame of a roll but its timestamp."""
    from conftest import scanner_at_commands

    scanner, _ = scanner_at_commands(monkeypatch)
    scanner.calibrate_shading()
    roles = []
    monkeypatch.setattr(scanner, "_debug_capture",
                        lambda image, meta, **kw: roles.append(
                            meta.get("pass_role")))
    list(scanner.scan_roll(frames=1, resolution=300, infrared=False,
                           meter="each", roll="strip-a", first_index=0))
    probes = [r for r in roles if r and r.get("kind") == "metering probe"]
    assert probes, roles
    assert all(r["roll"] == "strip-a" and r["roll_index"] == 0
               for r in probes), probes


def test_debug_filing_goes_into_the_callers_library(tmp_path, monkeypatch):
    """With `--library D:/lib` the frames went there and the probes and
    prescans that explain them into `./library`, wherever that was."""
    from rps7200 import library

    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "elsewhere"))
    s = _debug_scanner(debug=True)
    s.debug_root = tmp_path / "chosen"
    s._debug_capture(np.zeros((8, 16, 3), np.uint8), dict(_META))
    s.close()
    assert len(library.entries(tmp_path / "chosen")) == 1
    assert not (tmp_path / "elsewhere").exists()


def test_filing_off_queues_nothing():
    s = _debug_scanner(debug=False)
    s._debug_capture(np.zeros((4, 4, 3), np.uint8), {"resolution_dpi": 300})
    assert s._debug_pending == []


def test_scans_are_spooled_to_disk_not_held_in_ram(tmp_path, monkeypatch):
    """A 7200 dpi RGBI frame is 570 MB of pixels and as much again of raw bytes.

    Queueing seventeen of those in memory would want 19 GB, which is why only
    paths and small metadata stay resident. The shading reference (a few hundred
    kB) and the CCD mask (5172 bytes) are small enough to keep.
    """
    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "lib"))
    s = _debug_scanner(debug=True)
    big = np.zeros((300, 400, 4), np.uint16)
    s.last_raw = b"\x00" * 100_000
    s.last_raw_layout = {"width": 400, "lines": 300, "channels": 4,
                         "bytes_per_line": 3200}
    s._debug_capture(big, {"resolution_dpi": 300})

    held = s._debug_pending[0]
    assert "image" not in held, "the array is being kept in memory"
    assert "raw" not in held, "the raw bytes are being kept in memory"
    assert held["image_path"].exists()
    assert held["raw_path"].exists()
    # and the spool is beside the library, on its disk rather than in a
    # temporary directory that is RAM on many machines -- where nothing that
    # reads the library takes it for an entry
    from rps7200 import library
    spool = tmp_path / "lib" / DirectScanner.DEBUG_SPOOL_DIR
    assert held["image_path"].is_relative_to(spool)
    assert library.entries(tmp_path / "lib") == []
    assert library.verify(tmp_path / "lib") == []


def _spool_a_pass(s):
    # A line per plane per row, as the layout says: a third of that is bytes
    # filing holds to be another pass's (`raw.disagrees`).
    s.last_raw = b"\x00" * (3 * 8 * (48 + 2))
    s.last_raw_layout = {"format": "index", "width": 16, "lines": 8,
                         "channels": 3, "bytes_per_line": 48,
                         "line_stride": 50, "index_header": 2}
    s._debug_capture(np.zeros((8, 16, 3), np.uint8),
                     {"resolution_dpi": 300, "channels": 3,
                      "channel_order": ["r", "g", "b"], "width": 16, "height": 8,
                      "depth": 8, "frame": [0, 0, 10343, 6887],
                      "bytes_per_line": 48, "film": "negative",
                      "protocol_revision": 1})


def test_a_spool_removed_under_an_open_session_is_made_again(tmp_path,
                                                             monkeypatch):
    """Made once and never looked at again: with its directory gone -- a
    temporary-file cleaner, a hand -- every later pass failed at `np.save`
    with one log line each, for the rest of a session that can run days."""
    import shutil

    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "lib"))
    s = _debug_scanner(debug=True)
    lines = []
    s.log_hook = lines.append
    _spool_a_pass(s)
    shutil.rmtree(s._debug_spool)
    _spool_a_pass(s)
    assert s._debug_pending[-1]["image_path"].exists()
    assert any("has gone" in line for line in lines), lines


def test_a_pass_whose_spooled_files_went_is_not_filed_as_kept(tmp_path,
                                                             monkeypatch):
    """Its bytes deleted, a pass was reported 'kept in' a spool that did not
    hold them, and filing it left an INCOMPLETE entry around an empty
    raw.bin.gz. It is said to be gone, and no entry is begun."""
    from rps7200 import library

    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "lib"))
    s = _debug_scanner(debug=True)
    lines = []
    s.log_hook = lines.append
    _spool_a_pass(s)
    s._debug_pending[0]["raw_path"].unlink()
    image = s._debug_pending[0]["image_path"]
    s._debug_flush()
    assert any("was deleted before it could be" in line for line in lines), \
        lines
    assert not [p for p in (tmp_path / "lib").iterdir()
                if p.is_dir() and p.name != DirectScanner.DEBUG_SPOOL_DIR]
    assert library.verify(tmp_path / "lib") == []
    # Its pixels were not deleted, and are said to be kept where they are.
    assert image.exists()
    assert any(f"remain in {image.parent}" in line for line in lines), lines


def test_a_spool_deleted_under_the_session_is_not_said_to_keep_its_pass(
        tmp_path, monkeypatch):
    """The spool removed whole, a second pass spooled into a new one, and the
    flush reported the first as remaining in that new spool -- which never
    held it -- and left the new one on disk, empty, as a failure's is kept."""
    import shutil

    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "lib"))
    s = _debug_scanner(debug=True)
    lines = []
    s.log_hook = lines.append
    _spool_a_pass(s)
    shutil.rmtree(s._debug_spool)
    _spool_a_pass(s)
    spool = s._debug_spool
    s._debug_flush()
    assert any("are lost" in line for line in lines), lines
    assert not any("remain in" in line for line in lines), lines
    assert not spool.exists(), "an empty spool was kept as if it held a pass"
    assert s._debug_spool is None


def test_the_spool_is_cleaned_up_after_filing(tmp_path, monkeypatch):
    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "lib"))
    s = _debug_scanner(debug=True)
    s._debug_capture(np.zeros((8, 16, 3), np.uint8),
                     {"resolution_dpi": 300, "channels": 3,
                      "channel_order": ["r", "g", "b"], "width": 16, "height": 8,
                      "depth": 8, "frame": [0, 0, 10343, 6887],
                      "bytes_per_line": 48, "film": "negative",
                      "protocol_revision": 1})
    spool = s._debug_spool
    assert spool.exists()
    s.close()
    assert not spool.exists(), "the spool outlived the session"
    assert s._debug_spool is None


def test_the_spooled_array_is_let_go_before_its_file_is_unlinked(
        tmp_path, monkeypatch):
    """Windows will not unlink a file that is still mapped; POSIX will.

    So the flush held an `np.load(..., mmap_mode="r")` open across its own
    unlink and nothing complained on the machine it was written on, while on
    Windows every frame's spool survived -- 43 GB of a 7200 dpi roll left in
    the temporary directory, because the refusal was swallowed.

    The refusal is simulated here rather than waited for, so the platform that
    cannot see the bug is the one that guards against it.
    """
    import weakref
    from pathlib import Path

    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "lib"))

    mapped: dict[str, weakref.ref] = {}
    real_load = np.load

    def load(path, *args, **kw):
        array = real_load(path, *args, **kw)
        mapped[str(path)] = weakref.ref(array)   # weak: the flush owns it
        return array

    real_unlink = Path.unlink

    def unlink(self, *args, **kw):
        held = mapped.get(str(self))
        if held is not None and held() is not None:
            raise PermissionError(32, "the file is still mapped")  # WinError 32
        return real_unlink(self, *args, **kw)

    monkeypatch.setattr(np, "load", load)
    monkeypatch.setattr(Path, "unlink", unlink)

    s = _debug_scanner(debug=True)
    s._debug_capture(np.zeros((8, 16, 3), np.uint8),
                     {"resolution_dpi": 300, "channels": 3,
                      "channel_order": ["r", "g", "b"], "width": 16, "height": 8,
                      "depth": 8, "frame": [0, 0, 10343, 6887],
                      "bytes_per_line": 48, "film": "negative",
                      "protocol_revision": 1})
    spool = s._debug_spool
    s.close()
    assert mapped, "the flush never mapped anything; this test proves nothing"
    assert not spool.exists(), "the spool was still mapped when it was unlinked"
    assert s._debug_spool is None


# ---------------------------------------------------------------------------
# Stopping, and the bytes a prescan is filed with. Both of these were found on
# the hardware rather than here, which is why they are here now.
# ---------------------------------------------------------------------------


def test_a_stop_while_a_frame_is_running_ends_the_roll_after_it():
    """The ordinary case, and the one the button describes.

    A frame takes minutes; the operator presses stop somewhere inside that. The
    roll must finish the frame in hand -- abandoning a read is what costs a
    power cycle -- and then stop, without advancing the film again.
    """
    s = FakeRoll([picture(seed=i) for i in range(5)])
    stop = {"now": False}
    seen = []
    for rf in s.scan_roll(frames=5, infrared=False, meter=METER_NONE,
                          should_stop=lambda: stop["now"]):
        seen.append(rf.index)
        if len(seen) == 2:
            stop["now"] = True                   # pressed while frame 2 is in hand
    assert seen == [0, 1], seen
    # One advance to reach frame 2, and none after the stop.
    assert s.advances == 1, s.advances


def test_a_stop_during_the_advance_still_saves_the_next_frame():
    """The advance takes 2-7 seconds on the hardware. A stop landing inside it
    used to go unlooked-at until the frame after had been prescanned in full."""
    s = FakeRoll([picture(seed=i) for i in range(5)])
    stop = {"now": False}
    real_advance = s.advance

    def advance_and_press(*a, **kw):
        position = real_advance(*a, **kw)
        stop["now"] = True                       # pressed mid-advance
        return position

    s.advance = advance_and_press
    seen = [rf.index for rf in s.scan_roll(frames=5, infrared=False,
                                           meter=METER_NONE,
                                           should_stop=lambda: stop["now"])]
    # Frame 1, then the advance, then the stop is seen before frame 2 begins.
    assert seen == [0], seen


def test_a_stop_set_before_the_roll_starts_scans_nothing():
    s = FakeRoll([picture(seed=i) for i in range(5)])
    seen = [rf.index for rf in s.scan_roll(frames=5, infrared=False,
                                           meter=METER_NONE,
                                           should_stop=lambda: True)]
    assert seen == []
    assert s.advances == 0


def test_without_a_stop_the_roll_runs_to_its_frame_count():
    s = FakeRoll([picture(seed=i) for i in range(5)])
    seen = [rf.index for rf in s.scan_roll(frames=3, infrared=False,
                                           meter=METER_NONE)]
    assert seen == [0, 1, 2]
    assert s.advances == 2


def test_a_roll_prescan_keeps_its_own_bytes():
    """Otherwise `capture_record()` hands back whatever the previous pass left
    in `last_raw`, and the prescan is filed with another photograph's bytes --
    which is what happened to three entries on the hardware run."""
    s = FakeRoll([picture(seed=i) for i in range(3)])
    list(s.scan_roll(frames=2, infrared=False, meter=METER_NONE, keep_raw=True))
    assert s.prescan_keep_raw and all(s.prescan_keep_raw), s.prescan_keep_raw


def test_a_roll_asked_not_to_keep_raw_does_not_make_the_prescan_keep_it():
    s = FakeRoll([picture(seed=i) for i in range(3)])
    list(s.scan_roll(frames=2, infrared=False, meter=METER_NONE, keep_raw=False))
    assert not any(s.prescan_keep_raw), s.prescan_keep_raw


def test_going_back_a_frame_sends_slide_prev():
    """`05 01 00 01`, the mirror of an advance -- what the vendor sends to
    rewind a finished roll, one frame per step."""
    t = FakeTransport(positions=[3, 3, 2])
    s = DirectScanner(transport=t)
    assert s.retreat(poll=0.01) == 2
    assert t.payloads(SCSI_SLIDE) == [bytes([SLIDE_PREV, 0x01, 0x00, 0x01])]


def test_going_forward_a_frame_still_sends_slide_next():
    t = FakeTransport(positions=[3, 3, 4])
    s = DirectScanner(transport=t)
    assert s.advance(poll=0.01) == 4
    assert t.payloads(SCSI_SLIDE) == [bytes([SLIDE_NEXT, 0x01, 0x00, 0x01])]


def test_a_retreat_that_does_not_move_says_so_without_calling_it_the_end():
    """An advance that fails means the film ran out. A retreat that fails
    usually means it is already at the first frame, which is not the same."""
    t = FakeTransport(positions=[0])
    s = DirectScanner(transport=t, verbose=False)
    assert s.retreat(timeout=0.05, poll=0.01) is None


def test_a_sub_frame_move_never_reaches_the_frame_counter():
    """`SLIDE` action 0x00/0x01 moves the film without the counter seeing it,
    which is why only a prescan can confirm a nudge landed."""
    t = FakeTransport(positions=[2])
    s = DirectScanner(transport=t, verbose=False)
    out = s.nudge_units(4.73)
    sent = t.payloads(SCSI_SLIDE)
    assert len(sent) == 1
    assert sent[0][0] == 0x00, "forward is action 0x00"
    assert out["asked_units"] > 0
    back = DirectScanner(transport=FakeTransport(positions=[2]), verbose=False)
    assert back.nudge_units(-4.73)["asked_units"] < 0


def test_the_smallest_nudge_is_the_smallest_the_hardware_can_do():
    """param 1 is 2.84 units. Asking for less does not get you less."""
    s = DirectScanner(transport=FakeTransport(), verbose=False)
    assert s.param_for_units(0.1) == 1
    assert s.param_for_units(2.55) == 1
    assert s.param_for_units(936.6) == DirectScanner.MAX_CORRECTION_PARAM


def test_a_nudge_that_rounds_down_is_not_called_clamped(monkeypatch):
    """Only the cap clamps. A 5.2-unit error is param 3, 4.84 units, by
    rounding to the nearest step; it was logged as "the largest single
    command is 4.8 units" and recorded clamped, 84 params below the cap."""
    from conftest import scanner_at_commands

    scanner, _device = scanner_at_commands(monkeypatch)
    lines = []
    monkeypatch.setattr(scanner, "_log", lines.append)
    snapped = scanner.nudge_units(-5.2)
    assert snapped["param"] == 3
    assert not snapped["clamped"] and snapped["short_units"] == 0.0
    assert not any("largest single command" in line for line in lines)
    capped = scanner.nudge_units(150.0)
    assert capped["param"] == DirectScanner.MAX_CORRECTION_PARAM
    assert capped["clamped"] and capped["short_units"] > 0
    assert any("largest single command" in line for line in lines)


# -- the transport's own unit ----------------------------------------------


def test_the_four_step_rungs_are_what_the_menu_claims():
    """Each rung the window offers is one command, and travels what it says.

    The labels are a promise to the operator. `param 0` was measured inert on
    2026-09-22, so `param 1` is the finest move there is, and the ramp a
    command pays first is why it travels 2.84 rather than 1.
    """
    assert protocol.units_for_param(1) == pytest.approx(2.84, abs=0.01)
    assert protocol.units_for_param(3) == pytest.approx(4.84, abs=0.01)
    assert protocol.units_for_param(8) == pytest.approx(9.84, abs=0.01)
    assert protocol.units_for_param(20) == pytest.approx(21.84, abs=0.01)


def test_the_aperture_is_the_published_number_of_units():
    """345.2, as CLAUDE.md states it.

    The aperture on the hold's scale, `APERTURE_UNITS`. The detector's
    column model puts it at 344.5 (428 columns at `COLUMNS_PER_UNIT`); the
    two scales differ by 0.2%, as CLAUDE.md says, and this is what catches a
    swap between them.
    """
    assert framing.APERTURE_UNITS == pytest.approx(345.2, abs=0.1)
    assert 428 / framing.COLUMNS_PER_UNIT == pytest.approx(344.5, abs=0.1)


@pytest.mark.parametrize("param", [1, 2, 3, 5, 8])
def test_what_is_displayed_is_what_the_mover_delivers(param):
    """The caption and the transport cannot disagree.

    What `nudge_units` reports it sent is `units_for_param` of the param it
    sent, and that distance rounds back to the same param, so a number shown
    to the operator is the number the film travels. That identity is the
    whole reason the unit lives in one place.
    """
    assert DirectScanner.param_for_units(
        protocol.units_for_param(param)) == param
    assert protocol.say_step(protocol.units_for_param(param)).startswith(
        f"param {param}, ")


def test_a_distance_shown_to_a_person_is_never_in_millimetres():
    """Stefan's standing instruction, as a test rather than a convention."""
    assert "mm" not in protocol.say(4.57)
    assert "mm" not in protocol.say_step(9.57)
    assert protocol.say(4.57) == "+4.6 units"
    assert protocol.say(-4.57) == "-4.6 units"
    assert protocol.say(-4.57, signed=False) == "4.6 units"


def test_the_formatters_that_took_millimetres_are_gone():
    """Stored units, read both (Stefan, 2026-10-13). They took millimetres
    under names that do not say so; one left behind printed a number 9.46
    times too large. Gone, a call left over fails where it stands -- and
    the conversion that stays is named for the one job it has, reading an
    old record."""
    for gone in ("units", "say_units", "say_command"):
        assert not hasattr(protocol, gone), gone
    assert protocol.to_units(0.1057) == pytest.approx(1.0)
    hold_check = load_tool("hold_check")
    assert not hasattr(hold_check, "_units_of"), "it meant millimetres"


def test_a_command_names_the_param_that_goes_on_the_wire():
    """A log line has to say what was sent, not only how far it went."""
    assert protocol.say_step(protocol.units_for_param(8)) == (
        "param 8, +9.8 units")
    assert protocol.say_step(4.73, param=3) == "param 3, +4.8 units"


# -- metering looks inside the film ----------------------------------------


def bordered(width=200, height=120, film=40, clear=200, margin=12):
    """A picture with clear aperture around it, as a short strip looks."""
    img = np.full((height, width, 3), clear, np.uint16)
    img[margin:height - margin, margin:width - margin] = film
    # A highlight in the picture, well below the clear level.
    img[height // 2, width // 2] = film * 2
    return img


def test_metering_ignores_the_clear_aperture():
    """The aperture is far brighter than any part of the picture, so metering
    the whole window lets however much of it is in view set the exposure."""
    img = bordered()
    whole = np.percentile(img[..., 1], 99.5)
    inside = np.percentile(metering_region(img)[..., 1], 99.5)
    assert whole >= 200, "the fixture should have clear aperture in the frame"
    assert inside < 100, (
        f"metering still sees the aperture: {inside} -- it should see film"
    )


def test_metering_keeps_the_whole_frame_when_film_fills_it():
    """The normal case for a registered frame. No aperture, so nothing to cut
    but the inset."""
    img = np.full((120, 200, 3), 40, np.uint16)
    region = metering_region(img)
    assert region.shape[2] == 3
    # An inset, not a rejection: most of the frame survives.
    assert region.shape[0] * region.shape[1] > 0.7 * 120 * 200


def test_a_degenerate_frame_falls_back_to_the_whole_image():
    """Failing back to today's behaviour is the right failure: it is the thing
    this improves on, not something worse."""
    for img in (np.zeros((0, 0, 3), np.uint16),
                np.full((2, 2, 3), 40, np.uint16)):
        region = metering_region(img)
        assert region.shape == img.shape


def test_the_region_is_a_view_and_does_not_copy():
    img = bordered()
    region = metering_region(img)
    assert region.base is img or region.base is not None


# --- holding a frame to the position an operator approved -------------------
#
# The reference is not a measurement -- it is the picture he looked at in the
# contact sheet and accepted. These pin the two things that would silently
# ruin that: an inverted sign, and a loop that trusts a match it should not.


def _lit(width=428, height=287, seed=0):
    """A prescan-shaped picture with enough structure to correlate on."""
    rng = np.random.default_rng(seed)
    base = np.linspace(20, 90, width)[None, :, None] * np.ones((height, 1, 3))
    base = base + 30 * np.sin(np.linspace(0, 9, width))[None, :, None]
    return np.clip(base + rng.normal(0, 5, (height, width, 3)),
                   0, 255).astype(np.uint8)


def test_content_that_moved_right_measures_positive():
    """THE sign contract. `register` returns dx defined so a[i,j] matches
    b[i, j-dx], so content moved right by s gives dx = -s -- the displacement
    is -dx. Inverting this would drive every frame twice as far wrong."""
    from rps7200.framing import APERTURE_UNITS, measure_shift

    image = _lit()
    moved = np.roll(image, 8, axis=1)            # content 8 px to the right
    shift, detail = measure_shift(image, moved)

    assert shift is not None
    assert shift > 0, "content moved right must measure positive"
    assert detail["px"] == 8
    assert shift == pytest.approx(8 * APERTURE_UNITS / 428, abs=1e-6)


@pytest.mark.parametrize("shift", [-60, -24, -8, -3, 0, 3, 8, 24, 60])
def test_a_known_shift_is_recovered_exactly(shift):
    from rps7200.framing import measure_shift

    image = _lit()
    measured, detail = measure_shift(image, np.roll(image, shift, axis=1))
    assert measured is not None
    assert detail["px"] == shift


def test_a_match_it_does_not_believe_is_refused():
    """Two different photographs correlate at 4-29 against a true match's
    61-96. Moving the film on a measurement like that is exactly what the
    `None` return exists to prevent."""
    from rps7200.framing import measure_shift

    shift, detail = measure_shift(_lit(seed=1), _lit(seed=99))
    assert shift is None
    assert "correlation" in detail["reason"]


def test_a_match_off_the_film_axis_is_refused():
    """The transport moves in x. A match claiming the picture also moved down
    has found something that is not this frame."""
    from rps7200.framing import MAX_DY_PX, measure_shift

    image = _lit()
    shift, detail = measure_shift(
        image, np.roll(image, MAX_DY_PX + 6, axis=0))
    assert shift is None
    assert detail["dy"] is not None


def test_the_search_reaches_as_far_as_the_transport_can_travel():
    """`register`'s own default of 64 px is 51.6 units at 300 dpi, less than
    the 88.8 the transport can move -- so a frame at the far end would be
    measured as something nearer."""
    from rps7200.framing import measure_shift

    image = _lit()
    far = np.roll(image, 80, axis=1)             # past the 64 px default
    shift, detail = measure_shift(image, far)
    assert shift is not None and detail["px"] == 80


def test_the_floor_hoards_its_margin_on_the_side_that_matters():
    """Measured over every stored hold (`tools/registration_margin.py
    --holds`, 9306 pairs) as the gate scores now -- on the part both pictures
    show, smoothed: the realistic nulls on the film axis that the agreement
    test lets through reach 38.5 at worst, and the 487 true looks start at
    63.5. The floor is deliberately *not* centred between them -- a false
    positive moves the film to the wrong place, while a refusal leaves it
    alone and flags the frame, so the clearance belongs on the false-positive
    side. Pinned because centring it is the obvious-looking change and it is
    the wrong one."""
    from rps7200.framing import CONFIDENCE_FLOOR

    worst_null, weakest_true = 38.5, 63.5
    assert CONFIDENCE_FLOOR > worst_null
    assert CONFIDENCE_FLOOR - worst_null > weakest_true - CONFIDENCE_FLOOR


def test_the_search_window_does_not_vary_with_the_frame():
    """`confidence` is the peak's z-score over the *searched* surface, so it
    is a property of the match and of the window together -- the same pair
    scores 23.8 at a 16 px reach and 129.7 at 200 px. A reach that varied per
    frame would make CONFIDENCE_FLOOR mean something different every time, and
    on the scanner that came within 1.5 points of refusing a good frame."""
    from rps7200.framing import measure_shift

    source = inspect.getsource(measure_shift)
    assert "SEARCH_UNITS" in source
    assert "budget" not in source


def test_a_reference_from_another_resolution_still_lands_geometrically():
    """Resampling recovers the shift, but costs about half the confidence --
    93.5 against 47.4 on real passes -- which can drop a good match below the
    floor. So the geometry is what is pinned here, and the window pins a
    commissioned scan to the survey's own prescan resolution rather than
    relying on this path."""
    from rps7200.framing import APERTURE_UNITS, SEARCH_UNITS, _resample_to
    from rps7200.uniformity import register

    image = _lit()
    coarse = image[::2, ::2]                     # a 600 -> 300 dpi survey
    grown = _resample_to(coarse, image.shape[:2])
    assert grown.shape[:2] == image.shape[:2]

    reach = int(SEARCH_UNITS / (APERTURE_UNITS / image.shape[1]))
    _, dx, _ = register(grown, np.roll(image, 5, axis=1), max_shift=reach)
    assert -dx == 5, "the shift survives resampling even where the peak softens"


def test_the_tolerance_is_the_smallest_move_the_hardware_can_make():
    """Not a smaller number. The loop can then never ask for a correction it
    cannot deliver, so it cannot chatter between two positions either side of
    the target -- a limit cycle is impossible by construction rather than by
    tuning."""
    from rps7200.framing import HOLD_TOLERANCE_UNITS

    assert HOLD_TOLERANCE_UNITS == pytest.approx(
        protocol.units_for_param(1), abs=1e-12), (
        "built from the same law, so equal, not merely close")


def test_the_detector_and_the_mover_pay_one_ramp():
    """`framing.COMMAND_COST` and `protocol.COMMAND_UNITS` were each typed as
    1.84 with nothing holding them together: a re-measured ramp would have
    moved the mover and left the detector's smallest move behind."""
    assert framing.COMMAND_COST is protocol.COMMAND_UNITS
    assert framing.SMALLEST_MOVE == pytest.approx(
        protocol.units_for_param(1), abs=1e-12)


def test_the_decision_table():
    from rps7200.framing import (
        HOLD_TOLERANCE_UNITS,
        MAX_HOLD_MOVES,
        hold_plan,
    )

    # nothing to go on, first look or after a move
    assert hold_plan(target_units=4.73, looks=[None]) == (None, "unverified")
    assert hold_plan(target_units=4.73, looks=[0.0, None],
                     moves=[4.84]) == (None, "unverified")
    # close enough
    assert hold_plan(target_units=4.73,
                     looks=[4.73 - HOLD_TOLERANCE_UNITS / 2])[1] == "held"
    # a real gap, and the move that closes it
    want, outcome = hold_plan(target_units=4.73, looks=[0.0])
    assert outcome == "move" and want == pytest.approx(4.73)
    # the operator's number is never overwritten -- only a residual against it
    assert hold_plan(target_units=-7.57, looks=[0.0])[0] == pytest.approx(-7.57)
    # the cap on moves
    looks = [0.0, 1.0, 2.0, 3.0]
    moves = [4.84] * MAX_HOLD_MOVES
    assert hold_plan(target_units=9.0, looks=looks, moves=moves)[1] == "not_converged"


def test_an_arrival_beyond_the_old_budget_is_moved():
    """The case that put frames 29 units off their sheet position: the walk's
    own aim carried the film +29 units, the frame's target was 0, and the old
    budget -- |target| + 18.9 units -- refused the move outright."""
    from rps7200.framing import hold_plan

    want, outcome = hold_plan(target_units=0.0, looks=[29.0])
    assert outcome == "move"
    assert want == pytest.approx(-29.0)
    # ... and on a target of its own, with no limit but the residual
    want, outcome = hold_plan(target_units=30.8, looks=[-45.0])
    assert outcome == "move" and want == pytest.approx(75.8)


def test_one_reversal_is_allowed_and_a_second_is_refused():
    """Backlash costs a move, not a position: the loop looks after every one.
    A second reversal in one frame is chatter, and refused."""
    from rps7200.framing import hold_plan

    # overshot forward: come back once
    want, outcome = hold_plan(target_units=5.0, looks=[0.0, 9.0], moves=[5.84])
    assert outcome == "move" and want == pytest.approx(-4.0)
    # came back too little: going forward now would be the second reversal
    looks = [0.0, 9.0, 1.0]
    moves = [5.84, -4.84]
    assert hold_plan(target_units=5.0, looks=looks, moves=moves)[1] == "would_reverse"


def test_moves_the_film_did_not_follow_are_named():
    """Two moves one way that asked for more than any backlash swallows, and
    the film moved less than half a step: the transport is not following.
    One move is never enough to say so -- a silent non-move is about one
    command in 28 -- and neither is a run too short to beat the backlash."""
    from rps7200.framing import hold_plan

    # one move that did nothing: try again
    assert hold_plan(target_units=9.0, looks=[0.0, 0.0], moves=[9.84])[1] == "move"
    # two that asked for 19.7 units and moved 0.4: stop and say why
    looks = [0.0, 0.0, 0.4]
    assert hold_plan(target_units=9.0, looks=looks, moves=[9.84] * 2)[1] == "no_effect"
    # two small ones, 7.7 units in all, within what backlash can swallow
    looks = [0.0, 0.0, 0.0]
    assert hold_plan(target_units=4.5, looks=looks, moves=[3.84] * 2)[1] == "move"


def test_a_move_that_lands_further_away_stops_the_frame():
    """A look a step and more further from the target than the one before,
    after a move toward it, is the film doing something nobody asked for --
    the loop stops believing its own moves rather than chase it."""
    from rps7200.framing import hold_plan

    looks = [0.0, -9.0]
    assert hold_plan(target_units=5.0, looks=looks, moves=[5.84])[1] == "diverging"
    # a step's worth of scatter the wrong way is noise, not divergence
    looks = [0.0, -2.0]
    assert hold_plan(target_units=5.0, looks=looks, moves=[5.84])[1] == "move"


def test_the_margins_follow_the_transport_law():
    """`DIVERGE_MARGIN_UNITS` is the smallest move, built from the same law,
    and the no-effect run must outlast the most backlash ever measured."""
    assert framing.DIVERGE_MARGIN_UNITS == pytest.approx(framing.SMALLEST_MOVE)
    assert framing.NO_EFFECT_UNITS > 9.0 + 1.0       # protocol.md section 11
    assert not hasattr(framing, "HOLD_HEADROOM_UNITS"), (
        "the per-frame budget is gone; a residual is never refused for size")


# --- the loop, driven end to end with no scanner -----------------------------


def _approved(number, offset_units, reference):
    from rps7200.session import Approved
    return Approved(number=number, offset_units=offset_units,
                    reference=reference)


def _roll_once(scanner, approved, **kw):
    """One frame, held to an approved position. Returns its RollFrame."""
    return list(scanner.scan_roll(
        frames=1, resolution=300, infrared=False, meter=METER_NONE,
        approved=approved, **kw))[0]


def test_a_frame_already_where_he_left_it_is_not_moved():
    reference = _lit()
    scanner = FakeRoll([reference])
    scanner.prescans = [reference.copy()]

    frame = _roll_once(scanner, {0: _approved(1, 0.0, reference)})

    assert frame.registration["approved"]["outcome"] == "held"
    assert frame.registration["approved"]["moves"] == 0
    assert scanner.slid == [], "nothing should have moved"
    assert frame.image is not None, "and the frame is still scanned"


def test_an_offset_is_applied_and_confirmed_by_looking_again():
    """The loop IS how the offset gets applied -- there is no separate
    open-loop step. The first residual is his number, and the re-prescan is
    what tells a move that landed from one backlash swallowed."""
    reference = _lit()
    scanner = FakeRoll([reference])
    # as surveyed, then 6 px further along: 0.512 mm, which is the 0.5 asked
    # for to within less than one hardware step
    scanner.prescans = [reference.copy(), np.roll(reference, 6, axis=1)]

    frame = _roll_once(scanner, {0: _approved(1, 4.73, reference)})
    held = frame.registration["approved"]

    assert held["outcome"] == "held"
    assert held["moves"] == 1
    assert len(scanner.slid) == 1
    assert scanner.slid[0][0] == 0x00, "forward"
    assert frame.image is not None


def test_a_hold_records_the_slide_bytes_it_sent_in_units():
    """Which SLIDE placed a frame was a log line: `history` held only what
    was measured. Each move is in the frame's marks now -- the param that
    went on the wire, and what it travels in units of that param."""
    reference = _lit()
    scanner = FakeRoll([reference])
    scanner.prescans = [reference.copy(), np.roll(reference, 6, axis=1)]

    frame = _roll_once(scanner, {0: _approved(1, 4.73, reference)})
    sent = frame.registration["approved"]["moves_sent"]

    assert [(m["action"], m["param"]) for m in sent] == \
        [(a, p) for a, p, _ in scanner.slid]
    assert sent[0]["asked_units"] == pytest.approx(
        protocol.units_for_param(sent[0]["param"]), abs=0.01)
    assert not any(k.endswith("_mm") for k in sent[0]), sent[0]


def test_a_hold_names_the_reference_it_measured_against():
    """Every confidence in `history` is against the approved reference -- a
    walk's prescan, filed as its own entry -- and the hold record did not
    say which, so none of them could be recomputed (RDM-01)."""
    reference = _lit()
    scanner = FakeRoll([reference])
    scanner.prescans = [reference.copy(), np.roll(reference, 6, axis=1)]
    held = replace(_approved(1, 4.73, reference),
                   reference_entry="library/20260927T101500Z_walk_f01_300dpi")
    frame = _roll_once(scanner, {0: held})
    record = frame.registration["approved"]
    assert record["reference_entry"] == held.reference_entry
    assert record["reference_shape"] == list(reference.shape)


def test_a_hold_that_raises_keeps_the_moves_it_had_sent():
    """The film had moved and the verification pass failed: the frame was
    yielded failed with marks that said nothing of the move."""
    reference = _lit()

    class Fails(FakeRoll):
        looks = 0

        def prescan(self, *a, **kw):
            self.looks += 1
            if self.looks == 2:
                raise TimeoutError("the verification pass stalled")
            return super().prescan(*a, **kw)

    scanner = Fails([reference])
    frame = _roll_once(scanner, {0: _approved(1, 4.73, reference)})

    assert frame.error and "stalled" in frame.error
    held = frame.registration["approved"]
    assert held["moves"] == 1
    assert [m["param"] for m in held["moves_sent"]] == \
        [p for _, p, _ in scanner.slid]


def test_an_aim_that_raises_keeps_its_decision_and_its_moves():
    from rps7200.framing import StripWalk

    class Aimed(StripWalk):
        def judge(self, number, image):
            return 4.73, {"agreed": ["left", "right"]}

    class Fails(FakeRoll):
        def prescan(self, *a, **kw):
            raise TimeoutError("the verification pass stalled")

    reference = _lit()
    scanner = Fails([reference])
    with pytest.raises(TimeoutError) as raised:
        scanner._aim_frame(0, reference, 300, Aimed())
    aim = raised.value.aim
    assert aim["decision_units"] == 4.73 and aim["moved"]
    assert [m["param"] for m in aim["moves_sent"]] == \
        [p for _, p, _ in scanner.slid]


class _AimedAt(framing.StripWalk):
    """A walk whose reading puts frame 0 4.73 units off, by an edge."""

    def judge(self, number, image):
        self.placed[number] = 4.73
        return 4.73, {"agreed": ["left", "right"]}


def test_an_aim_that_raises_counts_its_travel_against_the_walk():
    """SR-A1: the moves an aim had sent before it raised were counted
    nowhere -- only a finished aim was recorded -- so `affordable` let the
    next frame's aim spend the strip's budget again, and the frame's
    arrival stayed in the history the prior builds on although the film had
    moved by an amount nothing verified."""
    class Fails(FakeRoll):
        def prescan(self, *a, **kw):
            raise TimeoutError("the verification pass stalled")

    reference = _lit()
    scanner = Fails([reference])
    walk = _AimedAt()
    walk.misses = 1
    with pytest.raises(TimeoutError):
        scanner._aim_frame(0, reference, 300, walk)
    (_action, param, _), = scanner.slid
    assert walk.net_units == pytest.approx(
        protocol.units_for_param(param), abs=1e-3)
    assert 0 not in walk.placed, "an unverified arrival was kept"
    assert walk.misses == 1, "a failure is not a miss"


def test_an_aim_that_raises_before_any_move_leaves_the_walk_alone(
        monkeypatch):
    """Nothing was sent and nothing was on its way, so the film is where it
    arrived: its arrival stays in the history the prior builds on, and no
    travel is counted. Recorded as an unverified move, the frame's arrival
    was dropped for a film that never moved."""
    from rps7200 import direct

    def refuses(*a, **kw):
        raise TimeoutError("refused before the first move")

    monkeypatch.setattr(direct, "hold_plan", refuses)
    reference = _lit()
    scanner = FakeRoll([reference])
    walk = _AimedAt()
    walk.misses = 1
    with pytest.raises(TimeoutError) as raised:
        scanner._aim_frame(0, reference, 300, walk)
    assert scanner.slid == []
    assert not raised.value.aim["moved"]
    assert "move_in_flight" not in raised.value.aim
    assert walk.net_units == 0
    assert walk.placed == {0: 4.73}, "an arrival nothing moved was dropped"
    assert walk.misses == 1


def test_a_slide_that_raises_is_named_and_counted():
    """The likeliest place a hold or an aim fails is the SLIDE itself, the
    command gone out -- and that move was in neither `moves` nor
    `spent_units`, which grow once `nudge_units` has returned. It is named in
    the failed frame's
    marks as it was sent, in units, and an aim counts its travel against
    the walk."""
    class Stalls(FakeRoll):
        def slide(self, action=SLIDE_INIT, param=0x16, value=0):
            super().slide(action, param, value)
            raise TimeoutError("the SLIDE's answer never came")

    reference = _lit()
    scanner = Stalls([reference])
    walk = _AimedAt()
    walk.misses = 1
    with pytest.raises(TimeoutError) as raised:
        scanner._aim_frame(0, reference, 300, walk)
    (action, param, _), = scanner.slid
    flying = raised.value.aim["move_in_flight"]
    assert (flying["action"], flying["param"]) == (action, param)
    assert not any(key.endswith("_mm") for key in flying), flying
    assert raised.value.aim["moves"] == 0
    assert walk.net_units == pytest.approx(
        protocol.units_for_param(param), abs=1e-3)
    assert 0 not in walk.placed, "an unverified arrival was kept"
    assert walk.misses == 1, "a failure is not a miss"
    assert scanner._move_in_flight is None, "left for the next hold to find"

    # And a hold on a roll: the failed frame's marks name it.
    scanner = Stalls([reference])
    frame = _roll_once(scanner, {0: _approved(1, 4.73, reference)})
    assert frame.error and "never came" in frame.error
    held = frame.registration["approved"]
    (action, param, _), = scanner.slid
    assert (held["move_in_flight"]["action"],
            held["move_in_flight"]["param"]) == (action, param)
    assert held["moves"] == 0 and held["moves_sent"] == []


def test_a_move_between_passes_is_in_the_next_passs_record(monkeypatch):
    """The window's Move button nudges and files nothing; the pass after it
    is where the film's new place is seen, so that pass says how it got
    there -- once, and not again on the pass after."""
    from conftest import scanner_at_commands

    scanner, _ = scanner_at_commands(monkeypatch)
    scanner.calibrate_shading()
    answer = scanner.nudge_units(4.73)
    _, meta = scanner.scan(resolution=300, infrared=False)
    assert meta["moves_before"] == [DirectScanner.move_record(answer)]
    _, meta = scanner.scan(resolution=300, infrared=False)
    assert meta["moves_before"] is None


def test_a_move_on_one_frame_is_not_filed_as_how_the_next_got_there(
        monkeypatch):
    """Move on frame 3, then Next, then a pass: the nudge placed frame 3, not
    frame 4, and frame 4's entry had said it was how frame 4 got there. The
    same after a hold whose verification pass raised -- its moves are in the
    failed frame's marks, and the next frame's prescan carried them again.
    Back as well as forward: both are whole-frame moves."""
    from conftest import scanner_at_commands

    scanner, device = scanner_at_commands(monkeypatch)
    scanner.calibrate_shading()
    for move in (scanner.advance, scanner.retreat):
        scanner.nudge_units(4.73)
        at = device.position
        assert move() is not None and device.position != at
        _, meta = scanner.scan(resolution=300, infrared=False)
        assert meta["moves_before"] is None, move.__name__
    # A move after the whole-frame one is still the pass's own.
    scanner.advance()
    answer = scanner.nudge_units(-4.73)
    _, meta = scanner.scan(resolution=300, infrared=False)
    assert meta["moves_before"] == [DirectScanner.move_record(answer)]


def test_the_passes_a_hold_and_an_aim_take_say_the_rolls_film():
    """The first prescan had been given the roll's film; the ones a hold or an
    aim took after moving the film fell back to the default. Those replace the
    frame's prescan, and a walk files their meta as its entry, so every frame
    moved on a black and white strip was recorded as a colour negative."""
    from rps7200.framing import StripWalk

    films = []

    class Recording(FakeRoll):
        def prescan(self, *a, film="negative", **kw):
            films.append(film)
            self.last_scan_meta = {"resolution_dpi": 300, "film": film}
            return super().prescan(*a, film=film, **kw)

    reference = _lit()
    scanner = Recording([reference])
    scanner.prescans = [reference.copy(), np.roll(reference, 6, axis=1)]
    frame = _roll_once(scanner, {0: _approved(1, 4.73, reference)}, film="bw")
    assert frame.registration["approved"]["moves"] == 1
    assert films == ["bw", "bw"], films
    assert frame.prescan_meta["film"] == "bw"

    class Aimed(StripWalk):
        def judge(self, number, image):
            return 4.73, {"agreed": ["left", "right"]}

    films.clear()
    scanner = Recording([reference])
    scanner.prescans = [np.roll(reference, 6, axis=1)]
    scanner._aim_frame(0, reference, 300, Aimed(), film="bw")
    assert films == ["bw"], films


def test_an_aim_says_what_decided_it_in_the_readers_own_terms():
    """The edge reader's note says `source`; the aim's log read the legacy
    ensemble's `agreed` and `chose`, and printed 'by ;' and 'from ?'."""
    from rps7200.framing import StripWalk

    class Read(StripWalk):
        def judge(self, number, image):
            return 4.73, {"source": "measured", "reason": "edges at 3 and 425",
                         "members": []}

    reference = _lit()
    lines = []
    scanner = FakeRoll([reference])
    scanner.log_hook = lines.append
    scanner._aim_frame(0, reference, 300, Read(), dry_run=True)
    said = [line for line in lines if line.startswith("frame 1:")]
    assert said and "by measured" in said[0], said


def test_a_frame_that_will_not_move_is_scanned_anyway_and_flagged():
    reference = _lit()
    scanner = FakeRoll([reference])
    scanner.prescans = [reference.copy() for _ in range(6)]   # never budges

    frame = _roll_once(scanner, {0: _approved(1, 8.51, reference)})
    held = frame.registration["approved"]

    # 8.5 units asked twice, nothing moved: named as soon as it is certain
    assert held["outcome"] == "no_effect"
    assert held["moves"] == 2
    assert frame.image is not None, "the picture is still taken"
    assert held["residual_units"] == pytest.approx(8.51, abs=0.5)


def test_overshoot_comes_back_once_and_lands():
    """It used to be reported and left: reversing was refused on the reasoning
    that backlash releases distance later. The loop looks after every move, so
    backlash costs a move, not a position -- and the overshoot no longer
    stands."""
    reference = _lit()
    scanner = FakeRoll([reference])
    # asked for +4.7 units, went to +9.7 -- past the target -- then came back
    scanner.prescans = [reference.copy(), np.roll(reference, 12, axis=1),
                        np.roll(reference, 6, axis=1)]

    frame = _roll_once(scanner, {0: _approved(1, 4.73, reference)})
    held = frame.registration["approved"]

    assert held["outcome"] == "held"
    assert held["moves"] == 2
    assert held["reversed"] is True
    assert [action for action, _, _ in scanner.slid] == [0x00, 0x01]
    assert frame.image is not None


def test_a_second_overshoot_is_left_and_reported():
    """Two reversals in one frame is the loop chasing itself."""
    reference = _lit()
    scanner = FakeRoll([reference])
    # past the target, then back but not far enough: forward again would be
    # the frame's second reversal
    scanner.prescans = [reference.copy(), np.roll(reference, 12, axis=1),
                        np.roll(reference, 1, axis=1)]

    frame = _roll_once(scanner, {0: _approved(1, 4.73, reference)})
    held = frame.registration["approved"]

    assert held["outcome"] == "would_reverse"
    assert held["moves"] == 2
    assert frame.image is not None


def test_an_overshoot_three_times_the_move_is_not_chased():
    """Asked for +4.7 units, the film went +13.7: further from the target than
    it started. No move in one frame has ever over-delivered like that, so the
    loop stops believing its own moves rather than reverse onto it."""
    reference = _lit()
    scanner = FakeRoll([reference])
    scanner.prescans = [reference.copy(), np.roll(reference, 17, axis=1)]

    frame = _roll_once(scanner, {0: _approved(1, 4.73, reference)})
    held = frame.registration["approved"]

    assert held["outcome"] == "diverging"
    assert held["moves"] == 1
    assert frame.image is not None


def test_a_frame_that_arrived_far_off_is_brought_back():
    """2026-10-05-195753: the walk's aim carried frames +29 units, their
    targets were 0, and every one was scanned where it arrived -- `budget`,
    no move. The hold moves on what it measures, whatever carried it there."""
    reference = _lit()
    scanner = FakeRoll([reference])
    scanner.prescans = [np.roll(reference, 36, axis=1),     # +29 units
                        np.roll(reference, 1, axis=1)]

    frame = _roll_once(scanner, {0: _approved(1, 0.0, reference)})
    held = frame.registration["approved"]

    assert held["outcome"] == "held"
    assert held["moves"] == 1
    assert scanner.slid[0][0] == 0x01, "back"
    assert held["arrived_units"] == pytest.approx(
        36 * framing.APERTURE_UNITS / 428, abs=0.01)


def test_a_match_it_cannot_believe_moves_nothing():
    reference = _lit(seed=1)
    scanner = FakeRoll([reference])
    scanner.prescans = [_lit(seed=77)]           # a different photograph

    frame = _roll_once(scanner, {0: _approved(1, 4.73, reference)})

    assert frame.registration["approved"]["outcome"] == "unverified"
    assert scanner.slid == [], "never move on a measurement not believed"
    assert frame.image is not None


def test_film_moving_the_wrong_way_stops_the_whole_roll_holding():
    """If the sense is inverted, every frame after this would be driven wrong.
    This is a measurement of direction, not a second opinion about his
    number."""
    reference = _lit()
    scanner = FakeRoll([reference, reference.copy(), None])
    scanner.prescans = [
        reference.copy(),                  # frame 0 as surveyed
        np.roll(reference, -14, axis=1),   # asked +, went -
        reference.copy(),                  # frame 1's own prescan
    ]
    frames = list(scanner.scan_roll(
        frames=2, resolution=300, infrared=False, meter=METER_NONE,
        approved={0: _approved(1, 4.73, reference),
                  1: _approved(2, 4.73, reference)}))

    assert frames[0].registration["approved"]["outcome"] == "wrong_way"
    assert frames[1].registration["approved"]["outcome"] == "off", (
        "holding is off for the rest of the roll, not just that frame")
    assert all(f.image is not None for f in frames)


def test_frames_that_cannot_be_measured_never_switch_holding_off():
    """Three misses used to switch holding off whatever they were, so a few
    frames too plain to measure -- or arrived too far off for the old budget
    -- left the rest of the roll unplaced. A frame that cannot be measured is
    that frame's miss: it is scanned, recorded and marked, and the next frame
    is still held."""
    pictures = [_lit(seed=s) for s in (1, 2, 3, 4)]
    strangers = [_lit(seed=s) for s in (71, 72, 73, 74)]
    scanner = FakeRoll(pictures + [None])

    frames = list(scanner.scan_roll(
        frames=4, resolution=300, infrared=False, meter=METER_NONE,
        approved={i: _approved(i + 1, 4.73, strangers[i]) for i in range(4)}))

    assert [f.registration["approved"]["outcome"] for f in frames] == \
        ["unverified"] * 4
    assert scanner.slid == []


def test_holding_goes_off_after_three_frames_the_film_did_not_follow():
    """The one miss that is the roll's, not the frame's: moves sent, and the
    film did not move. Three frames of it in a row is the setup."""
    reference = _lit()
    scanner = FakeRoll([reference] * 4 + [None])     # the picture never moves

    frames = list(scanner.scan_roll(
        frames=4, resolution=300, infrared=False, meter=METER_NONE,
        approved={i: _approved(i + 1, 8.51, reference) for i in range(4)}))

    outcomes = [f.registration["approved"]["outcome"] for f in frames]
    assert outcomes == ["no_effect"] * 3 + ["off"]
    assert all(f.image is not None for f in frames)


def test_a_frame_that_needed_no_move_neither_proves_nor_clears_the_transport():
    """Only a frame that moved says anything about the transport. One already
    in place between two that did not follow neither resets the count nor
    adds to it."""
    reference = _lit()
    scanner = FakeRoll([reference] * 5 + [None])
    targets = [8.51, 8.51, 0.0, 8.51, 8.51]

    frames = list(scanner.scan_roll(
        frames=5, resolution=300, infrared=False, meter=METER_NONE,
        approved={i: _approved(i + 1, t, reference)
                  for i, t in enumerate(targets)}))

    outcomes = [f.registration["approved"]["outcome"] for f in frames]
    assert outcomes == ["no_effect", "no_effect", "held", "no_effect", "off"]


def test_a_stop_during_a_hold_lets_it_finish_and_scans_the_frame():
    """The button says "stop after this frame". A hold cut off part way
    scanned the frame wherever the film had got to (2026-10-04-020611 frame
    2, 4 units out); now it finishes placing, the frame is scanned where it
    was set, and the roll stops there."""
    reference = _lit()
    scanner = FakeRoll([reference, reference.copy(), None])
    # The first move is swallowed (backlash), so the hold needs a second one
    # after the Stop -- which is where it used to stop, as `stopped`.
    scanner.prescans = [reference.copy(), reference.copy(),
                        np.roll(reference, 6, axis=1)]

    frames = list(scanner.scan_roll(
        frames=2, resolution=300, infrared=False, meter=METER_NONE,
        approved={0: _approved(1, 4.73, reference),
                  1: _approved(2, 0.0, reference)},
        # pressed as soon as the hold has sent its first move
        should_stop=lambda: bool(scanner.slid)))

    assert len(frames) == 1, "the roll stops after the frame in hand"
    held = frames[0].registration["approved"]
    assert held["outcome"] == "held" and held["moves"] == 2
    assert frames[0].image is not None


def test_an_approved_frame_is_never_touched_by_the_automatic_nudge():
    """His number is authoritative. A gap measurement that has been wrong
    before must not overrule it."""
    reference = _lit()
    scanner = FakeRoll([reference])
    scanner.prescans = [reference.copy()]

    frame = _roll_once(scanner, {0: _approved(1, 0.0, reference)}, correct=True)

    assert "approved" in frame.registration
    assert "correction" not in frame.registration


def test_a_frame_without_an_approval_still_gets_the_old_behaviour():
    """A mixed roll has to be coherent: adjusted frames are held, the rest are
    corrected if the tick is on."""
    reference = _lit()
    scanner = FakeRoll([reference, reference.copy(), None])
    scanner.prescans = [reference.copy(), reference.copy()]

    frames = list(scanner.scan_roll(
        frames=2, resolution=300, infrared=False, meter=METER_NONE,
        correct=True, approved={0: _approved(1, 0.0, reference)}))

    assert "approved" in frames[0].registration
    assert "correction" in frames[1].registration


class RecordingRoll(FakeRoll):
    """Each pass leaves its own record behind, as the real scanner's does:
    raw pixels, meta, bytes and mask, all overwritten by the next pass."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.passes = 0

    def _took(self, image, what):
        self.passes += 1
        self.last_pixels_raw = image
        self.last_scan_meta = {"pass": self.passes, "what": what}
        self.last_raw = f"{what}-{self.passes}".encode()
        self.last_raw_layout = {"pass": self.passes}
        self._ccd_mask = bytes([self.passes])

    def prescan(self, **kw):
        image, params = super().prescan(**kw)
        self._took(image, "prescan")
        return image, params

    def scan(self, **kw):
        image, meta = super().scan(**kw)
        self._took(image, "frame")
        return image, meta


def test_a_frame_carries_its_prescans_own_record():
    """Read off the scanner when the frame is yielded, the record is the frame
    scan's -- its bytes filed beside the prescan's pixels, which is the entry
    that decodes to a different photograph."""
    scanner = RecordingRoll([_lit()])
    frame = list(scanner.scan_roll(frames=1, resolution=300, infrared=False,
                                   meter=METER_NONE))[0]
    assert frame.prescan_capture["raw"] == b"prescan-1"
    assert frame.prescan_capture["ccd_mask"] == bytes([1])
    assert scanner.capture_record()["raw"] == b"frame-2", \
        "the scanner's own record has moved on to the frame, as it does"


def test_a_hold_that_moved_the_film_keeps_the_prescan_it_replaced_raw():
    """The picture the hold was judged from, with its own bytes. The hold
    replaced it outright, and nothing kept it -- not on a walk either."""
    reference = _lit()
    scanner = RecordingRoll([reference])
    arrived = reference.copy()
    scanner.prescans = [arrived, np.roll(reference, 6, axis=1)]

    frame = _roll_once(scanner, {0: _approved(1, 4.73, reference)})

    assert frame.registration["approved"]["moves"] == 1
    assert frame.prescan_before is arrived
    assert frame.raw_prescan_before is arrived
    assert frame.prescan_before_capture["raw"] == b"prescan-1"
    assert frame.prescan_before_meta == {"pass": 1, "what": "prescan"}
    assert frame.prescan_capture["raw"] == b"prescan-2"


def test_a_frame_that_failed_still_carries_its_prescans_record():
    """Its prescan is the only account of it."""
    scanner = RecordingRoll([_lit()], fail_at={0})
    frame = list(scanner.scan_roll(frames=1, resolution=300, infrared=False,
                                   meter=METER_NONE, max_failures=1))[0]
    assert frame.error
    assert frame.prescan_capture["raw"] == b"prescan-1"


def test_every_prescan_through_a_hold_keeps_its_raw_bytes():
    """last_raw is only written when keep_raw is set and is never cleared, so
    a verification prescan without it leaves capture_record holding the
    previous pass's bytes."""
    reference = _lit()
    scanner = FakeRoll([reference])
    scanner.prescans = [reference.copy(), np.roll(reference, 6, axis=1)]

    _roll_once(scanner, {0: _approved(1, 4.73, reference)}, keep_raw=True)

    assert scanner.prescan_keep_raw == [True, True]


def test_a_pass_never_calibrates_inside_itself():
    """A pass with no reference is refused, not calibrated for.

    A calibration started inside a pass is the one path recorded as stalling
    the device -- measured twice, LIBUSB_ERROR_PIPE right after the shading
    descriptor -- and it was reached without anyone choosing it: `--no-shading`
    on a roll, a scan queued behind a failed Calibrate, a metering probe.
    """
    source = inspect.getsource(DirectScanner.scan)
    assert "self.calibrate_shading(" not in source


def test_a_corrected_pass_with_no_reference_is_refused_before_anything_is_sent():
    """Before metering too, whose probes would be spent on a refused pass."""
    from conftest import FakeTransport
    from rps7200.protocol import ShadingUnavailable

    t = FakeTransport()
    s = DirectScanner(transport=t, debug=False)
    with pytest.raises(ShadingUnavailable, match="Calibrate first"):
        s.scan(resolution=1800, auto_exposure=True)
    assert t.sent == [], "commands went out for a pass that was refused"


def test_the_floor_is_only_meaningful_at_the_reach_it_was_measured_at():
    """The numbers are fitted together: first 2026-09-14 at 9.0 mm, then
    re-measured 2026-10-05 at 11.0 over every stored hold, and again
    2026-10-06 as the gate scores now -- smoothed, on the part both pictures
    show, with the agreement test -- 487 true looks, the strongest realistic
    null the agreement test lets through 38.5 on the film axis. Changing the
    reach or the scoring without re-fitting the floor silently changes what
    "believed" means -- which is how a true match came within 1.5 points of
    being refused."""
    from rps7200.framing import (AGREEMENT_BLOCK, AGREEMENT_FLOOR,
                                 CONFIDENCE_FLOOR, MATCH_SMOOTH, SEARCH_UNITS,
                                 reach_px)

    assert SEARCH_UNITS == pytest.approx(11.0 / protocol.MM_PER_UNIT)
    assert CONFIDENCE_FLOOR == pytest.approx(55.0)
    assert MATCH_SMOOTH == pytest.approx(0.5)
    assert (AGREEMENT_FLOOR, AGREEMENT_BLOCK) == (pytest.approx(0.85), 4)
    assert CONFIDENCE_FLOOR - 38.5 > 15, "the clearance stays on the null side"
    # The weakest of the 487 true looks agreed 0.982, the painting 0.39.
    assert 0.39 < AGREEMENT_FLOOR < 0.982 - 0.1
    # Past the largest offset the sheet can set (88.84 units, ~110 columns)
    # and one param-87 command, so every position a hold aims at can be seen.
    largest = protocol.units_for_param(87)
    assert reach_px(428) * framing.APERTURE_UNITS / 428 > largest + 2.8


# --- a dry run with approved positions still moves the film ------------------
#
# The property the whole CLI `--approved` path rests on, and it was unpinned:
# `tests/test_roll.py`'s `_roll_once` never passes `dry_run`, and the demo's
# own `scan_roll` is a reimplementation, so nothing exercised the real branch
# ordering. It is worth a test in both directions -- that it moves, because a
# delivery test would otherwise cost a multi-hour scan instead of minutes; and
# that it scans nothing, because that is what makes it cheap.


def _approved(number, offset_units, reference):
    from rps7200.session import Approved

    return Approved(number=number, offset_units=offset_units,
                    reference=reference)


def test_a_dry_run_holding_an_approved_position_still_moves_the_film():
    """`direct.py`'s approved branch runs ahead of the dry-run check, so a walk
    can deliver and verify a position without scanning anything."""
    picture = framed(gap_left=OUT_BY_A_GAP, seed=1)
    s = FakeRoll([picture])
    frames = list(s.scan_roll(
        frames=1, meter=METER_NONE, dry_run=True,
        approved={0: _approved(1, 5.68, picture)}))
    sub = [x for x in s.slid if x[0] in (0x00, 0x01)]
    assert sub, "a dry run with an approved position must still nudge"
    assert sub[0][0] == 0x00, "a positive offset moves the film forward"
    assert frames[0].image is None, "and must still scan nothing"


def test_a_dry_run_without_approvals_moves_nothing():
    """The other half: the cheapness is only useful if the default is inert."""
    s = FakeRoll(aimable(1))
    list(s.scan_roll(frames=1, meter=METER_NONE, dry_run=True))
    assert [x for x in s.slid if x[0] in (0x00, 0x01)] == []


def test_a_reference_of_another_frame_is_refused_rather_than_acted_on():
    """Measured on film 2026-09-21, by accident: a roll was started with the
    strip at the wrong position, so every frame was held against a reference
    showing a different photograph. Correlation scored 5.2 to 5.5 against a
    floor of 55, all three frames returned `unverified`, and **no sub-frame
    command was sent at all**. The fail-safe direction, on real hardware.
    """
    s = FakeRoll([framed(gap_left=OUT_BY_A_GAP, seed=1)])
    stranger = framed(gap_left=4, seed=77)            # a different picture
    frames = list(s.scan_roll(
        frames=1, meter=METER_NONE, dry_run=True,
        approved={0: _approved(1, 5.68, stranger)}))
    assert [x for x in s.slid if x[0] in (0x00, 0x01)] == []
    assert frames[0].registration["approved"]["outcome"] == "unverified"


# --- a pass that came back with its rows reversed ---------------------------


def test_a_reversed_pass_is_still_measured():
    """MODE SELECT byte 14 bit 0 reverses the pass that immediately follows a
    bit-0-set one, and this driver sets it on every RGBI scan -- so a frame's
    prescan, taken straight after the last frame's scan, is exactly the pass at
    risk. Measured on film 2026-09-21: two of seven frames of a 600 dpi roll
    came back reversed, each scoring under 9 as it came and over 92 flipped,
    and each went uncorrected because the reading was refused.

    Safe to try because it is a flip in y and the displacement measured is in
    x: a reversed pass is not unreadable, only unreadable as it came.
    """
    from rps7200.framing import measure_shift

    rng = np.random.default_rng(3)
    reference = rng.random((60, 428, 3)) * 200
    shifted = np.roll(reference, -7, axis=1)

    upright, _d = measure_shift(reference, shifted)
    reversed_shift, detail = measure_shift(reference, shifted[::-1])
    assert upright is not None
    assert reversed_shift == pytest.approx(upright, abs=0.2)
    assert detail["row_reversed"] is True
    assert "rows reversed" in detail["reason"]


def test_both_orientations_are_always_read_and_always_reported():
    """This began as a fallback tried only after the upright reading had been
    refused, and that was the wrong shape twice over. It privileged "as it
    came" with nothing behind the privilege -- five of one roll's fifteen
    prescans came back reversed -- and it left `confidence` meaning the upright
    score on one frame and the flipped one on the next, in a column
    `library.save` keeps so `CONFIDENCE_FLOOR` can be re-fitted from it. A
    column that mixes two populations cannot be re-fitted.
    """
    from rps7200.framing import measure_shift

    rng = np.random.default_rng(4)
    reference = rng.random((60, 428, 3)) * 200
    _shift, detail = measure_shift(reference, np.roll(reference, -5, axis=1))
    assert detail["row_reversed"] is False
    assert detail["confidence"] > detail["confidence_other"]


def test_a_different_picture_is_still_refused_either_way_up():
    """The floor has to hold for both attempts, or the fallback would become a
    second chance for a match that should not happen at all."""
    from rps7200.framing import measure_shift

    rng = np.random.default_rng(5)
    mm, detail = measure_shift(rng.random((60, 428, 3)) * 200,
                                  rng.random((60, 428, 3)) * 200)
    assert mm is None
    assert "the other way up" in detail["reason"]


# --- believed on what both pictures show -------------------------------------
#
# 2026-10-06, a black and white strip at 600 dpi: frames 4-6 were measured
# right and refused -- 50.3, 41.4 and 27.5 against a floor of 55 -- so frame 4
# was scanned 27 units and frame 6 84 units from where they were set. Frame 6
# was 104 columns out with the strip's bright end in view, which scored
# against a match taken on the whole pictures; the grain of a 300 dpi B&W
# prescan scores against every match.


def _grainy_strip(columns=1400, seed=3):
    """Low-contrast detail along a strip whose bright end is on the left."""
    rng = np.random.default_rng(seed)
    a = rng.normal(0.0, 1.0, (287, columns))
    for axis in (0, 1):          # a box blur of 7, by cumulative sums
        c = np.cumsum(np.pad(a, [(4, 3) if i == axis else (0, 0)
                                 for i in range(2)]), axis=axis)
        a = (c.take(np.arange(7, c.shape[axis]), axis=axis)
             - c.take(np.arange(0, c.shape[axis] - 7), axis=axis)) / 7.0
    a = (a - a.mean()) / a.std()
    a[:, :300] = 3.0
    return a


def _grainy_pass(strip, x0, rng, contrast=15.0, noise=10.0):
    """One 300 dpi prescan of the strip from column ``x0``, with noise of
    its own."""
    picture = (120 + contrast * strip[:, x0:x0 + 428]
               + rng.normal(0, noise, (287, 428)))
    return np.repeat(np.clip(picture, 0, 255).astype(np.uint8)[..., None], 3,
                     axis=2)


def test_a_frame_far_out_is_believed_on_what_both_pictures_show():
    from rps7200.framing import CONFIDENCE_FLOOR, measure_shift

    strip, rng = _grainy_strip(), np.random.default_rng(11)
    reference = _grainy_pass(strip, 500, rng)
    mm, detail = measure_shift(reference, _grainy_pass(strip, 396, rng))
    assert detail["confidence_whole"] < CONFIDENCE_FLOOR, (
        "the look the whole pictures refused")
    assert mm is not None, detail["reason"]
    assert detail["px"] == 104
    assert detail["confidence"] >= CONFIDENCE_FLOOR
    assert detail["shared_columns"] == 428 - 104
    assert detail["shared_px"] == [0, 0]
    assert detail["scored_on"] == "shared"
    assert detail["smooth"] == framing.MATCH_SMOOTH


def test_grain_counts_for_less_than_the_picture():
    """Two passes of grainy film differ at their finest frequencies by their
    own noise. Damped there (`MATCH_SMOOTH`), the same true pair scores
    higher; and its agreement, taken on blocks (`AGREEMENT_BLOCK`), is not
    pulled under the floor by noise the way a pixel-for-pixel one is."""
    from rps7200.framing import (AGREEMENT_FLOOR, MATCH_SMOOTH, agreement,
                                 agreement_block)
    from rps7200.uniformity import register

    strip, rng = _grainy_strip(), np.random.default_rng(12)
    a = _grainy_pass(strip, 600, rng, contrast=12.0, noise=12.0)
    b = _grainy_pass(strip, 600, rng, contrast=12.0, noise=12.0)
    plain = register(a, b, max_shift=129)[2]
    smoothed = register(a, b, max_shift=129, smooth=MATCH_SMOOTH)[2]
    assert smoothed > 1.2 * plain
    assert agreement(a, b) < AGREEMENT_FLOOR
    assert agreement(a, b, agreement_block(428)) >= AGREEMENT_FLOOR


def _painting(background_seed, column, *, seed=1):
    """A picture with one strongly textured panel in it: the panel is the
    same in every picture this makes, the rest is not."""
    rng = np.random.default_rng(seed)
    panel = np.random.default_rng(90).normal(0.0, 1.0, (110, 140))
    panel = 50 + 60 * (panel - panel.mean()) / panel.std()
    base = np.random.default_rng(background_seed).normal(0.0, 1.0, (287, 428))
    for axis in (0, 1):          # a box blur of 9
        c = np.cumsum(np.pad(base, [(5, 4) if i == axis else (0, 0)
                                    for i in range(2)]), axis=axis)
        base = (c.take(np.arange(9, c.shape[axis]), axis=axis)
                - c.take(np.arange(0, c.shape[axis] - 9), axis=axis)) / 9.0
    base = 120 + 25 * (base - base.mean()) / base.std()
    base[60:170, column:column + 140] = panel
    picture = base + rng.normal(0, 4, base.shape)
    return np.repeat(np.clip(picture, 0, 255).astype(np.uint8)[..., None], 3,
                     axis=2)


def test_a_pattern_both_pictures_hold_is_not_the_picture():
    """2026-09-27 frames 3 and 4: one textured painting photographed twice,
    a step apart. Matched 59 columns over on the painting, the two scored
    70.5 -- above the floor -- and agree 0.37 where they overlap: a pattern
    both frames hold, not the frame. Every true look of a hold on record
    agrees far better."""
    from rps7200.framing import AGREEMENT_FLOOR, CONFIDENCE_FLOOR, measure_shift

    mm, detail = measure_shift(_painting(11, 120), _painting(21, 160))
    assert detail["px"] == 40
    assert detail["confidence"] >= CONFIDENCE_FLOOR, "the score would move it"
    assert detail["agreement"] < AGREEMENT_FLOOR
    assert mm is None
    assert "a pattern matched, not the picture" in detail["reason"]


def test_the_off_axis_gate_means_the_same_at_every_resolution():
    """The most dangerous latent thing in this loop, and it was invisible.

    Every reversed pass matches about two lines off the film axis -- measured
    on five of one roll's fifteen prescans, all five at exactly dy = -2 with
    **zero** margin against a gate of 2 px. That offset is a distance on the
    film, the forward-versus-reverse start `docs/byte14-plan.md` predicts, so
    at a 600 dpi prescan it is four pixels. Expressed in pixels the gate would
    have refused every rescue, and raising `prescan_resolution` for any other
    reason would have turned the whole thing off without anybody editing it.
    """
    from rps7200.framing import MAX_DY_FRACTION, MAX_DY_PX

    at_300 = MAX_DY_FRACTION * 287
    at_600 = MAX_DY_FRACTION * 574
    assert at_300 == pytest.approx(MAX_DY_PX, abs=1e-9)
    assert at_600 == pytest.approx(2 * MAX_DY_PX, abs=1e-9), (
        "the gate has to grow with the ruler, or a finer prescan tightens it")


def test_a_reversed_pass_is_read_at_a_finer_prescan_too():
    """The same frame at twice the resolution, reversed, must still be read."""
    from rps7200.framing import measure_shift

    rng = np.random.default_rng(11)
    reference = rng.random((120, 856, 3)) * 200
    shifted = np.roll(reference, -14, axis=1)
    mm, detail = measure_shift(reference, shifted[::-1])
    assert mm is not None, detail["reason"]
    assert detail["row_reversed"] is True


# --------------------------------------------------------------------------
# a frame is numbered by where the film is
# --------------------------------------------------------------------------
#
# A roll counts one place per advance, and every file and record is named by
# that count. When an advance moved the film two places, the counter said so
# and the log said so -- and the frame was filed under the other picture's
# number anyway, where a sheet's tick or an approved position then reached the
# wrong photograph. These run the driver's own advance, wait and READ_STATE
# on a transport that double-steps once.


def _walked(scanner, **kw):
    kw.setdefault("dry_run", True)
    kw.setdefault("meter", METER_NONE)
    return [(f.index, f.position, f.prescan)
            for f in scanner.scan_roll(infrared=False, **kw)]


def test_a_frame_after_a_double_step_is_filed_where_the_film_is(
        monkeypatch):
    """The advance from place 2 lands on 4. That picture is frame 5 of the
    strip, and was being filed as frame 4 -- whose picture nobody took."""
    from conftest import NoWaiting, ScannerOnStrip, strip_picture
    from rps7200 import direct

    monkeypatch.setattr(direct, "time", NoWaiting())
    s = ScannerOnStrip(at=0, double_steps={2})
    walked = _walked(s, frames=6)
    assert [(i, p) for i, p, _ in walked] == [(0, 0), (1, 1), (2, 2),
                                             (4, 4), (5, 5)]
    for index, _, prescan in walked:
        assert np.array_equal(prescan, strip_picture(index)), index
    said = " ".join(s.logged)
    assert "filed as frame 5" in said
    assert "went past frame 4 without it being scanned" in said


def test_a_double_step_past_the_end_of_a_roll_ends_it(monkeypatch):
    """Frames 1 to 4, and the film jumps from 3 to 5: frame 5 is not in the
    roll, so it is neither scanned nor filed as frame 4."""
    from conftest import NoWaiting, ScannerOnStrip
    from rps7200 import direct

    monkeypatch.setattr(direct, "time", NoWaiting())
    walked = _walked(ScannerOnStrip(at=0, double_steps={2}), frames=4)
    assert [(i, p) for i, p, _ in walked] == [(0, 0), (1, 1), (2, 2)]


def test_a_chosen_frame_is_held_to_its_own_position_after_a_jump(
        monkeypatch):
    """Ticked 3 and 4, and the film jumps from 2 to 4 while passing frames
    nobody chose. The picture now in the gate is frame 4's, so it is held to
    frame 4's approved position and filed as 4 -- not held to frame 3's and
    filed as 3 -- and the log says 3 went by unscanned."""
    from conftest import NoWaiting, ScannerOnStrip
    from rps7200 import direct
    from rps7200.session import Approved

    monkeypatch.setattr(direct, "time", NoWaiting())
    s = ScannerOnStrip(at=0, double_steps={1})
    approved = {2: Approved(number=3), 3: Approved(number=4)}
    walked = _walked(s, only=(2, 3), approved=approved)
    assert [(i, p) for i, p, _ in walked] == [(3, 3)]
    assert s.held == [(3, 4)], "held to its own reference"
    assert any("went past frame 3 without it being scanned" in line
               for line in s.logged), s.logged


def test_a_jump_onto_a_chosen_frame_through_an_unchosen_one_is_caught(
        monkeypatch):
    """Only 4 ticked, and the advance from place 1 lands on 3. The counter
    read at the top of index 2 -- a frame nobody chose -- is what finds the
    film already on the chosen frame. Read only at chosen frames, the roll
    advanced past it, and the one frame chosen was lost."""
    from conftest import NoWaiting, ScannerOnStrip
    from rps7200 import direct

    monkeypatch.setattr(direct, "time", NoWaiting())
    s = ScannerOnStrip(at=0, double_steps={1})
    walked = [(f.index, f.position) for f in s.scan_roll(
        only=(3,), dry_run=True, meter=METER_NONE, infrared=False)]
    assert walked == [(3, 3)]


def test_a_counter_behind_the_count_ends_the_roll(monkeypatch):
    """The advance from place 3 lands back on place 1. Followed, the roll
    took frames 2 to 4 again under the numbers it had already filed them as,
    overwrote their prescans, and gave eight pictures for five asked. It
    ends there, as a jump past the end already did, and says which frames
    the film went back over."""
    from conftest import NoWaiting, ScannerOnStrip, strip_picture
    from rps7200 import direct

    monkeypatch.setattr(direct, "time", NoWaiting())
    s = ScannerOnStrip(at=0, goes_back={3: 1})
    walked = _walked(s, frames=5)
    assert [(i, p) for i, p, _ in walked] == [(0, 0), (1, 1), (2, 2), (3, 3)]
    for index, _, prescan in walked:
        assert np.array_equal(prescan, strip_picture(index)), index
    assert any("frame 5: the transport says the film is on frame 2" in line
               and "went back over frames 2, 3, 4" in line
               and "ends here" in line for line in s.logged), s.logged


def test_where_the_counter_ends_a_roll_is_one_decision():
    """Behind the count, or past the roll's end: both are ``None``, which is
    how both loops -- the driver's and the demo's -- know to stop."""
    ends = DirectScanner.roll_ends(0, 0, 4, None)
    assert DirectScanner.place_on_strip(4, 1, finished=ends)[0] is None
    assert DirectScanner.place_on_strip(2, 4, finished=ends)[0] is None
    assert DirectScanner.place_on_strip(2, 3, finished=ends)[0] == 3
    back = DirectScanner.place_on_strip(4, 3)[1]
    assert back is not None and "went back over frame 4," in back


def test_a_counter_no_strip_has_does_not_renumber_a_frame():
    """A stale reading is logged, and the count kept."""
    assert DirectScanner.place_on_strip(3, 72)[0] == 3
    assert DirectScanner.place_on_strip(3, None) == (3, None)
    assert DirectScanner.place_on_strip(3, 3) == (3, None)


def test_the_roll_log_counts_frames_the_way_the_window_does():
    """From 1. The log said 'frame 0: contrast ...' beside a window calling
    the same picture frame 1."""
    s = FakeRoll([picture(seed=i) for i in range(3)])
    lines = []
    s.log_hook = lines.append
    list(s.scan_roll(frames=2, dry_run=True, meter=METER_NONE))
    contrast = [line for line in lines if "contrast" in line]
    assert [line.split(":")[0] for line in contrast] == ["frame 1", "frame 2"]
    assert not any(line.startswith("frame 0") for line in lines), lines


def test_the_hold_loop_counts_frames_the_way_the_window_does():
    """Its lines sit between the roll's own in one log, so they count from 1
    as well -- `tools/hold_probe.py` holds index 0 as `Approved(number=1)`,
    which now reads as the same frame in both."""
    from rps7200.session import Approved

    image = picture(seed=3)
    s = FakeRoll([image])
    lines = []
    s.log_hook = lines.append
    s._hold_to_approved(0, image, 300,
                        Approved(number=1, offset_units=0.0, reference=image))
    assert lines and lines[-1].startswith("frame 1:"), lines


def test_the_reasons_a_roll_stops_correcting_count_frames_from_1():
    """These reach the manifest as well as the log: a roll's `roll_abort`
    and the aim's travel budget are filed with the frame they stopped on,
    and said 'frame 0' of the frame the window calls 1."""
    from rps7200.framing import ROLL_NET_LIMIT_UNITS, StripWalk

    # Asked forward, and the film went back: the direction check.
    reference = _lit()
    s = FakeRoll([reference, reference.copy(), None])
    s.prescans = [reference.copy(), np.roll(reference, -14, axis=1),
                  reference.copy()]
    frames = list(s.scan_roll(
        frames=2, resolution=300, infrared=False, meter=METER_NONE,
        approved={0: _approved(1, 4.73, reference),
                  1: _approved(2, 4.73, reference)}))
    abort = frames[0].registration["approved"]["roll_abort"]
    assert abort.startswith("frame 1:"), abort

    # A roll that has already nudged as far as a strip should ever need.
    class Spent(StripWalk):
        def judge(self, number, image):
            return 5.0, {"agreed": ["left"]}

    walk = Spent(net_units=ROLL_NET_LIMIT_UNITS)
    out = FakeRoll([reference])._aim_frame(0, reference, 300, walk)
    assert out["outcome"] == "budget"
    assert out["reason"].startswith("frame 1 wants"), out["reason"]


# -- a spooled pass's sidecar is never half written ---------------------------


def test_a_claim_rewrites_the_sidecar_beside_and_renames_it_in(
        tmp_path, monkeypatch):
    """Rewritten in place, a kill part way through a claim left a sidecar
    `file_spool` could not read, and its pass in the spool for good. Once,
    with no fsync and no retry: this runs on the scanning thread."""
    import json
    import os
    from pathlib import Path

    from rps7200 import direct, library

    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "lib"))
    s = _debug_scanner(debug=True)
    kept = np.zeros((8, 16, 3), np.uint8)
    s._debug_capture(kept, dict(_META))
    side = s._debug_pending[0]["meta_path"]
    renamed, synced = [], []
    real = os.replace

    def replace(src, dst):
        renamed.append((Path(src).name, Path(dst).name))
        return real(src, dst)

    monkeypatch.setattr(direct.os, "replace", replace)
    monkeypatch.setattr(direct.os, "fsync", synced.append)
    monkeypatch.setattr(library, "_fsync", synced.append)
    s.debug_claim(kept)
    assert renamed == [(f".{side.name}.part", side.name)]
    assert synced == []
    assert json.loads(side.read_text(encoding="utf-8"))["claimed"] is True
    assert not list(side.parent.glob("*.part"))


def test_a_sidecar_whose_rename_is_refused_is_written_in_place(
        tmp_path, monkeypatch):
    """A reader holding it for an instant on Windows refuses the rename;
    then it is written as it always was."""
    import json

    from rps7200 import direct

    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "lib"))
    s = _debug_scanner(debug=True)
    kept = np.zeros((8, 16, 3), np.uint8)
    s._debug_capture(kept, dict(_META))
    side = s._debug_pending[0]["meta_path"]

    def held(src, dst):
        raise PermissionError("held by a reader")

    monkeypatch.setattr(direct.os, "replace", held)
    s.debug_claim(kept)
    assert json.loads(side.read_text(encoding="utf-8"))["claimed"] is True
    assert not list(side.parent.glob("*.part"))


def test_a_sidecar_rename_a_kill_cut_short_still_files(tmp_path, monkeypatch):
    """What a kill between the write and the rename leaves: the earlier
    sidecar whole, and half of the new one beside it. The pass is filed,
    and the spool -- the leftover with it -- is removed."""
    from rps7200 import library
    from rps7200.direct import file_spool

    monkeypatch.setenv("RPS7200_DEBUG_ROOT", str(tmp_path / "lib"))
    s = _debug_scanner(debug=True)
    s._debug_capture(np.zeros((8, 16, 3), np.uint8), dict(_META))
    side = s._debug_pending[0]["meta_path"]
    spool = side.parent
    (spool / f".{side.name}.part").write_text('{"meta": {"resol',
                                              encoding="utf-8")
    s._forget_spool()                     # the process that took it is gone
    [entry] = file_spool(spool, tmp_path / "lib", say=lambda m: None)
    assert library.entries(tmp_path / "lib")[0]["id"] == entry.name
    assert not spool.exists()


def test_a_roll_holding_every_frame_sends_the_same_with_aiming_asked(
        monkeypatch):
    """GUI2-10: a frame held to its position is never aimed, so "aim each
    frame" asked of a roll that holds every frame it scans -- what the
    sheet's nudge tick asked -- sent nothing it would not have sent anyway.
    Only the walk's own look at each prescan was taken, which sends nothing.
    The tick is gone, and the scanner is sent what it always was."""
    import sys
    from pathlib import Path

    from conftest import scanner_at_commands

    from rps7200.session import Approved

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from tools import frame_edges

    sent, marks = {}, {}
    for correct in (False, True):
        scanner, device = scanner_at_commands(monkeypatch)
        scanner.calibrate_shading()
        walk = list(scanner.scan_roll(frames=3, resolution=300,
                                      infrared=False, meter=METER_NONE,
                                      dry_run=True))
        for _ in walk:
            scanner.retreat()
        before = len(device.sent)
        frames = list(scanner.scan_roll(
            frames=3, resolution=300, infrared=False, meter=METER_NONE,
            only=(0, 2), correct=correct, edge_reader=frame_edges.walk_reader,
            approved={f.index: Approved(f.index + 1, offset_units=2.84,
                                        reference=f.prescan,
                                        source="measured")
                      for f in walk if f.index in (0, 2)}))
        sent[correct] = device.sent[before:]
        marks[correct] = [sorted(f.registration) for f in frames]
    assert sent[True] == sent[False]
    assert all("correction" not in m for m in marks[True]), (
        "no frame was aimed")
    assert all("base" not in m for m in marks[False])


# -- the roll's aim budget is net and signed (FR-17, 2026-10-13) --------------


def test_centring_that_goes_both_ways_never_spends_the_budget():
    """Stefan's net-budget decision: the limit is on how far the aims have
    moved the strip, signed, not on the sum of every move's size. An
    edge-reader walk of black and white film summed 63.5 units for a net of
    -3.8; summed by size, a long roll of that would have stopped aiming."""
    walk = framing.StripWalk()
    for n in range(40):
        step = 20.0 if n % 2 == 0 else -20.0
        assert walk.affordable(step), n
        walk.record(n, 0.0, step)
    assert walk.aiming and walk.net_units == pytest.approx(0.0)


def test_creep_one_way_stops_aiming():
    """The case the limit is for: fifteen frames each corrected -14 units
    walk the strip 210 units -- the 2026-09-27 and 2026-10-03 walks ran out
    at -92.5 and -77.4 net, monotone."""
    walk = framing.StripWalk()
    for n in range(7):
        walk.record(n, 0.0, -15.0)
    assert walk.aiming                            # -105
    assert walk.affordable(-15.0) is False        # -120 past 113.5
    assert walk.affordable(+15.0) is True         # back toward the start
    walk.record(7, 0.0, -15.0)
    assert not walk.aiming
    assert "-120.0 units" in walk.off_reason, walk.off_reason


def test_an_unverified_aim_counts_what_it_sent_signed():
    """Where no look could say how far the film went, the moves count as
    sent, with their sign: an aim backward spends backward."""
    from rps7200.direct import _signed_sent

    assert _signed_sent([{"asked_units": -10.84}, {"asked_units": -3.84}],
                        {"asked_units": -5.84}) == pytest.approx(-20.52)
    walk = framing.StripWalk(net_units=-100.0)
    walk.record(1, None, _signed_sent([{"asked_units": -10.84}], None),
                verified=False)
    assert walk.net_units == pytest.approx(-110.84)


def test_a_verified_aim_counts_what_the_hold_measured():
    """A finished aim counts where its last look found the film against the
    picture the frame arrived as (`final_units`), not the commands' sizes:
    -6.2 asked and -5.0 measured counts -5.0."""
    reference = _lit()

    class Measured(framing.StripWalk):
        def judge(self, number, image):
            return -6.2, {"agreed": ["left", "prior"]}

    scanner = FakeRoll([reference])

    def hold(*a, **kw):
        return {"moves": 1, "final_units": -5.0, "residual_units": -1.2,
                "outcome": "held", "moves_sent": [{"asked_units": -6.84}],
                "prescan": None}

    scanner._hold_to_approved = hold
    walk = Measured(net_units=10.0)
    scanner._aim_frame(0, reference, 300, walk)
    assert walk.net_units == pytest.approx(5.0)


def test_a_roll_counts_on_from_its_walks_aims():
    """The walk's aims are still on the strip when a roll of it starts --
    nothing undoes a sub-frame move -- so a roll that aims counts its own on
    from them (`session.walk_aimed_units`, `scan_roll(aimed_units=)`)."""
    from rps7200.session import walk_aimed_units

    survey = {"frames": [
        {"registration": {"correction": {"moved": True, "final_units": -40.0}}},
        {"registration": {"correction": {
            "moved": True, "final_units": None,
            "moves_sent": [{"asked_units": -30.0}, {"asked_units": -10.0}]}}},
        # A record from before 2026-10-13: millimetres, read as units.
        {"registration": {"correction": {"moved": True, "final_mm": -1.057}}},
        {"registration": {"correction": {"moved": False, "outcome": "dry_run",
                                         "would_send": {"asked_units": -9.0}}}},
        {"registration": {}},
    ]}
    assert walk_aimed_units(survey) == pytest.approx(-90.0)
    assert walk_aimed_units(None) == 0.0

    s = FakeRoll(aimable(3))
    seen = []
    real = framing.StripWalk.__init__

    def spy(self, *a, **kw):
        real(self, *a, **kw)
        seen.append(self.net_units)

    import unittest.mock as mock
    with mock.patch.object(framing.StripWalk, "__init__", spy):
        list(s.scan_roll(frames=1, meter=METER_NONE, correct_dry_run=True,
                         aimed_units=-90.0))
    assert seen == [-90.0]


def test_a_stored_aim_counts_as_the_live_walk_counted_it():
    """`walk_aimed_units` reads a stored aim as `DirectScanner._aim_frame`
    counted it live (`framing.aim_units`): a failed aim whose only SLIDE
    raised mid-send is stored ``moved`` False with ``move_in_flight``, and
    moved the film; one that raised after some moves sent those and the one
    in flight. Both read 0, and the seed of the roll's budget hid them."""
    from rps7200.session import strip_aimed, walk_aimed_units

    def walked(*fixes):
        return {"frames": [{"registration": {"correction": f}}
                           for f in fixes]}

    flying = {"moved": False, "moves": 0, "outcome": "failed",
              "move_in_flight": {"action": 1, "asked_units": -20.0}}
    assert walk_aimed_units(walked(flying)) == pytest.approx(-20.0)
    partway = {"moved": True, "moves": 1,
               "moves_sent": [{"action": 0, "asked_units": 12.0}],
               "move_in_flight": {"action": 1, "asked_units": -5.0}}
    assert walk_aimed_units(walked(partway)) == pytest.approx(7.0)
    # A record from before moves_sent: moved, and nobody can say how far.
    # Unknown, never 0 -- the study's reading of the same record.
    legacy = {"moved": True, "moves": 1, "outcome": "unverified",
              "spent_mm": 0.723, "final_mm": None}
    assert walk_aimed_units(walked(legacy)) is None
    assert framing.aim_units(legacy) is None
    aimed = strip_aimed(walked(legacy, flying), None)
    assert aimed.unknown == 1 and aimed.total == pytest.approx(-20.0)


# -- moves no pass saw are kept under their own name (P09-e, 2026-10-13) ------


def test_moves_left_behind_are_filed_by_the_next_pass(monkeypatch):
    """Two Move-then-Next groups are both kept, a metering probe does not take
    them, and the next prescan or scan files them as `moves_left_behind`,
    never as how its frame got there (`moves_before` stays None). They were
    a log line only, and the second Move-then-Next lost the first's."""
    from conftest import scanner_at_commands

    scanner, device = scanner_at_commands(monkeypatch)
    scanner.calibrate_shading()
    first = scanner.nudge_units(4.73)
    assert scanner.advance() is not None
    second = scanner.nudge_units(-9.46)
    assert scanner.advance() is not None
    # A metering probe leaves them for the pass after it.
    scanner._pass_role = {"kind": "metering probe"}
    _, probe = scanner.scan(resolution=300, infrared=False)
    assert "moves_left_behind" not in probe and probe["moves_before"] is None
    _, meta = scanner.scan(resolution=300, infrared=False)
    assert meta["moves_before"] is None
    groups = meta["moves_left_behind"]
    assert [g["moves"] for g in groups] == [
        [DirectScanner.move_record(first)], [DirectScanner.move_record(second)]]
    assert [g["then"] for g in groups] == ["advanced", "advanced"]
    assert all(isinstance(g["from_position"], int) for g in groups)
    # Filed once: the pass after says nothing of them.
    _, after = scanner.scan(resolution=300, infrared=False)
    assert "moves_left_behind" not in after


def test_the_demo_keeps_moves_left_behind_as_the_driver_does():
    """Through the driver's own `_take_moves`, bound into the stand-in: the
    demo's passes file the same key."""
    from rps7200.demo import DemoScanner

    demo = DemoScanner("no-library-here", speed=1e9)
    asked = demo.nudge_units(4.73)
    demo.advance()
    demo._pass_role = {"kind": "metering probe"}
    _, probe = demo.scan(resolution=300, infrared=False, shading=False)
    assert "moves_left_behind" not in probe
    _, meta = demo.scan(resolution=300, infrared=False, shading=False)
    assert meta["moves_before"] is None
    assert meta["moves_left_behind"][0]["moves"] == [
        DirectScanner.move_record(asked)]
    # In the driver's words: the demo wrote "advance" and "wind back" where
    # the scanner's record says "advanced" and "went back".
    assert meta["moves_left_behind"][0]["then"] == "advanced"
    back = demo.nudge_units(4.73)
    demo.retreat()
    _, meta = demo.scan(resolution=300, infrared=False, shading=False)
    assert meta["moves_left_behind"] == [
        {"moves": [DirectScanner.move_record(back)], "then": "went back",
         "from_position": 1}]


# --------------------------------------------------------------------------
# a roll scanned at one exposure: meter "fixed"
# --------------------------------------------------------------------------
#
# The contact sheet decides one exposure for the whole roll, and the roll is
# scanned at it: no metering probe, the scales and blue's lowered gain written
# as given. Run on the driver itself, on a device that answers every command,
# so the commands counted and the counts written are what it sends.

#: Scales as the sheet sends them -- blue held at the scanner's shortest
#: exposure (3100 counts on a 6506 base), its gain lowered to 10.
FIXED_SCALES = [1.5, 2.0, 3100 / 6506]
FIXED_DECISION = {"rule": "mid-grey", "overall": 0.5, "channels": [0, 0, 0],
                  "blue_gain": 10, "blue_gain_short": None,
                  "limited": ["", "", "floor"]}


def _roll_on_device(monkeypatch, *, meter, frames=2, film="negative",
                    infrared=True, **kw):
    from conftest import scanner_at_commands

    scanner, device = scanner_at_commands(monkeypatch)
    out = list(scanner.scan_roll(
        frames=frames, resolution=300, infrared=infrared, film=film,
        meter=meter, shading=False, keep_raw=False, **kw))
    assert [f.error for f in out] == [None] * frames
    return scanner, device, out


def _written(device):
    """Every GAIN/OFFSET the device was written: (exposure R, G, B, gain B)."""
    return [([int.from_bytes(data[i * 2:i * 2 + 2], "little")
              for i in range(3)], data[14])
            for op, data in device.sent if op == protocol.SCSI_WRITE_GAIN_OFFSET]


def test_fixed_is_a_roll_mode_and_the_windows_meter_box_does_not_offer_it():
    """The window's box, `tools/gui.py` and `scan_roll --meter` list
    `METER_MODES`; `fixed` needs the sheet's sliders, so it is not there."""
    assert METER_MODES == (METER_EACH, METER_ONCE, METER_NONE)
    assert METER_FIXED == "fixed"
    assert ROLL_METER_MODES == METER_MODES + (METER_FIXED,)


def test_a_fixed_roll_sends_no_metering_probe_and_a_metered_one_does(
        monkeypatch):
    """A frame is its 300 dpi prescan and its RGBI pass. Metering adds RGB
    probe passes (three channels, 300 dpi) between them; fixed adds none."""
    _s, fixed, _ = _roll_on_device(
        monkeypatch, meter=METER_FIXED, exposure_scale=FIXED_SCALES,
        exposure_decision=FIXED_DECISION)
    _s, each, _ = _roll_on_device(monkeypatch, meter=METER_EACH)
    fixed_passes = [x["channels"] for x in fixed.passes]
    each_passes = [x["channels"] for x in each.passes]
    assert fixed_passes == [3, 4, 3, 4], "prescan and scan, twice"
    assert len(each_passes) > len(fixed_passes)
    assert each_passes.count(3) > fixed_passes.count(3), "probes are RGB"


def test_a_fixed_roll_writes_the_decided_exposure_and_blues_gain_every_frame(
        monkeypatch):
    base = DeviceAtCommands.EXPOSURE
    scanner, device, out = _roll_on_device(
        monkeypatch, meter=METER_FIXED, exposure_scale=FIXED_SCALES,
        exposure_decision=FIXED_DECISION)
    want = [round(base[0] * 1.5), round(base[1] * 2.0), 3100]
    for frame in out:
        assert frame.meta["exposure"][:3] == want
        assert frame.meta["gain"][2] == 10
        assert frame.meta["gain"][:2] == list(DEVICE_GAIN[:2])
        assert frame.meta["exposure_scale"] == pytest.approx(FIXED_SCALES)
    # What the device was told, not only what the record says.
    assert ([e for e, g in _written(device) if e == want]
            and [g for e, g in _written(device) if e == want] == [10, 10])
    assert scanner.last_metering is None, "nothing was metered"


def test_a_fixed_frame_is_filed_with_the_decision_and_not_as_metered(
        monkeypatch):
    _s, _d, out = _roll_on_device(
        monkeypatch, meter=METER_FIXED, exposure_scale=FIXED_SCALES,
        exposure_decision=FIXED_DECISION)
    base = DeviceAtCommands.EXPOSURE
    for frame in out:
        record = frame.meta["metering"]
        assert record["method"] == "fixed" and record["source"] == "contact sheet"
        assert record["film"] == "negative" and record["locked"] is False
        assert record["infrared"] is True
        assert record["blue_headroom"] == protocol_headroom("negative")
        assert record["base_exposure"] == list(base)
        assert record["base_gain"] == list(DEVICE_GAIN)
        assert record["scales"] == pytest.approx(FIXED_SCALES, abs=1e-4)
        assert record["blue_gain"] == 10 and record["blue_gain_short"] is None
        assert record["limited"] == ["", "", "floor"]
        assert record["decided"] == {"rule": "mid-grey", "overall": 0.5,
                                     "channels": [0, 0, 0]}
        for probe in ("rounds", "levels", "target", "region"):
            assert probe not in record
        assert frame.meta["exposure_metered"] is False
    # Each frame its own copy: a record shared would be edited by the next.
    assert out[0].meta["metering"] is not out[1].meta["metering"]
    assert out[0].meta["metering"]["scales"] is not out[1].meta["metering"]["scales"]


def protocol_headroom(film):
    from rps7200.direct import blue_rgbi_headroom
    return blue_rgbi_headroom(film)


def test_scales_alone_get_blues_gain_as_metering_works_it_out(monkeypatch):
    """The command line hands over three numbers and no decision: blue asked
    for under the scanner's shortest is held there and its gain takes the
    rest, as `auto_exposure` does it."""
    from rps7200.direct import BLUE_EXPOSURE_FLOOR, blue_gain_for

    _s, _d, out = _roll_on_device(
        monkeypatch, meter=METER_FIXED, frames=1,
        exposure_scale=[1.0, 1.0, 0.3])
    want_gain, _ = blue_gain_for(6506 * 0.3 / BLUE_EXPOSURE_FLOOR, 21)
    meta = out[0].meta
    assert meta["exposure"][2] == BLUE_EXPOSURE_FLOOR
    assert meta["gain"][2] == want_gain < 21
    assert meta["metering"]["blue_gain"] == want_gain
    assert meta["metering"]["decided"] == {}
    assert meta["metering"]["limited"] == ["", "", "floor"]


@pytest.mark.parametrize("meter, scale, said", [
    (METER_FIXED, None, "needs the R, G, B scales"),
    (METER_FIXED, [1.0, 2.0], "three positive numbers"),
    (METER_FIXED, [1.0, 0.0, 1.0], "three positive numbers"),
    (METER_FIXED, [1.0, float("nan"), 1.0], "three positive numbers"),
    (METER_FIXED, [1.0, float("inf"), 1.0], "three positive numbers"),
    (METER_FIXED, ["a", 1.0, 1.0], "three positive numbers"),
    (METER_EACH, [1.0, 1.0, 1.0], "would meter and ignore it"),
    (METER_NONE, [1.0, 1.0, 1.0], "would meter and ignore it"),
])
def test_a_fixed_roll_without_a_usable_exposure_is_refused_before_a_command(
        monkeypatch, meter, scale, said):
    from conftest import scanner_at_commands

    scanner, device = scanner_at_commands(monkeypatch)
    with pytest.raises(ValueError, match=said):
        list(scanner.scan_roll(frames=2, resolution=300, infrared=True,
                               meter=meter, exposure_scale=scale))
    assert device.sent == [], "something was sent for a roll that cannot run"


def test_an_exposure_the_timer_would_wrap_is_refused_before_the_film_moves(
        monkeypatch):
    """Past 65535 the timer wraps and the pass comes out darker: red at x7 of
    9604 is 67228. Refused after READ GAIN/OFFSET, the one thing sent."""
    from conftest import scanner_at_commands

    scanner, device = scanner_at_commands(monkeypatch)
    with pytest.raises(ValueError, match="65535"):
        list(scanner.scan_roll(frames=2, resolution=300, infrared=True,
                               meter=METER_FIXED,
                               exposure_scale=[7.0, 1.0, 1.0]))
    assert {op for op, _ in device.sent} <= {protocol.SCSI_READ_GAIN_OFFSET}


#: The sha256 (first 16 hex digits) of every command and payload a three-frame
#: roll on `DeviceAtCommands` sends, taken from the code at revision 16, before
#: `fixed` existed. (film, infrared, meter) -> digest.
UNCHANGED_COMMANDS = {
    ("negative", True, "each"): "c54ffed78758897e",
    ("negative", True, "once"): "1913fa55387621c3",
    ("negative", True, "none"): "0474afb29a9bdf03",
    ("positive", True, "each"): "e89ec645017eb30d",
    ("positive", True, "once"): "848b665108aef4f8",
    ("positive", True, "none"): "410328cdbe9b63ec",
    ("negative", False, "each"): "6694d3b8ec74a048",
    ("negative", False, "once"): "52717798f2f88323",
    ("negative", False, "none"): "a737540a1a071706",
}


@pytest.mark.parametrize("film, infrared", [("negative", True),
                                             ("positive", True),
                                             ("negative", False)])
@pytest.mark.parametrize("meter", [METER_EACH, METER_ONCE, METER_NONE])
def test_every_other_meter_sends_the_commands_it_always_did(
        monkeypatch, meter, film, infrared):
    """Pinned against the commands of the code before `fixed` existed
    (revision 16), recorded on this same device double: three frames of each
    metering, on a negative and a slide with a colour pass, every command
    and payload in order."""
    import hashlib

    _s, device, _out = _roll_on_device(
        monkeypatch, meter=meter, frames=3, film=film, infrared=infrared,
        colour_pass=True)
    digest = hashlib.sha256(json.dumps(
        [(op, data.hex()) for op, data in device.sent]).encode()
        ).hexdigest()[:16]
    assert digest == UNCHANGED_COMMANDS[(film, infrared, meter)]


#: The same, for a WALK (`dry_run`), taken from the code at revision 17 before
#: the look prescan's `prescan_exposure` existed: three frames with no
#: correcting, and the first and third of three with the middle one named as
#: chosen blank. A walk's prescan sends no exposure, so film and infrared make
#: no difference to it.
UNCHANGED_WALK_COMMANDS = {
    "three frames": "6a706b63121ee923",
    "frames 1 and 3, 2 taken blank": "182d2fcd513eb754",
}


@pytest.mark.parametrize("film, infrared", [("negative", True),
                                             ("positive", True),
                                             ("negative", False)])
def test_a_walk_sends_the_commands_it_always_did(monkeypatch, film, infrared):
    import hashlib

    _s, device, _out = _roll_on_device(
        monkeypatch, meter=METER_NONE, frames=3, film=film,
        infrared=infrared, dry_run=True)
    digest = hashlib.sha256(json.dumps(
        [(op, data.hex()) for op, data in device.sent]).encode()
        ).hexdigest()[:16]
    assert digest == UNCHANGED_WALK_COMMANDS["three frames"]


def test_a_walk_of_chosen_frames_sends_the_commands_it_always_did(monkeypatch):
    import hashlib

    from conftest import scanner_at_commands

    scanner, device = scanner_at_commands(monkeypatch)
    out = list(scanner.scan_roll(
        frames=3, resolution=300, infrared=True, meter=METER_NONE,
        shading=False, keep_raw=False, dry_run=True, only=(0, 2),
        take_blank=(1,)))
    assert len(out) == 2
    digest = hashlib.sha256(json.dumps(
        [(op, data.hex()) for op, data in device.sent]).encode()
        ).hexdigest()[:16]
    assert digest == UNCHANGED_WALK_COMMANDS["frames 1 and 3, 2 taken blank"]


def test_a_look_walk_changes_only_what_its_prescans_are_exposed_with(
        monkeypatch):
    """The same walk with a look exposure differs from the ordinary walk by
    each prescan's GAIN/OFFSET (exposure and blue's gain) and its depth,
    and by nothing else: the same opcodes in the same order."""
    _s, plain, _ = _roll_on_device(monkeypatch, meter=METER_NONE, frames=3,
                                   dry_run=True)
    _s, looked, outs = _roll_on_device(
        monkeypatch, meter=METER_NONE, frames=3, dry_run=True,
        prescan_exposure=(2.0, 3.0, 4.0), prescan_depth=protocol.DEPTH_16,
        prescan_metering={"method": METER_FIXED, "blue_gain": None})
    assert [op for op, _ in looked.sent] == [op for op, _ in plain.sent]
    assert all(f.prescan.dtype.itemsize == 2 for f in outs)
    assert _written(looked) != _written(plain)
    base = DeviceAtCommands.EXPOSURE
    assert {tuple(e) for e, _ in _written(looked)} == {
        tuple(round(b * s) for b, s in zip(base, (2.0, 3.0, 4.0)))}


@pytest.mark.parametrize("green, floor_gain", [
    (0.9, False),     # 5855 counts: blue rejoins green and is above the floor
    (0.3, True),      # 1952 counts: under it, so held there and the gain lowered
])
def test_a_fixed_slide_with_infrared_takes_its_rgb_pass_from_the_decision(
        monkeypatch, green, floor_gain):
    """A slide is locked: blue rejoins green's scale for the RGB pass, held at
    the floor with its gain where it must be. No probe is needed to say so --
    the fixed record carries `locked`, `base_exposure` and `base_gain`, and
    no rounds."""
    from rps7200.direct import BLUE_EXPOSURE_FLOOR, blue_gain_for

    scales = [green, green, 3100 / 6506]
    decision = dict(FIXED_DECISION, blue_gain=10)
    _s, _d, out = _roll_on_device(
        monkeypatch, meter=METER_FIXED, frames=1, film="positive",
        infrared=True, colour_pass=True, exposure_scale=scales,
        exposure_decision=decision)
    frame = out[0]
    base = DeviceAtCommands.EXPOSURE
    # The RGBI pass: as decided.
    assert frame.meta["exposure"][:3] == [round(base[0] * green),
                                          round(base[1] * green), 3100]
    assert frame.meta["gain"][2] == 10
    assert frame.meta["metering"]["locked"] is True
    assert frame.meta["exposure_metered"] is False
    # The RGB pass beside it.
    colour = frame.colour
    assert colour is not None
    assert colour.meta["exposure"][:2] == [round(base[0] * green),
                                           round(base[1] * green)]
    record = colour.meta["metering"]
    assert record["method"] == "fixed" and record["infrared"] is False
    assert record["colour_pass"]["predicted"] is None, "no probe to predict from"
    assert colour.meta["exposure_metered"] is False
    if floor_gain:
        want, _ = blue_gain_for(base[2] * green / BLUE_EXPOSURE_FLOOR, 21)
        assert colour.meta["exposure"][2] == BLUE_EXPOSURE_FLOOR
        assert colour.meta["gain"][2] == want < 21
        assert record["blue_gain"] == want
    else:
        assert colour.meta["exposure"][2] == round(base[2] * green)
        assert colour.meta["gain"][2] == 21, "the RGBI pass's gain stayed behind"
        assert record["blue_gain"] is None


def test_two_fixed_rolls_at_different_exposures_are_not_the_same_scan(
        monkeypatch):
    """`library.signature` leaves a *metered* exposure out, as an outcome, and
    keeps a *commanded* one, as the request. A fixed roll's is the request:
    filed as metered, two rolls at different exposures would read as one scan
    and `duplicates --delete` would keep one."""
    from rps7200 import library
    from rps7200.direct import exposure_was_metered

    def signature_of(scales, meter=METER_FIXED, **kw):
        _s, _d, out = _roll_on_device(monkeypatch, meter=meter, frames=1,
                                      exposure_scale=scales, **kw)
        return library.signature({"scan": out[0].meta, "film": {}})

    here = signature_of([1.5, 2.0, 1.0])
    assert signature_of([1.5, 2.0, 1.0]) == here
    assert signature_of([1.5, 2.0, 1.2]) != here
    assert signature_of([1.6, 2.0, 1.0]) != here
    assert exposure_was_metered(False, {"method": "fixed"}) is False
    assert exposure_was_metered(False, {"rounds": []}) is True
    assert exposure_was_metered(True, None) is True
    assert exposure_was_metered(False, None) is False


def test_a_fixed_roll_never_reads_or_sets_the_last_metering(monkeypatch):
    """A stale record from an earlier metered pass must not be filed as this
    roll's decision."""
    from conftest import scanner_at_commands

    scanner, _device = scanner_at_commands(monkeypatch)
    scanner.last_metering = {"stale": True, "blue_gain": 1}
    out = list(scanner.scan_roll(
        frames=1, resolution=300, infrared=True, meter=METER_FIXED,
        shading=False, keep_raw=False, exposure_scale=[1.0, 1.0, 1.0]))
    assert out[0].meta["metering"]["method"] == "fixed"
    assert "stale" not in out[0].meta["metering"]
    assert out[0].meta["gain"][2] == 21, "the stale record's gain was written"
    assert scanner.last_metering == {"stale": True, "blue_gain": 1}
