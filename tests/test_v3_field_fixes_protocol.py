"""Wire-level regression tests for the v3.0.0 field-sweep protocol defects.

Each test drives a real client session over in-memory streams (the pattern
``test_mcp_session.py`` established) so the assertions are on the JSON-RPC
error a client actually receives — the code, the message, and what the
message leaks — rather than on a handler's return value.

Defect ids refer to the 2026-08-19 field report:

- D54: modern-era (2026-07-28) ``prompts/get`` collapsed every client
  mistake to ``-32603 Internal server error`` with no detail.
- D55: legacy-era ``prompts/get`` errors rode the SDK's ``code=0`` catch-all.
- D57: prompt error text leaked pydantic boilerplate,
  ``register_prompts.<locals>`` paths and Python ``set`` reprs.
- D56: the stdio transport silently dropped malformed JSON, batch arrays and
  invalid request frames — no ``-32700`` / ``-32600`` was ever written.

Round-two ids refer to the 2026-08-20 re-verification of the fix branch:

- R2-1: stdin EOF cancelled requests the server had already read, so a
  one-shot ``printf '<request>' | server`` got no answer at all.
- R2-2: a request carrying ``"id": null`` validated as a notification and
  vanished without a response or a log line.
"""

import io
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, AsyncIterator, Iterator

import anyio
import pytest
from mcp import ClientSession
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import MCPError
from mcp.shared.memory import create_client_server_memory_streams
from mcp_types import INTERNAL_ERROR, INVALID_PARAMS, INVALID_REQUEST, PARSE_ERROR

from openzim_mcp.config import OpenZimMcpConfig
from openzim_mcp.server import OpenZimMcpServer

# Fragments that must never appear in a prompt error message: SDK function
# paths, pydantic's rendered validation report, and Python collection reprs.
_LEAK_MARKERS = (
    "<locals>",
    "pydantic",
    "validation error",
    "input_value",
    "{'",
    "Error rendering prompt",
)


@asynccontextmanager
async def _client(
    tmp_path: Path, *, modern: bool, server: OpenZimMcpServer | None = None
) -> AsyncIterator[Any]:
    """A connected client on the legacy (``initialize``) or modern (``discover``) era.

    ``raise_exceptions`` is left False so the server answers a handler fault
    on the wire exactly as it does in production — with it True the SDK would
    re-raise an unclassified exception and tear the session down, hiding the
    very response these tests assert on.
    """
    if server is None:
        config = OpenZimMcpConfig(
            allowed_directories=[str(tmp_path)], tool_mode="advanced"
        )
        server = OpenZimMcpServer(config)
    low = server.mcp._lowlevel_server
    async with create_client_server_memory_streams() as (
        client_streams,
        server_streams,
    ):
        client_read, client_write = client_streams
        server_read, server_write = server_streams
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(
                low.run,
                server_read,
                server_write,
                low.create_initialization_options(),
            )
            async with ClientSession(client_read, client_write) as session:
                if modern:
                    await session.discover()
                else:
                    await session.initialize()
                yield session
            task_group.cancel_scope.cancel()


async def _prompt_error(
    tmp_path: Path,
    *,
    modern: bool,
    name: str,
    arguments: dict[str, str] | None,
    server: OpenZimMcpServer | None = None,
) -> MCPError:
    """The JSON-RPC error a ``prompts/get`` call produces on the given era."""
    async with _client(tmp_path, modern=modern, server=server) as session:
        with anyio.fail_after(10):
            with pytest.raises(MCPError) as excinfo:
                await session.get_prompt(name, arguments)
    return excinfo.value


def _assert_clean(message: str) -> None:
    """D57: the message names things for a human, not for a Python debugger."""
    lowered = message.lower()
    for marker in _LEAK_MARKERS:
        assert marker.lower() not in lowered, f"{marker!r} leaked in {message!r}"


# --------------------------------------------------------------------------
# D54 — modern era: client mistakes are invalid params, not internal errors
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_modern_unknown_prompt_is_invalid_params(tmp_path: Path) -> None:
    """D54: an unknown prompt name is the caller's mistake and says which name."""
    error = await _prompt_error(tmp_path, modern=True, name="nope", arguments={})

    assert error.code == INVALID_PARAMS
    assert "nope" in error.message
    _assert_clean(error.message)


