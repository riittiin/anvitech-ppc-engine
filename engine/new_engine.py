"""Adapter — run the NEW scheduling engine behind the old build's scheduler seam.

The old build turns prioritized batches into a schedule through ONE dispatch point
(engine/pipeline.py `scheduler_for` -> `run(...)`). This module provides a `run` with the
SAME contract that internally drives the new operator-stable engine (vendored as the
`ppc_engine` package) and maps its output back to the old `ScheduleEntry` list — so the
entire old UI (Gantt, Analytics, Schedule, Orders, Capture-Actuals) keeps working
unchanged while the *scheduling brain* is the new one.

Why this is safe: the new loaders produce byte-identical machine ids / item codes /
operator names to the old loaders on the same workbook (verified: 26/26 machines, 98/98
routings, 19/19 operators). So the new engine's output references exactly the ids the old
view layer looks up. We therefore load the new masters natively from the stored workbook
(no masters translation) and only bridge three things:
    demand : old Batch   -> new Order
    config : old Config  -> new PlanConfig
    output : new Segment -> old ScheduleEntry (one entry per operation; the new engine's
             per-shift Segment split becomes the entry's `op_segments`).
"""

from __future__ import annotations

import hashlib
import io
import re
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, time, timedelta

from engine import book_store, item_master
from engine.loaders import normalize_process_name
from engine.models import ScheduleEntry
from engine.optimizer import COMMITTED_PROMISE_WEIGHT, TARGET_WEIGHT
from engine.planning_time import pad_routings

from ppc_engine.config import PlanConfig
from ppc_engine.domain.order import Order
from ppc_engine.domain.routing import OperationKind
from ppc_engine.loaders import load_all
from ppc_engine.scheduler import decode

# The lane strings the old Gantt/Analytics expect for non-machine steps.
_OS_LANE = "OS / Outsourced"
_OFF_LANE = "Off-machine"

# The two lanes that are not a machine: an outsourced step and an off-machine
# milestone. They occupy no in-house capacity, so they never appear in occupancy or
# in a frozen set. ONE definition — engine/freeze.py imports this one.
OFF_LANES = frozenset({_OS_LANE, _OFF_LANE})

# New masters parsed from the stored workbook, cached by content hash so the workbook is
# parsed once per upload (the optimizer replays `run` many times).
_MASTERS_CACHE: dict = {}


def _norm(name) -> str:
    """Canonical process-name key. MUST be the EXACT same normaliser the order book
    uses to key a batch's ``process_qty`` (``engine.loaders.normalize_process_name``:
    collapse whitespace + uppercase, but KEEP word breaks — 'cnc  first side' ->
    'CNC FIRST SIDE'). A different rule (e.g. stripping spaces) silently drops every
    multi-word step from ``process_remaining``, so re-plans after production would
    ignore finished progress on those steps and re-schedule them at full qty."""
    return normalize_process_name(name)


# Workbook bytes injected out-of-band (the cloud optimize worker has no store — it carries
# the workbook in its payload). When set, it wins over book_store; the web app leaves it None.
_OVERRIDE_BYTES = None


def set_masters_bytes(raw: bytes | None) -> None:
    """Feed the new engine the masters workbook directly (used by the cloud worker, which
    runs from a payload rather than the store). Pass None to clear and fall back to the store."""
    global _OVERRIDE_BYTES
    _OVERRIDE_BYTES = raw


# The Item Process Master injected out-of-band (the cloud worker carries it in its
# payload, like the workbook). _UNSET = read the store; None = read the workbook's
# own routing sheet (a payload built before the table existed).
_UNSET = object()
_OVERRIDE_ITEM_MASTER = _UNSET


def set_item_master(doc) -> None:
    global _OVERRIDE_ITEM_MASTER
    _OVERRIDE_ITEM_MASTER = doc


def clear_item_master_override() -> None:
    global _OVERRIDE_ITEM_MASTER
    _OVERRIDE_ITEM_MASTER = _UNSET


def _item_master_doc():
    if _OVERRIDE_ITEM_MASTER is not _UNSET:
        return _OVERRIDE_ITEM_MASTER
    return book_store.load_item_master()


_OVERRIDE_SHOP = _UNSET   # (machines_doc, calendar_doc) from a worker payload


def set_shop_masters(machines_doc, calendar_doc) -> None:
    global _OVERRIDE_SHOP
    _OVERRIDE_SHOP = (machines_doc, calendar_doc)


def clear_shop_masters_override() -> None:
    global _OVERRIDE_SHOP
    _OVERRIDE_SHOP = _UNSET


def _shop_docs():
    if _OVERRIDE_SHOP is not _UNSET:
        return _OVERRIDE_SHOP
    return book_store.load_machines_doc(), book_store.load_shop_calendar()


def _new_masters(flexible: bool = False):
    """Load the new-engine Masters at the given machine flexibility. flexible=False ->
    Allotted-only options (today); True -> the Allotted+Suggested union. With the Item
    Process Master, Machines and holiday tables all present no workbook is needed or
    opened; otherwise the injected bytes or stored workbook fill the gaps, and with
    no workbook at all a missing table is an empty one. Cached by
    (workbook sha or "none", (item, machines, calendar) digests, flexible)."""
    from engine import shop_masters
    doc = _item_master_doc()
    mdoc, cdoc = _shop_docs()
    raw = None
    if None in (doc, mdoc, cdoc):
        raw = _OVERRIDE_BYTES if _OVERRIDE_BYTES is not None else book_store.load_masters_bytes()
        if not raw:
            # No workbook anywhere (a fresh install): a table not created yet is
            # an EMPTY table, the same rule api.main._current_masters applies.
            doc, mdoc, cdoc = shop_masters.fill_missing(doc, mdoc, cdoc)
    tables_only = None not in (doc, mdoc, cdoc)
    h = hashlib.sha256(raw).hexdigest() if raw else "none"
    d = (item_master.digest(doc), shop_masters.machines_digest(mdoc),
         shop_masters.calendar_digest(cdoc))
    key = (h, d, bool(flexible))
    cached = _MASTERS_CACHE.get(key)
    if cached is None:
        for k in [k for k in _MASTERS_CACHE if k[:2] != (h, d)]:
            del _MASTERS_CACHE[k]
        cached = load_all(
            None if tables_only else io.BytesIO(raw), flexible_machines=bool(flexible),
            routing_rows=item_master.routing_rows(doc) if doc else None,
            machine_rows=shop_masters.machine_rows(mdoc) if mdoc else None,
            holiday_rows=shop_masters.holiday_rows(cdoc) if cdoc else None).masters
        # Planning schedules CNC/VMC at cycle + 30%; the table keeps the original
        # (engine/planning_time.py is the one place that rule lives).
        cached = replace(cached, routings=pad_routings(cached.routings))
        _MASTERS_CACHE[key] = cached
    return cached


