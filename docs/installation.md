# Installation

## What you need

- **Chrome or Chromium.** chromectl uses the one you have.
- **Python 3.10 or newer,** or [uv](https://docs.astral.sh/uv/), which brings its own. The `python3` that Apple
  ships is older: `brew install python` gets a newer one.
- macOS or Linux for the installer. For Windows, see [below](#windows).

## The installer

```bash
curl -fsSL https://raw.githubusercontent.com/unh00k3d/chromectl/master/install.sh | sh
```

You can [read it](../install.sh) first. It needs no root and changes nothing outside your home directory:

1. It downloads the latest [release](https://github.com/unh00k3d/chromectl/releases): the Python package, and the
   native front-end for your machine, whose checksum it verifies.
2. It puts them in `~/.chromectl/venv` and `~/.chromectl/bin`. If pipx or uv installed chromectl before, it
   updates that copy instead.
3. It starts the [setup wizard](#the-setup-wizard).

Options go after `sh -s --`:

```bash
curl -fsSL https://raw.githubusercontent.com/unh00k3d/chromectl/master/install.sh | sh -s -- --yes
```

| option | what |
|---|---|
| `--yes` | take the suggested answer to every question, for scripts and images |
| `--no-setup` | only install; change no shell file and start nothing |
| `--version X.Y.Z` | a certain release instead of the latest (also: the variable `CHROMECTL_VERSION`) |
| `--from DIR` | files you built or downloaded yourself: `DIR/*.whl` and `DIR/cx/` |

## The setup wizard

`chromectl setup` runs at the end of the installer, and whenever you want. It skips what is already right.

| step | what it does |
|---|---|
| `browser` | looks for Chrome or Chromium, and says how to get one |
| `front-end` | downloads the native `chromectl`, which makes calls [fast](scripting.md#the-daemon) |
| `path` | puts `chromectl` on your PATH, in the startup file of your shell |
| `completion` | adds tab completion for bash, zsh or fish |
| `skill` | installs the [skill](agents.md) for Claude Code; suggested only when `~/.claude` exists |
| `daemon` | starts the [daemon](scripting.md#the-daemon) |
| `test` | starts a throwaway browser, loads a page and stops it |

```bash
chromectl setup --yes                    # no questions
chromectl setup --only completion        # one step
chromectl setup --skip daemon --yes
```

The startup file gets one block between `# >>> chromectl >>>` and `# <<< chromectl <<<`. Leave the markers in
place, and `chromectl uninstall` can take it out again.

## Other ways to install

**pipx or uv.** Give them the wheel of a release, from the
[releases page](https://github.com/unh00k3d/chromectl/releases):

```bash
pipx install https://github.com/unh00k3d/chromectl/releases/download/v0.5.0/chromectl-0.5.0-py3-none-any.whl
chromectl-py client install      # the native front-end, into ~/.chromectl/bin
```

The Python package brings the command `chromectl-py`. The native front-end is the command `chromectl`. Both
take the same arguments. Put `~/.chromectl/bin` on your PATH, or let `chromectl-py setup` do it (releases after
0.5.0).

**From source.** With Go installed, this builds the front-end too, and both commands end up in one place:

```bash
pipx install git+https://github.com/unh00k3d/chromectl.git
```

Do not install `chromectl` by its bare name: the package on PyPI is an old version and is not updated.

### Windows

Use pipx or uv as above. The daemon needs Unix sockets, so on Windows every call starts Python and takes about
100 ms. Windows is not part of the automated tests.

### Containers

Chrome's sandbox does not start as root, nor under Docker's default security profile. For pages you trust,
turn it off:

```bash
chromectl start -- --no-sandbox
```

### Lighthouse

Only the `lighthouse` command needs it: `npm i -g lighthouse`.

## Check it

```bash
chromectl doctor                 # looks, changes nothing
chromectl doctor --browser       # also starts a browser and loads a page
```

Each finding comes with the command that fixes it. The exit code is not zero when something essential is
missing, so it works in scripts, and `--json` gives the details.

## Tab completion by hand

The wizard does this for you. To manage it yourself, print the script and load it from your shell's startup
file:

```bash
chromectl completion bash > ~/.chromectl-completion.bash
chromectl completion zsh > ~/.chromectl-completion.zsh
chromectl completion fish > ~/.config/fish/completions/chromectl.fish
```

## Update

```bash
chromectl upgrade --check        # is there a newer release?
chromectl upgrade                # install it
chromectl upgrade --to 0.5.0     # a certain one
```

`upgrade` uses whatever installed your copy: the installer, pipx or uv. It also updates the front-end, the
completion and the skill where you have them. A running daemon is restarted and forgets its hooks and buffers.
Version 0.5.0 has no `upgrade` yet: run the installer again. [What changed](../CHANGELOG.md).

## Remove

```bash
chromectl uninstall              # shows what goes, then asks
chromectl uninstall --purge      # also the browser profiles
```

This stops the browsers and the daemon that chromectl started, and removes the program, the lines in your shell's
startup file, the completion and the skill. Your profiles in `~/.chromectl` hold logins, so they stay unless you
say `--purge`.

## Where things are

| path | what |
|---|---|
| `~/.chromectl/bin`, `~/.chromectl/venv` | the program, when the installer put it there |
| `~/.chromectl/profiles/NAME` | the profile of each browser, with its logins |
| `~/.chromectl/instances.json` | the browsers chromectl knows |
| `~/.chromectl/daemon.log` | what the daemon had to say |
| `~/.claude/skills/chromectl` | the skill for Claude Code |
