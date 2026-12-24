from __future__ import annotations

from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor, wait
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
from typing import Any

from .extraction import ExtractionError, LessonExtractionService
from fuckclassroom.core.plugins import PluginContext, PluginServiceError
from fuckclassroom.core.tasks import TaskCancelledError


class ProcessingTaskTracker:
    """Bounded per-runtime registry of task IDs and per-lesson batch snapshots."""

    def __init__(self, maxlen: int = 200) -> None:
        self._lock = threading.Lock()
        self._ids: deque[str] = deque(maxlen=maxlen)
        self.controls: dict[str, threading.Event] = {}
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
                self.controls.pop(evicted, None)
                self._batches.pop(evicted, None)
            self._ids.append(task_id)
            self._lookup.add(task_id)

    def contains(self, task_id: str) -> bool:
        with self._lock:
            return task_id in self._lookup

    def init_batch(
        self,
        task_id: str,
        items: list[tuple[str, str, str]],
        *,
        prefetch_limit: int = 0,
        run_ocr: bool = True,
    ) -> None:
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
                "asr_status": "queued",
                "asr_progress": 0,
                "asr_message": "排队中",
                "ocr_status": "queued" if run_ocr else "skipped",
                "ocr_progress": 0 if run_ocr else 100,
                "ocr_message": "排队中" if run_ocr else "未启用",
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
                "active_asr": [],
                "active_ocr": [],
                "prefetched_count": 0,
                "prefetch_limit": max(0, int(prefetch_limit)),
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
        asr_status: str | None = None,
        asr_progress: int | None = None,
        asr_message: str | None = None,
        ocr_status: str | None = None,
        ocr_progress: int | None = None,
        ocr_message: str | None = None,
    ) -> None:
        with self._lock:
            batch = self._batches.get(task_id)
            if batch is None:
                return
            items = batch["items"]
            if not isinstance(items, list) or not (0 <= index < len(items)):
                return
            item = items[index]
            if item["status"] in {"succeeded", "failed", "cancelled"}:
                return
            if status is not None:
                item["status"] = status
            if progress is not None:
                item["progress"] = max(0, min(100, int(progress)))
            if message is not None:
                item["message"] = message
            if error is not None:
                item["error"] = error
            if asr_status is not None:
                item["asr_status"] = asr_status
            if asr_progress is not None:
                item["asr_progress"] = max(0, min(100, int(asr_progress)))
            if asr_message is not None:
                item["asr_message"] = asr_message
            if ocr_status is not None:
                item["ocr_status"] = ocr_status
            if ocr_progress is not None:
                item["ocr_progress"] = max(0, min(100, int(ocr_progress)))
            if ocr_message is not None:
                item["ocr_message"] = ocr_message

            succeeded = sum(1 for entry in items if entry["status"] == "succeeded")
            failed = sum(1 for entry in items if entry["status"] == "failed")
            batch["succeeded"] = succeeded
            batch["failed"] = failed
            batch["completed"] = succeeded + failed

            active_asr: list[dict[str, object]] = []
            active_ocr: list[dict[str, object]] = []
            prefetched_count = 0
            for idx, entry in enumerate(items):
                if entry.get("asr_status") == "running":
                    active_asr.append(
                        {
                            "index": idx,
                            "course_id": entry["course_id"],
                            "lesson_id": entry["lesson_id"],
                            "label": entry["label"],
                            "status": entry["asr_status"],
                            "progress": entry["asr_progress"],
                            "message": entry["asr_message"],
                        }
                    )
                elif entry.get("asr_status") == "audio_ready":
                    prefetched_count += 1
                if entry.get("ocr_status") == "running":
                    active_ocr.append(
                        {
                            "index": idx,
                            "course_id": entry["course_id"],
                            "lesson_id": entry["lesson_id"],
                            "label": entry["label"],
                            "status": entry["ocr_status"],
                            "progress": entry["ocr_progress"],
                            "message": entry["ocr_message"],
                        }
                    )
            batch["active_asr"] = active_asr
            batch["active_ocr"] = active_ocr
            batch["prefetched_count"] = prefetched_count

            if item["status"] == "running":
                batch["current_index"] = index
                batch["current"] = dict(item)
            elif batch["current_index"] == index:
                fallback = next(
                    ((idx, entry) for idx, entry in enumerate(items) if entry["status"] == "running"),
                    None,
                )
                if fallback is not None:
                    batch["current_index"] = fallback[0]
                    batch["current"] = dict(fallback[1])
                else:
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
                    if item.get("asr_status") in ("queued", "prefetching", "audio_ready", "running"):
                        item["asr_status"] = "cancelled"
                        item["asr_message"] = "已取消"
                    if item.get("ocr_status") in ("queued", "running"):
                        item["ocr_status"] = "cancelled"
                        item["ocr_message"] = "已取消"
            batch["current_index"] = None
            batch["current"] = None
            batch["active_asr"] = []
            batch["active_ocr"] = []
            batch["prefetched_count"] = 0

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


