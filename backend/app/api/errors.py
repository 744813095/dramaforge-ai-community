"""Standard domain/guard error serialization (§2.2, §4.8).

Registers a FastAPI exception handler that turns every :class:`GuardError`
into the canonical ``ErrorResponse`` body, reading structured attributes off
the exception rather than parsing its English message.

Also emits design-section-14 keys (``error_code``, ``recommended_action``,
``detail``, ``stage``, ``shot_number``) without dropping the existing
``code/message/retryable/task_id/details`` contract.
"""
from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ..services.character_guard import GuardError
from ..services.task_states import InvalidTaskTransition


def guard_error_body(exc: GuardError) -> dict:
    details = dict(exc.details or {})
    body = {
        "code": exc.code,
        "error_code": exc.code,
        "message": exc.message,
        "retryable": bool(exc.retryable),
        "task_id": exc.task_id,
        "details": details,
    }
    # Design §14 uses ``detail``; only emit when non-empty so legacy clients that
    # assert absence of FastAPI's default ``detail`` envelope stay green.
    if details:
        body["detail"] = details
    if "stage" in details:
        body["stage"] = details.get("stage")
    if "shot_number" in details:
        body["shot_number"] = details.get("shot_number")
    if "recommended_action" in details:
        body["recommended_action"] = details.get("recommended_action")
    return body


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(GuardError)
    async def _handle_guard_error(_request: Request, exc: GuardError):  # noqa: ANN001
        return JSONResponse(status_code=exc.status_code, content=guard_error_body(exc))

    @app.exception_handler(InvalidTaskTransition)
    async def _handle_invalid_transition(  # noqa: ANN001
        _request: Request, exc: InvalidTaskTransition
    ):
        details = {"current": exc.current, "target": exc.target}
        body = {
            "code": exc.code,
            "error_code": exc.code,
            "message": str(exc),
            "retryable": False,
            "task_id": None,
            "details": details,
            "detail": details,
        }
        return JSONResponse(status_code=409, content=body)


__all__ = ["register_error_handlers", "guard_error_body"]
