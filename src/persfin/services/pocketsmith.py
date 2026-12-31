"""PocketSmith API client and transaction synchronization."""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict

from persfin.schemas.schemas import Transaction
from persfin.services.merchant import account_number, merchant_details, searchable

_MEMO_PREFIX = "persfin:"


class PocketSmithTransactionAccount(BaseModel):
    """Destination transaction account returned by PocketSmith."""

    id: int
    name: str | None = None
    number: str | None = None
    currency_code: str


class PocketSmithUser(BaseModel):
    """Authorized PocketSmith user."""

    id: int


class PocketSmithTransaction(BaseModel):
    """PocketSmith transaction retaining all fields returned by the API."""

    model_config = ConfigDict(extra="allow")

    id: int
    memo: str | None = None
    date: str | None = None
    amount: float | None = None
    payee: str | None = None
    original_payee: str | None = None
    note: str | None = None


class PossibleDuplicatesError(ValueError):
    """Uploading would probably duplicate transactions already in PocketSmith."""

    def __init__(self, count: int) -> None:
        """Store how many transactions look like duplicates."""
        super().__init__(
            f"Nothing was uploaded: {count} transaction(s) have the same date and "
            "amount as persfin records whose bank IDs no longer match. Run "
            "`persfin migrate-memos` or use a later --from-date."
        )
        self.count = count


MISSING_ID_REASON = "missing a stable ID"


@dataclass(frozen=True)
class SkippedTransaction:
    """A bank transaction that could not be uploaded, and why."""

    transaction: Transaction
    reason: str


@dataclass(frozen=True)
class PocketSmithSyncResult:
    """Counts produced by a PocketSmith synchronization."""

    created: int = 0
    first_created_date: date | None = None
    last_created_date: date | None = None
    duplicates: int = 0
    pending: int = 0
    invalid: int = 0
    missing_ids: tuple[Transaction, ...] = ()
    skipped: tuple[SkippedTransaction, ...] = ()
    existing_transactions: tuple[PocketSmithTransaction, ...] = ()


class PocketSmithClient:
    """PocketSmith API operations using an injected HTTP client."""

    def __init__(self, client: httpx.Client) -> None:
        """Use the caller-owned HTTP client for every API request."""
        self._client = client

    def get_transaction_account(self, account_id: int) -> PocketSmithTransactionAccount:
        """Return a PocketSmith transaction account by ID."""
        response = self._client.get(f"/transaction_accounts/{account_id}")
        response.raise_for_status()
        return PocketSmithTransactionAccount.model_validate(response.json())

    def list_transaction_accounts(self) -> list[PocketSmithTransactionAccount]:
        """Return every transaction account belonging to the authorized user."""
        user_response = self._client.get("/me")
        user_response.raise_for_status()
        user = PocketSmithUser.model_validate(user_response.json())

        accounts_response = self._client.get(f"/users/{user.id}/transaction_accounts")
        accounts_response.raise_for_status()
        return [
            PocketSmithTransactionAccount.model_validate(item)
            for item in accounts_response.json()
        ]

    def list_transactions(
        self,
        account_id: int,
        start_date: date | None = None,
        end_date: date | None = None,
        on_page: Callable[[list[PocketSmithTransaction]], None] | None = None,
    ) -> list[PocketSmithTransaction]:
        """Return every accessible transaction, optionally within a date range."""
        url: str | httpx.URL = f"/transaction_accounts/{account_id}/transactions"
        request_params: dict[str, str | int] = {"per_page": 1000}
        if (start_date is None) != (end_date is None):
            raise ValueError("start_date and end_date must be provided together")
        if start_date is not None and end_date is not None:
            request_params["start_date"] = start_date.isoformat()
            request_params["end_date"] = end_date.isoformat()
        params: dict[str, str | int] | None = request_params
        transactions: list[PocketSmithTransaction] = []

        while True:
            response = self._client.get(url, params=params)
            response.raise_for_status()
            transactions.extend(
                PocketSmithTransaction.model_validate(item) for item in response.json()
            )
            if on_page is not None:
                on_page(transactions)
            next_link = response.links.get("next")
            if next_link is None:
                return transactions
            next_url = httpx.URL(next_link["url"])
            if _origin(next_url) != _origin(response.request.url):
                raise ValueError("PocketSmith pagination link changed origin")
            url = next_url
            params = None

    def create_transaction(
        self, account_id: int, payload: dict[str, Any]
    ) -> PocketSmithTransaction:
        """Create one transaction in a PocketSmith transaction account."""
        response = self._client.post(
            f"/transaction_accounts/{account_id}/transactions", json=payload
        )
        response.raise_for_status()
        return PocketSmithTransaction.model_validate(response.json())

    def update_transaction(self, transaction_id: int, changes: dict[str, str]) -> None:
        """Change only the given fields of an existing PocketSmith transaction."""
        response = self._client.put(f"/transactions/{transaction_id}", json=changes)
        response.raise_for_status()


