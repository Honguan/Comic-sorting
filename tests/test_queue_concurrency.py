"""Several translate workers, one BT process each (bt_translate_workers)."""
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from comic_core import load_json, save_json
from queue_markers import TRANSLATED, mark_prepared
from queue_parallel import run_queue
from queue_worker import Job
from test_queue_phases import phase_of


class ConcurrencyTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.config = self.root / 'config.json'
        save_json(self.config, {'module': {'enable_translate': True}})
        self.jobs = []
        for number in range(1, 6):
            path = self.root / f'Chapter {number}'
            path.mkdir()
            (path / '[1].png').write_bytes(b'image')
            self.jobs.append(Job(path, 'translate'))
        stagger = patch('queue_parallel.STAGGER_SECONDS', 0)
        stagger.start()
        self.addCleanup(stagger.stop)
        self.lock = threading.Lock()
        self.current, self.peak, self.configs, self.translated = 0, 0, set(), []

    def artifacts(self, path):
        save_json(path / f'imgtrans_{path.name}.json', {'pages': {'[1].png': [{'text': ['OCR'], 'lines': [], 'xyxy': [0, 0, 10, 10]}]}})
        for folder in ('mask', 'inpainted'):
            (path / folder).mkdir(exist_ok=True)
            (path / folder / '[1].png').write_bytes(b'artifact')

    def prepare_all(self):
        for job in self.jobs:
            self.artifacts(job.path)
            mark_prepared(job.path, [job.path / '[1].png'])

    def translate(self, path, config, hold=None):
        """Fake BT translation that records how many chapters run at once."""
        with self.lock:
            self.current += 1
            self.peak = max(self.peak, self.current)
            self.configs.add(config)
            self.translated.append(path.name)
        try:
            if hold is not None:
                hold(path)
            else:
                time.sleep(.3)
            (path / 'result').mkdir(exist_ok=True)
            (path / 'result/[1].png').write_bytes(b'translated')
        finally:
            with self.lock:
                self.current -= 1

    def run_mode(self, mode, workers=None, hold=None, stop=None, output='', **options):
        events = []
        settings = dict(bt_path='installed', bt_config=str(self.config), bt_workflow=mode, **options)
        if workers is not None:
            settings['bt_translate_workers'] = workers
        def execute(command, root, env, stopping, progress, **kw):
            path = Path(command[0])
            if phase_of(command) == 'prepare':
                self.artifacts(path)
            else:
                self.translate(path, command[1], hold)
        with patch('queue_worker.TranslationSession', side_effect=lambda *a: Mock()), \
             patch('queue_worker.translator_command', side_effect=lambda root, config, python, chapter, **kw:
                   ([str(chapter), config], self.root, None)), \
             patch('queue_worker.run_translation', side_effect=execute):
            run_queue(self.jobs, settings, output, True, stop or threading.Event(), events.append)
        return events

    @staticmethod
    def statuses(events):
        return [e[2] if e[0] == 'phase_event' else e for e in events
                if (e[2] if e[0] == 'phase_event' else e)[0] == 'status']

    def assert_all_done_once(self, events):
        final = {}
        for _, index, status, *_ in self.statuses(events):
            final[index] = status
        self.assertEqual(final, dict.fromkeys(range(5), 'done'))
        self.assertEqual(sorted(self.translated), [job.path.name for job in self.jobs])
        self.assertEqual(events.count(('done',)), 1)
        self.assertEqual([e for e in events if e[0] == 'total'][-1][1], 5)

    def test_default_runs_one_chapter_at_a_time_unchanged(self):
        self.prepare_all()
        with patch('queue_parallel.run_parallel_jobs') as parallel:
            self.run_mode('translate')
            parallel.assert_not_called()  # Default 1 keeps the single-process translate-only path.
        self.assertEqual(self.peak, 1)
        self.assertEqual(len(self.configs), 1)
        for job in self.jobs:
            (job.path / 'result/[1].png').unlink()
        self.peak, self.configs, self.translated = 0, set(), []
        events = self.run_mode('parallel', workers=1)
        self.assertEqual(self.peak, 1)
        self.assertEqual(len(self.configs), 1)
        self.assert_all_done_once(events)

    def test_each_bt_process_runs_with_the_chosen_account_folder(self):
        self.prepare_all()
        account = self.root / 'comic-sorting-accounts' / 'abc'
        account.mkdir(parents=True)
        events = self.run_mode('translate', workers=2, bt_account_dir=str(account))
        self.assertEqual({Path(config).parent for config in self.configs}, {account})
        self.assertEqual(len(self.configs), 2)
        self.assert_all_done_once(events)
        self.assertEqual(list(account.iterdir()), [])  # Temporary configs are removed.

    def test_each_translator_uses_its_own_account_folder(self):
        self.prepare_all()
        accounts = [self.root / 'comic-sorting-accounts' / name for name in ('a', 'b')]
        for account in accounts:
            account.mkdir(parents=True)
        events = self.run_mode('translate', workers=2, bt_account_dir=str(accounts[0]),
                               bt_account_dirs=[str(account) for account in accounts])
        self.assertEqual({Path(config).parent for config in self.configs}, set(accounts))
        self.assert_all_done_once(events)

    def test_three_workers_translate_three_chapters_at_once(self):
        for mode in ('translate', 'parallel'):
            with self.subTest(mode=mode):
                for job in self.jobs:
                    for name in ('result/[1].png', TRANSLATED):
                        (job.path / name).unlink(missing_ok=True)
                if mode == 'translate':
                    self.prepare_all()
                self.peak, self.configs, self.translated = 0, set(), []
                events = self.run_mode(mode, workers=3)
                self.assertEqual(self.peak, 3)
                self.assertEqual(len(self.configs), 3)  # A temporary config per BT process.
                for config in self.configs:
                    self.assertFalse(Path(config).exists())
                self.assert_all_done_once(events)

    def test_stop_waits_for_every_worker_and_cancels_their_chapters(self):
        self.prepare_all()
        stop, entered, sessions = threading.Event(), threading.Semaphore(0), []
        def hold(path):
            entered.release()
            self.assertTrue(stop.wait(5))
            raise RuntimeError('已停止')
        events = []
        def session(*args):
            sessions.append(Mock())
            return sessions[-1]
        def execute(command, root, env, stopping, progress, **kw):
            self.translate(Path(command[0]), command[1], hold)
        with patch('queue_worker.TranslationSession', side_effect=session), \
             patch('queue_worker.translator_command', side_effect=lambda root, config, python, chapter, **kw:
                   ([str(chapter), config], self.root, None)), \
             patch('queue_worker.run_translation', side_effect=execute):
            thread = threading.Thread(target=run_queue, args=(self.jobs, dict(
                bt_path='installed', bt_config=str(self.config), bt_workflow='translate', bt_translate_workers=3),
                '', True, stop, events.append), daemon=True)
            thread.start()
            for _ in range(3):
                self.assertTrue(entered.acquire(timeout=3))
            stop.set()
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(self.current, 0)  # Every fake BT returned before run_queue did.
        self.assertEqual(len(sessions), 3)
        for item in sessions:
            self.assertTrue(item.close.called)
        final = {e[1]: e[2] for e in self.statuses(events)}
        self.assertEqual(sorted(final.values()), ['cancelled'] * 3)
        self.assertEqual(events[-1], ('done',))

    def test_low_space_holds_preprocessing_until_translation_frees_some(self):
        self.artifacts(self.jobs[0].path)
        mark_prepared(self.jobs[0].path, [self.jobs[0].path / '[1].png'])
        with patch('queue_parallel.low_space', side_effect=lambda path: not self.translated), \
                patch('queue_parallel.SPACE_POLL_SECONDS', .02):
            events = self.run_mode('parallel', workers=2)
        self.assert_all_done_once(events)
        self.assertTrue(any(e[0] == 'phase_event' and e[2][0] == 'hold' for e in events))
        self.assertFalse(any(e[0] == 'space_left_out' for e in events))

    def test_low_space_leaves_unprepared_chapters_pending_and_translates_prepared_ones(self):
        for job in self.jobs[3:]:
            self.artifacts(job.path)
            mark_prepared(job.path, [job.path / '[1].png'])
        with patch('queue_parallel.low_space', return_value=True), patch('queue_parallel.SPACE_POLL_SECONDS', .02):
            events = self.run_mode('parallel', workers=2)
            self.assertEqual(sorted(self.translated), ['Chapter 4', 'Chapter 5'])
            self.assertEqual({e[1] for e in self.statuses(events)}, {3, 4})
            self.assertIn(('space_left_out', 3), events)
            for job in self.jobs[3:]:
                self.assertTrue((job.path / 'result/[1].png').exists())
            prepare_only = self.run_mode('prepare')
        self.assertIn(('space_left_out', 3), prepare_only)
        self.assertFalse((self.jobs[0].path / 'inpainted').exists())

    def test_pause_waits_for_a_chapter_whose_start_checkpoint_closed_the_previous_one(self):
        for job in self.jobs[:2]:
            self.artifacts(job.path)
            mark_prepared(job.path, [job.path / '[1].png'])
        pause, stop, preparing, events, early = threading.Event(), threading.Event(), threading.Event(), [], []

        def execute(command, root, env, stopping, progress, **kw):
            path = Path(command[0])
            if phase_of(command) == 'prepare':
                preparing.set()
                pause.wait(5)
                self.artifacts(path)
                return
            if path == self.jobs[1].path:
                self.assertTrue(preparing.wait(5))
                pause.set()
                time.sleep(.6)
                early.extend(e for e in events if e[0] == 'paused')
            self.translate(path, command[1])

        def emit(event):
            events.append(event)
            if event[0] == 'paused':
                pause.clear()
                stop.set()

        def checkpoint():
            time.sleep(.05)
            return True
        with patch('queue_worker.TranslationSession', side_effect=lambda *a: Mock()), \
             patch('queue_worker.translator_command', side_effect=lambda root, config, python, chapter, **kw:
                   ([str(chapter), config], self.root, None)), \
             patch('queue_worker.run_translation', side_effect=execute):
            run_queue(self.jobs, dict(bt_path='installed', bt_config=str(self.config), bt_workflow='parallel'), '', True,
                      stop, emit, pause=pause, checkpoint=checkpoint)
        self.assertEqual(early, [])
        self.assertEqual(sum(e[0] == 'paused' for e in events), 1)

    def test_quota_stops_all_workers_and_leaves_the_rest_pending(self):
        self.prepare_all()
        stop, started = threading.Event(), threading.Barrier(3, timeout=3)
        def hold(path):
            started.wait()
            if path == self.jobs[0].path:
                raise RuntimeError('Codex turn failed: You have hit your usage limit')
            self.assertTrue(stop.wait(5))
            raise RuntimeError('已停止')
        events = self.run_mode('translate', workers=3, hold=hold, stop=stop)
        self.assertTrue(stop.is_set())
        final = {e[1]: e[2] for e in self.statuses(events)}
        self.assertEqual(final, {0: 'failed', 1: 'cancelled', 2: 'cancelled'})  # 3 and 4 never started.
        from queue_errors import error_info
        quota = next(e for e in self.statuses(events) if e[1] == 0 and e[2] == 'failed')
        self.assertEqual(error_info('failed', quota[3])[0], 'LLM_QUOTA')

    def test_login_failure_stops_all_workers_instead_of_failing_every_chapter(self):
        self.prepare_all()
        stop, started = threading.Event(), threading.Barrier(3, timeout=3)
        def hold(path):
            started.wait()
            if path == self.jobs[0].path:
                raise RuntimeError('BT [ERROR  ] codex_account:show_codex_sign_in_required:26 - Sign in with ChatGPT to use Codex.')
            self.assertTrue(stop.wait(5))
            raise RuntimeError('已停止')
        events = self.run_mode('translate', workers=3, hold=hold, stop=stop)
        final = {e[1]: e[2] for e in self.statuses(events)}
        self.assertEqual(final, {0: 'failed', 1: 'cancelled', 2: 'cancelled'})
        from queue_errors import error_info
        self.assertEqual(error_info('failed', next(e[3] for e in self.statuses(events) if e[2] == 'failed'))[0], 'LLM_AUTH')

    def test_same_folder_never_runs_on_two_workers(self):
        self.prepare_all()
        first = self.jobs[0].path
        # Export and a second translation of chapter 1 queue right behind it.
        self.jobs[1:1] = [Job(first, 'export'), Job(first, 'translate')]
        busy, overlaps = set(), []
        def hold(path):
            with self.lock:
                if path in busy:
                    overlaps.append(path)
                busy.add(path)
            time.sleep(.3)
            with self.lock:
                busy.discard(path)
        exported = []
        def export(parent, path, *args, **kw):
            with self.lock:
                if path in busy:
                    overlaps.append(path)
            exported.append(path)
            return 'created', Path(args[0]) / 'x.cbz'
        output = self.root / 'Komga'
        with patch('queue_worker.export_chapter', side_effect=export):
            events = self.run_mode('translate', workers=3, hold=hold, output=str(output))
        self.assertEqual(overlaps, [])
        self.assertEqual(self.translated.count('Chapter 1'), 1)  # The repeat reuses the finished result.
        self.assertIn(first, exported)
        self.assertNotIn('failed', [e[2] for e in self.statuses(events)])

    def test_failed_translation_blocks_later_jobs_of_its_folder_on_other_workers(self):
        self.prepare_all()
        first = self.jobs[0].path
        self.jobs.insert(1, Job(first, 'export'))
        def hold(path):
            if path == first:
                time.sleep(.3)  # Another worker reaches the export meanwhile.
                raise RuntimeError('translation failed')
        events = self.run_mode('translate', workers=3, hold=hold, output=str(self.root / 'Komga'))
        final = {e[1]: e[2] for e in self.statuses(events)}
        self.assertEqual(final[0], 'failed')
        self.assertEqual(final[1], 'blocked')


if __name__ == '__main__':
    unittest.main()
