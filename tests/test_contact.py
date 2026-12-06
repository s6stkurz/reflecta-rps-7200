"""The contact sheet's arithmetic: one exposure for a roll, predicted, judged
and drawn -- all of it without a window or a device.

What these hold is the part a person cannot see from the sheet: that the
default exposure is what each rule says, that it is *metering's* arithmetic
and not a copy of it, that the sliders move the right way on each kind of
film, that a slider moves every frame alike, and that a red mark is where --
and only where -- the verdict says.
"""

import numpy as np
import pytest

from conftest import settings
from rps7200 import contact
from rps7200.direct import (
    BLUE_EXPOSURE_FLOOR,
    BLUE_GAIN_DEVICE,
    EXPOSURE_TARGET,
    FILM_BW,
    FILM_KODACHROME,
    FILM_NEGATIVE,
    FILM_POSITIVE,
    DirectScanner,
    blue_gain_response,
    blue_rgbi_headroom,
    exposure_ceiling,
)

BASE = DirectScanner.BASE_EXPOSURE


def picture(levels, side=60):
    """A prescan whose 99.5th percentile is ``levels`` per channel: a ramp,
    so every value from dark to the peak is there, shuffled so that the
    metering slice's inset takes an even share of it. Floats in 0..1."""
    ramp = np.linspace(0.0, 1.0, side * side)
    np.random.default_rng(7).shuffle(ramp)
    ramp = ramp.reshape(side, side)
    peak = np.asarray(levels, dtype=np.float64) / 0.995
    return ramp[..., None] * peak


def stats_of(levels, taken=(1.0, 1.0, 1.0)):
    return contact.frame_stats(picture(levels), taken)


# -- reading a prescan --------------------------------------------------------


def test_the_level_is_metering_s_percentile_of_the_slice():
    stats = stats_of((0.2, 0.3, 0.1))
    assert stats.levels == pytest.approx((0.2, 0.3, 0.1), abs=0.01)


def test_an_8_bit_array_is_read_by_its_own_top():
    image = np.full((20, 20, 3), 51, dtype=np.uint8)          # 0.2 of 255
    assert contact.frame_stats(image).levels == pytest.approx((0.2,) * 3)
    wide = np.full((20, 20, 3), 13107, dtype=np.uint16)       # 0.2 of 65535
    assert contact.frame_stats(wide).levels == pytest.approx((0.2,) * 3)


def test_the_clipped_fraction_at_any_exposure_is_a_lookup():
    stats = stats_of((0.4, 0.4, 0.4))
    for factor in (0.5, 1.0, 2.0, 2.4, 3.0):
        brute = float(np.mean(stats.values[0] * factor >= contact.RAIL))
        assert stats.clipped(0, factor) == pytest.approx(brute, abs=1e-9)
    assert stats.clipped(0, 1.0) == 0.0
    assert stats.clipped(0, 3.0) > contact.OVER_CLIPPED


def test_a_prescan_taken_at_another_scale_predicts_from_that_scale():
    """The same film seen at x2 reads twice as high; predicting x4 from it is
    a factor of two, and the same answer as from the x1 picture."""
    at_one = stats_of((0.2, 0.2, 0.2))
    at_two = stats_of((0.4, 0.4, 0.4), taken=(2.0, 2.0, 2.0))
    assert at_two.level(0, 4.0 / 2.0) == pytest.approx(at_one.level(0, 4.0),
                                                       abs=0.01)


def test_a_picture_with_no_range_is_read_without_dividing_by_zero():
    flat = np.zeros((30, 30, 3), dtype=np.uint8)
    stats = contact.frame_stats(flat)
    assert stats.levels == (0.0, 0.0, 0.0)
    assert stats.clipped(0, 100.0) == 0.0
    scales = contact.metered(stats, FILM_NEGATIVE, False)
    assert all(np.isfinite(scales))
    cuts = contact.display_cuts([stats], contact.scan_scales(
        scales, contact.Common(), FILM_NEGATIVE, False))
    assert np.all(cuts[:, 1] > cuts[:, 0])
    exposure = contact.scan_scales(scales, contact.Common(), FILM_NEGATIVE,
                                   False)
    image = contact.render(contact.to_base(flat), exposure, cuts, True,
                           contact.judge(stats, exposure))
    assert image.dtype == np.uint8 and np.isfinite(image).all()


def test_to_base_divides_by_the_scale_taken_and_can_shrink():
    image = np.full((40, 60, 3), 0.4)
    base = contact.to_base(image, (2.0, 2.0, 2.0))
    assert base == pytest.approx(0.2)
    small = contact.to_base(image, max_side=20)
    assert max(small.shape[:2]) <= 20 and small.shape[2] == 3


# -- the default exposure, by rule -------------------------------------------

#: Dim to bright, all well inside the timer's ceilings: metered scales of
#: 0.8 / level, so 5.33, 4.0, 2.67, 2.0, 1.6.
SPREAD = (0.15, 0.20, 0.30, 0.40, 0.50)


def spread_stats(levels=SPREAD):
    return [stats_of((v, v, v)) for v in levels]


def test_median_takes_the_middle_frame_in_log_space():
    stats = spread_stats()
    got = contact.default_scales(stats, FILM_NEGATIVE, False, "median")
    assert got[0] == pytest.approx(0.8 / 0.30, rel=0.02)


def test_mean_is_the_geometric_mean_in_log_space():
    stats = spread_stats()
    got = contact.default_scales(stats, FILM_NEGATIVE, False, "mean")
    expected = float(np.exp(np.mean(np.log([0.8 / v for v in SPREAD]))))
    assert got[1] == pytest.approx(expected, rel=0.02)


def test_median_and_mean_differ_on_a_skewed_set():
    skewed = spread_stats((0.30, 0.30, 0.30, 0.30, 0.05))
    median = contact.default_scales(skewed, FILM_NEGATIVE, False, "median")
    mean = contact.default_scales(skewed, FILM_NEGATIVE, False, "mean")
    assert median[1] == pytest.approx(0.8 / 0.30, rel=0.02)
    assert mean[1] > median[1] * 1.15


def test_none_clip_is_the_exposure_of_the_frame_nearest_the_rail():
    got = contact.default_scales(spread_stats(), FILM_NEGATIVE, False,
                                 "none clip")
    assert got[0] == pytest.approx(0.8 / 0.50, rel=0.02)


