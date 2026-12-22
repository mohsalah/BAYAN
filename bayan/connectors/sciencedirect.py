"""ScienceDirect connector (Elsevier ScienceDirect Search API V2) with the user's own key.

The same dev.elsevier.com key as Scopus works here when the user's institution is entitled.
Off campus, Elsevier also needs an institutional token, which only the library can request.
The key and token go only into request headers, never into errors, logs or results.
Field names follow Elsevier's documented V2 response; no live call could be made without an
entitled key, so the parsing is checked against fixtures only. Full text is not fetched here:
the user opens it through their library proxy.
"""

import time
from collections.abc import Callable, Iterator
from urllib.parse import urlsplit, urlunsplit

import httpx

from ..models import Paper, SearchProfile
from .base import ConnectorError, request_with_retry

BASE_URL = "https://api.elsevier.com/content/search/sciencedirect"
PAGE_SIZE = 100  # the largest `show` the API takes
MAX_OFFSET = 6000  # the API's largest `offset`
QUERY_LIMIT = 250  # the API's longest `qs`
REFUSED = ("ScienceDirect refused the key: it needs an Elsevier API key from dev.elsevier.com "
           "and institutional access (campus network/VPN, or an institutional token that your "
           "library requests from Elsevier)")


def classify_result(result: dict) -> tuple[str, str]:
    """ScienceDirect gives no article type, so the category comes from the PII alone:
    S... is an item in a journal (Elsevier journals are peer reviewed), B... a book chapter."""
    pii = (result.get("pii") or "").upper()
    if pii.startswith("S"):
        return "peer_reviewed", ("journal item (PII starts with S); ScienceDirect gives no "
                                 "article type, so editorials and errata are not told apart")
    if pii.startswith("B"):
        return "other", "book chapter (PII starts with B)"
    return "other", "ScienceDirect gives no article type and the PII is not recognised"


def can_return(profile: SearchProfile) -> bool:
    types = profile.document_types
    return not types or bool({"peer_reviewed", "other"} & set(types))


def build_body(profile: SearchProfile, offset: int) -> dict:
    body: dict = {"date": f"{profile.year_from}-{profile.year_to}",
                  "display": {"offset": offset, "show": PAGE_SIZE, "sortBy": "relevance"}}
    body["qs"] = profile.query.strip()
    return body


def _clean_url(url: str) -> str:
    """Drop the tracking query (`?dgcid=...`) Elsevier adds to article links."""
    if not url:
        return ""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _authors(result: dict) -> list[str]:
    raw = result.get("authors") or []
    if not isinstance(raw, list):
        return []
    named = [a for a in raw if isinstance(a, dict) and (a.get("name") or "").strip()]
    named.sort(key=lambda a: a.get("order") if isinstance(a.get("order"), int) else 10**6)
    return [a["name"].strip() for a in named]


def parse_result(result: dict) -> Paper:
    date = result.get("publicationDate") or ""
    authors = _authors(result)
    category, basis = classify_result(result)
    pii = result.get("pii") or ""
    doi = (result.get("doi") or "").lower()
    return Paper(
        source="elsevier",
        id=pii or doi,  # a record without a PII is kept under its DOI
        doi=doi,
        title=(result.get("title") or "").strip(),
        year=int(date[:4]) if date[:4].isdigit() else None,
        native_type="book chapter" if pii.upper().startswith("B") else "journal item",
        category=category,
        category_basis=basis,
        venue=result.get("sourceTitle") or "",
        first_author=authors[0] if authors else "",
        authors=authors,
        citations=0,
        citations_reported=False,  # ScienceDirect does not report citation counts
        is_oa=result.get("openAccess") is True,
        landing_url=_clean_url(result.get("uri") or ""),
    )


class ScienceDirectConnector:
    name = "elsevier"  # the library id in libraries.py
    tier = "membership"
    # Years go into the request; document types come from classifying every record.
    supported_filters = frozenset({"years", "document_types"})
    supported_categories = frozenset({"peer_reviewed", "other"})
    supported_sorts = frozenset({"relevance"})

    def __init__(
        self,
        api_key: str,
        insttoken: str | None = None,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        max_attempts: int = 5,
    ) -> None:
        self._api_key = api_key
        self._insttoken = insttoken
        self._client = client or httpx.Client(timeout=60)
        self._sleep = sleep
        self._max_attempts = max_attempts
        self.warnings: list[str] = []
        self.truncated = False

    def __repr__(self) -> str:  # never show the key
        return "ScienceDirectConnector()"

    def search(self, profile: SearchProfile) -> Iterator[Paper]:
        if not can_return(profile):
            return
        query = profile.query.strip()
        if not query:
            self.warnings.append("ScienceDirect needs search words; it was skipped for a "
                                 "search without a query.")
            return
        if len(query) > QUERY_LIMIT:
            # Cutting could split a word, phrase or Boolean group and change the search.
            self.warnings.append(f"ScienceDirect takes at most {QUERY_LIMIT} characters of "
                                 f"query (this one has {len(query)}); it was skipped. "
                                 "Shorten the query to search it.")
            return
        headers = {"X-ELS-APIKey": self._api_key, "Accept": "application/json",
                   "Content-Type": "application/json"}
        if self._insttoken:
            headers["X-ELS-Insttoken"] = self._insttoken
        offset = 0
        while True:
            try:
                response = request_with_retry(
                    self._client, "PUT", BASE_URL, "ScienceDirect", self._sleep,
                    self._max_attempts, headers=headers, json=build_body(profile, offset))
            except ConnectorError as exc:
                if any(f"HTTP {c}" in str(exc) for c in (401, 403)):
                    raise ConnectorError(REFUSED) from None
                raise
            data = response.json()
            if not isinstance(data, dict):
                data = {}
            raw = data.get("results")
            raw = raw if isinstance(raw, list) else []
            for result in raw:
                if isinstance(result, dict) and (result.get("pii") or result.get("doi")):
                    yield parse_result(result)
            offset += len(raw)  # the server pages over every record, kept or not
            found = data.get("resultsFound")
            if not raw or (isinstance(found, int) and offset >= found):
                return
            if offset > MAX_OFFSET:
                self.truncated = True
                cap = MAX_OFFSET + PAGE_SIZE
                self.warnings.append(f"ScienceDirect returns at most about {cap} results per "
                                     "search; narrow the search.")
                return
