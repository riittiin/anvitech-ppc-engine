"""POST /new-orders/later: "Customer wants it later" (2026-11-29 spec, Task 4).

The director picks a later delivery date per draft line; the line gets a fixed
start-from date and is added at once, with no existing order moving.
"""
import importlib
import time
from datetime import date, datetime, time as dtime, timedelta

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from engine import book_store, freeze
from engine.models import fmt_date
from tests.new_sample_workbook import ITEM_A, build_new_sample_bytes

KEY = "NEW-1\x1f" + ITEM_A


def _rows(table):
    return [dict(zip(table["columns"], row)) for row in table["rows"]]


@pytest.fixture
def m(monkeypatch):
    monkeypatch.setenv("DEFAULT_SCHEDULER", "new")
    monkeypatch.delenv("GITHUB_DISPATCH_TOKEN", raising=False)
    monkeypatch.delenv("OPTIMIZE_WORKER_SECRET", raising=False)
    import api.main as mod
    importlib.reload(mod)
    return mod


@pytest.fixture
def admin(m):
    c = TestClient(m.app)
    r = c.post("/login", data={"username": "anvitech", "password": "1930rail"})
    assert r.status_code in (200, 303), r.text
    from tests.seed import upload_and_seed
    r = upload_and_seed(c, build_new_sample_bytes(), "new.xlsx")
    assert r.status_code == 200, r.text
    return c


@pytest.fixture
def user(m):
    c = TestClient(m.app)
    r = c.post("/login", data={"username": "anvitech_user", "password": "anvitech12345678"})
    assert r.status_code in (200, 303), r.text
    return c


@pytest.fixture
def quoted(admin):
    """One draft line, quoted. Returns (quote json, quoted completion date)."""
    r = admin.put("/new-orders/drafts",
                  json={"drafts": [{"so_no": "NEW-1", "item_code": ITEM_A, "qty": 25}]})
    assert r.status_code == 200, r.text
    q = admin.post("/new-orders/quote").json()
    return q, date.fromisoformat(q["lines"][0]["completion"])


def _later(admin, stamp, dates, add=False):
    return admin.post("/new-orders/later",
                      json={"stamp": stamp, "dates": dates, "add": add})


def _state():
    return (book_store.load_active_orders(), book_store.load_new_order_queue(),
            book_store.load_new_order_drafts(), book_store.load_last_applied_schedule())


def _held_entries(m):
    sched = m._PLAN_CACHE["artifacts"]["plan_run"].schedule
    return [r for r in freeze.schedule_projection(sched)
            if "NEW-1" in r["so_refs"] and r["item_code"] == ITEM_A]


def _no_early_start(m, admin, start_from):
    body = admin.post("/run").json()
    kinds = [r["Kind"] for r in _rows(body["report"])]
    assert "STARTED_BEFORE_START_DATE" not in kinds, body["report"]
    held = _held_entries(m)
    assert held, "the held order is in no plan"
    floor = datetime.combine(start_from, dtime.min)
    for r in held:
        start = r["start"] if isinstance(r["start"], datetime) else \
            datetime.fromisoformat(r["start"])
        assert start >= floor, (r, start_from)


# --- refusals ---

def test_user_role_gets_403(user):
    assert user.post("/new-orders/later",
                     json={"stamp": "x", "dates": {}, "add": False}).status_code == 403


def test_stale_stamp_is_409_and_writes_nothing(admin, quoted):
    q, done = quoted
    before = _state()
    r = _later(admin, "not-the-real-stamp", {KEY: (done + timedelta(days=20)).isoformat()},
               add=True)
    assert r.status_code == 409
    assert "plan has changed" in r.json()["detail"].lower()
    assert _state() == before


def test_a_date_earlier_than_the_quote_is_400(admin, quoted):
    q, done = quoted
    before = _state()
    r = _later(admin, q["stamp"], {KEY: (done - timedelta(days=1)).isoformat()}, add=True)
    assert r.status_code == 400
    assert "I need one earlier" in r.json()["detail"]
    assert _state() == before


def test_the_quoted_date_itself_is_not_wanted_later_so_nothing_is_400(admin, quoted):
    """Spec 6.3: a line left at its quoted date is not held. With nothing wanted
    later there is nothing for this button to do (final review finding 2)."""
    q, done = quoted
    before = _state()
    for add in (False, True):
        r = _later(admin, q["stamp"], {KEY: done.isoformat()}, add=add)
        assert r.status_code == 400, r.text
        assert r.json()["detail"] == "Pick a later date for at least one line."
    assert _state() == before


def test_bad_or_blank_date_is_400(admin, quoted):
    q, _ = quoted
    before = _state()
    for bad in ("", "not-a-date", "31-12-2026"):
        r = _later(admin, q["stamp"], {KEY: bad}, add=True)
        assert r.status_code == 400, (bad, r.text)
    r = _later(admin, q["stamp"], {"NOPE\x1fX": "2030-01-01"}, add=True)
    assert r.status_code == 400
    assert _state() == before


