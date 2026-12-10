"""Клиент REST-шлюза T-Invest API (только чтение)."""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

from . import db
from .config import TINVEST_TOKEN, TINVEST_URL, http_client

HOUR = 3600
DAY = 24 * HOUR


class TInvestError(RuntimeError):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status  # 0 — нет связи / лимит


def _definitive(e: Exception) -> bool:
    """Отказ по существу (бумага не найдена, нет доступа): такой ответ можно запомнить как «нет данных».
    Сбой связи или ошибку сервера запоминать нельзя — иначе пустой ответ останется в кэше навсегда."""
    return isinstance(e, TInvestError) and 400 <= e.status < 500 and e.status != 429


def q(v: Any) -> float:
    """Quotation / MoneyValue → float."""
    if not v:
        return 0.0
    return int(v.get("units", 0) or 0) + int(v.get("nano", 0) or 0) / 1e9


def iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class TInvest:
    def __init__(self, token: str = TINVEST_TOKEN):
        if not token:
            raise TInvestError("Не задан TINVEST_TOKEN в файле .env")
        self.client = http_client(headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})

    def call(self, method: str, body: dict) -> dict:
        for attempt in range(5):
            try:
                r = self.client.post(TINVEST_URL + method, json=body)
            except httpx.TransportError:
                if attempt == 4:
                    raise
                time.sleep(2)
                continue
            if r.status_code == 429:
                reset = int(r.headers.get("x-ratelimit-reset", "5") or 5)
                time.sleep(min(max(reset, 1), 60))
                continue
            if r.status_code >= 500 and attempt < 4:
                time.sleep(2)
                continue
            if r.status_code >= 400:
                raise TInvestError(f"{method}: HTTP {r.status_code} {r.text[:300]}", r.status_code)
            return r.json()
        raise TInvestError(f"{method}: превышен лимит запросов")

    # --- счета ---------------------------------------------------------------
    def accounts(self, force: bool = False) -> list[dict]:
        def load():
            res = self.call("UsersService/GetAccounts", {"status": "ACCOUNT_STATUS_ALL"})
            return res.get("accounts", [])

        return db.cached("ti:accounts", HOUR, load, force)

    # --- операции ------------------------------------------------------------
    def operations(self, account_id: str, opened: str | None, force: bool = False) -> list[dict]:
        def load():
            start = datetime(2000, 1, 1, tzinfo=timezone.utc)
            if opened:
                start = datetime.fromisoformat(opened.replace("Z", "+00:00")) - timedelta(days=1)
            items, cursor = [], ""
            while True:
                res = self.call(
                    "OperationsService/GetOperationsByCursor",
                    {
                        "accountId": account_id,
                        "from": iso(start),
                        "to": iso(datetime.now(timezone.utc) + timedelta(days=1)),
                        "cursor": cursor,
                        "limit": 1000,
                        "state": "OPERATION_STATE_EXECUTED",
                        "withoutCommissions": False,
                        "withoutTrades": True,
                        "withoutOvernights": True,
                    },
                )
                items.extend(res.get("items", []))
                if not res.get("hasNext"):
                    break
                cursor = res.get("nextCursor", "")
            return items

        # Тот же срок, что у портфеля: иначе свежее пополнение попадает в стоимость
        # раньше, чем во «вложено», и на несколько часов выглядит как прибыль.
        return db.cached(f"ti:ops:{account_id}", 15 * 60, load, force)

    def portfolio(self, account_id: str, force: bool = False) -> dict:
        return db.cached(
            f"ti:portfolio:{account_id}",
            15 * 60,
            lambda: self.call("OperationsService/GetPortfolio", {"accountId": account_id, "currency": "RUB"}),
            force,
        )

    # --- инструменты ---------------------------------------------------------
    def instrument(self, uid: str) -> dict | None:
        def load():
            try:
                res = self.call(
                    "InstrumentsService/GetInstrumentBy", {"idType": "INSTRUMENT_ID_TYPE_UID", "id": uid}
                )
                return res.get("instrument", {})
            except TInvestError as e:
                if _definitive(e):
                    return {}
                raise

        try:
            return db.cached(f"ti:instr:{uid}", 7 * DAY, load) or None
        except (TInvestError, httpx.TransportError):
            return None  # временный сбой: в этот раз без справочника, в кэш не попадает

    def instrument_by_figi(self, figi: str) -> dict | None:
        def load():
            try:
                res = self.call(
                    "InstrumentsService/GetInstrumentBy", {"idType": "INSTRUMENT_ID_TYPE_FIGI", "id": figi}
                )
                return res.get("instrument", {})
            except TInvestError as e:
                if _definitive(e):
                    return {}
                raise

        try:
            return db.cached(f"ti:figi:{figi}", 7 * DAY, load) or None
        except (TInvestError, httpx.TransportError):
            return None

    # --- свечи ---------------------------------------------------------------
    def daily_closes(self, uid: str, start: date, end: date) -> dict[str, float]:
        """Цены закрытия по дням (ключ YYYY-MM-DD). Кэш по годам."""
        out: dict[str, float] = {}
        today = date.today()
        for year in range(start.year, end.year + 1):
            ttl = DAY / 2 if year >= today.year else db.FOREVER

            def load(year=year):
                fr = datetime(year, 1, 1, tzinfo=timezone.utc)
                to = min(datetime(year + 1, 1, 1, tzinfo=timezone.utc), datetime.now(timezone.utc))
                try:
                    res = self.call(
                        "MarketDataService/GetCandles",
                        {"instrumentId": uid, "from": iso(fr), "to": iso(to), "interval": "CANDLE_INTERVAL_DAY"},
                    )
                except TInvestError as e:
                    if _definitive(e):
                        return {}
                    raise
                return {c["time"][:10]: q(c.get("close")) for c in res.get("candles", [])}

            try:
                out.update(db.cached(f"ti:candles:{uid}:{year}", ttl, load))
            except (TInvestError, httpx.TransportError):
                continue  # временный сбой: год без свечей только в этот раз, в кэш не попадает
        return out

    def last_prices(self, uids: list[str]) -> dict[str, float]:
        if not uids:
            return {}
        res = self.call("MarketDataService/GetLastPrices", {"instrumentId": uids})
        return {p.get("instrumentUid"): q(p.get("price")) for p in res.get("lastPrices", [])}
