"""`tools/contact_check.py`: the contact sheet's prediction, checked offline
against what a strip's walk, its looks and its scans at one exposure left.

The strip is made by the real software: a walk, two looks and a fixed-exposure
roll run through `ScanSession` with the demo where the scanner stands, so
the folder, the survey, the roll.json and the library entries are the ones the
window writes. What the tool must find in them is held against the numbers the
sheet's own code gives (`contact`), and against the demo's own picture, which
is the synthetic truth: the same film at the exposure it is asked for.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest

from conftest import load_tool
from rps7200 import contact, library, session
from rps7200.demo import DemoScanner
from rps7200.session import Look, Roll, ScanSession
from rps7200.shading import ShadingReference
from test_demo import calibrated_entry

tool = load_tool("contact_check")
TOOL = Path(__file__).resolve().parent.parent / "tools" / "contact_check.py"
FILM = "negative"


@pytest.fixture(autouse=True)
def calibrated(monkeypatch):
    """Every stand-in here has been calibrated, as the window insists on."""
    monkeypatch.setattr(DemoScanner, "_calibrated", True, raising=False)


def a_film_between_clear_margins(lines=120, width=160, margin=14, seed=3):
    """A raw RGBI pass as an entry stores one: a film with a bright patch --
    a twentieth of its slice, which is what metering then exposes for -- between
    two clear margins at the sensor's rail in every channel.

    The margins are what the correction cannot hold under full scale at the
    columns it lifts, so it dims the whole pass (`headroom_scale`), as it dims
    a real strip's: the walk and the looks both carry a dimming that has to be
    undone before their levels are read, and a rail that the corrected picture
    cannot show. The patch is what clips when the exposure is raised a stop.
    """
    rng = np.random.default_rng(seed)
    image = np.empty((lines, width, 4), dtype=np.uint16)
    for c, (low, high) in enumerate(((2000, 7000), (2000, 7000), (700, 2600),
                                     (2000, 7000))):
        image[..., c] = rng.integers(low, high, (lines, width))
    patch = rng.random((lines, width)) < 0.05
    for c in range(3):
        image[..., c][patch] = (24000, 24000, 9000)[c]
    image[:, :margin] = 65535
    image[:, -margin:] = 65535
    return image


def run_session(tmp_path, jobs, source):
    """``jobs`` through a `ScanSession` of their own, the demo standing where
    the scanner stands: the events they made."""
    demo = DemoScanner(root=source, speed=1e9)
    demo.open()
    s = ScanSession(root=str(tmp_path / "lib"), rolls=str(tmp_path / "rolls"),
                    open_scanner=lambda: demo, verbose=False)
    s.start()
    for job in jobs:
        s.submit(job)
    s.shutdown()
    deadline = time.monotonic() + 120
    events = []
    while time.monotonic() < deadline:
        events += s.poll()
        if any(e.kind == "closed" for e in events):
            break
        time.sleep(0.01)
    s.join(timeout=5)
    assert [e.text for e in events if e.kind == "failed"] == []
    return events


def sheet_exposure(results, infrared, **sliders):
    """The exposure the sheet decides from a walk's results as the window holds
    them the moment they arrive: the live picture, with its rail fractions and
    dimming -- not read back from the disk the way the tool reads them."""
    stats = [contact.frame_stats(r.image, (1.0, 1.0, 1.0), rail=r.rail,
                                 headroom_scale=r.headroom_scale)
             for r in results]
    default = contact.default_scales(stats, FILM, infrared, "median")
    return contact.scan_scales(default, contact.Common(rule="median", **sliders),
                               FILM, infrared)


def decision_of(exposure, **sliders):
    """What a `Look` or fixed `Roll` carries of the sheet's decision."""
    return {"blue_gain": exposure.blue_gain,
            "blue_gain_short": exposure.blue_gain_short,
            "limited": list(exposure.limited), "rule": "median",
            "overall": sliders.get("overall", 0.0),
            "channels": list(sliders.get("channels", (0.0, 0.0, 0.0)))}


