"""Interactive CLI for persfin.

Usage:
    uv run persfin-cli

Flow (first run):
    1. Fetches the list of Norwegian banks from Enable Banking.
    2. Prompts the user to pick one or more banks.
    3. For each bank: opens the OAuth login URL in the browser and waits for
       the /callback redirect via a local FastAPI server.
    4. Prompts for accounts and stores selections in
       ~/.persfin/config_<app_id>.json.
    5. Saves sessions to ~/.persfin/session_cache_<app_id>.json.
    6. Prints account balances and exports transactions to CSV.

Subsequent runs:
    - Loads sessions for configured banks and skips valid authentication.
    - Re-authenticates only configured banks with missing or expired sessions.
    - Processes only configured accounts.
"""

import asyncio
import csv
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, NamedTuple

import httpx
import polars as pl
import typer
import uvicorn

from persfin.core.cli_config import (
    CliConfig,
    PocketSmithMapping,
    SelectedAccount,
    SelectedBank,
    load_cli_config,
    normalize_account_number,
    save_cli_config,
)
from persfin.core.run_lock import RunInProgressError, exclusive_run
from persfin.core.session_store import get_store
from persfin.main import app
from persfin.schemas.schemas import (
    AccountRef,
    BankSession,
    SessionResponse,
    Transaction,
    TransactionsResponse,
)
from persfin.services.enablebanking import (
    get_aspsps,
    get_balances,
    get_transactions,
    start_auth,
)
from persfin.services.merchant import merchant_details
from persfin.services.pocketsmith import (
    MemoUpdate,
    MerchantUpdate,
    PocketSmithClient,
    PocketSmithSyncResult,
    PocketSmithTransaction,
    PocketSmithTransactionAccount,
    PossibleDuplicatesError,
    plan_memo_migration,
    plan_merchant_updates,
    sync_transactions,
)

# ── Constants ─────────────────────────────────────────────────────────────────

_CACHE_DIR = Path.home() / ".persfin"
# Project root is three levels above this file: src/persfin/cli.py -> project root
_DATA_DIR = Path(__file__).parent.parent.parent / "data"


def _make_cache_file() -> Path:
    """Return the session cache path for the current APP_ID.

    Each APP_ID gets its own file, e.g.:
        ~/.persfin/session_cache_77521a6a-5a1e-44a7-9044-c84a214b6153.json

    This lets you switch between prod and sandbox APP_IDs in .env without
    losing the other environment's cached sessions.
    """
    from persfin.core.config import get_settings

    app_id = get_settings().app_id
    return _CACHE_DIR / f"session_cache_{app_id}.json"


def _make_config_file() -> Path:
    """Return the persistent CLI configuration path for the current APP_ID."""
    from persfin.core.config import get_settings

    app_id = get_settings().app_id
    return _CACHE_DIR / f"config_{app_id}.json"


# Resolved once at import time so tests can override it with monkeypatch.setattr.
_CACHE_FILE: Path = _make_cache_file()
_CONFIG_FILE: Path = _make_config_file()


def _cache_key(aspsp_name: str, aspsp_country: str) -> str:
    """Return a stable dict key for a bank, e.g. ``'DNB Bank|NO'``."""
    return f"{aspsp_name}|{aspsp_country}"


class BankToAuth(NamedTuple):
    """A bank that needs (re-)authentication."""

    aspsp_name: str
    aspsp_country: str
    maximum_consent_validity: int | None  # seconds, or None to use the default


@dataclass(frozen=True)
class PocketSmithSyncConfig:
    """PocketSmith dependencies and account mappings for one CLI run."""

    client: PocketSmithClient
    mappings: dict[str, int]
    cutover_date: date | None = None


# ── Helpers ───────────────────────────────────────────────────────────────────


def _prompt_bank_multi_selection(
    country: str = "NO",
) -> list[BankToAuth]:
    """Fetch ASPSPs for *country* and let the user pick one or more banks.

    Returns a list of :class:`BankToAuth` in the order selected.
    ``maximum_consent_validity`` is in seconds, or ``None`` if the ASPSP
    does not advertise a limit.
    """
    print(f"\nFetching available banks for country '{country}'...")
    response = get_aspsps(country=country)
    banks = response.aspsps

    if not banks:
        raise SystemExit(f"No banks found for country '{country}'.")

    print(f"\nFound {len(banks)} bank(s):\n")
    for i, bank in enumerate(banks, start=1):
        print(f"  {i:>3}.  {bank.name}")

    print("\nEnter the numbers of the banks you want to connect to,")
    print("separated by spaces or commas.  Example:  1 3  or  1,3")

    while True:
        raw = input("\nSelect banks: ").strip()
        parts = raw.replace(",", " ").split()
        if not parts:
            print("  Please enter at least one number.")
            continue
        try:
            indices = [int(p) for p in parts]
        except ValueError:
            print("  Invalid input — please enter numbers only.")
            continue
        if all(1 <= idx <= len(banks) for idx in indices):
            seen: set[int] = set()
            selected: list[BankToAuth] = []
            for idx in indices:
                if idx not in seen:
                    seen.add(idx)
                    bank = banks[idx - 1]
                    selected.append(
                        BankToAuth(
                            aspsp_name=bank.name,
                            aspsp_country=bank.country,
                            maximum_consent_validity=bank.maximum_consent_validity,
                        )
                    )
            print("\n-> Selected bank(s):")
            for b in selected:
                print(f"    - {b.aspsp_name} ({b.aspsp_country})")
            return selected
        print(f"  Please enter numbers between 1 and {len(banks)}.")


def _prompt_account_multi_selection(
    bank_name: str, accounts: list[AccountRef]
) -> list[SelectedAccount]:
    """Prompt for the accounts to process for one selected bank."""
    if not accounts:
        raise ValueError(f"No accounts were returned for {bank_name}.")
    print(f"\nSelect accounts for {bank_name}:\n")
    for index, account in enumerate(accounts, start=1):
        details = [account.display_name]
        if account.name and account.name != account.display_name:
            details.append(account.name)
        if account.currency:
            details.append(account.currency)
        print(f"  {index:>3}. {' | '.join(details)}")
    print("\nEnter account numbers separated by spaces or commas.")
    while True:
        raw = input("\nSelect accounts: ").strip()
        parts = raw.replace(",", " ").split()
        try:
            indices = [int(part) for part in parts]
        except ValueError:
            indices = []
        if indices and all(1 <= index <= len(accounts) for index in indices):
            selected_indices = list(dict.fromkeys(indices))
            return [
                SelectedAccount.from_account(accounts[index - 1])
                for index in selected_indices
            ]
        print(f"  Please enter one or more numbers between 1 and {len(accounts)}.")


