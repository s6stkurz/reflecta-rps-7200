"""Where a window opens (`tools/windowing.py`).

Stefan, 2026-12-05: "everything that opens as another window has to stay in
the actual area of the window and not just somewhere else". The arithmetic is
tested on bare rectangles, with no screen; the Tk calls on real windows, where
this Python has Tk and there is a display.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# `tools.windowing` imports Tk at the top: a Python built without it skips
# this file rather than breaking the collection of every other one, which is
# what a CI runner's did.
pytest.importorskip("tkinter")

from tools import windowing  # noqa: E402
from tools.windowing import Rect, kept, place_over  # noqa: E402

SCREEN = Rect(0, 0, 1440, 900)


# -- the arithmetic -----------------------------------------------------------


def test_kept_moves_the_least_that_fits_and_gives_up_at_the_low_end():
    assert kept(0, 100, 20, 30) == 30
    assert kept(0, 100, 20, -5) == 0
    assert kept(0, 100, 20, 95) == 80
    assert kept(10, 100, 200, 50) == 10          # longer than the room: the start


def test_a_window_opens_in_the_middle_of_the_one_it_came_from():
    parent = Rect(100, 80, 1000, 700)
    x, y = place_over((400, 200), parent, SCREEN)
    assert (x, y) == (100 + 300, 80 + 250)


def test_the_frame_the_window_manager_adds_is_counted_in_the_height():
    """A position is of the outer window, a size is of what is inside: the
    bottom edge stays inside the parent with the title bar counted."""
    parent = Rect(0, 0, 800, 300)
    x, y = place_over((400, 250), parent, SCREEN, frame=(0, 30))
    assert y + 250 + 30 <= parent.bottom
    assert (x, y) == (200, 10)


def test_with_no_parent_it_is_the_middle_of_the_screen():
    assert place_over((400, 200), None, SCREEN) == (520, 350)
    # a parent with no size to speak of is how a window not on screen reads
    assert place_over((400, 200), Rect(0, 0, 1, 1), SCREEN) == (520, 350)


def test_a_window_bigger_than_its_parent_starts_at_the_parents_corner():
    parent = Rect(200, 100, 500, 300)
    assert place_over((900, 700), parent, SCREEN) == (200, 100)


def test_a_parent_half_off_the_screen_gets_the_window_in_the_part_that_shows():
    parent = Rect(-400, 100, 800, 600)             # its left half is off screen
    x, y = place_over((300, 200), parent, SCREEN)
    assert x >= 0 and x + 300 <= 400
    assert 100 <= y and y + 200 <= 700


def test_a_window_never_goes_past_an_edge_of_the_screen():
    parent = Rect(1000, 700, 600, 400)             # hangs off the corner
    x, y = place_over((500, 400), parent, SCREEN, frame=(0, 30))
    assert x >= 0 and x + 500 <= SCREEN.right
    assert y >= 0 and y + 400 + 30 <= SCREEN.bottom


def test_side_borders_are_counted_so_the_inside_lands_in_the_middle():
    """Windows: 8 on each side and below, 31 above. A position is of the outer
    corner, so what is inside starts 8 right of it and 31 under it."""
    parent = Rect(100, 80, 1000, 700)
    x, y = place_over((400, 200), parent, SCREEN, frame=(16, 39))
    assert x + 8 + 200 == parent.centre()[0]
    assert abs((y + (200 + 39) // 2) - parent.centre()[1]) <= 1


def test_a_window_larger_than_the_screen_starts_at_the_screens_corner():
    assert place_over((3000, 2000), None, SCREEN) == (0, 0)


def test_a_second_monitor_to_the_left_keeps_its_windows():
    """The calibration question clamped its position at zero, which is the
    corner of the *other* screen. With the virtual screen described, the window
    stays on the monitor its parent is on."""
    both = Rect(-1920, 0, 3360, 1080)
    parent = Rect(-1800, 100, 1000, 700)
    x, y = place_over((420, 300), parent, both)
    assert -1800 <= x and x + 420 <= -800
    assert 100 <= y and y + 300 <= 800


def test_a_parent_on_a_display_the_screen_does_not_describe_is_not_left():
    """Tk reports the main display only on macOS: a window on a second display
    is outside the rectangle it was told, and must not be dragged back to the
    first one -- it stays inside its parent."""
    parent = Rect(1600, 200, 1000, 700)            # right of the 1440-wide screen
    x, y = place_over((400, 300), parent, SCREEN)
    assert parent.x <= x and x + 400 <= parent.right
    assert parent.y <= y and y + 300 <= parent.bottom


def test_a_rectangles_overlap_and_middle():
    a, b = Rect(0, 0, 100, 100), Rect(50, 60, 100, 100)
    assert a.overlap(b) == Rect(50, 60, 50, 40)
    assert a.overlap(Rect(200, 200, 5, 5)) is None
    assert a.centre() == (50, 50)
    assert a.holds((0, 0)) and not a.holds((100, 100))


# -- the dialog modules -------------------------------------------------------


class _Module:
    """A stand-in for `tkinter.messagebox`."""

    YES = "yes"

    def __init__(self):
        self.calls = []

    def showinfo(self, title, message, **options):
        self.calls.append(("showinfo", title, message, options))
        return "ok"

    def askokcancel(self, title, message, **options):
        self.calls.append(("askokcancel", title, message, options))
        return True

    def helper(self, **options):               # not a dialog
        self.calls.append(("helper", options))
        return "helped"


def test_a_dialog_opens_over_the_window_in_use_unless_the_call_names_one():
    module = _Module()
    marker = object()
    dialogs = windowing.Parented(module, lambda: marker)
    assert dialogs.showinfo("t", "m") == "ok"
    assert module.calls[-1][3] == {"parent": marker}
    dialogs.askokcancel("t", "m", parent="mine")
    assert module.calls[-1][3] == {"parent": "mine"}


def test_a_dialog_with_no_window_in_use_is_asked_as_it_always_was():
    module = _Module()
    windowing.Parented(module, lambda: None).showinfo("t", "m")
    assert module.calls[-1][3] == {}


def test_everything_else_in_the_module_is_the_modules_own():
    module = _Module()
    dialogs = windowing.Parented(module, lambda: object())
    assert dialogs.YES == "yes"
    assert dialogs.helper() == "helped"
    assert module.calls[-1] == ("helper", {})        # no parent pushed into it


def test_replacing_a_dialog_replaces_it_for_the_caller(monkeypatch):
    module = _Module()
    dialogs = windowing.Parented(module, lambda: object())
    monkeypatch.setattr(dialogs, "showinfo", lambda *a, **k: "faked")
    assert dialogs.showinfo("t", "m") == "faked"
    assert module.calls == []


def test_a_dialog_follows_a_replacement_of_the_real_module_function():
    """The tour answers dialogs by replacing the stdlib module's own
    functions; the wrapper looks the function up when it is called."""
    module = _Module()
    dialogs = windowing.Parented(module, lambda: None)
    module.showinfo = lambda *a, **k: "replaced"
    assert dialogs.showinfo("t", "m") == "replaced"


class _Widget:
    def __init__(self, viewable=True, top=None, focus=None):
        self._viewable, self._top, self._focus = viewable, top, focus

    def winfo_viewable(self):
        return self._viewable

    def winfo_toplevel(self):
        return self._top if self._top is not None else self

    def winfo_exists(self):
        return True

    def focus_get(self):
        if isinstance(self._focus, Exception):
            raise self._focus
        return self._focus


def test_the_window_in_use_is_the_one_with_the_keyboard():
    sheet = _Widget()
    inside = _Widget(top=sheet)
    root = _Widget(focus=inside)
    assert windowing.working_window(root) is sheet


def test_the_window_in_use_falls_back_to_the_main_window():
    root = _Widget(focus=None)
    assert windowing.working_window(root) is root                  # no focus
    assert windowing.working_window(_Widget(focus=KeyError("popdown"))) is not None
    hidden = _Widget(viewable=False)
    root = _Widget(focus=_Widget(top=hidden))
    assert windowing.working_window(root) is root                  # not showing
    assert windowing.working_window(None) is None


# -- real windows -------------------------------------------------------------


@pytest.fixture
def screen_window():
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError as exc:                       # no display
        pytest.skip(f"no display: {exc}")
    root.geometry("900x640+120+90")
    root.update()
    try:
        yield root
    finally:
        root.destroy()


def _settled(root):
    """Let a sentence that has changed stay changed long enough for its window
    to be measured again for it."""
    import tkinter as tk

    done = tk.BooleanVar(root)
    root.after(windowing.Wrapped.SETTLE_MS + 150, lambda: done.set(True))
    root.wait_variable(done)


def _inside(child, parent):
    """The child's client area lies within the parent's."""
    return (parent.winfo_rootx() <= child.winfo_rootx()
            and child.winfo_rootx() + child.winfo_width()
            <= parent.winfo_rootx() + parent.winfo_width()
            and parent.winfo_rooty() <= child.winfo_rooty()
            and child.winfo_rooty() + child.winfo_height()
            <= parent.winfo_rooty() + parent.winfo_height())


def test_a_window_with_a_size_is_born_in_its_parents_middle(screen_window):
    import tkinter as tk

    root = screen_window
    child = tk.Toplevel(root)
    child.transient(root)
    windowing.open_over(child, root, size=(420, 300))
    root.update()
    assert (child.winfo_width(), child.winfo_height()) == (420, 300)
    assert _inside(child, root)
    middle_x = child.winfo_rootx() + 210
    assert abs(middle_x - (root.winfo_rootx() + 450)) <= 4


@pytest.mark.parametrize("borders", [(0, 30, 0), (8, 31, 8)],
                         ids=["title bar", "Windows"])
def test_a_window_covers_its_client_area_and_what_is_drawn_around_it(
        screen_window, monkeypatch, borders):
    """A position counts the title bar and a size does not, so one window is
    centred in another by what each covers, title bar and all: by the client
    areas alone it sat half a title bar low (demo-gui-tester, 2026-12-06)."""
    from tkinter import ttk

    monkeypatch.setattr(windowing, "BORDERS", borders)
    root = screen_window
    area, whole = windowing.rect_of(root), windowing.framed(root)
    side, above, below = windowing._borders(root)
    assert above > 0 and (side > 0) == (borders[0] > 0)
    assert whole == windowing.Rect(area.x - side, area.y - above,
                                   area.w + 2 * side, area.h + above + below)
    assert windowing._frame(root) == (2 * side, above + below)
    inside = ttk.Frame(root, width=50, height=50)
    inside.pack()
    root.update()
    assert windowing.framed(inside) == windowing.rect_of(inside)  # none of its own


def test_a_window_is_centred_in_the_one_it_came_from_by_what_each_covers(
        screen_window, monkeypatch):
    import tkinter as tk

    root = screen_window
    seen = []
    real = windowing.place_over

    def watched(size, parent, screen, frame=(0, 0)):
        seen.append((size, parent, frame))
        return real(size, parent, screen, frame)
    monkeypatch.setattr(windowing, "place_over", watched)
    child = tk.Toplevel(root)
    windowing.open_over(child, root, size=(420, 300))
    root.update()
    assert seen[0][0] == (420, 300)
    assert seen[0][1] == windowing.framed(root)
    assert seen[0][2] == windowing._frame(child)
    child.destroy()


def test_a_window_with_no_size_is_measured_withdrawn_and_shown_in_the_middle(
        screen_window):
    import tkinter as tk
    from tkinter import ttk

    root = screen_window
    child = tk.Toplevel(root)
    child.transient(root)
    ttk.Label(child, text="a question " * 6).pack(padx=20, pady=20)
    windowing.open_over(child, root)
    root.update()
    assert child.winfo_viewable()                    # shown, where the parent is
    assert _inside(child, root)
    middle_x = child.winfo_rootx() + child.winfo_width() // 2
    assert abs(middle_x - (root.winfo_rootx() + root.winfo_width() // 2)) <= 4


def test_a_window_whose_parent_is_not_showing_stays_withdrawn(screen_window):
    import tkinter as tk

    root = screen_window
    root.withdraw()
    child = tk.Toplevel(root)
    child.transient(root)
    windowing.open_over(child, root)
    root.update()
    assert not child.winfo_viewable()


def test_a_window_that_has_grown_past_the_screen_is_brought_back(screen_window):
    import tkinter as tk

    root = screen_window
    child = tk.Toplevel(root)
    width, height = 500, 400
    # Past both edges with its middle still on the screen, which is what a
    # window that has grown looks like. One whose middle is off it is taken to
    # be on a display this cannot measure and left alone; macOS pulls such a
    # window back by itself and Windows does not.
    child.geometry(f"{width}x{height}+{root.winfo_screenwidth() - 300}"
                   f"+{root.winfo_screenheight() - 250}")
    root.update()
    windowing.keep_on_screen(child)
    root.update()
    assert child.winfo_x() >= 0 and child.winfo_y() >= 0
    assert child.winfo_x() + child.winfo_width() <= root.winfo_screenwidth()
    assert child.winfo_y() + child.winfo_height() <= root.winfo_screenheight()


def test_a_window_already_on_screen_is_left_where_it_is(screen_window):
    import tkinter as tk

    root = screen_window
    child = tk.Toplevel(root)
    child.geometry("300x200+300+250")
    root.update()
    before = (child.winfo_x(), child.winfo_y())
    windowing.keep_on_screen(child)
    root.update()
    assert (child.winfo_x(), child.winfo_y()) == before


# -- text that wraps to the window, and the smallest a window may be ------------


def _long_text():
    return "a sentence that is far longer than any of these windows is wide " * 4


def test_a_label_wraps_at_the_width_the_window_has(screen_window):
    import tkinter as tk
    from tkinter import ttk

    root = screen_window
    top = tk.Toplevel(root)
    wrapped = windowing.Wrapped(top)
    label = wrapped.add(ttk.Label(top, text=_long_text()), pad=30)
    label.pack(anchor="w")
    for width in (700, 420, 560):
        top.geometry(f"{width}x300")
        root.update()
        assert int(str(label.cget("wraplength"))) == (
            width - 30 - windowing.Wrapped.INSET), width
    top.destroy()


def test_a_label_is_never_wrapped_narrower_than_the_floor(screen_window):
    import tkinter as tk
    from tkinter import ttk

    root = screen_window
    top = tk.Toplevel(root)
    wrapped = windowing.Wrapped(top)
    label = wrapped.add(ttk.Label(top, text=_long_text()), pad=500)
    label.pack()
    wrapped.at(200)
    assert int(str(label.cget("wraplength"))) == windowing.Wrapped.FLOOR
    top.destroy()


def test_the_smallest_a_window_may_be_is_its_widest_unbreakable_row_and_what_that_needs_tall(
        screen_window):
    """A row of buttons cannot wrap and a sentence can: the width is the
    buttons', the height is what the sentence takes at that width."""
    import tkinter as tk
    from tkinter import ttk

    root = screen_window
    top = tk.Toplevel(root)
    wrapped = windowing.Wrapped(top)
    outer = ttk.Frame(top, padding=10)
    outer.pack(fill="both", expand=True)
    label = wrapped.add(ttk.Label(outer, text=_long_text()), pad=20)
    label.pack(anchor="w")
    row = ttk.Frame(outer)
    row.pack(fill="x")
    for text in ("Scan the chosen frames", "Reset positions", "Close"):
        ttk.Button(row, text=text).pack(side="left")
    width, height = windowing.keep_whole(top, wrapped)
    root.update_idletasks()
    assert top.minsize() == (width, height)
    # the buttons' row, and the padding around it, and nothing wider
    assert width == row.winfo_reqwidth() + 20
    # at that width the sentence needs more than one line, and all of it is asked for
    wrapped.at(width)
    top.update_idletasks()
    assert height == top.winfo_reqheight()
    assert label.winfo_reqheight() > 2 * 18
    # and the label has been given back the width the window really has
    top.geometry("900x400")
    root.update()
    assert int(str(label.cget("wraplength"))) == 900 - 20 - windowing.Wrapped.INSET
    top.destroy()


