"""Tests for the unattended sync."""

import json
import sys
import threading
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from persfin.cli import _fetch_all_transactions, _match_configured_account
from persfin.core.cli_config import (
    CliConfig,
    PocketSmithMapping,
    SelectedAccount,
    SelectedBank,
)
from persfin.schemas.schemas import (
    AccountIdentification,
    AccountRef,
    Amount,
    BankSession,
    Transaction,
    TransactionsResponse,
)
from persfin.unattended import (
    SyncJob,
    SyncState,
    load_state,
    log_files,
    open_log,
    run_sync,
    save_state,
    sync_start_date,
)

TODAY = date.today()


def _transaction(**overrides: Any) -> Transaction:
    values: dict[str, Any] = {
        "transaction_id": "t1",
        "entry_reference": "r1",
        "booking_date": TODAY.isoformat(),
        "transaction_amount": Amount(amount="12.50", currency="NOK"),
        "credit_debit_indicator": "DBIT",
        "status": "BOOK",
        "remittance_information": ["Secret shop"],
    }
    return Transaction(**(values | overrides))


def _bank_error(status: int, body: str = "") -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://api.enablebanking.com/accounts/secret-uid")
    return httpx.HTTPStatusError(
        "secret-uid",
        request=request,
        response=httpx.Response(status, request=request, text=body),
    )


@dataclass
class Harness:
    tmp_path: Path
    result: list[Transaction] | Exception = field(default_factory=list)
    alerts: list[tuple[str, str]] = field(default_factory=list)
    health_signals: int = 0
    fetches: int = 0
    memos: list[dict[str, Any]] = field(default_factory=list)
    posts: int = 0
    days_left: float = 100
    alert_error: Exception | None = None

    def job(self) -> SyncJob:
        account = AccountRef(
            uid="secret-uid", account_id=AccountIdentification(iban="NO1")
        )
        config = CliConfig()
        config.enable_banking.banks = [
            SelectedBank(
                aspsp_name="Bank",
                aspsp_country="NO",
                accounts=[SelectedAccount.from_account(account)],
            )
        ]
        config.pocketsmith.mappings["NO1"] = PocketSmithMapping(
            status="mapped", transaction_account_id=42
        )
        session = BankSession(
            aspsp_name="Bank",
            aspsp_country="NO",
            session_id="secret-session",
            accounts=[account],
            valid_until=_NOW + timedelta(days=self.days_left),
        )
        return SyncJob(
            config=config,
            sessions={"Bank|NO": session},
            state_file=self.tmp_path / "state.json",
            log_dir=self.tmp_path / "logs",
            lock_file=self.tmp_path / "run.lock",
            cutover_date=None,
            open_pocketsmith=lambda: httpx.Client(
                base_url="https://pocketsmith.test",
                transport=httpx.MockTransport(self._pocketsmith),
            ),
            fetch=self._fetch,
            match_account=_match_configured_account,
            alert=self._alert,
            signal_healthy=self._healthy,
        )

    def _fetch(self, uid: str, date_from: str) -> list[Transaction]:
        self.fetches += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def _alert(self, title: str, message: str) -> None:
        if self.alert_error:
            raise self.alert_error
        self.alerts.append((title, message))

    def _healthy(self) -> None:
        self.health_signals += 1

    def _pocketsmith(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/42"):
            return httpx.Response(200, json={"id": 42, "currency_code": "NOK"})
        if request.method == "GET":
            return httpx.Response(200, json=self.memos)
        self.posts += 1
        self.memos.append({"id": self.posts, **json.loads(request.content)})
        return httpx.Response(201, json={"id": self.posts})

    def log(self) -> str:
        return "".join(p.read_text() for p in log_files(self.tmp_path / "logs"))


_NOW = datetime.now(UTC)


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


def test_success_uploads_signals_and_runs_once_a_day(harness: Harness) -> None:
    harness.result = [_transaction()]

    assert run_sync(harness.job()) == 0
    assert run_sync(harness.job()) == 0

    assert (harness.posts, harness.fetches, harness.health_signals) == (1, 1, 1)
    assert harness.alerts == []


def test_temporary_failure_alerts_only_after_the_retry(harness: Harness) -> None:
    harness.result = _bank_error(429)

    assert run_sync(harness.job()) == 1
    assert harness.alerts == []
    assert run_sync(harness.job()) == 1
    assert len(harness.alerts) == 1
    run_sync(harness.job())
    assert len(harness.alerts) == 1

    harness.result = []
    assert run_sync(harness.job()) == 0
    assert load_state(harness.job().state_file).failures == 0


@pytest.mark.parametrize(
    "error", [_bank_error(401), _bank_error(400, '{"error":"EXPIRED_SESSION"}')]
)
def test_ended_session_alerts_immediately(harness: Harness, error: Exception) -> None:
    harness.result = error

    assert run_sync(harness.job()) == 1

    assert "persfin login" in harness.alerts[0][1]
    assert harness.health_signals == 0


def test_expired_session_does_not_contact_the_bank(harness: Harness) -> None:
    harness.days_left = -1

    assert run_sync(harness.job()) == 1

    assert harness.fetches == 0
    assert len(harness.alerts) == 1


def test_alerts_and_log_hide_ids_from_errors(harness: Harness) -> None:
    for error in (_bank_error(403), RuntimeError("secret-uid")):
        harness.result = error
        run_sync(harness.job())

    assert "secret" not in str(harness.alerts) + harness.log()


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            '{"error": "ASPSP_RATE_LIMIT_EXCEEDED", "message": "secret-uid"}',
            "ASPSP_RATE_LIMIT_EXCEEDED",
        ),
        ('{"error": "Account secret-uid"}', "none"),
        ('{"error": 429}', "none"),
        ('["secret-uid"]', "none"),
        ("secret-uid", "none"),
    ],
)
def test_bank_error_code_is_logged_without_details(
    harness: Harness, body: str, expected: str
) -> None:
    harness.result = _bank_error(429, body)

    assert run_sync(harness.job()) == 1

    assert f"Bank error code: {expected}\n" in harness.log()
    assert "secret" not in harness.log()


