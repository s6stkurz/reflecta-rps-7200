"""Where a window opens, and which window a question belongs to.

The arithmetic is plain functions on rectangles, so it is tested without a
screen; the few Tk calls below only read a window's rectangle and set a
position.

**Why a rule rather than the window manager's choice.** A window given only a
size is put wherever the window manager likes: the contact sheet, the
shortcuts, the roll browser and the frame position window all were, and the
calibration question, which did place itself, clamped its position to zero --
which on a second monitor to the left of, or above, the main one is the corner
of the *other* screen, away from the window it was asked from. The rule is one
sentence: **a window opens in the middle of the window it came from, wholly on
the screen that window is on** (Stefan, 2026-12-05).

A window larger than the one it came from is lined up with that window's top
left corner instead, and then kept on the screen. A parent on a display this
process cannot measure -- Tk reports only the main one on macOS -- is not
second-guessed: the window stays in the parent.
"""

from __future__ import annotations

import sys
import tkinter as tk
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from tkinter import filedialog as _filedialog
from tkinter import messagebox as _messagebox
from tkinter import simpledialog as _simpledialog
from tkinter import ttk
from typing import Any, NamedTuple

#: A window of its own, as opposed to a widget inside one.
Window = tk.Tk | tk.Toplevel

#: A line of text.
Label = ttk.Label | tk.Label

#: How much of the screen's height a window can count on. A window manager
#: keeps a window off the menu bar, the dock and the taskbar, and holds one that
#: asks for more to what is left: 774 pixels of 900 on a Mac with its dock,
#: where a sheet that asked for 816 was given 774 and a smallest size of 816
#: would have been one it could not be.
USABLE = 0.85

#: What a window manager adds around a window, in pixels at 96 dpi: on each
#: side, above (the title bar) and below. A position counts them and a size
#: does not, so a window placed by its client size alone has its bottom edge
#: that far below where it was meant to end, and its middle right of where it
#: was meant to be. Windows draws a resize border, most of it invisible, on
#: three sides: 8, 31 and 8, measured 2026-12-24 on a CI runner at 96 dpi as
#: `winfo_rootx - winfo_x` and `winfo_rooty - winfo_y`. Left out, a window
#: opened 8 pixels right of the middle there. Elsewhere there is nothing at the
#: sides; 28 above was measured on macOS and 30 is taken, so a window sits 2
#: pixels above the middle of its parent there. Linux is not measured.
BORDERS = (8, 31, 8) if sys.platform == "win32" else (0, 30, 0)


class Rect(NamedTuple):
    """A rectangle on the screen: the top left corner and the size."""

    x: int
    y: int
    w: int
    h: int

    @property
    def right(self) -> int:
        return self.x + self.w

    @property
    def bottom(self) -> int:
        return self.y + self.h

    def centre(self) -> tuple[int, int]:
        return self.x + self.w // 2, self.y + self.h // 2

    def holds(self, point: tuple[int, int]) -> bool:
        return (self.x <= point[0] < self.right
                and self.y <= point[1] < self.bottom)

    def overlap(self, other: Rect) -> Rect | None:
        """What the two have in common, or None where they share nothing."""
        x, y = max(self.x, other.x), max(self.y, other.y)
        right, bottom = min(self.right, other.right), min(self.bottom, other.bottom)
        return Rect(x, y, right - x, bottom - y) if right > x and bottom > y else None


def kept(low: int, high: int, size: int, want: int) -> int:
    """`want` as the position of something `size` long between `low` and
    `high`: moved the least that puts all of it inside, and at `low` where it
    is too long for that."""
    if size >= high - low:
        return low
    return max(low, min(want, high - size))


