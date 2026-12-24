"""FastAPI app: accounts, library/language reference data, search runs and a small web UI."""

import csv
import hmac
import io
import json
import logging
import shutil
import sqlite3
import threading
import time
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, ValidationError, field_validator
from pypdf import PdfReader

from . import __version__, twofactor
from . import collection as coll
from . import refresh as rf
from .analysis import MAX_GAP_TEXT, build_packet, gap_prompt, proposal_prompt
from .auth import (
    DUMMY_HASH,
    check_password_policy,
    create_session,
    end_session,
    hash_password,
    normalize_email,
    user_for_token,
    verify_password,
)
from .citations import to_bibtex, to_ris
from .concepts import (
    CONCEPT_TYPES,
    TYPE_LABELS,
    build_nodes,
    merge_nodes,
    normalize,
    run_concept_job,
    split_member,
)
from .concepts import result_record as concept_record
from .config import Settings, load_settings
from .connectors import (
    ArxivConnector,
    ConnectorError,
    CoreConnector,
    CrossrefConnector,
    DoajConnector,
    EuropePMCConnector,
    InisConnector,
    OpenAlexConnector,
    OstiConnector,
    ScienceDirectConnector,
    ScopusConnector,
    SemanticScholarConnector,
)
from .connectors.base import Connector, ConnectorFactory
from .connectors.openalex import LOOKUP_BATCH
from .db import connect, init_db
from .doctypes import type_key, type_report
from .downloads import (
    DOWNLOADED,
    NEEDS_ACCESS,
    PENDING,
    REASONS,
    Fetcher,
    _plain,
    finalize_pdf,
    new_part,
    now_iso,
    pdf_path,
    pdf_sink,
    public_record,
    quarantine_path,
    record_verdict,
    remove_stale_parts,
    resume_stale_jobs,
    run_download_job,
)
from .export import safe_cell, to_csv, to_xlsx
from .ideas import NOTE as IDEA_NOTE
from .ideas import idea_record, run_idea_job
from .libraries import EXTRA_KEYS, LIBRARIES, key_publishers
from .library import (
    BACKFILL_KIND,
    MAX_BACKFILL_REQUESTS,
    ExportQuery,
    LibraryQuery,
    backfill_candidates,
    backfill_view,
    citations_stale,
    coverage,
    current_year,
    library_key_set,
    local_unapplied,
    new_backfill_payload,
    open_backfill,
    put_local_first,
    query_from_profile,
    resume_stale_backfills,
    run_backfill_job,
    save_local_run,
    search_library,
    stale_cutoff,
)
from .manuals import (
    add_to_run,
    clean_title,
    new_manual_id,
    owns_manual,
    rename_manual,
    store_manual,
    title_from_url,
)
from .mapgaps import MAX_MIN_PAPERS, MIN_PAPERS, topic_hints
from .mapgaps import analyse as map_gaps
from .membership import (
    EXAMPLE_DOI,
    InvalidInput,
    SecretNotConfigured,
    build_link,
    clean_key,
    delete_key,
    delete_template,
    get_template,
    get_user_keys,
    key_status,
    paper_proxy_link,
    save_key,
    save_template,
    secret_problem,
    validate_template,
)
from .models import (
    CATEGORY_INFO,
    LANGUAGES,
    USER_SOURCE,
    language_key,
    language_name,
    normalize_document_types,
)
from .network import velocity
from .pages import INDEX_NOTES, clear_pages, page_list, page_text, search_pages
from .planner import (
    PLANNER_NOTE,
    Plan,
    PlanRequest,
    TopicLookup,
    make_plan,
    plan_record,
    save_edit,
)
from .reader import (
    DIMENSION_LABELS,
    AnthropicReader,
    ReaderClient,
    ReaderError,
    evidence_rows,
    result_record,
    run_reader_job,
)
from .regions import regions_of, regions_payload
from .search import SearchRequest, geo_status, paper_row_to_dict, run_search
from .topics import (
    MAX_MAIN,
    MAX_MAPPED,
    MAX_OWN_TOPICS,
    MAX_SUB,
    MAX_TOPIC_CHARS,
    clean_own_topics,
    labels_for,
    latest_map,
    map_record,
    run_area,
    run_topic_job,
    scope_papers,
    suggest,
)
from .topics import NOTE as TOPIC_NOTE
from .translate import (
    MACHINE_LABEL,
    NOT_CONFIGURED_MESSAGE,
    OCR_MISSING_MESSAGE,
    SCANNED_MIN_CHARS,
    TARGETS,
    Engine,
    EngineError,
    NotConfigured,
    RateLimited,
    TranslateError,
    cached_or_translate,
    charge,
    check_pair,
    delete_glossary_term,
    detect_language,
    engine_from_settings,
    glossary_for,
    list_glossary,
    ocr_available,
    ocr_page,
    parse_pages,
    save_glossary_term,
)

COOKIE = "bayan_session"
STATIC = Path(__file__).parent / "static"
LOCALES = Path(__file__).parent / "locales"
# Policy for served PDFs (see download_file): no other site may frame the file and it may
# not submit forms. default-src/object-src 'none' are left out on purpose: they stop
# Chrome's built-in PDF viewer from showing the file.
PDF_CSP = "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"


def _pdf_filename(paper_id: str) -> str:
    """A plain file name for Content-Disposition, built from the paper id."""
    stem = "".join(c if c.isalnum() or c in "-_." else "_" for c in paper_id).strip("._")
    return f"{stem[:80] or 'paper'}.pdf"


log = logging.getLogger("bayan.api")


# Any password longer than this is refused before hashing (new ones are capped lower).
PASSWORD_FIELD_MAX = 1024
Password = Annotated[str, Field(max_length=PASSWORD_FIELD_MAX)]


class Credentials(BaseModel):
    email: str = Field(max_length=320)
    password: Password
    invite_code: str | None = Field(default=None, max_length=200)


class TwoFactorLogin(BaseModel):
    challenge: str = Field(min_length=1, max_length=200)
    code: str = Field(min_length=1, max_length=40)


class CodeBody(BaseModel):
    code: str = Field(min_length=1, max_length=40)


class DisableTwoFactor(BaseModel):
    password: Password
    code: str = Field(min_length=1, max_length=40)


class PasswordBody(BaseModel):
    password: Password


class ForgotPassword(BaseModel):
    email: str = Field(max_length=320)
    code: str = Field(min_length=1, max_length=40)
    new_password: Password


class ChangePassword(BaseModel):
    current_password: Password
    new_password: Password


# "Forgot password?" tries allowed per email and per client address in one window.
FORGOT_LIMIT = 5
FORGOT_WINDOW_SECONDS = 15 * 60
CODE_CHECK_LIMIT = 10  # code checks per account per window
LOOPBACK_CLIENTS = frozenset({"127.0.0.1", "::1", "unknown"})
FORGOT_FAILED = "Email or code is not right"
# Failed sign-ins allowed per email and per client address in one window.
LOGIN_EMAIL_LIMIT = 10
LOGIN_CLIENT_LIMIT = 40
INVITE_CLIENT_LIMIT = 10  # wrong invite codes per client per window
INVITE_GLOBAL_LIMIT = 50  # wrong invite codes from everybody per window
LOGIN_FAILED = "Wrong email or password"
TOO_MANY = "Too many tries. Wait 15 minutes and try again."
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _origin_host(value: str) -> str | None:
    """host[:port] of an Origin or Referer value, lower case; None when it has none."""
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return None
    return parts.netloc.lower() or None


class PaperRef(BaseModel):
    source: str
    id: str


class BackfillRequest(BaseModel):
    # OpenAlex requests this job may send (each looks up to 50 works by ID or DOI).
    max_requests: int = Field(default=20, ge=1, le=MAX_BACKFILL_REQUESTS)


class LibraryRunRequest(BaseModel):
    """A local-library search to save as a run (same filters as GET /api/library/search)."""

    query: str = Field(default="", max_length=1000)
    year_from: int | None = None
    year_to: int | None = None
    types: list[str] = Field(default_factory=list)
    languages: list[str] = Field(default_factory=list)
    sort: Literal["relevance", "citations", "velocity", "local_citations"] = "relevance"
    limit: int = Field(default=50, ge=1, le=500)


class CollectionCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    # Optional: start from this run (its papers and its search profile).
    from_run: int | None = None


class CollectionPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)


class CollectionRun(BaseModel):
    run_id: int


class CollectionPapers(BaseModel):
    add: list[PaperRef] = Field(default_factory=list, max_length=500)
    remove: list[PaperRef] = Field(default_factory=list, max_length=500)


class CollectionExport(LibraryRunRequest):
    format: Literal["csv", "xlsx"] = "csv"
    limit: int = Field(default=5000, ge=1, le=5000)


class FoundationFetch(BaseModel):
    min_cocite: int = Field(default=3, ge=1, le=1000)
    # OpenAlex requests (each looks up to 50 works by ID).
    max_requests: int = Field(default=2, ge=1, le=10)


class RefreshRequest(BaseModel):
    # Requests this refresh may send in all: search pages for new papers plus ID lookups
    # (50 works each) for stale citation counts.
    max_requests: int = Field(default=30, ge=1, le=rf.MAX_REFRESH_REQUESTS)
    citations: bool = True


class DownloadRequest(BaseModel):
    run_id: int
    papers: list[PaperRef] = Field(min_length=1, max_length=50)


class ReadRequest(BaseModel):
    run_id: int
    papers: list[PaperRef] = Field(min_length=1, max_length=20)


class ConceptMergeRequest(BaseModel):
    run_id: int
    keys: list[str] = Field(min_length=2, max_length=50)


class ConceptSplitRequest(BaseModel):
    run_id: int
    key: str = Field(min_length=1, max_length=200)


class NormalizeRequest(BaseModel):
    run_id: int
    fresh: bool = False


class IdeaRequest(BaseModel):
    run_id: int
    background: str = Field(min_length=1, max_length=MAX_GAP_TEXT)
    papers: list[PaperRef] = Field(default_factory=list, max_length=40)
    idea_count: int = Field(default=3, ge=1, le=5)
    proposal_count: int = Field(default=2, ge=1, le=5)
    brainstorm: bool = True


class TopicTopic(BaseModel):
    title: str = Field(min_length=1, max_length=MAX_TOPIC_CHARS)
    subtopics: list[str] = Field(default_factory=list, max_length=MAX_SUB)


class TopicRequest(BaseModel):
    run_id: int
    scope: Literal["all", "selected"] = "all"
    papers: list[PaperRef] = Field(default_factory=list, max_length=MAX_MAPPED)
    own_topics: list[str] = Field(default_factory=list, max_length=MAX_OWN_TOPICS)
    # A structure the researcher chose from the suggestion (ticked and added topics). When
    # given, the mapping skips the taxonomy step and uses it as it is.
    taxonomy: list[TopicTopic] | None = Field(default=None, max_length=MAX_MAIN + MAX_OWN_TOPICS)

    @field_validator("own_topics")
    @classmethod
    def _own(cls, values: list[str]) -> list[str]:
        if any(len(v) > MAX_TOPIC_CHARS for v in values):
            raise ValueError(f"each topic of interest has at most {MAX_TOPIC_CHARS} characters")
        return values


class ExportRequest(BaseModel):
    format: Literal["csv", "xlsx", "bibtex", "ris"] = "csv"
    # None exports every paper of the run; otherwise only these (they must belong to the run).
    papers: list[PaperRef] | None = Field(default=None, max_length=500)


class ManualUrl(BaseModel):
    url: str = Field(min_length=1, max_length=2048)
    title: str = Field(default="", max_length=300)
    run_id: int | None = None  # None = personal manuals collection only


class ManualTitle(BaseModel):
    title: str = Field(min_length=1, max_length=300)


class ManualToRun(BaseModel):
    paper_id: str = Field(min_length=1, max_length=100)


class GapRequest(BaseModel):
    papers: list[PaperRef] = Field(min_length=1, max_length=500)
    gap_count: int = Field(default=3, ge=1, le=5)
    question: str = Field(default="", max_length=1000)
    run_id: int | None = None


class ProposalRequest(BaseModel):
    papers: list[PaperRef] = Field(min_length=1, max_length=500)
    proposal_count: int = Field(default=1, ge=1, le=5)
    gap_text: str = Field(min_length=1, max_length=MAX_GAP_TEXT)
    question: str = Field(default="", max_length=1000)
    run_id: int | None = None


class KeyBody(BaseModel):
    # Deliberately unconstrained: a pydantic length error would echo the key in its 422 body.
    key: Any = None


class TemplateBody(BaseModel):
    template: Any = None


class ProxyLinkRequest(BaseModel):
    doi: str | None = Field(default=None, max_length=300)
    url: str | None = Field(default=None, max_length=2048)
    template: Any = None  # preview with an unsaved template; default is the saved one


MAX_PDF_PAGES = 50  # pages per translate request


class TranslateText(BaseModel):
    text: str = Field(max_length=200000)  # the configured per-request limit is applied later
    source_language: str = Field(default="auto", max_length=10)
    target_language: str = Field(max_length=10)


class TranslatePaper(BaseModel):
    source: str
    id: str
    source_language: str = Field(default="auto", max_length=10)
    target_language: str = Field(max_length=10)


class TranslatePdf(TranslatePaper):
    pages: str | None = Field(default=None, max_length=100)  # e.g. "1-3,5"; None = all


class GlossaryTerm(BaseModel):
    source_language: str = Field(max_length=10)
    target_language: str = Field(max_length=10)
    source_term: str = Field(max_length=300)
    target_term: str = Field(max_length=300)


CATEGORY_LABELS = {c["id"]: c["label"] for c in CATEGORY_INFO}


def default_connector_factory(settings: Settings) -> ConnectorFactory:
    def make(library_id: str, user_id: int | None = None) -> Connector:
        """A connector for one library. `user_id` is needed only by membership libraries,
        which use that user's own saved key."""
        if library_id == "openalex":
            return OpenAlexConnector(
                api_key=settings.openalex_api_key, contact_email=settings.contact_email
            )
        if library_id == "crossref":
            return CrossrefConnector(contact_email=settings.contact_email)
        if library_id == "arxiv":
            return ArxivConnector(contact_email=settings.contact_email)
        if library_id == "europepmc":
            return EuropePMCConnector(contact_email=settings.contact_email)
        if library_id == "osti":
            return OstiConnector(contact_email=settings.contact_email)
        if library_id == "inis":
            return InisConnector(contact_email=settings.contact_email)
        if library_id == "doaj":
            return DoajConnector(contact_email=settings.contact_email)
        if library_id == "semanticscholar":
            return SemanticScholarConnector(api_key=settings.semantic_scholar_api_key,
                                            contact_email=settings.contact_email)
        if library_id == "core":
            return CoreConnector(api_key=settings.core_api_key,
                                 contact_email=settings.contact_email)
        if library_id == "scopus":
            return scopus_connector(settings, user_id)
        if library_id == "elsevier":
            return sciencedirect_connector(settings, user_id)
        raise KeyError(library_id)

    return make


