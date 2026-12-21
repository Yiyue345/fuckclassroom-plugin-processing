from __future__ import annotations

from collections import deque
from copy import deepcopy
from dataclasses import asdict
import threading

from .extraction import ExtractionError, LessonExtractionService
from fuckclassroom.core.plugins import PluginContext, PluginServiceError
from fuckclassroom.core.tasks import TaskCancelledError


class ProcessingTaskTracker:
    """Bounded per-runtime registry of task IDs and per-lesson batch snapshots."""

    def __init__(self, maxlen: int = 200) -> None:
        self._lock = threading.Lock()
        self._ids: deque[str] = deque(maxlen=maxlen)
        self._lookup: set[str] = set()
        self._batches: dict[str, dict[str, object]] = {}
        self._latest_batch_id: str | None = None

    def record(self, task_id: str) -> None:
        with self._lock:
            if task_id in self._lookup:
                return
            if self._ids.maxlen is not None and len(self._ids) >= self._ids.maxlen:
                evicted = self._ids.popleft()
                self._lookup.discard(evicted)
                self._batches.pop(evicted, None)
            self._ids.append(task_id)
            self._lookup.add(task_id)

    def contains(self, task_id: str) -> bool:
        with self._lock:
            return task_id in self._lookup

    def init_batch(self, task_id: str, items: list[tuple[str, str, str]]) -> None:
        self.record(task_id)
        entries = [
            {
                "course_id": cid,
                "lesson_id": lid,
                "label": label,
                "status": "queued",
                "progress": 0,
                "message": "等待处理",
                "error": None,
            }
            for cid, lid, label in items
        ]
        with self._lock:
            self._batches[task_id] = {
                "task_id": task_id,
                "total": len(entries),
                "completed": 0,
                "succeeded": 0,
                "failed": 0,
                "current_index": None,
                "current": None,
                "items": entries,
            }
            self._latest_batch_id = task_id

    def update_batch_item(
        self,
        task_id: str,
        index: int,
        *,
        status: str | None = None,
        progress: int | None = None,
        message: str | None = None,
        error: str | None = None,
    ) -> None:
        with self._lock:
            batch = self._batches.get(task_id)
            if batch is None:
                return
            items = batch["items"]
            if not isinstance(items, list) or not (0 <= index < len(items)):
                return
            item = items[index]
            if status is not None:
                item["status"] = status
            if progress is not None:
                item["progress"] = max(0, min(100, int(progress)))
            if message is not None:
                item["message"] = message
            if error is not None:
                item["error"] = error

            succeeded = sum(1 for entry in items if entry["status"] == "succeeded")
            failed = sum(1 for entry in items if entry["status"] == "failed")
            batch["succeeded"] = succeeded
            batch["failed"] = failed
            batch["completed"] = succeeded + failed

            if item["status"] == "running":
                batch["current_index"] = index
                batch["current"] = dict(item)
            elif batch["current_index"] == index:
                batch["current_index"] = None
                batch["current"] = None

    def mark_batch_cancelled(self, task_id: str) -> None:
        with self._lock:
            batch = self._batches.get(task_id)
            if batch is None:
                return
            items = batch["items"]
            if isinstance(items, list):
                for item in items:
                    if item["status"] in ("queued", "running"):
                        item["status"] = "cancelled"
                        item["message"] = "已取消"
            batch["current_index"] = None
            batch["current"] = None

    def get_batch(self, task_id: str) -> dict[str, object] | None:
        with self._lock:
            batch = self._batches.get(task_id)
            return deepcopy(batch) if batch is not None else None

    def latest_batch_id(self) -> str | None:
        with self._lock:
            return self._latest_batch_id


class _BatchLessonProgress:
    """Map single-lesson progress updates onto a coordinated batch task."""

    def __init__(
        self,
        parent,
        index: int,
        total: int,
        label: str,
        *,
        on_lesson_update=None,
    ) -> None:
        self._parent = parent
        self._index = index
        self._total = max(1, total)
        self._label = label
        self._on_lesson_update = on_lesson_update
        self._lesson_progress = 0

    def __call__(self, progress: int, message: str) -> None:
        self.raise_if_cancelled()
        clamped = max(0, min(100, int(progress)))
        self._lesson_progress = clamped
        overall = min(99, int(((self._index + clamped / 100.0) / self._total) * 100))
        self._parent(overall, f"[{self._index + 1}/{self._total}] {self._label}")
        detail = getattr(self._parent, "detail", None)
        if callable(detail):
            detail(clamped, message)
        if callable(self._on_lesson_update):
            self._on_lesson_update(progress=clamped, message=message)

    def detail(self, progress: int, message: str) -> None:
        self.raise_if_cancelled()
        clamped = max(0, min(100, int(progress)))
        fn = getattr(self._parent, "detail", None)
        if callable(fn):
            fn(clamped, message)
        if callable(self._on_lesson_update):
            # Surface fine-grained audio download / transcription / OCR message directly on the lesson
            self._on_lesson_update(progress=max(self._lesson_progress, clamped), message=message)

    def clear_detail(self) -> None:
        self.raise_if_cancelled()
        fn = getattr(self._parent, "clear_detail", None)
        if callable(fn):
            fn()

    def log(self, message: str, level: str = "info") -> None:
        self.raise_if_cancelled()
        fn = getattr(self._parent, "log", None)
        if callable(fn):
            fn(f"[{self._index + 1}/{self._total}] {self._label}: {message}", level)

    @property
    def cancel_requested(self) -> bool:
        return bool(getattr(self._parent, "cancel_requested", False))

    def raise_if_cancelled(self) -> None:
        fn = getattr(self._parent, "raise_if_cancelled", None)
        if callable(fn):
            fn()


