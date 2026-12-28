"""MCP resource registration for OpenZIM MCP server.

Resources let MCP clients browse ZIM files using URI references rather than
tool calls, which integrates with @-mention pickers and resource browsers in
Claude Code, Inspector, etc.

URI scheme:
- ``zim://files`` — directory of all available ZIM files
- ``zim://{name}`` — overview of one ZIM file (metadata + namespace summary +
  main page preview). ``{name}`` is the bare basename without ``.zim``.
- ``zim://{name}/entry/{path}`` — single entry served with native MIME type.
  Clients MUST URL-encode ``/`` as ``%2F`` in the ``{path}`` segment because
  the SDK's URI template engine treats ``/`` as a segment separator.

The per-entry resource detects each entry's MIME type from the libzim Item
at read time and reports it back in the response. The SDK's standard
``@mcp.resource`` decorator can't express that — it freezes ``mime_type`` at
registration time — so we register a custom ``ResourceTemplate`` /
``Resource`` pair directly on the resource manager.
"""

import asyncio
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, Union, cast

from mcp.server.mcpserver.exceptions import ResourceNotFoundError
from mcp.server.mcpserver.resources import Resource, ResourceTemplate
from mcp.shared.exceptions import MCPError
from mcp_types import INTERNAL_ERROR, INVALID_PARAMS
from pydantic import ConfigDict, Field

from ..constants import INPUT_LIMIT_ENTRY_PATH
from ..exceptions import (
    OpenZimMcpArchiveError,
    OpenZimMcpEntryNotFoundError,
    OpenZimMcpValidationError,
)
from ..security import sanitize_input
from ..zim.content import rewrite_well_known_path
from ..zim.redirects import resolve_redirect_chain
from ..zim_operations import zim_archive
from ._common import enforce_rate_limit

if TYPE_CHECKING:
    from ..server import OpenZimMcpServer

logger = logging.getLogger(__name__)

# Default MIME type when libzim has no mimetype for an entry.
DEFAULT_BINARY_MIME = "application/octet-stream"

# Byte cap for text bodies served via ``zim://{name}/entry/{path}``. Resources
# don't carry per-call parameters in MCP, so callers can't ask for paging
# inline; without a cap, a 1 MB Wikipedia article would land in the response
# verbatim and overflow the LLM token budget. 256 KB ≈ ~64K tokens worst-case
# and matches the order of magnitude of ``get_zim_entry``'s default
# ``content_max_length`` (100 KB) while leaving headroom for richer HTML.
DEFAULT_RESOURCE_MAX_BYTES = 256 * 1024


def _truncate_text_body(body: str, max_bytes: int) -> str:
    """Truncate ``body`` so its UTF-8 encoding fits within ``max_bytes``.

    Appends a notice that points callers at ``get_zim_entry``, which supports
    paging via ``content_offset`` / ``max_content_length``. Multi-byte
    characters (CJK, emoji) are counted by their UTF-8 byte width so a
    Japanese/Chinese article can't bypass the cap by virtue of having many
    short visible characters.

    A non-positive ``max_bytes`` returns the notice on its own — callers that
    misconfigure the cap don't get a wedged response, just an empty body.
    """
    notice_template = (
        "\n\n[Resource truncated at {limit:,} bytes. The full entry has "
        "{total:,} bytes. Use `zim_get(content_offset=...)` to page through "
        "the rest, or `zim_get(binary=True)` for raw bytes.]"
    )
    encoded = body.encode("utf-8")
    total = len(encoded)
    if max_bytes <= 0:
        return notice_template.format(limit=max_bytes, total=total).lstrip()
    if total <= max_bytes:
        return body
    # Decode the head safely — utf-8 'replace' handles any boundary that
    # would split a multi-byte sequence.
    head = encoded[:max_bytes].decode("utf-8", errors="replace")
    return head + notice_template.format(limit=max_bytes, total=total)