def transaction_identity(transaction: Transaction, account_uid: str) -> str:
    """Return a stable PocketSmith memo for a bank transaction.

    Uses ``entry_reference`` because Enable Banking guarantees that it is
    immutable across sessions, unlike ``transaction_id``.
    """
    entry_reference = _clean_id(transaction.entry_reference)
    if entry_reference:
        return f"{_MEMO_PREFIX}{entry_reference}"

    raw_identity = "\x1f".join(
        (
            account_uid,
            transaction.booking_date or "",
            format(Decimal(transaction.transaction_amount.amount).normalize(), "f"),
            transaction.transaction_amount.currency.upper(),
            transaction.credit_debit_indicator or "",
            " ".join(_identity_payee(transaction).split()),
        )
    )
    digest = hashlib.sha256(raw_identity.encode()).hexdigest()
    return f"{_MEMO_PREFIX}sha256:{digest}"


def _clean_id(value: str | None) -> str | None:
    """Return a stripped identifier, or ``None`` when it is missing or blank."""
    return (value.strip() or None) if value else None


def _legacy_identity(transaction: Transaction) -> str | None:
    """Return the ``transaction_id`` memo written by earlier persfin versions."""
    transaction_id = _clean_id(transaction.transaction_id)
    return f"{_MEMO_PREFIX}{transaction_id}" if transaction_id else None


@dataclass(frozen=True)
class MemoUpdate:
    """A PocketSmith memo to rewrite from a legacy to a stable identity."""

    pocketsmith_id: int
    old_memo: str
    new_memo: str


@dataclass(frozen=True)
class MemoReview:
    """A PocketSmith record whose memo needs a decision by the user."""

    transaction: PocketSmithTransaction
    reason: str
    suggested_memo: str | None = None


@dataclass(frozen=True)
class MemoMigrationPlan:
    """Memo changes needed for one PocketSmith account."""

    updates: tuple[MemoUpdate, ...]
    matched_by_content: int
    current: int
    review: tuple[MemoReview, ...]


def plan_memo_migration(
    existing: list[PocketSmithTransaction], transactions: list[Transaction]
) -> MemoMigrationPlan:
    """Plan rewriting legacy memos to ``entry_reference`` without changing anything.

    Only memos written by persfin are considered. A ``transaction_id`` is not
    guaranteed to be unique, so it is trusted only when it identifies a single
    bank transaction. Memos whose ID has changed at the bank are paired by date,
    amount, and merchant instead. Everything else is left for the user to review.
    """
    stable_memos: set[str] = set()
    replacements: dict[str, set[str]] = {}
    for transaction in transactions:
        entry_reference = _clean_id(transaction.entry_reference)
        if transaction.status != "BOOK" or entry_reference is None:
            continue
        stable = f"{_MEMO_PREFIX}{entry_reference}"
        stable_memos.add(stable)
        legacy = _legacy_identity(transaction)
        if legacy is not None:
            replacements.setdefault(legacy, set()).add(stable)

    existing_memos = {item.memo for item in existing if item.memo}
    updates: list[MemoUpdate] = []
    review: list[MemoReview] = []
    outdated: list[PocketSmithTransaction] = []
    current = 0
    for item in existing:
        memo = item.memo
        if memo is None or not memo.startswith(_MEMO_PREFIX):
            continue
        targets = replacements.get(memo, set())
        if memo in stable_memos:
            current += 1
        elif not targets:
            outdated.append(item)
        elif len(targets) > 1:
            review.append(
                MemoReview(item, f"old ID shared by {len(targets)} bank transactions")
            )
        elif targets <= existing_memos:
            review.append(MemoReview(item, "new memo is already used"))
        else:
            updates.append(MemoUpdate(item.id, memo, next(iter(targets))))

    taken = existing_memos | {update.new_memo for update in updates}
    available = [
        transaction
        for transaction in transactions
        if transaction.status == "BOOK"
        and _clean_id(transaction.entry_reference)
        and transaction_identity(transaction, "") not in taken
        and _legacy_identity(transaction) not in existing_memos
    ]
    content_updates, content_review = _match_by_content(outdated, available)
    return MemoMigrationPlan(
        updates=(*updates, *content_updates),
        matched_by_content=len(content_updates),
        current=current,
        review=(*review, *content_review),
    )


