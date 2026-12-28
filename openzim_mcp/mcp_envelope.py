"""MCP ``CallToolResult`` envelope conformance.

Phase F tools signal failure by *returning* a structured error envelope
(``{"error": true, "operation": ..., "message": ...}``, built by
:func:`openzim_mcp.responses.tool_error`) rather than by raising. That keeps
the failure machine-readable and lets a small model self-correct from the
``message`` — but it also meant the value travelled the SDK's ordinary success
path, so every failure reached the client with ``isError=false``.

That is a protocol defect, not a cosmetic one. Agent frameworks branch on
``isError`` to decide whether to surface, retry, or stop; with the flag always
false, a security denial is indistinguishable from a successful search that
happened to find nothing. Raising instead would fix the flag but discard the
envelope — the SDK stringifies exceptions into a bare text block.

:class:`EnvelopeAwareMCPServer` gets both. It intercepts the tool return value
before the SDK converts it, and when the value is an error envelope it emits a
``CallToolResult`` with ``is_error=True`` whose ``content`` is byte-identical to
what the plain dict return produced. Clients that parse the body keep working;
clients that check the flag start working.

The same class also stamps the per-URI half of the 2026-07-28 cache hints. The
server-wide ``cache_hints`` map is keyed by *method*, so one TTL has to cover
every ``resources/read`` — and because that method serves both sealed archives
and a live directory scan, the honest method-wide value is the short one. Only
a handler can tell the two apart, which is what :meth:`_handle_read_resource`
does here.

It is also where ``prompts/get`` failures get their JSON-RPC codes. The SDK's
prompt layer raises bare ``ValueError`` for an unknown name, a missing required
argument and an argument the prompt does not declare; the legacy dispatcher
answers those with the meaningless ``code=0`` and the modern one collapses
them to ``-32603 Internal server error`` with no detail, and both put either
nothing or pydantic's rendered report on the wire. :meth:`get_prompt` makes
the caller's mistakes ``-32602`` with a message naming the prompt and the
arguments, and a fault inside a prompt body ``-32603`` naming only the prompt.

:meth:`~EnvelopeAwareMCPServer.call_tool` closes the same gap for *tools*.
Prompts already rejected an undeclared argument; tools dropped one silently,
because the SDK's generated argument models inherit pydantic's default
``extra="ignore"``. See :func:`_unknown_argument_error`.

Finally, :meth:`~EnvelopeAwareMCPServer.add_tool` is where every tool's
generated ``inputSchema`` loses the annotation keys pydantic emits for its own
bookkeeping — see :mod:`openzim_mcp.schema_slimming`. Registration is the seam
because it is the last point before the schema becomes shared: the SDK serves
this same dict from ``tools/list``, :func:`_unknown_argument_error` reads it to
reject undeclared arguments, and the schema-budget test measures it.
"""

from __future__ import annotations

import asyncio
import difflib
import json
from typing import Any, Callable, Mapping, Optional

import pydantic_core
from mcp.server.apps import client_supports_apps
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools import ToolManager
from mcp.shared.exceptions import MCPError
from mcp_types import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    CallToolResult,
    GetPromptResult,
    Icon,
    InputRequiredResult,
    ListToolsResult,
    ReadResourceResult,
)
from mcp_types import Resource as MCPResource
from mcp_types import (
    TextContent,
    TextResourceContents,
)
from mcp_types import Tool as MCPTool
from mcp_types import (
    ToolAnnotations,
)
from pydantic import ValidationError

from .responses import tool_error
from .schema_slimming import slim_input_schema

__all__ = ["EnvelopeAwareMCPServer", "is_tool_error_envelope"]

# The one ``zim://`` URI whose content is not fixed by a sealed archive file:
# it is a live scan of the allowed directories, so it must keep the
# watcher-bounded TTL that the method-wide hint supplies.
_LIVE_SCAN_URI = "zim://files"

