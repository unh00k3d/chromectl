# chromectl — agent reference

A single CLI that drives Chrome over the DevTools Protocol. **This file is the complete interface — you do not need to run `--help` per command.** Re-fetch the surface as data anytime: `chromectl cheat --json`.

## Is it installed and working?

```bash
chromectl doctor --json          # {ok, version, install, checks: [{name, status, detail, fix}]}; exit 1 when a check fails
chromectl doctor --browser       # also starts a throwaway browser and loads a page
chromectl setup --yes            # does what is missing: front-end, PATH, completion, skill, daemon
chromectl upgrade --check --json # {current, latest, update}; without --check it installs the latest release
chromectl uninstall --yes        # removes chromectl and what setup added; profiles stay unless --purge
```

`status` is `ok`, `off` (optional, not set up), `warn` or `fail`. `setup`, `upgrade` and `uninstall` change the user's
machine (shell startup file, `~/.claude/skills`, the installed package): run them only when asked to. Without a terminal
`setup` and `uninstall` need `--yes`. Steps for `setup --only` / `--skip`: `browser`, `front-end`, `path`, `completion`,
`skill`, `daemon`, `test`. None of these go through the daemon.

## Launch & manage Chrome instances

```bash
chromectl start                       # instance on 9222; profile persists at ~/.chromectl/profiles/chrome-9222
chromectl start --name work --auto-port   # a second instance on a free port, named 'work'
chromectl start --name work           # start 'work' again later -> SAME profile, logins persist
chromectl start --copy-profile        # launch with a COPY of your real profile (logins)
chromectl start --ephemeral           # throwaway /tmp profile (no persistence)
chromectl start --proxy user:pass@host:8080   # proxy (credentials handled for you)
chromectl start -- --lang=tr --window-size=1280,800   # any extra Chrome flags
chromectl start --app slack --name slack   # any Electron app (keeps ITS OWN profile/login)
chromectl adopt 9222 --name slack     # record a port someone else opened, so -i works
chromectl instances                   # list managed instances + up/down (--json, --prune)
chromectl stop work                   # stop by name/port; stop --all; stop work --purge (delete profile)
```

`--app PATH` launches any Electron-based application (a name on PATH or a path) with the
debug port open. We inject **only** `--remote-debugging-port` — never `--user-data-dir`,
because the point is to drive the user's real, signed-in app; pass `--profile`/`--ephemeral`
to opt into isolation. The app **must not already be running**: a single-instance lock hands
our flags to the first process and drops them, and `start` then fails with `launch-failed`
carrying the process's own output.

An Electron app has **no tab model**, so `open`/`close` fail with kind `cdp` and the app's own
message; use `list` + `goto`, `perf/capture --attach`, and give `seo` a target not a URL.
Windows may be `page` **or** `webview` targets. `stop` **refuses** to kill an instance you
adopted rather than started — `--forget` drops the record, `--force` insists.

Profiles **persist by default** per name — cookies/logins survive restarts. Target an instance with **`-i NAME`** (or `--port N`) before the subcommand:

```bash
chromectl -i work open https://site && chromectl -i work read --json
```

A headless window is 1440x900 unless you pass `-- --window-size=W,H` (or `--stealth`, 1920x1080).
In profiles it creates or copies, chromectl turns off Chrome's "this password was in a breach" dialog,
which would block all input to the tab. A directory of your own passed as `--profile` is left
as it is.

## Proxies and extra Chrome flags (`start` only)

```bash
chromectl start --proxy 10.0.0.1:8080                  # http proxy (scheme defaults to http)
chromectl start --proxy socks5://ada:secret@10.0.0.1:1080   # socks5 + credentials
chromectl start --proxy 10.0.0.1:8080 --proxy-auth 'ada:p@ss:word'  # creds kept out of the URL
chromectl start --proxy 10.0.0.1:8080 --proxy-bypass 'localhost,*.internal'
chromectl start --proxy-pac http://wpad/proxy.pac      # PAC file instead of --proxy
```

Chrome cannot take proxy credentials on the command line (it pops a login dialog, useless
headless), so when the proxy has a username/password chromectl runs a small local relay that
adds them upstream and points Chrome at that; `stop` shuts the relay down with the browser.
Credentials never appear in argv, and `instances` shows the password masked. Loopback is
exempt from the proxy by Chrome's own default — pass `--proxy-bypass '<-loopback>'` to send
127.0.0.1 traffic through it too.

Extra Chrome flags go after a bare `--`, or one at a time with `--chrome-arg`
(use `--chrome-arg=--flag` when the value starts with a dash). A flag you pass **overrides**
the same flag chromectl sets, so `-- --headless=old` or `-- --user-data-dir=/tmp/p` win:

