# Lane 6: end-to-end flows on test-automation sites
Chrome 159.0.8154.113, headless=new, repo HEAD 3818303. Every finding tagged [calm] was run at 1-min load 4-25.
Anything only seen during the 12:55-13:16 overload is marked "seen under load, unconfirmed".
Scripts: out/6/py/*.py, raw logs: out/6/py/*.txt. Fixtures: out/6/fix/ (serve with `python3 -I fix/serve.py`, port 8860), out/6/repro_auth/.
File:line refs are chromectl/cli.py unless stated. "read" = cause confirmed by reading; "guess" = not proven.

## Findings, ranked

### L6-1 Every click/hover/key is silently dropped after Chrome's "password found in a breach" modal
silent-wrong | critical | saucedemo (React) | [calm]
- Command: log in as problem_user / secret_sauce with fill-form, then `click T --selector .title --json`
- Output: `{"ok": true, "clicked": "selector '.title'", ...}` rc 0. Page-side mousedown/mouseup/click listeners: 0 events, every time. `hover` ok:true but `:hover` false; `press Tab` ok:true but focus does not move. A reload of the tab does not clear it. Another tab still works.
- Expected: an error, or no modal at all.
- Repro: every problem_user login without the pref (11 of 11 sessions, 7 instances), error_user 6 of 6 (in one of these the first click landed, then all were lost). standard_user unaffected in these tests.
- Cause proven by controlled change: a profile with `profile.password_manager_leak_detection=false` delivers all clicks for the same 3 users (1 trial, 9 of 9 clicks). No effect: `--disable-features=PasswordLeakDetection`, `--incognito`, `--enable-automation`, or prefs credentials_enable_service + password_manager_enabled = false. The modal itself was not seen (CDP screenshots do not include browser UI), so "modal" is inferred from the pref.
- Code: _launch_flags 750-778 sets no such preference; dom.click (dom.py:476) and cmd_click (2313) never check that input arrived.
- Misled: agent believes it added to cart / checked out. Any test account with a common password can trigger it. localhost did not trigger it (4 logins), so there is no local repro.
- Workaround: `eval "el.click()"`, or start with `--profile DIR` whose Default/Preferences has the pref.
- Fix: write that pref into profiles chromectl creates; optionally verify input delivery.

### L6-2 fill-form splits --set at the first "=", so `input[name=x]=v` writes a wrong value into a wrong field, ok:true
silent-wrong | critical | local fix/two.html | 2/2 [calm]
- `fill-form T --set "input[name=username]=bob" --set "input[name=password]=pw" --submit "button[name=go]"`
- Output: both fields ok:true, submitted:true. Real state: username = `password]=pw`, password empty, form submitted.
- Cause (read): 1843 `split("=",1)` gives selector `input[name`, which CSS auto-closes to a valid selector for the first named input.
- Misled: password text can end up in the visible username field and be sent. Only visible clue is `"selector": "input[name"`.
- Fix: split at the first "=" outside [] and quotes.

### L6-3 Any JS dialog wedges the tab; the documented tool cannot recover it
loud-failure (misleading) | critical | the local fixture and demoblaze | click 2/2, others at least 1x calm [calm]
| trigger | result |
|---|---|
| click -> alert | 40s, rc 1, kind `connection`, "Input.dispatchMouseEvent timed out after 30s" (2/2) |
| eval "alert(1)" | 30s, same kind |
| goto to a page that alerts while loading | 50s, **ok:true, loaded:false**, dialog not mentioned |
| open of such a page | 30s error **without the tab id**; the tab stays open, wedged |
| goto on a beforeunload page after input | 35s, "Page.navigate timed out", navigation blocked |
| dialog opened later (demoblaze "Add to cart", setTimeout) | click returns ok:true; the NEXT command hangs 30s |
- Afterwards eval/read/goto/reload/wait on that tab each take 30-35s and fail; snapshot 60s (seen once); `wait --timeout 2000` takes 35s. Other tabs are fine (tested with a same-origin and a cross-origin tab).
- `auth save` for the whole browser fails (30s) while any one http(s) tab is wedged (1x; per-tab CDP call at _auth_save 3774, only UserError caught).
- Recovery: `dialog T --accept` afterwards hangs in Page.enable, 30s (2/2). `raw T Page.handleJavaScriptDialog` says "No dialog is showing" (2/2). **Works, undocumented:** `raw T Page.navigate '{"url":...}'` (4/4) or closing the tab.
- **Working recipe:** start `dialog T --accept [--text X] --max N` in the background BEFORE the action. Alert, confirm, prompt, beforeunload, eval confirm() and the demoblaze alert all answered correctly.
- Limits of the recipe: needs a second process; cannot work inside `run` (steps are serial, the dialog step ends before the click step, 1x under load; follows from the code); one answer for all dialogs; `dialog` has no --json (rc 2, usage text), against "every command takes --json" (parser 4602).
- Cause (read): CDP.call (370) ignores Page.javascriptDialogOpening; Page is not enabled for click/eval, so nobody owns the dialog.
- Fix: enable Page on each session, and on dialogOpening return a `dialog` result/error with type and message plus a flag to accept/dismiss.

### L6-4 In `run`, `eval EXPR` ignores the run's tab and executes in whichever tab is first
silent-wrong | high | any | 2/2 + popup case 1/1 [calm]
- `run --target A --step "eval location.pathname" --step text` : eval answers from tab B, text from tab A. Same after `open X` + click that opens a popup: evals then run in the popup while click/text stay on X.
- Cause (read): parser puts the lone positional into `target`, so 2439 sees a non-empty target and does not inject the current tab; 1315 then moves it to js and sets target "" = first target (426).
- Same family (required-target commands), [calm] 1-2x: `press Tab Enter` pressed only Enter; `fill --selector #a hello world` and `type --selector #a foo bar` treat word 1 as the target. If word 1 matches a tab title/url the action goes to THAT tab (seen: `fill --selector #a dlg2 hello` acted on tab dlg2).
- Workaround: give an id in every step, quote multi-word values.
- Fix: resolve the implicit target before parsing positionals.

### L6-5 `auth load` writes storage before the page has loaded, and exits 0 when it fails
loud in JSON, silent by exit code | high | https sites 5/5, local 3/3 slow, 2/2 OK when fast [calm]
- Minimal repro: `python3 -I repro_auth/server.py 1.5`, then in a fresh instance `auth load repro_auth/storage.json --json`
- Output: `{"ok": false, "origins": [], "skipped": [{... "SecurityError: Failed to read the 'localStorage' property"}]}`, **rc 0**. With `server.py 0` it succeeds, so it is a race with page load.
- Real sites: with saved state for saucedemo + the-internet, the-internet was skipped 5/5.
- Once out of the slow runs localStorage had in fact been written although it was reported as skipped (partial write; not explained).
- Inside `run --json` the failed load gives step ok:true, run ok:true, failed:0, rc 0; the later steps run logged out.
- Cause (read): 3838 calls new_target without wait_load=True, then setItem at once on the initial blank document; 3866 only emits ok:false.
- Workaround (1/1): `open` the origin first, then `auth load`.
- Fix: wait_load=True and non-zero exit on skipped.

### L6-6 `auth load` drops things without saying so
silent-wrong | high | [calm]
- sessionStorage: reported as restored, but written to a temporary tab that is then closed; a new tab sees null (4/4). Survives only if a tab on the origin was already open (that tab only), or with --keep-tabs (from the code, not tested).
- IndexedDB: never saved, no warning (1/1). Firebase-style logins would be lost (inference).
- httpOnly cookies and session cookies restored correctly; confirmed server-side.

### L6-7 One bad cookie aborts the whole `auth load`
loud-failure | medium | 2/2 [calm] | repro_auth/partitioned.json
- `{"kind":"cdp","message":"Invalid cookie fields"}` rc 1; no cookies and no storage restored; the cookie is not named.
- Correction to my first guess: partitioning is NOT the cause. Removing partitionKey still fails; removing sourceScheme works. Trigger = Secure cookie with sourceScheme NonSecure, i.e. a Secure cookie set on http://localhost, saved by chromectl itself. A partitioned https cookie did not abort the load (whether it was usable afterwards was not checked).
- Cause (read): 3822 sends the Storage.getCookies output back unfiltered in one call.
- Fix: drop sourceScheme/sourcePort, and on error fall back to cookie by cookie.

### L6-8 Clicks that open a tab, navigate late or start a download give no signal
poor-ergonomics | high | the-internet /windows, local form.html | 3x [calm]
- target=_blank and window.open: click returns ok:true and the OLD url, nothing about a new target. A navigation starting 50ms later to a slow page also reports the old url (2325; fixed 0.15s sleep).
- Worse: the newest tab becomes the first target, so commands without a target silently move to the popup (1x [calm]).
- Discovery: diff `list --json` before/after; it has no opener field. Targeting by title/url substring works, but takes the first match without saying others matched.
- Fix: listen for Target.targetCreated during the click, return `opened: [{id,url}]` and `navigated`.

### L6-9 `close` always fails
silent-wrong inverse (success reported as failure) | high | 14/14, not timing related
- `{"kind":"close-failed","message":"...Expecting value: line 1 column 1"}` rc 1, yet the tab is closed. Stops a `run` at the close step without --keep-going.
- Cause (read): 192 json.loads on Chrome's plain text "Target is closing".

### L6-10 --text takes the first substring match; --exact is ignored with --text
silent-wrong | high | the-internet 1x, local fix/lad.html 2/2
- the-internet home: `--text Dropdown` opened /custom_dropdown although a "Dropdown" link exists. dynamic_controls: `--text Remove` hit the heading "Remove/add". Local: `--text Save --exact` clicked "Save as draft". `--role button --name Save` also picks "Save as draft"; there --exact works.
- Cause (read): dom.py:88 `pick`; by_text has no exact argument, _locate drops it.

### L6-11 fill reports ok without reading back (H1)
silent-wrong | high | local form.html, 1-2x [calm]
- date "05/06/2026" -> "" ; number "abc" -> "" ; maxlength=3 "abcdef" -> "abc"; all ok:true echoing the requested value. A date in ISO form through fill-form was also submitted empty. Cause: dom.py fill() (insertText at 503).

### L6-12 fill-form exits 0 and still submits when fields fail
silent-wrong | high | 3x [calm]
- Failed fields are only `ok:false` inside `fields`: no top-level ok, no reason, rc 0; the submit click happens anyway. `run` counts the step as ok.
- Semantics: select by value or label OK; multi-select sets one; checkbox, radio, range, readonly not supported (`fill` gives a good error, fill-form hides it).

### L6-13 goto/open report ok:true on failed loads (H11)
silent-wrong | high | [calm], about 10 cases
- DNS error, unsafe port, 401 without credentials, blocked page, 204, scheme-less url: goto ok:true rc 0 with an extra `error` string, `loaded:true` for error pages, and a hint "page looks unrendered (SPA?)". open gives no error at all, even for a hang (10s) or a DNS error. HTTP 404/500 status is never shown. Cause: 1226, _await_load 233.

### L6-14 Timeout units differ and --timeout is not a real limit
docs + silent-wrong | medium | [calm]
- ms: click, fill, hover, wait, fill-form, expand. Seconds: goto, reload, replay, download --wait, all --max. Eval has no timeout option (fixed 30s).
- `wait --timeout 10` gives up after 10 ms; `goto --timeout 1500` means 25 minutes. No warning either way.
- Single CDP calls block for up to 30s regardless (`wait --timeout 2000` took 35s on a wedged tab).

### L6-15 error.kind is unreliable
poor-ergonomics | medium | [calm]
- CDP timeouts are `connection` with "is Chrome running?" instead of `cdp`/`timeout`, because TimeoutError is an OSError and 4859 comes before 4862. The same error inside `run` is `timeout`.
- Unwritable --out: `connection` standalone, `filenotfound` in `run` (undocumented kind). Element never found: `timeout`, not `not-found`. Unknown key: `cdp`. `eval window`: `cdp` "Object reference chain is too long".
- Usage errors with --json: rc 2, EMPTY stdout, usage text on stderr, against the promise that stdout always holds JSON.

### L6-16 `run` scripting: quoting crash
loud-failure | medium | 1x [calm]
- A step with an unbalanced quote (`eval it's`) crashes with a traceback, empty stdout, --keep-going ignored, results of earlier steps lost. Cause (read): shlex.split at 2416 is outside the try.
- Unquoted JS quotes are stripped (`querySelector('#a')` becomes `querySelector(#a)`); documented, but the error is a bare SyntaxError.
- A step counts as ok whenever nothing is raised, so download ok:false, auth load ok:false, goto net error and fill-form failures all pass (2453 region).
- Good: --json shape is as documented, stops at first failure with rc 1, --keep-going works for normal errors.

### L6-17 Download recipe does not work in `run`; exit code wrong
missing-capability | medium | 1x each order [calm]
- `download --url` works (2/2). Click-triggered download works only with `download` running in a second process first (http, blob and data URLs: 5/5 on fix/blob.html and form.html).
- In `run`, both step orders return ok:false inside a step marked ok; one file was left in the folder under its GUID, unreported.
- `download` with nothing completed: ok:false but rc 0 (4088). A click that starts a download says nothing.
- Existing files of the same name are overwritten silently (1x).
- Unverified: where un-armed downloads go. I had no permission to look in ~/Downloads, so files from my tests (click.bin, b.txt, g.bin) may be there.

### L6-18 upload: small gaps
silent-wrong | low | 1x [calm]
- Two files into a single-file input: ok:true listing both, only the first is set. Hidden inputs work, the-internet upload end to end works. A native file chooser click neither hangs nor is reported; `upload` takes only --selector (no ref/text/role).

### L6-19 Key input gaps (H4)
silent-wrong / missing | medium | local keys.html 2/2
- `type` and `fill` fire no keydown/keypress/keyup. `press a` has keyCode 0 and empty code (the-internet key_presses shows a blank result). `press Space` sends key "" instead of " ". No chords (Shift+Tab, Control+a) or F-keys. Cause: _press_key 1481, cmd_type 1606.
- No right-click, double-click, drag or slider set. Right-click via `raw Input.dispatchMouseEvent` works (1x); slider via `press ArrowRight` works. The-internet drag columns and context-menu box do not appear in snapshot.

### L6-20 Frames (H2)
missing-capability | high | the-internet | 1x each, under load, but deterministic by code
- nested_frames: snapshot 0 elements, text "", read returns the <noframes> text "Frames are not rendering.", hint blames an SPA. TinyMCE iframe: item listed, acting on it gives a clear error whose advice (open the frame url) cannot work for srcdoc/blank editors. Only `eval window[0][1]...` reaches the content.

### L6-21 Visually hidden checkbox/switch cannot be clicked by selector or role (H3)
loud-failure | medium | local traps.html 2/2 [calm]
- "obscured by <body>/<span>". Clicking the label by text works. demoqa radio by role works.

### L6-22 `read` loses main content silently
silent-wrong | medium | 1x each
- the-internet home and shadowdom: empty markdown; saucedemo inventory: 1 product of 6; demoblaze home: hidden video-player dialog text instead of products; fix/tab.html: both tables gone; the-internet tables: header row blank. No hint. Cause: readability heuristics in cmd_read 1776.

### L6-23 extract: documented field syntax is wrong
docs + silent-wrong | low | 2x [calm]
- Documented `selector[@attr][]`: `a@href[]` gives null, `a[@href][]` gives a traceback. What works: `a[]@href`. Cause: _parse_field 1746-1755.

### Seen under load, unconfirmed
- "not stable (moving)" timeouts on static buttons; click/fill exceeding --timeout by 20-70s.
- entry_ad modal: `click --text Close` obscured by div.underlay (1x).
- demoqa alerts: button obscured by the footer after scrolling, 10s timeout (1x, at calm load, not repeated).

## Site x core command
| site | open | goto net-idle | wait-for-text | snapshot | read | text | links | click role | click text | click ref | fill | back | screenshot |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| the-internet | ok | ok | ok | partial (frames, drag) | partial | partial (frames) | ok | ok | partial (first match) | ok | ok | ok | n-a |
| saucedemo | ok | ok | ok | ok | partial | ok | partial (buttons, 0 on login) | fail after L6-1 | fail after L6-1 | n-a | ok | ok | ok |
| demoqa | ok | ok | ok | ok | partial (footer only) | ok | ok | ok | ok | n-a | ok | ok | ok |
| demoblaze | ok | partial (networkIdle:false, 1x) | ok | ok | fail | ok | ok | ok | ok, then wedge | n-a | n-a | ok | ok |
| uitestingplayground | fail, reported ok | fail, reported ok | n-a | n-a | n-a | n-a | n-a | n-a | n-a | n-a | n-a | n-a | n-a |
Screenshots: files were written; I did not open them to check content.

## Works well
- saucedemo standard_user: login, sort, cart, checkout, order confirmed, with documented commands only.
- Auto-wait: disabled for 2.5-5s, delayed, animated, nested-scroll and nbsp buttons all clicked correctly; covered buttons refused with a precise reason.
- goto with credentials in the URL: basic and digest both work. Without credentials: clean 401, no hang.
- Upload; armed downloads incl. blob and data URLs; hover menus; select by label; back/forward; infinite scroll with press End; shadow DOM in text/wait/extract as slotted on the-internet; server-side check of restored cookies.
- Target errors, bad selector and missing snapshot messages are clear.

## Hypotheses
Confirmed: H1 (native inputs), H2, H3, H4, H5, H9, H11. H6: one case (demoblaze), honestly reported as networkIdle:false.
Partly: H8 (read misses shadow content; text and extract handled the-internet's slotted case).
Refuted: HTTP auth without credentials hangs (it does not); blob downloads fail (my fixture's detached anchor); a wedged tab blocks other tabs (it does not); partitioned cookies break auth load (see L6-7).
Not tested: H7, H10.

## Not covered
- uitestingplayground (all pages net::ERR_BLOCKED_BY_CLIENT, cause unknown); its traps were rebuilt locally in fix/traps.html.
- Dialogs, popups and auth through --daemon; headful mode; whether partitioned https cookies are usable after load; saucedemo performance_glitch/visual users (only run under load); real drag and drop via raw; double-click.