def _charge_read(server: "OpenZimMcpServer", operation: str) -> None:
    """Debit the caller's rate-limit bucket for one resource read, or refuse it.

    Only the tool wrappers used to reach the limiter, so once ``zim_get`` was
    refused as ``rate_limited`` the same entry could still be read through
    ``resources/read`` as often as the client liked. Each read is charged
    under the operation its tool counterpart uses (``zim://files``, which has
    none, under its own name), so a ``per_operation_limits`` entry an
    operator wrote for the tool covers the resource as well, and it is
    charged up front, before the archive lookup, as the tools charge a call
    they go on to reject.

    The refusal is raised as ``MCPError``, the one type the SDK forwards
    verbatim, with the tool envelope's ``operation`` (``rate_limited``) and
    ``context`` in ``data`` so a client can tell it from a failed read.
    ``-32603`` rather than ``-32602``: nothing is wrong with the request, and
    the same read succeeds once the wait the message names has passed.
    """
    refusal = enforce_rate_limit(server, operation)
    if refusal is not None:
        raise MCPError(
            code=INTERNAL_ERROR,
            message=refusal["message"],
            data={
                "operation": refusal["operation"],
                "context": refusal.get("context"),
            },
        )


def _resolve_zim_name(server: "OpenZimMcpServer", name: str) -> Optional[str]:
    """Resolve a ZIM ``name`` (bare stem or full filename) to its archive path.

    Accepts either ``wikipedia`` (basename without extension) or
    ``wikipedia.zim`` (full filename) and returns the absolute file path of
    the matching archive, or ``None`` if no match is found.

    This helper is sync — it performs an in-memory scan over the result of
    ``list_zim_files_data``. Async callers (e.g. resource templates serving
    HTTP/SSE clients) should wrap the underlying ``list_zim_files_data`` call
    in ``asyncio.to_thread`` themselves; this helper is fast enough to run
    inline once that data is already in memory.
    """
    files = server.zim_operations.list_zim_files_data()
    for f in files:
        if Path(f["path"]).stem == name or f["name"] == name:
            return str(f["path"])
    return None


def _detect_mime_type(item: Any) -> str:
    """Return a clean MIME type for a libzim Item.

    libzim ``Item.mimetype`` may include a charset parameter (e.g.
    ``'text/html; charset=utf-8'``) or be empty for unknown types. We strip
    the parameters and fall back to ``application/octet-stream`` for missing
    or empty values.
    """
    raw = getattr(item, "mimetype", None) or ""
    if not raw or not isinstance(raw, str):
        return DEFAULT_BINARY_MIME
    return raw.split(";", 1)[0].strip().lower() or DEFAULT_BINARY_MIME


