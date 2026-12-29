# chromectl

[![ci](https://github.com/unh00k3d/chromectl/actions/workflows/ci.yml/badge.svg)](https://github.com/unh00k3d/chromectl/actions/workflows/ci.yml)
[![release](https://img.shields.io/github/v/release/unh00k3d/chromectl)](https://github.com/unh00k3d/chromectl/releases/latest)
[![license](https://img.shields.io/github/license/unh00k3d/chromectl)](LICENSE)

**Drive a real Chrome from the shell.** Open pages, read them as Markdown, click and fill forms, capture and
rewrite network traffic, measure performance. One command line for people, scripts and coding agents.

chromectl speaks the Chrome DevTools Protocol to the Chrome you already have. There is no browser driver to
install and no test framework around it.

## Install

macOS and Linux:

```bash
curl -fsSL https://raw.githubusercontent.com/unh00k3d/chromectl/master/install.sh | sh
```

This installs the latest release into `~/.chromectl` and starts a setup wizard. The wizard looks for your
browser, puts `chromectl` on your PATH, adds tab completion, offers a skill to Claude Code, and loads a test
page. It asks before each change.

You need Python 3.10 or newer (or [uv](https://docs.astral.sh/uv/), which brings its own) and Chrome or
Chromium. For Windows, pipx, uv, unattended installs and removal, see [Installation](docs/installation.md).

> **Not from PyPI:** the `chromectl` package there is an old version and is not updated.

## Quick start

```bash
chromectl start                              # a headless Chrome; its profile is kept
chromectl open https://news.ycombinator.com  # open a tab
chromectl read                               # the page as Markdown
chromectl snapshot                           # what can be clicked and filled, numbered
chromectl click --text "new"                 # a real mouse click
chromectl screenshot --out hn.png
chromectl stop --all
```

A whole flow in one process, with every result as JSON:

```bash
chromectl run --json \
  --step 'open https://site/login' \
  --step 'wait --selector #user' \
  --step 'fill-form --set #user=ada --set #pass=secret --submit #go' \
  --step 'wait --url /dashboard' \
  --step 'read'
```

The [first steps](docs/getting-started.md) go through this in ten minutes.

## What it does

| | |
|---|---|
| **Read pages** | `read` as Markdown, `extract` fields to JSON, `links`, `text`, `screenshot`, `pdf`, the accessibility tree |
| **Act on them** | `click`, `fill`, `type`, `drag`, `scroll`, `expand`, `upload` with real input events. They wait until the element is ready, and reach into frames and shadow roots |
| **See the traffic** | `capture` full requests and responses, export HAR, `intercept` to block, stub or change, `replay` with another identity |
| **Many browsers** | named instances with their own profiles, proxies with passwords, any Chrome flag, Electron apps such as Slack or VS Code |
| **Keep logins** | profiles survive restarts; `auth save` and `auth load` move a login to another browser |
| **Measure** | Core Web Vitals, Lighthouse, on-page SEO, heap snapshots, console errors |
| **Script it** | `--json` on every command, errors included; batches with `run`; a daemon that answers in about 5 ms |

## Documentation

- **Start:** [Installation](docs/installation.md) · [First steps](docs/getting-started.md) ·
  [Troubleshooting](docs/troubleshooting.md)
- **Guides:** [Browsers, profiles and proxies](docs/browsers.md) · [Reading and using pages](docs/pages.md) ·
  [Network traffic](docs/network.md) · [Scripting and JSON](docs/scripting.md) · [Coding agents](docs/agents.md)
- **Reference:** [All commands](docs/commands.md) · [Changelog](CHANGELOG.md)

`chromectl doctor` checks your installation and says how to fix what it finds.

## For coding agents

```bash
chromectl skill install      # teaches Claude Code this command line, in every project
```

[AGENTS.md](AGENTS.md) is the complete interface in one file, for any other agent. More in
[Coding agents](docs/agents.md).

## Security

Whoever reaches a browser's debug port controls that browser: its cookies, its sessions, its pages. chromectl
keeps the port on localhost. Do not forward it. A file from `auth save` and a profile directory are live logins,
so treat them like passwords. More in [Browsers](docs/browsers.md#security).

Use `replay`, `intercept` and `--stealth` only on systems that you may test.

## Contributing

[CONTRIBUTING.md](CONTRIBUTING.md) has the development setup, the tests and a map of the code.

[MIT](LICENSE)
