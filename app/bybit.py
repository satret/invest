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
