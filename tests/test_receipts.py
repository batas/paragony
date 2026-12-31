from __future__ import annotations

import asyncio
import time
from pathlib import Path

from app.config import Settings
from app.receipts import (
    ReceiptService,
    normalize_biedronka_receipt,
    normalize_lidl_receipt,
)
from app.store import ReceiptRow, Session, Store


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path,
        app_password="x",
        public_url="http://testserver",
        cookie_secure="0",
        telegram_bot_token="",
        telegram_allowed_chat_ids=(),
        novnc_dir=str(tmp_path / "missing"),
    )


def test_normalize_lidl_receipt():
    detail = {
        "id": "T1",
        "date": "2026-07-31T18:12:00",
        "store": {"name": "Lidl Testowa 1"},
        "totalAmount": 49.80,
        "totalDiscount": 0.44,
        "itemsLine": [
            {
                "name": "Bułka kajzerka",
                "currentUnitPrice": "0,34",
                "quantity": "4",
                "originalAmount": "1,36",
                "taxGroupName": "C",
                "codeInput": "12345678",
                "discounts": [{"description": "Lidl Plus kupon", "amount": "0,44"}],
            },
            {
                "name": "Mleko",
                "currentUnitPrice": "3,99",
                "quantity": "1",
                "originalAmount": "3,99",
                "taxGroupName": "C",
                "codeInput": "87654321",
                "discounts": [],
            },
        ],
    }
    receipt = normalize_lidl_receipt(detail)
    assert receipt["provider"] == "lidl"
    assert receipt["id"] == "T1"
    assert receipt["total"] == 49.80
    assert receipt["items"][0]["discount"] == 0.44
    assert receipt["items"][0]["total_paid"] == 0.92
    assert receipt["items"][1]["total_paid"] == 3.99
    assert "RAZEM: 49,80 PLN" in receipt["text"]


def test_normalize_biedronka_e_receipt():
    tx = {
        "id": "2608299020137101",
        "date": "2026-08-29T11:24:00",
        "store_name": "Biedronka Test",
        "receipt_num": "R1",
        "total_price": 33.96,
        "is_e_receipt_available": True,
    }
    payload = {
        "lines": [
            {"headerLine": {"date": "2026-08-29", "time": "11:24", "cashier": "Jan"}},
            {
                "sellLine": {
                    "name": "PapierQueen8rolek",
                    "vatId": "A",
                    "price": 849,
                    "total": 5094,
                    "quantity": "6",
                    "isStorno": False,
                    "unit": "szt",
                    "ptu": "A",
                    "ean": "5900000000000",
                }
            },
            {
                "discountLine": {
                    "base": 5094,
                    "value": 1698,
                    "isDiscount": True,
                    "isPercent": False,
                    "vatId": "A",
                    "name": "Promocja",
                }
            },
            {"paymentLine": {"type": "card", "value": 3396}},
            {"sumInCurrency": {"fiscalTotal": 3396, "totalWithPacks": 3396, "currency": "PLN"}},
        ]
    }
    receipt = normalize_biedronka_receipt(tx, payload)
    assert receipt["provider"] == "biedronka"
    assert receipt["total"] == 33.96
    assert receipt["discount_total"] == 16.98
    assert receipt["items"][0]["unit_price"] == 8.49
    assert receipt["items"][0]["total"] == 50.94
    assert receipt["items"][0]["total_paid"] == 33.96
    assert receipt["payments"][0]["type"] == "card"
    assert "RAZEM: 33,96 PLN" in receipt["text"]


