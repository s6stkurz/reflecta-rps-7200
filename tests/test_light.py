"""The light of each scan, said in the files delivered from it.

One line in ImageDescription, which NegPy reads to say how many stops apart two
frames want to be. What matters and is held here: the numbers are the pass's
own, taken from what corrected the picture; nothing is ever guessed, and a
missing value costs the line and never a scan; the three writers put exactly
one ImageDescription in a file and change no pixel; and every place that
delivers a picture puts it there, while the library's files do not have it.
"""

import json
import struct
import types

import numpy as np
import pytest

from conftest import load_tool, scanner_at_commands
from rps7200 import dng, export, library, session, tiff
from rps7200.demo import DemoScanner
from rps7200.direct import FILM_POSITIVE, blue_gain_response
from rps7200.library import FilmNotes
from rps7200.light import PREFIX, light_line, light_of_pass
from rps7200.session import Roll
from rps7200.shading import ShadingReference

gui = load_tool("gui")
scan_tool = load_tool("scan")
comparison = load_tool("make_comparison")

DESCRIPTION, EXPOSURE_TIME, F_NUMBER = 270, 33434, 33437


def tags(path) -> list[tuple[int, str]]:
    """The first IFD's tags, read without either TIFF reader: ``(tag, text)``,
    the text for ASCII values only. A second ImageDescription shows here."""
    data = open(path, "rb").read()
    assert data[:2] == b"II"
    offset = struct.unpack_from("<I", data, 4)[0]
    found = []
    for i in range(struct.unpack_from("<H", data, offset)[0]):
        tag, ftype, count, value = struct.unpack_from("<HHII", data,
                                                      offset + 2 + 12 * i)
        text = ""
        if ftype == 2:
            at = value if count > 4 else offset + 2 + 12 * i + 8
            text = data[at:at + count].rstrip(b"\x00").decode("ascii")
        found.append((tag, text))
    return found


def said(path) -> str | None:
    """The file's light line, or None; never two ImageDescriptions."""
    found = [text for tag, text in tags(path) if tag == DESCRIPTION]
    assert len(found) <= 1, found
    return found[0] if found and found[0].startswith(PREFIX) else None


# -- the numbers ----------------------------------------------------------------


def reference(dark=True):
    """Spans of 0.5, 0.6 and 0.7 of full scale, with or without a dark half."""
    spans = {0: 0.5 * 65535, 1: 0.6 * 65535, 2: 0.7 * 65535}
    offset = 100.0 if dark else 0.0
    return ShadingReference(
        ref={c: np.full(8, spans[c] + offset) for c in range(3)},
        mean={c: spans[c] + offset for c in range(3)}, pixels_per_line=8,
        dark={c: np.full(8, offset) for c in range(3)} if dark else {},
        dark_mean={c: offset for c in range(3)} if dark else {})


REPORT = {"headroom_scale": 0.9}


def test_a_colour_pass_says_three_channels_to_four_decimals():
    light = light_of_pass(reference(), [2.0, 4.0, 8.0], REPORT,
                          infrared=False)
    assert light == pytest.approx({"R": 0.9, "G": 2.16, "B": 5.04})
    assert light_line(light) == (
        "rps7200 scan: light R 0.9000 G 2.1600 B 5.0400")


def test_one_exposure_scale_serves_every_channel():
    light = light_of_pass(reference(), 2, REPORT, infrared=False)
    assert light == pytest.approx({"R": 0.9, "G": 1.08, "B": 1.26})


def test_a_single_point_reference_has_no_dark_to_take_off():
    light = light_of_pass(reference(dark=False), 1.0, REPORT, infrared=False)
    assert light == pytest.approx({"R": 0.45, "G": 0.54, "B": 0.63})


def test_a_pass_with_infrared_has_no_blue():
    light = light_of_pass(reference(), [2.0, 4.0, 8.0], REPORT, infrared=True)
    assert light["B"] is None
    assert light_line(light) == "rps7200 scan: light R 0.9000 G 2.1600 B -"


@pytest.mark.parametrize("infrared,channel,line", [
    (False, "R", "0.9000"),
    (False, "G", "2.1600"),
    (False, "B", "5.0400"),
    (False, "avg", "2.7000"),
    (True, "R", "0.9000"),
    (True, "G", "2.1600"),
    (True, "B", None),                 # the blue it needs is not known
    (True, "avg", None),
])
def test_a_one_channel_file_says_that_channels_light(infrared, channel, line):
    light = light_of_pass(reference(), [2.0, 4.0, 8.0], REPORT,
                          infrared=infrared)
    assert light_line(light, channel) == (None if line is None
                                          else PREFIX + line)


