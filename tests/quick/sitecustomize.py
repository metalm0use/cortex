"""For test runs only (`tests/run.py` puts this folder on PYTHONPATH): a save does not wait for the disk.

That wait only matters when the power fails. What is written, and in which order, stays the same. The tests of power
cuts (`test_outage`) run without this. Python loads a module of this name by itself, in every process a test starts."""

import os
import sqlite3


def _checked(handle) -> None:
    os.fstat(handle if isinstance(handle, int) else handle.fileno())  # A closed file still fails, as it would.


class _Quick(sqlite3.Connection):
    def execute(self, sql, *args):
        return super().execute("PRAGMA synchronous=OFF" if sql.startswith("PRAGMA synchronous=") else sql, *args)


_connect = sqlite3.connect


def _quick(*args, **more):
    more.setdefault("factory", _Quick)
    return _connect(*args, **more)


os.fsync = _checked
sqlite3.connect = _quick
