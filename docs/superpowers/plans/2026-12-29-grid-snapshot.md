# Grid snapshot Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `snapshot` shows the rows of a grid, says when there are more, and acting on a row is safe.

**Architecture:** All changes are in the element engine `chromectl/dom.py`: candidate selection in `snapshot`, the click point in
`JS_ROW_POINTS`, the scroll result and the mouse helpers. `cli.py` only turns new facts into warnings. Order matters: rows
are listed (Task 3) only after a click on a row is safe (Task 2).

**Tech Stack:** Python 3, CDP over websocket-client, pytest against a real headless Chrome.

**Spec:** `docs/superpowers/specs/2026-12-29-grid-snapshot-rca.md`

## Global Constraints

- No new runtime dependency. Existing JSON keys stay; new keys may be added.
- Helper JS runs in the isolated world (`__cx`), and never writes into the page's DOM.
- Errors are `DomError`/`UserError` with a kind from `ERROR_KINDS`. No new kind is needed here.
- Never connect to the developer's browsers (ports 9222, 9223, 9236, 9088). Use pytest; it has its own HOME and Chrome.
- No host names, screen texts or screenshots of internal applications in the repository.
- Test command: `python -m pytest -q --basetemp=/tmp/cxt <selection>`
- New tests go in `tests/test_grids.py` unless a task names another file, new pages in `tests/fixtures/`. Use the `jcli` and `page` fixtures and the small
  `value(jcli, tid, expr)` helper as `tests/test_actions.py` does.

## Review Focus

- A virtual grid reuses a row's node for other data while scrolling: an old row ref fails with "run `snapshot` again" (Task 3).
- A row far wider than its container: the click lands in the visible part, the grid does not jump sideways (Task 2).
- A row in which every cell holds a control: the click fails, it does not press one of them (Task 2).
- A label drawn over its own input, and an element half under a sticky header: not `covered` (Task 4).
- A page with an ordinary long table: no `virtual-grid` warning (Task 5).

---

### Task 1: Only a control hides the clickables inside it

**Files:**
- Create: `tests/test_grids.py`, `tests/fixtures/grid_wrapped.html`
- Modify: `chromectl/dom.py:2850-2857` (the `in_ax` loop in `snapshot`)

**Interfaces:**
- Produces: `CONTROLS = INTERACTIVE - {"gridcell", "columnheader"}` in `dom.py`: roles that are one thing to press. A grid cell is a place, not a
  control: it often has `tabindex=-1` and things of its own inside. Task 2 uses the same set.
- Produces: the fixture page. Three blocks: `#plain` (no tabindex), `#wrap0` (`tabindex=0`), `#wrap1` (`tabindex=-1`). Each has a table whose
  `td`s have `cursor: pointer` and an `onclick` that sets `document.title` to the cell text; texts `P-100`, `Z-100`, `M-100`.
  Also `<button id=b><span onclick>Icon</span> Save</button>`, and `<div role=gridcell tabindex=-1><span onclick>Star</span></div>` in a `role=grid`/`role=row`.

- [ ] **Step 1: Write the fixture and the failing tests**

```python
def names(snap):
    return [e["name"] for e in snap["elements"]]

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
```

- [ ] **Step 2: Run** `… tests/test_grids.py`. Expected: the first (`Z-100`, `M-100` missing) and the third FAIL, the second passes.
- [ ] **Step 3: Implement.** Add `i` to `in_ax` only when the `ax` ancestor's role is in `CONTROLS`.
- [ ] **Step 4: Run** `… tests/test_grids.py tests/test_cli.py tests/test_targeting.py tests/test_frames.py`. Expected: PASS.
- [ ] **Step 5: Commit** `fix(snapshot): a focusable container does not hide the clickables in it`

### Task 2: A click on a row never presses a control inside it

**Files:**
- Create: `tests/fixtures/grid_rows.html`
- Modify: `chromectl/dom.py` (`JS_ROW_POINTS`, `_row_points` at 1392, `_actionable` at 1327, `_press_on` at 1475)
- Test: `tests/test_grids.py`

**Interfaces:**
- Consumes: `CONTROLS` (Task 1). `_row_points(pg, frame, bid)` returns click points, best first; `_actionable` is also used by `hover` and `scroll`.
- Produces: for a `tr` or `[role=row]`, the points are the centres of the visible parts of its cells that contain no control, in
  document order, cells with text first. A cell *contains a control* when a **descendant** (never the cell itself) matches `a[href], button, input, select,
  textarea, summary, [contenteditable]` or has an ARIA role in `CONTROLS`. A bare `tabindex` does not count.
