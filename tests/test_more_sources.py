"""OSTI, INIS, DOAJ, Semantic Scholar, CORE and Scopus connectors. No live network: every
response is a fixture shaped like the live answers observed when the connectors were written."""

import json
from contextlib import closing

import httpx
import pytest
from fastapi.testclient import TestClient
from test_collection_refresh import db, env, history, make_collection, sign_in  # noqa: F401

from bayan import refresh as rf
from bayan.api import create_app, default_connector_factory
from bayan.config import Settings
from bayan.connectors import (
    ConnectorError,
    CoreConnector,
    DoajConnector,
    InisConnector,
    OstiConnector,
    ScienceDirectConnector,
    ScopusConnector,
    SemanticScholarConnector,
    core,
    doaj,
    inis,
    osti,
    sciencedirect,
    scopus,
    semanticscholar,
)
from bayan.connectors.osti import _Pacer
from bayan.db import connect, init_db
from bayan.doctypes import CAPABILITIES
from bayan.libraries import LIBRARIES
from bayan.models import SearchProfile
from bayan.search import CITATION_LIBRARIES, _store_paper

# Made-up secrets for the tests; they are not credentials for anything.
FAKE_KEY = "fake-scopus-key-0000aaaa1111bbbb"
FAKE_TOKEN = "fake-insttoken-2222cccc3333dddd"
SECRET = "test-secret-0123456789-abcdefghij"
PASSWORD = "correct horse battery"


def recorder(responses, seen):
    queue = list(responses)

    def handler(request):
        seen.append(request)
        status, body, headers = queue.pop(0)
        return httpx.Response(status, json=body, headers=headers)

    return httpx.Client(transport=httpx.MockTransport(handler))


def no_sleep(_):
    return None


PROFILE = SearchProfile(query="CANDU", year_from=2010, year_to=2020, document_types=[])

# ---------------------------------------------------------------- OSTI

OSTI_RECORD = {
    "osti_id": "3484793", "title": "Initialization Improvements in MCNP6.4",
    "authors": ["Swaminarayan, Sriram [Los Alamos National Laboratory] (ORCID:0000000318095231)",
                "Doe, Jane [Idaho National Laboratory (INL)]"],
    "doi": "10.2172/3484793", "publication_date": "2026-08-25T00:00:00Z",
    "product_type": "Conference", "language": "English", "description": "An abstract.",
    "subjects": ["97 MATHEMATICS AND COMPUTING"], "report_number": "LA-UR-26-27281",
    "links": [{"rel": "citation", "href": "https://www.osti.gov/biblio/3484793"},
              {"rel": "fulltext", "href": "https://www.osti.gov/servlets/purl/3484793"}],
}


def test_osti_parse_cleans_authors_and_maps_fields():
    p = osti.parse_record(OSTI_RECORD)
    assert (p.source, p.id, p.doi, p.year) == ("osti", "3484793", "10.2172/3484793", 2026)
    assert p.authors == ["Swaminarayan, Sriram", "Doe, Jane"]
    assert p.first_author == "Swaminarayan, Sriram"
    assert (p.category, p.native_type, p.language) == ("proceedings", "Conference", "en")
    assert p.landing_url == "https://www.osti.gov/biblio/3484793"
    assert p.is_oa and p.oa_url == "https://www.osti.gov/servlets/purl/3484793"
    assert p.keywords == ["97 MATHEMATICS AND COMPUTING"]


@pytest.mark.parametrize("native,category", [
    ("Journal Article", "peer_reviewed"), ("Conference", "proceedings"),
    ("Technical Report", "report"), ("Thesis/Dissertation", "thesis"), ("Book", "other"),
    ("", "other")])
def test_osti_classification(native, category):
    cat, basis = osti.classify_record({"product_type": native})
    assert cat == category and basis


def test_osti_without_fulltext_is_not_open_access():
    p = osti.parse_record({**OSTI_RECORD, "links": OSTI_RECORD["links"][:1]})
    assert not p.is_oa and p.oa_url == ""


def test_osti_sends_dates_and_pages_by_total_header():
    seen = []
    client = recorder([(200, [OSTI_RECORD, {**OSTI_RECORD, "osti_id": "2"}],
                        {"x-total-count": "3"}),
                       (200, [{**OSTI_RECORD, "osti_id": "3"}], {"x-total-count": "3"})], seen)
    waits, now = [], [100.0]
    pacer = _Pacer(clock=lambda: now[0])
    papers = list(OstiConnector(client=client, rows=2, sleep=waits.append,
                                pacer=pacer).search(PROFILE))
    assert [p.id for p in papers] == ["3484793", "2", "3"]
    assert waits == [3.0]  # the second request waits out the gap
    params = seen[0].url.params
    assert params["q"] == "CANDU" and params["page"] == "1" and params["rows"] == "2"
    assert params["publication_date_start"] == "01/01/2010"
    assert params["publication_date_end"] == "12/31/2020"
    assert seen[1].url.params["page"] == "2"
    assert seen[0].headers["accept"] == "application/json"


def test_osti_rate_limit_redirect_is_retried_as_429():
    """OSTI signals its rate limit with a 302 to error429.html; the page is fetched again."""
    seen = []
    client = recorder([(302, None, {"location": "https://www.osti.gov/errors/error429.html"}),
                       (200, [OSTI_RECORD], {"x-total-count": "1"})], seen)
    waits = []
    pacer = _Pacer(interval=0)
    papers = list(OstiConnector(client=client, rows=2, sleep=waits.append,
                                pacer=pacer).search(PROFILE))
    assert [p.id for p in papers] == ["3484793"]
    assert len(seen) == 2 and seen[1].url.params["page"] == "1"
    assert waits == [5.0]  # LIMIT_WAIT, sent as Retry-After