def _configured_sessions(
    banks: list[SelectedBank], cache: dict[str, BankSession]
) -> list[SessionResponse]:
    """Return cached sessions filtered to configured accounts."""
    sessions: list[SessionResponse] = []
    for bank in banks:
        key = _cache_key(bank.aspsp_name, bank.aspsp_country)
        bank_session = cache.get(key)
        if bank_session is None:
            continue
        selected: list[AccountRef] = []
        for configured_account in bank.accounts:
            account = _match_configured_account(
                configured_account, bank_session.accounts
            )
            if account is None:
                print(
                    f"Warning: configured account {configured_account.iban or configured_account.name or configured_account.key} "
                    f"was not returned by {bank.aspsp_name}; skipping it."
                )
                continue
            selected.append(account)
        sessions.append(
            SessionResponse(session_id=bank_session.session_id, accounts=selected)
        )
    return sessions


def _match_configured_account(
    configured: SelectedAccount, available: list[AccountRef]
) -> AccountRef | None:
    """Match a saved account using every identity in decreasing stability."""
    candidate_groups: list[list[AccountRef]] = []
    if configured.iban:
        candidate_groups.append(
            [
                account
                for account in available
                if account.account_id is not None
                and account.account_id.iban is not None
                and _normalize_account_number(account.account_id.iban)
                == configured.iban
            ]
        )
    if configured.identification_hash:
        candidate_groups.append(
            [
                account
                for account in available
                if account.identification_hash == configured.identification_hash
            ]
        )
    candidate_groups.append(
        [account for account in available if account.uid == configured.uid]
    )
    for candidates in candidate_groups:
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            return None
    return None


def _start_server_thread() -> None:
    """Run uvicorn in a daemon thread so it stops when the process exits."""
    # WinError 10054: ProactorEventLoop (Windows default) doesn't handle remote
    # connection resets gracefully. Switching to SelectorEventLoop silences the
    # spurious "Exception in callback _ProactorBasePipeTransport" tracebacks.
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    certdir = Path(__file__).parent.parent.parent / "firefly" / "certs"
    certfile = certdir / "localhost+2.pem"
    keyfile = certdir / "localhost+2-key.pem"
    if not (certfile.exists() and keyfile.exists()):
        raise SystemExit(
            f"Missing HTTPS certificate files in {certdir}. See the README for setup."
        )
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=8000,
        log_level="warning",
        ssl_certfile=certfile,
        ssl_keyfile=keyfile,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    # Wait until the server is ready before continuing
    for _ in range(20):
        time.sleep(0.25)
        if server.started:
            break


def _wait_for_new_session(known_ids: set[str], timeout: int = 600) -> str:
    """Block until a session ID not in *known_ids* appears in the store.

    Returns the new session ID once the bank callback has been processed.
    Uses ``get_store()`` so it reads from the same store that the running
    FastAPI server writes to.
    """
    store = get_store()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        new = store.ids() - known_ids
        if new:
            return next(iter(new))
        time.sleep(0.5)
    raise SystemExit("Timed out waiting for bank callback. Please try again.")


def _invalidate_session(session_id: str) -> None:
    """Remove a session from the cache file if it becomes invalid (e.g. 401 Unauthorized)."""
    try:
        cache = _load_session_cache()
        keys_to_remove = [k for k, v in cache.items() if v.session_id == session_id]
        if keys_to_remove:
            for k in keys_to_remove:
                del cache[k]
            _save_session_cache(cache)
            print(
                f"   -> Automatically removed invalid session {session_id} from cache."
            )
    except Exception as exc:
        print(f"   (Could not remove invalid session from cache: {exc})")


def _validate_from_date(value: str | None) -> date | None:
    """Validate that the input is a valid YYYY-MM-DD date and is today or earlier."""
    if value is None:
        return None

    try:
        parsed_date = datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as e:
        raise typer.BadParameter("Invalid date format. Must be YYYY-MM-DD.") from e

    if parsed_date > date.today():
        raise typer.BadParameter("Date must be today or earlier.")

    return parsed_date


def _pocketsmith_start_date(
    from_date: date | None, cutover_date: date | None, default_start_date: date
) -> date:
    """Return the latest configured start date, falling back to the CLI default."""
    candidates = [
        candidate for candidate in (from_date, cutover_date) if candidate is not None
    ]
    return max(candidates) if candidates else default_start_date


def _prompt_pocketsmith_mapping(
    accounts: list[PocketSmithTransactionAccount], source_iban: str
) -> PocketSmithMapping:
    """Prompt for and return one durable PocketSmith mapping decision."""
    print(f"\nSelect the PocketSmith destination for {source_iban}:\n")
    print("    0. Do not synchronize this account")
    for index, account in enumerate(accounts, start=1):
        print(
            f"  {index:>3}. {account.name or 'Unnamed account'} "
            f"(number: {account.number or 'not set'}, id: {account.id})"
        )
    while True:
        raw = input("\nPocketSmith destination: ").strip()
        try:
            selected = int(raw)
        except ValueError:
            print("  Please enter a number from the list.")
            continue
        if selected == 0:
            return PocketSmithMapping(status="skipped")
        if 1 <= selected <= len(accounts):
            account = accounts[selected - 1]
            return PocketSmithMapping(
                status="mapped",
                transaction_account_id=account.id,
                transaction_account_name=account.name or "Unnamed account",
            )
        print(f"  Please enter a number between 0 and {len(accounts)}.")


