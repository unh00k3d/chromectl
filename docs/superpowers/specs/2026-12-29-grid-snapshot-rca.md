# RCA: `snapshot` does not show the rows of a grid

2026-12-29, chromectl 0.4.0 (3becb9f), Chrome 159, macOS. Found on two builds of one enterprise React app (MUI v4 with a
virtual table), then reduced to local pages. Host names and screen data are left out on purpose: this repository is public.

## What happens

A list screen shows 18 rendered rows with 7 clickable cells each. A click on a cell selects its row.

| | build 1 | build 2 |
|---|---|---|
| clickable cells on the page | 126 | 126 |
| cells or rows in `snapshot --max 0` | **0** | **0** |
| `truncated` / `warnings` | `false` / `[]` | `false` / `[]` |

The column headers are listed, so the grid looks empty, and nothing in the answer says otherwise. An agent that follows our
own advice ("`snapshot`, then act by ref") cannot see or use the rows. `text`, `read`, `extract` and `click --text` /
`--role cell` do reach them. The snapshot of the v0.3.0 release, a different engine, did not list these cells either
(its function run on the same pages): 0.4.0 did not lose something that worked.

## Root cause

`dom.snapshot` (`chromectl/dom.py:2838-2861`) collects two kinds of candidates: `ax` (an interactive role, **or anything
focusable**) and `click` (a click listener or `cursor: pointer`). It then drops every `click` candidate that has an `ax`
ancestor (`in_ax`), so that the icon inside a button is not listed next to the button.

The filter takes "focusable" for "is a control". The grid sits in a `<div tabindex>` wrapper with the role `generic`. That
makes the wrapper an `ax` candidate, and all 126 cells below it are dropped.

Proof, one variable changed: requiring the ancestor's role to be in `INTERACTIVE` brings back 126 of 126 cells on both
builds. The 59 existing tests selected by `-k "snapshot or clickable or delegating or ref"` still pass.

Minimal page: `<div tabindex=0><table>…<td onclick style="cursor:pointer">B-100` lists no cell; without the `tabindex` it
lists all of them. `tabindex=-1` does the same, and that is what modal and popover containers commonly use.

**Since when:** 9c20e0e (2026-12-14), the first version of this engine. **Why no test caught it:** no fixture has a clickable
inside a focusable container that is not a control, and no snapshot test uses a table.

**Why it was silent:** `warnings` covers canvases and unreadable frames only. Dropped candidates are not counted anywhere.

## Fixing only the filter is not enough

Each of these was measured on the same screens, with the grid's filter row open (17 rendered rows, 119 clickable cells).

1. **The cap cuts the grid.** One entry per cell gives 307 and 224 elements. With the default `--max 200` only 84 and 95 of the 119
   cells are listed. One entry per row (tried in a prototype) gives 205 and 122 elements, and a click on a row ref selected that row.
2. **A row can press a button inside it.** `click` aims at the centre of the element, and `_hit_point` accepts any descendant.
   On a row whose middle cell holds a button, `click --selector tr` **pressed Delete** and reported `hit: tr`. This happens
   in 0.4.0 today. Row entries would make it common, so it must be fixed before rows are listed.
3. **Covered elements take the places.** Build 1 keeps the previous screen mounted underneath. 40 of its controls are listed with
   `inViewport: true` although another layer covers them. They push 3 of the 17 rows past the cap. The same layering
   misleads the locators, which this plan does not change: with one screen open twice, `click --role button --name X` picks the covered copy and
   fails with `obscured`, although the same button is on top further down in the document.
4. **A virtual grid looks complete.** 17 or 18 of about 247 rows exist in the DOM. Nothing says that there are more.

## Two more defects on the same screens, with their own causes

**`atEnd` stays false at the bottom.** `scroll --to bottom` ended with 0 px left and said `atEnd: false`. `_at_end`
(`dom.py:1697`) requires the end of **both** axes. A grid that is also wider than its container never gets there. Local
reproduction: a 300x200 box with 2000x3000 content.

**A click that worked is reported as a plain `timeout`.** Selecting a row blocks the page's own main thread: 2.5 to 22 s, measured
with a `longtask` observer in the page, on a machine under heavy load (the same click on a local page: 10 ms). Chrome answers
`mouseReleased` only after that. The slowness is the page's, not ours. Our defect is the message: both events had been sent and
the row was selected, but the error does not say so. An agent repeats the click and acts twice.
Local reproduction: a handler that blocks for 6 s and `--timeout 3s`; the handler had run once.

## Not a defect

`click --role row --name …` finds nothing: Chrome computes no name for these rows.

## Decisions for the fix

1. Only an ancestor that is itself a control hides the clickables in it: the roles of `INTERACTIVE` without `gridcell` and `columnheader`,
   which are places that hold things.
2. A clickable table row is **one** entry, `role: generic-clickable`, `tag: tr` (or the tag of the `role=row` element), with its
   texts in `cells`. Its plain cells are not listed; controls inside it are, as before. `gridcell`s stay single entries. Cells that
   are clickable in a row that is not (no pointer, no listener) stay single entries too.
3. A click aimed at a row lands on a part of the row that is not a control, or fails. It never presses a nested control. `hover` and
   `scroll` are not affected.
4. Covered elements stay in the list, with `covered: true`, but come last when the list is capped.
5. A virtual grid adds a warning of kind `virtual-grid`, with the rows present, the approximate total and a selector to scroll with.
6. `atEnd` is about the axis that was scrolled.
7. A timeout after the mouse button was pressed carries `delivered: true` and says "check the page before you repeat it".
