from functools import partial
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from fuckclassroom.classroom.cache_reader import load_cached_course_detail, load_cached_courses
from fuckclassroom.classroom.client import ClassroomClientError, format_term_name
from fuckclassroom.core.plugins import PluginServiceError
from fuckclassroom.plugins.pipeline_errors import PipelineConflict
from fuckclassroom.plugins.rpc import PluginRpcError, PluginRpcInvalidParams
from .extraction import OUTPUT_NAMES, ExtractionError, LessonNotFound, SummarySourceMissing, _find_lesson, has_recording, lesson_label, require_recording
from .services import (
    get_batch_snapshot,
    get_latest_batch_task_id,
    is_processing_task,
    start_batch_extraction,
    start_extraction,
    task_payload,
)

LESSON_PATH = "/courses/{course_id}/lessons/{lesson_id}"
LessonIdentifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]
TermIdentifier = LessonIdentifier | Literal["", "__all__"] | None


def _error_status(exc):
    if isinstance(exc, LessonNotFound):
        return 404
    if isinstance(exc, (PipelineConflict, SummarySourceMissing, OSError, UnicodeError)):
        return 409
    if isinstance(exc, ExtractionError):
        return 400
    message = str(exc)
    if any(marker in message for marker in ("未找到指定", "HTTP 404")):
        return 404
    if any(marker in message for marker in ("请先登录", "请重新登录", "会话可能已失效")):
        return 409
    return 502


class PipelineRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                raise HTTPException(400, "请求参数无效") from exc
            except (ExtractionError, PluginServiceError, OSError, UnicodeError) as exc:
                status = _error_status(exc)
                message = "无法访问课次文件" if isinstance(exc, (OSError, UnicodeError)) else str(exc)
                raise HTTPException(status, message) from exc

        return handle


class LessonParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    course_id: LessonIdentifier
    lesson_id: LessonIdentifier


class _ExtractOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    run_ocr: bool | None = None


class _ExtractParams(LessonParams, _ExtractOptions):
    pass


class _ListCoursesParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    term_id: TermIdentifier = None
    refresh: bool = False


class _ListLessonsParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    course_id: LessonIdentifier
    refresh: bool = False


class _BatchExtractOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    items: list[LessonParams] = Field(min_length=1, max_length=200)
    start_paused: bool = False
    run_ocr: bool | None = None


def register_pipeline_rpc(context, method, model, operation):
    registry = context.services.maybe("plugin_rpc")
    if registry is None or method in registry.methods:
        return

    def invoke(_call, params):
        try:
            return operation(**model.model_validate(dict(params)).model_dump())
        except ValidationError as exc:
            raise PluginRpcInvalidParams("请求参数无效") from exc
        except (ExtractionError, PluginServiceError, OSError, UnicodeError) as exc:
            error = PluginRpcInvalidParams if _error_status(exc) == 400 else PluginRpcError
            message = "无法访问课次文件" if isinstance(exc, (OSError, UnicodeError)) else str(exc)
            raise error(message) from exc

    registry.register(method, invoke)


_AUTH_TASK_TITLES = frozenset({
    "课程录播登录",
    "验证课程录播会话",
    "恢复课程录播登录",
})


def _is_lock_held(lock) -> bool:
    if lock is None:
        return False
    if hasattr(lock, "locked"):
        return bool(lock.locked())
    # Before Python 3.14, an RLock has no locked() and its owner can reacquire it.
    if hasattr(lock, "_is_owned") and lock._is_owned():
        return True
    if not lock.acquire(blocking=False):
        return True
    lock.release()
    return False


def _is_auth_busy(context) -> bool:
    if _is_lock_held(context.services.maybe("login_lock")):
        return True
    tasks = context.services.maybe("task_manager")
    if tasks is None:
        return False
    return any(
        task.status in {"queued", "running"} and task.title in _AUTH_TASK_TITLES
        for task in tasks.list_for_overview()
    )


def _is_logged_in(context) -> bool:
    auth = context.services.maybe("auth_service")
    if auth is None:
        return True
    return bool(auth.get_session_status().is_logged_in)