def _resolve_pocketsmith_mappings(
    config: CliConfig,
    sessions: list[SessionResponse],
    client: PocketSmithClient,
) -> dict[str, int]:
    """Resolve and persist destination decisions for selected IBAN accounts."""
    accounts_without_iban = [
        account
        for session in sessions
        for account in session.accounts
        if account.account_id is None or not account.account_id.iban
    ]
    for account in accounts_without_iban:
        print(
            f"PocketSmith: {account.name or account.uid} has no IBAN and cannot "
            "be mapped; CSV export remains enabled."
        )
    source_ibans = {
        _normalize_account_number(account.account_id.iban)
        for session in sessions
        for account in session.accounts
        if account.account_id is not None and account.account_id.iban
    }
    pocket_accounts: list[PocketSmithTransactionAccount] | None = None
    for source_iban in sorted(source_ibans):
        if source_iban in config.pocketsmith.mappings:
            continue
        if pocket_accounts is None:
            pocket_accounts = client.list_transaction_accounts()
        while True:
            mapping = _prompt_pocketsmith_mapping(pocket_accounts, source_iban)
            destination_id = mapping.transaction_account_id
            reused_by = next(
                (
                    existing_iban
                    for existing_iban, existing in config.pocketsmith.mappings.items()
                    if destination_id is not None
                    and existing.transaction_account_id == destination_id
                ),
                None,
            )
            if reused_by is None:
                break
            print(
                f"  PocketSmith destination {destination_id} is already mapped "
                f"from {reused_by}. Select a different destination."
            )
        config.pocketsmith.mappings[source_iban] = mapping
        save_cli_config(config, _CONFIG_FILE)

    resolved = {
        source_iban: mapping.transaction_account_id
        for source_iban, mapping in config.pocketsmith.mappings.items()
        if source_iban in source_ibans
        and mapping.status == "mapped"
        and mapping.transaction_account_id is not None
    }
    destination_sources: dict[int, list[str]] = {}
    for source_iban, destination_id in resolved.items():
        destination_sources.setdefault(destination_id, []).append(source_iban)
    duplicate_destinations = {
        destination_id: sources
        for destination_id, sources in destination_sources.items()
        if len(sources) > 1
    }
    if duplicate_destinations:
        details = "; ".join(
            f"{destination_id}: {', '.join(sources)}"
            for destination_id, sources in duplicate_destinations.items()
        )
        raise ValueError(
            "Each PocketSmith destination can receive transactions from only one "
            f"source IBAN ({details}). Run `persfin-cli config clear pocketsmith` "
            "to select distinct destinations."
        )
    for destination_id in sorted(set(resolved.values())):
        try:
            client.get_transaction_account(destination_id)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                source_list = ", ".join(
                    source
                    for source, mapped_id in resolved.items()
                    if mapped_id == destination_id
                )
                raise ValueError(
                    f"PocketSmith destination {destination_id} for {source_list} no "
                    "longer exists. Run `persfin-cli config clear pocketsmith` to "
                    "select destinations again."
                ) from exc
            raise
    return resolved


def _normalize_account_number(value: str) -> str:
    return normalize_account_number(value)


def _fetch_all_transactions(
    account_uid: str,
    date_from: str,
    on_page: Callable[[list[Transaction]], None] | None = None,
) -> list[Transaction]:
    """Fetch every Enable Banking transaction page for an account."""
    transactions: list[Transaction] = []
    continuation_key: str | None = None
    while True:
        response = get_transactions(
            account_uid=account_uid,
            date_from=date_from,
            continuation_key=continuation_key,
        )
        transactions.extend(response.transactions)
        if on_page is not None:
            on_page(transactions)
        continuation_key = response.continuation_key
        if not continuation_key:
            return transactions


def _write_debug_csv(records: list[dict[str, object]], path: Path) -> None:
    """Atomically write complete API records with JSON-encoded values."""
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=path.parent,
            delete=False,
        ) as csv_file:
            temporary_path = Path(csv_file.name)
            if records:
                fieldnames = list(
                    dict.fromkeys(field for record in records for field in record)
                )
                writer = csv.DictWriter(csv_file, fieldnames=fieldnames)
                writer.writeheader()
                writer.writerows(
                    {
                        field: _debug_csv_value(
                            record[field] if field in record else _MISSING_DEBUG_VALUE
                        )
                        for field in fieldnames
                    }
                    for record in records
                )
        assert temporary_path is not None
        if sys.platform != "win32":
            temporary_path.chmod(0o600)
        temporary_path.replace(path)
    except Exception:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise


def _debug_csv_value(value: object) -> object:
    if value is _MISSING_DEBUG_VALUE:
        return ""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


_MISSING_DEBUG_VALUE = object()


