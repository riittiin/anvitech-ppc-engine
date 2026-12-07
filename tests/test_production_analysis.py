"""Production analysis report (2026-10-03): the owner's "Format Production
analysis" sheet, columns B..S + U..X, computed from Daily Entry punches.

Formulas (Sheet1, with the owner's 2026-10-06 setting rule, his 2026-11-29
downtime rule, his 2026-12-05 no-operator rule and his 2026-12-07 rule moving
setting time out of what he earned and into the time he is judged on):
    U Planned qty          = H / G
    V Total actual qty     = I + J
    W Overall productivity = V x G / H
    X Operator efficiency  = (V x G) / (H - downtime out - setting out)
      setting out    = the standard setting time where an actual one was typed
                       (blank standard = 90), else 0: taken OUT of the time he is
                       judged on, never credited as work
      downtime out   = no power + no operator + breakdown + tool problem + no load
                       + other work done (no operator joined on 2026-12-05):
                       taken OUT of the time he is judged on, never credited as work
"""
from datetime import date
import io

import pytest

from engine import production_analysis as pa
from engine.models import Actual


# --- the formulas ---------------------------------------------------------- #
def test_the_four_columns_follow_the_sheet():
    # G=5, H=330, I=40 OK, J=2 rejected, 90 setting out, 30 downtime.
    planned, total, prod, eff = pa.metrics(5, 330, 40, 2, 90, 30)
    assert planned == pytest.approx(66)                 # 330 / 5
    assert total == 42                                  # 40 + 2
    assert prod == pytest.approx(42 / 66)               # V / U = V x G / H
    assert eff == pytest.approx(42 * 5 / (330 - 30 - 90))


def _set(actual, std=90.0, **kw):
    return Actual(so_no="S", item_code="I", entry_date=date(2026, 10, 5), qty_produced=0,
                  cycle_time_min=5, shift_minutes=630, std_setup_min=std,
                  actual_setup_min=actual, **kw)


def test_setting_out_is_the_standard_only_when_a_setup_was_typed():
    """Owner, 2026-10-06: a setup typed takes the STANDARD out, slower or faster;
    a job run on in continuation (no actual typed) takes none out; a blank
    standard takes the default 90 out."""
    assert pa.setting_out(_set(120)) == 90            # slower: the extra 30 is his
    assert pa.setting_out(_set(60)) == 90             # faster: still the standard
    assert pa.setting_out(_set(0)) == 0               # continuation: no setup typed
    assert pa.setting_out(_set(120, std=0)) == 90     # blank standard: the default
    assert pa.setting_out(_set(120, std=0), default=75) == 75
    assert pa.setting_out(_set(120, std=45)) == 45    # a typed standard wins


def test_downtime_out_is_all_six_kinds_including_no_operator():
    """Owner: no power, breakdown, tool problem, no load, other work done
    (2026-11-29) and no operator (2026-12-05) all come OUT of his time."""
    a = _set(0, no_power_min=10, no_operator_min=20, machine_breakdown_min=30,
             tool_problem_min=40, no_load_min=50, other_work_min=60)
    assert pa.downtime_out(a) == 10 + 20 + 30 + 40 + 50 + 60


def test_the_owners_worked_example():
    """630 available, 100 pcs x 4 min, standard setting 90 typed as 120 actual,
    no power 30, no operator 20: earned 400, judged on 630 - 30 - 20 - 90 = 490
    -> 81.6% (owner, 2026-12-07: setting comes out of his time, no longer added
    to what he earned, which read (400 + 90) / 580 = 84.5%); productivity
    400 / 630 = 63.5%."""
    a = _line("A", 100, 4.0, mins=630, setup=120, std_setup_min=90,
              no_power_min=30, no_operator_min=20)
    (row,) = pa.shift_rows([a], None, 2026, 10, WORKING)
    assert row["Setting time taken out in Min"] == 90
    assert row["Downtime taken out in Min"] == 50
    assert row["Minutes judged on"] == 490
    assert row["No operator (in Min)"] == 20
    assert row["Standard minutes earned"] == 400
    assert "Operator minutes earned" not in row
    assert row["Operator efficiency"] == pytest.approx(400 / 490 * 100, abs=0.05)
    assert row["Overall Productivity"] == pytest.approx(63.5, abs=0.05)


def test_nothing_to_divide_by_is_blank_never_zero():
    assert pa.metrics(None, 600, 10, 0, 0, 0)[0] is None      # no cycle time
    assert pa.metrics(None, 600, 10, 0, 0, 0)[3] is None
    assert pa.metrics(5, 0, 10, 0, 0, 0)[2] is None           # no minutes entered
    assert pa.metrics(5, 0, 10, 0, 90, 40)[3] is None


def test_ok_qty_is_produced_minus_rejected():
    """The order book has always counted good = produced - rejected, so a punch's
    OK qty (I) is produced - rejected and Total actual (V) is produced."""
    a = Actual(so_no="S", item_code="I", entry_date=date(2026, 9, 1),
               qty_produced=50, qty_rejected=5, cycle_time_min=2, shift_minutes=600)
    row = pa.report_row(a)
    assert row["Actual OK Qty"] == 45
    assert row["Rejected qty"] == 5
    assert row["Total Actual Qty"] == 50


