"""Восстановление портфеля по операциям и аналитика."""
from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from . import dohod, market
from .metrics import xirr
from .tinvest import TInvest, q

T = "OPERATION_TYPE_"
EXT_IN = {T + x for x in ("INPUT", "INP_MULTI", "INPUT_SWIFT", "INPUT_ACQUIRING")}
EXT_OUT = {T + x for x in ("OUTPUT", "OUT_MULTI", "OUTPUT_SWIFT", "OUTPUT_ACQUIRING", "OUTPUT_PENALTY")}
SEC_IN = {T + "INPUT_SECURITIES"}
SEC_OUT = {T + "OUTPUT_SECURITIES"}
BUY = {T + x for x in ("BUY", "BUY_CARD", "BUY_MARGIN", "DELIVERY_BUY")}
SELL = {T + x for x in ("SELL", "SELL_CARD", "SELL_MARGIN", "DELIVERY_SELL")}
DIV = {T + "DIVIDEND", T + "DIV_EXT", T + "DIVIDEND_TRANSFER"}
DIV_TAX = {T + "DIVIDEND_TAX", T + "DIVIDEND_TAX_PROGRESSIVE"}
COUPON = {T + "COUPON"}
COUPON_TAX = {T + "BOND_TAX", T + "BOND_TAX_PROGRESSIVE", T + "TAX_CORRECTION_COUPON"}
REPAY = {T + "BOND_REPAYMENT", T + "BOND_REPAYMENT_FULL"}
# операции, деньги по которым идут не на брокерский счёт, а на карту
OFF_ACCOUNT = {T + "DIV_EXT", T + "BUY_CARD", T + "SELL_CARD"}
FEES = {T + x for x in ("BROKER_FEE", "SERVICE_FEE", "MARGIN_FEE", "SUCCESS_FEE", "TRACK_MFEE", "TRACK_PFEE",
                        "OTHER_FEE", "CASH_FEE", "OUT_FEE", "OUT_STAMP_DUTY", "ADVICE_FEE", "FUNDING")}
NDFL = 0.13

CURRENCY_TICKERS = {"USD000UTSTOM": "usd", "USD000000TOD": "usd", "EUR_RUB__TOM": "eur", "EUR_RUB__TOD": "eur",
                    "CNYRUB_TOM": "cny", "CNYRUB_TOD": "cny", "HKDRUB_TOM": "hkd", "RUB000UTSTOM": "rub"}

TYPE_NAMES = {"share": "Акции", "etf": "Фонды", "bond": "Облигации", "currency": "Валюта",
              "futures": "Фьючерсы", "dfa": "ЦФА", "cash": "Деньги"}


def msk_date(s: str) -> str:
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return (dt.astimezone(timezone.utc) + timedelta(hours=3)).date().isoformat()


def currency_of_ticker(ticker: str) -> str:
    return CURRENCY_TICKERS.get(ticker, ticker[:3].lower())


@dataclass
class Op:
    date: str
    ts: str
    account: str
    type: str
    uid: str
    ticker: str
    name: str
    itype: str
    currency: str
    amount: float  # в валюте операции
    qty: float     # штук, со знаком изменения позиции
    price: float
    rub: float = 0.0  # amount в рублях


@dataclass
class Instrument:
    uid: str
    ticker: str
    name: str
    itype: str
    currency: str = "rub"
    nominal: float = 0.0
    lot: int = 1
    figi: str = ""
    class_code: str = ""
    brand: dict | None = None  # фирменные цвета из T-Invest API: logoBaseColor, textColor


@dataclass
class PosStats:
    qty: float = 0.0
    cost: float = 0.0          # себестоимость текущего остатка, ₽ (средняя)
    bought: float = 0.0        # всего куплено, ₽
    sold: float = 0.0          # всего продано/выведено, ₽
    realized: float = 0.0
    dividends: float = 0.0     # брутто
    div_tax: float = 0.0
    coupons: float = 0.0
    fees: float = 0.0
    first: str | None = None
    flows: list = field(default_factory=list)  # (date, amount) для XIRR позиции


