"""Stands in for tifffile in a subprocess of a run without it.

`tests/conftest.py` puts this folder first on ``PYTHONPATH`` when
``RPS7200_NO_TIFFFILE`` is set, so a tool a test starts as a subprocess --
`tools/library.py verify`, say -- finds this before the installed package and
fails to import it, exactly as on a bare install. The finder conftest installs
reaches only the pytest process itself; without this, the test wrote its
entries with the built-in TIFF writer and the tool it then ran read them with
tifffile, and the two disagreed about what was there.
"""

raise ModuleNotFoundError("No module named 'tifffile'", name="tifffile")