class ZimEntryResource(Resource):
    """Resource that reads one ZIM entry and reports its native MIME type.

    The MIME type is detected from the libzim ``Item.mimetype`` and assigned
    to ``self.mime_type`` during ``read()`` so that the SDK's ``read_resource``
    handler — which fetches ``resource.mime_type`` *after* ``read()`` — sees
    the detected value, not the placeholder set at construction time.
    """

    model_config = ConfigDict(validate_default=True, arbitrary_types_allowed=True)

    archive_path: str = Field(description="Resolved path to the ZIM file")
    entry_path: str = Field(description="Decoded entry path inside the archive")
    path_validator: Any = Field(default=None, exclude=True, repr=False)
    tool_mode: str = Field(default="simple", exclude=True, repr=False)

    async def read(self) -> Union[str, bytes]:
        """Read the entry, set ``self.mime_type`` to the libzim native MIME."""

        def _sync_read() -> tuple[str, bytes]:
            validated = self.path_validator.validate_path(self.archive_path)
            validated = self.path_validator.validate_zim_file(validated)

            with zim_archive(validated) as archive:
                # ``W/mainPage`` is what zim_browse lists for a new-scheme
                # archive's landing page, and zim_get serves it, but it is
                # not a literal entry: looked up verbatim, the one surface
                # that reads raw bytes answered "Entry not found" for it.
                entry_path = rewrite_well_known_path(
                    archive, self.entry_path, tool_mode=self.tool_mode
                )
                entry = archive.get_entry_by_path(entry_path)
                # libzim raises RuntimeError if get_item() is called on a
                # redirect entry, so walk the chain (bounded against cycles)
                # before reading the body.
                entry = resolve_redirect_chain(
                    entry, context=f"starting at {self.entry_path}"
                )
                item = entry.get_item()
                return _detect_mime_type(item), bytes(item.content)

        # libzim and PathValidator do filesystem I/O; offload so concurrent
        # HTTP/SSE clients don't stall on each other.
        try:
            mime, raw = await asyncio.to_thread(_sync_read)
        except KeyError as exc:
            # libzim signals a missing entry with a bare ``KeyError('Cannot
            # find entry')``. Being neither ``MCPError`` nor an
            # ``OpenZimMcpArchiveError``, it fell through to the SDK, which
            # replaced it with "Error reading resource <uri>" under
            # ``-32603`` — an internal-error code that invites a retry, for a
            # request that will never succeed, with no mention of which entry
            # was missing. The sibling archive-not-found case a few lines
            # below already answers ``-32602`` naming the archive; a missing
            # entry is the same class of caller mistake.
            raise MCPError(
                code=INVALID_PARAMS,
                message=(
                    f"Entry not found: {self.entry_path!r} is not in "
                    f"{Path(self.archive_path).stem!r}."
                ),
            ) from exc
        except OpenZimMcpEntryNotFoundError as exc:
            # The well-known rewrite's miss (an archive that declares no main
            # page) is the same caller mistake as the KeyError above, so it
            # keeps that code rather than the archive-error branch's -32603.
            raise MCPError(code=INVALID_PARAMS, message=str(exc)) from exc
        except OpenZimMcpArchiveError as exc:
            # SDK v2's ``read_resource`` forwards only ``MCPError`` and
            # ``ResourceError`` verbatim; every other exception type is
            # replaced by a generic "Error reading resource <uri>" (an
            # ``UnexpectedResourceError`` since 2.1.0, a bare ``ResourceError``
            # before that — either way the original text is dropped).
            # Redirect-cycle/depth diagnostics tell the caller what actually
            # went wrong, so convert them at the boundary instead of letting
            # the SDK discard them.
            raise MCPError(code=INTERNAL_ERROR, message=str(exc)) from exc

        # Mutate so the SDK's read_resource picks up the detected MIME.
        # Resource has no validate_assignment, so this is a plain attribute set.
        self.mime_type = mime

        if mime.startswith(("text/", "application/json")) or mime in (
            "application/xml",
            "application/javascript",
        ):
            # Cap text bodies so an 800 KB Wikipedia article doesn't overrun
            # the response token budget. The notice points callers at the
            # paged get_zim_entry tool for the rest.
            # Cap-cross check uses raw byte length so the decoded string
            # isn't re-encoded twice on the hot path (once here, again in
            # _truncate_text_body). For valid UTF-8 the counts match
            # exactly; for invalid input the diagnostic log might miss
            # bodies that only cross the cap after errors="replace"
            # expansion — _truncate_text_body still truncates correctly.
            if len(raw) > DEFAULT_RESOURCE_MAX_BYTES:
                logger.info(
                    "Resource %s truncated: %d bytes -> %d byte cap",
                    self.entry_path,
                    len(raw),
                    DEFAULT_RESOURCE_MAX_BYTES,
                )
            decoded = raw.decode("utf-8", errors="replace")
            return _truncate_text_body(decoded, DEFAULT_RESOURCE_MAX_BYTES)
        # Binary — the SDK base64-wraps when content is bytes. Truncating a
        # binary body silently corrupts it (a clipped PDF / PNG won't open),
        # so refuse oversize binaries with an actionable error pointing at
        # ``get_binary_entry_data``, which exposes ``max_size_bytes`` so callers
        # can opt in to large fetches and get a ``truncated`` flag back.
        # Raised as ``MCPError`` — the one type the SDK forwards verbatim —
        # so the guidance actually reaches the client.
        if len(raw) > DEFAULT_RESOURCE_MAX_BYTES:
            logger.info(
                "Resource %s rejected: binary %d bytes exceeds %d byte cap",
                self.entry_path,
                len(raw),
                DEFAULT_RESOURCE_MAX_BYTES,
            )
            raise MCPError(
                code=INTERNAL_ERROR,
                message=(
                    f"Binary resource {self.entry_path!r} is "
                    f"{len(raw):,} bytes — over the "
                    f"{DEFAULT_RESOURCE_MAX_BYTES:,} byte resource cap. Use "
                    f"`zim_get(binary=True)` with `max_content_length` to "
                    f"fetch large media (PDFs, video, etc.) safely; the tool "
                    f"returns a truncated flag and pages by size."
                ),
            )
        return raw