@pytest.mark.parametrize("refused", [False, True])
def test_downloaded_pages_are_logged(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, refused: bool
) -> None:
    last = _bank_error(429) if refused else TransactionsResponse(transactions=[])
    pages = iter([TransactionsResponse(transactions=[], continuation_key="next"), last])

    def get_page(**_: object) -> TransactionsResponse:
        page = next(pages)
        if isinstance(page, Exception):
            raise page
        return page

    monkeypatch.setattr("persfin.cli.get_transactions", get_page)

    code = run_sync(replace(harness.job(), fetch=_fetch_all_transactions))

    assert code == int(refused)
    assert f"Bank pages downloaded: {1 if refused else 2}\n" in harness.log()


def test_unsent_alert_is_retried(harness: Harness) -> None:
    harness.result = _bank_error(401)
    harness.alert_error = httpx.ConnectError("down")
    run_sync(harness.job())
    harness.alert_error = None
    run_sync(harness.job())

    assert len(harness.alerts) == 1


def test_expiry_warning_is_sent_once_per_threshold(harness: Harness) -> None:
    for days_left in (20, 13.5, 12, 2.5, 2, 0.5, 0.2):
        harness.days_left = days_left
        job = harness.job()
        # A fixed end date with a moving clock is simulated by reusing its key.
        state = load_state(job.state_file)
        key = f"Bank|NO|{job.sessions['Bank|NO'].valid_until.isoformat()}"
        if state.expiry_warnings:
            state.expiry_warnings = {key: min(state.expiry_warnings.values())}
            job.state_file.write_text(state.model_dump_json())
        run_sync(job)

    assert len(harness.alerts) == 3


def test_skipped_transactions_are_logged_and_alerted_once(harness: Harness) -> None:
    booked = (TODAY - timedelta(days=3)).isoformat()
    harness.result = [_transaction(transaction_id=None, booking_date=booked)]

    run_sync(harness.job())
    run_sync(harness.job(), force=True)

    assert len(harness.alerts) == 1
    assert "1 booked" in harness.alerts[0][1]
    assert "Secret" not in harness.alerts[0][1]
    assert "Secret shop" in harness.log()
    assert "Secret" not in harness.job().state_file.read_text()


def test_recent_missing_id_is_logged_without_alert(harness: Harness) -> None:
    booked = (TODAY - timedelta(days=2)).isoformat()
    harness.result = [_transaction(transaction_id=None, booking_date=booked)]

    assert run_sync(harness.job()) == 0

    assert harness.alerts == []
    assert "Skipped (missing a stable ID)" in harness.log()
    # Not remembered as reported, so the alert is still sent if it stays skipped.
    assert load_state(harness.job().state_file).reported_skips == {}


def test_other_skip_reasons_alert_at_once(harness: Harness) -> None:
    harness.result = [
        _transaction(transaction_amount=Amount(amount="12.50", currency="EUR"))
    ]

    run_sync(harness.job())

    assert len(harness.alerts) == 1