def test_no_dates_is_400(admin, quoted):
    q, _ = quoted
    r = _later(admin, q["stamp"], {}, add=True)
    assert r.status_code == 400


def test_no_drafts_is_400(admin):
    admin.put("/new-orders/drafts", json={"drafts": []})
    import api.main as mod
    stamp = mod._plan_fingerprint(mod._load_plan_config())
    r = _later(admin, stamp, {KEY: "2030-01-01"})
    assert r.status_code == 400


# --- preview ---

def test_preview_writes_nothing(m, admin, quoted):
    q, done = quoted
    before = _state()
    t = time.perf_counter()
    r = _later(admin, q["stamp"], {KEY: (done + timedelta(days=20)).isoformat()})
    print(f"/new-orders/later preview wall time: {time.perf_counter() - t:.3f} s")
    assert r.status_code == 200, r.text
    body = r.json()
    assert "added" not in body
    line = body["lines"][0]
    assert line["start_from"] is not None
    assert line["delivery_date"] == (done + timedelta(days=20)).isoformat()
    assert body["verified"] is True
    assert _state() == before
    # and the preview did not move the plan: the quote's stamp still holds
    assert body["stamp"] == q["stamp"]


def test_a_date_just_after_the_quote_gets_no_start_date(admin, quoted):
    q, done = quoted
    r = _later(admin, q["stamp"], {KEY: (done + timedelta(days=2)).isoformat()})
    assert r.status_code == 200, r.text
    line = r.json()["lines"][0]
    assert line["start_from"] is None
    assert line["delivery_date"] == (done + timedelta(days=2)).isoformat()


# --- add ---

def test_add_saves_typed_delivery_and_start_from_and_queues_one_group(admin, quoted):
    q, done = quoted
    typed = done + timedelta(days=20)
    queue_before = book_store.load_new_order_queue()
    r = _later(admin, q["stamp"], {KEY: typed.isoformat()}, add=True)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["added"] == 1
    sf = date.fromisoformat(body["lines"][0]["start_from"])
    assert body["orders"][0]["start_from"] == sf.isoformat()
    order = book_store.load_active_orders()[("NEW-1", ITEM_A)]
    assert order.delivery_date == typed
    assert order.start_from == sf
    assert book_store.load_new_order_queue() == list(queue_before) + [[["NEW-1", ITEM_A]]]
    assert book_store.load_new_order_drafts() == []


def test_after_add_the_orders_tab_matches_the_preview(admin, quoted):
    q, done = quoted
    typed = done + timedelta(days=20)
    preview = _later(admin, q["stamp"], {KEY: typed.isoformat()}).json()
    r = _later(admin, preview["stamp"], {KEY: typed.isoformat()}, add=True)
    assert r.status_code == 200, r.text
    body = admin.post("/run").json()
    mismatches = [l for l in preview["lines"]
                  if body["expected_end"][l["so_no"] + "\x1f" + l["item_code"]]
                  != l["completion"]]
    assert mismatches == [], (mismatches, body["expected_end"])
    row = {(o["SO No"], o["Item Code"]): o for o in _rows(body["orders"])}[("NEW-1", ITEM_A)]
    assert row["Starts from"] == fmt_date(date.fromisoformat(preview["lines"][0]["start_from"]))
    assert row["SO Delivery Date"] == fmt_date(typed)


def test_after_add_nothing_of_it_runs_before_its_start(m, admin, quoted):
    q, done = quoted
    r = _later(admin, q["stamp"], {KEY: (done + timedelta(days=20)).isoformat()}, add=True)
    assert r.status_code == 200, r.text
    sf = date.fromisoformat(r.json()["lines"][0]["start_from"])
    _no_early_start(m, admin, sf)
    assert admin.post("/optimize/done").status_code == 200
    _no_early_start(m, admin, sf)
    m._OPT_BUDGETS = {"quick": 15, "deep": 15}
    st = m._start_optimize(budget_evals=15, label="quick", background=False)
    assert st["state"] == "done", st
    m._optimize_apply()
    assert book_store.load_new_order_queue() == []     # now planned in the book itself
    _no_early_start(m, admin, sf)
    # the start-from date is fixed: nothing above changed it
    assert book_store.load_active_orders()[("NEW-1", ITEM_A)].start_from == sf


def test_existing_orders_keep_their_dates(admin, quoted):
    q, done = quoted
    before = admin.post("/run").json()["expected_end"]
    r = _later(admin, q["stamp"], {KEY: (done + timedelta(days=20)).isoformat()}, add=True)
    assert r.status_code == 200, r.text
    after = admin.post("/run").json()["expected_end"]
    assert {k: v for k, v in after.items() if k != KEY} == before


def test_plain_add_still_answers_without_start_from(admin, quoted):
    q, _ = quoted
    r = admin.post("/new-orders/add", json={"stamp": q["stamp"]})
    assert r.status_code == 200, r.text
    assert set(r.json()["orders"][0]) == {"so_no", "item_code", "delivery_date"}
    assert book_store.load_active_orders()[("NEW-1", ITEM_A)].start_from is None