class ZimEntryTemplate(ResourceTemplate):
    """Template that materialises a ``ZimEntryResource`` for each request.

    Bypasses ``ResourceTemplate.from_function`` because we don't want to wrap
    the result in a ``FunctionResource`` (which would freeze ``mime_type`` at
    template-registration time). Instead we construct our own ``Resource``
    subclass and let it mutate its own MIME during ``read()``.
    """

    server_ref: Any = Field(default=None, exclude=True, repr=False)

    async def create_resource(
        self,
        uri: str,
        params: dict,
        context: Any = None,
    ) -> Resource:
        """Resolve {name} → archive_path and build a ZimEntryResource."""
        # An entry read, priced and keyed as ``zim_get``'s text read is.
        _charge_read(self.server_ref, "get_entry")
        name = params["name"]
        # _resolve_zim_name calls list_zim_files_data (sync filesystem I/O —
        # Path.glob + stat). Offload the whole helper to a thread so
        # concurrent HTTP/SSE clients don't block on one another while a
        # directory scan runs.
        target_path = await asyncio.to_thread(_resolve_zim_name, self.server_ref, name)
        if not target_path:
            # ResourceNotFoundError reaches the client as ``-32602`` invalid
            # params with this message; a bare ValueError would lose the
            # message to a generic ``-32603`` instead (pre-2.1.0 it escaped
            # ``read_resource`` entirely as "Internal server error"; from
            # 2.1.0 it is caught there and becomes "Error reading resource
            # <uri>" — indistinguishable to the caller either way).
            raise ResourceNotFoundError(f"ZIM file '{name}' not found")

        # ``UriTemplate.match`` has already percent-decoded the captured
        # parameter (``%2F`` arrives as ``/``), so the value is used as-is —
        # decoding again would corrupt entry paths containing a literal ``%``.
        # Strip control characters (e.g. NUL bytes from %00) before they
        # reach libzim, which has no defense against embedded NULs.
        try:
            decoded_path = sanitize_input(params["path"], INPUT_LIMIT_ENTRY_PATH)
        except OpenZimMcpValidationError as e:
            # Converted for the same reason as the ``ResourceNotFoundError``
            # above, and it has to happen HERE rather than in a caller: nothing
            # downstream maps an ``OpenZimMcpValidationError``. Up to mcp 2.0.x
            # ``read_resource`` called ``get_resource`` outside the ``try``, so
            # it escaped unmapped; from 2.1.0 the call is inside, so it is
            # caught and replaced by a generic "Error reading resource <uri>".
            # Either way the one thing the caller can act on is discarded
            # ("Input is empty…" / "Input too long: …").
            raise MCPError(code=INVALID_PARAMS, message=str(e)) from e
        return ZimEntryResource(
            # v2's Resource.uri is a plain ``str`` (it was ``AnyUrl`` in 1.x).
            uri=uri,
            name=self.name,
            title=self.title,
            description=self.description,
            # Placeholder; ZimEntryResource.read() mutates this to the
            # detected MIME before the SDK reads it back.
            mime_type=DEFAULT_BINARY_MIME,
            archive_path=target_path,
            entry_path=decoded_path,
            path_validator=self.server_ref.path_validator,
            tool_mode=self.server_ref.config.tool_mode,
        )


_ZIM_ENTRY_URI_TEMPLATE = "zim://{name}/entry/{path}"  # NOSONAR(python:S3776)


