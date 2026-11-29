"""engine/quote.py::quote_later, "customer wants it later" (2026-11-29 spec 6.3).

The sample workbook is too uncontended to discriminate on its own (CLAUDE.md,
2026-09-08), so the existing plan here carries two big extra lines of the sample
items: the new lines then wait for machines the plan in force already holds,
and the quote is genuinely computed around occupancy.
"""
import dataclasses
import io
import time
from datetime import date, timedelta

import pytest

from engine import book_store, loaders, new_engine, optimizer, quote as Q
from engine.config import Config
from engine.models import PlanRun
from engine.pipeline import run_forward
from tests.new_sample_workbook import build_new_sample_bytes

_CONF = Config(scheduler="new", plan_start_date=date(2025, 3, 3),
               apply_operator_logic=True)
A, B = "NEW-A-01", "NEW-B-01"


@pytest.fixture()
def shop():
    wb = build_new_sample_bytes()
    book_store.save_masters_bytes(wb)
    new_engine.set_masters_bytes(wb)
    so_lines, masters = loaders.load_all(io.BytesIO(wb))
    book = list(so_lines) + [
        dataclasses.replace(so_lines[0], so_no="EX-BIG", qty=1500),
        dataclasses.replace(so_lines[1], so_no="EX-BIG2", qty=1500),
    ]
    pr = PlanRun(so_lines=book)
    run_forward(pr, _CONF, masters)
    stage1 = pr.schedule
    return stage1, optimizer.expected_completion(stage1), masters


def _quoted(shop, lines):
    stage1, expected, masters = shop
    return Q.quote(stage1, expected, lines, _CONF, masters)


def _later(shop, lines, wanted):
    stage1, expected, masters = shop
    t = time.perf_counter()
    res = Q.quote_later(stage1, expected, lines, wanted, _CONF, masters)
    print(f"quote_later wall time: {time.perf_counter() - t:.3f} s")
    return res


def _row(res, so_no):
    return next(r for r in res.lines if r["so_no"] == so_no)


def test_the_margin_is_four_days():
    assert Q.LATER_MARGIN_DAYS == 4


def test_a_later_line_is_held_to_finish_four_days_before(shop):
    line = Q.QuoteLine("N1", A, "x", 100)
    d = _quoted(shop, [line]).lines[0]["completion"]
    wanted = d + timedelta(days=60)
    res = _later(shop, [line], {("N1", A): wanted})
    row = res.lines[0]
    assert row["start_from"] is not None
    assert row["start_from"] > _CONF.plan_start_date
    assert row["completion"] <= wanted - timedelta(days=4)
    assert row["delivery_date"] == wanted
    assert row["meets"] is True
    assert res.verified is True
    # The latest start: one day later misses the target.
    one_later = dataclasses.replace(line, target_date=wanted,
                                    start_from=row["start_from"] + timedelta(days=1))
    later = _quoted(shop, [one_later]).lines[0]["completion"]
    assert later > wanted - timedelta(days=4)
    # The held line really starts on or after its start-from date.
    assert min(e.start for e in res.entries).date() >= row["start_from"]


def test_no_room_to_hold_back_means_no_start_date(shop):
    line = Q.QuoteLine("N1", A, "x", 100)
    d = _quoted(shop, [line]).lines[0]["completion"]
    wanted = d + timedelta(days=2)
    res = _later(shop, [line], {("N1", A): wanted})
    row = res.lines[0]
    assert row["start_from"] is None
    assert row["delivery_date"] == wanted
    assert row["completion"] == d           # starts now, as quoted
    assert row["meets"] is False


def test_same_item_lines_share_one_start_date_and_club(shop):
    l1 = Q.QuoteLine("N1", A, "x", 100)
    l2 = Q.QuoteLine("N2", A, "x", 80)
    d = max(r["completion"] for r in _quoted(shop, [l1, l2]).lines)
    w1, w2 = d + timedelta(days=40), d + timedelta(days=41)
    res = _later(shop, [l1, l2], {("N1", A): w1, ("N2", A): w2})
    r1, r2 = _row(res, "N1"), _row(res, "N2")
    assert r1["start_from"] is not None
    assert r1["start_from"] == r2["start_from"]
    assert r1["delivery_date"] == w1 and r2["delivery_date"] == w2
    assert r1["meets"] and r2["meets"]
    # The shared date is the EARLIER of the two individual answers.
    alone2 = _row(_later(shop, [l2], {("N2", A): w2}), "N2")["start_from"]
    alone1 = _row(_later(shop, [l1], {("N1", A): w1}), "N1")["start_from"]
    assert r1["start_from"] <= min(alone1, alone2)
    batches = {e.batch_id: set(e.so_refs) for e in res.entries}
    assert list(batches.values()) == [{"N1", "N2"}]


def test_an_unwanted_line_gets_its_recomputed_date(shop):
    held = Q.QuoteLine("N1", A, "x", 100)
    free = Q.QuoteLine("N3", B, "y", 60)
    d = max(r["completion"] for r in _quoted(shop, [held, free]).lines)
    res = _later(shop, [held, free], {("N1", A): d + timedelta(days=40)})
    rf = _row(res, "N3")
    assert _row(res, "N1")["start_from"] is not None
    assert rf["start_from"] is None
    assert rf["completion"] is not None
    assert rf["delivery_date"] == rf["completion"]
    assert rf["meets"] is True
    # It is the completion of the FINAL run, with N1 held at its chosen date.
    final = _quoted(shop, [
        dataclasses.replace(held, target_date=d + timedelta(days=40),
                            start_from=_row(res, "N1")["start_from"]),
        free])
    assert rf["completion"] == _row(final, "N3")["completion"]