def test_new_fields_round_trip_and_legacy_rows_default():
    a = Actual(so_no="S", item_code="I", entry_date=date(2026, 9, 1), machine="CNC1",
               cycle_time_min=4.5, shift_minutes=330, std_setup_min=90)
    b = Actual.from_json(a.to_json())
    assert (b.machine, b.cycle_time_min, b.shift_minutes, b.std_setup_min) == ("CNC1", 4.5, 330, 90)
    legacy = {k: v for k, v in a.to_json().items()
              if k not in ("machine", "cycle_time_min", "shift_minutes", "std_setup_min")}
    c = Actual.from_json(legacy)
    assert (c.machine, c.cycle_time_min, c.shift_minutes, c.std_setup_min) == ("", None, 0.0, 0.0)


def test_report_columns_match_the_sheet_order():
    assert pa.REPORT_COLUMNS[0] == "Date" and pa.REPORT_COLUMNS[1] == "Machine"
    assert pa.REPORT_COLUMNS[-5:] == ("Planned qty", "Total Actual Qty",
                                      "Setting time taken out in Min",
                                      "Downtime taken out in Min",
                                      "Standard minutes earned")
    assert "Rate" not in pa.REPORT_COLUMNS
    # Per-line percentages are misleading (owner, 2026-10-04): never on an entry row.
    assert "Operator efficiency" not in pa.REPORT_COLUMNS
    assert not any("Productivity" in c for c in pa.REPORT_COLUMNS)


# --- shift and month totals (owner, 2026-10-04) ----------------------------- #
WORKING = {"1st shift": 630, "2nd shift": 570}     # meal breaks taken out
def _line(item, qty, ct, mins=660, setup=0.0, op="Operator A", day=5, shift="1st shift",
          machine="CNC1", **kw):
    return Actual(so_no="S", item_code=item, entry_date=date(2026, 10, day), shift=shift,
                  operator=op, process="CNC FIRST SIDE", qty_produced=qty,
                  cycle_time_min=ct, shift_minutes=mins, actual_setup_min=setup,
                  machine=machine, **kw)


def test_a_full_shift_on_three_items_is_one_hundred_percent_not_three_small_ones():
    """The owner's example: set up A, run A, set up B, run B, set up C, run C,
    filling the 660-minute shift exactly, every setup on its standard. Each line
    on its own reads far below 100% because the floor types the whole shift on
    every line; the shift is 100%."""
    lines = [_line("A", 30, 4.0, setup=90, std_setup_min=90),     # 90 + 120 = 210
             _line("B", 20, 6.0, setup=90, std_setup_min=90),     # 90 + 120 = 210
             _line("C", 25, 2.4, setup=180, std_setup_min=180)]   # 180 + 60 = 240 -> 660
    for a in lines:
        (_, _, _, eff), _ = pa.actual_metrics(a)
        assert eff < 0.4                          # what a per-line column would show
    (row,) = pa.shift_rows(lines, None, 2026, 10)
    assert row["Entries"] == 3
    assert row["Minutes available in shift"] == 660       # counted ONCE, not 3 x 660
    assert row["Actual setting time in Min"] == 360
    assert row["Setting time taken out in Min"] == 360
    assert row["Standard minutes earned"] == 300
    assert row["Minutes judged on"] == 300                 # 660 - 360 setting
    assert row["Operator efficiency"] == 100.0
    assert row["Overall Productivity"] == pytest.approx(300 / 660 * 100, abs=0.05)


def test_one_line_shift_matches_the_sheet_formula():
    a = _line("A", 42, 5, mins=330, setup=100, no_power_min=30)
    (_, _, prod, eff), _ = pa.actual_metrics(a)
    (row,) = pa.shift_rows([a], None, 2026, 10)
    assert row["Operator efficiency"] == pytest.approx(eff * 100, abs=0.05)
    assert row["Overall Productivity"] == pytest.approx(prod * 100, abs=0.05)


def test_shifts_are_split_by_day_shift_and_operator():
    acts = [_line("A", 10, 6), _line("B", 10, 6, op="Operator B"),
            _line("A", 10, 6, shift="2nd shift", mins=600), _line("A", 10, 6, day=6)]
    rows = pa.shift_rows(acts, None, 2026, 10)
    assert len(rows) == 4
    assert all(r["Entries"] == 1 for r in rows)


def test_the_month_adds_minutes_and_never_averages_percentages():
    """Shift 1: 600 earned in 600 minutes (100%). Shift 2, a half shift of 300
    minutes: 60 earned, judged on 300 - 90 standard setting = 210 (28.6%; the
    setup took 300). Averaging the percentages gives 64.3%; the month is
    660 / 810 = 81.5%."""
    acts = [_line("A", 100, 6.0, mins=600, day=5),                          # 600 / 600
            _line("A", 10, 6.0, mins=300, setup=300, std_setup_min=90, day=6)]  # 150 / 300
    (row,) = pa.operator_month_rows(acts, None, 2026, 10)
    assert row["Shifts worked"] == 2 and row["Shifts counted"] == 2
    assert row["Minutes available in shift"] == 900
    assert row["Standard minutes earned"] == 660
    assert row["Minutes judged on"] == 810
    # 660 / 810 = 81.5%; averaging 100% and 28.6% would give 64.3%.
    assert row["Operator efficiency"] == pytest.approx(660 / 810 * 100, abs=0.05)
    assert row["Overall Productivity"] == pytest.approx(660 / 900 * 100, abs=0.05)


