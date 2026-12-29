# Lane 2 — React / Next.js

Environment: Chrome 159 headless=new, repo HEAD e4dcac4, default viewport 756x469 (measured), pointer fine, hover on.
Load: the machine ran at load 200-950 from ~12:48 to 13:20. Every timeout/hang finding was re-run once load had fallen
(load 7-43; most under 30). Runs from the load window are labelled. The harness `google-chrome` wrapper adds no Chrome flags
(checked its text and the live argv), so viewport and hidden-tab behaviour are chromectl's defaults. Fixtures: `out/2/fx/*.html`, served on 127.0.0.1:8820. "Reading" = cause confirmed by reading.

## Findings

### L2-1 `--ref` silently acts on a DIFFERENT row after virtual scroll / list change — silent-wrong, critical
- Site: MUI X DataGrid (mui.com/x/react-data-grid/row-selection, 301 rows). Script `dg2.sh`.
- `snapshot` ; note ref of checkbox in row index 4 ; grid scrollTop=1000 ; `click T --ref 824 --json`
- Output: `{"ok":true,"clicked":"ref 824 (checkbox 'Select row') (re-found by role+name)","refound":true}`
- Expected: "ref is gone, run snapshot again" (as AGENTS.md promises). Actual (aria-selected): row index **20** selected, row 4 untouched.
- Repro 3/3 fresh tabs with this ref and scroll. With another ref (row index 2) and scrollTop=6000 it also re-found a different row, but failed loudly (`obscured by <input>`) 2/2: whether it is silent depends on where the nth match lands. Fixture `rows.html`: same ref clicked 3x hit Alice, then Bob, then Carol; 2/2.
- Cause (reading): dom.py:896-912 ref_locator falls back to the nth node of the same role+name; nth is meaningless once rows unmount.
- `refound` exists only in `click --json`; `fill` and `hover` JSON drop it (cli.py:2337, 2376; only 2326 uses it).
- Fix idea: refuse the fallback when role+name was not unique at snapshot time.

### L2-2 Recycled DOM node: ref hits a different item with NO marker — silent-wrong, high (H10 confirmed)
- Fixture `recycle.html` (index-keyed list, sorted after snapshot). `click --ref 1` prints `clicked ref 1 (button 'Open Alice')`; page log: `opened Dave`. 2/2.
- Cause (reading): dom.py by_backend (~354) checks only isConnected; name/role not compared. Fixture only; not seen on a live site.
- Fix idea: compare current AX role+name with the saved entry before acting.

### L2-3 Role locators do not work in a background tab — loud-failure, high
- Any tab that is not the newest/frontmost has visibilityState=hidden. Open A, open B, then `click A --role button --name "Save as" --timeout 5000`.
- Output: `click timed out ... (unstable (Accessibility.queryAXTree timed out after 30s))` after **30.3 s**, ignoring --timeout 5000.
- Low load: 2/2 fail (one `click --role`, one `fill --role`; load 25 and ~15); same command 0.6-0.7 s when visible. Also 3/3 plus all TodoMVC role clicks under load.
- Direct timing (lat.py): hidden queryAXTree 30.0 s error, mouseMoved 5.0 s; visible 0.01 / 0.02 s. Selector click or hover in a hidden tab works but takes ~5.6 s.
- A click that opens a target=_blank link triggers it: ui.shadcn.com `click --role link --name 132k` returns ok with the old url and no mention of the new tab (H5); the next `--role` click on the original tab then fails after 30 s. 2/2.
- snapshot, a11y, wait, press, type, screenshot, fill --selector work in a hidden tab.
- Workaround: `raw T Page.bringToFront` (undocumented; no chromectl command). Message never mentions the hidden tab.
- Cause: dom.py:318 fixed timeout=30, no bringToFront anywhere (reading). Why Chrome stalls: guess (no frames produced when hidden).
- Affects --role on click/fill/hover. expand and ref re-find use the same role_matches (by reading, not run).

### L2-4 `fill` reports ok while the value is empty, truncated or rejected — silent-wrong, high (H1 confirmed)
- Fixture `form.html`, `react.html`; 2/2 each, and output echoes the REQUESTED value:
  date 2026-03-15 -> ""; time 14:30 -> ""; datetime-local -> ""; month -> ""; number "abc" -> ""; maxlength=4 "123456789" -> "1234";
  React-controlled input that rejects changes -> unchanged. `fill-form` reports the same false ok per field.