def build_strip(root):
    """A strip of three places walked, looked at twice -- infrared off, then
    on, the second a stop brighter in the print -- and two of its frames
    scanned at the second one's exposure: ``(root, strip folder, library, walk
    id, the two exposures, what the sheet held live)``."""
    source = root / "source"
    calibrated_entry(source, dpi=300, image=a_film_between_clear_margins())
    out = root / "rolls" / "r"
    events = run_session(root, [Roll(
        dry_run=True, frames=3, start_at=1, prescan_resolution=300, film=FILM,
        infrared=True, meter="none", out=str(out))], source)
    walked = [e.result for e in events if e.kind == "result"
              and e.result.kind == "prescan" and e.result.number]
    assert len(walked) == 3
    walk_id = json.loads((out / "survey.json").read_text())["walk_id"]
    made = []
    for infrared, sliders in ((False, {}), (True, {"overall": -1.0})):
        exposure = sheet_exposure(walked, infrared, **sliders)
        look = contact.look_scales(exposure)
        run_session(root, [Look(
            out=str(out), numbers=(1, 2, 3), exposure_scale=tuple(look.scales),
            exposure={"blue_gain": look.blue_gain, "limited": ["", "", ""],
                      "rule": "median", "overall": sliders.get("overall", 0.0),
                      "channels": [0.0, 0.0, 0.0]},
            film=FILM, infrared=infrared, walk_id=walk_id)], source)
        made.append(exposure)
    # Two frames scanned at the second exposure, the one the sheet commissions.
    exposure = made[1]
    run_session(root, [Roll(
        only=(1, 3), start_at=1, resolution=300, infrared=True, film=FILM,
        meter="fixed", exposure_scale=tuple(exposure.scales),
        exposure=decision_of(exposure, overall=-1.0), prescan_resolution=300,
        out=str(out))], source)
    return root, out, root / "lib", walk_id, made, walked


#: The strip is made once and read by every test that wants one -- four
#: sessions, some six seconds -- under the first such test's isolation
#: (conftest's), and nothing here writes to it. Run alone, a test builds its own.
_BUILT: dict[str, tuple] = {}


@pytest.fixture
def strip(tmp_path_factory):
    if "strip" not in _BUILT:
        _BUILT["strip"] = build_strip(tmp_path_factory.mktemp("check"))
    return _BUILT["strip"]


def checked(strip, *extra):
    """The tool on the strip, read back as JSON: ``(rc, report, numbers)``."""
    root, out, lib, *_ = strip
    done = root / "check.json"
    done.unlink(missing_ok=True)
    text = io.StringIO()
    with contextlib.redirect_stdout(text):
        rc = tool.main([str(out), "--library", str(lib), "--json", str(done),
                        *extra])
    return rc, text.getvalue(), json.loads(done.read_text(encoding="utf-8"))


# -- finding the walk, its looks and its scans --------------------------------


def test_it_finds_the_walk_and_groups_every_look_and_the_scans(strip):
    _root, out, lib, walk_id, _made, _walked = strip
    rc, text, got = checked(strip)
    assert rc == 0
    assert got["walk_id"] == walk_id
    assert [f["number"] for f in got["walk"]] == [1, 2, 3]
    # Every one of the walk's prescans was judged on its rail, and each was
    # dimmed by the margins' clear aperture.
    assert all(f["judged_on_the_rail"] and f["headroom_scale"] < 0.95
               for f in got["walk"])
    assert got["frames_with_a_sample_at_the_raw_rail"] == 0 or all(
        f["entry"] for f in got["walk"])
    groups = got["groups"]
    # Two groups of looks -- infrared off and on, which the sheet shows only
    # the newer of -- and the one of scans.
    assert [(g["kind"], g["infrared"]) for g in groups] == [
        ("look", False), ("look", True), ("scan", True)]
    assert [sorted(f["number"] for f in g["frames"]) for g in groups] == [
        [1, 2, 3], [1, 2, 3], [1, 3]]
    assert "look prescans, group 2 of 2" in text
    assert "scans at one exposure, group 1 of 1" in text
    # What the sheet's own reader would show is the newer look of each place,
    # and the tool read both.
    every = session.look_entries(lib, out, walk_id)
    assert {n: len(v) for n, v in every.items()} == {1: 2, 2: 2, 3: 2}
    assert session.look_prescans(lib, out, walk_id) == {
        n: v[-1] for n, v in every.items()}
    assert {f["entry"] for f in groups[0]["frames"]} == {
        v[0].name for v in every.values()}