@dataclass(frozen=True)
class MerchantUpdate:
    """A PocketSmith merchant text, and possibly note, to improve."""

    pocketsmith_id: int
    old_merchant: str
    new_merchant: str
    new_note: str | None


@dataclass(frozen=True)
class MerchantUpdatePlan:
    """Merchant changes needed for one PocketSmith account."""

    updates: tuple[MerchantUpdate, ...]
    current: int
    renamed: int
    unmatched: int


def plan_merchant_updates(
    existing: list[PocketSmithTransaction], transactions: list[Transaction]
) -> MerchantUpdatePlan:
    """Plan better merchant texts for uploaded transactions, changing nothing.

    Merchants renamed by the user are kept, and only empty notes are filled.
    """
    details = {
        transaction_identity(transaction, ""): merchant_details(transaction)
        for transaction in transactions
        if transaction.status == "BOOK" and _clean_id(transaction.entry_reference)
    }
    updates: list[MerchantUpdate] = []
    current = renamed = unmatched = 0
    for item in existing:
        if item.memo is None or not item.memo.startswith(_MEMO_PREFIX):
            continue
        wanted = details.get(item.memo)
        if wanted is None:
            unmatched += 1
        elif item.payee == wanted.merchant:
            current += 1
        elif item.payee != item.original_payee:
            renamed += 1
        else:
            updates.append(
                MerchantUpdate(
                    pocketsmith_id=item.id,
                    old_merchant=item.payee or "",
                    new_merchant=wanted.merchant,
                    new_note=None if (item.note or "").strip() else wanted.note,
                )
            )
    return MerchantUpdatePlan(tuple(updates), current, renamed, unmatched)


def _match_by_content(
    items: list[PocketSmithTransaction], transactions: list[Transaction]
) -> tuple[list[MemoUpdate], list[MemoReview]]:
    """Pair records that agree on date, amount, and merchant.

    Several identical purchases are paired only when both sides have the same
    number of them, since it then does not matter which is which. PocketSmith
    splits share one memo, so they are added up and matched as one.
    """
    splits: dict[str, list[PocketSmithTransaction]] = {}
    for item in items:
        splits.setdefault(item.memo or "", []).append(item)

    bank: dict[tuple[str, Decimal], list[Transaction]] = {}
    for transaction in transactions:
        try:
            key = (transaction.booking_date or "", _signed_amount(transaction))
        except (ValueError, InvalidOperation):
            continue
        bank.setdefault(key, []).append(transaction)

    review: list[MemoReview] = []
    # Groups that agree with bank transactions, by date, amount, and merchant.
    identical: dict[
        tuple[str, Decimal, str],
        tuple[list[list[PocketSmithTransaction]], list[Transaction]],
    ] = {}
    for group in splits.values():
        remote_key = _date_and_total(group)
        candidates = bank.get(remote_key, []) if remote_key is not None else []
        merchants = {
            _merchant_key(transaction)
            for transaction in candidates
            if _same_payee(group, transaction)
        }
        if remote_key is None or len(merchants) != 1:
            reason = "different merchant" if candidates else "no matching transaction"
            if len(merchants) > 1:
                reason = "several possible merchants"
            suggestion = (
                transaction_identity(candidates[0], "")
                if len(candidates) == 1
                else None
            )
            review.extend(MemoReview(item, reason, suggestion) for item in group)
            continue
        merchant = merchants.pop()
        groups, _ = identical.setdefault(
            (*remote_key, merchant),
            ([], [t for t in candidates if _merchant_key(t) == merchant]),
        )
        groups.append(group)

    updates: list[MemoUpdate] = []
    for groups, matches in identical.values():
        if len(groups) != len(matches):
            review.extend(
                MemoReview(item, "number of identical transactions differs")
                for group in groups
                for item in group
            )
            continue
        remaining = list(matches)
        # The old payee text can still tell purchases at one merchant apart.
        for group in sorted(
            groups,
            key=lambda group: not any(_has_legacy_payee(group, t) for t in matches),
        ):
            match = next(
                (t for t in remaining if _has_legacy_payee(group, t)), remaining[0]
            )
            remaining.remove(match)
            new_memo = transaction_identity(match, "")
            updates.extend(
                MemoUpdate(item.id, item.memo or "", new_memo) for item in group
            )
    return updates, review