```bash
chromectl start --name tr -- --lang=tr --disable-gpu --host-resolver-rules='MAP * 1.2.3.4'
chromectl start --chrome-arg=--disable-dev-shm-usage --chrome-arg=--window-size=640,480
```

## Prefer `run` for multi-step tasks

A sequence in one `run` executes in a single process over one persistent connection; state persists across steps and the tab you `open` becomes the implicit target for later steps. **Note:** step lines are shlex-split, so escape inner quotes in JS (e.g. `eval "localStorage.getItem('k')"` as a standalone command is easier than inside a step).

```bash
chromectl -i work run --step 'open https://site/login' \
  --step 'wait --selector #user' \
  --step 'fill-form --set #user=ada --set #pass=secret --submit #go' \
  --step 'wait --url /dashboard' --step 'read'
```

- A step may name another browser with its own `-i NAME` / `--port N`; each browser keeps its
  own current tab.
- With a current tab, the words after `fill`, `type`, `press`, `eval` and `upload` are all
  content: `type main page` types "main page". To aim such a step at another tab, start with
  its id (8 characters or more, from `list`). Titles and URLs select a tab in every other
  command, and in these before any tab is current.

Add `--json` to the `run` itself (not to the steps) to get every step's result back
as one array — see below.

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
   re-renders too, and fails with "run `snapshot` again" once its element is gone or has
   another name (a "Follow" button that now says "Unfollow"). The ref of a table row goes by the text
   of the row, so it also fails when a scrolled grid shows another record in its place.
   For a menu tree: `expand --path "Admin > Workflow > Approvals"`.
4. **eval reads, never clicks.** A synthetic `el.click()` skips the mousedown/focus events
   that many widgets listen to; chromectl's `click` sends real mouse events.
   `eval` tolerates re-declared `const`/`let`, and `eval --file x.js` avoids shell quoting.

## Choosing the right element

- **Order:** an exact match beats a match in another letter case, and that beats a substring;
  then visible before hidden; then document order. `--exact` (for `--text` and `--name`)
  accepts only exact matches.
- **`matched` and `hit`** are in the result of `click`, `fill` and `hover`: how many elements
  matched and which one was used, e.g. `"matched": 6, "hit": {"tag": "button", "name": "Add to cart"}`.
  More than one match is not an error, so look at `matched` when it matters which one.
- **Shadow roots** are searched by every locator. In a selector, ` >>> ` steps into one:
  `--selector 'sl-input >>> input'`. `snapshot` prints selectors in this form, and each one
  names exactly one element.
- **`--at X,Y`** (`click`, `hover`) acts on a point instead: the pixels of a plain
  `screenshot` (CSS pixels). Use it for a canvas, or for what you can only see. `hit` says what is there.
- `obscured by <div#modal>` in a timeout means that something covers the element: deal with that first.
- **A table row** (`tr`, `role=row`) is clicked where no button, link or field lies, so a click on the row never
  presses one of them. When there is no such place, it fails and says so: aim at the one you mean.
- **`"delivered": true`** next to a `timeout` error: the click was sent, and the page is still busy with it.
  Look at the page before you repeat it, or it happens twice.

## Frames

Frames need no special handling, also when they come from another site (payment fields, embedded editors, help systems):

- **Locators and waits** search the page first, then its frames in document order. `hit.frame` is the URL of the
  frame that had the element. `wait --gone` succeeds only when no frame shows it any more; with `--frame`, that frame
  must have been there when the wait began.
- **`snapshot`** lists the elements of frames after those of the page, with `frame` (URL) and `frameId`; `--ref N` works on them.
- **`--frame STR`** restricts a command to frames whose URL, name or id contains STR:
  `click example --text Pay --frame checkout`, `text example --frame help`, `scroll example --to bottom --frame terms`.
  No such frame is an error that lists the ones there are.
- **`text`** adds each frame under a line `--- frame: URL ---` (and `frames: [{url, chars}]` in JSON); `links` and `extract`
  add theirs after the page's; `read` appends larger frames, or shows the frame alone (`source: "frame"`) when the page itself is
  only a shell around it.
- Hidden and tiny frames (tracking) are left out. A frame whose process does not answer is named: by `text` (`error`),
  `read` (`hint`), `snapshot` (`warnings`) and a failing `wait --gone`.
- `eval`, `html`, `seo` and `a11y` look at the page only. For a frame from another site, pass its `frameId` as the target:
  `eval FRAMEID "document.title"`.

## Scrolling, dragging and other mouse actions

```bash
chromectl scroll example --by 0,600                      # real wheel events; negative values go up/left
chromectl scroll example --selector '.grid' --to bottom  # inside a scrollable element
chromectl scroll example --until-text "Order 4711"       # virtual lists and feeds: until it shows or the end
chromectl dblclick example --text "Q3 total"             # e.g. to edit a grid cell
chromectl rightclick example --selector '.row'           # a page's own context menu (then click its item)
chromectl click example --text "Row 5" --modifiers Shift # Shift, Ctrl, Alt, Meta, Mod
chromectl drag example --text "Card A" --to-text "Done"  # also --to X,Y, --by DX,DY, --to-selector, --to-ref
```

