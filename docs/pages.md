# Reading and using pages

## Which tab

A command takes the tab as its first argument: a part of its title or URL (`github`), the first characters of its
id from `list`, or nothing for the first tab. In a [`run`](scripting.md#batches), the tab you opened is the
default. Options come after the target: `chromectl read github --json`.

## Read

```bash
chromectl read example                       # the main content as Markdown
chromectl text example                       # all visible text
chromectl links example --external
chromectl extract example --field "title=h1" --field "prices=.price[]" --field "img=img@src"
chromectl html example --out page.html
chromectl screenshot example --full --out page.png
chromectl pdf example --out page.pdf
chromectl a11y example                       # the page as a screen reader sees it
chromectl eval example "document.title"      # any JavaScript
```

In `extract`, `[]` means all matches and `@attr` an attribute. `eval --file script.js` saves you the quoting.

`read` picks out the article. When that would lose most of the page, it returns the whole page and says so in a
`hint`.

## Find an element

`snapshot` lists what can be clicked or filled. Then name the element in one of these ways:

| way | example |
|---|---|
| number from `snapshot` | `--ref 3` |
| visible text | `--text "Add to cart"` |
| role and name | `--role button --name "Sign in"` |
| CSS selector | `--selector "#email"` |
| a point on a plain `screenshot` | `--at 640,400` |

- An exact match wins over a part of the text, and a visible element over a hidden one. `--exact` accepts exact matches
  only.
- The result says how many matched (`matched`) and which one was used (`hit`).
- A number stays valid while the page changes. When its element is gone or has another name, the command fails and asks
  for a new `snapshot`.
- `snapshot` lists 200 elements at most, those in view first. `--max 0` lists all.

**Shadow roots** are searched as well. In a selector, ` >>> ` steps into one:
`--selector "sl-input >>> input"`.

**Frames** are searched after the page itself, also those from other sites. `--frame checkout` looks only in frames
whose URL, name or id contains "checkout".

## Act

```bash
chromectl click example --text "Save"
chromectl click example --text "Row 5" --modifiers Shift
chromectl dblclick example --text "Q3 total"
chromectl rightclick example --selector ".row"
chromectl hover example --selector ".menu"
chromectl fill example "ada@example.com" --selector "#email" --enter
chromectl type example "hello" --selector "#search"
chromectl press example Mod+A Backspace                   # Mod: Cmd on macOS, Ctrl elsewhere
chromectl upload example ./photo.png --selector "#file"
chromectl drag example --text "Card A" --to-text "Done"
chromectl expand example --path "Admin > Workflow > Approvals"
chromectl scroll example --by 0,600
chromectl scroll example --until-text "Order 4711"        # long lists that load as you scroll
```

These commands wait until the element exists, is visible, enabled, not moving and not covered. Then they send real
mouse and keyboard events. That is why they work where a `click()` in JavaScript does not.

`fill` reads the field afterwards and fails with `mismatch` when it holds something else, for example because of a
length limit. A click on a table row never presses a button inside the row.

A **timeout with `"delivered": true`** means the click was sent and the page is still busy. Look at the page before you
repeat it, or it happens twice.

## Wait

```bash
chromectl wait example --selector "#results" --timeout 8s
chromectl wait example --text "Done"
chromectl wait example --url "/checkout"
chromectl wait example --selector ".spinner" --gone
chromectl wait example --network-idle
```

Single-page apps draw themselves after the page has loaded. Wait for the app, not for the load event:

```bash
chromectl goto example https://app.example/ --wait networkidle
chromectl goto example https://app.example/ --wait-for-text "Dashboard"
```

A page that polls its server is never idle. Wait for a text there.

## Dialogs and new tabs

`alert`, `confirm` and `prompt` never block a command. They are dismissed and reported in the result. To say yes:

```bash
chromectl click example --text Delete --on-dialog accept
chromectl click example --text Rename --on-dialog accept --dialog-text "Ada"
```

`click` also reports the tabs it opened, as `opened`, and whether the page `navigated`.

## Devices, places and slow networks

```bash
chromectl resize example 390 844 --mobile --shot phone.png
chromectl emulate example --color dark --shot dark.png
chromectl emulate example --geo 48.85,2.35 --throttle slow-3g --hold
```

These settings belong to the connection and end with the command. Take the screenshot in the same command with
`--shot`, keep the connection open with `--hold`, or make it a step of a `run`.

## Measure

```bash
chromectl perf https://example.com                         # Core Web Vitals
chromectl perf https://example.com --out trace.json        # and a trace for DevTools
chromectl lighthouse https://example.com --preset desktop  # needs: npm i -g lighthouse
chromectl seo https://example.com
chromectl console example --max 10                         # messages and errors, for 10 seconds
chromectl heapsnapshot example --out heap.heapsnapshot
```

`perf` says `not-measured` for a value it did not see, never 0.