def scopus_connector(settings: Settings, user_id: int | None) -> ScopusConnector:
    """Scopus with the user's own saved key and optional institutional token."""
    if user_id is None:
        raise ConnectorError("Scopus is searched only with a signed-in user's own key")
    # The factory has no request connection, so this opens one short-lived connection and
    # reads both secrets with one query.
    keys = get_user_keys(user_id, ["scopus", "scopus_insttoken"], settings)
    if not keys["scopus"]:
        raise ConnectorError("Add your Scopus API key under Membership access first")
    return ScopusConnector(keys["scopus"], keys["scopus_insttoken"])


def sciencedirect_connector(settings: Settings, user_id: int | None) -> ScienceDirectConnector:
    """ScienceDirect with the user's own Elsevier key; the saved Scopus key and token are used
    when no Elsevier ones are saved, since one Elsevier developer key covers both APIs."""
    if user_id is None:
        raise ConnectorError("ScienceDirect is searched only with a signed-in user's own key")
    keys = get_user_keys(user_id, ["elsevier", "elsevier_insttoken", "scopus",
                                   "scopus_insttoken"], settings)
    api_key = keys["elsevier"] or keys["scopus"]
    if not api_key:
        raise ConnectorError("Add your Elsevier (or Scopus) API key under Membership access "
                             "first")
    # The token belongs with the key it was issued for, so it falls back only with the key.
    token = keys["elsevier_insttoken"] if keys["elsevier"] else keys["scopus_insttoken"]
    return ScienceDirectConnector(api_key, token)


def reader_key_ok(key: str | None) -> bool:
    """A real-looking key, not empty and not the .env.example placeholder."""
    return bool(key) and not key.lower().startswith(("your-", "change-me"))


