# Scripting and JSON

## JSON everywhere

Every command except the interactive `repl` takes `--json` and then prints exactly one JSON value. A failure is JSON
too, and the exit code is not zero:

```json
{"ok": false, "error": {"kind": "timeout", "message": "timeout waiting for selector '#x'"}}
```

Decide by `error.kind`, not by the message. The kinds are:

`bad-args`, `no-instance`, `no-target`, `not-found`, `exists`, `timeout`, `js-exception`, `no-snapshot`, `no-history`, `no-storage`, `close-failed`, `navigation-failed`, `launch-failed`, `missing-dep`, `tool-failed`, `mismatch`, `connection`, `cdp`

Some results that are easy to misread:

- `open` and `goto` report the HTTP `status`. A 404 is a page that loaded, so it is `ok: true`. When there was no
  answer at all, the kind is `navigation-failed`.
- `fill-form` is `ok: false` when one field failed, and then it does not submit.
- `snapshot` says when it left something out: `truncated`, and `warnings` for a canvas or a long table.

`watch`, `console` and `intercept` run until Ctrl-C. In a script, always give them `--max SECONDS`.

## Batches

`run` does several steps in one process. The tab you `open` becomes the target of the next steps:

```bash
chromectl run --json --step 'open https://site' --step 'wait --selector #app' --step 'read'
chromectl run steps.txt                      # one command per line, # for comments
chromectl run steps.txt --keep-going         # do not stop at a failing step
```

```json
{"ok": false, "steps": 3, "failed": 1,
 "results": [{"step": 1, "cmd": "open https://site", "ok": true, "result": {"status": 200}},
             {"step": 2, "cmd": "wait --selector #app", "ok": false,
              "error": {"kind": "timeout", "message": "timeout waiting for selector '#app'"}}]}
```

- Put `--json` on `run`, not on the steps.
- A step may use another browser: `--step '-i work goto https://site'`.
- Steps are split like shell words, so quotes inside JavaScript need escaping. `eval --file` avoids that.
- After `fill`, `type`, `press`, `eval` and `upload`, every word is content. To aim such a step at another tab, start
  with its id (8 characters or more).

## Move a login

```bash
chromectl auth save session.json             # cookies, localStorage and sessionStorage
chromectl start --name fresh --auto-port --ephemeral
chromectl -i fresh auth load session.json
```

The file is a live login. It is written for your eyes only (mode 600); keep it out of repositories. `auth load` reports
the sites it could not restore, and is `ok: false` then.

For single values there are `storage` and `cookies`:

```bash
chromectl storage example --json
chromectl storage example --set token=abc
chromectl cookies example --set 'sid=abc'
```

## The daemon

`chromectl` is a small native program. When a daemon runs, it hands the command over and is done in about 5 ms. Without
one, it starts the Python command `chromectl-py`, which takes about 100 ms. The results are the same.

```bash
chromectl daemon start
chromectl daemon status
chromectl daemon stop
```

It runs until you stop it or restart the computer. It listens on a socket in `~/.chromectl` that only you can open. After an update,
restart it; `chromectl upgrade` does that for you.

Commands that run for long or start processes, such as `run`, `capture` and `start`, never go through it. Commands on the
same tab wait for each other.

### From Python

One open connection for many commands:

```python
from chromectl.daemon import Client

with Client() as c:
    c.call(["open", "https://example.com"])
    answer = c.call(["read", "--json"])      # {"ok", "code", "stdout", "stderr"}
```

`chromectl.daemon.subscribe()` yields the requests that a [buffer](network.md#record-in-the-background) records, as they
happen.

## The protocol itself

What has no command yet, you can still send:

```bash
chromectl raw browser Browser.getVersion
chromectl raw example Runtime.evaluate '{"expression":"1+1","returnByValue":true}'
chromectl proto Network.getResponseBody      # look up a command and its parameters
chromectl repl example                       # try things out
```
