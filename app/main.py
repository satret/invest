"""Локальный веб-сервер: API + статика."""
from __future__ import annotations

import threading
import time
import traceback

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import market
from .demo import DemoTInvest
from .config import WEB_DIR
from .metrics import PERIODS, period_table, xirr
from .portfolio import TYPE_NAMES, Model
from .tinvest import TInvest, TInvestError

app = FastAPI(title="Инвест-аналитика")
_lock = threading.Lock()
_cache: dict[tuple, tuple[float, dict]] = {}
TTL = 15 * 60

ACCOUNT_TYPES = {
    "ACCOUNT_TYPE_TINKOFF": "Брокерский",
    "ACCOUNT_TYPE_TINKOFF_IIS": "ИИС",
    "ACCOUNT_TYPE_INVEST_BOX": "Инвесткопилка",
    "ACCOUNT_TYPE_DFA": "ЦФА",
}


def _clean(x):
    """NaN/inf → None, рекурсивно, для корректного JSON."""
    if isinstance(x, float):
        return x if x == x and abs(x) != float("inf") else None
    if isinstance(x, dict):
        return {k: _clean(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_clean(v) for v in x]
    return x


def build_report(account_ids: list[str] | None, force: bool, demo: bool = False) -> dict:
    ti = DemoTInvest() if demo else TInvest()
    m = Model(ti, account_ids, force=force)
    s = m.build()
    days = s["days"]
    benches = {}
    for code, b in market.BENCHMARKS.items():
        try:
            benches[code] = market.benchmark_daily(code, days)
        except Exception as e:  # noqa: BLE001
            m.warnings.append(f"Бенчмарк {b['name']}: {e}")
    periods = period_table(days, s["value"], s["flows"], s["twr"], benches)
    positions = m.positions()
    future = m.future_dividends(positions)
    by_year = m.by_year()

    total_div = sum(y["dividends"] for y in by_year)
    total_div_tax = sum(y["div_tax"] for y in by_year)
    total_coupons = sum(y["coupons"] for y in by_year)
    deposits = sum(y["deposits"] for y in by_year)
    withdrawals = sum(y["withdrawals"] for y in by_year)
    value = s["value"][-1] if days else 0.0
    invested = s["invested"][-1] if days else 0.0
    open_pos = [p for p in positions if p["open"]]
    alloc: dict[str, float] = {}
    for p in open_pos:
        alloc[TYPE_NAMES.get(p["type"], p["type"])] = alloc.get(TYPE_NAMES.get(p["type"], p["type"]), 0) + p["value"]
    cash_rub = value - sum(p["value"] for p in open_pos)
    if abs(cash_rub) > 1:
        alloc["Деньги"] = cash_rub

    return _clean({
        "generated": time.strftime("%Y-%m-%d %H:%M"),
        "demo": demo,
        "accounts": [
            {"id": a["id"], "name": a.get("name"), "type": ACCOUNT_TYPES.get(a.get("type"), a.get("type")),
             "opened": (a.get("openedDate") or "")[:10], "selected": any(x["id"] == a["id"] for x in m.accounts)}
            for a in m.all_accounts
        ],
        "warnings": m.warnings,
        "reconciliation": m.reconciliation(positions),
        "summary": {
            "value": value, "invested": invested, "deposits": deposits, "withdrawals": withdrawals,
            "profit": value - invested,
            "dividends": total_div, "div_tax": total_div_tax, "coupons": total_coupons,
            "fees": sum(y["fees"] for y in by_year),
            "xirr": periods[0]["xirr"] if periods else None,
            "twr": periods[0]["twr"] if periods else None,
            "twr_ann": periods[0]["twr_ann"] if periods else None,
            "positions": len(open_pos),
            "shares": sum(p["qty"] for p in open_pos if p["type"] == "share"),
            "shares_positions": sum(1 for p in open_pos if p["type"] == "share"),
            "first_day": m.first_day, "broker_total": m.broker_total,
            "future_div_gross": future["total_gross"], "future_div_net": future["total_net"],
            "allocation": alloc,
        },
        "by_year": by_year,
        "div_by_ticker_year": m.dividends_by_ticker_year(),
        "dividend_events": m.dividend_events(),
        "positions": positions,
        "future_dividends": future,
        "series": {"days": days, "value": s["value"], "invested": s["invested"], "twr": s["twr"],
                   "flows": s["flows"]},
        "benchmarks": {c: {"name": market.BENCHMARKS[c]["name"], "series": v} for c, v in benches.items()},
        "periods": periods,
        "period_defs": [{"key": k, "label": lab} for k, lab, _ in PERIODS],
    })


@app.get("/api/report")
def report(accounts: str = Query("", description="id счетов через запятую"), force: bool = False,
           demo: bool = False):
    ids = None if demo else ([a for a in accounts.split(",") if a] or None)
    key = ("demo",) if demo else (tuple(sorted(ids)) if ids else ("*",))
    with _lock:
        hit = _cache.get(key)
        if hit and not force and time.time() - hit[0] < TTL:
            return hit[1]
        try:
            data = build_report(ids, force, demo)
        except TInvestError as e:
            raise HTTPException(400, str(e)) from e
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            raise HTTPException(500, f"{type(e).__name__}: {e}") from e
        _cache[key] = (time.time(), data)
        return data


@app.middleware("http")
async def no_cache_static(request, call_next):
    """Статика всегда перепроверяется: после обновления кода браузер не держит старые файлы."""
    resp = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/")
def index():
    return FileResponse(WEB_DIR / "index.html")


app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

__all__ = ["app", "xirr"]