def test_a_resize_arriving_while_the_size_is_measured_does_not_widen_the_answer(
        screen_window):
    """A window given a size and measured at once has its resize still to be
    told: told while the labels are wrapped narrowest, it wrapped them to the
    window's width again, and the answer was that width -- the frame position
    window's smallest came out 903 pixels, which was its own."""
    import tkinter as tk
    from tkinter import ttk

    root = screen_window
    top = tk.Toplevel(root)
    top.geometry("900x700+60+60")                    # the resize is on its way
    wrapped = windowing.Wrapped(top)
    outer = ttk.Frame(top, padding=10)
    outer.pack(fill="both", expand=True)
    wrapped.add(ttk.Label(outer, text=_long_text()), pad=20).pack(anchor="w")
    row = ttk.Frame(outer)
    row.pack(fill="x")
    for text in ("Scan the chosen frames", "Reset positions", "Close"):
        ttk.Button(row, text=text).pack(side="left")
    width, _height = windowing.keep_whole(top, wrapped)      # no update before it
    assert width == row.winfo_reqwidth() + 20
    assert top.minsize()[0] == width < 900
    top.destroy()


def test_labels_follow_the_window_again_once_the_size_is_measured(screen_window):
    import tkinter as tk
    from tkinter import ttk

    root = screen_window
    top = tk.Toplevel(root)
    top.geometry("900x700+60+60")
    wrapped = windowing.Wrapped(top)
    label = wrapped.add(ttk.Label(top, text=_long_text()), pad=20)
    label.pack(anchor="w")
    windowing.keep_whole(top, wrapped)
    root.update()
    assert int(str(label.cget("wraplength"))) == (
        top.winfo_width() - 20 - windowing.Wrapped.INSET)
    top.destroy()