@dataclass
class _ParallelLessonState:
    index: int
    course_id: str
    lesson_id: str
    label: str
    lock: threading.Lock = field(default_factory=threading.Lock)
    asr_status: str = "queued"
    asr_progress: int = 0
    asr_message: str = "排队中"
    ocr_status: str = "queued"
    ocr_progress: int = 0
    ocr_message: str = "排队中"
    asr_done: bool = False
    ocr_done: bool = False
    asr_result: Any = None
    ppt_result: Any = None
    asr_error: Exception | None = None
    ocr_error: Exception | None = None
    finalized: bool = False


def _format_parallel_lesson_message(state: _ParallelLessonState, run_ocr: bool) -> str:
    parts: list[str] = []
    if state.asr_status == "running":
        parts.append(f"转写 {state.asr_progress}%（{state.asr_message}）" if state.asr_message else f"转写 {state.asr_progress}%")
    elif state.asr_status == "prefetching":
        parts.append(state.asr_message or "正在预下载音频")
    elif state.asr_status == "audio_ready":
        parts.append("音频已预下载")
    elif state.asr_status == "succeeded":
        parts.append("转写已完成")
    elif state.asr_status == "failed":
        parts.append("转写失败")

    if run_ocr:
        if state.ocr_status == "running":
            parts.append(f"OCR {state.ocr_progress}%（{state.ocr_message}）" if state.ocr_message else f"OCR {state.ocr_progress}%")
        elif state.ocr_status == "succeeded":
            parts.append("OCR 已完成")
        elif state.ocr_status == "failed":
            parts.append("OCR 失败")
    return " · ".join(parts) if parts else "准备提取"


def _compute_lesson_progress(state: _ParallelLessonState, run_ocr: bool) -> int:
    if state.finalized and state.asr_error is None and state.ocr_error is None:
        return 100
    if run_ocr:
        return min(95, int(state.asr_progress * 0.65 + state.ocr_progress * 0.30))
    return min(95, int(state.asr_progress * 0.90 + state.ocr_progress * 0.05))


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
    tracker = context.services.maybe("processing_task_tracker")
    control = tracker.controls.get(task.id) if tracker else None
    if control is not None:
        snapshot = {**snapshot, "paused": control.is_set()}
    payload = {"ok": True, "task": snapshot}
    batch = get_batch_snapshot(context, task.id)
    if batch is not None:
        payload["batch"] = batch
    return payload


def lesson_outputs_url(course_id, lesson_id):
    return f"/courses/{course_id}/lessons/{lesson_id}/outputs"


