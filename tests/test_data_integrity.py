"""Shared-data integrity: a later, thinner record of a paper must not blank what an earlier,
richer one stored, and one bad authorship must not drop a whole OpenAlex work."""
from bayan.connectors.openalex import parse_work
from bayan.db import connect, init_db
from bayan.search import _store_paper

WORK = {
    "id": "https://openalex.org/W1",
    "doi": "https://doi.org/10.1/abc",
    "title": "Gamma efficiency",
    "publication_year": 2020,
    "type": "article",
    "language": "en",
    "authorships": [{"author": None},
                    {"author": {"display_name": "A. Author"}, "countries": ["CA"]},
                    {"author": {"display_name": ""}}],
    "abstract_inverted_index": {"Hello": [0], "world": [1]},
    "open_access": {"is_oa": True, "oa_url": "https://x.org/a.pdf"},
    "primary_location": {"landing_page_url": "https://x.org/a",
                         "source": {"display_name": "NIM A"}},
    "keywords": [{"display_name": "HPGe"}],
    "primary_topic": {"display_name": "Detectors"},
    "cited_by_count": 3,
}


def test_null_author_does_not_break_the_work():
    p = parse_work(WORK)
    assert p.first_author == "A. Author"
    assert p.authors == ["A. Author"]
    assert p.countries == ["CA"]


def test_work_with_no_named_authors_has_empty_first_author():
    p = parse_work({**WORK, "authorships": [{"author": None}]})
    assert p.first_author == "" and p.authors == []


def test_thinner_record_keeps_stored_fields(tmp_path):
    init_db(tmp_path / "t.sqlite")
    conn = connect(tmp_path / "t.sqlite")
    rich = parse_work(WORK)
    _store_paper(conn, rich)
    thin = rich.model_copy(update=dict(
        doi="", title="", abstract="", oa_url="", landing_url="", venue="", language="",
        first_author="", topic="", keywords=[], authors=[], year=None, countries=[],
        native_type="", category="other", category_basis="no type in the record"))
    _store_paper(conn, thin)
    row = conn.execute("SELECT * FROM papers").fetchone()
    assert row["doi"] == "10.1/abc"
    assert row["title"] == "Gamma efficiency"
    assert row["abstract"] == "Hello world"
    assert row["oa_url"] == "https://x.org/a.pdf"
    assert row["landing_url"] == "https://x.org/a"
    assert row["venue"] == "NIM A"
    assert row["language"] == "en"
    assert row["first_author"] == "A. Author"
    assert row["topic"] == "Detectors"
    assert row["keywords"] == '["HPGe"]'
    assert row["year"] == 2020
    assert row["countries"] == '["CA"]'
    assert row["authors"] == '["A. Author"]'
    assert (row["native_type"], row["category"]) == ("article", rich.category)
    assert row["category_basis"] == rich.category_basis
    # The full-text index is rebuilt from the kept row, so the paper is still found.
    hits = conn.execute("SELECT id FROM paper_search WHERE paper_search MATCH 'gamma'"
                        " INTERSECT SELECT id FROM paper_search"
                        " WHERE paper_search MATCH 'hpge'").fetchall()
    assert [h[0] for h in hits] == ["W1"]
    conn.close()


def test_newer_nonempty_values_still_replace(tmp_path):
    init_db(tmp_path / "t.sqlite")
    conn = connect(tmp_path / "t.sqlite")
    rich = parse_work(WORK)
    _store_paper(conn, rich)
    _store_paper(conn, rich.model_copy(update=dict(
        title="Corrected title", oa_url="https://y.org/b.pdf", keywords=["NaI"])))
    row = conn.execute("SELECT title, oa_url, keywords FROM papers").fetchone()
    assert (row["title"], row["oa_url"], row["keywords"]) == (
        "Corrected title", "https://y.org/b.pdf", '["NaI"]')
    conn.close()


def test_not_open_access_clears_the_link(tmp_path):
    init_db(tmp_path / "t.sqlite")
    conn = connect(tmp_path / "t.sqlite")
    rich = parse_work(WORK)
    _store_paper(conn, rich)
    _store_paper(conn, rich.model_copy(update=dict(is_oa=False, oa_url="")))
    row = conn.execute("SELECT is_oa, oa_url FROM papers").fetchone()
    assert (row["is_oa"], row["oa_url"]) == (0, "")
    conn.close()


def test_malformed_authorship_does_not_drop_the_work():
    p = parse_work({**WORK, "authorships": [None, "x",
                                            {"author": {"display_name": "B"},
                                             "countries": "CA"},
                                            {"author": {"display_name": "C"},
                                             "countries": ["DE", None]}]})
    assert p.authors == ["B", "C"] and p.countries == ["DE"]
