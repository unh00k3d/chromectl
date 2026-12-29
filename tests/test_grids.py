"""Tables and grids: what a snapshot lists, and what a click on a row hits."""


def value(jcli, tid, expr):
    got, rc = jcli("eval", tid, expr)
    assert rc == 0, got
    return got


def names(snap):
    return [e["name"] for e in snap["elements"]]


# --- clickables inside focusable containers ----------------------------------------
def test_a_focusable_wrapper_does_not_hide_clickable_cells(jcli, page):
    with page("/grid_wrapped.html") as tid:
        snap, rc = jcli("snapshot", tid)
        assert rc == 0 and {"P-100", "Z-100", "M-100"} <= set(names(snap)), names(snap)


def test_the_icon_inside_a_button_is_still_not_listed(jcli, page):
    with page("/grid_wrapped.html") as tid:
        snap, _ = jcli("snapshot", tid)
        assert [e["role"] for e in snap["elements"] if "Icon" in e["name"]] == ["button"]


def test_a_clickable_inside_a_gridcell_is_listed(jcli, page):
    with page("/grid_wrapped.html") as tid:
        snap, _ = jcli("snapshot", tid)
        assert any(e.get("tag") == "span" and e["name"] == "Star" for e in snap["elements"])


# --- a click on a row --------------------------------------------------------------
def test_a_click_on_a_row_does_not_press_the_button_in_it(jcli, page):
    with page("/grid_rows.html") as tid:
        got, rc = jcli("click", tid, "--selector", "#r1")
        assert rc == 0, got
        assert value(jcli, tid, "document.title") == "row r1"


def test_a_row_of_controls_only_is_refused(jcli, page):
    with page("/grid_rows.html") as tid:
        got, rc = jcli("click", tid, "--selector", "#r2", "--timeout", "1s")
        assert rc == 1 and "holds a control" in got["error"]["message"], got
        assert value(jcli, tid, "document.title") != "DELETED"


def test_hover_on_a_row_of_controls_still_works(jcli, page):
    with page("/grid_rows.html") as tid:
        got, rc = jcli("hover", tid, "--selector", "#r2")
        assert rc == 0, got


def test_focusable_gridcells_do_not_make_a_row_unclickable(jcli, page):
    with page("/grid_rows.html") as tid:
        got, rc = jcli("click", tid, "--selector", "#aria")
        assert rc == 0, got
        assert value(jcli, tid, "document.title") == "row aria"


def test_a_click_on_a_wide_row_does_not_scroll_sideways(jcli, page):
    with page("/grid_rows.html") as tid:
        got, rc = jcli("click", tid, "--selector", "#wide")
        assert rc == 0, got
        assert value(jcli, tid, "document.title") == "row wide"
        assert value(jcli, tid, "document.getElementById('box').scrollLeft") == 0


def test_a_hidden_input_is_not_a_control_of_the_cell(jcli, page):
    with page("/grid_rows.html") as tid:
        got, rc = jcli("click", tid, "--selector", "#r3")
        assert rc == 0, got
        assert value(jcli, tid, "document.title") == "row r3"


def test_a_click_on_a_row_finds_a_safe_cell_that_is_scrolled_away(jcli, page):
    with page("/grid_rows.html") as tid:
        got, rc = jcli("click", tid, "--selector", "#far")
        assert rc == 0, got
        assert value(jcli, tid, "document.title") == "row far"