def test_osti_rate_limit_keeps_osti_retry_after_and_case():
    client = recorder([(302, None, {"location": "https://www.osti.gov/errors/Error429.html",
                                    "Retry-After": "7"}),
                       (200, [OSTI_RECORD], {"x-total-count": "1"})], [])
    waits = []
    list(OstiConnector(client=client, sleep=waits.append, pacer=_Pacer(interval=0)).search(PROFILE))
    assert waits == [7.0]


def test_osti_pacer_sleeps_only_the_rest_of_the_gap():
    now, waits = [0.0], []
    pacer = _Pacer(interval=3.0, clock=lambda: now[0])
    pacer.wait(waits.append)       # first request: no wait
    now[0] = 1.0
    pacer.wait(waits.append)       # 1 s later: waits the remaining 2 s
    now[0] = 10.0
    pacer.wait(waits.append)       # long gap: no wait
    assert waits == [2.0]


def test_osti_client_wrapper_passes_other_attributes():
    inner = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    conn = OstiConnector(client=inner)
    conn._client.close()
    assert inner.is_closed


def test_osti_other_redirect_still_fails():
    client = recorder([(302, None, {"location": "https://example.org/elsewhere"})], [])
    with pytest.raises(ConnectorError, match="OSTI request failed: HTTP 302"):
        list(OstiConnector(client=client, sleep=no_sleep, pacer=_Pacer(interval=0)).search(PROFILE))


# ---------------------------------------------------------------- INIS

INIS_HIT = {
    "id": "fy045-gn294",
    "links": {"self_html": "https://inis.iaea.org/records/fy045-gn294"},
    "access": {"record": "public", "files": "public"},
    "files": {"enabled": True, "entries": {"32053242.pdf": {
        "ext": "pdf", "mimetype": "application/pdf", "key": "32053242.pdf"}}},
    "metadata": {
        "resource_type": {"id": "publication-report", "title": {"en": "Report"}},
        "creators": [
            {"person_or_org": {"type": "personal", "name": "Candu, Constantin"}},
            {"person_or_org": {"type": "organizational", "name": "DESY, Hamburg (Germany)"}}],
        "title": "Continuum limit of spin chains", "publisher": "",
        "publication_date": "2011-03", "languages": [{"id": "en"}],
        "description": "We study <b>n&gt;0</b> chains.",
        "identifiers": [{"identifier": "10.1142/S0217751X23501452", "scheme": "doi"}]},
    "custom_fields": {"journal:journal": {"title": "Nucl. Phys. B"}},
}


def test_inis_parse_keeps_personal_creators_and_public_files_only():
    p = inis.parse_record(INIS_HIT)
    assert (p.source, p.id, p.year, p.language) == ("inis", "fy045-gn294", 2011, "en")
    assert p.authors == ["Candu, Constantin"]
    assert p.doi == "10.1142/s0217751x23501452"
    assert p.abstract == "We study n>0 chains."
    assert (p.category, p.venue) == ("report", "Nucl. Phys. B")
    assert p.landing_url == "https://inis.iaea.org/records/fy045-gn294"
    assert p.is_oa and p.oa_url == (
        "https://inis.iaea.org/records/fy045-gn294/files/32053242.pdf?download=1")
    restricted = inis.parse_record({**INIS_HIT, "access": {"files": "restricted"},
                                    "files": {"enabled": True}})
    assert not restricted.is_oa and restricted.oa_url == ""


@pytest.mark.parametrize("rtype,category", [
    ("publication-article", "peer_reviewed"), ("publication-conferencepaper", "proceedings"),
    ("publication-report", "report"), ("publication-book", "other"), ("software", "other")])
def test_inis_classification(rtype, category):
    assert inis.classify_record({"metadata": {"resource_type": {"id": rtype}}})[0] == category


def test_inis_query_has_dates_and_languages():
    q = inis.build_query(SearchProfile(query="CANDU", year_from=1990, year_to=1995,
                                       languages=["en", "fr"]))
    assert q == ("(CANDU) AND metadata.publication_date:[1990-01-01 TO 1995-12-31]"
                 " AND metadata.languages.id:(en OR fr)")


def test_inis_pages_and_stops_at_the_record_cap(monkeypatch):
    monkeypatch.setattr(inis, "MAX_RECORDS", 4)
    seen = []
    page = {"hits": {"hits": [INIS_HIT, {**INIS_HIT, "id": "b"}], "total": 50}}
    conn = InisConnector(client=recorder([(200, page, {}), (200, page, {})], seen), size=2)
    assert len(list(conn.search(PROFILE))) == 4
    assert [r.url.params["page"] for r in seen] == ["1", "2"]
    assert seen[0].url.params["sort"] == "bestmatch" and seen[0].url.params["size"] == "2"
    assert conn.truncated and "10000" not in conn.warnings[0] and "4" in conn.warnings[0]


def test_inis_is_not_asked_for_theses_only():
    seen = []
    conn = InisConnector(client=recorder([], seen))
    assert list(conn.search(SearchProfile(query="x", document_types=["thesis"]))) == []
    assert seen == []


