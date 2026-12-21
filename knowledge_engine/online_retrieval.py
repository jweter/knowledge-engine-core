"""Online source retrieval: question to evidence bundle, with no local corpus (KEC-3).

This is the first working step of the online Research Report pipeline. It builds on the
KEC-1 contract (``online_evidence``) and the existing federated discovery broker, and it
keeps no permanent corpus: retrieved text lives in a small, expiring, size-capped cache
whose files are named ``<content_sha256>.txt`` -- the layout ``ke online-evidence-validate
--contents-dir`` already reads.

Safety properties (each covered by tests):

* HTTPS only, no URL credentials, port 443 only.
* Every hostname is resolved first and every address must be globally routable; loopback,
  private, link-local, reserved and shared-address ranges (and IPv4-mapped forms of them)
  are refused. The connection then goes to the *validated address* with the original host
  name for TLS, so a DNS answer cannot change between the check and the connect.
* Redirects are followed manually, at most ``max_redirects`` hops, and every hop passes the
  same checks (a redirect to http, a private address or another port is refused).
* Response size, wall-clock timeout, cache size and cache lifetime are bounded; compressed
  responses are not requested, so there is no decompression expansion.
* Failures are recorded, never hidden: an unretrievable source becomes an ``OnlineSource``
  with a status and a reason, and can never be quoted.
* Excerpts are exact slices of the stored text chosen by plain term overlap with the
  question. Nothing is generated, so nothing can be fabricated, and the finished bundle is
  re-verified against the cache before it is returned.

The stored text is what is hashed. ``text/plain`` is stored exactly as decoded (no newline
translation); HTML/XML is reduced to text by one deterministic function, and that reduced
text is what offsets refer to. PDFs are not extracted in this slice and are reported as
unavailable.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import ipaddress
import os
import re
import socket
import ssl
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import Message
from html.parser import HTMLParser
from pathlib import Path
from typing import Protocol
from urllib.parse import urljoin, urlsplit

from knowledge_engine.federated_discovery import (
    DiscoveryQuery,
    FederatedCandidate,
    FederatedSearchResult,
    ProviderObservation,
)
from knowledge_engine.federated_discovery_service import (
    FederatedDiscoveryService,
    FederatedSearchExecution,
)
from knowledge_engine.online_evidence import (
    MAX_EXCERPT_CHARS,
    EvidenceExcerpt,
    OnlineEvidenceBundle,
    OnlineEvidenceError,
    OnlineSource,
    ProviderCoverage,
    RetrievalStatus,
    verify_against_retrieved_content,
)
from knowledge_engine.utils import normalize_whitespace

USER_AGENT = "knowledge-engine-online-research/1 (+https://github.com/jweter/knowledge-engine-core)"
_CACHE_FILE = re.compile(r"^[0-9a-f]{64}\.txt$")
_PARTIAL_FILE = re.compile(r"^ke-cache-[0-9a-f]{32}\.partial$")
_TEXT_TYPES = {"text/plain"}
_MARKUP_TYPES = {"text/html", "application/xhtml+xml", "application/xml", "text/xml"}
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "are",
        "was",
        "were",
        "with",
        "that",
        "this",
        "from",
        "have",
        "has",
        "had",
        "not",
        "but",
        "can",
        "does",
        "did",
        "into",
        "than",
        "then",
        "their",
        "there",
        "these",
        "those",
        "what",
        "which",
        "who",
        "whom",
        "when",
        "where",
        "why",
        "how",
        "about",
        "after",
        "before",
        "between",
        "during",
        "over",
        "under",
        "again",
        "further",
        "once",
        "only",
        "own",
        "same",
        "some",
        "such",
        "too",
        "very",
        "will",
        "would",
        "could",
        "should",
        "any",
        "all",
        "both",
        "each",
        "few",
        "more",
        "most",
        "other",
        "its",
        "it's",
        "you",
        "your",
        "our",
        "out",
        "off",
        "per",
        "via",
    }
)


class UnsafeUrlError(ValueError):
    """A URL, redirect or resolved address that retrieval refuses to contact."""


class RetrievalFailure(Exception):
    """A source could not be retrieved; carries the status and reason to record."""

    def __init__(self, status: RetrievalStatus, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


@dataclass(frozen=True)
class RetrievalLimits:
    """Every bound on one online research run."""

    max_sources: int = 3
    max_response_bytes: int = 2_000_000
    timeout_seconds: float = 20.0
    max_redirects: int = 3
    max_excerpts_per_source: int = 3
    excerpt_chars: int = 600
    cache_max_bytes: int = 20_000_000
    cache_max_age_seconds: float = 3600.0

    def __post_init__(self) -> None:
        if min(self.max_sources, self.max_excerpts_per_source) < 1:
            raise ValueError("max_sources and max_excerpts_per_source must be positive.")
        if self.max_redirects < 0 or self.timeout_seconds <= 0:
            raise ValueError("max_redirects must not be negative and timeout must be positive.")
        if not 1 <= self.excerpt_chars <= MAX_EXCERPT_CHARS:
            raise ValueError(f"excerpt_chars must be between 1 and {MAX_EXCERPT_CHARS}.")
        if self.max_response_bytes < 1 or self.cache_max_bytes < self.max_response_bytes:
            raise ValueError("cache_max_bytes must be at least max_response_bytes.")
        if self.cache_max_age_seconds <= 0:
            raise ValueError("cache_max_age_seconds must be positive.")


# --- URL safety -------------------------------------------------------------------------


Resolver = Callable[[str, int], Sequence[str]]


def system_resolver(host: str, port: int) -> Sequence[str]:
    """Resolve ``host`` to every address the system would connect to."""

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as error:
        raise OSError(f"cannot resolve {host}") from error
    return tuple(dict.fromkeys(str(info[4][0]) for info in infos))


def _is_public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def check_public_https_url(url: str, resolver: Resolver = system_resolver) -> tuple[str, str]:
    """Validate ``url`` and return ``(hostname, validated_ip)`` to connect to.

    Raises ``UnsafeUrlError`` for anything but a plain HTTPS URL whose host resolves
    only to globally routable addresses.
    """

    parts = urlsplit(url.strip())
    if parts.scheme != "https":
        raise UnsafeUrlError(f"only https URLs are retrieved, not {parts.scheme or 'none'!r}")
    host = parts.hostname
    if not host:
        raise UnsafeUrlError("URL has no host")
    if parts.username is not None or parts.password is not None:
        raise UnsafeUrlError("URLs with credentials are refused")
    try:
        port = parts.port
    except ValueError as error:
        raise UnsafeUrlError("URL has an invalid port") from error
    if port not in (None, 443):
        raise UnsafeUrlError(f"port {port} is refused (only 443)")
    try:
        addresses = tuple(resolver(host, 443))
    except OSError as error:
        raise RetrievalFailure(RetrievalStatus.FAILED, f"cannot resolve {host}") from error
    if not addresses:
        raise RetrievalFailure(RetrievalStatus.FAILED, f"{host} resolved to no address")
    blocked = [address for address in addresses if not _is_public_address(address)]
    if blocked:
        raise UnsafeUrlError(f"{host} resolves to a non-public address ({blocked[0]})")
    return host, addresses[0]


# --- Fetching ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FetchedPage:
    final_url: str
    status: int
    content_type: str
    body: bytes


class Searcher(Protocol):
    """What the workflow needs from discovery (``FederatedDiscoveryBroker`` satisfies it)."""

    def search(self, query: DiscoveryQuery) -> FederatedSearchResult:
        """Run one provider-neutral search."""


class RecordedSearcher:
    """Adapts the recording ``FederatedDiscoveryService`` to the ``Searcher`` protocol.

    Every search is persisted to the federated ledger before it is returned (FRD-6); the
    last execution is kept so callers can report the run identity.
    """

    def __init__(self, service: FederatedDiscoveryService) -> None:
        self._service = service
        self.execution: FederatedSearchExecution | None = None

    def search(self, query: DiscoveryQuery) -> FederatedSearchResult:
        self.execution = self._service.search(query)
        return self.execution.result


class Fetcher(Protocol):
    def fetch(self, url: str) -> FetchedPage:
        """Fetch one URL under the retrieval limits, or raise ``RetrievalFailure``."""


class _Response(Protocol):
    status: int

    def getheader(self, name: str, default: str | None = None) -> str | None: ...

    def read1(self, amt: int) -> bytes: ...


class _Connection(Protocol):
    """The ``http.client`` subset the fetcher uses, with its real positional signature."""

    def request(
        self,
        method: str,
        url: str,
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None: ...

    def getresponse(self) -> _Response: ...

    def set_timeout(self, seconds: float) -> None: ...

    def abort(self) -> None: ...

    def close(self) -> None: ...


ConnectionFactory = Callable[[str, str, float], _Connection]

_READ_CHUNK = 16_384


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS to a pre-validated address, with TLS verified against the original host."""

    def __init__(self, host: str, address: str, timeout: float, port: int = 443) -> None:
        super().__init__(host, port=port, timeout=timeout)
        self._address = address
        self._tls = ssl.create_default_context()
        self._raw: socket.socket | None = None

    def connect(self) -> None:
        sock = socket.create_connection((self._address, self.port), self.timeout)
        self._raw = sock  # reachable by abort() even while the TLS handshake is in progress
        self.sock = self._tls.wrap_socket(sock, server_hostname=self.host)

    def abort(self) -> None:
        """Deadline watchdog (another thread): unblock whatever read or handshake is waiting."""

        for candidate in (self.sock, self._raw):
            if candidate is not None:
                with contextlib.suppress(OSError):
                    candidate.shutdown(socket.SHUT_RDWR)

    def set_timeout(self, seconds: float) -> None:
        """Tighten the per-operation socket timeout to what is left of the deadline."""

        self.timeout = seconds
        if self.sock is not None:
            self.sock.settimeout(seconds)


