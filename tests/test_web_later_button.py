"""Static checks on the 'Customer wants it later' screen (web/app.js, web/index.html)."""
from pathlib import Path

HTML = Path("web/index.html").read_text()
JS = Path("web/app.js").read_text()


def _fn(name, kind="function"):
    head = f"{kind} {name}("
    assert head in JS, name
    return JS.split(head)[1].split("\nfunction ")[0].split("\nasync function ")[0]


def test_quote_screen_has_the_later_button_beside_earlier():
    body = _fn("renderQuote")
    assert 'id="no-later-btn"' in body
    assert "Customer wants it later" in body
    assert body.index("no-earlier-btn") < body.index("no-later-btn") < body.index("no-discard-btn")
    assert "showLaterPanel" in body


def test_panel_container_exists_and_is_hidden_by_default():
    assert '<div id="no-later" class="no-prepone hidden"></div>' in HTML


def test_panel_has_date_boxes_preview_and_cancel():
    body = _fn("showLaterPanel")
    assert '$("no-later")' in body
    assert "no-later-date" in body and 'type="date"' in body
    assert "no-later-preview" in body and "Show the plan" in body
    assert "no-later-cancel" in body and "Cancel" in body


def test_result_table_headers_and_add_button():
    body = _fn("renderLaterResult")
    for h in ("SO number", "Item", "Qty", "Starts from", "Finishes", "Delivery"):
        assert f"<th>{h}</th>" in body
    assert 'id="no-later-add"' in body and "Add these orders" in body
    assert '? isoToDdmmyyyy(l.start_from) : "Now"' in body
    assert "Cannot finish 4 days before this date; earliest finish " in body
    assert "isoToDdmmyyyy" in body and "escapeHtml" in body


def test_preview_and_add_post_to_later_with_the_quote_stamp():
    post = _fn("postLater")
    assert '"/new-orders/later"' in post
    assert "stamp: quoteStamp" in post and "dates: dates" in post and "add: add" in post
    assert "friendlyDetail" in post and "friendlyNetworkError" in post
    assert "res.status === 409" in post
    assert "postLater(false, dates)" in _fn("previewLater")
    add = _fn("addLater")
    assert "postLater(true, laterPreviewed)" in add
    assert "loadNewOrders()" in add and "runPlan(false)" in add


def test_blank_date_is_refused_in_the_page_before_posting():
    assert "Pick a date for every line" in _fn("collectLaterDates")
    assert "Pick a later date for at least one line." in _fn("collectLaterDates")


def test_new_code_never_uses_native_dialogs():
    for n in ("showLaterPanel", "postLater", "previewLater", "addLater", "renderLaterResult", "collectLaterDates"):
        body = _fn(n)
        assert "alert(" not in body and "confirm(" not in body


def test_prepone_refuses_a_date_after_the_quoted_one_without_confirming():
    body = _fn("startPrepone")
    msg = 'Use "Customer wants it later" for a date after the quoted one.'
    assert msg in body
    assert body.index(msg) < body.index("window.confirm(")
    assert "if (tooLate) {" in body and "inp.value > quoted[inp.dataset.key]" in body
    assert body.index("if (tooLate) {") < body.index("window.confirm(")


def test_a_new_quote_or_prepone_closes_the_later_panel():
    for n in ("quoteNewOrders", "showPreponePanel"):
        body = _fn(n)
        assert "closeLaterPanel();" in body


def test_explainer_sentence_on_the_tab():
    assert "Customer wants it later: the order is held and started as late as it can be" in HTML
    assert "Until then its machine time stays free for other orders." in HTML


def test_orders_table_renders_every_server_column_so_starts_from_shows():
    body = _fn("orderTableHtml")
    assert "table.columns.forEach" in body
    assert "Starts from" not in body.split("const hidden")[1].split(";")[0]


def test_add_sends_exactly_the_previewed_dates():
    post = _fn("postLater")
    assert "async function postLater(add, dates)" in JS
    assert "collectLaterDates()" not in post        # sends what the caller captured
    prev = _fn("previewLater")
    # Captured BEFORE the request; the SAME object is stored on success. Reading the
    # boxes again after the await stored edits made while the request was in flight.
    assert "const dates = collectLaterDates();" in prev
    assert "laterPreviewed = dates;" in prev
    assert "laterPreviewed = collectLaterDates()" not in prev
    assert prev.index("const dates = collectLaterDates();") < prev.index("await postLater(false, dates)")
    assert prev.index("laterPreviewed = null;") < prev.index("postLater(false, dates)")


def test_editing_a_date_or_re_previewing_clears_the_old_result():
    show = _fn("showLaterPanel")
    assert "inp.onchange = inp.oninput" in show
    assert 'laterPreviewed = null;' in show and '$("no-later-result")' in show and 'r.innerHTML = ""' in show
    prev = _fn("previewLater")
    assert 'old.innerHTML = ""' in prev and prev.index('old.innerHTML = ""') < prev.index("postLater(false, dates)")


def test_every_path_that_ends_the_quote_closes_the_later_panel():
    for n in ("discardQuote", "addNewOrders", "acceptPrepone", "addLater", "quoteNewOrders", "showPreponePanel"):
        assert "closeLaterPanel();" in _fn(n), n
    body = _fn("closeLaterPanel")
    assert "laterPreviewed = null;" in body and 'p.classList.add("hidden")' in body


# --------------------------------------------------------------------------- #
# collectLaterDates, RUN in node against a fake DOM (behaviour, not text)
# --------------------------------------------------------------------------- #
import json
import shutil
import subprocess

import pytest


def _run_collect(boxes):
    """boxes: [(key, quoted_iso, value_iso)] -> (returned dates or None, message)."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    src = "function collectLaterDates(" + _fn("collectLaterDates")
    script = (
        "const boxes = " + json.dumps(boxes) + ";\n"
        "const pg = {textContent: ''};\n"
        "const document = {querySelectorAll: () => boxes.map(([k, q, v]) =>"
        " ({value: v, dataset: {key: k, quoted: q}}))};\n"
        "const $ = (id) => id === 'no-later-progress' ? pg : null;\n"
        + src + "\n"
        "console.log(JSON.stringify({dates: collectLaterDates(), msg: pg.textContent}));\n")
    out = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    r = json.loads(out.stdout)
    return r["dates"], r["msg"]


def test_a_line_left_at_its_quoted_date_is_not_sent():
    dates, _ = _run_collect([("A\x1fX", "2026-12-15", "2026-12-15"),
                             ("B\x1fY", "2026-12-10", "2027-02-20")])
    assert dates == {"B\x1fY": "2027-02-20"}


def test_nothing_later_is_refused_in_the_page():
    dates, msg = _run_collect([("A\x1fX", "2026-12-15", "2026-12-15")])
    assert dates is None
    assert msg == "Pick a later date for at least one line."


def test_an_earlier_date_points_to_the_earlier_button():
    dates, msg = _run_collect([("A\x1fX", "2026-12-15", "2026-12-01"),
                               ("B\x1fY", "2026-12-10", "2027-02-20")])
    assert dates is None and "I need one earlier" in msg
