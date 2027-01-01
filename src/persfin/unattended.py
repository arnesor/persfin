"""Unattended daily sync from Enable Banking to PocketSmith.

Never prompts, never opens a browser, and never writes transaction data anywhere
except the detailed log. Problems are reported as alerts and a non-zero exit.
"""

import hashlib
import json
import logging
import os
import re
import tempfile
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
from pydantic import BaseModel, Field

from persfin.core.cli_config import CliConfig, SelectedAccount
from persfin.core.run_lock import RunInProgressError, exclusive_run
from persfin.schemas.schemas import AccountRef, BankSession, Transaction
from persfin.services.merchant import merchant_details
from persfin.services.pocketsmith import (
    MISSING_ID_REASON,
    PocketSmithClient,
    PocketSmithSyncResult,
    PossibleDuplicatesError,
    SkippedTransaction,
    sync_transactions,
)

WINDOW_DAYS = 14
MAX_WINDOW_DAYS = 90
EXPIRY_WARNING_DAYS = (1, 3, 14)
LOG_RETENTION_DAYS = 90
MISSING_ID_GRACE_DAYS = 3
_CATCH_UP_OVERLAP_DAYS = 3
_BANK_HOST = "enablebanking.com"
_ENDED_SESSION_CODES = ("EXPIRED_SESSION", "CLOSED_SESSION", "REVOKED_SESSION")

_log = logging.getLogger("persfin.sync")


class SyncState(BaseModel):
    """What the unattended sync remembers between runs."""

    last_success: date | None = None
    failures: int = 0
    failure_alerted_on: date | None = None
    expiry_warnings: dict[str, int] = Field(default_factory=dict)
    reported_skips: dict[str, date] = Field(default_factory=dict)


class SyncProblem(Exception):
    """A failure with a message that is safe to send as an alert."""

    def __init__(self, message: str, *, temporary: bool = False) -> None:
        """Store the alert text and whether a later retry may succeed."""
        super().__init__(message)
        self.temporary = temporary


@dataclass(frozen=True)
class SyncJob:
    """Inputs for one unattended sync."""

    config: CliConfig
    sessions: dict[str, BankSession]
    state_file: Path
    log_dir: Path
    lock_file: Path
    cutover_date: date | None
    open_pocketsmith: Callable[[], httpx.Client]
    fetch: Callable[[str, str], list[Transaction]]
    match_account: Callable[[SelectedAccount, list[AccountRef]], AccountRef | None]
    alert: Callable[[str, str], None]
    signal_healthy: Callable[[], None]


def load_state(path: Path) -> SyncState:
    """Load the state, starting fresh when it is missing or unreadable."""
    try:
        return SyncState.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return SyncState()


def save_state(state: SyncState, path: Path) -> None:
    """Atomically write the state, readable only by its owner."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as state_file:
            state_file.write(state.model_dump_json(indent=2))
        Path(name).replace(path)
    except Exception:
        Path(name).unlink(missing_ok=True)
        raise


def sync_start_date(
    today: date, last_success: date | None, cutover_date: date | None
) -> date:
    """Return the start of the window, reaching further back after missed days."""
    start = today - timedelta(days=WINDOW_DAYS)
    if last_success is not None:
        start = min(start, last_success - timedelta(days=_CATCH_UP_OVERLAP_DAYS))
    start = max(start, today - timedelta(days=MAX_WINDOW_DAYS))
    return max(start, cutover_date) if cutover_date is not None else start


def open_log(log_dir: Path, today: date) -> logging.Handler:
    """Attach today's private log file and delete logs past their retention."""
    log_dir.mkdir(parents=True, exist_ok=True)
    log_dir.chmod(0o700)
    oldest = today - timedelta(days=LOG_RETENTION_DAYS)
    for path in log_files(log_dir):
        if _log_date(path) < oldest:
            path.unlink()
    path = log_dir / f"sync_{today.isoformat()}.log"
    path.touch(mode=0o600)
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    _log.setLevel(logging.INFO)
    _log.addHandler(handler)
    return handler


def log_files(log_dir: Path) -> list[Path]:
    """Return the sync logs, oldest first."""
    return sorted(log_dir.glob("sync_????-??-??.log"))


def _log_date(path: Path) -> date:
    return date.fromisoformat(path.stem.removeprefix("sync_"))


