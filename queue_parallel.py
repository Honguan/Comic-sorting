"""Queue entry point and the parallel workflow: two phase workers joined through chapter checkpoints."""
from datetime import datetime
import shutil
import threading
import time

from app_logging import logger
from comic_core import image_files
from queue_markers import prepared
from queue_phases import run_phased_jobs
from queue_worker import run_jobs

# BT's Codex token refresh has no cross-process lock; spacing out chapter starts makes
# concurrent refreshes (refresh_token_reused) less likely.
STAGGER_SECONDS = 5
SPACE_POLL_SECONDS = 1
FAILED = ("failed", "cancelled", "blocked")
# Preprocessing waits while the drive has less than this; translation goes on and frees space through cleanup.
MIN_FREE_BYTES = 20 * 1024 ** 3


def low_space(path):
    try:
        return shutil.disk_usage(path).free < MIN_FREE_BYTES
    except OSError:
        return False


def run_queue(jobs, settings, output, skip, stop, emit, *, pause=None, checkpoint=None, blocked_jobs=()):
    """Queue entry point: pick the workflow; the layers below never call back up."""
    workflow = settings.get("bt_workflow", "normal")
    if workflow == "parallel" or (workflow == "translate" and settings.get("bt_translate_workers", 1) > 1):
        return run_parallel_jobs(jobs, settings, output, skip, stop, emit, pause=pause, checkpoint=checkpoint,
                                 blocked_jobs=blocked_jobs, prepare=workflow == "parallel")
    if workflow == "prepare":
        left_out = 0

        def before_prepare(index):
            nonlocal left_out
            path = jobs[index].path
            if not low_space(path) or prepared(path, image_files(path)):
                return True
            left_out += 1
            return False

        def forward(event):
            if event == ("done",) and left_out:
                emit(("space_left_out", left_out))
            emit(event)

        return run_phased_jobs(jobs, settings, output, skip, stop, forward, pause=pause, checkpoint=checkpoint,
                               blocked_jobs=blocked_jobs, before_job=before_prepare)
    runner = run_jobs if workflow == "normal" else run_phased_jobs  # Unknown names fail there.
    return runner(jobs, settings, output, skip, stop, emit, pause=pause, checkpoint=checkpoint, blocked_jobs=blocked_jobs)