def _export_transactions_to_csv(
    sessions: list[SessionResponse],
    from_date: date | None = None,
    output_dir: Path | None = None,
    pocketsmith: PocketSmithSyncConfig | None = None,
    debug: bool = False,
) -> None:
    """Fetch transactions for every account, print a preview, and write one CSV per account.

    For each account:
    - Prints the IBAN / account identifier and balances.
    - Fetches all transactions (paging through continuation keys).
    - Prints a preview of up to 20 rows.
    - Writes the full set to a CSV file.

    Only one fetch per account is made, avoiding bank-side rate limits that
    can trigger a 429 when the same endpoint is called twice in quick succession.
    """
    if not sessions:
        print("No session available - cannot export transactions.")
        return

    if output_dir is None:
        output_dir = Path.cwd()
    else:
        output_dir.mkdir(parents=True, exist_ok=True)

    default_start_date = from_date or (datetime.now(UTC) - timedelta(days=90)).date()
    sync_start_date = (
        _pocketsmith_start_date(from_date, pocketsmith.cutover_date, default_start_date)
        if pocketsmith is not None
        else None
    )

    for session in sessions:
        print(f"\n{'=' * 60}")
        print(f"  Session ID : {session.session_id}")
        print(f"  Accounts   : {len(session.accounts)}")
        print(f"{'=' * 60}")

        session_expired = False
        for account in session.accounts:
            uid = account.uid
            iban = (
                _normalize_account_number(account.account_id.iban)
                if account.account_id is not None and account.account_id.iban
                else None
            )
            destination_id = (
                pocketsmith.mappings.get(iban)
                if pocketsmith is not None and iban is not None
                else None
            )
            safe_name = account.display_name.replace("/", "_").replace("\\", "_")
            account_start_date = (
                sync_start_date if destination_id is not None else default_start_date
            )
            assert account_start_date is not None
            date_from = account_start_date.isoformat()
            print(f"\n-- Account: {account.display_name} (uid: {uid}) --")

            # Balances
            try:
                bal_resp = get_balances(account_uid=uid)
                for b in bal_resp.balances:
                    label = b.balance_type or b.name or "balance"
                    print(
                        f"   {label:<30} {b.balance_amount.amount} {b.balance_amount.currency}"
                    )
            except Exception as exc:
                if (
                    isinstance(exc, httpx.HTTPStatusError)
                    and exc.response.status_code == 401
                ):
                    print(
                        f"   (Could not fetch balances: {exc} - session has expired/been revoked on the server)"
                    )
                    _invalidate_session(session.session_id)
                    session_expired = True
                    break
                else:
                    print(f"   (Could not fetch balances: {exc})")

            # Fetch all transactions (single call, paged)
            transactions: list[Transaction] = []
            fetch_error: str | None = None
            enable_banking_debug_path = output_dir / f"{safe_name}_debug.csv"
            debug_snapshot_written = False
            debug_record_count = 0
            if debug:
                try:
                    enable_banking_debug_path.unlink(missing_ok=True)
                except OSError as exc:
                    print(f"   (Could not clear Enable Banking debug CSV: {exc})")

            def write_enable_banking_debug(
                records: list[Transaction],
                debug_path: Path = enable_banking_debug_path,
            ) -> None:
                nonlocal debug_snapshot_written, debug_record_count
                try:
                    _write_debug_csv(
                        [
                            transaction.model_dump(mode="json", exclude_unset=True)
                            for transaction in records
                        ],
                        debug_path,
                    )
                except Exception as exc:
                    print(f"   (Could not write Enable Banking debug CSV: {exc})")
                    return
                debug_snapshot_written = True
                debug_record_count = len(records)

            try:
                transactions = _fetch_all_transactions(
                    uid,
                    date_from,
                    on_page=write_enable_banking_debug if debug else None,
                )
            except Exception as exc:
                fetch_error = str(exc)
                if (
                    isinstance(exc, httpx.HTTPStatusError)
                    and exc.response.status_code == 401
                ):
                    fetch_error += " - session has expired/been revoked on the server"
                    _invalidate_session(session.session_id)
                    session_expired = True

            rows = [
                {
                    "booking_date": transaction.booking_date,
                    "amount": transaction.transaction_amount.amount,
                    "currency": transaction.transaction_amount.currency,
                    "credit_debit_indicator": transaction.credit_debit_indicator,
                    "status": transaction.status,
                    "remittance_information": (merchant_details(transaction).merchant),
                }
                for transaction in transactions
            ]

            # Print transaction preview (up to 20 rows)
            print(f"\n   Transactions since {date_from} ({len(rows)} total):")
            if fetch_error:
                print(f"   (Could not fetch transactions: {fetch_error})")
            elif rows:
                print(f"   {'Date':<12} {'Amount':>14} {'Currency':<6}  Description")
                print(f"   {'-' * 12} {'-' * 14} {'-' * 6}  {'-' * 30}")
                for row in rows[:20]:
                    print(
                        f"   {(row['booking_date'] or '???'):<12}"
                        f" {row['amount']:>14}"
                        f" {row['currency']:<6}"
                        f"  {(row['remittance_information'] or '')[:50]}"
                    )
                if len(rows) > 20:
                    print(f"   ... and {len(rows) - 20} more (all written to CSV).")
            else:
                print("   (no transactions found in this period)")

            if debug_snapshot_written:
                print(
                    f"   -> Wrote {debug_record_count} full Enable Banking "
                    f"record(s) to {enable_banking_debug_path}"
                )

            if session_expired:
                break

            # Write CSV
            if not rows:
                print(
                    f"  (No transactions fetched for {account.display_name} - skipping CSV)"
                )
                if pocketsmith is not None and destination_id is not None:
                    if fetch_error is None:
                        _print_pocketsmith_result(PocketSmithSyncResult())
                    else:
                        print("   -> PocketSmith: synchronization skipped")
                continue

            df = pl.DataFrame(rows, infer_schema_length=len(rows))

            amount = pl.col("amount").cast(pl.Decimal(scale=2), strict=True)

            df = df.filter(pl.col("status") != "PDNG").with_columns(
                pl.when(pl.col("credit_debit_indicator") == "CRDT")
                .then(amount)
                .when(pl.col("credit_debit_indicator") == "DBIT")
                .then(-amount)
                .otherwise(None)
                .alias("amount")
            )

            csv_path = output_dir / f"{safe_name}.csv"
            df.write_csv(csv_path)
            print(f"   -> Wrote {df.height} row(s) to {csv_path}")

            if pocketsmith is not None and destination_id is not None:
                assert sync_start_date is not None
                pocketsmith_debug_path = (
                    output_dir / f"pocketsmith_{destination_id}_debug.csv"
                )
                pocketsmith_debug_count = 0
                pocketsmith_debug_written = False
                if debug:
                    try:
                        pocketsmith_debug_path.unlink(missing_ok=True)
                    except OSError as exc:
                        print(f"   (Could not clear PocketSmith debug CSV: {exc})")

                def write_pocketsmith_debug(
                    records: list[PocketSmithTransaction],
                    debug_path: Path = pocketsmith_debug_path,
                ) -> None:
                    nonlocal pocketsmith_debug_count, pocketsmith_debug_written
                    try:
                        _write_debug_csv(
                            [
                                transaction.model_dump(mode="json", exclude_unset=True)
                                for transaction in records
                            ],
                            debug_path,
                        )
                    except Exception as exc:
                        print(f"   (Could not write PocketSmith debug CSV: {exc})")
                        return
                    pocketsmith_debug_count = len(records)
                    pocketsmith_debug_written = True

                try:
                    result = sync_transactions(
                        client=pocketsmith.client,
                        account_id=destination_id,
                        account_uid=account.uid,
                        transactions=transactions,
                        start_date=sync_start_date,
                        existing_transactions_callback=(
                            write_pocketsmith_debug if debug else None
                        ),
                    )
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 404:
                        raise ValueError(
                            f"PocketSmith destination {destination_id} for {iban} "
                            "no longer exists. Run `persfin-cli config clear "
                            "pocketsmith` to select destinations again."
                        ) from exc
                    raise
                _print_pocketsmith_result(result)
                if pocketsmith_debug_written:
                    print(
                        f"   -> Wrote {pocketsmith_debug_count} full "
                        f"PocketSmith record(s) to {pocketsmith_debug_path}"
                    )

    print(f"\n{'=' * 60}\n")


