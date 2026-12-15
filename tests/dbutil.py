"""Shared helpers for tests that open sqlite3 files directly."""
import sqlite3
from contextlib import contextmanager


@contextmanager
def open_db(path):
    """Commit-on-success transaction semantics AND an explicit close.

    A bare `with sqlite3.connect(...)` only manages the transaction: the
    connection is never closed, and CPython keeps it alive through a
    reference cycle until the garbage collector runs. On Windows the open
    handle locks the file against TemporaryDirectory cleanup (WinError 32),
    which is the source of the historical cleanup-error noise. Closing
    explicitly releases the file immediately, on every exit path.
    """
    conn=sqlite3.connect(path)
    try:
        with conn:
            yield conn
    finally:
        conn.close()