"""The look walk: the contact sheet's "Prescan again at this exposure".

Run through the driver's own code on `DeviceAtCommands` (the scanner at the
level `Transport.command` speaks) and through the real `ScanSession`: what is
asserted is what reaches the device, the library and the strip folder.
"""

import json
import shutil
import time

import numpy as np
import pytest

from conftest import DEVICE_GAIN, DeviceAtCommands, scanner_at_commands
from rps7200 import library, protocol, session
from rps7200.direct import BLUE_EXPOSURE_FLOOR, blue_gain_response
from rps7200.session import Look, Roll, ScanSession

SCALES = (1.5, 2.0, 3.0)
BASE = DeviceAtCommands.EXPOSURE


def session_on(tmp_path, monkeypatch, **device):
    scanner, dev = scanner_at_commands(monkeypatch, **device)
    assert scanner.calibrate_shading()["reference"] is not None
    s = ScanSession(root=str(tmp_path / "lib"), rolls=str(tmp_path / "rolls"),
                    open_scanner=lambda: scanner, verbose=False)
    return s, scanner, dev


#: What an idle session sends by itself as it opens: INQUIRY twice and the
#: vendor's 0xDD. Nothing else is a refused job's.
SESSION_OPENING = {protocol.SCSI_INQUIRY, 0xDD}


def finish(s, timeout=60.0):
    s.shutdown()
    events = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        events.extend(s.poll())
        if any(e.kind == "closed" for e in events):
            break
        time.sleep(0.01)
    s.join(timeout=5.0)
    events.extend(s.poll())
    assert any(e.kind == "closed" for e in events), "session never closed"
    return events


def walked(tmp_path, monkeypatch, frames=4):
    """A strip walked through the session, closed again: ``(out, walk_id)``."""
    s, _scanner, _dev = session_on(tmp_path, monkeypatch)
    out = tmp_path / "rolls" / "r"
    s.start()
    s.submit(Roll(dry_run=True, frames=frames, start_at=1,
                  prescan_resolution=300, film="negative", infrared=True,
                  meter="none", out=str(out)))
    events = finish(s)
    assert [e.text for e in events if e.kind == "failed"] == []
    walk_id = json.loads((out / "survey.json").read_text())["walk_id"]
    return out, walk_id


def listing(folder):
    return sorted((p.relative_to(folder).as_posix(), p.stat().st_size,
                   p.stat().st_mtime_ns)
                  for p in folder.rglob("*") if p.is_file())


def look_job(out, walk_id, numbers=(1, 3), scales=SCALES, **kw):
    return Look(out=str(out), numbers=tuple(numbers),
                exposure_scale=tuple(scales),
                exposure={"blue_gain": None, "limited": ["", "", ""],
                          "rule": "median", "overall": 0.0,
                          "channels": [0.0, 0.0, 0.0]},
                film="negative", infrared=True, walk_id=walk_id, **kw)


def run_look(tmp_path, monkeypatch, job_for, **device):
    """A look in a session of its own, on a fresh device: ``(events,
    device, scanner)``."""
    s, scanner, dev = session_on(tmp_path, monkeypatch, **device)
    #: Where the session's own commands begin, past the calibration's.
    dev.mark = len(dev.sent)
    s.start()
    s.submit(job_for)
    return finish(s), dev, scanner


def written_exposures(dev):
    """Every GAIN/OFFSET the device was written: ``(R, G, B counts, blue gain)``."""
    return [([int.from_bytes(d[i * 2:i * 2 + 2], "little") for i in range(3)],
             d[14])
            for op, d in dev.sent if op == protocol.SCSI_WRITE_GAIN_OFFSET]


