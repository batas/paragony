"""Receipt downloading, normalization, local SQLite state and n8n webhook delivery."""

from __future__ import annotations

import asyncio
import html as html_lib
import logging
import re
import time
from typing import Any

import httpx

from .config import Settings
from .manager import SessionManager
from .providers.base import AuthError, ProviderError
from .store import ReceiptRow, Store, SyncState

logger = logging.getLogger(__name__)

_EVENT = "receipt.created"


# --------------------------------------------------------------------- utils


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).replace(",", ".").replace(" ", "").replace("zł", "").replace("PLN", "")
    try:
        return float(text)
    except ValueError:
        return None


def _round(value: float | None) -> float | None:
    return round(value, 2) if value is not None else None


def _grosze(value: Any) -> float | None:
    number = _to_float(value)
    return round(number / 100.0, 2) if number is not None else None


def _qty(value: Any) -> float:
    number = _to_float(value)
    return number if number is not None and number > 0 else 1.0


def _clean_text(value: Any) -> str | None:
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text or None


def _format_money(value: float | None, currency: str = "PLN") -> str:
    if value is None:
        return "—"
    return f"{value:.2f}".replace(".", ",") + f" {currency}"


def _format_qty(value: float) -> str:
    if value == int(value):
        return str(int(value))
    return f"{value:.3f}".rstrip("0").rstrip(".").replace(".", ",")


def _parse_lidl_html_items(html: str) -> list[dict]:
    """Best-effort parse of older Lidl receipts available only as htmlPrintedReceipt."""
    items: list[dict] = []
    current: dict | None = None
    spans = re.findall(r"<span\b([^>]*)>(.*?)</span>", html or "", flags=re.IGNORECASE | re.DOTALL)
    attr_re = re.compile(r'([\w-]+)\s*=\s*"([^"]*)"')

    def attrs_of(raw: str) -> dict[str, str]:
        return {key.lower(): value for key, value in attr_re.findall(raw)}

    for raw_attrs, inner in spans:
        attrs = attrs_of(raw_attrs)
        classes = attrs.get("class", "").split()
        text = _clean_text(html_lib.unescape(re.sub(r"<[^>]+>", " ", inner))) or ""
        if "discount" in classes and current is not None:
            match = re.search(r"-\s*(\d+[.,]\d{2})\s*$", text)
            if match:
                amount = abs(_to_float(match.group(1)) or 0.0)
                description = text[: match.start()].strip() or "Lidl Plus"
                current["discounts"].append({"description": description, "amount": round(amount, 2)})
            continue
        if "article" not in classes:
            continue
        description = _clean_text(attrs.get("data-art-description"))
        if not description:
            continue
        # Skip the second line of a product (quantity * price total tax).
        if re.search(r"[\d.,]+\s*(?:kg|g|szt\.?)?\s*[*x]\s*[\d.,]+", text, re.IGNORECASE):
            continue
        qty = _qty(attrs.get("data-art-quantity"))
        unit_price = _to_float(attrs.get("data-unit-price"))
        original = _round((unit_price or 0.0) * qty) or 0.0
        current = {
            "name": description,
            "quantity": qty,
            "unit": None,
            "unit_price": _round(unit_price),
            "total": original,
            "discount": 0.0,
            "total_paid": original,
            "ean": _clean_text(attrs.get("data-art-id")),
            "vat": _clean_text(attrs.get("data-tax-type")),
            "discounts": [],
        }
        items.append(current)
    for item in items:
        discount = round(sum(abs(d.get("amount") or 0.0) for d in item["discounts"]), 2)
        item["discount"] = discount
        item["total_paid"] = _round(max((item["total"] or 0.0) - discount, 0.0))
    return items


# -------------------------------------------------------------- normalizers


