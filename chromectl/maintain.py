"""Looking after the installation: `setup`, `doctor`, `completion`, `upgrade`, `uninstall`.

Every step of the wizard rests on a check that `doctor` also shows, so the two can never
disagree about what is wrong. Checks only read; whatever changes the machine is in an
`_apply_*` function, and `uninstall` takes each of those changes back.
"""
import argparse
import contextlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import sysconfig
import tempfile
import time
from collections import namedtuple

from chromectl import __version__, cli, daemon
from chromectl.cli import UserError, console, emit, esc

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.expanduser("~/.chromectl")
VENV = os.path.join(ROOT, "venv")                  # where install.sh puts the Python package
RELEASES = f"https://github.com/{cli.CLIENT_REPO}/releases"

# status: ok | off (optional, not set up) | warn | fail
Check = namedtuple("Check", "name status detail fix", defaults=("",))


# --------------------------------------------------------------------------
# how this copy was installed
# --------------------------------------------------------------------------
def install_method():
    """script (install.sh), pipx, uv, source (it runs from a checkout) or other."""
    if os.path.isfile(os.path.join(os.path.dirname(HERE), "pyproject.toml")):
        return "source"
    if os.path.realpath(sys.prefix) == os.path.realpath(VENV):
        return "script"
    if os.path.isfile(os.path.join(sys.prefix, "pipx_metadata.json")):
        return "pipx"
    if os.path.isfile(os.path.join(sys.prefix, "uv-receipt.toml")):
        return "uv"
    return "other"


def _wheel_url(version):
    return f"{RELEASES}/download/v{version}/chromectl-{version}-py3-none-any.whl"


def _install_command(method, version):
    """The command that puts `version` in place of this copy, or None if we cannot know it."""
    url = _wheel_url(version)
    return {"script": [sys.executable, "-m", "pip", "install", "--force-reinstall", url],
            "pipx": ["pipx", "install", "--force", url],
            "uv": ["uv", "tool", "install", "--force", url]}.get(method)


def _remove_command(method):
    return {"pipx": ["pipx", "uninstall", "chromectl"],
            "uv": ["uv", "tool", "uninstall", "chromectl"]}.get(method)


def _self(*args, timeout=120, env=None):
    """Run the installed chromectl in a process of its own: after an upgrade, the new one."""
    exe = os.path.join(sysconfig.get_path("scripts"),
                       "chromectl-py.exe" if os.name == "nt" else "chromectl-py")
    cmd = [exe] if os.path.isfile(exe) else [sys.executable, "-m", "chromectl"]
    # -m looks in the current directory first, so never run it in the caller's
    cwd = None if os.path.isfile(exe) else os.path.dirname(HERE)
    try:
        return subprocess.run(cmd + list(args), capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL, cwd=cwd, env=env)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(cmd, 1, "", str(e))


def _why(p):
    """The message of a failed `_self(..., "--json")` call, or the end of what it printed."""
    with contextlib.suppress(ValueError, KeyError, TypeError):
        return json.loads(p.stdout)["error"]["message"]
    return (p.stderr or p.stdout).strip()[-400:] or f"exit code {p.returncode}"


def _tilde(path):
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path.startswith(home + os.sep) else path


# --------------------------------------------------------------------------
# the shell: PATH and completion, in one marked block of its startup file
# --------------------------------------------------------------------------
BEGIN, END = "# >>> chromectl >>>", "# <<< chromectl <<<"
_BLOCK = re.compile(rf"\n?^{re.escape(BEGIN)}$.*?^{re.escape(END)}$\n?", re.M | re.S)


def _shell():
    name = os.path.basename(os.environ.get("SHELL", ""))
    return name if name in ("bash", "zsh", "fish") else None


def _config_home():
    return os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")


def _rc_file(shell):
    """The file a new terminal reads. For fish that is one of our own."""
    home = os.path.expanduser("~")
    if shell == "fish":
        return os.path.join(_config_home(), "fish", "conf.d", "chromectl.fish")
    if shell == "zsh":
        return os.path.join(os.environ.get("ZDOTDIR") or home, ".zshrc")
    if platform.system() != "Darwin":
        return os.path.join(home, ".bashrc")
    # Terminal.app starts login shells, which read only the first of these that exists:
    # a new .bash_profile would switch off somebody's .profile
    login = [os.path.join(home, f) for f in (".bash_profile", ".bash_login", ".profile")]
    return next((f for f in login if os.path.exists(f)), login[0])


def _completion_file(shell):
    if shell == "fish":
        return os.path.join(_config_home(), "fish", "completions", "chromectl.fish")
    return os.path.join(ROOT, f"completion.{shell}")


def _read(path):
    try:
        with open(path, encoding="utf-8", errors="surrogateescape") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def _write(path, text):
    """Replace a file as a whole, through a link (dotfiles often are) and with its mode."""
    path = os.path.realpath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".chromectl-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as f:
            f.write(text)
        if os.path.exists(path):
            shutil.copymode(path, tmp)
        else:
            os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