# ---------------------------------------------------------------- DOAJ

DOAJ_RECORD = {
    "id": "000e2b39f83048ac8fc9df6c45f78401",
    "bibjson": {
        "title": "Sophorolipids Production", "abstract": "Biosurfactants.", "year": "2021",
        "author": [{"name": "Alejandra Rodríguez"}, {"name": "Teresa Gea"}],
        "identifier": [{"id": "2673-2718", "type": "eissn"},
                       {"id": "10.3389/FCENG.2021.632752", "type": "doi"}],
        "journal": {"title": "Frontiers in Chemical Engineering", "language": ["EN"]},
        "keywords": ["biosurfactant"],
        "link": [{"type": "fulltext", "url": "https://www.frontiersin.org/a/full"}]},
}


def test_doaj_parse_is_open_access_and_peer_reviewed():
    p = doaj.parse_record(DOAJ_RECORD)
    assert (p.source, p.year, p.doi) == ("doaj", 2021, "10.3389/fceng.2021.632752")
    assert p.authors == ["Alejandra Rodríguez", "Teresa Gea"]
    assert p.category == "peer_reviewed" and "DOAJ" in p.category_basis
    assert p.is_oa and p.oa_url == "https://www.frontiersin.org/a/full"
    assert p.landing_url == "https://doi.org/10.3389/fceng.2021.632752"
    assert p.venue == "Frontiers in Chemical Engineering" and p.language == ""


def test_doaj_query_goes_in_the_path_and_stops_at_1000(monkeypatch):
    monkeypatch.setattr(doaj, "PAGE_SIZE", 1)
    monkeypatch.setattr(doaj, "MAX_RECORDS", 2)
    seen = []
    page = {"total": 9, "results": [DOAJ_RECORD]}
    conn = DoajConnector(client=recorder([(200, page, {}), (200, page, {})], seen))
    assert len(list(conn.search(PROFILE))) == 2
    assert seen[0].url.raw_path.decode().startswith(
        "/api/search/articles/%28CANDU%29%20AND%20bibjson.year%3A%5B2010%20TO%202020%5D?")
    assert [r.url.params["page"] for r in seen] == ["1", "2"]
    assert conn.truncated


def test_doaj_skips_when_peer_reviewed_is_not_selected():
    seen = []
    conn = DoajConnector(client=recorder([], seen))
    assert list(conn.search(SearchProfile(query="x", document_types=["thesis"]))) == []
    assert seen == []


# ---------------------------------------------------------------- Semantic Scholar

S2_PAPER = {
    "paperId": "abc123", "url": "https://www.semanticscholar.org/paper/abc123",
    "title": "CANDU lattice", "abstract": "Text.", "year": 2018, "venue": "Ann. Nucl. Energy",
    "authors": [{"authorId": "1", "name": "Ada Lovelace"}], "citationCount": 7,
    "externalIds": {"DOI": "10.1016/J.ANUCENE.2018.01"}, "isOpenAccess": True,
    "openAccessPdf": {"url": "https://example.org/p.pdf", "status": "GREEN"},
    "publicationTypes": ["JournalArticle"],
}


def test_semanticscholar_parse():
    p = semanticscholar.parse_record(S2_PAPER)
    assert (p.source, p.id, p.doi, p.year, p.citations) == (
        "semanticscholar", "abc123", "10.1016/j.anucene.2018.01", 2018, 7)
    assert p.category == "peer_reviewed" and p.is_oa and p.oa_url == "https://example.org/p.pdf"
    assert p.landing_url == S2_PAPER["url"] and p.first_author == "Ada Lovelace"
    none = semanticscholar.parse_record({"paperId": "x", "openAccessPdf": None})
    assert none.oa_url == "" and none.category == "other" and none.year is None


@pytest.mark.parametrize("types,category", [
    (["JournalArticle"], "peer_reviewed"), (["Review"], "peer_reviewed"),
    (["Conference"], "proceedings"), (["JournalArticle", "Conference"], "proceedings"),
    (["Book"], "other"), (None, "other")])
def test_semanticscholar_classification(types, category):
    assert semanticscholar.classify_record({"publicationTypes": types})[0] == category


def test_semanticscholar_sends_years_key_header_and_pages_with_next():
    seen = []
    client = recorder([(200, {"total": 3, "offset": 0, "next": 2, "data": [S2_PAPER, S2_PAPER]},
                        {}),
                       (200, {"total": 3, "offset": 2, "data": [S2_PAPER]}, {})], seen)
    conn = SemanticScholarConnector(api_key=FAKE_KEY, client=client, page_size=2)
    assert len(list(conn.search(PROFILE))) == 3
    params = seen[0].url.params
    assert (params["query"], params["year"], params["limit"], params["offset"]) == (
        "CANDU", "2010-2020", "2", "0")
    assert "citationCount" in params["fields"] and "openAccessPdf" in params["fields"]
    assert seen[0].headers["x-api-key"] == FAKE_KEY
    assert seen[1].url.params["offset"] == "2"


def test_semanticscholar_stops_at_1000(monkeypatch):
    monkeypatch.setattr(semanticscholar, "MAX_RECORDS", 2)
    seen = []
    client = recorder([(200, {"next": 2, "data": [S2_PAPER, S2_PAPER]}, {})], seen)
    conn = SemanticScholarConnector(client=client, page_size=100)
    assert len(list(conn.search(PROFILE))) == 2
    assert seen[0].url.params["limit"] == "2" and conn.truncated
    assert "x-api-key" not in seen[0].headers