class _ControlledProgress:
    def __init__(self, parent, paused, stopped=None):
        self.parent = parent
        self.paused = paused
        self.stopped = stopped

    def __getattr__(self, name):
        return getattr(self.parent, name)

    @property
    def cancel_requested(self):
        # Worker cancel checks are synchronous. Hold their ACK while paused.
        while self.paused.is_set() and getattr(self.parent, "cancel_requested", False) is not True:
            if self.stopped is not None and self.stopped.is_set():
                return True
            time.sleep(0.1)
        if self.stopped is not None and self.stopped.is_set():
            return True
        return getattr(self.parent, "cancel_requested", False) is True

    def raise_if_cancelled(self, stopped=None):
        stop_flag = stopped if stopped is not None else self.stopped
        check = getattr(self.parent, "raise_if_cancelled", None)
        while self.paused.is_set():
            if stop_flag is not None and stop_flag.is_set():
                raise TaskCancelledError("任务已停止")
            if check:
                check()
            time.sleep(0.1)
        if stop_flag is not None and stop_flag.is_set():
            raise TaskCancelledError("任务已停止")
        if check:
            check()

    def __call__(self, value, message):
        self.raise_if_cancelled()
        self.parent(value, message)


def start_extraction(context, course_id, lesson_id, *, run_ocr, auto_open_result, validate_paths=False):
    services = context.services
    extraction = services.get("extraction_service")
    label = extraction.validate_extraction_paths(course_id, lesson_id)
    result_url = lesson_outputs_url(course_id, lesson_id)
    options = {"validate_paths": True} if validate_paths else {}

    paused = threading.Event()

    def worker(progress):
        progress = _ControlledProgress(progress, paused)
        extraction.extract_lesson(course_id, lesson_id, run_ocr=run_ocr, progress=progress, **options)
        return result_url

    task = services.get("task_manager").start(
        f"提取文字 · {label}", worker, auto_open_result=auto_open_result,
    )
    record_processing_task(context, task.id)
    tracker = services.maybe("processing_task_tracker")
    if tracker is not None:
        tracker.controls[task.id] = paused
    return task


def _can_use_parallel_stages(extraction: object) -> bool:
    return (
        isinstance(extraction, LessonExtractionService)
        and "extract_lesson" not in getattr(extraction, "__dict__", {})
        and hasattr(extraction, "extract_transcript_stage")
        and hasattr(extraction, "extract_ppt_stage")
        and hasattr(extraction, "finalize_lesson_outputs")
    )


