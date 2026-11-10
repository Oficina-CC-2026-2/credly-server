import io
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request

import pytest

from app.application.nfce import SefazUnavailableError
from app.infrastructure.nfce.safe_http_client import SafeHttpClient, build_http_opener

Route = Callable[[BaseHTTPRequestHandler], None]


@contextmanager
def http_server(routes: dict[str, Route]) -> Iterator[tuple[str, list[str]]]:
    """Run a local HTTP server and record every path it receives."""
    requested_paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requested_paths.append(self.path)
            route = routes.get(self.path.split("?")[0])
            if route is None:
                self.send_response(404)
                self.end_headers()
                return
            route(self)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", requested_paths
    finally:
        server.shutdown()
        server.server_close()


def respond(status: int, body: bytes = b"", headers: dict[str, str] | None = None) -> Route:
    def route(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(status)
        for name, value in (headers or {}).items():
            handler.send_header(name, value)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    return route


def client(**options: object) -> SafeHttpClient:
    return SafeHttpClient(("127.0.0.1",), opener=build_http_opener(proxies={}), **options)


def test_page_is_returned_after_redirect_inside_allowed_hosts() -> None:
    routes: dict[str, Route] = {
        "/ok": respond(200, b"<p>nota</p>", {"Content-Type": "text/html; charset=utf-8"}),
    }
    with http_server(routes) as (base_url, _):
        routes["/start"] = respond(302, headers={"Location": f"{base_url}/ok"})

        response = client().get(f"{base_url}/start?p=token")

    assert response.status == 200
    assert response.text == "<p>nota</p>"
    assert response.url == f"{base_url}/ok"


def test_redirect_outside_allowed_hosts_is_not_followed() -> None:
    routes: dict[str, Route] = {"/ok": respond(200, b"secret")}
    with http_server(routes) as (base_url, requested_paths):
        port = base_url.rsplit(":", 1)[1]
        routes["/start"] = respond(302, headers={"Location": f"http://localhost:{port}/ok"})

        with pytest.raises(SefazUnavailableError):
            client().get(f"{base_url}/start")

    assert requested_paths == ["/start"]


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://127.0.0.1/file",
        "http://127.0.0.1.example.com/page",
        "http://user@example.com/page",
    ],
)
def test_url_outside_allowed_hosts_is_blocked(url: str) -> None:
    with pytest.raises(SefazUnavailableError):
        client().get(url)


def test_server_error_means_portal_unavailable() -> None:
    with http_server({"/page": respond(503)}) as (base_url, _):
        with pytest.raises(SefazUnavailableError):
            client().get(f"{base_url}/page")


def test_client_error_is_returned_to_the_portal() -> None:
    with http_server({}) as (base_url, _):
        response = client().get(f"{base_url}/missing")

    assert response.status == 404


def test_answer_larger_than_limit_is_rejected() -> None:
    with http_server({"/big": respond(200, b"a" * 5000)}) as (base_url, _):
        with pytest.raises(SefazUnavailableError):
            client(max_bytes=1000).get(f"{base_url}/big")


def test_redirect_loop_stops_at_the_limit() -> None:
    routes: dict[str, Route] = {}
    with http_server(routes) as (base_url, requested_paths):
        routes["/loop"] = respond(302, headers={"Location": f"{base_url}/loop"})

        with pytest.raises(SefazUnavailableError):
            client(max_redirects=3).get(f"{base_url}/loop")

    assert len(requested_paths) == 4


def test_slow_portal_hits_the_total_timeout() -> None:
    def slow(handler: BaseHTTPRequestHandler) -> None:
        time.sleep(1.5)
        respond(200, b"late")(handler)

    with http_server({"/slow": slow}) as (base_url, _):
        started = time.monotonic()
        with pytest.raises(SefazUnavailableError):
            client(timeout=5.0, total_timeout=0.3).get(f"{base_url}/slow")

    assert time.monotonic() - started < 1.2


def test_latin_1_page_without_charset_is_decoded() -> None:
    body = "Cartão de Crédito".encode("latin-1")
    with http_server({"/page": respond(200, body)}) as (base_url, _):
        response = client().get(f"{base_url}/page")

    assert response.text == "Cartão de Crédito"


def test_declared_charset_is_used() -> None:
    body = "Emissão".encode("cp1252")
    headers = {"Content-Type": "text/html; charset=windows-1252"}
    with http_server({"/page": respond(200, body, headers)}) as (base_url, _):
        response = client().get(f"{base_url}/page")

    assert response.text == "Emissão"


FIXTURES = Path(__file__).parent / "fixtures" / "s5_11"
TEST_CERTIFICATE = FIXTURES / "localhost-cert.pem"
TEST_PRIVATE_KEY = FIXTURES / "localhost-key.pem"


def tls_client(**options: object) -> SafeHttpClient:
    """Client that trusts the self-signed certificate of the local test server."""
    context = ssl.create_default_context(cafile=str(TEST_CERTIFICATE))
    opener = build_http_opener(proxies={}, ssl_context=context)
    return SafeHttpClient(("127.0.0.1",), opener=opener, **options)


