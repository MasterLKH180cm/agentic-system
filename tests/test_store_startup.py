"""SQLite startup contention tests using actual file locks."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
from threading import Barrier
from time import monotonic
from types import SimpleNamespace

import pytest

from agentic import store

pytestmark = pytest.mark.integration


def test_parallel_cold_start(tmp_path):
    path = str(tmp_path / "shared.db")
    start = Barrier(8)

    def initialize(_):
        start.wait(timeout=10)
        with store.Store(path).connect() as conn:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 20000
            assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(initialize, range(8)))


def test_wal_retries_only_during_initialization(tmp_path, monkeypatch):
    path = str(tmp_path / "locked.db")
    with closing(sqlite3.connect(path)) as holder:
        holder.execute("BEGIN EXCLUSIVE")
        delays = []

        def release(delay):
            delays.append(delay)
            holder.rollback()

        monkeypatch.setattr(store, "time", SimpleNamespace(monotonic=monotonic, sleep=release))
        db = store.Store(path)
        assert len(delays) == 1 and 0 < delays[0] <= 0.1
        monkeypatch.setattr(store, "_enable_wal", lambda _: pytest.fail("unexpected WAL upgrade"))
        with db.connect(read_only=True) as conn:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_wal_deadline_keeps_original_error_and_resets_timeout(tmp_path):
    path = tmp_path / "locked.db"
    with closing(sqlite3.connect(path)) as holder, closing(sqlite3.connect(path)) as conn:
        holder.execute("BEGIN EXCLUSIVE")
        with pytest.raises(sqlite3.OperationalError) as error:
            store._enable_wal(conn, timeout=0)
        assert error.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 20000


def test_wal_does_not_retry_readonly_database(tmp_path, monkeypatch):
    path = tmp_path / "readonly.db"
    path.touch()
    monkeypatch.setattr(store, "time", SimpleNamespace(monotonic=monotonic, sleep=pytest.fail))
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        with pytest.raises(sqlite3.OperationalError) as error:
            store._enable_wal(conn)
        assert error.value.sqlite_errorcode == sqlite3.SQLITE_READONLY
