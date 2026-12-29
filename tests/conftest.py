"""Shared fixtures: a local HTTP server and one real headless Chrome per session.

The browser-driven tests talk to a Chrome that this suite starts and stops itself,
on a free port, with a throwaway profile. The whole suite, this process included, runs
under a throwaway HOME and a dead default port, so not even a test that forgets to say
which browser it means can reach the developer's own instances or `~/.chromectl`.
"""
import atexit
import contextlib
import json
import os
import pathlib
import shutil
import site
import socket
import subprocess
import sys
import tempfile
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer


def _sandbox_environment():
    """Must run before anything imports chromectl, which reads HOME at import time.

    A short path on purpose: the daemon's Unix socket lives under HOME and macOS caps
    socket paths at 104 bytes, which pytest's own tmp_path already exceeds."""
    os.environ["PYTHONUSERBASE"] = site.getuserbase()      # dependencies may live under the real HOME
    home = tempfile.mkdtemp(prefix="cx-", dir="/tmp" if os.path.isdir("/tmp") else None)
    atexit.register(shutil.rmtree, home, ignore_errors=True)
    os.environ["HOME"] = home
    os.environ["CDP_PORT"] = "1"                           # nothing listens there; never 9222
    os.environ["COLUMNS"] = "200"                          # rendered output must not depend on the terminal
    for var in ("CDP_HOST", "CHROMECTL_DAEMON", "CHROMECTL_STATE"):
        os.environ.pop(var, None)


_sandbox_environment()

import pytest  # noqa: E402

from chromectl import cli as cx  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, "fixtures")
REPROS = os.path.join(os.path.dirname(HERE), "docs", "superpowers", "specs", "2026-12-27-gap-repros")
# A throwaway HOME has no macOS keychain, and Chrome's cookie store waits for one before
# it sends the first request: every page load hangs, now and then, for minutes.
# Pass this to every Chrome the suite starts. (Never a product default: it would
# lose the saved logins of a real profile.)
MOCK_KEYCHAIN = "--use-mock-keychain"


def require_chrome():
    """The Chrome this suite drives. Missing Chrome FAILS: a run that skips every browser
    test proves nothing, and used to look green. Opt out with CHROMECTL_SKIP_BROWSER=1."""
    if os.environ.get("CHROMECTL_SKIP_BROWSER"):
        pytest.skip("browser tests skipped: CHROMECTL_SKIP_BROWSER is set")
    found = cx.find_chrome()
    if not found:
        pytest.fail("no Chrome/Chromium found; install one, or set CHROMECTL_SKIP_BROWSER=1 "
                    "to run only the tests that need no browser", pytrace=False)
    return found


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def end_headers(self):
        # defeat 304s so every test sees a real body and a 200
        self.send_header("Cache-Control", "no-store")
        super().end_headers()


@contextlib.contextmanager
def serving(directory, handler=QuietHandler):
    port = free_port()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), partial(handler, directory=str(directory)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture(scope="session")
def server():
    """A no-cache static server over tests/fixtures. Yields its base URL."""
    with serving(FIXTURES) as base:
        yield base


@pytest.fixture
def short_tmp():
    """A temp dir short enough to hold a Unix socket (see _sandbox_environment)."""
    d = tempfile.mkdtemp(prefix="cx-", dir=os.environ["HOME"])
    yield pathlib.Path(d)
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture(scope="session")
def state_env(tmp_path_factory):
    """Environment pointing the instance registry at a throwaway file.

    Every subprocess in this suite inherits it, so a test run can never add to,
    stop, or purge an instance the developer actually cares about.
    """
    env = dict(os.environ)
    env["CHROMECTL_STATE"] = str(tmp_path_factory.mktemp("registry") / "instances.json")
    return env


@pytest.fixture(scope="session")
def needs_chrome():
    """For a test that starts a Chrome of its own instead of using the session's."""
    require_chrome()


@pytest.fixture(scope="session")
def chrome(needs_chrome, state_env):
    """Start one headless Chrome for the session; yield its port. Stop it after."""
    port = free_port()
    name = f"pytest-{port}"
    proc = subprocess.run(
        [sys.executable, "-m", "chromectl", "start", "--name", name,
         "--port", str(port), "--ephemeral", f"--chrome-arg={MOCK_KEYCHAIN}",
         "--wait", "60"],                       # the first start on a fresh machine is slow
        capture_output=True, text=True, timeout=120, env=state_env)
    if proc.returncode != 0:
        pytest.fail(f"could not start Chrome: {proc.stderr[-400:]}", pytrace=False)
    try:
        yield port
    finally:
        subprocess.run([sys.executable, "-m", "chromectl", "stop", name, "--purge", "--force"],
                       capture_output=True, text=True, timeout=60, env=state_env)


@pytest.fixture
def cli(chrome, state_env):
    """Run the CLI against the session's Chrome. Returns a CompletedProcess."""
    def run(*args, timeout=90, check=False):
        cmd = [sys.executable, "-m", "chromectl", "--port", str(chrome)] + [str(x) for x in args]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=state_env)
        except subprocess.TimeoutExpired:
            raise AssertionError(f"{args} was still running after {timeout}s") from None
        if check and p.returncode != 0:
            raise AssertionError(f"{' '.join(args)} failed ({p.returncode}):\n"
                                 f"{p.stdout}\n{p.stderr}")
        return p
    return run


