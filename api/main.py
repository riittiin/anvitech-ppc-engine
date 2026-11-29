"""FastAPI layer — order-book engine + per-rule trace, behind one login.

Endpoints:
  POST /run           plan the active order book (unifies old Run + Rerun MRP)
  POST /rerun         alias of /run (kept for compatibility)
  GET  /orders        the order-book dashboard (status / remaining per SO#)
  GET  /gantt         Gantt for the current plan
  POST /actuals       save a daily actual; mark-complete archives the order
  GET  /items         item metadata for the Rule 8 form
  GET  /report        loader validation report
  GET  /trace/{id}    a past run's trace
The web/ frontend is served at /.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import os
import threading
import time
import uuid
from collections import OrderedDict, defaultdict
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import List, Optional, Union
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from engine.config import Config, OVERLAP_SEQUENTIAL, OVERLAP_PERCENT
from engine.loaders import load_all, parse_resource_candidates
from engine import loaders
from engine.models import PlanRun, Actual, Masters, Order, fmt_date
from engine.pipeline import run_forward, to_table, KEY_SEP
from engine import optimizer
from engine import optimize_service
from engine.gantt import build_gantt
from engine import book_store, orderbook
from engine import operator_coverage
from engine import storage
from engine import production_analysis
from engine import planning_time
from engine import operator_master
from engine import freeze
from engine import fixed_plan
from engine import item_master
from engine import shop_masters
from engine.rules import (
    rule3_tiebreak_process_time as r3,
    rule4_setup_time as r4,
    rule5_overlap_mode as r5,
    rule6_allocate as r6,
    rule7_capture_actuals as r7,
)
from api import auth

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
MAX_LOGIN_BYTES = 8 * 1024            # tiny cap on the login form body

@asynccontextmanager
async def _lifespan(app):
    # Resolve the signing secret once at startup (avoids a first-request race /
    # latency blip). Lazy resolution still covers any path that skips startup.
    try:
        auth.get_secret()
    except Exception:
        pass
    yield


# Interactive docs disabled in the deployed app to shrink the attack surface
# (they were behind auth anyway — this is defense-in-depth).
app = FastAPI(title="Anvitech PPC Engine", lifespan=_lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)

# --------------------------------------------------------------------------- #
# Login + session gate. The whole app (UI + API + static) sits behind a signed
# session cookie, with two roles (admin / user). See engine-free api/auth.py.
# --------------------------------------------------------------------------- #
# Exact (method, path) allowlist of pages reachable WITHOUT a session. Matched
# exactly — never by prefix or extension — so no static file leaks past the gate.
_PUBLIC = {("GET", "/login"), ("POST", "/login"), ("POST", "/logout")}
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _is_https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    return request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https"


@app.middleware("http")
async def gatekeeper(request: Request, call_next):
    method, path = request.method, request.url.path

    # CSRF: reject a state-changing request only when an Origin/Referer is present
    # AND its host doesn't match ours. Absent (curl / server-to-server) → allowed;
    # those carry no ambient cookie, so they're not a CSRF vector.
    if method not in _SAFE_METHODS:
        origin = request.headers.get("origin") or request.headers.get("referer")
        if origin:
            o = urlsplit(origin).netloc
            if o and o != request.headers.get("host", ""):
                return Response("cross-origin request rejected", status_code=403)

    if (method, path) in _PUBLIC:
        return await call_next(request)

    # Cloud-optimize worker endpoints: authenticated by a shared secret header
    # (server-to-server from the GitHub Actions runner — no session cookie).
    # Constant-time compare; with no OPTIMIZE_WORKER_SECRET configured these
    # paths simply fall through to the normal session gate (→ 401).
    if ((method == "GET" and path.startswith("/optimize/job/"))
            or (method == "GET" and path == "/optimize/pending")
            or (method == "POST" and path in ("/optimize/progress",
                                              "/optimize/result",
                                              "/optimize/shard-result"))):
        if _worker_secret_ok(request):
            request.state.user = "cloud-worker"
            request.state.role = "worker"
            return await call_next(request)

    payload = auth.verify_token(request.cookies.get(auth.COOKIE_NAME))
    if payload is None:
        # Browser navigation → send to the login page; API/XHR → 401 (no
        # WWW-Authenticate header, so no browser Basic-Auth popup).
        if method == "GET" and "text/html" in request.headers.get("accept", ""):
            return RedirectResponse("/login", status_code=302)
        return Response("authentication required", status_code=401)
    request.state.user = payload["u"]
    request.state.role = payload["role"]
    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; object-src 'none'; base-uri 'none'; "
        "frame-ancestors 'none'; form-action 'self'")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    if _is_https(request):
        response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
    return response


@app.middleware("http")
async def request_store_cache(request: Request, call_next):
    """Give each request a per-request store read cache: every durable-store KEY is
    read from the backend at most once per request (a write to a key drops its
    cached reads, so read-after-write stays correct). This removes the redundant
    round-trips a single request makes — the operator table alone was read 4× per
    plan — which is the dominant latency on the MongoDB/Upstash backends. Purely a
    performance layer: the data returned is identical. The cache lives only for the
    request; outside a request the raw backend is used (see engine.storage)."""
    token = storage.begin_request_cache()
    try:
        return await call_next(request)
    finally:
        storage.end_request_cache(token)


def require_admin(request: Request):
    """Raise 403 unless the verified session role is admin. Role comes ONLY from
    the signed session — never from a request body/header/query."""
    if getattr(request.state, "role", None) != auth.ADMIN:
        raise HTTPException(status_code=403, detail="admin only")


def require_password(request: Request, password: str):
    """Re-authenticate the signed-in admin by their password (a deliberate guard on
    destructive actions). Raises 403 if it doesn't match. Constant-time via auth."""
    user = getattr(request.state, "user", "")
    if auth.authenticate(user, password) != auth.ADMIN:
        raise HTTPException(status_code=403, detail="password confirmation failed")


# --- login / logout / identity ------------------------------------------- #
def _render_login(error: str = "") -> str:
    """Login page HTML with a server-controlled (constant, safe) error message."""
    html = (WEB_DIR / "login.html").read_text(encoding="utf-8")
    block = f'<div class="err">{error}</div>' if error else ""
    return html.replace("<!--ERROR-->", block)


def _set_session(response: Response, token: str, request: Request):
    response.set_cookie(
        auth.COOKIE_NAME, token, max_age=auth.MAX_AGE_SECONDS,
        httponly=True, samesite="lax", secure=_is_https(request), path="/")


@app.get("/login")
def login_page():
    return HTMLResponse(_render_login())


@app.post("/login")
async def login_submit(request: Request):
    if int(request.headers.get("content-length") or 0) > MAX_LOGIN_BYTES:
        return HTMLResponse(_render_login("Request too large."), status_code=413)
    form = await request.form()
    username = (form.get("username") or "").strip()
    password = form.get("password") or ""
    if auth.is_rate_limited(username):
        return HTMLResponse(
            _render_login("Too many attempts. Please wait a few minutes and try again."),
            status_code=429)
    role = auth.authenticate(username, password)
    if role is None:
        auth.record_failed_login(username)
        if auth.FAILED_LOGIN_DELAY:
            await asyncio.sleep(auth.FAILED_LOGIN_DELAY)
        return HTMLResponse(_render_login("Incorrect username or password."),
                            status_code=401)
    resp = RedirectResponse("/", status_code=303)
    _set_session(resp, auth.make_token(username, role), request)
    return resp


