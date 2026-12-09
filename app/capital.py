"""Общий капитал: Т-Инвестиции + Bybit + суммы, введённые вручную, − кредит.

У Т-Инвестиций история восстанавливается по операциям. У остальных источников
истории нет, поэтому раз в день сохраняется снимок (data/history.sqlite).
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import date

from . import bcs, bybit, market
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


def build(tinvest_days: list[str], tinvest_value: list[float], settings: dict) -> dict:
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

    # Вручную
    manual = []
    for it in settings.get("manual", []):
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
    _snapshot(today, snap)
    hist = _history()

    days = list(tinvest_days)
    if not days or days[-1] < today:
        days.append(today)
    tinv_series = dict(zip(tinvest_days, tinvest_value))
    tinv_series[today] = tinv
    history = {"days": days, "tinvest": [tinv_series.get(d) for d in days]}
    for src in ("bcs", "bybit", "manual", "credit"):
        history[src] = _ffill(hist.get(src, {}), days)
    history["first_snapshot"] = min((min(v) for v in hist.values() if v), default=today)

    total = tinv + (bc_rub or 0) + (by_rub or 0) + manual_rub
    return {
        "today": today,
        "fx": fx,
        "sources": [
            {"key": "tinvest", "name": "Т-Инвестиции", "rub": tinv},
            {"key": "bcs", "name": "БКС", "rub": bc_rub, "configured": bcs.configured()},
            {"key": "bybit", "name": "Bybit", "rub": by_rub,
             "usd": by["total_usd"] if by else None, "configured": bybit.configured()},
            {"key": "manual", "name": "Вручную", "rub": manual_rub},
        ],
        "total": total,
        "credit": credit,
        "own": total - credit,
        "bybit": by,
        "bcs": bc,
        "manual": manual,
        "history": history,
        "warnings": warnings,
    }
