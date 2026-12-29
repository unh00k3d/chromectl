"""Tables and grids: what a snapshot lists, and what a click on a row hits."""
import json

import pytest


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


def test_a_row_with_a_control_in_every_cell_is_clicked_between_them(jcli, page):
    with page("/grid_rows.html") as tid:
        got, rc = jcli("click", tid, "--selector", "#r2")
        assert rc == 0, got
        assert value(jcli, tid, "document.title") == "row r2"


def test_hover_on_a_row_of_controls_still_works(jcli, page):
    with page("/grid_overlaid.html") as tid:
        got, rc = jcli("hover", tid, "--selector", "#full")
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


# --- covered elements --------------------------------------------------------------
def test_covered_elements_are_marked_and_capped_first(jcli, page):
    with page("/grid_layers.html") as tid:
        full, _ = jcli("snapshot", tid, "--max", "0")
        covered = {e["name"] for e in full["elements"] if e.get("covered")}
        assert covered == {f"Old {i}" for i in range(30)}
        capped, _ = jcli("snapshot", tid, "--max", "15")
        assert {f"New {i}" for i in range(10)} <= {e["name"] for e in capped["elements"]}


def test_a_screen_folded_to_no_height_is_covered(jcli, page):
    with page("/empty.html") as tid:
        # how a tabbed application keeps the previous screen
        jcli("eval", tid, "document.body.innerHTML = '<div style=\"height:0;overflow:hidden;position:relative\">"
                          "<button>Gone</button></div><div style=\"height:200px\">the current screen</div>'; 1")
        snap, _ = jcli("snapshot", tid)
        assert [(e["name"], e.get("covered")) for e in snap["elements"]] == [("Gone", True)]


def test_what_lies_under_a_layer_of_the_page_around_its_frame_is_covered(jcli, page):
    with page("/frame_overlay.html") as tid:
        button = lambda: next(e for e in jcli("snapshot", tid)[0]["elements"] if e["selector"] == "#fbtn")
        assert button().get("covered") is True
        jcli("eval", tid, "document.getElementById('cover').remove()")
        assert "covered" not in button()


def test_the_table_for_people_says_covered(cli, page):
    with page("/frame_overlay.html") as tid:
        assert "[covered]" in cli("snapshot", tid).stdout


def test_a_frame_scrolled_out_of_its_box_is_not_covered(jcli, page):
    with page("/frame_overlay.html") as tid:
        # the frame is 300 px high in a box of 40 px; its button is further down, and the
        # page shows something else there
        jcli("eval", tid, "document.getElementById('cover').remove(); const w = document.getElementById('wrap');"
                          "w.style.cssText = 'height:40px;width:440px;overflow:auto';"
                          "w.insertAdjacentHTML('afterend', '<div style=\"height:400px;background:#eee\">after</div>'); 1")
        snap, _ = jcli("snapshot", tid)
        button = next(e for e in snap["elements"] if e["selector"] == "#fbtn")
        assert "covered" not in button, button


def test_a_row_of_a_fixed_popup_in_a_clipped_container_is_clickable(jcli, page):
    with page("/empty.html") as tid:
        jcli("eval", tid, "document.body.innerHTML = '<div style=\"overflow:hidden;height:1px\"><div style=\""
                          "position:fixed;top:50px;left:50px\"><table><tr id=r onclick=\"document.title=\\'hit\\'\">"
                          "<td>one</td><td>two</td></tr></table></div></div>'; 1")
        got, rc = jcli("click", tid, "--selector", "#r", "--timeout", "2s")
        assert rc == 0, got
        assert value(jcli, tid, "document.title") == "hit"


# --- virtual grids -----------------------------------------------------------------
def virtual(snap):
    return [w for w in snap["warnings"] if w["kind"] == "virtual-grid"]