def test_none_clip_marks_no_frame_over_and_median_does():
    stats = spread_stats((0.15, 0.2, 0.3, 0.4, 0.8))
    verdicts = {}
    for rule in contact.RULES:
        default = contact.default_scales(stats, FILM_NEGATIVE, False, rule)
        exposure = contact.scan_scales(default, contact.Common(rule=rule),
                                       FILM_NEGATIVE, False)
        verdicts[rule] = [contact.judge(s, exposure).over for s in stats]
    assert not any(verdicts["none clip"])
    assert any(verdicts["median"])


def test_an_unknown_rule_and_an_empty_roll_are_refused_in_words():
    with pytest.raises(ValueError, match="unknown rule"):
        contact.default_scales(spread_stats(), FILM_NEGATIVE, False, "best")
    with pytest.raises(ValueError, match="no frames"):
        contact.default_scales([], FILM_NEGATIVE, False, "median")


@pytest.mark.parametrize("film", [FILM_POSITIVE, FILM_KODACHROME])
@pytest.mark.parametrize("rule", contact.RULES)
def test_a_locked_film_keeps_its_channels_together(film, rule):
    """Each frame has its own cast; the roll's exposure may not take it off."""
    stats = [stats_of((0.5, 0.3, 0.2)), stats_of((0.35, 0.45, 0.25)),
             stats_of((0.2, 0.25, 0.4))]
    got = contact.default_scales(stats, film, False, rule)
    assert got[0] == got[1] == got[2]
    with_infrared = contact.default_scales(stats, film, True, rule)
    assert with_infrared[0] == with_infrared[1]
    assert with_infrared[2] == pytest.approx(
        with_infrared[1] / blue_rgbi_headroom(film), rel=1e-9)


def test_a_negative_is_metered_per_channel():
    got = contact.default_scales([stats_of((0.5, 0.3, 0.2))], FILM_NEGATIVE,
                                 False, "median")
    assert got[0] < got[1] < got[2]


# -- metering's arithmetic is shared, not copied ------------------------------


class ReadingScanner(DirectScanner):
    """A scanner whose probe is a flat picture of a fixed transmission, so
    `auto_exposure` meters from exactly the reading the sheet is given."""

    def __init__(self, transmission, base):
        self.verbose = False
        self._settings = settings(*base)
        self.transmission = transmission

    def get_gain_offset(self):
        return self._settings

    def set_gain_offset(self, s, infrared=False):
        self._settings = s

    def scan(self, resolution=300, infrared=False, exposure_scale=1.0, **kw):
        used = self._settings.scaled(exposure_scale)
        level = [min(1.0, used.exposure[c] / 65535.0 * self.transmission[c])
                 for c in range(3)]
        return (np.full((8, 8, 3), 0.0) + np.array(level) * 65535
                ).astype(np.uint16), {}


@pytest.mark.parametrize("film, infrared, transmission, base", [
    # a negative: blue meets the timer's ceiling
    (FILM_NEGATIVE, False, (0.20, 0.10, 0.06), (9604, 6506, 6506)),
    # the same read for an RGBI pass: blue held back by its headroom
    (FILM_NEGATIVE, True, (0.20, 0.10, 0.06), (9604, 6506, 6506)),
    # a slide, locked, with its blue pulled down to the floor
    (FILM_POSITIVE, True, (0.9, 0.8, 0.7), (9604, 6506, 6506)),
    (FILM_KODACHROME, False, (0.5, 0.4, 0.3), (9604, 6506, 6506)),
    # black and white, whose green and blue stop at the cap
    (FILM_BW, False, (0.12, 0.05, 0.05), (9604, 6506, 6506)),
    # a locked film whose red meets the timer: the group is held back
    (FILM_POSITIVE, False, (0.04, 0.5, 0.5), (9604, 6506, 6506)),
])
def test_the_roll_settles_where_auto_exposure_does_on_the_same_reading(
        film, infrared, transmission, base):
    scanner = ReadingScanner(transmission, base)
    reading = scanner.scan(exposure_scale=1.0)[0]
    stats = contact.frame_stats(reading)

    got = scanner.auto_exposure(film=film, infrared=infrared, rounds=2)
    gain = scanner.get_gain_offset().gain
    mine = contact.scan_scales(
        contact.metered(stats, film, infrared, base_exposure=base),
        contact.Common(), film, infrared,
        base_exposure=base, base_gain=gain[2])

    assert list(mine.scales) == pytest.approx(got[:3], rel=1e-6)
    assert scanner.last_metering["blue_gain"] == mine.blue_gain
    assert [bool(v) for v in scanner.last_metering["limited"][:3]] == [
        v in ("timer", "cap") for v in mine.limited]


def test_the_ceilings_the_floor_and_the_cap_are_metering_s_own():
    # Blue meets the timer on a negative.
    low_blue = stats_of((0.3, 0.3, 0.02))
    default = contact.metered(low_blue, FILM_NEGATIVE, False)
    assert default[2] == pytest.approx(exposure_ceiling(
        FILM_NEGATIVE, 2, BASE[2]))
    exposure = contact.scan_scales(default, contact.Common(), FILM_NEGATIVE,
                                   False)
    assert exposure.limited == ("", "", "timer")

    # Black and white's green and blue stop at the cap, red at the timer.
    thin = stats_of((0.05, 0.05, 0.05))
    bw = contact.scan_scales(contact.metered(thin, FILM_BW, False),
                             contact.Common(), FILM_BW, False)
    assert bw.limited == ("timer", "cap", "cap")
    assert bw.counts[1] == 62000 and bw.counts[2] == 55600

    # A bright slide's blue wants less than the scanner gives: floor and gain.
    bright = stats_of((0.6, 0.6, 0.6))
    slide = contact.scan_scales(
        contact.metered(bright, FILM_POSITIVE, True), contact.Common(),
        FILM_POSITIVE, True)
    assert slide.limited[2] == "floor"
    assert slide.counts[2] == pytest.approx(BLUE_EXPOSURE_FLOOR, abs=1)
    assert slide.blue_gain is not None and slide.blue_gain < BLUE_GAIN_DEVICE
    assert slide.blue_gain_factor == pytest.approx(
        blue_gain_response(slide.blue_gain) / blue_gain_response(
            BLUE_GAIN_DEVICE))