def _cached_courses_response(context, *, logged_in: bool, term_id=None):
    semester_sync = context.services.maybe("semester_sync")
    snapshot = semester_sync.load_cached() if semester_sync is not None else None
    terms_payload = []
    selected_term = None
    default_term_id = context.config.default_term_id or None
    if snapshot is not None:
        default_term_id = context.config.default_term_id or snapshot.current_term_id or None
        terms_payload = [
            {
                "id": term.id,
                "name": format_term_name(term.name, term.year, term.season),
                "current": bool(term.current),
            }
            for term in snapshot.terms
        ]
        if term_id != "__all__":
            target_id = term_id or default_term_id
            selected_term = next((item for item in snapshot.terms if item.id == target_id), None)
            if selected_term is None and term_id:
                raise LessonNotFound("未找到指定学期")
    elif term_id and term_id != "__all__":
        raise LessonNotFound("未找到指定学期")

    courses, has_cache, _ = load_cached_courses(
        context.config,
        page=1,
        page_size=100,
        term=selected_term,
    )
    return {
        "logged_in": logged_in,
        "from_cache": bool(has_cache or snapshot is not None),
        "terms": terms_payload,
        "selected_term_id": "__all__" if term_id == "__all__" else (selected_term.id if selected_term else None),
        "default_term_id": default_term_id,
        "courses": [
            {
                "id": course.id,
                "title": course.title,
                "teacher": course.teacher,
                "lesson_count": course.lesson_count,
            }
            for course in courses
        ],
    }


def list_courses(context, term_id=None, refresh=False):
    logged_in = _is_logged_in(context)
    if not refresh and (not logged_in or _is_auth_busy(context)):
        return _cached_courses_response(context, logged_in=logged_in, term_id=term_id)
    if not logged_in:
        raise PipelineConflict("请先登录课程录播")

    semester_sync = context.services.maybe("semester_sync")
    client = context.services.get("classroom_client")
    terms_payload = []
    selected_term = None
    default_term_id = context.config.default_term_id or None
    try:
        if semester_sync is not None:
            snapshot = semester_sync.sync(force=bool(refresh))
            default_term_id = context.config.default_term_id or snapshot.current_term_id or None
            terms_payload = [
                {
                    "id": term.id,
                    "name": format_term_name(term.name, term.year, term.season),
                    "current": bool(term.current),
                }
                for term in snapshot.terms
            ]
            if term_id != "__all__":
                target_id = term_id or default_term_id
                selected_term = next((item for item in snapshot.terms if item.id == target_id), None)
                if selected_term is None and term_id:
                    raise LessonNotFound("未找到指定学期")

        courses = client.list_courses(
            page=1,
            page_size=100,
            term=selected_term,
            force_refresh=bool(refresh),
        )
    except ClassroomClientError:
        if not refresh:
            try:
                cached = _cached_courses_response(context, logged_in=logged_in, term_id=term_id)
            except LessonNotFound:
                cached = None
            if cached is not None and cached["from_cache"]:
                return cached
        raise
    return {
        "logged_in": True,
        "from_cache": False,
        "terms": terms_payload,
        "selected_term_id": "__all__" if term_id == "__all__" else (selected_term.id if selected_term else None),
        "default_term_id": default_term_id,
        "courses": [
            {
                "id": course.id,
                "title": course.title,
                "teacher": course.teacher,
                "lesson_count": course.lesson_count,
            }
            for course in courses
        ],
    }


