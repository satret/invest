"""БКС Trade API: стоимость портфеля (только чтение).

Токен выпускается в веб-версии «БКС Мир инвестиций» (lk.bcs.ru): Профиль → Счета и тарифы →
брокерский счёт → «Токены API» → «Выпустить токен» → «Только для чтения».
Это refresh-токен на 90 дней; один токен = один брокерский счёт.
В .env: BCS_REFRESH_TOKEN=... (для нескольких счетов — через запятую).

Access-токен живёт 24 часа. При обмене БКС выдаёт и новый refresh-токен — он сохраняется
в data/bcs_tokens.json и продлевает доступ, пока приложением пользуются хотя бы раз в 90 дней.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time

from . import db
from .config import DATA_DIR, http_client

BASE = os.getenv("BCS_URL", "https://be.broker.ru").rstrip("/")
TOKEN_URL = f"{BASE}/trade-api-keycloak/realms/tradeapi/protocol/openid-connect/token"
PORTFOLIO_URL = f"{BASE}/trade-api-bff-portfolio/api/v1/portfolio"
CLIENT_ID = "trade-api-read"
STORE = DATA_DIR / "bcs_tokens.json"
_lock = threading.Lock()

# у одной бумаги бывает несколько строк по срокам расчётов; берём самый дальний — итоговую позицию
TERM_ORDER = {"T0": 0, "T1": 1, "T2": 2, "T365": 3}


class BcsError(RuntimeError):
    pass


def env_tokens() -> list[str]:
    """BCS_REFRESH_TOKEN (можно через запятую) и BCS_REFRESH_TOKEN_1, _2, … — по токену на счёт."""
    raw = os.getenv("BCS_REFRESH_TOKEN", "").split(",")
    numbered = sorted((k for k in os.environ if re.fullmatch(r"BCS_REFRESH_TOKEN_\d+", k)),
                      key=lambda k: int(k.rsplit("_", 1)[1]))
    raw += [os.environ[k] for k in numbered]
    return list(dict.fromkeys(t.strip() for t in raw if t.strip()))


def configured() -> bool:
    return bool(env_tokens())


def _key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:16]


def _load_store() -> dict:
    try:
        return json.loads(STORE.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def _save_store(s: dict) -> None:
    STORE.write_text(json.dumps(s, indent=1), encoding="utf-8")
    try:
        os.chmod(STORE, 0o600)
    except OSError:
        pass


class Bcs:
    def __init__(self, env_token: str):
        self.env_token = env_token
        self.key = _key(env_token)
        self.client = http_client()

    def _exchange(self, refresh: str) -> dict:
        r = self.client.post(TOKEN_URL, data={
            "client_id": CLIENT_ID, "refresh_token": refresh, "grant_type": "refresh_token",
        })
        if r.status_code == 400:
            raise BcsError("БКС не принял токен (просрочен, удалён или выпущен не «только для чтения»)")
        r.raise_for_status()
        return r.json()

    def access_token(self) -> str:
        with _lock:
            store = _load_store()
            rec = store.get(self.key, {})
            if rec.get("access") and rec.get("access_exp", 0) > time.time() + 60:
                return rec["access"]
            # сначала последний выданный refresh-токен, потом исходный из .env
            candidates = [t for t in (rec.get("refresh"), self.env_token) if t]
            err: Exception | None = None
            for refresh in dict.fromkeys(candidates):
                try:
                    res = self._exchange(refresh)
                except BcsError as e:
                    err = e
                    continue
                store[self.key] = {
                    "access": res["access_token"],
                    "access_exp": time.time() + float(res.get("expires_in") or 3600),
                    "refresh": res.get("refresh_token") or refresh,
                    "refresh_exp": time.time() + float(res.get("refresh_expires_in") or 0),
                }
                _save_store(store)
                return res["access_token"]
            raise err or BcsError("Нет токена БКС")

    def portfolio(self) -> list[dict]:
        def load():
            r = self.client.get(PORTFOLIO_URL, headers={"Authorization": f"Bearer {self.access_token()}"})
            if r.status_code == 401:
                with _lock:  # access-токен отозван — забываем его и пробуем один раз заново
                    s = _load_store()
                    s.get(self.key, {}).pop("access", None)
                    _save_store(s)
                r = self.client.get(PORTFOLIO_URL, headers={"Authorization": f"Bearer {self.access_token()}"})
            if r.status_code == 401:
                raise BcsError("БКС: не авторизован (401)")
            r.raise_for_status()
            body = r.json()
            return body.get("positions", body) if isinstance(body, dict) else body

        return db.cached(f"bcs:portfolio:{self.key}", 5 * 60, load)

    def summary(self) -> dict:
        raw = self.portfolio()
        best: dict[tuple, dict] = {}
        for p in raw:
            k = (p.get("account"), p.get("exchange"), p.get("ticker"), p.get("type"), p.get("currency"))
            if k not in best or TERM_ORDER.get(p.get("term"), -1) > TERM_ORDER.get(best[k].get("term"), -1):
                best[k] = p
        rows = []
        for p in best.values():
            value = float(p.get("currentValueRub") or 0)
            if not value and not float(p.get("quantity") or 0):
                continue
            rows.append({
                "account": p.get("agreementId") or p.get("account"),
                "ticker": p.get("ticker"), "name": p.get("displayName") or p.get("ticker"),
                "type": p.get("instrumentType") or p.get("upperType") or p.get("type"),
                "qty": float(p.get("quantity") or 0), "currency": p.get("currency"),
                "price": p.get("currentPrice"), "value_rub": value,
                "cost_rub": float(p.get("balanceValueRub") or 0),
                "pnl_rub": value - float(p.get("balanceValueRub") or 0) if p.get("balanceValueRub") is not None else None,
                "term": p.get("term"),
            })
        rows.sort(key=lambda r: -r["value_rub"])
        return {"rows": rows, "total_rub": sum(r["value_rub"] for r in rows), "raw_count": len(raw)}


def summary_all() -> dict:
    """Все счета БКС одним портфелем: одинаковые бумаги складываются."""
    out = {"rows": [], "total_rub": 0.0, "accounts": 0, "debt_rub": 0.0, "warnings": []}
    seen: set[str] = set()
    merged: dict[tuple, dict] = {}
    for i, t in enumerate(env_tokens(), 1):
        try:
            s = Bcs(t).summary()
        except Exception as e:  # noqa: BLE001
            out["warnings"].append(f"БКС, токен №{i}: {e}")
            continue
        accs = {r["account"] for r in s["rows"]}
        if accs and accs <= seen:  # два токена от одного счёта — не считаем дважды
            out["warnings"].append(f"БКС, токен №{i}: этот счёт уже учтён другим токеном")
            continue
        seen |= accs
        out["accounts"] += 1
        for r in s["rows"]:
            k = (r["ticker"], r["currency"], r["value_rub"] < 0)
            m = merged.setdefault(k, {**r, "qty": 0.0, "value_rub": 0.0, "cost_rub": 0.0, "accounts": 0})
            m["qty"] += r["qty"]
            m["value_rub"] += r["value_rub"]
            m["cost_rub"] += r["cost_rub"]
            m["accounts"] += 1
    for m in merged.values():
        m["debt"] = m["type"] == "CURRENCY" and m["value_rub"] < 0
        if m["debt"]:
            m["name"] = f"Долг брокеру в {m['ticker']} (отрицательный остаток)"
            out["debt_rub"] += m["value_rub"]
        m["pnl_rub"] = None if m["type"] == "CURRENCY" or not m["cost_rub"] else m["value_rub"] - m["cost_rub"]
    out["rows"] = sorted(merged.values(), key=lambda r: -r["value_rub"])
    out["total_rub"] = sum(r["value_rub"] for r in out["rows"])
    return out
