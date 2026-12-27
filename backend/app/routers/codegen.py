"""Studio local-debug AI-fix API routes.

Ported from strands_studio_ui ``backend/app/routers/codegen.py`` (origin/main),
keeping only the AI-fix half:

- POST /api/fix-code/stream       : SSE AI-fix stream for a failed local run
- GET  /api/generate-code/status  : coding-agent backend availability (gates
                                     the frontend Fix button)

The generate-from-prompt endpoints (``/generate-code/stream``,
``/generate-code/cache``) were dropped with the generate pipeline. Namespace is
separate from the platform Chat (``/api/chat/*`` = deployed AgentCore runtimes).

The feature is off unless ``studio_ai_fix_enabled`` is set: the stream then refuses
before anything is written or started, and the status does not probe the backend.
"""

import logging
from typing import Any

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.codegen.service import fix_code_events, get_status
from app.core.config import get_settings
from app.core.errors import AppError
from app.services import claude_features
from app.utils.sse_formatter import SSEFormatter

logger = logging.getLogger("launchpad.codegen")

# Single router hosting the AI-fix stream + backend-availability status.
router = APIRouter(prefix="/api", tags=["studio-local-debug"])

_DISABLED_MESSAGE = "AI fix is turned off on this console (studio_ai_fix_enabled)"


class FlowDataModel(BaseModel):
    nodes: list[dict[str, Any]]
    edges: list[dict[str, Any]]


class FixCodeRequest(BaseModel):
    code: str
    error: str
    flow_data: FlowDataModel
    graph_mode: bool = False
    input_data: str | None = None


def _sse_response(event_iterator) -> StreamingResponse:
    """Wrap a service event generator into an SSE StreamingResponse.

    Events are framed as ``event: <type>`` + ``data: <json>``; a terminal
    ``event: end`` always closes the stream. Errors raised mid-stream are
    surfaced as an ``error`` event (never a broken HTTP response)."""

    async def event_stream():
        try:
            async for event in event_iterator:
                yield SSEFormatter.format_json_data(
                    event["data"], event_type=event["event"]
                )
        except Exception as e:  # noqa: BLE001 — reported to the client as an error event
            logger.error(f"Codegen stream error: {e}", exc_info=True)
            yield SSEFormatter.format_json_data({"message": str(e)}, event_type="error")
        finally:
            yield SSEFormatter.format_end_event()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # disable nginx buffering
        },
    )


@router.post("/fix-code/stream")
async def fix_code_stream(request: FixCodeRequest) -> StreamingResponse:
    """Diagnose and fix a failed local execution via the coding agent (SSE)."""
    claude_features.require("ai_fix")
    if not get_settings().studio_ai_fix_enabled:
        raise AppError("studio.ai_fix.disabled", _DISABLED_MESSAGE, status_code=403)
    logger.info(
        "AI fix request: %d nodes, %d edges, graph_mode=%s, error_len=%d",
        len(request.flow_data.nodes),
        len(request.flow_data.edges),
        request.graph_mode,
        len(request.error),
    )
    return _sse_response(
        fix_code_events(
            code=request.code,
            error=request.error,
            flow_data=request.flow_data.model_dump(),
            graph_mode=request.graph_mode,
            input_data=request.input_data,
        )
    )


@router.get("/generate-code/status")
async def codegen_status() -> dict[str, Any]:
    """Report coding-agent backend availability (drives Fix-button enable/disable)."""
    if not claude_features.enabled():
        return {"backend": None, "available": False, "disabled": True,
                "reason": "AI fix is turned off on this console (claude_only_features_enabled)"}
    if not get_settings().studio_ai_fix_enabled:
        return {"backend": None, "available": False, "disabled": True,
                "reason": _DISABLED_MESSAGE}
    return await get_status()