def _receipt_text(receipt: dict) -> str:
    currency = receipt.get("currency") or "PLN"
    lines = [f"{receipt.get('provider_name', receipt.get('provider', 'Paragon'))}"]
    if receipt.get("store"):
        lines.append(f"Sklep: {receipt['store']}")
    if receipt.get("date"):
        lines.append(f"Data: {receipt['date']}")
    if receipt.get("receipt_number"):
        lines.append(f"Numer: {receipt['receipt_number']}")
    lines.append("")
    items = receipt.get("items") or []
    if items:
        for item in items:
            qty = _qty(item.get("quantity"))
            unit = item.get("unit") or "szt."
            name = item.get("name") or "Pozycja"
            line = f"- {name}: {_format_qty(qty)} {unit}"
            if item.get("unit_price") is not None:
                line += f" × {_format_money(item['unit_price'], currency)}"
            if item.get("discount"):
                line += f" (rabat {_format_money(item['discount'], currency)})"
            if item.get("total_paid") is not None:
                line += f" = {_format_money(item['total_paid'], currency)}"
            lines.append(line)
    else:
        lines.append("(brak pozycji — paragon tylko w formie surowej)")
    lines.append("")
    if receipt.get("discount_total"):
        lines.append(f"Rabaty razem: {_format_money(receipt['discount_total'], currency)}")
    lines.append(f"RAZEM: {_format_money(receipt.get('total'), currency)}")
    return "\n".join(lines)


def normalize_lidl_receipt(detail: dict, summary: dict | None = None) -> dict:
    summary = summary or {}
    receipt_id = str(detail.get("id") or summary.get("id") or "")
    items_in = detail.get("itemsLine")
    items: list[dict] = []
    if isinstance(items_in, list) and items_in:
        for raw in items_in:
            if not isinstance(raw, dict):
                continue
            name = _clean_text(raw.get("name")) or "Pozycja"
            qty = _qty(raw.get("quantity"))
            unit_price = _round(_to_float(raw.get("currentUnitPrice")))
            original = _to_float(raw.get("originalAmount"))
            if original is None and unit_price is not None:
                original = unit_price * qty
            original = _round(original) or 0.0
            discounts_raw = raw.get("discounts") if isinstance(raw.get("discounts"), list) else []
            discounts = []
            for discount in discounts_raw:
                if not isinstance(discount, dict):
                    continue
                amount = abs(_to_float(discount.get("amount")) or 0.0)
                discounts.append(
                    {
                        "description": _clean_text(discount.get("description")) or "Rabat",
                        "amount": round(amount, 2),
                    }
                )
            discount_total = round(sum(d["amount"] for d in discounts), 2)
            items.append(
                {
                    "name": name,
                    "quantity": qty,
                    "unit": _clean_text(raw.get("unit")),
                    "unit_price": unit_price,
                    "total": original,
                    "discount": discount_total,
                    "total_paid": _round(max(original - discount_total, 0.0)),
                    "ean": _clean_text(raw.get("codeInput")),
                    "vat": _clean_text(raw.get("taxGroupName")),
                    "discounts": discounts,
                }
            )
    elif isinstance(detail.get("htmlPrintedReceipt"), str):
        items = _parse_lidl_html_items(detail["htmlPrintedReceipt"])

    total = _round(_to_float(detail.get("totalAmount")))
    if total is None and summary.get("totalAmount") is not None:
        total = _round(_to_float(summary.get("totalAmount")))
    if total is None:
        total = _round(sum((item.get("total_paid") or 0.0) for item in items)) or 0.0
    discount_total = abs(_to_float(detail.get("totalDiscount")) or 0.0)
    if not discount_total:
        discount_total = sum(item.get("discount") or 0.0 for item in items)
    discount_total = round(discount_total, 2)

    store_obj = detail.get("store") or summary.get("store")
    store_name = None
    if isinstance(store_obj, dict):
        store_name = _clean_text(store_obj.get("name") or store_obj.get("city"))
    elif store_obj:
        store_name = _clean_text(store_obj)
    coupons = []
    for coupon in detail.get("couponsUsed") or detail.get("coupons") or []:
        if isinstance(coupon, dict):
            title = _clean_text(coupon.get("couponTitle") or coupon.get("title") or coupon.get("name"))
            if title:
                coupons.append(title)
        elif isinstance(coupon, str):
            coupons.append(coupon)

    date = detail.get("date") or detail.get("dateTime") or summary.get("date")
    receipt_number = (
        detail.get("ticketNumber")
        or detail.get("receiptNumber")
        or detail.get("receiptNo")
        or detail.get("number")
        or summary.get("ticketNumber")
    )
    receipt = {
        "provider": "lidl",
        "provider_name": "Lidl Plus",
        "id": receipt_id,
        "date": date,
        "store": store_name,
        "receipt_number": _clean_text(receipt_number),
        "currency": "PLN",
        "total": total,
        "discount_total": discount_total,
        "items_count": len(items),
        "items": items,
        "coupons": coupons,
        "source": "lidl_api_v3" if items_in else ("lidl_html" if items else "lidl_details"),
    }
    receipt["text"] = _receipt_text(receipt)
    return receipt