@app.post("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(auth.COOKIE_NAME, path="/")
    return resp


# --------------------------------------------------------------------------- #
# Commit/uncommit feature gate (2026-08-04,
# docs/superpowers/specs/2026-08-04-hide-commitment-feature-design.md)
#
# Anvitech's directors asked for the Committed/Open lanes to be HIDDEN, not
# removed — they may want them back. Flip this to True and the whole feature
# returns: the Commit/Uncommit buttons, the Lane + Promised columns, and both
# endpoints. Any order committed before is still exactly as it was; nothing is
# migrated or rebuilt.
#
# The engine is deliberately untouched — `Order.commitment`, the optimizer's
# promise penalty and every promise test stay live. With no order committed that
# machinery is dormant, so hiding the feature does not move the schedule at all.
# The endpoints close WITH the buttons on purpose: buttons gone + endpoint open
# would let an order be committed through the API, where it would steer the
# optimizer (engine/optimizer.py:94) with nothing on screen to reveal or undo it.
COMMITMENT_FEATURE_ENABLED = False


# --------------------------------------------------------------------------- #
# PLAN START: SHIFT START, NOT THE NEXT HOUR (owner decision, 2026-08-11 —
# docs/superpowers/specs/2026-08-11-plan-start-at-shift-start-design.md)
#
# False (live) = the plan always begins at 08:00 of the plan date. Press Optimize
# at 09:30 and the schedule starts 08:00 that morning, because the book needs the
# whole shift. This is the pre-2026-08-03 behaviour, restored on the owner's call
# after he ran the next-hour version on the floor for a week.
#
# True = the 2026-08-03/08-07 behaviour: a stored plan clock at the next full hour
# (`_stamp_plan_clock`), advancing when an optimization finishes or on the first
# plan of a new day. The whole mechanism is kept live and tested behind this one
# flag — `_ceil_next_hour`, `_stamp_plan_clock`, `book_store.save/load_plan_start_
# floor`, `Config.plan_start_floor` and `new_engine._plan_config`'s
# max(08:00, floor) — so bringing it back is this line and nothing else.
#
# Known and accepted: with it off, a run after the shifts end plans from 08:00
# THAT morning, so the schedule's first hours have already passed. The next day's
# punches and the freeze pass correct it.
#
# The 2026-08-07 "one plan, one set of dates" guarantee is not weakened by this —
# 08:00-of-today is constant for the whole IST day, whereas the clock it replaces
# advanced every time a contest landed.
PLAN_START_NEXT_HOUR = False


def _require_commitment_feature():
    """404 while the lanes are hidden — the endpoint simply does not exist."""
    if not COMMITMENT_FEATURE_ENABLED:
        raise HTTPException(status_code=404, detail="Not Found")


@app.get("/me")
def me(request: Request):
    return {"username": getattr(request.state, "user", None),
            "role": getattr(request.state, "role", None),
            # The UI hides its commitment controls/columns from this — one source
            # of truth, so the screen and the server can never disagree.
            "commitment_enabled": COMMITMENT_FEATURE_ENABLED}


# --------------------------------------------------------------------------- #
# Masters: app tables seeded once from the workbook on file (never re-read after).
# Cached in-process, keyed by the workbook's content hash.
# --------------------------------------------------------------------------- #
# Recent plan traces, keyed by run_id, for the /trace/{id} endpoint. Bounded so it
# can't grow without limit (every save auto-re-plans) and leak memory on the worker.
_RUNS: "OrderedDict[str, dict]" = OrderedDict()
_RUNS_MAX = 40
_MASTERS_CACHE: dict = {"key": None, "masters": None}

# Plan-result cache (in-process). `_plan` is CPU-heavy (the operator-stable engine
# schedules the whole book) and re-runs on every login/refresh even when nothing
# changed — the dominant latency on Render's weak free CPU. We cache the last plan
# result keyed by a fingerprint of EVERY input that determines it (see
# _plan_fingerprint), so a login with no changes is served instantly. The fingerprint
# self-invalidates on any real change (orders, actuals, absences, masters, operators,
# config, applied ranks, or a new day), so a stale plan can never be served.
# CAREFUL — the response carries more than the plan. It also carries the Orders tab
# table, which spans the WHOLE book (active + archived) while the plan spans only the
# lines with work remaining. The fingerprint must cover what is DISPLAYED, not just
# what is SCHEDULED (`book_rows`), and `_plan` rebuilds that one table on every hit.
# Both, deliberately: 2026-08-08 shipped this bug because only the plan was covered.
_PLAN_CACHE: dict = {"key": None, "result": None}


def _store_run(run_id: str, trace: dict) -> None:
    _RUNS[run_id] = trace
    while len(_RUNS) > _RUNS_MAX:
        _RUNS.popitem(last=False)   # evict the oldest


def _store_env_key():
    """Identity of the active store config — so the masters cache resets when a
    test swaps STORE_DIR/backend, but stays warm in production."""
    return (os.environ.get("MONGODB_URI"),
            os.environ.get("UPSTASH_REDIS_REST_URL"),
            os.environ.get("STORE_DIR"))


def _seed_once(load, save, seed, key, empty, digest):
    """One app-owned master table, seeded ONCE from the workbook on file. A
    workbook without that sheet seeds an EMPTY table (saved, with its seed
    digest), so the workbook is not reopened on every read. No workbook on file:
    returns None and writes nothing, so a workbook stored later still seeds."""
    doc = load()
    if doc is None:
        raw = book_store.load_masters_bytes()
        if raw is not None:
            now = _ist_now().isoformat(timespec="seconds")
            doc = seed(raw, now)
            if doc is None:
                doc = shop_masters.empty_seed(raw, now, key, empty, digest)
            save(doc)
    return doc


def _item_master_doc():
    """The app-owned Item Process Master, seeded ONCE from the workbook on file
    the first time it is needed (same pattern as operators, 2026-07-18). After that
    the workbook's routing sheet is never read again, there is no upload any more."""
    return _seed_once(book_store.load_item_master, book_store.save_item_master,
                      item_master.seed_doc, "items", {}, item_master.digest)


def _machines_doc():
    """The app-owned Machines table (seeded once from the workbook on file, if any)."""
    return _seed_once(book_store.load_machines_doc, book_store.save_machines_doc,
                      shop_masters.seed_machines, "machines", {},
                      shop_masters.machines_digest)


def _calendar_doc():
    """The app-owned holiday list (seeded once from the workbook's holiday sheet)."""
    return _seed_once(book_store.load_shop_calendar, book_store.save_shop_calendar,
                      shop_masters.seed_calendar, "holidays", [],
                      shop_masters.calendar_digest)


def _current_masters():
    """The shop's masters, built from the app's tables: Item Process Master
    (routings), Machines and holidays, each seeded once from the workbook on file.
    With all three tables the workbook is not opened at all (2026-10-05, stage 2).
    With no workbook on file, a table not created yet counts as an empty table
    (in memory only), so a fresh install plans from what is added by hand.
    Cached per (store, the three table digests); the operator table is overlaid on
    every call and never held in the cache."""
    idoc, mdoc, cdoc = _item_master_doc(), _machines_doc(), _calendar_doc()
    if None in (idoc, mdoc, cdoc) and book_store.load_masters_bytes() is None:
        # No workbook on file (a fresh install): a table not created yet is an
        # EMPTY table, in memory only, so the first machine or item added by hand
        # plans at once. Never written: a workbook stored later still seeds once.
        idoc, mdoc, cdoc = shop_masters.fill_missing(idoc, mdoc, cdoc)
    key = (_store_env_key(), item_master.digest(idoc),
           shop_masters.machines_digest(mdoc), shop_masters.calendar_digest(cdoc))
    if _MASTERS_CACHE["masters"] is not None and _MASTERS_CACHE["key"] == key:
        base = _MASTERS_CACHE["masters"]
    else:
        rows = dict(routing_rows=item_master.routing_rows(idoc) if idoc else None,
                    machine_rows=shop_masters.machine_rows(mdoc) if mdoc else None,
                    holiday_rows=shop_masters.holiday_rows(cdoc) if cdoc else None)
        if None not in rows.values():
            _, base = load_all(None, **rows)
        else:
            raw = book_store.load_masters_bytes()
            if raw is None:
                # No workbook on file: empty masters.
                base = Masters()
            else:
                _, base = load_all(io.BytesIO(raw), **rows)
        _MASTERS_CACHE.update(key=key, masters=base, sha=None, sha_key=None)
    return _with_operator_overlay(base)


def _with_operator_overlay(base):
    """Overlay the app-owned operator table (seed-once) onto a COPY of the cached
    workbook masters — the cache is never mutated. Seeds the store the first time
    masters carry operators and no table exists yet. Automatic Friday rotation
    was removed 2026-08-05 (`rotate_table` is now a no-op, kept only as the shared
    call every wiring site still goes through) — an operator's shift is whatever
    is on file in Settings, every week, until an admin changes it. Empty store +
    no workbook operators → the base is returned unchanged (nothing to overlay)."""
    today = _ist_today()
    table = book_store.load_operator_table()
    if table is None:
        seed_from = base.operators
        if not seed_from:
            # Tables mode never parses the workbook, so its operator sheet is read
            # here, once, for the one-time seed.
            raw = book_store.load_masters_bytes()
            if raw is not None:
                seed_from = load_all(io.BytesIO(raw))[1].operators
        if not seed_from:
            return base                       # nothing to seed from yet
        table = {"week_anchor": operator_master.last_friday(today).isoformat(),
                 "operators": operator_master.seed_rows_from_masters(
                     replace(base, operators=seed_from))}
        book_store.save_operator_table(table)
    rotated, flips = operator_master.rotate_table(table, today)
    if flips > 0:
        book_store.save_operator_table(rotated)   # lazy catch-up, idempotent
    return replace(base, operators=operator_master.to_operators(
        rotated.get("operators", [])))


def _masters_sha() -> str:
    """Content hash of the stored masters workbook.
    Unchanged by stage 2: the workbook is still on file (the seed source), it
    is just no longer parsed."""
    _current_masters()   # seeds the tables on first use; a rebuild clears the sha
    sha_key = _store_env_key()
    if _MASTERS_CACHE.get("sha") is not None and _MASTERS_CACHE.get("sha_key") == sha_key:
        return _MASTERS_CACHE["sha"]
    raw = book_store.load_masters_bytes()
    sha = hashlib.sha256(raw).hexdigest() if raw else "none"
    _MASTERS_CACHE.update(sha=sha, sha_key=sha_key)
    return sha


def _inputs_signature(config: Config) -> str:
    """Fingerprint of everything an applied optimization's numbers depend on: the
    masters workbook + the schedule-shaping settings. When either changes after
    Apply, replaying the saved ranks legitimately yields different numbers — the
    UI must SAY so instead of looking non-deterministic (live 2026-07-15 finding:
    the owner re-uploaded an edited workbook after Apply and saw "the same run"
    produce different results). Schedule-neutral knobs are excluded:
    balance_operator_load never moves timing, and expedite is forced off whenever
    ranks replay, so neither can alter an optimized plan."""
    d = config.to_dict()
    d.pop("worst_ceiling_days", None)   # transient per-run ceiling, not a saved input
    d.pop("plan_start_floor", None)     # transient per-run 'next hour' start floor
    d.pop("balance_operator_load", None)
    d["expedite_window_min"] = 0
    d["consolidation_window_days"] = 1   # engine-decided now; a stale saved value is ignored
    # The scheduler's own semantics version: saved ranks were scored under a
    # specific allocation policy, so a deploy that changes it (e.g. the
    # scarce-first operator pick, 2026-07-19) must flag the applied plan stale
    # and let the scheduled contest re-run — otherwise the ranks replay under
    # new semantics behind a green banner (review-caught deploy hole).
    d["scheduler_fingerprint"] = r6.SCHEDULER_FINGERPRINT
    from engine import flow_scheduler as _flow
    d["flow_fingerprint"] = _flow.FLOW_FINGERPRINT
    from engine import new_engine as _new
    d["new_engine_fingerprint"] = _new.SCHEDULER_FINGERPRINT
    # Operators live in the store now, so the masters sha no longer covers them.
    # Fold ONLY the table's sorted row CONTENT (name/machines/shift/pin) into
    # the blob so a rotation or an operator edit correctly flags the applied
    # optimization stale (spec 2026-07-18). ids are excluded (churn only) — and
    # so is week_anchor: a net-no-op double-Friday catch-up advances the anchor
    # while leaving every shift identical, and hashing it would make the
    # signature differ from the applied meta until the next Apply, firing a full
    # (non-applying) scheduled contest on every tick. A genuine single rotation
    # still changes the persisted shift content, so it is still caught.
    table = book_store.load_operator_table()
    op_blob = None
    if table:
        op_blob = sorted([[r.get("name", ""), r.get("machines_raw", ""),
                           r.get("shift", ""), bool(r.get("pinned"))]
                          for r in table.get("operators", [])])
    parts = [_masters_sha(), d, op_blob]
    # Item routings live in the app now (2026-10-05). Fold the table in ONLY once it
    # differs from what it was seeded from: right after the seed it equals the
    # workbook (already covered by the masters sha), so an applied optimization is
    # not flagged stale by the switch itself, while any real edit flags it.
    for tag, doc, digest in (
            ("item_master", book_store.load_item_master(), item_master.digest),
            ("machines", book_store.load_machines_doc(), shop_masters.machines_digest),
            ("shop_calendar", book_store.load_shop_calendar(),
             shop_masters.calendar_digest)):
        if doc and digest(doc) != doc.get("seed_digest"):
            parts.append([tag, digest(doc)])
    blob = json.dumps(parts, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def _absence_orphans(masters, absences=None) -> list:
    """Names on file in operator absences that are no longer in the current
    masters' Operator & shift Master (e.g. removed/renamed on a re-upload).
    Sorted for stable output. ``absences`` (optional) is the already-loaded
    list — pass it when the caller has one, to avoid a redundant store read;
    ``None`` (default) loads it here."""
    names = {o.name for o in masters.operators}
    if absences is None:
        absences = book_store.load_absences()
    return sorted({a["operator"] for a in absences
                  if a["operator"] not in names})


def _report_for_book(masters, so_lines, absences=None, config=None, schedule=None,
                     batches=None, downtime=None):
    """The validation report scoped to the CURRENT order book. Loader-level rows
    about the masters (pending machines, time coercions, …) pass through, but
    NO_ROUTING is re-derived from the live book: the stored workbook's own SO
    sheet can list orders that were never merged or were later deleted (live
    2026-07-15 bug: a "5 orders without routing" banner for ghost orders while
    every real order planned fine). Also appends a non-blocking row per absence
    entry whose operator is no longer in the masters (ABSENT_OPERATOR_UNKNOWN) —
    the entry is ignored by planning, not an error. ``absences`` (optional) is
    the already-loaded list — pass it when the caller has one (e.g. `/run`),
    to avoid a redundant store read; ``None`` (default) loads it here."""
    rows = [r for r in masters.report if r["kind"] != "NO_ROUTING"]
    seen = set()
    for l in so_lines:
        if l.item_code not in masters.routings and l.item_code not in seen:
            seen.add(l.item_code)
            rows.append({"kind": "NO_ROUTING", "ref": l.item_code,
                         "message": f"SO item '{l.item_code}' has no routing in "
                                    f"Item's process Master; order skipped "
                                    f"(cannot schedule without a recipe)"})
    for name in _absence_orphans(masters, absences=absences):
        rows.append({"kind": "ABSENT_OPERATOR_UNKNOWN", "ref": name,
                     "message": f"absence entry for an operator not in the "
                                f"current masters: ignored"})
    for mid in _machine_downtime_orphans(masters, downtime=downtime):
        rows.append({"kind": "MACHINE_DOWNTIME_UNKNOWN", "ref": mid,
                     "message": f"maintenance break recorded for machine '{mid}', "
                                f"which is not in the current Machine master: ignored"})
    # Cross-check the two sources of truth: the workbook's Machine master says which
    # machines exist, the Settings operator table says who can run them (`masters` has
    # already had the Settings table overlaid by `_current_masters`). A machine nobody
    # is assigned to can never be scheduled — flag it rather than let the plan quietly
    # route around it (owner, 2026-08-07). Non-blocking, like every row here.
    # `config` is passed in by callers that already resolved one; resolving here would
    # make a REPORT able to stamp the plan clock as a side effect.
    rows.extend(operator_coverage.staffing_gaps(
        masters, config if config is not None else _load_plan_config()))
    # Hard invariant, checked rather than assumed: the plan must never put an operator
    # on a machine they are not assigned to in Settings. Surfaced, not raised — a live
    # plan must not break — but tests assert it is empty. See
    # new_engine.qualification_violations for why this exists.
    if schedule:
        try:
            from engine import new_engine as _ne
            _nm = _ne._apply_app_operators(
                _ne._new_masters(bool(getattr(config, "flexible_machines", False))),
                masters)
            rows.extend(_ne.qualification_violations(schedule, _nm))
        except Exception:  # noqa: BLE001 — a self-check must never break the report
            pass
        # Same deal for the routing: the plan must never run a step before the step
        # that feeds it. On a clean book the scheduler gets this right; with work
        # IN PROGRESS it shipped 63 inversions over 21 of 68 real orders
        # (live 2026-08-09). Checked every plan now. See
        # new_engine.routing_order_violations.
        try:
            from engine import new_engine as _ne2
            rows.extend(_ne2.routing_order_violations(schedule, masters))
        except Exception:  # noqa: BLE001 — a self-check must never break the report
            pass
        # And that a held order ("customer wants it later") has nothing made before
        # its start-from date. See new_engine.start_from_violations.
        if batches:
            try:
                from engine import new_engine as _ne4
                rows.extend(_ne4.start_from_violations(schedule, batches))
            except Exception:  # noqa: BLE001 — a self-check must never break the report
                pass
        # And that the plan actually MAKES what the book still owes. A step given
        # fewer pieces than its batch owes is invisible everywhere else — every other
        # step of the same order still shows the full quantity (live 2026-08-11: a
        # frozen op ran only the punched SO line's 88 pieces and dropped the 281 of the
        # untouched SO clubbed with it). See new_engine.batch_quantity_violations.
        if batches:
            try:
                from engine import new_engine as _ne3
                rows.extend(_ne3.batch_quantity_violations(schedule, batches, masters))
            except Exception:  # noqa: BLE001 — a self-check must never break the report
                pass
    return to_table([
        {"Kind": r["kind"], "Reference": r["ref"], "Message": r["message"]}
        for r in rows
    ])


# --------------------------------------------------------------------------- #
# Request models
# --------------------------------------------------------------------------- #
class RunRequest(BaseModel):
    config: Optional[dict] = None
    persist: bool = False   # admin Plan-click persists; auto-load sends False


class DeleteRequest(BaseModel):
    # Each order is identified by its (SO number, item code) pair — an SO number is
    # not unique. Sent as [so_no, item_code] pairs.
    orders: List[List[str]] = []
    password: str = ""    # admin re-enters their password to confirm a delete


class ClearRequest(BaseModel):
    password: str = ""


class CommitRequest(BaseModel):
    # Each order is identified by its (SO number, item code) pair, sent as
    # [so_no, item_code] pairs — mirrors DeleteRequest.
    orders: List[List[str]] = []


class CompleteRequest(BaseModel):
    so_no: str
    item_code: str


class AbsenceRequest(BaseModel):
    operator: str
    from_date: str
    to_date: str


class MachineDowntimeRequest(BaseModel):
    machine: str
    from_date: str
    to_date: str
    reason: str = Field(default="", max_length=200)


class OperatorRequest(BaseModel):
    name: str
    machines_raw: str = ""
    shift: str = ""


class OperatorPatchRequest(BaseModel):
    machines_raw: Optional[str] = None
    shift: Optional[str] = None
    pinned: Optional[bool] = None


class OptimizeRequest(BaseModel):
    budget: str = "deep"    # one option (owner decision): ~1,000 plans total.
                            # Legacy "quick" (cached clients) maps to the same.


class ActualRequest(BaseModel):
    so_no: str
    item_code: str
    entry_date: str
    shift: str = ""
    item_name: str = ""
    process: str = ""
    operator: str = ""
    # Quantities/times can never be negative — a negative would corrupt the
    # produced/rejected math and the plan. Rejected server-side (422), not just the UI.
    qty_produced: float = Field(default=0.0, ge=0)
    qty_rejected: float = Field(default=0.0, ge=0)
    actual_setup_min: float = Field(default=0.0, ge=0)
    no_power_min: float = Field(default=0.0, ge=0)
    no_operator_min: float = Field(default=0.0, ge=0)
    tool_problem_min: float = Field(default=0.0, ge=0)
    machine_breakdown_min: float = Field(default=0.0, ge=0)
    no_load_min: float = Field(default=0.0, ge=0)
    other_work_min: float = Field(default=0.0, ge=0)
    remarks: str = ""
    mark_complete: bool = False
    # Production analysis inputs (report only, the planner never reads them).
    machine: str = ""
    shift_minutes: float = Field(default=0.0, ge=0)
    std_setup_min: Optional[float] = Field(default=None, ge=0)


class DraftLine(BaseModel):
    so_no: str
    item_code: str
    qty: float


class ItemStep(BaseModel):
    name: str = ""
    cycle: Optional[Union[int, float, str]] = None   # str only so a seeded text cell
    allotted: Optional[str] = None                    # round-trips and validate_item
    suggested: Optional[str] = None                   # refuses it with a clear message


class MachineSaveRequest(BaseModel):
    id: str
    type: str = ""
    hours: Optional[Union[int, float]] = None
    version: Optional[int] = None
    rate: Optional[float] = None


class MachineIdRequest(BaseModel):
    id: str


class HolidayRequest(BaseModel):
    date: str
    name: str = ""


class HolidayDateRequest(BaseModel):
    date: str


class ItemSaveRequest(BaseModel):
    code: str
    description: str = ""
    steps: list[ItemStep] = []
    version: Optional[int] = None


class ItemCodeRequest(BaseModel):
    code: str


class DraftsRequest(BaseModel):
    drafts: list[DraftLine] = []


class AddNewOrdersRequest(BaseModel):
    stamp: str


class LaterRequest(BaseModel):
    # "Customer wants it later" (2026-11-29). ``dates``: "<so_no>\x1f<item_code>" ->
    # the ISO date the customer wants that draft line delivered (later than quoted).
    # ``add=False`` is a preview and writes nothing.
    stamp: str
    dates: dict[str, str] = {}
    add: bool = False


class PreponeRequest(BaseModel):
    # "<so_no>\x1f<item_code>" -> the ISO date the director typed for that draft line.
    targets: dict[str, str] = {}


# --------------------------------------------------------------------------- #
# Helper-tab augmentation (Rules 3/4/5/7 + Rule 6 machine view)
# --------------------------------------------------------------------------- #
def _augment_helpers(trace, plan_run, config, masters, actuals=None):
    if "rule3" in trace and trace["rule3"].get("reached", True) and plan_run.batches_prioritized:
        breakdown = r3.build_priority_breakdown(plan_run.batches_prioritized, config, masters)
        trace["rule3"]["tables"] = [
            {"title": "Priority breakdown: slack/critical-ratio per batch (lower slack = more urgent)",
             "table": to_table(breakdown)},
        ]

    if "rule6" in trace and trace["rule6"].get("reached", True):
        timeline, summary = r6.build_machine_view(
            plan_run.schedule, masters, config, plan_run.batches_prioritized)
        trace["rule6"]["tables"] = [
            {"title": "Machine timeline: per-machine queue (Idle before = working minutes the machine waited)",
             "table": to_table(timeline)},
            {"title": "Machine utilization", "table": to_table(summary)},
        ]
        # Analytics tab: utilization & bottlenecks derived from this plan.
        # Operator absences reduce each person's Available (hrs) so utilization
        # stays honest (Task 13 already keeps busy work out of absent days).
        from engine import analytics as _an
        trace["analytics"] = _an.build_analytics(
            plan_run.schedule, masters, config, plan_run.batches_prioritized,
            absences=book_store.load_absences(),
            downtime=book_store.load_machine_downtime())
        # Shift-wise timeline (download-only view): every op split into per-shift segments
        # with the real operator each shift. Not rendered as a panel (can be ~900 rows) —
        # attached under its own key for the "Download shift-wise schedule" button. Only
        # meaningful when operator/shift logic is on.
        if config.apply_operator_logic:
            trace["rule6"]["shiftwise"] = to_table(r6.build_shiftwise_timeline(
                plan_run.schedule, masters, config, plan_run.batches_prioritized))
        # Operator/shift coverage: when each machine can run, and unmatched specialties.
        if config.apply_operator_logic:
            from engine.operator_coverage import machine_windows
            windows, cov = machine_windows(masters, config)
            from engine.operator_coverage import _shift_windows, working_intervals
            _f, _s, manual = _shift_windows(config)
            # A shift's first piece (the windows are cut at the meal breaks).
            first = working_intervals(_f, config)[0]
            second = working_intervals(_s, config)[0]

            def _cov_label(mid):
                iv = windows.get(mid)
                if iv is None:
                    return "-"
                if not iv:
                    return "⚠ needs operator"
                parts = []
                if first in iv:
                    parts.append("1st shift")
                if second in iv:
                    parts.append("2nd shift")
                if manual in iv:
                    parts.append(f"manual {config.manual_start_hour:02d}:00–{config.manual_end_hour:02d}:00")
                return " + ".join(parts) or "-"

            cov_rows = [{"Machine": m.display_name,
                         "Available Hrs/Day": m.available_hrs_per_day,
                         "Runs": _cov_label(mid) + (" (provisional)" if m.provisional else "")}
                        for mid, m in sorted(masters.machines.items())]
            trace["rule6"]["tables"].append({
                "title": "Operator coverage: when each machine can run (from Available "
                         "Hrs/Day + which shifts have a qualified operator)",
                "table": to_table(cov_rows)})
            if cov.get("unmatched_specialties"):
                trace["rule6"]["tables"].append({
                    "title": "Operator specialties that match no machine: check the "
                             "machine numbers in Settings > Operators and Settings > Machines",
                    "table": to_table([{"Operator": u["operator"], "Specialty": u["specialty"]}
                                       for u in cov["unmatched_specialties"]])})

    if plan_run.schedule:
        e = plan_run.schedule[0]
        routing = masters.routings.get(e.item_code)
        proc = routing.processes[0] if routing else None
        # The cycle the PLAN used (CNC/VMC + 30%), so it matches the occupancy beside it.
        cycle = planning_time.planning_cycle_time(proc, config) if proc else None
        notes4 = [f"occupancy = cycle({cycle}) x qty({e.qty:g}) + setup({config.setup_time_min}) = {e.occupancy_min:g} min"]
    else:
        notes4 = ["no scheduled processes to illustrate"]
    trace["rule4"] = {
        "input": to_table([{"Cycle Time": "per process", "Qty": "batch qty", "Setup": config.setup_time_min}]),
        "output": to_table([
            {"Batch": e.batch_id, "Process": e.process_name, "Occupancy (min)": round(e.occupancy_min, 2)}
            for e in plan_run.schedule
        ]),
        "config": config.to_dict(), "notes": notes4, "error": None, "reached": True,
    }

    # Rule 5 applied to THIS plan: every operation handoff, what it waited under
    # sequential vs this run, and how much overlap pulled the next op earlier.
    pct = config.overlap_percent
    overlap_rows = r5.build_overlap_view(plan_run.schedule, config)
    total_pulled = sum(r["Pulled earlier (min)"] for r in overlap_rows)
    n_overlapped = sum(1 for r in overlap_rows if r["Overlap applied"].startswith("yes"))
    rule5_notes = [
        f"Active mode this run: {config.overlap_mode}"
        + (f" ({pct}% of cutting time)" if config.overlap_mode == OVERLAP_PERCENT else ""),
        f"{len(overlap_rows)} operation handoff(s) in this plan; {n_overlapped} overlapped, "
        f"pulling later operations {total_pulled:g} working-minutes earlier in total vs sequential.",
        "Overlap % applies to the cutting time only: the 90-min setup is excluded "
        "(the next machine is set up in parallel). A step with no cutting time "
        "(deburring, inspection, washing, packing) does not overlap; its successor "
        "waits for it to fully complete.",
    ]
    if not overlap_rows:
        rule5_notes.append("No scheduled operations yet. Add orders on the Add New Orders tab.")
    trace["rule5"] = {
        "input": to_table([{
            "Overlap mode": config.overlap_mode,
            "Overlap %": pct,
            "Setup excluded from overlap (min)": config.setup_time_min,
            "Operation handoffs in plan": len(overlap_rows),
        }]),
        "output": to_table(overlap_rows),
        "config": config.to_dict(),
        "notes": rule5_notes,
        "error": None, "reached": True,
    }

    if actuals is None:
        actuals = book_store.load_actuals()
    total_down = sum(a.total_downtime_min() for a in actuals)
    # The 'Saved entries' list shows only the latest punched date (kept small +
    # rollback-able); the rollup + progress still cover ALL recorded actuals.
    visible = orderbook.actuals_on_latest_date(actuals)
    latest = orderbook.latest_actual_date(actuals)
    progress = orderbook.process_progress_rows(book_store.load_active_orders(), actuals, masters)
    tables = [{"title": "Totals by item: what was produced, and downtime added up from every entry",
               "table": to_table(r7.aggregate_by_item(actuals))}]
    if progress:
        tables.insert(0, {
            "title": "How many pieces are finished at each step so far",
            "table": to_table(progress)})
    list_note = (f"Showing the {fmt_date(latest)} entries. This is the only day you can undo. "
                 f"Earlier days are locked, but their totals are still counted below."
                 if latest else "No entries yet.")
    trace["rule7"] = {
        "input": to_table([{"Note": "Your entries are saved as soon as you click Save"}]),
        "output": to_table(visible), "actuals_ids": [a.id for a in visible], "config": None,
        "notes": [
            f"{len(actuals)} entries saved so far. {total_down:g} min of downtime logged.",
            list_note,
            "The last step (Dispatch) is what finishes the order. Good pieces at earlier "
            "steps are remembered too, so the next plan does not re-schedule work that "
            "is already done. Ticking Mark complete on an entry closes the order.",
        ],
        "tables": tables,
        "error": None, "reached": True,
    }
    return trace


# --------------------------------------------------------------------------- #
# Core: plan the active order book
# --------------------------------------------------------------------------- #
def _current_reservations(absences_raw=None, downtime_raw=None) -> dict:
    """Physical unavailability merged into ONE reserved dict — operator absences
    plus machine maintenance downtime. Pass already-loaded raw rows when the
    caller has them (`_plan`'s main pass); otherwise they are loaded fresh
    (cheap: reads are deduped by the per-request store cache).

    THE one definition every planning call must build this the same way:
    `_plan`'s own two-stage plan, and the Add New Orders quote's own two-stage
    plan (`/new-orders/quote`, `/new-orders/add`) — a quote that ignored a
    machine being down or an operator being absent would return a date the
    plan itself cannot honour (2026-09-08 review finding: three machines
    down, quote said 2026-09-11, the plan's own expected completion for that
    order was 2026-09-22)."""
    if absences_raw is None:
        absences_raw = book_store.load_absences()
    if downtime_raw is None:
        downtime_raw = book_store.load_machine_downtime()
    return optimize_service.merge_reservations(
        optimize_service.absence_reservations(absences_raw),
        optimize_service.downtime_reservations(downtime_raw))


def _orders_table():
    """The Orders tab table, read live from the store.

    ONE definition, shared by GET /orders, every plan response and the rollback
    endpoint — the dashboard must never have a second way to read the book. Note it
    spans the WHOLE book (active **plus** archived), which is a WIDER set than the
    lines the planner schedules: `active_so_lines` drops anything with nothing left
    to make. That gap is what made the plan cache serve a stale order status
    (see `_plan` and `_plan_fingerprint`)."""
    return to_table(orderbook.order_rows(book_store.load_active_orders(),
                                         book_store.load_completed_orders(),
                                         book_store.load_actuals(),
                                         _current_masters()))


def _split_queue(so_lines, scheduler):
    """Split ``so_lines`` by the arrival queue (2026-09-08 spec, chained per
    ACCEPT since 2026-09-11): a queued key is planned BEHIND the rest of the
    book in its own stage-2 pass, so accepting a quote can never move an
    existing order's date — unless ``scheduler`` cannot run a two-stage plan
    (``run_forward(occupancy=...)`` is new-engine only; every other scheduler
    raises `OccupancyRequiresNewEngineError`), in which case the queued lines
    stay INSIDE the returned stage-1 list — planned in one stage, exactly like
    the rest of the book — rather than silently vanishing from the plan (the
    silent-omission class this codebase has been bitten by before), and the
    returned note says why.

    A queued key that no longer names an active line (the order was deleted, or
    produced and marked complete) simply does not match here and drops out with
    no special handling — the spec's "it clears itself" behaviour, by
    construction. A group that loses every one of its lines this way drops out
    entirely.

    Returns ``(stage1_lines, queued_groups, note)``. ``queued_groups`` is a
    list of GROUPS in the queue's OWN stored arrival order — each group the
    list of SOLine objects one ``/new-orders/add`` call accepted TOGETHER
    (`book_store.load_new_order_queue`) — because the caller now CHAINS stage
    2 one GROUP at a time, POOLING each group's own lines in one
    ``run_forward`` call so Rule 1 can club same-item lines within it exactly
    as ``engine.quote.quote`` already does for one accept (2026-09-11 review,
    finding B: chaining one LINE at a time regardless of which accept it came
    from could not reproduce a multi-line quote — the chain unit has to be the
    accept). ``queued_groups``/``note`` are both empty when nothing is queued
    or nothing queued still matches."""
    by_key = {l.key: l for l in so_lines}
    raw_groups = book_store.load_new_order_queue()
    queued_groups = []
    for group in raw_groups:
        lines = [by_key[tuple(k)] for k in group if tuple(k) in by_key]
        if lines:
            queued_groups.append(lines)
    if not queued_groups:
        return so_lines, [], ""
    n_queued = sum(len(g) for g in queued_groups)
    if scheduler != "new":
        note = (f"{n_queued} newly added order(s) could not be planned "
                f"behind the existing book because the '{scheduler}' engine does "
                "not support it; they were planned together with the rest of "
                "the book instead.")
        return so_lines, [], note
    queued_key_set = {l.key for g in queued_groups for l in g}
    stage1 = [l for l in so_lines if l.key not in queued_key_set]
    note = (f"{n_queued} new order(s) are planned behind the existing "
            f"book until the next plan update.")
    return stage1, queued_groups, note


def _reid_batches(batches, schedule, prefix):
    """Rewrite ``batch_id`` on every batch and the schedule entries carrying it,
    prefixing with ``prefix``, so this pass's ids can never collide with
    another pass's (2026-09-11 review, finding A). ``rule1_consolidate``
    names batches ``B001, B002, ...`` from a counter that RESTARTS on every
    call, so `_plan`'s stage 1 and every stage-2 chain step mint the same ids
    independently — `build_gantt`, `rule6_allocate.build_machine_view` and
    `build_shiftwise_timeline` all GROUP rows by `batch_id` and publish the
    max end as the completion date, so a collision silently glues a new
    order's bars onto an unrelated pre-existing order's row and republishes
    that order's completion as the new order's end date. Mutates in place
    (``Batch``/``ScheduleEntry`` are plain, non-frozen dataclasses)."""
    id_map = {b.batch_id: f"{prefix}{b.batch_id}" for b in batches}
    for e in schedule:
        if e.batch_id in id_map:
            e.batch_id = id_map[e.batch_id]
    for b in batches:
        b.batch_id = id_map[b.batch_id]


def _plan(config: Config, _seeding: bool = False):
    if not _seeding:
        _ensure_published_plan()
    # Serve the cached plan when EVERY input is unchanged (the common login/refresh
    # case) — the fingerprint is complete, so a hit is byte-identical to recomputing.
    _fp = _plan_fingerprint(config)
    _cached = _PLAN_CACHE.get("result")
    if _cached is not None and _PLAN_CACHE.get("key") == _fp:
        # …with ONE exception, rebuilt live: the Orders tab table. It is the only
        # part of this response derived from the whole book rather than from the
        # plan, so it can go stale in ways the fingerprint is not built to see.
        # Belt-and-braces on top of the fingerprint fix (live 2026-08-08: a director
        # marked three lines complete and the owner's 20 refreshes still showed them
        # running). Cost is three store reads, deduped by the per-request cache.
        # Same reasoning for `auto_note`: it reports whether a search is running
        # RIGHT NOW, which has nothing to do with the plan being served.
        # `queue_note` is NOT rebuilt here (2026-09-08 review) — unlike `orders`/
        # `auto_note`, its only inputs are the queue and the scheduler, and both
        # are already in `_plan_fingerprint`; a cache hit means neither changed,
        # so the cached value can never be stale. Recomputing it would cost a
        # masters read + `active_so_lines` on every plain refresh for no payoff.
        return {**_cached, "orders": _orders_table(),
                "auto_note": _auto_note_for_display()}

    masters = _current_masters()
    # Fingerprint of the plan-shaping inputs as REQUESTED (base config, before the
    # actuals-driven start advance) — compared against the applied optimization's.
    # Computed on the SAVED (unresolved) config: an auto plan_start_date is None
    # here, so a moving 'today' can never look like a settings change.
    current_inputs_sig = _inputs_signature(config)
    # The response echoes the SAVED (unresolved) config — auto mode (null) must
    # survive the round-trip, or the Settings UI would reflect today back as a
    # FIXED date and the next save would silently lose auto (live 2026-07-18 bug).
    saved_config_dict = config.to_dict()
    # Resolve auto (None) plan start -> today (IST) so the engine never sees None.
    config = _resolve_config(config)
    # What the auto/fixed start resolved to — a separate, display-only response
    # key (the date the plan clock starts from, before any actuals advance).
    resolved_plan_start = config.plan_start_date.isoformat()
    active = book_store.load_active_orders()
    completed = book_store.load_completed_orders()
    actuals = book_store.load_actuals()
    # Operator absences: physical unavailability, not a promise reservation —
    # reserved in the single plan pass. Lanes never reserve time. Loaded once
    # and reused below for the validation report (ABSENT_OPERATOR_UNKNOWN).
    absences_raw = book_store.load_absences()
    # Machine maintenance breaks reserve the MACHINE, operator absences reserve the
    # PERSON — one merged dict, the same one every engine already reads. Loaded once
    # and reused below for the reports.
    downtime_raw = book_store.load_machine_downtime()
    ab = _current_reservations(absences_raw, downtime_raw)

    so_lines = orderbook.active_so_lines(active, actuals, masters)   # remaining = ordered − finished good
    # The WHOLE active book, before the arrival-queue split below — stage 1
    # plus every queued group. This is what the merged schedule (stage 1 +
    # stage 2) actually contains, so anything that must enumerate every line
    # IN THE PLAN — the delay justification report, not `so_lines` below,
    # which the schedule's own two stages are built from — reads this one
    # instead (2026-09-11 review, I4: `build_delay_report` iterates `so_lines`
    # to decide which orders to explain, so a queued new order — present in
    # the schedule since `_plan`'s stage 2 above merges it in — got zero rows
    # in the report, silently, exactly the class CLAUDE.md keeps naming).
    all_active_so_lines = so_lines

    # First come, first served (2026-09-08 spec): lines added through Add New
    # Orders are planned BEHIND the book that was already there, so accepting a
    # quote can never move an existing order's date. See `_split_queue`.
    so_lines, queued_groups, queue_note = _split_queue(so_lines, config.scheduler)

    # Advance the plan clock past days already worked: once a day's production is
    # punched, the re-plan starts from the NEXT working day's first shift, not the
    # original date (a config COPY so the persisted config keeps its base date).
    eff_start = orderbook.effective_plan_start_date(actuals, config.plan_start_date,
                                                    masters.calendar)
    if eff_start != config.plan_start_date:
        config = replace(config, plan_start_date=eff_start)

    # Operators from the app-owned table, re-overlaid onto this (already fresh)
    # masters copy so the schedule, Gantt, and analytics all agree. `eff_start`
    # is passed through `operators_as_of` for its (now inert, since rotation was
    # removed 2026-08-05) `as_of` parameter — the shifts returned are simply
    # whatever is on file in Settings, the same for any date. Pure view —
    # nothing persisted.
    op_table = book_store.load_operator_table()
    if op_table:
        masters = replace(masters, operators=operator_master.operators_as_of(
            op_table, eff_start))

    # An applied Optimize run (the saved rank map) is replayed as ONE pass over
    # every active line. Lanes (open/committed) are pure status labels —
    # they have no scheduling effect (owner pivot, 2026-07-16). No saved
    # optimization -> plans are byte-identical to the pre-optimize plan.
    prio = book_store.load_plan_priority()
    ranks = prio["ranks"] if prio else None
    frozen = book_store.load_frozen_ops()
    # Fixed plan (2026-10-06): every job the published plan covers keeps its machine
    # and its place in the published order (a late job lets ready ones go first,
    # spec section 8); only times move. Empty while seeding / before go-live, and on
    # the retired engines (they cannot hold a published plan).
    published = [] if _seeding else (_published_rows(config) or [])

    # The optimized ranks ARE the prioritization. The Expedite window dynamically
    # re-sorts ops by slack at schedule time, which would OVERRIDE the ranks and cancel
    # the whole optimization out (the sequence stops mattering). So the ranked orders
    # are planned in the pure non-delay model (expedite off) — the optimizer found the
    # best order globally, which supersedes expedite's local tie-break. No ranks ->
    # config unchanged (expedite behaves exactly as the Settings tick sets it).
    ranked_config = replace(config, expedite_window_min=0) if ranks else config

    # ONE pass over all active lines. Operator absences (physical unavailability)
    # reserve time; lanes never do. The feedback loop is quantity-only: recorded
    # times (downtime, actual setup) are stored for the record, never scheduled.
    plan_run = PlanRun(so_lines=so_lines)
    trace = run_forward(plan_run, ranked_config, masters, reserved=ab or None,
                        priority_rank=ranks, frozen=frozen or None,
                        published=published or None)
    # Fixed-plan problem lines from every pass (stage 1 here, each stage-2 group below).
    fixed_alerts = fixed_plan.alerts_from_notes((trace.get("rule6") or {}).get("notes"))

    # Stage 2: the arrival queue, CHAINED one ARRIVAL GROUP at a time, in
    # arrival order — each group is planned POOLED (all its own lines in one
    # run_forward call) against the accumulated occupancy of stage 1 PLUS
    # every group chained before it. That is exactly how /new-orders/quote
    # plans one accept: its own lines together (so Rule 1 can club same-item
    # lines within the accept, paying setup once, not once per line), around
    # whatever is already fixed ahead of it — so the plan and the quote are
    # now the same computation by construction, in BOTH directions (2026-09-11
    # review, finding B, corrected): chaining one LINE at a time regardless of
    # which accept it came from could not reproduce a multi-line quote at all
    # (measured: 9 of 10 lines in one 10-line accept disagreed with the Orders
    # tab, worst +33 days) — the chain unit has to be the ACCEPT, since that is
    # the unit `quote()` itself pools. The even older design (planned the
    # whole queue together in one pool with a `priority_rank` tie-break) could
    # also displace an already-accepted order once a later accept arrived,
    # since a tie-break steers Rule 3's ordering but does not pin a placement.
    # `frozen=None` is deliberate: a brand-new order cannot be half-finished,
    # and the frozen set only ever describes in-progress work.
    if queued_groups:
        from engine import new_engine as _ne_stage2
        n_queued = sum(len(g) for g in queued_groups)
        for i, group in enumerate(queued_groups, start=1):
            # Must match `ranked_config` below (and the `config` stored in
            # _PLAN_CACHE["artifacts"]) -- this occupancy feeds the SAME
            # group's run_forward call a few lines down, so a mismatched
            # config expression here is the quote-vs-plan divergence bug,
            # just at a different call site. Passing plain `config` is inert
            # today only because occupancy_from_entries's _plan_config does
            # not read expedite_window_min (the one field the two configs
            # differ in) -- keep both sides identical so a future knob
            # can't silently reintroduce the divergence.
            occupancy = _ne_stage2.occupancy_from_entries(plan_run.schedule, ranked_config)
            # `group`'s own LIST ORDER is `res.order` — the winning arrangement
            # `engine.quote.quote` searched over (for 2+ lines it tries several
            # rotations, scores each, and keeps the best) and passed to its OWN
            # run_forward as a `priority_rank`, never merely queue bookkeeping
            # order (list order alone has no scheduling effect — see
            # `engine.quote`'s own module docstring). Without re-deriving that
            # same rank here, this group's lines fall to whatever ordering
            # Rule 3 picks unranked, which is not necessarily quote()'s
            # winning one — measured live on the real books: a 10-line accept
            # at a production-like config (operator logic on, overlap 88)
            # disagreed with the Orders tab on most of its lines, worst
            # +42 days, even with the chain unit already fixed to be the
            # accept. `apply_priority_rank` fully overrides Rule 2/3's own
            # date-based ordering for every batch that IS ranked (every batch
            # in this group is), so it makes the ACTUAL delivery dates on the
            # lines below irrelevant to their relative order — deriving the
            # rank fresh from `group`, scoped to just this group, reproduces
            # quote()'s own winning arrangement exactly (never the whole
            # queue at once, which was the earlier, wrong design).
            group_rank = {f"{l.so_no}{KEY_SEP}{l.item_code}": rank
                         for rank, l in enumerate(group, start=1)}
            stage_i = PlanRun(so_lines=group)
            # `published`: a queued new order keeps the machine and place in order its quote
            # gave it (fixed plan, D9); it still never moves an existing order,
            # because existing orders are not in this calculation at all.
            trace_i = run_forward(stage_i, ranked_config, masters, reserved=ab or None,
                                  frozen=None, occupancy=occupancy,
                                  priority_rank=group_rank,
                                  published=published or None)
            for a in fixed_plan.alerts_from_notes(
                    (trace_i.get("rule6") or {}).get("notes")):
                if a not in fixed_alerts:
                    fixed_alerts.append(a)
            # `rule1_consolidate` restarts its batch-id counter on every call, so
            # every chain step (like stage 1) mints ids starting at B001 — left
            # alone, this collides with stage 1's and every other step's ids,
            # and `build_gantt` / `build_machine_view` / `build_shiftwise_
            # timeline` all GROUP rows by `batch_id`, so a collision glues a new
            # order's bars onto an unrelated pre-existing order's row and
            # republishes THAT order's completion as the new order's end date
            # (2026-09-11 review, finding A). Re-id before merging.
            _reid_batches(stage_i.batches_prioritized, stage_i.schedule, f"Q{i}-")
            # Same restart for the placement order a repair replays: this step's
            # jobs were placed AFTER everything before it.
            base = 1 + max((e.placed for e in plan_run.schedule), default=-1)
            for e in stage_i.schedule:
                e.placed += base
            plan_run.schedule = list(plan_run.schedule) + list(stage_i.schedule)
            plan_run.batches_prioritized = (list(plan_run.batches_prioritized)
                                            + list(stage_i.batches_prioritized))
        # `trace["rule6"]` may be an unreached placeholder (``reached: False``,
        # ``error: None``) when an EARLIER rule raised a RuleError — checking
        # only `error` would pass on that placeholder and write a bogus merged
        # table + a "planned behind" note into a tab marked not reached, so
        # both are checked before touching it.
        r6_trace = trace.get("rule6")
        if r6_trace and r6_trace.get("reached", True) and not r6_trace.get("error"):
            r6_trace["output"] = to_table(plan_run.schedule)
            r6_trace["notes"].append(
                f"{n_queued} newly added order(s) are planned behind the "
                f"existing book (first come, first served) until the next plan "
                f"update.")

    _augment_helpers(trace, plan_run, config, masters, actuals=actuals)

    # Rule 8 tab: the active order book by remaining qty. List EVERY active order
    # so the count matches the Orders tab; flag the ones with nothing left to make
    # (fully produced but not yet marked complete) — they aren't scheduled, which
    # is why they don't appear in the schedule/Gantt.
    finished = orderbook.finished_good_by_order(actuals, masters)
    started = orderbook.orders_with_actuals(actuals)
    # Status keyed by each order's (SO#, item) pair — an SO# alone isn't unique.
    status_by_order = {o.key: orderbook.derive_status(o, started) for o in active.values()}

    # Keys that ACTUALLY landed on the schedule (so the "In this plan" column tells the
    # truth): an order with work remaining that is absent from the schedule was held out
    # — no routing, or an in-house step with no machine that has a qualified operator —
    # so it must NOT be labelled "scheduled".
    scheduled_keys = {(r, e.item_code) for e in plan_run.schedule
                      for r in (e.so_refs or [])}

    def _r8_row(o):
        remaining = max(o.ordered_qty - finished.get(o.key, 0.0), 0.0)
        if remaining <= 0:
            in_plan = "no, fully produced, mark complete"
        elif o.key in scheduled_keys:
            in_plan = "scheduled"
        else:
            in_plan = ("not scheduled — a step has no routing or no machine with a "
                       "qualified operator; it will schedule once the master is completed")
        return {"SO No": o.so_no, "Item Code": o.item_code, "Remaining Qty": remaining,
                "SO Delivery Date": fmt_date(o.delivery_date),
                "Status": status_by_order[o.key],
                "In this plan": in_plan}

    # Sort by the real date (not the DD-MM-YYYY display string).
    r8_rows = [_r8_row(o) for o in sorted(active.values(),
                                          key=lambda o: (o.delivery_date, o.so_no, o.item_code))]
    scheduled = sum(1 for r in r8_rows if r["In this plan"] == "scheduled")
    trace["rule8"] = {
        "input": to_table([{"Active orders": len(active),
                            "Scheduled (work remaining)": scheduled,
                            "Actuals applied": len(actuals)}]),
        "output": to_table(r8_rows),
        "config": config.to_dict(),
        "notes": [
            "Unified Plan: every active order is listed at its remaining qty "
            "(ordered − finished good at the DISPATCH/last-step gate). Production "
            "still mid-routing (WIP) does not reduce it. Completed orders are excluded.",
            "An order fully produced but not yet marked complete shows Remaining 0 "
            "and 'In this plan = no': it isn't scheduled until you tick 'mark "
            "complete' on a Rule 7 entry to archive it.",
            "An order with work remaining but 'In this plan = not scheduled' was held "
            "out because a process step has no routing or no machine with a qualified "
            "operator. Complete the master (add the routing / assign an operator) and it "
            "schedules automatically on the next plan — it is never lost or completed.",
        ],
        "error": None, "reached": True,
    }

    run_id = uuid.uuid4().hex[:8]
    _store_run(run_id, trace)
    gantt = build_gantt(plan_run.schedule, plan_run.batches_prioritized, masters,
                        status_by_order=status_by_order)
    orders = _orders_table()

    # Expected completion per order (SO#, item), keyed "SO\x1fitem" — from the ONE
    # shared definition (optimizer.expected_completion) the Gantt, the delay report
    # and plan_metrics also use, so no two surfaces can publish different dates.
    exp_end = {f"{so}{KEY_SEP}{item}": d.isoformat()
               for (so, item), d in optimizer.expected_completion(plan_run.schedule).items()}

    # Staleness info for the Optimize banner: how many of the currently planned
    # orders the applied optimization covers (uncovered = uploaded after it ran).
    optimize_meta = {"active": False}
    if prio:
        keys = {f"{l.so_no}{KEY_SEP}{l.item_code}" for l in so_lines}
        covered = sum(1 for k in keys if k in prio["ranks"])
        saved_sig = (prio.get("meta") or {}).get("inputs_sig")
        # Delivery-date staleness. Compare only keys present in BOTH the applied
        # snapshot and the current book: an order that has since completed or been
        # newly uploaded is normal traffic, not a reason to cry stale.
        saved_dates = (prio.get("meta") or {}).get("dates") or {}
        current_dates = {f"{l.so_no}{KEY_SEP}{l.item_code}":
                         l.delivery_date.isoformat() if l.delivery_date else None
                         for l in so_lines}
        dates_moved = sum(1 for k, v in saved_dates.items()
                          if k in current_dates and current_dates[k] != v)
        optimize_meta = {"active": True,
                         "saved_at": (prio.get("meta") or {}).get("saved_at"),
                         "covered": covered, "uncovered": len(keys) - covered,
                         # True when the masters/settings differ from what the
                         # optimization was computed on — its numbers will differ.
                         "inputs_changed": bool(saved_sig and saved_sig != current_inputs_sig),
                         "dates_changed": dates_moved > 0,
                         "dates_changed_count": dates_moved}
        # Reconcile what the applied optimization TARGETED against what THIS plan
        # actually achieves. They match under normal operation (ranks replay to the
        # same plan), but a change the inputs signature can't see — a code deploy
        # between the contest and now, a cloud/local parity gap, an untracked input —
        # can leave the live plan worse than the number the Optimize panel showed.
        # Surface both (+ a `diverged` flag) so that gap is never silent again.
        _target = (prio.get("meta") or {}).get("best") or {}
        _ach = optimizer.plan_metrics(
            plan_run.schedule, so_lines, config.plan_start_date,
            promise_slack_days=getattr(config, "committed_promise_slack_days", 3))

        def _num(d, k):
            v = d.get(k)
            return round(float(v), 1) if isinstance(v, (int, float)) else None
        _t_ms, _a_ms = _num(_target, "makespan_days"), _num(_ach, "makespan_days")
        _t_late, _a_late = _num(_target, "total_late_days"), _num(_ach, "total_late_days")
        # Flag only when the live plan is meaningfully WORSE than the target (a
        # better-than-target plan is no problem). Tolerances swallow a 1-day
        # effective-start drift; the real gaps (this one was 4 days) trip it.
        diverged = bool(_target) and (
            (_t_ms is not None and _a_ms is not None and _a_ms - _t_ms >= 2.0)
            or (_t_late is not None and _a_late is not None and _a_late - _t_late >= 5.0))
        optimize_meta.update(
            target={"makespan_days": _t_ms, "total_late_days": _t_late},
            achieved={"makespan_days": _a_ms, "total_late_days": _a_late},
            diverged=diverged)

    # Machine breaks entered AFTER the plan was published that hold up planned work:
    # the jobs on that machine wait for it (D5), so the admin is told to Optimize.
    if published:
        # Read from THIS plan (the repair), not only the published one, which ages
        # between Optimize clicks (A0 review I1).
        from engine import freeze as _freeze
        from engine import new_engine as _ne
        fixed_alerts += [fixed_plan.downtime_alert_text(w) for w in fixed_plan.downtime_waits(
            published, _freeze.schedule_projection(plan_run.schedule), downtime_raw,
            set(book_store.load_published_meta().get("downtime_ids") or []),
            config.plan_start_date,
            first_window=lambda mid, after: _ne.first_window_after(
                mid, after, ranked_config, ab or None))]

    result = {"run_id": run_id, "trace": trace,
              "fixed_plan_alerts": fixed_alerts,
              "report": _report_for_book(masters, so_lines, absences=absences_raw,
                                         config=config, schedule=plan_run.schedule,
                                         batches=plan_run.batches_prioritized,
                                         downtime=downtime_raw),
              "gantt": gantt, "orders": orders,
              # SAVED (unresolved) config — null plan_start_date = auto survives
              # the round-trip; the resolved start is a separate display key.
              "config": saved_config_dict,
              "resolved_plan_start": resolved_plan_start,
              "expected_end": exp_end, "optimize_meta": optimize_meta,
              "auto_note": _auto_note_for_display(), "queue_note": queue_note}
    # The raw artifacts of THIS run, cached alongside the response under the same
    # fingerprint. Downloads that need the schedule itself (the delay justification
    # report) read these instead of planning again — a second plan is a second set of
    # dates (live 2026-08-07: Gantt 07-Sep vs delay report 04-Sep for one order).
    #
    # `ranked_config`, not `config`: `ranked_config` is what actually produced
    # `plan_run.schedule` above (it differs from `config` only in forcing
    # `expedite_window_min` to 0 when applied optimizer ranks exist), so any
    # reader of these artifacts sees the config that MATCHES the schedule it is
    # also reading. Before this, `/new-orders/quote` and `/new-orders/add`
    # read `config` here for their own stage-2 pass while `_plan`'s own stage
    # 2 used `ranked_config` — two different config expressions computing
    # what should be the same date (2026-09-11 review, second finding).
    #
    # `all_active_so_lines` (stage 1 + every queued group), not the `so_lines`
    # local (stage 1 only): `plan_run.schedule` above already carries BOTH
    # stages merged, so an artifacts consumer that enumerates lines to decide
    # what to report on — `_plan_run_for_report` / the delay justification
    # report is the one real reader today — must see every line the schedule
    # actually contains, not just the ones stage 1 planned (2026-09-11 review,
    # I4). `/new-orders/quote` and `/new-orders/add` never read this key —
    # they read `plan_run`/`masters`/`config` only — so widening it here moves
    # nothing else.
    _snapshot_pnl(plan_run, masters, ranked_config, actuals)
    _PLAN_CACHE.update(key=_fp, result=result,
                       artifacts={"plan_run": plan_run, "so_lines": all_active_so_lines,
                                  "masters": masters, "config": ranked_config})
    return result


def _snapshot_pnl(plan_run, masters, config, actuals):
    """Profit and Loss: record each unstarted order's planned machine minutes (frozen
    at its first punch). Never affects the plan; any failure is logged and swallowed."""
    try:
        from engine import profit_loss as _pl
        kinds = _pl.machine_kinds(book_store.load_machines_doc() or {})
        fresh = _pl.planned_snapshot(plan_run.schedule, plan_run.batches_prioritized,
                                     masters, config, kinds)
        stored = book_store.load_pnl_planned()
        merged = _pl.merge_snapshot(stored, fresh, {a.key for a in actuals},
                                    _ist_now().isoformat(timespec="seconds"))
        if merged != stored:
            book_store.save_pnl_planned(merged)
    except Exception:
        import logging
        logging.getLogger(__name__).warning("profit-loss snapshot failed", exc_info=True)


def _commit_orders(pairs):
    """Snapshot each order's current expected completion (from a fresh plan) as
    its promised date, and lock it into the committed lane. Unknown (so, item)
    pairs are silently skipped — set_commitment() returns False for them."""
    from datetime import date as _date
    result = _plan(_load_plan_config())
    exp = result.get("expected_end", {})
    now = _ist_now().isoformat(timespec="seconds")
    for so, item in pairs:
        iso = exp.get(f"{so}\x1f{item}")
        promised = _date.fromisoformat(iso) if iso else None
        book_store.set_commitment(so, item, "committed", promised, now)


def _load_plan_config() -> Config:
    """The admin's last-saved plan config, or defaults. Never raises: a missing,
    unparseable, or invalid stored value falls back to ``Config()`` so a read
    endpoint can't be 500'd by a bad stored config.

    Engine selection: the code default is ``classic`` (the kept engine the test suite
    validates). Production runs the new operator-stable engine by setting the env var
    ``DEFAULT_SCHEDULER=new`` — applied only when the admin hasn't explicitly saved a
    scheduler choice, so an explicit Settings choice always wins and tests (no env) stay
    on classic."""
    raw = book_store.load_plan_config()
    saved = {}
    if raw:
        try:
            saved = json.loads(raw)
        except Exception:
            saved = {}
    try:
        cfg = Config.from_dict(saved)
        cfg.validate()
    except Exception:
        cfg = Config()
    # DEFAULT_SCHEDULER is the DEPLOY-level engine selector and is AUTHORITATIVE: it
    # overrides any scheduler stored in the saved config, so switching the deployed engine
    # never requires clearing an old MongoDB config (which pins the retired flow/classic).
    # Normalised for stray whitespace/case. Unset (e.g. in tests) -> the saved/Config value.
    env_sched = (os.environ.get("DEFAULT_SCHEDULER") or "").strip().lower()
    if env_sched in ("new", "classic", "flow"):
        cfg.scheduler = env_sched
    return cfg


# --------------------------------------------------------------------------- #
# Optimize: search the current book for a better batch sequence (admin action).
# One job at a time, in a background thread (Render free tier = 1 worker); the
# job snapshots its inputs at start so later book edits can't race it. Only the
# APPLIED result is durable (book_store.save_plan_priority) — a process restart
# mid-run just returns the job to idle, the applied ranks are unaffected.
# --------------------------------------------------------------------------- #
# Evaluation counts — deterministic. One option (owner cap, 2026-07-15): 1,000
# plans TOTAL per click (~2.3 s/plan on the free 0.1-CPU Render tier ≈ 40 min),
# split equally across the overlap contenders by sweep_optimize. Legacy "quick"
# (a cached client's request) runs the same single budget. The user can Stop any
# run and keep the best plan found so far.
_OPT_BUDGETS = {"deep": 1000, "quick": 1000}
_OPT_SEED = 42

# How long a Stop waits for live cloud workers to hear about it and post their
# best-so-far before we finalize without them. Workers heartbeat every
# PROGRESS_EVERY_S = 5.0s (scripts/cloud_optimize_worker.py) and learn about a
# cancel from that response, so ending the job on the first 2-second poll — as an
# earlier cut of this fix did — kills it before any worker can answer: their next
# heartbeat 404s, they never stop, and their results are dropped. Measured: that
# turned a Stop that yielded a real plan into one that yielded nothing.
# 90s is ~18 heartbeat cycles, and still bounded far below the 40-minute deadline.
_CANCEL_GRACE_S = 90.0

_OPTIMIZE = {"state": "idle", "label": None, "budget_evals": 0, "evals": 0,
             "baseline": None, "best": None, "error": None, "elapsed_s": 0.0,
             "started_mono": None, "result": None, "cancel": False,
             "mode": "local", "job_id": None, "cloud_payload": None,
             "cloud_failed": False, "base_config": None, "auto": False,
             "claimed": False, "shards": {}, "shard_total": None,
             "shards_finalizing": False, "shard_evals": {},
             # "plan" = the ordinary Settings-sweep contest; "quote" = a preponed
             # Add New Orders search (2026-09-08) — never offered to the ordinary
             # Apply button or to auto-apply. See `_start_optimize`'s extra_orders.
             "kind": "plan",
             # The draft-order Order objects a quote-kind search was scored with
             # (None for an ordinary plan run) — internal only, never returned by
             # `_optimize_status()`. `_finalize_optimize` reads this so its OWN
             # recompute of `best` sees the same book the contest saw (2026-09-08
             # review round 2: without it, a new order's achieved date came back
             # blank because the recompute silently dropped it).
             "extra_orders": None}
_OPTIMIZE_LOCK = threading.Lock()

# Identity of THIS server process. A contest lives only in `_OPTIMIZE` above, so a
# restart or a Render free-tier spin-down kills it with nothing written down. Notes
# about a running search carry this token; when it no longer matches, the search is
# known to have died and the Orders tab says so (see `_auto_note_for_display`).
_PROCESS_TOKEN = uuid.uuid4().hex


# --------------------------------------------------------------------------- #
# Cloud compute (GitHub Actions) — the full 2,400-plan contest runs on a free
# GitHub runner (2 vCPU ≈ 40× the Render instance) in ~8-10 min. Enabled by two
# env vars on Render; with either missing, Optimize computes locally exactly as
# before. The worker authenticates with OPTIMIZE_WORKER_SECRET; if the cloud
# never answers, a watchdog falls back to local compute so the button always
# works. Spec: docs/superpowers/specs/2026-07-15-optimize-settings-sweep-design.md.
# --------------------------------------------------------------------------- #
def _cloud_config():
    token = os.environ.get("GITHUB_DISPATCH_TOKEN", "").strip()
    secret = os.environ.get("OPTIMIZE_WORKER_SECRET", "").strip()
    if not token or not secret:
        return None
    return {"token": token, "secret": secret,
            "repo": os.environ.get("GITHUB_REPO", "riittiin/anvitech-ppc-engine"),
            "workflow": os.environ.get("OPTIMIZE_WORKFLOW", "optimize.yml"),
            # 40, not 20: flow-scheduler evals are ~5x slower than classic, so the
            # GitHub Actions runner needs ~25 min for a full flow contest. At 20 the
            # cloud (fast, 2 vCPU) got cut off ~79% done and fell back to Render's
            # 0.1-CPU local compute (live 2026-07-19). 40 lets GitHub always finish
            # first, so the slow local path is never hit. GitHub cost stays $0 (free
            # minutes, spending cap 0); a run is ~25 min, far under the 2000/month.
            "timeout_min": float(os.environ.get("OPTIMIZE_CLOUD_TIMEOUT_MIN", "40"))}


def _dispatch_workflow(cloud, job_id) -> bool:
    """Trigger the optimize workflow on GitHub (workflow_dispatch). Stdlib only.
    Token "manual" skips the GitHub call — the operator starts the worker
    themselves (local E2E testing, or any non-GitHub compute box)."""
    if cloud["token"] == "manual":
        return True
    import urllib.request
    url = (f"https://api.github.com/repos/{cloud['repo']}"
           f"/actions/workflows/{cloud['workflow']}/dispatches")
    body = json.dumps({"ref": "main", "inputs": {"job_id": job_id}}).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": f"Bearer {cloud['token']}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": "anvitech-ppc",
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status == 204
    except Exception:
        return False


def _worker_secret_ok(request: Request) -> bool:
    secret = os.environ.get("OPTIMIZE_WORKER_SECRET", "")
    given = request.headers.get("x-worker-secret", "")
    try:
        return bool(secret) and hmac.compare_digest(secret.encode("utf-8"), given.encode("utf-8"))
    except (AttributeError, TypeError):
        return False


# --------------------------------------------------------------------------- #
# Feedback trigger (spec 2026-07-22, replaces the Mon/Fri GitHub-cron design
# of 2026-07-18-scheduled-optimize): the job order re-optimizes when POST
# /optimize/done fires — the "Done entering — update plan" button, reachable
# by either role. Admin mutations (commit/uncommit, deletes, Settings saves,
# Machines / holidays / Item Process Master edits) still never start a contest
# on their own; absences are covered in tests/test_absences_api.py.
# AUTO_OPTIMIZE=0 is internal test isolation only — never user-facing.
# --------------------------------------------------------------------------- #
def _auto_enabled() -> bool:
    return os.environ.get("AUTO_OPTIMIZE", "1") != "0"


def _ist_now():
    """Server runs UTC; the auto notes reference a named local (IST) clock."""
    from datetime import datetime as _dt, timedelta as _td
    return _dt.utcnow() + _td(hours=5, minutes=30)


def _ist_today():
    """Today's date on the named local (IST) clock — the LIVE plan start.
    Every date the app reasons from (plan clock, rotation, first-seen) follows
    this, not a frozen test-era date (go-live 2026-07-19)."""
    return _ist_now().date()


def _ceil_next_hour(dt):
    """Round ``dt`` UP to the next full hour (minutes/seconds zeroed). 23:30 -> next day
    00:00. Used to floor an auto plan start so a run never schedules in the past."""
    from datetime import timedelta as _td
    return dt.replace(minute=0, second=0, microsecond=0) + _td(hours=1)


def _stamp_plan_clock() -> str:
    """Start a new plan clock at the next full hour (IST) and persist it; returns the
    ISO floor. Called when an optimization finishes (`_finalize_optimize`) and on the
    first plan of a day that has not had one. Between stamps every planning entry reads
    the stored value, so all features plan from the same instant — see `_resolve_config`.

    Never raises: if the store write fails the floor is still returned and used for this
    run, which is no worse than the pre-2026-08-07 per-call behaviour."""
    now = _ist_now()
    floor = _ceil_next_hour(now).isoformat(timespec="minutes")
    try:
        book_store.save_plan_start_floor(now.date().isoformat(), floor)
    except Exception:  # noqa: BLE001 — a pin failure must not break planning
        pass
    return floor


def _resolve_config(config: Config) -> Config:
    """Resolve an 'auto' plan start (plan_start_date is None) to today (IST) so
    the pure engine NEVER sees None. Called at every planning entry; a config
    that already carries an explicit date is returned unchanged. The SAVED config
    keeps None — this resolution is per-run only, never persisted."""
    # Consolidation is engine-decided (research 2026-07-24: a 1-day window beats the old
    # 10-day default by ~6% on the Judge — batching orders up to 10 days apart delays the
    # earlier-due one). The owner no longer sets it; force it every run so a stale saved
    # value can't reintroduce the regression.
    if config.consolidation_window_days != 1:
        config = replace(config, consolidation_window_days=1)
    if config.plan_start_date is None:
        # Auto: resolve to today. The plan then starts at 08:00 of that date — the shift
        # start — whatever time of day this runs (owner decision 2026-08-11; see
        # PLAN_START_NEXT_HOUR at the top of this file). No floor means the engine's
        # max(08:00-of-date, floor) degenerates to 08:00, and the start cannot drift
        # within the day at all.
        if not PLAN_START_NEXT_HOUR:
            return replace(config, plan_start_date=_ist_today(), plan_start_floor=None)
        # --- PLAN_START_NEXT_HOUR only, below ---
        # Floor the plan at the next full hour (IST), so a run late in the day never
        # schedules from 08:00 that (past) morning. The engine starts at
        # max(08:00-of-date, floor). See engine/new_engine._plan_config.
        #
        # The floor is a STORED PLAN CLOCK, not a per-call `now()` (2026-08-07). It shifts
        # the engine's plan start, and the scheduler is a greedy dispatcher, so it does not
        # merely offset the plan — it re-decides it: on the real book a 6-hour difference
        # re-sequenced 54 of 68 orders and moved completion dates by up to 24 days.
        # Recomputing it per call meant the Gantt and a report pulled an hour later were
        # DIFFERENT PLANS from identical inputs (the live 07-Sep vs 04-Sep bug).
        #
        # It advances at exactly two events, both discrete and visible:
        #   * an optimization FINISHES  -> `_stamp_plan_clock`, next full hour (owner's
        #     rule: a contest landing 09:01 Mon makes the plan start 10:00 Mon)
        #   * the first plan of a NEW day, when no contest has run yet that day
        # Between those it holds, so every feature reports the same dates.
        today = _ist_today()
        pinned = book_store.load_plan_start_floor()
        if pinned and pinned.get("date") == today.isoformat() and pinned.get("floor"):
            floor = pinned["floor"]
        else:
            floor = _stamp_plan_clock()
        return replace(config, plan_start_date=today, plan_start_floor=floor)
    # Fixed date (testing/reproducibility): start at 08:00 of that date; clear any stale floor.
    if config.plan_start_floor is not None:
        config = replace(config, plan_start_floor=None)
    return config


def _current_book_sig() -> str:
    masters = _current_masters()
    actuals = book_store.load_actuals()
    lines = orderbook.active_so_lines(book_store.load_active_orders(),
                                      actuals, masters)
    absences = book_store.load_absences()
    downtimes = book_store.load_machine_downtime()
    return optimize_service.book_signature(lines, absences=absences,
                                           downtimes=downtimes)


def _delivery_dates() -> dict:
    """Every active order's delivery date, keyed like the optimizer's ranks.

    Stored alongside an applied optimization so a later plan can tell whether the
    delivery dates have moved since it was computed (a director re-importing the
    Excel with a revised date). A plain map rather than a hash: it costs ~3 KB for
    a 70-order book and lets the banner say HOW MANY orders moved."""
    return {f"{o.so_no}{KEY_SEP}{o.item_code}": o.delivery_date.isoformat()
            for o in book_store.load_active_orders().values()
            if not o.completed and o.delivery_date}


def _plan_fingerprint(config: Config) -> str:
    """A hash of EVERY input that determines the plan output, so the plan cache serves
    a stored result only when it would be byte-identical to a fresh compute. Covers:
    the book (orders + actuals + absences, via `_current_book_sig`), the masters
    workbook (`_masters_sha`), the app-owned operator table, the FULL resolved config
    (all scheduling knobs + the resolved plan-start date, which moves with 'today'),
    and any applied optimization ranks. Any change flips the fingerprint → recompute;
    nothing changed → instant cache hit. All the store reads here are deduped by the
    per-request cache, so this is cheap relative to the plan compute it can skip."""
    parts = {
        "book": _current_book_sig(),
        # The order book AS DISPLAYED — active PLUS archived, every field. `book`
        # above is built from `active_so_lines`, which SKIPS any order with nothing
        # left to make, so an order that was already fully produced was invisible
        # here: marking it complete (or editing it) changed no input the cache could
        # see, and the stale response kept publishing the old Orders and Rule 8 tabs.
        # Live 2026-08-08: a director marked three (SO#, item) lines complete in the
        # office and the owner at home refreshed ~20 times still seeing them running.
        # The PLAN was right either way (a finished order contributes no work) — only
        # the display was stale, and the display spans a wider book than the planner.
        "book_rows": hashlib.sha256(json.dumps(
            [o.to_json() for o in sorted(
                list(book_store.load_active_orders().values())
                + list(book_store.load_completed_orders().values()),
                key=lambda o: o.key)],
            sort_keys=True, default=str).encode("utf-8")).hexdigest(),
        "masters": _masters_sha(),
        # Routings are app-owned (Item Process Master); an edit must refresh every screen.
        "item_master": item_master.digest(book_store.load_item_master()),
        "machines": shop_masters.machines_digest(book_store.load_machines_doc()),
        "shop_calendar": shop_masters.calendar_digest(book_store.load_shop_calendar()),
        "operators": book_store.load_operator_table(),
        "config": _resolve_config(config).to_dict(),
        "ranks": (book_store.load_plan_priority() or {}).get("ranks"),
        # The frozen (in-progress) set pins certain ops to their already-started
        # machine/operator — a freeze change must bust the cache, or a stale plan
        # (computed before the freeze) would keep being served.
        "frozen": book_store.load_frozen_ops(),
        # The arrival queue changes which orders are planned in stage 1 vs behind
        # it in stage 2 — a queue change must bust the cache exactly like `frozen`,
        # or a plan computed before an Add New Orders accept would keep being
        # served (the same class of bug the 2026-08-08 cache-freshness fix caught).
        "queue": book_store.load_new_order_queue(),
        # The published plan holds every job's machine and order (fixed plan,
        # 2026-10-06), and its meta decides which machine breaks raise the banner:
        # a change to either must re-plan.
        "published": hashlib.sha256(json.dumps(
            book_store.load_last_applied_schedule(), sort_keys=True,
            default=str).encode("utf-8")).hexdigest(),
        "published_meta": book_store.load_published_meta(),
        # NOT the Orders-tab note. It is DISPLAY, not a plan input, so it is rebuilt
        # on every cache hit by `_auto_note_for_display()` instead of being keyed on
        # here. Keying on it threw away a perfectly good plan every time a status
        # message changed — and those messages land while a contest is running, i.e.
        # exactly when Render's free CPU has none to spare (2026-08-09).
        # FULL actuals content, plan-cache only (NOT book_signature — a net-zero-good
        # punch must not fire the Thursday optimize trigger). `_current_book_sig` is
        # quantity-derived, so a downtime-only / all-reject / rolled-back entry leaves
        # it unchanged even though it advances the effective plan start (→ the schedule)
        # and the Rule 7 downtime tab. Digesting every actual closes that stale window.
        "actuals": hashlib.sha256(json.dumps(
            [a.to_json() for a in book_store.load_actuals()],
            sort_keys=True, default=str).encode("utf-8")).hexdigest(),
    }
    return hashlib.sha256(
        json.dumps(parts, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _hhmm() -> str:
    return _ist_now().strftime("%H:%M")


def _who(by: str) -> str:
    """'ravi ' / '' — so the owner can see WHO on the floor pressed the button."""
    return f"{by} " if by else ""


def _auto_note_write(text: str, *, running: bool = False):
    """Write the one-line status the Orders tab shows to BOTH roles.

    `running=True` marks a search that is still in flight, and stamps the process
    that owns it. A contest lives in `_OPTIMIZE`, which is process memory only, so
    a Render restart (every deploy) or a free-tier spin-down erases it with no
    trace — the stamp is what lets `_auto_note_for_display` notice afterwards and
    say so instead of leaving 'searching…' on screen forever."""
    note = {"text": text, "at": _ist_now().isoformat(timespec="seconds")}
    if running:
        note.update(running=True, process=_PROCESS_TOKEN)
    book_store.save_auto_note(note)


def _auto_note_for_display():
    """The stored note, corrected for what this process can actually still see.

    A note that claims a search is running, written by a process that is gone (or
    by this one before the contest vanished from `_OPTIMIZE`), is a lie — say it
    was interrupted and tell the operator what to do. Display-only: deliberately
    NOT in `_plan_fingerprint`, and rebuilt on every cache hit."""
    note = book_store.load_auto_note()
    if not note or not note.get("running"):
        return note
    if note.get("process") == _PROCESS_TOKEN:
        # Same process: either it really is still searching, or it has just finished
        # and the result note is milliseconds away. Both are fine — say nothing. A
        # thread that dies instead writes its own failure note.
        return note
    return {**note, "running": False,
            "text": (note.get("text", "") + "  ⚠ This update was INTERRUPTED (the "
                     "server restarted or went to sleep) and did not finish. The "
                     "plan is unchanged — press \"Done entering: update plan\" "
                     "again to restart it.")}


def _applied_plan_meta():
    """The meta dict recorded against the last applied optimization, read
    directly (not via book_store.load_plan_priority(), which treats an empty
    ranks dict as "nothing applied" for planning purposes — a different concern
    from "does the last contest still match today's book/inputs"). ``None`` when
    nothing has ever been applied."""
    raw = book_store.get_store().kv_get(book_store.PLAN_PRIORITY_KEY)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    return data.get("meta") or {}


# Every write of the published plan holds this lock: a publish (Apply, an accepted
# earlier date, "Go back to standard plan", the go-live seed) and Add New Orders'
# read-modify-write append. Without it two admins could interleave an append with a
# publish and lose one of them. Taken INSIDE `_OPTIMIZE_LOCK` where both are held,
# never the other way round. Not re-entrant: nothing that holds it may plan.
_PUBLISH_LOCK = threading.Lock()


def _publish(rows: list) -> None:
    """Write the published plan (fixed plan, 2026-10-06), stamping which machine
    breaks were already on file. Used by an applied Optimize (also behind an accepted
    earlier date), "Go back to standard plan" and the go-live seed. Add New Orders
    appends its new lines with `book_store.save_last_applied_schedule` directly
    instead, so a break entered before that accept keeps its banner. Nothing else may
    change a job's machine or the published order."""
    with _PUBLISH_LOCK:
        book_store.save_last_applied_schedule(rows)
        book_store.save_published_meta({
            "at": _ist_now().isoformat(timespec="seconds"),
            "downtime_ids": [d.get("id") for d in book_store.load_machine_downtime()
                             if d.get("id")]})


def _publish_with_frozen(rows: list, frozen: list, what: str, retry: str) -> None:
    """Publish ``rows`` and save the frozen set built from them as ONE step: if either
    write fails, the previous published plan, its meta and the previous frozen set
    are written back and this raises 500 saying nothing was changed (A0 review
    minor 4: a failed frozen save used to leave a new published plan with the old
    ranks and a bare 500)."""
    old_rows = book_store.load_last_applied_schedule()
    old_meta = book_store.load_published_meta()
    old_frozen = book_store.load_frozen_ops()
    try:
        _publish(rows)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=(
            f"Could not save {what} ({e}). Nothing was changed; {retry}."))
    try:
        book_store.save_frozen_ops(frozen)
    except Exception as e:  # noqa: BLE001
        with _PUBLISH_LOCK:
            book_store.save_last_applied_schedule(old_rows)
            book_store.save_published_meta(old_meta)
        book_store.save_frozen_ops(old_frozen)
        raise HTTPException(status_code=500, detail=(
            f"Could not save {what} ({e}). Nothing was changed; {retry}."))


def _ensure_published_plan() -> None:
    """Go-live seed: with no published plan on file, the plan the floor sees right
    now (today's planner + applied ranks, no pins) becomes the published plan, once.
    New engine only; a no-op whenever a plan is already published."""
    # Keyed on the META, not the rows: the live store already holds a snapshot from
    # the last auto-applied search (days old, taken at the old settings). Go-live must
    # replace it with what the floor sees at that moment (spec 4.5).
    if book_store.load_published_meta():
        return
    config = _load_plan_config()
    if getattr(config, "scheduler", "classic") != "new":
        return
    _PLAN_CACHE["key"] = None
    _plan(config, _seeding=True)
    art = _PLAN_CACHE.get("artifacts") or {}
    plan_run = art.get("plan_run")
    # Written even for an empty book: the meta is what marks the seed as done, so
    # without it every call would re-seed and throw the plan cache away.
    _publish(freeze.schedule_projection(plan_run.schedule)
             if plan_run is not None and plan_run.schedule else [])
    _PLAN_CACHE["key"] = None


def _published_rows(config):
    """The published plan to hold, or None. New engine only: `run_forward` refuses a
    published plan on the retired engines, and their plans must stay byte-identical."""
    if getattr(config, "scheduler", "classic") != "new":
        return None
    return book_store.load_last_applied_schedule() or None


def _compute_and_store_frozen() -> list:
    """Derive the frozen (in-progress) set from the last-applied plan + the punches and
    persist it (anvitech:frozen_ops). Machine/operator from the applied plan; remaining
    qty from the punches. Empty when nothing is in progress or no plan is on file yet."""
    masters = _current_masters()
    actuals = book_store.load_actuals()
    active = book_store.load_active_orders()
    so_lines = orderbook.active_so_lines(active, actuals, masters)
    applied = book_store.load_last_applied_schedule()
    rows = freeze.compute_frozen_set(applied, so_lines, _good_by_step(actuals), masters)
    book_store.save_frozen_ops(rows)
    return rows


def _good_by_step(actuals) -> dict:
    """Good pieces punched per (SO, item, step name): the one count the frozen set is
    derived from, whether from the published plan (Done) or a candidate (Apply)."""
    good = defaultdict(float)
    for a in actuals:
        good[(a.so_no, a.item_code, loaders.normalize_process_name(a.process))] += a.good_qty()
    return dict(good)


def _try_start_auto(by: str = "") -> bool:
    """Start an auto-applying re-optimization if it makes sense. Invoked by
    POST /optimize/done (the 'Done entering — update plan' button). Returns True
    iff a contest was started. Returns False — starting nothing — when auto is
    disabled, a contest is already running, or NOTHING material changed since the
    last applied plan (book + inputs fingerprint match; a friendly note is written
    in that case). Unlike the removed Mon/Fri cron this is NOT cloud-only:
    _start_optimize falls back to local compute, so the button always does
    something even with no cloud configured."""
    if not _auto_enabled():
        return False
    with _OPTIMIZE_LOCK:
        if _OPTIMIZE["state"] == "running":
            return False                         # one contest at a time
    # Skip only when NOTHING material changed since the last applied plan —
    # "material" includes the inputs fingerprint (masters + settings + operator
    # rotation/edits), not just the book. A legacy applied meta without an
    # inputs_sig doesn't force a run on the missing field alone. Also skip when
    # a contest already SEARCHED this exact book+inputs and found nothing worth
    # applying (or nothing has ever been applied) — otherwise a redundant Done
    # click re-runs the full contest every time.
    try:
        cur_book = _current_book_sig()
        cur_inputs = _inputs_signature(_load_plan_config())
        meta = _applied_plan_meta() or {}
        applied_inputs = meta.get("inputs_sig")
        applied_match = (meta.get("book_sig") == cur_book
                         and (applied_inputs is None
                              or applied_inputs == cur_inputs))
        last = book_store.load_last_searched() or {}
        searched_match = (last.get("book_sig") == cur_book
                         and last.get("inputs_sig") == cur_inputs)
        if applied_match or searched_match:
            _auto_note_write(f"{_who(by)}pressed \"Done entering\" at {_hhmm()}: nothing "
                             "new to re-plan since the last update, so the plan is "
                             "unchanged. Enter today's production first, then press it.")
            return False                         # nothing material changed
    except Exception as e:  # noqa: BLE001
        # NEVER silent. This used to be a bare `return False`: the floor pressed the
        # button, nothing happened, and the owner 10 km away had no way to find out.
        _auto_note_write(f"{_who(by)}pressed \"Done entering\" at {_hhmm()} but the plan "
                         f"update could NOT start: {e}. The plan is unchanged — please "
                         "try again, and tell your admin if it keeps happening.")
        return False
    try:
        _start_optimize(_OPT_BUDGETS["deep"], "auto", background=True, auto=True)
    except HTTPException as e:                   # e.g. nothing to optimize
        _auto_note_write(f"{_who(by)}pressed \"Done entering\" at {_hhmm()} but the plan "
                         f"update could NOT start: {e.detail}. The plan is unchanged.")
        return False
    _auto_note_write(f"{_who(by)}pressed \"Done entering\" at {_hhmm()}: searching for a "
                     "better schedule now. This takes 15 to 30 minutes; the new plan "
                     "appears here by itself when it lands.", running=True)
    return True


def _with_extra_orders(orders: dict, extra_orders) -> dict:
    """Merge Add New Orders draft lines into a loaded order-book dict, IN MEMORY
    ONLY. The ONE definition of this join (2026-09-08, review round 2): every
    planning pass that must see a not-yet-saved draft order the same way the
    contest that scored it did uses this, so the search and any later metrics
    recompute can never silently disagree about which orders exist — that
    disagreement is exactly what left a preponed quote's achieved date blank
    (`_metrics_for_ranks` re-read the book alone and dropped the draft).

    Refuses rather than overwrites if a draft shares a (SO number, item code)
    key with a real order already in the book (review round 3, 2026-09-08):
    this should be unreachable — `PUT /new-orders/drafts` already refuses a
    draft that collides with an active or completed order — but silently
    letting the draft win here would replace a real order's row for the
    length of the search with no trace of it happening."""
    if not extra_orders:
        return orders
    collide = [o.key for o in extra_orders if o.key in orders]
    if collide:
        raise ValueError(
            f"draft order {collide[0]} shares its (SO number, item code) key "
            "with a real order already in the book; refusing to overwrite it")
    return {**orders, **{o.key: o for o in extra_orders}}


def _start_optimize(budget_evals: int, label: str, background: bool = True,
                    auto: bool = False, extra_orders=None):
    """Snapshot the book + config and run the settings-sweep contest. ONE pool
    over every active line — lanes (Open/Committed) are status labels
    with no scheduling effect. Operator absences are reserved as blocked
    machine/operator intervals, same as in a normal Plan. Cloud-configured →
    dispatch the full contest to GitHub Actions; otherwise (or on any cloud
    failure) compute locally.

    ``extra_orders`` (2026-09-08, the Add New Orders preponed path): draft
    lines joined into the book IN MEMORY ONLY, for the length of this one
    search — nothing is saved unless the director accepts the result
    afterwards (``POST /new-orders/prepone/accept``). Marks the run
    ``kind="quote"`` so the Settings panel's ordinary Apply button, and
    auto-apply, can never apply it by accident."""
    with _OPTIMIZE_LOCK:
        if _OPTIMIZE["state"] == "running":
            raise HTTPException(status_code=409,
                                detail="an optimization is already running")

        # Recompute the frozen (in-progress) set from the latest punches +
        # last-applied plan right before optimizing — both the Done/auto path
        # and the admin's manual "Start deep search" now honour it (owner
        # decision, 2026-07-29: deep-search is pressed in week 2 when week-1
        # work is already running). Doing this inside the lock (rather than
        # in the caller) also closes a race between the read and the write.
        _compute_and_store_frozen()

        config = _load_plan_config()
        masters = _current_masters()
        base_config = config      # as saved (auto -> None) — the inputs fingerprint basis
        # Flow evals are ~15s each on the free instance — a full local search would
        # run for hours. Cap the LOCAL-path budget hard for flow (the cloud path
        # sizes itself via cloud_candidates); classic keeps its full budget.
        if getattr(base_config, "scheduler", "classic") == "flow":
            budget_evals = min(budget_evals, optimizer.FLOW_LOCAL_BUDGET)
        # The new engine's local fallback is budget-capped so it finishes on the free tier
        # (the Stop button also applies); the cloud path runs via the worker when available.
        new_engine_run = getattr(base_config, "scheduler", "classic") == "new"
        if new_engine_run:
            budget_evals = min(budget_evals, 200)
        config = _resolve_config(config)   # None -> today (IST) for the engine/contest
        # Worst-order ceiling: the current plan's worst lateness. The search barrier +
        # apply backstop use it so a re-optimization never pushes any order past today's
        # worst-case. base_config (the fingerprint basis) is intentionally left without it.
        try:
            _ceiling = _incumbent_metrics().get("max_late_days")
        except Exception:  # noqa: BLE001 - a ceiling failure must never block optimizing
            _ceiling = None
        if _ceiling is not None:
            config = replace(config, worst_ceiling_days=float(_ceiling))
        actuals = book_store.load_actuals()
        orders = book_store.load_active_orders()
        orders = _with_extra_orders(orders, extra_orders)
        absences = book_store.load_absences()
        machine_downtime = book_store.load_machine_downtime()
        operator_table = book_store.load_operator_table()
        # The frozen (in-progress) set now restricts BOTH paths — the Done/auto
        # button and the admin's manual "Start deep search" (owner decision,
        # 2026-07-29). It was just recomputed above from the latest punches +
        # last-applied plan, so it's naturally empty on a fresh import with
        # nothing in progress yet — manual deep-search stays fully unrestricted
        # then, which is correct.
        frozen = book_store.load_frozen_ops()
        # The plan currently in force. Every candidate seeds its search with it, so a
        # contest can never hand back something worse than what the floor is running
        # (2026-09-05). None when nothing is applied yet -- a fresh import searches
        # from the dispatch rules exactly as before.
        _applied = book_store.load_plan_priority()
        seed_ranks = (_applied or {}).get("ranks") or None
        try:
            setup = optimize_service.prepare_contest(orders, actuals, masters, config,
                                                     absences=absences,
                                                     operator_table=operator_table,
                                                     frozen=frozen,
                                                     machine_downtime=machine_downtime)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        # The new engine now runs its contest on GitHub Actions too (the worker seeds its
        # masters from the payload workbook). If the cloud run fails/times out, the watchdog
        # falls back to the in-process sweep (budget-capped above) — so the button always works.
        cloud = _cloud_config()
        job_id = uuid.uuid4().hex
        if cloud:
            # The contest lineup must match the scheduler MODE: chunk counts under
            # flow, overlap % under classic. Passing the wrong list would make the
            # worker replace flow_chunks with 60..95 (invalid — validate caps at 50)
            # and the whole cloud contest would error out, never running in flow mode.
            _cands = optimize_service.cloud_candidates(setup.search_config)
            _bpc = optimize_service.cloud_budget(setup.search_config)
            payload = optimize_service.build_payload(
                orders, actuals, book_store.load_masters_bytes(), config,
                seed=_OPT_SEED, candidates=_cands, budget_per_candidate=_bpc,
                absences=absences, operator_table=operator_table, frozen=frozen,
                machine_downtime=machine_downtime, seed_ranks=seed_ranks,
                item_master=book_store.load_item_master(),
                machines=book_store.load_machines_doc(),
                shop_calendar=book_store.load_shop_calendar())
            # Use contest_jobs (not sweep_contenders) for the true candidate
            # count: under the new engine the contest also sweeps the
            # machine-set dimension (Allotted-only vs Allotted+Suggested), so
            # the sharded workers report 2x the (overlap-only) contender
            # count — sweep_contenders alone made the bar overshoot to ~200%.
            denom = _bpc * len(optimize_service.contest_jobs(payload))
        else:
            payload = None
            _knob, _kcands = optimizer.knob_for(setup.search_config)
            _mult = 2 if getattr(setup.search_config, "scheduler", "classic") == "new" else 1
            denom = _mult * optimizer.sweep_total_evals(
                budget_evals, getattr(setup.search_config, _knob), _kcands)

        # Snapshot the book/inputs fingerprints AT START — a punch that lands
        # mid-run must still force a re-run on the next Done click, even though
        # this contest is already in flight against the pre-punch book.
        searched_book_sig = _current_book_sig()
        searched_inputs_sig = _inputs_signature(base_config)
        _OPTIMIZE.update(state="running", label=label, budget_evals=denom,
                         evals=0, baseline=None, best=None, error=None, result=None,
                         elapsed_s=0.0, started_mono=time.monotonic(), cancel=False,
                         mode=("cloud" if cloud else "local"), job_id=job_id,
                         cloud_payload=payload, cloud_failed=False, claimed=False,
                         base_config=base_config, auto=bool(auto),
                         searched_book_sig=searched_book_sig,
                         searched_inputs_sig=searched_inputs_sig,
                         shards={}, shard_total=None, shards_finalizing=False,
                         shard_evals={},
                         kind=("quote" if extra_orders else "plan"),
                         extra_orders=extra_orders)

    def local_job():
        try:
            def on_progress(evals, best):
                _OPTIMIZE["evals"] = evals
                _OPTIMIZE["best"] = best

            # Honest baseline = the admin's CURRENT plan — the applied optimized
            # sequence replayed, NOT the book with no sequence at all (2026-08-07: that
            # showed a plan the owner did not have, and disagreed with the auto-note's
            # "was N" for the same instant). `_incumbent_metrics` is the one definition.
            real_baseline = _OPTIMIZE.get("baseline")
            if real_baseline is None:
                try:
                    real_baseline = _incumbent_metrics(with_distribution=True)
                except Exception:  # noqa: BLE001 — fall back to the unranked book
                    base_sched, base_lines = _all_lines_schedule(setup, setup.masters, None)
                    real_baseline = optimizer.plan_metrics(
                        base_sched, base_lines, setup.config.plan_start_date,
                        with_distribution=True,
                        promise_slack_days=getattr(setup.config, "committed_promise_slack_days", 3))

            # One pool: search ALL active lines together (lanes are status labels
            # with no scheduling effect). Only operator absences reserve time.
            sw = optimizer.sweep_optimize(setup.target, setup.search_config,
                                          setup.masters, budget_evals=budget_evals,
                                          seed=_OPT_SEED, on_progress=on_progress,
                                          should_cancel=lambda: _OPTIMIZE.get("cancel"),
                                          base_reserved=setup.unavailable_reserved,
                                          frozen=setup.frozen, seed_ranks=seed_ranks)
            res = sw.result
            _finalize_optimize(job_id, base_config, real_baseline, label,
                               winner_overlap=sw.overlap_percent,
                               winner_flexible=sw.flexible_machines, ranks=res.ranks,
                               best=res.best, evals=sw.evals, table=sw.table,
                               cancelled=sw.cancelled)
        except Exception as e:  # noqa: BLE001 — a failed search must report, not hang
            with _OPTIMIZE_LOCK:
                _OPTIMIZE.update(state="failed", error=str(e), cancel=False)
            # A crashed search left the 'searching…' note standing forever, so the
            # floor and the owner both kept waiting for a plan that was never coming.
            if auto:
                _auto_note_write(f"The plan update started earlier FAILED at {_hhmm()}: "
                                 f"{e}. The plan is unchanged — press \"Done entering: "
                                 "update plan\" to try again.")

    def cloud_job():
        try:
            # Baseline is computed HERE (one plan, seconds) so the before/after
            # is ready whatever the worker does.
            base_sched, base_lines = _all_lines_schedule(setup, setup.masters, None)
            real_baseline = optimizer.plan_metrics(
                base_sched, base_lines, setup.config.plan_start_date,
                with_distribution=True,
                promise_slack_days=getattr(setup.config, "committed_promise_slack_days", 3))
            with _OPTIMIZE_LOCK:
                _OPTIMIZE["baseline"] = real_baseline

            # Oracle tier (2026-08-01): give the always-on poller a window to claim
            # the job before falling back to the GitHub dispatch. 0/negative = no
            # window (today's immediate-GitHub behavior).
            try:
                _claim_min = float(os.environ.get("ORACLE_CLAIM_TIMEOUT_MIN", "3"))
            except ValueError:
                _claim_min = 3.0
            claim_deadline = time.monotonic() + max(0.0, _claim_min) * 60
            claimed = False
            cancelled = False
            while time.monotonic() < claim_deadline:
                with _OPTIMIZE_LOCK:
                    if _OPTIMIZE["state"] != "running" or _OPTIMIZE["job_id"] != job_id:
                        return                    # superseded / already finished
                    claimed = bool(_OPTIMIZE.get("claimed"))
                    cancelled = bool(_OPTIMIZE.get("cancel"))
                if claimed or cancelled:
                    break
                time.sleep(2)

            # Re-check right before acting: a claim OR a Stop landing during the
            # loop's final 2s sleep must still be honoured, not overridden by a
            # stale local flag from the last locked read above (the last-sleep
            # race — a claim or cancel here would otherwise be missed and
            # GitHub dispatched anyway).
            with _OPTIMIZE_LOCK:
                if _OPTIMIZE["state"] != "running" or _OPTIMIZE["job_id"] != job_id:
                    return
                claimed = bool(_OPTIMIZE.get("claimed"))
                cancelled = bool(_OPTIMIZE.get("cancel"))

            if not claimed and cancelled:
                # Stopped before anyone claimed the job and before GitHub was
                # ever dispatched. Pre-Oracle this race was unreachable
                # (dispatch was immediate); the claim window makes it common,
                # so it must be handled here rather than left to the 40-min
                # watchdog. Same terminal state and message as the wait loop's
                # own cancel-with-nothing-arrived path (via _cancel_cloud_job)
                # so a Stop pressed during the window ends the run promptly
                # with the same UX — no dispatch, no local fallback.
                with _OPTIMIZE_LOCK:
                    if _OPTIMIZE["state"] == "running" and _OPTIMIZE["job_id"] == job_id:
                        _OPTIMIZE.update(state="failed", cancel=False,
                                         error="stopped: no usable result had "
                                               "come back yet, so the current plan "
                                               "is unchanged")
                return

            if not claimed:
                if not _dispatch_workflow(cloud, job_id):
                    with _OPTIMIZE_LOCK:
                        still_mine = (_OPTIMIZE["state"] == "running"
                                      and _OPTIMIZE["job_id"] == job_id)
                        if still_mine:
                            _OPTIMIZE["mode"] = "local"
                            _k, _kc = optimizer.knob_for(setup.search_config)
                            _mult = 2 if getattr(setup.search_config, "scheduler",
                                                  "classic") == "new" else 1
                            _OPTIMIZE["budget_evals"] = _mult * optimizer.sweep_total_evals(
                                budget_evals, getattr(setup.search_config, _k), _kc)
                    if still_mine:
                        local_job()
                    return

            deadline = time.monotonic() + cloud["timeout_min"] * 60
            cancel_deadline = None      # set on first sight of a cancel
            while True:
                time.sleep(2)
                with _OPTIMIZE_LOCK:
                    if (_OPTIMIZE["state"] != "running"
                            or _OPTIMIZE["job_id"] != job_id):
                        return           # the worker delivered (or the job was cleared)
                    # A worker-reported failure short-circuits the deadline.
                    timed_out = (time.monotonic() > deadline
                                 or _OPTIMIZE.get("cloud_failed"))
                    was_cancelled = _OPTIMIZE["cancel"]
                    # Cancel is its OWN trigger, checked on every 2-second poll — not
                    # only when the deadline passes (2026-08-06 spec) — but it does
                    # NOT act immediately: a ~_CANCEL_GRACE_S grace window (owner
                    # decision, 2026-08-06) gives live cloud workers a chance to hear
                    # about the Stop on their next heartbeat and post their
                    # best-so-far before we finalize without them. The salvage lives
                    # in _cancel_cloud_job, called below (once the grace expires and
                    # the lock is released); the clean-stop for a never-resolving
                    # in-flight finalize lives in this loop's own deadline check.
                    if was_cancelled and cancel_deadline is None:
                        cancel_deadline = min(time.monotonic() + _CANCEL_GRACE_S,
                                              deadline)
                    cancel_expired = (cancel_deadline is not None
                                      and time.monotonic() > cancel_deadline)
                    if not was_cancelled and timed_out:
                        # Prefer salvaging arrived shards over a full local
                        # recompute. `claim_shard_finalize` is an ATOMIC claim
                        # of `shards_finalizing` — mutually exclusive with the
                        # /optimize/shard-result collector's own claim of the
                        # same flag, so the two can never both finalize.
                        have_shards = bool(_OPTIMIZE.get("shards"))
                        claim_shard_finalize = (have_shards
                                                 and not _OPTIMIZE.get("shards_finalizing"))
                        if claim_shard_finalize:
                            _OPTIMIZE["shards_finalizing"] = True
                        go_local = not have_shards
                        if go_local:
                            _OPTIMIZE["mode"] = "local"
                            _k, _kc = optimizer.knob_for(setup.search_config)
                            _mult = 2 if getattr(setup.search_config, "scheduler",
                                                  "classic") == "new" else 1
                            _OPTIMIZE["budget_evals"] = _mult * optimizer.sweep_total_evals(
                                budget_evals, getattr(setup.search_config, _k), _kc)
                            _OPTIMIZE["evals"] = 0
                        # else: shards present but another finalize already
                        # claimed (the collector, e.g. the very last shard
                        # landing at the same moment) — do nothing, let it
                        # finish; falls through to the plain `return` below.
                if cancel_expired:
                    _cancel_cloud_job(job_id)
                    with _OPTIMIZE_LOCK:
                        still_mine = (_OPTIMIZE["state"] == "running"
                                      and _OPTIMIZE["job_id"] == job_id)
                        # `continue` below skips the timeout branch for the rest of
                        # this job's life, so the deadline must be enforced HERE or a
                        # never-resolving in-flight finalize would spin forever. The
                        # known way to reach that state is a raise inside
                        # _finalize_from_shards leaving shards_finalizing latched with
                        # shards still populated; /optimize/shard-result now catches
                        # and terminalizes, so this is the backstop for anything that
                        # still slips past.
                        if still_mine and time.monotonic() > deadline:
                            _OPTIMIZE.update(
                                state="failed", cancel=False, cloud_failed=False,
                                error="stopped: no usable result had come back yet, "
                                      "so the current plan is unchanged")
                            still_mine = False
                    if not still_mine:
                        return
                    # Reached only when _cancel_cloud_job left the job alive, which
                    # it does on exactly one path: another party owns an in-flight
                    # finalize. Every other path writes a terminal state, so still_mine
                    # is False and we returned above. Keep polling rather than return,
                    # or nothing ever finishes the job and every future optimize 409s.
                    continue
                if was_cancelled:
                    # Inside the grace window: keep polling so the workers can hear
                    # the Stop on their next heartbeat and deliver their best-so-far.
                    # The normal collector then finalizes and the top-of-loop state
                    # check ends this thread.
                    continue
                if timed_out:
                    if claim_shard_finalize:
                        _finalize_from_shards(job_id)   # salvage what arrived
                        with _OPTIMIZE_LOCK:
                            still_running = (_OPTIMIZE["state"] == "running"
                                              and _OPTIMIZE["job_id"] == job_id)
                            needs_local = still_running and bool(_OPTIMIZE.get("cloud_failed"))
                            if needs_local:
                                _OPTIMIZE["mode"] = "local"
                                _k, _kc = optimizer.knob_for(setup.search_config)
                                _mult = 2 if getattr(setup.search_config, "scheduler",
                                                      "classic") == "new" else 1
                                _OPTIMIZE["budget_evals"] = _mult * optimizer.sweep_total_evals(
                                    budget_evals, getattr(setup.search_config, _k), _kc)
                                _OPTIMIZE["evals"] = 0
                        if needs_local:
                            local_job()   # salvaged shards had no eligible winner
                        return
                    if go_local:
                        local_job()          # cloud never answered → compute here
                    return
        except Exception as e:  # noqa: BLE001
            with _OPTIMIZE_LOCK:
                _OPTIMIZE.update(state="failed", error=str(e), cancel=False)
            # A crashed search left the 'searching…' note standing forever, so the
            # floor and the owner both kept waiting for a plan that was never coming.
            if auto:
                _auto_note_write(f"The plan update started earlier FAILED at {_hhmm()}: "
                                 f"{e}. The plan is unchanged — press \"Done entering: "
                                 "update plan\" to try again.")

    job = cloud_job if cloud else local_job
    if background:
        threading.Thread(target=job, daemon=True).start()
    else:
        job()
    return _optimize_status()


def _finalize_optimize(job_id, base_config, real_baseline, label, *,
                       winner_overlap, winner_flexible=False, ranks, best, evals,
                       table, cancelled):
    """Store a finished contest (local sweep OR cloud worker result) as the
    Optimize outcome — one place computes improved/inputs_sig for both paths."""
    # THE PLAN CLOCK STARTS HERE — only while PLAN_START_NEXT_HOUR is on (2026-08-07
    # rule): when the optimization finishes, the plan begins at the NEXT FULL HOUR. A
    # contest landing 09:01 Monday makes every plan start 10:00 Monday, and that clock
    # then HOLDS — for the Gantt, the Orders tab, the reports, the next incumbent
    # measurement — until the next contest finishes. Stamped BEFORE the metric recomputes
    # below so the numbers this panel shows are measured on the same clock the applied
    # plan will run on.
    # With the flag off (live since 2026-08-11) every plan starts at 08:00 of its date,
    # so there is no clock to advance and nothing may be written: a pinned floor left in
    # the store would come back the moment the flag is flipped on again.
    if PLAN_START_NEXT_HOUR:
        _stamp_plan_clock()
    # RECOMPUTE the winner's metrics locally, by replaying its ranks through the same
    # path _plan uses. The contest's own `best` (especially a cloud worker's) can be
    # measured a hair differently from how the app actually replays, so trusting it made
    # the Optimize panel promise a plan the applied plan didn't reproduce (the 2026-07-25
    # 52.5-vs-55.6 gap). Recomputing here makes "shown" == "applied" by construction.
    # Both `best` and `real_baseline` (already local) are then on the same footing, so
    # `improved` is judged honestly. Keep the contest's number only if the replay fails.
    #
    # 2026-09-08 review round 2: a quote-kind run's `extra_orders` (the Add New
    # Orders draft lines joined into the book for the length of the search — see
    # `_start_optimize`) must reach THIS recompute too, or a new order's achieved
    # date comes back blank in `best.expected` and the EXISTING orders get
    # replayed on a domain the contest never actually searched. Read from
    # `_OPTIMIZE` rather than a parameter: only the local-job path holds
    # `extra_orders` directly in its own closure, but the cloud finalize paths
    # (worker result / shard aggregation) call this same function and must see it
    # too. `None` for an ordinary plan run, exactly like before.
    extra_orders = _OPTIMIZE.get("extra_orders")
    # Fixed plan (final review, 2026-10-06): the numbers are those of the plan the
    # floor gets after Apply -- the candidate published, its frozen set rebuilt, then
    # repaired (`_repaired_candidate`) -- not the candidate's free plan. Computed ONCE
    # here and shared by "After", `improved`, the date list and the "what moved" screen.
    cand, cand_error = None, None
    try:
        cand = _repaired_candidate(ranks or None,
                                   _candidate_config(winner_overlap, winner_flexible),
                                   extra_orders=extra_orders)
    except Exception as e:  # noqa: BLE001 — a recompute must never crash finalize
        cand_error = e
    # Also with no job order to apply (empty ranks): the date list below comes from
    # this same candidate, so the numbers must too (Task 9 Part D).
    # If they cannot be worked out, the search's own numbers stay on screen, and the
    # reason is shown with them (A0 review minor 5: never silent).
    metrics_error = None
    if cand is not None:
        try:
            best = _candidate_metrics(cand)
        except Exception as e:  # noqa: BLE001 — keep the contest's number, say why
            metrics_error = f"{type(e).__name__}: {e}"
    else:
        metrics_error = f"{type(cand_error).__name__}: {cand_error}" if cand_error \
            else "the candidate plan was not built"
    # `real_baseline` was measured when the contest STARTED, on the previous plan clock.
    # Re-measure it through `_incumbent_metrics` — the ONE "plan you have now" — on the
    # clock just stamped, so the panel's before/after compares two plans on one clock and
    # reports the same "before" the auto-note does. Falls back to the contest-start
    # number if the replay fails.
    if real_baseline is not None:
        try:
            real_baseline = _incumbent_metrics(with_distribution=True)
        except Exception:  # noqa: BLE001 — a re-measure must never fail a finished contest
            pass
    improved = (best is not None and real_baseline is not None
                and optimizer.score(best) < optimizer.score(real_baseline))
    # Fingerprint against the WINNING settings: Apply persists the winning
    # overlap into the saved plan config, so the staleness check must
    # compare future plans against exactly that config.
    _knob, _ = optimizer.knob_for(base_config)
    inputs_sig = _inputs_signature(replace(base_config,
                                           flexible_machines=bool(winner_flexible),
                                           **{_knob: winner_overlap}))
    # For a quote-kind run only, compute the "what moved" summary ONCE, here,
    # rather than on every /optimize/status poll (2026-09-11 review: both
    # roles poll this endpoint at boot and on every "Done entering" press, and
    # a finished quote result sits in `_OPTIMIZE` until the director accepts
    # or discards it — recomputing two full plan replays on every poll in the
    # meantime is real CPU on a free-tier instance for a number that cannot
    # change between polls, since it depends only on the ranks this contest
    # already found). Computed outside the lock, same as `_local_best` above,
    # since it is itself a full plan replay.
    kind = _OPTIMIZE.get("kind", "plan")
    quote_movement = None
    if kind == "quote":
        try:
            quote_movement = _quote_movement(ranks, cand=cand)
        except Exception:  # noqa: BLE001 — a movement summary must never crash finalize
            quote_movement = None
    # The delivery dates that move if this result is applied. None means it could not
    # be worked out, and the reason is kept so the panel can say so (never silent).
    date_list, date_error = None, None
    if kind == "plan":
        try:
            if cand is None:
                raise cand_error or RuntimeError("the candidate plan was not built")
            _cur = _plan(_load_plan_config()).get("expected_end") or {}
            date_list = fixed_plan.date_changes(_cur, _expected_keyed(cand.repaired))
        except Exception as e:  # noqa: BLE001 — the list is advisory; never fail a result
            date_list, date_error = None, f"{type(e).__name__}: {e}"
    with _OPTIMIZE_LOCK:
        if _OPTIMIZE["job_id"] != job_id:
            return False
        _OPTIMIZE.update(
            state="done", evals=evals, baseline=real_baseline, best=best,
            cancel=False, cloud_payload=None, error=None,
            elapsed_s=round(time.monotonic() - _OPTIMIZE["started_mono"], 1),
            result={"ranks": ranks, "improved": improved,
                    "cancelled": cancelled,
                    "baseline": real_baseline, "best": best,
                    "budget": label, "seed": _OPT_SEED,
                    "inputs_sig": inputs_sig,
                    "best_overlap": winner_overlap,
                    "current_overlap": getattr(base_config, _knob),
                    "knob": _knob,
                    "flexible_machines": bool(winner_flexible),
                    "current_flexible": bool(getattr(base_config, "flexible_machines", False)),
                    "sweep_table": table,
                    "quote_movement": quote_movement,
                    "date_changes": date_list,
                    "date_changes_error": date_error,
                    "metrics_error": metrics_error})
        # Record a "last searched" marker for EVERY completed contest — not
        # just an applied one — so a redundant Done click (no improvement
        # found, or nothing was ever applied) can still be skipped without
        # re-running the search.
        book_store.save_last_searched({"book_sig": _OPTIMIZE.get("searched_book_sig"),
                                       "inputs_sig": _OPTIMIZE.get("searched_inputs_sig")})
    if _OPTIMIZE.get("auto"):
        try:
            _auto_apply_result()
        except Exception:   # noqa: BLE001 — an auto note must never crash a result
            pass
    return True


def _optimize_status():
    with _OPTIMIZE_LOCK:
        elapsed = _OPTIMIZE["elapsed_s"]
        if _OPTIMIZE["state"] == "running" and _OPTIMIZE["started_mono"] is not None:
            elapsed = round(time.monotonic() - _OPTIMIZE["started_mono"], 1)
        res = _OPTIMIZE.get("result") or {}
        state = _OPTIMIZE["state"]
        kind = _OPTIMIZE.get("kind", "plan")
        out = {"state": state, "budget": _OPTIMIZE["label"],
                "budget_evals": _OPTIMIZE["budget_evals"], "evals": _OPTIMIZE["evals"],
                "baseline": _OPTIMIZE["baseline"], "best": _OPTIMIZE["best"],
                "error": _OPTIMIZE["error"], "elapsed_s": elapsed,
                "improved": res.get("improved"), "cancelled": res.get("cancelled", False),
                "best_overlap": res.get("best_overlap"),
                "current_overlap": res.get("current_overlap"),
                "flexible_machines": res.get("flexible_machines"),
                "current_flexible": res.get("current_flexible"),
                # which config field the value tunes: overlap_percent (classic)
                # or flow_chunks (flow) — the UI labels the result with this
                "knob": res.get("knob"),
                "mode": _OPTIMIZE.get("mode", "local"),
                # Whether the current/last run was auto-triggered (self-tuning) rather
                # than a manual admin Start click — the UI uses this to suppress a
                # stale Apply/Discard panel after an auto contest has already applied
                # (or discarded) itself.
                "auto": bool(_OPTIMIZE.get("auto")),
                # "plan" = the ordinary Settings-sweep contest; "quote" = a preponed
                # Add New Orders search (2026-09-08) — the Settings panel's Apply
                # button must never offer to apply a "quote" run.
                "kind": kind,
                # The job id is only useful together with the worker secret
                # (manual-dispatch mode / debugging) — not sensitive by itself.
                "job_id": _OPTIMIZE.get("job_id") if state == "running" else None,
                "stopping": bool(_OPTIMIZE.get("cancel")) and state == "running"}
    # `quote_movement` is computed ONCE, in `_finalize_optimize`, and cached on
    # `result` — not recomputed here. It used to be two full plan replays on
    # EVERY poll of this endpoint (both roles poll it at boot and on every
    # "Done entering" press, and a finished quote result sits in `_OPTIMIZE`
    # until the director accepts or discards it), which is real CPU on a
    # free-tier instance for a number that cannot change between polls
    # (2026-09-11 review).
    if kind == "quote" and state == "done":
        out["quote_movement"] = res.get("quote_movement")
    if kind == "plan" and state == "done":
        out["date_changes"] = res.get("date_changes")
        out["date_changes_error"] = res.get("date_changes_error")
    if state == "done":
        out["metrics_error"] = res.get("metrics_error")
    return out


def _optimize_cancel():
    """Ask a running search to stop after its current plan; it keeps the best plan
    found so far (state becomes 'done'). No-op if nothing is running."""
    with _OPTIMIZE_LOCK:
        if _OPTIMIZE["state"] == "running":
            _OPTIMIZE["cancel"] = True
    return _optimize_status()


def _cancel_cloud_job(job_id):
    """Honour a Stop during a CLOUD run: salvage whatever shards arrived, then end.

    Stop means stop (2026-08-06 spec), but not on the very first poll: the caller
    (the wait loop in `_start_optimize`'s `cloud_job()`) waits out a
    ~`_CANCEL_GRACE_S` grace window first, so a live worker's next heartbeat has a
    chance to hear about the Stop and post its best-so-far — only calling this once
    that grace has expired (or the overall deadline has, whichever is sooner). Before
    the grace window existed, the wait loop read `cancel` every two seconds and acted
    immediately, which ended the job before any worker still computing could ever
    answer: their next heartbeat 404s, `state["cancel"]` is never set worker-side, and
    their eventual results are dropped — measured turning a Stop that would have
    yielded a real plan into one that yielded nothing. Before THAT, cancel was only
    read inside `if timed_out:`, so a Stop did nothing for up to
    OPTIMIZE_CLOUD_TIMEOUT_MIN (40) minutes. Live 2026-08-06: GitHub allocated 17 of
    20 requested runners, so the collector's all-arrived condition could never be
    met, and 17 delivered shard results were about to be discarded.

    NEVER falls back to local. `_finalize_from_shards` sets `cloud_failed` when the
    merged shards yield no eligible winner, and the watchdog reads that flag to start a
    local search — under cancel that would turn Stop into "start a fresh computation",
    which the owner explicitly rejected. So this clears it.

    `shards_finalizing` is claimed under the lock in the same block that reads it.
    But that flag alone is ambiguous: `_finalize_from_shards`'s no-winner branch leaves
    it set while clearing `shards`, expecting a later watchdog poll to self-heal. Only
    `finalizing AND shards` means genuinely in flight — and only then does this return
    without writing a terminal state, because doing so would make their in-flight
    finalize a silent no-op. In every other case this ENDS the job. The caller does
    NOT simply stop polling after that in-flight case, though — it keeps polling
    (bounded by the overall deadline, enforced in the caller itself) until either
    this function's own terminal write lands on a later call, or the deadline forces
    one; the caller enforces that backstop, not this function.
    """
    with _OPTIMIZE_LOCK:
        if _OPTIMIZE["state"] != "running" or _OPTIMIZE["job_id"] != job_id:
            return                       # already finished, or a superseded job
        have_shards = bool(_OPTIMIZE.get("shards"))
        finalizing = bool(_OPTIMIZE.get("shards_finalizing"))
        # finalizing AND shards  -> someone is genuinely mid-flight
        # finalizing AND !shards -> already ran, found no winner, latched
        #                           (see _finalize_from_shards's no-winner branch)
        in_flight = finalizing and have_shards
        claim = have_shards and not finalizing
        if claim:
            _OPTIMIZE["shards_finalizing"] = True
    if in_flight:
        # Someone else owns the salvage and is still working. Writing a terminal
        # state here would make THEIR _finalize_from_shards a silent no-op — it
        # returns early unless the state is "running" — discarding every shard
        # they were about to merge. Leave them alone; their finalize ends the job.
        return
    if claim:
        _finalize_from_shards(job_id)    # merges whatever subset arrived
        with _OPTIMIZE_LOCK:
            res = _OPTIMIZE.get("result")
            if res is not None and _OPTIMIZE.get("job_id") == job_id:
                # Shards that finished BEFORE the Stop carry cancelled=False, so
                # merge_shard_rows' any() derives False for a partial salvage. Mark
                # it here or the UI presents a part-searched plan as a finished one.
                res["cancelled"] = True
    with _OPTIMIZE_LOCK:
        if _OPTIMIZE["state"] == "running" and _OPTIMIZE["job_id"] == job_id:
            # Nothing had arrived, or the merge (just now, or on an earlier call
            # that latched shards_finalizing and was waiting on a watchdog poll
            # this cancel is about to kill) found no eligible winner. End either
            # way, and clear cloud_failed so no local run starts.
            _OPTIMIZE.update(state="failed", cancel=False, cloud_failed=False,
                             error="stopped: no usable result had come back yet, "
                                   "so the current plan is unchanged")


def _all_lines_schedule(setup, masters, ranks, published=None):
    """A schedule covering ALL active lines, built the SAME way `_plan` builds it
    (one pass, saved ranks replayed with expedite off, operator absences reserved)
    so both sides of the Optimize before/after are scored on the same domain.
    ``published`` (fixed plan): pass the published plan ONLY for the CURRENT side
    (the plan in force is the repaired one); a candidate is planned free.
    Returns (schedule, all_lines)."""
    all_lines = list(setup.target)
    ranked_config = replace(setup.config, expedite_window_min=0) if ranks else setup.config
    pr = PlanRun(so_lines=list(all_lines))
    run_forward(pr, ranked_config, masters, reserved=setup.unavailable_reserved,
                priority_rank=ranks, frozen=getattr(setup, "frozen", None) or None,
                published=published or None)
    return pr.schedule, all_lines


# How many days later an order must move (vs the plan that was on screen) before the
# Thursday note flags it. 1 = only flag moves of 2+ days. Reporting-only threshold.
_MOVE_LATER_THRESHOLD_DAYS = 1


def _expected_by_order(schedule):
    """Each order's expected completion DATE, keyed (so_no, item_code) — the ONE shared
    definition (optimizer.expected_completion), not a local copy of it."""
    return optimizer.expected_completion(schedule)


def _movers(exp_old, exp_new, threshold):
    """(key, days_later, new_date) for every order whose new expected date is more
    than ``threshold`` days later than before. Worst mover first."""
    out = []
    for k, nd in exp_new.items():
        od = exp_old.get(k)
        if od is not None and (nd - od).days > threshold:
            out.append((k, (nd - od).days, nd))
    out.sort(key=lambda m: m[1], reverse=True)
    return out


def _format_movers(movers):
    """One-line ' ⚠ N order(s) now finish later …' suffix; '' when nothing moved."""
    if not movers:
        return ""
    top = movers[:3]
    parts = [f"{k[0]}-{k[1]} +{d}d (→ {nd.strftime('%d-%b')})" for k, d, nd in top]
    more = f", +{len(movers) - 3} more" if len(movers) > 3 else ""
    return (f" ⚠ {len(movers)} order(s) now finish later than before: "
            + "; ".join(parts) + more + ".")


def _movement_note(new_ranks):
    """Compare the winning plan to the currently-applied one (both replayed on
    today's book) and summarize which orders now finish later. '' if none.
    Must be called BEFORE _optimize_apply() persists the new ranks."""
    config = _resolve_config(_load_plan_config())
    masters = _current_masters()
    setup = optimize_service.prepare_contest(
        book_store.load_active_orders(), book_store.load_actuals(), masters, config,
        absences=book_store.load_absences(),
        operator_table=book_store.load_operator_table(),
        frozen=book_store.load_frozen_ops(),
        machine_downtime=book_store.load_machine_downtime())
    prio = book_store.load_plan_priority()
    old_ranks = (prio or {}).get("ranks") or None
    old_sched, _ = _all_lines_schedule(setup, setup.masters, old_ranks,
                                       published=_published_rows(setup.config))
    # The plan the floor gets once applied (the repaired candidate, one definition).
    new_sched = _repaired_candidate(new_ranks or None, _candidate_config()).repaired
    movers = _movers(_expected_by_order(old_sched),
                     _expected_by_order(new_sched), _MOVE_LATER_THRESHOLD_DAYS)
    return _format_movers(movers)


def _candidate_config(overlap=None, flexible=None):
    """The saved plan config (UNRESOLVED, as stored) at a candidate's winning overlap
    and machine set: what Apply will write, and what every candidate is planned at."""
    config = _load_plan_config()
    if overlap is not None:
        config = replace(config, **{optimizer.knob_for(config)[0]: overlap})
    if flexible is not None:
        config = replace(config, flexible_machines=bool(flexible))
    return config


def _repaired_candidate(ranks, config, *, extra_orders=None, repair=True):
    """THE one definition of "the plan the floor gets if this result is applied"
    (fixed plan, final review 2026-10-06).

    Apply publishes the candidate's FREE plan (``free``), rebuilds the frozen set from
    that projection (``frozen``), and from then on every plan is a repair of it. So
    ``repaired`` is ``free`` published then repaired with that frozen set, exactly as
    the next ``_plan`` will build it. The Optimize panel's numbers, its delivery-date
    list and the Add New Orders "what moved" screen all read ``repaired``; Apply
    publishes ``rows``. Before this helper the panel scored the free plan, the date
    list repaired it with the OLD frozen set, and Apply never rebuilt the frozen set,
    so the three could disagree with each other and with the floor.

    ``config`` is the unresolved candidate config (``_candidate_config``).
    ``extra_orders``: Add New Orders draft lines joined in memory, the same join the
    search used. ``repair=False`` skips the repaired plan (Apply needs only the rows).
    On the retired engines there is no repair: ``repaired`` is ``free``."""
    from types import SimpleNamespace
    rconfig = _resolve_config(config)
    masters = _current_masters()
    actuals = book_store.load_actuals()
    orders = _with_extra_orders(book_store.load_active_orders(), extra_orders)
    setup = optimize_service.prepare_contest(
        orders, actuals, masters, rconfig, absences=book_store.load_absences(),
        operator_table=book_store.load_operator_table(),
        frozen=book_store.load_frozen_ops(),
        machine_downtime=book_store.load_machine_downtime())
    free, all_lines = _all_lines_schedule(setup, setup.masters, ranks or None)
    good = _good_by_step(actuals)
    # A half-finished job this plan moves to another machine pays its setup there
    # (Task 9 Part C): the rows remember where it was last worked.
    rows = freeze.mark_moved(freeze.schedule_projection(free), setup.frozen, good)
    frozen = freeze.compute_frozen_set(rows, setup.target, good, setup.masters)
    repaired = free
    if repair and getattr(setup.config, "scheduler", "classic") == "new":
        rsetup = replace(setup, frozen=frozen)
        repaired, _ = _all_lines_schedule(rsetup, rsetup.masters, ranks or None,
                                          published=rows)
    return SimpleNamespace(setup=setup, config=rconfig, free=free, rows=rows,
                           frozen=frozen, repaired=repaired, all_lines=all_lines)


def _expected_keyed(schedule) -> dict:
    """Per-order expected completion keyed "SO\x1fitem", ISO dates (JSON-safe)."""
    return {f"{so}{KEY_SEP}{item}": d.isoformat()
            for (so, item), d in _expected_by_order(schedule).items()}


def _schedule_metrics(schedule, all_lines, setup, config, *, with_distribution=True):
    """``optimizer.plan_metrics`` of one schedule plus its "expected" dates: the one
    shape every Optimize number is reported in."""
    metrics = optimizer.plan_metrics(
        schedule, all_lines, setup.config.plan_start_date,
        ceiling_days=getattr(config, "worst_ceiling_days", None),
        with_distribution=with_distribution,
        promise_slack_days=getattr(config, "committed_promise_slack_days", 3))
    # Per-order expected completion, keyed "SO\x1fitem" (JSON-safe: this dict is
    # stored verbatim as _OPTIMIZE["best"] and served by GET /optimize/status) --
    # the ONE shared definition (optimizer.expected_completion via
    # _expected_by_order), so the Add New Orders "what moved" screen
    # (_quote_movement) can never disagree with the Orders tab or the Gantt.
    metrics["expected"] = _expected_keyed(schedule)
    return metrics


def _candidate_metrics(cand, *, with_distribution=True):
    """Metrics of the plan the floor gets after Apply (``cand.repaired``)."""
    return _schedule_metrics(cand.repaired, cand.all_lines, cand.setup, cand.config,
                             with_distribution=with_distribution)


def _candidate_dates(ranks, overlap, flexible):
    """Delivery dates the floor would see if this result were applied: the candidate
    plan, published, then repaired exactly as every later plan will be (fixed plan,
    2026-10-06), so the list the admin approves is the plan the floor gets."""
    return _expected_keyed(_repaired_candidate(
        ranks, _candidate_config(overlap, flexible)).repaired)


def _metrics_for_ranks(ranks, overlap=None, flexible=None, *, with_distribution=True,
                       extra_orders=None):
    """Metrics of the FREE plan that replays ``ranks`` (no published plan held).
    Since the fixed plan (2026-10-06) no product surface reports this: the Optimize
    panel and the "what moved" screen read ``_repaired_candidate`` instead, because
    a free plan is not what the floor gets after Apply. Kept for the comparisons
    that genuinely want the free plan (tests measuring the repair against it).
    Returns None on any failure.

    ``extra_orders`` (2026-09-08, review round 2): the SAME in-memory join
    ``_start_optimize`` used to score ``ranks`` in the first place."""
    try:
        cand = _repaired_candidate(ranks, _candidate_config(overlap, flexible),
                                   extra_orders=extra_orders, repair=False)
        return _schedule_metrics(cand.free, cand.all_lines, cand.setup, cand.config,
                                 with_distribution=with_distribution)
    except Exception:  # noqa: BLE001 — a metrics recompute must never crash finalize
        return None


def _incumbent_metrics(*, with_distribution=False):
    """THE one measure of "the plan you have right now": the applied ranks (if any)
    replayed on TODAY'S book, over ALL active lines — the same domain the contest's
    ``best`` is scored on. Expedite off when ranks replay.

    Every "before" number the owner reads comes from here: the auto-note's "was N", the
    auto-apply gate, and (since 2026-08-07) the Optimize panel's "Now" column. The panel
    used to measure the book with NO optimized sequence at all, so once an optimization
    was applied it reported a plan the owner did not have — on Test9, 967 late-days /
    61.68 days against the note's 956 / 61.5 at the same instant. ``with_distribution``
    adds the panel's lateness bands."""
    config = _resolve_config(_load_plan_config())   # None -> today (IST) for the engine
    masters = _current_masters()
    actuals = book_store.load_actuals()
    orders = book_store.load_active_orders()
    absences = book_store.load_absences()
    setup = optimize_service.prepare_contest(orders, actuals, masters, config,
                                             absences=absences,
                                             operator_table=book_store.load_operator_table(),
                                             frozen=book_store.load_frozen_ops(),
                                             machine_downtime=book_store.load_machine_downtime())
    prio = book_store.load_plan_priority()
    ranks = (prio or {}).get("ranks") or None
    # The plan in force is the REPAIRED published plan (fixed plan, 2026-10-06).
    schedule, all_lines = _all_lines_schedule(setup, setup.masters, ranks,
                                              published=_published_rows(setup.config))
    metrics = optimizer.plan_metrics(
        schedule, all_lines, setup.config.plan_start_date,
        with_distribution=with_distribution,
        promise_slack_days=getattr(config, "committed_promise_slack_days", 3))
    # See _metrics_for_ranks — same "expected" field, same JSON-safe shape, same
    # shared definition, so the two sides of _quote_movement can never disagree.
    metrics["expected"] = {f"{so}{KEY_SEP}{item}": d.isoformat()
                           for (so, item), d in _expected_by_order(schedule).items()}
    return metrics


def _quote_movement(ranks, cand=None):
    """For a finished quote search (Add New Orders preponed path, 2026-09-08): what
    the book looks like before and after, for the result screen the director sees
    before deciding whether to accept.

    'Before' is the plan actually in force (``_incumbent_metrics``'s own definition,
    2026-08-07: never "the book with no optimization at all"), measured on the book
    as it stands TODAY — deliberately WITHOUT the draft orders. They are not real
    orders yet, so there is no "before" date for them to have; that is correct, not
    a gap. 'After' is the searched ``ranks`` replayed over the book PLUS the same
    draft lines the contest itself searched with (rebuilt here from the stored
    drafts via ``_new_order_extras``, the identical construction
    ``/new-orders/prepone`` used to build the ``extra_orders`` the contest scored).

    Review round 2 (2026-09-08) fix: without the draft lines, ``_metrics_for_ranks``
    silently dropped them, so a new order's achieved date came back blank AND the
    recomputed schedule for the EXISTING orders was replayed on a domain the
    contest never actually searched (their resource use, competing against an
    order that quietly wasn't there). Both sides must be measured on the domain
    each one actually represents, or the comparison is meaningless (2026-08-07).

    Both sides read their per-order dates from the "expected" field the two metrics
    functions already compute (``optimizer.expected_completion`` underneath), and
    the actual comparison is ``_movers`` — the same helper the Thursday auto-note
    uses — so this is never a second definition of "what moved". A brand-new
    order can never appear in ``moved`` by construction: ``_movers`` only reports
    keys present on BOTH sides, and a draft order has no "before" entry.

    Review round 3 (2026-09-08) fix: ``late_days_before``/``late_days_after`` are
    NOT the raw ``total_late_days`` field each metrics dict already carries —
    those sum over whatever domain that ONE side covers, and "after" covers
    existing + draft orders while "before" covers existing only, so a new order
    late against the date the director typed would add a term to "after" with
    no counterpart on "before" — reporting a jump in total late days even when
    NOT ONE existing order moved. Both totals here are restricted to the
    INTERSECTION of the two sides (the existing book), local to this function —
    ``_incumbent_metrics``'s own ``total_late_days`` is untouched, since the
    auto-note and the auto-apply gate both read it and expect the true
    whole-book figure. The new order's own on-time performance is not lost: it
    is exactly what its own "achieved" date (in ``after["expected"]``) is for."""
    inc = _incumbent_metrics()
    # Fixed plan (final review, 2026-10-06): "after" is the plan the floor gets once
    # this is accepted -- the candidate (drafts included) published then repaired,
    # `_repaired_candidate`, the same definition the Optimize panel uses. `cand` is
    # passed by `_finalize_optimize`, which has already built it.
    if cand is None:
        drafts = [r for r in book_store.load_new_order_drafts() if r.get("target_date")]
        # Let a genuine bug in _new_order_extras (e.g. a corrupted stored draft) raise
        # rather than silently fall back to a no-draft "after" — the caller
        # (_finalize_optimize) already guards this call and turns a real exception
        # into a visible "quote_movement: None" instead of a subtly wrong result.
        extra = (_new_order_extras(drafts, _current_masters(), _ist_today().isoformat(),
                                   must_finish=True)
                 if drafts else None)
        cand = _repaired_candidate(ranks or None, _candidate_config(),
                                   extra_orders=extra)
    after = {"expected": _expected_keyed(cand.repaired)}

    def _parse(expected):
        out = {}
        for k, v in (expected or {}).items():
            so, item = k.split(KEY_SEP, 1)
            out[(so, item)] = date.fromisoformat(v)
        return out

    exp_old = _parse(inc.get("expected"))
    exp_new = _parse(after.get("expected"))
    moved = [{"so_no": k[0], "item_code": k[1],
              "before": exp_old[k].isoformat(), "after": nd.isoformat(), "days": d}
             for k, d, nd in _movers(exp_old, exp_new, 0)]

    # The existing book's own delivery dates (SOLine.delivery_date, which
    # active_so_lines copies from Order.delivery_date verbatim), restricted to
    # orders present on both sides — a draft order is never in `exp_old`, so it
    # can never enter `common` or these totals.
    common = set(exp_old) & set(exp_new)
    existing = book_store.load_active_orders()
    due = {k: existing[k].delivery_date for k in common if k in existing}

    def _late_total(dates):
        total = 0
        for k, d in due.items():
            got = dates.get(k)
            if got is not None:
                total += max(0, (got - d).days)
        return total

    return {"moved": moved,
            "late_days_before": _late_total(exp_old),
            "late_days_after": _late_total(exp_new)}


def _auto_apply_result():
    """Called after an auto contest lands in state=done: apply iff strictly
    better than the incumbent; write the note either way."""
    with _OPTIMIZE_LOCK:
        res = _OPTIMIZE.get("result") or {}
        best = res.get("best")
    if not best:
        _auto_note_write("Auto-optimize found no plan. Kept the current plan.")
        return
    try:
        # `best` was scored on the book as it stood when this contest started
        # (its snapshot); `_incumbent_metrics()` below scores the incumbent
        # against TODAY's book. If production punched an actual mid-run, that's
        # a transiently mismatched comparison — the next scheduled run
        # re-compares against the fresh book and self-heals.
        inc = _incumbent_metrics()
    except Exception as e:  # noqa: BLE001
        _auto_note_write(f"Auto-optimize finished but could not compare: {e}")
        return
    stamp = _ist_now().strftime("%H:%M")
    worst_ok = best.get("max_late_days", 0) <= inc.get("max_late_days", 0)
    _slack = _resolve_config(_load_plan_config()).committed_promise_slack_days
    promise_ok = best.get("max_committed_slip", 0) <= max(_slack, inc.get("max_committed_slip", 0))
    if optimizer.score(best) < optimizer.score(inc) and worst_ok and promise_ok:
        try:
            move = _movement_note(res.get("ranks") or None)
        except Exception:  # noqa: BLE001 - the note is advisory; never block an apply
            move = ""
        meta = _optimize_apply()          # persists ranks + overlap + inputs_sig + book_sig
        ov = res.get("best_overlap"); cur = res.get("current_overlap")
        word = "chunks" if res.get("knob") == "flow_chunks" else "overlap"
        ov_txt = f", {word} {cur} → {ov}" if ov != cur else ""
        _auto_note_write(f"Plan auto-re-optimized {stamp}: "
                         f"{best['total_late_days']} late-days "
                         f"(was {inc['total_late_days']}){ov_txt}.{move}")
    elif not worst_ok:
        regress = best.get("max_late_days", 0) - inc.get("max_late_days", 0)
        _auto_note_write(f"Checked {stamp}: kept the current plan to protect the worst "
                         f"order — the best alternative would push it {regress}d later.")
    elif not promise_ok:
        regress = best.get("max_committed_slip", 0) - inc.get("max_committed_slip", 0)
        _auto_note_write(f"Checked {stamp}: kept the current plan to protect a committed "
                         f"promise — the best alternative would slip a committed order "
                         f"{regress}d more.")
    else:
        _auto_note_write(f"Checked {stamp}: current plan still best "
                         f"({inc['total_late_days']} late-days).")


def _optimize_apply(extra_orders=None):
    """Persist the last completed run: publish its plan, rebuild the frozen set from
    it, save its ranks and winning settings (fixed plan, 2026-10-06).

    ``extra_orders`` (an accepted earlier date, final review C1): the draft lines the
    search was run with. They are about to be added to the book, so the published
    plan must contain them at the machines and places the search chose; without them
    the published plan had a hole where they belong and existing orders sat in their
    slots.

    Order matters, and nothing is half applied: the committed-promise backstop and
    building the plan to publish both run before any write; the publish and its frozen
    set are the FIRST writes, and if either fails both are rolled back and this raises
    500 with ranks, settings and the queue untouched (the result stays on screen to
    retry)."""
    with _OPTIMIZE_LOCK:
        res = _OPTIMIZE.get("result")
        if _OPTIMIZE["state"] != "done" or not res:
            raise HTTPException(status_code=409,
                                detail="no completed optimization to apply")
        # Committed-promise backstop (owner rule: a committed order never slips past
        # promise+slack via re-optimize, on ANY apply path). The auto/Done path already
        # gates on this in _auto_apply_result; enforce it here too so the manual
        # "Apply this plan" button can't push a committed order past its promise.
        inc = _incumbent_metrics()
        best = res.get("best") or {}
        _slack = _resolve_config(_load_plan_config()).committed_promise_slack_days
        if best.get("max_committed_slip", 0) > max(_slack, inc.get("max_committed_slip", 0)):
            raise HTTPException(status_code=409, detail=(
                "This plan would push a committed order past its promised date "
                "(committed orders are capped at promised + "
                f"{_slack} days). "
                "Uncommit the affected order first, or apply a plan that keeps it within the cap."))
        # The winning overlap AND machine set (Settings sweep). The plan is published
        # at THESE settings, so the published plan is the plan approved.
        best_ov = res.get("best_overlap")
        best_flex = res.get("flexible_machines")
        cfg = _load_plan_config()
        knob = res.get("knob") or optimizer.knob_for(cfg)[0]
        target = cfg
        if best_ov is not None:
            target = replace(target, **{knob: best_ov})
        if best_flex is not None:
            target = replace(target, flexible_machines=bool(best_flex))
        # The plan to publish: the result's FREE plan (an Optimize result is free by
        # definition), plus the frozen set rebuilt from it, so the half-finished jobs
        # the search moved (a down machine) stay where it moved them.
        try:
            cand = _repaired_candidate(res["ranks"], target, extra_orders=extra_orders,
                                       repair=False)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=(
                f"Could not build the plan to apply ({e}). Nothing was changed."))
        _publish_with_frozen(cand.rows, cand.frozen, "the new plan", "press Apply again")
        meta = {"saved_at": _ist_now().isoformat(timespec="seconds"),
                "budget": res["budget"], "seed": res["seed"],
                "baseline": res["baseline"], "best": res["best"],
                "covered": len(res["ranks"]),
                "inputs_sig": res.get("inputs_sig"),
                "best_overlap": res.get("best_overlap"),
                "book_sig": _current_book_sig(),
                # The delivery dates this optimization was computed against, so a
                # later plan can flag "the dates moved, re-run the deep search".
                "dates": _delivery_dates()}
        book_store.save_plan_priority(res["ranks"], meta)
        # Unchanged winner -> no write, no churn.
        if target.to_dict() != cfg.to_dict():
            book_store.save_plan_config(json.dumps(target.to_dict()))
        # Clear the in-memory job so a later page refresh doesn't re-show the
        # "Apply" panel for a plan that's already applied.
        _OPTIMIZE.update(state="idle", result=None, best=None, baseline=None)
        # A full re-optimization treats every order equally, so arrival positions end here.
        book_store.clear_new_order_queue()
        _PLAN_CACHE["key"] = None
        return meta


def _optimize_clear():
    """"Go back to standard plan" (final review I6, owner ruling 2026-10-06): forget
    the applied job order AND republish the standard plan (no ranks, half-finished
    jobs held), then rebuild the frozen set from it. Under the fixed plan clearing
    the ranks alone changed almost nothing, since every job keeps its published
    machine and place in order. A deliberate admin action, behind a confirm that says jobs may
    move. Built before anything is written, and the publish (with its frozen set) is
    the first write: a failure changes nothing (the ranks and the Add New Orders
    arrival queue are forgotten only once the plan is saved; a whole-book publish ends
    the queue, as Apply does). Only an empty book publishes an empty plan; any other
    error is raised."""
    config = _load_plan_config()
    new = getattr(config, "scheduler", "classic") == "new"
    if new:
        try:
            cand = _repaired_candidate(None, config, repair=False)
        except optimize_service.NothingToOptimize:   # nothing to plan: an empty plan
            rows, frozen = [], []
        else:
            rows, frozen = cand.rows, cand.frozen
        _publish_with_frozen(rows, frozen, "the standard plan", "press the button again")
    book_store.clear_plan_priority()
    # A whole-book plan was just published, so the arrival positions end here, as on
    # Apply (A0 review I2).
    book_store.clear_new_order_queue()
    _PLAN_CACHE["key"] = None
    return {"cleared": True}


# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #
@app.post("/run")
def run(request: Request, req: Optional[RunRequest] = None):
    """Plan the order book. Admin may set the config (and persist it on an
    explicit Plan click); a user always plans with the admin's saved config, so
    everyone sees one consistent plan."""
    role = getattr(request.state, "role", auth.USER)
    sent = req.config if req else None
    persist = bool(req.persist) if req else False

    # The persist flag is the single switch: an admin's explicit Plan click
    # (persist=True) applies AND saves the submitted config; everything else — an
    # admin auto-load on page open, or any user — plans with the saved config
    # (defaults if none saved). So everyone sees one consistent, planner-set plan.
    if role == auth.ADMIN and persist:
        # MERGE the submitted fields over the currently-saved config, so knobs the
        # Settings form does NOT send keep their stored values instead of resetting to
        # code defaults. The form omits `scheduler` (deploy-level engine) and the
        # optimizer-owned `consolidation_window_days`/`flow_chunks`; a bare
        # from_dict(sent) would silently flip the live engine to the retired "classic"
        # and undo the optimizer's tuned consolidation window. (Overlap % is already
        # echoed by the form; merging is the general guard for the rest.)
        base = {}
        _raw_saved = book_store.load_plan_config()
        if _raw_saved:
            try:
                base = json.loads(_raw_saved)
            except Exception:  # noqa: BLE001 — a corrupt blob just means "no base"
                base = {}
        merged = {**base, **(sent or {})}
        try:
            config = Config.from_dict(merged)   # bad date/type raises here
            config.validate()
        except (ValueError, TypeError) as e:
            raise HTTPException(status_code=400, detail=f"invalid config: {e}")
        # Engine is a DEPLOY-level choice (DEFAULT_SCHEDULER), never a Settings field —
        # pin the authoritative one so a Save can never persist a stale/other engine
        # (and a store already corrupted with "classic" self-heals on the next Save).
        config.scheduler = _load_plan_config().scheduler
        book_store.save_plan_config(json.dumps(config.to_dict()))
    elif book_store.load_plan_config():
        config = _load_plan_config()   # a saved plan exists → everyone sees it
    elif sent is not None and role == auth.ADMIN:
        # No saved plan yet → honor the ADMIN caller's config (the web UI defaults,
        # e.g. operator logic / downtime ON), falling back to defaults if it's invalid.
        # Admin-only since 2026-08-09: a user's browser also posts a config on every
        # re-plan (Daily Entry save, Done), read from Settings form fields that are
        # CSS-hidden for that role and therefore NEVER refreshed from the server
        # (_plan's applyConfig runs for admins only). With no config saved yet that
        # stale DOM steered the plan, so the two portals could show two different
        # schedules. The user role must never be able to shape a plan.
        config = Config.from_dict(sent)
        try:
            config.validate()
        except ValueError:
            config = Config()
    else:
        config = _load_plan_config()   # engine defaults
    return _plan(config)


@app.post("/rerun")
def rerun(request: Request, req: Optional[RunRequest] = None):
    return run(request, req)  # unified — Run and Rerun are the same action now


@app.get("/orders")
def orders():
    return {"orders": _orders_table()}


@app.post("/orders/delete")
def delete_orders(req: DeleteRequest, request: Request):
    """Permanently delete the given orders — each a (SO number, item code) pair —
    plus their actuals. Admin only, guarded by re-entering the admin password."""
    require_admin(request)
    require_password(request, req.password)
    pairs = [(o[0], o[1]) for o in req.orders if len(o) == 2]
    n = book_store.delete_orders(pairs)
    return {"deleted": n}


@app.post("/orders/clear")
def clear_orders(req: ClearRequest, request: Request):
    """Permanently delete ALL orders + actuals (masters are kept). Admin only, and
    guarded by re-entering the admin password."""
    require_admin(request)
    require_password(request, req.password)
    book_store.delete_all()
    return {"cleared": True}


@app.post("/orders/commit")
def commit_orders_ep(req: CommitRequest, request: Request):
    """Lock the given orders into the committed lane: each order's current
    expected completion (from a fresh plan) becomes its locked promise. Admin
    only. 404 while the lanes are hidden (COMMITMENT_FEATURE_ENABLED)."""
    _require_commitment_feature()
    require_admin(request)
    _commit_orders([(o[0], o[1]) for o in req.orders if len(o) == 2])
    return {"committed": len(req.orders)}


@app.post("/orders/uncommit")
def uncommit_orders_ep(req: CommitRequest, request: Request):
    """Release the given orders back to the open lane (clears their promise).
    Admin only. 404 while the lanes are hidden (COMMITMENT_FEATURE_ENABLED)."""
    _require_commitment_feature()
    require_admin(request)
    for o in req.orders:
        if len(o) == 2:
            book_store.clear_commitment(o[0], o[1])
    return {"uncommitted": len(req.orders)}


@app.post("/orders/complete")
def complete_order_ep(req: CompleteRequest, request: Request):
    """Mark one SO+item complete (archive it) with ONLY the (SO No, item code) — NO
    operator and no production punch (owner rule, 2026-07-28): closing out an order is
    not a production entry, so it shouldn't demand the operator the Capture-Actuals form
    requires. Available to both roles, like Capture Actuals. The production records
    (actuals) are left untouched, so reports/efficiency still count them. 404 if the
    (SO No, item code) isn't an active order."""
    if not book_store.complete_order(req.so_no, req.item_code, on=_ist_today()):
        raise HTTPException(status_code=404,
                            detail=f"no active order {req.so_no} / {req.item_code} to complete")
    return {"completed": True}


@app.get("/absences")
def get_absences():
    """Operator absences on file, any logged-in role (read-only view feeds the
    Task 16 UI dropdown/list). `orphans` flags absences whose operator name is
    no longer in the current masters — informational, also surfaced in the
    validation report as ABSENT_OPERATOR_UNKNOWN."""
    masters = _current_masters()
    absences = book_store.load_absences()
    return {"absences": absences,
            "orphans": _absence_orphans(masters, absences=absences),
            "operators": sorted({o.name for o in masters.operators})}


@app.post("/absences")
def create_absence(req: AbsenceRequest, request: Request):
    """Record an operator absence window. Admin only. Dates must parse
    (YYYY-MM-DD); a reversed range is accepted and normalized (swapped) rather
    than rejected. The operator must be a name in the current masters."""
    require_admin(request)
    try:
        d_from = date.fromisoformat(req.from_date)
        d_to = date.fromisoformat(req.to_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="dates must be YYYY-MM-DD")
    if d_to < d_from:
        d_from, d_to = d_to, d_from
    names = {o.name for o in _current_masters().operators}
    if req.operator not in names:
        raise HTTPException(status_code=400,
                            detail=f"unknown operator '{req.operator}'")
    saved = book_store.save_absence({"operator": req.operator,
                                     "from_date": d_from.isoformat(),
                                     "to_date": d_to.isoformat()})
    return {"absence": saved}


@app.delete("/absences/{absence_id}")
def delete_absence_ep(absence_id: str, request: Request):
    """Remove an absence entry. Admin only."""
    require_admin(request)
    if not book_store.delete_absence(absence_id):
        raise HTTPException(status_code=404, detail="absence not found")
    return {"deleted": True}


@app.get("/machine-downtime")
def get_machine_downtime():
    """Machine maintenance breaks on file, any logged-in role (the list is
    read-only for the user role; the add/remove controls are admin-only).
    `machines` is the CNC/VMC picker list; `orphans` flags breaks whose machine is
    no longer in the Machine master — also surfaced in the validation report as
    MACHINE_DOWNTIME_UNKNOWN."""
    masters = _current_masters()
    downtime = book_store.load_machine_downtime()
    return {"downtime": downtime,
            "orphans": _machine_downtime_orphans(masters, downtime=downtime),
            "machines": _machining_machine_options(masters)}


@app.post("/machine-downtime")
def create_machine_downtime(req: MachineDowntimeRequest, request: Request):
    """Mark a machine out of service for a date range. Admin only. Dates must parse
    (YYYY-MM-DD); a reversed range is accepted and normalized (swapped) rather than
    rejected. The machine must exist in the current Machine master.

    Deliberately validates EXISTENCE, not kind: the engine honours downtime on any
    machine and only the picker is filtered to CNC/VMC, so widening the picker later
    needs no change here. No optimize trigger (same rule as absences): the published
    plan WAITS for the break, and `_plan` raises the "Optimize recommended" banner
    for a break entered after publishing (fixed plan, 2026-10-06)."""
    require_admin(request)
    try:
        d_from = date.fromisoformat(req.from_date)
        d_to = date.fromisoformat(req.to_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="dates must be YYYY-MM-DD")
    if d_to < d_from:
        d_from, d_to = d_to, d_from
    # Bound the span. A machine out for more than a year is not "on maintenance" —
    # it should leave the Machine master. The cap also protects the engine: several
    # places walk a break day by day, so an absurd stored to_date (a fat-fingered
    # 9999-12-31) would mean millions of iterations per row on every plan. Validate
    # where the input enters rather than hardening every consumer.
    if (d_to - d_from).days > 366:
        raise HTTPException(
            status_code=400,
            detail="a maintenance break cannot be longer than a year. If a machine "
                   "is out for longer, remove it from the Machine master instead")
    machine = req.machine.strip()
    if machine not in _current_masters().machines:
        raise HTTPException(status_code=400,
                            detail=f"unknown machine '{machine}'")
    saved = book_store.save_machine_downtime({
        "machine": machine, "from_date": d_from.isoformat(),
        "to_date": d_to.isoformat(), "reason": req.reason.strip()})
    return {"downtime": saved}


@app.delete("/machine-downtime/{downtime_id}")
def delete_machine_downtime_ep(downtime_id: str, request: Request):
    """Remove a maintenance break. Admin only."""
    require_admin(request)
    if not book_store.delete_machine_downtime(downtime_id):
        raise HTTPException(status_code=404, detail="maintenance break not found")
    return {"deleted": True}


# --------------------------------------------------------------------------- #
# Add New Orders: typed draft lines + a read-only quote against the plan in
# force (2026-09-08 spec, Task 10). Nothing here writes to the order book or
# the optimize queue, and nothing here starts an optimization: quoting a new
# order must be safe to click as many times as the director likes.
# --------------------------------------------------------------------------- #
def _quote_item_options(masters):
    """Every item that can actually be scheduled, for the entry form's dropdown."""
    return [{"item_code": code, "item_name": routing.description}
            for code, routing in sorted(masters.routings.items())]


def _draft_quote_lines(drafts, masters):
    """Stored draft rows -> QuoteLine list (item name filled in from the master)."""
    from engine.quote import QuoteLine
    out = []
    for row in drafts:
        code = row.get("item_code", "")
        routing = masters.routings.get(code)
        out.append(QuoteLine(
            so_no=row.get("so_no", ""), item_code=code,
            item_name=routing.description if routing else row.get("item_name", ""),
            qty=float(row.get("qty") or 0),
            target_date=(date.fromisoformat(row["target_date"])
                        if row.get("target_date") else None)))
    return out


@app.get("/new-orders/drafts")
def new_order_drafts(request: Request):
    """The director's typed-but-not-added lines, plus the item dropdown they can
    pick from. Admin only (Add New Orders is a planning tool, not a floor view)."""
    require_admin(request)
    masters = _current_masters()
    drafts = book_store.load_new_order_drafts()
    for row in drafts:
        routing = masters.routings.get(row.get("item_code", ""))
        row["item_name"] = routing.description if routing else ""
    return {"drafts": drafts, "items": _quote_item_options(masters),
            "queued": book_store.load_new_order_queue(),
            # Pre-filled in a new line's SO box: the floor types only the digits.
            "so_prefix": orderbook.so_prefix(_ist_today())}


@app.put("/new-orders/drafts")
def save_new_order_drafts_ep(req: DraftsRequest, request: Request):
    """Replace the whole draft list. Every line is validated the same way the
    server would validate it if it were added for real (same message either
    way), so a director never sees a line accepted here and refused later."""
    require_admin(request)
    masters = _current_masters()
    active = book_store.load_active_orders()
    completed = book_store.load_completed_orders()
    rows = []
    today = _ist_today()
    for line in req.drafts:
        # A bare number is completed to this financial year's prefix before it is
        # checked, so "228" and "26-27SO228" are the same order (owner, 2026-10-07).
        so_no = orderbook.normalize_so_no(line.so_no, today)
        err = orderbook.validate_new_order_line(so_no, line.item_code, line.qty,
                                                active, completed, masters)
        if err:
            raise HTTPException(status_code=400, detail=err)
        rows.append({"so_no": so_no, "item_code": line.item_code.strip(),
                     "qty": int(line.qty)})
    seen = set()
    for row in rows:
        key = (row["so_no"].lower(), row["item_code"].lower())
        if key in seen:
            raise HTTPException(
                status_code=400,
                detail=f"{row['so_no']} / {row['item_code']} is entered twice.")
        seen.add(key)
    book_store.save_new_order_drafts(rows)
    return {"drafts": rows}


def _quote_refusal_reason(res) -> str:
    """A plain-English reason the quote could not be confirmed, or "" when it
    was (2026-09-11 review: a refusal caused by `structural_violations` alone
    left `moved` empty, and the caller only ever read `moved`'s COUNT — not
    just uninformative, an outright wrong "0 existing order(s) moved" with no
    reason at all). `res.verified` is `not moved and not violations` by
    construction, so at least one is non-empty on every refusal; the `else`
    branch below is unreachable today and exists only so a refusal can never
    again come back silent if that invariant ever changes."""
    if res.verified:
        return ""
    parts = []
    if res.moved:
        parts.append(f"{len(res.moved)} existing order(s) would move")
    if res.violations:
        parts.append("; ".join(res.violations))
    return " and ".join(parts) if parts else (
        "the quote could not be confirmed against the plan in force")


@app.post("/new-orders/quote")
def new_order_quote(request: Request):
    """Quote each draft line's completion date against the plan already in
    force. Read-only: nothing is saved to the order book or the queue, and no
    optimization is started, so this is safe to press as many times as needed
    while a director is still typing."""
    require_admin(request)
    from engine import quote as quote_mod
    drafts = book_store.load_new_order_drafts()
    if not drafts:
        raise HTTPException(status_code=400, detail="There are no new orders to quote.")
    config = _load_plan_config()
    _plan(config)                                  # ensures the artifacts are fresh
    art = _PLAN_CACHE.get("artifacts") or {}
    plan_run = art.get("plan_run")
    if plan_run is None:
        raise HTTPException(status_code=503,
                            detail="The plan is not available right now. Try again.")
    masters = art.get("masters") or _current_masters()
    cfg = art.get("config") or _resolve_config(config)
    existing_expected = optimizer.expected_completion(plan_run.schedule)
    res = quote_mod.quote(plan_run.schedule, existing_expected,
                          _draft_quote_lines(drafts, masters), cfg, masters,
                          reserved=_current_reservations())
    return {
        "lines": [{**row,
                   "completion": row["completion"].isoformat() if row["completion"] else None,
                   "target_date": row["target_date"].isoformat() if row["target_date"] else None}
                  for row in res.lines],
        "moved": [{**m, "before": m["before"].isoformat(), "after": m["after"].isoformat()}
                  for m in res.moved],
        "violations": res.violations,
        "reason": _quote_refusal_reason(res),
        "verified": res.verified,
        "existing_count": res.existing_count,
        "stamp": _plan_fingerprint(config),
    }


@app.post("/new-orders/add")
def add_new_orders(req: AddNewOrdersRequest, request: Request):
    """Save the quoted draft lines into the order book, with the quoted
    completion date as each order's SO delivery date, and queue them behind
    the book that was already there (see `_split_queue`). Admin only.

    The stamp names the plan the quote was computed against
    (`_plan_fingerprint`, the same value `/new-orders/quote` returns). If the
    plan has moved since then — someone else planned, punched an actual, or
    changed a setting — the quoted date may no longer be true, so this refuses
    rather than silently saving a stale one; the director re-quotes."""
    require_admin(request)
    from engine import quote as quote_mod
    config = _load_plan_config()
    if req.stamp != _plan_fingerprint(config):
        raise HTTPException(
            status_code=409,
            detail=("The plan has changed since this quote. "
                    "Press Finish and Optimize again to get a fresh date."))
    drafts = book_store.load_new_order_drafts()
    if not drafts:
        raise HTTPException(status_code=400, detail="There are no new orders to add.")

    _plan(config)                                  # ensures the artifacts are fresh
    art = _PLAN_CACHE.get("artifacts") or {}
    plan_run = art.get("plan_run")
    if plan_run is None:
        raise HTTPException(status_code=503,
                            detail="The plan is not available right now. Try again.")
    masters = art.get("masters") or _current_masters()
    cfg = art.get("config") or _resolve_config(config)
    res = quote_mod.quote(plan_run.schedule,
                          optimizer.expected_completion(plan_run.schedule),
                          _draft_quote_lines(drafts, masters), cfg, masters,
                          reserved=_current_reservations())
    if not res.verified:
        raise HTTPException(
            status_code=409,
            detail=f"The quote could not be confirmed: {_quote_refusal_reason(res)}. "
                   "Press Finish and Optimize again.")
    bad = [r for r in res.lines if r["completion"] is None]
    if bad:
        raise HTTPException(status_code=400, detail=bad[0]["error"])

    today = _ist_today().isoformat()
    orders = [Order(so_no=r["so_no"], item_code=r["item_code"],
                    item_name=r["item_name"], ordered_qty=float(r["qty"]),
                    delivery_date=r["completion"], first_seen=today)
              for r in res.lines]
    return _save_accept(config, res, orders)


def _save_accept(config, res, orders) -> dict:
    """Save one accept: queue its arrival group (in the winning order,
    ``res.order``), then the orders, then clear the drafts and the plan cache,
    then pin the new lines into the published plan. Shared by
    ``/new-orders/add`` and ``/new-orders/later``, so both save an accept the
    one way. Returns the response body (``added``, ``orders``, ``warning``)."""
    # Appended as ONE ARRIVAL GROUP, ordered by the WINNING arrangement
    # (`res.order`) rather than draft order (2026-09-08 review finding 2,
    # corrected 2026-09-11): a group is the unit `_plan`'s stage 2 replans
    # POOLED, so lines accepted together (this whole accept) stay together
    # and Rule 1 clubs same-item lines within it exactly as this quote just
    # did — a group planned one line at a time could never reproduce a
    # multi-line quote (Rule 1 would never see the lines together to club
    # them). The group as a whole still chains behind every earlier accept.
    by_key = {(o.so_no, o.item_code) for o in orders}
    new_group = [list(k) for k in res.order if tuple(k) in by_key]
    # Queue BEFORE orders (2026-09-11 review, Minor): a crash between the two
    # writes used to leave these orders in the book but unqueued — free to be
    # clubbed and re-sequenced with everything else on the very next plan,
    # which is exactly the move this whole feature exists to prevent. Queued
    # first, a crash instead leaves keys in the queue that name no order yet;
    # `_split_queue` already drops any queued key that does not match an
    # active line, harmlessly, by construction (the same way it drops a
    # deleted or completed order's key).
    book_store.save_new_order_queue(
        list(book_store.load_new_order_queue()) + [new_group])
    book_store.add_orders(orders)
    book_store.save_new_order_drafts([])
    _PLAN_CACHE["key"] = None      # the book changed; never serve the old response
    # Fixed plan (D9): the new lines keep the machine and place their quote gave them.
    # Planned now (stage 2, around the existing plan), then APPENDED to the published
    # plan; existing rows are untouched. Deliberately `save_last_applied_schedule`,
    # not `_publish`: `_publish` would also re-stamp the known machine breaks and so
    # hide the banner for a break entered before this accept.
    # The order is already saved, so a pinning failure must not fail the request, but
    # it must never be silent either (2026-08-09 rule): unpinned, the new order would
    # be planned free on every repair and could drift from its quote.
    warning = None
    try:
        _pin_new_orders(config, orders)
    except Exception as e:  # noqa: BLE001 — saved order; report, do not raise
        sos = ", ".join(sorted({o.so_no for o in orders}))
        warning = (f"New order(s) {sos} were saved, but their machines could not be "
                   f"fixed in the plan: {e}. Press Optimize to plan them.")
        _auto_note_write(warning)
    out = {"added": len(orders),
           "orders": [{"so_no": o.so_no, "item_code": o.item_code,
                       "delivery_date": o.delivery_date.isoformat(),
                       # Only a held order carries the key, so the plain add's
                       # answer is exactly what it always was.
                       **({"start_from": o.start_from.isoformat()}
                          if o.start_from else {})}
                      for o in orders]}
    if warning:
        out["warning"] = warning
    return out


def _pin_new_orders(config, orders) -> None:
    """Append the just-added orders' planned steps (stage 2, around the existing
    plan, exactly as quoted) to the published plan (fixed plan, D9). Existing rows
    are untouched. Raises on any failure; the caller reports it."""
    _plan(config)
    sched = (_PLAN_CACHE.get("artifacts") or {}).get("plan_run").schedule
    new_keys = {(o.so_no, o.item_code) for o in orders}
    add = [r for r in freeze.schedule_projection(sched)
           if any((so, r["item_code"]) in new_keys for so in r["so_refs"])]
    if add:
        # Read-modify-write under the publish lock, so a publish cannot land between
        # the read and the write and be overwritten (or overwrite these lines).
        with _PUBLISH_LOCK:
            existing = book_store.load_last_applied_schedule()
            # A repair places jobs in the published plan's own placement order. Stage
            # 2 numbers its placements from 0 again, so the new lines go AFTER every
            # published job, exactly as stage 2 planned them: behind the book.
            base = 1 + max((r.get("placed") for r in existing
                            if isinstance(r.get("placed"), int)), default=-1)
            for r in add:
                if isinstance(r.get("placed"), int):
                    r["placed"] = base + r["placed"]
            book_store.save_last_applied_schedule(existing + add)
        _PLAN_CACHE["key"] = None


# --------------------------------------------------------------------------- #
# "Customer wants it later" (2026-11-29 spec): the director picks a LATER date
# per draft line. The line gets a fixed start-from date (the latest day it can
# start and still finish LATER_MARGIN_DAYS before that date) and is added at
# once, planned against the plan in force exactly like a plain add, so no
# existing order can move.
# --------------------------------------------------------------------------- #
def _quote_inputs(config):
    """The plan in force, its masters and its resolved config, as the quote and
    the add path read them (503 when the plan is not available)."""
    _plan(config)                                  # ensures the artifacts are fresh
    art = _PLAN_CACHE.get("artifacts") or {}
    plan_run = art.get("plan_run")
    if plan_run is None:
        raise HTTPException(status_code=503,
                            detail="The plan is not available right now. Try again.")
    masters = art.get("masters") or _current_masters()
    cfg = art.get("config") or _resolve_config(config)
    return plan_run, masters, cfg


# Process-memory cache of the later path's computations (final review finding 4:
# the 10-line preview and the add each took ~60 s). A preview's result is reused
# by the add that follows it. Keyed on the stamp (`_plan_fingerprint`: every plan
# input), the drafts and the effective wanted dates, so a hit is the SAME
# deterministic function of the SAME inputs; anything else is a miss and is
# computed exactly as before. Bounded to the last few entries.
_LATER_CACHE: OrderedDict = OrderedDict()
_LATER_CACHE_MAX = 4
_LATER_CACHE_LOCK = threading.Lock()


def _later_cache_get(key):
    with _LATER_CACHE_LOCK:
        if key in _LATER_CACHE:
            _LATER_CACHE.move_to_end(key)
            return _LATER_CACHE[key]
    return None


def _later_cache_put(key, value):
    with _LATER_CACHE_LOCK:
        _LATER_CACHE[key] = value
        _LATER_CACHE.move_to_end(key)
        while len(_LATER_CACHE) > _LATER_CACHE_MAX:
            _LATER_CACHE.popitem(last=False)


def _quoted_completions(config, drafts, stamp=None) -> dict:
    """(so_no, item_code) -> the plain quote's completion date (None when the line
    cannot be scheduled), the same number Finish and Optimize shows. Cached on
    (stamp, drafts) when a stamp is given."""
    from engine import quote as quote_mod
    ck = None
    if stamp is not None:
        ck = ("quoted", stamp, json.dumps(drafts, sort_keys=True, default=str))
        hit = _later_cache_get(ck)
        if hit is not None:
            return hit
    plan_run, masters, cfg = _quote_inputs(config)
    res = quote_mod.quote(plan_run.schedule,
                          optimizer.expected_completion(plan_run.schedule),
                          _draft_quote_lines(drafts, masters), cfg, masters,
                          reserved=_current_reservations())
    out = {(r["so_no"], r["item_code"]): r["completion"] for r in res.lines}
    if ck is not None:
        _later_cache_put(ck, out)
    return out


_LATER_NOTHING_WANTED = "Pick a later date for at least one line."


def _iso(d):
    return d.isoformat() if d else None


@app.post("/new-orders/later")
def later_new_orders(req: LaterRequest, request: Request):
    """Preview (``add=false``, writes nothing) or add (``add=true``) the draft
    lines with the later delivery dates the customer asked for. Admin only.
    Refused with 409 when the plan has moved since the quote (same stamp rule as
    ``/new-orders/add``), 400 on a missing, unreadable or earlier-than-quoted date."""
    require_admin(request)
    from engine import quote as quote_mod
    config = _load_plan_config()
    if req.stamp != _plan_fingerprint(config):
        raise HTTPException(
            status_code=409,
            detail=("The plan has changed since this quote. "
                    "Press Finish and Optimize again to get a fresh date."))
    drafts = book_store.load_new_order_drafts()
    if not drafts:
        raise HTTPException(status_code=400, detail="There are no new orders.")
    if not req.dates:
        raise HTTPException(status_code=400, detail=_LATER_NOTHING_WANTED)
    names = {(r["so_no"], r["item_code"]) for r in drafts}
    wanted = {}
    for k, text in req.dates.items():
        so_no, _, item_code = k.partition(KEY_SEP)
        if (so_no, item_code) not in names:
            raise HTTPException(status_code=400,
                                detail=f"{so_no or k} is not one of the new orders.")
        try:
            wanted[(so_no, item_code)] = date.fromisoformat((text or "").strip())
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=f"Give {so_no} the date the customer wants (DD-MM-YYYY).")

    quoted = _quoted_completions(config, drafts, stamp=req.stamp)
    for (so_no, item_code), d in list(wanted.items()):
        done = quoted.get((so_no, item_code))
        if done is None:
            raise HTTPException(
                status_code=400,
                detail=f"{so_no} / {item_code} cannot be scheduled, so it cannot be held.")
        if d < done:
            raise HTTPException(
                status_code=400,
                detail=(f"{so_no} can be ready on {done:%d-%m-%Y} at the earliest. "
                        f"For a date before that, use \"I need one earlier\"."))
        if d == done:
            # Left at its quoted date: not wanted later. Spec 6.3: it is re-planned
            # with the others held back and its new finish becomes its delivery date.
            del wanted[(so_no, item_code)]
    if not wanted:
        raise HTTPException(status_code=400, detail=_LATER_NOTHING_WANTED)

    ck = ("later", req.stamp, json.dumps(drafts, sort_keys=True, default=str),
          tuple(sorted((k[0], k[1], d.isoformat()) for k, d in wanted.items())))
    res = _later_cache_get(ck)
    if res is None:
        plan_run, masters, cfg = _quote_inputs(config)
        res = quote_mod.quote_later(plan_run.schedule,
                                    optimizer.expected_completion(plan_run.schedule),
                                    _draft_quote_lines(drafts, masters), wanted, cfg,
                                    masters, reserved=_current_reservations())
        _later_cache_put(ck, res)
    out = {
        "verified": res.verified,
        "lines": [{"so_no": r["so_no"], "item_code": r["item_code"],
                   "item_name": r["item_name"], "qty": r["qty"],
                   "completion": _iso(r["completion"]),
                   "start_from": _iso(r["start_from"]),
                   "delivery_date": _iso(r["delivery_date"]),
                   "meets": bool(r["meets"])} for r in res.lines],
        "existing_count": res.existing_count,
        "stamp": _plan_fingerprint(config),
    }
    if not req.add:
        return out
    if not res.verified:
        raise HTTPException(
            status_code=409,
            detail=f"The quote could not be confirmed: {_quote_refusal_reason(res)}. "
                   "Press Finish and Optimize again.")
    bad = [r for r in res.lines if r["completion"] is None]
    if bad:
        raise HTTPException(status_code=400, detail=bad[0]["error"])
    today = _ist_today().isoformat()
    # A line the customer wants later keeps the typed date as its delivery date even
    # when it cannot be met (the screen shows it red); its start-from date is fixed.
    orders = [Order(so_no=r["so_no"], item_code=r["item_code"],
                    item_name=r["item_name"], ordered_qty=float(r["qty"]),
                    delivery_date=r["delivery_date"], first_seen=today,
                    start_from=r["start_from"])
              for r in res.lines]
    # The stamp again, immediately before anything is written: a plan that moved
    # while this request computed (or while the cached preview sat) would make the
    # computed dates untrue. Nothing has been written yet.
    if _plan_fingerprint(config) != req.stamp:
        raise HTTPException(
            status_code=409,
            detail=("The plan has changed since this quote. "
                    "Press Finish and Optimize again to get a fresh date."))
    return {**out, **_save_accept(config, res, orders)}


# --------------------------------------------------------------------------- #
# Add New Orders, Task 13: the preponed path. The quote above never moves an
# existing order — this is the escape hatch for when the quoted date is too
# late: drop the freeze, re-optimize the WHOLE book with the new orders
# carrying the dates the director typed, and show him every existing order
# that moved before he decides whether to keep it.
# --------------------------------------------------------------------------- #
def _new_order_extras(drafts, masters, today, must_finish=False):
    """Draft rows (with a typed ``target_date``) as ``Order`` objects, the same
    shape ``_start_optimize``'s ``extra_orders`` and ``accept_prepone`` both need.
    The typed date becomes the order's SO delivery date — never a date the search
    achieves.

    ``must_finish=True`` (the SEARCH, 2026-10-27, director's complaint: he typed 25
    Oct and got 27 Oct) also makes the typed date a must-finish date: the search
    weighs every day past it above everything else in the book, so whenever the
    shop can make the date at all, the plan it hands back makes it, moving
    existing orders if it has to. Never set on the orders accept STORES: once in
    the book the order is judged like any other."""
    return [Order(so_no=r["so_no"], item_code=r["item_code"],
                  item_name=(masters.routings[r["item_code"]].description
                            if r["item_code"] in masters.routings else ""),
                  ordered_qty=float(r["qty"]),
                  delivery_date=date.fromisoformat(r["target_date"]),
                  first_seen=today,
                  must_finish_by=(date.fromisoformat(r["target_date"])
                                  if must_finish else None))
            for r in drafts]


@app.post("/new-orders/prepone")
def prepone_new_orders(req: PreponeRequest, request: Request):
    """Drop the freeze: re-optimize the whole book with the new orders carrying the
    dates the director typed. Existing orders may move; that is the point, and the
    result screen (``GET /optimize/status``'s ``quote_movement``) reports every one
    that does, worst first."""
    require_admin(request)
    # One search at a time. Checked BEFORE anything else so a caller who has not
    # even typed a draft yet still gets a clear 409 rather than a "no new orders"
    # 400 that hides the real reason the search cannot start.
    with _OPTIMIZE_LOCK:
        if _OPTIMIZE["state"] == "running":
            raise HTTPException(
                status_code=409,
                detail="An optimization is already running. Wait for it to finish, "
                       "or stop it, before searching a preponed date.")
    drafts = book_store.load_new_order_drafts()
    if not drafts:
        raise HTTPException(status_code=400, detail="There are no new orders.")
    masters = _current_masters()
    for row in drafts:
        target = req.targets.get(row["so_no"] + KEY_SEP + row["item_code"])
        if not target:
            raise HTTPException(
                status_code=400,
                detail=f"Give {row['so_no']} a date, or accept the quoted one.")
        try:
            date.fromisoformat(target)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"{target} is not a date.")
        row["target_date"] = target
    # Earlier only: a date after the quoted one is "Customer wants it later", which
    # holds the order back instead of re-optimizing the whole book (2026-11-29).
    # Compared with the quote as Finish and Optimize showed it (the stored drafts).
    quoted = _quoted_completions(_load_plan_config(), book_store.load_new_order_drafts())
    for row in drafts:
        done = quoted.get((row["so_no"], row["item_code"]))
        if done is not None and date.fromisoformat(row["target_date"]) > done:
            raise HTTPException(
                status_code=400,
                detail=(f"{row['so_no']} is already quoted for {done:%d-%m-%Y}. "
                        "Use \"Customer wants it later\" for a date after the quoted one."))
    book_store.save_new_order_drafts(drafts)

    extra = _new_order_extras(drafts, masters, _ist_today().isoformat(),
                              must_finish=True)
    # background=True: this is the same deep search "Start deep search" runs, just
    # seeded with the draft lines. _start_optimize's own running-check (inside the
    # lock) closes the race between the check above and this call.
    _start_optimize(_OPT_BUDGETS["deep"], "deep search (new orders)",
                    extra_orders=extra)
    return {"started": True}