def test_semanticscholar_rate_limit_without_key_names_the_setting():
    seen = []
    conn = SemanticScholarConnector(client=recorder([(429, {}, {})] * 2, seen),
                                    sleep=no_sleep, max_attempts=2)
    with pytest.raises(ConnectorError, match="SEMANTIC_SCHOLAR_API_KEY"):
        list(conn.search(PROFILE))


def test_semanticscholar_needs_query_text():
    seen = []
    conn = SemanticScholarConnector(client=recorder([], seen))
    assert list(conn.search(SearchProfile(query=""))) == [] and seen == []
    assert "query text" in conn.warnings[0]


# ---------------------------------------------------------------- CORE

CORE_WORK = {
    "id": 68820432, "title": "Analisis konsep CANDU", "abstract": "Abstrak.",
    "yearPublished": 2005, "authors": [{"name": "Alfa, Sudjatmi K"}],
    "doi": "10.17146/JSTNI.2001.2.1.1671", "documentType": "journal article",
    "downloadUrl": "", "sourceFulltextUrls": ["https://core.ac.uk/download/231140249.pdf"],
    "language": {"code": "en", "name": "English"}, "publisher": "HIMNI",
    "links": [{"type": "display", "url": "https://core.ac.uk/works/68820432"}],
}


def test_core_parse():
    p = core.parse_record(CORE_WORK)
    assert (p.source, p.id, p.year, p.doi) == (
        "core", "68820432", 2005, "10.17146/jstni.2001.2.1.1671")
    assert p.category == "peer_reviewed" and p.language == "en"
    assert p.is_oa and p.oa_url == "https://core.ac.uk/download/231140249.pdf"
    assert p.landing_url == "https://core.ac.uk/works/68820432"
    bare = core.parse_record({"id": 5, "documentType": None, "language": None,
                              "sourceFulltextUrls": []})
    assert not bare.is_oa and bare.category == "other" and bare.language == ""


@pytest.mark.parametrize("dtype,category", [
    ("journal article", "peer_reviewed"), ("conference paper", "proceedings"),
    ("thesis", "thesis"), ("report", "report"), ("research article", "other"),
    ("image", "other")])
def test_core_classification(dtype, category):
    assert core.classify_record({"documentType": dtype})[0] == category


def test_core_query_offsets_and_bearer_key():
    seen = []
    client = recorder([(200, {"totalHits": 3, "results": [CORE_WORK, CORE_WORK]}, {}),
                       (200, {"totalHits": 3, "results": [CORE_WORK]}, {})], seen)
    conn = CoreConnector(api_key=FAKE_KEY, client=client, page_size=2)
    assert len(list(conn.search(PROFILE))) == 3
    assert seen[0].url.path == "/v3/search/works/"
    assert seen[0].url.params["q"] == (
        "(CANDU) AND yearPublished>=2010 AND yearPublished<=2020")
    assert [r.url.params["offset"] for r in seen] == ["0", "2"]
    assert seen[0].headers["authorization"] == f"Bearer {FAKE_KEY}"


def test_core_without_key_sends_no_authorization_and_explains_limits():
    seen = []
    conn = CoreConnector(client=recorder([(429, {}, {})] * 2, seen), sleep=no_sleep,
                         max_attempts=2)
    with pytest.raises(ConnectorError, match="CORE_API_KEY"):
        list(conn.search(PROFILE))
    assert "authorization" not in seen[0].headers


# ---------------------------------------------------------------- Scopus

SCOPUS_ENTRY = {
    "dc:identifier": "SCOPUS_ID:85012345678", "eid": "2-s2.0-85012345678",
    "dc:title": "CANDU fuel", "dc:creator": "Lovelace A.",
    "prism:publicationName": "Nuclear Engineering and Design",
    "prism:coverDate": "2017-05-01", "prism:doi": "10.1016/J.NUCENGDES.2017.01",
    "citedby-count": "12", "subtype": "ar", "subtypeDescription": "Article",
    "openaccessFlag": False,
    "link": [{"@ref": "self", "@href": "https://api.elsevier.com/x"},
             {"@ref": "scopus", "@href": "https://www.scopus.com/inward/record.uri?eid=2"}],
}


def scopus_page(entries, total):
    return {"search-results": {"opensearch:totalResults": str(total), "entry": entries}}


def test_scopus_parse():
    p = scopus.parse_entry(SCOPUS_ENTRY)
    assert (p.source, p.id, p.year, p.citations) == ("scopus", "85012345678", 2017, 12)
    assert p.doi == "10.1016/j.nucengdes.2017.01" and p.category == "peer_reviewed"
    assert p.authors == [] and p.venue == "Nuclear Engineering and Design"
    assert p.landing_url == "https://www.scopus.com/inward/record.uri?eid=2" and not p.is_oa
    assert scopus.parse_entry({**SCOPUS_ENTRY, "openaccessFlag": "true"}).is_oa


@pytest.mark.parametrize("code,category", [
    ("ar", "peer_reviewed"), ("re", "peer_reviewed"), ("cp", "proceedings"), ("ch", "other"),
    ("", "other")])
def test_scopus_classification(code, category):
    assert scopus.classify_entry({"subtype": code})[0] == category