def test_existing_orders_never_move(shop):
    stage1, expected, masters = shop
    line = Q.QuoteLine("N1", A, "x", 100)
    contended = _quoted(shop, [line]).lines[0]["completion"]
    uncontended = Q.quote([], {}, [line], _CONF, masters).lines[0]["completion"]
    assert contended > uncontended, "fixture is not contended: the test is vacuous"
    res = _later(shop, [line, Q.QuoteLine("N3", B, "y", 60)],
                 {("N1", A): contended + timedelta(days=20)})
    assert res.verified is True
    assert res.moved == []
    assert res.violations == []
    sf = _row(res, "N1")["start_from"]
    assert sf is not None
    held = [e for e in res.entries if "N1" in e.so_refs]
    assert held and all(e.start.date() >= sf for e in held)


def test_the_result_comes_from_a_final_run_with_every_chosen_date(shop, monkeypatch):
    """The returned result comes from a FINAL quote() run that carries every
    chosen start-from date (the last quote() call is made with them)."""
    line = Q.QuoteLine("N1", A, "x", 100)
    d = _quoted(shop, [line]).lines[0]["completion"]
    real = Q.quote
    calls = []

    def spy(*a, **k):
        res = real(*a, **k)
        calls.append([l.start_from for l in a[2]])
        return res
    monkeypatch.setattr(Q, "quote", spy)
    res = _later(shop, [line], {("N1", A): d + timedelta(days=30)})
    assert calls[-1] == [res.lines[0]["start_from"]]
    assert res.lines[0]["start_from"] is not None


def test_a_hold_back_to_the_plan_start_is_no_start_date(shop):
    """When the latest start that still meets the target IS the plan start,
    holding back gains nothing: no start-from date is stored (spec 6.3)."""
    _stage1, _expected, masters = shop
    line = Q.QuoteLine("N1", A, "x", 100)
    d = Q.quote([], {}, [line], _CONF, masters).lines[0]["completion"]
    wanted = d + timedelta(days=4)                 # target == the quoted date
    nudged = dataclasses.replace(line, target_date=wanted,
                                 start_from=_CONF.plan_start_date + timedelta(days=1))
    assert Q.quote([], {}, [nudged], _CONF, masters).lines[0]["completion"] > d, \
        "fixture has slack at the plan start: the test is vacuous"
    t = time.perf_counter()
    res = Q.quote_later([], {}, [line], {("N1", A): wanted}, _CONF, masters)
    print(f"quote_later wall time: {time.perf_counter() - t:.3f} s")
    row = res.lines[0]
    assert row["start_from"] is None
    assert row["completion"] == d
    assert row["delivery_date"] == wanted
    assert row["meets"] is True


def test_a_later_group_never_pushes_an_earlier_group_past_its_target(shop):
    """Item A (searched first: equal targets, item-code order) is held, then
    item B's search must not pick a date whose work pushes A past A's target.
    Without the protection B is held to 04-04 and A slips to 06-04 (target
    05-04)."""
    l1 = Q.QuoteLine("N1", A, "x", 400)
    l2 = Q.QuoteLine("N2", B, "y", 100)
    d = max(r["completion"] for r in _quoted(shop, [l1, l2]).lines)
    wanted = {("N1", A): d + timedelta(days=10), ("N2", B): d + timedelta(days=10)}
    res = _later(shop, [l1, l2], wanted)
    r1, r2 = _row(res, "N1"), _row(res, "N2")
    assert r1["start_from"] is not None and r2["start_from"] is not None
    assert all(r["meets"] for r in res.lines)
    assert r1["completion"] <= wanted[("N1", A)] - timedelta(days=4)
    assert r2["completion"] <= wanted[("N2", B)] - timedelta(days=4)
    assert res.verified is True


def test_an_unwanted_line_of_a_held_item_is_not_held_and_stays_its_own_batch(shop):
    """One line of item A wanted later, another of item A wanted now: the
    unwanted one is not held, the hold is not dropped, and they are two
    batches (two setups, the real cost of one now and one later)."""
    held = Q.QuoteLine("N1", A, "x", 100)
    now = Q.QuoteLine("N2", A, "x", 80)
    d = max(r["completion"] for r in _quoted(shop, [held, now]).lines)
    res = _later(shop, [held, now], {("N1", A): d + timedelta(days=40)})
    r1, r2 = _row(res, "N1"), _row(res, "N2")
    assert r1["start_from"] is not None
    assert r2["start_from"] is None
    assert r2["delivery_date"] == r2["completion"]
    batches = {}
    for e in res.entries:
        if e.item_code == A:
            batches.setdefault(e.batch_id, set()).update(e.so_refs)
    assert sorted(map(sorted, batches.values())) == [["N1"], ["N2"]]
    assert all(e.start.date() >= r1["start_from"]
               for e in res.entries if "N1" in e.so_refs)