def test_the_exposure_rebuilt_from_the_walk_is_the_one_the_passes_were_sent(strip):
    """Rebuilt from the walk's prescans as the disk holds them, it is what the
    sheet decided from the live results -- the dimming and the rail read back
    from the library entries equal those that came with the results -- and
    `contact.look_scales` of it is what each look was sent and took."""
    _root, _out, _lib, _walk_id, made, _walked = strip
    _rc, _text, got = checked(strip)
    off, on, scans = got["groups"]
    for group, exposure in ((off, made[0]), (on, made[1])):
        assert group["same_exposure"], group["apart_stops"]
        assert group["apart_stops"] < 1e-3
        look = contact.look_scales(exposure)
        assert group["rebuilt_sent"] == pytest.approx(look.scales, abs=1e-4)
        assert group["rebuilt_taken"] == pytest.approx(look.taken, abs=1e-4)
        assert group["sent"] == pytest.approx(look.scales, abs=1e-4)
        assert group["taken"] == pytest.approx(look.taken, abs=1e-4)
        assert group["response"] == pytest.approx(exposure.response, abs=1e-4)
    # the scans were sent what the sheet commissions, and rebuild to it
    assert scans["same_exposure"]
    assert scans["sent"] == pytest.approx(made[1].scales, abs=1e-4)
    assert scans["response"] == pytest.approx(made[1].response, abs=1e-4)
    assert scans["decision"] == [
        "median", -1.0, [0.0, 0.0, 0.0]]
    # the infrared-off look is not the scan's exposure, and says so
    assert off["response"] != pytest.approx(scans["response"], rel=0.05)


def test_predicted_and_measured_agree_where_the_demos_own_film_makes_them_so(strip):
    """A look and a scan of the demo's film at the exposure the sheet decided
    hold what the sheet predicted from its walk, to what 8 bits cost the walk:
    the levels, the clipped fraction and every verdict -- the first group
    clipping nothing, the other, a stop brighter, clipping its patch."""
    _rc, _text, got = checked(strip)
    off, on, scans = got["groups"]
    for group in (off, on, scans):
        assert group["same_exposure"]
        for f in group["frames"]:
            p, m = f["predicted"], f["measured"]
            for c in range(3):
                assert p["clipped"][c] == pytest.approx(m["clipped"][c], abs=0.01), c
                if p["clipped"][c] < 0.005 and m["clipped"][c] < 0.005:
                    assert p["levels"][c] == pytest.approx(
                        m["levels"][c], rel=0.05, abs=0.02), c
            for verdict in ("over", "thin", "marked"):
                assert p[verdict] == m[verdict], (group["kind"], f["number"])
        assert all(a["agree"] == a["of"]
                   for a in group["summary"]["agreement"].values())
    assert not any(f["measured"]["over"] for f in off["frames"])
    assert all(f["measured"]["over"] for f in on["frames"])
    clipped = [f["measured"]["clipped"] for f in on["frames"]]
    assert all(max(c) > 0.03 for c in clipped), "the patch clips at a stop up"
    # the scans of the second exposure are the second look's, place for place
    again = {f["number"]: f for f in on["frames"]}
    for f in scans["frames"]:
        assert f["measured"]["clipped"] == pytest.approx(
            again[f["number"]]["measured"]["clipped"], abs=0.01)
    assert off["summary"]["channels"][0]["ratio_median"] == pytest.approx(
        1.0, abs=0.05)


