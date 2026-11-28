# Add New Orders: "Customer wants it later" (start-from date)

Date: 2026-11-29. Owner-approved in conversation (decisions quoted below).

## 1. Why

Add New Orders quotes a delivery date against the plan in force. A director who
wants an EARLIER date has "I need one earlier" (deep search, must-finish date,
2026-10-27). A director whose customer wants the parts LATER (quote 15-12,
customer wants 20-02) has no path. He uses "I need one earlier" and types the
later date. The search treats it as a deadline to finish *by*, the dispatcher
starts every job as soon as a machine and an operator are free, and the order
still runs in December. The screen then says "finishes December" for an order
whose SO delivery date is February. Owner: "not fine".

Optimize cannot fix this. It only re-orders jobs and never holds a machine idle
on purpose, so a free December machine still takes the February order. (Owner
asked exactly this; answered in conversation.)

What the owner wants: a later order is held back, so it is made close to its
delivery date and December capacity stays free for other orders.

## 2. Goals

- G1. A **"Customer wants it later"** button on the quote screen, next to
  "Add these orders" / "I need one earlier". Per line, the director picks a
  date later than the quoted one. The order is added at once, with no deep
  search, and **no existing order moves**.
- G2. The order gets a **start-from date**: the LATEST date from which it can
  start and still **finish at least 4 days before** its delivery date (owner:
  agreed to 4 days). Its SO delivery date is the date he typed.
- G3. **Nothing of that order is made before its start-from date in any plan.**
  This covers the plan, Done (repair), Optimize (every candidate, local and
  cloud), the published plan, the quote of later new orders, and every report
  surface (they all read the same schedule).
