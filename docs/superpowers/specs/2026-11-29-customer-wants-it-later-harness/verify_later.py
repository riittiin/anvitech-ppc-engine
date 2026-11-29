"""Real-flow probe for "Customer wants it later" on a copy of a real book.

Copies a store (built by build_store.py) into a scratch dir, drives the REAL API
(TestClient on api.main) at a fixed IST clock (29-11-2026 07:00), first puts work
in progress on the floor (6 punches on planned first steps, then Done, so a
published plan and a frozen set are in force), then runs three accepts in a chain
(1 line, 3 lines, 10 lines) through PUT /new-orders/drafts -> POST
/new-orders/quote -> POST /new-orders/later (preview, timed) -> POST
/new-orders/later add=true (timed) -> POST /run. Every wanted line asks for a
date OFFSET days after its own quoted completion.

Accept shapes (item codes taken from the book's own routings, in sorted order):
  1 line : item A, wanted.
  3 lines: item B twice (both wanted: the same-item pair) + item C NOT wanted.
  10 lines: items D..J, one of them twice (wanted pair), two lines not wanted.

Per accept it records: (1) preview completion vs Orders-tab expected end after
add (mismatches); (2) existing orders whose expected end moved (before vs after
add; earlier accepts count as existing); (3) STARTED_BEFORE_START_DATE report rows
AND held-order entries (and op segments) starting before 00:00 of start_from, read
from the schedule itself and from the published plan; (4) routing /
qualification / batch-quantity rows in the same report; (5) the same-item pair:
one start-from date and one batch id.

  --optimize  after the accepts: POST /optimize/done, a 15-plan local Optimize +
              apply, /run, then (3) and (4) again and start_from unchanged.
  --edge      instead of the chain: one accept of 3 lines asking +1/+2/+3 days.

Usage: python -B verify_later.py <store_dir> <offset_days> [--optimize] [--edge]
Run from the repo root of the commit under test. Prints one JSON object.
"""
import json, os, shutil, sys, tempfile, time
from datetime import date, datetime, time as dtime, timedelta

SRC, OFFSET = sys.argv[1], int(sys.argv[2])
OPT, EDGE = "--optimize" in sys.argv, "--edge" in sys.argv
work = tempfile.mkdtemp(prefix="later-flow-")
shutil.copytree(SRC, os.path.join(work, "s"))
for k in ("MONGODB_URI", "UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN",
          "GITHUB_DISPATCH_TOKEN", "OPTIMIZE_WORKER_SECRET"):
    os.environ.pop(k, None)
ADMIN = ("verify-admin", "verify-admin-pw-" + os.urandom(4).hex())
os.environ.update(DEFAULT_SCHEDULER="new", AUTO_OPTIMIZE="0", STORE_DIR=os.path.join(work, "s"),
                  ADMIN_USERNAME=ADMIN[0], ADMIN_PASSWORD=ADMIN[1])
sys.path.insert(0, os.getcwd())
from fastapi.testclient import TestClient  # noqa: E402
from api import main as m  # noqa: E402
from engine import book_store, freeze  # noqa: E402

m._ist_now = lambda: datetime(2026, 11, 29, 7, 0)
c = TestClient(m.app)
assert c.post("/login", data={"username": ADMIN[0], "password": ADMIN[1]},
              follow_redirects=False).status_code == 303
SEP = "\x1f"
BAD_KINDS = ("ROUTING_ORDER_VIOLATION", "OPERATOR_NOT_QUALIFIED", "BATCH_QTY_SHORT")


def rows(table):
    return [dict(zip(table["columns"], r)) for r in table["rows"]]


def run():
    m._PLAN_CACHE["key"] = None
    m._PLAN_CACHE["result"] = None
    r = c.post("/run", json={})
    assert r.status_code == 200, r.text[:300]
    return r.json(), m._PLAN_CACHE["artifacts"]["plan_run"].schedule


def held_check(body, sched):
    """(3) and (4): report rows, and every held order's entries read directly."""
    kinds = [r["Kind"] for r in rows(body["report"])]
    held = {k: o.start_from for k, o in book_store.load_active_orders().items() if o.start_from}
    early = 0
    early_pub = 0
    checked = 0
    for e in sched:
        for so in e.so_refs:
            sf = held.get((so, e.item_code))
            if sf is None:
                continue
            floor = datetime.combine(sf, dtime.min)
            checked += 1
            starts = [e.start] + [s for s, _t, _o in (e.op_segments or [])]
            if min(starts) < floor:
                early += 1
    for r in book_store.load_last_applied_schedule() or []:
        for so in r.get("so_refs") or []:
            sf = held.get((so, r["item_code"]))
            if sf is None:
                continue
            st = r["start"] if isinstance(r["start"], datetime) else datetime.fromisoformat(r["start"])
            if st < datetime.combine(sf, dtime.min):
                early_pub += 1
    return {"held_orders": len(held), "held_entries_checked": checked,
            "entries_before_start_from": early,
            "published_rows_before_start_from": early_pub,
            "STARTED_BEFORE_START_DATE": kinds.count("STARTED_BEFORE_START_DATE"),
            **{k: kinds.count(k) for k in BAD_KINDS}}