def test_a_longer_sentence_raises_the_smallest_height_and_a_shorter_one_lowers_it(
        screen_window):
    """The frame position window's reading is a sentence that changes with the
    nudge: measured once, at 'as surveyed', its minimum left the picture 14
    pixels short of what it asked once the reading was a line longer."""
    import tkinter as tk
    from tkinter import ttk

    root = screen_window
    top = tk.Toplevel(root)
    wrapped = windowing.Wrapped(top)
    outer = ttk.Frame(top, padding=10)
    outer.pack(fill="both", expand=True)
    said = tk.StringVar(value="short")
    wrapped.add(ttk.Label(outer, textvariable=said), pad=20, var=said).pack(
        anchor="w")
    row = ttk.Frame(outer)
    row.pack(fill="x")
    for text in ("Scan the chosen frames", "Reset positions", "Close"):
        ttk.Button(row, text=text).pack(side="left")
    width, height = windowing.keep_whole(top, wrapped)
    root.update()
    said.set(_long_text())
    _settled(root)
    assert top.minsize()[0] == width                  # the buttons' row, as before
    assert top.minsize()[1] > height + 30             # lines more of the sentence
    said.set("short")
    _settled(root)
    assert top.minsize() == (width, height)
    top.destroy()


def _counting_keep_whole(monkeypatch):
    """`keep_whole` as the window's own re-measure calls it, counted."""
    calls = []
    real = windowing.keep_whole

    def counted(*args, **kwargs):
        calls.append(args[0])
        return real(*args, **kwargs)
    monkeypatch.setattr(windowing, "keep_whole", counted)
    return calls