def test_blue_carries_its_lowered_gain():
    record = {"base_gain": [39, 33, 21, 25], "blue_gain": 7}
    light = light_of_pass(reference(), 1.0, REPORT, infrared=False,
                          gain=[39, 33, 7, 25], metering=record)
    plain = light_of_pass(reference(), 1.0, REPORT, infrared=False)
    assert light["B"] == pytest.approx(
        plain["B"] * blue_gain_response(7) / blue_gain_response(21))
    assert (light["R"], light["G"]) == (plain["R"], plain["G"])


def test_without_a_metering_record_the_gain_factor_is_left_out():
    with_gain = light_of_pass(reference(), 1.0, REPORT, infrared=False,
                              gain=[39, 33, 7, 25])
    assert with_gain == light_of_pass(reference(), 1.0, REPORT,
                                      infrared=False)


def no_blue_reference():
    ref = reference()
    del ref.ref[2]
    return ref


@pytest.mark.parametrize("what", [
    dict(report=None),                        # not corrected
    dict(report={}),
    dict(report={"columns": 8}),              # no headroom_scale
    dict(report={"headroom_scale": None}),
    dict(exposure_scale=None),
    dict(exposure_scale=[1.0, 1.0]),
    dict(exposure_scale=[1.0, 0.0, 1.0]),
    dict(exposure_scale=float("nan")),
    dict(reference=None),
    dict(reference=no_blue_reference()),      # a channel never corrected
    dict(metering={"base_gain": [39, 33, 21]}, gain=None),
    dict(metering={"base_gain": [39]}, gain=[39, 33, 21]),
    dict(metering={"blue_gain": 7}),          # lowered, from no known base
])
def test_a_missing_value_gives_no_line_and_raises_nothing(what):
    given = {"reference": reference(), "exposure_scale": 1.0,
             "report": REPORT, **what}
    light = light_of_pass(given.pop("reference"), given.pop("exposure_scale"),
                          given.pop("report"), infrared=False, **given)
    assert light is None and light_line(light) is None


# -- the pass's record and the library -----------------------------------------


def taken(monkeypatch, tmp_path, *, infrared=False, **scan):
    """One pass by the driver itself, corrected, and filed raw."""
    scanner, _ = scanner_at_commands(monkeypatch)
    scanner.calibrate_shading()
    _, meta = scanner.scan(resolution=300, infrared=infrared, keep_raw=True,
                           **scan)
    entry = library.save(scanner.last_pixels_raw, meta,
                         root=tmp_path / "library",
                         **scanner.capture_record())
    return scanner, meta, entry


def test_a_pass_and_its_entry_say_the_same_light(monkeypatch, tmp_path):
    scanner, meta, entry = taken(monkeypatch, tmp_path,
                                 exposure_scale=[2.0, 1.5, 1.25])
    ref, headroom = scanner._shading, meta["shading"]["headroom_scale"]
    assert meta["light"] == pytest.approx({
        name: (ref.mean[c] - ref.dark_mean.get(c, 0.0)) / 65535
        * [2.0, 1.5, 1.25][c] * headroom
        for c, name in enumerate("RGB")})
    _, record = library.corrected(entry)
    assert record["light"] == meta["light"]


def test_the_librarys_files_do_not_hold_it(monkeypatch, tmp_path):
    _, meta, entry = taken(monkeypatch, tmp_path)
    assert meta["light"]
    record = json.loads((entry / "scan.json").read_text(encoding="utf-8"))
    assert "light" not in record and "light" not in record["extra"]


def test_an_infrared_pass_has_no_blue_from_driver_or_library(monkeypatch,
                                                             tmp_path):
    _, meta, entry = taken(monkeypatch, tmp_path, infrared=True)
    assert meta["light"]["B"] is None and meta["light"]["R"] > 0
    assert library.corrected(entry)[1]["light"] == meta["light"]


def test_a_picture_not_corrected_says_nothing(monkeypatch, tmp_path):
    _, meta, entry = taken(monkeypatch, tmp_path, shading=False)
    assert meta["light"] is None
    assert library.corrected(entry)[1].get("light") is None


def test_the_colour_pass_of_a_slide_has_a_blue(monkeypatch):
    """A slide's two passes: the RGBI one has no blue, the RGB one taken for
    its colour does, and the merged picture carries the RGB pass's record."""
    scanner, _ = scanner_at_commands(monkeypatch)
    scanner.calibrate_shading()
    _, rgbi = scanner.scan(resolution=300, infrared=True, film=FILM_POSITIVE)
    colour = scanner.colour_pass(rgbi, resolution=300)
    assert rgbi["light"]["B"] is None
    assert colour.meta["light"]["B"] > 0
    paired = session.ScanSession._pair(
        types.SimpleNamespace(_emit=lambda *a, **k: None), 0,
        np.zeros((*colour.image.shape[:2], 4), np.uint16), rgbi, colour,
        colour.meta)
    assert paired[1]["light"] == colour.meta["light"]


