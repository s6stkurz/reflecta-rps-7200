"""What the scanner is told and what it says back.

Opcodes, payload layouts, and the values the device reports -- INQUIRY, READ
STATE, READ GAIN/OFFSET, the scan parameters and the sense response. No I/O:
`DirectScanner` in :mod:`rps7200.direct` is what sends these.

`PROTOCOL_REVISION` lives here because this is the module that defines what a
revision *is*: the command sequence, its order, and the payloads.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

# 17: a roll can be scanned at one exposure chosen on the contact sheet
#    (meter `fixed`, `METER_FIXED`): it sends no metering probe passes, and
#    writes the exposure and, where blue's wanted less than the scanner's
#    shortest, blue's lowered gain as decided -- every frame of the roll the
#    same, from `Roll.exposure_scale`. Rolls metered `each`, `once` or `none`
#    send exactly what they did. (The contact sheet's own look prescan, a
#    16-bit pass at the exposure it shows, belongs to this revision too.)
# 16: which sub-frame and whole-frame SLIDEs follow, on six counts decided
#    by Stefan on 2026-10-13. No payload changes.
#    - A roll's aim budget is the strip's net signed displacement, 113.5
#      units, counted on from the aims of its walk when it follows one
#      (`StripWalk.net_units`, `session.walk_aimed_units`), where it was the
#      sum of every aim's size from 0: centring back and forth no longer
#      stops aiming, and a roll after a walk that crept stops sooner. The
#      seed counts every aim already on the strip (`session.strip_aimed`):
#      a resumed roll's earlier runs' as well as its walk's, and a failed
#      aim's move in flight, as the live walk counts it -- so a resume, or a
#      walk with failed aims, stops aiming where it now should; the window
#      and `tools/scan_roll.py` seed a walk added to alike.
#    - A sub-frame move goes one frame at most (`session.FINE_LIMIT_UNITS`,
#      351.3 units, four commands), where eight commands were allowed, and
#      its commands are counted by a ceiling in floats.
#    - A walk that aims each frame does not move on a reading in doubt
#      (`WalkReader.judge`), as it does not on one member's.
#    - `tools/scan_roll.py --approved` holds at 0 a proposal nobody reviewed
#      -- unconfirmed, neighbours, measured in doubt, or read on a walk
#      prescanned without shading -- unless `--trust-unconfirmed`, and
#      refuses before the device opens a hold whose walk was unshaded or
#      shaded otherwise than the run, unless given that flag too;
#      `--correct` with `--no-shading` is refused.
#    - A blank place no longer ends a roll: it is skipped, and the roll
#      advances past it with SLIDE_NEXT where it used to stop; two blank
#      places in a row, or a blank whose advance does not move, end it.
#      A place a walk or roll found blank and the operator chose again is
#      metered and scanned whatever it reads (`take_blank`).
#    Moves a whole-frame move left behind are now filed by the next pass
#    (`moves_left_behind`); that is a record, and sends nothing.
# 15: the 36 mm frame model is retired (Stefan's decision, 2026-10-13). No
#    payload changes; which sub-frame SLIDEs a walk that aims each frame
#    sends, on a film the frame-edge reader does not read -- a positive,
#    Kodachrome, or `DirectScanner.scan_roll` called with no edge reader --
#    does. The strip-level detector now places the measured frame
#    (`framing.FRAME_MODEL`): it aims a frame at -3.05 units of base each
#    side where it aimed at +2.3, about 5-6 units further per frame; it
#    believes a band a gap only up to 18.8 units where it took 24.6, which
#    decides which bands arm the strip's base as well (22 of the 393 bands
#    the stored walks hold fall between the two); and it lost its third
#    member, the right-edge closure, which a frame wider than the aperture
#    can never satisfy. And the gross bound of a hold's second look, which
#    stops a frame whose reading has run away, is 21.8 units past its
#    target where it was 22.3, for the edge reader's walks too. None of it
#    has been checked on a slide: no positive walk stored here ever armed
#    its base, under either model.
# 14: which sub-frame SLIDEs follow from the edge reader's answers, changed
#    by three commits to it and counted here, late (Stefan's call,
#    2026-10-10). No payload changes; which are sent does.
#    807acdd (2026-09-28, under 7): a frame `stepline` calls "not a
#    negative" is not placed, so a walk that aims sends nothing for it, and
#    the sheet proposes none, where an edge the other members read moved it.
#    20eab4d (2026-09-28, under 7): a frame every member calls blank or no
#    film is proposed none, where the sheet filled it from its neighbours'
#    line and a roll held to that position moved it there; and a number a
#    walk lists twice is read once, against the others only.
#    b3de490 (2026-10-08, under 13): a frame doubted that way is placed by
#    its edges after all, wherever an edge was read, and moves again.
#    Revision 7 counted an edge-reader rule already; these were host-side
#    commits and slipped past it. So an edge-reader change that alters which
#    SLIDEs an aiming walk sends -- or a roll held to the positions it
#    proposes -- moves this too. A frame's reading names the reader's code
#    by its source hash (`library.code_identity`); that names the arithmetic
#    a reading came from, and this the commands that followed from it.
# 13: the sub-frame SLIDEs a hold sends. No payload changes; which are sent
#    does. A hold to an approved position now moves on any residual it can
#    measure, however far the frame arrived -- it refused anything past the
#    operator's offset plus 18.9 units and sent nothing -- and may reverse
#    once in a frame, where it never did. A Stop no longer cuts a hold short
#    before its last move. Holding stays on for the rest of a roll after
#    frames it could not place, and goes off only on a wrong-way move or three
#    frames whose moves the film did not follow (`HOLD_GIVE_UP_FRAMES`). And
#    the looks it believes widened -- the search reach 9.0 -> 11.0 mm and the
#    off-axis gate 2 -> 3 rows (`SEARCH_MM`, now `SEARCH_UNITS`, and
#    `MAX_DY_PX`, re-fitted on every stored hold) -- so frames those
#    refused, with no move, now get moves. And
#    a look is believed on the part both pictures show: the shift is found on
#    the whole pictures, the finest frequencies damped (`MATCH_SMOOTH`), and
#    the score the floor judges is taken again on what both show, which must
#    agree there (`AGREEMENT_FLOOR`) -- so frames far out on grainy film,
#    measured right and refused, now get moves, and a pattern two frames
#    share moves nothing.
# 12: the window reads GAIN/OFFSET once before every scan and roll (not a
#    walk), and refuses the job before anything moves when the gain
#    differs from the one its shading reference was taken at
#    (`ScanSession._reference_moved`). A status query; no payload changes.
# 11: a black-and-white pass writes no green exposure above 62000 counts and
#    no blue above 55600 (`BW_EXPOSURE_CAP`), where both used to go to 65535:
#    past that a 3600 dpi pass took 308-468 s where it took 164. Every other
#    film, and red on black and white, sends what it did.
# 10: a slide scanned with infrared from the window takes a second pass per
#    frame: an RGB pass straight after its RGBI one, at the same resolution
#    and window with nothing moved between, its exposure the RGBI pass's with
#    blue's own (`DirectScanner.colour_pass_exposure`). The colour comes from
#    it and the infrared from the RGBI pass (`rps7200.merge`). Negatives, and
#    `tools/scan_roll.py`, send exactly what they did.
# 9: WRITE GAIN OFFSET can carry a blue gain below the device's 21, down to 1,
#    on a metered pass whose blue wanted less exposure than the scanner's
#    shortest (~3100 counts); blue's exposure is then written at that floor
#    rather than below it, where it did nothing. Passes whose blue the
#    exposure can reach send exactly what they did. See `auto_exposure`.
# 8: a bulk read the bus breaks part-way, its endpoint's halt cleared, is
#    read on from where its data stopped -- further bulk reads for the rest
#    of the window already announced, with no new length handshake -- where
#    it used to be abandoned and the next command sent at once. Nothing
#    changes on a read that does not break. See `Transport._read_payload`.
# 7: the sub-frame SLIDEs a roll sends. No payload changes; which are sent
#    does. A hold to an approved position no longer negates its target when
#    the window's hand-move "reverse the direction" tick is on -- that sent
#    `01` where `00` was meant, and the reverse, driving each frame to the
#    mirror of where it was set. And a walk that aims each frame sends no
#    SLIDE for a position only one edge-reader member read (`unconfirmed`),
#    where it used to move on it. And `tools/scan_roll.py --approved` holds
#    every frame its walk saw -- one the detector left unplaced to 0, where
#    it sent nothing -- and none past one command's reach, `FINE_MAX_MM`.
# 6: the transport is asked where the film is, and a roll goes there first.
#    No payload changes; the sequence does. READ STATE is sent when a window
#    session opens and after every job that ended normally, a whole-frame
#    or sub-frame move excepted (those already asked). Before every roll --
#    the window's and `tools/scan_roll.py`'s -- TEST UNIT READY is polled
#    until the lamp is warm (REQUEST SENSE after each one refused), READ
#    STATE is asked up to eight times, the film is wound with SLIDE_PREV
#    `05 01 00 01` or stepped with SLIDE_NEXT `04 01 00 01`, one frame per
#    command, each followed by the usual READ STATE polls, and READ STATE is
#    asked once more. Inside a roll READ STATE is read at the top of every
#    frame, the ones advanced past unchosen included, where it was read only
#    before a chosen frame's prescan, and a roll whose counter reads past its
#    end or behind its count sends nothing more. The roll tool polls TEST
#    UNIT READY before its `--rewind` too, and still calibrates last --
#    after the rewind, the seek and any `--nudge` -- as it did before.
# 5: `MAX_CORRECTION_PARAM` 8 -> 87, so a sub-frame SLIDE correction can
#    carry a param up to 87 in one command (df7d4e6).
# 4: `scan()` now clears the fast-infrared quality bit on an RGB pass. It
#    used to forward whatever it was given, so the window -- which passes the
#    box straight through, ticked by default -- sent 0x0088 on ordinary RGB
#    scans where the vendor sends 0x0008, a combination nothing has measured.
#    RGBI passes are unchanged.
# 3: every infrared scan now sets the fast-infrared quality bit by
#    default, so the MODE SELECT payload an ordinary pass sends has
#    moved. See docs/fast-infrared-plan.md.
PROTOCOL_REVISION = 17

# SCSI opcodes
SCSI_TEST_UNIT_READY = 0x00
SCSI_REQUEST_SENSE = 0x03
SCSI_READ = 0x08
SCSI_WRITE = 0x0A
SCSI_PARAM = 0x0F
SCSI_COPY = 0x18
SCSI_INQUIRY = 0x12
SCSI_MODE_SELECT = 0x15
SCSI_SCAN = 0x1B
SCSI_SLIDE = 0xD1
SCSI_SET_SCAN_HEAD = 0xD2
SCSI_READ_GAIN_OFFSET = 0xD7
SCSI_WRITE_GAIN_OFFSET = 0xDC
SCSI_READ_STATE = 0xDD
SCSI_VENDOR_E7 = 0xE7   # sent once at session start; purpose unknown

# Sub-commands carried in a WRITE payload
SUB_SCAN_FRAME = 0x12
SUB_EXPOSURE = 0x13
SUB_HIGHLIGHT_SHADOW = 0x14
SUB_CALIBRATION_INFO = 0x15
SUB_CAL_DATA = 0x16
SUB_CMD_17 = 0x17

# Mode: passes
ONE_PASS_COLOR = 0x80
ONE_PASS_RGBI = 0x90

# Mode: colour depth
DEPTH_16 = 0x20
DEPTH_8 = 0x04

# Mode: colour format
FORMAT_PIXEL = 0x01   # R,G,B[,I] interleaved per pixel
FORMAT_LINE = 0x02
FORMAT_INDEX = 0x04

# Mode: quality field. Bytes 9 and 10 of the MODE payload behave as one
# 16-bit little-endian value. Across 33 scan cycles in six captures of the
# vendor software, 32 send 0x0008 and exactly one sends 0x0800 -- so 0x0008
# means "reuse the calibration already held" and 0x0800 means "calibrate now".
# Sending neither (both bytes zero) does nothing at all.
QUALITY_SHARPEN = 0x02
QUALITY_SKIP_SHADING = 0x08     # reuse existing calibration
QUALITY_CALIBRATE = 0x0800      # run a shading calibration pass
QUALITY_FAST_INFRARED = 0x80

BYTE_ORDER_INTEL = 0x01

#: Bytes prefixed to each line in INDEX colour format; the first is the ASCII
#: channel letter.
INDEX_HEADER = 2

#: Channel letters, in the order the scanner tags them.
CHANNEL_ORDER = "RGBI"


def untagged_lines(data: bytes, line_stride: int) -> int:
    """Whole lines of an index-format read that do not start with a channel letter.

    Every line begins with its colour's letter, so a read whose bytes slipped
    -- one resumed from the wrong place -- shows it at nearly every line after
    the slip. A sound read gives zero.
    """
    tags = CHANNEL_ORDER.encode("ascii")
    return sum(1 for start in range(0, len(data) - line_stride + 1, line_stride)
               if data[start] not in tags)

#: Read budget per READ command. Captures show the vendor software sizing its
#: batches to about this many bytes -- 208 lines x 2522 at 900 dpi, 104 x 5042
#: at 1800 -- subject to :data:`MAX_BATCH_LINES`.
READ_BUDGET_BYTES = 512 * 1024

#: Upper bound on lines per READ, which the vendor software never exceeds even
#: when the byte budget would allow far more (216 x 430 at 300 dpi).
MAX_BATCH_LINES = 216


def batch_for(bytes_per_line: int) -> int:
    """Lines to request per READ, mirroring the vendor software."""
    if bytes_per_line <= 0:
        return MAX_BATCH_LINES
    fits = -(-READ_BUDGET_BYTES // bytes_per_line)   # round up, as the vendor does
    return max(1, min(MAX_BATCH_LINES, fits))


# Film types, for metering. Only the white-balance rule depends on these.
FILM_NEGATIVE = "negative"
FILM_POSITIVE = "positive"
FILM_KODACHROME = "kodachrome"
FILM_BW = "bw"
FILM_TYPES = (FILM_NEGATIVE, FILM_POSITIVE, FILM_KODACHROME, FILM_BW)

#: Each film's process, as a delivered file's name says it -- Stefan's
#: choice, 2026-10-04, so a folder of scans says at a glance which are colour
#: negative, slide or black and white.
FILM_PROCESS = {FILM_NEGATIVE: "c41", FILM_POSITIVE: "e6", FILM_BW: "bw",
                FILM_KODACHROME: "k14"}


def film_process(film: str | None) -> str:
    """``c41``, ``e6``, ``bw`` or ``k14`` for a film type; "" for none or one
    this driver does not know, so a name never claims a process it was not
    told."""
    return FILM_PROCESS.get(film or "", "")


# How a roll is metered. See DirectScanner.scan_roll.
METER_EACH = "each"
METER_ONCE = "once"
METER_NONE = "none"
#: The window's meter box and `tools/scan_roll.py`'s own flag offer these
#: three and no more.
METER_MODES = (METER_EACH, METER_ONCE, METER_NONE)
#: The roll is scanned at the exposure the contact sheet decided, the same for
#: every frame: no metering probes, the scales and blue's gain written as
#: given (`DirectScanner.scan_roll`'s ``exposure_scale``). Kept out of
#: `METER_MODES`: it needs the sheet's sliders, or `scan_roll`'s
#: ``--exposure-scale``, and has no meaning without them.
METER_FIXED = "fixed"
ROLL_METER_MODES = METER_MODES + (METER_FIXED,)


def locks_white_balance(film: str) -> bool:
    """Whether metering must move the visible channels together.

    A colour negative's orange mask sits over the whole frame. Metering the
    channels as one group leaves it there to be quantised through, and the blue
    record ends up in a fraction of the range it could have had -- so a negative
    is metered per channel, which takes the mask off before the ADC instead of
    after it.

    A slide and a Kodachrome keep their balance: their cast *is* the picture,
    and stretching each channel to the same target on its own takes it off.

    **Black and white is metered per channel too**, which this used to get
    wrong by grouping it with the slides. Silver halide has no dye layers, so
    there is no colour record to protect -- what looks like a cast is the film
    base plus the sensor's own response, and holding the channels together to
    preserve it costs real exposure. Red's base exposure is 9604 against 6506
    for the other two, so red's ceiling is x6.82 where theirs is x10.07; on a
    B&W frame red is also the least sensitive per count, so it binds and drags
    green and blue down with it.

    Measured on one frame, 900 dpi, two repeats at each setting so the random
    part could be separated from the grain:

    ==========  ==============  ==============  =========================
    channel     locked level    unlocked        random noise per signal
    ==========  ==============  ==============  =========================
    red         59.1%           59.4%           -2.2%
    green       60.5%           87.0%           **-16.8%**
    blue        67.8%           85.9%           **-11.0%**
    ==========  ==============  ==============  =========================

    Red is at its ceiling either way, so unlocking costs it nothing and buys
    green and blue about half a stop each.

    Note this diverges from `nkscan`, which groups monochrome with the slides
    and locks it. That is right for its hardware and not for ours: a Coolscan's
    exposure register is 26 bits wide with no channel that runs out, so locking
    costs it nothing. Here red's ceiling is a hard rail the lock propagates to
    the other two.

    Note what this scanner can actually deliver on the negative side. Blue sits
    near the top of the 16-bit exposure timer before any film is loaded -- the
    lamp is weak there and the blue filter passes little -- so there is only
    about x1.2 of exposure left to give it. The mask can be taken off red and
    green; on blue the hardware has almost nothing left. See
    :meth:`DirectScanner.auto_exposure`, which reports when it hits that.
    """
    if film not in FILM_TYPES:
        raise ValueError(f"unknown film type {film!r}; expected one of {FILM_TYPES}")
    return film in (FILM_POSITIVE, FILM_KODACHROME)


#: Film whose dye or grain absorbs infrared, so an infrared pass reads the
#: picture instead of what is lying on top of it.
#:
#: * **Silver-halide black and white.** The grain blocks infrared exactly as
#:   dust does. Measured here on one B&W frame: the infrared plane correlated
#:   **+0.97 with green** -- a fourth copy of the image, bought for the ~212 s
#:   infrared floor.
#: * **Kodachrome.** Its cyan layer absorbs infrared, which is why no scanner's
#:   dust removal has ever worked on it. This is the one every vendor documents
#:   and every vendor still lets you switch on.
#:
#: The exception, and the reason this is keyed on film type rather than guessed
#: from the image: **chromogenic black and white** -- XP2, BW400CN, anything
#: developed C-41 -- is dye-based and cleans properly. It is not `FILM_BW` here;
#: it is a colour negative that happens to look grey, and should be scanned as
#: one.
INFRARED_IS_BLIND_TO = (FILM_BW, FILM_KODACHROME)


def supports_infrared(film: str) -> bool:
    """Whether an infrared pass on this film would tell you anything.

    False does not mean the scanner refuses -- it will happily take the pass,
    spend its ~212 s floor and hand back a plane holding the photograph. It
    means the plane is worthless for what infrared is for.
    """
    if film not in FILM_TYPES:
        raise ValueError(f"unknown film type {film!r}; expected one of {FILM_TYPES}")
    return film not in INFRARED_IS_BLIND_TO


# Slide / autofeed transport actions
SLIDE_NEXT = 0x04
SLIDE_PREV = 0x05
SLIDE_INIT = 0x10
SLIDE_RELOAD = 0x40

#: Scanner coordinates are in units of 1/7200 inch.
COORD_PER_INCH = 7200
MM_PER_INCH = 25.4


# --- the transport's own unit -----------------------------------------------
#
# **Millimetres are prohibited in anything an operator reads, and in anything
# kept** -- Stefan's instruction, recorded in CLAUDE.md, and since 2026-10-13
# (stored-mm) in every record written too: a position, a hold, an aim is
# stored as `*_units`, and a file from before that which holds `*_mm` is read
# through `framing.units_of` and never rewritten. A sub-frame distance is a
# number of *param units*, where one unit is what a single increment of the
# `SLIDE` param byte adds. The transport has never moved a millimetre in its
# life; it executes a command with a parameter, and every millimetre in this
# code is a conversion away from what the hardware did.
#
# Units are on **the hold's scale**: a millimetre of the aperture over
# `MM_PER_UNIT`, the scale `framing.measure_shift` verifies a move in and
# `DirectScanner.nudge_units` sends one by. The frame-edge geometry was measured on
# another, `framing.COLUMNS_PER_UNIT`, 0.2% apart; `framing` bridges the two
# through columns and says which scale each number is on.
#
# This lives here, in the leaf both `direct` and `framing` import, so the
# conversion exists **once**. Nineteen separate f-strings formatting their own
# distances is exactly how a display and a mover drift apart.
#
# The numbers are `docs/protocol.md` section 5's law, measured on the
# hardware: `distance = param + 1.84 units`, one unit being 0.1057 mm. (Section
# 11's first fit, `0.1057 mm x param + 0.1662 mm`, put the second term at 1.57
# units; 1.84 replaced it, see `COMMAND_UNITS`.) Two things follow that are
# easy to get wrong:
#
#   * The second term is paid **once per command**, not per unit, which is why
#     ten small commands travel 2.40x as far as one large one for the same
#     param total.
#   * It is a motion ramp rather than a fixed offset in the step count.
#     Measured 2026-09-22 (`verify_protocol.py` stage 14): `param 0` is
#     accepted and moves nothing, five sends, 0.00 px every time. Firmware does
#     not execute `param + K` steps, or param 0 would have travelled K -- so
#     `param 1` is genuinely the smallest move that exists.
#
# `framing.COMMAND_COST` carries the same 1.84, so the mover and the framing
# describe one command with one number. **Display code must use the numbers
# here**, because these are the law the mover obeys (`param_for_units` ->
# `nudge_units`); a caption derived from any other would print a distance
# the film does not travel.

#: One increment of the SLIDE param, in millimetres.
MM_PER_UNIT = 0.1057

#: What issuing a command costs before any param applies -- the ramp, in param
#: units, which is the form it was measured in and the form a log reads.
#:
#: 1.84 and not the 1.572 this driver carried until 2026-09-22. That older
#: number came from a fit over params 3-12 in one session; 1.84 came from three
#: legs of equal param total over ten, five and one commands, where ten small
#: commands travelled 2.40x as far as one large one -- a composition, which
#: cannot be a fitting artefact the way an intercept can.
#:
#: Stage 15 measured it again the same day with one estimator and repeats per
#: rung and got 1.948 over twelve confident steps, which corroborates 1.84 and
#: rules out 1.572 outright. 1.84 is kept because it is the value `framing`
#: already carried, so the two modules now describe one command with one
#: number instead of two.
COMMAND_UNITS = 1.84

#: The ramp in millimetres. Kept for one job only: `DirectScanner.
#: param_for_units` rounds through the expression the mover used when it
#: worked in millimetres, so that every distance becomes the param it always
#: became (see there for the nineteen typed values a simpler expression moves).
MM_PER_COMMAND = MM_PER_UNIT * COMMAND_UNITS

#: The slack a change of direction takes up before the film follows, in
#: units. `docs/protocol.md` section 11, the fine forward series: straight
#: after a command that had moved the film the other way, `00 01 00 04`
#: delivered 0.4 and 1.8 units on its first two sends where the next three
#: settled at 3.0 -- 3.9 units gone into the gear train (the section keeps
#: the millimetres it was measured in, 0.040, 0.186 and 0.317). The same
#: section's ladder lost more, about 9 units over its first rungs after
#: three throwaway steps, but not as one clean take-up; this is the reversal
#: that was. The driver pays nothing for it in advance -- its hold loop
#: measures where each move landed -- so the demo's pretend transport is
#: what reads it, and has it from here rather than from a figure of its own.
BACKLASH_UNITS = 3.9


def to_units(millimetres: float) -> float:
    """A millimetre distance from a record written before 2026-10-13, in units.

    For reading old files and nothing else. Every distance this driver
    computes, passes or stores is in units already; the formatters that took
    millimetres (`units`, `say_units`, `say_command`) are gone, so a call left
    over fails where it stands rather than printing a number 9.46 times too
    large. A record is read through `framing.units_of`, which calls this.
    """
    return float(millimetres) / MM_PER_UNIT


def units_for_param(param: int) -> float:
    """How far one command at this param actually travels, in units.

    Not `param`: a command pays the ramp first, so `param 1` travels 2.84.
    """
    return float(param) + COMMAND_UNITS


def say(units: float, *, signed: bool = True) -> str:
    """A distance in units, for a person to read."""
    value = float(units)
    return f"{value:+.1f} units" if signed else f"{abs(value):.1f} units"


def say_step(units: float, param: int | None = None) -> str:
    """What a single command does, for a log line or a preview.

    Naming the param as well as the distance matters because the param is what
    goes on the wire, and because a caller that clamped can show the two
    disagreeing rather than quietly reporting what it asked for. With no
    param, the one this distance rounds to -- uncapped, as it always was here:
    the cap is the mover's, and a preview past it says so in its own words.
    """
    if param is None:
        param = max(1, round((abs(float(units)) * MM_PER_UNIT - MM_PER_COMMAND)
                             / MM_PER_UNIT))
    delivered = units_for_param(param)
    if units < 0:
        delivered = -delivered
    return f"param {param}, {say(delivered)}"


def _is_unity(scale: float | Sequence[float]) -> bool:
    """Whether an exposure scale asks for no change at all.

    A per-channel scale is a list, and ``[1.0, 1.0, 1.0] != 1.0`` is always
    True, so comparing against the number alone reported every metered scan as
    rescaled.
    """
    if isinstance(scale, (int, float)):
        return float(scale) == 1.0
    return all(float(v) == 1.0 for v in scale)


def _cmd(opcode: int, size: int) -> bytes:
    """Build a 6-byte command; size goes big-endian into bytes 3-4."""
    return bytes([opcode, 0, 0, (size >> 8) & 0xFF, size & 0xFF, 0])


class CalibrationRequired(RuntimeError):
    """The scanner insists on calibrating and will not start the scan."""


class NoMediaLoaded(RuntimeError):
    """No film is loaded in the transport."""


class ScanReadError(RuntimeError):
    """The scanner refused a read of image data."""


class ShadingUnavailable(RuntimeError):
    """A pass asked for shading correction and none could be established.

    Raised rather than returning raw pixels: the scanner never corrects its
    own output, so a silent fallback here is a silent uncorrected scan. Retry
    with ``shading=False`` to accept raw pixels deliberately, or investigate
    why calibrating did not produce a wide enough reference.
    """


class DeviceSuspect(RuntimeError):
    """A pass stopped part way through, so the scanner may still be mid-scan.

    Raised by every command that would drive the device -- a scan, a
    calibration, a film move -- once a pass has been abandoned mid-read. The
    documented recovery from an abandoned read is a power cycle, and nothing
    sent after one has ever been seen to bring the device back; what it has
    done is turn one lost frame into a roll that kept advancing film and
    starting scans into a device that was no longer listening.
    """


class StoppedBeforePass(Exception):
    """A pass was asked to stop, and stopped before it started.

    Raised by `DirectScanner.scan` given ``should_stop`` when that says so
    between metering and the pass: the probes are done, and nothing of the
    pass itself has been sent, so stopping here abandons nothing.
    """


class EndOfData(ScanReadError):
    """The scanner has no more scan lines to give.

    Reported as ILLEGAL REQUEST / ASC 0x20 once a scan is exhausted, which is
    indistinguishable by sense alone from a genuinely invalid command -- so it
    is only treated as end-of-data mid-read.
    """


_SENSE_KEYS = {
    0x00: "no sense",
    0x02: "not ready",
    0x03: "medium error",
    0x04: "hardware error",
    0x05: "illegal request",
    0x06: "unit attention",
    0x0B: "aborted command",
}

# Vendor-specific codes. pieusb_usb.c only decodes these under UNIT ATTENTION;
# every other sense key falls through to a generic message there, so they are
# keyed that way here rather than applied to all keys.
_UNIT_ATTENTION_CODES = {
    (0x1A, 0x00): "invalid field in parameter list",
    (0x20, 0x00): "invalid command operation code",
    (0x82, 0x00): "calibration disable not granted",
    (0x00, 0x06): "I/O process terminated",
    (0x26, 0x82): "MODE SELECT invalid: resolution too high",
    (0x26, 0x83): "MODE SELECT invalid: select only one colour",
}

# Standard SCSI additional sense codes, used for every other key.
_ASC = {
    (0x00, 0x00): "no additional sense",
    (0x1A, 0x00): "parameter list length error",
    (0x20, 0x00): "invalid command operation code",
    (0x24, 0x00): "invalid field in CDB",
    (0x25, 0x00): "logical unit not supported",
    (0x26, 0x00): "invalid field in parameter list",
    (0x29, 0x00): "power on or bus device reset occurred",
    (0x2C, 0x00): "command sequence error",
    (0x3D, 0x00): "invalid bits in identify message",
}


#: ASC reported once a scan is exhausted. Indistinguishable by sense alone from
#: a genuinely invalid command, so it only means end-of-data mid-read.
ASC_END_OF_DATA = 0x20

#: ASC the scanner reports while it is still becoming ready.
ASC_NOT_READY = 0x04


@dataclass(frozen=True)
class Sense:
    """A parsed REQUEST SENSE response.

    Exists so a caller can ask what the scanner said instead of matching
    substrings in a log line. A read that ran out of scan lines and a read
    refused for any other reason both arrive as CHECK CONDITION, and only the
    ASC separates them.
    """

    key: int
    code: int
    qualifier: int
    #: Why the sense could not be read, when it could not be.
    problem: str | None = None

    @classmethod
    def parse(cls, info: bytes) -> "Sense":
        if len(info) < 14:
            return cls.unreadable(f"{len(info)} bytes, expected 14")
        return cls(key=info[2] & 0x0F, code=info[12], qualifier=info[13])

    @classmethod
    def unreadable(cls, problem: str) -> "Sense":
        return cls(key=0, code=0, qualifier=0, problem=problem)

    @property
    def readable(self) -> bool:
        return self.problem is None

    @property
    def end_of_data(self) -> bool:
        """The scan is exhausted -- only meaningful mid-read."""
        return self.readable and self.code == ASC_END_OF_DATA

    @property
    def not_ready(self) -> bool:
        return self.readable and self.code == ASC_NOT_READY

    def __str__(self) -> str:
        if not self.readable:
            return f"(sense unavailable: {self.problem})"
        return (
            f"key={self.key:#04x} code={self.code:#04x} "
            f"qual={self.qualifier:#04x} "
            f"-- {describe_sense(self.key, self.code, self.qualifier)}"
        )


def describe_sense(key: int, code: int, qualifier: int) -> str:
    name = _SENSE_KEYS.get(key, f"key {key:#04x}")
    if key == 0x06:
        detail = _UNIT_ATTENTION_CODES.get((code, qualifier))
    else:
        detail = _ASC.get((code, qualifier))
    return f"{name}: {detail}" if detail else name


@dataclass
class Inquiry:
    vendor: str
    product: str
    model: int
    firmware: str
    max_resolution: int
    ccd_width: int
    ccd_length: int
    filters: int
    depths: int
    formats: int
    optional_devices: int
    frame: tuple[int, int, int, int]
    preview_resolution: int
    #: The whole reply, as hex. The fields above are read at the offsets
    #: `pieusb` assumes, and most of the ~120 bytes are read by nothing; an
    #: entry recorded only these could not be re-read if an offset turned
    #: out wrong, or a skipped byte turned out to matter -- a firmware
    #: sub-revision, say. Every entry's `device` record carries it.
    raw_hex: str = ""

    @property
    def has_infrared(self) -> bool:
        return bool(self.filters & 0x10)

    @property
    def has_adf(self) -> bool:
        return bool(self.optional_devices & 0x01)

    @property
    def supports_16bit(self) -> bool:
        return bool(self.depths & DEPTH_16)

    def describe(self) -> str:
        return (
            f"{self.vendor} {self.product} (model {self.model:#06x}, "
            f"fw {self.firmware})\n"
            f"  optical resolution : {self.max_resolution} dpi\n"
            f"  CCD                : {self.ccd_width} x {self.ccd_length} px\n"
            f"  infrared channel   : {'yes' if self.has_infrared else 'no'}\n"
            f"  16-bit             : {'yes' if self.supports_16bit else 'no'}\n"
            f"  ADF / autofeed     : {'yes' if self.has_adf else 'no'}\n"
            f"  preview resolution : {self.preview_resolution} dpi\n"
            f"  scan frame         : {self.frame}"
        )


@dataclass
class ScanParameters:
    width: int           # pixels per line
    lines: int           # total lines in the scan
    bytes_per_line: int
    filter_offset1: int
    filter_offset2: int
    available_lines: int  # lines ready to read right now


#: "Media present" in the state byte. On this scanner it does track the film:
#: measured 2026-09-04, one variable changed, 0x0d with the transport empty and
#: 0x4d with a strip loaded.
#:
#: It is still never used to block a scan, because it is not dependable. The bit
#: is clear in all 155 READ_STATE responses of the vendor power-on capture, whose
#: state byte reads 0x1d idle and 0x9d scanning, and it has previously read clear
#: with film demonstrably loaded. A set bit is evidence; a clear one is not.
#: Only the person at the scanner can actually see the transport -- ask them.
MEDIA_PRESENT = 0x40


@dataclass
class State:
    button: bool
    warming_up: bool
    scanning: int
    #: Byte 8. Named for what it was first taken to be; measured, it is the
    #: media flag -- 1 with an empty transport, 0 with film. See
    #: :attr:`media_loaded`.
    busy: int
    #: Where the transport has the film, counting from 0. This is the one
    #: trustworthy signal that an advance has happened -- see
    #: :meth:`DirectScanner.advance`.
    position: int = 0
    #: The whole 13-byte response. Byte 6 bit 7 and byte 11 were set before
    #: every pass CyberView got back bottom-up and clear before every other,
    #: 80 of 80 across the captures -- the carriage waiting at the far end.
    #: Kept so that can be checked on this driver's own passes; nothing here
    #: decides on it.
    raw: bytes = b""

    @property
    def carriage_far(self) -> bool | None:
        """Byte 6 bit 7, which the captures tie to the carriage at the far end."""
        return bool(self.raw[6] & 0x80) if len(self.raw) > 6 else None

    @property
    def media_loaded(self) -> bool:
        """Whether film is in the transport. Byte 8, and it is inverted.

        Measured with one variable changed -- a strip going in -- byte 8 read 1
        empty and 0 loaded. The captures cannot corroborate that, and that is the
        point: all 737 of their READ STATE responses hold 0, because every
        capture was taken with film loaded. An empty transport is the condition
        they never contained.

        This used to read ``scanning & MEDIA_PRESENT``, byte 6, and could not be
        believed: in the same reading that byte said 0x1d, i.e. no film, with a
        strip demonstrably in the transport. Byte 6 is left alone as
        :attr:`scanning` because other bits in it are meaningful.
        """
        return not self.no_media

    @property
    def no_media(self) -> bool:
        """Byte 8 raised: the transport is empty."""
        return bool(self.busy)


@dataclass
class Settings:
    """Per-channel exposure, gain and offset, in R, G, B, I order."""

    exposure: list[int]
    gain: list[int]
    offset: list[int]
    light: int = 4
    extra_entries: int = 0
    double_times: int = 0

    def scaled(self, factor: float | Sequence[float]) -> Settings:
        """Copy with exposure multiplied, clamped to the 16-bit field.

        ``factor`` may be one number for every channel, or one per channel in
        R, G, B, I order -- the channels need very different exposures, most
        obviously blue, which saturates far sooner than the rest with no film
        in the transport.

        Always a new object, including at a factor of 1.0. Returning self there
        aliases the caller's settings to the device's, so a later edit to one
        silently moves the other.
        """
        if isinstance(factor, (int, float)):
            factors = [float(factor)] * len(self.exposure)
        else:
            factors = list(factor)
            factors += [1.0] * (len(self.exposure) - len(factors))
        return Settings(
            exposure=[
                int(max(100, min(65535, round(e * f))))
                for e, f in zip(self.exposure, factors)
            ],
            gain=list(self.gain),
            offset=list(self.offset),
            light=self.light,
            extra_entries=self.extra_entries,
            double_times=self.double_times,
        )

    def describe(self) -> str:
        return (
            f"exposure={'-'.join(map(str, self.exposure))} "
            f"gain={'-'.join(map(str, self.gain))} "
            f"offset={'-'.join(map(str, self.offset))} light={self.light}"
        )