def _print_pocketsmith_result(result: PocketSmithSyncResult) -> None:
    for transaction in result.missing_ids:
        print(
            "   -> PocketSmith: skipped transaction missing a stable ID: "
            f"{transaction.booking_date or '???'} "
            f"{transaction.transaction_amount.amount} "
            f"{transaction.transaction_amount.currency} "
            f"{transaction.credit_debit_indicator or '???'} "
            f"{merchant_details(transaction).merchant} "
            f"(entry_reference: {transaction.entry_reference or 'n/a'})"
        )
    first_created_date = (
        result.first_created_date.isoformat()
        if result.first_created_date is not None
        else "n/a"
    )
    last_created_date = (
        result.last_created_date.isoformat()
        if result.last_created_date is not None
        else "n/a"
    )
    print(
        "   -> PocketSmith: "
        f"{result.created} stored "
        f"(first date: {first_created_date}, last date: {last_created_date}), "
        f"{result.duplicates} duplicate(s), "
        f"{result.pending} pending, "
        f"{result.invalid} invalid, "
        f"{len(result.missing_ids)} missing a stable ID"
    )


# ── Session cache ─────────────────────────────────────────────────────────────


def _load_session_cache() -> dict[str, BankSession]:
    """Load all BankSessions from the APP_ID-specific cache file (valid *and* expired).

    Returns an empty dict if the file is missing or unreadable.
    Keys are ``"<aspsp_name>|<aspsp_country>"``.
    """
    cache_file = _CACHE_FILE
    if not cache_file.exists():
        return {}
    try:
        raw: dict[str, Any] = json.loads(cache_file.read_text(encoding="utf-8"))
        return {k: BankSession.model_validate(v) for k, v in raw.items()}
    except Exception:
        print("Could not read session cache; starting fresh.")
        return {}


def _save_session_cache(sessions: dict[str, BankSession]) -> None:
    """Persist all BankSessions to the APP_ID-specific cache file on disk.

    On Linux/macOS the cache directory is created with permissions 0o700 and the
    file with 0o600 so that only the owning user can read the session tokens.
    Windows does not support POSIX permission bits, so the chmod calls are skipped.
    """
    cache_file = _CACHE_FILE
    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        _CACHE_DIR.chmod(0o700)  # rwx------  (owner only)
    data = {k: v.model_dump(mode="json") for k, v in sessions.items()}
    temporary_path: Path | None = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            dir=_CACHE_DIR, prefix=f".{cache_file.name}.", suffix=".tmp"
        )
        temporary_path = Path(temporary_name)
        with os.fdopen(descriptor, "w", encoding="utf-8") as temporary_file:
            json.dump(data, temporary_file, indent=2, ensure_ascii=False)
            temporary_file.write("\n")
        if sys.platform != "win32":
            temporary_path.chmod(0o600)
        temporary_path.replace(cache_file)
    except Exception:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise
    print(f"Session cache updated -> {cache_file}")


# ── Entry point ───────────────────────────────────────────────────────────────


class ConfigSection(StrEnum):
    """Sections accepted by CLI configuration commands."""

    ALL = "all"
    ENABLE_BANKING = "enablebanking"
    POCKETSMITH = "pocketsmith"
    SESSIONS = "sessions"


cli_app = typer.Typer(add_completion=False, invoke_without_command=True)
config_app = typer.Typer(help="List or clear persistent CLI configuration.")
cli_app.add_typer(config_app, name="config")


def _lock_file() -> Path:
    """Return the lock shared by everything that writes to PocketSmith."""
    return _CONFIG_FILE.with_suffix(".lock")


def _pocketsmith_http_client() -> httpx.Client:
    """Return an authenticated PocketSmith HTTP client owned by the caller."""
    from persfin.core.config import get_settings

    settings = get_settings()
    developer_key = settings.pocketsmith_developer_key
    if developer_key is None:
        raise typer.BadParameter(
            "Missing PocketSmith configuration: POCKETSMITH_DEVELOPER_KEY",
            param_hint="--pocketsmith",
        )
    return httpx.Client(
        base_url=settings.pocketsmith_api_origin,
        headers={"X-Developer-Key": developer_key.get_secret_value()},
        timeout=30,
    )


def _authenticate(banks: list[BankToAuth], cache: dict[str, BankSession]) -> None:
    """Log in to each bank in the browser and save the new sessions."""
    store = get_store()
    limits = {
        _cache_key(bank.aspsp_name, bank.aspsp_country): bank.maximum_consent_validity
        for bank in banks
    }
    for country in {
        bank.aspsp_country for bank in banks if bank.maximum_consent_validity is None
    }:
        for aspsp in get_aspsps(country=country).aspsps:
            key = _cache_key(aspsp.name, aspsp.country)
            if key in limits:
                limits[key] = aspsp.maximum_consent_validity
    _start_server_thread()

    for bank in banks:
        known_ids = store.ids()
        key = _cache_key(bank.aspsp_name, bank.aspsp_country)
        auth_result = start_auth(
            aspsp_name=bank.aspsp_name,
            aspsp_country=bank.aspsp_country,
            maximum_consent_validity=limits.get(key),
        )

        print(f"\nOpening browser for {bank.aspsp_name}...")
        print(f"  URL: {auth_result.url}")
        if bank.aspsp_name == "Mock ASPSP":
            print("  (Mock ASPSP: make sure you are signed in at enablebanking.com)")
        print("  Waiting up to 10 minutes for you to complete the login...")
        webbrowser.open(auth_result.url)

        new_session_id = _wait_for_new_session(known_ids, timeout=600)
        new_session = store.get(new_session_id)
        assert new_session is not None

        cache[key] = BankSession(
            aspsp_name=bank.aspsp_name,
            aspsp_country=bank.aspsp_country,
            session_id=new_session.session_id,
            accounts=new_session.accounts,
            valid_until=auth_result.valid_until,
        )
        print(
            f"  ✓ Authenticated with {bank.aspsp_name}"
            f" (session valid until {auth_result.valid_until.date()})"
        )

    _save_session_cache(cache)