def test_a_look_takes_one_16_bit_rgb_pass_a_place_at_the_sheets_exposure(
        tmp_path, monkeypatch):
    out, walk_id = walked(tmp_path, monkeypatch)
    before = listing(out)
    events, dev, _scanner = run_look(tmp_path, monkeypatch,
                                     look_job(out, walk_id))
    assert [e.text for e in events if e.kind == "failed"] == []
    # After the calibration (its passes are 16-bit, 3 planes too): the look's.
    looks = [p for p in dev.passes if not p["calibrate"]]
    assert len(looks) == 2, "places 1 and 3, and no other: no metering probe"
    for one in looks:
        assert one["channels"] == 3 and one["resolution"] == 300
        assert one["pixels"].dtype == np.uint16
    # What was written to the device's GAIN/OFFSET for each: the sheet's
    # exposure in counts, blue's gain left at the device's own.
    want = [round(b * s) for b, s in zip(BASE, SCALES)]
    assert written_exposures(dev)[-2:] == [(want, DEVICE_GAIN[2])] * 2
    # Nothing was written in the strip folder: its listing is what it was.
    assert listing(out) == before


def test_a_look_moves_the_film_by_whole_frames_only(tmp_path, monkeypatch):
    """No hold and no aim runs, so no sub-frame SLIDE (`00`/`01`) is ever
    sent: the seek and the advances between the places only."""
    out, walk_id = walked(tmp_path, monkeypatch)
    _events, dev, _scanner = run_look(
        tmp_path, monkeypatch, look_job(out, walk_id, numbers=(2, 4)))
    slides = [d for op, d in dev.sent[dev.mark:] if op == protocol.SCSI_SLIDE]
    assert slides, "the seek to place 2 and the advance to place 4"
    # The whole-frame NEXT and PREV, and the INIT every pass sends first
    # (`scan`'s vendor sequence): never a sub-frame action, 00 or 01.
    assert {d[0] for d in slides} <= {protocol.SLIDE_NEXT, protocol.SLIDE_PREV,
                                      protocol.SLIDE_INIT}
    assert dev.position == 3, "looked at 2 and 4, the film is on frame 4"


def test_a_look_is_filed_as_a_look_prescan_and_never_as_a_walks(
        tmp_path, monkeypatch):
    out, walk_id = walked(tmp_path, monkeypatch)
    walked_entries = {r["id"] for r in library.entries(tmp_path / "lib")}
    events, _dev, _scanner = run_look(tmp_path, monkeypatch,
                                      look_job(out, walk_id))
    results = [e.result for e in events if e.kind == "result"]
    assert [(r.kind, r.number) for r in results] == [("look", 1), ("look", 3)]
    assert all(r.image.dtype == np.uint16 for r in results)
    new = [r for r in library.entries(tmp_path / "lib")
           if r["id"] not in walked_entries and not r["extra"].get("failed")]
    looks = sorted((r for r in new
                    if r["extra"]["roll_membership"]["kind"] == "look prescan"),
                   key=lambda r: r["extra"]["roll_membership"]["number"])
    assert [r["extra"]["roll_membership"]["number"] for r in looks] == [1, 3]
    for record in looks:
        member = record["extra"]["roll_membership"]
        assert member["roll"] == "r" and member["folder"] == str(out)
        assert set(record["tags"]) >= {"gui", "roll", "look prescan", "r"}
        assert "prescan" not in record["tags"]
        said = record["extra"]["look"]
        assert said["walk_id"] == walk_id
        assert said["exposure_scale"] == pytest.approx(SCALES)
        assert said["taken_scales"] == pytest.approx(SCALES)
        assert said["decision"]["rule"] == "median"
        # The pass's own meta: 16 bits, RGB, a commanded exposure.
        assert record["scan"]["depth"] == 16 and record["scan"]["channels"] == 3
        assert record["scan"]["exposure_metered"] is False
        assert record["scan"]["exposure_scale"] == pytest.approx(SCALES)
        assert record["metering"]["method"] == "fixed"
        # Raw bytes, reference and mask are kept, and it corrects.
        assert record["raw"]["file"] in (library.RAW_FILE, library.RAW_PLAIN)
        entry = library.entry_path(tmp_path / "lib", record)
        assert (entry / "shading.npz").exists()
        image, how = library.corrected(entry)
        assert how["corrected"] in ("applied", "already")
        assert image.dtype == np.uint16
    assert library.verify(tmp_path / "lib") == []


