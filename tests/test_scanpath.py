"""The scan-path correction: a line the reference put in every picture.

The calibration reads at the far end of the carriage's travel and measured about
2% too little light at a few hundred sensor elements; every scan then came out
2.4% too bright there, a full-height line. One pass through an empty transport
measures the disagreement, and `ShadingReference.path` divides it out. These
tests build a device that has exactly that fault and check the whole chain:
measured, flat, refused where it must be, kept beside the reference and never in
the cache.
"""

import numpy as np
import pytest

from conftest import FakeTransport
from rps7200 import library, scanpath
from rps7200.direct import DirectScanner
from rps7200.scanpath import ScanPath, ScanPathRefused
from rps7200.shading import MASK_USED, ShadingReference, apply_shading, build_width_to_loc

PPL = 1000
DIP = 0.024                    # what the calibration under-read, at the hill
HILL_AT = 250                  # element


def device(dip=DIP, level=1.0, rows=120, seed=1, bump=None):
    """A reference with a dip in it, and a pass that does not have the dip.

    ``level`` is how much light the pass sees against the reference's own: 1.0
    is an empty transport, a quarter is film. ``bump`` is a (element, fraction)
    that the pass has and the reference does not -- something in the way.
    """
    rng = np.random.default_rng(seed)
    e = np.arange(PPL)
    lamp = 1.0 - 0.12 * ((e - PPL / 2) / (PPL / 2)) ** 2
    prnu = 1.0 + rng.normal(0.0, 0.01, PPL)            # per element, in both
    hill = np.exp(-0.5 * ((e - HILL_AT) / 40.0) ** 2)
    ref, mean, truth = {}, {}, {}
    for c in range(3):
        truth[c] = 47000.0 * lamp * prnu * (1.0 + 0.02 * c)
        seen = truth[c] * (1.0 - dip * hill)           # what the calibration read
        ref[c], mean[c] = seen, float(seen.mean())
    reference = ShadingReference(
        ref=ref, mean=mean, pixels_per_line=PPL,
        dark={c: np.full(PPL, 170.0) for c in range(3)},
        dark_mean={c: 170.0 for c in range(3)})
    mask = bytes(MASK_USED if (i - 3) % 4 == 0 and i >= 3 else 0x70
                 for i in range(PPL))
    loc = build_width_to_loc(mask, PPL)
    raw = np.empty((rows, loc.size, 3), dtype=np.uint16)
    for c in range(3):
        line = 170.0 + (truth[c][loc] - 170.0) * level
        if bump is not None:
            line = line * (1.0 - bump[1] * np.exp(-0.5 * ((loc - bump[0]) / 20.0) ** 2))
        raw[..., c] = np.clip(line + rng.normal(0.0, 20.0, (rows, loc.size)),
                              0, 65535).astype(np.uint16)
    return raw, mask, reference, loc