- `scroll` returns what it `scrolled`, the new `position` and `atEnd`. `scrolled: {x: 0, y: 0}` means nothing moved.
  `atEnd` is about the way down, or to the right for `--by DX,0` and for a box that only scrolls sideways.
- `drag` works for pointer-based widgets (sortable lists, sliders, canvas) and for native HTML5 drag and drop:
  `native` says which one the page used. It reports the gesture, not what the page made of it, so check the result.
- `expand` opens each level the way the widget wants it (`via`: its arrow, the row or the keyboard), waits for
  children that load late, and leaves an open branch alone.

## Typing

- **`fill` checks what it did.** The result has `verified: true` and `actual`. When the field
  ends up with something else (`maxlength`, an input mask, letters in a number field, an
  invalid date), it fails with kind `mismatch` and gives `expected` and `actual`.
  `verified: false` means the field could not be read back. Dates, times and colours are set in
  their value format (`2026-12-28`), a `<select>` by its label or value, and a code editor
  (Monaco) is replaced as a whole.
- **`type`** needs an editable element with the focus, or `--selector`; otherwise it fails with
  `bad-args` and names what has the focus. `focused` says where the text went.
- **`press`** takes combinations: `press example Mod+A Backspace`, `Shift+Tab`, `Ctrl+Shift+P`. `Mod` is
  Cmd on macOS and Ctrl elsewhere.

## Dialogs, new tabs and navigation

- A JavaScript dialog never blocks a command. By default it is dismissed (`beforeunload` is
  accepted) and reported: `"dialog": [{"type": "confirm", "message": "Delete?", "action": "dismissed"}]`.
  To say yes: `click … --on-dialog accept`, and `--dialog-text "Ada"` for a prompt. On `run`, these
  options apply to every step. (`eval` reports dialogs on stderr, since its output is the value.)
- `click` says whether the page itself (not a frame in it) `navigated`, and lists the tabs it `opened` as `{id, url}`: go on with that id.
- A tab blocked by a dialog that opened while nothing was attached fails with `timeout` and the way
  out: `goto URL` or `reload` recover it.

## Looking less like automation (`--stealth` + `hook`)

Sites read a handful of signals to tell they're talking to an automated/headless
browser and change behaviour accordingly, which skews testing. Two layers address it:

```bash
chromectl start --name real --stealth        # launch flags: navigator.webdriver off,
                                              # no infobar, real window size (not 800x600)
chromectl --daemon hook stealth               # the JS layer, resident across every tab
```

`start --stealth` sets launch flags only (`--disable-blink-features=AutomationControlled`,
a real `--window-size`). It leaves the User-Agent **honest** — the `HeadlessChrome`
token stays (and `navigator.userAgentData` is already clean). `hook stealth` adds the
JS layer, a script that runs **before any page script, in every frame**. It follows two
rules learned from probing real Chrome: **only patch what is actually wrong** (each fix
is guarded — modern Chrome already ships real plugins/`window.chrome`/languages, so those
are left alone rather than replaced with a detectable fake), and **keep patched natives
looking native** (a `toString` mask, so an overridden `getParameter` still reports
`[native code]`). Concretely it rewrites the SwiftShader WebGL renderer to a plausible
GPU (only when software rendering is detected), corrects the 800×600 headless `screen`
to match the window, forces `navigator.webdriver` off only if it actually reads `true`,
and fills the legacy-headless gaps (`window.chrome`, plugins, languages, the
`permissions.query` mismatch) only when present.

`hook` is that primitive for general use too — register arbitrary JS, or a built-in
recipe that logs API calls (tail them with `chromectl console`):

```bash
chromectl --daemon hook add --file patch.js   # your own before-page-scripts hook
chromectl --daemon hook add --wrap fetch       # log every fetch() call to the console
chromectl --daemon hook list                   # what's registered; hook remove ID / hook clear
```

There are two homes, because `addScriptToEvaluateOnNewDocument` lives on the CDP
connection:

- **`--daemon` (resident):** kept in a registry and re-applied to every current and
  future tab via browser-level auto-attach — survives navigations and new tabs.
  Needs `chromectl daemon start`. Hooks belong to the instance they were added for (`-i`), and
  are applied again when that browser is restarted on the same port.
- **inside `run` (per-tab, no daemon):** applied to one tab for the life of the run.
  Because it only affects a tab's *next* document, register it on a tab you already
  have, then navigate — `run --step 'open about:blank' --step 'hook stealth' --step 'goto URL'`.
  A one-shot `hook` outside a run is ephemeral (it warns).

