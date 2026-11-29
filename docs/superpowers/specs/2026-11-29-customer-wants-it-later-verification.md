# Customer wants it later: verification on the owner's real books

Date: 2026-11-29. Branch `customer-wants-later` at `51b6172`; base `origin/main` =
`fd4f221`, run from a temporary `git worktree` that was removed afterwards. Plan
Task 6. No product code was changed for this check.

## Inputs and method

- Stores: `harness/build_store.py` (copied unchanged from the 2026-11-11 harness)
  writes the workbook bytes, every SO line of the workbook's SO sheet as an active
  order, and a production-like config: new engine, operator logic on, overlap 88,
  consolidation window 1 day. Test5: 57 orders. Test8: 67 orders. Test9: 68 orders.
  26 machines each. One store per book, used by both commits (an order with no
  `start_from` serializes the same on both).
- Every harness copies the store into a scratch directory, removes `MONGODB_URI`,
  the Upstash variables and the cloud-optimize variables, sets throwaway login
  variables, drives the REAL API (FastAPI `TestClient` on `api.main`) and fixes the
  IST clock at 29-11-2026 07:00. The schedule is read from
  `_PLAN_CACHE["artifacts"]`, the object `/run` was built from. The plan cache is
  cleared before every `/run`. The live store was never touched.
- Python 3.12, always `-B`.

```
S=<scratch>; H=docs/superpowers/specs/2026-11-29-customer-wants-it-later-harness
python -B $H/build_store.py "<TestN.xlsx>" $S/store-tN
python -B $H/plan_hash.py $S/store-tN                     # check A, run from each commit's root
python -B $H/verify_later.py $S/store-t9 <30|60|90> --optimize   # checks B, C, D
python -B $H/verify_later.py $S/store-t8 <30|60|90>              # checks B, D
python -B $H/verify_later.py $S/store-tN 0 --edge                # check E
```

## A. The plan is identical with no start-from date anywhere

`plan_hash.py` hashes every schedule entry (batch, step, machine, operator, every
per-shift operator segment, start, end, qty, SO refs) at four stages: clean first
`/run`; after 3 punches (qty 1 on the planned first step of 3 orders, through
`POST /actuals`); after 3 more; after `POST /optimize/done`, which builds a frozen
set of 6 in-progress steps and repairs the published plan.

| Book | Stage | base fd4f221 | branch 51b6172 | entries |
|---|---|---|---|---|
| Test5 | clean | 423c38a6e13b6ea3 | same | 355 |
| Test5 | 3 punches | bf0ead073dae900c | same | 351 |
| Test5 | 6 punches | eb09b93321856d59 | same | 351 |
| Test5 | after Done, 6 frozen | 7f32149873cce4b0 | same | 353 |
| Test8 | clean | 3d5ed3b8c5234de6 | same | 414 |
| Test8 | 3 punches | 1a526c705ae6b6f4 | same | 414 |
| Test8 | 6 punches | 44475177dc8e7524 | same | 414 |
| Test8 | after Done, 6 frozen | 5dfa0795853a2b6a | same | 422 |
| Test9 | clean | 228fd74ec733abb3 | same | 425 |
| Test9 | 3 punches | c935f9a649362638 | same | 426 |
| Test9 | 6 punches | 29f47898f4fe932e | same | 426 |
| Test9 | after Done, 6 frozen | 638f286693cc5fad | same | 425 |

**12 of 12 pairs are byte-identical. PASS.**

The reported order-dependent flake, `tests/test_shop_wiring.py::test_upload_endpoint_is_gone`,
on BASE: run alone 3 times, it passed 3 of 3. In one full base suite run it also
passed (1528 passed, 3 skipped). It did not show on base in these runs, so this check
cannot say whether the flake is older than this branch. The branch full suite (below) also passed it.

## B. The real flow on Test9 and Test8

`verify_later.py` first puts work in progress on the floor (6 punches, then Done:
6 frozen steps, a published plan in force). It then runs three accepts IN A CHAIN
on the same store, each one quote → later preview (timed) → later add (timed) →
`/run`:

- 1 line: one item, wanted later.
- 3 lines: one item twice, both wanted later (the same-item pair), plus a line of
  another item that is NOT wanted later (the mixed accept).
- 10 lines: 7 items wanted later, one of them twice (a second same-item pair), plus
  2 lines not wanted later.

Every wanted line asks for its own quoted date + OFFSET days. One run per
OFFSET in {30, 60, 90} per book, so 9 accepts, 28 lines and 22 held lines per
book. Item codes come from the book's own routings (items with a CNC/VMC step),
qty 40, so the new orders do contend for the real machines. Accepts made earlier
in the chain count as existing orders for the later ones.

