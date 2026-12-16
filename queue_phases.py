"""Single-phase (prepare-only or translate-only) queue execution."""
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

import bt_adapter
from comic_core import load_json
from queue_worker import run_jobs

MODES = ("prepare", "translate")  # Phases of the parallel queue; "normal" runs one phase's jobs.


def run_phased_jobs(jobs, settings, output, skip, stop, emit, *, pause=None, checkpoint=None, blocked_jobs=(), before_job=None):
    mode = settings["bt_workflow"]
    failed = set()
    finished = set()
    started = datetime.now().astimezone().isoformat(timespec="seconds")
    elapsed = 0
    aborted = False
    timings = {}

    def save_checkpoint():
        nonlocal aborted
        aborted = not checkpoint()
        return not aborted

    try:
        load_json(settings["bt_config"], {}, strict=True)  # Fail early on a broken config.
        if mode not in MODES:
            raise ValueError("Unknown queue workflow: " + str(mode))
        with ExitStack() as cleanup:
            phase = mode
            # Export and cleanup jobs need no preprocessing; they run in the translate pass.
            indices = [i for i, job in enumerate(jobs) if i not in failed
                       and (job.action == "translate" or phase == "translate")]
            if indices:
                # The Codex account in use is the folder of the config BT runs with.
                config_path = bt_adapter.phase_config(settings["bt_config"], phase, Path(
                    settings.get("bt_account_dir") or Path(settings["bt_config"]).resolve().parent))
                cleanup.callback(config_path.unlink, missing_ok=True)
                cleanup.callback(Path(str(config_path) + '.tmp').unlink, missing_ok=True)
                options = dict(settings, bt_workflow="normal", bt_phase=phase, bt_config=str(config_path))
                if phase == "prepare":
                    options.update(bt_export=False, bt_cleanup=False, bt_open_after_completion=False)

                def forward(event):
                    nonlocal elapsed
                    kind = event[0]
                    if kind == "done":
                        return
                    if kind == "run_time":
                        elapsed += event[3]
                        return
                    if kind == "total":
                        emit(("total", event[1] * len(jobs) / len(indices)))
                        return
                    if kind in ("status", "job_time", "stage_time"):
                        index = indices[event[1]]
                        event = (kind, index, *event[2:])
                        if kind == "status" and event[2] in ("failed", "cancelled", "blocked"):
                            failed.add(index)
                        if kind == "status" and event[2] in ("done", "done_warning"):
                            finished.add(index)
                        if kind == "job_time":
                            old = timings.get(index)
                            event = (kind, index, old[2] if old else event[2], event[3], event[4] + (old[4] if old else 0))
                            timings[index] = event
                    emit(event)

                run_jobs(tuple(jobs[i] for i in indices), options, output, skip, stop, forward,
                         pause=pause, checkpoint=save_checkpoint if checkpoint else None,
                         before_job=(lambda index: before_job(indices[index])) if before_job else None,
                         blocked_jobs=tuple(i for i, original in enumerate(indices) if original in blocked_jobs))
        if not stop.is_set() and not aborted:
            emit(("total", len(jobs)))
    except Exception as error:
        from app_logging import logger, redact
        logger.exception("phased_queue_failed")
        for index in range(len(jobs)):
            if index not in failed and index not in finished:
                emit(("status", index, "failed", redact(str(error))))
    finally:
        emit(("run_time", started, datetime.now().astimezone().isoformat(timespec="seconds"), elapsed))
        emit(("done",))
