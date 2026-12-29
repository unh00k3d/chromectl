# chromectl across real web stacks: gap analysis and action plan

2026-12-27, repo HEAD `e4dcac4`, Chrome 159 headless, macOS. Analysis only; no product code was changed.

## Summary

chromectl's core works on every stack we tried: pages open, clicks are real mouse events, React/Vue/Angular/Svelte
state updates correctly from text input, and overlays and portals are handled. Its main weakness is **trust, not reach**:
`ok: true` means "the CDP call was sent", not "the thing happened". An agent has no way to tell the two apart.

Three facts matter most:

1. **Wrong results are reported as success.** `fill` can append instead of replace, a stale ref can act on another record,
   and `intercept --block` can let blocked requests through. All return `ok: true`.
2. **The model is one visible tab, one frame, no dialogs.** Background tabs, iframes, popups, `alert()` and open shadow
   roots each break some or all commands.
3. **The test suite hides this on macOS.** With no `google-chrome` on PATH, 96 of 183 tests skip and the run is green.
   With Chrome found, 1 is skipped, and still nothing asserts that `close` works. It reports failure every time.

## How it was tested

- **Fixed battery:** the same commands on 28 sites, re-run at normal machine load.
- **Eight exploratory lanes** (one subagent and one isolated browser each) on about 50 sites and demos: server-rendered,
  React/Next, Vue/Svelte/Angular, enterprise widgets, web components, end-to-end flows, canvas/editors/iframes, and
  partial navigation/CSP/traffic/daemon.
- **Verification:** the severe findings were re-run separately, one at a time, mostly on minimal local pages.

Evidence labels: **V** = reproduced again in that separate pass. **L** = reproduced by a lane only (at least twice unless noted).
Commands and pages for each finding are in [`2026-12-27-gap-repros/`](2026-12-27-gap-repros/README.md), with the lane reports.

Caveat: the machine was overloaded for about 20 minutes during the lanes. Timing findings from that window were re-run
afterwards or dropped.

## Battery results (28 sites, normal load)

| Check | Result |
|---|---|
| `open`, `snapshot`, `text`, `links`, `screenshot` | no errors on 28/28 |
| `close` | reports `close-failed` on **28/28**, though the tab closes |
| `goto --wait networkidle` | never settles on 6/28: GitHub, react.dev, Ant Design, svelte.dev, UI5, Monaco |
| `read` | returns under half as many characters as `text` on 10/28, and 0 on three |
| `snapshot` default cap | cuts 7/28 pages to 200 with no notice (Wikipedia: 5,003 elements) |
| `snapshot` time | 3.3 s or more on 14/28, 1.1 s or less on the other 14. The split fits a settle timeout, not page size |

