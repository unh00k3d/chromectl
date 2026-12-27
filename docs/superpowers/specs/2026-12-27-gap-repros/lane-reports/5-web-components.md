# Lane 5: web components / shadow DOM

Repo HEAD 3818303, Chrome 159, headless. Fixtures: `out/5/fx/*.html`, served on :8850.
"Load <30" = re-verified 13:23-13:33 at 1-min load 7-27, after the coordinator's overload notice (12:55-13:16).
Second re-verification 13:33-13:40 at load 7-13. Nothing in this report rests only on the overload window unless it says so.

## Findings

### L5-1 fill reports ok while the text goes into another field (focus trap)
- silent-wrong, critical. shoelace.style/components/input (its real promo modal is open), and fx/min-trap.html
- `fill T Ada --role textbox --name "What is your name"` -> `{"ok":true,"value":"Ada"}`; every sl-input value still empty, activeElement=A inside the modal. After dismissing the modal the same command works.
- min-trap: `fill T Ada --role textbox --name Name` -> ok:true, `name="" email="Ada"`. `fill-form --set "#name=Ada"` -> same, ok:true.
- Repro: Shoelace 7/7 fresh tabs with the modal open (2 of them at load <30); with the modal dismissed it works. Fixture 4/4 for fill and for fill-form (2 each at load <30).
- Cause (confirmed by reading): dom.py:488 fill(): hit_test=False, DOM.focus errors swallowed, then Input.insertText goes to whatever has focus; no activeElement check, no read-back.
- Misleads: agent believes the field is set; the value may be in a different form's field.
- Fix: after focus, check the deep activeElement is the target; compare the value after insert.

### L5-2 type/press --selector writes into the previously focused element
- silent-wrong, critical. fx/min-type.html
- After `fill T 4111 --selector "#card"`: `type T SECRET --selector "#note"` (custom-element host) -> `{"ok":true,"chars":6}`; card="4111SECRET", note="". Same with a plain `<div id=wrap>`. `press T z --selector "#f1"` also ok:true, went to the old field.
- Repro 4/4 fresh tabs (2 at load <30). Plain-div and press variants 2/2 and 1 run, before the overload.
- Cause (confirmed): cli.py:1497 _focus() calls e.focus() and returns true without checking that focus moved.
- Fix: verify document.activeElement is (or contains) the target, else not-focusable error.

### L5-3 `selector` in snapshot output is not unique or not valid; using it hits the wrong element
- silent-wrong, high. Light DOM too, not only shadow.
- YouTube results: 183 of 240 selectors match several elements; all 17 titles are `#video-title`. `click --selector "#video-title"` for the 4th video opened the 1st; `extract` with it returned the 1st. `--ref` opened the right one. 2/2.
- Shoelace input: "What is your name?" textbox has selector `#input`; `fill --selector "#input"` -> ok:true, wrote to the first sl-input. 2/2. fx/min-path.html: fill-form for "Second" wrote "First", ok:true, 2/2.
- Shadow elements without an id get `body > x-open > button:nth-of-type(2)`, which crosses a shadow boundary and matches nothing (times out).
- Share of selectors matching 0 / >1 elements when resolved WITH shadow piercing: shop.polymer 13/0 of 13; webawesome 158/64 of 315; shoelace 87/8 of 310; material-web 27/37 of 190; MDN 42/2 of the first 400; GitHub and Ionic 0/0.
- Cause (confirmed): dom.py:750 _css_path stops at any id without a uniqueness check and joins across shadow roots. The docstring says "informational", but neither the CLI output nor AGENTS.md does.
- Fix: verify uniqueness; emit a piercing form (`host >>> inner`) or omit the field.

### L5-4 click by --role/--ref fails on any shadow button with slotted content ("obscured by" its own label)
- loud-failure, high (it breaks the documented main workflow for Lit/Stencil libraries). fx/min-slot.html
- `click T --role button --name Primary` on Shoelace -> `timeout ... (obscured by <sl-button>)`. Same for Web Awesome "Brand", Shoelace "Open Dialog"/"Dropdown"/"Settings", MDN playground "Reset" (`<mdn-button#reset>`).
- Workaround: `--text`, which works on the same buttons. Nothing in the error hints at it. Material Web and Fluent are not affected (other internal structure); polymer SHOP is fine.
- Repro: load <30, 2/2 fresh tabs per site; fixture 2/2 with the default 10 s timeout.
- Cause (confirmed): dom.py:118 JS_HIT climbs `n.parentNode || n.host`; a slotted node's path to the inner button goes through `assignedSlot`, which is never followed.
- Fix: climb `n.assignedSlot || n.parentNode || n.host`.