def test_it_judges_a_pass_the_way_the_sheet_does_on_its_rail_and_dimming(strip):
    """The look's clipping is read from the sensor's rail, not the corrected
    picture the dimming has pulled down: its dimming is the walk's, and a
    fraction of blue at the raw rail in the look is the fraction it clips."""
    _rc, _text, got = checked(strip)
    off, on, _scans = got["groups"]
    for group in (off, on):
        for f in group["frames"]:
            assert f["walk_on_the_rail"] and f["measured_on_the_rail"]
            assert f["measured_headroom_scale"] == pytest.approx(
                f["walk_headroom_scale"], abs=0.05)
            for c in range(3):
                assert (f["measured"]["clipped"][c]
                        >= f["measured_source_clipped"][c] - 1e-9)


def test_the_report_has_the_table_the_errors_and_the_words(strip):
    _rc, text, _got = checked(strip)
    for needle in ("walk ", "raw at the rail", "headroom", "level", "clipped",
                   "error, predicted against measured", "verdicts agree on",
                   "good enough to choose an exposure by",
                   "had a sample at the raw rail in the metering slice"):
        assert needle in text, needle
    # plain words and no millimetres, anywhere
    assert " mm" not in text and "millimetre" not in text


# -- an exposure that does not rebuild ----------------------------------------


def test_a_look_taken_at_another_exposure_than_it_says_is_said_and_judged_where_it_was_taken(
        tmp_path):
    """A walk changed since its look was taken (or code that moved) rebuilds
    another exposure than the one sent: the tool says so, by how many stops,
    and predicts at the exposure the look was *taken* at -- the response
    scaled by what was sent over what was rebuilt -- so the comparison is
    still made at one exposure."""
    source = tmp_path / "source"
    calibrated_entry(source, dpi=300, image=a_film_between_clear_margins())
    out = tmp_path / "rolls" / "r"
    events = run_session(tmp_path, [Roll(
        dry_run=True, frames=3, start_at=1, prescan_resolution=300, film=FILM,
        infrared=False, meter="none", out=str(out))], source)
    walked = [e.result for e in events if e.kind == "result"
              and e.result.kind == "prescan" and e.result.number]
    walk_id = json.loads((out / "survey.json").read_text())["walk_id"]
    # taken a stop dimmer than the decision it claims: a print a stop brighter
    # than the sheet's, which takes the negative a stop less exposure
    exposure = sheet_exposure(walked, False, overall=1.0)
    look = contact.look_scales(exposure)
    run_session(tmp_path, [Look(
        out=str(out), numbers=(1, 2, 3), exposure_scale=tuple(look.scales),
        exposure={"blue_gain": look.blue_gain, "limited": ["", "", ""],
                  "rule": "median", "overall": 0.0, "channels": [0.0, 0.0, 0.0]},
        film=FILM, infrared=False, walk_id=walk_id)], source)
    json_file = tmp_path / "out.json"
    text = io.StringIO()
    with contextlib.redirect_stdout(text):
        rc = tool.main([str(out), "--library", str(tmp_path / "lib"),
                        "--json", str(json_file)])
    got = json.loads(json_file.read_text())["groups"][0]
    assert rc == 0
    assert not got["same_exposure"]
    assert got["apart_stops"] == pytest.approx(1.0, abs=0.05)
    assert "DO NOT REBUILD IT" in text.getvalue()
    # judged at what the look was taken at, not at the rebuild
    assert got["response"] == pytest.approx(exposure.response, rel=1e-3)
    for f in got["frames"]:
        for c in range(3):
            assert f["predicted"]["clipped"][c] == pytest.approx(
                f["measured"]["clipped"][c], abs=0.01)
            if f["measured"]["clipped"][c] < 0.005:
                assert f["predicted"]["levels"][c] == pytest.approx(
                    f["measured"]["levels"][c], rel=0.05, abs=0.02)