def punch_round(sched, skip, n=3):
    first = {}
    for e in sched:
        if e.machine in ("OS / Outsourced", "Off-machine") or not e.operator:
            continue
        for so in e.so_refs:
            k = (so, e.item_code)
            if k in skip:
                continue
            if k not in first or e.process_seq < first[k].process_seq:
                first[k] = e
    done = []
    for k in sorted(first):
        e = first[k]
        if e.process_seq != min(p.seq for p in m._current_masters().routings[e.item_code].processes):
            continue
        r = c.post("/actuals", json={
            "so_no": k[0], "item_code": k[1], "entry_date": "2026-11-29", "shift": "1st shift",
            "process": e.process_name, "operator": e.operator, "qty_produced": 1,
            "machine": e.machine, "shift_minutes": 630})
        assert r.status_code == 200, (k, r.text[:300])
        done.append(k)
        if len(done) == n:
            break
    return done


# --- work in progress + a published plan in force
body, sched = run()
p1 = punch_round(sched, set())
body, sched = run()
punch_round(sched, set(p1))
assert c.post("/optimize/done").status_code == 200
body, sched = run()
frozen = len(book_store.load_frozen_ops() or [])

masters = m._current_masters()
book_items = sorted({o.item_code for o in book_store.load_active_orders().values()})
items = [i for i in book_items if i in masters.routings
         and any(("CNC" in str(p.allotted_machine or "").upper() or "VMC" in str(p.allotted_machine or "").upper())
                 and p.cycle_time for p in masters.routings[i].processes)]
assert len(items) >= 12, len(items)
serial = iter(range(9001, 9999))


def accept(spec):
    """spec: list of (item, wanted?) -> per-accept measurements."""
    before, _s = run()
    before_end = dict(before["expected_end"])
    drafts = [{"so_no": str(next(serial)), "item_code": it, "qty": 40} for it, _w in spec]
    r = c.put("/new-orders/drafts", json={"drafts": drafts})
    assert r.status_code == 200, r.text[:300]
    saved = r.json()["drafts"]
    q = c.post("/new-orders/quote")
    assert q.status_code == 200, q.text[:300]
    q = q.json()
    qdone = {(l["so_no"], l["item_code"]): l["completion"] for l in q["lines"]}
    dates = {}
    for d, (_it, wanted) in zip(saved, spec):
        k = (d["so_no"], d["item_code"])
        if wanted:
            dates[k[0] + SEP + k[1]] = (date.fromisoformat(qdone[k]) + timedelta(days=OFFSET)).isoformat()
    t = time.perf_counter()
    pv = c.post("/new-orders/later", json={"stamp": q["stamp"], "dates": dates, "add": False})
    t_prev = time.perf_counter() - t
    assert pv.status_code == 200, pv.text[:300]
    pv = pv.json()
    t = time.perf_counter()
    ad = c.post("/new-orders/later", json={"stamp": pv["stamp"], "dates": dates, "add": True})
    t_add = time.perf_counter() - t
    assert ad.status_code == 200, ad.text[:300]
    ad = ad.json()
    after, sched = run()
    after_end = after["expected_end"]
    new_keys = {l["so_no"] + SEP + l["item_code"] for l in pv["lines"]}
    mism = [l for l in pv["lines"] if after_end.get(l["so_no"] + SEP + l["item_code"]) != l["completion"]]
    mism_add = [l for l in ad["lines"] if after_end.get(l["so_no"] + SEP + l["item_code"]) != l["completion"]]
    moved = [k for k, v in before_end.items() if k not in new_keys and after_end.get(k) != v]
    # (5) same-item wanted pairs: one start_from, one batch
    stored = book_store.load_active_orders()
    pairs = []
    by_item = {}
    for d, (it, wanted) in zip(saved, spec):
        if wanted:
            by_item.setdefault(it, []).append(d["so_no"])
    for it, sos in by_item.items():
        if len(sos) < 2:
            continue
        sfs = {stored[(so, it)].start_from for so in sos}
        bids = {e.batch_id for e in sched if e.item_code == it and set(sos) & set(e.so_refs)}
        together = all(set(sos) <= set(e.so_refs) for e in sched
                       if e.item_code == it and set(sos) & set(e.so_refs))
        pairs.append({"start_froms": len(sfs), "batch_ids": len(bids), "all_entries_carry_both": together})
    # unwanted lines: never held
    unwanted_held = sum(1 for d, (it, w) in zip(saved, spec) if not w and stored[(d["so_no"], it)].start_from)
    # stored delivery == typed date for wanted lines
    deliv_bad = sum(1 for k, v in dates.items()
                    if stored[tuple(k.split(SEP))].delivery_date.isoformat() != v)
    return {"lines": len(spec), "wanted": len(dates), "verified": pv["verified"],
            "held": sum(1 for l in pv["lines"] if l["start_from"]),
            "meets": sum(1 for l in pv["lines"] if l["meets"]),
            "preview_vs_orders_tab_mismatches": len(mism), "add_vs_orders_tab_mismatches": len(mism_add),
            "existing_checked": len(before_end), "existing_moved": len(moved),
            "same_item_pairs": pairs, "unwanted_lines_held": unwanted_held,
            "stored_delivery_not_typed": deliv_bad,
            "preview_s": round(t_prev, 2), "add_s": round(t_add, 2),
            **held_check(after, sched)}


