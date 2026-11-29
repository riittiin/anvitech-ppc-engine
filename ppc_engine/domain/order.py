"""Sales orders — the demand we schedule.

One Order = one line of the SO list. We plan against **SO Delivery Qty** (RULES.md
Part 1 §5). A sales-order number alone is NOT unique — the same SO# can carry several
item lines — so the identity of an order is the (so_no, item_code) pair.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date


@dataclass(frozen=True)
class Order:
    """A single sales-order line to be produced.

    Attributes:
        so_no:      Sales-order number, e.g. ``"26-27SO128"``.
        item_code:  Item code — links to a Routing.
        item_name:  Item name (for display).
        qty:        The quantity to produce = SO Delivery Qty (headline remaining on a
                    re-plan).
        due_date:   The delivery date (the due date lateness is measured against).
        process_remaining: On a RE-PLAN after production, ``{op.seq → remaining qty at
                    that step}`` — so each operation is scheduled at its OWN remaining
                    (a finished step gets remaining 0 → scheduled as a zero-time
                    milestone, no re-do, no phantom setup). ``None`` on a fresh plan,
                    where every op runs the full ``qty`` (byte-identical to before).
                    Excluded from equality/hash (Orders are keyed by ``.key``).
        promise_date: The committed-date snapshot for this order (informational —
                    see CLAUDE.md's Phase-2 pivot: lanes/promises are display-only,
                    never scheduling constraints). ``None`` on a fresh/uncommitted
                    order — byte-identical to before. Excluded from equality/hash.
        os_sent:    ``{op.seq -> datetime}`` for an OUTSOURCED step whose previous step
                    has been entered as complete: when the parts went to the vendor
                    (D12, spec section 8, 2026-10-06). That step then returns at
                    sent + lead time, never before it is reached. ``None`` (or no
                    entry for a step) = its full lead time from when it is reached,
                    byte-identical to before. Excluded from equality/hash.
        must_finish_by: A date the director REQUIRES this order by (Add New Orders,
                    "ask for an earlier date", 2026-10-27). The objective weighs every
                    day past it above everything else, so a plan that meets it always
                    beats one that does not. ``None`` = no such date, byte-identical to
                    before. Excluded from equality/hash.
        start_from: Nothing of this order may be made before 00:00 of this date
                    (Add New Orders, "customer wants it later", 2026-11-29). The
                    decoder starts the order's clock there instead of at the plan
                    start, so every placement path waits for it. ``None`` = start
                    whenever, byte-identical to before. Excluded from equality/hash.
    """

    so_no: str
    item_code: str
    item_name: str
    qty: int
    due_date: date
    process_remaining: dict | None = field(default=None, compare=False)
    promise_date: date | None = field(default=None, compare=False)
    os_sent: dict | None = field(default=None, compare=False)
    must_finish_by: date | None = field(default=None, compare=False)
    start_from: date | None = field(default=None, compare=False)

    @property
    def key(self) -> tuple[str, str]:
        """The unique identity of this order line: (so_no, item_code)."""
        return (self.so_no, self.item_code)
