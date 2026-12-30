"""`tools/strip_window.py`: the window with the strip in it.

What it decides is tested without a window. That it has everything the main
window has is read from the two files' source, so a control added to one and
forgotten in the other is noticed here, by name.
"""
from __future__ import annotations

import ast
import functools
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from conftest import load_tool
from rps7200 import preview, shortcuts, tiff
from rps7200.framing import APERTURE_UNITS
from rps7200.protocol import units_for_param
from rps7200.session import FilmNotes, Roll, notes_of

pytest.importorskip("tkinter")
sw = load_tool("strip_window")
gui = sw.gui
ROOT = Path(__file__).resolve().parent.parent


# -- how far one press moves a frame -----------------------------------------


def test_the_step_ladder_starts_at_the_finest_and_holds_every_named_step():
    ladder = sw.step_ladder()
    assert ladder[0] == gui.ADJUST_STEPS[0], "the default stays the default"
    assert set(gui.ADJUST_STEPS) <= set(ladder)
    assert len(set(ladder)) == len(ladder)


def test_every_rung_is_one_the_window_understands_and_longer_than_the_last():
    """A label `step_units` does not know is the finest step, silently."""
    units = [gui.step_units(rung) for rung in sw.step_ladder()]
    assert units[0] == 0.0, "the finest is `the next place along`"
    assert all(later > sooner for sooner, later in zip(units, units[1:]))
    assert units[1] == pytest.approx(units_for_param(1), abs=0.06)


def test_dragging_walks_the_ladder_and_stops_at_its_ends():
    ladder = sw.step_ladder()
    assert sw.step_after(ladder[0], 3, ladder) == ladder[3]
    assert sw.step_after(ladder[3], -2, ladder) == ladder[1]
    assert sw.step_after(ladder[0], -5, ladder) == ladder[0]
    assert sw.step_after(ladder[0], 999, ladder) == ladder[-1]
    # A step kept by a settings file that this ladder has no rung for.
    assert sw.step_after("5.1 units", 0, ladder) in ladder


# -- how the frames are laid out ---------------------------------------------


def test_three_frames_across_where_there_is_room():
    assert sw.cell_layout(620, 36)[0] == 3


def test_fewer_across_rather_than_too_small_and_more_rather_than_too_large():
    for width in range(150, 2400, 50):
        columns, side = sw.cell_layout(width, 36)
        assert columns >= 1 and columns * (side + 36) <= max(width, 101)
        assert side <= sw.CELL_MOST
        assert side >= sw.CELL_LEAST or columns == 1
    assert sw.cell_layout(300, 36)[0] == 1
    assert sw.cell_layout(2000, 36)[0] > 3


# -- where a frame sits, drawn -----------------------------------------------


@pytest.mark.parametrize("degrees", [0, 90, 180, 270])
@pytest.mark.parametrize("flipped", [False, True])
def test_a_point_lands_where_the_picture_turned_puts_it(degrees, flipped):
    """The lines over the large picture are placed by this, and the picture
    by `preview.orient`: the two have to agree."""
    image = np.zeros((40, 60, 3), np.uint8)
    image[7, 11] = 255
    turned = preview.orient(image, degrees, flipped)
    row, column = np.argwhere(turned[..., 0] == 255)[0]
    x, y = sw.turned_point(11.5 / 60, 7.5 / 40, degrees, flipped)
    assert x * turned.shape[1] == pytest.approx(column + 0.5)
    assert y * turned.shape[0] == pytest.approx(row + 0.5)


@pytest.mark.parametrize("degrees", [0, 90, 180, 270])
@pytest.mark.parametrize("flipped", [False, True])
def test_a_moved_frame_is_drawn_as_the_scan_will_cut_it(degrees, flipped):
    """Moved on the film and then turned is turned and then moved."""
    image = np.arange(40 * 60, dtype=np.uint16).reshape(40, 60) % 200 + 40
    image = np.repeat(image[..., None], 3, axis=2).astype(np.uint8)
    for shift in (-9, 0, 6):
        cut = np.full_like(image, sw.BESIDE)
        if shift > 0:
            cut[:, shift:] = image[:, :-shift]
        elif shift < 0:
            cut[:, :shift] = image[:, -shift:]
        else:
            cut = image
        got = sw.moved_picture(preview.orient(image, degrees, flipped),
                               shift / 60, degrees, flipped)
        assert np.array_equal(got, preview.orient(cut, degrees, flipped))