# -- what is left out ----------------------------------------------------------


def test_a_blank_place_is_left_out_of_the_walk_and_of_the_comparison(
        tmp_path):
    source = tmp_path / "source"
    calibrated_entry(source, dpi=300, image=a_film_between_clear_margins())
    out = tmp_path / "rolls" / "r"
    events = run_session(tmp_path, [Roll(
        dry_run=True, frames=3, start_at=1, prescan_resolution=300, film=FILM,
        infrared=False, meter="none", out=str(out))], source)
    walked = [e.result for e in events if e.kind == "result"
              and e.result.kind == "prescan" and e.result.number]
    walk_id = json.loads((out / "survey.json").read_text())["walk_id"]
    exposure = sheet_exposure(walked, False)
    look = contact.look_scales(exposure)
    run_session(tmp_path, [Look(
        out=str(out), numbers=(1, 2, 3), exposure_scale=tuple(look.scales),
        exposure={"blue_gain": look.blue_gain, "limited": ["", "", ""],
                  "rule": "median", "overall": 0.0, "channels": [0.0, 0.0, 0.0]},
        film=FILM, infrared=False, walk_id=walk_id)], source)
    survey = json.loads((out / "survey.json").read_text())
    for record in survey["frames"]:
        if record["number"] == 2:
            record.setdefault("registration", {})["blank"] = True
    (out / "survey.json").write_text(json.dumps(survey), encoding="utf-8")
    json_file = tmp_path / "out.json"
    assert tool.main([str(out), "--library", str(tmp_path / "lib"),
                      "--json", str(json_file)]) == 0
    got = json.loads(json_file.read_text())
    assert got["blank"] == [2]
    assert [f["number"] for f in got["walk"]] == [1, 3]
    group = got["groups"][0]
    assert [f["number"] for f in group["frames"]] == [1, 3]
    assert group["left_out"] == [{"number": 2, "why": "blank"}]


def test_a_walk_with_no_look_and_no_scan_is_reported_and_refused_in_words(
        tmp_path, capsys):
    source = tmp_path / "source"
    calibrated_entry(source, dpi=300, image=a_film_between_clear_margins())
    out = tmp_path / "rolls" / "r"
    run_session(tmp_path, [Roll(
        dry_run=True, frames=2, start_at=1, prescan_resolution=300, film=FILM,
        infrared=False, meter="none", out=str(out))], source)
    rc = tool.main([str(out), "--library", str(tmp_path / "lib")])
    text = capsys.readouterr().out
    assert rc == 1
    assert "2 places judged" in text
    assert "no look prescan of this walk" in text
    assert "Prescan again at this exposure" in text


def test_a_roll_of_strips_is_asked_for_a_strip_and_nothing_is_read(tmp_path, capsys):
    roll = tmp_path / "rolls" / "r"
    (roll / "strip-01").mkdir(parents=True)
    (roll / "strip-02").mkdir()
    (roll / library.STRIPS_INDEX).write_text("{}", encoding="utf-8")
    (tmp_path / "lib").mkdir()
    rc = tool.main([str(roll), "--library", str(tmp_path / "lib")])
    text = capsys.readouterr().out
    assert rc == 1
    assert "strip-01" in text and "strip-02" in text and "Nothing was read" in text