def test_a_shift_with_a_missing_cycle_time_has_no_figure_and_leaves_the_month():
    acts = [_line("A", 100, 6.0, mins=600, day=5),
            _line("A", 50, 6.0, mins=600, day=6), _line("B", 50, None, mins=600, day=6)]
    shifts = pa.shift_rows(acts, None, 2026, 10)
    day2 = next(r for r in shifts if r["Date"] == "06-10-2026")
    assert day2["Operator efficiency"] is None
    assert "no cycle time" in day2["Note"]
    (month,) = pa.operator_month_rows(acts, None, 2026, 10)
    assert month["Shifts worked"] == 2 and month["Shifts counted"] == 1
    assert month["Operator efficiency"] == 100.0
    assert "1 shift left out" in month["Note"]


def test_minutes_typed_once_per_line_are_counted_once():
    acts = [_line("A", 50, 6.0, mins=600), _line("B", 50, 6.0, mins=600)]
    (row,) = pa.shift_rows(acts, None, 2026, 10)
    assert row["Minutes available in shift"] == 600
    assert row["Operator efficiency"] == 100.0
    assert row["Note"] == ""


def test_month_rows_sort_best_first_and_no_figure_last():
    acts = [_line("A", 50, 6.0, mins=600, op="Low"), _line("A", 100, 6.0, mins=600, op="High"),
            _line("A", 100, None, mins=600, op="Blank")]
    assert [r["Operator"] for r in pa.operator_month_rows(acts, None, 2026, 10)] == \
        ["High", "Low", "Blank"]


def test_a_shift_never_counts_its_meal_break():
    """Lunch 13:00-13:30 / dinner 22:00-22:30 (owner, 2026-10-04): a line typed
    with the old full shift (660 / 600) counts 630 / 570; fewer minutes typed
    (a half shift) count as typed."""
    full = [_line("A", 105, 6.0, mins=660)]                       # 630 earned
    (row,) = pa.shift_rows(full, None, 2026, 10, WORKING)
    assert row["Minutes entered"] == 660
    assert row["Working minutes in shift (after break)"] == 630
    assert row["Minutes available in shift"] == 630
    assert row["Operator efficiency"] == 100.0
    assert "630 working minutes" in row["Note"]
    assert "smaller of 660 entered and 630 working minutes" in row["Working"]
    night = [_line("A", 95, 6.0, mins=600, shift="2nd shift")]    # 570 earned
    assert pa.shift_rows(night, None, 2026, 10, WORKING)[0]["Operator efficiency"] == 100.0
    half = [_line("A", 50, 6.0, mins=300)]
    (h,) = pa.shift_rows(half, None, 2026, 10, WORKING)
    assert h["Minutes available in shift"] == 300 and h["Operator efficiency"] == 100.0
    (e,) = pa.monthly_rows(full, None, 2026, 10, WORKING)
    assert e["Planned qty"] == 105                                # 630 / 6, not 660 / 6


def test_the_daily_entry_form_defaults_to_working_minutes():
    import api.main as m
    from engine.config import Config
    assert m._shift_minutes(Config(scheduler="new")) == WORKING


def test_the_daily_entry_list_no_longer_shows_the_calculated_columns():
    row = _line("A", 10, 6.0).as_row()
    for gone in ("Planned Qty", "Total Actual Qty", "Overall Productivity", "Operator Efficiency"):
        assert gone not in row
    assert row["Cycle Time (min)"] == 6.0 and row["Minutes Available"] == 660


# --- the API ---------------------------------------------------------------- #
pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from engine import book_store  # noqa: E402
from engine.models import Order  # noqa: E402
from tests.sample_workbook import build_sample_bytes, ITEM_A  # noqa: E402

DAY = "2026-10-03"   # the report's first day (REPORT_START), and never in the future


def _api():
    import importlib
    import api.main as m
    importlib.reload(m)
    book_store.save_masters_bytes(build_sample_bytes())
    book_store.add_orders([Order("SO1", ITEM_A, ITEM_A, 100, date(2026, 12, 1))])
    c = TestClient(m.app)
    c.post("/login", data={"username": "anvitech", "password": "1930rail"})
    return m, c


def _post(c, **kw):
    body = dict(so_no="SO1", item_code=ITEM_A, entry_date=DAY, shift="1st shift",
                process="BANDSAW", operator="Operator One", qty_produced=10)
    body.update(kw)
    return c.post("/actuals", json=body)