def _kept_whole_with_a_sentence(root):
    import tkinter as tk
    from tkinter import ttk

    top = tk.Toplevel(root)
    wrapped = windowing.Wrapped(top)
    said = tk.StringVar(value="short")
    wrapped.add(ttk.Label(top, textvariable=said), pad=20, var=said).pack(
        anchor="w")
    windowing.keep_whole(top, wrapped)
    root.update()
    return top, wrapped, said


def test_a_sentence_written_in_a_burst_is_measured_once_it_has_stopped(
        screen_window, monkeypatch):
    """A sentence that follows a slider is written on every step of it, and the
    size was worked out for each: the contact sheet's sliders stuttered
    (demo-gui-tester, 2026-12-06). Once, after the last."""
    root = screen_window
    top, wrapped, said = _kept_whole_with_a_sentence(root)
    calls = _counting_keep_whole(monkeypatch)
    for step in range(12):
        said.set(f"{step} of 6 chosen " + "and so on " * (step % 4))
        root.update()
    assert calls == []                                # nothing while it moves
    _settled(root)
    assert calls == [top]                             # and one when it stops
    top.destroy()


def test_a_sentence_written_as_it_already_is_is_not_measured(
        screen_window, monkeypatch):
    root = screen_window
    top, wrapped, said = _kept_whole_with_a_sentence(root)
    calls = _counting_keep_whole(monkeypatch)
    for _ in range(8):
        said.set("short")                             # Tk calls the trace anyway
        root.update()
    _settled(root)
    assert calls == []
    said.set("another")
    _settled(root)
    assert calls == [top]
    said.set("another")
    _settled(root)
    assert calls == [top]
    top.destroy()