def _quoted(path):
    """A path in double quotes for sh and fish, relative to $HOME where it can be."""
    home = os.path.expanduser("~")
    prefix, rest = ("$HOME", path[len(home):]) if path.startswith(home + os.sep) else ("", path)
    return '"' + prefix + re.sub(r'([\\"$`])', r"\\\1", rest) + '"'


def _block(shell, dirs, completion):
    lines = [BEGIN, "# written by `chromectl setup`; `chromectl uninstall` removes it"]
    for d in reversed(dirs):                       # each goes to the front: the first one last
        q = _quoted(d)
        if shell == "fish":
            lines.append(f"contains -- {q} $PATH; or set -gx PATH {q} $PATH")
        else:
            lines.append(f'case ":$PATH:" in *:{q}:*) ;; *) export PATH={q[:-1]}:$PATH" ;; esac')
    if completion and shell != "fish":             # fish finds its completions by itself
        q = _quoted(_completion_file(shell))
        only = '[ -n "$BASH_VERSION" ] && ' if shell == "bash" else ""   # .profile is for sh too
        lines.append(f"if {only}[ -r {q} ]; then . {q}; fi")
    return "\n".join(lines + [END]) + "\n"


def _current_block(shell):
    m = _BLOCK.search(_read(_rc_file(shell)))
    return m.group(0) if m else ""


def _set_block(shell, *, dirs=None, completion=None):
    """Write our block with these directories and/or completion; None leaves a part as it is."""
    path, now = _rc_file(shell), _current_block(shell)
    if dirs is None:
        dirs = [d for d in _wanted_dirs() if _quoted(d) in now]
    if completion is None:
        completion = os.path.basename(_completion_file(shell)) in now
    text = _BLOCK.sub("", _read(path))
    if text and not text.endswith("\n"):
        text += "\n"
    _write(path, text + ("\n" if text else "") + _block(shell, dirs, completion))
    return path


def _bin_dirs():
    """Directories that can hold our two commands, the native front-end first."""
    local = os.path.expanduser("~/.local/bin")
    return {"script": [cli.BIN_DIR],
            "pipx": [cli.BIN_DIR, os.environ.get("PIPX_BIN_DIR") or local],
            "uv": [cli.BIN_DIR, os.environ.get("UV_TOOL_BIN_DIR")
                   or os.environ.get("XDG_BIN_HOME") or local],
            }.get(install_method(), [cli.BIN_DIR, sysconfig.get_path("scripts")])


def _wanted_dirs():
    """Those of _bin_dirs() that do hold one, and so belong on PATH."""
    ext = ".exe" if os.name == "nt" else ""
    return [d for d in _bin_dirs()
            if any(os.path.isfile(os.path.join(d, n + ext)) for n in ("chromectl", "chromectl-py"))]


def _on_path(directory):
    want = os.path.normcase(os.path.normpath(directory))
    return any(e and os.path.normcase(os.path.normpath(e)) == want
               for e in os.environ.get("PATH", "").split(os.pathsep))


# --------------------------------------------------------------------------
# checks: they only look
# --------------------------------------------------------------------------
def check_browser():
    found = cli.find_chrome()
    if not found:
        return Check("browser", "fail", "no Chrome or Chromium found", _get_chrome())
    said = ""
    if os.name != "nt":                            # chrome.exe --version opens a window
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            p = subprocess.run([found, "--version"], capture_output=True, text=True, timeout=15)
            said = p.stdout.strip().split("\n")[-1]
    return Check("browser", "ok", f"{said or 'found'} ({_tilde(found)})")


def _get_chrome():
    system = platform.system()
    if system == "Darwin" and shutil.which("brew"):
        return "brew install --cask google-chrome"
    if system == "Linux":
        for tool, cmd in (("apt-get", "sudo apt-get install chromium"),
                          ("dnf", "sudo dnf install chromium"),
                          ("pacman", "sudo pacman -S chromium"),
                          ("apk", "sudo apk add chromium")):
            if shutil.which(tool):
                return f"{cmd}   (or Google Chrome: https://www.google.com/chrome/)"
    return "install Google Chrome: https://www.google.com/chrome/"


def _is_native(path):
    try:
        with open(path, "rb") as f:
            return f.read(2) != b"#!"
    except OSError:
        return False


def _front_end():
    """The native `chromectl`, wherever it is: from `client install`, or built by pipx."""
    if cli._client_installed():
        return cli._client_bin_path()
    hit = shutil.which("chromectl")
    return hit if hit and _is_native(hit) else None


def check_front_end():
    hit = _front_end()
    if hit:
        return Check("front-end", "ok", f"native chromectl ({_tilde(hit)})")
    return Check("front-end", "off", "without the native chromectl every call starts Python (~100 ms)",
                 "chromectl-py client install")