@app.post("/new-orders/prepone/accept")
def accept_prepone(request: Request):
    """Put the plan that was just searched into force, THEN save the new orders
    with the dates the director typed (never the date the search achieved — see
    ``_new_order_extras``). Refuses if there is no finished quote-kind search to
    accept, so the ordinary Apply button's contest can never be adopted here by
    mistake, and a quote's own numbers can never be applied twice.

    Apply runs BEFORE any write, on purpose (2026-09-08 review, Finding 1,
    critical): ``_optimize_apply()`` carries its own hard guard — the
    committed-promise backstop — that can still refuse a plan that scored well
    in the contest. If the order had already been added and the drafts already
    cleared by the time that guard fires, the director would be left with the
    new order permanently in the book, no plan priority protecting it, no queue
    protection, and no drafts left to even retry with — a dead end fixable only
    by a direct database correction. Applying first means a refusal here
    changes nothing at all: the director can simply try again."""
    require_admin(request)
    drafts = book_store.load_new_order_drafts()
    if not drafts:
        raise HTTPException(status_code=400, detail="There are no new orders to add.")
    with _OPTIMIZE_LOCK:
        ready = (_OPTIMIZE.get("kind") == "quote" and _OPTIMIZE.get("state") == "done"
                and bool(_OPTIMIZE.get("result")))
    if not ready:
        raise HTTPException(status_code=409,
                            detail="There is no finished search to accept. "
                                   "Press \"Search a preponed date\" first.")
    missing = [r["so_no"] for r in drafts if not r.get("target_date")]
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"{missing[0]} has no typed date yet. Search a preponed date first.")

    masters = _current_masters()
    orders = _new_order_extras(drafts, masters, _ist_today().isoformat())
    # The numbers the director was just shown come from the searched plan, so
    # accepting must adopt it — never leave the book planned by an older
    # sequence while claiming these dates. Called BEFORE any write: if its own
    # committed-promise backstop raises, nothing below has happened yet.
    _optimize_apply(extra_orders=orders)
    book_store.add_orders(orders)
    book_store.save_new_order_drafts([])
    # No queue: after a full re-optimization every order is equal by definition
    # (unlike the quick quote's `/new-orders/add`, which queues behind the book
    # that was already there). `_optimize_apply()` already clears this on every
    # full optimization; repeated here so this endpoint's own guarantee does not
    # depend on staying in sync with that function's internals — see
    # tests/test_new_orders_api.py::test_accepting_a_preponed_result_creates_no_queue,
    # which cannot by itself tell the two clears apart.
    book_store.clear_new_order_queue()
    _PLAN_CACHE["key"] = None
    return {"added": len(orders),
            "orders": [{"so_no": o.so_no, "item_code": o.item_code,
                        "delivery_date": o.delivery_date.isoformat()} for o in orders]}