| Site | Stack | Idle? | Elements | Snapshot s | Share role+name | read / text chars |
|---|---|---|---|---|---|---|
| Hacker News | server | yes | 200 | 0.5 | 31% | 8,819 / 4,091 |
| Wikipedia (WWII) | server | yes | 5,003 (cut) | 6.1 | 40% | 145,575 / 169,293 |
| MDN | server + web components | yes | 122 | 0.4 | 15% | 7,017 / 7,565 |
| the-internet | classic | yes | 82 | 0.4 | 0% | **0** / 1,356 |
| GitHub repo | Rails + Turbo + React | **no** | 194 | 3.4 | 15% | 6,979 / 5,955 |
| react.dev | Next.js | **no** | 86 | 3.8 | 41% | 13,627 / 13,015 |
| MUI Autocomplete | React | yes | 600 (cut) | 4.1 | 86% | 18,215 / 23,086 |
| Ant Design Select | React | **no** | 570 (cut) | 4.3 | 64% | 9,501 / 25,654 |
| SauceDemo | React SPA | yes | 3 | 0.3 | 0% | 182 / 161 |
| TodoMVC | React SPA | yes | 4 | 0.3 | 0% | 93 / 148 |
| Vuetify | Vue 3 | yes | 249 (cut) | 3.6 | 22% | 4,840 / 6,582 |
| Element Plus | Vue 3 | yes | 534 (cut) | 1.1 | 66% | 15,022 / 14,626 |
| nuxt.com | Nuxt SSR | yes | 107 | 0.5 | 9% | **102** / 5,555 |
| svelte.dev playground | SvelteKit | **no** | 141 | 3.4 | 3% | 1,153 / 612 |
| Angular Material tree | Angular | yes | 84 | 0.4 | 58% | 1,183 / 1,267 |
| angular.dev | Angular SSR | yes | 61 | 0.4 | 3% | 645 / 3,101 |
| Ext JS kitchen sink | Sencha, iframe | yes, 10 s | 59 | 0.4 | 7% | **0** / 47 |
| SAP UI5 | UI5 | **no** | 52 | 3.5 | 19% | 529 / 4,522 |
| jQuery UI datepicker | jQuery, iframe | yes | 96 | 0.5 | 8% | 1,162 / 2,188 |
| Shoelace | Lit web components | yes | 310 (cut) | 3.6 | 45% | 22,143 / 12,476 |
| YouTube | Polymer | yes | 9 | 3.6 | 0% | 101 / 124 |
| Ionic docs | Stencil | yes | 482 (cut) | 4.3 | 77% | 26,264 / 39,309 |
| Excalidraw | canvas | yes | 17 | 0.3 | 0% | 154 / 10 |
| Monaco | editor | **no** | 19 | 3.4 | 47% | 1,793 / 4,177 |
| OpenLayers | canvas map | yes | 19 | 3.3 | 42% | **0** / 1,037 |
| htmx examples | htmx | yes | 51 | 0.4 | 20% | 494 / 2,716 |
| astro.build | Astro islands | yes | 96 | 3.5 | 5% | **95** / 5,686 |
| Flutter sample | n/a | yes | 4 | 0.3 | 0% | the URL is a 404, which chromectl reported as `ok` |

"Share role+name" is the share of elements that `--role --name` cannot tell apart. `read` is Markdown, so it can exceed `text`.

## By stack: what works and what breaks

| Stack | Works | Breaks | Workaround today |
|---|---|---|---|
| Server-rendered (Wikipedia, HN, gov.uk) | role and ref clicks, back/forward, encodings, `text` | `read` drops content (E1), brackets vanish (E3), 200 cap (E5), long screenshots (E4) | `text --json`; `snapshot --max 5000` |
| React / Next (MUI, AntD, shadcn) | controlled inputs, dialogs, selects, routing | stale refs in grids (B1), wrong text match (B3), idle never settles (D3), narrow layout (H2) | re-snapshot before each `--ref`; `--role ... --exact`; `start -- --window-size=1440,900` |
| Vue / Svelte / Angular | v-model, reactive forms, overlays, hash routing | stale refs in lists (B1, B2), Element Plus checkboxes (C7), `expand` (G), date inputs (A1) | click the label text; read values back with `eval` |
| Enterprise (PrimeFaces, Ext JS, UI5, Kendo, Telerik, GWT) | sorting, paging, postbacks, text cell edits | wrong numbers and dates (A1, A2), wrong record (B2), iframe-hosted demos (C3), trees and double-click (G) | open the frame URL in its own tab; `raw Input.*`; check every value |
| Web components (Shoelace, YouTube, Ionic) | role fills, simple buttons, tabs | page text invisible (E2), slotted buttons (C6), bad selectors (B6), tree clicks (B5) | `snapshot` instead of `text`; `click --text` |
| End-to-end flows | login to checkout, uploads, HTTP auth, auto-wait | dialogs (C2), popups (C5), dead input after login (A4), `auth load` (F6) | start `dialog` first in a second process; compare `list` before and after |
| Canvas, editors, maps | screenshots, most rich editors | Monaco (A9), no drag, scroll or coordinates (G), nothing says "mostly canvas" | `raw Input.*` in one `run` |
| Turbo / htmx / Astro, strict CSP | navigation, `eval`, `hook` under CSP | stale content right after a click, idle blind spots (D3, D4) | `wait --text` with text unique to the new page |

## Findings by root cause

Line numbers refer to HEAD.

### A. Success is reported without checking the effect