def test_the_demos_passes_say_their_light_too(monkeypatch, tmp_path):
    """Worked out by the same function, from the stored pass it is fed: what
    delivers a demo pass is what delivers a real one."""
    taken(monkeypatch, tmp_path)
    demo = DemoScanner(str(tmp_path / "library"), speed=1e9)
    demo.open()
    try:
        demo.ensure_shading(tmp_path / "demo-shading.npz")
        _, meta = demo.scan(resolution=300, infrared=False)
    finally:
        demo.close()
    assert light_line(meta["light"]).startswith(PREFIX + "R ")


# -- the files -------------------------------------------------------------------

LINE = "rps7200 scan: light R 0.7391 G 0.7484 B 0.7256"


def picture(channels=3):
    shape = (7, 11) if channels == 1 else (7, 11, channels)
    return np.random.default_rng(channels).integers(
        0, 65535, shape).astype(np.uint16)


@pytest.mark.parametrize("writer", ["tifffile", "builtin"])
@pytest.mark.parametrize("reader", ["tifffile", "builtin"])
@pytest.mark.parametrize("channels", [1, 3, 4])
def test_both_tiff_writers_say_it_once_and_change_no_pixel(
        tmp_path, monkeypatch, writer, reader, channels):
    if "tifffile" in (writer, reader):
        pytest.importorskip("tifffile")
    image = picture(channels)
    path = tmp_path / "out.tif"
    with monkeypatch.context() as m:
        m.setattr(tiff, "_has_tifffile", lambda: writer == "tifffile")
        tiff.write(str(path), image, resolution=900, description=LINE)
    assert [t for tag, t in tags(path) if tag == DESCRIPTION] == [LINE]
    with monkeypatch.context() as m:
        m.setattr(tiff, "_has_tifffile", lambda: reader == "tifffile")
        back = tiff.read(str(path))
    assert back.shape == image.shape and np.array_equal(back, image)


@pytest.mark.parametrize("writer", ["tifffile", "builtin"])
def test_without_a_line_no_line_is_written(tmp_path, monkeypatch, writer):
    if writer == "tifffile":
        pytest.importorskip("tifffile")
    monkeypatch.setattr(tiff, "_has_tifffile", lambda: writer == "tifffile")
    plain, none = tmp_path / "plain.tif", tmp_path / "none.tif"
    tiff.write(str(plain), picture())
    tiff.write(str(none), picture(), description=None)
    assert plain.read_bytes() == none.read_bytes()
    assert said(plain) is None


@pytest.mark.parametrize("reader", ["tifffile", "builtin"])
def test_the_dng_says_it_once_and_names_no_exposure(tmp_path, monkeypatch,
                                                    reader):
    if reader == "tifffile":
        pytest.importorskip("tifffile")
    image = picture(4)
    path = tmp_path / "out.dng"
    dng.write(path, image, resolution=900, description=LINE)
    assert [t for tag, t in tags(path) if tag == DESCRIPTION] == [LINE]
    assert not {EXPOSURE_TIME, F_NUMBER} & {tag for tag, _ in tags(path)}
    monkeypatch.setattr(tiff, "_has_tifffile", lambda: reader == "tifffile")
    assert np.array_equal(tiff.read(str(path)), image)


def test_a_jpeg_stays_as_it_was_and_the_dng_beside_it_says_it(tmp_path):
    pytest.importorskip("PIL")
    path = tmp_path / "out.jpg"
    export.write(path, picture(4), resolution=900, description=LINE)
    assert said(export.infrared_path(path)) == LINE
    plain = tmp_path / "plain.jpg"
    export.write(plain, picture(4), resolution=900)
    assert path.read_bytes() == plain.read_bytes()


def test_the_tiff_written_for_a_jpeg_without_pillow_says_it(tmp_path,
                                                           monkeypatch):
    def no_pillow(*a, **k):
        raise ImportError("no Pillow")

    monkeypatch.setattr(export, "_write_jpeg", no_pillow)
    export.write(tmp_path / "out.jpg", picture(), description=LINE)
    assert said(tmp_path / "out.tif") == LINE


# -- the three places that deliver ----------------------------------------------


def written_by_the_writer(tmp_path, meta, **job):
    paths = [tmp_path / "frame.tif"]
    writer = session.FrameWriter()
    writer.submit(**{
        "number": 1, "paths": paths, "dpi": 300, "image": picture(),
        "meta": meta, "prescan": None, "library": None, "inquiry": None,
        "capture": {}, "tags": [], "film": FilmNotes(), **job})
    writer.finish()
    assert not writer.errors
    return paths[0]


