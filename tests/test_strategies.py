"""Agrupación de opciones en estrategias (strategies.py)."""
from __future__ import annotations

import datetime as dt

import pytest

from strategies import group

TODAY = dt.date(2026, 12, 4)
EXP, EXP2 = "20261218", "20270319"


def opt(right, strike, qty, avg=1.0, price=1.0, expiry=EXP, under="AAPL", under_con=1, mult=100):
    cost, value = qty * avg * mult, qty * price * mult
    return {"type": "OPT", "label": f"{under} {expiry} {strike}{right}", "right": right, "strike": strike,
            "expiry": expiry, "multiplier": str(mult), "qty": qty, "avg_price": avg, "price": price,
            "cost": cost, "value": value, "pnl": value - cost, "currency": "USD",
            "under_con_id": under_con, "underlying": under, "under_symbol": under}


def stock(qty, under="AAPL", con=1):
    return {"type": "STK", "label": under, "symbol": under, "qty": qty, "con_id": con, "currency": "USD",
            "cost": qty * 100.0, "value": qty * 110.0, "pnl": qty * 10.0}


def names(rows):
    return sorted((s["name"], s["qty"]) for s in group(rows, TODAY)["strategies"])


def only(rows):
    (s,) = group(rows, TODAY)["strategies"]
    return s


def test_iron_condor_with_credit_and_risk():
    s = only([opt("P", 180, 2, avg=0.80, price=0.30), opt("P", 185, -2, avg=2.00, price=0.70),
              opt("C", 220, -2, avg=1.90, price=0.60), opt("C", 225, 2, avg=0.70, price=0.20)])
    assert (s["name"], s["qty"], s["credit"], s["dte"]) == ("Cóndor de hierro", 2, True, 14)
    credit = (2.00 + 1.90 - 0.80 - 0.70) * 2 * 100                      # 480 cobrados
    assert s["cost"] == pytest.approx(-credit) and s["max_profit"] == pytest.approx(credit)
    assert s["max_loss"] == pytest.approx(5 * 100 * 2 - credit)
    assert s["pnl"] == pytest.approx(credit - (0.70 + 0.60 - 0.30 - 0.20) * 2 * 100)
    assert s["pnl_pct"] == pytest.approx(s["pnl"] / credit)              # % del crédito capturado
    assert [(l["right"], l["strike"], l["qty"]) for l in s["legs"]] == [
        ("P", 180, 2), ("P", 185, -2), ("C", 220, -2), ("C", 225, 2)]


@pytest.mark.parametrize("rows, name, credit", [
    ([opt("P", 185, -1, avg=2), opt("P", 180, 1, avg=1)], "Spread alcista de puts", True),
    ([opt("C", 220, -1, avg=2), opt("C", 225, 1, avg=1)], "Spread bajista de calls", True),
    ([opt("C", 200, 1, avg=3), opt("C", 210, -1, avg=1)], "Spread alcista de calls", False),
    ([opt("P", 200, 1, avg=3), opt("P", 190, -1, avg=1)], "Spread bajista de puts", False),
])
def test_verticals(rows, name, credit):
    s = only(rows)
    assert (s["name"], s["credit"]) == (name, credit)
    width = abs(rows[0]["strike"] - rows[1]["strike"]) * 100
    net = abs(s["cost"])
    assert (s["max_profit"], s["max_loss"]) == ((net, width - net) if credit else (width - net, net))


def test_other_multi_leg_structures():
    assert names([opt("P", 200, -1), opt("P", 200, 1, expiry=EXP2)]) == [("Calendario (puts)", 1)]
    assert names([opt("C", 150, 1, expiry=EXP2), opt("C", 210, -1)]) == [("Diagonal (calls)", 1)]   # PMCC
    assert names([opt("C", 200, 2), opt("C", 220, -1)]) == [("ZEBRA (calls)", 1)]
    assert names([opt("C", 190, 1), opt("C", 200, -2), opt("C", 210, 1)]) == [("Mariposa comprada (calls)", 1)]
    assert names([opt("P", 195, 1), opt("P", 200, -1), opt("C", 200, -1), opt("C", 205, 1)]) == [("Mariposa de hierro", 1)]
    assert names([opt("P", 195, -1), opt("P", 200, 1), opt("C", 205, 1), opt("C", 210, -1)]) == [("Cóndor de hierro inverso", 1)]
    assert names([opt("C", 200, -3), opt("P", 200, -3)]) == [("Straddle vendido", 3)]
    assert names([opt("C", 220, 1), opt("P", 180, 1)]) == [("Strangle comprado", 1)]


def test_box_spreads():
    long_box = only([opt("C", 100, 10), opt("C", 200, -10), opt("P", 200, 10), opt("P", 100, -10)])
    short_box = only([opt("C", 100, -10), opt("C", 200, 10), opt("P", 200, -10), opt("P", 100, 10)])
    assert long_box["name"] == "Caja (box spread) comprada" and long_box["at_expiry"] == 100 * 100 * 10
    assert short_box["name"] == "Caja (box spread) vendida" and short_box["at_expiry"] == -100 * 100 * 10


def test_stock_based_strategies():
    # 300 acciones cubren 3 de las 5 calls vendidas; las otras 2 quedan descubiertas
    res = group([stock(300), opt("C", 220, -5)], TODAY)
    assert sorted((s["name"], s["qty"]) for s in res["strategies"]) == [("Call cubierta", 3), ("Call descubierta", 2)]
    assert [s["shares"] for s in res["strategies"] if s["name"] == "Call cubierta"] == [300]
    assert res["stocks"][0]["qty"] == 300   # las acciones siguen en su sección
    assert names([stock(100), opt("C", 220, -1), opt("P", 180, 1)]) == [("Collar", 1)]
    assert names([stock(200), opt("P", 180, 2)]) == [("Put protectora", 2)]
    assert names([stock(50), opt("C", 220, -1)]) == [("Call descubierta", 1)]   # 50 acciones no cubren un contrato


def test_unequal_quantities_are_split():
    rows = [opt("P", 180, 1), opt("P", 185, -2, avg=2.0), opt("C", 220, -1), opt("C", 225, 1)]
    assert names(rows) == [("Cóndor de hierro", 1), ("Put vendida", 1)]
    total_cost = sum(r["cost"] for r in rows)
    assert sum(s["cost"] for s in group(rows, TODAY)["strategies"]) == pytest.approx(total_cost)  # nada se pierde


def test_separates_underlyings_expiries_and_products():
    rows = [stock(100, "MSFT", con=2), opt("P", 185, -1), opt("P", 180, 1),
            opt("P", 300, -1, under="MSFT", under_con=2), opt("P", 290, 1, under="MSFT", under_con=2),
            opt("P", 185, -1, expiry=EXP2), opt("P", 180, 1, expiry=EXP2),
            {"type": "FUT", "label": "ESZ6", "qty": 1, "currency": "USD"}]
    res = group(rows, TODAY)
    assert [(s["underlying"], s["expiry"], s["name"]) for s in res["strategies"]] == [
        ("AAPL", EXP, "Spread alcista de puts"), ("AAPL", EXP2, "Spread alcista de puts"),
        ("MSFT", EXP, "Spread alcista de puts")]
    assert [r["label"] for r in res["stocks"]] == ["MSFT"] and [r["label"] for r in res["other"]] == ["ESZ6"]


def test_single_legs():
    assert names([opt("P", 180, -2)]) == [("Put vendida", 2)]
    assert names([opt("C", 250, 1), opt("P", 150, 1, expiry=EXP2)]) == [("Call comprada", 1), ("Put comprada", 1)]