def test_a_virtual_grid_is_announced(jcli, page):
    with page("/grid_virtual.html") as tid:
        snap, _ = jcli("snapshot", tid)
        got = virtual(snap)
        assert len(got) == 1 and got[0]["rows"] == 12 and 240 <= got[0]["approxTotal"] <= 260, got
        assert got[0]["selector"] in got[0]["message"]
        found, rc = jcli("scroll", tid, "--selector", got[0]["selector"], "--until-text", "Row 200")
        assert rc == 0 and found["found"] is True, found
        # and from the middle of the grid, with a spacer on both sides
        again = virtual(jcli("snapshot", tid)[0])
        assert len(again) == 1 and 240 <= again[0]["approxTotal"] <= 260, again


def test_a_virtual_grid_that_scrolls_inside_itself_is_announced(jcli, page):
    with page("/empty.html") as tid:
        # the usual ARIA grid: the scroller and the tall spacer are inside the grid
        jcli("eval", tid, "document.body.innerHTML = '<div role=grid aria-rowcount=5000><div style=\"height:200px;"
                          "overflow:auto\"><div style=\"height:9000px;position:relative\">' + [0,1,2,3,4,5,6,7].map(i => "
                          "`<div role=row style=\"position:absolute;top:${i*30}px;height:30px\"><div role=gridcell>r${i}"
                          "</div></div>`).join('') + '</div></div></div>'; 1")
        got = virtual(jcli("snapshot", tid)[0])
        assert len(got) == 1 and got[0]["rows"] == 8 and got[0]["approxTotal"] == 5000, got


def test_an_ordinary_long_table_is_not_called_virtual(jcli, page):
    with page("/read_table.html") as tid:
        assert jcli("snapshot", tid)[0]["warnings"] == []


def test_space_between_rows_and_empty_rows_are_not_missing_rows(jcli, page):
    with page("/empty.html") as tid:
        jcli("eval", tid, "document.body.innerHTML = '<table style=\"border-spacing:0 20px\">' + "
                          "'<tr><td>a</td></tr>'.repeat(200) + '</table><table>' + "
                          "('<tr><td>b</td></tr>' + '<tr><td style=\"height:20px\"></td></tr>'.repeat(9)).repeat(30) "
                          "+ '</table>'; 1")
        assert jcli("snapshot", tid)[0]["warnings"] == []


def test_the_table_for_people_names_the_virtual_grid(cli, page):
    with page("/grid_virtual.html") as tid:
        out = cli("snapshot", tid).stdout
        assert "12 of about 250 rows" in out and "--until-text" in out


def test_a_virtual_grid_in_a_frame_is_announced(jcli, page):
    with page("/empty.html") as tid:
        jcli("eval", tid, "document.body.innerHTML = '<iframe src=\"grid_virtual.html\" width=600 height=500></iframe>'; 1")
        jcli("wait", tid, "--text", "Row 1")
        got = virtual(jcli("snapshot", tid)[0])
        assert len(got) == 1 and got[0]["rows"] == 12, got
        found, rc = jcli("scroll", tid, "--selector", got[0]["selector"], "--until-text", "Row 200")
        assert rc == 0 and found["found"] is True, found


# --- a control that lies over the row, or is the cell itself -----------------------
HARD_ROWS = ["pinned", "hover", "abs", "bare", "cellbutton", "tdbutton", "label", "shadowrow",
             "icon", "link", "mixed", "contents", "away"]


@pytest.mark.parametrize("row", HARD_ROWS)
def test_a_click_on_a_row_lands_beside_its_controls(jcli, page, row):
    with page("/grid_overlaid.html") as tid:
        if row == "pinned":
            jcli("eval", tid, "document.getElementById('pinbox').scrollLeft = 150; 1")
        got, rc = jcli("click", tid, "--selector", f"#{row}", "--timeout", "4s")
        assert value(jcli, tid, "document.title") == f"row {row}", got
        assert rc == 0, got


def test_a_row_without_a_free_spot_is_refused(jcli, page):
    with page("/grid_overlaid.html") as tid:
        got, rc = jcli("click", tid, "--selector", "#full")
        assert rc == 1 and got["error"]["kind"] == "bad-args" and "holds a control" in got["error"]["message"], got
        assert value(jcli, tid, "document.title") == "grid overlaid"


def body(jcli, tid, html):
    _, rc = jcli("eval", tid, f"document.body.innerHTML = {json.dumps(html)}; 1")
    assert rc == 0


