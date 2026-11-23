"""Author regression: a plain-string value must NEVER be iterated per
character into the authors table (the "A; d; i; t; y; a" corruption)."""


def _author_names(db, pid):
    return [r["name"] for r in db._conn.execute(
        "SELECT a.name FROM paper_authors pa JOIN authors a "
        "ON a.id=pa.author_id WHERE pa.paper_id=? ORDER BY pa.position",
        (pid,))]


def test_string_authors_split_on_semicolon(db):
    pid, _ = db.upsert_paper("A001")
    db.set_field(pid, "authors", "Luo Song;Wang Quan", "filename", 0.45)
    assert _author_names(db, pid) == ["Luo Song", "Wang Quan"]


def test_string_author_without_separator_is_one_author(db):
    pid, _ = db.upsert_paper("A002")
    # a Chinese name string contains no ';': it is ONE author, not chars
    db.set_field(pid, "authors", "王磊", "filename", 0.45)
    names = _author_names(db, pid)
    assert names == ["王磊"]
    # the authors table must not contain any SINGLE-char row from this
    assert db._conn.execute(
        "SELECT COUNT(*) n FROM authors WHERE length(name)<2").fetchone()["n"] == 0


def test_list_authors_still_work(db):
    pid, _ = db.upsert_paper("A003")
    db.set_field(pid, "authors", ["Alice B", "Carl D"], "markdown", 0.65)
    assert _author_names(db, pid) == ["Alice B", "Carl D"]


def test_ai_style_single_string_author(db):
    """DeepSeek enrich returning 'authors': 'Aditya, Bhude' (a string, not a
    list) must store one author string - never 20 one-char rows."""
    pid, _ = db.upsert_paper("A004")
    db.set_field(pid, "authors", "Aditya, Bhude", "ai", 0.6)
    names = _author_names(db, pid)
    assert names == ["Aditya, Bhude"]