def run_cli(
    from_date: str | None = None,
    pocketsmith: bool = False,
    debug: bool = False,
) -> None:
    """Run the CLI."""
    parsed_date = _validate_from_date(from_date)
    store = get_store()
    try:
        config = load_cli_config(_CONFIG_FILE)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="config") from exc

    all_cached = _load_session_cache()
    setup_banks: list[BankToAuth] | None = None
    if config.enable_banking.banks:
        desired_banks = [
            BankToAuth(bank.aspsp_name, bank.aspsp_country, None)
            for bank in config.enable_banking.banks
        ]
    else:
        print("\nNo Enable Banking selections found. Let's configure your bank(s).")
        setup_banks = _prompt_bank_multi_selection(country="NO")
        desired_banks = setup_banks

    banks_to_auth: list[BankToAuth] = []
    for bank in desired_banks:
        key = _cache_key(bank.aspsp_name, bank.aspsp_country)
        cached = all_cached.get(key)
        if cached is not None and cached.is_valid():
            store.put(cached.to_session_response())
        else:
            banks_to_auth.append(bank)

    if banks_to_auth:
        print(f"\n{len(banks_to_auth)} bank session(s) need authentication:")
        for bank in banks_to_auth:
            print(f"  - {bank.aspsp_name} ({bank.aspsp_country})")
    else:
        print(
            f"\nAll {len(desired_banks)} configured bank session(s) are valid "
            "- skipping authentication."
        )

    if banks_to_auth:
        _authenticate(banks_to_auth, all_cached)

    if setup_banks is not None:
        config.enable_banking.banks = []
        for bank in setup_banks:
            key = _cache_key(bank.aspsp_name, bank.aspsp_country)
            session = all_cached[key]
            config.enable_banking.banks.append(
                SelectedBank(
                    aspsp_name=bank.aspsp_name,
                    aspsp_country=bank.aspsp_country,
                    accounts=_prompt_account_multi_selection(
                        bank.aspsp_name, session.accounts
                    ),
                )
            )
        save_cli_config(config, _CONFIG_FILE)
        print(f"CLI configuration updated -> {_CONFIG_FILE}")

    sessions = _configured_sessions(config.enable_banking.banks, all_cached)
    if not pocketsmith:
        _export_transactions_to_csv(
            sessions, from_date=parsed_date, output_dir=_DATA_DIR, debug=debug
        )
        return

    from persfin.core.config import get_settings

    http_client_context = _pocketsmith_http_client()
    cutover_date = get_settings().pocketsmith_cutover_date
    if cutover_date is not None and cutover_date > date.today():
        raise typer.BadParameter(
            "POCKETSMITH_CUTOVER_DATE must be today or earlier.",
            param_hint="--pocketsmith",
        )

    with http_client_context as http_client:
        pocketsmith_client = PocketSmithClient(http_client)
        mappings = _resolve_pocketsmith_mappings(config, sessions, pocketsmith_client)
        sync_config = PocketSmithSyncConfig(
            client=pocketsmith_client,
            mappings=mappings,
            cutover_date=cutover_date,
        )
        with exclusive_run(_lock_file()):
            _export_transactions_to_csv(
                sessions,
                from_date=parsed_date,
                output_dir=_DATA_DIR,
                pocketsmith=sync_config,
                debug=debug,
            )


@cli_app.callback(invoke_without_command=True)
def cli(
    ctx: typer.Context,
    from_date: str | None = typer.Option(
        None,
        "--from-date",
        "-fd",
        help="Only retrieve transactions from this date (YYYY-MM-DD) and later.",
    ),
    pocketsmith: bool = typer.Option(
        False,
        "--pocketsmith",
        help="Upload mapped booked transactions to PocketSmith.",
    ),
    debug: bool = typer.Option(
        False,
        "--debug",
        help="Write full Enable Banking and PocketSmith transaction CSV files.",
    ),
) -> None:
    """Run transaction export when no management subcommand is supplied."""
    if ctx.invoked_subcommand is None:
        try:
            run_cli(from_date=from_date, pocketsmith=pocketsmith, debug=debug)
        except (PossibleDuplicatesError, RunInProgressError) as exc:
            print(f"\nStopped: {exc}")
            raise typer.Exit(code=1) from exc


@cli_app.command("sync")
def sync(
    from_date: Annotated[
        str | None,
        typer.Option("--from-date", "-fd", help="Override the automatic start date."),
    ] = None,
    force: Annotated[
        bool, typer.Option("--force", help="Run even if today's sync succeeded.")
    ] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Show counts without uploading.")
    ] = False,
) -> None:
    """Sync to PocketSmith without prompts, for scheduled runs."""
    from persfin.core.config import get_settings
    from persfin.services.alerts import send_alert, signal_healthy
    from persfin.unattended import SyncJob, run_sync

    start_date = _validate_from_date(from_date)
    try:
        config = load_cli_config(_CONFIG_FILE)
    except ValueError as exc:
        # An empty configuration makes the sync fail with an alert.
        print(exc)
        config = CliConfig()
    settings = get_settings()
    code = run_sync(
        SyncJob(
            config=config,
            sessions=_load_session_cache(),
            state_file=_CACHE_DIR / f"sync_state_{settings.app_id}.json",
            log_dir=_CACHE_DIR / "logs",
            lock_file=_lock_file(),
            cutover_date=settings.pocketsmith_cutover_date,
            open_pocketsmith=_pocketsmith_http_client,
            fetch=_fetch_all_transactions,
            match_account=_match_configured_account,
            alert=send_alert,
            signal_healthy=signal_healthy,
        ),
        from_date=start_date,
        force=force,
        dry_run=dry_run,
    )
    raise typer.Exit(code=code)


@cli_app.command("login")
def login(
    push_only: Annotated[
        bool,
        typer.Option("--push-only", help="Copy the current session without a login."),
    ] = False,
) -> None:
    """Renew the bank login and copy the session to the sync host."""
    from persfin.core.config import get_settings

    if not push_only:
        try:
            config = load_cli_config(_CONFIG_FILE)
        except ValueError as exc:
            raise typer.BadParameter(str(exc), param_hint="config") from exc
        if not config.enable_banking.banks:
            print("No bank is configured. Run persfin-cli first.")
            raise typer.Exit(code=1)
        _authenticate(
            [
                BankToAuth(bank.aspsp_name, bank.aspsp_country, None)
                for bank in config.enable_banking.banks
            ],
            _load_session_cache(),
        )
    host = get_settings().sync_host
    if host is None:
        print("SYNC_HOST is not set, so the session was not copied anywhere.")
        raise typer.Exit(code=1 if push_only else 0)
    if not _push_session_cache(host):
        print("Copying failed. Try again with: persfin-cli login --push-only")
        raise typer.Exit(code=1)
    print(f"Session copied to {host}.")


