"""Steam: продаваемые предметы из открытого инвентаря и их реальная цена на сторонних площадках.

Инвентарь — публичный адрес steamcommunity.com/inventory (без ключа, инвентарь должен быть открытым).
Цена Steam завышена (комиссия ~15 %, деньги не выводятся), поэтому предмет оценивается по
минимальным ценам продажи на market.csgo.com (и его сайтах для Dota 2/Rust/TF2), Skinport и lis-skins:
итоговая цена — медиана площадок. «Если продать сейчас» — лучшая цена после комиссии площадки.
"""
from __future__ import annotations

import json
import os
import re
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path

from . import db, market
from .config import get, http_client

STEAM_PROFILE = os.getenv("STEAM_PROFILE", "").strip()
STEAMID_BASE = 76561197960265728

GAMES = [  # appid, contextid, название, сайт семейства market.csgo.com, файл lis-skins
    (730, 2, "CS2", "https://market.csgo.com", "csgo"),
    (570, 2, "Dota 2", "https://market.dota2.net", "dota2"),
    (252490, 2, "Rust", "https://rust.tm", "rust"),
    (440, 2, "TF2", "https://tf2.tm", None),
]
# Комиссия продавца, приблизительно (проверено по обзорам площадок, 2026)
MARKETS = {
    "tm": {"name": "Market.CSGO", "fee": 0.05},
    "skinport": {"name": "Skinport", "fee": 0.08},
    "lis": {"name": "LIS-SKINS", "fee": 0.10},
}
INVENTORY_TTL = 6 * 3600  # Steam строго ограничивает частоту запросов инвентаря
PRICES_TTL = 3600
COOLDOWN = 45 * 60
FILE_STALE = 7 * 24 * 3600  # файл инвентаря старше недели — напоминаем сохранить заново
DATA_DIR = Path(__file__).resolve().parent.parent / "data"
FILE_KEYS = {730: ("730", "cs"), 570: ("570", "dota"), 252490: ("252490", "rust"), 440: ("440", "tf")}


class SteamError(RuntimeError):
    pass


def configured() -> bool:
    return bool(STEAM_PROFILE)


def steam_id(profile: str = STEAM_PROFILE) -> str:
    """SteamID64 из ссылки на профиль, трейд-ссылки, ника или самого номера."""
    p = profile.strip()
    if m := re.search(r"(\d{17})", p):
        return m.group(1)
    if m := re.search(r"[?&]partner=(\d+)", p):
        return str(STEAMID_BASE + int(m.group(1)))
    name = m.group(1) if (m := re.search(r"/id/([^/?#]+)", p)) else p.strip("/")
    if not re.fullmatch(r"[\w.-]{2,64}", name):
        raise SteamError("STEAM_PROFILE: не понял ссылку — нужен вид steamcommunity.com/id/… или /profiles/…")

    def load():
        with http_client() as c:
            r = get(c, f"https://steamcommunity.com/id/{name}/", params={"xml": 1})
        if m2 := re.search(r"<steamID64>(\d{17})</steamID64>", r.text):
            return m2.group(1)
        raise SteamError(f"Steam не нашёл профиль «{name}»")

    return db.cached(f"steam:id:{name.lower()}", None, load)


def _inventory(sid: str, appid: int, ctx: int) -> dict:
    assets, descs, start = [], {}, None
    with http_client() as c:
        while True:
            params = {"l": "english", "count": 2000}
            if start:
                params["start_assetid"] = start
            r = get(c, f"https://steamcommunity.com/inventory/{sid}/{appid}/{ctx}", params=params)
            if r.status_code == 403:
                raise SteamError("инвентарь скрыт — откройте его: Профиль → Настройки приватности → Инвентарь: открытый")
            if r.status_code == 429:
                raise SteamError("Steam временно ограничил запросы инвентаря — попробуйте через час")
            if r.status_code >= 400:
                raise SteamError(f"Steam ответил {r.status_code}")
            j = r.json() or {}
            assets += j.get("assets") or []
            for d in j.get("descriptions") or []:
                descs[f"{d['classid']}_{d.get('instanceid', '0')}"] = d
            if not j.get("more_items"):
                return {"assets": assets, "descriptions": descs, "total": j.get("total_inventory_count", len(assets))}
            start = j.get("last_assetid")
            time.sleep(1.5)


