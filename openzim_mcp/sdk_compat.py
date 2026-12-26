"""Where this server departs from the pinned MCP SDK's behaviour.

Two residents. Each has a canary test pinning the upstream behaviour it
works around, so a shift underneath us surfaces as a test failure rather
than as silent drift. Only the second can ever be *retired* by that signal:
its canary fails when the SDK fixes the defect itself, while the first works
around a deliberate spec decision that leaves nothing to wait for.

The first is the ping keepalive shim. The SDK's per-version method tables lack
``("ping", "2026-07-28")`` because the revision itself does:
``PingRequest`` appears nowhere in ``schema/2026-07-28/schema.json``, and
https://github.com/modelcontextprotocol/python-sdk/issues/3273 was closed
not-planned on 2026-08-20 as "intended behaviour of the 2026-07-28 MCP
spec". The absence bites in both directions that matter to a server:
``CLIENT_REQUESTS`` (the runner's version gate, so the request dies as
-32601 before the SDK's own ping handler is consulted) and ``SERVER_RESULTS``
(the outbound sieve, so filling only the gate would turn the miss into an
unhandled ``KeyError`` mid-response). A modern client that pings on a
keepalive timer — FastMCP 4 does — sees an error per ping and flaps the
connection, which is why this server answers ping on a revision that
dropped it.

The tables are ``MappingProxyType`` views over module-private dicts, and the
SDK binds them as call-time *defaults*, so neither rebinding the module
attribute nor passing ``surface=`` from our layer can reach the runner's
calls. The one seam that reaches every consumer is the dict under the proxy:
a proxy is a live view, so inserting the missing rows there reaches the gate
and the sieve at once. ``gc.get_referents`` is how CPython hands out that
dict; it is deliberate surgery on SDK internals, confined to this module and
covered by ``tests/test_sdk_ping_shim.py``.

No retirement condition: ping is absent from 2026-07-28 on purpose, so no
SDK release is going to ship these rows and the shim is a permanent
deviation from the revision, held for clients that keepalive-ping. The
canary in ``tests/test_sdk_ping_shim.py`` therefore pins upstream's stance
rather than counting down to a fix, and fails only if that stance reverses.
Keeping the shim versus dropping ping on modern connections was decided
in issue #371 (2026-08-24): keep, permanently. Deleting it would regress
every client that pings on a timer and save nothing, and the deviation is
one of tolerance — it adds an answer to a request the revision declines to
define, so a client that never pings cannot observe it.

The second is :func:`stdio_server_answering_malformed_frames`, which wires
around the SDK's stdio transport to fix three things its stdio path gets
wrong. It is wiring rather than surgery, which is why it needs no
private-dict access: the wrapper hands the SDK its stdin lines, and answers
the ones the SDK would refuse before the SDK sees them.

- Malformed frames. JSON-RPC 2.0 requires a ``-32700`` (id null) for a parse
  failure and a ``-32600`` for an invalid Request object. From mcp 2.4 the
  SDK's stdio reader answers a line it can still recognise as a *request*
  (an object with ``id`` and ``method``). It stays silent on the rest:
  undecodable JSON, a JSON-RPC batch array, a bare string. A hand-rolled
  client that sent one of those hangs with no diagnostic anywhere.
- Borrowed ids. The answer the SDK does give echoes the frame's id without
  asking whether a request with that id is still being handled, so the
  client gets an error for a call that then also succeeds. The wrapper
  answers those with a null id. It also says what is wrong in the words
  ``rejection_for_http_body`` uses for the HTTP transport, where the SDK says
  "Invalid request".
- EOF. The dispatcher cancels every in-flight handler the instant its read
  stream ends, so a client that closes stdin right after its request —
  ``printf '<request>' | server`` — never gets the answer. The wrapper holds
  EOF back until the requests it passed on have been answered (bounded by
  ``STDIN_EOF_DRAIN_TIMEOUT_S``).

The SDK answers a refused request itself *and* still forwards the failure to
the read stream, so a layer that answers from the read stream, as this one did
until mcp 2.4, answers twice. That is why the screening sits in front.

Retirement: the canary in ``tests/test_v3_field_fixes_protocol.py`` runs the
SDK's stdio server bare and fails when it starts answering undecodable lines
and batches; check the borrowed-id and one-shot wire tests against the
bare SDK at the same time. When all three hold upstream, delete the wrapper
and the ``run_stdio_async`` override in ``mcp_envelope.py``; the wire tests
stay.
"""