def test_scopus_query_headers_and_paging():
    seen = []
    client = recorder([(200, scopus_page([SCOPUS_ENTRY] * 25, 26), {}),
                       (200, scopus_page([SCOPUS_ENTRY], 26), {})], seen)
    conn = ScopusConnector(FAKE_KEY, FAKE_TOKEN, client=client)
    assert len(list(conn.search(PROFILE))) == 26
    params = seen[0].url.params
    assert params["query"] == "TITLE-ABS-KEY(CANDU) AND PUBYEAR > 2009 AND PUBYEAR < 2021"
    assert (params["start"], params["count"], params["view"]) == ("0", "25", "STANDARD")
    assert seen[1].url.params["start"] == "25"
    headers = seen[0].headers
    assert headers["x-els-apikey"] == FAKE_KEY and headers["x-els-insttoken"] == FAKE_TOKEN
    assert headers["accept"] == "application/json"
    assert FAKE_KEY not in str(seen[0].url) and FAKE_KEY not in repr(conn)


def test_scopus_empty_result_entry_is_not_a_paper():
    seen = []
    empty = scopus_page([{"@_fa": "true", "error": "Result set was empty"}], 0)
    conn = ScopusConnector(FAKE_KEY, client=recorder([(200, empty, {})], seen))
    assert list(conn.search(PROFILE)) == []
    assert "x-els-insttoken" not in seen[0].headers


@pytest.mark.parametrize("status", [401, 403])
def test_scopus_refusal_is_explained_without_the_key(status):
    seen = []
    conn = ScopusConnector(FAKE_KEY, client=recorder([(status, {}, {})], seen))
    with pytest.raises(ConnectorError) as exc:
        list(conn.search(PROFILE))
    assert str(exc.value) == scopus.REFUSED and FAKE_KEY not in str(exc.value)


def test_scopus_lists_no_author_list_and_unreported_counts_stay_unreported():
    p = scopus.parse_entry(SCOPUS_ENTRY)
    assert p.first_author == "Lovelace A." and p.authors == [] and p.citations_reported
    bare = scopus.parse_entry({k: v for k, v in SCOPUS_ENTRY.items() if k != "citedby-count"})
    assert bare.citations == 0 and not bare.citations_reported


def test_semanticscholar_missing_count_is_not_reported():
    p = semanticscholar.parse_record({k: v for k, v in S2_PAPER.items()
                                      if k != "citationCount"})
    assert p.citations == 0 and not p.citations_reported
    assert semanticscholar.parse_record(S2_PAPER).citations_reported


