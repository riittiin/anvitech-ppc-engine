"""The engine holds an order until its start-from date ("customer wants it later").

Nothing of a held order may be made before 00:00 of its start-from date, in ANY plan:
a fresh plan, the published-plan repair, an in-progress (frozen) re-plan, and the Add
New Orders stage-2 plan against existing occupancy. A book with no start-from date
anywhere plans byte-identical to before the feature.
"""
import hashlib
import io
from dataclasses import replace
from datetime import date, datetime, time, timedelta

from engine import book_store, freeze, loaders, new_engine
from engine.config import Config
from engine.models import Batch, ScheduleEntry, SOLine
from engine.pipeline import PlanRun, run_forward
from ppc_engine.domain.order import Order as PpcOrder
from ppc_engine.scheduler import decode
from ppc_engine.scheduler.schedule import FrozenOp
from tests.new_sample_workbook import ITEM_A, ITEM_B, SO1, SO2, build_new_sample_bytes

PLAN_START = date(2025, 3, 3)
HOLD = PLAN_START + timedelta(days=20)          # 23-03-2025
HOLD_AT = datetime.combine(HOLD, time.min)


def _setup():
    wb = build_new_sample_bytes()
    book_store.save_masters_bytes(wb)
    so_lines, masters = loaders.load_all(io.BytesIO(wb))
    cfg = replace(Config(), scheduler="new", plan_start_date=PLAN_START,
                  apply_operator_logic=True)
    return so_lines, masters, cfg


def _lines(hold_a=None, hold_b=None):
    return [SOLine(SO1, ITEM_A, ITEM_A, 50, date(2025, 4, 30), start_from=hold_a),
            SOLine(SO2, ITEM_B, ITEM_B, 100, date(2025, 4, 30), start_from=hold_b)]


def _plan(masters, cfg, lines, **kw):
    pr = PlanRun(so_lines=list(lines))
    run_forward(pr, cfg, masters, **kw)
    return pr


def _rows(entries):
    return [(e.batch_id, e.item_code, e.process_seq, e.machine, e.operator,
             e.start.isoformat(), e.end.isoformat(), float(e.qty)) for e in entries]


def _of(entries, so):
    return [e for e in entries if so in (e.so_refs or [])]


def _finish(entries, so):
    return max(e.end for e in _of(entries, so))


def test_nothing_runs_before_the_start_date():
    _, m, cfg = _setup()
    free = _plan(m, cfg, _lines()).schedule
    # Not vacuous: unheld, the order starts on the plan's first day.
    assert min(e.start for e in _of(free, SO1)).date() == PLAN_START
    pr = _plan(m, cfg, _lines(hold_a=HOLD))
    held = _of(pr.schedule, SO1)
    assert held, "the held order must still be planned"
    assert all(e.start >= HOLD_AT for e in held), [(e.process_name, e.start) for e in held]
    assert new_engine.start_from_violations(pr.schedule, pr.batches) == []


def test_start_date_in_the_past_or_today_changes_nothing():
    _, m, cfg = _setup()
    base = _rows(_plan(m, cfg, _lines()).schedule)
    assert _rows(_plan(m, cfg, _lines(hold_a=PLAN_START)).schedule) == base
    assert _rows(_plan(m, cfg, _lines(hold_a=PLAN_START - timedelta(days=9))).schedule) == base


def test_other_orders_use_the_freed_time():
    """Both orders need CNC1. Unheld, SO1 (earlier due) takes CNC1 first; held, SO2
    gets it. SO2 finishes no later than when both ran unheld."""
    _, m, cfg = _setup()
    lines = [SOLine(SO1, ITEM_A, ITEM_A, 50, date(2025, 3, 10)),
             SOLine(SO2, ITEM_B, ITEM_B, 100, date(2025, 4, 30))]
    both = _plan(m, cfg, lines).schedule
    held_lines = [replace(lines[0], start_from=HOLD), lines[1]]
    held = _plan(m, cfg, held_lines).schedule
    assert all(e.start >= HOLD_AT for e in _of(held, SO1))
    assert _finish(held, SO2) <= _finish(both, SO2)
    # Not vacuous: SO2 alone is what "freed" means; it must equal the held plan's SO2.
    alone = _plan(m, cfg, lines[1:]).schedule
    assert _finish(alone, SO2) < _finish(both, SO2), "fixture must contend for CNC1"
    assert _finish(held, SO2) == _finish(alone, SO2)


def test_held_order_respects_start_under_repair_and_occupancy():
    _, m, cfg = _setup()
    lines = _lines(hold_a=HOLD)
    # 1. Repair of a published plan in which the held order WAS already held.
    first = _plan(m, cfg, lines)
    published = freeze.schedule_projection(first.schedule)
    rep = _plan(m, cfg, lines, published=published)
    assert all(e.start >= HOLD_AT for e in _of(rep.schedule, SO1))
    assert new_engine.start_from_violations(rep.schedule, rep.batches) == []
    # 2. Repair of a published plan from BEFORE the hold existed: its pins say "start
    #    on day one"; the hold still wins.
    early = freeze.schedule_projection(_plan(m, cfg, _lines()).schedule)
    assert any(datetime.fromisoformat(str(r["start"])) < HOLD_AT
               for r in early if r["item_code"] == ITEM_A)
    rep2 = _plan(m, cfg, lines, published=early)
    assert _of(rep2.schedule, SO1)
    assert all(e.start >= HOLD_AT for e in _of(rep2.schedule, SO1))
    assert new_engine.start_from_violations(rep2.schedule, rep2.batches) == []
    # 3. Stage 2 against an existing plan's occupancy (Add New Orders).
    stage1 = _plan(m, cfg, _lines()[1:])
    occ = new_engine.occupancy_from_entries(stage1.schedule, cfg)
    stage2 = _plan(m, cfg, _lines(hold_a=HOLD)[:1], occupancy=occ)
    assert _of(stage2.schedule, SO1)
    assert all(e.start >= HOLD_AT for e in _of(stage2.schedule, SO1))
    assert new_engine.start_from_violations(stage2.schedule, stage2.batches) == []


