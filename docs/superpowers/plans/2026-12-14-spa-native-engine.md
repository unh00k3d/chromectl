# Native element engine + SPA support Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Drop Playwright and make chromectl's element commands work on React/MUI-style SPAs.

**Architecture:** A new `chromectl/dom.py` holds a CDP-only element engine keyed on `backendNodeId`:
locators, actionability, real input events, network-idle, and the AX+DOMSnapshot snapshot. `cli.py`
commands become thin wrappers over it. The work ships in five phases, each ending green.

**Tech Stack:** Python 3, websocket-client (the existing `CDP` class), pytest against real headless
Chrome.

**Spec:** `docs/superpowers/specs/2026-12-14-spa-native-engine-design.md`

## Global Constraints

- No Playwright import anywhere; no new runtime dependency.
- Element `--timeout` stays in ms (default 10000). Existing JSON keys stay; new keys may be added.
- Helper JS runs only in a `Page.createIsolatedWorld` world named `chromectl`, created per command. Never
  in the main world, and no DOM mutation.
- Everything is keyed on `backendNodeId`; `executionContextId` is never cached across commands.
- Every element command works one-shot, inside `run` (pooled `connect()`), and through the daemon.
- Test command (use verbatim):
  `S=/private/tmp/claude-502/-Users-enesb-Documents-chromectl/2282cf84-ff26-4bc2-b811-d29cafd31fb6/scratchpad; PATH=$S/venv/bin:$S/bin:$PATH python -m pytest -q --basetemp=/tmp/cxt <selection>`
  (`$S/bin/google-chrome` is a wrapper script, not a symlink; run with the sandbox disabled).

## Review Focus

- A target in an iframe or a shadow root: `--selector`/`--text` should still find light-DOM elements, and
  `snapshot` should include open shadow roots (DOMSnapshot flattens them). Test: shadow-root button in
  spa.html appears in snapshot and is clickable by `--text`.
- An element covered by an overlay (a modal backdrop): click must fail with "obscured", not click the
  overlay. Test: `test_click_obscured_reports_cover` in Task 2.
- `run` across a navigation: the pooled connection's isolated world is gone after `goto`, and the next
  `click` must still work. Test: `test_run_click_after_goto` in Task 2.
- Non-ASCII names (Turkish `İ`, `ş`): role/name matching must not break on case folding. Test: the tree
  in spa.html uses "Yönetsel İşlemler"; `--name "yönetsel"` matches (Task 4).
- Same-document hash navigation must not wait out the timeout. Test: `test_goto_hash_route_returns_fast`
  (Task 6).

---

### Task 1: Characterization tests + fixtures (while Playwright still works)

**Files:**
- Create: `tests/fixtures/widgets.html` (controlled input with an `input` listener mirroring the value into
  `#mirror`; a `#hov` element that sets `#hovres` on `mouseenter`; `#later` inserted after 600 ms;
  `#bye` removed after 600 ms; a `<select id=sel>`; a fetch to `/data.json` delayed by a JS timer; a
  "Save Changes" button; a nested `<div><span>Deep Label</span></div>`; an overlay button covered by a
  fixed div).
- Test: `tests/test_cli.py` (new section "element engine").

- [ ] Step 1: Write tests: `test_role_name_is_case_insensitive_substring` (`click --role button --name
  "save chan"` ok), `test_text_hits_innermost` (`click --text "deep label"` → JS listener on the span sets
  `#res`), `test_fill_controlled_input_fires_input` (`#mirror` text == value; refill replaces, not
  appends), `test_hover_fires_mouseenter`, `test_wait_text_appears`, `test_wait_selector_gone`,
  `test_wait_network_idle`, `test_fill_form_enter_submits`.
- [ ] Step 2: Run them with Playwright still installed. Expected: PASS (pins today's behaviour; fix the
  test, not the code, if one fails).
- [ ] Step 3: Commit `test: characterize element commands before the engine swap`.

### Task 2: `dom.py` engine core and port click/fill/hover/wait/fill-form/snapshot

