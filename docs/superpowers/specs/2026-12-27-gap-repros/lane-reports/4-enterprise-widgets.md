# Lane 4: enterprise / legacy widget frameworks

Repo HEAD 3818303, Chrome 159 headless, viewport 756x469. Fixtures in out/4/fx (serve with `python3 out/4/server.py 8840 out/4/fx`).
Load was 100-950 from about 12:45 to 13:20. Every timing-dependent finding below was repeated at a 1-min load under 30, unless marked.
"Fresh tab" = new tab; "fresh load" = same tab, page loaded again. Code refs are chromectl/dom.py and chromectl/cli.py.
Cause labels: READ = confirmed by reading the code; INFERRED = fits the code and the result, not traced.

## A. Enterprise-specific findings

### L4-1 fill on a two-input numeric widget appends instead of replacing
- silent-wrong, critical. Kendo UI NumericTextBox (demos.telerik.com/kendo-ui/numerictextbox/index).
- `fill T 25.5 --role spinbutton --name "76.00 kg"` -> ok:true, value "25.5"
- Expected 25.5. `kendo.widgetInstance(...).value()` = **7625.5**, display "7625.50 kg"; unchanged after Tab.
- Repro 2/2, fresh loads.
- Cause (INFERRED): the widget shows a formatted input; focusing it hides that input and moves focus to a second one. fill focuses and selects in the first (dom.py:501, JS_SELECT_ALL), then Input.insertText (503) goes to whatever has focus, caret at the end.
- The real input (`--selector '#numeric'`) is rejected as "not visible" (2/2), so there is no direct route.
- Misleads: the response echoes the requested value as if it were set.
- Fix: after focus, act on document.activeElement if it changed; read the value back.

### L4-2 fill on a segmented date input leaves the model empty
- silent-wrong, high. Kendo DatePicker (kendo-ui/datepicker/index).
- `fill T 03/15/2026 --selector '#datepicker'` -> ok:true. Input reads "month/day/0006", widget value() = null, also after Tab.
- Repro 2/2, fresh loads. "garbage" is also ok:true.
- Workarounds tried and failed: `press` of the digits in one call (2/2, "6/day/year") and one call per key after a click (2/2, "month/day/0026"). Picking from the calendar was blocked by the site's cookie banner, so no working route was proven.
- Cause (INFERRED): the whole string arrives as one insertText (dom.py:503), the widget handles one key at a time. Why single keys also fail was not established.
- Fix: read back and report a mismatch; offer per-key typing with real key codes (cli.py `_press_key` sends digits with no code/keyCode).

### L4-3 fill misreads locale and min/max in masked numeric inputs
- silent-wrong, high. PrimeFaces InputNumber (showcase.primefaces.org/input/inputNumber).
- `fill T 1234.5 --role textbox --name Currency` -> ok:true; field "12.345,00 CHF", hidden submit value **12345.00** (10x).
- `fill T 99999999 --role textbox --name Min-Max` -> ok:true; becomes 0.000 on blur (submit value 0.000).
- InputMask SSN given "abc" -> ok:true, field empty.
- Repro 2/2 each, fresh tabs. The widget is behaving as designed for its locale; the shortfall is that nothing reports the difference.
- Cause (READ): fill never reads the value back (dom.py:488-507); cmd_fill echoes the argument.

### L4-4 a stale ref edits a different record in a virtualised grid
- silent-wrong, critical. SAP UI5 sap.ui.table (sample Basic, frame URL). Ref drift is known from other lanes; this is the data-damage case.
- Snapshot; ref 41 = textbox "Product Id", value HT-1001 (Notebook Basic 17). Wheel-scroll the table, then `fill T REFTEST --ref 41` -> ok:true.
- Model check: row 1 still HT-1001; **row 10 "Comfort Senior" now has ProductId REFTEST**. Repro 2/2, fresh loads.
- Fixture grid.html: ref "Delete invoice 0" deletes invoice 5 (2/2).
- Cause (READ): by_backend (dom.py:355) checks only isConnected. The saved entry already holds the old name and value.
- Fix: compare role, name and value with the snapshot before acting.