LIGHT = {"R": 1.0, "G": 2.0, "B": 3.0}


@pytest.mark.parametrize("job,line", [
    ({}, "R 1.0000 G 2.0000 B 3.0000"),
    ({"mono": True, "mono_channel": "G"}, "2.0000"),
    ({"mono": True, "mono_channel": "avg"}, "2.0000"),
    ({"mono": True, "mono_channel": "B"}, "3.0000"),
])
def test_the_writers_copy_says_it(tmp_path, job, line):
    path = written_by_the_writer(tmp_path, {"light": LIGHT}, **job)
    assert said(path) == PREFIX + line


def test_the_writers_copy_says_nothing_where_there_is_nothing(tmp_path):
    assert said(written_by_the_writer(tmp_path, {})) is None


def test_a_merged_slides_delivered_frame_says_its_colour_passs_light(
        tmp_path):
    """The writer's merged picture takes the RGB pass's record, blue and all,
    where the RGBI pass's has none."""
    from test_colour_pass import SlideScanner, entries_tagged
    from test_session import run

    class Lit(SlideScanner):
        def scan_roll(self, *a, **kw):
            for f in super().scan_roll(*a, **kw):
                f.meta["light"] = {"R": 9.0, "G": 9.0, "B": None}
                f.colour.meta["light"] = dict(LIGHT)
                yield f

    run(Roll(frames=1, resolution=600, infrared=True, film=FILM_POSITIVE,
             name="slides"), tmp_path, scanner=Lit())
    (frame,) = (tmp_path / "rolls").rglob("frame*.tif")
    assert said(frame) == PREFIX + "R 1.0000 G 2.0000 B 3.0000"
    for tag in ("colour pass", "infrared pass"):
        (entry,) = entries_tagged(tmp_path, tag)
        record = library.entry_path(tmp_path, entry) / "scan.json"
        assert '"light"' not in record.read_text(encoding="utf-8")


def saved_as(entry, tmp_path, *, mono=False, channel="avg"):
    result = types.SimpleNamespace(entry=entry, rotation=0, flipped=False,
                                   image=None, meta={})
    out = tmp_path / f"saved-{mono}-{channel}.tif"
    gui.ScannerGui._deliver_one(None, result, str(out), 95, mono, channel)
    return out


def test_save_as_says_the_light_of_the_correction_it_made(monkeypatch,
                                                          tmp_path):
    _, meta, entry = taken(monkeypatch, tmp_path)
    assert said(saved_as(entry, tmp_path)) == light_line(meta["light"])
    assert said(saved_as(entry, tmp_path, mono=True, channel="R")) == (
        light_line(meta["light"], "R"))


def test_a_reduced_preview_says_nothing(tmp_path):
    result = types.SimpleNamespace(entry=None, rotation=0, flipped=False,
                                   image=picture(), meta={"light": LIGHT})
    out = tmp_path / "preview.tif"
    gui.ScannerGui._deliver_one(None, result, str(out), 95, False, "G")
    assert said(out) is None


def test_the_scan_tool_says_it_in_its_file(monkeypatch, tmp_path):
    scanner, _ = scanner_at_commands(monkeypatch)
    monkeypatch.setattr(scan_tool, "DirectScanner", lambda **kw: scanner)
    out = tmp_path / "out.tif"
    monkeypatch.setattr("sys.argv", [
        "scan.py", "--out", str(out), "--library", str(tmp_path / "lib"),
        "--reference", str(tmp_path / "shading.npz"), "--dpi", "300",
        "--film-loaded"])
    assert scan_tool.main() in (0, None)
    (entry,) = (p.parent for p in (tmp_path / "lib").glob("*/scan.json"))
    assert said(out) == light_line(library.corrected(entry)[1]["light"])


def test_the_picture_the_scan_tool_rescues_says_it(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    kept, _, failed, _ = scan_tool.keep_undelivered(
        tmp_path / "gone" / "out.tif", picture(), {"light": LIGHT},
        types.SimpleNamespace(dpi=300, quality=95))
    assert not failed
    assert said(kept[0]) == PREFIX + "R 1.0000 G 2.0000 B 3.0000"


def test_the_comparison_files_say_nothing(monkeypatch, tmp_path):
    _, _, entry = taken(monkeypatch, tmp_path)
    assert comparison.main([str(entry), "--out", str(tmp_path / "three"),
                            "--previews", str(tmp_path / "half")]) == 0
    files = sorted((tmp_path / "three").glob("*.tif"))
    assert len(files) == 3 and [said(f) for f in files] == [None] * 3