def test_two_looks_at_different_exposures_are_not_twins_and_a_look_is_not_a_walks_prescan(
        tmp_path, monkeypatch):
    """`duplicates` would otherwise delete one of them."""
    out, walk_id = walked(tmp_path, monkeypatch)
    run_look(tmp_path, monkeypatch, look_job(out, walk_id, numbers=(1,)))
    run_look(tmp_path, monkeypatch,
             look_job(out, walk_id, numbers=(1,), scales=(1.0, 1.0, 1.0)))
    twins = library.duplicates(tmp_path / "lib")
    for group in twins.values():
        kinds = {r["extra"].get("roll_membership", {}).get("kind")
                 for r in group}
        assert kinds != {"look prescan", "prescan"}
        assert len({tuple(r["scan"].get("exposure_scale") or ())
                    for r in group}) == 1
    signatures = {library.signature(r) for r in library.entries(tmp_path / "lib")
                  if r["extra"].get("roll_membership", {}).get("kind")
                  == "look prescan"}
    assert len(signatures) == 2


def test_blue_held_at_its_floor_is_written_with_its_lowered_gain(
        tmp_path, monkeypatch):
    out, walk_id = walked(tmp_path, monkeypatch)
    # Blue wanting 1000 counts: under the scanner's shortest, so its gain
    # does the rest, as the sheet's decision says.
    floor_scale = BLUE_EXPOSURE_FLOOR / BASE[2]
    job = Look(out=str(out), numbers=(1,),
               exposure_scale=(1.5, 2.0, floor_scale),
               exposure={"blue_gain": 10, "limited": ["", "", "floor"]},
               film="negative", infrared=False, walk_id=walk_id)
    events, dev, _scanner = run_look(tmp_path, monkeypatch, job)
    assert [e.text for e in events if e.kind == "failed"] == []
    counts, gain = written_exposures(dev)[-1]
    assert counts[2] == BLUE_EXPOSURE_FLOOR and gain == 10
    (record,) = [r for r in library.entries(tmp_path / "lib")
                 if (r["extra"].get("roll_membership") or {}).get("kind")
                 == "look prescan"]
    factor = (blue_gain_response(10)
              / blue_gain_response(DEVICE_GAIN[2]))
    assert record["extra"]["look"]["taken_scales"][2] == pytest.approx(
        floor_scale * factor)


def test_a_stop_during_a_look_files_the_frame_in_flight_and_starts_no_other(
        tmp_path, monkeypatch):
    out, walk_id = walked(tmp_path, monkeypatch)
    s, _scanner, dev = session_on(tmp_path, monkeypatch)
    first_read = dev.reads + 1
    dev.on_read = lambda d, n: s.request_stop() if n == first_read else None
    s.start()
    s.submit(look_job(out, walk_id, numbers=(1, 2, 3)))
    events = finish(s)
    assert [e.text for e in events if e.kind == "failed"] == []
    assert len([p for p in dev.passes if not p["calibrate"]]) == 1
    assert [e.result.number for e in events if e.kind == "result"] == [1]
    assert [(r["extra"]["roll_membership"]["number"])
            for r in library.entries(tmp_path / "lib")
            if (r["extra"].get("roll_membership") or {}).get("kind")
            == "look prescan"] == [1]
    finished = [e.text for e in events if e.kind == "finished"]
    assert finished and "stopped" in finished[-1]


def test_a_look_leaves_the_folder_free_for_the_next_walk(tmp_path, monkeypatch):
    out, walk_id = walked(tmp_path, monkeypatch)
    free = session.folder_in_use(out)
    run_look(tmp_path, monkeypatch, look_job(out, walk_id))
    assert session.folder_in_use(out) == free == []


@pytest.mark.parametrize("scales, said", [
    ((1.0, 0.0, 1.0), "three positive numbers"),
    ((1.0, 2.0), "three positive numbers"),
    ((7.0, 1.0, 1.0), "65535"),
])
def test_bad_scales_are_refused_before_the_film_moves(
        tmp_path, monkeypatch, scales, said):
    out, walk_id = walked(tmp_path, monkeypatch)
    s, _scanner, dev = session_on(tmp_path, monkeypatch)
    sent = len(dev.sent)
    s.start()
    s.submit(look_job(out, walk_id, scales=scales))
    events = finish(s)
    (failed,) = [e for e in events if e.kind == "failed"]
    assert said in failed.text
    assert {op for op, _ in dev.sent[sent:]} <= SESSION_OPENING, (
        "something was sent for a refused look")


