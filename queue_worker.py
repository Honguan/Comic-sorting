"""BallonsTranslator subprocesses and UI-independent queue execution."""
from collections import deque
from dataclasses import dataclass
from datetime import datetime
import os
from pathlib import Path
import re
import subprocess
import threading
import time
import uuid

from app_logging import logger, log_path, redact

from comic_core import (chapter_export_verified, clear_work_folders, remove_completed_series, duplicate_stems, broken_images,
                        export_chapter, image_files, load_export_state, save_export_record, translation_status, translations_complete)
from queue_errors import error_info
from queue_markers import (clear_unfinished, invalidate_prepared, invalidate_translated, mark_prepared, mark_translated,
                           mark_unfinished, only_preprocessed, prepared, translated, unfinished)
import bt_adapter


BT_STAGES = bt_adapter.STAGES
# BT prints a line per page; a chapter this long without any output has hung.
STALL_SECONDS = 300
EXPORT_STATE_LOCK = threading.Lock()
STALL_TEXT = "BallonsTranslator 卡住：處理章節時 {0} 分鐘沒有任何輸出，已中止此章節"


def parse_bt_progress(line):
    """Read tqdm's completed-page counters and ETA without inferring page counts."""
    match = re.match(r"(Text Detection|OCR|Inpaint|Translation):\s*(\d{1,3})%", line.lstrip())
    if not match or int(match[2]) > 100:
        return None
    current = total = eta = None
    detail = re.match(r"\|[^|]*\|\s*(\d+)/(\d+)\s*\[([^\]]*)\]", line.lstrip()[match.end():])
    percent = int(match[2])
    if detail:
        current, total = int(detail[1]), int(detail[2])
        if total <= 0 or current > total:
            return None
        percent = current * 100 // total
        remaining = re.search(r"<((?:\d+:)?\d{2}:\d{2})(?:,|$)", detail[3])
        eta = "00:00" if current == total else remaining[1] if remaining else None
    return match[1], percent, current, total, eta


@dataclass
class Job:
    path: Path
    action: str
    status: str = "pending"
    error: str = ""

    def should_export(self, default):
        return default if self.action == "translate" else self.action == "export"


def action_for(path, komga_root, picked=False, state=None):
    """Export chapters that already have a full result or a verified export; translate the rest.

    A chapter the user picked by itself is translated again even if Komga already has it.
    `state` is the Komga export record, read here when not given.
    """
    status, results = translation_status(path)
    if status == "可匯出":
        return "translate" if unfinished(path) or only_preprocessed(path, results) else "export"
    if not picked and str(komga_root).strip():
        try:
            chapter_export_verified(path, komga_root, load_export_state(komga_root)
                                    if state is None else state)
            return "export"
        except (OSError, ValueError):
            pass
    return "translate"


def translator_command(installation, config, python_path="", chapter=None):
    return bt_adapter.command(installation, config, python_path, chapter)


