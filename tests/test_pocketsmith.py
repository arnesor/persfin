"""Tests for the PocketSmith client and synchronization."""

import json
from datetime import date
from typing import Any

import httpx
import pytest

from persfin.schemas.schemas import Amount, Transaction
from persfin.services.pocketsmith import (
    PocketSmithClient,
    PocketSmithTransaction,
    PossibleDuplicatesError,
    plan_memo_migration,
    plan_merchant_updates,
    sync_transactions,
    transaction_identity,
)


def _transaction(**overrides: Any) -> Transaction:
    values: dict[str, Any] = {
        "transaction_id": "bank-123",
        "entry_reference": "ref-123",
        "booking_date": "2026-09-18",
        "transaction_amount": Amount(amount="12.50", currency="NOK"),
        "credit_debit_indicator": "DBIT",
        "status": "BOOK",
        "remittance_information": ["Coffee shop"],
    }
    values.update(overrides)
    return Transaction(**values)


def _client(handler: httpx.MockTransport) -> httpx.Client:
    return httpx.Client(
        base_url="https://api.pocketsmith.test/v2",
        headers={"X-Developer-Key": "test-key"},
        transport=handler,
    )


class TestPocketSmithClient:
    def test_get_account_uses_injected_authenticated_client(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/v2/transaction_accounts/42"
            assert request.headers["X-Developer-Key"] == "test-key"
            return httpx.Response(
                200,
                json={"id": 42, "number": "NO11111111111", "currency_code": "NOK"},
            )

        with _client(httpx.MockTransport(handler)) as http_client:
            account = PocketSmithClient(http_client).get_transaction_account(42)

        assert account.number == "NO11111111111"
        assert account.currency_code == "NOK"

    def test_lists_authorized_users_transaction_accounts(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path == "/v2/me":
                return httpx.Response(200, json={"id": 123})
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 42,
                        "name": "Daily account",
                        "number": "NO11111111111",
                        "currency_code": "NOK",
                    }
                ],
            )

        with _client(httpx.MockTransport(handler)) as http_client:
            accounts = PocketSmithClient(http_client).list_transaction_accounts()

        assert [request.url.path for request in requests] == [
            "/v2/me",
            "/v2/users/123/transaction_accounts",
        ]
        assert accounts[0].id == 42
        assert accounts[0].name == "Daily account"

    def test_lists_all_pages_from_link_header(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.params.get("page") == "2":
                return httpx.Response(200, json=[{"id": 2, "memo": "b"}])
            return httpx.Response(
                200,
                headers={
                    "Link": '<https://api.pocketsmith.test/v2/transaction_accounts/42/transactions?page=2>; rel="next"'
                },
                json=[
                    {
                        "id": 1,
                        "memo": "a",
                        "payee": "Coffee shop",
                        "labels": ["food", "coffee"],
                        "transaction_account": {"id": 42, "name": "Daily"},
                    }
                ],
            )

        with _client(httpx.MockTransport(handler)) as http_client:
            transactions = PocketSmithClient(http_client).list_transactions(
                42, date(2026, 9, 1), date(2026, 9, 19)
            )

        assert [transaction.id for transaction in transactions] == [1, 2]
        assert requests[0].url.params["start_date"] == "2026-09-01"
        assert requests[0].url.params["end_date"] == "2026-09-19"
        assert requests[0].url.params["per_page"] == "1000"
        first = transactions[0].model_dump(mode="json")
        assert first["payee"] == "Coffee shop"
        assert first["labels"] == ["food", "coffee"]
        assert first["transaction_account"] == {"id": 42, "name": "Daily"}

    def test_rejects_cross_origin_pagination_link(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={
                    "Link": '<https://attacker.test/transactions?page=2>; rel="next"'
                },
                json=[],
            )

        with _client(httpx.MockTransport(handler)) as http_client:
            with pytest.raises(ValueError, match="changed origin"):
                PocketSmithClient(http_client).list_transactions(42)

    def test_page_callback_preserves_records_before_later_failure(self) -> None:
        snapshots: list[list[PocketSmithTransaction]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.params.get("page") == "2":
                return httpx.Response(503, json={"error": "unavailable"})
            return httpx.Response(
                200,
                headers={
                    "Link": '<https://api.pocketsmith.test/v2/transaction_accounts/42/transactions?page=2>; rel="next"'
                },
                json=[{"id": 1, "payee": "Received first"}],
            )

        with _client(httpx.MockTransport(handler)) as http_client:
            with pytest.raises(httpx.HTTPStatusError):
                PocketSmithClient(http_client).list_transactions(
                    42, on_page=lambda records: snapshots.append(records.copy())
                )

        assert snapshots[0][0].model_dump(mode="json")["payee"] == "Received first"


class TestSyncTransactions:
    def test_maps_booked_transactions_and_reports_created_date_range(self) -> None:
        posted_payloads: list[dict[str, Any]] = []
        list_requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path.endswith("/42"):
                return httpx.Response(200, json={"id": 42, "currency_code": "NOK"})
            if request.method == "GET":
                list_requests.append(request)
                return httpx.Response(200, json=[])
            payload = json.loads(request.content)
            posted_payloads.append(payload)
            return httpx.Response(201, json={"id": 99, **payload})

        transaction = _transaction(
            additional_information="Card purchase",
            creditor_account={"other": {"identification": "95231670387"}},
        )
        older_transaction = _transaction(
            transaction_id="bank-older",
            entry_reference="ref-older",
            booking_date="2026-09-05",
            additional_information=None,
        )
        with _client(httpx.MockTransport(handler)) as http_client:
            result = sync_transactions(
                PocketSmithClient(http_client),
                account_id=42,
                account_uid="bank-account-uid",
                transactions=[transaction, older_transaction],
                start_date=date(2026, 9, 1),
                end_date=date(2026, 9, 19),
            )

        assert result.created == 2
        assert result.first_created_date == date(2026, 9, 5)
        assert result.last_created_date == date(2026, 9, 18)
        assert posted_payloads == [
            {
                "payee": "Coffee shop | 95231670387",
                "amount": -12.5,
                "date": "2026-09-18",
                "memo": "persfin:ref-123",
                "note": "Card purchase",
            },
            {
                "payee": "Coffee shop",
                "amount": -12.5,
                "date": "2026-09-05",
                "memo": "persfin:ref-older",
            },
        ]
        assert list_requests[0].url.params["start_date"] == "2026-09-01"
        assert list_requests[0].url.params["end_date"] == "2026-09-19"

    def test_skips_duplicate_pending_invalid_and_wrong_currency(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/42"):
                return httpx.Response(200, json={"id": 42, "currency_code": "NOK"})
            if request.method == "GET":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": 1,
                            "memo": "persfin:duplicate",
                        }
                    ],
                )
            raise AssertionError("No transactions should be created")

        transactions = [
            _transaction(entry_reference="duplicate"),
            _transaction(transaction_id="pending", status="PDNG"),
            _transaction(transaction_id="unknown", status=None),
            _transaction(
                transaction_id="currency",
                transaction_amount=Amount(amount="1.00", currency="EUR"),
            ),
        ]
        with _client(httpx.MockTransport(handler)) as http_client:
            result = sync_transactions(
                PocketSmithClient(http_client),
                account_id=42,
                account_uid="uid",
                transactions=transactions,
                start_date=date(2026, 9, 1),
                end_date=date(2026, 9, 19),
            )

        assert result.duplicates == 1
        assert result.pending == 1
        assert result.invalid == 2
        assert result.created == 0
        assert result.first_created_date is None
        assert result.last_created_date is None

    def test_credit_uses_debtor_as_payee(self) -> None:
        payloads: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/42"):
                return httpx.Response(200, json={"id": 42, "currency_code": "NOK"})
            if request.method == "GET":
                return httpx.Response(200, json=[])
            payload = json.loads(request.content)
            payloads.append(payload)
            return httpx.Response(201, json={"id": 1})

        transaction = _transaction(
            remittance_information=None,
            creditor_name=None,
            debtor_name="Employer",
            credit_debit_indicator="CRDT",
            transaction_amount=Amount(amount="100.00", currency="NOK"),
        )
        with _client(httpx.MockTransport(handler)) as http_client:
            sync_transactions(
                PocketSmithClient(http_client),
                42,
                "uid",
                [transaction],
                date(2026, 9, 1),
                date(2026, 9, 19),
            )

        assert payloads[0]["payee"] == "Employer"
        assert payloads[0]["amount"] == 100.0

    def test_partial_failure_can_be_retried_without_recreating_success(self) -> None:
        remote_transactions: list[dict[str, Any]] = []
        fail_second = True

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal fail_second
            if request.url.path.endswith("/42"):
                return httpx.Response(200, json={"id": 42, "currency_code": "NOK"})
            if request.method == "GET":
                return httpx.Response(200, json=remote_transactions)
            payload = json.loads(request.content)
            if payload["memo"] == "persfin:second" and fail_second:
                fail_second = False
                return httpx.Response(503, json={"error": "try later"})
            created = {"id": len(remote_transactions) + 1, **payload}
            remote_transactions.append(created)
            return httpx.Response(201, json=created)

        transactions = [
            _transaction(transaction_id="tx-1", entry_reference="first"),
            _transaction(transaction_id="tx-2", entry_reference="second"),
        ]
        with _client(httpx.MockTransport(handler)) as http_client:
            client = PocketSmithClient(http_client)
            with pytest.raises(httpx.HTTPStatusError):
                sync_transactions(
                    client,
                    42,
                    "uid",
                    transactions,
                    date(2026, 9, 1),
                    date(2026, 9, 19),
                )
            result = sync_transactions(
                client,
                42,
                "uid",
                transactions,
                date(2026, 9, 1),
                date(2026, 9, 19),
            )

        assert result.duplicates == 1
        assert result.created == 1
        assert [item["memo"] for item in remote_transactions] == [
            "persfin:first",
            "persfin:second",
        ]

    def test_identity_falls_back_to_deterministic_hash(self) -> None:
        transaction = _transaction(transaction_id=None, entry_reference=None)

        first = transaction_identity(transaction, "uid")
        second = transaction_identity(transaction, "uid")

        assert first == second
        assert first.startswith("persfin:sha256:")

    def test_counterparty_enrichment_does_not_change_fallback_identity(self) -> None:
        transaction = _transaction(transaction_id=None, entry_reference=None)
        enriched = transaction.model_copy(
            update={"creditor_account": {"other": {"identification": "95231670387"}}}
        )

        assert transaction_identity(transaction, "uid") == transaction_identity(
            enriched, "uid"
        )

    def test_fallback_identity_canonicalizes_amount_and_payee_spacing(self) -> None:
        first = _transaction(
            transaction_id=None,
            entry_reference=None,
            transaction_amount=Amount(amount="12.5", currency="nok"),
            remittance_information=["Coffee  shop"],
        )
        second = _transaction(
            transaction_id=None,
            entry_reference=None,
            transaction_amount=Amount(amount="12.50", currency="NOK"),
            remittance_information=["Coffee shop"],
        )

        assert transaction_identity(first, "uid") == transaction_identity(second, "uid")

    def test_filters_transactions_without_non_empty_transaction_id(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path.endswith("/42"):
                return httpx.Response(200, json={"id": 42, "currency_code": "NOK"})
            if request.method == "GET":
                return httpx.Response(200, json=[])
            raise AssertionError("Transactions without IDs must not be created")

        missing = _transaction(
            transaction_id=None,
            entry_reference="2026-09-18-0",
        )
        whitespace = _transaction(
            transaction_id="   ",
            entry_reference="2026-09-18-1",
        )
        with _client(httpx.MockTransport(handler)) as http_client:
            result = sync_transactions(
                PocketSmithClient(http_client),
                account_id=42,
                account_uid="uid",
                transactions=[missing, whitespace],
                start_date=date(2026, 9, 1),
                end_date=date(2026, 9, 19),
            )

        assert result.created == 0
        assert result.duplicates == 0
        assert result.missing_ids == (missing, whitespace)

    def test_does_not_report_missing_id_when_entry_reference_is_duplicate(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path.endswith("/42"):
                return httpx.Response(200, json={"id": 42, "currency_code": "NOK"})
            if request.method == "GET":
                return httpx.Response(
                    200,
                    json=[{"id": 1, "memo": "persfin:2026-09-18-0"}],
                )
            raise AssertionError("Duplicate transaction must not be created")

        transaction = _transaction(
            transaction_id=None,
            entry_reference="2026-09-18-0",
        )
        with _client(httpx.MockTransport(handler)) as http_client:
            result = sync_transactions(
                PocketSmithClient(http_client),
                account_id=42,
                account_uid="uid",
                transactions=[transaction],
                start_date=date(2026, 9, 1),
                end_date=date(2026, 9, 19),
            )

        assert result.duplicates == 1
        assert result.missing_ids == ()

    def test_new_transaction_id_after_new_consent_is_still_a_duplicate(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/42"):
                return httpx.Response(200, json={"id": 42, "currency_code": "NOK"})
            if request.method == "GET":
                return httpx.Response(200, json=[{"id": 1, "memo": "persfin:ref-123"}])
            raise AssertionError("Duplicate transaction must not be created")

        with _client(httpx.MockTransport(handler)) as http_client:
            result = sync_transactions(
                PocketSmithClient(http_client),
                42,
                "uid",
                [_transaction(transaction_id="changed-by-new-consent")],
                date(2026, 9, 1),
                date(2026, 9, 19),
            )

        assert result.duplicates == 1

    def test_does_not_upload_without_entry_reference(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/42"):
                return httpx.Response(200, json={"id": 42, "currency_code": "NOK"})
            if request.method == "GET":
                return httpx.Response(200, json=[])
            raise AssertionError("Transaction must not be created")

        transaction = _transaction(entry_reference=" ")
        with _client(httpx.MockTransport(handler)) as http_client:
            result = sync_transactions(
                PocketSmithClient(http_client),
                42,
                "uid",
                [transaction],
                date(2026, 9, 1),
                date(2026, 9, 19),
            )

        assert result.missing_ids == (transaction,)

    @pytest.mark.parametrize(
        ("rows", "stops"),
        [
            ([("persfin:outdated", -12.5)], True),
            ([("persfin:outdated", -10.0), ("persfin:outdated", -2.5)], True),
            ([("persfin:outdated", -99.0)], False),
            ([("my own note", -12.5)], False),
        ],
    )
    def test_stops_before_upload_when_ids_look_outdated(
        self, rows: list[tuple[str, float]], stops: bool
    ) -> None:
        posts: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/42"):
                return httpx.Response(200, json={"id": 42, "currency_code": "NOK"})
            if request.method == "GET":
                return httpx.Response(
                    200,
                    json=[
                        {"id": i, "memo": memo, "date": "2026-09-18", "amount": amount}
                        for i, (memo, amount) in enumerate(rows)
                    ],
                )
            posts.append(request)
            return httpx.Response(201, json={"id": 99})

        other = _transaction(
            transaction_id="t2", entry_reference="r2", booking_date="2026-09-10"
        )
        with _client(httpx.MockTransport(handler)) as http_client:
            args = (
                PocketSmithClient(http_client),
                42,
                "uid",
                [other, _transaction()],
                date(2026, 9, 1),
                date(2026, 9, 19),
            )
            if stops:
                with pytest.raises(PossibleDuplicatesError):
                    sync_transactions(*args)
            else:
                sync_transactions(*args)

        assert len(posts) == (0 if stops else 2)

    def test_shared_old_id_does_not_hide_a_new_transaction(self) -> None:
        posts: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/42"):
                return httpx.Response(200, json={"id": 42, "currency_code": "NOK"})
            if request.method == "GET":
                return httpx.Response(200, json=[{"id": 1, "memo": "persfin:same"}])
            posts.append(json.loads(request.content))
            return httpx.Response(201, json={"id": 2})

        with _client(httpx.MockTransport(handler)) as http_client:
            sync_transactions(
                PocketSmithClient(http_client),
                42,
                "uid",
                [_transaction(transaction_id="same", entry_reference="new")],
                date(2026, 9, 1),
                date(2026, 9, 19),
            )

        assert [post["memo"] for post in posts] == ["persfin:new"]


class TestMemoMigration:
    def test_plans_updates_and_reports_everything_else(self) -> None:
        transactions = [
            _transaction(transaction_id="t1", entry_reference="r1"),
            _transaction(transaction_id="t2", entry_reference="r2"),
            _transaction(transaction_id="t3", entry_reference="r3"),
        ]
        existing = [
            PocketSmithTransaction(id=1, memo="persfin:t1"),
            PocketSmithTransaction(id=2, memo="persfin:r2"),
            PocketSmithTransaction(id=3, memo="persfin:t3"),
            PocketSmithTransaction(id=4, memo="persfin:r3"),
            PocketSmithTransaction(id=5, memo="persfin:unknown"),
            PocketSmithTransaction(id=6, memo="my own note"),
            PocketSmithTransaction(id=7),
        ]

        plan = plan_memo_migration(existing, transactions)

        assert [(u.pocketsmith_id, u.old_memo, u.new_memo) for u in plan.updates] == [
            (1, "persfin:t1", "persfin:r1")
        ]
        assert plan.current == 2
        assert [(entry.transaction.id, entry.reason) for entry in plan.review] == [
            (3, "new memo is already used"),
            (5, "no matching transaction"),
        ]

    def test_update_changes_only_the_given_fields(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"id": 7})

        with _client(httpx.MockTransport(handler)) as http_client:
            PocketSmithClient(http_client).update_transaction(7, {"memo": "persfin:r1"})

        assert requests[0].method == "PUT"
        assert requests[0].url.path == "/v2/transactions/7"
        assert json.loads(requests[0].content) == {"memo": "persfin:r1"}

    def test_changed_ids_are_matched_by_date_and_amount(self) -> None:
        def item(
            item_id: int, memo: str, amount: str, payee: str
        ) -> PocketSmithTransaction:
            return PocketSmithTransaction.model_validate(
                {
                    "id": item_id,
                    "memo": memo,
                    "date": "2026-09-18",
                    "amount": float(amount),
                    "payee": payee,
                }
            )

        def bank(ref: str, amount: str, payee: str) -> Transaction:
            return _transaction(
                transaction_id=f"new-{ref}",
                entry_reference=ref,
                transaction_amount=Amount(amount=amount, currency="NOK"),
                remittance_information=[payee],
            )

        transactions = [
            bank("tea", "10.00", "Tea"),
            bank("cake", "10.00", "Cake"),
            bank("split", "30.10", "Shop"),
            bank("renamed", "5.00", "Bank name"),
            bank("extra-1", "7.00", "Bus"),
            bank("extra-2", "7.00", "Bus"),
        ]
        existing = [
            item(1, "persfin:old-cake", "-10.00", "Cake"),
            item(2, "persfin:old-tea", "-10.00", "Tea"),
            item(3, "persfin:old-split", "-20.05", "Shop"),
            item(4, "persfin:old-split", "-10.05", "Soap"),
            item(5, "persfin:old-renamed", "-5.00", "My name"),
            item(6, "persfin:old-bus", "-7.00", "Bus"),
        ]

        plan = plan_memo_migration(existing, transactions)

        assert {u.pocketsmith_id: u.new_memo for u in plan.updates} == {
            1: "persfin:cake",
            2: "persfin:tea",
            3: "persfin:split",
            4: "persfin:split",
        }
        assert plan.matched_by_content == 4
        assert [
            (entry.transaction.id, entry.reason, entry.suggested_memo)
            for entry in plan.review
        ] == [
            (5, "different merchant", "persfin:renamed"),
            (6, "number of identical transactions differs", None),
        ]

    def test_does_not_link_a_different_merchant(self) -> None:
        existing = [
            PocketSmithTransaction(
                id=1,
                memo="persfin:old",
                date="2026-09-18",
                amount=-12.5,
                payee="Bakery",
                original_payee="Bakery",
            )
        ]

        plan = plan_memo_migration(existing, [_transaction()])

        assert plan.updates == ()
        assert plan.review[0].reason == "different merchant"
        assert plan.review[0].suggested_memo == "persfin:ref-123"

    def test_pairs_identical_purchases_when_counts_agree(self) -> None:
        existing = [
            PocketSmithTransaction(
                id=number,
                memo=f"persfin:old-{number}",
                date="2026-09-18",
                amount=-12.5,
                payee="Coffee shop",
            )
            for number in (1, 2)
        ]
        transactions = [
            _transaction(transaction_id=f"new-{ref}", entry_reference=ref)
            for ref in ("a", "b")
        ]

        plan = plan_memo_migration(existing, transactions)

        assert {update.new_memo for update in plan.updates} == {
            "persfin:a",
            "persfin:b",
        }

    def test_shared_old_id_is_left_for_review(self) -> None:
        transactions = [
            _transaction(transaction_id="same", entry_reference=ref)
            for ref in ("a", "b")
        ]

        plan = plan_memo_migration(
            [PocketSmithTransaction(id=1, memo="persfin:same")], transactions
        )

        assert plan.updates == ()
        assert plan.review[0].reason == "old ID shared by 2 bank transactions"


class TestMerchantUpdates:
    def test_plans_only_unedited_merchants_and_empty_notes(self) -> None:
        transactions = [
            _transaction(
                entry_reference=ref,
                remittance_information=["22.12 SHOP TOWN"],
            )
            for ref in ("a", "b", "c", "d")
        ]

        def item(
            item_id: int, ref: str, payee: str, note: str | None = None
        ) -> PocketSmithTransaction:
            return PocketSmithTransaction(
                id=item_id,
                memo=f"persfin:{ref}",
                payee=payee,
                original_payee="22.12 SHOP TOWN",
                note=note,
            )

        existing = [
            item(1, "a", "22.12 SHOP TOWN"),
            item(2, "b", "22.12 SHOP TOWN", note="Mine"),
            item(3, "c", "My shop"),
            item(4, "d", "SHOP TOWN"),
            item(5, "gone", "22.12 SHOP TOWN"),
            PocketSmithTransaction(id=6, payee="Manual"),
        ]

        plan = plan_merchant_updates(existing, transactions)

        assert [
            (u.pocketsmith_id, u.new_merchant, u.new_note) for u in plan.updates
        ] == [
            (1, "SHOP TOWN", "22.12"),
            (2, "SHOP TOWN", None),
        ]
        assert (plan.renamed, plan.current, plan.unmatched) == (1, 1, 1)