def check_path():
    missing = [n for n in ("chromectl", "chromectl-py") if not shutil.which(n)]
    dirs = _wanted_dirs()
    absent = [d for d in dirs if not _on_path(d)]
    if not missing:
        return Check("path", "ok", f"chromectl is {_tilde(shutil.which('chromectl'))}")
    names = " and ".join(missing) + (" are" if missing[1:] else " is")
    shell = _shell()
    if not absent:
        return Check("path", "warn", f"{names} not installed", "chromectl-py client install")
    if shell and all(_quoted(d) in _current_block(shell) for d in absent):
        return Check("path", "warn", f"set in {_tilde(_rc_file(shell))}, but not in this terminal",
                     "open a new terminal")
    return Check("path", "fail", f"{names} not on PATH",
                 "chromectl-py setup --only path" if shell and install_method() != "source"
                 else f"put {', '.join(map(_tilde, absent))} on PATH")


def check_completion():
    shell = _shell()
    if not shell:
        return Check("completion", "off", "only for bash, zsh and fish")
    path = _completion_file(shell)
    if not os.path.isfile(path) or (shell != "fish"
                                    and os.path.basename(path) not in _current_block(shell)):
        return Check("completion", "off", f"no tab completion in {shell}",
                     "chromectl setup --only completion")
    if _read(path) != completion_script(shell):
        return Check("completion", "warn", f"{_tilde(path)} is from another version",
                     "chromectl setup --only completion")
    return Check("completion", "ok", f"{shell} ({_tilde(path)})")


def _skill_path():
    return os.path.join(cli.SKILL_DEFAULT_DIR, "chromectl", "SKILL.md")


def check_skill():
    path = _skill_path()
    if not os.path.isfile(path):
        return Check("skill", "off", "Claude Code has no chromectl skill", "chromectl skill install")
    if _read(path) != cli._skill_text():
        return Check("skill", "warn", f"{_tilde(path)} is not the one of this version",
                     "chromectl skill install --force")
    return Check("skill", "ok", _tilde(path))


def check_daemon():
    restart = "chromectl daemon stop; chromectl daemon start"
    if not hasattr(socket, "AF_UNIX"):
        return Check("daemon", "off", "not available on this system: it needs Unix sockets")
    try:
        st = daemon.status()
    except (OSError, ValueError):
        return Check("daemon", "warn", "it does not answer", restart)
    if not st.get("running"):
        if os.path.exists(daemon.SOCK):
            return Check("daemon", "warn", "it crashed or hangs", restart)
        return Check("daemon", "off", "not running; it makes calls fast (~5 ms)", "chromectl daemon start")
    if st.get("version") != __version__:
        return Check("daemon", "warn", f"it still runs chromectl {st.get('version') or '(older)'}", restart)
    return Check("daemon", "ok", f"running, pid {st['pid']}")


def check_test():
    """Start a browser of our own, load a page, stop it. Nothing of the user's is touched."""
    if not cli.find_chrome():
        return Check("test", "fail", "needs a browser", _get_chrome())
    with tempfile.TemporaryDirectory(prefix="chromectl-", ignore_cleanup_errors=True) as tmp:
        env = dict(os.environ, CHROMECTL_STATE=os.path.join(tmp, "instances.json"))
        # the profile is empty, so it needs no keychain, which could ask the user for a password
        p = _self("start", "--name", "doctor", "--auto-port", "--profile", os.path.join(tmp, "profile"),
                  "--chrome-arg=--use-mock-keychain", "--wait", "45", "--json", env=env)
        if p.returncode:
            return Check("test", "fail", f"the browser did not start: {_why(p)}", _start_hint())
        try:
            p = _self("-i", "doctor", "run", "--json", "--step",
                      "open data:text/html,<title>chromectl-works</title>",
                      "--step", "eval document.title", env=env)
        finally:
            _self("stop", "doctor", env=env)
        if p.returncode or "chromectl-works" not in p.stdout:
            return Check("test", "fail", f"the browser started, but no page loaded: {_why(p)}")
    return Check("test", "ok", "a browser started and loaded a page")


def _start_hint():
    if platform.system() == "Linux":
        return ("as root and in most containers Chrome's sandbox cannot start: use a normal user, or, "
                "for pages you trust, chromectl start -- --no-sandbox")
    return ""


CHECKS = {"browser": check_browser, "front-end": check_front_end, "path": check_path,
          "completion": check_completion, "skill": check_skill, "daemon": check_daemon,
          "test": check_test}
MARKS = {"ok": "[green]✓[/green]", "off": "[dim]·[/dim]", "warn": "[yellow]![/yellow]",
         "fail": "[red]✗[/red]"}


def _show(check, status=None):
    console.print(f" {MARKS[status or check.status]} [bold]{check.name:<11}[/bold] {esc(check.detail)}",
                  highlight=False, soft_wrap=True)


