"""Доходность: XIRR, TWR, сравнение по периодам."""
from __future__ import annotations

from datetime import date, timedelta

PERIODS = [
    ("all", "Всё время", None),
    ("5y", "5 лет", 365 * 5),
    ("3y", "3 года", 365 * 3),
    ("1y", "1 год", 365),
    ("ytd", "С начала года", "ytd"),
    ("6m", "6 месяцев", 182),
    ("3m", "3 месяца", 91),
    ("1m", "1 месяц", 30),
]


def xirr(flows: list[tuple[str, float]]) -> float | None:
    """Внутренняя норма доходности, % годовых (доля). flows: (дата ISO, сумма; вложение < 0)."""
    fl = [(date.fromisoformat(d), a) for d, a in flows if a]
    if len(fl) < 2 or not any(a > 0 for _, a in fl) or not any(a < 0 for _, a in fl):
        return None
    t0 = min(d for d, _ in fl)
    ts = [((d - t0).days / 365.0, a) for d, a in fl]
    if max(t for t, _ in ts) < 1 / 365:
        return None

    def npv(r):
        return sum(a / (1 + r) ** t for t, a in ts)

    lo, hi = -0.9999, 10.0
    f_lo, f_hi = npv(lo), npv(hi)
    if f_lo * f_hi > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        f_mid = npv(mid)
        if abs(f_mid) < 1e-7:
            break
        if f_lo * f_mid < 0:
            hi, f_hi = mid, f_mid
        else:
            lo, f_lo = mid, f_mid
    return (lo + hi) / 2


def period_start(key: str, first: str, today: str) -> str:
    spec = dict((k, v) for k, _, v in PERIODS)[key]
    if spec is None:
        return first
    t = date.fromisoformat(today)
    s = date(t.year - 1, 12, 31) if spec == "ytd" else t - timedelta(days=spec)
    return max(s.isoformat(), first)


def annualize(r: float | None, days: int) -> float | None:
    if r is None or days < 365:
        return None
    return (1 + r) ** (365 / days) - 1


def period_table(days, value, flows, twr, benches: dict[str, list[float | None]]) -> list[dict]:
    """Доходность портфеля и бенчмарков по стандартным периодам."""
    if not days:
        return []
    first, today = days[0], days[-1]
    idx = {d: i for i, d in enumerate(days)}
    # начало — первый день, когда в портфеле были деньги
    first_nonzero = next((d for d, v in zip(days, value) if v > 1), first)
    out = []
    for key, label, _ in PERIODS:
        s = period_start(key, first_nonzero, today)
        i0, i1 = idx[s], len(days) - 1
        n_days = (date.fromisoformat(today) - date.fromisoformat(s)).days
        r = twr[i1] / twr[i0] - 1 if twr[i0] else None
        fl = [(s, -value[i0])] if value[i0] else []
        fl += [(days[i], -flows[i]) for i in range(i0 + 1, i1 + 1) if flows[i]]
        fl.append((today, value[i1]))
        profit = value[i1] - value[i0] - sum(flows[i0 + 1: i1 + 1])
        row = {
            "key": key, "label": label, "start": s, "days": n_days,
            "twr": r, "twr_ann": annualize(r, n_days),
            "xirr": xirr(fl), "profit": profit,
            "value_start": value[i0], "value_end": value[i1],
            "net_flows": sum(flows[i0 + 1: i1 + 1]),
            "bench": {},
        }
        for code, ser in benches.items():
            b0, b1 = ser[i0], ser[i1]
            if not b0 or not b1:
                row["bench"][code] = None
                continue
            br = b1 / b0 - 1
            # «если бы те же деньги шли в индекс»
            units = value[i0] / b0 if value[i0] else 0.0
            for i in range(i0 + 1, i1 + 1):
                if flows[i] and ser[i]:
                    units += flows[i] / ser[i]
            sim = units * b1
            row["bench"][code] = {"ret": br, "ann": annualize(br, n_days), "sim_value": sim,
                                  "diff": (r - br) if r is not None else None}
        out.append(row)
    return out


def simulate(value0: float, flows: list[float], bench: list[float | None]) -> list[float | None]:
    """Стоимость гипотетического портфеля, в который шли те же пополнения, но в индекс."""
    units, out = 0.0, []
    for i, (f, b) in enumerate(zip(flows, bench)):
        if b:
            if i == 0 and value0:
                units += value0 / b
            if f:
                units += f / b
            out.append(units * b)
        else:
            out.append(None)
    return out
