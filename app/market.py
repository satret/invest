"""Рыночные данные: индексы Мосбиржи, S&P 500, курсы и ставки ЦБ, инфляция."""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone

from . import db
from .config import get, http_client

HOUR = 3600
START = date(2015, 1, 1)

Series = dict[str, float]  # 'YYYY-MM-DD' -> value


def _incremental(key: str, fetch_from) -> Series:
    """Кэш временного ряда, дозагружающий только новые даты (раз в 6 часов)."""
    fresh = db.get(key, 6 * HOUR)
    if fresh is not None:
        return fresh
    old: Series = db.get(key, None) or {}
    since = START
    if old:
        since = date.fromisoformat(max(old)) - timedelta(days=10)
    try:
        new = fetch_from(since)
    except Exception:
        if old:
            return old
        raise
    old.update(new)
    db.put(key, old)
    return old


# --- Мосбиржа ISS --------------------------------------------------------------
def moex_index(secid: str) -> Series:
    def fetch(since: date) -> Series:
        out: Series = {}
        start = 0
        with http_client() as c:
            while True:
                r = get(c, 
                    f"https://iss.moex.com/iss/history/engines/stock/markets/index/securities/{secid}.json",
                    params={
                        "from": since.isoformat(),
                        "start": start,
                        "iss.meta": "off",
                        "history.columns": "TRADEDATE,CLOSE",
                    },
                )
                r.raise_for_status()
                rows = r.json()["history"]["data"]
                for d, v in rows:
                    if v:
                        out[d] = float(v)
                if len(rows) < 100:
                    break
                start += len(rows)
        return out

    return _incremental(f"mkt:moex:{secid}", fetch)


def moex_quote(ticker: str) -> dict:
    """Текущая цена бумаги или фонда на Мосбирже (кэш 10 минут)."""
    ticker = ticker.upper().rstrip("@")

    def load():
        with http_client() as c:
            r = get(c, f"https://iss.moex.com/iss/engines/stock/markets/shares/boards/TQBR/securities/{ticker}.json",
                    params={"iss.only": "marketdata,securities", "iss.meta": "off",
                            "marketdata.columns": "LAST,MARKETPRICE,LCURRENTPRICE",
                            "securities.columns": "SECNAME,PREVPRICE"})
            r.raise_for_status()
            j = r.json()
        md = (j["marketdata"]["data"] or [[None] * 3])[0]
        sec = (j["securities"]["data"] or [[None, None]])[0]
        price = next((float(x) for x in (*md, sec[1]) if x), None)
        if price is None:
            raise ValueError(f"Мосбиржа не знает тикер {ticker} на TQBR")
        return {"ticker": ticker, "price": price, "name": sec[0] or ticker}

    return db.cached(f"mkt:quote:{ticker}", 600, load)


def moex_history(ticker: str) -> Series:
    """Дневные цены закрытия бумаги на TQBR за последние ~400 дней."""
    ticker = ticker.upper().rstrip("@")

    def fetch(since: date) -> Series:
        since = max(since, date.today() - timedelta(days=400))
        out: Series = {}
        start = 0
        with http_client() as c:
            while True:
                r = get(c, f"https://iss.moex.com/iss/history/engines/stock/markets/shares/boards/TQBR/securities/{ticker}.json",
                        params={"from": since.isoformat(), "start": start, "iss.meta": "off",
                                "history.columns": "TRADEDATE,LEGALCLOSEPRICE,CLOSE"})
                r.raise_for_status()
                rows = r.json()["history"]["data"]
                for d, legal, close in rows:
                    if legal or close:
                        out[d] = float(legal or close)
                if len(rows) < 100:
                    break
                start += len(rows)
        return out

    return _incremental(f"mkt:moexsec:{ticker}", fetch)


def trailing_yield(ticker: str, days: int = 30) -> dict | None:
    """Доходность фонда за последние `days` дней в пересчёте на год (по ценам закрытия)."""
    s = moex_history(ticker)
    if len(s) < 2:
        return None
    d1 = max(s)
    target = (date.fromisoformat(d1) - timedelta(days=days)).isoformat()
    d0 = max((d for d in s if d <= target), default=min(s))
    span = (date.fromisoformat(d1) - date.fromisoformat(d0)).days
    if span < 7:
        return None
    return {"yield": (s[d1] / s[d0]) ** (365 / span) - 1, "from": d0, "to": d1}