class TranslationSession:
    """Own one translator process and its descendants for a batch."""
    def __init__(self, stop, pause=None):
        self.stop = stop
        self.pause = pause
        self.lock = threading.Lock()  # Guards last_output between handing over a chapter and releasing BT on pause.
        self.process = None
        self.process_job = None
        self.watcher = None
        self.finished = threading.Event()
        self.fatal = threading.Event()
        self.stalled = threading.Event()
        self.last_output = None  # monotonic time of BT's last line while a chapter runs; None while idle

    def open(self, command, root, env, chapter, log_context):
        if self.stop.is_set():
            raise RuntimeError("已停止")
        with self.lock:
            self.last_output = time.monotonic()
        if self.process is not None and self.process.poll() is None:
            # BT's headless prompt reads the next folder from stdin.
            self.process.stdin.write(bt_adapter.folder(chapter) + "\n")
            self.process.stdin.flush()
            logger.info("[%s] translator_reuse pid=%s", log_context, self.process.pid)
            return self.process
        self.close()
        self.finished.clear()
        self.fatal.clear()
        self.stalled.clear()
        logger.info("[%s] translator_start command=%s cwd=%s", log_context, subprocess.list2cmdline(command), root)
        process = self.process = subprocess.Popen(
            command, cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        logger.info("[%s] translator_pid=%s", log_context, process.pid)
        try:
            if os.name == "nt":
                import win32api
                import win32con
                import win32job
                self.process_job = win32job.CreateJobObject(None, "")
                limits = win32job.QueryInformationJobObject(self.process_job, win32job.JobObjectExtendedLimitInformation)
                limits['BasicLimitInformation']['LimitFlags'] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                win32job.SetInformationJobObject(self.process_job, win32job.JobObjectExtendedLimitInformation, limits)
                handle = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, process.pid)
                try:
                    win32job.AssignProcessToJobObject(self.process_job, handle)
                finally:
                    handle.Close()
            self.watcher = threading.Thread(target=self.watch, daemon=True)
            self.watcher.start()
        except BaseException:
            self.close()
            raise
        return process

    def terminate(self):
        process = self.process
        if process is None:
            return
        try:
            if self.process_job is not None:
                import win32job
                win32job.TerminateJobObject(self.process_job, 1)
            elif process.poll() is None:
                process.terminate()
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        except OSError:
            pass  # The child can exit between poll and terminate.

    def watch(self):
        while not self.finished.wait(.2):
            last = self.last_output
            if last is not None and time.monotonic() - last > STALL_SECONDS:
                self.stalled.set()
            if self.stop.is_set() or self.fatal.is_set() or self.stalled.is_set() or self.process.poll() is not None:
                self.terminate()
                return
            if self.pause is not None and self.pause.is_set():
                with self.lock:
                    if self.last_output is None:
                        logger.info("translator_released_on_pause pid=%s", self.process.pid)
                        self.request_exit()
                        self.terminate()
                        return

    def request_exit(self):
        try:
            self.process.stdin.write("exit\n")
            self.process.stdin.flush()
            self.process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def close(self, graceful=False):
        if self.process is None:
            return
        try:
            if graceful and not self.stop.is_set() and self.process.poll() is None:
                self.request_exit()
        finally:
            self.finished.set()
            self.terminate()
            if self.watcher is not None:
                self.watcher.join()
                self.watcher = None
            try:
                self.process.stdin.close()
            except OSError:
                pass  # The child may already have closed its input pipe.
            self.process.stdout.close()
            if self.process_job is not None:
                self.process_job.Close()
                self.process_job = None
            self.process = None


