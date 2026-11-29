"""A held order's hold window is the customer's choice, never a wait (2026-11-29).

"Customer wants it later" gives an order a start-from date: nothing of it is made
before that date. The delay report used to bill the whole stretch from plan start
to that date as IDLE (capacity free) / WAITING (...), i.e. it attributed a cause it
did not check (CLAUDE.md 2026-08-09). It is now one HELD row, counted as occupied.
"""
from datetime import date, datetime

from api.main import _DELAY_FILLS, _DELAY_SUMMARY_COLS
from engine.delay_report import HELD_STATE, build_delay_report
from engine.models import Operator, SOLine

from tests.test_delay_report_attribution import _batch, _cfg, _entry, _masters

HOLD = date(2025, 3, 10)


def _held_line(start_from=HOLD):
    return SOLine(so_no="SO1", item_code="X", item_name="X", qty=100,
                  delivery_date=date(2025, 3, 20), start_from=start_from)


def _plan():
    # Another order starts the plan on 03-03 08:00; SO1 only runs from 10-03 08:00.
    other = _entry("SO2", "X", 1, "N", datetime(2025, 3, 3, 8, 0),
                   datetime(2025, 3, 3, 12, 0), op="Beta")
    mine = _entry("SO1", "X", 1, "M", datetime(2025, 3, 10, 8, 0),
                  datetime(2025, 3, 10, 14, 0), op="Alpha")
    return [other, mine]


def _masters2():
    return _masters([Operator("Alpha", "M", ["M"], "First shift"),
                     Operator("Beta", "N", ["N"], "First shift")])


def _report(line):
    return build_delay_report(_plan(), [line], [_batch()], _cfg(), _masters2())


def test_the_hold_window_is_one_held_row_and_nothing_else_before_start_from():
    rep = _report(_held_line())
    held = [r for r in rep["detail"] if r["State"] == HELD_STATE]
    assert len(held) == 1, rep["detail"]
    assert held[0]["From"] == datetime(2025, 3, 3, 8, 0)
    assert held[0]["To"] == datetime(2025, 3, 10, 0, 0)
    before = [r for r in rep["detail"]
              if r["From"] < datetime(2025, 3, 10) and r["State"] != HELD_STATE]
    assert before == [], before
    s = rep["summary"][0]
    assert s["Held (customer wants it later) (days)"] == round(160 / 24, 1)
    assert s["Idle: capacity free (days)"] == 0


def test_without_a_start_from_the_same_window_is_still_analysed():
    rep = _report(_held_line(start_from=None))
    assert not any(r["State"] == HELD_STATE for r in rep["detail"])
    assert rep["summary"][0]["Held (customer wants it later) (days)"] == 0


def test_every_hour_is_still_accounted_for_with_a_hold():
    rep = _report(_held_line())
    total = sum(r["Hours"] for r in rep["detail"])
    span = (datetime(2025, 3, 10, 14, 0) - datetime(2025, 3, 3, 8, 0)).total_seconds() / 3600
    assert abs(total - span) < 0.05, (total, span)


def test_the_xlsx_has_the_held_column_and_its_own_colour():
    assert "Held (customer wants it later) (days)" in _DELAY_SUMMARY_COLS
    assert HELD_STATE in _DELAY_FILLS
    assert _DELAY_FILLS[HELD_STATE] not in {v for k, v in _DELAY_FILLS.items() if k != HELD_STATE}