def run_sync(
    job: SyncJob,
    *,
    from_date: date | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> int:
    """Run one unattended sync and return the process exit code."""
    handler = open_log(job.log_dir, date.today())
    try:
        if dry_run:
            return _run_dry(job, load_state(job.state_file), date.today(), from_date)
        # The state is read under the lock, so a run that waited sees the result
        # of the one before it.
        with exclusive_run(job.lock_file):
            return _run_locked(job, from_date, force=force)
    except RunInProgressError as exc:
        _log.error("%s", exc)
        print(exc)
        return 1
    finally:
        _log.removeHandler(handler)
        handler.close()


def _run_locked(job: SyncJob, from_date: date | None, *, force: bool) -> int:
    today = date.today()
    state = load_state(job.state_file)
    _warn_about_expiry(job, state)
    if state.last_success == today and not force and from_date is None:
        print("Already synced today. Use --force to run again.")
        save_state(state, job.state_file)
        return 0
    try:
        skipped = _sync_accounts(job, state, today, from_date, dry_run=False)
    except Exception as exc:
        _handle_failure(job, state, today, _as_problem(exc))
        return 1
    finally:
        save_state(state, job.state_file)
    complete = _window_start(job, state, today, from_date) <= _window_start(
        job, state, today, None
    )
    if complete:
        state.last_success = today
        state.failures = 0
        state.failure_alerted_on = None
        # Save before alerting so a crash there cannot lose the successful run.
        save_state(state, job.state_file)
    _report_skipped(job, state, today, skipped)
    save_state(state, job.state_file)
    if not complete:
        message = "Only part of the automatic period was synced; the next run does it."
        _log.info("%s", message)
        print(message)
        return 0
    try:
        job.signal_healthy()
    except httpx.HTTPError as exc:
        _log.warning("Health signal failed: %s", type(exc).__name__)
    return 0


def _window_start(
    job: SyncJob, state: SyncState, today: date, from_date: date | None
) -> date:
    """Return the requested start, or the automatic one without a request."""
    if from_date is None:
        return sync_start_date(today, state.last_success, job.cutover_date)
    return max(from_date, job.cutover_date) if job.cutover_date else from_date


def _run_dry(
    job: SyncJob, state: SyncState, today: date, from_date: date | None
) -> int:
    try:
        _sync_accounts(job, state, today, from_date, dry_run=True)
    except Exception as exc:
        problem = _as_problem(exc)
        _log.error("Dry run failed: %s", problem)
        print(f"Dry run failed: {problem}")
        return 1
    print("Dry run: nothing was uploaded.")
    return 0


def _sync_accounts(
    job: SyncJob,
    state: SyncState,
    today: date,
    from_date: date | None,
    *,
    dry_run: bool,
) -> list[SkippedTransaction]:
    """Sync every mapped account and return the transactions left out."""
    start = _window_start(job, state, today, from_date)
    targets = _targets(job)
    skipped: list[SkippedTransaction] = []
    _log.info("%s from %s", "Dry run" if dry_run else "Sync", start)
    with job.open_pocketsmith() as http_client:
        client = PocketSmithClient(http_client)
        for account, destination_id in targets:
            result = sync_transactions(
                client=client,
                account_id=destination_id,
                account_uid=account.uid,
                transactions=job.fetch(account.uid, start.isoformat()),
                start_date=start,
                dry_run=dry_run,
            )
            _log_result(destination_id, result, dry_run=dry_run)
            skipped.extend(result.skipped)
    return skipped


def _targets(job: SyncJob) -> list[tuple[AccountRef, int]]:
    """Return the accounts to sync with their PocketSmith destination."""
    if not job.config.enable_banking.banks:
        raise SyncProblem("No bank is configured. Run persfin on your PC first.")
    targets: list[tuple[AccountRef, int]] = []
    for bank in job.config.enable_banking.banks:
        session = job.sessions.get(f"{bank.aspsp_name}|{bank.aspsp_country}")
        if session is None or not session.is_valid():
            raise SyncProblem(_LOGIN_NEEDED)
        for selected in bank.accounts:
            if not selected.iban:
                # Mappings are keyed by IBAN, so this account is CSV export only.
                _log.info("Ignored an account without an IBAN")
                continue
            mapping = job.config.pocketsmith.mappings.get(selected.iban)
            if mapping is None:
                raise SyncProblem("An account has no PocketSmith mapping.")
            if mapping.transaction_account_id is None:
                continue
            account = job.match_account(selected, session.accounts)
            if account is None:
                raise SyncProblem("A configured account is missing from the session.")
            targets.append((account, mapping.transaction_account_id))
    destinations = [destination for _, destination in targets]
    if not targets or len(set(destinations)) != len(destinations):
        raise SyncProblem("The PocketSmith mappings are empty or overlap.")
    return targets


_LOGIN_NEEDED = "The bank session has ended. Run 'persfin login' on your PC."


def _as_problem(exc: Exception) -> SyncProblem:
    """Translate an exception to text without URLs, IDs, or account details."""
    if isinstance(exc, SyncProblem):
        return exc
    if isinstance(exc, PossibleDuplicatesError):
        return SyncProblem(
            f"Stopped before uploading: {exc.count} transaction(s) look like "
            "duplicates because the bank's IDs may have changed."
        )
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        from_bank = exc.request.url.host.endswith(_BANK_HOST)
        service = "The bank service" if from_bank else "PocketSmith"
        if from_bank:
            _log.error("Bank error code: %s", _bank_error_code(exc.response))
        if from_bank and (
            status == 401
            or any(code in exc.response.text for code in _ENDED_SESSION_CODES)
        ):
            return SyncProblem(_LOGIN_NEEDED)
        return SyncProblem(
            f"{service} answered HTTP {status}.",
            temporary=status == 429 or status >= 500,
        )
    if isinstance(exc, httpx.TransportError):
        return SyncProblem("A network connection failed.", temporary=True)
    _log.error("%s", "".join(traceback.format_tb(exc.__traceback__)))
    return SyncProblem(f"Unexpected error: {type(exc).__name__}.")


def _bank_error_code(response: httpx.Response) -> str:
    """Return the code of a refused bank request, without any other details."""
    try:
        body = response.json()
    except ValueError:
        return "none"
    code = body.get("error") if isinstance(body, dict) else None
    # The rest of the body can hold account details, so accept only a plain code.
    if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z_]{0,63}", code):
        return code
    return "none"


