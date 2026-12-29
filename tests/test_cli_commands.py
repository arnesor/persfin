import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from persfin.cli import _cache_key, _save_session_cache, cli_app
from persfin.core.cli_config import (
    CliConfig,
    PocketSmithMapping,
    SelectedAccount,
    SelectedBank,
    save_cli_config,
)
from persfin.core.config import Settings
from persfin.schemas.schemas import (
    AccountIdentification,
    AccountRef,
    Amount,
    BankSession,
    Transaction,
)

runner = CliRunner()


def _configure_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[Path, Path]:
    config_path = tmp_path / "config.json"
    cache_path = tmp_path / "sessions.json"
    monkeypatch.setattr("persfin.cli._CONFIG_FILE", config_path)
    monkeypatch.setattr("persfin.cli._CACHE_FILE", cache_path)
    monkeypatch.setattr("persfin.cli._CACHE_DIR", tmp_path)
    return config_path, cache_path


def _config() -> CliConfig:
    config = CliConfig()
    config.enable_banking.banks = [
        SelectedBank(
            aspsp_name="TestBank",
            aspsp_country="NO",
            accounts=[
                SelectedAccount(
                    key="iban:NO11111111111",
                    iban="NO11111111111",
                    uid="uid",
                    name="Daily",
                    currency="NOK",
                )
            ],
        )
    ]
    config.pocketsmith.mappings["NO11111111111"] = PocketSmithMapping(
        status="mapped",
        transaction_account_id=42,
        transaction_account_name="Pocket Daily",
    )
    return config


def _save_session() -> None:
    session = BankSession(
        aspsp_name="TestBank",
        aspsp_country="NO",
        session_id="secret-session-id",
        accounts=[],
        valid_until=datetime.now(UTC) + timedelta(days=1),
    )
    _save_session_cache({_cache_key("TestBank", "NO"): session})


def test_list_all_hides_session_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_path, _ = _configure_paths(monkeypatch, tmp_path)
    save_cli_config(_config(), config_path)
    _save_session()

    result = runner.invoke(cli_app, ["config", "list"])

    assert result.exit_code == 0
    assert "TestBank (NO)" in result.stdout
    assert "NO11111111111 -> Pocket Daily (id: 42)" in result.stdout
    assert "secret-session-id" not in result.stdout


def test_clear_sessions_preserves_configuration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_path, cache_path = _configure_paths(monkeypatch, tmp_path)
    save_cli_config(_config(), config_path)
    _save_session()

    result = runner.invoke(cli_app, ["config", "clear", "sessions"])

    assert result.exit_code == 0
    assert config_path.exists()
    assert not cache_path.exists()


def test_clear_enablebanking_preserves_sessions_and_mappings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_path, cache_path = _configure_paths(monkeypatch, tmp_path)
    save_cli_config(_config(), config_path)
    _save_session()

    result = runner.invoke(cli_app, ["config", "clear", "enablebanking"])

    assert result.exit_code == 0
    assert cache_path.exists()
    listed = runner.invoke(cli_app, ["config", "list", "pocketsmith"])
    assert "NO11111111111 -> Pocket Daily (id: 42)" in listed.stdout


def test_clear_all_removes_configuration_and_sessions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_path, cache_path = _configure_paths(monkeypatch, tmp_path)
    save_cli_config(_config(), config_path)
    _save_session()

    result = runner.invoke(cli_app, ["config", "clear", "all"])

    assert result.exit_code == 0
    assert not config_path.exists()
    assert not cache_path.exists()


def test_clear_missing_sessions_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _configure_paths(monkeypatch, tmp_path)

    result = runner.invoke(cli_app, ["config", "clear", "sessions"])

    assert result.exit_code == 0
    assert "No Enable Banking authentication sessions" in result.stdout


def test_list_malformed_sessions_does_not_expose_contents(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, cache_path = _configure_paths(monkeypatch, tmp_path)
    cache_path.write_text(
        '{"bank": {"session_id": "recognizable-secret"}}', encoding="utf-8"
    )

    result = runner.invoke(cli_app, ["config", "list", "sessions"])

    assert result.exit_code == 0
    assert "recognizable-secret" not in result.stdout
    assert "Could not read session cache" in result.stdout


@pytest.mark.parametrize("apply", [False, True])
def test_migrate_memos_changes_pocketsmith_only_with_apply(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, apply: bool
) -> None:
    config_path, _ = _configure_paths(monkeypatch, tmp_path)
    save_cli_config(_config(), config_path)
    account = AccountRef(
        uid="uid", account_id=AccountIdentification(iban="NO11111111111")
    )
    session = BankSession(
        aspsp_name="TestBank",
        aspsp_country="NO",
        session_id="secret-session-id",
        accounts=[account],
        valid_until=datetime.now(UTC) + timedelta(days=1),
    )
    _save_session_cache({_cache_key("TestBank", "NO"): session})
    transaction = Transaction(
        transaction_id="t1",
        entry_reference="r1",
        booking_date="2026-10-02",
        transaction_amount=Amount(amount="1.00", currency="NOK"),
        status="BOOK",
    )
    monkeypatch.setattr(
        "persfin.cli._fetch_all_transactions", lambda *args: [transaction]
    )
    writes: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[{"id": 7, "memo": "persfin:t1"}])
        writes.append(request)
        return httpx.Response(200, json={"id": 7})

    monkeypatch.setattr(
        "persfin.cli._pocketsmith_http_client",
        lambda: httpx.Client(
            base_url="https://pocketsmith.test", transport=httpx.MockTransport(handler)
        ),
    )

    result = runner.invoke(
        cli_app,
        ["migrate-memos", "-fd", "2026-10-01", *(["--apply"] if apply else [])],
    )

    assert result.exit_code == 0, result.output
    assert "1 to update" in result.output
    assert len(writes) == int(apply)
    assert len(list(tmp_path.glob("memo_backup_42_*.csv"))) == int(apply)


