"""Agrupa las opciones de la cartera en estrategias y las separa de las acciones.

Entrada: las filas de posiciones de ibkr.py. Las opciones llevan además `right` (C/P),
`strike`, `expiry` (AAAAMMDD), `multiplier`, `under_con_id` y `underlying`.

Las patas de cada subyacente se descomponen en este orden (de la estructura más completa a
la más simple), repartiendo cantidades cuando una pata participa en varias estrategias:

  1. ZEBRA (2 calls compradas por 1 vendida a strike mayor, mismo vencimiento; o con puts)
  2. Spreads verticales (mismo vencimiento y tipo, strikes más próximos)
  3. Combinaciones de verticales: caja, cóndor de hierro (o inverso), mariposa de hierro, mariposa
  4. Calendarios y diagonales (mismo tipo, distinto vencimiento)
  5. Straddles y strangles (call y put del mismo signo y vencimiento)
  6. Con acciones: collar, call cubierta, put protectora
  7. Patas sueltas: put vendida, call descubierta, call/put comprada
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict

EPS = 1e-9


class Leg:
    """Una posición de opción con la cantidad que queda por asignar a estrategias."""

    def __init__(self, row: dict):
        self.row = row
        self.right = row["right"]
        self.strike = float(row["strike"])
        self.expiry = row["expiry"]
        self.mult = float(row.get("multiplier") or 100)
        self.sign = 1 if row["qty"] > 0 else -1
        self.left = abs(row["qty"])          # contratos aún sin asignar

    @property
    def long(self) -> bool:
        return self.sign > 0

    def take(self, n: float) -> dict:
        """Saca n contratos de esta pata (con su parte de coste, valor y P&G)."""
        self.left -= n
        f = n / abs(self.row["qty"])
        part = lambda k: None if self.row.get(k) is None else self.row[k] * f
        return {"right": self.right, "strike": self.strike, "expiry": self.expiry, "qty": self.sign * n,
                "price": self.row.get("price"), "avg_price": self.row.get("avg_price"),
                "label": self.row.get("label"), "cost": part("cost"), "value": part("value"), "pnl": part("pnl"),
                "mult": self.mult}


def _avail(legs, **kw):
    return [l for l in legs if l.left > EPS and all(getattr(l, k) == v for k, v in kw.items())]


def _dte(expiry: str, today: dt.date) -> int | None:
    try:
        return (dt.datetime.strptime(expiry[:8], "%Y%m%d").date() - today).days
    except ValueError:
        return None


# (tipo, ¿comprado el strike bajo?) → nombre
VERTICAL_NAMES = {
    ("C", True): ("Spread alcista de calls", "bull call"),     # compra la call baja, vende la alta: débito
    ("C", False): ("Spread bajista de calls", "bear call"),    # vende la call baja, compra la alta: crédito
    ("P", True): ("Spread alcista de puts", "bull put"),       # compra la put baja, vende la alta: crédito
    ("P", False): ("Spread bajista de puts", "bear put"),      # vende la put baja, compra la alta: débito
}


def _strategy(kind, name, legs, q, extra=None):
    return {"kind": kind, "name": name, "qty": q, "legs": legs, **(extra or {})}


def _decompose(legs: list, shares: float) -> list:
    """Estrategias de un subyacente. `shares`: acciones en cartera de ese subyacente (con signo)."""
    out = []

    # 1. ZEBRA: 2 compradas en el strike «dentro» por cada vendida (calls: strike bajo comprado)
    for right in ("C", "P"):
        for short in sorted(_avail(legs, right=right, long=False), key=lambda l: l.strike):
            for lng in _avail(legs, right=right, long=True, expiry=short.expiry):
                itm = lng.strike < short.strike if right == "C" else lng.strike > short.strike
                if itm and short.left > EPS and abs(lng.left - 2 * short.left) < EPS:
                    q = short.left
                    out.append(_strategy("zebra", f"ZEBRA ({'calls' if right == 'C' else 'puts'})",
                                         [lng.take(2 * q), short.take(q)], q))

    # 2. Verticales: en cada vencimiento y tipo, emparejar los strikes más próximos
    verticals = []
    for right in ("C", "P"):
        for expiry in sorted({l.expiry for l in legs}):
            while True:
                pairs = [(abs(a.strike - b.strike), a, b)
                         for a in _avail(legs, right=right, expiry=expiry, long=True)
                         for b in _avail(legs, right=right, expiry=expiry, long=False) if a.strike != b.strike]
                if not pairs:
                    break
                _, lng, sht = min(pairs, key=lambda p: (p[0], p[1].strike))
                q = min(lng.left, sht.left)
                low_long = lng.strike < sht.strike
                verticals.append({"right": right, "expiry": expiry, "q": q, "low": min(lng.strike, sht.strike),
                                  "high": max(lng.strike, sht.strike), "low_long": low_long,
                                  "legs": [lng.take(q), sht.take(q)], "mult": lng.mult})

    # 3. Combinaciones de verticales del mismo vencimiento y cantidad
    def split(v, q):
        """Parte un vertical en q unidades y el resto (que vuelve a la lista)."""
        if v["q"] - q < EPS:
            return v
        f = q / v["q"]
        rest_f = 1 - f

        def scale(leg, k):
            return {**leg, "qty": leg["qty"] * k,
                    **{x: None if leg[x] is None else leg[x] * k for x in ("cost", "value", "pnl")}}
        verticals.append({**v, "q": v["q"] - q, "legs": [scale(l, rest_f) for l in v["legs"]]})
        return {**v, "q": q, "legs": [scale(l, f) for l in v["legs"]]}

    def combine(match):
        """Busca dos verticales que encajen, los saca de la lista y los iguala en cantidad."""
        for a in verticals:
            for b in verticals:
                if a is not b and a["expiry"] == b["expiry"] and match(a, b):
                    q = min(a["q"], b["q"])
                    verticals[:] = [v for v in verticals if v is not a and v is not b]
                    return split(a, q), split(b, q)
        return None

    def is_call(v):
        return v["right"] == "C"

    # Caja: spread alcista de calls + spread bajista de puts en los mismos strikes (o al revés)
    while (pair := combine(lambda a, b: is_call(a) and not is_call(b) and a["low"] == b["low"]
                           and a["high"] == b["high"] and a["low_long"] != b["low_long"])):
        c, p = pair
        long_box = c["low_long"]  # compra la call baja: recibe la anchura al vencimiento
        width = (c["high"] - c["low"]) * c["mult"] * c["q"]
        out.append(_strategy("box", "Caja (box spread) " + ("comprada" if long_box else "vendida"),
                             c["legs"] + p["legs"], c["q"],
                             {"at_expiry": width if long_box else -width}))

    # Cóndor de hierro: spread de puts y de calls, ambos de crédito (o ambos de débito: inverso)
    while (pair := combine(lambda a, b: not is_call(a) and is_call(b) and a["low_long"] == (not b["low_long"])
                           and a["high"] <= b["low"])):
        p, c = pair
        credit = p["low_long"]  # spread de puts con la put baja comprada (y la alta vendida): crédito
        butterfly = p["high"] == c["low"]
        if credit:
            kind, name = ("iron_butterfly", "Mariposa de hierro") if butterfly else ("iron_condor", "Cóndor de hierro")
        else:
            kind, name = ("reverse_iron_condor", "Cóndor de hierro inverso")
        width = max(p["high"] - p["low"], c["high"] - c["low"]) * p["mult"] * p["q"]
        out.append(_strategy(kind, name, p["legs"] + c["legs"], p["q"], {"width": width}))

    # Mariposa: dos verticales del mismo tipo que comparten el strike central
    while (pair := combine(lambda a, b: a["right"] == b["right"] and a["high"] == b["low"]
                           and a["low_long"] != b["low_long"])):
        a, b = pair
        long_fly = a["low_long"]  # alas compradas, cuerpo vendido
        out.append(_strategy("butterfly", f"Mariposa {'comprada' if long_fly else 'vendida'} "
                                          f"({'calls' if a['right'] == 'C' else 'puts'})",
                             a["legs"] + b["legs"], a["q"],
                             {"width": min(a["high"] - a["low"], b["high"] - b["low"]) * a["mult"] * a["q"]}))

    for v in verticals:
        name, _ = VERTICAL_NAMES[(v["right"], v["low_long"])]
        out.append(_strategy("vertical", name, v["legs"], v["q"],
                             {"width": (v["high"] - v["low"]) * v["mult"] * v["q"]}))

    # 4. Calendarios y diagonales: mismo tipo, distinto vencimiento, signos opuestos
    for right in ("C", "P"):
        while True:
            pairs = [(abs(a.strike - b.strike), a, b)
                     for a in _avail(legs, right=right, long=True)
                     for b in _avail(legs, right=right, long=False) if a.expiry != b.expiry]
            if not pairs:
                break
            _, lng, sht = min(pairs, key=lambda p: (p[0], p[2].expiry))
            q = min(lng.left, sht.left)
            kind, name = ("calendar", "Calendario") if lng.strike == sht.strike else ("diagonal", "Diagonal")
            out.append(_strategy(kind, f"{name} ({'calls' if right == 'C' else 'puts'})", [lng.take(q), sht.take(q)], q))

    # 5. Straddles y strangles
    for long_side in (True, False):
        while True:
            pairs = [(abs(c.strike - p.strike), c, p)
                     for c in _avail(legs, right="C", long=long_side)
                     for p in _avail(legs, right="P", long=long_side, expiry=c.expiry)]
            if not pairs:
                break
            _, c, p = min(pairs, key=lambda x: x[0])
            q = min(c.left, p.left)
            kind = "straddle" if c.strike == p.strike else "strangle"
            out.append(_strategy(kind, f"{kind.capitalize()} {'comprado' if long_side else 'vendido'}",
                                 [c.take(q), p.take(q)], q))

    # 6. Con acciones (un contrato cubre `multiplier` acciones)
    def covered(leg):
        return min(leg.left, max(0.0, shares_left[0]) // leg.mult)
    shares_left = [shares]
    while True:  # collar: acciones + put comprada + call vendida
        calls, puts = _avail(legs, right="C", long=False), _avail(legs, right="P", long=True)
        if not calls or not puts:
            break
        c, p = calls[0], puts[0]
        q = min(covered(c), p.left)
        if q < 1:
            break
        shares_left[0] -= q * c.mult
        out.append(_strategy("collar", "Collar", [p.take(q), c.take(q)], q, {"shares": q * c.mult}))
    for kind, name, right, is_long in (("covered_call", "Call cubierta", "C", False),
                                       ("protective_put", "Put protectora", "P", True)):
        for leg in _avail(legs, right=right, long=is_long):
            q = covered(leg)
            if q >= 1:
                if kind == "covered_call":
                    shares_left[0] -= q * leg.mult
                out.append(_strategy(kind, name, [leg.take(q)], q, {"shares": q * leg.mult}))

    # 7. Patas sueltas
    single = {("C", True): ("long_call", "Call comprada"), ("P", True): ("long_put", "Put comprada"),
              ("C", False): ("naked_call", "Call descubierta"), ("P", False): ("short_put", "Put vendida")}
    for leg in _avail(legs):
        kind, name = single[(leg.right, leg.long)]
        q = leg.left
        out.append(_strategy(kind, name, [leg.take(q)], q))
    return out


def _finish(s: dict, today: dt.date) -> dict:
    """Totales de la estrategia: coste neto (crédito si es negativo), valor, P&G y riesgo."""
    legs = sorted(s["legs"], key=lambda l: (l["expiry"], l["right"] == "C", l["strike"]))
    s["legs"] = [{k: v for k, v in l.items() if k != "mult"} for l in legs]
    total = lambda k: None if any(l[k] is None for l in legs) else sum(l[k] for l in legs)
    cost, value, pnl = total("cost"), total("value"), total("pnl")
    credit = cost is not None and cost < 0
    expiries = sorted({l["expiry"] for l in legs})
    s.update(cost=cost, value=value, pnl=pnl, credit=credit, expiry=expiries[0], expiries=expiries,
             dte=_dte(expiries[0], today),
             pnl_pct=None if pnl is None or not cost else pnl / abs(cost))
    # Beneficio y pérdida máximos en las estrategias de riesgo definido
    width = s.pop("width", None)
    if width is not None and cost is not None and s["kind"] in ("vertical", "iron_condor", "iron_butterfly",
                                                                  "reverse_iron_condor", "butterfly"):
        if credit:
            s["max_profit"], s["max_loss"] = -cost, width + cost
        else:
            s["max_profit"], s["max_loss"] = width - cost, cost
    return s


def group(rows: list, today: dt.date | None = None) -> dict:
    """Separa acciones, estrategias de opciones y otros productos."""
    today = today or dt.date.today()
    stocks = [r for r in rows if r["type"] == "STK"]
    options = [r for r in rows if r["type"] in ("OPT", "FOP") and r.get("right") in ("C", "P")
               and r.get("strike") is not None and r.get("expiry")]
    used = {id(r) for r in stocks + options}
    other = [r for r in rows if id(r) not in used]

    shares_by_con = defaultdict(float)
    for r in stocks:
        if r.get("con_id") is not None:
            shares_by_con[r["con_id"]] += r["qty"]

    by_under = defaultdict(list)
    for r in options:
        by_under[(r.get("under_con_id"), r.get("underlying") or r["label"], r["currency"])].append(r)

    strategies = []
    for (under_con, underlying, currency), rows_u in by_under.items():
        legs = [Leg(r) for r in rows_u]
        for s in _decompose(legs, shares_by_con.get(under_con, 0.0)):
            s.update(underlying=underlying, symbol=rows_u[0].get("under_symbol"), currency=currency)
            strategies.append(_finish(s, today))
    strategies.sort(key=lambda s: (s["underlying"], s["expiry"], s["name"]))
    return {"stocks": stocks, "strategies": strategies, "other": other}