- Produces: with no such cell a **press** fails with `every cell of this row holds a control; aim at one of them`. `hover` and `scroll` press nothing
  and keep today's point: only `_press_on` asks for the refusal, through a new keyword `_actionable(..., press=False)`.
- Produces: the fixture page. `tr#r1`: cells `R-1`, a Delete button in the middle, `end`. `tr#r2`: only cells with buttons. `tr#wide`: 5000 px
  wide in a 300 px scroller `#box`. `div#aria[role=row]` with three `role=gridcell tabindex=-1` cells. Rows have `cursor: pointer` and set `document.title` to `row <id>`; buttons set it to `DELETED`.

- [ ] **Step 1: Write the failing tests**

```python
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
        assert jcli("hover", tid, "--selector", "#r2")[1] == 0

def test_focusable_gridcells_do_not_make_a_row_unclickable(jcli, page):
    with page("/grid_rows.html") as tid:
        assert jcli("click", tid, "--selector", "#aria")[1] == 0
        assert value(jcli, tid, "document.title") == "row aria"

def test_a_click_on_a_wide_row_does_not_scroll_sideways(jcli, page):
    with page("/grid_rows.html") as tid:
        assert jcli("click", tid, "--selector", "#wide")[1] == 0
        assert value(jcli, tid, "document.title") == "row wide"
        assert value(jcli, tid, "document.getElementById('box').scrollLeft") == 0
```

- [ ] **Step 2: Run them.** Expected: the first two FAIL with the title `DELETED`. The other three pass already; they guard the change.
- [ ] **Step 3: Implement** in `JS_ROW_POINTS`, next to the branch for tree items.
- [ ] **Step 4: Run** `… tests/test_grids.py tests/test_targeting.py tests/test_actions.py`. Expected: PASS.
- [ ] **Step 5: Commit** `fix(click): a click on a table row never presses a control inside it`

### Task 3: One entry per clickable row

**Files:**
- Modify: `chromectl/dom.py:2850-2900` (candidate filter and entry building in `snapshot`)
- Test: `tests/test_grids.py`

**Interfaces:**
- Consumes: Task 1's filter, Task 2's click point and fixture.
- Produces: an entry with `role: "generic-clickable"`, `tag`, `text` as today, plus `cells: list[str]` (the text of each direct cell, empty ones
  included, 70 characters each). Refs resolve through the existing tag + text identity; no change there.

Rules. A *row* is a `click` candidate that is a `TR` or has `role=row`. A *plain cell* is a `click` candidate that is a direct `TD`/`TH`/`role=cell`
child of a row. A row is always listed, also when a control inside it is a candidate. Plain cells of a row are not listed.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_clickable_row_is_one_entry_with_its_cells(jcli, page):
    with page("/grid_rows.html") as tid:
        snap, _ = jcli("snapshot", tid)
        row = next(e for e in snap["elements"] if e["selector"] == "#r1")
        assert row["tag"] == "tr" and row["cells"] == ["R-1", "Delete", "end"]
        assert "Delete" in [e["name"] for e in snap["elements"] if e["role"] == "button"]
        assert not any(e.get("tag") == "td" for e in snap["elements"])
        assert jcli("click", tid, "--ref", str(row["ref"]))[1] == 0
        assert value(jcli, tid, "document.title") == "row r1"

def test_a_row_ref_is_refused_after_the_row_shows_other_data(jcli, page):
    with page("/grid_rows.html") as tid:
        snap, _ = jcli("snapshot", tid)
        ref = next(e["ref"] for e in snap["elements"] if e["selector"] == "#r1")
        jcli("eval", tid, "document.querySelector('#r1 td').textContent = 'R-9'")
        got, rc = jcli("click", tid, "--ref", str(ref), "--timeout", "2s")
        assert rc == 1 and got["error"]["kind"] == "not-found" and "snapshot" in got["error"]["message"]
```

- [ ] **Step 2: Run them.** Expected: FAIL (`#r1` is not listed; `StopIteration`).
- [ ] **Step 3: Implement** the rules above.
- [ ] **Step 4: Run** the files of Task 1 and Task 2. Expected: PASS. The cells of Task 1's page stay single entries, because its rows have no pointer.
- [ ] **Step 5: Commit** `feat(snapshot): a clickable table row is one entry with its cells`

### Task 4: Covered elements are marked and come last

