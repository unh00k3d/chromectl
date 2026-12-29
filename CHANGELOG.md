# Changelog

What changed for users, newest first. Versions follow [Semantic Versioning](https://semver.org);
before 1.0 a minor version may change behaviour, and then says so under "Behaviour changes".

## [Unreleased]

## [0.6.0] - 2026-12-29

### Added

- A one-line installer for macOS and Linux, `install.sh`. It installs a release into `~/.chromectl`, or updates the
  copy that pipx or uv installed, and then starts the setup.
- `setup`: a wizard that checks the browser, installs the native front-end, puts `chromectl` on PATH, adds tab completion
  and the agent skill, starts the daemon and loads a test page. `--yes` takes the suggested answers.
- `doctor` checks the installation and names the fix for each problem; `--browser` also starts a browser.
- `completion` prints the tab completion for bash, zsh or fish.
- `upgrade` installs the latest release with whatever installed this one, and updates the front-end, completion and skill.
- `uninstall` removes chromectl and what `setup` added. Browser profiles stay unless you say `--purge`.
- Guides in [docs/](docs/README.md), and a [reference](docs/commands.md) of every command and option.

### Fixed

- `client install` replaces the front-end in one step. It used to write into the old file, which fails while that runs.
- `chromectl` finds `chromectl-py` next to itself when that is not on PATH.
- `daemon stop` no longer signals another process that got the number of a crashed daemon.
- `client install` works with a Python that has no CA certificates, as from python.org: it then downloads with `curl`.
- `client` no longer goes through the daemon, which reported the PATH of its own terminal.

## [0.5.0] - 2026-12-29

### Added

- `chromectl --version` prints the version of chromectl. (`chromectl version` is still about the browser.)
- `daemon status` has `version`, and `outdated: true` when the running daemon is not the installed
  version: a daemon keeps the code it was started with, so restart it after an upgrade.
- `snapshot` shows a clickable table row as one element, with the texts of its `cells`.
- `snapshot` marks elements that something else lies over with `covered: true` and lists them last.
- `snapshot` warns about a `virtual-grid`, which keeps only the rows around its scroll position in the
  page, and gives the command that reaches another row.
- `"delivered": true` next to a `timeout` error: the click was sent, and the page is still busy with it.
- Releases carry the native front-end, so `chromectl-py client install` can download it. The wheel of a
  release holds only `chromectl-py`; an install from git or the sdist with Go present has both commands.

### Fixed

- A click on a table row never presses a button, link or field inside the row. When the row has no
  free place, the click fails and says so.
- `snapshot` lists the clickable elements inside a focusable container.
- `scroll` reports `atEnd` for the axis that was scrolled.

### Behaviour changes

- The `ref` of a table row goes by the text of the row: it fails when a scrolled grid shows another
  record in its place, where it used to click that record.

## [0.4.0] - 2026-12-29

### Added

- A native engine for single-page apps, on chromectl's own DevTools connection. Playwright is no longer
  a dependency.
- `scroll`, `dblclick`, `rightclick`, `drag` and `expand`; `--at X,Y`, `--exact` and `--modifiers`.
- Commands work inside frames, also those from other sites, and inside open shadow roots.
- JavaScript dialogs are answered and reported (`--on-dialog`, `--dialog-text`), and `click` lists the
  tabs it opened.
- `replay` sends a request from Burp, curl or HAR again, changed if you like, and compares identities.
- `daemon` keeps connections warm and serves clients in parallel; `buffer` records traffic in it.
- `start --stealth` and `hook`.
- `capture` and `watch` list redirect hops, workers, WebSockets and EventSources.

### Behaviour changes

- The Python CLI is now the command `chromectl-py`. `chromectl` is a small native front-end to the daemon,
  which an install builds only when Go is present.
- `fill` reads the field back and fails with kind `mismatch` when it holds something else.
- JavaScript dialogs are dismissed by default; say yes with `--on-dialog accept`.
- `open` and `goto` report the HTTP `status`. DNS, TLS and connection failures are kind
  `navigation-failed`.
- Locators prefer exact, then visible matches, and report `matched` and `hit`.

## [0.3.0] and earlier

See the messages of the tags [v0.3.0](https://github.com/unh00k3d/chromectl/releases/tag/v0.3.0),
[v0.2.0](https://github.com/unh00k3d/chromectl/releases/tag/v0.2.0) and
[v0.1.0](https://github.com/unh00k3d/chromectl/releases/tag/v0.1.0).
