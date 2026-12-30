#!/usr/bin/env python3
"""The scanning window with the strip in it: the main window and the contact
sheet as one.

    make run-strip                # the real scanner
    make run-strip-demo           # a stored walk, nothing on the bus

`tools/gui.py` is the window this is made of. Everything it does -- the
scanner, the library, the rolls, the questions, the log -- is that file's code
and runs here unchanged; this file only says where things stand:

    left    the histogram, the large picture, and under it the settings
    right   the strip's frames, with what belongs to the frame clicked beside
            them, and under them the progress and the two buttons

Stefan chose the arrangement from three sketches (2026-12-30). It is started
by its own command, and `make run` opens the window it always did.

**No small print stands in it.** What the main window says in grey beside a
control is shown here once the pointer has rested on that control (`Hint`).
What stays on screen is a control, a warning, or the answer to a press.

What is different on purpose, beyond the places of things:

- A click on a frame picks it, and its box ticks it. On the sheet of its own a
  click did both, which was right where nothing else could be done to a frame;
  here a click is how its position is reached.
- The sheet stays open once its roll is handed over, and a frame that has been
  scanned shows its scan. Its prescan is kept and one right-click away.
- The scan settings are there once. The sheet had a copy of its own, because it
  covered the window that held the others.
- The keys act on what was clicked last, the strip or the large picture.
- A strip is only ever prescanned from its button and its key. Its frames are
  scanned from their pictures, so there is no "Scan roll" and no "dry run".
- Five settings are not offered (`StripWindow.NOT_OFFERED`), each held at one
  value: infrared is read at the scan's resolution, a walk aims nothing, and
  the film moves the way the buttons say.
"""
from __future__ import annotations

import math
import queue
import sys
import threading
import time
import tkinter as tk
from collections.abc import Callable, Iterable
from pathlib import Path
from tkinter import ttk

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rps7200 import (                                     # noqa: E402
    contact, export, hostload, library, preview, shortcuts, tiff,
)
from rps7200.direct import FILM_BW, FILM_TYPES, METER_MODES  # noqa: E402
from rps7200.framing import APERTURE_UNITS, scan_window   # noqa: E402
from rps7200.mono import MONO_CHANNEL, MONO_CHOICES       # noqa: E402
from rps7200.protocol import units_for_param              # noqa: E402
from rps7200.session import Result, frame_said, read_manifest  # noqa: E402
from tools import frame_edges, gui, windowing             # noqa: E402

_px, _font = gui._px, gui._font

#: The frame the keyboard is on: the sketch's blue.
PICKED = "#2f6fde"
#: Beside a shifted prescan, where the film showed nothing: the picture's own
#: background in the large view.
BESIDE = 27

# ---------------------------------------------------------------------------
# What has to be right, without a window
# ---------------------------------------------------------------------------

#: What one press of a position arrow may move, in order: the finest move the
#: transport can make, then each single command from `param` 1 up, the three
#: `gui.ADJUST_STEPS` names among them under their names. Dragging with the
#: right button held on Centre walks along it.
STEP_PARAMS = range(1, 41)


def step_ladder() -> tuple[str, ...]:
    named = {param: label for (_name, param), label
             in zip(gui.ADJUST_PARAMS.items(), gui.ADJUST_STEPS[1:])}
    return (gui.ADJUST_STEPS[0],) + tuple(
        named.get(param, f"{units_for_param(param):.1f} units")
        for param in STEP_PARAMS)


def step_after(choice: str, moved: int, ladder: tuple[str, ...]) -> str:
    """The step ``moved`` rungs along from ``choice``, held to the ends. One
    the ladder does not have is taken for the rung nearest its distance."""
    if choice in ladder:
        at = ladder.index(choice)
    else:
        units = gui.step_units(choice)
        at = min(range(len(ladder)),
                 key=lambda i: abs(gui.step_units(ladder[i]) - units))
    return ladder[max(0, min(len(ladder) - 1, at + moved))]


#: How small and how large a frame is drawn in the strip, on its longer side.
CELL_LEAST, CELL_MOST = 130, 330
#: How many stand beside each other where there is room to choose.
COLUMNS = 3