def _apply_app_operators(new_masters, old_masters):
    """Replace the new-engine masters' operators (parsed from the WORKBOOK, which is
    now a FOSSIL) with the APP-OWNED operator set carried on ``old_masters``.

    Operators are owned by the app (added/edited/removed in Settings, each with a
    shift that holds every week until an admin changes it — no automatic rotation),
    NOT the Excel sheet — so the app table is authoritative for WHO exists and their
    machines + shift. The one thing the app table does not carry is ROLE (operator /
    helper / inspector), so role is inherited BY NAME from the workbook operators; a
    person the workbook never had gets their role inferred from their qualified
    machines' kinds (else OPERATOR). Machines, routings and calendar stay
    workbook-owned. The input masters is never mutated.

    ``old_masters is None`` (a bare caller that passes no app set, e.g. a unit test)
    keeps the workbook operators — back-compat. An explicit EMPTY operator list is
    honoured as "no operators" (e.g. the owner deleted everyone), never resurrected
    from the workbook."""
    if old_masters is None:
        return new_masters
    app_ops = getattr(old_masters, "operators", None)
    if app_ops is None:
        return new_masters
    from dataclasses import replace as _replace
    from collections import Counter
    from ppc_engine.domain.resources import Operator as _NewOp, Role, ROLE_FOR_KIND
    from ppc_engine.loaders.normalize import parse_machine_options, parse_shift

    role_by_name = {o.name: o.role for o in new_masters.operators}
    kind_by_machine = {mid: getattr(m, "kind", None)
                       for mid, m in new_masters.machines.items()}

    def _role_for(name, quals):
        if name in role_by_name:
            return role_by_name[name]               # inherit the workbook role by name
        # App-added person the workbook never had: infer from their machines' kinds.
        votes = Counter(ROLE_FOR_KIND[kind_by_machine[m]] for m in quals
                        if kind_by_machine.get(m) in ROLE_FOR_KIND)
        return votes.most_common(1)[0][0] if votes else Role.OPERATOR

    ops = []
    for a in app_ops:
        quals = frozenset(parse_machine_options(
            getattr(a, "preferred_machines_raw", "") or ""))
        ops.append(_NewOp(name=a.name, role=_role_for(a.name, quals),
                          qualified_machines=quals,
                          base_shift=parse_shift(getattr(a, "shift", "") or "")))
    return _replace(new_masters, operators=tuple(ops))


def _friday_on_or_before(d: date) -> date:
    return d - timedelta(days=(d.weekday() - 4) % 7)


def _with_unavailability(masters, reserved):
    """Return a per-plan copy of the new-engine Masters with everything that is
    UNAVAILABLE folded into the calendar: operator absences become per-operator
    leave, machine maintenance breaks become per-machine downtime.

    ``reserved`` is the one ``{key -> [(start_dt, end_dt), ...]}`` dict the whole
    app already threads through — ``optimize_service.absence_reservations`` keys it
    by operator NAME and ``downtime_reservations`` keys it by MACHINE ID, merged by
    ``merge_reservations``. A key is a machine when the machine master knows it;
    anything else is a person (so a stale absence for a departed operator behaves
    exactly as it does today). Cached masters are never mutated.
    """
    from dataclasses import replace as _replace
    if not reserved:
        return masters
    op_days: dict[str, set] = {}
    mac_days: dict[str, set] = {}
    for key, intervals in reserved.items():
        days: set = set()
        for start, end in intervals:
            d = start.date()
            while d < end.date():
                days.add(d)
                d += timedelta(days=1)
        if not days:
            continue
        bucket = mac_days if key in masters.machines else op_days
        bucket.setdefault(key, set()).update(days)
    if not op_days and not mac_days:
        return masters
    cal = masters.calendar
    leaves = dict(getattr(cal, "leaves", {}) or {})
    for op, days in op_days.items():
        leaves[op] = frozenset(leaves.get(op, frozenset()) | days)
    downtime = dict(getattr(cal, "machine_downtime", {}) or {})
    for mid, days in mac_days.items():
        downtime[mid] = frozenset(downtime.get(mid, frozenset()) | days)
    return _replace(masters, calendar=_replace(
        cal, leaves=leaves, machine_downtime=downtime))


def first_window_after(machine_id: str, after, config, reserved=None):
    """(start, end) of ``machine_id``'s first working shift at or after ``after``, the
    way the engine sees it (holidays, weekly off, machine breaks in ``reserved``, the
    machine's shifts), or None if the machine is unknown. A shift split by its meal
    break counts as one window. Reporting only: the machine-down banner asks whether
    a job now starts in the first window after a break (A0 review I1)."""
    from ppc_engine.worktime import iter_windows
    m = _with_unavailability(_new_masters(bool(getattr(config, "flexible_machines", False))),
                             reserved)
    mac = m.machines.get(machine_id)
    if mac is None:
        return None
    first = None
    for w in iter_windows(mac, after, m.calendar, _plan_config(config)):
        if first is None:
            first = w
            end = w.end
        elif (w.shift_date, w.shift) == (first.shift_date, first.shift):
            end = w.end
        else:
            break
    return None if first is None else (max(first.start, after), end)


def occupancy_from_entries(entries, config) -> dict:
    """A finished plan's placements, as the occupancy the NEXT planning stage must
    work around (Add New Orders quote, 2026-09-08 spec).

    Returns ``{"machine": {...}, "operator": {...}, "assign": {...}}`` shaped exactly
    like ShopCalendar's three occupancy fields. Outsourced and off-machine lanes are
    skipped: they hold no in-house machine and no person, so they occupy nothing.

    Reads the plan's own published output (machine, start, end and the per-shift
    operator segments) — it never re-derives a placement.
    """
    from ppc_engine.worktime import shift_key_for
    sched_cfg = _plan_config(config)
    machine: dict[str, list] = {}
    operator: dict[str, list] = {}
    assign: dict[tuple, str] = {}
    for e in entries or []:
        if e.machine in OFF_LANES or e.end <= e.start:
            continue
        machine.setdefault(e.machine, []).append((e.start, e.end))
        for seg_start, seg_end, name in (e.op_segments or []):
            if not name or seg_end <= seg_start:
                continue
            operator.setdefault(name, []).append((seg_start, seg_end))
            key = shift_key_for(seg_start, sched_cfg)
            if key is not None:
                assign[(e.machine, key[0], key[1])] = name
    return {
        "machine": {k: tuple(sorted(v)) for k, v in machine.items()},
        "operator": {k: tuple(sorted(v)) for k, v in operator.items()},
        "assign": assign,
    }


def _plan_config(config) -> PlanConfig:
    """Translate the old Config into a new PlanConfig (shift hours, setup, overlap,
    plan start). Consolidation is 0 — the old Rule 1 already consolidated the batches."""
    start = getattr(config, "plan_start_date", None) or date.today()
    h = int(getattr(config, "first_shift_start_hour", 8))
    plan_start = datetime(start.year, start.month, start.day, h, 0)
    # Auto-mode floor (2026-08-03): never start in the past — a late run rolls the start to
    # the next full hour (set by api._resolve_config). Fixed-date/testing plans carry no
    # floor and keep the 08:00 start. plan_start = max(08:00-of-date, floor).
    floor_iso = getattr(config, "plan_start_floor", None)
    if floor_iso:
        try:
            floor = datetime.fromisoformat(floor_iso)
            if floor > plan_start:
                plan_start = floor
        except ValueError:
            pass
    # The new engine's overlap is always a fraction (0.0 = sequential). Read it straight
    # from overlap_percent, IGNORING the old 'overlap_mode' switch (the new engine has no
    # such mode) — otherwise a tuned or saved overlap silently has no effect. Clamp 0..0.95.
    overlap = min(0.95, max(0.0, float(getattr(config, "overlap_percent", 0)) / 100.0))
    return PlanConfig(
        plan_start=plan_start,
        # No shift rotation (2026-08-05): the shift an admin sets in Settings is the
        # shift the planner uses, every week. `week_anchor=None` is the engine's own
        # no-rotation path (ppc_engine/worktime.py: a None anchor returns base_shift
        # unchanged), so ppc_engine itself needs no change.
        week_anchor=None,
        first_start=time(int(getattr(config, "first_shift_start_hour", 8)), 0),
        first_end=time(int(getattr(config, "first_shift_end_hour", 19)), 0),
        second_start=time(int(getattr(config, "first_shift_end_hour", 19)), 0),
        second_end=time(int(getattr(config, "second_shift_end_hour", 5)), 0),
        breaks=_plan_breaks(config),
        setup_min=float(getattr(config, "setup_time_min", 90)),
        overlap=overlap,
        consolidation_window=0.0,
        ceiling_days=getattr(config, "worst_ceiling_days", None),
        committed_promise_slack_days=float(getattr(config, "committed_promise_slack_days", 3)),
        committed_promise_weight=COMMITTED_PROMISE_WEIGHT,
        target_weight=TARGET_WEIGHT,
    )