# Per-entry URIs (``zim://{name}/entry/{path}``) are archive-backed too, but
# the long TTL would be dishonest on them: a replacement publishes
# ``resources/updated`` only for the overview URI, and both SDK delivery and
# client-side eviction are exact-URI, so nothing could ever invalidate a
# cached entry read before the TTL ran out. They stay on the watcher-bounded
# method-wide hint instead.
_ENTRY_URI_MARKER = "/entry/"

# Pages a chat opens for a tool (MCP Apps). They come with the server, and a new
# version of it may bring a page that reads other data.
_VIEW_SCHEME = "ui://"
_VIEWS_TTL_MS = 60_000
_VIEWS_WAIT_S = 3.0

# The exact keys ``responses.tool_error`` always sets. Matching all three (and
# ``error is True`` by identity, not truthiness) keeps an ordinary payload that
# merely carries an ``error`` field from being misread as a failure.
_ENVELOPE_REQUIRED_KEYS = ("error", "operation", "message")


def is_tool_error_envelope(value: Any) -> bool:
    """True when ``value`` is a :func:`openzim_mcp.responses.tool_error` payload."""
    if not isinstance(value, dict):
        return False
    if value.get("error") is not True:
        return False
    return all(
        isinstance(value.get(key), str)
        for key in _ENVELOPE_REQUIRED_KEYS
        if key != "error"
    )


def _is_overview_error_body(result: ReadResourceResult) -> bool:
    """True when a ``zim://{name}`` overview reported failure inside its body.

    The overview resource deliberately returns errors as *successful* JSON
    bodies — ``{"error": ...}`` for a missing archive, ``*_error`` keys for
    partial section failures (a contract pinned in ``test_resources.py``).
    Those bodies describe a moment, not the sealed archive, so they must not
    be stamped with the hour-long TTL: a cached not-found error would outlive
    the operator dropping the archive into place, and nothing ever publishes
    a ``resources/updated`` that could evict it.
    """
    if len(result.contents) != 1:
        return False
    sole = result.contents[0]
    if not isinstance(sole, TextResourceContents):
        return False
    # Cheap probe first. This runs on the response path of every archive-backed
    # read, and the alternative is re-parsing a body the handler just
    # serialized — full metadata dict, namespace summary, and up to a
    # 2000-character main-page preview — on the event loop, to answer one
    # boolean. Both key shapes end in ``error"`` once serialized, so a body
    # without that substring cannot be an error body; one that has it (an
    # article mentioning the word) still gets the exact check below.
    if 'error"' not in sole.text:
        return False
    try:
        payload = json.loads(sole.text)
    except ValueError:
        return False
    if not isinstance(payload, dict):
        return False
    return "error" in payload or any(key.endswith("_error") for key in payload)


def _serialize_envelope(payload: dict) -> str:
    """Render an envelope exactly as the SDK's dict-return path does.

    ``func_metadata._convert_to_content`` serializes a non-str result with
    ``pydantic_core.to_json(..., fallback=str)``, compact since mcp 2.4 and
    indented before it. Making the same call keeps an error body in the form
    every success body has, so setting the flag stays the only difference;
    ``tests/test_sdk_seam_audit.py`` compares the two through the SDK.
    """
    return pydantic_core.to_json(payload, fallback=str).decode()


