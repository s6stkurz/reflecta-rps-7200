"""The GUI tour's judgement of a frame: what it calls a band, blank or shifted.

The tour itself opens a window and is run by hand, or by the demo-gui-tester
agent; these hold the measures its verdicts rest on. A measure that passes a
band is a tour that calls a broken prescan clean. And how it waits for the
window: a tour that looks too soon fails a window that works.
"""
import json
import queue
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from conftest import load_tool

tour = load_tool("gui_tour")


def grain(height=40, width=60, seed=0, dtype=np.uint16):
    """A picture no two of whose neighbouring columns are equal, as film is."""
    rng = np.random.default_rng(seed)
    base = np.linspace(4000, 30000, width)[None, :, None]
    return (base + rng.normal(0, 300, (height, width, 3))).clip(
        0, 65535).astype(dtype)


def test_a_picture_with_grain_is_clean():
    problems, facts = tour.frame_problems(grain())
    assert problems == [], problems
    assert facts["repeated_columns"]["longest"] == 0


def test_an_edge_column_repeated_is_a_band():
    """What the demo once drew where the film moved: the last column, again
    and again, down one side of every aimed frame."""
    picture = grain()
    picture[:, -16:] = picture[:, -17:-16]
    problems, facts = tour.frame_problems(picture)
    assert any("band of 17" in p for p in problems), problems
    assert facts["repeated_columns"]["right"] == 16


def test_a_mirrored_strip_has_no_run_and_is_left_to_the_bit_check():
    """A mirror repeats one column, at the fold. It is caught by comparing
    with the stored source, not by this measure -- which is why both run."""
    picture = grain()
    picture[:, -8:] = picture[:, -9:-17:-1]
    problems, _ = tour.frame_problems(picture)
    assert not any("band" in p for p in problems), problems


def test_a_flat_bar_at_an_edge_is_found():
    picture = grain()
    picture[:, :4] = 0
    problems, _ = tour.frame_problems(picture)
    assert any("flat bar" in p for p in problems), problems


def test_a_blank_picture_is_blank():
    problems, _ = tour.frame_problems(np.full((40, 60, 3), 900, np.uint16))
    assert any(p.startswith("blank") for p in problems), problems


def test_a_picture_drawn_twice_its_size_is_not_a_band_on_screen():
    """Nearest-neighbour doubles every column, which is not a band there."""
    shown = np.repeat(grain(dtype=np.uint8), 2, axis=1)
    problems, _ = tour.frame_problems(shown, rail=False,
                                      band=tour.SHOT_BAND_COLUMNS)
    assert problems == [], problems


def test_the_rail_is_counted_per_channel():
    picture = grain()
    picture[:10, :, 2] = 65535
    _, facts = tour.frame_problems(picture)
    assert facts["rail_top"][2] == 0.25 and facts["rail_top"][0] == 0.0


def test_a_known_shift_is_found_between_two_views():
    picture = grain(width=200)
    moved = np.roll(picture, 12, axis=1)
    assert tour._column_shift(picture, moved)[0] == 12
    assert tour._column_shift(picture, picture) == (0, 1.0)


# --- a band the stored source has -------------------------------------------


def test_a_flat_bar_the_source_has_at_those_columns_is_the_sources():
    """The 1800 dpi RGBI entry the demo shows first is clipped to 65535 in
    every row of its last eight columns, and stays flat through correction:
    the tour called its pass an invented band on every run. Flat, and not
    identical: each column is divided by its own gain."""
    picture = grain()
    picture[:, -4:] = np.array([63189, 63062, 63300, 63795])[None, :, None]
    inherited = np.zeros(picture.shape[1], bool)
    inherited[-8:] = True
    problems, facts = tour.frame_problems(picture, inherited=inherited)
    assert problems == [], problems
    assert facts["flat_from_source"] == {"left": 0, "right": 4}


def test_a_flat_bar_one_column_wider_than_the_sources_is_the_windows():
    picture = grain()
    picture[:, -9:] = np.arange(60000, 60900, 100)[None, :, None]
    inherited = np.zeros(picture.shape[1], bool)
    inherited[-8:] = True
    problems, facts = tour.frame_problems(picture, inherited=inherited)
    assert any("flat bar" in p for p in problems), problems
    assert "flat_from_source" not in facts