def test_a_look_of_a_walk_that_was_walked_again_is_refused(tmp_path,
                                                           monkeypatch):
    out, _walk_id = walked(tmp_path, monkeypatch)
    s, _scanner, dev = session_on(tmp_path, monkeypatch)
    sent = len(dev.sent)
    s.start()
    s.submit(look_job(out, "0" * 32))
    events = finish(s)
    (failed,) = [e for e in events if e.kind == "failed"]
    assert "walked again" in failed.text
    assert {op for op, _ in dev.sent[sent:]} <= SESSION_OPENING


def test_a_look_in_a_folder_with_no_walk_is_refused(tmp_path, monkeypatch):
    s, _scanner, dev = session_on(tmp_path, monkeypatch)
    (tmp_path / "rolls" / "empty").mkdir(parents=True)
    sent = len(dev.sent)
    s.start()
    s.submit(look_job(tmp_path / "rolls" / "empty", None))
    events = finish(s)
    (failed,) = [e for e in events if e.kind == "failed"]
    assert "no walk to look again at" in failed.text
    assert {op for op, _ in dev.sent[sent:]} <= SESSION_OPENING


def test_looks_are_found_again_by_their_walk(tmp_path, monkeypatch):
    out, walk_id = walked(tmp_path, monkeypatch)
    run_look(tmp_path, monkeypatch, look_job(out, walk_id))
    run_look(tmp_path, monkeypatch,
             look_job(out, walk_id, numbers=(3,), scales=(1.0, 1.0, 1.0)))
    found = session.look_prescans(tmp_path / "lib", out, walk_id)
    assert sorted(found) == [1, 3]
    # The newest of a place: place 3 was taken again at 1.0, later.
    said = library._read_record(found[3])["extra"]["look"]
    assert said["exposure_scale"] == pytest.approx([1.0, 1.0, 1.0])
    # Another walk's, another folder's, and a walk with no id: none.
    assert session.look_prescans(tmp_path / "lib", out, "f" * 32) == {}
    assert session.look_prescans(tmp_path / "lib", tmp_path / "rolls" / "x",
                                 walk_id) == {}
    assert session.look_prescans(tmp_path / "lib", out, None) == {}
    # And without the index, from the records.
    (tmp_path / "lib" / library.INDEX).unlink()
    assert sorted(session.look_prescans(tmp_path / "lib", out, walk_id)) == [1, 3]


def test_a_renamed_roll_still_finds_its_looks_by_the_walk(tmp_path,
                                                          monkeypatch):
    out, walk_id = walked(tmp_path, monkeypatch)
    run_look(tmp_path, monkeypatch, look_job(out, walk_id))
    moved = out.with_name("renamed")
    out.rename(moved)
    assert sorted(session.look_prescans(tmp_path / "lib", moved, walk_id)) == [1, 3]


# -- every reader that joins entries to a roll by kind passes over a look ----


from conftest import load_tool  # noqa: E402
from rps7200.library import FilmNotes  # noqa: E402


def three_kinds(tmp_path, folder, number=2):
    """A library with a roll's frame, its walk's prescan and a look prescan
    of the same place, in the same folder: ``(root, {kind: entry})``."""
    root = tmp_path / "libr"
    entries = {}
    for kind, tags in (("frame", ["gui", "roll", "r"]),
                       ("prescan", ["gui", "roll", "prescan", "r"]),
                       ("look prescan", ["gui", "roll", "look prescan", "r"])):
        meta = {"resolution_dpi": 300, "channels": 3,
                "channel_order": list("RGB"),
                "roll_membership": session.roll_membership(
                    "r", number, kind, folder)}
        if kind == "look prescan":
            meta["look"] = {"walk_id": "w" * 32, "taken_scales": [1, 1, 1]}
        entries[kind] = library.save(
            np.full((6, 8, 3), 100 + len(entries), np.uint16), meta,
            root=root, film=FilmNotes(frame=f"r-{number:02d}"), tags=tags,
            compress=False)
    return root, entries


