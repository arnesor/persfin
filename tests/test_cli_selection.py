from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from pytest_mock import MockerFixture

from persfin.cli import (
    _configured_sessions,
    _load_session_cache,
    _prompt_account_multi_selection,
    _resolve_pocketsmith_mappings,
    _save_session_cache,
    run_cli,
)
from persfin.core.cli_config import (
    CliConfig,
    PocketSmithMapping,
    SelectedAccount,
    SelectedBank,
    load_cli_config,
    save_cli_config,
)
from persfin.schemas.schemas import (
    AccountIdentification,
    AccountRef,
    Aspsp,
    AspspsResponse,
    AuthStartResult,
    BankSession,
    SessionResponse,
)
from persfin.services.pocketsmith import PocketSmithTransactionAccount


def _account(uid: str, iban: str, name: str) -> AccountRef:
    return AccountRef(
        uid=uid,
        account_id=AccountIdentification(iban=iban),
        name=name,
        currency="NOK",
    )


def test_prompts_for_multiple_accounts(monkeypatch: pytest.MonkeyPatch) -> None:
    accounts = [
        _account("one", "NO11111111111", "Daily"),
        _account("two", "NO22222222222", "Savings"),
    ]
    monkeypatch.setattr("builtins.input", lambda _: "2, 1, 2")

    selected = _prompt_account_multi_selection("TestBank", accounts)

    assert [account.uid for account in selected] == ["two", "one"]


def test_configured_sessions_filter_accounts_and_warn_for_missing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    available = _account("one", "NO11111111111", "Daily")
    bank = SelectedBank(
        aspsp_name="TestBank",
        aspsp_country="NO",
        accounts=[
            SelectedAccount.from_account(available),
            SelectedAccount(
                key="iban:NO99999999999",
                iban="NO99999999999",
                uid="missing",
            ),
        ],
    )
    session = BankSession(
        aspsp_name="TestBank",
        aspsp_country="NO",
        session_id="session",
        accounts=[available, _account("two", "NO22222222222", "Savings")],
        valid_until=datetime.now(UTC) + timedelta(days=1),
    )

    sessions = _configured_sessions([bank], {"TestBank|NO": session})

    assert [account.uid for account in sessions[0].accounts] == ["one"]
    assert "NO99999999999" in capsys.readouterr().out


def test_configured_account_falls_back_to_identification_hash() -> None:
    configured = SelectedAccount(
        key="iban:NO11111111111",
        iban="NO11111111111",
        identification_hash="stable-hash",
        uid="old-uid",
    )
    refreshed = AccountRef(
        uid="new-uid", identification_hash="stable-hash", name="Daily"
    )
    bank = SelectedBank(
        aspsp_name="TestBank",
        aspsp_country="NO",
        accounts=[configured],
    )
    session = BankSession(
        aspsp_name="TestBank",
        aspsp_country="NO",
        session_id="session",
        accounts=[refreshed],
        valid_until=datetime.now(UTC) + timedelta(days=1),
    )

    result = _configured_sessions([bank], {"TestBank|NO": session})

    assert result[0].accounts == [refreshed]


