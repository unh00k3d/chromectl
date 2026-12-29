# Troubleshooting

Start with `chromectl doctor`. It checks the installation and names the fix. `chromectl doctor --browser` also starts a
browser and loads a page.

## Installation

**`chromectl: command not found`.** Open a new terminal: the PATH is read when it starts. If that does not help, run
`~/.chromectl/bin/chromectl setup --only path`.

**`chromectl-py not found on PATH`.** The native front-end is there, the Python package is not. Run the
[installer](installation.md#the-installer) again.

**The installer finds no Python.** It needs 3.10 or newer. Install one, or [uv](https://docs.astral.sh/uv/), and run it
again. On Debian and Ubuntu the package `python3-venv` is needed as well.

**`chromectl --version` is not the version you installed.** There are two copies. `which -a chromectl chromectl-py` shows
them. Remove the one you do not want.

**`invalid choice: 'setup'` or `'doctor'`.** These came after version 0.5.0. If you did update, a daemon from before may still
be running: `chromectl daemon stop`.

## Starting a browser

**`no Chrome/Chromium found`.** Install one, or say where it is: `chromectl start --binary /path/to/chrome`.

**`port 9222 already has a live browser`.** Something else uses the port. Take another with `--auto-port`, or use that
browser: `chromectl adopt 9222 --name other`.

**`exited without opening port`, in a container or as root.** Chrome's sandbox cannot start there. See
[Containers](installation.md#containers).

**`exited without opening port`, for an app or a profile.** It is probably running already. Quit it completely and start it
again. An app that is not made with Electron does not open the port at all.

**`connection` errors.** No browser is running on that port. `chromectl instances` shows the ones there are. Did you forget
`-i NAME`?

## Working with a page

**An element is not found.** Look with `chromectl snapshot`. If the page is empty or half drawn, wait for a text first:
`chromectl wait --text "Dashboard"`.

**`obscured by <div…>`.** Something lies over the element, often a cookie banner or a dialog. Deal with that first.

**`timeout`, with `"delivered": true`.** The click was sent; the page is still busy. Look before you click again.

**A tab does not react any more.** A dialog is open in it. `chromectl reload` or `chromectl goto URL` gets it back.

**`emulate` has no effect.** It ends with the command. See [Devices](pages.md#devices-places-and-slow-networks).

**A download never arrives.** Headless Chrome drops it. Use [`chromectl download`](network.md#download-files).

**`--wait networkidle` never gets idle.** The page keeps polling. Wait for a text or a selector.

## The daemon

**It behaves like the old version.** It keeps the code it was started with:

```bash
chromectl daemon stop
chromectl daemon start
```

**It does not answer.** The same helps. Its messages are in `~/.chromectl/daemon.log`.

## Reporting a bug

Open an [issue](https://github.com/unh00k3d/chromectl/issues) with the command, what it printed with `--json`, and the output of
`chromectl doctor --json`. Take out names and paths that you do not want to publish. Never attach a file from `auth save`,
a profile or a HAR file of a logged-in session.