def test_changed_ids_stop_the_upload(harness: Harness) -> None:
    harness.memos = [
        {"id": 1, "memo": "persfin:old", "date": TODAY.isoformat(), "amount": -12.5}
    ]
    harness.result = [_transaction()]

    assert run_sync(harness.job()) == 1

    assert harness.posts == 0
    assert "duplicates" in harness.alerts[0][1]


def test_dry_run_changes_nothing(
    harness: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    harness.result = [_transaction()]

    assert run_sync(harness.job(), dry_run=True) == 0

    assert "1 would be uploaded" in capsys.readouterr().out
    assert (harness.posts, harness.health_signals, harness.alerts) == (0, 0, [])
    assert not harness.job().state_file.exists()


def test_missing_mapping_alerts_instead_of_prompting(harness: Harness) -> None:
    job = harness.job()
    config = job.config.model_copy(deep=True)
    config.pocketsmith.mappings.clear()

    assert run_sync(replace(job, config=config)) == 1
    assert "mapping" in harness.alerts[0][1]


@pytest.mark.parametrize(
    ("last_success", "cutover", "expected"),
    [
        (None, None, 14),
        (1, None, 14),
        (20, None, 23),
        (200, None, 90),
        (20, 5, 5),
    ],
)
def test_window(last_success: int | None, cutover: int | None, expected: int) -> None:
    def ago(days: int | None) -> date | None:
        return None if days is None else TODAY - timedelta(days=days)

    assert sync_start_date(TODAY, ago(last_success), ago(cutover)) == ago(expected)


def test_log_is_private_and_old_logs_are_deleted(tmp_path: Path) -> None:
    old = tmp_path / f"sync_{TODAY - timedelta(days=91)}.log"
    kept = tmp_path / f"sync_{TODAY - timedelta(days=90)}.log"
    old.touch()
    kept.touch()

    open_log(tmp_path, TODAY).close()

    assert not old.exists()
    assert kept.exists()
    if sys.platform != "win32":  # POSIX permissions only
        assert (tmp_path / f"sync_{TODAY}.log").stat().st_mode & 0o777 == 0o600


def test_narrow_manual_run_does_not_hide_missed_days(harness: Harness) -> None:
    job = harness.job()
    last_success = TODAY - timedelta(days=40)
    save_state(SyncState(last_success=last_success), job.state_file)

    assert run_sync(job, from_date=TODAY - timedelta(days=2)) == 0
    assert load_state(job.state_file).last_success == last_success
    assert harness.health_signals == 0

    assert run_sync(job, from_date=TODAY - timedelta(days=60)) == 0
    assert load_state(job.state_file).last_success == TODAY
    assert harness.health_signals == 1


def test_malformed_record_does_not_block_valid_ones(harness: Harness) -> None:
    malformed = _transaction(
        transaction_id=None,
        entry_reference=None,
        transaction_amount=Amount(amount="abc", currency="NOK"),
    )
    harness.result = [malformed, _transaction()]

    assert run_sync(harness.job()) == 0

    assert harness.posts == 1
    assert "1 booked" in harness.alerts[0][1]
    assert harness.health_signals == 1


def test_overlapping_runs_upload_once(harness: Harness) -> None:
    harness.result = [_transaction()]
    fetching, proceed = threading.Event(), threading.Event()
    original_fetch = harness._fetch

    def slow_fetch(uid: str, date_from: str) -> list[Transaction]:
        fetching.set()
        assert proceed.wait(timeout=5)
        return original_fetch(uid, date_from)

    job = replace(harness.job(), fetch=slow_fetch)
    first = threading.Thread(target=run_sync, args=(job,), kwargs={"force": True})
    second = threading.Thread(target=run_sync, args=(job,), kwargs={"force": True})
    first.start()
    assert fetching.wait(timeout=5)
    second.start()
    second.join(timeout=0.2)
    assert second.is_alive()
    proceed.set()
    first.join(timeout=5)
    second.join(timeout=5)

    assert harness.fetches == 2
    assert harness.posts == 1


def test_account_without_iban_does_not_block_others(harness: Harness) -> None:
    harness.result = [_transaction()]
    job = harness.job()
    card = AccountRef(uid="card", identification_hash="hash")
    job.config.enable_banking.banks[0].accounts.append(
        SelectedAccount.from_account(card)
    )

    assert run_sync(job) == 0

    assert harness.posts == 1
    assert harness.alerts == []
