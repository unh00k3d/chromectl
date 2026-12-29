# First steps

You have [installed](installation.md) chromectl, and `chromectl doctor` says "ready". This page takes you from
there to a scripted login.

## Start a browser

```bash
chromectl start
```

This starts Chrome without a window, on debug port 9222. Its profile is kept in `~/.chromectl/profiles`, so a
login is still there next time. To watch it work, use `chromectl start --headful` instead.

## Open and read a page

```bash
chromectl open https://news.ycombinator.com
chromectl list                   # the open tabs
chromectl read                   # the main content as Markdown
chromectl links --external       # where it links to
```

Most commands work on a tab. Name it by a part of its title or URL, or by the first characters of its id from
`list`. Without a name, chromectl takes the first tab:

```bash
chromectl read ycombinator
```

## See what you can click

```bash
chromectl snapshot ycombinator
```

`snapshot` lists the links, buttons and fields of the page with a number each. Use the number, the text, the
role or a CSS selector:

```bash
chromectl click ycombinator --ref 3
chromectl click ycombinator --text "new"
chromectl click ycombinator --role link --name "login"
```

`click` waits until the element is there, visible and not covered. Then it sends real mouse events.

## Fill in a form

```bash
chromectl fill ycombinator "ada" --selector "input[name=acct]"
chromectl fill-form ycombinator --set "input[name=acct]=ada" --set "input[name=pw]=secret" --submit "input[type=submit]"
```

Afterwards, wait for something that proves the page is ready, not for a number of seconds:

```bash
chromectl wait ycombinator --text "logout" --timeout 8s
```

## Put it in one batch

Each command above is a process of its own. `run` does a whole sequence in one, and the tab you `open` becomes
the target of the steps that follow:

```bash
chromectl run --json \
  --step 'open https://site/login' \
  --step 'wait --selector #user' \
  --step 'fill-form --set #user=ada --set #pass=secret --submit #go' \
  --step 'wait --url /dashboard' \
  --step 'read'
```

It stops at the first step that fails. The steps can also be the lines of a file: `chromectl run steps.txt`.

## Keep the login

```bash
chromectl auth save session.json                  # a live login: treat it like a password
chromectl start --name clean --auto-port --ephemeral
chromectl -i clean auth load session.json         # the other browser is logged in now
```

## Stop

```bash
chromectl instances              # what is running
chromectl stop --all
```

## Next

- [Browsers, profiles and proxies](browsers.md), when one browser is not enough
- [Reading and using pages](pages.md), for single-page apps, frames and awkward widgets
- [Network traffic](network.md), to see and change what a page sends
- [Scripting and JSON](scripting.md), to build on it