def place_over(size: tuple[int, int], parent: Rect | None, screen: Rect,
               frame: tuple[int, int] = (0, 0)) -> tuple[int, int]:
    """Where the top left corner of a window of `size` goes.

    In the middle of `parent`, and wholly on `screen`. `frame` is what the
    window manager adds to `size` (`_frame`). With no parent -- or one that
    has no size to speak of, which is how a window that is not on screen
    reads -- the middle of the screen.

    Where the window is larger than what it is placed in, its top left corner
    is lined up with that area's and the screen then has the last word, so a
    window that is too tall for its parent still starts at the parent's top.
    A parent that shares nothing with `screen` is on a display `screen` does
    not describe: the window stays inside the parent, and is not pulled back
    to a screen it was never on.
    """
    width, height = size[0] + frame[0], size[1] + frame[1]
    area, on_screen = screen, True
    if parent is not None and parent.w > 1 and parent.h > 1:
        visible = parent.overlap(screen)
        if visible is not None:
            # The part of the parent that can be seen: one dragged half off
            # the screen is still where the operator is looking.
            area = visible
        else:
            area, on_screen = parent, False
    x = kept(area.x, area.right, width, area.x + (area.w - width) // 2)
    y = kept(area.y, area.bottom, height, area.y + (area.h - height) // 2)
    if on_screen:
        x = kept(screen.x, screen.right, width, x)
        y = kept(screen.y, screen.bottom, height, y)
    return x, y


def rect_of(widget: tk.Misc) -> Rect:
    """The window's client area on the screen."""
    return Rect(widget.winfo_rootx(), widget.winfo_rooty(),
                widget.winfo_width(), widget.winfo_height())


def screen_of(widget: tk.Misc) -> Rect:
    """The screen a window lands on: the virtual root where Tk has one,
    which on Windows spans every monitor, else the main display."""
    try:
        width, height = widget.winfo_vrootwidth(), widget.winfo_vrootheight()
        if width > 1 and height > 1:
            return Rect(widget.winfo_vrootx(), widget.winfo_vrooty(),
                        width, height)
    except tk.TclError:
        pass
    return Rect(0, 0, widget.winfo_screenwidth(), widget.winfo_screenheight())


def _borders(widget: tk.Misc) -> tuple[int, int, int]:
    """`BORDERS` at this display's scaling: each side, above, below."""
    try:
        factor = float(widget.tk.call("tk", "scaling")) / (96 / 72)
    except (tk.TclError, ValueError):
        factor = 1.0
    side, above, below = (round(edge * factor) for edge in BORDERS)
    return side, above, below


def _frame(widget: tk.Misc) -> tuple[int, int]:
    """What the window manager adds to a window's width and to its height."""
    side, above, below = _borders(widget)
    return 2 * side, above + below


def framed(window: tk.Misc) -> Rect:
    """What a window covers on the screen: its client area, the title bar
    above it and the borders around it.

    A position counts them and a size does not (`BORDERS`), so a window is
    centred in another by their frames, not by what lies under the title bar:
    by the client areas alone it sat half a title bar -- 14 pixels -- low.
    A widget that is not a window of its own has none around it."""
    area = rect_of(window)
    if window.winfo_toplevel() is not window:
        return area
    side, above, below = _borders(window)
    return Rect(area.x - side, area.y - above,
                area.w + 2 * side, area.h + above + below)


def _on_screen(widget: tk.Misc) -> bool:
    try:
        return bool(widget.winfo_viewable())
    except tk.TclError:
        return False


def open_over(child: Window, parent: tk.Misc | None = None, *,
              size: tuple[int, int] | None = None) -> tuple[int, int]:
    """Put the window `child` in the middle of `parent`, wholly on the screen.

    `parent` is the window the question came from -- by default the one the
    child belongs to. Returns the position it was given.

    **Give `size` where the window has one**, and call this before anything
    asks Tk to lay it out: the window is then born where it belongs, at that
    size. Asked for its size, a window that has none yet has to be mapped to
    measure, which puts it wherever the window manager likes first. A window
    that has no size of its own is measured withdrawn, and shown again only
    where the window it belongs to is showing -- one transient to a withdrawn
    window stays withdrawn, as it always has.
    """
    owner = parent if parent is not None else child.master
    try:
        showing = owner is not None and _on_screen(owner)
        shown = size is None and showing
        if size is None:
            child.withdraw()
            child.update_idletasks()
            size = (child.winfo_reqwidth(), child.winfo_reqheight())
            sized = False
        else:
            sized = True
        around = framed(owner) if owner is not None and showing else None
        x, y = place_over(size, around, screen_of(child), _frame(child))
        child.geometry(f"{size[0]}x{size[1]}+{x}+{y}" if sized else f"+{x}+{y}")
        if shown:
            child.deiconify()
        return x, y
    except tk.TclError:
        # A window destroyed while it was being placed has no place to go.
        return 0, 0


def keep_on_screen(window: Window) -> None:
    """Move a window that has grown past an edge of the screen back inside,
    by the least it takes; one already inside stays where the operator put it."""
    try:
        if not _on_screen(window):
            return
        window.update_idletasks()
        frame = _frame(window)
        here = Rect(window.winfo_x(), window.winfo_y(),
                    window.winfo_width() + frame[0],
                    window.winfo_height() + frame[1])
        screen = screen_of(window)
        if not screen.holds(here.centre()):
            return                      # on a display this cannot describe
        x = kept(screen.x, screen.right, here.w, here.x)
        y = kept(screen.y, screen.bottom, here.h, here.y)
        if (x, y) != (here.x, here.y):
            window.geometry(f"+{x}+{y}")
    except tk.TclError:
        pass


class Wrapped:
    """Labels whose wrapping follows the width of the window they are in.

    A label wraps where it was told to when it was made, and a window made
    narrower than that shows its text cut off at the edge: the contact sheet's
    header wrapped at 940 pixels in a window 700 wide, and everything after
    the edge went unread. Here each label wraps at the window's width less
    `pad` -- what lies beside it and around it -- and is told again each time
    the window changes width.
    """

    #: Never wrapped narrower than this, whatever the window.
    FLOOR = 80

    #: What a label asks beyond the width it wraps at, for its own padding and
    #: border: a ttk label 3 pixels, a tk label 6. Left out, a line that fills
    #: the label asks more than the window it was wrapped for has.
    INSET = 6

    #: How long a sentence is left alone before the window's smallest size is
    #: worked out again for it. A sentence that follows a slider is written on
    #: every step of it, and working the size out is two layouts of the whole
    #: window: done on each write it made the contact sheet's sliders stutter
    #: (the demo-gui-tester, 2026-12-06). Done once the writing has stopped, it
    #: costs one.
    SETTLE_MS = 200

    def __init__(self, top: Window):
        self.top = top
        self._labels: list[tuple[Label, int | Callable[[], int]]] = []
        self._width = 0
        self._measuring = 0
        self._floor: tuple[int, int] | None = None   # set once kept whole
        self._timer: str | None = None
        top.bind("<Configure>", self._configured, add="+")
        top.bind("<Destroy>", self._destroyed, add="+")

    def add(self, label: Label, pad: int | Callable[[], int] = 0,
            var: tk.Variable | None = None) -> Label:
        """Wrap `label` at the window's width less `pad` -- a number, or a
        function giving it, for a label that sits beside something whose
        width is only known once it is drawn; the label back.

        Name the variable that holds its text as `var`, where it has one: the
        window's smallest size is worked out again once the text has changed
        and been left alone (`SETTLE_MS`), because a longer sentence wraps to
        more lines and asks more height. A write of the text it already holds
        changes nothing and costs nothing."""
        self._labels.append((label, pad))
        if var is not None:
            seen = [var.get()]

            def written(*_args: object) -> None:
                now = var.get()
                if now != seen[0]:
                    seen[0] = now
                    self._text_changed()

            var.trace_add("write", written)
        return label

    def at(self, width: int) -> None:
        """Wrap every label as it would be in a window `width` wide."""
        for label, pad in self._labels:
            try:
                margin = pad if isinstance(pad, int) else pad()
                label.configure(
                    wraplength=max(self.FLOOR, width - margin - self.INSET))
            except tk.TclError:
                pass                            # a label that has gone

    def fit(self) -> None:
        """Wrap every label for the width the window has."""
        width = self.top.winfo_width()
        if width > 1:
            self._width = width
            self.at(width)

    @contextmanager
    def measuring(self) -> Iterator[None]:
        """Hold the labels where `at` puts them while a size is worked out, and
        wrap them for the window's own width once it is.

        A window that was given a size has the news of it still to deliver, and
        Tk delivers it inside `update_idletasks`: told in the middle of a
        measurement made with the labels at their narrowest, it wrapped them to
        the window's width again, and what the window asked for was that width
        -- the frame position window's smallest came out 903 pixels, its own."""
        self._measuring += 1
        try:
            yield
        finally:
            self._measuring -= 1
            if not self._measuring:
                self.fit()

    def _configured(self, event: tk.Event) -> None:
        if (event.widget is self.top and event.width != self._width
                and not self._measuring):
            self.fit()

    def keep_whole_soon(self, floor: tuple[int, int] = (0, 0)) -> None:
        """`keep_whole` for the window, once it has been laid out the first time:
        the end of a constructor.

        A window just built and measured at once is laid out for the first
        time by the measuring -- first with its labels at their narrowest,
        which squeezes what is under them to nothing, and then again to put it
        back -- and costs twice what laying it out does: the shortcuts' 250
        widgets opened in 2.8 s where they take 1.25 s, cold. Measured after
        its first layout the same measuring takes 0.04 s, and the smallest size
        comes out the same (533 x 471). The window is not given a smallest size
        until then, which is the first moment of the event loop."""
        self._timer = self.top.after_idle(self._first_measure, floor)

    def _first_measure(self, floor: tuple[int, int]) -> None:
        self._timer = None
        try:
            if self.top.winfo_exists():
                keep_whole(self.top, self, floor)
        except tk.TclError:
            pass

    def _text_changed(self) -> None:
        """A sentence has changed: measure again once it has stopped doing so.
        Not before the window has been kept whole once, which is what says what
        its floor is."""
        if self._floor is None:
            return
        try:
            if self._timer is not None:
                self.top.after_cancel(self._timer)
            self._timer = self.top.after(self.SETTLE_MS, self._measure_again)
        except tk.TclError:
            self._timer = None

    def _measure_again(self) -> None:
        self._timer = None
        try:
            if self._floor is not None and self.top.winfo_exists():
                keep_whole(self.top, self, self._floor)
        except tk.TclError:
            pass

    def _destroyed(self, event: tk.Event) -> None:
        # A timer left to run past its window would find no command to call.
        if event.widget is self.top and self._timer is not None:
            try:
                self.top.after_cancel(self._timer)
            except tk.TclError:
                pass
            self._timer = None


def follow_width(canvas: tk.Canvas, inner: tk.Misc) -> Callable[[], None]:
    """Make a scrolled canvas ask for as much width as what is inside it.

    A canvas asks for 378 pixels whatever it holds, so a window's smallest size
    -- worked out from what its parts ask -- never saw the table in it: the
    shortcuts' rows ask 494 and the sheet's four pictures 976, and both windows
    could be made narrower than that and cut every row at the edge. Its height
    it keeps, a floor of a scroll's worth; the rest scrolls.

    Returns the function that does it, to call again where what is inside has
    changed width without changing size.
    """
    def follow() -> None:
        try:
            width = inner.winfo_reqwidth()
            if canvas.winfo_reqwidth() != width:
                canvas.configure(width=width)
        except tk.TclError:
            pass

    inner.bind("<Configure>", lambda _e: follow(), add="+")
    follow()
    return follow


def keep_whole(top: Window, wrapped: Wrapped | None = None,
               floor: tuple[int, int] = (0, 0)) -> tuple[int, int]:
    """Set the smallest `top` may be made, and say it.

    As wide as its widest row that cannot wrap, and then as tall as its
    controls need at that width -- measured with the wrapping labels
    (`Wrapped`) first at their narrowest, so that what asks for width is only
    what has to have it, and then at the width that comes out. `floor` is a
    size no smaller than which it may not be called, whatever the controls
    ask. Never more than the screen can be counted on to hold (`USABLE`).

    Windows had no smallest size, so a sheet was made 500 x 400 and lost its
    Scan button, and the main window's 900 x 600 left the toolbar half its
    height (Stefan, 2026-12-05: "nothing is collapsing to actually 0").
    """
    if wrapped is None:
        top.update_idletasks()
        width = max(top.winfo_reqwidth(), floor[0])
        height = max(top.winfo_reqheight(), floor[1])
    else:
        wrapped._floor = floor
        with wrapped.measuring():
            wrapped.at(0)
            top.update_idletasks()
            width = max(top.winfo_reqwidth(), floor[0])
            wrapped.at(width)
            top.update_idletasks()
            height = max(top.winfo_reqheight(), floor[1])
    screen = screen_of(top)
    width, height = min(width, screen.w), min(height, int(screen.h * USABLE))
    top.minsize(width, height)
    return width, height


def clamp_sashes(positions: Sequence[int], minimums: Sequence[int], total: int,
                 gap: int = 0) -> list[int]:
    """Where the dividers of a paned window go so that every pane has at least
    its minimum, each moved the least it takes.

    `positions` are the dividers' offsets along the window, in order -- one
    fewer than there are panes, each `gap` thick -- `minimums` what each pane
    must have and `total` how long the window is. A window too short for all
    of them gives the first panes what they ask and the last what is left.
    """
    count = len(minimums)
    latest = [0] * max(count - 1, 0)           # working back from the far end
    room = total
    for k in range(count - 2, -1, -1):
        room -= minimums[k + 1]
        latest[k] = room - gap
        room -= gap
    placed: list[int] = []
    for k in range(count - 1):
        earliest = (placed[-1] + gap if placed else 0) + minimums[k]
        placed.append(max(earliest, min(positions[k], latest[k])))
    return placed


class PaneLimits:
    """The least each pane of a paned window may be, held wherever a divider
    is dragged and wherever the window is made smaller.

    A `ttk.PanedWindow` has no smallest size for a pane: a divider dragged to
    the end leaves the pane beyond it nothing at all, and a window made
    smaller takes its share from every pane by weight, down to the same
    nothing. The filmstrip and the log both went that way and could not be
    brought back by looking. Each minimum is a function, asked each time,
    because what a pane needs is what its controls ask for, and that moves
    with the font and with the text they hold.
    """

    def __init__(self, pane: ttk.PanedWindow,
                 minimums: Sequence[Callable[[], int]]):
        self.pane = pane
        self.minimums = tuple(minimums)
        # Its own binding tag, after the class's: the class's binding is what
        # moves the divider, and this must run once it has.
        tag = f"PaneLimits{pane}"
        tags = pane.bindtags()
        pane.bindtags(tuple(tags[:2]) + (tag,) + tuple(tags[2:]))
        for sequence in ("<B1-Motion>", "<ButtonRelease-1>"):
            pane.bind_class(tag, sequence, self.hold)
        pane.bind("<Configure>", self._resized, add="+")

    def gap(self) -> int:
        """How thick a divider is, from where the first two panes are."""
        try:
            first, second = (self.pane.nametowidget(name)
                             for name in self.pane.panes()[:2])
            if str(self.pane.cget("orient")) == "horizontal":
                return max(0, second.winfo_x() - first.winfo_x()
                           - first.winfo_width())
            return max(0, second.winfo_y() - first.winfo_y()
                       - first.winfo_height())
        except (tk.TclError, ValueError):
            return 0

    def smallest(self) -> int:
        """The shortest the whole may be: every pane at its minimum."""
        return sum(m() for m in self.minimums) + self.gap() * (
            len(self.minimums) - 1)

    def hold(self, _event: tk.Event | None = None) -> None:
        """Put every divider where every pane has its minimum."""
        try:
            horizontal = str(self.pane.cget("orient")) == "horizontal"
            total = (self.pane.winfo_width() if horizontal
                     else self.pane.winfo_height())
            if total <= 1:
                return                          # not laid out yet
            positions = [int(self.pane.sashpos(i))
                         for i in range(len(self.minimums) - 1)]
            wanted = clamp_sashes(positions, [m() for m in self.minimums],
                                  total, self.gap())
            for index, (now, then) in enumerate(zip(wanted, positions)):
                if now != then:
                    self.pane.sashpos(index, now)
        except tk.TclError:
            pass

    def _resized(self, _event: tk.Event) -> None:
        # Twice: the paned window shares out the change of size once it is
        # idle, and what it does then is what has to be held.
        self.hold()
        self.pane.after_idle(self.hold)


def working_window(root: tk.Misc | None) -> tk.Misc | None:
    """The window of this program the operator is working in: whichever has
    the keyboard, else the main one. None where there is none to name.

    What a question is opened over. A question asked from the contact sheet is
    about the sheet, and one left to default to the main window opens on the
    window behind it."""
    if root is None:
        return None
    try:
        focused = root.focus_get()
        if focused is not None:
            top = focused.winfo_toplevel()
            if _on_screen(top):
                return top
    except (KeyError, tk.TclError):
        # focus_get names a pop-down list by a name Tk cannot look up.
        pass
    try:
        return root if root.winfo_exists() else None
    except tk.TclError:
        return None


class Parented:
    """A dialog module -- `messagebox`, `filedialog`, `simpledialog` -- whose
    dialogs open over the window the operator is working in unless the call
    names one.

    Every other attribute is the module's own, so ``messagebox.YES`` is what it
    was, and a test that replaces ``messagebox.showinfo`` replaces it here.
    """

    #: What the dialog modules call, by prefix: the functions that open one.
    OPENING = ("show", "ask")

    def __init__(self, module: Any, parent: Callable[[], tk.Misc | None]):
        self._module = module
        self._parent = parent

    def __getattr__(self, name: str) -> Any:
        found = getattr(self._module, name)
        if not (callable(found) and name.startswith(self.OPENING)):
            return found

        def opened(*args: Any, **options: Any) -> Any:
            if options.get("parent") is None:
                parent = self._parent()
                if parent is not None:
                    options["parent"] = parent
            # Looked up as it is called, not as it was when this was made: a
            # test or the tour that has put its own answer in the module since
            # is what gets called.
            return getattr(self._module, name)(*args, **options)

        opened.__name__ = name
        return opened


class Main:
    """The main window, which a dialog is opened over when no other window
    is in use. One a process: set when it is made."""

    root: tk.Misc | None = None


def _in_use() -> tk.Misc | None:
    return working_window(Main.root)


#: The dialog modules as the window uses them. One each for the whole process,
#: not one per copy of `tools/gui.py`: the tests load that file more than once,
#: and a test that replaces ``messagebox.showinfo`` must replace the one the
#: window it drives calls.
messagebox = Parented(_messagebox, _in_use)
filedialog = Parented(_filedialog, _in_use)
simpledialog = Parented(_simpledialog, _in_use)
