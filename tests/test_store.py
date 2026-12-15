"""Lifecycle of Store.db(): the connection must be closed on context exit.

Regression guard for the 0.0.1.160 fix. The old `db()` returned a raw
`sqlite3.connect(...)`; every `with store.db() as c` site therefore leaked a
connection until GC, which surfaced as WinError 32 / "Too many open files"
during test cleanup and would exhaust file descriptors under load. The
context-managed `db()` keeps the same commit-on-success / rollback-on-error
transaction semantics but closes the connection when the block ends.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from core.store import Store


def _usable(conn):
    """True if the connection still accepts queries (i.e. is not closed)."""
    try:
        conn.execute('SELECT 1').fetchone()
        return True
    except Exception:
        return False


class StoreDbTests(unittest.TestCase):
    def test_connection_closes_on_exit(self):
        opened = []
        real_connect = sqlite3.connect

        def tracking(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            opened.append(conn)
            return conn

        sqlite3.connect = tracking
        try:
            with tempfile.TemporaryDirectory() as d:
                store = Store(Path(d) / 'store.db')
                opened.clear()  # ignore connections used by __init__ migrations

                # Happy path: usable inside, closed after the block.
                with store.db() as c:
                    self.assertTrue(_usable(c))
                self.assertEqual(len(opened), 1)
                self.assertFalse(_usable(opened[0]),
                                 'connection must be closed after a clean exit')

                # Error path: a failing block must also release the connection.
                try:
                    with store.db() as c:
                        c.execute("INSERT INTO channels(id,source,name) "
                                  "VALUES ('a','demo','A')")
                        raise RuntimeError('abort')
                except RuntimeError:
                    pass
                self.assertEqual(len(opened), 2)
                self.assertFalse(_usable(opened[1]),
                                 'connection must be closed after a failed block')
        finally:
            sqlite3.connect = real_connect

    def test_commit_and_rollback_semantics_unchanged(self):
        # The fix must not change what callers already rely on: a successful
        # block commits, a failing block rolls back its writes.
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / 'store.db')
            with store.db() as c:
                c.execute("INSERT INTO channels(id,source,name) "
                          "VALUES ('a','demo','A')")
            with store.db() as c:
                self.assertEqual(
                    c.execute("SELECT name FROM channels WHERE id='a'").fetchall(),
                    [('A',)])

            try:
                with store.db() as c:
                    c.execute("INSERT INTO channels(id,source,name) "
                              "VALUES ('b','demo','B')")
                    raise RuntimeError('abort')
            except RuntimeError:
                pass
            with store.db() as c:
                self.assertEqual(
                    c.execute("SELECT COUNT(*) FROM channels WHERE id='b'").fetchone()[0],
                    0)

    def test_repeated_checkouts_do_not_leak(self):
        # Many sequential open/close cycles must stay bounded; this is the
        # property the cleanup errors depended on being violated.
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / 'store.db')
            for _ in range(500):
                with store.db() as c:
                    c.execute('SELECT 1').fetchone()


if __name__ == '__main__':
    unittest.main()