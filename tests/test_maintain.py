"""Installer, setup, doctor, completion, upgrade and uninstall. No browser.

Everything here runs under a throwaway HOME (see conftest): these commands edit shell
startup files and delete things, and must never meet the developer's own.
"""
import json
import os
import pathlib
import shutil
import socket
import stat
import subprocess
import sys

import pytest

import chromectl
from chromectl import cli, daemon, maintain

ROOT = pathlib.Path(__file__).resolve().parent.parent
INSTALLER = ROOT / "install.sh"


def parse(*argv):
    return cli.parse_argv(list(argv))


@pytest.fixture
def home(short_tmp, monkeypatch):
    """An empty home directory that every path of the module points into."""
    root = short_tmp / ".chromectl"
    for var in ("ZDOTDIR", "XDG_CONFIG_HOME", "PIPX_BIN_DIR", "UV_TOOL_BIN_DIR", "XDG_BIN_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(short_tmp))
    monkeypatch.setenv("SHELL", "/bin/zsh")
    monkeypatch.setattr(maintain, "ROOT", str(root))
    monkeypatch.setattr(maintain, "VENV", str(root / "venv"))
    monkeypatch.setattr(maintain, "install_method", lambda: "script")
    monkeypatch.setattr(cli, "BIN_DIR", str(root / "bin"))
    monkeypatch.setattr(cli, "SKILL_DEFAULT_DIR", str(short_tmp / ".claude" / "skills"))
    monkeypatch.setattr(cli, "STATE_FILE", str(root / "instances.json"))
    monkeypatch.setattr(cli, "find_chrome", lambda: None)
    for name, file in (("_DIR", ""), ("SOCK", "daemon.sock"), ("PIDFILE", "daemon.pid")):
        monkeypatch.setattr(daemon, name, str(root / file))
    return short_tmp


@pytest.fixture
def installed(home):
    """... with our two commands in ~/.chromectl/bin."""
    bin_dir = home / ".chromectl" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "chromectl").write_bytes(b"\x7fELF")
    (bin_dir / "chromectl-py").write_text("#!/bin/sh\n")
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    return bin_dir


# --- the block in the shell's startup file ----------------------------------
@pytest.mark.parametrize("before", ["", "alias x=y\n", "alias x=y", "# é\n\n\nexport A=1\n\n"])
def test_the_startup_file_gets_one_block_and_gets_its_old_text_back(installed, home, before):
    rc = home / ".zshrc"
    rc.write_text(before, encoding="utf-8")
    maintain._apply_path()
    maintain._apply_completion()
    once = rc.read_text(encoding="utf-8")
    maintain._apply_path()
    maintain._apply_completion()
    assert rc.read_text(encoding="utf-8") == once
    assert once.startswith(before) and once.count(maintain.BEGIN) == 1
    assert "completion.zsh" in once and "/.chromectl/bin:$PATH" in once
    maintain._undo_shell("zsh")
    assert rc.read_text(encoding="utf-8").rstrip("\n") == before.rstrip("\n")


def test_a_linked_startup_file_stays_a_link_and_keeps_its_mode(installed, home):
    """Dotfile managers link ~/.zshrc into a repository."""
    real = home / "dotfiles.zshrc"
    real.write_text("export A=1\n")
    real.chmod(0o600)
    (home / ".zshrc").symlink_to(real)
    maintain._apply_path()
    assert (home / ".zshrc").is_symlink() and maintain.BEGIN in real.read_text()
    assert stat.S_IMODE(real.stat().st_mode) == 0o600


def test_macos_bash_never_hides_an_existing_profile(home, monkeypatch):
    """bash reads only the first of .bash_profile, .bash_login and .profile."""
    monkeypatch.setattr(maintain.platform, "system", lambda: "Darwin")
    assert maintain._rc_file("bash").endswith("/.bash_profile")
    (home / ".profile").write_text("")
    assert maintain._rc_file("bash").endswith("/.profile")