Results. Each cell holds the same value for all three offsets, except where noted.

| Measure | Test9 (1 / 3 / 10 lines) | Test8 (1 / 3 / 10 lines) |
|---|---|---|
| quote verified | yes / yes / yes | yes / yes / yes |
| lines given a start-from date | 1 / 2 / 8 (every wanted line) | 1 / 2 / 8 |
| lines meeting delivery − 4 days | 1 / 3 / 10 | 1 / 3 / 10 |
| (1) preview completion ≠ Orders-tab expected end after add | 0 / 0 / 0 | 0 / 0 / 0 |
| (1) add response completion ≠ Orders tab | 0 / 0 / 0 | 0 / 0 / 0 |
| (2) existing orders moved / checked | 0/68, 0/69, 0/72 | 0/67, 0/68, 0/71 |
| (3) STARTED_BEFORE_START_DATE rows | 0 / 0 / 0 | 0 / 0 / 0 |
| (3) held entries (or op segments) before 00:00 of start-from / checked | 0/8, 0/24, 0/99 | 0/8, 0/24, 0/100 |
| (3) published-plan rows of held orders before start-from | 0 / 0 / 0 | 0 / 0 / 0 |
| (4) ROUTING_ORDER_VIOLATION, OPERATOR_NOT_QUALIFIED, BATCH_QTY_SHORT | 0, 0, 0 on every accept | 0, 0, 0 on every accept |
| (5) same-item pair: start-from dates / batch ids | 1 / 1 (both pairs) | 1 / 1 (both pairs) |
| (5) every entry of the pair's batch carries both SO lines | yes | yes |
| unwanted lines given a start-from date | 0 | 0 |
| stored delivery date ≠ typed date (wanted lines) | 0 | 0 |

Totals over both books: 18 accepts, 56 lines. 0 preview mismatches, 0 existing
orders moved, 0 held entries early, 0 violation rows. **PASS.**

The held-entry check reads the schedule entries and the published plan
directly, not only the report row. It checks every entry whose SO refs include a
stored order with a start-from date, against 00:00 of that date. It also checks
each per-shift operator segment's start.

## C. After the adds on Test9: Done, then Optimize + apply

This was run on each of the three Test9 chains (offsets 30, 60 and 90), each with
11 held orders on file: `POST /optimize/done`, then `/run`, then a local Optimize
with a 15-plan budget (`_start_optimize(15, background=False)`, the pattern in
`tests/test_new_orders_later_api.py`), `_optimize_apply()`, then `/run`.

| Measure | after Done | after Optimize + apply |
|---|---|---|
| STARTED_BEFORE_START_DATE rows | 0 | 0 |
| held entries before start-from / checked | 0 / 99 | 0 / 99 |
| published-plan rows before start-from | 0 | 0 |
| routing / qualification / batch-quantity rows | 0 / 0 / 0 | 0 / 0 / 0 |

On all three runs: Optimize state `done`, new-order queue empty afterwards (the
orders are now planned in the book itself), `start_from` on all 11 stored orders
unchanged, and still 11 held orders. **PASS.**

## D. Cost (wall time)

Each figure is one HTTP call. The serial figures come from a quiet machine. The
"loaded" figures come from the runs in B, which ran 8 processes at once on 8 cores,
so they are slower.

| Book | Accept | later preview | later add |
|---|---|---|---|
| Test9 serial (offset 30) | 1 line | 0.16 s | 1.38 s |
| | 3 lines | 0.67 s | 2.60 s |
| | 10 lines | 62.5 s | 63.7 s |
| Test8 serial (offset 30) | 1 line | 0.17 s | 1.38 s |
| | 3 lines | 0.60 s | 1.88 s |
| | 10 lines | 60.1 s | 61.6 s |
| Test9 / Test8 loaded | 10 lines | 105 to 119 s / 86 to 106 s | 109 to 116 s / 95 to 111 s |

The add also re-runs the back-scheduling, so it costs about one preview plus a
pin and a plan (about 1 to 2 s).

**Surprising:** the cost grows much faster than the number of lines. 3 lines take
under 1 s, but 10 lines (8 wanted, 7 item groups) take about 60 s per call, and a
director pays it twice (preview, then add). The likely cause is that each item
group is bisected against the whole pooled accept, and every candidate also
re-checks the groups already decided. This is not a correctness defect, but the
owner should know that a 10-line "later" accept takes about a minute on each press.
The 15-plan local Optimize in C took about 1,340 to 1,390 s, under the 8-way load.

