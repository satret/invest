"""Демо-режим: синтетический портфель на реальных котировках.

Операции (пополнения, покупки, комиссии, дивиденды с налогом) генерируются,
а котировки, справочник инструментов и история дивидендов — настоящие.
Нужен только токен для рыночных данных; личные данные не используются.
"""
from __future__ import annotations

import random
from datetime import date, datetime, timedelta, timezone

from . import db, dohod
from .tinvest import TInvest

DEMO_ACCOUNT = "demo"
START = date(2021, 12, 1)
MONTHLY = 30_000
FEE = 0.0005
TARGETS = {  # тикер → целевая доля
    "SBER": 0.18, "LKOH": 0.15, "TATN": 0.12, "MOEX": 0.10, "PHOR": 0.10,
    "MTSS": 0.08, "NVTK": 0.09, "MGNT": 0.08, "TMOS": 0.10,
}


def money(x: float, cur: str = "rub") -> dict:
    units = int(x)
    return {"currency": cur, "units": str(units), "nano": int(round((x - units) * 1e9))}


def ts(d: date, hour: int = 10) -> str:
    return datetime(d.year, d.month, d.day, hour - 3, 0, tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class DemoTInvest:
    """Подменяет TInvest: счета, операции и портфель синтетические, остальное — из API."""

    def __init__(self, real: TInvest | None = None):
        self.real = real or TInvest()
        self._built: tuple[list[dict], dict] | None = None

    # делегируем рыночные данные
    def instrument(self, uid):
        return self.real.instrument(uid)

    def daily_closes(self, uid, start, end):
        return self.real.daily_closes(uid, start, end)

    def last_prices(self, uids):
        return self.real.last_prices(uids)

    def accounts(self, force: bool = False):
        return [{"id": DEMO_ACCOUNT, "type": "ACCOUNT_TYPE_TINKOFF", "name": "Демо-портфель",
                 "status": "ACCOUNT_STATUS_OPEN", "openedDate": ts(START, 3)}]

    def operations(self, account_id, opened, force: bool = False):
        return self._build()[0]

    def portfolio(self, account_id, force: bool = False):
        return self._build()[1]

    # --------------------------------------------------------------------------
    def _resolve(self) -> dict[str, dict]:
        def load():
            out = {}
            for tk in TARGETS:
                cc = "TQTF" if tk == "TMOS" else "TQBR"
                r = self.real.call("InstrumentsService/GetInstrumentBy",
                                   {"idType": "INSTRUMENT_ID_TYPE_TICKER", "classCode": cc, "id": tk})["instrument"]
                out[tk] = {"uid": r["uid"], "puid": r.get("positionUid") or r["uid"], "lot": int(r.get("lot") or 1),
                           "name": r.get("name", tk), "type": r.get("instrumentType", "share"), "class": cc}
            return out

        return db.cached("demo:instruments", 7 * 86400, load)

    def _build(self):
        if self._built:
            return self._built
        rnd = random.Random(42)
        today = date.today()
        ins = self._resolve()
        closes = {tk: self.real.daily_closes(i["uid"], START, today) for tk, i in ins.items()}
        trading_days = sorted(closes["SBER"])
        ops: list[dict] = []
        qty = {tk: 0 for tk in TARGETS}
        cash = 0.0
        n = 0

        def px(tk, d):
            c = closes[tk]
            keys = [k for k in c if k <= d]
            return c[max(keys)] if keys else None

        def op(d, typ, amount, tk=None, q=0, price=0.0, desc="", hour=10):
            nonlocal n
            n += 1
            i = ins.get(tk, {})
            ops.append({
                "id": f"demo-{n}", "date": ts(d, hour), "type": typ, "state": "OPERATION_STATE_EXECUTED",
                "description": desc, "payment": money(amount), "price": money(price),
                "quantity": str(q), "quantityDone": str(q), "quantityRest": "0",
                "instrumentUid": i.get("uid", ""), "positionUid": i.get("puid", ""), "ticker": tk or "",
                "name": i.get("name", ""), "instrumentType": i.get("type", ""), "classCode": i.get("class", ""),
            })

        # дивиденды: реестр → выплата через ~2 недели
        divs = []
        for tk in TARGETS:
            d = dohod.dividends(tk)
            for p in (d or {}).get("payments", []):
                if p["record_date"] and p["dps"] and START.isoformat() < p["record_date"] <= today.isoformat():
                    divs.append((p["record_date"], tk, p["dps"]))
        divs.sort()

        month = START
        di = 0
        while month <= today:
            day = next((d for d in trading_days if d >= month.replace(day=5).isoformat()), None)
            if not day:
                break
            d = date.fromisoformat(day)
            # дивиденды с реестром до текущего дня
            while di < len(divs) and divs[di][0] <= day:
                rec, tk, dps = divs[di]
                if qty[tk]:
                    pay = date.fromisoformat(rec) + timedelta(days=14)
                    if pay <= today:
                        gross = qty[tk] * dps
                        op(pay, "OPERATION_TYPE_DIVIDEND", gross, tk, desc=f"Выплата дивидендов {tk}", hour=12)
                        op(pay, "OPERATION_TYPE_DIVIDEND_TAX", -round(gross * 0.13), tk, desc="Налог с дивидендов", hour=12)
                        cash += gross - round(gross * 0.13)
                di += 1
            amount = MONTHLY * (1 + 0.1 * (month.year - START.year)) * rnd.uniform(0.8, 1.2)
            amount = round(amount, -2)
            op(d, "OPERATION_TYPE_INPUT", amount, desc="Пополнение счета", hour=9)
            cash += amount
            # докупаем то, что сильнее всего отстаёт от целевой доли
            for _ in range(6):
                prices = {tk: px(tk, day) for tk in TARGETS}
                value = sum(qty[t] * (prices[t] or 0) for t in TARGETS) + cash
                gaps = sorted(TARGETS, key=lambda t: qty[t] * (prices[t] or 0) / value - TARGETS[t])
                tk = next((t for t in gaps if prices[t]), None)
                if not tk:
                    break
                lot = ins[tk]["lot"]
                want = TARGETS[tk] * value - qty[tk] * prices[tk]
                lots = int(min(want, cash * 0.98) // (prices[tk] * lot))
                if lots <= 0:
                    break
                q = lots * lot
                cost = q * prices[tk]
                fee = round(cost * FEE, 2)
                op(d, "OPERATION_TYPE_BUY", -cost, tk, q, prices[tk], f"Покупка {q} шт. {tk}", hour=11)
                op(d, "OPERATION_TYPE_BROKER_FEE", -fee, tk, desc="Комиссия за операцию", hour=11)
                qty[tk] += q
                cash -= cost + fee
            # раз в год продаём часть одной бумаги, чтобы была зафиксированная прибыль
            if month.month == 11 and qty["MGNT"]:
                q = qty["MGNT"] // 3
                if q and px("MGNT", day):
                    p = px("MGNT", day)
                    op(d, "OPERATION_TYPE_SELL", q * p, "MGNT", q, p, f"Продажа {q} шт. MGNT", hour=15)
                    qty["MGNT"] -= q
                    cash += q * p
            month = (month.replace(day=1) + timedelta(days=32)).replace(day=1)

        last = self.real.last_prices([ins[t]["uid"] for t in TARGETS])
        positions, total = [], cash
        for tk, q in qty.items():
            if not q:
                continue
            p = last.get(ins[tk]["uid"]) or px(tk, today.isoformat())
            total += q * p
            avg = -sum(float(o["payment"]["units"]) for o in ops if o["ticker"] == tk and o["type"].endswith("BUY"))
            bought = sum(int(o["quantity"]) for o in ops if o["ticker"] == tk and o["type"].endswith("BUY"))
            positions.append({"instrumentUid": ins[tk]["uid"], "positionUid": ins[tk]["puid"], "ticker": tk,
                              "instrumentType": ins[tk]["type"], "quantity": money(q), "currentPrice": money(p),
                              "averagePositionPrice": money(avg / bought if bought else 0), "blocked": False})
        positions.append({"instrumentUid": "", "positionUid": "demo-rub", "ticker": "RUB000UTSTOM",
                          "instrumentType": "currency", "quantity": money(cash), "currentPrice": money(1),
                          "averagePositionPrice": money(1), "blocked": False})
        portfolio = {"accountId": DEMO_ACCOUNT, "totalAmountPortfolio": money(total), "positions": positions}
        ops.reverse()  # API отдаёт от новых к старым
        self._built = (ops, portfolio)
        return self._built
