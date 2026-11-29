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
    assert "postLater(false)" in _fn("previewLater")
    add = _fn("addLater")
    assert "postLater(true)" in add
    assert "loadNewOrders()" in add and "runPlan(false)" in add


def test_blank_date_is_refused_in_the_page_before_posting():
    assert "Pick a date for every line" in _fn("collectLaterDates")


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
    assert "const dates = add ? laterPreviewed : collectLaterDates();" in post
    prev = _fn("previewLater")
    assert "laterPreviewed = collectLaterDates();" in prev
    assert prev.index("laterPreviewed = null;") < prev.index("postLater(false)")


def test_editing_a_date_or_re_previewing_clears_the_old_result():
    show = _fn("showLaterPanel")
    assert "inp.onchange = inp.oninput" in show
    assert 'laterPreviewed = null;' in show and '$("no-later-result")' in show and 'r.innerHTML = ""' in show
    prev = _fn("previewLater")
    assert 'old.innerHTML = ""' in prev and prev.index('old.innerHTML = ""') < prev.index("postLater(false)")


def test_every_path_that_ends_the_quote_closes_the_later_panel():
    for n in ("discardQuote", "addNewOrders", "acceptPrepone", "addLater", "quoteNewOrders", "showPreponePanel"):
        assert "closeLaterPanel();" in _fn(n), n
    body = _fn("closeLaterPanel")
    assert "laterPreviewed = null;" in body and 'p.classList.add("hidden")' in body