import gc
import json
import logging
import sys
from collections import Counter
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from types import TracebackType
from typing import Any, cast

import anyio
from mcp.server.stdio import stdio_server
from mcp.shared._stream_protocols import ReadStream, WriteStream
from mcp.shared.dispatcher import coerce_request_id
from mcp.shared.jsonrpc_dispatcher import cancelled_request_id_from_params
from mcp.shared.message import SessionMessage
from mcp_types import (
    INVALID_REQUEST,
    PARSE_ERROR,
    ErrorData,
    JSONRPCError,
    JSONRPCMessage,
    JSONRPCNotification,
    JSONRPCRequest,
    JSONRPCResponse,
    RequestId,
    jsonrpc_message_adapter,
)
from mcp_types.methods import CLIENT_REQUESTS, SERVER_RESULTS
from pydantic import ValidationError

logger = logging.getLogger(__name__)

MODERN_PING_ROW = ("ping", "2026-07-28")

# How long, after stdin closes, already-read requests may still be answered.
#
# EOF means the client has nothing more to say, not that it has stopped
# listening: ``printf '<request>' | server`` closes stdin before the server
# has even parsed the line. The SDK dispatcher cancels every in-flight handler
# the moment its read stream ends, so the frame layer holds that EOF back
# until each request it forwarded has been answered — bounded, because a
# handler that never answers (none of this server's do, but the bound is what
# makes that claim safe) must not keep the process alive after its client
# hung up.
STDIN_EOF_DRAIN_TIMEOUT_S = 30.0

# The newest revision whose ping rows upstream does define. 2026-07-28 defines
# no ping at all, so there is no modern frame model to copy: the modern rows
# reuse the last revision that has one, which is exactly what "ping on a modern
# connection" means here and also keeps this module off the ``mcp_types._v*``
# internal packages.
_PREVIOUS_PING_ROW = ("ping", "2025-11-25")

# Captured before ``install_ping_keepalive_shim`` can have run: the module
# body executes on first import and the only caller lives below it. The canary
# test asserts this is still False — not because a fix is pending (2026-07-28
# drops ping deliberately) but because a flip would mean upstream reversed
# that. A flip retires the shim rather than reopening the keep-or-drop call
# settled in issue #371: ``install_ping_keepalive_shim`` is already a no-op
# against an SDK that defines the rows itself, so it becomes redundant code
# to delete, not a decision to remake.
UPSTREAM_DEFINES_MODERN_PING = (
    MODERN_PING_ROW in CLIENT_REQUESTS and MODERN_PING_ROW in SERVER_RESULTS
)


def _underlying_dict(proxy: Mapping[Any, Any]) -> dict[Any, Any]:
    """The mutable dict a ``MappingProxyType`` is a view of."""
    return cast(dict[Any, Any], gc.get_referents(proxy)[0])


def install_ping_keepalive_shim() -> bool:
    """Add ping's 2026-07-28 rows to the SDK's method tables.

    Idempotent, and a no-op against an SDK that defines the rows itself.
    Returns True when anything was added, so a caller (or test) can tell a
    real install from a redundant one.
    """
    added = False
    for table in (CLIENT_REQUESTS, SERVER_RESULTS):
        rows = _underlying_dict(table)
        if MODERN_PING_ROW not in rows:
            rows[MODERN_PING_ROW] = rows[_PREVIOUS_PING_ROW]
            added = True
    if added:
        logger.debug(
            "Installed the ping keepalive shim; 2026-07-28 defines no ping, "
            "so this server answers it anyway to keep modern connections alive"
        )
    return added