def test_a_measure_waiting_on_a_window_goes_with_the_window(screen_window,
                                                            monkeypatch):
    """A timer left running past its window finds no command to call: the
    interpreter prints a background error for it."""
    root = screen_window
    top, wrapped, said = _kept_whole_with_a_sentence(root)
    calls = _counting_keep_whole(monkeypatch)
    said.set(_long_text())
    root.update()
    waiting = wrapped._timer
    assert waiting is not None and waiting in root.tk.splitlist(
        root.tk.call("after", "info"))
    top.destroy()
    root.update()
    assert wrapped._timer is None
    assert waiting not in root.tk.splitlist(root.tk.call("after", "info"))
    _settled(root)
    assert calls == []


def test_a_text_that_changes_before_the_window_is_kept_whole_measures_nothing(
        screen_window):
    import tkinter as tk
    from tkinter import ttk

    root = screen_window
    top = tk.Toplevel(root)
    wrapped = windowing.Wrapped(top)
    said = tk.StringVar(value="short")
    wrapped.add(ttk.Label(top, textvariable=said), var=said).pack()
    root.update()
    before = top.minsize()                            # the platform's own
    said.set(_long_text())
    root.update()
    assert top.minsize() == before                    # nothing was asked of it
    top.destroy()


def test_a_window_is_measured_once_it_has_been_laid_out_not_as_it_is_built(
        screen_window, monkeypatch):
    """Measured at once, a window just built is laid out for the first time by
    the measuring, and twice over: the shortcuts' 250 widgets took 2.8 s to
    open where they take 1.25 s. Measured after its first layout it is 0.04 s,
    and the answer is the same."""
    import tkinter as tk
    from tkinter import ttk

    root = screen_window
    top = tk.Toplevel(root)
    wrapped = windowing.Wrapped(top)
    said = tk.StringVar(value=_long_text())
    wrapped.add(ttk.Label(top, textvariable=said), pad=20, var=said).pack(
        anchor="w")
    ttk.Button(top, text="Close").pack()
    calls = _counting_keep_whole(monkeypatch)
    before = top.minsize()                            # the platform's own
    wrapped.keep_whole_soon()
    assert calls == [] and top.minsize() == before    # not as it is built
    root.update()
    assert calls == [top]                             # the loop's first moment
    soon = top.minsize()
    assert soon != before
    windowing.keep_whole(top, wrapped)
    # What measuring at once says -- read back as the window holds it, which
    # on Windows is never under 120 wide whatever is asked.
    assert top.minsize() == soon
    top.destroy()


