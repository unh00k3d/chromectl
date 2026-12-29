---
name: chromectl
description: Drive a real Chrome browser from the shell over the DevTools Protocol — open pages, read them as Markdown, click and fill forms, capture network traffic, block or stub requests, audit performance/SEO/accessibility, and save logins. Use when a task needs a real browser: scraping a JS-rendered page, reproducing a UI bug, checking what a site actually sends, testing a login flow, or measuring Core Web Vitals. Requires the `chromectl` CLI on PATH.
---

# chromectl

One CLI over the Chrome DevTools Protocol. Everything below is the whole
interface — you never need `--help` per command.

## The three rules

1. **Add `--json` to every command.** Output becomes one JSON value on stdout.
   Failures become `{"ok": false, "error": {"kind": "...", "message": "..."}}` on
   stdout too, with a non-zero exit — so parsing stdout always yields a value.
   Branch on `error.kind`: <!-- ERROR-KINDS -->.
2. **Batch with `run`.** A sequence in one `run` shares one process and one
   connection, and the tab you `open` becomes the implicit target for later
   steps. Six steps in one `run --json` is one command, not six round trips.
3. **Start a browser first.** `chromectl start` (headless, port 9222, profile
   persists). Target another instance with `-i NAME` *before* the subcommand.
   For an Electron app: `chromectl start --app /path/to/app`, or
   `chromectl adopt PORT` to take over one that is already listening.

```bash
chromectl start --name work
chromectl -i work run --json \
  --step 'open https://site/login' \
  --step 'wait --selector #user' \
  --step 'fill-form --set #user=ada --set #pass=secret --submit #go' \
  --step 'wait --url /dashboard' \
  --step 'read'
```

`run --json` returns `{"ok", "steps", "failed", "results": [{step, cmd, ok, result|error}]}`.
Add `--keep-going` to continue past a failing step. In `fill`, `type`, `press`, `eval` and
`upload` steps every word is content once a tab is current; start with a tab id to aim elsewhere.

## Speed (transparent)

You always call **`chromectl`** — that never changes. The install ships it as a
tiny native front-end (alongside the Python CLI `chromectl-py`). To make it fast,
start a resident daemon once:

- **`chromectl daemon start`** — a resident process holding warm browser
  connections. `chromectl` then forwards each command to it over a socket
  instead of booting Python — ~5ms vs ~100ms per call.

It falls back to `chromectl-py` automatically when no daemon is up or a command
can't be routed, so `chromectl` is always safe to call.

If something about the installation seems wrong, `chromectl doctor --json` names each problem
and its `fix`. `setup`, `upgrade` and `uninstall` change the user's machine: run them only
when asked to.

## Reading the answers

- `open`/`goto`: `status` is the HTTP status, and a 404 is still `ok: true`. A network failure
  is `ok: false`, kind `navigation-failed`.
- `fill-form`: one failed field means `ok: false` and no submit.
- `fill` reads the field back: `actual`, `verified`, and kind `mismatch` when the field holds something else.
- `click`: `matched` (how many elements fitted), `hit` (the one used), `navigated`, `opened` (new tabs as
  `{id, url}`) and `dialog` (alerts it answered: dismissed unless you pass `--on-dialog accept`).
- `read`: `source` is `article`, `main`, `page` or `frame`, with a `hint` when it had to fall back to the whole page.
- `perf`: `null` means not measured, not 0.
- `snapshot`: check `truncated` (then `--max 0` or a `--role`/`--name` lookup) and `warnings`:
  a `canvas` needs `screenshot`; a `frame` listed there could not be read; a `virtual-grid` has more rows than
  the page holds, and its `message` has the `scroll` command to reach them.
  A clickable table row is one element with its `cells`. `covered: true`: something else lies over it.
- A `timeout` with `"delivered": true`: the click was sent and the page is still busy with it. Look at the page
  before you repeat it.
