# Lane 8 report: partial navigation, CSP, traffic commands, execution modes

Chrome 159, repo HEAD e4dcac4, macOS. Fixture: `out/8/fx/server.py` (port 8880, every request logged to `fx/server.log`, used as the oracle).
JSON sweep: `out/8/sweep.txt`. Load was 500-950 from 12:55 to 13:16; every timeout, hang and latency finding below was re-run at load 7-25 after 13:23
unless marked UNCONFIRMED. The timeouts that appear in `sweep.txt` rows `read out` to `type` are load artefacts, not findings.
`cause` is confirmed by reading unless marked guess.

## Findings

### L8-1 `intercept` stalls the page and lets blocked requests through — silent-wrong, critical
- Where: local fixture /par, /frame. Any page with 2 or more overlapping requests.
- Command: `cx 8 intercept TAB --block '*api/item*' --max 5 --json` while the page fires 20 fetches.
- Output: `ok:true, counts:{"block":1}, count:1`. Page result: 1 error, 19 succeeded. All 19 matched the pattern.
- With no matching rule: n=1 finishes in 7 ms; n=2 5773 ms; n=6 5782 ms; n=50 5843 ms. Control without intercept 55 ms for 50.
- Expected: all 20 blocked, unmatched traffic flows. Check: page counters and the server log.
- Repro: 2/2 before the overload, 4/4 calm (n=2, 6, 50, block leak); a two-iframe page showed the same leak once.
- Cause: `CDP.call` (cli.py:370-388) moves events it is not waiting for into `c.buf`; the loop in `cmd_intercept` (cli.py:3975) reads only `c.q`. Paused requests are never answered; `Fetch.disable` on exit releases them unfiltered.
- Misleads: agent believes trackers were blocked or stubs served, or blames the site for hanging.
- Fix: drain `c.buf` in the loop, or answer with `c.send`.

### L8-2 `close` always reports failure although the tab closes — loud-failure, high
- `cx 8 close TAB --json` -> `ok:false, kind close-failed, "Expecting value: line 1 column 1 (char 0)"`, rc 1. The tab is gone from /json/list.
- Repro: 3/3, again in the sweep and inside `run`, where it aborts the remaining steps.
- Cause: Chrome answers `Target is closing` as plain text; `_http` passes it to `json.loads` (cli.py:190), `_close_target` (293) treats the exception as failure.
- Fix: do not parse the close response as JSON.

### L8-3 Redirected requests vanish from `capture`, `--har`, `watch`, `buffer` — silent-wrong, high
- Form POST /login -> 303 -> GET /welcome. Server log has both. capture shows only `GET /welcome 200`; the POST, its body, the 303 and its Set-Cookie are absent.
- Repro: capture 2/2, URL capture of /r 1/1, watch 1/1, buffer 2/2.
- Cause: redirects reuse `requestId`; `rec(rid)["req"] = ...` overwrites (cmd_capture `handle`), `redirectResponse` is ignored; same in cmd_watch and daemon `_capture_loop`.
- Misleads: the login request, the one most worth replaying, looks as if it never happened.
- Fix: on `redirectResponse`, close the old record and start a new one.

### L8-4 Inside `run`, `eval EXPR` runs in the wrong tab — silent-wrong, high
- `run --target A --step 'eval location.href' --step 'eval "" location.href'` with another tab first in the list: step 1 returns the other tab's URL, step 2 returns A. Both ok.
- Repro 2/2. Right after `open` it usually works, because the new tab is first in the list.
- Cause: `cmd_run` injects the current tab only if `target` is empty (cli.py:2440); at that point the lone positional sits in `target`, and `cmd_eval` shifts it later (1315), leaving "" = first page.
- Fix: do the shift at parse time.

### L8-5 `-i NAME` / `--port N` inside a `run` step is ignored — silent-wrong, high
- `run --step '-i nosuch version'` -> ok:true from the default browser. One-shot gives no-instance. Repro 2/2 (`-i`), `--port` 1/1.
- Cause: `sa.host, sa.port = a.host, a.port` (cli.py:2438) and `sa.instance` is never read.
- Misleads: a step meant for a test instance acts on another browser.
- Fix: resolve the step's own instance, or reject it.

