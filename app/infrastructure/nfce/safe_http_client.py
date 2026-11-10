import http.client
import logging
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from email.message import Message
from http.cookiejar import CookieJar
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import (
    HTTPDefaultErrorHandler,
    HTTPErrorProcessor,
    HTTPHandler,
    HTTPSHandler,
    OpenerDirector,
    ProxyHandler,
    Request,
)

from app.application.nfce.ports import SefazUnavailableError

logger = logging.getLogger(__name__)

ALLOWED_SCHEMES = ("http", "https")
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
READ_CHUNK_SIZE = 16 * 1024

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) credly-server/0.1 NFC-e",
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "pt-BR,pt;q=0.9",
}


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    text: str
    url: str


class _Watchdog:
    """Shuts down the sockets of a request once its total time is over.

    A socket timeout only bounds each read, so a server that sends one byte at
    a time could hold a request forever. Shutting the socket down wakes any
    blocked read, whatever stage the request is in.
    """

    def __init__(self, seconds: float) -> None:
        self.expired = False
        self._lock = threading.Lock()
        self._sockets: list[socket.socket] = []
        self._timer = threading.Timer(seconds, self._expire)
        self._timer.daemon = True

    def __enter__(self) -> "_Watchdog":
        _current.watchdog = self
        self._timer.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._timer.cancel()
        _current.watchdog = None
        with self._lock:
            for sock in self._sockets:
                sock.close()
            self._sockets.clear()

    def watch(self, sock: socket.socket) -> None:
        """Watch a duplicate of the socket.

        TLS detaches the original socket when it wraps it, so shutting the
        original down would do nothing. The duplicate shares the connection
        and stays usable, for plain and TLS connections alike.
        """
        try:
            watched = sock.dup()
        except OSError:
            return
        with self._lock:
            if self.expired:
                _shut_down(watched)
                watched.close()
            else:
                self._sockets.append(watched)

    def _expire(self) -> None:
        with self._lock:
            self.expired = True
            for sock in self._sockets:
                _shut_down(sock)


_current = threading.local()