def test_a_frame_moved_out_of_sight_is_dark_and_not_an_error():
    image = np.full((4, 6, 3), 200, np.uint8)
    assert (sw.moved_picture(image, 1.5) == sw.BESIDE).all()


def test_the_move_drawn_is_the_one_the_frame_position_window_draws():
    """A frame is given in units, and the aperture is what a picture spans."""
    image = np.zeros((2, 428, 3), np.uint8)
    image[:, 100] = 255
    moved = sw.moved_picture(image, 9.8 / APERTURE_UNITS)
    assert np.argwhere(moved[0, :, 0] == 255)[0][0] - 100 == round(
        9.8 / APERTURE_UNITS * 428)


# -- the keys ----------------------------------------------------------------


def test_left_and_right_move_the_picked_frame():
    strip = sw.strip_keys(shortcuts.defaults())
    assert strip["<Left>"] == "adjust_left"
    assert strip["<Right>"] == "adjust_right"


def test_no_sheet_or_position_key_is_lost_but_the_ones_that_close_a_window():
    """One key can only do one thing: a sheet's key gives way to the frame
    position window's where both want it, and to nothing else."""
    keys = shortcuts.defaults()
    strip = sw.strip_keys(keys)
    adjuster = shortcuts.in_scope(keys, "adjuster")
    for scope in ("sheet", "adjuster"):
        for sequence, action in shortcuts.in_scope(keys, scope).items():
            if action in sw.NOT_HERE:
                assert strip.get(sequence) != action
            else:
                assert strip[sequence] in (action, adjuster.get(sequence))


def test_escape_stays_the_windows_stop():
    assert "<Escape>" not in sw.strip_keys(shortcuts.defaults())


def test_no_key_here_is_one_that_is_never_to_be_bound():
    bound = set(sw.strip_keys(shortcuts.defaults()).values())
    assert not bound & set(shortcuts.NEVER_BOUND)


# -- what the buttons say ----------------------------------------------------


def test_the_scan_button_says_how_many_and_how_long():
    assert sw.scan_button_text(5, 1564) == "Scan 5 frames, 26 min"
    assert sw.scan_button_text(1, 45) == "Scan 1 frame, 45 s"
    assert sw.scan_button_text(2, None) == "Scan 2 frames"
    assert sw.scan_button_text(0, 100) == "Scan frames"
    assert sw.about(2 * 3600 + 5 * 60) == "2 h 05 min"


def test_the_summary_says_where_scans_go_and_when_they_go_nowhere():
    said = sw.settings_said("negative", "3600", True, "tiff", "/a/b/scans")
    assert "3600 dpi" in said and "infrared" in said and "TIFF to b/scans" in said
    assert "library only" in sw.settings_said("bw", "1800", False, "tiff", "")


# -- the scans of an earlier session -----------------------------------------


def _strip(tmp_path):
    folder, library = tmp_path / "strip-01", tmp_path / "library"
    folder.mkdir()
    entry = library / "20261205T112305Z_x"
    entry.mkdir(parents=True)
    (entry / "scan.json").write_text(json.dumps(
        {"scan": {"width": 6, "reversal": [180, False]}}), encoding="utf-8")
    return folder, library, entry


def test_a_scan_is_read_from_its_file_the_way_the_scanner_sent_it(tmp_path):
    folder, library, entry = _strip(tmp_path)
    sent = np.arange(4 * 6 * 3, dtype=np.uint16).reshape(4, 6, 3)
    tiff.write(str(folder / "frame02.tif"), preview.orient(sent, 90, True))
    manifest = {"frames": [{"number": 2, "file": "frame02.tif", "rotation": 90,
                            "flipped": True, "entry": f"library/{entry.name}"}]}
    (job,) = sw.scanned_files(manifest, folder, library, [1, 2])
    image, meta = sw.read_scan(job)
    assert np.array_equal(image, sent)
    assert meta["reversal"] == [180, False], "the entry's own record of it"