### L4-5 dropdown items without ARIA collapse into one entry, and clicking it picks an arbitrary option
- silent-wrong, high. Telerik RadComboBox (ASP.NET AJAX grid demo, Fuel filter).
- Open the combo, `snapshot`: one entry, generic-clickable "All Diesel Gasoline Hybrid" (the ul; its li have no role).
- `click --ref N` on it -> ok:true, value becomes "Gasoline" (whatever sits at the centre). Repro 2/2, fresh tabs.
- Workaround: `click --text Hybrid` works (2/2).
- Cause (READ): the click listener is on the ul, and only the listener node or cursor:pointer nodes become candidates (snapshot(), around dom.py:810-835).
- Fix: when a click-only container has several similar children, list the children or flag it as a container.

### L4-6 click on an expanded tree node hits one of its children
- silent-wrong, high. GWT Showcase.
- `click T --role treeitem --name Widgets` -> ok:true, but the page goes to #!CwCustomButton. Repro 2/2, fresh tabs; fixture offscreen.html 2/2 ("Parent" clicks "Kid 2").
- Cause (READ): JS_OWN_ROW (dom.py:450) aims at the row only if a direct child has role group/menu/tree. GWT nests children in plain divs, so the click goes to the container's centre, and the hit test passes because a child counts as inside.
- Fix: treat any nested treeitem as nested content; reject a hit that lands in a different treeitem.

### L4-7 `--text` matches substrings and silently ignores `--exact`
- silent-wrong, high. jQuery UI datepicker (frame URL).
- `click T --text 20 --exact` -> ok:true, no date chosen; "20" matches the title "December 2026" first. Repro 2/2 with --exact, 1/1 without.
- `click T --role link --name 20 --exact` works (2/2).
- Cause (READ): cli.py:2232 calls by_text without `exact`. Help text (cli.py:4488) says --exact is for --name, but nothing rejects the combination.

### L4-8 `expand` works only on nested-ARIA trees that are on screen and open on a row click
- loud-failure, high (misleading message). Four separate causes:
  a. **Off-screen items are "not found".** Fixture offscreen.html, a correct ARIA tree: "no tree/menu item named 'Zulu'"; after scrollIntoView the same command works (2/2). READ: _has_box (336) uses _quad clipped to the viewport, and _segment_match (922) drops those hits. GWT "Popups", below the fold, failed the same way (1x).
  b. **Flat trees** (siblings with aria-level): UI5 sap.m.Tree with Node1 already open -> "no tree/menu item named 'Node1-1' under 'Node1'" while snapshot lists it (2/2). READ: needs DOM containment in the parent (922-935).
  c. **Row click only selects**: UI5 (2/2), GWT "Lists and Menus" (2/2), PrimeFaces Tree (1x, single segment: ok:true, node still collapsed). READ: never checks that the item opened, and the error blames the child.
  d. **Ext JS trees** expose role gridcell: "no tree/menu item named 'app'" (2/2). READ: EXPAND_ROLES (919) has no gridcell/row. State appears only as an icon glyph in the name.
- Workaround: click the expander by CSS (.x-tree-expander, .sapMTreeItemBaseExpander), which needs framework knowledge.

### L4-9 same-origin iframe demos are visible but cannot be driven
- missing-capability, high. jQuery UI, Ext JS kitchen sink and UI5 samples all host the demo in a same-origin iframe.
- Every locator misses inside the frame; read/text/a11y skip it, and text/read give no hint that a frame exists. Ext JS: `text` returns 47 chars, `read` 0, while the app fills the page.
- snapshot --json marks items frame:true; **the table output does not**. The ref error advises opening the frame URL but does not print it (dom.py:900); it had to be fetched with eval.
- The advice works for all three sites (jQuery UI, Ext JS, UI5) once the URL is known. It cannot work for srcdoc frames, and was not tested on a frame that depends on parent state.
- **Undocumented:** a cross-origin iframe is its own target in `list`. Passing its id worked for text, snapshot, fill, click --ref, read, a11y and eval; screenshot fails with a cdp error (fixture parent.html, 1 session). So cross-origin frames can be driven and same-origin ones cannot.

