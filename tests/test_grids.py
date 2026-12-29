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


# --- rows in the snapshot ----------------------------------------------------------
def test_a_clickable_row_is_one_entry_with_its_cells(jcli, page):
    with page("/grid_rows.html") as tid:
        snap, _ = jcli("snapshot", tid)
        row = next(e for e in snap["elements"] if e["selector"] == "#r1")
        assert row["tag"] == "tr" and row["cells"] == ["R-1", "Delete", "end"]
        assert "Delete" in [e["name"] for e in snap["elements"] if e["role"] == "button"]
        assert not any(e.get("tag") == "td" for e in snap["elements"])
        got, rc = jcli("click", tid, "--ref", str(row["ref"]))
        assert rc == 0, got
        assert value(jcli, tid, "document.title") == "row r1"


def test_an_aria_row_is_one_entry_and_its_gridcells_stay(jcli, page):
    with page("/grid_rows.html") as tid:
        snap, _ = jcli("snapshot", tid)
        row = next(e for e in snap["elements"] if e["selector"] == "#aria")
        assert row["tag"] == "div" and row["cells"] == ["A-1", "A-2", "A-3"]
        assert [e["name"] for e in snap["elements"] if e["role"] == "gridcell"] == row["cells"]


def test_clickable_cells_of_a_clickable_row_are_not_listed_twice(jcli, page):
    with page("/grid_rows.html") as tid:
        jcli("eval", tid, "document.querySelectorAll('#r1 td').forEach(c => { c.onclick = () => {}; })")
        snap, _ = jcli("snapshot", tid)
        assert [e["name"] for e in snap["elements"] if e.get("tag") in ("tr", "td")
                and "R-1" in e["name"]] == ["R-1 Delete end"]
        assert not any(e.get("tag") == "td" for e in snap["elements"])


def test_a_row_ref_is_refused_after_the_row_shows_other_data(jcli, page):
    with page("/grid_rows.html") as tid:
        snap, _ = jcli("snapshot", tid)
        ref = next(e["ref"] for e in snap["elements"] if e["selector"] == "#r1")
        jcli("eval", tid, "document.querySelector('#r1 td').textContent = 'R-9'")
        got, rc = jcli("click", tid, "--ref", str(ref), "--timeout", "2s")
        assert rc == 1 and got["error"]["kind"] == "not-found" and "snapshot" in got["error"]["message"]


def test_a_row_without_cells_does_not_hide_the_clickables_in_it(jcli, page):
    with page("/grid_rows.html") as tid:
        snap, _ = jcli("snapshot", tid)
        row = next(e for e in snap["elements"] if e["selector"] == "#bare")
        assert row["cells"] == ["B-1", "Star"]
        assert "#star" in [e["selector"] for e in snap["elements"]]