This defeats common fingerprint checks, not a determined adversary — CDP attachment
itself still has side-channels.

## Conventions (apply everywhere)

- **instance**: `-i NAME` / `--port N` selects which browser. `chromectl instances` lists them. Profiles persist per name.
- **`--timeout`** limits the whole command. It keeps each command's unit (see the table's help: `goto`, `reload`
  and `replay` take seconds, the others milliseconds), and every one accepts `5s` or `800ms`.
- **target** (a tab): id-prefix, url/title substring, `browser`, or empty = first page. In `run`, omit to use the current tab. Prefer `list --json` + id-prefix.
- **`--json`** works on **every** command → one plain, pipeable JSON value on stdout (errors included). See below.
- Put **options after positionals**. Locate elements (click/fill/hover/scroll/drag/wait…) by `--selector`, `--text`, `--role`+`--name`, or `--ref N` (from last `snapshot`).
- **Emulation** (`emulate`/`resize`) reverts on exit — use `--shot`, `--hold`, or an `emulate` step in a `run`.
- Non-zero exit on failure. `lighthouse` needs `npm i -g lighthouse`.
- **instance kinds**: `instances --json` carries `kind` (`chrome`/`app`) and `managed`
  (did chromectl start it). `stop` refuses an unmanaged instance without `--force`.
- **Streaming commands need `--max N`**: `watch`, `console`, `intercept` otherwise run until Ctrl-C.


## Machine-readable output (`--json`)

**Every command takes `--json`.** Output becomes one JSON value on stdout. So do
failures: `{"ok": false, "error": {"kind": "...", "message": "..."}}`, still with a
non-zero exit — so parsing stdout always yields a value instead of an empty string.

Branch on `error.kind`: `bad-args`, `no-instance`, `no-target`, `not-found`, `exists`, `timeout`, `js-exception`, `no-snapshot`, `no-history`, `no-storage`, `close-failed`, `navigation-failed`, `launch-failed`, `missing-dep`, `tool-failed`, `mismatch`, `connection`, `cdp`.

`run --json` returns the whole batch at once — every step runs in its own `--json`
mode and its result is captured:

```json
{"ok": false, "steps": 3, "failed": 1,
 "results": [{"step": 1, "cmd": "open …", "ok": true, "result": {"id": "…", "url": "…"}},
             {"step": 2, "cmd": "wait …", "ok": false,
              "error": {"kind": "timeout", "message": "timeout waiting for selector '#x'"}}]}
```

`watch`, `console` and `intercept` stream until interrupted — **always pass `--max N`**
(seconds) so they terminate, and they return one array at the end under `--json`.

## Reading the answers

- **Network idle** means that nothing was in flight for 500 ms. WebSockets, EventSources and answers whose body
  the page never reads do not count. `wait --network-idle` knows about requests that an earlier command started
  (a click in one process, the wait in the next). A page that polls never gets idle: `goto --wait networkidle` then says
  `networkIdle: false` and names the requests in `inflight`; `wait` fails with `timeout` and names them too.
  Wait for a text or selector on such a page.
- **`open` / `goto`** report `status` (the HTTP status, also while the page is still loading) and `loaded`. A 404 or a 500 is a
  page that loaded: `ok: true` with that `status`. DNS, TLS and connection failures are
  `ok: false`, kind `navigation-failed`, and `open` then leaves no tab behind.
- **`fill-form`** reports each field. One failed field makes the whole call `ok: false` with
  a non-zero exit, and the form is **not** submitted. In `--set sel=value` the split is at
  the first `=` outside brackets and quotes, so `--set 'input[name=q]=hi'` works.
- **`snapshot`** has `total` and `truncated`: it lists 200 elements by default, those in view
  first; `--max 0` lists all. `warnings` names what it cannot read: a large `canvas` (use
  `screenshot`), a `frame` it could not attach to, or a `virtual-grid`: a grid that keeps only the rows
  around its scroll position in the page (`rows` of about `approxTotal`). Its `message` has the command to
  reach another row. A clickable table row is one element, with the texts of its `cells`.
  `covered: true` means that something else lies over the element, such as a dialog; these come last.
- **`auth load`** has `origins` (restored), `tabs` and, when something could not be restored,
  `ok: false` with the origins it skipped. A tab is left open for an origin that has
  sessionStorage, because that storage lives and dies with its tab.
- **`read`** has `source`: `article`, `main`, `page` or `frame`. It falls back to the whole page, with a `hint`,
  when picking the main content would have dropped most of it. `text`, `links`, `extract`, `read`,
  `html` and `seo` include open shadow roots (`html` writes them as `<template shadowrootmode>`).
- **`screenshot`** is in CSS pixels, so its coordinates fit `--at`; `--full` takes very tall pages whole and
  reports `width` and `height`.