def test_save_snapshots_the_cycle_time_from_the_process_master():
    _, c = _api()
    r = _post(c, machine="BS1", shift_minutes=330, cycle_time_min=999)  # browser value ignored
    assert r.status_code == 200, r.text
    a = book_store.load_actuals()[-1]
    assert a.cycle_time_min == 3.0          # BANDSAW's cycle time in the sample master
    assert a.machine == "BS1" and a.shift_minutes == 330


def test_standard_setting_time_defaults_by_machine_kind():
    _, c = _api()
    assert _post(c, machine="BS1", qty_produced=5).status_code == 200
    assert book_store.load_actuals()[-1].std_setup_min == 0.0        # manual station
    assert _post(c, process="CNC OS", machine="CNC1", qty_produced=5).status_code == 200
    assert book_store.load_actuals()[-1].std_setup_min == 90.0       # CNC
    assert _post(c, process="CNC OS", machine="CNC1", qty_produced=0,
                 std_setup_min=120).status_code == 200
    assert book_store.load_actuals()[-1].std_setup_min == 120.0      # typed value kept


def test_an_unknown_machine_is_refused():
    _, c = _api()
    r = _post(c, machine="CNC77")
    assert r.status_code == 400 and "machine list" in r.text


def test_items_feeds_the_form_its_defaults():
    _, c = _api()
    body = c.get("/items").json()
    assert body["shift_minutes"] == {"1st shift": 660, "2nd shift": 600}
    info = body["items"][ITEM_A]["process_info"]
    assert info["BANDSAW"] == {"cycle_time": 3.0, "machines": ["BS1"]}
    assert info["CNC OS"]["machines"] == ["CNC1", "CNC2"]
    setups = {m["id"]: m["std_setup_min"] for m in body["machines"]}
    assert setups["CNC1"] == 90 and setups["BS1"] == 0


def test_monthly_report_json_and_excel():
    _, c = _api()
    _post(c, machine="BS1", shift_minutes=330, qty_produced=12, qty_rejected=2,
          actual_setup_min=0, no_power_min=30)
    _post(c, machine="BS1", shift_minutes=330, qty_produced=8)
    r = c.get("/production-analysis", params={"year": 2026, "month": 10})
    assert r.status_code == 200
    body = r.json()
    e1, e2 = body["entries"]["rows"]
    assert e1["Machine"] == "BS1" and e1["Cycle time in Min"] == 3.0
    assert e1["Planned qty"] == 110                          # 330 / 3
    assert e1["Total Actual Qty"] == 12                      # 10 OK + 2 rejected
    assert e1["Standard minutes earned"] == 36               # 12 x 3
    (shift,) = body["shifts"]["rows"]                        # both lines, one shift
    assert shift["Entries"] == 2 and shift["Minutes available in shift"] == 330
    assert shift["Standard minutes earned"] == 60            # (12 + 8) x 3
    assert shift["Downtime taken out in Min"] == 30          # the 30 min no power
    assert shift["Minutes judged on"] == 300                 # 330 - 30
    assert "Operator minutes earned" not in shift            # downtime is not earned
    assert shift["Operator efficiency"] == pytest.approx(60 / 300 * 100, abs=0.05)
    (op,) = body["operators"]["rows"]
    assert op["Operator"] == "Operator One"
    assert op["Operator efficiency"] == shift["Operator efficiency"]
    empty = c.get("/production-analysis", params={"year": 2026, "month": 9}).json()
    assert empty["entries"]["rows"] == [] and empty["operators"]["rows"] == []

    x = c.get("/production-analysis.xlsx", params={"year": 2026, "month": 10})
    assert x.status_code == 200
    from openpyxl import load_workbook
    from engine import production_analysis_xlsx as pax
    values = load_workbook(io.BytesIO(x.content), data_only=True)
    formulas = load_workbook(io.BytesIO(x.content))
    assert values.sheetnames == ["Production analysis", "Operator efficiency",
                                 "How it is calculated"]
    month_col = 2 + pa.MONTH_COLUMNS.index("Operator efficiency")
    assert values["Operator efficiency"].cell(row=7, column=month_col).value == \
        pytest.approx(60 / 300, abs=0.001)
    # Transparent: every calculated cell is a formula over the cells it comes from.
    f = formulas["Operator efficiency"].cell(row=7, column=month_col).value
    assert f.startswith("=IF(") and "/" in f
    sd = formulas["Production analysis"]
    vd = values["Production analysis"]
    col = lambda name: 2 + pax.DETAIL_COLUMNS.index(name)
    assert sd["B6"].value == "Date" and sd["C6"].value == "Machine"
    # Two lines, two rows, nothing else: both carry the shift's figure.
    assert vd.max_row == 8
    earned = sd.cell(row=7, column=col("Standard minutes earned"))
    assert earned.value.startswith("=IF(ISNUMBER(")
    for r in (7, 8):
        assert vd.cell(row=r, column=col("Operator efficiency")).value == \
            pytest.approx(60 / 300, abs=0.001)
        assert vd.cell(row=r, column=col("Overall Productivity")).value == \
            pytest.approx(60 / 330, abs=0.001)
        assert vd.cell(row=r, column=col("Shift minutes available")).value == 330
        assert sd.cell(row=r, column=col("Operator efficiency")).value.startswith("=IF(")
    assert vd.cell(row=7, column=col("Actual OK Qty")).value == 10
    assert vd.cell(row=8, column=col("Actual OK Qty")).value == 8
    assert vd.cell(row=7, column=col("Shift minutes (first row of shift)")).value == 330
    assert vd.cell(row=8, column=col("Shift minutes (first row of shift)")).value is None