def register_resources(server: "OpenZimMcpServer") -> None:
    """Register MCP resources that expose ZIM files for client-side browsing."""

    @server.mcp.resource(
        "zim://files",
        name="zim_files",
        title="Available ZIM files",
        description=(
            "Index of every ZIM file in the server's allowed directories. "
            "JSON list of {name, path, size, modified}."
        ),
        mime_type="application/json",
    )
    async def list_zim_files_resource() -> str:
        # No tool lists archives, so the bucket is keyed on the resource's
        # own name, as the v2-only tools are keyed on theirs.
        _charge_read(server, "zim_files")

        # ``list_zim_files_data`` does Path.glob + stat across every allowed
        # directory; offload to a worker thread so concurrent HTTP/SSE
        # clients aren't stalled while a directory scan runs.
        def _build() -> str:
            try:
                files = server.zim_operations.list_zim_files_data()
                return json.dumps(files, indent=2, ensure_ascii=False)
            except Exception as e:
                logger.warning(f"Resource zim://files failed: {e}")
                return json.dumps({"error": str(e)})

        return await asyncio.to_thread(_build)

    @server.mcp.resource(
        "zim://{name}",
        name="zim_file_overview",
        title="ZIM file overview",
        description=(
            "Overview of one ZIM file: metadata, namespace summary, and main "
            "page preview. {name} is the bare basename without .zim "
            "(e.g. 'wikipedia_en_climate_change_mini_2024-06')."
        ),
        mime_type="application/json",
    )
    async def zim_file_overview(name: str) -> str:
        # An archive overview, priced and keyed as ``zim_metadata`` is.
        _charge_read(server, "get_metadata")

        # Three blocking archive opens (metadata + namespaces + main page)
        # add up — under HTTP/SSE we must not run them on the event loop.
        # Offload the whole synchronous body to a worker thread.
        def _build_overview() -> str:
            try:
                target_path = _resolve_zim_name(server, name)

                if not target_path:
                    # Re-fetch the file list for the error message's "available"
                    # listing. _resolve_zim_name returns None without exposing
                    # the list, but the cost (one glob+stat) is fine on the
                    # error path.
                    files = server.zim_operations.list_zim_files_data()
                    return json.dumps(
                        {
                            "error": (
                                f"ZIM file '{name}' not found. Available: "
                                + ", ".join(Path(f["path"]).stem for f in files)
                            )
                        }
                    )

                overview: dict = {"name": name, "path": target_path}

                # Best-effort: fetch each section, log and continue on failure.
                try:
                    overview["metadata"] = json.loads(
                        server.zim_operations.get_zim_metadata(target_path)
                    )
                except Exception as e:
                    overview["metadata_error"] = str(e)

                try:
                    overview["namespaces"] = json.loads(
                        server.zim_operations.list_namespaces(target_path)
                    )
                except Exception as e:
                    overview["namespaces_error"] = str(e)

                try:
                    main_page_text = server.zim_operations.get_main_page(target_path)
                    # Trim to a preview — full body is too large for an overview.
                    if len(main_page_text) > 2000:
                        main_page_text = main_page_text[:2000] + "\n\n... (truncated)"
                    overview["main_page_preview"] = main_page_text
                except Exception as e:
                    overview["main_page_error"] = str(e)

                return json.dumps(overview, indent=2, ensure_ascii=False)
            except Exception as e:
                logger.warning(f"Resource zim://{name} failed: {e}")
                return json.dumps({"error": str(e)})

        return await asyncio.to_thread(_build_overview)

    # Register the per-entry template directly on the resource manager so
    # ZimEntryResource controls its own MIME type at read time.
    # Built through ``from_function`` rather than by direct construction: the
    # v2 SDK's ResourceTemplate carries a pre-parsed RFC 6570 template and a
    # ResourceSecurity policy, both required and neither trivially
    # hand-buildable. ``from_function`` is a classmethod that instantiates
    # ``cls``, so it returns this subclass with those fields populated
    # correctly. The ``fn`` is still a never-called sentinel — ``parameters``
    # is derived from its signature, and ``create_resource`` is overridden — but
    # it now also feeds the template's security parameter checks.
    # ``from_function`` instantiates ``cls`` but is annotated as returning the
    # base ``ResourceTemplate``, so the subclass identity needs asserting.
    template = cast(
        ZimEntryTemplate,
        ZimEntryTemplate.from_function(
            fn=lambda name, path: None,  # noqa: ARG005 — sentinel
            uri_template=_ZIM_ENTRY_URI_TEMPLATE,
            name="zim_entry",
            title="ZIM entry (raw, native MIME)",
            description=(
                "Raw content of a single ZIM entry, served with its native MIME "
                "type. HTML/text entries return text/html (or text/plain) with "
                "the unprocessed body; binary entries (images, PDFs, etc.) "
                "return the appropriate MIME with base64-encoded body. "
                "IMPORTANT: clients MUST URL-encode '/' as '%2F' in {path} "
                "(other RFC 3986 reserved characters too). Example: "
                "zim://wikipedia_en/entry/C%2FClimate_change. "
                "Use the zim_get tool for processed/truncated text output."
            ),
            # Placeholder; the per-call MIME is set on each ZimEntryResource.
            mime_type=DEFAULT_BINARY_MIME,
            context_kwarg=None,
        ),
    )
    template.server_ref = server
    server.mcp._resource_manager._templates[_ZIM_ENTRY_URI_TEMPLATE] = template