def _push_session_cache(host: str) -> bool:
    """Atomically copy the session cache to *host* over SSH."""
    target = shlex.quote(_CACHE_FILE.name)
    script = (
        f"umask 077 && mkdir -p ~/.persfin && cat > ~/.persfin/{target}.tmp "
        f"&& mv ~/.persfin/{target}.tmp ~/.persfin/{target}"
    )
    try:
        content = _CACHE_FILE.read_bytes()
        return (
            # The host is the user's own setting, and "--" keeps it from being an option.
            subprocess.run(  # noqa: S603
                ["ssh", "--", host, script],  # noqa: S607 - ssh is found on PATH
                input=content,
                check=False,
            ).returncode
            == 0
        )
    except OSError as exc:
        print(f"Could not copy the session: {exc}")
        return False


@cli_app.command("log")
def show_log(
    days: Annotated[
        int, typer.Option("--days", min=1, help="How many days to show.")
    ] = 7,
) -> None:
    """Show the detailed log of unattended syncs."""
    from persfin.unattended import log_files

    first = (date.today() - timedelta(days=days - 1)).isoformat()
    paths = [
        path
        for path in log_files(_CACHE_DIR / "logs")
        if path.stem.removeprefix("sync_") >= first
    ]
    if not paths:
        print("No sync logs for this period.")
    for path in paths:
        print(path.read_text(encoding="utf-8"), end="")


@cli_app.command("migrate-memos")
def migrate_memos(
    from_date: Annotated[
        str,
        typer.Option(
            "--from-date", "-fd", help="First transaction date to check (YYYY-MM-DD)."
        ),
    ],
    apply: Annotated[
        bool,
        typer.Option("--apply", help="Change PocketSmith. Default is a dry run."),
    ] = False,
) -> None:
    """Rewrite PocketSmith memos from transaction_id to entry_reference."""
    start_date = _validate_from_date(from_date)
    assert start_date is not None
    with _reported_http_errors(), _write_lock(apply):
        _migrate_memos(start_date, apply)


def _write_lock(apply: bool) -> AbstractContextManager[None]:
    """Hold the run lock while changing PocketSmith; a dry run needs none."""
    return exclusive_run(_lock_file()) if apply else nullcontext()


@contextmanager
def _reported_http_errors() -> Iterator[None]:
    """Explain a refused request to the user instead of showing a traceback."""
    try:
        yield
    except RunInProgressError as exc:
        print(f"\nStopped: {exc}")
        raise typer.Exit(code=1) from exc
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        print(f"\nStopped: {exc.request.url.host} answered HTTP {status}.")
        if status == 429:
            print("The request limit is reached. Try again in about 6 hours.")
        print("The command is safe to run again; finished updates are skipped.")
        raise typer.Exit(code=1) from exc


def _saved_transactions(
    account_uid: str, start_date: date, snapshot: Path
) -> list[Transaction]:
    """Return bank transactions, reusing a day-old snapshot to save bank requests."""
    if snapshot.exists() and time.time() - snapshot.stat().st_mtime < 24 * 3600:
        response = TransactionsResponse.model_validate_json(
            snapshot.read_text(encoding="utf-8")
        )
        print(f"\nReusing {len(response.transactions)} saved bank transaction(s).")
        return response.transactions
    page_sizes: list[int] = []
    transactions = _fetch_all_transactions(
        account_uid,
        start_date.isoformat(),
        lambda records: page_sizes.append(len(records)),
    )
    print(
        f"\nFetched {len(transactions)} bank transaction(s) "
        f"in {len(page_sizes)} request(s)."
    )
    snapshot.unlink(missing_ok=True)
    descriptor = os.open(snapshot, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as snapshot_file:
        snapshot_file.write(
            TransactionsResponse(transactions=transactions).model_dump_json()
        )
    return transactions


@dataclass(frozen=True)
class _UploadedAccount:
    """One mapped account with its bank and PocketSmith transactions."""

    client: PocketSmithClient
    destination_id: int
    snapshot: Path
    transactions: list[Transaction]
    existing: list[PocketSmithTransaction]


def _uploaded_accounts(start_date: date) -> Iterator[_UploadedAccount]:
    """Yield every mapped account for a one-time update, without prompting."""
    try:
        config = load_cli_config(_CONFIG_FILE)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="config") from exc
    cache = _load_session_cache()
    for bank in config.enable_banking.banks:
        cached = cache.get(_cache_key(bank.aspsp_name, bank.aspsp_country))
        if cached is None or not cached.is_valid():
            print(f"No valid session for {bank.aspsp_name}; nothing was changed.")
            raise typer.Exit(code=1)

    accounts = [
        account
        for session in _configured_sessions(config.enable_banking.banks, cache)
        for account in session.accounts
    ]
    with _pocketsmith_http_client() as http_client:
        client = PocketSmithClient(http_client)
        for account in accounts:
            if account.account_id is None or not account.account_id.iban:
                continue
            mapping = config.pocketsmith.mappings.get(
                _normalize_account_number(account.account_id.iban)
            )
            if mapping is None or mapping.transaction_account_id is None:
                continue
            destination_id = mapping.transaction_account_id
            snapshot = _CACHE_DIR / f"bank_snapshot_{destination_id}_{start_date}.json"
            yield _UploadedAccount(
                client=client,
                destination_id=destination_id,
                snapshot=snapshot,
                transactions=_saved_transactions(account.uid, start_date, snapshot),
                existing=client.list_transactions(
                    destination_id, start_date, date.today()
                ),
            )