def test_a_locked_film_held_by_a_ceiling_is_held_as_a_group():
    stats = stats_of((0.04, 0.04, 0.04))                  # wants x20 of all
    default = contact.metered(stats, FILM_POSITIVE, False)
    assert default[0] == default[1] == default[2]
    # Metering held it already, at the tightest ceiling; a slider that asks
    # for more is held the same way, as a group, not channel by channel.
    exposure = contact.scan_scales(default, contact.Common(overall=1.0),
                                   FILM_POSITIVE, False)
    assert exposure.held < 1.0
    assert exposure.scales[0] == exposure.scales[1] == exposure.scales[2]
    assert exposure.limited[0] == "timer"


# -- the sliders ---------------------------------------------------------------


def test_print_signs():
    assert contact.print_sign(FILM_NEGATIVE) == -1
    assert contact.print_sign(FILM_BW) == -1
    assert contact.print_sign(FILM_POSITIVE) == 1
    assert contact.print_sign(FILM_KODACHROME) == 1
    with pytest.raises(ValueError, match="unknown film"):
        contact.print_sign("polaroid")


def test_a_brighter_print_is_less_exposure_on_a_negative_and_more_on_a_slide():
    default = (2.0, 2.0, 2.0)
    common = contact.Common(overall=1.0, channels=(0.5, 0.0, -0.5))
    neg = contact.scan_scales(default, common, FILM_NEGATIVE, False)
    pos = contact.scan_scales(default, common, FILM_POSITIVE, False)
    assert neg.wanted == pytest.approx(
        (2 * 2 ** -1.5, 2 * 2 ** -1.0, 2 * 2 ** -0.5))
    assert pos.wanted == pytest.approx(
        (2 * 2 ** 1.5, 2 * 2 ** 1.0, 2 * 2 ** 0.5))
    # Redder is a negative's red *less* exposed, and a slide's more.
    assert neg.scales[0] < neg.scales[1] < neg.scales[2]
    assert pos.scales[0] > pos.scales[1] > pos.scales[2]


def test_the_default_is_untouched_at_zero():
    exposure = contact.scan_scales((2.0, 3.0, 4.0), contact.Common(),
                                   FILM_NEGATIVE, False)
    assert exposure.scales == pytest.approx((2.0, 3.0, 4.0))
    assert exposure.counts == tuple(round(b * s) for b, s in
                                    zip(BASE[:3], (2.0, 3.0, 4.0)))


def test_blue_is_judged_as_the_rgbi_pass_will_hold_it():
    """Metered for RGBI, blue lands on its own lower target in the RGB probe;
    the scan holds it `blue_rgbi_headroom` times brighter, at the target."""
    stats = stats_of((0.3, 0.3, 0.15))
    default = contact.metered(stats, FILM_NEGATIVE, True)
    exposure = contact.scan_scales(default, contact.Common(), FILM_NEGATIVE,
                                   True)
    assert exposure.blue_ratio == blue_rgbi_headroom(FILM_NEGATIVE)
    verdict = contact.judge(stats, exposure)
    assert verdict.levels[2] == pytest.approx(EXPOSURE_TARGET, abs=0.02)
    assert not verdict.under and not verdict.over


# -- the verdict ---------------------------------------------------------------


def test_over_is_more_than_half_a_percent_at_the_rail_in_any_channel():
    stats = stats_of((0.4, 0.4, 0.4))
    exposure = contact.scan_scales((2.4, 2.0, 2.0), contact.Common(),
                                   FILM_POSITIVE, False)      # red x2.4 -> 0.96
    assert not contact.judge(stats, exposure).over
    hot = contact.scan_scales((3.0, 2.0, 2.0), contact.Common(),
                              FILM_POSITIVE, False)
    verdict = contact.judge(stats, hot)
    assert verdict.over and verdict.clipped[0] > contact.OVER_CLIPPED
    assert any(r.startswith("clips:") and "red" in r for r in verdict.reasons)


def test_thin_is_a_channel_peaking_under_the_level_with_exposure_to_give():
    stats = stats_of((0.8, 0.8, 0.8))
    exposure = contact.scan_scales((0.4, 1.0, 1.0), contact.Common(),
                                   FILM_POSITIVE, False)
    verdict = contact.judge(stats, exposure)
    assert verdict.under and not verdict.over
    assert any(r.startswith("thin:") and "red" in r for r in verdict.reasons)
    assert verdict.levels[0] == pytest.approx(0.32, abs=0.01)


def test_a_blue_at_the_timer_s_top_is_capped_and_never_under():
    stats = stats_of((0.3, 0.3, 0.02))
    exposure = contact.scan_scales(
        contact.metered(stats, FILM_NEGATIVE, False), contact.Common(),
        FILM_NEGATIVE, False)
    verdict = contact.judge(stats, exposure)
    assert verdict.levels[2] < contact.UNDER_LEVEL
    assert verdict.capped == (False, False, True)
    assert not verdict.under
    assert "blue at the timer's top" in verdict.reasons
    # The same thin level in a channel that could be raised is under.
    thin_red = contact.judge(stats_of((0.02, 0.3, 0.3)),
                             contact.scan_scales((2.0, 2.0, 2.0),
                                                 contact.Common(),
                                                 FILM_NEGATIVE, False))
    assert thin_red.under and thin_red.capped == (False, False, False)


def test_a_cap_is_named_for_black_and_white():
    stats = stats_of((0.3, 0.02, 0.3))
    exposure = contact.scan_scales(
        contact.metered(stats, FILM_BW, False), contact.Common(),
        FILM_BW, False)
    verdict = contact.judge(stats, exposure)
    assert verdict.capped[1] and not verdict.under
    assert "green at black and white's cap" in verdict.reasons


def test_a_frame_that_is_fine_has_no_reasons_and_is_not_marked():
    stats = stats_of((0.5, 0.5, 0.5))
    exposure = contact.scan_scales(
        contact.metered(stats, FILM_NEGATIVE, False), contact.Common(),
        FILM_NEGATIVE, False)
    verdict = contact.judge(stats, exposure)
    assert verdict.reasons == () and not verdict.marked


# -- drawing -------------------------------------------------------------------

WIDE_CUTS = np.array([[-8.0, 0.0]] * 3)


def frame_at(level, shape=(24, 32)):
    rng = np.random.default_rng(3)
    return (level * (0.5 + rng.random(shape + (3,)))).astype(np.float32)


@pytest.mark.parametrize("film, invert", [(FILM_NEGATIVE, True),
                                          (FILM_POSITIVE, False)])