**Files:**
- Create: `tests/fixtures/grid_layers.html`
- Modify: `chromectl/dom.py` (`snapshot`, the ranking before `max_n` is applied)
- Test: `tests/test_grids.py`

**Interfaces:**
- Consumes: `_hit_point(frame, bid, pt)` returns `True` when the element, its flat-tree content or its activating label is on top.
- Produces: `covered: true` on an entry that is `inViewport` and whose visible centre belongs to something else; the key is absent otherwise. Rank:
  in view and not covered, then in `main`, then the rest, then covered.
- One `eval` per frame for all entries, not one call per element (`test_snapshot_of_a_very_long_list_stays_fast` must stay green).
- The fixture page: 30 buttons `Old 0…29` under an opaque absolutely placed layer with 10 buttons `New 0…9`, one input with its label drawn over it,
  and one button half under a sticky header.

- [ ] **Step 1: Write the failing tests**

```python
def test_covered_elements_are_marked_and_capped_first(jcli, page):
    with page("/grid_layers.html") as tid:
        full, _ = jcli("snapshot", tid, "--max", "0")
        covered = {e["name"] for e in full["elements"] if e.get("covered")}
        assert covered == {f"Old {i}" for i in range(30)}
        capped, _ = jcli("snapshot", tid, "--max", "15")
        assert {f"New {i}" for i in range(10)} <= {e["name"] for e in capped["elements"]}
```

- [ ] **Step 2: Run it.** Expected: FAIL (`covered` is empty).
- [ ] **Step 3: Implement.** The human table shows `covered` in the state column (`_state_label` in `cli.py`).
- [ ] **Step 4: Run** `… tests/test_grids.py tests/test_targeting.py tests/test_gaps.py tests/test_frames.py`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(snapshot): mark covered elements and list them last`

### Task 5: Say when a grid has more rows than the page holds

**Files:**
- Create: `tests/fixtures/grid_virtual.html` (a 400 px scroller; a table with 12 rows of 36 px and a spacer row, 9000 px in all; and a plain table of 60 rows)
- Modify: `chromectl/dom.py` (the helper world and `_unreadable`), `chromectl/cli.py:3193` (`_snapshot_warnings`)
- Test: `tests/test_grids.py`

**Interfaces:**
- Produces: `__cx.virtualGrids() -> [{rows, approxTotal, element}]`, reported by `_unreadable` as
  `{"kind": "virtual-grid", "rows": int, "approxTotal": int, "selector": str}`. `selector` names one rendered row; it is made like the selectors of the entries.
- Produces: the warning with these keys and a `message`: ``a grid shows 12 of about 250 rows; to reach another one: `scroll --selector '<selector>'
  --until-text TEXT` ``. The locator is needed: without one, `scroll` moves the page, and on an application that scrolls an inner box it says
  `not-found (reached the end)` for a row that exists.
- The fixture's table is really virtual: a `scroll` listener renders the 12 rows of the current position, texts `Row 0` … `Row 249`.

Rule (checked on both builds: it flags the one virtual grid on each and none of the 13 other tables):
group visible rows (`tr`, `[role=row]`) that have text by their closest `table, [role=rowgroup], [role=grid], [role=treegrid]`. `sum` is the
height of those rows, `H` the larger of the container's height and `scrollHeight`, `view` the `clientHeight` of the nearest vertical
scroller (or the window). It is virtual when `H - sum > view`. `approxTotal` is `aria-rowcount` when positive, else `round(rows * H / sum)`.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_virtual_grid_is_announced(jcli, page):
    with page("/grid_virtual.html") as tid:
        snap, _ = jcli("snapshot", tid)
        got = [w for w in snap["warnings"] if w["kind"] == "virtual-grid"]
        assert len(got) == 1 and got[0]["rows"] == 12 and 240 <= got[0]["approxTotal"] <= 260, got
        assert got[0]["selector"] in got[0]["message"]
        found, rc = jcli("scroll", tid, "--selector", got[0]["selector"], "--until-text", "Row 200")
        assert rc == 0 and found["found"] is True, found

def test_an_ordinary_long_table_is_not_called_virtual(jcli, page):
    with page("/read_table.html") as tid:
        assert jcli("snapshot", tid)[0]["warnings"] == []
```