# --- Yahoo (S&P 500) ------------------------------------------------------------
def yahoo(symbol: str) -> Series:
    def fetch(since: date) -> Series:
        p1 = int(datetime(since.year, since.month, since.day, tzinfo=timezone.utc).timestamp())
        p2 = int(datetime.now(timezone.utc).timestamp()) + 86400
        res = None
        # Yahoo режет «браузерные» User-Agent, а короткий пропускает
        with http_client(headers={"User-Agent": "Mozilla/5.0"}) as c:
            for host in ("query1", "query2"):
                r = get(c, f"https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}",
                        params={"period1": p1, "period2": p2, "interval": "1d"})
                if r.status_code == 200:
                    res = r.json()["chart"]["result"][0]
                    break
        if res is None:
            if symbol == "^GSPC":
                return fred_sp500()
            r.raise_for_status()
        ts = res.get("timestamp") or []
        closes = res["indicators"]["quote"][0]["close"]
        out: Series = {}
        for t, v in zip(ts, closes):
            if v is not None:
                out[datetime.fromtimestamp(t, timezone.utc).date().isoformat()] = float(v)
        return out

    return _incremental(f"mkt:yahoo:{symbol}", fetch)


def fred_sp500() -> Series:
    """Запасной источник S&P 500 (без дивидендов) — FRED, последние 10 лет."""
    with http_client() as c:
        r = get(c, "https://fred.stlouisfed.org/graph/fredgraph.csv", params={"id": "SP500"})
        r.raise_for_status()
    out: Series = {}
    for line in r.text.splitlines()[1:]:
        d, _, v = line.partition(",")
        try:
            out[d] = float(v)
        except ValueError:
            pass
    return out


# --- ЦБ РФ ----------------------------------------------------------------------
_CBR_IDS = {"usd": "R01235", "eur": "R01239", "cny": "R01375", "hkd": "R01200", "gbp": "R01035",
            "chf": "R01775", "jpy": "R01820", "try": "R01700", "kzt": "R01335", "byn": "R01090"}


def cbr_fx(cur: str) -> Series:
    """Курс ЦБ: рублей за 1 единицу валюты."""
    cur = cur.lower()
    if cur == "rub":
        return {}
    cid = _CBR_IDS.get(cur)
    if not cid:
        return {}

    def fetch(since: date) -> Series:
        with http_client() as c:
            r = get(c, 
                "https://www.cbr.ru/scripts/XML_dynamic.asp",
                params={
                    "date_req1": since.strftime("%d/%m/%Y"),
                    "date_req2": (date.today() + timedelta(days=1)).strftime("%d/%m/%Y"),
                    "VAL_NM_RQ": cid,
                },
            )
            r.raise_for_status()
        root = ET.fromstring(r.content)
        out: Series = {}
        for rec in root.findall("Record"):
            d = datetime.strptime(rec.get("Date"), "%d.%m.%Y").date().isoformat()
            nominal = float(rec.findtext("Nominal").replace(",", "."))
            out[d] = float(rec.findtext("Value").replace(",", ".")) / nominal
        return out

    return _incremental(f"mkt:cbr:{cur}", fetch)


def _cbr_table(url: str, params: dict) -> list[list[str]]:
    with http_client() as c:
        r = get(c, url, params=params)
        r.raise_for_status()
    tb = re.findall(r'<table class="data".*?</table>', r.text, flags=re.S)
    if not tb:
        return []
    rows = []
    for tr in re.findall(r"<tr.*?</tr>", tb[0], flags=re.S)[1:]:
        cells = [html.unescape(re.sub(r"<[^>]+>", "", c)).strip()
                 for c in re.findall(r"<t[hd][^>]*>.*?</t[hd]>", tr, flags=re.S)]
        rows.append(cells)
    return rows


def key_rate() -> Series:
    """Ключевая ставка ЦБ, % годовых, по датам."""

    def fetch(since: date) -> Series:
        rows = _cbr_table(
            "https://www.cbr.ru/hd_base/KeyRate/",
            {"UniDbQuery.Posted": "True", "UniDbQuery.From": since.strftime("%d.%m.%Y"),
             "UniDbQuery.To": date.today().strftime("%d.%m.%Y")},
        )
        return {datetime.strptime(d, "%d.%m.%Y").date().isoformat(): float(v.replace(",", "."))
                for d, v in rows}

    return _incremental("mkt:keyrate", fetch)