def test_only_what_can_be_read_is_asked_for(tmp_path):
    folder, library, entry = _strip(tmp_path)
    (folder / "frame01.tif").write_bytes(b"")
    manifest = {"frames": [
        {"number": 1, "file": "frame01.tif"},
        {"number": 2, "file": "gone.tif", "entry": f"library\\{entry.name}"},
        {"number": 3, "file": "gone.tif", "entry": "library/gone"},
        {"number": 4, "file": "frame01.tif", "error": "no picture"},
        {"number": 5, "file": "frame01.tif"},
        {"file": "frame01.tif"}]}
    jobs = sw.scanned_files(manifest, folder, library, [1, 2, 3, 4])
    assert [(j["number"], j["path"] is not None, j["entry"] is not None)
            for j in jobs] == [(1, True, False), (2, False, True)]


@pytest.mark.parametrize("turn", [(0, False), (90, False), (270, False),
                                  (0, True), (90, True), (180, True)])
def test_a_turn_taken_back_leaves_nothing(turn):
    assert preview.compose(turn, sw.undone(turn)) == (0, False)


def test_a_pass_sent_back_reversed_says_so_and_the_rest_do_not():
    assert sw.reversal_of(SimpleNamespace(meta={"reversal": [180, 1]})) == (
        180, True)
    assert sw.reversal_of(SimpleNamespace(meta={})) == (0, False)
    assert sw.reversal_of(SimpleNamespace()) == (0, False)


# -- a frame's own notes -----------------------------------------------------


def test_a_frames_note_goes_to_that_frames_scan_after_the_films_own():
    job = Roll(notes=FilmNotes(notes="pushed one stop"),
               frame_notes=((2, "scratch on the left"),))
    assert notes_of(job, 2, "2").notes == "pushed one stop; scratch on the left"
    assert notes_of(job, 3, "3").notes == "pushed one stop"
    assert notes_of(Roll(), 2, "2").notes == ""


def test_stored_notes_come_back_by_number_and_the_rest_is_left_out():
    assert gui.clean_notes({"2": "dust", "x": "no", "3": 4, "5": "  "}) == {
        2: "dust"}
    assert gui.clean_notes(None) == {}


# -- nothing left behind -----------------------------------------------------


@functools.cache
def _class(path: str, name: str) -> ast.ClassDef:
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    return next(node for node in tree.body
                if isinstance(node, ast.ClassDef) and node.name == name)


def _made(cls: ast.ClassDef, only=None, without=()) -> set[str]:
    """The attributes a class's methods put on ``self``."""
    out = set()
    for method in cls.body:
        if not isinstance(method, ast.FunctionDef) or method.name in without:
            continue
        if only is not None and not method.name.startswith(only):
            continue
        for node in ast.walk(method):
            if isinstance(node, ast.Attribute) and isinstance(
                    node.ctx, ast.Store) and isinstance(
                        node.value, ast.Name) and node.value.id == "self":
                out.add(node.attr)
    return out


def _methods(cls: ast.ClassDef) -> set[str]:
    return {m.name for m in cls.body if isinstance(m, ast.FunctionDef)}


def test_every_control_of_the_main_window_is_in_this_one():
    """The base's own methods read and set its controls by name, so one that
    is not built here is an error the first time it is reached -- and one an
    operator has lost."""
    base = _class("tools/gui.py", "ScannerGui")
    mine = _class("tools/strip_window.py", "StripWindow")
    wanted = {name for name in _made(base, only="_build")
              if name.startswith(("v_", "b_", "c_", "l_", "e_"))}
    assert len(wanted) > 60, "the scan of the source found the controls"
    # What the base's own building still runs here.
    inherited = _made(base, only="_build_picture")
    assert wanted - _made(mine) - inherited == set()


def test_every_panel_setting_has_a_place_and_one_only():
    """But the five Stefan took out, by name (2026-12-30)."""
    wanted = {name for names in gui.PANEL_CONTROLS.values() for name in names}
    here = [name for names in sw.StripWindow.PANELS.values() for name in names]
    assert set(sw.StripWindow.NOT_OFFERED) == {
        "fast_ir", "correct", "dryrun", "reverse", "aim"}
    assert set(here) == wanted - set(sw.StripWindow.NOT_OFFERED)
    assert len(here) == len(set(here))