@pytest.mark.parametrize("what", ["strip", "library", "json", "json inside"])
def test_a_missing_folder_is_refused_before_anything_is_read(tmp_path, capsys, what):
    strip_folder = tmp_path / "rolls" / "r"
    strip_folder.mkdir(parents=True)
    (strip_folder / "survey.json").write_text("{}", encoding="utf-8")
    lib = tmp_path / "lib"
    lib.mkdir()
    args = {"strip": [str(tmp_path / "nowhere"), "--library", str(lib)],
            "library": [str(strip_folder), "--library", str(tmp_path / "none")],
            "json": [str(strip_folder), "--library", str(lib), "--json",
                     str(tmp_path / "missing" / "out.json")],
            # a file written among what is read would change what is read
            "json inside": [str(strip_folder), "--library", str(lib), "--json",
                            str(lib / "out.json")]}[what]
    assert tool.main(args) == 1
    assert "Nothing was read" in capsys.readouterr().out
    assert not (tmp_path / "missing").exists(), "no folder is made"
    assert not (lib / "out.json").exists()


# -- reading nothing but what is there ----------------------------------------


def tree(*roots):
    """Every file under ``roots`` with its size and mtime: what a read leaves
    exactly as it was."""
    return sorted((str(p), p.stat().st_size, p.stat().st_mtime_ns)
                  for r in roots for p in Path(r).rglob("*") if p.is_file())


def test_it_opens_no_device_and_writes_nothing_but_the_json_it_is_asked_for(
        strip, monkeypatch, tmp_path):
    from rps7200 import usb_transport
    from rps7200.direct import DirectScanner

    _root, out, lib, *_ = strip

    def forbidden(*_args, **_kwargs):
        raise AssertionError("the tool reached for a device")

    monkeypatch.setattr(usb_transport.Transport, "__init__", forbidden)
    monkeypatch.setattr(usb_transport.Transport, "open", forbidden)
    monkeypatch.setattr(DirectScanner, "open", forbidden)
    monkeypatch.setattr(DemoScanner, "open", forbidden)
    before = tree(out, lib)
    # and no lock is taken: the lock folder is empty after it as before
    locks = tmp_path / "locks"
    monkeypatch.setenv("RPS7200_LOCKS", str(locks))
    done = tmp_path / "check.json"
    assert tool.main([str(out), "--library", str(lib), "--json", str(done)]) == 0
    assert tree(out, lib) == before
    assert done.is_file() and not list(tmp_path.glob("*.tmp"))
    assert not locks.exists() or not any(locks.iterdir())
    assert json.loads(done.read_text())["groups"]


def test_it_runs_as_a_script(strip, tmp_path):
    """From another folder, as `uv run python tools/contact_check.py` is run:
    the repo root it puts on the path is what finds `rps7200` and `tools`."""
    helped = subprocess.run([sys.executable, str(TOOL), "--help"],
                            capture_output=True, text=True, cwd=tmp_path,
                            timeout=120)
    assert helped.returncode == 0
    assert "usage:" in helped.stdout and "--library" in helped.stdout
    assert "--json" in helped.stdout and "--walk-id" in helped.stdout
    _root, out, lib, *_ = strip
    ran = subprocess.run(
        [sys.executable, str(TOOL), str(out), "--library", str(lib)],
        capture_output=True, text=True, cwd=tmp_path, timeout=300,
        env={**os.environ, "RPS7200_DEBUG": ""})
    assert ran.returncode == 0, ran.stderr
    assert "look prescans, group 1 of 2" in ran.stdout


# -- the pieces ---------------------------------------------------------------


def test_the_blank_rule_is_the_windows():
    """`tools/gui.is_blank` reads a result's registration; this file cannot
    import it without a display, so the two are held to one answer."""
    gui = load_tool("gui")

    class Result:
        def __init__(self, registration):
            self.registration = registration

    for registration in ({"blank": True}, {"blank": False}, {}, None,
                         {"contrast": 0.01}):
        assert tool.is_blank({"registration": registration}) == gui.is_blank(
            Result(registration)), registration