@contextmanager
def trickling_server(
    head: bytes, body: bytes, *, tls: bool = False, stall_handshake: bool = False
) -> Iterator[str]:
    """Raw server that sends the answer one byte every 0.1 s."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    stop = threading.Event()

    def serve() -> None:
        try:
            connection, _ = listener.accept()
        except OSError:
            return
        if stall_handshake:
            stop.wait(10)
            connection.close()
            return
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(TEST_CERTIFICATE, TEST_PRIVATE_KEY)
            try:
                connection = context.wrap_socket(connection, server_side=True)
            except OSError:
                return
        with connection:
            try:
                connection.recv(4096)
            except OSError:
                return
            for byte in head + body:
                if stop.is_set():
                    return
                try:
                    connection.sendall(bytes([byte]))
                except OSError:
                    return
                time.sleep(0.1)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    scheme = "https" if tls or stall_handshake else "http"
    try:
        yield f"{scheme}://127.0.0.1:{listener.getsockname()[1]}/page"
    finally:
        stop.set()
        listener.close()


@pytest.mark.parametrize(
    ("head", "body"),
    [
        (b"HTTP/1.1 200 OK\r\nX-Padding: " + b"a" * 200 + b"\r\n\r\n", b""),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 200\r\n\r\n", b"a" * 200),
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nc8\r\n", b"a" * 200),
        (b"HTTP/1.0 200 OK\r\n\r\n", b"a" * 200),
    ],
    ids=["slow-headers", "slow-body", "slow-chunks", "slow-body-until-close"],
)
def test_portal_sending_bytes_slowly_hits_the_total_timeout(head: bytes, body: bytes) -> None:
    with trickling_server(head, body) as url:
        started = time.monotonic()
        with pytest.raises(SefazUnavailableError):
            client(timeout=1.0, total_timeout=1.0).get(url)

    assert time.monotonic() - started < 3.0


def test_page_is_returned_over_https() -> None:
    page = b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\nConnection: close\r\n\r\n"
    with trickling_server(page, b"nota", tls=True) as url:
        response = tls_client().get(url)

    assert response.status == 200
    assert response.text == "nota"


@pytest.mark.parametrize(
    ("head", "body"),
    [
        (b"HTTP/1.1 200 OK\r\nX-Padding: " + b"a" * 200 + b"\r\n\r\n", b""),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 200\r\n\r\n", b"a" * 200),
    ],
    ids=["slow-headers", "slow-body"],
)
def test_https_portal_sending_bytes_slowly_hits_the_total_timeout(
    head: bytes, body: bytes
) -> None:
    with trickling_server(head, body, tls=True) as url:
        started = time.monotonic()
        with pytest.raises(SefazUnavailableError):
            tls_client(timeout=1.0, total_timeout=1.5).get(url)

    assert time.monotonic() - started < 3.5


def test_https_portal_that_stalls_the_handshake_hits_the_total_timeout() -> None:
    with trickling_server(b"", b"", stall_handshake=True) as url:
        started = time.monotonic()
        with pytest.raises(SefazUnavailableError):
            tls_client(timeout=5.0, total_timeout=1.0).get(url)

    assert time.monotonic() - started < 3.0


class ScriptedResponse:
    def __init__(self, status: int, headers: dict[str, str], body: bytes = b"") -> None:
        self.status = status
        self.headers = Message()
        for name, value in headers.items():
            self.headers[name] = value
        self._body = io.BytesIO(body)

    def getcode(self) -> int:
        return self.status

    def info(self) -> Message:
        return self.headers

    def read(self, size: int = -1) -> bytes:
        return self._body.read(size)

    def __enter__(self) -> "ScriptedResponse":
        return self

    def __exit__(self, *args: object) -> None:
        pass


class ScriptedOpener:
    """Transport double: answers each URL with a scripted response."""

    def __init__(self, answers: dict[str, ScriptedResponse]) -> None:
        self.answers = answers
        self.requested_urls: list[str] = []

    def open(self, request: Request, timeout: float) -> ScriptedResponse:
        self.requested_urls.append(request.full_url)
        return self.answers[request.full_url]


def test_redirect_from_https_to_http_is_not_followed() -> None:
    opener = ScriptedOpener(
        {
            "https://portal.example/page": ScriptedResponse(
                302, {"Location": "http://portal.example/page"}
            ),
            "http://portal.example/page": ScriptedResponse(200, {}, b"forged"),
        }
    )
    http_client = SafeHttpClient(("portal.example",), opener=opener)

    with pytest.raises(SefazUnavailableError):
        http_client.get("https://portal.example/page")

    assert opener.requested_urls == ["https://portal.example/page"]


def test_cookie_set_during_redirect_is_sent_to_the_next_page() -> None:
    def start(handler: BaseHTTPRequestHandler) -> None:
        respond(302, headers={"Location": "/page", "Set-Cookie": "session=abc; Path=/"})(
            handler
        )

    def page(handler: BaseHTTPRequestHandler) -> None:
        if "session=abc" in (handler.headers.get("Cookie") or ""):
            respond(200, b"nota")(handler)
        else:
            respond(403, b"sem sessao")(handler)

    with http_server({"/start": start, "/page": page}) as (base_url, _):
        response = client().get(f"{base_url}/start")

    assert response.status == 200
    assert response.text == "nota"


def test_cookies_do_not_leak_between_requests() -> None:
    def start(handler: BaseHTTPRequestHandler) -> None:
        respond(200, b"ok", {"Set-Cookie": "session=abc; Path=/"})(handler)

    def page(handler: BaseHTTPRequestHandler) -> None:
        respond(200, (handler.headers.get("Cookie") or "no cookie").encode())(handler)

    http_client = client()
    with http_server({"/start": start, "/page": page}) as (base_url, _):
        http_client.get(f"{base_url}/start")
        response = http_client.get(f"{base_url}/page")

    assert response.text == "no cookie"


def test_unreachable_portal_means_unavailable() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]

    with pytest.raises(SefazUnavailableError):
        client().get(f"http://127.0.0.1:{closed_port}/page")