def list_lessons(context, course_id, refresh=False):
    logged_in = _is_logged_in(context)
    from_cache = False
    detail = None
    if not refresh and (not logged_in or _is_auth_busy(context)):
        detail, _ = load_cached_course_detail(context.config, course_id)
        if detail is not None:
            from_cache = True
        elif not logged_in:
            raise PipelineConflict("请先登录课程录播")
    elif not logged_in:
        raise PipelineConflict("请先登录课程录播")

    if detail is None:
        client = context.services.get("classroom_client")
        fetch = client.refresh_course_detail if refresh else client.get_course_detail
        try:
            detail = fetch(course_id)
        except ClassroomClientError:
            if not refresh:
                detail, _ = load_cached_course_detail(context.config, course_id)
                if detail is not None:
                    from_cache = True
            if detail is None:
                raise
        if not from_cache and detail.course.id != course_id:
            raise LessonNotFound("未找到指定课程")

    extraction = context.services.get("extraction_service")
    lessons = []
    for lesson in detail.lessons:
        output_dir = extraction._lesson_dir(context.config.outputs_dir, detail, lesson)
        output_files = [name for name in OUTPUT_NAMES if (output_dir / name).is_file()]
        has_video = has_recording(lesson)
        has_ppt = any(r.kind == "ppt" for r in lesson.resources)
        has_transcript = extraction.has_real_transcript(output_dir / "transcript.md")
        has_ppt_ocr = extraction.has_real_ppt_ocr(output_dir / "ppt_ocr.md", require_ocr=False)
        lessons.append({
            "id": lesson.id,
            "title": lesson.title,
            "start_at": lesson.start_at,
            "end_at": lesson.end_at,
            "duration_seconds": lesson.duration_seconds,
            "lecturer": lesson.lecturer,
            "status_label": lesson.status_label,
            "is_live": bool(lesson.is_live),
            "has_video": has_video,
            "has_ppt": has_ppt,
            "has_outputs": bool(output_files),
            "has_transcript": has_transcript,
            "has_ppt_ocr": has_ppt_ocr,
            "has_summary": "summary.md" in output_files,
            "output_files": output_files,
        })
    return {
        "logged_in": logged_in,
        "from_cache": from_cache,
        "course_id": detail.course.id,
        "course_title": detail.course.title,
        "teacher": detail.course.teacher,
        "lessons": lessons,
    }


def extract(context, course_id, lesson_id, run_ocr=None):
    if not _is_logged_in(context):
        raise PipelineConflict("请先登录课程录播")
    ocr_enabled = context.registry.is_enabled("ocr")
    if run_ocr and not ocr_enabled:
        raise PipelineConflict("OCR 插件未启用")
    task = start_extraction(
        context, course_id, lesson_id,
        run_ocr=ocr_enabled if run_ocr is None else run_ocr,
        auto_open_result=context.config.auto_open_outputs_after_extract,
        validate_paths=True,
    )
    return task_payload(context, task)


def batch_extract(context, items, run_ocr=None, start_paused=False):
    if not _is_logged_in(context):
        raise PipelineConflict("请先登录课程录播")
    ocr_enabled = context.registry.is_enabled("ocr")
    if run_ocr and not ocr_enabled:
        raise PipelineConflict("OCR 插件未启用")

    deduped: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in items:
        pair = (
            raw["course_id"] if isinstance(raw, dict) else raw.course_id,
            raw["lesson_id"] if isinstance(raw, dict) else raw.lesson_id,
        )
        if pair not in seen:
            seen.add(pair)
            deduped.append(pair)
    if not deduped:
        raise ExtractionError("请至少选择一个课次")

    extraction = context.services.get("extraction_service")
    classroom = extraction._classroom_service()
    details_cache = {}
    validated: list[tuple[str, str, str]] = []
    for cid, lid in deduped:
        detail = details_cache.get(cid)
        if detail is None:
            detail = classroom.get_course_detail(cid)
            details_cache[cid] = detail
        lesson = _find_lesson(detail, lid)
        require_recording(lesson)
        work_dir = extraction._lesson_dir(context.config.downloads_dir, detail, lesson)
        output_dir = extraction._lesson_dir(context.config.outputs_dir, detail, lesson)
        extraction._validate_extraction_paths(work_dir, output_dir)
        validated.append((cid, lid, lesson_label(detail, lesson)))

    task = start_batch_extraction(
        context,
        validated,
        start_paused=start_paused,
        run_ocr=ocr_enabled if run_ocr is None else run_ocr,
        validate_paths=True,
    )
    return {
        **task_payload(context, task),
        "count": len(validated),
        "items": [{"course_id": cid, "lesson_id": lid} for cid, lid, _ in validated],
    }