def _extract_biedronka_lines(payload: Any) -> list[dict]:
    if isinstance(payload, list):
        if any(isinstance(x, dict) and any(k in x for k in ("sellLine", "discountLine", "paymentLine", "headerLine", "sumInCurrency")) for x in payload):
            return [x for x in payload if isinstance(x, dict)]
        return []
    if not isinstance(payload, dict):
        return []
    for key in ("lines", "receiptLines", "body"):
        value = payload.get(key)
        if isinstance(value, list):
            return [x for x in value if isinstance(x, dict)]
    for key in ("receipt", "data", "payload", "json"):
        nested = payload.get(key)
        if nested is not None:
            found = _extract_biedronka_lines(nested)
            if found:
                return found
    return []


def normalize_biedronka_receipt(
    summary: dict, payload: Any, *, source: str = "biedronka_e_receipt"
) -> dict:
    receipt_id = str(summary.get("id") or (payload.get("id") if isinstance(payload, dict) else "") or "")
    lines = _extract_biedronka_lines(payload)
    items: list[dict] = []
    discounts: list[dict] = []
    payments: list[dict] = []
    header: dict = {}
    sum_in_currency: dict = {}
    current_item: dict | None = None

    for line in lines:
        if not isinstance(line, dict):
            continue
        sell = line.get("sellLine")
        if isinstance(sell, dict):
            qty = _qty(sell.get("quantity"))
            unit_price = _grosze(sell.get("price"))
            total = _grosze(sell.get("total"))
            if total is None and unit_price is not None:
                total = _round(unit_price * qty) or 0.0
            item = {
                "name": _clean_text(sell.get("name")) or "Pozycja",
                "quantity": qty,
                "unit": _clean_text(sell.get("unit")),
                "unit_price": unit_price,
                "total": total or 0.0,
                "discount": 0.0,
                "total_paid": total or 0.0,
                "ean": _clean_text(sell.get("ean")),
                "vat": _clean_text(sell.get("vatId") or sell.get("ptu")),
                "discounts": [],
            }
            items.append(item)
            current_item = item
            continue
        discount = line.get("discountLine")
        if isinstance(discount, dict):
            value = abs(_grosze(discount.get("value")) or 0.0)
            entry = {
                "description": _clean_text(discount.get("name")) or "Promocja",
                "amount": round(value, 2),
                "is_percent": bool(discount.get("isPercent")),
            }
            discounts.append(entry)
            if current_item is not None:
                current_item["discounts"].append(entry)
                current_item["discount"] = round(current_item["discount"] + value, 2)
            continue
        payment = line.get("paymentLine") or line.get("payment")
        if isinstance(payment, dict):
            payments.append(
                {
                    "type": _clean_text(payment.get("type")) or "unknown",
                    "name": _clean_text(payment.get("name")),
                    "amount": _grosze(payment.get("value") if payment.get("value") is not None else payment.get("amount")),
                }
            )
            continue
        summary_line = line.get("sumInCurrency")
        if isinstance(summary_line, dict):
            sum_in_currency = summary_line
            continue
        header_line = line.get("headerLine")
        if isinstance(header_line, dict):
            header = header_line
            continue

    # Fallback: transaction details from the app API (no fiscal lines).
    if not items and isinstance(payload, dict):
        raw_items = payload.get("items")
        if isinstance(raw_items, list):
            for raw in raw_items:
                if not isinstance(raw, dict):
                    continue
                qty = _qty(raw.get("quantity"))
                unit_price = _to_float(raw.get("unit_price") if raw.get("unit_price") is not None else raw.get("price"))
                total = _to_float(raw.get("total_price") if raw.get("total_price") is not None else raw.get("total"))
                if total is None and unit_price is not None:
                    total = unit_price * qty
                items.append(
                    {
                        "name": _clean_text(raw.get("name")) or "Pozycja",
                        "quantity": qty,
                        "unit": _clean_text(raw.get("unit")),
                        "unit_price": _round(unit_price),
                        "total": _round(total) or 0.0,
                        "discount": 0.0,
                        "total_paid": _round(total) or 0.0,
                        "ean": _clean_text(raw.get("ean") or raw.get("barcode")),
                        "vat": _clean_text(raw.get("vat") or raw.get("vatId")),
                        "discounts": [],
                    }
                )

    for item in items:
        item["discount"] = round(item.get("discount") or 0.0, 2)
        item["total_paid"] = _round(max((item.get("total") or 0.0) - item["discount"], 0.0))

    payload_dict = payload if isinstance(payload, dict) else {}
    total = _grosze(sum_in_currency.get("fiscalTotal")) if sum_in_currency else None
    if total is None:
        total = _to_float(payload_dict.get("total_price"))
    if total is None:
        total = _to_float(summary.get("total_price"))
    if total is None:
        total = _round(sum(item.get("total_paid") or 0.0 for item in items)) or 0.0
    total = _round(total)

    discount_total = round(sum(d.get("amount") or 0.0 for d in discounts), 2)
    date = (
        summary.get("date")
        or payload_dict.get("date")
        or (
            f"{header.get('date')}T{header.get('time')}"
            if header.get("date") and header.get("time")
            else header.get("date")
        )
    )
    receipt = {
        "provider": "biedronka",
        "provider_name": "Moja Biedronka",
        "id": receipt_id,
        "date": date,
        "store": _clean_text(summary.get("store_name") or payload_dict.get("store_name")),
        "receipt_number": _clean_text(
            summary.get("receipt_num") or payload_dict.get("receipt_num")
        ),
        "currency": _clean_text(sum_in_currency.get("currency")) or "PLN",
        "total": total,
        "discount_total": discount_total,
        "items_count": len(items),
        "items": items,
        "discounts": discounts,
        "payments": payments,
        "source": source,
    }
    receipt["text"] = _receipt_text(receipt)
    return receipt