def create_app(
    settings: Settings | None = None, connector_factory: ConnectorFactory | None = None,
    fetcher: Fetcher | None = None, translator: Engine | None = None,
    reader: ReaderClient | None = None, planner: ReaderClient | None = None,
    topic_lookup: TopicLookup | None = None, concept_client: ReaderClient | None = None,
    ideas_client: ReaderClient | None = None, topics_client: ReaderClient | None = None,
) -> FastAPI:
    settings = settings or load_settings()
    if reader is None and reader_key_ok(settings.anthropic_api_key):
        reader = AnthropicReader(settings.anthropic_api_key, settings.model_reader,
                                 settings.reader_effort)
    if planner is None and reader_key_ok(settings.anthropic_api_key):
        planner = AnthropicReader(settings.anthropic_api_key, settings.model_planner,
                                  settings.planner_effort, max_tokens=16000)
    if concept_client is None and reader_key_ok(settings.anthropic_api_key):
        concept_client = AnthropicReader(settings.anthropic_api_key, settings.model_concepts,
                                         settings.concepts_effort)
    if ideas_client is None and reader_key_ok(settings.anthropic_api_key):
        ideas_client = AnthropicReader(settings.anthropic_api_key, settings.model_ideas,
                                       settings.ideas_effort)
    if topics_client is None and reader_key_ok(settings.anthropic_api_key):
        topics_client = AnthropicReader(settings.anthropic_api_key, settings.model_topics,
                                        settings.topics_effort)
    topic_lookup = topic_lookup or OpenAlexConnector(
        api_key=settings.openalex_api_key, contact_email=settings.contact_email)
    translator = translator or engine_from_settings(settings.translate_url,
                                                    settings.translate_api_key)
    fetcher = fetcher or Fetcher(host_delay=settings.download_host_delay,
                                 max_retries=settings.download_retries,
                                 contact_email=settings.contact_email)
    make_connector = connector_factory or default_connector_factory(settings)

    def lookup_connector():
        """The OpenAlex connector used to look works up by ID (backfill)."""
        conn = make_connector("openalex")
        if not hasattr(conn, "lookup"):
            raise HTTPException(503, "OpenAlex lookups are not available")
        return conn

    def resume_loop(stop: threading.Event) -> None:
        """Continue interrupted download jobs and clear their leftover `.part` files."""
        while True:
            try:
                remove_stale_parts(settings.pdf_root)
                resume_stale_jobs(settings.database_path, fetcher, settings)
            except Exception as exc:  # keep checking; a failed pass is retried next time
                log.warning("job resume pass failed: %s", type(exc).__name__)
            if stop.wait(settings.job_resume_interval):
                return

    def run_refreshes() -> list[int]:
        """Queued automatic refreshes, and refreshes interrupted by a restart."""
        return rf.run_waiting_refreshes(settings.database_path, make_connector,
                                        settings.search_max_results,
                                        settings.citations_max_age_days,
                                        settings.job_stale_seconds)

    def backfill_loop(stop: threading.Event) -> None:
        """Continue interrupted backfill jobs (a thread of its own: they can run for minutes)."""
        while True:
            try:
                resume_stale_backfills(settings.database_path, lookup_connector,
                                       settings.job_stale_seconds)
            except Exception as exc:
                log.warning("backfill resume pass failed: %s", type(exc).__name__)
            if stop.wait(settings.job_resume_interval):
                return

    def refresh_loop(stop: threading.Event) -> None:
        """Queue automatic refreshes when BAYAN_AUTO_REFRESH_DAYS is set, run them, and
        continue interrupted refreshes (their own thread, so backfills are not held up)."""
        while True:
            try:
                if settings.auto_refresh_days > 0:
                    with closing(connect(settings.database_path)) as conn:
                        rf.queue_auto_refreshes(conn, settings.auto_refresh_days,
                                                settings.auto_refresh_max_requests)
                run_refreshes()
            except Exception as exc:
                log.warning("refresh pass failed: %s", type(exc).__name__)
            if stop.wait(settings.job_resume_interval):
                return

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        init_db(settings.database_path)
        if settings.admin_emails:
            with closing(connect(settings.database_path)) as conn:
                marks = ",".join("?" * len(settings.admin_emails))
                conn.execute(f"UPDATE users SET is_admin = 1 WHERE email IN ({marks})",
                             settings.admin_emails)
                conn.commit()
        stop = threading.Event()
        workers = []
        if settings.job_resume_interval > 0:
            for target, name in ((resume_loop, "bayan-job-resume"),
                                 (backfill_loop, "bayan-backfill-resume"),
                                 (refresh_loop, "bayan-refresh")):
                workers.append(threading.Thread(target=target, args=(stop,), daemon=True,
                                                name=name))
                workers[-1].start()
        yield
        stop.set()
        for worker in workers:
            worker.join(timeout=5)

    app = FastAPI(title="BAYAN", version=__version__, lifespan=lifespan)

    @app.middleware("http")
    async def same_origin_only(request: Request, call_next):
        """Refuse state-changing API calls that a browser sent from another site.

        Browsers add Origin (or at least Referer) to cross-site POSTs; a request with neither
        comes from a script or the command line, which cannot ride on the user's cookie.
        """
        if request.method in UNSAFE_METHODS and request.url.path.startswith("/api/"):
            source = request.headers.get("origin") or request.headers.get("referer")
            if source:
                expected = (request.headers.get("x-forwarded-host")
                            or request.headers.get("host") or "").split(",")[0].strip().lower()
                if (_origin_host(source) != expected
                        and _origin_host(source) not in settings.public_origins):
                    return JSONResponse({"detail": "Request from another site was refused"},
                                        status_code=403)
        return await call_next(request)

    def get_conn():
        conn = connect(settings.database_path)
        try:
            yield conn
        finally:
            conn.close()

    Conn = Annotated[sqlite3.Connection, Depends(get_conn)]

    def session_token(request: Request) -> str | None:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip() or None
        return request.cookies.get(COOKIE)

    def current_user(request: Request, conn: Conn) -> sqlite3.Row:
        token = session_token(request)
        user = user_for_token(conn, token) if token else None
        if user is None:
            raise HTTPException(401, "Not signed in")
        return user

    User = Annotated[sqlite3.Row, Depends(current_user)]

    def require_admin(user: User) -> sqlite3.Row:
        if not user["is_admin"]:
            raise HTTPException(403, "Only an administrator can do this")
        return user

    Admin = Annotated[sqlite3.Row, Depends(require_admin)]

    def client_of(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def cookie_secure(request: Request) -> bool:
        """Mark the session cookie Secure when set, or when the page came over https.

        BAYAN_COOKIE_SECURE=1/0 forces it. Otherwise (auto) it follows the scheme the browser
        used, including X-Forwarded-Proto from a TLS proxy; trusting that header can only make
        the cookie stricter, never weaker.
        """
        if settings.cookie_secure is not None:
            return settings.cookie_secure
        forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        return request.url.scheme == "https" or forwarded == "https"

    def start_session(request: Request, response: Response, conn: sqlite3.Connection,
                      user_id: int) -> None:
        token = create_session(conn, user_id, settings.session_days)
        response.set_cookie(
            COOKIE, token, max_age=settings.session_days * 86400, httponly=True,
            samesite="lax", secure=cookie_secure(request),
        )

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "version": __version__}

    @app.get("/api/libraries")
    def libraries() -> list[dict]:
        return list(LIBRARIES)

    @app.get("/api/languages")
    def languages() -> dict:
        return LANGUAGES

    @app.get("/api/locales/{code}")
    def locale(code: str) -> dict:
        """Interface strings for one of the six languages (en is the source of truth)."""
        if code not in LANGUAGES:
            raise HTTPException(404, f"Unsupported interface language: {code}")
        return json.loads((LOCALES / f"{code}.json").read_text(encoding="utf-8"))

    @app.get("/api/regions")
    def regions() -> dict:
        return regions_payload()

    @app.get("/api/document-types")
    def document_types() -> list[dict]:
        return list(CATEGORY_INFO)

    @app.post("/api/auth/register", status_code=201)
    def register(body: Credentials, request: Request, response: Response, conn: Conn) -> dict:
        closed = "Sign-up is closed. Ask the administrator for an invite."
        invited = False
        if not settings.allow_signup and body.invite_code:
            # Wrong invite codes are capped per client and for everybody together.
            client = client_of(request)
            keys = ["invite:all"] + ([] if client in LOOPBACK_CLIENTS
                                     else [f"invite:ip:{client}"])
            limits = {"invite:all": INVITE_GLOBAL_LIMIT}
            if any(twofactor.limit_reached(conn, k, limits.get(k, INVITE_CLIENT_LIMIT),
                                           FORGOT_WINDOW_SECONDS) for k in keys):
                raise HTTPException(429, TOO_MANY)
            invited = bool(settings.signup_invite_code and hmac.compare_digest(
                body.invite_code.encode(), settings.signup_invite_code.encode()))
            if not invited:
                for k in keys:
                    twofactor.record_attempt(conn, k)
        try:
            email = normalize_email(body.email)
            check_password_policy(body.password)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        password_hash = hash_password(body.password)
        # One writer at a time, so two first sign-ups cannot both become administrator.
        conn.execute("BEGIN IMMEDIATE")
        try:
            first = conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() is None
            # The first account may always be made (it becomes the administrator).
            if not (first or settings.allow_signup or invited):
                raise HTTPException(403, closed)
            # Ids of deleted accounts are never given out again (files and caches use them).
            user_id = conn.execute(
                "SELECT MAX(COALESCE((SELECT MAX(id) FROM users), 0),"
                " COALESCE((SELECT MAX(id) FROM retired_user_ids), 0)) + 1").fetchone()[0]
            conn.execute(
                "INSERT INTO users(id, email, password_hash, is_admin) VALUES(?,?,?,?)",
                (user_id, email, password_hash, int(first or email in settings.admin_emails)))
            conn.commit()
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise HTTPException(409, "An account with this email already exists") from exc
        except BaseException:
            conn.rollback()
            raise
        start_session(request, response, conn, user_id)
        return {"email": email}

    @app.post("/api/auth/login")
    def login(body: Credentials, request: Request, response: Response, conn: Conn) -> dict:
        email = body.email.strip().lower()
        client = client_of(request)
        email_key, client_key = f"login:email:{email}", f"login:ip:{client}"
        # Behind a local reverse proxy every client looks like loopback; only the
        # per-email counter applies then, so one shared counter cannot lock everybody out.
        limits = {email_key: LOGIN_EMAIL_LIMIT}
        if client not in LOOPBACK_CLIENTS:
            limits[client_key] = LOGIN_CLIENT_LIMIT
        # Check and count in one write lock, before the slow password check, so many
        # parallel tries cannot all pass the check while the first is still hashing.
        now = time.time()
        conn.execute("BEGIN IMMEDIATE")
        try:
            for key, limit in limits.items():
                used = conn.execute(
                    "SELECT COUNT(*) FROM auth_code_attempts WHERE key = ? AND created_at >= ?",
                    (key, now - FORGOT_WINDOW_SECONDS)).fetchone()[0]
                if used >= limit:
                    raise HTTPException(429, TOO_MANY)
            attempt_ids = {key: conn.execute(
                "INSERT INTO auth_code_attempts(key, created_at) VALUES(?,?)",
                (key, now)).lastrowid for key in limits}
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        row = conn.execute(
            "SELECT id, email, password_hash, disabled_at FROM users WHERE email = ?",
            (email,),
        ).fetchone()
        # An unknown email costs the same hashing time as a wrong password.
        ok = verify_password(body.password, row["password_hash"] if row else DUMMY_HASH)
        # Same message for unknown email, wrong password and a disabled account.
        if row is None or not ok or row["disabled_at"] is not None:
            raise HTTPException(401, LOGIN_FAILED)
        # Right password: this try does not count, and the account's failed tries are
        # cleared, so somebody guessing cannot keep the owner locked out.
        conn.execute("DELETE FROM auth_code_attempts WHERE key = ?", (email_key,))
        conn.executemany("DELETE FROM auth_code_attempts WHERE id = ?",
                         [(i,) for i in attempt_ids.values()])
        conn.commit()
        if twofactor.is_enabled(conn, row["id"]):
            # Password was right; the session starts only after the second step.
            return {"needs_2fa": True, "challenge": twofactor.new_challenge(conn, row["id"])}
        start_session(request, response, conn, row["id"])
        return {"email": row["email"]}

    def second_factor_ok(conn: sqlite3.Connection, user_id: int, code: str) -> bool:
        # Per-account cap on wrong codes, whatever route they come from.
        key = f"2fa-user:{user_id}"
        if twofactor.limit_reached(conn, key, CODE_CHECK_LIMIT, FORGOT_WINDOW_SECONDS):
            raise HTTPException(429, "Too many tries. Wait 15 minutes and try again.")
        try:
            ok = twofactor.check_second_factor(conn, settings.app_secret_key, user_id, code)
        except SecretNotConfigured as exc:
            raise HTTPException(503, str(exc)) from exc
        if not ok:
            twofactor.record_attempt(conn, key)
        return ok

    def set_password(conn: sqlite3.Connection, user_id: int, new_password: str) -> None:
        """Store a new password and end every session of that user."""
        try:
            check_password_policy(new_password)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                     (hash_password(new_password), user_id))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM twofa_challenges WHERE user_id = ?", (user_id,))
        conn.commit()

    @app.post("/api/auth/login/2fa")
    def login_second_step(body: TwoFactorLogin, request: Request, response: Response,
                          conn: Conn) -> dict:
        user_id = twofactor.challenge_user(conn, body.challenge)
        if user_id is not None and conn.execute(
                "SELECT disabled_at FROM users WHERE id = ?", (user_id,)
        ).fetchone()["disabled_at"] is not None:
            user_id = None
        if user_id is None:
            raise HTTPException(401, "Sign-in step expired. Sign in again.")
        if not second_factor_ok(conn, user_id, body.code):
            raise HTTPException(401, "That code is not right")
        twofactor.end_challenge(conn, body.challenge)
        start_session(request, response, conn, user_id)
        row = conn.execute("SELECT email FROM users WHERE id = ?", (user_id,)).fetchone()
        return {"email": row["email"]}

    @app.get("/api/auth/2fa")
    def two_factor_status(user: User, conn: Conn) -> dict:
        return twofactor.status(conn, user["id"])

    @app.post("/api/auth/2fa/setup")
    def two_factor_setup(body: PasswordBody, user: User, conn: Conn) -> dict:
        row = conn.execute("SELECT password_hash FROM users WHERE id = ?",
                           (user["id"],)).fetchone()
        if not verify_password(body.password, row["password_hash"]):
            raise HTTPException(400, "Password is not right")
        try:
            return twofactor.begin_setup(conn, settings.app_secret_key, user["id"], user["email"])
        except SecretNotConfigured as exc:
            raise HTTPException(503, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/auth/2fa/confirm")
    def two_factor_confirm(body: CodeBody, user: User, conn: Conn) -> dict:
        try:
            codes = twofactor.confirm_setup(conn, settings.app_secret_key, user["id"], body.code)
        except SecretNotConfigured as exc:
            raise HTTPException(503, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"enabled": True, "backup_codes": codes}

    @app.post("/api/auth/2fa/backup-codes")
    def two_factor_new_backup_codes(body: CodeBody, user: User, conn: Conn) -> dict:
        if not second_factor_ok(conn, user["id"], body.code):
            raise HTTPException(400, "That code is not right")
        return {"backup_codes": twofactor.new_backup_codes(conn, user["id"])}

    @app.post("/api/auth/2fa/disable")
    def two_factor_disable(body: DisableTwoFactor, user: User, conn: Conn) -> dict:
        row = conn.execute("SELECT password_hash FROM users WHERE id = ?",
                           (user["id"],)).fetchone()
        if not verify_password(body.password, row["password_hash"]):
            raise HTTPException(400, "Password or code is not right")
        if not second_factor_ok(conn, user["id"], body.code):
            raise HTTPException(400, "Password or code is not right")
        twofactor.disable(conn, user["id"])
        return {"enabled": False}

    @app.post("/api/auth/forgot")
    def forgot_password(body: ForgotPassword, request: Request, conn: Conn) -> dict:
        email = body.email.strip().lower()
        client = client_of(request)
        # The email counter is always bumped; the per-address one is skipped for loopback clients.
        by_email = twofactor.too_many(conn, f"forgot:email:{email}", FORGOT_LIMIT,
                                      FORGOT_WINDOW_SECONDS)
        # Behind a local reverse proxy every client looks like loopback; do not
        # let one shared counter lock everybody out.
        by_client = client not in LOOPBACK_CLIENTS and twofactor.too_many(
            conn, f"forgot:ip:{client}", FORGOT_LIMIT * 4, FORGOT_WINDOW_SECONDS)
        if by_email or by_client:
            raise HTTPException(429, TOO_MANY)
        # Check the new password first, so a weak one does not use up a backup code.
        try:
            check_password_policy(body.new_password)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        row = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        # Same answer for an unknown email, an account without 2FA and a wrong code.
        if row is None or not second_factor_ok(conn, row["id"], body.code):
            raise HTTPException(400, FORGOT_FAILED)
        set_password(conn, row["id"], body.new_password)
        return {"ok": True}

    @app.post("/api/auth/change-password")
    def change_password(body: ChangePassword, user: User, request: Request,
                        response: Response,
                        conn: Conn) -> dict:
        row = conn.execute("SELECT password_hash FROM users WHERE id = ?",
                           (user["id"],)).fetchone()
        if not verify_password(body.current_password, row["password_hash"]):
            raise HTTPException(400, "Current password is not right")
        set_password(conn, user["id"], body.new_password)
        start_session(request, response, conn, user["id"])
        return {"ok": True}

    @app.post("/api/auth/logout")
    def logout(request: Request, response: Response, conn: Conn) -> dict:
        token = session_token(request)
        if token:
            end_session(conn, token)
        response.delete_cookie(COOKIE, httponly=True, samesite="lax",
                               secure=cookie_secure(request))
        return {"ok": True}

    @app.get("/api/me")
    def me(user: User, conn: Conn) -> dict:
        return {"email": user["email"], "two_factor": twofactor.is_enabled(conn, user["id"]),
                "is_admin": bool(user["is_admin"])}

    def target_user(conn: sqlite3.Connection, admin: sqlite3.Row, user_id: int) -> sqlite3.Row:
        if user_id == admin["id"]:
            raise HTTPException(400, "You cannot do this to your own account")
        row = conn.execute("SELECT id, email FROM users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "No such user")
        return row

    def cancel_jobs_of(conn: sqlite3.Connection, user_id: int, statuses: tuple[str, ...]) -> int:
        """Cancel the user's jobs in these states; a worker stops at its next heartbeat."""
        marks = ",".join("?" * len(statuses))
        return conn.execute(
            "UPDATE jobs SET status = 'cancelled', error = 'account disabled',"
            f" updated_at = CURRENT_TIMESTAMP WHERE status IN ({marks})"
            " AND json_extract(payload, '$.user_id') = ?", (*statuses, user_id)).rowcount

    @app.get("/api/admin/users")
    def admin_users(admin: Admin, conn: Conn) -> list[dict]:
        rows = conn.execute(
            "SELECT u.id, u.email, u.created_at, u.is_admin, u.disabled_at, "
            "EXISTS(SELECT 1 FROM sessions s WHERE s.user_id = u.id) AS signed_in "
            "FROM users u ORDER BY u.id"
        ).fetchall()
        return [{"id": r["id"], "email": r["email"], "created_at": r["created_at"],
                 "is_admin": bool(r["is_admin"]), "disabled": r["disabled_at"] is not None,
                 "disabled_at": r["disabled_at"], "signed_in": bool(r["signed_in"]),
                 "two_factor": twofactor.is_enabled(conn, r["id"])} for r in rows]

    @app.post("/api/admin/users/{user_id}/disable")
    def admin_disable(user_id: int, admin: Admin, conn: Conn) -> dict:
        target_user(conn, admin, user_id)
        conn.execute("UPDATE users SET disabled_at = COALESCE(disabled_at, ?) WHERE id = ?",
                     (datetime.now(UTC).isoformat(timespec="seconds"), user_id))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM twofa_challenges WHERE user_id = ?", (user_id,))
        cancelled = cancel_jobs_of(conn, user_id, ("pending", "running"))
        conn.commit()
        return {"id": user_id, "disabled": True, "jobs_cancelled": cancelled}

    @app.post("/api/admin/users/{user_id}/enable")
    def admin_enable(user_id: int, admin: Admin, conn: Conn) -> dict:
        target_user(conn, admin, user_id)
        conn.execute("UPDATE users SET disabled_at = NULL WHERE id = ?", (user_id,))
        conn.commit()
        return {"id": user_id, "disabled": False}

    @app.delete("/api/admin/users/{user_id}")
    def admin_delete(user_id: int, admin: Admin, conn: Conn) -> dict:
        """Delete an account and everything it owns (rows cascade; its PDFs are removed)."""
        target_user(conn, admin, user_id)
        conn.execute("BEGIN IMMEDIATE")
        try:
            # A job still working (recent heartbeat) would write files after the delete.
            busy = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status = 'running'"
                " AND json_extract(payload, '$.user_id') = ?"
                " AND COALESCE(updated_at, created_at) > datetime('now', ?)",
                (user_id, f"-{int(settings.job_stale_seconds)} seconds")).fetchone()[0]
            if busy:
                raise HTTPException(409, "This account has a job running. Disable the account "
                                         "first, wait a minute, then delete it.")
            cancel_jobs_of(conn, user_id, ("pending", "running"))
            # These tables keep the user without a foreign key, so clear them by hand.
            conn.execute("DELETE FROM page_search WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM usage WHERE user_id = ?", (str(user_id),))
            conn.execute("DELETE FROM auth_code_attempts WHERE key = ?", (f"2fa-user:{user_id}",))
            conn.execute("INSERT OR IGNORE INTO retired_user_ids(id) VALUES(?)", (user_id,))
            conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        pdf_dir = Path(settings.pdf_root) / str(user_id)
        if pdf_dir.is_dir():
            shutil.rmtree(pdf_dir, ignore_errors=True)
        return {"id": user_id, "deleted": True}

    @app.post("/api/search")
    def search(body: SearchRequest, user: User, conn: Conn) -> dict:
        available = {lib["id"]: lib for lib in LIBRARIES}
        for lib_id in body.libraries:
            lib = available.get(lib_id)
            if lib is None:
                raise HTTPException(422, f"Unknown library: {lib_id}")
            if lib["status"] != "available":
                raise HTTPException(
                    422, f"{lib['name']} is not available yet (status: {lib['status']})"
                )
            if lib["role"] != "search":
                raise HTTPException(
                    422, f"{lib['name']} is used automatically to find missing DOIs, "
                    "not as a search source"
                )
        if body.quota_total and body.quota_total > settings.search_max_results:
            raise HTTPException(
                422, f"quota_total is limited to {settings.search_max_results} per search"
            )
        profile = body.profile
        wanted = body.quota_total or settings.search_max_results
        if body.mode == "local":
            # Nothing is sent to any library, so the remote search budget is not used.
            check_local_budget(conn, user["id"])
            query = query_from_profile(profile, wanted)
            return save_local_run(conn, user["id"], local_request(body.model_dump(mode="json")),
                                  query, search_library(conn, user["id"], query),
                                  local_unapplied(profile))
        recent = conn.execute(
            "SELECT COUNT(*) FROM search_runs WHERE user_id = ?"
            " AND created_at > datetime('now', '-1 hour')"
            " AND json_extract(summary, '$.origin') IS NOT 'local_library'",
            (user["id"],),
        ).fetchone()[0]
        if recent >= settings.searches_per_hour:
            raise HTTPException(429, "Search limit reached for this hour; try again later")
        try:
            connectors, failed = [], {}
            for lib_id in body.libraries:
                try:
                    connectors.append(make_connector(lib_id, user_id=user["id"]))
                except ConnectorError as exc:  # e.g. no saved key: reported, others still run
                    failed[lib_id] = str(exc)
            if body.mode == "local_then_remote":
                before = library_key_set(conn, user["id"])
                # At most as many local hits as papers wanted; they are listed in addition to
                # the remote papers (whose per-year quotas are unchanged) and counted apart.
                local = search_library(conn, user["id"], query_from_profile(profile, wanted))
            result = run_search(
                conn, user["id"], body, connectors, settings.search_max_results,
                doi_lookup=make_connector("crossref"), doi_budget=settings.doi_lookup_budget,
                doi_seconds=settings.doi_lookup_seconds, library_errors=failed,
            )
            if body.mode == "local_then_remote":
                try:
                    result = put_local_first(conn, result["id"], local["rows"], before,
                                             local["coverage"], local_unapplied(profile))
                except Exception:
                    # Never leave a half-merged run behind.
                    conn.rollback()
                    conn.execute("DELETE FROM search_runs WHERE id = ?", (result["id"],))
                    conn.commit()
                    raise
            return result
        except ConnectorError as exc:
            raise HTTPException(502, str(exc)) from exc

    def check_local_budget(conn: sqlite3.Connection, user_id: int) -> None:
        recent = conn.execute(
            "SELECT COUNT(*) FROM search_runs WHERE user_id = ?"
            " AND created_at > datetime('now', '-1 hour')"
            " AND json_extract(summary, '$.origin') = 'local_library'", (user_id,)).fetchone()[0]
        if recent >= settings.local_searches_per_hour:
            raise HTTPException(429, "Local search limit reached for this hour; try again later")

    def local_request(request: dict) -> dict:
        """A local run's stored request: no library was searched, so none is listed (the
        libraries chosen on the form are kept apart, for the record)."""
        return {**request, "mode": "local", "libraries": [],
                "libraries_requested": request.get("libraries", [])}

    def library_query(**fields) -> LibraryQuery:
        try:
            return LibraryQuery(**fields)
        except ValidationError as exc:
            raise HTTPException(422, exc.errors(include_url=False, include_context=False)
                                ) from None

    @app.get("/api/library/search")
    def library_search(user: User, conn: Conn, q: str = "", year_from: int | None = None,
                       year_to: int | None = None, types: str = "", languages: str = "",
                       sort: str = "relevance", limit: int = 50, offset: int = 0) -> dict:
        """Search the papers you already have. Covers only what you searched before."""
        query = library_query(q=q, year_from=year_from, year_to=year_to,
                              types=[t for t in types.split(",") if t],
                              languages=[c for c in languages.split(",") if c],
                              sort=sort, limit=limit, offset=offset)
        result = search_library(conn, user["id"], query)
        papers = decorate(result["rows"], {})
        for d in papers:
            d["library_status"] = "local"
        return {"papers": papers, "total": result["total"], "by_year": result["by_year"],
                "query": query.model_dump(), "coverage": result["coverage"]}

    @app.post("/api/library/runs", status_code=201)
    def library_run(body: LibraryRunRequest, user: User, conn: Conn) -> dict:
        """Save a local search as a run (download, reader, concepts and export work on it)."""
        query = library_query(q=body.query, year_from=body.year_from, year_to=body.year_to,
                              types=body.types, languages=body.languages, sort=body.sort,
                              limit=body.limit)
        check_local_budget(conn, user["id"])
        request = local_request({"profile": {
            "query": body.query, "year_from": body.year_from, "year_to": body.year_to,
            "document_types": body.types, "languages": body.languages, "sort": body.sort}})
        return save_local_run(conn, user["id"], request, query,
                              search_library(conn, user["id"], query), [])

    # ---------------- collections (M31) ----------------
    def owned_collection(conn: sqlite3.Connection, cid: int, user_id: int) -> sqlite3.Row:
        row = coll.owned(conn, cid, user_id)
        if row is None:
            raise HTTPException(404, "Collection not found")
        return row

    def run_query(body: LibraryRunRequest, kind: type[LibraryQuery] = LibraryQuery
                  ) -> LibraryQuery:
        try:
            return kind(q=body.query, year_from=body.year_from, year_to=body.year_to,
                        types=body.types, languages=body.languages, sort=body.sort,
                        limit=body.limit)
        except ValidationError as exc:
            raise HTTPException(422, exc.errors(include_url=False, include_context=False)
                                ) from None

    @app.post("/api/collections", status_code=201)
    def create_collection(body: CollectionCreate, user: User, conn: Conn) -> dict:
        run = owned_run(conn, body.from_run, user["id"]) if body.from_run is not None else None
        try:  # one transaction: no empty collection is left behind if adding the run fails
            cur = conn.execute("INSERT INTO collections(user_id, name, description)"
                               " VALUES(?,?,?)",
                               (user["id"], body.name.strip(), body.description.strip()))
            if run is not None:
                coll.add_run(conn, coll.owned(conn, cur.lastrowid, user["id"]), run,
                             commit=False)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return coll.view(conn, coll.owned(conn, cur.lastrowid, user["id"]))

    @app.get("/api/collections")
    def list_collections(user: User, conn: Conn) -> list[dict]:
        rows = conn.execute("SELECT * FROM collections WHERE user_id = ? ORDER BY id",
                            (user["id"],)).fetchall()
        return [coll.view(conn, r) for r in rows]

    @app.get("/api/collections/{cid}")
    def get_collection(cid: int, user: User, conn: Conn) -> dict:
        return coll.view(conn, owned_collection(conn, cid, user["id"]))

    @app.patch("/api/collections/{cid}")
    def edit_collection(cid: int, body: CollectionPatch, user: User, conn: Conn) -> dict:
        owned_collection(conn, cid, user["id"])
        if body.name is not None:
            conn.execute("UPDATE collections SET name = ? WHERE id = ?", (body.name.strip(), cid))
        if body.description is not None:
            conn.execute("UPDATE collections SET description = ? WHERE id = ?",
                         (body.description.strip(), cid))
        conn.commit()
        return coll.view(conn, owned_collection(conn, cid, user["id"]))

    @app.delete("/api/collections/{cid}")
    def delete_collection(cid: int, user: User, conn: Conn) -> dict:
        owned_collection(conn, cid, user["id"])
        conn.execute("DELETE FROM collections WHERE id = ?", (cid,))
        conn.commit()
        return {"deleted": cid}

    @app.post("/api/collections/{cid}/runs")
    def collection_add_run(cid: int, body: CollectionRun, user: User, conn: Conn) -> dict:
        row = owned_collection(conn, cid, user["id"])
        return coll.add_run(conn, row, owned_run(conn, body.run_id, user["id"]))

    @app.post("/api/collections/{cid}/papers")
    def collection_papers_edit(cid: int, body: CollectionPapers, user: User,
                               conn: Conn) -> dict:
        owned_collection(conn, cid, user["id"])
        result = coll.edit_papers(conn, cid, user["id"], [(r.source, r.id) for r in body.add],
                                  [(r.source, r.id) for r in body.remove])
        if result is None:
            raise HTTPException(404, "One or more papers are not in your library")
        return result

    @app.get("/api/collections/{cid}/papers")
    def collection_papers(cid: int, user: User, conn: Conn, q: str = "",
                          year_from: int | None = None, year_to: int | None = None,
                          types: str = "", languages: str = "", sort: str = "relevance",
                          limit: int = 50, offset: int = 0) -> dict:
        owned_collection(conn, cid, user["id"])
        query = library_query(q=q, year_from=year_from, year_to=year_to,
                              types=[t for t in types.split(",") if t],
                              languages=[c for c in languages.split(",") if c],
                              sort=sort, limit=limit, offset=offset)
        result = search_library(conn, user["id"], query, coll.collection_keys(cid))
        return {"papers": decorate(result["rows"], {}), "total": result["total"],
                "by_year": result["by_year"], "query": query.model_dump(),
                "coverage": result["coverage"]}

    @app.post("/api/collections/{cid}/export")
    def collection_export(cid: int, body: CollectionExport, user: User, conn: Conn) -> Response:
        row = owned_collection(conn, cid, user["id"])
        result = search_library(conn, user["id"], run_query(body, ExportQuery),
                                coll.collection_keys(cid))
        papers = decorate(result["rows"], {})
        if body.format == "xlsx":
            content = to_xlsx(papers, CATEGORY_LABELS, {
                "id": f"collection {cid}: {row['name']}",
                "request": {"profile": json.loads(row["profile"]) if row["profile"] else {},
                            "libraries": json.loads(row["libraries"] or "[]")},
                "summary": {"found": result["total"], "coverage": result["coverage"]}})
            media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        else:
            content, media = to_csv(papers, CATEGORY_LABELS), "text/csv; charset=utf-8"
        name = f"bayan-collection-{cid}.{body.format}"
        return Response(content, media_type=media,
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.post("/api/collections/{cid}/runs/new", status_code=201)
    def collection_new_run(cid: int, body: LibraryRunRequest, user: User, conn: Conn) -> dict:
        """A run made from the collection (or a filtered part), for reader, downloads, concepts."""
        row = owned_collection(conn, cid, user["id"])
        check_local_budget(conn, user["id"])
        query = run_query(body)
        request = local_request({"profile": {
            "query": body.query, "year_from": body.year_from, "year_to": body.year_to,
            "document_types": body.types, "languages": body.languages, "sort": body.sort},
            "collection_id": cid, "collection_name": row["name"]})
        return save_local_run(conn, user["id"], request, query,
                              search_library(conn, user["id"], query, coll.collection_keys(cid)),
                              [])

    @app.get("/api/collections/{cid}/stats")
    def collection_stats(cid: int, user: User, conn: Conn, top: int = 10) -> dict:
        owned_collection(conn, cid, user["id"])
        return coll.stats(conn, cid, user["id"], max(1, min(top, 100)),
                          stale_cutoff(settings.citations_max_age_days))

    @app.get("/api/collections/{cid}/milestones")
    def collection_milestones(cid: int, user: User, conn: Conn, min_cocite: int = 3,
                              recent: int = 3, top: int = 25, key_routes: int = 3) -> dict:
        owned_collection(conn, cid, user["id"])
        if not (1 <= min_cocite <= 1000 and 1 <= recent <= 20 and 1 <= top <= 500
                and 1 <= key_routes <= 20):
            raise HTTPException(422, "min_cocite 1-1000, recent 1-20, top 1-500, "
                                     "key_routes 1-20")
        return coll.milestones(conn, cid, user["id"], min_cocite, recent, top, key_routes,
                               stale_cutoff(settings.citations_max_age_days))

    @app.post("/api/collections/{cid}/foundations")
    def collection_foundations(cid: int, body: FoundationFetch, user: User,
                               conn: Conn) -> dict:
        """Fetch foundation works (by ID) into the library and the collection."""
        owned_collection(conn, cid, user["id"])
        used = conn.execute(
            "SELECT COALESCE(SUM(requests), 0) FROM lookup_attempts WHERE user_id = ?"
            " AND created_at > datetime('now', '-1 hour')", (user["id"],)).fetchone()[0]
        left = settings.lookups_per_hour - used
        if left <= 0:
            raise HTTPException(429, f"OpenAlex lookup limit reached: {settings.lookups_per_hour}"
                                     " requests per hour. Try again later.")
        progress = {"requests_made": 0}
        try:
            return coll.add_foundations(conn, cid, user["id"], lookup_connector(),
                                        body.min_cocite, min(body.max_requests, left),
                                        LOOKUP_BATCH, progress)
        except ConnectorError as exc:
            raise HTTPException(502, str(exc)) from exc
        finally:
            # Every request sent counts, also when one failed.
            conn.execute("INSERT INTO lookup_attempts(user_id, requests) VALUES(?,?)",
                         (user["id"], progress["requests_made"]))
            conn.commit()

    @app.post("/api/collections/{cid}/refresh", status_code=202)
    def collection_refresh(cid: int, body: RefreshRequest, background: BackgroundTasks,
                           user: User, conn: Conn) -> dict:
        """New papers since the last refresh, and stale citation counts, as a background job."""
        conn.execute("BEGIN IMMEDIATE")  # one refresh per collection at a time
        try:
            owned_collection(conn, cid, user["id"])
            running = rf.open_refresh(conn, cid)
            if running is not None:
                raise HTTPException(409, f"A refresh is already running (job {running['id']})")
            used = rf.requests_reserved(conn, user["id"])
            if used + body.max_requests > settings.refresh_requests_per_hour:
                raise HTTPException(
                    429, f"Refresh limit: {settings.refresh_requests_per_hour} requests per hour"
                    f" ({used} already started). Try a smaller max_requests or later.")
            job = rf.queue_refresh(conn, cid, user["id"], body.max_requests, body.citations)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        background.add_task(rf.run_refresh_job, settings.database_path, job, make_connector,
                            settings.search_max_results, settings.citations_max_age_days)
        row = conn.execute("SELECT * FROM collection_refreshes WHERE job_id = ?",
                           (job,)).fetchone()
        return rf.refresh_view(row)

    @app.get("/api/collections/{cid}/refreshes")
    def collection_refreshes(cid: int, user: User, conn: Conn) -> dict:
        row = owned_collection(conn, cid, user["id"])
        rows = conn.execute("SELECT * FROM collection_refreshes WHERE collection_id = ?"
                            " ORDER BY id DESC", (cid,)).fetchall()
        return {"collection_id": cid, "last_refreshed_at": row["last_refreshed_at"],
                "refreshes": [rf.refresh_view(r) for r in rows]}

    @app.get("/api/collections/{cid}/new")
    def collection_new(cid: int, user: User, conn: Conn, since: str,
                       limit: int = 50, offset: int = 0) -> dict:
        """Papers added to the collection since a date, fastest gaining citations first."""
        owned_collection(conn, cid, user["id"])
        try:
            start = datetime.fromisoformat(since.strip().replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(422, "since must be a date (YYYY-MM-DD) or a date and time"
                                ) from None
        if not (1 <= limit <= 500 and offset >= 0):
            raise HTTPException(422, "limit 1-500, offset 0 or more")
        if start.tzinfo is not None:
            start = start.astimezone(UTC).replace(tzinfo=None)
        params = {"cid": cid, "since": start.strftime("%Y-%m-%d %H:%M:%S"),
                  "limit": limit, "offset": offset}
        frm = ("FROM collection_papers cp JOIN papers p ON p.source = cp.source"
               " AND p.id = cp.paper_id WHERE cp.collection_id = :cid"
               " AND julianday(cp.added_at) >= julianday(:since)")
        found = conn.execute(f"SELECT p.*, cp.added_at AS added_at, cp.origin AS origin {frm}",
                             params).fetchall()
        year_now = current_year()
        speed = {(r["source"], r["id"]): velocity(r["citations"], r["year"], year_now)
                 for r in found}
        found.sort(key=lambda r: (speed[(r["source"], r["id"])] is None,
                                  -(speed[(r["source"], r["id"])] or 0), r["title"] or ""))
        rows = found[offset:offset + limit]
        papers = decorate(rows, {})
        for d, r in zip(papers, rows, strict=True):
            d.update(added_at=r["added_at"], origin=r["origin"],
                     velocity=speed[(r["source"], r["id"])],
                     added_by_refresh=r["origin"] == "refresh")
        return {"since": params["since"], "papers": papers, "total": len(found),
                "coverage": coverage(conn, user["id"], coll.collection_keys(cid))}

    @app.post("/api/library/backfill", status_code=202)
    def start_backfill(body: BackfillRequest, background: BackgroundTasks, user: User,
                       conn: Conn) -> dict:
        """Store references and yearly citations for library papers saved without them."""
        # Hold the write lock from the check to the insert, so two requests at once cannot
        # both start a job.
        conn.execute("BEGIN IMMEDIATE")
        running = open_backfill(conn, user["id"])
        if running is not None:
            conn.rollback()
            raise HTTPException(409, f"A backfill is already running (job {running['id']})")
        by_id, by_doi, _ = backfill_candidates(conn, user["id"])
        if not by_id and not by_doi:
            conn.rollback()
            return backfill_view(conn, None, user["id"])
        try:
            connector = lookup_connector()
        except HTTPException:
            conn.rollback()
            raise
        cur = conn.execute(
            "INSERT INTO jobs(kind, payload, status) VALUES(?, ?, 'pending')",
            (BACKFILL_KIND, json.dumps(new_backfill_payload(user["id"], body.max_requests))))
        conn.commit()
        background.add_task(run_backfill_job, settings.database_path, cur.lastrowid, connector)
        job = conn.execute("SELECT id, payload, status, error FROM jobs WHERE id = ?",
                           (cur.lastrowid,)).fetchone()
        return backfill_view(conn, job, user["id"])

    @app.get("/api/library/backfill/jobs/{job_id}")
    def backfill_job(job_id: int, user: User, conn: Conn) -> dict:
        job = conn.execute("SELECT id, kind, payload, status, error FROM jobs WHERE id = ?",
                           (job_id,)).fetchone()
        if (job is None or job["kind"] != BACKFILL_KIND
                or json.loads(job["payload"]).get("user_id") != user["id"]):
            raise HTTPException(404, "Job not found")
        return backfill_view(conn, job, user["id"])

    @app.get("/api/runs")
    def runs(user: User, conn: Conn) -> list[dict]:
        rows = conn.execute(
            "SELECT id, summary, created_at FROM search_runs WHERE user_id = ? ORDER BY id DESC",
            (user["id"],),
        ).fetchall()
        return [{"id": r["id"], "created_at": r["created_at"],
                 "summary": json.loads(r["summary"])} for r in rows]

    def decorate(rows: list[sqlite3.Row], summary: dict) -> list[dict]:
        matches = {(m["source"], m["id"]): m for m in summary.get("doi_matches", [])}
        geo = summary.get("geography") or {}
        geo_codes = set(geo.get("expanded_countries") or [])
        before = ({tuple(k) for k in summary["library_before"]}
                  if "library_before" in summary else None)
        cutoff = stale_cutoff(settings.citations_max_age_days)
        out = []
        for p in rows:
            d = paper_row_to_dict(p)
            d["citations_stale"] = citations_stale(p, cutoff)
            match = matches.get((d["source"], d["id"]))
            d["doi_source"] = "crossref_lookup" if match else ""
            d["doi_match_score"] = match["score"] if match else None
            d["category_label"] = CATEGORY_LABELS.get(d["category"], d["category"])
            d["language_key"] = language_key(d["language"])
            d["language_name"] = language_name(d["language"])
            d["type_key"] = type_key(d)
            d["regions"] = regions_of(d["countries"])
            d["geo_status"] = (geo_status(d["countries"], geo_codes, geo.get("mode", "include"))
                               if geo_codes else "")
            d["type_label"] = ("Manual (user-supplied)" if d["type_key"] == "manual"
                               else d["category_label"])
            # Local / New badge for runs that recorded what was already in the library.
            d["library_status"] = ("" if before is None else
                                   "local" if (d["source"], d["id"]) in before else "new")
            out.append(d)
        return out

    def owned_run(conn: sqlite3.Connection, run_id: int, user_id: int) -> sqlite3.Row:
        run = conn.execute(
            "SELECT id, request, summary, created_at FROM search_runs WHERE id = ? AND user_id = ?",
            (run_id, user_id),
        ).fetchone()
        if run is None:
            raise HTTPException(404, "Run not found")
        return run

    def run_papers(conn: sqlite3.Connection, run_id: int, summary: dict) -> list[dict]:
        rows = conn.execute(
            "SELECT p.* FROM run_papers rp"
            " JOIN papers p ON p.source = rp.source AND p.id = rp.paper_id"
            " WHERE rp.run_id = ? ORDER BY rp.rank",
            (run_id,),
        ).fetchall()
        return decorate(rows, summary)

    def user_papers(conn: sqlite3.Connection, user_id: int, refs: list[PaperRef]) -> list[dict]:
        """Papers the user found in their own runs, in the order given. Anything else is a 404."""
        wanted = list(dict.fromkeys((r.source, r.id) for r in refs))
        out = []
        for source, paper_id in wanted:
            row = conn.execute(
                "SELECT p.* FROM papers p WHERE p.source = ? AND p.id = ? AND EXISTS ("
                " SELECT 1 FROM run_papers rp JOIN search_runs r ON r.id = rp.run_id"
                " WHERE r.user_id = ? AND rp.source = p.source AND rp.paper_id = p.id)",
                (source, paper_id, user_id),
            ).fetchone()
            if row is None:
                raise HTTPException(404, "One or more papers are not in your search runs")
            out.append(row)
        return decorate(out, {})

    @app.get("/api/runs/{run_id}")
    def run_detail(run_id: int, user: User, conn: Conn) -> dict:
        run = conn.execute(
            "SELECT id, request, summary, created_at FROM search_runs WHERE id = ? AND user_id = ?",
            (run_id, user["id"]),
        ).fetchone()
        if run is None:
            raise HTTPException(404, "Run not found")
        papers = conn.execute(
            "SELECT p.* FROM run_papers rp"
            " JOIN papers p ON p.source = rp.source AND p.id = rp.paper_id"
            " WHERE rp.run_id = ? ORDER BY rp.rank",
            (run_id,),
        ).fetchall()
        summary = json.loads(run["summary"])
        out = decorate(papers, summary)
        request = json.loads(run["request"])
        profile = request.get("profile")
        if isinstance(profile, dict) and "document_types" in profile:
            # Runs stored before the five categories used article/review/manual.
            profile["document_types"] = normalize_document_types(profile["document_types"])
        selected = (profile or {}).get("document_types", []) if isinstance(profile, dict) else []
        proxy = get_template(conn, user["id"])
        if proxy is not None:
            for d in out:
                d["proxy_link"] = paper_proxy_link(proxy["template"], d)
        return {"id": run["id"], "created_at": run["created_at"],
                "request": request, "summary": summary, "papers": out,
                "type_report": type_report(selected, out, request.get("libraries", []))}

    @app.post("/api/runs/{run_id}/export")
    def export_run(run_id: int, body: ExportRequest, user: User, conn: Conn) -> Response:
        run = owned_run(conn, run_id, user["id"])
        summary = json.loads(run["summary"])
        papers = run_papers(conn, run_id, summary)
        if body.papers is not None:
            in_run = {(p["source"], p["id"]): p for p in papers}
            chosen = list(dict.fromkeys((r.source, r.id) for r in body.papers))
            missing = [k for k in chosen if k not in in_run]
            if missing:
                raise HTTPException(404, "One or more papers are not in this run")
            papers = [in_run[k] for k in chosen]
        labels = labels_for(latest_map(conn, user["id"], run_id, done_only=True))
        for p in papers:
            label = labels.get((p["source"], p["id"]))
            if label:
                p["topic_main"], p["topic_sub"] = label["main"], label["sub"]
                p["topic_related"] = "; ".join(label["related"])
        if body.format == "xlsx":
            content = to_xlsx(papers, CATEGORY_LABELS, {
                "id": run_id, "request": json.loads(run["request"]), "summary": summary})
            media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        elif body.format == "bibtex":
            content, media = to_bibtex(papers).encode(), "application/x-bibtex; charset=utf-8"
        elif body.format == "ris":
            content = to_ris(papers).encode()
            media = "application/x-research-info-systems; charset=utf-8"
        else:
            content, media = to_csv(papers, CATEGORY_LABELS), "text/csv; charset=utf-8"
        ext = {"bibtex": "bib"}.get(body.format, body.format)
        name = f"bayan-run-{run_id}.{ext}"
        return Response(content, media_type=media,
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    def save_analysis(conn: sqlite3.Connection, user_id: int, kind: str, run_id: int | None,
                      request: dict, prompt: str, packet: dict) -> dict:
        cur = conn.execute(
            "INSERT INTO analysis_requests(user_id, kind, run_id, request, prompt, packet)"
            " VALUES(?,?,?,?,?,?)",
            (user_id, kind, run_id, json.dumps(request), prompt, json.dumps(packet)),
        )
        conn.commit()
        return {"id": cur.lastrowid, "kind": kind, "mode": "prompt", "prompt": prompt,
                "packet": packet,
                "note": "This prepares a prompt and an evidence packet. No analysis has run: "
                        "submit the prompt to an AI assistant. Candidate gaps and proposals "
                        "need checking against full texts and a wider literature search."}

    @app.post("/api/analysis/gaps")
    def analysis_gaps(body: GapRequest, user: User, conn: Conn) -> dict:
        papers = user_papers(conn, user["id"], body.papers)
        request = {"gap_count": body.gap_count, "question": body.question}
        packet = build_packet("research_gaps", papers, request, len(papers))
        prompt = gap_prompt(packet, papers, body.gap_count, body.question)
        return save_analysis(
            conn, user["id"], "research_gaps", body.run_id, request, prompt, packet)

    @app.post("/api/analysis/proposals")
    def analysis_proposals(body: ProposalRequest, user: User, conn: Conn) -> dict:
        papers = user_papers(conn, user["id"], body.papers)
        request = {"proposal_count": body.proposal_count, "question": body.question,
                   "gap_text": body.gap_text}
        packet = build_packet("proposals", papers, request, len(papers))
        prompt = proposal_prompt(packet, papers, body.proposal_count, body.gap_text, body.question)
        return save_analysis(conn, user["id"], "proposals", body.run_id, request, prompt, packet)

    @app.get("/api/analysis/{analysis_id}")
    def analysis_detail(analysis_id: int, user: User, conn: Conn) -> dict:
        row = conn.execute(
            "SELECT id, kind, run_id, request, prompt, packet, created_at FROM analysis_requests"
            " WHERE id = ? AND user_id = ?", (analysis_id, user["id"]),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "Request not found")
        return {"id": row["id"], "kind": row["kind"], "run_id": row["run_id"],
                "created_at": row["created_at"], "request": json.loads(row["request"]),
                "prompt": row["prompt"], "packet": json.loads(row["packet"])}

    # ---- PDF downloads: selection, background job, status, upload, owner-only file ----

    def download_rows(conn: sqlite3.Connection, user_id: int,
                      keys: list[tuple[str, str]]) -> list[dict]:
        out = []
        for source, paper_id in keys:
            row = conn.execute(
                "SELECT * FROM downloads WHERE user_id = ? AND source = ? AND paper_id = ?",
                (user_id, source, paper_id)).fetchone()
            out.append(public_record(row) if row else
                       {"source": source, "id": paper_id, "status": "not_requested"})
        return out

    @app.post("/api/downloads", status_code=202)
    def start_downloads(body: DownloadRequest, background: BackgroundTasks, user: User,
                        conn: Conn) -> dict:
        run = owned_run(conn, body.run_id, user["id"])
        in_run = {(p["source"], p["id"]) for p in run_papers(conn, run["id"], {})}
        wanted = list(dict.fromkeys((r.source, r.id) for r in body.papers))
        if any(k not in in_run for k in wanted):
            raise HTTPException(404, "One or more papers are not in this run")
        have = {(r["source"], r["paper_id"]) for r in conn.execute(
            "SELECT source, paper_id FROM downloads WHERE user_id = ? AND status IN (?, ?)",
            (user["id"], *DOWNLOADED))}
        queue = [k for k in wanted if k not in have]
        already = [k for k in wanted if k in have]
        recent = conn.execute(
            "SELECT COUNT(*) FROM download_attempts WHERE user_id = ?"
            " AND created_at > datetime('now', '-1 hour')", (user["id"],)).fetchone()[0]
        if recent + len(queue) > settings.downloads_per_hour:
            raise HTTPException(
                429, f"Download limit reached: {settings.downloads_per_hour} papers per hour "
                f"({max(0, settings.downloads_per_hour - recent)} left). Try again later.")
        job_id = None
        if queue:
            conn.executemany("INSERT INTO download_attempts(user_id) VALUES(?)",
                             [(user["id"],)] * len(queue))
            for source, paper_id in queue:
                conn.execute(
                    "INSERT INTO downloads(user_id, source, paper_id, status) VALUES(?,?,?,?)"
                    " ON CONFLICT(user_id, source, paper_id) DO UPDATE SET status = ?,"
                    " reason = NULL, detail = NULL, updated_at = CURRENT_TIMESTAMP",
                    (user["id"], source, paper_id, PENDING, PENDING))
            cur = conn.execute(
                "INSERT INTO jobs(kind, payload, status) VALUES('pdf_download', ?, 'pending')",
                (json.dumps({"user_id": user["id"], "run_id": run["id"], "papers": queue}),))
            job_id = cur.lastrowid
            conn.commit()
            background.add_task(run_download_job, settings.database_path, job_id, fetcher,
                                settings)
        return {"job_id": job_id,
                "queued": [{"source": s, "id": i} for s, i in queue],
                "already_downloaded": [{"source": s, "id": i} for s, i in already]}

    @app.get("/api/downloads/jobs/{job_id}")
    def download_job(job_id: int, user: User, conn: Conn) -> dict:
        job = conn.execute("SELECT id, kind, payload, status, error FROM jobs WHERE id = ?",
                           (job_id,)).fetchone()
        payload = json.loads(job["payload"]) if job and job["kind"] == "pdf_download" else {}
        if not payload or payload.get("user_id") != user["id"]:
            raise HTTPException(404, "Job not found")
        papers = download_rows(conn, user["id"], [tuple(p) for p in payload["papers"]])
        return {"id": job["id"], "status": job["status"], "error": job["error"],
                "total": len(papers),
                "finished": sum(p["status"] != PENDING for p in papers), "papers": papers}

    MANIFEST_COLUMNS = (
        "source", "id", "title", "doi", "year", "status", "reason", "reason_text", "detail",
        "origin", "size", "sha256", "source_url", "final_url", "http_status", "retrieved_at",
        "license", "version", "identity_score", "identity_basis", "page_count",
        "pages_with_text", "index_status")

    @app.get("/api/downloads/manifest")
    def download_manifest(run_id: int, user: User, conn: Conn,
                          format: Literal["json", "csv"] = "json") -> Response:
        """Every paper of the run with its download outcome. Papers never requested are listed
        as `not_requested`, so the manifest always accounts for the whole run."""
        run = owned_run(conn, run_id, user["id"])
        papers = run_papers(conn, run["id"], {})
        records = download_rows(conn, user["id"], [(p["source"], p["id"]) for p in papers])
        rows = []
        for paper, record in zip(papers, records, strict=True):
            row = {c: record.get(c) for c in MANIFEST_COLUMNS}
            row.update(source=paper["source"], id=paper["id"], title=paper.get("title"),
                       doi=paper.get("doi"), year=paper.get("year"))
            row["reason_text"] = record.get("reason_text") or None
            rows.append(row)
        counts: dict[str, int] = {}
        for row in rows:
            counts[row["status"]] = counts.get(row["status"], 0) + 1
        if format == "csv":
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(MANIFEST_COLUMNS)
            for row in rows:
                writer.writerow(["" if row[c] is None else safe_cell(row[c])
                                 for c in MANIFEST_COLUMNS])
            return Response(buf.getvalue(), media_type="text/csv; charset=utf-8", headers={
                "Content-Disposition": f'attachment; filename="bayan-run-{run_id}-manifest.csv"'})
        body = {"run_id": run["id"], "generated_at": now_iso(), "total": len(rows),
                "by_status": counts, "papers": rows}
        return Response(json.dumps(body, ensure_ascii=False), media_type="application/json")

    # ---- Page index of the user's validated PDFs (private to the owner) ----

    def indexed_download(conn: sqlite3.Connection, user_id: int, source: str,
                         paper_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT status, page_count, pages_with_text, index_status FROM downloads"
            " WHERE user_id = ? AND source = ? AND paper_id = ?",
            (user_id, source, paper_id)).fetchone()
        if row is None or row["status"] not in DOWNLOADED:
            raise HTTPException(404, "No validated PDF for this paper")
        return row

    @app.get("/api/pages")
    def list_pages(source: str, paper_id: str, user: User, conn: Conn) -> dict:
        row = indexed_download(conn, user["id"], source, paper_id)
        status = row["index_status"]
        return {"source": source, "id": paper_id, "index_status": status,
                "note": INDEX_NOTES.get(status or "", "The page index has not been built."),
                "page_count": row["page_count"], "pages_with_text": row["pages_with_text"],
                "pages": page_list(conn, user["id"], source, paper_id)}

    @app.get("/api/pages/text")
    def get_page_text(source: str, paper_id: str, page: int, user: User, conn: Conn) -> dict:
        indexed_download(conn, user["id"], source, paper_id)
        row = page_text(conn, user["id"], source, paper_id, page)
        if row is None:
            raise HTTPException(404, "Page not found")
        return {"source": source, "id": paper_id, "page": row["page"], "label": row["label"],
                "text": row["text"], "chars": row["chars"], "sha256": row["sha256"],
                "has_text": bool(row["text"].strip())}

    @app.get("/api/pages/search")
    def page_search(q: str, user: User, conn: Conn, run_id: int | None = None,
                    limit: int = 20) -> list[dict]:
        papers = None
        if run_id is not None:
            run = owned_run(conn, run_id, user["id"])
            papers = [(p["source"], p["id"]) for p in run_papers(conn, run["id"], {})]
        return search_pages(conn, user["id"], q, papers, max(1, min(limit, 100)))

    @app.get("/api/downloads")
    def download_status(run_id: int, user: User, conn: Conn) -> list[dict]:
        run = owned_run(conn, run_id, user["id"])
        keys = [(p["source"], p["id"]) for p in run_papers(conn, run["id"], {})]
        return [r for r in download_rows(conn, user["id"], keys)
                if r["status"] != "not_requested"]

    async def receive_pdf(request: Request, part: Path) -> None:
        """Check the upload headers, then stream the body to `part` within the size limit."""
        if not request.headers.get("content-type", "").lower().startswith("application/pdf"):
            raise HTTPException(415, "Upload a PDF (Content-Type: application/pdf)")
        limit = settings.pdf_max_bytes
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            raise HTTPException(413, "The PDF is larger than the allowed size")
        part.parent.mkdir(parents=True, exist_ok=True)
        size = 0
        try:
            with open(part, "wb") as out:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > limit:
                        raise HTTPException(413, "The PDF is larger than the allowed size")
                    out.write(chunk)
        except BaseException:
            part.unlink(missing_ok=True)
            raise

    @app.post("/api/downloads/upload")
    async def upload_pdf(source: str, paper_id: str, request: Request, user: User) -> dict:
        # The request-scoped connection belongs to another thread, so open short-lived ones here.
        def lookup() -> sqlite3.Row:
            with closing(connect(settings.database_path)) as c:
                return user_papers(c, user["id"], [PaperRef(source=source, id=paper_id)])[0]

        paper = await run_in_threadpool(lookup)
        part = new_part(settings.pdf_root, user["id"], source, paper_id)
        await receive_pdf(request, part)

        def finish() -> dict:
            verdict = finalize_pdf(part, settings.pdf_root, user["id"], source, paper_id,
                                   paper["title"] or "", paper["doi"] or "",
                                   settings.pdf_max_bytes)
            if verdict.status == "needs_access":
                raise HTTPException(422, verdict.detail)
            with closing(connect(settings.database_path)) as c:
                record_verdict(c, user["id"], source, paper_id, verdict, origin="upload",
                               source_url="upload", retrieved_at=now_iso())
                return download_rows(c, user["id"], [(source, paper_id)])[0]

        return await run_in_threadpool(finish)

    @app.get("/api/downloads/file")
    def download_file(source: str, paper_id: str, user: User, conn: Conn) -> FileResponse:
        row = conn.execute(
            "SELECT status FROM downloads WHERE user_id = ? AND source = ? AND paper_id = ?",
            (user["id"], source, paper_id)).fetchone()
        path = pdf_path(settings.pdf_root, user["id"], source, paper_id)
        if row is None or row["status"] not in DOWNLOADED or not path.is_file():
            raise HTTPException(404, "No validated PDF for this paper")
        # A downloaded PDF is third-party content served from our origin. Shown inline (the
        # page opens it in a new tab), but under a policy that lets it load nothing, run no
        # script of ours and sit in no frame; `sandbox` is left out because Chrome refuses to
        # render a PDF in a sandboxed document.
        return FileResponse(path, media_type="application/pdf",
                            filename=_pdf_filename(paper_id), content_disposition_type="inline",
                            headers={"Cache-Control": "private, no-store",
                                     "X-Content-Type-Options": "nosniff",
                                     "Content-Security-Policy": PDF_CSP,
                                     "Cross-Origin-Resource-Policy": "same-origin",
                                     "X-Frame-Options": "DENY"})

    # ---- Manuals: added by URL or upload, never searched for; private to the owner ----

    def manual_view(conn: sqlite3.Connection, user_id: int, paper_id: str,
                    run_id: int | None = None) -> dict:
        row = conn.execute("SELECT * FROM papers WHERE source = ? AND id = ?",
                           (USER_SOURCE, paper_id)).fetchone()
        return {"paper": decorate([row], {})[0],
                "download": download_rows(conn, user_id, [(USER_SOURCE, paper_id)])[0],
                "origin": conn.execute(
                    "SELECT origin FROM manuals WHERE user_id = ? AND paper_id = ?",
                    (user_id, paper_id)).fetchone()["origin"],
                "run_id": run_id}

    def finish_manual(conn: sqlite3.Connection, user_id: int, paper_id: str, part: Path,
                      title: str, origin: str, source_url: str, run_id: int | None,
                      **meta: object) -> dict:
        verdict = finalize_pdf(part, settings.pdf_root, user_id, USER_SOURCE, paper_id,
                               "", "", settings.pdf_max_bytes)
        if verdict.status == NEEDS_ACCESS:
            raise HTTPException(422, verdict.detail or REASONS.get(verdict.reason, "Not a PDF."))
        same = conn.execute(
            "SELECT p.title FROM downloads d JOIN papers p ON p.source = d.source AND"
            " p.id = d.paper_id WHERE d.user_id = ? AND d.source = ? AND d.sha256 = ?",
            (user_id, USER_SOURCE, verdict.sha256)).fetchone()
        if same is not None:
            if verdict.path:
                verdict.path.unlink(missing_ok=True)
            raise HTTPException(409, f"You already added this file as '{same['title']}'")
        # The title is the user's own words, so the file was not matched against a record.
        verdict.detail = ("The title is user-supplied; the file's identity was not checked "
                          "against a library record.")
        verdict.basis, verdict.score = "user_supplied", None
        record_verdict(conn, user_id, USER_SOURCE, paper_id, verdict, origin=origin,
                       source_url=source_url or origin, retrieved_at=now_iso(), **meta)
        store_manual(conn, user_id, paper_id, title, origin, source_url, run_id)
        return manual_view(conn, user_id, paper_id, run_id)

    @app.post("/api/manuals/url", status_code=201)
    async def add_manual_url(body: ManualUrl, user: User) -> dict:
        def work() -> dict:
            with closing(connect(settings.database_path)) as c:
                if body.run_id is not None:
                    owned_run(c, body.run_id, user["id"])
                recent = c.execute(
                    "SELECT COUNT(*) FROM download_attempts WHERE user_id = ?"
                    " AND created_at > datetime('now', '-1 hour')", (user["id"],)).fetchone()[0]
                if recent + 1 > settings.downloads_per_hour:
                    raise HTTPException(
                        429, f"Download limit reached: {settings.downloads_per_hour} files per "
                        "hour. Try again later.")
                c.execute("INSERT INTO download_attempts(user_id) VALUES(?)", (user["id"],))
                c.commit()
                url = body.url.strip()
                paper_id = new_manual_id()
                part = new_part(settings.pdf_root, user["id"], USER_SOURCE, paper_id)
                res = fetcher.fetch(url, pdf_sink(part, settings.pdf_max_bytes))
                if not res.ok:
                    part.unlink(missing_ok=True)
                    status = {"unsafe_url": 422, "html_returned": 422, "not_pdf": 422,
                              "too_large": 413}.get(res.code, 502)
                    raise HTTPException(status, res.detail or REASONS.get(res.code, "Failed."))
                title = clean_title(body.title, title_from_url(url))
                return finish_manual(c, user["id"], paper_id, part, title, "url", _plain(url),
                                     body.run_id, final_url=res.final_url,
                                     http_status=res.status)

        return await run_in_threadpool(work)

    @app.post("/api/manuals/upload", status_code=201)
    async def add_manual_upload(request: Request, user: User, title: str = "",
                                run_id: int | None = None) -> dict:
        def check_run() -> None:
            if run_id is not None:
                with closing(connect(settings.database_path)) as c:
                    owned_run(c, run_id, user["id"])

        await run_in_threadpool(check_run)
        paper_id = new_manual_id()
        part = new_part(settings.pdf_root, user["id"], USER_SOURCE, paper_id)
        await receive_pdf(request, part)

        def work() -> dict:
            with closing(connect(settings.database_path)) as c:
                return finish_manual(c, user["id"], paper_id, part, clean_title(title),
                                     "upload", "", run_id)

        return await run_in_threadpool(work)

    @app.get("/api/manuals")
    def list_manuals(user: User, conn: Conn) -> list[dict]:
        ids = [r["paper_id"] for r in conn.execute(
            "SELECT paper_id FROM manuals WHERE user_id = ? ORDER BY created_at DESC, rowid DESC",
            (user["id"],))]
        return [manual_view(conn, user["id"], i) for i in ids]

    @app.patch("/api/manuals/{paper_id}")
    def edit_manual(paper_id: str, body: ManualTitle, user: User, conn: Conn) -> dict:
        if not owns_manual(conn, user["id"], paper_id):
            raise HTTPException(404, "Manual not found")
        rename_manual(conn, paper_id, clean_title(body.title))
        return manual_view(conn, user["id"], paper_id)

    @app.post("/api/runs/{run_id}/manuals", status_code=201)
    def add_manual_to_run(run_id: int, body: ManualToRun, user: User, conn: Conn) -> dict:
        owned_run(conn, run_id, user["id"])
        if not owns_manual(conn, user["id"], body.paper_id):
            raise HTTPException(404, "Manual not found")
        add_to_run(conn, run_id, body.paper_id)
        conn.commit()
        return manual_view(conn, user["id"], body.paper_id, run_id)

    # ---- Membership: encrypted keys, institutional proxy link, private uploads ----

    # Each library's key, then its optional extra secrets (an institutional token).
    publisher_names: dict[str, str] = {}
    for lib in key_publishers():
        publisher_names[lib["id"]] = lib["name"]
        publisher_names.update({xid: label for xid, (parent, label) in EXTRA_KEYS.items()
                                if parent == lib["id"]})
    key_parent = {xid: parent for xid, (parent, _label) in EXTRA_KEYS.items()}

    def known_publisher(publisher: str) -> str:
        if publisher not in publisher_names:
            raise HTTPException(404, "Unknown publisher")
        return publisher

    def membership_view(conn: sqlite3.Connection, user_id: int) -> dict:
        problem = secret_problem(settings.app_secret_key)
        proxy = get_template(conn, user_id)
        return {
            "keys_enabled": not problem,
            "keys_disabled_reason": problem or None,
            "publishers": [
                {"id": pid, "name": name,
                 **({"parent": key_parent[pid]} if pid in key_parent else {}),
                 **key_status(conn, settings.app_secret_key, user_id, pid)}
                for pid, name in publisher_names.items()],
            "proxy": ({"template": proxy["template"], "updated_at": proxy["updated_at"],
                       "example": build_link(proxy["template"], doi=EXAMPLE_DOI)}
                      if proxy else None),
            "note": "An email address alone gives no access. Saved keys are stored encrypted. "
                    "Only Scopus and Elsevier / ScienceDirect use a saved key so far (your key, "
                    "plus the institutional token when you save one; ScienceDirect falls back "
                    "to your Scopus key and token); the other keys are kept for later "
                    "connectors.",
        }

    @app.get("/api/membership")
    def membership(user: User, conn: Conn) -> dict:
        return membership_view(conn, user["id"])

    @app.put("/api/membership/proxy")
    def put_proxy(body: TemplateBody, user: User, conn: Conn) -> dict:
        try:
            save_template(conn, user["id"], validate_template(body.template))
        except InvalidInput as exc:
            raise HTTPException(422, str(exc)) from exc
        return membership_view(conn, user["id"])

    @app.delete("/api/membership/proxy")
    def remove_proxy(user: User, conn: Conn) -> dict:
        delete_template(conn, user["id"])
        return membership_view(conn, user["id"])

    @app.post("/api/membership/proxy-link")
    def proxy_link(body: ProxyLinkRequest, user: User, conn: Conn) -> dict:
        try:
            if body.template is not None:
                template = validate_template(body.template)
            else:
                saved = get_template(conn, user["id"])
                if saved is None:
                    raise HTTPException(404, "Save an institutional proxy template first")
                template = saved["template"]
            link = build_link(template, doi=body.doi, url=body.url)
        except InvalidInput as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"link": link,
                "note": "Open this link in your browser while signed in to your institution. "
                        "BAYAN does not log in or fetch through the proxy."}

    @app.put("/api/membership/{publisher}/key")
    def put_key(publisher: str, body: KeyBody, user: User, conn: Conn) -> dict:
        known_publisher(publisher)
        try:
            save_key(conn, settings.app_secret_key, user["id"], publisher, clean_key(body.key))
        except SecretNotConfigured as exc:
            raise HTTPException(503, str(exc)) from exc
        except InvalidInput as exc:
            raise HTTPException(422, str(exc)) from exc
        return membership_view(conn, user["id"])

    @app.delete("/api/membership/{publisher}/key")
    def remove_key(publisher: str, user: User, conn: Conn) -> dict:
        delete_key(conn, user["id"], known_publisher(publisher))
        return membership_view(conn, user["id"])

    def upload_rows(conn: sqlite3.Connection, user_id: int) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT d.*, p.title, p.document_kind FROM downloads d"
            " LEFT JOIN papers p ON p.source = d.source AND p.id = d.paper_id"
            " WHERE d.user_id = ? AND d.origin = 'upload' ORDER BY d.updated_at DESC, d.rowid DESC",
            (user_id,)).fetchall()

    @app.get("/api/uploads")
    def my_uploads(user: User, conn: Conn) -> list[dict]:
        return [{**public_record(r), "title": r["title"] or "",
                 "kind": "manual" if r["document_kind"] == "manual" else "paper"}
                for r in upload_rows(conn, user["id"])]

    @app.delete("/api/uploads")
    def delete_upload(source: str, paper_id: str, user: User, conn: Conn) -> dict:
        mine = {(r["source"], r["paper_id"]) for r in upload_rows(conn, user["id"])}
        if (source, paper_id) not in mine:
            raise HTTPException(404, "Upload not found")
        for path in (pdf_path(settings.pdf_root, user["id"], source, paper_id),
                     quarantine_path(settings.pdf_root, user["id"], source, paper_id)):
            path.unlink(missing_ok=True)
        clear_pages(conn, user["id"], source, paper_id)
        conn.execute("DELETE FROM downloads WHERE user_id = ? AND source = ? AND paper_id = ?",
                     (user["id"], source, paper_id))
        if source == USER_SOURCE and owns_manual(conn, user["id"], paper_id):
            # A manual is nothing without its file: remove the record and its run entries too.
            conn.execute("DELETE FROM manuals WHERE user_id = ? AND paper_id = ?",
                         (user["id"], paper_id))
            conn.execute("DELETE FROM run_papers WHERE source = ? AND paper_id = ?",
                         (USER_SOURCE, paper_id))
            conn.execute("DELETE FROM paper_search WHERE source = ? AND id = ?",
                         (USER_SOURCE, paper_id))
            conn.execute("DELETE FROM papers WHERE source = ? AND id = ?",
                         (USER_SOURCE, paper_id))
        conn.commit()
        return {"deleted": {"source": source, "id": paper_id}}

    # ---- Translator (M24): machine translation to en/ar; never evidence ----

    def translator_error(exc: TranslateError) -> HTTPException:
        code = 503 if isinstance(exc, NotConfigured) else 429 if isinstance(exc, RateLimited) \
            else 502 if isinstance(exc, EngineError) else 422
        return HTTPException(code, str(exc))

    def resolve_source(source: str, text: str, fallback: str | None = None) -> str:
        if source != "auto":
            return source
        guess = detect_language(text) or (fallback if fallback in LANGUAGES else None)
        if guess is None:
            raise HTTPException(
                422, "Could not detect the source language; choose it from the list.")
        return guess

    def run_translation(conn: sqlite3.Connection, user_id: int, text: str, source: str,
                        target: str, origin: str = "text") -> dict:
        try:
            check_pair(source, target)
            result, cached = cached_or_translate(
                conn, user_id, translator, text, source, target,
                glossary_for(conn, user_id, source, target), origin)
        except TranslateError as exc:
            raise translator_error(exc) from exc
        return {**result.to_dict(), "cached": cached}

    def spend(conn: sqlite3.Connection, user_id: int, chars: int) -> None:
        if translator is None:
            raise translator_error(NotConfigured(NOT_CONFIGURED_MESSAGE))
        try:
            charge(conn, user_id, chars, settings.translations_per_hour,
                   settings.translate_max_chars)
        except TranslateError as exc:
            raise translator_error(exc) from exc

    @app.get("/api/translate/status")
    def translate_status(user: User) -> dict:
        return {
            "status": "ready" if translator else "not_configured",
            "message": "" if translator else NOT_CONFIGURED_MESSAGE,
            "engine": translator.name if translator else None,
            "targets": list(TARGETS), "sources": list(LANGUAGES),
            "max_chars": settings.translate_max_chars,
            "per_hour": settings.translations_per_hour,
            "ocr": {"available": ocr_available(),
                    "message": "" if ocr_available() else OCR_MISSING_MESSAGE},
        }

    @app.post("/api/translate")
    def translate_pasted(body: TranslateText, user: User, conn: Conn) -> dict:
        if not body.text.strip():
            raise HTTPException(422, "There is no text to translate.")
        spend(conn, user["id"], len(body.text))
        source = resolve_source(body.source_language, body.text)
        return run_translation(conn, user["id"], body.text, source, body.target_language)

    def own_paper(conn: sqlite3.Connection, user_id: int, source: str, paper_id: str) -> dict:
        if source == USER_SOURCE:
            if not owns_manual(conn, user_id, paper_id):
                raise HTTPException(404, "Paper not found")
            row = conn.execute("SELECT * FROM papers WHERE source = ? AND id = ?",
                               (source, paper_id)).fetchone()
            if row is None:
                raise HTTPException(404, "Paper not found")
            return decorate([row], {})[0]
        return user_papers(conn, user_id, [PaperRef(source=source, id=paper_id)])[0]

    @app.post("/api/translate/paper")
    def translate_paper(body: TranslatePaper, user: User, conn: Conn) -> dict:
        paper = own_paper(conn, user["id"], body.source, body.id)
        title, abstract = paper.get("title") or "", paper.get("abstract") or ""
        if not (title or abstract):
            raise HTTPException(422, "This paper has no title or abstract to translate.")
        spend(conn, user["id"], len(title) + len(abstract))
        sample = f"{title}\n{abstract}"
        source = resolve_source(
            body.source_language if body.source_language != "auto" else
            (paper.get("language") if paper.get("language") in LANGUAGES else "auto"),
            sample)
        out = {"paper": {"source": body.source, "id": body.id},
               "title": None, "abstract": None}
        if title:
            out["title"] = run_translation(conn, user["id"], title, source, body.target_language)
        if abstract:
            out["abstract"] = run_translation(conn, user["id"], abstract, source,
                                              body.target_language)
        return out

    @app.post("/api/translate/pdf")
    def translate_pdf(body: TranslatePdf, user: User, conn: Conn) -> dict:
        row = conn.execute(
            "SELECT status FROM downloads WHERE user_id = ? AND source = ? AND paper_id = ?",
            (user["id"], body.source, body.id)).fetchone()
        path = pdf_path(settings.pdf_root, user["id"], body.source, body.id)
        if row is None or row["status"] not in DOWNLOADED or not path.is_file():
            raise HTTPException(404, "No validated PDF of yours for this paper")
        if translator is None:
            raise translator_error(NotConfigured(NOT_CONFIGURED_MESSAGE))
        try:
            check_pair(body.source_language if body.source_language != "auto" else "en",
                       body.target_language)
            reader = PdfReader(str(path))
            pages = parse_pages(body.pages, len(reader.pages))
        except TranslateError as exc:
            raise translator_error(exc) from exc
        except Exception as exc:  # pypdf raises many types on damaged files
            raise HTTPException(422, "The PDF could not be read.") from exc
        if len(pages) > MAX_PDF_PAGES:
            raise HTTPException(422, f"Choose at most {MAX_PDF_PAGES} pages per request.")
        texts: dict[int, tuple[str, str]] = {}  # page -> (text, origin)
        scanned: list[int] = []
        for number in pages:
            try:
                text = (reader.pages[number - 1].extract_text() or "").strip()
            except Exception:
                text = ""
            if len(text) >= SCANNED_MIN_CHARS:
                texts[number] = (text, "pdf_text")
            else:
                scanned.append(number)
        notes: list[str] = []
        if scanned:
            if not ocr_available():
                if not texts:
                    raise HTTPException(422, OCR_MISSING_MESSAGE)
                notes.append(f"Pages {scanned} have no selectable text and OCR is not installed; "
                             "they were skipped.")
            else:
                lang_hint = body.source_language if body.source_language != "auto" else "en"
                for number in scanned:
                    text = ocr_page(path, number, lang_hint).strip()
                    if text:
                        texts[number] = (text, "ocr")
                    else:
                        notes.append(f"Page {number}: OCR found no text.")
        if not texts:
            raise HTTPException(422, "No text could be read from the chosen pages.")
        spend(conn, user["id"], sum(len(t) for t, _ in texts.values()))
        first = texts[min(texts)][0]
        source = resolve_source(body.source_language, first)
        out_pages = []
        for number in sorted(texts):
            text, origin = texts[number]
            res = run_translation(conn, user["id"], text, source, body.target_language, origin)
            out_pages.append({"page": number, **res})
        return {"paper": {"source": body.source, "id": body.id}, "source_language": source,
                "target_language": body.target_language, "engine": translator.name,
                "label": MACHINE_LABEL, "machine_translated": True, "evidence_quote": False,
                "pages": out_pages, "notes": notes}

    @app.get("/api/translate/glossary")
    def get_glossary(user: User, conn: Conn) -> list[dict]:
        return list_glossary(conn, user["id"])

    @app.put("/api/translate/glossary")
    def put_glossary(body: GlossaryTerm, user: User, conn: Conn) -> list[dict]:
        try:
            save_glossary_term(conn, user["id"], body.source_language, body.target_language,
                               body.source_term, body.target_term)
        except TranslateError as exc:
            raise translator_error(exc) from exc
        return list_glossary(conn, user["id"])

    @app.delete("/api/translate/glossary")
    def remove_glossary(source_language: str, target_language: str, source_term: str,
                        user: User, conn: Conn) -> list[dict]:
        if not delete_glossary_term(conn, user["id"], source_language, target_language,
                                    source_term):
            raise HTTPException(404, "Glossary term not found")
        return list_glossary(conn, user["id"])

    # ---- Planner agent (M3): area text -> a draft profile the user edits before searching ----

    def owned_plan(conn: sqlite3.Connection, plan_id: int, user_id: int) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM plans WHERE id = ? AND user_id = ?",
                           (plan_id, user_id)).fetchone()
        if not row:
            raise HTTPException(404, "Plan not found")
        return row

    @app.get("/api/planner")
    def planner_status(user: User) -> dict:
        return {"available": planner is not None,
                "model": planner.model if planner else None, "note": PLANNER_NOTE,
                "per_hour": settings.plans_per_hour}

    @app.post("/api/plans", status_code=201)
    def create_plan(body: PlanRequest, user: User, conn: Conn) -> dict:
        if planner is None:
            raise HTTPException(503, "The planner is not configured: ANTHROPIC_API_KEY is not "
                                     "set on the server.")
        recent = conn.execute(
            "SELECT COUNT(*) FROM plans WHERE user_id = ? AND cached = 0"
            " AND created_at > datetime('now', '-1 hour')", (user["id"],)).fetchone()[0]
        if recent >= settings.plans_per_hour:
            raise HTTPException(429, f"Planning limit reached: {settings.plans_per_hour} plans "
                                     "per hour. Try again later.")
        try:
            plan_id = make_plan(conn, planner, topic_lookup, user["id"], body)
        except ReaderError as exc:
            raise HTTPException(502, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return plan_record(owned_plan(conn, plan_id, user["id"]))

    @app.get("/api/plans")
    def list_plans(user: User, conn: Conn) -> list[dict]:
        return [{"id": r["id"], "area": r["area"], "edited": bool(r["edited"]),
                 "created_at": r["created_at"]}
                for r in conn.execute("SELECT id, area, edited, created_at FROM plans"
                                      " WHERE user_id = ? ORDER BY id DESC LIMIT 20",
                                      (user["id"],))]

    @app.get("/api/plans/{plan_id}")
    def get_plan(plan_id: int, user: User, conn: Conn) -> dict:
        return plan_record(owned_plan(conn, plan_id, user["id"]))

    @app.put("/api/plans/{plan_id}")
    def edit_plan(plan_id: int, body: Plan, user: User, conn: Conn) -> dict:
        row = owned_plan(conn, plan_id, user["id"])
        save_edit(conn, row, body)
        return plan_record(owned_plan(conn, plan_id, user["id"]))

    @app.get("/api/plans/{plan_id}/profile")
    def plan_profile(plan_id: int, user: User, conn: Conn, track: int | None = None) -> dict:
        """The plan as a search profile, ready for POST /api/search (main query or a track)."""
        row = owned_plan(conn, plan_id, user["id"])
        request = json.loads(row["request"])
        years = {k: request[k] for k in ("year_from", "year_to") if request.get(k)}
        try:
            profile = Plan.model_validate_json(row["plan"]).to_profile(track, **years)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return profile.model_dump()

    # ---- Reader agent (M8): page-cited evidence, verified quotes only ----

    READER_NOTE = ("The paper text is sent to the Anthropic API for analysis. Only quotes found "
                   "on the cited page are shown as evidence; statements are machine summaries.")

    @app.post("/api/reader", status_code=202)
    def start_reading(body: ReadRequest, background: BackgroundTasks, user: User,
                      conn: Conn) -> dict:
        if reader is None:
            raise HTTPException(503, "The reader is not configured: ANTHROPIC_API_KEY is not set "
                                     "on the server.")
        run = owned_run(conn, body.run_id, user["id"])
        in_run = {(p["source"], p["id"]) for p in run_papers(conn, run["id"], {})}
        wanted = list(dict.fromkeys((r.source, r.id) for r in body.papers))
        if any(k not in in_run for k in wanted):
            raise HTTPException(404, "One or more papers are not in this run")
        recent = conn.execute(
            "SELECT COUNT(*) FROM reader_attempts WHERE user_id = ?"
            " AND created_at > datetime('now', '-1 hour')", (user["id"],)).fetchone()[0]
        if recent + len(wanted) > settings.readings_per_hour:
            raise HTTPException(
                429, f"Reading limit reached: {settings.readings_per_hour} papers per hour "
                f"({max(0, settings.readings_per_hour - recent)} left). Try again later.")
        conn.executemany("INSERT INTO reader_attempts(user_id) VALUES(?)",
                         [(user["id"],)] * len(wanted))
        cur = conn.execute(
            "INSERT INTO jobs(kind, payload, status) VALUES('reader', ?, 'pending')",
            (json.dumps({"user_id": user["id"], "run_id": run["id"], "papers": wanted}),))
        conn.commit()
        background.add_task(run_reader_job, settings.database_path, cur.lastrowid, reader)
        return {"job_id": cur.lastrowid, "queued": [{"source": s, "id": i} for s, i in wanted],
                "model": reader.model, "note": READER_NOTE}

    def reading_rows(conn: sqlite3.Connection, user_id: int,
                     keys: list[tuple[str, str]]) -> list[dict]:
        out = []
        for source, paper_id in keys:
            row = conn.execute("SELECT * FROM reader_results WHERE user_id = ? AND source = ?"
                               " AND paper_id = ?", (user_id, source, paper_id)).fetchone()
            out.append(result_record(row, source, paper_id))
        return out

    @app.get("/api/reader/jobs/{job_id}")
    def reader_job(job_id: int, user: User, conn: Conn) -> dict:
        job = conn.execute("SELECT id, kind, payload, status, error FROM jobs WHERE id = ?",
                           (job_id,)).fetchone()
        payload = json.loads(job["payload"]) if job and job["kind"] == "reader" else {}
        if not payload or payload.get("user_id") != user["id"]:
            raise HTTPException(404, "Job not found")
        papers = reading_rows(conn, user["id"], [tuple(p) for p in payload["papers"]])
        return {"id": job["id"], "status": job["status"], "error": job["error"],
                "total": len(papers), "papers": papers}

    @app.get("/api/evidence")
    def get_evidence(run_id: int, user: User, conn: Conn,
                     include_rejected: bool = False) -> dict:
        """Verified evidence for the papers of a run that have been read, with the outcome of
        every dimension. Rejected items appear only with include_rejected=true."""
        run = owned_run(conn, run_id, user["id"])
        keys = [(p["source"], p["id"]) for p in run_papers(conn, run["id"], {})]
        papers = []
        for record in reading_rows(conn, user["id"], keys):
            if record["status"] == "not_requested":
                continue
            record["evidence"] = evidence_rows(conn, user["id"], record["source"],
                                               record["id"], include_rejected)
            papers.append(record)
        return {"run_id": run["id"], "dimensions": DIMENSION_LABELS, "note": READER_NOTE,
                "papers": papers}

    # ---- Concept mapper (M17): verified concept mentions, merged across papers and languages ----

    CONCEPT_NOTE = ("The paper text is sent to the Anthropic API. A concept is shown only with "
                    "quotes found on the cited page that contain its label. Merges by English "
                    "name, by the model or by you are listed on each node; the original labels "
                    "are kept.")

    def concept_service() -> ReaderClient:
        if concept_client is None:
            raise HTTPException(503, "The concept mapper is not configured: ANTHROPIC_API_KEY is "
                                     "not set on the server.")
        return concept_client

    def concept_attempts(conn: sqlite3.Connection, user_id: int, kind: str) -> int:
        return conn.execute(
            "SELECT COUNT(*) FROM concept_attempts WHERE user_id = ? AND kind = ?"
            " AND created_at > datetime('now', '-1 hour')", (user_id, kind)).fetchone()[0]

    def run_keys(conn: sqlite3.Connection, run_id: int) -> list[tuple[str, str]]:
        return [(p["source"], p["id"]) for p in run_papers(conn, run_id, {})]

    def concept_rows(conn: sqlite3.Connection, user_id: int,
                     keys: list[tuple[str, str]]) -> list[dict]:
        out = []
        for source, paper_id in keys:
            row = conn.execute("SELECT * FROM concept_results WHERE user_id = ? AND source = ?"
                               " AND paper_id = ?", (user_id, source, paper_id)).fetchone()
            out.append(concept_record(row, source, paper_id))
        return out

    def done_keys(conn: sqlite3.Connection, user_id: int, run_id: int) -> list[tuple[str, str]]:
        return [(r["source"], r["id"]) for r in concept_rows(conn, user_id, run_keys(conn, run_id))
                if r["status"] == "done"]

    @app.post("/api/concepts", status_code=202)
    def start_concepts(body: ReadRequest, background: BackgroundTasks, user: User,
                       conn: Conn) -> dict:
        client = concept_service()
        run = owned_run(conn, body.run_id, user["id"])
        in_run = set(run_keys(conn, run["id"]))
        wanted = list(dict.fromkeys((r.source, r.id) for r in body.papers))
        if any(k not in in_run for k in wanted):
            raise HTTPException(404, "One or more papers are not in this run")
        recent = concept_attempts(conn, user["id"], "extract")
        limit = settings.concept_readings_per_hour
        if recent + len(wanted) > limit:
            raise HTTPException(429, f"Concept extraction limit reached: {limit} papers per hour "
                                     f"({max(0, limit - recent)} left). Try again later.")
        conn.executemany("INSERT INTO concept_attempts(user_id, kind) VALUES(?, 'extract')",
                         [(user["id"],)] * len(wanted))
        cur = conn.execute(
            "INSERT INTO jobs(kind, payload, status) VALUES('concepts', ?, 'pending')",
            (json.dumps({"user_id": user["id"], "run_id": run["id"], "papers": wanted}),))
        conn.commit()
        background.add_task(run_concept_job, settings.database_path, cur.lastrowid, client)
        return {"job_id": cur.lastrowid, "queued": [{"source": s, "id": i} for s, i in wanted],
                "model": client.model, "note": CONCEPT_NOTE}

    @app.get("/api/concepts/jobs/{job_id}")
    def concept_job(job_id: int, user: User, conn: Conn) -> dict:
        job = conn.execute("SELECT id, kind, payload, status, error FROM jobs WHERE id = ?",
                           (job_id,)).fetchone()
        payload = json.loads(job["payload"]) if job and job["kind"] == "concepts" else {}
        if not payload or payload.get("user_id") != user["id"]:
            raise HTTPException(404, "Job not found")
        papers = concept_rows(conn, user["id"], [tuple(p) for p in payload["papers"]])
        return {"id": job["id"], "status": job["status"], "error": job["error"],
                "total": len(papers), "papers": papers}

    @app.get("/api/concepts")
    def get_concepts(run_id: int, user: User, conn: Conn) -> dict:
        """The run's concept nodes from the papers whose extraction is done. Only verified
        mentions are included; every node lists its papers, pages, quotes and labels."""
        run = owned_run(conn, run_id, user["id"])
        papers = [r for r in concept_rows(conn, user["id"], run_keys(conn, run["id"]))
                  if r["status"] != "not_requested"]
        done = [(r["source"], r["id"]) for r in papers if r["status"] == "done"]
        nodes = build_nodes(conn, user["id"], run["id"], done)
        return {"run_id": run["id"], "types": {t: TYPE_LABELS[t] for t in CONCEPT_TYPES},
                "note": CONCEPT_NOTE, "papers": papers, "nodes": nodes}

    @app.post("/api/concepts/normalize")
    def normalize_concepts(body: NormalizeRequest, user: User, conn: Conn) -> dict:
        client = concept_service()
        run = owned_run(conn, body.run_id, user["id"])
        if concept_attempts(conn, user["id"], "normalize") >= settings.concept_merges_per_hour:
            raise HTTPException(429, f"Merge limit reached: {settings.concept_merges_per_hour} "
                                     "synonym passes per hour. Try again later.")
        conn.execute("INSERT INTO concept_attempts(user_id, kind) VALUES(?, 'normalize')",
                     (user["id"],))
        conn.commit()
        try:
            result = normalize(conn, client, user["id"], run["id"],
                               done_keys(conn, user["id"], run["id"]), body.fresh)
        except ReaderError as exc:
            raise HTTPException(502, str(exc)) from exc
        return {**result, "model": client.model}

    @app.post("/api/concepts/merge")
    def merge_concepts(body: ConceptMergeRequest, user: User, conn: Conn) -> dict:
        run = owned_run(conn, body.run_id, user["id"])
        nodes = build_nodes(conn, user["id"], run["id"], done_keys(conn, user["id"], run["id"]))
        try:
            key = merge_nodes(conn, user["id"], run["id"], nodes, body.keys)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"key": key}

    @app.post("/api/concepts/split")
    def split_concept(body: ConceptSplitRequest, user: User, conn: Conn) -> dict:
        run = owned_run(conn, body.run_id, user["id"])
        nodes = build_nodes(conn, user["id"], run["id"], done_keys(conn, user["id"], run["id"]))
        try:
            split_member(conn, user["id"], run["id"], nodes, body.key)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"key": body.key}

    # ---- Map-based gap hints (M19): computed from co-occurrence, no model call ----

    @app.get("/api/concepts/gaps")
    def concept_gaps(run_id: int, user: User, conn: Conn,
                     min_papers: Annotated[int, Query(ge=1, le=MAX_MIN_PAPERS)] = MIN_PAPERS,
                     ) -> dict:
        """Clusters, bridges, co-occurrence edges and gap hints from the run's concept map.
        Every hint is an unverified candidate limited to the chosen papers; `min_papers` is the
        support a concept needs to take part in pair and method hints."""
        run = owned_run(conn, run_id, user["id"])
        done = done_keys(conn, user["id"], run["id"])
        nodes = build_nodes(conn, user["id"], run["id"], done)
        topic_row = latest_map(conn, user["id"], run["id"], done_only=True)
        topic = (topic_hints(json.loads(topic_row["result"]), min_papers) if topic_row
                 else None)
        return {"run_id": run["id"], **map_gaps(nodes, done, min_papers), "topic_hints": topic}

    # ---- Idea proposer (M10): SciPIP-style pipeline over the run's own papers ----

    def ideas_service() -> ReaderClient:
        if ideas_client is None:
            raise HTTPException(503, "The idea proposer is not configured: ANTHROPIC_API_KEY is "
                                     "not set on the server.")
        return ideas_client

    def owned_idea(conn: sqlite3.Connection, idea_id: int, user_id: int) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM idea_runs WHERE id = ? AND user_id = ?",
                           (idea_id, user_id)).fetchone()
        if row is None:
            raise HTTPException(404, "Idea run not found")
        return row

    @app.post("/api/ideas", status_code=202)
    def start_ideas(body: IdeaRequest, background: BackgroundTasks, user: User,
                    conn: Conn) -> dict:
        """Queue one pipeline run: entities, brainstorm, retrieval, inspirations, ideas,
        integration and proposal drafts, each step recorded. Poll GET /api/ideas/{id}."""
        client = ideas_service()
        run = owned_run(conn, body.run_id, user["id"])
        in_run = set(run_keys(conn, run["id"]))
        wanted = list(dict.fromkeys((r.source, r.id) for r in body.papers))
        if any(k not in in_run for k in wanted):
            raise HTTPException(404, "One or more papers are not in this run")
        recent = conn.execute("SELECT COUNT(*) FROM idea_attempts WHERE user_id = ?"
                              " AND created_at > datetime('now', '-1 hour')",
                              (user["id"],)).fetchone()[0]
        if recent >= settings.idea_runs_per_hour:
            raise HTTPException(429, f"Idea limit reached: {settings.idea_runs_per_hour} runs "
                                     "per hour. Try again later.")
        request = {"papers": [{"source": s, "id": i} for s, i in wanted],
                   "idea_count": body.idea_count, "proposal_count": body.proposal_count,
                   "brainstorm": body.brainstorm}
        conn.execute("INSERT INTO idea_attempts(user_id) VALUES(?)", (user["id"],))
        cur = conn.execute(
            "INSERT INTO idea_runs(user_id, run_id, status, background, request)"
            " VALUES(?,?,'pending',?,?)", (user["id"], run["id"], body.background,
                                          json.dumps(request)))
        idea_id = cur.lastrowid
        job = conn.execute(
            "INSERT INTO jobs(kind, payload, status) VALUES('ideas', ?, 'pending')",
            (json.dumps({**request, "idea_id": idea_id, "user_id": user["id"],
                         "run_id": run["id"], "papers": wanted,
                         "background": body.background}),))
        conn.execute("UPDATE idea_runs SET job_id = ? WHERE id = ?", (job.lastrowid, idea_id))
        conn.commit()
        background.add_task(run_idea_job, settings.database_path, job.lastrowid, client,
                            settings.idea_inspiration_papers)
        return {"id": idea_id, "job_id": job.lastrowid, "status": "pending",
                "model": client.model, "note": IDEA_NOTE}

    @app.get("/api/ideas")
    def list_ideas(run_id: int, user: User, conn: Conn) -> list[dict]:
        run = owned_run(conn, run_id, user["id"])
        rows = conn.execute("SELECT * FROM idea_runs WHERE user_id = ? AND run_id = ?"
                            " ORDER BY id DESC", (user["id"], run["id"])).fetchall()
        return [idea_record(r, full=False) for r in rows]

    @app.get("/api/ideas/{idea_id}")
    def get_ideas(idea_id: int, user: User, conn: Conn) -> dict:
        return idea_record(owned_idea(conn, idea_id, user["id"]))

    # ---- Topic mapping (M26): main topics and subtopics for the run's papers ----

    def topics_service() -> ReaderClient:
        if topics_client is None:
            raise HTTPException(503, "Topic mapping is not configured: ANTHROPIC_API_KEY is not "
                                     "set on the server.")
        return topics_client

    def topic_budget(conn: sqlite3.Connection, user_id: int, kind: str) -> None:
        recent = conn.execute("SELECT COUNT(*) FROM topic_attempts WHERE user_id = ?"
                              " AND created_at > datetime('now', '-1 hour')",
                              (user_id,)).fetchone()[0]
        if recent >= settings.topic_runs_per_hour:
            raise HTTPException(429, f"Topic limit reached: {settings.topic_runs_per_hour} "
                                     "suggestions or mappings per hour. Try again later.")
        conn.execute("INSERT INTO topic_attempts(user_id, kind) VALUES(?, ?)", (user_id, kind))
        conn.commit()

    def topic_scope(conn: sqlite3.Connection, run: sqlite3.Row,
                    body: TopicRequest) -> list[tuple[str, str]]:
        """The ticked papers, checked against the run (only used for the 'selected' scope)."""
        in_run = set(run_keys(conn, run["id"]))
        wanted = list(dict.fromkeys((r.source, r.id) for r in body.papers))
        if any(k not in in_run for k in wanted):
            raise HTTPException(404, "One or more papers are not in this run")
        if body.scope == "selected" and not wanted:
            raise HTTPException(422, "Tick at least one paper, or map all collected papers.")
        return wanted

    @app.post("/api/topics/suggest")
    def suggest_topics(body: TopicRequest, user: User, conn: Conn) -> dict:
        """The model's proposed main topics and subtopics for the chosen papers, with the
        researcher's topics of interest kept. Nothing is mapped yet."""
        client = topics_service()
        run = owned_run(conn, body.run_id, user["id"])
        wanted = topic_scope(conn, run, body)
        papers = scope_papers(conn, run["id"], body.scope, wanted)
        if not papers:
            raise HTTPException(422, "There are no papers to organise in this scope.")
        topic_budget(conn, user["id"], "suggest")
        own = clean_own_topics(body.own_topics)
        try:
            taxonomy, cached = suggest(conn, client, user["id"], run_area(conn, run["id"]),
                                       papers, own)
        except ReaderError as exc:
            raise HTTPException(502, str(exc)) from exc
        if not taxonomy:
            raise HTTPException(502, "The model proposed no topics for these papers.")
        return {"run_id": run["id"], "scope": body.scope, "papers": len(papers),
                "own_topics": own, "taxonomy": taxonomy, "cached": cached,
                "model": client.model}

    @app.post("/api/topics", status_code=202)
    def start_topics(body: TopicRequest, background: BackgroundTasks, user: User,
                     conn: Conn) -> dict:
        """Queue one mapping: the topic structure (unless given) and the assignment of every
        paper in the scope. Poll GET /api/topics/{id}."""
        client = topics_service()
        run = owned_run(conn, body.run_id, user["id"])
        wanted = topic_scope(conn, run, body)
        if not scope_papers(conn, run["id"], body.scope, wanted):
            raise HTTPException(422, "There are no papers to organise in this scope.")
        topic_budget(conn, user["id"], "map")
        taxonomy = ([t.model_dump() for t in body.taxonomy] if body.taxonomy is not None
                    else None)
        if taxonomy is not None and not taxonomy:
            raise HTTPException(422, "Keep at least one topic, or let BAYAN propose them.")
        request = {"scope": body.scope, "papers": [{"source": s, "id": i} for s, i in wanted],
                   "own_topics": clean_own_topics(body.own_topics), "taxonomy": taxonomy}
        cur = conn.execute(
            "INSERT INTO topic_maps(user_id, run_id, status, scope, request)"
            " VALUES(?,?,'pending',?,?)", (user["id"], run["id"], body.scope,
                                          json.dumps(request)))
        map_id = cur.lastrowid
        job = conn.execute(
            "INSERT INTO jobs(kind, payload, status) VALUES('topics', ?, 'pending')",
            (json.dumps({**request, "papers": wanted, "map_id": map_id, "user_id": user["id"],
                         "run_id": run["id"]}),))
        conn.execute("UPDATE topic_maps SET job_id = ? WHERE id = ?", (job.lastrowid, map_id))
        conn.commit()
        background.add_task(run_topic_job, settings.database_path, job.lastrowid, client)
        return {"id": map_id, "job_id": job.lastrowid, "status": "pending",
                "model": client.model, "note": TOPIC_NOTE}

    def topic_detail(row: sqlite3.Row, min_papers: int = MIN_PAPERS) -> dict:
        out = map_record(row)
        if out["result"]:
            out["hints"] = topic_hints(out["result"], min_papers)
        return out

    @app.get("/api/topics")
    def list_topics(run_id: int, user: User, conn: Conn) -> dict:
        """The latest mapping of the run in full (with its gap hints), and earlier ones."""
        run = owned_run(conn, run_id, user["id"])
        rows = conn.execute("SELECT * FROM topic_maps WHERE user_id = ? AND run_id = ?"
                            " ORDER BY id DESC", (user["id"], run["id"])).fetchall()
        return {"run_id": run["id"], "latest": topic_detail(rows[0]) if rows else None,
                "earlier": [map_record(r, full=False) for r in rows[1:]],
                "configured": topics_client is not None}

    @app.get("/api/topics/{map_id}")
    def get_topics(map_id: int, user: User, conn: Conn) -> dict:
        row = conn.execute("SELECT * FROM topic_maps WHERE id = ? AND user_id = ?",
                           (map_id, user["id"])).fetchone()
        if row is None:
            raise HTTPException(404, "Topic mapping not found")
        return topic_detail(row)

    return app


app = create_app()