def outputs(context, course_id, lesson_id):
    service = context.services.get("extraction_service")
    return service.get_output_records(course_id, lesson_id)


def get_task(context, task_id):
    if not is_processing_task(context, task_id):
        raise LessonNotFound("未找到指定任务")
    snapshot = context.services.get("task_manager").as_dict(task_id)
    if snapshot is None:
        raise LessonNotFound("未找到指定任务")
    tracker = context.services.get("processing_task_tracker")
    control = tracker.controls.get(task_id)
    if control is not None:
        snapshot = {**snapshot, "paused": control.is_set()}
    payload = {"ok": True, "task": snapshot}
    batch = get_batch_snapshot(context, task_id)
    if batch is not None:
        payload["batch"] = batch
    return payload


def get_active_batch(context):
    task_id = get_latest_batch_task_id(context)
    if not task_id:
        return {"ok": True, "task": None, "batch": None}
    snapshot = context.services.get("task_manager").as_dict(task_id)
    batch = get_batch_snapshot(context, task_id)
    if snapshot is None or batch is None:
        return {"ok": True, "task": None, "batch": None}
    return get_task(context, task_id)


def build_desktop_router(context):
    router = APIRouter(prefix="/api/v1/plugins/processing", route_class=PipelineRoute)

    @router.post("/tasks/{task_id}/pause")
    def pause_task(task_id: LessonIdentifier, paused: bool):
        state = get_task(context, task_id)
        control = context.services.get("processing_task_tracker").controls.get(task_id)
        if control is None or state["task"]["status"] not in ("queued", "running"):
            raise PipelineConflict("任务已结束或不支持暂停")
        if paused:
            control.set()
        else:
            control.clear()
        return get_task(context, task_id)

    @router.get("/courses")
    def get_courses(term_id: TermIdentifier = None, refresh: bool = False):
        return list_courses(context, term_id=term_id, refresh=refresh)

    @router.get("/courses/{course_id}/lessons")
    def get_course_lessons(course_id: LessonIdentifier, refresh: bool = False):
        return list_lessons(context, course_id, refresh=refresh)

    @router.post("/batch/extract")
    def extract_lessons_batch(options: _BatchExtractOptions):
        return batch_extract(context, options.items, options.run_ocr, options.start_paused)

    @router.get("/batch/active")
    def active_batch():
        return get_active_batch(context)

    @router.get("/tasks/{task_id}")
    def get_processing_task(task_id: LessonIdentifier):
        return get_task(context, task_id)

    @router.post(LESSON_PATH + "/extract")
    def extract_lesson(course_id: LessonIdentifier, lesson_id: LessonIdentifier, options: _ExtractOptions | None = None):
        return extract(context, course_id, lesson_id, options.run_ocr if options is not None else None)

    @router.get(LESSON_PATH + "/outputs")
    def get_outputs(course_id: LessonIdentifier, lesson_id: LessonIdentifier):
        return outputs(context, course_id, lesson_id)

    return router


def register_rpc(context):
    register_pipeline_rpc(context, "processing.list_courses", _ListCoursesParams, partial(list_courses, context))
    register_pipeline_rpc(context, "processing.list_lessons", _ListLessonsParams, partial(list_lessons, context))
    register_pipeline_rpc(context, "processing.batch_extract", _BatchExtractOptions, partial(batch_extract, context))
    register_pipeline_rpc(context, "processing.extract_lesson", _ExtractParams, partial(extract, context))
    register_pipeline_rpc(context, "processing.get_outputs", LessonParams, partial(outputs, context))
    registry = context.services.maybe("plugin_rpc")
    if registry is None or "processing.summarize_lesson" in registry.methods:
        return

    async def summarize(_call, params):
        if not context.registry.is_enabled("ai_summary"):
            raise PluginRpcError("请先启用 AI 总结插件")
        method = "ai_summary.summarize_lesson"
        return await registry.call(plugin_id="processing", permissions=(method,),
                                   method=method, params=dict(params))

    registry.register("processing.summarize_lesson", summarize)