- **`perf`** gives `null` and the rating `not-measured` for a metric that was not observed, never 0. Without
  `--reload`, `perf --attach` reads what Chrome still has buffered, and `note` says so.
- **`replay`** decodes gzip and deflate; `adjusted_headers` lists the request headers it had to change,
  and `--diff`/`--vs` compare text as text and say in `diff` when a body is binary.
- A **background tab** can be driven like any other. While a command is attached the page
  believes it is visible and focused; when the command ends it sees `hidden`/`blur` again.

## Sessions: reuse a login without cloning a profile

```bash
chromectl auth save session.json          # cookies (browser-wide) + per-origin web storage
chromectl auth load session.json          # replay into any instance, incl. a fresh --ephemeral one
chromectl storage --json                  # localStorage; --session for sessionStorage
chromectl storage --set token=abc --get token --remove token --clear
chromectl cookies --set 'sid=abc' --delete sid --clear --json
```

`auth save` writes mode-600 and is a live login — treat the file like a password.
Prefer it over `start --copy-profile`, which clones the user's entire real profile.

## Changing traffic, not just reading it

`capture` reads; `intercept` rewrites:

```bash
chromectl intercept --block '*doubleclick*' --block '*analytics*' --max 10
chromectl intercept --stub '*/api/user=fixtures/user.json' --status 200 --max 10
chromectl intercept --header 'X-Test: 1' --max 10
```

**What `capture` and `watch` list.** Every hop of a redirect is its own record (`redirectURL`), with the headers
that were really sent, cookies included. Requests of workers and of frames from other sites have `from: "worker"` or
`"iframe"`. A WebSocket has `messages: {sent, received}`, an EventSource the number of `events`; neither keeps
`capture --quiet` from ending. A request that never got an answer is listed without a `status`. When a page
`fetch`es something and never reads the body, Chrome keeps no body: the record then has a `note` instead.

Downloads need arming — headless Chrome discards them otherwise:

```bash
chromectl download --url https://site/report.pdf --dir ./out --wait 30 --json
```

## Replaying requests (for authorized testing)

`replay` re-sends a request — captured here or imported from Burp/curl/HAR —
optionally tampered, so you can probe one target you're allowed to test:

```bash
chromectl replay --burp req.txt                     # raw HTTP/1.1 file (Burp "Copy to file"); - reads stdin
chromectl replay --curl req.sh                       # a "Copy as cURL" command
chromectl replay --har cap.har --index 3             # an entry from any HAR (incl. `capture --har`)
chromectl replay --burp req.txt --set-header 'X-Role: admin' --method PUT   # tamper before sending
```

Two engines. **`raw`** (default without `--attach`) sends out-of-band with full
header control and does not follow redirects, so you see the 3xx — true
Burp-Repeater semantics. **`fetch`** (default with `--attach`) runs the request
inside a live tab via `fetch()`, carrying that tab's real session; the browser
strips forbidden headers (`Cookie`, `Host`, `Origin`, …) and can't read a
redirect, both of which `replay` reports rather than hiding.

Swap identities to test access control (raw engine). `--as` sends with cookies
from an `auth save` file; `--vs` sends a second time as another identity and
diffs the two responses — an identical body across identities is a
broken-access-control (IDOR/BOLA) signal:

```bash
chromectl replay --burp req.txt --as alice.json                 # send as one user
chromectl replay --burp req.txt --as alice.json --vs bob.json   # diff two users
chromectl replay --har cap.har --diff                           # diff replay vs the stored response
```

## Teaching another agent this CLI

```bash
chromectl skill install          # → ~/.claude/skills/chromectl/SKILL.md
chromectl skill install --dir .  # → ./chromectl/SKILL.md, for any agent harness
chromectl skill print            # stdout
```

The skill's command table is generated from the parser at install time, so it can
never drift from the real surface.

## Daemon (warm connections for many calls)

```bash
chromectl daemon start                 # resident process holding warm CDP connections
chromectl daemon status --json         # up? version, pooled connections, uptime
chromectl --daemon eval t "1+1"        # route ONE command through it (or CHROMECTL_DAEMON=1)
chromectl daemon stop
```

`chromectl --version` is the installed version of chromectl; the `version` command is about the browser.
A daemon keeps the code it was started with: when `daemon status` says `outdated: true`, restart it.

The daemon runs the same command dispatch as the CLI over one long-lived
process, keeping the connection pool warm between requests. **It is not a
speed-up for one-shot shell calls** — a `chromectl …` invocation still boots
Python (~100ms) before it can even talk to the daemon, so `--daemon` there is
marginally *slower*. The win is for a **resident client** that connects once and
issues many commands: it pays the Python boot exactly once, and each command is
then ~1ms vs ~100ms cold (~80× faster). Drive it from Python with the persistent
stream:

