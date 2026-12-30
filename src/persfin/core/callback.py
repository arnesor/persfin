"""Temporary HTTPS listener that receives the redirect after a bank login."""

import ssl
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

CERT_DIR = Path.home() / ".persfin" / "certs"
# Must match the default ``redirect_url`` in the settings.
_PORT = 8000
_REQUEST_TIMEOUT_SECONDS = 10


class CallbackListener(ThreadingHTTPServer):
    """Receives one authorisation code for each bank login that is waited for."""

    daemon_threads = True
    # Do not wait for idle browser connections when closing.
    block_on_close = False
    # Fail when another program already uses the port. On Windows, reusing the
    # address would let both programs listen on it.
    allow_reuse_address = sys.platform != "win32"
    allow_reuse_port = False

    def __init__(self, port: int, tls: ssl.SSLContext) -> None:
        """Bind to localhost only."""
        super().__init__(("127.0.0.1", port), _CallbackHandler)
        self._tls = tls
        self._condition = threading.Condition()
        self._state: str | None = None
        self._result: dict[str, str] | None = None

    def get_request(self) -> tuple[Any, Any]:
        """Accept a connection, leaving the TLS handshake to the request thread."""
        connection, address = super().get_request()
        connection.settimeout(_REQUEST_TIMEOUT_SECONDS)
        try:
            return (
                self._tls.wrap_socket(
                    connection, server_side=True, do_handshake_on_connect=False
                ),
                address,
            )
        except OSError:
            connection.close()
            raise

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Ignore broken connections; browsers open and drop them freely."""

    def expect(self, state: str) -> None:
        """Accept the callback for *state* from now on."""
        with self._condition:
            self._state = state
            self._result = None

    def accept(self, params: dict[str, str]) -> bool:
        """Return whether the callback answers the current login, only once."""
        with self._condition:
            if self._state is None or params.get("state") != self._state:
                return False
            if not params.get("code") and not params.get("error"):
                return False
            self._state = None
            return True

    def deliver(self, params: dict[str, str]) -> None:
        """Hand an accepted callback to the waiting CLI."""
        with self._condition:
            self._result = params
            self._condition.notify_all()

    def wait_for_code(self, timeout: float = 600) -> str:
        """Block until the bank redirects back, and return the authorisation code.

        Raises:
            SystemExit: If the login was cancelled, failed or timed out.
        """
        deadline = time.monotonic() + timeout
        with self._condition:
            while self._result is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._state = None
                    raise SystemExit(
                        "Timed out waiting for bank callback. Please try again."
                    )
                # Short waits, because Ctrl+C cannot interrupt one on Windows.
                self._condition.wait(min(remaining, 0.5))
            result, self._result = self._result, None
        if "error" in result:
            reason = result.get("error_description") or result["error"]
            # Printed in a terminal, so drop any control characters.
            reason = "".join(char for char in reason if char.isprintable())
            raise SystemExit(f"The bank login was not completed: {reason}")
        return result["code"]


class _CallbackHandler(BaseHTTPRequestHandler):
    """Answers ``GET /callback`` and nothing else."""

    server: CallbackListener

    def do_GET(self) -> None:
        """Pass a valid callback on to the waiting CLI."""
        url = urlsplit(self.path)
        if url.path != "/callback":
            self._reply(HTTPStatus.NOT_FOUND, "Not found.")
            return
        query = parse_qs(url.query)
        repeated = any(len(values) > 1 for values in query.values())
        params = {name: values[0] for name, values in query.items()}
        if repeated or not self.server.accept(params):
            self._reply(HTTPStatus.BAD_REQUEST, "This login is not expected.")
            return
        try:
            self._reply(
                HTTPStatus.OK,
                "Response received. Close this page and return to the terminal.",
            )
        finally:
            # Last, because the CLI may exit as soon as it has the result.
            self.server.deliver(params)

    def _reply(self, status: HTTPStatus, text: str) -> None:
        body = f"<!DOCTYPE html><title>persfin</title><p>{text}</p>".encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Log nothing, because the request line contains the code."""


@contextmanager
def callback_listener(
    cert_dir: Path = CERT_DIR, port: int = _PORT
) -> Iterator[CallbackListener]:
    """Listen for bank redirects while the context is open.

    Raises:
        SystemExit: If the certificate is missing or unusable, or the port is taken.
    """
    certfile = cert_dir / "localhost.pem"
    keyfile = cert_dir / "localhost-key.pem"
    if not (certfile.exists() and keyfile.exists()):
        raise SystemExit(
            f"Missing HTTPS certificate files in {cert_dir}. See the README for setup."
        )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        tls.load_cert_chain(certfile, keyfile)
    except OSError as exc:
        raise SystemExit(
            f"Could not load the HTTPS certificate in {cert_dir}: {exc}"
        ) from exc
    try:
        listener = CallbackListener(port, tls)
    except OSError as exc:
        raise SystemExit(
            f"Could not listen for the bank login on port {port}: {exc}"
        ) from exc
    thread = threading.Thread(target=listener.serve_forever, daemon=True)
    thread.start()
    try:
        yield listener
    finally:
        listener.shutdown()
        listener.server_close()
        thread.join()