def test_a_flat_bar_where_the_source_is_flat_elsewhere_is_still_found():
    picture = grain()
    picture[:, :4] = 0
    inherited = np.zeros(picture.shape[1], bool)
    inherited[-8:] = True
    problems, _ = tour.frame_problems(picture, inherited=inherited)
    assert any("flat bar" in p for p in problems), problems


def _demo_pass(tmp_path, monkeypatch, stored, fit_shape):
    """A stored entry, and a demo pass's entry that names it and its fit."""
    import rps7200.library as library

    source_root = tmp_path / "stored"
    source = source_root / "20260924T100319Z_stored"
    source.mkdir(parents=True)
    (source / "scan.json").write_text("{}", encoding="utf-8")
    passed = tmp_path / "tour" / "20261009T000000Z_pass"
    passed.mkdir(parents=True)
    record = {"scan": {"demo_source": {"entry": source.name,
                                       "file": "scan.tif"},
                       "demo_fit": {"source_shape": list(stored.shape[:2]),
                                    "shape": list(fit_shape)}}}
    (passed / "scan.json").write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setattr(tour, "SOURCE", source_root)
    monkeypatch.setattr(tour, "_CORRECTED", {})
    read = []

    def corrected(entry):
        read.append(Path(entry).name)
        return stored, {}
    monkeypatch.setattr(library, "corrected", corrected)
    return passed, read


def test_the_source_is_read_where_the_pass_drew_each_column(tmp_path,
                                                            monkeypatch):
    """Through the fit and the window's stride: a pass of the stored shape,
    shown at every second column, has the source's last eight flat columns
    as its last four."""
    stored = grain(height=60, width=80)
    stored[:, -8:] = 63000
    passed, read = _demo_pass(tmp_path, monkeypatch, stored, (60, 80))
    flat = tour.source_flat(passed, (30, 40, 3))
    assert flat is not None and flat.shape == (40,)
    assert list(np.flatnonzero(flat)) == [36, 37, 38, 39]
    full = tour.source_flat(passed, (60, 80, 3))
    assert full is not None and list(np.flatnonzero(full)) == list(range(72, 80))
    assert read == ["20260924T100319Z_stored"]          # read once, then kept


def test_a_pass_fitted_to_another_size_is_followed_to_its_columns(
        tmp_path, monkeypatch):
    """A 900 dpi pass of an 1800 dpi entry shows every second stored column."""
    stored = grain(height=60, width=80)
    stored[:, -8:] = 63000
    passed, _ = _demo_pass(tmp_path, monkeypatch, stored, (30, 40))
    flat = tour.source_flat(passed, (30, 40, 3))
    assert flat is not None and list(np.flatnonzero(flat)) == [36, 37, 38, 39]


def test_a_picture_that_cannot_be_traced_to_its_columns_excuses_nothing(
        tmp_path, monkeypatch):
    """Turned a quarter, its columns are the pass's rows."""
    stored = grain(height=60, width=80)
    stored[:, -8:] = 63000
    passed, _ = _demo_pass(tmp_path, monkeypatch, stored, (60, 80))
    assert tour.source_flat(passed, (80, 60, 3)) is None