# --- rows whose names are hard to read ---------------------------------------------
def test_a_focusable_row_is_an_entry_with_cells_and_a_safe_ref(jcli, page):
    with page("/empty.html") as tid:
        # without a header Chrome calls it a layout table, and the row has no name
        body(jcli, tid, "<table><tr id=r tabindex=-1 onclick=\"document.title='hit'\"><td>Alice</td><td>1</td></tr></table>")
        snap, _ = jcli("snapshot", tid)
        row = next(e for e in snap["elements"] if e["selector"] == "#r")
        assert row["role"] == "generic-clickable" and row["cells"] == ["Alice", "1"], row
        jcli("eval", tid, "document.querySelector('#r td').textContent = 'Bob'")
        got, rc = jcli("click", tid, "--ref", str(row["ref"]), "--timeout", "2s")
        assert rc == 1 and got["error"]["kind"] == "not-found", got


@pytest.mark.parametrize("cell", [
    "\n" + " " * 60 + "<div>\n" + " " * 60 + "<span>\n" + " " * 60 + "value\n" + " " * 60 + "</span></div>",
    "<noscript>no script</noscript>value",
    "<!-- -->val<!-- -->ue",
], ids=["indented", "noscript", "split-text"])
def test_the_text_of_a_row_is_the_same_for_the_snapshot_and_the_click(jcli, page, cell):
    with page("/empty.html") as tid:
        body(jcli, tid, "<table><tr id=r onclick=\"document.title='hit'\">" + f"<td>{cell}</td>" * 14 + "</tr></table>")
        snap, _ = jcli("snapshot", tid)
        row = next(e for e in snap["elements"] if e["selector"] == "#r")
        assert row["cells"] == ["value"] * 14, row
        got, rc = jcli("click", tid, "--ref", str(row["ref"]), "--timeout", "2s")
        assert rc == 0, got
        assert value(jcli, tid, "document.title") == "hit"


# --- shapes of virtual grids, and what only looks like one -------------------------
ROWS = "".join(f"<tr><td style='height:30px;padding:0'>r{i}</td></tr>" for i in range(10))
ARIA = "".join(f"<div role=row style='height:30px'><div role=gridcell>r{i}</div></div>" for i in range(10))
BOX = "<div style='height:200px;overflow:auto'>"


@pytest.mark.parametrize("html", [
    BOX + f"<div style='height:9000px'><table>{ROWS}</table></div></div>",
    BOX + f"<div style='height:3000px'></div><table>{ROWS}</table><div style='height:5700px'></div></div>",
    f"<div role=grid>{BOX}<div role=row style='position:sticky;top:0'><div role=columnheader>Name</div></div>"
    f"<div style='height:9000px'><div role=rowgroup style='transform:translateY(0)'>{ARIA}</div></div></div></div>",
], ids=["sizer-around-the-table", "spacers-beside-the-table", "sizer-around-the-rowgroup"])
def test_the_space_of_a_virtual_grid_may_be_outside_the_table(jcli, page, html):
    with page("/empty.html") as tid:
        body(jcli, tid, html)
        got = virtual(jcli("snapshot", tid)[0])
        assert len(got) == 1 and got[0]["rows"] == 10 and 280 <= got[0]["approxTotal"] <= 320, got


@pytest.mark.parametrize("html", [
    "<table><tr><td>Title</td></tr><tr><td><svg width=300 height=1400></svg></td></tr></table>",
    "<table>" + "<tr><td>Label</td></tr><tr><td><textarea style='height:300px'></textarea></td></tr>" * 8 + "</table>",
    BOX + f"<table>{ROWS}</table><p style='height:4000px'>and a long text after the table</p></div>",
    BOX + f"<table>{ROWS}</table><img style='height:4000px' src='data:,'></div>",
], ids=["svg-row", "form-rows", "text-after-the-table", "image-after-the-table"])
def test_other_content_is_not_missing_rows(jcli, page, html):
    with page("/empty.html") as tid:
        body(jcli, tid, html)
        assert virtual(jcli("snapshot", tid)[0]) == []