_VALID_SHIFTS = {"First shift", "Second shift", ""}


def _machine_options(masters):
    """The machines the Settings operator picker may offer, as plain dicts.

    Straight off the app's **Machines** table in Settings (built and cached by
    `_current_masters()`), so a machine added there appears in the picker at once,
    with no code change.

    Machines a routing references but Machine master does not list yet
    (`provisional`, e.g. CNC7) ARE offered, flagged so the UI can say so:
    excluding them would make it impossible to qualify anyone to run them, and
    their work could then never be staffed. The `OS` sentinel is never a machine
    and is never registered by the loader, so it cannot appear here.

    Read-only — nothing about how a plan is computed depends on this."""
    return [{"id": m.machine_no,
             "name": m.display_name or m.machine_no,
             "type": m.machine_type or "",
             "provisional": bool(m.provisional)}
            for m in sorted(masters.machines.values(),
                            key=lambda m: (bool(m.provisional),
                                           (m.machine_type or "").lower(),
                                           m.machine_no))]


def _machining_machine_options(masters):
    """The CNC/VMC subset of the Machine master — the machines the maintenance
    picker offers (owner decision, 2026-08-31).

    Classified by the machine's TYPE using the same function the live engine uses
    (`ppc_engine.loaders.normalize.machine_kind_from_type`), so there is one
    definition of "is this a machining station" and a CNC8 added in Settings >
    Machines appears with no code change. A PROVISIONAL machine (referenced by a routing but
    not in the Machine master) has no real type, so it falls back to the id prefix —
    the same rule `ppc_engine…register_provisional_machines` applies. There are none
    in the current workbooks; this keeps a future one from silently vanishing.

    The ENGINE honours downtime on any machine; only this picker is filtered, so
    widening it later is a one-line change here and nothing else."""
    from ppc_engine.domain.resources import MachineKind
    from ppc_engine.loaders.normalize import machine_kind_from_type

    def _is_machining(m):
        if m["provisional"]:
            return m["id"].startswith("CNC") or m["id"].startswith("VMC")
        return machine_kind_from_type(m["type"]) == MachineKind.MACHINING

    return [m for m in _machine_options(masters) if _is_machining(m)]