@pytest.mark.parametrize("shell", ["bash", "zsh", "dash"])
def test_a_shell_that_reads_the_block_finds_chromectl_once(installed, home, monkeypatch, shell):
    """dash: on macOS the block of bash can land in ~/.profile, which sh reads as well."""
    exe = shutil.which(shell)
    if not exe:
        pytest.skip(f"{shell} is not installed")
    kind = "zsh" if shell == "zsh" else "bash"
    monkeypatch.setenv("SHELL", f"/bin/{kind}")
    maintain._apply_path()
    maintain._apply_completion()
    rc = maintain._rc_file(kind)
    p = subprocess.run([exe, "-c", f'set -e; . "{rc}"; . "{rc}"; command -v chromectl; echo "$PATH"'],
                       capture_output=True, text=True, timeout=60,
                       env={"HOME": str(home), "PATH": "/usr/bin:/bin"})
    assert p.returncode == 0 and p.stderr == "", p.stderr
    found, path = p.stdout.splitlines()
    assert found == str(installed / "chromectl")
    assert path == f"{installed}:/usr/bin:/bin"


def test_a_path_with_shell_characters_is_only_text(home):
    odd = str(home / 'a"b$(touch pwned)`c')
    p = subprocess.run(["sh", "-c", f"printf %s {maintain._quoted(odd)}"], capture_output=True, text=True,
                       cwd=home, env={"HOME": str(home), "PATH": os.environ["PATH"]})
    assert p.stdout == odd and not (home / "pwned").exists()