- AntD DatePicker `fill ... notadate --enter` -> ok, picker keeps 2026-03-15 (2/2, load window, not timing dependent).
- Native date has no fill route. `press` digit by digit works but is locale ordered (03152026 became 2026-12-03 here).
- Cause (reading): dom.py:488-506 insertText then a change event, no readback; date/time types not special-cased.
- Fix idea: set date/time types via the native value setter; read back and return `actual`.

### L2-5 `press Space` does nothing — silent-wrong, high
- `press T Space --selector '#b'` on a native button and on a checkbox: ok, no click, no toggle. 2/2. Enter works on the button.
- Page sees keydown key="" (empty). Control: raw event with key " " activates the button.
- Cause (reading + control): cli.py:1466 and _press_key send key:"Space" instead of " ".

### L2-6 `--text` picks the wrong element, `--exact` ignored for text — silent-wrong, high (H9 confirmed)
- AntD Cascader open: `click --text Hangzhou`, `--text "West Lake"` -> ok twice; mousedown landed on another demo's readonly select on the page; cascader still "Please select". 2/2, third run identified the hit element.
  Workaround: `--role menuitemcheckbox --name Hangzhou --exact`.
- Fixture `exact.html`: `click --text Save --exact` clicks "Save as draft". 2/2. `--role button --name Save` (no --exact) also does.
- Output only echoes the query: no tag, matched text, or match count.
- Cause (reading): dom.py:88 pick = first visible; cli.py:2232 by_text never receives `exact`. Help does scope --exact to --name, but it is accepted silently.

### L2-7 `expand` cannot see items below the fold — loud-failure with a false reason, high
- MUI TreeView (mui.com/x/react-tree-view/simple-tree-view/items): `expand --path "Data Grid > @mui/x-data-grid-pro"` -> `not-found: no tree/menu item named 'Data Grid'`; tree is at y=578, viewport 469. After scrollIntoView the same command works.
- Site 2 tabs in the load window + 1 at load 7-14; fixture `tree.html` 2/2, one at low load. `click --role treeitem` on the same item scrolls and works.
- Cause (reading): dom.py:926 filters with _has_box, which uses the viewport-clipped _quad.

### L2-21 `--role` picks a match by scroll position, no ambiguity notice — silent-wrong, high (H9)
- `dup.html`: `click --role button --name Edit` clicks FIRST at the top and SECOND after scrolling; same command, same output, no match count. 2/2. Fixture only.
- Cause (reading): dom.py:343-350 returns the first hit with a viewport-clipped box.
- No `--nth` option exists, and snapshot gives no row context: TodoMVC shows several identical `checkbox "Toggle Todo"` and never the todo text, DataGrid identical "Select row". The agent cannot tell which ref is which row.

### L2-22 `close` reports failure for every tab it closes — false failure, high
- `close T --json` -> `{"ok":false,"error":{"kind":"close-failed","message":"could not close ...: Expecting value: line 1 column 1 (char 0)"}}`, exit 1, but the tab is gone from `list`. 4/4 printed payloads, 4/4 more exit codes, incl. local fixtures.
- Cause (reading + curl): Chrome answers /json/close with plain text `Target is closing`; _http ends in json.loads(text) (cli.py ~194), caught at cli.py:293-299.

### L2-8 `type` reports ok when nothing was typed — silent-wrong, medium
- MUI X segmented date: click Month, `type T 04162027` -> ok, value unchanged. 3/3. `press 0 4 1 6 2 0 2 7` works (04/16/2027).
- Nothing focused: `type T hello` -> ok, activeElement BODY, all inputs empty. 2/2. No keydown events are sent (insertText, cli.py:1612; reading).

### L2-9 `fill-form` submits after a field failed, exit 0 — silent-wrong, high
- `--set '#a=1' --set '#b=2'(readonly) --submit '#go'` -> `{"fields":[..,{"selector":"#b","ok":false}],"submitted":true}`, exit 0, no top-level ok, no reason; the form was submitted with b empty. 2/2.
- Cause (reading): cli.py:1846-1866 swallows DomError and goes on to submit.