def _file_inventory(appid: int) -> dict | None:
    """Инвентарь, сохранённый вручную из браузера (Cmd+S) в data/: steam_730.json, cs2.json, cs2_16.json и т. п.
    Все подходящие файлы игры объединяются (например, обычные предметы и защищённые от обмена)."""
    assets: dict[str, dict] = {}
    descs: dict[str, dict] = {}
    files: list[Path] = []
    for p in sorted(DATA_DIR.glob("*.json")):
        stem = re.sub(r"^steam[_-]?", "", p.stem.lower())
        if not stem.startswith(FILE_KEYS[appid]):
            continue
        try:
            j = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(j, dict) or not ("assets" in j or "total_inventory_count" in j):
            continue
        a = j.get("assets") or []
        if any(int(x.get("appid", appid)) != appid for x in a):
            continue
        files.append(p)
        for x in a:
            assets[f"{x.get('contextid')}_{x['assetid']}"] = x
        for d in j.get("descriptions") or []:
            descs[f"{d['classid']}_{d.get('instanceid', '0')}"] = d
    if not files:
        return None
    return {"assets": list(assets.values()), "descriptions": descs, "total": len(assets),
            "fetched": max(p.stat().st_mtime for p in files), "file": ", ".join(p.name for p in files)}


def files_present() -> bool:
    return any(_file_inventory(g[0]) for g in GAMES)


def inventory(appid: int, ctx: int, force: bool = False) -> dict:
    f = _file_inventory(appid)
    if not configured():
        if f is None:
            raise SteamError("не задан STEAM_PROFILE и нет сохранённого файла инвентаря")
        return f
    sid = steam_id()
    key = f"steam:inv:{sid}:{appid}"
    cached = db.get(key, None)
    # из файла и из сети берём более свежий снимок
    best = max((x for x in (f, cached) if x), key=lambda x: x.get("fetched") or 0, default=None)
    # «Обновить данные» не чаще раза в 15 минут: Steam легко блокирует частые запросы
    if best and time.time() - (best.get("fetched") or 0) < (15 * 60 if force else INVENTORY_TTL):
        return best
    try:
        # после 429 Steam продлевает блокировку на каждый повтор — выжидаем паузу
        if (until := db.get("steam:cooldown", None)) and until > time.time():
            raise SteamError(f"Steam ограничил запросы инвентаря — следующая попытка после {time.strftime('%H:%M', time.localtime(until))}")
        try:
            v = _inventory(sid, appid, ctx)
        except SteamError as e:
            if "ограничил" in str(e):  # каждый новый отказ подряд — пауза вдвое длиннее, до 12 часов
                strikes = (db.get("steam:strikes", 24 * 3600) or 0) + 1
                db.put("steam:strikes", strikes)
                db.put("steam:cooldown", time.time() + min(COOLDOWN * 2 ** (strikes - 1), 12 * 3600))
            raise
        v["fetched"] = time.time()
        db.put(key, v)
        db.invalidate("steam:strikes")
        return v
    except Exception as e:  # noqa: BLE001
        if best is None:
            raise
        best = dict(best)
        # свежий файл из браузера — полноценный источник, без предупреждения
        if not best.get("file") or time.time() - best["fetched"] > FILE_STALE:
            best["stale_error"] = str(e)
        return best