# --- completion --------------------------------------------------------------
def test_completion_knows_every_command_in_every_shell():
    names = [n for r in cli._surface() for n in [r["command"], *r["aliases"]]]
    for shell in ("bash", "zsh", "fish"):
        text = maintain.completion_script(shell)
        assert all(n in text for n in names) and "--wait-for-selector"[2:] in text


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish"])
def test_the_completion_script_is_valid(shell, tmp_path):
    if not shutil.which(shell):
        pytest.skip(f"{shell} is not installed")
    (tmp_path / "c").write_text(maintain.completion_script(shell))
    p = subprocess.run([shell, "-n", str(tmp_path / "c")], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr


@pytest.mark.parametrize("line, want", [
    ("chromectl sna", ["snapshot", "snap"]),
    ("chromectl -i work goto --wai", ["--wait", "--wait-for-text", "--wait-for-selector"]),
    ("chromectl goto x --wait n", ["networkidle", "none"]),
    ("chromectl skill ", ["print", "install"]),
    ("chromectl -i w", ["work"]),
    ("chromectl start --profile x", []),
])
def test_bash_completes(line, want, tmp_path):
    state = tmp_path / "instances.json"
    state.write_text(json.dumps([{"name": "work", "port": 1}, {"name": "$(touch pwned)", "port": 2}],
                                indent=2))
    words = line.split(" ")
    script = maintain.completion_script("bash") + (
        'COMP_WORDS=("$@"); COMP_CWORD=$(($#-1)); _chromectl; printf "%s\\n" "${COMPREPLY[@]}"')
    p = subprocess.run(["bash", "-c", script, "bash", *words], capture_output=True, text=True, cwd=tmp_path,
                       env=dict(os.environ, CHROMECTL_STATE=str(state)))
    assert p.stderr == "" and p.stdout.split() == want
    assert not (tmp_path / "pwned").exists()


def test_completion_needs_to_know_the_shell(monkeypatch, capsys):
    monkeypatch.setenv("SHELL", "/bin/tcsh")
    with pytest.raises(cli.UserError) as e:
        maintain.cmd_completion(parse("completion"))
    assert e.value.kind == "bad-args"
    maintain.cmd_completion(parse("completion", "fish", "--json"))
    assert json.loads(capsys.readouterr().out)["shell"] == "fish"


# --- doctor ------------------------------------------------------------------
def doctor(capsys):
    code = 0
    try:
        maintain.cmd_doctor(parse("doctor", "--json"))
    except SystemExit as e:
        code = e.code
    got = json.loads(capsys.readouterr().out)
    return code, got, {c["name"]: c for c in got["checks"]}


def test_doctor_fails_without_a_browser_and_says_how_to_get_one(installed, monkeypatch, capsys):
    monkeypatch.setenv("PATH", f"{installed}:/usr/bin:/bin")
    code, got, checks = doctor(capsys)
    assert code == 1 and got["ok"] is False
    assert checks["browser"]["status"] == "fail" and "chrome" in checks["browser"]["fix"].lower()
    assert checks["path"]["status"] == checks["front-end"]["status"] == "ok"
    assert checks["daemon"]["status"] == checks["skill"]["status"] == "off"


def test_doctor_tells_a_missing_path_from_a_terminal_that_is_too_old(installed, monkeypatch, capsys):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert doctor(capsys)[2]["path"]["status"] == "fail"
    maintain._apply_path()
    path = doctor(capsys)[2]["path"]
    assert path["status"] == "warn" and path["fix"] == "open a new terminal"


def test_doctor_sees_files_of_another_version(installed, home, capsys):
    maintain._apply_completion()
    maintain._apply_skill()
    checks = doctor(capsys)[2]
    assert checks["completion"]["status"] == checks["skill"]["status"] == "ok"
    for f in (home / ".chromectl" / "completion.zsh", pathlib.Path(maintain._skill_path())):
        f.write_text(f.read_text() + "\n# old\n")
    checks = doctor(capsys)[2]
    assert checks["completion"]["status"] == checks["skill"]["status"] == "warn"


@pytest.mark.parametrize("status, want", [
    ({"running": True, "version": chromectl.__version__, "pid": 1}, "ok"),
    ({"running": True, "version": "0.0.1", "pid": 1}, "warn"),
    ({"running": True, "pid": 1}, "warn"),
    ({"running": False}, "off"),
])
def test_doctor_about_the_daemon(home, monkeypatch, status, want):
    monkeypatch.setattr(daemon, "status", lambda: status)
    assert maintain.check_daemon().status == want


def test_a_dead_socket_is_not_a_daemon_that_was_never_started(home):
    pathlib.Path(daemon.SOCK).parent.mkdir(exist_ok=True)
    with socket.socket(socket.AF_UNIX) as s:
        s.bind(daemon.SOCK)
    assert maintain.check_daemon().status == "warn"


def test_stop_never_signals_a_stranger(home, monkeypatch):
    """After a reboot the number in the pidfile can be any process of the user."""
    pathlib.Path(daemon.PIDFILE).parent.mkdir(exist_ok=True)
    with subprocess.Popen(["sleep", "30"]) as p:
        try:
            pathlib.Path(daemon.PIDFILE).write_text(str(p.pid))
            assert daemon.stop() is False
            assert p.poll() is None
        finally:
            p.kill()


# --- setup -------------------------------------------------------------------
def setup(*argv):
    try:
        maintain.cmd_setup(parse("setup", *argv))
    except SystemExit as e:
        return e.code
    return 0


@pytest.mark.parametrize("argv", [["setup"], ["setup", "--json"], ["uninstall"], ["uninstall", "--json"]])
def test_questions_need_a_terminal(argv):
    p = subprocess.run([sys.executable, "-m", "chromectl", *argv], cwd=ROOT, stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 1 and "--yes" in p.stdout + p.stderr


def test_setup_yes_does_every_step_and_then_has_nothing_left_to_do(installed, home, monkeypatch, capsys):
    (home / ".claude").mkdir()
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    args = ("--yes", "--json", "--skip", "browser", "--skip", "test", "--skip", "daemon")
    assert setup(*args) == 0
    first = {s["step"]: s["result"] for s in json.loads(capsys.readouterr().out)["steps"]}
    assert first == {"front-end": "unchanged", "path": "done", "completion": "done", "skill": "done"}
    assert setup(*args) == 0
    again = {s["result"] for s in json.loads(capsys.readouterr().out)["steps"]}
    assert again == {"unchanged"}


def test_setup_installs_the_skill_unasked_only_where_claude_code_is(installed, home, capsys):
    setup("--yes", "--json", "--only", "path", "--only", "completion")
    assert not (home / ".claude").exists()
    assert maintain._suggested("skill") is False
    assert setup("--yes", "--json", "--only", "skill") == 0      # but asking for it is enough
    assert os.path.isfile(maintain._skill_path())


def test_a_step_that_fails_does_not_stop_the_others(home, monkeypatch, capsys):
    def no_network(*_):
        raise cli.UserError("could not download", "not-found")
    monkeypatch.setattr(cli, "_client_install", no_network)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert setup("--yes", "--json", "--only", "front-end", "--only", "completion") == 1
    got = json.loads(capsys.readouterr().out)
    assert got["ok"] is False and [s["result"] for s in got["steps"]] == ["failed", "done"]


@pytest.mark.parametrize("answer, result", [("", "done"), ("y", "done"), ("n", "skipped"), ("what", "skipped")])
def test_setup_asks_before_every_change(installed, home, monkeypatch, capsys, answer, result):
    """The last question, about the test page, has no check behind it and once crashed."""
    answers = [answer, "n"] if answer == "what" else [answer]
    monkeypatch.setattr("builtins.input", lambda: answers.pop(0))
    monkeypatch.setattr(sys, "stdin", type("Tty", (), {"isatty": lambda self: True})())
    monkeypatch.setattr(maintain, "check_test", lambda: maintain.Check("test", "ok", "it works"))
    a = parse("setup")
    for name in ("completion", "test"):
        answers[:] = [answer, "n"] if answer == "what" else [answer]
        assert maintain._setup_step(name, a, False)[0] == result
    assert (home / ".zshrc").exists() == (result == "done")


# --- the native front-end ----------------------------------------------------
def test_client_install_replaces_a_link_and_not_what_it_points_to(home, tmp_path):
    """Without a native binary install.sh links `chromectl` to the Python command, and
    writing through that link destroyed the package."""
    bin_dir = home / ".chromectl" / "bin"
    bin_dir.mkdir(parents=True)
    python_cli = home / "chromectl-py"
    python_cli.write_text("#!python\n")
    (bin_dir / "chromectl").symlink_to(python_cli)
    assert cli._client_installed() is False
    (tmp_path / "cx").write_bytes(b"native")
    cli._client_install(from_=str(tmp_path / "cx"))
    assert python_cli.read_text() == "#!python\n"
    assert cli._client_installed() and (bin_dir / "chromectl").read_bytes() == b"native"
    assert [f.name for f in bin_dir.iterdir()] == ["chromectl"], "no temporary file may stay"


def test_a_failed_client_install_leaves_the_old_one(installed):
    with pytest.raises(cli.UserError):
        cli._client_install(from_="/no/such/file")
    assert (installed / "chromectl").read_bytes() == b"\x7fELF"
    assert len(list(installed.iterdir())) == 2


def test_these_commands_never_run_in_the_daemon():
    """It has another PATH and terminal, and after an upgrade the old one does not know them."""
    names = {"setup", "doctor", "completion", "upgrade", "uninstall", "client"}
    assert names <= daemon.NON_ROUTABLE
    go = (ROOT / "client" / "cx" / "main.go").read_text()
    table = go.partition("var aboutInstall")[2].partition("}\n")[0]
    assert all(f'"{n}": true' in table for n in names | {"--version"})


# --- upgrade -----------------------------------------------------------------
@pytest.fixture
def upgrade(installed, monkeypatch, capsys):
    """Run `upgrade` with the package manager and GitHub replaced; returns (code, payload, calls)."""
    def run(*argv, method="pipx", latest="99.0.0", fails=()):
        calls = []

        def fake(cmd, **_):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        def fake_self(*args, **_):
            calls.append(list(args))
            bad = args[0] in fails
            return subprocess.CompletedProcess(args, int(bad), json.dumps(
                {"error": {"message": fails[args[0]]}}) if bad else "{}", "")

        monkeypatch.setattr(maintain, "install_method", lambda: method)
        monkeypatch.setattr(maintain, "_latest", lambda: latest)
        monkeypatch.setattr(maintain.shutil, "which", lambda name: f"/bin/{name}")
        monkeypatch.setattr(maintain.subprocess, "run", fake)
        monkeypatch.setattr(maintain, "_self", fake_self)
        code = 0
        try:
            maintain.cmd_upgrade(parse("upgrade", "--json", *argv))
        except SystemExit as e:
            code = e.code
        return code, json.loads(capsys.readouterr().out), calls
    return run


@pytest.mark.parametrize("method, start", [
    ("script", [sys.executable, "-m", "pip", "install"]),
    ("pipx", ["pipx", "install", "--force"]),
    ("uv", ["uv", "tool", "install", "--force"]),
])
def test_upgrade_uses_whatever_installed_this_copy(upgrade, method, start):
    maintain._apply_skill()
    code, got, calls = upgrade(method=method)
    assert code == 0 and got["upgraded"] is True
    assert calls[0][:len(start)] == start
    # never the bare name: `chromectl` on PyPI is an old version
    assert calls[0][-1] == ("https://github.com/unh00k3d/chromectl/releases/download/v99.0.0/"
                            "chromectl-99.0.0-py3-none-any.whl")
    assert ["client", "install", "--json"] in calls[1:]
    assert ["setup", "--yes", "--only", "skill", "--json"] in calls[1:]


def test_upgrade_check_changes_nothing(upgrade):
    assert upgrade("--check")[1:] == ({"ok": True, "current": chromectl.__version__, "latest": "99.0.0",
                                       "update": True}, [])
    assert upgrade(latest="0.0.1")[1:] == ({"ok": True, "current": chromectl.__version__,
                                            "latest": "0.0.1", "upgraded": False}, [])


def test_upgrade_compares_numbers_not_text():
    assert maintain._numbers("0.10.0") > maintain._numbers("0.9.0")


def test_upgrade_says_what_did_not_come_along(upgrade):
    code, got, _ = upgrade(fails={"client": "no network"})
    assert code == 1 and got["upgraded"] is True and got["problems"] == ["front-end: no network"]


def test_upgrade_says_when_it_took_chromectl_off_the_path(upgrade, monkeypatch):
    """A build from git has `chromectl` in ~/.local/bin; the wheel of a release does not, and
    the front-end that is downloaded instead goes to ~/.chromectl/bin."""
    found = iter(["/home/ada/.local/bin/chromectl"])
    real = maintain.cmd_upgrade

    def cmd_upgrade(a):
        monkeypatch.setattr(maintain, "check_completion", lambda: maintain.Check("completion", "off", ""))
        monkeypatch.setattr(maintain, "_front_end", lambda: None)
        monkeypatch.setattr(maintain.shutil, "which",
                            lambda name: next(found, None) if name == "chromectl" else f"/bin/{name}")
        return real(a)

    monkeypatch.setattr(maintain, "cmd_upgrade", cmd_upgrade)
    code, got, _ = upgrade()
    assert code == 1 and got["upgraded"] is True
    assert "not on your PATH" in got["problems"][0] and "--only path" in got["problems"][0]


def test_a_python_without_certificates_downloads_with_curl(monkeypatch):
    import ssl
    import urllib.error
    import urllib.request

    def refuse(*_, **__):
        raise urllib.error.URLError(ssl.SSLCertVerificationError("no local issuer"))

    calls = []
    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/curl")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **_: calls.append(cmd)
                        or subprocess.CompletedProcess(cmd, 0, b"body", b""))
    assert cli._http_get("https://x/y") == b"body"
    assert calls[0][-1] == "https://x/y" and not {"-k", "--insecure"} & set(calls[0])


@pytest.mark.parametrize("method", ["source", "other"])
def test_upgrade_leaves_a_copy_alone_that_it_did_not_install(upgrade, method):
    with pytest.raises(cli.UserError) as e:
        upgrade(method=method)
    assert e.value.kind == "tool-failed"


def test_this_checkout_is_a_source_install():
    assert maintain.install_method() == "source"


# --- uninstall ---------------------------------------------------------------
def uninstall(capsys, *argv):
    code = 0
    try:
        maintain.cmd_uninstall(parse("uninstall", "--yes", "--json", *argv))
    except SystemExit as e:
        code = e.code
    return code, json.loads(capsys.readouterr().out)


@pytest.fixture
def full(installed, home, capsys):
    """A complete install, with a browser profile."""
    (home / ".zshrc").write_text("export A=1\n")
    for apply in (maintain._apply_path, maintain._apply_completion, maintain._apply_skill):
        apply()
    (installed / "chromectl-py").unlink()
    (installed / "chromectl-py").symlink_to(home / "venv-python")
    (home / ".chromectl" / "venv").mkdir()
    (home / ".chromectl" / "profiles" / "work").mkdir(parents=True)
    (home / ".claude" / "skills" / "other").mkdir()
    return home


def test_uninstall_takes_everything_back_but_the_profiles(full, capsys):
    code, got = uninstall(capsys)
    assert code == 0 and got["ok"] is True, got
    assert (full / ".zshrc").read_text().strip() == "export A=1"
    assert [f.name for f in (full / ".claude" / "skills").iterdir()] == ["other"]
    left = {str(f.relative_to(full)) for f in (full / ".chromectl").rglob("*")}
    assert left == {".chromectl/bin", ".chromectl/profiles", ".chromectl/profiles/work"}


def test_uninstall_purge_deletes_the_profiles_too(full, capsys):
    assert uninstall(capsys, "--purge")[0] == 0
    assert not (full / ".chromectl").exists() and (full / ".zshrc").exists()


def test_uninstall_does_nothing_without_a_yes(full, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", type("Tty", (), {"isatty": lambda self: True})())
    monkeypatch.setattr("builtins.input", lambda: "")
    before = sorted(map(str, full.rglob("*")))
    maintain.cmd_uninstall(parse("uninstall", "--purge"))
    assert "nothing removed" in capsys.readouterr().out
    assert sorted(map(str, full.rglob("*"))) == before


# --- install.sh, up to the point where it needs the network -------------------
def installer(home, *argv, shell="sh", **env):
    return subprocess.run([shell, str(INSTALLER), *map(str, argv)], capture_output=True, text=True, timeout=60,
                          stdin=subprocess.DEVNULL, env={"HOME": str(home), "PATH": "/usr/bin:/bin", **env})


def test_the_installer_explains_itself(short_tmp):
    p = installer(short_tmp, "--help")
    assert p.returncode == 0
    assert all(f in p.stdout for f in ("--version", "--yes", "--no-setup", "--from"))
    assert installer(short_tmp, "--nope").returncode == 1
    assert "needs a value" in installer(short_tmp, "--version").stderr


def test_a_front_end_that_does_not_match_its_checksum_is_not_installed(short_tmp):
    dist = short_tmp / "dist"
    (dist / "cx").mkdir(parents=True)
    (dist / "chromectl-1.2.3-py3-none-any.whl").write_bytes(b"")
    names = [cli._client_asset_name(s, m) for s in ("Linux", "Darwin") for m in ("x86_64", "arm64")]
    for n in names:
        (dist / "cx" / n).write_bytes(b"tampered")
    (dist / "cx" / "SHA256SUMS").write_text("".join(f"{'0' * 64}  {n}\n" for n in names))
    p = installer(short_tmp, "--from", dist)
    assert p.returncode == 1 and "does not match its checksum" in p.stderr
    assert not (short_tmp / ".chromectl").exists()


def test_a_download_that_breaks_off_does_nothing(short_tmp):
    """With `curl | sh` the shell runs what has arrived. The only call is on the last line."""
    lines = INSTALLER.read_text().splitlines()
    assert lines[-1] == 'main "$@"'
    p = subprocess.run(["sh"], input="\n".join(lines[:-1]) + "\n", capture_output=True, text=True,
                       env={"HOME": str(short_tmp), "PATH": "/usr/bin:/bin"})
    assert (p.returncode, p.stdout, p.stderr) == (0, "", "")


def test_the_installer_knows_the_names_that_are_built():
    built = (ROOT / "build_client.sh").read_text()
    text = INSTALLER.read_text()
    for os_name in ("linux", "darwin"):
        assert f"os={os_name}" in text
        for arch in ("amd64", "arm64"):
            assert f"cx-{os_name}-{arch}" in built and f"cx-%s-{arch}" in text