def start_batch_extraction(
    context,
    items: list[tuple[str, str, str]],
    *,
    run_ocr: bool,
    validate_paths: bool = False,
    start_paused: bool = False,
):
    """Run decoupled parallel ASR + OCR extraction across multiple lessons in one unified batch task."""
    services = context.services
    extraction = services.get("extraction_service")
    tracker = services.maybe("processing_task_tracker")
    options = {"validate_paths": True} if validate_paths else {}
    total = len(items)
    task_id_holder: list[str] = []
    ready = threading.Event()

    config = getattr(extraction, "config", context.config)
    prefetch_limit = max(0, int(getattr(config, "batch_audio_prefetch_count", 2)))

    def _update_item(index: int, **kwargs):
        if tracker is None:
            return
        ready.wait(timeout=2.0)
        if task_id_holder:
            tracker.update_batch_item(task_id_holder[0], index, **kwargs)

    paused = threading.Event()
    if start_paused:
        paused.set()

    def worker(progress):
        stopped = threading.Event()
        controlled = _ControlledProgress(progress, paused, stopped)
        with TemporaryDirectory(prefix="fc-next-", ignore_cleanup_errors=True) as folder:
            try:
                if _can_use_parallel_stages(extraction):
                    return run_parallel_batch(controlled, Path(folder), stopped)
                return run_legacy_batch(controlled, Path(folder), stopped)
            finally:
                stopped.set()

    def run_legacy_batch(progress, folder: Path, stopped: threading.Event):
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = None

            def check_download():
                if stopped.is_set():
                    raise TaskCancelledError("预下载已停止")
                progress.raise_if_cancelled(stopped)

            def prepare(index):
                cid, lid, _label = items[index]

                def report(message):
                    _update_item(index, message=message)

                try:
                    path = extraction.prefetch_audio(cid, lid, folder / f"{index}.wav", check_download, report)
                    if path:
                        report("音频已就绪")
                    return path
                except TaskCancelledError:
                    raise
                except Exception:
                    if not stopped.is_set():
                        report("预下载未完成，将在转写时重试")
                    return None

            succeeded = 0
            failed: list[str] = []
            last_result_url: str | None = None
            for index, (course_id, lesson_id, label) in enumerate(items):
                try:
                    progress.raise_if_cancelled()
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

                def start_next(idx=index + 1):
                    nonlocal pending
                    if pending is None and idx < total and prefetch_limit > 0 and not paused.is_set():
                        if callable(getattr(progress, "log", None)):
                            progress.log(f"预下载下一课次音频 · {items[idx][2]}")
                        pending = pool.submit(prepare, idx)

                audio = None
                try:
                    sub_progress(0, "准备提取")
                    if pending is not None:
                        audio = pending.result()
                        pending = None
                    progress.raise_if_cancelled()
                    extraction.extract_lesson(
                        course_id,
                        lesson_id,
                        run_ocr=run_ocr,
                        progress=sub_progress,
                        prepared_audio=audio,
                        on_asr_ready=start_next,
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
                finally:
                    if audio is not None:
                        try:
                            audio.unlink(missing_ok=True)
                        except OSError:
                            pass
                clear_detail = getattr(progress, "clear_detail", None)
                if callable(clear_detail):
                    clear_detail()

            if succeeded == 0:
                raise ExtractionError(
                    f"批量提取全部失败（{len(failed)}/{total}）：{failed[0] if failed else '未知错误'}"
                )
            if failed:
                progress(100, f"批量提取完成：成功 {succeeded}，失败 {len(failed)}")
            else:
                progress(100, f"批量提取完成（{succeeded}/{total} 课次）")
            return last_result_url

    def run_parallel_batch(progress, folder: Path, stopped: threading.Event):
        # Honor start_paused or immediate cancellation before starting any pool or download.
        try:
            progress.raise_if_cancelled()
        except TaskCancelledError:
            if tracker is not None and task_id_holder:
                tracker.mark_batch_cancelled(task_id_holder[0])
            raise

        current_config = getattr(extraction, "config", context.config)
        asr_workers = max(1, int(getattr(current_config, "asr_max_concurrent_tasks", 2)))
        ocr_lesson_workers = max(1, int(getattr(current_config, "ocr_max_concurrent_tasks", 2)))
        ocr_image_workers = max(1, int(getattr(current_config, "ocr_workers", 4)))
        effective_prefetch = max(0, int(getattr(current_config, "batch_audio_prefetch_count", 2)))
        shared_ocr_limit = max(ocr_image_workers, ocr_lesson_workers)
        shared_ocr_sem = threading.Semaphore(shared_ocr_limit)

        parent_lock = threading.Lock()
        summary_lock = threading.Lock()
        states = [
            _ParallelLessonState(
                index=idx,
                course_id=cid,
                lesson_id=lid,
                label=label,
                ocr_status="queued" if run_ocr else "skipped",
                ocr_progress=0 if run_ocr else 100,
                ocr_message="排队中" if run_ocr else "未启用",
            )
            for idx, (cid, lid, label) in enumerate(items)
        ]

        succeeded = 0
        failed: list[str] = []
        last_result_url: str | None = None
        cancel_error: list[TaskCancelledError] = []

        def safe_log(message: str, level: str = "info") -> None:
            log_fn = getattr(progress, "log", None)
            if callable(log_fn):
                with parent_lock:
                    log_fn(message, level)

        def publish_overall_progress() -> None:
            with summary_lock:
                done_count = succeeded + len(failed)
                asr_active = sum(1 for st in states if st.asr_status == "running")
                ocr_active = sum(1 for st in states if st.ocr_status == "running")
                total_pct = sum(_compute_lesson_progress(st, run_ocr) for st in states)
            overall = min(99, int(total_pct / max(1, total)))
            parts = []
            if asr_active:
                parts.append(f"转写中 {asr_active}")
            if ocr_active:
                parts.append(f"OCR 中 {ocr_active}")
            parts.append(f"已完成 {done_count}/{total}")
            text = " · ".join(parts)
            if stopped.is_set():
                return
            try:
                progress.raise_if_cancelled()
                with parent_lock:
                    if not stopped.is_set():
                        progress.parent(overall, text)
            except TaskCancelledError as exc:
                cancel_error.append(exc)
                stopped.set()

        def sync_state_to_tracker(state: _ParallelLessonState, *, status_override: str | None = None, error: str | None = None) -> None:
            with state.lock:
                lesson_pct = _compute_lesson_progress(state, run_ocr)
                if status_override is not None:
                    overall_status = status_override
                    lesson_msg = "已完成" if status_override == "succeeded" else ("提取失败" if status_override == "failed" else _format_parallel_lesson_message(state, run_ocr))
                elif state.asr_status == "running" or state.ocr_status == "running":
                    overall_status = "running"
                    lesson_msg = _format_parallel_lesson_message(state, run_ocr)
                else:
                    overall_status = None
                    lesson_msg = _format_parallel_lesson_message(state, run_ocr)
                asr_s, asr_p, asr_m = state.asr_status, state.asr_progress, state.asr_message
                ocr_s, ocr_p, ocr_m = state.ocr_status, state.ocr_progress, state.ocr_message
                _update_item(
                    state.index,
                    status=overall_status,
                    progress=100 if status_override == "succeeded" else lesson_pct,
                    message=lesson_msg,
                    error=error,
                    asr_status=asr_s,
                    asr_progress=asr_p,
                    asr_message=asr_m,
                    ocr_status=ocr_s,
                    ocr_progress=ocr_p,
                    ocr_message=ocr_m,
                )
            publish_overall_progress()

        class _StageProgressAdapter:
            def __init__(self, state: _ParallelLessonState, stage: str) -> None:
                self._state = state
                self._stage = stage

            def __call__(self, value: int, message: str) -> None:
                self.raise_if_cancelled()
                clamped = max(0, min(100, int(value)))
                with self._state.lock:
                    if self._stage == "asr":
                        self._state.asr_progress = clamped
                        self._state.asr_message = message
                    elif self._stage == "ocr":
                        self._state.ocr_progress = clamped
                        self._state.ocr_message = message
                sync_state_to_tracker(self._state)

            def detail(self, value: int, message: str) -> None:
                self.raise_if_cancelled()
                clamped = max(0, min(100, int(value)))
                with self._state.lock:
                    if self._stage == "asr":
                        self._state.asr_progress = max(self._state.asr_progress, clamped)
                        self._state.asr_message = message
                    elif self._stage == "ocr":
                        self._state.ocr_progress = max(self._state.ocr_progress, clamped)
                        self._state.ocr_message = message
                sync_state_to_tracker(self._state)

            def clear_detail(self) -> None:
                pass

            def log(self, message: str, level: str = "info") -> None:
                safe_log(f"[{self._state.index + 1}/{total}] {self._state.label}: {message}", level)

            @property
            def cancel_requested(self) -> bool:
                return bool(progress.cancel_requested)

            def raise_if_cancelled(self) -> None:
                progress.raise_if_cancelled(stopped)

        def finalize_if_ready(state: _ParallelLessonState) -> None:
            nonlocal succeeded, last_result_url
            with state.lock:
                if not (state.asr_done and state.ocr_done) or state.finalized:
                    return
                state.finalized = True
                asr_err = state.asr_error
                ocr_err = state.ocr_error
                asr_res = state.asr_result
                ppt_res = state.ppt_result

            if stopped.is_set():
                return

            if asr_err is not None or ocr_err is not None:
                primary = asr_err or ocr_err
                with summary_lock:
                    failed.append(f"{state.label}（{primary}）")
                sync_state_to_tracker(state, status_override="failed", error=str(primary))
                safe_log(f"[{state.index + 1}/{total}] {state.label} 提取失败：{primary}", "error")
                return

            try:
                progress.raise_if_cancelled(stopped)
                finalize_adapter = _StageProgressAdapter(state, "finalize")
                extraction.finalize_lesson_outputs(
                    state.course_id,
                    state.lesson_id,
                    transcript_result=asr_res,
                    ppt_result=ppt_res,
                    progress=finalize_adapter,
                )
                with summary_lock:
                    succeeded += 1
                    last_result_url = lesson_outputs_url(state.course_id, state.lesson_id)
                sync_state_to_tracker(state, status_override="succeeded")
                safe_log(f"[{state.index + 1}/{total}] {state.label} 全部提取完成", "info")
            except TaskCancelledError as exc:
                cancel_error.append(exc)
                stopped.set()
            except (ExtractionError, PluginServiceError, OSError, UnicodeError) as exc:
                with summary_lock:
                    failed.append(f"{state.label}（{exc}）")
                sync_state_to_tracker(state, status_override="failed", error=str(exc))
                safe_log(f"[{state.index + 1}/{total}] {state.label} 合并输出失败：{exc}", "error")

        safe_log(
            f"开始并行批量提取（{total} 课次）：同时转写 {asr_workers} 课 · "
            f"同时 OCR {ocr_lesson_workers} 课（共享图片推理并发 {shared_ocr_limit}）· "
            f"录播预下载缓冲 {effective_prefetch} 节",
            "info",
        )

        # Bounded 1-stream sequential audio prefetch state for lessons 1..total-1
        first_asr_ready = threading.Event()
        prefetch_shutdown = threading.Event()
        audio_ready_events = [threading.Event() for _ in range(total)]
        audio_ready_events[0].set()
        prefetched_paths: dict[int, Path | None] = {}
        prefetched_permits: dict[int, bool] = {}
        buffer_slots = threading.Semaphore(effective_prefetch) if effective_prefetch > 0 else None

        if effective_prefetch == 0:
            for ev in audio_ready_events:
                ev.set()

        def check_download() -> None:
            if stopped.is_set() or prefetch_shutdown.is_set():
                raise TaskCancelledError("预下载已停止")
            progress.raise_if_cancelled(stopped)

        def prefetch_loop() -> None:
            assert buffer_slots is not None
            try:
                while not first_asr_ready.wait(timeout=0.05):
                    if stopped.is_set() or prefetch_shutdown.is_set():
                        return
                    check_download()

                for idx in range(1, total):
                    if stopped.is_set() or prefetch_shutdown.is_set():
                        return
                    check_download()
                    while not buffer_slots.acquire(timeout=0.1):
                        if stopped.is_set() or prefetch_shutdown.is_set():
                            return
                        check_download()
                    permit_held = True
                    state = states[idx]
                    cid, lid, label = items[idx]
                    target = folder / f"{idx}.wav"

                    def report(message: str, st: _ParallelLessonState = state) -> None:
                        with st.lock:
                            st.asr_status = "prefetching"
                            st.asr_message = message
                        sync_state_to_tracker(st)

                    try:
                        with state.lock:
                            state.asr_status = "prefetching"
                            state.asr_message = "正在预下载音频"
                        sync_state_to_tracker(state)
                        safe_log(f"[{idx + 1}/{total}] {label}: 开始预下载整节音频", "info")
                        staged = extraction.prefetch_audio(cid, lid, target, check_download, report)
                        if staged is not None:
                            prefetched_paths[idx] = staged
                            prefetched_permits[idx] = True
                            permit_held = False
                            with state.lock:
                                state.asr_status = "audio_ready"
                                state.asr_message = "音频已预下载就绪"
                            sync_state_to_tracker(state)
                            safe_log(f"[{idx + 1}/{total}] {label}: 音频预下载完成，等待转写", "info")
                        else:
                            prefetched_paths[idx] = None
                            prefetched_permits[idx] = False
                            with state.lock:
                                state.asr_status = "queued"
                                state.asr_message = "跳过预下载"
                            sync_state_to_tracker(state)
                    except TaskCancelledError as exc:
                        if not prefetch_shutdown.is_set():
                            cancel_error.append(exc)
                            stopped.set()
                        return
                    except Exception as exc:
                        target.unlink(missing_ok=True)
                        prefetched_paths[idx] = None
                        prefetched_permits[idx] = False
                        if not stopped.is_set():
                            safe_log(f"[{idx + 1}/{total}] {label}: 预下载未完成，将在转写时重试（{exc}）", "warning")
                            with state.lock:
                                state.asr_status = "queued"
                                state.asr_message = "预下载未完成，将在转写时重试"
                            sync_state_to_tracker(state)
                    finally:
                        if permit_held:
                            buffer_slots.release()
                        audio_ready_events[idx].set()
            except TaskCancelledError as exc:
                if not prefetch_shutdown.is_set():
                    cancel_error.append(exc)
                    stopped.set()
            finally:
                for ev in audio_ready_events:
                    ev.set()

        def run_asr_stage(idx: int) -> None:
            state = states[idx]
            prepared_audio: Path | None = None
            holds_permit = False
            try:
                progress.raise_if_cancelled(stopped)
                if idx > 0 and effective_prefetch > 0:
                    while not audio_ready_events[idx].wait(timeout=0.1):
                        if stopped.is_set():
                            raise TaskCancelledError("任务已停止")
                        progress.raise_if_cancelled(stopped)
                    prepared_audio = prefetched_paths.pop(idx, None)
                    holds_permit = prefetched_permits.pop(idx, False)

                progress.raise_if_cancelled(stopped)
                with state.lock:
                    state.asr_status = "running"
                    state.asr_progress = 0
                    state.asr_message = "准备语音转写"
                sync_state_to_tracker(state)

                result = extraction.extract_transcript_stage(
                    state.course_id,
                    state.lesson_id,
                    progress=_StageProgressAdapter(state, "asr"),
                    prepared_audio=prepared_audio,
                    validate_paths=validate_paths,
                    on_asr_ready=(first_asr_ready.set if idx == 0 else None),
                    reuse_existing=True,
                )
                with state.lock:
                    state.asr_result = result
                    state.asr_done = True
                    state.asr_status = "succeeded"
                    state.asr_progress = 100
                    state.asr_message = "已复用转写" if result.reused else "转写已完成"
                sync_state_to_tracker(state)
            except TaskCancelledError as exc:
                cancel_error.append(exc)
                stopped.set()
                return
            except (ExtractionError, PluginServiceError, OSError, UnicodeError) as exc:
                with state.lock:
                    state.asr_error = exc
                    state.asr_done = True
                    state.asr_status = "failed"
                    state.asr_message = f"转写失败：{exc}"
                sync_state_to_tracker(state)
                safe_log(f"[{idx + 1}/{total}] {state.label} 语音转写失败：{exc}", "error")
            finally:
                if idx == 0:
                    first_asr_ready.set()
                if prepared_audio is not None:
                    try:
                        prepared_audio.unlink(missing_ok=True)
                    except OSError:
                        pass
                if holds_permit and buffer_slots is not None:
                    buffer_slots.release()

            finalize_if_ready(state)

        def run_ocr_stage(idx: int) -> None:
            state = states[idx]
            try:
                progress.raise_if_cancelled(stopped)
                with state.lock:
                    state.ocr_status = "running"
                    state.ocr_progress = 0
                    state.ocr_message = "准备课件识别" if run_ocr else "准备读取课件文本"
                sync_state_to_tracker(state)

                result = extraction.extract_ppt_stage(
                    state.course_id,
                    state.lesson_id,
                    run_ocr=run_ocr,
                    progress=_StageProgressAdapter(state, "ocr"),
                    validate_paths=validate_paths,
                    shared_ocr_semaphore=shared_ocr_sem,
                    reuse_existing=True,
                )
                with state.lock:
                    state.ppt_result = result
                    state.ocr_done = True
                    state.ocr_status = "succeeded"
                    state.ocr_progress = 100
                    state.ocr_message = "已复用课件" if result.reused else "课件已完成"
                sync_state_to_tracker(state)
            except TaskCancelledError as exc:
                cancel_error.append(exc)
                stopped.set()
                return
            except (ExtractionError, PluginServiceError, OSError, UnicodeError) as exc:
                with state.lock:
                    state.ocr_error = exc
                    state.ocr_done = True
                    state.ocr_status = "failed"
                    state.ocr_message = f"课件失败：{exc}"
                sync_state_to_tracker(state)
                safe_log(f"[{idx + 1}/{total}] {state.label} 课件处理失败：{exc}", "error")

            finalize_if_ready(state)

        prefetch_thread: threading.Thread | None = None
        if effective_prefetch > 0 and total > 1:
            prefetch_thread = threading.Thread(
                target=prefetch_loop,
                name="batch-audio-prefetch",
                daemon=True,
            )
            prefetch_thread.start()

        asr_pool = ThreadPoolExecutor(max_workers=asr_workers, thread_name_prefix="batch-asr")
        ocr_pool = ThreadPoolExecutor(max_workers=ocr_lesson_workers, thread_name_prefix="batch-ocr")
        futures: dict[Future[None], int] = {}
        try:
            for idx in range(total):
                futures[ocr_pool.submit(run_ocr_stage, idx)] = idx
                futures[asr_pool.submit(run_asr_stage, idx)] = idx

            pending_set = set(futures)
            while pending_set:
                done, pending_set = wait(pending_set, timeout=0.2)
                for fut in done:
                    try:
                        fut.result()
                    except TaskCancelledError as exc:
                        cancel_error.append(exc)
                        stopped.set()
                    except Exception as exc:
                        # Unexpected errors abort the batch, including paused peers.
                        stopped.set()
                        _update_item(futures[fut], status="failed", message="提取失败", error=str(exc))
                        raise
                if stopped.is_set() or getattr(progress.parent, "cancel_requested", False) is True:
                    stopped.set()
                    break
        finally:
            # Wake paused workers before shutdown waits for their futures.
            stopped.set()
            prefetch_shutdown.set()
            first_asr_ready.set()
            for ev in audio_ready_events:
                ev.set()
            asr_pool.shutdown(wait=True, cancel_futures=True)
            ocr_pool.shutdown(wait=True, cancel_futures=True)
            if prefetch_thread is not None:
                prefetch_thread.join(timeout=5.0)
            if tracker is not None and task_id_holder and any(
                not fut.cancelled() and fut.exception() is not None for fut in futures
            ):
                tracker.mark_batch_cancelled(task_id_holder[0])
            # Release any prefetched .wav files that were never consumed (e.g. on cancellation)
            for leftover in list(prefetched_paths.values()):
                if leftover is not None:
                    try:
                        leftover.unlink(missing_ok=True)
                    except OSError:
                        pass

        if cancel_error or getattr(progress.parent, "cancel_requested", False) is True:
            if tracker is not None and task_id_holder:
                tracker.mark_batch_cancelled(task_id_holder[0])
            raise cancel_error[0] if cancel_error else TaskCancelledError("任务已取消")

        clear_detail = getattr(progress, "clear_detail", None)
        if callable(clear_detail):
            with parent_lock:
                clear_detail()

        if succeeded == 0:
            raise ExtractionError(
                f"批量提取全部失败（{len(failed)}/{total}）：{failed[0] if failed else '未知错误'}"
            )
        if failed:
            progress.parent(100, f"批量提取完成：成功 {succeeded}，失败 {len(failed)}")
        else:
            progress.parent(100, f"批量提取完成（{succeeded}/{total} 课次）")
        return last_result_url

    preview = "、".join(label for _, _, label in items[:2])
    suffix = f" 等 {total} 课次" if total > 2 else ""
    title = f"批量提取文字 · {preview}{suffix}"
    task = services.get("task_manager").start(title, worker, auto_open_result=False)
    task_id_holder.append(task.id)
    if tracker is not None:
        tracker.init_batch(task.id, items, prefetch_limit=prefetch_limit, run_ocr=run_ocr)
        tracker.controls[task.id] = paused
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
