"""Versioning and releases: one version number, and nothing half-built gets published. No browser."""
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import zipfile

import pytest

import chromectl
from chromectl import cli, daemon

ROOT = pathlib.Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def release():
    spec = importlib.util.spec_from_file_location("release", ROOT / "scripts" / "release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- the version number ----------------------------------------------------
def test_version_flag_prints_the_version_of_chromectl(capsys):
    with pytest.raises(SystemExit) as e:
        cli.parse_argv(["--version"])
    assert e.value.code == 0
    assert capsys.readouterr().out.strip() == f"chromectl {chromectl.__version__}"


def test_client_install_downloads_from_the_release_of_this_version(tmp_path, monkeypatch):
    import urllib.request
    asset, urls = b"native", []

    def fake(url, timeout=None):
        urls.append(url)
        sums = f"{hashlib.sha256(asset).hexdigest()}  cx-linux-amd64\n".encode()
        return io.BytesIO(sums if url.endswith("SHA256SUMS") else asset)

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    monkeypatch.setattr(chromectl, "__version__", "9.8.7")
    cli._client_download("cx-linux-amd64", str(tmp_path / "out"))
    assert (tmp_path / "out").read_bytes() == asset
    assert all("/releases/download/v9.8.7/" in u for u in urls), urls


def test_a_running_daemon_reports_its_version(short_tmp):
    env = dict(os.environ, HOME=str(short_tmp))

    def run(*args):
        return subprocess.run([sys.executable, "-m", "chromectl", "daemon", *args], cwd=ROOT,
                              capture_output=True, text=True, timeout=30, env=env)

    assert run("start").returncode == 0
    try:
        st = json.loads(run("status", "--json").stdout)
    finally:
        run("stop")
    assert st["running"] and st["version"] == chromectl.__version__ and st["outdated"] is False


@pytest.mark.parametrize("old", [{"version": "0.0.1"}, {}])      # daemons before 0.5.0 name no version
def test_status_says_when_the_daemon_is_older_than_the_install(old, monkeypatch, capsys):
    st = {"ok": True, "running": True, "pid": 1, "pooled": 0, "uptime": 1.0, **old}
    monkeypatch.setattr(daemon, "status", lambda: dict(st))
    assert cli.cmd_daemon(cli.parse_argv(["daemon", "status"]))["outdated"] is True
    assert "restart" in capsys.readouterr().out


# --- the release check -----------------------------------------------------
CHANGELOG = """# Changelog

## [Unreleased]
{unreleased}
## [1.2.3] - 2026-01-02

- new thing

## [1.2.2] - 2026-01-01

- old thing
"""


@pytest.fixture
def repo(tmp_path):
    """A releasable tree: version 1.2.3, its changelog section, and built artifacts."""
    (tmp_path / "chromectl").mkdir()
    (tmp_path / "chromectl" / "__init__.py").write_text('__version__ = "1.2.3"\n')
    (tmp_path / "CHANGELOG.md").write_text(CHANGELOG.format(unreleased=""))
    dist = tmp_path / "dist"
    (dist / "cx").mkdir(parents=True)
    with zipfile.ZipFile(dist / "chromectl-1.2.3-py3-none-any.whl", "w") as z:
        z.writestr("chromectl/cli.py", "")
    (dist / "chromectl-1.2.3.tar.gz").write_bytes(b"sdist")
    names = ["linux-amd64", "linux-arm64", "darwin-amd64", "darwin-arm64",
             "windows-amd64.exe", "windows-arm64.exe"]
    sums = ""
    for n in names:
        (dist / "cx" / f"cx-{n}").write_bytes(n.encode())
        sums += f"{hashlib.sha256(n.encode()).hexdigest()}  cx-{n}\n"
    (dist / "cx" / "SHA256SUMS").write_text(sums)
    return tmp_path


def test_a_complete_release_passes(release, repo):
    assert release.problems(repo, tag="v1.2.3", dist=repo / "dist") == []


def test_notes_are_the_changelog_section_of_the_version(release, repo):
    assert release.notes(repo) == "- new thing"


def _retag(repo):
    return "v1.2.4"


def _no_section(repo):
    (repo / "CHANGELOG.md").write_text("# Changelog\n")


def _left_in_unreleased(repo):
    (repo / "CHANGELOG.md").write_text(CHANGELOG.format(unreleased="\n- forgotten\n"))


def _native_binary_in_wheel(repo):
    with zipfile.ZipFile(repo / "dist" / "chromectl-1.2.3-py3-none-any.whl", "a") as z:
        z.writestr("chromectl-1.2.3.data/scripts/chromectl", "ELF")


def _stale_wheel(repo):
    whl = repo / "dist" / "chromectl-1.2.3-py3-none-any.whl"
    whl.rename(whl.with_name("chromectl-1.2.2-py3-none-any.whl"))


def _missing_client(repo):
    (repo / "dist" / "cx" / "cx-darwin-arm64").unlink()


def _changed_client(repo):
    (repo / "dist" / "cx" / "cx-linux-amd64").write_bytes(b"other")


@pytest.mark.parametrize("spoil,expected", [
    (_retag, "v1.2.4"),
    (_no_section, "CHANGELOG.md has no"),
    (_left_in_unreleased, "Unreleased"),
    (_native_binary_in_wheel, "native binary"),
    (_stale_wheel, "chromectl-1.2.3-py3-none-any.whl"),
    (_missing_client, "cx-darwin-arm64"),
    (_changed_client, "cx-linux-amd64"),
])
def test_a_spoiled_release_is_refused(release, repo, spoil, expected):
    tag = spoil(repo) or "v1.2.3"
    found = release.problems(repo, tag=tag, dist=repo / "dist")
    assert any(expected in p for p in found), found


def test_unreleased_notes_are_fine_between_releases(release, repo):
    _left_in_unreleased(repo)
    assert release.problems(repo, dist=repo / "dist") == []


def test_this_repository_is_consistent(release):
    assert release.problems(ROOT) == []


def test_the_client_names_agree_everywhere(release):
    """build_client.sh builds them, release.py checks them, `client install` downloads them."""
    built = set(re.findall(r"\bcx-\w+-\w+(?:\.exe)?", (ROOT / "build_client.sh").read_text()))
    wanted = {cli._client_asset_name(s, m) for s in ("Linux", "Darwin", "Windows")
              for m in ("x86_64", "arm64")}
    assert built == set(release.CLIENTS) == wanted