def test_receipt_store_pending_and_delivered(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite3")
    row = ReceiptRow(
        provider="lidl",
        receipt_id="1",
        payload={"id": "1", "total": 10.0},
        receipt_date="2026-01-01",
        total=10.0,
        currency="PLN",
    )
    assert store.insert_receipt(row) is True
    assert store.insert_receipt(row) is False
    assert store.count_receipts("lidl") == 1
    assert len(store.pending_deliveries("lidl")) == 1
    store.mark_receipt_delivery_failed("lidl", "1", "HTTP 500")
    pending = store.pending_deliveries("lidl")[0]
    assert pending.delivery_attempts == 1
    assert pending.delivery_error == "HTTP 500"
    store.mark_receipt_delivered("lidl", "1")
    assert store.count_pending_deliveries("lidl") == 0


class FakeProvider:
    key = "lidl"
    title = "Lidl Plus"

    def __init__(self) -> None:
        self.details_calls = 0

    async def list_receipts(self, tokens, http, page):
        if page > 1:
            return {"tickets": [], "totalCount": 2, "size": 20}
        return {
            "tickets": [{"id": "A", "date": "2026-01-02"}, {"id": "B", "date": "2026-01-01"}],
            "totalCount": 2,
            "size": 20,
        }

    async def receipt_details(self, tokens, http, receipt_id):
        self.details_calls += 1
        return {
            "id": receipt_id,
            "date": "2026-01-02T10:00:00",
            "totalAmount": 5.0,
            "itemsLine": [{"name": "Chleb", "quantity": "1", "originalAmount": "5,00"}],
        }


class FakeManager:
    def __init__(self, provider) -> None:
        self.providers = {provider.key: provider}
        self.calls = 0

    def provider_key(self, key):
        if key not in self.providers:
            raise KeyError(key)
        return key

    async def call_provider_api(self, key, operation):
        self.calls += 1
        return await operation(self.providers[key], {"access_token": "x"}, None)


def test_sync_backfill_and_defaults(tmp_path: Path):
    settings = _settings(tmp_path)
    store = Store(tmp_path / "db.sqlite3")
    store.upsert(Session(provider="lidl", tokens={"access_token": "x"}))
    provider = FakeProvider()
    manager = FakeManager(provider)
    service = ReceiptService(settings, store, manager)  # type: ignore[arg-type]

    first = asyncio.run(service.sync_provider("lidl", trigger="test"))
    assert first["ok"] is True
    assert first["new"] == 2
    assert store.count_receipts("lidl") == 2
    state = store.get_sync_state("lidl")
    assert state.initial_sync_done is True
    assert state.last_success_at is not None

    second = asyncio.run(service.sync_provider("lidl", trigger="test"))
    assert second["ok"] is True
    assert second["new"] == 0
    assert provider.details_calls == 2


def test_normalize_biedronka_app_e_receipt_body_format():
    tx = {
        "id": "2612301888153251",
        "date": "2026-12-30T18:09:18Z",
        "store_name": "ul. Warszawska 291, 05-082 Stare Babice",
        "receipt_num": "1888",
        "total_price": 85.56,
        "is_e_receipt_available": True,
    }
    payload = {
        "body": [
            {"sellLine": {"name": "SamochHotWheels1PK       A", "vatId": "A", "price": 799, "total": 1598, "quantity": "2", "isStorno": False}},
            {"discountLine": {"base": 1598, "value": 802, "isDiscount": True, "isPercent": False, "vatId": "A"}},
            {"sellLine": {"name": "SerekAlmetJogurt150g     C", "vatId": "C", "price": 649, "total": 1947, "quantity": "3", "isStorno": False}},
            {"discountLine": {"base": 1947, "value": 974, "isDiscount": True, "isPercent": False, "vatId": "C"}},
            {"discountSummary": {"discounts": 1776}},
            {"sumInCurrency": {"fiscalTotal": 2733, "totalWithPacks": 2733, "currency": "PLN"}},
            {"payment": {"type": "2", "amount": 2733, "name": "DEBIT MASTERCARD", "currency": "PLN"}},
        ],
        "header": [{"headerData": {"date": "2026-12-30T18:09:17.000Z"}}],
        "sign": "x",
    }
    receipt = normalize_biedronka_receipt(tx, payload)
    assert receipt["items_count"] == 2
    assert receipt["total"] == 27.33
    assert receipt["discount_total"] == 17.76
    assert receipt["items"][0]["total_paid"] == 7.96
    assert receipt["items"][1]["total_paid"] == 9.73
    assert receipt["payments"][0]["name"] == "DEBIT MASTERCARD"