out = {"offset": OFFSET, "frozen_ops": frozen, "existing_orders": len(body["expected_end"])}
if EDGE:
    before, _s = run()
    drafts = [{"so_no": str(next(serial)), "item_code": it, "qty": 40} for it in items[:3]]
    saved = c.put("/new-orders/drafts", json={"drafts": drafts}).json()["drafts"]
    q = c.post("/new-orders/quote").json()
    dates = {l["so_no"] + SEP + l["item_code"]:
             (date.fromisoformat(l["completion"]) + timedelta(days=i + 1)).isoformat()
             for i, l in enumerate(q["lines"])}
    pv = c.post("/new-orders/later", json={"stamp": q["stamp"], "dates": dates, "add": False}).json()
    ad = c.post("/new-orders/later", json={"stamp": pv["stamp"], "dates": dates, "add": True})
    assert ad.status_code == 200, ad.text[:300]
    stored = book_store.load_active_orders()
    after, sched = run()
    out["edge"] = [{"days_after_quote": i + 1, "preview_start_from": l["start_from"],
                    "stored_start_from": _o.start_from and _o.start_from.isoformat(),
                    "delivery_is_typed": _o.delivery_date.isoformat() == dates[l["so_no"] + SEP + l["item_code"]],
                    "orders_tab_end_eq_preview": after["expected_end"].get(l["so_no"] + SEP + l["item_code"]) == l["completion"]}
                   for i, l in enumerate(pv["lines"])
                   for _o in [stored[(l["so_no"], l["item_code"])]]]
    out["edge_existing_moved"] = sum(1 for k, v in before["expected_end"].items()
                                     if k not in dates and after["expected_end"].get(k) != v)
else:
    it = iter(items)
    A = next(it); B = next(it); C_ = next(it)
    D = [next(it) for _ in range(7)]
    specs = [[(A, True)],
             [(B, True), (B, True), (C_, False)],
             [(D[0], True), (D[0], True), (D[1], True), (D[2], True), (D[3], True),
              (D[4], True), (D[5], True), (D[6], True), (items[-1], False),
              (items[-2], False)]]
    out["accepts"] = [accept(s) for s in specs]
    if OPT:
        held_before = {k: o.start_from for k, o in book_store.load_active_orders().items() if o.start_from}
        assert c.post("/optimize/done").status_code == 200
        b2, s2 = run()
        out["after_done"] = held_check(b2, s2)
        m._OPT_BUDGETS = {"quick": 15, "deep": 15}
        t = time.perf_counter()
        st = m._start_optimize(budget_evals=15, label="quick", background=False)
        out["optimize_state"] = st.get("state")
        m._optimize_apply()
        out["optimize_s"] = round(time.perf_counter() - t, 1)
        b3, s3 = run()
        out["after_optimize"] = held_check(b3, s3)
        out["queue_after_optimize"] = len(book_store.load_new_order_queue())
        held_after = {k: o.start_from for k, o in book_store.load_active_orders().items() if o.start_from}
        out["start_from_unchanged"] = held_after == held_before
        out["held_after_optimize"] = len(held_after)
print(json.dumps(out, default=str))
shutil.rmtree(work, ignore_errors=True)