def cell_layout(width: int, around: int, least: int = CELL_LEAST,
                most: int = CELL_MOST) -> tuple[int, int]:
    """``(columns, longest side of a picture)`` for a strip ``width`` wide,
    ``around`` being what each cell takes beyond its picture. Three across;
    fewer where three would be too small to judge, more where three would be
    larger than a prescan is worth."""
    def side(columns: int) -> int:
        return int(width / columns) - around

    columns = COLUMNS
    while columns > 1 and side(columns) < least:
        columns -= 1
    while side(columns) > most:
        columns += 1
    return columns, max(least // 2, side(columns))


def turned_point(x: float, y: float, degrees: int = 0,
                 flipped: bool = False) -> tuple[float, float]:
    """Where a point of the prescan as scanned -- fractions across and down --
    lies on the picture turned as `preview.orient` turns it."""
    if flipped:
        x = 1.0 - x
    turn = int(degrees) % 360
    if turn == 90:
        return 1.0 - y, x
    if turn == 180:
        return 1.0 - x, 1.0 - y
    if turn == 270:
        return y, 1.0 - x
    return x, y


def moved_picture(arr: np.ndarray, fraction: float, degrees: int = 0,
                  flipped: bool = False) -> np.ndarray:
    """A drawn prescan with the film moved ``fraction`` of the aperture, as
    the scan will cut it: its own border is where the scan cuts, and what
    comes in from beyond the prescan is dark. ``arr`` is drawn already, turned
    and with its lines, so the move goes the way the film's axis lies on it."""
    before, after = gui.axis_mark(0.0, degrees, flipped), gui.axis_mark(
        1.0, degrees, flipped)
    along = 1 if before[0] == "x" else 0
    size = arr.shape[along]
    shift = int(round(fraction * size)) * (1 if after[1] > before[1] else -1)
    if not shift:
        return arr
    out = np.full_like(arr, BESIDE)
    if abs(shift) >= size:
        return out
    here = slice(shift, None) if shift > 0 else slice(None, shift)
    there = slice(None, -shift) if shift > 0 else slice(-shift, None)
    if along == 1:
        out[:, here] = arr[:, there]
    else:
        out[here] = arr[there]
    return out


def hint_text(says) -> str:
    """What a hint shows, out of where its words are kept: a sentence, a
    variable, a label or something to ask. Each once, the empty ones left
    out."""
    said: list[str] = []
    for source in says:
        if isinstance(source, str):
            text = source
        elif isinstance(source, tk.Variable):
            text = source.get()
        elif isinstance(source, tk.Misc):
            text = source.cget("text")
        else:
            text = source()
        text = str(text or "").strip()
        if text and text not in said:
            said.append(text)
    return "\n\n".join(said)


def hint_place(x: int, y: int, size: tuple[int, int],
               room: tuple[int, int]) -> tuple[int, int]:
    """Where a hint of ``size`` goes in a window of ``room`` with the pointer
    at (x, y): under it, over it where there is no room under, and never out
    of the window or under the pointer."""
    (wide, tall), (across, down) = size, room
    left = max(4, min(x + 8, across - wide - 4))
    under, over = y + 18, y - tall - 8
    return left, (under if under + tall + 4 <= down or over < 4 else over)


def picture_name(result) -> str:
    """What the line over the large picture says: which frame, and whether it
    is its prescan or its scan."""
    what = ("scan" if getattr(result, "kind", "") in ("frame", "scan")
            else "prescan")
    number = (getattr(result, "roll_number", 0)
              or getattr(result, "number", 0))
    return f"Frame {number}  ·  {what}" if number else what.capitalize()


def colours_said(x: int, y: int, values, exact: bool = True) -> str:
    """The channels under the pointer, and nothing else; marked where they
    come from the reduced copy (`gui.pixel_readout`)."""
    said = gui.pixel_readout(x, y, values).partition("   ")[2]
    return said if exact else f"≈ {said}"


def time_left(roll: str, one: str) -> str:
    """One figure for what is running: the roll's where it has one to give,
    the pass's own where there is no roll. ``roll`` and ``one`` are the main
    window's two lines."""
    if roll:
        return roll.rpartition(", ")[2] if roll.endswith(" left") else ""
    return one


#: Ways out of windows this one has not got: Escape is Stop here, everywhere.
NOT_HERE = frozenset({"sheet_close", "adjust_close"})


def strip_keys(keys: dict[str, str]) -> dict[str, str]:
    """``{sequence: action id}`` while the strip is what was clicked last: the
    contact sheet's keys, with the frame position window's over them where the
    two want the same one. So Left and Right move the picked frame's position
    -- Shift with them, and Up and Down, go to another frame -- and Return
    keeps a frame and goes on to the next."""
    out = {}
    for scope in ("sheet", "adjuster"):
        out.update({sequence: action for sequence, action
                    in shortcuts.in_scope(keys, scope).items()
                    if action not in NOT_HERE})
    return out


def about(seconds: float) -> str:
    """A cost as a button says it: "26 min", not "26m 04s"."""
    if seconds < 90:
        return f"{int(round(seconds))} s"
    minutes = int(round(seconds / 60))
    if minutes < 90:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min"


def scan_button_text(count: int, seconds: float | None) -> str:
    if not count:
        return "Scan frames"
    said = f"Scan {gui.counted(count, 'frame')}"
    return said if seconds is None else f"{said}, {about(seconds)}"


def settings_said(film: str, dpi: str, infrared: bool, fmt: str,
                  folder: str) -> str:
    """The line beside the buttons: how the next scan is made."""
    said = [film, f"{gui.dpi_text(dpi)} dpi"]
    if infrared:
        said.append("infrared")
    where = "/".join(Path(folder).parts[-2:]) if folder else ""
    said.append(f"{fmt.upper()} to {where}" if where
                else "no copy, library only")
    return "  ·  ".join(said)


def scanned_files(manifest: dict, folder: Path, root,
                  wanted: Iterable[int]) -> list[dict]:
    """What to read the scans of the frames ``wanted`` from: each one's
    record in ``manifest`` (a roll.json), its ``frameNN.tif`` where it is
    there, and its library entry where that is. One with neither is left out:
    its cell goes on showing the prescan."""
    numbers = {int(n) for n in wanted}
    out = []
    for record in manifest.get("frames") or ():
        try:
            number = int(record["number"])
        except (KeyError, TypeError, ValueError):
            continue
        if number not in numbers or record.get("error"):
            continue
        name, entry = record.get("file"), record.get("entry")
        path = Path(folder) / str(name) if name else None
        if path is not None and not path.is_file():
            path = None
        filed = (Path(root) / Path(str(entry).replace("\\", "/")).name
                 if entry and root else None)
        if filed is not None and not (filed / "scan.json").is_file():
            filed = None
        if path is None and filed is None:
            continue
        out.append({"number": number, "record": record, "path": path,
                    "entry": filed})
    return sorted(out, key=lambda job: job["number"])


#: The longest side of a scan read back for the strip. The large view reads
#: the scan's own pixels as soon as it is shown (`ScannerGui._load_full`).
KEPT_SIDE = 640


def read_scan(job: dict) -> tuple[np.ndarray, dict]:
    """One scan of an earlier session, small, the way the scanner sent it --
    as a live pass's picture is held, and turned as it is drawn -- and what
    its entry says of it. From the roll's own file, which is quicker to read;
    from the library, corrected, where that has gone."""
    record, meta = job["record"], {}
    if job["entry"] is not None:
        try:
            filed = gui.json.loads((job["entry"] / "scan.json").read_text(
                encoding="utf-8"))
            meta = dict(filed.get("scan") or {})
        except (OSError, ValueError):
            meta = {}
    if job["path"] is not None:
        try:
            image = preview.unorient(tiff.read(str(job["path"])),
                                     int(record.get("rotation") or 0),
                                     bool(record.get("flipped")))
            return np.array(preview.downscale(image, KEPT_SIDE)), meta
        except (OSError, ValueError):
            if job["entry"] is None:
                raise
    image, _record = library.corrected(job["entry"])
    return np.array(preview.downscale(image, KEPT_SIDE)), meta


def reversal_of(result) -> tuple[int, bool]:
    """What turns a pass the carriage sent back reversed the way its prescan
    lies (`ScanSession._note_reversal`); nothing for almost every pass."""
    said = (getattr(result, "meta", None) or {}).get("reversal")
    return (int(said[0]), bool(said[1])) if said else (0, False)


def undone(turn: tuple[int, bool]) -> tuple[int, bool]:
    """The arrangement that takes ``turn`` back (`preview.compose`)."""
    degrees, flipped = turn
    return (degrees % 360, True) if flipped else (-degrees % 360, False)


# ---------------------------------------------------------------------------
# Small parts
# ---------------------------------------------------------------------------


class Fixed(tk.BooleanVar):
    """A setting this window does not offer. It is read as the main window's
    is and holds one value, whatever a settings file, a preset or a roll
    opened puts into it."""

    def __init__(self, held: bool):
        self._held = held
        super().__init__(value=held)

    def set(self, _value) -> None:
        super().set(self._held)


class Hint:
    """The small print of a control: there once the pointer has rested on it,
    gone when it leaves or presses.

    Drawn in the window itself, over what stands there. A window of its own
    would take the keyboard on one system and be left behind on another.
    One at a time, whichever control it belongs to.
    """

    WAIT_MS, LOOK_MS, WIDE = 600, 250, 320
    BACK, INK, EDGE = "#2b2b2b", "#f2f2f2", "#5c5c5c"
    #: The one waiting or shown.
    now: Hint | None = None

    def __init__(self, widget: tk.Misc, *says):
        self.widget, self.says = widget, says
        self.label: tk.Label | None = None
        self._job: str | None = None
        widget.bind("<Enter>", self._entered, add="+")
        for sequence in ("<Leave>", "<ButtonPress>", "<Destroy>"):
            widget.bind(sequence, lambda _e: self.hide(), add="+")

    @classmethod
    def clear(cls) -> None:
        if cls.now is not None:
            cls.now.hide()

    def _entered(self, _event) -> None:
        Hint.clear()
        Hint.now = self
        self._job = self.widget.after(self.WAIT_MS, self.show)

    def show(self) -> None:
        self._job = None
        try:
            said, top = hint_text(self.says), self.widget.winfo_toplevel()
            if not said:
                return
            self.label = tk.Label(
                top, text=said, justify="left", wraplength=_px(self.WIDE),
                background=self.BACK, foreground=self.INK, font=_font(12),
                padx=_px(9), pady=_px(6), highlightthickness=1,
                highlightbackground=self.EDGE)
            x, y = hint_place(
                top.winfo_pointerx() - top.winfo_rootx(),
                top.winfo_pointery() - top.winfo_rooty(),
                (self.label.winfo_reqwidth(), self.label.winfo_reqheight()),
                (top.winfo_width(), top.winfo_height()))
            self.label.place(x=x, y=y)
            self.label.lift()
            self._job = self.widget.after(self.LOOK_MS, self._look)
        except tk.TclError:
            self.hide()

    def _look(self) -> None:
        """Gone too where the control was scrolled away from under the
        pointer, which sends no <Leave> until it moves."""
        self._job = None
        try:
            under = self.widget.winfo_containing(
                *self.widget.winfo_pointerxy())
        except (tk.TclError, KeyError):
            under = None
        if under is not self.widget:
            self.hide()
            return
        self._job = self.widget.after(self.LOOK_MS, self._look)

    def hide(self) -> None:
        if Hint.now is self:
            Hint.now = None
        job, label = self._job, self.label
        self._job = self.label = None
        try:
            if job is not None:
                self.widget.after_cancel(job)
            if label is not None:
                label.destroy()
        except tk.TclError:
            pass


def hint(widgets, *says) -> None:
    """The same words on each of ``widgets``: a control and its name."""
    for widget in ([widgets] if isinstance(widgets, tk.Misc) else widgets):
        Hint(widget, *says)


class ArmedButton(tk.Label):
    """A button that stays pressed, in colour, until it has been used.

    A label drawn as one: macOS gives its own buttons no colour."""

    def __init__(self, parent, text: str, run: Callable[[], None]):
        super().__init__(parent, text=text, takefocus=1, padx=_px(10),
                         pady=_px(3), highlightthickness=1,
                         highlightbackground="#8a8a8a", highlightcolor=PICKED)
        self._run = run
        self._plain = (self.cget("background"), self.cget("foreground"))
        self.armed = False
        self.bind("<Button-1>", lambda _e: self._run())
        for sequence in ("<space>", "<Return>"):
            self.bind(sequence, lambda _e: (self._run(), "break")[1])

    def arm(self, armed: bool) -> None:
        self.armed = bool(armed)
        back, ink = (PICKED, "#ffffff") if self.armed else self._plain
        self.configure(background=back, foreground=ink,
                       highlightbackground=PICKED if self.armed else "#8a8a8a")


class Fold(ttk.Frame):
    """A group of settings that opens and closes by its title.

    The title says how many of its settings are not at their default, as the
    main window's panels do, so what is folded away and changed is still seen.
    """

    def __init__(self, parent, title: str, shown: bool = False,
                 changed: Callable[[], None] | None = None):
        super().__init__(parent)
        self.title, self.shown, self._changed = title, False, changed
        self.head = ttk.Frame(self)
        self.head.pack(fill="x")
        self.button = ttk.Button(self.head, style="Toolbutton",
                                 command=self.toggle)
        self.button.pack(side="left")
        self.body = ttk.Frame(self, padding=(_px(20), 2, 0, _px(8)))
        self.show(shown)

    def show(self, shown: bool) -> None:
        self.shown = bool(shown)
        self.button.configure(
            text=f"{'▾' if self.shown else '▸'}  {self.title}")
        if self.shown:
            self.body.pack(fill="x")
        else:
            self.body.pack_forget()

    def toggle(self) -> None:
        self.show(not self.shown)
        if self._changed is not None:
            self._changed()


class HeldButton(ttk.Button):
    """A button that goes on while it is held down.

    A press acts at once; held, it acts again after a moment and then steadily.
    Reached by the keyboard it acts once, as any button.
    """

    WAIT_MS, EVERY_MS = 380, 70

    def __init__(self, parent, run: Callable[[], None], **options):
        super().__init__(parent, command=self._invoked, **options)
        self._run, self._job, self._by_hand = run, None, False
        self.bind("<ButtonPress-1>", self._pressed)
        self.bind("<ButtonRelease-1>", self._released)
        self.bind("<Destroy>", lambda _e: self._stop())

    def _pressed(self, _event) -> None:
        if self.instate(["disabled"]):
            return
        self._by_hand = True
        self._run()
        self._job = self.after(self.WAIT_MS, self._again)

    def _again(self) -> None:
        self._job = None
        self._run()
        self._job = self.after(self.EVERY_MS, self._again)

    def _released(self, _event) -> None:
        self._stop()
        # Let go once the button's own command has had its turn: the press
        # has acted already, and that turn is not another one.
        self.after_idle(self._let_go)

    def _let_go(self) -> None:
        self._by_hand = False

    def _invoked(self) -> None:
        if not self._by_hand:
            self._run()

    def _stop(self) -> None:
        if self._job is not None:
            try:
                self.after_cancel(self._job)
            except tk.TclError:
                pass
            self._job = None


class ChannelItem:
    """One channel of the view menu, set as the main window sets its button."""

    def __init__(self, menu: tk.Menu, label: str):
        self._menu, self._label = menu, label

    def configure(self, state: str) -> None:
        self._menu.entryconfigure(self._label, state=state)


class FlatHistogram(gui._HistogramPanel):
    """The histogram beside its figures, over the whole width above the
    picture: the picture's half of the window is too narrow to share."""

    WIDTH = 200

    def __init__(self, parent):
        super().__init__(parent)
        self._last = None
        # What it was measured on is said on it, not over it.
        self.l_source.pack_forget()
        self.table.pack_configure(side="right", fill="none", pady=(4, 6))
        self.canvas.pack_configure(side="left", fill="x", expand=True,
                                   padx=(8, 12), pady=6)
        self.canvas.bind("<Configure>", self._fit)
        hint((self.canvas, self.table, *self.table.winfo_children()),
             self.v_source)

    def place(self) -> None:
        pass                                 # where it stands is the window's

    def footprint(self) -> int:
        return 0

    def _fit(self, event) -> None:
        """As wide as the picture under it, and drawn again when that moves."""
        if event.width > 1 and event.width != self.WIDTH:
            self.WIDTH = event.width
            if self._last is not None:
                self.show(*self._last)

    def waiting(self, source: str) -> None:
        self.v_source.set(source)
        self._note("")

    def _note(self, text: str) -> None:
        self._last = None
        super()._note(text)

    def show(self, counts, clipped) -> None:
        self._last = (counts, clipped)
        super().show(counts, clipped)


class StripPane(tk.Frame):
    """Where the sheet stands inside the main window.

    The sheet speaks to the window it is in -- its title, its smallest size,
    what its close button does. Here that window is a part of another one, so
    the title goes to the line above the strip and the rest needs no answer.
    """

    def __init__(self, parent, window: StripWindow):
        super().__init__(parent)
        self._window = window
        #: What the sheet has built elsewhere in the window, and takes along.
        self.guests: list[tk.Misc] = []

    def title(self, text: str) -> None:
        self._window.strip_titled(text)

    def protocol(self, *_args) -> None:
        pass

    def minsize(self, *_args) -> None:
        pass

    def destroy(self) -> None:
        for guest in self.guests:
            try:
                guest.destroy()
            except tk.TclError:
                pass
        self.guests = []
        super().destroy()
        self._window.strip_gone(self)


# ---------------------------------------------------------------------------
# The strip
# ---------------------------------------------------------------------------


class Inspector(ttk.Frame):
    """What belongs to the frame picked in the strip, and nothing else."""

    WIDTH = 196
    #: How far the pointer goes for one rung of the step, held on Centre.
    DRAG = 9

    def __init__(self, sheet: StripSheet, parent):
        super().__init__(parent, padding=(_px(14), _px(4), 0, 0))
        self.sheet = sheet
        self.ladder = step_ladder()
        self._grabbed: tuple[int, str] | None = None
        self._loading = False
        step = sheet.gui.v_adjuststep

        # First and from the bottom: what a short window shortens is the note.
        self.b_only = ttk.Button(self, text="Scan only this one",
                                 command=sheet.scan_picked)
        self.b_only.pack(side="bottom", fill="x", pady=(4, 0))
        self.b_large = ttk.Button(self, text="Show large",
                                  command=lambda: sheet.show_large())
        self.b_large.pack(side="bottom", fill="x", pady=(8, 0))
        # The column is as wide as this whatever its frame is called.
        ttk.Frame(self, width=_px(self.WIDTH)).pack()
        self.v_title, self.v_place = tk.StringVar(), tk.StringVar()
        title = ttk.Label(self, textvariable=self.v_title,
                          font=_font(15, bold=True))
        title.pack(anchor="w")
        hint(title, self.v_place)
        self.c_tick = ttk.Checkbutton(self, text="Scan this frame",
                                      command=sheet._changed)
        self.c_tick.pack(anchor="w", pady=(_px(6), 0))
        self._line()

        self.v_read = tk.StringVar()
        hint(self._heading("Position"), self.v_read)
        row = ttk.Frame(self)
        row.pack(fill="x")
        self.b_left = HeldButton(row, lambda: sheet.step(-1), text="◀", width=3)
        self.b_left.pack(side="left")
        self.b_right = HeldButton(row, lambda: sheet.step(1), text="▶", width=3)
        self.b_right.pack(side="right")
        self.b_centre = ttk.Button(row, text="Centre", command=sheet.centre)
        self.b_centre.pack(side="left", fill="x", expand=True, padx=4)
        for number in (2, 3):
            self.b_centre.bind(f"<Button-{number}>", self._grab)
            self.b_centre.bind(f"<B{number}-Motion>", self._drag)
            self.b_centre.bind(f"<ButtonRelease-{number}>", self._let_go)
        hint((self.b_left, self.b_centre, self.b_right), self.v_read)
        # The Mac's right button for a mouse that has one.
        self.b_centre.bind("<Control-Button-1>", self._grab)
        self.b_centre.bind("<Control-B1-Motion>", self._drag)
        self.b_centre.bind("<ButtonRelease-1>", self._let_go, add="+")
        row = ttk.Frame(self)
        row.pack(fill="x", pady=(4, 0))
        named = ttk.Label(row, text="step")
        named.pack(side="left")
        self.c_step = ttk.Combobox(row, textvariable=step, width=14,
                                   state="readonly", values=self.ladder)
        self.c_step.pack(side="left", fill="x", expand=True, padx=(4, 0))
        hint((named, self.c_step), "How far one press moves the frame. Also "
             "with the right button held on Centre, dragged left or right.")
        self.b_reset = ttk.Button(self, text="Reset to the detector",
                                  command=sheet.reset_picked)
        self.b_reset.pack(fill="x", pady=(4, 0))

        self._heading("Turn")
        row = ttk.Frame(self)
        row.pack(fill="x")
        for text, run in (
                ("↺", lambda: sheet._on_selected(sheet._rotate, 270)),
                ("↻", lambda: sheet._on_selected(sheet._rotate, 90)),
                ("Flip", lambda: sheet._on_selected(sheet._flip))):
            ttk.Button(row, text=text, width=4, command=run).pack(
                side="left", fill="x", expand=True, padx=(0, 4))
        self._line()

        self._heading("Notes", above=0)
        self.t_notes = tk.Text(self, height=3, width=20, wrap="word",
                               font=_font(12), relief="solid", borderwidth=1,
                               highlightthickness=1, undo=True)
        self.t_notes.pack(fill="x")
        for sequence in ("<KeyRelease>", "<FocusOut>", "<<Paste>>", "<<Cut>>"):
            self.t_notes.bind(sequence, lambda _e: self.after_idle(self._noted))
        # Out of the box again, rather than a tab in a note.
        self.t_notes.bind("<Tab>", lambda e: (
            e.widget.tk_focusNext().focus_set(), "break")[1])

    def _heading(self, text: str, above: int = 10) -> ttk.Label:
        label = ttk.Label(self, text=text)
        label.pack(anchor="w", pady=(_px(above), 2))
        return label

    def _line(self) -> None:
        ttk.Separator(self).pack(fill="x", pady=(_px(10), _px(8)))

    # -- the step, by the right button on Centre ---------------------------

    def _grab(self, event) -> str:
        self._grabbed = (event.x_root, self.sheet.gui.v_adjuststep.get())
        self.b_centre.configure(text=self._grabbed[1])
        return "break"

    def _drag(self, event) -> str | None:
        if self._grabbed is None:
            return None
        x, was = self._grabbed
        now = step_after(was, int((event.x_root - x) / _px(self.DRAG)),
                         self.ladder)
        if now != self.sheet.gui.v_adjuststep.get():
            self.sheet.gui.v_adjuststep.set(now)
        self.b_centre.configure(text=now)
        return "break"

    def _let_go(self, _event) -> str | None:
        if self._grabbed is None:
            return None
        self._grabbed = None
        self.b_centre.configure(text="Centre")
        return "break"

    # -- the frame it shows ------------------------------------------------

    def load(self) -> None:
        """Another frame was picked: its tick, its note and its place."""
        result = self.sheet.picked
        if result is None:
            return
        self.c_tick.configure(variable=self.sheet.ticks[result.number])
        self._loading = True
        self.t_notes.delete("1.0", "end")
        self.t_notes.insert("1.0",
                            self.sheet.frame_notes.get(result.number, ""))
        self._loading = False
        self.refresh()

    def refresh(self) -> None:
        """Say again where the frame sits."""
        sheet, result = self.sheet, self.sheet.picked
        if result is None:
            return
        number = result.number
        self.v_title.set(sheet._tick_text(result))
        place = sheet._place_said(number)
        done = number in sheet.done
        self.v_place.set("  ·  ".join(filter(None, (
            place, "scanned" if done else "",
            "no picture here" if gui.is_blank(result) else ""))))
        offset = sheet.offsets.get(number, 0.0)
        said = (gui.say_distance(offset) if offset else "as walked")
        source = (sheet.proposals.get(number) or {}).get("source")
        if source == "operator":
            said += ", set by you"
        elif offset and source:
            said += f", {source}"
        self.v_read.set(said + gui.overhang_note(
            gui.frame_overhang(sheet.edges.get(number), offset)))

    def _noted(self) -> None:
        result = self.sheet.picked
        if result is None or self._loading:
            return
        said = self.t_notes.get("1.0", "end-1c").strip()
        if said == self.sheet.frame_notes.get(result.number, ""):
            return
        self.sheet.frame_notes[result.number] = said
        self.sheet.gui._keep_sheet_soon()


class StripSheet(gui._ContactSheet):
    """The contact sheet, in the window instead of over it."""

    CHOSEN = "#c98f1c"                       # his own position, in words

    def __init__(self, window: StripWindow, frames, **cells):
        #: Each frame's scan, by number: a result of this session or one read
        #: back from the roll. The cell shows it in place of the prescan.
        self.scans: dict[int, Result] = {}
        #: The frames he asked to see the prescan of although there is a scan.
        self.on_prescan: set[int] = set()
        #: Where each cell's picture was last drawn, in units.
        self._drawn_where: dict[int, float] = {}
        self.inspector: Inspector | None = None
        self._fit_job: str | None = None
        #: What the main window's sheet says in grey under a frame, by number:
        #: here it is that frame's hint.
        self._small_print: dict[int, str] = {}
        self.window = window
        super().__init__(window, frames, **cells)
        self._select(0)

    # -- its parts ---------------------------------------------------------

    def _make_top(self):
        pane = StripPane(self.window.strip_area, self.window)
        self.window.make_room()
        pane.pack(fill="both", expand=True)
        return pane

    def _build_head(self, outer) -> None:
        # On the line of the strip's title, which is the window's.
        row = ttk.Frame(self.window.strip_head)
        row.pack(side="right")
        self.top.guests.append(row)
        ttk.Button(row, text="Reset positions", command=self.reset_all).pack(
            side="right")
        ttk.Button(row, text="None", width=5,
                   command=lambda: self._set_all(False)).pack(side="right",
                                                              padx=4)
        ttk.Button(row, text="All", width=4,
                   command=lambda: self._set_all(True)).pack(side="right")
        # Said on the button that scans them (`StripWindow._frames_hint`).
        self.v_count = tk.StringVar()

    def _build_grid(self, outer) -> None:
        body = ttk.Frame(outer)
        body.pack(fill="both", expand=True)
        self.inspector = Inspector(self, body)
        self.inspector.pack(side="right", fill="y")
        ttk.Separator(body, orient="vertical").pack(side="right", fill="y",
                                                    padx=(_px(8), 0))
        # Drawn at the size it will have, where that is known: thirty-eight
        # pictures drawn at another first are drawn twice.
        room = (self.window.strip_area.winfo_width()
                - self.inspector.winfo_reqwidth() - _px(60))
        if room > _px(300):
            self.COLUMNS, self.CELL = cell_layout(room, self._around())
        super()._build_grid(body)
        for column in range(self.COLUMNS):
            self._grid.columnconfigure(column, weight=1, uniform="cells")
        self.canvas.bind("<Configure>", self._fit_soon, add="+")

    def _build_foot(self, outer) -> None:
        # The window's own button and count: they are there without a strip.
        self.b_scan = self.window.b_frames
        self.v_edges = self.window.v_edges

    def _build_options(self, parent) -> None:
        """The window's settings are the roll's. The one exposure for the
        roll is decided on the strip's pictures, so it is the sheet's, and
        stands with the other exposure settings."""
        window = self.window
        self.v_options = {key: getattr(window, f"v_{key}")
                          for key in self.OPTIONS}
        self.c_options = {}
        self.c_meter, self.l_meter = window.c_meter, window.l_meter
        self.l_blind = ttk.Label(parent)         # said beside the window's box
        self.l_options = ttk.Label(parent)       # nothing differs: one set
        host = ttk.Frame(window.exposure_box)
        host.pack(fill="x", pady=(_px(6), 0))
        self.top.guests.append(host)
        here, self._wrapped = self._wrapped, windowing.Wrapped(host)
        self._build_common(host)
        self._hint_small_print()
        for scale in self.c_stops.values():
            scale.configure(length=_px(90))
            scale.grid_configure(sticky="ew")
            scale.master.columnconfigure(1, weight=1)
        self._wrapped = here

    #: The ink of the main window's small print.
    SMALL_PRINT = "#777"

    def _hint_small_print(self) -> None:
        """What the main window's panel says in grey becomes the hint of the
        controls it stands beside. The word BETA and what is rough about it
        stay where they are, in their own colour."""
        self.l_hint.pack_forget()
        for box in (self._common_row, *self.p_common.winfo_children()):
            small = [w for w in box.winfo_children() if w.winfo_class()
                     == "TLabel" and str(w.cget("foreground"))
                     == self.SMALL_PRINT]
            if not small:
                continue
            sliders = [w for w in box.winfo_children()
                       if w in self.c_stops.values()]
            hint([w for w in box.winfo_children() if w not in small],
                 *([self.l_hint, "In stops. A double-click on a slider puts "
                    "it back to 0.", self.l_exposure] if sliders else
                   [self.l_exposure, *small] if self.c_rule in
                   box.winfo_children() else small))
            for label in small:
                (label.grid_remove if label.winfo_manager() == "grid"
                 else label.pack_forget)()

    def _show_exposure(self) -> None:
        """What would be sent is the sliders' hint; that nothing can be
        worked out stands under them."""
        super()._show_exposure()
        if self.exposure is not None:
            self.l_exposure.pack_forget()
        elif not self.l_exposure.winfo_manager():
            self.l_exposure.pack(anchor="w", pady=(2, 0),
                                 before=self.b_look.master)

    # The strip is in a window with a size of its own.
    def _fit_window(self, centre: bool = False) -> None:
        pass

    def _widen(self) -> None:
        pass

    def _handed_over(self) -> None:
        """The roll is handed over, and its frames come back into the strip:
        it stays, holding what was decided."""
        self.window._store_sheet_state(self.state())

    # -- the cells ---------------------------------------------------------

    def _around(self) -> int:
        """What a cell takes beyond its picture, on each side: its padding,
        the ring and its outline, and the gap inside it."""
        return 2 * (6 + self.RING + 2 + self.MOUNT) + 4

    def _cell_width(self) -> int:
        """How wide a cell's words may be: as its picture in its ring. A
        longer line pushed the picture beside it out of its column."""
        return self.CELL + 2 * (self.RING + self.MOUNT)

    def _fit_soon(self, _event=None) -> None:
        if self._fit_job is not None:
            self.top.after_cancel(self._fit_job)
        self._fit_job = self.top.after(140, self._fit_cells)

    def _fit_cells(self) -> None:
        """Draw the frames as large as the strip has become wide for."""
        self._fit_job = None
        if not self.alive():
            return
        columns, cell = cell_layout(self.canvas.winfo_width() - 10,
                                    self._around())
        # A pixel or two is not worth drawing the strip again for.
        if columns == self.COLUMNS and abs(cell - self.CELL) < 4:
            return
        before = self.COLUMNS
        self.COLUMNS, self.CELL = columns, cell
        self._bases.clear()
        for column in range(max(before, columns)):
            used = column < columns
            self._grid.columnconfigure(column, weight=1 if used else 0,
                                       uniform="cells" if used else "")
        self._place_cells()
        for result in self.frames:
            self._draw_cell(result)

    def _place_cells(self) -> None:
        for index, result in enumerate(self.frames):
            ring = self._rings.get(result.number)
            if ring is not None:
                ring.master.grid(row=index // self.COLUMNS,
                                 column=index % self.COLUMNS, sticky="nw")
                self._captions[result.number].configure(
                    wraplength=self._cell_width())

    def _draw_cell(self, result) -> None:
        picture = self._pictures.get(result.number)
        if picture is not None:
            picture.configure(image=self._render(result))

    def _cell(self, grid, result, row: int, column: int, index: int) -> None:
        super()._cell(grid, result, row, column, index)
        # The words under a picture pick the frame too. They opened the frame
        # position window, which is now what stands beside the strip.
        caption = self._captions[result.number]
        caption.bind(
            "<Button-1>", lambda _e, i=index: self._clicked(result.number, i))
        caption.master.grid_configure(sticky="nw")
        hint((self._tick_buttons[result.number], caption),
             lambda number=result.number: self._small_print.get(number, ""))

    def add_frame(self, result) -> None:
        """A prescan arrived while the strip is walked: its cell, now, rather
        than the whole strip at the end."""
        if result.image is None or not self.alive():
            return
        index = next((i for i, r in enumerate(self.frames)
                      if r.number == result.number), None)
        if index is not None:                # walked again: the same place
            self.frames[index] = result
            for held in (self._stats, self._bases):
                held.pop(result.number, None)
            self._draw_cell(result)
        else:
            index = len(self.frames)
            self.frames.append(result)
            self._cell(self._grid, result, index // self.COLUMNS,
                       index % self.COLUMNS, index)
            self.window._scrolls(
                self._rings[result.number].master,
                lambda amount, _side: self.canvas.yview_scroll(amount, "units"),
                precise=lambda dx, dy: gui._scroll_pixels(self.canvas, dx, dy))
        self._refresh_caption(result.number)
        self._changed()
        self._select(index)

    def shown(self, number: int) -> Result | None:
        """The scan frame ``number``'s cell shows, or None for its prescan."""
        return None if number in self.on_prescan else self.scans.get(number)

    def _cell_array(self, result) -> np.ndarray:
        """The frame's scan once there is one. Its prescan until then, drawn
        where it is set to sit: the edges of the picture are where the scan
        cuts, and the detector's red lines move with the film."""
        number = result.number
        self._drawn_where[number] = offset = self.offsets.get(number, 0.0)
        scan = self.shown(number)
        if scan is not None:
            turn = preview.compose(reversal_of(scan),
                                   (result.rotation, result.flipped))
            turned = preview.orient(scan.image, *turn)
            scale = min(self.CELL / max(turned.shape[1], 1),
                        self.CELL / max(turned.shape[0], 1))
            levels = getattr(scan, "levels", None)
            return preview.render(
                preview.sample(turned, scale, 0.0, 0.0,
                               max(1, int(turned.shape[1] * scale)),
                               max(1, int(turned.shape[0] * scale))),
                "RGB", self.gui.v_invert.get(),
                cuts=(preview.channel_levels(levels, "RGB")
                      if levels is not None else None))
        return moved_picture(super()._cell_array(result),
                             offset / APERTURE_UNITS, result.rotation,
                             result.flipped)

    def _refresh_caption(self, number: int) -> None:
        super()._refresh_caption(number)
        caption = self._captions.get(number)
        if caption is not None:
            caption.configure(wraplength=self._cell_width())
            small = str(caption.cget("foreground")) == self.SMALL_PRINT
            self._small_print[number] = caption.cget("text") if small else ""
            if small:
                caption.pack_forget()
            elif not caption.winfo_manager():
                caption.pack(anchor="w", after=self._tick_buttons[number])
        # Every change of a position comes through here, whoever made it.
        result = self._find(number)
        if (result is not None and number in self._pictures
                and self._drawn_where.get(number)
                != self.offsets.get(number, 0.0)):
            self._draw_cell(result)
        if self.inspector is not None and self.picked is result:
            self.inspector.refresh()
        self.window.position_moved(result)

    def _paint_rings(self) -> None:
        """Blue round the picked frame, red round one that will not be
        scanned, and nothing round the rest."""
        picked = self.picked
        for number, ring in self._rings.items():
            on = self.ticks[number].get() or number in self.done
            line = self.MOUNT_BG if on else self.SKIPPED
            ring.configure(
                background=line, highlightthickness=2,
                highlightbackground=(
                    PICKED if picked is not None and number == picked.number
                    else line))

    # -- the picked frame --------------------------------------------------

    @property
    def picked(self):
        return (self.frames[self.selected]
                if 0 <= self.selected < len(self.frames) else None)

    def _select(self, index: int) -> None:
        super()._select(index)
        if self.inspector is not None:
            self.inspector.load()

    def _clicked(self, number: int, index: int) -> None:
        """A click picks the frame. Its tick has a box, and Space."""
        self._select(index)
        self.window.act_on_strip()

    def _double_clicked(self, number: int, index: int) -> None:
        self._clicked(number, index)
        self.show_large()

    def show_large(self) -> None:
        """The picked frame in the large picture: its scan, or its prescan."""
        result = self.picked
        if result is not None:
            self.gui._show_seq((self.shown(result.number) or result).seq)

    def _show_selected(self) -> None:
        self.show_large()

    def step(self, direction: int) -> None:
        """One press of an arrow, as the frame position window steps."""
        result = self.picked
        if result is not None:
            self.put(result.number, gui.step_offset(
                self.offsets.get(result.number, 0.0), direction,
                gui.step_units(self.gui.v_adjuststep.get())))

    def centre(self) -> None:
        result = self.picked
        if result is not None:
            self.put(result.number, 0.0)

    def put(self, number: int, units: float) -> None:
        super().put(number, units)
        # What is being set is seen large, with the lines it is set against.
        result = self._find(number)
        if result is not None:
            self.window.show_position(result)

    def reset_picked(self) -> None:
        result = self.picked
        if result is not None:
            self.reset(result.number)
            self.window.show_position(result)
            self.gui._say(f"{self._frame_said(result.number)}: position reset "
                          "to the detector's")

    def scan_picked(self) -> None:
        result = self.picked
        if result is not None:
            self._scan((result.number,))

    def _accept(self) -> None:
        """Keep this frame and go to the next (`_FrameAdjuster._accept`)."""
        result = self.picked
        if result is None:
            return
        if result.number not in self.done:
            self.ticks[result.number].set(True)
            self._changed()
        if self.selected >= len(self.frames) - 1:
            self.gui._say("that was the last frame of the strip")
        else:
            self._move(1)

    # -- scans in place of prescans ----------------------------------------

    def take_scan(self, number: int, scan: Result) -> None:
        """Frame ``number`` has been scanned: show that from now on."""
        result = self._find(number)
        if result is None or scan.image is None:
            return
        self.scans[number] = scan
        self.on_prescan.discard(number)
        self._draw_cell(result)

    def drop_scan(self, scan: Result) -> None:
        """A scan was deleted: its frame shows the prescan again, and counts
        as not scanned where the window says so (`_sheet_done`)."""
        gone = [n for n, held in self.scans.items() if held is scan]
        for number in gone:
            del self.scans[number]
            self.on_prescan.discard(number)
            if number not in self.gui._sheet_done:
                self.done.discard(number)
            result = self._find(number)
            if result is not None:
                self._draw_cell(result)
                self._refresh_caption(number)
        if gone:
            self._changed()

    def swap(self, number: int) -> None:
        """Prescan or scan, in the cell and in the large picture."""
        if number not in self.scans:
            return
        self.on_prescan ^= {number}
        result = self._find(number)
        if result is not None:
            self._draw_cell(result)
            self.gui._show_seq((self.shown(number) or result).seq)

    def _orient(self, result, degrees: int = 0, flip: bool | None = None) -> str:
        said = super()._orient(result, degrees, flip)
        # The scan is the same photograph, and its file, once saved again, is
        # written the way it stands here.
        scan = self.scans.get(result.number)
        if scan is not None:
            scan.rotation, scan.flipped = preview.compose(
                reversal_of(scan), (result.rotation, result.flipped))
            self.window.turned_scan(scan)
        return said

    def scan_turned(self, scan: Result) -> bool:
        """A scan was turned in the large picture or the filmstrip: its frame
        here turns with it. True where it is one of this strip's."""
        for number, held in self.scans.items():
            result = self._find(number)
            if held is not scan or result is None:
                continue
            result.rotation, result.flipped = preview.compose(
                undone(reversal_of(scan)), (scan.rotation, scan.flipped))
            self.rotations[number] = result.rotation
            self.flips[number] = result.flipped
            self._draw_cell(result)
            self.gui._keep_sheet_soon()
            return True
        return False

    # -- the menu and the keys ---------------------------------------------

    def on_cell_menu(self, event: tk.Event, index: int) -> str:
        self.window.act_on_strip()
        return super().on_cell_menu(event, index)

    def _fill_cell_menu(self, index: int) -> None:
        """The sheet's menu, and under it what the large picture's menu has
        for the picture the cell shows: one menu for the frame."""
        super()._fill_cell_menu(index)
        window, menu, result = self.window, self.menu, self.frames[index]
        number = result.number
        # Return keeps a frame and goes on here (`strip_keys`).
        menu.entryconfigure("Set position ...", accelerator=(
            "" if strip_keys(window.keys).get(window.keys.get("sheet_adjust"))
            != "sheet_adjust" else window.accelerator("sheet_adjust")))
        menu.add_separator()
        menu.add_command(label="Scan only this frame ...",
                         command=lambda: self._scan((number,)))
        if number in self.scans:
            menu.add_command(
                label=("Show the scan" if number in self.on_prescan
                       else "Show prescan"),
                command=lambda: self.swap(number))
        window.add_file_items(menu, self.shown(number) or result)

    def _actions(self) -> dict:
        return {
            **super()._actions(),
            "adjust_left": lambda: self.step(-1),
            "adjust_right": lambda: self.step(1),
            "adjust_accept": self._accept,
            "adjust_previous": lambda: self._move(-1),
            "adjust_next": lambda: self._move(1),
            "adjust_centre": self.centre,
            "adjust_toggle": lambda: self._on_selected(self._toggle),
        }

    def rebind(self) -> None:
        """The window holds the keys (`StripWindow._bind_shortcuts`); the
        frame position window has its own."""
        if self._adjuster is not None and self._adjuster.alive():
            self._adjuster.rebind()

    # -- what the window's own parts say of the strip ----------------------

    def _changed(self) -> None:
        super()._changed()
        # Said of a frame left out, not of one that is done: its caption says
        # "scanned", and its picture is the scan.
        for number in self.done:
            if number in self._skips:
                self._skips[number].pack_forget()
        self.window.sync_frames_button(self)

    def _dismiss(self) -> None:
        # The window's meter box, greyed while the roll has one exposure.
        self.window.meter_free()
        super()._dismiss()


# ---------------------------------------------------------------------------
# The window
# ---------------------------------------------------------------------------


class StripWindow(gui.ScannerGui):
    """`gui.ScannerGui` with the strip in it."""

    #: The main window's settings, grouped as they stand here.
    PANELS = {
        "Scan frame": ("fine",),
        "Scan settings": ("film", "dpi", "ir"),
        "Save scans to": ("outfmt", "jpegq", "mono_channel"),
        "Exposure and metering": ("expmode", "exposure", "meter"),
        "Strip and roll": ("roll", "startat", "last", "predpi"),
        "Film notes": ("stock", "process", "subject", "notes", "tags",
                       "frame"),
        "Calibration": ("shading",),
    }
    #: And those that are no choice here (Stefan's call, 2026-12-30), with
    #: what each is held at. ``aim`` is a button that is used once, so it is
    #: never on as the window opens. `_controls_kept` leaves the main
    #: window's own answers in the settings file the two share.
    NOT_OFFERED = {"fast_ir": True, "correct": False, "dryrun": True,
                   "reverse": False, "aim": False}
    WALK_HOW = "Press \"Prescan strip\"."
    ROLL_BUTTON = "\"Prescan strip\""
    SCAN_BUTTON = "Scan frames"
    WRONG_WAY = "use back or forward instead"
    #: Open the first time.
    OPEN_FIRST = ("Scan frame",)
    GEOMETRY = "strip_geometry"
    SASHES = (("strip_outer", "_outer"), ("strip_split", "_side"))
    #: How long the answer to a press stands above the buttons, and how soon
    #: after the press a line of the log has to come to be one.
    ANSWER_MS, ANSWERS_WITHIN = 6000, 1.5
    SIZE = (1400, 860)
    #: The narrowest the picture and its settings may be.
    SIDE_LEAST = 470

    def __init__(self, *args, **options):
        self.folds: dict[str, Fold] = {}
        #: Which half the keys act on: the one clicked last.
        self._acting = "strip"
        self._opening = False                # a roll is being opened
        #: The prescan a strip opened on, until something else is asked for:
        #: its scan, once it is read back, takes its place.
        self._opened_on: Result | None = None
        self._settings_job = None
        #: Scans read back from rolls, landing: (token, number, result, why).
        self._scan_reads: queue.Queue = queue.Queue()
        #: Which strip's scans are still wanted; another number ends the
        #: thread that reads the last one's.
        self._scans_wanted = 0
        #: Each strip frame's scan, as this session took it or read it back,
        #: so a strip shown again does not read its files again.
        self._scan_of: dict[tuple[str, int], Result] = {}
        self._calibrated_at: float | None = None
        #: The large picture's whole caption, and the name shown for it.
        self._captioned = ("", "")
        self._pressed_at, self._answers = 0.0, 0
        super().__init__(*args, **options)

    # -- layout ------------------------------------------------------------

    def _build(self) -> None:
        #: Never on screen: the parts of the main window its own code goes on
        #: writing into, and this one says elsewhere or not at all.
        self._unseen = ttk.Frame(self.root)
        self._build_head()
        ttk.Separator(self.root).pack(fill="x")
        outer = self._outer = ttk.PanedWindow(self.root, orient="horizontal")
        outer.pack(fill="both", expand=True)
        side = self._side = ttk.PanedWindow(outer, orient="vertical")
        work = ttk.Frame(outer, padding=(_px(8), _px(6)))
        outer.add(side, weight=1)
        outer.add(work, weight=3)

        self._build_picture(side)
        self._build_filmstrip(side)
        self._build_settings(self._scrollable(side))
        self._build_work(work)
        self._sync_exposure()
        self._sync_film()
        self._show_estimate()

        self._limits = (
            windowing.PaneLimits(outer, [self._left_least, self._right_least]),
            windowing.PaneLimits(side, [self._preview_least,
                                        self._settings_least]))
        self._least: tuple[int, int] | None = None
        self.root.bind("<Configure>", self._root_resized, add="+")
        # Which half is acted on, from wherever in it the click lands.
        self.root.bind("<Button-1>", self._clicked_somewhere, add="+")
        # A menu's command follows no click of the window's own.
        self.root.bind_class("Menu", "<<MenuSelect>>",
                             lambda _e: self._pressed(), add="+")
        canvas, inner = self._column
        for widget, deep in ((inner, True), (canvas, False)):
            self._scrolls(widget,
                          lambda n, _side: canvas.yview_scroll(n, "units"),
                          precise=lambda dx, dy: gui._scroll_pixels(
                              canvas, 0, dy), deep=deep)
        for key in ("dpi", "predpi", "film", "meter", "ir", "fast_ir",
                    "outfmt", "outdir"):
            getattr(self, f"v_{key}").trace_add(
                "write", lambda *_a: self._settings_moved())

    def _build_head(self) -> None:
        """Which roll, what the scanner is doing, and what is needed once a
        month behind one button."""
        head = self._head = ttk.Frame(self.root, padding=(10, 6))
        head.pack(fill="x")
        self.b_which = ttk.Menubutton(head, text="No strip open")
        self.m_which = tk.Menu(self.b_which, tearoff=0,
                               postcommand=self._fill_roll_menu)
        self.b_which.configure(menu=self.m_which)
        self.b_which.pack(side="left")
        self.b_scanner = ttk.Menubutton(head, text="Scanner")
        self.m_scanner = tk.Menu(self.b_scanner, tearoff=0,
                                 postcommand=self._fill_scanner_menu)
        self.b_scanner.configure(menu=self.m_scanner)
        self.b_scanner.pack(side="right")
        self.v_calibrated = tk.StringVar(value="not calibrated yet")
        self.v_state = tk.StringVar(value="opening ...")
        state = ttk.Label(head, textvariable=self.v_state)
        state.pack(side="right", padx=(0, 14))
        self.light = tk.Canvas(head, width=_px(14), height=_px(14),
                               highlightthickness=0)
        self.light.pack(side="right", padx=(0, 8))
        self._bulb = self.light.create_oval(2, 2, 12, 12, outline="",
                                            fill=gui.LIGHT["idle"])
        hint((state, self.light, self.b_scanner), self.v_calibrated)
        self.v_frame_status = tk.StringVar()
        ttk.Label(head, textvariable=self.v_frame_status,
                  font=_font(13, bold=True)).place(relx=0.45, rely=0.5,
                                                   anchor="center")

    # -- the left: picture and settings ------------------------------------

    def _build_picture(self, parent) -> None:
        """From the top: the histogram, which frame this is with the channels
        under the pointer beside it, the picture, and how it is looked at."""
        super()._build_picture(parent)
        self.histogram.frame.destroy()       # the one over the picture
        self.histogram = FlatHistogram(self._picture_box)
        notes = self._preview_notes
        self._caption.pack_forget()
        self._readout.pack_forget()
        self.v_name = tk.StringVar()
        self._picture_name = ttk.Label(notes, textvariable=self.v_name,
                                       font=_font(13, bold=True),
                                       justify="left")
        self._picture_name.pack(side="left", padx=(_px(6), 0), pady=_px(4))
        self._readout.configure(width=0, foreground="",
                                font=_font(12, fixed=True))
        self._readout.pack(side="left", padx=(_px(16), 0))
        notes.pack_forget()
        notes.pack(side="top", fill="x", before=self.canvas)
        self.histogram.frame.pack(side="top", fill="x", before=notes)
        hint(self._picture_name, self.v_caption)
        self.v_caption.trace_add("write", lambda *_a: self._say_name())

    def _caption_for(self, result) -> str:
        said = super()._caption_for(result)
        self._captioned = (said, picture_name(result))
        return said

    def _say_name(self) -> None:
        """The picture's name for its caption, which is this line's hint. A
        caption that is no picture's is a failure, and is said whole."""
        said, (whole, name) = self.v_caption.get(), self._captioned
        idle = said == "nothing scanned yet"         # the picture says that
        self.v_name.set("" if idle else name if said == whole else said)
        self._picture_name.configure(
            foreground="" if idle or said == whole else self.WRONG)

    #: What went wrong, in the line over the picture.
    WRONG = "#d0453e"

    def _readout_said(self, x: int, y: int, values, exact: bool) -> str:
        return colours_said(x, y, values, exact)

    def _wrap_caption(self, _event=None) -> None:
        super()._wrap_caption()
        self._picture_name.configure(wraplength=max(
            _px(160), self._preview_notes.winfo_width() - _px(18)))

    def _build_view_bar(self, top) -> ttk.Frame:
        bar = ttk.Frame(top, padding=(6, 4))
        self.v_channel = tk.StringVar(value="RGB")
        box = ttk.Menubutton(bar, textvariable=self.v_channel, width=5)
        menu = tk.Menu(box, tearoff=0)
        self.channel_buttons = {}
        for name in preview.CHANNELS:
            menu.add_radiobutton(label=name, value=name,
                                 variable=self.v_channel,
                                 command=self._on_view_chosen)
            self.channel_buttons[name] = ChannelItem(menu, name)
        box.configure(menu=menu)
        box.pack(side="left")
        self.v_invert = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text="invert", variable=self.v_invert,
                        command=self._redraw_all).pack(side="left", padx=(8, 0))
        for text, width, run in (
                ("+", 2, lambda: self._zoom_by(2.0)),
                ("−", 2, lambda: self._zoom_by(0.5)),
                ("1:1", 3, lambda: self._set_zoom(self._finest())),
                ("Fit", 3, lambda: self._set_zoom(0.0))):
            ttk.Button(bar, text=text, width=width, command=run).pack(
                side="right")
        self.v_zoomtext = tk.StringVar(value="fit")
        zoom = ttk.Label(bar, width=6, anchor="e")
        zoom.pack(side="right", padx=(0, 6))
        # Beside a button that says Fit, only what is not that.
        self.v_zoomtext.trace_add("write", lambda *_a: zoom.configure(
            text=self.v_zoomtext.get().removeprefix("fit")))
        return bar

    def _build_filmstrip(self, parent) -> None:
        """The passes that are no frame of the strip -- a single scan, a
        prescan by hand -- in a row under the picture, where there are any to
        go to (`_redraw_strip`)."""
        self.strip = tk.Canvas(self._picture_box, background="#111",
                               height=_px(gui.THUMB_H + 12),
                               highlightthickness=0)
        self._scrolls(
            self.strip,
            lambda n, _side: self.strip.xview_scroll(n, "units"),
            precise=lambda dx, dy: gui._scroll_pixels(self.strip, dx or dy, 0))
        for sequence in gui.MENU_EVENTS:
            self.strip.bind(sequence, self.on_strip_menu)
        self.menu = tk.Menu(self.root, tearoff=0)

    def _panel(self, parent, title: str, folds: bool = True, says=()):
        """A group of settings with its count and its reset, as the main
        window's are, that opens and closes unless it is always wanted.
        ``says`` is the title's hint."""
        if folds:
            fold = Fold(parent, title, shown=title in self._open_folds(),
                        changed=self._folded)
            self.folds[title] = fold
            head, body, outer = fold.head, fold.body, fold
            named = fold.button
        else:
            outer = ttk.Frame(parent)
            head, body = ttk.Frame(outer), ttk.Frame(outer, padding=(0, 4, 0, 0))
            head.pack(fill="x")
            named = ttk.Label(head, text=title, font=_font(13, bold=True))
            named.pack(side="left")
            body.pack(fill="x")
        outer.pack(fill="x", pady=(0, _px(10)) if not folds else 0)
        if says:
            hint(named, *says)
        self._panel_marks[title] = (
            ttk.Label(head, foreground="#a8761f"),
            ttk.Button(head, text="↺", width=2,
                       command=lambda: self.on_reset_panel(title)))
        self._panel_boxes[title] = body
        return body

    def _open_folds(self) -> tuple[str, ...]:
        kept = self.remembered["window"].get("strip_open")
        return (tuple(str(t) for t in kept) if isinstance(kept, list)
                else self.OPEN_FIRST)

    def _folded(self) -> None:
        self._remember()

    def _row(self, parent, label: str = "", width: int = 9) -> ttk.Frame:
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=2)
        ttk.Label(row, text=label, width=width).pack(side="left")
        return row

    def _warning(self, parent, pad: int = 26) -> ttk.Label:
        """A line as wide as the column for what is wrong with a setting:
        in amber, and on screen for as long as there is something to say."""
        label = ttk.Label(parent, foreground="#8a6d00", justify="left",
                          wraplength=_px(300))
        self._column_wraps.add(label, pad=_px(pad))
        return label

    def _build_settings(self, column: ttk.Frame) -> None:
        self._column_wraps = windowing.Wrapped(column)
        self._settings_by_hand(self._panel(
            column, "Scan frame",
            says=("The frame in the scanner now, without the strip.",)))
        self._settings_scan(self._panel(column, "Scan settings", folds=False))
        self._settings_output(self._panel(column, "Save scans to",
                                          folds=False))
        self._settings_exposure(self._panel(column, "Exposure and metering"))
        self._settings_strip(self._panel(column, "Strip and roll"))
        self._settings_film(self._panel(
            column, "Film notes", says=(
                "About the whole film. A frame has its own notes beside the "
                "strip.",)))
        self._settings_calibration(self._panel(column, "Calibration"))

    def _settings_scan(self, box) -> None:
        row = self._row(box, "preset")
        self.v_preset = tk.StringVar()
        ttk.Button(row, text="Forget", width=6,
                   command=self.on_preset_delete).pack(side="right")
        ttk.Button(row, text="Save", width=5,
                   command=self.on_preset_save).pack(side="right", padx=4)
        self.preset_box = ttk.Combobox(row, textvariable=self.v_preset,
                                       width=10, state="readonly", values=[])
        self.preset_box.pack(side="left", fill="x", expand=True)
        self.preset_box.bind("<<ComboboxSelected>>", self.on_preset_chosen)

        row = self._row(box, "film")
        self.v_film = tk.StringVar(value="negative")
        film = ttk.Combobox(row, textvariable=self.v_film, width=10,
                            state="readonly", values=list(FILM_TYPES))
        film.bind("<<ComboboxSelected>>", lambda _e: self._sync_film())
        self.v_dpi = tk.StringVar(value="1800")
        dpi = ttk.Combobox(row, textvariable=self.v_dpi, width=7,
                           values=gui.dpi_choices(), style=gui.dpi_style(row))
        for sequence in ("<<ComboboxSelected>>", "<KeyRelease>"):
            dpi.bind(sequence, lambda _e: self._show_estimate())
        # From the right, so the film's box is what a narrow column shortens.
        ttk.Label(row, text="dpi").pack(side="right", padx=(4, 0))
        dpi.pack(side="right", padx=(6, 0))
        film.pack(side="left", fill="x", expand=True)

        self.v_ir = tk.BooleanVar(value=True)
        self.c_ir = ttk.Checkbutton(box, text="infrared (RGBI)",
                                    variable=self.v_ir,
                                    command=self._sync_infrared)
        self.c_ir.pack(anchor="w", pady=2)
        self.v_fast_ir = Fixed(self.NOT_OFFERED["fast_ir"])
        self.c_fast_ir = ttk.Checkbutton(self._unseen)
        self.l_fast_ir = ttk.Label(self._unseen)
        self.l_ir = self._warning(box, pad=44)

    def _settings_output(self, box) -> None:
        self.v_outdir = tk.StringVar(
            value=str(self.session.out_dir) if self.session.out_dir else "")
        self.v_outnote = tk.StringVar()
        row = ttk.Frame(box)
        row.pack(fill="x")
        ttk.Button(row, text="Clear", width=5,
                   command=lambda: self._set_outdir("")).pack(side="right")
        ttk.Button(row, text="Choose ...",
                   command=self.on_choose_out).pack(side="right", padx=4)
        self.e_outdir = ttk.Entry(row, textvariable=self.v_outdir, width=12)
        self.e_outdir.pack(side="left", fill="x", expand=True)
        for sequence in ("<Return>", "<FocusOut>"):
            self.e_outdir.bind(sequence, lambda _e: self._set_outdir(
                self.v_outdir.get().strip()))
        row = ttk.Frame(box)
        row.pack(fill="x", pady=(6, 0))
        self.v_outfmt = tk.StringVar(value=self.session.out_format)
        for label, value in (("TIFF", "tiff"), ("JPEG", "jpeg")):
            ttk.Radiobutton(row, text=label, value=value,
                            variable=self.v_outfmt,
                            command=self._sync_format).pack(side="left",
                                                            padx=(0, 6))
        hint((self.e_outdir, *row.winfo_children()), self.v_outnote)
        self.quality_row = ttk.Frame(row)
        self.quality_row.pack(side="left", padx=(8, 0))
        self.l_jpegq = ttk.Label(self.quality_row, text="Quality")
        self.l_jpegq.pack(side="left")
        self.v_jpegq = tk.StringVar(value=str(export.DEFAULT_QUALITY))
        lowest, highest = export.QUALITY_RANGE
        self.b_jpegq = ttk.Spinbox(
            self.quality_row, from_=lowest, to=highest, width=4,
            textvariable=self.v_jpegq, command=self._sync_format)
        self.b_jpegq.pack(side="left", padx=(6, 0))
        self.b_jpegq.bind("<FocusOut>", lambda _e: self._sync_format())
        self.l_jpegq_why = ttk.Label(self._unseen)
        row = self._mono_row = ttk.Frame(box)
        self.v_mono = tk.BooleanVar(value=False)
        self.c_mono = ttk.Checkbutton(
            row, text="one channel (black and white)", variable=self.v_mono,
            command=self._sync_mono_view)
        self.c_mono.pack(side="left")
        self.v_mono_channel = tk.StringVar(value=MONO_CHANNEL)
        self.l_mono_channel = ttk.Label(row, text="channel")
        self.l_mono_channel.pack(side="left", padx=(8, 4))
        self.b_mono_channel = ttk.Combobox(
            row, textvariable=self.v_mono_channel, width=5, state="readonly",
            values=list(MONO_CHOICES))
        self.b_mono_channel.pack(side="left")
        self.b_mono_channel.bind("<<ComboboxSelected>>",
                                 lambda _e: self._sync_mono_view())
        self._sync_format()

    def _sync_format(self) -> None:
        """The JPEG quality is there while JPEG is what is written."""
        super()._sync_format()
        if self.v_outfmt.get() == "jpeg":
            self.quality_row.pack(side="left", padx=(8, 0))
        else:
            self.quality_row.pack_forget()

    def _sync_mono(self) -> None:
        """One channel out is black and white's alone, and so is its row."""
        super()._sync_mono()
        if self.v_film.get() == FILM_BW:
            self._mono_row.pack(fill="x", pady=(4, 0))
        else:
            self._mono_row.pack_forget()

    def _settings_exposure(self, box) -> None:
        self.v_expmode = tk.StringVar(value="auto")
        self.v_expected = tk.StringVar()

        def expected(mode: str, otherwise: str = "") -> Callable[[], str]:
            return lambda: (self.v_expected.get()
                            if self.v_expmode.get() == mode else otherwise)

        auto = ttk.Radiobutton(box, text="meter automatically", value="auto",
                               variable=self.v_expmode,
                               command=self._sync_exposure)
        auto.pack(anchor="w")
        hint(auto, expected("auto"))
        row = ttk.Frame(box)
        row.pack(fill="x")
        by_hand = ttk.Radiobutton(row, text="set by hand", value="manual",
                                  variable=self.v_expmode,
                                  command=self._sync_exposure)
        by_hand.pack(side="left")
        self.v_exposure = tk.StringVar(value="1.0")
        self.e_exposure = ttk.Entry(row, textvariable=self.v_exposure, width=16)
        self.e_exposure.pack(side="left", padx=(8, 0))
        for sequence in ("<FocusIn>", "<Button-1>"):
            self.e_exposure.bind(sequence, self._claim_exposure)
        self.v_exposure.trace_add("write", lambda *_a: self._show_exposure())
        hint((by_hand, self.e_exposure), expected("manual"),
             "How many times the scanner's usual exposure: one number for "
             "all, or one each for red, green and blue.")
        row = self._row(box, "meter a roll", width=11)
        self.v_meter = tk.StringVar(value="each")
        self.c_meter = ttk.Combobox(row, textvariable=self.v_meter, width=8,
                                    state="readonly", values=list(METER_MODES))
        self.c_meter.pack(side="left")
        self.l_meter = ttk.Label(self._unseen)
        hint(row.winfo_children(), self.l_meter,
             "each: every frame is metered. once: the first frame's exposure "
             "for all of them. none: nothing is metered.",
             lambda: "" if self._open_strip() is not None else
             f"meter all frames the same [{contact.BETA_BADGE}]: one exposure "
             "for the whole roll, chosen on its pictures, is offered here "
             "once a strip is open.")
        #: Where the strip puts its one exposure for the whole roll.
        self.exposure_box = ttk.Frame(box)
        self.exposure_box.pack(fill="x")

    def _settings_strip(self, box) -> None:
        self.fields = {key: tk.StringVar() for key in (
            "stock", "roll", "frame", "process", "subject", "notes", "tags")}
        row = self._row(box, "roll")
        ttk.Button(row, text="New roll",
                   command=self.on_new_roll).pack(side="right", padx=(4, 0))
        ttk.Entry(row, textvariable=self.fields["roll"], width=14).pack(
            side="left", fill="x", expand=True)
        self.v_strip_note = tk.StringVar()
        hint(row.winfo_children(), self.v_strip_note)
        row = ttk.Frame(box)
        row.pack(fill="x")
        self.b_continue = ttk.Button(row, text="Continue",
                                     command=self.on_continue_roll)
        self._continue_roll: str | None = None
        row = self._row(box, "frames")
        self.v_startat = tk.StringVar(value="1")
        self.v_last = tk.StringVar(value="")
        ttk.Entry(row, textvariable=self.v_startat, width=4).pack(side="left")
        ttk.Label(row, text="to").pack(side="left", padx=4)
        ttk.Entry(row, textvariable=self.v_last, width=4).pack(side="left")
        hint(row.winfo_children(), "The first and the last frame to prescan. "
             "The last left empty: to the strip's end.")
        row = self._row(box, "prescan")
        self.v_predpi = tk.StringVar(value="300")
        ttk.Combobox(row, textvariable=self.v_predpi, width=6,
                     values=[str(d) for d in gui.PRESCAN_LADDER]).pack(
                         side="left")
        ttk.Label(row, text="dpi").pack(side="left", padx=(4, 0))
        ttk.Button(box, text="Rolls ...", command=self.on_reopen_survey).pack(
            fill="x", pady=(8, 0))
        self.v_correct = Fixed(self.NOT_OFFERED["correct"])
        self.v_correct_dry = Fixed(False)
        # A strip is prescanned, and its frames are scanned from their
        # pictures: "Prescan strip" and the roll's key are the same thing.
        self.v_dryrun = Fixed(self.NOT_OFFERED["dryrun"])
        self.b_roll = ttk.Button(self._unseen, command=self.on_roll)

    #: What "Prescan strip" does, on the button.
    WALK_SAID = (
        "Prescans the strip and shows its frames, about "
        f"{gui._duration(gui.walk_frame_seconds())} a frame at "
        f"{gui.PRESCAN_LADDER[0]} dpi. Nothing is scanned until you say so "
        "on the pictures. Pressed again it asks whether to add to the strip "
        "you have.")

    def _settings_film(self, box) -> None:
        for key in ("stock", "process", "subject", "notes", "tags", "frame"):
            row = self._row(box, key)
            ttk.Entry(row, textvariable=self.fields[key], width=14).pack(
                side="left", fill="x", expand=True)

    def _settings_by_hand(self, box) -> None:
        row = ttk.Frame(box)
        row.pack(fill="x")
        self.b_prescan = ttk.Button(row, text="Prescan",
                                    command=self.on_prescan)
        self.b_scan = ttk.Button(row, text="Scan", command=self.on_scan)
        self.v_estimate = tk.StringVar()
        hint(self.b_scan, self.v_estimate, lambda: self.v_summary.get())
        row = ttk.Frame(box)
        row.pack(fill="x", pady=(4, 0))
        self.b_prev = ttk.Button(row, text="◀ prev slide",
                                 command=lambda: self.on_move_frames(-1))
        self.b_next = ttk.Button(row, text="next slide ▶",
                                 command=lambda: self.on_move_frames(1))
        row = ttk.Frame(box)
        row.pack(fill="x", pady=(4, 0))
        self.b_fine_back = ttk.Button(row, text="◀ back",
                                      command=lambda: self.on_nudge(-1))
        self.b_fine_fwd = ttk.Button(row, text="forward ▶",
                                     command=lambda: self.on_nudge(1))
        self.v_fine = tk.StringVar(value=f"{gui.FINE_STEP_UNITS:.1f}")
        self.v_fine_note = tk.StringVar(
            value=gui.fine_preview(self.v_fine.get()))
        self.v_fine.trace_add("write", lambda *_: self.v_fine_note.set(
            gui.fine_preview(self.v_fine.get())))
        for pair in ((self.b_prescan, self.b_scan), (self.b_prev, self.b_next),
                     (self.b_fine_back, self.b_fine_fwd)):
            for button in pair:
                button.pack(side="left", fill="x", expand=True, padx=(0, 4))
        middle = ttk.Frame(row)
        middle.pack(side="left", padx=(0, 4), after=self.b_fine_back)
        ttk.Entry(middle, textvariable=self.v_fine, width=5,
                  justify="right").pack(side="left")
        ttk.Label(middle, text="units").pack(side="left", padx=(3, 0))
        hint((self.b_fine_back, *middle.winfo_children(), self.b_fine_fwd),
             "Moves the film by a part of a frame.", self.v_fine_note)
        self.v_aim = tk.BooleanVar(value=False)
        self.v_reverse = Fixed(self.NOT_OFFERED["reverse"])
        row = ttk.Frame(box)
        row.pack(fill="x", pady=(8, 2))
        self.b_align = ArmedButton(row, "Align an edge", self.on_align)
        self.b_align.pack(side="left")
        self.v_position = tk.StringVar(value=gui.position_label(None))
        ttk.Label(row, textvariable=self.v_position).pack(side="right",
                                                          padx=(0, 4))
        hint(self.b_align, "Press it, then click an edge of the picture on "
             "the prescan: the film moves so that edge sits at the edge of "
             "the scan. It asks first.")
        self.v_aim.trace_add("write", lambda *_a: self._armed())

    def _armed(self) -> None:
        self.b_align.arm(self.v_aim.get())
        self._schedule_redraw()

    def on_align(self) -> None:
        """Arm the next click on the prescan, or think better of it."""
        if self.v_aim.get():
            self.v_aim.set(False)
            return
        if self._moving_refused():
            return
        shown = self.current
        if (shown is None or shown.kind != "prescan"
                or shown.seq != self._aim_from):
            # Said as it is pressed, where the main window says it of the
            # click: an armed button has to have something to be used on.
            gui.messagebox.showinfo(
                "Align an edge",
                "This needs a prescan of the film where it is now.\n\nPress "
                "\"Prescan\" under \"Scan frame\", then this button, then "
                "click the edge on the picture.", parent=self.root)
            return
        self.v_aim.set(True)

    def on_press(self, event: tk.Event) -> None:
        # One press of the button is one click on the picture: beside it, and
        # the button stays as it is.
        used = self.v_aim.get() and self._to_source(event) is not None
        super().on_press(event)
        if used:
            self.v_aim.set(False)

    def _restore(self) -> None:
        super()._restore()
        self.v_aim.set(False)

    def _controls_kept(self) -> dict:
        """As the main window keeps them -- but what is no choice here stays
        what that window last had."""
        held = dict(self.remembered.get("controls") or {})
        return {**{key: value for key, value
                   in super()._controls_kept().items()
                   if key not in self.NOT_OFFERED},
                **{key: held[key] for key in self.NOT_OFFERED if key in held}}

    def _scan_when_rolled(self) -> None:
        """There is no "dry run" to untick."""

    def _settings_calibration(self, box) -> None:
        self.v_shading = tk.StringVar(value="measure")
        for value, text in (("measure", "measure the shading now"),
                            ("reuse", "reuse the cached reference")):
            ttk.Radiobutton(box, text=text, value=value,
                            variable=self.v_shading).pack(anchor="w")
        self.b_calibrate = ttk.Button(box, text="Calibrate",
                                      command=self.on_calibrate_pressed)
        self.b_calibrate.pack(fill="x", pady=(6, 0))
        self.b_scan_path = ttk.Button(box, text="Measure scan path ...",
                                      command=self.on_measure_scan_path_pressed)
        self.b_scan_path.pack(fill="x", pady=(10, 2))
        self.v_scan_path = tk.StringVar()
        hint(self.b_scan_path, self.v_scan_path)
        self._sync_scan_path()

    # -- the right: the strip, and what is happening ------------------------

    def _build_work(self, work: ttk.Frame) -> None:
        head = self.strip_head = ttk.Frame(work)
        head.pack(fill="x", padx=(10, 10), pady=(0, _px(6)))
        self.v_strip_title = tk.StringVar(value="")
        ttk.Label(head, textvariable=self.v_strip_title,
                  font=_font(15, bold=True)).pack(side="left")
        # The frame-edge reader, which works on its own thread whatever the
        # scanner is doing: how many of the strip's frames it has read.
        self.v_edges = tk.StringVar(value="frame edges")
        reads = self._edge_box = ttk.Frame(head)
        self.edge_light = tk.Canvas(reads, width=_px(14), height=_px(14),
                                    highlightthickness=0)
        self.edge_light.pack(side="left")
        self._edge_bulb = self.edge_light.create_oval(
            2, 2, 12, 12, outline="", fill=gui.EDGE_LIGHT[frame_edges.IDLE])
        hint(self.edge_light, "Reading where each frame's edges are.",
             self.v_edges)
        # From the bottom first, so the pictures are what gives way.
        self._build_progress(work)
        self.strip_area = ttk.Frame(work)
        self.strip_area.pack(fill="both", expand=True)
        self._build_empty()

    def _build_empty(self) -> None:
        """What stands where the strip will be."""
        self._empty = ttk.Frame(self.strip_area)
        inside = ttk.Frame(self._empty)
        inside.place(relx=0.5, rely=0.42, anchor="center")
        self.v_empty = tk.StringVar()
        said = ttk.Label(inside, textvariable=self.v_empty,
                         font=_font(17, bold=True))
        said.pack(pady=(0, _px(14)))
        hint(said, "Its frames appear here as they are prescanned, and you "
             "choose which ones to scan.")
        row = ttk.Frame(inside)
        row.pack()
        self.b_sheet = ttk.Button(row, text="Show the strip again",
                                  state="disabled",
                                  command=self.on_contact_sheet)
        self.b_sheet.pack(side="left", padx=4)
        ttk.Button(row, text="Rolls ...", command=self.on_reopen_survey).pack(
            side="left", padx=4)
        self._empty.pack(fill="both", expand=True)
        self._say_empty()

    def _say_empty(self) -> None:
        self.v_empty.set("Prescanning ..." if getattr(
            self, "_surveying", False) else "No strip here yet")

    def _build_progress(self, parent) -> None:
        bottom = self._progress_box = ttk.Frame(parent, padding=(10, 6, 10, 2))
        bottom.pack(side="bottom", fill="x")
        ttk.Separator(parent).pack(side="bottom", fill="x")
        wraps = self._bottom_wraps = windowing.Wrapped(bottom)
        self.v_blanks = tk.StringVar()
        self._blanks = ttk.Label(bottom, textvariable=self.v_blanks,
                                 foreground=gui.WARN_INK, wraplength=600,
                                 justify="left")
        wraps.add(self._blanks, pad=24)
        self.v_blanks.trace_add("write", lambda *_a: self._stand(
            self._blanks, bool(self.v_blanks.get())))

        # What is running, how long it still takes, and how to stop it.
        self.v_roll_eta, self.v_pass_eta = tk.StringVar(), tk.StringVar()
        self.v_left, self.v_progress = tk.StringVar(), tk.StringVar()
        row = self._progress_row = ttk.Frame(bottom)
        self.b_abort = ttk.Button(row, text="Force abort",
                                  command=self.on_abort, state="disabled")
        self.b_stop = ttk.Button(row, text="Stop", command=self.on_stop,
                                 state="disabled")
        running = ttk.Label(row, textvariable=self.v_progress)
        running.pack(side="left")
        self._left = ttk.Label(row, textvariable=self.v_left)
        self._left.pack(side="right", padx=(8, 0))
        self.progress = ttk.Progressbar(row, mode="determinate", maximum=1000,
                                        length=_px(80))
        hint((running, self._left, self.progress), self.v_roll_eta,
             lambda: self.v_pass_eta.get() and
             f"this pass: {self.v_pass_eta.get()}")
        for var in (self.v_roll_eta, self.v_pass_eta):
            var.trace_add("write", lambda *_a: self.v_left.set(time_left(
                self.v_roll_eta.get(), self.v_pass_eta.get())))
        self.v_progress.trace_add("write", lambda *_a: self._progress_said())

        # Much of what the window answers a press with is said in the log and
        # nowhere else: that line stands here for a moment (`_pane`).
        self.v_last_said = tk.StringVar()
        self.l_last_said = ttk.Label(bottom, textvariable=self.v_last_said,
                                     wraplength=600, justify="left")
        wraps.add(self.l_last_said, pad=24)

        row = self._do_row = ttk.Frame(bottom)
        row.pack(fill="x", pady=(6, 4))
        self.v_summary = tk.StringVar()
        self.b_frames = ttk.Button(row, text="Scan frames", default="active",
                                   state="disabled",
                                   command=self.on_scan_frames)
        self.b_frames.pack(side="right", ipadx=_px(8), ipady=_px(2))
        hint(self.b_frames, self.v_summary, self._frames_hint)
        self.b_walk = ttk.Button(row, text="Prescan strip",
                                 command=self.on_walk)
        self.b_walk.pack(side="right", padx=(0, 8), ipadx=_px(4),
                         ipady=_px(2))
        hint(self.b_walk, self.WALK_SAID, self.v_strip_note)
        self.b_log = ttk.Button(row, text="Log ▸", style="Toolbutton",
                                command=self.on_log)
        self.b_log.pack(side="left")
        hint(self.b_log, lambda: "" if self._log_shown
             else self.v_last_said.get())

        self._log_box = ttk.Frame(bottom)
        self.log = tk.Text(self._log_box, height=9, wrap="none",
                           background="#111", foreground="#bbb",
                           insertbackground="#bbb", highlightthickness=0,
                           borderwidth=0)
        self.log.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(self._log_box, command=self.log.yview)
        scroll.pack(side="right", fill="y")
        self.log.configure(yscrollcommand=scroll.set, state="disabled")
        self._scrolls(self.log,
                      lambda n, _side: self.log.yview_scroll(n, "units"),
                      precise=lambda dx, dy: gui._scroll_pixels(
                          self.log, 0, dy))
        self._log_shown = False
        if self.remembered["window"].get("strip_log"):
            self._show_log(True)

    def _frames_hint(self) -> str:
        """What the button that scans the frames says when asked."""
        sheet = self._open_strip()
        if sheet is None:
            return ""
        return "\n\n".join(filter(None, (
            sheet.v_count.get(),
            "There is no film in the transport: this strip was stored "
            "earlier." if self.look_only else "")))

    def _show_running(self, busy: bool) -> None:
        """Stop, Force abort and the bar, while there is something to stop."""
        parts = (self.b_abort, self.b_stop, self.progress)
        for part in parts:
            part.pack_forget()
        self._progress_said()
        if busy:
            self.b_abort.pack(side="right", padx=(4, 0), before=self._left)
            self.b_stop.pack(side="right", padx=(8, 0), before=self._left)
            self.progress.pack(side="left", fill="x", expand=True,
                               padx=(10, 0))

    def _progress_said(self) -> None:
        """The progress line, while there is a job or its last word."""
        self._stand(self._progress_row,
                    bool(self.busy or self.v_progress.get()), fill="x")

    def _stand(self, part: tk.Misc, shown: bool, **how) -> None:
        """A line over the buttons, there while it has something to say, and
        always in the one order."""
        if not shown:
            part.pack_forget()
            return
        if part.winfo_manager():
            return
        lines = (self._blanks, self._progress_row, self.l_last_said,
                 self._do_row)
        part.pack(anchor="w", pady=(0, 2), before=next(
            line for line in lines[lines.index(part) + 1:]
            if line.winfo_manager()), **how)

    def on_log(self) -> None:
        self._show_log(not self._log_shown)
        self._remember()

    def _show_log(self, shown: bool) -> None:
        self._log_shown = shown
        self.b_log.configure(text="Log ▾" if shown else "Log ▸")
        if shown:
            self._stand(self.l_last_said, False)
            self._log_box.pack(fill="x", pady=(4, 0))
            self.log.see("end")
        else:
            self._log_box.pack_forget()

    def _pane(self, message: str) -> None:
        super()._pane(message)
        last = getattr(self, "v_last_said", None)
        if last is None:
            return
        line = str(message).strip().splitlines()[-1:] or [""]
        last.set(line[0] if len(line[0]) <= 110 else line[0][:107] + "...")
        if (not self._log_shown and time.monotonic() - self._pressed_at
                < self.ANSWERS_WITHIN):
            self._answers += 1
            self._stand(self.l_last_said, True)
            self._later(self.ANSWER_MS,
                        lambda n=self._answers: self._answered(n))

    def _answered(self, number: int) -> None:
        """The answer has stood long enough, unless another has come since."""
        if number == self._answers:
            self._stand(self.l_last_said, False)

    def _pressed(self) -> None:
        """Something was pressed: what the log says next answers it."""
        self._pressed_at = time.monotonic()
        Hint.clear()

    # -- the least each part may be ----------------------------------------

    def _left_least(self) -> int:
        return max(_px(self.SIDE_LEAST), self._preview_bar.winfo_reqwidth())

    def _right_least(self) -> int:
        return _px(560)

    def _settings_least(self) -> int:
        return _px(150)

    def _preview_least(self) -> int:
        return (super()._preview_least()
                + self.histogram.frame.winfo_reqheight()
                + (self.strip.winfo_reqheight() if self.strip.winfo_manager()
                   else 0))

    def _refit_minimum(self) -> None:
        """As the main window's; the frame's own controls decide the height."""
        try:
            if not self.root.winfo_viewable():
                return
            outer, side = self._limits
            sheet = self._open_strip()
            beside = (sheet.inspector.winfo_reqheight() + _px(110)
                      if sheet is not None and sheet.inspector is not None
                      else 0)
            width = max(_px(980), self._head.winfo_reqwidth(),
                        outer.smallest())
            height = self._head.winfo_reqheight() + _px(2) + max(
                side.smallest(),
                beside + self._progress_box.winfo_reqheight())
            screen = windowing.screen_of(self.root)
            least = (min(width, screen.w),
                     min(max(_px(600), height),
                         int(screen.h * windowing.USABLE)))
            if least != self._least:
                self._least = least
                self.root.minsize(*least)
        except tk.TclError:
            pass

    def _window_state(self) -> dict:
        return {**super()._window_state(),
                "strip_open": [t for t, fold in self.folds.items()
                               if fold.shown],
                "strip_log": self._log_shown}

    def _restore_sashes(self) -> None:
        # The first time: the strip has the larger half, and the picture
        # what its shape asks of the other.
        for name, pane, share in (("strip_outer", self._outer, 0.34),
                                  ("strip_split", self._side, 0.58)):
            if self.remembered["window"].get(name):
                continue
            try:
                size = (pane.winfo_width() if pane is self._outer
                        else pane.winfo_height())
                pane.sashpos(0, int(size * share))
            except tk.TclError:
                pass
        super()._restore_sashes()

    # -- the two menus -----------------------------------------------------

    def _fill_roll_menu(self) -> None:
        menu = self.m_which
        menu.delete(0, "end")
        menu.add_command(label="Rolls ...", command=self.on_reopen_survey)
        menu.add_command(label="New roll", command=self.on_new_roll)
        if self._continue_roll:
            menu.add_command(label=f"Continue {self._continue_roll}",
                             command=self.on_continue_roll)
        here = self._sheet_roll
        roll = gui.roll_of(here) if here is not None else None
        strips = library.indexed_strips(roll) if roll is not None else None
        if strips and len(strips) > 1:
            menu.add_separator()
            for listed in strips:
                number, name = listed.get("strip"), listed.get("folder")
                if not name:
                    continue
                folder = Path(roll) / str(name)
                menu.add_command(
                    label=(f"{'✓' if folder.name == Path(here).name else '  '}"
                           f" {roll.name}, strip {number}"),
                    state="normal" if folder.is_dir() else "disabled",
                    command=lambda f=folder: self.open_roll(f))
        menu.add_separator()
        if self._open_strip() is not None:
            menu.add_command(label="Close this strip",
                             command=self._close_sheet)
        else:
            menu.add_command(label="Show the strip again",
                             accelerator=self.accelerator("contact_sheet"),
                             state="normal" if self.survey else "disabled",
                             command=self.on_contact_sheet)

    def _fill_scanner_menu(self) -> None:
        """What is needed now and then, each as its button in the settings
        stands: greyed while the scanner works."""
        menu = self.m_scanner
        menu.delete(0, "end")
        for button, label in (
                (self.b_calibrate, None), (self.b_scan_path, None), (None, None),
                (self.b_prescan, "Prescan this frame"),
                (self.b_scan, "Scan this frame"),
                (self.b_prev, "Previous slide"),
                (self.b_next, "Next slide"),
                (None, None)):
            if button is None:
                menu.add_separator()
                continue
            menu.add_command(label=label or str(button.cget("text")),
                             state=str(button.cget("state")) or "normal",
                             command=button.invoke)
        for label, run in (("Moving the film ...", self.on_transport_help),
                           ("About the scanner", self.on_about),
                           ("Shortcuts ...", self.on_shortcuts),
                           ("Restore settings ...", self.on_restore_settings)):
            menu.add_command(label=label, command=run)

    def add_file_items(self, menu: tk.Menu, target: Result) -> None:
        """The large picture's items a frame's menu has not got already."""
        menu.add_separator()
        menu.add_command(label="Save as ...",
                         accelerator=self.accelerator("save_as"),
                         command=lambda: self.on_save_as(target))
        shown = len(self._visible())
        menu.add_command(
            label=f"Save all {shown} passes ..." if shown > 1
            else "Save all ...", state="normal" if shown > 1 else "disabled",
            command=self.on_save_all)
        menu.add_command(label="Delete",
                         command=lambda: self.on_delete(target))

    # -- the two buttons ---------------------------------------------------

    def on_walk(self) -> None:
        """Prescan the strip: the main window's Scan roll with "dry run",
        which is all this window's roll ever is."""
        self.on_roll(dry=True)

    def on_scan_frames(self) -> None:
        sheet = self._open_strip()
        if sheet is not None:
            sheet._scan()

    def _run_buttons(self) -> tuple:
        # Asked for while the window is still being built, too.
        return (*super()._run_buttons(), self.b_walk)

    def _set_busy(self, busy: bool) -> None:
        super()._set_busy(busy)
        self._show_running(busy)
        if self.session.dead:
            self.b_frames.configure(state="disabled")
            return
        self.sync_frames_button()
        self._say_empty()

    def sync_frames_button(self, sheet: StripSheet | None = None) -> None:
        """How many frames, how long, and whether it can be pressed now."""
        sheet = sheet or self._open_strip()
        picked = sheet.chosen() if sheet is not None else ()
        seconds = None
        if sheet is not None and picked:
            options = sheet.scan_options()
            if sheet.common_on:
                options["meter"] = gui.METER_FIXED
            cost, refused = self._sheet_cost(options)
            if not refused:
                _first, span = gui.chosen_span(picked)
                seconds = cost(len(picked), span).typical
        self.b_frames.configure(
            text=scan_button_text(len(picked), seconds),
            state="normal" if picked and not self.busy else "disabled")

    def _settings_moved(self) -> None:
        """A setting the strip's cost and the summary depend on: said again
        once, however many moved."""
        if self._settings_job is None:
            self._settings_job = self._later(60, self._say_settings)

    def _say_settings(self) -> None:
        self._settings_job = None
        self._name_roll()
        self.v_summary.set(settings_said(
            self.v_film.get(), self.v_dpi.get(), bool(self.v_ir.get()),
            self.v_outfmt.get(), self.v_outdir.get().strip()))
        sheet = self._open_strip()
        if sheet is not None:
            sheet._changed()

    def meter_free(self) -> None:
        self.c_meter.configure(state="readonly")
        self.l_meter.configure(text="")

    def _sync_calibration(self) -> None:
        super()._sync_calibration()
        if not self.calibrated:
            self._calibrated_at = None
            self.v_calibrated.set("not calibrated yet")
        elif self._calibration_pending:
            self.v_calibrated.set("calibrating ...")
        else:
            if self._calibrated_at is None:
                self._calibrated_at = time.time()
            self.v_calibrated.set("calibrated " + time.strftime(
                "%H:%M", time.localtime(self._calibrated_at)))

    # -- the strip coming and going ----------------------------------------

    def _open_strip(self) -> StripSheet | None:
        sheet = getattr(self, "sheet", None)
        return sheet if sheet is not None and sheet.alive() else None

    def strip_titled(self, text: str) -> None:
        # Its frames alone: which roll and strip stands at the window's top.
        span = text.rpartition(" (")[2].rstrip(")") if ")" in text else ""
        self.v_strip_title.set(span.capitalize() or "This strip")
        self._name_roll()

    def _name_roll(self) -> None:
        folder = getattr(self, "_sheet_roll", None)
        place = (gui.place_of(folder, strict=False) if folder is not None
                 else None)
        self.b_which.configure(text=(
            f"{place.label}, strip {place.strip}" if place is not None
            else Path(folder).name if folder is not None
            else self.fields["roll"].get().strip() or "No strip open"))

    def _offer_strip_now(self) -> None:
        super()._offer_strip_now()
        if self._alive:
            self._name_roll()

    def make_room(self) -> None:
        """A strip is about to stand here."""
        self._empty.pack_forget()
        self._edge_box.pack(side="left", padx=(_px(10), 0))

    def strip_gone(self, _pane: StripPane) -> None:
        """The strip was closed. Not while the window itself is going."""
        try:
            self._scans_wanted += 1
            self.v_strip_title.set("")
            self._edge_box.pack_forget()
            self._say_empty()
            self._empty.pack(fill="both", expand=True)
            self.b_frames.configure(text=scan_button_text(0, None),
                                    state="disabled")
            self._later(0, self._redraw_strip)
        except tk.TclError:
            pass

    def _new_sheet(self, frames, **cells) -> StripSheet:
        # One place, one strip: `_open_sheet` is never called with one open,
        # and two would stand under each other.
        self._close_sheet()
        options = cells.pop("options", None) or {}
        if self._opening:
            self._take_options(options)
        return StripSheet(self, frames, **cells)

    def _take_options(self, options: dict) -> None:
        """The scan settings a strip was left with, back in the controls as it
        is opened: there is one set of them here, and it is the strip's."""
        moved = []
        for key, value in options.items():
            variable = getattr(self, f"v_{key}", None)
            if (variable is None or key in self.NOT_OFFERED
                    or gui.as_text(variable.get()) == gui.as_text(value)):
                continue
            try:
                variable.set(value)
            except tk.TclError:
                continue
            moved.append(key)
        if moved:
            self._sync_exposure()
            self._sync_film()
            self._show_estimate()
            self._say("settings as this strip was left: "
                      + ", ".join(sorted(moved)))

    def open_roll(self, folder, quiet: bool = False) -> bool:
        self._opening = True
        try:
            opened = super().open_roll(folder, quiet=quiet)
        finally:
            self._opening = False
        sheet = self._open_strip()
        if opened and sheet is not None:
            sheet.show_large()
            self._opened_on = self.current
        return opened

    def _open_sheet(self, offsets: dict, sources, **cells) -> None:
        super()._open_sheet(offsets, sources, **cells)
        self._acting = "strip"
        self._put_scans(self.sheet)
        self.sync_frames_button()
        self._redraw_strip()
        self._name_roll()
        self._later(0, self._refit_minimum)

    def _into_survey(self, result) -> None:
        super()._into_survey(result)
        # Once it is arranged, which comes after this.
        self._later(0, lambda: self._strip_grew(result))

    def _strip_grew(self, result) -> None:
        """A frame of the walk running arrived: shown at once, not at the
        walk's end, which opens the strip again as a whole."""
        if not self._surveying or not any(r is result for r in self.survey):
            return
        sheet = self._open_strip()
        if sheet is not None:
            sheet.add_frame(result)
        else:
            self.on_contact_sheet()
        self._redraw_strip()

    # -- scans in place of prescans ----------------------------------------

    def _frame_key(self, number: int) -> tuple[str, int]:
        # The strip shown, not the folder its next roll goes to
        # (`_roll_folder`): for one shown from outside this window's rolls
        # they are two.
        return gui._folder_key(self._sheet_roll or ""), int(number)

    def _frame_scanned(self, sheet, number: int, result) -> None:
        self._scan_of[self._frame_key(number)] = result
        sheet.take_scan(number, result)
        self._redraw_strip()

    def _put_scans(self, sheet: StripSheet) -> None:
        """Show the scan of every frame that has one: this session's at once,
        an earlier one's as they are read, on a thread of their own."""
        self._scans_wanted += 1
        token, missing = self._scans_wanted, []
        for number in sorted(sheet.done):
            held = self._scan_of.get(self._frame_key(number))
            if held is not None and any(r is held for r in self.results):
                sheet.take_scan(number, held)
            else:
                missing.append(number)
        if not missing or self._sheet_roll is None:
            return
        try:
            folder = Path(self._sheet_roll)
            jobs = scanned_files(read_manifest(folder / "roll.json"), folder,
                                 self.session.root, missing)
        except (OSError, ValueError) as exc:
            self._say(f"the scans of this strip could not be found: {exc}")
            return

        def work() -> None:
            with hostload.stamp("strip scans"):
                for job in jobs:
                    if (self._scans_wanted != token or self.closing
                            or not self._alive):
                        return
                    try:
                        image, meta = read_scan(job)
                    except Exception as exc:              # noqa: BLE001
                        self._scan_reads.put((token, job, None, {}, str(exc)))
                        continue
                    self._scan_reads.put((token, job, image, meta, None))

        reader = threading.Thread(target=work, daemon=True, name="strip-scans")
        self._reading = [t for t in self._reading if t.is_alive()] + [reader]
        reader.start()

    def _drain(self) -> None:
        super()._drain()
        while self._alive:
            try:
                token, job, image, meta, why = self._scan_reads.get_nowait()
            except queue.Empty:
                return
            self._safely("a scan read back", self._scan_read, token, job,
                         image, meta, why)

    def _scan_read(self, token: int, job: dict, image, meta: dict,
                   why: str | None) -> None:
        number, record = job["number"], job["record"]
        if why is not None:
            self._say(f"the scan of frame {number} could not be read, so its "
                      f"prescan is shown: {why}")
            return
        sheet = self._open_strip()
        frame = sheet._find(number) if sheet is not None else None
        if token != self._scans_wanted or sheet is None or frame is None:
            return
        strip = sheet.numbers
        shown = sheet.shown_number(number) or number
        named = (frame_said(shown, strip.strip, number) if strip is not None
                 else f"frame {number}")
        dpi = meta.get("resolution_dpi")
        result = Result(
            seq=next(gui._REOPENED_SEQ), kind="frame",
            label=named + (f" · {dpi} dpi" if dpi else " · scan")
            + " (reopened)",
            image=image, meta=meta, entry=job["entry"],
            registration=record.get("registration") or {},
            position=record.get("transport_position"), number=number,
            roll_number=record.get("roll_number") or 0)
        result.hidden, result.supersedes, result.walked = False, None, False
        result.rotation, result.flipped = preview.compose(
            reversal_of(result), (frame.rotation, frame.flipped))
        result.levels = preview.levels(image)
        self.results.append(result)
        self._scan_of[self._frame_key(number)] = result
        sheet.take_scan(number, result)
        if self._opened_on is frame and self.current is frame:
            self._show_seq(result.seq)
        self._redraw_strip()

    def _drop(self, result) -> None:
        super()._drop(result)
        for key in [k for k, held in self._scan_of.items() if held is result]:
            del self._scan_of[key]
        sheet = self._open_strip()
        if sheet is not None:
            sheet.drop_scan(result)

    def turned_scan(self, scan: Result) -> None:
        """The strip turned a frame, and its scan with it."""
        if self.current is scan:
            self._reshow(scan)

    def _turned_on_sheet(self, *results) -> None:
        sheet = self._open_strip()
        left = [r for r in results if r is not None
                and not (sheet is not None and sheet.scan_turned(r))]
        super()._turned_on_sheet(*left)

    # -- the filmstrip, for the rest ---------------------------------------

    def _in_filmstrip(self) -> list:
        sheet = self._open_strip()
        if sheet is None:
            return self._visible()
        there = {id(r) for r in (*sheet.frames, *sheet.scans.values(),
                                 *self.survey)}
        return [r for r in self._visible() if id(r) not in there]

    def _redraw_strip(self) -> None:
        super()._redraw_strip()
        # Not for the one picture there is: it stands over it already.
        shown = len(self._thumbs) > (0 if self._open_strip() is not None
                                     else 1)
        if shown and not self.strip.winfo_manager():
            self.strip.pack(side="bottom", fill="x", before=self._preview_bar)
        elif not shown and self.strip.winfo_manager():
            self.strip.pack_forget()

    def _redraw_all(self) -> None:
        super()._redraw_all()
        # The strip is on screen with the picture, so it is inverted with it.
        sheet = self._open_strip()
        if sheet is not None:
            for result in sheet.frames:
                sheet._draw_cell(result)

    # -- where a frame sits, on the large picture --------------------------

    def show_position(self, result) -> None:
        """The prescan whose position is being set, large, where it is not
        there already."""
        self._opened_on = None
        if self.current is not result:
            self._show_seq(result.seq)
        else:
            self._schedule_redraw()

    def position_moved(self, result) -> None:
        if result is not None and self.current is result:
            self._schedule_redraw()

    #: The least room beside a prescan of the strip, on each side, as a
    #: fraction of the picture's width: a frame that is moved is cut beyond
    #: what its prescan shows, and that line has to be seen too.
    BESIDE_LEAST = 0.05

    def _placed(self):
        """The strip's prescan the large picture shows, or None."""
        sheet, result = self._open_strip(), self.current
        if (sheet is None or result is None
                or not any(r is result for r in sheet.frames)):
            return None
        return result

    def _geometry(self, src, w: int, h: int):
        """As the main window's; fitted, a prescan of the strip leaves room
        at both ends of the film's axis."""
        result = self._placed()
        if result is None or self._zoom > 0:
            return super()._geometry(src, w, h)
        moved = abs(self.sheet.offsets.get(result.number, 0.0)) / APERTURE_UNITS
        room = max(self.BESIDE_LEAST, min(0.3, moved + 0.015))
        along = gui.axis_mark(0.0, result.rotation, result.flipped)[0] == "x"
        inner_w = int(w / (1 + 2 * room)) if along else w
        inner_h = h if along else int(h / (1 + 2 * room))
        scale, x0, y0, out_w, out_h, left, top = super()._geometry(
            src, max(1, inner_w), max(1, inner_h))
        return (scale, x0, y0, out_w, out_h, left + (w - inner_w) / 2,
                top + (h - inner_h) / 2)

    def _redraw(self, quick: bool = False) -> None:
        super()._redraw(quick)
        self._draw_position()
        if self.v_aim.get():
            self.canvas.configure(cursor="crosshair")

    def _draw_position(self) -> None:
        """Over a prescan of the strip: where the scan cuts, dashed in amber,
        and the picture's edges as the detector reads them, in red -- what the
        frame position window draws. There the picture moves between fixed
        lines; here it can be zoomed, so the cut moves on the picture."""
        sheet, result = self._open_strip(), self._placed()
        if result is None or self._shown is None:
            return
        source = self._source()
        if source is None:
            return
        tall, wide = source.shape[:2]
        _dw, _dh, scale, x0, y0, left, top = self._shown
        columns = (result.image.shape[1])

        def line(at_top: float, at_bottom: float, ink: str, **how) -> None:
            ends = []
            for x, y in ((at_top, 0.0), (at_bottom, 1.0)):
                fx, fy = turned_point(x, y, result.rotation, result.flipped)
                ends += [left + (fx * wide - x0) * scale,
                         top + (fy * tall - y0) * scale]
            self.canvas.create_line(*ends, fill=ink, tags="note", **how)

        offset = sheet.offsets.get(result.number, 0.0) / APERTURE_UNITS
        for cut in scan_window(columns):
            at = cut / columns - offset
            line(at, at, gui._FrameAdjuster.GUIDE, dash=(4, 3), width=2)
        read = sheet.edges.get(result.number)
        if not read or not read.get("width"):
            return
        across = float(read["width"])
        edges = read.get("edges") or {}
        for side in ("left", "right"):
            edge = edges.get(side) or {}
            if edge.get("state") != "edge" or edge.get("x") is None:
                continue
            x = float(edge["x"])
            ends = [float(edge[k]) if edge.get(k) is not None else x
                    for k in ("x_top", "x_bottom")]
            line(ends[0] / across, ends[1] / across, sheet.EDGE_LINE,
                 dash=gui._FrameAdjuster.EDGE_DASH,
                 width=gui._FrameAdjuster.EDGE_WIDTH)
        ends = gui.frame_ends(read)
        if ends is not None and ends[2]:
            seen = (edges.get("left") or {}).get("state") == "edge"
            far = (ends[1] if seen else ends[0]) / across
            if math.isfinite(far):
                line(far, far, gui._FrameAdjuster.FAR_EDGE,
                     dash=gui._FrameAdjuster.FAR_DASH,
                     width=gui._FrameAdjuster.FAR_WIDTH)

    # -- the keys ----------------------------------------------------------

    def act_on_strip(self) -> None:
        self._acting = "strip"
        sheet = self._open_strip()
        if sheet is not None:
            sheet.canvas.focus_set()

    def _clicked_somewhere(self, event) -> None:
        """The half that was clicked is the one the keys act on."""
        self._pressed()
        where = str(event.widget)
        sheet = self._open_strip()
        if where.startswith(str(self._picture_box)):
            self._acting = "picture"
            if event.widget in (self.canvas, self.strip):
                self.canvas.focus_set()
        elif sheet is not None and where.startswith(str(sheet.top)):
            self._acting = "strip"

    def on_canvas_menu(self, event: tk.Event) -> str:
        self._acting = "picture"
        return super().on_canvas_menu(event)

    def _bind_shortcuts(self) -> None:
        """Every key once, on the window: what it does is looked up as it is
        pressed, in the keys of the half that was clicked last."""
        for sequence in self._bound:
            try:
                self.root.unbind(sequence)
            except tk.TclError:
                pass
        self._bound = []
        self._on_picture = shortcuts.in_scope(self.keys, "window")
        self._on_strip = strip_keys(self.keys)
        every = {**self._on_picture, **self._on_strip}
        for sequence, action in every.items():
            bound = self._bind_key(
                self.root, sequence, action,
                lambda s=sequence: self._key_pressed(s), taken=every)
            if bound:
                self._bound.append(bound)

    def _key_pressed(self, sequence: str) -> None:
        if self._widget_takes(sequence):
            return
        self._pressed()
        sheet = self._open_strip()
        if (sheet is not None and self._acting == "strip"
                and sequence in self._on_strip):
            run = sheet._actions().get(self._on_strip[sequence])
        else:
            run = self._actions().get(self._on_picture.get(sequence, ""))
        if run is not None:
            run()

    def _widget_takes(self, sequence: str) -> bool:
        """Whether the control with the keyboard has done something with this
        key already: Space on a button presses it, an arrow moves a slider."""
        try:
            widget = self.root.focus_get()
        except (tk.TclError, KeyError):
            return False
        if sequence in ("<space>", "<Return>"):
            return isinstance(widget, (ttk.Button, ttk.Checkbutton,
                                       ttk.Radiobutton, ttk.Menubutton))
        return (sequence in ("<Left>", "<Right>", "<Up>", "<Down>")
                and isinstance(widget, (ttk.Scale, ttk.Radiobutton)))


if __name__ == "__main__":
    raise SystemExit(gui.main(layout=StripWindow))
