"""Only real tables on isolated, bounded read connections can supply evidence."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from perfctl import worker
from perfctl.common import InvalidReceipt


@pytest.fixture
def seed(lab):
    return Path(lab[1]["root"]) / "builds" / lab[2] / "tiny/perfdb.sqlite"


@pytest.mark.parametrize("key", ["run", "stack", "invocation"])
def test_view_is_rejected_before_its_query_is_evaluated(seed, key):
    with closing(sqlite3.connect(seed)) as db:
        db.executescript(f"""
            DROP TABLE {key};
            CREATE VIEW {key} AS WITH RECURSIVE nums(i) AS
                (VALUES(0) UNION ALL SELECT i+1 FROM nums)
                SELECT i FROM nums;
        """)
    with pytest.raises(InvalidReceipt, match="ordinary tables"), worker.database(seed):
        pass


def test_sealed_connection_is_immutable_and_query_only(seed, monkeypatch):
    connect = sqlite3.connect
    urls = []

    def record(path, **kwargs):
        urls.append(path)
        return connect(path, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", record)
    with worker.database(seed) as db:
        assert db.execute("pragma query_only").fetchone() == (1,)
        assert db.execute("pragma trusted_schema").fetchone() == (0,)
    assert "immutable=1" in urls[0]


def test_progress_limit_interrupts_excessive_work(seed, monkeypatch):
    monkeypatch.setattr(worker, "SQL_SECONDS", 0, raising=False)
    with (
        pytest.raises(TimeoutError, match="query limit"),
        worker.database(seed) as db,
    ):
        db.execute("""WITH RECURSIVE nums(i) AS
            (VALUES(0) UNION ALL SELECT i+1 FROM nums WHERE i<100000)
            SELECT sum(i) FROM nums""").fetchall()


def test_private_backup_includes_uncheckpointed_wal(seed, tmp_path):
    with closing(sqlite3.connect(seed)) as db:
        db.execute("pragma journal_mode=wal")
        db.execute("insert into gemm values(1,2)")
        db.commit()
        assert Path(str(seed) + "-wal").stat().st_size
        host = tmp_path / "host"
        host.mkdir()
        snapshot = worker.private_snapshot(seed.parent, host)
        with worker.database(snapshot) as copy:
            assert copy.execute("select * from gemm").fetchall() == [(1, 2)]


@pytest.mark.parametrize("table", ["run", "invocation", "stack"])
def test_generated_columns_are_rejected_before_queries(seed, table):
    with closing(sqlite3.connect(seed)) as db:
        db.execute(f"ALTER TABLE {table} ADD COLUMN hidden AS (zeroblob(99999999))")
    with pytest.raises(InvalidReceipt, match="hidden"), worker.database(seed):
        pass


def test_sealed_connection_bounds_values_and_allows_a_slow_scan(seed, monkeypatch):
    from types import SimpleNamespace

    now = 0
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: now))
    with worker.database(seed) as db:
        now = 61
        assert db.execute("""WITH RECURSIVE t(i) AS
            (VALUES(0) UNION ALL SELECT i+1 FROM t WHERE i<10000)
            SELECT max(i) FROM t""").fetchone() == (10000,)
        assert db.getlimit(sqlite3.SQLITE_LIMIT_LENGTH) <= 64 << 20


def test_expired_backup_is_recovered_without_spending_a_retry(station, monkeypatch):
    from perfctl.site import Site
    from test_daemon_faults import TINY, task

    start, site, *_ = station
    daemon = start()
    daemon.handler.submit(TINY | {"request": "r1"})
    daemon.round()
    aid = task(daemon)["attempt"]
    with monkeypatch.context() as patch:
        patch.setattr(worker, "SQL_SECONDS", 0)
        assert Site(site).work(aid)["state"] == "STAGED"
        daemon.round()
        daemon.round()
        assert task(daemon)["status"] == "STAGED"
    monkeypatch.setattr(worker, "collect", lambda *args: pytest.fail("second launch"))
    daemon.round()
    assert daemon.handler.status("r1")["status"] == "READY"
    assert task(daemon)["attempts"] == task(daemon)["remaining"] == 1