def test_the_windows_frame_join_never_takes_a_look_for_a_frame(tmp_path):
    gui = load_tool("gui")
    folder = tmp_path / "rolls" / "r"
    root, entries = three_kinds(tmp_path, folder)
    index = gui.roll_entry_index(root)
    key = gui._folder_key(folder)
    assert index["folders"][key] == {2: entries["frame"]}
    assert entries["look prescan"] not in index["folders"][key].values()
    assert entries["look prescan"] not in {
        e for per in index["names"].values() for e in per.values()}


def test_the_hold_checks_frame_join_never_takes_a_look_for_a_frame(tmp_path):
    hold_check = load_tool("hold_check")
    folder = tmp_path / "rolls" / "r"
    root, entries = three_kinds(tmp_path, folder)
    found = hold_check.frame_index(root)
    every = {e for per in (*found["folders"].values(), *found["names"].values())
             for e in per.values()}
    assert every == {entries["frame"]}


def test_a_walk_from_before_entries_were_named_is_never_joined_to_a_look(
        tmp_path):
    folder = tmp_path / "rolls" / "r"
    root, entries = three_kinds(tmp_path, folder)
    joined = session.walked_prescan_entries(
        folder, [(2, {})], root, walk={"started": None}, roll=None)
    assert joined == {2: entries["prescan"]}
    # With the walk's own prescan gone, the look is not what is joined.
    shutil.rmtree(entries["prescan"])
    assert session.walked_prescan_entries(
        folder, [(2, {})], root, walk={"started": None}, roll=None) == {}


def test_a_look_is_not_the_prescan_a_refused_walk_file_is_made_again_from(
        tmp_path):
    folder = tmp_path / "rolls" / "r"
    root, entries = three_kinds(tmp_path, folder)
    image, named, why = session._rebuilt_prescan(
        2, {"prescan_entry": entries["look prescan"].name}, root)
    assert image is None and named is None
    assert "is not a prescan of frame 2" in why


def test_the_session_does_not_take_a_look_for_a_frame_filing_or_done(tmp_path):
    folder = tmp_path / "rolls" / "r"
    _root, entries = three_kinds(tmp_path, folder)
    assert ScanSession._frame_of(entries["look prescan"]) is None
    assert ScanSession._frame_of(entries["frame"]) == 2
    s = ScanSession(root=None, open_scanner=None, verbose=False)
    assert s.still_filing([entries["look prescan"]]) is None


def test_the_library_tools_restore_does_not_count_a_look_as_a_scanned_frame(
        tmp_path):
    library_tool = load_tool("library")
    folder = tmp_path / "rolls" / "r"
    folder.mkdir(parents=True)
    _root, entries = three_kinds(tmp_path, folder)
    items = {e.name: {"roll_membership": library._read_record(e)["extra"]
                      ["roll_membership"]} for e in entries.values()}
    # A roll.json that names the look as frame 2's entry -- what a join that
    # took a look for a frame would have made -- and one that names the frame.
    (folder / "roll.json").write_text(json.dumps({"frames": [
        {"number": 2, "done": True, "entry": entries["look prescan"].name}]}))
    assert library_tool.frames_back(tmp_path / "rolls", items) == []
    (folder / "roll.json").write_text(json.dumps({"frames": [
        {"number": 2, "done": True, "entry": entries["frame"].name}]}))
    (said,) = library_tool.frames_back(tmp_path / "rolls", items)
    assert "counts as scanned again" in said


def test_the_registration_margin_never_takes_a_look_for_a_hold_or_a_prescan(
        tmp_path):
    margin = load_tool("registration_margin")
    folder = tmp_path / "rolls" / "r"
    root, entries = three_kinds(tmp_path, folder)
    record = library._read_record(entries["look prescan"])
    approved = {"history": [{"x": 1}]}
    (entries["look prescan"] / "prescan.tif").write_bytes(b"x")
    assert margin._hold_from(record, approved, entries["look prescan"], root,
                             tmp_path / "rolls", {}, {}) is None
    found = margin.stored_holds(root, tmp_path / "rolls")
    flat = repr(found)
    assert entries["look prescan"].name not in flat