# --- цены ---------------------------------------------------------------------
def _tm_prices(base: str) -> dict[str, dict]:
    def load():
        with http_client() as c:
            r = get(c, f"{base}/api/v2/prices/RUB.json")
        r.raise_for_status()
        return {i["market_hash_name"]: {"price": float(i["price"]), "volume": int(i.get("volume") or 0)}
                for i in r.json().get("items", []) if i.get("price")}

    return db.cached(f"steam:prices:tm:{base}", PRICES_TTL, load)


def _skinport_prices(appid: int) -> dict[str, dict]:
    def load():
        with http_client(headers={"User-Agent": "invest-app", "Accept-Encoding": "br"}) as c:
            r = get(c, "https://api.skinport.com/v1/items", params={"app_id": appid, "currency": "RUB", "tradable": 0})
        r.raise_for_status()
        return {i["market_hash_name"]: {"price": float(i["min_price"]), "volume": int(i.get("quantity") or 0)}
                for i in r.json() if i.get("min_price")}

    return db.cached(f"steam:prices:skinport:{appid}", PRICES_TTL, load)


def _lis_prices(slug: str) -> dict[str, dict]:
    def load():
        with http_client() as c:
            r = get(c, f"https://lis-skins.com/market_export_json/{slug}.json")
        r.raise_for_status()
        return {i["name"]: {"price_usd": float(i["price"]), "volume": int(i.get("count") or 0)}
                for i in r.json() if i.get("price")}

    usd = market.cbr_fx("usd")
    rate = usd[max(usd)]
    return {k: {"price": v["price_usd"] * rate, "volume": v["volume"]}
            for k, v in db.cached(f"steam:prices:lis:{slug}", PRICES_TTL, load).items()}


def _sources(appid: int, tm_base: str, lis_slug: str | None, warnings: list[str]) -> dict[str, dict]:
    out = {}
    loaders = {"tm": lambda: _tm_prices(tm_base), "skinport": lambda: _skinport_prices(appid)}
    if lis_slug:
        loaders["lis"] = lambda: _lis_prices(lis_slug)
    for k, fn in loaders.items():
        try:
            out[k] = fn()
        except Exception as e:  # noqa: BLE001
            warnings.append(f"Steam: цены {MARKETS[k]['name']} не загружены ({type(e).__name__})")
    return out


def _lock_until(d: dict) -> str | None:
    """Дата, после которой предмет можно продать (трейд-бан / защита обмена)."""
    for od in d.get("owner_descriptions") or []:
        txt = od.get("value") or ""
        if m := re.search(r"(?:Tradable|Marketable)(?:/Marketable)? After\s+(.+?GMT)", txt):
            try:
                return datetime.strptime(m.group(1).replace("(", "").replace(")", ""), "%b %d, %Y %H:%M:%S GMT").date().isoformat()
            except ValueError:
                return m.group(1)
    if d.get("cache_expiration"):
        try:
            return datetime.fromisoformat(d["cache_expiration"].replace("Z", "+00:00")).astimezone(timezone.utc).date().isoformat()
        except ValueError:
            return None
    return None