### L5-5 text, read, links, extract, seo, html ignore shadow DOM and say nothing
- silent-wrong, high. shop.polymer-project.org, fx/min-shadowonly.html
- SHOP home shows 15 visible links and 5 headings: text -> ok:true, chars 0; read -> "SHOP" (4 chars); links -> []; extract -> [] / null; seo -> 0 words, 0 links, h1 []. 2/2.
- MDN: `text` lacks the interactive example that `wait --text "Choose your monster"` finds. 2/2.
- Causes (confirmed): cli.py:1338, 1360, 1717, 1765, 1783, 3411 use plain document.querySelectorAll / innerText / outerHTML. text's hint only fires on a spinner-like class.
- Workaround: `snapshot`, or a hand-written recursive eval. For prose there is no command.
- Fix: serialise with getHTML({serializableShadowRoots, shadowRoots}) or a deep walk; at minimum hint when shadow hosts exist.

### L5-6 clicking an expanded web-component tree item clicks a child
- silent-wrong, high. Shoelace tree, fx/min-tree.html
- `click --ref N` on the expanded "Deciduous" -> ok:true; selected item is "Field maple". Load <30, 2/2 (4/4 in all). Fixture: click "Parent" -> ChildTwo, 2/2.
- Cause (confirmed): dom.py:450 JS_OWN_ROW only looks for LIGHT children with role group/menu/tree; here children are slotted and the group is in the shadow root. JS_HIT then accepts the child as a descendant.
- Fix: treat nested treeitem children as "nested" and aim at the first own row.

### L5-7 `close` always reports close-failed although the tab closed
- loud but false, high; every site. `close T --json` -> `{"ok":false,"error":{"kind":"close-failed","message":"... Expecting value: line 1 column 1 (char 0)"}}`, non-zero exit.
- Repro: load <30, 20/20 failed, and 20/20 tabs were gone from `list`.
- Cause (confirmed): cli.py _close_target -> _http json-decodes Chrome's plain-text reply to /json/close.
- Fix: do not JSON-parse that endpoint.

### L5-8 visually hidden checkbox/switch inputs in shadow roots cannot be clicked by role/ref (H3)
- loud-failure, high. Shoelace: role=checkbox -> `obscured by <span.checkbox__control>`; role=switch -> `obscured by <span.switch__thumb>`. Load <30, 2/2 each.
- Workaround: `click --selector sl-checkbox` (the host) works. Radios work by role (the role is on the host).
- Cause (confirmed): dom.py:118 JS_HIT does not accept a hit on the input's own <label>.

### L5-9 `expand` cannot open trees whose row click only selects
- loud-failure, medium. `expand --path "Coniferous > Pine"` on Shoelace -> `no tree/menu item named 'Pine' under 'Coniferous'`; the parent got selected, not opened. Load <30, 2/2.
- Workaround: `click` then `press ArrowRight` opened it (2/2). Cause (confirmed): dom.py expand_path clicks once and never checks `expanded` or tries the keyboard.

### L5-10 --text takes the first substring match and never tries another (H9)
- silent-wrong / loud, medium.
- Material Web: `click --text Filled` -> ok:true, clicked the paragraph "There are five types...", not the button named exactly "Filled". 2/2.
- Shoelace: `click --text Dropdown` -> `not visible` after 10 s: it picked the sidebar link parked at x=-272 while three on-screen matches existed. Load <30, 2/2.
- `click --role button --name Close` with two "Close" buttons picks one without saying so.
- Cause (confirmed): dom.py:76-88 textMatches/pick; visible() ignores the viewport, no exact-match preference, no match count in the output.

### L5-11 closed shadow roots: snapshot lists them, click cannot use them
- loud-failure, medium. Fixture: role/ref -> `obscured by <x-closed>`; --text/--selector -> `not found`. `fill --role` DOES work. `wait --text CLOSED-TEXT --gone` -> ok:true while the text is on screen (silent-wrong). Click: load <30, 2/2; --gone 3/3 (2 at load <30).
- Workaround: none by documented command. Cause (confirmed): el.shadowRoot is null for closed roots in JS_HIT, deepAll, textOf.

### L5-12 false "page looks unrendered" hint on fully rendered shadow-only pages
- poor-ergonomics, medium. goto on SHOP and fx/min-shadowonly.html: `hint: page looks unrendered (SPA?)`, even with networkIdle:true. 2/2.
- Cause (confirmed): cli.py:1174 READY_JS counts light DOM only.

### L5-13 combinators never cross a shadow boundary, and nothing says so
- docs / poor-ergonomics, medium. `wait --selector "x-open button"` -> plain timeout, while `#sp1` pierces. Load <30, 2/2. fill on a host says `not editable (<sl-input>)` without naming the inner input.

### L5-14 snapshot cap is not disclosed (H7)
- silent-wrong, medium. MDN <input>: `count: 200`, full count 1549; no truncated/total key. Also cut: webawesome 315, shoelace 310, Ionic 482, YouTube 240. dom.py:865.

