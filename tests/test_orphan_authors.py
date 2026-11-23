"""fix-孤儿作者引用: orphan paper_authors rows (author_id missing from
authors) must still count as "authors missing" so smart enrich re-runs,
and paper deletion must clear paper_authors explicitly."""
from __future__ import annotations

import sqlite3


def _make_paper_with_orphan_author(client):
    """Create one paper, then inject an ORPHAN paper_authors row via a raw
    sqlite connection (Database keeps PRAGMA foreign_keys=ON, which would
    reject the orphan - external maintenance connections do exactly this)."""
    import lithub.main as m
    pid, _ = m.db.upsert_paper("orphan/x", import_root="test")
    m.db.set_field(pid, "title",
                   "Orphan Author Reference Study Of Survey Sampling Errors",
                   "filename", 0.4)
    m.db.set_field(pid, "year", 2024, "filename", 0.4)
    m.db.set_field(pid, "journal", "J Test", "filename", 0.4)
    m.db.set_field(pid, "doi", "10.1000/orphan-test", "filename", 0.4)
    raw = sqlite3.connect(str(m.db.path))
    raw.execute(
        "INSERT INTO paper_authors(paper_id, author_id, position) "
        "VALUES(?, ?, 0)", (pid, 999999))       # no such author id
    raw.commit()
    raw.close()
    # sanity: the join-visible count is 0 while the bare count is 1
    bare = m.db._conn.execute(
        "SELECT COUNT(*) n FROM paper_authors WHERE paper_id=?",
        (pid,)).fetchone()["n"]
    joined = m.db._conn.execute(
        "SELECT COUNT(*) n FROM paper_authors pa JOIN authors a "
        "ON a.id=pa.author_id WHERE pa.paper_id=?", (pid,)).fetchone()["n"]
    assert (bare, joined) == (1, 0)
    return pid


def test_smart_enrich_treats_orphan_authors_as_missing(client):
    """_missing must report 'authors' even when an orphan row exists —
    the pre-fix code saw COUNT=1 and skipped the field forever."""
    import lithub.main as m
    pid = _make_paper_with_orphan_author(client)
    r = client.post(f"/api/enrich/smart/{pid}")
    assert r.status_code == 200, r.text
    body = r.json()
    # elsevier path cannot hit without a key; deepseek needs md - both
    # fail honestly, but "remaining" exposes the _missing verdict
    assert "authors" in body["remaining"], body


def test_delete_paper_clears_paper_authors_rows(client):
    """Explicit paper_authors cleanup on delete (belt and suspenders next
    to the FK cascade)."""
    import lithub.main as m
    pid = _make_paper_with_orphan_author(client)
    assert m.db._conn.execute(
        "SELECT COUNT(*) FROM paper_authors WHERE paper_id=?",
        (pid,)).fetchone()[0] == 1
    r = client.delete(f"/api/papers/{pid}")
    assert r.status_code == 200
    assert m.db._conn.execute(
        "SELECT COUNT(*) FROM paper_authors WHERE paper_id=?",
        (pid,)).fetchone()[0] == 0
