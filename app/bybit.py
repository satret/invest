"""Bybit V5 API: балансы всех кошельков (только чтение).

Ключ создаётся в Bybit: Профиль → API → Создать ключ → «Системный», права «Только чтение».
В .env: BYBIT_API_KEY и BYBIT_API_SECRET.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import time
from urllib.parse import urlencode

from . import db
from .config import get, http_client

BYBIT_API_KEY = os.getenv("BYBIT_API_KEY", "").strip()
BYBIT_API_SECRET = os.getenv("BYBIT_API_SECRET", "").strip()
BYBIT_URL = os.getenv("BYBIT_URL", "https://api.bybit.com").rstrip("/")
RECV_WINDOW = "10000"

STABLE = {"USDT": 1.0, "USD": 1.0}
WALLET_NAMES = {
    "UNIFIED": "Единый торговый",
    "CONTRACT": "Деривативы",
    "SPOT": "Спот",
    "FUND": "Финансирование",
    "EARN": "Earn",
}


class BybitError(RuntimeError):
    pass


def configured() -> bool:
    return bool(BYBIT_API_KEY and BYBIT_API_SECRET)


class Bybit:
    def __init__(self, key: str = BYBIT_API_KEY, secret: str = BYBIT_API_SECRET, base: str = BYBIT_URL):
        if not (key and secret):
            raise BybitError("Нет BYBIT_API_KEY / BYBIT_API_SECRET в .env")
        self.key, self.secret, self.base = key, secret, base
        self.client = http_client()
        self.warnings: list[str] = []

    # --------------------------------------------------------------- транспорт
    def _get(self, path: str, params: dict | None = None, signed: bool = True) -> dict:
        qs = urlencode(params or {})
        headers = {}
        if signed:
            ts = str(int(time.time() * 1000))
            sign = hmac.new(self.secret.encode(), (ts + self.key + RECV_WINDOW + qs).encode(), hashlib.sha256)
            headers = {
                "X-BAPI-API-KEY": self.key,
                "X-BAPI-TIMESTAMP": ts,
                "X-BAPI-RECV-WINDOW": RECV_WINDOW,
                "X-BAPI-SIGN": sign.hexdigest(),
            }
        r = get(self.client, f"{self.base}{path}" + (f"?{qs}" if qs else ""), headers=headers)
        if r.status_code in (401, 403):
            raise BybitError(f"Bybit отклонил ключ ({r.status_code}): проверьте ключ, права и привязку к IP")
        r.raise_for_status()
        body = r.json()
        if body.get("retCode") != 0:
            raise BybitError(f"Bybit {path}: {body.get('retMsg')} (код {body.get('retCode')})")
        return body.get("result") or {}

    # ------------------------------------------------------------------ данные
    def prices_usd(self) -> dict[str, float]:
        """Цена монеты в USDT по споту Bybit (кэш 5 минут)."""

        def load():
            res = self._get("/v5/market/tickers", {"category": "spot"}, signed=False)
            out: dict[str, float] = {}
            for t in res.get("list", []):
                sym, px = t.get("symbol", ""), float(t.get("lastPrice") or 0)
                if sym.endswith("USDT") and px > 0:
                    out[sym[:-4]] = px
            for sym, px in [(t.get("symbol", ""), float(t.get("lastPrice") or 0)) for t in res.get("list", [])]:
                if sym.startswith("USDT") and px > 0 and sym[4:] not in out:
                    out[sym[4:]] = 1 / px  # USDTxxx: например USDTBRZ
            return out

        p = db.cached("bybit:prices", 300, load)
        return {**p, **STABLE}

    def _unified(self) -> list[dict]:
        # Единый торговый аккаунт (UTA) — стандарт; CONTRACT/SPOT — у старых «классических» аккаунтов.
        first_err: BybitError | None = None
        for acc_type in ("UNIFIED", "CONTRACT", "SPOT"):
            try:
                res = self._get("/v5/account/wallet-balance", {"accountType": acc_type})
            except BybitError as e:
                first_err = first_err or e
                if acc_type == "SPOT":
                    raise first_err from e
                continue
            out = []
            for acc in res.get("list", []):
                for c in acc.get("coin", []):
                    qty = float(c.get("equity") or c.get("walletBalance") or 0)
                    if abs(qty) > 0:
                        out.append({"wallet": acc_type, "coin": c["coin"], "qty": qty,
                                    "usd": float(c["usdValue"]) if c.get("usdValue") else None})
            if out or acc_type == "UNIFIED":
                return out
        return []

    def _funding(self) -> list[dict]:
        res = self._get("/v5/asset/transfer/query-account-coins-balance", {"accountType": "FUND"})
        return [{"wallet": "FUND", "coin": b["coin"], "qty": float(b.get("walletBalance") or 0), "usd": None}
                for b in res.get("balance", []) if float(b.get("walletBalance") or 0)]

    def _earn(self) -> list[dict]:
        out = []
        for cat in ("FlexibleSaving", "OnChain"):
            try:
                res = self._get("/v5/earn/position", {"category": cat})
            except BybitError as e:
                self.warnings.append(f"Earn ({cat}) не прочитан: {e}")
                continue
            for p in res.get("list", []):
                qty = float(p.get("amount") or 0)
                if qty:
                    out.append({"wallet": "EARN", "coin": p["coin"], "qty": qty, "usd": None})
        return out

    def balances(self) -> dict:
        rows = self._unified() + self._funding() + self._earn()
        prices = self.prices_usd()
        for r in rows:
            if r["usd"] is None:
                px = prices.get(r["coin"])
                if px is None:
                    self.warnings.append(f"Нет цены для {r['coin']} — не учтён в сумме")
                r["usd"] = r["qty"] * px if px is not None else 0.0
            r["wallet_name"] = WALLET_NAMES.get(r["wallet"], r["wallet"])
        rows.sort(key=lambda r: -r["usd"])
        total = sum(r["usd"] for r in rows)
        dust = [r for r in rows if abs(r["usd"]) < 0.01]  # остатки дешевле цента — в итоге, но не в таблице
        return {"rows": [r for r in rows if abs(r["usd"]) >= 0.01], "total_usd": total,
                "dust": {"count": len(dust), "usd": sum(r["usd"] for r in dust)}, "warnings": self.warnings}


# ---------------------------------------------------------------------------- история
DAY_MS = 86_400_000
WINDOW_MS = 30 * DAY_MS  # Bybit отдаёт историю окнами не длиннее 30 дней
HISTORY_YEARS = 6
STABLES = {"USDT", "USDC", "USD", "FDUSD", "DAI", "USDE"}
P2P_DONE = 50  # статус завершённой P2P-сделки
STATUS_OK_DEPOSIT = 3


def _day(ms: int | str) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(int(ms) / 1000))


class BybitHistory:
    """Пополнения и выводы: P2P за рубли, зачисления и выводы криптовалюты."""

    def __init__(self, b: Bybit):
        self.b = b
        self.warnings: list[str] = []

    def _post(self, path: str, body: dict) -> dict:
        import json

        payload = json.dumps(body, separators=(",", ":"))
        ts = str(int(time.time() * 1000))
        sign = hmac.new(self.b.secret.encode(), (ts + self.b.key + RECV_WINDOW + payload).encode(), hashlib.sha256)
        r = self.b.client.post(f"{self.b.base}{path}", content=payload, headers={
            "X-BAPI-API-KEY": self.b.key, "X-BAPI-TIMESTAMP": ts, "X-BAPI-RECV-WINDOW": RECV_WINDOW,
            "X-BAPI-SIGN": sign.hexdigest(), "Content-Type": "application/json",
        })
        r.raise_for_status()
        body = r.json()
        code = body.get("retCode", body.get("ret_code"))
        if code != 0:
            raise BybitError(f"Bybit {path}: {body.get('retMsg', body.get('ret_msg'))} (код {code})")
        return body.get("result") or {}

    def _windows(self, kind: str, path: str, extra: dict | None = None) -> list[dict]:
        """Все записи за HISTORY_YEARS лет. Прошедшие 30-дневные окна кэшируются навсегда."""
        now = int(time.time() * 1000)
        first = (now - HISTORY_YEARS * 365 * DAY_MS) // WINDOW_MS
        last = now // WINDOW_MS
        out: list[dict] = []
        for w in range(first, last + 1):
            start, end = w * WINDOW_MS, min((w + 1) * WINDOW_MS - 1, now)
            closed = end < now - 2 * DAY_MS

            def load(start=start, end=end):
                rows, cursor = [], ""
                while True:
                    p = {"startTime": start, "endTime": end, "limit": 50, **(extra or {})}
                    if cursor:
                        p["cursor"] = cursor
                    res = self.b._get(path, p)
                    page = res.get("rows") or res.get("list") or []
                    rows += page
                    cursor = res.get("nextPageCursor") or ""
                    if not cursor or not page:
                        return rows

            out += db.cached(f"bybit:{kind}:{w}", db.FOREVER if closed else 3600, load)
        return out

    def p2p_orders(self) -> list[dict]:
        """P2P-сделки. Без периода API отдаёт ~3 месяца, а на окнах шире 30 дней теряет старые сделки,
        поэтому идём 30-дневными окнами; прошедшие окна кэшируются навсегда."""
        now = int(time.time() * 1000)
        first = (now - HISTORY_YEARS * 365 * DAY_MS) // WINDOW_MS
        out: list[dict] = []
        for w in range(first, now // WINDOW_MS + 1):
            start, end = w * WINDOW_MS, min((w + 1) * WINDOW_MS - 1, now)

            def load(start=start, end=end):
                items, page = [], 1
                while True:
                    res = self._post("/v5/p2p/order/simplifyList",
                                     {"page": page, "size": 30, "beginTime": str(start), "endTime": str(end)})
                    batch = res.get("items") or []
                    items += batch
                    if not batch or len(items) >= int(res.get("count") or 0):
                        return items
                    page += 1

            out += db.cached(f"bybit:p2p:{w}", db.FOREVER if end < now - 2 * DAY_MS else 3600, load)
        return list({o["id"]: o for o in out}.values())

    def price_usd(self, coin: str, day: str) -> float | None:
        """Цена монеты в USDT на дату (дневная свеча спота Bybit)."""
        if coin in STABLES:
            return 1.0

        def load():
            start = int(time.mktime(time.strptime(day, "%Y-%m-%d"))) * 1000
            res = self.b._get("/v5/market/kline", {"category": "spot", "symbol": f"{coin}USDT", "interval": "D",
                                                   "start": start - DAY_MS, "end": start + DAY_MS}, signed=False)
            rows = res.get("list") or []
            return float(rows[0][4]) if rows else None

        try:
            return db.cached(f"bybit:px:{coin}:{day}", db.FOREVER, load)
        except BybitError:
            return None

    def flows(self) -> list[dict]:
        """Поток: date, kind, coin, qty, usd, rub (rub — фактические рубли, только у P2P)."""
        out: list[dict] = []
        try:
            for o in self.p2p_orders():
                if int(o.get("status") or 0) != P2P_DONE:
                    continue
                buy = str(o.get("side")) == "0"
                rub = float(o.get("amount") or 0) if o.get("currencyId") == "RUB" else None
                qty = float(o.get("notifyTokenQuantity") or o.get("quantity") or 0)
                if not qty and float(o.get("price") or 0):  # у старых сделок количества нет — считаем из суммы и цены
                    qty = float(o.get("amount") or 0) / float(o["price"])
                out.append({"date": _day(o["createDate"]), "kind": "p2p_buy" if buy else "p2p_sell",
                            "coin": o.get("tokenId"), "qty": qty if buy else -qty, "rub": rub if buy else -(rub or 0),
                            "currency": o.get("currencyId"), "note": f"P2P по {o.get('price')} {o.get('currencyId')}"})
        except Exception as e:  # noqa: BLE001
            self.warnings.append(f"P2P-сделки не прочитаны: {e}")
        for d in self._windows("dep", "/v5/asset/deposit/query-record"):
            if int(d.get("status") or 0) != STATUS_OK_DEPOSIT:
                continue
            out.append({"date": _day(d.get("successAt") or d.get("createTime")), "kind": "deposit", "coin": d["coin"],
                        "qty": float(d["amount"]), "rub": None, "note": f"зачисление, сеть {d.get('chain')}"})
        for d in self._windows("depint", "/v5/asset/deposit/query-internal-record"):
            if int(d.get("status") or 0) != 2:  # 2 = успешно
                continue
            out.append({"date": _day(d.get("createdTime")), "kind": "deposit", "coin": d["coin"],
                        "qty": float(d["amount"]), "rub": None, "note": "внутренний перевод"})
        for w in self._windows("wd", "/v5/asset/withdraw/query-record", {"withdrawType": 2}):
            if w.get("status") != "success":
                continue
            out.append({"date": _day(w.get("createTime")), "kind": "withdraw", "coin": w["coin"],
                        "qty": -float(w["amount"]), "rub": None,
                        "note": f"вывод, сеть {w.get('chain')}" + (", внутренний" if str(w.get("withdrawType")) == "1" else "")})
        out.sort(key=lambda f: f["date"])
        for f in out:
            px = self.price_usd(f["coin"], f["date"])
            f["usd"] = f["qty"] * px if px is not None else None
            if px is None:
                self.warnings.append(f"Нет цены {f['coin']} на {f['date']} — операция не оценена")
        return out


def summary(flows: list[dict], value_usd: float, usd_rub: dict[str, float], value_rub: float | None = None) -> dict:
    """Вложено / выведено / результат в рублях и долларах. Крипта пересчитывается по курсу ЦБ на дату."""
    days = sorted(usd_rub)

    def rate(day: str) -> float:
        import bisect
        i = bisect.bisect_right(days, day) - 1
        return usd_rub[days[max(i, 0)]]

    for f in flows:
        if f["rub"] is None and f["usd"] is not None:
            f["rub"] = f["usd"] * rate(f["date"])
    ok = [f for f in flows if f["rub"] is not None]
    today = time.strftime("%Y-%m-%d")
    if value_rub is None:  # капитал передаёт свою оценку, чтобы цифры совпадали
        value_rub = value_usd * rate(today)
    rub_in = sum(f["rub"] for f in ok if f["rub"] > 0)
    rub_out = -sum(f["rub"] for f in ok if f["rub"] < 0)
    usd_in = sum(f["usd"] for f in ok if f["usd"] and f["usd"] > 0)
    usd_out = -sum(f["usd"] for f in ok if f["usd"] and f["usd"] < 0)
    from .metrics import xirr

    return {
        "flows": flows, "first": flows[0]["date"] if flows else None,
        "rub_in": rub_in, "rub_out": rub_out, "rub_net": rub_in - rub_out,
        "usd_in": usd_in, "usd_out": usd_out, "usd_net": usd_in - usd_out,
        "value_rub": value_rub, "profit_rub": value_rub - (rub_in - rub_out),
        "profit_usd": value_usd - (usd_in - usd_out),
        "xirr": xirr([(f["date"], -f["rub"]) for f in ok] + [(today, value_rub)]),
        "p2p_rub": sum(f["rub"] for f in ok if f["kind"] == "p2p_buy"),
    }
