# Repro pages for the 2026-12-27 gap analysis

Serve this folder on port 8890 (the frame page expects that port):

```bash
python3 -m http.server 8890                                  # pages below
python3 server_burst_redirect_slow.py /tmp/requests.log      # port 8892, logs every request it receives
python3 auth-load-race/server.py 1.5                         # port 8860, 1.5 s slow root page
```

`T` is the tab id from `open URL --json`. Finding IDs are those in the report.

| Finding | Page | Command | Actual | Expected |
|---|---|---|---|---|
| A1 | form-fields-alert-popup.html | `fill T 2026-12-27 --selector '#d' --json` | ok, field empty | value set, or an error |
| A1 | same | `fill T 12345 --selector '#m' --json` | ok, `value: 12345`; field holds 123 | actual value reported |
| A2 | fill-focus-trap.html | `fill T Ada --selector '#name'` | ok; `#email` holds "Ada" | error, or `#name` holds it |
| A3 | type-unfocusable.html | `fill T 4111 --selector '#card'`, then `type T SECRET --selector '#note'` | ok; `#card` is `4111SECRET` | error |
| A5 | fill-form-equals.html | `fill-form T --set 'input[name=user]=ada' --set 'input[name=pass]=s3cret'` | ok; user is `pass]=s3cret` | both fields right |
| A6 | same | `fill-form T --set '#nope=1' --submit '#u' --timeout 800 --json` | `submitted: true`, exit 0 | no submit, exit 1 |
| A7 | any | `open https://no-such-host.invalid/ --json` | `ok: true` | `ok: false` |
| A8 | press-keys.html | `press T Space --selector '#c'` | ok, not checked | checked |
| B1 | ref-drift-removed-row.html | `snapshot T`, then `click T --ref 0` three times | deletes Alice, Bob, Carol | second click: not-found |
| B2 | ref-drift-recycled-node.html | `snapshot T`, `click T --selector '#sort'`, `click T --ref 1` | says "Open Alice", opens Dave | not-found, or a warning |
| B3 | text-exact-ignored.html | `click T --text Save --exact`; also `--role button --name Save` | clicks "Save as draft" | clicks "Save" |
| B4 | role-choice-by-scroll.html | `click T --role button --name Edit`, at the top and after scrolling down | FIRST, then SECOND | same target, or ambiguity reported |
| B5 | tree-parent-click.html | `click T --role treeitem --name Parent`, then `eval T LOG` | `["c2"]` | `["p"]` |
| C1 | form-fields-alert-popup.html | open it, open another tab, then `click T --role button --name Same --timeout 5000` | fails after 30 s | works |
| C2 | same | `click T --selector '#a'`, then `eval T 1+1` | both time out | dialog reported, tab usable |
| C3 | same-origin-frame.html | `snapshot T`, then `click T --ref 1` | refused | works |
| C3, C4 | cross-origin-frame.html | `snapshot T`; `wait T --text Agree --gone` | frame not mentioned; ok | frame reported; timeout |
| C5 | form-fields-alert-popup.html | `click T --selector '#dl' --json` | no mention of the new tab | new tab id |
| C6 | slotted-button.html | `click T --role button --name Save --timeout 2000` | "obscured by <span>" | works |
| C7 | form-fields-alert-popup.html | `click T --role checkbox --name Two --timeout 1500` | "obscured by <span>" | toggles |
| D1 | :8892/burst | run `intercept T --block '*/ads/*' --max 8`, meanwhile `click T --text Go` | 18-19 of 20 reach the server after exit | 0 |
| D2 | :8892/burst | run `capture --attach T --max 7 --har c.har`, meanwhile `click T --selector '#pp'` | no POST in the HAR | POST with its 303 |
| D3 | polling.html, worker.html, cross-origin-frame.html | `goto T URL --wait networkidle` | never settles; worker and frame pages are static | worker and frame pages settle |
| D4 | :8892/burst | `click T --selector '#sl'`, then `wait T --network-idle` | returns at once | waits about 3 s |
| E1 | read-cookie-banner.html, read-thread.html | `read T --json` | main content missing | content, or a warning |
| E2 | shadow-only.html | `text T --json`; `links T --json` | empty | content |
| E3 | brackets.html, markup-crash.html | `text T` | `[pdf]` removed; traceback | page text as is |
| E4 | full-screenshot-tall.html | `screenshot T --full --out x.png` | rows from 16,384 repeat the top | real content |
| E6 | snapshot-hidden-control-3s.html | `snapshot T` | 3.3 s | about 0.3 s |
| F1 | any | `close T --json` | `close-failed`, tab closed | ok |
| F2 | any | `run --step '-i other open URL'` | opens in the default browser | opens in `other`, or an error |
| F3 | any two pages | `run --target OLD --step 'eval location.href' --step text` | two different tabs | same tab |
| F4 | seo-long-description.html | `seo T --json` | invalid JSON | valid JSON |
| F6 | auth-load-race/ | fresh instance: `auth load auth-load-race/storage.json --json` | `ok: false`, exit 0 | storage restored |
| G | expand-below-fold.html | `expand T --path "Node Bottom > Child"` | "no tree/menu item" | opens it |
| G | trees-flat-and-nested.html | `expand T --path "Vegetables > Carrot"` (flat tree) | not-found | clicks Carrot |
| I | :8892/echo | `replay --burp FILE --body abcdefghij` where FILE says `Content-Length: 3` | server gets `abc` | full body |

No local page exists for:

- **A4** (swallowed input): needs a public site. Log in to saucedemo.com with its published demo user, then click anything and
  count `mousedown` events in the page.
- **A9** (Monaco): use the Monaco playground. See `lane-reports/7-canvas-editors-iframes.md`.
- **B6** (bad selectors): see `lane-reports/5-web-components.md` and `4-enterprise-widgets.md`.

`lane-reports/` holds each lane's own findings with commands and output. Paths such as `out/N/fx` in them point to a temporary
folder that no longer exists. Some severities there were revised in the main report.
