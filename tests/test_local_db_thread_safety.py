"""Concurrent LocalDB initialization must be serialized per path."""
import threading
from concurrent.futures import ThreadPoolExecutor

import local_db


def test_concurrent_get_local_db_same_path(tmp_path):
    path = str(tmp_path / "concurrent_get.db")
    local_db._local_dbs.pop(path, None)
    n = 8
    barrier = threading.Barrier(n)

    def worker():
        barrier.wait()
        return local_db.get_local_db(path)

    try:
        with ThreadPoolExecutor(max_workers=n) as pool:
            results = list(pool.map(lambda _: worker(), range(n)))
        assert len({id(db) for db in results}) == 1
        assert results[0].db_path == path
    finally:
        local_db._local_dbs.pop(path, None)


def test_concurrent_localdb_construct_same_path(tmp_path):
    path = str(tmp_path / "concurrent_init.db")
    n = 8
    barrier = threading.Barrier(n)

    def worker():
        barrier.wait()
        return local_db.LocalDB(db_path=path, auto_sync=False)

    with ThreadPoolExecutor(max_workers=n) as pool:
        results = list(pool.map(lambda _: worker(), range(n)))
    for db in results:
        db.close()


def test_two_distinct_paths_independent(tmp_path):
    p1 = str(tmp_path / "one.db")
    p2 = str(tmp_path / "two.db")
    local_db._local_dbs.pop(p1, None)
    local_db._local_dbs.pop(p2, None)
    try:
        d1 = local_db.get_local_db(p1)
        d2 = local_db.get_local_db(p2)
        assert d1 is not d2
    finally:
        local_db._local_dbs.pop(p1, None)
        local_db._local_dbs.pop(p2, None)
