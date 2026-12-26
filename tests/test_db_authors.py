"""Author-list provenance: extending is allowed, conflicting is not."""
import json
from conftest import open_test_db


def _make_db(tmp_path):
    from lithub.db import Database
    db = open_test_db(tmp_path / "t.db")
    pid, _new = db.upsert_paper("P001")
    return db, pid


def test_first_author_only_list_may_be_extended(tmp_path):
    """Scopus' dc:creator is only the first author at 0.95; Crossref (0.8) must
    still be able to append the co-authors (2026-11-10: 478 papers stuck)."""
    db, pid = _make_db(tmp_path)
    assert db.set_field(pid, "authors", ["Hou Y."], "elsevier", 0.95)
    assert db.set_field(pid, "authors", ["Hou Y.", "Zhang L.", "Jia J."],
                        "crossref", 0.8)
    row = db._conn.execute(
        "select value from metadata_provenance where paper_id=? and field='authors'",
        (pid,)).fetchone()
    assert json.loads(row["value"]) == ["Hou Y.", "Zhang L.", "Jia J."]


def test_a_conflicting_list_is_still_refused(tmp_path):
    db, pid = _make_db(tmp_path)
    assert db.set_field(pid, "authors", ["Hou Y."], "elsevier", 0.95)
    assert not db.set_field(pid, "authors", ["Someone Else"], "crossref", 0.8)


def test_manual_authors_are_never_touched(tmp_path):
    db, pid = _make_db(tmp_path)
    assert db.set_field(pid, "authors", ["Me"], "manual", 1.0)
    assert not db.set_field(pid, "authors", ["Me", "Them"], "crossref", 0.8)