```python
from chromectl.daemon import Client
with Client() as c:                       # one connection, many commands
    c.call(["open", "https://target"])
    c.call(["replay", "--burp", "req.txt", "--as", "a.json", "--json"])
```

Streaming/interactive and process-management commands (`watch`, `console`,
`intercept`, `capture`, `dialog`, `repl`, `run`, `start`, `stop`, `download`,
`heapsnapshot`) always run locally, never through the daemon. The socket is a
user-only Unix socket at `~/.chromectl/daemon.sock` speaking
one-JSON-object-per-line — the same seam an agent holds open to drive Chrome as
a live stream.

Commands from several clients run at the same time. On the same tab they run one after the other, and the waiting
counts against the command's `--timeout`.

### Capture buffer + `replay --last`

The daemon can hold an always-on tap on a target's traffic — a bounded ring
buffer — so you can replay recent requests without having armed a capture first
(these commands need `--daemon` and only work inside the daemon):

```bash
chromectl --daemon buffer start example        # tap the 'example' tab's network
chromectl --daemon buffer list                 # recent requests, numbered
chromectl --daemon buffer subscribe            # LIVE stream of requests as they happen
chromectl --daemon buffer subscribe --backlog 20 --max 30   # last 20 then live, for 30s
chromectl --daemon replay --last               # replay the most recent request
chromectl --daemon replay --last 3 --as b.json # 3rd-most-recent, as another identity
chromectl --daemon buffer stop
```

There is one buffer per tab, and several can run at once. `buffer list`, `buffer stop` and `replay --last` take a tab;
without one they use the buffer started last in the addressed instance (`-i`). When the tab is closed the buffer
stays readable, and `state` says `closed`.

Records hold the full request (method/url/headers/body) — enough to replay and
tamper — but not response bodies, so memory stays bounded by the ring size.
`buffer subscribe` prints each request live (as a parseable line); with `--json`
it collects for `--max` seconds and returns one array. For a truly real-time
agent, hold the stream open in Python and react per request:

```python
from chromectl.daemon import subscribe, Client
with Client() as c:
    for ev in subscribe():                      # yields events as they happen
        tx = ev.get("tx")
        if tx and "/api/" in tx["url"]:
            c.call(["replay", "--last", "--as", "b.json", "--json"])
```

### Fast invocation (two distinct binaries, set up by default)

The install ships two commands. **`chromectl-py`** is the Python CLI.
**`chromectl`** is a tiny native front-end that forwards your command to a
running daemon over its socket — ~5ms vs ~100ms of Python boot — and falls back
to `chromectl-py` automatically when no daemon is up or the command can't be
routed (`watch`, `capture`, `start`, `buffer subscribe`, …). Distinct names mean
no PATH shadowing and no risk of the front-end exec'ing itself.

`install.sh` and `chromectl setup` install it from the release. A `pipx install` from git builds
it when a Go toolchain is present. Then type `chromectl`, and start a daemon to make it fast:

```bash
chromectl daemon start                 # start the daemon so `chromectl` routes to it
chromectl -i work eval t "1+1"         # ~5ms; falls back to chromectl-py if the daemon is down
```

With only `chromectl-py` installed (the wheel, or a source build without Go), add the front-end
yourself:

```bash
chromectl-py client install            # download the release binary → ~/.chromectl/bin/chromectl
chromectl-py client install --build    # or build from source (needs `go` and a source checkout)
chromectl-py client install --from dist/cx/   # or from a local build dir / file
```

Then put `~/.chromectl/bin` **first** on PATH so `chromectl` resolves to it.
Release downloads are verified against the SHA256SUMS.

## All commands