# --- downtime comes out of his time, never into his earnings (owner, 2026-11-29) --- #
def test_downtime_never_raises_efficiency():
    """Half the shift lost to a power cut, 300 earned in the other half: judged on
    the 315 minutes he could work, 95.2%. Crediting the downtime as earned work
    would have read (300 + 315) / 630 = 97.6%."""
    a = _line("A", 50, 6.0, mins=630, no_power_min=315)
    (row,) = pa.shift_rows([a], None, 2026, 10, WORKING)
    assert row["Standard minutes earned"] == 300
    assert row["Minutes judged on"] == 315
    assert row["Operator efficiency"] == pytest.approx(300 / 315 * 100, abs=0.05)
    assert row["Overall Productivity"] == pytest.approx(300 / 630 * 100, abs=0.05)


def test_the_agreed_example():
    """Owner's agreed example: 480 earned, one setup (standard 90), 30 min
    breakdown, 20 min other work, 630 shift. Other work done is downtime (owner,
    2026-11-29) and setting comes out of his time (owner, 2026-12-07):
    480 / (630 - 30 - 20 - 90) = 480 / 490 = 98.0%."""
    lines = [_line("A", 40, 6.0, mins=630, setup=100, std_setup_min=90),
             _line("B", 30, 8.0, mins=630, machine_breakdown_min=30, other_work_min=20)]
    (row,) = pa.shift_rows(lines, None, 2026, 10, WORKING)
    assert row["Downtime taken out in Min"] == 50
    assert row["Standard minutes earned"] == 480
    assert row["Minutes judged on"] == 490
    assert row["Operator efficiency"] == pytest.approx(480 / 490 * 100, abs=0.05)


def test_each_downtime_kind_comes_out_no_operator_included():
    base = pa.shift_rows([_line("A", 50, 6.0, mins=600)], None, 2026, 10)[0]
    assert base["Operator efficiency"] == 50.0                     # 300 / 600
    for f in ("no_power_min", "no_operator_min", "machine_breakdown_min", "tool_problem_min",
              "no_load_min", "other_work_min"):
        (r,) = pa.shift_rows([_line("A", 50, 6.0, mins=600, **{f: 100})], None, 2026, 10)
        assert r["Operator efficiency"] == 60.0, f                 # 300 / 500
        assert r["Standard minutes earned"] == 300, f
        assert r["Overall Productivity"] == 50.0, f                # 300 / 600: no credit


def test_a_shift_lost_entirely_to_downtime_has_no_figure_and_leaves_the_month():
    acts = [_line("A", 100, 6.0, mins=600, day=5),
            _line("A", 0, 6.0, mins=600, day=6, machine_breakdown_min=600)]
    day2 = next(r for r in pa.shift_rows(acts, None, 2026, 10) if r["Date"] == "06-10-2026")
    assert day2["Operator efficiency"] is None and day2["Counted in the month"] == "No"
    assert "take up the whole shift" in day2["Note"]
    (month,) = pa.operator_month_rows(acts, None, 2026, 10)
    assert month["Shifts counted"] == 1 and month["Operator efficiency"] == 100.0


def test_the_month_divides_by_the_minutes_judged_on():
    acts = [_line("A", 100, 6.0, mins=600, day=5),                     # 600 / 600
            _line("A", 25, 6.0, mins=600, day=6, no_load_min=300)]     # 150 / 300
    (month,) = pa.operator_month_rows(acts, None, 2026, 10)
    assert month["Minutes available in shift"] == 1200
    assert month["Downtime taken out in Min"] == 300
    assert month["Minutes judged on"] == 900
    assert month["Operator efficiency"] == pytest.approx(750 / 900 * 100, abs=0.05)
    assert month["Overall Productivity"] == pytest.approx(750 / 1200 * 100, abs=0.05)


def _mixed_month():
    """Several lines per shift, a second operator, a 2nd shift, a shift left out
    for a missing cycle time, and a shift under the meal-break cap."""
    return [_line("A", 30, 4.0, setup=120, std_setup_min=90, no_operator_min=25),
            _line("B", 20, 6.0, setup=90, other_work_min=15),
            _line("C", 25, 2.4, setup=60, std_setup_min=180),
            _line("A", 50, 6.0, mins=600, op="Operator B", shift="2nd shift"),
            _line("A", 10, 6.0, day=6), _line("D", 5, None, day=6),
            _line("A", 10, 6.0, op="Operator B", day=6, no_power_min=60),
            _line("A", 20, 6.0, mins=300, op="Operator C"),
            _line("A", 20, 6.0, mins=600, op="Operator C", day=7, machine_breakdown_min=120,
                  tool_problem_min=30),
            _line("A", 0, 6.0, mins=300, op="Operator D", day=7, no_power_min=300)]


