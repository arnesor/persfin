"""Tests for the merchant text and note sent to PocketSmith."""

from typing import Any

import pytest

from persfin.schemas.schemas import Transaction
from persfin.services.merchant import merchant_details


def _transaction(**overrides: Any) -> Transaction:
    values: dict[str, Any] = {
        "transaction_amount": {"amount": "10.00", "currency": "NOK"},
        "credit_debit_indicator": "DBIT",
        "status": "BOOK",
    }
    return Transaction.model_validate(values | overrides)


def _side(name: str | None, number: str) -> tuple[dict[str, Any], dict[str, Any]]:
    return {"name": name}, {"other": {"identification": number, "scheme_name": "BBAN"}}


def _transfer(
    direction: str,
    messages: list[str],
    *,
    name: str | None = "POWER AS",
    reference: str | None = None,
) -> Transaction:
    other, other_account = _side(name, "11112222333")
    me, my_account = _side("Account Owner", "99998888777")
    outgoing = direction == "DBIT"
    return _transaction(
        credit_debit_indicator=direction,
        creditor=other if outgoing else me,
        creditor_account=other_account if outgoing else my_account,
        debtor=me if outgoing else other,
        debtor_account=my_account if outgoing else other_account,
        remittance_information=messages,
        reference_number=reference,
    )


@pytest.mark.parametrize("direction", ["DBIT", "CRDT"])
def test_uses_name_of_the_other_party(direction: str) -> None:
    details = merchant_details(_transfer(direction, []))

    assert details == ("POWER AS", "Account 11112222333")


@pytest.mark.parametrize(
    ("messages", "reference", "merchant", "note"),
    [
        (["123456"], "123456", "POWER AS", "Ref 123456, Account 11112222333"),
        (["0437632"], None, "POWER AS", "Ref 0437632, Account 11112222333"),
        (
            ["123456", "Newspaper"],
            "123456",
            "POWER AS | Newspaper",
            "Ref 123456, Account 11112222333",
        ),
        (["123456", "Power AS"], "123456", "POWER AS", None),
        (
            ["Til: POWER AS Betalt: 15.10.26"],
            None,
            "POWER AS",
            "Paid 15.10.26, Account 11112222333",
        ),
        (["Faktura 10113"], None, "POWER AS | Faktura 10113", None),
    ],
)
def test_keeps_messages_and_moves_references_to_the_note(
    messages: list[str], reference: str | None, merchant: str, note: str | None
) -> None:
    details = merchant_details(_transfer("DBIT", messages, reference=reference))

    assert details.merchant == merchant
    if note is not None:
        assert details.note == note


@pytest.mark.parametrize(
    ("messages", "merchant"),
    [
        (["Nedbetaling lån"], "Nedbetaling lån | 11112222333"),
        ([], "11112222333"),
        (["Til: 1111.22.22333 Betalt: 14.10.26"], "11112222333"),
        (["Til :11112222333"], "Til :11112222333"),
    ],
)
def test_keeps_account_when_the_name_is_missing(
    messages: list[str], merchant: str
) -> None:
    transaction = _transfer("DBIT", messages, name=None)

    assert merchant_details(transaction).merchant == merchant


@pytest.mark.parametrize(
    ("message", "merchant", "note"),
    [
        (
            "*1234 01.02 SEK 100.00 SHOP NAME Kurs: 0.9500",
            "SHOP NAME",
            "Card *1234, 01.02, SEK 100.00, rate 0.9500",
        ),
        (
            "*1234 18.12 NOK 72.00 Vipps*Cafe Kurs: 1.0000",
            "Vipps*Cafe",
            "Card *1234, 18.12",
        ),
        ("22.12 EXTRA TOWN  MAIN ST  TOWN", "EXTRA TOWN MAIN ST TOWN", "22.12"),
        ("Unusual card text", "Unusual card text", None),
    ],
)
def test_card_purchase_shows_only_the_shop(
    message: str, merchant: str, note: str | None
) -> None:
    transaction = _transaction(remittance_information=[message])

    assert merchant_details(transaction) == (merchant, note)


def test_falls_back_to_additional_information_and_then_unknown() -> None:
    assert merchant_details(_transaction(additional_information="Fee")) == ("Fee", None)
    assert merchant_details(_transaction()) == ("Unknown payee", None)


def test_reference_is_used_when_nothing_else_is_known() -> None:
    transaction = _transaction(remittance_information=["123456"])

    assert merchant_details(transaction) == ("Ref 123456", None)