@pytest.mark.asyncio
async def test_modern_missing_arguments_are_invalid_params(tmp_path: Path) -> None:
    """D54: missing required arguments name the prompt and every missing arg."""
    error = await _prompt_error(tmp_path, modern=True, name="summarize", arguments={})

    assert error.code == INVALID_PARAMS
    assert "summarize" in error.message
    assert "zim_file_path" in error.message
    assert "entry_path" in error.message
    _assert_clean(error.message)


@pytest.mark.asyncio
async def test_modern_unexpected_argument_is_invalid_params(tmp_path: Path) -> None:
    """D54: an argument the prompt does not declare is named, not swallowed."""
    error = await _prompt_error(
        tmp_path,
        modern=True,
        name="research",
        arguments={"topic": "x", "bogus": "y"},
    )

    assert error.code == INVALID_PARAMS
    assert "research" in error.message
    assert "bogus" in error.message
    _assert_clean(error.message)


# --------------------------------------------------------------------------
# D55 — legacy era: real JSON-RPC codes instead of the SDK's code 0
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_legacy_unknown_prompt_is_invalid_params(tmp_path: Path) -> None:
    """D55: the legacy path must not answer with the meaningless code 0."""
    error = await _prompt_error(tmp_path, modern=False, name="nope", arguments={})

    assert error.code == INVALID_PARAMS
    assert "nope" in error.message
    _assert_clean(error.message)


@pytest.mark.asyncio
async def test_legacy_missing_arguments_are_invalid_params(tmp_path: Path) -> None:
    """D55: missing required arguments are -32602 on the legacy path too."""
    error = await _prompt_error(tmp_path, modern=False, name="summarize", arguments={})

    assert error.code == INVALID_PARAMS
    assert "zim_file_path" in error.message
    assert "entry_path" in error.message
    _assert_clean(error.message)


@pytest.mark.asyncio
async def test_legacy_render_fault_is_internal_error(tmp_path: Path) -> None:
    """D55: a fault inside a prompt body is -32603 and names only the prompt.

    The SDK's catch-all would put the raw exception text on the wire with
    code 0; a client must get a real code, and the exception's internals
    (here a fake absolute path) stay server-side.
    """
    config = OpenZimMcpConfig(allowed_directories=[str(tmp_path)], tool_mode="advanced")
    server = OpenZimMcpServer(config)

    @server.mcp.prompt("faulty")
    def faulty(topic: str) -> str:
        raise RuntimeError("boom at /srv/secret/location")

    error = await _prompt_error(
        tmp_path, modern=False, name="faulty", arguments={"topic": "x"}, server=server
    )

    assert error.code == INTERNAL_ERROR
    assert "faulty" in error.message
    assert "/srv/secret" not in error.message
    assert "boom" not in error.message


# --------------------------------------------------------------------------
# D57 — message quality: stable wording, no internals, deterministic order
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unexpected_argument_message_has_no_pydantic_text(
    tmp_path: Path,
) -> None:
    """D57: the offending argument is named; pydantic's report is not echoed."""
    error = await _prompt_error(
        tmp_path,
        modern=False,
        name="research",
        arguments={"topic": "x", "bogus": "y"},
    )

    assert "bogus" in error.message
    assert "register_prompts" not in error.message
    assert "errors.pydantic.dev" not in error.message
    assert "unexpected_keyword_argument" not in error.message
    _assert_clean(error.message)


@pytest.mark.asyncio
async def test_missing_arguments_are_listed_in_stable_order(tmp_path: Path) -> None:
    """D57: no ``set`` repr — the list is sorted so the text is deterministic."""
    error = await _prompt_error(tmp_path, modern=False, name="summarize", arguments={})

    assert "{'" not in error.message
    assert "'}" not in error.message
    assert error.message.index("entry_path") < error.message.index("zim_file_path")


# --------------------------------------------------------------------------
# D56 — stdio: malformed frames get a JSON-RPC error, not silence
# --------------------------------------------------------------------------

_LEGACY_OPENING = [
    json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "probe", "version": "0"},
            },
        }
    ),
    json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
]

_MODERN_META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
}
_MODERN_OPENING = [
    json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "ping",
            "params": {"_meta": _MODERN_META},
        }
    ),
]