def _fix(check):
    console.print(f"   {'':<11} [dim]fix:[/dim] [cyan]{esc(check.fix)}[/cyan]",
                  highlight=False, soft_wrap=True)


# --------------------------------------------------------------------------
# doctor
# --------------------------------------------------------------------------
def cmd_doctor(a):
    names = [n for n in CHECKS if n != "test" or a.browser]
    method = install_method()
    if not a.json:
        console.print(f"[bold]chromectl {__version__}[/bold] [dim]({method} install, Python "
                      f"{platform.python_version()}, {platform.system()} {platform.machine()})[/dim]",
                      highlight=False)
    found = []
    for name in names:
        c = CHECKS[name]()
        found.append(c)
        if not a.json:
            _show(c)
            if c.fix and c.status != "ok":
                _fix(c)
    failed = [c.name for c in found if c.status == "fail"]
    emit(a, {"ok": not failed, "version": __version__, "install": method,
             "python": platform.python_version(), "system": f"{platform.system()} {platform.machine()}",
             "checks": [c._asdict() for c in found]},
         lambda: console.print("[red]not ready:[/red] " + ", ".join(failed) if failed
                               else "[green]ready[/green]"))
    if failed:
        sys.exit(1)


# --------------------------------------------------------------------------
# setup
# --------------------------------------------------------------------------
def _apply_front_end():
    cli._client_install()
    return f"installed {_tilde(cli._client_bin_path())}"


def _apply_path():
    shell = _shell()
    # after `front-end`, so the directory it filled is in the list
    return f"{_tilde(_set_block(shell, dirs=_wanted_dirs()))} — open a new terminal to use it"


def _apply_completion():
    shell = _shell()
    _write(_completion_file(shell), completion_script(shell))
    if shell != "fish":
        _set_block(shell, completion=True)
    return f"{_tilde(_completion_file(shell))} — works in a new terminal"


def _apply_skill():
    return f"installed {_tilde(cli._skill_install())}"


def _apply_daemon():
    daemon.stop()                                  # one of another version, or one that hangs
    for _ in range(50):
        if not daemon.is_running():
            break
        time.sleep(0.1)
    return f"running, pid {daemon.spawn_background()}"


APPLY = {"front-end": _apply_front_end, "path": _apply_path, "completion": _apply_completion,
         "skill": _apply_skill, "daemon": _apply_daemon}


def _question(name, check=None):
    shell = _shell()
    again = check is not None and check.status == "warn"
    return {
        "front-end": "Download the native chromectl? Calls take ~5 ms instead of ~100 ms",
        "path": f"Put chromectl on PATH, in {_tilde(_rc_file(shell))}?" if shell else "",
        "completion": f"{'Update' if again else 'Add'} tab completion for {shell}?",
        "skill": ("Update the chromectl skill of Claude Code?" if again
                  else "Teach Claude Code to use chromectl (installs a skill)?"),
        "daemon": ("Restart the daemon? It forgets its hooks and buffers" if again
                   else "Start the daemon now? It keeps connections warm and runs until you stop it"),
        "test": "Try it: start a throwaway browser and load a page?",
    }[name]


def _suggested(name):
    """What Enter and --yes answer."""
    return name != "skill" or os.path.isdir(os.path.expanduser("~/.claude"))


def _ask(question, default=True):
    while True:
        console.print(f" [cyan]?[/cyan] {esc(question)} [dim]{'[Y/n]' if default else '[y/N]'}[/dim] "
                      .replace("[Y/n]", r"\[Y/n]").replace("[y/N]", r"\[y/N]"), end="", highlight=False)
        try:
            said = input().strip().lower()
        except EOFError:
            console.print()
            raise KeyboardInterrupt from None
        if said in ("", "y", "yes", "n", "no"):
            return default if not said else said[0] == "y"


def _need_answers(a, what):
    if a.yes:
        return
    if a.json or not sys.stdin.isatty():
        raise UserError(f"there is no terminal to ask {what} on — pass --yes", "bad-args")


def _setup_step(name, a, wanted):
    """Do one step. Returns (result, detail): done | unchanged | skipped | failed."""
    if name == "test":                             # its check is the step itself
        if not a.yes and not _ask(_question(name)):
            return "skipped", ""
        c = check_test()
        return ("done", c.detail) if c.status == "ok" else ("failed", f"{c.detail}\n{c.fix}".strip())
    c = CHECKS[name]()
    if c.status == "ok":
        return "unchanged", c.detail
    if name == "browser":
        return "failed", f"{c.detail}\n{c.fix}"
    if name == "path" and c.status == "warn":      # nothing that an edit of the startup file solves
        return "unchanged", f"{c.detail}: {c.fix}"
    if (name in ("path", "completion") and not _shell()) \
            or (name == "daemon" and not hasattr(socket, "AF_UNIX")):
        return "skipped", c.detail + (f"\n{c.fix}" if c.fix else "")
    yes = _suggested(name) or wanted
    if not (yes if a.yes else _ask(_question(name, c), yes)):
        return "skipped", ""
    return "done", APPLY[name]()


