"""Shading correction: the two-phase parse and the two-point division.

The scanner returns raw pixels and hands back its own per-column response in
two phases -- unlit then lit -- in one pass. Getting the phases confused is the
failure that matters: averaging them together, as pieusb does, yields a
reference that corrects nothing.
"""

import json

import numpy as np
import pytest

from rps7200.shading import (
    MASK_USED,
    ShadingReference,
    apply_shading,
    build_width_to_loc,
    calculate_shading,
    dark_floor,
    scale_exposure,
)

PPL = 64
TAGS = {0: b"R", 1: b"G", 2: b"B", 3: b"I"}


def block(dark_level, light_level, channels=3, lines=20, seed=0, ppl=PPL):
    """A calibration block shaped like the device's: dark phase, then light."""
    rng = np.random.default_rng(seed)
    x = np.linspace(-1, 1, ppl)
    out = bytearray()
    truth = {}
    for phase, level in (("dark", dark_level), ("light", light_level)):
        for c in range(channels):
            shape = level * (1.0 - 0.15 * x**2)          # lamp falloff
            shape[ppl // 3] *= 0.90                       # a bad column
            truth[(phase, c)] = shape
        for _ in range(lines):
            for c in range(channels):
                noise = rng.normal(0, max(level * 0.002, 0.5), ppl)
                s = np.clip(truth[(phase, c)] + noise, 0, 65535).astype("<u2")
                out += TAGS[c] * 2 + s.tobytes()
    return bytes(out), truth


def test_the_two_phases_are_separated():
    data, truth = block(170, 47000)
    ref = calculate_shading(data, PPL)
    assert ref is not None and ref.two_point
    for c in range(3):
        assert ref.dark_mean[c] == pytest.approx(170 * 0.95, rel=0.05)
        assert ref.mean[c] == pytest.approx(47000 * 0.95, rel=0.05)
        # each phase recovered, not a blend of the two
        assert np.allclose(ref.dark[c], truth[("dark", c)], rtol=0.05, atol=3)
        assert np.allclose(ref.ref[c], truth[("light", c)], rtol=0.01)


def test_a_blend_would_have_been_wrong():
    """What averaging every line sharing a tag would have produced."""
    data, _ = block(170, 47000)
    ref = calculate_shading(data, PPL)
    blended = (ref.dark_mean[0] + ref.mean[0]) / 2
    assert abs(blended - ref.mean[0]) > 0.4 * ref.mean[0], (
        "a blended reference sits nowhere near the light level it must divide by"
    )


def test_one_phase_falls_back_to_a_single_point():
    data, _ = block(47000, 47000)      # no dark phase to find
    ref = calculate_shading(data, PPL)
    assert ref is not None and not ref.two_point
    assert ref.dark == {}


def test_two_point_removes_offset_and_gain():
    """A column defect that is part offset, part gain -- as a real one is."""
    data, truth = block(170, 47000)
    ref = calculate_shading(data, PPL)

    scene = np.linspace(2000, 40000, PPL)[None, :, None] * np.ones((32, 1, 3))
    raw = np.empty_like(scene)
    for c in range(3):
        gain = truth[("light", c)] / truth[("light", c)].mean()
        raw[..., c] = scene[..., c] * gain + truth[("dark", c)]
    raw = np.clip(raw, 0, 65535).astype(np.uint16)

    fixed, report = apply_shading(raw, ref)
    assert report["two_point"] == 1

    def worst(img):
        col = np.median(img[..., 1].astype(float), axis=0)
        sm = np.convolve(np.pad(col, 4, mode="reflect"), np.ones(9) / 9, "valid")
        return 100 * (np.abs(col - sm) / np.median(col))[6:-6].max()

    assert worst(fixed) < worst(raw) / 4, (
        f"defect not removed: {worst(raw):.2f}% -> {worst(fixed):.2f}%"
    )


def test_the_mask_places_the_columns():
    mask = bytearray([0x70]) * PPL
    for i in range(0, PPL, 2):
        mask[i] = 0x00
    loc = build_width_to_loc(bytes(mask), PPL // 2)
    assert loc.tolist() == list(range(0, PPL, 2))


def test_clipping_is_reported_per_channel():
    """A total buries the one signal worth having.

    Blue is the only channel on this scanner that ever clips, so a scalar sum
    over all of them cannot say which exposure to lower -- which is how a roll
    went out with 22% of its blue at the rail and the report reading only
    "983454 samples clipped".
    """
    data, truth = block(170, 47000)
    ref = calculate_shading(data, PPL)

    # Red and green comfortable, blue at 30000 -- except a few hot pixels at
    # the ceiling, too few to dim the frame for (they sit above its 99.999th
    # percentile), so they are clipped and must be counted against blue.
    rows = 4000
    scene = np.zeros((rows, PPL, 3))
    scene[..., 0] = 20000
    scene[..., 1] = 20000
    scene[..., 2] = 30000
    lifted = int(np.argmax(ref.mean[2] / ref.ref[2][:PPL]))
    scene[:2, lifted, 2] = 65535
    raw = np.clip(scene, 0, 65535).astype(np.uint16)

    _, report = apply_shading(raw, ref)
    per = report["clipped_per_channel"]

    assert report["headroom_scale"] == 1.0, "two pixels dimmed a whole frame"
    assert len(per) == 3
    assert sum(per) == report["clipped"], "the per-channel counts must total"
    assert per[2] > 0, "blue was pushed over the ceiling and was not counted"
    assert per[0] == 0 and per[1] == 0, (
        f"only blue should have clipped, got {per}"
    )


def test_a_highlight_the_correction_would_clip_dims_the_picture_instead():
    """2026-10-03: a blue slide's raw blue topped out at 96.5%, nothing at
    the rail, and the corrected file had 0.5% of blue clipped -- the edge
    columns' lift pushed bright sky over. Now the visible channels are dimmed
    together just far enough, and the balance between them survives."""
    data, _ = block(170, 47000)
    ref = calculate_shading(data, PPL)
    scene = np.zeros((32, PPL, 3))
    scene[..., 0] = 20000
    scene[..., 1] = 30000
    scene[..., 2] = 65000
    raw = scene.astype(np.uint16)

    out, report = apply_shading(raw, ref)
    assert report["clipped_per_channel"] == [0, 0, 0]
    assert 0.5 <= report["headroom_scale"] < 1.0
    plain_ratio = np.median(scene[..., 1]) / np.median(scene[..., 0])
    assert np.median(out[..., 1]) / np.median(out[..., 0]) == pytest.approx(
        plain_ratio, rel=0.02), "red and green moved apart"


def test_a_picture_with_room_at_the_top_is_corrected_exactly_as_before():
    data, _ = block(170, 47000)
    ref = calculate_shading(data, PPL)
    raw = np.full((16, PPL, 3), 20000, np.uint16)
    out, report = apply_shading(raw, ref)
    assert report["headroom_scale"] == 1.0
    assert out.max() < 65535


def test_infrared_is_never_dimmed_with_the_colour():
    data, _ = block(170, 47000, channels=4)
    ref = calculate_shading(data, PPL)
    scene = np.zeros((32, PPL, 4))
    scene[..., :3] = 65000
    scene[..., 3] = 20000
    alone = scene.copy()
    alone[..., :3] = 20000
    dimmed, report = apply_shading(scene.astype(np.uint16), ref)
    plain, _ = apply_shading(alone.astype(np.uint16), ref)
    assert report["headroom_scale"] < 1.0
    assert np.array_equal(dimmed[..., 3], plain[..., 3])


def _flat_scene(truth, channels, level=20000.0, rows=16):
    """A uniform scene as the sensor would see it: each channel's lamp falloff
    and bad column as gain, its dark floor as offset."""
    raw = np.empty((rows, PPL, channels))
    for c in range(channels):
        gain = truth[("light", c)] / truth[("light", c)].mean()
        raw[..., c] = level * gain + truth[("dark", c)]
    return np.clip(raw, 0, 65535).astype(np.uint16)


def _spread(plane):
    col = np.median(plane.astype(float), axis=0)
    return col.max() / col.min() - 1.0


def test_infrared_is_divided_like_the_colour_and_the_report_says_so():
    """Every reference on record carries a channel 3, from the ``I`` lines
    the calibration pass sends although it is asked for in RGB, and the
    infrared plane is divided by it -- which the docs denied until
    2026-10-09, while the only record of it was ``uncorrected: 0``. The
    report now names the channels it divided."""
    data, truth = block(170, 47000, channels=4)
    ref = calculate_shading(data, PPL)
    assert ref.channels == [0, 1, 2, 3] and 3 in ref.dark
    raw = _flat_scene(truth, 4)

    out, report = apply_shading(raw, ref)
    assert report["corrected_channels"] == [0, 1, 2, 3]
    assert report["uncorrected"] == 0
    assert _spread(raw[..., 3]) > 0.10, "the scene has no falloff to remove"
    assert _spread(out[..., 3]) < 0.01, "the infrared plane was not flattened"
    assert json.loads(json.dumps(report)) == report, "not storable as filed"


def test_a_reference_without_infrared_leaves_the_plane_and_says_which():
    """Never seen on this scanner, and still the case the report has to be
    able to state: an RGBI pass against an RGB-only reference."""
    data, truth = block(170, 47000, channels=3)
    ref = calculate_shading(data, PPL)
    _, ir_truth = block(170, 47000, channels=4)
    raw = _flat_scene({**ir_truth, **truth}, 4)

    out, report = apply_shading(raw, ref)
    assert report["corrected_channels"] == [0, 1, 2]
    assert report["uncorrected"] == 1
    assert np.array_equal(out[..., 3], raw[..., 3])


def test_the_clipped_total_survives_for_stored_sidecars():
    """Every filed entry holds a scalar there; reading one back must not
    become a special case."""
    data, _ = block(170, 47000)
    ref = calculate_shading(data, PPL)
    raw = np.full((8, PPL, 3), 20000, dtype=np.uint16)
    _, report = apply_shading(raw, ref)
    assert isinstance(report["clipped"], int)


def test_an_eight_bit_pass_is_scaled_to_the_references_own_depth():
    """The reference is always 16-bit; applying it unscaled to an 8-bit pass
    subtracts a ~170-count dark floor from samples that top out at 255 and
    used to drive every one of them to zero -- exactly what happened to
    `prescan()` before this was fixed."""
    data, truth = block(170, 47000)
    ref = calculate_shading(data, PPL)

    scene = np.linspace(2000, 40000, PPL)[None, :, None] * np.ones((32, 1, 3))
    raw = np.empty_like(scene)
    for c in range(3):
        gain = truth[("light", c)] / truth[("light", c)].mean()
        raw[..., c] = scene[..., c] * gain + truth[("dark", c)]
    raw16 = np.clip(raw, 0, 65535).astype(np.uint16)
    raw8 = (raw16 // 257).astype(np.uint8)

    fixed16, _ = apply_shading(raw16, ref)
    fixed8, report8 = apply_shading(raw8, ref)

    assert not np.all(fixed8 == 0)
    assert report8["clipped"] == 0
    # The same scene at both depths should land on the same corrected picture,
    # once 16-bit units are brought down to 8-bit ones.
    assert np.median(np.abs(fixed8.astype(float) - fixed16.astype(float) / 257.0)) < 2.0


# --- the exposure model the demo and the headroom study share ----------------


def _dark_reference(ppl=12, dark=None):
    dark = np.arange(ppl, dtype=float) * 10 + 100 if dark is None else dark
    return ShadingReference(
        ref={c: np.full(ppl, 40000.0) for c in range(3)},
        mean={c: 40000.0 for c in range(3)},
        dark={c: dark for c in range(3)}, dark_mean={c: 150.0 for c in range(3)},
        pixels_per_line=ppl)


def test_exposure_scales_the_signal_about_the_dark_and_clips_at_the_rail():
    reference = _dark_reference()
    image = np.full((2, 12, 3), 30000, np.uint16)
    image[0, 0, :] = 60000
    out = scale_exposure(image, reference, [2.0, 1.0, 0.5])
    dark = reference.dark[0]
    want = (image[..., 0].astype(float) - dark) * 2 + dark
    assert np.array_equal(out[..., 0], np.clip(want, 0, 65535).astype(np.uint16))
    assert out[0, 0, 0] == 65535, "past the rail it stops there"
    assert np.array_equal(out[..., 1], image[..., 1]), "k of 1 is the picture"
    assert out[1, 5, 2] == int((30000 - dark[5]) * 0.5 + dark[5])


def test_a_dark_of_zero_is_a_plain_multiply():
    """A picture stored corrected has no dark floor: no reference, or a
    reference with only one point."""
    image = np.full((2, 4, 3), 1000, np.uint16)
    assert (scale_exposure(image, None, [3.0] * 3) == 3000).all()
    one_point = ShadingReference(ref={c: np.ones(4) for c in range(3)},
                                 mean={c: 1.0 for c in range(3)},
                                 pixels_per_line=4)
    assert (scale_exposure(image, one_point, [3.0] * 3) == 3000).all()


def test_an_8_bit_pass_keeps_the_dark_at_its_own_depth():
    """The reference is in 16-bit counts, whatever the pass; subtracting a
    ~170-count floor from 8-bit samples drives them to nothing."""
    reference = _dark_reference(4, dark=np.full(4, 2570.0))         # 10 of 255
    image = np.full((2, 4, 3), 100, np.uint8)
    out = scale_exposure(image, reference, [2.0] * 3)
    assert out.dtype == np.uint8
    assert (out == 190).all(), "(100 - 10) * 2 + 10"


def test_a_picture_drawn_from_wider_columns_takes_the_dark_of_each_column():
    """`columns` is the reference column each column of the picture shows;
    through a mask, the j-th used element is the reference's column j."""
    ppl = 12
    reference = _dark_reference(ppl, dark=np.arange(ppl, dtype=float) * 10)
    mask = bytes(MASK_USED if i % 2 else 0x70 for i in range(ppl))
    columns = np.array([0, 0, 2, 3, 5])               # the stored width is 6
    image = np.full((1, 5, 3), 20000, np.uint16)
    out = scale_exposure(image, reference, [2.0] * 3, mask, columns=columns)
    stored_dark = reference.dark[0][build_width_to_loc(mask, 6)]
    want = (20000 - stored_dark[columns]) * 2 + stored_dark[columns]
    assert np.array_equal(out[0, :, 0], want.astype(np.uint16))
    assert np.array_equal(dark_floor(reference, 0, 6, mask), stored_dark)