# One rejection vocabulary for both transports. The stdio layer and the HTTP
# body gate answer the same malformed shape with the same code and the same
# sentence, so a client author reading either log learns the same thing —
# rather than "batches are not supported by MCP (removed in 2025-06-18)" on
# one transport and a 1.2 KB pydantic union dump under the wrong code on the
# other.
_BATCH_UNSUPPORTED = (
    "Invalid Request: JSON-RPC batches are not supported by MCP "
    "(removed in 2025-06-18); send one message per request"
)
_NOT_AN_OBJECT = "Invalid Request: a JSON-RPC message must be an object"
_NOT_JSONRPC_20 = (
    "Invalid Request: not a JSON-RPC 2.0 request, notification or response"
)


def _rejection(code: int, message: str, request_id: RequestId | None) -> JSONRPCError:
    return JSONRPCError(
        jsonrpc="2.0", id=request_id, error=ErrorData(code=code, message=message)
    )


def _usable_request_id(value: Any) -> RequestId | None:
    """``value`` if it is an id the wire accepts (str or non-bool int), else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, str)):
        return value
    return None


def _recoverable_request_id(raw: Any) -> RequestId | None:
    """The id of a request the standard library can read and pydantic cannot.

    Nesting past pydantic's limit or a lone surrogate makes a line undecodable
    to the SDK, yet the id beside it may be perfectly usable, and a client is
    waiting on it.
    """
    try:
        frame = json.loads(raw)
        if not isinstance(frame, dict) or "method" not in frame:
            return None
        request_id = _usable_request_id(frame.get("id"))
        if isinstance(request_id, str):
            request_id.encode()  # a lone surrogate could not be sent back
    except (TypeError, ValueError, RecursionError):
        return None
    return request_id


def _rejected_frame(errors: list[Any]) -> Any:
    """Recover the decoded frame from a shape-validation failure.

    pydantic reports the whole value as ``input`` for a top-level error (loc
    is just the union member) and the parent object for a ``missing`` field;
    one of the two is present for every frame the union can reject.
    """
    for err in errors:
        loc = err.get("loc", ())
        if len(loc) <= 1 or (err.get("type") == "missing" and len(loc) == 2):
            return err.get("input")
    return None


def rejection_for_frame(exc: ValidationError) -> JSONRPCError:
    """The JSON-RPC error a line the SDK's adapter refused deserves."""
    errors = exc.errors()
    raw = next(
        (e.get("input") for e in errors if e.get("type") == "json_invalid"), None
    )
    if raw is not None:
        return _rejection(
            PARSE_ERROR,
            "Parse error: the line is not valid JSON",
            _recoverable_request_id(raw),
        )
    frame = _rejected_frame(errors)
    if isinstance(frame, list):
        return _rejection(INVALID_REQUEST, _BATCH_UNSUPPORTED, None)
    if not isinstance(frame, dict):
        return _rejection(INVALID_REQUEST, _NOT_AN_OBJECT, None)
    return _rejection(
        INVALID_REQUEST,
        _NOT_JSONRPC_20,
        _usable_request_id(frame.get("id")),
    )


def _render_unusable_id(value: Any) -> str:
    """The offending id, as JSON, short enough to put in an error message."""
    try:
        rendered = json.dumps(value)
    except (TypeError, ValueError):  # pragma: no cover - json.loads output only
        rendered = repr(value)
    return rendered if len(rendered) <= 40 else rendered[:37] + "..."


