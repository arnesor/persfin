"""Turn bank transactions into a merchant text and a note for PocketSmith.

The merchant holds what helps to recognise and categorise a transaction. Details
that differ every time, such as dates and reference numbers, go in the note.
"""

import re
from typing import NamedTuple

from persfin.schemas.schemas import AccountIdentification, Transaction

# "*1234 01.02 SEK 100.00 SHOP NAME Kurs: 0.9500"
_CARD_WITH_CURRENCY = re.compile(
    r"(?P<card>\*\d{4}) (?P<day>\d\d\.\d\d) (?P<currency>[A-Z]{3}) "
    r"(?P<amount>[\d.]+) (?P<shop>.+) Kurs: (?P<rate>[\d.]+)"
)
# "01.02 SHOP NAME MAIN ST TOWN"
_CARD_WITH_DATE = re.compile(r"(?P<day>\d\d\.\d\d) (?P<shop>.+)")
# "Til: POWER AS Betalt: 01.02.26"
_PAID_TO_OR_FROM = re.compile(
    r"(?:Til|Fra) ?: ?(?P<party>.+?)(?: Betalt: (?P<day>\d\d\.\d\d\.\d\d))?"
)
_SEPARATOR = " | "


class MerchantDetails(NamedTuple):
    """Merchant text and optional note for one transaction."""

    merchant: str
    note: str | None


def merchant_details(transaction: Transaction) -> MerchantDetails:
    """Describe a transaction by its counterparty and message, or by its shop."""
    messages = [
        " ".join(message.split())
        for message in transaction.remittance_information or []
        if message.strip()
    ]
    name, account = counterparty(transaction)
    if name is None and len(messages) == 1:
        card = _card_details(messages[0], transaction)
        if card is not None:
            return card

    notes: list[str] = []
    kept: list[str] = []
    for message in messages:
        if message == transaction.reference_number or not re.search(
            r"[^\W\d_]", message
        ):
            notes.append(f"Ref {message}")
            continue
        paid = _PAID_TO_OR_FROM.fullmatch(message)
        if (
            paid is not None
            and (name or paid["day"])
            and _same(paid["party"], name or account)
        ):
            if paid["day"]:
                notes.append(f"Paid {paid['day']}")
            continue
        if not _same(message, name):
            kept.append(message)

    if name is not None:
        parts = [name, *kept]
        if account is not None:
            notes.append(f"Account {account}")
    else:
        parts = kept
        if account is not None and searchable(account) not in searchable(
            " ".join(kept)
        ):
            parts = [*kept, account]
    if transaction.additional_information:
        if parts:
            notes.insert(0, transaction.additional_information)
        else:
            parts = [transaction.additional_information]
    if not parts and notes:
        parts, notes = [notes[0]], notes[1:]
    return MerchantDetails(
        _SEPARATOR.join(parts) or "Unknown payee", ", ".join(notes) or None
    )


def _card_details(message: str, transaction: Transaction) -> MerchantDetails | None:
    extra = transaction.additional_information
    match = _CARD_WITH_CURRENCY.fullmatch(message)
    if match is not None:
        notes = [f"Card {match['card']}", match["day"]]
        if match["currency"] != transaction.transaction_amount.currency.upper():
            notes += [
                f"{match['currency']} {match['amount']}",
                f"rate {match['rate']}",
            ]
    else:
        match = _CARD_WITH_DATE.fullmatch(message)
        if match is None:
            return None
        notes = [match["day"]]
    if extra:
        notes.insert(0, extra)
    return MerchantDetails(match["shop"], ", ".join(notes))


def counterparty(transaction: Transaction) -> tuple[str | None, str | None]:
    """Return the name and account of the other side of a transaction.

    That is the receiver of an outgoing payment and the sender of an incoming
    one. The bank also names the account holder, on the opposite side.
    """
    if transaction.credit_debit_indicator == "DBIT":
        party, name = transaction.creditor, transaction.creditor_name
        account = transaction.creditor_account
    elif transaction.credit_debit_indicator == "CRDT":
        party, name = transaction.debtor, transaction.debtor_name
        account = transaction.debtor_account
    else:
        return None, None
    found = (party.name if party is not None else None) or name
    return " ".join((found or "").split()) or None, account_number(account)


def account_number(account: AccountIdentification | None) -> str | None:
    """Return the IBAN, or the national account number when there is no IBAN."""
    if account is None:
        return None
    if account.iban:
        return account.iban
    if isinstance(account.other, dict):
        identification = account.other.get("identification")
        return identification if isinstance(identification, str) else None
    identification = getattr(account.other, "identification", None)
    return identification if isinstance(identification, str) else None


def searchable(value: str) -> str:
    """Return only letters and digits, lowercased, for loose comparison."""
    return "".join(character for character in value.casefold() if character.isalnum())


def _same(first: str, second: str | None) -> bool:
    return second is not None and searchable(first) == searchable(second)