| # | What happens | Severity | Evidence | Where |
|---|---|---|---|---|
| A1 | `fill` never confirms the result. Date and time inputs and `number` given "abc" stay empty; `maxlength` and masked inputs hold a different value. The output echoes the request. | critical | V | `dom.py:488` |
| A2 | Focus can move during `fill`. Kendo numeric: `fill 25.5` over 76 becomes **7625.5**. With a focus-trapping modal, the text lands in the modal's field. | critical | V | `dom.py:501-503` |
| A3 | `type --selector X` writes into the previously focused field if X cannot take focus (card number became `4111SECRET`). With nothing focused, it still says ok. | critical | V | `cli.py:1497, 1606` |
| A4 | After login with a breached password, Chrome swallows all input to that tab. 0 of 6 clicks arrived and every one said ok; 6 of 6 arrived with `profile.password_manager_leak_detection=false`. | critical | V | `cli.py:750` |
| A5 | `fill-form --set 'input[name=pass]=x'` splits at the first `=`, so the password goes into the username field, with ok. | critical | V | `cli.py:1843` |
| A6 | `fill-form` still submits after a field failed, has no top-level `ok`, and exits 0. | high | V | `cli.py:1846-1866` |
| A7 | `open` and `goto` return ok on DNS errors, 404 and 500. `open` also returns ok if the page never loaded within 10 s. No HTTP status is given. | high | V | `cli.py:233, 1204` |
| A8 | `press Space` sends the key name "Space" instead of " ". Buttons and checkboxes ignore it. | high | V | `cli.py:1466` |
| A9 | `fill` on Monaco 0.52 keeps the old document under the new text. | high | L | `dom.py:136` |

### B. The wrong element is used, silently

| # | What happens | Severity | Evidence | Where |
|---|---|---|---|---|
| B1 | A ref whose node is gone falls back to "nth with the same role and name". The same `--ref 0` deleted Alice, then Bob, then Carol. On MUI DataGrid it picked row 20 instead of row 4. | critical | V (MUI: L) | `dom.py:896-912` |
| B2 | A ref whose node was recycled acts on the new item with no marker. On a UI5 table it overwrote another product's ID. | critical | V (UI5: L) | `dom.py:355` |
| B3 | `--text` and `--role --name` take the first substring match and never say there were others. `--exact` is accepted but ignored with `--text`. | high | V | `dom.py:88, 343`; `cli.py:2232` |
| B4 | `--role` prefers whichever match is on screen, so the same command changes target after scrolling. | high | V | `dom.py:348` |
| B5 | Clicking an expanded tree item can click its child (Shoelace, GWT). | high | V | `dom.py:450` |
| B6 | `snapshot` prints selectors that match several elements, cross shadow roots, or are invalid (JSF ids with colons). | high | L | `dom.py:750` |

### C. Only one visible tab and one frame are modelled

| # | What happens | Severity | Evidence | Where |
|---|---|---|---|---|
| C1 | In any background tab, `--role` actions fail after 30 s whatever `--timeout` says, and other clicks take about 6 s. One `target=_blank` click is enough. `Page.bringToFront` or `Emulation.setFocusEmulationEnabled` fixes it (2/2, with 2/2 failing without it). | critical | V | `dom.py:313`; no activation anywhere |
| C2 | An unhandled `alert()` makes the click and every later command on the tab time out at 30 s. `dialog --accept` cannot recover it. Starting `dialog` first works, but needs a second process and so not inside `run`. | critical | V | `cli.py:1641`, `CDP.call` |
| C3 | Same-origin iframes are listed by `snapshot` but cannot be acted on. Cross-origin iframes are left out silently. `text`, `read`, `links` and `extract` skip all of them. | high | V (`read`, `links`, `extract`: L) | `dom.py:699, 896` |
| C4 | `wait --text X --gone` succeeds while X is visible in an iframe. | high | V | `dom.py:553` |
| C5 | A click that opens a tab gives no signal, and the new tab becomes the default target. | high | V | `cli.py:2313` |
| C6 | Clicks by role or ref fail on shadow buttons with slotted labels ("obscured by" their own label). | high | V | `dom.py:118` |
| C7 | Checkboxes covered by their styled label are rejected. Varies by library: Element Plus and Shoelace fail, MUI and Angular Material work. | high | V | `dom.py:118` |

Useful and undocumented: a cross-origin iframe appears in `list` as its own target, and driving it by id works well (L).

### D. Page and network events are lost