**Files:**
- Create: `chromectl/dom.py`
- Modify: `chromectl/cli.py` (`cmd_wait`, `cmd_fillform`, `_locate`, `cmd_snapshot`, `cmd_click`,
  `cmd_fill`, `cmd_hover`; delete `_connect_pw`, `_pw_page_for`, `_find_page`; help strings lose
  "Playwright"), `pyproject.toml` (drop `playwright` dep + keyword), `README.md`, `chromectl/SKILL.md`,
  `AGENTS.md` (regenerated table).

**Interfaces (produces):**
- `class DomError(Exception)` with `kind` (`"timeout"|"not-found"`); subclasses `NotFound`, `NotActionable`.
- `class Page` wrapping one `CDP`: `Page(c)`; `.world() -> int` (fresh isolated context id per command,
  re-created when a call reports a destroyed context); `.call_on(backend_id, fn_src, *args) -> value`;
  `.eval(expr) -> value` (in the isolated world); `.url() -> str`; `.close()` (disables the domains it
  enabled).
- `Handle(backend_id: int, desc: str)`.
- `locate(pg, *, selector=None, text=None, role=None, name=None, exact=False, backend_id=None,
  timeout_ms=10000, visible=True) -> Handle`
- `click(pg, h, timeout_ms)`, `hover(pg, h, timeout_ms)`, `fill(pg, h, value, timeout_ms)`,
  `press_enter(pg, h)`
- `wait_selector(pg, sel, gone, timeout_ms)`, `wait_text(pg, text, gone, timeout_ms)`,
  `wait_url(pg, sub, timeout_ms)`, `wait_network_idle(pg, timeout_ms, idle_ms=500)`