def test_a_slider_move_shifts_every_frame_by_the_same_amount(film, invert):
    """In log space an exposure change is a uniform shift, whatever is in the
    frame: that is what makes the sheet read like a print."""
    default = (2.0, 2.0, 2.0)
    frames = [frame_at(0.04), frame_at(0.1), frame_at(0.02)]
    before = contact.scan_scales(default, contact.Common(), film, False)
    after = contact.scan_scales(default, contact.Common(overall=0.5), film,
                                False)
    span = WIDE_CUTS[:, 1] - WIDE_CUTS[:, 0]
    # Half a stop in the print's direction is a brighter picture by half a
    # stop of the cut's span, on both: a negative's scan goes down and the
    # inversion turns it round.
    shift = 0.5 * 255.0 / span
    for frame in frames:
        a = contact.render(frame, before, WIDE_CUTS, invert).astype(float)
        b = contact.render(frame, after, WIDE_CUTS, invert).astype(float)
        assert (b - a) == pytest.approx(
            np.broadcast_to(shift, a.shape), abs=1.01)
    # And it is the same for every frame, not just correct for each.
    deltas = [(contact.render(f, after, WIDE_CUTS, invert).astype(float)
               - contact.render(f, before, WIDE_CUTS, invert).astype(float)
               ).mean() for f in frames]
    assert max(deltas) - min(deltas) < 0.5


def test_a_channel_slider_moves_only_its_channel():
    default = (2.0, 2.0, 2.0)
    frame = frame_at(0.05)
    a = contact.render(frame, contact.scan_scales(
        default, contact.Common(), FILM_NEGATIVE, False), WIDE_CUTS, True)
    b = contact.render(frame, contact.scan_scales(
        default, contact.Common(channels=(1.0, 0.0, 0.0)), FILM_NEGATIVE,
        False), WIDE_CUTS, True)
    assert (a[..., 1:] == b[..., 1:]).all()
    assert (b[..., 0] > a[..., 0]).all()                 # a redder print


def test_unmarked_frames_are_drawn_with_no_tint_at_all():
    frame = frame_at(0.05)
    exposure = contact.scan_scales((2.0,) * 3, contact.Common(),
                                   FILM_NEGATIVE, False)
    fine = contact.Verdict((0.5,) * 3, (0.0,) * 3, False, False,
                           (False,) * 3)
    plain = contact.render(frame, exposure, WIDE_CUTS, True)
    assert (contact.render(frame, exposure, WIDE_CUTS, True, fine)
            == plain).all()


def test_over_frames_are_washed_and_their_rail_pixels_painted_solid():
    """Judged on the predicted value, per channel: a pixel is at the rail when
    *its* channel, times that channel's response, reaches full scale."""
    frame = np.full((8, 8, 3), 0.3, dtype=np.float32)
    frame[0, 0] = (0.6, 0.3, 0.3)        # red x2 -> 1.2: at the rail
    frame[1, 1] = (0.3, 0.6, 0.3)        # green x1: 0.6, not
    frame[2, 2] = (0.3, 0.3, 0.9)        # blue x1.2: 1.08, at the rail
    exposure = contact.Exposure(
        film=FILM_POSITIVE, infrared=False, wanted=(2.0, 1.0, 1.2),
        scales=(2.0, 1.0, 1.2), counts=(0, 0, 0), limited=("", "", ""),
        held=1.0, blue_gain=None, blue_gain_factor=1.0, blue_gain_short=None,
        blue_ratio=1.0, response=(2.0, 1.0, 1.2))
    over = contact.Verdict((1.0, 0.3, 0.3), (0.02, 0.0, 0.0), True, False,
                           (False,) * 3)
    plain = contact.render(frame, exposure, WIDE_CUTS, False)
    marked = contact.render(frame, exposure, WIDE_CUTS, False, over)

    solid = (marked == np.array(contact.MARK_RGB)).all(axis=2)
    expected = np.zeros((8, 8), dtype=bool)
    expected[0, 0] = expected[2, 2] = True
    # Every rail pixel is painted; the neighbours of the one with a bright
    # green channel that is *not* at the rail are not.
    assert (solid == expected).all()
    # Elsewhere the picture is the plain one under the wash.
    wash = np.rint(plain * (1 - contact.TINT_ALPHA)
                   + np.array(contact.MARK_RGB) * contact.TINT_ALPHA)
    assert np.abs(marked[~expected].astype(int)
                  - wash.astype(int)[~expected]).max() <= 1


def test_an_under_frame_is_washed_with_no_solid_red():
    frame = np.full((6, 6, 3), 0.3, dtype=np.float32)
    frame[0, 0] = (0.6, 0.3, 0.3)                          # at the rail at x2
    exposure = contact.Exposure(
        film=FILM_POSITIVE, infrared=False, wanted=(2.0,) * 3,
        scales=(2.0,) * 3, counts=(0, 0, 0), limited=("", "", ""), held=1.0,
        blue_gain=None, blue_gain_factor=1.0, blue_gain_short=None,
        blue_ratio=1.0, response=(2.0, 2.0, 2.0))
    under = contact.Verdict((0.2, 0.6, 0.6), (0.0,) * 3, False, True,
                            (False,) * 3)
    plain = contact.render(frame, exposure, WIDE_CUTS, False)
    marked = contact.render(frame, exposure, WIDE_CUTS, False, under)
    assert not (marked == np.array(contact.MARK_RGB)).all(axis=2).any()
    wash = np.rint(plain * (1 - contact.TINT_ALPHA)
                   + np.array(contact.MARK_RGB) * contact.TINT_ALPHA)
    assert np.abs(marked.astype(int) - wash.astype(int)).max() <= 1


def test_the_cuts_are_one_mapping_for_the_roll():
    """Pooled over every frame at the default and the same for each: a dim
    frame stays dim beside a bright one, where a per-frame stretch would make
    them alike."""
    stats = [stats_of((0.1, 0.1, 0.1)), stats_of((0.6, 0.6, 0.6))]
    exposure = contact.scan_scales((1.0,) * 3, contact.Common(),
                                   FILM_POSITIVE, False)
    cuts = contact.display_cuts(stats, exposure)
    assert cuts.shape == (3, 2) and (cuts[:, 1] > cuts[:, 0]).all()
    dim = contact.render(contact.to_base(picture((0.1,) * 3)), exposure, cuts,
                         False)
    bright = contact.render(contact.to_base(picture((0.6,) * 3)), exposure,
                            cuts, False)
    assert bright.mean() > dim.mean() + 20


