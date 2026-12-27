"""Persistent line ownership gives the same answers as the complete source."""
from contextlib import closing
import sqlite3

from scripts.testing import executed_code, execution_index, source_units


SOURCE = """import os as system
a = b = 10
def read():
    pass

class Container:
    value = 1
    @classmethod
    def first(cls):
        def nested():
            return cls.value
        return nested()

    class Nested:
        def first(self): return 2

def read(): return a
"""


def test_line_index_matches_the_parser_and_survives_reopening(tmp_path, monkeypatch):
    path = tmp_path / "execution.sqlite"
    with closing(executed_code._connect(path)) as db, db:
        store = execution_index.Store(db)
        original = store.index(SOURCE)
        store.save(10)
    with closing(executed_code._connect(path)) as db, db:
        fresh = execution_index.Store(db)
        source = source_units.Source(SOURCE)
        monkeypatch.setattr(execution_index.Index, "read", staticmethod(lambda text: None))
        index = fresh.index(SOURCE)
        assert index == original
        assert index is not None
        assert set(index.units) == set(source.units)
        for line in range(len(source.lines) + 2):
            unit, statement = source.unit_at(line), source.statement_at(line)
            if unit:
                actual = index.at[line]
                assert (actual.name, actual.first, actual.last, actual.digest) == (unit.name, unit.first, unit.last, unit.digest)
                assert index.imported(line) == (unit.owner.partition(".")[0] or unit.plain)
            else:
                assert line not in index.at
                assert index.imported(line) == ((statement.owner.partition(".")[0] or ",".join(sorted(set(statement.binds))))
                                                 if statement else "")
        assert fresh.index(SOURCE.replace("10", "11")) is None
        fresh.reader = "changed parser"
        assert fresh.index(SOURCE) is None


def test_corrupt_data_is_rebuilt_and_obsolete_entries_are_bounded():
    with closing(sqlite3.connect(":memory:")) as db, db:
        db.executescript(executed_code._TABLES)
        store = execution_index.Store(db)
        assert store.index("not valid python") is None
        expected = store.index(SOURCE)
        store.save(2)
        db.execute("update line_index set data = ?", (b"damaged",))
        assert store.index(SOURCE) == expected
        store.save(2)
        assert store.index(SOURCE + "# change") == expected
        assert store.index(SOURCE + "# another") == expected
        store.save(2)
        assert db.execute("select count(*) from line_index").fetchone() == (2,)
