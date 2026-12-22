"""Connector interface. Every library (open or membership) implements this."""

import time
from collections.abc import Callable, Iterator
from typing import Protocol

import httpx

from ..models import Paper, SearchProfile

# Filters a SearchProfile can ask for (the period is always requested).
FILTERS = ("years", "document_types", "languages", "countries", "topics")
RETRY_STATUSES = (429, 500, 502, 503, 504)


class ConnectorError(RuntimeError):
    """Raised for failed requests. Messages never contain keys or request parameters."""


class RequestBudget:
    """Requests a job may still send. `take()` is called before each request: it counts the
    request (and calls `on_take`, so the count can be saved before anything is sent) or
    returns False once the limit is reached, and the caller then stops."""

    def __init__(self, limit: int, used: int = 0,
                 on_take: Callable[[int], None] | None = None) -> None:
        self.limit, self.used, self.on_take = limit, used, on_take
        self.exhausted = False

    def take(self) -> bool:
        if self.used >= self.limit:
            self.exhausted = True
            return False
        self.used += 1
        if self.on_take is not None:
            self.on_take(self.used)
        return True


class Connector(Protocol):
    name: str
    tier: str  # "open" or "membership"
    # Subset of FILTERS the source can really apply. Anything else is reported, never guessed.
    supported_filters: frozenset[str]
    # Reference types (models.DOCUMENT_TYPES) the source can return. A connector without it
    # is reported as "capability not recorded", never assumed to supply a type.
    supported_categories: frozenset[str]
    # Result orders the source can apply (SearchProfile.sort). A connector without it is read
    # as {"relevance"}: it keeps its own order and a citation sort is reported as unapplied.
    supported_sorts: frozenset[str]

    def search(self, profile: SearchProfile) -> Iterator[Paper]: ...


class ConnectorFactory(Protocol):
    """Builds the connector for one library. `user_id` is the signed-in user (or a collection's
    owner); only membership libraries use it, to load that user's own saved key. Raises
    KeyError for an unknown library and ConnectorError when the library cannot be used."""

    def __call__(self, library_id: str, user_id: int | None = None) -> Connector: ...


MAX_RETRY_WAIT = 60.0  # seconds; the downloader caps its waits the same way


def get_with_retry(
    client: httpx.Client,
    url: str,
    params: dict,
    label: str,
    sleep: Callable[[float], None] = time.sleep,
    max_attempts: int = 5,
    headers: dict | None = None,
    time_limit: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> httpx.Response:
    """GET with the retries of `request_with_retry`."""
    return request_with_retry(client, "GET", url, label, sleep, max_attempts, headers=headers,
                              params=params, time_limit=time_limit, clock=clock)


def request_with_retry(
    client: httpx.Client,
    method: str,
    url: str,
    label: str,
    sleep: Callable[[float], None] = time.sleep,
    max_attempts: int = 5,
    headers: dict | None = None,
    params: dict | None = None,
    json: dict | None = None,
    time_limit: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> httpx.Response:
    """Send one request, retrying 429/5xx and transport errors; honours a numeric Retry-After.

    `time_limit` bounds the whole call, tries and waits included: each request gets only the
    time left as its timeout, and no wait or new try starts once it is used up.
    The error text carries only the library label and status, never the URL or parameters.
    """
    error = "unknown error"
    end = clock() + time_limit if time_limit is not None else None
    for attempt in range(1, max_attempts + 1):
        response = None
        left = end - clock() if end is not None else None
        if left is not None and left <= 0:
            error = f"{error}; out of time" if attempt > 1 else "out of time"
            break
        try:
            kw = {"timeout": left} if left is not None else {}
            if method.upper() == "GET" and json is None:
                # Plain .get keeps wrappers such as OSTI's rate-limit pacer in the path.
                response = client.get(url, params=params, headers=headers, **kw)
            else:
                if json is not None:
                    kw["json"] = json
                response = client.request(method, url, params=params, headers=headers, **kw)
        except httpx.TransportError as exc:
            error = type(exc).__name__
        else:
            if response.status_code == 200:
                return response
            error = f"HTTP {response.status_code}"
            if response.status_code not in RETRY_STATUSES:
                break
        if attempt < max_attempts:
            retry_after = response.headers.get("Retry-After") if response is not None else None
            wait = retry_wait(retry_after, attempt, label, error)
            if end is not None and clock() + wait >= end:
                error = f"{error}; out of time"  # the wait alone would pass the limit
                break
            sleep(wait)
    raise ConnectorError(f"{label} request failed: {error}")


def retry_wait(retry_after: str | None, attempt: int, label: str, error: str) -> float:
    """Seconds to wait before the next try. A numeric Retry-After is honoured up to
    MAX_RETRY_WAIT; a longer one (a daily or hourly limit) fails the request at once, so a
    search reports the limit instead of hanging until it resets."""
    if retry_after is None or not retry_after.strip().isdigit():
        return 2.0 * attempt
    wait = float(retry_after)
    if wait > MAX_RETRY_WAIT:
        raise ConnectorError(f"{label} request failed: {error}; the library asks to wait "
                             f"{_duration(wait)} before the next request (a usage limit). "
                             "Try again later.")
    return wait


def _duration(seconds: float) -> str:
    if seconds >= 5400:
        return f"about {round(seconds / 3600)} hours"
    return f"about {max(1, round(seconds / 60))} minutes"


def user_agent(contact_email: str | None) -> str:
    return f"BAYAN/0.1 (mailto:{contact_email})" if contact_email else "BAYAN/0.1"