def cmd_setup(a):
    _need_answers(a, "questions")
    names = [n for n in cli.SETUP_STEPS
             if (not a.only or n in a.only) and n not in (a.skip or [])]
    if not a.json:
        console.print(f"[bold]chromectl {__version__} setup[/bold]"
                      + ("" if a.yes else "  [dim]Enter takes the suggested answer, Ctrl-C stops[/dim]"),
                      highlight=False)
    steps = []
    for name in names:
        try:
            result, detail = _setup_step(name, a, bool(a.only))
        except (UserError, OSError) as e:          # one step that fails does not stop the others
            result, detail = "failed", str(e)
        steps.append({"step": name, "result": result, "detail": detail})
        if not a.json:
            mark = {"done": "ok", "unchanged": "ok", "skipped": "off", "failed": "fail"}[result]
            _show(Check(name, mark, (detail or "skipped").replace("\n", "\n" + " " * 15)))
    failed = [s["step"] for s in steps if s["result"] == "failed"]

    def render():
        if failed:
            console.print(f"[red]not finished:[/red] {', '.join(failed)} — "
                          "run [cyan]chromectl setup[/cyan] again once that is solved")
            return
        where = "Try" if shutil.which("chromectl") else "In a new terminal, try"
        console.print(f"[green]all set.[/green] {where}:\n"
                      "  [cyan]chromectl start[/cyan]\n"
                      "  [cyan]chromectl open https://example.com[/cyan]\n"
                      "  [cyan]chromectl read[/cyan]\n"
                      "[dim]something wrong later? chromectl doctor[/dim]", highlight=False)

    emit(a, {"ok": not failed, "steps": steps}, render if not a.only or failed else None)
    if failed:
        sys.exit(1)


# --------------------------------------------------------------------------
# completion: generated from the parser, so it cannot drift
# --------------------------------------------------------------------------
Opt = namedtuple("Opt", "flags takes choices help metavar")
Cmd = namedtuple("Cmd", "names help opts words")


def _opts(parser):
    out = []
    for act in parser._actions:
        if act.option_strings and act.help != argparse.SUPPRESS:
            out.append(Opt(act.option_strings, act.nargs != 0, [str(c) for c in act.choices or []],
                           " ".join((act.help or "").replace("%%", "%").split()),
                           act.metavar or act.dest.upper()))
    return out


def _tree():
    """(global options, commands) of the CLI."""
    parser = cli.build_parser()
    sub = next(x for x in parser._actions if isinstance(x, argparse._SubParsersAction))
    helps = {c.dest: c.help or "" for c in sub._choices_actions}
    names = {}
    for name, sp in sub.choices.items():
        names.setdefault(id(sp), (sp, []))[1].append(name)
    cmds = [Cmd(ns, " ".join(helps.get(ns[0], "").split()), _opts(sp),
                [str(c) for act in sp._actions if not act.option_strings for c in act.choices or []])
            for sp, ns in names.values()]
    return _opts(parser), cmds


# instances.json is written with one key per line; a name with anything unusual in it is left out
_STATE = "${CHROMECTL_STATE:-$HOME/.chromectl/instances.json}"
_INSTANCES = r"""sed -n 's/^ *"name": "\([A-Za-z0-9._-]*\)",*$/\1/p' "%s" 2>/dev/null"""


def _value_cases(globs, cmds, pick):
    """`case "$cmd $prev"` arms (sh) for options that take a value from a list, and for any other."""
    arms = []
    for names, opts in [([""], globs)] + [(c.names, c.opts) for c in cmds]:
        free = []
        for o in opts:
            pats = [f'"{n} {f}"' for n in names for f in o.flags]
            if o.takes and o.choices:
                arms.append(f"        {'|'.join(pats)}) {pick(o.choices)}; return ;;")
            elif o.takes and "--instance" not in o.flags:
                free += pats
        if free:
            arms.append(f"        {'|'.join(free)}) FILES; return ;;")
    return "\n".join(arms)


_BASH = r"""# bash completion for chromectl, generated by `chromectl completion bash`
_chromectl() {
    local cur="${COMP_WORDS[COMP_CWORD]}" prev="${COMP_WORDS[COMP_CWORD-1]}" cmd="" words="" flags="" i=1
    COMPREPLY=()
    while [ "$i" -lt "$COMP_CWORD" ]; do
        case "${COMP_WORDS[i]}" in
            @GLOBALS@) i=$((i+1)) ;;
            -*) ;;
            *) cmd="${COMP_WORDS[i]}"; break ;;
        esac
        i=$((i+1))
    done
    case "$cmd $prev" in
        " -i"|" --instance") COMPREPLY=( $(compgen -W "$(@INSTANCES@)" -- "$cur") ); return ;;
@VALUES@
    esac
    case "$cmd" in
        "") words="@TOP@" flags="@TOPFLAGS@" ;;
@COMMANDS@
    esac
    case "$cur" in -*) words="$flags" ;; esac
    COMPREPLY=( $(compgen -W "$words" -- "$cur") )
}
complete -o default -F _chromectl chromectl chromectl-py
"""