def test_a_setting_not_offered_is_held_and_not_asked_of_anything():
    """Read as the main window's is, so each has to be there and fixed."""
    made = ast.unparse(_class("tools/strip_window.py", "StripWindow"))
    for name in ("fast_ir", "correct", "dryrun", "reverse"):
        assert f"self.v_{name} = Fixed(self.NOT_OFFERED['{name}'])" in made
    assert sw.StripWindow.NOT_OFFERED["fast_ir"], "always the scan's resolution"
    assert sw.StripWindow.NOT_OFFERED["dryrun"], "a strip is only prescanned"


def test_the_settings_file_keeps_the_main_windows_own_answers():
    """The two windows share it. Written from here as they are held here,
    today's window would open with "dry run" ticked and the film's direction
    turned back."""
    window = object.__new__(sw.StripWindow)
    for key in gui.REMEMBERED:
        setattr(window, f"v_{key}", SimpleNamespace(get=lambda k=key: k))
    window.remembered = {"controls": {"dryrun": False, "reverse": True,
                                      "dpi": "600"}}
    kept = window._controls_kept()
    assert kept["dryrun"] is False and kept["reverse"] is True
    assert kept["dpi"] == "dpi", "what is offered here is kept from here"
    assert not {"aim", "correct", "fast_ir"} & set(kept), "none made up"
    assert set(kept) >= set(gui.REMEMBERED) - set(sw.StripWindow.NOT_OFFERED)


# -- no small print ----------------------------------------------------------


def test_nothing_here_is_written_in_grey():
    """Stefan's rule for this window (2026-12-30): a grey line beside a
    control is that control's hint. `SMALL_PRINT` is how the main window's is
    known, and is the one mention of the ink."""
    source = (ROOT / "tools/strip_window.py").read_text(encoding="utf-8")
    for ink in ("#777", "#888", "#999", "#666", "#555"):
        named = [line.strip() for line in source.splitlines()
                 if f'"{ink}"' in line]
        assert named == (['SMALL_PRINT = "#777"'] if ink == "#777" else [])


def test_a_hint_says_what_it_is_given_once_and_nothing_empty():
    said = sw.hint_text(("one", lambda: "", lambda: None, " one ", "two"))
    assert said == "one\n\ntwo"
    assert sw.hint_text((lambda: "",)) == ""


def test_a_hint_stays_in_the_window_and_off_the_pointer():
    size, room = (300, 80), (1400, 860)
    for x in range(0, 1400, 100):
        for y in range(0, 860, 20):
            left, top = sw.hint_place(x, y, size, room)
            assert 4 <= left and left + 300 <= 1400
            assert 0 <= top and top + 80 <= 860
            assert not top <= y <= top + 80, "it would take the pointer"


def test_the_line_over_the_picture_names_the_frame_and_what_it_is():
    def named(**result):
        return sw.picture_name(SimpleNamespace(**result))

    assert named(kind="prescan", number=37) == "Frame 37  ·  prescan"
    assert named(kind="frame", number=2, roll_number=9) == "Frame 9  ·  scan"
    assert named(kind="prescan", number=None) == "Prescan"
    assert named(kind="scan", number=0) == "Scan"


def test_the_pointer_reads_the_channels_and_nothing_else():
    assert sw.colours_said(12, 7, (100, 90, 80)) == "R 100  G 90  B 80"
    assert sw.colours_said(1, 1, (1, 2, 3, 4)) == "R 1  G 2  B 3  I 4"
    assert sw.colours_said(1, 1, (1, 2, 3), exact=False).startswith("≈ ")


def test_one_figure_for_how_long_it_still_takes():
    """Out of the two lines the main window writes, as it writes them."""
    roll = ("roll: walked 2/6 frames -- about 2m 18s total (measured), "
            "~1m 32s left")
    assert sw.time_left(roll, "~4s left") == "~1m 32s left"
    assert sw.time_left("", "~4s left") == "~4s left"
    # With no count of frames there is no end to say, and the pass's own
    # would read as one.
    assert sw.time_left("roll: walked 2 frames so far, 46s elapsed, "
                        "~23s/frame (measured)", "~4s left") == ""