### L2-10 No modifiers or function keys in `press`; no double-click, scroll, drag — missing-capability, high (H4 confirmed in part)
- `press Meta+k`, `Control+K`, `Shift+Tab`, `F2` -> `unknown key`. Letters are sent with no code and keyCode 0. (reading: cli.py _press_key)
- Cmd+K search on ui.shadcn.com opens with a raw event carrying modifiers:4.
- TodoMVC edit: two `click`s in one run do not start editing (2/2, load window); raw mouse events with clickCount 2 do. DataGrid cell edit works via Enter.
- Virtual rows not in the DOM (react-window "Row 500", DataGrid) need eval scrollTop. Drag and right-click not tried.

### L2-11 H3: checkbox/switch covered by its own styled label is rejected — loud-failure, medium
- Fixture `react.html`: `click --role checkbox` -> `obscured by <label>`; role=switch -> `obscured by <span>`. 2/2 incl. low load. `--text` on the label works.
- Real sites: MUI switch, radio, DataGrid checkbox and TodoMVC toggle-all all work by role. MUI Slider fails the same way (`obscured by <span.MuiSlider-thumb>`, 2/2) and `fill` refuses range inputs; `press ArrowRight --selector` works.

### L2-12 Snapshot: 200-item cap undisclosed; aria-hidden background resurfaces under a modal — silent-wrong, medium (H7 cap confirmed)
- MUI Autocomplete page: count 200 by default, 600 with --max 100000; payload and table say nothing about truncation. `count` is computed after the cut (cli.py:2307, dom.py ~864-868).
- MUI Dialog open: 224 of 231 entries are `generic-clickable` page elements behind the backdrop; dialog buttons come last. 2/2. Clicking one is correctly refused as obscured. Cause (reading): dom.py ~808-818 adds click candidates whenever the AX node is ignored.

### L2-13 Default viewport 756x469 gives mobile/tablet layouts — poor-ergonomics, medium
- nextjs.org `--role link --name Installation` and react.dev "Thinking in React": `not found` by default; both work after `emulate --width 1440 --height 900` in the same `run`. 2/2 failures and 2/2 wide successes per site.
- `emulate` reverts on exit, so separate commands need `start -- --window-size=...`. cli.py:771-777 sets a size only for --stealth.

### L2-14 `eval` text output parses Rich markup — silent-wrong + crash, medium
- `eval T "'arr [red]x[/red] items[0] [bold]'"` prints `arr x items[0]`; `eval T "'a [/b] c'"` dies with a MarkupError traceback. 2/2 each; --json is correct. Also hard-wraps at 80 columns when piped.
- Cause (traceback): cli.py:1327 console.print(val). `text` crashes the same way on a page containing `[/b]` (cli.py:1369, 1 run).

### L2-15 `read` returns ok-looking empty output on shadcn docs — silent-wrong, medium
- ui.shadcn.com base/dropdown-menu and base/button: `"markdown": "", "chars": 0`, exit 0, no hint; `main` has 3668 and 3754 characters. 2 pages at low load, plus 1 earlier. Cause: readability extraction (guess). `text` works.

### L2-16 No hydration signal — poor-ergonomics, medium
- Fixture `hyd.html` (handler attached after 4 s): `open` then click -> ok, counter stays 0; also after `goto --wait networkidle`. 2/2. No real-site case was demonstrated.
- AntD select page: one snapshot right after `open` listed 49 elements and no combobox, versus 570 seconds later, no hint. Seen once under load (of 4 runs); 3/3 fine at low load: unconfirmed.

### L2-20 Cross-origin iframe omitted without a word — silent-wrong, medium (H2 confirmed)
- On react.dev/learn/state-a-components-memory `snapshot` gives 99 items, 0 with `frame`, no hint, though the Sandpack preview has a Next button; `wait --text Homenaje` on the page times out. Both 2/2 at low load.
- Workaround works well: `list --json` shows the frame as its own target, and text/snapshot/click against that id update React state (useState counter 0 -> 1, 2/2). Cause (reading): dom.py ~699-714 skips out-of-process frames with `pass`.

