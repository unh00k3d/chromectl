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
