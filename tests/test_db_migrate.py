"""Tables made before a column was added to the schema (form_d_seen.file_date,
funding_rounds.grp) crashed the leads run with "no such column". connect() now adds any column the
schema has and the table lacks."""

import sqlite3

from jobsearch import db


def test_columns_added_to_the_schema_later_are_added_to_old_tables(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(db.SCHEMA)
    old.execute("ALTER TABLE funding_rounds DROP COLUMN grp")
    old.execute("ALTER TABLE form_d_seen DROP COLUMN file_date")
    old.commit()
    old.close()
    conn = db.connect(path)
    fresh = sqlite3.connect(":memory:")
    fresh.executescript(db.SCHEMA)
    for (table,) in fresh.execute("SELECT name FROM sqlite_master WHERE type = 'table'"):
        want = [r[1] for r in fresh.execute(f"PRAGMA table_info({table})")]
        have = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]
        assert set(want) <= set(have), (table, set(want) - set(have))