def _machine_downtime_orphans(masters, downtime=None) -> list:
    """Machine ids on file in maintenance breaks that are no longer in the Machine
    master (e.g. removed on a re-upload). Sorted for stable output. Mirror of
    `_absence_orphans`: ignored by planning, reported, never fatal."""
    if downtime is None:
        downtime = book_store.load_machine_downtime()
    known = set(masters.machines)
    return sorted({d["machine"] for d in downtime
                   if d.get("machine") and d["machine"] not in known})


@app.get("/operators")
def get_operators():
    """The app-owned operator/shift table, any logged-in role. Calling
    `_current_masters()` first ensures the one-time seed-from-workbook (if a
    workbook exists and the table has never been seeded) is applied before the
    rows are read back. `next_rotation` is always `None` (2026-08-05): shifts
    no longer rotate automatically, so there is no future rotation date to
    report — the key is kept on the wire so nothing breaks on the client."""
    masters = _current_masters()
    table = book_store.load_operator_table()
    rows = table.get("operators", []) if table else []
    return {"operators": rows,
            "machines": _machine_options(masters),
            "next_rotation": None}


@app.post("/operators")
def create_operator(req: OperatorRequest, request: Request):
    """Add a new operator to the app-owned table. Admin only. `name` must be
    non-empty and unique among existing rows (case-insensitive, stripped);
    `shift` must be one of the 3 exact values. `_current_masters()` runs FIRST
    so the seed-once-from-workbook path can never be suppressed by a direct
    POST on a fresh deploy (a bare table here would permanently skip migrating
    the workbook's operators). After that, a still-None table means there is
    genuinely nothing to seed from (fresh install, no workbook) — POST then
    creates it (`week_anchor` = the most recent Friday). No optimize trigger —
    scheduled-only contest rules stand."""
    require_admin(request)
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    if req.shift not in _VALID_SHIFTS:
        raise HTTPException(status_code=400,
                            detail="shift must be 'First shift', 'Second shift', or ''")
    _current_masters()   # seed-once + lazy rotation before we read the table
    table = book_store.load_operator_table()
    if table is None:
        table = {"week_anchor": operator_master.last_friday(_ist_today()).isoformat(),
                 "operators": []}
    existing = {r.get("name", "").strip().lower() for r in table["operators"]}
    if name.lower() in existing:
        raise HTTPException(status_code=400,
                            detail=f"operator '{name}' already exists")
    row = {"id": uuid.uuid4().hex, "name": name, "machines_raw": req.machines_raw,
           "shift": req.shift, "pinned": False}
    table["operators"].append(row)
    book_store.save_operator_table(table)
    return {"operator": row}