def span(image):
    """Peak to peak of the column profile, percent of its centre."""
    out = []
    for c in range(3):
        p = np.median(image[..., c].astype(np.float64), axis=0)
        p = p / np.median(p[p.size // 5: -p.size // 5])
        s = np.convolve(p, np.ones(9) / 9, "valid")
        out.append(100.0 * float(s.max() - s.min()))
    return out


def test_the_reference_alone_leaves_a_hill():
    """The fault this is for: without the correction the picture has a line."""
    raw, mask, ref, _ = device()
    corrected, report = apply_shading(raw, ref, mask)
    assert report["scan_path"] == 0
    assert all(s > 2.0 for s in span(corrected)), span(corrected)


def test_a_pass_through_an_empty_transport_measures_it_and_flattens_the_picture():
    raw, mask, ref, loc = device()
    found = scanpath.measure(raw, mask, ref, resolution_dpi=900)
    for c in range(3):
        f = found.factor[c]
        assert f.size == PPL
        # The hill's own height (smoothed over ~44 elements, so a hair less),
        # where it is, and nothing elsewhere.
        assert 1.018 < f[HILL_AT] < 1.027, f[HILL_AT]
        assert abs(f[700] - 1.0) < 0.004 and abs(f[900] - 1.0) < 0.004
        assert abs(found.peak_element[c] - HILL_AT) < 20
    corrected, report = apply_shading(raw, ref.with_path(found.factor), mask)
    assert report["scan_path"] == 1
    assert all(s < 0.5 for s in span(corrected)), span(corrected)


def test_the_same_correction_flattens_a_pass_at_another_resolution():
    """In element space, so one measurement serves every resolution: a pass
    that reads every sixth element is corrected by what every fourth made."""
    raw, mask, ref, _ = device()
    found = scanpath.measure(raw, mask, ref)
    # Every sixth element from 5, the way 600 dpi samples the sensor.
    mask6 = bytes(MASK_USED if (i - 5) % 6 == 0 and i >= 5 else 0x70
                  for i in range(PPL))
    loc6 = build_width_to_loc(mask6, PPL)
    rng = np.random.default_rng(7)
    raw6 = np.empty((120, loc6.size, 3), dtype=np.uint16)
    for c in range(3):
        # The same device: its truth is the reference without the dip.
        hill = np.exp(-0.5 * ((np.arange(PPL) - HILL_AT) / 40.0) ** 2)
        truth = ref.ref[c] / (1.0 - DIP * hill)
        raw6[..., c] = (170.0 + (truth[loc6] - 170.0)
                        + rng.normal(0.0, 20.0, (120, loc6.size))).astype(np.uint16)
    plain, _ = apply_shading(raw6, ref, mask6)
    fixed, _ = apply_shading(raw6, ref.with_path(found.factor), mask6)
    assert min(span(plain)) > 2.0 and max(span(fixed)) < 0.5


def test_a_pass_through_film_is_refused():
    raw, mask, ref, _ = device(level=0.25)
    with pytest.raises(ScanPathRefused, match="does not look empty"):
        scanpath.measure(raw, mask, ref)


def test_a_pass_with_something_in_the_way_is_refused():
    """A hair or a label across the light path is not the scanner's, and
    painting it into every scan would be worse than the line it replaces."""
    raw, mask, ref, _ = device(bump=(600, 0.15))
    with pytest.raises(ScanPathRefused, match="not a clear transport"):
        scanpath.measure(raw, mask, ref)


def test_a_pass_too_small_to_measure_from_is_refused():
    raw, mask, ref, _ = device(rows=20)
    with pytest.raises(ScanPathRefused, match="too small"):
        scanpath.measure(raw, mask, ref)


def test_it_is_measured_against_the_reference_without_its_own_correction():
    """A second measurement made with the first in force would find a flat
    picture and replace the correction with 1. It sets its own aside."""
    raw, mask, ref, _ = device()
    first = scanpath.measure(raw, mask, ref)
    again = scanpath.measure(raw, mask, ref.with_path(first.factor))
    for c in range(3):
        assert np.allclose(again.factor[c], first.factor[c])


def test_a_correction_for_another_sensor_cannot_be_attached():
    raw, mask, ref, _ = device()
    found = scanpath.measure(raw, mask, ref)
    other = ShadingReference(ref={c: np.full(64, 4e4) for c in range(3)},
                             mean={c: 4e4 for c in range(3)}, pixels_per_line=64)
    with pytest.raises(ScanPathRefused, match="1000 sensor elements"):
        scanpath.attach(other, found)


def test_a_correction_saved_and_loaded_is_the_same(tmp_path):
    raw, mask, ref, _ = device()
    found = scanpath.measure(raw, mask, ref, resolution_dpi=900, source="entry-1")
    saved = scanpath.save(tmp_path / "calibration" / "scan_path.npz", found)
    back = scanpath.load(saved)
    assert back.measured_utc == found.measured_utc
    assert back.resolution_dpi == 900 and back.source == "entry-1"
    for c in range(3):
        assert np.array_equal(back.factor[c], found.factor[c])
    assert [p.name for p in saved.parent.iterdir()] == ["scan_path.npz"], \
        "a part file was left beside it"


def test_a_file_that_is_not_a_correction_is_refused(tmp_path):
    bad = tmp_path / "scan_path.npz"
    bad.write_bytes(b"not an archive")
    with pytest.raises(ValueError):
        scanpath.load(bad)
    np.savez(bad, channels=np.array([0]), factor0=np.array([1.0, 0.0, 1.0]),
             measured_utc=np.array("x"), resolution_dpi=np.int64(0),
             source=np.array(""))
    with pytest.raises(ValueError, match="not usable"):
        scanpath.load(bad)


# --- in the reference ---------------------------------------------------------


def test_a_reference_without_a_correction_is_the_file_it_always_was(tmp_path):
    """Nothing about a reference changes until it is given one."""
    _, _, ref, _ = device()
    ref.save(tmp_path / "plain.npz")
    with np.load(tmp_path / "plain.npz") as z:
        assert "path_channels" not in z and not any(k.startswith("path") for k in z)
    assert ShadingReference.load(tmp_path / "plain.npz").path == {}


def test_a_correction_travels_in_the_reference_an_entry_keeps(tmp_path):
    raw, mask, ref, _ = device()
    found = scanpath.measure(raw, mask, ref)
    ref.with_path(found.factor).save(tmp_path / "shading.npz")
    back = ShadingReference.load(tmp_path / "shading.npz")
    assert sorted(back.path) == [0, 1, 2]
    assert np.array_equal(back.path[1], found.factor[1])
    assert back.without_path().path == {}


def test_the_scan_path_is_not_part_of_what_makes_two_references_the_same():
    """`recalibrate` holds today's reduction to the one kept with an entry; a
    correction attached after the reduction must not make every new entry a
    changed one."""
    raw, mask, ref, _ = device()
    found = scanpath.measure(raw, mask, ref)
    assert library.same_reference(ref, ref.with_path(found.factor))


# --- in the scanner -----------------------------------------------------------


def scanner():
    s = DirectScanner(transport=FakeTransport())
    s.verbose = False
    return s


def kept_correction(tmp_path, width=PPL):
    f = np.ones(width)
    f[240:260] = 1.02
    return ScanPath(factor={c: f.copy() for c in range(3)},
                    measured_utc="2026-12-06T12:00:00Z", resolution_dpi=900)


def test_a_cache_holds_the_reduction_and_a_load_attaches_the_correction(tmp_path):
    _, _, ref, _ = device()
    cache = tmp_path / "calibration" / "shading.npz"
    s = scanner()
    s.shading = ref.with_path(kept_correction(tmp_path).factor)
    assert s.save_shading(cache) == cache
    assert ShadingReference.load(cache).path == {}, "the cache kept the correction"

    scanpath.save(scanpath.path_beside(cache), kept_correction(tmp_path))
    other = scanner()
    loaded = other.load_shading(cache)
    assert sorted(loaded.path) == [0, 1, 2]
    # Said in every entry it corrects, with the bytes' hash, so an entry
    # names which correction its picture was divided by.
    said = other._shading_origin["scan_path"]
    assert said["measured_utc"] == "2026-12-06T12:00:00Z"
    assert len(said["sha256"]) == 64 and said["file"].endswith("scan_path.npz")


def test_a_correction_measured_after_the_cache_still_reaches_a_reuse(tmp_path):
    """Why it is attached on load and not stored in the cache."""
    _, _, ref, _ = device()
    cache = tmp_path / "shading.npz"
    s = scanner()
    s.shading = ref
    s.save_shading(cache)
    assert scanner().load_shading(cache).path == {}
    scanpath.save(scanpath.path_beside(cache), kept_correction(tmp_path))
    assert sorted(scanner().load_shading(cache).path) == [0, 1, 2]


def test_a_damaged_correction_is_left_out_and_does_not_stop_the_scan(tmp_path):
    _, _, ref, _ = device()
    cache = tmp_path / "shading.npz"
    s = scanner()
    s.shading = ref
    s.save_shading(cache)
    scanpath.path_beside(cache).write_bytes(b"cut short")
    assert scanner().load_shading(cache).path == {}


def test_a_correction_measured_for_another_sensor_is_left_out(tmp_path):
    _, _, ref, _ = device()
    cache = tmp_path / "shading.npz"
    s = scanner()
    s.shading = ref
    s.save_shading(cache)
    scanpath.save(scanpath.path_beside(cache), kept_correction(tmp_path, width=99))
    assert scanner().load_shading(cache).path == {}


def test_a_new_measurement_is_in_force_at_once_and_kept_beside_the_reference(tmp_path):
    _, _, ref, _ = device()
    cache = tmp_path / "calibration" / "shading.npz"
    s = scanner()
    s.shading = ref
    s.save_shading(cache)
    s.set_scan_path(kept_correction(tmp_path), cache)
    assert sorted(s.shading.path) == [0, 1, 2]
    assert scanpath.path_beside(cache).exists()
    assert ShadingReference.load(cache).path == {}
    # And replaced, not stacked, by the next.
    second = kept_correction(tmp_path)
    second.factor[1][240:260] = 1.03
    s.set_scan_path(second, cache)
    assert s.shading.path[1][250] == pytest.approx(1.03)
    assert scanpath.load(scanpath.path_beside(cache)).factor[1][250] == pytest.approx(1.03)


def test_setting_a_correction_with_no_reference_is_refused(tmp_path):
    with pytest.raises(ScanPathRefused, match="no reference"):
        scanner().set_scan_path(kept_correction(tmp_path), tmp_path / "shading.npz")
