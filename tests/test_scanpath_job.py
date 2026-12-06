"""The scan-path measurement as a job: what the window's button hands over.

One RGB pass through an empty transport, filed like any other with its raw
bytes, and a correction kept beside the reference only where the pass was a
clear one. Refused in words, through the failed-job path, where it was not.
"""

from rps7200 import library, scanpath
from rps7200.session import MeasureScanPath, Scan, ScanSession
from test_scanpath import device, span
from test_session import FakeScanner, kinds, run


class EmptyTransport(FakeScanner):
    """A scanner whose pass is what `test_scanpath.device` builds: a reference
    with a dip in it, over a pass that has none. ``level`` is the light it
    sees: 1.0 an empty transport, a quarter film."""

    def __init__(self, level=1.0, blocked=None, **kw):
        super().__init__(**kw)
        self.raw, self.ccd_mask, self.shading, _ = device(level=level)
        self.last_pixels_raw = None
        self.blocked = blocked
        self.kept = None

    def scan_path_blocker(self):
        return self.blocked

    def scan(self, resolution=900, infrared=True, **kw):
        self.calls.append(("scan", resolution, infrared, kw))
        self.last_pixels_raw = self.raw
        h, w, c = self.raw.shape
        meta = {"resolution_dpi": resolution, "channels": 3, "width": w,
                "height": h, "depth": 16, "channel_order": list("RGB")}
        self.last_scan_meta = meta
        return self.raw, meta

    def capture_record(self):
        # A raw layout that describes this pass, or the session files none.
        return {"reference": None, "ccd_mask": None, "raw": None,
                "raw_layout": None}

    def set_scan_path(self, correction, reference):
        self.kept = (correction, reference)
        self.shading = scanpath.attach(self.shading.without_path(), correction)


def test_a_clear_pass_is_measured_and_kept_beside_the_reference(tmp_path):
    scanner = EmptyTransport()
    reference = tmp_path / "calibration" / "shading.npz"
    s, _, events = run(MeasureScanPath(reference=str(reference)), tmp_path,
                       scanner=scanner)
    assert not kinds(events, "failed"), [e.text for e in kinds(events, "failed")]
    sent = [c for c in scanner.calls if c[0] == "scan"]
    assert len(sent) == 1
    _, resolution, infrared, kw = sent[0]
    # RGB, at the device's own exposure, with no metering: what a calibration's
    # own light is read at, and the one pass nothing else is asked of.
    assert (resolution, infrared) == (900, False)
    assert kw["auto_exposure"] is False and kw["exposure_scale"] == 1.0
    assert kw["shading"] is True
    correction, kept_at = scanner.kept
    assert kept_at == reference
    assert correction.resolution_dpi == 900
    assert 1.018 < correction.factor[1][250] < 1.027
    said = [e.text for e in kinds(events, "log") if "scan-path" in (e.text or "")]
    assert said and "kept beside" in said[-1]
    # And the picture it flattens is the one it was made from.
    from rps7200.shading import apply_shading
    flat, _ = apply_shading(scanner.raw, scanner.shading, scanner.ccd_mask)
    assert max(span(flat)) < 0.5


def delivered(job, tmp_path, out):
    """Run ``job`` into a session whose output folder is ``out``; the folder's
    files, and the library's entries."""
    # A job makes its library's last folder and never its parents.
    tmp_path.mkdir(exist_ok=True)
    root = tmp_path / "lib"
    s = ScanSession(root=str(root), rolls=str(tmp_path / "rolls"),
                    out_dir=str(out), open_scanner=EmptyTransport,
                    verbose=False)
    s.start()
    s.submit(job)
    s.shutdown()
    s.join(timeout=30)
    return [p for p in out.rglob("*") if p.is_file()], library.entries(root)


def test_the_pass_is_filed_with_its_raw_bytes_and_no_copy_is_delivered(tmp_path):
    # The control: an ordinary scan, through the same scanner, does put its
    # copy there -- so an empty folder below says something.
    control = tmp_path / "control"
    control.mkdir()
    files, _ = delivered(Scan(resolution=900, infrared=False),
                         tmp_path / "a", control)
    assert files, "the control delivered nothing"

    out = tmp_path / "out"
    out.mkdir()
    files, entries = delivered(
        MeasureScanPath(reference=str(tmp_path / "shading.npz")),
        tmp_path / "b", out)
    assert len(entries) == 1
    assert {"scan path", "empty transport"} <= set(entries[0]["tags"])
    assert not files, "a copy of an empty transport was delivered"


def test_film_in_the_transport_is_refused_and_nothing_is_kept(tmp_path):
    """Still filed -- the pass was taken, and raw bytes are never thrown away
    -- but the correction is not made from it."""
    scanner = EmptyTransport(level=0.25)
    _, _, events = run(MeasureScanPath(reference=str(tmp_path / "shading.npz")),
                       tmp_path, scanner=scanner)
    failed = kinds(events, "failed")
    assert failed and "does not look empty" in failed[0].text
    assert scanner.kept is None
    assert not (tmp_path / scanpath.SCAN_PATH_FILE).exists()
    assert len(library.entries(tmp_path)) == 1


def test_nothing_to_measure_against_is_refused_before_the_carriage_moves(tmp_path):
    scanner = EmptyTransport(blocked="there is no calibration to measure "
                                     "against -- calibrate first, with the "
                                     "film in")
    _, _, events = run(MeasureScanPath(reference=str(tmp_path / "shading.npz")),
                       tmp_path, scanner=scanner)
    failed = kinds(events, "failed")
    assert failed and "calibrate first" in failed[0].text
    assert not [c for c in scanner.calls if c[0] == "scan"]


def test_a_scanner_that_cannot_keep_one_is_refused_too(tmp_path):
    scanner = FakeScanner()          # no scan_path_blocker at all
    _, _, events = run(MeasureScanPath(reference=str(tmp_path / "shading.npz")),
                       tmp_path, scanner=scanner)
    failed = kinds(events, "failed")
    assert failed and "cannot keep a scan-path correction" in failed[0].text
    assert not [c for c in scanner.calls if c[0] == "scan"]


def test_a_missing_reference_folder_is_refused_before_anything_is_sent(tmp_path):
    """The correction is kept beside the reference: a drive that has gone is
    said, and no folder is made on another one."""
    scanner = EmptyTransport()
    gone = tmp_path / "no" / "such" / "calibration" / "shading.npz"
    _, _, events = run(MeasureScanPath(reference=str(gone)), tmp_path,
                       scanner=scanner)
    failed = kinds(events, "failed")
    assert failed and "not measuring the scan-path correction" in failed[0].text
    assert not [c for c in scanner.calls if c[0] == "scan"]
    assert not gone.parent.exists()


def test_the_demo_refuses_it_in_its_own_answer(tmp_path):
    """No button is greyed for it: the stand-in says there is no empty
    transport, and the job fails as any does."""
    from rps7200.demo import DemoScanner
    said = DemoScanner.scan_path_blocker(object.__new__(DemoScanner))
    assert said and "empty transport" in said and "stored frame of film" in said
