# Working on this driver

A from-scratch USB driver for the Reflecta RPS 7200 film scanner. Conventions
below are load-bearing: each exists because breaking it cost real time.

## Commands

```bash
make fix lint type  # seconds; before every commit, with the tests below
make all          # fix + lint + type + test, about 13 min (see Testing)
make test         # pytest with coverage; tests that open a window skip
make test-gui     # only the tests that open a window: see Testing for when
make test-all     # every test, window tests too, with and without tifffile
make test-platform  # what can differ between operating systems, under a minute
make lint         # ruff check
make type         # ty check (not mypy)
make fix          # safe autofixes only

make run-sheet    # the contact sheet on a stored walk: no scanner, no film,
                  # and the frame positions measured again from the prescans
                  # on every launch. `--open-roll` names a different one.
                  # The walk it opens, rolls/aligned-strip, is gitignored:
                  # it exists only where that strip was walked.

make reconstruct  # re-decode every stored scan with the current code
make verify       # check the library's checksums and completeness

# Single test
uv run pytest tests/test_shading.py::test_the_two_phases_are_separated -v
```

All commands run through `uv run`; never invoke pytest/ruff/ty directly.

**The same commands work on macOS, Linux and Windows.** Each recipe in the
Makefile is a single call into `tasks.py`, which is where the bodies live --
because GNU make on Windows hands recipes to `cmd.exe` unless a POSIX `sh`
happens to be on PATH, and an inline `VAR=1 cmd` prefix or `rm -rf` is a plain
error there. `python tasks.py test` also works directly, for a machine with no
make; that is a fallback, not the documented path.

On Windows, get the two tools first:

```powershell
pip install uv
winget install ezwinports.make      # GNU Make 4.4.1, native, no MSYS
```

Then `uv sync --all-groups` as everywhere else. `python3` does not exist on
Windows -- it is a Microsoft Store stub that exits 9009 -- which is why every
example here says `uv run python`.

`make format` reformats every file and is **not** part of `make all`. This source
is hand-wrapped with aligned comment blocks; a wholesale reformat rewrites
thousands of lines, buries the real change and conflicts with any parallel
branch. Run it only on a file you are already rewriting, and only with Stefan's
agreement.

## Testing

We use `pytest`. New features should include unit tests in the `tests/`
directory. `make test` skips tests marked `hardware` by default (see `addopts`
in `pyproject.toml`), so the suite stays runnable with no scanner on the bus.
It also skips every test that opens a window (below).

**Test the host side against stored bytes, not against the scanner.** Every
library entry keeps its raw bytes, its shading reference and its CCD mask, so
decoding, correction and merging are all re-runnable offline. A test that
genuinely needs the device is marked `@pytest.mark.hardware` and is opt-in:

```bash
uv run pytest tests/ -m hardware      # only with the scanner attached, and after asking
uv run python tools/check_scanner.py  # the same ladder, as one command
```

`tests/test_hardware.py` is what that marker collects: nine tests that open the
device, claim the interface, and send INQUIRY and READ STATE. **Nothing there
calibrates, scans or moves the transport** -- those still need Stefan's
agreement each time. They skip rather than fail where there is no scanner, so
running them on a bare machine is harmless.

Fakes shared between test modules live in `tests/conftest.py`; `pythonpath` is
set so `from conftest import ...` works. Among them `DeviceAtCommands`, the
scanner at the level `Transport.command` speaks, which runs the driver's own
`scan()` and `calibrate_shading()` to their last line, and `FakeUsb`, libusb
under a real `Transport`. conftest also gives every test its own settings file
and library root and unsets `RPS7200_DEBUG`, so an exported debug switch never
files a test's pass into the checkout's `library/`, and sizes demo passes from
a small table of its own (`SMALL_PASS_SHAPES`) rather than the device's
megapixels -- swapped where `rps7200.demo` reads it, so nothing else sees it;
a test of the sizing itself is marked `real_pass_shapes`, and one whose
stored pictures have real widths sets rows with `pass_shapes`. It also leaves
out the flush to the disk that `library._fsync` asks for -- two of the largest
test files took 431 s with it and 89 s without -- and a test about the flush
itself is marked `real_flush`.

### Tests that open a window: only after a huge change or a hard conflict

**Stefan's call, 2026-12-24: the window tests are not run every time.**
`tests/conftest.py` skips any test that opens a Tk window unless
`RPS7200_GUI_TESTS=1`, so `make test`, `make all` and the CI that runs on a
push all leave them out. Run them after a huge change to the window, or once a
hard merge conflict in it has been resolved, and not otherwise; when in doubt,
ask him.

```bash
make test-gui      # here: it opens windows on this screen
gh workflow run test.yml --ref <branch> -f window_tests=true  # CI, all three
```

A window test you wrote or changed is still run, by name, or it has never
been seen to run:

```bash
RPS7200_GUI_TESTS=1 uv run pytest tests/test_gui.py -k <name>
```

A skip is not a pass: say that the window tests did not run when they did not.

### After a change: the tests for what changed, not the whole suite