### L4-10 JSF/ASP.NET ids: snapshot prints selectors that its own commands reject
- loud-failure, medium. PrimeFaces: snapshot gives `#j_id_70:input1_input`; `click --selector` -> bad-args "not a valid selector". 2/2 on site, 2/2 on fixture.
- Cause (READ): _css_path (dom.py:758) does not escape the id. An id with a dot (`#b.c`) is a valid but wrong selector, reported as "not found".
- `\:` works standalone; inside `run` it must also be quoted, because shlex removes the backslash.
- `extract` with such a selector prints a Python traceback even under --json (KeyError 'value', cli.py:1770), 4/4.

### L4-11 no double-click, right-click or drag
- missing-capability, high for this stack. Ext JS row editing: two `click`s open nothing; AG Grid cell editing: same.
- Workaround confirmed: eval for coordinates, then `raw Input.dispatchMouseEvent`. Ext JS row editor opened (1x), AG Grid editor opened (1x), jQuery UI droppable "Dropped!" (1x), fixture dblclick and contextmenu (2x).
- About 4 commands per double-click, and the caller loses auto-wait and the hit test.

### L4-12 styled radio cannot be clicked by role
- loud-failure, medium. PrimeFaces DataTable selection: `click --role radio --name "Select f230fh0g3"` -> "obscured by <div.p-radiobutton.p-component>", 2/2 fresh loads. The cover is the widget's own box. (H3; JS_HIT dom.py:118)

### L4-13 `wait --network-idle` misses a request already in flight
- silent-wrong, medium, **fixture only**. Click starts a 3s request; `wait --network-idle` returns ok in about 1s with the result still missing. 6/6 standalone; also seen inside `run` (2/2).
- Cause (READ): NetworkTracker starts counting when `wait` starts (dom.py:564, 595).
- On Telerik AJAX sort and PrimeFaces paging the data was already updated when wait returned (2/2 each), because those responses are fast. Clicking and reading at once did return old rows on Telerik paging (1 of 2).
- `wait --text` on the expected result is reliable.

### L4-14 custom listbox options have no name in snapshot
- poor-ergonomics, medium. jQuery UI selectmenu: open options appear as five `generic ''` entries, and `--role option --name Fast` is "not found" although the DOM has role=option. `--text Faster` works. Seen on 2 loads.
- Cause: the AX tree reports them as generic with an empty name; the text fallback is used only for click-only nodes (dom.py:839, READ).

### L4-15 networkidle never settles on the Telerik sites
- loud-ish, medium. Kendo grid and ASP.NET AJAX grid: `goto --wait networkidle --timeout 25` uses the whole timeout, returns ok:true, networkIdle:false, exit 0. 2/2 each at low load. Kendo traffic at that point included clarity.ms and twitter analytics.
- `wait --network-idle` drops the "N request(s) in flight" detail the engine provides (cli.py:1828).

### L4-16 Turkish dotless i does not fold (fixture only)
- loud-failure, medium. `--text kayıt` does not find "KAYIT"; `--name IŞIK` does not find "Işık"; `--name "kayit sil"` does match "KAYIT SİL". READ: _fold (280) and norm (62) handle İ but not I/ı. `--text` repeated 3x, role cases once each cleanly.

### L4-17 `run` steps swallow a word when the target is omitted (fixture only)
- silent-wrong, high. `fill --selector #chg main page text` -> ok:true, field holds "page text": "main" was taken as the target and matched the tab title. If it matches a different tab, that tab is used.
- `fill --selector #chg Ada Lovelace`, `press Tab Enter` and `type hello world` fail with no-target. 1x each, deterministic.
- Cause (READ): the current tab is injected only when parsing fails (cli.py:2425).

