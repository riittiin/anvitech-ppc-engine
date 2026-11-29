"""start_from: a fixed "make nothing of this before" date, carried from the stored
Order through SOLine to Batch. Rule 1 never clubs lines with different start dates."""
from datetime import date

from engine.models import Order, SOLine, Actual
from engine.optimize_service import book_signature, build_payload, parse_payload
from engine.orderbook import active_so_lines, order_rows
from engine.rules import rule1_consolidate as r1
from engine.config import Config

D = date(2027, 1, 27)


def _order(**kw):
    base = dict(so_no="26-27SO900", item_code="A1", item_name="Part",
                ordered_qty=10, delivery_date=date(2027, 3, 1))
    base.update(kw)
    return Order(**base)


def _line(so, start_from=None, delivery=date(2027, 3, 1)):
    return SOLine(so_no=so, item_code="A1", item_name="Part", qty=10,
                  delivery_date=delivery, start_from=start_from)


def test_order_start_from_round_trips_and_is_absent_when_none():
    o = _order(start_from=D)
    assert o.to_json()["start_from"] == "2027-01-27"
    assert Order.from_json(o.to_json()).start_from == D
    assert "start_from" not in _order().to_json()
    legacy = _order().to_json()
    assert Order.from_json(legacy).start_from is None


def test_active_so_lines_carry_start_from():
    orders = {o.key: o for o in (_order(start_from=D),
                                 _order(so_no="26-27SO901"))}
    lines = {l.so_no: l for l in active_so_lines(orders, [], {})}
    assert lines["26-27SO900"].start_from == D
    assert lines["26-27SO901"].start_from is None


def test_rule1_never_clubs_lines_with_different_start_from():
    lines = [_line("S1", D, date(2027, 3, 1)), _line("S2", None, date(2027, 3, 2))]
    batches = r1.run(lines, Config())
    assert len(batches) == 2
    by_ref = {b.source_so_refs[0]: b for b in batches}
    assert by_ref["S1"].start_from == D
    assert by_ref["S2"].start_from is None


def test_rule1_never_clubs_across_start_from_even_when_interleaved():
    # Delivery order S1(D), S2(None), S3(D): a plain walk would split three ways;
    # lines with the same start_from are still kept apart from the other kind.
    lines = [_line("S1", D, date(2027, 3, 1)), _line("S2", None, date(2027, 3, 2)),
             _line("S3", D, date(2027, 3, 3))]
    batches = r1.run(lines, Config())
    for b in batches:
        assert len({D if s in ("S1", "S3") else None for s in b.source_so_refs}) == 1
        assert b.start_from == (D if b.source_so_refs[0] in ("S1", "S3") else None)


def test_rule1_clubs_lines_with_the_same_start_from():
    lines = [_line("S1", D, date(2027, 3, 1)), _line("S2", D, date(2027, 3, 2))]
    batches = r1.run(lines, Config())
    assert len(batches) == 1
    assert batches[0].start_from == D
    assert sorted(batches[0].source_so_refs) == ["S1", "S2"]


# Computed from the code BEFORE start_from existed (main), lines below, no start_from.
_BASELINE = "6515f832c76cd25825878dfedb5af62450260873e4a8835bf30a7398052190ca"


def _sig_lines(start_from=None):
    return [SOLine(so_no="S1", item_code="A", item_name="x", qty=5,
                   delivery_date=date(2027, 2, 1), start_from=start_from),
            SOLine(so_no="S2", item_code="B", item_name="y", qty=7,
                   delivery_date=date(2027, 2, 5), process_qty={"cnc": 3})]


def test_book_signature_sees_start_from_and_is_unchanged_without_it():
    assert book_signature(_sig_lines()) == _BASELINE
    assert book_signature(_sig_lines(D)) != _BASELINE
    assert book_signature(_sig_lines(D)) != book_signature(_sig_lines(date(2027, 1, 28)))


def test_order_rows_show_starts_from():
    orders = {o.key: o for o in (_order(start_from=D), _order(so_no="26-27SO901"))}
    rows = {r["SO No"]: r for r in order_rows(orders, {}, [])}
    assert rows["26-27SO900"]["Starts from"] == "27-01-2027"
    assert rows["26-27SO901"]["Starts from"] == ""
    keys = list(rows["26-27SO900"])
    assert keys.index("Starts from") == keys.index("SO Delivery Date") + 1


def test_cloud_payload_round_trips_start_from():
    o = _order(start_from=D)
    payload = build_payload({o.key: o}, [], None, Config(), seed=1)
    orders, *_ = parse_payload(payload)
    assert orders[o.key].start_from == D