_ZSH = r"""#compdef chromectl chromectl-py
# zsh completion for chromectl, generated by `chromectl completion zsh`
_chromectl() {
    local cmd="" prev="${words[CURRENT-1]}"
    local -i i=2
    local -a names flags
    while (( i < CURRENT )); do
        case "${words[i]}" in
            @GLOBALS@) (( i++ )) ;;
            -*) ;;
            *) cmd="${words[i]}"; break ;;
        esac
        (( i++ ))
    done
    case "$cmd $prev" in
        " -i"|" --instance") compadd -- ${(f)"$(@INSTANCES@)"}; return ;;
@VALUES@
    esac
    case "$cmd" in
        "")
            names=(@TOP@)
            flags=(@TOPFLAGS@) ;;
@COMMANDS@
    esac
    if [[ "${words[CURRENT]}" == -* ]]; then
        _describe -o option flags
    elif (( $#names )); then
        _describe command names
    else
        _files
    fi
}
if [[ "${funcstack[1]}" == _chromectl ]]; then
    _chromectl "$@"
else
    (( $+functions[compdef] )) || { autoload -Uz compinit && compinit -i }
    compdef _chromectl chromectl chromectl-py
fi
"""

_FISH = r"""# fish completion for chromectl, generated by `chromectl completion fish`
function __chromectl_in --description 'is one of these the subcommand? without any: is there none yet?'
    set -l words (commandline -opc)
    set -e words[1]
    set -l cmd
    set -l skip 0
    for w in $words
        if test $skip = 1
            set skip 0
            continue
        end
        switch $w
            case @GLOBALS@
                set skip 1
            case '-*'
            case '*'
                set cmd $w
                break
        end
    end
    if test (count $argv) -eq 0
        test -z "$cmd"
    else
        contains -- "$cmd" $argv
    end
end
"""


def _bash():
    globs, cmds = _tree()
    flat = lambda opts: [f for o in opts for f in o.flags]                       # noqa: E731
    pick = lambda choices: f'COMPREPLY=( $(compgen -W "{" ".join(choices)}" -- "$cur") )'  # noqa: E731
    arms = "\n".join(f'        {"|".join(c.names)}) words="{" ".join(c.words)}" flags="{" ".join(flat(c.opts))}" ;;'
                     for c in cmds)
    return (_BASH.replace("@GLOBALS@", "|".join(f for o in globs if o.takes for f in o.flags))
            .replace("@INSTANCES@", _INSTANCES % _STATE)
            .replace("@VALUES@", _value_cases(globs, cmds, pick).replace("FILES; ", ""))
            .replace("@TOP@", " ".join(n for c in cmds for n in c.names))
            .replace("@TOPFLAGS@", " ".join(flat(globs)))
            .replace("@COMMANDS@", arms))


def _zsh():
    globs, cmds = _tree()

    def item(name, text):
        text = name.replace(":", r"\:") + (":" + text if text else "")
        return "'" + text.replace("'", "'\\''") + "'"

    flags = lambda opts: " ".join(item(f, o.help) for o in opts for f in o.flags)  # noqa: E731
    pick = lambda choices: "compadd -- " + " ".join(choices)                       # noqa: E731
    arms = "\n".join(f"        {'|'.join(c.names)})\n"
                     f"            names=({' '.join(item(w, '') for w in c.words)})\n"
                     f"            flags=({flags(c.opts)}) ;;" for c in cmds)
    return (_ZSH.replace("@GLOBALS@", "|".join(f for o in globs if o.takes for f in o.flags))
            .replace("@INSTANCES@", _INSTANCES % _STATE)
            .replace("@VALUES@", _value_cases(globs, cmds, pick).replace("FILES", "_files"))
            .replace("@TOPFLAGS@", flags(globs))
            .replace("@TOP@", " ".join(item(n, c.help) for c in cmds for n in c.names))
            .replace("@COMMANDS@", arms))