def _tables(acts, wk=WORKING):
    return {"operators": {"rows": pa.operator_month_rows(acts, None, 2026, 10, wk)},
            "shifts": {"rows": pa.shift_rows(acts, None, 2026, 10, wk)},
            "entries": {"rows": pa.monthly_rows(acts, None, 2026, 10, wk)}}


def _recalculate(data):
    """(formulas workbook, cached-values workbook, pycel compiler that must
    RECALCULATE: openpyxl's re-save drops every stored value)."""
    pycel = pytest.importorskip("pycel")
    import pycel.excellib as xl
    if not hasattr(xl, "counta"):           # pycel lacks COUNTA: Excel's meaning
        def counta(*args):
            flat = []
            for a in args:
                flat.extend(v for r in a for v in r) if isinstance(a, tuple) else flat.append(a)
            return sum(1 for v in flat if v not in (None, ""))
        xl.counta = counta
    import tempfile, os
    from openpyxl import load_workbook
    d = tempfile.mkdtemp()
    path = os.path.join(d, "r.xlsx")
    open(path, "wb").write(data)
    wf, wv = load_workbook(path), load_workbook(path, data_only=True)
    bare = os.path.join(d, "bare.xlsx")
    wf.save(bare)
    return wf, wv, pycel.ExcelCompiler(filename=bare)


def _pct_cell(v):
    return "-" if v is None else pytest.approx(v / 100.0, abs=0.0005)


DETAIL_HEADERS = [
    "Date", "Machine", "Shift", "Operator", "Item description", "Item code", "Process",
    "Cycle time in Min", "Minutes available in shift", "Actual OK Qty", "Rejected qty",
    "Std. setting time in Min", "Actual setting time in Min", "No power (in Min)",
    "No operator (in Min)", "Machine Breakdown (in Min)", "Tool problem (in Min)",
    "Other work done (in Min)", "No Load (in Min)", "Remarks", "Planned qty",
    "Total Actual Qty", "Overall Productivity", "Operator efficiency",
    "Working minutes in shift (after break)", "Setting time taken out in Min",
    "Downtime taken out in Min",
    "Standard minutes earned",
    "Shift minutes available", "Shift minutes judged on", "Shift minutes (first row of shift)",
    "Counted in the month", "Note",
]


def _detail(data):
    from openpyxl import load_workbook
    wv = load_workbook(io.BytesIO(data), data_only=True)
    ws = wv["Production analysis"]
    heads = [ws.cell(row=6, column=c).value for c in range(2, ws.max_column + 1)]
    rows = [{h: ws.cell(row=r, column=2 + j).value for j, h in enumerate(heads)}
            for r in range(7, ws.max_row + 1)]
    return wv, heads, rows


def test_the_workbook_has_three_sheets_the_owners_format_first():
    from engine import production_analysis_xlsx as pax
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(pax.build(2026, 10, _tables(_mixed_month()))))
    assert wb.sheetnames == ["Production analysis", "Operator efficiency",
                             "How it is calculated"]
    ws = wb["Production analysis"]
    assert ws["B1"].value == "Monthly production analysis"
    assert ws["B3"].value == "Month -year" and ws["C3"].value == "10-2026"


def test_the_flat_sheet_headers_follow_the_owners_format():
    from engine import production_analysis_xlsx as pax
    assert list(pax.DETAIL_COLUMNS) == DETAIL_HEADERS
    _, heads, _ = _detail(pax.build(2026, 10, _tables(_mixed_month())))
    assert heads == DETAIL_HEADERS


def test_one_row_per_entry_and_every_row_carries_its_shifts_figure():
    from engine import production_analysis_xlsx as pax
    tables = _tables(_mixed_month())
    wv, _, rows = _detail(pax.build(2026, 10, tables))
    entries = tables["entries"]["rows"]
    assert len(rows) == len(entries) == len(_mixed_month())      # no extra rows
    for r, e in zip(rows, entries):
        for name in ("Date", "Shift", "Operator", "Item code", "Process", "Actual OK Qty"):
            assert r[name] == e[name], name
    shifts = {(s["Date"], s["Shift"], s["Operator"]): s for s in tables["shifts"]["rows"]}
    assert len(shifts) == 7
    firsts = set()
    for r in rows:
        key = (r["Date"], r["Shift"], r["Operator"])
        s = shifts[key]
        assert r["Overall Productivity"] == _pct_cell(s["Overall Productivity"])
        assert r["Operator efficiency"] == _pct_cell(s["Operator efficiency"])
        assert r["Shift minutes available"] == (s["Minutes available in shift"] or 0)
        assert r["Counted in the month"] == s["Counted in the month"]
        assert (r["Note"] or "") == s["Note"]
        if key not in firsts:
            firsts.add(key)
            assert r["Shift minutes (first row of shift)"] == r["Shift minutes available"]
        else:
            assert r["Shift minutes (first row of shift)"] is None
    month = wv["Operator efficiency"]
    for k, want in enumerate(tables["operators"]["rows"]):
        for j, name in enumerate(pa.MONTH_COLUMNS):
            got = month.cell(row=7 + k, column=2 + j).value
            if name in pa.PCT_COLUMNS:
                assert got == _pct_cell(want[name]), (k, name)
            elif name == "Note":
                assert (got or "") == want[name], (k, name)
            else:
                assert got == (want[name] or 0 if isinstance(want[name], (int, float))
                               or want[name] is None else want[name]), (k, name)


