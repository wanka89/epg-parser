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

    def test_mailtv_rows_migrate_on_open(self):
        # The bundled source shipped under a mistaken name ('mailtv'); the site
        # is tv.mail.ru. A volume written by the old code must be migrated the
        # first time Store opens it.
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'store.db'
            conn = sqlite3.connect(path)
            conn.executescript('''CREATE TABLE IF NOT EXISTS channels(id TEXT PRIMARY KEY, source TEXT, name TEXT);
            CREATE TABLE IF NOT EXISTS programmes(channel TEXT, day TEXT, start TEXT, stop TEXT, title TEXT, description TEXT);
            CREATE TABLE IF NOT EXISTS schedule_updates(channel TEXT, day TEXT, updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS source_catalogues(source TEXT PRIMARY KEY, discovered_at TEXT NOT NULL, scope TEXT NOT NULL, ids TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS channel_attempts(source TEXT NOT NULL, scope TEXT NOT NULL, channel TEXT NOT NULL, attempted_at TEXT NOT NULL, PRIMARY KEY(source,scope,channel));
            CREATE TABLE IF NOT EXISTS logical_members(raw_id TEXT PRIMARY KEY, logical_id TEXT NOT NULL, priority INTEGER NOT NULL);''')
            conn.execute("INSERT INTO channels(id,source,name) VALUES ('mailtv.850','mailtv','Test')")
            conn.execute("INSERT INTO programmes(channel,day,start,stop,title) VALUES ('mailtv.850','2026-12-16','a','b','A')")
            conn.execute("INSERT INTO schedule_updates(channel,day,updated_at) VALUES ('mailtv.850','2026-12-16','now')")
            conn.execute("INSERT INTO source_catalogues VALUES ('mailtv','now','{}','[]')")
            conn.execute("INSERT INTO channel_attempts VALUES ('mailtv','{}','850','now')")
            conn.execute("INSERT INTO logical_members VALUES ('mailtv.850','group1',0)")
            conn.commit()
            conn.close()
            store = Store(path)  # open: migrations run in __init__
            with store.db() as c:
                self.assertEqual(
                    c.execute("SELECT id,source FROM channels").fetchall(),
                    [('tv_mail_ru.850', 'tv_mail_ru')])
                self.assertEqual(
                    c.execute("SELECT channel FROM programmes").fetchall(),
                    [('tv_mail_ru.850',)])
                self.assertEqual(
                    c.execute("SELECT source FROM source_catalogues").fetchall(),
                    [('tv_mail_ru',)])
                self.assertEqual(
                    c.execute("SELECT source FROM channel_attempts").fetchall(),
                    [('tv_mail_ru',)])
                self.assertEqual(
                    c.execute("SELECT raw_id FROM logical_members").fetchall(),
                    [('tv_mail_ru.850',)])
                self.assertEqual(
                    c.execute("SELECT name FROM data_migrations WHERE name='mailtv_rename_tv_mail_ru_v1'").fetchall(),
                    [('mailtv_rename_tv_mail_ru_v1',)])
            # Reopening again must not re-apply or fail.
            store = Store(path)


if __name__ == '__main__':
    unittest.main()