# ------------------------------------------------------------------- service


class ReceiptService:
    def __init__(self, settings: Settings, store: Store, manager: SessionManager) -> None:
        self.settings = settings
        self.store = store
        self.manager = manager
        self._locks = {key: asyncio.Lock() for key in manager.providers}
        self._scheduler_task: asyncio.Task | None = None
        self._closing = False
        self._webhook_http: httpx.AsyncClient | None = None
        self._last_delivery_retry = 0.0

    async def start(self) -> None:
        self._webhook_http = httpx.AsyncClient(timeout=httpx.Timeout(25.0, connect=10.0))
        self._repair_biedronka_receipts()
        if self.settings.receipt_sync_enabled:
            self._scheduler_task = asyncio.create_task(self._scheduler_loop(), name="receipt-sync")

    def _repair_biedronka_receipts(self) -> None:
        """Re-normalize older e-receipt payloads after parser improvements."""
        try:
            rows = self.store.list_receipts(provider="biedronka", limit=10000)
            for row in rows:
                payload = row.payload or {}
                if payload.get("source") != "biedronka_e_receipt" or payload.get("items_count"):
                    continue
                if row.raw is None:
                    continue
                summary = {
                    "id": row.receipt_id,
                    "date": row.receipt_date,
                    "total_price": row.total,
                }
                normalized = normalize_biedronka_receipt(summary, row.raw, source="biedronka_e_receipt")
                if normalized.get("items_count"):
                    self.store.update_receipt_payload(
                        "biedronka",
                        row.receipt_id,
                        normalized,
                        receipt_date=_clean_text(normalized.get("date")),
                        total=_to_float(normalized.get("total")),
                        currency=_clean_text(normalized.get("currency")),
                    )
                    logger.info("Re-normalized Biedronka receipt %s", row.receipt_id)
        except Exception:
            logger.exception("Biedronka receipt repair failed")

    async def stop(self) -> None:
        self._closing = True
        if self._scheduler_task:
            self._scheduler_task.cancel()
            try:
                await self._scheduler_task
            except (asyncio.CancelledError, Exception):
                pass
        if self._webhook_http:
            await self._webhook_http.aclose()

    # -------------------------------------------------------------- status

    def status(self) -> dict:
        providers = {}
        for key, provider in self.manager.providers.items():
            state = self.store.get_sync_state(key)
            providers[key] = {
                "key": key,
                "title": provider.title,
                "count": self.store.count_receipts(key),
                "pending_delivery": self.store.count_pending_deliveries(key),
                "last_attempt_at": state.last_attempt_at,
                "last_success_at": state.last_success_at,
                "last_error": state.last_error,
                "last_new_count": state.last_new_count,
                "initial_sync_done": state.initial_sync_done,
                "interval_hours": self.settings.receipt_sync_interval_hours,
                "webhook_configured": bool(self.settings.n8n_webhook_url),
            }
        return {
            "providers": providers,
            "total": self.store.count_receipts(),
            "pending_delivery": self.store.count_pending_deliveries(),
            "webhook_configured": bool(self.settings.n8n_webhook_url),
            "interval_hours": self.settings.receipt_sync_interval_hours,
            "backfill_limit": self.settings.receipt_backfill_limit,
        }

    def status_text(self) -> str:
        data = self.status()
        lines = ["Paragony:"]
        for key, item in data["providers"].items():
            line = f"• {item['title']}: {item['count']} zapisanych"
            if item.get("pending_delivery") and data["webhook_configured"]:
                line += f", {item['pending_delivery']} do wysłania"
            lines.append(line)
            if item.get("last_error"):
                lines.append(f"  błąd: {item['last_error']}")
        lines.append(f"Webhook n8n: {'ustawiony' if data['webhook_configured'] else 'nie ustawiony'}")
        return "\n".join(lines)

    # --------------------------------------------------------------- sync

    async def sync_all(self, trigger: str = "manual") -> dict:
        results = {}
        for key in self.manager.providers:
            results[key] = await self.sync_provider(key, trigger=trigger)
        return {"ok": all(r.get("ok") for r in results.values()), "results": results}

    async def sync_provider(self, key: str, trigger: str = "manual") -> dict:
        provider = self.manager.providers[self.manager.provider_key(key)]
        async with self._locks[key]:
            state = self.store.get_sync_state(key)
            now = time.time()
            session = self.store.get(key)
            if session is None or not session.tokens:
                state.last_error = "Brak aktywnej sesji — zaloguj się najpierw."
                self.store.save_sync_state(state)
                return {"ok": False, "provider": key, "title": provider.title, "error": state.last_error, "new": 0}
            if session.status == "needs_login":
                state.last_error = "Sesja wygasła — zaloguj się ponownie."
                self.store.save_sync_state(state)
                return {"ok": False, "provider": key, "title": provider.title, "error": state.last_error, "new": 0}
            state.last_attempt_at = now

            initial = not state.initial_sync_done
            target = (
                self.settings.receipt_backfill_limit
                if initial
                else self.settings.receipt_max_per_sync
            )
            target = max(1, int(target))
            existing = self.store.existing_receipt_ids(key)
            new_count = 0
            errors: list[str] = []
            try:
                candidates = await self._list_candidates(key, existing, target)
                for summary in candidates:
                    receipt_id = str(summary.get("id") or "")
                    if not receipt_id or receipt_id in existing:
                        continue
                    try:
                        payload, raw = await self._fetch_receipt(key, summary)
                    except (ProviderError,) as exc:
                        errors.append(f"{receipt_id}: {exc}")
                        continue
                    row = ReceiptRow(
                        provider=key,
                        receipt_id=receipt_id,
                        payload=payload,
                        raw=raw,
                        receipt_date=_clean_text(payload.get("date")),
                        total=_to_float(payload.get("total")),
                        currency=_clean_text(payload.get("currency")) or "PLN",
                        fetched_at=time.time(),
                    )
                    if self.store.insert_receipt(row):
                        new_count += 1
                        existing.add(receipt_id)
                state.last_success_at = time.time()
                state.last_new_count = new_count
                state.initial_sync_done = True
                state.last_error = "; ".join(errors) if errors else None
                self.store.save_sync_state(state)
                delivery = await self.deliver_pending(key)
                logger.info(
                    "Receipt sync %s (%s): %s new, %s candidates, delivery=%s",
                    key, trigger, new_count, len(candidates), delivery,
                )
                return {
                    "ok": True,
                    "provider": key,
                    "title": provider.title,
                    "new": new_count,
                    "candidates": len(candidates),
                    "delivery": delivery,
                    "warning": state.last_error,
                    "trigger": trigger,
                }
            except AuthError as exc:
                state.last_error = str(exc)
                self.store.save_sync_state(state)
                return {
                    "ok": False,
                    "provider": key,
                    "title": provider.title,
                    "error": str(exc),
                    "new": new_count,
                    "trigger": trigger,
                }
            except ProviderError as exc:
                state.last_error = str(exc)
                self.store.save_sync_state(state)
                return {
                    "ok": False,
                    "provider": key,
                    "title": provider.title,
                    "error": str(exc),
                    "new": new_count,
                    "trigger": trigger,
                }

    async def _list_candidates(self, key: str, existing: set[str], target: int) -> list[dict]:
        if key == "lidl":
            return await self._list_lidl_candidates(existing, target)
        if key == "biedronka":
            return await self._list_biedronka_candidates(existing, target)
        return []

    async def _list_lidl_candidates(self, existing: set[str], target: int) -> list[dict]:
        candidates: list[dict] = []
        seen: set[str] = set()
        page = 1
        max_pages = 20
        while len(candidates) < target and page <= max_pages:
            payload = await self.manager.call_provider_api(
                "lidl", lambda provider, tokens, http: provider.list_receipts(tokens, http, page)
            )
            tickets = payload.get("tickets") if isinstance(payload, dict) else None
            if not isinstance(tickets, list) or not tickets:
                break
            for ticket in tickets:
                if not isinstance(ticket, dict):
                    continue
                ticket_id = ticket.get("id")
                if ticket_id is None:
                    continue
                ticket_id_str = str(ticket_id)
                if ticket_id_str in existing or ticket_id_str in seen:
                    continue
                seen.add(ticket_id_str)
                candidates.append(ticket)
                if len(candidates) >= target:
                    break
            total = payload.get("totalCount")
            size = payload.get("size") or len(tickets)
            if isinstance(total, int) and size and page * size >= total:
                break
            page += 1
        return candidates

    async def _list_biedronka_candidates(self, existing: set[str], target: int) -> list[dict]:
        candidates: list[dict] = []
        seen: set[str] = set()
        page = 1
        max_pages = 20
        while len(candidates) < target and page <= max_pages:
            payload = await self.manager.call_provider_api(
                "biedronka",
                lambda provider, tokens, http: _biedronka_list(provider, tokens, http, page),
            )
            transactions = payload.get("transactions") if isinstance(payload, dict) else None
            if not isinstance(transactions, list) or not transactions:
                break
            for transaction in transactions:
                if not isinstance(transaction, dict):
                    continue
                tx_id = transaction.get("id")
                if tx_id is None:
                    continue
                tx_id_str = str(tx_id)
                if tx_id_str in existing or tx_id_str in seen:
                    continue
                seen.add(tx_id_str)
                candidates.append(transaction)
                if len(candidates) >= target:
                    break
            page_count = payload.get("page_count") or payload.get("pageCount") or page
            try:
                page_count = int(page_count)
            except (TypeError, ValueError):
                page_count = page
            if page >= page_count:
                break
            page += 1
        return candidates

    async def _fetch_receipt(self, key: str, summary: dict) -> tuple[dict, Any]:
        receipt_id = str(summary.get("id") or "")
        if key == "lidl":
            detail = await self.manager.call_provider_api(
                "lidl",
                lambda provider, tokens, http: provider.receipt_details(tokens, http, receipt_id),
            )
            if isinstance(detail, dict) and not detail.get("id"):
                detail = {**detail, "id": receipt_id}
            return normalize_lidl_receipt(detail, summary), detail

        if key == "biedronka":
            raw: Any = None
            source = "biedronka_e_receipt"
            if summary.get("is_e_receipt_available"):
                try:
                    raw = await self.manager.call_provider_api(
                        "biedronka",
                        lambda provider, tokens, http: _biedronka_e_receipt(
                            provider, tokens, http, receipt_id
                        ),
                    )
                except (ProviderError, AuthError) as exc:
                    if isinstance(exc, AuthError):
                        raise
                    logger.info("Biedronka e-receipt %s unavailable (%s); falling back to details", receipt_id, exc)
                    raw = None
            if raw is None:
                raw = await self.manager.call_provider_api(
                    "biedronka",
                    lambda provider, tokens, http: _biedronka_details(
                        provider, tokens, http, receipt_id
                    ),
                )
                source = "biedronka_details"
            normalized = normalize_biedronka_receipt(
                summary, raw, source=source
            )
            return normalized, raw
        raise ProviderError("Nieznany sklep.")

    # ------------------------------------------------------------ delivery

    async def deliver_pending(self, provider: str | None = None) -> dict:
        url = self.settings.n8n_webhook_url
        pending_total = self.store.count_pending_deliveries(provider)
        if not url or self._webhook_http is None:
            return {
                "enabled": False,
                "delivered": 0,
                "failed": 0,
                "pending": pending_total,
            }
        rows = self.store.pending_deliveries(provider=provider, limit=100)
        delivered = 0
        failed = 0
        headers = {"Content-Type": "application/json", "User-Agent": "paragony/1.0"}
        if self.settings.n8n_webhook_secret:
            headers["X-Paragony-Secret"] = self.settings.n8n_webhook_secret
        for row in rows:
            payload = dict(row.payload)
            payload["event"] = _EVENT
            payload["source_service"] = "paragony"
            try:
                response = await self._webhook_http.post(url, json=payload, headers=headers)
                if 200 <= response.status_code < 300:
                    self.store.mark_receipt_delivered(row.provider, row.receipt_id)
                    delivered += 1
                else:
                    error = f"HTTP {response.status_code}: {response.text[:200]}"
                    self.store.mark_receipt_delivery_failed(row.provider, row.receipt_id, error)
                    failed += 1
            except httpx.HTTPError as exc:
                self.store.mark_receipt_delivery_failed(row.provider, row.receipt_id, str(exc))
                failed += 1
        self._last_delivery_retry = time.time()
        return {
            "enabled": True,
            "delivered": delivered,
            "failed": failed,
            "pending": self.store.count_pending_deliveries(provider),
        }

    # ------------------------------------------------------------ scheduler

    async def _scheduler_loop(self) -> None:
        await asyncio.sleep(max(0, self.settings.receipt_sync_startup_delay))
        interval = max(0.1, self.settings.receipt_sync_interval_hours) * 3600
        while not self._closing:
            try:
                now = time.time()
                for key in self.manager.providers:
                    session = self.store.get(key)
                    if session is None or not session.tokens or session.status == "needs_login":
                        continue
                    state = self.store.get_sync_state(key)
                    last = state.last_attempt_at or 0.0
                    if now - last >= interval:
                        result = await self.sync_provider(key, trigger="schedule")
                        if not result.get("ok"):
                            logger.warning("Scheduled receipt sync %s failed: %s", key, result.get("error"))
                if (
                    self.settings.n8n_webhook_url
                    and self.store.count_pending_deliveries() > 0
                    and time.time() - self._last_delivery_retry >= 300
                ):
                    await self.deliver_pending()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Receipt scheduler iteration failed")
            await asyncio.sleep(60)


async def _biedronka_list(provider, tokens, http, page):
    payload, _ = await provider.list_transactions(tokens, http, page)
    return payload


async def _biedronka_details(provider, tokens, http, receipt_id):
    payload, _ = await provider.transaction_details(tokens, http, receipt_id)
    return payload


async def _biedronka_e_receipt(provider, tokens, http, receipt_id):
    payload, _ = await provider.e_receipt(tokens, http, receipt_id, "json")
    return payload
