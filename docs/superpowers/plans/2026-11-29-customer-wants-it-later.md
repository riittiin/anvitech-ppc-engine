# Customer Wants It Later Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** On Add New Orders, a director can give a line a LATER date than quoted; the order gets a fixed start-from date (latest start that still finishes 4 days before delivery) and nothing of it is made before that date in any plan.

**Architecture:** One new per-order field, `start_from`, threaded exactly like `must_finish_by` (Order → SOLine → Batch → ppc `Order`) and honoured at the ONE ready gate in `flow_scheduler.decode`. Back-scheduling lives in `engine/quote.py` and reuses `quote()` (stage 2 against the plan in force, so no existing order can move). A new admin endpoint previews and adds; the add path shares the existing accept code.

**Tech Stack:** Python 3.12, FastAPI, vanilla JS (`web/app.js`), pytest.

**Spec:** `docs/superpowers/specs/2026-11-29-customer-wants-it-later-design.md`

## Global Constraints

- Work only in `/Users/ritinwadekar/Desktop/anvitech-later` (branch `customer-wants-later`). Never push. Never touch the live store.
- Run tests with `python3.12 -m pytest` (system python3 breaks openpyxl). If xlsxwriter/pycel are missing, use the scratch venv `/private/tmp/claude-501/-Users-ritinwadekar-Desktop-Anvitech-Rebuilt/5933d741-6097-4099-b82e-887eb2bc60f2/scratchpad/venv/bin/python -m pytest`.
- `start_from = None` everywhere must be **byte-identical** to today (golden trace unchanged; no `SCHEDULER_FINGERPRINT` bump).
- Margin: finish at least **4 calendar days** before the delivery date: `LATER_MARGIN_DAYS = 4` in `engine/quote.py`.
- The start-from date is FIXED once added; no code may change it later.
- A start-from date means "from 00:00 of that day", i.e. the first working window on or after it.
- UI copy: plain operator English, no em dashes, DD-MM-YYYY dates, admin-only like the rest of the tab.
- Commit per task, message ending `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Mutation-test each load-bearing line you add (revert it, confirm a test fails, restore; use `python3.12 -B` to avoid stale bytecode). Report which parts are load-bearing.

## Review Focus

1. A held line of the same item as an existing in-production batch must not club into it (would pull it forward or hold the other back). Task 1 tests.
2. The add path must reproduce its own preview: date shown before Add == Orders tab date after Add (the 2026-09-11 lesson). Task 4 test.
3. Fixed plan: a Done (repair) and an Optimize after the add keep every job of the held order at or after its start date. Task 2 + Task 4 tests.
4. Typed date only 1-4 days after the quote (no room to hold back) → no start-from date, order starts now, delivery = typed date. Task 3 test.
5. Stale stamp / typed date earlier than the quote / blank date / non-date → clean 409/400, nothing written. Task 4 tests.

---

### Task 1: `start_from` field through the data path, and Rule 1 never clubs across it

**Files:**
- Modify: `engine/models.py` (`SOLine`, `Batch`, `Order` incl. `to_json`/`from_json`)
- Modify: `engine/orderbook.py` (`active_so_lines`, `order_rows`)
- Modify: `engine/rules/rule1_consolidate.py` (`run`, `_finalize`)
- Modify: `engine/optimize_service.py` (`book_signature`)
- Test: `tests/test_start_from_data.py` (new)

**Interfaces:**
- Produces: `Order.start_from: Optional[date] = None` (stored; serialized ONLY when set, so every existing stored order is byte-identical); `SOLine.start_from: Optional[date] = None`; `Batch.start_from: Optional[date] = None`; `order_rows` gains a `"Starts from"` column (DD-MM-YYYY, `""` when None) placed right after `"SO Delivery Date"`.

- [ ] **Step 1: Write failing tests**
  - `test_order_start_from_round_trips_and_is_absent_when_none`: `Order(..., start_from=date(2027,1,27)).to_json()["start_from"] == "2027-01-27"`; `from_json` restores it; an Order with None has no `"start_from"` key; legacy dict loads with None.
  - `test_active_so_lines_carry_start_from`.
  - `test_rule1_never_clubs_lines_with_different_start_from`: two same-item lines, delivery dates 1 day apart (inside the window), one `start_from=date(2027,1,27)`, one None → 2 batches; each batch's `start_from` equals its line's.
  - `test_rule1_clubs_lines_with_the_same_start_from`: same start_from → 1 batch with that start_from.
  - `test_book_signature_sees_start_from_and_is_unchanged_without_it`: signature of lines with no start_from equals the value computed by today's code (hard-code it from a run on `main` before changing the function); changing a line's start_from changes the signature.
  - `test_order_rows_show_starts_from`.
  - `test_cloud_payload_round_trips_start_from`: an order with start_from survives `optimize_service.build_payload` → `parse_payload` (the cloud/Oracle contest path).
- [ ] **Step 2: Run** `python3.12 -m pytest tests/test_start_from_data.py -v` → FAIL.
- [ ] **Step 3: Implement.** Rule 1: group key within an item becomes (item_code, start_from); a line only joins `current` when its `start_from` equals the current group's; `_finalize` sets `start_from` to the group's value. `book_signature`: append `str(start_from)` to a row's tuple only when it is not None.
- [ ] **Step 4: Run** the new file and `python3.12 -m pytest -q tests/test_rule1.py tests/test_golden*.py tests/test_optimize_service.py` → PASS.
- [ ] **Step 5: Commit** `feat(orders): start_from date on an order, kept apart by Rule 1`.

### Task 2: The engine holds an order until its start-from date

**Files:**
- Modify: `ppc_engine/domain/order.py` (`Order.start_from: date | None = field(default=None, compare=False)`, docstring)
- Modify: `engine/new_engine.py` (pass `start_from=getattr(b, "start_from", None)` where `must_finish_by` is passed; add `start_from_violations`; append it in the report next to `routing_order_violations`, see `api/main.py::_report_for_book`)
- Modify: `ppc_engine/scheduler/flow_scheduler.py::decode` init loop (line ~121)
- Modify: `api/main.py::_report_for_book` (append rows)
- Test: `tests/test_start_from_engine.py` (new)

**Interfaces:**
- Consumes: `Batch.start_from` (Task 1).
- Produces: `new_engine.start_from_violations(entries, batches) -> list[dict]`, one row per entry of a batch with `start_from` whose `start < datetime.combine(start_from, time.min)`, type `"STARTED_BEFORE_START_DATE"`, message naming SO refs, process, machine, start and the start-from date. Pure, non-blocking, like `routing_order_violations`.

- [ ] **Step 1: Write failing tests** using `tests/new_sample_workbook.py` and a `run_forward` plan with `scheduler="new"`:
  - `test_nothing_runs_before_the_start_date`: one line with `start_from` = plan start + 20 days; every entry of it starts on or after 00:00 of that day; the same book without start_from starts at plan start (proves the fixture is not vacuous).
  - `test_start_date_in_the_past_or_today_changes_nothing`: start_from = plan start date → schedule byte-identical (machine, operator, start, end, qty on every entry) to start_from None.
  - `test_other_orders_use_the_freed_time`: two orders contending for one machine, the later one held → the other finishes no later than when both ran unheld.
  - `test_held_order_respects_start_under_repair_and_occupancy`: plan with the held order through the published-plan repair path (the same call `_plan` uses with `last_applied_schedule`, see `tests/test_fixed_plan*.py` for the fixture pattern) and through stage-2 occupancy (`run_forward(occupancy=...)`); `start_from_violations` is `[]` in both.
  - `test_start_from_violations_flags_an_early_entry`: hand-built entry before the date → one row; none when on/after.
  - `test_no_start_from_is_byte_identical_on_the_golden_book`: hash every entry of the sample plan (no start_from anywhere) equals the hash on `main` (hard-code it from a run before the change).
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** in `decode`'s init: `ready_of[key] = prev_end_of[key] = max(config.plan_start, datetime.combine(order.start_from, time.min))` when `order.start_from` is set, else unchanged. Do the same in `_decode_consolidated` only if it shares the init; otherwise leave it (never live). Confirm by reading that every placement path (`_place_operation`, `_preplace_frozen`, `_lay_pinned`, repair `_late`/`_pick`) reads `ready_of`; if any path does not, route it through `ready_of` and add a test for it.
- [ ] **Step 4: Run** the new file + `python3.12 -m pytest -q tests/test_new_engine.py tests/test_routing_precedence.py tests/test_golden*.py tests/test_fixed_plan*.py` → PASS. Mutation-test the gate line and the report append.
- [ ] **Step 5: Commit** `feat(engine): an order is never started before its start-from date`.

### Task 3: Back-scheduling in the quote

**Files:**
- Modify: `engine/quote.py`
- Test: `tests/test_quote_later.py` (new)

**Interfaces:**
- Consumes: `SOLine.start_from` (Task 1), the engine gate (Task 2).
- Produces:
  - `QuoteLine.start_from: date | None = None`; `_as_so_line` passes it through.
  - `LATER_MARGIN_DAYS = 4`
  - `quote_later(existing_entries, existing_expected, new_lines: list[QuoteLine], wanted: dict[tuple[str,str], date], config, masters, *, reserved=None) -> QuoteResult`. `wanted` holds the later dates the director typed (keys may cover a subset of lines). Each returned row adds `"start_from": date | None`, `"delivery_date": date` (typed date for a wanted line; the row's own `completion` for an unwanted one) and `"meets": bool` (completion <= delivery − margin for wanted lines, True otherwise). `verified`, `moved`, `violations`, `order` as in `quote()`, computed on the FINAL run with every chosen start date.

- [ ] **Step 1: Write failing tests** (sample workbook, the occupancy fixture pattern of `tests/test_quote_occupancy.py`):
  - `test_a_later_line_is_held_to_finish_four_days_before`: quote says D; wanted = D + 60 days → `start_from` set, `completion <= wanted - 4`, and `start_from + 1 day` would miss (call `quote()` with that start_from to prove it is the latest; tolerate non-monotone only by asserting the chosen date meets the target).
  - `test_no_room_to_hold_back_means_no_start_date`: wanted = D + 2 → `start_from is None`, delivery_date == wanted.
  - `test_same_item_lines_share_one_start_date_and_club`: two lines same item, wanted different later dates → equal `start_from` (the earlier of their individual answers) and the final schedule has ONE batch covering both SO refs.
  - `test_an_unwanted_line_gets_its_recomputed_date`: one held line + one line not in `wanted` → the unwanted row's `delivery_date == completion` from the final run.
  - `test_existing_orders_never_move`: `verified is True`, `moved == []` with a contended occupancy (occupy the machine as `test_quote_engine` does so the fixture is not vacuous).
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement `quote_later`.** Algorithm (the part the tests do not fully fix):
  - Group wanted lines by `item_code`; a group's target = `min(wanted) - LATER_MARGIN_DAYS`. Process groups in order of target, earliest first; chosen dates start as None for all.
  - For a group: `lo = config.plan_start_date`, `hi = target`. If `hi <= lo` → None. `meets(S)` = run `quote()` with every line carrying its currently chosen start_from and this group's lines at S; true iff each group line's completion <= target. If not `meets(lo)` → None. Else bisect days for the largest S in [lo, hi] with `meets(S)`; then confirm `meets(S)`; if false (non-monotone), step S back one day until it meets or reaches lo. S == lo → None.
  - Final: one `quote()` run with all chosen dates; build rows from it.
- [ ] **Step 4: Run** the new file + `tests/test_quote_engine.py tests/test_quote_occupancy.py` → PASS. Print the wall time of `test_a_later_line_is_held...` in the report.
- [ ] **Step 5: Commit** `feat(quote): back-schedule a later order to finish 4 days before delivery`.

### Task 4: API: preview and add a later order

**Files:**
- Modify: `api/main.py` (new request model + endpoint; extract the save half of `add_new_orders` into `_save_accept(config, res, orders) -> dict` and call it from both; `_draft_quote_lines` unchanged; `prepone_new_orders` refuses a later date)
- Test: `tests/test_new_orders_later_api.py` (new); keep `tests/test_new_orders_api.py` green

**Interfaces:**
- Consumes: `quote_mod.quote_later` (Task 3), `Order.start_from` (Task 1).
- Produces: `POST /new-orders/later`, admin only (403 user), body `LaterRequest{stamp: str, dates: dict[str, str], add: bool = False}` keyed `"<so_no>\x1f<item_code>"`. Response `{verified, lines: [{so_no, item_code, item_name, qty, completion, start_from, delivery_date, meets}], existing_count, stamp}` with ISO dates; with `add=true` also `{added, orders}` like `/new-orders/add` (and `warning` when pinning fails).

- [ ] **Step 1: Write failing tests** (pattern of `tests/test_new_orders_api.py`):
  - `test_user_role_gets_403`.
  - `test_stale_stamp_is_409_and_writes_nothing`.
  - `test_a_date_earlier_than_the_quote_is_400`; `test_bad_or_blank_date_is_400`; `test_no_dates_is_400`.
  - `test_preview_writes_nothing`: book, queue, drafts unchanged after `add=false`.
  - `test_add_saves_typed_delivery_and_start_from_and_queues_one_group`.
  - `test_after_add_the_orders_tab_matches_the_preview`: preview completion per line == `/run` Orders-tab expected end after add (0 mismatches); "Starts from" shown.
  - `test_after_add_nothing_of_it_runs_before_its_start`: `/run`'s report has no `STARTED_BEFORE_START_DATE`; then `POST /optimize/done` and a short local Optimize + apply (pattern in existing optimize API tests) and check again.
  - `test_existing_orders_keep_their_dates`: every existing order's expected completion identical before/after add.
  - `test_prepone_refuses_a_later_date`: `/new-orders/prepone` with a target later than the quoted completion → 400 naming the new button ("Customer wants it later").
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.** Same stamp check, drafts, `_plan(config)` artifacts and `_current_reservations()` as `add_new_orders`. Validate every date in `dates` (key must be a draft line, ISO date, not earlier than that line's quoted completion from a plain `quote()` run). Orders saved with `delivery_date` = row `delivery_date`, `start_from` = row `start_from`, `first_seen` = IST today. `_save_accept` keeps the existing order of writes (queue, then orders, then drafts cleared, cache invalidated, then `_pin_new_orders`).
- [ ] **Step 4: Run** new file + `tests/test_new_orders_api.py tests/test_role_parity.py tests/test_fixed_plan*.py` → PASS.
- [ ] **Step 5: Commit** `feat(api): Add New Orders, customer wants it later`.

### Task 5: Screen

**Files:**
- Modify: `web/app.js` (`renderQuote`, new `showLaterPanel`/`previewLater`/`addLater`, `showPreponePanel` refuses a later date client-side too)
- Modify: `web/index.html` only if the tab explainer needs one sentence
- Test: `tests/test_web_later_button.py` (new; static checks the repo already uses for JS, e.g. grep-style tests in `tests/test_role_parity.py`)

**Interfaces:**
- Consumes: `POST /new-orders/later` (Task 4).

- [ ] **Step 1: Write failing tests**: the quote screen markup builds a button with id `no-later-btn` and label "Customer wants it later"; the panel id `no-later`; the result table headers `SO number, Item, Qty, Starts from, Finishes, Delivery`; the add button id `no-later-add`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.** Third button beside "I need one earlier". The panel: one date box per line pre-filled with the quoted date, "Show the plan" (preview, `add:false`), then the table plus "Add these orders" (`add:true`, same stamp) and "Cancel". A line with no start date shows "Now" under Starts from. A row with `meets=false` is shown in red: "Cannot finish 4 days before this date; earliest finish DD-MM-YYYY". 409 → the existing stale-quote message. After add: same refresh as `addNewOrders`. Explainer line: "Customer wants it later: the order is held and started as late as it can be, so it finishes 4 days before the date you pick. Until then its machine time stays free for other orders."
- [ ] **Step 4: Run** the new test + `tests/test_role_parity.py` → PASS. Drive it once in a browser on a local instance (`uvicorn api.main:app`, local store, sample/real workbook): quote → later → preview → add; screenshot the result table and the Orders tab "Starts from" column; no console errors. Do NOT press anything that opens a native `confirm()` dialog.
- [ ] **Step 5: Commit** `feat(web): Customer wants it later on Add New Orders`.

### Task 6: Verification on the owner's real books (controller, no product code)

- [ ] Byte-identical: with no start_from anywhere, hash machine/operator/start/end/qty on every entry at a fixed plan start for Test5/Test8/Test9, clean and with WIP, on `origin/main` vs this branch → equal on every run.
- [ ] Real flow on a Test9 copy with a production-like config (`apply_operator_logic=True`, saved overlap): quote 1, 3 and 10 lines with later dates 30/60/90 days out → preview == Orders tab after add; 0 existing orders moved; 0 `STARTED_BEFORE_START_DATE`, 0 routing/qualification/batch-quantity violations; then Done and a short Optimize + apply → still 0.
- [ ] Record back-scheduling wall time per accept.
- [ ] Full suite `python3.12 -m pytest -q` green. Write results into the spec's verification section and commit.
