"""Локальный веб-сервер: API + статика."""
from __future__ import annotations

import json
import re
import threading
import time
import traceback

from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import capital, market, steam
from .demo import DemoTInvest
from .config import DATA_DIR, WEB_DIR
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
        "account_stats": m.account_stats(),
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


SETTINGS_PATH = DATA_DIR / "settings.json"
DEFAULT_SETTINGS = {
    # кредитные деньги (грейс-период кредиток), лежащие на одном из счетов
    "credit": {"enabled": False, "amount": 0.0, "account_id": ""},
    # суммы вне подключённых площадок: кошелёк Steam, Альфа и т. п.
    "manual": [],
    # предметы Steam, которых не видно в инвентаре (например, свежая покупка под трейд-баном)
    "steam_items": [],
}


def load_settings() -> dict:
    try:
        saved = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        saved = {}
    out = json.loads(json.dumps(DEFAULT_SETTINGS))
    for k, v in saved.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k].update(v)
        else:
            out[k] = v
    return out


@app.get("/api/settings")
def get_settings():
    return load_settings()


@app.post("/api/settings")
def save_settings(body: dict = Body(...)):
    s = load_settings()
    credit = body.get("credit")
    if isinstance(credit, dict):
        try:
            amount = max(0.0, float(credit.get("amount", s["credit"]["amount"]) or 0))
        except (TypeError, ValueError) as e:
            raise HTTPException(400, "Сумма кредита должна быть числом") from e
        s["credit"] = {
            "enabled": bool(credit.get("enabled", s["credit"]["enabled"])),
            "amount": amount,
            "account_id": str(credit.get("account_id", s["credit"]["account_id"]) or ""),
        }
    manual = body.get("manual")
    if isinstance(manual, list):
        items = []

        def number(it: dict, key: str, name: str) -> float:
            try:
                return float(str(it.get(key) or 0).replace(",", ".").replace(" ", ""))
            except (TypeError, ValueError) as e:
                raise HTTPException(400, f"«{name}»: поле {key} должно быть числом") from e

        for it in manual:
            it = it or {}
            name = str(it.get("name") or "").strip()[:60]
            if not name:
                continue
            if it.get("kind") == "fund":  # бумага Мосбиржи: цена подтягивается сама
                ticker = re.sub(r"[^A-Za-z0-9]", "", str(it.get("ticker") or "")).upper()[:12]
                if not ticker:
                    raise HTTPException(400, f"«{name}»: укажите тикер")
                items.append({"name": name, "kind": "fund", "ticker": ticker, "qty": number(it, "qty", name),
                              "cost": number(it, "cost", name), "cash": number(it, "cash", name),
                              "since": str(it.get("since") or "")[:10]})
                continue
            cur = str(it.get("currency") or "RUB").upper()
            if cur not in capital.CURRENCIES:
                raise HTTPException(400, f"Валюта {cur} не поддерживается")
            items.append({"name": name, "kind": "amount", "amount": number(it, "amount", name), "currency": cur})
        s["manual"] = items
    items = body.get("steam_items")
    if isinstance(items, list):
        games = {g[2] for g in steam.GAMES}
        out = []
        for it in items:
            it = it or {}
            name = str(it.get("name") or "").strip()[:120]
            game = str(it.get("game") or "")
            if not name:
                continue
            if game not in games:
                raise HTTPException(400, f"Неизвестная игра {game}")
            try:
                qty = max(1, int(float(it.get("qty") or 1)))
            except (TypeError, ValueError) as e:
                raise HTTPException(400, f"«{name}»: количество должно быть числом") from e
            out.append({"name": name, "game": game, "qty": qty})
        s["steam_items"] = out
    SETTINGS_PATH.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
    return s


@app.get("/api/steam/search")
def steam_search(game: str, q: str):
    try:
        return steam.search(game, q)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"Прайс-лист недоступен: {e}") from e


@app.get("/api/capital")
def capital_report(force: bool = False):
    data = report(accounts="", force=force, demo=False)  # все счета Т-Инвестиций
    try:
        return _clean(capital.build(data["series"]["days"], data["series"]["value"], load_settings(), data, force))
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        raise HTTPException(500, f"{type(e).__name__}: {e}") from e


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