def test_the_flat_sheet_looks_like_the_owners_format():
    """Owner, 2026-10-17: plain rows, normal height, nothing bold, no total rows;
    Date..Operator stay in view; a filter on the header; no green triangles."""
    from engine import production_analysis_xlsx as pax
    from openpyxl import load_workbook
    import zipfile
    data = pax.build(2026, 10, _tables(_mixed_month()))
    wb = load_workbook(io.BytesIO(data))
    for name in ("Production analysis", "Operator efficiency"):
        ws = wb[name]
        for r in range(7, ws.max_row + 1):
            assert ws.row_dimensions[r].height is None, (name, r)
            for cell in ws[r]:
                assert not cell.font.b, (name, cell.coordinate)
                assert not cell.alignment.wrap_text, (name, cell.coordinate)
    ws = wb["Production analysis"]
    assert ws.freeze_panes == "F7"                       # right of Operator (E)
    last = ws.cell(row=6, column=1 + len(DETAIL_HEADERS)).column_letter
    assert ws.auto_filter.ref == f"B6:{last}{ws.max_row}"
    col = lambda name: 2 + DETAIL_HEADERS.index(name)
    for name in pa.PCT_COLUMNS:
        head = ws.cell(row=6, column=col(name))
        assert "for the whole shift" in head.comment.text
        assert ws.cell(row=7, column=col(name)).number_format.endswith("%")
    assert ws["B1"].font.name == "Times New Roman" and ws["B1"].font.b
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for n in ("xl/worksheets/sheet1.xml", "xl/worksheets/sheet2.xml"):    # the tables
                assert b'numberStoredAsText="1"' in z.read(n), n


def test_the_month_counts_each_shift_once():
    """Recalculate the month sheet from scratch: with three lines in one shift,
    a SUMIFS that added each line's minutes available would triple them."""
    from engine import production_analysis_xlsx as pax
    tables = _tables(_mixed_month())
    wf, _, xc = _recalculate(pax.build(2026, 10, tables))
    month = wf["Operator efficiency"]
    for k, want in enumerate(tables["operators"]["rows"]):
        for j, name in enumerate(pa.MONTH_COLUMNS):
            cell = month.cell(row=7 + k, column=2 + j)
            if cell.data_type != "f":
                continue
            got = xc.evaluate(f"'Operator efficiency'!{cell.coordinate}")
            w = want[name]
            if name in pa.PCT_COLUMNS:
                assert got == ("-" if w is None else pytest.approx(w / 100, abs=0.0005)), name
            else:
                assert got == pytest.approx(w or 0, abs=0.05), (k, name, got, w)


def test_every_excel_formula_gives_the_value_the_preview_shows():
    """Evaluate every formula in the download independently (pycel) and check it
    gives the stored value, which is the value the preview shows. Covers a
    multi-line shift, a second operator, and a shift left out for a missing
    cycle time."""
    from engine import production_analysis_xlsx as pax
    # Setting time of every kind: a typed standard (A, slower than it), a blank
    # standard (B, the default 90), a faster setup (C); no operator and other work
    # on the same lines, so setting and downtime come out together.
    tables = _tables(_mixed_month())
    assert any(r["Minutes entered"] == 660 and r["Minutes available in shift"] == 630
               for r in tables["shifts"]["rows"])                     # the cap is exercised
    # Re-saving through openpyxl drops every stored value, so pycel has to
    # RECALCULATE each formula from the inputs; given the original file it
    # would just hand back the stored values and prove nothing.
    wf, wv, xc = _recalculate(pax.build(2026, 10, tables))
    n = 0
    for name in wf.sheetnames:
        for row in wf[name].iter_rows(min_row=7):
            for cell in row:
                if cell.data_type == "f":
                    n += 1
                    got = xc.evaluate(f"'{name}'!{cell.coordinate}")
                    want = wv[name][cell.coordinate].value
                    if isinstance(want, (int, float)):
                        # The stored value is the preview's, rounded to 0.1 (0.1% for
                        # a percentage); the formula's exact result must round to it.
                        head = wf[name].cell(row=6, column=cell.column).value
                        tol = 0.0005 if head in pa.PCT_COLUMNS else 0.05
                        assert abs(got - want) <= tol + 1e-9, (name, cell.coordinate, got, want)
                    else:
                        assert got == want, (name, cell.coordinate, got, want)
    assert n > 50
    # Text is never a formula: the only formulas are the calculated cells.
    how = wf["How it is calculated"]
    assert not any(c.data_type == "f" for row in how.iter_rows() for c in row)
    labels = {how.cell(row=r, column=2).value: how.cell(row=r, column=3).value
              for r in range(3, how.max_row + 1)}
    assert labels["Each line: Total Actual Qty"] == "= Actual OK Qty + Rejected qty"
    text = " ".join(t or "" for kv in labels.items() for t in kv)
    for gone in ("Shift-wise", "Every entry", "Shift detail", "Shift total"):
        assert gone not in text, gone
    assert "every row of that shift" in text


