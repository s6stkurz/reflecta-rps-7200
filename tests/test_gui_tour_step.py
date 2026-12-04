"""The tour's step for the contact sheet's one exposure, run against a real
window, a real sheet and the demo stand-in.

`tools/gui_tour.py` is run by hand, or by the demo-gui-tester agent, and the
step it adds is all Tk and a look walk. These run it once here, on the strip
of synthetic negatives the window's own tests walk, so that what it presses,
reads and judges is exercised where a change can be seen to break it -- not
only where a person happens to run the whole tour. The pictures are not the
tour's (the stand-in has no stored film here); the step's logic is.
"""
import json
from pathlib import Path

import pytest

from conftest import load_tool

pytest.importorskip("tkinter")

from test_gui import (  # noqa: E402, F401  (window is a fixture, the rest its helpers)
    WALK_ID,
    _demo_is_calibrated,
    _pump,
    _until_idle,
    _walked_folder,
    gui,
    window,  # noqa: F401
)

from rps7200.demo import DemoScanner  # noqa: E402
from test_demo import _TexturedStrip  # noqa: E402

tour = load_tool("gui_tour")


@pytest.fixture
def sheet_window(window, tmp_path, monkeypatch):  # noqa: F811
    """A walked strip in the window's rolls folder with a walk id, its sheet
    open with the switch off, the window calibrated, and every dialog
    answered and recorded the way the tour answers them."""
    app, root = window
    tour.DIALOGS.clear()
    # A stand-in with film on it: with nothing stored the demo takes a test
    # card a few pixels wide, which is flat wherever it is drawn larger.
    monkeypatch.setattr(DemoScanner, "_stored", _TexturedStrip._stored)

    def answer(kind, value):
        def say(title, text="", **k):
            tour.DIALOGS.append({"kind": kind, "title": str(title),
                                 "message": str(text), "answer": value})
            return value
        return say

    for kind in ("showinfo", "showerror", "showwarning"):
        monkeypatch.setattr(gui.messagebox, kind, answer(kind, "ok"))
    for kind in ("askokcancel", "askyesno"):
        monkeypatch.setattr(gui.messagebox, kind, answer(kind, True))
    rolls = Path(app.session.rolls)
    rolls.mkdir(parents=True, exist_ok=True)
    folder = _walked_folder(rolls, count=4)
    survey = folder / "survey.json"
    walk = json.loads(survey.read_text(encoding="utf-8"))
    walk["walk_id"] = WALK_ID
    survey.write_text(json.dumps(walk), encoding="utf-8")
    app.open_roll(folder)
    app.on_calibrate("measure")
    _until_idle(app, root)
    assert app.calibrated, app.log.get("1.0", "end")
    # The tour presses what is drawn: the fixture's root is withdrawn, which
    # leaves its windows unmapped, so the window and the sheet are shown.
    root.deiconify()
    app.sheet.top.deiconify()
    root.update()
    t = tour.Tour(app, root, tmp_path / "tour", "main")
    assert t.edges_read(), "the frame-edge reader never finished"
    return app, root, app.sheet, folder, t


def test_the_common_exposure_step_passes_on_a_real_sheet(sheet_window):
    app, root, sheet, folder, t = sheet_window
    assert not sheet.common_on
    t._common_exposure()
    failed = [(c["what"], c["detail"][:600]) for c in t.checks
              if c["status"] == "fail"]
    for what, detail in failed:
        print("FAIL", what, "--", detail)
    assert failed == []
    ran = {c["what"] for c in t.checks}
    for what in ("the look walk ends",
                 "the strip's folder holds exactly what it held",
                 "the sheet is left as the next step expects it: switch off, "
                 "rule median, sliders at 0, nothing running"):
        assert what in ran, what
    # left as `_scan_chosen` expects it
    assert not sheet.common_on and not app._look_running and not app.busy
    assert sorted(sheet.looks) == [1, 2, 3, 4]
