# Lane 1: classic server-rendered, document-heavy pages

Chrome 159, repo HEAD e4dcac4, headless default window (756x469 CSS px). Fixtures: `out/1/fx/*.html`, server `out/1/srv.py` (port 8810).
Timing note: load average was 500-950 from ~12:55 to 13:16. Timing results from that window are marked, see "Re-verification".

## Findings

### L1-1 `read` silently drops the main content (silent-wrong, critical)
Command: `cx 1 read <id> --json`. Always exit 0, plausible markdown, no warning, no hint about how much of the page was left out.
| page | text chars | read chars | what is lost |
|---|---|---|---|
| gov.uk/vehicle-tax, /browse/driving, /check-mot-history | 3-4k | 271 | everything: `read` returns ONLY the cookie banner (0/47, 0/41, 0/32 main blocks). A gov.uk 404 page gives the same 271 chars |
| HN item 51062875 | 155k | 380 | all comments (4/781 paragraphs), e.g. "This is based on their own benchmark, ECI [0]..." |
| RFC 9110 html | 440k | 2,780 | returns the acknowledgements |
| docs.python.org json | 27k | 5.1k | h1, intro, most functions (57/183 p, 3/15 pre) |
| wordpress.org/news | 1.8k | 227 | returns the footer blurb "Contribute to WordPress"; no posts |
| en.wikipedia World_War_II | 169k | 146k | lead, infobox, Background, Pre-war events, See also, Notes; starts at "Course of the war" |
| MDN table, Array/map | 21k, 6k | 26k, 5.5k | the defining first paragraph, most h2/h3 |
Independent check: innerText blocks of main/article compared with read output (`cov.py`); the text is present in `text` and outerHTML.
Minimal repro: `fx/cookie.html` (returns banner only), `fx/thread.html` (30 users kept, all 30 comments gone), `fx/list.html` (nested list items and a whole table gone).
Cause (confirmed by reading): cli.py:1776 passes outerHTML to readability `Document().summary()` and never compares the result to the page.
Misleads: an agent concludes "the thread has no comments" / "the page only has a cookie notice".
Fix idea: prefer main/article/[role=main], report coverage (read chars vs innerText), fall back to whole body when low.

### L1-2 `screenshot --full` repeats the top of the page below 16,384 px (silent-wrong, high)
`cx 1 screenshot <id> --full --out tall.png --json` -> ok:true, PNG 756x24060. From y=16384 the image is the top of the page again.
Check: viewed crops (sticky header reappears at 16384, bands 16+ never appear); on MDN (27,355 px) crop 16384-18384 is pixel-identical to 0-2000.
Repro: `fx/tall.html` + MDN. Cause: cli.py:1423 one captureScreenshot clip, no height limit/tiling (GPU texture limit is a guess).
Also: lazy images below the first viewport are missing in the --full image (fixture: bands 5, 10, 15 have no image); nothing says so.

### L1-3 `fill-form --set 'input[name=pass]=x'` fills the WRONG field and says ok (silent-wrong, critical)
Result: `{"fields":[{"selector":"input[name","ok":true}]}`; page afterwards: username = `pass]=hunter2`, password empty.
Repro 2/2 on `fx/login.html`, plus 2/2 on `/nav` where the submit then sent a wrong value.
Cause (confirmed): cli.py:1842 `s_.split("=",1)` splits inside the attribute selector; the CSS parser auto-closes `input[name` to a valid `input[name]`.
Misleads: ok:true, and a password lands in a visible field. Fix idea: split at the first `=` outside brackets/quotes.
Related: `fill-form` with missing fields and a failed submit exits 0 with no top-level `ok` (2/2), against the documented "non-zero exit on failure".
Also fill `abc` into number and an ISO date into date reports ok:true, value stays empty; maxlength truncates silently (2/2, H1).

### L1-4 Load failures and HTTP errors are reported as success (silent-wrong, high) - H11
- `open` on dead domain, expired TLS, httpbin 404/500: ok:true, no error field. Exit 0 checked unpiped for the dead domain, httpbin 404, expired TLS and a local 404 with body. Text mode prints `opened`.
- `goto`: ok:true, exit 0, `loaded:true`, with `error: net::ERR_...` beside it; text mode prints "navigated ... (loaded)" and drops the error.
- 404/500 WITH a body: no status anywhere, in `open` or `goto`.
- Cloudflare block page (phpbb.com): ok:true, only the title hints at it.
- `open example.com` (no scheme) or `open "not a url"`: ok:true on about:blank. `goto example.com` fails correctly.
- `open` on a page slower than 10 s: ok:true, empty title, no `loaded` field.
- `goto` to a redirect returns the requested URL, not the final one (`open` returns the final one).
Cause: cli.py:1151-1162, 233-267 (cap), 1204-1260 (`out["error"]` with ok:true; render ignores it).