- G4. **The start-from date is FIXED (owner, 2026-11-29: "make it as simple as
  possible ... keep the start date fixed").** It is computed once, when the order
  is added, and never changed by the software afterwards. Before that date the
  order is simply held. From that date on it is an ordinary order: the plan,
  Done and Optimize treat it exactly like every other order, with the same
  rights and the same rules as today. The only rule is that nothing of it is
  made before its start-from date. If it later runs late, it shows as late
  the way any order does (Days Late on the Orders tab); there is no special
  warning and no automatic move. (This replaces an earlier draft in which the
  software moved the date earlier by itself; the owner withdrew it as too
  complicated.)
- G6. The Orders tab shows a **"Starts from"** column (blank for ordinary
  orders). Expected completion then reads close to the delivery date.

## 3. Non-goals

- No automatic adjustment of a start-from date, in either direction, and no
  special late warning (G4).
- No manual edit or clear of a start-from date in the UI. A direct store edit
  stays possible.
- No start-from date for existing orders or orders not added through this
  button.
- No change to the earlier-date path, the quote for ordinary orders, the
  objective, the score, or how Optimize ranks.
- No partial-day or hour-level start times: a start-from date means "from the
  first working window on that day".

## 4. Anti-goals (a failure even if it "works")

- An existing order moving because a later order was added (breaks the quote's
  core promise, CLAUDE.md 2026-09-08).
- Any plan surface showing work of that order before its start-from date.
- The software changing a start-from date after it was set.
- Different surfaces showing different dates (CLAUDE.md "one plan, one set of
  dates").

## 5. Approaches considered

- **A. Start-from date held by the engine (CHOSEN).** One new per-order field
  that sets the order's first possible start. It is honoured at the single
  ready gate every placement path already shares, and back-scheduled at quote
  time. It frees capacity, and Optimize cannot undo it.
- B. Keep scheduling as soon as possible, but label it "finishes early, delivery
  20-02". Rejected: cosmetic. December capacity stays used, and the owner said
  the December date is "not fine".
- C. Rely on the optimizer's early-completion penalty. Rejected: the optimizer
  cannot hold a machine idle, so a free December machine still takes the order
  (the owner's own question).
- D. Recalculate the start date automatically (earlier when the order would
  miss). Drafted, then withdrawn by the owner as too complicated: a builder
  check showed it would either take machine time already promised to other
  orders or, under the fixed plan, not take effect until the next Optimize.
  A fixed date has neither problem.

## 6. Design (decided parts)

### 6.1 Data
- `engine.models.Order.start_from: Optional[date]`, persisted in
  `to_json`/`from_json` (absent = None; legacy rows load unchanged).
- Threaded exactly like `must_finish_by`: `Order` → `SOLine`
  (`orderbook.active_so_lines`) → `Batch` (Rule 1) → `ppc_engine` `Order`
  (`new_engine`) → `flow_scheduler.decode`.
- `None` everywhere is **byte-identical to today**. Prove it with the same
  hash-every-entry check as the 2026-09-08 feature, on Test5/8/9, clean and
  with WIP.

### 6.2 Engine
- `decode` initialises the order's ready time to
  `max(config.plan_start, first working moment of start_from)`, not
  `config.plan_start`. This is the one gate the main loop, the frozen paths
  and the occupancy (quote) path all read. **Every placement path must be shown
  to respect it** (CLAUDE.md rule: any path that places an operation goes
  through the shared gate). Add a pure checker
  `new_engine.start_from_violations(entries, orders)` next to
  `routing_order_violations`, appended by `_report_for_book` on every plan.
- **Rule 1 never clubs** a line with a start-from date with a line with a
  different (or no) start-from date. Otherwise the held order would either hold
  back an urgent one or be pulled forward. A batch's start-from date is the
  common value of its lines.

### 6.3 Back-scheduling (once, at add time)
- Target = delivery date − 4 calendar days. Find the latest start-from date S in
  [today, target] whose plan finishes the order on or before the target.
  The plan is stage 2 against the occupancy of everything else (the quote's own
  construction, so no existing order can move). Use bisection on days, then confirm the
  chosen S by a plan run. If the result is not monotone in S, step earlier
  from the bisection result until the target is met.
- S = today (or no S meets the target) → store no start-from date. The order
  starts now and keeps the typed delivery date.
- **Lines of one accept are searched together (builder's call, told to the
  owner).** Lines of the same item in one accept share ONE start-from date (the
  earliest of their individual answers), so Rule 1 still clubs them and they
  pay one setup (the 2026-09-11 "the accept is the chain unit" rule). The joint
  search re-plans the whole accept pooled for every candidate. Lines of
  different items get their own dates, searched in a fixed order (earliest
  delivery first), each against the accept with the others' dates as already
  chosen.
- **A line left at its quoted date in a later accept (builder's call, told to
  the owner)** is re-planned with the others held back, and its new finishing
  date becomes its SO delivery date. It is shown in the result table before
  Add, so the director sees it before agreeing.

### 6.4 Endpoints / UI
- New admin endpoint (e.g. `POST /new-orders/later`) taking `{stamp, dates:
  {key: iso}}`. It refuses if the stamp is stale (409, same as
  `/new-orders/add`), and refuses a date earlier than that line's quoted
  completion (400: "use I need one earlier"). It back-schedules each line,
  verifies existing orders unmoved (the quote's own `verify_unmoved` /
  `structural_violations`) on the FINAL plan with every chosen date, saves the orders with delivery date = typed date
  and start_from = S, and queues them as one arrival group exactly as
  `/new-orders/add` does. That includes `_pin_new_orders` into the published
  plan and the `_reid_batches` prefixing.
- The quote screen gets a third button and a small panel: a date box per line
  (pre-filled with the quoted date), then a result table "Starts from /
  Finishes / Delivery" before Add. The user role keeps no access (admin-only
  tab, unchanged).
- "I need one earlier" refuses a date later than the quote and points to the
  new button. This closes the path the director used by mistake.
- Orders tab: "Starts from" column.
- `optimize_service.book_signature`, the cloud payload round-trip and
  `_plan_fingerprint` must all see start_from (a plan input; the same class as
  the 2026-08-08 stale-screen bug).

## 7. Must be measured, not assumed (builder)

- **Fixed plan interaction.** `_pin_new_orders` appends the held order's rows to
  the published plan at their (later) placed positions. Show that Done (repair)
  and an Optimize both keep every one of its jobs at or after its start-from
  date, and that it then runs like any other order.
- Run the new path through `/new-orders/quote` → later → `/run` on a copy of a
  real book at a production-like config (CLAUDE.md 2026-09-22 lesson). Do not
  rely only on tests.
- Mutation-test every load-bearing part (the gate, the Rule 1 rule, the
  earlier-only rule, the fingerprint).
- Cost: back-scheduling run time per line. Show the number.

## 8. Left to the builder

Endpoint and field names, panel copy (plain operator English, no em dashes,
matching the existing screens), the bisection bounds, test files.
