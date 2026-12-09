"""Дивиденды с dohod.ru: история по годам и прогнозы."""
from __future__ import annotations

import html
import re
from datetime import datetime

from . import db
from .config import get, http_client

DAY = 86400


def _num(s: str) -> float | None:
    s = s.replace("\xa0", "").replace(" ", "").replace(",", ".").replace("%", "")
    try:
        return float(s)
    except ValueError:
        return None


def _rows(table: str) -> list[tuple[str, list[str]]]:
    out = []
    for tr in re.findall(r"<tr[^>]*>.*?</tr>", table, flags=re.S):
        cls = re.search(r'<tr[^>]*class="([^"]*)"', tr)
        cells = [html.unescape(re.sub(r"<[^>]+>", "", c)).strip()
                 for c in re.findall(r"<t[hd][^>]*>.*?</t[hd]>", tr, flags=re.S)]
        out.append((cls.group(1) if cls else "", cells))
    return out


def parse(page: str) -> dict:
    page = re.sub(r"<script.*?</script>", "", page, flags=re.S)
    res = {"yearly": [], "payments": [], "forecast": [], "brief": {}}
    for tb in re.findall(r"<table.*?</table>", page, flags=re.S):
        rows = _rows(tb)
        if not rows:
            continue
        header = rows[0][1]
        if 'id="dividends-brief"' in tb[:60]:
            vals = rows[0][1]
            labels = rows[1][1] if len(rows) > 1 else []
            for v, lab in zip(vals, labels):
                if lab:
                    res["brief"][lab] = v
        elif header[:1] == ["Год"]:
            for cls, c in rows[1:]:
                if len(c) < 2:
                    continue
                res["yearly"].append({"year": c[0], "dps": _num(c[1]), "forecast": "forecast" in cls})
        elif header and header[0].startswith("Дата объявления"):
            for cls, c in rows[1:]:
                if len(c) < 4:
                    continue
                m = re.search(r"\d{2}\.\d{2}\.\d{4}", c[1])
                rec = {
                    "declared": c[0],
                    "record_date": datetime.strptime(m.group(0), "%d.%m.%Y").date().isoformat() if m else None,
                    "year": c[2],
                    "dps": _num(c[3]),
                    "forecast": "forecast" in cls or "прогноз" in c[1],
                }
                (res["forecast"] if rec["forecast"] else res["payments"]).append(rec)
    return res


def dividends(ticker: str) -> dict | None:
    """Данные dohod.ru по тикеру; None, если страницы нет."""
    t = ticker.lower().rstrip("@")

    def load():
        with http_client() as c:
            r = get(c, f"https://www.dohod.ru/ik/analytics/dividend/{t}")
        if r.status_code != 200 or "content-table" not in r.text:
            return {"missing": True}
        return parse(r.text)

    d = db.cached(f"dohod:{t}", DAY, load)
    return None if d.get("missing") else d


def dps_growth(d: dict, years: int = 5) -> dict:
    """Рост дивиденда на акцию: среднегодовой темп (CAGR) за N полных лет."""
    hist = {}
    for p in d.get("payments", []):
        if p["dps"] is None or not p["record_date"]:
            continue
        y = int(p["record_date"][:4])
        hist[y] = hist.get(y, 0) + p["dps"]
    if not hist:
        return {"history": {}, "cagr": None}
    cur_year = datetime.now().year
    full = sorted(y for y in hist if y < cur_year)
    out = {"history": {str(y): round(hist[y], 4) for y in sorted(hist)}, "cagr": None, "cagr_years": None}
    if len(full) >= 2:
        last = full[-1]
        first = max(last - years, full[0])
        # ищем ненулевую базу
        while first < last and hist.get(first, 0) <= 0:
            first += 1
        n = last - first
        if n >= 1 and hist.get(first, 0) > 0 and hist.get(last, 0) > 0:
            out["cagr"] = (hist[last] / hist[first]) ** (1 / n) - 1
            out["cagr_years"] = n
            out["cagr_from"] = first
            out["cagr_to"] = last
    return out