### L1-5 Page text in [brackets] vanishes, or crashes the command, in text mode (silent-wrong, high)
`text`, `eval`, `links`, `snapshot` without --json: "[pdf]", "[citation needed]", "arr[i]", "[draft]", button "[x] Close" print as "", "", "arr", "", "Close".
A page containing `[/b]` crashes with a raw rich MarkupError traceback, exit 1. 2/2 on `fx/brackets.html`, `fx/badmark.html`. `read` and all --json output are fine.
Cause: `console.print(txt)` with rich markup on (cli.py:1370, 1327, 1741, 2292). Fix idea: markup=False/escape.

### L1-6 `extract` parallel arrays shift when a row lacks a field (silent-wrong, high)
`--field 't=.t[]' --field 'p=.price[]'` on 4 rows, row 1 without price -> 4 titles, 3 prices; price of row 2 lines up with row 1. No row-scoped mode exists (missing-capability). 2/2 `fx/rows.html`.
Also: `h=.t@href[]` returns null silently, the working order is `.t[]@href`, but help and docs say `selector[@attr][]` (docs; cli.py:1746-1755). `a[href*="@"]` is also cut at the @ -> null.
Invalid CSS -> KeyError traceback, no JSON on stdout with --json (cli.py:1770). All 2/2.

### L1-7 --text / wait --text fail on ordinary inline markup (loud-failure, medium)
`Wor<b>ld</b>`, `H<sub>2</sub>O`, `<a>Poland</a>, and` do not match "World", "H2O", "invaded Poland, and"; "H 2 O" does. 2/2 `fx/split.html`.
Cause: dom.py textOf adds spaces around every child element. Turkish: "ışık" does not match "IŞIK", "ısparta" does not match "ISPARTA"; İ/i works. Curly vs straight apostrophe does not match. `cafe`/`café` do not match (arguably right).

### L1-8 --text picks the first match, clickable or not, without saying it was ambiguous (silent-wrong, high) - H9
`<p>Delete</p><button>Delete</button><button>Delete</button>`: `click --text Delete` clicks the paragraph, ok:true, nothing happens. Same with an h2 "Download" above the link. `--role button --name Delete` takes the first of two silently. 2/2.
Cause: dom.py `pick` (first visible innermost).

### L1-9 `seo --json` emits invalid JSON for long values (loud-failure, high)
A description longer than the 80-column console is wrapped with raw newlines inside the string; json.loads fails. 2/2 `fx/seo2.html`.
Cause: cli.py cmd_seo prints `console.print(JSON(...))` instead of out_json.
Accuracy: `alt=""` counted as missing, `mailto:`/`tel:` counted as external, JSON-LD `@graph` shown as "?", `meta name="Description"` reported missing (all on `fx/seo.html`).

### L1-10 `open` on an attachment URL crashes (loud-failure, medium)
Re-verified at load 9-16 (6 tries): 2 raw WebSocket tracebacks with empty stdout under --json, 3 `connection` errors, 1 `no-target`. Under load the split was similar. No try mentioned a download. Cause: the tab closes itself while new_target/_await_load use it (cli.py:253, 280-290); websocket exceptions are not caught in dispatch (cli.py:4856).

### L1-11 Snapshot cap is not disclosed (silent-wrong, medium) - H7
WWII: `count: 200`, real total 4002; neither JSON nor text says it was cut (cli.py:2309, dom.py:856). Of the total, 37 are in the viewport; "[show]" navbox buttons were dropped. HN also stops at 200.

### L1-12 PDF: text, read, snapshot, links all empty with ok:true (missing-capability, medium)
goto's only hint is "page looks unrendered (SPA?)", which is wrong for a PDF. The same SPA hint appears on short static pages.

### L1-13 `links` loses titles (silent-wrong, medium)
Dedupe by href keeps the first anchor: image link + headline -> text "". No alt/aria-label fallback. Hidden links are listed unmarked; mailto/javascript count as external. 2/2 `fx/links.html`, cli.py:1714.

### L1-14 Smaller items
- `read --json --out F`: F is never written, no error (2/2, cli.py:1791).
- `read` keeps relative links relative (HN `item?id=..`), unusable outside the tab.
- Click opening a new tab gives no signal (tabs +1, url unchanged) (2/2, H5).
- Click returns before a streamed page finishes: `text` right after shows 11 of ~200 chars (2/2).
- `open` titles come HTML-escaped (`&lt;table&gt;`) on MDN.
- Size: WWII `links --json` 568 KB, `read` 148 KB, `text` 177 KB; no --max for JSON.