def test_a_render_of_a_pooled_roll_does_not_depend_on_the_slider_for_its_cuts():
    stats = [stats_of((0.1, 0.1, 0.1)), stats_of((0.6, 0.6, 0.6))]
    default = contact.scan_scales((1.0,) * 3, contact.Common(), FILM_NEGATIVE,
                                  False)
    first = contact.display_cuts(stats, default)
    again = contact.display_cuts(stats, default)
    assert (first == again).all()


# -- the look: an RGB prescan that shows what the RGBI scan will hold ------------


def _exposure(film, infrared, default, **common):
    return contact.scan_scales(default, contact.Common(**common), film, infrared)


def test_a_negative_scanned_rgbi_looks_at_blue_as_much_brighter_as_the_scan_holds_it():
    """The scan's blue returns `blue_rgbi_headroom` times brighter than an RGB
    pass's at the same exposure; the look is an RGB pass, so blue is sent that
    much more exposure, and R and G are as the scan's."""
    exposure = _exposure(FILM_NEGATIVE, True, (1.5, 2.0, 0.8))
    look = contact.look_scales(exposure)
    ratio = blue_rgbi_headroom(FILM_NEGATIVE)
    assert exposure.blue_ratio == ratio
    assert look.scales[0] == pytest.approx(1.5)
    assert look.scales[1] == pytest.approx(2.0)
    assert look.scales[2] == pytest.approx(0.8 * ratio)
    assert look.blue_gain is None, "the device's own gain, nothing forced it"
    assert look.capped == (False, False, False)
    assert look.counts == tuple(round(b * s) for b, s in zip(BASE[:3],
                                                              look.scales))
    # What the picture sees is the scan's own response.
    assert look.taken == pytest.approx(exposure.response)


def test_a_slide_scanned_rgbi_with_blue_at_its_floor_is_looked_at_through_the_floor_too():
    """Blue at the floor with its gain lowered in the scan: the look has the
    same pixel factor from a higher exposure and the device's own gain."""
    # Blue so thin that the scan holds it at the scanner's shortest exposure.
    exposure = _exposure(FILM_POSITIVE, True, (0.5, 0.5, 0.5 * 0.9 / 24))
    assert exposure.limited[2] == "floor" and exposure.blue_gain is not None
    look = contact.look_scales(exposure)
    # Pixel factor equal to the scan's: floor * ratio * gain factor.
    assert look.taken[2] == pytest.approx(exposure.response[2], rel=1e-6)
    assert look.scales[2] * BASE[2] >= BLUE_EXPOSURE_FLOOR - 1
    # The look needs no lowered gain where its own exposure reaches.
    assert look.blue_gain is None
    assert look.scales[2] == pytest.approx(exposure.response[2])


def test_a_negative_scanned_rgb_is_looked_at_with_the_scans_own_exposure():
    exposure = _exposure(FILM_NEGATIVE, False, (1.5, 2.0, 0.6), overall=0.5)
    look = contact.look_scales(exposure)
    assert look.scales == exposure.scales
    assert look.blue_gain == exposure.blue_gain
    assert look.counts == exposure.counts
    assert look.taken == pytest.approx(exposure.response)
    assert look.capped == (False, False, False)


def test_without_infrared_a_blue_held_at_its_floor_keeps_the_scans_lowered_gain():
    exposure = _exposure(FILM_NEGATIVE, False, (1.0, 1.0, 0.2))
    assert exposure.blue_gain is not None
    look = contact.look_scales(exposure)
    assert look.blue_gain == exposure.blue_gain
    assert look.scales[2] * BASE[2] == pytest.approx(BLUE_EXPOSURE_FLOOR, abs=1)
    assert look.taken[2] == pytest.approx(
        look.scales[2] * blue_gain_response(exposure.blue_gain)
        / blue_gain_response(BLUE_GAIN_DEVICE))


def test_a_look_that_would_want_blue_past_the_timer_is_capped_and_says_so():
    """A negative's blue at 8x in RGBI is a pixel factor of 40: the RGB
    timer's top is 10.07x, so the look cannot reach it."""
    exposure = _exposure(FILM_NEGATIVE, True, (1.0, 1.0, 8.0))
    look = contact.look_scales(exposure)
    top = exposure_ceiling(FILM_NEGATIVE, 2, BASE[2])
    assert look.capped == (False, False, True)
    assert look.scales[2] == pytest.approx(top)
    assert look.taken[2] == pytest.approx(top) and look.taken[2] < exposure.response[2]
    assert look.counts[2] == 65535


def test_black_and_white_is_held_to_its_cap_in_the_look_as_in_the_scan():
    exposure = _exposure(FILM_BW, False, (2.0, 20.0, 20.0))
    look = contact.look_scales(exposure)
    for c in (1, 2):
        assert look.counts[c] <= (62000, 55600)[c - 1] + 1
    # And where the look would want more than the cap -- RGBI is refused for
    # B&W, so this is an RGB scan wanting what it is not given.
    assert look.capped == (False, False, False)


def test_the_look_round_trips_through_to_base_where_it_is_not_capped():
    """A picture at the base exposure, looked at and read back through
    `to_base` with the look's taken scales, is the same picture, and the
    scan's response lifts it to the scan's pixels."""
    exposure = _exposure(FILM_NEGATIVE, True, (1.2, 1.7, 0.9))
    look = contact.look_scales(exposure)
    base = picture((0.05, 0.04, 0.03))
    looked = np.clip(base * np.asarray(look.taken), 0.0, 1.0)
    as_16_bit = np.rint(looked * 65535).astype(np.uint16)
    back = contact.to_base(as_16_bit, look.taken)
    assert back == pytest.approx(base, abs=2e-5)
    scan = back * np.asarray(exposure.response, dtype=np.float32)
    assert scan == pytest.approx(
        np.clip(base * np.asarray(exposure.response), 0, None), abs=2e-4)
    # And the pixels read straight off the look are the scan's.
    assert as_16_bit / 65535.0 == pytest.approx(
        looked, abs=1e-4)