def _fish():
    globs, cmds = _tree()

    def q(text):
        return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"

    def option(o, cond):
        line = f"complete -c chromectl -n {q(cond)}"
        for f in o.flags:
            line += f" -l {f[2:]}" if f.startswith("--") else f" -s {f[1:]}"
        if o.choices:
            line += f" -xa {q(' '.join(o.choices))}"
        elif "--instance" in o.flags:
            names = _INSTANCES % "$HOME/.chromectl/instances.json"
            line += f" -xa {q('(' + names + ')')}"
        elif o.takes:
            line += " -r"
        return line + (f" -d {q(o.help)}" if o.help else "")

    out = [_FISH.replace("@GLOBALS@", " ".join(f for o in globs if o.takes for f in o.flags)).rstrip()]
    out += [option(o, "__chromectl_in") for o in globs]
    for c in cmds:
        out += [f"complete -c chromectl -n __chromectl_in -f -a {n} -d {q(c.help)}" for n in c.names]
        cond = "__chromectl_in " + " ".join(c.names)
        out += [f"complete -c chromectl -n {q(cond)} -a {q(' '.join(c.words))}"] if c.words else []
        out += [option(o, cond) for o in c.opts]
    return "\n".join(out + ["complete -c chromectl-py -w chromectl"]) + "\n"


def completion_script(shell):
    return {"bash": _bash, "zsh": _zsh, "fish": _fish}[shell]()


def cmd_completion(a):
    shell = a.shell or _shell()
    if not shell:
        raise UserError("cannot tell the shell from $SHELL — say bash, zsh or fish", "bad-args")
    text = completion_script(shell)
    emit(a, {"ok": True, "shell": shell, "script": text}, lambda: print(text, end=""))


# --------------------------------------------------------------------------
# upgrade
# --------------------------------------------------------------------------
def _latest():
    """The version of the latest release. The page redirects to it; the API has a rate limit."""
    try:
        m = re.search(r"/tag/v(\d+\.\d+\.\d+)$", cli._http_get(f"{RELEASES}/latest", final_url=True))
    except OSError as e:
        raise UserError(f"could not ask GitHub for the latest release: {e}", "tool-failed") from None
    if not m:
        raise UserError(f"no release found at {RELEASES}/latest", "tool-failed")
    return m.group(1)


def _numbers(version):
    return tuple(map(int, version.split(".")))


def cmd_upgrade(a):
    if a.to and not re.fullmatch(r"v?\d+\.\d+\.\d+", a.to):
        raise UserError(f"--to takes a version like 1.2.3, not {a.to!r}", "bad-args")
    want = a.to.lstrip("v") if a.to else _latest()
    newer = _numbers(want) > _numbers(__version__)
    got = {"ok": True, "current": __version__, "latest" if not a.to else "wanted": want}
    if a.check:
        return emit(a, {**got, "update": newer}, lambda: console.print(
            f"chromectl {want} is there, {__version__} is installed: [cyan]chromectl upgrade[/cyan]"
            if newer else f"chromectl {__version__} is up to date", highlight=False))
    if not newer and not a.to:
        return emit(a, {**got, "upgraded": False}, lambda: console.print(
            f"chromectl {__version__} is up to date", highlight=False))
    method = install_method()
    cmd = _install_command(method, want)
    if not cmd:
        how = ("this is a source checkout: git pull, and install it again" if method == "source" else
               f"install it the way you did before, from {_wheel_url(want)}")
        raise UserError(f"cannot upgrade a copy that install.sh, pipx or uv did not install — {how}",
                        "tool-failed")
    if os.name == "nt":                            # a running .exe cannot be replaced
        raise UserError(f"chromectl cannot replace itself on Windows — run: {' '.join(cmd)}", "tool-failed")
    if method != "script" and not shutil.which(cmd[0]):
        raise UserError(f"{cmd[0]} installed this copy, but is not on PATH — run: {' '.join(cmd)}",
                        "missing-dep")
    if not a.json:
        console.print(f"[dim]{esc(' '.join(cmd))}[/dim]", highlight=False)
    on_path = shutil.which("chromectl")
    native, was_up = cli._client_installed() or _front_end(), daemon.is_running()
    refresh = [c for c, check in (("completion", check_completion()), ("skill", check_skill()))
               if check.status != "off"]
    p = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if p.returncode:
        raise UserError(f"{cmd[0]} failed: {(p.stderr or p.stdout).strip()[-800:]}", "tool-failed")

    # From here on the new version does the work: this process still has the old code.
    problems = []

    def new(what, *args):
        r = _self(*args, "--json")
        if r.returncode:
            why = _why(r)
            if "invalid choice: 'setup'" in why:   # --to a release before 0.6.0
                why = f"{want} cannot update it, so it stays as it is"
            problems.append(f"{what}: {why}")

    if native:
        new("front-end", "client", "install")
    if refresh:
        new(" and ".join(refresh), "setup", "--yes", *[x for r in refresh for x in ("--only", r)])
    if was_up:
        daemon.stop()
        new("daemon", "daemon", "start")
    if on_path and not shutil.which("chromectl"):
        # a pipx or uv build from source had it in ~/.local/bin; the wheel of a release does not
        problems.append(f"chromectl is now in {_tilde(cli.BIN_DIR)}, which is not on your PATH — add it, "
                        "or run: chromectl-py setup --only path" if cli._client_installed() else
                        "the command chromectl is gone until then; chromectl-py does the same")

    def render():
        console.print(f"[green]chromectl {want}[/green] installed (was {__version__})", highlight=False)
        if was_up:
            console.print("[dim]the daemon was restarted, without its hooks and buffers[/dim]")
        for line in problems:
            console.print(f"[yellow]but[/yellow] {esc(line)}")
        console.print(f"[dim]what changed: {RELEASES}/tag/v{want}[/dim]", highlight=False)

    emit(a, {**got, "ok": not problems, "upgraded": True, "problems": problems}, render)
    if problems:
        sys.exit(1)