### L1-15 `goto --wait networkidle` never settles when the page has a cross-site iframe (loud in JSON, medium) - H6
`fx/oopif.html` (one static page, one 127.0.0.1 iframe inside a localhost page): networkIdle:false after the full timeout, 2/2. Same page with a same-site iframe: idle at once, 2/2. MDN: full 25 s, 2/2 at load < 25, although the network had been quiet for 11 s with 8 requests "in flight", the sampled ones all iframe Document requests.
Cause: NetworkTracker (dom.py:564) sees requestWillBeSent on the page session, but the finish event does not arrive there (that it goes to the iframe's own session is inferred). A separate `wait --network-idle` afterwards returns at once because it starts with an empty set.
JSON says networkIdle:false; text mode prints nothing about it. The hint printed is "try wait --network-idle".

### L1-16 One hidden control costs every snapshot 3 seconds (poor-ergonomics, medium) - H7
`fx/vis.html` (one visible, one visibility:hidden button): 3.3 s and 3.4 s; without the hidden button 0.29 s and 0.35 s (load 9-16).
Cause (confirmed by reading and by listing the missing ids on WWII: 54, all visibility:hidden): `_must_cover` (dom.py:669) ignores visibility, those ids never enter the AX tree, so `_ax_nodes` always runs to its 3 s deadline.

### L1-17 Large replies are slow because of pure-Python UTF-8 validation (poor-ergonomics, medium)
WWII at load 9-24: snapshot 6.8-7.0 s, 3.9-5.4 s with skip_utf8_validation=True; fetching outerHTML 0.71-0.76 s against 0.20-0.21 s. Measured by monkeypatching in my own script, repo untouched.
Cause: websocket.create_connection without skip_utf8_validation (cli.py:339). Under heavy load the gap was 37-43 s against 9-10 s.

### L1-18 Default window is 756x469, so sites serve their narrow layout (poor-ergonomics, medium)
Wikipedia hides its search box (`fill --selector input[name=search]` times out as "not visible" on en/ar/tr until the Search link is clicked; then it works). docs.python.org hides the sidebar and "next" link. `start` does not mention the window size; docs mention it only under --stealth.

### L1-19 Bot checks are not signalled (site-block, low)
phpbb.com (Cloudflare block) and forums.debian.net ("Making sure you're not a bot!"): `open` ok:true; `read` returned the interstitial. Not pursued further.

### L1-20 JSON inflates non-Latin text 2.7x (poor-ergonomics, low)
Arabic Wikipedia `text --json`: 455,814 bytes for 168,310 bytes of UTF-8. Cause: json.dumps default ensure_ascii (cli.py:77).

### L1-21 Ambiguous target is silent (poor-ergonomics, low)
Two tabs open on dup.html: `eval dup.html 1` runs in one of them without a warning (1 run).

## Re-verification / withdrawn
- WITHDRAWN: `screenshot --full` timing out after 30 s on Wikipedia. 4 failures under load; 4/4 succeeded in 6.6-10.7 s at load < 25 (and show the L1-2 repeat).
- NOT REPRODUCED: `text` timing out after a 204 (1 time under load, 0/5 otherwise).
- Snapshot of 13-37 s on Wikipedia was mostly load; 6.6-8.6 s when quiet.

## Site x command
| site | open/goto | networkidle | snapshot | read | text/links | click role/text/ref | fill | back | screenshot |
|---|---|---|---|---|---|---|---|---|---|
| HN | ok | ok | partial (cap) | list ok, thread FAIL | ok | ok | n-a | ok | ok |
| en.wikipedia | ok | ok | partial (cap, slow) | partial | ok | ok | partial (search hidden) | ok | ok; --full wrong |
| ar / tr wikipedia | ok | ok | partial (cap) | partial | ok | ok | partial (search hidden) | ok | ok |
| MDN | ok | FAIL | partial (cap) | partial | ok | ok | n-a | ok | ok; --full wrong |
| gov.uk | ok | ok | ok | FAIL | ok | text: clicked non-link text, no effect | n-a | ok | ok |
| wordpress.org/news | ok | ok | ok | FAIL | ok | ok (text not run) | n-a | ok | ok |
| Discourse | ok | ok | partial (cap) | list partial, topic mostly ok | text ok, links n-t | ok | n-a | ok | ok |
| docs.python.org | ok | ok | ok | FAIL | ok | partial (narrow layout) | ok | n-t | ok |
| phpBB (2 hosts) | blocked | n-t | n-t | interstitial | n-t | n-t | n-t | n-t | n-t |
n-t = not tested.

## Works well
- click/back/forward/fill --enter into pages with 2-4 s server delay: next command saw the new page every time (2 rounds, incl. inside `run`).
- Charsets: windows-1254 (with and without header) and Shift_JIS decode correctly. RTL and Turkish pages click fine by role and text.
- JSON, XML and plain-text URLs read correctly through `text` (XML with Chrome's viewer banner). Fragments: click, goto same-document, back restore position.
- Code blocks, footnote links, images with alt and definition lists survive `read` when it picks the right block. `text` is a dependable fallback for `read`.
- Error kinds under --json are clear; viewport screenshots and pdf worked everywhere tried.

## Hypotheses
Confirmed: H1 (number/date/maxlength), H5 (new tab gives no signal; dialogs not tested), H6 (cross-site iframes), H7, H9, H11.
Refuted: stale page after click/back on slow servers (my own prediction). Exception: streamed pages read partially.
Not touched: H2, H3, H4, H8, H10.

## Not covered
Working phpBB viewtopic page, bfcache flags (only that back lands correctly), human-mode pdf, `extract` on live sites, HTTP auth, `read` beyond the pages listed.
Harness note: at ~12:55 I restarted my fixture server with `pkill -f` on a pattern that included the bare text `../srv.py`; a lane that had launched its own server that way would have lost it.
