import io
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from comic_core import load_json, save_json
from queue_markers import MARKER, TRANSLATED, mark_prepared, prepared
from queue_parallel import run_queue
from queue_worker import Job


def phase_of(command):
    """The phase a fake BT run was asked for, read from its config flags."""
    return 'translate' if load_json(command[1], {})['module']['enable_translate'] else 'prepare'


class PhaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()  # match resolved chapter paths on 8.3 temp dirs (CI)
        self.config = self.root / 'config.json'
        save_json(self.config, {'module': {'enable_translate': True}, 'other': 'preserve'})
        self.jobs = []
        for name in ('Chapter 1', 'Chapter 2'):
            path = self.root / name
            path.mkdir()
            (path / '[1].png').write_bytes(b'image')
            self.jobs.append(Job(path, 'translate'))

    def artifacts(self, path):
        save_json(path / f'imgtrans_{path.name}.json', {'pages': {'[1].png': [{'text': ['OCR'], 'lines': [], 'xyxy': [0, 0, 10, 10]}]}})
        for folder in ('mask', 'inpainted'):
            (path / folder).mkdir(exist_ok=True)
            (path / folder / '[1].png').write_bytes(b'artifact')

    def run_mode(self, mode, execute, output='', **options):
        events = []
        settings = dict(bt_path='installed', bt_config=str(self.config), bt_workflow=mode, **options)
        with patch('queue_worker.translator_command', side_effect=lambda root, config, python, chapter, **kw:
                   ([str(chapter), config], self.root, None)), patch('queue_worker.run_translation', side_effect=execute):
            run_queue(self.jobs, settings, output, True, threading.Event(), events.append)
        return events

    def test_phase_configs_preserve_native_account_path_and_clean_up(self):
        auth = self.config.parent / 'codex/http-auth.json'
        save_json(auth, {'test_account': 'native'})
        original, account = self.config.read_bytes(), auth.read_bytes()
        for mode in ('prepare', 'translate', 'parallel'):
            with self.subTest(mode=mode):
                for job in self.jobs:
                    (job.path / MARKER).unlink(missing_ok=True)
                    (job.path / TRANSLATED).unlink(missing_ok=True)
                    if mode == 'translate':
                        self.artifacts(job.path)
                        mark_prepared(job.path, [job.path / '[1].png'])
                configs = []
                def execute(command, root, env, stop, progress, **kw):
                    path, config = Path(command[0]), Path(command[1])
                    configs.append(config)
                    # Native HTTP auth and its keyring ID use the config directory.
                    if not (config.parent / 'codex/http-auth.json').is_file():
                        raise RuntimeError('Sign in with ChatGPT to use Codex.')
                    self.assertEqual(config.parent.resolve(), self.config.parent.resolve())
                    data = load_json(config, {})
                    self.assertEqual(data['module']['enable_translate'], phase_of(command) == 'translate')
                    save_json(Path(str(config) + '.tmp'), data)
                    if phase_of(command) == 'prepare':
                        self.artifacts(path)
                    else:
                        (path / 'result').mkdir(exist_ok=True)
                        (path / 'result/[1].png').write_bytes(b'translated')
                with patch('queue_worker.TranslationSession', side_effect=lambda *a: Mock()):
                    events = self.run_mode(mode, execute)
                statuses = [e[2] if e[0] == 'phase_event' else e for e in events]
                self.assertFalse(any(e[:1] == ('status',) and e[2] == 'failed' for e in statuses), events)
                self.assertTrue(configs)
                for config in configs:
                    self.assertFalse(config.exists())
                    self.assertFalse(Path(str(config) + '.tmp').exists())
                self.assertEqual(self.config.read_bytes(), original)
                self.assertEqual(auth.read_bytes(), account)

    def test_parallel_overlaps_chapters_and_reuses_two_sessions(self):
        preparing_second, translating_first = threading.Event(), threading.Event()
        sessions, calls = {}, []
        def execute(command, root, env, stop, progress, **kw):
            path = Path(command[0])
            phase = phase_of(command)
            sessions.setdefault(phase, []).append(kw['session'])
            calls.append((phase, path.name))
            if phase == 'prepare':
                if path == self.jobs[1].path:
                    preparing_second.set()
                    self.assertTrue(translating_first.wait(3), 'translation did not overlap preprocessing')
                self.artifacts(path)
            else:
                self.assertTrue(prepared(path, [path / '[1].png']))
                if path == self.jobs[0].path:
                    translating_first.set()
                    self.assertTrue(preparing_second.wait(3))
                (path / 'result').mkdir()
                (path / 'result/[1].png').write_bytes(b'translated')
        with patch('queue_worker.TranslationSession') as session:
            session.side_effect = lambda *a: Mock()
            events = self.run_mode('parallel', execute)
        wrapped = [e[2] for e in events if e[0] == 'phase_event']
        self.assertEqual([e[2] for e in wrapped if e[0] == 'status'].count('done'), 2)
        self.assertFalse(any(e[0] == 'status' and e[2] == 'failed' for e in wrapped))
        self.assertEqual([name for phase, name in calls if phase == 'translate'], ['Chapter 1', 'Chapter 2'])
        for phase in sessions:
            self.assertIs(sessions[phase][0], sessions[phase][1])
            sessions[phase][0].close.assert_called_once_with(graceful=True)
        self.assertIsNot(sessions['prepare'][0], sessions['translate'][0])
        self.assertEqual(events.count(('done',)), 1)
        self.assertEqual([e for e in events if e[0] == 'total'][-1][1], 2)

    def test_parallel_pause_stop_and_checkpoint_failure_release_workers(self):
        from queue_parallel import run_parallel_jobs
        for scenario in ('pause', 'stop', 'checkpoint'):
            with self.subTest(scenario=scenario):
                stop, pause = threading.Event(), threading.Event()
                entered, paused = threading.Event(), threading.Event()
                events, calls = [], []
                if scenario == 'pause':
                    pause.set()
                def emit(event):
                    events.append(event)
                    if event[0] == 'paused':
                        paused.set()
                def execute(command, root, env, stopping, progress, **kw):
                    phase = phase_of(command)
                    calls.append(phase)
                    entered.set()
                    if scenario == 'stop':
                        self.assertTrue(stopping.wait(3))
                        raise RuntimeError('stopped')
                    path = Path(command[0])
                    if phase == 'prepare':
                        self.artifacts(path)
                    else:
                        (path / 'result').mkdir(exist_ok=True)
                        (path / 'result/[1].png').write_bytes(b'translated')
                with patch('queue_worker.TranslationSession', side_effect=lambda *a: Mock()), \
                     patch('queue_worker.translator_command', side_effect=lambda root, config, python, chapter, **kw:
                           ([str(chapter), config], self.root, None)), \
                     patch('queue_worker.run_translation', side_effect=execute):
                    thread = threading.Thread(target=run_parallel_jobs, args=(self.jobs,
                        dict(bt_config=str(self.config), bt_path='installed'), '', True, stop, emit),
                        kwargs={'pause': pause, 'checkpoint': lambda: scenario != 'checkpoint'}, daemon=True)
                    thread.start()
                    try:
                        if scenario == 'pause':
                            self.assertTrue(paused.wait(3))
                            self.assertFalse(calls)
                            pause.clear()
                        elif scenario == 'stop':
                            self.assertTrue(entered.wait(3))
                            stop.set()
                        thread.join(5)
                        self.assertFalse(thread.is_alive(), 'phase workers failed to join')
                    finally:
                        stop.set()
                        thread.join(3)
                self.assertEqual(events.count(('done',)), 1)
                if scenario == 'checkpoint':
                    self.assertFalse(calls)
                if scenario == 'pause':
                    self.assertEqual(sum(e[0] == 'paused' for e in events), 1)
                    self.assertEqual(sum(e[0] == 'resumed' for e in events), 1)
                    self.assertIn('translate', calls)
                # Force actual preprocessing and translation in the next scenario.
                for job in self.jobs:
                    (job.path / MARKER).unlink(missing_ok=True)
                    (job.path / TRANSLATED).unlink(missing_ok=True)

    def test_parallel_stop_interrupts_both_active_sessions(self):
        from queue_parallel import run_parallel_jobs
        stop = threading.Event()
        active = {phase: threading.Event() for phase in ('prepare', 'translate')}
        sessions, events = {}, []
        def execute(command, root, env, stopping, progress, **kw):
            path, phase = Path(command[0]), phase_of(command)
            sessions[phase] = kw['session']
            if phase == 'prepare' and path == self.jobs[0].path:
                self.artifacts(path)
                return
            active[phase].set()
            self.assertTrue(stopping.wait(4))
            raise RuntimeError('stopped')
        with patch('queue_worker.TranslationSession', side_effect=lambda *a: Mock()), \
             patch('queue_worker.translator_command', side_effect=lambda root, config, python, chapter, **kw:
                   ([str(chapter), config], self.root, None)), \
             patch('queue_worker.run_translation', side_effect=execute):
            thread = threading.Thread(target=run_parallel_jobs, args=(self.jobs,
                dict(bt_config=str(self.config), bt_path='installed'), '', True, stop, events.append), daemon=True)
            thread.start()
            try:
                self.assertTrue(active['prepare'].wait(3))
                self.assertTrue(active['translate'].wait(3))
            finally:
                stop.set()
                thread.join(4)
            self.assertFalse(thread.is_alive())
        self.assertEqual(events.count(('done',)), 1)
        self.assertEqual(len(sessions), 2)
        for session in sessions.values():
            self.assertTrue(session.close.called)
        statuses = [e[2][2] for e in events if e[0] == 'phase_event' and e[2][0] == 'status']
        self.assertEqual(statuses.count('cancelled'), 2)

    def test_parallel_failed_prepared_checkpoint_never_releases_translation(self):
        from queue_parallel import run_parallel_jobs
        events, calls = [], []
        def execute(command, root, env, stopping, progress, **kw):
            calls.append(phase_of(command))
            self.artifacts(Path(command[0]))
        def checkpoint():
            return not any(e[0] == 'phase_event' and e[2][0] == 'status'
                           and e[2][2] == 'prepared' for e in events)
        with patch('queue_worker.TranslationSession', side_effect=lambda *a: Mock()), \
             patch('queue_worker.translator_command', side_effect=lambda root, config, python, chapter, **kw:
                   ([str(chapter), config], self.root, None)), \
             patch('queue_worker.run_translation', side_effect=execute):
            stop = threading.Event()
            run_parallel_jobs(self.jobs, dict(bt_config=str(self.config), bt_path='installed'),
                              '', True, stop, events.append, checkpoint=checkpoint)
        self.assertTrue(stop.is_set())
        self.assertEqual(calls, ['prepare'])

    def test_parallel_duplicate_path_waits_for_previous_translation(self):
        from queue_parallel import run_parallel_jobs
        self.jobs.append(Job(self.jobs[0].path, 'translate'))
        self.jobs.append(Job(self.jobs[0].path, 'export'))
        order = []
        def execute(command, root, env, stop, progress, **kw):
            path, phase = Path(command[0]), phase_of(command)
            order.append((phase, path.name))
            if phase == 'prepare':
                self.artifacts(path)
            else:
                (path / 'result').mkdir(exist_ok=True)
                (path / 'result/[1].png').write_bytes(b'translated')
                # Invalidate readiness, so the duplicate must prepare again.
                (path / 'inpainted/[1].png').write_bytes(b'changed')
        output = self.root / 'Komga'
        with patch('queue_worker.TranslationSession', side_effect=lambda *a: Mock()):
            events = self.run_mode('parallel', execute, output=str(output))
        statuses = [(phase, e[1], e[2], e[3]) for kind, phase, e in (x for x in events if x[0] == 'phase_event')
                    if e[0] == 'status' and e[2] != 'running']
        # The duplicate is only looked at after the first translation finished, then reuses it.
        first_done = statuses.index(('translate', 0, 'done', ''))
        duplicate = next(i for i, s in enumerate(statuses) if s[:2] == ('prepare', 2))
        self.assertLess(first_done, duplicate)
        self.assertEqual(statuses[duplicate][2], 'prepared')
        self.assertIn(('translate', 2, 'done', '翻譯已完成，從匯出繼續'), statuses)
        self.assertEqual(order.count(('translate', 'Chapter 1')), 1)
        # Export jobs are no longer skipped in parallel mode.
        self.assertIn(('translate', 3, 'done', ''), statuses)
        self.assertTrue((output / self.root.name / 'Chapter 1.cbz').is_file())

    def test_parallel_reuses_persisted_preprocessing_after_restart(self):
        path = self.jobs[0].path
        self.artifacts(path)
        mark_prepared(path, [path / '[1].png'])
        calls = []
        def execute(command, root, env, stop, progress, **kw):
            path, phase = Path(command[0]), phase_of(command)
            calls.append((phase, path.name))
            if phase == 'prepare':
                self.artifacts(path)
            else:
                (path / 'result').mkdir(exist_ok=True)
                (path / 'result/[1].png').write_bytes(b'translated')
        with patch('queue_worker.TranslationSession', side_effect=lambda *a: Mock()):
            events = self.run_mode('parallel', execute)
        self.assertNotIn(('prepare', 'Chapter 1'), calls)
        self.assertIn(('translate', 'Chapter 1'), calls)
        prepare = [e[2][1:3] for e in events if e[0] == 'phase_event' and e[1] == 'prepare' and e[2][0] == 'status']
        # Released without a running status, so none of the per-job checkpoints ran.
        self.assertEqual([s for s in prepare if s[0] == 0], [(0, 'prepared')])
        self.assertIn((1, 'running'), prepare)

    def test_parallel_failed_preprocessing_is_not_translated(self):
        calls = []
        def execute(command, root, env, stop, progress, **kw):
            path, phase = Path(command[0]), phase_of(command)
            calls.append((phase, path.name))
            if phase == 'prepare':
                if path == self.jobs[0].path:
                    raise RuntimeError('preprocessing failed')
                self.artifacts(path)
            else:
                (path / 'result').mkdir()
                (path / 'result/[1].png').write_bytes(b'translated')
        with patch('queue_worker.TranslationSession') as session:
            session.side_effect = lambda *a: Mock()
            events = self.run_mode('parallel', execute)
        self.assertNotIn(('translate', 'Chapter 1'), calls)
        self.assertIn(('translate', 'Chapter 2'), calls)
        statuses = [e[2] for e in events if e[0] == 'phase_event' and e[2][0] == 'status']
        self.assertEqual([e[2] for e in statuses if e[1] == 0][-1], 'failed')

    def test_restart_validation_and_missing_changed_artifacts(self):
        path = self.jobs[0].path
        self.artifacts(path)
        page = path / '[1].png'
        mark_prepared(path, [page])
        self.assertTrue(prepared(Path(str(path)), [page]))
        self.assertFalse(prepared(path, []))
        page.write_bytes(page.read_bytes() + b'changed')
        self.assertFalse(prepared(path, [page]))
        mark_prepared(path, [page])
        # Only BT's own output files count; their content is BT's business.
        (path / 'mask/[1].png').write_bytes(b'changed mask')
        self.assertTrue(prepared(path, [page]))
        (path / 'inpainted/[1].png').unlink()
        self.assertFalse(prepared(path, [page]))
        events = self.run_mode('translate', Mock(side_effect=AssertionError('must skip')))
        self.assertEqual([e[2] for e in events if e[0] == 'status'], ['running', 'skipped', 'running', 'skipped'])

    def test_preprocessing_does_not_export_clean_or_accept_failed_results(self):
        self.jobs = self.jobs[:1]
        path = self.jobs[0].path
        def execute(*args, **kwargs):
            self.artifacts(path)
        with patch('queue_worker.export_chapter') as export, patch('queue_worker.clear_work_folders') as cleanup:
            events = self.run_mode('prepare', execute, bt_export=True, bt_cleanup=True)
            export.assert_not_called()
            cleanup.assert_not_called()
        self.assertIn(('status', 0, 'prepared', ''), events)
        self.assertTrue((path / MARKER).exists())
        self.assertFalse(any(e[0] == 'result' for e in events))
        self.run_mode('prepare', Mock(side_effect=AssertionError('already prepared')))
        (path / '[1].png').write_bytes(b'new source')
        events = self.run_mode('prepare', lambda *a, **k: 'stage error')
        self.assertFalse(prepared(path, [path / '[1].png']))
        self.assertTrue(any(e[:3] == ('status', 0, 'failed') for e in events))

    def test_preprocessing_requires_an_inpainted_image_for_every_page(self):
        self.jobs = self.jobs[:1]
        path = self.jobs[0].path
        (path / '2.png').write_bytes(b'image')
        def execute(command, *args, **kw):
            self.artifacts(path)  # Writes only [1].png's inpainted image.
        events = self.run_mode('prepare', execute)
        self.assertTrue(any(e[:3] == ('status', 0, 'failed') for e in events))
        self.assertFalse((path / MARKER).exists())

    def test_blank_pages_and_interrupted_preprocessing(self):
        path = self.jobs[0].path
        first = path / '[1].png'
        second = path / '2.png'
        second.write_bytes(b'blank')
        self.artifacts(path)
        mark_prepared(path, [first])
        self.assertFalse(prepared(path, [first, second]))
        mark_prepared(path, [first, second])
        self.assertFalse(prepared(path, [first, second]))  # No inpainted image for the blank page yet.
        (path / 'inpainted/2.jxl').write_bytes(b'blank')
        self.assertTrue(prepared(path, [first, second]))
        def interrupted(*args, **kw):
            args[3].set()
        self.jobs = self.jobs[:1]
        (path / MARKER).unlink()
        events = self.run_mode('prepare', interrupted)
        self.assertFalse(prepared(path, [first, second]))
        self.assertTrue(any(e[:3] == ('status', 0, 'cancelled') for e in events))

    def test_failed_first_pass_never_translates_and_quota_stops(self):
        calls = []
        def execute(command, *args, **kw):
            phase = phase_of(command)
            calls.append((phase, Path(command[0]).name))
            if phase == 'prepare':
                raise RuntimeError('Your workspace is out of credits')
        events = self.run_mode('parallel', execute)
        self.assertEqual(calls, [('prepare', 'Chapter 1')])
        self.assertFalse(any(e[0] == 'phase_event' and e[2][:2] == ('status', 1) for e in events))

    def test_parallel_real_subprocess_protocol(self):
        # Mimics BT headless: --exec_dirs for the first folder, then one folder per stdin line until "exit".
        script = '''
import json, os, sys
from pathlib import Path
config = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
phase = 'translate' if config['module']['enable_translate'] else 'prepare'
folder = sys.argv[sys.argv.index('--exec_dirs') + 1]
while True:
    path = Path(folder)
    with (path.parent / 'processes.jsonl').open('a') as f:
        f.write(json.dumps([phase, os.getpid()]) + '\\n')
    if phase == 'prepare':
        (path / 'inpainted').mkdir()
        (path / 'inpainted/[1].png').write_bytes(b'inpainted')
    else:
        (path / 'result').mkdir()
        (path / 'result/[1].png').write_bytes(b'translated')
    print('Translation: 100%|##########| 1/1 [00:01<00:00, 1.0s/it]', flush=True)
    print('finished translating all dirs, please enter next dirs', flush=True)
    folder = sys.stdin.readline().strip()
    if not folder or folder == 'exit': break
'''
        def command(root, config, python, chapter):
            return [sys.executable, '-u', '-c', script, config, '--exec_dirs', str(chapter)], self.root, None
        events = []
        with patch('queue_worker.translator_command', side_effect=command):
            run_queue(self.jobs, dict(bt_path='installed', bt_config=str(self.config), bt_workflow='parallel'),
                     '', True, threading.Event(), events.append)
        final = [(e[1], e[2][2]) for e in events if e[0] == 'phase_event' and e[2][0] == 'status' and e[2][2] != 'running']
        self.assertEqual(sorted(final), [('prepare', 'prepared')] * 2 + [('translate', 'done')] * 2)
        records = [json.loads(line) for line in (self.root / 'processes.jsonl').read_text().splitlines()]
        # Each phase keeps one process across chapters, and the two phases use different processes.
        pids = {phase: {pid for name, pid in records if name == phase} for phase in ('prepare', 'translate')}
        self.assertEqual(sorted(name for name, _ in records), ['prepare', 'prepare', 'translate', 'translate'])
        self.assertEqual([len(values) for values in pids.values()], [1, 1])
        self.assertNotEqual(pids['prepare'], pids['translate'])

    def test_worker_modules_load_without_ui_or_import_cycles(self):
        import ast
        import subprocess
        root = Path(__file__).resolve().parents[1]
        code = ("import sys; import queue_parallel, gcs_client; "
                "sys.exit('tkinter' in sys.modules)")
        self.assertEqual(subprocess.run([sys.executable, '-c', code], cwd=root).returncode, 0)
        layers = ['queue_markers', 'queue_worker', 'queue_phases', 'queue_parallel']
        for index, name in enumerate(layers):
            tree = ast.parse((root / f'{name}.py').read_text(encoding='utf-8'))
            imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
            imported |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
            self.assertFalse(imported & set(layers[index + 1:]), name)  # Lower layers never import upper ones.
        # The queue panel leaves the main window's split layout to the window (pane_zoom).
        self.assertNotIn('panes', (root / 'translation_queue.py').read_text(encoding='utf-8'))

    def test_parallel_phase_crash_fails_running_job_with_raw_unknown_error(self):
        from queue_errors import error_info
        from queue_parallel import run_parallel_jobs

        def phased(jobs, settings, output, skip, stop, emit, *, checkpoint, blocked_jobs, before_job):
            phase = settings['bt_workflow']
            for index in range(len(jobs)):
                if not before_job(index):
                    return
                emit(('status', index, 'running', ''))
                if phase == 'translate':
                    raise RuntimeError('worker exploded')
                emit(('status', index, 'prepared', ''))
                checkpoint()

        events = []
        with patch('queue_parallel.run_phased_jobs', side_effect=phased), patch('app_logging.logger'):
            run_parallel_jobs(self.jobs, {}, '', True, threading.Event(), events.append)
        failed = [e[2] for e in events if e[0] == 'phase_event' and e[2][:3] == ('status', 0, 'failed')]
        self.assertEqual(len(failed), 1)
        message = failed[0][3]
        self.assertIn('翻譯流程異常中止', message)
        self.assertIn('RuntimeError: worker exploded', message)
        self.assertEqual(error_info('failed', message)[0], 'UNKNOWN_ERROR')
        self.assertIn(('phase_failed', 'translate', message), events)
        self.assertEqual(events[-1], ('done',))


if __name__ == '__main__':
    unittest.main()