def test_the_roll_line_still_ends_the_way_the_figure_is_read_from():
    source = ast.unparse(next(
        m for m in _class("tools/gui.py", "ScannerGui").body
        if isinstance(m, ast.FunctionDef) and m.name == "_update_roll_eta"))
    assert "total{measured}, ~{_duration(remaining)} left" in source


def test_no_message_here_names_a_button_this_window_has_not():
    """What a message tells him to press is the layout's own word for it."""
    for name in ("WALK_HOW", "ROLL_BUTTON", "SCAN_BUTTON", "WRONG_WAY"):
        assert getattr(gui.ScannerGui, name) != getattr(sw.StripWindow, name)
    said = " ".join((sw.StripWindow.WALK_HOW, sw.StripWindow.ROLL_BUTTON,
                     sw.StripWindow.WRONG_WAY, sw.StripWindow.WALK_SAID))
    for gone in ("dry run", "Scan roll", "reverse the direction"):
        assert gone not in said


def test_every_button_of_the_main_window_still_runs_what_it_ran():
    """By the handlers the two layouts name: `self.on_...`."""
    def handlers(cls: ast.ClassDef, only) -> set[str]:
        return {node.attr for method in cls.body
                if isinstance(method, ast.FunctionDef)
                and method.name.startswith(only)
                for node in ast.walk(method)
                if isinstance(node, ast.Attribute)
                and node.attr.startswith("on_")}

    base = handlers(_class("tools/gui.py", "ScannerGui"), "_build")
    mine = handlers(_class("tools/strip_window.py", "StripWindow"),
                    ("_build", "_settings", "_fill", "add_"))
    kept = handlers(_class("tools/gui.py", "ScannerGui"), "_build_picture")
    assert "on_calibrate_pressed" in base
    assert base - mine - kept == set()


def test_a_frames_menu_is_the_sheets_with_the_pictures_under_it():
    """Nothing is taken out of the sheet's menu: this one starts with it."""
    method = next(m for m in _class("tools/strip_window.py", "StripSheet").body
                  if isinstance(m, ast.FunctionDef)
                  and m.name == "_fill_cell_menu")
    said = ast.unparse(method)
    assert "super()._fill_cell_menu(index)" in said
    assert "add_file_items" in said
    files = ast.unparse(next(
        m for m in _class("tools/strip_window.py", "StripWindow").body
        if isinstance(m, ast.FunctionDef) and m.name == "add_file_items"))
    for label in ("Save as ...", "Save all", "Delete"):
        assert label in files


def test_nothing_here_hides_an_attribute_of_the_window_it_is_made_of():
    """`_reads` was the name of a frame here and of a queue there: the window
    then drained a frame."""
    def private(cls, **how):
        return {n for n in _made(cls, **how) if n.startswith("_")}

    base = _class("tools/gui.py", "ScannerGui")
    mine = _class("tools/strip_window.py", "StripWindow")
    built = _made(base, only="_build")
    shared = private(mine) & private(base) - built
    # Its own to set again: the keys it binds and the threads it starts.
    assert shared <= {"_bound", "_reading", "_least"}, shared
    assert not _methods(mine) & (_made(base) - _methods(base))


@pytest.mark.parametrize("mine, base", [
    ("StripWindow", "ScannerGui"), ("StripSheet", "_ContactSheet"),
    ("FlatHistogram", "_HistogramPanel")])
def test_a_method_that_replaces_one_is_called_the_way_that_one_is(mine, base):
    """`_frames_said` was a hint here and what the base window says of a
    choice of frames there: a new name that happened to be taken."""
    def methods(cls):
        return {m.name: m.args for m in cls.body
                if isinstance(m, ast.FunctionDef) and m.name != "__init__"}

    def named(args):
        return [a.arg.lstrip("_") for a in (*args.args, *args.kwonlyargs)]

    here = methods(_class("tools/strip_window.py", mine))
    there = methods(_class("tools/gui.py", base))
    shared = set(here) & set(there)
    assert len(shared) > 4
    for name in shared:
        got, want = named(here[name]), named(there[name])
        assert got[:len(want)] == want, name
        # What it takes beyond that, it can do without.
        assert len(got) - len(want) <= len(here[name].defaults), name