def invalid_request_id_rejection(frame: Any) -> JSONRPCError | None:
    """The -32600 a request whose id the wire cannot carry deserves, else None.

    The SDK's message adapter ignores members it does not know and types the
    id as ``str | int`` (strict, so not ``bool``), so a request carrying any
    other id — ``null``, ``3.0``, ``1e21``, ``true``, ``[1]``, ``{"a": 1}`` —
    validates as a *notification* of the same method. Until mcp 2.4 it was then
    dropped without a trace; the SDK now answers "Invalid request", which does
    not say that the id is the problem. ``3.0`` is not contrived, because a
    whole number held in a float is what several languages' JSON encoders emit.

    JSON-RPC 2.0 and the MCP schema both define a request id as a string or an
    integer, so a frame with a ``method`` and any other id is an invalid
    Request, answered with id null like the other -32600s here — there is no
    usable id to echo, which is the whole complaint.

    A ``notifications/`` method is the exception, as it is in the SDK from mcp
    2.4. Some clients write a notification's absent id as ``"id": null``; no
    one is waiting for an answer, and refusing ``notifications/initialized``
    can cost the client its connection. With a *usable* id the same method is
    a request, and the SDK answers it as one.

    This helper leaves every frame without a ``method`` alone: an ``error``
    response with a null id is legal and passes through untouched, while a
    ``result`` response with a null id is rejected downstream by the SDK's
    adapter with the generic -32600 (JSON-RPC 2.0 permits a null id only on
    error responses).
    """
    if not (isinstance(frame, dict) and "method" in frame and "id" in frame):
        return None
    if _usable_request_id(frame["id"]) is not None:
        return None
    method = frame["method"]
    if isinstance(method, str) and method.startswith("notifications/"):
        return None
    return _rejection(
        INVALID_REQUEST,
        "Invalid Request: a request id must be a string or an integer, not "
        f"{_render_unusable_id(frame['id'])}; omit the id to send a "
        "notification",
        None,
    )


def invalid_request_id_rejection_for_line(line: str) -> JSONRPCError | None:
    """:func:`invalid_request_id_rejection` for one raw stdin line."""
    # The substring test only skips the parse; it must never decide the
    # answer. JSON escapes spell the same key without the substring
    # (``"\u0069d"`` decodes to ``id``), so any line with a backslash is
    # parsed.
    if '"id"' not in line and "\\" not in line:
        return None
    try:
        frame = json.loads(line)
    except (ValueError, RecursionError):
        # Not decodable, so there is no id to judge: ``rejection_for_frame``
        # answers it with -32700. ``RecursionError`` is a ``RuntimeError``,
        # and escaping from here it would end the reader and the process.
        return None
    return invalid_request_id_rejection(frame)


def rejection_for_http_body(body: bytes) -> JSONRPCError | None:
    """The curated rejection an HTTP request body deserves, else None.

    ``None`` means "let the SDK answer": the gate this backs must never turn
    away a body the transport would have served, so only shapes the SDK
    already refuses are classified here.

    Until mcp 2.4 the SDK's HTTP path answered the envelope-level failures with
    ``-32602`` and a ~1.2 KB pydantic union dump, and took an unusable id with
    ``202 Accepted`` before dropping it. It now answers all of them ``-32600``
    "Body must be a single JSON-RPC message", which is correct but names
    neither the batch nor the id. The shared sentences do, on both transports.

    Undecodable JSON is deliberately *not* claimed: the SDK's in-session HTTP
    path already answers it with a correct ``-32700``, and so does the
    stateless path (``OPENZIM_MCP_STATELESS_HTTP``); on the default stateful
    server the sessionless path's ``Missing session ID`` is a documented
    decision of its own gate.
    """
    try:
        frame = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if isinstance(frame, list):
        return _rejection(INVALID_REQUEST, _BATCH_UNSUPPORTED, None)
    if not isinstance(frame, dict):
        return _rejection(INVALID_REQUEST, _NOT_AN_OBJECT, None)
    unusable_id = invalid_request_id_rejection(frame)
    if unusable_id is not None:
        return unusable_id
    if "method" in frame and frame.get("jsonrpc") != "2.0":
        return _rejection(
            INVALID_REQUEST,
            _NOT_JSONRPC_20,
            _usable_request_id(frame.get("id")),
        )
    return None