# --------------------------------------------------------------------------
# uninstall
# --------------------------------------------------------------------------
def _undo_skill():
    path = _skill_path()
    os.unlink(path)
    with contextlib.suppress(OSError):             # only when nothing else is in it
        os.rmdir(os.path.dirname(path))


def _undo_shell(shell):
    path = _rc_file(shell)
    if shell == "fish":
        return os.unlink(path)
    _write(path, _BLOCK.sub("", _read(path)))


def _shell_leftovers():
    """(what, function) for every shell, since the login shell may have changed since."""
    for shell in ("bash", "zsh", "fish"):
        if _current_block(shell):
            yield f"the chromectl lines in {_tilde(_rc_file(shell))}", lambda s=shell: _undo_shell(s)
        path = _completion_file(shell)
        if os.path.isfile(path):
            yield _tilde(path), lambda p=path: os.unlink(p)


def _uninstall_plan(purge):
    """[(what goes, function)], in order; the running program itself comes last."""
    method = install_method()
    plan = []
    up = [i for i in cli._load_instances()
          if cli._inst_managed(i) and cli._port_alive(i.get("host", "localhost"), i.get("port"))]
    for i in up:
        plan.append((f"the running browser {i['name']}", lambda i=i: _stop_browser(i)))
    if hasattr(socket, "AF_UNIX") and daemon.is_running():
        plan.append(("the running daemon", daemon.stop))
    plan += _shell_leftovers()
    if os.path.isfile(_skill_path()):
        plan.append((_tilde(_skill_path()), _undo_skill))
    if cli._client_installed():
        plan.append((_tilde(cli._client_bin_path()), lambda: os.unlink(cli._client_bin_path())))
    if method == "script":
        for name in ("chromectl", "chromectl-py"):
            link = os.path.join(cli.BIN_DIR, name)
            if os.path.islink(link):
                plan.append((_tilde(link), lambda p=link: os.unlink(p)))
        plan.append((_tilde(VENV), lambda: shutil.rmtree(VENV)))
    elif _remove_command(method):
        plan.append((f"the {method} package chromectl", lambda: _run_remove(method)))
    if purge and os.path.isdir(ROOT):
        plan.append((f"{_tilde(ROOT)}, with every browser profile and its logins",
                     lambda: shutil.rmtree(ROOT)))
    return method, plan


def _stop_browser(inst):
    p = _self("stop", inst["name"], "--json")
    if p.returncode:
        raise UserError(_why(p), "tool-failed")
    deadline = time.time() + 10                    # until it lets go of its profile
    while cli._port_alive(inst.get("host", "localhost"), inst["port"]) and time.time() < deadline:
        time.sleep(0.1)
    time.sleep(0.5)


def _run_remove(method):
    cmd = _remove_command(method)
    if os.name == "nt" or not shutil.which(cmd[0]):
        raise UserError(f"run it yourself: {' '.join(cmd)}", "tool-failed")
    p = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if p.returncode:
        raise UserError(f"{' '.join(cmd)}: {(p.stderr or p.stdout).strip()[-400:]}", "tool-failed")


def cmd_uninstall(a):
    _need_answers(a, "for confirmation")
    method, plan = _uninstall_plan(a.purge)
    if not a.json:
        console.print("[bold]this removes[/bold]")
        for what, _ in plan:
            console.print(f"  {esc(what)}", highlight=False, soft_wrap=True)
        if not a.purge and os.path.isdir(ROOT):
            console.print(f"[dim]{_tilde(ROOT)} with your browser profiles stays; --purge deletes it "
                          "too[/dim]", highlight=False)
        if not a.yes and not _ask("Go ahead?", False):
            return console.print("nothing removed")
    removed, problems = [], []
    for what, undo in plan:
        try:
            undo()
            removed.append(what)
        except (UserError, OSError) as e:
            problems.append(f"{what}: {e}")
    if method in ("source", "other"):
        problems.append("the Python package itself: remove it the way you installed it "
                        f"(e.g. {sys.executable} -m pip uninstall chromectl)")

    def render():
        for line in problems:
            console.print(f"[yellow]left:[/yellow] {esc(line)}", highlight=False, soft_wrap=True)
        console.print("[green]done[/green]")

    emit(a, {"ok": not problems, "removed": removed, "problems": problems}, render)
    if problems:
        sys.exit(1)
