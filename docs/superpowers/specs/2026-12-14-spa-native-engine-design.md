# chromectl: native element engine + SPA support — design

Source: `chromectl-improvements.md` (scout walk on a React 17 / MUI v4 SPA). Agreed in conversation
on 2026-12-14.

## Intent

Agents (first: the pt discovery scout) must be able to drive React/MUI-style SPAs through chromectl's
own commands instead of falling back to `eval` + `sleep && screenshot`. Today `snapshot` sees 0 elements
on ARIA-widget UIs, refs break on re-render and collide between callers, `goto` returns before the app
renders, and `eval` chokes on a re-declared `const`.

## Decisions made by the user

- **Drop Playwright completely.** No new dependency replaces it. Every element command runs on chromectl's
  own CDP client.
- **Approach A:** a node-id-centric engine in a new module `chromectl/dom.py`.
- **All of P1–P7 are in scope**, in five phases, each one shipped and green before the next starts.
- The pt-repo follow-ups (report §4) are out of scope for this repo.

## Goals

1. `snapshot`, `click`, `fill`, `hover`, `wait` and `fill-form` work with no Playwright installed.
   Playwright leaves `pyproject.toml` (dependencies and keywords) and the README install text.
2. `snapshot` lists ARIA widgets (treeitem, option, checkbox, switch, combobox, …), focusable elements, and
   clickable divs with no role, with state flags (`[collapsed]`/`[expanded]`, checked, selected,
   disabled, level).
3. A ref still hits its original element after a re-render, and fails clearly when that element is gone.
4. Two callers' refs never collide. Read-only callers can skip saving (`--no-save`).
5. `goto` can wait for the app to render, and returns at once on a same-document (hash) navigation.
6. `eval 'const x=1; x'` works twice in a row.
7. The guidance points agents at `--role`/`--text` and "eval reads, never clicks". There is an
   `expand --path "A > B > C"` helper.

## Non-goals / anti-goals

- Not a general Playwright clone: no auto-retrying assertions, no tracing, no multi-browser support.
- Anti-goal: mutating the page to make refs work (no stamped `data-*` attributes), and running helper JS
  where the page can see or patch it. This is a pentest tool: page-visible side effects skew results.
- Anti-goal: breaking the existing CLI surface. Flags keep their names and units (`--timeout` stays in
  ms for element commands). JSON outputs keep their existing keys; new keys may be added.

## Constraints

- Python + `websocket-client` only (the existing `CDP` class in `cli.py`). Every command must work in
  three modes: one-shot, inside `run` (pooled connection that survives navigations), and through the
  daemon.
- Test recipe for this machine (macOS): a wrapper script (not a symlink) named `google-chrome` on PATH,
  and pytest with `--basetemp=/tmp/cxt` (AF_UNIX path limit), sandbox disabled.

## Approaches considered (phase 1 engine)

- **A. Node-id engine in Python (picked).** Locators resolve to `backendNodeId`s: `--selector` and
  `--text` through small functions in an isolated world, `--role/--name` through the AX tree. Python owns
  actionability and the input events. The same ids serve as refs in phase 2.
- B. One injected JS helper that locates and returns coordinates. Simpler, but it would recompute
  accessible names in JS (a spec Chrome already implements), so the names would drift from `snapshot`.
- C. Everything inline in `cli.py`. That file is already 4.7k lines; the engine deserves a module.

## Design

### Engine: `chromectl/dom.py`

Interface (each takes a `CDP` connection `c` that is already attached to the page target):

- `locate(c, spec, timeout_ms) -> Handle`. `spec` is one of ref / selector / text / role+name. It polls
  until it gets a match or the timeout expires. The `Handle` carries `backend_id` and `desc`.
- `click(c, h, timeout_ms)`, `hover(c, h, timeout_ms)`, `fill(c, h, value, timeout_ms)`,
  `press(c, h, key)`.
- `wait_for(c, kind, value, gone, timeout_ms)` for selector / text / url / network-idle.
- `snapshot(c, max_n) -> [Element]` (phase 2).
- Errors: `dom.NotFound`, `dom.NotActionable` and `dom.Stale` are mapped by `cli.py` to `UserError` kinds
  `timeout` / `not-found`. The existing `timeout` kind stays the one that click/fill/hover report on a
  timeout, as today.

Rules:

- Everything is keyed on **`backendNodeId`**. `nodeId`s die on `DOM.getDocument`/navigation.
- **Isolated world:** helper JS runs through `Page.createIsolatedWorld` (name `chromectl`), created fresh
  per command for the main frame. The `executionContextId` is never cached across commands, because pooled
  `run` connections outlive navigations. Element objects reach that world through
  `DOM.resolveNode(backendNodeId, executionContextId)` + `Runtime.callFunctionOn`. Back to ids:
  `DOM.describeNode(objectId)` → `backendNodeId`.
- **Locators**
  - `--selector CSS`: `document.querySelectorAll` in the isolated world; returns the first *visible* match,
    or the first match if none is visible yet (the click then waits for visibility).
  - `--text STR`: case-insensitive, whitespace-normalised substring match on the visible text. Returns the
    **innermost** element whose text matches (no descendant also matches), preferring visible ones. This
    mirrors Playwright's `get_by_text` closely enough for the existing behaviour.
  - `--role R [--name N]`: `Accessibility.queryAXTree(backendNodeId=document, role=R)`, then names are
    filtered in Python: case-insensitive substring by default (Playwright's default). `--exact` makes it
    exact. Ignored nodes are dropped. The first match with a box wins.
  - `--ref N`: phase 2 (below). In phase 1 a ref keeps today's selector semantics.
- **Actionability** (polled every 100 ms until the timeout):
  1. attached (`DOM.describeNode` succeeds),
  2. visible (`DOM.getContentQuads` returns a non-zero-area quad; `visibility != hidden`),
  3. enabled (not `disabled` / `aria-disabled=true`) for click/fill,
  4. stable (the quad is unchanged across two polls),
  5. scrolled in (`DOM.scrollIntoViewIfNeeded`), then re-read the quad,
  6. hit test: `DOM.getNodeForLocation(center)` returns the element or a descendant of it (checked in the
     isolated world with `el.contains(hit)`). Otherwise it reports "obscured by <tag.class>".
- **Input:** `Input.dispatchMouseEvent` `mouseMoved` → `mousePressed` → `mouseReleased` (button left,
  `clickCount` 1) at the quad centre. Hover = `mouseMoved` only.
- **Fill:** focus (`DOM.focus`), select all (`el.select()` for input/textarea, a selection range for
  contenteditable), `Input.insertText(value)` (an empty value sends Delete instead), then dispatch
  `change` from the isolated world. Never assign `.value`: that breaks React-controlled inputs.
  `<select>` elements: set by option value/label and dispatch input+change (as Playwright's
  `selectOption`; `fill` on a select only accepts this).
- **Network idle:** `Network.enable`, then track `requestWillBeSent` / `loadingFinished` /
  `loadingFailed`. Idle = 0 in-flight (ignoring WebSocket/EventSource and ids never seen starting) for
  500 ms. When used from `goto`, `Network.enable` comes *before* `Page.navigate`.
- Domains enabled for a command (Network, Accessibility, DOM) are disabled again at the end, so pooled
  connections stop streaming.

### Phase 1 — remove Playwright (behaviour parity)

Port `snapshot` (still the CSS snapshot in this phase, run through CDP), `click`, `fill`, `hover`,
`wait`, `fill-form` onto `dom.py`. Remove `_connect_pw`, `_pw_page_for`, `_find_page`, and the
Playwright help strings ("(Playwright)", "Playwright auto-wait"). Characterization tests are written
first, while Playwright still works: role+name substring, `--text` innermost match, fill of a
React-style controlled input (an `input` listener mirrors the value), hover, `wait --gone`, `wait --text`,
`wait --network-idle`, `fill-form --enter`.

### Phase 2 — accessibility-tree snapshot + sturdy refs (P1–P3)

- Sources, merged by `backendNodeId`:
  1. `Accessibility.getFullAXTree`: non-ignored nodes whose role is in the interactive set (button, link,
     textbox, searchbox, combobox, listbox, option, checkbox, radio, switch, slider, spinbutton, tab,
     menuitem, menuitemcheckbox, menuitemradio, treeitem, gridcell, columnheader, row-when-focusable),
     plus any node with `focusable=true`. Repeated per same-process child frame (`frameId`).
  2. `DOMSnapshot.captureSnapshot(computedStyles=[cursor, visibility, display])`: element nodes with
     `isClickable` or with `cursor: pointer` and a parent that is not `pointer` (outermost clickable).
     It supplies layout bounds for every node, which gives the zero-size filter in the same call.
  3. Nodes without an AX role get role `generic-clickable`, and a name from their text (≤70 chars).
- Per element: `ref`, `role`, `name`, `value`, `states` (expanded/checked/selected/disabled/level), and
  `backendNodeId`. The table shows states (`treeitem "Yönetsel İşlemler" [collapsed]`). JSON keeps a
  `selector` key for compatibility (a CSS path, now informational only).
- Ordering and cap: `--max N` (default 200). When truncating, elements in the viewport come first, then
  those inside `main`, then the rest, keeping document order within each group (this covers P7's cap item).
- **Refs file:** `~/.chromectl/snaps/<instance>-<targetId>.json`, where `<instance>` is the instance name
  or host-port. It holds `{url, ts, targetId, elements:[{role,name,nth,backendNodeId,selector}]}`.
  `--out` still overrides. `--no-save` skips writing.
- **Ref resolution:** use the `backendNodeId` if `DOM.describeNode` succeeds and the node is still
  connected. Otherwise query role+name exactly, take the `nth` among equal role/name, and warn that the
  ref was re-found. If neither works: kind `not-found`, "ref 7 (treeitem 'İş Akışı') is gone — the page
  changed; run `snapshot` again". If the page URL differs from the snapshot's URL, warn on stderr (in
  text mode only).

### Phase 3 — SPA readiness + eval (P4, P5)

- `goto --wait {load,domcontentloaded,networkidle,none}` (default `load`), `--wait-for-text STR`,
  `--wait-for-selector CSS`. If `Page.navigate` returns no `loaderId`, or `Page.navigatedWithinDocument`
  arrives, it is a same-document navigation: return at once with `"sameDocument": true`.
- Readiness hint: after `goto`, body text < 100 chars or 0 interactive elements (counted cheaply in the
  isolated world) → `"hint"` in JSON, and one dim line in text mode: `page looks unrendered (SPA?) — try:
  chromectl wait --network-idle`. Snapshot with 0 elements gets a similar hint (`wait --network-idle`, or
  `a11y`).
- `eval`: `replMode: true` on `Runtime.evaluate`. If Chrome rejects the parameter, retry without it.
  Add `eval --file script.js`.

### Phase 4 — guidance + tree helper (P6)

- The snapshot footer suggests both the ref form and the role form
  (`click --ref 3` or `click --role treeitem --name "…"`).
- A new "SPAs and custom widgets" section in SKILL.md, AGENTS.md and README (goto --wait → snapshot →
  click --role/--text → eval reads, never clicks). Help strings/cheat lose "Playwright".
- `expand [target] --path "A > B > C"`: for each level, find a treeitem (else menuitem/button) named like
  the segment and scoped under the previous item when possible. If it is `expanded=false`, click it and
  wait (≤ `--timeout`) until it reports expanded or the next segment appears. The last segment is clicked.
  `--json` returns the steps.

### Phase 5 — small items (P7)

- `text`: if the result is < 100 chars and the page has `[aria-busy=true]` or a spinner-ish element
  (`[role=progressbar]`, class containing `spinner|loading|progress`), add a `hint`.
- `screenshot` with no `--out` writes `<tmpdir>/<host>-<ts>.png` (today's default name, if any, is
  checked and kept compatible).
- `snapshot --max` with viewport-first truncation is already delivered in phase 2.

## Testing

- New fixture `tests/fixtures/spa.html` (report §5): an ARIA tree whose children are inserted only on a
  real mousedown+click (bare `el.click()` does nothing), a combobox → listbox/options, a div with an
  `addEventListener` click handler and `cursor:pointer`, a checkbox and a switch, a 1.5 s delayed render
  behind a spinner, a hash-route link, and a React-style controlled input.
- Acceptance (from the report): after `goto --wait networkidle`, `snapshot` lists all of them; the tree
  expands three levels with `click --role treeitem --name …` alone (and with `expand --path`); a saved
  ref still hits the right element after a sibling expands; `eval 'const x=1; x'` works twice; two
  snapshot callers against different tabs keep separate refs.
- The AGENTS.md command-table drift test stays green (regenerate the table).

## Left to the builder

Exact poll intervals, the hint thresholds' fine tuning, internal helper names, and how `run`'s
implicit-target logic hands the target id to the refs-file key (must use the resolved target's id).