def test_migrate_memos_stops_without_valid_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_path, _ = _configure_paths(monkeypatch, tmp_path)
    save_cli_config(_config(), config_path)

    result = runner.invoke(cli_app, ["migrate-memos", "-fd", "2026-10-01"])

    assert result.exit_code == 1
    assert "nothing was changed" in result.output


def test_migrate_memos_reports_rate_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _configure_paths(monkeypatch, tmp_path)

    def limited(*args: object) -> None:
        request = httpx.Request("GET", "https://bank.test/accounts/secret-uid")
        raise httpx.HTTPStatusError(
            "limited", request=request, response=httpx.Response(429, request=request)
        )

    monkeypatch.setattr("persfin.cli._migrate_memos", limited)

    result = runner.invoke(cli_app, ["migrate-memos", "-fd", "2026-10-01"])

    assert result.exit_code == 1
    assert "6 hours" in result.output
    assert "secret-uid" not in result.output


@pytest.mark.parametrize("returncode", [0, 255])
def test_login_push_only_copies_session_over_ssh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, returncode: int
) -> None:
    _, cache_path = _configure_paths(monkeypatch, tmp_path)
    _save_session()
    monkeypatch.setattr(
        "persfin.core.config.get_settings",
        lambda: Settings(
            app_id="test", pem_file=Path("dummy.pem"), sync_host="persfin@pi"
        ),
    )
    calls: list[tuple[list[str], bytes]] = []

    def run(command: list[str], **kwargs: bytes) -> subprocess.CompletedProcess[bytes]:
        calls.append((command, kwargs["input"]))
        return subprocess.CompletedProcess(command, returncode)

    monkeypatch.setattr("persfin.cli.subprocess.run", run)

    result = runner.invoke(cli_app, ["login", "--push-only"])

    assert calls[0][0][:3] == ["ssh", "--", "persfin@pi"]
    assert calls[0][1] == cache_path.read_bytes()
    assert result.exit_code == (0 if returncode == 0 else 1)
    assert ("Copying failed" in result.output) == (returncode != 0)


@pytest.mark.parametrize(("options", "expected"), [([], 0), (["--apply"], 2)])
def test_update_merchants_changes_only_merchant_and_note(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, options: list[str], expected: int
) -> None:
    config_path, _ = _configure_paths(monkeypatch, tmp_path)
    save_cli_config(_config(), config_path)
    account = AccountRef(
        uid="uid", account_id=AccountIdentification(iban="NO11111111111")
    )
    session = BankSession(
        aspsp_name="TestBank",
        aspsp_country="NO",
        session_id="secret-session-id",
        accounts=[account],
        valid_until=datetime.now(UTC) + timedelta(days=1),
    )
    _save_session_cache({_cache_key("TestBank", "NO"): session})
    transactions = [
        Transaction(
            entry_reference=f"r{number}",
            transaction_amount=Amount(amount="1.00", currency="NOK"),
            status="BOOK",
            remittance_information=["22.12 SHOP TOWN"],
        )
        for number in range(3)
    ]
    monkeypatch.setattr(
        "persfin.cli._fetch_all_transactions", lambda *args: transactions
    )
    writes: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            old = "22.12 SHOP TOWN"
            return httpx.Response(
                200,
                json=[
                    {
                        "id": number,
                        "memo": f"persfin:r{number}",
                        "payee": old,
                        "original_payee": old,
                    }
                    for number in range(3)
                ],
            )
        writes.append(json.loads(request.content))
        return httpx.Response(200, json={"id": 1})

    monkeypatch.setattr(
        "persfin.cli._pocketsmith_http_client",
        lambda: httpx.Client(
            base_url="https://pocketsmith.test", transport=httpx.MockTransport(handler)
        ),
    )

    result = runner.invoke(
        cli_app, ["update-merchants", "-fd", "2026-10-01", "--limit", "2", *options]
    )

    assert result.exit_code == 0, result.output
    assert writes == [{"payee": "SHOP TOWN", "note": "22.12"}] * expected
    # A partial update keeps the bank data for the rest.
    assert len(list(tmp_path.glob("bank_snapshot_42_*.json"))) == 1