@pytest.fixture
def manage(state_env):
    """Run a registry-level command (start/adopt/stop/instances) with no --port prefix."""
    def run(*args, timeout=120):
        cmd = [sys.executable, "-m", "chromectl"] + [str(x) for x in args]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=state_env)
    return run


@pytest.fixture
def jcli(cli):
    """Run the CLI with --json and parse stdout. Returns (payload, returncode)."""
    def run(*args, timeout=90):
        p = cli(*args, "--json", timeout=timeout)
        try:
            return json.loads(p.stdout), p.returncode
        except json.JSONDecodeError as e:
            raise AssertionError(f"--json produced unparseable stdout for {args}: {e}\n"
                                 f"stdout={p.stdout!r}\nstderr={p.stderr!r}")
    return run


@pytest.fixture
def page(cli, jcli, server):
    """Open a fixture page and yield its target id; every opened tab is closed after."""
    opened = []

    @contextlib.contextmanager
    def _open(path="/index.html"):
        got, rc = jcli("open", server + path)
        assert rc == 0, got
        tid = got["id"]
        opened.append(tid)
        # a freshly created target can still report about:blank for a beat
        want = path.split("/")[-1]
        for _ in range(40):
            listed, _rc = jcli("list")
            hit = next((t for t in listed if t["id"] == tid), None)
            if hit and want in hit.get("url", ""):
                break
            time.sleep(0.1)
        yield tid

    yield _open
    for tid in opened:
        cli("close", tid)


# --- the 2026-12-27 gap-analysis repro pages (tests/test_gaps.py) -----------------
class ReproHandler(QuietHandler):
    """The repro folder, with the port its frame page hardcodes swapped for ours."""

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        super().end_headers()

    def do_GET(self):
        path = self.translate_path(self.path)
        if not path.endswith(".html") or not os.path.isfile(path):
            return super().do_GET()
        with open(path, "rb") as f:
            body = f.read().replace(b"localhost:8890", b"localhost:%d" % self.server.server_port)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="session")
def repros():
    with serving(REPROS, ReproHandler) as base:
        yield base


@pytest.fixture
def tab(cli, jcli):
    """Open any URL and return its target id; every opened tab is closed after."""
    opened = []

    def _open(url):
        got, rc = jcli("open", url)
        assert rc == 0, got
        opened.append(got["id"])
        return got["id"]

    yield _open
    for tid in opened:
        cli("close", tid)


@contextlib.contextmanager
def script_server(*argv, port, wait=10):
    """Run one of the repro servers in its own process until the block ends."""
    proc = subprocess.Popen([sys.executable, "-I", *map(str, argv)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + wait
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), 0.3).close()
                break
            except OSError:
                assert proc.poll() is None and time.time() < deadline, f"{argv[0]} did not start"
                time.sleep(0.05)
        yield
    finally:
        proc.terminate()
        proc.wait(timeout=10)


class Traffic:
    def __init__(self, base, log):
        self.base, self._log = base, log

    def seen(self):
        """Every request the server received, as "METHOD /path": the ground truth."""
        return self._log.read_text().splitlines() if self._log.exists() else []


@pytest.fixture
def traffic(tmp_path):
    """The repro server that logs what reaches it (burst, redirect, slow, echo)."""
    port, log = free_port(), tmp_path / "requests.log"
    with script_server(os.path.join(REPROS, "server_burst_redirect_slow.py"), log, port, port=port):
        yield Traffic(f"http://127.0.0.1:{port}", log)