_NOT_JSON = "{ this is not json"
_BATCH = json.dumps(
    [
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        {"jsonrpc": "2.0", "id": 3, "method": "ping"},
    ]
)
_NO_JSONRPC_MEMBER = json.dumps({"id": 4, "method": "ping"})
_BARE_STRING = json.dumps("just a string")


def _ping(request_id: int, *, modern: bool) -> str:
    frame: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": "ping"}
    if modern:
        frame["params"] = {"_meta": _MODERN_META}
    return json.dumps(frame)


# How long the stdin gate below waits for the answer it is holding EOF for.
# Only a broken server ever reaches it: the point of the bound is that such a
# server fails on the assertion that is missing its response rather than
# hanging the run.
_EOF_GATE_TIMEOUT_S = 10.0


class _ScriptedStdin(io.BytesIO):
    """The frames, then an EOF that can be withheld until ``release`` fires.

    ``stdio_server`` pulls stdin through ``anyio.wrap_file``, so every read
    runs on a worker thread: blocking here parks that thread, never the event
    loop. The block matters because the SDK's dispatcher answers only
    ``initialize`` inline and spawns every other handler into a task group
    whose cancel scope it cancels the instant its read stream ends — a
    trailing request whose answer is still queued behind the stdout writer
    loses it. Holding EOF back until the answer is on stdout is what makes a
    caller that drives the bare SDK deterministic.
    """

    def __init__(self, data: bytes, release: threading.Event | None) -> None:
        super().__init__(data)
        self._release = release

    def read(self, size: int | None = -1) -> bytes:
        chunk = super().read(size)
        if not chunk and size != 0 and self._release is not None:
            self._release.wait(_EOF_GATE_TIMEOUT_S)
        return chunk

    def read1(self, size: int | None = -1) -> bytes:
        return self.read(size)


class _CapturedStdout(io.BytesIO):
    """Captured stdout that can charge ``write_delay`` and open the EOF gate.

    ``release`` fires once a response for ``answered_id`` has been written, so
    a paired :class:`_ScriptedStdin` lets EOF through only after the answer is
    on the wire. ``write_delay`` charges each write what a loaded CI box
    charges the SDK's two ``write``/``flush`` worker-thread round trips per
    response — while the writer is inside them it is not parked on its
    zero-buffered receive, so the next handler blocks handing over its answer.
    """

    def __init__(
        self,
        *,
        release: threading.Event | None = None,
        answered_id: int | None = None,
        write_delay: float = 0.0,
    ) -> None:
        super().__init__()
        self._release = release
        self._answered_id = answered_id
        self._write_delay = write_delay

    def write(self, data: Any) -> int:  # type: ignore[override]
        if self._write_delay:
            time.sleep(self._write_delay)
        written = super().write(data)
        if self._release is not None and not self._release.is_set():
            if _by_id(_responses(self, complete_only=True), self._answered_id):
                self._release.set()
        return written


def _plug_std_streams(
    monkeypatch: pytest.MonkeyPatch,
    frames: list[str],
    *,
    hold_eof_until_answered: int | None = None,
    write_delay: float = 0.0,
) -> io.BytesIO:
    """Point ``sys.stdin``/``sys.stdout`` at in-memory bytes and return stdout.

    ``stdio_server()`` probes ``sys.stdin.buffer.fileno()`` to decide whether
    to claim fd 0/1; a ``BytesIO`` raises ``UnsupportedOperation`` there, so
    the SDK serves the wire from the in-memory buffers in place — the exact
    production code path, minus the descriptor surgery.

    ``hold_eof_until_answered`` withholds stdin's EOF until that request id
    has been answered. Only callers driving the *bare* SDK need it; the ones
    going through this server's wrapper must not ask for it, because the wrapper
    holding EOF open itself is the very behaviour they assert.
    """
    release = threading.Event() if hold_eof_until_answered is not None else None
    stdin_bytes = _ScriptedStdin("".join(f + "\n" for f in frames).encode(), release)
    stdout_bytes = _CapturedStdout(
        release=release,
        answered_id=hold_eof_until_answered,
        write_delay=write_delay,
    )
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(stdin_bytes, encoding="utf-8"))
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(stdout_bytes, encoding="utf-8"))
    return stdout_bytes