| command | usage | what |
|---|---|---|
| `list (ls)` | `--json` | list open targets (tabs) |
| `start` | `FLAG... --json --port PORT --host HOST --name NAME --auto-port --profile PROFILE --ephemeral --headful --stealth --binary BINARY --app PATH --wait SECONDS --copy-profile --from-profile PATH --proxy URL --proxy-auth USER:PASS --proxy-bypass LIST --proxy-pac URL --chrome-arg FLAG` | launch a browser (headless by default) or any Electron app |
| `instances (ps)` | `--json --prune` | list managed Chrome instances and their status |
| `adopt` | `[PORT] --json --name NAME --force` | record an already-running browser/app on a debug port so -i NAME works |
| `stop` | `[which] --json --all --purge --forget --force` | stop a managed instance (by name/port) or --all |
| `version` | `--json` | browser + protocol version |
| `cheat (commands)` | `--json` | print the entire command surface in one call (agent-friendly) |
| `open` | `<url> --json` | open a new tab at URL |
| `close` | `<target> --json` | close a tab |
| `goto (nav)` | `[target] <url> --json --timeout TIMEOUT --wait {load,domcontentloaded,networkidle,none} --wait-for-text STR --wait-for-selector CSS --on-dialog {accept,dismiss} --dialog-text TEXT` | navigate a tab to URL |
| `eval (js)` | `[target] js... --json --file PATH --on-dialog {accept,dismiss} --dialog-text TEXT` | run JavaScript in a tab |
| `html` | `[target] --json --out OUT --max MAX` | dump a tab's HTML |
| `text` | `[target] --json --frame SUBSTRING` | dump a tab's visible text |
| `cookies` | `[target] --json --set NAME=VALUE --delete NAME --clear --url URL --domain DOMAIN` | list, set, delete or clear cookies |
| `screenshot (shot)` | `[target] --json --out OUT --full` | capture a screenshot |
| `pdf` | `[target] --json --out OUT` | print a tab to PDF |
| `read` | `[target] --json --out OUT --max MAX --frame SUBSTRING` | extract main content as clean Markdown |
| `extract` | `[target] --json --field name=sel --frame SUBSTRING` | scrape fields to JSON: --field name=selector[@attr][] |
| `links` | `[target] --json --frame SUBSTRING --internal --external` | list page links (text + href) |
| `wait` | `[target] --json --selector SELECTOR --text TEXT --url URL --network-idle --gone --frame SUBSTRING --timeout TIMEOUT --on-dialog {accept,dismiss} --dialog-text TEXT` | wait for a selector/text/url/network-idle |
| `fill-form` | `<target> --json --frame SUBSTRING --set sel=value --submit SELECTOR --enter --timeout TIMEOUT --on-dialog {accept,dismiss} --dialog-text TEXT` | fill multiple fields, optionally submit |
| `perf` | `[url] --json --attach TARGET --reload --wait WAIT --out OUT` | measure Core Web Vitals (+ optional trace) |
| `lighthouse (lh)` | `<url> --json --categories CATEGORIES --preset {desktop,mobile} --out OUT` | run a Lighthouse audit (needs `npm i -g lighthouse`) |
| `snapshot (snap)` | `[target] --json --out OUT --no-save --max MAX --frame SUBSTRING` | list interactive elements; saves refs |
| `expand` | `[target] --json --path "A > B > C" --frame SUBSTRING --timeout TIMEOUT --on-dialog {accept,dismiss} --dialog-text TEXT` | open a tree/menu by names, level by level: --path "A > B > C" |
| `click` | `[target] --json --ref REF --selector SELECTOR --text TEXT --role ROLE --name NAME --exact --frame SUBSTRING --at X,Y --timeout TIMEOUT --modifiers LIST --on-dialog {accept,dismiss} --dialog-text TEXT` | click an element (auto-waits until actionable) |
| `dblclick` | `[target] --json --ref REF --selector SELECTOR --text TEXT --role ROLE --name NAME --exact --frame SUBSTRING --at X,Y --timeout TIMEOUT --modifiers LIST --on-dialog {accept,dismiss} --dialog-text TEXT` | double-click an element (two full press/release pairs) |
| `rightclick` | `[target] --json --ref REF --selector SELECTOR --text TEXT --role ROLE --name NAME --exact --frame SUBSTRING --at X,Y --timeout TIMEOUT --modifiers LIST --on-dialog {accept,dismiss} --dialog-text TEXT` | right-click an element (fires contextmenu) |
| `scroll` | `[target] --json --ref REF --selector SELECTOR --text TEXT --role ROLE --name NAME --exact --frame SUBSTRING --timeout TIMEOUT --by DX,DY --to {top,bottom} --into --until-text TEXT --on-dialog {accept,dismiss} --dialog-text TEXT` | scroll the page or an element with real wheel events |
| `drag` | `[target] --json --ref REF --selector SELECTOR --text TEXT --role ROLE --name NAME --exact --frame SUBSTRING --at X,Y --timeout TIMEOUT --to X,Y --by DX,DY --to-ref TO_REF --to-selector TO_SELECTOR --to-text TO_TEXT --to-role TO_ROLE --to-name TO_NAME --to-exact --steps STEPS --on-dialog {accept,dismiss} --dialog-text TEXT` | drag from a locator/--at to a locator/--to/--by (pointer or native HTML5) |
| `fill` | `<target> value... --json --ref REF --selector SELECTOR --text TEXT --role ROLE --name NAME --exact --frame SUBSTRING --timeout TIMEOUT --enter --on-dialog {accept,dismiss} --dialog-text TEXT` | fill an input, textarea, contenteditable or select |
| `hover` | `[target] --json --ref REF --selector SELECTOR --text TEXT --role ROLE --name NAME --exact --frame SUBSTRING --at X,Y --timeout TIMEOUT --on-dialog {accept,dismiss} --dialog-text TEXT` | hover an element |
| `emulate` | `[target] --json --width WIDTH --height HEIGHT --scale SCALE --mobile --geo LAT,LON --throttle {offline,slow-3g,fast-3g,4g,none} --color {light,dark} --ua UA --shot PATH --hold --clear` | device/geo/network/color-scheme/UA emulation |
| `resize` | `[target] <width> <height> --json --scale SCALE --mobile --shot PATH --hold` | set viewport size (device metrics) |
| `press` | `<target> keys... --json --selector SELECTOR --frame SUBSTRING --on-dialog {accept,dismiss} --dialog-text TEXT` | press key(s): Enter, Tab, ArrowDown, a, … |
| `type` | `<target> text... --json --selector SELECTOR --frame SUBSTRING --enter --on-dialog {accept,dismiss} --dialog-text TEXT` | type text into the focused (or --selector) element |
| `upload` | `<target> files... --json --selector SELECTOR --frame SUBSTRING` | set files on a file <input> |
| `dialog` | `[target] --json --accept --dismiss --text TEXT --max MAX` | auto-accept/dismiss JS dialogs (holds session) |
| `heapsnapshot (heap)` | `[target] --json --out OUT` | capture a V8 heap snapshot |
| `run` | `[file] --json --step CMD --target TARGET --keep-going --on-dialog {accept,dismiss} --dialog-text TEXT` | run a sequence of steps in one process (script/batch) |
| `back` | `[target] --json` | go back in history |
| `forward` | `[target] --json` | go forward in history |
| `reload` | `[target] --json --hard --timeout TIMEOUT --on-dialog {accept,dismiss} --dialog-text TEXT` | reload a tab |
| `storage` | `[target] --json --session --get KEY --set KEY=VALUE --remove KEY --clear` | read/write localStorage or sessionStorage |
| `auth` | `<{save,load}> <file> --json --origin URL --keep-tabs` | save/load a login (cookies + per-origin web storage) |
| `a11y (ax)` | `[target] --json --all --max MAX` | dump the accessibility tree (roles + names) |
| `intercept` | `[target] --json --block PATTERN --stub PATTERN=FILE --header 'Name: value' --status STATUS --content-type CONTENT_TYPE --max MAX` | block, stub or rewrite requests (holds session) |
| `download` | `[target] --json --dir DIR --url URL --wait WAIT --all` | arm downloads to a directory and wait |
| `skill` | `[{print,install}] --json --dir DIR --force` | print or install the agent skill for this CLI |
| `raw (cmd)` | `[target] <method> [params] --json` | send a raw CDP command |
| `repl` | `[target]` | interactive CDP prompt for a target |
| `proto` | `[query] --json` | look up protocol domains/commands/events |
| `watch` | `[target] --json --max MAX` | live-tail network requests of a tab |
| `console (logs)` | `[target] --json --max MAX` | tail console messages + JS errors |
| `seo` | `[target] --json` | on-page SEO audit of a tab or URL |
| `capture` | `[url] --json --attach TARGET --reload --type TYPE --print PRINT --out OUT --har HAR --no-bodies --bodycap BODYCAP --max MAX --quiet QUIET` | Burp-style full request/response capture |
| `replay` | `[target] --json --burp FILE --curl FILE --har FILE --last N --index INDEX --scheme {http,https} --method METHOD --url URL --set-header 'Name: value' --remove-header NAME --body BODY --body-file FILE --as SESSION.json --vs SESSION.json --diff --engine {auto,raw,fetch} --attach TARGET --timeout TIMEOUT --out FILE --bodycap BODYCAP` | re-send a captured/imported request (Burp/curl/HAR), tampered, through the live session or out-of-band |
| `daemon` | `[{start,stop,status}] --json --foreground` | run a resident process holding warm CDP connections |
| `buffer` | `[{start,stop,list,subscribe}] [target] --json --maxlen MAXLEN --backlog BACKLOG --max MAX` | daemon-resident tap on live network traffic: start/stop/list, subscribe to a live stream, feed replay --last (needs --daemon) |
| `hook` | `[{add,stealth,list,remove,clear}] [target] --json --source JS --file PATH --wrap NAME --id ID` | run JS before any page script (stealth patches / API hooks); resident across tabs with --daemon |
| `client` | `[{install,status,uninstall}] --json --from PATH --build` | install the fast Go front-end (installs as `chromectl`, daemon-backed) |
| `setup` | `--json --yes --only {browser,front-end,path,completion,skill,daemon,test} --skip {browser,front-end,path,completion,skill,daemon,test}` | setup wizard: browser, fast front-end, PATH, completion, agent skill, daemon, and a test page |
| `doctor` | `--json --browser` | check the installation and say how to fix what is wrong |
| `completion` | `[{bash,zsh,fish}] --json` | print the tab completion script for a shell |
| `upgrade` | `--json --check --to X.Y.Z` | install the latest release over this one |
| `uninstall` | `--json --yes --purge` | remove chromectl and what setup added; profiles stay without --purge |