@app.patch("/operators/{operator_id}")
def update_operator(operator_id: str, req: OperatorPatchRequest, request: Request):
    """Partially update an operator's `machines_raw`/`shift`/`pinned`. Admin
    only. 404 if the id is unknown (including when no table exists yet);
    `shift`, if given, is validated the same as POST. `_current_masters()`
    runs first (same seed-once guarantee as POST/GET, call-order independent)."""
    require_admin(request)
    if req.shift is not None and req.shift not in _VALID_SHIFTS:
        raise HTTPException(status_code=400,
                            detail="shift must be 'First shift', 'Second shift', or ''")
    _current_masters()   # seed-once + lazy rotation before we read the table
    table = book_store.load_operator_table()
    rows = table.get("operators", []) if table else []
    for row in rows:
        if row.get("id") == operator_id:
            if req.machines_raw is not None:
                row["machines_raw"] = req.machines_raw
            if req.shift is not None:
                row["shift"] = req.shift
            if req.pinned is not None:
                row["pinned"] = req.pinned
            book_store.save_operator_table(table)
            return {"operator": row}
    raise HTTPException(status_code=404, detail="operator not found")


@app.delete("/operators/{operator_id}")
def delete_operator(operator_id: str, request: Request):
    """Remove an operator. Admin only. 404 if the id is unknown (including
    when no table exists yet). Absences referencing the removed name become
    orphans — non-blocking, covered by the existing ABSENT_OPERATOR_UNKNOWN
    report row (same as a masters re-upload that drops an operator).
    `_current_masters()` runs first (same seed-once guarantee as POST/GET,
    call-order independent)."""
    require_admin(request)
    _current_masters()   # seed-once + lazy rotation before we read the table
    table = book_store.load_operator_table()
    rows = table.get("operators", []) if table else []
    keep = [r for r in rows if r.get("id") != operator_id]
    if len(keep) == len(rows):
        raise HTTPException(status_code=404, detail="operator not found")
    table["operators"] = keep
    book_store.save_operator_table(table)
    return {"deleted": True}


