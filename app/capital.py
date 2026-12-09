"""Общий капитал: Т-Инвестиции + Bybit + суммы, введённые вручную, − кредит.

У Т-Инвестиций история восстанавливается по операциям. У остальных источников
истории нет, поэтому раз в день сохраняется снимок (data/history.sqlite).
"""
from __future__ import annotations

import re
import sqlite3
import threading
from datetime import date

from . import bcs, bybit, market, steam
from .config import DATA_DIR

_lock = threading.Lock()
_conn = sqlite3.connect(DATA_DIR / "history.sqlite", check_same_thread=False)
_conn.execute("CREATE TABLE IF NOT EXISTS snapshots (day TEXT, source TEXT, rub REAL, PRIMARY KEY (day, source))")
_conn.commit()

CURRENCIES = ("RUB", "USD", "USDT", "EUR", "CNY")
SOURCES = [  # порядок = цвет на графике
    ("tinvest", "Т-Инвестиции"),
    ("bcs", "БКС"),
    ("bybit", "Bybit"),
    ("manual", "Вручную"),
]


def _snapshot(day: str, values: dict[str, float]) -> None:
    with _lock:
        _conn.executemany("INSERT OR REPLACE INTO snapshots (day, source, rub) VALUES (?, ?, ?)",
                          [(day, k, v) for k, v in values.items()])
        _conn.commit()


def _history() -> dict[str, dict[str, float]]:
    with _lock:
        rows = _conn.execute("SELECT day, source, rub FROM snapshots ORDER BY day").fetchall()
    out: dict[str, dict[str, float]] = {}
    for day, src, rub in rows:
        out.setdefault(src, {})[day] = rub
    return out


def _last(series: dict[str, float]) -> float | None:
    return series[max(series)] if series else None


def fx_rates() -> dict[str, float]:
    """Рублей за единицу валюты по ЦБ; USDT считается как доллар."""
    out = {"RUB": 1.0}
    for cur in ("USD", "EUR", "CNY"):
        s = market.cbr_fx(cur)
        if s:
            out[cur] = s[max(s)]
    out["USDT"] = out.get("USD", 0.0)
    return out


def _ffill(series: dict[str, float], days: list[str]) -> list[float | None]:
    out, cur, keys, i = [], None, sorted(series), 0
    for d in days:
        while i < len(keys) and keys[i] <= d:
            cur = series[keys[i]]
            i += 1
        out.append(cur)
    return out


MM_NAME = re.compile(r"денежн|ликвидн|накопит|money market", re.I)


def _money_market(tinvest_report: dict | None, bc: dict | None, manual: list[dict], warnings: list[str]) -> dict:
    """Фонды денежного рынка по счетам: стоимость и ожидаемый доход на 12 месяцев.

    Доходность — рост цены фонда за последние 30 дней в пересчёте на год. Фонды денежного рынка
    растут почти ровно вслед за ставкой RUSFAR, поэтому это честная оценка «если ставка не изменится»."""
    holdings: list[dict] = []  # account, platform, ticker, name, qty, value
    if tinvest_report:
        names = {a["id"]: a["name"] for a in tinvest_report["accounts"]}
        for p in tinvest_report["positions"]:
            if not p.get("open") or not MM_NAME.search(p.get("name") or ""):
                continue
            for acc, qty in (p.get("accounts") or {}).items():
                if qty:
                    holdings.append({"account": f"Т-Инвестиции · {names.get(acc, acc)}", "ticker": p["ticker"].rstrip("@"),
                                     "name": p["name"], "qty": qty, "price": p.get("price")})
    if bc:
        for r in bc["rows"]:
            if r.get("type") != "CURRENCY" and MM_NAME.search(r.get("name") or ""):
                holdings.append({"account": "БКС", "ticker": r["ticker"], "name": r["name"], "qty": r["qty"],
                                 "price": r["value_rub"] / r["qty"] if r["qty"] else None})
    for m in manual:
        if m.get("kind") == "fund" and m.get("price") and MM_NAME.search(m.get("fund_name") or ""):
            holdings.append({"account": m["name"], "ticker": m["ticker"], "name": m.get("fund_name"), "qty": m["qty"],
                             "price": m["price"]})
    rows = []
    for h in holdings:
        try:
            y = market.trailing_yield(h["ticker"])
        except Exception as e:  # noqa: BLE001
            warnings.append(f"Доходность {h['ticker']} не получена: {e}")
            y = None
        value = (h["price"] or 0) * h["qty"]
        rate = y["yield"] if y else None
        rows.append({**h, "value": value, "yield": rate, "yield_from": y and y["from"],
                     "income": value * rate if rate is not None else None})
    accounts: dict[str, dict] = {}
    for r in rows:
        a = accounts.setdefault(r["account"], {"account": r["account"], "value": 0.0, "income": 0.0})
        a["value"] += r["value"]
        a["income"] += r["income"] or 0
    total_v = sum(a["value"] for a in accounts.values())
    total_i = sum(a["income"] for a in accounts.values())
    return {"rows": sorted(rows, key=lambda r: (r["account"], -r["value"])),
            "accounts": sorted(accounts.values(), key=lambda a: -a["value"]),
            "value": total_v, "income": total_i, "tax_rate": 0.13}