- Frames are included everywhere (locators, waits, `snapshot`, `text`, `read`, `links`, `extract`), also those of other sites:
  `hit.frame` and an element's `frame` name them, `--frame STR` (URL, name or id) restricts a command to them.

## Reading a page

Prefer these over `html` — they cost a fraction of the tokens:

- `read --json` → `{url, title, markdown, chars}`, article text only.
- `extract --json --field "title=h1" --field "prices=.price[]" --field "img=img@src"` →
  scrape to a JSON object. `[]` = all matches, `@attr` = an attribute.
- `links --json --external` → every link as `{text, href}`.
- `snapshot --json` → interactive elements with stable `ref` numbers, then act with
  `click --ref 3`. This is the cheap way to "see" a page; screenshots rarely are.
- `a11y --json` → the accessibility tree (roles + names), as a screen reader sees it.

## Acting on a page

Locate an element by **`--ref N`** (from `snapshot`), `--selector CSS` (` >>> ` steps into a
shadow root), `--text STR`, or `--role ROLE --name STR`; exact matches win over substrings, and
`--exact` allows nothing else. For what only a screenshot shows: `click --at X,Y`, in the
pixels of a plain `screenshot`. `click`/`fill`/`hover` auto-wait for the
element to be visible, enabled, stable and uncovered, then send real mouse/keyboard
events — no manual sleeps.

Also: `scroll --by 0,600`, `scroll --until-text "Order 4711"` (virtual lists, feeds), `dblclick`, `rightclick`,
`click --modifiers Shift`, `drag --text "Card A" --to-text "Done"` (it reports the gesture: check what the page made of it).

Make waiting explicit rather than sleeping: `wait --selector X`, `--text X`,
`--url X`, `--gone`, or `--network-idle`. Every `--timeout` accepts `5s` or `800ms`.

Key combinations: `press example Mod+A Backspace` (`Mod` is Cmd on macOS, Ctrl elsewhere).

## SPAs and custom widgets

React/MUI/Angular apps render after the load event and build their controls from ARIA
widgets and delegated handlers rather than native tags. The reliable loop:

1. **Wait for the app, not the load event:** `goto URL --wait networkidle`, or
   `goto URL --wait-for-text "Dashboard"` (or a separate `wait --text …`). A `hint` in the
   output means the page still looks unrendered.
2. **`snapshot`.** It reads the accessibility tree, so treeitems, options, checkboxes,
   switches and clickable divs show up with their state. A collapsed tree item reads
   `treeitem "Reports" [collapsed]`: click it to open it.
3. **Act by role or text**, which re-resolves on every call:
   `click --role treeitem --name "Reports"`, `click --text "Save"`. `--ref N` survives
   re-renders too, and fails with "run `snapshot` again" once its element is gone or renamed.
   For a menu tree: `expand --path "Admin > Workflow > Approvals"`.
4. **eval reads, never clicks.** A synthetic `el.click()` skips the mousedown/focus events
   that many widgets listen to; chromectl's `click` sends real mouse events.
   `eval` tolerates re-declared `const`/`let`, and `eval --file x.js` avoids shell quoting.

## Sessions and state

```bash
chromectl auth save session.json          # cookies + per-origin web storage
chromectl auth load session.json          # replay into a fresh instance
chromectl storage --json                  # localStorage (--session for sessionStorage)
chromectl storage --set token=abc --json
chromectl cookies --json                  # --set n=v, --delete NAME, --clear
```

`auth save` is the right way to reuse a login. Prefer it over `start --copy-profile`,
which clones the user's entire real Chrome profile.

## Network

- `capture URL --json` — full request/response transactions, Burp-style. `--har out.har`
  to open in DevTools. Filter with `--type xhr`.
  Redirect hops are separate records; `from` marks worker and frame requests; WebSockets carry `messages`.
- `goto --wait networkidle` with `networkIdle: false` names what is still running in `inflight`. A polling page
  never gets idle: wait for a text or selector there.
