"""`tools/contact_ladder.py`: the arithmetic that grades the sheet's prediction.

Synthetic passes only. The tool reads the stored exposure ladder, which is not
in every checkout and which these tests must not need; what is held here is
that, given passes that really are one picture at different exposures, the
prediction comes out right, that the 8-bit versions cost what rounding to 256
levels costs, and that the report says what it found.
"""

import json

import numpy as np
import pytest

from conftest import load_tool

ladder = load_tool("contact_ladder")


def passes(scales=((1.0, 1.0, 1.0), (1.5, 1.5, 1.5), (2.5, 2.5, 2.5)),
           peak=0.08, seed=5):
    """One synthetic picture seen at several exposures: linear in the scale,
    clipped at the rail, shuffled so the metering inset takes an even share."""
    rng = np.random.default_rng(seed)
    film = rng.random((50, 50, 3)) * np.array([peak, peak * 0.6, peak * 0.4])
    return [{"image": np.clip(film * np.array(s), 0.0, 1.0), "scales": s,
             "name": f"pass{i}"} for i, s in enumerate(scales)]


def test_eight_bit_is_256_levels_and_rounds_rather_than_truncates():
    got = ladder.quantise8(np.array([0.0, 0.5 / 255, 0.6 / 255, 1.0, 1.4]))
    assert got == pytest.approx([0.0, 0.0, 1 / 255, 1.0, 1.0])
    assert np.unique(ladder.quantise8(np.linspace(0, 1, 5000))).size == 256


def test_a_pass_predicts_another_of_the_same_picture_exactly_in_16_bits():
    a, b = passes()[0], passes()[2]
    level, clipped = ladder.predict(a["image"], a["scales"], b["scales"])
    measured_level, measured_clipped = ladder.measure(b["image"])
    assert level == pytest.approx(measured_level, rel=1e-6)
    assert clipped == pytest.approx(measured_clipped, abs=1e-9)


def test_the_prediction_holds_at_the_rail_and_says_so():
    """Past the rail a pass is clipped, and the prediction is clipped the same
    way, at the same fraction of the slice."""
    bright = passes(peak=0.5, scales=((1.0,) * 3, (3.0,) * 3))
    level, clipped = ladder.predict(bright[0]["image"], bright[0]["scales"],
                                    bright[1]["scales"])
    measured_level, measured_clipped = ladder.measure(bright[1]["image"])
    assert clipped[0] > 0.1
    assert level == pytest.approx(measured_level, abs=0.01)
    assert clipped == pytest.approx(measured_clipped, abs=0.01)


def test_the_three_sources_differ_by_what_they_were_made_from():
    pics = passes()
    got = ladder.sources(pics[1]["image"], pics[1]["scales"])
    assert set(got) == set(ladder.VARIANTS)
    sixteen, taken = got["16-bit rung"]
    assert taken == (1.5, 1.5, 1.5) and np.allclose(sixteen, pics[1]["image"])
    eight, _ = got["8-bit rung"]
    assert np.unique(eight).size <= 256
    at_base, base_taken = got["8-bit at base"]
    assert base_taken == (1.0, 1.0, 1.0)
    # Scaled down first: its levels are a third lower than the rung's own,
    # and so sit on fewer of the 256 steps.
    assert at_base.max() == pytest.approx(pics[1]["image"].max() / 1.5,
                                          abs=1 / 255)
    assert np.unique(at_base).size < np.unique(eight).size


def test_compare_makes_a_row_per_variant_target_and_channel():
    rows = ladder.compare(passes())
    assert len(rows) == 3 * 2 * 3
    assert {r["variant"] for r in rows} == set(ladder.VARIANTS)
    sixteen = [r for r in rows if r["variant"] == "16-bit rung"]
    assert max(abs(r["level_error"]) for r in sixteen) < 1e-6


def test_the_dimmest_pass_is_the_source_whatever_order_they_come_in():
    forward = ladder.compare(passes())
    backward = ladder.compare(list(reversed(passes())))
    assert [r["level_error"] for r in forward] == pytest.approx(
        [r["level_error"] for r in backward])


def test_one_pass_alone_predicts_nothing():
    assert ladder.compare(passes()[:1]) == []


def test_the_summary_and_the_words_follow_the_error():
    rows = ladder.compare(passes())
    summary = ladder.summarise(rows)
    assert list(summary) == list(ladder.VARIANTS)
    assert summary["16-bit rung"]["channels"][0]["level_median"] < 1e-6
    assert summary["16-bit rung"]["over_agreement"] == 1.0
    words = ladder.verdict(summary)
    assert len(words) == 3 and "good enough" in words[0]
    assert len(ladder.table(summary)) == 1 + 3 * 3


def test_a_poor_prediction_is_called_poor():
    summary = {"8-bit at base": {
        "channels": [{"level_median": 0.2, "level_p95": 0.4, "clip_median": 0.0,
                      "clip_p95": 0.0, "n": 5}] * 3,
        "over_agreement": 0.5}}
    assert "poor" in ladder.verdict(summary)[0]


def test_a_missing_probe_or_library_is_said_in_words_and_opens_nothing(
        tmp_path, capsys):
    assert ladder.main(["--probe", str(tmp_path / "none.json"),
                        "--library", str(tmp_path)]) == 1
    assert "is not here" in capsys.readouterr().out
    probe = tmp_path / "exposure.json"
    probe.write_text(json.dumps({"passes": []}), encoding="utf-8")
    assert ladder.main(["--probe", str(probe),
                        "--library", str(tmp_path / "library")]) == 1
    assert "is not a folder" in capsys.readouterr().out


def test_a_probe_whose_entries_are_not_in_the_library_finds_nothing(
        tmp_path, capsys):
    probe = tmp_path / "exposure.json"
    probe.write_text(json.dumps({"passes": [
        {"frame": 1, "rung": 0.55, "exposure": [5000, 4000, 3000, 7745]},
        {"frame": 1, "rung": 1.0, "exposure": [9000, 7000, 6000, 7745]},
    ]}), encoding="utf-8")
    (tmp_path / "library").mkdir()
    assert ladder.main(["--probe", str(probe),
                        "--library", str(tmp_path / "library")]) == 1
    out = capsys.readouterr().out
    assert "no entry with exposure" in out and "nothing to compare" in out
