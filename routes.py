from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from fuckclassroom.core.plugins import PluginServiceError
from .extraction import ExtractionError
from .desktop import build_desktop_router
from .services import lesson_outputs_url, start_extraction
from fuckclassroom.web.responses import task_started_response


def build_router(context) -> APIRouter:
    services = context.services
    router = APIRouter()
    templates = services.get("templates")
    extraction_service = services.get("extraction_service")
    auth_service = services.get("auth_service")

    @router.post("/courses/{course_id}/lessons/{lesson_id}/extract")
    def extract_lesson(request: Request, course_id: str, lesson_id: str) -> Response:
        try:
            task = start_extraction(
                context, course_id, lesson_id, run_ocr=context.registry.is_enabled("ocr"),
                auto_open_result=context.config.auto_open_outputs_after_extract,
            )
        except ExtractionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return task_started_response(request, task, lesson_outputs_url(course_id, lesson_id))

    @router.get(
        "/courses/{course_id}/lessons/{lesson_id}/outputs",
        response_class=HTMLResponse,
    )
    def lesson_outputs(
        request: Request,
        course_id: str,
        lesson_id: str,
    ) -> HTMLResponse:
        error = None
        outputs = {}
        try:
            outputs = extraction_service.get_existing_outputs(course_id, lesson_id)
        except (PluginServiceError, ExtractionError) as exc:
            error = str(exc)
        return templates.TemplateResponse(
            request,
            "processing/lesson_outputs.html",
            {
                "session": auth_service.get_session_status(),
                "course_id": course_id,
                "lesson_id": lesson_id,
                "outputs": outputs,
                "error": error,
            },
        )

    router.include_router(build_desktop_router(context))
    return router


__all__ = ["build_router"]
