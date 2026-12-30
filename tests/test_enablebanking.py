"""Tests for the Enable Banking client."""

import json

import httpx
import pytest
from pytest_mock import MockerFixture

from persfin.services.enablebanking import start_auth


def test_start_auth_returns_the_state_it_sent(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    sent: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"url": "https://bank.test/login"})

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr("persfin.services.enablebanking.httpx.Client", lambda: client)
    mocker.patch("persfin.services.enablebanking._auth_headers", return_value={})

    result = start_auth(aspsp_name="TestBank", aspsp_country="NO")

    assert result.url == "https://bank.test/login"
    assert result.state
    assert sent[0]["state"] == result.state
    assert sent[0]["redirect_url"] == "https://localhost:8000/callback"
