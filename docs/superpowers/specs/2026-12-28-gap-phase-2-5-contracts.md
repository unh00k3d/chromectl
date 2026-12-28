# Phases 2 to 5: contracts and session-layer spec

2026-12-28. Implements the rest of [the gap analysis](2026-12-27-cross-stack-gap-analysis.md). Finding IDs (A1, B1, …) are
defined there; every V finding has a test in `tests/test_gaps.py` marked `@gap(ID, phase)`, a strict xfail.
This file is the shared agreement between the work lanes. If the code and this file disagree, say so in your report.

## Decisions already made (do not reopen)

1. **Ambiguous `--text` / `--role`:** act, and report how many elements matched and which one was hit. Do not fail.
2. **HTTP 4xx/5xx:** `ok: true` with a `status`. Network errors are `ok: false`.
3. **`fill` mismatch:** fail with the new kind `mismatch` and a non-zero exit, returning `expected` and `actual`.
   Fields that reformat input will trigger it. That is accepted: the caller should know.
4. **Dialogs:** answered automatically, `dismiss` by default, `accept` for `beforeunload`. Always reported.
5. **`--timeout` units stay as they are** (seconds for `goto`/`reload`, ms elsewhere), but a value may carry a unit: `5s`, `800ms`.

## Verified CDP facts (Chrome 159, macOS, probed 2026-12-28)

Treat these as true; do not re-derive them.

**Dialogs**
- With `Page` enabled on a connection, `alert()`/`confirm()`/`prompt()` emit `Page.javascriptDialogOpening`, and
  `Page.handleJavaScriptDialog` from *any* connection with `Page` enabled closes it. A late second answer gets
  "No dialog is showing", which is harmless.
- The CDP call that caused the dialog (a click, an eval) does not return until the dialog is answered.
- If a dialog opens while no connection has `Page` enabled, or the connection that saw it closes without answering, the tab is
  wedged. `Page.enable` itself then **never returns**, and `handleJavaScriptDialog` says "No dialog is showing".
  Only `Page.reload` and `Page.navigate` still work, and both recover the tab at once. So `goto` and `reload` must not
  *wait* for `Page.enable` (or for anything else) before they navigate.

**New tabs**
- `Target.setDiscoverTargets {discover: true}` works on a page session. It first emits `Target.targetCreated` for every existing
  target. A tab opened by this page has `targetInfo.openerId` == this page's target id, also with `rel=noopener`.
  `Page.windowOpen` arrives first and carries the `url`.

**Frames**
- `Target.setAutoAttach {autoAttach: true, waitForDebuggerOnStart: true, flatten: true}` on the page session attaches
  cross-origin iframes (type `iframe`) and dedicated workers (`worker`); events of a child carry `sessionId`.
  A paused child runs only after `Runtime.runIfWaitingForDebugger` on its session. Existing frames are attached too.
- Same-process iframes are not attached: they are in `Page.getFrameTree`, share the main session, and get their own isolated
  world through `frameId`. Cross-origin ones are absent from the main session's frame tree; their `targetId` is their `frameId`.