def _apply_updates(
    account: _UploadedAccount,
    kind: str,
    updates: Sequence[MemoUpdate | MerchantUpdate],
    changes: list[dict[str, str]],
) -> None:
    """Back up the old values, then change a few transactions at a time."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    backup = _CACHE_DIR / f"{kind}_backup_{account.destination_id}_{stamp}.csv"
    _write_debug_csv([asdict(update) for update in updates], backup)
    print(f"  Previous values saved -> {backup}")
    ids = [update.pocketsmith_id for update in updates]
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [
            executor.submit(account.client.update_transaction, item_id, change)
            for item_id, change in zip(ids, changes, strict=True)
        ]
        try:
            for future in futures:
                future.result()
        except BaseException:
            executor.shutdown(cancel_futures=True)
            raise
    print(f"  Updated {len(updates)} transaction(s).")


def _migrate_memos(start_date: date, apply: bool) -> None:
    """Plan, and optionally apply, the memo migration for every mapped account."""
    for account in _uploaded_accounts(start_date):
        plan = plan_memo_migration(account.existing, account.transactions)
        print(
            f"\nPocketSmith account {account.destination_id}: "
            f"{len(plan.updates)} to update "
            f"({plan.matched_by_content} matched by date, amount and merchant), "
            f"{plan.current} already current, {len(plan.review)} to review"
        )
        for entry in plan.review:
            item = entry.transaction
            print(f"  review: PocketSmith id {item.id}, {item.date}: {entry.reason}")
            if entry.suggested_memo:
                print(f"    if it is the same transaction: {entry.suggested_memo}")
        if plan.review:
            print("  These are not changed. Edit the memo in PocketSmith if needed.")
        if apply and plan.updates:
            _apply_updates(
                account,
                "memo",
                plan.updates,
                [{"memo": update.new_memo} for update in plan.updates],
            )
            account.snapshot.unlink(missing_ok=True)
    if not apply:
        print("\nDry run: nothing was changed. Use --apply to update PocketSmith.")


@cli_app.command("update-merchants")
def update_merchants(
    from_date: Annotated[
        str,
        typer.Option(
            "--from-date", "-fd", help="First transaction date to check (YYYY-MM-DD)."
        ),
    ],
    apply: Annotated[
        bool,
        typer.Option("--apply", help="Change PocketSmith. Default is a dry run."),
    ] = False,
    limit: Annotated[
        int | None,
        typer.Option("--limit", min=1, help="Only handle this many transactions."),
    ] = None,
) -> None:
    """Improve the merchant of transactions already in PocketSmith."""
    start_date = _validate_from_date(from_date)
    assert start_date is not None
    with _reported_http_errors(), _write_lock(apply):
        for account in _uploaded_accounts(start_date):
            plan = plan_merchant_updates(account.existing, account.transactions)
            print(
                f"\nPocketSmith account {account.destination_id}: "
                f"{len(plan.updates)} to update, {plan.current} already current, "
                f"{plan.renamed} renamed by you (kept), {plan.unmatched} unmatched"
            )
            updates = plan.updates[:limit]
            for update in updates:
                note = f"  [note: {update.new_note}]" if update.new_note else ""
                print(f"  {update.old_merchant}\n    -> {update.new_merchant}{note}")
            if apply and updates:
                _apply_updates(
                    account,
                    "merchant",
                    updates,
                    [
                        {"payee": update.new_merchant}
                        | ({"note": update.new_note} if update.new_note else {})
                        for update in updates
                    ],
                )
                if len(updates) == len(plan.updates):
                    account.snapshot.unlink(missing_ok=True)
    if not apply:
        print("\nDry run: nothing was changed. Use --apply to update PocketSmith.")


def _print_selected_config(config: CliConfig, section: ConfigSection) -> None:
    """Print selected non-secret configuration sections."""
    print(f"Configuration: {_CONFIG_FILE}")
    if section in (ConfigSection.ALL, ConfigSection.ENABLE_BANKING):
        print("\nEnable Banking:")
        if not config.enable_banking.banks:
            print("  (not configured)")
        for bank in config.enable_banking.banks:
            print(f"  {bank.aspsp_name} ({bank.aspsp_country})")
            for account in bank.accounts:
                label = account.iban or account.name or account.key
                suffix = " ".join(
                    value for value in (account.name, account.currency) if value
                )
                print(f"    {label}{f'  {suffix}' if suffix else ''}")
    if section in (ConfigSection.ALL, ConfigSection.POCKETSMITH):
        print("\nPocketSmith:")
        if not config.pocketsmith.mappings:
            print("  (not configured)")
        for iban, mapping in sorted(config.pocketsmith.mappings.items()):
            if mapping.status == "skipped":
                print(f"  {iban} -> skipped")
            else:
                print(
                    f"  {iban} -> {mapping.transaction_account_name} "
                    f"(id: {mapping.transaction_account_id})"
                )


def _print_sessions() -> None:
    """Print safe metadata for cached Enable Banking sessions."""
    print(f"Session cache: {_CACHE_FILE}")
    sessions = _load_session_cache()
    if not sessions:
        print("\nEnable Banking authentication sessions:\n  (none)")
        return
    print("\nEnable Banking authentication sessions:")
    for session in sessions.values():
        status = "valid until" if session.is_valid() else "expired"
        print(
            f"  {session.aspsp_name} ({session.aspsp_country}) "
            f"{status} {session.valid_until.date()}"
        )


@config_app.command("list")
def list_config(
    section: Annotated[ConfigSection, typer.Argument()] = ConfigSection.ALL,
) -> None:
    """List selections, mappings, or safe authentication-session metadata."""
    if section in (ConfigSection.ALL, ConfigSection.SESSIONS):
        _print_sessions()
    if section != ConfigSection.SESSIONS:
        try:
            config = load_cli_config(_CONFIG_FILE)
        except ValueError as exc:
            raise typer.BadParameter(str(exc), param_hint="section") from exc
        _print_selected_config(config, section)


@config_app.command("clear")
def clear_config(section: Annotated[ConfigSection, typer.Argument()]) -> None:
    """Clear a persistent configuration section or authentication sessions."""
    if section == ConfigSection.ALL:
        _CONFIG_FILE.unlink(missing_ok=True)
        _CACHE_FILE.unlink(missing_ok=True)
        print("Cleared all CLI configuration and authentication sessions.")
        return
    if section == ConfigSection.SESSIONS:
        existed = _CACHE_FILE.exists()
        _CACHE_FILE.unlink(missing_ok=True)
        print(
            "Cleared all Enable Banking authentication sessions."
            if existed
            else "No Enable Banking authentication sessions were stored."
        )
        return
    try:
        config = load_cli_config(_CONFIG_FILE)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="section") from exc
    if section == ConfigSection.ENABLE_BANKING:
        config.enable_banking.banks.clear()
        message = "Cleared Enable Banking bank and account selections."
    else:
        config.pocketsmith.mappings.clear()
        message = "Cleared PocketSmith mappings."
    save_cli_config(config, _CONFIG_FILE)
    print(message)


def main() -> None:
    """Entrypoint wrapper for console scripts."""
    cli_app()


if __name__ == "__main__":
    main()