### Low
- L2-17 `goto --wait networkidle` spends the full 15 s and returns networkIdle:false with ok:true on react.dev/learn and ant.design (2/2 each, low load). nextjs.org and mui.com settle in 2-4 s. H6 partly confirmed; what keeps those two busy was not traced.
- L2-18 `wait --selector button --url /nomatch` returns ok on the selector alone (2/2); `click --selector X --text Y` ignores the text (2/2). cli.py:1811-1822, 2229-2233.
- L2-19 AntD Select `--role option --name yiminghe` fails "(not visible)" (2/2): AntD's ARIA options are 0 px wide mirrors. `--text` works. `wait --selector 'input[type=file]'` times out because it needs visibility; `upload` itself works.


## How an agent is misled, and fix ideas
| ID | misled how | fix idea |
|---|---|---|
| 1, 2 | acts on the wrong record and logs success | verify saved role+name; refuse non-unique refind |
| 3 | thinks the element or page is broken | bring the tab to front; cap CDP calls at --timeout; name the hidden tab |
| 4, 8 | moves on with an empty or wrong field | read back, return `actual`, fail on mismatch |
| 5 | believes a toggle happened | send key " " |
| 6, 21 | believes the named item was clicked | return tag/text/match count; prefer exact and topmost; honour --exact |
| 7 | concludes the menu item does not exist | use unclipped boxes in _segment_match |
| 9 | reads exit 0 as success of a half-filled form | do not submit after a failed field; top-level ok; exit non-zero |
| 10 | no route, falls back to raw/eval | modifiers in press; dblclick, scroll |
| 11 | thinks the control is blocked | accept a hit on the control's own label |
| 12, 20 | treats a partial list as the whole page | report total, truncated, skipped frames; drop aria-hidden |
| 13 | concludes a nav link is missing | desktop default window size |
| 14 | reads altered data | print with markup=False, no wrapping |
| 15 | concludes the page is empty | fall back to text, or hint |
| 16 | assumes the click took effect | report whether DOM/url changed |
| 22 | retries or reports a leak | accept a non-JSON 200 |

## Site x core command (ok / part / fail / n-t = not tried)
| site | open | goto idle | wait-text | snapshot | read | text | links | click role | click text | click ref | fill | back | screenshot |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| TodoMVC | ok | ok | ok | ok | part (banner only) | ok | ok | ok (front tab) | ok | ok | ok | ok | ok |
| react.dev | ok | never idle | ok | part (no iframes) | ok | ok | ok | ok (wide) | n-t | ok | ok | ok | ok |
| nextjs.org | ok | ok | ok | ok | ok | ok | ok | part (L2-13) | ok | ok, new tab not reported | n-t | ok | ok |
| mui.com | ok | ok | ok | part (cap, modal) | ok | ok | ok | ok | ok | ok | ok | ok | ok |
| mui.com/x | ok | ok | ok | part (cap) | ok | ok | ok | ok | ok | FAIL after scroll (L2-1) | ok | ok | ok |
| ant.design | ok | never idle | ok | part (cap) | ok | ok | ok | part (L2-19) | part (L2-6) | ok | part (L2-4) | ok | ok |
| ui.shadcn.com | ok | ok | ok | ok | FAIL (empty) | ok | ok | ok | n-t | ok, new tab not reported | ok | ok | ok |

`close` is wrong on every site (L2-22). n-t cells were left for time.

## Works well
- React controlled inputs: plain, transforming, masked phone, textarea, native select, clearing: React state verified.
- MUI Autocomplete, Select, Radio, Switch, Dialog, Transfer list; MUI X segmented date by spinbutton, calendar popup, cell edit via Enter.
- Radix/shadcn dropdown with hover submenu; AntD virtual Select by filter + Enter; Cascader with --role --exact; AntD upload.
- Occlusion is detected and names the covering element. Client-side back/forward and wait --url were correct on TodoMVC, nextjs.org, shadcn.

## Refuted / not confirmed
- H3 on MUI switch/radio/DataGrid checkbox and TodoMVC. H6 on nextjs.org and mui.com. back/forward reporting a wrong URL: not seen.

## Not covered
- TodoMVC hover-revealed delete button: the shell command containing it was denied by the Claude Code removal safety check, so it was left out.
- H5 dialogs/beforeunload, H8, H11; TanStack Virtual demo; AntD Table sort effect; radix-ui.com; MUI Menu and time pickers; drag, right-click; daemon mode; headful.