def _responses(
    stdout_bytes: io.BytesIO, *, complete_only: bool = False
) -> list[dict[str, Any]]:
    """The JSON frames on stdout.

    ``complete_only`` reads a buffer still being written: it stops at the last
    newline and skips anything that will not parse, so a half-written frame is
    simply not there yet instead of raising. It is also the only mode that
    tolerates undecodable bytes, since a snapshot can split a multi-byte
    character; a finished stream that will not decode is a wire defect and
    still raises.
    """
    raw = stdout_bytes.getvalue()
    text = raw.decode(errors="replace") if complete_only else raw.decode()
    if complete_only:
        text = text[: text.rfind("\n") + 1]
    parsed: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            frame = json.loads(line)
        except ValueError:
            if not complete_only:
                raise
            continue
        if isinstance(frame, dict) or not complete_only:
            parsed.append(frame)
    return parsed


async def _serve_stdio(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    frames: list[str],
    *,
    write_delay: float = 0.0,
) -> list[dict[str, Any]]:
    """Everything the server writes to stdout for ``frames`` then EOF.

    No stdin gate: this serves through ``run_stdio_async``, whose wrapper holds
    EOF open itself until the requests it forwarded are answered. Gating stdin
    here would hide a wrapper that stopped doing so.
    """
    config = OpenZimMcpConfig(allowed_directories=[str(tmp_path)], tool_mode="advanced")
    server = OpenZimMcpServer(config)
    stdout_bytes = _plug_std_streams(monkeypatch, frames, write_delay=write_delay)
    with anyio.fail_after(20):
        await server.mcp.run_stdio_async()
    return _responses(stdout_bytes)


async def _serve_stdio_bare(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    frames: list[str],
    *,
    hold_eof_until_answered: int,
    write_delay: float = 0.0,
) -> list[dict[str, Any]]:
    """The same, served by the SDK's own ``stdio_server`` with no wrapper.

    ``MCPServer.run_stdio_async`` minus this server's wiring, for the canaries
    that have to observe the upstream transport itself. The stdin gate is
    mandatory here: nothing else holds EOF back from the dispatcher, which
    cancels the handler of any request still being answered when it lands.
    """
    config = OpenZimMcpConfig(allowed_directories=[str(tmp_path)], tool_mode="advanced")
    low = OpenZimMcpServer(config).mcp._lowlevel_server
    stdout_bytes = _plug_std_streams(
        monkeypatch,
        frames,
        hold_eof_until_answered=hold_eof_until_answered,
        write_delay=write_delay,
    )
    with anyio.fail_after(20):
        async with stdio_server() as (read_stream, write_stream):
            await low.run(
                read_stream, write_stream, low.create_initialization_options()
            )
    return _responses(stdout_bytes)