def test_resolves_and_persists_mapped_and_skipped_accounts_once(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture, tmp_path: Path
) -> None:
    config_path = tmp_path / "config.json"
    monkeypatch.setattr("persfin.cli._CONFIG_FILE", config_path)
    answers = iter(["1", "0"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    client = mocker.Mock()
    client.list_transaction_accounts.return_value = [
        PocketSmithTransactionAccount(
            id=42, name="Pocket Daily", number=None, currency_code="NOK"
        )
    ]
    sessions = [
        SessionResponse(
            session_id="session",
            accounts=[
                _account("one", "NO11111111111", "Daily"),
                _account("two", "NO22222222222", "Savings"),
            ],
        )
    ]
    config = CliConfig()

    mappings = _resolve_pocketsmith_mappings(config, sessions, client)

    assert mappings == {"NO11111111111": 42}
    assert config.pocketsmith.mappings["NO22222222222"].status == "skipped"
    assert load_cli_config(config_path) == config
    client.list_transaction_accounts.assert_called_once_with()

    client.reset_mock()
    assert _resolve_pocketsmith_mappings(config, sessions, client) == mappings
    client.list_transaction_accounts.assert_not_called()


def test_rejects_removed_pocketsmith_destination(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture, tmp_path: Path
) -> None:
    monkeypatch.setattr("persfin.cli._CONFIG_FILE", tmp_path / "config.json")
    config = CliConfig()
    config.pocketsmith.mappings["NO11111111111"] = PocketSmithMapping(
        status="mapped",
        transaction_account_id=42,
        transaction_account_name="Removed",
    )
    sessions = [
        SessionResponse(
            session_id="session",
            accounts=[_account("one", "NO11111111111", "Daily")],
        )
    ]
    client = mocker.Mock()
    request = httpx.Request("GET", "https://api.pocketsmith.test/v2/42")
    response = httpx.Response(404, request=request)
    client.get_transaction_account.side_effect = httpx.HTTPStatusError(
        "not found", request=request, response=response
    )

    with pytest.raises(ValueError, match="config clear pocketsmith"):
        _resolve_pocketsmith_mappings(config, sessions, client)


def test_rejects_destination_shared_by_multiple_source_ibans(
    mocker: MockerFixture,
) -> None:
    config = CliConfig()
    for iban in ("NO11111111111", "NO22222222222"):
        config.pocketsmith.mappings[iban] = PocketSmithMapping(
            status="mapped",
            transaction_account_id=42,
            transaction_account_name="Shared",
        )
    sessions = [
        SessionResponse(
            session_id="session",
            accounts=[
                _account("one", "NO11111111111", "Daily"),
                _account("two", "NO22222222222", "Savings"),
            ],
        )
    ]

    with pytest.raises(ValueError, match="only one source IBAN"):
        _resolve_pocketsmith_mappings(config, sessions, mocker.Mock())


def _use_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, banks: dict[str, AccountRef]
) -> Path:
    """Store a configuration with one account per bank; return the cache path."""
    config = CliConfig()
    config.enable_banking.banks = [
        SelectedBank(
            aspsp_name=name,
            aspsp_country="NO",
            accounts=[SelectedAccount.from_account(account)],
        )
        for name, account in banks.items()
    ]
    config_path = tmp_path / "config.json"
    cache_path = tmp_path / "sessions.json"
    save_cli_config(config, config_path)
    monkeypatch.setattr("persfin.cli._CONFIG_FILE", config_path)
    monkeypatch.setattr("persfin.cli._CACHE_FILE", cache_path)
    monkeypatch.setattr("persfin.cli._CACHE_DIR", tmp_path)
    return cache_path


def test_missing_sessions_reauthenticate_each_configured_bank(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture, tmp_path: Path
) -> None:
    banks = {
        "BankOne": _account("one", "NO11111111111", "Daily"),
        "BankTwo": _account("two", "NO22222222222", "Savings"),
    }
    cache_path = _use_config(monkeypatch, tmp_path, banks)
    mocker.patch(
        "persfin.cli.get_aspsps",
        return_value=AspspsResponse(
            aspsps=[
                Aspsp(name=name, country="NO", maximum_consent_validity=15552000)
                for name in banks
            ]
        ),
    )
    start_auth = mocker.patch(
        "persfin.cli.start_auth",
        side_effect=lambda aspsp_name, **_: AuthStartResult(
            url=f"https://bank.test/{aspsp_name}",
            valid_until=datetime.now(UTC) + timedelta(days=90),
            state=f"state-{aspsp_name}",
        ),
    )
    listener = mocker.patch(
        "persfin.cli.callback_listener"
    ).return_value.__enter__.return_value
    listener.wait_for_code.side_effect = ["code-one", "code-two"]
    create_session = mocker.patch(
        "persfin.cli.create_session",
        side_effect=[
            SessionResponse(session_id=f"session-{name}", accounts=[account])
            for name, account in banks.items()
        ],
    )
    open_browser = mocker.patch("persfin.cli.webbrowser.open")
    export = mocker.patch("persfin.cli._export_transactions_to_csv")

    run_cli()

    assert [
        call.kwargs["maximum_consent_validity"] for call in start_auth.call_args_list
    ] == [15552000, 15552000]
    assert [call.args[0] for call in listener.expect.call_args_list] == [
        "state-BankOne",
        "state-BankTwo",
    ]
    assert [call.kwargs["code"] for call in create_session.call_args_list] == [
        "code-one",
        "code-two",
    ]
    assert open_browser.call_count == 2
    assert cache_path.exists()
    sessions = export.call_args.args[0]
    assert [session.session_id for session in sessions] == [
        "session-BankOne",
        "session-BankTwo",
    ]
    assert [session.accounts for session in sessions] == [
        [account] for account in banks.values()
    ]


def test_cancelled_second_login_keeps_the_first_session(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture, tmp_path: Path
) -> None:
    account = _account("one", "NO11111111111", "Daily")
    _use_config(monkeypatch, tmp_path, {"BankOne": account, "BankTwo": account})
    mocker.patch("persfin.cli.get_aspsps", return_value=AspspsResponse(aspsps=[]))
    mocker.patch(
        "persfin.cli.start_auth",
        return_value=AuthStartResult(
            url="https://bank.test/auth",
            valid_until=datetime.now(UTC) + timedelta(days=90),
            state="state",
        ),
    )
    listener = mocker.patch("persfin.cli.callback_listener").return_value
    # A plain mock would return a truthy value and swallow the exception.
    listener.__exit__.return_value = False
    listener.__enter__.return_value.wait_for_code.side_effect = [
        "code",
        SystemExit("cancelled"),
    ]
    mocker.patch(
        "persfin.cli.create_session",
        return_value=SessionResponse(session_id="first", accounts=[account]),
    )
    mocker.patch("persfin.cli.webbrowser.open")

    with pytest.raises(SystemExit, match="cancelled"):
        run_cli()

    saved = _load_session_cache()
    assert list(saved) == ["BankOne|NO"]
    assert saved["BankOne|NO"].session_id == "first"


def test_valid_cached_session_never_opens_the_listener(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture, tmp_path: Path
) -> None:
    account = _account("one", "NO11111111111", "Daily")
    _use_config(monkeypatch, tmp_path, {"TestBank": account})
    _save_session_cache(
        {
            "TestBank|NO": BankSession(
                aspsp_name="TestBank",
                aspsp_country="NO",
                session_id="cached",
                accounts=[account],
                valid_until=datetime.now(UTC) + timedelta(days=1),
            )
        }
    )
    callback_listener = mocker.patch("persfin.cli.callback_listener")
    export = mocker.patch("persfin.cli._export_transactions_to_csv")

    run_cli()

    callback_listener.assert_not_called()
    assert export.call_args.args[0][0].session_id == "cached"