def _shut_down(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class _WatchedConnection:
    """Registers the raw socket of each connection with the current watchdog."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        create_connection = self._create_connection

        def create_watched_connection(*args: object, **kwargs: object) -> socket.socket:
            sock = create_connection(*args, **kwargs)
            watchdog = getattr(_current, "watchdog", None)
            if watchdog is not None:
                watchdog.watch(sock)
            return sock

        self._create_connection = create_watched_connection


class _HTTPConnection(_WatchedConnection, http.client.HTTPConnection):
    pass


class _HTTPSConnection(_WatchedConnection, http.client.HTTPSConnection):
    pass


class _HTTPHandler(HTTPHandler):
    def http_open(self, req: Request) -> http.client.HTTPResponse:
        return self.do_open(_HTTPConnection, req)


class _HTTPSHandler(HTTPSHandler):
    def __init__(self, context: ssl.SSLContext) -> None:
        super().__init__(context=context)
        self._ssl_context = context

    def https_open(self, req: Request) -> http.client.HTTPResponse:
        return self.do_open(_HTTPSConnection, req, context=self._ssl_context)


def build_http_opener(
    proxies: dict[str, str] | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> OpenerDirector:
    """Opener limited to HTTP and HTTPS that never follows redirects by itself.

    Without a redirect handler a 3xx answer surfaces as HTTPError, so
    SafeHttpClient can check the destination before following it. `proxies`
    defaults to the proxies configured in the environment and `ssl_context`
    to the system trusted certificates.
    """
    opener = OpenerDirector()
    for handler in (
        ProxyHandler(proxies),
        _HTTPHandler(),
        _HTTPSHandler(ssl_context or ssl.create_default_context()),
        HTTPDefaultErrorHandler(),
        HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener


class SafeHttpClient:
    """HTTP client for state tax authority portals.

    The request target derives from a QR code sent by a user, so every request
    and redirect must stay inside `allowed_hosts`, never leave HTTPS once on
    it, and answers are bounded in total time and size. Cookies live only
    within one call, across its redirects.
    """

    def __init__(
        self,
        allowed_hosts: tuple[str, ...],
        *,
        timeout: float = 8.0,
        total_timeout: float = 15.0,
        max_redirects: int = 5,
        max_bytes: int = 1024 * 1024,
        opener: OpenerDirector | None = None,
    ) -> None:
        self._allowed_hosts = tuple(host.lower().strip(".") for host in allowed_hosts)
        self._timeout = timeout
        self._total_timeout = total_timeout
        self._max_redirects = max_redirects
        self._max_bytes = max_bytes
        self._opener = opener or build_http_opener()

    def get(self, url: str) -> HttpResponse:
        deadline = time.monotonic() + self._total_timeout
        with _Watchdog(self._total_timeout) as watchdog:
            try:
                return self._follow(url, deadline, CookieJar())
            except SefazUnavailableError:
                if watchdog.expired:
                    raise SefazUnavailableError("portal took too long to answer") from None
                raise
            finally:
                if watchdog.expired:
                    logger.info("Portal request stopped at the total timeout")

    def _follow(self, url: str, deadline: float, cookies: CookieJar) -> HttpResponse:
        current_url = url
        previous_url: str | None = None

        for _ in range(self._max_redirects + 1):
            if not self._is_allowed(current_url, previous_url):
                raise SefazUnavailableError(
                    f"request blocked for {_without_query(current_url)}"
                )

            request = Request(current_url, headers=DEFAULT_HEADERS, method="GET")
            cookies.add_cookie_header(request)
            response = self._open(request, deadline)
            with response:
                self._check_deadline(deadline)
                cookies.extract_cookies(response, request)
                status = response.getcode()
                if status in REDIRECT_STATUSES:
                    location = response.headers.get("Location")
                    if not location:
                        raise SefazUnavailableError("redirect without location")
                    previous_url, current_url = current_url, urljoin(current_url, location)
                    logger.info("Following redirect to %s", _without_query(current_url))
                    continue

                if status >= 500:
                    raise SefazUnavailableError(f"portal answered HTTP {status}")

                body = self._read(response, deadline)
                self._check_deadline(deadline)
                return HttpResponse(
                    status=status,
                    text=_decode(body, response.headers),
                    url=current_url,
                )

        raise SefazUnavailableError("too many redirects")

    def _is_allowed(self, url: str, previous_url: str | None) -> bool:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        if scheme not in ALLOWED_SCHEMES:
            return False
        if previous_url is not None and scheme == "http":
            if urlsplit(previous_url).scheme.lower() == "https":
                return False
        host = (parts.hostname or "").lower().rstrip(".")
        return any(
            host == allowed or host.endswith(f".{allowed}")
            for allowed in self._allowed_hosts
        )

    def _open(self, request: Request, deadline: float):
        try:
            return self._opener.open(request, timeout=self._remaining(deadline))
        except HTTPError as error:
            return error
        except (URLError, OSError, http.client.HTTPException, ValueError):
            raise SefazUnavailableError(
                f"connection failed for {_without_query(request.full_url)}"
            ) from None

    def _read(self, response, deadline: float) -> bytes:
        chunks: list[bytes] = []
        size = 0
        try:
            while chunk := response.read(READ_CHUNK_SIZE):
                size += len(chunk)
                if size > self._max_bytes:
                    raise SefazUnavailableError("portal answer is too large")
                chunks.append(chunk)
                self._check_deadline(deadline)
        except (OSError, http.client.HTTPException):
            raise SefazUnavailableError("connection failed while reading") from None
        return b"".join(chunks)

    def _remaining(self, deadline: float) -> float:
        self._check_deadline(deadline)
        return min(self._timeout, deadline - time.monotonic())

    @staticmethod
    def _check_deadline(deadline: float) -> None:
        watchdog = getattr(_current, "watchdog", None)
        if time.monotonic() >= deadline or (watchdog is not None and watchdog.expired):
            raise SefazUnavailableError("portal took too long to answer")


def _without_query(url: str) -> str:
    """URL safe for logs: the query carries the invoice token."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.hostname}{parts.path}"


def _decode(body: bytes, headers: Message) -> str:
    charset = headers.get_content_charset()
    for encoding in (charset, "utf-8"):
        if not encoding:
            continue
        try:
            return body.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("latin-1")