def test_a_look_agrees_with_the_walks_own_prescan_about_a_frame():
    """The same frame read from a look and from the 8-bit prescan decides the
    same default exposure, to the 8-bit prescan's own coarseness."""
    base = picture((0.04, 0.05, 0.02), side=80)
    walk = np.rint(base * 255).astype(np.uint8)
    exposure = _exposure(FILM_NEGATIVE, True, (3.0, 3.0, 1.0))
    look = contact.look_scales(exposure)
    looked = np.rint(np.clip(base * np.asarray(look.taken), 0, 1) * 65535
                     ).astype(np.uint16)
    from_walk = contact.frame_stats(walk)
    from_look = contact.frame_stats(looked, look.taken)
    # Each at its own exposure: the look's level over what it was taken at is
    # the picture's level at the base exposure, the prescan's as it stands.
    for c in range(3):
        assert from_look.levels[c] / look.taken[c] == pytest.approx(
            from_walk.levels[c], rel=0.1)
    assert (contact.judge(from_look, exposure).levels
            == pytest.approx(contact.judge(from_walk, exposure).levels,
                             abs=0.08))


# -- clipping is judged where the sensor clipped -----------------------------
#
# The correction dims every visible channel together where flat-fielding would
# push a pixel past full scale (`headroom_scale`), so a sample the sensor read
# at its rail lands well under it in the corrected picture, and a test for
# "at the rail" there sees nothing. A look with 56.6% of blue at the raw rail
# had 0.5% of it past 0.999 and was called "none over" (demo tour, 2026-12-04).


def _reference(width, *, falloff=0.25, seed=11):
    """A reference whose lamp falls off by ``falloff`` at the edges, so the
    correction lifts the edge columns past full scale and has to dim the
    pass: with a dark floor that varies column to column."""
    from rps7200.shading import ShadingReference

    rng = np.random.default_rng(seed)
    x = np.linspace(-1.0, 1.0, width)
    light = 45000.0 * (1.0 - falloff * x ** 2)
    dark = rng.uniform(100.0, 300.0, width)
    return ShadingReference(
        ref={c: light.copy() for c in range(3)},
        mean={c: float(light.mean()) for c in range(3)},
        pixels_per_line=width,
        dark={c: dark.copy() for c in range(3)},
        dark_mean={c: float(dark.mean()) for c in range(3)})


def _raw_pass(width=80, height=60, seed=3, blue_high=90000.0):
    """A raw 16-bit pass: red and green well below the rail, blue with about
    a quarter of its samples read at it."""
    rng = np.random.default_rng(seed)
    raw = np.empty((height, width, 3), dtype=np.uint16)
    raw[..., 0] = rng.uniform(5000, 30000, (height, width))
    raw[..., 1] = rng.uniform(5000, 30000, (height, width))
    raw[..., 2] = np.minimum(rng.uniform(1000, blue_high, (height, width)),
                             65535)
    return raw


def _stats_of_pass(raw, reference, mask=None):
    """`frame_stats` of a raw pass as the sheet reads it: the corrected
    picture, the rail fractions and the dimming the correction applied."""
    from rps7200.shading import apply_shading

    corrected, report = apply_shading(raw, reference, mask)
    rail = contact.rail_fractions(raw, reference, mask)
    return (corrected, report,
            contact.frame_stats(corrected, rail=rail,
                                headroom_scale=report["headroom_scale"]))


def test_rail_fractions_are_one_at_the_rail_and_the_raw_over_its_range_below():
    from rps7200.shading import dark_floor

    reference = _reference(40)
    raw = _raw_pass(width=40, height=20)
    rail = contact.rail_fractions(raw, reference)
    assert rail.shape == raw.shape and rail.dtype == np.float32
    assert np.array_equal(rail >= 1.0, raw >= 65535)
    for c in range(3):
        dark = dark_floor(reference, c, 40)[None, :]
        expect = np.clip((raw[..., c] - dark) / (65535.0 - dark), 0.0, 1.0)
        assert rail[..., c] == pytest.approx(expect, abs=1e-6)
    # a sample under its column's floor is 0, never negative
    low = np.zeros((2, 40, 3), dtype=np.uint16)
    assert contact.rail_fractions(low, reference).min() == 0.0


def test_rail_fractions_of_an_8_bit_pass_scale_the_floor_to_the_pass():
    """The reference is in 16-bit counts whatever the pass's depth: the dark
    floor of ~170 is 0.66 of an 8-bit count, not 170 of them."""
    reference = _reference(30)
    raw = np.full((4, 30, 3), 255, dtype=np.uint8)
    raw[0, :, 0] = 254
    rail = contact.rail_fractions(raw, reference)
    assert (rail[1:] == 1.0).all() and (rail[0, :, 1:] == 1.0).all()
    assert (rail[0, :, 0] < 1.0).all() and (rail[0, :, 0] > 0.99).all()
    # no reference, no dark phase: the floor is zero
    assert contact.rail_fractions(raw, None)[0, 0, 0] == pytest.approx(254 / 255)
    with pytest.raises(ValueError):
        contact.rail_fractions(raw[..., :2], reference)
    with pytest.raises(ValueError, match="maxval"):
        contact.rail_fractions(raw.astype(np.float64) / 255, reference)


def test_the_dark_floor_is_found_through_the_ccd_mask_as_the_correction_does():
    """A pass below the native resolution reads only the CCD pixels its mask
    marks: its column j is not the reference's column j."""
    from rps7200.shading import MASK_USED, build_width_to_loc

    width, ccd = 30, 70
    reference = _reference(ccd)
    mask = bytearray([0x70]) * ccd
    for j in range(width):
        mask[3 + 2 * j] = MASK_USED
    raw = _raw_pass(width=width, height=6)
    rail = contact.rail_fractions(raw, reference, bytes(mask))
    loc = build_width_to_loc(bytes(mask), width)
    for c in range(3):
        dark = reference.dark[c][loc][None, :]
        expect = np.clip((raw[..., c] - dark) / (65535.0 - dark), 0.0, 1.0)
        assert rail[..., c] == pytest.approx(expect, abs=1e-6)
    wrong = contact.rail_fractions(raw, reference)       # indexed by column
    assert not np.allclose(rail[raw < 65535][:50], wrong[raw < 65535][:50])