def _pinned_connection(host: str, address: str, timeout: float) -> _Connection:
    return _PinnedHTTPSConnection(host, address, timeout)  # type: ignore[return-value]


class SafeHttpsFetcher:
    """Bounded, redirect-checked, address-pinned HTTPS GET."""

    def __init__(
        self,
        limits: RetrievalLimits,
        *,
        resolver: Resolver = system_resolver,
        connection_factory: ConnectionFactory = _pinned_connection,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limits = limits
        self._resolver = resolver
        self._connect = connection_factory
        self._clock = clock

    def _remaining(self, deadline: float) -> float:
        left = deadline - self._clock()
        if left <= 0:
            raise RetrievalFailure(RetrievalStatus.FAILED, "Retrieval timed out.")
        return left

    def fetch(self, url: str) -> FetchedPage:
        """One monotonic deadline covers the address checks, every connection and every read."""

        deadline = self._clock() + self._limits.timeout_seconds
        current = url
        for _hop in range(self._limits.max_redirects + 1):
            self._remaining(deadline)
            try:
                host, address = check_public_https_url(current, self._resolver)
            except UnsafeUrlError as error:
                raise RetrievalFailure(
                    RetrievalStatus.NOT_PERMITTED, f"Unsafe URL: {error}"
                ) from error
            parts = urlsplit(current)
            target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            budget = self._remaining(deadline)
            connection = self._connect(host, address, budget)
            expired = threading.Event()
            # Socket timeouts bound each read, not the whole exchange: a server trickling its
            # status line or headers would outlast them. The watchdog shuts the socket at the
            # absolute deadline so even a blocked header read ends on time.
            watchdog = threading.Timer(budget, self._expire, (expired, connection))
            watchdog.daemon = True
            try:
                watchdog.start()
                connection.request(
                    "GET",
                    target,
                    headers={
                        "User-Agent": USER_AGENT,
                        "Accept": "text/html, text/plain, application/xml;q=0.9",
                        "Accept-Encoding": "identity",
                    },
                )
                connection.set_timeout(self._remaining(deadline))
                response = connection.getresponse()
                self._raise_if_expired(expired)
                location = response.getheader("Location")
                if 300 <= response.status < 400 and location:
                    current = urljoin(current, location)
                    continue
                return self._finish(current, response, connection, deadline, expired)
            except TimeoutError as error:
                raise RetrievalFailure(RetrievalStatus.FAILED, "Retrieval timed out.") from error
            except (OSError, http.client.HTTPException, ssl.SSLError) as error:
                self._raise_if_expired(expired)  # an aborted read surfaces as a transport error
                raise RetrievalFailure(
                    RetrievalStatus.FAILED, f"Transport error: {type(error).__name__}"
                ) from error
            finally:
                watchdog.cancel()
                connection.close()
        raise RetrievalFailure(
            RetrievalStatus.FAILED, f"More than {self._limits.max_redirects} redirects."
        )

    @staticmethod
    def _expire(expired: threading.Event, connection: _Connection) -> None:
        expired.set()
        connection.abort()

    @staticmethod
    def _raise_if_expired(expired: threading.Event) -> None:
        if expired.is_set():
            raise RetrievalFailure(RetrievalStatus.FAILED, "Retrieval timed out.")

    def _finish(
        self,
        url: str,
        response: _Response,
        connection: _Connection,
        deadline: float,
        expired: threading.Event,
    ) -> FetchedPage:
        limit = self._limits.max_response_bytes
        declared = response.getheader("Content-Length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            raise RetrievalFailure(RetrievalStatus.FAILED, f"Response exceeds {limit} bytes.")
        chunks: list[bytes] = []
        received = 0
        while True:  # read1 returns after one socket read, so the deadline is checked per chunk
            connection.set_timeout(self._remaining(deadline))
            chunk = response.read1(min(_READ_CHUNK, limit + 1 - received))
            if not chunk:
                self._raise_if_expired(expired)  # an aborted socket reads as a clean EOF
                break
            received += len(chunk)
            if received > limit:
                raise RetrievalFailure(RetrievalStatus.FAILED, f"Response exceeds {limit} bytes.")
            chunks.append(chunk)
        return FetchedPage(
            url, response.status, response.getheader("Content-Type") or "", b"".join(chunks)
        )


# --- Bounded temporary cache ------------------------------------------------------------


class CacheBudgetError(OSError):
    """A single text is larger than the whole cache budget."""


class BoundedTextCache:
    """Expiring, size-capped store of retrieved texts, named ``<content_sha256>.txt``.

    It owns one directory and only ever touches files matching that exact name pattern,
    so user documents placed anywhere (including next to it) are never deleted.
    """

    def __init__(
        self,
        directory: Path,
        *,
        max_bytes: int,
        max_age_seconds: float,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if directory.is_symlink():
            raise ValueError("The cache directory must not be a symbolic link.")
        directory.mkdir(parents=True, exist_ok=True)
        self.directory = directory
        self.max_bytes = max_bytes
        self.max_age_seconds = max_age_seconds
        self._clock = clock
        self._held: dict[str, int] = {}

    def put(self, text: str, *, hold: bool = False) -> str:
        """Store ``text`` byte-exactly and return its SHA-256.

        ``hold`` pins the text for the current run: pruning never evicts or expires a held
        text until ``release()``. Holding fails with ``CacheBudgetError`` when the held texts
        together would not fit the budget, so a run never cites content it cannot keep.
        """

        data = text.encode("utf-8")
        if len(data) > self.max_bytes:
            raise CacheBudgetError(f"Text of {len(data)} bytes exceeds the cache budget.")
        digest = hashlib.sha256(data).hexdigest()
        over_budget = sum(self._held.values()) + len(data) > self.max_bytes
        if hold and digest not in self._held and over_budget:
            raise CacheBudgetError("The retrieved texts of this run exceed the cache budget.")
        temporary = self.directory / f"ke-cache-{uuid.uuid4().hex}.partial"
        try:
            with temporary.open("xb") as stream:
                stream.write(data)
            os.replace(temporary, self.directory / f"{digest}.txt")
        finally:
            temporary.unlink(missing_ok=True)
        if hold:
            self._held[digest] = len(data)
        self.prune(keep={digest})
        return digest

    def release(self) -> None:
        """End the run: held texts become ordinary, evictable entries again."""

        self._held.clear()

    def get(self, digest: str) -> str | None:
        """Return the cached text if present, unexpired and still matching its hash."""

        path = self.directory / f"{digest}.txt"
        if not _CACHE_FILE.match(path.name) or not path.is_file():
            return None
        expired = self._clock() - path.stat().st_mtime > self.max_age_seconds
        if expired and digest not in self._held:
            return None
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            return None
        return data.decode("utf-8")

    def entries(self) -> list[Path]:
        return sorted(p for p in self.directory.iterdir() if _CACHE_FILE.match(p.name))

    def prune(self, keep: set[str] | None = None) -> list[str]:
        """Delete expired files, then the oldest ones until the budget holds."""

        protected = {f"{digest}.txt" for digest in (keep or set()) | set(self._held)}
        removed: list[str] = []
        now = self._clock()
        for partial in self.directory.iterdir():  # only this cache's own interrupted puts
            if _PARTIAL_FILE.match(partial.name) and now - partial.stat().st_mtime > (
                self.max_age_seconds
            ):
                partial.unlink(missing_ok=True)
        live: list[tuple[float, Path, int]] = []
        for path in self.entries():
            stat = path.stat()
            if path.name not in protected and now - stat.st_mtime > self.max_age_seconds:
                path.unlink(missing_ok=True)
                removed.append(path.name)
            else:
                live.append((stat.st_mtime, path, stat.st_size))
        total = sum(size for _mtime, _path, size in live)
        for _mtime, path, size in sorted(live, key=lambda item: (item[0], item[1].name)):
            if total <= self.max_bytes:
                break
            if path.name in protected:
                continue
            path.unlink(missing_ok=True)
            removed.append(path.name)
            total -= size
        return removed

    def clear(self) -> None:
        for path in self.entries():
            path.unlink(missing_ok=True)


# --- Text extraction --------------------------------------------------------------------


class _TextExtractor(HTMLParser):
    _BLOCKS = frozenset(
        [
            "p",
            "div",
            "br",
            "li",
            "ul",
            "ol",
            "tr",
            "td",
            "th",
            "table",
            "section",
            "article",
            "header",
            "footer",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "title",
            "abstract",
            "sec",
            "body",
            "blockquote",
            "pre",
        ]
    )
    _SKIPPED = frozenset({"script", "style", "head", "noscript", "svg"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIPPED:
            self._skip_depth += 1
        elif tag in self._BLOCKS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIPPED:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in self._BLOCKS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self._parts.append(data)

    def text(self) -> str:
        return normalize_whitespace("".join(self._parts))


def extract_text(page: FetchedPage) -> str:
    """Reduce a fetched page to the text that is stored, hashed and quoted."""

    media_type = page.content_type.split(";", 1)[0].strip().lower()
    if media_type not in _TEXT_TYPES | _MARKUP_TYPES:
        raise RetrievalFailure(
            RetrievalStatus.UNAVAILABLE,
            f"Unsupported content type {media_type or 'unknown'!r}; only text, HTML and XML "
            "are extracted in this version.",
        )
    message = Message()
    message["content-type"] = page.content_type
    charset = message.get_content_charset() or "utf-8"
    try:
        decoded = page.body.decode(charset)
    except (UnicodeDecodeError, LookupError) as error:
        raise RetrievalFailure(RetrievalStatus.FAILED, "Response is not decodable text.") from error
    if media_type in _TEXT_TYPES:
        text = decoded  # exactly as retrieved: no newline translation or trimming
    else:
        extractor = _TextExtractor()
        extractor.feed(decoded)
        extractor.close()
        text = extractor.text()
    if not text.strip():
        raise RetrievalFailure(RetrievalStatus.UNAVAILABLE, "The page contained no text.")
    return text


# --- Retrieval of one source ------------------------------------------------------------


_PMCID = re.compile(r"PMC[0-9]+", re.IGNORECASE)
PMC_ARTICLE_URL = "https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"


def _is_pdf_url(url: str) -> bool:
    return urlsplit(url).path.lower().endswith(".pdf")


def observation_urls(observation: ProviderObservation) -> list[str]:
    """Pages to try for an observation, best first: full text, then the landing page.

    An open-access article that has a PMC identifier is tried as its PMC article page first
    whenever the provider's full-text link is missing or a PDF (this extractor reads text,
    HTML and XML only), so the article text is quotable instead of "unsupported content type".
    """

    full_text = (observation.full_text_url or "").strip()
    pmcid = (observation.pmcid or "").strip()
    urls: list[str] = []
    if _PMCID.fullmatch(pmcid) and (not full_text or _is_pdf_url(full_text)):
        urls.append(PMC_ARTICLE_URL.format(pmcid=pmcid.upper()))
    for url in (full_text, (observation.landing_url or "").strip()):
        if url and url not in urls:
            urls.append(url)
    return urls


def candidate_url(observation: ProviderObservation) -> str | None:
    """The first URL to retrieve for an observation, or None when it has none."""

    urls = observation_urls(observation)
    return urls[0] if urls else None


def retrieve_source(
    observation: ProviderObservation,
    url: str,
    *,
    fetcher: Fetcher,
    cache: BoundedTextCache,
    now: Callable[[], datetime],
) -> OnlineSource:
    """Retrieve one observation's text into the cache and record the outcome."""

    retrieved_at = now().astimezone(UTC).isoformat()

    def failed(status: RetrievalStatus, reason: str) -> OnlineSource:
        return OnlineSource.from_observation(
            observation,
            url=url,
            retrieved_at=retrieved_at,
            status=status,
            failure_reason=reason,
        )

    try:
        page = fetcher.fetch(url)
        if page.status != 200:
            raise RetrievalFailure(_status_for_http(page.status), f"HTTP {page.status}.")
        text = extract_text(page)
        cache.put(text, hold=True)
    except RetrievalFailure as failure:
        return failed(failure.status, failure.reason)
    except CacheBudgetError as error:
        return failed(RetrievalStatus.FAILED, str(error))
    return OnlineSource.from_observation(
        observation,
        url=url,
        retrieved_at=retrieved_at,
        status=RetrievalStatus.RETRIEVED,
        content=text,
    )


def _status_for_http(status: int) -> RetrievalStatus:
    if status in (404, 410):
        return RetrievalStatus.UNAVAILABLE
    if status in (401, 402, 403, 451):
        return RetrievalStatus.NOT_PERMITTED
    return RetrievalStatus.FAILED


# --- Excerpt selection ------------------------------------------------------------------

_PARAGRAPH = re.compile(r"\S.*?(?=(?:\r\n|\r|\n)[ \t]*(?:\r\n|\r|\n)|\Z)", re.DOTALL)
_SENTENCE_END = re.compile(r"[.!?](?=\s)")


def question_terms(question: str) -> frozenset[str]:
    words = re.findall(r"[a-z0-9][a-z0-9'-]{2,}", question.lower())
    return frozenset(word for word in words if word not in _STOPWORDS)


def _best_window(
    text: str, start: int, end: int, terms: frozenset[str], max_chars: int
) -> tuple[int, int]:
    """The sentence-aligned window of at most ``max_chars`` with the most question terms.

    Windows start at the paragraph head or at a sentence start and are cut back to the last
    complete sentence that fits; ties keep the earliest window.
    """

    starts = [start]
    for sentence in _SENTENCE_END.finditer(text, start, end):
        following = sentence.end()
        while following < end and text[following].isspace():
            following += 1
        if following < end:
            starts.append(following)
    best = (-1, start, min(end, start + max_chars))
    for window_start in starts:
        window_end = min(end, window_start + max_chars)
        if end - window_start > max_chars:
            ends = [m.end() for m in _SENTENCE_END.finditer(text, window_start, window_end)]
            window_end = ends[-1] if ends else window_end
        window = text[window_start:window_end].lower()
        found = sum(1 for term in terms if term in window)
        if found > best[0]:
            best = (found, window_start, window_end)
    return best[1], best[2]


MIN_PROSE_WORDS = 8
_PAGE_FURNITURE = re.compile(
    r"(?:(?:title|authors?|comments?|subjects?|journal reference|cite as)\s*:"
    r"|(?:submitted on|\[submitted|view (?:a )?pdf|skip to main)\b)",
    re.IGNORECASE,
)


def _is_prose(passage: str) -> bool:
    """Running text, not a title, byline, keyword list or page furniture.

    A title or "View a PDF of the paper titled ..." line repeats the question's words and
    so outranks the abstract that actually says something, yet quoting it supports nothing.
    """

    stripped = passage.strip()
    return (
        len(stripped.split()) >= MIN_PROSE_WORDS
        and _PAGE_FURNITURE.match(stripped) is None
        and _SENTENCE_END.search(stripped + " ") is not None
    )


def select_excerpts(
    source_id: str, text: str, terms: frozenset[str], *, limit: int, max_chars: int
) -> list[EvidenceExcerpt]:
    """The best-matching paragraphs of ``text`` as exact, offset-bearing excerpts.

    Running prose is preferred over titles, bylines and page furniture; those are quoted
    only when the source has no matching prose at all, so a short page still yields evidence.
    """

    scored: list[tuple[float, int, int, int]] = []
    prose: list[tuple[float, int, int, int]] = []
    for index, match in enumerate(_PARAGRAPH.finditer(text)):
        start, end = match.start(), match.end()
        if end - start > max_chars:  # a long paragraph: quote the window that matches best
            start, end = _best_window(text, start, end, terms, max_chars)
        found = {t for t in terms if t in text[start:end].lower()}
        if found:
            row = (-len(found) / len(terms), index, start, end)
            scored.append(row)
            if _is_prose(text[start:end]):
                prose.append(row)
    excerpts: list[EvidenceExcerpt] = []
    for _score, index, start, end in sorted(prose or scored)[:limit]:
        excerpts.append(
            EvidenceExcerpt.quote(
                source_id, text[start:end], char_start=start, locator=f"paragraph {index + 1}"
            )
        )
    return excerpts


# --- The workflow -----------------------------------------------------------------------


@dataclass(frozen=True)
class OnlineResearchResult:
    """The evidence bundle plus what discovery and selection did, so nothing is hidden."""

    bundle: OnlineEvidenceBundle
    discovery: FederatedSearchResult
    skipped: tuple[tuple[str, str], ...]


def research_online(
    question: str,
    *,
    broker: Searcher,
    fetcher: Fetcher,
    cache: BoundedTextCache,
    limits: RetrievalLimits,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> OnlineResearchResult:
    """Run one question through discovery, retrieval and excerpt selection.

    Returns a valid ``OnlineEvidenceBundle`` with sources and excerpts but no claims:
    drawing claims from excerpts is analysis, which belongs to the report layer.
    """

    cache.prune()
    try:
        return _research(question, broker, fetcher, cache, limits, now)
    finally:
        cache.release()


def _research(
    question: str,
    broker: Searcher,
    fetcher: Fetcher,
    cache: BoundedTextCache,
    limits: RetrievalLimits,
    now: Callable[[], datetime],
) -> OnlineResearchResult:
    discovery = broker.search(
        DiscoveryQuery(text=question, limit_per_provider=max(5, limits.max_sources * 2))
    )
    terms = question_terms(question)
    sources: list[OnlineSource] = []
    origin: dict[str, tuple[ProviderObservation, str]] = {}
    excerpts: list[EvidenceExcerpt] = []
    skipped: list[tuple[str, str]] = []
    seen: set[str] = set()
    for candidate in discovery.candidates:
        if len(sources) >= limits.max_sources:
            break
        attempts = _retrievable_attempts(candidate)
        if not attempts:
            skipped.append((candidate.canonical_id, "no retrievable URL"))
            continue
        # Try each distinct URL (full text before landing page) until one yields text,
        # so a PDF-only full-text link does not hide a readable landing page. The
        # last failure is recorded when none succeeds.
        for observation, url in attempts:
            source = retrieve_source(observation, url, fetcher=fetcher, cache=cache, now=now)
            if source.status is RetrievalStatus.RETRIEVED:
                break
        if source.source_id in seen:
            skipped.append((candidate.canonical_id, f"duplicate source {source.source_id}"))
            continue
        seen.add(source.source_id)
        sources.append(source)
        origin[source.source_id] = (observation, url)
        if source.status is RetrievalStatus.RETRIEVED and source.content_sha256:
            text = cache.get(source.content_sha256)
            if text is not None and terms:
                excerpts.extend(
                    select_excerpts(
                        source.source_id,
                        text,
                        terms,
                        limit=limits.max_excerpts_per_source,
                        max_chars=limits.excerpt_chars,
                    )
                )
    # A text another process evicted since retrieval cannot be verified: withhold it.
    for index, source in enumerate(sources):
        if source.status is RetrievalStatus.RETRIEVED and (
            not source.content_sha256 or cache.get(source.content_sha256) is None
        ):
            observation, url = origin[source.source_id]
            sources[index] = OnlineSource.from_observation(
                observation,
                url=url,
                retrieved_at=source.retrieved_at,
                status=RetrievalStatus.UNAVAILABLE,
                failure_reason="Retrieved text was evicted from the cache before verification.",
            )
            excerpts = [e for e in excerpts if e.source_id != source.source_id]
    provider_coverage = tuple(
        ProviderCoverage(
            provider=status.provider,
            outcome=status.outcome.value,
            attempted=status.attempted,
            result_count=status.result_count,
            latency_ms=status.latency_ms,
            reason=status.reason,
            retry_attempt_count=status.retry_attempt_count,
            rate_limited_observed=status.rate_limited_observed,
            cache_hit=status.cache_hit,
            reuse_hit=status.reuse_hit,
        )
        for status in discovery.provider_statuses
    )
    bundle = OnlineEvidenceBundle(
        question,
        tuple(sources),
        tuple(excerpts),
        provider_coverage=provider_coverage,
        completeness=discovery.completeness.value,
    )
    contents = {
        s.source_id: text
        for s in sources
        if s.content_sha256 and (text := cache.get(s.content_sha256)) is not None
    }
    problems = verify_against_retrieved_content(bundle, contents)
    if problems:
        raise OnlineEvidenceError("Internal verification failed: " + "; ".join(problems))
    cache.prune()
    return OnlineResearchResult(bundle, discovery, tuple(skipped))


_MAX_URL_ATTEMPTS_PER_CANDIDATE = 3


def _retrievable_attempts(
    candidate: FederatedCandidate,
) -> list[tuple[ProviderObservation, str]]:
    """Distinct retrieval attempts for a candidate, in preference order, bounded."""

    attempts: list[tuple[ProviderObservation, str]] = []
    seen: set[str] = set()
    for observation in candidate.observations:
        for url in observation_urls(observation):
            if url not in seen:
                seen.add(url)
                attempts.append((observation, url))
    return attempts[:_MAX_URL_ATTEMPTS_PER_CANDIDATE]


__all__ = [
    "BoundedTextCache",
    "CacheBudgetError",
    "FetchedPage",
    "Fetcher",
    "Searcher",
    "OnlineResearchResult",
    "RecordedSearcher",
    "RetrievalFailure",
    "RetrievalLimits",
    "SafeHttpsFetcher",
    "UnsafeUrlError",
    "candidate_url",
    "check_public_https_url",
    "extract_text",
    "question_terms",
    "research_online",
    "retrieve_source",
    "select_excerpts",
    "system_resolver",
]