def _date_and_total(
    group: list[PocketSmithTransaction],
) -> tuple[str, Decimal] | None:
    """Return the shared date and summed amount, or ``None`` if unclear."""
    first_date = group[0].date
    amounts = [Decimal(str(item.amount)) for item in group if item.amount is not None]
    if (
        first_date is None
        or len(amounts) != len(group)
        or any(item.date != first_date for item in group)
    ):
        return None
    return first_date, sum(amounts, Decimal(0))


def _merchant_key(transaction: Transaction) -> str:
    return searchable(merchant_details(transaction).merchant)


def _payees(group: list[PocketSmithTransaction]) -> set[str]:
    return {
        searchable(payee)
        for item in group
        for payee in (item.payee, item.original_payee)
        if payee
    }


def _has_legacy_payee(
    group: list[PocketSmithTransaction], transaction: Transaction
) -> bool:
    return searchable(_legacy_description(transaction)) in _payees(group)


def _same_payee(group: list[PocketSmithTransaction], transaction: Transaction) -> bool:
    return _has_legacy_payee(group, transaction) or (
        _merchant_key(transaction) in _payees(group)
    )


def sync_transactions(
    client: PocketSmithClient,
    account_id: int,
    account_uid: str,
    transactions: list[Transaction],
    start_date: date,
    end_date: date | None = None,
    existing_transactions_callback: (
        Callable[[list[PocketSmithTransaction]], None] | None
    ) = None,
    dry_run: bool = False,
) -> PocketSmithSyncResult:
    """Create eligible bank transactions that are not already in PocketSmith.

    With ``dry_run`` nothing is created and the counts show what would be.

    Raises:
        PossibleDuplicatesError: If a transaction to create has the same date and
            amount as a persfin record that no longer matches the bank. Nothing
            is created in that case.
    """
    sync_end_date = end_date or date.today()
    destination = client.get_transaction_account(account_id)
    existing = client.list_transactions(
        account_id,
        start_date,
        sync_end_date,
        on_page=existing_transactions_callback,
    )
    identities = {transaction.memo for transaction in existing if transaction.memo}
    fallback_occurrences: dict[str, int] = {}
    to_create: list[tuple[date, Decimal, dict[str, Any]]] = []
    missing_ids: list[Transaction] = []
    skipped: list[SkippedTransaction] = []
    duplicates = pending = invalid = 0
    # Collected here so malformed records are never parsed again by the guard.
    recognised = {
        f"{_MEMO_PREFIX}{entry_reference}"
        for transaction in transactions
        if (entry_reference := _clean_id(transaction.entry_reference))
    }

    for transaction in transactions:
        if transaction.status == "PDNG":
            pending += 1
            continue
        if transaction.status != "BOOK":
            invalid += 1
            skipped.append(SkippedTransaction(transaction, "unknown status"))
            continue

        try:
            transaction_date = date.fromisoformat(transaction.booking_date or "")
            signed_amount = _signed_amount(transaction)
        except (ValueError, InvalidOperation):
            invalid += 1
            skipped.append(SkippedTransaction(transaction, "invalid date or amount"))
            continue

        if transaction_date < start_date or transaction_date > sync_end_date:
            continue
        if (
            transaction.transaction_amount.currency.upper()
            != destination.currency_code.upper()
        ):
            invalid += 1
            skipped.append(SkippedTransaction(transaction, "different currency"))
            continue

        identity = transaction_identity(transaction, account_uid)
        if not _clean_id(transaction.entry_reference):
            occurrence = fallback_occurrences.get(identity, 0) + 1
            fallback_occurrences[identity] = occurrence
            if occurrence > 1:
                identity = f"{identity}:{occurrence}"
        recognised.add(identity)
        if identity in identities:
            duplicates += 1
            continue
        # A missing transaction_id marks a record the bank has not finalised, whose
        # entry_reference may still change, so both IDs are required for upload.
        if not _clean_id(transaction.entry_reference) or not _clean_id(
            transaction.transaction_id
        ):
            missing_ids.append(transaction)
            skipped.append(SkippedTransaction(transaction, MISSING_ID_REASON))
            continue

        details = merchant_details(transaction)
        payload: dict[str, Any] = {
            "payee": details.merchant,
            "amount": float(signed_amount),
            "date": transaction_date.isoformat(),
            "memo": identity,
        }
        if details.note:
            payload["note"] = details.note

        identities.add(identity)
        to_create.append((transaction_date, signed_amount, payload))

    _guard_against_changed_ids(
        existing, recognised, [(day, amount) for day, amount, _ in to_create]
    )
    if not dry_run:
        for _, _, payload in to_create:
            client.create_transaction(account_id, payload)
    created_dates = [created_date for created_date, _, _ in to_create]

    return PocketSmithSyncResult(
        created=len(to_create),
        first_created_date=min(created_dates) if created_dates else None,
        last_created_date=max(created_dates) if created_dates else None,
        duplicates=duplicates,
        pending=pending,
        invalid=invalid,
        missing_ids=tuple(missing_ids),
        skipped=tuple(skipped),
        existing_transactions=tuple(existing),
    )