**Run `make fix lint type`, then only the test files that cover what you
touched** (Stefan's call, 2026-12-24). The whole suite is about 4,200 tests;
without the window tests it took 13 minutes on his Mac (2026-12-24). Cover the module's own `tests/test_<name>.py` and
every other file that imports or drives what changed -- grep `tests/` for the
names:

```bash
make fix lint type
uv run pytest tests/test_scanpath.py tests/test_scanpath_job.py -q
```

`make all` runs only when Stefan asks for it, or for a big change that reaches
across many modules; when in doubt, ask him. Say which test files ran, and
that the whole suite did not.

CI (`.github/workflows/test.yml`) runs on a push or a pull request to `main`,
or when asked (`gh workflow run test.yml --ref <branch>`); **a push to any
other branch runs nothing**. Linux runs lint, types and the whole suite, with
and without tifffile. Windows and macOS run only `make test-platform` --
files, renames, locks, settings, keeping awake, the transport -- so a break
only they show, outside the files `tasks.PLATFORM_TESTS` names, is not caught
there: a new test of something that depends on the operating system goes on
that list. Look at `gh run list` after pushing to `main`: that is where a
break outside the files you chose shows up.

### The last step of a huge change to the window: the demo-gui-tester agent

**Run the `demo-gui-tester` agent only after a huge change to the window, or a
hard merge conflict resolved in it** -- a new window or panel, a reworked
flow, a change to what the window shows or how it draws a picture. Not for
every change: the tests above are the check for everything else, a small
addition to the window included (Stefan's calls, 2026-12-06 and 2026-12-24).
When in doubt, say what changed in the window and let him say whether the tour
is worth its two minutes.

It opens the demo window through `tools/gui_tour.py` (never
the scanner) and presses every control. It judges every frame the window
shows: bit-true to its stored source, no band at an edge, fit and zoom
showing the same pass, and no more at the rail than the source had. It
reports WORKS, WORKS WITH WARNINGS or BROKEN.

**Last means last, when it is run.** It runs after the tests, after
`reconstruct` and the comparison files, and after the docs are written.
Nothing is edited after it. If its report leads to any change at all (a fix,
a test, a comment), the change is not finished, and the agent runs again once
it is. A report from before the final edit says nothing about what is being
handed over. Committing the tree it tested is fine.

Its verdict and findings go to Stefan with the change. The same tour runs
by hand as `uv run python tools/gui_tour.py`, in about two minutes, and
writes `demo/tour/<UTC time>/report.md`. Where the agent can't be started,
run that and read the report and the contact sheets yourself.

## Branches

**`main` must always work.** It is the branch that gets used, so a scan started from
it has to run. Nothing experimental lands there.

Every feature, fix or investigation goes on its own branch and is merged only once it
runs and its tests pass:

    feat/...     something new              fix/...    something broken
    docs/...     writing it down            experiment/...  might not work at all

**Claude: check which branch you are on before you touch anything.**

    git rev-parse --abbrev-ref HEAD

This is a first action, not a formality. An entire session's work went onto `main`
directly -- the protocol investigation, a registration-correction loop, automatic
library filing -- including designs that turned out to be wrong twice and had to be
corrected in place. None of that belonged on the branch people run from.

If you are on `main` and about to make a change, branch first. If you are already on
a feature branch, check it is the *right* one: this repo often has parallel work, and
a fix committed onto someone else's feature branch is hard to disentangle later.

## Scans

**File every scan in the library, with its raw bytes.** `tools/scan.py` and
`tools/scan_roll.py` both default to `library/`. The scanner returns raw pixels
and its shading reference is acquired *per session*, the CCD mask *per pass* —
none of it recoverable from a TIFF. A scan saved without them can never be
re-decoded or re-corrected, which is the whole point of keeping them.

After any change to how bytes become pixels, run `tools/library.py reconstruct`:
it re-decodes every stored pass with current code and reports what no longer
matches.

**Every job that writes is refused before the device moves** where a disk it
writes to would keep less than 2 GB free beyond what it can put there
(`storage.SPACE_RESERVE`; warned below twice), where a folder cannot be had,
or where a path would pass 259 characters on Windows -- `ScanSession.
_preflight`, and the same in `tools/scan.py` and `tools/scan_roll.py` before
they open the device. A configured folder (library, rolls, reference) may
have its last folder made and never its parents, and the output folder is
never made by a job (`rps7200/storage.py`): a test that points a session at
`tmp_path / "out"` makes that folder first. A folder picked in a dialog --
Save all, Export, the output folder's Choose ... -- that is not there yet is
made once OK is pressed, its last folder only, as a typed `--out` is, and
said in the question or the log; a missing parent is refused before anything
is asked, and the box beside Choose ... and the folder remembered at launch
are still never made (Stefan's call, 2026-10-12). Writers make folders
through `storage`, never with `mkdir(parents=True)`.

**A default folder is made only in the driver's own folder** (Stefan's
call, 2026-10-12). Where no flag names them, the library, the rolls and the
reference's folder are `library/`, `rolls/` and `calibration/` in whatever
folder a program was started in. One that is there is used, wherever that
is; one that is not is made only by a program started in the main
checkout. Anywhere else -- `tools/`, which a double-click starts in, or a
worktree -- the window, `tools/scan.py`, `tools/scan_roll.py`,
`tools/uniformity.py capture` and the probes (`probing.
refuse_default_folders`, before the film question) refuse before the device
opens, in one line naming each folder and its flag
(`storage.default_refused`). `DirectScanner.open` is the catch-all only for
a scanner that names no library, which falls back on `./library` and is
told to set `RPS7200_DEBUG_ROOT`: your own script that names one by a
relative default -- `debug_filing_into(scanner, "library")` -- has to ask
`default_refused` itself. `--demo` is exempt. A worktree, whose `.git` is a
file, is never the main checkout; a copy with no `.git`, a submodule and a
separate-git-dir clone are each their own. So `make run` in a worktree
refuses: start its window with `--library` and `--rolls` naming the shared
folders and `--reference` the shared `calibration/shading.npz` -- a file,
never its folder, which every tool and the window refuse -- rebased first
(below). Recorded paths keep their form; `approved.json` names its
reference by the bare entry id. The
settings file and the console-close log make their own folder only, and the
window refuses at launch a settings file whose folder's parent has gone.
The suite runs in worktrees and in each test's own folder, so
`tests/conftest.py` answers the one test, `storage.started_in_checkout`,
for every test; the rule's own tests set it back.

**The library holds raw pixels; everything else is corrected.** `scan.tif` in an
entry is the decode alone, with no flat-fielding, and `shading.npz` sits beside
it. (At 7200 dpi the decode includes the column-stagger realignment, which the
record names as `scan.stagger_realigned` and `reconstruct` replays.) Everything
an operator sees, exports or saves is corrected — the GUI's full-resolution
view, Save As, Export, the roll's `frame*.tif`, the prescans in `rolls/`. The
views and exports are computed by `library.corrected(entry)`, with *today's*
correction code rather than whatever ran that day; a roll's `frame*.tif` and
`prescan*.tif` are corrected as they are scanned, by that day's code, and stay
as written. The infrared plane is corrected with the rest: the calibration
pass is asked for in RGB, but the device sends infrared lines in it too, so
every reference carries a channel 3 (all 1,911 on disk, 2026-10-09) and
`apply_shading` divides every channel its reference has. Only the headroom
dimming leaves infrared out. A pass's `calibration.report.corrected_channels`
names the planes divided.

That split is load-bearing in both directions. A corrected file cannot be
un-corrected, so storing one forecloses every later improvement on every scan
ever taken; and a raw file shown to a person is the uncorrected picture this
driver stopped delivering everywhere else. `library.save` takes raw pixels and
`corrections=` is how a caller admits it is handing over something else.

It drifted once and went unnoticed for a day: prescans were filed with a meta
built by hand in `session.py`, so 26 entries held corrected pixels while their
record said raw, and `reconstruct` called every one a changed decode — 26 false
alarms in the one check that exists to catch a real regression. Pass the meta
the scan returns, never a substitute. `tools/library.py migrate-raw` converts
legacy entries and is a dry run unless given `--write`.

What an entry holds, as of 2026-10-09: `scan.tif`, the raw bytes --
`raw.bin.gz`, or `raw.bin` in an entry the window filed with the device open
and has not compacted yet (below) -- `shading.npz`, `ccd_mask.bin`, a
`prescan.tif` where there was one, and `scan.json`. The record carries a
checksum for every file, every command the pass sent with what came back
(`extra.commands`; waits on image data are counted in `image_reads`, and a
refused command keeps its message), where its reference came from
(`extra.shading_origin`, whenever a reference was in force), the whole INQUIRY
reply, a hash of the driver's source, and for a roll entry its
`roll_membership` (roll, frame number, frame or prescan, its folder -- and
for a strip of a roll of strips, the strip and the frame's `roll_number`
across the roll; its `number` is always its place in its folder). A frame
entry's
`prescan.tif` is the corrected prescan and says so
(`prescan.corrections_applied`); every prescan a roll or a walk takes, and the
picture a hold or an aim replaced (tagged `before`), is also filed raw in an
entry of its own. A pass read in full that then failed, or a read given up
part way, is filed tagged `failed`, with `extra.failed` saying where, and
`make reconstruct` counts one whose bytes never decoded apart rather than as
a regression. A pass that failed with nothing to file -- no line arrived,
which is how a wedge looks -- leaves a small JSON in `failures/` beside the
entries, with every command it sent and what came back; `make verify` says
how many there are. Bytes `library.save` finds cannot be the picture beside
them (shape and length only, nothing decoded) are filed all the same and
recorded as `raw.disagrees`, which `verify` and `list` name. A directory
still holding `INCOMPLETE` was cut short while being written; the marker
says what the pass was, and `make verify` names it with that -- unless its
save still holds it locked, which is an entry being written now, said as a
note naming the process (below). Each calibration's own bytes are kept
too, because `shading.npz` is a reduction of them: `data.bin` and
`calibration.json` in the library, in `calibrations/<sha256 of data.bin>/`,
once however many entries it corrects, a failed calibration's lines
included -- Stefan's decision,
2026-10-09, so a library copied whole takes them with it. That hash is the
archive's id, and the cache's `shading.npz.json` names the archive by it and
by path, so a reused reference names it too. **Not every entry carries the
id**: one filed since 2026-09-28 whose reference names its calibration
records it as `extra.shading_origin.archive_sha256` beside the path; one filed
2026-09-24 to 28 names the path alone; one corrected by a cached reference
with no `shading.npz.json` names nothing. `library.calibration_of` finds all
three -- by id in the library, then by path, then by content -- and `make
verify` by id and path, and by content where the entry names no id; code
that wants the archive asks `calibration_of` rather than reading the id.
`calibration/` beside the cache holds the cache, and the archives of
calibrations taken before 2026-10-09, in `calibration/<UTC time>/`; `make
verify` notes, without failing, when an entry's archive is still there rather
than in the library, and `tools/library.py migrate-calibrations --write`
copies them in, never moving or deleting one. `tools/library.py calibrations`
reduces every archive, in the library and still beside the cache, again with
today's code, and `library.corrected(entry, rebuild=True)` corrects with that
reduction in place of the stored `shading.npz`.

**Nothing deletes an entry or a roll folder for good but `empty-trash`.** The
window's Delete, the roll browser's Delete and `duplicates --delete` move what
they take into `.trash/<UTC time>/` inside the library or the rolls folder, by
one rename each, with `trashed.json` beside it (`library.trash`); `tools/
library.py restore` brings it back, and only `empty-trash --write` -- a
command, run with no window open, never the window -- removes it. Stefan's
call, 2026-10-09: a slip, or a twin rule found wrong, costs a `restore`, and
the space stays used until emptied, which `verify`, the window's log and its
roll browser say. Two levels down and a dot name, so every `*/scan.json` glob
stays blind to it; anything new that walks a library or a rolls folder must
pass over dot folders too -- and reads a rolls folder through
`library.roll_folders`, never one level deep: a roll of strips keeps its
records a level further down, in each strip, and its strips in the trash
with them (below). The window's Delete marks a roll frame whose
entry goes first, in each `roll.json` it finds naming it as that frame's
entry -- every roll under the rolls folder and in its trash, the folder the
entry says it was filed for, the rolls the session is writing; a roll kept
anywhere else is not found -- with `entry_deleted` beside the entry's name,
which stays, never `entry: null`, which three readers take for a roll from
before entries were named and join to an earlier take. The frame counts as
not scanned while that entry is out of the library (`session.scanned_frames`,
the one reading of `done` for the window, its browser and
`tools/scan_roll.py`). `duplicates --delete` marks nothing: it never takes
an entry a roll under `--rolls` names, nor one holding raw bytes or a
calibration its twin lacks. Every take a frame was filed as is listed in its
record's `takes`, in `roll.json` and `survey.json`; the folder keeps only
the latest file. A roll Delete takes the passes kept in its `unfiled/` with
it: `verify` still fails for them in the trash, and `empty-trash` leaves
that delete alone unless given `--include-unfiled`.

**A roll folder is one film, its strips folders in it** (Stefan's call,
2026-10-10). `rolls/<roll>/strips.json` (`library.STRIPS_INDEX`) makes a
folder a roll of strips (`library.roll_kind`); each `strip-NN` in it is
exactly what a roll folder was -- survey.json, roll.json, approved.json, its
prescans and `frameNN.tif` by place on the strip -- plus a copy of its claim
(`"strip": {number, first}`) and each record's `roll_number`. Frame numbers
count across the roll, strip k's first one past the frames the strips
before it really had, and never move once given: given when a strip is
claimed (`session.claim`, after the seek, under the roll's lock), closed
when the next one is, a frame later found past a closed range numbered
after the roll's last. Labels and delivered names carry the number across
the roll (`Gold200-08`, `Gold200_frame08_...`), files inside a strip the
place. Every lock of anything inside a roll of strips is the roll folder's
(`library.lock_folder`). A folder without `strips.json` is a roll from
before strips -- all 103 on 2026-10-10 -- and is read exactly as it was;
nothing on disk is migrated. A strip deleted on its own goes into the one
rolls' trash as kind "strips", closed first if it was the open one
(`session.close_strip`; `library.trash` refuses it open), and comes back
into its own roll only. The delete names that roll by folder name and by
its index's `created` (`within`, `within_created`): a name is given again,
and another film's delete is matched to a roll by `library.
strip_delete_is_of`, never by name -- restore, the roll browser and
`plan_next` all ask it.

The window makes rolls of strips and nothing else: every walk and roll from
its Roll button is placed by one rule (`gui.roll_target`) -- the roll box's
roll's next strip, a strip of it the window has open, or a new roll -- and
never a second strip in a folder from before strips (a walk typed into one
goes to `<name>-2`); `tools/scan_roll.py` makes one only with `--strip`.
What the settings file keeps of a strip is keyed by `session.roll_key`
(`Gold200/strip-02`), so strip-02 of two rolls never meet, and a roll from
before strips by its bare name as always. The roll box is still not kept
across a restart; the roll of strips walked last is (`last_roll`), and only
ever offered back by the Roll panel's Continue. A strip shown from outside
the window's rolls (`--open-roll`) is refused everything that writes, in
words: its numbers are its roll's.

**Every file anyone relies on is written beside its name, synced to the disk,
and renamed in**, its folder synced after: entries and their records, the roll
manifests (each writer under a temporary name of its own), calibrations and
the cache, the settings, delivered copies, a walk's prescans, the probes'
outputs. One helper flushes (`library._fsync`, `F_FULLFSYNC` on macOS), and
the three replace helpers -- `library._replace`, `session._replace`,
`settings.save` -- each sync the folder. A power cut can otherwise leave a
name over a file of zeros, which for an uncompressed TIFF reads as a black
picture; a walk's prescans carry a checksum for exactly that
(`prescan_sha256`, `session.read_walk_prescan`). What a crash can still
leave, `make verify` names with what clears it (`library.leftovers`). Only a
scan that is not in the library fails it -- passes in a spool no running
program holds, passes the library refused and kept elsewhere (`unfiled/`,
`%TEMP%\rps7200-unfiled`, wherever `<library>/unfiled-elsewhere/` points;
each records `extra.unfiled_from`) -- and the rest is a note: plain
entries, a Delete or Duplicate that did not finish, a move into the trash or
an emptying cut short, an `approved.json` with no roll, a partial write.
Stefan's call, 2026-10-09. A Duplicate or a calibration kept whole whose
`INCOMPLETE` marker would not go is said as that: the marker is what to
delete, not the folder. The window logs one line of it as it opens, and one
of what the trashes hold; the tools print both before the device opens, and
nothing is filed, compacted or emptied on its own.

### Claude: always scan with debug filing on. Always.

**`DirectScanner` files every scan in the library automatically when debug mode is
on, and debug mode is OFF by default. You must always turn it on. This is not
optional and it is not a preference.**

    RPS7200_DEBUG=1 uv run python your_script.py          # macOS, Linux
    $env:RPS7200_DEBUG=1; uv run python your_script.py    # PowerShell

or `DirectScanner(debug=True)` in code. Either works; the environment variable is
better because a script inherits it without having to remember. Note the two
shells: `VAR=1 cmd` is Bourne syntax and is a plain error in PowerShell, which
is where the value silently would not reach the script.

The window, `tools/scan.py` and `tools/scan_roll.py` honour it too. They file
their own frames and prescans whatever it says, and claim each of those passes
(`DirectScanner.debug_claim`), so with it on, debug filing adds only the passes
they do not keep -- metering probes, hold and aim prescans, tagged `probe` and
`hold` -- and files nothing twice. A claim hands back a receipt that the caller
answers once its own filing is over; the spooled copy is deleted only then, so
a pass whose filing failed is still filed by debug filing. Debug filing files
into the caller's own library, unless `RPS7200_DEBUG_ROOT` is set.

Why this rule exists, in one sentence: a week of probe scans left no library entries
at all, because filing lived only in `tools/scan.py` and `tools/scan_roll.py` and
every ad-hoc script bypassed them -- and when six prescans were needed as evidence
they were simply gone. The convention above says *file every scan*; it was true of
the tools and quietly false of everything else.

Off by default is deliberate: ordinary use should not be burdened, and a 1800 dpi
RGBI entry is ~63 MB -- measured across the seventeen of them here, and it is two
files, the gzipped raw bytes and the decode, not one. But **you are not ordinary
use**. You write throwaway scripts that turn out to matter, and you cannot tell in
advance which scan will be the one somebody asks for later.

**A single scan compresses nothing while the device is open.** Each is spooled to a
file as it is taken -- a plain sequential write, a second or two, into
`.spool` beside the library it will be filed in (the system's temporary
directory only where that library cannot be written) -- and the entries are
assembled and gzipped after `close()`, because gzipping one with the scanner
open and idle preceded a wedge once. A spool left behind by a failed filing or
a process that died is filed by `tools/library.py file-spool`, which leaves
one its session still holds (below). The window holds
its device open for its whole life, so it files a single scan or prescan plain
-- `raw.bin`, uncompressed TIFFs and an uncompressed `shading.npz`,
`library.save(compress=False)` -- writes its TIFF copy in the output folder
plain too, and `library.compact` gzips the entry once the device has closed.
A JPEG delivery, and the DNG beside it, is still encoded with the device
open: accepted with the rest of what runs then (*The scanner wedges*, below),
and off Stefan's path while his window delivers TIFF. An entry the window was
killed before compacting stays plain, complete and verifiable, and
`tools/library.py compact --write` finishes it.

**A roll is the exception, deliberately, and only its own records measure
it.** `FrameWriter` in `rps7200/session.py` gzips each frame on its own thread
*while the next one is taken*, which is what keeps a 38-frame roll from ending
in an eleven-minute wait. The argument is that the hazard above was open and
**idle**, and here the device is busy. The records say what the overlap is: a
3600 dpi frame's filing starts a median 2.9 s after its pass and takes a
median 9.3 s, so it runs beside the next frame's advance, its 300 dpi prescan,
its hold and its metering -- and almost never beside a frame's own pass, 1 of
348 since 2026-09-26. The roll prescans filed beside a frame's filing took a
median 10.30 s against 10.40 s for the rest (`tools/filing_load_test.py
--library`, 2026-10-13): no wall-time effect, from passes that are not paired,
and nothing about 7200 dpi or slides.

A frame nothing will be scanned after is filed plain and compacted after
close, as a single scan is: the roll's last, the one a disk with no room for
the next frame makes the last -- asked before the frame is filed, counting it
-- one a Stop reaches before it is queued, a slide's 9 s merge included, and
anything the writer starts once no roll is running. The writer asks again
before the delivered copies, so a roll that ended while an entry gzipped
writes its `frameNN.tif` and output copy plain, and they stay so. What it
cannot see coming still leaves a tail: a frame already queued to compress
when the next one finds a blank, the strip's end or a failure gzips on with
the device open and idle -- about 0-10 s at 3600 dpi, tens of seconds at
7200 dpi or for a slide's three writes. Known, not closed.

`tools/filing_load_test.py` without `--library` is the controlled
measurement: identical passes on a quiet host and on one gzipping in the
background, paired round by round so drift between rounds cannot masquerade
as an effect, and called safe, unsafe or inconclusive against a stated line
-- 5% of a quiet pass unless `--limit` moves it, a line chosen rather than
measured. It times 300 dpi 8-bit passes, the ones filing really overlaps,
against an in-memory 32 MB gzip -- not the disk writes, syncs and reindex
real filing makes. No run of it is recorded. Its real-load and idle arms are
designed and not built (TODO.md); Stefan chose the records on every pass
first, 2026-10-13.

It is spooled rather than held in memory for a reason worth knowing: a 7200 dpi RGBI
frame is 570 MB of pixels and about as much again of raw bytes, so keeping a
seventeen-frame roll in RAM would want **19 GB**. Only paths and small metadata stay
resident.

**Programs do not write over each other: they lock** (`rps7200/locks.py`,
since 2026-10-09). The locks are OS locks on files in a folder of the user's
own -- `%LOCALAPPDATA%\rps7200\locks` on Windows -- never inside a library or
a roll folder, freed by the OS when a process dies however it dies, waited on
for half a second at most, never taken inside a pass, and every refusal names
its holder: program, pid, since when and which checkout. Stefan's call:

- **One window per library, rolls folder and settings file.** A second one
  sharing any of the three prints one line naming the first and exits 1, so
  `make run-demo` and `make run-sheet` refuse each other.
- **The library** is held shared by the window for its whole life, by
  `tools/scan.py`, `scan_roll.py` and `uniformity.py capture` from before the
  device opens until they exit, and by `DirectScanner.open` until `close()`
  -- the catch-all for probes and your own scripts, refused before the USB
  claim when the library is being rewritten. `compact --write`,
  `migrate-raw`/`migrate-direction --write`, `duplicates --delete` and
  `file-spool` take it exclusive and refuse, changing nothing, while anything
  else holds it: quit the window first. `verify` and `list` say who holds it.
- **A roll folder** is held by the session from before its seek until the
  session closes, by `scan_roll.py` and `roll_registration_walk.py` from
  before the device opens, and by the window's Rename, Delete, Duplicate and
  `approved.json`; one shown -- the open sheet, a demo window's real walk,
  `scan_roll --approved` while it reads -- is held shared against a Rename or
  Delete elsewhere.
- **A save holds its own `INCOMPLETE` marker** while it writes, so `verify`
  tells "being written now" from a save that stopped, per save and never per
  process.

Locks only exclude programs that take them: the worktrees on older commits
take none, so rebase one onto batch 3 before running it against the shared
library or rolls. `RPS7200_LOCKS` moves the lock folder for the tests; moved
to get past a refusal, it lets two programs write over each other again. A
refusal from a process that is hung rather than gone -- a python left
behind by a killed window -- holds until that process is ended; the refusal
gives its pid.

**Regenerate the three comparison files after any significant change** to the
scan or correction path, in the repo root, and send them:

    1_nothing_done.tif   2_corrected.tif   3_corrected_inverted.tif

`uv run python tools/make_comparison.py <entry id or path>` writes them from a
library entry, through `export.write` like every delivered file: `1_` is the
raw decode (`library.load`), `2_` is `library.corrected(entry)` -- what Save As
delivers -- and `3_` is its inversion. An entry whose correction state is not
"applied" is refused, because the pair would not show what the code does.

Stefan judges by eye and his read is authoritative. Several times a metric has
said "corrected" where he could see lines.

## The demo is the real software with different inputs

**`--demo` may change what the software is fed. It may not change what the
software does.** `DemoScanner` stands where `DirectScanner` stands, injected at
`session._open_scanner`, and everything above that seam -- the window,
`ScanSession`, `FrameWriter`, `library.save` -- runs unmodified. There is no
`if demo:` in the scan path and none is to be added.

Two rules follow, and both are checkable:

- **A number, cap, constant or decision the stand-in needs is taken from
  `DirectScanner`, never retyped.** `param_for_units` is a `@staticmethod` for
  exactly this reason. A retyped constant is a second home, and the two drift.
- **A refusal belongs in the stand-in's answers, not in a control the window
  disables.** If the demo must say something different -- no film in the
  transport, no scanner on the bus -- let the backend raise and let the
  existing failed-job path show it. Greying a button bypasses the code the
  demo exists to exercise.

Why. The demo is how this driver is judged when the scanner is off, so one
that diverges does not fail loudly -- it reports something plausible and wrong,
and the fix then asked for damages the real path. It has happened twice in one
day. `nudge` was retyped into `demo.py` and kept a cap of `param 8` and a
1.57-unit ramp after the driver moved to 87 and 1.84: a frame set 38 units out
held in one command on the hardware and came back `not_converged` in the demo,
which reads as a weak hold loop and was a stale copy. And `--look-only` greyed
the sheet's scan button, so the demo built to show the sheet-to-roll path never
ran `on_scan_chosen` -- the sole writer of `approved.json` and the sheet's only
way to submit a `Roll`.

The shape a demo pass comes back in follows the same rules. A stored picture at
the resolution asked keeps its own shape; otherwise it is the library's, else
the device's measured one in `framing.DEVICE_PASS_SHAPES` -- never a ratio of
the dpi, which put a 600 dpi demo walk at 856 columns, through the frame-edge
reader the device's 860 never gets past. A resolution none of them sizes is
refused by the stand-in where the driver sends MODE SELECT, through the
failed-job path. The 7200 dpi row is documented, not measured.

A stored picture is the film at the device's **base exposure**, and a pass
takes it by the exposure it is asked for over that base -- about the source's
own dark, clipped at the rail, with blue's floor, gain and the RGBI headroom
from `DirectScanner` -- recorded as `demo_fit["exposure"]`. At the default
exposure, unmetered, a pass is still the stored bytes; a metered one is not,
and the tour replays `demo_fit["exposure"]` before it calls a pass bit-true.

`make run-demo` and `make run-sheet` are the exercises. Anything they cannot
reach is untested with no device on the bus.

## Windows open over their parent, and have a smallest size

Stefan, 2026-12-05: a window "opens somewhere weird", the main window and the
contact sheet "can be made so small that you cannot see them", and made
small, "some options disappear". `tools/windowing.py` is the one place the
rules live; its arithmetic is plain functions on rectangles
(`tests/test_windowing.py`, no screen), and the windows are checked in
`tests/test_gui.py` ("where windows open", "the smallest a window may be").

- **A window opens in the middle of the window it came from, wholly on the
  screen that window is on.** Every `Toplevel` ends its construction with
  `windowing.open_over(top, parent, size=...)`: give `size` where it has one,
  before anything lays it out, or Tk maps it where the window manager likes
  first. The two are centred by what each covers, title bar included
  (`windowing.framed`): by the client areas alone a window sat half a title
  bar, 14 pixels, low. One that grows after it is opened -- the contact sheet,
  to what its pictures ask -- is put in the middle again at the size it ends
  with (`_fit_window(centre=True)`, once, as it is built: a window the operator
  has moved is only ever kept on the screen). One larger than its parent lines
  up with the parent's top left corner
  and is then kept on the screen; a parent on a display Tk cannot measure
  (macOS reports the main one only) is not second-guessed. The calibration
  question used to clamp its position to 0, which on a second monitor to the
  left of or above the main one is the corner of *the other screen*; that was
  not reproduced here (one display), so the rule is what was built, not a
  confirmed cause.
- **Dialogs are `windowing.messagebox`, `filedialog` and `simpledialog`**
  (what `tools/gui.py` calls them), never `tkinter.messagebox` directly: they
  open over the window in use (`working_window`, the one with the keyboard)
  unless the call names a `parent`. They are singletons in a module that is
  *imported*, not one per copy of `tools/gui.py`, because the tests load that
  file more than once (`load_tool`) and a test that replaces
  `messagebox.showinfo` has to replace the one the window it drives calls --
  the first version did not, and a real macOS dialog opened and hung the suite.
- **Every window has a smallest size**, `windowing.keep_whole(top, wrapped)`
  once it is built and again whenever what it holds changes size: as wide as
  its widest row that cannot wrap, then as tall as its controls need at that
  width, never more than `USABLE` (85%) of the screen's height -- a window
  manager holds a window to what its menu bar and dock leave, 774 of 900
  pixels here, so a sheet that asked for 816 was given 774. A sentence that
  sits in a window is added to its `Wrapped` (`add(label, pad=..., var=...)`)
  so it wraps to the width the window has; **`var=` names its `StringVar`**,
  and the smallest height follows the text, because the frame position
  window's reading is one line or three -- measured again once the text has
  stopped changing (`Wrapped.SETTLE_MS`, 200 ms) and not for a write of the
  text it already holds, because working a size out is two layouts of the
  whole window (0.2-0.3 s on the sheet) and done on every step of a slider the
  sheet's count made it stutter; **that count is therefore not given `var=`**.
  **A window is measured once it has been laid out the first time**
  (`Wrapped.keep_whole_soon`, at the end of a constructor), not as it is
  built: measured at once, a new window is laid out for the first time by
  the measuring and twice over, and the shortcuts' 250 widgets took 2.8 s to
  open where they take 1.25 s (cold, measured both ways). The sheet is the
  exception, measured at once in `_fit_window`, because it grows to what it
  asks and reads the sizes straight away. A window that cannot be resized -- the calibration question,
  Duplicate's dialog and the filing notice are `resizable(False, False)` --
  has no smallest size to keep. A scrolled canvas asks for its inner
  frame's width (`follow_width`); left alone it asks 378 whatever it holds,
  and the window's smallest size never saw the table in it. **Measure with the
  labels held** (`Wrapped.measuring`): a window that has just been given a
  size gets its resize delivered *inside* `update_idletasks`, which wrapped the
  labels to the window's width mid-measurement and made the answer that width.
- **What must stay is packed from the bottom, ahead of what gives way**
  (`side="bottom"`, `before=body`): packed last, the buttons were the first
  thing a short window lost. The table, the list, the picture and the log are
  what is cut short.
- **The main window's panes** have a least each (`windowing.PaneLimits`, the
  `_left_least` ... `_bottom_least` of `ScannerGui`), held on every drag, on
  release and on every resize -- a `ttk.PanedWindow` has no minimum of its own
  and shares a shrinking window out by weight down to nothing -- and on the
  sashes restored from the settings file. The window's `minsize` follows from
  them (`_refit_minimum`), never less than the old 900 x 600. The control
  column is as wide as its controls ask: 335 pixels on this Mac where its
  canvas asked for 262, which cut the right of every row off. The pointer's
  readout is at the right of the caption's line and the caption wraps to what
  it leaves (`_wrap_caption`): packed unwrapped beside it, the end of every
  long caption was cut off. The caption's height is part of the picture's
  pane's least, and the window's smallest follows it (`_notes_changed`); the
  pane itself is held by `PaneLimits` when its contents ask for another size.
- **Windows draws a border on three sides** that a position counts and a size
  does not: 8, 31 and 8 pixels at 96 dpi (`windowing.BORDERS`, measured on a
  CI runner). Counting only the title bar put every window 8 pixels right of
  the middle. A popup of a withdrawn window stays hidden there and on X11,
  where macOS shows it, so a test that measures one shows the main window
  first (`_showing`).
- **Sizes are measured on macOS only**, a 1440 x 900 screen at Tk scaling
  1.33. The figures above (774, 335, the minimum sizes) are that display's;
  the rules are content-based so they move with another. The window tests run
  on all three platforms in CI when asked (`window_tests`, under Testing), on
  a 1920 x 1080 screen with nobody looking; a Windows or Linux desktop is
  untried (TODO.md). The workflow has to enlarge the Windows and macOS
  runners' screens from 1024 x 768, and a test that needs a desktop-sized one
  uses the `desktop` fixture, which skips below 1280 x 800.

## Measuring

**Measure the file you delivered, never a recomputation of it.** A whole round
was lost to analysing a recomputed array that was clean while the shipped file
had a 40-column colour ramp — the artefact was in the write path, which the
recomputation skipped.

**Use signed, channel-relative deviation to find coloured lines.** `np.abs`
hides a violet/green pair, and per-channel maxima cannot express "this channel
departs from the others". A magnitude metric is also dominated by picture
content: the same metric read 96-169% on a frame with hard vertical edges and
2% on a flat one, and neither meant anything.

**Separate sensor from picture with the library, not with a threshold.** A
sensor defect sits at a fixed sensor column across *different film positions*;
picture content does not. Two entries from different frames settle it.

The metrics themselves -- dark masks, relative noise, the random/fixed split from
a repeat pair, the ceiling that split implies, pass agreement in sigma, colour-
opposed column deviation -- are in the **`measure-scan-quality` skill**, with the
measurement that discredited each alternative. Invoke it before measuring
anything. It has twice caught a reading that a single pass got backwards.

## Do not use millimetres for transport distances

**Millimetres are prohibited.** Stefan's instruction, 2026-09-21, and it is a
rule rather than a preference: express every sub-frame distance in **units of
the adjustment parameter**, the `param` byte of `SLIDE <action> <param> 00 04`.

One unit is the distance one increment of `param` adds. A command travels
`param + 1.84` units, the second term being a ramp paid once per command rather
than per unit -- which is why ten small commands travel 2.40x as far as one
large one for the same param total. It is real and measured: three legs of
equal param total over ten, five and one commands, corroborated by a ladder
that got 1.948 with one estimator and repeats per rung. The 1.57 this file
carried until 2026-09-22 is ruled out.

The reason is not tidiness. The transport has never moved a millimetre in its
life; it executes commands with a parameter, and every millimetre in this code
is a conversion away from what the hardware did. Those conversions have hidden
two mistakes in one day: a delivery ratio computed against a magnitude rather
than a signed distance, and a resampling scale error that made a good roll look
badly adjusted. A number held in the hardware's own unit cannot acquire either.

For reference, what the code holds today, converted: the aperture is **345.2**
units, the smallest possible move (`param 1`) is **2.84**, the largest single
correction (`param 87`) is **88.8**, and one prescan pixel at 300 dpi is
**0.80** -- so the picture resolves finer than the transport can move.

`param 0` is accepted and does nothing, measured 2026-09-22, so there is
nothing below `param 1`.

**Stored in units too, since 2026-10-13** (Stefan's call: store units, read
both). Every position, hold and aim a record keeps is `*_units` --
`approved.json`'s `offset_units`, a hold's `target_units` and
`final_units`, an aim's `decision_units`, `registration`'s
`offset_units` -- and the API takes units (`DirectScanner.nudge_units`,
`param_for_units`, `session.Move(units=)`, `Approved(offset_units=)`,
`plan_nudges(units=)`, `framing.hold_plan(target_units=, looks=)`,
keyword-only so a number passed by place fails). A file from before holds
`*_mm`, and is read through `framing.units_of` and never rewritten. The
formatters are `protocol.say` and `say_step`; the millimetre ones are gone.
Nothing sent to the scanner changed: `param_for_units` and the planner round
through the expression the millimetre code used, `tools/verify_protocol.py`
still counts its returns with each stage's own figures, and the tests hold
every param to b0b546a. A worktree from before reads only `offset_mm`, so it
holds a units-only `approved.json` at 0 -- rebase it before pointing it at a
roll decided since. And a branch from before that calls any of these needs
checking, because each kept its name and its place and takes or returns
units now, so an old call runs, 9.46 times off: `gui.snap_offset`,
`step_offset` and `frame_overhang`; `framing.strip_offsets`,
`propose_offsets` and `combine`; `frame_edges.propose_centred` and
`read_frame`.

There are two scales of unit, 0.2% apart, and both are named.
**The hold's**, `framing.APERTURE_UNITS` (345.2 across the aperture), is a
millimetre of the aperture over `protocol.MM_PER_UNIT`: what `measure_shift`
measures, a hold moves by and every stored offset is in. **The reader's**,
`framing.COLUMNS_PER_UNIT` (344.5 across 428 columns), is what the
frame-edge geometry was measured on (`FRAME_WIDTH_UNITS`, `PITCH_UNITS`). A
reader distance crosses to the hold through columns,
`framing.reader_columns_to_hold_units`: the 350.6-unit frame is 351.3 hold
units, and taking one number for the other moves a centred frame by the
difference.

## Calibrate with the film loaded

**CyberView does everything with the film in the transport**, calibration included.
The README used to say to power on with nothing loaded; that came from reading "the
light path is clear across the calibration frame" as "the transport is empty". The
calibration frame is `(0, 3431, 10343, 6888)`, the lower part of the transport, which
the film does not cover -- so the sensor is measured, not the film, with the strip
still in. Calibrating an empty transport is a state the vendor never creates, and
doing it once preceded a wedge.

`READ_STATE` is not a substitute for asking. Byte 6's `0x40` "media present" bit
once tracked the film here -- `0x0d` empty, `0x4d` loaded, one variable changed --
but it is clear throughout the vendor's power-on capture and has read clear with
film demonstrably loaded, so a set bit there is evidence and a clear one is not.
The flag the driver reads now is byte 8, inverted -- 1 empty, 0 loaded
(`State.media_loaded` is its negation) -- also measured with one variable
changed; the captures cannot corroborate it, because every one of them was taken
with film in. Neither is a view of the transport. Only Stefan can see the
transport. Ask him.

So the tools ask too. `tools/scan.py` and `tools/scan_roll.py` will not start a
calibration until told the film is in: they ask at a terminal, and refuse where
nobody can answer -- a run in the background -- unless given `--film-loaded`.
Pass it only once Stefan has said so. A calibration logs and records what
byte 8 said (`media_loaded` in `calibration.json`), and does not refuse on it.

## Ask before driving the scanner

**Presence is not permission.** Finding the device on the bus says only that it
is plugged in — not that it is warm, not that the transport holds what you
think, and not that now is a good moment. Confirm with Stefan before a scan,
a calibration or anything else that moves the mechanism, especially after a
gap. A scan costs minutes of his hardware; a wedge costs a power cycle.

Checking `inquiry()` or `read_state()` to answer "is it there" is fine. Going
straight from that into a capture is not.

Say what the run will cost in time and what it is for, then wait. If the
transport's contents matter to the result — an empty transport for a ladder
check, film loaded for a real scan — ask rather than assume, because only he
can see it.

## Drive the scanner through this software, not around it

**The point of this project is that the software talks correctly to the
scanner.** Not that the scanner can be talked to. A script that reaches past
`ScanSession`, the GUI and `tools/` to send commands itself is testing the
script, and the script is not what anyone is going to use.

So: use the function the software already has. Want the film moved back? The
GUI has a prev-slide button. Want a roll walked? `tools/scan_roll.py --dry-run`
walks one. Want a frame held at a position? `_hold_to_approved` does that.
If the established path is wrong, **fix the established path** — that is the
work — and if it needs a probe to diagnose it, the probe exists to explain a
failure in the real path, never to replace it.

Why this rule exists. An investigation into the transport concluded that
`SLIDE_PREV` was dead: a hand-written probe sent it from the end of a strip,
watched `READ_STATE` for 45 s, saw nothing, and the finding went into a commit
message as "SLIDE_PREV is not usable from here". Stefan then opened the GUI,
pressed prev slide, and the film moved. The command was fine. What had been
measured was the probe.

That is the cheap version of the failure. The expensive version is the same
mistake landing the other way — a probe that works where the real path does
not, and a bug that ships because nothing ever exercised the code an operator
runs.

Two things follow:

- **A finding from a bypass path is provisional** until the same thing is seen
  through `tools/` or the window. Say which one produced it.
- **Prefer extending a tool to writing a new one.** `tools/scan.py`,
  `tools/scan_roll.py` and the GUI are where scanner behaviour belongs; a new
  `tools/*_probe.py` needs a reason that is not "it was quicker".

Offline analysis is exempt and always welcome: anything that reads stored
library entries and re-derives a number touches no device and is the preferred
way to answer a question at all.

## The scanner wedges

It needs a power cycle afterwards, so avoid these:

- **Background any scan sequence over ~8 minutes.** The harness kills a
  foreground command at 10 minutes, and a killed read is an abandoned read --
  the hazard below. Asking for a longer timeout does not help: the value is
  clamped silently, so a 14-minute run dies at 10 with no warning. That is how
  one wedge here happened, and it cost the whole run as well as a power cycle.
  Estimate first, from the medians across the library rather than from memory:
  RGB is about 22 s a pass at 300 dpi, 32 s at 600, 72 s at 900, 85 s at 1800,
  138 s at 3600 and 314 s at 7200. An RGBI pass with infrared **tied to the
  resolution**, which is the default, costs `7.5 s + 59.9 ms/line` in all -- not
  on top of the RGB figure: about 25 s at 300 dpi, 110 s at 1800, 214 s at 3600.
  Untied -- `--no-fast-ir` -- it costs a flat ~220 s whatever was asked for, so
  a low-resolution IR pass is the one that surprises you. `tools/scan.py`,
  `tools/scan_roll.py` and the probes print their own estimate before they
  open the device, calibration included, and say when a run should be
  backgrounded. The estimate is `session.estimate_seconds`, a fit that sits at
  or below these medians, so the warning is judged on its slow end -- a pass at
  162/85 of it and the lamp from cold (`session.say_estimate`). A roll's sum is
  `session.roll_seconds`, the window's and its sheet's as well as
  `tools/scan_roll.py`'s: the tool's takes no colour pass and costs every hold
  at its cap, and its printout is pinned byte for byte in
  `tests/test_scan_roll_tool.py`, because the warning is judged on it. Change
  the sum, and that pin says whether the warning moved.

  Budget above the median, not at it. Scan time tracks `sum(exposure)` as well as
  line count, so a dense frame runs longer than a thin one at the same dpi: the
  1800 dpi RGB entries here span 36-162 s around that 85 s median.
- **Never abandon a read mid-scan.** An *untied* infrared pass holds the device
  busy for its own ~220 s however few lines were asked for, which is why a
  low-resolution IR pass once expired a 60 s timeout and wedged it -- that
  happened before infrared could be tied to the resolution, and `--no-fast-ir`
  still reaches it. The read of an untied pass now waits
  `DirectScanner.UNTIED_INFRARED_IDLE_S` for data -- the 227 s top of the
  measured range plus a minute -- where every other pass gives up after
  `READ_IDLE_S`, 120 s. 212 s survives beside them as `INFRARED_FLOOR_S`, the
  conservative end of the range; it is not what a pass costs.

  A pass or a calibration that stops before its last line is in -- a timeout, a
  refused read, Ctrl-C -- sets `DirectScanner.suspect`, and from then on the
  session refuses everything that would drive the device (`DeviceSuspect`);
  status queries still go through. The recovery is a power cycle and a new
  session. A SCAN whose answer never came marks it too. Ctrl-C in
  `tools/scan.py` finishes the pass in flight -- or the calibration, or a
  metering probe -- and starts no other; in `tools/scan_roll.py` it finishes
  the frame in flight, prescan, metering and scan, and stops there; a second
  one aborts. The probes, `tools/uniformity.py capture` and
  `tools/filing_load_test.py` defer it the same way, and
  `tools/verify_protocol.py` between stages. The filing after a stop runs
  under a deferral of its own. SIGTERM (and SIGBREAK on Windows) is taken the
  same way, and in the window too (`DeferredInterrupt`), where it means Quit's
  "stop after what is in flight". The terminal closing only ever asks, and
  under `nohup` is not taken at all. A single scan's metering asks its stop
  before each probe (`auto_exposure`'s `should_stop`), so the window's Stop
  and Escape during a Scan, like Ctrl-C in `tools/scan.py`, start no further
  probe and no pass; a roll asks only before each frame and each advance,
  so a stop during a frame's prescan, hold or metering still finishes that
  frame's probes and its pass. Quit's
  stop -- Quit's Yes, Ctrl-C, SIGTERM, a closed console -- is the session's
  halt (`ScanSession.halt`): never cleared, asked again immediately before
  every job's first command, so a job handed over a moment before it never
  starts a pass, and none starts after.

  **Closing the console on Windows is none of these, and cannot be
  deferred.** It raises CTRL_CLOSE_EVENT, which the C runtime hands to the
  SIGBREAK handler and returns from at once -- before Python has run that
  handler, measured 2026-10-09 -- and Windows ends every process attached
  to that console: at once, or about 5 s later however the close is held
  -- 5.0-5.5 s, measured the same day -- so a pass in flight is abandoned
  whatever the code does. So on Windows `make run`, `run-demo` and
  `run-sheet` start the window apart from their console
  (`tasks.start_apart`: a console of its own that has no window) and
  return once it has run 5 s without ending -- one that ends sooner has
  its log shown there. What it prints goes to `logs/window-<UTC time>.log`,
  `demo/logs/` for the demo targets, and the path is printed: the raw
  streams, beside the window's own account, which every window keeps however
  it was started -- its log pane, line by line with the UTC time, a header,
  each job's start and end, tracebacks and warnings, in
  `logs/pane-<UTC start>.log` (`console.KeptLog`). Closing the
  console then touches nothing, and Ctrl-C there reaches nothing: Quit is
  in the window. Where the terminal holds what it runs in a job that will
  not let the window leave, the window is started inside it, and closing
  the terminal may still end it; that is said in place of the assurance.
  Started from a console directly -- `uv run python tools/gui.py` -- the
  window takes the close as Quit's "stop after what is in flight", even
  after Quit was told to let the queue finish (`ConsoleClose`): the
  session is halted from Windows' own thread at once, not a Tk tick later,
  so a job handed over and not begun never starts, the job in hand stops
  at its next safe point -- a roll after its frame, a scan before its next
  metering probe or pass -- and a single Scan of a slide does not start its
  RGB pass after its RGBI pass: that one is filed alone, tagged `infrared
  pass`, with no copy (`ScanSession._without_colour`). A slide roll still
  takes each frame's (`TODO.md`, Known problems). That puts away an
  idle window's sheet and settings and never finishes a pass. The close is
  written, with its UTC time, to `logs/console-closed.log` (`demo/logs/`
  under `--demo`), and the pane's lines are already in its pane log: the
  console and the window go with the process. The
  tools get neither: closing the console a scan runs in still ends it
  mid-read. `tests/test_console_close.py` repeats the measurements,
  opt-in (`RPS7200_CONSOLE_CLOSE=1`, about a minute, hidden consoles and
  the demo window, no scanner).
- **Do not hold the session open through heavy local work** where it can be
  helped. The rule rests on one incident: on 2026-08-28 the device went
  unresponsive straight after a 140 MB entry was gzipped with it open and
  idle -- "not proven to be the cause", the commit says (33d85f7), in a
  session that wedged on a read abandoned at 60 s as well. Between jobs
  nothing is sent: every query of the device runs on the scanner thread
  inside a job, and there is no timer or poll. Closing is not silent either:
  `Transport.close` releases the interface first, which libusb documents as
  a standard SET_INTERFACE request, unmeasured on WinUSB -- so open and idle
  is not shown to look like closed to the scanner. What runs with the device
  open today, accepted until a measurement says otherwise (Stefan,
  2026-10-13):
  - after every pass, on the scanner thread: its decode and flat-field, 2-3 s
    at 3600 dpi, and with debug filing on its plain spool, some 284 MB at
    3600 dpi RGBI;
  - a slide's merge of its two passes, about 9 s, on the scanner thread;
  - a single scan's or prescan's filing, plain but with a sha256 and an fsync
    of every file and a reindex, and its copy -- a plain TIFF, or a JPEG and
    the DNG beside it;
  - a roll's frames gzipping beside the next frame (above), and the tail a
    roll that ends unforeseen leaves;
  - the window's Save As, Save all and Export, which correct each pass again
    -- a slide merged again -- and deflate it, idle or beside any pass, a
    frame's own included: some 5 minutes for a 38-frame 3600 dpi roll, 12-15
    for slides; its full-resolution view, a few seconds a pass; and
    Duplicate, up to 2.5 GB here with an fsync per file, refused during a job
    and modal, so beside an idle device only;
  - and outside this program, the iCloud client reading and uploading every
    file delivered into an output folder in iCloud Drive.

  Every pass records what of this ran beside it -- `extra.host_load`, seconds
  by kind, `{}` for none, stamped by the writer and the window's threads and
  read once after the last READ (`rps7200/hostload.py`) -- and how the host
  paced its reads: `host_gap_max_s`, `host_gap_p99_s` and
  `in_transfer_max_s` in `extra.commands.image_reads` (`_ReadPacing`, which
  can never raise into a read). `tools/filing_load_test.py --library`
  reports both, opening no device. Still unmeasured: the idle state itself,
  7200 dpi, slides, and the window's deliveries beside a big pass. Designs
  for refusing them during a job, writing them plain or releasing the
  scanner around them are in TODO.md, to be built only on a measurement.
- No IEEE1284 RESET, and no `STOP SCAN` — the vendor sends neither, and both
  leave the device unresponsive.
- **Never send `SET_SCAN_HEAD` (0xD2).** It drives a mechanism with a step count
  whose unit is unknown, and it reports *nothing*: no error, no sense condition,
  and not one byte of `READ_STATE` changes, at any step count. 10 and 100 steps
  looked like a clean no-op. 1000 turned the gears audibly and needed a power
  cycle. The silence is the trap — there is no feedback that says stop, so a
  step count cannot be calibrated by escalating it.

  It is defined in the SANE `pieusb` backend (`sanei_pieusb_cmd_set_scan_head`,
  modes 4 and 5: `00 00 hi lo` forward, `01 00 hi lo` backward) but that backend
  never calls those modes, refuses mode 2 as "unreliable, possibly dangerous",
  and uses mode 1 only beside `STOP SCAN`. CyberView sends it zero times in
  3,955 commands across all six captures. Nothing has ever driven this command
  successfully; it is not an untested feature, it is a known hazard.

  The film transport is `SLIDE` (0xD1) and is unrelated to this. Whole-frame
  `SLIDE_NEXT`/`SLIDE_PREV` are measured and safe.

## Facts that are easy to get wrong

- The scanner **never applies its own shading correction**; it hands back a
  reference and the host divides. See `docs/shading-calibration-plan.md`.
- `SET GAIN OFFSET` does **not** persist across a scan sequence. Exposure has
  to go through each scan's `exposure_scale`.
- Meter in **RGB only, two rounds** — the vendor's sequence, plus one further
  round only when a channel came back clipped, because there the correction is
  a retreat rather than a measurement. Blue returns several times brighter in
  RGBI at the same exposure, which is handled by metering blue lower
  (`blue_rgbi_headroom(film)`), not by probing in IR.

  The old reason for that -- "an infrared probe costs the 212 s floor per round"
  -- has mostly gone: a probe would be tied to the resolution like any other
  pass, so at 300 dpi it costs about 25 s against RGB's 22 s. The rule stands on
  the two arguments that were always the real ones. It is the vendor's sequence,
  and blue's ratio is a *known divisor* rather than something a probe has to
  rediscover, so an IR round would spend a pass to learn a constant.
- **How much brighter blue comes back in RGBI depends on the film**, by a
  factor of four: measured 4.98-5.02 on colour negative, ~9.6 on black and
  white, and 17.7-20.4 on a slide (expired, blue; 2026-10-03). One constant for
  all films put 34% of a B&W scan's blue channel at the rail, and the "safe" 11
  that unmeasured films then shared put 27% of the slide's there. Unmeasured
  films take the safe end, which has to stay past the largest value anyone has
  measured. See `BLUE_RGBI_HEADROOM`.
- **A slide scanned with infrared from the window is two passes and two
  entries.** At ~20x, not even blue's exposure floor and lowest gain together
  keep a bright slide's sky off the rail in RGBI, and the clipping drew lines;
  an RGB pass of the same slide had neither. So each such frame takes an RGB
  pass straight after its RGBI one (`DirectScanner.wants_colour_pass`), and
  the delivered picture is the RGB pass's colour with the RGBI pass's
  infrared registered onto it (`rps7200.merge`). **The passes are not one
  shift apart**: 1-3 px when both read top-down, 21-31 px when one read
  bottom-up, and the carriage steps by up to 1.3 px within 64-128 rows. One
  affine map refused 9 of 12 slides on 2026-10-03 for it. The map is row
  bands plus a fine y correction every 32 rows; on those twelve it leaves
  0.06-0.10 px, judged on tiles the fit never saw. The RGB pass's entry is
  the frame, and keeps the map; the RGBI pass's is tagged
  `infrared pass`, and `library.corrected` finds it again by their shared
  `infrared_pair` id. Negatives and `tools/scan_roll.py` keep one pass. A
  single scan whose console closed during its RGBI pass takes no RGB pass,
  Windows ending the process about 5 s on: the RGBI pass is filed alone, an
  `infrared pass` with no copy delivered. Every other stop still takes it.
- **Infrared does nothing for traditional black and white.** Silver-halide
  grain is opaque to IR, so the plane comes back holding the picture rather
  than the dust -- measured at +0.97 correlation with green -- and the pass is
  still paid for: about 110 s at 1800 dpi tied to the resolution, ~220 s untied.
  Chromogenic (C-41) B&W is the exception.
- **`SLIDE param 0` is accepted and does nothing.** Measured 2026-09-22, five
  sends, 0.00 px every time at correlation 336 where a real move scores 166-284
  — the signature of an unchanged image, not of a failed measurement. No error,
  no sense, frame counter untouched. So the per-command cost is a motion ramp
  rather than a fixed step offset, and **`param 1` (2.84 units) is the finest
  move the transport can make** — there is no rung below it and the correction
  deadband cannot be lowered. Don't spend the question again; see
  `docs/protocol.md` §5 and `verify_protocol.py` stage 14.
- **A sub-frame move stays on the strip.** `SLIDE 00/01` moves the film
  without touching the frame counter, and nothing undoes it: it survives every
  whole-frame advance and the walk's rewind to frame 1. So a roll's frame
  arrives where the frame before it was left, less the walk's own aim at this
  frame, and the first one at the sum of the walk's aims made after its
  reference -- 254 of 262 held frames since 2026-09-22 within 3.5 units of
  that (`tools/roll_registration_study.py --replay`). The hold therefore takes each frame from wherever it arrived:
  it moves on any residual it can measure, reverses at most once, and stops
  after three moves (`framing.hold_plan`). It used to refuse anything past the
  frame's own target plus 18.9 units, with no move at all, and three such
  frames switched holding off: of 156 delivered frames audited, 13 sat 3-50
  units off their sheet position that way, and 4 more because a true match
  was refused -- the search reach and the off-axis gate are re-fitted since
  (`SEARCH_UNITS` 104.1, `MAX_DY_PX` 3). And a look is believed on the part both
  pictures show (`framing.match_against`, since 2026-10-06): scored on the
  whole pictures, three frames of a black and white strip were measured right
  and refused at 27.5-50.3 -- grain, and a frame far out showing film its
  reference never saw -- and scanned up to 84 units off. Holding now goes off only
  for a transport fault -- a wrong-way move, or three frames whose moves the
  film did not follow -- and a frame that cannot be placed is scanned and
  marked. The real scan lands where its last check prescan was (156 of 156
  within 0.38 units), so the check is the delivered position. Twice an
  advance landed about 45 units short on a slide roll after a sub-frame move
  -- one perforation, 4.75 mm -- and the hold corrects that like any arrival.
- Exposure is a **16-bit timer**; past 65535 it wraps and the pass comes out
  darker, not brighter.
- **Black and white stops green at 62000 counts and blue at 55600**
  (`BW_EXPOSURE_CAP`), not at the timer's 65535. A 3600 dpi B&W pass took
  164 s with green + blue up to 117.7k and 308-468 s from 123.9k (41 passes,
  2026-10-04) for a few percent more exposure; 62000 on both still took
  308 s. Red at 65535 never slowed one. Dense B&W film still runs red out at x6.82, so its curve sits
  lower in the window's histogram -- that is the timer, not a fault.
- **Some passes are read bottom-up, and the pass itself says so.** A pass's
  MODE SELECT byte 14 bit 0 leaves the carriage at the far end, and the
  *next* pass -- whatever its own bit -- may then read upward. On RGBI rolls
  38 of 114 frame prescans came back that way, sometimes every other frame.
  When the carriage goes home in between is not known, so **never infer the
  direction from the command sequence**: the start of a roll, the end of one
  and the pass after a calibration can each go either way.
  - **The evidence is in the line tags.** A pass starting with R and ending
    with B was read top-down; one starting with B and ending with R was read
    bottom-up.
  - `DirectScanner.decode_index` turns a bottom-up pass upright, from the
    direction `rps7200/direction.py` reads in the tags. Every library entry
    records `scan.read_direction`, and `prescan.read_direction` for a frame's
    stored prescan.
  - **Only rows ever reverse, never columns**, so transport direction, frame
    edges and holds are unaffected.
  - READ STATE byte 6 bit 7 predicted it 80/80 in the vendor captures. It is
    recorded as `carriage_state` and acted on by nothing.
  - `ScanSession._note_reversal` never turns a pass whose own lines decided
    its direction. See `docs/byte14-plan.md`.
- **The gain field is a digital multiplier; upwards it buys nothing.**
  Measured 2026-09-10 on a blue ladder 21→39: signal ×1.484, random noise
  ×1.476, a shortfall of 0.53% where an analog gain would have given ~4%.
  Blue's rail limit in RGB cannot be lifted this way — scan RGBI, where blue is
  ~5× more sensitive. See `docs/analog-gain-plan.md`.
  **Downwards it is the only lever left**, because blue's exposure has a floor:
  the scanner gives blue no less than ~3100 counts (`BLUE_EXPOSURE_FLOOR`) and
  takes a smaller number without a word. A blue slide scanned RGBI wanted
  ~1450 and put a third of its blue at the rail; lowering blue's gain 21→1
  (`BLUE_GAIN_RESPONSE`: ×0.729) took it to 0% at the rail with the top spread
  out, not piled — so the gain acts before the rail. Metering now does this by
  itself and says when even gain 1 leaves blue over target.
- **The scanner changes red's gain on its own.** It sets it during every
  calibration -- 37 or 39 on 2026-10-03/04, settling within the pass's first
  12 s -- and has been seen to change it again with no calibration from here:
  96 of 122 scans after the 00:06Z reference ran at 37 against the 39 it was
  taken at, corrected red ~4% off. A reference's gain and offsets come from
  its calibration's own command log (`settings_in_log`), and the window
  refuses a scan or roll whose device's gain no longer matches, offering a
  calibration or "Use it anyway" (`ScanSession._reference_moved`). Gain
  only: the offsets wander by a count from read to read.
- Bump `PROTOCOL_REVISION` in `rps7200/protocol.py` -- `rps7200/direct.py`
  only re-exports it -- when the commands sent to the device change,
  including an edge-reader change that alters which SLIDEs an aiming walk
  sends (or a roll held to the positions it proposes) — not for other
  host-side work, which is re-runnable from raw bytes. It is 17 as of
  2026-12-04: a roll can be scanned at one exposure chosen on the contact
  sheet (meter `fixed`), which sends no metering probes and writes the
  exposure and blue's gain as decided -- and the sheet's look prescan, a
  16-bit pass at that exposure -- while the others send what they did. 16
  (2026-10-13): a roll's aim budget is net and signed and counts on from its
  walk's aims, a sub-frame move goes one frame at most, an aiming walk does
  not move on a doubted reading, `scan_roll --approved` holds unreviewed
  proposals at 0 unless `--trust-unconfirmed`, and a blank place is skipped
  rather than ending the roll, and scanned when chosen again. 15, the same
  day, retired the 36 mm frame model, which changed which sub-frame SLIDEs a
  walk aiming a film the reader does not read sends. 14 (2026-10-10) was
  three edge-reader commits (807acdd, 20eab4d, b3de490) that had changed
  which sub-frame SLIDEs follow from its answers, counted late. 13 (2026-10-05) was a hold's SLIDEs (it moves on any residual it can
  measure, may reverse once in a frame, a Stop no longer cuts it short, and
  looks the old search reach or off-axis gate refused now get moves). The
  comment above it keeps every revision's reason.
- **The reference has a hill the scan does not, and `scan_path.npz` takes it
  out** (2026-12-06). Every reference since 2026-12-03 reads ~2% too little at
  CCD elements ~190-320 -- it is taken at the far end of the carriage's travel
  -- and a scan does not, so corrected pictures carried a full-height line on
  the left (+2.4% in the negative). It is gain-type, not the dark; in element
  space; the same at every resolution; and as strong with the film out.
  `rps7200/scanpath.py` measures it from one 900 dpi RGB pass through an
  **empty** transport and keeps it beside the reference
  (`ShadingReference.path`, divided in `apply_shading`, named in
  `extra.shading_origin.scan_path`); the window's **Measure scan path ...**
  does it, once a month or after cleaning the scanner -- the one job that asks
  for the film OUT, so **ask Stefan first**, as for any scanner run. Not
  covered: infrared, and the film's own shelf and bowl (-2.5% over ~45
  columns, -1 to -2% at the edges). The cause is unknown and the correction
  goes stale if it is removed. Run on the scanner 2026-12-07 through the
  session's job, and a clear-film scan lost the line (local contrast 1.8% ->
  0.4%); **the Tk button itself has not been pressed on the scanner**, so
  describe it that way. It is a same-session job: a new session reads the
  scanner's gain as 0/0/0, `_reference_moved` refuses until the window has
  calibrated (or "Use it anyway"), so calibrate, take the film out, measure,
  put it back.
- **There is no vignette, and no vignette correction should be added.** Measured
  2026-08-30 by rotating an IT8 through all four insertions plus an empty-transport
  flat; see `docs/vignette-plan.md`. The ~39% falloff across the frame is real but
  lives entirely in x and shading already takes it to 1.4%. Along y it is 1.1%
  *before* correction — and shading is per-column, so it cannot have flattened y.
  An optic falls off in both directions; this falls off in neither. Re-run with
  `tools/uniformity.py analyse --tag vignette-study` after any correction change:
  it rebuilds from stored raw bytes, so the answer tracks the current pipeline.
- **A frame is wider than the aperture: 350.6 units against 344.5.** That is
  `framing.FRAME_WIDTH_UNITS`, measured on prescans of one frame; the 344.5 is
  the prescan's 428 columns at `framing.COLUMNS_PER_UNIT`, the reader's scale,
  and the 345.2 above is `framing.APERTURE_UNITS`, the hold's (through
  `protocol.MM_PER_UNIT`) -- the two differ by 0.2%, and cross only through
  columns (`framing.reader_columns_to_hold_units`).
  So a centred frame shows **no** unexposed base at either edge, and even a
  sliver of base means the frame is several units off. The scan itself takes a
  little more than the prescan shows -- the 300 dpi prescan comes back 428 of
  the device window's columns, so a scan reaches about 0.3 of them further left
  and 2.5 further right (`framing.SCAN_WINDOW_COLUMNS`, measured on 36 stored
  pairs); the frame-position window's guides stand there. The window and
  `tools/scan_roll.py` centre with it, through `tools/frame_edges`, on colour
  negative and black and white. A roll with no edge reader -- a positive,
  Kodachrome, or `DirectScanner.scan_roll` called on its own -- aims on the
  same frame through the strip-level detector (`framing.FRAME_MODEL`: centred
  at -3.05 hold units of base each side, gaps believed up to 18.8, bound
  21.8). The older 36.0 mm model is retired, Stefan's call 2026-10-13; it
  survives only in `tools/roll_registration_history.py` so the stored studies
  replay as they ran. **The frame was measured on negatives and has never
  been checked on a slide here** -- no positive walk stored ever armed its
  base -- and the window's Roll question and `tools/scan_roll.py` say so when
  a slide is aimed (`framing.NO_READER_FRAME_NOTE`); nothing is refused.
- **Unexposed base is not the brightest thing on a negative.** Exposed C-41
  loses its orange mask, so some picture is brighter than base in a channel.
  Base is known by its colour ratio (R/G 2.1-2.3, B/G ~0.53) and a straight
  full-height edge. That is why every level-and-flatness detector here found
  silhouettes.
- **Frame edges are read by `tools/frame_edges`**, a copy of the
  `research/frame-edge` study's detector. After any change under it, run
  `FRAME_EDGE_PARITY=1 uv run pytest tests/test_frame_edges_parity.py`. It holds
  the copy's vote (`vote.detect`) to the study's stored answers on real film --
  not `propose`'s downscaling or `centring`, which turn the vote into a move --
  and runs only where those frames are on disk (about three minutes), so never
  in CI. `rps7200` never imports it:
  the window hands it to the driver as `session.edge_reader`. The window
  reads a walk with `frame_edges.EdgeWatch` on its own thread, as prescans
  arrive or as a stored walk is loaded, so opening the sheet never waits for
  it; its final answer must equal `propose_centred`'s, and
  `tests/test_frame_edges.py` checks that it does. It reads 300 dpi prescans
  only (`frame_edges.READ_AT_DPI`): at 600 and 900 dpi the device returns 860
  or 862 and 1292 columns, and no edge is read -- the window says so before a
  walk and refuses a roll that would aim each frame there, and
  `tools/scan_roll.py` refuses `--correct`. A member that raises abstains rather than failing the frame
  (`vote._member`), and is named in the note (`abstained`) -- a departure from
  the study's code that changes no answer the study stored. So is what
  `centring` does with the vote: a frame every member calls blank is left
  unplaced (`none`), and so is one `stepline` calls "not a negative" -- unless
  an edge was read anyway. **The red line on the sheet is the automatic
  position**: where a side is an edge, the frame is placed by it and the doubt
  is kept in the note (`doubt`), and only the operator's own drag overrides it.
  On 2026-10-07 six frames of a B&W strip drew the line, were filed at none and
  scanned with the black band it marked. A walk that aims each frame moves
  nothing on an `unconfirmed` reading, one member's alone (`WalkReader.judge`).
  Every stored reading can be made again offline: it keeps each member's
  answer (`members`), a digest of the prescan read (`image_sha1`) and of the
  frames it was read against (`against` or `against_index`, `against_sha1`),
  a walk keeps each frame's summary (its `base` mark), and the code is named
  by the driver's and the reader's source hashes as imported
  (`library.code_identity`, never git) as `read_by`, beside each reading:
  on each frame of `approved.json` and on each frame record of a manifest
  that holds one (`session.frame_read_by`). Never once for a file -- a
  resumed roll or an added walk carries earlier runs' frames on under the
  settings the latest run writes. That bookkeeping never costs a reading:
  what it cannot keep it says in `record_error`.
  A change here that alters which SLIDEs follow moves `PROTOCOL_REVISION`.

### A roll scanned at one exposure: the contact sheet

Meter `fixed` (`protocol.METER_FIXED`) scans **every frame at one exposure
chosen on the contact sheet**: no metering probe, each frame takes
`Roll.exposure_scale` (R, G, B scales of the base exposure) with blue's lowered
gain written as decided. It is **kept out of `METER_MODES`** -- the window's
meter box and `scan_roll --meter` still offer `each|once|none` -- and is in
`ROLL_METER_MODES`, what a `Roll` accepts; `fixed` without scales, or scales
with another mode, is refused in words before the film moves. Ceilings, lock,
blue's floor and gain and the RGBI headroom are the `DirectScanner.metering_*`
helpers `auto_exposure` and `rps7200/contact.py` both call. The record each
frame is filed with has no `rounds` or `levels` and is not "metered" to
`library.signature` (`exposure_was_metered`): two rolls at different exposures
are not one scan.

The sheet's switch, **"meter all frames the same"**, shows every frame as the
print that exposure makes, through **one log mapping for the whole roll,
frozen at the default exposure**, so a slider shifts every frame alike and the
casts and density differences stay (`preview.render`'s per-frame stretch takes
them off). Four sliders (overall +/-3 stops, channels +/-1.5, in twelfths)
**read like a print editor, so on a negative or black and white the scan moves
the other way** (`contact.print_sign`). A rule -- `median`, `mean`, `none clip`
-- sets the default from **every non-blank walked frame, ticked or not**. A
frame is **over** where more than 0.5% of its metering slice would sit at the
rail in any channel, **thin** where a channel's 99.5th percentile would fall
below 0.40 *while it could give more*; a channel held at the timer's top or
black and white's cap is said in the caption only. Marked frames get a red
wash, the pixels that would clip go solid red, the caption says why.
**Over is judged where the sensor clipped**, on the prescan's raw rail
(`contact.rail_fractions`), not on the corrected picture, which `apply_shading`
dims (`headroom_scale`, down to x0.5) wherever a pass has pixels at the rail: a
look with 56.6% of its blue clipped read "none over" at 0.999. A sample already
at the rail where it was read stays counted at any exposure (Stefan,
2026-12-04), and a frame with no raw is judged on its corrected picture and
says so.
`approved.json` carries an `exposure` block (`session.APPROVED_EXPOSURE_KEYS`,
`session.read_approved_exposure`; a reopened sheet starts from it).
`tools/scan_roll.py --meter fixed --exposure-scale R,G,B` scans at one;
`--approved` replays the block unless `--meter` says otherwise, and refuses
another film or infrared than it was decided for.

**"Prescan again at this exposure"** is a job of its own, `session.Look`, not a
flag on `Roll`: whole-frame moves only (no sub-frame SLIDE, hold or edge
reading), each ticked frame's prescan taken at the roll's exposure in 16-bit
RGB (`contact.look_scales`; with infrared, the RGB equivalent of the scan's
blue). It writes **nothing in the strip folder** (`folder_in_use` would call it
in use) and files each prescan raw in the library, `roll_membership` kind
`session.LOOK_KIND` ("look prescan"), found by `session.look_prescans`. The
default exposure keeps coming from the first walk's 8-bit prescans.

**Unmeasured.** The prediction was measured on the 2026-09-20 ladder
(`tools/contact_ladder.py`; 4 of its 15 frames carry ladders): median level
error about 1%, 95th percentile about 7%, from a 16-bit or an 8-bit rung; blue
2.4% at the median from an 8-bit prescan at the base exposure, 0.5% from a
16-bit rung. **No rung clips**, so the clipped fraction behind the red marks is
not measured. The RGBI blue headroom is the film's constant, not a frame's --
and on real film it is not even that (below). A fixed roll has run on the
scanner (2026-12-05, below); **the look walk has not**, and its first run is an
"ask Stefan first" run.

**Beta** (Stefan's call, 2026-12-05) -- **all of it**: the switch, its rules and
sliders, the red marks, the look and meter `fixed`. The program says so wherever
it offers or runs it, in words kept once (`contact.BETA_*`): a BETA badge beside
the switch, on or off, and a note in its panel (`l_badge`, `l_beta`); a
paragraph in the roll's and in the look's question and a line in the log once
either is confirmed; and `tools/scan_roll.py --meter fixed`, in its help and in
one printed line before the device opens. **Claude: describe it as beta, never
as done.** Nothing is hidden or removed: it stays in the window, off by
default.

Why. The one real-film check, 2026-12-05: a strip of six frames of colour
negative, 600 dpi RGBI, scanned four times on one calibration -- per-frame
metering, then the sheet's median, mean and none clip -- 24 entries in
`library/` and the roll `rolls/2026-12-05-113528/strip-01`. **Stefan inverted
all four with NegPy and the pictures came out the same, exactly or almost, so
for how he uses the scans it is neither a good nor a bad way to scan.** What
was measured anyway, which is the reason to keep it and not to build further on
it yet:

- Six frames took 10:50 metered per frame and 6:04-7:26 fixed, 31-44% less:
  no probe passes. Nothing at the rail at none clip; 0.3-0.5% of green in
  frame 5 at median and mean; per-frame metering put frames 1, 3 and 6 at the
  rail, so the correction dimmed those pictures 4%, 3% and 7%.
- `tools/contact_check.py <strip folder>` (offline, opens no device, `--json
  out.json`) reads a strip's walk, its looks and its fixed scans from the
  library and prints predicted against measured level and clipping per frame
  and channel, and whether the verdicts agree. On `rolls/2026-12-05-113528/
  strip-01`, the none clip scans against their walk: over/not-over right on 6
  of 6, green within 3%, red 5-8% high, blue 3-14% low. It printed "poor" for
  the next finding, not for the prediction.
- **Blue in an RGBI pass is not proportional to its exposure.** It behaves as
  `(counts + c0)`, and `blue_rgbi_headroom`'s one constant is off by -22 to +18%
  across the exposures these scans used; `c0` is about twice what 83 older
  entries give. The sheet's blue, the look's RGB equivalent of it and
  `auto_exposure` all inherit it: metering's blue landed 0.60-0.84 against its
  0.80 aim, and a blue it set cannot be recovered from the counts a record keeps
  (red and green are proportional to 1.5%). A blue ladder is the measurement
  (scanner time: ask first).
- **`framing.film_bounds` depends on the exposure it reads.** One of the 24 scans
  (frame 3, none clip, the dimmest) came out with a metering slice of 4-71% of
  the rows where its walk prescan and the other 23 had 5-95%, so the tool
  called it thin (blue 0.38, against 0.58 on the walk's rows). Only judging is
  affected, no picture; but the sheet reads a look the same way
  (`contact.frame_stats` takes its own `metering_slice`), so a look can mark a
  frame wrongly. A look should be read on the walk's rows and columns for that
  place; not built.
- Not measured: whether the "over" marks and red pixels catch a frame that
  really clips (the most any of the 24 clipped was 0.54% of green); the look on
  the scanner at all; slides and black and white; 3600 dpi and up, where what a
  dense frame's lower exposure costs in noise (+2-3% on average, 9% in the
  worst frame and channel, at 600 dpi) has not been measured.
- The delivered TIFFs carry no exposure: it is in `roll.json` and the library
  entries. They do carry the **light** each frame got, in ImageDescription
  (`rps7200/light.py`: exposure, the reference and the correction's dimming in
  one number a channel), which NegPy reads -- so what `light` means is fixed,
  and a different quantity gets a different word.

## Never commit

`captures/*.pcapng` contain keyboard HID traffic from the capture machine.
They are gitignored; keep it that way. `scans/`, `library/`, `previews/` and
`*.tif` are ignored for size.

They are readable without tshark now -- `rps7200/usbpcap.py`, used by
`tools/parse_capture.py` -- which matters because tshark is not on PATH on
Windows even where Wireshark is installed, so these were unreadable on the
machine that recorded them. That reader only ever returns **control setup
packets** and payloads for a device the caller named; it never returns an
interrupt payload, which is where a keystroke is, nor a control payload
whose setup was a class request (a keyboard's GET_REPORT carries keys too),
and a device's reply is never read as a setup. Keep it that way too:
`tests/test_usbpcap.py` puts keystrokes on a synthetic bus, on the interrupt
endpoint and on endpoint 0, and asserts they do not come back.

What they are worth: across all six, every vendor control transfer CyberView
makes is one of the three shapes `usb_transport.py` makes and there are no
others -- 98,006 one-byte `0x0c` writes, 7,992 one-byte `0x0c` reads, 920
eight-byte `0x04` writes, to the same five ports. So the control plane is
verified against the vendor rather than against ourselves. And 3,987 commands
parsed, zero `SET_SCAN_HEAD` -- the rule at the top of this file, checked.

Prefer explicit paths over `git add -A`: this repo often has parallel work in
the tree.