- [ ] **Step 2: Run them.** Expected: the first FAILS (`[]`), the second passes.
- [ ] **Step 3: Implement.** `_snapshot_warnings` reads `width` before it looks at the kind: handle `virtual-grid` first.
- [ ] **Step 4: Run** `… tests/test_grids.py tests/test_gaps.py tests/test_frames.py`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(snapshot): warn when a grid holds more rows than the page`

### Task 6: `atEnd` is about the axis that was scrolled

**Files:**
- Modify: `chromectl/dom.py:1697-1802` (`_at_end`, `_scroll_result` and its callers)
- Test: `tests/test_actions.py`, `tests/fixtures/act_scroll.html` (add `#wide2d`: 300x200, content 2000x3000)

**Interfaces:**
- Produces: `_at_end(info, axis)` with `axis` one of `"x"`, `"y"`. The axis: `x` when the command moves only sideways (`--by DX,0`, or a scroller that
  overflows only sideways), else `y`. `--until-text` and `--into` use `y` unless the scroller overflows only sideways.

- [ ] **Step 1: Write the failing test**

```python
def test_at_end_is_about_the_scrolled_axis(jcli, page):
    with page("/act_scroll.html") as tid:
        got, _ = jcli("scroll", tid, "--selector", "#wide2d", "--to", "bottom")
        assert got["position"] == {"x": 0, "y": 2800} and got["atEnd"] is True, got
        got, _ = jcli("scroll", tid, "--selector", "#wide2d", "--by", "100,0")
        assert got["position"]["x"] == 100 and got["atEnd"] is False, got
```

- [ ] **Step 2: Run it.** Expected: FAIL at the first `atEnd`.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `… tests/test_actions.py tests/test_frames.py`. Expected: PASS, with the existing `atEnd` assertions unchanged.
- [ ] **Step 5: Commit** `fix(scroll): atEnd is about the axis that was scrolled`

### Task 7: A timeout says when the click was already delivered

**Files:**
- Modify: `chromectl/dom.py:1444` (`_press_release`)
- Create: `tests/fixtures/act_slow_click.html`: `#slow` (click handler) and `#slowdown` (mousedown handler), each blocking for 4 s and counting its calls in
  `window.n`; the document counts `mousedown` +1 and `mouseup` -1 in `window.buttonsDown`
- Test: `tests/test_actions.py`

**Interfaces:**
- Produces: when `mousePressed` or `mouseReleased` gets a `CDPTimeout`, `DomError(msg, "timeout", delivered=True)`. The message contains `the click was sent`
  and `check the page before you repeat it`. When `mousePressed` timed out, `mouseReleased` is still sent with `pg.c.notify` (no waiting), so the
  button does not stay down. A timeout before the press stays as it is, without `delivered`.

- [ ] **Step 1: Write the failing test**

```python
@pytest.mark.parametrize("sel", ["#slow", "#slowdown"])
def test_a_timeout_after_the_press_says_the_click_was_delivered(jcli, page, sel):
    with page("/act_slow_click.html") as tid:
        got, rc = jcli("click", tid, "--selector", sel, "--timeout", "1500ms")
        assert rc == 1 and got["error"]["kind"] == "timeout" and got["delivered"] is True, got
        assert "check the page before you repeat it" in got["error"]["message"]
        time.sleep(4)
        assert value(jcli, tid, "window.n") == 1
        assert value(jcli, tid, "window.buttonsDown") == 0      # mousedown +1, mouseup -1
```

- [ ] **Step 2: Run it.** Expected: FAIL (`KeyError: 'delivered'`).
- [ ] **Step 3: Implement.** Check that `_act` in `cli.py` carries `extra` into the JSON; `fill` does this for `expected`/`actual`.
- [ ] **Step 4: Run** `… tests/test_actions.py tests/test_session.py`. Expected: PASS.
- [ ] **Step 5: Commit** `fix(click): a timeout says when the click was already delivered`

### Task 8: Documentation and a check on the real screens

**Files:**
- Modify: `AGENTS.md`, `README.md` and the skill text that `chromectl skill print` is built from

- [ ] **Step 1: Document**, one or two lines each: `cells` and row refs, `covered`, the `virtual-grid` warning, `atEnd`, and `delivered: true`
  ("do not repeat it before you have looked at the page").
- [ ] **Step 2: Run the whole suite.** `python -m pytest -q --basetemp=/tmp/cxt`. Expected: no failure.
- [ ] **Step 3: Check both builds of the application** in an isolated HOME and browser, read only, on the screen of the RCA. Expected with the default
  `--max`: all rendered rows listed, one `virtual-grid` warning, the leftover controls of build 1 `covered`, a click on a row ref
  selects that row (compare its background colour), `scroll --to bottom` gives `atEnd: true`.
- [ ] **Step 4: Commit** `docs: grids in snapshot, covered elements, delivered clicks`