### L8-6 Resident hooks go to the wrong browser and die silently — silent-wrong, high
- With a hook already active on instance 1, `-i two --daemon hook add ...` returns ok, sessions:2. Instance two is not hooked; the script runs in instance 1. Repro 2/2.
- After the browser restarts, `hook list` says running:true, `hook add` returns ok, nothing is applied. Repro 2/2. The buffer has the same flaw: running:true after its tab closed or browser restarted (1/1 each).
- Also: hooks do not reach cross-origin iframes, though AGENTS.md says "in every frame" (1/1), and `open URL` with a hook active loads the page twice (14/14).
- Cause: one global `_HOOK_ATTACH`; `_hook_ensure_attached` returns early if set (daemon.py:481) and it is not cleared when the attach loop ends. `_CAPTURE` likewise (260).
- Fix: key by host:port, clear on loop exit.

### L8-7 `replay --body` keeps the old Content-Length — silent-wrong, high
- Source has `Content-Length: 9`; `--body '{"id":1,"role":"admin","x":true}'` (32 bytes): server received 9 bytes, `{"id":1,"`. Output ok:true, body_bytes 32.
- Shorter body: the server waits for the missing bytes. Repro: Burp 1/1, curl 1/1, short 1/1.
- Cause: `_send_raw` adds the header only if missing (cli.py:3261); `_apply_mutations` leaves the old one.
- Misleads: a tampered request looks sent and rejected. Fix: recompute unless the user set it explicitly.

### L8-8 `replay` mangles or misreads data in four more ways — silent-wrong, medium
- Compressed replies are not decoded: `body_preview` is binary noise and `--diff` is always "different" (local gzip 1/1, httpbin brotli 1/1). cmd `_send_raw`, 3238.
- CRLF in bodies becomes LF, which breaks multipart (1/1). `_parse_raw_http`, 3079.
- Several Set-Cookie headers collapse to the last (1/1). 3266.
- A non-UTF-8 body gives a UnicodeDecodeError traceback (1/1). `_read_source`.

### L8-9 `replay` loses identity without saying so — silent-wrong, medium
- `replay --last` on a cookie-protected endpoint: original 200, replay 401; the buffer stores no Cookie because it ignores `requestWillBeSentExtraInfo`. Repro 2/2.
- fetch engine: User-Agent, Sec-Fetch-Site, Sec-CH-UA and Proxy-X were changed or dropped, `dropped_headers` listed only Cookie and Host (1/1). The docs say drops are reported. `_FETCH_FORBIDDEN`, 3055.
- `replay TAB --burp f` without `--attach` uses the raw engine and ignores the tab (1/1).

### L8-10 `perf --attach` without `--reload` reports all zeros as "good" — silent-wrong, high
- LCP 0ms good, CLS 0.000 good, FCP 0ms good, TTFB 0ms good. Repro 2/2.
- Cause: the collector is registered for the next document only; missing values fall back to 0 (cmd_perf).
- CLS is a plain sum, not the largest session window: 0.644 reported, 0.322 by a PerformanceObserver using the official rule (1886). LCP, FCP and TTFB agree with the observer (84 v 88 ms).
- Fix: install the buffered observers directly and print n/a when a metric is missing.

### L8-11 `wait --network-idle` cannot see requests already in flight — silent-wrong, high
- Page with a 4 s fetch: after `goto`, `wait --network-idle` returns ok in 1.0 s while the page still says "loading". Repro 4/4 (2 calm).
- `goto --wait networkidle` is correct. The "looks unrendered" hint recommends the broken form.
- Cause: `NetworkTracker` counts only requests that start after it attaches (dom.py, class NetworkTracker). Fix: say so, or also require DOM/resource quiet.

### L8-12 Failed navigation is reported as success — silent-wrong, high (H11 confirmed)
- `open` on a DNS error, refused port, or HTTP 500: ok:true, rc 0, no error or status field, url shown as requested (2/2 each). `open notaurl`: ok:true on about:blank after 10 s (3/3).
- `goto` on a DNS error or refused port: ok:true, rc 0, with `error: net::ERR_...` (1/1 each). HTTP 500 gives no signal at all.
- A load that times out is ok:true, loaded:false.
- Fix: ok:false on errorText, and return the HTTP status.

### L8-13 `goto --timeout` does not bound the wait for the first byte — silent-wrong, medium
- `goto TAB /slow?ms=9000 --timeout 2` returned after 9.4 s, 2/2 calm. Cause: `Page.navigate` blocks with its own 30 s limit (1212).

### L8-14 Clicks on Turbo or client-routed pages return before the content changes — silent-wrong, medium
- github.com repo -> Issues in `run`: title still the old page right after click 3/3, and after `wait --url /issues` 1/3.
- Local fixture that renders 1.5 s after pushState: `click`, `wait --url`, `text` returned the old content 2/2; same for `back` then `text` (1/1).
- turbo.hotwired.dev was fast enough to read correctly. No field says a soft navigation is pending. Workaround: `wait --text` with text unique to the new page.

