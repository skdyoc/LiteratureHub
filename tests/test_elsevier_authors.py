"""Scopus import must not store a single author at 0.95 any more."""
from pathlib import Path


def test_article_authors_reads_the_full_list(tmp_path, monkeypatch):
    from lithub.connectors import elsevier

    key = tmp_path / "k.txt"
    key.write_text("KEY", encoding="utf-8")

    class Resp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"full-text-retrieval-response": {"core": {
                "authors": {"author": [
                    {"ce:surname": "Hou", "ce:given-name": "Yuqi"},
                    {"ce:surname": "Zhang", "ce:given-name": "Liru"},
                    {"ce:surname": "Wang", "ce:given-name": "Jian Wen"},
                ]},
                "coredata": {"dc:creator": "Hou Y."},
            }}}

    monkeypatch.setattr(elsevier.requests, "get", lambda *a, **k: Resp())
    names = elsevier.article_authors("10.1/x", key)
    assert names == ["Hou Y.", "Zhang L.", "Wang J.W."]


def test_article_authors_falls_back_to_dc_creator(tmp_path, monkeypatch):
    from lithub.connectors import elsevier

    key = tmp_path / "k.txt"
    key.write_text("KEY", encoding="utf-8")

    class Resp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"full-text-retrieval-response": {"core": {
                "coredata": {"dc:creator": "A. One; B. Two"}}}}

    monkeypatch.setattr(elsevier.requests, "get", lambda *a, **k: Resp())
    assert elsevier.article_authors("10.1/x", key) == ["A. One", "B. Two"]