async def _send_rejection(
    rejection: JSONRPCError, write_stream: WriteStream[SessionMessage]
) -> None:
    logger.warning(
        "rejected a malformed stdio frame with %d: %s",
        rejection.error.code,
        rejection.error.message,
    )
    try:
        await write_stream.send(SessionMessage(rejection))
    except (anyio.ClosedResourceError, anyio.BrokenResourceError):
        logger.debug("dropped rejection for a malformed frame: write stream closed")


class _InFlightRequests:
    """Client requests forwarded to the serving loop and not yet answered.

    Keyed the way the dispatcher keys its own in-flight table (``"7"`` and
    ``7`` are one id), and counted rather than set-membered so two requests
    that share an id both have to be answered. A ``notifications/cancelled``
    retires its id: the dispatcher never answers a cancelled request, so
    waiting for that answer would only delay the exit.
    """

    def __init__(self) -> None:
        self._pending: Counter[RequestId] = Counter()
        self._drained = anyio.Event()
        self._drained.set()

    def __len__(self) -> int:
        return sum(self._pending.values())

    def __contains__(self, request_id: object) -> bool:
        if isinstance(request_id, bool) or not isinstance(request_id, (int, str)):
            return False
        return coerce_request_id(request_id) in self._pending

    def note_read(self, message: JSONRPCMessage) -> None:
        if isinstance(message, JSONRPCRequest):
            self._pending[coerce_request_id(message.id)] += 1
            self._drained = anyio.Event()
        elif (
            isinstance(message, JSONRPCNotification)
            and message.method == "notifications/cancelled"
        ):
            cancelled = cancelled_request_id_from_params(message.params)
            if cancelled is not None:
                self._retire(cancelled)

    def note_written(self, message: JSONRPCMessage) -> None:
        if isinstance(message, (JSONRPCResponse, JSONRPCError)) and (
            message.id is not None
        ):
            self._retire(message.id)

    def _retire(self, request_id: RequestId) -> None:
        key = coerce_request_id(request_id)
        if self._pending[key] > 1:
            self._pending[key] -= 1
            return
        self._pending.pop(key, None)
        if not self._pending:
            self._drained.set()

    async def wait_drained(self) -> None:
        while self._pending:
            await self._drained.wait()


class _AnsweringWriteStream:
    """The transport's write stream, retiring each request it answers.

    Retirement happens only after the send has completed — the SDK's stdout
    writer then owns the frame and flushes it before the transport exits —
    so EOF can never be released on a response that is still in a buffer.
    """

    def __init__(
        self, inner: WriteStream[SessionMessage], in_flight: _InFlightRequests
    ) -> None:
        self._inner = inner
        self._in_flight = in_flight

    async def send(self, item: SessionMessage, /) -> None:
        await self._inner.send(item)
        self._in_flight.note_written(item.message)

    async def aclose(self) -> None:
        await self._inner.aclose()

    async def __aenter__(self) -> "_AnsweringWriteStream":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()


async def _drain_after_eof(in_flight: _InFlightRequests) -> None:
    """Hold the serving loop's EOF until forwarded requests are answered."""
    if not in_flight:
        return
    logger.debug("stdin closed with %d request(s) in flight; draining", len(in_flight))
    with anyio.move_on_after(STDIN_EOF_DRAIN_TIMEOUT_S) as drain:
        await in_flight.wait_drained()
    if drain.cancelled_caught:
        logger.warning(
            "stdin closed %.0fs ago and %d request(s) are still unanswered; "
            "abandoning them",
            STDIN_EOF_DRAIN_TIMEOUT_S,
            len(in_flight),
        )