def _handle_failure(
    job: SyncJob, state: SyncState, today: date, problem: SyncProblem
) -> None:
    """Log a failure, and alert once a day unless a first retry may fix it."""
    state.failures += 1
    _log.error("Sync failed: %s", problem)
    print(f"Sync failed: {problem}")
    if problem.temporary and state.failures < 2:
        return
    if state.failure_alerted_on != today and _alert(
        job, "persfin: sync failed", str(problem)
    ):
        state.failure_alerted_on = today


def _warn_about_expiry(job: SyncJob, state: SyncState) -> None:
    """Alert once at each threshold before a bank session ends."""
    warnings: dict[str, int] = {}
    for bank in job.config.enable_banking.banks:
        key = f"{bank.aspsp_name}|{bank.aspsp_country}"
        session = job.sessions.get(key)
        if session is None:
            continue
        warning_key = f"{key}|{session.valid_until.isoformat()}"
        previous = state.expiry_warnings.get(warning_key)
        if previous is not None:
            warnings[warning_key] = previous
        remaining = session.valid_until - datetime.now(UTC)
        threshold = next(
            (d for d in EXPIRY_WARNING_DAYS if remaining <= timedelta(days=d)), None
        )
        if (
            threshold is None
            or remaining <= timedelta(0)
            or (previous is not None and previous <= threshold)
        ):
            continue
        if _alert(
            job,
            "persfin: bank login needed soon",
            f"The bank session ends {session.valid_until.date()}. "
            "Run 'persfin login' on your PC.",
        ):
            warnings[warning_key] = threshold
    state.expiry_warnings = warnings


def _report_skipped(
    job: SyncJob, state: SyncState, today: date, skipped: list[SkippedTransaction]
) -> None:
    """Alert with a count of skipped transactions not reported before."""
    oldest = today - timedelta(days=MAX_WINDOW_DAYS + 1)
    state.reported_skips = {
        key: seen for key, seen in state.reported_skips.items() if seen >= oldest
    }
    keys = {_skip_key(item) for item in skipped if not _may_resolve(item, today)}
    new = keys - state.reported_skips.keys()
    if new and not _alert(
        job,
        "persfin: transactions skipped",
        f"{len(new)} booked transaction(s) could not be uploaded. "
        "See 'persfin log' on the Pi.",
    ):
        keys -= new
    state.reported_skips.update(dict.fromkeys(keys, today))


def _may_resolve(item: SkippedTransaction, today: date) -> bool:
    """Tell whether the bank may still add the missing ID, so an alert can wait."""
    if item.reason != MISSING_ID_REASON:
        return False
    # Counted from the booking date, which is valid for this reason.
    booked = date.fromisoformat(item.transaction.booking_date or "")
    return today - booked < timedelta(days=MISSING_ID_GRACE_DAYS)


def _skip_key(item: SkippedTransaction) -> str:
    # Uses raw values, because a skipped record can have an unreadable amount.
    # Hashed so the state file holds no transaction details.
    transaction = item.transaction
    identity = [
        item.reason,
        transaction.entry_reference
        or [
            transaction.booking_date,
            transaction.transaction_amount.amount,
            transaction.transaction_amount.currency,
            transaction.credit_debit_indicator,
            transaction.remittance_information,
        ],
    ]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _alert(job: SyncJob, title: str, message: str) -> bool:
    try:
        job.alert(title, message)
    except (httpx.HTTPError, ValueError) as exc:
        _log.error("Alert could not be sent: %s", type(exc).__name__)
        print(f"Alert could not be sent: {type(exc).__name__}")
        return False
    _log.info("Alert sent: %s", title)
    return True


def _log_result(
    destination_id: int, result: PocketSmithSyncResult, *, dry_run: bool
) -> None:
    summary = (
        f"PocketSmith account {destination_id}: {result.created} "
        f"{'would be uploaded' if dry_run else 'uploaded'}, "
        f"{result.duplicates} already there, {result.pending} pending, "
        f"{len(result.skipped)} skipped"
    )
    _log.info("%s", summary)
    print(summary)
    for item in result.skipped:
        transaction = item.transaction
        _log.warning(
            "Skipped (%s): %s",
            item.reason,
            json.dumps(
                {
                    "date": transaction.booking_date,
                    "amount": transaction.transaction_amount.amount,
                    "currency": transaction.transaction_amount.currency,
                    "direction": transaction.credit_debit_indicator,
                    "description": merchant_details(transaction).merchant,
                },
                ensure_ascii=False,
            ),
        )