def test_a_first_measure_waiting_on_a_window_goes_with_the_window(
        screen_window, monkeypatch):
    import tkinter as tk
    from tkinter import ttk

    root = screen_window
    top = tk.Toplevel(root)
    wrapped = windowing.Wrapped(top)
    ttk.Label(top, text="a sentence").pack()
    calls = _counting_keep_whole(monkeypatch)
    wrapped.keep_whole_soon()
    waiting = wrapped._timer
    assert waiting is not None and waiting in root.tk.splitlist(
        root.tk.call("after", "info"))
    top.destroy()
    assert wrapped._timer is None
    assert waiting not in root.tk.splitlist(root.tk.call("after", "info"))
    root.update()
    assert calls == []


def test_a_sentence_changed_before_the_first_measure_is_left_to_it(
        screen_window, monkeypatch):
    """Nothing is asked of a window before its floor is known: the first
    measure reads the text as it is when it runs, and the change does not
    start a second one."""
    import tkinter as tk
    from tkinter import ttk

    root = screen_window
    top = tk.Toplevel(root)
    wrapped = windowing.Wrapped(top)
    said = tk.StringVar(value="short")
    wrapped.add(ttk.Label(top, textvariable=said), pad=20, var=said).pack(
        anchor="w")
    calls = _counting_keep_whole(monkeypatch)
    wrapped.keep_whole_soon()
    said.set(_long_text())                            # before it has run
    _settled(root)
    assert calls == [top]
    top.destroy()