def run_translation(command, root, env, stop, progress, log_context="", timing=None, *, session=None, chapter=None):
    """Translate one folder with headless BT; return a warning when it finished with anomalies, else None."""
    completed = False
    failures = deque(maxlen=5)
    recent = deque(maxlen=20)
    stages = {}
    pages_left = None  # Translation pages BT has not yet reported done
    ansi = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
    owned = session is None
    session = session or TranslationSession(stop)
    try:
        process = session.open(command, root, env, chapter, log_context)
        session.last_output = time.monotonic()
        if owned:
            try:
                process.stdin.write("exit\n")  # Answer BT's next-folder prompt up front.
                process.stdin.flush()
            except (BrokenPipeError, OSError):
                pass  # Read startup diagnostics even if the child already exited.
        boundary = False
        for line in process.stdout:
            session.last_output = time.monotonic()
            line = redact(ansi.sub("", line).rstrip())
            if bt_adapter.NOISE not in line:
                if line:
                    logger.info("[%s] BT %s", log_context, line)
                recent.append(line)
            if bt_adapter.FINISHED in line:
                completed = True
                if not owned:
                    boundary = True
                    break  # BT now waits on stdin for the next folder.
            record = re.search(r"\[(?:ERROR|WARNING|INFO|DEBUG)\s*\]\s+\w+:\w+:\d+ - ", line)
            diagnostic = line[record.start():] if record else line
            if bt_adapter.is_error(diagnostic) or bt_adapter.FATAL in diagnostic:
                failures.append(line)
                if bt_adapter.FATAL in diagnostic:
                    session.fatal.set()  # BT stops the pipeline but keeps waiting; end the process.
            stage_progress = parse_bt_progress(line)
            if stage_progress:
                stages[stage_progress[0]] = stage_progress[1]
                counts = re.search(r"\|\s*(\d+)/(\d+)", line)
                if stage_progress[0] == "Translation" and counts:
                    pages_left = int(counts[2]) - int(counts[1])
                progress(*stage_progress)
                elapsed = re.search(r"\[(\d+(?::\d{2}){1,2})<", line)
                if elapsed and timing is not None:
                    parts = [int(part) for part in elapsed[1].split(':')]
                    if all(part < 60 for part in parts[1:]):
                        seconds = 0
                        for part in parts:
                            seconds = seconds * 60 + part
                        timing(stage_progress[0], seconds)
        code = 0 if boundary else process.wait()
        logger.info("[%s] translator_%s=%s completed=%s fatal_errors=%s stopped=%s", log_context,
                    "boundary" if boundary else "exit", code, completed, len(failures), stop.is_set())
        if stop.is_set():
            raise RuntimeError("已停止；未執行此項目的後續動作")
        if session.stalled.is_set():
            logger.error("[%s] translator_stalled seconds=%s", log_context, STALL_SECONDS)
            detail = STALL_TEXT.format(STALL_SECONDS // 60) + "；紀錄：{0}".format(log_path())
            raise RuntimeError("\n".join((detail, *recent)))
        if session.fatal.is_set():
            raise RuntimeError("\n".join(failures) + "；紀錄：{0}".format(log_path()))
        # tqdm is the only completion signal BT prints per stage. In a reused session BT's last-page tick can
        # arrive only after the next folder starts, so the last page alone missing (at 90%+) is complete there;
        # per-page results are still checked afterwards.
        late_tick = boundary and pages_left == 1 and stages.get("Translation", 0) >= 90
        pipeline_complete = stages.get("Translation", 100) == 100 or late_tick
        if code or not completed or failures or not pipeline_complete:
            # In a reused session the finished line marks this folder done even without progress lines.
            finished_with_anomalies = completed and pipeline_complete and (boundary or bool(stages))
            detail = ("流程已完成但發現異常（exit={0}）" if finished_with_anomalies else
                      "BallonsTranslator 未成功完成（exit={0}）；請查看其 logs").format(code)
            detail += "；紀錄：{0}".format(log_path())
            for failure in failures:
                if failure not in recent:
                    detail += "\n" + failure
            if recent:
                detail += "\n" + "\n".join(recent)
            if finished_with_anomalies:
                logger.warning("[%s] completed_with_anomalies %s", log_context, detail)
                return detail
            raise RuntimeError(detail)
        return None
    except BaseException:
        session.close()
        raise
    finally:
        session.last_output = None  # BT now idles until the next chapter; that wait is not a stall.
        if owned:
            session.close()


def remove_textless_results(path, old_results, job_id):
    """Delete the result images this preprocessing run wrote: copies of `inpainted` that translation writes again."""
    results = translation_status(path)[1]
    try:
        for image in results:
            if old_results.get(image) != (image.stat().st_size, image.stat().st_mtime_ns):
                image.unlink()
        if results and not any(results[0].parent.iterdir()):
            results[0].parent.rmdir()
    except OSError as error:
        logger.warning("[%s] textless_results_kept error=%s", job_id, error)


def translate_job(job, index, path, settings, session, phase, stop, emit, job_id):
    """Run one translation or preprocessing pass over a whole chapter.

    Returns None after emitting a terminal prepared/skipped status, otherwise
    (whole_chapter, completion_note, diagnostic, result_path) for the follow-up steps.
    """
    sources = image_files(path)
    if not sources:
        raise ValueError("指定路徑沒有圖片，請選擇章節或整合輸出")
    # Fail before starting the translator: colliding outputs only surface after paid work.
    duplicates = duplicate_stems(sources)
    if duplicates:
        raise ValueError("來源有同名不同副檔名的圖片，翻譯結果會互相覆蓋；請先移除重複檔：{0}".format(
            "、".join(" / ".join(names) for names in duplicates[:5])))
    broken = broken_images(sources)
    if broken:
        raise ValueError("來源圖片是空檔或網頁，下載可能失敗；請重新下載：{0}".format(
            "、".join(broken[:5]) + (f" 等 {len(broken)} 張" if len(broken) > 5 else "")))
    if translated(path, sources):
        status, results = translation_status(path)
        if status == "可匯出":
            # Translated cleanly before (e.g. only export or upload failed): continue from export.
            if phase == "prepare":
                emit(("status", index, "prepared", "翻譯已完成，略過前處理"))
                return None
            logger.info("[%s] translation_reused results=%s", job_id, len(results))
            return True, "翻譯已完成，從匯出繼續", None, results[0].parent
    ready = prepared(path, sources) if phase else False
    if (phase == "prepare" and ready) or (phase == "translate" and not ready):
        note = "" if ready else "尚未完成前處理，或來源／前處理成果已變更；請先跑前處理"
        emit(("status", index, "prepared" if ready else "skipped", note))
        return None
    enabled = bt_adapter.stages(settings["bt_config"])
    if not any(enabled.values()):
        raise ValueError("請至少啟用一個 BallonsTranslator 處理階段")
    emit(("bt_reset", len(sources), enabled))
    mark_unfinished(path)
    if any(enabled[name] for name in ("Text Detection", "OCR", "Inpaint")):
        invalidate_prepared(path)
    if phase != "prepare":
        invalidate_translated(path)
    old_results = {image: (stat.st_size, stat.st_mtime_ns) for image in translation_status(path)[1]
                   for stat in (image.stat(),)}
    try:
        diagnostic = run_translation(*translator_command(settings["bt_path"], settings["bt_config"],
                                                         settings.get("bt_python", ""), path), stop,
                                     lambda *values: emit(("bt_progress", *values)), log_context=job_id,
                                     timing=lambda name, seconds: emit(("stage_time", index, name, seconds)),
                                     session=session, chapter=path)
    finally:
        bt_adapter.release(path)
    diagnostic = diagnostic if isinstance(diagnostic, str) else None
    completion_note = diagnostic or ""
    if diagnostic and error_info("failed", diagnostic)[0] == "DISK_FULL":
        raise RuntimeError(diagnostic)
    if phase == "prepare":
        if completion_note or stop.is_set():
            raise RuntimeError(completion_note or "已停止")
        if not bt_adapter.preprocessed(path, sources):
            raise RuntimeError("尚未完成前處理，或來源／前處理成果已變更；請先跑前處理")
        mark_prepared(path, sources)
        remove_textless_results(path, old_results, job_id)
        emit(("status", index, "prepared", ""))
        return None
    status, results = translation_status(path)
    if not translations_complete(sources, results):
        raise RuntimeError("翻譯結果不完整，未執行後續動作")
    # BT waits for its image writer before it reports a folder finished, so an unchanged file was never written:
    # its writer can hang while pages keep "finishing", leaving the textless images from preprocessing.
    stale = [image.name for image in results
             if old_results.get(image) == (image.stat().st_size, image.stat().st_mtime_ns)]
    if stale:
        logger.error("[%s] result_stale count=%s results=%s", job_id, len(stale), len(results))
        raise RuntimeError("翻譯結果不完整，未執行後續動作：BallonsTranslator 沒有寫出新的結果圖：{0}".format(
            "、".join(stale[:5]) + (f" 等 {len(stale)} 張" if len(stale) > 5 else "")))
    whole_chapter = status == "可匯出"
    if whole_chapter and diagnostic:
        # A failed LLM step still writes pages, so a full page count does not prove the text is there.
        whole_chapter = False
        completion_note = "\n".join((completion_note, "翻譯過程出現錯誤，略過自動匯出與清理；請檢查結果後再手動匯出"))
        logger.info("[%s] run_warning export_cleanup_skipped", job_id)
    if whole_chapter:
        mark_translated(path, sources)
        clear_unfinished(path)
    logger.info("[%s] result_verified sources=%s results=%s", job_id, len(sources), len(results))
    return whole_chapter, completion_note, diagnostic, results[0].parent


def complete_job(job, index, path, outcome, settings, output, skip, stop, emit, job_id, export_progress):
    """Export and clean up after the main step, then report the job's final status."""
    whole_chapter, completion_note, diagnostic, result_path = outcome
    action = job.action
    exported = False
    if stop.is_set():
        raise RuntimeError("已停止")
    if whole_chapter and job.should_export(settings.get("bt_export", False)):
        if not str(output).strip():
            raise ValueError("請設定 Komga 輸出路徑")
        target = Path(output).resolve()
        if target.is_relative_to(path) or path.is_relative_to(target):
            raise ValueError("匯出與漫畫路徑不可互相包含")
        # Parallel chapters share this record: an unlocked read-modify-write drops another chapter's record.
        with EXPORT_STATE_LOCK:
            state = load_export_state(target, strict=True)
            if action == "export" and translation_status(path)[0] != "可匯出":
                # Result was cleaned after an earlier export: nothing to rebuild or upload.
                chapter_export_verified(path, target, state)
                completion_note = "已匯出過，略過匯出"
                result_path = None
            else:
                emit(("stage", "匯出", 0, path.name))
                export_action, archive = export_chapter(
                    path.parent, path, target, state, skip, webp=settings.get("export_webp", False),
                    progress=export_progress and (lambda count, total: export_progress(count, total, path.name)))
                save_export_record(target, state, f"{path.parent.name}/{path.name}")
                result_path = archive
                exported = True
                clear_unfinished(path)
                logger.info("[%s] export_%s output=%s", job_id, export_action, archive)
                emit(("stage", "匯出", 100, path.name))
    if stop.is_set():
        raise RuntimeError("已停止，未執行後續清理")
    gcs = settings.get("gcs_upload") if result_path is not None and str(result_path).endswith(".cbz") else None
    upload_failed = False
    if gcs:
        from gcs_client import object_name, upload_verified
        name = object_name(gcs["prefix"], Path(result_path).relative_to(Path(output).resolve()))
        try:
            emit(("stage", "上傳", 0, path.name))
            upload_verified(gcs, Path(result_path), name, stop)
            logger.info("[%s] gcs_upload_verified object=%s", job_id, name)
            emit(("stage", "上傳", 100, path.name))
        except Exception as error:
            if stop.is_set():
                raise RuntimeError("已停止，未執行後續清理") from error
            # The translation is done; keep cache, result and CBZ so the upload can be retried.
            upload_failed = True
            logger.warning("[%s] gcs_upload_failed object=%s error=%s", job_id, name, redact(str(error)))
            completion_note = "\n".join(filter(None, (completion_note, "上傳失敗，已保留快取、result 與 CBZ：{0}".format(redact(str(error))))))
    cleaned = True
    if not upload_failed and (action == "cleanup" or (whole_chapter and settings.get("bt_cleanup", False) and action in ("translate", "export"))):
        with EXPORT_STATE_LOCK:  # Reads the export records and the CBZ another chapter may be replacing.
            folders, removed, errors = clear_work_folders(path, output, include_result=settings.get("bt_cleanup_result", False))
        logger.info("[%s] cleanup_result folders=%s removed=%s errors=%s", job_id, folders, removed, errors)
        if errors:
            if not exported:
                raise RuntimeError("\n".join(errors))
            cleaned = False
            completion_note = "\n".join(filter(None, (completion_note, "已匯出，但清理未完成：", *errors)))
    if cleaned and not upload_failed and whole_chapter and settings.get("bt_remove_series", False) and action in ("translate", "export", "cleanup"):
        try:
            root = settings.get("manga_root", "")
            # A chapter directly under the manga root would make the root itself the "series".
            if not str(root).strip() or Path(root).resolve() != path.parent.parent.resolve():
                raise ValueError("作品資料夾不在漫畫根目錄的下一層，保留作品")
            with EXPORT_STATE_LOCK:
                chapters = remove_completed_series(path.parent, output, path.parent.parent)
            logger.info("[%s] series_recycled path=%s chapters=%s", job_id, path.parent, chapters)
            completion_note = "\n".join(filter(None, (completion_note, "整部作品已完成匯出，作品資料夾已移至資源回收筒")))
        except Exception as error:
            # An unfinished series is the normal case: keep the job successful and log why.
            logger.info("[%s] series_kept path=%s reason=%s", job_id, path.parent, redact(str(error)))
    if cleaned and gcs and not upload_failed and gcs["delete"]:
        archive = Path(result_path)
        try:
            with EXPORT_STATE_LOCK:  # Another chapter of the series may be creating its CBZ in this folder.
                archive.unlink()  # Verified in the cloud; cleanup above already used the local copy.
                try:
                    archive.parent.rmdir()  # Only when the series folder in Komga is now empty.
                except OSError:
                    pass
        except OSError as error:
            logger.warning("[%s] gcs_local_kept path=%s error=%s", job_id, archive, error)
            completion_note = "\n".join(filter(None, (completion_note, "已上傳，但本機 CBZ 無法刪除：{0}".format(error))))
        else:
            logger.info("[%s] gcs_local_deleted path=%s", job_id, archive)
            # The CBZ now lives only in the bucket: point at its Komga folder, or at nothing.
            result_path = archive.parent if archive.parent.is_dir() else None
    warning = upload_failed or (action == "translate" and isinstance(diagnostic, str) and diagnostic)
    emit(("status", index, "done_warning" if warning else "done", completion_note))
    if action == "translate" and result_path is not None:
        emit(("result", result_path))
    logger.info("[%s] job_done", job_id)


def run_jobs(jobs, settings, output, skip, stop, emit, *, pause=None, checkpoint=None, blocked_jobs=(), before_job=None):
    """Run a pending-job snapshot in one process; only the event consumer mutates Job state.

    Workflow selection (parallel, prepare-only, translate-only) lives in queue_parallel.run_queue."""
    phase = settings.get("bt_phase")
    run_started = time.monotonic()
    paused_seconds = 0
    run_timestamp = datetime.now().astimezone().isoformat(timespec='seconds')
    def export_progress(count, total, name=""):
        if stop.is_set():
            raise RuntimeError("已停止；未執行此項目的後續動作")
        emit(("stage", "匯出", int(count * 100 / total), name))

    session = TranslationSession(stop, pause) if phase or sum(job.action == "translate" for job in jobs) > 1 else None
    failed_paths = set()
    run_id = uuid.uuid4().hex[:10]
    logger.info("[%s] queue_start jobs=%s export=%s cleanup=%s", run_id, len(jobs),
                settings.get("bt_export", False), settings.get("bt_cleanup", False))
    # A translated chapter exports, uploads and cleans up on this thread while the next chapter
    # translates; anything that depends on it (same path, export/cleanup jobs, pause) waits first.
    pending = None  # (thread, path) of the chapter still finishing

    def settle():
        """Wait for the finishing chapter, then save its checkpoint; False stops the queue."""
        nonlocal pending
        if pending is None:
            return True
        pending[0].join()
        pending = None
        return checkpoint is None or checkpoint()

    def fail(index, action, path, job_id, error):
        status = "cancelled" if stop.is_set() else "failed"
        code, reason = error_info(status, str(error))
        logger.error("[%s] job_%s action=%s path=%s error_code=%s reason=%s", job_id,
                     status, action, path, code, reason, exc_info=error)
        failed_paths.add(path)
        emit(("status", index, status, redact(str(error))))
        if code in ("LLM_QUOTA", "LLM_AUTH", "DISK_FULL"):
            # Every later chapter would fail the same way: keep this diagnostic and leave them pending.
            stop.set()
            logger.error("[%s] queue_stopped error_code=%s reason=%s", run_id, code, reason)

    def finish(index, job, path, outcome, job_id, job_started, job_timestamp):
        if outcome is not None:
            try:
                complete_job(job, index, path, outcome, settings, output, skip, stop, emit, job_id, export_progress)
            except Exception as error:
                fail(index, job.action, path, job_id, error)
        emit(("job_time", index, job_timestamp, datetime.now().astimezone().isoformat(timespec='seconds'),
              time.monotonic() - job_started))
        emit(("total", index + 1))

    try:
        for index, job in enumerate(jobs):
            # before_job returns False to skip a job, or "blocked" when another worker failed its folder.
            go = True if before_job is None else before_job(index)
            if not go:
                if stop.is_set():
                    break
                emit(("total", index + 1))
                continue
            if pause is not None and pause.is_set() and not stop.is_set():
                if not settle():
                    break
                paused_at = time.monotonic()
                logger.info("[%s] queue_paused next_job=%s", run_id, index + 1)
                emit(("paused", paused_at))
                while pause.is_set() and not stop.wait(.1):
                    pass
                duration = time.monotonic() - paused_at
                paused_seconds += duration
                emit(("resumed", duration))
                logger.info("[%s] queue_resume pause_seconds=%.3f stopped=%s", run_id, duration, stop.is_set())
            if stop.is_set():
                break
            path, action = Path(job.path).resolve(), job.action
            if pending is not None and (action != "translate" or pending[1] == path) and not settle():
                break
            job_id = f"{run_id}/{index + 1}"
            logger.info("[%s] job_start action=%s path=%s", job_id, action, path)
            if path in failed_paths or index in blocked_jobs or go == "blocked":
                failed_paths.add(path)
                logger.warning("[%s] job_blocked predecessor_failed", job_id)
                emit(("status", index, "blocked", "此路徑前置工作失敗，跳過後續動作"))
                emit(("total", index + 1))
                if checkpoint is not None and not checkpoint():
                    break
                continue
            emit(("status", index, "running", ""))
            if checkpoint is not None and not checkpoint():
                emit(("status", index, "cancelled", "已停止；未執行此項目的後續動作"))
                break
            job_started = time.monotonic()
            job_timestamp = datetime.now().astimezone().isoformat(timespec='seconds')
            try:
                if action not in ("translate", "export", "cleanup"):
                    raise ValueError("不支援的佇列動作：{0}".format(action))
                if not path.is_dir():
                    raise ValueError("漫畫路徑不存在")
                if job.should_export(settings.get("bt_export", False)) and str(output).strip():
                    target = Path(output).resolve()
                    if target.is_relative_to(path) or path.is_relative_to(target):
                        raise ValueError("匯出與漫畫路徑不可互相包含")
                if action == "translate":
                    try:
                        outcome = translate_job(job, index, path, settings, session, phase, stop, emit, job_id)
                    except Exception as error:
                        # BT's Qt runtime crashes now and then on a chapter that then translates fine: retry once.
                        if stop.is_set() or error_info("failed", str(error))[0] != "PROCESS_CRASH":
                            raise
                        logger.warning("[%s] job_retry_after_crash error=%s", job_id, redact(str(error)).splitlines()[0])
                        if session is not None:
                            session.close()
                        outcome = translate_job(job, index, path, settings, session, phase, stop, emit, job_id)
                else:
                    outcome = (True, "", None, None)
            except Exception as error:
                if action == "translate" and session is not None:
                    session.close()
                fail(index, action, path, job_id, error)
                outcome = None
            # The previous chapter finishes before this one does, so totals and checkpoints stay in order.
            halted = not settle()
            if action == "translate" and outcome is not None and not stop.is_set() and not halted:
                thread = threading.Thread(target=finish, args=(index, job, path, outcome, job_id,
                                                               job_started, job_timestamp), daemon=True)
                pending = (thread, path)
                thread.start()
                continue
            finish(index, job, path, outcome, job_id, job_started, job_timestamp)
            if halted or (checkpoint is not None and not checkpoint()):
                break
        settle()
    finally:
        if pending is not None:
            pending[0].join()
        if session is not None:
            session.close(graceful=True)
        logger.info("[%s] queue_end stopped=%s failed_paths=%s", run_id, stop.is_set(), len(failed_paths))
        emit(("run_time", run_timestamp, datetime.now().astimezone().isoformat(timespec='seconds'),
              time.monotonic() - run_started - paused_seconds))
        emit(("done",))