def setup_services(context: PluginContext) -> None:
    services = context.services
    services.add(
        "extraction_service",
        LessonExtractionService(
            context.config,
            classroom=services.get("classroom_client"),
            service_lookup=services.maybe,
        ),
    )
    services.add("processing_task_tracker", ProcessingTaskTracker())
    from .desktop import register_rpc

    register_rpc(context)


def record_processing_task(context: PluginContext, task_id: str) -> None:
    tracker = context.services.maybe("processing_task_tracker")
    if tracker is not None:
        tracker.record(task_id)


def is_processing_task(context: PluginContext, task_id: str) -> bool:
    tracker = context.services.maybe("processing_task_tracker")
    return bool(tracker is not None and tracker.contains(task_id))


def get_batch_snapshot(context: PluginContext, task_id: str) -> dict[str, object] | None:
    tracker = context.services.maybe("processing_task_tracker")
    if tracker is None:
        return None
    return tracker.get_batch(task_id)


def get_latest_batch_task_id(context: PluginContext) -> str | None:
    tracker = context.services.maybe("processing_task_tracker")
    if tracker is None:
        return None
    return tracker.latest_batch_id()


def task_payload(context, task):
    snapshot = context.services.get("task_manager").as_dict(task.id) or asdict(task)
    payload = {"ok": True, "task": snapshot}
    batch = get_batch_snapshot(context, task.id)
    if batch is not None:
        payload["batch"] = batch
    return payload


def lesson_outputs_url(course_id, lesson_id):
    return f"/courses/{course_id}/lessons/{lesson_id}/outputs"


def start_extraction(context, course_id, lesson_id, *, run_ocr, auto_open_result, validate_paths=False):
    services = context.services
    extraction = services.get("extraction_service")
    label = extraction.validate_extraction_paths(course_id, lesson_id)
    result_url = lesson_outputs_url(course_id, lesson_id)
    options = {"validate_paths": True} if validate_paths else {}

    def worker(progress):
        extraction.extract_lesson(course_id, lesson_id, run_ocr=run_ocr, progress=progress, **options)
        return result_url

    task = services.get("task_manager").start(
        f"提取文字 · {label}", worker, auto_open_result=auto_open_result,
    )
    record_processing_task(context, task.id)
    return task


def start_batch_extraction(context, items: list[tuple[str, str, str]], *, run_ocr: bool, validate_paths: bool = False):
    """Run sequential extraction across multiple (course_id, lesson_id, label) entries in one task."""
    services = context.services
    extraction = services.get("extraction_service")
    tracker = services.maybe("processing_task_tracker")
    options = {"validate_paths": True} if validate_paths else {}
    total = len(items)
    task_id_holder: list[str] = []
    ready = threading.Event()

    def _update_item(index: int, **kwargs):
        if tracker is None:
            return
        ready.wait(timeout=2.0)
        if task_id_holder:
            tracker.update_batch_item(task_id_holder[0], index, **kwargs)

    def worker(progress):
        succeeded = 0
        failed: list[str] = []
        last_result_url: str | None = None
        for index, (course_id, lesson_id, label) in enumerate(items):
            raise_if_cancelled = getattr(progress, "raise_if_cancelled", None)
            if callable(raise_if_cancelled):
                try:
                    raise_if_cancelled()
                except TaskCancelledError:
                    if tracker is not None and task_id_holder:
                        tracker.mark_batch_cancelled(task_id_holder[0])
                    raise
            _update_item(index, status="running", progress=0, message="准备提取")
            sub_progress = _BatchLessonProgress(
                progress,
                index,
                total,
                label,
                on_lesson_update=lambda idx=index, **kw: _update_item(idx, status="running", **kw),
            )
            sub_progress(0, "准备提取")
            try:
                extraction.extract_lesson(
                    course_id,
                    lesson_id,
                    run_ocr=run_ocr,
                    progress=sub_progress,
                    **options,
                )
                succeeded += 1
                last_result_url = lesson_outputs_url(course_id, lesson_id)
                _update_item(index, status="succeeded", progress=100, message="已完成")
            except TaskCancelledError:
                if tracker is not None and task_id_holder:
                    tracker.mark_batch_cancelled(task_id_holder[0])
                raise
            except (ExtractionError, PluginServiceError, OSError, UnicodeError) as exc:
                failed.append(f"{label}（{exc}）")
                _update_item(index, status="failed", message="提取失败", error=str(exc))
                log_fn = getattr(progress, "log", None)
                if callable(log_fn):
                    log_fn(f"[{index + 1}/{total}] {label} 提取失败：{exc}", "error")
            clear_detail = getattr(progress, "clear_detail", None)
            if callable(clear_detail):
                clear_detail()

        if succeeded == 0:
            raise ExtractionError(f"批量提取全部失败（{len(failed)}/{total}）：{failed[0] if failed else '未知错误'}")
        if failed:
            progress(100, f"批量提取完成：成功 {succeeded}，失败 {len(failed)}")
        else:
            progress(100, f"批量提取完成（{succeeded}/{total} 课次）")
        return last_result_url

    preview = "、".join(label for _, _, label in items[:2])
    suffix = f" 等 {total} 课次" if total > 2 else ""
    title = f"批量提取文字 · {preview}{suffix}"
    task = services.get("task_manager").start(title, worker, auto_open_result=False)
    task_id_holder.append(task.id)
    if tracker is not None:
        tracker.init_batch(task.id, items)
    else:
        record_processing_task(context, task.id)
    ready.set()
    return task


__all__ = [
    "ProcessingTaskTracker",
    "get_batch_snapshot",
    "get_latest_batch_task_id",
    "is_processing_task",
    "lesson_outputs_url",
    "record_processing_task",
    "setup_services",
    "start_batch_extraction",
    "start_extraction",
    "task_payload",
]