def _ppc_book():
    from ppc_engine.loaders import load_all as new_load
    wb = build_new_sample_bytes()
    nm = new_load(io.BytesIO(wb)).masters
    cfg = new_engine._plan_config(replace(Config(), scheduler="new",
                                          plan_start_date=PLAN_START,
                                          apply_operator_logic=True))
    return nm, cfg


def test_a_frozen_step_of_a_held_order_waits_for_the_start_date():
    """The in-progress pre-placement reads the same gate (plain path)."""
    nm, cfg = _ppc_book()
    ops = nm.routings[ITEM_A].operations
    o = PpcOrder(SO1, ITEM_A, ITEM_A, 50, date(2025, 4, 30),
                 process_remaining={op.seq: 50 for op in ops}, start_from=HOLD)
    fo = FrozenOp(o.key, ops[0].seq, "CNC1", "", 30, datetime(2025, 3, 3, 8))
    sched = decode([o], [o.key], nm, cfg, frozen=[fo])
    real = [s for s in sched.segments if s.end > s.start]
    assert real and all(s.start >= HOLD_AT for s in real)


def test_a_resumed_part_of_a_held_order_waits_for_the_start_date():
    """The resumed-part path of the pre-placement (an earlier step still owes
    pieces) has its own start gate; it too must hold."""
    nm, cfg = _ppc_book()
    ops = nm.routings[ITEM_A].operations
    pr = {ops[0].seq: 10, ops[1].seq: 50}
    pr.update({op.seq: 50 for op in ops[2:]})
    o = PpcOrder(SO1, ITEM_A, ITEM_A, 50, date(2025, 4, 30),
                 process_remaining=pr, start_from=HOLD)
    fo = FrozenOp(o.key, ops[1].seq, ops[1].machine_options[0], "", 50,
                  datetime(2025, 3, 3, 8))
    sched = decode([o], [o.key], nm, cfg, frozen=[fo])
    resumed = [s for s in sched.segments if getattr(s, "resume_from", None) is not None]
    assert resumed, "fixture must exercise the resumed-part path"
    real = [s for s in sched.segments if s.end > s.start]
    assert all(s.start >= HOLD_AT for s in real), [(s.op_name, s.start) for s in real]


def _entry(start):
    return ScheduleEntry(batch_id="B001", item_code=ITEM_A, process_seq=1,
                         process_name="CNC FIRST SIDE", machine="CNC1", qty=50,
                         occupancy_min=60, start=start, end=start + timedelta(hours=1),
                         so_refs=[SO1])


def _batch(start_from):
    return Batch(batch_id="B001", item_code=ITEM_A, item_name=ITEM_A, qty=50,
                 so_delivery_date=date(2025, 4, 30), source_so_refs=[SO1],
                 start_from=start_from)


def test_start_from_violations_flags_an_early_entry():
    early = _entry(HOLD_AT - timedelta(minutes=1))
    rows = new_engine.start_from_violations([early], [_batch(HOLD)])
    assert len(rows) == 1
    r = rows[0]
    assert r["kind"] == "STARTED_BEFORE_START_DATE"
    assert SO1 in r["message"] and "CNC FIRST SIDE" in r["message"]
    assert "CNC1" in r["message"] and "23-03-2025" in r["message"]
    assert new_engine.start_from_violations([_entry(HOLD_AT)], [_batch(HOLD)]) == []
    assert new_engine.start_from_violations([early], [_batch(None)]) == []


def test_the_report_carries_start_from_violations():
    from api import main as api_main
    early = _entry(HOLD_AT - timedelta(hours=2))
    _, m, cfg = _setup()
    table = api_main._report_for_book(m, [], absences=[], config=cfg,
                                      schedule=[early], batches=[_batch(HOLD)])
    col = table["columns"].index("Kind")
    kinds = [r[col] for r in table["rows"]]
    assert "STARTED_BEFORE_START_DATE" in kinds


# Computed with the code BEFORE start_from reached the engine (commit 1b13ee2): the
# sample book's plan, every entry's batch, item, step, machine, operator, start, end
# and qty. A book with no start_from anywhere must plan exactly this.
GOLDEN_SHA = "6f10172a6a9c4e98f466cf5922814e4df605009cfb194613d73d35beeb524264"


def test_no_start_from_is_byte_identical_on_the_golden_book():
    so_lines, m, cfg = _setup()
    assert all(getattr(l, "start_from", None) is None for l in so_lines)
    rows = _rows(_plan(m, cfg, so_lines).schedule)
    assert hashlib.sha256(repr(rows).encode()).hexdigest() == GOLDEN_SHA