def run_parallel_jobs(jobs, settings, output, skip, stop, emit, *, pause=None,
                      checkpoint=None, blocked_jobs=(), prepare=True):
    """One prepare worker (when prepare) and N translate workers, each with its own BT process.

    Translate workers walk the queue in order and claim one job at a time, so a job runs once."""
    workers = settings.get("bt_translate_workers", 1)
    started = datetime.now().astimezone().isoformat(timespec='seconds')
    clock = time.monotonic()
    lock = threading.RLock()
    ready = [threading.Event() for _ in jobs]
    consumed = [threading.Event() for _ in jobs]
    states = {}
    previous, paths = {}, {}
    earlier, last = {}, {}  # Previous job of any action on the same folder.
    for index, job in enumerate(jobs):
        path = job.path.resolve()
        earlier[index] = last.get(path)
        last[path] = index
        if job.action == 'translate' and prepare:
            previous[index] = paths.get(path)
            paths[path] = index
        else:
            # Export and cleanup skip preprocessing: the translate worker runs them in queue order.
            states[index] = 'prepared'
            ready[index].set()
    keys = ([('prepare', 0)] if prepare else []) + [('translate', slot) for slot in range(workers)]
    active = dict.fromkeys(keys, False)
    totals = dict.fromkeys(keys, 0)
    timings = {}
    running = {}  # worker -> index of the job it is processing, so a crash can fail that job.
    owner = {}  # translate job index -> worker that claimed it
    outcomes = {}  # translate job index -> its terminal status in the translate phase
    translators_left = workers
    next_start = 0
    paused_at = None
    paused_seconds = 0
    left_out = 0  # Chapters left pending because the drive was nearly full.

    def update_pause():
        nonlocal paused_at, paused_seconds
        if pause is not None and pause.is_set() and not any(active.values()) and not stop.is_set():
            if paused_at is None:
                paused_at = time.monotonic()
                logger.info('parallel_paused')
                emit(('paused', paused_at))
        elif paused_at is not None:
            duration = time.monotonic() - paused_at
            paused_seconds += duration
            paused_at = None
            logger.info('parallel_resume pause_seconds=%.3f stopped=%s', duration, stop.is_set())
            emit(('resumed', duration))

    def worker(phase, slot):
        nonlocal translators_left
        key = (phase, slot)
        tag = (slot,) if phase == 'translate' and workers > 1 else ()  # Which progress row the UI updates.
        terminals = set()  # Finished jobs not yet checkpointed; the translate phase may overlap two.

        def before(index):
            nonlocal next_start
            with lock:
                active[key] = False
                update_pause()
            dependency = ready[index] if phase == 'translate' else (
                consumed[previous[index]] if previous[index] is not None else None)
            while not stop.is_set():
                with lock:
                    update_pause()
                    prior = earlier[index] if phase == 'translate' else None
                    # A job on the same folder that another worker owns must finish first.
                    other = prior is not None and owner.get(prior) not in (None, key)
                    if ((pause is None or not pause.is_set()) and (dependency is None or dependency.is_set())
                            and not (other and not consumed[prior].is_set())):
                        if phase == 'translate' and index in owner:
                            return False  # Another worker took it.
                        if phase == 'translate' and states.get(index) != 'prepared':
                            consumed[index].set()
                            return False
                        active[key] = True
                        if phase == 'prepare':
                            return True
                        owner[index] = key
                        delay = 0
                        if workers > 1 and jobs[index].action == 'translate':
                            now = time.monotonic()
                            delay, next_start = next_start - now, max(now, next_start) + STAGGER_SECONDS
                        result = 'blocked' if other and outcomes.get(prior) in FAILED else True
                        break
                stop.wait(.05)
            else:
                return False
            return not (delay > 0 and stop.wait(delay)) and result

        def wait_for_space(index):
            """Wait until the drive has room; False when no earlier chapter is left that could free some."""
            with lock:
                active[key] = False
                update_pause()
            logger.warning('prepare_waiting_for_space path=%s', jobs[index].path)
            emit(('phase_event', phase, ('hold', '磁碟空間不足，暫緩')))
            while not stop.wait(SPACE_POLL_SECONDS):
                if not low_space(jobs[index].path):
                    return True
                with lock:
                    if all(states.get(i) != 'prepared' or i in outcomes for i in range(index)):
                        return False
            return False

        def before_prepare(index):
            nonlocal left_out
            go = before(index)
            path = jobs[index].path
            while go is True and low_space(path) and not prepared(path, image_files(path)):
                if not wait_for_space(index):
                    if not stop.is_set():
                        with lock:
                            left_out += 1
                            states[index] = 'left_out'
                            ready[index].set()
                    return False
                go = before(index)
            if go is True and prepared(path, image_files(path)):
                # Restarts revisit thousands of prepared chapters; skip the run and its two checkpoints.
                with lock:
                    states[index] = 'prepared'
                    ready[index].set()
                    active[key] = False
                    update_pause()
                emit(('phase_event', phase, ('status', index, 'prepared', '')))
                return False
            return go

        def persist():
            if checkpoint is not None and not checkpoint():
                stop.set()
                return False
            with lock:
                if terminals:
                    for index in terminals:
                        (ready if phase == 'prepare' else consumed)[index].set()
                    terminals.clear()
                    if key not in running:
                        active[key] = False
                update_pause()
            return not stop.is_set()

        def forward(event):
            kind = event[0]
            with lock:
                if kind in ('done', 'run_time'):
                    return
                if kind == 'status':
                    index, status = event[1:3]
                    if phase == 'translate' and workers > 1 and owner.get(index) != key:
                        return  # A crashed worker must not fail jobs another worker runs.
                    if phase == 'prepare':
                        states[index] = status
                    if status == 'running':
                        running[key] = index
                    else:
                        if phase == 'translate':
                            outcomes[index] = status
                        terminals.add(index)
                        if running.get(key) == index:
                            del running[key]
                if kind == 'total':
                    totals[key] = event[1]
                    # A job counts once every translate worker has passed it.
                    translated = min(totals[('translate', s)] for s in range(workers))
                    emit(('total', (totals.get(('prepare', 0), 0) + translated) / (2 if prepare else 1)))
                    return
                if kind == 'job_time':
                    old = timings.get(event[1])
                    if old:
                        event = (kind, event[1], min(old[2], event[2]), event[3], old[4] + event[4])
                    timings[event[1]] = event
                emit(('phase_event', phase, event, *tag))

        try:
            # Each translator signs in with its own account when there are several (prepare uses the first).
            accounts = settings.get("bt_account_dirs") or [settings.get("bt_account_dir", "")]
            run_phased_jobs(jobs, dict(settings, bt_workflow=phase, bt_account_dir=accounts[slot % len(accounts)]),
                            output, skip, stop,
                            forward, checkpoint=persist, blocked_jobs=blocked_jobs,
                            before_job=before_prepare if phase == 'prepare' else before)
        except Exception as error:
            stop.set()
            logger.exception('parallel_phase_failed phase=%s', phase)
            # Keep the raw message: queue_errors classifies it, and UNKNOWN_ERROR when nothing matches.
            message = '{0}流程異常中止：{1}: {2}'.format(
                '前處理' if phase == 'prepare' else '翻譯', type(error).__name__, error)
            with lock:
                index = running.pop(key, None)
                if index is not None and phase == 'prepare':
                    states[index] = 'failed'
            if index is not None:
                emit(('phase_event', phase, ('status', index, 'failed', message), *tag))
            emit(('phase_failed', phase, message))
        finally:
            with lock:
                active[key] = False
                # Release consumers when a phase aborts before reaching later jobs.
                if phase == 'prepare':
                    for signal in ready:
                        signal.set()
                else:
                    translators_left -= 1
                    if not translators_left or stop.is_set():
                        for signal in consumed:
                            signal.set()
                update_pause()

    threads = [threading.Thread(target=worker, args=key, daemon=True) for key in keys]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        if any(thread.is_alive() for thread in threads):
            stop.set()
            for thread in threads:
                if thread.ident is not None:
                    thread.join()
        if paused_at is not None:
            paused_seconds += time.monotonic() - paused_at
        if left_out:
            logger.warning('prepare_left_out_for_space chapters=%s', left_out)
            emit(('space_left_out', left_out))
        emit(('run_time', started, datetime.now().astimezone().isoformat(timespec='seconds'),
              time.monotonic() - clock - paused_seconds))
        emit(('done',))