def test_block_mean_averages_whole_blocks_and_drops_the_remainder():
    rng = np.random.default_rng(1)
    picture = rng.random((150, 41, 3), dtype=np.float32)
    got = tool.block_mean(picture, 6)           # 25 x 6 rows: more than a chunk
    assert got.shape == (25, 6, 3) and got.dtype == np.float32
    want = picture[:150, :36].reshape(25, 6, 6, 6, 3).mean(axis=(1, 3))
    assert np.allclose(got, want, atol=1e-6)
    assert tool.block_mean(picture, 1) is picture


def test_a_scan_above_the_prescans_dpi_is_read_at_its_scale_and_its_clipping_is_a_floor(
        tmp_path):
    """Averaged in blocks by the whole number of times it is more, the rail
    fractions with the picture: a block is at the rail only where every sample
    in it was."""
    reference = ShadingReference(
        ref={c: np.full(12, 30000.0) for c in range(3)},
        mean={c: 30000.0 for c in range(3)}, pixels_per_line=12)
    raw = np.full((12, 12, 3), 9000, dtype=np.uint16)
    raw[:, :9] = 65535         # a block of columns at the rail, and half of one
    entry = library.save(raw, {"resolution_dpi": 1800, "channels": 3,
                               "width": 12, "height": 12, "depth": 16},
                         root=tmp_path / "lib", reference=reference)
    here = tool.read_pass(entry, (1.0, 1.0, 1.0), 1800, 300)
    assert here.step == 6 and here.on_the_rail
    # the 9 railed columns are 3/4 of the pass; the blocks wholly at the rail
    # are 1 of 2 columns of them: the floor
    assert here.stats.source_clipped[0] == pytest.approx(0.5)
    at_300 = tool.read_pass(entry, (1.0, 1.0, 1.0), 300, 300)
    assert at_300.step == 1
    assert at_300.stats.source_clipped[0] > 0.7 > here.stats.source_clipped[0]


def test_summarise_takes_levels_only_where_neither_side_clipped():
    def frame(p_level, m_level, p_clip=0.0, m_clip=0.0, **verdicts):
        side = lambda level, clip: {                    # noqa: E731
            "levels": [level] * 3, "clipped": [clip] * 3, "over": clip > 0.005,
            "thin": False, "marked": clip > 0.005}
        return {"predicted": side(p_level, p_clip),
                "measured": side(m_level, m_clip)}

    rows = [frame(0.8, 0.8), frame(0.88, 0.8), frame(0.6, 0.8),
            frame(1.0, 1.0, 0.2, 0.3)]
    got = tool.summarise(rows)
    red = got["channels"][0]
    # the clipped place is no level reading, but is a clipped-fraction one
    assert red["n"] == 4 and red["n_level"] == 3
    stops = [0.0, np.log2(1.1), np.log2(0.75)]
    assert red["ratio_median"] == pytest.approx(1.0)
    assert red["stops_bias"] == pytest.approx(0.0)
    assert red["stops_median"] == pytest.approx(np.log2(1.1))
    assert red["stops_p95"] == pytest.approx(np.percentile(np.abs(stops), 95))
    assert red["clip_bias_pt"] == pytest.approx(0.0)
    assert red["clip_p95_pt"] == pytest.approx(np.percentile([0, 0, 0, 10], 95))
    assert got["agreement"]["over"] == {"agree": 4, "of": 4}


def test_a_response_is_moved_to_where_the_pass_was_taken():
    exposure = contact.scan_scales([3.0, 4.0, 5.0], contact.Common(), FILM, False)
    moved = tool.retargeted(exposure, (6.0, 4.0, 2.5), (3.0, 4.0, 5.0))
    assert moved.response == pytest.approx(
        (exposure.response[0] * 2, exposure.response[1],
         exposure.response[2] * 0.5))
    assert moved.limited == exposure.limited
    assert tool.stops_apart((6.0, 4.0, 2.5), (3.0, 4.0, 5.0)) == pytest.approx(1.0)