# --------------------------------------------------------------------------- #
# Item Process Master (2026-10-05): routings edited in the app, not the Excel.
# --------------------------------------------------------------------------- #
def _item_view(code, it, orders, drafts):
    steps = [{**s, **item_master.step_info(s)} for s in it.get("steps", [])]
    return {"code": code, "description": it.get("description") or "",
            "version": it.get("version", 1), "steps": steps,
            "open_orders": item_master.usage(code, orders, drafts),
            "needs_machine": any(s["kind"] == "machine" and not s["machines"] for s in steps)}


@app.get("/item-master")
def get_item_master(request: Request):
    """Every item's routing (admin only). Owner, 2026-10-06: the user login may
    neither change NOR see the Item Process Master."""
    require_admin(request)
    masters = _current_masters()          # seeds the table once
    doc = book_store.load_item_master() or {"items": {}}
    orders = list(book_store.load_active_orders().values())
    drafts = book_store.load_new_order_drafts()
    return {"items": [_item_view(c, it, orders, drafts) for c, it in doc["items"].items()],
            "machines": _machine_options(masters),
            "planning_factor": planning_time.CNC_VMC_PLANNING_FACTOR,
            "seeded": bool(doc["items"])}


def _keep_blank_as_stored(new_steps, old_steps):
    """A field the client sends back as "" stays None when it was stored as None,
    so re-saving an unedited seeded item changes nothing (not even the digest)."""
    out = []
    for i, s in enumerate(new_steps):
        s = dict(s)
        old = old_steps[i] if i < len(old_steps) else None
        for f in ("allotted", "suggested"):
            if (s.get(f) or "") == "" and old is not None and old.get(f) is None:
                s[f] = None
        if old is not None and isinstance(old.get("cycle"), int) \
                and isinstance(s.get("cycle"), float) and s["cycle"] == old["cycle"]:
            s["cycle"] = old["cycle"]
        out.append(s)
    return out


def _save_item(req: ItemSaveRequest, request: Request, create: bool):
    require_admin(request)
    masters = _current_masters()
    doc = book_store.load_item_master() or {"items": {}}
    code = req.code.strip()
    old = doc["items"].get(code)
    if not create and old is None:
        raise HTTPException(status_code=404, detail=f"No item with code {code}.")
    item = {"description": req.description.strip(),
            "steps": [s.model_dump() for s in req.steps]}
    # Only real Machine-master rows may be newly added to a step. A provisional
    # machine (named by some routing but in no Machine-master row) stays allowed on
    # an item that already has it (validate_item's own rule), never spreads further.
    real = {mid for mid, mc in masters.machines.items()
            if not getattr(mc, "provisional", False)}
    errs = item_master.validate_item(code, item, real, old)
    if old is not None and not errs:
        errs = item_master.punch_safety_errors(
            code, old["steps"], item["steps"],
            book_store.load_active_orders().values(), book_store.load_actuals())
    if errs:
        raise HTTPException(status_code=400, detail=" ".join(errs))
    if old is not None:
        item["steps"] = _keep_blank_as_stored(item["steps"], old["steps"])
    try:
        new_doc = item_master.apply_save(
            doc, code, item, req.version, _ist_now().isoformat(timespec="seconds"),
            getattr(request.state, "user", "admin"), create)
    except item_master.VersionConflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    book_store.save_item_master(new_doc)
    return {"item": _item_view(code, new_doc["items"][code],
                               list(book_store.load_active_orders().values()),
                               book_store.load_new_order_drafts())}


@app.post("/item-master")
def create_item(req: ItemSaveRequest, request: Request):
    """Create an item (admin). 409 if the code exists. Does not start an optimization."""
    return _save_item(req, request, create=True)


@app.put("/item-master")
def update_item(req: ItemSaveRequest, request: Request):
    """Save an item's description and steps (admin). 409 when someone saved it
    since the caller loaded it; 400 with every reason when it is invalid or would
    orphan recorded production on an open order."""
    return _save_item(req, request, create=False)


@app.post("/item-master/delete")
def delete_item(req: ItemCodeRequest, request: Request):
    """Delete an item (admin). Refused while an open order or an Add New Orders
    draft line uses it."""
    require_admin(request)
    _current_masters()
    doc = book_store.load_item_master() or {"items": {}}
    code = req.code.strip()
    if code not in doc["items"]:
        raise HTTPException(status_code=404, detail=f"No item with code {code}.")
    used = item_master.usage(code, book_store.load_active_orders().values(),
                             book_store.load_new_order_drafts())
    if used:
        raise HTTPException(status_code=400,
                            detail=f"{code} is still used by {', '.join(used)}. "
                                   f"Complete or remove those first.")
    del doc["items"][code]
    book_store.save_item_master(doc)
    return {"deleted": code}


# --------------------------------------------------------------------------- #
# Machines and holidays (2026-10-05, stage 2): edited in Settings, not the Excel.
# --------------------------------------------------------------------------- #
def _machine_users(mid):
    return shop_masters.machine_usage(
        mid, book_store.load_item_master(), book_store.load_operator_table(),
        book_store.load_machine_downtime(), book_store.load_frozen_ops())


def _machine_view(mid, m, role=None):
    from ppc_engine.loaders.normalize import machine_kind_from_type
    view = {"id": mid, "name": m.get("name") or mid, "type": m.get("type") or "",
            "hours": m.get("hours"), "version": m.get("version", 1),
            "kind": machine_kind_from_type(m.get("type")).value,
            "used_by": _machine_users(mid)}
    if role == auth.ADMIN:
        view["rate"] = m.get("rate")
    return view


def _machines_doc_with_rates():
    """The machines doc with the default hourly rates seeded once (saved when
    that changed anything). Shared by GET /machines and the profit-loss report."""
    doc = book_store.load_machines_doc() or {"machines": {}}
    seeded = shop_masters.seed_default_rates(doc)
    if seeded != doc and doc.get("machines"):
        book_store.save_machines_doc(seeded)
    return seeded


@app.get("/machines")
def get_machines(request: Request):
    _current_masters()                        # seeds the tables once
    doc = _machines_doc_with_rates()
    role = getattr(request.state, "role", None)
    types = list(dict.fromkeys(m.get("type") for m in doc["machines"].values() if m.get("type")))
    return {"machines": [_machine_view(mid, m, role) for mid, m in doc["machines"].items()],
            "types": types,
            "standard_hours": {"two": shop_masters.TWO_SHIFT_HOURS,
                               "one": shop_masters.ONE_SHIFT_HOURS}}


def _save_machine(req: MachineSaveRequest, request: Request, create: bool):
    require_admin(request)
    _current_masters()
    doc = _machines_doc_with_rates()
    raw_id = req.id.strip()
    mid = loaders.normalize_resource_id(raw_id) if raw_id else ""
    if not create and mid not in doc["machines"]:
        raise HTTPException(status_code=404, detail=f"No machine {mid or raw_id}.")
    item = {"name": doc["machines"].get(mid, {}).get("name") or raw_id,
            "type": req.type, "hours": req.hours}
    if "rate" in req.model_fields_set:
        item["rate"] = req.rate
    else:
        item["rate"] = doc["machines"].get(mid, {}).get("rate")
    if create and mid in doc["machines"]:
        raise HTTPException(status_code=409, detail=f"Machine {mid} already exists.")
    errs = shop_masters.validate_machine(raw_id, item, doc["machines"], create)
    errs += shop_masters.validate_rate(item.get("rate"))
    if errs:
        raise HTTPException(status_code=400, detail=" ".join(errs))
    try:
        new_doc = shop_masters.apply_machine_save(
            doc, mid, item, req.version, _ist_now().isoformat(timespec="seconds"),
            getattr(request.state, "user", "admin"), create)
    except shop_masters.VersionConflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    book_store.save_machines_doc(new_doc)
    return {"machine": _machine_view(mid, new_doc["machines"][mid], auth.ADMIN)}


@app.post("/machines")
def create_machine(req: MachineSaveRequest, request: Request):
    """Add a machine (admin). Appears at once in every machine picker."""
    return _save_machine(req, request, create=True)


@app.put("/machines")
def update_machine(req: MachineSaveRequest, request: Request):
    """Change a machine's type or working hours (admin). The number never changes."""
    return _save_machine(req, request, create=False)


@app.post("/machines/delete")
def delete_machine(req: MachineIdRequest, request: Request):
    """Remove a machine (admin). Refused while a routing step, an operator, a
    maintenance break or work in progress still names it."""
    require_admin(request)
    _current_masters()
    doc = book_store.load_machines_doc() or {"machines": {}}
    mid = loaders.normalize_resource_id(req.id.strip()) if req.id.strip() else ""
    if mid not in doc["machines"]:
        raise HTTPException(status_code=404, detail=f"No machine {mid or req.id}.")
    used = _machine_users(mid)
    if used:
        raise HTTPException(status_code=400,
                            detail=f"{mid} is still used by {', '.join(used)}. Change those first.")
    del doc["machines"][mid]
    book_store.save_machines_doc(doc)
    return {"deleted": mid}


@app.get("/holidays")
def get_holidays():
    _current_masters()
    doc = book_store.load_shop_calendar() or {"holidays": []}
    return {"weekly_off": shop_masters.WEEKLY_OFF, "holidays": doc["holidays"]}


@app.post("/holidays")
def add_holiday(req: HolidayRequest, request: Request):
    """Add a whole-shop holiday (admin)."""
    require_admin(request)
    _current_masters()
    doc = book_store.load_shop_calendar() or {"holidays": []}
    errs = shop_masters.validate_holiday(req.date, req.name, doc["holidays"], _ist_today())
    if errs:
        raise HTTPException(status_code=400, detail=" ".join(errs))
    doc = shop_masters.add_holiday(doc, req.date, req.name, _ist_now().isoformat(timespec="seconds"))
    book_store.save_shop_calendar(doc)
    return {"holidays": doc["holidays"]}


@app.post("/holidays/delete")
def delete_holiday(req: HolidayDateRequest, request: Request):
    """Remove a holiday (admin)."""
    require_admin(request)
    _current_masters()
    doc = book_store.load_shop_calendar() or {"holidays": []}
    try:
        doc = shop_masters.remove_holiday(doc, req.date)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"{req.date} is not a holiday.")
    book_store.save_shop_calendar(doc)
    return {"holidays": doc["holidays"]}


def _validate_year_month(year: int, month: int) -> None:
    """Shared 400 guard for both production-analysis endpoints. 2000-2100 is a generous
    sanity window (not a business rule) — just enough to reject fat-fingered
    input without hard-coding "current year"."""
    if not (1 <= month <= 12):
        raise HTTPException(status_code=400, detail="month must be 1-12")
    if not (2000 <= year <= 2100):
        raise HTTPException(status_code=400, detail="year must be 2000-2100")