### L5-15 snapshot waits the full 3 s settle on most pages (H7)
- poor-ergonomics, medium. At load <30: SHOP takes 3.5 s for 13 elements (2/2), GitHub 3.8-4.0, YouTube 4.5, MDN 5.8-7.4; Material 1.0-1.4, Fluent 0.4.
- `_must_cover` (dom.py:669) demands elements that the AX tree never contains: visibility:hidden or off-canvas links. SHOP misses 4, GitHub 58, Shoelace 111, Ionic 108. Material misses 0 and settles in 0.55 s.
- The missing-element counts come from one run per site.

### L5-16 --text misses text split by inline tags or slots
- loud-failure, low. `Check<b>out</b>` not found by `--text Checkout`; "You have 42 items" with a slotted 42 not found. 2/2, slot case at load <30. Role works. dom.py:62 textOf pads children with spaces, and slotted text is appended after the shadow text rather than in place.
- The reverse also happens: light children that are never slotted (not rendered) satisfy `wait --text`: ok:true, 2/2.

### L5-17 --text on a wide host clicks empty space
- silent-wrong, low. `<x-w>` block host with a narrow inner button: ok:true, the button gets no click. Fixture only, 2/2.

### L5-18 select fill does not reach listeners outside the shadow root
- silent-wrong, low. fill on a shadow <select> sets the value, but a host `input` listener never fires: the event is dispatched without composed:true (native ones are composed). dom.py:145. Fixture 3/3 (2 at load <30).

### L5-19 networkidle never settles on YouTube, MDN and GitHub (H6)
- poor-ergonomics, low. `goto URL --wait networkidle` -> ok:true, networkIdle:false after 15.4-15.7 s, exit 0. Load <30, 2/2 on each site. It is disclosed in the JSON, but `ok` stays true. Which requests stay open was not investigated.

### L5-20 no scroll command (H4)
- missing-capability, low. `press T End` loaded more YouTube results (17 -> 36, 16 -> 35, load <30), so feeds are reachable; scrolling an inner container needs eval.

## Command vs shadow piercing (fixture)

| command | open shadow | closed | notes |
|---|---|---|---|
| snapshot, a11y, --role | yes | yes | AX tree |
| click/hover/fill --selector, fill-form --set, wait --selector | yes, but combinators do not cross | no | light matches win over shadow ones |
| click --text, wait --text | yes | no | |
| click --role/--ref | only if nothing is slotted into the target | no | L5-4 |
| fill --role/--ref | yes | yes | no hit test |
| type/press --selector | no (inner); host only if delegatesFocus | no | L5-2 |
| upload --selector | no | no | loud: not found / not a file input |
| text, read, html, links, extract, seo | no | no | slotted light text is included; html drops declarative roots too |

## Site x core command

| site | open/goto | networkidle | snapshot | read | text | links | click role/ref | click text | fill |
|---|---|---|---|---|---|---|---|---|---|
| shoelace.style (Lit) | ok | ok | partial (cap, 3 s) | ok | partial | partial | FAIL buttons, checkbox, switch; ok tab, radio, option | ok / partial | ok, silent-wrong behind modal |
| webawesome.com (Lit) | ok | ok | partial (cap) | ok | partial | partial | FAIL buttons | ok | n-a |
| material-web.dev | ok | ok | ok | ok | partial | partial | ok | silent-wrong | n-a |
| shop.polymer-project.org | ok + false hint | ok | ok | FAIL | FAIL | FAIL | ok | ok | ok (select) |
| youtube.com | ok | never settles (15 s) | ok; selectors bad | partial | ok | ok | ok | n-a | ok |
| ionicframework.com docs | ok | ok | partial (iframe items listed, not usable) | ok | ok | ok | n-a | n-a | n-a |
| Fluent storybook | ok | ok | ok in its own tab | FAIL (content is in an iframe) | partial | partial | ok | n-a | n-a |
| MDN | ok | never settles (15 s) | partial (200 of 1549) | ok | partial | partial | FAIL Reset, ok Search | ok | n-a |
| github.com issues | ok | not settled 2 of 3 | ok | FAIL (53 chars) | ok | ok | n-a | n-a | n-a |
| reddit.com | bot wall | - | - | - | - | - | - | - | - |

reddit: ok:true with title "Reddit - Prove your humanity"; only the title reveals the wall.

## Works well
- --role/--ref on nested, declarative and open roots when nothing is slotted; fill by role/ref, also in closed roots.
- --ref on YouTube survived `back` and opened the right video. Whole SHOP purchase flow worked by role.
- Shoelace select, option, radio, tab and dialog close. The hit test correctly refused clicks under the real modal and named the overlay.

## Hypotheses
- Confirmed: H1 (via focus loss), H3, H4 (scroll only), H6, H7, H8, H9; H2 partly (Ionic same-process frame items listed and flagged `frame`).
- Refuted: "H8 for slotted content" (slotted light text is read correctly by text/read); slot fallback text does not cause a false --text match.

## Not covered
Reddit feed (bot wall), consent dialogs (none shown in this region), webawesome/material forms beyond clicks, H4 drag/double/right-click, H5, H10, H11.
