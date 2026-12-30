"""Tests for the bank login listener, over real local HTTPS connections."""

import socket
import ssl
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from persfin.core.callback import CallbackListener, callback_listener


@pytest.fixture(scope="module")
def cert_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("certs")
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    (directory / "localhost.pem").write_bytes(
        certificate.public_bytes(serialization.Encoding.PEM)
    )
    (directory / "localhost-key.pem").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return directory


@pytest.fixture()
def listener(cert_dir: Path) -> Iterator[CallbackListener]:
    # Port 0 lets the system choose a free port.
    with callback_listener(cert_dir, port=0) as active:
        yield active


@pytest.fixture()
def browser(cert_dir: Path, listener: CallbackListener) -> Iterator[httpx.Client]:
    tls = ssl.create_default_context(cafile=str(cert_dir / "localhost.pem"))
    with httpx.Client(
        base_url=f"https://localhost:{listener.server_port}", verify=tls, timeout=5
    ) as client:
        yield client


def test_returns_code_without_showing_it(
    listener: CallbackListener,
    browser: httpx.Client,
    capfd: pytest.CaptureFixture[str],
) -> None:
    listener.expect("state")

    response = browser.get("/callback?code=secret-code&state=state")

    assert response.status_code == 200
    assert "return to the terminal" in response.text
    assert "secret-code" not in response.text
    assert listener.wait_for_code(timeout=5) == "secret-code"
    assert capfd.readouterr() == ("", "")


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("/callback?code=x&state=wrong", 400),
        ("/callback?code=x", 400),
        ("/callback?state=state", 400),
        ("/callback?code=x&code=y&state=state", 400),
        ("/callback", 400),
        ("/accounts?code=x&state=state", 404),
        ("/favicon.ico", 404),
    ],
)
def test_ignores_unexpected_requests_and_keeps_waiting(
    listener: CallbackListener, browser: httpx.Client, path: str, status: int
) -> None:
    listener.expect("state")

    assert browser.get(path).status_code == status

    browser.get("/callback?code=right&state=state")
    assert listener.wait_for_code(timeout=5) == "right"


def test_other_methods_are_rejected(
    listener: CallbackListener, browser: httpx.Client
) -> None:
    listener.expect("state")
    assert browser.post("/callback?code=x&state=state").status_code == 501


def test_repeated_callback_does_not_answer_the_next_login(
    listener: CallbackListener, browser: httpx.Client
) -> None:
    listener.expect("first")
    assert browser.get("/callback?code=one&state=first").status_code == 200
    assert browser.get("/callback?code=again&state=first").status_code == 400
    assert listener.wait_for_code(timeout=5) == "one"

    listener.expect("second")
    assert browser.get("/callback?code=again&state=first").status_code == 400
    assert browser.get("/callback?code=two&state=second").status_code == 200
    assert listener.wait_for_code(timeout=5) == "two"


def test_cancelled_login_stops_at_once(
    listener: CallbackListener, browser: httpx.Client
) -> None:
    listener.expect("state")
    browser.get(
        "/callback?error=access_denied&error_description=Cancelled%1B+by+user&state=state"
    )
    with pytest.raises(SystemExit, match="not completed: Cancelled by user"):
        listener.wait_for_code(timeout=5)


def test_times_out(listener: CallbackListener) -> None:
    listener.expect("state")
    with pytest.raises(SystemExit, match="Timed out"):
        listener.wait_for_code(timeout=0.05)


def test_idle_connection_does_not_block_the_login(
    listener: CallbackListener, browser: httpx.Client
) -> None:
    listener.expect("state")
    with socket.create_connection(("127.0.0.1", listener.server_port)):
        browser.get("/callback?code=code&state=state")
        assert listener.wait_for_code(timeout=5) == "code"


def test_missing_certificate(tmp_path: Path) -> None:
    with (
        pytest.raises(SystemExit, match="Missing HTTPS certificate"),
        callback_listener(tmp_path, port=0),
    ):
        pass


def test_invalid_certificate(tmp_path: Path) -> None:
    for name in ("localhost.pem", "localhost-key.pem"):
        (tmp_path / name).write_text("not a certificate")
    with (
        pytest.raises(SystemExit, match="Could not load"),
        callback_listener(tmp_path, port=0),
    ):
        pass


def test_port_in_use(cert_dir: Path, listener: CallbackListener) -> None:
    with (
        pytest.raises(SystemExit, match="Could not listen"),
        callback_listener(cert_dir, port=listener.server_port),
    ):
        pass


def test_listener_is_closed_after_an_error(cert_dir: Path) -> None:
    with (
        pytest.raises(RuntimeError, match="boom"),
        callback_listener(cert_dir, port=0) as listener,
    ):
        port = listener.server_port
        raise RuntimeError("boom")
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", port), timeout=5)