def _plan_breaks(config) -> tuple:
    """The meal breaks as clock-time pairs for ppc_engine (see engine/config.py).
    The same minutes operator_coverage.working_intervals subtracts for reports."""
    def t(m):
        m = int(m) % (24 * 60)
        return time(m // 60, m % 60)
    out = []
    for name in ("lunch_break", "dinner_break"):
        s = getattr(config, f"{name}_start_min", None)
        e = getattr(config, f"{name}_end_min", None)
        if s is not None and e is not None and e > s:
            out.append((t(s), t(e)))
    return tuple(out)


def _op_has_no_runnable_machine(op, op_qty, masters) -> bool:
    """True iff this operation would reach the scheduler's in-house branch with NO
    runnable machine. The decoder raises 'no runnable machine' (a RuntimeError that
    would 500 the WHOLE plan) for an in-house op — one that is NOT a DISPATCH/OUTSOURCED
    milestone and still has remaining work (``dur > 0``) — when none of its machine
    options both EXISTS in the master AND has a qualified operator. That happens with
    incomplete master data (e.g. a provisional machine referenced by a routing but not
    yet given operators). Mirrors the scheduler's own branch order in
    ppc_engine/scheduler/flow_scheduler.py:_place_operation."""
    if op.kind in (OperationKind.DISPATCH, OperationKind.OUTSOURCED):
        return False                     # milestone / off-site: no machine needed
    if op_qty <= 0:
        return False                     # already finished -> zero-time milestone
    qualified = set()
    for o in masters.operators:
        qualified |= set(getattr(o, "qualified_machines", ()) or ())
    return not any(mid in masters.machines and mid in qualified
                   for mid in op.machine_options)


def _incumbent_sequence(batches, batch_by_key, seed_ranks, config, masters):
    """The order keys of the plan CURRENTLY IN FORCE, for seeding the search.

    Built the same way ``pipeline.run_forward`` builds the live plan — Rule 2, Rule 3,
    then ``apply_priority_rank`` over the saved rank map — so the seed IS the incumbent
    rather than an approximation of it. Returns None when there are no ranks, which
    leaves the search byte-identical to before (2026-09-05).
    """
    if not seed_ranks:
        return None
    from engine.pipeline import apply_priority_rank
    from engine.rules import rule2_sort_by_date, rule3_tiebreak_process_time
    try:
        ordered = rule3_tiebreak_process_time.run(
            rule2_sort_by_date.run(list(batches), config=config, masters=masters),
            config=config, masters=masters)
        ordered, _n = apply_priority_rank(ordered, seed_ranks)
    except Exception:  # noqa: BLE001 - a seed is an optimisation, never a reason to fail a contest
        return None
    seq = [(b.batch_id, b.item_code) for b in ordered
           if (b.batch_id, b.item_code) in batch_by_key]
    return seq or None


def _orders_from_batches(batches, masters, first_start=None):
    """Old Batch[] -> new Order[], plus an order-key -> batch index for mapping back.

    Each batch becomes one Order keyed by (batch_id, item_code) — unique per batch. A
    batch's per-process remaining (`process_qty`, keyed by normalised process name) is
    mapped to the new engine's `process_remaining` (keyed by operation seq) via the
    routing, so a partially-produced order re-plans each step at its own remaining.

    D12 (2026-10-06): an OUTSOURCED step whose previous step the batch has completed
    (`Batch.process_done_on`) gets ``Order.os_sent[seq]`` = that day at the start of
    the first shift (``first_start``, default 08:00; a punch carries a date, not a
    time, so the parts are taken as sent when that day's work began)."""
    orders, batch_by_key = [], {}
    for b in batches:
        # An item with no routing is not schedulable — skip it (it still shows in the order
        # book / validation report). The classic engine tolerated this; the new engine must
        # too, or one unrouted order would crash the whole plan (KeyError on the routing).
        if b.item_code not in masters.routings:
            continue
        key = (b.batch_id, b.item_code)
        routing = masters.routings[b.item_code]
        process_remaining = None
        if getattr(b, "process_qty", None):
            process_remaining = {
                op.seq: int(round(b.process_qty[_norm(op.name)]))
                for op in routing.operations
                if _norm(op.name) in b.process_qty
            }

        # Forgiving-master rule (CLAUDE.md: never stop the pipeline for incomplete
        # master data): if any still-to-run in-house step has no machine that both
        # exists AND has a qualified operator, the decoder would raise and 500 the
        # entire plan. Skip THIS order (it still shows in the order book / report),
        # exactly as an unrouted order is skipped, so every other order still plans.
        def _op_qty(op):
            if process_remaining is not None:
                return process_remaining.get(op.seq, int(round(b.qty)))
            return int(round(b.qty))
        if any(_op_has_no_runnable_machine(op, _op_qty(op), masters)
               for op in routing.operations):
            continue

        promise_date = b.promised_date if getattr(b, "commitment", "open") == "committed" else None
        done_on = getattr(b, "process_done_on", None) or {}
        ops = routing.operations
        os_sent = {op.seq: datetime.combine(done_on[_norm(ops[i - 1].name)],
                                            first_start or time(8, 0))
                   for i, op in enumerate(ops)
                   if i > 0 and op.kind == OperationKind.OUTSOURCED
                   and _norm(ops[i - 1].name) in done_on} or None
        orders.append(Order(
            so_no=b.batch_id, item_code=b.item_code, item_name=b.item_name,
            qty=int(round(b.qty)), due_date=b.so_delivery_date,
            process_remaining=process_remaining,
            promise_date=promise_date,
            os_sent=os_sent,
            must_finish_by=getattr(b, "must_finish_by", None),
            start_from=getattr(b, "start_from", None),
        ))
        batch_by_key[key] = b
    return orders, batch_by_key


def _machine_down_in_window(masters, mid, start_date, end_date) -> bool:
    """True if machine ``mid`` has a maintenance day in [start_date, end_date].

    Iterates the (small) downtime SET, never the window -- a window built from a
    malformed-but-parseable stored date (e.g. year 9999) would otherwise walk millions
    of days per row, and a plan carries hundreds of frozen rows (review finding,
    2026-08-31: O(len(days)) instead of O(window length))."""
    days = getattr(masters.calendar, "machine_downtime", None) or {}
    days = days.get(mid)
    if not days:
        return False
    return any(start_date <= d <= end_date for d in days)


def _ppc_frozen(rows, orders, batch_by_key, masters, plan_start_date,
                release_on_downtime=True):
    """Map app-level frozen rows -> ppc FrozenOp[] for decode. Each row is
    {so_no, item_code, process, op_seq, machine, operator, remaining_qty, prev_start-iso,
    prev_end-iso}. ``prev_end`` (added 2026-08-31, ``freeze.compute_frozen_set``) is when
    the step was due to FINISH in the applied plan -- the maintenance-release check below
    depends on it, falling back to ``prev_start`` for a row stored before this change.
    A row maps to the scheduled batch whose source SOs include ``so_no`` (batch_id ==
    ppc order_key[0]); its op_seq is taken from the row (or resolved via the routing by
    normalised process name). Rows that don't map to a scheduled order, have an unknown/
    OS machine, have a remaining_qty<=0, or have a malformed remaining_qty/prev_start
    (non-numeric, None, missing) are dropped -- never raised, so one bad row can't
    take down the whole call (and, once wired into a Plan action, the whole plan).

    **A frozen row pins WHERE and WHEN, never HOW MUCH** (2026-08-11 live bug,
    director escalation). A row's ``remaining_qty`` is that ONE SO line's remaining;
    the op it pins is a BATCH operation that Rule 1 may have clubbed several SO lines
    into. ``_preplace_frozen`` lays exactly ``FrozenOp.remaining_qty`` pieces and then
    advances the order past that op, so anything the row under-counted is never
    scheduled at all: a part-finished SO (88 left) clubbed with an untouched one (281)
    ran 88 pieces of CNC FIRST SIDE while every downstream step ran the full 535.
    So the qty comes from the BATCH -- ``Order.process_remaining``, the exact
    expression the main decode loop uses (``flow_scheduler._place_operation``) -- and
    the rows are collapsed to ONE FrozenOp per (batch, op): an operation runs once, on
    one machine. Machine/operator/prev_start come from the row that started earliest.

    **A machine that is OUT OF SERVICE releases its pins** (2026-08-31). If the
    pinned machine has a maintenance day anywhere in [plan_start_date .. the date
    this step was due to finish in the applied plan], the row is dropped and the
    step goes back to normal scheduling -- where the routing's own machine options
    decide where it MAY go and the objective decides whether moving beats waiting.
    Evaluated HERE, at plan time, rather than in freeze.compute_frozen_set: that
    runs only on "Done entering", so a build-time rule would leave every ordinary
    re-plan showing a stale pin."""
    from datetime import datetime
    from ppc_engine.scheduler import FrozenOp
    # Reverse index: (so_no, item_code) -> order_key of the batch that covers it.
    so_to_key = {}
    for key, batch in batch_by_key.items():
        for so in (getattr(batch, "source_so_refs", None) or []):
            so_to_key[(so, batch.item_code)] = key
    order_by_key = {o.key: o for o in orders}
    pinned = {}                      # (order_key, op_seq) -> (prev_start, so_no, mid, operator)
    moved_from = {}                  # (order_key, op_seq) -> machines it was last worked on
    for r in rows or []:
        key = so_to_key.get((r.get("so_no"), r.get("item_code")))
        if key is None or key not in order_by_key:
            continue
        mid = r.get("machine")
        if not mid or mid not in masters.machines:   # unknown / OS / off-lane
            continue
        # A machine out of service for maintenance cannot hold a pin. Judge the
        # break against the window this step was due to occupy, so a break months
        # away never unfreezes today's work.
        try:
            _end = datetime.fromisoformat(r.get("prev_end") or r["prev_start"]).date()
        except (KeyError, ValueError, TypeError):
            _end = plan_start_date
        if release_on_downtime and _machine_down_in_window(
                masters, mid, plan_start_date, max(_end, plan_start_date)):
            continue
        try:
            if int(round(float(r.get("remaining_qty", 0)))) <= 0:
                continue             # this line is finished at this step -> nothing to pin
        except (TypeError, ValueError):
            continue
        # Resolve op_seq. The row's seq is trusted only while the routing still has
        # the row's step AT that seq: routings are editable (Item Process Master,
        # 2026-10-05), and removing a step ahead of a running one shifts its seq, so
        # a stale seq would pin a DIFFERENT step onto the running job's machine.
        # Otherwise re-resolve by normalised name; a step no longer in the routing
        # is not frozen (it falls through to normal scheduling).
        op_seq = r.get("op_seq")
        want = _norm(r.get("process", "")) if r.get("process") else None
        _routing = masters.routings.get(order_by_key[key].item_code)
        ops = _routing.operations if _routing is not None else ()
        if want is not None and not any(op.seq == op_seq and _norm(op.name) == want
                                        for op in ops):
            op_seq = None
        if op_seq is None:
            if want is None:
                continue
            op_seq = next((op.seq for op in ops if _norm(op.name) == want), None)
            if op_seq is None:
                continue
        try:
            prev_start = datetime.fromisoformat(r["prev_start"])
        except (KeyError, ValueError, TypeError):
            continue
        # Several clubbed SO lines of one batch can be in progress on the same step.
        # That is still ONE operation: keep the earliest-started row's pin (so_no
        # breaks a tie, so the choice can't depend on dict order).
        stamp = (prev_start, str(r.get("so_no") or ""))
        cur = pinned.get((key, int(op_seq)))
        if cur is None or stamp < cur[0]:
            pinned[(key, int(op_seq))] = (stamp, mid, r.get("operator", "") or "")
        if r.get("setup_from"):
            moved_from.setdefault((key, int(op_seq)), set()).add(r["setup_from"])

    out = []
    for (key, op_seq), (stamp, mid, operator) in pinned.items():
        order = order_by_key[key]
        # How much work is left on this step is the BATCH's business, not the row's.
        pr = getattr(order, "process_remaining", None)
        qty = int(round(pr.get(op_seq, order.qty))) if pr is not None else int(round(order.qty))
        if qty <= 0:
            continue                 # step already finished for the whole batch
        # Moved here since a line was last worked on another machine: it is set up
        # again on resume (2026-08-31 rule; Task 9 Part C).
        setup = bool(moved_from.get((key, op_seq), set()) - {mid})
        out.append(FrozenOp(order_key=key, op_seq=op_seq, machine_id=mid,
                            operator=operator, remaining_qty=qty, prev_start=stamp[0],
                            setup=setup))
    out.sort(key=lambda f: (f.prev_start, f.order_key, f.op_seq))
    return out


FIXED_PLAN_PREFIX = "FIXED PLAN: "


def _ppc_pins(rows, orders, batch_by_key, masters):
    """Published-plan rows (``freeze.schedule_projection``) -> ppc PinnedOp[], plus
    plain-English problem lines (fixed plan, 2026-10-06 spec).

    A row maps to the scheduled batch that covers ANY of its SO refs for that item
    (batch ids restart on every plan, and a batch's membership changes as lines
    finish or club in, so the SO refs are the stable key). The step is resolved by
    process NAME, its seq trusted only while it still names that step (routings are
    editable). Several rows for one (batch, step) -- a step split into parts -- are ONE
    pin: the earliest-started row's machine, operator and start. Rows for orders not
    in this plan and OS lanes are dropped silently. A pin whose step is no longer in
    the routing, whose machine is gone from the Machines list or is no longer one of
    the step's options, or that nobody in Settings can run any more, is dropped and
    NAMED: the step is planned normally and the admin is told (D8)."""
    from datetime import datetime
    from ppc_engine.scheduler import PinnedOp
    manned = {m for o in masters.operators for m in o.qualified_machines}
    so_to_key = {}
    for key, batch in batch_by_key.items():
        for so in (getattr(batch, "source_so_refs", None) or []):
            so_to_key[(so, batch.item_code)] = key
    order_by_key = {o.key: o for o in orders}
    best, problems, rank, unranked, staff = {}, [], {}, set(), {}
    for r in rows or []:
        # Every current batch that shares ANY SO ref with the row (a published batch
        # can now be split across several): each keeps the published machine and order.
        keys = {so_to_key[(so, r.get("item_code"))] for so in (r.get("so_refs") or [])
                if (so, r.get("item_code")) in so_to_key}
        keys = sorted(k for k in keys if k in order_by_key)
        if not keys:
            continue
        key = keys[0]
        mid = r.get("machine")
        if not mid or mid in OFF_LANES:
            continue
        refs = ", ".join(r.get("so_refs") or [])
        # The step first, then the machine checks, so each problem names the step.
        routing = masters.routings.get(order_by_key[key].item_code)
        want = _norm(r.get("process_name", ""))
        ops = routing.operations if routing is not None else ()
        op = (next((o for o in ops if o.seq == r.get("process_seq") and _norm(o.name) == want), None)
              or next((o for o in ops if _norm(o.name) == want), None))
        if op is None:
            problems.append(
                f"{FIXED_PLAN_PREFIX}{refs} {r.get('item_code')} "
                f"step '{r.get('process_name', '')}' is no longer in this item's routing, "
                f"so it was planned without its published machine. "
                f"Press Optimize to plan it properly.")
            continue
        if mid not in masters.machines:
            problems.append(
                f"{FIXED_PLAN_PREFIX}{refs} {r.get('item_code')} "
                f"'{op.name}' was planned on {mid}, which is no longer in the Machines list. "
                f"It will be planned on another allowed machine if there is one. "
                f"Press Optimize to plan it properly.")
            continue
        if mid not in op.machine_options:
            problems.append(
                f"{FIXED_PLAN_PREFIX}{refs} {r.get('item_code')} "
                f"'{op.name}' was planned on {mid}, which is no longer allowed for this step. "
                f"It was moved to an allowed machine. Press Optimize to plan it properly.")
            continue
        if mid not in manned:
            problems.append(
                f"{FIXED_PLAN_PREFIX}{refs} {r.get('item_code')} "
                f"'{op.name}' was planned on {mid}, but nobody in Settings can run {mid} now. "
                f"It will be planned on another allowed machine if there is one. Press Optimize to plan it properly.")
            continue
        try:
            start = datetime.fromisoformat(r["start"])
        except (KeyError, ValueError, TypeError):
            continue
        stamp = (start, mid, r.get("operator", "") or "")
        rstaff = []
        for item in r.get("staff") or ():
            try:
                rstaff.append((datetime.fromisoformat(item[0]),
                               datetime.fromisoformat(item[1]), str(item[2] or "")))
            except (IndexError, ValueError, TypeError):
                continue
        placed = r.get("placed")
        placed = placed if isinstance(placed, int) and not isinstance(placed, bool) else None
        for k in keys:
            cur = best.get((k, op.seq))
            if cur is None or stamp < cur:
                best[(k, op.seq)] = stamp
            if best[(k, op.seq)][1] == mid:
                staff.setdefault((k, op.seq), []).extend(rstaff)
            if placed is not None:
                got = rank.get((k, op.seq))
                rank[(k, op.seq)] = placed if got is None else min(got, placed)
            else:
                unranked.add((k, op.seq))
    pins = [PinnedOp(order_key=k, op_seq=s, machine_id=mid, operator=opr, prev_start=st,
                     rank=None if (k, s) in unranked else rank.get((k, s)),
                     staff=tuple(sorted(staff.get((k, s), ()))))
            for (k, s), (st, mid, opr) in best.items()]
    pins.sort(key=lambda p: (p.prev_start, p.order_key, p.op_seq))
    return pins, sorted(set(problems))


def _machine_for(kind, machine_id) -> str:
    """The old Gantt/Analytics machine field: canonical id for in-house steps, the OS
    lane for outsourced, the off-machine lane for a resource-less in-house step."""
    if kind == OperationKind.OUTSOURCED:
        return _OS_LANE
    if machine_id:
        return machine_id
    return _OFF_LANE


def qualification_violations(entries, new_masters):
    """Every place the schedule puts an operator on a machine they are NOT assigned to
    in Settings. Pure; returns ``[{"kind", "ref", "message"}]``, empty when clean.

    Defense in depth for the 2026-08-03 / 2026-08-07 class of bugs: the scheduler is
    supposed to make this impossible, but it silently shipped twice — once via frozen
    in-progress ops re-pinning a de-qualified operator, once via a role gate that threw
    the admin's assignment away. An invariant that is CHECKED beats one that is merely
    intended. Tests assert it is empty; the API surfaces it as a non-blocking report row
    rather than breaking a live plan."""
    quals = {o.name: set(o.qualified_machines) for o in new_masters.operators}
    seen, out = set(), []
    for e in entries:
        if e.machine in (_OS_LANE, _OFF_LANE):
            continue
        for (_s, _e, op) in (getattr(e, "op_segments", None) or []):
            if not op or (op, e.machine) in seen:
                continue
            if e.machine not in quals.get(op, set()):
                seen.add((op, e.machine))
                out.append({
                    "kind": "OPERATOR_NOT_QUALIFIED", "ref": f"{op} / {e.machine}",
                    "message": (f"the plan plans operator '{op}' on machine "
                                f"'{e.machine}', which is not in their machine list "
                                f"under Settings > Operators & shifts")})
    return out


def batch_quantity_violations(entries, batches, masters=None):
    """Every step the plan schedules FEWER pieces on than the order book says it owes.

    Pure; returns ``[{"kind", "ref", "message"}]``, empty when clean. Sibling of
    ``routing_order_violations`` / ``qualification_violations`` and surfaced the same
    way (``api._report_for_book``, non-blocking — a live plan must never break).

    A batch owes ``batch.process_qty[step]`` on each step (Rule 1's per-step remaining
    across every SO line it clubbed), or ``batch.qty`` where the book records no
    progress. Scheduling less than that means pieces the customer ordered are in no
    plan at all — silently, since every OTHER step still shows the full quantity. That
    is the 2026-08-11 live bug (a frozen op ran only the punched SO line's remainder);
    checked here so the next code path that does it is caught instead of shipped.

    An operation's pieces can be published either as ONE entry carrying the whole qty
    (the new engine, whose blocks each repeat the operation's qty) or as several
    entries that SUM to it (the classic engine's parallel split), so a step is short
    only when BOTH readings fall below what is owed.

    With ``masters`` (the API passes it), every routing step the batch still owes is
    checked, **including a step with no entry at all** (2026-09-27): enumerating only
    the steps the plan HAD entries for is what let a whole skipped step (the 266
    pieces of CNC FIRST SIDE three new orders needed) pass this check in silence --
    the silent-omission class: enumerate from the master, then fill in from the
    schedule. DISPATCH is a milestone with no entry and is not checked."""
    from engine.orderbook import is_dispatch
    owed, refs = {}, {}
    for b in batches or []:
        owed[b.batch_id] = (getattr(b, "process_qty", None) or {}, float(b.qty))
        refs[b.batch_id] = ", ".join(getattr(b, "source_so_refs", None) or []) or b.batch_id
    biggest, total, name_of = {}, {}, {}
    routings = getattr(masters, "routings", None) or {}
    for b in batches or []:
        routing = routings.get(b.item_code)
        for p in (routing.processes if routing else ()):
            if is_dispatch(p.name):
                continue
            k = (b.batch_id, p.seq)
            biggest.setdefault(k, 0.0)
            total.setdefault(k, 0.0)
            name_of.setdefault(k, p.name)
    for e in entries or []:
        k = (e.batch_id, e.process_seq)
        biggest[k] = max(biggest.get(k, 0.0), float(e.qty))
        total[k] = total.get(k, 0.0) + float(e.qty)
        name_of[k] = e.process_name
    out = []
    for k in sorted(biggest, key=lambda k: (k[0], k[1])):
        bid, seq = k
        if bid not in owed:
            continue                       # entry from a batch we weren't given
        pq, bqty = owed[bid]
        want = float(pq.get(_norm(name_of[k]), bqty))
        if biggest[k] + 0.5 >= want or total[k] + 0.5 >= want:
            continue
        out.append({
            "kind": "BATCH_QTY_SHORT",
            "ref": f"{refs[bid]} / {name_of[k]}",
            "message": (f"the plan runs {biggest[k]:.0f} pieces of '{name_of[k]}' but "
                        f"{want:.0f} are still to be made ({refs[bid]}); "
                        f"{want - biggest[k]:.0f} pieces are in no plan")})
    return out


def start_from_violations(entries, batches):
    """Every entry the plan starts before its order's start-from date.

    Pure; returns ``[{"kind", "ref", "message"}]``, empty when clean. Sibling of
    ``routing_order_violations`` and surfaced the same way (``api._report_for_book``,
    non-blocking). A held order ("customer wants it later", 2026-11-29) may not have
    anything made before 00:00 of its start-from date; the decoder starts the order's
    clock there, and this checks that every path that places work honoured it.
    Entries are mapped to their batch by ``batch_id``, as in
    ``batch_quantity_violations``."""
    hold = {}
    refs = {}
    for b in batches or []:
        sf = getattr(b, "start_from", None)
        if sf is not None:
            hold[b.batch_id] = sf
            refs[b.batch_id] = ", ".join(getattr(b, "source_so_refs", None) or []) or b.batch_id
    out = []
    if not hold:
        return out
    for e in entries or []:
        sf = hold.get(e.batch_id)
        if sf is None or e.start >= datetime.combine(sf, time.min):
            continue
        out.append({
            "kind": "STARTED_BEFORE_START_DATE",
            "ref": f"{refs[e.batch_id]} / {e.process_name}",
            "message": (f"'{e.process_name}' of {refs[e.batch_id]} starts on "
                        f"{e.machine} at {e.start:%d-%m-%Y %H:%M}, before the order's "
                        f"start-from date {sf:%d-%m-%Y}")})
    return out


def routing_order_violations(entries, masters):
    """Every place the schedule runs an operation before the step that FEEDS it.

    Pure; returns ``[{"kind", "ref", "message"}]``, empty when clean. Per
    ``(SO number, item code)``, for consecutive steps ``a`` then ``b`` of the item's
    routing in Item's Process Master:

        start(b) >  start(a)      b cannot begin before, or with, a
        end(b)   >= end(a)        b cannot finish before a finishes

    Deliberately NOT flagged, because the engine means both: Rule 5 **overlap** lets
    ``b`` start while ``a`` is still cutting, and overlap **pacing** stretches a fast
    ``b`` to end exactly with ``a``. An equal start is only allowed after a
    zero-duration step (an OS / off-machine milestone produces no pieces, so nothing
    has to wait for it).

    Sibling of `qualification_violations`, and it exists for the same reason: the
    scheduler is supposed to make this impossible, and on a clean book it does — but
    once work was IN PROGRESS, `flow_scheduler._preplace_frozen` pinned each
    part-finished op at its own machine's first free slot with no reference to the
    order's own predecessor, and shipped a schedule that ran CNC SECOND SIDE two days
    before CNC FIRST SIDE (live 2026-08-09, 63 inversions over 21 of 68 real orders).
    An invariant that is CHECKED beats one that is merely intended: tests assert this
    is empty, and the API surfaces it as a non-blocking report row rather than
    breaking a live plan."""
    pos_of = {}
    for item, routing in (getattr(masters, "routings", None) or {}).items():
        for i, p in enumerate(routing.processes):
            pos_of[(item, p.seq)] = (i, p.name)

    # One span per (order, routing step): a step split across machines or shifts is
    # still ONE step, so take its full extent.
    spans = defaultdict(dict)
    for e in entries:
        if getattr(e, "resumed", False):
            # A resumed part runs pieces that are already past every earlier step
            # (the scheduler lays exactly owed-here minus owed-at-the-step-still-due),
            # so it has no feeding step to wait for. The rest of the same step is its
            # own entry and is checked here like any other.
            continue
        found = pos_of.get((e.item_code, e.process_seq))
        if found is None:
            continue                      # step not in the master — nothing to order by
        i, name = found
        for so in (e.so_refs or []):
            cur = spans[(so, e.item_code)].get(i)
            if cur is None:
                spans[(so, e.item_code)][i] = [name, e.start, e.end]
            else:
                cur[1] = min(cur[1], e.start)
                cur[2] = max(cur[2], e.end)

    out = []
    for (so, item), by_pos in sorted(spans.items()):
        steps = sorted(by_pos.items())
        for (_ia, (na, sa, ea)), (_ib, (nb, sb, eb)) in zip(steps, steps[1:]):
            ref = f"{so} / {item}"
            if sb < sa:
                out.append({"kind": "ROUTING_ORDER_VIOLATION", "ref": ref,
                            "message": (f"'{nb}' starts before '{na}', the step that "
                                        f"feeds it ({sb:%d-%m %H:%M} vs "
                                        f"{sa:%d-%m %H:%M})")})
            elif sb == sa and ea > sa:
                out.append({"kind": "ROUTING_ORDER_VIOLATION", "ref": ref,
                            "message": (f"'{nb}' starts at the same instant as '{na}', "
                                        f"the step that feeds it ({sa:%d-%m %H:%M})")})
            if eb < ea:
                out.append({"kind": "ROUTING_ORDER_VIOLATION", "ref": ref,
                            "message": (f"'{nb}' finishes before '{na}', the step that "
                                        f"feeds it ({eb:%d-%m %H:%M} vs "
                                        f"{ea:%d-%m %H:%M})")})
    return out


def _entries_from_schedule(sched, batch_by_key):
    """New Segment[] -> old ScheduleEntry[]. One entry per operation; the new engine's
    per-shift segments become the entry's `op_segments` (the per-shift operator
    hand-offs the old Analytics reads). The DISPATCH milestone is dropped — the old view
    derives completion from the last real operation's end."""
    groups = defaultdict(list)
    for s in sched.segments:
        # The RESUMED part of an in-progress step (pieces already past a step its
        # batch still owes) is its own bar; the rest of the step is laid later.
        groups[(s.order_key, s.op_seq, getattr(s, "resume_from", None))].append(s)
    name_of = {(s.order_key, s.op_seq): s.op_name for s in sched.segments}
    split_of = defaultdict(dict)            # order -> {split step seq: blocker seq}
    for (okey, seq, rfrom) in groups:
        if rfrom is not None:
            split_of[okey][seq] = rfrom

    # Every segment on each machine, so an operation's break can be classified. A
    # night / weekly off / shift change is NOT a break in the work — it happens every
    # day and must stay ONE entry, exactly as before. Only the machine actually
    # running ANOTHER job in between is a real interruption, and that only happens
    # once the idle-gap harvest splits a job to fill a hole (step 1 of
    # docs/superpowers/specs/2026-08-09-idle-gap-harvest-design.md). Nothing in
    # today's plans is interrupted, so this is a deliberate no-op until then.
    on_machine = defaultdict(list)
    for s in sched.segments:
        if s.machine_id is not None:
            on_machine[s.machine_id].append(s)

    def _blocks(segs):
        """An operation's segments split into continuously-worked blocks."""
        out = [[segs[0]]]
        for prev, cur in zip(segs, segs[1:]):
            interrupted = any(
                (o.order_key, o.op_seq) != (cur.order_key, cur.op_seq)
                and o.start < cur.start and o.end > prev.end
                for o in on_machine.get(cur.machine_id, ()))
            if interrupted:
                out.append([cur])
            else:
                out[-1].append(cur)
        return out

    def _owed(batch, so, seq, order_key):
        """What SO line ``so`` still owes at step ``seq`` (None = not knowable)."""
        name = name_of.get((order_key, seq))
        qty, pq = (getattr(batch, "line_process_qty", None) or {}).get(so, (None, None))
        if name is None or qty is None:
            return None
        return pq.get(_norm(name), qty) if pq else qty

    def _refs(batch, order_key, op_seq, resume_from):
        """The SO lines whose pieces are physically on this bar ([] = every line).
        Only a batch with a split step differs: its lines are at different stages.
        Internal (``piece_refs``, for the freeze); the bar still shows the batch."""
        refs = list(batch.source_so_refs) if batch else []
        splits = split_of.get(order_key)
        if not splits:
            return []
        if resume_from is not None:        # pieces already past the blocker
            keep = lambda so: (_owed(batch, so, op_seq, order_key) or 0) - (  # noqa: E731
                _owed(batch, so, resume_from, order_key) or 0) > 0
        elif op_seq in splits:             # the rest: pieces still at the blocker
            keep = lambda so: (_owed(batch, so, splits[op_seq], order_key) or 0) > 0  # noqa: E731
        elif op_seq <= max(splits.values()):  # the blocker and the steps before it
            keep = lambda so: (_owed(batch, so, op_seq, order_key) or 0) > 0  # noqa: E731
        else:
            return []
        if any(_owed(batch, so, op_seq, order_key) is None for so in refs):
            return []                      # no per-line data: never guess
        mine = [so for so in refs if keep(so)]
        return mine if mine != refs else []

    entries = []
    resumed = set()
    for placed, ((order_key, op_seq, resume_from), segs) in enumerate(groups.items()):
        segs = sorted(segs, key=lambda s: s.start)
        if segs[0].kind == OperationKind.DISPATCH:
            continue
        batch = batch_by_key.get(order_key)
        piece_refs = _refs(batch, order_key, op_seq, resume_from)
        for block in _blocks(segs):
            first = block[0]
            # Per BLOCK, never per operation: a split job's second block must publish
            # its own dates, its own pieces and its own machine time, or every sheet
            # reads the first block's numbers for both.
            occupancy_min = sum((s.end - s.start).total_seconds() for s in block) / 60.0
            operator = next((s.operator for s in block if s.operator), "")
            # OS steps are single milestone entries (no per-shift operator segments).
            op_segments = ([] if first.kind == OperationKind.OUTSOURCED
                           else [(s.start, s.end, s.operator or "") for s in block])
            entries.append(ScheduleEntry(
                batch_id=order_key[0],
                item_code=order_key[1],
                process_seq=op_seq,
                process_name=first.op_name,
                machine=_machine_for(first.kind, first.machine_id),
                qty=float(first.qty),
                occupancy_min=occupancy_min,
                start=min(s.start for s in block),
                end=max(s.end for s in block),
                notes=(f"Resumes {int(first.qty)} pieces already past "
                       f"'{name_of.get((order_key, resume_from), 'the step before')}'; "
                       f"the rest follow that step" if resume_from is not None else ""),
                so_refs=list(batch.source_so_refs) if batch else [],
                operator=operator,
                op_segments=op_segments,
                resumed=resume_from is not None,
                piece_refs=piece_refs,
                placed=placed,
            ))
            if resume_from is not None:
                resumed.add(id(entries[-1]))
    # PACE the DISPLAY span: with overlap the new engine lets a fast downstream op
    # finish its cutting before the slow step feeding it — physically impossible (the
    # pieces don't exist yet). Extend each op's `end` to >= its predecessor's paced end
    # so the Gantt/expected-completion never show a step finishing before its input.
    # ONLY the span (`end`) grows — `op_segments` (operator busy) and `occupancy_min`
    # (machine busy) are the real cutting time and stay untouched (span > occupancy,
    # exactly how the classic engine reports it).
    # A RESUMED part runs pieces that already exist, so it is not paced by the step
    # before it (which is making OTHER pieces) and does not pace the step after it.
    by_batch = defaultdict(list)
    for e in entries:
        by_batch[e.batch_id].append(e)
    for es in by_batch.values():
        es.sort(key=lambda e: e.process_seq)
        paced = None
        for e in es:
            if id(e) in resumed:
                continue
            if paced is not None and e.end < paced:
                e.end = paced
            paced = e.end

    entries.sort(key=lambda e: (e.start, e.batch_id, e.process_seq))
    return entries


# A fingerprint the API mixes into its plan-staleness signature
# (api/main.py:_inputs_signature), so a change to how the new engine allocates
# work (e.g. dropping automatic operator-shift rotation, 2026-08-05) correctly
# flags an applied optimization stale instead of replaying old ranks under new
# semantics behind a green banner.
# The scheduler's SEMANTICS version. Saved optimization ranks were scored under a
# specific placement policy, so ANY deploy that changes how operations are placed must
# bump this: `api._inputs_signature` folds it in, which flags the applied optimization
# stale, shows the "run Start deep search" banner, and lets the next Done click
# actually re-run a contest instead of skipping on "nothing changed". Forgetting it
# replays old ranks under new semantics behind a green banner.
# v3 (2026-08-09) = two placement changes in one day: the routing gate + piece-flow
# guard in `_preplace_frozen` (in-progress ops no longer run before the step feeding
# them) and first-fit gap backfill (`_first_fit_on_machine`).
# v5 (2026-08-11) = a frozen op runs the WHOLE clubbed batch's remaining pieces, not
# just the punched SO line's (`_ppc_frozen`) — real work moved, so ranks scored under
# the old semantics are stale.
# v6 (2026-08-31) = a machine can be marked out of service for maintenance, so the
# engine no longer offers its windows on those days (`ppc_engine.worktime.iter_windows`)
# and a frozen op pinned to a machine that is down during its window is released back
# to normal scheduling (`_ppc_frozen`). Real work moves.
# v8 (2026-09-22) = no idle holes: work is laid in the free stretches of whoever is
# qualified and on shift (a window is no longer refused because one person was not
# free for the whole of it), a machine carries the spans of its committed jobs
# instead of a single "free from" time (ready work takes the earliest stretch it
# fits whole; manual work runs around other jobs), and a person may move to another
# machine within a shift once their job ends. Real work moves, on every book.
# v9 (2026-09-27) = an in-progress step never lets its batch skip a step the batch
# still owes: it resumes only the pieces already past that step, and the rest go
# through it first (`flow_scheduler._preplace_frozen`). Real work moves wherever a
# clubbed batch mixes stages or an outsourced step still has pieces out.
# v11 (2026-10-04) = planning schedules every CNC/VMC step at the Excel cycle time
# + 30% (`engine/planning_time.py`); the workbook keeps the original. Real work moves.
# v13 (2026-10-06, owner amendment, spec section 8) = a published job that is late
# lets the ready jobs behind it on its machine go first (no strict turn), and an
# outsourced step whose previous step was entered complete returns at sent + lead
# time instead of a full lead time from now. Real work moves on a held plan.
SCHEDULER_FINGERPRINT = "new-engine-v13-ready-turn-os-sent"


def run(batches, config=None, notes=None, masters=None, machine_lost_min=None,
        reserved=None, frozen=None, occupancy=None, published=None, **kw):
    """Scheduler seam contract: prioritized `batches` -> list[ScheduleEntry], via the new
    operator-stable engine.

    The batches arrive already in priority order (Rules 1-3, or a saved optimization's
    rank map), so that order IS the sequence handed to the new decoder — the new engine
    schedules them in exactly the priority the rest of the pipeline decided.

    ``occupancy`` (optional) is what an EARLIER planning stage already committed —
    see occupancy_from_entries. Present only on stage 2 of the Add New Orders quote;
    ``None`` everywhere else, which is byte-identical to before.

    ``published`` (optional) is the published plan (``freeze.schedule_projection`` rows
    of the last applied plan): every op it covers keeps its machine and is placed in the published order, a
    late job letting ready ones go first (fixed plan, 2026-10-06, spec section 8). ``None``/empty is byte-identical to before.
    """
    if not batches:
        return []
    # Operators are APP-OWNED — overlay them onto the workbook masters (the sheet is a
    # fossil), so a delete/edit/rotation in Settings is what actually schedules.
    new_masters = _with_unavailability(_apply_app_operators(
        _new_masters(bool(getattr(config, "flexible_machines", False))), masters), reserved)
    if occupancy:
        from dataclasses import replace as _replace
        new_masters = _replace(new_masters, calendar=_replace(
            new_masters.calendar,
            machine_busy=occupancy.get("machine") or {},
            operator_busy=occupancy.get("operator") or {},
            machine_shift_operator=occupancy.get("assign") or {}))
    sched_cfg = _plan_config(config)
    orders, batch_by_key = _orders_from_batches(batches, new_masters,
                                                first_start=sched_cfg.first_start)
    if not orders:
        return []
    # Sequence from the ROUTED orders only (unrouted batches were skipped above), preserving
    # the incoming priority order.
    sequence = [o.key for o in orders]
    # A fixed-plan repair never releases a half-finished job from a down machine (D11);
    # the kwarg is passed only then, so every other call is exactly as before.
    _hold = {"release_on_downtime": False} if published else {}
    ppc_frozen = (_ppc_frozen(frozen, orders, batch_by_key, new_masters,
                              sched_cfg.plan_start.date(), **_hold) if frozen else None)
    ppc_pins = None
    if published:
        ppc_pins, problems = _ppc_pins(published, orders, batch_by_key, new_masters)
        if notes is not None:
            notes.extend(problems)
    sched = decode(orders, sequence, new_masters, sched_cfg, frozen=ppc_frozen,
                   pins=ppc_pins)
    return _entries_from_schedule(sched, batch_by_key)


def optimize_sequence(so_lines, config, masters, *, reserved=None, budget_evals=150,
                      seed=42, on_progress=None, should_cancel=None, frozen=None,
                      seed_ranks=None):
    """Sequence-only search for the NEW engine at the config's overlap. The cloud contest
    sweeps overlaps EXTERNALLY (one candidate per overlap) and calls this per candidate, so
    across candidates it becomes the full overlap × sequence contest — just distributed and
    at scale on GitHub Actions. Returns the old OptimizeResult so the contest/apply machinery
    is unchanged."""
    from engine.optimizer import OptimizeResult, plan_metrics, ranks_for
    from engine.rules import rule1_consolidate

    from ppc_engine.optimize import optimize as new_optimize

    # App-owned operators (the search must optimize against the SAME crew the plan runs).
    nm = _with_unavailability(_apply_app_operators(
        _new_masters(bool(getattr(config, "flexible_machines", False))), masters), reserved)
    cfg = _plan_config(config)
    plan_start = getattr(config, "plan_start_date", None) or date.today()
    batches = rule1_consolidate.run(so_lines, config)
    if not batches:
        return OptimizeResult()
    orders, batch_by_key = _orders_from_batches(batches, nm, first_start=cfg.first_start)
    ppc_frozen = (_ppc_frozen(frozen, orders, batch_by_key, nm,
                              cfg.plan_start.date()) if frozen else None)
    # Report EVERY plan (on_eval), not just improvements, so the live counter climbs steadily.
    prog = (lambda evals, _sc: on_progress(evals, None)) if on_progress else None
    res = new_optimize(orders, nm, cfg, budget=int(budget_evals), seed=int(seed), on_eval=prog,
                       frozen=ppc_frozen, should_cancel=should_cancel,
                       seed_sequence=_incumbent_sequence(batches, batch_by_key, seed_ranks,
                                                         config, masters))
    best_batches = [batch_by_key[k] for k in res.best_sequence if k in batch_by_key]
    ranks = ranks_for(best_batches)
    # Measure the winner against the SAME crew + reservations the plan actually runs.
    # (masters/reserved MUST be keyword args — run()'s 3rd positional is `notes`, so
    # `run(best_batches, config, masters)` silently scored the winner with masters=None
    # → the workbook's full operator sheet, promising a plan the app crew can't match.)
    winner_sched = run(best_batches, config=config, masters=masters, reserved=reserved, frozen=frozen)
    winner_metrics = plan_metrics(winner_sched, so_lines, plan_start,
                                  ceiling_days=getattr(config, "worst_ceiling_days", None),
                                  with_distribution=True,
                                  promise_slack_days=getattr(config, "committed_promise_slack_days", 3))
    return OptimizeResult(ranks=ranks, best=winner_metrics, evals=res.evaluations,
                          improved=True, cancelled=res.cancelled)


def tune(so_lines, config, masters, *, budget_per_eval=150, seed=42, on_step=None, reserved=None, frozen=None, should_cancel=None, seed_ranks=None):
    """The CONTINUOUS overlap optimizer + sequence search (the 'atom optimizer').

    Golden-section search over the overlap value: it treats "best plan score achievable at
    overlap x" as a function of x and homes in on its true minimum — a CONTINUOUS value like
    0.78 / 0.82 / 0.913, not a fixed grid point. Each probe runs the full sequence search
    (comparing many plans), so it optimizes the overlap AND the job order together.

    ``on_step(cumulative_plans, best_score_so_far)`` is fired after every plan for a live
    tracker. Returns ``(ranks, best_overlap_percent, winner_metrics_old_space, plans)``.
    """
    from dataclasses import replace

    from engine.optimizer import plan_metrics, ranks_for
    from engine.rules import rule1_consolidate

    from ppc_engine.optimize import tune_overlap
    from ppc_engine.scheduler import decode

    # App-owned operators — same overlay as run()/optimize_sequence().
    new_masters = _with_unavailability(_apply_app_operators(
        _new_masters(bool(getattr(config, "flexible_machines", False))), masters), reserved)
    base = _plan_config(config)
    plan_start = getattr(config, "plan_start_date", None) or date.today()

    batches = rule1_consolidate.run(so_lines, config)
    if not batches:
        return {}, int(round(base.overlap * 100)), {}, 0
    orders, batch_by_key = _orders_from_batches(batches, new_masters,
                                                first_start=base.first_start)
    ppc_frozen = (_ppc_frozen(frozen, orders, batch_by_key, new_masters,
                              base.plan_start.date()) if frozen else None)

    tr = tune_overlap(orders, new_masters, base, lo=0.5, hi=0.95, seeds=(int(seed),),
                      budget_per_eval=int(budget_per_eval), tol=0.01, coarse=5, on_step=on_step,
                      frozen=ppc_frozen, should_cancel=should_cancel,
                      seed_sequence=_incumbent_sequence(batches, batch_by_key, seed_ranks,
                                                        config, masters))

    best_batches = [batch_by_key[k] for k in tr.best_sequence if k in batch_by_key]
    ranks = ranks_for(best_batches)
    # Report metrics at the APPLIED (integer-%) overlap, not the continuous best, so the
    # before/after panel matches the plan the app actually re-plans (no overstated gain).
    overlap_pct = int(round(tr.best_overlap * 100))
    won_cfg = replace(base, overlap=overlap_pct / 100.0)
    winner_metrics = plan_metrics(
        _entries_from_schedule(decode(orders, tr.best_sequence, new_masters, won_cfg, frozen=ppc_frozen), batch_by_key),
        so_lines, plan_start, ceiling_days=getattr(config, "worst_ceiling_days", None),
        with_distribution=True,
        promise_slack_days=getattr(config, "committed_promise_slack_days", 3))
    return ranks, overlap_pct, winner_metrics, tr.evaluations


def sweep_optimize(so_lines, config, masters, *, budget_evals=150, seed=42,
                   on_progress=None, should_cancel=None, base_reserved=None, frozen=None,
                   seed_ranks=None, **kw):
    """Local fallback for 'Start deep search'. Runs the golden-section tune once per
    machine-set (Allotted-only, then Allotted+Suggested) and keeps the better plan by
    score — the third Optimize dimension. Returns the old SweepResult shape."""
    from dataclasses import replace
    from engine.optimizer import OptimizeResult, SweepResult, score

    per = max(15, int(budget_evals) // 10)
    best = None                       # (ranks, overlap_pct, metrics, plans, flexible)
    offset = {"n": 0}
    cancelled = False

    for flex in (False, True):
        def _step(plans, _best, _flex=flex):
            if on_progress:
                on_progress(offset["n"] + plans, (best or (None,) * 3)[2] if best else {})
        cfg = replace(config, flexible_machines=flex)
        ranks, overlap_pct, metrics, plans = tune(so_lines, cfg, masters,
                                                  budget_per_eval=per, seed=seed, on_step=_step,
                                                  reserved=base_reserved, frozen=frozen,
                                                  should_cancel=should_cancel,
                                                  seed_ranks=seed_ranks)
        offset["n"] += plans
        if ranks and (best is None or score(metrics) < score(best[2])):
            best = (ranks, overlap_pct, metrics, plans, flex)
        # "Stop & keep best": the tune above already halted promptly (it polls
        # should_cancel per eval); don't start the next machine-set pass.
        if should_cancel and should_cancel():
            cancelled = True
            break

    if best is None:
        return SweepResult(overlap_percent=int(round(_plan_config(config).overlap * 100)),
                           knob="overlap", flexible_machines=False,
                           result=OptimizeResult(evals=0, best=None), table=[], evals=offset["n"],
                           cancelled=cancelled)
    ranks, overlap_pct, metrics, plans, flex = best
    result = OptimizeResult(ranks=ranks, best=metrics, evals=offset["n"], improved=True, cancelled=cancelled)
    return SweepResult(overlap_percent=overlap_pct, knob="overlap", flexible_machines=flex,
                       result=result, table=[], evals=offset["n"], cancelled=cancelled)