class Model:
    """Все данные по выбранным счетам."""

    def __init__(self, ti: TInvest, account_ids: list[str] | None = None, force: bool = False):
        self.ti = ti
        self.all_accounts = ti.accounts(force)
        self.accounts = [a for a in self.all_accounts if not account_ids or a["id"] in account_ids]
        self.force = force
        self.today = (datetime.now(timezone.utc) + timedelta(hours=3)).date().isoformat()
        self.warnings: list[str] = []
        self._load_ops()
        self._load_portfolios()
        self._load_instruments()
        self._load_splits()

    # ------------------------------------------------------------------ загрузка
    def _load_ops(self):
        ops: list[Op] = []
        self.instr_uid: dict[str, str] = {}
        for a in self.accounts:
            for o in self.ti.operations(a["id"], a.get("openedDate"), self.force):
                t = o["type"]
                pay = o.get("payment") or {}
                cur = (pay.get("currency") or "rub").lower()
                qty = float(o.get("quantityDone") or 0) or float(o.get("quantity") or 0)
                if t in BUY or t in SEC_IN:
                    sq = qty
                elif t in SELL or t in SEC_OUT:
                    sq = -qty
                else:
                    sq = 0.0
                iuid = o.get("instrumentUid") or ""
                puid = o.get("positionUid") or iuid
                if iuid:
                    self.instr_uid.setdefault(puid, iuid)  # операции идут от новых к старым
                ops.append(Op(
                    date=msk_date(o["date"]), ts=o["date"], account=a["id"], type=t,
                    uid=puid,
                    ticker=o.get("ticker", ""), name=o.get("name", ""), itype=o.get("instrumentType", ""),
                    currency=cur, amount=q(pay), qty=sq, price=q(o.get("price")),
                ))
        ops.sort(key=lambda x: (x.ts, x.type not in BUY))  # покупки раньше продаж в ту же секунду
        self.ops = ops
        self.first_day = ops[0].date if ops else self.today
        self.fx_cache: dict[str, dict] = {}
        for op in ops:
            op.rub = op.amount * self.fx(op.currency, op.date)

    def fx(self, cur: str, d: str) -> float:
        cur = (cur or "rub").lower()
        if cur in ("rub", ""):
            return 1.0
        if cur not in self.fx_cache:
            s = market.cbr_fx(cur)
            self.fx_cache[cur] = {"s": s, "keys": sorted(s)}
        c = self.fx_cache[cur]
        if not c["keys"]:
            return 1.0
        import bisect
        i = bisect.bisect_right(c["keys"], d) - 1
        return c["s"][c["keys"][max(i, 0)]]

    def _load_instruments(self):
        """Справочник инструментов. Позиции с одним ISIN (разные режимы торгов,
        заблокированные классы, FinEx) склеиваются в одну."""
        puids = {op.uid for op in self.ops if op.uid and op.itype not in ("", "currency")}
        puids |= {u for u, c in self.current.items() if c["itype"] != "currency"}

        def one(uid):
            return uid, self.ti.instrument(self.instr_uid.get(uid, uid)) or {}

        with ThreadPoolExecutor(6) as ex:
            infos = dict(ex.map(one, puids))

        import re as _re
        tick = {}
        for op in self.ops:
            tick.setdefault(op.uid, op.ticker)
        for u, c in self.current.items():
            tick.setdefault(u, c.get("ticker") or "")

        def key(u):
            isin = infos[u].get("isin")
            if not isin and _re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}\d", tick.get(u) or ""):
                isin = tick[u]  # заблокированные классы: тикер = ISIN
            return isin or u

        key_of = {u: key(u) for u in puids}
        # представитель группы: позиция из текущего портфеля, иначе самая свежая по операциям
        last_seen: dict[str, str] = {}
        for op in self.ops:
            if op.uid in key_of:
                last_seen[op.uid] = op.ts
        groups: dict[str, list[str]] = defaultdict(list)
        for u, k in key_of.items():
            groups[k].append(u)
        self.instr: dict[str, Instrument] = {}
        new_iuid: dict[str, str] = {}
        for k, members in groups.items():
            rep = max(members, key=lambda u: (u in self.current and self.current[u]["qty"] > 0,
                                             u in self.current, last_seen.get(u, "")))
            info = infos[rep]
            op = next((o for o in reversed(self.ops) if o.uid == rep), None)
            self.instr[k] = Instrument(
                uid=k,
                ticker=info.get("ticker") or (op.ticker if op else "") or self.current.get(rep, {}).get("ticker", ""),
                name=info.get("name") or (op.name if op else ""),
                itype=info.get("instrumentType") or (op.itype if op else ""),
                currency=(info.get("currency") or (op.currency if op else "rub")).lower(),
                nominal=q(info.get("nominal")) if info.get("nominal") else 0.0,
                lot=int(info.get("lot") or 1),
                figi=info.get("figi", ""),
                class_code=info.get("classCode", ""),
                brand=info.get("brand"),
            )
            new_iuid[k] = self.instr_uid.get(rep, rep)
        self.instr_uid.update(new_iuid)
        for op in self.ops:
            if op.uid in key_of:
                op.uid = key_of[op.uid]
        merged: dict[str, dict] = {}
        for u, c in self.current.items():
            k = key_of.get(u, u)
            if k in merged:
                m = merged[k]
                m["qty"] += c["qty"]
                m["avg_sum"] += c["avg_sum"]
                m["blocked"] = m["blocked"] or c["blocked"]
                for a, qn in c["accounts"].items():
                    m["accounts"][a] = m["accounts"].get(a, 0) + qn
                if c["price"] and (not m["price"] or c["qty"] > 0):
                    m["price"], m["cur"] = c["price"], c["cur"]
            else:
                merged[k] = dict(c, accounts=dict(c["accounts"]))
        self.current = merged

    def _load_splits(self):
        """Сплиты/консолидации: синтетические операции SPLIT (qty = множитель количества)."""
        try:
            splits = market.moex_splits()
        except Exception as e:  # noqa: BLE001
            self.warnings.append(f"Не удалось загрузить сплиты: {e}")
            return
        self.splits: dict[str, list[tuple[str, float]]] = {}
        added = []
        for uid, ins in self.instr.items():
            evs = splits.get(ins.ticker)
            if not evs:
                continue
            first = next((o.date for o in self.ops if o.uid == uid), None)
            for d, k in evs:
                if first and d > first:
                    self.splits.setdefault(uid, []).append((d, k))
                    added.append(Op(date=d, ts=d + "T00:00:00Z", account="", type="SPLIT", uid=uid,
                                    ticker=ins.ticker, name=ins.name, itype=ins.itype, currency=ins.currency,
                                    amount=0.0, qty=k, price=0.0))
        if added:
            self.ops.extend(added)
            self.ops.sort(key=lambda x: (x.ts, x.type not in BUY))

    def _load_portfolios(self):
        self.portfolios = {}
        for a in self.accounts:
            try:
                self.portfolios[a["id"]] = self.ti.portfolio(a["id"], self.force)
            except Exception as e:  # noqa: BLE001
                self.warnings.append(f"Портфель {a.get('name')}: {e}")
        # текущие позиции по uid (сумма по счетам)
        cur: dict[str, dict] = {}
        self.broker_total = 0.0
        for acc, p in self.portfolios.items():
            self.broker_total += q(p.get("totalAmountPortfolio"))
            for x in p.get("positions", []):
                uid = x.get("positionUid") or x.get("instrumentUid")
                if x.get("instrumentUid"):
                    self.instr_uid[uid] = x["instrumentUid"]
                c = cur.setdefault(uid, {"qty": 0.0, "price": 0.0, "cur": "rub", "avg_sum": 0.0,
                                         "ticker": x.get("ticker"), "itype": x.get("instrumentType"),
                                         "blocked": False, "accounts": {}})
                qty = q(x.get("quantity"))
                c["qty"] += qty
                c["accounts"][acc] = qty
                price = x.get("currentPrice") or {}
                c["price"] = q(price) or c["price"]
                c["cur"] = (price.get("currency") or c["cur"]).lower()
                c["avg_sum"] += q(x.get("averagePositionPrice")) * qty
                c["blocked"] = c["blocked"] or bool(x.get("blocked"))
        self.current = cur

    # ------------------------------------------------------------------ цены
    def _price_series(self, uid: str, start: str, end: str) -> dict[str, float]:
        """Цены за штуку в валюте инструмента: свечи + цены сделок как запасной вариант."""
        ins = self.instr.get(uid)
        s: dict[str, float] = {}
        icur = ins.currency if ins else "rub"
        for op in self.ops:
            if op.uid == uid and op.price > 0 and op.qty:
                s.setdefault(op.date, op.price * self.fx(op.currency, op.date) / self.fx(icur, op.date))
        try:
            candles = self.ti.daily_closes(self.instr_uid.get(uid, uid), date.fromisoformat(start), date.fromisoformat(end))
        except Exception:  # noqa: BLE001
            candles = {}
        mult = 1.0
        if ins and ins.itype == "bond":
            # свечи облигаций в % от номинала: калибруем по ценам сделок, иначе по номиналу
            ratios = sorted(s[d] / candles[d] for d in s if candles.get(d))
            if ratios:
                mult = ratios[len(ratios) // 2]
            else:
                mult = (ins.nominal or 1000) / 100
        candles = {d: v * mult for d, v in candles.items() if v}
        for sd, k in getattr(self, "splits", {}).get(uid, []):
            pre = [d for d in candles if d < sd]
            post = [d for d in candles if d >= sd]
            if not pre or not post:
                continue
            jump = candles[max(pre)] / candles[min(post)]
            # сырые цены прыгают в k раз; если прыжка нет — история скорректирована брокером
            import math
            if abs(math.log(jump)) < abs(math.log(k)) / 2:
                for d in pre:
                    candles[d] *= k
        s.update(candles)
        c = self.current.get(uid)
        if c and c["price"] > 0:
            s[self.today] = c["price"]
        return s

    # ------------------------------------------------------------------ расчёт
    def build(self) -> dict:
        days = []
        d = date.fromisoformat(self.first_day)
        end = date.fromisoformat(self.today)
        while d <= end:
            days.append(d.isoformat())
            d += timedelta(days=1)
        idx = {d: i for i, d in enumerate(days)}
        n = len(days)

        # изменения позиций и денег по дням
        qty_delta: dict[str, list[float]] = defaultdict(lambda: [0.0] * n)
        cash_delta: dict[str, list[float]] = defaultdict(lambda: [0.0] * n)
        sec_flows: list[tuple[int, str, float]] = []
        flows = [0.0] * n
        for op in self.ops:
            i = idx[op.date]
            if op.type == "SPLIT":
                held = sum(qty_delta[op.uid][: i + 1]) if op.uid in qty_delta else 0.0
                if held:
                    qty_delta[op.uid][i] += held * (op.qty - 1)
                continue
            if op.type not in OFF_ACCOUNT:
                cash_delta[op.currency][i] += op.amount
            if op.itype == "currency":
                cash_delta[currency_of_ticker(op.ticker)][i] += op.qty
            elif op.qty and op.itype != "futures":
                qty_delta[op.uid][i] += op.qty
            if op.type in EXT_IN or op.type in EXT_OUT:
                flows[i] += op.rub
            elif op.type in OFF_ACCOUNT:
                flows[i] -= op.rub  # дивиденды на карту = вывод; покупка с карты = ввод
            elif op.type in SEC_IN or op.type in SEC_OUT:
                sec_flows.append((i, op.uid, op.qty))
            if op.type in (T + "BOND_REPAYMENT_FULL",) and self.instr.get(op.uid, Instrument("", "", "", "")).itype == "bond":
                pass  # обнуление ниже, когда известен остаток

        # погашение облигаций: позиция обнуляется
        for op in self.ops:
            ins = self.instr.get(op.uid)
            if op.type == T + "BOND_REPAYMENT_FULL" and ins and ins.itype == "bond":
                held = sum(qty_delta[op.uid][: idx[op.date] + 1])
                if held > 0:
                    qty_delta[op.uid][idx[op.date]] -= held

        # стоимость по дням
        value = [0.0] * n
        self.price_cache: dict[str, list] = {}
        uids = [u for u in qty_delta if any(qty_delta[u])]

        def series(uid):
            dq = qty_delta[uid]
            first = next(i for i, v in enumerate(dq) if v)
            return uid, self._price_series(uid, days[first], self.today)

        with ThreadPoolExecutor(4) as ex:
            prices = dict(ex.map(series, uids))

        unpriced = []
        for uid in uids:
            ins = self.instr.get(uid)
            pser = prices.get(uid) or {}
            px = market.ffill(pser, days)
            # до первой известной цены — берём первую известную
            first_px = next((p for p in px if p is not None), None)
            if first_px is None:
                unpriced.append(ins.ticker if ins else uid)
            cur = ins.currency if ins else "rub"
            fx = market.ffill(market.cbr_fx(cur), days) if cur != "rub" else None
            held = 0.0
            self.price_cache[uid] = px
            for i in range(n):
                held += qty_delta[uid][i]
                if abs(held) < 1e-9:
                    continue
                p = px[i] if px[i] is not None else (first_px or 0.0)
                rate = (fx[i] or 1.0) if fx else 1.0
                value[i] += held * p * rate
        if unpriced:
            self.warnings.append("Нет цен для: " + ", ".join(sorted(set(unpriced))))

        for cur, dl in cash_delta.items():
            fx = market.ffill(market.cbr_fx(cur), days) if cur != "rub" else None
            bal = 0.0
            for i in range(n):
                bal += dl[i]
                if bal:
                    value[i] += bal * (((fx[i] or 1.0) if fx else 1.0))

        # ввод/вывод бумаг — поток по рыночной цене
        for i, uid, qn in sec_flows:
            ins = self.instr.get(uid)
            px = self.price_cache.get(uid)
            p = (px[i] if px and px[i] is not None else 0.0) if px else 0.0
            cur = ins.currency if ins else "rub"
            flows[i] += qn * p * self.fx(cur, days[i])

        # последняя точка — фактическая оценка брокера
        if self.portfolios and len(self.accounts) and value:
            self.reconstructed_today = value[-1]
            value[-1] = self.broker_total

        # TWR
        twr = [100.0] * n
        for i in range(1, n):
            base = value[i - 1] + flows[i]
            r = value[i] / base - 1 if base > 1 else 0.0
            if r < -0.95 or r > 3:  # защита от артефактов оценки
                r = 0.0
            twr[i] = twr[i - 1] * (1 + r)
        invested = []
        acc = 0.0
        for f in flows:
            acc += f
            invested.append(acc)

        self.days, self.value, self.flows, self.twr, self.invested = days, value, flows, twr, invested
        return {"days": days, "value": value, "flows": flows, "twr": twr, "invested": invested}

    # ------------------------------------------------------------------ сводки
    def by_year(self) -> list[dict]:
        rows: dict[str, dict] = defaultdict(lambda: defaultdict(float))
        for op in self.ops:
            y = op.date[:4]
            r = rows[y]
            if op.type in EXT_IN:
                r["deposits"] += op.rub
            elif op.type in EXT_OUT:
                r["withdrawals"] += -op.rub
            elif op.type in DIV:
                r["dividends"] += op.rub
            elif op.type in DIV_TAX:
                r["div_tax"] += -op.rub
            elif op.type in COUPON:
                r["coupons"] += op.rub
            elif op.type in COUPON_TAX:
                r["coupon_tax"] += -op.rub
            elif op.type in FEES:
                r["fees"] += -op.rub
            elif op.type.startswith(T + "TAX") or op.type.startswith(T + "BENEFIT_TAX"):
                r["other_tax"] += -op.rub
        # стоимость на конец года
        vals = {}
        if getattr(self, "days", None):
            for d, v in zip(self.days, self.value):
                vals[d[:4]] = v
        out = []
        for y in sorted(rows):
            r = rows[y]
            out.append({
                "year": y,
                "deposits": r["deposits"], "withdrawals": r["withdrawals"],
                "net_invested": r["deposits"] - r["withdrawals"],
                "dividends": r["dividends"], "div_tax": r["div_tax"],
                "dividends_net": r["dividends"] - r["div_tax"],
                "coupons": r["coupons"], "coupon_tax": r["coupon_tax"],
                "fees": r["fees"], "other_tax": r["other_tax"],
                "value_end": vals.get(y),
            })
        return out

    def dividends_by_ticker_year(self) -> dict:
        res: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        for op in self.ops:
            if op.type in DIV or op.type in COUPON:
                ins = self.instr.get(op.uid)
                res[ins.ticker if ins else op.ticker or op.name][op.date[:4]] += op.rub
        return {k: dict(v) for k, v in res.items()}

    def dividend_events(self) -> list[dict]:
        out = []
        for op in self.ops:
            if op.type in DIV or op.type in DIV_TAX or op.type in COUPON or op.type in COUPON_TAX:
                ins = self.instr.get(op.uid)
                out.append({"date": op.date, "ticker": ins.ticker if ins else op.ticker, "name": op.name,
                            "type": "coupon" if op.type in COUPON else "coupon_tax" if op.type in COUPON_TAX
                            else "tax" if op.type in DIV_TAX else "dividend",
                            "amount": op.rub, "account": op.account})
        return out

    def positions(self) -> list[dict]:
        st: dict[str, PosStats] = defaultdict(PosStats)
        for op in self.ops:
            if not op.uid or op.itype in ("currency", ""):
                continue
            p = st[op.uid]
            if op.type == "SPLIT":
                p.qty *= op.qty
                continue
            if op.type in BUY or op.type in SEC_IN:
                amt = -op.rub if op.type in BUY else self._mkt_value(op)
                p.qty += op.qty
                p.cost += amt
                p.bought += amt
                p.flows.append((op.date, -amt))
                p.first = p.first or op.date
            elif op.type in SELL or op.type in SEC_OUT:
                amt = op.rub if op.type in SELL else self._mkt_value(op)
                q_ = -op.qty
                avg = p.cost / p.qty if p.qty > 1e-12 else 0.0
                part = avg * min(q_, p.qty) if p.qty > 0 else 0.0
                p.realized += amt - part
                p.cost -= part
                p.qty -= q_
                p.sold += amt
                p.flows.append((op.date, amt))
                if p.qty < 1e-9:
                    p.qty, p.cost = 0.0, 0.0
            elif op.type in REPAY:
                p.sold += op.rub
                p.realized += op.rub - (p.cost if op.type.endswith("FULL") and op.itype == "bond" else 0)
                if op.type.endswith("FULL") and op.itype == "bond":
                    p.qty, p.cost = 0.0, 0.0
                p.flows.append((op.date, op.rub))
            elif op.type in DIV:
                p.dividends += op.rub
                p.flows.append((op.date, op.rub))
            elif op.type in DIV_TAX:
                p.div_tax += -op.rub
                p.flows.append((op.date, op.rub))
            elif op.type in COUPON:
                p.coupons += op.rub
                p.flows.append((op.date, op.rub))
            elif op.type in COUPON_TAX:
                p.div_tax += -op.rub
                p.flows.append((op.date, op.rub))
            elif op.type in FEES:
                p.fees += -op.rub
                p.flows.append((op.date, op.rub))

        total_value = sum(self._cur_value(uid) for uid in self.current)
        rows = []
        uids = set(st) | {u for u, c in self.current.items() if c["itype"] not in ("currency",)}
        for uid in uids:
            ins = self.instr.get(uid)
            c = self.current.get(uid)
            if c and c["itype"] == "currency":
                continue
            if ins is None:
                info = self.ti.instrument(self.instr_uid.get(uid, uid)) or {}
                ins = Instrument(uid, info.get("ticker") or (c or {}).get("ticker", "?"), info.get("name", ""),
                                 (c or {}).get("itype", ""), (info.get("currency") or "rub").lower(),
                                 brand=info.get("brand"))
            p = st.get(uid, PosStats())
            qty = c["qty"] if c else 0.0
            value = self._cur_value(uid)
            price = c["price"] if c else 0.0
            avg_broker = (c["avg_sum"] / c["qty"]) if c and c["qty"] else None
            unreal = value - p.cost if qty else 0.0
            income = p.dividends - p.div_tax + p.coupons
            total = value + p.sold + income - p.bought - p.fees
            fl = list(p.flows)
            if value:
                fl.append((self.today, value))
            irr = xirr(fl) if len(fl) >= 2 else None
            rows.append({
                "uid": uid, "ticker": ins.ticker, "name": ins.name, "type": ins.itype,
                "currency": ins.currency, "qty": qty, "price": price,
                "avg_price": avg_broker, "avg_price_rub": (p.cost / qty) if qty and p.cost else None,
                "value": value, "weight": value / total_value if total_value else 0.0,
                "cost": p.cost if qty else 0.0, "unrealized": unreal,
                "price_change": (price / avg_broker - 1) if avg_broker and price else None,
                "realized": p.realized, "dividends": p.dividends, "div_tax": p.div_tax,
                "coupons": p.coupons, "fees": p.fees, "bought": p.bought, "sold": p.sold,
                "total_pnl": total, "xirr": irr, "first": p.first, "open": qty > 0,
                "blocked": bool(c and c["blocked"]),
                "logo_bg": (ins.brand or {}).get("logoBaseColor"),
                "logo_fg": (ins.brand or {}).get("textColor"),
                "accounts": (c or {}).get("accounts", {}),
                "recon_qty": p.qty,
            })
        rows.sort(key=lambda r: (-r["value"], -abs(r["total_pnl"])))
        return rows

    def _cur_value(self, uid: str) -> float:
        c = self.current.get(uid)
        if not c:
            return 0.0
        return c["qty"] * c["price"] * self.fx(c["cur"], self.today)

    def _mkt_value(self, op: Op) -> float:
        px = getattr(self, "price_cache", {}).get(op.uid)
        days = getattr(self, "days", None)
        if px and days:
            i = days.index(op.date) if op.date in days else None
            if i is not None and px[i] is not None:
                ins = self.instr.get(op.uid)
                return abs(op.qty) * px[i] * self.fx(ins.currency if ins else "rub", op.date)
        return 0.0

    def cash(self) -> dict[str, float]:
        out: dict[str, float] = defaultdict(float)
        for uid, c in self.current.items():
            if c["itype"] == "currency":
                out[currency_of_ticker(c["ticker"] or "")] += c["qty"]
        return dict(out)

    # ------------------------------------------------------------------ прогноз дивидендов
    def future_dividends(self, positions: list[dict]) -> dict:
        items = []
        growth = {}
        for r in positions:
            if not r["open"] or r["type"] != "share":
                continue
            d = dohod.dividends(r["ticker"])
            if not d:
                continue
            g = dohod.dps_growth(d)
            growth[r["ticker"]] = g
            horizon = (date.fromisoformat(self.today) + timedelta(days=366)).isoformat()
            fwd = sum(f["dps"] or 0 for f in d["forecast"]
                      if f["record_date"] and self.today <= f["record_date"] <= horizon)
            r["fwd_dps"] = fwd or None
            r["fwd_yield"] = fwd / r["price"] if fwd and r["price"] else None
            r["yield_on_cost"] = fwd / r["avg_price_rub"] if fwd and r.get("avg_price_rub") else None
            r["dps_cagr"] = g.get("cagr")
            r["dps_cagr_years"] = g.get("cagr_years")
            r["dps_history"] = g.get("history")
            r["dohod_brief"] = d.get("brief")
            horizon = (date.fromisoformat(self.today) + timedelta(days=366)).isoformat()
            for f in d["forecast"]:
                if not f["dps"] or not f["record_date"] or not (self.today <= f["record_date"] <= horizon):
                    continue
                gross = f["dps"] * r["qty"]
                items.append({"ticker": r["ticker"], "name": r["name"], "record_date": f["record_date"],
                              "dps": f["dps"], "qty": r["qty"], "gross": gross, "net": gross * (1 - NDFL)})
        items.sort(key=lambda x: x["record_date"] or "9999")
        return {"items": items, "total_gross": sum(i["gross"] for i in items),
                "total_net": sum(i["net"] for i in items), "source": "dohod.ru"}

    def account_stats(self) -> dict[str, dict]:
        """По каждому счёту: оценка брокера, чистые пополнения и заработок."""
        out = {}
        for a in self.accounts:
            acc = a["id"]
            net_in = 0.0
            for op in self.ops:
                if op.account != acc:
                    continue
                if op.type in EXT_IN or op.type in EXT_OUT:
                    net_in += op.rub
                elif op.type in OFF_ACCOUNT:
                    net_in -= op.rub
            p = self.portfolios.get(acc) or {}
            value = q(p.get("totalAmountPortfolio"))
            out[acc] = {"value": value, "net_in": net_in, "profit": value - net_in}
        return out

    # ------------------------------------------------------------------ сверка
    def reconciliation(self, positions: list[dict]) -> list[dict]:
        out = []
        for r in positions:
            if r["type"] in ("futures", "currency"):
                continue
            if abs(r["qty"] - r["recon_qty"]) > 1e-6:
                out.append({"ticker": r["ticker"], "broker_qty": r["qty"], "ops_qty": r["recon_qty"]})
        return out