class _StdinFrames:
    """Lines of ``sys.stdin`` for the SDK's reader, minus those it would refuse.

    Passed to ``stdio_server(stdin=...)``, the public seam for seeing a line
    before the SDK does. Each line is judged here with the SDK's own adapter:
    one that passes is noted as in flight and handed on verbatim, one that
    does not is answered and never reaches the SDK, whose own answer would
    make two. Decoding mirrors the SDK's stdin wrapper (UTF-8, undecodable
    bytes replaced, so a bad byte is a -32700 rather than a dead reader).

    Rejections are written from the reader itself, in line order, on the write
    stream ``answer_on`` binds once the transport exists; reading waits for
    that binding rather than for a scheduling accident. Noting a request
    before yielding its line means a later line borrowing its id always finds
    it in flight.

    Ending the iteration is what ends the serving loop, so at EOF it first
    waits for the requests already handed on to be answered.
    """

    def __init__(self, in_flight: _InFlightRequests) -> None:
        self._in_flight = in_flight
        self._write_stream: WriteStream[SessionMessage] | None = None
        self._bound = anyio.Event()

    def answer_on(self, write_stream: WriteStream[SessionMessage]) -> None:
        self._write_stream = write_stream
        self._bound.set()

    async def __aiter__(self) -> AsyncIterator[str]:
        await self._bound.wait()
        async for raw in anyio.wrap_file(sys.stdin.buffer):
            line = raw.decode("utf-8", errors="replace")
            if not line.strip():
                # A keepalive newline: nobody is waiting on an answer to it.
                continue
            rejection = self._screen(line)
            if rejection is None:
                yield line
            elif self._write_stream is not None:
                await _send_rejection(rejection, self._write_stream)
        await _drain_after_eof(self._in_flight)

    def _screen(self, line: str) -> JSONRPCError | None:
        """The error ``line`` deserves, or None once it is noted and good to go."""
        rejection = invalid_request_id_rejection_for_line(line)
        if rejection is not None:
            return rejection
        try:
            message = jsonrpc_message_adapter.validate_json(line, by_name=False)
        except ValidationError as exc:
            rejection = rejection_for_frame(exc)
            if rejection.id is not None and rejection.id in self._in_flight:
                # The frame borrows the id of a request still being handled.
                # Echoing it would answer that id twice, and the write stream
                # retires whatever id it sees, so the live request would be
                # cancelled at EOF. The frame is not that request.
                return _rejection(rejection.error.code, rejection.error.message, None)
            return rejection
        self._in_flight.note_read(message)
        return None


@asynccontextmanager
async def stdio_server_answering_malformed_frames() -> AsyncIterator[
    tuple[
        ReadStream[SessionMessage | Exception],
        WriteStream[SessionMessage],
    ]
]:
    """``stdio_server()`` whose undecodable frames get -32700 / -32600 answers
    and whose stdin EOF waits for the requests already read to be answered.

    Same yield shape as the SDK's, so ``run_stdio_async`` swaps it in
    unchanged. Lines are screened one at a time, so a rejection is written
    before any later line is read, and it goes out on the transport's own
    write stream — the stdio server diverts fd 1 while serving, so nothing
    else can reach the wire.

    stdin is handed to the SDK as lines (``_StdinFrames``) rather than
    claimed by it, which is the public seam for intercepting a frame before
    the adapter sees it. The SDK therefore does not divert fd 0 to the null
    device while serving; that diversion shields handlers and child
    processes that read stdin, and this server has neither. fd 1, the one
    that shields the wire, is still claimed by the SDK.
    """
    in_flight = _InFlightRequests()
    frames = _StdinFrames(in_flight)
    async with stdio_server(stdin=cast(anyio.AsyncFile[str], frames)) as (
        read_stream,
        transport_write,
    ):
        write_stream = _AnsweringWriteStream(transport_write, in_flight)
        frames.answer_on(write_stream)
        yield read_stream, write_stream