### L8-15 `--role --name` picks the first substring match, and a new tab gives no signal — silent-wrong, high (H9, H5 confirmed)
- astro.build: `click --role link --name Themes` clicked "Upstart theme by GetAstroThemes View Theme", which opened in a new tab. Output: ok:true, clicked "role=link name='Themes'", url unchanged. Repro 2/2. An exact visible "Themes" link exists; `--exact` finds it.
- Cause: `by_role` returns the first boxed hit (dom.py:345-350); `expand` already prefers exact names.
- Fix: prefer exact, report the matched name and count, report new targets.

### L8-16 `intercept` limits not disclosed — silent-wrong, medium
- Page controlled by a service worker: matching request not intercepted, count 0 (2/2).
- Cross-origin stub: logged as "stub" but the page gets a CORS failure, since only content-type is sent (2/2).
- `intercept` blocks its step and is removed when it ends, so a `run` cannot stub and then act (1/1).

### L8-17 `capture` and `watch` omit whole classes of traffic without saying so — silent-wrong, medium
- Missing: WebSocket handshake and frames, SSE events, requests from workers and from cross-origin iframes (2/2 for frame, WebSocket and worker; SSE 1/1). Binary POST bodies are absent with no marker (1/1).
- HAR: startedDateTime is a number instead of an ISO date, httpVersion is always HTTP/2 (even for HTTP/1.1), time is 0. Import into DevTools not tested.

### L8-18 Daemon: one slow command blocks every client — loud-failure, high
- Tab A busy for 10 s: a daemon eval on tab B took 8.1-8.2 s, the same eval one-shot 0.4-0.5 s. 2/2 calm.
- Any daemon command over 30 s ends in a Python TimeoutError traceback, empty stdout, rc 1; it keeps running in the daemon. `wait --timeout 34000`: 2/2 (1 calm).
- `--daemon emulate --hold` never releases the lock; every later command times out until `daemon stop`. 2/2 (1 calm).
- Cause: `_DISPATCH_LOCK` (daemon.py:662), `_dial(timeout=30)` (69), `emulate` missing from NON_ROUTABLE.

### L8-19 Daemon resolves files and stdin on its own side — silent-wrong, medium
- `--daemon screenshot --out shot.png` from another directory writes into the daemon's cwd, ok:true. `html --out` reports only "page.html". Relative `--file` / `--burp` fail; `--burp -` reads an empty stdin. 1/1 each.
- By reading only: the default port comes from the daemon's environment, not the caller's CDP_PORT.

### L8-20 Daemon emulation persists, and `--clear` leaves the user agent — silent-wrong, medium
- Docs say emulation reverts on exit; via the daemon it stays, and one-shot clients see it too. After `--clear` the UA was still FOO. 2/2. One-shot reverts as documented, but its JSON does not say so.

### L8-21 `--daemon hook stealth` with no daemon returns ok:true and does nothing — silent-wrong, medium
- Silent local fallback; the only clue is `ephemeral: true`. 1/1 for stealth and 1/1 for add.

### L8-22 `start` races — silent-wrong, medium
- Two parallel starts on one port: both ok:true, one registered, the other browser an orphan `stop` cannot see. 2/2.
- In the second run the registry also lost the unrelated `chrome-9780` entry, so `stop --all` returned ok with an empty list while that browser kept running. 1/2.
- Four parallel starts on distinct ports: no loss, 6/6 rounds.
- Cause: load, modify, save without a lock, and a non-atomic write that a reader sees as empty -> [] (583-594). The exact interleaving is a guess.

### L8-23 `--json` contract violations — loud-failure, high
Docs: every command takes `--json`, stdout always parses.
| case | result |
|---|---|
| `seo --json` with a value over ~80 columns | invalid JSON, rich wraps inside strings (2/2); `raw` output too (3474, 2505) |
| `capture --attach --json` | "attached to ..." line before the JSON (3/3) (2912) |
| `start --proxy u:p@... --json` | "proxy ..." line before the JSON (2/2) |
| `emulate --clear --json` | plain text (1520) |
| `skill print --json` | Markdown |
| perf, lighthouse, raw, proto, dialog | reject `--json`: rc 2, empty stdout |
| any usage error | rc 2, empty stdout |
| `extract --field 'x=['`, `emulate --geo abc`, `auth load` of a non-JSON file | traceback, empty stdout; the daemon too for the first two |
| `open` of an attachment | traceback once, otherwise kind connection "Connection to remote host was lost" (3/3 fail) |
| `run --keep-going` with a bad `extract` or `proto Nope` | whole batch lost, empty stdout |
- rc 0 with failure inside: `fill-form` with a missing field (no `ok` key), `download` with nothing, `hook remove` of an unknown id, `daemon stop` when down.
- `read --json --out F` never writes F (2/2).
- `cookies --set` for another domain: rc 0, `[]`, cookie not set, no error.
- Kinds: a wedged page is `connection` one-shot, `timeout` in `run`, a traceback via the daemon; a bad `--out` path is `connection`; `run` can emit `value`, which is not in the documented list.
- Shapes: `cookies` returns a list, but an object for `--clear`; `links`, `list` and `eval` return bare values; `read` has no `ok`.