def test_the_smallest_size_is_never_more_than_the_screen_holds(screen_window):
    import tkinter as tk
    from tkinter import ttk

    root = screen_window
    top = tk.Toplevel(root)
    # Far past any screen and inside what X11 can make: asked for 99999 with
    # no window manager to hold it back, the X server refused and Tk ended the
    # whole test run without a word.
    ttk.Frame(top, width=9999, height=9999).pack()
    width, height = windowing.keep_whole(top)
    assert width <= root.winfo_screenwidth() and height <= root.winfo_screenheight()
    top.destroy()


# -- the least a pane may be -----------------------------------------------------


def test_dividers_dragged_to_nothing_leave_every_pane_its_minimum():
    clamp = windowing.clamp_sashes
    # both dragged to the start: the first two panes get theirs, the last the rest
    assert clamp([10, 20], [100, 50, 80], 600, gap=5) == [100, 155]
    # both dragged to the far end: the last two get theirs
    assert clamp([590, 599], [100, 50, 80], 600, gap=5) == [460, 515]
    # nothing is moved that is already where it can be
    assert clamp([200, 400], [100, 50, 80], 600, gap=5) == [200, 400]


def test_two_panes_and_one_pane():
    clamp = windowing.clamp_sashes
    assert clamp([100], [277, 700], 1000, gap=5) == [277]
    assert clamp([900], [277, 700], 1000, gap=5) == [295]
    assert clamp([], [300], 1000) == []


def test_a_window_too_short_for_the_minimums_serves_the_first_panes_first():
    assert windowing.clamp_sashes([10, 20], [100, 50, 80], 200, gap=5) == [100, 155]


def test_every_pane_of_a_clamped_window_has_its_minimum():
    import random

    rng = random.Random(7)
    for _ in range(200):
        minimums = [rng.randint(20, 200) for _ in range(rng.randint(2, 5))]
        gap = rng.randint(0, 8)
        total = sum(minimums) + gap * (len(minimums) - 1) + rng.randint(0, 400)
        positions = sorted(rng.randint(0, total) for _ in range(len(minimums) - 1))
        placed = windowing.clamp_sashes(positions, minimums, total, gap)
        starts = [0] + [p + gap for p in placed]
        ends = placed + [total]
        for start, end, least in zip(starts, ends, minimums):
            assert end - start >= least, (positions, minimums, total, gap, placed)