# -- where a pass stood against the sensor's rail ----------------------------


def _filed(events):
    """The entry each result was filed as, by its sequence number."""
    return {e.done: e.text for e in events if e.kind == "filed"}


def test_a_walks_prescans_and_a_look_carry_where_they_stood_against_the_rail(
        tmp_path, monkeypatch):
    """The contact sheet judges clipping by the sensor's rail, which the
    corrected picture cannot say once the correction has dimmed it. The
    session hands the sheet each prescan's rail fractions and the dimming
    beside its picture, from the pass's own raw, reference and mask -- the
    same two things `library.rail_of` makes of the entry it filed."""
    s, _scanner, _dev = session_on(tmp_path, monkeypatch)
    out = tmp_path / "rolls" / "r"
    s.start()
    s.submit(Roll(dry_run=True, frames=3, start_at=1, prescan_resolution=300,
                  film="negative", infrared=True, meter="none", out=str(out)))
    events = finish(s)
    assert [e.text for e in events if e.kind == "failed"] == []
    walked_results = [e.result for e in events if e.kind == "result"
                      and e.result.kind == "prescan" and e.result.number]
    assert len(walked_results) == 3
    filed = _filed(events)
    for result in walked_results:
        assert result.rail is not None
        assert result.rail.shape == result.image.shape[:2] + (3,)
        assert result.rail.dtype == np.float32
        assert 0.0 < result.headroom_scale <= 1.0
        rail, scale = library.rail_of(filed[result.seq])
        assert np.array_equal(result.rail, rail)
        assert result.headroom_scale == pytest.approx(scale, abs=1e-9)
    # and a look of the same strip does too, as its own entry says
    walk_id = json.loads((out / "survey.json").read_text())["walk_id"]
    events, _dev, _scanner = run_look(tmp_path, monkeypatch,
                                      look_job(out, walk_id, numbers=(1, 2)))
    assert [e.text for e in events if e.kind == "failed"] == []
    looks = [e.result for e in events if e.kind == "result"
             and e.result.kind == "look"]
    assert [r.number for r in looks] == [1, 2]
    filed = _filed(events)
    for result in looks:
        assert result.rail is not None
        assert result.rail.shape == result.image.shape[:2] + (3,)
        rail, scale = library.rail_of(filed[result.seq])
        assert np.array_equal(result.rail, rail)
        assert result.headroom_scale == pytest.approx(scale, abs=1e-9)


def test_a_pass_with_no_raw_or_no_reference_hands_over_no_rail():
    """Nothing is made up for a pass the rail cannot be read from: the sheet
    then judges it on its corrected picture, and says so."""
    from rps7200.shading import ShadingReference

    reference = ShadingReference(
        ref={c: np.full(8, 40000.0) for c in range(3)},
        mean={c: 40000.0 for c in range(3)}, pixels_per_line=8)
    raw = np.full((4, 8, 3), 65535, dtype=np.uint16)
    report = {"headroom_scale": 0.8}
    got = session.pass_rail(raw, {"reference": reference, "ccd_mask": None},
                            {"shading": report})
    assert got is not None and got[1] == 0.8 and (got[0] == 1.0).all()
    assert session.pass_rail(None, {"reference": reference}, {"shading": report}) is None
    assert session.pass_rail(raw, {"reference": None}, {"shading": report}) is None
    assert session.pass_rail(raw, {}, {"shading": report}) is None
    assert session.pass_rail(raw, None, {"shading": report}) is None
    # a pass that was not corrected has no dimming to undo and no rail to read
    assert session.pass_rail(raw, {"reference": reference}, {"shading": None}) is None
    assert session.pass_rail(raw, {"reference": reference}, {}) is None
    # a float picture is no raw read
    assert session.pass_rail(raw.astype(np.float32), {"reference": reference},
                             {"shading": report}) is None
    # a dimming outside what a correction can apply is taken for none
    assert session.pass_rail(raw, {"reference": reference},
                             {"shading": {"headroom_scale": 7.0}})[1] == 1.0