| # | What happens | Severity | Evidence | Where |
|---|---|---|---|---|
| D1 | `intercept` answers only some concurrent requests. The rest hang, then go through on exit: `--block` on 20 requests let 18-19 reach the server, with ok. | critical | V | `CDP.call` moves events to `c.buf`; `cli.py:3975` reads only `c.q` |
| D2 | `capture`, HAR, `watch` and `buffer` lose any request that redirects. A login POST answered with a 303 disappears. | high | V (`watch`, `buffer`: L) | `requestId` reuse overwrites the record |
| D3 | `networkidle` never settles with a Web Worker, a cross-origin iframe or polling. It reports `networkIdle: false` beside `ok: true`; text mode just says "(loaded)". | high | V | `dom.py:564` |
| D4 | `wait --network-idle` cannot see requests already in flight. The "looks unrendered" hint recommends this command. | high | V | `dom.py:564` |
| D5 | `capture` omits WebSocket, SSE, worker and cross-origin-iframe traffic without saying so. | medium | L | `cli.py:2908` |

### E. Reading drops content without saying so

| # | What happens | Severity | Evidence | Where |
|---|---|---|---|---|
| E1 | `read` can return almost nothing. It gave only the cookie banner on gov.uk and no comments on an HN thread. | critical | V (gov.uk, HN: L) | `cli.py:1776` |
| E2 | `text`, `read`, `links`, `extract`, `seo` and `html` do not see shadow DOM. A page built from web components reads as empty. | high | V (`text`, `read`, `links`) | `cli.py:1334-1800` |
| E3 | Text mode treats page text as Rich markup: `[pdf]` and `arr[i]` vanish, and `[/b]` crashes the command. | high | V | `cli.py:1327, 1369` |
| E4 | `screenshot --full` repeats the top of the page below 16,384 px. | high | V | `cli.py:1423` |
| E5 | `snapshot` is cut to 200 with no `total` or `truncated` field. | medium | V | `cli.py:2307`, `dom.py:865` |
| E6 | One laid-out but hidden control adds 3 s to every snapshot (3.3 s against 0.3 s). Half the battery sites were this slow; hidden controls are one proven trigger, others are not identified. | high | V | `dom.py:669` |
| E7 | `snapshot` never says that main content is missing. On whiteboards and charts it lists only the toolbar or a few generic items, with ok and no hint to take a screenshot. | medium | L | `dom.py` `snapshot()` |

### F. The CLI contract is inconsistent

| # | What happens | Severity | Evidence | Where |
|---|---|---|---|---|
| F1 | `close` always fails, because Chrome's plain-text reply is parsed as JSON. It also aborts a `run`. | high | V | `cli.py:192` |
| F2 | In `run`, `-i NAME` on a step is ignored and the **default browser** is used. | high, safety | V | `cli.py:2438` |
| F3 | In `run`, `eval EXPR` uses the first tab, not the current one. `fill --selector X main page text` drops the word "main". | high | V | `cli.py:1315, 2440` |
| F4 | `--json` is not always JSON: `seo` and `raw` wrap long strings, usage errors and some tracebacks print nothing, and `perf`, `raw`, `proto`, `dialog` and `lighthouse` reject the flag. | high | V for `seo`, usage errors, `extract`; rest L | several |
| F5 | CDP timeouts are reported as kind `connection` ("is Chrome running?"), because `TimeoutError` is a subclass of `OSError`. | medium | V | `cli.py:4859` |
| F6 | `auth load` writes storage before the page loads, so it often fails, and it still exits 0. Session storage is lost with the temporary tab. | high | V (session storage: L) | `cli.py:3813` |
| F7 | `--timeout` is seconds for `goto` and `reload` but milliseconds for `click`, `fill` and `wait`. It does not limit single CDP calls. | medium | V | parser |

### G. Missing actions

No command for scroll, double-click, right-click, drag, coordinate click, or key combinations (`Shift+Tab`, `Cmd+K`, `F2`).
This blocks grid cell editing, virtual lists, context menus, canvas apps and command palettes. `raw Input.*` works for all of
them. `expand` also fails on items below the fold (V), flat `aria-level` trees, and trees that open only by their arrow (L).

### H. Setup and defaults