- `css_snapshot(pg) -> list[dict]` (today's SNAPSHOT_JS run via `pg.eval`).

- [ ] Step 1: Add the tests `test_click_obscured_reports_cover` (error kind `timeout`, message contains
  "obscured") and `test_run_click_after_goto` (`run --step 'goto <index>' --step 'click --role button
  --name Go'` ok). Run them; expected: the obscured test FAILS on Playwright (different message).
- [ ] Step 2: Implement `dom.py` per spec §Engine (locators, the 6-point actionability poll at 100 ms,
  mouseMoved→pressed→released, fill via focus+select+`Input.insertText`, select element via value/label,
  network idle with WebSocket/EventSource excluded).
- [ ] Step 3: Rewire the cli commands; `--ref` resolves through `css_snapshot` selectors (parity).
- [ ] Step 4: Uninstall Playwright from the venv (`pip uninstall -y playwright`), run the full suite.
  Expected: all pass, the AGENTS table test included (regenerate with `python -c "import chromectl.cli as
  c; print(c._command_table())"`).
- [ ] Step 5: Commit `feat(dom): native CDP element engine; drop Playwright`.

### Task 3: SPA fixture

**Files:** Create `tests/fixtures/spa.html` per spec §Testing: a spinner for 1.5 s, then it injects the
tree (`ul[role=tree]`, three levels: "Yönetsel İşlemler" > "İş Akışı" > "Onay Ekranı"; children inserted
only on `mousedown` followed by `click` on `.row`), `div[role=combobox]` → `ul[role=listbox] >
li[role=option]`, a div `#card` with `addEventListener('click')` + `cursor:pointer` (sets `#res`),
`[role=checkbox]`, `[role=switch]`, a hash link `#/b`, and an open shadow root holding a "Shadow Btn"
button. Folded into Task 4's commit.

### Task 4: AX + DOMSnapshot snapshot, sturdy refs, per-tab refs file (P1–P3)

**Files:** Modify `chromectl/dom.py` (+`snapshot`, `resolve_ref`), `chromectl/cli.py` (`cmd_snapshot`,
`_locate`, `_snap_file`, parser: `snapshot --max --no-save`, loc_args `--exact`).

**Interfaces (produces):**
- `snapshot(pg, max_n=200) -> list[dict]`, each `{ref, role, name, value, states: dict, backendNodeId,
  selector, inViewport}`.
- `resolve_ref(pg, entry: dict, timeout_ms) -> (Handle, refound: bool)`; raises `NotFound` with the
  spec's "is gone" message.
- `_snap_file(a, target_id) -> path` = `~/.chromectl/snaps/<instance>-<targetId>.json`.

- [ ] Step 1: Tests: `test_snapshot_sees_aria_widgets` (after `wait --text "Yönetsel"`, the elements
  include roles treeitem, combobox, checkbox, switch, a `#card` entry, "Shadow Btn"; the treeitem shows
  `states.expanded == False`); `test_tree_expands_three_levels_by_role` (three `click --role treeitem
  --name …`, then `wait --text "Onay Ekranı"`; `--name "yönetsel"` lower-case works);
  `test_ref_survives_sibling_expand` (snapshot, expand the first tree node so new items are inserted
  above, `click --ref` on a later item hits it — check `#res`); `test_ref_gone_is_clear` (remove the node
  via eval, click --ref → kind `not-found`, "run `snapshot` again"); `test_refs_files_per_tab` (two tabs,
  snapshot both, click --ref in the first still hits its own); `test_snapshot_no_save` (refs file mtime
  unchanged); `test_snapshot_max`. Keep the existing `test_snapshot_returns_refs_and_click_uses_them`.
- [ ] Step 2: Run; expected FAIL.
- [ ] Step 3: Implement per spec §Phase 2. Table columns: `#`, `role`, `name`, `state`, `selector`(dim).
- [ ] Step 4: Run the full suite; PASS.
- [ ] Step 5: Commit `feat(snapshot): accessibility-tree snapshot with sturdy per-tab refs`.

### Task 5: goto --wait, same-document nav, readiness hints, eval replMode (P4, P5)

**Files:** Modify `chromectl/cli.py` (`cmd_goto`, `cmd_eval`, `cmd_snapshot` hint, parser).

- [ ] Step 1: Tests: `test_goto_wait_networkidle_then_snapshot` (spa.html; snapshot right after has the
  treeitem on the first try); `test_goto_wait_for_text`; `test_goto_hash_route_returns_fast` (from
  `spa.html#/a` to `#/b` < 3 s, `sameDocument` true); `test_goto_hint_on_unrendered` (`--wait load` on
  spa.html → `hint` contains "wait --network-idle"); `test_eval_redeclare_const` (twice → 1);
  `test_eval_file`.
- [ ] Step 2: Run; expected FAIL.
- [ ] Step 3: Implement per spec §Phase 3. `goto --wait` choices `load,domcontentloaded,networkidle,none`;
  `--wait-for-text`, `--wait-for-selector`; `eval --file`; `js` becomes `nargs="*"`, and the command
  errors `bad-args` when neither js nor `--file` is given.
- [ ] Step 4: Full suite; PASS. Step 5: Commit `feat(goto,eval): SPA-aware waits, hash routes, replMode`.

### Task 6: Guidance + `expand --path` (P6)

**Files:** Modify `chromectl/dom.py` (+`expand_path`), `chromectl/cli.py` (cmd + parser, snapshot footer),
`chromectl/SKILL.md`, `AGENTS.md`, `README.md`.

- [ ] Step 1: Tests: `test_expand_path_three_levels` (`expand --path "Yönetsel İşlemler > İş Akışı > Onay
  Ekranı"` → `#res` == "Onay Ekranı" clicked, JSON `steps` length 3); `test_skill_has_spa_section`
  ("SPAs and custom widgets" in `skill print`).
- [ ] Step 2: Implement; regenerate the AGENTS table; full suite PASS; commit `feat(expand): tree-path
  helper; SPA guidance in docs`.

### Task 7: Small items (P7)

**Files:** Modify `chromectl/cli.py` (`cmd_text`, `cmd_screenshot`).

- [ ] Step 1: Tests: `test_text_hint_when_busy` (spa.html before the render → `hint`);
  `test_screenshot_default_path` (no `--out` → file exists under the temp dir, named `<host>-<ts>.png`).
- [ ] Step 2: Implement; full suite PASS; commit `feat: text busy hint, default screenshot path`.