def test_a_dimmed_pass_hides_its_rail_from_the_corrected_picture_not_from_the_rail():
    """The case the sheet missed. The edge columns are lifted by the
    correction, so the whole pass is dimmed to hold them under the rail, and a
    sample the sensor read at 65535 lands at g_j / g_max of full scale: the
    old test, at 0.999 of the corrected picture, counts only the columns that
    set the dimming. The rail fractions count every one."""
    from rps7200.framing import metering_slice

    raw = _raw_pass()
    corrected, report, stats = _stats_of_pass(raw, _reference(80))
    assert report["headroom_scale"] < 0.85, "the pass is dimmed"
    old = contact.frame_stats(corrected)
    where = metering_slice(corrected)
    truth = float(np.mean(raw[where][..., 2] >= 65535))
    assert truth > 0.15, "a good share of blue is at the sensor's rail"
    assert old.clipped(2, 1.0) < truth / 2, "the corrected-picture test misses it"
    assert stats.clipped(2, 1.0) == pytest.approx(truth, abs=1e-12)
    assert stats.source_clipped[2] == pytest.approx(truth, abs=1e-12)
    # red and green are well off it: nothing is invented
    assert stats.clipped(0, 1.0) == 0.0 and stats.clipped(1, 1.0) == 0.0
    # and the rail is what raises the exposure's reach: a sample at 1/k of the
    # rail clips at k times the exposure, exactly where the brute force says
    for factor in (1.0, 1.3, 2.0):
        seen = contact.rail_fractions(raw, _reference(80))[where][..., 0]
        brute = float(np.mean(seen * factor >= 1.0))
        assert stats.clipped(0, factor) == pytest.approx(brute, abs=1e-12)


def test_a_sample_already_at_the_rail_stays_clipped_at_every_exposure():
    """Read at the rail, it says only that it was at least that bright: a
    slider that takes less exposure cannot clear it. Stefan's call,
    2026-12-04. The corrected-picture test clears it at once."""
    raw = _raw_pass()
    _corrected, _report, stats = _stats_of_pass(raw, _reference(80))
    already = stats.source_clipped[2]
    assert already > 0.15
    for factor in (0.1, 0.5, 0.9, 1.0):
        assert stats.clipped(2, factor) == pytest.approx(already, abs=1e-12)
    assert stats.clipped(2, 1.5) > already, "and more is added as it rises"
    assert stats.clipped(2, 0.0) == pytest.approx(already, abs=1e-12)
    # as the frame is judged: over at a stop down, with its reason
    exposure = _exposure(FILM_NEGATIVE, False, (0.5, 0.5, 0.9))
    verdict = contact.judge(stats, exposure)
    assert verdict.over
    assert verdict.clipped[2] == pytest.approx(already, abs=1e-12)
    old = contact.judge(contact.frame_stats(_corrected), exposure)
    assert not old.over, "the old test would have called it fine"


def test_a_frame_with_no_sample_at_the_rail_is_cleared_by_less_exposure():
    """What the rule above adds is only what was at the rail: a frame whose
    brightest sample is under it falls back to nothing clipped."""
    raw = _raw_pass(blue_high=60000.0)
    _c, _r, stats = _stats_of_pass(raw, _reference(80))
    assert stats.source_clipped == (0.0, 0.0, 0.0)
    assert stats.clipped(2, 1.0) == 0.0 and stats.clipped(2, 0.5) == 0.0
    assert stats.clipped(2, 1.3) > 0.0


def test_levels_and_values_are_what_an_undimmed_probe_reads():
    """The correction took `headroom_scale` off the picture to hold it under
    the rail: the sheet puts it back, so a pass is read on the scale a probe
    at its exposure would be."""
    flat = picture((0.5, 0.4, 0.3))
    for scale in (0.5, 0.8, 0.95):
        dimmed = flat * scale
        plain = contact.frame_stats(flat)
        undone = contact.frame_stats(dimmed, headroom_scale=scale)
        assert undone.levels == pytest.approx(plain.levels, abs=1e-9)
        for c in range(3):
            assert undone.values[c] == pytest.approx(plain.values[c], abs=1e-9)
        assert contact.frame_stats(dimmed).levels[0] == pytest.approx(
            plain.levels[0] * scale, abs=1e-9), "left alone it reads dim"
        assert contact.to_base(dimmed, headroom_scale=scale) == pytest.approx(
            contact.to_base(flat), abs=1e-6)
    # held at the rail where it would pass it: an undimmed probe clips there
    topped = contact.frame_stats(np.full((20, 20, 3), 0.9), headroom_scale=0.8)
    assert topped.levels == (1.0, 1.0, 1.0)


def test_headroom_scale_is_a_factor_the_correction_can_have_applied():
    for bad in (0.0, -0.5, 1.5):
        with pytest.raises(ValueError, match="headroom_scale"):
            contact.frame_stats(picture((0.2,) * 3), headroom_scale=bad)


def test_a_rail_that_is_not_the_pictures_own_shape_is_refused():
    image = picture((0.2, 0.2, 0.2), side=40)
    with pytest.raises(ValueError, match="not the prescan's"):
        contact.frame_stats(image, rail=np.zeros((40, 41, 3), np.float32))
    exposure = _exposure(FILM_NEGATIVE, False, (1.0, 1.0, 1.0))
    cuts = contact.display_cuts([contact.frame_stats(image)], exposure)
    base = contact.to_base(image)
    mine = contact.cell_rail(np.zeros((39, 40, 3), np.float32))
    over = contact.Verdict(levels=(0.5,) * 3, clipped=(0.0,) * 3, over=True,
                           under=False, capped=(False,) * 3)
    with pytest.raises(ValueError, match="not the picture's"):
        contact.render(base, exposure, cuts, True, over, rail=mine)


def test_a_reason_says_how_much_was_already_at_the_rail_and_when_to_look_again():
    raw = _raw_pass()
    _c, _r, stats = _stats_of_pass(raw, _reference(80))
    already = stats.source_clipped[2]
    # a brighter exposure than the pass was read at: the number, and the way
    # to see it measured
    up = contact.judge(stats, _exposure(FILM_NEGATIVE, False, (1.0, 1.0, 1.4)))
    blue = next(r for r in up.reasons if r.startswith("clips:")
                and "of blue" in r)
    assert f"({100 * already:.1f}% already at the rail where it was read: " \
           "prescan again to see)" in blue
    # at the exposure it was read at it is the measurement: nothing to see
    same = contact.judge(stats, _exposure(FILM_NEGATIVE, False, (1.0, 1.0, 1.0)))
    blue = next(r for r in same.reasons if r.startswith("clips:")
                and "of blue" in r)
    assert blue == (f"clips: {100 * already:.1f}% of blue "
                    f"({100 * already:.1f}% already at the rail where it was "
                    "read)")
    # a channel with none at the rail says only what the exposure does
    assert not any("already" in r for r in same.reasons if "red" in r)