def _csv_safe(value):
    """Neutralize CSV formula injection: a cell whose text starts with
    =, +, -, @, a tab, or a CR would be executed as a formula by spreadsheet
    apps that open the download — prefix a leading single quote (mirrors the
    client-side tableToCsv guard in web/app.js)."""
    s = str(value)
    if s[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return value


def _production_tables(year: int, month: int) -> dict:
    """The three production-analysis tables for a month, in the order the owner
    reads them: the month per operator (the report's goal), then each operator's
    shifts, then every entry."""
    acts, masters = book_store.load_actuals(), _current_masters()
    config = _load_plan_config()
    working = _shift_minutes(config)                  # 630 / 570: meal breaks out
    # A setup typed with a blank standard is credited the default (owner,
    # 2026-10-06), the same setup time the plan and the Daily Entry form use.
    dflt = float(config.setup_time_min)
    pa = production_analysis
    return {
        "operators": {"columns": list(pa.MONTH_COLUMNS),
                      "rows": pa.operator_month_rows(acts, masters, year, month, working, dflt)},
        "shifts": {"columns": list(pa.SHIFT_COLUMNS),
                   "rows": pa.shift_rows(acts, masters, year, month, working, dflt)},
        "entries": {"columns": list(pa.REPORT_COLUMNS),
                    "rows": pa.monthly_rows(acts, masters, year, month, working, dflt)},
        "default_setup": dflt,
    }


@app.get("/profit-loss")
def profit_loss_report(request: Request):
    """Machine time cost of finished orders, planned vs actual (admin only). Built live
    on every call from the stored snapshot, the punches and the current rates; never
    cached, no plan effect. See engine/profit_loss.py."""
    require_admin(request)
    from engine import profit_loss as _pl
    masters = _current_masters()
    doc = _machines_doc_with_rates()
    kinds = _pl.machine_kinds(doc)
    working = _shift_minutes(_load_plan_config())
    actual = _pl.actual_minutes(book_store.load_actuals(), masters, kinds, working)
    return _pl.build_report(list(book_store.load_completed_orders().values()),
                            book_store.load_pnl_planned(), actual, _pl.rates_from_doc(doc))


@app.get("/production-analysis")
def production_analysis_report(year: int, month: int, request: Request):
    """Monthly production analysis (either role since 2026-10-21, owner request):
    operator efficiency for the month, per shift, and every Daily Entry line.
    Pure reporting, no plan effect. See engine/production_analysis.py for the
    formulas."""
    _validate_year_month(year, month)
    return {"year": year, "month": month,
            "starts": production_analysis.REPORT_START.isoformat(),
            **_production_tables(year, month)}


@app.get("/production-analysis.xlsx")
def production_analysis_xlsx(year: int, month: int, request: Request):
    """Same report as an Excel file (either role): every figure a live formula over
    the cells it comes from, plus a written working. See
    engine/production_analysis_xlsx.py."""
    _validate_year_month(year, month)
    from engine import production_analysis_xlsx as pax

    data = pax.build(year, month, _production_tables(year, month))
    fname = f"production-analysis-{year:04d}-{month:02d}.xlsx"
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


_DELAY_FILLS = {
    "RUNNING": "C6E0B4",                 # green
    "WAITING (machine busy)": "FFE699",  # amber
    "WAITING (off-hours)": "D9D9D9",     # grey
    "WAITING (crew)": "F8CBAD",          # orange
    "WAITING (crew on leave)": "F4B183", # darker orange — a crew shortage with a name
    "OUTSOURCED": "BDD7EE",              # blue — away at a vendor, not our capacity
    "OFF-MACHINE": "BDD7EE",
    "IDLE (capacity free)": "FFC7CE",    # red — machine AND operator free, work waiting
    "MAINTENANCE (machine down)": "D9C2E9",  # purple — the machine was out of service
    "HELD (customer wants it later)": "E2EFDA",  # pale green — held on purpose until its start-from date
}
_DELAY_SUMMARY_COLS = ["SO No", "Item Code", "Item Name", "Ordered Qty", "SO Delivery Date",
                       "Expected Completion", "Days Late", "Working (days)",
                       "Waiting: machine (days)", "Waiting: off-hours (days)",
                       "Waiting: crew (days)", "Outsourced (days)",
                       "Idle: capacity free (days)", "Maintenance (days)",
                       "Held (customer wants it later) (days)", "Why"]
_DELAY_DETAIL_COLS = ["SO No", "Item Code", "State", "Process", "Machine", "Operator",
                      "From", "To", "Hours", "Why"]


def _delay_report_xlsx(report) -> bytes:
    """Serialize the delay report into a 2-sheet .xlsx: Summary + Detail. Datetimes ->
    'DD-MM-YYYY HH:MM', dates -> 'DD-MM-YYYY'. Detail rows are colour-coded by State via
    ONE conditional-formatting rule per state (O(1) styling) — styling every cell of
    ~2000 rows took ~2s locally / ~20s on the free tier and timed the download out."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.formatting.rule import FormulaRule

    bold = Font(bold=True)

    def _cell(v, datetime_col):
        if v is None:
            return ""
        if datetime_col and hasattr(v, "hour"):          # datetime
            return v.strftime("%d-%m-%Y %H:%M")
        if hasattr(v, "isoformat") and not hasattr(v, "hour"):   # date
            return v.strftime("%d-%m-%Y")
        return v

    def _sheet(ws, rows, cols):
        ws.append(cols)
        for c in ws[1]:
            c.font = bold
        ws.freeze_panes = "A2"
        for r in rows:
            ws.append([_cell(r.get(c), c in ("From", "To")) for c in cols])
        for i, name in enumerate(cols, 1):
            ws.column_dimensions[get_column_letter(i)].width = max(12, min(48, len(name) + 2))
        return ws.max_row

    wb = Workbook()
    summary = wb.active
    summary.title = "Summary"
    _sheet(summary, report["summary"], _DELAY_SUMMARY_COLS)

    detail = wb.create_sheet("Detail")
    last = _sheet(detail, report["detail"], _DELAY_DETAIL_COLS)
    if last >= 2:
        state_col = get_column_letter(_DELAY_DETAIL_COLS.index("State") + 1)   # "C"
        rng = f"A2:{get_column_letter(len(_DELAY_DETAIL_COLS))}{last}"
        for state, hexc in _DELAY_FILLS.items():
            detail.conditional_formatting.add(rng, FormulaRule(
                formula=[f'${state_col}2="{state}"'],
                fill=PatternFill("solid", fgColor=hexc)))

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _plan_run_for_report(config: Config):
    """(plan_run, so_lines, masters, cfg) for THE plan every tab is showing.

    Runs ``_plan`` and reads back the artifacts it cached, so a report is a VIEW of the
    displayed plan and can never disagree with it. This used to build its own plan; with
    an auto start that resolved to 'the next full hour from now', a report generated an
    hour after the Gantt was a materially different schedule (live 2026-08-07).

    The standalone rebuild below is the fallback for the one case the cache can't cover
    (artifacts missing — e.g. an older cache entry after a hot reload). It reproduces
    _plan's setup exactly: active orders at remaining qty, actuals-advanced start,
    operator overlay as-of the effective start, applied ranks, absence reservations."""
    _plan(config)
    art = _PLAN_CACHE.get("artifacts")
    if art:
        return art["plan_run"], art["so_lines"], art["masters"], art["config"]

    masters = _current_masters()
    config = _resolve_config(config)
    active = book_store.load_active_orders()
    actuals = book_store.load_actuals()
    ab = _current_reservations()
    so_lines = orderbook.active_so_lines(active, actuals, masters)
    eff_start = orderbook.effective_plan_start_date(actuals, config.plan_start_date,
                                                    masters.calendar)
    if eff_start != config.plan_start_date:
        config = replace(config, plan_start_date=eff_start)
    op_table = book_store.load_operator_table()
    if op_table:
        masters = replace(masters, operators=operator_master.operators_as_of(op_table, eff_start))
    prio = book_store.load_plan_priority()
    ranks = prio["ranks"] if prio else None
    frozen = book_store.load_frozen_ops()
    ranked_config = replace(config, expedite_window_min=0) if ranks else config
    plan_run = PlanRun(so_lines=so_lines)
    run_forward(plan_run, ranked_config, masters, reserved=ab or None, priority_rank=ranks,
                frozen=frozen or None, published=_published_rows(config))
    return plan_run, so_lines, masters, config


@app.get("/delay-report.xlsx")
def delay_report_xlsx(request: Request):
    """Per-(SO#, item) delay justification (either role): every hour from plan start to
    completion accounted for, waits attributed to machine contention (each blocking order
    named), off-hours, or crew. A 2-sheet .xlsx download.

    Role-open since 2026-08-09 (director asked for the two portals to match): this is a
    read-only view of the SAME plan both roles already see on the Schedule and Gantt
    tabs, so it exposes nothing the user role could not already read."""
    from engine import delay_report as _dr
    plan_run, so_lines, masters, cfg = _plan_run_for_report(_load_plan_config())
    # The SAME unavailability the plan was built with, both halves: a person on
    # leave has no bookings, so without the absences the report called a real crew
    # shortage "idle capacity" for whole shifts (live 2026-09-22).
    report = _dr.build_delay_report(plan_run.schedule, so_lines,
                                    plan_run.batches_prioritized, cfg, masters,
                                    book_store.load_machine_downtime(),
                                    book_store.load_absences())
    data = _delay_report_xlsx(report)
    fname = f"delay-justification-{_ist_today().isoformat()}.xlsx"
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.post("/optimize")
def optimize_ep(req: OptimizeRequest, request: Request):
    """Start a sequence-search job on the current order book (admin only).
    Returns the job status immediately; poll GET /optimize/status for progress."""
    require_admin(request)
    if req.budget not in _OPT_BUDGETS:
        raise HTTPException(status_code=400,
                            detail=f"budget must be one of {sorted(_OPT_BUDGETS)}")
    return _start_optimize(_OPT_BUDGETS[req.budget], req.budget)


@app.get("/optimize/status")
def optimize_status_ep():
    """Live progress of the current/last optimization (any logged-in role)."""
    return _optimize_status()


@app.post("/optimize/cancel")
def optimize_cancel_ep(request: Request):
    """Stop a running search; it keeps the best plan found so far. Admin only."""
    require_admin(request)
    return _optimize_cancel()


@app.post("/optimize/apply")
def optimize_apply_ep(request: Request):
    """Persist the last completed run's optimized order — every Plan replays it.
    Admin only. Refuses a preponed Add New Orders search (2026-09-08 review,
    Finding 2): a `kind="quote"` result was searched with draft orders the
    admin may not know about, joined into the book only in memory, and this
    button's usual "every Plan replays it" promise would apply a plan the admin
    never asked for here. That result belongs to its own Accept button on the
    Add New Orders tab."""
    require_admin(request)
    with _OPTIMIZE_LOCK:
        kind = _OPTIMIZE.get("kind", "plan")
    if kind != "plan":
        raise HTTPException(
            status_code=409,
            detail="This search was started from the Add New Orders tab. Go "
                   "there to accept it, or start a new search from Settings.")
    return _optimize_apply()


@app.post("/optimize/clear")
def optimize_clear_ep(request: Request):
    """Remove the applied optimization (back to the pure Rule-3 order). Admin only."""
    require_admin(request)
    return _optimize_clear()


# --------------------------------------------------------------------------- #
# Cloud-worker endpoints — called by the GitHub Actions runner, authenticated
# by the OPTIMIZE_WORKER_SECRET header (see the gatekeeper bypass). They only
# answer for the currently running job id.
# --------------------------------------------------------------------------- #
def _require_worker(request: Request):
    if getattr(request.state, "role", None) != "worker":
        raise HTTPException(status_code=403, detail="worker secret required")


class WorkerProgress(BaseModel):
    job_id: str
    evals: int = 0
    best: Optional[dict] = None
    shard_index: Optional[int] = None


class WorkerResult(BaseModel):
    job_id: str
    winner_overlap: Optional[int] = None
    winner_flexible: Optional[bool] = None
    ranks: dict = Field(default_factory=dict)
    best: Optional[dict] = None
    rows: list = Field(default_factory=list)
    evals: int = 0
    cancelled: bool = False
    error: Optional[str] = None


@app.get("/optimize/job/{job_id}")
def optimize_job_ep(job_id: str, request: Request):
    """The contest payload for the worker (book snapshot + config + budget)."""
    _require_worker(request)
    with _OPTIMIZE_LOCK:
        if (_OPTIMIZE["state"] == "running" and _OPTIMIZE.get("job_id") == job_id
                and _OPTIMIZE.get("cloud_payload")):
            _OPTIMIZE["claimed"] = True
            return {"payload": _OPTIMIZE["cloud_payload"],
                    "cancel": bool(_OPTIMIZE["cancel"])}
    raise HTTPException(status_code=404, detail="no such running job")


@app.get("/optimize/pending")
def optimize_pending_ep(request: Request):
    """Poll point for the always-on (Oracle) worker: the waiting cloud job's id, or
    null. A job is 'pending' only while running, payload stored, and UNCLAIMED —
    a claimed job (any worker fetched its payload) is no longer offered."""
    _require_worker(request)
    with _OPTIMIZE_LOCK:
        if (_OPTIMIZE["state"] == "running" and _OPTIMIZE.get("cloud_payload")
                and not _OPTIMIZE.get("claimed")):
            return {"job_id": _OPTIMIZE.get("job_id")}
    return {"job_id": None}


@app.post("/optimize/progress")
def optimize_progress_ep(req: WorkerProgress, request: Request):
    """Worker heartbeat: updates the progress bar; the response tells the
    worker whether the admin pressed Stop (it then posts its best-so-far)."""
    _require_worker(request)
    with _OPTIMIZE_LOCK:
        if _OPTIMIZE["state"] == "running" and _OPTIMIZE.get("job_id") == req.job_id:
            if req.shard_index is None:
                _OPTIMIZE["evals"] = max(int(req.evals), _OPTIMIZE["evals"])
            else:
                _OPTIMIZE["shard_evals"][req.shard_index] = int(req.evals)
                _OPTIMIZE["evals"] = sum(_OPTIMIZE["shard_evals"].values())
            if req.best:
                _OPTIMIZE["best"] = req.best
            return {"cancel": bool(_OPTIMIZE["cancel"])}
    raise HTTPException(status_code=404, detail="no such running job")


@app.post("/optimize/result")
def optimize_result_ep(req: WorkerResult, request: Request):
    """The finished contest from the worker. An error report makes the watchdog
    fall back to local compute immediately (the button must always work)."""
    _require_worker(request)
    with _OPTIMIZE_LOCK:
        running = (_OPTIMIZE["state"] == "running"
                   and _OPTIMIZE.get("job_id") == req.job_id)
        base_config = _OPTIMIZE.get("base_config")
        baseline = _OPTIMIZE.get("baseline")
        label = _OPTIMIZE.get("label")
        if running and (req.error or req.best is None or req.winner_overlap is None):
            _OPTIMIZE["cloud_failed"] = True     # watchdog → local fallback now
            _OPTIMIZE["error"] = req.error or "cloud worker returned no result"
            return {"ok": True, "fallback": "local"}
    if not running:
        raise HTTPException(status_code=404, detail="no such running job")
    stored = _finalize_optimize(req.job_id, base_config, baseline, label,
                                winner_overlap=req.winner_overlap,
                                winner_flexible=bool(req.winner_flexible),
                                ranks=req.ranks, best=req.best, evals=req.evals,
                                table=req.rows, cancelled=req.cancelled)
    if not stored:
        raise HTTPException(status_code=409, detail="job superseded")
    return {"ok": True}


class WorkerShardResult(BaseModel):
    job_id: str
    shard_index: int = 0
    shard_total: int = 1
    rows: list = Field(default_factory=list)
    evals: int = 0
    cancelled: bool = False
    error: Optional[str] = None


def _shards_available(job_id) -> bool:
    """True when a running job for `job_id` has at least one accumulated
    shard worth salvaging. Used by the watchdog to prefer a partial finalize
    over burning a full local recompute."""
    with _OPTIMIZE_LOCK:
        return (_OPTIMIZE["state"] == "running" and _OPTIMIZE["job_id"] == job_id
                and bool(_OPTIMIZE.get("shards")))


def _finalize_from_shards(job_id):
    """Merge every accumulated shard's rows and finalize the job — or set
    cloud_failed when the merged set has no eligible winner. Caller holds no
    lock; this takes it. Safe to call from the collector (all-arrived) and the
    watchdog (partial)."""
    with _OPTIMIZE_LOCK:
        if _OPTIMIZE["state"] != "running" or _OPTIMIZE["job_id"] != job_id:
            return
        payload = _OPTIMIZE.get("cloud_payload")
        shards = list(_OPTIMIZE.get("shards", {}).values())
        base_config = _OPTIMIZE.get("base_config")
        baseline = _OPTIMIZE.get("baseline")
        label = _OPTIMIZE.get("label")
    all_rows = [r for s in shards for r in s.get("rows", [])]
    total_evals = sum(int(s.get("evals", 0)) for s in shards)
    any_cancel = any(bool(s.get("cancelled")) for s in shards)
    merged = optimize_service.merge_shard_rows(payload, all_rows, total_evals, any_cancel)
    if merged["best"] is None:
        with _OPTIMIZE_LOCK:
            if _OPTIMIZE["state"] == "running" and _OPTIMIZE["job_id"] == job_id:
                _OPTIMIZE["cloud_failed"] = True   # watchdog → local fallback
                _OPTIMIZE["error"] = "no eligible plan from any shard"
                # Clear the accumulated shards too: the watchdog's `have_shards`
                # check would otherwise still see them as present (even though
                # they yielded no winner) and neither claim a shard-finalize
                # (already claimed by this call) nor fall to `go_local` — the
                # job would wedge in state="running" forever. An empty shards
                # dict makes the next watchdog tick see have_shards=False and
                # go local. Do NOT reset shards_finalizing here — that would
                # reopen a claim window for a concurrent finalize.
                _OPTIMIZE["shards"] = {}
        return
    _finalize_optimize(job_id, base_config, baseline, label,
                       winner_overlap=merged["winner_overlap"],
                       winner_flexible=bool(merged["winner_flexible"]),
                       ranks=merged["ranks"], best=merged["best"],
                       evals=merged["evals"], table=merged["rows"],
                       cancelled=merged["cancelled"])


@app.post("/optimize/shard-result")
def optimize_shard_result_ep(req: WorkerShardResult, request: Request):
    """One matrix shard's rows. Accumulate; when all shards for this job have
    reported, merge and finalize. A stale/late/duplicate shard is a 200 no-op.
    An out-of-range shard_index (bad data) is also a no-op — it must never pad
    the count toward a premature finalize. The worker retries a POST up to 5x
    (at-least-once delivery), so a duplicate of the already-recorded LAST
    shard could otherwise re-enter this handler while the first finalize is
    still running (finalize does slow work outside the lock) and see the
    threshold true again — `shards_finalizing` is claimed exactly once, under
    the lock, so only the one POST that flips it ever calls
    `_finalize_from_shards`. Recording also requires `not shards_finalizing`:
    once a finalize is claimed (including the no-winner path, which clears
    `shards` back to `{}` so the watchdog can fall to local), a further
    duplicate/late POST must not repopulate `shards` — that would fool the
    watchdog's `have_shards` check into thinking there's still something to
    salvage, re-wedging the job. The shard that itself triggers the claim
    still records fine: it writes into `shards` and only THEN checks/claims
    `shards_finalizing` in the same locked block, so the guard never blocks
    the triggering POST — only ones arriving after the claim."""
    _require_worker(request)
    ready = False
    with _OPTIMIZE_LOCK:
        if (_OPTIMIZE["state"] == "running" and _OPTIMIZE.get("job_id") == req.job_id
                and 0 <= req.shard_index < req.shard_total
                and not _OPTIMIZE.get("shards_finalizing")):
            _OPTIMIZE["shard_total"] = req.shard_total
            _OPTIMIZE["shards"][req.shard_index] = {
                "rows": req.rows, "evals": req.evals, "cancelled": req.cancelled}
            if (not _OPTIMIZE["shards_finalizing"]
                    and len(_OPTIMIZE["shards"]) >= req.shard_total):
                _OPTIMIZE["shards_finalizing"] = True
                ready = True
    if ready:
        try:
            _finalize_from_shards(req.job_id)
        except Exception as e:  # noqa: BLE001 — a finalize crash must not wedge the job
            # Without this, `shards_finalizing` stays latched with `shards` populated
            # and state stays "running" forever: _start_optimize's guard then 409s
            # every future optimize, including the daily auto-run, until a restart.
            with _OPTIMIZE_LOCK:
                if (_OPTIMIZE["state"] == "running"
                        and _OPTIMIZE.get("job_id") == req.job_id):
                    _OPTIMIZE.update(state="failed", cancel=False, cloud_failed=False,
                                     error=f"could not finalize the cloud result: {e}")
            raise
    return {"ok": True}


@app.post("/optimize/done")
def optimize_done_ep(request: Request):
    """'Done entering: update plan'. Any logged-in role. Fixed plan (2026-10-06):
    never starts a search. It refreshes the in-progress (frozen) set from the punches
    and re-plans: every job keeps its machine and the published order (a late job lets
    ready ones go first, spec section 8), only times move. Only the admin's Optimize
    changes machines or the published order. `_try_start_auto` is kept,
    unreferenced, so scheduled auto-optimize could return by owner decision. The
    arrival queue is NOT cleared here (only Apply / an accepted earlier date end it)."""
    # No require_admin: the gatekeeper already verified a valid session for any
    # non-public path, and this must be reachable by the user role.
    by = getattr(request.state, "user", "") or ""
    try:
        _compute_and_store_frozen()
        _PLAN_CACHE["key"] = None
        res = _plan(_load_plan_config())
        n = len(res.get("fixed_plan_alerts") or [])
        tail = (f" {n} notice{'s' if n != 1 else ''} at the top "
                f"need{'' if n != 1 else 's'} your admin." if n else "")
        _auto_note_write(f"{_who(by)}pressed \"Done entering\" at {_hhmm()}: plan updated "
                         f"from today's entries. Jobs keep their machines; only times "
                         f"changed.{tail}")
    except Exception as e:  # noqa: BLE001 — never silent (2026-08-09 rule)
        _auto_note_write(f"{_who(by)}pressed \"Done entering\" at {_hhmm()} but the plan "
                         f"could NOT be updated: {e}. Please try again, and tell your "
                         "admin if it keeps happening.")
        raise HTTPException(status_code=500, detail=str(e))
    return {"started": False, "reason": "repaired", "state": _optimize_status()["state"]}


@app.get("/gantt")
def gantt():
    return _plan(_load_plan_config())["gantt"]


@app.get("/trace/{run_id}")
def get_trace(run_id: str):
    if run_id not in _RUNS:
        raise HTTPException(status_code=404, detail="run not found")
    return {"run_id": run_id, "trace": _RUNS[run_id]}


@app.get("/report")
def report():
    masters = _current_masters()
    so_lines = orderbook.active_so_lines(book_store.load_active_orders(),
                                         book_store.load_actuals(), masters)
    return _report_for_book(masters, so_lines)


def _routing_machines(process) -> list:
    """Machines a routing step names, Allotted first then Suggested, deduped,
    with the OS sentinel dropped (it is not a machine)."""
    out = []
    for raw in (process.allotted_machine, process.suggested_machine):
        for mid in parse_resource_candidates(raw):
            if mid != "OS" and mid not in out:
                out.append(mid)
    return out


def _std_setup_for(machine, masters, config) -> float:
    """Standard setting time for a machine: the plan's setup time on a CNC/VMC,
    0 on a manual station (the same rule the scheduler charges setup by)."""
    if not machine:
        return 0.0
    return float(config.setup_time_min) if r6._is_setup_machine(machine, masters) else 0.0


def _shift_minutes(config) -> dict:
    """WORKING minutes in each shift, meal break taken out (630 / 570 on the shop's
    clock) — the default "Minutes available in shift" on the Daily Entry form and
    the most a shift can count in the production analysis."""
    from engine.operator_coverage import shift_working_minutes
    return shift_working_minutes(config)


@app.get("/items")
def items():
    """Item metadata for the Daily Production Entry form."""
    masters = _current_masters()
    active = book_store.load_active_orders()
    completed = book_store.load_completed_orders()
    # Every SO from the orders tab (active + completed), keyed by (SO#, item).
    all_orders = {**completed, **active}   # active wins on any conflict
    items_map = {
        code: {"item_name": routing.description,
               "processes": [p.name for p in routing.processes],
               # Outsourced (OS) steps (Allotted M/c = OS) need no operator at capture;
               # the Daily Entry form uses this to relax the required-operator check.
               "os_processes": [p.name for p in routing.processes
                                if orderbook.process_is_outsourced(routing, p.name)],
               # Production analysis (report only): each step's standard cycle time
               # and the machines its routing names (Allotted first, then Suggested).
               "process_info": {p.name: {
                   "cycle_time": production_analysis.cycle_time_for(masters, code, p.name),
                   "machines": _routing_machines(p)} for p in routing.processes}}
        for code, routing in masters.routings.items()
    }
    config = _load_plan_config()

    # Two-step picker: pick an SO number, then pick one of THAT SO's item lines.
    # Since an SO number can carry several items, map each SO# -> its open item
    # lines (item code + name), so the second dropdown lists exactly those.
    so_to_items = defaultdict(list)
    for o in active.values():
        so_to_items[o.so_no].append({"item_code": o.item_code, "item_name": o.item_name})
    for so in so_to_items:
        so_to_items[so].sort(key=lambda it: it["item_code"])

    # Inverse of so_to_items: which open SO lines carry each item code. Two SO lines
    # on one item are clubbed into one batch by Rule 1, so the floor sees one pile of
    # identical parts — the Daily Entry form uses this to show the comparison the
    # operator would otherwise make by hand on the Orders tab (2026-08-28 spec).
    item_to_sos = defaultdict(list)
    for o in active.values():
        item_to_sos[o.item_code].append(o.so_no)
    for code in item_to_sos:
        item_to_sos[code].sort()

    return {
        "items": items_map,
        "shifts": ["1st shift", "2nd shift"],
        "so_to_items": dict(so_to_items),          # {so_no: [{item_code, item_name}, ...]}
        "so_nos": sorted({so for so, _ in all_orders}),      # all SO numbers (distinct)
        "open_so_nos": sorted(so_to_items.keys()),           # SO numbers with an open line
        # What each routing step has done and still owes, per open (SO, item) — shown
        # under the Process dropdown before the punch. Live read, never cached.
        "progress": orderbook.entry_progress(active, book_store.load_actuals(), masters),
        "item_to_sos": dict(item_to_sos),          # {item_code: [so_no, ...]}
        # Production analysis defaults for the form (report only).
        "machines": [dict(m, std_setup_min=_std_setup_for(m["id"], masters, config))
                     for m in _machine_options(masters)],
        "shift_minutes": _shift_minutes(config),
    }


@app.post("/actuals")
def post_actuals(req: ActualRequest):
    try:
        entry_date = date.fromisoformat(req.entry_date)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="entry_date must be YYYY-MM-DD")
    if entry_date > _ist_today():
        raise HTTPException(status_code=400, detail="the date cannot be after today")
    operator = req.operator.strip()
    masters = _current_masters()
    # OUTSOURCED (OS) steps — Allotted M/c = OS — run off-site; no in-house operator
    # runs them, so Capture Actuals does not require an operator for them (owner rule,
    # 2026-07-26). Every other step still requires one. A supplied operator is still
    # validated against the master either way, so typos are caught.
    os_step = orderbook.process_is_outsourced(
        masters.routings.get(req.item_code), req.process)
    if not operator:
        if not os_step:
            raise HTTPException(status_code=400, detail="please pick an operator")
    elif operator not in {o.name for o in masters.operators}:
        raise HTTPException(status_code=400, detail=f"'{operator}' is not in the operator list, pick one from the dropdown")
    machine = req.machine.strip()
    if machine and machine not in masters.machines:
        raise HTTPException(status_code=400, detail=f"'{machine}' is not in the machine list, pick one from the dropdown")
    std_setup = req.std_setup_min
    if std_setup is None:
        std_setup = _std_setup_for(machine, masters, _load_plan_config())
    actual = Actual(
        so_no=req.so_no, item_code=req.item_code,
        entry_date=entry_date,
        qty_produced=req.qty_produced, qty_rejected=req.qty_rejected,
        shift=req.shift, item_name=req.item_name, process=req.process,
        operator=operator,
        actual_setup_min=req.actual_setup_min,
        no_power_min=req.no_power_min, no_operator_min=req.no_operator_min,
        tool_problem_min=req.tool_problem_min,
        machine_breakdown_min=req.machine_breakdown_min,
        no_load_min=req.no_load_min, other_work_min=req.other_work_min,
        remarks=req.remarks, mark_complete=req.mark_complete,
        # Report-only fields. The cycle time is read from the Process Master HERE,
        # never taken from the browser, and kept on the entry so a later master
        # edit cannot rewrite a past month's report.
        machine=machine,
        cycle_time_min=production_analysis.cycle_time_for(masters, req.item_code, req.process),
        shift_minutes=req.shift_minutes, std_setup_min=std_setup,
    )
    # Feedback precedence guard (2026-07-25 spec): a process's recorded qty can't
    # exceed the good qty that cleared the process before it (first step ≤ ordered).
    # Reject out-of-order / over-cap punches BEFORE they are stored.
    _routing = _current_masters().routings.get(req.item_code)
    _order = book_store.load_active_orders().get((req.so_no, req.item_code))
    _ordered = _order.ordered_qty if _order else float("inf")
    _err = orderbook.precedence_cap_error(
        book_store.load_actuals() + [actual], req.so_no, req.item_code,
        req.process, _routing, _ordered)
    if _err:
        raise HTTPException(status_code=400, detail=_err)

    all_actuals = r7.run(actual)
    completed = False
    if req.mark_complete:
        completed = book_store.complete_order(req.so_no, req.item_code, on=_ist_today())
    visible = orderbook.actuals_on_latest_date(all_actuals)   # show only the latest day
    return {
        "saved": len(all_actuals),
        "completed_order": completed,
        "actuals": to_table(visible),
        "actuals_ids": [a.id for a in visible],
        "by_item": to_table(r7.aggregate_by_item(all_actuals)),
    }


class RollbackRequest(BaseModel):
    id: str


@app.post("/actuals/rollback")
def rollback_actual(req: RollbackRequest):
    """Roll back ONE saved actual (a mis-punched entry), returning that order to
    normal. If the rolled-back entry was the one that marked the order complete,
    the order is un-archived back to active — unless another remaining entry still
    marks it complete. Available to both roles (it fixes a capture mistake).

    Only the LATEST punched date's entries can be rolled back — earlier days are
    locked (keeps the list small; a completed day stays committed)."""
    before = book_store.load_actuals()
    target = next((a for a in before if a.id == req.id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="entry not found (already rolled back?)")
    if target.entry_date != orderbook.latest_actual_date(before):
        raise HTTPException(
            status_code=400,
            detail="you can only undo the latest day's entries. Earlier days are locked",
        )
    # Feedback precedence guard: don't let a rollback retro-create the illegal
    # downstream>upstream state (rolling back an upstream punch that a downstream
    # punch still depends on). Checked BEFORE the delete.
    _routing = _current_masters().routings.get(target.item_code)
    _err = orderbook.rollback_cap_error(
        [a for a in before if a.id != req.id], target, _routing)
    if _err:
        raise HTTPException(status_code=400, detail=_err)

    removed = book_store.delete_actual(req.id)
    if removed is None:
        raise HTTPException(status_code=404, detail="entry not found (already rolled back?)")

    uncompleted = False
    if removed.mark_complete and removed.so_no:
        remaining = book_store.load_actuals()
        still_complete = any(a.key == removed.key and a.mark_complete for a in remaining)
        if not still_complete and removed.key in book_store.load_completed_orders():
            uncompleted = book_store.uncomplete_order(removed.so_no, removed.item_code)

    all_actuals = book_store.load_actuals()
    visible = orderbook.actuals_on_latest_date(all_actuals)   # show only the latest day
    return {
        "removed": True,
        "uncompleted_order": uncompleted,
        "actuals": to_table(visible),
        "actuals_ids": [a.id for a in visible],
        "by_item": to_table(r7.aggregate_by_item(all_actuals)),
        "orders": _orders_table(),
    }


# Static frontend (mounted last so the API routes above take precedence).
app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")