def test_semanticscholar_never_asks_past_the_first_999_results():
    seen = []

    def handler(request):
        seen.append(request)
        n = int(request.url.params["limit"])
        return httpx.Response(200, json={"next": 1, "data": [S2_PAPER] * n})

    conn = SemanticScholarConnector(client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert len(list(conn.search(PROFILE))) == 999
    windows = [(int(r.url.params["offset"]), int(r.url.params["limit"])) for r in seen]
    assert all(o + n <= 999 for o, n in windows) and windows[-1] == (900, 99)
    assert conn.truncated


def test_unreported_count_is_stored_as_not_checked_and_keeps_the_stored_count(tmp_path):
    init_db(tmp_path / "t.sqlite")
    conn = connect(tmp_path / "t.sqlite")
    _store_paper(conn, semanticscholar.parse_record(S2_PAPER))
    first = conn.execute("SELECT citations, citations_updated_at FROM papers").fetchone()
    assert first["citations"] == 7 and first["citations_updated_at"]
    later = semanticscholar.parse_record({k: v for k, v in S2_PAPER.items()
                                          if k != "citationCount"})
    _store_paper(conn, later)
    row = conn.execute("SELECT citations, citations_updated_at FROM papers").fetchone()
    assert (row["citations"], row["citations_updated_at"]) == (7, first["citations_updated_at"])
    _store_paper(conn, scopus.parse_entry(
        {k: v for k, v in SCOPUS_ENTRY.items() if k != "citedby-count"}))
    row = conn.execute("SELECT citations, citations_updated_at FROM papers"
                       " WHERE source = 'scopus'").fetchone()
    assert row["citations"] == 0 and row["citations_updated_at"] is None
    conn.close()


# ---------------------------------------------------------------- registry and wiring

OPEN_NEW = ("osti", "inis", "doaj", "core")


def test_registry_capabilities_and_citation_sources():
    libs = {lib["id"]: lib for lib in LIBRARIES}
    for lib_id in OPEN_NEW + ("semanticscholar", "scopus"):
        assert lib_id in CAPABILITIES and not libs[lib_id].get("preselected")
    assert all(libs[i]["status"] == "available" for i in OPEN_NEW)
    # Not confirmed by a live search yet (S2 answered only 429; Scopus needs the owner's key).
    assert libs["semanticscholar"]["status"] == "planned"
    assert libs["scopus"]["status"] == "planned" and libs["scopus"]["tier"] == "membership"
    assert libs["nrc_adams"]["status"] == "unconfirmed"
    assert libs["elsevier"]["status"] == "planned"
    assert {"semanticscholar", "scopus"} <= CITATION_LIBRARIES
    assert not set(OPEN_NEW) & CITATION_LIBRARIES


def test_default_factory_builds_the_open_connectors(tmp_path):
    settings = Settings(database_path=tmp_path / "x.sqlite", semantic_scholar_api_key=FAKE_KEY,
                        core_api_key=FAKE_TOKEN)
    make = default_connector_factory(settings)
    names = OPEN_NEW + ("semanticscholar",)
    assert [make(i).name for i in names] == list(names)
    assert make("semanticscholar")._api_key == FAKE_KEY and make("core")._api_key == FAKE_TOKEN
    assert FAKE_KEY not in repr(settings) and FAKE_TOKEN not in repr(settings)
    with pytest.raises(ConnectorError, match="signed-in user"):
        make("scopus")


@pytest.fixture
def scopus_on(monkeypatch):
    """Scopus is 'planned' until a live test; these tests switch it on to test the wiring."""
    lib = next(lib for lib in LIBRARIES if lib["id"] == "scopus")
    monkeypatch.setitem(lib, "status", "available")


def wired_app(tmp_path, seen, responses=None):
    settings = Settings(database_path=tmp_path / "t.sqlite", app_secret_key=SECRET,
                        search_max_results=50)
    real = default_connector_factory(settings)
    responses = responses or {}

    def factory(lib, user_id=None):
        conn = real(lib, user_id=user_id)
        if lib == "scopus":
            conn._client = recorder([(200, scopus_page([SCOPUS_ENTRY], 1), {})], seen)
        elif lib in responses:
            conn._client = recorder(responses[lib], seen)
            conn._sleep, conn._max_attempts = no_sleep, 1
        return conn

    return TestClient(create_app(settings, connector_factory=factory))


def register(client, email="a@example.org"):
    client.post("/api/auth/register", json={"email": email, "password": PASSWORD})


SEARCH = {"query": "CANDU", "year_from": 2010, "document_types": ["peer_reviewed", "proceedings"]}


def test_scopus_alone_without_a_key_fails_and_with_the_users_key_works(tmp_path, scopus_on):
    seen = []
    with wired_app(tmp_path, seen) as client:
        register(client)
        body = {"libraries": ["scopus"], "profile": SEARCH}
        res = client.post("/api/search", json=body)
        assert res.status_code == 502
        assert res.json()["detail"] == "Add your Scopus API key under Membership access first"
        assert client.put("/api/membership/scopus/key", json={"key": FAKE_KEY}).status_code == 200
        r = client.put("/api/membership/scopus_insttoken/key", json={"key": FAKE_TOKEN})
        assert r.status_code == 200 and FAKE_TOKEN not in r.text
        token = next(p for p in r.json()["publishers"] if p["id"] == "scopus_insttoken")
        assert token["saved"] and token["parent"] == "scopus"
        res = client.post("/api/search", json=body)
        assert res.status_code == 200, res.text
        assert res.json()["summary"]["by_library"] == {"scopus": 1}
        assert res.json()["summary"]["library_errors"] == {}
        assert seen[0].headers["x-els-apikey"] == FAKE_KEY
        assert seen[0].headers["x-els-insttoken"] == FAKE_TOKEN
        assert FAKE_KEY not in res.text


def test_planned_scopus_is_refused_but_its_keys_can_be_saved(tmp_path):
    with wired_app(tmp_path, []) as client:
        register(client)
        assert client.post("/api/search", json={"libraries": ["scopus"],
                                                "profile": SEARCH}).status_code == 422
        assert client.put("/api/membership/scopus/key", json={"key": FAKE_KEY}).status_code == 200
        r = client.put("/api/membership/scopus_insttoken/key", json={"key": FAKE_TOKEN})
        assert r.status_code == 200


def test_another_users_scopus_key_is_not_used(tmp_path, scopus_on):
    seen = []
    with wired_app(tmp_path, seen) as client:
        register(client)
        client.put("/api/membership/scopus/key", json={"key": FAKE_KEY})
        client.post("/api/auth/logout")
        register(client, "b@example.org")
        res = client.post("/api/search", json={"libraries": ["scopus"], "profile": SEARCH})
        assert res.status_code == 502 and seen == []


def test_one_failing_library_does_not_lose_the_others(tmp_path, scopus_on):
    seen = []
    osti_page = (200, [OSTI_RECORD], {"x-total-count": "1"})
    with wired_app(tmp_path, seen, {"osti": [osti_page], "doaj": [(500, {}, {})]}) as client:
        register(client)
        res = client.post("/api/search", json={"libraries": ["scopus", "osti", "doaj"],
                                               "profile": SEARCH})
        assert res.status_code == 200, res.text
        s = res.json()["summary"]
        assert s["by_library"]["osti"] == 1
        assert s["library_errors"] == {
            "scopus": "Add your Scopus API key under Membership access first",
            "doaj": "DOAJ request failed: HTTP 500"}


def test_502_only_when_every_library_failed(tmp_path, scopus_on):
    with wired_app(tmp_path, [], {"doaj": [(500, {}, {})]}) as client:
        register(client)
        res = client.post("/api/search", json={"libraries": ["scopus", "doaj"],
                                               "profile": SEARCH})
        assert res.status_code == 502
        assert "Scopus API key" in res.json()["detail"] and "HTTP 500" in res.json()["detail"]
    with closing(connect(tmp_path / "t.sqlite")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM search_runs").fetchone()[0] == 0


def test_refresh_passes_the_owner_and_records_unavailable_libraries(env):  # noqa: F811
    sign_in(env, "a@example.org")
    cid = make_collection(env)
    with db(env) as conn:
        job = rf.queue_refresh(conn, cid, 1, 5, False)
        conn.commit()
    users = []

    def factory(lib, user_id=None):
        users.append(user_id)
        raise ConnectorError("Add your Scopus API key under Membership access first")

    rf.run_refresh_job(env.db, job, factory, 50, 30)
    done = history(env, cid)[0]
    assert users == [1]
    assert done["skipped"] == {"libraries_unavailable": {
        "openalex": "Add your Scopus API key under Membership access first"}}
    assert done["shortfalls"][0]["reason"] == "no_library_with_date_filter"


def test_refresh_with_a_failing_library_keeps_the_others_and_is_not_complete(env):  # noqa: F811
    class Failing:
        name, tier = "osti", "open"
        supported_filters = frozenset({"years"})

        def search_since(self, profile, since, budget):
            raise ConnectorError("OSTI request failed: HTTP 503")
            yield  # a generator, like the real connectors

    sign_in(env, "a@example.org")
    cid = make_collection(env)
    with db(env) as conn:
        conn.execute("UPDATE collections SET libraries = ? WHERE id = ?",
                     ('["openalex", "osti"]', cid))
        before = conn.execute("SELECT last_refreshed_at FROM collections WHERE id = ?",
                              (cid,)).fetchone()[0]
        job = rf.queue_refresh(conn, cid, 1, 5, False)
        conn.commit()

    def factory(lib, user_id=None):
        return Failing() if lib == "osti" else env.factory(lib)

    rf.run_refresh_job(env.db, job, factory, 50, 30)
    done = history(env, cid)[0]
    assert done["status"] == "partial"
    failed = next(s for s in done["shortfalls"] if s["reason"] == "library_failed")
    assert failed["libraries"] == {"osti": "OSTI request failed: HTTP 503"}
    with db(env) as conn:
        after = conn.execute("SELECT last_refreshed_at FROM collections WHERE id = ?",
                             (cid,)).fetchone()[0]
    assert after == before  # the next refresh starts from the same date


# ---------------------------------------------------------------- ScienceDirect

SD_RESULT = {
    "authors": [{"order": 2, "name": "Doe, Jane"}, {"order": 1, "name": "Roe, Ann"},
                {"order": 3, "name": ""}],
    "doi": "10.1016/J.ANUCENE.2018.01.001", "openAccess": False, "pii": "S0306454918300011",
    "publicationDate": "2018-05-01", "sourceTitle": "Annals of Nuclear Energy",
    "title": " CANDU lattice physics ", "uri": "https://www.sciencedirect.com/science/article/pii/"
    "S0306454918300011?dgcid=api_sd_search-api-endpoint#top",
}


def sd_page(results, total):
    return {"resultsFound": total, "results": results}


def test_sciencedirect_parse():
    p = sciencedirect.parse_result(SD_RESULT)
    assert (p.source, p.id, p.year, p.title) == ("elsevier", "S0306454918300011", 2018,
                                                 "CANDU lattice physics")
    assert p.doi == "10.1016/j.anucene.2018.01.001" and p.category == "peer_reviewed"
    assert p.authors == ["Roe, Ann", "Doe, Jane"] and p.venue == "Annals of Nuclear Energy"
    assert p.landing_url == ("https://www.sciencedirect.com/science/article/pii/"
                             "S0306454918300011")
    assert not p.is_oa and not p.citations_reported
    assert sciencedirect.parse_result({**SD_RESULT, "openAccess": True}).is_oa


@pytest.mark.parametrize("pii,category", [
    ("S0306454918300011", "peer_reviewed"), ("s0306454918300011", "peer_reviewed"),
    ("B9780128000000000012", "other"), ("X1", "other"), ("", "other")])
def test_sciencedirect_classification(pii, category):
    assert sciencedirect.classify_result({"pii": pii})[0] == category


def test_sciencedirect_sends_the_put_body_and_headers_and_pages_until_results_found():
    seen = []
    first = [{**SD_RESULT, "pii": f"S{i:016d}"} for i in range(100)]
    client = recorder([(200, sd_page(first, 101), {}),
                       (200, sd_page([SD_RESULT], 101), {})], seen)
    conn = ScienceDirectConnector(FAKE_KEY, FAKE_TOKEN, client=client, sleep=no_sleep)
    papers = list(conn.search(PROFILE))
    assert len(papers) == 101 and len(seen) == 2
    assert all(r.method == "PUT" for r in seen)
    bodies = [json.loads(r.content) for r in seen]
    assert bodies[0] == {"qs": "CANDU", "date": "2010-2020",
                         "display": {"offset": 0, "show": 100, "sortBy": "relevance"}}
    assert bodies[1]["display"]["offset"] == 100
    assert seen[0].headers["x-els-apikey"] == FAKE_KEY
    assert seen[0].headers["x-els-insttoken"] == FAKE_TOKEN
    assert not conn.truncated and conn.warnings == []


def test_sciencedirect_without_a_token_sends_no_token_header_and_skips_empty_records():
    seen = []
    doi_only = {"title": "doi only", "doi": "10.1016/J.X.2020.1"}
    client = recorder([(200, sd_page([SD_RESULT, {"title": "no id"}, "junk", doi_only], 4),
                        {})], seen)
    conn = ScienceDirectConnector(FAKE_KEY, client=client, sleep=no_sleep)
    assert [p.id for p in conn.search(PROFILE)] == ["S0306454918300011", "10.1016/j.x.2020.1"]
    assert "x-els-insttoken" not in seen[0].headers


def test_sciencedirect_stops_at_the_offset_cap(monkeypatch):
    monkeypatch.setattr(sciencedirect, "MAX_OFFSET", 150)
    page = [{**SD_RESULT, "pii": f"S{i:016d}"} for i in range(100)]
    seen = []
    client = recorder([(200, sd_page(page, 9999), {})] * 2, seen)
    conn = ScienceDirectConnector(FAKE_KEY, client=client, sleep=no_sleep)
    assert len(list(conn.search(PROFILE))) == 200 and len(seen) == 2
    assert conn.truncated and "at most about 250" in conn.warnings[0]


@pytest.mark.parametrize("status", [401, 403])
def test_sciencedirect_refusal_explains_access_without_the_key(status):
    client = recorder([(status, {"service-error": {"status": {"statusText": FAKE_KEY}}}, {})], [])
    conn = ScienceDirectConnector(FAKE_KEY, FAKE_TOKEN, client=client, sleep=no_sleep,
                                  max_attempts=1)
    with pytest.raises(ConnectorError) as exc:
        list(conn.search(PROFILE))
    assert str(exc.value) == sciencedirect.REFUSED
    assert FAKE_KEY not in str(exc.value) and FAKE_TOKEN not in str(exc.value)
    assert exc.value.__cause__ is None
    assert FAKE_KEY not in repr(conn)


def test_sciencedirect_skips_unsupported_types_and_long_or_empty_queries():
    seen = []
    conn = ScienceDirectConnector(FAKE_KEY, client=recorder([], seen), sleep=no_sleep)
    only_proc = SearchProfile(query="CANDU", year_from=2010, year_to=2020,
                              document_types=["proceedings"])
    assert list(conn.search(only_proc)) == [] and seen == []
    long_q = SearchProfile(query="x" * 300, year_from=2010, year_to=2020, document_types=[])
    assert list(conn.search(long_q)) == [] and seen == []
    assert "250 characters" in conn.warnings[0] and "skipped" in conn.warnings[0]
    empty = SearchProfile(query="  ", year_from=2010, year_to=2020, document_types=[])
    assert list(conn.search(empty)) == [] and seen == []
    assert "needs search words" in conn.warnings[1]


def test_sciencedirect_is_registered_but_planned_and_needs_a_user(tmp_path):
    assert CAPABILITIES["elsevier"] is not None
    lib = next(lib for lib in LIBRARIES if lib["id"] == "elsevier")
    assert lib["status"] == "planned"
    make = default_connector_factory(Settings(database_path=tmp_path / "sd.sqlite", app_secret_key=SECRET))
    with pytest.raises(ConnectorError, match="signed-in user"):
        make("elsevier")


@pytest.fixture
def elsevier_on(monkeypatch):
    lib = next(lib for lib in LIBRARIES if lib["id"] == "elsevier")
    monkeypatch.setitem(lib, "status", "available")


SD_ONE = {"elsevier": [(200, sd_page([SD_RESULT], 1), {})]}
SD_BODY = {"libraries": ["elsevier"], "profile": SEARCH}
OTHER_KEY = "fake-elsevier-key-4444eeee5555ffff"
OTHER_TOKEN = "fake-insttoken-6666aaaa7777bbbb"


def test_sciencedirect_needs_a_key_then_falls_back_to_the_scopus_key(tmp_path, elsevier_on):
    seen = []
    with wired_app(tmp_path, seen, SD_ONE) as client:
        register(client)
        res = client.post("/api/search", json=SD_BODY)
        assert res.status_code == 502
        assert res.json()["detail"] == ("Add your Elsevier (or Scopus) API key under "
                                        "Membership access first")
        client.put("/api/membership/scopus/key", json={"key": FAKE_KEY})
        client.put("/api/membership/scopus_insttoken/key", json={"key": FAKE_TOKEN})
        res = client.post("/api/search", json=SD_BODY)
        assert res.status_code == 200, res.text
        assert res.json()["summary"]["by_library"] == {"elsevier": 1}
        assert seen[0].headers["x-els-apikey"] == FAKE_KEY
        assert seen[0].headers["x-els-insttoken"] == FAKE_TOKEN
        assert FAKE_KEY not in res.text and FAKE_TOKEN not in res.text


def test_sciencedirect_own_key_wins_and_never_takes_the_scopus_token(tmp_path, elsevier_on):
    seen = []
    with wired_app(tmp_path, seen, SD_ONE) as client:
        register(client)
        client.put("/api/membership/scopus/key", json={"key": FAKE_KEY})
        client.put("/api/membership/scopus_insttoken/key", json={"key": FAKE_TOKEN})
        client.put("/api/membership/elsevier/key", json={"key": OTHER_KEY})
        res = client.post("/api/search", json=SD_BODY)
        assert res.status_code == 200, res.text
        assert seen[0].headers["x-els-apikey"] == OTHER_KEY
        assert "x-els-insttoken" not in seen[0].headers


def test_sciencedirect_own_token_goes_with_its_own_key(tmp_path, elsevier_on):
    seen = []
    with wired_app(tmp_path, seen, SD_ONE) as client:
        register(client)
        client.put("/api/membership/elsevier/key", json={"key": OTHER_KEY})
        r = client.put("/api/membership/elsevier_insttoken/key", json={"key": OTHER_TOKEN})
        assert r.status_code == 200 and OTHER_TOKEN not in r.text
        res = client.post("/api/search", json=SD_BODY)
        assert res.status_code == 200, res.text
        assert seen[0].headers["x-els-insttoken"] == OTHER_TOKEN