def _validation_error_in_chain(exc: BaseException) -> ValidationError | None:
    """The pydantic ``ValidationError`` an SDK prompt failure wraps, if any.

    ``Prompt.render`` stringifies the ``validate_call`` failure into a
    ``ValueError`` and ``MCPServer.get_prompt`` wraps that once more, so the
    wire would carry pydantic's report verbatim; the original stays reachable
    through ``__cause__`` / ``__context__`` and is what the classifier needs.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, ValidationError):
            return current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


def _invalid_params(message: str, **data: Any) -> MCPError:
    """An ``-32602`` naming what the caller got wrong, with the same facts in ``data``."""
    return MCPError(code=INVALID_PARAMS, message=message, data=data)


def _unknown_tool_error(name: str, available: list[str]) -> dict:
    """The ``unknown_tool`` envelope for a tool name that is not registered.

    The SDK answers an unregistered name with ``ToolError("Unknown tool: X")``,
    which reaches the client as four words of plain text: no ``error`` flag in
    the body, no ``operation``, no recovery advice — the one shape the
    ``instructions`` block promises every rejection carries. The argument path
    beside it already returns the full envelope, difflib suggestion included,
    so the break happens exactly where a small model is most likely to be
    wrong.

    ``available`` comes from the tool manager, which holds only the tools this
    *mode* registered, so the advice can never name a tool the client cannot
    call. Simple mode is the sharp case: the model has ``zim_query`` and
    nothing else, and the names it will invent are the seven advanced tools
    printed in the README.
    """
    match = difflib.get_close_matches(name.casefold(), available, n=1, cutoff=0.6)
    hint = f" Did you mean {match[0]!r}?" if match else ""
    extras: dict[str, Any] = {"available_tools": available}
    if match:
        extras["closest_match"] = match[0]
    return dict(
        tool_error(
            operation="unknown_tool",
            message=(
                f"No tool named {name!r}.{hint} "
                f"Available tools: {', '.join(available) or 'none'}."
            ),
            extras=extras,
        )
    )


def _argument_field(loc: tuple[Any, ...], declared: set[str]) -> str:
    """The argument name a pydantic error location points at.

    Only the caller's own wire name is useful: they cannot act on anything
    else. List/dict positions inside a value (``("filters", 0)``) and union
    member tags both get dropped — a ``str | int`` argument reports one
    error per member with locs ``("compact_budget", "str")`` and
    ``("compact_budget", "int")``, so joining every part named
    ``compact_budget.str``, an argument that does not exist.

    ``declared`` is the tool's published property set, which is
    alias-correct: ``func_metadata`` renames a field shadowing a
    ``BaseModel`` attribute to ``field_<name>`` and keeps the wire name only
    as the alias.
    """
    for part in loc:
        if isinstance(part, str) and part in declared:
            return part
    parts = [str(part) for part in loc if not isinstance(part, int)]
    return ".".join(parts) if parts else "<arguments>"


def _argument_validation_error(
    name: str,
    exc: ValidationError,
    declared: set[str],
    sole_archive: Optional[str] = None,
) -> dict:
    """The ``invalid_argument`` envelope for a schema-level rejection.

    ``_unknown_argument_error`` above catches argument *names* the tool does
    not declare, but a declared argument carrying an illegal value never
    reaches it: pydantic raises inside the SDK's dispatch and the SDK
    stringifies the report into a bare text block ("1 validation error for
    zim_searchArguments … errors.pydantic.dev/…"). That is the same leak
    D04 removed from ``zim_browse``, and it defeats the contract
    ``instructions.py`` advertises — a client parsing the body as JSON gets
    a parse failure instead of a correction.

    pydantic's own ``msg`` is kept verbatim: for the enum case it already
    spells out the legal values ("Input should be 'fulltext', 'title' or
    'suggest'"), which is exactly what the caller needs to retry.

    ``sole_archive`` closes the v3.3.1 field report's fid 27 / fid 11 from
    the rejection side. ``zim_file_path`` is optional on ``zim_search`` and
    required on the five tools a search hit is normally handed to, so on the
    one-archive deployment the README quickstart describes the caller omits
    it, the search auto-selects, and the follow-up call is refused for a
    field the caller was never told the value of. Naming the archive is only
    honest when there is exactly one — with two loaded, picking one would be
    guessing on the caller's behalf, so the caller gets the unadorned
    rejection and the pointer at ``zim_health()`` that the archive-path
    vocabulary in ``error_messages.py`` already carries.
    """
    fields: list[str] = []
    details: list[str] = []
    seen_details: set[str] = set()
    for error in exc.errors():
        field = _argument_field(error.get("loc", ()), declared)
        if field not in fields:
            fields.append(field)
        # One line per distinct complaint: collapsing union members onto the
        # wire name makes several errors describe the same argument, and a
        # list-typed argument reports one error per bad element.
        detail = f"{field}: {error.get('msg', 'invalid value')}"
        if detail not in seen_details:
            seen_details.add(detail)
            details.append(detail)

    message = f"`{name}` received invalid argument(s): " + "; ".join(details) + "."
    if sole_archive and "zim_file_path" in fields:
        message += (
            f" Exactly one archive is loaded — retry with "
            f"`zim_file_path={sole_archive!r}`."
        )
    return dict(
        tool_error(
            operation="invalid_argument",
            message=message,
            extras={"invalid_arguments": fields},
        )
    )


def error_result(payload: dict) -> CallToolResult:
    """Wrap an error envelope as a failed ``CallToolResult``.

    ``structuredContent`` is deliberately left unset: the tool advertises no
    ``outputSchema``, and per the MCP spec ``structuredContent`` is the
    counterpart to one. The envelope stays available as parseable JSON in
    ``content``, which is where every existing client already reads it.
    """
    return CallToolResult(
        content=[TextContent(type="text", text=_serialize_envelope(payload))],
        is_error=True,
    )


# Keys the MCP spec reserves on the *params* object rather than inside
# ``arguments`` (``mcp_types.RequestParams.meta``, alias ``_meta``). A
# conforming client never nests one here, but tolerating exactly this key keeps
# a lenient client's protocol metadata from reading as the caller's typo.
# Nothing else is tolerated — ``_limit`` has to stay a rejection, or the silent
# no-op comes straight back for anything underscore-prefixed.
_RESERVED_ARGUMENT_KEYS = frozenset({"_meta"})


# Arguments a major version dropped, with what does the job instead. Kept apart
# from the typo repair, which would answer ``compact_budget`` with ``compact``.
_REMOVED_ARGUMENTS = {
    ("zim_search", "cursor"): "offset",
    ("zim_get", "compact_budget"): "max_content_length",
    ("zim_get_section", "compact_budget"): "max_chars",
}


def _unknown_argument_error(
    tool: Any, name: str, arguments: dict[str, Any]
) -> dict | None:
    """The ``unknown_argument`` envelope for argument names ``tool`` does not declare.

    Returns ``None`` when every key is declared, so the caller falls through to
    the ordinary dispatch.

    The SDK builds one pydantic model per tool and its ``ArgModelBase`` sets
    only ``arbitrary_types_allowed``, so pydantic's default ``extra="ignore"``
    made a misspelled parameter a silent no-op: ``zim_search(query=...,
    limitt=2)`` ran at the default page size and returned ten hits while the
    caller believed it had asked for two.

    ``extra="forbid"`` would reject it, but as a pydantic ``ValidationError``
    the SDK stringifies into a bare text block ("1 validation error for
    zim_searchArguments ... errors.pydantic.dev/...") — the exact leak D04
    removed from ``zim_browse``. Checking here instead makes the rejection the
    same ``tool_error`` envelope every other rejected argument gets, which is
    the contract ``instructions.py`` already advertises.

    The rejection is deliberately runtime-only. Publishing
    ``additionalProperties: false`` would only *hint*: a client that does not
    validate still sends the stray key, so this check is required either way,
    and a second mechanism that catches a strict subset of what this one
    catches is not worth ~232 bytes of the advanced surface. The cap is no
    longer the argument — the schema trim left 1,789 bytes free, so the bytes
    could be found — which leaves the redundancy as the whole of the case.

    ``tool.parameters["properties"]`` is the allow-list rather than
    ``arg_model.model_fields`` because it is alias-correct: ``func_metadata``
    renames a field that shadows a ``BaseModel`` attribute to ``field_<name>``
    and keeps the wire name only as the alias.
    """
    declared = tool.parameters.get("properties") or {}
    unknown = sorted(set(arguments) - set(declared) - _RESERVED_ARGUMENT_KEYS)
    if not unknown:
        return None

    # Case-folded, mirroring the section-id repair in ``zim/structure.py``:
    # difflib is case-sensitive and a pure case variant of a short name scores
    # under the cutoff, so the easiest typo to repair would get no suggestion.
    folded: dict[str, str] = {}
    for prop in declared:
        folded.setdefault(prop.casefold(), prop)
    closest: dict[str, str] = {}
    notes: list[str] = []
    for key in unknown:
        instead = _REMOVED_ARGUMENTS.get((name, key))
        if instead is not None:
            notes.append(
                f"`{key}` never had any effect here and was removed in 4.0.0: "
                f"use `{instead}`."
            )
            continue
        match = difflib.get_close_matches(key.casefold(), list(folded), n=1, cutoff=0.6)
        if match:
            closest[key] = folded[match[0]]

    notes += [f"Did you mean {v!r} instead of {k!r}?" for k, v in closest.items()]
    hint = " ".join(notes)
    accepted = sorted(declared)
    extras: dict[str, Any] = {
        "unknown_arguments": unknown,
        "accepted_arguments": accepted,
    }
    if closest:
        extras["closest_matches"] = closest
    # ``dict(...)`` widens the ``ToolErrorPayload`` TypedDict to the plain
    # mapping ``error_result`` takes; the payload itself is unchanged.
    return dict(
        tool_error(
            operation="unknown_argument",
            message=(
                f"`{name}` does not accept argument(s): {', '.join(unknown)}. "
                + (hint + " " if hint else "")
                + f"Accepted: {', '.join(accepted) or 'none'}."
            ),
            extras=extras,
        )
    )


class EnvelopeAwareMCPServer(MCPServer):
    """``MCPServer`` that maps returned error envelopes onto ``is_error=True``.

    The override is at ``call_tool`` — the single point where every tool's
    return value passes through — so tools keep returning plain dicts and no
    registration site has to know about the protocol envelope.

    Args:
        archive_read_ttl_ms: TTL stamped on reads of archive-backed ``zim://``
            URIs. ``0`` leaves the result alone, so those reads fall back to
            the server-wide ``resources/read`` hint.
        sole_archive: Zero-argument probe returning the single loaded
            archive's path, or ``None`` when zero or several are loaded. Read
            only while building a rejection, never on the success path, so it
            costs a directory listing on calls that already failed.
        views: What the tools that open a view have to show, as a line for the
            description of each by its name. Empty when there is nothing. Asked
            for each list of tools a client that shows views wants.
    """

    def __init__(
        self,
        *args: Any,
        archive_read_ttl_ms: int = 0,
        sole_archive: Optional[Callable[[], Optional[str]]] = None,
        views: Callable[[], Mapping[str, str]] = lambda: {},
        **kwargs: Any,
    ) -> None:
        """Capture the archive TTL and probe, then defer to the SDK constructor."""
        # Made first: the SDK registers an extension's tools on construction.
        self._view_tools = ToolManager()
        super().__init__(*args, **kwargs)
        self._archive_read_ttl_ms = archive_read_ttl_ms
        self._sole_archive = sole_archive
        self._views = views

    def registered_tool_names(self) -> list[str]:
        """The names of the tools every client is offered, in registration order.

        The SDK's one public enumerator is the async ``list_tools``, which
        cannot run inside ``OpenZimMcpServer.__init__``: the session harness
        builds servers inside a running event loop. The tool manager's own
        listing is synchronous, and this class already owns that seam (the
        ``unknown_tool`` envelope reads it too).
        """
        return [tool.name for tool in self._tool_manager.list_tools()]

    async def _handle_list_tools(self, ctx: Any, params: Any) -> ListToolsResult:
        """Add the tools that open a view, for a client that can show one.

        For any other they would be a second way to ask what ``zim_query``
        answers. They cost nothing either while there is nothing to show, which
        may change at any time, so this list is not for keeping long.
        Overrides a private method for the reason ``_handle_read_resource``
        gives: the public ``list_tools`` does not say who is asking.
        """
        result = await super()._handle_list_tools(ctx, params)
        if not client_supports_apps(ctx):
            return result
        result = result.model_copy(update={"ttl_ms": _VIEWS_TTL_MS})
        lines = await self._what_to_show()
        if lines is None or lines:
            views = [
                MCPTool(
                    name=tool.name,
                    description="\n\n".join(
                        part.strip()
                        for part in (tool.description, (lines or {}).get(tool.name))
                        if part
                    ),
                    input_schema=tool.parameters,
                    annotations=tool.annotations,
                    _meta=tool.meta,
                )
                for tool in self._view_tools.list_tools()
            ]
            result = result.model_copy(update={"tools": [*result.tools, *views]})
        return result

    async def _what_to_show(self) -> Optional[Mapping[str, str]]:
        """What the views have to show, or ``None`` when there is no telling yet.

        A client does nothing before it has the list, and the first look into
        every archive of a large collection takes a while. It goes on after this
        has stopped waiting, so that the next list knows.
        """
        look = asyncio.to_thread(self._views)
        try:
            return await asyncio.wait_for(look, _VIEWS_WAIT_S)
        except TimeoutError:
            return None

    async def list_resources(self) -> list[MCPResource]:
        """The resources to read, without the pages of the tools that open one."""
        resources = await super().list_resources()
        return [r for r in resources if not str(r.uri).startswith(_VIEW_SCHEME)]

    def _sole_archive_path(self) -> Optional[str]:
        """The lone loaded archive, or ``None`` — never raising.

        A probe that throws while the server is already answering an error
        must not turn a clear rejection into a stack trace.
        """
        if self._sole_archive is None:
            return None
        try:
            return self._sole_archive()
        except Exception:  # pragma: no cover — defensive; a probe must not throw
            return None

    def add_tool(
        self,
        fn: Callable[..., Any],
        name: str | None = None,
        title: str | None = None,
        description: str | None = None,
        annotations: ToolAnnotations | None = None,
        icons: list[Icon] | None = None,
        meta: dict[str, Any] | None = None,
        structured_output: bool | None = None,
    ) -> None:
        """Register a tool, then trim its generated schema down to what informs.

        Every tool arrives here — ``@mcp.tool()`` is a thin wrapper over this
        method — so applying the trim at this one seam covers the whole surface
        without any registration site having to know about it, the same way
        ``call_tool`` centralizes the error-envelope mapping.

        A tool that opens a view goes to a list of its own, because the first
        list is what every client is offered.

        The lookup repeats ``Tool.from_function``'s own ``name or fn.__name__``
        because the SDK's ``add_tool`` returns ``None``. It is deliberately
        silent when that misses rather than raising during import: the guard
        that a registered schema is actually trimmed belongs in the test that
        walks the published surface (``tests/test_schema_slimming.py``), which
        names the tool it found untrimmed instead of failing server startup.
        """
        opens_view = "ui" in (meta or {})
        add = self._view_tools.add_tool if opens_view else super().add_tool
        add(
            fn,
            name=name,
            title=title,
            description=description,
            annotations=annotations,
            icons=icons,
            meta=meta,
            structured_output=structured_output,
        )
        registered_name: str = name or str(getattr(fn, "__name__", ""))
        manager = self._view_tools if opens_view else self._tool_manager
        registered = manager.get_tool(registered_name)
        if registered is not None:
            registered.parameters = slim_input_schema(registered.parameters)

    async def _handle_read_resource(
        self, ctx: Any, params: Any
    ) -> ReadResourceResult | InputRequiredResult:
        """Stamp the long TTL on reads whose content a sealed archive fixes.

        ``apply_cache_hint`` fills only fields a handler left unset, so setting
        ``ttl_ms`` here wins over the method-wide hint for exactly these URIs
        while ``cache_scope`` still comes from the server-wide value. The
        result is built with ``model_copy(update=...)``, which records the
        field in ``model_fields_set`` — the flag the SDK keys that precedence
        on.

        This overrides a private SDK method, which the v2 port otherwise moved
        away from. It is the extension point the caching design implies: the
        SDK's own docs say a per-result hint is set "by returning a result with
        explicit ``ttl_ms``", and on this layer the only code that returns a
        ``ReadResourceResult`` is this handler — ``MCPServer`` binds it as
        ``on_read_resource`` at construction, so a subclass override is what
        the lowlevel server ends up calling. If a future SDK stops routing
        through it, the per-URI TTL tests fail rather than the hint silently
        reverting to the method-wide value.

        Which URIs qualify is stated as an exception rather than a match
        because every registered resource except ``zim://files`` and the pages
        of the tools that open a view is archive-backed.
        ``test_every_registered_resource_has_a_deliberate_ttl`` fails if that
        stops being true. Two further carve-outs keep the long
        TTL honest: per-entry reads (see ``_ENTRY_URI_MARKER``) and overview
        reads whose JSON body reports an error (see
        ``_is_overview_error_body``) have no invalidation story, so they stay
        on the watcher-bounded method-wide hint.
        """
        result = await super()._handle_read_resource(ctx, params)
        if (
            self._archive_read_ttl_ms <= 0
            or isinstance(result, InputRequiredResult)
            or str(params.uri) == _LIVE_SCAN_URI
            or str(params.uri).startswith(_VIEW_SCHEME)
            or _ENTRY_URI_MARKER in str(params.uri)
            or _is_overview_error_body(result)
        ):
            return result
        return result.model_copy(update={"ttl_ms": self._archive_read_ttl_ms})

    async def run_stdio_async(self) -> None:
        """Serve stdio through the frame-answering wrapper in ``sdk_compat``.

        Body-identical to the SDK's ``run_stdio_async`` except for the
        transport context manager: the SDK's stdio server drops undecodable
        lines and batches silently, and cancels requests already read the
        moment stdin closes; the wrapper answers the former with the JSON-RPC
        error the spec requires and holds EOF until the latter are answered.
        Retire with the wrapper (see ``sdk_compat`` for the canary).
        """
        from .sdk_compat import stdio_server_answering_malformed_frames

        async with stdio_server_answering_malformed_frames() as (
            read_stream,
            write_stream,
        ):
            await self._lowlevel_server.run(
                read_stream,
                write_stream,
                self._lowlevel_server.create_initialization_options(),
            )

    async def get_prompt(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        context: Context[Any, Any] | None = None,
    ) -> GetPromptResult | InputRequiredResult:
        """Render a prompt, answering client mistakes as ``-32602``.

        The checks run *before* the SDK's own because its prompt manager
        raises plain ``ValueError`` for an unknown name and a missing required
        argument, and ``Prompt.render`` turns the ``validate_call`` rejection
        of an undeclared argument into a ``ValueError`` carrying pydantic's
        full report — none of which the dispatchers classify (legacy pins
        ``code=0``, modern discards the text as ``-32603``). ``MCPError`` is
        the one exception type both eras pass through with its code intact.

        Every message names the prompt and lists arguments sorted, so the
        text is stable (the SDK interpolated an unordered ``set``) and free of
        ``register_prompts.<locals>`` paths and pydantic doc URLs. A fault
        raised inside a prompt body is a server-side problem: it stays logged
        with its traceback by the SDK and reaches the client as ``-32603``
        naming only the prompt.
        """
        prompt = self._prompt_manager.get_prompt(name)
        if prompt is None:
            available = sorted(p.name for p in self._prompt_manager.list_prompts())
            raise _invalid_params(
                f"Unknown prompt {name!r}; available prompts: "
                f"{', '.join(available) or 'none'}",
                prompt=name,
                available=available,
            )

        declared = {arg.name: arg.required for arg in prompt.arguments or []}
        provided = set(arguments or {})
        missing = sorted(
            arg
            for arg, required in declared.items()
            if required and arg not in provided
        )
        if missing:
            raise _invalid_params(
                f"Prompt {name!r} is missing required argument(s): "
                f"{', '.join(missing)}",
                prompt=name,
                missing=missing,
            )
        unexpected = sorted(provided - declared.keys())
        if unexpected:
            raise _invalid_params(
                f"Prompt {name!r} does not accept argument(s): "
                f"{', '.join(unexpected)}; it declares: "
                f"{', '.join(sorted(declared)) or 'no arguments'}",
                prompt=name,
                unexpected=unexpected,
                declared=sorted(declared),
            )

        try:
            return await super().get_prompt(name, arguments, context)
        except MCPError:
            raise
        except Exception as exc:
            validation = _validation_error_in_chain(exc)
            if validation is not None:
                # Errors located at a declared argument are the caller's
                # (a value the annotation rejects); anything else — say a
                # prompt body returning a malformed message — is ours.
                invalid = sorted(
                    {str(err["loc"][0]) for err in validation.errors() if err["loc"]}
                    & declared.keys()
                )
                if invalid:
                    raise _invalid_params(
                        f"Prompt {name!r} received invalid value(s) for "
                        f"argument(s): {', '.join(invalid)}",
                        prompt=name,
                        invalid=invalid,
                    ) from exc
            raise MCPError(
                code=INTERNAL_ERROR, message=f"Error rendering prompt {name!r}"
            ) from exc

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: Context[Any, Any] | None = None,
    ) -> CallToolResult | InputRequiredResult:
        if context is None:
            context = Context(mcp_server=self, subscriptions=self._subscriptions)
        # Reject argument names the tool does not declare before dispatching:
        # pydantic drops them silently, so this is the only place the stray key
        # is still visible.
        manager = self._tool_manager
        tool = manager.get_tool(name)
        if tool is None:
            manager = self._view_tools
            tool = manager.get_tool(name)
        if tool is None:
            # An unknown *tool* name used to fall through to the SDK's
            # ``ToolError``, which reaches the client as the bare text
            # "Unknown tool: X" — no envelope, no did-you-mean, and in simple
            # mode no hint that ``zim_query`` is the one tool there is. It is
            # answered here instead, in the vocabulary every other rejection
            # already uses. See :func:`_unknown_tool_error`.
            return error_result(
                _unknown_tool_error(
                    name, sorted(t.name for t in self._tool_manager.list_tools())
                )
            )
        rejected = _unknown_argument_error(tool, name, arguments)
        if rejected is not None:
            return error_result(rejected)
        # convert_result=False so the raw return value is still inspectable;
        # the success path is then converted by the same
        # ``fn_metadata.convert_result`` the base class would have used, which
        # keeps that path byte-identical to a stock server.
        try:
            result = await manager.call_tool(
                name, arguments, context, convert_result=False
            )
        except ToolError as exc:
            # A declared argument carrying an illegal value (bad enum member,
            # wrong type, missing required) fails inside pydantic, which the
            # SDK stringifies into a bare text block. Convert it to the same
            # envelope every other rejected argument gets. An unknown *tool*
            # name never reaches here any more — it is answered above — so a
            # ``ToolError`` with no ``ValidationError`` really is ours, and
            # keeps raising.
            validation_error = _validation_error_in_chain(exc)
            if validation_error is None:
                raise
            declared = set((tool.parameters.get("properties") or {}) if tool else {})
            return error_result(
                _argument_validation_error(
                    name, validation_error, declared, self._sole_archive_path()
                )
            )
        if is_tool_error_envelope(result):
            return error_result(result)

        converted: CallToolResult | InputRequiredResult = (
            tool.fn_metadata.convert_result(result)
        )
        return converted