def summary(force: bool = False, extra: list[dict] | None = None) -> dict:
    """extra — предметы, добавленные вручную: {name, game, qty}. Считается только то, чего нет в инвентаре."""
    warnings: list[str] = []
    rows, games = [], []
    extra = extra or []
    errors: dict[str, list[str]] = {}  # одна и та же ошибка по всем играм — одним предупреждением
    for appid, ctx, gname, tm_base, lis_slug in GAMES:
        merged: dict[str, dict] = {}
        inv = None
        try:
            inv = inventory(appid, ctx, force)
        except Exception as e:  # noqa: BLE001
            errors.setdefault(str(e), []).append(gname)
        if inv and inv.get("stale_error"):
            warnings.append(f"Steam, {gname}: {inv['stale_error']}; показан инвентарь из кэша")
        if inv:
            qty: dict[str, int] = {}
            for a in inv["assets"]:
                k = f"{a['classid']}_{a.get('instanceid', '0')}"
                qty[k] = qty.get(k, 0) + int(a.get("amount") or 1)
            for k, n in qty.items():
                d = inv["descriptions"].get(k) or {}
                lock = _lock_until(d)
                # продаваемые: на рынке сейчас или станут после окончания трейд-бана
                # (market_marketable_restriction есть почти у всех предметов, включая медали, — не признак)
                if not (d.get("marketable") or lock):
                    continue
                name = d.get("market_hash_name") or d.get("name")
                m = merged.setdefault(name, {"name": name, "game": gname, "qty": 0, "manual": 0, "lock": None,
                                             "icon": d.get("icon_url"), "type": d.get("type", "")})
                m["qty"] += n
                if lock and (not m["lock"] or lock > m["lock"]):
                    m["lock"] = lock
        for e in extra:
            if e.get("game") != gname or not e.get("name"):
                continue
            m = merged.setdefault(e["name"], {"name": e["name"], "game": gname, "qty": 0, "manual": 0,
                                              "lock": None, "icon": None, "type": ""})
            add = max(0, int(e.get("qty") or 0) - m["qty"])  # то, что инвентарь уже показал, не задваиваем
            m["manual"] += add
            m["qty"] += add
        merged = {k: m for k, m in merged.items() if m["qty"] > 0}
        if not merged:
            if inv:
                games.append({"game": gname, "items": 0, "value": 0.0, "net": 0.0, "fetched": inv.get("fetched"),
                              "file": inv.get("file")})
            continue
        src = _sources(appid, tm_base, lis_slug, warnings)
        g_value = g_net = 0.0
        for m in merged.values():
            prices = {k: s_[m["name"]] for k, s_ in src.items() if m["name"] in s_}
            m["prices"] = {k: p["price"] for k, p in prices.items()}
            m["listings"] = sum(p["volume"] for p in prices.values())
            if prices:
                m["price"] = statistics.median(m["prices"].values())
                # продать дороже медианы нереально: дорогой лот на одной площадке просто никто не купит
                net = {k: min(p["price"], m["price"]) * (1 - MARKETS[k]["fee"]) for k, p in prices.items()}
                best = max(net, key=net.get)
                m["net_price"] = net[best]
                m["net_market"] = best
            else:
                m["price"] = m["net_price"] = m["net_market"] = None
            m["value"] = (m["price"] or 0) * m["qty"]
            m["net"] = (m["net_price"] or 0) * m["qty"]
            m["illiquid"] = m["price"] is None or m["listings"] < m["qty"]
            g_value += m["value"]
            g_net += m["net"]
            rows.append(m)
        games.append({"game": gname, "items": sum(m["qty"] for m in merged.values()),
                      "value": g_value, "net": g_net, "fetched": inv.get("fetched") if inv else None,
                      "inventory": inv is not None, "file": inv.get("file") if inv else None})
    warnings += [f"Steam ({', '.join(g)}): {msg}" for msg, g in errors.items()]
    rows.sort(key=lambda r: -r["value"])
    return {
        "rows": rows,
        "games": games,
        "total_rub": sum(g["value"] for g in games),
        "net_rub": sum(g["net"] for g in games),
        "markets": MARKETS,
        "inventory_ok": any(g.get("inventory", True) and g.get("fetched") for g in games),
        "warnings": warnings,
    }


def search(game: str, q: str, limit: int = 12) -> list[dict]:
    """Подсказка названий для ручного добавления — по прайс-листу Market.CSGO нужной игры."""
    g = next((x for x in GAMES if x[2] == game), None)
    if not g or len(q.strip()) < 2:
        return []
    words = q.lower().split()
    out = []
    for name, p in _tm_prices(g[3]).items():
        if all(w in name.lower() for w in words):
            out.append({"name": name, "price": p["price"]})
    out.sort(key=lambda x: (len(x["name"]), x["name"]))
    return out[:limit]
