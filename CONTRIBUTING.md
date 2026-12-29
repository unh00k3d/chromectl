# Contributing

## Set up

You need Python 3.10 or newer, Chrome or Chromium, and Go for the native front-end.

```bash
git clone https://github.com/unh00k3d/chromectl.git
cd chromectl
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
.venv/bin/chromectl-py --version
```

## Test

```bash
.venv/bin/pytest                                # everything
CHROMECTL_SKIP_BROWSER=1 .venv/bin/pytest       # what needs no browser, about a minute and a half
```

The tests start their own headless Chrome with a throwaway home directory. They never touch your browsers, your
`~/.chromectl` or your shell's startup files. Without a Chrome the browser tests fail; skipping them has to be your
decision.

To try the installer without a release and without touching your own installation:

```bash
.venv/bin/pip install build
CHROMECTL_NO_NATIVE=1 .venv/bin/python -m build && bash build_client.sh
HOME=$(mktemp -d /tmp/cx-XXXX) sh install.sh --from dist
```

Keep that directory name short: the daemon's socket is in it, and macOS allows about 100 characters for its path.

## Change something

- Put what users will notice under `## [Unreleased]` in [CHANGELOG.md](CHANGELOG.md).
- A new or changed option: run `python scripts/docs.py`. It rewrites [docs/commands.md](docs/commands.md) and the table in
  [AGENTS.md](AGENTS.md). A new command also needs a group in that script.
- A new `error.kind` goes into `ERROR_KINDS` in `cli.py`, and into the lists in `AGENTS.md` and
  [docs/scripting.md](docs/scripting.md).
- `AGENTS.md` and `chromectl/SKILL.md` are for agents: complete and compact. `docs/` is for people.
- The tests parse every `chromectl` example in the documentation and follow every link.

How a release is made: [RELEASING.md](RELEASING.md).

## The code

| file | what |
|---|---|
| `chromectl/cli.py` | the parser and most commands |
| `chromectl/session.py` | the DevTools connection: reader thread, dialogs, new tabs, time limits |
| `chromectl/dom.py` | finding elements and acting on them |
| `chromectl/netlog.py` | one record per request and redirect |
| `chromectl/reading.py` | text, Markdown, links and fields of a page |
| `chromectl/png.py` | joins the parts of a tall screenshot |
| `chromectl/daemon.py` | the daemon, its buffers and hooks, and the Python client |
| `chromectl/proxyrelay.py` | adds the password for a proxy |
| `chromectl/maintain.py` | `setup`, `doctor`, `completion`, `upgrade`, `uninstall` |
| `chromectl/protocol.json` | the protocol, for `proto` |
| `client/cx/main.go` | the native front-end |
| `install.sh` | the installer |
| `docs/superpowers/` | designs and analyses from development |

## How it works

chromectl asks `http://localhost:9222/json` for the tabs and opens one WebSocket to a tab or to the browser. A
background thread reads it. It hands answers to the waiting call, collects events, and answers dialogs, which would otherwise
block the call that raised them.

- **Elements** are found by scripts in an isolated world that the page cannot see. chromectl never writes to the page's
  DOM. Clicks and keys are input events of the browser.
- **`capture`** turns on network events before it navigates, joins them by request id, and fetches each body before Chrome
  drops it.
- **The connection** is made without an `Origin` header, which Chrome would refuse.
- **The front-end** sends the arguments to the daemon as one line of JSON. The daemon runs them through the same code as
  `chromectl-py`, or answers that the command has to run locally. What is about the installation never goes to the daemon.