def _guard_against_changed_ids(
    existing: list[PocketSmithTransaction],
    recognised: set[str],
    to_create: list[tuple[date, Decimal]],
) -> None:
    """Stop when new transactions look like persfin records with outdated IDs."""
    # Splits share one memo, so add them up to the original bank amount.
    totals: dict[tuple[str, str], Decimal] = {}
    for item in existing:
        memo = item.memo or ""
        if (
            not memo.startswith(_MEMO_PREFIX)
            or memo in recognised
            or item.date is None
            or item.amount is None
        ):
            continue
        key = (memo, item.date)
        totals[key] = totals.get(key, Decimal(0)) + Decimal(str(item.amount))
    outdated = {(day, amount) for (_, day), amount in totals.items()}
    count = sum((day.isoformat(), amount) in outdated for day, amount in to_create)
    if count:
        raise PossibleDuplicatesError(count)


def _signed_amount(transaction: Transaction) -> Decimal:
    amount = abs(Decimal(transaction.transaction_amount.amount))
    if transaction.credit_debit_indicator == "CRDT":
        return amount
    if transaction.credit_debit_indicator == "DBIT":
        return -amount
    raise ValueError("Unknown credit/debit indicator")


def _legacy_description(transaction: Transaction) -> str:
    """Return the payee text written by earlier persfin versions."""
    parts = [
        value.strip()
        for value in transaction.remittance_information or []
        if value.strip()
    ]
    if transaction.credit_debit_indicator == "DBIT":
        name = transaction.creditor_name
        account = account_number(transaction.creditor_account)
    elif transaction.credit_debit_indicator == "CRDT":
        name = transaction.debtor_name
        account = account_number(transaction.debtor_account)
    else:
        name = transaction.creditor_name or transaction.debtor_name
        account = account_number(
            transaction.creditor_account or transaction.debtor_account
        )
    if name is None and account is None:
        name = transaction.creditor_name or transaction.debtor_name

    existing = searchable(" ".join(parts))
    name_missing = bool(name and searchable(name) not in existing)
    account_missing = bool(account and searchable(account) not in existing)
    if name_missing and account_missing:
        assert name is not None and account is not None
        parts.append(f"{name} ({account})")
    elif name_missing:
        assert name is not None
        parts.append(name)
    elif account_missing:
        assert account is not None
        parts.append(account)

    if parts:
        return " | ".join(parts)
    return transaction.additional_information or "Unknown payee"


def _identity_payee(transaction: Transaction) -> str:
    """Return the legacy payee text used by persisted fallback identities."""
    if transaction.remittance_information:
        return " | ".join(transaction.remittance_information)
    if transaction.credit_debit_indicator == "DBIT" and transaction.creditor_name:
        return transaction.creditor_name
    if transaction.credit_debit_indicator == "CRDT" and transaction.debtor_name:
        return transaction.debtor_name
    return (
        transaction.creditor_name
        or transaction.debtor_name
        or transaction.additional_information
        or "Unknown payee"
    )


def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
    return url.scheme, url.host, url.port