### L4-18 smaller items
- An HTTP 404 page is ok:true with no status from open and goto (old PrimeFaces URL). (H11)
- A click that opens a popup or new tab says nothing about it, 3/3 on fixture; the opener is then in the background (see B). (H5)
- fill has no hit test, so it writes under a modal mask while click is refused (2/2, fixture).
- fill sends its own change event and the browser sends another on blur: two change events (2/2, fixture); a possible double postback, not seen on a site.
- Names contain private-use icon glyphs (Ext JS, Telerik), which breaks --exact.
- `--timeout` does not bound --role lookups: queryAXTree has a fixed 30s (dom.py:319).

## B. Already confirmed by other lanes (also seen here)
- Background tab: click --role hangs 30s and fails; --selector takes about 5s longer. 2/2 at load 14; `raw Page.bringToFront` fixes it.
- close reports close-failed although the tab closed, 2/2 (cli.py:192 parses a plain-text reply as JSON).
- fill-form: `[id="a:b"]=v` is split at the first "=", failed fields still exit 0, and submit is still clicked.
- 200 cap not disclosed: 601 elements, 200 shown, "Last button" missing.
- alert() wedges the tab, 2/2 at low load; `dialog` afterwards does not recover it. Starting `dialog` before the click works (2/2).

## C. Site x core command
| Site | open | goto idle | snapshot | read | text | links | click role/text/ref | fill | shot |
|---|---|---|---|---|---|---|---|---|---|
| PrimeFaces | ok | ok | ok (206-500+) | n-a (only run on its 404 page) | ok | ok | partial (radio) | partial (L4-3) | ok |
| Ext JS 7.8 | ok | ok | ok via frame URL | fail in parent (0 chars) | fail in parent (47) | partial | ok via frame URL, tree fails | ok | ok |
| SAP UI5 | ok | ok | ok (439) | partial | ok | ok | ok via frame URL, tree fails | ok, stale ref (L4-4) | ok |
| Kendo UI | ok | never idle | ok (455) | ok | ok | ok | partial (cookie banner) | fail (L4-1, L4-2) | ok |
| Telerik AJAX | ok | never idle | partial (L4-5) | partial (server code first) | ok | ok | ok | ok | ok |
| jQuery UI | ok | ok | partial (L4-14) | parent only | parent only | ok | ok via frame URL | ok via frame URL | ok |
| AG Grid | ok | ok | ok (169) | partial (cookie text) | ok | ok | ok | not tried | ok |
| GWT Showcase | ok | ok | ok (36) | partial | ok | ok | partial (L4-6) | not tried | ok |
`back` was not run on any site. DevExpress returned 502 and ZK 403 to curl; neither was opened in the browser.

## D. Works well
- Real mouse input: Ext JS cell editors open and commit (text and price), sorting works on Ext JS, Telerik and AG Grid, paging on PrimeFaces and Telerik.
- `javascript:__doPostBack` links work, and the reported url is the posted page (fixture).
- Simple masks work: PrimeFaces phone and date, plain InputNumber; jQuery UI and PrimeFaces date typing reaches the model.
- "obscured by <...>" is accurate and usually enough to find the mask, sticky bar or cookie banner.
- Snapshot was 1-6s on pages up to 6,300 elements at low to moderate load, and shows value, expanded and checked.

## E. Hypotheses
Confirmed: H1, H2 (main frame only; cross-origin frames omitted by snapshot), H3 (radio), H4, H5, H6 (Telerik only), H7 (undisclosed cap), H9, H10, H11.
Refuted here: H6 for PrimeFaces, UI5, AG Grid and GWT (early failures were machine load); H7 settle timeout not seen as such.
Not tested: H8.

## F. Not covered
Right-click menu on a real site (PrimeFaces attempt failed on my own quoting), frozen columns, column drag, a real load mask, real popup windows, AG Grid ref recycling, SAP/Salesforce Lightning, Oracle JET, Vaadin, daemon mode.