def test_entries_before_the_report_start_are_left_out():
    """The form first had the report's fields on 03-10-2026; a 02-10 line has no
    minutes or machine and would only show as a shift 'left out'."""
    acts = [_line("A", 10, 6.0, day=2), _line("A", 10, 6.0, day=3)]
    assert [r["Date"] for r in pa.monthly_rows(acts, None, 2026, 10)] == ["03-10-2026"]
    assert len(pa.shift_rows(acts, None, 2026, 10)) == 1
    (month,) = pa.operator_month_rows(acts, None, 2026, 10)
    assert month["Shifts worked"] == 1
    assert pa.monthly_rows([_line("A", 10, 6.0, day=30)], None, 2026, 9) == []


def test_report_fields_never_reach_the_plan():
    """The new fields are report-only: two punches that differ ONLY in them give
    the planner identical remaining quantities."""
    from engine import orderbook
    base = dict(so_no="SO1", item_code=ITEM_A, entry_date=date(2026, 9, 1),
                process="BANDSAW", operator="Operator One", qty_produced=10)
    plain = Actual(**base)
    rich = Actual(**base, machine="BS1", cycle_time_min=3, shift_minutes=330, std_setup_min=0)
    orders = {("SO1", ITEM_A): Order("SO1", ITEM_A, ITEM_A, 100, date(2026, 12, 1))}
    lines = lambda acts: [(l.so_no, l.item_code, l.qty, l.process_qty)
                          for l in orderbook.active_so_lines(orders, acts)]
    assert lines([plain]) == lines([rich])


# --- the cycle time comes from the CURRENT master (owner, 2026-10-04) ----------- #
def _master(item="I", process="CNC FIRST SIDE", ct=45.0):
    from types import SimpleNamespace as NS
    from engine.models import Process, Routing
    proc = Process(seq=1, name=process, cycle_time=ct, total_time=ct,
                   suggested_machine="CNC1", allotted_machine="CNC1")
    return NS(routings={item: Routing(item_code=item, description="", customer="",
                                      rm_type="", moq=None, processes=[proc])})


def test_the_current_master_wins_over_the_value_saved_on_the_punch():
    """A punch saved while the master carried a padded 54 reads the master's 45 now:
    the report always uses the master on file, never a stale snapshot."""
    a = _line("I", 10, 54.0, mins=630)
    row = pa.report_row(a, _master(ct=45.0), WORKING)
    assert row["Cycle time in Min"] == 45
    assert row["Standard minutes earned"] == 450              # 10 x 45, not 10 x 54
    (shift,) = pa.shift_rows([a], _master(ct=45.0), 2026, 10, WORKING)
    assert shift["Standard minutes earned"] == 450
    (month,) = pa.operator_month_rows([a], _master(ct=45.0), 2026, 10, WORKING)
    assert month["Standard minutes earned"] == 450


def test_a_step_no_longer_in_the_master_falls_back_to_the_saved_value():
    a = _line("I", 10, 54.0, mins=630)
    for master in (_master(item="OTHER"), _master(process="RENAMED STEP"),
                   _master(ct=None)):
        assert pa.report_row(a, master, WORKING)["Cycle time in Min"] == 54


# --- setting time comes out of his time, never into his earnings (owner, 2026-12-07) --- #
def test_setting_time_is_taken_out_of_the_time_judged_on_never_earned():
    """One setup (standard 90), 400 earned, 630 shift, no downtime: judged on
    630 - 90 = 540 -> 74.1%. Crediting it as earned would read (400 + 90) / 630
    = 77.8%. At 100% the two agree: 540 earned / 540 = 100%."""
    (row,) = pa.shift_rows([_line("A", 100, 4.0, mins=630, setup=60, std_setup_min=90)],
                           None, 2026, 10, WORKING)
    assert row["Standard minutes earned"] == 400
    assert row["Minutes judged on"] == 540
    assert row["Operator efficiency"] == pytest.approx(400 / 540 * 100, abs=0.05)
    assert row["Overall Productivity"] == pytest.approx(400 / 630 * 100, abs=0.05)
    (full,) = pa.shift_rows([_line("A", 135, 4.0, mins=630, setup=90, std_setup_min=90)],
                            None, 2026, 10, WORKING)
    assert full["Operator efficiency"] == 100.0
    # No setup typed (continuation): nothing comes out.
    (cont,) = pa.shift_rows([_line("A", 100, 4.0, mins=630, std_setup_min=90)],
                            None, 2026, 10, WORKING)
    assert cont["Minutes judged on"] == 630


def test_a_shift_taken_up_by_setting_and_downtime_has_no_figure():
    a = _line("A", 0, 6.0, mins=630, setup=90, std_setup_min=90, machine_breakdown_min=540)
    (row,) = pa.shift_rows([a], None, 2026, 10, WORKING)
    assert row["Operator efficiency"] is None and row["Counted in the month"] == "No"
    assert "setting time" in row["Note"]
