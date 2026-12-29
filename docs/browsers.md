# Browsers, profiles and proxies

## Several browsers

Every browser that chromectl starts has a name and a debug port:

```bash
chromectl start --name work                     # port 9222
chromectl start --name scratch --auto-port      # the next free port
chromectl instances                             # what is running

chromectl -i scratch open https://example.com   # -i NAME goes before the command
chromectl -i work read

chromectl stop scratch                          # by name or port
chromectl stop --all
```

`--port N` selects a browser too. `CDP_HOST` and `CDP_PORT` set the default, which is `localhost:9222`.
`instances --prune` forgets those that are gone.

`start` runs Chrome without a window unless you say `--headful`. The page is then 1440x900; another size is
`chromectl start -- --window-size=1280,800`.

## Profiles

Each name has a profile in `~/.chromectl/profiles/NAME`. It is used again whenever you start that name, so
cookies and logins survive.

```bash
chromectl start --name work --profile ~/chrome-work   # a directory of your own
chromectl start --ephemeral                           # a throwaway profile in /tmp
chromectl stop work --purge                           # stop, and delete the profile
```

**With your real logins.** Chrome refuses the debug port on your everyday profile (since version 136), but a copy
works. Close Chrome first, so that its files are complete:

```bash
chromectl start --name me --copy-profile                       # finds your profile
chromectl start --name me --from-profile /path/to/a/profile    # or say where it is
```

The copy holds everything you are logged in to. To take along only one login, use
[`auth save`](scripting.md#move-a-login) instead.

In profiles that chromectl creates or copies, Chrome's dialog about leaked passwords is off, because it would block
the tab. A directory you pass with `--profile` is left as it is.

## Chrome flags

Whatever follows a bare `--` goes to Chrome. `--chrome-arg` passes one flag at a time:

```bash
chromectl start --name tr -- --lang=tr --host-resolver-rules='MAP * 1.2.3.4'
chromectl start --chrome-arg=--disable-dev-shm-usage --chrome-arg=--window-size=640,480
```

Your flags win over those chromectl sets. `instances --json` lists them under `chrome_args`.
`start --binary PATH` uses another Chrome.

## Proxies

```bash
chromectl start --proxy 10.0.0.1:8080                                # http, unless you say otherwise
chromectl start --proxy socks5://ada:secret@10.0.0.1:1080            # also https:// and socks4://
chromectl start --proxy 10.0.0.1:8080 --proxy-auth 'ada:p@ss:word'   # when the password has odd characters
chromectl start --proxy 10.0.0.1:8080 --proxy-bypass 'localhost,*.internal'
chromectl start --proxy-pac http://wpad/proxy.pac
```

Chrome cannot take a proxy password on its command line; it opens a dialog. So with a password, chromectl starts a
small relay on 127.0.0.1 that adds it on the way to the proxy. `stop` ends the relay together with the browser.

- The password never shows up in the process list, and `instances` masks it.
- SOCKS4 has no passwords. Use SOCKS5 or an HTTP proxy.
- Chrome does not send localhost through a proxy. `--proxy-bypass '<-loopback>'` changes that.

## Electron apps

Slack, Discord, VS Code and Obsidian are Chromium inside. Quit the app, then start it with chromectl:

```bash
chromectl start --app slack --name slack                 # a name on PATH, or a full path
chromectl -i slack list                                  # its windows
chromectl -i slack read --json
chromectl -i slack capture --attach slack --max 20       # what it sends
```

If it is already listening on a debug port, record that port instead:

```bash
chromectl adopt 9222 --name slack
```

What is different from a browser:

- **It keeps its own profile,** so you are signed in. chromectl passes it nothing but the port. `--profile DIR` or
  `--ephemeral` gives you a separate one.
- **It must not be running yet.** Otherwise the second start hands over to the first process and the port never
  opens. `start` then fails with `launch-failed` and shows what the app printed.
- **It has no tabs.** `open` and `close` fail. Use `goto` on an existing window, `--attach` for `perf` and
  `capture`, and give `seo` a target instead of a URL.
- **`stop` does not kill an app you adopted.** `stop slack --forget` drops the record, `--force` ends the app.

If the app refuses the connection, add `--chrome-arg=--remote-allow-origins=*`. Microsoft Teams and other WebView2
apps are not Electron, and this does not work for them.

## Looking less like automation

Some sites change their behaviour when they notice an automated browser, which spoils a test. Two layers help:

```bash
chromectl start --name real --stealth        # launch flags: no webdriver flag, a real window size
chromectl daemon start
chromectl --daemon hook stealth              # a script that runs before the page's own, in every tab
```

The script only repairs what is wrong, such as a software graphics card or an 800x600 screen. What a real Chrome has
anyway stays untouched. The User-Agent stays honest and still says `HeadlessChrome`. This gets past common checks, not past
somebody who looks closely.

`hook` also runs scripts of your own before those of the page:

```bash
chromectl --daemon hook add --file patch.js
chromectl --daemon hook add --wrap fetch     # log every fetch() call; read it with `console`
chromectl --daemon hook list
chromectl --daemon hook clear
```

With `--daemon`, hooks apply to every present and future tab of that browser. Without a daemon, use them inside a
`run`, before you navigate:

```bash
chromectl run --step 'open about:blank' --step 'hook stealth' --step 'goto https://example.com'
```

## Security

**Whoever reaches the debug port controls the browser,** without a password: cookies, sessions, pages, traffic.
chromectl keeps it on localhost. Do not forward it, and stop browsers you no longer need. With a copied profile or an
Electron app, the port gives access to your real accounts.

Profiles in `~/.chromectl/profiles` and files from `auth save` are live logins.