def build(tinvest_days: list[str], tinvest_value: list[float], settings: dict, tinvest_report: dict | None = None,
          force: bool = False) -> dict:
    today = date.today().isoformat()
    warnings: list[str] = []
    fx = fx_rates()
    hist = _history()

    # Bybit
    by = None
    by_rub = None
    if bybit.configured():
        try:
            client = bybit.Bybit()
            by = client.balances()
            warnings += [f"Bybit: {w}" for w in by["warnings"]]
            by_rub = by["total_usd"] * fx["USD"]
            try:
                h = bybit.BybitHistory(client)
                by["history"] = bybit.summary(h.flows(), by["total_usd"], market.cbr_fx("usd"), value_rub=by_rub)
                warnings += [f"Bybit: {w}" for w in h.warnings]
            except Exception as e:  # noqa: BLE001
                warnings.append(f"Bybit: история пополнений не загружена: {e}")
        except Exception as e:  # noqa: BLE001
            warnings.append(f"Bybit недоступен: {e}")
            by_rub = _last(hist.get("bybit", {}))
            if by_rub is not None:
                warnings.append("Bybit: показан последний сохранённый снимок")

    # БКС
    bc = None
    bc_rub = None
    if bcs.configured():
        bc = bcs.summary_all()
        warnings += bc["warnings"]
        if bc["accounts"]:
            bc_rub = bc["total_rub"]
        else:
            bc_rub = _last(hist.get("bcs", {}))
            if bc_rub is not None:
                warnings.append("БКС: показан последний сохранённый снимок")

    # Steam
    st = None
    st_rub = None
    if steam.configured() or steam.files_present() or settings.get("steam_items"):
        try:
            st = steam.summary(force, settings.get("steam_items", []))
            warnings += st["warnings"]
            if st["inventory_ok"]:
                st_rub = st["total_rub"]
            else:  # инвентарь не прочитан: последний полный снимок, иначе хотя бы ручные предметы
                st_rub = _last(hist.get("steam", {}))
                if st_rub is not None:
                    warnings.append("Steam: показан последний сохранённый снимок")
                else:
                    st_rub = st["total_rub"] or None
        except Exception as e:  # noqa: BLE001
            warnings.append(f"Steam недоступен: {e}")
            st_rub = _last(hist.get("steam", {}))

    # Вручную
    manual = []
    for it in settings.get("manual", []):
        if it.get("kind") == "fund":  # цена с Мосбиржи + деньги на счетах (могут быть в минусе)
            try:
                q = market.moex_quote(it["ticker"])
            except Exception as e:  # noqa: BLE001
                warnings.append(f"«{it.get('name')}»: нет цены {it.get('ticker')} — {e}")
                q = {"price": None, "name": it["ticker"]}
            mv = (q["price"] or 0) * float(it.get("qty") or 0)
            manual.append({**it, "price": q["price"], "fund_name": q["name"], "market_value": mv,
                           "profit": mv - float(it.get("cost") or 0) if q["price"] else None,
                           "rub": mv + float(it.get("cash") or 0)})
            continue
        cur = it.get("currency", "RUB")
        rate = fx.get(cur)
        if rate is None:
            warnings.append(f"Нет курса {cur} для «{it.get('name')}»")
            rate = 0.0
        manual.append({**it, "rub": float(it.get("amount") or 0) * rate})
    manual_rub = sum(m["rub"] for m in manual)

    c = settings.get("credit", {})
    credit = float(c.get("amount") or 0) if c.get("enabled") else 0.0
    tinv = tinvest_value[-1] if tinvest_value else 0.0

    snap = {"tinvest": tinv, "manual": manual_rub, "credit": credit}
    if by_rub is not None:
        snap["bybit"] = by_rub
    if bc and bc["accounts"]:
        snap["bcs"] = bc_rub
    if st and st["inventory_ok"]:  # без инвентаря снимок был бы неполным
        snap["steam"] = st_rub
    _snapshot(today, snap)
    hist = _history()

    days = list(tinvest_days)
    if not days or days[-1] < today:
        days.append(today)
    tinv_series = dict(zip(tinvest_days, tinvest_value))
    tinv_series[today] = tinv
    history = {"days": days, "tinvest": [tinv_series.get(d) for d in days]}
    for src in ("bcs", "bybit", "steam", "manual", "credit"):
        history[src] = _ffill(hist.get(src, {}), days)
    history["first_snapshot"] = min((min(v) for v in hist.values() if v), default=today)

    total = tinv + (bc_rub or 0) + (by_rub or 0) + (st_rub or 0) + manual_rub
    return {
        "today": today,
        "fx": fx,
        "sources": [
            {"key": "tinvest", "name": "Т-Инвестиции", "rub": tinv},
            {"key": "bcs", "name": "БКС", "rub": bc_rub, "configured": bcs.configured()},            {"key": "bybit", "name": "Bybit", "rub": by_rub,
             "usd": by["total_usd"] if by else None, "configured": bybit.configured()},
            {"key": "steam", "name": "Steam", "rub": st_rub, "net": st["net_rub"] if st else None,
             "configured": steam.configured()},
            {"key": "manual", "name": "Вручную", "rub": manual_rub},
        ],
        "total": total,
        "credit": credit,
        "own": total - credit,
        "bybit": by,
        "bcs": bc,
        "steam": st,
        "manual": manual,
        "money_market": _money_market(tinvest_report, bc, manual, warnings),
        "history": history,
        "warnings": warnings,
    }