- **H1:** `start` cannot find Chrome in `/Applications` (V, `cli.py:547`).
- **H2:** the default viewport is 756x469, so sites serve narrow layouts and hide desktop navigation (V, reported by four lanes).
- **H3:** the browser tests skip instead of failing when Chrome is missing (V, `tests/conftest.py`).
- **H4:** the copy installed with pipx is `c39cc78`, older than the native engine. It has no `dom.py`.

### I. Replay, perf and daemon

- `replay --body` keeps the old Content-Length, so the server gets a cut-off body (V). Compressed responses are not decoded, so `--diff` always differs (L, single runs).
- `perf --attach` without `--reload` shows all zeros rated "good" (V).
- Hooks for a second instance are installed in the first one, and stay "running" after a browser restart (L).
- One slow command blocks every daemon client (L).

## What works well (protect with tests)

- Text input into React, Vue, Angular and Svelte forms, with framework state verified.
- MUI, Radix, Angular Material and Ant Design overlays by role; clicks behind a backdrop are refused.
- "Obscured by" errors name the real blocker. Auto-wait handles disabled, delayed and moving elements.
- Back/forward, hash routes and `wait --url`; strict CSP and Trusted Types; `download`, `console`, `heapsnapshot`.
- Lexical, ProseMirror, CodeMirror 6, Quill and CKEditor accept `fill` correctly.
- WebGL and canvas screenshots; encodings including windows-1254 and Shift_JIS.

## Action plan

Size: S = a few lines, M = one focused change, L = a design change. Items with a page in `2026-12-27-gap-repros/` are done
when that repro passes as a test. A4, A9, B6 and E7 have no local page yet and need one, or a check on the live site.

**Status, 2026-12-29:** All phases are done. Every finding has at least one test, except H3 (how the suite itself behaves) and H4 (an old installed copy),
most of them named after it (`test_a1_…`); D5 is in `test_network.py`, G in `test_actions.py`, H1 in `test_unit.py`, I in
`test_traffic.py` and `test_daemon.py`. No expected failure is left. Decisions, CDP facts and contracts of phases 2 to 5 are in `2026-12-28-gap-phase-2-5-contracts.md`.
Checked on live sites as well: verified `fill` in Monaco 0.52; shadow DOM in UI5 and Shoelace; trees in Element Plus; drag in
SortableJS and with native drag and drop; double-click and scroll in AG Grid; nested card fields of Stripe Elements; TinyMCE in an
iframe; a frameset; W3Schools' result frame. The findings and tables of this document describe the state before the work.

Found by the final full runs, not part of the analysis: with a debug port of 49152 or higher, about one connection in 16,000
to `localhost` connected to itself (Chrome does not listen on `::1`), and the command failed with `timed out` or
`Invalid status line`. Fixed in `session.tcp_connect`, tests in `test_connect.py`.

What stays as it is: `capture` has no body for a `fetch` whose answer the page never reads (Chrome keeps none). `eval`, `html`,
`seo` and `a11y` look at the page only, not into its frames. `snapshot` of very large pages takes seconds inside Chrome itself
(CNN 4 s, a long MDN page 5 s).

**Status, 2026-12-28:** Phases 0 and 1 are done. Every finding marked V has a test in `tests/test_gaps.py`, and so do
B6 and E7; the ones still open are strict `xfail`s. A9 and D5 (both L) have no test yet; they need one before their
fix. Checked on live sites instead of a local page: A4 (saucedemo.com, 6 of 6 clicks arrive with the fix, 0 of 6
without, twice each). E6, remaining triggers: `inert`, focusable `aria-hidden`, presentational roles,
`content-visibility` and `<a>` without `href`. Chrome reports each as `ignored`, so `snapshot` asks about the missing
ones instead of waiting (GitHub 3.7 s to 0.7 s, MUI 3.7 s to 0.8 s, BBC 3.5 s to 0.8 s). Ant Design stays at 4 to 7 s
because the page itself is busy.

### Phase 0: make the tests honest (do first)

| Item | Size | Done when |
|---|---|---|
| Find Chrome in standard macOS/Windows locations (H1) | S | `start` works on a clean Mac |
| Fail, not skip, when Chrome is missing, unless opted out (H3) | S | the suite cannot go green with 96 skips |
| Add the repro pages as failing tests | M | each V finding has a test |

### Phase 1: small fixes that remove wrong answers

