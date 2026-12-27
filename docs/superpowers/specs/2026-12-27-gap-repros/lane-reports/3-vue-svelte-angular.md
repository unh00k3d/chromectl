# Lane 3 — Vue/Nuxt, Svelte/SvelteKit, Angular (+ SolidJS docs)

Environment: Chrome 159 headless, default viewport 756x469, repo HEAD 3818303. Load was 500-1000 from ~12:55 to ~13:18;
every timeout/slowness finding below was re-run afterwards (1-min load 5-45, shown as L.. in logs) unless marked UNCONFIRMED.
Fixtures: out/3/fx/*.html (served on :8830). Logs: out/3/*.log, scripts out/3/r*.py, t_*.py. "2/2" = two fresh tabs.
"cause confirmed" = read in source AND behaviour matches; "guess" = not proven.
Code paths are chromectl/dom.py (dom) and chromectl/cli.py (cli).

## Findings

### L3-1 `--role` actions hang 30 s and fail in any tab that is not the front one — loud-failure, HIGH (near critical for multi-tab work)
- Cmd: open A; click A --role button (0.5 s ok); open B; `click A --role button --name Toggle`
- Out: rc1 after 30.4 s: `timed out ... (unstable (Accessibility.queryAXTree timed out after 30s))`. `--timeout 3000` ignored (31 s).
  `--text` click and hover in the same hidden tab succeed but take 5.4-5.6 s instead of ~0.6 s.
- Check: document.visibilityState = hidden for A; after `raw A Page.bringToFront` the same command succeeds in 0.6 s.
- `open` always fronts the new tab, and clicking a target=_blank link does too, so ONE new-tab link breaks later role clicks on the
  original tab (fx/newtab.html, 2/2, 30-31 s).
- Repro: 2/2 at load 9-25 + 2/2 newtab; also 3 pairs under load. fx/anim.html.
- Cause: dom:313-318 role_matches uses queryAXTree with a fixed 30 s timeout; hidden page produces no frame so the query never answers
  (mechanism = guess, front/hidden dependency = proven). No bringToFront/activateTarget anywhere in the code (grep). expand uses the same call.
- Misled: "unstable" suggests an animating page; no hint about visibility and no command to front a tab.
- Fix: bringToFront (or Emulation.setFocusEmulationEnabled) before acting; cap queryAXTree at the remaining --timeout.

### L3-2 A stale ref silently acts on a different item — silent-wrong, CRITICAL
(a) removed node -> role+name+nth fallback. TodoMVC Vue, Angular and Svelte: snapshot in All, click filter Active, reuse the ref of todo "two"'s
  checkbox -> `ok:true ... (re-found by role+name)`, `"refound":true`, and todo "three" got completed. 3 frameworks x 2 runs = 6/6.
  Fixture fx/refs.html: delete row 0 by ref, reuse the ref -> deletes the next row, 2/2. Unnamed checkboxes and repeated "Delete" are exactly
  where nth shifts. Only trace is `refound:true` / "(re-found by role+name)". Cause confirmed: dom:896-912.
(b) recycled node -> no trace at all. fx/refs.html (Vue v-for :key=index): ref "Beta", prepend an item, click -> reports `ref 3 (button 'Beta')`,
  app logged `open Alpha`, 2/2. fx/virt.html (pooled virtual scroller): ref "Row 3" after scrolling -> clicked Row 103, reported Row 3, 2/2.
  Cause confirmed: dom:355 by_backend only checks isConnected; the saved name is never compared.
- Fix: compare role+name with the snapshot entry before acting; refuse the nth fallback when several same-named nodes exist.

### L3-3 `fill` reports ok and echoes the requested value when nothing (or something else) landed — silent-wrong, CRITICAL
- type=date/time/datetime-local/month with ISO values, number with "abc": rc0 `{"ok":true,"value":"2026-05-17"}`, DOM value "" and Vue v-model "" . 2/2 each. fx/inputs.html
- maxlength=4: value says abcdefgh, DOM/model abcd. Digit mask: says a1b2c3d4, real 123. 2/2.
- Element Plus date picker: `fill garbage` -> `"value":"garbage"`, input still 2026-05-17. 2/2.
- `fill` on an input whose focus handler moves focus: text goes into the OTHER input, ok:true (fx/misc.html, 3/3; a 4th run timed out under load).
- Cause confirmed: dom:503 insertText with no read-back; cli:2342 echoes `value`.
- Workaround for dates: `press` the segments in the browser's locale order (worked here as dd/mm/yyyy), or eval.
- `<input type=range|color>`: loud bad-args; range works through `press ArrowRight`, color has only eval.

### L3-4 `press Space` never activates anything — silent-wrong, HIGH
- `press T Space --selector` on a native checkbox, button and role=checkbox handler using event.key===' ': ok:true, no change. `press T " "` works on all three. 2/2, fx/space.html
- Cause confirmed: cli:1466 + _press_key send key:"Space" instead of " ". It does insert a space in text inputs, which hides the bug.
- Related: printable characters are sent without code/keyCode (keyCode 0), cli:1491. Fix: map Space to key " ".

### L3-5 Clicking a disabled button through its label text reports success — silent-wrong, HIGH
- `<button disabled><span>SaveDisabled</span></button>`: `click --text SaveDisabled` -> ok:true, handler not run; `--role button` correctly fails "(disabled)". 4/4 fx/inputs.html.
- Cause confirmed: dom:88 byText returns the innermost span; dom:106 disabled only looks at the element itself. Label-in-span is what Vuetify and Angular Material render,
  but their disabled buttons use pointer-events:none, so this was proven on the fixture only.
- Fix: check closest('button,[aria-disabled=true]').

### L3-6 `expand` cannot see items outside the viewport and denies they exist — loud-failure with a false message, HIGH
- Element Plus tree `Level one 1 > Level two 1-1`: expands level 1, then `no tree/menu item named 'Level two 1-1' under 'Level one 1'`; the child is in the DOM and snapshot at y=468 of a
  469 px viewport, and `click --role treeitem --name "Level two 1-1"` works. 2/2 at low load (+3 earlier). fx/trees.html "Deep > Leaf": not-found, works after scrolling, 2/2.
- Cause confirmed: dom:926 filters by _has_box -> _quad clipped to the viewport (dom:376). Fix: clip=False, or scroll.

### L3-7 `expand` fails on flat trees — loud-failure, HIGH for Angular Material
- material.angular.dev dynamic tree, `Fruits > Apple`: Fruits opens, Apple (aria-level 2) is visible, then not-found "under 'Fruits'". 2/2. Same on fx/trees.html, 2/2.
- Cause confirmed: dom:928 requires DOM containment; flat trees use sibling nodes with aria-level. Workaround: click each level by role.
- On success, the "expanded" action is assumed, not re-read (dom:961); I did not catch it being false. When the row centre is a nested toggle, the last segment's click collapses it again (fx/trees.html, 2/2).

### L3-8 The wrong match wins and ambiguity is never reported — silent-wrong, HIGH
- `--text Save` and `--role button --name Save` with "Saved items" earlier on the page click "Saved items". 2/2. `--exact` fixes role; `--exact` with --text not tested.
- Role choice depends on scroll: same command clicks a different "Save" after scrolling (first in-viewport hit). 2/2 on fx/misc.html.
- Element Plus radio docs: `--text "Option 2"` clicked the source listing (`>Option 2</` in a shiki span), radio unchanged, ok:true. 3/3.
- Off-canvas nav: an element at left:-300px counts as visible and beats the on-screen one -> `(not visible)`. fx/offcanvas.html 2/2; TodoMVC (sidebar text) 6/6 hover.
- Cause confirmed: dom:88 pick = first visible substring match, no exact preference, no on-screen test; dom:343 by_role = first with a clipped box.
- Fix: prefer exact, then on-screen; return `matches: N`.

### L3-9 Styled form controls are not reachable by role/ref — loud-failure, HIGH (H3)
- Vuetify v-select: `click --role combobox` and `--ref` -> `obscured by <div.v-field__input>`; 2/2 each. Workarounds: CSS `.v-field`, or focus + `press ArrowDown`.
- Element Plus radio: role and ref -> obscured by span.el-radio__inner, 2/2.
- Element Plus checkbox (0x0 input): role -> "not visible"; snapshot lists only `generic-clickable "Option 1"` with NO checked state. 2/2.
- Element Plus switch: role -> "not visible"; snapshot has no switch/checkbox entry (only nameless generic-clickable spans, no state). 2/2.
- Cause confirmed: dom:118 JS_HIT / dom:103 visibility have no label/sibling allowance. OK: Angular Material checkbox/radio/switch, Vuetify checkbox/switch, shadcn-svelte checkbox.

### L3-10 Click aims at the first content quad, which can belong to a hidden child — loud-failure, MEDIUM
- `<label><input class=sr-only><span/>ClipCheck</label>`: both --role and --text fail ("obscured by <div#app>"), 4/4 fx/inputs.html. getContentQuads for the inline label returns
  the clipped 1x1 input's quad FIRST, so the click aims at that pixel. In fx/clip.html the pixel happens to overlap and it works.
- Cause confirmed: dom:381. Fix: use the largest quad.

### L3-11 Sticky header / fixed footer is never scrolled out from under — loud-failure, MEDIUM
- Element inside the viewport but beneath a sticky header or cookie bar: `obscured by <header>` until timeout. fx/sticky.html 4/4 (2 at low load). Real: material.angular.dev cookie bar and tab bar (under load; same mechanism).
- Cause confirmed: dom:418 scrollIntoViewIfNeeded is a no-op when already in view. Fix: on "obscured", scroll to centre and retry.

### L3-12 `networkidle` never settles on any page that starts a Web Worker — loud-ish (ok:true + networkIdle:false), MEDIUM (H6)
- fx/worker.html: 8.5 s, networkIdle:false, 2/2; same page without worker idle in ~1 s. svelte.dev docs and tutorial burn the full 15-20 s every time; `capture` shows search-worker-*.js with no status.
- Cause: dom:564 NetworkTracker waits for loadingFinished on the page session; the worker script's completion apparently goes elsewhere (guess). A later `wait --network-idle` returns at once. Fix: drop worker scripts/age out requests.

### L3-13 `snapshot` spends its full 3 s settle loop on common pages — performance, MEDIUM (H7)
- One `visibility:hidden` or `inert` button: 3.4-3.8 s versus 0.3-0.8 s, 2/2 (fx/snap_vishidden, snap_inert). aria-hidden, opacity:0 are fine. Vuetify pages: 3.5-3.9 s each time (which node triggers it there: not identified).
- Cause confirmed for the fixture: dom:669-681 _must_cover ignores visibility/inert.

### L3-14 `fill-form` submits after a field failed, and gives no failure signal — silent-wrong, HIGH
- one bad selector + --submit -> bad field `ok:false`, `submitted:true`, no top-level ok, no reason, rc 0. 2/2. Cause confirmed: cli:1838-1880 (1853 swallows the error).

### L3-15 `type` counts characters nobody received — silent-wrong, MEDIUM
- nothing focused, or --selector on a plain div: `ok:true, chars:3`. 2/2. Cause: cli:1612. Also no key events (keyup counter stayed 0), same for fill; documented `press` is the alternative.

### L3-16 Actions before hydration are lost with ok:true — silent-wrong, MEDIUM
- `run --step open --step click --step fill` on a page that attaches listeners after 1.2 s: all ok, counter 0, input wiped. 2/2 fx/hyd.html (synthetic). Not observed on a real site. No tool-level fix beyond a hint/doc; `--wait-for-selector` cannot detect it.

### L3-17 Page-state reporting — silent-wrong / ergonomics, MEDIUM
- `goto`/`open` of a 404: ok:true, no status. Blocked URL (http://localhost:1/, ERR_UNSAFE_PORT): `goto` ok:true + error (+ networkIdle:true), `open` ok:true with no error at all. 2/2 (H11).
- `goto` returns the requested URL after a redirect (nuxt.com /docs/... -> /docs/4.x/...).
- Hint false positive: any [role=progressbar], even on a finished page; angular.dev always (ng-progress of height 0), 2/2. fx/progress.html, 2/2.
- Hint false negative: shell with nav links; docs.solidjs.com renders blank here (screenshot checked, #app empty) yet no hint because hidden links count. cli:1195.
- Clicking target=_blank opens a tab silently and returns the old url (H5), 2/2.

### L3-18 `read` returns 0 characters with no warning — silent-wrong, MEDIUM
- shadcn-svelte.com/docs/components/select: read 0 chars, text 8361. 2/2 (its /button page gives 8100). angular.dev/overview: read 87 of 8418. 2/2. Cause: readability extraction, cli:1776 (guess at detail). Fix: hint when read is tiny versus innerText.

### L3-19 `close` always claims failure although the tab closes — loud-failure (false), MEDIUM
- `close-failed ... Expecting value: line 1 column 1`, rc1; tab is gone from `list`. 4/4 checked. Cause confirmed: _http json.loads on plain text "Target is closing" (cli:133-192, 296).

### L3-20 Missing capabilities / docs
- No scroll, drag, double-click commands (H4). CDK virtual scroll "Item #500": click/wait cannot reach it; eval scrollTop then works (2/2). CDK sorting: `raw Input.dispatchMouseEvent` inside one `run`
  reordered the list 1 of 2 (the miss had its start point off-screen). TodoMVC double-click edit not possible by command.
- Svelte playground output lives in a srcdoc sandboxed iframe: `wait --text`, `text` never see it (2/2); the ref error's advice "open the frame's URL" cannot apply to srcdoc.
- `raw --json` is rejected although docs say every command takes --json.
- Default 756x469 viewport puts sites into mobile layout: side nav links are "not found/not visible" on Vuetify, Element Plus, Material, shadcn.
- fill leaves focus in the field, so blur-triggered validation has not run yet (normal; needs `press Tab`; undocumented).
- Clicking a moving element: 3 of 8 attempts failed "not stable" at low load; expected behaviour, message is clear.

## Site x core command
| site | open | goto (3 modes) | snapshot | read | text | links | click role | click text | click ref | fill | back | shot |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| vuetifyjs.com | ok | ok | partial: 3.7 s, 200 cap undisclosed, drawer items crowd list | ok | ok | ok | partial (v-select fails) | partial (off-canvas) | partial | ok | ok | ok |
| element-plus.org | ok | ok | partial: switch/checkbox state missing | ok | ok | ok | fail for checkbox/radio/switch | partial (code listing) | partial | partial (date) | ok | ok |
| nuxt.com | ok | ok | ok | ok | ok | ok | ok | ok* | ok | n-a | ok | ok |
| svelte.dev docs/tutorial/playground | ok | networkidle never | ok | ok | partial (iframe) | ok | ok | partial | ok | n-a | ok | ok |
| shadcn-svelte.com | ok | ok | ok (comboboxes unnamed) | FAIL 0 chars | ok | ok | ok | n-a | ok | n-a | n-a | ok |
| material.angular.dev | ok | ok | ok | ok | ok | ok | ok | ok | ok | ok (forms dirty/invalid state correct) | ok | ok |
| angular.dev | ok | ok, false hint | ok | partial 87 chars | ok | ok | ok | ok | ok | n-a | ok | ok |
| todomvc vue/angular/svelte | ok | ok | ok | ok | ok | ok | ok | partial | WRONG ITEM | ok | ok | ok |
| docs.solidjs.com | ok (blank page) | text wait times out | 0 items | 0 | 0 | ok | n-a | n-a | n-a | n-a | ok | blank |
*The click on "Configuration" (nuxt) reported ok but the URL did not change; target not investigated.

## Works well
- v-model, v-model.lazy, Reactive Forms (dirty/valid classes), Svelte binding all update from fill on text inputs; `fill --enter` adds todos in all three TodoMVCs.
- Teleported/cdk overlays: options found and clicked by role; clicks behind a backdrop are refused with the backdrop named.
- Vuetify and Material autocomplete, paginator, slide-toggle, checkbox, radio and mat-select (state verified); stepper Next clicked ok but the step did not advance, probably the example's required empty field (not checked); Element Plus select and dialog.
- Hash routing, `wait --url`, back; hover-then-click in one `run` for hover-only buttons; scale-pulse infinite animation is clickable.
- Off-screen elements scroll into view for click; error messages usually name the real obstacle.

## Hypotheses
Confirmed: H1 (date/time/number/maxlength/mask/date picker), H3 (library dependent), H4, H5 (new tab part), H6 (workers), H7 (settle), H9, H10, H11. H2 confirmed for wait/text on srcdoc iframe.
Refuted/limited: H3 for opacity:0 overlay inputs (Material, Vuetify); fill on masked input does reach the model, only the echoed value is wrong; Angular TodoMVC list not updating after `back` is the app (history.back() does the same).
Not touched: H5 alert/confirm/beforeunload, H8.

## Not covered
shadcn-svelte select options (combobox unnamed, script found no match), Material sort headers and nested tree, updateOn:'blur' forms, Vuetify treeview expand (wrong path in my test), Element Plus autocomplete/virtual-table interaction, angular.dev embedded editor, Qwik, blur validation on a real site, L3-3 Element Plus alternative date commits, daemon mode.