- `watch --json --max 5` — a bounded one-line-per-request tail. **Always pass `--max`**
  or it runs until interrupted.
- `intercept --block '*doubleclick*' --max 10` — block requests. Also
  `--stub 'api/user=fake.json'` to serve a fixed body, and `--header 'X-Test: 1'`.
- `console --json --max 5` — console messages and uncaught errors.

## Audits

`perf URL` (Core Web Vitals), `lighthouse URL --preset desktop` (needs
`npm i -g lighthouse`), `seo --json`, `a11y --json`.

## Looking less like automation (`--stealth` + `hook`)

Sites read automation/headless tells and change behaviour, which skews testing.

- `start --stealth` — launch flags only: `navigator.webdriver` off, no infobar, a real
  window size. Leaves the User-Agent honest (`HeadlessChrome` token stays).
- `hook stealth` — the JS layer, run before any page script in every frame. Guarded to
  only patch what's actually wrong (rewrites a software WebGL renderer, corrects the
  800×600 headless `screen`, forces `navigator.webdriver` off only if it reads `true`,
  fills legacy-headless gaps like `window.chrome`/plugins only when missing) and masks
  patched natives so they still report `[native code]`.
- `hook add --file p.js` / `--wrap fetch` — register your own before-page-scripts JS, or
  a recipe that logs API calls (tail with `console`). `hook list` / `hook remove ID` / `hook clear`.

Two homes, because the script rides a CDP connection:

- **`--daemon` (resident):** `chromectl --daemon hook stealth` — re-applied to every
  current and future tab (needs `daemon start`). A tab opened with a URL is reloaded once
  so its first load is covered too.
- **inside `run` (per-tab):** register on a tab you have, then navigate —
  `run --step 'open about:blank' --step 'hook stealth' --step 'goto URL'`. A one-shot `hook`
  outside a run is ephemeral (it warns).

Defeats common fingerprint checks, not a determined adversary — CDP has side-channels.

## Electron apps (Slack, Discord, VS Code, Obsidian, …)

An Electron app is Chromium, so everything above works against it once it is
listening — `read`, `eval`, `capture --attach`, `console`, `intercept`, `snapshot`,
`click`, `a11y`, `storage`, `cookies`.

```bash
chromectl start --app slack --name slack   # or: slack --remote-debugging-port=9222
chromectl adopt 9222 --name slack          #      then adopt it
chromectl -i slack list                    # windows are 'page' or 'webview' targets
chromectl -i slack read --json
```

Three differences from a browser:

- **No tab model.** `open` and `close` fail with kind `cdp`, carrying the app's own
  words ("Not supported"). There is nothing to open a tab *in*. Use `list` to find a
  window and `goto` to navigate one; use `--attach TARGET` for `perf` and `capture`,
  and pass `seo` a target instead of a URL.
- **It must not already be running.** A single-instance lock hands our flags to the
  first process and drops them. Quit the app fully, then start it.
- **`auth load` can partially apply** — cookies land, but an origin with no window
  open on it cannot get web storage. Check `skipped` in the payload; `ok` is false
  when it is non-empty.

`stop` refuses to kill an instance you adopted rather than started — it is somebody's
real, signed-in application. Use `--forget` to drop the record, `--force` to insist.

## Gotchas

- **Emulation reverts** when the connection closes. `emulate`/`resize` overrides only
  persist within one process — use `--shot` to capture in the same session, `--hold`
  to keep it open, or put the `emulate` in a `run`.
- **`run` steps are shlex-split.** Escaping quotes inside JS in a step is painful;
  run `eval` as its own command instead.
- **Put options after positionals**: `chromectl read example --json`, not `--json example`.
- **Downloads need arming**: `chromectl download --url URL --dir ./out` — headless
  Chrome otherwise discards them.
- Anyone who can reach the debug port has full control of that browser. Keep it on
  localhost.

## Commands

<!-- COMMANDS -->
