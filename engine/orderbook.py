"""Order-book logic — pure functions over orders + actuals (no storage/IO here).

This is the stateful layer's brain: it decides how an upload merges into the book,
derives each order's status, and produces the active SO-lines (with remaining qty)
that feed the unchanged Rules 1-6. Keeping it pure makes every rule here testable
in isolation; persistence lives in ``book_store``.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from datetime import timedelta

import re as _re

from .models import Order, SOLine, fmt_date
from .loaders import normalize_process_name, parse_resource_candidates

PENDING = "Pending"
RUNNING = "Running"
COMPLETE = "Complete"

_norm = normalize_process_name   # shared canonical process-name key (see loaders)

DISPATCH_NAMES = {"DISPATCH", "DISAPTCH"}   # accepts the real-data misspelling


def is_dispatch(name) -> bool:
    """True if a process name is the DISPATCH gate — tolerant of case, spaces and
    the transposed misspelling 'DISAPTCH' seen in the real workbook."""
    return _re.sub(r"[^A-Z0-9]", "", str(name or "").upper()) in DISPATCH_NAMES


def process_is_outsourced(routing, process_name) -> bool:
    """True if the named process is an OUTSOURCED (OS) step — its ALLOTTED machine
    resource is the sentinel ``OS``.

    STRICT signal, owner-chosen (2026-07-26): the Allotted M/c column reading OS is the
    definitive, guaranteed outsourcing signal. The Suggested cell and an 'OS' in the
    process NAME alone do NOT count (a step named 'CNC OS' but allotted a real machine —
    the sample's 'CNC OS' on CNC1/CNC2 — is in-house). An in-house operator does not run
    outsourced work, so Capture Actuals does not require an operator for these steps.
    Matches the process by normalized name; False when the routing/process is unknown or
    the allotted machine is anything other than OS. (Real-data note: 9 Test8 steps named
    '... OS' with a BLANK Allotted cell are NOT exempt under this strict rule — they need
    'OS' written into their Allotted column in the master, an owner-accepted data fix.)"""
    if routing is None:
        return False
    key = _norm(process_name or "")
    for p in routing.processes:
        if _norm(p.name) == key:
            return "OS" in parse_resource_candidates(p.allotted_machine)
    return False


def finished_gate(routing) -> str:
    """The process whose good qty actually fulfils the order (finished goods).

    A piece is finished only when it clears the **DISPATCH** step ('consider it
    done / shipped'). A routing without a DISPATCH step (e.g. one ending in
    PACKING) uses its **last** step instead. Returns the gate's process name as
    written in the routing, or '' if the routing has no processes.

    Earlier (intermediate) steps are work-in-progress: recorded for output and
    downtime, but they do NOT reduce the order — that was the WIP-counted-as-
    finished bug this guards against."""
    if routing is None or not routing.processes:
        return ""
    for p in routing.processes:
        if is_dispatch(p.name):
            return p.name
    return routing.processes[-1].name


def finished_good_by_order(actuals, masters) -> dict:
    """Good qty that actually fulfils each order (keyed by the ``(SO number, item
    code)`` pair) = good produced at the item's **finished-goods gate** (DISPATCH,
    or the last step if there is no DISPATCH). Intermediate-process production is
    ignored here (it is WIP, not finished).

    Matching is normalized (case/space-insensitive). An item with no routing has
    no gate to check, so its good qty is counted as-is (best effort — such items
    are not schedulable anyway)."""
    routings = masters.routings if masters else {}
    good = defaultdict(float)
    for a in actuals:
        routing = routings.get(a.item_code)
        if routing is None:
            good[a.key] += (a.qty_produced - a.qty_rejected)   # no recipe to gate on
            continue
        if _norm(a.process) == _norm(finished_gate(routing)):
            good[a.key] += (a.qty_produced - a.qty_rejected)
    return {k: max(v, 0.0) for k, v in good.items()}   # net rejections, clamp ≥ 0


def completed_by_process(actuals) -> dict:
    """Good qty completed per (SO number, item code, normalized process) across all
    entries — the per-step progress the floor punches in. Keyed by the full order
    pair *plus* process, so two items sharing an SO number (and even a process name)
    never bleed into each other. Drives 'continue from reality' re-planning: each
    process is re-scheduled at ordered − its completed qty.

    Rejections are netted across ALL entries then clamped at ≥ 0 (NOT per entry) —
    so 100 produced then 20 rejected later nets 80 done, and the 20 rejects stay to
    be redone. (Per-entry clamping would have over-counted and shipped shortages.)"""
    done = defaultdict(float)
    for a in actuals:
        done[(a.so_no, a.item_code, _norm(a.process))] += (a.qty_produced - a.qty_rejected)
    return {k: max(v, 0.0) for k, v in done.items()}


def process_completed_on(actuals, ordered_by_key) -> dict:
    """(SO number, item code, normalized process) -> the date of the punch that
    brought that step's good qty up to the line's ordered qty, for every step that is
    complete now (D12, 2026-10-06: the parts of an outsourced step went to the vendor
    the day the step before it was entered as complete).

    Same accounting as ``completed_by_process`` (good = produced - rejected, netted
    across entries), walked in date order (ties: entry order). A later reject that
    takes the step below its ordered qty un-completes it; a remake completes it again
    on the remake's date, so the date is the LAST crossing. Lines not in
    ``ordered_by_key`` ({(so, item): ordered qty}) are ignored."""
    events = defaultdict(list)
    for i, a in enumerate(actuals):
        if a.key in ordered_by_key and a.entry_date is not None:
            events[(a.so_no, a.item_code, _norm(a.process))].append(
                (a.entry_date, i, (a.qty_produced or 0.0) - (a.qty_rejected or 0.0)))
    out = {}
    for k, evs in events.items():
        need = ordered_by_key[k[:2]]
        run, on = 0.0, None
        for d, _i, g in sorted(evs):
            before, run = run, run + g
            if before < need <= run:
                on = d
        if on is not None and run >= need:
            out[k] = on
    return out


def _process_totals(actuals, so_no, item_code):
    """Per-process (produced, good) totals for ONE order — the accounting the feedback
    precedence guard shares with ``completed_by_process`` (same ``_norm``, same good =
    produced − rejected). ``produced`` = pieces the step consumed; ``good`` = pieces it
    passed on (clamped ≥ 0)."""
    produced, good = {}, {}
    for a in actuals:
        if a.so_no == so_no and a.item_code == item_code:
            n = _norm(a.process)
            produced[n] = produced.get(n, 0.0) + (a.qty_produced or 0.0)
            good[n] = good.get(n, 0.0) + ((a.qty_produced or 0.0) - (a.qty_rejected or 0.0))
    return produced, {k: max(v, 0.0) for k, v in good.items()}


def precedence_cap_error(actuals, so_no, item_code, punched_process,
                         routing, ordered_qty):
    """Piece-flow guard (feedback-precedence spec, 2026-07-25): the cumulative pieces
    recorded at ``punched_process`` (already reflected in ``actuals``) must not exceed
    the good qty that cleared the process immediately before it in ``routing`` — or
    ``ordered_qty`` for the first process. Returns an error message, or ``None`` when
    allowed. Pure: ``actuals`` is the full list; only this order's entries count. A
    missing routing or a process not in the routing is allowed (can't validate)."""
    if routing is None:
        return None
    procs = sorted(routing.processes, key=lambda p: p.seq)
    names = [_norm(p.name) for p in procs]
    tgt = _norm(punched_process)
    if tgt not in names:
        return None
    idx = names.index(tgt)
    produced, good = _process_totals(actuals, so_no, item_code)
    got = produced.get(tgt, 0.0)
    if idx == 0:
        if got > ordered_qty:
            return (f"Can't record {got:g} at '{procs[0].name}'. The order is only for "
                    f"{ordered_qty:g} pieces in total.")
        return None
    cap = good.get(names[idx - 1], 0.0)
    if got > cap:
        prev = procs[idx - 1]
        return (f"Can't record {got:g} at '{procs[idx].name}'. Only {cap:g} pieces have cleared "
                f"the step before it, '{prev.name}'. Entries add up across days, so check "
                f"'{prev.name}' first.")
    return None


def rollback_cap_error(actuals_after_removal, removed, routing):
    """Rollback guard: after removing ``removed``, the good qty at its process must
    still be ≥ the pieces already recorded at the immediately-following process (you
    can't retro-create the illegal downstream>upstream state). Returns a message or
    ``None``. Pure."""
    if routing is None:
        return None
    procs = sorted(routing.processes, key=lambda p: p.seq)
    names = [_norm(p.name) for p in procs]
    tgt = _norm(removed.process)
    if tgt not in names:
        return None
    idx = names.index(tgt)
    if idx + 1 >= len(procs):
        return None
    produced, good = _process_totals(actuals_after_removal, removed.so_no, removed.item_code)
    succ_recorded = produced.get(names[idx + 1], 0.0)
    if succ_recorded > good.get(tgt, 0.0):
        succ = procs[idx + 1]
        return (f"Can't undo this '{procs[idx].name}' entry. {succ_recorded:g} pieces are already "
                f"recorded at the later step '{succ.name}'. Undo '{succ.name}' first.")
    return None


def latest_actual_date(actuals):
    """The most recent date any production was punched, or None if no actuals."""
    return max((a.entry_date for a in actuals), default=None)


def actuals_on_latest_date(actuals) -> list:
    """Only the entries on the latest punched date. The Capture-Actuals 'Saved
    entries' list shows just these (and only these are rollback-able), so the list
    stays one day long instead of growing without bound; earlier days are locked but
    remain in the record + the per-item rollup."""
    d = latest_actual_date(actuals)
    return [a for a in actuals if a.entry_date == d] if d is not None else []


def effective_plan_start_date(actuals, config_start_date, calendar):
    """The date the plan should start from.

    Normally the configured start (``config_start_date``). Once production has been
    punched, it advances to the **next working day after the latest actual's date** —
    that day's work is done and over, so the re-plan continues from the next day's
    first shift instead of restarting from the original date (fixing the bug where
    completed days were 'forgotten' and the remaining work was squeezed too early).
    Never moves earlier than the configured start (an old actual can't drag it back).
    Non-working days (weekly off / holidays) are skipped."""
    latest = latest_actual_date(actuals)
    if latest is None:
        return config_start_date
    nxt = latest + timedelta(days=1)
    while not calendar.is_working_day(nxt):
        nxt += timedelta(days=1)
    return max(config_start_date, nxt)


def orders_with_actuals(actuals) -> set:
    """Orders — ``(SO number, item code)`` pairs — that have at least one recorded
    actual, i.e. work has started. Drives the Running status independently of how
    much is *finished*. Keyed by the pair so one item line starting does not mark a
    sibling item line (same SO#) as started."""
    return {a.key for a in actuals}


def derive_status(order: Order, started_orders: set) -> str:
    """Status is derived, never stored (except the explicit ``completed`` flag).
    An order is Running once it has ANY actual (work started) — even if every
    piece is still mid-routing — and only Complete when the user ticks it.
    ``started_orders`` is a set of ``(SO number, item code)`` pairs."""
    if order.completed:
        return COMPLETE
    return RUNNING if order.key in started_orders else PENDING


def merge_upload(so_lines, active_orders: dict, completed_orders: dict, first_seen: str = ""):
    """Merge uploaded SO lines into the book. Pure — returns
    ``(new_orders, updated_orders, flags)`` and does not mutate the inputs.

    Identity is the **(SO number, item code)** pair, never the SO number alone: one
    SO number can carry several item lines and each is its own order. So SO1/A and
    SO1/B are two distinct orders, and only an exact (SO#, item) repeat is a repeat.

    * unseen (SO#, item) -> a new Pending order
    * active (SO#, item) with a DIFFERENT delivery date -> an updated copy in
      ``updated_orders`` (2026-08-04: directors revise delivery dates in the Excel
      and re-import). ``delivery_date`` is the ONLY field an upload may change —
      quantity is entangled with recorded production (remaining = ordered − good),
      so silently changing it could make an order look over-produced.
    * active (SO#, item) with the same date -> flagged only, original untouched
    * (SO#, item) in the completed archive -> flagged, never updated: it is
      archived and out of planning, so moving its date achieves nothing

    Each flag carries both ``so_no`` and ``item_code`` so the report is unambiguous.
    """
    new_orders, updated_orders, flags = [], [], []
    seen_in_upload = set()

    def _d(value):
        return fmt_date(value) if value else "none"

    for so in so_lines:
        key = so.key                       # (so_no, item_code)
        base = {"so_no": so.so_no, "item_code": so.item_code}
        if key in seen_in_upload:
            flags.append({**base, "reason": "duplicate (SO#, item) within this upload"})
            continue
        # Claim the key for EVERY branch, not just new orders: a key repeated in one
        # file must never be updated twice.
        seen_in_upload.add(key)
        if key in active_orders:
            ex = active_orders[key]
            if so.delivery_date is None:
                # A blank/unparseable date cell must never wipe a real date.
                reason = "delivery date missing or unreadable, kept the old date"
            elif ex.delivery_date != so.delivery_date:
                updated_orders.append(replace(ex, delivery_date=so.delivery_date))
                reason = (f"delivery date updated: {_d(ex.delivery_date)} → "
                          f"{_d(so.delivery_date)}")
            elif ex.ordered_qty != so.qty or ex.item_name != so.item_name:
                reason = "changed: only the delivery date can be updated by re-import"
            else:
                reason = "duplicate: already in the book"
            flags.append({**base, "reason": reason})
        elif key in completed_orders:
            flags.append({**base, "reason": "already completed: not re-added"})
        else:
            new_orders.append(Order(
                so_no=so.so_no, item_code=so.item_code, item_name=so.item_name,
                ordered_qty=so.qty, delivery_date=so.delivery_date,
                completed=False, first_seen=first_seen,
            ))
    return new_orders, updated_orders, flags


def active_so_lines(active_orders: dict, actuals, masters=None) -> list:
    """SO-lines to plan. Each non-completed order is emitted with:

    * ``qty`` = ordered − **finished** good (good at the DISPATCH/last-step gate) —
      the order's headline remaining; WIP does not reduce it; and
    * ``process_qty`` = {process -> ordered − done at THAT step} so Rule 6 re-plans
      each process at its own remaining ("continue from reality"). Only set when the
      order has recorded progress — otherwise None, so a fresh plan is byte-identical
      to today.

    Orders with nothing left to finish (remaining <= 0) are skipped."""
    good = finished_good_by_order(actuals, masters)
    done = completed_by_process(actuals)
    done_on = process_completed_on(
        actuals, {o.key: o.ordered_qty for o in active_orders.values() if not o.completed})
    routings = masters.routings if masters else {}
    started = orders_with_actuals(actuals)
    lines = []
    for o in active_orders.values():
        if o.completed:
            continue
        remaining = max(o.ordered_qty - good.get(o.key, 0.0), 0.0)
        if remaining <= 0:
            continue
        pq = on = None
        routing = routings.get(o.item_code)
        if o.key in started and routing is not None:
            pq = {_norm(p.name): max(o.ordered_qty - done.get((o.so_no, o.item_code, _norm(p.name)), 0.0), 0.0)
                  for p in routing.processes}
            on = {_norm(p.name): done_on[(o.so_no, o.item_code, _norm(p.name))]
                  for p in routing.processes
                  if (o.so_no, o.item_code, _norm(p.name)) in done_on} or None
        lines.append(SOLine(
            so_no=o.so_no, item_code=o.item_code, item_name=o.item_name,
            qty=remaining, delivery_date=o.delivery_date, process_qty=pq,
            commitment=o.commitment, promised_date=o.promised_date,
            process_done_on=on,
            must_finish_by=getattr(o, "must_finish_by", None),
            start_from=getattr(o, "start_from", None),
        ))
    return lines


def split_committed_open(so_lines):
    """Partition SO-lines into (protected, open). Protected = committed."""
    protected = [l for l in so_lines if l.commitment == "committed"]
    open_lines = [l for l in so_lines if l.commitment != "committed"]
    return protected, open_lines


def process_progress_rows(active_orders: dict, actuals, masters=None) -> list:
    """Per-(order, process) progress so the floor can see reality: how many pieces
    have cleared each step and how many remain (ordered − done). One row per process
    for each active order that has started (has at least one actual). This is the
    correct per-step WIP view — not a sum of good across steps, which double-counts."""
    done = completed_by_process(actuals)
    routings = masters.routings if masters else {}
    started = orders_with_actuals(actuals)
    rows = []
    for o in active_orders.values():
        if o.completed or o.key not in started:
            continue
        routing = routings.get(o.item_code)
        if routing is None:
            continue
        for p in routing.processes:
            c = done.get((o.so_no, o.item_code, _norm(p.name)), 0.0)
            rows.append({
                "SO No": o.so_no,
                "Item Code": o.item_code,
                "Seq": p.seq,
                "Process": p.name,
                "Completed": c,
                "Remaining": max(o.ordered_qty - c, 0.0),
            })
    return rows


def order_rows(active_orders: dict, completed_orders: dict, actuals, masters=None) -> list:
    """Rows for the Orders dashboard (active first by delivery date, completed last).

    'Finished (good)' / 'Remaining' count only good at the finished-goods gate
    (DISPATCH / last step). Per-process WIP is NOT shown here — it can't be derived
    by summing good across processes (the same pieces flow through every step, so
    that double-counts); proper per-process progress is tracked separately."""
    finished = finished_good_by_order(actuals, masters)
    started = orders_with_actuals(actuals)

    def row(o: Order, status: str):
        done = finished.get(o.key, 0.0)
        remaining = max(o.ordered_qty - done, 0.0)
        return {
            "SO No": o.so_no,
            "Item Code": o.item_code,
            "Item Name": o.item_name,
            "Ordered": o.ordered_qty,
            "Finished (good)": done,
            "Remaining": remaining,
            "SO Delivery Date": fmt_date(o.delivery_date),
            "Starts from": fmt_date(o.start_from) if o.start_from else "",
            "Status": status,
            "Completed On": fmt_date(o.completed_on) if o.completed_on else "",
            "Lane": o.commitment,
            "Promised": fmt_date(o.promised_date) if o.promised_date else "",
            "Note": "ready to complete" if (status == RUNNING and remaining <= 0) else "",
            # The day the order entered the book (ISO, "" when unknown). The Orders
            # tab tags an order added in the last 7 days NEW (2026-10-27).
            "Added on": o.first_seen or "",
        }

    # Sort by the real delivery date (not the DD-MM-YYYY display string, which
    # wouldn't sort chronologically). Active first, then completed.
    items = ([(o, derive_status(o, started)) for o in active_orders.values()]
             + [(o, COMPLETE) for o in completed_orders.values()])
    items.sort(key=lambda t: (t[1] == COMPLETE, t[0].delivery_date, t[0].so_no, t[0].item_code))
    return [row(o, status) for o, status in items]


def entry_key(so_no: str, item_code: str) -> str:
    """The (SO number, item code) pair as one JSON-safe string, so the per-order
    progress below can travel to the browser as a plain object key. Same composite
    shape ``book_store`` uses for its hashes."""
    return f"{so_no}\x1f{item_code}"


def entry_progress(active_orders: dict, actuals, masters=None) -> dict:
    """Per open (SO, item): what each routing step has done and still owes — the
    numbers the Daily Entry form shows BEFORE a punch, so the operator never has to
    leave the tab and cross-reference the Orders tab by hand (2026-08-28 spec).

    Two quantities per step, deliberately different:

    * ``still_to_make`` = ordered - good recorded at THIS step. What the order owes here.
    * ``can_enter_now`` = upstream cap - pieces already recorded at this step, where the
      cap is the good qty that cleared the PREVIOUS step (or the ordered qty at the
      first step). This is exactly what ``precedence_cap_error`` enforces on Save.

    A third field, ``cleared_before``, is the raw upstream cap itself (the good qty
    that cleared the previous step), separate from ``can_enter_now`` — which already
    has this step's own recorded pieces subtracted out. ``None`` on the first step,
    where there is no previous step to name: the UI must never derive a fake
    "pieces cleared before this one" number from ``can_enter_now`` + this step's own
    done count, because that sum is only right when nothing was rejected at this
    step, and on the first step it names a step that does not exist at all.

    Built on ``_process_totals`` — the same accounting ``precedence_cap_error`` and
    ``active_so_lines`` use — so what this offers as enterable is by construction what
    the server accepts. Pure; reporting only; the scheduler never reads it.

    Orders that are completed, or whose item has no routing, are omitted (there is no
    step list to show)."""
    routings = masters.routings if masters else {}
    out = {}
    for o in active_orders.values():
        routing = routings.get(o.item_code)
        if o.completed or routing is None:
            continue
        produced, good = _process_totals(actuals, o.so_no, o.item_code)
        procs = sorted(routing.processes, key=lambda p: p.seq)
        steps = []
        for i, p in enumerate(procs):
            n = _norm(p.name)
            done_here = good.get(n, 0.0)
            cap = o.ordered_qty if i == 0 else good.get(_norm(procs[i - 1].name), 0.0)
            steps.append({
                "seq": p.seq,
                "process": p.name,
                "done": done_here,
                "still_to_make": max(o.ordered_qty - done_here, 0.0),
                "can_enter_now": max(cap - produced.get(n, 0.0), 0.0),
                "cleared_before": None if i == 0 else cap,
            })
        out[entry_key(o.so_no, o.item_code)] = {
            "so_no": o.so_no,
            "item_code": o.item_code,
            "item_name": o.item_name,
            "ordered": o.ordered_qty,
            "delivery_date": o.delivery_date.isoformat(),
            "steps": steps,
        }
    return out


_SO_PREFIX_RE = _re.compile(r"^\d\d-\d\dSO$")


def so_prefix(today) -> str:
    """The SO-number prefix for the Indian financial year ``today`` falls in
    (1 April to 31 March): "26-27SO" from 1 April 2026 to 31 March 2027. The floor
    types only the digits after it (owner, 2026-10-07)."""
    start = today.year if today.month >= 4 else today.year - 1
    return f"{start % 100:02d}-{(start + 1) % 100:02d}SO"


def normalize_so_no(so_no, today) -> str:
    """A bare number ("228") is completed to the current year's prefix
    ("26-27SO228"); anything else is kept as typed (trimmed), so an older year's
    full number is never rewritten."""
    so = (so_no or "").strip()
    return so_prefix(today) + so if so.isdigit() else so


def validate_new_order_line(so_no, item_code, qty, active, completed, masters):
    """The message to show the director for a line typed into Add New Orders, or
    None when it is good. Pure (2026-09-08 spec).

    A duplicate is refused rather than warned: (SO number, item code) is the identity
    of an order everywhere in this system, so a second one would overwrite the first,
    including its recorded production.
    """
    so = (so_no or "").strip()
    item = (item_code or "").strip()
    if not so:
        return "Enter an SO number."
    if _SO_PREFIX_RE.match(so):
        return f"Type the SO number after {so}."
    if not item:
        return "Pick an item."
    try:
        q = float(qty)
    except (TypeError, ValueError):
        return "Enter a quantity."
    if q <= 0 or q != int(q):
        return "Enter a whole quantity greater than zero."
    if item not in masters.routings:
        return (f"Item {item} has no routing in the Item's Process Master, "
                f"so it cannot be scheduled.")
    for book in (active or {}), (completed or {}):
        for order in book.values():
            if (order.so_no.strip().lower() == so.lower()
                    and order.item_code.strip().lower() == item.lower()):
                return (f"{order.so_no} / {order.item_code} is already in the book: "
                        f"{int(order.ordered_qty)} pieces, delivery "
                        f"{order.delivery_date.strftime('%d-%b')}.")
    return None