- `DOM.getContentQuads`: for a same-process iframe the result is **already in main-viewport coordinates**. For a cross-origin
  frame it is **relative to that frame**; add the content box corner of its owner element
  (`DOM.getFrameOwner {frameId}` then `DOM.getBoxModel` → `content[0], content[1]`, on the parent's session).
- Mouse events always go to the **main** session in main-viewport coordinates and reach cross-origin frames.
  `Input.insertText` on the main session reaches the focused frame. **Key events do not** reach a cross-origin
  frame from the main session: send them on that frame's session.
- `Accessibility.queryAXTree` on a same-process iframe needs that frame's `document` objectId; on a cross-origin frame use its
  session. `DOMSnapshot.captureSnapshot` on the main session includes same-process frames only.
- `backendNodeId`s of a cross-origin frame belong to its session.

**Network**
- A cross-origin frame's document request starts on the main session and finishes (`loadingFinished`) on the child's,
  with the **same `requestId`**. A worker's script likewise. So track by `requestId`, whatever the session.
- A redirect reuses the `requestId`: the next `requestWillBeSent` carries `redirectResponse` for the previous hop.
- `requestId`s are the same on every connection. A connection that attaches after a request started gets its later events
  (`responseReceived`, `loadingFinished`) for an id it has never seen, and nothing before that.
- `performance.getEntriesByType('resource')` lists a request only once it is complete.

**Input and screenshots**
- On macOS a synthetic Cmd+A selects nothing unless `Input.dispatchKeyEvent` carries `"commands": ["selectAll"]`.
- `Page.captureScreenshot` repeats the top of the page below 16,384 device px in one shot. Clips of up to 4,000 CSS px with
  `captureBeyondViewport: true` are correct at any `y`.

## Invariants every lane keeps

- **Coordinates:** `_actionable(pg, loc, deadline, …)` returns `(backend_id, (x, y), state)` with `(x, y)` in main-viewport CSS
  px. All mouse input goes through `dom._mouse`, all keys through the one key function in `dom.py`. An action built on
  these works inside frames without knowing about them.
- **`Locator.find()`** returns a backend id or None, and sets `loc.matches` (how many matched) and `loc.hit`
  (a short description of the one chosen: `{"role"|"tag", "name"}`).
- **Page JavaScript** used for reading is a function of a `document` (no global `document` hard-coded in helpers), so it can run
  in each frame. Helper JS runs in the isolated world. Never write into the page's DOM.
- **Output:** every command goes through `emit()`, takes `--json`, and prints exactly one JSON value. Text that comes from
  a page or the user is passed through `esc()` before it is put in rich markup.
- **Errors:** raise `UserError`/`DomError` with a `kind` from `ERROR_KINDS`. A new kind is added to that dict. Never return ok when the
  effect did not happen.
- **No new dependencies.** Runtime deps are those in `pyproject.toml`; Pillow is allowed in tests only through
  `pytest.importorskip`, so prefer not to need it.
- **`run`:** a command whose optional tab is followed by free words needs an entry in `WORD_ARGS`.
- **Existing behaviour stays** unless this file changes it.

## Lane contracts

### Input: A1, A2, A3, A9, key combinations

- `fill` ends by reading the value back. Result JSON gains `actual`. On a difference: kind `mismatch`, message naming both,
  extras `expected` and `actual`, exit 1. For contenteditable compare whitespace-normalised text. `type="password"` values are never
  printed in the human message, only their lengths. `select` compares the chosen option.
- `fill` checks focus: if the target (or something inside it) is not the active element after focusing, do not insert text.
  Fail with `mismatch`, saying which element took the focus. Same check again after the insert.
- `date`, `time`, `datetime-local`, `month`, `week`, `range` and `color` inputs are set through the native value setter plus `input`
  and `change` events. A value the browser rejects is a `mismatch`.
- `type --selector X` fails when X did not take the focus (kind `bad-args`), and `type` with nothing editable focused fails
  too. The output names the focused element.
- Editors that keep their document outside the focused element (Monaco 0.52's hidden textarea): select all with a real
  Cmd/Ctrl+A key event, and compare what can be compared. When the read-back is not possible say so with
  `"verified": false` instead of claiming success.
- `press` accepts combinations: `Shift+Tab`, `Mod+K` (`Mod` is Cmd on macOS, Ctrl elsewhere), `Ctrl+Shift+P`, plus F1–F12
  and Insert. Single characters send the right `code` and `windowsVirtualKeyCode`. A literal `+` still works.

### Targeting: B1–B6, C6, C7, `click --at`

- A ref acts only if its node is still connected **and** still has the role and name it had in the snapshot. Otherwise it is
  re-found by role + exact name only when that pair was unique in the snapshot and is unique now. Otherwise `not-found`,
  telling the caller to run `snapshot` again.
- Matching order: exact (whitespace-normalised, then case-folded) before substring; visible before hidden; then document order.
  Never by scroll position. `--exact` means exact for `--text` too.
- Results of click/fill/hover carry `matched` (count) and `hit`. When `matched > 1` the human output says so.
- The hit test accepts a point covered by the element's own slotted content (flat tree) or by a `<label>` that activates it.
- A tree item is clicked on its own row, also when children are light-DOM nodes slotted into a shadow root.
- Snapshot selectors are valid CSS (escaped), unique, and resolvable by `--selector`, including across open shadow roots.
- `click --at X,Y`: CSS px, the pixels of a default `screenshot` at device scale factor 1; at other factors the default `screenshot` must
  be scaled so that they still match, or the result says how to convert. Reports the element that was hit.

### Session core: C2, C5, F7

`chromectl/session.py` holds the `CDP` class and its errors, re-exported by `cli` under the same names.

- **Everything that must not wait is done in the reader thread with `send()`**, never `call()`: answering dialogs, resuming attached
  children. A nested `call()` would swallow the outer call's reply.
- On attach: `Page.enable` and focus emulation are sent, not awaited.
- Dialog policy per connection: `--on-dialog accept|dismiss`, `--dialog-text TEXT` for prompts, on the commands that act or evaluate and on
  `run`. Given explicitly it applies at once; the default applies after 300 ms, so that a `dialog` command running next to
  it can answer first. `cmd_dialog` applies its own policy at once and sees every dialog.
- Dialogs survive `connect()`'s draining on pooled connections. A command never exits with a dialog still open.
- JSON of the acting commands gets, only when they happened: `dialog` (list of `{type, message, action}`), `opened` (list of
  `{id, url}`), and for `click` always `navigated` (bool). Human output prints a line for each.
- `CDP.deadline`: when set, no call waits past it. Commands with `--timeout` set it.
- `goto`/`reload` recover a wedged tab.
- Any consumer that looks for `Page.loadEventFired` and the like ignores messages with a `sessionId`.

### Network: D2–D5 (after session core)

- One `RequestLog` consumes events from the main session and all children and yields one record per hop: a redirect is its own record
  with its 3xx status. `capture`, HAR, `watch` and `buffer` use it.
- `capture` includes WebSocket, SSE, worker and cross-origin-frame traffic.
- Idle: nothing in flight for 500 ms by `requestId` over all sessions; WebSocket and EventSource do not count. A miss reports
  the URLs still in flight. Text mode says when idle was not reached.
- In-flight requests that a finished command leaves behind are written to `~/.chromectl/net/<targetId>.json`; `wait --network-idle`
  starts from them, checks them against resource timing, and removes the file.

### Frames: C3, C4 and frame-aware reading (after targeting and session core)

- `dom.Page` is one frame: `(c, session_id, frame_id, parent)`. `pg.frames()` lists it and all descendants.
- Locators search the main frame first, then the others in document order. `loc.page` is the frame of the match.
- Refs, waits (`--gone` means gone from **every** frame), `text`, `read`, `links`, `extract` and `snapshot` cover all frames.

### Reading: E1, E2, E4

- `read` JSON gains `source` (`article`, `main` or `page`) and, when it had to fall back, `hint`.
- `text`, `links`, `extract`, `read`, `html`, `seo` see open shadow roots in the flat tree (slotted content once, at its slot).
- `screenshot --full` is taken in tiles and joined with the standard library.

### Actions: G (after targeting)

- `scroll`, `dblclick`, `rightclick`, `drag`, all with the locator options and `--at`. `expand` handles items below the fold, flat
  `aria-level` trees and trees that open by their arrow only.

### Traffic and daemon: I

- `replay` decodes gzip and deflate and does not ask for encodings it cannot decode. `perf` reports an unmeasured metric as
  `null`, rating `not-measured`.
- Hooks belong to the instance they were registered for and survive a browser restart. A slow command blocks only other
  commands on the same tab.

## Rules for working on this

- Work only in your own checkout. Commit there; do not push, do not merge, do not touch other branches.
- **The developer's real browsers are running on ports 9222, 9223, 9236 and 9088. Never connect to them, stop them or kill Chrome
  processes by name.** Never run `chromectl` directly by hand: use the `cxiso` wrapper named in your task, or pytest.
- Test first: see the test fail for the right reason, then fix. In `tests/test_gaps.py` you may only delete your own `@gap(…)`
  lines. Do not weaken or edit an assertion there. If you believe a test is wrong, leave it and say so.
- New tests go in the file named in your task. Test each new option in `--json` mode, and inside `run` when state is involved.
- Do not edit AGENTS.md, README.md, SKILL.md or the gap analysis; list what should change there in your report.
- Match the style around you: short comments that say why, no filler, line length about 110.
