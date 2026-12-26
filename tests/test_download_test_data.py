"""Regression tests for scripts/download_test_data.py: atomic download (M34), retries."""

import importlib.util
import io
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "download_test_data.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("download_test_data", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def mod():
    """Load the download_test_data script module by file path."""
    return _load_module()


def test_import_does_not_hijack_stdio_on_windows(monkeypatch):
    """Importing the script must never replace sys.stdout/sys.stderr.

    Regression for a Windows-only failure: a module-level
    ``sys.stdout = io.TextIOWrapper(sys.stdout.buffer, ...)`` ran at import time
    on win32. When a test imports this script under pytest's output capture, that
    wrapper takes over the capture file and closes it on garbage collection,
    erroring every subsequent test and crashing capture teardown
    (``ValueError: I/O operation on closed file``). Simulate win32 with harmless
    fake streams so the invariant is checked on any platform without touching the
    real capture buffers.
    """
    fake_out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    fake_err = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "stdout", fake_out)
    monkeypatch.setattr(sys, "stderr", fake_err)

    _load_module()

    assert sys.stdout is fake_out, "import must not replace sys.stdout"
    assert sys.stderr is fake_err, "import must not replace sys.stderr"


def test_ensure_utf8_stdio_reconfigures_in_place(monkeypatch):
    """On win32 the helper reconfigures existing streams (no object replacement)."""
    mod = _load_module()
    calls = []

    class _FakeStream:
        def reconfigure(self, **kwargs):
            calls.append(kwargs)

    fake_out, fake_err = _FakeStream(), _FakeStream()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "stdout", fake_out)
    monkeypatch.setattr(sys, "stderr", fake_err)

    mod._ensure_utf8_stdio()

    assert sys.stdout is fake_out and sys.stderr is fake_err
    assert calls == [{"encoding": "utf-8"}, {"encoding": "utf-8"}]


def test_ensure_utf8_stdio_is_noop_off_windows(monkeypatch):
    """Off win32 the helper leaves the streams untouched."""
    mod = _load_module()
    monkeypatch.setattr(sys, "platform", "linux")
    before_out, before_err = sys.stdout, sys.stderr

    mod._ensure_utf8_stdio()

    assert sys.stdout is before_out and sys.stderr is before_err


def test_failed_download_leaves_no_truncated_file(mod, tmp_path, monkeypatch):
    """A mid-stream failure must not leave a file at dest_path (M34)."""
    dest = tmp_path / "withns" / "small.zim"

    def fake_urlretrieve(url, filename, reporthook=None):
        # Simulate a transfer that writes a few bytes then dies.
        Path(filename).write_bytes(b"partial")
        raise OSError("connection reset mid-stream")

    monkeypatch.setattr(mod, "urlretrieve", fake_urlretrieve)

    ok = mod.download_file("https://example/small.zim", dest, "small")

    assert ok is False
    assert not dest.exists(), "truncated file must not be promoted to dest_path"
    assert not (dest.parent / "small.zim.part").exists(), ".part must be cleaned up"


def test_successful_download_atomically_replaces(mod, tmp_path, monkeypatch):
    """A successful download lands the full bytes at dest_path (M34)."""
    dest = tmp_path / "withns" / "small.zim"

    def fake_urlretrieve(url, filename, reporthook=None):
        Path(filename).write_bytes(b"complete-zim-bytes")

    monkeypatch.setattr(mod, "urlretrieve", fake_urlretrieve)

    ok = mod.download_file("https://example/small.zim", dest, "small")

    assert ok is True
    assert dest.read_bytes() == b"complete-zim-bytes"
    assert not (dest.parent / "small.zim.part").exists()


class _ScriptedServer:
    """A local HTTP server that gives each request the next scripted answer.

    ``"cut"`` promises more bytes than it sends, like a dropped transfer, and
    ``"hang up"`` closes the connection without answering. Requests past the end of the script repeat its last answer.
    """

    BODY = b"complete-zim-bytes"

    def __init__(self, *answers):
        self.requests = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                answer = answers[min(outer.requests, len(answers) - 1)]
                outer.requests += 1
                if answer == "hang up":
                    return
                self.send_response(200 if answer == "cut" else answer)
                sent = outer.BODY[:4] if answer == "cut" else outer.BODY
                self.send_header("Content-Length", str(len(outer.BODY)))
                self.end_headers()
                self.wfile.write(sent)

            def log_message(self, *args):
                """Keep the test output clean."""

        self._http = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._http.server_port}/small.zim"

    def __enter__(self):
        threading.Thread(
            target=self._http.serve_forever, args=(0.01,), daemon=True
        ).start()
        return self

    def __exit__(self, *exc):
        self._http.shutdown()
        self._http.server_close()


@pytest.fixture
def waits(mod, monkeypatch):
    """Record the waits between attempts instead of sitting through them."""
    recorded = []
    monkeypatch.setattr(mod.time, "sleep", recorded.append)
    return recorded


@pytest.mark.parametrize("hiccup", [503, 429, "cut", "hang up"])
def test_a_passing_server_fault_is_retried(mod, tmp_path, waits, hiccup):
    """One bad answer from the file host must not fail a whole CI job.

    The host answers some requests ``503 Backend.max_conn reached`` when busy,
    and serves the same file a moment later.
    """
    dest = tmp_path / "small.zim"

    with _ScriptedServer(hiccup, 200) as server:
        ok = mod.download_file(server.url, dest, "small")

    assert ok is True
    assert dest.read_bytes() == server.BODY
    assert server.requests == 2
    assert len(waits) == 1
    assert waits[0] > 0


def test_retries_give_up_on_a_host_that_stays_down(mod, tmp_path, waits):
    """The attempts are bounded, spaced further apart, and leave nothing behind."""
    dest = tmp_path / "small.zim"

    with _ScriptedServer(503) as server:
        ok = mod.download_file(server.url, dest, "small")

    assert ok is False
    assert server.requests == 4
    assert len(waits) == 3
    assert waits == sorted(set(waits))
    assert list(tmp_path.iterdir()) == []


def test_a_missing_file_is_not_retried(mod, tmp_path, waits):
    """A 404 means the list here is wrong; asking again cannot fix that."""
    with _ScriptedServer(404, 200) as server:
        ok = mod.download_file(server.url, tmp_path / "small.zim", "small")

    assert ok is False
    assert server.requests == 1
    assert waits == []


@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        (TimeoutError("read timed out"), True),
        (PermissionError("read-only directory"), False),
        (OSError(28, "No space left on device"), False),
        (KeyboardInterrupt(), False),
    ],
)
def test_only_network_faults_are_worth_retrying(mod, fault, expected):
    """A full disk or a Ctrl-C must stop the script, not start a countdown."""
    assert mod._is_worth_retrying(fault) is expected
