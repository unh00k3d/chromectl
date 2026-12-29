# Lane 7: canvas / WebGL, rich editors, iframes
Chrome 159, repo HEAD e4dcac4, default headless start. The machine was overloaded ~12:55-13:16 (load 500-950).
Every finding below was re-run after 13:23 with 1-min load mostly 5-30 (peaks to ~50, noted) unless tagged
"SEEN UNDER LOAD, UNCONFIRMED". Fixtures: out/7/fx/ (serve on 127.0.0.1:8870). Scripts: out/7/*.py;
low-load logs: code_low.txt, frames_low.txt, oopif_low.txt.
"cx" = `cx 7`; T = tab id.

## Findings

### L7-1 `close` always reports failure although the tab closes
class: false error (loud-failure) | severity: critical | all sites
cmd: `cx close T --json`
out: {"ok":false,"error":{"kind":"close-failed","message":"could not close ...: Expecting value: line 1 column 1 (char 0)"}}
expected: ok:true. check: tab gone from `list` 5/5; `curl /json/close/ID` = HTTP 200, body `Target is closing`.
repro: every close (5/5 checked explicitly, dozens more). minimal: any page, about:blank included.
cause (confirmed by reading + curl): cli.py:192 `_http` runs json.loads on a plain-text body; caller cli.py:293.
misled: agent retries, or stops a `run` (a failing step aborts the batch). Internal close_target() swallows it.
fix: do not JSON-parse /json/close (or use Target.closeTarget).

### L7-2 `press Space` reports ok but does not activate anything
class: silent-wrong | severity: critical | fx/keys.html
cmd: `cx press T Space --selector '#cb' --json` -> {"ok":true,"pressed":["Space"]}
check: checkbox stays unchecked, <button> gets no click, listener sees event.key === '' (keyCode 32). `press T " "` does toggle it.
repro: 4/4 fresh tabs (2 at low load).
cause (confirmed by reading): cli.py:1466 KEYMAP + cli.py:1481 `_press_key` send key="Space", which is not a DOM key name (should be " ").
fix: send key " ", code "Space".

### L7-3 `fill` on Monaco (textarea builds, 0.52) reports ok but keeps the old document and mangles the new text
class: silent-wrong | severity: critical | fx/monaco.html (120-line JS doc)
cmd: `cx fill T "$CODE" --role textbox --json` (the ref/role that snapshot offers) -> ok:true
check: getModel().getValue(): new text sits above the 120 old lines (len 1897, wanted 56). A second fill of "short" replaces only one
line. fill "" removes a few lines. repro: 4/4 (2 at low load).
cause: dom.py:136 JS_SELECT_ALL selects the hidden textarea, which holds only a window of the model (reading + behaviour); no read-back in fill().
workaround: click `.view-lines`, raw Meta+A keyDown (modifiers 4), then `type`: replaced everything 2/2.
fix: for code editors select all with a real Cmd/Ctrl+A; read back and report a mismatch.

### L7-4 `goto --wait networkidle` never settles on a page with a cross-origin/sandboxed iframe or any Web Worker
class: silent-wrong/slow | severity: high | fx/cross, sandbox, worker, blobworker
cmd: `cx goto T URL --wait networkidle --timeout 20 --json` -> ok:true, networkIdle:false after 20.3-20.5 s; these are static pages.
repro at load 7-19: cross 2/2, sandbox 2/2, worker 2/2, blobworker 2/2. Controls plain and same-origin iframe: idle in 1.0 s, 4/4.
Same symptom in the wild (idle runs were under load): Monaco, CodeMirror try, three.js, MapLibre, tldraw, TinyMCE docs, Quill, Stripe,
JSFiddle, ECharts, Highcharts, YouTube, SortableJS. Those may have other causes too.
JSON discloses networkIdle:false. Human output just says "(loaded)", nothing about idle failing.
A separate later `wait --network-idle` succeeds, because its tracker starts empty.
cause: dom.py NetworkTracker (~:560-595) counts requestWillBeSent on the page session, but the finish event for frame/worker requests goes to
the child target's session. Controls fit this; I did not log the raw events, so: strong inference.
AGENTS.md recommends this exact flag as step 1 for SPAs. fix: drop requests handed to another target; age out stale in-flight ids.

### L7-5 `wait --text X --gone` returns ok at once while X is visible inside an iframe
class: silent-wrong | severity: high | all frame types
cmd: `cx wait T --text INNERHEAD --gone --json` -> {"ok":true,"waited":"text 'INNERHEAD' gone"} in 0.3-0.5 s; the text is on the screenshot.
repro: 6/6 frame types, twice each. cause (confirmed by reading): dom.py:553 checks the main frame only.
fix: search all frames, or state that iframes were not searched.

### L7-6 iframe content is dropped without a word
class: silent-wrong | severity: high | table below
snapshot leaves out cross-origin and sandboxed frames; text/read/links/extract/a11y leave out ALL frames; extract returns null.
No output has a field saying an iframe was skipped. Stripe demo: 13 items, no card fields (repro once at low load, once under load),
yet the card frame target lists number/expiry/CVC.
The human snapshot table lists iframe items with no mark; only JSON has "frame":true (repro 2/2).
cause: dom.py:699 `_ax_fetch` swallows out-of-process frames ("needs its own session"); cli.py:1334/1356/1714/1758/1776/3874 are top-document only.
fix: include frames, or at least add `"unseenFrames":[{url,targetId}]`.

### L7-7 same-origin, srcdoc and nested iframes cannot be driven; the advice given is wrong
class: missing-capability | severity: high | TinyMCE, fixtures
`click --ref` on a listed iframe item: "open the frame's URL in its own tab to act on it". For srcdoc / about:blank frames (TinyMCE) there is no
such URL, and for others a new tab loses the page state. The entry carries no frame URL. By selector/role/text the error is only "not found".
For cross-origin frames the right advice would be "use target <id>", which works (see Works well).
repro: 2/2 per type. cause: dom.py:896 ref_locator, dom.py:861.
workaround (TinyMCE, 4/4): click the <iframe> element by selector, then `type`; or eval into contentDocument.

### L7-8 no modifier shortcuts, function keys, drag, scroll, double/right/modifier-click, coordinate click
class: missing-capability | severity: high | all canvas/editor sites
`press Meta+a|Control+a|Shift+Tab|F2|F5|Insert` -> loud "unknown key". No commands for the rest.
All work through `raw Input.*`: Excalidraw draw 2/2, dblclick, contextmenu, shift-click, ctrl-wheel, Leaflet wheel zoom 14->16 2/2, Meta+A.
fix: `press Meta+a`, `click --double/--right/--modifiers/--at x,y`, `drag`, `scroll`.

### L7-9 a drag done as separate `raw` calls loses the drop, then every later `click` reports ok but does nothing
class: silent-wrong (after raw use) | severity: high | fx/input.html, SortableJS
Native HTML5 drag: press/move/release as separate commands gives dragstart but no drop. After it 3/3 `click --selector '#c'` say ok:true with zero events
delivered. repro: 3/3 fresh tabs at load 10-14, plus 2/2 earlier. `reload` cures it (2/2).
Same steps inside one `run`: drop works (fixture 2/2, SortableJS 2/2; separate calls on SortableJS 0/2).
Pointer-based drags (canvas, Excalidraw) DO work across separate calls.
cause: guess: Chrome's drag session is tied to the CDP connection, which each command closes. fix: a `drag` command; document "use run".

### L7-10 `type` and `press` report ok when nothing received the input
class: silent-wrong | severity: high | fx/plain.html
`cx type T "lost text" --json` with focus on <body> -> {"ok":true,"chars":9}; nothing on the page changes. repro 2/2 at low load (also after failed clicks on
Monaco, CKEditor, Quill pages). cause (confirmed by reading): cli.py:1606 never checks activeElement.
fix: report the focused element; warn when it is not editable.

### L7-11 `raw` prints invalid JSON once a string is longer than the 80-column width
class: silent-wrong for parsers | severity: high
`cx raw T Page.captureScreenshot '{...}'` or Runtime.evaluate with a long string: line breaks are inserted inside the string; json.loads fails.
repro 3/3. cause (confirmed by reading): cli.py:2499 prints via rich `JSON`. `raw` also has no --json, though the docs say every command does.
fix: print(json.dumps()).

### L7-12 current Monaco (0.55, EditContext) is invisible to snapshot and not fillable
class: missing-capability | severity: medium | fx/monaco55.html
snapshot lists two unnamed generic-clickables, no textbox; `fill --role textbox` -> timeout "not visible" (element is 0 px wide). repro 4/4 (2 low load).
cause: dom.py snapshot()/JS_STATE need a non-zero box. workaround: click `.view-lines` + `type`.

### L7-13 multi-line `type` into Monaco is corrupted by auto-indent/auto-close; ok:true
class: silent-wrong | severity: medium
56-char function becomes 90 chars, with extra indent and an extra `}`; repro 4/4 on each version. CodeMirror 6: `type` and `fill` exact 4/4, but per-key `press`
corrupts (74 chars, 4/4), as real typing would. cause: Input.insertText with newlines runs the editor's typing rules. fix: read-back; paste-style insert option.

### L7-14 `press` of a character sends empty code and keyCode 0
class: silent-wrong | severity: medium | fx/keys.html, input.html
Shortcuts bound on event.code/keyCode never fire (0 hits for r/R, 2/2, not timing-dependent). Ones on event.key work (Excalidraw "o").
cause (confirmed by reading): cli.py:1481.

### L7-15 nothing says "this page is mostly canvas"
class: poor-ergonomics | severity: medium
Two ECharts charts: snapshot gives 2 generic items; canvas chart is unnamed, SVG one is "0 10 20 30 40 Mon Tue Wed"; bars and values absent; `read` = "# Sales".
Excalidraw: toolbar only, drawn shapes not mentioned, no hint (2/2). fix: hint with canvas size and "use screenshot + coordinates".

### L7-16 no element or clipped screenshot, no scale; iframe targets cannot be shot
class: missing-capability | severity: low
`screenshot` has only --full/--out. `resize --scale 2 --shot` works (800x600 for 400x300). On an iframe target screenshot and reload fail loudly:
"Command can only be executed on top-level targets" (6/6). cause: cli.py:1423.

### L7-17 default headless viewport is 756x469
class: poor-ergonomics/docs | severity: low
Measured innerWidth/Height 756x469, screen 800x600: sites serve narrow layouts. CodeMirror /try editor was "not visible" 2/2 there: SEEN UNDER LOAD,
UNCONFIRMED, and the link to viewport width is a guess. Workaround: start -- --window-size.

### L7-18 HTTP 404 reported as ok (H11)
class: silent-wrong | severity: medium
open and goto (x2) of a dead flutter.github.io URL: ok:true, loaded:true, no status; only the title says "Page not found". One URL, 3 calls.

## Command x frame type (top tab as target; each run at least twice)
| command | same-origin | srcdoc | nested same-origin | cross-origin | sandboxed | says it missed something? |
|---|---|---|---|---|---|---|
| snapshot | listed, frame:true | listed | listed (all levels) | OMITTED | OMITTED | no |
| click/fill --ref | refused | refused | refused | no ref | no ref | yes, poor advice |
| click/fill role, text, selector; type --selector | not found | not found | not found | not found | not found | no |
| wait --text | timeout | timeout | timeout | timeout | timeout | no |
| wait --text --gone | FALSE ok | FALSE ok | FALSE ok | FALSE ok | FALSE ok | no |
| text, read, links, a11y | omitted | omitted | omitted | omitted | omitted | no (a11y shows an Iframe node) |
| extract | null | null | null | null | null | no |
| html | tag only | srcdoc attribute text | tag only | tag only | tag only | no |
| screenshot | shown | shown | shown | shown | shown | n/a |
| in `list` as own target | no | no | no | yes, type iframe + parentId | yes | - |
| drive by id prefix | impossible | impossible | impossible | WORKS | WORKS | undocumented |
Cross-origin frame that itself holds a same-origin child: the child is again listed but not actionable, from either target.

## Site x core command (first pass, UNDER LOAD: ok/fail only, ignore timing)
idle = goto --wait networkidle. click/fill/back were not run on every site; see "Not covered".
| site | open/goto | idle | snapshot | text | read | links | shot |
|---|---|---|---|---|---|---|---|
| excalidraw | ok | ok | partial: toolbar only | 10 chars | partial | ok | ok |
| tldraw | ok | no | toolbar only | ok | partial | ok | ok |
| wonderous (Flutter) | ok | no | ok, semantics nodes | partial | partial | n-a | ok |
| OpenLayers | ok | ok | ok | ok | EMPTY | ok | ok |
| Leaflet | ok | ok | ok | ok | EMPTY | ok | ok |
| MapLibre | ok | no | cut at 200, map frame not mentioned | ok | ok | ok | ok |
| three.js | ok | no | ok | ok | ok | ok | ok |
| Monaco playground | ok | no | editor missing | ok | ok | ok | ok |
| CodeMirror try | ok | no | editor missing, preview frame missing | ok | partial | ok | ok |
| TinyMCE docs | ok | no | ok, frame items refused | ok | ok | ok | ok |
| Quill playground | ok | no | preview frame missing | ok | partial | ok | ok |
| Lexical, ProseMirror | ok | ok | ok | ok | ok | ok | ok |
| CKEditor demo index (no editor on it) | ok | ok | ok | ok | partial | ok | ok |
| SortableJS | ok | no | drag items absent from first items/27 | ok | ok | ok | ok |
| dnd-kit | ok | ok | ok | ok | WRONG: hidden "No Preview" text | n-a | ok |
| ECharts, Highcharts | ok | no | partial | ok | partial | ok | ok |
| JSFiddle, Stripe, YouTube demo | ok | no | embedded frame missing | ok | partial (Stripe: hidden "Completing your order" text) | ok | ok |
| herokuapp iframe | ok | ok | ok, frame item refused | ok | ok | ok | ok |

## Works well
- fill replaces the editor MODEL, not just the DOM: ProseMirror, Lexical, CodeMirror 6, Quill 2, CKEditor 5 41.4 (replace and clear, 2/2 each).
- Cross-origin/sandboxed frames driven by id prefix: snapshot, click (role/text/ref), fill, type, press, wait, text, read, goto all correct (4/4), frame offset handled.
- WebGL/canvas screenshots are not blank (three.js 2/2, Excalidraw, Flutter; I viewed them). Flutter semantics nodes were present unprompted; click Next moved page 1 -> 2 (once).
- `raw` mouse state survives separate calls for pointer-based drags. `run` keeps native drags intact.

## Hypotheses
H1 confirmed for Monaco; refuted for ProseMirror, Lexical, CodeMirror 6, Quill, CKEditor. H2 confirmed. H4 confirmed. H11 confirmed for 404 (one URL).
H6 confirmed, but wider than stated: static pages with a worker or cross-origin frame also never settle.
H7: 200 cap undisclosed: MapLibre returned count 200 with no truncation field (one site; cmd_snapshot has none). Slow ~3.5-4.2 s snapshots, and MapLibre
links shown as generic-clickable: SEEN UNDER LOAD, UNCONFIRMED. H3, H5, H8, H9, H10: not tested.

## Not covered
back; click by role/text/ref on every site; dnd-kit drag; MapLibre/OpenLayers interaction; YouTube playback; CodePen; Lexical/ProseMirror re-run at low load
(not timing-based); CKEditor/Quill hosted demos (local copies used); --headful; other Monaco versions; explicit --site-per-process (default isolation already gave separate frame targets).