### L8-24 Smaller items — low
- `run` step `fill --selector '#u' hello world` parses "hello" as the tab: loud no-target (1/1). `press Tab Enter` likewise.
- `list` and `open` show HTML-escaped titles (`&lt;/&gt; htmx`), so matching a tab by that title fails (1/1).
- The "looks unrendered" hint appears on a fully rendered GitHub repo page, triggered by a decorative progress bar (2/2).
- `read` on astro.build returned 95 of 5686 characters with no warning (1/1).
- `seo` counts `alt=""` as missing alt, shows "?" for JSON-LD `@graph`, and audits Chrome's error page when DNS fails (1/1 each).
- `console` prints objects as "Object" and "Array(2)", with no timestamp.

## UNCONFIRMED
- 5 of 8 parallel daemon evals timed out under heavy load; 0/20 at 5 parallel, calm.
- One `--ref` action hit a half-written snapshot file under load (1/16 hovers at 8 parallel); 0/50 calm. The write is not atomic, so it is possible.
- One newly opened tab missed the hook (load unknown); 14/14 fine afterwards.

## Site x core command
| site | open | goto (load / idle / text) | snapshot | read | text | links | click role | click ref | back | shot |
|---|---|---|---|---|---|---|---|---|---|---|
| github.com | ok | ok, false hint | ok 109 | partial: README only | ok | ok 140 | partial: stale after | fail: hidden skip link chosen by my script | ok | ok |
| turbo.hotwired.dev | ok | ok | ok 24 | ok | ok | ok 29 | ok | fail: same skip-link choice | ok | ok |
| htmx.org | ok, title escaped | ok | ok 51 | ok | ok | ok 41 | ok | ok | ok | ok |
| astro.build | ok | ok | ok 96 | partial: 95 chars | ok | ok 103 | wrong element | ok | n-a | ok |
| squoosh.app (PWA) | ok | ok | ok 9 | ok | ok | ok 2 | effect not checked | n-a | n-a | ok |
| countries.trevorblades.com | site rejects a plain page load (HTTP 400 to curl); open still ok:true | ok:true + ERR_ABORTED | empty | empty | empty | 0 | n-a | n-a | n-a | fail |
Screenshots were saved but not visually inspected. `fill` was checked on htmx click-to-edit (saved value shown) and on the strict-CSP fixture. `--text` clicks were checked on fixtures only.

## Works well
- Strict CSP and Trusted Types: eval, click, fill and `hook` all work.
- `goto --wait networkidle` with SSE and WebSocket pages; `download`; `dialog` with three alerts in a row; `reload`; `console` replays earlier messages and exceptions and includes worker logs.
- `hook` in `run` and resident on one browser, same-origin frames and popups; `hook stealth` values; `heapsnapshot`; `auth save` mode 600.
- GraphQL-style JSON POST bodies in capture and HAR; an HTTP/2 HAR entry replayed identically on httpbin.
- 5 parallel calls on several tabs or the same tab: no cross-talk. The daemon reconnects for plain commands after a browser restart.

## Hypotheses
- H5: click gives no new-tab signal, confirmed. Click with an unhandled dialog not tested. H6: SSE and WebSocket settle; long-poll and 300 ms polling never do (networkIdle:false, ok:true).
- H9, H11 confirmed. H2 partly: OOPIF traffic and hooks are missed. H1, H3, H4, H7, H8, H10 not targeted.
- Refuted: download, dialog and reload losing events to `c.buf`; registry loss with parallel starts on distinct ports; `expand` hanging (load artefact).

## Not covered
lighthouse (not installed), `--auto-port` (it scans from 9222, next to the user's browsers), Electron, `repl`, HTTP/3, `replay --as/--vs`, `auth load` round trip, one-shot v daemon latency beyond 3 samples (both 0.3-0.4 s), geolocation and offline effects, HAR import into DevTools or Burp.