| Item | Size | Fixes |
|---|---|---|
| Drain `c.buf` in `intercept` | S | D1 |
| Split `--set` outside brackets and quotes; never submit after a failed field; add `ok`; exit non-zero | S | A5, A6 |
| Turn off password leak detection in profiles chromectl creates | S | A4 |
| Honour or reject `-i`/`--port` in `run` steps; resolve the target before parsing words | M | F2, F3 |
| Fix `close`, `press Space`, timeout kind, `auth load` wait, `replay` Content-Length | S each | F1, A8, F5, F6, I |
| Print page text without markup; one JSON printer for every command, including usage errors | M | E3, F4 |
| `ok: false` on network errors; add `status` and `loaded` to `open` and `goto` | S | A7 |
| Add `total` and `truncated` to `snapshot`; larger default window | S | E5, H2 |
| Turn on focus emulation when attaching to a tab | S | C1 |
| Do not wait for hidden controls in `snapshot`, then find the remaining triggers | S, then M | E6 |
| `snapshot` warns about content it cannot read: a large canvas ("canvas 1200x800 not readable, use `screenshot`") or a skipped iframe (with its `list` id when it has one) | S | E7, C3 (disclosure only) |

### Phase 2: verified actions and safe targeting

| Item | Size | Fixes |
|---|---|---|
| `fill`/`type`: follow focus, read the value back, return `actual`, fail on mismatch; set date/time natively | M | A1, A2, A3, A9 |
| Refs: check role and name before acting; no nth fallback when the name was not unique | M | B1, B2 |
| Prefer exact matches; report match count and the element hit; honour `--exact`; stop choosing by scroll position | M | B3, B4 |
| Hit test through slots and labels; aim tree clicks at the item's own row | M | B5, C6, C7 |
| Unique, valid snapshot selectors | M | B6 |
| `click --at X,Y`, in CSS pixels that match a default `screenshot`, so an agent can act on what it sees | S | G |

### Phase 3: a real session layer (largest payoff, one design)

One attached session per tab that owns events, child frames, dialogs and new targets. Write a short spec first.

| Item | Size | Fixes |
|---|---|---|
| Enable `Page`; report dialogs as a result with `--on-dialog accept\|dismiss` | M | C2 |
| Report new tabs and navigation in `click` output | M | C5 |
| Auto-attach to child frames; frame-aware locators, waits and reads | L | C3, C4, D5 |
| Track requests per session, including redirects and those in flight | M | D2, D3, D4 |

### Phase 4: reading

| Item | Size | Fixes |
|---|---|---|
| `read` falls back to full-page Markdown when it keeps too little, and says so | M | E1 |
| Shadow-aware reading for `text`, `links`, `extract`, `read` | M | E2 |
| Tile `--full` screenshots | M | E4 |

### Phase 5: missing actions, then traffic and daemon

`scroll`, `dblclick`, right-click, `drag` and key combinations (M). Better `expand` (M). Replay decoding,
`perf`, multi-instance hooks and daemon locking (M each).

### Order

Phases 0 and 1 come first and need no design. Phase 2 is independent of Phase 3.
Frame-aware reading in Phase 4 depends on Phase 3.

## Decisions (made 2026-12-27)

1. **Ambiguous `--text` / `--role`:** act, and report how many elements matched and which one was hit. Do not fail.
2. **HTTP 4xx/5xx:** `ok: true` with a `status` field. Network errors (DNS, refused, TLS) are still `ok: false`.
3. **`fill` mismatch:** fail with a new kind `mismatch` and a non-zero exit, returning both the expected and the `actual`
   value. Fields that reformat input will trigger it; that is accepted, because the caller should know rather than be blind to it.

## Not covered

Which findings apply to the older installed copy (H4) was not tested. YouTube's idle result varied: it settled in the battery
but not in its lane.

`lighthouse`, Electron apps, headful mode, the native Go front-end, DevExpress (down), Oracle JET, Vaadin, Salesforce
Lightning, Qwik, HTTP/3, consent dialogs, and `replay --as/--vs`. Sites with bot walls were skipped. One existing test,
`test_text_matches_turkish_dotted_capital_i`, failed in 1 of 8 runs: the click returned ok and did nothing. Cause unknown.