# --- prepone ---

def test_prepone_refuses_a_later_date(m, admin, quoted, monkeypatch):
    q, done = quoted
    started = []
    monkeypatch.setattr(m, "_start_optimize", lambda *a, **k: started.append(1))
    drafts_before = book_store.load_new_order_drafts()
    r = admin.post("/new-orders/prepone",
                   json={"targets": {KEY: (done + timedelta(days=1)).isoformat()}})
    assert r.status_code == 400
    assert "Customer wants it later" in r.json()["detail"]
    assert started == []
    assert book_store.load_new_order_drafts() == drafts_before
    # an earlier date is still a prepone
    r = admin.post("/new-orders/prepone",
                   json={"targets": {KEY: (done - timedelta(days=1)).isoformat()}})
    assert r.status_code == 200, r.text
    assert started == [1]


# --- final review fixes (2026-11-29) ---

def _two_lines(admin):
    from tests.new_sample_workbook import ITEM_B
    r = admin.put("/new-orders/drafts", json={"drafts": [
        {"so_no": "NEW-1", "item_code": ITEM_A, "qty": 25},
        {"so_no": "NEW-2", "item_code": ITEM_B, "qty": 10}]})
    assert r.status_code == 200, r.text
    q = admin.post("/new-orders/quote").json()
    done = {(l["so_no"], l["item_code"]): date.fromisoformat(l["completion"])
            for l in q["lines"]}
    return q, done, ITEM_B


def test_a_line_sent_at_its_quoted_date_is_treated_as_not_wanted(m, admin, monkeypatch):
    """Its delivery becomes its own new finish (spec 6.3), never quote-as-wanted."""
    q, done, item_b = _two_lines(admin)
    from engine import quote as quote_mod
    seen = []
    real = quote_mod.quote_later

    def spy(*a, **kw):
        seen.append(dict(a[3]))
        return real(*a, **kw)
    monkeypatch.setattr(quote_mod, "quote_later", spy)
    typed = done[("NEW-1", ITEM_A)] + timedelta(days=20)
    r = _later(admin, q["stamp"], {
        KEY: typed.isoformat(),
        "NEW-2\x1f" + item_b: done[("NEW-2", item_b)].isoformat()})
    assert r.status_code == 200, r.text
    assert seen == [{("NEW-1", ITEM_A): typed}]
    line2 = [l for l in r.json()["lines"] if l["so_no"] == "NEW-2"][0]
    assert line2["start_from"] is None
    assert line2["delivery_date"] == line2["completion"]


def test_preview_then_add_computes_once(m, admin, quoted, monkeypatch):
    q, done = quoted
    from engine import quote as quote_mod
    calls = []
    real = quote_mod.quote_later

    def spy(*a, **kw):
        calls.append(1)
        return real(*a, **kw)
    monkeypatch.setattr(quote_mod, "quote_later", spy)
    dates = {KEY: (done + timedelta(days=20)).isoformat()}
    p = _later(admin, q["stamp"], dates)
    assert p.status_code == 200, p.text
    a = _later(admin, q["stamp"], dates, add=True)
    assert a.status_code == 200, a.text
    assert len(calls) == 1
    assert a.json()["lines"] == p.json()["lines"]


def test_an_add_with_different_dates_recomputes(m, admin, quoted, monkeypatch):
    q, done = quoted
    from engine import quote as quote_mod
    calls = []
    real = quote_mod.quote_later

    def spy(*a, **kw):
        calls.append(1)
        return real(*a, **kw)
    monkeypatch.setattr(quote_mod, "quote_later", spy)
    assert _later(admin, q["stamp"],
                  {KEY: (done + timedelta(days=20)).isoformat()}).status_code == 200
    a = _later(admin, q["stamp"], {KEY: (done + timedelta(days=25)).isoformat()}, add=True)
    assert a.status_code == 200, a.text
    assert len(calls) == 2
    assert a.json()["lines"][0]["delivery_date"] == (done + timedelta(days=25)).isoformat()


def test_a_plan_that_moves_during_the_add_is_409_and_writes_nothing(m, admin, quoted,
                                                                    monkeypatch):
    """The stamp is re-checked immediately before anything is saved."""
    q, done = quoted
    before = _state()
    from engine import quote as quote_mod
    real = quote_mod.quote_later
    real_fp = m._plan_fingerprint
    moved = {"yes": False}

    def spy(*a, **kw):
        out = real(*a, **kw)
        moved["yes"] = True            # someone planned while this computed
        return out
    monkeypatch.setattr(quote_mod, "quote_later", spy)
    monkeypatch.setattr(m, "_plan_fingerprint",
                        lambda c: "moved" if moved["yes"] else real_fp(c))
    r = _later(admin, q["stamp"], {KEY: (done + timedelta(days=20)).isoformat()}, add=True)
    assert r.status_code == 409, r.text
    assert _state() == before