def _by_id(responses: list[dict[str, Any]], request_id: Any) -> list[dict[str, Any]]:
    return [r for r in responses if "id" in r and r["id"] == request_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("modern", [False, True], ids=["legacy", "modern"])
async def test_stdio_answers_malformed_frames(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, modern: bool
) -> None:
    """D56: parse failures are -32700 with id null, bad requests -32600.

    A hand-rolled client waiting on ids 2-4 used to hang until its own
    timeout: the SDK's stdio reader forwards an undecodable line as a bare
    ``Exception`` item and the dispatcher drops it at debug level. The
    following well-formed ping must still be answered.

    Each gets exactly one answer. From mcp 2.4 the SDK answers some of these
    frames itself, so one that reached it would be answered twice.
    """
    opening = _MODERN_OPENING if modern else _LEGACY_OPENING
    responses = await _serve_stdio(
        monkeypatch,
        tmp_path,
        [
            *opening,
            _NOT_JSON,
            _BATCH,
            _NO_JSONRPC_MEMBER,
            _BARE_STRING,
            _ping(5, modern=modern),
        ],
    )

    errors = [r["error"] for r in responses if "error" in r]
    null_id_errors = [r["error"] for r in _by_id(responses, None)]

    assert [e["code"] for e in null_id_errors].count(PARSE_ERROR) == 1
    # The batch and the bare string: -32600, id null (no id can be recovered).
    assert [e["code"] for e in null_id_errors].count(INVALID_REQUEST) == 2
    # The object that carried a usable id gets it echoed back.
    (no_jsonrpc,) = _by_id(responses, 4)
    assert no_jsonrpc["error"]["code"] == INVALID_REQUEST
    # Nothing else went wrong, and good traffic is unaffected.
    assert len(errors) == 4
    (ping,) = _by_id(responses, 5)
    assert "result" in ping


@pytest.mark.asyncio
async def test_stdio_batch_rejection_says_why(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """D56: batches were removed in MCP 2025-06-18; the error should say so."""
    responses = await _serve_stdio(
        monkeypatch, tmp_path, [*_LEGACY_OPENING, _BATCH, _ping(5, modern=False)]
    )

    (batch_error,) = [r["error"] for r in _by_id(responses, None)]
    assert batch_error["code"] == INVALID_REQUEST
    assert "batch" in batch_error["message"].lower()


@pytest.mark.asyncio
async def test_stdio_ignores_blank_lines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A blank line carries no request anyone waits on; answering it would
    turn a client's keepalive newlines into a stream of -32700s."""
    responses = await _serve_stdio(
        monkeypatch, tmp_path, [*_LEGACY_OPENING, "", "   ", _ping(5, modern=False)]
    )

    assert [r for r in responses if "error" in r] == []
    (ping,) = _by_id(responses, 5)
    assert "result" in ping


@pytest.mark.asyncio
async def test_canary_sdk_stdio_still_drops_malformed_frames(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails the day the locked SDK answers undecodable lines and batches.

    This runs the SDK's own ``stdio_server`` under the lowlevel server —
    ``MCPServer.run_stdio_async`` minus the repo's wrapper — and pins the
    silence the wrapper exists to fill. (From mcp 2.4 the SDK answers a frame
    it can recognise as a request; ``sdk_compat`` says what that leaves.)
    When this fails, check the other two reasons listed there against the bare
    SDK. If they are gone too: delete
    ``stdio_server_answering_malformed_frames`` from ``sdk_compat.py``, the
    ``run_stdio_async`` override in ``mcp_envelope.py``, and this test. Keep
    the wire tests above — they assert the behavior either way.

    The trailing ping is the liveness half of the signal: without it a server
    that died on the first malformed frame would satisfy "no errors on the
    wire" and retire the wrapper by accident. It is answered by a *spawned*
    handler, so stdin holds EOF back until that answer lands — see
    ``_ScriptedStdin`` for what the bare SDK does to it otherwise.
    """
    responses = await _serve_stdio_bare(
        monkeypatch,
        tmp_path,
        [*_LEGACY_OPENING, _NOT_JSON, _BATCH, _ping(5, modern=False)],
        hold_eof_until_answered=5,
    )

    assert [r for r in responses if "error" in r] == []
    assert len(_by_id(responses, 5)) == 1


# The delay each stdout write is charged in the two tests below. Unloaded, the
# SDK's write/flush round trips cost microseconds and the ping's handler beats
# EOF by a single event-loop checkpoint; against the ungated harness 0.5ms lost
# the answer in 97 of 100 runs and 2ms in 100 of 100. 5ms leaves that margin no
# room at all, for about 20ms of suite time.
_SLOW_WRITE_DELAY_S = 0.005


@pytest.mark.asyncio
async def test_canary_answers_trailing_ping_under_a_slow_stdout_writer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The canary above is deterministic, not lucky.

    Its liveness assertion failed twice on 2026-09-04 — once on a PR's CI and
    once in the release job, where it blocked the v3.3.0 publish — because the
    bare SDK's dispatcher cancels every spawned handler the moment stdin ends
    and the ping's answer is queued behind a stdout writer that is off the
    event loop in ``write``/``flush`` threads. Charging those writes a delay
    reproduces the loaded runner that lost the race; the gate survives it.
    """
    responses = await _serve_stdio_bare(
        monkeypatch,
        tmp_path,
        [*_LEGACY_OPENING, _NOT_JSON, _BATCH, _ping(5, modern=False)],
        hold_eof_until_answered=5,
        write_delay=_SLOW_WRITE_DELAY_S,
    )

    assert len(_by_id(responses, 1)) == 1, "the inline initialize was not answered"
    assert len(_by_id(responses, 5)) == 1, (
        "the trailing ping went unanswered: EOF reached the dispatcher before "
        f"its spawned handler could hand the answer over; got {responses!r}"
    )
    assert "result" in _by_id(responses, 5)[0]


@pytest.mark.asyncio
async def test_wrapper_answers_trailing_ping_under_a_slow_stdout_writer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The canary's neighbours need no stdin gate, and this is why.

    Every other stdio test here serves through ``run_stdio_async``, whose
    wrapper holds EOF until the requests it forwarded are answered. Under the
    same slow writer that costs the bare SDK its trailing answer, the wrapper
    keeps it — so ``_serve_stdio`` can keep proving that drain rather than
    papering over its absence with a gate.
    """
    responses = await _serve_stdio(
        monkeypatch,
        tmp_path,
        [*_LEGACY_OPENING, _NOT_JSON, _BATCH, _ping(5, modern=False)],
        write_delay=_SLOW_WRITE_DELAY_S,
    )

    assert len(_by_id(responses, 5)) == 1, (
        "the wrapper abandoned a request it had already read; " f"got {responses!r}"
    )
    assert "result" in _by_id(responses, 5)[0]


# --------------------------------------------------------------------------
# R2-1 — stdio: EOF stops reading, not answering
# --------------------------------------------------------------------------


def _modern(request_id: int, method: str) -> str:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": {"_meta": _MODERN_META},
        }
    )


def _one_shot_stdio(
    tmp_path: Path, frames: list[str], *, answer_timeout: float = 30.0
) -> tuple[list[dict[str, Any]], int, str]:
    """Pipe ``frames`` then EOF into a real stdio server; what it wrote back.

    Reproduces ``printf '<request>' | server``: stdin closes the instant the
    last frame is written. The first stdout line is awaited on a reader thread
    with a deadline, so a server that answers nothing fails the test instead
    of hanging it; the exit is then awaited separately, so a server that
    answers but lingers is told apart from one that never answers.
    """
    # An allowed directory holding no ``.zim`` now draws a startup warning
    # telling the operator where to get an archive — a real signal, and one
    # this test's blanket ``"WARNING" not in stderr`` would otherwise read as
    # the protocol-layer regression it is actually watching for. Give the
    # server a nominal archive so the assertion keeps its full strength. None
    # of the one-shot methods here (initialize / ping / tools|prompts list)
    # opens an archive, so the bytes never have to be a valid ZIM.
    (tmp_path / "sample.zim").write_bytes(b"placeholder")
    stderr_path = tmp_path / "server.stderr"
    with stderr_path.open("wb") as stderr:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "openzim_mcp",
                "--mode",
                "advanced",
                "--transport",
                "stdio",
                str(tmp_path),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            env=os.environ.copy(),
        )
    assert proc.stdin is not None
    assert proc.stdout is not None
    lines: queue.Queue[bytes] = queue.Queue()
    stdout = proc.stdout

    def pump() -> None:
        for line in stdout:
            lines.put(line)
        lines.put(b"")

    threading.Thread(target=pump, daemon=True).start()
    # ``None`` means the deadline passed with nothing on stdout; ``b""`` is the
    # pump's EOF sentinel, i.e. the server exited without answering.
    first: bytes | None = None
    try:
        proc.stdin.write("".join(f + "\n" for f in frames).encode())
        proc.stdin.close()
        with suppress(queue.Empty):
            first = lines.get(timeout=answer_timeout)
        assert first is not None, (
            f"no response within {answer_timeout}s of EOF; stderr:\n"
            + stderr_path.read_text()
        )
        assert first != b"", "server exited without answering; stderr:\n" + (
            stderr_path.read_text()
        )
        returncode = proc.wait(timeout=20)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    received = [first]
    while (line := lines.get(timeout=5)) != b"":
        received.append(line)
    responses = [json.loads(line) for line in received if line.strip()]
    return responses, returncode, stderr_path.read_text()


@pytest.mark.parametrize(
    ("frames", "answered_id"),
    [
        pytest.param([_modern(1, "tools/list")], 1, id="modern-tools-list"),
        pytest.param([_ping(1, modern=True)], 1, id="modern-ping"),
        pytest.param([_modern(1, "prompts/list")], 1, id="modern-prompts-list"),
        pytest.param(_LEGACY_OPENING[:1], 1, id="legacy-initialize"),
        pytest.param(
            [*_LEGACY_OPENING, _ping(2, modern=False)], 2, id="legacy-opening-ping"
        ),
    ],
)
def test_stdio_one_shot_request_is_answered_after_eof(
    tmp_path: Path, frames: list[str], answered_id: int
) -> None:
    """R2-1: a request read before EOF is answered; EOF only stops reading.

    The frame layer used to close its side the moment stdin hit EOF, and the
    SDK dispatcher cancels every in-flight handler when its read stream
    ends — so a modern one-shot lost its only request every time, and a
    legacy ``initialize`` + ``initialized`` + ``ping`` lost the ping on a
    scheduler race. The server must drain what it has read, then exit.
    """
    responses, returncode, stderr = _one_shot_stdio(tmp_path, frames)

    (answer,) = _by_id(responses, answered_id)
    assert "result" in answer, answer
    assert returncode == 0, stderr
    assert "WARNING" not in stderr, stderr


# --------------------------------------------------------------------------
# R2-2 — stdio: a null-id request is an invalid request, not a notification
# --------------------------------------------------------------------------


def _null_id_request(method: str, *, modern: bool) -> str:
    frame: dict[str, Any] = {"jsonrpc": "2.0", "id": None, "method": method}
    if modern:
        frame["params"] = {"_meta": _MODERN_META}
    return json.dumps(frame)


class _WarningCapture(logging.Handler):
    """WARNING records from ``openzim_mcp.sdk_compat``, caught on the module logger.

    ``OpenZimMcpConfig.setup_logging`` runs ``logging.basicConfig(force=True)``
    while the server is constructed, which strips pytest's ``caplog`` handler
    off the root; a handler on the module logger survives that reset.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@pytest.fixture
def sdk_compat_warnings() -> Iterator[list[str]]:
    handler = _WarningCapture()
    module_logger = logging.getLogger("openzim_mcp.sdk_compat")
    module_logger.addHandler(handler)
    try:
        yield handler.messages
    finally:
        module_logger.removeHandler(handler)


@pytest.mark.asyncio
@pytest.mark.parametrize("modern", [False, True], ids=["legacy", "modern"])
async def test_stdio_rejects_null_id_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sdk_compat_warnings: list[str],
    modern: bool,
) -> None:
    """R2-2: ``"id": null`` on a request gets -32600 (id null) and a WARNING.

    The SDK's message adapter ignores unknown members, so the frame validated
    as a ``ping`` *notification* and was dropped at debug level — the client
    that sent it waited forever with no diagnostic on either side.
    """
    opening = _MODERN_OPENING if modern else _LEGACY_OPENING
    responses = await _serve_stdio(
        monkeypatch,
        tmp_path,
        [
            *opening,
            _null_id_request("ping", modern=modern),
            _null_id_request("tools/list", modern=modern),
            _ping(5, modern=modern),
        ],
    )

    null_id_errors = [r["error"] for r in _by_id(responses, None)]
    assert [e["code"] for e in null_id_errors] == [INVALID_REQUEST] * 2
    for error in null_id_errors:
        assert error["message"].startswith("Invalid Request")
        assert "null" in error["message"]
    assert len([r for r in responses if "error" in r]) == 2
    (ping,) = _by_id(responses, 5)
    assert "result" in ping
    assert len(sdk_compat_warnings) == 2
    assert all(str(INVALID_REQUEST) in message for message in sdk_compat_warnings)


@pytest.mark.asyncio
async def test_stdio_null_id_response_frames_are_not_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A null id is legal on an *error response* (one to an unparseable
    request); only a frame with a ``method`` is a request, and only that
    shape earns the -32600."""
    client_error = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": PARSE_ERROR, "message": "Parse error"},
        }
    )
    responses = await _serve_stdio(
        monkeypatch, tmp_path, [*_LEGACY_OPENING, client_error, _ping(5, modern=False)]
    )

    assert [r for r in responses if "error" in r] == []
    (ping,) = _by_id(responses, 5)
    assert "result" in ping


def test_stdio_null_id_request_is_rejected_on_the_wire(tmp_path: Path) -> None:
    """R2-2 end to end: the real process answers the null-id one-shot."""
    responses, returncode, stderr = _one_shot_stdio(
        tmp_path, [_null_id_request("ping", modern=False)]
    )

    (rejection,) = responses
    assert rejection["id"] is None
    assert rejection["error"]["code"] == INVALID_REQUEST
    assert returncode == 0, stderr
    assert "WARNING" in stderr, stderr