## E. A date 1 to 3 days after the quote

One accept of 3 lines (3 items) asking for quote + 1, + 2 and + 3 days, on Test9
and on Test8 (with work in progress, as in B).

| Book | +1 day | +2 days | +3 days | existing moved |
|---|---|---|---|---|
| Test9 | no start-from, delivery = typed, Orders tab = preview | same | same | 0 / 68 |
| Test8 | same | same | same | 0 / 67 |

Preview and stored `start_from` were both null on all 6 lines. **PASS.**

## Branch full suite

`python -B -m pytest -q` on `51b6172`, one run: **1584 passed, 3 skipped, 0 failed**
(the flake test passed here too). Base `fd4f221`: 1528 passed, 3 skipped.

## What was NOT run

- The cloud (GitHub Actions / Oracle) Optimize path. Only the local Optimize was
  run. The payload round-trip of `start_from` is covered by unit tests only.
- A browser. Every step went through HTTP via `TestClient`.
- A held order's later life after its start-from date passes (it would need a
  clock moved forward by weeks, with punches on held steps).
- Test5 for checks B to E (A covers Test5).

## Final review fixes (2026-11-29, after `f148dbe`)

Five findings of the whole-branch review fixed, each with a test that fails when
the fix is reverted (7 mutations, each reverted individually with `python3.12 -B`,
7 of 7 caught):

1. Delay report: a held order's stretch from plan start to 00:00 of its start-from
   date is one `HELD (customer wants it later)` row, counted as occupied (never
   re-billed as idle / waiting), with its own summary column
   `Held (customer wants it later) (days)` and its own xlsx fill. Accounting still
   closes. The report reads `start_from` from the plan's own SO lines.
2. A line left at its quoted date is not sent by the page and is treated as not
   wanted by the server; nothing later at all is refused on both sides with
   "Pick a later date for at least one line."
3. The preview captures the dates before the request and stores that same object.
4. The later path caches its computed results in process memory (last 4), keyed on
   (stamp, drafts, effective wanted dates); Add reuses the preview's result.
5. The stamp is re-checked immediately before anything is saved (409, nothing
   written).

Re-run of `verify_later.py <store-t9> 30` (Test9, serial, quiet machine):

| Accept | later preview | later add (was) | preview vs Orders tab | existing moved |
|---|---|---|---|---|
| 1 line | 0.18 s | 1.31 s (1.38 s) | 0 | 0 / 68 |
| 3 lines | 0.69 s | 1.35 s (2.60 s) | 0 | 0 / 69 |
| 10 lines | 70.4 s | **1.91 s (63.7 s)** | 0 | 0 / 72 |

Every other check in that run held: 0 entries or published rows before a
start-from date, 0 routing / qualification / batch-quantity rows, same-item pair
one start-from date and one batch. The first press of a 10-line accept still costs
about a minute; the second press (Add) now costs a pin and a plan.

Suite on the fix commit: 1595 passed, 3 skipped, 0 failed.

## Live-store copy (2026-11-29, before push)

READ-ONLY copy of the live Atlas store into a scratch LocalStore (`find()` only; nothing
written back): 63 active orders, 242 completed, 2,145 punches, a 600-row published plan,
12 frozen steps, a new-order queue of 10 arrival groups, 1 machine break. Harnesses
`plan_hash.py` and `verify_later.py` (this folder) pointed at the copy, clock 29-11-2026 07:00.

- Identity, base fd4f221 vs head 536d93e, no held order: 4 of 4 stages identical
  (clean, +3 punches, +6 punches, after Done with 18 frozen steps).
- Real flow, chains of 1 / 3 / 10 lines at +30 / +60 / +90 days (9 accepts, 42 lines,
  incl. same-item pairs and unwanted lines): preview vs Orders tab 0 mismatches, add vs
  Orders tab 0; existing orders moved 0 (62-66 checked per accept); every accept verified;
  every wanted line meets its date; same-item pairs one start date, one batch; unwanted
  lines never held; stored delivery = typed date; held-work entries before their start
  date 0 (104 entries checked), published rows before it 0; routing / qualification /
  batch-quantity rows 0.
- After Done and after a local Optimize + apply (+30 chain, 11 held orders): all of the
  above still 0, queue cleared, start dates unchanged.
- Dates 1-3 days after the quote: no start date, delivery = typed date, Orders tab =
  preview, 0 existing orders moved.
- Time, live book: preview 0.4 s (1 line), 0.9 s (3 lines), 36-43 s (10 lines); add after
  a preview 0.8-1.0 s at every size.