def test_on_screen_only_the_channel_shown_is_asked(tmp_path, monkeypatch):
    """The demo's first entry has green and blue clipped across far more of
    its right edge than all three together, and the G and B views drew that
    as a flat bar of 93 and 108 screen columns, called invented."""
    stored = grain(height=60, width=80)
    stored[:, -20:, 1] = np.arange(60000, 62000, 100)[None, :]
    passed, _ = _demo_pass(tmp_path, monkeypatch, stored, (60, 80))
    # At half size, from the origin: screen column i shows stored column 2i.
    view = dict(entry=passed, working=(60, 80, 3), view=(40, 30, 0.5, 0, 0),
                invert=False, cuts=None, depth=16)
    green = tour.screen_flat(channel="G", **view)
    assert green is not None and green.shape == (40,)
    # Stored columns 60-79 are screen columns 30-39, and one either side
    # is allowed for.
    assert list(np.flatnonzero(green)) == list(range(29, 40))
    red = tour.screen_flat(channel="R", **view)
    assert red is not None and not red.any()
    shot = np.repeat(stored[::2, ::2, 1:2] // 257, 3, axis=2).astype(np.uint8)
    problems, facts = tour.frame_problems(shot, rail=False,
                                          band=tour.SHOT_BAND_COLUMNS,
                                          inherited=green)
    assert problems == [] and facts["flat_from_source"]["right"] == 10
    assert tour._verdict(problems, facts)[0] == "warn"


def test_on_screen_a_bar_wider_than_the_sources_is_found(tmp_path,
                                                         monkeypatch):
    stored = grain(height=60, width=80)
    stored[:, -20:, 1] = np.arange(60000, 62000, 100)[None, :]
    passed, _ = _demo_pass(tmp_path, monkeypatch, stored, (60, 80))
    green = tour.screen_flat(entry=passed, working=(60, 80, 3),
                             view=(40, 30, 0.5, 0, 0), channel="G",
                             invert=False, cuts=None, depth=16)
    shot = np.repeat(stored[::2, ::2, 1:2] // 257, 3, axis=2).astype(np.uint8)
    shot[:, -13:] = np.arange(100, 230, 10)[None, :, None]
    problems, _ = tour.frame_problems(shot, rail=False,
                                      band=tour.SHOT_BAND_COLUMNS,
                                      inherited=green)
    assert any("flat bar" in p for p in problems), problems


def test_a_pass_from_no_stored_entry_excuses_nothing(tmp_path):
    passed = tmp_path / "card"
    passed.mkdir()
    (passed / "scan.json").write_text(json.dumps(
        {"scan": {"demo_source": {"entry": None, "file": None}}}),
        encoding="utf-8")
    assert tour.source_flat(passed, (30, 40, 3)) is None


# --- a pass taken at another exposure ---------------------------------------


def _exposed_demo_pass(tmp_path, monkeypatch, scale):
    """A real demo pass at ``scale``, filed as the window files one, beside
    the stored entry it was drawn from, which the tour reads from `SOURCE`."""
    from rps7200 import library
    from rps7200.demo import DemoScanner
    from rps7200.library import FilmNotes
    from test_demo import calibrated_entry

    root = tmp_path / "stored"
    calibrated_entry(root)
    monkeypatch.setattr(DemoScanner, "_calibrated", True, raising=False)
    s = DemoScanner(root, speed=1e9)
    s.open()
    _image, meta = s.scan(resolution=900, infrared=False, keep_raw=True,
                          exposure_scale=scale)
    capture = s.capture_record()
    s.close()
    out = library.save(s.last_pixels_raw, meta, root=tmp_path / "tour",
                       film=FilmNotes(), **capture)
    monkeypatch.setattr(tour, "SOURCE", root)
    for name in ("_SOURCES", "_CORRECTED", "_CALIBRATIONS", "_EXPOSED"):
        monkeypatch.setattr(tour, name, {})
    return out


def test_a_pass_at_the_base_exposure_is_judged_against_the_stored_pixels(
        tmp_path, monkeypatch):
    out = _exposed_demo_pass(tmp_path, monkeypatch, 1.0)
    status, detail, _facts = tour.bit_true(out)
    assert status == "pass", detail
    assert "exposed" not in detail, "nothing was replayed"


def test_a_pass_at_another_exposure_is_judged_after_replaying_the_scaling(
        tmp_path, monkeypatch):
    out = _exposed_demo_pass(tmp_path, monkeypatch, [2.0, 1.0, 0.5])
    status, detail, facts = tour.bit_true(out)
    assert status == "pass", detail
    assert "exposed at x2/1/0.5" in detail
    assert facts["rail_top_pass"] == facts["rail_top_source"], (
        "the rail the source has once it is exposed alike")


def test_a_scaling_the_record_does_not_name_is_a_difference_from_the_source(
        tmp_path, monkeypatch):
    """The replay is the record's, not a tolerance: a pass whose pixels moved
    and whose record says it did not is the stand-in lying."""
    out = _exposed_demo_pass(tmp_path, monkeypatch, 2.0)
    record_file = out / "scan.json"
    record = json.loads(record_file.read_text(encoding="utf-8"))
    record["extra"]["demo_fit"]["exposure"]["applied"] = False
    record_file.write_text(json.dumps(record), encoding="utf-8")
    status, detail, _facts = tour.bit_true(out)
    assert status == "fail" and "pixels differ" in detail, (status, detail)


def test_the_source_a_flat_bar_is_excused_by_is_the_one_exposed_alike(
        tmp_path, monkeypatch):
    """Doubled, the stored picture clips in whole columns the unexposed one
    does not: those flat columns are the source's, and are excused."""
    out = _exposed_demo_pass(tmp_path, monkeypatch, 4.0)
    plain = tour._source_of(out)
    assert plain is not None
    stored, source_shape, pass_shape = plain
    assert source_shape == pass_shape
    plain_top = (stored >= 65535).mean()
    assert plain_top > 0, "the fixture clips at x4"
    # What the pass drew, corrected, is what it is excused against.
    from rps7200 import library
    assert np.array_equal(np.asarray(library.corrected(out)[0]), stored)


def test_exposure_factors_are_replayed_only_where_something_moved():
    assert tour._exposure_of({}) is None
    assert tour._exposure_of({"exposure": {"applied": False,
                                           "factors": [1.0, 1.0, 1.0]}}) is None
    assert tour._exposure_of({"exposure": {"applied": True,
                                           "factors": [2, 1.0, 0.5]}}) == [
        2.0, 1.0, 0.5]


# --- waiting for the window -------------------------------------------------


def test_nothing_a_tour_keeps_hides_one_of_its_steps(tmp_path):
    """An attribute named like a step replaces it on the instance: one did,
    and "views and zoom" failed as "'dict' object is not callable"."""
    t = tour.Tour(SimpleNamespace(), None, tmp_path, "main")
    hidden = [name for name, value in vars(tour.Tour).items()
              if callable(value) and name in vars(t)]
    assert hidden == []


class _Root:
    """A root whose event loop has nothing to do, for waits that need none."""

    def update(self):
        pass


def test_idle_waits_for_the_writer_and_the_windows_own_writing(tmp_path):
    """A job ends before its passes are filed: the session's writer files
    them after, and the window's Save all and Export write on threads of
    their own. The tour looked for entries and files as the job ended, and
    found none -- an Export of a stopped roll with nothing to export."""
    writer = SimpleNamespace(queue=queue.Queue())
    writer.queue.put("a pass")
    session = SimpleNamespace(_writer=writer, _events=queue.Queue(),
                              outstanding=lambda: ())
    release = threading.Event()
    exporting = threading.Thread(target=release.wait, name="export-rolls",
                                 daemon=True)
    exporting.start()
    app = SimpleNamespace(busy=False, session=session, _writing=[exporting])
    t = tour.Tour(app, _Root(), tmp_path, "main")
    assert t.still_going() == [
        "1 pass(es) the session's writer has not filed",
        "the window writing (export-rolls)"]

    def finish():
        time.sleep(0.3)
        writer.queue.get()
        writer.queue.task_done()
        session._events.put("filed")
        time.sleep(0.3)
        session._events.get()
        release.set()
    threading.Thread(target=finish, daemon=True).start()
    started = time.monotonic()
    assert t.idle(timeout=10)
    assert time.monotonic() - started >= 0.6
    assert t.checks == []


def test_idle_that_runs_out_says_what_it_waited_for(tmp_path):
    writer = SimpleNamespace(queue=queue.Queue())
    writer.queue.put("a pass")
    app = SimpleNamespace(busy=False, _writing=[],
                          session=SimpleNamespace(_writer=writer,
                                                  _events=queue.Queue(),
                                                  outstanding=lambda: ()))
    t = tour.Tour(app, _Root(), tmp_path, "main")
    t.current = "prescan and scan"
    assert not t.idle(timeout=0.2)
    [check] = t.checks
    assert check["step"] == "prescan and scan" and check["status"] == "fail"
    assert "the session's writer has not filed" in check["detail"]



def test_still_going_counts_what_the_session_holds(tmp_path):
    """A job handed over is the session's from that moment
    (`ScanSession.outstanding`); the window's own copy of the queue, a tick
    behind it, is gone. A stand-in session that has no count is nothing
    queued."""
    session = SimpleNamespace(_writer=None, _events=queue.Queue(),
                              outstanding=lambda: ("a scan", "a roll"))
    app = SimpleNamespace(busy=False, session=session, _writing=[])
    t = tour.Tour(app, _Root(), tmp_path, "main")
    assert t.still_going() == ["2 job(s) queued or running"]
    app.session = SimpleNamespace(_writer=None, _events=queue.Queue())
    assert t.still_going() == []

@pytest.fixture
def tk_root():
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError as exc:                       # no display
        pytest.skip(f"no display: {exc}")
    root.withdraw()
    try:
        yield root
    finally:
        root.destroy()


def test_a_window_is_handed_over_once_its_buttons_are_drawn(tmp_path,
                                                            tk_root):
    """The calibration prompt exists as soon as it is made and is drawn only
    once the event loop runs. Handed over at once, the press into it found
    "there are []", and the unattended tour stopped at its first prompt."""
    import tkinter as tk

    t = tour.Tour(SimpleNamespace(), tk_root, tmp_path, "main")
    prompt = tk.Toplevel(tk_root)
    prompt.title("Calibrate first")
    pressed = []
    tk.Button(prompt, text="Calibrate now",
              command=lambda: pressed.append(1)).pack()
    assert t.buttons(prompt) == []                   # made, not yet drawn
    found = t.top("Calibrate")
    assert found is prompt
    t.press("Calibrate now", found)
    assert pressed == [1]


def test_a_press_waits_for_its_button_to_be_drawn(tmp_path, tk_root):
    import tkinter as tk

    t = tour.Tour(SimpleNamespace(), tk_root, tmp_path, "main")
    window = tk.Toplevel(tk_root)
    window.title("Rolls")
    tk.Button(window, text="Open").pack()
    pressed = []
    tk_root.after(300, lambda: tk.Button(
        window, text="Delete", command=lambda: pressed.append(1)).pack())
    t.press("Delete", t.top("Rolls"))
    assert pressed == [1]


def test_a_window_that_never_draws_a_button_is_named(tmp_path, tk_root):
    import tkinter as tk

    t = tour.Tour(SimpleNamespace(), tk_root, tmp_path, "main")
    empty = tk.Toplevel(tk_root)
    empty.title("Calibrate first")
    tk.Label(empty, text="nothing to press").pack()
    with pytest.raises(LookupError, match="'Calibrate first' did not show "
                                          "its buttons within 0 s"):
        t.top("Calibrate", timeout=0.3)
    with pytest.raises(LookupError, match="no button 'Calibrate now' in "
                                          "'Calibrate first' after waiting"):
        t.press("Calibrate now", empty, timeout=0.3)


def test_a_roll_of_strips_and_one_of_its_strips_are_selected(tmp_path,
                                                             tk_root):
    """The Rolls window is a tree: a roll of strips reads "tour-strips · 2
    strips", its strips under it, and the tour selects either."""
    import tkinter as tk
    from tkinter import ttk

    t = tour.Tour(SimpleNamespace(), tk_root, tmp_path, "main")
    window = tk.Toplevel(tk_root)
    tree = ttk.Treeview(window, columns=("roll",), show="tree headings")
    tree.pack()
    tree.insert("", "end", iid="r0", values=("walk",))
    tree.insert("", "end", iid="r1", values=("tour-strips · 2 strips",))
    tree.insert("r1", "end", iid="r1s0", values=("strip 1 · 1-6",))
    tree.insert("r1", "end", iid="r1s1", values=("strip 2 · 7-12",))
    t.select_roll(window, "tour-strips")
    assert tree.selection() == ("r1",)
    t.select_roll(window, "tour-strips", strip=2)
    assert tree.selection() == ("r1s1",)
    t.select_roll(window, "walk")
    assert tree.selection() == ("r0",)
    with pytest.raises(LookupError, match="no row for strip 3"):
        t.select_roll(window, "tour-strips", strip=3)


def test_send_prints_an_answer_a_cp1252_console_cannot_show(tmp_path,
                                                            monkeypatch):
    """The window's words carry marks a cp1252 console has no glyph for (an
    "i" in a circle, a middle dot): `send` died printing an answer it had
    got. It prints what the console can show and returns 0."""
    import io
    import sys

    folder = tmp_path / "tour"
    (folder / "cmd").mkdir(parents=True)
    (folder / "answers").mkdir()
    (folder / "serving").write_text("", encoding="utf-8")

    def answer_appears(*_):
        for staged in (folder / "cmd").glob("*.py"):
            (folder / "answers" / f"{staged.stem}.txt").write_text(
                "ⓘ strip 2 · 3\n", encoding="utf-8")

    raw = io.BytesIO()
    console = io.TextIOWrapper(raw, encoding="cp1252", errors="strict")
    monkeypatch.setattr(sys, "stdin", io.StringIO("print(1)"))
    monkeypatch.setattr(sys, "stdout", console)
    monkeypatch.setattr(tour.time, "sleep", answer_appears)
    assert tour.send(folder, timeout=5) == 0
    console.flush()
    assert b"strip 2" in raw.getvalue()


# --- the contact sheet's one exposure: judging a thumbnail with red marks ---


def _replay(rule="median", overall=0.0, channels=(0.0, 0.0, 0.0), count=4,
            film="negative", infrared=False, rails=None):
    """`tour.replay_common` of a synthetic negative strip, nothing painted.

    ``rails`` gives a frame the sheet's raw for it, by number:
    ``(rail fractions, headroom_scale)`` of its walked prescan, which
    the cell holds as the tour reads it from the sheet (`Tour.common_cells`)."""
    from conftest import negative_prescan
    from rps7200 import contact, preview

    def cell(n):
        image = negative_prescan(float(n), seed=n)
        pixels = preview.sample(image, 0.5, 0.0, 0.0, image.shape[1] // 2,
                                image.shape[0] // 2)
        held = None
        if rails and n in rails:
            rail, scale = rails[n]
            held = (rail, scale, preview.sample(
                rail, 0.5, 0.0, 0.0, image.shape[1] // 2,
                image.shape[0] // 2))
        return SimpleNamespace(number=n, blank=False, walked=image,
                               pixels=pixels, look=None, paint=lambda a: a,
                               walked_rail=held, look_rail=None)

    cells = [cell(n) for n in range(1, count + 1)]
    common = contact.Common(rule=rule, overall=overall, channels=channels)
    return tour.replay_common(cells, common, film, infrared)


def _caption(cell):
    verdict = cell.verdict
    return "; ".join(verdict.reasons) if verdict and verdict.marked else ""


def _over_and_unmarked():
    """A replay that marks some frame over, and one that marks none, with
    the same frames."""
    spoilt = _replay(overall=-3.0)       # a negative: the print's minus is more exposure
    clean = _replay(rule="none clip")
    return spoilt, clean


def test_a_frame_drawn_as_contact_draws_it_has_no_problem():
    spoilt, clean = _over_and_unmarked()
    marked = [c for c in spoilt.cells.values()
              if c.verdict is not None and c.verdict.over]
    assert marked, "the exposure that takes 3 stops more should clip a frame"
    for replay in (spoilt, clean):
        for cell in replay.cells.values():
            assert tour.judge_common_cell(cell.marked, cell, _caption(cell)) \
                == [], cell.number
    # and the unmarked ones are exactly their plain print
    assert all(np.array_equal(c.marked, c.plain) for c in clean.cells.values())


def test_a_frame_whose_raw_clipped_is_judged_and_drawn_by_the_rail():
    """The tour replays the sheet's own arithmetic, rail and all: a prescan
    the correction dimmed, with a third of its blue at the sensor's rail, is
    over in the replay though its corrected picture reaches nothing, the
    pixels painted red are the sensor's, and what the sheet painted from
    them is judged clean."""
    plain = _replay()
    assert not plain.cells[2].verdict.over
    from conftest import negative_prescan

    shape = negative_prescan(2.0, seed=2).shape[:2]
    rail = np.full(tuple(shape) + (3,), 0.02, dtype=np.float32)
    rail[:, : shape[1] // 3, 2] = 1.0
    held = _replay(rails={2: (rail, 0.8)})
    cell = held.cells[2]
    assert cell.stats.rail is not None and cell.stats.headroom_scale == 0.8
    assert cell.verdict.over and cell.verdict.clipped[2] > 0.2
    assert any(r.startswith("clips:") and "% of blue" in r
               for r in cell.verdict.reasons), cell.verdict.reasons
    assert cell.rail.any(), "the pixels the sensor clipped are painted"
    assert tour.judge_common_cell(cell.marked, cell, _caption(cell)) == []
    # the frames beside it, which hold no raw, are judged on their pictures
    for n in (1, 3, 4):
        assert held.cells[n].stats.rail is None
        assert held.cells[n].verdict.over == plain.cells[n].verdict.over
    # and a frame painted without those pixels red is one the tour catches
    shot = cell.marked.copy()
    gone = np.argwhere(cell.rail & ~cell.edge_mask)[0]
    shot[tuple(gone)] = cell.plain[tuple(gone)]
    problems = tour.judge_common_cell(shot, cell, _caption(cell))
    assert any("would clip are not painted red" in p for p in problems), problems


def test_none_clip_excuses_only_what_the_exposure_did_not_put_at_the_rail():
    """"None clip" leaves a frame over in three ways, and only the first is a
    fault: clipped beyond the samples already at the rail in its prescan, in
    a channel the exposure could lower; clipped only in those samples; clipped
    only in a channel held at its floor."""
    from rps7200 import contact

    def frame(clipped, source):
        return SimpleNamespace(
            verdict=SimpleNamespace(clipped=clipped),
            stats=SimpleNamespace(source_clipped=source))

    big = 2 * contact.OVER_CLIPPED
    replay = SimpleNamespace(cells={
        1: frame((0.0, 0.0, big), (0.0, 0.0, 0.0)),          # the exposure's
        2: frame((0.0, 0.0, 0.3), (0.0, 0.0, 0.3)),          # all already there
        3: frame((0.0, 0.0, 0.3), (0.0, 0.0, 0.1)),          # some of it is not
        4: frame((0.0, 0.0, 0.3), (0.0, 0.0, 0.0)),          # but blue is held
        5: frame((big, 0.0, 0.0), (big, 0.0, 0.0)),          # red, already
    })
    over = [1, 2, 3, 4, 5]
    free = [0, 1, 2]
    assert tour.none_clip_excused(replay, over, free) == (
        [1, 3, 4], [2, 5], [])
    # with blue held at its floor nothing that clips only in blue is a fault
    unheld, already, held = tour.none_clip_excused(replay, over, [0, 1])
    assert (unheld, already, held) == ([], [5], [1, 2, 3, 4])


def test_a_red_pixel_the_verdict_does_not_call_clipped_is_a_defect():
    from rps7200 import contact

    spoilt, clean = _over_and_unmarked()
    over = next(c for c in spoilt.cells.values() if c.verdict.over)
    shot = over.marked.copy()
    free = np.argwhere(~over.rail & ~over.edge_mask)[0]
    shot[tuple(free)] = contact.MARK_RGB
    problems = tour.judge_common_cell(shot, over, _caption(over))
    assert any("painted red that the verdict does not call clipped" in p
               for p in problems), problems
    # on a frame the verdict does not mark at all
    plain = next(iter(clean.cells.values()))
    shot = plain.marked.copy()
    shot[3, 3] = contact.MARK_RGB
    problems = tour.judge_common_cell(shot, plain, _caption(plain))
    assert any("painted red that the verdict does not call clipped" in p
               for p in problems), problems


def test_a_pixel_the_verdict_says_would_clip_must_be_painted():
    spoilt, _ = _over_and_unmarked()
    over = next(c for c in spoilt.cells.values() if c.verdict.over)
    shot = over.marked.copy()
    gone = np.argwhere(over.rail & ~over.edge_mask)[0]
    shot[tuple(gone)] = over.plain[tuple(gone)]
    problems = tour.judge_common_cell(shot, over, _caption(over))
    assert any("would clip are not painted red" in p for p in problems), problems


def test_a_wash_on_a_frame_the_verdict_does_not_mark_is_a_defect():
    from rps7200 import contact

    spoilt, clean = _over_and_unmarked()
    cell = next(iter(clean.cells.values()))
    washed = np.rint(cell.plain * (1 - contact.TINT_ALPHA)
                     + np.asarray(contact.MARK_RGB) * contact.TINT_ALPHA
                     ).astype(np.uint8)
    problems = tour.judge_common_cell(washed, cell, "")
    assert any("a wash or marks where there is nothing to mark" in p
               for p in problems), problems


def test_a_marked_frame_must_be_washed_and_must_say_why():
    spoilt, _ = _over_and_unmarked()
    over = next(c for c in spoilt.cells.values() if c.verdict.over)
    # drawn plain: the wash is missing
    problems = tour.judge_common_cell(over.plain, over, _caption(over))
    assert any("differ from the wash and marks" in p for p in problems), problems
    # drawn right, but the caption gives no reason
    problems = tour.judge_common_cell(over.marked, over, "frame 3")
    assert any("its caption does not say" in p for p in problems), problems
    # a verdict that marks and gives no reason at all
    mute = SimpleNamespace(**{**vars(over), "verdict": SimpleNamespace(
        over=True, under=False, marked=True, reasons=())})
    problems = tour.judge_common_cell(over.marked, mute, "")
    assert "marked with no reason" in problems, problems


def test_a_caption_that_gives_a_reason_on_an_unmarked_frame_is_a_defect():
    _, clean = _over_and_unmarked()
    cell = next(iter(clean.cells.values()))
    problems = tour.judge_common_cell(cell.marked, cell,
                                      "clips: 3.1% of blue")
    assert any("gives reasons though the verdict marks nothing" in p
               for p in problems), problems


def test_a_band_under_the_marks_is_still_a_band():
    spoilt, clean = _over_and_unmarked()
    cell = next(iter(clean.cells.values()))
    banded = cell.plain.copy()
    banded[:, -12:] = banded[:, -13:-12]
    mine = SimpleNamespace(**{**vars(cell), "plain": banded, "marked": banded})
    problems = tour.judge_common_cell(banded, mine, "")
    assert any("the picture under the marks: band" in p for p in problems), problems


def _drawn(replay):
    return {n: c.marked for n, c in replay.cells.items()}


def test_a_slider_moves_every_frame_by_the_same_levels():
    """What the tour reads off two thumbnails, on contact's own: a move of
    the print is the same number of levels on every frame and in each channel
    the span the cuts give -- unmarked frames at their full amount, marked
    ones by what the wash leaves of it."""
    for start, end in ((-0.25, 0.0), (0.5, 1.0)):
        before, after = _replay(overall=start), _replay(overall=end)
        marked = [c.verdict.marked for c in before.cells.values()]
        want, rows, left = tour.measure_shifts(before, after, _drawn(before),
                                               _drawn(after))
        # a move worth measuring (a channel held at the timer's top does not
        # move, and is measured as 0 too)
        assert np.abs(want).max() > 3, want
        assert len(rows) >= 2, (start, end, left, marked)
        for n, moved in rows:
            assert all(abs(m - w) <= tour.SHIFT_TOLERANCE
                       for m, w in zip(moved, want)), (n, moved, want)


def test_a_frame_marked_in_one_picture_only_is_left_out_of_the_comparison():
    before, after = _replay(overall=0.0), _replay(overall=0.5)
    assert not any(c.verdict.marked for c in before.cells.values())
    assert all(c.verdict.marked for c in after.cells.values())
    _, rows, left = tour.measure_shifts(before, after, _drawn(before),
                                        _drawn(after))
    assert rows == [] and left == [1, 2, 3, 4]


def test_a_frame_stretched_afresh_does_not_move_with_the_others():
    """A sheet that stretched each frame to its own levels would show the
    slider moving nothing, or different amounts: the measure sees it."""
    before, after = _replay(overall=-0.25), _replay(overall=0.0)
    drawn = _drawn(after)
    drawn[2] = _drawn(before)[2]                      # frame 2 did not move
    want, rows, _ = tour.measure_shifts(before, after, _drawn(before), drawn)
    off = [n for n, moved in rows
           if any(abs(m - w) > tour.SHIFT_TOLERANCE
                  for m, w in zip(moved, want))]
    assert off == [2]
    # one channel left alone
    drawn = _drawn(after)
    drawn[3] = np.concatenate(
        [drawn[3][..., :1], _drawn(before)[3][..., 1:2], drawn[3][..., 2:]],
        axis=2)
    _, rows, _ = tour.measure_shifts(before, after, _drawn(before), drawn)
    moved = dict(rows)[3]
    assert abs(moved[1]) < 1e-9 and abs(want[1]) > tour.SHIFT_TOLERANCE


def test_pixels_a_move_would_clip_are_not_read_as_a_shift():
    before = np.full((10, 10, 3), 250, np.uint8)
    after = before.copy()
    after[..., 0] = 255                            # clipped, not moved
    moved, count = tour.interior_shift(before, after, (3.0, 0.0, 0.0))
    assert moved[0] is None and count == 0
    assert moved[1] == 0.0


def test_the_common_exposure_runs_after_the_sheet_and_before_it_is_scanned_from():
    import inspect

    source = inspect.getsource(tour.Tour.run_main)
    assert (source.index("self._sheet)")
            < source.index("self._common_exposure)")
            < source.index("self._scan_chosen)"))