def test_a_frame_with_no_raw_behind_it_says_it_is_judged_on_the_corrected_picture():
    stats = stats_of((0.4, 0.4, 0.4))
    assert stats.rail is None and stats.source_clipped == (0.0, 0.0, 0.0)
    over = contact.judge(stats, _exposure(FILM_NEGATIVE, False, (3.0, 3.0, 3.0)))
    assert over.over
    assert "clipping judged on the corrected picture" in over.reasons
    assert [r for r in over.reasons if r.startswith("clips:")]
    # said once, however many channels clip; and only where something clips
    assert list(over.reasons).count(
        "clipping judged on the corrected picture") == 1
    fine = contact.judge(stats, _exposure(FILM_NEGATIVE, False, (1.0, 1.0, 1.0)))
    assert "clipping judged on the corrected picture" not in fine.reasons
    # and a pass that has its rail never says it
    _c, _r, held = _stats_of_pass(_raw_pass(), _reference(80))
    said = contact.judge(held, _exposure(FILM_NEGATIVE, False, (1.0, 1.0, 1.4)))
    assert "clipping judged on the corrected picture" not in said.reasons


def test_a_look_and_the_walk_it_is_predicted_from_agree_on_what_clips():
    """The walk's 8-bit prescan at the base exposure and the look, a 16-bit
    pass of the same film at the exposure the sheet decided, both dimmed by
    their own correction: judged at that exposure they say the same, because
    both are read at the sensor's rail. On the corrected picture the look said
    "none over" for a frame the walk called over."""
    from rps7200.shading import apply_shading, scale_exposure

    reference = _reference(80)
    base = _raw_pass(blue_high=75000.0)
    k = (1.2, 1.2, 1.5)
    exposure = contact.scan_scales(k, contact.Common(), FILM_NEGATIVE, False)
    assert exposure.response == pytest.approx(k)
    # the walk: 8 bits, the base exposure; the look: 16 bits, k times it
    walk_raw = np.minimum(np.rint(base.astype(np.float64) * 255.0 / 65535.0),
                          255).astype(np.uint8)
    look_raw = scale_exposure(base, reference, k)
    walk_c, walk_report = apply_shading(walk_raw, reference, None)
    look_c, look_report = apply_shading(look_raw, reference, None)
    assert walk_report["headroom_scale"] < 1.0 and look_report["headroom_scale"] < 1.0
    walk = contact.frame_stats(
        walk_c, rail=contact.rail_fractions(walk_raw, reference),
        headroom_scale=walk_report["headroom_scale"])
    look = contact.frame_stats(
        look_c, k, rail=contact.rail_fractions(look_raw, reference),
        headroom_scale=look_report["headroom_scale"])
    predicted, measured = contact.judge(walk, exposure), contact.judge(look, exposure)
    assert measured.over and predicted.over
    # what the look has at the rail is what the sensor clipped
    assert measured.clipped[2] == pytest.approx(look.source_clipped[2], abs=1e-12)
    assert look.source_clipped[2] > 0.1
    # the walk's prediction is at least what the walk already had at the rail,
    # and lands on the look's figure to the 8-bit prescan's own coarseness
    assert predicted.clipped[2] >= walk.source_clipped[2]
    assert predicted.clipped[2] == pytest.approx(measured.clipped[2], abs=0.02)
    # the corrected-picture test could not tell: the same look, with no rail
    blind = contact.judge(contact.frame_stats(look_c, k), exposure)
    assert blind.clipped[2] < measured.clipped[2] / 2
    # levels agree, too, on the picture with its dimming undone
    for c in range(3):
        assert predicted.levels[c] == pytest.approx(measured.levels[c], abs=0.05)


def test_render_paints_red_where_the_sensor_clips_and_where_it_already_had():
    """A frame that is over is painted solid red at the pixels the rail
    fractions say clip, and at those that were at the rail where they were
    read at any exposure -- not where the corrected picture crosses 0.999."""
    shape = (8, 8)
    base = np.full(shape + (3,), 0.3, dtype=np.float32)
    rail = np.zeros(shape + (3,), dtype=np.float32)
    rail[1, 1, 2] = 0.9                    # clips at x1.2 and not at x1
    rail[2, 2, 0] = 1.0                    # was at the rail where it was read
    rail[3, 3, 1] = 0.5                    # does not clip at x1.2
    cell = contact.cell_rail(rail)
    exposure = _exposure(FILM_NEGATIVE, False, (0.5, 0.5, 1.2))
    cuts = np.array([[-6.0, 0.0]] * 3)
    over = contact.Verdict(levels=(0.5,) * 3, clipped=(0.0,) * 3, over=True,
                           under=False, capped=(False,) * 3)
    mask = contact.clip_mask(base, exposure, cell)
    assert np.argwhere(mask.any(axis=2)).tolist() == [[1, 1], [2, 2]]
    drawn = contact.render(base, exposure, cuts, True, over, rail=cell)
    red = (drawn == contact.MARK_RGB).all(axis=2)
    assert np.argwhere(red).tolist() == [[1, 1], [2, 2]]
    # the corrected picture reaches nothing near the rail: painted without
    # the rail, nothing is red at all
    plain = contact.render(base, exposure, cuts, True, over)
    assert not (plain == contact.MARK_RGB).all(axis=2).any()
    # and a frame that is not over is not painted, whatever its rail
    fine = contact.Verdict(levels=(0.5,) * 3, clipped=(0.0,) * 3, over=False,
                           under=False, capped=(False,) * 3)
    quiet = contact.render(base, exposure, cuts, True, fine, rail=cell)
    assert not (quiet == contact.MARK_RGB).all(axis=2).any()


def test_a_cell_is_red_where_any_sample_in_its_block_clips():
    rail = np.zeros((40, 60, 3), dtype=np.float32)
    rail[0, 0, 2] = 1.0
    rail[38, 59, 0] = 0.8                  # 40 rows in blocks of 3 keep 39
    cell = contact.cell_rail(rail, (2.0, 2.0, 2.0), max_side=20)
    assert max(cell.base.shape[:2]) <= 20
    assert cell.base.max() == pytest.approx(0.5), "over what it was taken at"
    assert cell.source[0, 0, 2] and cell.source.sum() == 1
    assert cell.base[-1, -1, 0] == pytest.approx(0.4)