def inflation_yoy() -> Series:
    """Годовая инфляция (% г/г) по месяцам: ключ — первый день месяца."""

    def fetch(since: date) -> Series:
        rows = _cbr_table(
            "https://www.cbr.ru/hd_base/infl/",
            {"UniDbQuery.Posted": "True", "UniDbQuery.From": since.replace(day=1).strftime("%d.%m.%Y"),
             "UniDbQuery.To": date.today().strftime("%m.%Y")},
        )
        out = {}
        for r in rows:
            m, y = r[0].split(".")
            out[f"{y}-{m}-01"] = float(r[2].replace(",", "."))
        return out

    return _incremental("mkt:inflation", fetch)


# --- построение дневных индексов ------------------------------------------------
def ffill(series: Series, days: list[str]) -> list[float | None]:
    """Значения ряда на каждый день из days с переносом последнего известного."""
    keys = sorted(series)
    out, i, last = [], 0, None
    for d in days:
        while i < len(keys) and keys[i] <= d:
            last = series[keys[i]]
            i += 1
        out.append(last)
    return out


def accrual_index(days: list[str], rate_pct: list[float | None]) -> list[float]:
    """Индекс накопления по годовой ставке (простой ежедневный рост по календарным дням)."""
    idx, v, prev = [], 100.0, None
    for d, r in zip(days, rate_pct):
        if prev is not None and r is not None:
            n = (date.fromisoformat(d) - date.fromisoformat(prev)).days
            v *= (1 + r / 100) ** (n / 365)
        idx.append(v)
        prev = d
    return idx


def inflation_index(days: list[str]) -> list[float]:
    """≈ индекс потребительских цен: годовая инфляция месяца раскладывается по дням."""
    yoy = inflation_yoy()
    return accrual_index(days, ffill(yoy, days))


BENCHMARKS = {
    "IMOEX": {"name": "Индекс МосБиржи", "kind": "moex"},
    "MCFTR": {"name": "Полной доходности (брутто)", "kind": "moex"},
    "MCFTRR": {"name": "Полной доходности (нетто, налог резидента)", "kind": "moex"},
    "RGBI": {"name": "Гособлигации RGBI", "kind": "moex"},
    "RGBITR": {"name": "Гособлигации полной доходности", "kind": "moex"},
    "SP500_USD": {"name": "S&P 500 в $", "kind": "yahoo", "symbol": "^GSPC"},
    "SP500_RUB": {"name": "S&P 500 в ₽", "kind": "yahoo_rub", "symbol": "^GSPC"},
    "SP500TR_RUB": {"name": "S&P 500 полной дох. в ₽", "kind": "yahoo_rub", "symbol": "^SP500TR"},
    "KEYRATE": {"name": "Ключевая ставка (≈ вклад)", "kind": "keyrate"},
    "INFLATION": {"name": "Инфляция (≈)", "kind": "inflation"},
}


def benchmark_daily(code: str, days: list[str]) -> list[float | None]:
    b = BENCHMARKS[code]
    if b["kind"] == "moex":
        return ffill(moex_index(code), days)
    if b["kind"] == "yahoo":
        return ffill(yahoo(b["symbol"]), days)
    if b["kind"] == "yahoo_rub":
        px = ffill(yahoo(b["symbol"]), days)
        fx = ffill(cbr_fx("usd"), days)
        return [p * f if p is not None and f is not None else None for p, f in zip(px, fx)]
    if b["kind"] == "keyrate":
        return accrual_index(days, ffill(key_rate(), days))
    if b["kind"] == "inflation":
        return inflation_index(days)
    raise KeyError(code)


def moex_splits() -> dict[str, list[tuple[str, float]]]:
    """Сплиты/консолидации Мосбиржи: secid → [(дата, множитель количества after/before)]."""

    def load():
        with http_client() as c:
            r = get(c, "https://iss.moex.com/iss/statistics/engines/stock/splits.json", params={"iss.meta": "off"})
            r.raise_for_status()
            return r.json()["splits"]["data"]

    out: dict[str, list[tuple[str, float]]] = {}
    for d, secid, before, after in db.cached("mkt:splits", 24 * HOUR, load):
        out.setdefault(secid, []).append((d, after / before))
    return out
